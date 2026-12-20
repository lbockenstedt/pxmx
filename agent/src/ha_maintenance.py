"""Side-effect-free discovery of HA-managed, host-bound VMs for node maintenance.

Pure planning only: callers fetch the Proxmox JSON, and pass a classifier
callback (the existing live-section/PCI check) so this module neither parses
configs itself nor imports ``pve_cmds``.
"""
import math
from typing import Any, Callable, Dict, List, Mapping, Sequence

_RUNNING_HA_STATES = ("started", "enabled")


def _parse_vmid(value: Any, what: str) -> int:
    """Return a positive int VMID, rejecting bools, strings and non-positives."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what}: invalid vmid {value!r}")
    return value


def _parse_template(flag: Any, vmid: int) -> bool:
    """Return the template flag: absent/None/False/0 -> False, True/1 -> True."""
    if flag is None or flag is False or (type(flag) is int and flag == 0):
        return False
    if flag is True or (type(flag) is int and flag == 1):
        return True
    raise ValueError(f"guest {vmid} has malformed template flag {flag!r}")


def _parse_sid(sid: Any) -> tuple:
    """Split a well-formed HA SID into (kind, id); kind is 'vm' or 'ct'."""
    if not isinstance(sid, str) or ":" not in sid:
        raise ValueError(f"HA resource has malformed sid {sid!r}")
    kind, _, num = sid.partition(":")
    if kind not in ("vm", "ct") or not num.isascii() or not num.isdigit() \
            or str(int(num)) != num or int(num) <= 0:
        raise ValueError(f"HA resource has malformed sid {sid!r}")
    return kind, int(num)


def _index_ha_resources(ha_resources: Any) -> Dict[str, Mapping[str, Any]]:
    """Validate the HA resource list and index it by SID (no duplicates)."""
    if not isinstance(ha_resources, list):
        raise ValueError("ha_resources must be a list")
    indexed: Dict[str, Mapping[str, Any]] = {}
    for row in ha_resources:
        if not isinstance(row, dict):
            raise ValueError(f"malformed HA resource row {row!r}")
        sid = row.get("sid")
        _parse_sid(sid)
        if sid in indexed:
            raise ValueError(f"duplicate HA resource {sid}")
        state = row.get("state")
        if "state" in row and not isinstance(state, str):
            raise ValueError(f"HA resource {sid} has malformed state {state!r}")
        indexed[sid] = row
    return indexed


def _service_status(manager_status: Any) -> Mapping[str, Any]:
    """Return manager_status['service_status'] after type validation."""
    if not isinstance(manager_status, dict):
        raise ValueError("manager_status must be a dict")
    services = manager_status.get("service_status")
    if not isinstance(services, dict):
        raise ValueError("manager_status has no service_status mapping")
    return services


def plan_ha_host_bound_vms(
    node: str,
    guests: Sequence[Mapping[str, Any]],
    ha_resources: Sequence[Mapping[str, Any]],
    manager_status: Mapping[str, Any],
    configs: Mapping[int, str],
    is_host_bound: Callable[[str], bool],
) -> List[Dict[str, Any]]:
    """Plan which running, HA-managed local VMs are host-bound.

    Only running, non-template local QEMU guests that are HA-configured are
    inspected; non-HA, stopped and template guests are skipped untouched.
    ``configs`` must contain only live configuration, with snapshots removed.
    Returns one record per host-bound VM (sid, vmid, original_node,
    original_ha_state, original_state_present). Raises ValueError on any
    malformed, duplicate, missing or contradictory input.
    """
    if not isinstance(node, str) or not node:
        raise ValueError("node must be a non-empty string")
    if not isinstance(guests, list):
        raise ValueError("guests must be a list")
    if not isinstance(configs, dict):
        raise ValueError("configs must be a dict")
    resources = _index_ha_resources(ha_resources)
    services = _service_status(manager_status)

    seen: set = set()
    plan: List[Dict[str, Any]] = []
    for guest in guests:
        if not isinstance(guest, dict):
            raise ValueError(f"malformed guest row {guest!r}")
        vmid = _parse_vmid(guest.get("vmid"), "guest")
        if vmid in seen:
            raise ValueError(f"duplicate guest vmid {vmid}")
        seen.add(vmid)
        status = guest.get("status")
        if not isinstance(status, str):
            raise ValueError(f"guest {vmid} has malformed status {status!r}")
        is_template = _parse_template(guest.get("template"), vmid)
        if is_template:
            continue
        if status not in ("running", "stopped"):
            raise ValueError(f"guest {vmid} has unknown status {status!r}")
        if status == "stopped":
            continue
        sid = f"vm:{vmid}"
        res = resources.get(sid)
        if res is None:
            continue  # non-HA guest: left to the existing drain, no inspection
        if res.get("state") == "ignored":
            raise ValueError(
                f"{sid} is running locally but its HA resource is ignored")
        svc = services.get(sid)
        if not isinstance(svc, dict):
            raise ValueError(f"{sid} has no HA service status")
        if svc.get("node") != node or svc.get("state") != "started":
            raise ValueError(
                f"{sid} HA status is node={svc.get('node')!r} "
                f"state={svc.get('state')!r}, expected node={node!r} started")
        present = "state" in res
        requested = res["state"] if present else "started"
        if requested not in _RUNNING_HA_STATES:
            raise ValueError(f"{sid} has unexpected requested HA state {requested!r}")
        text = configs.get(vmid)
        if not isinstance(text, str) or not any(
                ln.strip() and not ln.lstrip().startswith("#")
                for ln in text.splitlines()):
            raise ValueError(f"{sid} has missing or unreadable VM config")
        if is_host_bound(text):
            plan.append({"sid": sid, "vmid": vmid, "original_node": node,
                         "original_ha_state": requested,
                         "original_state_present": present})
    return plan


def _stop_snapshot(snap: Any, label: str, sid: str, node: str,
                   state: str) -> tuple:
    """Check one manager_status snapshot of a stop step.

    Requires a non-empty master, a finite numeric timestamp (bools rejected),
    ``node`` exactly 'online', and the SID's service entry on ``node`` with a
    non-empty string uid and exactly ``state``. Returns (master, timestamp, uid).
    """
    if not isinstance(snap, dict):
        raise ValueError(f"{label} manager_status must be a dict")
    master = snap.get("master_node")
    if not isinstance(master, str) or not master:
        raise ValueError(f"{label} has no master_node")
    ts = snap.get("timestamp")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) \
            or not math.isfinite(ts):
        raise ValueError(f"{label} has malformed timestamp {ts!r}")
    nodes = snap.get("node_status")
    if not isinstance(nodes, dict) or nodes.get(node) != "online":
        raise ValueError(f"{label} does not show node {node} online")
    svc = _service_status(snap).get(sid)
    if not isinstance(svc, dict):
        raise ValueError(f"{label} has no HA service status for {sid}")
    if svc.get("node") != node:
        raise ValueError(
            f"{label} places {sid} on node {svc.get('node')!r}, not {node!r}")
    uid = svc.get("uid")
    if not isinstance(uid, str) or not uid:
        raise ValueError(f"{label} has no uid for {sid}")
    if svc.get("state") != state:
        raise ValueError(
            f"{label} {sid} state is {svc.get('state')!r}, expected {state!r}")
    return master, ts, uid


def validate_ha_stop_transition(
    before: Mapping[str, Any],
    requested: Mapping[str, Any],
    stopped: Mapping[str, Any],
    *,
    sid: str,
    node: str,
    resource: Mapping[str, Any],
    guest_node: str,
    guest_state: str,
) -> None:
    """Validate observations consistent with an HA stop, or raise ValueError.

    ``before``, ``requested`` and ``stopped`` are decoded manager_status
    mappings (not the outer envelope), in observation order. They must show
    ``sid`` on ``node`` as ``started``, then ``request_stop``, then ``stopped``,
    with the same nonempty master, strictly increasing timestamps and
    pairwise-distinct uids. ``resource`` must be the HA resource row for
    ``sid`` in state ``stopped`` with a nonempty digest, and the guest must be
    on ``node`` and ``stopped``. Returns None if these observations match; any
    gap raises. Inputs are only read, never mutated.

    Modelled on public Proxmox HA Manager.pm ``next_state_request_stop``, which
    changes ``request_stop`` to ``stopped`` only after a successful LRM result.

    Limitations (the caller must handle these):
    - Snapshots cannot rule out intervening HA transitions or prove causality.
      It does NOT prove the HA workers are quiescent, and it does NOT permit
      starting the guest after the resource is set to ``ignored``. A real
      reboot must be confirmed before a manual restart of an ignored resource.
    - Freshness, durability, operation locking and concurrency control are the
      caller's job. This helper checks none of them.
    - Whether a deployed Proxmox version behaves this way must be validated
      separately. Current task discovery may not expose this contract on every
      version, so missing or unsupported details fail closed here.
    """
    kind, _vmid = _parse_sid(sid)
    if kind != "vm":
        raise ValueError(f"HA stop applies only to QEMU vm SIDs, not {sid!r}")
    if not isinstance(node, str) or not node:
        raise ValueError("node must be a non-empty string")
    if not isinstance(resource, dict) or resource.get("sid") != sid:
        raise ValueError(f"HA resource row must be a dict for {sid}")
    if resource.get("state") != "stopped":
        raise ValueError(
            f"{sid} HA resource state is {resource.get('state')!r}, "
            "expected 'stopped'")
    digest = resource.get("digest")
    if not isinstance(digest, str) or not digest:
        raise ValueError(f"{sid} HA resource has no digest")
    if not isinstance(guest_node, str) or guest_node != node:
        raise ValueError(f"guest is on {guest_node!r}, not {node!r}")
    if not isinstance(guest_state, str) or guest_state != "stopped":
        raise ValueError(f"guest state is {guest_state!r}, expected 'stopped'")

    # One step per observation, checked against the state it must show.
    steps = [
        _stop_snapshot(before, "before", sid, node, "started"),
        _stop_snapshot(requested, "requested", sid, node, "request_stop"),
        _stop_snapshot(stopped, "stopped", sid, node, "stopped"),
    ]
    if len({master for master, _, _ in steps}) != 1:
        raise ValueError("the three snapshots name different master nodes")
    if not steps[0][1] < steps[1][1] < steps[2][1]:
        raise ValueError("snapshot timestamps must strictly increase")
    # Pairwise distinct, not just consecutive, so a repeated uid anywhere fails.
    if len({uid for _, _, uid in steps}) != len(steps):
        raise ValueError(f"{sid} service uid is not distinct across snapshots")

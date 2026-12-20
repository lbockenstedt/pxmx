"""Tracking primitive for one Proxmox maintenance task (callback-driven, no I/O).

The module does no Proxmox, subprocess, file or network work. Every side
effect goes through a caller-supplied callback:

* ``persist(record)`` stores a JSON-safe intent record;
* ``submit()`` starts the Proxmox action and returns its UPID string.

``start_maintenance_task`` writes the intent BEFORE it submits, so a crash
after submit still leaves a record to recover from. ``classify_task_status``
reads a saved record plus one decoded ``/nodes/<node>/tasks/<UPID>/status``
reply and says running, success, failed or unknown. It never submits or
retries.

Caller responsibilities (NOT implemented here):

* ``persist`` must be durable: write, fsync, then return. Otherwise an
  intent can be lost on power loss, and that loss is silent.
* Callers must serialize: one task per record at a time. Two concurrent
  submits for the same guest can both pass their checks.
* Callers must enforce the observed guest and HA postconditions (the guest
  really stopped, moved or started; the HA service is in the expected
  state). A Proxmox ``OK`` exit alone is not proof of that.
* Callers must handle ``unknown``. An intent with no UPID may or may not have
  started a task, and a failed UPID persist leaves exactly that state. Do not
  resubmit automatically: a second migrate or stop can act on a guest that
  already moved.
"""
import copy
import json
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional

SCHEMA_VERSION = 1
KINDS = ("qemu", "lxc")
ACTIONS = ("migrate", "shutdown", "stop", "start")

# The Proxmox worker type each (kind, action) must produce in its UPID. Names
# verified in qemu-server PVE/API2/Qemu.pm and pve-container PVE/API2/LXC/Status.pm
# and LXC.pm. A UPID of any other type fails closed, including the HA wrapper
# types (hastop, hamigrate, ...), so a different action on the same guest
# can never mark this one as complete.
_WORKER_TYPES = {
    "qemu": {"migrate": "qmigrate", "shutdown": "qmshutdown",
             "stop": "qmstop", "start": "qmstart"},
    "lxc": {"migrate": "vzmigrate", "shutdown": "vzshutdown",
            "stop": "vzstop", "start": "vzstart"},
}

RUNNING = "running"
SUCCESS = "success"
FAILED = "failed"
UNKNOWN = "unknown"

# Same node-name shape as pve_cmds.valid_node_name (not imported, per the
# building-block scope). fullmatch keeps a trailing newline from passing.
_NODE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
# User: ASCII letters, digits and ._@!- only ("@" is the realm, "!" marks an API
# token such as root@pam!tok). Slash, whitespace, control characters and
# anything non-ASCII are rejected.
_USER_RE = re.compile(r"[A-Za-z0-9._@!-]+")
_HEX_RE = re.compile(r"[0-9A-Fa-f]+")
_RECORD_KEYS = {"version", "node", "vmid", "kind", "action", "ha_released", "upid"}

Persist = Callable[[Dict[str, Any]], Awaitable[Any]]
Submit = Callable[[], Awaitable[Any]]


def _check_identity(node: Any, vmid: Any, kind: Any, action: Any) -> None:
    """Raise ValueError unless the node, vmid, kind and action are valid."""
    if not isinstance(node, str) or not _NODE_RE.fullmatch(node):
        raise ValueError(f"invalid node name: {node!r}")
    # bool is a subclass of int, so reject it explicitly.
    if type(vmid) is not int or vmid <= 0:
        raise ValueError(f"vmid must be a positive integer: {vmid!r}")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}: {kind!r}")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {ACTIONS}: {action!r}")


def _check_upid(upid: Any, node: str, vmid: int, kind: str, action: str) -> None:
    """Raise ValueError unless ``upid`` is the complete UPID of this exact action.

    Layout: ``UPID:<node>:<pid hex>:<pstart hex>:<starttime hex>:<type>:<vmid>:<user>:``
    The trailing empty segment after the last colon is required. The type must
    be the worker type for (kind, action); any other type fails closed. The user
    may contain "!" for an API token (root@pam!tok).
    """
    if not isinstance(upid, str):
        raise ValueError("UPID must be a string")
    parts = upid.split(":")
    if len(parts) != 9 or parts[0] != "UPID" or parts[8] != "":
        raise ValueError(f"malformed UPID: {upid!r}")
    if parts[1] != node:
        raise ValueError("UPID node does not match the task node")
    if not all(_HEX_RE.fullmatch(p) for p in parts[2:5]):
        raise ValueError("UPID pid/pstart/starttime must be hex")
    if parts[5] != _worker_type(kind, action):
        raise ValueError("UPID type does not match this kind and action")
    if parts[6] != str(vmid):
        raise ValueError("UPID vmid does not match the task vmid")
    if not _USER_RE.fullmatch(parts[7]):
        raise ValueError("UPID user has unsafe characters")


def _worker_type(kind: str, action: str) -> str:
    """The Proxmox worker type for a (kind, action) pair; call only after _check_identity."""
    return _WORKER_TYPES[kind][action]


def _upid_type(upid: str) -> str:
    """The worker type field (fifth colon segment) of a UPID already checked by _check_upid."""
    return upid.split(":")[5]


def _check_ha_released(value: Any) -> None:
    """Raise ValueError unless the caller has asserted the guest is out of HA control.

    The primitive cannot query HA state, so it only enforces the caller's
    explicit ``True``. Anything else (missing, False, truthy non-bool) is refused
    before submit, because an HA-managed guest may be restarted by HA itself.
    """
    if value is not True:
        raise ValueError("the guest must be out of HA control first (ha_released must be True)")



def _check_record(record: Any) -> None:
    """Raise ValueError unless ``record`` is a strictly valid intent record."""
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        raise ValueError("intent record must have exactly the expected keys")
    if type(record["version"]) is not int or record["version"] != SCHEMA_VERSION:
        raise ValueError("unsupported intent record version")
    _check_identity(record["node"], record["vmid"], record["kind"], record["action"])
    _check_ha_released(record["ha_released"])
    if record["upid"] is not None:
        _check_upid(record["upid"], record["node"], record["vmid"],
                    record["kind"], record["action"])


def validate_intent_record(record: Any) -> None:
    """Raise ValueError unless ``record`` is a strictly valid intent record.

    Public so the host-local journal in pve_cmds validates with the same rules
    as the tracker (exact keys, identity, ha_released, UPID bound to this action).
    """
    _check_record(record)


async def start_maintenance_task(node: str, vmid: int, kind: str, action: str, *,
                                 ha_released: bool, persist: Persist, submit: Submit) -> str:
    """Persist the intent, submit the task, then persist its UPID. Return the UPID.

    ``ha_released`` must be True: the caller asserts the guest is already out
    of HA control. This primitive cannot query HA, so it enforces only the
    assertion; the caller must make it true. Order: validate; ``persist`` the
    intent with ``upid: None`` and await it; only then call ``submit()``. Any
    error or cancellation after the first persist leaves that intent in place
    (nothing is cleared). The UPID is validated against this exact identity and
    action before it is persisted or returned.
    """
    # Validate before any callback runs, so bad input never reaches Proxmox.
    _check_identity(node, vmid, kind, action)
    _check_ha_released(ha_released)
    intent: Dict[str, Any] = {"version": SCHEMA_VERSION, "node": node, "vmid": vmid,
                              "kind": kind, "action": action, "ha_released": True,
                              "upid": None}
    # Durable intent first; if this raises, submit is never reached.
    await persist(copy.deepcopy(intent))
    # Any exception here (or CancelledError) propagates; the intent stays as saved.
    upid = await submit()
    _check_upid(upid, node, vmid, kind, action)
    # Only a successful second persist lets us report the task as started.
    await persist({**intent, "upid": upid})
    return upid


def classify_task_status(record: Any, reply: Any) -> str:
    """Classify a saved intent against a decoded task-status object.

    ``reply`` is the task status object itself, as ``pvesh get
    /nodes/<node>/tasks/<UPID>/status --output-format json`` returns it. The
    REST ``{"data": ...}`` envelope, or any other shape, is ``unknown`` (fail
    closed). Returns ``running``, ``success`` (stopped, exitstatus exactly
    ``OK``), ``failed`` (stopped, exitstatus a string that is not blank and not
    ``OK``) or ``unknown``. An invalid ``record`` raises ValueError, because the
    saved intent is then corrupt and not a task result. Never submits or retries.
    """
    _check_record(record)
    if record["upid"] is None:
        return UNKNOWN  # no UPID means we cannot tell which task, if any, ran
    if not isinstance(reply, dict) or "data" in reply:
        return UNKNOWN  # envelopes are not the pvesh shape; fail closed
    # The reply must describe this exact task, not a neighbour's or another action's.
    if reply.get("upid") != record["upid"] or reply.get("node") != record["node"]:
        return UNKNOWN
    if not _same_vmid(reply.get("id"), record["vmid"]):
        return UNKNOWN
    if reply.get("type") != _upid_type(record["upid"]):
        return UNKNOWN
    status = reply.get("status")
    if status == "running":
        return RUNNING
    if status == "stopped":
        exitstatus = reply.get("exitstatus")
        if exitstatus == "OK":
            return SUCCESS
        # Whitespace-only is not a real exit reason, so it stays unknown.
        if isinstance(exitstatus, str) and exitstatus.strip():
            return FAILED
    return UNKNOWN


def _same_vmid(value: Any, vmid: int) -> bool:
    """True when a reply's ``id`` names ``vmid``, as a decimal string or an int (not bool)."""
    if type(value) is int:
        return value == vmid
    return type(value) is str and value == str(vmid)


class MaintenanceTaskFailed(RuntimeError):
    """The Proxmox task stopped with a non-OK exit. Nothing is cleared; the journal is untouched."""


class MaintenanceTaskUncertain(RuntimeError):
    """The outcome is not proven: polls timed out, or the postconditions were not verified True.

    The journal is untouched. The caller must investigate; nothing is resubmitted.
    """


class MaintenanceSubmitRejected(RuntimeError):
    """pvesh did not confirm a task (nonzero or malformed return). The no-UPID intent stays journaled."""


def _check_attempts(attempts: Any) -> None:
    """Raise ValueError unless ``attempts`` is a positive non-bool int."""
    if type(attempts) is not int or attempts <= 0:
        raise ValueError(f"attempts must be a positive integer: {attempts!r}")


Run = Callable[[List[str]], Awaitable[Any]]
ReadStatus = Callable[[str], Awaitable[Any]]
Verify = Callable[[Dict[str, Any]], Awaitable[Any]]
Clear = Callable[[Dict[str, Any]], Awaitable[Any]]
Sleep = Callable[[], Awaitable[Any]]


async def await_maintenance_task(record: Any, *, read_status: ReadStatus,
                                 verify_postconditions: Verify, clear: Clear,
                                 sleep: Sleep, attempts: int) -> str:
    """Poll a saved task UPID to completion, verify it, then clear its intent record.

    Return ``success`` only when the task's own status reads SUCCESS and
    ``verify_postconditions(copy)`` returns exactly ``True``; only then is
    ``clear(copy)`` called. Nothing is submitted, retried or cleared otherwise.

    * ``record`` must pass ``validate_intent_record`` and have a non-None UPID,
      or ValueError is raised before any callback runs. A missing UPID is never
      cleared: it may or may not have started a task.
    * ``attempts`` must be a positive non-bool int, or ValueError (no callbacks).
    * Each poll calls ``read_status(upid)``, then classifies its reply with
      ``classify_task_status``. RUNNING and UNKNOWN both sleep (``await sleep()``)
      and poll again, but only when another poll remains, so the last poll is
      never followed by a sleep.
    * FAILED raises ``MaintenanceTaskFailed`` at once. Running out of polls, or
      a postcondition result other than ``True``, raises
      ``MaintenanceTaskUncertain``. Both leave the journal untouched.
    * Each callback gets its own deep copy of the record, so a callback cannot
      change the record this function uses. The record passed to
      ``verify_postconditions`` and ``clear`` is a snapshot taken at entry.
    * Any exception or cancellation from a callback propagates unchanged and no
      later callback runs. Nothing is masked.

    Caller responsibilities (NOT implemented here): hold one operation lock
    across the check, the polling, the postcondition verification and the
    clear, so no other submit or clear of this guest can interleave. ``clear``
    and any persist the caller wires in must write, fsync and revalidate the
    exact record they are given, not a record they re-read. ``verify_postconditions``
    must observe the real guest and HA state (guest stopped, moved or started;
    HA in the expected state); a Proxmox OK exit alone is not proof.
    """
    # Validate everything before the first callback, so bad input never reaches Proxmox.
    validate_intent_record(record)
    if record["upid"] is None:
        raise ValueError("intent has no UPID: cannot tell which task ran; not clearing it")
    _check_attempts(attempts)
    # Snapshot once; callbacks only ever receive deep copies of this.
    snapshot = copy.deepcopy(record)
    upid = snapshot["upid"]
    for attempt in range(attempts):
        status = classify_task_status(snapshot, await read_status(upid))
        if status == FAILED:
            raise MaintenanceTaskFailed(f"task {upid} failed")
        if status == SUCCESS:
            break
        # RUNNING or UNKNOWN: sleep only if another poll is still to come.
        if attempt + 1 < attempts:
            await sleep()
    else:
        raise MaintenanceTaskUncertain(f"task {upid} not finished after {attempts} polls")
    # The guest and HA state must be verified by the caller; only True counts.
    if await verify_postconditions(copy.deepcopy(snapshot)) is not True:
        raise MaintenanceTaskUncertain(f"postconditions for task {upid} not verified")
    await clear(copy.deepcopy(snapshot))
    return SUCCESS


def guest_task_argv(node: Any, vmid: Any, kind: Any, action: Any, *,
                    target: Any = None, shutdown_timeout: Any = None) -> list:
    """Return the pvesh argv that starts one guest action; pure, no I/O, no shell.

    The argv is ``pvesh create <path> [flags] --output-format json``. Start,
    stop and shutdown use ``/nodes/<node>/<kind>/<vmid>/status/<action>``.
    Migrate uses ``/nodes/<node>/<kind>/<vmid>/migrate`` with ``--target``
    (a node name other than the source) and ``--online 1`` for qemu or
    ``--restart 1`` for lxc, because an LXC cannot migrate live.
    ``shutdown_timeout`` (a non-negative int, not bool) adds ``--timeout`` and is
    allowed only for shutdown; ``target`` is allowed only for migrate. Any other
    input raises ValueError before an argv is built.
    """
    # Identity first: the path is built from these values.
    _check_identity(node, vmid, kind, action)
    if action == "migrate":
        if not isinstance(target, str) or not _NODE_RE.fullmatch(target):
            raise ValueError(f"migrate needs a valid target node name: {target!r}")
        if target == node:
            raise ValueError("migrate target must differ from the source node")
        # qemu keeps running with --online; LXC is restarted with --restart.
        flag = "--online" if kind == "qemu" else "--restart"
        extra = ["--target", target, flag, "1"]
        path = f"/nodes/{node}/{kind}/{vmid}/migrate"
    else:
        if target is not None:
            raise ValueError("target applies only to migrate")
        extra = []
        path = f"/nodes/{node}/{kind}/{vmid}/status/{action}"
    if shutdown_timeout is not None:
        if action != "shutdown":
            raise ValueError("shutdown_timeout applies only to shutdown")
        # bool is a subclass of int, so reject it explicitly.
        if type(shutdown_timeout) is not int or shutdown_timeout < 0:
            raise ValueError(f"shutdown_timeout must be a non-negative integer: {shutdown_timeout!r}")
        extra += ["--timeout", str(shutdown_timeout)]
    return ["pvesh", "create", path, *extra, "--output-format", "json"]


def parse_submitted_upid(raw: Any, node: Any, vmid: Any, kind: Any, action: Any) -> str:
    """Return the UPID from pvesh's raw output, which must be a UTF-8 JSON string.

    ``raw`` must be bytes holding one JSON string (pvesh ``--output-format json``
    prints the UPID that way). There is no plain-text fallback: any other output
    raises ValueError. The decoded UPID must pass the same exact check as
    ``start_maintenance_task`` for this node, vmid, kind and action, so a UPID
    of another action or an HA wrapper type is rejected.
    """
    _check_identity(node, vmid, kind, action)
    if not isinstance(raw, bytes):
        raise ValueError("pvesh output must be bytes")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("pvesh output is not UTF-8") from exc
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise ValueError("pvesh output is not JSON") from exc
    if not isinstance(value, str):
        raise ValueError("pvesh output must be a JSON string holding the UPID")
    _check_upid(value, node, vmid, kind, action)
    return value


async def execute_maintenance_task(node: Any, vmid: Any, kind: Any, action: Any, *,
                                   ha_released: Any, target: Any = None,
                                   shutdown_timeout: Any = None, run: Run,
                                   persist: Persist, read_status: ReadStatus,
                                   verify_postconditions: Verify, clear: Clear,
                                   sleep: Sleep, attempts: Any) -> str:
    """Journal, submit, record the UPID, poll, verify and clear one guest task.

    Order: build the argv with ``guest_task_argv`` and check ``attempts`` and
    ``ha_released`` BEFORE anything is persisted, so bad input journals nothing
    and runs nothing. Then ``start_maintenance_task`` persists the no-UPID
    intent and calls ``run(argv)``, which returns ``(rc, stdout, stderr)``. The
    run counts as submitted only when ``rc`` is exactly int 0 (else
    ``MaintenanceSubmitRejected``) and ``stdout`` parses through
    ``parse_submitted_upid`` (else ValueError). Then the exact UPID is persisted,
    and ``await_maintenance_task`` polls it, verifies the postconditions and
    clears the journal. Returns ``success`` only after all of those.

    Any failure leaves the journal as far as it got: a no-UPID intent when the
    submit outcome is unknown, or the UPID record when the task did not finish
    or was not verified. Nothing is resubmitted, and exceptions and cancellation
    propagate unmasked.

    Caller responsibilities (NOT enforced here): hold the operation lock from
    before this call until the clear finishes, and establish HA release
    (``ha_released`` is only checked for ``True``, not verified against HA).
    ``run``, ``persist`` and ``clear`` must persist durably and revalidate the
    exact record they are given.
    """
    # Build and check everything before the first persist: bad input must not journal anything.
    argv = guest_task_argv(node, vmid, kind, action, target=target, shutdown_timeout=shutdown_timeout)
    _check_attempts(attempts)
    _check_ha_released(ha_released)

    async def submit() -> str:
        """Run pvesh once; return its UPID only when rc is exactly 0 and the output parses."""
        result = await run(list(argv))  # a copy, so run cannot change the argv
        if not isinstance(result, tuple) or len(result) != 3:
            raise MaintenanceSubmitRejected("run must return (rc, stdout, stderr)")
        rc, stdout, _stderr = result
        if type(rc) is not int or rc != 0:
            raise MaintenanceSubmitRejected(f"pvesh did not succeed (rc={rc!r}); no task is confirmed")
        return parse_submitted_upid(stdout, node, vmid, kind, action)

    # Persists the intent, submits once, then persists the exact UPID.
    upid = await start_maintenance_task(node, vmid, kind, action, ha_released=ha_released,
                                        persist=persist, submit=submit)
    record = {"version": SCHEMA_VERSION, "node": node, "vmid": vmid, "kind": kind,
              "action": action, "ha_released": True, "upid": upid}
    return await await_maintenance_task(record, read_status=read_status,
                                        verify_postconditions=verify_postconditions,
                                        clear=clear, sleep=sleep, attempts=attempts)

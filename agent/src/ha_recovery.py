"""Validated recovery state for host-bound HA VMs.

This module only validates and advances records. It performs no I/O and does
not verify Proxmox state: callers must persist each intent before acting and
verify every guest and HA postcondition before advancing past it.
"""

import copy
import re
import uuid


_NODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}")
_SID = re.compile(r"vm:[1-9][0-9]{0,8}")
_DIGEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9+/=_-]{0,255}")
_RESOURCE_KEYS = {"sid", "original_state", "state_present", "digest", "phase"}
_RECORD_KEYS = {"version", "node", "boot_id", "new_boot_id", "phase", "resources"}
_PRE_REBOOT = ("planned", "stop_pending", "stopped", "ignore_pending", "ignored")
_POST_REBOOT = ("start_pending", "started", "restore_pending", "restored")
_RESOURCE_NEXT = {
    "planned": "stop_pending",
    "stop_pending": "stopped",
    "stopped": "ignore_pending",
    "ignore_pending": "ignored",
    "ignored": "start_pending",
    "start_pending": "started",
    "started": "restore_pending",
    "restore_pending": "restored",
}


def _boot_id(value):
    """Return whether value is a canonical, lowercase kernel boot UUID."""
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def resource_update_argv(sid, digest, *, state=None, remove_state=False):
    """Build a digest-guarded HA resource update without invoking it.

    Set one of the supported states, or remove the state property to restore
    an originally absent value. Never silently omit the concurrency digest.
    """
    if not isinstance(sid, str) or not _SID.fullmatch(sid):
        raise ValueError("invalid HA VM resource ID")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("invalid HA configuration digest")
    if type(remove_state) is not bool:
        raise ValueError("remove_state must be a boolean")
    if remove_state:
        if state is not None:
            raise ValueError("cannot set and remove HA state together")
        change = ["--delete", "state"]
    else:
        if state not in ("started", "enabled", "stopped", "ignored"):
            raise ValueError("invalid requested HA state")
        change = ["--state", state]
    return ["pvesh", "set", f"/cluster/ha/resources/{sid}", *change,
            "--digest", digest, "--output-format", "json"]


def create_recovery(node, boot_id, plan, ha_resources):
    """Build a recovery record from a PCI plan and fresh HA configuration.

    The caller must independently verify node identity, guest location, PCI
    binding, and freshness. A changed or missing original HA setting is
    rejected; the returned record must be saved before any external change.
    """
    if not isinstance(plan, list) or not plan or not isinstance(ha_resources, list):
        raise ValueError("HA recovery requires a nonempty plan and resource list")
    resources = {}
    for row in ha_resources:
        if not isinstance(row, dict) or not isinstance(row.get("sid"), str):
            raise ValueError("invalid HA resource row")
        sid = row["sid"]
        if sid in resources:
            raise ValueError("duplicate HA resource")
        resources[sid] = row
    entries = []
    for item in plan:
        if not isinstance(item, dict):
            raise ValueError("invalid HA recovery plan row")
        sid = item.get("sid")
        if not isinstance(sid, str) or not _SID.fullmatch(sid):
            raise ValueError("invalid planned HA VM")
        if type(item.get("vmid")) is not int or sid != f"vm:{item['vmid']}":
            raise ValueError(f"{sid}: plan VM ID does not match")
        if item.get("original_node") != node:
            raise ValueError(f"{sid}: plan node does not match")
        resource = resources.get(sid)
        if resource is None:
            raise ValueError(f"{sid}: HA configuration is missing")
        present = item.get("original_state_present")
        original = item.get("original_ha_state")
        if type(present) is not bool or original not in ("started", "enabled"):
            raise ValueError(f"{sid}: invalid original HA state")
        if ("state" in resource) != present or (
            present and resource["state"] != original
        ) or (not present and original != "started"):
            raise ValueError(f"{sid}: HA configuration changed after planning")
        digest = resource.get("digest")
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError(f"{sid}: invalid HA configuration digest")
        entries.append({"sid": sid, "original_state": original if present else None,
                        "state_present": present, "digest": digest, "phase": "planned"})
    record = {"version": 1, "node": node, "boot_id": boot_id, "new_boot_id": None,
              "phase": "preparing", "resources": entries}
    validate_recovery_record(record)
    return record


def validate_recovery_record(record):
    """Reject malformed or internally inconsistent HA recovery records.

    A valid record alone does not establish that its Proxmox observations were
    correct, its write was durable, or any task has completed.
    """
    if not isinstance(record, dict) or set(record) != _RECORD_KEYS:
        raise ValueError("invalid recovery record keys")
    if type(record["version"]) is not int or record["version"] != 1:
        raise ValueError("unsupported recovery record version")
    if not isinstance(record["node"], str) or not _NODE.fullmatch(record["node"]):
        raise ValueError("invalid recovery node")
    if not _boot_id(record["boot_id"]):
        raise ValueError("invalid original boot ID")
    phase = record["phase"]
    if phase not in ("preparing", "ready", "reboot_pending", "rebooted", "complete"):
        raise ValueError("invalid recovery phase")
    new_boot = record["new_boot_id"]
    if phase in ("preparing", "ready", "reboot_pending"):
        if new_boot is not None:
            raise ValueError("unexpected new boot ID")
    elif not _boot_id(new_boot) or new_boot == record["boot_id"]:
        raise ValueError("reboot was not confirmed by a different boot ID")
    resources = record["resources"]
    if not isinstance(resources, list) or not resources:
        raise ValueError("recovery requires at least one resource")
    seen = set()
    for resource in resources:
        if not isinstance(resource, dict) or set(resource) != _RESOURCE_KEYS:
            raise ValueError("invalid recovery resource keys")
        sid = resource["sid"]
        if not isinstance(sid, str) or not _SID.fullmatch(sid) or sid in seen:
            raise ValueError("invalid or duplicate recovery resource")
        seen.add(sid)
        present, original = resource["state_present"], resource["original_state"]
        if type(present) is not bool or (
            (present and original not in ("started", "enabled"))
            or (not present and original is not None)
        ):
            raise ValueError(f"{sid}: invalid original HA state")
        if not isinstance(resource["digest"], str) or not _DIGEST.fullmatch(resource["digest"]):
            raise ValueError(f"{sid}: invalid HA configuration digest")
        step = resource["phase"]
        if step not in _PRE_REBOOT + _POST_REBOOT:
            raise ValueError(f"{sid}: invalid resource phase")
        if phase == "preparing" and step not in _PRE_REBOOT:
            raise ValueError(f"{sid}: post-reboot phase before reboot")
        if phase in ("ready", "reboot_pending") and step != "ignored":
            raise ValueError(f"{sid}: reboot requested before HA release")
        if phase in ("rebooted", "complete") and step not in ("ignored",) + _POST_REBOOT:
            raise ValueError(f"{sid}: invalid post-reboot phase")
        if phase == "complete" and step != "restored":
            raise ValueError(f"{sid}: incomplete HA restoration")


def advance_resource(record, sid, next_phase, *, digest):
    """Return a copy advanced by one resource step, or raise without mutation.

    The caller must persist each pending step before dispatch, and verify the
    relevant Proxmox outcome before advancing beyond it. The digest is the
    current HA configuration digest associated with that observation or intent.
    """
    validate_recovery_record(record)
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("invalid HA configuration digest")
    result = copy.deepcopy(record)
    matches = [r for r in result["resources"] if r["sid"] == sid]
    if len(matches) != 1:
        raise ValueError("resource is not in this recovery")
    resource = matches[0]
    if _RESOURCE_NEXT.get(resource["phase"]) != next_phase:
        raise ValueError("invalid resource transition")
    if next_phase in _POST_REBOOT and result["phase"] != "rebooted":
        raise ValueError("cannot restart or restore before confirmed reboot")
    if next_phase in _PRE_REBOOT and result["phase"] != "preparing":
        raise ValueError("cannot prepare a resource after reboot dispatch")
    resource["phase"] = next_phase
    resource["digest"] = digest
    validate_recovery_record(result)
    return result


def arm_reboot(record):
    """Mark the host ready only after all recorded resources are ignored."""
    validate_recovery_record(record)
    if record["phase"] != "preparing" or any(
        r["phase"] != "ignored" for r in record["resources"]
    ):
        raise ValueError("resources are not all ready for reboot")
    result = copy.deepcopy(record)
    result["phase"] = "ready"
    validate_recovery_record(result)
    return result


def mark_reboot_dispatch(record):
    """Mark reboot dispatch as uncertain; persist this before sending it.

    Once this record exists, a reboot must not be sent again automatically:
    the previous dispatch may have happened even if no reply was received.
    """
    validate_recovery_record(record)
    if record["phase"] != "ready":
        raise ValueError("host is not ready for reboot dispatch")
    result = copy.deepcopy(record)
    result["phase"] = "reboot_pending"
    validate_recovery_record(result)
    return result


def confirm_reboot(record, new_boot_id):
    """Return a record with a different boot ID after reboot intent is persisted.

    The caller must read the ID from the same original host and verify its
    identity; a UUID supplied to this function is not itself proof of that.
    """
    validate_recovery_record(record)
    if record["phase"] != "reboot_pending":
        raise ValueError("no reboot intent is pending")
    result = copy.deepcopy(record)
    result["phase"] = "rebooted"
    result["new_boot_id"] = new_boot_id
    validate_recovery_record(result)
    return result


def complete_recovery(record):
    """Return a completed record only after every resource is restored."""
    validate_recovery_record(record)
    if record["phase"] != "rebooted" or any(
        r["phase"] != "restored" for r in record["resources"]
    ):
        raise ValueError("recovery is not complete")
    result = copy.deepcopy(record)
    result["phase"] = "complete"
    validate_recovery_record(result)
    return result


def validate_recovery_successor(previous, current):
    """Reject writes that skip a step or alter a saved recovery identity.

    The storage layer must compare ``previous`` against the record currently
    on disk while holding its write lock. These checks do not prove external
    Proxmox state; they prevent a caller from accidentally skipping an intent.
    """
    validate_recovery_record(current)
    if previous is None:
        if current["phase"] != "preparing" or any(
            r["phase"] != "planned" for r in current["resources"]
        ):
            raise ValueError("a new recovery must start with planned resources")
        return
    validate_recovery_record(previous)
    if current["phase"] != previous["phase"]:
        phase = current["phase"]
        if phase == "ready":
            expected = arm_reboot(previous)
        elif phase == "reboot_pending":
            expected = mark_reboot_dispatch(previous)
        elif phase == "rebooted":
            expected = confirm_reboot(previous, current["new_boot_id"])
        elif phase == "complete":
            expected = complete_recovery(previous)
        else:
            raise ValueError("invalid recovery phase transition")
        if current != expected:
            raise ValueError("recovery phase transition changed unrelated data")
        return
    old_resources, new_resources = previous["resources"], current["resources"]
    if len(old_resources) != len(new_resources):
        raise ValueError("recovery resource set changed")
    changed = [
        (old, new) for old, new in zip(old_resources, new_resources) if old != new
    ]
    if len(changed) != 1:
        raise ValueError("exactly one resource must advance")
    old, new = changed[0]
    expected = advance_resource(previous, old["sid"], new["phase"], digest=new["digest"])
    if current != expected:
        raise ValueError("resource transition changed unrelated data")

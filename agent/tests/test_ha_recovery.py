"""HA recovery state validation; no Proxmox or filesystem operations."""

import copy
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "ha_recovery", Path(__file__).resolve().parent.parent / "src" / "ha_recovery.py"
)
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)

BOOT = "238fb6b5-4323-4afd-961a-7aa61d8e0237"
NEW_BOOT = "412cd0c1-bc61-442b-8b2e-fb37b743ac11"


def record():
    """Make one host's planned recovery for two HA VMs."""
    return {
        "version": 1,
        "node": "pve1",
        "boot_id": BOOT,
        "new_boot_id": None,
        "phase": "preparing",
        "resources": [
            {"sid": "vm:100", "original_state": None, "state_present": False,
             "digest": "digest-1", "phase": "planned"},
            {"sid": "vm:101", "original_state": "enabled", "state_present": True,
             "digest": "digest-1", "phase": "planned"},
        ],
    }


def ready_for_reboot():
    """Advance both resources through their pre-reboot steps."""
    value = record()
    for sid in ("vm:100", "vm:101"):
        for phase in ("stop_pending", "stopped", "ignore_pending", "ignored"):
            value = recovery.advance_resource(value, sid, phase, digest="digest-2")
    return value


def test_resource_update_always_has_a_digest_and_exact_change():
    assert recovery.resource_update_argv("vm:100", "abc", state="stopped") == [
        "pvesh", "set", "/cluster/ha/resources/vm:100", "--state", "stopped",
        "--digest", "abc", "--output-format", "json",
    ]
    assert recovery.resource_update_argv("vm:100", "def", remove_state=True) == [
        "pvesh", "set", "/cluster/ha/resources/vm:100", "--delete", "state",
        "--digest", "def", "--output-format", "json",
    ]


def test_create_recovery_snapshots_original_state_and_digest():
    plan = [{"sid": "vm:100", "vmid": 100, "original_node": "pve1",
             "original_ha_state": "started", "original_state_present": False},
            {"sid": "vm:101", "vmid": 101, "original_node": "pve1",
             "original_ha_state": "enabled", "original_state_present": True}]
    resources = [{"sid": "vm:100", "digest": "abc"},
                 {"sid": "vm:101", "state": "enabled", "digest": "abc"}]
    original_plan, original_resources = copy.deepcopy(plan), copy.deepcopy(resources)
    state = recovery.create_recovery("pve1", BOOT, plan, resources)
    assert state["resources"] == [
        {"sid": "vm:100", "original_state": None, "state_present": False,
         "digest": "abc", "phase": "planned"},
        {"sid": "vm:101", "original_state": "enabled", "state_present": True,
         "digest": "abc", "phase": "planned"},
    ]
    assert plan == original_plan and resources == original_resources


@pytest.mark.parametrize("changes", [
    {"state": "stopped"},
    {"digest": ""},
    {"sid": "vm:101"},
])
def test_create_recovery_refuses_changed_or_missing_ha_configuration(changes):
    plan = [{"sid": "vm:100", "vmid": 100, "original_node": "pve1",
             "original_ha_state": "started", "original_state_present": False}]
    resource = {"sid": "vm:100", "digest": "abc"}
    resource.update(changes)
    with pytest.raises(ValueError):
        recovery.create_recovery("pve1", BOOT, plan, [resource])


@pytest.mark.parametrize("sid,digest,state,remove", [
    ("ct:100", "abc", "stopped", False),
    ("vm:01", "abc", "stopped", False),
    ("vm:100", "", "stopped", False),
    ("vm:100", "--other", "stopped", False),
    ("vm:100", "abc\n", "stopped", False),
    ("vm:100", "abc", "disabled", False),
    ("vm:100", "abc", "stopped", True),
    ("vm:100", "abc", None, 1),
])
def test_invalid_ha_update_is_refused(sid, digest, state, remove):
    with pytest.raises(ValueError):
        recovery.resource_update_argv(sid, digest, state=state, remove_state=remove)


def test_full_recovery_preserves_original_data():
    original = record()
    snapshot = copy.deepcopy(original)
    state = ready_for_reboot()
    state = recovery.arm_reboot(state)
    state = recovery.mark_reboot_dispatch(state)
    state = recovery.confirm_reboot(state, NEW_BOOT)
    for sid in ("vm:100", "vm:101"):
        for phase in ("start_pending", "started", "restore_pending", "restored"):
            state = recovery.advance_resource(state, sid, phase, digest="digest-3")
    result = recovery.complete_recovery(state)
    assert result["phase"] == "complete"
    assert result["node"] == "pve1"
    assert result["resources"][0]["original_state"] is None
    assert result["resources"][1]["original_state"] == "enabled"
    assert original == snapshot


def test_no_reboot_until_every_resource_is_ignored():
    state = record()
    for phase in ("stop_pending", "stopped", "ignore_pending", "ignored"):
        state = recovery.advance_resource(state, "vm:100", phase, digest="d")
    with pytest.raises(ValueError):
        recovery.arm_reboot(state)


@pytest.mark.parametrize("boot", [BOOT, None, "", "not-a-uuid", BOOT.upper()])
def test_new_boot_id_must_be_valid_and_different(boot):
    with pytest.raises(ValueError):
        recovery.confirm_reboot(recovery.mark_reboot_dispatch(
            recovery.arm_reboot(ready_for_reboot())), boot)


def test_no_guest_restart_before_verified_reboot():
    state = ready_for_reboot()
    with pytest.raises(ValueError):
        recovery.advance_resource(state, "vm:100", "start_pending", digest="d")
    state = recovery.arm_reboot(state)
    with pytest.raises(ValueError):
        recovery.advance_resource(state, "vm:100", "start_pending", digest="d")


def test_incomplete_or_repeated_transitions_are_refused():
    original = record()
    for sid, phase in (("vm:100", "stopped"), ("vm:999", "stop_pending")):
        with pytest.raises(ValueError):
            recovery.advance_resource(original, sid, phase, digest="d")
    with pytest.raises(ValueError):
        recovery.advance_resource(original, "vm:100", "stop_pending", digest="")
    with pytest.raises(ValueError):
        recovery.complete_recovery(recovery.confirm_reboot(
            recovery.mark_reboot_dispatch(recovery.arm_reboot(ready_for_reboot())), NEW_BOOT
        ))
    assert original == record()


def test_successors_must_advance_one_step_without_changing_identity():
    before = record()
    recovery.validate_recovery_successor(None, before)
    after = recovery.advance_resource(before, "vm:100", "stop_pending", digest="d2")
    recovery.validate_recovery_successor(before, after)
    corrupt = copy.deepcopy(after)
    corrupt["node"] = "pve2"
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(before, corrupt)
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(None, after)
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(before, before)
    altered = copy.deepcopy(after)
    altered["resources"][1]["digest"] = "changed"
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(before, altered)


def test_successors_enforce_reboot_and_restoration_sequence():
    state = ready_for_reboot()
    ready = recovery.arm_reboot(state)
    recovery.validate_recovery_successor(state, ready)
    pending = recovery.mark_reboot_dispatch(ready)
    recovery.validate_recovery_successor(ready, pending)
    booted = recovery.confirm_reboot(pending, NEW_BOOT)
    recovery.validate_recovery_successor(pending, booted)
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(ready, booted)
    with pytest.raises(ValueError):
        recovery.mark_reboot_dispatch(pending)
    tampered = copy.deepcopy(booted)
    tampered["resources"][0]["original_state"] = "started"
    tampered["resources"][0]["state_present"] = True
    with pytest.raises(ValueError):
        recovery.validate_recovery_successor(pending, tampered)


@pytest.mark.parametrize("change", [
    lambda r: r.update(version=True),
    lambda r: r.update(node="../pve1"),
    lambda r: r.update(boot_id="invalid"),
    lambda r: r.update(new_boot_id=NEW_BOOT),
    lambda r: r.update(phase="complete"),
    lambda r: r.update(resources=[]),
    lambda r: r["resources"].append(copy.deepcopy(r["resources"][0])),
    lambda r: r["resources"][0].update(sid="ct:100"),
    lambda r: r["resources"][0].update(sid="vm:0100"),
    lambda r: r["resources"][0].update(state_present=1),
    lambda r: r["resources"][0].update(original_state="stopped", state_present=True),
    lambda r: r["resources"][0].update(original_state="started", state_present=False),
    lambda r: r["resources"][0].update(digest=" "),
    lambda r: r["resources"][0].update(phase="started"),
    lambda r: r["resources"][0].update(extra=True),
])
def test_invalid_or_inconsistent_records_fail_closed(change):
    state = record()
    change(state)
    with pytest.raises(ValueError):
        recovery.validate_recovery_record(state)

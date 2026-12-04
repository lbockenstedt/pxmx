"""Regression tests for local VM ownership of USB/IP-exported dongles."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src import cs_sim, pve_cmds, remote_usb
from src import usb_provision as up


@pytest.mark.parametrize("include_exported,exported_count,expected", [
    (True, 10, 11), (False, 10, 1), (False, 0, 11),
])
def test_physical_discovery_preserves_exports_but_local_discovery_excludes_them(
        monkeypatch, include_exported, exported_count, expected):
    """Raw export discovery stays complete; local scans see only usable buses."""
    buses = [f"1-{index}" for index in range(1, 12)]
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set(buses[:exported_count]))
    monkeypatch.setattr(up.os, "listdir", lambda _: buses)
    monkeypatch.setattr(up.os.path, "isdir", lambda _: True)
    monkeypatch.setattr(up, "_read_sysfs", lambda path: (
        "0bda" if path.endswith("/idVendor") else
        "8176" if path.endswith("/idProduct") else "Adapter"))

    present = up.scan_present_dongles(
        {"0bda:8176"}, include_exported=include_exported)

    assert len(present) == expected
    assert "1-11" in present


@pytest.fixture
def teardown_host(monkeypatch):
    """Provide live VM configs without touching real Proxmox or saved USB state."""
    agent = SimpleNamespace(
        config={"client_simulation": {"protected_vmids": [90003]}}, cs_enabled=True)
    configs = {
        90001: {"usb1": "host=1-1,usb3=1"},
        90002: {"usb0": "host=1-2"},
        90003: {"usb0": "host=1-1"},
        90004: {"usb0": "host=1-1", "template": "1"},
        101: {"usb0": "host=1-1"},
    }
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"1-1"})
    monkeypatch.setattr(pve_cmds, "list_qemu_vmids",
                        AsyncMock(return_value=list(configs)))
    monkeypatch.setattr(pve_cmds, "qm_config", AsyncMock(side_effect=configs.__getitem__))
    destroy = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(cs_sim, "destroy_vm", destroy)
    return agent, destroy


def test_teardown_checks_actual_usb_config_and_preserves_protected_guests(teardown_host):
    """Only the mutable CS guest using an exported bus is stopped and destroyed."""
    agent, destroy = teardown_host

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90001]

    destroy.assert_awaited_once_with(
        agent, 90001, bus="1-1", protected={90003})


def test_teardown_failure_is_visible_and_retry_does_not_depend_on_saved_state(
        teardown_host, caplog):
    """Even an orphaned failure remains retryable from its live QEMU config."""
    agent, destroy = teardown_host
    destroy.side_effect = [
        {"ok": False, "orphaned": True, "reason": "disk busy"}, {"ok": True},
    ]

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == []
    assert agent._remote_usb_teardown_failures == {"90001": "disk busy"}
    assert "retrying next pass" in caplog.text
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90001]
    assert agent._remote_usb_teardown_failures == {}
    assert destroy.await_count == 2
    assert pve_cmds.list_qemu_vmids.await_count == 2


def test_failed_teardown_does_not_prevent_other_exported_guests_being_removed(
        teardown_host, monkeypatch):
    """One locked VM cannot prevent another conflicting VM from being retired."""
    agent, destroy = teardown_host
    monkeypatch.setattr(
        pve_cmds, "qm_config", AsyncMock(return_value={"usb0": "host=1-1"}))
    monkeypatch.setattr(
        pve_cmds, "list_qemu_vmids", AsyncMock(return_value=[90001, 90002]))
    destroy.side_effect = [{"ok": False, "reason": "VM is locked"}, {"ok": True}]

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002]

    assert agent._remote_usb_teardown_failures == {"90001": "VM is locked"}
    assert destroy.await_count == 2


@pytest.mark.parametrize("enabled,exports", [(True, set()), (False, {"1-1"})])
def test_teardown_without_exports_or_cs_role_does_not_inspect_vms(monkeypatch, enabled, exports):
    """Only CS hosts with actual USB/IP bindings need guest inspection."""
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: exports)
    listing = AsyncMock()
    monkeypatch.setattr(pve_cmds, "list_qemu_vmids", listing)

    assert asyncio.run(up._teardown_exported_usb_vms(
        SimpleNamespace(cs_enabled=enabled))) == []
    listing.assert_not_awaited()


def test_imported_bus_remains_available_to_local_vms(monkeypatch):
    """An importer vhci bus is local-usable unless it is itself re-exported."""
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"1-1"})
    agent = SimpleNamespace(config={})
    asyncio.run(up._require_local_usb("5-1", agent))
    with pytest.raises(RuntimeError, match="exported"):
        asyncio.run(up._require_local_usb("1-1", agent))


@pytest.mark.parametrize("export_phase", ["before_clone", "during_clone", "before_start"])
def test_clone_cannot_reclaim_a_bus_exported_during_provisioning(monkeypatch, export_phase):
    """Recheck ownership before cloning, USB attachment and VM start."""
    exported = {"1-1"} if export_phase == "before_clone" else set()
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set(exported))
    monkeypatch.setattr(up, "_vm_name", lambda _: "sim-90001")
    monkeypatch.setattr(up, "_sim_pool", lambda _: None)

    async def clone(*args, **kwargs):
        """Simulate USB/IP taking the device while a slow template clone runs."""
        if export_phase == "during_clone":
            exported.add("1-1")

    async def configure(vmid, *args, **kwargs):
        """Simulate export beginning after USB configuration but before start."""
        if export_phase == "before_start" and args[0] == "-usb0":
            exported.add("1-1")

    cloning = AsyncMock(side_effect=clone)
    configuring = AsyncMock(side_effect=configure)
    starting = AsyncMock()
    monkeypatch.setattr(pve_cmds, "qm_clone", cloning)
    monkeypatch.setattr(pve_cmds, "qm_set", configuring)
    monkeypatch.setattr(pve_cmds, "qm_start", starting)

    with pytest.raises(RuntimeError, match="exported"):
        asyncio.run(up._clone_and_provision(
            SimpleNamespace(config={}), 90001, "1-1", {}, 100, 1, {}))

    assert cloning.await_count == int(export_phase != "before_clone")
    if export_phase != "before_start":
        assert all(call.args[1] != "-usb0" for call in configuring.await_args_list)
    starting.assert_not_awaited()


@pytest.fixture
def intent_host(monkeypatch):
    """Model QEMU reservations and assignments until each successful destroy."""
    agent = SimpleNamespace(
        cs_enabled=True, _remote_usb_config_synced=True,
        config={
            "client_simulation": {"tenant_id": "test", "protected_vmids": [90004]},
            "remote_usb": {"owner_tenant_id": "test", "exporter": {
                "enabled": True, "address": "10.0.0.1",
                "allowed_clients": ["10.0.0.2"], "vidpids": ["1234:5678"],
            }},
        })
    configs = {
        90001: {},
        90002: {"usb0": "host=1-2"},
        90003: {"usb0": "host=1-3"},
        90004: {"usb0": "host=1-4"},
        90005: {"usb0": "host=1-5", "template": "1"},
        90006: {"usb0": "host=1234:5678"},
        90007: {"usb0": "host=1-7"},
        101: {"usb0": "host=1-6"},
    }
    devices = {f"1-{n}": {"vidpid": "1234:5678"} for n in range(2, 9)}
    assignments = {"1-2": "90002", "1-3": "90003"}
    failures = set()
    attempts = []
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set())
    monkeypatch.setattr(up, "scan_present_dongles",
                        lambda allowed: {k: v for k, v in devices.items()
                                         if v["vidpid"] in allowed})
    monkeypatch.setattr(up, "load_usb_state", lambda: {"bus_to_vmid": assignments})
    monkeypatch.setattr(up, "current_prov_run", lambda: None)
    monkeypatch.setattr(pve_cmds, "list_qemu_vmids",
                        AsyncMock(side_effect=lambda: list(configs)))
    monkeypatch.setattr(pve_cmds, "qm_config",
                        AsyncMock(side_effect=lambda vid: dict(configs[vid])))
    monkeypatch.setattr(remote_usb, "_qemu_reservations", lambda:
                        remote_usb.parse_qemu_usb_reservations([
                            "\n".join(f"{key}: {value}" for key, value in cfg.items())
                            for cfg in configs.values()
                        ]))

    async def destroy(_agent, vid, *, bus, protected):
        """Keep failed reservations; successful destruction removes both records."""
        attempts.append(vid)
        if vid in failures:
            return {"ok": False, "reason": "busy"}
        del configs[vid]
        assignments.pop(bus, None)
        return {"ok": True}

    monkeypatch.setattr(cs_sim, "destroy_vm", AsyncMock(side_effect=destroy))
    return agent, configs, devices, assignments, failures, attempts


def test_intent_retires_reserved_guests_then_exporter_can_bind(intent_host, monkeypatch, caplog):
    """Only managed bus reservations are retired; unrelated reservations still block."""
    agent, configs, _, assignments, _, attempts = intent_host
    # A VID:PID reservation blocks every matching device, without guessed attribution.
    assert remote_usb._present_allowlisted({"1234:5678"}, set(assignments)) == set()
    del configs[90006]
    assert remote_usb._present_allowlisted({"1234:5678"}, set(assignments)) == {"1-8"}

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002, 90003]
    assert attempts == [90002, 90003]
    assert set(configs) == {90001, 90004, 90005, 90007, 101}
    assert "VM 90007 bus 1-7 blocks export: no matching Client-Sim assignment" in caplog.text
    assert remote_usb._present_allowlisted({"1234:5678"}, set(assignments)) == {
        "1-2", "1-3", "1-8"}
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == []
    assert attempts == [90002, 90003]
    bound = set()
    attached = {}
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set(bound))
    monkeypatch.setattr(remote_usb, "_apply_firewall", lambda *_: None)
    monkeypatch.setattr(remote_usb, "_usbip_service", lambda: None)
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_: dict(attached))
    monkeypatch.setattr(remote_usb, "_wait_for_import", lambda key: dict(attached))
    monkeypatch.setattr(
        remote_usb.vhci_capacity, "ensure_capacity",
        lambda _detach_all, run=None: {
            "status": "unsupported", "reason": "test stub", "detached": False,
        },
    )

    def run(command, **kwargs):
        """Simulate USB/IP binding and its importer's device listing."""
        if command[:2] == ["usbip", "bind"]:
            bound.add(command[-1])
        elif command[:2] == ["usbip", "list"]:
            listing = "\n".join(f" {bus}: device (1234:5678)" for bus in sorted(bound))
            return SimpleNamespace(stdout=listing)
        elif command[:2] == ["usbip", "attach"]:
            attached[f"{command[3]}/{command[5]}"] = len(attached)
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(remote_usb, "_run", run)
    count, _ = remote_usb._reconcile_exporter(
        agent.config["remote_usb"]["exporter"], agent, {"bound": []})
    assert count == 3 and bound == {"1-2", "1-3", "1-8"}
    count, importer_state = remote_usb._reconcile_importer(
        [{"address": "10.0.0.1", "vidpids": ["1234:5678"]}], {"attached": {}})
    assert count == 3
    assert set(importer_state["attached"]) == {f"10.0.0.1/{bus}" for bus in bound}


@pytest.mark.parametrize("invalid", [
    "unsynced", "disabled", "empty_allowlist", "empty_peers", "bad_peer",
    "bad_address", "tenant", "no_config",
])
def test_invalid_intent_never_retires_local_guests(intent_host, invalid):
    """No unconfirmed or unsafe exporter configuration authorizes destruction."""
    agent, configs, _, _, _, attempts = intent_host
    remote = agent.config["remote_usb"]
    exporter = remote["exporter"]
    if invalid == "unsynced":
        agent._remote_usb_config_synced = False
    elif invalid == "disabled":
        exporter["enabled"] = False
    elif invalid == "empty_allowlist":
        exporter["vidpids"] = []
    elif invalid == "empty_peers":
        exporter["allowed_clients"] = []
    elif invalid == "bad_peer":
        exporter["allowed_clients"] = ["8.8.8.8"]
    elif invalid == "bad_address":
        exporter["address"] = "invalid"
    elif invalid == "tenant":
        remote["owner_tenant_id"] = "other"
    else:
        agent.config.pop("remote_usb")
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == []
    assert 90002 in configs
    assert not attempts


@pytest.mark.parametrize("change", [
    "revoked", "removed", "protected", "assignment_removed", "assignment_mismatch",
])
def test_intent_and_protection_are_rechecked_after_lock_wait(intent_host, monkeypatch, change):
    """A VM selected before waiting is not deleted on stale authority."""
    agent, configs, _, assignments, _, attempts = intent_host

    @asynccontextmanager
    async def lock(_agent, _vid):
        """Simulate a change arriving while awaiting a VM lock."""
        if change == "revoked":
            agent.config["remote_usb"]["exporter"]["vidpids"] = []
        elif change == "removed":
            agent.config.pop("remote_usb", None)
        elif change == "protected":
            agent.config["client_simulation"]["protected_vmids"] = [90002, 90003, 90004]
        elif change == "assignment_removed":
            assignments.clear()
        else:
            assignments.update({"1-2": "90008", "1-3": "90008"})
        yield

    monkeypatch.setattr(cs_sim, "_vm_lock", lock)
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == []
    assert 90002 in configs and 90003 in configs
    assert not attempts


def test_failed_intent_teardown_stays_reserved_and_retries_other_vms(intent_host):
    """A failed destroy cannot free the QEMU reservation or starve another VM."""
    agent, configs, _, assignments, failures, attempts = intent_host
    del configs[90006]
    failures.add(90002)
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90003]
    assert agent._remote_usb_teardown_failures == {"90002": "busy"}
    assert "1-2" not in remote_usb._present_allowlisted({"1234:5678"}, set(assignments))
    assert "1-3" in remote_usb._present_allowlisted({"1234:5678"}, set(assignments))
    failures.clear()
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002]
    assert attempts == [90002, 90003, 90002]
    assert "1-2" in remote_usb._present_allowlisted({"1234:5678"}, set(assignments))


def test_bound_cleanup_takes_precedence_over_intent_assignment(intent_host, monkeypatch):
    """Keep the original bound-bus cleanup choice when a VM has both kinds."""
    agent, configs, _, _, _, _ = intent_host
    configs[90002]["usb1"] = "host=1-3"
    del configs[90003]
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"1-3"})

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002]
    assert cs_sim.destroy_vm.await_args.kwargs["bus"] == "1-3"


def test_ambiguous_vidpid_reservation_is_not_destroyed(intent_host, caplog):
    """A VID:PID reservation blocks exports without guessing which bus it owns."""
    agent, configs, _, assignments, _, attempts = intent_host
    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002, 90003]
    assert 90006 in configs and 90006 not in attempts
    assert remote_usb._present_allowlisted({"1234:5678"}, set(assignments)) == set()
    assert "VM 90006 has a VID:PID reservation" in caplog.text


def test_untracked_intent_guest_is_not_adopted_then_retired(intent_host, monkeypatch):
    """Export-intended buses cannot turn unrelated guests into CS assignments."""
    from src import usb_state_store

    agent, configs, devices, assignments, _, attempts = intent_host
    state = usb_state_store._new_usb_state()
    state["bus_to_vmid"] = assignments
    monkeypatch.setattr(up, "load_usb_state", lambda: state)
    monkeypatch.setattr(up, "save_usb_state", lambda _: None)
    monkeypatch.setattr(up, "_vm_usb_bus", AsyncMock(return_value="1-7"))
    monkeypatch.setattr(pve_cmds, "is_template", AsyncMock(return_value=False))

    assert asyncio.run(up._teardown_exported_usb_vms(agent)) == [90002, 90003]
    intended = remote_usb.export_intent_busids(agent)
    for _ in range(2):
        assert not asyncio.run(up.reconcile_vm_configs(
            agent, 90000, 99999, devices, 1, {90007}, excluded_buses=intended))
        assert "1-7" not in assignments
        assert asyncio.run(up._teardown_exported_usb_vms(agent)) == []
    assert 90007 in configs and 90007 not in attempts
    assert "1-7" not in remote_usb._present_allowlisted({"1234:5678"}, set(assignments))
    # Ordinary lost-state recovery remains enabled when export intent is absent.
    assert asyncio.run(up.reconcile_vm_configs(agent, 90000, 99999, devices, 1, {90007}))
    assert assignments["1-7"] == "90007"


@pytest.mark.parametrize("phase", ["before_clone", "during_clone", "before_start"])
def test_clone_rechecks_unbound_export_intent(intent_host, monkeypatch, phase):
    """A newly valid export intent blocks USB assignment or start immediately."""
    agent, _, _, _, _, _ = intent_host
    agent._remote_usb_config_synced = phase == "before_clone"
    monkeypatch.setattr(up, "_vm_name", lambda _: "sim-90009")
    monkeypatch.setattr(up, "_sim_pool", lambda _: None)

    async def clone(*args, **kwargs):
        """Turn on exporter intent during cloning."""
        if phase == "during_clone":
            agent._remote_usb_config_synced = True

    async def configure(vmid, *args, **kwargs):
        """Turn on exporter intent after attaching the device."""
        if phase == "before_start" and args[0] == "-usb0":
            agent._remote_usb_config_synced = True

    cloning = AsyncMock(side_effect=clone)
    configuring = AsyncMock(side_effect=configure)
    starting = AsyncMock()
    monkeypatch.setattr(pve_cmds, "qm_clone", cloning)
    monkeypatch.setattr(pve_cmds, "qm_set", configuring)
    monkeypatch.setattr(pve_cmds, "qm_start", starting)
    with pytest.raises(RuntimeError, match="exported"):
        asyncio.run(up._clone_and_provision(agent, 90009, "1-7", {}, 100, 1, {}))
    assert cloning.await_count == int(phase != "before_clone")
    if phase != "before_start":
        assert all(call.args[1] != "-usb0" for call in configuring.await_args_list)
    starting.assert_not_awaited()
    agent._remote_usb_config_synced = False
    asyncio.run(up._require_local_usb("5-1", agent))

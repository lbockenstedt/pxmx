"""Regression tests for local VM ownership of USB/IP-exported dongles."""

import asyncio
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
    asyncio.run(up._require_local_usb("5-1"))
    with pytest.raises(RuntimeError, match="exported"):
        asyncio.run(up._require_local_usb("1-1"))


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

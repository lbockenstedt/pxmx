"""Pure parsing and network-policy tests for the Remote USB agent."""

import subprocess

import pytest

from src import remote_usb
from src import vhci_capacity


@pytest.fixture(autouse=True)
def _stub_vhci_capacity(monkeypatch):
    """Keep importer tests off the host: no marker writes, no modprobe, no sysfs."""
    monkeypatch.setattr(vhci_capacity, "ensure_capacity", lambda detach_all, run=None: {
        "status": "unsupported", "reason": "test stub", "detached": False})
    monkeypatch.setattr(vhci_capacity, "summary", lambda: {"status": "unsupported"})


@pytest.mark.parametrize("exported_count,failed_teardown,intent", [
    (0, False, False), (10, False, False), (11, False, False),
    (10, True, False), (0, False, True),
])
@pytest.mark.parametrize("phy_audit_result", ["ok", "error", "cancelled"])
def test_local_provision_loop_clones_only_nonexported_dongles(
        monkeypatch, caplog, exported_count, failed_teardown, intent, phy_audit_result):
    """Eleven physical dongles with ten exports produce exactly one local VM."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from src import pve_cmds, usb_state_store
    from src import usb_provision as up
    buses = [f"1-{index}" for index in range(1, 12)]
    exported = set(buses[:exported_count])
    state = usb_state_store._new_usb_state()
    if failed_teardown:
        state["bus_to_vmid"]["1-1"] = "90001"
        state["vmid_to_bus"]["90001"] = "1-1"
        state["vidpid_by_bus"] = {"1-1": "0bda:8176"}
        state["missing_since"]["1-1"] = 0
    agent = SimpleNamespace(config={"client_simulation": {"usb_config": {
        "vidpids": ["0bda:8176"], "usb_auto_provision": True,
        "image1_template_id": 100, "missing_timeout": 1,
    }}}, cs_enabled=True, hostname="sim-01")
    if intent:
        agent._remote_usb_config_synced = True
        agent.config["client_simulation"]["tenant_id"] = "test"
        agent.config["remote_usb"] = {"owner_tenant_id": "test", "exporter": {
            "enabled": True, "address": "10.0.0.1", "allowed_clients": ["10.0.0.2"],
            "vidpids": ["0bda:8176"],
        }}
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: exported)
    monkeypatch.setattr(up.os, "listdir", lambda _: buses)
    monkeypatch.setattr(up.os.path, "isdir", lambda _: True)
    monkeypatch.setattr(up, "_read_sysfs", lambda path: (
        "0bda" if path.endswith("/idVendor") else
        "8176" if path.endswith("/idProduct") else "Adapter"))
    monkeypatch.setattr(up, "_refresh_paused", False)
    monkeypatch.setattr(up, "_prov_run", {"running": False, "items": []})
    monkeypatch.setattr(up, "load_usb_state", lambda: state)
    monkeypatch.setattr(up, "save_usb_state", Mock())
    monkeypatch.setattr(up, "_read_quarantine", dict)
    monkeypatch.setattr(up, "prune_ghost_vms", lambda _: False)
    monkeypatch.setattr(up, "reconcile_bus_map", list)
    monkeypatch.setattr(up, "_load_delete_gate_cooldown", lambda: 0)
    monkeypatch.setattr(up.usb_resource_gate, "cpu_samples", list)
    monkeypatch.setattr(up.usb_resource_gate, "mem_samples", list)
    for name in ("_ensure_sim_pool", "reconcile_vm_configs",
                 "release_stale_assignments", "_run_post_prov_retry_queue",
                 "_run_post_prov_reboot_queue", "dongle_health_check_and_recover",
                 "hostname_audit_and_restamp", "_vmid_gap_audit", "_provision_pci_tier"):
        monkeypatch.setattr(up, name, AsyncMock(return_value=0))
    # The periodic PHY audit must not sink the pass: its outcome is parametrized.
    phy_audit = AsyncMock(return_value=0)
    if phy_audit_result == "error":
        phy_audit.side_effect = RuntimeError("test PHY audit failure")
    elif phy_audit_result == "cancelled":
        phy_audit.side_effect = asyncio.CancelledError()
    monkeypatch.setattr(up, "_reconcile_usb_phy_overrides", phy_audit)
    monkeypatch.setattr(up, "_run_delete_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(up, "_resolve_template_vmid", AsyncMock(return_value=100))
    monkeypatch.setattr(up, "scan_dmesg_usb_errors", AsyncMock(return_value={}))
    monkeypatch.setattr(pve_cmds, "list_all_vmids", AsyncMock(return_value=[]))
    monkeypatch.setattr(pve_cmds, "list_qemu_vmids",
                        AsyncMock(return_value=[90001] if failed_teardown else []))
    monkeypatch.setattr(pve_cmds, "qm_config",
                        AsyncMock(return_value={"usb0": "host=1-1"}))
    from src import cs_sim
    destroy = AsyncMock(return_value={"ok": False, "reason": "disk busy"})
    monkeypatch.setattr(cs_sim, "destroy_vm", destroy)
    clone = AsyncMock()
    monkeypatch.setattr(up, "_clone_and_provision", clone)

    if phy_audit_result == "cancelled":
        # Cancellation is not an audit failure: it must propagate, not be swallowed.
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(up.run_provision_loop(agent))
        phy_audit.assert_awaited_once()
        return
    result = asyncio.run(up.run_provision_loop(agent))

    eligible = set() if intent else set(buses) - exported
    assert result["provisioned"] == len(eligible)
    assert {call.args[2] for call in clone.await_args_list} == eligible
    assert up.reconcile_vm_configs.await_args.kwargs["excluded_buses"] == (
        set(buses) if intent else exported)
    up._run_delete_gate.assert_awaited_once()
    # The audit runs once per pass and stamps its throttle, even when it fails.
    phy_audit.assert_awaited_once()
    up._vmid_gap_audit.assert_awaited_once()
    assert agent._last_usb_phy_audit > 0
    if phy_audit_result == "error":
        assert "USB PHY audit failed: test PHY audit failure" in caplog.text
    if failed_teardown:
        assert state["vmid_to_bus"]["90001"] == "1-1"
        assert agent._remote_usb_teardown_failures == {"90001": "disk busy"}
        assert destroy.await_count == 1


def test_export_teardown_runs_with_auto_provision_off_and_no_dongle_config(monkeypatch):
    """Missing clone prerequisites must not suppress exported-VM cleanup."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src import usb_provision as up
    agent = SimpleNamespace(config={"client_simulation": {"usb_config": {
        "usb_auto_provision": False,
    }}})
    teardown = AsyncMock(return_value=[90001])
    monkeypatch.setattr(up, "_refresh_paused", False)
    monkeypatch.setattr(up, "_teardown_exported_usb_vms", teardown)

    result = asyncio.run(up.run_provision_loop(agent))

    teardown.assert_awaited_once_with(agent)
    assert result["torn_down"] == 1


def test_export_teardown_respects_template_refresh_pause(monkeypatch):
    """Template refresh blocks even otherwise unconditional export cleanup."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src import usb_provision as up
    teardown = AsyncMock()
    monkeypatch.setattr(up, "_refresh_paused", True)
    monkeypatch.setattr(up, "_teardown_exported_usb_vms", teardown)
    result = asyncio.run(up.run_provision_loop(
        SimpleNamespace(config={"client_simulation": {}})))
    assert result["reason"] == "template refresh in progress"
    teardown.assert_not_awaited()


@pytest.mark.parametrize("role_status,expected_status", [
    ("active", "partial"), ("partial", "partial"), ("error", "error"),
])
def test_remote_usb_reports_pending_local_teardown_errors(
        monkeypatch, role_status, expected_status):
    """Report cleanup failures without hiding an existing USB/IP role error."""
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    agent = SimpleNamespace(
        config={}, _remote_usb_config_synced=True,
        _remote_usb_teardown_failures={"90001": "disk busy"})
    monkeypatch.setattr(remote_usb, "reconcile", lambda *args: {
        "status": role_status, "message": "importer offline",
    })
    monkeypatch.setattr(remote_usb.asyncio, "sleep",
                        AsyncMock(side_effect=asyncio.CancelledError))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(remote_usb.run_loop(agent))

    assert agent._remote_usb_status["status"] == expected_status
    assert agent._remote_usb_status["message"].startswith("importer offline; ")
    assert agent._remote_usb_status["local_vm_teardown_failures"] == {"90001": "disk busy"}


def test_exporter_keeps_live_exports_while_local_vm_cleanup_is_pending(monkeypatch):
    """Local reservations cannot reclaim an already exported certified bus."""
    from src import usb_provision
    monkeypatch.setattr(usb_provision, "scan_present_dongles", lambda _: {
        "1-1": {"vidpid": "0bda:8176"},
        "1-2": {"vidpid": "0bda:8176"},
    })
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"1-1"})
    monkeypatch.setattr(remote_usb, "_qemu_reservations",
                        lambda: ({"1-1", "1-2"}, set()))
    assert remote_usb._present_allowlisted(
        {"0bda:8176"}, {"1-1", "1-2"}) == {"1-1"}


def test_exporter_reserves_buses_while_local_clones_are_in_flight(monkeypatch):
    """A clone is reserved before its final on-disk USB assignment exists."""
    from types import SimpleNamespace

    from src import usb_provision
    monkeypatch.setattr(usb_provision, "load_usb_state",
                        lambda: {"bus_to_vmid": {"1-1": "90001"}})
    monkeypatch.setattr(usb_provision, "current_prov_run", lambda: {"items": [
        {"bus": "1-2", "status": "provisioning"},
        {"bus": "1-3", "status": "failed"},
    ]})
    assert remote_usb._assigned_busids(
        SimpleNamespace(cs_enabled=True)) == {"1-1", "1-2"}


def test_private_ipv4_accepts_only_rfc1918_hosts():
    """Reject USB/IP endpoints outside private IPv4 space."""
    assert remote_usb._private_ipv4("172.16.4.20") == "172.16.4.20"
    with pytest.raises(ValueError, match="RFC1918"):
        remote_usb._private_ipv4("8.8.8.8")
    with pytest.raises(ValueError, match="RFC1918"):
        remote_usb._private_ipv4("2001:db8::1")


def test_stale_remote_usb_revision_is_filtered_without_dropping_other_config():
    """Ignore old USB state while retaining unrelated current configuration."""
    incoming = {
        "remote_usb_revision": 4,
        "remote_usb": {"exporter": {"enabled": True}},
        "client_simulation": {"enabled": True},
    }

    filtered = remote_usb.filter_stale_remote_usb_config(
        {"remote_usb_revision": 5}, incoming)

    assert filtered == {"client_simulation": {"enabled": True}}


def test_unversioned_remote_usb_cannot_replace_versioned_state():
    """Legacy partial writes cannot overwrite a revisioned USB pairing."""
    filtered = remote_usb.filter_stale_remote_usb_config(
        {"remote_usb_revision": 5},
        {"remote_usb": {"exporter": {"enabled": False}}, "host": "px-new"},
    )
    assert filtered == {"host": "px-new"}


def test_remote_usb_revision_rejects_malformed_values():
    """Reject bools and negative revisions rather than treating them as integers."""
    with pytest.raises(ValueError, match="non-negative integer"):
        remote_usb.filter_stale_remote_usb_config({}, {"remote_usb_revision": True})
    with pytest.raises(ValueError, match="non-negative integer"):
        remote_usb.filter_stale_remote_usb_config({}, {"remote_usb_revision": -1})
    with pytest.raises(ValueError, match="object"):
        remote_usb.filter_stale_remote_usb_config({}, ["invalid"])


def test_export_list_parses_linux_usbip_remote_listing():
    """Read exported bus IDs from the format emitted by usbip list --remote."""
    output = (
        "Exportable USB devices\n"
        "======================\n"
        " - 172.16.4.10\n"
        "        1-2: Realtek Wireless Adapter (0bda:8176)\n"
        "        2-1.3: Other USB Device (dead:beef)\n"
        "        malformed: ignored\n"
    )
    assert remote_usb.parse_export_busids(output) == {"1-2", "2-1.3"}
    assert remote_usb.parse_export_devices(output) == {
        "1-2": "0bda:8176",
        "2-1.3": "dead:beef",
    }


def test_importer_attaches_only_remote_vidpids_in_the_allowlist(monkeypatch):
    """Do not attach remote devices outside the platform-provided allowlist."""
    attached = {}

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "list", "-r"]:
            output = (
                "Exportable USB devices\n"
                "======================\n"
                " - 172.16.4.10\n"
                "        1-2: Certified USB adapter (0bda:8176)\n"
                "        1-3: Uncertified device (dead:beef)\n"
            )
        elif argv[:2] == ["usbip", "port"]:
            output = "".join(
                f"Port {port:02d}: <Port in Use> at High Speed(480Mbps)\n"
                f"    5-{port + 1} -> usbip://{address}:3240/{busid}\n"
                for (address, busid), port in attached.items()
            )
        elif argv[:2] == ["usbip", "attach"]:
            attached[(argv[3], argv[5])] = len(attached)
            output = ""
        else:
            output = ""
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    count, state = remote_usb._reconcile_importer(
        [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
        {"attached": {}},
    )
    assert count == 1
    assert state["attached"] == {"172.16.4.10/1-2": 0}
    assert attached == {("172.16.4.10", "1-2"): 0}


def test_importer_detaches_existing_devices_when_any_source_is_unreachable(monkeypatch):
    """Fail closed when an incomplete source roster cannot verify current imports."""
    current = {"172.16.4.10/1-2": 1}
    commands = []

    def fake_run(argv, **kwargs):
        """Report a certified busy import, then fail discovery on the other source."""
        commands.append(argv)
        if argv[:2] == ["usbip", "port"]:
            output = _import_listing({
                key: ("0bda:8176", port) for key, port in current.items()
            })
            return subprocess.CompletedProcess(argv, 0, output, "")
        if argv[:3] == ["usbip", "list", "-r"]:
            if argv[3] == "172.16.4.11":
                raise RuntimeError("peer offline")
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["usbip", "detach", "-p"]:
            port = int(argv[3])
            current.pop(next(key for key, value in current.items() if value == port), None)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    state = {"attached": {"172.16.4.10/1-2": 1}}

    with pytest.raises(RuntimeError, match="peer offline"):
        remote_usb._reconcile_importer(
            [
                {"address": "172.16.4.10", "vidpids": ["0bda:8176"]},
                {"address": "172.16.4.11", "vidpids": ["0bda:8176"]},
            ],
            state,
        )

    assert ["usbip", "detach", "-p", "1"] in commands
    assert current == {}
    assert state["attached"] == {}


def test_importer_failure_does_not_disable_local_exporter(monkeypatch, tmp_path):
    """A remote importer outage must not revoke this node's working exports."""
    state = {"bound": ["1-2"], "attached": {}}
    monkeypatch.setattr(remote_usb, "_STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(remote_usb, "_load_state", lambda: dict(state))
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(
        remote_usb, "_reconcile_exporter",
        lambda config, agent, current: (1, current),
    )
    monkeypatch.setattr(
        remote_usb, "_reconcile_importer",
        lambda sources, current: (_ for _ in ()).throw(RuntimeError("peer offline")),
    )
    monkeypatch.setattr(remote_usb, "_save_state", lambda current: None)
    monkeypatch.setattr(remote_usb, "_disable_exporter", lambda current: pytest.fail(
        "importer failure must not disable the exporter"
    ))

    status = remote_usb.reconcile(
        {
            "exporter": {
                "enabled": True,
                "address": "172.16.4.10",
                "allowed_clients": ["172.16.4.20"],
                "vidpids": ["0bda:8176"],
            },
            "importer": {"sources": [{"address": "172.16.4.30", "vidpids": ["0bda:8176"]}]},
        },
        object(),
    )
    assert status["status"] == "partial"
    assert status["exporter_status"] == "active"
    assert status["importer_status"] == "error"
    assert status["exported"] == 1


def test_importer_error_reports_remaining_attachments(monkeypatch):
    """Keep telemetry truthful when fail-closed detachment cannot complete."""
    state = {"bound": [], "attached": {}}
    monkeypatch.setattr(remote_usb, "_load_state", lambda: state)
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_disable_exporter", lambda _state: None)
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    def fail_with_remaining_import(sources, current):
        current["attached"] = {"172.16.4.10/1-2": 1}
        raise RuntimeError("USB/IP source discovery failed and existing imports could not all be detached")

    monkeypatch.setattr(remote_usb, "_reconcile_importer", fail_with_remaining_import)
    status = remote_usb.reconcile(
        {"importer": {"sources": [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}]}},
        object(),
    )

    assert status["importer_status"] == "error"
    assert status["imported"] == 1


@pytest.mark.parametrize("source", [
    "    Remote host: 172.16.4.10\n    Remote busid: 1-2\n",
    "       5-1 -> usbip://172.16.4.10:3240/1-2\n"
    "           -> remote bus/dev 001/002\n",
])
@pytest.mark.parametrize("port", [0, 239])
def test_imported_ports_map_remote_busids_to_vhci_ports(source, port):
    """Map each kernel vhci port to the corresponding remote source."""
    output = (
        "Imported USB devices\n"
        "====================\n"
        f"Port {port:02d}: <Port in Use> at High Speed(480Mbps)\n"
        + source
    )
    assert remote_usb.parse_imported_ports(output) == {
        "172.16.4.10/1-2": port,
    }


def _import_listing(live):
    """Render native usbip port records from live source identity and port data."""
    records = []
    for key, (vidpid, port) in live.items():
        address, busid = key.rsplit("/", 1)
        product = f"Adapter ({vidpid})" if vidpid else "Unknown adapter"
        records.append(
            f"Port {port:02d}: <Port in Use> at High Speed(480Mbps)\n"
            f"       {product}\n"
            f"       6-{port + 1} -> usbip://{address}:3240/{busid}\n"
        )
    return "".join(records)


def test_imported_identity_is_scoped_to_its_own_port_record():
    """Never carry an approved identity across an unknown or different port."""
    live = {
        "172.16.4.10/1-7": ("0BDA:C811", 0),
        "172.16.4.10/1-9": (None, 1),
        "172.16.4.20/1-7": ("0b05:1a62", 2),
    }
    vidpids = {}

    ports = remote_usb.parse_imported_ports(_import_listing(live), vidpids=vidpids)

    assert ports == {key: value[1] for key, value in live.items()}
    assert vidpids == {
        "172.16.4.10/1-7": "0bda:c811",
        "172.16.4.20/1-7": "0b05:1a62",
    }


@pytest.mark.parametrize("address,allowed,identity,keep", [
    ("172.16.4.10", ["0bda:c811"], "0bda:c811", True),
    ("172.16.4.10", ["0b05:1a62"], "0bda:c811", False),
    ("172.16.4.10", ["0bda:c811"], None, False),
    ("172.16.4.20", ["0bda:c811"], "0bda:c811", False),
    ("172.16.4.10", [], "0bda:c811", False),
    (None, ["0bda:c811"], "0bda:c811", False),
])
def test_busy_import_retention_requires_live_certificate_and_configured_source(
        monkeypatch, address, allowed, identity, keep):
    """Recover lost state without detaching certified imports or retaining revocations."""
    key = "172.16.4.10/1-7"
    live = {key: (identity, 0)}
    writes = []

    def run(argv, **_kwargs):
        """Hide the in-use device from discovery, as Linux usbipd does."""
        output = _import_listing(live) if argv[:2] == ["usbip", "port"] else ""
        if argv[:2] == ["usbip", "detach"]:
            writes.append(tuple(argv))
            live.clear()
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(remote_usb, "_run", run)
    sources = [{"address": address, "vidpids": allowed}] if address else []
    state = {"attached": {}}
    for _ in range(2):
        count, state = remote_usb._reconcile_importer(sources, state)
        assert count == int(keep)
        assert state["attached"] == ({key: 0} if keep else {})
    assert len(writes) == (0 if keep else 1)


def test_importer_converges_when_exporter_hides_imported_devices(monkeypatch):
    """Two dongles remain attached across cycles instead of alternating every 30s."""
    address = "172.16.4.10"
    devices = {"1-7": "0bda:c811", "1-9": "0b05:1a62"}
    live = {f"{address}/1-7": ("0bda:c811", 0)}
    writes = []

    def run(argv, **_kwargs):
        """Simulate discovery hiding in-use devices and track import mutations."""
        output = ""
        if argv[:2] == ["usbip", "port"]:
            output = _import_listing(live)
        elif argv[:2] == ["usbip", "list"]:
            output = "".join(
                f"  {busid}: Adapter ({vidpid})\n"
                for busid, vidpid in devices.items()
                if f"{address}/{busid}" not in live
            )
        elif argv[:2] == ["usbip", "attach"]:
            writes.append(tuple(argv))
            busid = argv[-1]
            live[f"{address}/{busid}"] = (devices[busid], len(live))
        elif argv[:2] == ["usbip", "detach"]:
            writes.append(tuple(argv))
            port = int(argv[-1])
            live.pop(next(key for key, item in live.items() if item[1] == port))
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(remote_usb, "_run", run)
    state = {"attached": {}}
    for _ in range(3):
        count, state = remote_usb._reconcile_importer(
            [{"address": address, "vidpids": list(devices.values())}], state,
        )
        assert count == 2
        assert state["attached"] == {f"{address}/1-7": 0, f"{address}/1-9": 1}
    assert writes == [("usbip", "attach", "-r", address, "-b", "1-9")]


@pytest.mark.parametrize("ready", [True, False])
def test_import_verification_waits_boundedly_for_kernel_enumeration(monkeypatch, ready):
    """Retry initial absence and read errors without accepting permanent failure."""
    key = "172.16.4.10/1-7"
    clock = [0.0]
    reads = [0]

    def read():
        """Expose a transient udev failure before the completed import appears."""
        reads[0] += 1
        if reads[0] == 2:
            raise RuntimeError("usbip port returned 1: open vhci_driver")
        return {key: 0} if ready and reads[0] >= 3 else {}

    monkeypatch.setattr(remote_usb, "_imported_ports", read)
    monkeypatch.setattr(remote_usb.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_usb.time, "sleep",
                        lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    if ready:
        assert remote_usb._wait_for_import(key) == {key: 0}
        assert reads[0] == 3
    else:
        with pytest.raises(RuntimeError, match="attach verification failed"):
            remote_usb._wait_for_import(key)
        assert clock[0] == 5


def _fake_detach_clock(monkeypatch, reads):
    """Replace usbip detach and port reads with fakes driven by a fake clock."""
    clock = [0.0]
    detaches = []
    results = iter(reads)

    def fake_run(argv, *, timeout=None, **_):
        """Record each detach call instead of running usbip."""
        detaches.append((argv, timeout))

    def fake_ports():
        """Return the next scripted usbip port listing; raise if an exception is queued."""
        value = next(results)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    monkeypatch.setattr(remote_usb, "_imported_ports", fake_ports)
    monkeypatch.setattr(remote_usb.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(remote_usb.time, "sleep",
                        lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    return clock, detaches


def test_detach_all_imports_waits_for_ports_to_clear(monkeypatch):
    """A port still listed right after detach is awaited, and detaches use exact args."""
    clock, detaches = _fake_detach_clock(monkeypatch, [{"1-7": 0}, {}])

    remote_usb._detach_all_imports({"172.16.4.10/1-7": 0, "172.16.4.11/1-8": 1})

    assert detaches == [
        (["usbip", "detach", "-p", "0"], 15),
        (["usbip", "detach", "-p", "1"], 15),
    ]
    assert clock[0] == 0.25


def test_detach_all_imports_raises_when_ports_stay_attached(monkeypatch):
    """A port that never clears fails at the 5 second deadline."""
    clock, _ = _fake_detach_clock(monkeypatch, [{"1-7": 0}] * 100)

    with pytest.raises(RuntimeError, match="still attached after detach"):
        remote_usb._detach_all_imports({"172.16.4.10/1-7": 0})
    assert clock[0] == 5


def test_detach_all_imports_propagates_port_query_failure(monkeypatch):
    """An error from usbip port is raised, not treated as an empty listing."""
    _fake_detach_clock(monkeypatch, [RuntimeError("usbip port returned 1: boom")])

    with pytest.raises(RuntimeError, match="usbip port returned 1: boom"):
        remote_usb._detach_all_imports({"172.16.4.10/1-7": 0})


def test_firewall_only_accepts_exact_paired_private_peer():
    """Keep the USB/IP port closed except for the configured peer pair."""
    rules = remote_usb.firewall_rules("172.16.4.10", ["172.16.4.20"])
    assert "ip daddr 172.16.4.10 tcp dport 3240 ip saddr 172.16.4.20 accept" in rules
    assert rules.rstrip().endswith("tcp dport 3240 drop")
    with pytest.raises(ValueError, match="RFC1918"):
        remote_usb.firewall_rules("172.16.4.10", ["8.8.8.8"])


def test_qemu_usb_reservations_cover_bus_and_vidpid_assignments():
    """Recognize bus-specific and VID:PID-based VM passthrough reservations."""
    busids, vidpids = remote_usb.parse_qemu_usb_reservations([
        "usb0: host=1-2,usb3=1\nusb1: host=0bda:8176\n",
    ])
    assert busids == {"1-2"}
    assert vidpids == {"0bda:8176"}


def test_exporter_rebinds_after_restart_and_unbinds_unapproved_exports(monkeypatch):
    """Reconcile against live kernel bindings, not stale state or manual exports."""
    commands = []
    monkeypatch.setattr(remote_usb, "_apply_firewall", lambda *_: None)
    monkeypatch.setattr(remote_usb, "_assigned_busids", lambda _agent: set())
    monkeypatch.setattr(remote_usb, "_qemu_reservations", lambda: (set(), set()))
    monkeypatch.setattr(
        remote_usb, "_present_allowlisted",
        lambda *_: {"1-2"},
    )
    monkeypatch.setattr(remote_usb, "_usbip_service", lambda: None)
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"2-1"})
    monkeypatch.setattr(remote_usb, "_run", lambda argv, **_: commands.append(argv))

    count, state = remote_usb._reconcile_exporter(
        {
            "address": "172.16.4.10",
            "allowed_clients": ["172.16.4.20"],
            "vidpids": ["0bda:8176"],
        },
        object(),
        {"bound": ["1-2"]},
    )

    assert count == 1
    assert state["bound"] == ["1-2"]
    assert ["usbip", "unbind", "-b", "2-1"] in commands
    assert ["usbip", "bind", "-b", "1-2"] in commands


def test_exporter_without_allowlisted_clients_releases_live_bindings(monkeypatch):
    """Release kernel bindings even when persisted exporter state is empty."""
    unbound = []
    monkeypatch.setattr(remote_usb, "_apply_firewall", lambda *_: None)
    monkeypatch.setattr(remote_usb, "_stop_usbip_service", lambda: None)
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"2-1"})
    monkeypatch.setattr(remote_usb, "_unbind", lambda busids: unbound.extend(busids))

    count, state = remote_usb._reconcile_exporter(
        {
            "address": "172.16.4.10",
            "allowed_clients": [],
            "vidpids": [],
        },
        object(),
        {"bound": []},
    )

    assert count == 0
    assert state["bound"] == []
    assert unbound == ["2-1"]


def test_disable_exporter_releases_persisted_and_live_bindings(monkeypatch):
    """Remove stale kernel exports after blocking USB/IP network access."""
    calls = []

    def fake_run(argv, **_):
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb.shutil, "which", lambda name: "nft" if name == "nft" else None)
    monkeypatch.setattr(remote_usb, "_run", fake_run)
    monkeypatch.setattr(remote_usb, "_apply_firewall", lambda *_: calls.append("blocked"))
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"2-1"})
    monkeypatch.setattr(remote_usb, "_unbind", lambda busids: calls.append(sorted(busids)))
    monkeypatch.setattr(remote_usb, "_stop_usbip_service", lambda: calls.append("stopped"))
    monkeypatch.setattr(remote_usb, "_remove_firewall", lambda: calls.append("removed"))
    state = {"bound": ["1-2"]}

    remote_usb._disable_exporter(state)

    assert calls == ["blocked", ["1-2", "2-1"], "stopped", "removed"]
    assert state["bound"] == []


def test_reconcile_cleans_live_bindings_missing_from_saved_state(monkeypatch):
    """Do not take the disabled fast path while USB/IP exports remain bound."""
    calls = []
    monkeypatch.setattr(remote_usb, "_load_state", lambda: {"bound": [], "attached": {}})
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: {"2-1"})
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_disable_exporter", lambda _state: calls.append("disabled"))
    monkeypatch.setattr(remote_usb, "_reconcile_importer", lambda _sources, state: (0, state))
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    status = remote_usb.reconcile({}, object())

    assert status["status"] == "disabled"
    assert calls == ["disabled"]


def test_active_remote_usb_requires_matching_tenant_scope():
    """Block stale Remote USB settings after an agent changes tenants."""
    from types import SimpleNamespace

    config = {
        "owner_tenant_id": "Acme",
        "importer": {"sources": [{"address": "172.16.4.10"}]},
    }
    agent = SimpleNamespace(config={
        "client_simulation": {"enabled": True, "tenant_id": " acme "},
    })
    assert remote_usb._tenant_scope_error(config, agent) is None
    agent.config["client_simulation"]["tenant_id"] = "other"
    assert "tenant" in remote_usb._tenant_scope_error(config, agent)


def test_importer_requires_client_simulation_to_remain_enabled():
    """Do not keep a remote USB attachment on a non-CS agent."""
    from types import SimpleNamespace

    config = {
        "owner_tenant_id": "acme",
        "importer": {"sources": [{"address": "172.16.4.10"}]},
    }
    agent = SimpleNamespace(config={
        "client_simulation": {"enabled": False, "tenant_id": "acme"},
    })
    assert "Client Simulation" in remote_usb._tenant_scope_error(config, agent)


def test_inactive_remote_usb_does_not_require_a_tenant_binding():
    """Allow a fully unpaired agent to start without stale ownership metadata."""
    from types import SimpleNamespace

    agent = SimpleNamespace(config={"client_simulation": {}})
    assert remote_usb._tenant_scope_error({}, agent) is None


def test_reconcile_importer_detaches_live_usbip_when_state_is_empty(monkeypatch):
    """Even with empty saved state, a live imported port is detected and detached."""
    # Simulate usbip port reporting one device at port 1, then empty after detach.
    live = {"172.16.4.10/1-2": 1}
    capacity_checks = []
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kwargs: dict(live))
    monkeypatch.setattr(vhci_capacity, "ensure_capacity",
                        lambda detach_all, run=None: capacity_checks.append(True))
    commands = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "detach", "-p"]:
            commands.append(argv)
            live.clear()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)

    count, state = remote_usb._reconcile_importer([], {"attached": {}})

    assert count == 0
    assert state["attached"] == {}
    assert any(
        cmd[:3] == ["usbip", "detach", "-p"] for cmd in commands
    ), "expected a usbip detach command for the live port"
    assert not capacity_checks, "disabled importer should not monitor VHCI capacity"


def test_reconcile_importer_monitors_capacity_when_no_devices_are_available(monkeypatch):
    """Configured importing keeps the VHCI monitor active when no device is approved and present."""
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kwargs: {})
    monkeypatch.setattr(remote_usb, "_run", lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, 0, "Exportable USB devices\n", ""))
    capacity_checks = []
    monkeypatch.setattr(vhci_capacity, "ensure_capacity",
                        lambda detach_all, run=None: capacity_checks.append(True))

    count, state = remote_usb._reconcile_importer(
        [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
        {"attached": {}},
    )

    assert count == 0
    assert state["attached"] == {}
    assert capacity_checks == [True]


def test_reconcile_importer_monitors_capacity_after_source_discovery_failure(monkeypatch):
    """Configured importing still checks VHCI after fail-closed cleanup of unavailable sources."""
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kwargs: {})

    def fake_run(argv, **kwargs):
        """Raise for source discovery to simulate an offline peer."""
        if argv[:3] == ["usbip", "list", "-r"]:
            raise RuntimeError("peer offline")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    capacity_checks = []
    monkeypatch.setattr(vhci_capacity, "ensure_capacity",
                        lambda detach_all, run=None: capacity_checks.append(True))
    state = {"attached": {}}

    with pytest.raises(RuntimeError, match="peer offline"):
        remote_usb._reconcile_importer(
            [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
            state,
        )

    assert state["attached"] == {}
    assert capacity_checks == [True]


def test_reconcile_skips_disabled_fast_path_with_live_import(monkeypatch):
    """Live imported ports prevent the disabled fast path even with empty saved state."""
    # usbip port reports a device, then clears after detach.
    live = {"172.16.4.10/1-2": 1}
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kwargs: dict(live))
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set())
    monkeypatch.setattr(remote_usb, "_load_state", lambda: {"bound": [], "attached": {}})

    detach_commands = []
    disable_commands = []

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "detach", "-p"]:
            detach_commands.append(argv)
            live.clear()
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    monkeypatch.setattr(remote_usb.shutil, "which", lambda name: "usbip" if name == "usbip" else None)
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_disable_exporter", lambda _state: disable_commands.append("disabled"))
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    status = remote_usb.reconcile({}, object())

    assert detach_commands, "expected usbip detach for the live port"
    assert disable_commands == ["disabled"]
    assert status["status"] == "disabled"


def test_reconcile_exporter_status_waiting_for_pairing_when_no_clients(monkeypatch):
    """An enabled exporter with no allowed_clients reports waiting_for_pairing."""
    monkeypatch.setattr(remote_usb, "_load_state", lambda: {"bound": [], "attached": {}})
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set())
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(
        remote_usb,
        "_reconcile_exporter",
        lambda config, agent, state: (0, state),
    )
    monkeypatch.setattr(remote_usb, "_reconcile_importer", lambda sources, state: (0, state))
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    status = remote_usb.reconcile(
        {
            "exporter": {
                "enabled": True,
                "address": "172.16.4.10",
                "allowed_clients": [],
                "vidpids": ["0bda:8176"],
            },
        },
        object(),
    )

    assert status["exporter_status"] == "waiting_for_pairing"
    assert status["status"] == "waiting_for_pairing"


def test_reconcile_exporter_status_waiting_for_devices_when_exporter_returns_zero(monkeypatch):
    """Exporter with valid clients but zero devices reports waiting_for_devices."""
    monkeypatch.setattr(remote_usb, "_load_state", lambda: {"bound": [], "attached": {}})
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set())
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(
        remote_usb,
        "_reconcile_exporter",
        lambda config, agent, state: (0, state),
    )
    monkeypatch.setattr(remote_usb, "_reconcile_importer", lambda sources, state: (0, state))
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    status = remote_usb.reconcile(
        {
            "exporter": {
                "enabled": True,
                "address": "172.16.4.10",
                "allowed_clients": ["172.16.4.20"],
                "vidpids": ["0bda:8176"],
            },
        },
        object(),
    )

    assert status["exporter_status"] == "waiting_for_devices"
    assert status["status"] == "waiting_for_devices"


def test_reconcile_importer_fails_when_stale_detach_remains_live(monkeypatch):
    """usbip detach returning nonzero must raise and retain live mapping in state."""
    # Simulate a live import that is NOT in the desired set (stale device).
    live = {"172.16.4.20/1-2": 1}
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kwargs: dict(live))

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "detach", "-p"]:
            raise subprocess.CalledProcessError(1, argv, "detach failed")
        if argv[:3] == ["usbip", "list", "-r"]:
            return subprocess.CompletedProcess(
                argv, 0,
                "Exportable USB devices\n"
                "======================\n"
                " - 172.16.4.10\n"
                "    1-2: Certified USB adapter (0bda:8176)\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    state = {"attached": {}}

    with pytest.raises(RuntimeError, match="stale imports still attached"):
        remote_usb._reconcile_importer(
            [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
            state,
        )

    assert state["attached"] == {"172.16.4.20/1-2": 1}


def test_imported_ports_raises_on_nonzero_usbip_port_exit(monkeypatch, tmp_path):
    """_imported_ports must reject nonzero usbip port status explicitly."""
    monkeypatch.setattr(remote_usb, "_VHCI_DEVICE", tmp_path / "vhci_hcd.0")
    def fake_run(argv, **kwargs):
        if argv[:2] == ["usbip", "port"]:
            return subprocess.CompletedProcess(argv, 1, "", "device error")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    with pytest.raises(RuntimeError, match="usbip port returned 1"):
        remote_usb._imported_ports()


_VHCI_ERROR_CASES = [
    "open vhci_driver (is vhci_hcd loaded?)",
    "libusbip: error: udev_device_new_from_subsystem_sysname failed\n"
    "usbip: error: open vhci_driver\nusbip: error: list imported devices",
]


@pytest.fixture(params=_VHCI_ERROR_CASES)
def usbip_without_vhci(monkeypatch, tmp_path, request):
    """Simulate both USB/IP diagnostics with no importer controller present."""
    monkeypatch.setattr(remote_usb, "_VHCI_DEVICE", tmp_path / "vhci_hcd.0")

    def fake_run(argv, **kwargs):
        """Return the selected missing-controller error for port queries."""
        if argv[:2] == ["usbip", "port"]:
            return subprocess.CompletedProcess(argv, 1, "", request.param)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)


def test_imported_ports_treats_missing_vhci_as_no_imports(usbip_without_vhci):
    """An exporter-only host with no vhci module has no imported ports."""
    assert remote_usb._imported_ports() == {}


def test_exporter_reconciliation_continues_without_vhci_driver(monkeypatch, usbip_without_vhci):
    """A missing vhci driver must not block exporter allowlist revocation."""
    state = {"bound": [], "attached": {}}
    applied = []
    config = {
        "exporter": {
            "enabled": True,
            "address": "172.16.4.10",
            "allowed_clients": [],
            "vidpids": ["1234:abcd"],
        },
    }

    monkeypatch.setattr(remote_usb, "_load_state", lambda: state)
    monkeypatch.setattr(remote_usb.shutil, "which", lambda name: "usbip" if name == "usbip" else None)
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    def apply_exporter(exporter, _agent, current):
        """Record that the revoked exporter config still reaches reconciliation."""
        applied.append(exporter)
        return 0, current

    monkeypatch.setattr(remote_usb, "_reconcile_exporter", apply_exporter)
    status = remote_usb.reconcile(config, object())

    assert applied == [config["exporter"]]
    assert status["exporter_status"] == "waiting_for_pairing"
    assert status["importer_status"] == "disabled"


def test_empty_remote_usb_config_still_disables_exporter_without_vhci(monkeypatch, usbip_without_vhci):
    """Tenant-scope fail-closed cleanup must run when vhci is absent."""
    state = {"bound": ["1-2"], "attached": {}}
    disabled = []

    monkeypatch.setattr(remote_usb, "_load_state", lambda: state)
    monkeypatch.setattr(remote_usb.shutil, "which", lambda name: "usbip" if name == "usbip" else None)
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    def disable_exporter(current):
        """Record fail-closed teardown and clear the saved bindings."""
        disabled.append(True)
        current["bound"] = []

    monkeypatch.setattr(remote_usb, "_disable_exporter", disable_exporter)
    status = remote_usb.reconcile({}, object())

    assert disabled == [True]
    assert state["bound"] == []
    assert status["status"] == "disabled"


@pytest.mark.parametrize("vhci_error", _VHCI_ERROR_CASES)
def test_imported_ports_raises_when_vhci_device_exists_and_error_occurs(monkeypatch, tmp_path, vhci_error):
    """When the vhci controller path exists, open-vhci errors must still raise."""
    vhci_path = tmp_path / "vhci_hcd.0"
    vhci_path.mkdir()
    monkeypatch.setattr(remote_usb, "_VHCI_DEVICE", vhci_path)

    def fake_run(argv, **kwargs):
        """Simulate a genuine query failure despite an existing controller."""
        if argv[:2] == ["usbip", "port"]:
            return subprocess.CompletedProcess(
                argv, 1, "",
                vhci_error,
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    with pytest.raises(RuntimeError, match="usbip port returned 1"):
        remote_usb._imported_ports()


def test_reconcile_importer_preserves_state_when_post_detach_read_fails(monkeypatch):
    """Post-detach usbip port failure must raise and retain pre-detach verified mapping."""
    # A stale import (not in desired) must be preserved in state when post-detach read fails.
    live = {"172.16.4.20/1-2": 1}
    # First call returns the live mapping; second call (post-detach) fails.
    call_count = [0]

    def fake_imported_ports(**_kwargs):
        """Fail the verification read after returning the initial snapshot."""
        call_count[0] += 1
        if call_count[0] == 1:
            return dict(live)
        raise RuntimeError("usbip port returned 1: device error")

    monkeypatch.setattr(remote_usb, "_imported_ports", fake_imported_ports)

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "detach", "-p"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:3] == ["usbip", "list", "-r"]:
            return subprocess.CompletedProcess(
                argv, 0,
                "Exportable USB devices\n"
                "======================\n"
                " - 172.16.4.10\n"
                "    1-2: Certified USB adapter (0bda:8176)\n",
                "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    state = {"attached": {}}

    with pytest.raises(RuntimeError, match="usbip port returned 1"):
        remote_usb._reconcile_importer(
            [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
            state,
        )

    # state retains the pre-detach verified mapping despite the failed read
    assert state["attached"] == {"172.16.4.20/1-2": 1}


def test_reconcile_importer_preserves_state_on_source_discovery_cleanup_failure(monkeypatch):
    """Source discovery failure with post-cleanup reread failure retains initial live mapping."""
    live = {"172.16.4.20/1-2": 1}
    call_count = [0]

    def fake_imported_ports(**_kwargs):
        """Fail the cleanup read after returning the initial snapshot."""
        call_count[0] += 1
        if call_count[0] == 1:
            return dict(live)
        raise RuntimeError("usbip port returned 1: device error")

    monkeypatch.setattr(remote_usb, "_imported_ports", fake_imported_ports)

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "list", "-r"]:
            raise RuntimeError("peer offline")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    state = {"attached": {}}

    with pytest.raises(RuntimeError, match="usbip port returned 1"):
        remote_usb._reconcile_importer(
            [{"address": "172.16.4.10", "vidpids": ["0bda:8176"]}],
            state,
        )

    # state retains the initial verified mapping despite the failed cleanup reread
    assert state["attached"] == {"172.16.4.20/1-2": 1}


def test_reconcile_reports_import_error_even_when_import_disabled(monkeypatch):
    """_reconcile_importer raising must set importer_status='error' regardless of import_enabled."""
    # No importer sources → import_enabled is False; stale attached mapping stays.
    monkeypatch.setattr(remote_usb, "_imported_ports",
                        lambda **_kwargs: {"172.16.4.20/1-2": 1})
    monkeypatch.setattr(remote_usb, "_bound_busids", lambda: set())
    monkeypatch.setattr(remote_usb, "_load_state", lambda: {"bound": [], "attached": {}})
    monkeypatch.setattr(remote_usb.shutil, "which", lambda name: "usbip" if name == "usbip" else None)

    def fake_run(argv, **kwargs):
        if argv[:3] == ["usbip", "list", "-r"]:
            raise RuntimeError("peer offline")
        if argv[:3] == ["usbip", "detach", "-p"]:
            raise subprocess.CalledProcessError(1, argv, "detach failed")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", fake_run)
    monkeypatch.setattr(remote_usb, "_ensure_dependencies", lambda: None)
    monkeypatch.setattr(remote_usb, "_save_state", lambda _state: None)

    result = remote_usb.reconcile(
        {"exporter": {"enabled": False}, "importer": {"sources": []}},
        None,
    )

    assert result["status"] == "error"
    assert result["importer_status"] == "error"
    assert result["exporter_status"] == "disabled"
    assert result["imported"] == 1


"""HA maintenance mode + cluster detection used by the hub's OS-updates
Auto-reboot (pve_cmds.cluster_info / node_maintenance). No real pvesh."""
import asyncio
import importlib.util
import io
import json
import os
import sys
import threading
import types
from pathlib import Path

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")
SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_nm")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_nm"] = _pkg


def _load(name):
    spec = importlib.util.spec_from_file_location(f"pxmx_agent_src_nm.{name}", SRC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("cs_guard")
pve_cmds = _load("pve_cmds")

CLUSTER = [{"type": "cluster", "name": "lab"},
           {"type": "node", "name": "pve1", "local": 1, "online": 1},
           {"type": "node", "name": "pve2", "local": 0, "online": 1}]
MANAGER = {"manager_status": {
    "node_status": {"pve1": "maintenance", "pve2": "online"},
    "service_status": {"vm:100": {"node": "pve1", "state": "migrate"},
                       "vm:101": {"node": "pve2", "state": "started"},
                       "vm:102": {"node": "pve1", "state": "stopped"}}}}


# A valid HA status with no HA services: the answer a healthy, idle cluster gives.
# Fakes that don't care about HA use it, because an unset (empty) reply is unreadable.
EMPTY_HA = {"manager_status": {"node_status": {"pve1": "online", "pve2": "online"},
                               "service_status": {}}}


def _fake_run(outputs, calls):
    async def _run(argv, **_kw):
        calls.append(argv)
        key = argv[2] if argv[0] == "pvesh" else argv[0]
        rc, out = outputs.get(key, (0, ""))
        return rc, (out if isinstance(out, str) else json.dumps(out)).encode(), b"boom"
    return _run


async def _noop_drain(*_a):
    return None


def test_cluster_info_only_for_multi_node_clusters(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, CLUSTER)}, calls))
    assert asyncio.run(pve_cmds.cluster_info()) == {"name": "lab", "node": "pve1", "nodes": 2}
    standalone = [{"type": "node", "name": "pve1", "local": 1}]
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, standalone)}, calls))
    assert asyncio.run(pve_cmds.cluster_info()) == {}
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (1, "")}, calls))
    assert asyncio.run(pve_cmds.cluster_info()) == {}


def test_maintenance_enable_reports_ha_guests_still_on_the_node(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, CLUSTER),
        "/cluster/ha/status/manager_status": (0, MANAGER),
        "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}, calls))
    monkeypatch.setattr(pve_cmds, "_drain_node", _noop_drain)
    r = asyncio.run(pve_cmds.node_maintenance("enable"))
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert r["maintenance"] is True and r["ha_guests"] == ["vm:100"] and r["local_guests"] == []


def test_maintenance_failure_and_bad_action(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (0, EMPTY_HA),
        "ha-manager": (2, "")}, calls))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "ERROR" and "boom" in r["message"]
    assert asyncio.run(pve_cmds.node_maintenance("reboot"))["status"] == "ERROR"


def test_drain_migrates_then_shuts_down_what_cannot_move(monkeypatch, tmp_path):
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == "pvesh":
            out = {"/cluster/status": [CLUSTER[0], CLUSTER[1], {**CLUSTER[2], "online": 1}],
                   "/nodes/pve1/qemu": [{"vmid": 200, "status": "running"},
                                        {"vmid": 201, "status": "running"},
                                        {"vmid": 202, "status": "stopped"}],
                   "/nodes/pve1/lxc": []}.get(argv[2])
            return 0, json.dumps(out).encode(), b""
        # vm 201 has a local disk: its migration fails
        return (1 if argv[:3] == ["qm", "migrate", "201"] else 0), b"", b""

    monkeypatch.setattr(pve_cmds, "_run", _run)
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert ["qm", "shutdown", "201", "--timeout", "120"] in calls
    assert not any(c[:3] == ["qm", "shutdown", "200"] for c in calls)
    assert pve_cmds._load_shutdown() == [{"vmid": 201, "kind": "qemu"}]
    # maintenance off checks each guest's status, then starts only what was shut down
    calls.clear()
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls))
    assert asyncio.run(pve_cmds._restart_shutdown_guests()) == ([201], [])
    assert calls == [["qm", "status", "201"], ["qm", "start", "201"]]
    assert pve_cmds._load_shutdown() == []


def test_standalone_host_shuts_guests_down(monkeypatch, tmp_path):
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    calls = []

    async def _run(argv, **_kw):
        calls.append(argv)
        rows = [{"vmid": 300, "status": "running"}] if argv[:3] == ["pvesh", "get", "/nodes/pve1/lxc"] else []
        return 0, json.dumps(rows).encode(), b""

    monkeypatch.setattr(pve_cmds, "_run", _run)
    asyncio.run(pve_cmds._drain_node("pve1", False, set()))
    assert ["pct", "shutdown", "300", "--timeout", "120"] in calls
    assert not any(c[1:2] == ["migrate"] for c in calls)


def _qemu_drain_run(calls, qemu_rows, failing=(), cluster_rows=None):
    """Fake ``_run`` for a draining host (pvesh lists ``qemu_rows``, no LXC). The
    cluster is two nodes unless ``cluster_rows`` is given. Every other command
    succeeds unless its argv starts with a ``failing`` prefix. Records every argv."""
    if cluster_rows is None:
        cluster_rows = [CLUSTER[0], CLUSTER[1], {**CLUSTER[2], "online": 1}]

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == "pvesh":
            out = {"/cluster/status": cluster_rows,
                   "/nodes/pve1/qemu": qemu_rows, "/nodes/pve1/lxc": [],
                   "/cluster/ha/status/manager_status": EMPTY_HA}.get(argv[2], [])
            return 0, json.dumps(out).encode(), b""
        rc = 1 if any(argv[:len(p)] == list(p) for p in failing) else 0
        return rc, b"", b""
    return _run


def _one_vm_drain(monkeypatch, tmp_path, conf, failing=()):
    """Drain one running qemu VM (vmid 200) whose live config is ``conf`` on a
    2-node cluster. Returns every argv run. ``failing`` argv prefixes return rc 1."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    async def _vm_text(vid, kind):
        return conf

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}], failing=failing))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    return calls


def test_drain_skips_migration_for_raw_pci_vm(monkeypatch, tmp_path):
    """A host-bound ``hostpci0: <addr>`` VM is shut down without a migrate attempt."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: 0000:03:00.0,pcie=1\n")
    assert not any(c[:2] == ["qm", "migrate"] for c in calls)
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_drain_migrates_mapped_only_pci_vm_without_shutdown(monkeypatch, tmp_path):
    """A mapped-only ``hostpci0: mapping=...`` VM is migrated, and shut down only on failure."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n")
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not any(c[:2] == ["qm", "shutdown"] for c in calls)
    assert pve_cmds._load_shutdown() == []


def test_drain_shuts_down_mapped_only_vm_when_migration_fails(monkeypatch, tmp_path):
    """If migration of a mapped-only VM fails, the existing shutdown fallback runs."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n",
                          failing=[("qm", "migrate")])
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_drain_skips_migration_for_mixed_raw_and_mapped_pci_vm(monkeypatch, tmp_path):
    """One raw host-bound device in the live config is enough to skip migration."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n"
                          "hostpci1: 0000:03:00.0,pcie=1\n")
    assert not any(c[:2] == ["qm", "migrate"] for c in calls)
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_drain_still_migrates_non_passthrough_qemu(monkeypatch, tmp_path):
    """A qemu VM with no hostpciN line keeps the live-migration path."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF,bridge=vmbr0\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not any(c[:2] == ["qm", "shutdown"] for c in calls)
    assert pve_cmds._load_shutdown() == []


def test_drain_ignores_hostpci_only_in_snapshot_sections(monkeypatch, tmp_path):
    """A hostpciN inside a ``[snapshot]`` section is not attached to the running VM,
    so the VM is still migrated. Runs the real ``_vm_config_text`` on a fake file."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    files = {"/etc/pve/qemu-server/200.conf":
             "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"
             "[before-gpu]\nhostpci0: 0000:03:00.0,pcie=1\n"}
    monkeypatch.setattr(pve_cmds, "open", lambda path, *a, **kw: io.StringIO(files[path]),
                        raising=False)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not any(c[:2] == ["qm", "shutdown"] for c in calls)


def test_unreadable_config_stops_drain_without_touching_vm(monkeypatch, tmp_path):
    """If neither the config file nor ``qm config`` can be read, the drain raises
    and neither migrates nor stops the guest."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    def _unreadable(path, *a, **kw):
        raise OSError("unreadable")

    monkeypatch.setattr(pve_cmds, "open", _unreadable, raising=False)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}], failing=[("qm", "config")]))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] == "qm" and c[1] != "config"]
    assert pve_cmds._load_shutdown() == []


def test_failed_background_drain_reports_error_until_disable(monkeypatch, tmp_path):
    """A drain task that raised reads as ERROR, a fresh enable is refused, and
    disable still clears it so the node is usable again."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    standalone = [{"type": "node", "name": "pve1", "local": 1}]
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, standalone), "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}, []))

    async def _boom(*_a):
        raise RuntimeError("boom drain")

    monkeypatch.setattr(pve_cmds, "_drain_node", _boom)

    async def _scenario():
        enabled = await pve_cmds.node_maintenance("enable")
        await asyncio.wait([pve_cmds._drain_task])
        status = await pve_cmds.node_maintenance("status")
        again = await pve_cmds.node_maintenance("enable")
        cleared = await pve_cmds.node_maintenance("disable")
        after = await pve_cmds.node_maintenance("status")
        return enabled, status, again, cleared, after

    enabled, status, again, cleared, after = asyncio.run(_scenario())
    assert enabled["status"] == "SUCCESS" and enabled["draining"] is True
    assert status["status"] == "ERROR" and "boom drain" in status["message"]
    assert again["status"] == "ERROR" and "boom drain" in again["message"]
    # disable still clears the failed drain, but it reports the failure, not success
    assert cleared["status"] == "ERROR" and "boom drain" in cleared["message"]
    assert after["status"] == "SUCCESS"


@pytest.mark.parametrize("header", ["[before-gpu]", "[pending]"])
def test_vm_config_text_and_passthrough_ignore_snapshot_and_pending(monkeypatch, header):
    """The returned config is the live section only: a hostpciN after a snapshot
    or pending header is not seen by the text or the passthrough check."""
    content = f"memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n{header}\nhostpci0: 0000:03:00.0\n"
    monkeypatch.setattr(pve_cmds, "open", lambda path, *a, **kw: io.StringIO(content),
                        raising=False)
    text = asyncio.run(pve_cmds._vm_config_text(200, "qemu"))
    assert "hostpci" not in text and "memory: 2048" in text
    assert pve_cmds._has_raw_pci_passthrough(content) is False
    assert pve_cmds._has_raw_pci_passthrough("hostpci0: 0000:03:00.0\n") is True
    assert pve_cmds._has_raw_pci_passthrough("hostpci0: mapping=gpu-a\n") is False
    assert pve_cmds._has_raw_pci_passthrough("hostpci0:  mapping=gpu-a\n") is False
    assert pve_cmds._has_raw_pci_passthrough(
        "hostpci0: mapping=gpu-a\nhostpci1: 0000:03:00.0\n") is True


def test_drain_ignores_hostpci_in_pending_section(monkeypatch, tmp_path):
    """A pending-only host-bound hostpciN does not mark the running VM as passthrough."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    content = "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n[pending]\nhostpci0: 0000:03:00.0\n"
    monkeypatch.setattr(pve_cmds, "open", lambda path, *a, **kw: io.StringIO(content),
                        raising=False)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not any(c[:2] == ["qm", "shutdown"] for c in calls)


STANDALONE = [{"type": "node", "name": "pve1", "local": 1}]


def _restart_run(calls, statuses=None, start_rc=0, cluster_rows=None):
    """Fake ``_run`` for restarting guests. ``qm``/``pct status`` reports each guest's
    state from ``statuses`` (vmid -> text, default ``stopped``), ``start`` returns
    ``start_rc``, and everything else succeeds. ``cluster_rows`` is what pvesh reports
    for ``/cluster/status`` (standalone by default). Records every argv."""
    statuses = statuses or {}

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == "pvesh":
            out = {"/cluster/status": cluster_rows or [],
                   "/cluster/ha/status/manager_status": EMPTY_HA}.get(argv[2], [])
            return 0, json.dumps(out).encode(), b""
        if argv[1] == "status":
            return 0, f"status: {statuses.get(int(argv[2]), 'stopped')}\n".encode(), b""
        if argv[1] == "start":
            return start_rc, b"", b"start refused"
        return 0, b"", b""
    return _run


def _raw_pci_open(monkeypatch):
    """Make every VM config read return a host-bound PCI config (no migration path)."""
    monkeypatch.setattr(pve_cmds, "open", lambda path, *a, **kw: io.StringIO(
        "memory: 2048\nhostpci0: 0000:03:00.0,pcie=1\n"), raising=False)


@pytest.mark.parametrize("content", ["{not json", "", '["list"]', '{"shutdown": "x"}',
                                     '{"shutdown": [{"vmid": "200", "kind": "qemu"}]}'])
def test_unreadable_or_malformed_state_raises_and_touches_no_guest(monkeypatch, tmp_path, content):
    """Corrupt, empty or wrong-shaped restart state is never read as 'nothing to
    restart': restart and drain both raise PveError before any command on a guest."""
    state = tmp_path / "m.json"
    state.write_text(content)
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", state)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds._restart_shutdown_guests())
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert state.read_text() == content


def test_failed_state_write_stops_shutdown_before_any_guest_command(monkeypatch, tmp_path):
    """If the restart intent cannot be written, the guest is neither shut down nor
    stopped, and no temp file is left behind."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    _raw_pci_open(monkeypatch)

    def _disk_full(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(pve_cmds.os, "replace", _disk_full)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] == "qm" and c[1] in ("shutdown", "stop", "migrate")]
    assert list(tmp_path.glob("*.tmp")) == []


def test_restart_intent_is_saved_before_shutdown_and_not_duplicated(monkeypatch, tmp_path):
    """The record for each guest is on disk before its shutdown; a guest that already
    has a record is not recorded twice."""
    state = tmp_path / "m.json"
    state.write_text(json.dumps({"shutdown": [{"vmid": 200, "kind": "qemu"}]}))
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", state)
    _raw_pci_open(monkeypatch)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"},
                                   {"vmid": 201, "status": "running"}])
    seen = []

    async def _run(argv, **kw):
        if argv[:2] == ["qm", "shutdown"]:
            seen.append((argv[2], [g["vmid"] for g in json.loads(state.read_text())["shutdown"]]))
        return await base(argv, **kw)

    monkeypatch.setattr(pve_cmds, "_run", _run)
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert seen == [("200", [200]), ("201", [200, 201])]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"},
                                         {"vmid": 201, "kind": "qemu"}]


def test_shutdown_and_stop_failure_keeps_record_and_reports_error(monkeypatch, tmp_path):
    """When both shutdown and hard stop fail, the guest keeps its restart record and
    maintenance reports ERROR instead of success."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    _raw_pci_open(monkeypatch)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}], failing=[("qm", "shutdown"), ("qm", "stop")],
        cluster_rows=STANDALONE))

    async def _scenario():
        await pve_cmds.node_maintenance("enable")
        await asyncio.wait([pve_cmds._drain_task])
        return await pve_cmds.node_maintenance("status")

    r = asyncio.run(_scenario())
    assert r["status"] == "ERROR" and "shutdown and stop both failed" in r["message"]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def _in_flight_run(calls, base, in_flight, release, cancelled, blocked_argv_prefix, rc=0):
    """Fake ``_run`` whose ``blocked_argv_prefix`` command (e.g. a server-side
    shutdown) waits on ``release`` and then returns ``rc``. It sets ``in_flight`` when
    started and records into ``cancelled`` if the waiting task is cancelled. Other
    commands go to ``base``."""
    async def _run(argv, **kw):
        if argv[:len(blocked_argv_prefix)] == list(blocked_argv_prefix):
            calls.append(argv)
            in_flight.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancelled.append(argv)
                raise
            return rc, b"", b""
        return await base(argv, **kw)
    return _run


def test_disable_while_command_in_flight_only_requests_abort(monkeypatch, tmp_path):
    """disable during a running shutdown returns ERROR with draining=True. It does not
    cancel the command, disable HA, start a guest or clear a record."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    _raw_pci_open(monkeypatch)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _scenario():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []
        monkeypatch.setattr(pve_cmds, "_run", _in_flight_run(
            calls, base, in_flight, release, cancelled, ["qm", "shutdown"]))
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        blocked = await pve_cmds.node_maintenance("disable")
        assert not cancelled, "the in-flight command was cancelled"
        assert not pve_cmds._drain_task.done()
        release.set()
        await asyncio.wait([pve_cmds._drain_task])
        return blocked

    blocked = asyncio.run(_scenario())
    assert blocked["status"] == "ERROR" and blocked["draining"] is True
    assert "still running" in blocked["message"]
    assert pve_cmds._drain_abort is True
    assert ["ha-manager", "crm-command", "node-maintenance", "disable", "pve1"] not in calls
    assert not [c for c in calls if c[1:2] == ["start"]]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_retry_disable_after_command_completes_restores_normally(monkeypatch, tmp_path):
    """Once the in-flight command has finished, a retried disable clears HA
    maintenance, starts the guest it shut down and leaves no record."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    _raw_pci_open(monkeypatch)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _first_disable_then_completion():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []
        monkeypatch.setattr(pve_cmds, "_run", _in_flight_run(
            calls, base, in_flight, release, cancelled, ["qm", "shutdown"]))
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])

    asyncio.run(_first_disable_then_completion())
    # The retry runs on a host with no command in flight.
    calls.clear()
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, cluster_rows=CLUSTER))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "SUCCESS" and r["restarted"] == [200] and r["draining"] is False
    assert ["ha-manager", "crm-command", "node-maintenance", "disable", "pve1"] in calls
    assert ["qm", "start", "200"] in calls
    assert pve_cmds._load_shutdown() == []
    assert pve_cmds._drain_abort is False and pve_cmds._drain_task is None


def test_abort_after_failed_migration_does_not_start_shutdown(monkeypatch, tmp_path):
    """disable during a migration: when the migration then fails, the drain stops and
    does not start the shutdown, and it records nothing."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _scenario():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []

        async def _run(argv, **kw):
            if argv[:2] == ["qm", "migrate"]:
                calls.append(argv)
                in_flight.set()
                await release.wait()
                return 1, b"", b"migration refused"
            return await base(argv, **kw)

        monkeypatch.setattr(pve_cmds, "_run", _run)
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        blocked = await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])
        return blocked

    blocked = asyncio.run(_scenario())
    assert blocked["status"] == "ERROR" and blocked["draining"] is True
    assert not [c for c in calls if c[:2] in (["qm", "shutdown"], ["qm", "stop"])]
    assert pve_cmds._load_shutdown() == []
    assert pve_cmds._drain_was_aborted() is True


def test_abort_stops_drain_before_the_next_guest(monkeypatch, tmp_path):
    """An abort requested during one guest's migration stops the drain before it
    starts the next guest."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []
    rows = [{"vmid": 200, "status": "running"}, {"vmid": 201, "status": "running"}]
    base = _qemu_drain_run(calls, rows)

    async def _scenario():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []

        async def _run(argv, **kw):
            if argv[:3] == ["qm", "migrate", "200"]:
                calls.append(argv)
                in_flight.set()
                await release.wait()
                return 0, b"", b""  # 200 moved away successfully
            return await base(argv, **kw)

        monkeypatch.setattr(pve_cmds, "_run", _run)
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])

    asyncio.run(_scenario())
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not [c for c in calls if c[:3] == ["qm", "migrate", "201"]]
    assert pve_cmds._drain_was_aborted() is True


def test_abort_during_config_read_stops_before_migration(monkeypatch, tmp_path):
    """disable arrives while the drain is still reading a guest's config. The drain
    re-checks the abort right before it migrates, so no migration starts."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _scenario():
        in_flight, release = asyncio.Event(), asyncio.Event()

        async def _vm_text(vid, kind):
            in_flight.set()
            await release.wait()  # the config read is in progress
            return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

        monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
        monkeypatch.setattr(pve_cmds, "_run", base)
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        blocked = await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])
        return blocked

    blocked = asyncio.run(_scenario())
    assert blocked["draining"] is True
    assert not [c for c in calls if c[:2] == ["qm", "migrate"]]
    assert pve_cmds._drain_was_aborted() is True
    assert pve_cmds._load_shutdown() == []


def test_abort_during_last_successful_migration_still_reports_error(monkeypatch, tmp_path):
    """disable arrives during the last guest's successful migration. The drain then
    finishes normally, but status and enable stay ERROR until a completed disable
    clears the abort."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _scenario():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []
        monkeypatch.setattr(pve_cmds, "_run", _in_flight_run(
            calls, base, in_flight, release, cancelled, ["qm", "migrate"], rc=0))
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        blocked = await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])
        status = await pve_cmds.node_maintenance("status")
        again = await pve_cmds.node_maintenance("enable")
        return blocked, status, again

    blocked, status, again = asyncio.run(_scenario())
    assert blocked["draining"] is True
    # The drain finished without an exception, so only the abort flag keeps it at ERROR.
    assert pve_cmds._drain_failure() is None and pve_cmds._drain_was_aborted() is False
    assert pve_cmds._drain_abort is True
    assert status["status"] == "ERROR" and "aborted" in status["message"]
    assert again["status"] == "ERROR" and "aborted" in again["message"]
    assert not [c for c in calls if c[:2] in (["qm", "shutdown"], ["qm", "stop"])]
    # A completed disable clears the abort and restores normally.
    calls.clear()
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, cluster_rows=CLUSTER))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "SUCCESS" and pve_cmds._drain_abort is False
    assert asyncio.run(pve_cmds.node_maintenance("status"))["status"] == "SUCCESS"


def test_abort_during_failing_shutdown_skips_hard_stop_and_keeps_intent(monkeypatch, tmp_path):
    """disable arrives while a graceful shutdown is in flight, and the shutdown then
    returns nonzero. The drain must not hard-stop the guest; the intent stays recorded,
    and a retried disable recovers without starting anything."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    _raw_pci_open(monkeypatch)
    calls = []
    base = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}])

    async def _scenario():
        in_flight, release, cancelled = asyncio.Event(), asyncio.Event(), []
        monkeypatch.setattr(pve_cmds, "_run", _in_flight_run(
            calls, base, in_flight, release, cancelled, ["qm", "shutdown"], rc=1))
        await pve_cmds.node_maintenance("enable")
        await in_flight.wait()
        blocked = await pve_cmds.node_maintenance("disable")
        release.set()
        await asyncio.wait([pve_cmds._drain_task])
        return blocked

    blocked = asyncio.run(_scenario())
    assert blocked["draining"] is True
    assert not [c for c in calls if c[:2] == ["qm", "stop"]], "hard stop issued after abort"
    assert pve_cmds._drain_was_aborted() is True
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]
    # Retry: the guest still reports running, so it is not started and the record clears.
    calls.clear()
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(
        calls, statuses={200: "running"}, cluster_rows=CLUSTER))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "SUCCESS" and r["restarted"] == []
    assert not [c for c in calls if c[1:2] == ["start"]]
    assert pve_cmds._load_shutdown() == []


def test_state_file_io_runs_off_the_event_loop(monkeypatch, tmp_path):
    """Drain and restart read and write the state file in a worker thread, never on
    the event loop's thread."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    _raw_pci_open(monkeypatch)
    seen = []
    real_load, real_save = pve_cmds._load_shutdown, pve_cmds._save_shutdown

    def _load():
        seen.append(("load", threading.get_ident()))
        return real_load()

    def _save(items):
        seen.append(("save", threading.get_ident()))
        real_save(items)

    monkeypatch.setattr(pve_cmds, "_load_shutdown", _load)
    monkeypatch.setattr(pve_cmds, "_save_shutdown", _save)
    loop_thread = threading.get_ident()
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls))
    asyncio.run(pve_cmds._restart_shutdown_guests())
    kinds = {k for k, _ in seen}
    assert {"load", "save"} <= kinds
    assert all(t != loop_thread for _, t in seen), seen


def test_restart_skips_start_for_guest_already_running(monkeypatch, tmp_path):
    """A guest that is already running is not started again; its record is cleared."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, statuses={200: "running"}))
    assert asyncio.run(pve_cmds._restart_shutdown_guests()) == ([], [])
    assert not [c for c in calls if c[1] == "start"]
    assert pve_cmds._load_shutdown() == []


def test_failed_start_keeps_record_and_disable_reports_error(monkeypatch, tmp_path):
    """A guest whose start fails keeps its record, and disable reports the failure."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    monkeypatch.setattr(pve_cmds, "_run", _restart_run([], start_rc=1, cluster_rows=STANDALONE))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "ERROR" and "start failed (rc 1)" in r["message"]
    assert r["restarted"] == []
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_unrecognized_guest_status_is_failure_and_keeps_record(monkeypatch, tmp_path):
    """A status other than running or stopped is reported as a failure: nothing is
    started and the record stays."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, statuses={200: "paused"}))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and len(failures) == 1 and "status unknown" in failures[0]
    assert not [c for c in calls if c[1] == "start"]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_repeat_recovery_after_crash_is_safe(monkeypatch, tmp_path):
    """A crash mid-restart keeps the progress made so far. Running recovery again
    starts each guest only once."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}, {"vmid": 201, "kind": "qemu"}])
    calls = []
    base = _restart_run(calls)

    async def _crash_on_201_status(argv, **kw):
        if argv[1:3] == ["status", "201"]:
            raise RuntimeError("simulated crash")
        return await base(argv, **kw)

    monkeypatch.setattr(pve_cmds, "_run", _crash_on_201_status)
    with pytest.raises(RuntimeError):
        asyncio.run(pve_cmds._restart_shutdown_guests())
    assert pve_cmds._load_shutdown() == [{"vmid": 201, "kind": "qemu"}]
    # After the crash 200 reports running; 201 is still stopped.
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, statuses={200: "running"}))
    assert asyncio.run(pve_cmds._restart_shutdown_guests()) == ([201], [])
    assert [c for c in calls if c[1] == "start"] == [["qm", "start", "200"], ["qm", "start", "201"]]
    assert pve_cmds._load_shutdown() == []


def test_save_round_trips_and_empty_list_removes_file(monkeypatch, tmp_path):
    """The state is written atomically (no temp file left) and reads back intact; an
    empty list removes the file."""
    state = tmp_path / "m.json"
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", state)
    recs = [{"vmid": 200, "kind": "qemu"}, {"vmid": 300, "kind": "lxc"}]
    pve_cmds._save_shutdown(recs)
    assert pve_cmds._load_shutdown() == recs
    assert list(tmp_path.glob("*.tmp")) == []
    pve_cmds._save_shutdown([])
    assert not state.exists() and pve_cmds._load_shutdown() == []


@pytest.mark.parametrize("content", ["", "   \n\t\n", "[pending]\nhostpci0: mapping=gpu-a\n"])
def test_empty_config_stops_drain_before_vm_mutation(monkeypatch, tmp_path, content):
    """An empty or whitespace-only config file is unreadable, not 'no PCI': the drain
    raises before any migrate, shutdown or stop of the guest."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "open", lambda path, *a, **kw: io.StringIO(content),
                        raising=False)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}, {"vmid": 201, "status": "running"}]))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] == "qm" and c[1] != "config"]
    assert pve_cmds._load_shutdown() == []

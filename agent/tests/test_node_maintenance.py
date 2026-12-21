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

import ha_proof_fixtures as hf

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
MANAGER = hf.HAFrames({"pve1": "maintenance", "pve2": "online"},
                      {"vm:100": {"node": "pve1", "state": "migrate"},
                       "vm:101": {"node": "pve2", "state": "started"},
                       "vm:102": {"node": "pve1", "state": "stopped"}})


# A valid HA status with no HA services: the answer a healthy, idle cluster gives.
# Fakes that don't care about HA use it, because an unset (empty) reply is unreadable.
EMPTY_HA = hf.HAFrames({"pve1": "online", "pve2": "online"}, {})


def _fake_run(outputs, calls):
    """A pve_cmds._run stand-in keyed by pvesh path (or argv[0]). The native HA frame follows the last
    valid manager sample unless the test supplies its own."""
    hf.reset()

    async def _run(argv, **_kw):
        calls.append(argv)
        key = argv[2] if argv[0] == "pvesh" else argv[0]
        default = hf.answer(hf.queue_answer) if key == hf.QUEUE_KEY else (0, "")
        rc, out = hf.answer(outputs.get(key, default))
        return rc, (out if isinstance(out, str) else json.dumps(out)).encode(), b"boom"
    return _run


@pytest.fixture(autouse=True)
def _ha_boot_and_journals(monkeypatch, tmp_path):
    """Isolate the journal and intent files and treat HA startup as already verified; the boot
    verifier itself is exercised in test_maintenance_ha_proof.py."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "pve_maintenance.json")
    monkeypatch.setattr(pve_cmds, "_ha_boot_verified", True)
    monkeypatch.setattr(pve_cmds, "_ha_boot_task", None)
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_TIMEOUT_S", 1)  # fail fast, never a real 40 s wait
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0.01)


async def _noop_drain(*_a):
    return None


def test_cluster_info_only_for_multi_node_clusters(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, CLUSTER)}, calls))
    assert asyncio.run(pve_cmds.cluster_info()) == {"name": "lab", "node": "pve1", "nodes": 2}
    standalone = [{"type": "node", "name": "pve1", "local": 1}]
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, standalone)}, calls))
    assert asyncio.run(pve_cmds.cluster_info()) == {}
    # An unreadable topology is never a verified standalone host: it raises instead of returning {}.
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (1, "")}, calls))
    with pytest.raises(pve_cmds.PveError):
        asyncio.run(pve_cmds.cluster_info())


def test_maintenance_enable_reports_ha_guests_still_on_the_node(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, CLUSTER),
        "/cluster/ha/status/manager_status": MANAGER.manager,
        "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}, calls))
    monkeypatch.setattr(pve_cmds, "_drain_node", _noop_drain)
    r = asyncio.run(pve_cmds.node_maintenance("enable"))
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert r["maintenance"] is True and r["ha_guests"] == ["vm:100"] and r["local_guests"] == []


@pytest.mark.parametrize("kind,ha_kind", [("qemu", "vm"), ("lxc", "ct")])
@pytest.mark.parametrize("active", [False, True])
def test_status_counts_running_ha_guests_even_when_ha_reports_inactive(
        monkeypatch, tmp_path, kind, ha_kind, active):
    """A running HA guest cannot disappear from both drain status lists."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    async def ha(_node):
        return ({"node_status": {"pve1": "maintenance"}},
                [f"{ha_kind}:200"] if active else [], {200})

    async def guests(_node):
        return [f"{kind}:200"]

    monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "running_guests_strict", guests)
    result = asyncio.run(pve_cmds.node_maintenance("status"))
    assert result["ha_guests"] == ([f"{ha_kind}:200"] if active else [])
    assert result["local_guests"] == ([] if active else [f"{kind}:200"])


def test_status_reports_drain_failure_that_finishes_during_status_read(monkeypatch, tmp_path):
    """A drain failing during an awaited status read cannot be reported as complete."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    async def guests(_node):
        return []

    async def scenario():
        release = asyncio.Event()

        async def drain():
            await release.wait()
            raise pve_cmds.PveError("drain failed")

        async def ha(_node):
            release.set()
            await asyncio.sleep(0)
            return {"node_status": {"pve1": "maintenance"}}, [], set()

        monkeypatch.setattr(pve_cmds, "_drain_task", asyncio.create_task(drain()))
        monkeypatch.setattr(pve_cmds, "_ha_state", ha)
        await asyncio.sleep(0)
        return await pve_cmds.node_maintenance("status")

    monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
    monkeypatch.setattr(pve_cmds, "running_guests_strict", guests)
    result = asyncio.run(scenario())
    assert result["status"] == "ERROR"
    assert "drain failed" in result["message"]


def test_maintenance_failure_and_bad_action(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": EMPTY_HA.manager,
        "ha-manager": (2, "")}, calls))
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "ERROR" and "boom" in r["message"]
    assert asyncio.run(pve_cmds.node_maintenance("reboot"))["status"] == "ERROR"


def test_maintenance_mutations_are_serialized_while_status_remains_available(monkeypatch):
    """A second transition cannot race an in-flight enable."""
    monkeypatch.setattr(pve_cmds, "_maintenance_mutating", False)

    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def handler(action):
            if action == "enable":
                entered.set()
                await release.wait()
            return {"status": "SUCCESS", "action": action}

        monkeypatch.setattr(pve_cmds, "_node_maintenance", handler)
        first = asyncio.create_task(pve_cmds.node_maintenance("enable"))
        await entered.wait()
        assert (await pve_cmds.node_maintenance("disable"))["status"] == "ERROR"
        assert (await pve_cmds.node_maintenance("status"))["status"] == "SUCCESS"
        release.set()
        assert (await first)["status"] == "SUCCESS"

    asyncio.run(scenario())


def test_drain_migrates_then_shuts_down_what_cannot_move(monkeypatch, tmp_path):
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)
    calls = []

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == hf.QUEUE_KEY:
            return 0, hf.queue_answer()[1].encode(), b""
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


def test_preflight_drain_waits_for_maintenance_before_migration(monkeypatch, tmp_path):
    """A successful enable request is not yet confirmation of maintenance."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    events = []
    states = iter(["online", "maintenance"])

    async def cluster(_node):
        return "pve1", True, ["pve2"]

    async def ha(_node):
        state = next(states)
        events.append(state)
        return {"node_status": {"pve1": state}}, [], set()

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def config(_vmid, _kind):
        return "memory: 2048\n"

    async def run(argv, **_kwargs):
        events.append(argv[:2])
        return 0, b"", b""

    async def sleep(_seconds):
        return None

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", config)
    monkeypatch.setattr(pve_cmds, "_run", run)
    monkeypatch.setattr(pve_cmds, "asyncio", types.SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
    asyncio.run(pve_cmds._drain_node("pve1", True, set(), require_maintenance=True))
    assert events == ["online", "maintenance", ["qm", "migrate"]]


@pytest.mark.parametrize("pci", [False, True])
def test_preflight_drain_never_forces_or_stops_unmigrated_guests(monkeypatch, tmp_path, pci):
    """Rolling patch fails rather than hard-stopping PCI or shutting down other guests."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []

    async def cluster(_node):
        return "pve1", True, ["pve2"]

    async def ha(_node):
        return {"node_status": {"pve1": "maintenance"}}, [], set()

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def config(_vmid, _kind):
        return "memory: 2048\n" + ("hostpci0: 0000:03:00.0\n" if pci else "")

    async def run(argv, **_kwargs):
        calls.append(argv)
        return 1, b"", b"failure"

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", config)
    monkeypatch.setattr(pve_cmds, "_run", run)
    with pytest.raises(pve_cmds.PveError, match="graceful shutdown failed" if pci else "could not migrate"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), require_maintenance=True))
    assert [call[1] for call in calls] == (["shutdown"] if pci else ["migrate"])


def test_preflight_drain_stops_if_new_blockers_appear(monkeypatch, tmp_path):
    """New locks need a fresh hub-authorized preflight, not an unattended unlock."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []

    async def cluster(_node):
        return "pve1", True, ["pve2"]

    async def ha(_node):
        return {"node_status": {"pve1": "maintenance"}}, [], set()

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def blockers(_node):
        return [{"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}]

    async def run(argv, **_kwargs):
        calls.append(argv)
        return 0, b"", b""

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_run", run)
    with pytest.raises(pve_cmds.PveError, match="restart preflight"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True, require_maintenance=True))
    assert calls == []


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
        if argv[0] == hf.QUEUE_KEY:
            return 0, hf.queue_answer()[1].encode(), b""
        if argv[0] == "pvesh":
            out = {"/cluster/status": cluster_rows,
                   "/nodes/pve1/qemu": qemu_rows, "/nodes/pve1/lxc": [],
                   **hf.bodies(EMPTY_HA)}.get(argv[2], [])
            out = out() if callable(out) else out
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


def test_ha_pci_shutdown_waits_for_stopped_state(monkeypatch, tmp_path):
    """Track the HA shutdown before dispatch and only finish after it stops."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    calls = []

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def config(_vmid, _kind):
        return "memory: 2048\nhostpci0: 0000:03:00.0\n"

    async def ha_state(_node):
        state = "stopped" if calls else "started"
        return ({"node_status": {"pve1": "maintenance"},
                 "service_status": {"vm:200": {"node": "pve1", "state": state}}},
                [] if calls else ["vm:200"], {200})

    async def run(argv, **_kwargs):
        assert pve_cmds._load_shutdown() == [
            {"vmid": 200, "kind": "qemu", "ha_phase": "stop_pending"}]
        calls.append(argv)
        return 0, b"", b""

    async def guest_state(_vmid, _kind):
        return "stopped"

    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", config)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha_state)
    monkeypatch.setattr(pve_cmds, "_guest_state", guest_state)
    monkeypatch.setattr(pve_cmds, "_run", run)
    asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}))
    assert calls == [["qm", "shutdown", "200"]]
    assert pve_cmds._load_shutdown() == [
        {"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}]


def test_maintenance_blockers_include_vm_locks_and_active_tasks(monkeypatch):
    """A VM lock or running backup keeps maintenance waiting."""
    async def cluster(_node):
        return "pve1", True, ["pve2"]

    async def get(path):
        if path == "/cluster/resources":
            return [{"type": "qemu", "vmid": 200, "node": "pve1"},
                    {"type": "qemu", "vmid": 201, "node": "pve2"}]
        if path == "/nodes/pve1/qemu/200/config":
            return {"lock": "backup"}
        return {"memory": 1024}

    async def run(argv, **_kwargs):
        tasks = ([{"type": "qmdelsnapshot", "status": "RUNNING"}]
                 if argv[2] == "/nodes/pve2/tasks" else [])
        return 0, json.dumps(tasks).encode(), b""

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_pvesh_json", get)
    monkeypatch.setattr(pve_cmds, "_run", run)
    assert asyncio.run(pve_cmds._maintenance_blockers("pve1")) == [
        {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"},
        {"type": "task", "node": "pve2", "task": "qmdelsnapshot"}]
    assert asyncio.run(pve_cmds._maintenance_blockers("pve1", local_only=True)) == [
        {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}]


def test_maintenance_blockers_fail_closed_on_unreadable_config(monkeypatch):
    """An unreadable config is not evidence that the VM is unlocked."""
    async def cluster(_node):
        return "pve1", True, []

    async def get(path):
        return [{"type": "qemu", "vmid": 200, "node": "pve1"}] \
            if path == "/cluster/resources" else None

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_pvesh_json", get)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, []))
    with pytest.raises(pve_cmds.PveError, match="cannot read qemu 200 config"):
        asyncio.run(pve_cmds._maintenance_blockers("pve1"))


def test_expired_local_vm_lock_is_rechecked_and_unlocked(monkeypatch):
    """Unlock only the same VM and lock that survived the wait."""
    lock = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    calls = []

    async def blockers(_node):
        return [] if calls else [lock]

    async def run(argv, **_kwargs):
        calls.append(argv)
        return 0, b"", b""

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_run", run)
    asyncio.run(pve_cmds._unlock_maintenance_vms("pve1", [lock]))
    assert calls == [["qm", "unlock", "200"]]


def test_expired_lock_cannot_unlock_a_moved_or_changed_vm(monkeypatch):
    """A changed owner or lock needs a new wait, not an unlock."""
    lock = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    calls = []

    async def blockers(_node):
        return [{**lock, "node": "pve2"}]

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
    with pytest.raises(pve_cmds.PveError, match="lock or owner changed"):
        asyncio.run(pve_cmds._unlock_maintenance_vms("pve1", [lock]))
    assert calls == []


def test_expired_lock_is_not_unlocked_after_preflight_cancel(monkeypatch):
    """Cancellation during the lock recheck prevents dispatching qm unlock."""
    lock = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    calls = []

    async def blockers(_node):
        return [lock]

    def cancelled():
        raise pve_cmds.PveError("preflight cancelled")

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
    with pytest.raises(pve_cmds.PveError, match="preflight cancelled"):
        asyncio.run(pve_cmds._unlock_maintenance_vms("pve1", [lock], check=cancelled))
    assert calls == []


def test_maintenance_waits_for_lock_and_continues_when_it_clears(monkeypatch):
    """A lock that clears naturally is never force-unlocked."""
    lock = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    replies = iter([[lock], []])
    unlocked = []

    async def blockers(_node):
        return next(replies)

    async def unlock(_node, expired):
        unlocked.extend(expired)

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_unlock_maintenance_vms", unlock)
    monkeypatch.setattr(pve_cmds, "_LOCK_POLL_S", 0)
    asyncio.run(pve_cmds._wait_maintenance_blockers("pve1"))
    assert unlocked == []


def test_maintenance_unlocks_only_after_lock_timeout(monkeypatch):
    """The same lock must persist through the timeout before unlock."""
    lock = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    replies = iter([[lock], [lock], []])
    clock = iter([0, 0, 3600])
    unlocked = []

    async def blockers(_node):
        return next(replies)

    async def unlock(_node, expired):
        unlocked.extend(expired)

    monkeypatch.setattr(pve_cmds, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_unlock_maintenance_vms", unlock)
    monkeypatch.setattr(pve_cmds, "_LOCK_POLL_S", 0)
    asyncio.run(pve_cmds._wait_maintenance_blockers("pve1"))
    assert unlocked == [lock]


def test_later_lock_gets_its_own_hour_after_first_unlock(monkeypatch):
    """A later lock must not be unlocked early or abort the remaining wait."""
    first = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    second = {**first, "vmid": 201}
    replies = iter([[first], [first, second], [first, second], [second], []])
    clock = iter([0, 0, 1800, 3600, 5400])
    unlocked = []

    async def blockers(_node):
        return next(replies)

    async def unlock(_node, expired):
        unlocked.append(expired)

    monkeypatch.setattr(pve_cmds, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_unlock_maintenance_vms", unlock)
    monkeypatch.setattr(pve_cmds, "_LOCK_POLL_S", 0)
    asyncio.run(pve_cmds._wait_maintenance_blockers("pve1"))
    assert unlocked == [[first], [second]]


def test_preflight_leaves_remote_unlock_to_its_own_node(monkeypatch):
    """Each agent checks and unlocks its own VMs, not remote ones."""
    local = {"type": "lock", "node": "pve1", "kind": "qemu", "vmid": 200, "lock": "backup"}
    replies = iter([[local], [local], []])
    clock = iter([0, 0, 3600])
    unlocked = []

    async def blockers(_node, *, local_only):
        assert local_only is True
        return next(replies)

    async def unlock(_node, expired, *, check):
        check()
        unlocked.extend(expired)

    monkeypatch.setattr(pve_cmds, "time", types.SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_unlock_maintenance_vms", unlock)
    monkeypatch.setattr(pve_cmds, "_LOCK_POLL_S", 0)
    asyncio.run(pve_cmds._wait_maintenance_blockers("pve1", check=lambda: None,
                                                   local_unlock_only=True))
    assert unlocked == [local]


async def _online_ha(_node):
    """Fake ``_ha_state``: HA reads cleanly with every named member ``online`` and no HA guests."""
    return {"node_status": {"pve1": "online", "pve2": "online"}, "service_status": {}}, [], set()


def test_preflight_returns_immediately_and_tracks_the_request(monkeypatch):
    """The hub can poll the same preflight while its lock wait runs."""
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_ha_state", _online_ha)
    request_id = "1" * 32

    async def scenario():
        release = asyncio.Event()

        async def wait(_node, _cluster, _nodes):
            await release.wait()

        async def topology():
            return "pve1", True, ["pve1", "pve2"]

        async def cluster_view(_node):
            return "pve1", True, ["pve2"]

        async def cluster_info():
            return {"name": "lab", "node": "pve1", "nodes": 2}

        monkeypatch.setattr(pve_cmds, "_run_maintenance_preflight", wait)
        monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
        monkeypatch.setattr(pve_cmds, "_cluster_view", cluster_view)
        monkeypatch.setattr(pve_cmds, "cluster_info", cluster_info)
        start = await pve_cmds.node_maintenance(f"preflight-start:{request_id}")
        assert start == {"status": "SUCCESS", "preflight": "running", "busy": False,
                         "node": "pve1", "cluster": "lab", "nodes": ["pve1", "pve2"],
                         "maintenance_safety_v2": True}
        wrong = await pve_cmds.node_maintenance(f"preflight-status:{'2' * 32}")
        assert wrong["status"] == "ERROR"
        release.set()
        await pve_cmds._preflight_task
        ready = await pve_cmds.node_maintenance(f"preflight-status:{request_id}")
        assert ready == {**start, "preflight": "ready"}

    asyncio.run(scenario())


def test_preflight_unlock_needs_an_expired_lock_and_fresh_grant(monkeypatch):
    """A hub grant is accepted only while the preflight is waiting to unlock."""
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_preflight_unlock_pending", False)
    monkeypatch.setattr(pve_cmds, "_preflight_unlock_granted", False)
    monkeypatch.setattr(pve_cmds, "_ha_state", _online_ha)
    request_id = "1" * 32

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    async def cluster_view(_node):
        return "pve1", True, ["pve2"]

    async def cluster_info():
        return {"name": "lab", "node": "pve1", "nodes": 2}

    async def wait(_node, _cluster, _nodes):
        await pve_cmds._await_preflight_unlock()

    async def scenario():
        monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
        monkeypatch.setattr(pve_cmds, "_cluster_view", cluster_view)
        monkeypatch.setattr(pve_cmds, "cluster_info", cluster_info)
        monkeypatch.setattr(pve_cmds, "_run_maintenance_preflight", wait)
        await pve_cmds.node_maintenance(f"preflight-start:{request_id}")
        early = await pve_cmds.node_maintenance(f"preflight-unlock:{request_id}")
        assert early["status"] == "ERROR"
        await asyncio.sleep(0)
        pending = await pve_cmds.node_maintenance(f"preflight-status:{request_id}")
        assert pending["preflight"] == "unlock-required"
        granted = await pve_cmds.node_maintenance(f"preflight-unlock:{request_id}")
        assert granted["status"] == "SUCCESS"
        await pve_cmds._preflight_task
        ready = await pve_cmds.node_maintenance(f"preflight-status:{request_id}")
        assert ready["preflight"] == "ready"

    asyncio.run(scenario())


def test_preflight_checks_coordinator_lease_before_unlock(monkeypatch):
    """An abandoned preflight must not unlock after the coordinator goes away."""
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_preflight_heartbeat", 0.0)
    monkeypatch.setattr(pve_cmds, "time", types.SimpleNamespace(monotonic=lambda: 91.0))
    with pytest.raises(pve_cmds.PveError, match="coordinator disconnected"):
        pve_cmds._check_preflight_lease()


def test_enable_refuses_new_locks_after_preflight(monkeypatch):
    """A lock appearing after the wait prevents maintenance from starting."""
    request_id = "1" * 32
    monkeypatch.setattr(pve_cmds, "_preflight_id", request_id)
    monkeypatch.setattr(pve_cmds, "_preflight_node", "pve1")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_check_preflight_lease", lambda: None)
    calls = []

    async def blockers(_node):
        return [{"type": "lock", "node": "pve2", "kind": "qemu", "vmid": 201, "lock": "backup"}]

    async def scenario():
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        monkeypatch.setattr(pve_cmds, "_preflight_task", task)
        monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
        monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
        return await pve_cmds.node_maintenance(f"enable-preflight:{request_id}")

    result = asyncio.run(scenario())
    assert result["status"] == "ERROR" and "blockers appeared" in result["message"]
    assert calls == []


def test_preflight_enable_checks_locks_during_drain(monkeypatch, tmp_path):
    """A preflight-enabled drain must check for blockers that arrive later."""
    request_id = "1" * 32
    monkeypatch.setattr(pve_cmds, "_preflight_id", request_id)
    monkeypatch.setattr(pve_cmds, "_preflight_node", "pve1")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_check_preflight_lease", lambda: None)
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []

    async def blockers(_node):
        return []

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    reads = []

    async def ha(_node):
        # The preflight enable must read every member online right before the ha-manager change;
        # the post-enable read then shows this node in maintenance.
        reads.append(1)
        state = "online" if len(reads) == 1 else "maintenance"
        return {"node_status": {"pve1": state, "pve2": "online"}}, [], set()

    async def no_guests(*_args):
        return []

    async def drain(_node, _clustered, _managed, **kwargs):
        calls.append(kwargs)

    async def scenario():
        task = asyncio.create_task(asyncio.sleep(0))
        await task
        monkeypatch.setattr(pve_cmds, "_preflight_task", task)
        result = await pve_cmds.node_maintenance(f"enable-preflight:{request_id}")
        await pve_cmds._drain_task
        return result

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "running_guests_strict", no_guests)
    monkeypatch.setattr(pve_cmds, "_running_guests", no_guests)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, []))
    monkeypatch.setattr(pve_cmds, "_drain_node", drain)
    assert asyncio.run(scenario())["status"] == "SUCCESS"
    assert calls == [{"check_locks": True, "require_maintenance": True}]


def _lock(vmid, lock="migrate", kind="qemu", node="pve1"):
    """A maintenance blocker for one VM lock."""
    return {"type": "lock", "node": node, "kind": kind, "vmid": vmid, "lock": lock}


def _ha_at(node, state, vmid=202):
    """HA services: the PCI HA guest 200 stays ``started`` on pve1, and guest ``vm:<vmid>``
    (202 by default, the HA guest HA moves) is on ``node`` in ``state``."""
    return {"vm:200": {"node": "pve1", "state": "started"},
            f"vm:{vmid}": {"node": node, "state": state}}


# Maintenance-drain lock cases: (blockers, HA services, expected). "allowed" means the
# drain may act on its target (PCI 200 or non-HA 201); any other value is a regex the
# PveError must match (blocked or refused). HA-moved guest 202 is never the drain target.
_BLOCKED = "restart preflight"
_DRAIN_LOCK_CASES = {
    "ha_local_migrate": ([_lock(202)], _ha_at("pve1", "migrate"), "allowed"),
    "ha_local_relocate": ([_lock(202)], _ha_at("pve1", "relocate"), "allowed"),
    "non_ha_migrate": ([_lock(201)], _ha_at("pve1", "migrate"), _BLOCKED),
    "ha_peer_migrate": ([_lock(202)], _ha_at("pve2", "migrate"), _BLOCKED),
    "ha_started_not_migrating": ([_lock(202)], _ha_at("pve1", "started"), _BLOCKED),
    "ha_malformed_state": ([_lock(202)], _ha_at("pve1", "bogus"), "unknown state"),
    "ha_malformed_service_id": ([_lock(202)], {**_ha_at("pve1", "migrate"), "bogus": {}},
                                "malformed"),
    "backup_lock": ([_lock(202, "backup")], _ha_at("pve1", "migrate"), _BLOCKED),
    "snapshot_lock": ([_lock(202, "snapshot")], _ha_at("pve1", "migrate"), _BLOCKED),
    "lxc_lock_for_vm_service": ([_lock(202, kind="lxc")], _ha_at("pve1", "migrate"), _BLOCKED),
    "lock_owned_by_peer": ([_lock(202, node="pve2")], _ha_at("pve1", "migrate"), _BLOCKED),
    "active_backup_task": ([{"type": "task", "node": "pve1", "task": "vzdump"}],
                           _ha_at("pve1", "migrate"), _BLOCKED),
}


def _drain_guard_run(calls, services):
    """Fake ``_run`` for a draining host: PCI HA guest 200, non-HA guest 201 and HA guest 202,
    all running, and peer pve2 online. HA reports ``services`` until a ``qm shutdown`` runs,
    then every service reads ``stopped``, as the real ha-manager does after a graceful shutdown."""
    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == hf.QUEUE_KEY:
            return 0, hf.queue_answer()[1].encode(), b""
        if argv[0] != "pvesh":
            return 0, b"", b""
        if argv[2] == hf.MANAGER_PATH:
            done = any(c[:2] == ["qm", "shutdown"] for c in calls)
            svc = {sid: ({**sv, "state": "stopped"} if done else sv) for sid, sv in services.items()}
            out = hf.HAFrames({"pve1": "maintenance", "pve2": "online"}, svc).manager()[1]
        else:
            out = {"/cluster/status": CLUSTER,
                   "/nodes/pve1/qemu": [{"vmid": 200, "status": "running"},
                                        {"vmid": 201, "status": "running"},
                                        {"vmid": 202, "status": "running"}],
                   "/nodes/pve1/lxc": []}.get(argv[2], [])
        return 0, json.dumps(out).encode(), b""
    return _run


@pytest.mark.parametrize("case", sorted(_DRAIN_LOCK_CASES))
@pytest.mark.parametrize("site", ["ha_pci", "node_loop"])
def test_maintenance_drain_lock_filter_at_both_sites(monkeypatch, tmp_path, site, case):
    """Only an HA-driven migrate lock is ignored. Other locks, tasks and HA states block, and
    a malformed HA status fails closed, all before any guest is shut down or migrated.
    ``ha_pci`` checks inside _drain_ha_pci (guest 200 is a PCI HA guest); ``node_loop``
    checks inside the _drain_node loop (guest 200 is HA and non-PCI, guest 201 is not HA)."""
    blockers, services, expect = _DRAIN_LOCK_CASES[case]
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    confs = {200: "memory: 2048\nhostpci0: 0000:03:00.0\n" if site == "ha_pci"
             else "memory: 2048\n", 201: "memory: 2048\n", 202: "memory: 2048\n"}
    calls = []

    async def maintenance_blockers(_node):
        return blockers

    async def vm_text(vmid, _kind):
        return confs[vmid]

    async def guest_state(_vmid, _kind):
        return "stopped"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", maintenance_blockers)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_guest_state", guest_state)
    monkeypatch.setattr(pve_cmds, "_run", _drain_guard_run(calls, services))
    if site == "ha_pci":
        drain = pve_cmds._drain_ha_pci("pve1", {200, 202}, check_locks=True)
    else:
        drain = pve_cmds._drain_node("pve1", True, {200, 202}, check_locks=True)

    if expect == "allowed":
        asyncio.run(drain)
        if site == "ha_pci":
            assert ["qm", "shutdown", "200"] in calls
        else:
            assert ["qm", "migrate", "201", "pve2", "--online"] in calls
    else:
        with pytest.raises(pve_cmds.PveError, match=expect):
            asyncio.run(drain)
        assert not [c for c in calls if c[0] in ("qm", "pct")]
        assert pve_cmds._load_shutdown() == []


def test_maintenance_blockers_still_report_the_ha_migrate_lock(monkeypatch):
    """The strict preflight view keeps reporting the HA migrate lock; only the drain ignores it."""
    async def cluster(_node):
        return "pve1", True, ["pve2"]

    async def get(path):
        if path == "/cluster/resources":
            return [{"type": "qemu", "vmid": 200, "node": "pve1"}]
        return {"lock": "migrate"}

    monkeypatch.setattr(pve_cmds, "_cluster_view", cluster)
    monkeypatch.setattr(pve_cmds, "_pvesh_json", get)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/nodes/pve1/tasks": (0, "[]"), "/nodes/pve2/tasks": (0, "[]")}, []))
    assert asyncio.run(pve_cmds._maintenance_blockers("pve1")) == [_lock(200)]


def test_ha_pci_target_own_migrate_lock_blocks_shutdown(monkeypatch, tmp_path):
    """The PCI HA guest's own migrate or relocate lock is never ignored: the drain is about
    to shut that guest down, so it refuses before any guest action, even though HA says it
    is moving."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []

    async def maintenance_blockers(_node):
        return [_lock(200)]

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: 0000:03:00.0\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", maintenance_blockers)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    for state in ("migrate", "relocate"):
        calls.clear()
        services = {"vm:200": {"node": "pve1", "state": state}}
        monkeypatch.setattr(pve_cmds, "_run", _drain_guard_run(calls, services))
        with pytest.raises(pve_cmds.PveError, match=_BLOCKED):
            asyncio.run(pve_cmds._drain_ha_pci("pve1", {200, 202}, check_locks=True))
        assert not [c for c in calls if c[0] in ("qm", "pct")]
        assert pve_cmds._load_shutdown() == []


@pytest.mark.parametrize("state", ["error", "freeze", "recovery", "migrate"])
def test_ha_pci_shutdown_refused_unless_ha_state_is_started(monkeypatch, tmp_path, state):
    """A running PCI HA guest whose HA service is not `started` (error, freeze, recovery or a
    transition) is never shut down: the drain refuses before recording stop_pending or
    running qm shutdown, so the stop cannot be queued and acted on later."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    calls = []

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: 0000:03:00.0\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    services = {"vm:200": {"node": "pve1", "state": state}}
    monkeypatch.setattr(pve_cmds, "_run", _drain_guard_run(calls, services))
    with pytest.raises(pve_cmds.PveError, match=f"vm:200.*{state}.*shutdown refused"):
        asyncio.run(pve_cmds._drain_ha_pci("pve1", {200, 202}))
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert pve_cmds._load_shutdown() == []


def test_unresolved_ha_shutdown_is_not_restarted(monkeypatch, tmp_path):
    """An uncertain HA shutdown remains recorded rather than being restarted."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    records = [{"vmid": 200, "kind": "qemu", "ha_phase": "stop_pending"}]
    pve_cmds._save_shutdown(records)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and failures
    assert calls == [] and pve_cmds._load_shutdown() == records


def test_ha_guest_record_is_dropped_only_when_live_ha_reads_started(monkeypatch, tmp_path):
    """An HA-stopped guest is restored by HA, never by hand: its record goes only when a live
    HA read shows the service started."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}])
    calls = []

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    async def ha(_node):
        return {"node_status": {"pve1": "online", "pve2": "online"},
                "service_status": {"vm:200": {"node": "pve1", "state": "started"}}}, [], set()
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha)
    monkeypatch.setattr(pve_cmds, "_run", _restart_run(calls, statuses={200: "running"}))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and failures == []
    assert calls == []
    assert pve_cmds._load_shutdown() == []


def test_drain_shuts_down_mapped_pci_vm_without_migration(monkeypatch, tmp_path):
    """A mapped PCI device is shut down without a migration attempt."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n")
    assert not any(c[:2] == ["qm", "migrate"] for c in calls)
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_drain_force_stops_mapped_pci_after_shutdown_fails(monkeypatch, tmp_path):
    """A mapped PCI VM is force-stopped only after graceful shutdown fails."""
    calls = _one_vm_drain(monkeypatch, tmp_path,
                          "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n",
                          failing=[("qm", "shutdown")])
    assert not any(c[:2] == ["qm", "migrate"] for c in calls)
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert ["qm", "stop", "200"] in calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_non_pci_vm_is_not_forced_off_after_shutdown_failure(monkeypatch, tmp_path):
    """Force-off approval applies only to PCI-attached VMs."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    calls = []

    async def vm_text(_vmid, _kind):
        return "memory: 2048\n"

    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}],
        failing=[("qm", "migrate"), ("qm", "shutdown")]))
    with pytest.raises(pve_cmds.PveError, match="force-off not approved"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert not any(c[:2] == ["qm", "stop"] for c in calls)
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
    assert pve_cmds._has_pci_passthrough(content) is False
    assert pve_cmds._has_pci_passthrough("hostpci0: 0000:03:00.0\n") is True
    assert pve_cmds._has_pci_passthrough("hostpci0: mapping=gpu-a\n") is True
    assert pve_cmds._has_pci_passthrough("hostpci0:  mapping=gpu-a\n") is True
    assert pve_cmds._has_pci_passthrough(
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
        if argv[0] == hf.QUEUE_KEY:
            return 0, hf.queue_answer()[1].encode(), b""
        if argv[0] == "pvesh":
            out = {"/cluster/status": cluster_rows or [], **hf.bodies(EMPTY_HA)}.get(argv[2], [])
            out = out() if callable(out) else out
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


def _late_backup_blockers(state):
    """Maintenance blockers that show a backup lock on guest 200 only after ``state['appeared']``
    is set, so a test can make the backup start at an exact point of the drain."""
    async def blockers(_node):
        return [_lock(200, "backup")] if state["appeared"] else []
    return blockers


def test_ha_pci_blocker_after_ha_wait_stops_before_shutdown(monkeypatch, tmp_path):
    """A backup that starts while the HA maintenance wait runs stops the PCI drain before the
    stop_pending record is written or qm shutdown runs. No record is left behind."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    state = {"appeared": False}
    calls = []

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: 0000:03:00.0\n"

    async def ha_state(_node):
        state["appeared"] = True  # the backup starts during the HA wait
        return ({"node_status": {"pve1": "maintenance"},
                 "service_status": {"vm:200": {"node": "pve1", "state": "started"}}},
                [], {200})

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", _late_backup_blockers(state))
    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha_state)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
    with pytest.raises(pve_cmds.PveError, match="restart preflight"):
        asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}, check_locks=True))
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert pve_cmds._load_shutdown() == []


def test_drain_blocker_during_config_read_stops_before_migration(monkeypatch, tmp_path):
    """A backup that starts while the guest config is read stops the drain before the
    migration, so the guest is not moved, shut down or recorded."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    state = {"appeared": False}
    calls = []

    async def vm_text(_vmid, _kind):
        state["appeared"] = True  # the backup starts during the awaited config read
        return "memory: 2048\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", _late_backup_blockers(state))
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    with pytest.raises(pve_cmds.PveError, match="restart preflight"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert pve_cmds._load_shutdown() == []


def test_drain_blocker_after_failed_migration_skips_shutdown(monkeypatch, tmp_path):
    """A backup that starts during a failed migration stops the drain before the shutdown
    intent is written or the guest is shut down."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    state = {"appeared": False}
    calls = []
    failing_run = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}],
                                  failing=[("qm", "migrate")])

    async def run(argv, **kwargs):
        if argv[:2] == ["qm", "migrate"]:
            state["appeared"] = True  # the backup starts during the failing migration
        return await failing_run(argv, **kwargs)

    async def vm_text(_vmid, _kind):
        return "memory: 2048\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", _late_backup_blockers(state))
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", run)
    with pytest.raises(pve_cmds.PveError, match="restart preflight"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert len([c for c in calls if c[:2] == ["qm", "migrate"]]) == 1
    assert not [c for c in calls if c[0] == "qm" and c[1] in ("shutdown", "stop")]
    assert pve_cmds._load_shutdown() == []


def test_drain_blocker_after_failed_shutdown_skips_force_stop(monkeypatch, tmp_path):
    """A backup that starts during a failed graceful shutdown stops the drain before the hard
    stop. The restart intent written before the shutdown stays, so maintenance-off restarts it."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    state = {"appeared": False}
    calls = []
    failing_run = _qemu_drain_run(calls, [{"vmid": 200, "status": "running"}],
                                  failing=[("qm", "shutdown")])

    async def run(argv, **kwargs):
        if argv[:2] == ["qm", "shutdown"]:
            state["appeared"] = True  # the backup starts during the failing shutdown
        return await failing_run(argv, **kwargs)

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", _late_backup_blockers(state))
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", run)
    with pytest.raises(pve_cmds.PveError, match="restart preflight"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert len([c for c in calls if c[:2] == ["qm", "shutdown"]]) == 1
    assert not [c for c in calls if c[0] == "qm" and c[1] == "stop"]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_disable_during_pre_migration_blocker_check_stops_before_migrate(monkeypatch, tmp_path):
    """A disable that arrives while the pre-migration blocker check is in flight stops the drain
    before the migrate command runs. The check itself reports no blockers, so only the abort
    check after it can stop the migration."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    checks = []
    calls = []

    async def blockers(_node):
        checks.append(1)
        if len(checks) == 2:  # call 1 is the top-of-loop check; call 2 is pre-migration
            pve_cmds._drain_abort = True
        return []

    async def vm_text(_vmid, _kind):
        return "memory: 2048\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    with pytest.raises(pve_cmds._DrainAborted):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert len(checks) == 2
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert pve_cmds._load_shutdown() == []


def test_disable_during_pre_force_stop_blocker_check_skips_stop(monkeypatch, tmp_path):
    """A disable that arrives while the pre-force-stop blocker check is in flight stops the drain
    before the hard stop. The intent written before the failed shutdown is kept."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    checks = []
    calls = []

    async def blockers(_node):
        checks.append(1)
        if len(checks) == 3:  # 1: top-of-loop, 2: pre-persist, 3: pre-force-stop
            pve_cmds._drain_abort = True
        return []

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}], failing=[("qm", "shutdown")]))
    with pytest.raises(pve_cmds._DrainAborted):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert len(checks) == 3
    assert not [c for c in calls if c[0] == "qm" and c[1] == "stop"]
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_disable_during_final_ha_blocker_check_writes_no_record(monkeypatch, tmp_path):
    """A disable that arrives during the blocker check after the HA maintenance wait stops the PCI
    drain before the stop_pending record is written or qm shutdown runs."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    checks = []
    calls = []

    async def blockers(_node):
        checks.append(1)
        if len(checks) == 2:  # 1: before the HA wait, 2: after it
            pve_cmds._drain_abort = True
        return []

    async def guests(_node, _skip):
        return [(200, "qemu")]

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: 0000:03:00.0\n"

    async def ha_state(_node):
        return ({"node_status": {"pve1": "maintenance"},
                 "service_status": {"vm:200": {"node": "pve1", "state": "started"}}},
                [], {200})

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_running_guests", guests)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_ha_state", ha_state)
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({}, calls))
    with pytest.raises(pve_cmds._DrainAborted):
        asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}, check_locks=True))
    assert len(checks) == 2
    assert not [c for c in calls if c[0] in ("qm", "pct")]
    assert pve_cmds._load_shutdown() == []


def test_disable_during_pre_persist_blocker_check_writes_no_intent(monkeypatch, tmp_path):
    """A disable that arrives during the blocker check before the shutdown intent is written stops
    the drain before any restart record is persisted or the guest is shut down."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    checks = []
    calls = []

    async def blockers(_node):
        checks.append(1)
        if len(checks) == 2:  # 1: top-of-loop check, 2: pre-persist check
            pve_cmds._drain_abort = True
        return []

    async def vm_text(_vmid, _kind):
        return "memory: 2048\nhostpci0: mapping=gpu-a,pcie=1\n"

    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", blockers)
    monkeypatch.setattr(pve_cmds, "_vm_config_text", vm_text)
    monkeypatch.setattr(pve_cmds, "_run", _qemu_drain_run(
        calls, [{"vmid": 200, "status": "running"}]))
    with pytest.raises(pve_cmds._DrainAborted):
        asyncio.run(pve_cmds._drain_node("pve1", True, set(), check_locks=True))
    assert len(checks) == 2
    assert not [c for c in calls if c[0] == "qm" and c[1] in ("shutdown", "stop")]
    assert pve_cmds._load_shutdown() == []


# ---- a guest that migrates away mid-drain: skip only on a fresh proof that it left ----

_PCI_CONF = "memory: 2048\nhostpci0: 0000:03:00.0\n"


def _moving_run(calls, first_rows, later):
    """Fake ``_run`` for a 2-node cluster. The first qemu list on pve1 is ``first_rows``; later
    reads return ``later``, or are unreadable (rc 1) when ``later`` is None. Every other command
    succeeds. Records every argv."""
    qemu_reads = []

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == hf.QUEUE_KEY:
            return 0, hf.queue_answer()[1].encode(), b""
        if argv[0] == "pvesh":
            if argv[2] == "/nodes/pve1/qemu":
                qemu_reads.append(argv)
                if len(qemu_reads) == 1:
                    return 0, json.dumps(first_rows).encode(), b""
                if later is None:
                    return 1, b"", b"boom"
                return 0, json.dumps(later).encode(), b""
            out = {"/cluster/status": [CLUSTER[0], CLUSTER[1], {**CLUSTER[2], "online": 1}],
                   "/nodes/pve1/lxc": [], **hf.bodies(EMPTY_HA)}.get(argv[2], [])
            out = out() if callable(out) else out
            return 0, json.dumps(out).encode(), b""
        return 0, b"", b""
    return _run


async def _absent_config(_vmid, _kind):
    """A qemu config that reads as absent (the guest may have migrated away)."""
    return ""


def test_drain_skips_a_guest_proven_to_have_left_during_its_config_read(monkeypatch, tmp_path):
    """Missing config plus a fresh local list without the guest: skipped, and nothing touches it."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _absent_config)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _moving_run(calls, [{"vmid": 200, "status": "running"}], []))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] in ("qm", "pct")], calls
    assert pve_cmds._load_shutdown() == []


def test_drain_skips_a_stopped_local_guest_with_missing_config(monkeypatch, tmp_path):
    """A guest that is stopped locally is no longer running here: it needs no migration or shutdown,
    so a missing config is skipped with no VM mutation (a still-running one fails closed, below)."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _absent_config)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _moving_run(calls, [{"vmid": 200, "status": "running"}],
                                                      [{"vmid": 200, "status": "stopped"}]))
    asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] in ("qm", "pct")], calls
    assert pve_cmds._load_shutdown() == []


@pytest.mark.parametrize("later", [[{"vmid": 200, "status": "running"}], None],
                         ids=["still-local", "unreadable-lookup"])
def test_drain_missing_config_still_fails_closed_unless_departure_is_proven(monkeypatch, tmp_path, later):
    """Missing config with the guest still local, or an unreadable re-read, keeps the fail-closed error."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _absent_config)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _moving_run(calls, [{"vmid": 200, "status": "running"}], later))
    with pytest.raises(pve_cmds.PveError, match="cannot read the live config of qemu 200"):
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
    assert not [c for c in calls if c[0] in ("qm", "pct")], calls
@pytest.mark.parametrize("later,expect", [([], "skip"), ([{"vmid": 200, "status": "running"}], "still-local"),
                                          (None, "unreadable-lookup")],
                         ids=["departed", "still-local", "unreadable-lookup"])
def test_ha_pci_missing_config_skips_only_a_proven_departure(monkeypatch, tmp_path, later, expect):
    """The HA PCI drain treats missing config the same way: only a fresh local list proves the move."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _absent_config)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _moving_run(calls, [{"vmid": 200, "status": "running"}], later))
    if expect == "skip":
        asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}))
    else:
        with pytest.raises(pve_cmds.PveError, match="cannot read the live config of qemu 200"):
            asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}))
    assert not [c for c in calls if c[0] in ("qm", "pct")], calls


async def _ha_moved_to_pve2(_node):
    """HA reads vm:200 as started on pve2 (a peer), with this node online and no HA guest here."""
    return ({"node_status": {"pve1": "online", "pve2": "online"},
             "service_status": {"vm:200": {"node": "pve2", "state": "started"}}}, [], {200})


@pytest.mark.parametrize("later,expect", [([], "skip"), ([{"vmid": 200, "status": "running"}], "raise")],
                         ids=["proven-left", "still-local"])
def test_ha_moved_guest_is_skipped_only_when_a_fresh_list_shows_it_left(monkeypatch, tmp_path, later, expect):
    """HA says the guest is on a peer: skip only when the local list confirms it left; otherwise keep the error."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")

    async def _pci(_vmid, _kind):
        return _PCI_CONF
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _pci)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_moved_to_pve2)
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _moving_run(calls, [{"vmid": 200, "status": "running"}], later))
    if expect == "skip":
        asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}))
    else:
        with pytest.raises(pve_cmds.PveError, match="HA resource moved; drain stopped"):
            asyncio.run(pve_cmds._drain_ha_pci("pve1", {200}))
    assert not [c for c in calls if c[0] in ("qm", "pct")], calls

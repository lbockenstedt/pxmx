"""Fail-closed node_maintenance: an unreadable or malformed topology, HA state or guest
list changes nothing (no ha-manager call, no drain, no shutdown) and surfaces as an
error. Successful standalone and clustered paths are kept. No real pvesh or ha-manager."""
import asyncio
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

import ha_proof_fixtures as hf

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")
SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_mf")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_mf"] = _pkg


def _load(name):
    spec = importlib.util.spec_from_file_location(f"pxmx_agent_src_mf.{name}", SRC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("cs_guard")
pve_cmds = _load("pve_cmds")

STANDALONE_ROWS = [{"type": "node", "name": "pve1", "local": 1}]
CLUSTER_ROWS = [{"type": "cluster", "name": "lab"},
                {"type": "node", "name": "pve1", "local": 1, "online": 1},
                {"type": "node", "name": "pve2", "local": 0, "online": 1}]


def _ha(services, nodes=None, **kw):
    """A valid, freshly stamped cluster reply (a callable pvesh answer) with the given service_status."""
    return hf.HAFrames(nodes or {"pve1": "online", "pve2": "online"}, services, **kw).manager


VALID_HA = _ha({"vm:100": {"node": "pve1", "state": "started"},
                "vm:101": {"node": "pve2", "state": "stopped"}})


class _Seq(list):
    """Responses handed out in order (each a ``(rc, body)``); the last one repeats."""


def _recorder(outputs, calls):
    """Fake ``_run``. A pvesh path answers from ``outputs`` as ``(rc, body)``; a path that
    isn't listed is unreadable (rc 1). Every other command succeeds. Records every argv."""
    hf.reset()

    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] != "pvesh":
            if argv[0] != hf.QUEUE_KEY:
                return 0, b"", b""
            # The native queue follows the last valid manager sample, when the test did not supply one.
            rc, body = hf.answer(outputs.get(hf.QUEUE_KEY, hf.queue_answer))
            return rc, body.encode(), b"boom"
        value = outputs.get(argv[2], (1, ""))
        if isinstance(value, _Seq):
            value = value.pop(0) if len(value) > 1 else value[0]
        rc, body = hf.answer(value)
        text = body if isinstance(body, str) else json.dumps(body)
        return rc, text.encode(), b"boom"
    return _run


def _side_effects(calls):
    """Any command that changes state: an ha-manager call, a guest command, or a pvesh create."""
    return [c for c in calls if c[0] in ("ha-manager", "qm", "pct") or c[:2] == ["pvesh", "create"]]


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No drain or maintenance state leaks between tests."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    monkeypatch.setattr(pve_cmds, "_ha_boot_verified", True)  # the verifier is tested in test_maintenance_ha_proof
    monkeypatch.setattr(pve_cmds, "_ha_boot_task", None)
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_TIMEOUT_S", 1)  # fail fast, never a real 40 s wait
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0.01)


def _maintenance(monkeypatch, action, outputs, drain=None):
    """Run node_maintenance(action) on a recorded fake; return (result, calls, drain task)."""
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder(outputs, calls))
    if drain is not None:
        monkeypatch.setattr(pve_cmds, "_drain_node", drain)

    async def _go():
        # Mirror the OS_MAINTENANCE dispatcher: an exception surfaces as an ERROR result.
        try:
            r = await pve_cmds.node_maintenance(action)
        except Exception as e:  # noqa: BLE001
            r = {"status": "ERROR", "message": str(e)}
        task = pve_cmds._drain_task
        if task is not None:
            await asyncio.wait([task])
        return r
    r = asyncio.run(_go())
    return r, calls, pve_cmds._drain_task


# ---- topology: an unreadable, malformed or ambiguous status changes nothing ----

BAD_TOPOLOGY = {
    "unreadable": (1, ""),
    "not a list": (0, {"data": "x"}),
    "empty list": (0, []),
    "non-dict row": (0, ["pve1"]),
    "unknown row type": (0, [{"type": "weird", "name": "pve1", "local": 1}]),
    "no local node": (0, [{"type": "node", "name": "pve1", "local": 0}]),
    "two local nodes, no cluster row": (0, [{"type": "node", "name": "pve1", "local": 1},
                                            {"type": "node", "name": "pve2", "local": 1}]),
    "cluster row, no local node": (0, [{"type": "cluster", "name": "lab"},
                                       {"type": "node", "name": "pve2", "local": 0}]),
    "cluster row, two local nodes": (0, [{"type": "cluster", "name": "lab"},
                                         {"type": "node", "name": "pve1", "local": 1},
                                         {"type": "node", "name": "pve2", "local": 1}]),
    "local node without a name": (0, [{"type": "node", "local": 1}]),
    "local name not a string": (0, [{"type": "node", "name": 5, "local": 1}]),
    "peer without an online flag": (0, [{"type": "cluster", "name": "lab"},
                                        {"type": "node", "name": "pve1", "local": 1, "online": 1},
                                        {"type": "node", "name": "pve2", "local": 0}]),
    "peer with no name": (0, [{"type": "cluster", "name": "lab"},
                              {"type": "node", "name": "pve1", "local": 1, "online": 1},
                              {"type": "node", "name": None, "local": 0, "online": 1}]),
    "peer named like this host": (0, [{"type": "cluster", "name": "lab"},
                                      {"type": "node", "name": "pve1", "local": 1, "online": 1},
                                      {"type": "node", "name": "pve1", "local": 0, "online": 1}]),
}


@pytest.mark.parametrize("action", ["enable", "disable", "status"])
@pytest.mark.parametrize("label", sorted(BAD_TOPOLOGY))
def test_bad_topology_changes_nothing(monkeypatch, label, action):
    outputs = {"/cluster/status": BAD_TOPOLOGY[label], "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, task = _maintenance(monkeypatch, action, outputs)
    assert r["status"] == "ERROR", (label, action, r)
    assert _side_effects(calls) == [], (label, action, calls)
    assert task is None, (label, action)


# ---- HA state: malformed or missing data is refused before any ha-manager change ----

BAD_HA = {
    "manager unreadable": (1, ""),
    "manager not an object": (0, {"manager_status": []}),
    "service_status missing": (0, {"manager_status": {"node_status": {}}}),
    "service_status a list": (0, {"manager_status": {"service_status": []}}),
    "sid without a colon": _ha({"100": {"node": "pve1", "state": "started"}}),
    "sid with a non-digit vmid": _ha({"vm:abc": {"node": "pve1", "state": "started"}}),
    "sid with a negative vmid": _ha({"vm:-1": {"node": "pve1", "state": "started"}}),
    "service row not an object": _ha({"vm:100": "started"}),
    "service node missing": _ha({"vm:100": {"state": "started"}}),
    "service node not a string": _ha({"vm:100": {"node": 5, "state": "started"}}),
    "service state missing": _ha({"vm:100": {"node": "pve1"}}),
    "service state unknown": _ha({"vm:100": {"node": "pve1", "state": "paused"}}),
    "service state unhashable": _ha({"vm:100": {"node": "pve1", "state": {}}}),
    "unknown kind bogus:100": _ha({"bogus:100": {"node": "pve1", "state": "started"}}),
    "zero vmid vm:0": _ha({"vm:0": {"node": "pve1", "state": "started"}}),
    "zero vmid ct:0": _ha({"ct:0": {"node": "pve1", "state": "started"}}),
    "padded vmid vm:0100": _ha({"vm:0100": {"node": "pve1", "state": "started"}}),
    "kind in capitals VM:100": _ha({"VM:100": {"node": "pve1", "state": "started"}}),
    "node empty": _ha({"vm:100": {"node": "", "state": "started"}}),
    "node with shell metacharacters": _ha({"vm:100": {"node": "pve1;id", "state": "started"}}),
    "node with a space": _ha({"vm:100": {"node": "pve 1", "state": "started"}}),
    "node not a string": _ha({"vm:100": {"node": None, "state": "started"}}),
    "one bad row among valid ones": _ha({"vm:100": {"node": "pve1", "state": "started"},
                                         "bogus:101": {"node": "pve1", "state": "started"}}),
    "node_status missing": (0, {"manager_status": {"service_status": {}}}),
    "node_status not an object": (0, {"manager_status": {"node_status": [], "service_status": {}}}),
    "node_status without this node": (0, {"manager_status": {"node_status": {"pve2": "online"},
                                                             "service_status": {}}}),
    "node_status local state empty": (0, {"manager_status": {"node_status": {"pve1": ""},
                                                             "service_status": {}}}),
    "node_status local state whitespace only": (0, {"manager_status": {"node_status": {"pve1": "  "},
                                                                       "service_status": {}}}),
    "node_status local state not a string": (0, {"manager_status": {"node_status": {"pve1": None},
                                                                    "service_status": {}}}),
    "node_status key with a space": (0, {"manager_status": {"node_status": {"pve1": "online",
                                                                           "pve 2": "online"},
                                                            "service_status": {}}}),
    "node_status peer state whitespace only": (0, {"manager_status": {"node_status": {"pve1": "online",
                                                                                     "pve2": " \t"},
                                                                      "service_status": {}}}),
    "node_status peer state not a string": (0, {"manager_status": {"node_status": {"pve1": "online",
                                                                                  "pve2": 5},
                                                                   "service_status": {}}}),
    "node_status peer state empty": (0, {"manager_status": {"node_status": {"pve1": "online",
                                                                           "pve2": ""},
                                                            "service_status": {}}}),
}


@pytest.mark.parametrize("action", ["enable", "disable", "status"])
@pytest.mark.parametrize("label", sorted(BAD_HA))
def test_malformed_ha_state_changes_nothing(monkeypatch, label, action):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": BAD_HA[label],
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, task = _maintenance(monkeypatch, action, outputs)
    assert r["status"] == "ERROR", (label, action, r)
    assert not [c for c in calls if c[0] == "ha-manager"], (label, action, calls)
    assert _side_effects(calls) == [], (label, action, calls)
    assert task is None, (label, action)


def test_valid_empty_service_status_is_allowed(monkeypatch):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               "/cluster/ha/status/manager_status": _ha({}),
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "status", outputs)
    assert r["status"] == "SUCCESS" and r["ha_guests"] == [], r
    assert _side_effects(calls) == []


def test_ha_state_re_read_after_enable_failure_starts_no_drain(monkeypatch):
    # The preflight read is valid, the crm enable goes through, then the re-read is malformed:
    # the enable reports ERROR and no drain starts.
    ran = []

    async def _drain(*_a):
        ran.append(1)
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               "/cluster/ha/status/manager_status": _Seq([VALID_HA, BAD_HA["sid with a non-digit vmid"]]),
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, task = _maintenance(monkeypatch, "enable", outputs, drain=_drain)
    assert r["status"] == "ERROR" and "vm:abc" in r["message"], r
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert ran == [] and task is None


# ---- guest lists: unreadable or malformed lists never look empty ----

BAD_GUESTS = {
    "unreadable": (1, ""),
    "not a list": (0, {"data": []}),
    "row not an object": (0, ["junk"]),
    "vmid missing": (0, [{"status": "running"}]),
    "vmid not numeric": (0, [{"vmid": "abc", "status": "running"}]),
    "status missing": (0, [{"vmid": 100}]),
    "status unknown": (0, [{"vmid": 100, "status": "paused"}]),
    "template flag malformed": (0, [{"vmid": 100, "status": "running", "template": "false"}]),
}


@pytest.mark.parametrize("label", sorted(BAD_GUESTS))
def test_unreadable_guest_list_is_an_error_for_status(monkeypatch, label):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": BAD_GUESTS[label], "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "status", outputs)
    assert r["status"] == "ERROR", (label, r)
    assert _side_effects(calls) == []


@pytest.mark.parametrize("label", sorted(BAD_GUESTS))
def test_unreadable_guest_list_refuses_enable_before_any_change(monkeypatch, label):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": BAD_GUESTS[label], "/nodes/pve1/lxc": (0, [])}
    r, calls, task = _maintenance(monkeypatch, "enable", outputs)
    assert r["status"] == "ERROR", (label, r)
    assert calls and not [c for c in calls if c[0] == "ha-manager"], (label, calls)
    assert _side_effects(calls) == [] and task is None, (label, calls)


def test_unreadable_guest_list_refuses_standalone_enable_and_never_shuts_down(monkeypatch):
    outputs = {"/cluster/status": (0, STANDALONE_ROWS),
               "/nodes/pve1/qemu": (0, [{"vmid": 200, "status": "running"}]),
               "/nodes/pve1/lxc": (1, "")}
    r, calls, task = _maintenance(monkeypatch, "enable", outputs)
    assert r["status"] == "ERROR" and "could not list the guests" in r["message"], r
    assert _side_effects(calls) == [] and task is None


def test_running_guests_skips_ha_managed_ids_and_keeps_the_tuple_format(monkeypatch):
    outputs = {"/nodes/pve1/qemu": (0, [{"vmid": 100, "status": "running"},
                                        {"vmid": 101, "status": "running"},
                                        {"vmid": 102, "status": "stopped"}]),
               "/nodes/pve1/lxc": (0, [{"vmid": 300, "status": "running"}])}
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder(outputs, calls))
    assert asyncio.run(pve_cmds._running_guests("pve1", {100})) == [(101, "qemu"), (300, "lxc")]


# ---- successful standalone and clustered paths are preserved ----

def test_standalone_status_reports_local_guests(monkeypatch):
    outputs = {"/cluster/status": (0, STANDALONE_ROWS),
               "/nodes/pve1/qemu": (0, [{"vmid": 200, "status": "running"}]),
               "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "status", outputs)
    assert r["status"] == "SUCCESS" and r["local_guests"] == ["qemu:200"], r
    assert _side_effects(calls) == []


def test_clustered_status_reports_ha_and_non_ha_guests(monkeypatch):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, [{"vmid": 100, "status": "running"},
                                        {"vmid": 200, "status": "running"}]),
               "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "status", outputs)
    assert r["status"] == "SUCCESS", r
    assert r["ha_guests"] == ["vm:100"] and r["local_guests"] == ["qemu:200"], r
    assert _side_effects(calls) == []


def test_clustered_enable_calls_ha_manager_and_then_starts_the_drain(monkeypatch):
    started = []

    async def _drain(*_a):
        started.append(1)
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               # The re-read after the enable shows pve1 in maintenance: the result reports it.
               "/cluster/ha/status/manager_status": _Seq([VALID_HA, _ha(
                   {"vm:100": {"node": "pve1", "state": "started"}},
                   nodes={"pve1": "maintenance", "pve2": "online"})]),
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "enable", outputs, drain=_drain)
    assert r["status"] == "SUCCESS" and r["maintenance"] is True, r
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert started == [1]


# ---- the local node name must agree with local_node_name(), or nothing is sent to ha-manager ----

def test_topology_refuses_when_the_local_name_disagrees(monkeypatch):
    # The first read names pve1; the name check reads pve2 as local. No ha-manager call is made.
    other = [{"type": "cluster", "name": "lab"},
             {"type": "node", "name": "pve1", "local": 0, "online": 1},
             {"type": "node", "name": "pve2", "local": 1, "online": 1}]
    outputs = {"/cluster/status": _Seq([(0, CLUSTER_ROWS), (0, other)]),
               "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, task = _maintenance(monkeypatch, "enable", outputs)
    assert r["status"] == "ERROR" and "reads as pve2" in r["message"], r
    assert _side_effects(calls) == [] and task is None


# ---- the drain's own peer read: unreadable or malformed never reads as "no peers" ----

GUESTS_200 = [{"vmid": 200, "status": "running"}]
PEERS_OK = [{"type": "cluster", "name": "lab"},
            {"type": "node", "name": "pve1", "local": 1, "online": 1},
            {"type": "node", "name": "pve2", "local": 0, "online": 1}]
PEERS_OFFLINE = [{"type": "cluster", "name": "lab"},
                 {"type": "node", "name": "pve1", "local": 1, "online": 1},
                 {"type": "node", "name": "pve2", "local": 0, "online": 0}]


def _patch_live_vm(monkeypatch):
    """A qemu VM whose live config is readable and has no host-bound PCI, so it can migrate."""
    async def _vm_text(vid, kind):
        return "memory: 2048\nnet0: virtio=AA:BB:CC:DD:EE:FF\n"
    monkeypatch.setattr(pve_cmds, "_vm_config_text", _vm_text)


def _drain_calls(monkeypatch, cluster, guests=GUESTS_200):
    """Run _drain_node on a clustered pve1 against ``cluster``; return (calls, exception or None)."""
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": cluster,
                                                     "/nodes/pve1/qemu": (0, guests),
                                                     "/nodes/pve1/lxc": (0, [])}, calls))
    _patch_live_vm(monkeypatch)
    try:
        asyncio.run(pve_cmds._drain_node("pve1", True, set()))
        return calls, None
    except Exception as e:  # noqa: BLE001
        return calls, e


DRAIN_BAD_READS = {
    "unreadable": (1, ""),
    "not a list": (0, {"data": "x"}),
    "duplicate peer": (0, PEERS_OK + [PEERS_OK[-1]]),
    "invalid peer": (0, PEERS_OK[:-1] + [{**PEERS_OK[-1], "name": "--bad"}]),
    "floating online": (0, PEERS_OK[:-1] + [{**PEERS_OK[-1], "online": 0.0}]),
    "peer without an online flag": (0, [{"type": "cluster", "name": "lab"},
                                         {"type": "node", "name": "pve1", "local": 1, "online": 1},
                                         {"type": "node", "name": "pve2", "local": 0}]),
    "peer with no name": (0, [{"type": "cluster", "name": "lab"},
                              {"type": "node", "name": "pve1", "local": 1, "online": 1},
                              {"type": "node", "name": None, "local": 0, "online": 1}]),
    "no local node": (0, [{"type": "cluster", "name": "lab"},
                          {"type": "node", "name": "pve2", "local": 0, "online": 1}]),
    "cluster row missing": (0, [{"type": "node", "name": "pve1", "local": 1, "online": 1},
                                {"type": "node", "name": "pve2", "local": 0, "online": 1}]),
}


@pytest.mark.parametrize("label", sorted(DRAIN_BAD_READS))
def test_drain_refuses_bad_peer_read_and_touches_no_guest(monkeypatch, label):
    calls, err = _drain_calls(monkeypatch, DRAIN_BAD_READS[label])
    assert isinstance(err, pve_cmds.PveError), (label, err)
    assert _side_effects(calls) == [], (label, calls)


def test_drain_with_all_peers_offline_shuts_down_what_cannot_move(monkeypatch, tmp_path):
    # A valid reply with every peer offline is a real answer: no migration target, so the guest is
    # shut down, as before.
    calls, err = _drain_calls(monkeypatch, (0, PEERS_OFFLINE))
    assert err is None, err
    assert ["qm", "shutdown", "200", "--timeout", "120"] in calls
    assert not [c for c in calls if c[:2] == ["qm", "migrate"]]


def test_drain_with_an_online_peer_migrates(monkeypatch):
    calls, err = _drain_calls(monkeypatch, (0, PEERS_OK))
    assert err is None, err
    assert ["qm", "migrate", "200", "pve2", "--online"] in calls
    assert not [c for c in calls if c[:2] == ["qm", "shutdown"]]


def test_unreadable_second_topology_moves_and_shuts_nothing(monkeypatch):
    # enable reads the topology fine (topology + name check, plus the non-target peer check before the
    # ha-manager change), then the drain's own read fails.
    # The drain stops before any guest is migrated or shut down, and the failure is recorded.
    outputs = {"/cluster/status": _Seq([(0, PEERS_OK), (0, PEERS_OK), (0, PEERS_OK), (1, "")]),
               "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, GUESTS_200), "/nodes/pve1/lxc": (0, [])}
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder(outputs, calls))
    _patch_live_vm(monkeypatch)

    async def _go():
        r = await pve_cmds.node_maintenance("enable")
        await asyncio.wait([pve_cmds._drain_task])
        return r
    asyncio.run(_go())
    assert not [c for c in calls if c[:2] in (["qm", "migrate"], ["qm", "shutdown"])], calls
    assert pve_cmds._drain_failure() is not None


# ---- an ha-manager enable that was sent: any uncertain outcome carries maintenance_maybe_enabled ----

def _ha_manager_run(monkeypatch, outputs, behave):
    """Fake _run whose ha-manager calls go to ``behave(argv)``; the rest is the recorder."""
    calls = []
    base = _recorder(outputs, calls)

    async def _run(argv, **kw):
        if argv[0] == "ha-manager":
            calls.append(argv)
            return await behave(argv)
        return await base(argv, **kw)
    monkeypatch.setattr(pve_cmds, "_run", _run)
    return calls


def _call(action):
    """node_maintenance as the OS_MAINTENANCE dispatcher sees it: an exception is an ERROR."""
    async def _go():
        try:
            return await pve_cmds.node_maintenance(action)
        except Exception as e:  # noqa: BLE001
            return {"status": "ERROR", "message": str(e)}
    return asyncio.run(_go())


def test_post_enable_read_failure_is_marked_and_starts_no_drain(monkeypatch):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               "/cluster/ha/status/manager_status": _Seq([VALID_HA, (1, "")]),
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    calls = _ha_manager_run(monkeypatch, outputs, lambda argv: _ok(0))
    r = _call("enable")
    assert r["status"] == "ERROR" and r["maintenance_maybe_enabled"] is True, r
    assert "HA manager status is unreadable" in r["message"], r
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert pve_cmds._drain_task is None


def _ok(rc, err=b""):
    async def _f():
        return rc, b"", err
    return _f()


def test_enable_timeout_after_dispatch_is_marked_with_detail(monkeypatch):
    async def _timeout(argv):
        raise pve_cmds.PveError("timeout (30s): ha-manager crm-command node-maintenance enable pve1")
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    _ha_manager_run(monkeypatch, outputs, _timeout)
    r = _call("enable")
    assert r["status"] == "ERROR" and r["maintenance_maybe_enabled"] is True, r
    assert "timeout (30s)" in r["message"], r
    assert pve_cmds._drain_task is None


def test_enable_nonzero_exit_after_dispatch_is_still_marked(monkeypatch):
    # A nonzero exit is not proof that nothing changed, so it carries the marker too.
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    _ha_manager_run(monkeypatch, outputs, lambda argv: _ok(2, b"no quorum"))
    r = _call("enable")
    assert r["status"] == "ERROR" and r["maintenance_maybe_enabled"] is True, r
    assert "no quorum" in r["message"] and "rc 2" in r["message"], r
    assert pve_cmds._drain_task is None


def test_failures_before_dispatch_are_not_marked(monkeypatch):
    # A malformed HA state is refused before ha-manager is called: nothing may be entered.
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               "/cluster/ha/status/manager_status": BAD_HA["service state unknown"],
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    calls = _ha_manager_run(monkeypatch, outputs, lambda argv: _ok(0))
    r = _call("enable")
    assert r["status"] == "ERROR" and r["maintenance_maybe_enabled"] is False, r
    assert not [c for c in calls if c[0] == "ha-manager"], calls


def test_disable_failure_is_not_marked_as_maybe_enabled(monkeypatch):
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    _ha_manager_run(monkeypatch, outputs, lambda argv: _ok(2, b"no quorum"))
    r = _call("disable")
    assert r["status"] == "ERROR" and "maintenance_maybe_enabled" not in r, r


def test_clustered_status_has_no_marker_and_reports_ct_guests(monkeypatch):
    ha = _ha({"vm:100": {"node": "pve1", "state": "started"},
              "ct:200": {"node": "pve1", "state": "started"}})
    outputs = {"/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": ha,
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "status", outputs)
    assert r["status"] == "SUCCESS" and "maintenance_maybe_enabled" not in r, r
    assert r["ha_guests"] == ["ct:200", "vm:100"], r
    assert _side_effects(calls) == []


# ---- preflight, busy and disable: the HA state must prove each change ----

MAINT = {"pve1": "maintenance", "pve2": "online"}
ONLINE = {"pve1": "online", "pve2": "online"}
UNKNOWN = {"pve1": "unknown", "pve2": "online"}


async def _pair_topology():
    """A two-node cluster with this node (pve1) as the local node."""
    return "pve1", True, ["pve1", "pve2"]


async def _pair_view(_node):
    """The cluster view for pve1 with one peer, pve2."""
    return "pve1", True, ["pve2"]


async def _pair_info():
    """cluster_info for the two-node cluster 'lab'."""
    return {"name": "lab", "node": "pve1", "nodes": 2}


async def _no_guests(_node):
    """Fake running_guests_strict: no guests on this node."""
    return []


def _ha_sequence(states, calls=None, reads=None):
    """Fake ``_ha_state``. Each entry is a full ``{node: state}`` map or an exception raised
    instead; the last entry repeats. When ``reads`` is a list, each read appends
    ``(pve1 state or exception name, qm starts run so far)``."""
    seq = list(states)
    count = [0]

    async def _read(_node):
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        count[0] += 1
        if reads is not None:
            started = sum(1 for c in (calls or []) if c[:2] == ["qm", "start"])
            reads.append((type(item).__name__ if isinstance(item, Exception) else item.get("pve1"), started))
        if isinstance(item, Exception):
            raise item
        return hf.fake_ms(item, {}, count[0] - 1), [], set()
    return _read


def _stopped_run(calls, start_rc=0):
    """Fake ``_run``: every guest reports ``stopped``, ``start`` returns ``start_rc``, and every other
    command succeeds."""
    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] == "pvesh":
            return 1, b"", b"boom"
        if argv[1:2] == ["status"]:
            return 0, b"status: stopped\n", b""
        if argv[1:2] == ["start"]:
            return start_rc, b"", b"start refused"
        return 0, b"", b""
    return _run


@pytest.mark.parametrize("state", [
    MAINT,
    {"pve1": "online", "pve2": "maintenance"},
    {"pve1": "online"},
    pve_cmds.PveError("HA manager status is unreadable; nothing changed"),
], ids=["local-in-maintenance", "peer-in-maintenance", "peer-missing", "unreadable"])
def test_preflight_start_refuses_any_member_not_online(monkeypatch, state):
    """Any member in HA maintenance, a missing member, or unreadable HA state means no preflight starts."""
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_cluster_view", _pair_view)
    monkeypatch.setattr(pve_cmds, "cluster_info", _pair_info)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([state]))
    r = asyncio.run(pve_cmds.node_maintenance(f"preflight-start:{'1' * 32}"))
    assert r["status"] == "ERROR" and pve_cmds._preflight_task is None, r


def test_preflight_ready_is_rechecked_before_it_is_reported(monkeypatch):
    """A peer that enters maintenance while the preflight waits turns it into an error."""
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_cluster_view", _pair_view)
    monkeypatch.setattr(pve_cmds, "cluster_info", _pair_info)
    # Read 1 is the start check; read 2 is the recheck before the preflight is reported ready.
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([ONLINE, {"pve1": "online", "pve2": "maintenance"}]))

    async def _no_blockers(*_a, **_k):
        return None
    monkeypatch.setattr(pve_cmds, "_wait_maintenance_blockers", _no_blockers)
    rid = "1" * 32

    async def scenario():
        started = await pve_cmds.node_maintenance(f"preflight-start:{rid}")
        assert started["status"] == "SUCCESS", started
        await asyncio.wait([pve_cmds._preflight_task])
        return await pve_cmds.node_maintenance(f"preflight-status:{rid}")
    r = asyncio.run(scenario())
    assert r["status"] == "ERROR" and "pve2" in r["message"], r


def test_preflight_enable_refuses_when_a_member_left_online_before_ha_changes(monkeypatch):
    """Right before the ha-manager enable, every member must still read online: nothing is changed otherwise."""
    rid = "1" * 32
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder({}, calls))
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([{"pve1": "online", "pve2": "maintenance"}]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    monkeypatch.setattr(pve_cmds, "_preflight_id", rid)
    monkeypatch.setattr(pve_cmds, "_preflight_node", "pve1")
    monkeypatch.setattr(pve_cmds, "_preflight_nodes", ["pve1", "pve2"])
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    monkeypatch.setattr(pve_cmds, "_preflight_heartbeat", pve_cmds.time.monotonic())

    async def _no_blockers(*_a, **_k):
        return []
    monkeypatch.setattr(pve_cmds, "_maintenance_blockers", _no_blockers)

    async def scenario():
        done = asyncio.get_running_loop().create_future()
        done.set_result(None)
        monkeypatch.setattr(pve_cmds, "_preflight_task", done)
        return await pve_cmds.node_maintenance(f"enable-preflight:{rid}")
    r = asyncio.run(scenario())
    # The wrapper turns a pre-dispatch refusal into a typed ERROR: HA was never asked.
    assert r["status"] == "ERROR" and "not online" in r["message"], r
    assert r["maintenance_maybe_enabled"] is False, r
    assert not [c for c in calls if c[:2] == ["ha-manager", "crm-command"]], calls


def _disable_setup(monkeypatch, tmp_path, states, calls, reads=None):
    """A clustered host with one shut-down guest (vmid 200) waiting to be restarted."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_run", _stopped_run(calls))
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence(states, calls=calls, reads=reads))


def test_disable_restarts_guests_only_after_local_ha_reads_online(monkeypatch, tmp_path):
    """Guests come back only once HA reads this node exactly ``online``, not merely "not maintenance"."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0)
    calls, reads = [], []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, MAINT, ONLINE], calls, reads)
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "SUCCESS" and r["restarted"] == [200], r
    assert reads[-1][0] == "online" and all(started == 0 for _, started in reads), reads
    assert [c for c in calls if c[:2] == ["qm", "start"]] == [["qm", "start", "200"]]


@pytest.mark.parametrize("tail", [[MAINT], [UNKNOWN], [pve_cmds.PveError("HA manager status is unreadable")]],
                         ids=["still-maintenance", "not-online", "unreadable"])
def test_disable_unverified_ha_keeps_guests_down(monkeypatch, tmp_path, tail):
    """Unless HA confirms online within the bound, the result is an error and no guest is restarted."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_TIMEOUT_S", 0)
    calls = []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, *tail], calls)
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "ERROR" and "unverified" in r["message"] and "no guest was restarted" in r["message"], r
    assert not [c for c in calls if c[:2] == ["qm", "start"]], calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_every_status_reports_busy_and_finished_mutations_do_not(monkeypatch):
    """A status poll during a mutation reports busy; a mutation's own result, built after its lock is released, does not."""
    monkeypatch.setattr(pve_cmds, "_maintenance_mutating", False)
    seen = {}

    async def fake(action):
        if action == "status":
            return {"status": "SUCCESS"}
        seen["status"] = await pve_cmds.node_maintenance("status")
        seen["rejected"] = await pve_cmds.node_maintenance("enable")
        return {"status": "SUCCESS"}
    monkeypatch.setattr(pve_cmds, "_node_maintenance", fake)
    mutation = asyncio.run(pve_cmds.node_maintenance("enable"))
    idle = asyncio.run(pve_cmds.node_maintenance("status"))
    assert seen["status"]["busy"] is True and seen["rejected"]["busy"] is True, seen
    assert mutation["busy"] is False and idle["busy"] is False, (mutation, idle)


def test_disable_reports_the_verified_online_read_not_the_stale_maintenance_one(monkeypatch, tmp_path):
    """The first post-disable read still says maintenance; a later poll reads online. The result must
    report the verified read (maintenance False), and the guest is restored only after that read."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0)
    calls, reads = [], []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, ONLINE], calls, reads)
    r = asyncio.run(pve_cmds.node_maintenance("disable"))
    assert r["status"] == "SUCCESS" and r["maintenance"] is False and r["restarted"] == [200], r
    assert reads[-1][0] == "online" and all(started == 0 for _, started in reads), reads
    assert [c for c in calls if c[:2] == ["qm", "start"]] == [["qm", "start", "200"]]


@pytest.mark.parametrize("peer_state", [
    {"pve1": "online", "pve2": "maintenance"},
    {"pve1": "online", "pve2": "unknown"},
    {"pve1": "online"},
], ids=["peer-in-maintenance", "peer-unknown", "peer-missing"])
def test_direct_enable_refuses_when_a_non_target_peer_is_not_online(monkeypatch, peer_state):
    """A legacy/direct OS_MAINTENANCE enable checks the current topology's peers right before the
    ha-manager change; a peer not online refuses before any mutation."""
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": (0, CLUSTER_ROWS)}, calls))
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([peer_state]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    r = asyncio.run(pve_cmds.node_maintenance("enable"))
    # The wrapper turns a pre-dispatch refusal into a typed ERROR: HA was never asked.
    assert r["status"] == "ERROR" and "not online" in r["message"], r
    assert r["maintenance_maybe_enabled"] is False, r
    assert _side_effects(calls) == [], calls


@pytest.mark.parametrize("ha_peer", ["online", "maintenance", "unknown", None],
                         ids=["ha-online", "ha-maintenance", "ha-unknown", "ha-missing"])
def test_direct_enable_refuses_a_topology_offline_peer_whatever_ha_says(monkeypatch, ha_peer):
    """A peer the topology reads online=0 is refused, never silently filtered out, so the
    all-non-target-peers-online promise holds before ha-manager or any guest action."""
    rows = [CLUSTER_ROWS[0], CLUSTER_ROWS[1], {**CLUSTER_ROWS[2], "online": 0}]
    states = {"pve1": "online"}
    if ha_peer is not None:
        states["pve2"] = ha_peer
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": (0, rows)}, calls))
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([states]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    r = asyncio.run(pve_cmds.node_maintenance("enable"))
    assert r["status"] == "ERROR" and "offline" in r["message"], r
    assert r["maintenance_maybe_enabled"] is False, r
    assert _side_effects(calls) == [], calls


@pytest.mark.parametrize("peer_online", [0, 1])
def test_cluster_view_filters_offline_peers_by_default_and_refuses_them_on_request(monkeypatch, peer_online):
    """The default view keeps returning online-only migration peers; require_online_peers refuses."""
    rows = [CLUSTER_ROWS[0], CLUSTER_ROWS[1], {**CLUSTER_ROWS[2], "online": peer_online}]
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": (0, rows)}, []))
    assert asyncio.run(pve_cmds._cluster_view("pve1"))[2] == (["pve2"] if peer_online else [])
    if peer_online:
        assert asyncio.run(pve_cmds._cluster_view("pve1", require_online_peers=True))[2] == ["pve2"]
    else:
        with pytest.raises(pve_cmds.PveError, match="offline"):
            asyncio.run(pve_cmds._cluster_view("pve1", require_online_peers=True))


# ---- a disable that is not verified or not complete keeps its failure and records ----

async def _failed_drain():
    """A background drain task that has already failed, as a drain leaves it."""
    async def boom():
        """Leave a completed task with a drain failure."""
        raise RuntimeError("boom drain")
    task = asyncio.ensure_future(boom())
    await asyncio.wait([task])
    return task


def test_failed_online_wait_keeps_the_drain_failure_visible(monkeypatch, tmp_path):
    """HA never reads online: the disable fails, the earlier drain failure stays visible, and even a
    later online read does not clear it. Nothing is restored and the records stay."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_TIMEOUT_S", 0)
    calls = []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, MAINT, ONLINE], calls)
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)

    async def scenario():
        monkeypatch.setattr(pve_cmds, "_drain_task", await _failed_drain())
        disabled = await pve_cmds.node_maintenance("disable")
        status = await pve_cmds.node_maintenance("status")  # HA now reads online
        return disabled, status
    disabled, status = asyncio.run(scenario())
    assert disabled["status"] == "ERROR" and "unverified" in disabled["message"], disabled
    assert status["status"] == "ERROR" and "boom drain" in status["message"], status
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]
    assert not [c for c in calls if c[:2] == ["qm", "start"]], calls


def test_failed_restart_keeps_the_record_and_the_error(monkeypatch, tmp_path):
    """HA reads online but a guest fails to start: disable is an ERROR, the record stays, the drain
    failure stays, and status keeps reporting the error."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0)
    calls = []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, ONLINE], calls)
    monkeypatch.setattr(pve_cmds, "_run", _stopped_run(calls, start_rc=1))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)

    async def scenario():
        monkeypatch.setattr(pve_cmds, "_drain_task", await _failed_drain())
        disabled = await pve_cmds.node_maintenance("disable")
        status = await pve_cmds.node_maintenance("status")
        return disabled, status
    disabled, status = asyncio.run(scenario())
    assert disabled["status"] == "ERROR" and "start failed" in disabled["message"], disabled
    assert status["status"] == "ERROR" and "boom drain" in status["message"], status
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_restarted_agent_with_records_and_online_ha_refuses_status_and_preflight(monkeypatch, tmp_path):
    """A restarted agent has no drain task, only the durable records. HA reads every member online,
    but the guests were never restored: status and preflight both refuse."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_cluster_view", _pair_view)
    monkeypatch.setattr(pve_cmds, "cluster_info", _pair_info)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([ONLINE]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    status = asyncio.run(pve_cmds.node_maintenance("status"))
    assert status["status"] == "ERROR" and "not restored" in status["message"], status
    started = asyncio.run(pve_cmds.node_maintenance(f"preflight-start:{'1' * 32}"))
    assert started["status"] == "ERROR" and "not restored" in started["message"], started
    assert pve_cmds._preflight_task is None


def test_successful_disable_clears_the_failure_and_permits_status_and_preflight(monkeypatch, tmp_path):
    """Once HA reads online and every guest is restored, the records and the earlier drain failure are
    gone, and later status and preflight succeed."""
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0)
    monkeypatch.setattr(pve_cmds, "_preflight_task", None)
    monkeypatch.setattr(pve_cmds, "_preflight_id", "")
    monkeypatch.setattr(pve_cmds, "_preflight_cancelled", False)
    calls = []
    _disable_setup(monkeypatch, tmp_path, [MAINT, MAINT, ONLINE], calls)
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    monkeypatch.setattr(pve_cmds, "_cluster_view", _pair_view)
    monkeypatch.setattr(pve_cmds, "cluster_info", _pair_info)

    async def _no_blockers(*_a, **_k):
        return None
    monkeypatch.setattr(pve_cmds, "_wait_maintenance_blockers", _no_blockers)
    rid = "1" * 32

    async def scenario():
        monkeypatch.setattr(pve_cmds, "_drain_task", await _failed_drain())
        disabled = await pve_cmds.node_maintenance("disable")
        status = await pve_cmds.node_maintenance("status")
        started = await pve_cmds.node_maintenance(f"preflight-start:{rid}")
        await asyncio.wait([pve_cmds._preflight_task])
        ready = await pve_cmds.node_maintenance(f"preflight-status:{rid}")
        return disabled, status, started, ready
    disabled, status, started, ready = asyncio.run(scenario())
    assert disabled["status"] == "SUCCESS" and disabled["restarted"] == [200], disabled
    assert disabled["maintenance"] is False, disabled
    assert pve_cmds._load_shutdown() == []
    assert status["status"] == "SUCCESS" and status["maintenance"] is False, status
    assert started["status"] == "SUCCESS", started
    assert ready["status"] == "SUCCESS" and ready["preflight"] == "ready", ready


# ---- HA guests: restored only by HA, verified live; never started by hand ----

def _ha_reads(states, services):
    """Fake ``_ha_state``: each read takes the next ``node_status`` map from ``states`` (an exception
    entry is raised instead; the last entry repeats), with the same HA ``service_status`` every time."""
    seq = list(states)
    count = [0]

    async def _read(_node):
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        count[0] += 1
        if isinstance(item, Exception):
            raise item
        return hf.fake_ms(item, services, count[0] - 1), [], set()
    return _read


def _ha_stopped_record(tmp_path):
    """Write one HA-managed shutdown record (vm 200) that is waiting for HA to restart it."""
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}])


@pytest.mark.parametrize("state", ["stopped", "error", "disabled", "ignored", "request_start",
                                   "freeze", "recovery", "missing"])
def test_ha_record_is_kept_unless_live_ha_reads_the_service_started(monkeypatch, tmp_path, state):
    """Every HA state other than started (or a missing service) keeps the record, reports it, and never
    starts the guest by hand."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    _ha_stopped_record(tmp_path)
    calls = []
    services = {} if state == "missing" else {"vm:200": {"node": "pve1", "state": state}}
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_reads([ONLINE], services))
    monkeypatch.setattr(pve_cmds, "_run", _stopped_run(calls))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and len(failures) == 1 and "not started" in failures[0], failures
    assert not [c for c in calls if c[1:2] == ["start"]], calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}]


@pytest.mark.parametrize("outputs", [
    {"/cluster/ha/status/manager_status": (0, {"manager_status": {
        "node_status": {"pve1": "online", "pve2": "online"},
        "service_status": {"vm:200": {"node": "pve1", "state": "bogus"}}}})},
    {},  # unreadable HA status
], ids=["malformed-state", "unreadable"])
def test_malformed_or_unreadable_ha_keeps_the_record(monkeypatch, tmp_path, outputs):
    """The live read goes through the real _ha_state: malformed or unreadable HA data fails closed."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    _ha_stopped_record(tmp_path)
    calls = []
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_run", _recorder(outputs, calls))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and len(failures) == 1, failures
    assert not [c for c in calls if c[1:2] == ["start"]], calls
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}]


def test_ha_record_is_dropped_when_ha_restarted_the_service_on_another_node(monkeypatch, tmp_path):
    """HA may restart the guest on a peer: a live ``started`` state on any node is a valid recovery."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    _ha_stopped_record(tmp_path)
    calls = []
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_reads([ONLINE],
                                                         {"vm:200": {"node": "pve2", "state": "started"}}))
    monkeypatch.setattr(pve_cmds, "_run", _stopped_run(calls))
    started, failures = asyncio.run(pve_cmds._restart_shutdown_guests())
    assert started == [] and failures == []
    assert not [c for c in calls if c[1:2] == ["start"]], calls
    assert pve_cmds._load_shutdown() == []


@pytest.mark.parametrize("service, expect", [
    ({"node": "pve1", "state": "stopped"}, "ERROR"),
    ({"node": "pve1", "state": "started"}, "SUCCESS"),
], ids=["stopped-keeps-record", "started-clears-record"])
def test_disable_clears_an_ha_record_only_when_ha_reads_the_service_started(monkeypatch, tmp_path,
                                                                           service, expect):
    """Through disable: a stopped HA service keeps the record and the earlier drain failure; a started
    service clears both only after the online read has been verified."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_HA_ONLINE_POLL_S", 0)
    _ha_stopped_record(tmp_path)
    calls = []
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_run", _stopped_run(calls))
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_reads([MAINT, MAINT, ONLINE], {"vm:200": service}))

    async def scenario():
        monkeypatch.setattr(pve_cmds, "_drain_task", await _failed_drain())
        return await pve_cmds.node_maintenance("disable")
    r = asyncio.run(scenario())
    assert r["status"] == expect, r
    assert not [c for c in calls if c[1:2] == ["start"]], calls
    if expect == "ERROR":
        assert "not started" in r["message"] and "boom drain" in r["message"], r
        assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu", "ha_phase": "stopped"}]
    else:
        assert pve_cmds._load_shutdown() == [] and r["maintenance"] is False, r


@pytest.mark.parametrize("local", ["unknown", "offline"])
def test_direct_enable_refuses_an_unexpected_local_state_before_any_change(monkeypatch, local):
    """A direct enable accepts this node only as online or maintenance (the idempotent legacy case)."""
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": (0, CLUSTER_ROWS)}, calls))
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([{"pve1": local, "pve2": "online"}]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    r = asyncio.run(pve_cmds.node_maintenance("enable"))
    # The wrapper turns a pre-dispatch refusal into a typed ERROR: HA was never asked.
    assert r["status"] == "ERROR" and "local HA node state" in r["message"], r
    assert r["maintenance_maybe_enabled"] is False, r
    assert _side_effects(calls) == [], calls


def test_direct_enable_allows_local_maintenance_as_the_idempotent_legacy_case(monkeypatch):
    """A node already in maintenance with every peer online may still take a legacy enable."""
    calls = []

    async def _noop_drain(*_a, **_k):
        return None
    monkeypatch.setattr(pve_cmds, "_run", _recorder({"/cluster/status": (0, CLUSTER_ROWS)}, calls))
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([{"pve1": "maintenance", "pve2": "online"}]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    monkeypatch.setattr(pve_cmds, "_drain_node", _noop_drain)

    async def scenario():
        r = await pve_cmds.node_maintenance("enable")
        await asyncio.wait([pve_cmds._drain_task])
        return r
    r = asyncio.run(scenario())
    assert r["status"] == "SUCCESS", r
    assert [c for c in calls if c[:2] == ["ha-manager", "crm-command"]], calls


# ---- clustered status: only an exact HA state is a verdict on maintenance ----

@pytest.mark.parametrize("local, maintenance, status", [
    ("online", False, "SUCCESS"),
    ("maintenance", True, "SUCCESS"),
    ("unknown", None, "ERROR"),
    ("offline", None, "ERROR"),
], ids=["online-is-clear", "maintenance-is-set", "unknown-is-unverified", "offline-is-unverified"])
def test_clustered_status_reports_maintenance_only_from_an_exact_local_state(monkeypatch, tmp_path,
                                                                              local, maintenance, status):
    """A status read never coerces an unexpected HA state to 'not in maintenance'."""
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "m.json")
    monkeypatch.setattr(pve_cmds, "_maintenance_topology", _pair_topology)
    monkeypatch.setattr(pve_cmds, "_ha_state", _ha_sequence([{"pve1": local, "pve2": "online"}]))
    monkeypatch.setattr(pve_cmds, "running_guests_strict", _no_guests)
    r = asyncio.run(pve_cmds.node_maintenance("status"))
    assert r["status"] == status and r["maintenance"] is maintenance, r
    if maintenance is None:
        assert "unverified" in r["message"] and repr(local) in r["message"], r
    else:
        assert "message" not in r, r

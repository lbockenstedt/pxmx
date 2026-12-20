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


def _ha(services):
    """A manager_status response with the given service_status (a valid cluster reply)."""
    return (0, {"manager_status": {"node_status": {"pve1": "online", "pve2": "online"},
                                   "service_status": services}})


VALID_HA = _ha({"vm:100": {"node": "pve1", "state": "started"},
                "vm:101": {"node": "pve2", "state": "stopped"}})


class _Seq(list):
    """Responses handed out in order (each a ``(rc, body)``); the last one repeats."""


def _recorder(outputs, calls):
    """Fake ``_run``. A pvesh path answers from ``outputs`` as ``(rc, body)``; a path that
    isn't listed is unreadable (rc 1). Every other command succeeds. Records every argv."""
    async def _run(argv, **_kw):
        calls.append(argv)
        if argv[0] != "pvesh":
            return 0, b"", b""
        value = outputs.get(argv[2], (1, ""))
        if isinstance(value, _Seq):
            value = value.pop(0) if len(value) > 1 else value[0]
        rc, body = value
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
               "/cluster/ha/status/manager_status": _Seq([VALID_HA, (0, {"manager_status": {
                   "node_status": {"pve1": "maintenance", "pve2": "online"},
                   "service_status": {"vm:100": {"node": "pve1", "state": "started"}}}})]),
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
    # enable reads the topology fine (topology + name check), then the drain's own read fails.
    # The drain stops before any guest is migrated or shut down, and the failure is recorded.
    outputs = {"/cluster/status": _Seq([(0, PEERS_OK), (0, PEERS_OK), (1, "")]),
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
    assert r["status"] == "ERROR" and "maintenance_maybe_enabled" not in r, r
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


# ---- host-local maintenance-task journal: a saved or unreadable record refuses enable and
# disable before any change; status stays usable; disabling an active drain still aborts ----

JOURNAL_BLOCKS = {
    "record present": {"upid": "UPID:pve1:0001:0002:0003:qmigrate:101:root@pam:", "vmid": 101},
    "corrupt journal": pve_cmds.PveError("task intent is invalid: Expecting value"),
    "unreadable journal": OSError("EIO"),
}
GUESTS_STANDALONE = {"/cluster/status": (0, STANDALONE_ROWS),
                     "/nodes/pve1/qemu": (0, [{"vmid": 200, "status": "running"}]),
                     "/nodes/pve1/lxc": (0, [])}


def _journal(monkeypatch, value):
    """Stand in for the task-journal read: a record dict, None (absent), or an exception to raise."""
    def _load():
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr(pve_cmds, "_load_task_intent", _load)


@pytest.mark.parametrize("label", sorted(JOURNAL_BLOCKS))
@pytest.mark.parametrize("topo", ["standalone", "cluster"])
@pytest.mark.parametrize("action", ["enable", "disable"])
def test_task_journal_blocks_enable_and_disable_before_any_change(monkeypatch, label, topo, action):
    outputs = dict(GUESTS_STANDALONE) if topo == "standalone" else {
        "/cluster/status": (0, CLUSTER_ROWS), "/cluster/ha/status/manager_status": VALID_HA,
        "/nodes/pve1/qemu": (0, [{"vmid": 200, "status": "running"}]), "/nodes/pve1/lxc": (0, [])}
    drained = []

    async def _drain(*_a):
        drained.append(1)
    _journal(monkeypatch, JOURNAL_BLOCKS[label])
    r, calls, task = _maintenance(monkeypatch, action, outputs, drain=_drain)
    assert r["status"] == "ERROR" and "unresolved" in r["message"], (label, r)
    assert "operator reconciliation" in r["message"], (label, r)
    assert _side_effects(calls) == [], (label, calls)  # no ha-manager, guest or create call
    assert not [c for c in calls if c[0] == "ha-manager"], (label, calls)
    assert drained == [] and task is None, (label, action)


@pytest.mark.parametrize("label", sorted(JOURNAL_BLOCKS))
def test_task_journal_does_not_block_status(monkeypatch, label):
    _journal(monkeypatch, JOURNAL_BLOCKS[label])
    r, calls, _ = _maintenance(monkeypatch, "status", dict(GUESTS_STANDALONE))
    assert r["status"] == "SUCCESS" and r["local_guests"] == ["qemu:200"], (label, r)
    assert _side_effects(calls) == []


def test_unexpected_journal_error_propagates_and_changes_nothing(monkeypatch):
    # A bug is not hidden as "unresolved": only PveError and OSError become an ERROR reply.
    _journal(monkeypatch, RuntimeError("bug"))
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder(dict(GUESTS_STANDALONE), calls))
    with pytest.raises(RuntimeError):
        asyncio.run(pve_cmds.node_maintenance("enable"))
    assert _side_effects(calls) == []


def test_absent_task_journal_keeps_the_clustered_enable_path(monkeypatch):
    _journal(monkeypatch, None)
    started = []

    async def _drain(*_a):
        started.append(1)
    outputs = {"/cluster/status": (0, CLUSTER_ROWS),
               "/cluster/ha/status/manager_status": _Seq([VALID_HA, (0, {"manager_status": {
                   "node_status": {"pve1": "maintenance", "pve2": "online"},
                   "service_status": {"vm:100": {"node": "pve1", "state": "started"}}}})]),
               "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    r, calls, _ = _maintenance(monkeypatch, "enable", outputs, drain=_drain)
    assert r["status"] == "SUCCESS" and r["maintenance"] is True, r
    assert ["ha-manager", "crm-command", "node-maintenance", "enable", "pve1"] in calls
    assert started == [1]


@pytest.mark.parametrize("label", sorted(JOURNAL_BLOCKS))
def test_disabling_an_active_drain_still_requests_abort_with_a_record(monkeypatch, label):
    # The abort request comes before the journal check, so it still reaches the drain.
    _journal(monkeypatch, JOURNAL_BLOCKS[label])
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _recorder(dict(GUESTS_STANDALONE), calls))

    async def _go():
        gate = asyncio.Event()
        pve_cmds._drain_task = asyncio.ensure_future(gate.wait())
        r = await pve_cmds.node_maintenance("disable")
        flag = pve_cmds._drain_abort
        gate.set()
        await asyncio.wait([pve_cmds._drain_task])
        return r, flag
    r, flag = asyncio.run(_go())
    assert flag is True and r["draining"] is True and "still running" in r["message"], (label, r)
    assert _side_effects(calls) == [], (label, calls)

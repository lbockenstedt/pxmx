"""Hypervisors → Nodes "Maintenance" button: PXMX_NODE_MAINTENANCE runs
``ha-manager crm-command node-maintenance enable|disable <node>`` as an argv
list for a validated cluster member, and get_node_stats flags each node with
``maintenance`` from the HA manager status. No real pvesh or ha-manager."""
import os

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")

import asyncio  # noqa: E402
import importlib.util  # noqa: E402
import json  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
from pathlib import Path  # noqa: E402

import pytest  # noqa: E402

SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_hm")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_hm"] = _pkg
_spec = importlib.util.spec_from_file_location(
    "pxmx_agent_src_hm.agent", SRC / "agent.py", submodule_search_locations=[str(SRC)])
agent = importlib.util.module_from_spec(_spec)
sys.modules["pxmx_agent_src_hm.agent"] = agent
_spec.loader.exec_module(agent)
pve_cmds = agent.pve_cmds

CLUSTER = [{"type": "cluster", "name": "lab"},
           {"type": "node", "name": "pve1", "local": 1},
           {"type": "node", "name": "pve2", "local": 0, "online": 1}]

# maintenance, pve3's LRM still entering it, pve2 normal.
MANAGER = {"manager_status": {"master_node": "pve2", "timestamp": int(time.time()),
                              "service_status": {"vm:100": {"node": "pve2", "state": "started"}},
                              "node_status": {"pve1": "maintenance", "pve2": "online",
                                              "pve3": "online"}},
           "lrm_status": {"pve1": {"mode": "maintenance", "state": "wait_for_agent_lock"},
                          "pve2": {"mode": "active", "state": "active"},
                          "pve3": {"mode": "maintenance", "state": "active"}}}


def _fake_run(outputs, calls):
    """A pve_cmds._run stand-in keyed by pvesh path (or argv[0])."""
    async def _run(argv, **_kw):
        calls.append(argv)
        key = argv[2] if argv[0] == "pvesh" else argv[0]
        rc, out = outputs.get(key, (0, ""))
        return rc, (out if isinstance(out, str) else json.dumps(out)).encode(), b"no quorum"
    return _run


def test_argv_is_a_list_with_the_node_as_one_argument():
    assert pve_cmds.ha_maintenance_argv("pve1", True) == [
        "ha-manager", "crm-command", "node-maintenance", "enable", "pve1"]
    assert pve_cmds.ha_maintenance_argv("pve-2.lab", False)[3:] == ["disable", "pve-2.lab"]


@pytest.mark.parametrize("contents", [
    "{bad",
    json.dumps({"version": 1, "node": "pve1",
                "boot_id": "238fb6b5-4323-4afd-961a-7aa61d8e0237",
                "new_boot_id": None, "phase": "preparing",
                "resources": [{"sid": "vm:101", "original_state": None,
                               "state_present": False, "digest": "abc", "phase": "planned"}]}),
])
def test_os_reboot_refuses_saved_or_corrupt_ha_recovery(monkeypatch, tmp_path, contents):
    path = tmp_path / "recovery.json"
    path.write_text(contents)
    monkeypatch.setattr(pve_cmds, "_HA_RECOVERY_STATE", path)
    calls = []

    async def reboot():
        """Record any unexpected reboot."""
        calls.append("reboot")
        return {"status": "SUCCESS"}

    result = asyncio.run(agent.os_reboot_guarded(reboot))
    assert result["status"] == "ERROR" and "HA recovery" in result["message"]
    assert calls == []


def test_invalid_node_names_are_rejected():
    for bad in ["", "-pve1", "pve1; reboot", "pve1 pve2", "a" * 64, "$(id)", None, 5, "pve_1", "pve1\n"]:
        assert not pve_cmds.valid_node_name(bad), bad
    try:
        pve_cmds.ha_maintenance_argv("pve1;reboot", True)
    except ValueError:
        pass
    else:
        raise AssertionError("ha_maintenance_argv accepted a bad name")


def test_enable_runs_ha_manager_for_a_cluster_member(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (0, MANAGER)}, calls))
    r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve2", True))
    assert r["status"] == "SUCCESS" and r["maintenance"] is True, r
    assert calls[-1] == ["ha-manager", "crm-command", "node-maintenance", "enable", "pve2"]


def test_unknown_or_malformed_node_never_reaches_ha_manager(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, CLUSTER)}, calls))
    assert asyncio.run(pve_cmds.set_ha_node_maintenance("pve9", True))["status"] == "ERROR"
    assert asyncio.run(pve_cmds.set_ha_node_maintenance("pve1;reboot", True))["status"] == "ERROR"
    assert not [c for c in calls if c[0] == "ha-manager"]


def test_ha_manager_failure_is_reported(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({
        "/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (0, MANAGER),
        "ha-manager": (255, "")}, calls))
    r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve1", False))
    assert r["status"] == "ERROR" and "no quorum" in r["message"], r


def test_maintenance_state_parsed_from_ha_status():
    assert pve_cmds.maintenance_nodes(MANAGER) == {"pve1", "pve3"}
    # Unknown, not "nobody in maintenance": no active CRM, stale or malformed status.
    ms = MANAGER["manager_status"]
    for bad in [None, {}, [], {"manager_status": {}},
                {"manager_status": {**ms, "master_node": None}},
                {"manager_status": {**ms, "node_status": None}},
                {"manager_status": {**ms, "timestamp": "x"}},
                {"manager_status": {**ms, "timestamp": time.time() - 600}},
                {"manager_status": {**ms, "service_status": {}}}]:
        assert pve_cmds.maintenance_nodes(bad) is None, bad


def test_node_stats_carry_the_maintenance_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/ha/status/manager_status": (0, MANAGER)}, calls))

    class _Me:
        async def _collect_node_stats(self):
            return {"nodes": [{"node": "pve1"}, {"node": "pve2"}], "cluster": "lab"}
    res = asyncio.run(agent.ProxmoxAgent.get_node_stats(_Me()))
    assert [(n["node"], n["maintenance"]) for n in res["nodes"]] == [
        ("pve1", True), ("pve2", False)]


def test_node_stats_leave_the_flag_off_when_ha_status_is_unreadable(monkeypatch):
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/ha/status/manager_status": (1, "")}, []))

    class _Me:
        async def _collect_node_stats(self):
            return {"nodes": [{"node": "pve1"}], "cluster": "lab"}
    res = asyncio.run(agent.ProxmoxAgent.get_node_stats(_Me()))
    assert "maintenance" not in res["nodes"][0]


def test_enable_must_be_a_real_bool(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run({"/cluster/status": (0, CLUSTER)}, calls))
    for bad in [None, "false", "true", 0, 1]:
        r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve1", bad))
        assert r["status"] == "ERROR" and "enable" in r["message"], (bad, r)
    assert calls == []


def test_unreadable_membership_is_not_called_unknown_node(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/status": (1, ""), "/nodes": (1, "")}, calls))
    r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve1", True))
    assert r["status"] == "ERROR" and "could not read" in r["message"], r
    assert not [c for c in calls if c[0] == "ha-manager"]


def test_exit_on_this_host_during_os_update_drain_restarts_guests(monkeypatch, tmp_path):
    state = tmp_path / "pve_maintenance.json"
    state.write_text(json.dumps({"shutdown": [{"vmid": 101, "kind": "qemu"}]}))
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", state)
    # HA status unreadable: the guests must still be started again.
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (1, "")}, []))

    async def _local():
        return "pve1"
    seen = []

    async def _full(action):
        seen.append(action)
        return {"status": "SUCCESS", "node": "pve1", "maintenance": False, "restarted": [101]}
    monkeypatch.setattr(pve_cmds, "local_node_name", _local)
    monkeypatch.setattr(pve_cmds, "node_maintenance", _full)
    r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve1", False))
    assert seen == ["disable"] and r["status"] == "SUCCESS" and "1 guest" in r["message"], r
    # A remote node's exit stays a plain HA flag flip.
    asyncio.run(pve_cmds.set_ha_node_maintenance("pve2", False))
    assert seen == ["disable"]


def test_inactive_ha_is_an_error_not_a_queued_command(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        {"/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (0, {})}, calls))
    r = asyncio.run(pve_cmds.set_ha_node_maintenance("pve1", True))
    assert r["status"] == "ERROR" and "HA is not active" in r["message"], r
    assert not [c for c in calls if c[0] == "ha-manager"]


def test_unreadable_drain_record_still_counts_as_pending(monkeypatch, tmp_path):
    state = tmp_path / "pve_maintenance.json"
    state.write_text("{not json")
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", state)
    assert asyncio.run(pve_cmds._os_update_drain_pending()) is True
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "missing.json")
    assert asyncio.run(pve_cmds._os_update_drain_pending()) is False


# ── PXMX_NODE_REBOOT: reboot a node only while it is in HA maintenance ──────

def _reboot_outputs(**over):
    """pvesh outputs for the reboot tests: pve1 local and in maintenance, no guests."""
    out = {"/cluster/status": (0, CLUSTER), "/cluster/ha/status/manager_status": (0, MANAGER),
           "/nodes/pve1/qemu": (0, [{"vmid": 100, "status": "stopped"},
                                    {"vmid": 9000, "status": "running", "template": 1}]),
           "/nodes/pve1/lxc": (0, [])}
    out.update(over)
    return out


def _no_local_reboot():
    """A reboot_local stand-in that must never be called."""
    async def _f():
        raise AssertionError("local reboot must not run")
    return _f


def test_reboot_argv_is_the_api_reboot_for_that_node():
    assert pve_cmds.node_reboot_argv("pve-2.lab") == [
        "pvesh", "create", "/nodes/pve-2.lab/status", "--command", "reboot"]
    try:
        pve_cmds.node_reboot_argv("pve1/../x")
    except ValueError:
        pass
    else:
        raise AssertionError("node_reboot_argv accepted a bad name")


def test_reboot_refused_when_node_is_not_in_maintenance(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(), calls))
    r = asyncio.run(pve_cmds.reboot_ha_node("pve2", _no_local_reboot()))
    assert r["status"] == "ERROR" and "not in HA maintenance" in r["message"], r
    assert not any(a[:2] == ["pvesh", "create"] for a in calls)


def test_reboot_refused_when_ha_status_unreadable(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        _reboot_outputs(**{"/cluster/ha/status/manager_status": (1, "")}), calls))
    r = asyncio.run(pve_cmds.reboot_ha_node("pve1", _no_local_reboot()))
    assert r["status"] == "ERROR" and "HA status" in r["message"], r


def test_reboot_refused_while_guests_still_run(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/nodes/pve1/qemu": (0, [{"vmid": 101, "status": "running"}, {"vmid": 102, "status": "running"}]),
        "/nodes/pve1/lxc": (0, [{"vmid": 200, "status": "running"}])}), calls))
    r = asyncio.run(pve_cmds.reboot_ha_node("pve1", _no_local_reboot()))
    assert r["status"] == "ERROR" and "3 guest(s) still running" in r["message"], r
    assert r["running_guests"] == ["lxc:200", "qemu:101", "qemu:102"]


def test_reboot_refused_when_guest_list_unreadable(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(
        _reboot_outputs(**{"/nodes/pve1/lxc": (1, "")}), calls))
    r = asyncio.run(pve_cmds.reboot_ha_node("pve1", _no_local_reboot()))
    assert r["status"] == "ERROR" and "could not list the guests" in r["message"], r


def test_reboot_of_this_host_uses_the_local_path(monkeypatch):
    calls, local = [], []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(), calls))

    async def _local():
        local.append(1)
        return {"status": "SUCCESS", "message": "reboot scheduled in 1 minute"}
    r = asyncio.run(pve_cmds.reboot_ha_node("pve1", _local))
    assert r["status"] == "SUCCESS" and r["node"] == "pve1" and local == [1], r
    assert not any(a[:2] == ["pvesh", "create"] for a in calls)


def test_reboot_of_another_node_uses_the_api(monkeypatch):
    calls = []
    manager = json.loads(json.dumps(MANAGER))
    manager["manager_status"]["node_status"]["pve2"] = "maintenance"
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/ha/status/manager_status": (0, manager),
        "/nodes/pve2/qemu": (0, []), "/nodes/pve2/lxc": (0, [])}), calls))
    r = asyncio.run(pve_cmds.reboot_ha_node("pve2", _no_local_reboot()))
    assert r["status"] == "SUCCESS", r
    assert calls[-1] == ["pvesh", "create", "/nodes/pve2/status", "--command", "reboot"]


def test_reboot_rejects_bad_or_unknown_nodes(monkeypatch):
    calls = []
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(), calls))
    assert asyncio.run(pve_cmds.reboot_ha_node("pve1;id", _no_local_reboot()))["status"] == "ERROR"
    assert calls == []
    r = asyncio.run(pve_cmds.reboot_ha_node("pve9", _no_local_reboot()))
    assert r["status"] == "ERROR" and "not a member" in r["message"], r
    assert not any(a[:2] == ["pvesh", "create"] for a in calls)


def _fake_local_reboot():
    """A harmless stand-in for the reboot callback: records each call, never reboots.

    Injected straight into os_reboot_guarded, so no module is patched and the
    real os_update.reboot_node is unreachable from these tests."""
    reboots = []

    async def _reboot_local():
        reboots.append(1)
        return {"status": "SUCCESS", "message": "fake reboot scheduled (test)"}
    return reboots, _reboot_local


def test_os_reboot_refused_when_node_not_in_maintenance(monkeypatch):
    calls = []
    reboots, fake = _fake_local_reboot()
    not_in_maint = {"manager_status": {
        **MANAGER["manager_status"], "node_status": {"pve1": "online", "pve2": "online"}},
        "lrm_status": {}}
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/ha/status/manager_status": (0, not_in_maint)}), calls))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "not in HA maintenance" in r["message"], r
    assert reboots == [] and not any(a[:2] == ["pvesh", "create"] for a in calls)


def test_os_reboot_refused_when_ha_status_unreadable(monkeypatch):
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/ha/status/manager_status": (1, "")}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "HA status can't be read" in r["message"], r
    assert reboots == []


def test_os_reboot_refused_on_a_standalone_host(monkeypatch):
    # Neither /cluster/status nor /nodes is readable, as on a standalone PXMX host:
    # membership is unknown, so the guard fails closed.
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/status": (1, ""), "/nodes": (1, "")}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "could not read" in r["message"], r
    assert reboots == []


def test_os_reboot_refused_while_guests_run(monkeypatch):
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/nodes/pve1/qemu": (0, [{"vmid": 100, "status": "running"}])}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "still running" in r["message"], r
    assert reboots == []


def test_os_reboot_runs_the_callback_only_when_the_guard_allows(monkeypatch):
    calls = []
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(), calls))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "SUCCESS" and r["node"] == "pve1", r
    assert reboots == [1]
    assert not any(a[:2] == ["pvesh", "create"] for a in calls)


MALFORMED_GUEST_LISTS = {
    "not a list": {"data": []},
    "row not a dict": ["junk"],
    "vmid missing": [{"status": "running"}],
    "vmid not numeric": [{"vmid": "abc", "status": "running"}],
    "vmid negative": [{"vmid": -1, "status": "stopped"}],
    "vmid bool": [{"vmid": True, "status": "running"}],
    "status missing": [{"vmid": 100}],
    "status unknown": [{"vmid": 100, "status": "paused"}],
    "status null": [{"vmid": 100, "status": None}],
}


def test_guest_list_numeric_ids_and_templates_still_work(monkeypatch):
    rows = [{"vmid": 100, "status": "running"}, {"vmid": "101", "status": "stopped"},
            {"vmid": 9000, "status": "running", "template": 1}]
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/nodes/pve1/qemu": (0, rows)}), []))
    assert asyncio.run(pve_cmds.running_guests_strict("pve1")) == ["qemu:100"]


def test_malformed_guest_list_is_unknown_not_empty(monkeypatch):
    for label, rows in MALFORMED_GUEST_LISTS.items():
        for kind in ("/nodes/pve1/qemu", "/nodes/pve1/lxc"):
            monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{kind: (0, rows)}), []))
            assert asyncio.run(pve_cmds.running_guests_strict("pve1")) is None, (label, kind)


def test_reboot_ha_node_refuses_malformed_guest_lists(monkeypatch):
    # In maintenance with a valid membership, so only the guest list decides.
    for label, rows in MALFORMED_GUEST_LISTS.items():
        for kind in ("/nodes/pve1/qemu", "/nodes/pve1/lxc"):
            reboots, fake = _fake_local_reboot()
            monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{kind: (0, rows)}), []))
            r = asyncio.run(pve_cmds.reboot_ha_node("pve1", fake))
            assert r["status"] == "ERROR" and "could not list the guests" in r["message"], (label, kind, r)
            assert reboots == [], (label, kind)


def test_os_reboot_guarded_refuses_malformed_guest_lists(monkeypatch):
    for label, rows in MALFORMED_GUEST_LISTS.items():
        for kind in ("/nodes/pve1/qemu", "/nodes/pve1/lxc"):
            reboots, fake = _fake_local_reboot()
            monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{kind: (0, rows)}), []))
            r = asyncio.run(agent.os_reboot_guarded(fake))
            assert r["status"] == "ERROR", (label, kind, r)
            assert reboots == [], (label, kind)


MALFORMED_TEMPLATE_FLAGS = ["0", "1", "false", "true", -1, 2, {}, [], ""]


def test_valid_template_flags_classify_guests(monkeypatch):
    # Missing/None/False/0 are non-template (a running guest counts); True/1 are templates.
    rows = [{"vmid": 101, "status": "running"},
            {"vmid": 102, "status": "running", "template": None},
            {"vmid": 103, "status": "running", "template": False},
            {"vmid": 104, "status": "running", "template": 0},
            {"vmid": 105, "status": "running", "template": True},
            {"vmid": 106, "status": "running", "template": 1}]
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/nodes/pve1/qemu": (0, rows)}), []))
    assert asyncio.run(pve_cmds.running_guests_strict("pve1")) == [
        "qemu:101", "qemu:102", "qemu:103", "qemu:104"]


def test_malformed_template_flag_is_unknown_not_hidden(monkeypatch):
    for flag in MALFORMED_TEMPLATE_FLAGS:
        if flag in (0, 1, True, False):
            continue
        rows = [{"vmid": 100, "status": "running", "template": flag}]
        monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
            "/nodes/pve1/qemu": (0, rows)}), []))
        assert asyncio.run(pve_cmds.running_guests_strict("pve1")) is None, flag


def test_reboot_refuses_malformed_template_flags(monkeypatch):
    for flag in MALFORMED_TEMPLATE_FLAGS:
        if flag in (0, 1, True, False):
            continue
        rows = [{"vmid": 100, "status": "running", "template": flag}]
        reboots, fake = _fake_local_reboot()
        monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
            "/nodes/pve1/qemu": (0, rows)}), []))
        r = asyncio.run(pve_cmds.reboot_ha_node("pve1", fake))
        assert r["status"] == "ERROR" and "could not list the guests" in r["message"], (flag, r)
        assert reboots == [], flag
        r = asyncio.run(agent.os_reboot_guarded(fake))
        assert r["status"] == "ERROR" and reboots == [], (flag, r)


STANDALONE = [{"type": "node", "name": "pve1", "local": 1}]


def _standalone_outputs(**over):
    """pvesh outputs for a standalone host (pve1, one local node entry, no cluster entry)."""
    out = {"/cluster/status": (0, STANDALONE), "/nodes/pve1/qemu": (0, []), "/nodes/pve1/lxc": (0, [])}
    out.update(over)
    return out


class _FakeDrain:
    """A stand-in for the background drain task, in one state."""

    def __init__(self, done, exc=None):
        self._done, self._exc = done, exc

    def done(self):
        return self._done

    def cancelled(self):
        return False

    def exception(self):
        return self._exc


def test_standalone_host_reboots_when_no_guests_and_no_drain(monkeypatch):
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "SUCCESS" and r["node"] == "pve1", r
    assert reboots == [1]


def test_standalone_host_refused_while_guests_run(monkeypatch):
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(**{
        "/nodes/pve1/lxc": (0, [{"vmid": 300, "status": "running"}])}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "still running" in r["message"], r
    assert reboots == []


def test_standalone_host_refused_when_guest_list_unreadable(monkeypatch):
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(**{
        "/nodes/pve1/qemu": (1, "")}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "could not list the guests" in r["message"], r
    assert reboots == []


def test_standalone_host_refused_during_drain_states(monkeypatch):
    cases = {
        "active drain": (_FakeDrain(done=False), False),
        "failed drain": (_FakeDrain(done=True, exc=RuntimeError("boom")), False),
        "aborted drain": (_FakeDrain(done=True, exc=pve_cmds._DrainAborted("stop")), False),
        "no drain task, abort requested": (None, True),
    }
    for label, (task, abort) in cases.items():
        reboots, fake = _fake_local_reboot()
        monkeypatch.setattr(pve_cmds, "_drain_task", task)
        monkeypatch.setattr(pve_cmds, "_drain_abort", abort)
        monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(), []))
        r = asyncio.run(agent.os_reboot_guarded(fake))
        assert r["status"] == "ERROR" and "drain" in r["message"], (label, r)
        assert reboots == [], label


def test_ambiguous_or_failed_topology_refuses(monkeypatch):
    bad = {
        "cluster status fails": (1, ""),
        "cluster status malformed": (0, {"data": "x"}),
        "empty topology": (0, []),
        "single node not local": (0, [{"type": "node", "name": "pve1", "local": 0}]),
        "single node local missing": (0, [{"type": "node", "name": "pve1"}]),
        "single node name mismatch": (0, [{"type": "node", "name": "pve9", "local": 1}]),
        "non-dict row": (0, ["pve1"]),
    }
    for label, status in bad.items():
        reboots, fake = _fake_local_reboot()
        monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(**{
            "/cluster/status": status}), []))
        r = asyncio.run(agent.os_reboot_guarded(fake))
        assert r["status"] == "ERROR", (label, r)
        assert reboots == [], label


def test_clustered_host_keeps_the_ha_maintenance_guard(monkeypatch):
    # Multi-node cluster and not in HA maintenance: refused by reboot_ha_node, as before.
    reboots, fake = _fake_local_reboot()
    not_in_maint = {"manager_status": {
        **MANAGER["manager_status"], "node_status": {"pve1": "online", "pve2": "online"}},
        "lrm_status": {}}
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/ha/status/manager_status": (0, not_in_maint)}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "not in HA maintenance" in r["message"], r
    assert reboots == []


def test_single_node_with_a_cluster_entry_is_not_standalone(monkeypatch):
    # A one-node cluster carries a cluster entry, so it takes the HA path and is refused.
    reboots, fake = _fake_local_reboot()
    not_in_maint = {"manager_status": {
        **MANAGER["manager_status"], "node_status": {"pve1": "online"}}, "lrm_status": {}}
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_standalone_outputs(**{
        "/cluster/status": (0, [{"type": "cluster", "name": "lab"}, STANDALONE[0]]),
        "/cluster/ha/status/manager_status": (0, not_in_maint)}), []))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "not in HA maintenance" in r["message"], r
    assert reboots == []


# ---- local OS_REBOOT is gated by the host-local maintenance-task journal (a guard only) ----

JOURNAL_REFUSALS = {
    "record present": {"upid": "UPID:pve1:0001:0002:0003:qmigrate:101:root@pam:", "vmid": 101},
    "corrupt journal": pve_cmds.PveError("task intent is invalid: Expecting value"),
    "unreadable journal": OSError("EIO"),
}


def _journal(monkeypatch, value):
    """Stand in for the task-journal read: a record dict, None (absent), or an exception to raise."""
    def _load():
        if isinstance(value, BaseException):
            raise value
        return value
    monkeypatch.setattr(pve_cmds, "_load_task_intent", _load)


@pytest.mark.parametrize("label", sorted(JOURNAL_REFUSALS))
def test_os_reboot_refused_before_any_topology_read_when_the_journal_blocks(monkeypatch, label):
    calls = []
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(), calls))
    _journal(monkeypatch, JOURNAL_REFUSALS[label])
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "operator reconciliation" in r["message"], (label, r)
    assert reboots == [] and calls == [], (label, calls)  # no topology read, no reboot


def test_os_reboot_with_an_absent_journal_still_runs_the_topology_guard(monkeypatch):
    _journal(monkeypatch, None)
    calls = []
    reboots, fake = _fake_local_reboot()
    not_in_maint = {"manager_status": {
        **MANAGER["manager_status"], "node_status": {"pve1": "online", "pve2": "online"}},
        "lrm_status": {}}
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(_reboot_outputs(**{
        "/cluster/ha/status/manager_status": (0, not_in_maint)}), calls))
    r = asyncio.run(agent.os_reboot_guarded(fake))
    assert r["status"] == "ERROR" and "not in HA maintenance" in r["message"], r
    assert reboots == [] and calls, calls


def test_os_reboot_unexpected_journal_error_propagates(monkeypatch):
    _journal(monkeypatch, RuntimeError("bug"))
    reboots, fake = _fake_local_reboot()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.os_reboot_guarded(fake))
    assert reboots == []


# ---- PXMX_NODE_REBOOT (reboot_ha_node): a LOCAL target goes through the same journal and drain
# guard; a remote target is unchanged (the journal is host-local, so it proves nothing about it) ----

DRAIN_STATES = ["active", "failed", "aborted", "was_aborted"]


async def _set_drain(kind):
    """Put the module drain state into one running or non-clean state. Runs inside the loop.
    Returns the gate to release for an active drain, else None."""
    if kind == "active":
        gate = asyncio.Event()
        pve_cmds._drain_task = asyncio.ensure_future(gate.wait())
        return gate
    if kind == "aborted":
        pve_cmds._drain_abort = True
        return None
    if kind == "failed":
        async def _boom():
            raise RuntimeError("drain died")
    else:  # was_aborted: the drain finished because disable aborted it
        async def _boom():
            raise pve_cmds._DrainAborted("stopped by disable")
    task = asyncio.ensure_future(_boom())
    await asyncio.wait([task])
    pve_cmds._drain_task = task
    return None


def _pxmx_reboot(monkeypatch, node, journal=None, drain=None, outputs=None):
    """Run reboot_ha_node(node, fake) with a journal stand-in and a drain state. Returns
    (result, reboot calls, pvesh/command calls). The drain state is restored after each test."""
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    _journal(monkeypatch, journal)
    calls = []
    reboots, fake = _fake_local_reboot()
    monkeypatch.setattr(pve_cmds, "_run", _fake_run(outputs or _reboot_outputs(), calls))

    async def _go():
        gate = await _set_drain(drain) if drain else None
        r = await pve_cmds.reboot_ha_node(node, fake)
        if gate is not None:
            gate.set()
        if pve_cmds._drain_task is not None:
            await asyncio.wait([pve_cmds._drain_task])
        return r
    return asyncio.run(_go()), reboots, calls


def test_pxmx_local_reboot_clean_calls_reboot_local(monkeypatch):
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve1")
    assert r["status"] == "SUCCESS" and r["node"] == "pve1", r
    assert reboots == [1]
    assert not any(a[:2] == ["pvesh", "create"] for a in calls)


@pytest.mark.parametrize("label", sorted(JOURNAL_REFUSALS))
def test_pxmx_local_reboot_refused_by_the_task_journal(monkeypatch, label):
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve1", journal=JOURNAL_REFUSALS[label])
    assert r["status"] == "ERROR" and "operator reconciliation" in r["message"], (label, r)
    assert reboots == [] and not any(a[:2] == ["pvesh", "create"] for a in calls), (label, calls)


@pytest.mark.parametrize("drain", DRAIN_STATES)
def test_pxmx_local_reboot_refused_by_a_non_clean_drain(monkeypatch, drain):
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve1", drain=drain)
    assert r["status"] == "ERROR" and "maintenance drain" in r["message"], (drain, r)
    assert reboots == [] and not any(a[:2] == ["pvesh", "create"] for a in calls), (drain, calls)


def test_pxmx_local_reboot_refused_when_local_is_unconfirmed(monkeypatch):
    # pvesh cannot read the cluster status. The topology is unreadable, so the reboot refuses
    # before any branch is chosen: it is not treated as remote, nor as local.
    outputs = _reboot_outputs(**{"/cluster/status": (1, ""), "/nodes": (0, [{"node": "pve1"}])})
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve1", outputs=outputs)
    assert r["status"] == "ERROR" and "nothing changed" in r["message"], r
    assert reboots == [] and not any(a[:2] == ["pvesh", "create"] for a in calls), calls


MALFORMED_TOPOLOGY = {
    "two local nodes": [{"type": "cluster", "name": "lab"},
                        {"type": "node", "name": "pve1", "local": 1, "online": 1},
                        {"type": "node", "name": "pve2", "local": 1, "online": 1}],
    "no local node": [{"type": "cluster", "name": "lab"},
                      {"type": "node", "name": "pve1", "local": 0, "online": 1},
                      {"type": "node", "name": "pve2", "local": 0, "online": 1}],
    "duplicate node name": [{"type": "cluster", "name": "lab"},
                            {"type": "node", "name": "pve1", "local": 1, "online": 1},
                            {"type": "node", "name": "pve2", "local": 0, "online": 1},
                            {"type": "node", "name": "pve2", "local": 0, "online": 1}],
    "unknown row": [{"type": "cluster", "name": "lab"},
                    {"type": "node", "name": "pve1", "local": 1, "online": 1},
                    {"type": "node", "name": "pve2", "local": 0, "online": 1},
                    {"type": "weird", "name": "x"}],
    "peer without online flag": [{"type": "cluster", "name": "lab"},
                                 {"type": "node", "name": "pve1", "local": 1, "online": 1},
                                 {"type": "node", "name": "pve2", "local": 0}],
}


@pytest.mark.parametrize("target", ["pve1", "pve2"])
@pytest.mark.parametrize("label", sorted(MALFORMED_TOPOLOGY))
def test_pxmx_reboot_malformed_topology_cannot_fall_through_to_remote(monkeypatch, label, target):
    # Malformed or ambiguous local topology refuses for ANY target, so it never reaches the
    # remote pvesh reboot. Target pve2 is the case that would wrongly go remote if it fell through.
    manager = json.loads(json.dumps(MANAGER))
    manager["manager_status"]["node_status"]["pve2"] = "maintenance"
    outputs = _reboot_outputs(**{"/cluster/status": (0, MALFORMED_TOPOLOGY[label]),
                                 "/cluster/ha/status/manager_status": (0, manager),
                                 "/nodes/pve2/qemu": (0, []), "/nodes/pve2/lxc": (0, [])})
    r, reboots, calls = _pxmx_reboot(monkeypatch, target, outputs=outputs)
    assert r["status"] == "ERROR", (label, target, r)
    assert reboots == [] and not any(a[:2] == ["pvesh", "create"] for a in calls), (label, calls)
@pytest.mark.parametrize("label", sorted(JOURNAL_REFUSALS))
def test_pxmx_remote_reboot_ignores_the_local_journal(monkeypatch, label):
    # Unchanged remote behaviour: the local journal does not gate another node's reboot.
    manager = json.loads(json.dumps(MANAGER))
    manager["manager_status"]["node_status"]["pve2"] = "maintenance"
    outputs = _reboot_outputs(**{"/cluster/ha/status/manager_status": (0, manager),
                                 "/nodes/pve2/qemu": (0, []), "/nodes/pve2/lxc": (0, [])})
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve2", journal=JOURNAL_REFUSALS[label],
                                     outputs=outputs)
    assert r["status"] == "SUCCESS", (label, r)
    assert reboots == []
    assert calls[-1] == ["pvesh", "create", "/nodes/pve2/status", "--command", "reboot"], (label, calls)


def test_pxmx_remote_reboot_ignores_a_local_drain(monkeypatch):
    manager = json.loads(json.dumps(MANAGER))
    manager["manager_status"]["node_status"]["pve2"] = "maintenance"
    outputs = _reboot_outputs(**{"/cluster/ha/status/manager_status": (0, manager),
                                 "/nodes/pve2/qemu": (0, []), "/nodes/pve2/lxc": (0, [])})
    r, reboots, calls = _pxmx_reboot(monkeypatch, "pve2", drain="active", outputs=outputs)
    assert calls[-1] == ["pvesh", "create", "/nodes/pve2/status", "--command", "reboot"]

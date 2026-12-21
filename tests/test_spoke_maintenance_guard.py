"""Tests for the PXMX maintenance-enable guard on the control-plane entry points.

Hub AGENT_OS_MAINTENANCE must reach the same per-module guard as a manual
PXMX_NODE_MAINTENANCE enable (SPOKE_RELAY), so OS and manual enables share one
lock and one cluster check. Status and disable skip the lock. Everything here
uses fakes: the control plane is built with ``__new__`` so no constructor
touches the filesystem or the network.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

_PXMX = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PXMX / "src"))
sys.path.insert(0, os.environ.get("LM_CORE_SRC") or str(_PXMX.parent / "lm" / "core" / "src"))

import control_plane  # noqa: E402
from control_plane import PxmxControlPlane  # noqa: E402
from proxmox_spoke import ProxmoxSpoke  # noqa: E402


def _run(coro):
    """Run one coroutine on a fresh event loop."""
    return asyncio.run(coro)


def _status(node, **overrides):
    """Return a fresh, clear v2 maintenance verdict for one node, with overrides applied."""
    status = {"status": "SUCCESS", "maintenance_safety_v2": True, "maintenance": False,
              "busy": False, "draining": False, "maintenance_intent_pending": False,
              "node": node, "cluster_members": ["pve1", "pve2"], "clustered": True}
    status.update(overrides)
    return status


def _default_agents():
    """Two connected agents in one cluster: agent1 hosts pve1, agent2 hosts pve2."""
    return {"agent1": {"hostname": "pve1", "cluster_name": "clusterA"},
            "agent2": {"hostname": "pve2", "cluster_name": "clusterA"}}


def _is_enable(cmd_type, data):
    """True for any command that would start maintenance (OS enable or manual enable)."""
    if cmd_type == "OS_MAINTENANCE":
        return str(data.get("action", "")).startswith("enable")
    return cmd_type == "PXMX_NODE_MAINTENANCE" and data.get("enable") is True


_ACK = object()  # sentinel: the fake answers the enable with a plain SUCCESS


class _FakeCluster:
    """Connected agents, their status replies, and every command sent to them."""

    def __init__(self, agents, statuses):
        """Store the agent registry and per-agent status replies (None or exception = no answer)."""
        self.connected_agents = agents
        self.statuses = statuses
        self.sent = []        # (command, agent_id, data, timeout) in send order
        self.enables = []     # agent_id for every enable that reached the wire (sent, not necessarily ACKed)
        self.runner = None    # RUN_COMMAND reply for the legacy topology probe
        self.hold = None      # optional (started, release) events to park an enable
        self.enable_reply = _ACK    # what the agent returns for an enable
        self.enable_exc = None      # exception raised by an enable after it was sent

    async def send_to_agent(self, cmd_type, data, agent_id=None, timeout=15.0):
        """Answer like a live agent: status from the table, enables per the configured reply, others SUCCESS."""
        self.sent.append((cmd_type, agent_id, dict(data), timeout))
        if _is_enable(cmd_type, data):
            # Hold the enable to model a slow ACK: durable pending intent is set before it returns.
            if self.hold is not None:
                started, release = self.hold
                self.statuses[agent_id]["maintenance_intent_pending"] = True
                started.set()
                await release.wait()
            self.enables.append(agent_id)
            if self.enable_exc is not None:
                raise self.enable_exc
            if self.enable_reply is _ACK:
                return {"status": "SUCCESS", "message": "enable acknowledged"}
            return self.enable_reply
        if cmd_type == "OS_MAINTENANCE" and data.get("action") == "status":
            reply = self.statuses.get(agent_id)
            if isinstance(reply, BaseException):
                raise reply
            return dict(reply) if isinstance(reply, dict) else reply
        if cmd_type == "RUN_COMMAND":
            return self.runner
        return {"status": "SUCCESS", "action": data.get("action")}


def _build(agents=None, statuses=None):
    """Build a control plane (no constructor), its fake registry and a real ProxmoxSpoke module."""
    agents = _default_agents() if agents is None else agents
    if statuses is None:
        statuses = {"agent1": _status("pve1"), "agent2": _status("pve2")}
    fake = _FakeCluster(agents, statuses)
    cp = PxmxControlPlane.__new__(PxmxControlPlane)
    cp.modules = {}
    cp.connected_agents = agents
    cp.send_to_agent = fake.send_to_agent
    spoke = ProxmoxSpoke("pxmx-spoke", {}, control_plane=cp)
    cp.modules["pxmx"] = spoke
    return cp, spoke, fake


def _enable(path, cp, spoke, agent_id, node):
    """Start an enable through the OS control-plane entry or the manual SPOKE_RELAY helper."""
    if path == "os":
        return cp.handle_system_command("AGENT_OS_MAINTENANCE",
                                        {"agent_id": agent_id, "action": "enable"})
    return spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": agent_id, "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": node, "enable": True}})


def _pairs(fake):
    """Commands sent as (command, agent_id) tuples, for compact assertions."""
    return [(cmd, agent) for cmd, agent, _, _ in fake.sent]


def _final_enable(fake):
    """The last enable command sent (the one that may enable maintenance), as a sent tuple."""
    return [sent for sent in fake.sent if _is_enable(sent[0], sent[2])][-1]


# Peer states that must each block an enable: the peer's reply (or "missing" = not connected).
PEER_BAD = {
    "missing": "missing",
    "unreachable_error": {"status": "ERROR", "message": "agent timed out"},
    "unreachable_no_reply": None,
    "unreachable_connection": ConnectionError("agent dropped"),
    "unknown": _status("pve1", status="UNKNOWN"),
    "busy": _status("pve1", busy=True),
    "draining": _status("pve1", draining=True),
    "pending": _status("pve1", maintenance_intent_pending=True),
    "non_v2": _status("pve1", maintenance_safety_v2=False),
    "in_maintenance": _status("pve1", maintenance=True),
}


def _peer_setup(peer):
    """Return (agents, statuses) with agent1 as the bad peer; 'missing' removes agent1 entirely."""
    agents = _default_agents()
    statuses = {"agent1": _status("pve1"), "agent2": _status("pve2")}
    if peer == "missing":
        agents.pop("agent1")
        statuses.pop("agent1")
    else:
        statuses["agent1"] = peer
    return agents, statuses


@pytest.mark.parametrize("path", ["os", "manual"])
def test_clear_cluster_enable_is_forwarded_through_the_guard(path):
    """With every member clear and verified, the enable reaches the target once."""
    cp, spoke, fake = _build()
    result = _run(_enable(path, cp, spoke, "agent2", "pve2"))
    assert result["status"] == "SUCCESS"
    assert fake.enables == ["agent2"]


@pytest.mark.parametrize("path", ["os", "manual"])
@pytest.mark.parametrize("peer", list(PEER_BAD.values()), ids=list(PEER_BAD))
def test_enable_is_refused_for_every_bad_peer_state(path, peer):
    """Any peer that is missing, unreachable, unknown, busy, pending or non-v2 blocks the enable."""
    agents, statuses = _peer_setup(peer)
    cp, spoke, fake = _build(agents, statuses)
    result = _run(_enable(path, cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


@pytest.mark.parametrize("path,second", [("os", "manual"), ("manual", "os")])
def test_overlapping_os_and_manual_enables_share_one_lock(path, second):
    """The second enable parks on the shared lock, then sees the first one's durable pending intent."""
    async def overlap():
        """Hold the first enable open, start the second, and check it reads nothing while parked."""
        cp, spoke, fake = _build()
        started, release = asyncio.Event(), asyncio.Event()
        fake.hold = (started, release)
        first_task = asyncio.create_task(_enable(path, cp, spoke, "agent2", "pve2"))
        await started.wait()
        sent_before = len(fake.sent)
        second_task = asyncio.create_task(_enable(second, cp, spoke, "agent1", "pve1"))
        # Yield to the loop: the second enable must stay parked on the lock and send nothing.
        for _ in range(10):
            await asyncio.sleep(0)
        parked = len(fake.sent) == sent_before
        release.set()
        first, later = await asyncio.gather(first_task, second_task)
        return parked, first, later, fake

    parked, first, later, fake = _run(overlap())
    assert parked is True
    assert first["status"] == "SUCCESS"
    assert later["status"] == "ERROR"
    assert later["maintenance_maybe_enabled"] is False
    assert fake.enables == ["agent2"]


def test_manual_enable_routes_to_the_owner_not_the_arriving_agent():
    """A manual enable for pve2 that arrives on agent1 is acknowledged by agent2 only."""
    cp, spoke, fake = _build()
    result = _run(spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": "agent1", "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": "pve2", "enable": True}}))
    assert result["status"] == "SUCCESS"
    assert fake.enables == ["agent2"]
    assert ("PXMX_NODE_MAINTENANCE", "agent1") not in _pairs(fake)


@pytest.mark.parametrize("action", ["status", "disable"])
def test_os_status_and_disable_skip_the_guard_despite_a_bad_peer(action):
    """Status and disable go straight to the target, so a busy peer never blocks recovery."""
    agents, statuses = _peer_setup(PEER_BAD["busy"])
    cp, _, fake = _build(agents, statuses)
    result = _run(cp.handle_system_command("AGENT_OS_MAINTENANCE",
                                           {"agent_id": "agent2", "action": action}))
    assert result["status"] == "SUCCESS"
    assert _pairs(fake) == [("OS_MAINTENANCE", "agent2")]
    assert fake.sent[-1][3] == 50.0  # generic OS_MAINTENANCE keeps the 50s relay window
    assert fake.enables == []


def test_manual_disable_routes_to_owner_despite_a_bad_peer():
    """A manual disable for pve2 arriving on agent1 goes to agent2 even with a busy peer."""
    agents, statuses = _peer_setup(PEER_BAD["busy"])
    cp, spoke, fake = _build(agents, statuses)
    result = _run(spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": "agent1", "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": "pve2", "enable": False}}))
    assert result["status"] == "SUCCESS"
    assert _pairs(fake) == [("PXMX_NODE_MAINTENANCE", "agent2")]


def test_manual_disable_falls_back_to_the_given_agent_when_owner_is_offline():
    """With the owner disconnected, a manual disable falls back to the agent it arrived on."""
    cp, spoke, fake = _build(agents={"agent1": {"hostname": "pve1", "cluster_name": "clusterA"}})
    _run(spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": "agent1", "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": "pve2", "enable": False}}))
    assert _pairs(fake) == [("PXMX_NODE_MAINTENANCE", "agent1")]


@pytest.mark.parametrize("path", ["os", "manual"])
def test_caller_guarded_marker_cannot_bypass_the_guard(path):
    """A caller's _maintenance_guarded=True never skips the peer checks."""
    agents, statuses = _peer_setup(PEER_BAD["busy"])
    cp, spoke, fake = _build(agents, statuses)
    if path == "os":
        result = _run(cp.handle_system_command("AGENT_OS_MAINTENANCE", {
            "agent_id": "agent2", "action": "enable", "_maintenance_guarded": True}))
    else:
        result = _run(spoke.handle_command("SPOKE_RELAY", {
            "target_agent_id": "agent2", "command": "PXMX_NODE_MAINTENANCE",
            "data": {"node": "pve2", "enable": True, "_maintenance_guarded": True}}))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


def _legacy_status(node):
    """A pre-v2 agent verdict: clear and idle, but without the v2 topology fields."""
    return _status(node, maintenance_safety_v2=False)


def _runner(stdout, truncated=False):
    """A successful RUN_COMMAND reply carrying the given pvesh stdout."""
    return {"ok": True, "rc": 0, "stdout": stdout, "truncated": truncated}


def test_legacy_standalone_topology_allows_the_os_enable():
    """A legacy agent proven standalone by a single local node row may enable."""
    statuses = {"agent1": _status("pve1"), "agent2": _legacy_status("pve2")}
    cp, _, fake = _build(statuses=statuses)
    fake.runner = _runner(json.dumps([{"type": "node", "name": "pve2", "local": 1}]))
    result = _run(cp.handle_system_command("AGENT_OS_MAINTENANCE",
                                           {"agent_id": "agent2", "action": "enable"}))
    assert result["status"] == "SUCCESS"
    assert fake.enables == ["agent2"]


@pytest.mark.parametrize("case", ["ambiguous", "clustered", "incomplete", "failed_run", "no_reply"])
def test_legacy_topology_refuses_when_not_proven_standalone(case):
    """Ambiguous, clustered, incomplete, missing or failed topology probes refuse the enable."""
    rows = {
        "ambiguous": json.dumps([{"type": "node", "name": "pve2", "local": 1},
                                 {"type": "node", "name": "pve1", "local": 1}]),
        "clustered": json.dumps([{"type": "cluster", "name": "clusterA"},
                                 {"type": "node", "name": "pve2", "local": 1}]),
    }
    statuses = {"agent1": _status("pve1"), "agent2": _legacy_status("pve2")}
    cp, _, fake = _build(statuses=statuses)
    if case == "incomplete":
        fake.runner = _runner(json.dumps([{"type": "node", "name": "pve2", "local": 1}]), truncated=True)
    elif case == "failed_run":
        fake.runner = {"ok": False, "rc": 1, "stderr": "pvesh failed"}
    elif case == "no_reply":
        fake.runner = None
    else:
        fake.runner = _runner(rows[case])
    result = _run(cp.handle_system_command("AGENT_OS_MAINTENANCE",
                                           {"agent_id": "agent2", "action": "enable"}))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


@pytest.mark.parametrize("action", ["enable", "status"])
def test_missing_pxmx_module_fails_closed(action):
    """Without the registered pxmx module, no enable and no agent command is sent."""
    cp, _, fake = _build()
    cp.modules = {}
    result = _run(cp.handle_system_command("AGENT_OS_MAINTENANCE",
                                           {"agent_id": "agent2", "action": action}))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.sent == []


def test_other_system_commands_delegate_to_the_shared_handler(monkeypatch):
    """Only AGENT_OS_MAINTENANCE is intercepted; every other system command reaches the shared handler."""
    seen = []

    async def shared(self, cmd_type, data):
        """Record the delegated call and return a marker reply."""
        seen.append(cmd_type)
        return {"delegated": cmd_type}

    monkeypatch.setattr(control_plane.AgentHostingControlPlane, "handle_system_command", shared)
    cp, _, fake = _build()
    commands = ["AGENT_RUN_COMMAND", "AGENT_OS_UPDATE_APPLY", "AGENT_OS_REBOOT", "AGENT_OS_FIX_ACCESS"]
    for cmd in commands:
        assert _run(cp.handle_system_command(cmd, {"agent_id": "agent2"})) == {"delegated": cmd}
    assert seen == commands
    assert fake.sent == []


@pytest.mark.parametrize("path", ["os", "manual"])
def test_final_enable_forward_timeout_is_50s_for_both_protocols(path):
    """The final enable keeps the verified 40s HA recovery budget (50s window) for OS and manual alike."""
    cp, spoke, fake = _build()
    _run(_enable(path, cp, spoke, "agent2", "pve2"))
    assert _final_enable(fake)[3] == 50.0
    # The peer and target verdict reads keep their 5s bound.
    assert ("OS_MAINTENANCE", "agent1", {"action": "status"}, 5) in fake.sent


def test_os_disable_final_forward_keeps_the_50s_window():
    """A generic OS disable goes straight to the owner with the 50s window, even with a busy peer."""
    agents, statuses = _peer_setup(PEER_BAD["busy"])
    cp, _, fake = _build(agents, statuses)
    _run(cp.handle_system_command("AGENT_OS_MAINTENANCE", {"agent_id": "agent2", "action": "disable"}))
    assert fake.sent[-1][3] == 50.0


def test_manual_disable_final_forward_uses_the_50s_recovery_window():
    """A manual disable on the owner keeps the verified 40s HA recovery budget (50s window), not a 15s cut-off."""
    cp, spoke, fake = _build()
    _run(spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": "agent2", "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": "pve2", "enable": False}}))
    assert fake.sent[-1][3] == 50.0


def test_non_maintenance_command_keeps_the_15s_default_through_forward_agent_command():
    """Commands outside the maintenance protocols still use send_to_agent's 15s default."""
    cp, spoke, fake = _build()
    _run(spoke._forward_agent_command("agent2", "CS_COMMAND", {"action": "noop"}))
    assert fake.sent[-1][0] == "CS_COMMAND"
    assert fake.sent[-1][3] == 15.0


@pytest.mark.parametrize("path", ["os", "manual"])
def test_valid_success_enable_reply_is_returned_unchanged(path):
    """A SUCCESS from the agent passes through exactly, with no maybe-enabled marker added."""
    reply = {"status": "SUCCESS", "message": "enable acknowledged", "node": "pve2"}
    cp, spoke, fake = _build()
    fake.enable_reply = reply
    assert _run(_enable(path, cp, spoke, "agent2", "pve2")) == reply


@pytest.mark.parametrize("path", ["os", "manual"])
@pytest.mark.parametrize("reply", [
    None,                                                        # non-dict: no answer at all
    "ok",                                                        # non-dict: stray text
    {"status": "ERROR", "message": "transport failed"},          # untyped transport error
    {"status": "ERROR", "maintenance_maybe_enabled": "false"},   # malformed (string) marker
    {"status": "ERROR", "maintenance_maybe_enabled": 0},         # malformed (int) marker
    {"status": "UNKNOWN"},                                       # non-SUCCESS without a marker
], ids=["none", "text", "generic_error", "string_marker", "int_marker", "unknown_status"])
def test_unverifiable_enable_reply_is_reported_as_maybe_enabled(path, reply):
    """After the enable is sent, anything other than SUCCESS or an exact bool is an unknown outcome."""
    cp, spoke, fake = _build()
    fake.enable_reply = reply
    result = _run(_enable(path, cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is True
    assert fake.enables == ["agent2"]


@pytest.mark.parametrize("path", ["os", "manual"])
@pytest.mark.parametrize("exc", [ConnectionError("dropped"), asyncio.TimeoutError(),
                                 RuntimeError("boom"), OSError("socket reset")],
                         ids=["connection", "timeout", "runtime", "os_error"])
def test_exception_from_the_final_enable_is_reported_as_unknown(path, exc):
    """Any exception raised after the enable is sent is an unknown outcome, not a refusal."""
    cp, spoke, fake = _build()
    fake.enable_exc = exc
    result = _run(_enable(path, cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is True
    assert fake.enables == ["agent2"]


@pytest.mark.parametrize("path", ["os", "manual"])
@pytest.mark.parametrize("flag", [False, True])
def test_exact_bool_marker_from_the_enable_is_preserved(path, flag):
    """An exact False (known pre-dispatch refusal) or True (post-dispatch) is kept as the agent sent it."""
    reply = {"status": "ERROR", "maintenance_maybe_enabled": flag, "message": "refused by SDK"}
    cp, spoke, fake = _build()
    fake.enable_reply = reply
    assert _run(_enable(path, cp, spoke, "agent2", "pve2")) == reply


@pytest.mark.parametrize("ref", ["agent-gone", "agent-disconnected-old"])
def test_manual_enable_with_unknown_source_reference_is_refused_before_routing(ref):
    """A source agent that is not connected refuses the enable, even when the target's owner is present."""
    cp, spoke, fake = _build()
    result = _run(spoke.handle_command("SPOKE_RELAY", {
        "target_agent_id": ref, "command": "PXMX_NODE_MAINTENANCE",
        "data": {"node": "pve2", "enable": True}}))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []
    assert fake.sent == []  # refused before any agent is contacted, so no cluster context is reused


def test_enable_without_a_control_plane_is_refused_with_explicit_false_on_both_paths():
    """With no control plane the guard refuses with an explicit False and sends nothing."""
    spoke = ProxmoxSpoke("pxmx-spoke", {}, control_plane=None)
    manual = _run(spoke._forward_maintenance_enable(
        "agent2", "PXMX_NODE_MAINTENANCE", {"node": "pve2", "enable": True}))
    os_path = _run(spoke._forward_agent_command("agent2", "OS_MAINTENANCE", {"action": "enable"}))
    for result in (manual, os_path):
        assert result["status"] == "ERROR"
        assert result["maintenance_maybe_enabled"] is False


def _active_pending_statuses(**target_overrides):
    """Peer agent1 is clear; target agent2 is already in HA maintenance with pending ownership intent."""
    target = _status("pve2", maintenance=True, maintenance_intent_pending=True, **target_overrides)
    return {"agent1": _status("pve1"), "agent2": target}


def test_idle_active_target_manual_reenable_is_forwarded_under_fresh_v2_proof():
    """A manual re-enable of an idle, v2-proven target already in maintenance is idempotent and forwards to agent2 only."""
    cp, spoke, fake = _build(statuses=_active_pending_statuses())
    result = _run(_enable("manual", cp, spoke, "agent2", "pve2"))
    assert result["status"] == "SUCCESS"
    assert fake.enables == ["agent2"]


@pytest.mark.parametrize("pending", [False, None, 0, "true", "missing"],
                         ids=["false", "none", "zero", "string_true", "missing"])
def test_manual_reenable_of_active_target_without_tracked_pending_is_refused(pending):
    """Active own maintenance whose pending ownership is not exactly True is untracked and is never adopted."""
    statuses = _active_pending_statuses()
    if pending == "missing":
        del statuses["agent2"]["maintenance_intent_pending"]
    else:
        statuses["agent2"]["maintenance_intent_pending"] = pending
    cp, spoke, fake = _build(statuses=statuses)
    result = _run(_enable("manual", cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


def test_os_enable_of_the_same_active_target_is_refused():
    """The idempotent exception is manual-only: an OS enable of the same active, pending target is refused with no enables."""
    cp, spoke, fake = _build(statuses=_active_pending_statuses())
    result = _run(_enable("os", cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


@pytest.mark.parametrize("unsafe", [
    {"maintenance": True, "maintenance_intent_pending": True},
    {"maintenance_intent_pending": True},
    {"busy": True},
    {"draining": True},
    {"maintenance_safety_v2": False},
], ids=["in_maintenance", "pending", "busy", "draining", "v2_marker_false"])
def test_manual_reenable_is_refused_when_another_member_is_unsafe(unsafe):
    """The idempotent exception never relaxes the other members: any unsafe peer refuses the target's re-enable."""
    statuses = _active_pending_statuses()
    statuses["agent1"] = _status("pve1", **unsafe)
    cp, spoke, fake = _build(statuses=statuses)
    result = _run(_enable("manual", cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []


@pytest.mark.parametrize("unsafe", [
    {"busy": True},
    {"draining": True},
    {"maintenance_safety_v2": False},
], ids=["busy", "draining", "v2_marker_false"])
def test_manual_reenable_is_refused_when_the_target_itself_is_unsafe(unsafe):
    """The target's own busy, draining or unproven state also refuses its idempotent manual re-enable."""
    cp, spoke, fake = _build(statuses=_active_pending_statuses(**unsafe))
    result = _run(_enable("manual", cp, spoke, "agent2", "pve2"))
    assert result["status"] == "ERROR"
    assert result["maintenance_maybe_enabled"] is False
    assert fake.enables == []

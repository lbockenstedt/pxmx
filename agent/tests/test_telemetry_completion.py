"""Telemetry wakeups: a finished OS or maintenance command ends the telemetry loop's idle wait early."""
import asyncio
import importlib.util
import os
import sys
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")
SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_tc")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_tc"] = _pkg
_spec = importlib.util.spec_from_file_location(
    "pxmx_agent_src_tc.agent", SRC / "agent.py", submodule_search_locations=[str(SRC)])
agent = importlib.util.module_from_spec(_spec)
sys.modules["pxmx_agent_src_tc.agent"] = agent
_spec.loader.exec_module(agent)


def _new_agent():
    """A ProxmoxAgent with only the wakeup event set up; no sockets, no loops."""
    a = agent.ProxmoxAgent.__new__(agent.ProxmoxAgent)
    a._telemetry_wakeup = asyncio.Event()
    return a


def test_wakeup_ends_a_pending_scheduled_wait_early():
    """A completion that sets the event ends a 60 s idle wait at once (the outer bound is 5 s)."""
    async def scenario():
        a = _new_agent()
        task = asyncio.ensure_future(a._wait_for_telemetry_tick(60))
        await asyncio.sleep(0)  # let the wait start
        a._telemetry_wakeup.set()
        await asyncio.wait_for(task, timeout=5)
    asyncio.run(scenario())


def test_timeout_is_the_normal_tick_and_leaves_the_wakeup_unset():
    """A timeout returns normally after the interval, so the periodic cadence is unchanged."""
    async def scenario():
        a = _new_agent()
        started = time.monotonic()
        result = await a._wait_for_telemetry_tick(0.05)
        return result, time.monotonic() - started, a._telemetry_wakeup.is_set()
    result, elapsed, is_set = asyncio.run(scenario())
    assert result is None and elapsed >= 0.04 and not is_set


def test_cancellation_propagates_out_of_the_wait():
    """Cancelling the loop must raise CancelledError, not be swallowed as a timeout."""
    async def scenario():
        a = _new_agent()
        task = asyncio.ensure_future(a._wait_for_telemetry_tick(60))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def test_wake_set_for_the_six_completion_commands_only():
    """Exactly the OS and maintenance completion commands wake telemetry; reads do not."""
    assert agent._TELEMETRY_WAKE_CMDS == {
        "OS_UPDATE_APPLY", "OS_UPDATE_APPLY_PACKAGES", "OS_MAINTENANCE",
        "PXMX_NODE_MAINTENANCE", "PXMX_NODE_REBOOT", "OS_REBOOT"}
    assert "PXMX_GET_IDENTITY" not in agent._TELEMETRY_WAKE_CMDS


class _FakeSocket:
    """A websocket whose send records the frame and can be made to fail."""

    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send(self, frame):
        if self.fail:
            raise ConnectionError("socket closed")
        self.sent.append(frame)


MUTATION_CMDS = sorted(agent._TELEMETRY_WAKE_CMDS)
ORDINARY_CMDS = ["GET_VM_LIST", "GET_NODE_STATS", "PXMX_GET_IDENTITY", "OS_UPDATE_CHECK"]


@pytest.mark.parametrize("cmd", MUTATION_CMDS)
def test_real_reply_path_wakes_telemetry_for_each_completion_command(cmd):
    """The same helper the dispatch calls sends the reply, and then wakes the telemetry loop."""
    async def scenario():
        a = _new_agent()
        ws = _FakeSocket()
        await a._send_command_reply(ws, cmd, b"frame")
        return ws.sent, a._telemetry_wakeup.is_set()
    sent, woke = asyncio.run(scenario())
    assert sent == [b"frame"] and woke is True


@pytest.mark.parametrize("cmd", ORDINARY_CMDS)
def test_ordinary_and_check_replies_do_not_wake_telemetry(cmd):
    """Reads and update checks leave the telemetry schedule alone."""
    async def scenario():
        a = _new_agent()
        await a._send_command_reply(_FakeSocket(), cmd, b"frame")
        return a._telemetry_wakeup.is_set()
    assert asyncio.run(scenario()) is False


def test_failed_send_still_wakes_telemetry_for_a_completed_mutation():
    """The command ran even if its reply cannot be sent, so the failure still propagates and the wake still happens."""
    async def scenario():
        a = _new_agent()
        with pytest.raises(ConnectionError):
            await a._send_command_reply(_FakeSocket(fail=True), "OS_REBOOT", b"frame")
        return a._telemetry_wakeup.is_set()
    assert asyncio.run(scenario()) is True


def test_dispatch_sends_every_reply_through_the_wake_helper():
    """Wiring guard: the command reply in the dispatch goes through _send_command_reply, not a bare send."""
    src = (SRC / "agent.py").read_text()
    assert "await self._send_command_reply(websocket, cmd_type, encode_frame(self.signer, resp))" in src
    assert "await websocket.send(encode_frame(self.signer, resp))" not in src


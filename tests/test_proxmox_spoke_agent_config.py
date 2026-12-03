"""Tests for ProxmoxSpoke.handle_command SET_AGENT_CONFIG deep-merge.

The hub's Remote USB push intentionally sends only runtime keys, so
SET_AGENT_CONFIG must deep-merge into the existing per-agent config rather
than replacing it wholesale.  These tests seed an existing config with
unrelated nested keys, send a partial SET_AGENT_CONFIG, and assert the
cache and relayed UPDATE_CONFIG preserve old sibling keys while the
incoming value replaces the target leaf.
"""
import os
import sys
from pathlib import Path

_PXMX = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PXMX / "src"))
sys.path.insert(0, os.environ.get("LM_CORE_SRC") or str(_PXMX.parent / "lm" / "core" / "src"))

import asyncio  # noqa: E402

from proxmox_spoke import ProxmoxSpoke  # noqa: E402


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _FakeCP:
    def __init__(self, agents, response):
        self.connected_agents = agents
        self._response = response
        self.last = None

    async def send_to_agent(self, cmd, data, agent_id=None, timeout=15.0):
        self.last = {"cmd": cmd, "agent_id": agent_id, "data": dict(data)}
        return self._response


def test_set_agent_config_deep_merges_partial_update():
    """Partial config update preserves existing sibling keys."""
    cp = _FakeCP(
        {"a-1": {"nodes": ["edge01"], "cluster_name": "c"}},
        {"payload": {"data": {"status": "SUCCESS", "message": "ok"}}})
    sp = ProxmoxSpoke("px-1", {}, control_plane=cp)

    # Seed an existing config with unrelated nested keys.
    sp.agent_configs["a-1"] = {
        "host": "px-host.example.com",
        "port": 8006,
        "user": "root@pam",
        "auth": {"mode": "token"},
        "nested": {
            "a": 1,
            "b": 2,
            "deep": {"x": "keep"},
        },
    }

    # Send a partial config that only updates some keys.
    _run(sp.handle_command("SET_AGENT_CONFIG", {
        "agent_id": "a-1",
        "config": {
            "auth": {"mode": "mtls"},
            "nested": {"b": 99, "c": 3},
        },
    }))

    # The cache should have the merged result.
    merged = sp.agent_configs["a-1"]
    assert merged["host"] == "px-host.example.com"          # preserved
    assert merged["port"] == 8006                            # preserved
    assert merged["user"] == "root@pam"                      # preserved
    assert merged["auth"]["mode"] == "mtls"                  # replaced
    assert merged["nested"]["a"] == 1                        # preserved
    assert merged["nested"]["b"] == 99                       # replaced
    assert merged["nested"]["c"] == 3                        # added
    assert merged["nested"]["deep"]["x"] == "keep"           # preserved

    # The relayed UPDATE_CONFIG to the agent should carry the full merged config.
    assert cp.last is not None
    assert cp.last["cmd"] == "UPDATE_CONFIG"
    assert cp.last["agent_id"] == "a-1"
    assert cp.last["data"]["host"] == "px-host.example.com"
    assert cp.last["data"]["auth"]["mode"] == "mtls"
    assert cp.last["data"]["nested"]["b"] == 99


def test_set_agent_config_first_write_uses_config_as_is():
    """When there is no prior config, the full config is stored."""
    cp = _FakeCP(
        {"a-1": {"nodes": ["edge01"], "cluster_name": "c"}},
        {"payload": {"data": {"status": "SUCCESS", "message": "ok"}}})
    sp = ProxmoxSpoke("px-1", {}, control_plane=cp)

    _run(sp.handle_command("SET_AGENT_CONFIG", {
        "agent_id": "a-1",
        "config": {"host": "px.example.com", "port": 8006},
    }))

    assert sp.agent_configs["a-1"]["host"] == "px.example.com"
    assert sp.agent_configs["a-1"]["port"] == 8006


def test_set_agent_config_rejects_malformed_first_usb_revision():
    """Validate USB revisions before caching the first agent config."""
    for revision in (True, -1, "5"):
        cp = _FakeCP(
            {"a-1": {"nodes": ["edge01"], "cluster_name": "c"}},
            {"payload": {"data": {"status": "SUCCESS", "message": "ok"}}})
        sp = ProxmoxSpoke("px-1", {}, control_plane=cp)

        result = _run(sp.handle_command("SET_AGENT_CONFIG", {
            "agent_id": "a-1",
            "config": {"remote_usb_revision": revision, "remote_usb": {"exporter": {}}},
        }))

        assert result["status"] == "ERROR"
        assert "a-1" not in sp.agent_configs
        assert cp.last is None


def test_set_agent_config_no_control_plane_still_merges():
    """Even without a control plane, the cache is deep-merged."""
    sp = ProxmoxSpoke("px-1", {}, control_plane=None)
    sp.agent_configs["a-1"] = {"host": "old.example.com", "port": 8006}

    res = _run(sp.handle_command("SET_AGENT_CONFIG", {
        "agent_id": "a-1",
        "config": {"port": 9000},
    }))
    assert res == {"status": "ERROR", "message": "Agent not connected"}
    # Cache should still be merged.
    assert sp.agent_configs["a-1"]["host"] == "old.example.com"
    assert sp.agent_configs["a-1"]["port"] == 9000


def test_set_agent_config_ignores_stale_remote_usb_revision():
    """A delayed old USB config cannot replace the persisted newer pairing."""
    cp = _FakeCP(
        {"a-1": {"nodes": ["edge01"], "cluster_name": "c"}},
        {"payload": {"data": {"status": "SUCCESS", "message": "ok"}}})
    sp = ProxmoxSpoke("px-1", {}, control_plane=cp)
    sp.agent_configs["a-1"] = {
        "host": "px-host.example.com",
        "remote_usb_revision": 5,
        "remote_usb": {"exporter": {"enabled": False, "allowed_clients": []}},
    }

    _run(sp.handle_command("SET_AGENT_CONFIG", {
        "agent_id": "a-1",
        "config": {
            "host": "px-new.example.com",
            "remote_usb_revision": 4,
            "remote_usb": {"exporter": {"enabled": True, "allowed_clients": ["172.16.4.20"]}},
        },
    }))

    merged = sp.agent_configs["a-1"]
    assert merged["host"] == "px-new.example.com"
    assert merged["remote_usb_revision"] == 5
    assert merged["remote_usb"]["exporter"] == {
        "enabled": False, "allowed_clients": [],
    }
    assert cp.last["data"]["remote_usb_revision"] == 5


def test_set_agent_config_missing_agent_id_errors():
    """Missing agent_id returns an error."""
    cp = _FakeCP({"a-1": {}}, None)
    sp = ProxmoxSpoke("px-1", {}, control_plane=cp)
    res = _run(sp.handle_command("SET_AGENT_CONFIG", {"config": {"host": "x"}}))
    assert res["status"] == "ERROR"
    assert "Missing agent_id" in res["message"]


def test_set_agent_config_requires_an_object():
    """Malformed config payloads fail explicitly instead of breaking the merge."""
    sp = ProxmoxSpoke("px-1", {}, control_plane=None)
    res = _run(sp.handle_command("SET_AGENT_CONFIG", {
        "agent_id": "a-1",
        "config": ["not", "an", "object"],
    }))
    assert res == {"status": "ERROR", "message": "config must be an object"}
    assert "a-1" not in sp.agent_configs

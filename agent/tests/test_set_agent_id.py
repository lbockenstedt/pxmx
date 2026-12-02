"""ProxmoxAgent._apply_assigned_agent_id — the hub's SET_AGENT_ID rename.

Loaded like test_onboarding_psk_env_field.py (synthetic parent package); the
method is bound to a stub and .env is redirected to a tmp_path.
"""
import asyncio
import os
import sys
import types
import importlib.util
from pathlib import Path

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")

SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_setid")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_setid"] = _pkg
_spec = importlib.util.spec_from_file_location(
    "pxmx_agent_src_setid.agent", SRC / "agent.py",
    submodule_search_locations=[str(SRC)])
_agent_mod = importlib.util.module_from_spec(_spec)
sys.modules["pxmx_agent_src_setid.agent"] = _agent_mod
_spec.loader.exec_module(_agent_mod)
ProxmoxAgent = _agent_mod.ProxmoxAgent


class _WS:
    closed = False

    async def close(self):
        self.closed = True


class _Stub:
    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setattr(_agent_mod, "__file__", str(tmp_path / "src" / "agent.py"))
        self.agent_id = "pxmx"
        self.install_uuid = "uuid-mine"
        for n in ("_apply_assigned_agent_id", "_env_upsert", "_env_get", "_env_path"):
            setattr(self, n, getattr(ProxmoxAgent, n).__get__(self))


def _run(stub, data):
    async def go():
        ws = _WS()
        res = stub._apply_assigned_agent_id(data, ws)
        await asyncio.sleep(1.2)
        return res, ws
    return asyncio.run(go())


def test_assigns_persists_and_closes_socket(tmp_path, monkeypatch):
    stub = _Stub(tmp_path, monkeypatch)
    res, ws = _run(stub, {"agent_id": "LRB-PXMX", "install_uuid": "uuid-mine"})
    assert res["status"] == "SUCCESS"
    assert stub.agent_id == "LRB-PXMX"
    assert "AGENT_ID_ASSIGNED=LRB-PXMX" in (tmp_path / ".env").read_text()
    assert ws.closed


def test_refuses_other_install_uuid(tmp_path, monkeypatch):
    stub = _Stub(tmp_path, monkeypatch)
    res, ws = _run(stub, {"agent_id": "LRB-PXMX", "install_uuid": "uuid-other"})
    assert res["status"] == "ERROR"
    assert stub.agent_id == "pxmx" and not ws.closed
    assert not (tmp_path / ".env").exists()


def test_refuses_malformed_id(tmp_path, monkeypatch):
    stub = _Stub(tmp_path, monkeypatch)
    for bad in ("", "a b", "-x", "x;rm", "a" * 64):
        res, _ = _run(stub, {"agent_id": bad, "install_uuid": "uuid-mine"})
        assert res["status"] == "ERROR", bad
    assert stub.agent_id == "pxmx"


def test_cloned_env_drops_the_assigned_id(tmp_path, monkeypatch):
    stub = _Stub(tmp_path, monkeypatch)
    (tmp_path / ".env").write_text(
        "INSTALL_UUID=old\nINSTALL_UUID_MACHINE=fp-origin\nAGENT_ID_ASSIGNED=LRB-PXMX\n")
    stub._machine_fingerprint = lambda: "fp-clone"
    stub._ensure_install_uuid = ProxmoxAgent._ensure_install_uuid.__get__(stub)
    new = stub._ensure_install_uuid()
    assert new and new != "old"
    assert not stub._env_get("AGENT_ID_ASSIGNED")


def test_missing_install_uuid_is_refused(tmp_path, monkeypatch):
    stub = _Stub(tmp_path, monkeypatch)
    res, ws = _run(stub, {"agent_id": "LRB-PXMX"})
    assert res["status"] == "ERROR" and not ws.closed

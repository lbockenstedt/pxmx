"""Reclone of a T1/T3 (PCI passthrough) sim VM: it has no USB bus, so it is
recloned onto the same hostpci controller, which is held while in flight."""
import asyncio
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")

SRC = Path(__file__).resolve().parent.parent / "src"

_pkg = types.ModuleType("pxmx_agent_src_rpci")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_rpci"] = _pkg


def _load(modname, fname):
    spec = importlib.util.spec_from_file_location(
        f"pxmx_agent_src_rpci.{modname}", SRC / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"pxmx_agent_src_rpci.{modname}"] = mod
    spec.loader.exec_module(mod)
    return mod


_load("usb_state_store", "usb_state_store.py")
_load("usb_quarantine", "usb_quarantine.py")
_load("usb_resource_gate", "usb_resource_gate.py")
# Stub the relative remote_usb import used by usb_provision's guards: no bound
# buses, and bus 1-2 is export-intended only while the SAME agent has the flag.
_remote = types.ModuleType("pxmx_agent_src_rpci.remote_usb")


def _bound_busids():
    """Stub: no USB/IP bindings exist on this test host."""
    return set()


def _export_intent_busids(agent):
    """Stub: bus 1-2 is export-intended only when the agent's flag is set."""
    return {"1-2"} if getattr(agent, "usb_export_intent", False) else set()


_remote._bound_busids = _bound_busids
_remote.export_intent_busids = _export_intent_busids
sys.modules["pxmx_agent_src_rpci.remote_usb"] = _remote
_prov = _load("usb_provision", "usb_provision.py")

_pve = types.ModuleType("pxmx_agent_src_rpci.pve_cmds")


class PveError(Exception):
    pass


_pve.PveError = PveError
sys.modules["pxmx_agent_src_rpci.pve_cmds"] = _pve
_load("cs_guard", "cs_guard.py")
_cs = _load("cs_sim", "cs_sim.py")

VID = 90003
PCI = "0000:05:00.0"


class _Agent:
    def __init__(self):
        self.config = {"client_simulation": {}}
        self._cs_seen_cmds = {}

    async def send_cs_event(self, kind, data):
        pass


def _setup(monkeypatch, cfg):
    calls = {"set": [], "assign": [], "held_during_destroy": None, "finish": []}

    async def _finish(agent, vid, name, state, **kw):
        calls["finish"].append((vid, name, state, kw))
        return True

    async def _destroy(agent, vid, **kw):
        calls["held_during_destroy"] = dict(_prov._pci_reclone_hold)
        return {"ok": True, "orphaned": False, "bus": None, "kind": "qemu"}

    async def _qm_config(vid):
        return cfg

    async def _qm_set(vid, *args, **kw):
        calls["set"].append(args)

    async def _noop(*a, **kw):
        return True

    async def _resolve(configured):
        return 101

    monkeypatch.setattr(_prov, "_resolve_template_vmid", _resolve)
    monkeypatch.setattr(_prov, "finish_clone", _finish)
    monkeypatch.setattr(_prov, "bus_for_vmid", lambda vid: None)
    monkeypatch.setattr(_prov, "load_usb_state", lambda: {"vmid_to_image": {}})
    monkeypatch.setattr(_prov, "set_assignment", lambda *a: calls["assign"].append(a))
    monkeypatch.setattr(_prov, "remove_orphan_vm", lambda *a: None)
    monkeypatch.setattr(_prov, "mark_recloning", lambda *a: None)
    monkeypatch.setattr(_prov, "_vm_name", lambda vid: "kmcintyre")
    monkeypatch.setattr(_prov, "_hostname_stamp_script", lambda n: "true")
    monkeypatch.setattr(_cs, "_usb_cfg", lambda agent: {"image1_template_id": 100})
    monkeypatch.setattr(_cs, "destroy_vm", _destroy)
    monkeypatch.setattr(_cs.os.path, "isdir", lambda p: False)  # no USB bus present
    monkeypatch.setattr(_pve, "qm_config", _qm_config, raising=False)
    monkeypatch.setattr(_pve, "qm_set", _qm_set, raising=False)
    for fn in ("qm_clone", "qm_start", "qm_agent_ping", "qm_guest_exec_shell"):
        monkeypatch.setattr(_pve, fn, _noop, raising=False)
    return calls


def _core():
    return asyncio.new_event_loop().run_until_complete(
        _cs._reclone_vm_core(_Agent(), VID, None, prot=set(), emit_progress=False))


def test_pci_vm_is_recloned_onto_the_same_controller(monkeypatch):
    calls = _setup(monkeypatch, {"hostpci0": f"{PCI},pcie=1", "name": "kmcintyre"})
    r = _core()
    assert r["ok"] is True and r["bus"] == PCI
    assert ("-hostpci0", f"{PCI},pcie=1") in calls["set"]
    assert not any(a and a[0] == "-usb0" for a in calls["set"])
    assert calls["assign"] == []  # T1/T3 VMs keep no bus assignment
    # ...but get the same post-clone finish as auto-provision (no USB phy).
    assert calls["finish"] == [(VID, "kmcintyre", None,
                                {"bus": None, "image_num": 1, "dtype": ""})]


def test_pci_controller_is_held_during_reclone_then_released(monkeypatch):
    calls = _setup(monkeypatch, {"hostpci0": f"{PCI},pcie=1"})
    _core()
    assert calls["held_during_destroy"] == {"05:00.0": VID}
    assert _prov._pci_reclone_hold == {}


def test_vm_with_neither_usb_nor_pci_still_fails_untouched(monkeypatch):
    calls = _setup(monkeypatch, {"name": "x"})
    r = _core()
    assert r["ok"] is False and "no present USB bus or PCI passthrough" in r["error"]
    assert calls["held_during_destroy"] is None


def test_exported_usb_vm_cannot_be_recloned(monkeypatch):
    """A local reclone must not reclaim a bus already owned by USB/IP."""
    from unittest.mock import AsyncMock
    calls = _setup(monkeypatch, {"usb0": "host=1-2"})
    monkeypatch.setattr(_cs.os.path, "isdir", lambda p: True)
    monkeypatch.setattr(
        _prov, "_require_local_usb",
        AsyncMock(side_effect=RuntimeError("USB bus 1-2 is exported through USB/IP")))
    result = _core()
    assert result["ok"] is False
    assert "exported" in result["error"]
    assert calls["held_during_destroy"] is None
    assert calls["set"] == []


def test_held_controller_is_not_offered_to_the_provisioner(monkeypatch):
    async def _vmids():
        return []
    monkeypatch.setattr(_pve, "list_all_vmids", _vmids, raising=False)
    _prov.hold_pci_for_reclone(PCI, VID)
    try:
        used = asyncio.new_event_loop().run_until_complete(_prov._pci_addrs_in_use(None))
    finally:
        _prov.release_pci_hold(PCI)
    assert "05:00.0" in used


USB_BUS = "1-2"


@pytest.mark.parametrize("phase", [
    "not_enabled", "already_enabled", "during_template", "during_clone", "after_usb0"])
def test_usb_reclone_respects_export_intent_enabled_at_each_phase(monkeypatch, phase):
    """A USB reclone must stop once export intent appears on its own agent.

    The intent flag is flipped at one phase per case; the real
    ``_require_local_usb`` reads it from the agent passed to
    ``_reclone_vm_core``. Expected protection: ``already_enabled`` refuses
    before anything runs; ``during_template`` is caught by the fresh guard
    before destroy; ``during_clone`` and ``after_usb0`` skip -usb0/start.
    ``not_enabled`` is the control: the same path succeeds."""
    calls = _setup(monkeypatch, {"usb0": f"host={USB_BUS}"})
    monkeypatch.setattr(_cs.os.path, "isdir", lambda p: True)
    agent = _Agent()
    agent.usb_export_intent = phase == "already_enabled"

    async def resolve(configured):
        """Template resolution; the export may begin here."""
        if phase == "during_template":
            agent.usb_export_intent = True
        return 101

    async def clone(*args, **kwargs):
        """Template clone; the export may begin here."""
        if phase == "during_clone":
            agent.usb_export_intent = True

    async def qm_set(vid, *args, **kwargs):
        """Record qm_set calls; the export may begin right after -usb0."""
        calls["set"].append(args)
        if phase == "after_usb0" and args and args[0] == "-usb0":
            agent.usb_export_intent = True

    destroy = AsyncMock(return_value={"ok": True, "orphaned": False,
                                      "bus": None, "kind": "qemu"})
    clone_mock = AsyncMock(side_effect=clone)
    start = AsyncMock()
    monkeypatch.setattr(_prov, "_resolve_template_vmid", resolve)
    monkeypatch.setattr(_cs, "destroy_vm", destroy)
    monkeypatch.setattr(_pve, "qm_clone", clone_mock, raising=False)
    monkeypatch.setattr(_pve, "qm_start", start, raising=False)
    monkeypatch.setattr(_pve, "qm_set", qm_set, raising=False)

    result = asyncio.run(_cs._reclone_vm_core(
        agent, VID, None, prot=set(), emit_progress=False))

    if phase == "not_enabled":
        assert result["ok"] is True and result["bus"] == USB_BUS
        start.assert_awaited_once()
        return
    assert result["ok"] is False
    assert "exported through USB/IP" in result["error"]
    usb0_set = any(a and a[0] == "-usb0" for a in calls["set"])
    assert usb0_set is (phase == "after_usb0")  # only the late export lets -usb0 through
    start.assert_not_awaited()
    if phase in ("already_enabled", "during_template"):
        destroy.assert_not_awaited()  # fresh guard stops before destruction
        clone_mock.assert_not_awaited()
    else:
        destroy.assert_awaited_once()  # the VM was destroyed before the export began
        clone_mock.assert_awaited_once()

"""The shared post-clone finish (``usb_provision.finish_clone``) that USB
auto-provision, T1/T3 PCI auto-provision and reclone all run: settle-reboot
queued, hostname stamped, sim_phy for USB only, reboot, update.sh, and a
post-prov retry entry when the guest doesn't come back."""
import asyncio
import importlib.util
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")

SRC = Path(__file__).resolve().parent.parent / "src"

_pkg = types.ModuleType("pxmx_agent_src_fc")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_fc"] = _pkg


def _load(modname, fname):
    spec = importlib.util.spec_from_file_location(
        f"pxmx_agent_src_fc.{modname}", SRC / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"pxmx_agent_src_fc.{modname}"] = mod
    spec.loader.exec_module(mod)
    return mod


_load("usb_state_store", "usb_state_store.py")
_load("usb_quarantine", "usb_quarantine.py")
_load("usb_resource_gate", "usb_resource_gate.py")
_prov = _load("usb_provision", "usb_provision.py")

_cg = types.ModuleType("pxmx_agent_src_fc.cs_guard")
_cg.resolve_protected_vmids = lambda client_sim: set()
sys.modules["pxmx_agent_src_fc.cs_guard"] = _cg


class _Pve:
    def __init__(self, comes_back=True, usb_bus="3-1.2"):
        self.shell = []
        self.exec = []
        self.comes_back = comes_back
        self.rebooted = False
        # The live host bus the VM's usb0 passes through (None = no USB device).
        self.usb_bus = usb_bus

    async def qm_agent_ping(self, vmid, **kw):
        return not self.rebooted or self.comes_back

    async def qm_guest_exec_shell(self, vmid, script, **kw):
        self.shell.append(script)
        return True

    async def qm_guest_exec(self, vmid, *cmd, **kw):
        self.exec.append(cmd)
        self.rebooted = True

    async def qm_config(self, vmid):
        """Return a realistic config: usb0 carries the VM's current host bus."""
        cfg = {"name": "x"}
        if self.usb_bus:
            cfg["usb0"] = f"host={self.usb_bus},usb3=1"
        return cfg

    async def vm_action_any(self, vmid, action, **kw):
        self.exec.append(("vm_action_any", action))


# Host buses the fake USB/IP guard reports as exported (set per test).
_EXPORTED = set()


async def _fake_require_local_usb(bus, agent):
    """Stand-in for the USB/IP export guard so tests never read host /sys."""
    if bus in _EXPORTED:
        raise RuntimeError(f"USB bus {bus} is exported through USB/IP")


@pytest.fixture(autouse=True)
def _fake_usb_guard(monkeypatch):
    """Keep the real writer; replace only the hardware-backed local-USB check."""
    _EXPORTED.clear()
    monkeypatch.setattr(_prov, "_require_local_usb", _fake_require_local_usb)
    yield
    _EXPORTED.clear()


class _Clock:
    """time.time() that jumps 60s per call so the 300s comeback wait ends fast."""
    def __init__(self):
        self.t = 1_000_000.0

    def time(self):
        self.t += 60
        return self.t


class _Agent:
    config = {"client_simulation": {}}


def _run(monkeypatch, pve, *, flow=None, **kw):
    async def _sleep(_s):
        return None
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)
    monkeypatch.setattr(_prov.asyncio, "sleep", _sleep)
    monkeypatch.setattr(_prov, "time", _Clock())
    monkeypatch.setattr(_prov, "remove_orphan_vm", lambda v: None)
    monkeypatch.setattr(_prov, "_hostname_stamp_script", lambda n: f"stamp {n}")
    state = {}
    came_back = asyncio.new_event_loop().run_until_complete(
        flow(_Agent(), state) if flow else
        _prov.finish_clone(_Agent(), 90003, "kmcintyre", state, **kw))
    return state, came_back


def test_pci_clone_gets_the_full_usb_style_finish(monkeypatch):
    pve = _Pve()
    state, came_back = _run(monkeypatch, pve)
    assert came_back is True
    assert pve.shell[0] == "stamp kmcintyre"
    assert not any("sim_phy" in s for s in pve.shell)       # no USB dongle
    assert ("reboot",) in pve.exec
    assert pve.shell[-1] == "bash /usr/local/scripts/update.sh"
    assert state["post_prov_reboot"]["90003"]["bus"] is None
    assert "post_prov_retry" not in state


@pytest.mark.parametrize("dtype,phy", [
    ("wired", "ethernet"), ("wireless", "wireless"), ("ethernet", "ethernet"),
])
def test_usb_clone_writes_sim_phy(monkeypatch, dtype, phy):
    """Every certified network tag reaches the guest in the client enum."""
    pve = _Pve()
    state, ok = _run(monkeypatch, pve, bus="3-1.2", image_num=2, dtype=dtype)
    assert ok
    assert any(f"v='sim_phy={phy}'" in s for s in pve.shell)
    assert state["post_prov_reboot"]["90003"]["bus"] == "3-1.2"
    assert state["post_prov_reboot"]["90003"]["image_num"] == 2


@pytest.mark.parametrize("result", [False, None])
def test_failed_phy_acknowledgement_is_retried_and_not_reported_complete(monkeypatch, result):
    """Guest-agent success alone is not proof the USB flag was written."""
    pve = _Pve()

    async def write(vmid, script, **kw):
        """Only the transport hint fails; hostname and guest reboot are healthy."""
        pve.shell.append(script)
        return result if "sim_phy=" in script else True

    pve.qm_guest_exec_shell = write
    state, ok = _run(monkeypatch, pve, bus="3-1.2", dtype="wired")
    assert not ok
    assert len([s for s in pve.shell if "sim_phy=" in s]) == 3
    assert state["post_prov_retry"]["90003"]["device_type"] == "wired"


def test_unsupported_usb_type_is_never_interpolated(monkeypatch):
    """A device-table value cannot inject a guest shell command."""
    pve = _Pve()
    _, ok = _run(monkeypatch, pve, dtype="wired'; touch /tmp/injected; #")
    assert not ok
    assert not any("injected" in s or "sim_phy=" in s for s in pve.shell)


@pytest.mark.parametrize("dtype,phy", [("wired", "ethernet"), ("wireless", "wireless")])
def test_usb_table_scan_assignment_clone_and_guest_flag(monkeypatch, tmp_path, dtype, phy):
    """Run the real USB-table→scan→assign→finish flow with fake PVE hardware."""
    pve = _Pve()
    payload = {"vidpids": [{"vidpid": "abcd:0123", "type": dtype, "label": "test adapter"}]}
    assignments = []
    actions = []
    monkeypatch.setattr(_prov, "set_assignment", lambda *args: assignments.append(args))
    monkeypatch.setattr(_prov, "_vm_name", lambda _vmid: "test-client")
    listdir, isdir = os.listdir, os.path.isdir
    monkeypatch.setattr(os, "listdir", lambda p: ["3-1.2"] if p == "/sys/bus/usb/devices" else listdir(p))
    monkeypatch.setattr(os.path, "isdir", lambda p: True if str(p) == "/sys/bus/usb/devices/3-1.2" else isdir(p))
    monkeypatch.setattr(_prov, "_read_sysfs", lambda p: {
        "idVendor": "abcd", "idProduct": "0123", "product": "test adapter",
    }.get(os.path.basename(p), ""))

    async def local_usb(bus, agent):
        """Only fake local USB exists in this test."""
        assert bus == "3-1.2"

    async def action(*args, **kw):
        """Record clone/set/start calls instead of touching a hypervisor."""
        actions.append(args)

    async def flow(agent, state):
        """Carry the real classified discovery result through normal provisioning."""
        agent.config = {"client_simulation": {"usb_config": payload}}
        found = _prov.scan_present_dongles(
            _prov._dongle_vidpids(agent), _prov._certified_types(agent))
        assert found["3-1.2"]["type"] == dtype
        await _prov._clone_and_provision(
            agent, 90003, "3-1.2", found["3-1.2"], 90000, 2, state)
        return True

    monkeypatch.setattr(_prov, "_require_local_usb", local_usb)
    pve.qm_clone = pve.qm_set = pve.qm_start = action
    state, _ = _run(monkeypatch, pve, flow=flow)
    assert assignments == [(90003, "3-1.2", 2)]
    assert (90003, "-usb0", "host=3-1.2") in actions
    assert state["post_prov_reboot"]["90003"]["bus"] == "3-1.2"
    script = next(s for s in pve.shell if "sim_phy=" in s)
    hint = tmp_path / "usb-phy-override.conf"
    script = script.replace("/usr/local/scripts/usb-phy-override.conf", str(hint))
    subprocess.run(["bash", "-c", script], check=True)
    assert hint.read_text() == f"sim_phy={phy}\n"
    unchanged = hint.stat().st_mtime_ns
    subprocess.run(["bash", "-c", script], check=True)
    assert hint.stat().st_mtime_ns == unchanged, "identical reconciliation must not rewrite"
    hint.write_text(f"sim_phy={phy}\n\n")
    subprocess.run(["bash", "-c", script], check=True)
    assert hint.read_text() == f"sim_phy={phy}\n", "repair must remove invalid extra lines"


@pytest.mark.parametrize("ack", [True, False, None])
def test_retry_reapplies_the_flag_and_keeps_healthy_failures(monkeypatch, ack):
    """A responsive VM is not destroyed after a failed or unknown hint write."""
    pve = _Pve()
    writes = []
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.cs_sim", types.SimpleNamespace())

    async def shell(vmid, script, **kw):
        """Acknowledge the hint independently of update.sh."""
        writes.append(script)
        return ack if "sim_phy=" in script else True

    pve.qm_guest_exec_shell = shell
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)
    state = {"vmid_to_bus": {"90003": "3-1.2"}, "post_prov_retry": {
        "90003": {"bus": "3-1.2", "start_ts": 0, "last_ts": 0, "device_type": "wired"}}}
    assert asyncio.run(_prov._run_post_prov_retry_queue(_Agent(), state))
    assert "sim_phy=ethernet" in writes[0]
    assert bool(state["post_prov_retry"]) is (ack is not True)
    assert any("update.sh" in s for s in writes) is (ack is True)
    assert pve.exec == []


@pytest.mark.parametrize("skip", ["", "exported", "template", "protected", "moved", "absent"])
def test_existing_assignment_repairs_media_without_reclone(monkeypatch, skip):
    """The periodic repair verifies ownership and never reboots or replaces a VM."""
    pve = _Pve()
    agent = _Agent()
    agent.config = {"client_simulation": {"usb_config": {"vidpids": [
        {"vidpid": "abcd:0123", "type": "wired"}]}}}
    checks = []

    async def config(vmid):
        """Return a live assignment, or a separately protected template/stale bus."""
        return {"usb0": "host=3-9" if skip == "moved" else "host=3-1.2",
                "template": "1" if skip == "template" else "0"}

    async def local_usb(bus, _agent):
        """Model an export beginning after discovery but before the guest write."""
        checks.append(bus)
        if skip == "exported":
            raise RuntimeError("exported")

    pve.qm_config = config
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)
    monkeypatch.setattr(_prov, "_require_local_usb", local_usb)
    monkeypatch.setattr(_prov, "_protected_vmids",
                        lambda _a: {90003} if skip == "protected" else set())
    state = {"bus_to_vmid": {"3-1.2": 90003}, "vmid_to_bus": {"90003": "3-1.2"}}
    present = {} if skip == "absent" else {"3-1.2": {"vidpid": "abcd:0123"}}
    asyncio.run(_prov._reconcile_usb_phy_overrides(agent, state, present))
    assert len(pve.shell) == (0 if skip else 1)
    assert pve.exec == []
    if not skip:
        assert checks == ["3-1.2"]
        assert "sim_phy=ethernet" in pve.shell[0]
        agent.config["client_simulation"]["usb_config"]["vidpids"][0]["type"] = "wireless"
        asyncio.run(_prov._reconcile_usb_phy_overrides(agent, state, present))
        assert "sim_phy=wireless" in pve.shell[-1], "re-read the current USB table, not a stale scan type"


@pytest.mark.parametrize("dtype,expected", [("wired", "ethernet"), ("wireless", "wireless")])
def test_windows_guest_writer_round_trip_and_no_churn(monkeypatch, tmp_path, dtype, expected):
    """Execute the actual Windows guest script and verify its persisted flag."""
    pwsh = shutil.which("pwsh") or shutil.which("powershell")
    if not pwsh:
        pytest.skip("PowerShell is required to execute the Windows guest script")
    pve = _Pve()
    captured = []

    async def write(vmid, script, **kwargs):
        """Capture exactly the script/OS passed to the acknowledged QGA helper."""
        assert kwargs["powershell"] is True
        captured.append(script)
        return True

    pve.qm_guest_exec_shell = write
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)
    assert asyncio.run(_prov._write_usb_phy_override(
        _Agent(), 90003, dtype, cfg={"ostype": "win11"}))
    hint = tmp_path / "usb-phy-override.conf"
    script = captured[0].replace(r"C:\Scripts\usb-phy-override.conf", str(hint))
    command = [pwsh, "-NoProfile", "-NonInteractive", "-Command", script]
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    assert hint.read_text() == f"sim_phy={expected}\n"
    stamp = hint.stat().st_mtime_ns
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    assert hint.stat().st_mtime_ns == stamp
    hint.write_text(f"sim_phy={expected}\n\n")
    subprocess.run(command, check=True, capture_output=True, timeout=30)
    assert hint.read_text() == f"sim_phy={expected}\n", "repair must remove invalid extra lines"


def test_guest_not_back_is_queued_for_post_prov_retry(monkeypatch):
    pve = _Pve(comes_back=False)
    state, came_back = _run(monkeypatch, pve)
    assert came_back is False
    assert "bash /usr/local/scripts/update.sh" not in pve.shell
    assert state["post_prov_retry"]["90003"]["bus"] is None


def test_pci_settle_reboot_entry_fires(monkeypatch):
    # A T1/T3 VM has no vmid_to_bus entry; its bus=None entry must still fire.
    pve = _Pve()
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)
    state = {"vmid_to_bus": {},
             "post_prov_reboot": {"90003": {"cloned_at": 0, "reboot_at": 1,
                                            "bus": None, "image_num": 1}}}
    asyncio.new_event_loop().run_until_complete(
        _prov._run_post_prov_reboot_queue(_Agent(), state))
    assert ("reboot",) in pve.exec
    assert state["post_prov_reboot"] == {}


@pytest.mark.parametrize("case", ["moved", "exported", "unassigned"])
def test_finish_clone_skips_hint_when_bus_not_owned(monkeypatch, case):
    """finish_clone checks the VM's live usb0 bus and the local-USB guard before
    any hint write; a stale or exported bus never reaches the guest."""
    pve = _Pve(usb_bus={"moved": "3-9", "exported": "3-1.2", "unassigned": None}[case])
    if case == "exported":
        _EXPORTED.add("3-1.2")
    state, ok = _run(monkeypatch, pve, bus="3-1.2", dtype="wired")
    assert not ok
    assert not any("sim_phy=" in s for s in pve.shell)
    # The unacknowledged USB flag keeps the VM queued for retry, not destroyed.
    assert state["post_prov_retry"]["90003"]["bus"] == "3-1.2"
    assert ("vm_action_any", "destroy") not in pve.exec


def _retry_once(monkeypatch, pve, ack=True):
    """Run one post-prov retry pass for VM 90003 on bus 3-1.2; return state and writes."""
    writes = []
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.cs_sim", types.SimpleNamespace())
    monkeypatch.setitem(sys.modules, "pxmx_agent_src_fc.pve_cmds", pve)

    async def shell(vmid, script, **kw):
        """Record every guest script; only the hint write uses the ack value."""
        writes.append(script)
        return ack if "sim_phy=" in script else True

    pve.qm_guest_exec_shell = shell
    state = {"vmid_to_bus": {"90003": "3-1.2"}, "post_prov_retry": {
        "90003": {"bus": "3-1.2", "start_ts": 0, "last_ts": 0, "device_type": "wired"}}}
    asyncio.run(_prov._run_post_prov_retry_queue(_Agent(), state))
    return state, writes


@pytest.mark.parametrize("case", ["moved", "exported"])
def test_retry_skips_hint_and_keeps_entry_when_bus_not_owned(monkeypatch, case):
    """A responsive VM whose bus moved or was exported gets no hint write, no
    update.sh and no reboot; the entry stays queued (never destroyed)."""
    pve = _Pve(usb_bus="3-9" if case == "moved" else "3-1.2")
    if case == "exported":
        _EXPORTED.add("3-1.2")
    state, writes = _retry_once(monkeypatch, pve)
    assert not any("sim_phy=" in s for s in writes)
    assert not any("update.sh" in s for s in writes)
    assert pve.exec == []
    entry = state["post_prov_retry"]["90003"]
    assert entry["last_ts"] > 0, "a refused write must still back off the entry"


def test_retry_writes_hint_while_bus_still_owned(monkeypatch):
    """Current ownership, not exported: the acknowledged write clears the entry."""
    pve = _Pve(usb_bus="3-1.2")
    state, writes = _retry_once(monkeypatch, pve, ack=True)
    assert any("sim_phy=ethernet" in s for s in writes)
    assert "90003" not in state["post_prov_retry"]

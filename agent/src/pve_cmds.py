"""Async qm/pct wrappers for the unified pxmx Client-Simulation agent.

Every *mutating* operation funnels through :func:`cs_guard.assert_sim_vm` so
the agent never touches a non-sim VM or a protected container. Read-only
operations (status / list) are unguarded — they enumerate the sim range and
are harmless.

Mirrors the fast paths of ``cs/proxmox/proxmox-agent.sh`` (the ``case
"$action"`` dispatch at line ~4042), but with the execution-layer guard the
bash agent lacked, and with the batch commands (start_vms/stop_vms/
snapshot_vms) filtered to the sim range instead of the bash agent's
unfiltered ``qm list | awk 'NR>1{print $1}'``.
"""

# Standard library: async subprocesses, JSON, logging, regex and timing.
import asyncio
import json
import logging
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Coroutine, Dict, List, Optional, Set, Tuple

# Guard helpers that keep mutations limited to sim VMs.
from .cs_guard import GuardError, assert_sim_vm, is_sim_vm

# Shared agent logger.
logger = logging.getLogger("PxmxAgent")

# Subprocess timeout for fast VM commands (matches the cs bash `timeout 60`).
FAST_CMD_TIMEOUT = 60


class PveError(Exception):
    """A qm/pct invocation failed."""


class DrainInventoryError(PveError):
    """A read-only drain blocker check failed before the next guest operation."""


class MaintenanceConfigReadError(PveError):
    """A guest configuration could not be read during blocker inventory."""

    def __init__(self, owner: str, kind: str, vmid: int):
        super().__init__(f"cannot read {kind} {vmid} config for maintenance preflight")
        self.owner = owner
        self.kind = kind
        self.vmid = vmid
        self.observed_at = time.time()


async def _kill_and_reap(proc: "asyncio.subprocess.Process", *,
                         reap_timeout: float = 5.0) -> None:
    """SIGKILL ``proc`` and reap it, bounding the wait so a D-state child can't
    wedge the calling coroutine forever. SIGKILL is not delivered to a process
    in uninterruptible sleep (stuck on storage I/O / a wedged USB passthrough
    device — the failure surface of a dongle-provisioning host running ``qm
    clone`` / ``qm set -usb0``), so a bare ``await proc.wait()`` may block
    indefinitely waiting for a reap that never comes. If the reap doesn't
    settle within ``reap_timeout``, abandon the child to init — the kernel
    reaps it when it eventually leaves D-state — and let the caller raise.

    The single cleanup primitive used by every subprocess kill path (_run,
    agent._pvesh, agent._pvesh_action) so a hung clone/qm/pvesh never
    permanently stalls the provision or telemetry loop. The
    pvesh-subprocess-leak invariant: kill the child on timeout AND cancel."""
    # Kill the process first.
    proc.kill()
    # Then wait (bounded) for it to be reaped.
    try:
        await asyncio.wait_for(proc.wait(), timeout=reap_timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        # D-state child (reap timeout) or a re-entrant cancel during cleanup —
        # either way don't block cleanup; the child is abandoned to init.
        pass


async def _run(argv: List[str], *, timeout: int = FAST_CMD_TIMEOUT,
               check: bool = True, env: Optional[Dict[str, str]] = None) -> "tuple[int, bytes, bytes]":
    """Run ``argv`` as a subprocess and return ``(rc, stdout, stderr)``.

    Raises ``PveError`` on timeout (kills the proc) or, when ``check``, on a
    nonzero exit. The single async primitive every ``qm``/``pct`` wrapper builds on.

    On cancellation the child is killed+reaped before CancelledError re-raises
    (a bare wait_for orphans the qm/pct child — the leak behind fleet-wide
    pvesh slowdowns). Mirrors agent._pvesh."""
    # Start the command with stdout and stderr captured.
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    # Wait for it to finish within the timeout.
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    # On timeout: kill the child and report the failure.
    except asyncio.TimeoutError:
        await _kill_and_reap(proc)
        raise PveError(f"timeout ({timeout}s): {' '.join(argv)}")
    except asyncio.CancelledError:
        # A cancel (e.g. _stop_cs_tasks on a CS-disable/config flip, or the
        # provision gather's PROV_RUN_STUCK_S deadline) must not orphan the
        # child — kill+reap before re-raising.
        await _kill_and_reap(proc)
        raise
    # With check, a non-zero exit is an error (stderr gives the reason).
    if check and proc.returncode != 0:
        raise PveError(stderr.decode().strip() or f"{' '.join(argv)} exited {proc.returncode}")
    # Return exit code and output.
    return proc.returncode, stdout, stderr


async def detect_guest_type(vmid: int) -> str:
    """Return 'lxc' if vmid is a CT, else 'qemu'.

    Mirrors the bash dispatch sniff: ``pct status <vmid>`` succeeds only for
    containers, ``qm status`` only for qemu guests.
    """
    # `pct status` succeeds only for containers.
    rc, _, _ = await _run(["pct", "status", str(vmid)], check=False, timeout=10)
    return "lxc" if rc == 0 else "qemu"


async def vm_status(vmid: int) -> Dict[str, Any]:
    """Read-only status probe (no guard). Returns {vmid, kind, running, raw}."""
    # Pick the right tool for the guest type.
    kind = await detect_guest_type(vmid)
    bin_ = "pct" if kind == "lxc" else "qm"
    # Ask for the status; no error raised if it fails.
    rc, out, _ = await _run([bin_, "status", str(vmid)], check=False, timeout=15)
    # Report whether the output says "running".
    text = out.decode().strip()
    return {"vmid": vmid, "kind": kind, "running": "running" in text, "raw": text}


async def is_template(vmid: Any, kind: Optional[str] = None) -> bool:
    """True if ``vmid`` is a Proxmox TEMPLATE (a clone source), not a runnable
    guest. Templates carry ``template: 1`` in ``qm config`` / ``pct config``.
    Read-only and unguarded (a template's VMID may sit below the sim floor).
    Mirrors the bash agent's ``guest_is_template`` — the single detector every
    delete path uses so a source image can never be destroyed. Best-effort: on
    any probe failure returns ``False`` (unknown → treat as a normal guest; the
    90000-floor + protected-set guard still applies)."""
    # A non-numeric VMID can't be a template.
    try:
        vid = int(vmid)
    except (TypeError, ValueError):
        return False
    # Detect the guest type if not given.
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    # Read the config with the matching tool.
    bin_ = "pct" if k == "lxc" else "qm"
    rc, out, _ = await _run([bin_, "config", str(vid)], check=False, timeout=15)
    # Unreadable config: treat as a normal guest.
    if rc != 0:
        return False
    # Look for a "template:" line set to a true value.
    for line in out.decode(errors="replace").splitlines():
        s = line.strip().lower()
        if s.startswith("template:"):
            return s.split(":", 1)[1].strip() in ("1", "true", "yes")
    # No template line: a normal guest.
    return False


# Host PCI address → "vvvv:pppp" resolved via `lspci -n`. PCI topology is
# static while the agent runs, so entries never expire — the cache lives for
# the process (an agent restart naturally rebuilds it). Only SUCCESSFUL
# resolutions are cached: a None (miss / transient lspci failure) is NOT stored,
# so it self-heals on the next call instead of permanently mis-tiering the VM.
async def list_host_pci_by_vidpid(vidpids) -> Dict[str, str]:
    """Enumerate PRESENT host PCI functions whose ``vvvv:pppp`` is in ``vidpids``.

    Returns ``{pci_addr: vidpid}`` with FULL-domain addresses (e.g.
    ``0000:01:00.0``) — the form ``qm set -hostpciN`` expects. This is the inverse
    of ``pci_passthrough_vidpids`` (which reads a VM's attached devices): here we
    scan the HOST so the provisioner can find T1/T3 controllers to pass through.
    Empty on any failure (best-effort, never raises)."""
    # The wanted VID:PIDs, normalised; nothing wanted means nothing to find.
    want = {str(v).strip().lower() for v in (vidpids or ()) if v}
    out: Dict[str, str] = {}
    if not want:
        return out
    # -D: full-domain addresses; -n: numeric vendor:device (no name lookup).
    rc, o, _ = await _run(["lspci", "-Dn"], check=False, timeout=15)
    if rc != 0:
        return out
    # Check each lspci line.
    for line in o.decode(errors="replace").lower().splitlines():
        parts = line.split()
        if not parts:
            continue
        # The first field is the PCI address.
        addr = parts[0]  # e.g. "0000:01:00.0"
        # The class code ("0280:") is 4hex+colon+SPACE; the vendor:device is the
        # contiguous 4hex:4hex token after it — same shape _lspci_vidpid matches.
        m = re.search(r"\b([0-9a-f]{4}:[0-9a-f]{4})\b", line[len(addr):])
        # Keep the addresses whose device ID is wanted.
        if m and m.group(1) in want:
            out[addr] = m.group(1)
    # Return the matches.
    return out


# Domain-stripped PCI address -> "vvvv:pppp", filled by _build_lspci_map.
_lspci_vidpid_cache: Dict[str, str] = {}


def _addr_key(addr: str) -> str:
    """Normalise a PCI address for map lookups: lowercased, WITHOUT the domain
    prefix (``0000:03:00.0`` → ``03:00.0``). ``lspci -Dn`` prints full-domain
    addresses while a ``hostpciN`` line or an older ``lspci -s`` may omit the
    domain, so both sides key on the domain-stripped form."""
    # Normalise the address text.
    a = str(addr or "").strip().lower()
    # Split into parts; three parts means the domain is present.
    parts = a.split(":")
    if len(parts) == 3:  # domain:bus:slot.func → drop the domain
        a = ":".join(parts[1:])
    # Return the normalised address.
    return a


async def _build_lspci_map() -> None:
    """Populate ``_lspci_vidpid_cache`` from a SINGLE ``lspci -Dn`` scan, keyed by
    the domain-stripped address. One scan for the whole host is both cheaper than
    a ``lspci -s`` per address AND avoids the ``-s`` selector mismatch (some lspci
    builds don't match a full-domain address given to ``-s``, returning nothing —
    which silently left every PCI VM unresolved, i.e. unclassified). Best-effort."""
    # Scan all PCI devices once.
    rc, o, _ = await _run(["lspci", "-Dn"], check=False, timeout=15)
    if rc != 0:
        return
    # Parse each line into address and vendor:device.
    for line in o.decode(errors="replace").lower().splitlines():
        parts = line.split()
        if not parts:
            continue
        # The first field is the address; find the vendor:device after it.
        addr = parts[0]
        m = re.search(r"\b([0-9a-f]{4}:[0-9a-f]{4})\b", line[len(addr):])
        # Cache the result under the normalised address.
        if m:
            _lspci_vidpid_cache[_addr_key(addr)] = m.group(1)


async def _lspci_vidpid(addr: str) -> Optional[str]:
    """Resolve a PCI address to its lowercased ``vvvv:pppp``, memoized module-level
    (see ``_lspci_vidpid_cache``). Resolves from a one-shot ``lspci -Dn`` map so a
    full-domain ``hostpciN`` address (``0000:03:00.0``) resolves regardless of the
    local ``lspci -s`` selector behaviour. ``None`` if the address isn't present."""
    # Use the cache when we already know the address.
    key = _addr_key(addr)
    if key in _lspci_vidpid_cache:
        return _lspci_vidpid_cache[key]
    # Otherwise rescan lspci and look again.
    await _build_lspci_map()
    return _lspci_vidpid_cache.get(key)


def _live_config_text(text: str) -> str:
    """The LIVE section of a Proxmox VM/CT config — everything before the first
    ``[snapshot]`` / ``[pending]`` section header. The pmxcfs conf file appends
    snapshot configs (each ``[name]``) after the current config; a ``hostpciN``
    inside a snapshot is NOT attached to the running VM, so tier classification
    must ignore it (``qm config`` already returns only the live section, but the
    direct file read below sees the whole file)."""
    # Collect lines until the first section header.
    out_lines = []
    for line in text.splitlines():
        if re.match(r"^\[[^\]]+\]\s*$", line):  # first snapshot/pending header
            break
        out_lines.append(line)
    # Join the live lines back into text.
    return "\n".join(out_lines)


async def _vm_config_text(vid: int, kind: str) -> Optional[str]:
    """Raw LIVE VM config text for ``vid``.

    Reads the pmxcfs config file DIRECTLY
    (``/etc/pve/qemu-server/<vid>.conf`` | ``/etc/pve/lxc/<vid>.conf``) rather than
    shelling ``qm config``. ``qm config`` spawns perl (~0.5-2s each); probed over
    EVERY VM in a tier sweep it blew the 8s tiers deadline on hosts with ~20+ VMs,
    so the sweep perpetually fell back to USB-only and T1/T3 VMs never classified
    (Class column read e.g. ``0 T1`` despite passed-through radios). A file read is
    ~instant. Falls back to ``qm``/``pct config`` if the file is unreadable. Returns
    only the live section (snapshots stripped). None on total failure."""
    # Config file path for the guest type.
    path = ("/etc/pve/lxc/%d.conf" % vid) if kind == "lxc" \
        else ("/etc/pve/qemu-server/%d.conf" % vid)
    # Read the file directly (fast) and keep only the live section.
    try:
        with open(path, "r") as fh:
            return _live_config_text(fh.read())
    # If that fails, use the qm/pct config command instead.
    except Exception:  # noqa: BLE001 — fall back to the (slower) CLI
        rc, out, _ = await _run(["pct" if kind == "lxc" else "qm", "config", str(vid)],
                                check=False, timeout=15)
        return out.decode(errors="replace") if rc == 0 else None


def _has_pci_passthrough(text: str) -> bool:
    """Return whether the live VM config has a raw or mapped PCI device."""
    return re.search(r"(?mi)^hostpci\d+:", _live_config_text(text)) is not None


async def pci_passthrough_vidpids(vmid: Any, kind: Optional[str] = None) -> Set[str]:
    """Set of PCI-passthrough device VID:PIDs (lowercased ``vvvv:pppp``) attached
    to ``vmid`` via ``hostpciN:`` lines in its live config, each resolved with
    ``lspci -n``. This is the T1/T3 tier signal (T1 and T3 are PCI passthrough;
    T2 is USB). Read-only, via a direct pmxcfs file read (see ``_vm_config_text``)
    so a full-fleet sweep stays inside the tiers deadline. Best-effort — returns
    whatever resolves, empty on any failure; LXC (no PCI passthrough) short-circuits
    to empty. Resource-mapping passthroughs (``hostpci0: mapping=...``) are skipped
    (no raw address to resolve)."""
    # A non-numeric VMID has no devices.
    try:
        vid = int(vmid)
    except (TypeError, ValueError):
        return set()
    # Detect the guest type if needed; containers have no PCI passthrough.
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    if k == "lxc":
        return set()
    # Read the live config; nothing to scan if it's unavailable.
    text = await _vm_config_text(vid, k)
    if not text:
        return set()
    # hostpciN: <addr>[,opt=val,...] — capture the first token (the PCI address).
    addrs: Set[str] = set()
    # Collect each hostpci line's address.
    for m in re.finditer(r"(?mi)^hostpci\d+:\s*([^\s,]+)", text):
        tok = m.group(1).strip()
        if not tok or "=" in tok:  # skip resource-mapping form (mapping=...)
            continue
        addrs.add(tok)
    # Resolve each address to its vendor:device ID.
    vidpids: Set[str] = set()
    for addr in addrs:
        vidpid = await _lspci_vidpid(addr)  # memoized — PCI topology is static
        if vidpid:
            vidpids.add(vidpid)
    # Return the IDs we resolved.
    return vidpids


# ── Single-VM mutating commands (all guarded) ───────────────────────────────

async def start_vm(vmid: Any, protected: Set[int],
                   kind: Optional[str] = None) -> Dict[str, Any]:
    """Guarded start of a sim VM (qemu or lxc). Returns ``{vmid, action, kind}``.
    ``kind`` ("qemu"/"lxc") skips the detect_guest_type probe when the caller
    already knows it (e.g. the qemu-only batch path)."""
    # Refuse anything that isn't a sim VM.
    vid = assert_sim_vm(vmid, protected)
    # Detect the guest type if not given.
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    # Start it with the matching tool.
    bin_ = "pct" if k == "lxc" else "qm"
    await _run([bin_, "start", str(vid)])
    return {"vmid": vid, "action": "start", "kind": k}


async def stop_vm(vmid: Any, protected: Set[int],
                  kind: Optional[str] = None) -> Dict[str, Any]:
    """Guarded stop of a sim VM (qemu or lxc). Returns ``{vmid, action, kind}``.
    ``kind`` skips the detect_guest_type probe when known (see start_vm)."""
    # Refuse anything that isn't a sim VM.
    vid = assert_sim_vm(vmid, protected)
    # Detect the guest type if not given.
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    # Stop it with the matching tool.
    bin_ = "pct" if k == "lxc" else "qm"
    await _run([bin_, "stop", str(vid)])
    return {"vmid": vid, "action": "stop", "kind": k}


async def reboot_vm(vmid: Any, protected: Set[int]) -> Dict[str, Any]:
    """Guarded reboot of a sim VM (qemu or lxc). Returns ``{vmid, action, kind}``."""
    # Refuse anything that isn't a sim VM, then detect its type.
    vid = assert_sim_vm(vmid, protected)
    kind = await detect_guest_type(vid)
    # Reboot it with the matching tool.
    bin_ = "pct" if kind == "lxc" else "qm"
    await _run([bin_, "reboot", str(vid)])
    return {"vmid": vid, "action": "reboot", "kind": kind}


async def snapshot_vm(vmid: Any, protected: Set[int],
                      name: Optional[str] = None,
                      kind: Optional[str] = None) -> Dict[str, Any]:
    """Guarded snapshot of a sim VM; auto-names ``auto-<YYYYmmddHHMM>`` if no name given.
    ``kind`` skips the detect_guest_type probe when known (see start_vm)."""
    # Refuse anything that isn't a sim VM.
    vid = assert_sim_vm(vmid, protected)
    # Detect the guest type if not given.
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    # Take the snapshot, naming it by time if no name was given.
    bin_ = "pct" if k == "lxc" else "qm"
    snap = name or f"auto-{time.strftime('%Y%m%d%H%M')}"
    await _run([bin_, "snapshot", str(vid), snap, "--description", "client-sim"])
    return {"vmid": vid, "action": "snapshot", "snapshot": snap, "kind": k}


# ── Unguarded single-VM actions (Hypervisors view — ANY vmid) ────────────────
#
# The guarded start_vm/stop_vm/reboot_vm/snapshot_vm above funnel through
# cs_guard.assert_sim_vm, which refuses any vmid outside the client-sim 90000
# floor — so they can't be reused for the Hypervisors view, which manages real
# tenant VMs at arbitrary vmids. These *_any variants skip the guard and operate
# on any vmid the hub requests. `kind` ("qemu"/"lxc") is taken from the caller
# when known (the hub has the VM's type) to avoid a detect_guest_type round-trip.

async def vm_action_any(vmid: Any, action: str, kind: Optional[str] = None,
                        snapshot_name: Optional[str] = None,
                        backup_opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Unguarded start/stop/reboot/snapshot/backup of ANY vmid (qemu or lxc).

    Returns ``{vmid, action, kind[, snapshot]}``. Raises ``PveError`` on failure.
    ``backup_opts`` (storage/mode/keep) is required for the ``backup`` action.
    """
    # VMID and guest type (detected if not given).
    vid = int(vmid)
    k = (kind or "").lower()
    if k not in ("qemu", "lxc"):
        k = await detect_guest_type(vid)
    # Tool for the guest type and the normalised action.
    bin_ = "pct" if k == "lxc" else "qm"
    act = (action or "").lower()
    # Start.
    if act == "start":
        await _run([bin_, "start", str(vid)])
    # Stop.
    elif act == "stop":
        await _run([bin_, "stop", str(vid)])
    elif act in ("reboot", "restart"):
        # RELIABLE reboot. `qm/pct reboot` is a GRACEFUL ACPI shutdown+start: it
        # needs the guest to honor ACPI, silently no-ops on a guest that doesn't
        # (no qemu-guest-agent / ACPI daemon), and BLOCKS long enough to be killed
        # mid-flight by the command timeout — which is why "reboot delivered but
        # nothing happened". Instead:
        #   * QEMU → `qm reset` — an immediate HARDWARE reset (the reset button):
        #     always reboots a RUNNING VM, no guest cooperation. Not a clean
        #     shutdown, but it actually reboots.
        #   * LXC  → `pct reboot` — containers reboot cleanly + fast.
        # Foreground + rc check (qm reset is fast) so a failed reset (e.g. VM
        # not running) raises PveError instead of a silent false-success — the
        # old detached create_subprocess_exec returned "started" without ever
        # checking the reset actually ran.
        reboot_argv = [bin_, "reset", str(vid)] if k == "qemu" else [bin_, "reboot", str(vid)]
        await _run(reboot_argv)
        return {"vmid": vid, "action": "reboot", "kind": k,
                "method": "reset" if k == "qemu" else "reboot", "started": True}
    # Snapshot, named by time if no name was given.
    elif act == "snapshot":
        snap = snapshot_name or f"auto-{time.strftime('%Y%m%d%H%M')}"
        await _run([bin_, "snapshot", str(vid), snap, "--description", "lm-hub"])
        return {"vmid": vid, "action": "snapshot", "snapshot": snap, "kind": k}
    elif act == "backup":
        # Node-level vzdump (not qm/pct). vzdump can run for minutes, so this is
        # FIRE-AND-FORGET: spawn it detached and return {started:true} promptly so
        # the command RPC doesn't time out — completion/failure surfaces in the
        # Proxmox node task log. The storage MUST be configured (Setup →
        # Hypervisors); mode defaults to snapshot (no downtime). keep>0 prunes to
        # keep-last=N. Validate the storage exists first so an obvious misconfig
        # fails fast with a clear message instead of a silent task-log error.
        # Storage must be set.
        opts = backup_opts or {}
        storage = str(opts.get("storage") or "").strip()
        if not storage:
            raise PveError("backup: no storage configured — set one in Setup → Hypervisors")
        # Check the storage exists on this host.
        rc, out, _ = await _run(["pvesm", "status", "--storage", storage],
                                check=False, timeout=15)
        if rc != 0 or storage not in out.decode(errors="replace"):
            raise PveError(f"backup: storage '{storage}' not found on this host")
        # Backup mode, defaulting to snapshot if not recognised.
        mode = str(opts.get("mode") or "snapshot").lower()
        if mode not in ("snapshot", "suspend", "stop"):
            mode = "snapshot"
        # vzdump command line.
        argv = ["vzdump", str(vid), "--mode", mode, "--storage", storage, "--compress", "zstd"]
        # Optional retention: keep only the last N backups.
        try:
            keep = int(opts.get("keep") or 0)
        except (TypeError, ValueError):
            keep = 0
        if keep > 0:
            argv += ["--prune-backups", f"keep-last={keep}"]
        # Launch vzdump in the background without waiting.
        await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        return {"vmid": vid, "action": "backup", "storage": storage,
                "mode": mode, "keep": keep, "kind": k, "started": True}
    elif act in ("destroy", "delete"):
        # Irreversible delete. `qm/pct destroy` FAILS on a running guest, so stop
        # first (best-effort — `check=False` so the "not running" error on an
        # already-stopped guest is ignored), then destroy + --purge so the VM,
        # its disks, AND its backup-job membership are all removed (not just the
        # config). Authorized + delete-protection-checked at the hub; the agent
        # runs it unguarded like the other actions.
        await _run([bin_, "stop", str(vid)], check=False)
        await _run([bin_, "destroy", str(vid), "--purge"])
        return {"vmid": vid, "action": "destroy", "kind": k, "purged": True}
    # Anything else is an unknown action.
    else:
        raise PveError(f"unknown vm action: {action}")
    # Report the action done.
    return {"vmid": vid, "action": act, "kind": k}


async def next_free_vmid() -> int:
    """Next free VMID from Proxmox (``/cluster/nextid`` via pvesh).

    Falls back to max(qm list ∪ pct list)+1 when pvesh is unavailable. Used by
    the clone-from-template flow to auto-assign the new VM's id.
    """
    # Ask Proxmox for the next free ID.
    rc, out, _ = await _run(["pvesh", "get", "/cluster/nextid"], check=False, timeout=15)
    if rc == 0:
        # Parse the reply (JSON object, quoted string, or plain number).
        try:
            data = json.loads(out.decode())
        except ValueError:
            data = None
        if isinstance(data, dict):
            data = data.get("data", data)
        if isinstance(data, str):
            data = data.strip().strip('"')
        # Use it if it's a number.
        try:
            return int(data)
        except (TypeError, ValueError):
            pass
    # Fallback: max existing vmid + 1.
    used: List[int] = []
    # Collect every VMID listed by qm and pct.
    for bin_ in ("qm", "pct"):
        rc, out, _ = await _run([bin_, "list"], check=False, timeout=20)
        if rc != 0:
            continue
        for line in out.decode().splitlines()[1:]:  # skip header
            parts = line.split()
            if parts and parts[0].isdigit():
                used.append(int(parts[0]))
    # Next number after the highest (100 if none).
    return (max(used) + 1) if used else 100


async def clone_vm_any(template_vmid: Any, new_vmid: Any, name: str, kind: str,
                       *, full: bool = True, pool: Optional[str] = None,
                       timeout: int = 600) -> None:
    """Unguarded clone of a template VM/CT to a new VMID (clone-from-template).

    ``kind`` is ``"qemu"`` or ``"lxc"`` (caller passes it so we skip a
    detect_guest_type round-trip). qemu uses ``qm clone`` (full clone by default
    so the new VM has its own disk); lxc uses ``pct clone`` with ``--hostname``.
    ``pool`` optionally places the new VM in a Proxmox resource pool (both
    ``qm clone`` and ``pct clone`` accept ``--pool``). Raises ``PveError`` on
    failure.
    """
    # Source and target VMIDs.
    tvid = int(template_vmid)
    nvid = int(new_vmid)
    # Containers: pct clone with a hostname (and optional pool).
    if kind == "lxc":
        flags = ["pct", "clone", str(tvid), str(nvid), "--hostname", name]
        if pool:
            flags += ["--pool", str(pool)]
        await _run(flags, timeout=timeout)
    # VMs: qm clone, full by default (and optional pool).
    else:
        flags = ["qm", "clone", str(tvid), str(nvid), "--name", name]
        if full:
            flags.append("--full")
        if pool:
            flags += ["--pool", str(pool)]
        await _run(flags, timeout=timeout)


async def set_tags_any(vmid: Any, kind: str, tags: List[str]) -> None:
    """Set the ``tags`` list on a VM/CT (qemu or lxc). ``tags`` is a list of
    strings; Proxmox stores them semicolon-separated. Overwrites the current
    tags. Used by clone-from-template to tag the new VM for the cloning tenant.
    """
    # Join the non-empty tags with ";" and write them.
    vid = int(vmid)
    joined = ";".join(str(t).strip() for t in tags if str(t).strip())
    bin_ = "pct" if kind == "lxc" else "qm"
    await _run([bin_, "set", str(vid), "--tags", joined], timeout=30)


async def retag_tenant(old_tag: str, new_tag: str) -> Dict[str, Any]:
    """Re-tag every VM/CT on this host that carries ``old_tag`` so it carries
    ``new_tag`` instead — used by cross-tenant migration when a tenant's
    ``proxmox_tag`` changes. Reads ``/cluster/resources`` for each VM's current
    tags, swaps the tag (dedup, preserving the VM's other tags), and writes it
    back via :func:`set_tags_any`. VMs without ``old_tag`` are skipped; a no-op
    or empty tag pair is a no-op. Returns the changed VMs + any per-VM errors."""
    # Clean the tag names; nothing to do if either is missing or they're the same.
    old_tag = (old_tag or "").strip()
    new_tag = (new_tag or "").strip()
    if not old_tag or not new_tag or old_tag == new_tag:
        return {"status": "SUCCESS", "retagged": [], "count": 0,
                "message": "no tag change requested"}
    # Fetch every VM and its tags from the cluster.
    rc, out, err = await _run(
        ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"],
        check=False, timeout=30)
    if rc != 0:
        return {"status": "ERROR",
                "message": f"cluster/resources failed: {err.decode('utf-8', 'replace')[:200]}"}
    # Parse the JSON list.
    try:
        resources = json.loads(out.decode("utf-8", "replace") or "[]")
    except Exception as e:  # noqa: BLE001
        return {"status": "ERROR", "message": f"parse failed: {e}"}
    # Collected results and per-VM errors.
    changed: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    # Check each VM's tags.
    for r in resources:
        tags = [t for t in str(r.get("tags", "")).split(";") if t.strip()]
        if old_tag not in tags:
            continue
        # VMID and guest type.
        vmid = r.get("vmid")
        kind = "lxc" if r.get("type") == "lxc" else "qemu"
        # Swap the old tag for the new one (no duplicate).
        new_tags = [t for t in tags if t != old_tag]
        if new_tag not in new_tags:
            new_tags.append(new_tag)
        # Write the new tags; record failures without stopping.
        try:
            await set_tags_any(vmid, kind, new_tags)
            changed.append({"vmid": vmid, "kind": kind, "tags": new_tags})
        except Exception as e:  # noqa: BLE001 - one VM must not abort the sweep
            errors[str(vmid)] = str(e)
    # Report the outcome (PARTIAL if any VM failed).
    status = "SUCCESS" if not errors else "PARTIAL"
    return {"status": status, "retagged": changed, "count": len(changed), "errors": errors,
            "message": (f"re-tagged {len(changed)} VM(s) {old_tag!r}→{new_tag!r}"
                        + (f", {len(errors)} error(s)" if errors else ""))}


# Prefix used for client-simulation tags.
_SIM_TAG_PREFIX = "sim-"


async def apply_sim_tags(tag_map: Dict[Any, List[str]]) -> Dict[str, Any]:
    """Apply ``sim-`` tags to VMs LOCALLY via ``qm``/``pct`` — no Proxmox API.

    ``tag_map`` is ``{vmid: [desired sim- tags]}`` computed by the cs spoke from
    the client registry (client hostname → active_simulations). The cs spoke is
    OFF the Proxmox host and cannot run ``qm``; it used to PUT ``tags=`` to the
    API per VM, which storms the telemetry hot path (CS_INGEST_TELEMETRY Request
    Timeouts → stale VM Server / quota engine fleet-wide). This runs on the host.

    For each VM: read its current tags from ``/cluster/resources`` (one read for
    the whole sweep), preserve every non-``sim-`` tag, replace the ``sim-`` tags
    with the desired set, and write back via :func:`set_tags_any`. Idempotent
    (unchanged VMs are skipped). One VM's failure never aborts the sweep. VMs not
    present on this host are silently skipped. Best-effort — returns a summary."""
    # Nothing to apply.
    if not tag_map:
        return {"status": "SUCCESS", "updated": [], "count": 0,
                "message": "no tags to apply"}
    # Read every VM and its tags from the cluster in one call.
    rc, out, err = await _run(
        ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"],
        check=False, timeout=30)
    if rc != 0:
        return {"status": "ERROR",
                "message": f"cluster/resources failed: {err.decode('utf-8', 'replace')[:200]}"}
    # Parse the JSON list.
    try:
        resources = json.loads(out.decode("utf-8", "replace") or "[]")
    except Exception as e:  # noqa: BLE001
        return {"status": "ERROR", "message": f"parse failed: {e}"}
    # Index VMs by VMID; collect results and per-VM errors.
    by_vmid = {str(r.get("vmid")): r for r in resources if r.get("vmid") is not None}
    updated: List[Dict[str, Any]] = []
    errors: Dict[str, str] = {}
    # Work out each VM's new tag list.
    for vmid, desired in tag_map.items():
        r = by_vmid.get(str(vmid))
        if r is None:
            continue  # VM not on this host (another node owns it) — skip
        # Guest type and current tags.
        kind = "lxc" if r.get("type") == "lxc" else "qemu"
        current = [t.strip() for t in str(r.get("tags", "")).split(";") if t.strip()]
        # Keep the non-sim tags and replace the sim tags with the desired set.
        non_sim = [t for t in current if not t.lower().startswith(_SIM_TAG_PREFIX)]
        desired_clean = sorted({
            str(t).strip() for t in (desired or [])
            if str(t).strip() and str(t).strip().lower().startswith(_SIM_TAG_PREFIX)})
        new_tags = non_sim + desired_clean
        # Skip VMs whose tags are already right.
        if sorted(current) == sorted(new_tags):
            continue  # idempotent — no change for this VM
        # Write the new tags; record failures without stopping.
        try:
            await set_tags_any(vmid, kind, new_tags)
            updated.append({"vmid": vmid, "tags": new_tags})
        except Exception as e:  # noqa: BLE001 - one VM must not abort the sweep
            errors[str(vmid)] = str(e)
    # Report the outcome (PARTIAL if any VM failed).
    status = "SUCCESS" if not errors else "PARTIAL"
    return {"status": status, "updated": updated, "count": len(updated), "errors": errors,
            "message": (f"tagged {len(updated)} VM(s)"
                        + (f", {len(errors)} error(s)" if errors else ""))}


# ── Batch commands (guarded filter, never unfiltered qm list) ───────────────

async def list_qemu_vmids() -> List[int]:
    """All qemu VMIDs on this host. Read-only, unguarded — the caller filters
    to the sim range via :func:`cs_guard.is_sim_vm`."""
    # List VMs; empty on failure.
    rc, out, _ = await _run(["qm", "list"], check=False, timeout=20)
    if rc != 0:
        return []
    # Take the numeric VMID from each row after the header.
    ids: List[int] = []
    for line in out.decode().splitlines()[1:]:
        parts = line.split()
        if parts and parts[0].isdigit():
            ids.append(int(parts[0]))
    return ids


async def list_qemu_vms() -> List[Tuple[int, str]]:
    """All qemu VMs on this host as ``(vmid, name)`` from ``qm list``.

    Used to resolve a configured clone-source template NAME to its vmid
    (auto-provisioning accepts either a vmid or a name in the template field;
    see ``usb_provision._resolve_template_vmid``). Read-only, unguarded.

    ``qm list`` columns are FIXED-WIDTH (``VMID %10s``, ``NAME %20s``,
    ``STATUS %10s``, …) so NAME is SLICED off the column, not whitespace-split
    — a name containing spaces survives. A name longer than 20 chars overflows
    the NAME column and would be truncated by the slice (realistic template
    names are short; flagged in the field's WebUI help). Returns ``[]`` on any
    failure (non-zero ``qm list`` or empty output)."""
    # List VMs; empty on failure.
    rc, out, _ = await _run(["qm", "list"], check=False, timeout=20)
    if rc != 0:
        return []
    # Parse each row after the header.
    vms: List[Tuple[int, str]] = []
    for line in out.decode().splitlines()[1:]:  # skip the header row
        if len(line) < 10:
            continue
        # The VMID column is the first 10 characters.
        vid_s = line[:10].strip()
        if not vid_s.isdigit():
            continue
        # NAME column is [10:30]; fall back to the remainder if the line is
        # shorter than the full column set (a short name + trailing columns).
        name = line[10:30].strip() if len(line) >= 30 else line[10:].strip()
        # Record the VM.
        vms.append((int(vid_s), name))
    return vms


async def local_node_name() -> str:
    """This host's Proxmox node name — the ``/cluster/status`` entry flagged
    ``local: 1``. Falls back to the short hostname (Proxmox requires the node
    name to equal the hostname), so this also works on a standalone (non-
    clustered) host. Used to scope clone-source template resolution to THIS
    node — on a cluster every node carries its own same-named template at a
    different vmid, and a cluster-wide match would wrongly look ambiguous."""
    # Ask the cluster which node is local; any failure falls back to the hostname.
    try:
        rc, out, _ = await _run(
            ["pvesh", "get", "/cluster/status", "--output-format", "json"],
            check=False, timeout=10)
        if rc == 0:
            for e in json.loads(out.decode("utf-8", "replace") or "[]"):
                if e.get("type") == "node" and e.get("local") in (1, True):
                    name = e.get("name")
                    if name:
                        return str(name)
    except Exception:  # noqa: BLE001 — fall back to the hostname
        pass
    # Fallback: short hostname.
    import socket
    return socket.gethostname().split(".")[0]


async def _pvesh_json(path: str, timeout: int = 15) -> Any:
    """``pvesh get <path>`` as JSON; None on any failure."""
    # Run pvesh and parse its JSON; None on failure.
    try:
        rc, out, _ = await _run(["pvesh", "get", path, "--output-format", "json"],
                                check=False, timeout=timeout)
        return json.loads(out.decode("utf-8", "replace") or "null") if rc == 0 else None
    except Exception:  # noqa: BLE001
        return None


async def cluster_info() -> Dict[str, Any]:
    """``{name, node, nodes}`` when this host is a member of a configured
    Proxmox cluster (including a one-member cluster), else ``{}`` only for a verified standalone host. Lets
    the hub's OS-updates module put a clustered node into HA maintenance
    before an auto-reboot."""
    _, clustered, _ = await _maintenance_topology()
    if not clustered:
        return {}
    # Read the cluster status rows.
    rows = await _pvesh_json("/cluster/status")
    if not isinstance(rows, list):
        raise PveError("cluster inventory is unreadable; host topology is unverified")
    # Find the cluster entry, all nodes, and the local node.
    cluster = next((r for r in rows if r.get("type") == "cluster"), None)
    nodes = [r for r in rows if r.get("type") == "node"]
    local = next((r for r in nodes if r.get("local") in (1, True)), None)
    # Report any configured cluster, including a one-member one; the topology check already proved it native.
    if not cluster or not local or len(nodes) < 1:
        raise PveError("cluster inventory changed or is malformed; host topology is unverified")
    if not isinstance(cluster.get("name"), str) or not cluster["name"].strip():
        raise PveError("cluster name is unavailable; host topology is unverified")
    return {"name": str(cluster.get("name") or ""), "node": str(local.get("name") or ""),
            "nodes": len(nodes)}


# Guests this host shut down for maintenance (they could not be live-migrated);
# started again when maintenance ends, even across the reboot.
_MAINT_STATE = Path("/var/lib/lm/pve_maintenance.json")
_SHUTDOWN_TIMEOUT_S = 120
_LOCK_TIMEOUT_S = 3600
_LOCK_POLL_S = 15
_PREFLIGHT_LEASE_S = 90
_preflight_task: Optional["asyncio.Task"] = None
_preflight_id = ""
_preflight_heartbeat = 0.0
_preflight_cancelled = False
_preflight_starting = False
_preflight_unlock_pending = False
_preflight_unlock_granted = False
_preflight_node = ""
_preflight_cluster = ""
_preflight_nodes: List[str] = []
_maintenance_mutating = False
_drain_task: Optional["asyncio.Task"] = None
# Set by disable while a drain is active; the drain checks it before each new
# operation and stops. Reset whenever a new drain starts or a disable completes.
_drain_abort = False
_ha_boot_task: Optional["asyncio.Task"] = None
_ha_boot_verified = False


def _valid_record(rec: Any) -> bool:
    """Validate a legacy restart record or a tracked HA PCI shutdown."""
    return (isinstance(rec, dict) and isinstance(rec.get("vmid"), int)
            and not isinstance(rec.get("vmid"), bool)
            and rec.get("kind") in ("qemu", "lxc")
            and ("ha_phase" not in rec or (
                rec.get("kind") == "qemu" and rec["ha_phase"] in ("stop_pending", "stopped")
            )))


def _load_shutdown() -> List[Dict[str, Any]]:
    """Guests in the durable maintenance state, in stored order. ``[]`` only when
    the file does not exist. An unreadable, invalid or wrong-shaped file raises
    PveError, so its records are never read as "nothing to restart"."""
    try:
        raw = _MAINT_STATE.read_text()
    except FileNotFoundError:
        return []
    except OSError as e:
        raise PveError(f"maintenance state unreadable: {e}") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise PveError(f"maintenance state is not valid JSON: {e}") from e
    items = data.get("shutdown") if isinstance(data, dict) else None
    if not isinstance(items, list) or not all(_valid_record(g) for g in items):
        raise PveError("maintenance state has an unexpected shape")
    return items


def _fsync_dir(path: Path) -> None:
    """fsync a directory, so a rename or unlink inside it survives a crash."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_durable_dirs(path: Path) -> None:
    """Create ``path`` and any missing parents, then sync every directory that holds a component.

    Creation tolerates concurrent creators: a directory that appears between our
    check and our ``mkdir`` is accepted. After creation, each directory that
    holds a component of ``path`` is fsynced, from the filesystem root toward
    the target, whether or not that component looked pre-existing. Existence is
    not proof of durability: another process may have created a directory and
    crashed before syncing its entry. These extra syncs are conservative and
    cheap for this infrequent journal path. An fsync failure raises OSError; a
    component that is not a directory raises NotADirectoryError.
    """
    path = Path(os.path.abspath(path))
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory)
        except FileExistsError:
            pass  # created by a concurrent writer between our check and mkdir
    if not path.is_dir():
        raise NotADirectoryError(f"{path} exists and is not a directory")
    for holder in reversed(path.parents):  # root first; each holds a component of path
        _fsync_dir(holder)


def _write_json_durably(path: Path, obj: Any) -> None:
    """Replace ``path`` with ``obj`` as JSON, durably.

    The data goes to a unique temp file in the same directory, which is fsynced
    and then renamed over ``path``; the directory is fsynced after the rename.
    Missing parent directories are created through _ensure_durable_dirs.

    A failure before the rename removes the temp file this call created and the
    OSError propagates, so ``path`` keeps its previous contents. A failure at the
    directory fsync comes after the rename: the NEW contents may already be
    visible even though an OSError propagates, so the caller must treat the
    outcome as unknown. If removing the temp file also fails, that is logged as a
    warning and the original error still propagates.
    """
    parent = path.parent
    _ensure_durable_dirs(parent)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=path.name + ".", suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(obj))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            try:
                os.unlink(tmp)  # our own temp file only
            except OSError as e:
                logger.warning("could not remove temp file %s: %s", tmp, e)
    _fsync_dir(parent)


def _save_shutdown(items: List[Dict[str, Any]]) -> None:
    """Durably replace the maintenance state with ``items``, or remove the file
    when ``items`` is empty. Writes go through _write_json_durably. Any failure
    raises PveError."""
    try:
        if items:
            _write_json_durably(_MAINT_STATE, {"shutdown": items})
            return
        try:
            _MAINT_STATE.unlink()
        except FileNotFoundError:
            return  # nothing was recorded, so there is nothing to make durable
        _fsync_dir(_MAINT_STATE.parent)
    except OSError as e:
        raise PveError(f"maintenance state not saved: {e}") from e


def _maintenance_intent_path() -> Path:
    """Keep HA enable ownership separate from the backward-compatible guest journal."""
    return _MAINT_STATE.with_name(_MAINT_STATE.stem + "_intent.json")


def _load_maintenance_intent(node: str) -> bool:
    """An unreadable ownership record is never evidence that an earlier enable is resolved."""
    try:
        data = json.loads(_maintenance_intent_path().read_text())
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        raise PveError(f"maintenance intent unreadable: {exc}") from exc
    if (not isinstance(data, dict) or data.get("node") != node
            or type(data.get("pending")) is not bool):
        raise PveError("maintenance intent has an unexpected shape")
    return data["pending"]


def _save_maintenance_intent(node: str, pending: bool) -> None:
    """Reserve before HA enable; only verified disable may resolve the durable reservation."""
    try:
        _write_json_durably(_maintenance_intent_path(), {"node": node, "pending": pending})
    except OSError as exc:
        raise PveError(f"maintenance intent not saved: {exc}") from exc


def _with_intent(items: List[Dict[str, Any]], vmid: int, kind: str) -> List[Dict[str, Any]]:
    """``items`` plus a restart record for guest ``vmid``, saved to disk before the
    caller stops that guest. A guest already recorded is not duplicated and nothing
    is written. Raises PveError when the state cannot be saved, so the guest must
    then keep running."""
    if any(int(g["vmid"]) == vmid for g in items):
        return items
    new = items + [{"vmid": vmid, "kind": kind}]
    _save_shutdown(new)
    return new


# HA service states the ha-manager reports. Any other value is malformed, so it is
# refused rather than guessed at.
_HA_SERVICE_STATES = frozenset({
    "started", "stopped", "disabled", "ignored", "error", "request_start",
    "request_stop", "request_start_balance", "migrate", "relocate", "freeze",
    "fence", "recovery"})
# A service in one of these states is not running on its node any more.
_HA_INACTIVE = frozenset({"stopped", "disabled", "ignored", "error"})
# An HA service id is exactly "vm:<vmid>" or "ct:<vmid>" with a positive, unpadded vmid.
_HA_SID_RE = re.compile(r"(vm|ct):([1-9][0-9]{0,8})")


def _ha_timestamp_fresh(value: Any, now: float) -> bool:
    """Require a finite HA timestamp within the existing age and clock-skew bounds."""
    return (type(value) in (int, float)
            and now - _HA_STATUS_MAX_AGE_S <= value <= now + 2 and math.isfinite(value))


def _ha_node_states(status: Any, now: Optional[float] = None) -> Optional[Dict[str, str]]:
    """Combine fresh CRM and LRM observations; incomplete local evidence is never online."""
    now = time.time() if now is None else now
    ms = status.get("manager_status") if isinstance(status, dict) else None
    if (not isinstance(ms, dict) or not isinstance(ms.get("node_status"), dict)
            or not valid_node_name(ms.get("master_node"))
            or ms["master_node"] not in ms["node_status"]
            or not isinstance(ms.get("service_status"), dict)
            or not _ha_timestamp_fresh(ms.get("timestamp"), now)):
        return None
    lrms = status.get("lrm_status")
    lrms = lrms if isinstance(lrms, dict) else {}
    states: Dict[str, str] = {}
    for name, crm in ms["node_status"].items():
        if not valid_node_name(name) or not isinstance(crm, str) or not crm.strip():
            return None
        lrm = lrms.get(name)
        states[name] = "unknown"
        if not isinstance(lrm, dict) or not _ha_timestamp_fresh(lrm.get("timestamp"), now):
            continue
        # Older LRMs omit mode; Proxmox's status API interprets that as active.
        mode = lrm.get("mode", "active")
        state = lrm.get("state")
        if mode not in ("active", "maintenance") or state not in (
                "active", "maintenance", "wait_for_agent_lock"):
            continue
        if crm == "maintenance" or mode == "maintenance" or state == "maintenance":
            states[name] = "maintenance"
        elif crm == "online":
            states[name] = "online"
    return states


async def _queued_maintenance_nodes() -> Set[str]:
    """Peek at Proxmox's CRM spool without consuming it, including queued disables.

    Older supported PVE releases lack the newer status API flags. The registered CFS reader
    provides the same native queue on all of them; read_crm_commands must never be called here."""
    rc, out, _ = await _run([
        "perl", "-MPVE::HA::Config", "-MJSON", "-e",
        "print encode_json(PVE::Cluster::cfs_read_file('ha/crm_commands'));"],
        check=False, timeout=15)
    if rc != 0:
        raise PveError("could not read the native HA command queue; maintenance is unverified")
    try:
        raw = json.loads(out.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise PveError("native HA command queue is not valid JSON") from exc
    if not isinstance(raw, str):
        raise PveError("native HA command queue has an unexpected shape")
    nodes: Set[str] = set()
    for line in raw.splitlines():
        if line.lstrip().startswith("{"):
            continue  # Proxmox's JSON CRM commands are migrations, not maintenance.
        tokens = line.split()
        if not tokens or "node-maintenance" not in tokens[0]:
            continue
        if (len(tokens) != 2 or tokens[0] not in (
                "enable-node-maintenance", "disable-node-maintenance")
                or not valid_node_name(tokens[1])):
            raise PveError("native HA command queue contains a malformed maintenance command")
        nodes.add(tokens[1])
    return nodes


def _ha_requests(ms: Dict[str, Any], queued: Set[str]) -> Dict[str, bool]:
    """Combine native requested state with the read-only queue; malformed requests never clear."""
    requests = ms.get("node_request", {})
    if not isinstance(requests, dict):
        raise PveError("HA node requests are malformed; maintenance is unverified")
    for name, request in requests.items():
        if (not valid_node_name(name) or not isinstance(request, dict)
                or type(request.get("maintenance", False)) not in (bool, int)
                or request.get("maintenance", False) not in (0, 1)):
            raise PveError("HA maintenance request is malformed; maintenance is unverified")
    return {name: name in queued or bool(requests.get(name, {}).get("maintenance", False))
            for name in ms["node_status"]}


async def _ha_state(node: str) -> Tuple[Dict[str, Any], List[str], Set[int]]:
    """``(manager_status, HA guests still active here, vmids of ALL HA-managed guests)``.

    Strict: raises PveError when the HA status is unreadable or any service id,
    node or state is malformed, so unreadable HA data can never look like "no HA
    guests" and let a shutdown go ahead. A valid empty ``service_status`` is allowed."""
    status = await _pvesh_json("/cluster/ha/status/manager_status")
    ms = status.get("manager_status") if isinstance(status, dict) else None
    if not isinstance(ms, dict):
        raise PveError("HA manager status is unreadable; nothing changed")
    # node_status must be a map that includes this node: the maintenance path acts on this node's
    # entry, so a missing one must refuse before any ha-manager change. Peer states are not
    # checked here; only the shape of the map is validated.
    node_status = ms.get("node_status")
    if not isinstance(node_status, dict):
        raise PveError("HA node status is missing or malformed; nothing changed")
    for name, st in node_status.items():
        if not valid_node_name(name) or not isinstance(st, str) or not st.strip():
            raise PveError(f"HA node status entry {name!r} is malformed; nothing changed")
    local_state = node_status.get(node)
    if not isinstance(local_state, str) or not local_state.strip():
        raise PveError(f"HA node status has no state for this node {node!r}; nothing changed")
    services = ms.get("service_status")
    if not isinstance(services, dict):
        raise PveError("HA service status is missing or malformed; nothing changed")
    here: List[str] = []
    managed: Set[int] = set()
    for sid, sv in services.items():
        # Only "vm:<vmid>" / "ct:<vmid>" with a positive vmid is a valid id. Anything else raises
        # rather than being skipped: skipping a malformed row could hide a true HA guest.
        match = _HA_SID_RE.fullmatch(sid) if isinstance(sid, str) else None
        if match is None:
            raise PveError(f"HA service id {sid!r} is malformed; nothing changed")
        if not isinstance(sv, dict) or not valid_node_name(sv.get("node")):
            raise PveError(f"HA service {sid} has no valid node; nothing changed")
        state = sv.get("state")
        if not isinstance(state, str) or state not in _HA_SERVICE_STATES:
            raise PveError(f"HA service {sid} has an unknown state {state!r}; nothing changed")
        managed.add(int(match.group(2)))
        if sv["node"] == node and state not in _HA_INACTIVE:
            here.append(sid)
    queued = await _queued_maintenance_nodes()
    now = time.time()
    states = _ha_node_states(status, now)
    if states is None:
        raise PveError("HA CRM status is missing, stale or malformed; nothing changed")
    requests = _ha_requests(ms, queued)
    for name, state in states.items():
        if state == "online":
            states[name] = "pending" if requests[name] else "online"
    ms = dict(ms)
    ms["node_status"] = states
    lrms = status.get("lrm_status")
    ms["_ha_lrm_timestamps"] = {
        name: lrm.get("timestamp") for name, lrm in (lrms if isinstance(lrms, dict) else {}).items()
        if isinstance(lrm, dict)}
    ms["_maintenance_requests_supported"] = True
    return ms, sorted(here), managed


async def _running_guests(node: str, skip: Set[int]) -> List[Tuple[int, str]]:
    """Running, non-template qemu VMs and LXC containers on ``node`` that HA does not manage.

    Built on running_guests_strict: an unreadable or malformed guest list raises
    PveError instead of reading as "no guests", so a shutdown never runs on a guess."""
    guests = await running_guests_strict(node)
    if guests is None:
        raise PveError(f"could not list the guests on {node}; nothing changed")
    out: List[Tuple[int, str]] = []
    for guest in guests:  # "qemu:101" / "lxc:200"
        kind, vmid = guest.split(":", 1)
        if int(vmid) not in skip:
            out.append((int(vmid), kind))
    return sorted(out)


# After a disable, guests return only once HA reports this node's own state as online.
# The poll budget is 40 s; slow vendor calls or guest restoration can still exceed the relay timeout.
_HA_ONLINE_TIMEOUT_S = 40
_HA_ONLINE_POLL_S = 2


def _require_members_online(ms: Dict[str, Any], nodes: List[str]) -> None:
    """Raise PveError unless every named cluster node reads ``online`` in HA ``node_status``.

    A node already in maintenance (this one included), a node with no entry, or any other
    state refuses, so a preflight never starts or enables on a cluster that is not fully
    online. ``ms`` is a manager status that _ha_state has already validated."""
    states = ms["node_status"]
    bad = [n for n in nodes if states.get(n) != "online"]
    if bad:
        raise PveError(f"HA node state is not online for {', '.join(bad)}; nothing changed")


def _require_direct_enable_states(ms: Dict[str, Any], node: str, peers: List[str]) -> None:
    """Raise PveError unless this node reads ``online`` or ``maintenance`` and every non-target peer
    reads ``online``. ``maintenance`` on this node is the idempotent legacy case and stays allowed;
    any other local state, such as ``unknown``, is refused before ha-manager changes anything."""
    local = ms["node_status"].get(node)
    if local not in ("online", "maintenance"):
        raise PveError(f"local HA node state is {local!r}; nothing changed")
    _require_members_online(ms, peers)


async def _no_unrestored_guests() -> None:
    """Raise PveError while durable shutdown records exist. Every member reading online is not
    recovery by itself: guests shut down for an earlier maintenance must be restored by disable first."""
    if await asyncio.to_thread(_load_shutdown):
        raise PveError("guests shut down for an earlier maintenance are not restored; run disable first")


async def _wait_local_ha_online(node: str, after: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """The fresh HA manager status, once it reads this node's own state as exactly ``online``;
    ``None`` when that is not verified within 40 s, polled every 2 s. A flag that is merely not
    ``maintenance``, or an unreadable HA status, does not count: the caller then keeps the guests
    shut down and reports an error. After a disable, the local LRM must publish newer evidence
    than dispatch and the previous observation; the integer timestamp may need another tick."""
    deadline = time.monotonic() + _HA_ONLINE_TIMEOUT_S
    while True:
        try:
            ms = (await _ha_state(node))[0]
            stamp = ms.get("_ha_lrm_timestamps", {}).get(node)
            if (ms["node_status"].get(node) == "online"
                    and (after is None or (type(stamp) in (int, float) and stamp > after))):
                return ms
        except PveError:
            pass  # unreadable for now: keep polling until the deadline
        if time.monotonic() >= deadline:
            return None
        await asyncio.sleep(_HA_ONLINE_POLL_S)


async def _verify_ha_boot(node: str) -> bool:
    """Verify legacy, unrecorded actions without mutating HA or blocking status RPCs.

    Take the baseline after a clear queue probe, then observe a later publication from the
    same CRM and a newer local LRM publication. An enable consumed before the probe cannot hide
    in the live CRM's unpublished cycle. Freeze the LRM floor instead of chasing heartbeats."""
    global _ha_boot_verified
    deadline = time.monotonic() + _HA_ONLINE_TIMEOUT_S
    # Baseline only after the queue probe, so an earlier unpublished CRM cycle cannot suffice.
    probe = (await _ha_state(node))[0]
    if probe["node_status"].get(node) != "online":
        return False
    baseline = (await _ha_state(node))[0]
    if baseline["node_status"].get(node) != "online":
        return False
    master, stamp = baseline["master_node"], baseline["timestamp"]
    floor: Optional[float] = None
    # CRM failover resets the witness; a later local publication must follow that witness.
    while time.monotonic() < deadline:
        ms = (await _ha_state(node))[0]
        if ms["node_status"].get(node) != "online":
            return False
        if ms["master_node"] != master:
            master, stamp, floor = ms["master_node"], ms["timestamp"], None
        elif floor is None and ms["timestamp"] > stamp:
            floor = max(time.time(), ms["_ha_lrm_timestamps"].get(node, 0))
        if (floor is not None and ms["node_status"].get(node) == "online"
                and ms["_ha_lrm_timestamps"].get(node, 0) > floor):
            final = (await _ha_state(node))[0]
            if (final["master_node"] == master and final["timestamp"] >= ms["timestamp"]
                    and final["node_status"].get(node) == "online"
                    and final["_ha_lrm_timestamps"].get(node, 0) > floor):
                _ha_boot_verified = True
                return True
        await asyncio.sleep(_HA_ONLINE_POLL_S)
    return False


def _start_ha_boot_verification(node: str) -> None:
    """Start one bounded read-only verifier; failed attempts remain visible and may be retried."""
    global _ha_boot_task
    if _ha_boot_task is not None:
        if not _ha_boot_task.done():
            return
    _ha_boot_task = asyncio.create_task(_verify_ha_boot(node))
    _ha_boot_task.add_done_callback(_ha_boot_finished)


def _ha_boot_finished(task: "asyncio.Task") -> None:
    """Retrieve and log background verification failures instead of hiding task exceptions."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning("HA startup verification failed: %s", task.exception())


async def _no_longer_running_locally(node: str, vmid: int, kind: str) -> bool:
    """True only when a fresh local guest list shows guest ``kind``/``vmid`` is no longer running
    on ``node`` (moved away or stopped; a stopped guest needs no migration or shutdown). Missing
    or empty config alone never proves this, and an unreadable list proves nothing, so the
    caller keeps its fail-closed error."""
    try:
        return (vmid, kind) not in await _running_guests(node, set())
    except PveError:
        return False


async def _cluster_view(expect_node: Optional[str] = None, *,
                        require_online_peers: bool = False,
                        include_offline_peers: bool = False,
                        require_complete_membership: bool = False) -> Tuple[str, bool, List[str]]:
    """``(local node name, clustered, online peer names)`` from ONE ``/cluster/status`` read.

    By default offline peers are filtered out (drain migration only targets online peers). With
    ``require_online_peers`` a peer whose topology row says ``online: 0`` is refused instead, so
    a caller that promises "every other node is online" never silently omits one.

    Fail-closed: raises PveError when the read fails or is malformed, has an unknown row,
    has no single named local node, is ambiguous, or (with ``expect_node``) names another
    local node. A peer must carry a string name and an explicit online flag, so "no peers"
    is only ever the answer of a valid reply, never of a failed or partial one."""
    rows = await _pvesh_json("/cluster/status")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise PveError("could not read this host's cluster status; nothing changed")
    if any(r.get("type") not in ("node", "cluster") for r in rows):
        raise PveError("cluster status has an unknown row; nothing changed")
    nodes = [r for r in rows if r.get("type") == "node"]
    clusters = [r for r in rows if r.get("type") == "cluster"]
    names = [r.get("name") for r in nodes]
    if not all(valid_node_name(name) for name in names) or len(set(names)) != len(names):
        raise PveError("cluster status has invalid or duplicate node names; nothing changed")
    local = [r for r in nodes if r.get("local") in (1, True)]
    if len(local) != 1 or not isinstance(local[0].get("name"), str) or not local[0]["name"]:
        raise PveError("cluster status has no single local node with a name; nothing changed")
    name = local[0]["name"]
    if expect_node is not None and name != expect_node:
        raise PveError(f"cluster status names {name}, not {expect_node}; nothing changed")
    if not clusters and len(nodes) == 1:
        clustered = False
    elif len(clusters) == 1:
        clustered = True
    else:
        raise PveError("cluster status is ambiguous; nothing changed")
    if require_complete_membership and (
            not clustered or type(clusters[0].get("nodes")) is not int
            or clusters[0]["nodes"] != len(nodes)):
        raise PveError("cluster membership count is unavailable or inconsistent")
    peers: List[str] = []
    for r in nodes:
        if r is local[0]:
            continue
        pname, online = r.get("name"), r.get("online")
        if type(online) not in (int, bool) or online not in (0, 1):
            raise PveError("cluster status has a peer row that is unnamed, duplicated or has no "
                           "online flag; nothing changed")
        if online in (1, True):
            peers.append(pname)
        elif require_online_peers:
            raise PveError(f"cluster status shows {pname} offline; nothing changed")
        elif include_offline_peers:
            peers.append(pname)
    return name, clustered, sorted(peers)


async def _maintenance_topology() -> Tuple[str, bool, List[str]]:
    """``(this host's node name, clustered, all member names)`` for maintenance, fail-closed.

    The local row's name must also be the one ``local_node_name()`` reports, so an
    ha-manager call can never be aimed at a different node than this host."""
    name, clustered, peers = await _cluster_view(include_offline_peers=True)
    here = await local_node_name()
    if name != here:
        raise PveError(f"cluster status names {name}, but this host reads as {here}; nothing changed")
    return name, clustered, sorted([name] + peers)


async def _maintenance_blockers(node: str, *, local_only: bool = False,
                                all_active_tasks: bool = False) -> List[Dict[str, Any]]:
    """Find VM locks and backup or snapshot-deletion tasks on the chosen nodes."""
    _, _, peers = await _cluster_view(node)
    rows = await _pvesh_json("/cluster/resources")
    if not isinstance(rows, list):
        raise PveError("cannot read cluster resources for maintenance preflight")
    guests = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise PveError("malformed cluster resource during maintenance preflight")
        if row["type"] not in ("qemu", "lxc"):
            continue
        vmid, owner = row.get("vmid"), row.get("node")
        if type(vmid) is not int or vmid <= 0 or not valid_node_name(owner) or vmid in seen:
            raise PveError("malformed or duplicate VM during maintenance preflight")
        seen.add(vmid)
        if not local_only or owner == node:
            guests.append((owner, row["type"], vmid))

    limit = asyncio.Semaphore(8)

    async def vm_lock(owner: str, kind: str, vmid: int) -> Optional[Dict[str, Any]]:
        """Read one VM config without treating a failed read as unlocked."""
        async with limit:
            config = await _pvesh_json(f"/nodes/{owner}/{kind}/{vmid}/config")
        if not isinstance(config, dict):
            raise MaintenanceConfigReadError(owner, kind, vmid)
        lock = config.get("lock")
        if lock is None and "lock" not in config:
            return None
        if not isinstance(lock, str) or not lock.strip():
            raise PveError(f"{kind} {vmid} has a malformed lock")
        return {"type": "lock", "node": owner, "kind": kind, "vmid": vmid, "lock": lock}

    async def active_tasks(owner: str) -> List[Dict[str, Any]]:
        """Read all active node tasks, refusing a truncated or malformed reply."""
        async with limit:
            rc, out, _ = await _run(
                ["pvesh", "get", f"/nodes/{owner}/tasks", "--source", "active",
                 "--limit", "1000", "--output-format", "json"], check=False, timeout=30)
        if rc != 0:
            raise PveError(f"cannot read active tasks on {owner}")
        try:
            tasks = json.loads(out)
        except (ValueError, UnicodeDecodeError) as e:
            raise PveError(f"malformed active tasks on {owner}") from e
        if not isinstance(tasks, list) or len(tasks) >= 1000:
            raise PveError(f"active tasks on {owner} are malformed or truncated")
        found = []
        for task in tasks:
            if not isinstance(task, dict) or not isinstance(task.get("type"), str) \
                    or not isinstance(task.get("status"), str):
                raise PveError(f"malformed active task on {owner}")
            # The active task list uses "RUNNING"; individual task status uses "running".
            if all_active_tasks or (task["status"] == "RUNNING" and task["type"] in (
                "vzdump", "qmdelsnapshot", "vzdelsnapshot"
            )):
                found.append({"type": "task", "node": owner, "task": task["type"]})
        return found

    locks, tasks = await asyncio.gather(
        asyncio.gather(*(vm_lock(*guest) for guest in guests)),
        asyncio.gather(*(active_tasks(owner) for owner in ([node] if local_only else [node, *peers]))),
    )
    return [lock for lock in locks if lock] + [task for group in tasks for task in group]


async def diagnostic_response(operation: Coroutine[Any, Any, Dict[str, Any]], *,
                              timeout: float, description: str) -> Dict[str, Any]:
    """Return sanitized errors for advisory diagnostic commands."""
    try:
        return await asyncio.wait_for(operation, timeout=timeout)
    except asyncio.TimeoutError:
        return {"status": "ERROR", "message": f"{description} timed out"}
    except Exception as exc:
        logger.warning("%s failed (%s)", description, type(exc).__name__)
        return {"status": "ERROR", "message": f"{description} unavailable"}


async def safety_evidence() -> Dict[str, Any]:
    """Sample read-only local evidence; callers must combine it with every peer's evidence."""
    started = time.monotonic()
    sampled_at = time.time()
    node, clustered, members = await _maintenance_topology()
    if not clustered:
        raise PveError("standalone topology is unverified")
    _, _, peers = await _cluster_view(
        node, require_online_peers=True, require_complete_membership=True)
    if sorted([node, *peers]) != members:
        raise PveError("cluster membership changed during safety check")

    async def local_flags() -> Dict[str, Any]:
        """Read the same durable and in-memory maintenance state used by the guards."""
        records = await asyncio.to_thread(_load_shutdown)
        return {
            "maintenance_intent_pending": await asyncio.to_thread(_load_maintenance_intent, node),
            "startup_recovery_verified": _ha_boot_verified if clustered else None,
            "maintenance_busy": _maintenance_mutating,
            "draining": _drain_active(),
            "drain_failed": bool(_drain_failure() or _drain_abort or _drain_was_aborted()),
            "drain_failure_detail": _drain_failure_detail(node),
            "shutdown_pending": bool(records),
            "shutdown_unresolved": any(record.get("ha_phase") != "stopped" for record in records),
            "preflight_active": bool(_preflight_starting or
                                     (_preflight_task is not None and not _preflight_task.done())),
        }

    before = await local_flags()
    blockers = await _maintenance_blockers(node, local_only=True)
    guests = await running_guests_strict(node)
    if guests is None:
        raise PveError(f"could not list the guests on {node}")
    ha_states = (await _ha_state(node))[0]["node_status"] if clustered else None
    if clustered and set(ha_states) != set(members):
        raise PveError("HA states do not cover the cluster membership")
    if await _maintenance_topology() != (node, clustered, members):
        raise PveError("cluster membership changed during safety check")
    _, _, peers = await _cluster_view(
        node, require_online_peers=True, require_complete_membership=True)
    if sorted([node, *peers]) != members:
        raise PveError("cluster membership changed during safety check")
    after = await local_flags()
    if before != after:
        raise PveError("maintenance state changed during safety check")
    return {"status": "SUCCESS", "schema": "pxmx-safety-evidence-v1", "node": node,
            "clustered": clustered, "cluster_members": members, "ha_states": ha_states,
            **after, "running_guests": guests, "blockers": blockers,
            "sampled_at": sampled_at, "elapsed_seconds": time.monotonic() - started}


async def evac_observation() -> Dict[str, Any]:
    """Observe local guest and migration counts without attributing them to a drain."""
    started = time.monotonic()
    sampled_at = time.time()
    node, clustered, members = await _maintenance_topology()
    guests = await running_guests_strict(node)
    if (guests is None or len(guests) >= 1000 or len(set(guests)) != len(guests)
            or any(re.fullmatch(r"(?:qemu|lxc):[1-9][0-9]{0,8}", guest) is None
                   for guest in guests)):
        raise PveError("local guest inventory is unavailable or ambiguous")
    rc, out, _ = await _run(
        ["pvesh", "get", f"/nodes/{node}/tasks", "--source", "active",
         "--limit", "1000", "--output-format", "json"], check=False, timeout=30)
    if rc != 0:
        raise PveError("local active tasks are unavailable")
    try:
        tasks = json.loads(out)
    except (ValueError, UnicodeDecodeError) as exc:
        raise PveError("local active tasks are malformed") from exc
    if not isinstance(tasks, list) or len(tasks) >= 1000:
        raise PveError("local active tasks are malformed or truncated")
    migrations = set()
    for task in tasks:
        if (not isinstance(task, dict) or not isinstance(task.get("type"), str)
                or not isinstance(task.get("status"), str)):
            raise PveError("local active task is malformed")
        if task["type"] not in ("qmigrate", "vzmigrate"):
            continue
        upid = task.get("upid")
        guest_id = task.get("id")
        upid_pattern = (rf"UPID:{re.escape(node)}:[0-9A-Fa-f]+:[0-9A-Fa-f]+:"
                        rf"[0-9A-Fa-f]+:{task['type']}:([1-9][0-9]{{0,8}}):[^:\s]+:")
        match = re.fullmatch(upid_pattern, upid) if isinstance(upid, str) and len(upid) <= 512 else None
        if (task["status"] != "RUNNING" or not isinstance(upid, str)
                or not isinstance(guest_id, str) or match is None
                or match.group(1) != guest_id or upid in migrations):
            raise PveError("local migration task is malformed or ambiguous")
        migrations.add(upid)
    if await _maintenance_topology() != (node, clustered, members):
        raise PveError("cluster membership changed during evacuation observation")
    return {"status": "SUCCESS", "schema": "pxmx-evac-observation-v1",
            "node": node, "sampled_at": sampled_at, "elapsed_seconds": time.monotonic() - started,
            "running_guest_count": len(guests), "observed_migration_count": len(migrations),
            "task_binding": "unbound", "progress": "unknown", "terminal": "unknown",
            "drain_failure_detail": _drain_failure_detail(node), "reboot_authorized": False}


async def drain_recheck() -> Dict[str, Any]:
    """Recheck a proven read-only drain failure without changing the failure or recovery records."""
    started = time.monotonic()
    sampled_at = time.time()
    task = _drain_task
    if (task is None or not task.done() or task.cancelled()
            or not isinstance(task.exception(), DrainInventoryError)):
        raise PveError("drain failure provenance is absent or not recheckable")
    before = await safety_evidence()
    node, members = before["node"], before["cluster_members"]
    if await _maintenance_blockers(node, all_active_tasks=True):
        raise PveError("cluster locks or active tasks remain")
    after = await safety_evidence()
    states = after["ha_states"]
    if (_drain_task is not task or _drain_abort or _maintenance_mutating
            or after["node"] != node or after["cluster_members"] != members
            or before["ha_states"] != states
            or before["maintenance_intent_pending"] != after["maintenance_intent_pending"]):
        raise PveError("drain, topology or maintenance state changed during recheck")
    if (not isinstance(states, dict) or states.get(node) != "maintenance"
            or any(states.get(peer) != "online" for peer in members if peer != node)):
        raise PveError("target maintenance or peer online state is not verified")
    if any(sample["shutdown_pending"] for sample in (before, after)):
        raise PveError("shutdown recovery records require reconciliation")
    if any(sample["running_guests"] for sample in (before, after)):
        raise PveError("guests are still running on the target")
    if (any(sample[field] for sample in (before, after) for field in (
            "maintenance_busy", "draining", "preflight_active", "blockers"))
            or any(sample["startup_recovery_verified"] is not True for sample in (before, after))):
        raise PveError("maintenance work, blockers or startup recovery are unresolved")
    return {"status": "SUCCESS", "schema": "pxmx-drain-recheck-v1", "node": node,
            "cluster_members": members, "ha_states": states,
            "maintenance_intent_pending": after["maintenance_intent_pending"],
            "reboot_authorized": False,
            "sampled_at": sampled_at, "elapsed_seconds": time.monotonic() - started}


# HA service states that mean HA itself is moving a guest off its node.
_HA_MIGRATING = frozenset({"migrate", "relocate"})
# HA service-id prefix for each guest kind, so a "ct:" entry never matches a qemu lock.
_HA_KIND_PREFIX = {"qemu": "vm", "lxc": "ct"}


async def _drain_blockers(node: str, target: int) -> List[Dict[str, Any]]:
    """Blockers that stop a maintenance drain on ``node`` before it acts on guest ``target``:
    ``_maintenance_blockers`` minus the ``migrate`` lock HA sets while it moves a guest off
    this node.

    Any blocker on ``target`` itself is always kept: the drain is about to shut down or
    migrate that guest, so its own lock, even a ``migrate`` lock, must never be ignored.
    Any other lock is dropped only when all of these hold: it is a VM or CT lock owned by
    ``node``, the lock is exactly ``migrate``, and fresh strict HA status lists that same
    guest on ``node`` in state ``migrate`` or ``relocate``. Every other lock, every task,
    and any HA read error (which raises, so the drain fails closed) still blocks. HA status
    is read only when a migrate lock needs proof, and at most once per call."""
    ha = None  # fresh HA manager status, read lazily
    kept = []
    try:
        blockers = await _maintenance_blockers(node)
    except PveError as exc:
        raise DrainInventoryError(str(exc)) from exc
    for item in blockers:
        if item.get("vmid") == target:
            kept.append(item)  # never exempt the guest the drain is about to act on
            continue
        prefix = _HA_KIND_PREFIX.get(item.get("kind"))
        if (item["type"] == "lock" and item["lock"] == "migrate" and item["node"] == node
                and prefix is not None):
            if ha is None:
                ha = (await _ha_state(node))[0]
            service = ha["service_status"].get(f"{prefix}:{item['vmid']}")
            # Keep the lock unless HA says this same guest is moving away from this node.
            if (isinstance(service, dict) and service.get("node") == node
                    and service.get("state") in _HA_MIGRATING):
                continue
        kept.append(item)
    return kept


async def _unlock_maintenance_vms(node: str, expired: List[Dict[str, Any]], *,
                                  check=None) -> None:
    """Unlock expired local QEMU locks after rechecking the VM and lock."""
    for entry in expired:
        if (entry.get("type") != "lock" or entry.get("node") != node
                or entry.get("kind") != "qemu" or type(entry.get("vmid")) is not int
                or entry["vmid"] <= 0 or not isinstance(entry.get("lock"), str)
                or not entry["lock"].strip()):
            raise PveError("cannot automatically unlock a remote or invalid VM lock")
    for entry in expired:
        vmid = entry["vmid"]
        current = await _maintenance_blockers(node)
        matches = [item for item in current if item.get("type") == "lock"
                   and item.get("vmid") == vmid]
        if not matches:
            continue
        if matches != [entry]:
            raise PveError(f"qemu {vmid}: lock or owner changed; wait again")
        if check:
            check()
        logger.warning("maintenance: unlocking qemu %s after one hour (lock: %s)",
                       vmid, entry["lock"])
        rc, _, err = await _run(["qm", "unlock", str(vmid)], check=False, timeout=30)
        if rc != 0:
            raise PveError(f"qemu {vmid}: unlock failed: {err.decode(errors='replace')[:200]}")
        current = await _maintenance_blockers(node)
        if any(item.get("type") == "lock" and item.get("vmid") == vmid for item in current):
            raise PveError(f"qemu {vmid}: lock remains after unlock")


async def _wait_maintenance_blockers(node: str, *, check=None,
                                     local_unlock_only: bool = False, authorize=None) -> None:
    """Wait for backups, snapshot deletions and locks before maintenance."""
    first_seen: Dict[Tuple[Any, ...], float] = {}
    started = time.monotonic()
    while True:
        (check or _check_abort)()
        blockers = (await _maintenance_blockers(node, local_only=True) if local_unlock_only
                    else await _maintenance_blockers(node))
        if check:
            check()
        if not blockers:
            return
        now = time.monotonic()
        locks = [item for item in blockers if item["type"] == "lock"]
        keys = {(item["node"], item["kind"], item["vmid"], item["lock"]) for item in locks}
        first_seen = {key: first_seen.get(key, now) for key in keys}
        expired = [item for item in locks if now - first_seen[
            (item["node"], item["kind"], item["vmid"], item["lock"])] >= _LOCK_TIMEOUT_S
            and (not local_unlock_only or item["node"] == node)]
        if expired:
            if authorize:
                await authorize()
            if check:
                await _unlock_maintenance_vms(node, expired, check=check)
            else:
                await _unlock_maintenance_vms(node, expired)
            continue
        if not locks and now - started >= _LOCK_TIMEOUT_S:
            raise PveError("backup or snapshot deletion is still running after one hour")
        await asyncio.sleep(_LOCK_POLL_S)


def _check_preflight_lease() -> None:
    """Stop before unlocking if the coordinating hub stopped polling."""
    if _preflight_cancelled or time.monotonic() - _preflight_heartbeat > _PREFLIGHT_LEASE_S:
        raise PveError("maintenance preflight cancelled or coordinator disconnected")
    if _drain_active():
        raise PveError("maintenance drain is already running")


async def _await_preflight_unlock() -> None:
    """Wait for the hub to reauthorize this node before unlocking."""
    global _preflight_unlock_pending, _preflight_unlock_granted
    _preflight_unlock_pending = True
    _preflight_unlock_granted = False
    try:
        while not _preflight_unlock_granted:
            _check_preflight_lease()
            await asyncio.sleep(1)
        _check_preflight_lease()
    finally:
        _preflight_unlock_pending = False
        _preflight_unlock_granted = False


async def _run_maintenance_preflight(node: str, cluster: str, nodes: List[str]) -> None:
    """Wait for blockers without holding a relay request open for an hour."""
    await _wait_maintenance_blockers(node, check=_check_preflight_lease, local_unlock_only=True,
                                     authorize=_await_preflight_unlock)
    _, _, peers = await _cluster_view(node)
    info = await cluster_info()
    if info.get("name") != cluster or sorted([node, *peers]) != nodes \
            or info.get("nodes") != len(nodes):
        raise PveError("cluster topology changed during maintenance preflight")
    # Ready only while every member still reads online: a node that entered maintenance meanwhile refuses.
    _require_members_online((await _ha_state(node))[0], nodes)
    await _no_unrestored_guests()
    _check_preflight_lease()


async def _maintenance_preflight(action: str) -> Dict[str, Any]:
    """Start, poll or cancel one uniquely identified preflight."""
    global _preflight_task, _preflight_id, _preflight_heartbeat, _preflight_cancelled
    global _preflight_starting
    global _preflight_unlock_granted
    global _preflight_node, _preflight_cluster, _preflight_nodes
    match = re.fullmatch(r"preflight-(start|status|cancel|unlock):([0-9a-f]{32})", action)
    if not match:
        return {"status": "ERROR", "message": "invalid maintenance preflight action"}
    verb, request_id = match.groups()
    running = _preflight_task is not None and not _preflight_task.done()
    if verb == "start" and request_id != _preflight_id:
        if running or _preflight_starting:
            return {"status": "ERROR", "message": "another maintenance preflight is running"}
        if _drain_active() or _drain_abort or _drain_failure():
            return {"status": "ERROR", "message": "an existing maintenance drain must be resolved first"}
        _preflight_starting = True
        try:
            node, clustered, _ = await _maintenance_topology()
            _, _, peers = await _cluster_view(node)
            info = await cluster_info()
            nodes = sorted([node, *peers])
            if not clustered or not info.get("name") or info.get("nodes") != len(nodes):
                return {"status": "ERROR", "message": "cluster topology is incomplete or a node is offline"}
            # Refuse when any member, this node included, is already in HA maintenance or unreadable.
            try:
                _require_members_online((await _ha_state(node))[0], nodes)
                if await asyncio.to_thread(_load_maintenance_intent, node):
                    raise PveError("an earlier maintenance enable is unresolved; run disable first")
                await _no_unrestored_guests()
            except PveError as e:
                return {"status": "ERROR", "message": str(e)}
            if _preflight_task is not None and not _preflight_task.cancelled():
                _preflight_task.exception()
            _preflight_id = request_id
            _preflight_node, _preflight_cluster, _preflight_nodes = node, info["name"], nodes
            _preflight_cancelled = False
            _preflight_heartbeat = time.monotonic()
            _preflight_task = asyncio.create_task(_run_maintenance_preflight(node, info["name"], nodes))
        finally:
            _preflight_starting = False
    elif request_id != _preflight_id or _preflight_task is None:
        return {"status": "ERROR", "message": "maintenance preflight not found; start again"}
    if verb == "cancel":
        _preflight_cancelled = True
        return {"status": "SUCCESS", "preflight": "cancelling" if running else "cancelled"}
    _preflight_heartbeat = time.monotonic()
    details = {"node": _preflight_node, "cluster": _preflight_cluster, "nodes": _preflight_nodes}
    if verb == "unlock":
        if not running or not _preflight_unlock_pending or _preflight_cancelled:
            return {"status": "ERROR", "message": "no expired maintenance lock awaiting authorization"}
        _preflight_unlock_granted = True
    if not _preflight_task.done():
        state = "unlock-required" if _preflight_unlock_pending and not _preflight_unlock_granted else "running"
        return {"status": "SUCCESS", "preflight": state, **details}
    if _preflight_task.cancelled():
        return {"status": "ERROR", "message": "maintenance preflight was interrupted"}
    error = _preflight_task.exception()
    if error:
        return {"status": "ERROR", "message": f"maintenance preflight failed: {error}"}
    if _preflight_cancelled:
        return {"status": "ERROR", "message": "maintenance preflight was cancelled"}
    return {"status": "SUCCESS", "preflight": "ready", **details}


async def _drain_ha_pci(node: str, managed: Set[int], *, check_locks: bool = False) -> None:
    """Stop running HA-managed PCI VMs after the node enters maintenance."""
    for vmid, kind in await _running_guests(node, set()):
        if kind != "qemu" or vmid not in managed:
            continue
        text = await _vm_config_text(vmid, kind)
        if text is None or not _live_config_text(text).strip():
            # An empty config can mean the guest migrated away since the snapshot above.
            if await _no_longer_running_locally(node, vmid, kind):
                logger.warning("maintenance: qemu %s is no longer running on %s during the drain; skipped",
                               vmid, node)
                continue
            raise PveError(f"cannot read the live config of qemu {vmid}; drain stopped")
        if not _has_pci_passthrough(text):
            continue
        if check_locks and await _drain_blockers(node, vmid):
            raise PveError("maintenance blockers appeared during drain; restart preflight")
        deadline = time.monotonic() + 180
        moved = False
        while True:
            _check_abort()
            ms, _, current_managed = await _ha_state(node)
            if vmid not in current_managed:
                raise PveError(f"vm:{vmid}: HA resource disappeared; drain stopped")
            service = ms["service_status"].get(f"vm:{vmid}", {})
            if service.get("node") != node:
                # HA says the guest is elsewhere: skip it only when a fresh local list shows it is
                # no longer running here.
                if await _no_longer_running_locally(node, vmid, kind):
                    moved = True
                    break
                raise PveError(f"vm:{vmid}: HA resource moved; drain stopped")
            if (ms.get("node_status") or {}).get(node) == "maintenance":
                break
            if time.monotonic() >= deadline:
                raise PveError(f"{node}: HA maintenance did not become active")
            await asyncio.sleep(5)
        if moved:
            continue  # proven to have left this node: nothing to shut down here
        # Fail closed: only a normal `started` HA service may be shut down. Error, freeze,
        # recovery or a transition would make the shutdown refused or queued for later.
        if service.get("state") != "started":
            raise PveError(f"vm:{vmid}: HA state is {service.get('state')!r}; shutdown refused")
        if (vmid, kind) not in await _running_guests(node, set()):
            continue
        # The HA wait above may have run for minutes: re-check before recording or stopping.
        # Checking before the record is written keeps a newly found blocker from leaving a pending record.
        if check_locks and await _drain_blockers(node, vmid):
            raise PveError("maintenance blockers appeared during drain; restart preflight")
        # The blocker check above awaited: a disable that arrived meanwhile must stop before any record is written.
        _check_abort()
        records = await asyncio.to_thread(_load_shutdown)
        if any(item["vmid"] == vmid for item in records):
            raise PveError(f"vm:{vmid}: an earlier maintenance record exists")
        records.append({"vmid": vmid, "kind": kind, "ha_phase": "stop_pending"})
        await asyncio.to_thread(_save_shutdown, records)
        _check_abort()
        rc, _, _ = await _run(["qm", "shutdown", str(vmid)], check=False, timeout=120)
        if rc != 0:
            raise PveError(f"vm:{vmid}: HA shutdown failed or is unresolved")
        deadline = time.monotonic() + 180
        while True:
            _check_abort()
            ms, active, _ = await _ha_state(node)
            service = ms["service_status"].get(f"vm:{vmid}", {})
            if service.get("node") != node:
                raise PveError(f"vm:{vmid}: HA resource moved after shutdown")
            if (service.get("state") == "stopped" and f"vm:{vmid}" not in active
                    and await _guest_state(vmid, kind) == "stopped"):
                break
            if time.monotonic() >= deadline:
                raise PveError(f"vm:{vmid}: HA shutdown outcome is unresolved")
            await asyncio.sleep(5)
        records[-1]["ha_phase"] = "stopped"
        await asyncio.to_thread(_save_shutdown, records)


async def _drain_node(node: str, clustered: bool, skip: Set[int], *,
                      check_locks: bool = False, require_maintenance: bool = False) -> None:
    """Move every running non-HA guest off this host: live-migrate to another
    cluster node when possible, otherwise shut it down gracefully (forced only
    if that times out) and remember it so maintenance-off starts it again."""
    peers: List[str] = []
    if clustered:
        # Re-read the topology before moving anything. An unreadable, malformed or ambiguous
        # answer raises here, so the drain stops with no guest touched; it never reads as "no peers".
        _name, still_clustered, peers = await _cluster_view(node)
        if not still_clustered:
            raise PveError("this host no longer reads as clustered; drain stopped before any guest was touched")
        if require_maintenance:
            deadline = time.monotonic() + 180
            while True:
                _check_abort()
                state, _, _ = await _ha_state(node)
                if (state.get("node_status") or {}).get(node) == "maintenance":
                    break
                if time.monotonic() >= deadline:
                    raise PveError(f"{node}: HA maintenance did not become active")
                await asyncio.sleep(5)
    if clustered and skip:
        await _drain_ha_pci(node, skip, check_locks=check_locks)
    shut = await asyncio.to_thread(_load_shutdown)
    for i, (vmid, kind) in enumerate(await _running_guests(node, skip)):
        _check_abort()  # disable asked the drain to stop: start nothing more
        tool = "qm" if kind == "qemu" else "pct"
        if check_locks and await _drain_blockers(node, vmid):
            raise PveError("maintenance blockers appeared during drain; restart preflight")
        # Classify a qemu guest from its live config before touching it. A missing
        # or empty config is unreadable, not "no PCI": the drain stops, and the
        # guest is neither moved nor stopped.
        passthrough = False
        if kind == "qemu":
            text = await _vm_config_text(vmid, "qemu")
            if text is None or not _live_config_text(text).strip():
                # An empty config can mean the guest migrated away since the snapshot above.
                if await _no_longer_running_locally(node, vmid, kind):
                    logger.warning("maintenance: qemu %s is no longer running on %s during the drain; "
                                   "skipped", vmid, node)
                    continue
                raise PveError(f"cannot read the live config of qemu {vmid}; drain stopped")
            passthrough = _has_pci_passthrough(text)
        # Shut down PCI VMs as requested; non-PCI guests still try migration.
        if peers and not passthrough:
            # The config read above may have awaited: re-check before moving the guest.
            _check_abort()
            if check_locks and await _drain_blockers(node, vmid):
                raise PveError("maintenance blockers appeared during drain; restart preflight")
            # The blocker check above awaited: a disable that arrived meanwhile must stop the migration.
            _check_abort()
            rc, _, _ = await _run(
                [tool, "migrate", str(vmid), peers[i % len(peers)],
                 "--online" if kind == "qemu" else "--restart"],
                check=False, timeout=1800)
            if rc == 0:
                logger.warning("maintenance: %s %s migrated away", kind, vmid)
                continue
        if require_maintenance and not passthrough:
            raise PveError(f"{kind} {vmid}: could not migrate; drain stopped")
        # A migration that failed must not turn into a shutdown after an abort.
        _check_abort()
        # A failed migration or config read may have awaited: check before persisting the
        # shutdown intent, so a newly found blocker leaves no pending record behind.
        if check_locks and await _drain_blockers(node, vmid):
            raise PveError("maintenance blockers appeared during drain; restart preflight")
        # The blocker check above awaited: a disable that arrived meanwhile must stop before the intent is written.
        _check_abort()
        # Persist the restart intent before stopping anything: if the state cannot
        # be written, the guest keeps running. The write runs in a thread, so an
        # abort may arrive meanwhile; check again before the shutdown starts.
        shut = await asyncio.to_thread(_with_intent, shut, vmid, kind)
        _check_abort()
        rc, _, _ = await _run([tool, "shutdown", str(vmid), "--timeout", str(_SHUTDOWN_TIMEOUT_S)],
                              check=False, timeout=_SHUTDOWN_TIMEOUT_S + 60)
        if rc != 0:
            # The graceful shutdown failed. An abort requested meanwhile stops here: the
            # intent stays recorded, and no hard stop is issued for a guest disable asked us to leave alone.
            _check_abort()
            if require_maintenance or not passthrough:
                raise PveError(f"{kind} {vmid}: graceful shutdown failed; force-off not approved")
            # The failed shutdown may have awaited: re-check before a hard stop. The intent
            # recorded above stays, so maintenance-off still restarts the guest.
            if check_locks and await _drain_blockers(node, vmid):
                raise PveError("maintenance blockers appeared during drain; restart preflight")
            # The blocker check above awaited: a disable that arrived meanwhile must stop the hard stop.
            _check_abort()
            rc, _, _ = await _run([tool, "stop", str(vmid)], check=False, timeout=120)
            if rc != 0:
                # The record stays, so maintenance-off still tries to start the guest.
                raise PveError(f"{kind} {vmid}: shutdown and stop both failed; restart record kept")
        logger.warning("maintenance: %s %s could not move — shut down", kind, vmid)


async def _guest_state(vmid: int, kind: str) -> str:
    """``running`` or ``stopped`` for a guest, from ``qm``/``pct status``. A nonzero
    exit or any other status raises PveError, so the caller keeps the guest's record."""
    tool = "qm" if kind == "qemu" else "pct"
    rc, out, _ = await _run([tool, "status", str(vmid)], check=False, timeout=60)
    m = re.search(r"(?m)^status:\s*(\S+)\s*$", out.decode(errors="replace")) if rc == 0 else None
    if m and m.group(1) in ("running", "stopped"):
        return m.group(1)
    raise PveError(f"{kind} {vmid}: status unknown (rc {rc})")


async def _restart_shutdown_guests() -> Tuple[List[int], List[str]]:
    """Bring back the guests maintenance shut down and return ``(started vmids,
    failure messages)``. Non-HA guest state is checked first: a running guest
    is not started again, and its record is dropped; a stopped guest is started,
    and its record is dropped only after the start succeeds. A guest whose status
    or start fails keeps its record. An HA guest is never started by hand: its record
    is dropped only when a live HA read shows its service ``started`` (on any node). Any
    other HA state, a missing service or an unreadable HA read keeps the record as evidence
    and reports a failure. Progress is saved after every guest, so an interrupted run is safe to repeat."""
    records = await asyncio.to_thread(_load_shutdown)
    left: List[Dict[str, Any]] = []
    started: List[int] = []
    failures: List[str] = []
    for idx, g in enumerate(records):
        vmid, kind = int(g["vmid"]), g["kind"]
        tool = "qm" if kind == "qemu" else "pct"
        keep = True
        try:
            if g.get("ha_phase") == "stop_pending":
                failures.append(f"{kind} {vmid}: HA shutdown outcome is unresolved")
                left.append(g)
                await asyncio.to_thread(_save_shutdown, left + records[idx + 1:])
                continue
            if g.get("ha_phase") == "stopped":
                # Verify HA's own state live, never start the guest by hand. Missing or malformed HA
                # data raises PveError, which keeps the record.
                node = (await _maintenance_topology())[0]
                service = (await _ha_state(node))[0]["service_status"].get(f"vm:{vmid}")
                state = service.get("state") if isinstance(service, dict) else "missing"
                if state == "started":
                    keep = False
                else:
                    failures.append(f"{kind} {vmid}: HA service is {state!r}, not started; "
                                    "not restarted by hand, record kept")
            elif await _guest_state(vmid, kind) == "stopped":
                rc, _, _ = await _run([tool, "start", str(vmid)], check=False, timeout=120)
                if rc == 0:
                    started.append(vmid)
                    keep = False
                else:
                    failures.append(f"{kind} {vmid}: start failed (rc {rc})")
            else:
                keep = False  # already running: nothing to start, the record is done
        except PveError as e:
            failures.append(str(e))
        if keep:
            left.append(g)
        await asyncio.to_thread(_save_shutdown, left + records[idx + 1:])
    return started, failures


class _DrainAborted(PveError):
    """The drain stopped because disable asked it to. Not a failure: the next
    disable, once the running command has finished, restores normally."""


def _check_abort() -> None:
    """Raise _DrainAborted when disable has asked the drain to stop. Called before
    each new operation, so the drain starts nothing after the request."""
    if _drain_abort:
        raise _DrainAborted("maintenance drain aborted by disable; run disable again "
                            "once the running command has finished")


def _drain_active() -> bool:
    """True while the background drain task is still running."""
    return _drain_task is not None and not _drain_task.done()


def _drain_failure() -> Optional[str]:
    """Cause of the background drain's exception, or None. Only a finished drain
    that raised counts; a cancelled one is a normal end, and an abort requested by
    disable is reported by :func:`_drain_was_aborted` instead."""
    if _drain_task is None or not _drain_task.done() or _drain_task.cancelled():
        return None
    exc = _drain_task.exception()
    if exc is None or isinstance(exc, _DrainAborted):
        return None
    return f"{type(exc).__name__}: {exc}"


def _drain_failure_detail(node: str) -> Dict[str, Any]:
    """Return sanitized historical failure evidence, never a clearance verdict."""
    task = _drain_task
    if task is None or task.cancelled():
        return {"state": "unknown"}
    if not task.done():
        return {"state": "active"}
    if _drain_abort:
        return {"state": "aborted"}
    exc = task.exception()
    if exc is None:
        return {"state": "completed"}
    if isinstance(exc, _DrainAborted):
        return {"state": "aborted"}
    cause = exc.__cause__ if isinstance(exc, DrainInventoryError) else None
    if isinstance(cause, MaintenanceConfigReadError):
        return {"state": "failed", "code": "inventory_config_unreadable",
                "provenance": "historical", "observed_at": cause.observed_at,
                "guest_kind": cause.kind,
                "owner_scope": "local" if cause.owner == node else "remote"}
    return {"state": "failed", "code": "unclassified", "provenance": "historical"}


def _drain_was_aborted() -> bool:
    """True when the finished drain stopped because disable aborted it."""
    if _drain_task is None or not _drain_task.done() or _drain_task.cancelled():
        return False
    return isinstance(_drain_task.exception(), _DrainAborted)


def _maybe_enabled(node: str, message: str) -> Dict[str, Any]:
    """ERROR for an enable whose ha-manager call was sent but whose outcome is not clean.
    An error code does not prove "no effect", so the host may already be in HA maintenance;
    the marker tells the caller to stop and reconcile rather than attempt cleanup."""
    return {"status": "ERROR", "node": node, "maintenance_maybe_enabled": True, "message": message}


async def node_maintenance(action: str) -> Dict[str, Any]:
    """Serialize maintenance mutations while keeping status polls responsive.

    Every result carries a boolean ``busy``: whether a mutation is underway at the moment the
    result is built. A status poll during a mutation therefore reports true, and a mutation's
    own result, built after its lock is released, reports false."""
    global _maintenance_mutating
    if action == "status" or action.startswith("preflight-status:"):
        result = await _node_maintenance(action)
    elif _maintenance_mutating:
        result = {"status": "ERROR", "message": "another maintenance operation is in progress"}
    else:
        _maintenance_mutating = True
        try:
            try:
                result = await _node_maintenance(action)
            except (PveError, OSError, ValueError, asyncio.TimeoutError) as exc:
                if action != "enable" and not action.startswith("enable-preflight:"):
                    raise
                # Post-dispatch failures already return _maybe_enabled; an escaping enable
                # failure therefore precedes the HA send, even if its message says timeout.
                logger.warning("Maintenance enable refused before HA dispatch: %s", exc)
                result = {"status": "ERROR", "maintenance_maybe_enabled": False,
                          "message": str(exc)}
        finally:
            _maintenance_mutating = False
    result["busy"] = _maintenance_mutating
    result["maintenance_safety_v2"] = True
    if (action == "enable" or action.startswith("enable-preflight:")) and result.get("status") != "SUCCESS":
        result.setdefault("maintenance_maybe_enabled", False)
    return result


async def _node_maintenance(action: str) -> Dict[str, Any]:
    """Maintenance mode for THIS host: ``action`` is enable, disable or status.

    Enable: on a cluster the HA stack migrates the HA guests away
    (``ha-manager node-maintenance``); a background drain then live-migrates every
    other running guest, and shuts down gracefully the ones that cannot move
    (a standalone host shuts everything down). Disable clears HA maintenance and
    starts the guests shut down for it. Always answers with the current state:
    ``{status, node, maintenance, ha_guests, local_guests, draining}`` — empty
    ``ha_guests`` and ``local_guests`` means safe to reboot."""
    global _drain_task, _drain_abort, _preflight_cancelled, _ha_boot_verified
    preflight_enable = False
    if action.startswith("preflight-"):
        return await _maintenance_preflight(action)
    if action.startswith("enable-preflight:"):
        request_id = action.removeprefix("enable-preflight:")
        if (request_id != _preflight_id or _preflight_task is None or not _preflight_task.done()
                or _preflight_task.cancelled() or _preflight_task.exception() is not None):
            return {"status": "ERROR", "message": "maintenance preflight is not ready"}
        _check_preflight_lease()
        if await _maintenance_blockers(_preflight_node):
            return {"status": "ERROR", "message": "maintenance blockers appeared after preflight"}
        _check_preflight_lease()
        await _no_unrestored_guests()
        preflight_enable = True
        action = "enable"
    if action == "disable" and _preflight_task is not None and not _preflight_task.done():
        _preflight_cancelled = True
        return {"status": "ERROR", "draining": True,
                "message": "maintenance preflight is stopping; retry disable after it finishes"}
    if action == "enable" and _preflight_task is not None and not _preflight_task.done():
        return {"status": "ERROR", "message": "maintenance preflight is still running"}
    # Reject unknown actions.
    if action not in ("enable", "disable", "status"):
        return {"status": "ERROR", "message": f"unknown maintenance action {action!r}"}
    # The topology comes first and is fail-closed: an unknown topology raises before any
    # ha-manager call, drain or shutdown, so nothing is changed on a guess.
    node, clustered, members = await _maintenance_topology()
    # A failed or aborted drain stays visible: a new enable is refused until disable clears it.
    failure = _drain_failure()
    # Once disable has asked for an abort, status and enable stay ERROR until a completed
    # disable clears it, even when the drain then finished normally.
    aborted = _drain_abort or _drain_was_aborted()
    if action == "disable" and _drain_active():
        # A command is still in flight on the server. Killing the local client would not
        # stop it, so only ask the drain to stop before its next step, and change nothing
        # else: HA maintenance stays on, no guest is started, no record is cleared.
        _drain_abort = True
        return {"status": "ERROR", "node": node, "draining": True,
                "message": "maintenance drain is still running; it was asked to stop before its "
                           "next step. Let the running command finish, then run disable again."}
    if not _drain_active():
        records = await asyncio.to_thread(_load_shutdown)
        if any(record.get("ha_phase") == "stop_pending" for record in records):
            return {"status": "ERROR", "node": node,
                    "message": "HA shutdown outcome is unresolved; operator reconciliation required"}
    if action == "enable" and (failure or aborted):
        problem = f"maintenance drain failed: {failure}" if failure else "maintenance drain was aborted"
        return {"status": "ERROR", "node": node, "message": f"{problem}; disable to clear it first"}
    if action == "enable" and await running_guests_strict(node) is None:
        # An enable starts a drain that moves or stops these guests, so an unreadable guest
        # list is refused before any change, not discovered after ha-manager has acted.
        raise PveError(f"could not list the guests on {node}; nothing changed")
    # Set once an ha-manager enable has been sent. From then on the outcome is uncertain, so
    # any failure must say the host may already be in HA maintenance.
    enable_sent = False
    disable_after: Optional[float] = None
    if action != "status" and clustered:
        # Read the current non-target peers before the HA state, so the check below uses this topology.
        peers: List[str] = []
        if action == "enable" and not preflight_enable:
            _, _, peers = await _cluster_view(node, require_online_peers=True)
        # Preflight: the HA state must read cleanly BEFORE ha-manager changes anything.
        # Malformed HA data raises here, so no state change is issued and no drain starts.
        pre_ms = (await _ha_state(node))[0]
        if preflight_enable:
            # Right before the ha-manager change, every member must still read online.
            _require_members_online(pre_ms, _preflight_nodes)
        elif action == "enable":
            # A direct enable moves no peer: every non-target peer must read online, and this node must
            # read online or maintenance (a legacy enable on a node already in maintenance is idempotent).
            _require_direct_enable_states(pre_ms, node, peers)
        if action == "enable":
            if not _ha_boot_verified:
                _start_ha_boot_verification(node)
                return {"status": "ERROR", "node": node,
                        "message": "HA startup recovery is not verified; no enable was sent"}
            if await asyncio.to_thread(_load_maintenance_intent, node):
                return {"status": "ERROR", "node": node,
                        "message": "an earlier maintenance enable is unresolved; run disable first"}
            await asyncio.to_thread(_save_maintenance_intent, node, True)
        enable_sent = action == "enable"
        if action == "disable":
            previous = pre_ms.get("_ha_lrm_timestamps", {}).get(node)
            dispatched = time.time()
            disable_after = max(dispatched, previous if _ha_timestamp_fresh(previous, dispatched) else 0)
        try:
            rc, _, err = await _run(["ha-manager", "crm-command", "node-maintenance", action, node],
                                    check=False, timeout=30)
        except Exception as e:  # noqa: BLE001 — a timeout or other error after dispatch
            if enable_sent:
                return _maybe_enabled(node, f"ha-manager enable outcome unknown: {e}")
            raise
        if rc != 0:
            detail = err.decode("utf-8", "replace").strip()[:300]
            if enable_sent:
                return _maybe_enabled(node, f"ha-manager enable failed (rc {rc}): {detail}")
            return {"status": "ERROR", "node": node,
                    "message": f"ha-manager node-maintenance {action} failed: {detail}"}
    try:
        # Re-read the HA state after any ha-manager change: the result reports this fresh read,
        # and a malformed read raises here, before a drain can start.
        ms, ha_here, managed = await _ha_state(node) if clustered else ({}, [], set())
        if action == "enable" and not _drain_active():
            _drain_abort = False  # a genuinely new drain starts unaborted
            drain = (_drain_node(node, clustered, managed, check_locks=True, require_maintenance=True)
                     if preflight_enable else _drain_node(node, clustered, managed))
            _drain_task = asyncio.ensure_future(drain)
        restarted: List[int] = []
        start_failures: List[str] = []
        if action == "disable":
            # No drain is running here (checked above), so the restart cannot race a shutdown.
            if not clustered:
                # Standalone hosts keep their existing semantics: the drain state is cleared as disable runs.
                _drain_task = None
                _drain_abort = False
            if clustered:
                # Guests stay down until HA confirms this node is online, so a disable that did not
                # take effect restarts nothing. The drain failure and abort stay recorded until the
                # restoration below is verified.
                fresh = await _wait_local_ha_online(node, disable_after)
                if fresh is None:
                    return {"status": "ERROR", "node": node, "maintenance": None,
                            "message": "ha-manager disable was sent but HA does not report this node online "
                                       f"within {_HA_ONLINE_TIMEOUT_S}s; maintenance is unverified and "
                                       "no guest was restarted"}
                # The verified read is the state this result reports; the read before the wait may be stale.
                ms = fresh
            restarted, start_failures = await _restart_shutdown_guests()
            if clustered and not start_failures:
                # HA is verified online and every guest is back: the earlier drain state is resolved.
                # An unresolved shutdown or a failed restart keeps its error and its drain state.
                _drain_task = None
                _drain_abort = False
                failure = None
                await asyncio.to_thread(_save_maintenance_intent, node, False)
                _ha_boot_verified = True
        local = [] if action == "disable" else [
            f"{k}:{v}" for v, k in await _running_guests(node, set())
            if v not in managed or f"{'vm' if k == 'qemu' else 'ct'}:{v}" not in ha_here]
        failure = _drain_failure() or failure
        aborted = aborted or _drain_abort or _drain_was_aborted()
        draining = _drain_active()
        local_state = (ms.get("node_status") or {}).get(node) if clustered else None
        if clustered and local_state == "pending" and _drain_task is not None and not draining \
                and not failure and not aborted:
            # The owned drain may have finished after the read above, so the enable completed and the
            # node now reads maintenance. Reread once with the same verifier; a state that is still
            # pending (or anything else) is not a success, and failed or aborted drains keep their error.
            ms, ha_here, managed = await _ha_state(node)
            local_state = (ms.get("node_status") or {}).get(node)
        if clustered:
            # Only an exact HA state is a verdict: online means not in maintenance, maintenance means in
            # maintenance. Any other state is unverified and is reported as None, never coerced to False.
            maint = {"online": False, "maintenance": True}.get(local_state)
            if local_state == "pending" and draining:
                # Our owned drain is waiting for enable. A crashed agent has no such task,
                # so a surviving queued request instead stays unverified and blocks recovery.
                maint = False
        else:
            maint = action == "enable" or bool(await asyncio.to_thread(_load_shutdown))
        # Durable records with HA verifiably reading this node online and no drain running: guests
        # shut down for maintenance were never restored. This holds after an agent restart too, when
        # no task remains. Unverified or in-maintenance states keep the records legitimate.
        unrestored = (bool(await asyncio.to_thread(_load_shutdown)) and maint is False
                      and not _drain_active())
        intent = (await asyncio.to_thread(_load_maintenance_intent, node)) if clustered else False
        if clustered and maint is False and not draining:
            if not intent and not _ha_boot_verified:
                _start_ha_boot_verification(node)
            if intent or not _ha_boot_verified:
                maint = None
    except Exception as e:  # noqa: BLE001
        if enable_sent:
            return _maybe_enabled(node, f"ha-manager enable was sent but the follow-up failed: {e}")
        raise
    result = {"status": "SUCCESS", "node": node, "maintenance": maint, "ha_guests": ha_here,
              "local_guests": local, "draining": draining, "restarted": restarted,
              "clustered": clustered, "cluster_members": members,
              "maintenance_intent_pending": intent}
    if clustered:
        result["maintenance_requests_supported"] = ms.get("_maintenance_requests_supported")
    # A drain that died, a drain that was aborted (until disable finishes it), or a guest
    # that could not be brought back, is never a success.
    problems = list(start_failures)
    if maint is None:
        problems.insert(0, f"this node's HA state is {local_state!r}; CRM/LRM, enable ownership or "
                        "startup recovery is unverified; run disable to verify recovery")
    if unrestored:
        problems.insert(0, "guests shut down for maintenance were not restored; run disable to restore them")
    if failure:
        problems.insert(0, f"maintenance drain failed: {failure}")
    if aborted and action != "disable":
        problems.insert(0, "maintenance drain was aborted; run disable to finish")
    if problems:
        result.update(status="ERROR", message="; ".join(problems))
        if enable_sent:
            result["maintenance_maybe_enabled"] = True
    return result


# A Proxmox node name as the hub may send it (a hostname label, no shell metacharacters).
_NODE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$")


def valid_node_name(node: Any) -> bool:
    """True when ``node`` is a string that looks like a Proxmox node name."""
    return isinstance(node, str) and bool(_NODE_NAME_RE.fullmatch(node))


def ha_maintenance_argv(node: str, enable: bool) -> List[str]:
    """The ``ha-manager`` argv that puts ``node`` into (or takes it out of) HA
    maintenance mode. Raises ValueError for a name that fails the node regex."""
    if not valid_node_name(node):
        raise ValueError(f"invalid node name {node!r}")
    return ["ha-manager", "crm-command", "node-maintenance",
            "enable" if enable else "disable", node]


# HA manager status older than this means no CRM master is acting on it (HA
# not configured, or a file left behind after HA resources were removed).
# Proxmox itself calls a status older than 30 s "dead?".
_HA_STATUS_MAX_AGE_S = 120


def maintenance_nodes(status: Any, now: Optional[float] = None) -> Optional[Set[str]]:
    """Node names in HA maintenance mode, from the JSON of
    ``pvesh get /cluster/ha/status/manager_status`` (the API form of
    ``ha-manager status``). A node counts when the CRM marks it
    ``node_status: maintenance`` or its LRM runs in ``mode: maintenance``.
    None (state unknown) unless the status shows an active CRM with HA
    resources: a ``master_node``, a ``node_status`` map, a non-empty
    ``service_status`` and a recent ``timestamp``."""
    states = _ha_node_states(status, now)
    if states is None or not status["manager_status"]["service_status"] or "unknown" in states.values():
        return None
    return {name for name, state in states.items() if state == "maintenance"}


async def ha_maintenance_nodes() -> Optional[Set[str]]:
    """Node names currently in HA maintenance mode; None when that is unknown
    (pvesh failed, or HA is not active on this cluster — see
    :func:`maintenance_nodes`), so callers leave the flag unset."""
    return maintenance_nodes(await _pvesh_json("/cluster/ha/status/manager_status", timeout=8))


async def cluster_node_names() -> Optional[List[str]]:
    """Names of every node in this host's Proxmox cluster (``/cluster/status``),
    or ``/nodes`` on a host where that read fails. None when both reads fail,
    so "membership unreadable" is not reported as "not a member"."""
    rows = await _pvesh_json("/cluster/status")
    names = [str(r.get("name")) for r in (rows if isinstance(rows, list) else [])
             if isinstance(r, dict) and r.get("type") == "node" and r.get("name")]
    if names:
        return names
    rows = await _pvesh_json("/nodes")
    if not isinstance(rows, list):
        return None
    return [str(r.get("node")) for r in rows if isinstance(r, dict) and r.get("node")]


async def set_ha_node_maintenance(node: Any, enable: Any) -> Dict[str, Any]:
    """Run ``ha-manager crm-command node-maintenance enable|disable <node>`` for
    any node of this host's cluster (the hub's Hypervisors → Nodes
    "Maintenance" button). Unlike :func:`node_maintenance` this does not drain
    non-HA guests: it only flips the HA flag, which the CRM acts on. The node
    must pass the name regex AND be a member of this cluster; ``enable`` must
    be a real bool.

    Enabling requires the target's own agent. Every own-node disable verifies recovery
    through :func:`node_maintenance`, including a lost enable with no guest records.
    A remote disable remains a requested-only legacy recovery action."""
    # Validate the request before anything goes near a process.
    if not isinstance(enable, bool):
        return {"status": "ERROR", "message": "enable must be true or false"}
    if not valid_node_name(node):
        return {"status": "ERROR", "message": "invalid node name"}
    members = await cluster_node_names()
    if members is None:
        return {"status": "ERROR", "node": node,
                "message": "could not read the Proxmox cluster member list (pvesh failed)"}
    if node not in members:
        return {"status": "ERROR", "node": node,
                "message": f"node {node} is not a member of this Proxmox cluster"}
    # This host leaving an OS-update cycle: full disable (cancel drain, restart
    # guests). Checked before the HA test so guests restart even if HA is down.
    here = await local_node_name()
    if enable and node != here:
        return {"status": "ERROR", "node": node,
                "message": "maintenance enable requires this node's connected owning agent"}
    if not enable and node == here:
        res = await node_maintenance("disable")
        if res.get("status") == "SUCCESS":
            res["message"] = (f"{node}: maintenance mode disable requested; OS-update drain "
                              f"cancelled, {len(res.get('restarted') or [])} guest(s) restarted")
        return res
    # argv list, no shell: the node name is passed as one literal argument.
    try:
        # HA must be active, or ha-manager would queue a command nobody acts on (until someone adds
        # an HA resource, much later). The strict read refuses malformed or unknown HA data too.
        ms = (await _ha_state(node))[0]
        if not ms["service_status"]:
            raise PveError("HA is not active on this cluster (no HA resources configured, "
                           "or the HA manager status can't be read)")
        # An enable would put this node into maintenance, so every other member must read online
        # first; a disable moves no peer and needs no peer read, so a dead peer cannot block recovery.
        if enable:
            _require_direct_enable_states(ms, node, [member for member in members if member != node])
            if not _ha_boot_verified and ms["node_status"].get(node) != "maintenance":
                _start_ha_boot_verification(node)
                raise PveError("HA startup recovery is not verified; no enable was sent")
            saved = await asyncio.to_thread(_load_maintenance_intent, node)
            maintained = ms["node_status"].get(node) == "maintenance"
            if maintained and not saved:
                # Maintenance this agent never recorded may be external; adopting it would skip owned recovery.
                return {"status": "ERROR", "node": node, "maintenance_maybe_enabled": False,
                        "message": f"{node} is already maintained without tracked ownership; "
                                   "run verified disable first"}
            if saved and not maintained:
                raise PveError("an earlier maintenance enable is unresolved; run disable first")
            await asyncio.to_thread(_save_maintenance_intent, node, True)
        rc, out, err = await _run(ha_maintenance_argv(node, enable), check=False, timeout=30)
    except (PveError, OSError) as e:
        return {"status": "ERROR", "node": node, "message": f"ha-manager failed: {e}"}
    if rc != 0:
        detail = (err or out).decode("utf-8", "replace").strip()[:300]
        return {"status": "ERROR", "node": node,
                "message": f"ha-manager node-maintenance {'enable' if enable else 'disable'} "
                           f"failed: {detail or f'exit {rc}'}"}
    logger.warning("HA maintenance %s requested for node %s",
                   "enable" if enable else "disable", node)
    return {"status": "SUCCESS", "node": node, "maintenance": enable,
            "message": f"{node}: maintenance mode {'enable' if enable else 'disable'} requested"}


def node_reboot_argv(node: str) -> List[str]:
    """``pvesh create /nodes/<node>/status --command reboot`` as an argv list
    (the Proxmox API reboot, which pvesh forwards to that node). Raises
    ValueError for a bad node name, so it can never reach a process."""
    if not valid_node_name(node):
        raise ValueError(f"invalid node name {node!r}")
    return ["pvesh", "create", f"/nodes/{node}/status", "--command", "reboot"]


async def running_guests_strict(node: str) -> Optional[List[str]]:
    """Running, non-template guests on ``node`` as ``["qemu:101", ...]``; None
    when the guest list can't be trusted, so an unreadable or malformed answer
    never looks like "no guests" to the reboot check. None when either list
    isn't a list, a row isn't a dict, a row has no valid VM ID, a row's template
    flag isn't 0/1 (or absent/bool), or a non-template row's status isn't
    "running" or "stopped" (absent or unknown)."""
    found: List[str] = []
    for kind in ("qemu", "lxc"):
        rows = await _pvesh_json(f"/nodes/{node}/{kind}")
        if not isinstance(rows, list):
            return None
        for r in rows:
            if not isinstance(r, dict):
                return None
            # VM IDs are numbers; accept a plain-digit string too and store it as an int.
            vmid = r.get("vmid")
            if isinstance(vmid, str) and vmid.isascii() and vmid.isdigit():
                vmid = int(vmid)
            if isinstance(vmid, bool) or not isinstance(vmid, int) or vmid < 0:
                return None
            # The template flag must be an explicit 0/1 (or bool, or absent): any other
            # value is malformed, and a truthy junk value must not hide a running guest.
            flag = r.get("template")
            if flag is None or (type(flag) is bool and not flag) or (type(flag) is int and flag == 0):
                is_template = False
            elif (type(flag) is bool and flag) or (type(flag) is int and flag == 1):
                is_template = True
            else:
                return None
            if is_template:
                continue
            status = r.get("status")
            if status not in ("running", "stopped"):
                return None
            if status == "running":
                found.append(f"{kind}:{vmid}")
    return sorted(found)


async def _local_reboot_blocker() -> Optional[str]:
    """Why this host must not reboot now, or None when it may. Used only for a LOCAL target.

    The caller has already validated the topology with ``_cluster_view`` and chosen the local
    branch, so this does not read the cluster again. Any drain that is running, failed or was
    aborted (including one that a disable has asked to stop) refuses the local reboot."""
    if _drain_active() or _drain_failure() or _drain_abort or _drain_was_aborted():
        return "a maintenance drain is running, failed or was aborted on this host"
    return None


async def reboot_ha_node(node: Any, reboot_local) -> Dict[str, Any]:
    """Reboot a cluster node that is in HA maintenance mode (the hub's
    Hypervisors → Nodes "Reboot" button). Re-checks everything live, right
    before rebooting, and refuses unless: the name is valid and a cluster
    member, the HA status says the node is in maintenance, and no guest is
    still running on it (the HA migration or a manual drain isn't finished).

    This host is rebooted with ``reboot_local()`` (the agent's privileged
    ``shutdown -r +1``, so the reply gets out first); another node through
    the Proxmox API, ``pvesh create /nodes/<node>/status --command reboot``."""
    # Validate the node.
    if not valid_node_name(node):
        return {"status": "ERROR", "message": "invalid node name"}
    members = await cluster_node_names()
    if members is None:
        return {"status": "ERROR", "node": node,
                "message": "could not read the Proxmox cluster member list (pvesh failed)"}
    if node not in members:
        return {"status": "ERROR", "node": node,
                "message": f"node {node} is not a member of this Proxmox cluster"}
    # It must be in HA maintenance mode right now.
    in_maint = await ha_maintenance_nodes()
    if in_maint is None:
        return {"status": "ERROR", "node": node,
                "message": "refusing to reboot: the HA status can't be read"}
    if node not in in_maint:
        return {"status": "ERROR", "node": node,
                "message": f"refusing to reboot: {node} is not in HA maintenance mode"}
    # No guest may still be running on it.
    guests = await running_guests_strict(node)
    if guests is None:
        return {"status": "ERROR", "node": node,
                "message": f"refusing to reboot: could not list the guests on {node}"}
    if guests:
        shown = ", ".join(guests[:10]) + (" …" if len(guests) > 10 else "")
        return {"status": "ERROR", "node": node, "running_guests": guests,
                "message": f"refusing to reboot: {len(guests)} guest(s) still running on "
                           f"{node} ({shown}); wait for the migration to finish or shut them down"}
    # Reboot: this host via the privileged local path, any other node via the API. The topology
    # is read once with _cluster_view, which refuses malformed, duplicated or ambiguous status
    # with an explicit error. A failed or mismatched hostname fallback never picks the branch.
    try:
        local, _clustered, _peers = await _cluster_view()
    except PveError as e:
        return {"status": "ERROR", "node": node, "message": f"refusing to reboot: {e}"}
    if node == local:
        blocker = await _local_reboot_blocker()
        if blocker:
            return {"status": "ERROR", "node": node, "message": f"refusing to reboot: {blocker}"}
        res = await reboot_local()
        res = res if isinstance(res, dict) else {"status": "ERROR", "message": "no result"}
        res["node"] = node
        return res
    try:
        rc, out, err = await _run(node_reboot_argv(node), check=False, timeout=60)
    except (PveError, OSError) as e:
        return {"status": "ERROR", "node": node, "message": f"reboot failed: {e}"}
    if rc != 0:
        detail = (err or out).decode("utf-8", "replace").strip()[:300]
        return {"status": "ERROR", "node": node,
                "message": f"reboot of {node} failed: {detail or f'exit {rc}'}"}
    logger.warning("node %s reboot requested (in HA maintenance, no guests running)", node)
    return {"status": "SUCCESS", "node": node, "message": f"{node}: reboot requested"}


async def list_qemu_vms_cluster() -> List[Tuple[int, str, str]]:
    """Every qemu VM across the cluster as ``(vmid, name, node)`` from
    ``/cluster/resources`` (each row carries the owning ``node``). Unlike
    ``list_qemu_vms`` (``qm list``, local node only) this sees peer nodes, so a
    caller can resolve a template NAME to the copy on a SPECIFIC node. Read-only.
    Returns ``[]`` on any failure."""
    # List every VM in the cluster.
    rc, out, _ = await _run(
        ["pvesh", "get", "/cluster/resources", "--type", "vm", "--output-format", "json"],
        check=False, timeout=20)
    if rc != 0:
        return []
    # Parse the JSON list.
    try:
        rows = json.loads(out.decode("utf-8", "replace") or "[]")
    except Exception:  # noqa: BLE001
        return []
    # Keep the qemu VMs as (vmid, name, node).
    out_vms: List[Tuple[int, str, str]] = []
    for r in (rows if isinstance(rows, list) else []):
        if r.get("type") != "qemu" or r.get("vmid") is None:
            continue
        out_vms.append((int(r["vmid"]), str(r.get("name") or ""), str(r.get("node") or "")))
    return out_vms


async def _batch(action: str, protected: Set[int]) -> Dict[str, Any]:
    """Run a single-VM action (start/stop/snapshot) over every sim VM in ``list_qemu_vmids``.

    Non-sim VMIDs are skipped; per-VM failures are logged and don't abort the
    batch. VMs run in PARALLEL under a Semaphore(4) (was serial — a fleet of
    slow ops stacked linearly), and ``kind="qemu"`` is passed explicitly since
    ``list_qemu_vmids`` only returns qemu guests — skipping the wasted
    pct-status detect probe per VM. Returns ``{action, done, skipped}``.
    """
    # Results, and the single-VM function for this action.
    done: List[int] = []
    skipped: List[int] = []
    fn = {"start_vms": start_vm, "stop_vms": stop_vm,
          "snapshot_vms": snapshot_vm}[action]
    # Split the VMs into sim targets and skipped ones.
    targets: List[int] = []
    for vid in await list_qemu_vmids():
        if not is_sim_vm(vid, protected):
            skipped.append(vid)
        else:
            targets.append(vid)

    # Run at most 4 VMs at a time.
    sem = asyncio.Semaphore(4)

    async def _one(vid: int) -> None:
        """Run the action on one VM, recording success or logging the failure."""
        # Wait for a free slot.
        async with sem:
            try:
                await fn(vid, protected, kind="qemu")
                done.append(vid)
            except (PveError, GuardError) as e:
                logger.warning(f"{action}: vmid {vid} failed: {e}")

    # Run them all, then report sorted results.
    await asyncio.gather(*[_one(vid) for vid in targets])
    done.sort()
    return {"action": action, "done": done, "skipped": skipped}


async def start_vms(protected: Set[int]) -> Dict[str, Any]:
    """Start every sim VM on the host (batch). Returns ``{action, started, skipped}``."""
    # Run the batch and rename "done" to "started".
    r = await _batch("start_vms", protected)
    return {**r, "started": r.pop("done")}


async def stop_vms(protected: Set[int]) -> Dict[str, Any]:
    """Stop every sim VM on the host (batch). Returns ``{action, stopped, skipped}``."""
    # Run the batch and rename "done" to "stopped".
    r = await _batch("stop_vms", protected)
    return {**r, "stopped": r.pop("done")}


async def snapshot_vms(protected: Set[int]) -> Dict[str, Any]:
    """Snapshot every sim VM on the host (batch). Returns ``{action, snapshotted, skipped}``."""
    # Run the batch and rename "done" to "snapshotted".
    r = await _batch("snapshot_vms", protected)
    return {**r, "snapshotted": r.pop("done"),
            "snapshot": f"auto-{time.strftime('%Y%m%d%H%M')}"}


# ── Host-level recovery commands (no vmid guard — non-destructive) ──────────

async def unlock_template(template_ids: List[int]) -> Dict[str, Any]:
    """``qm unlock`` the given template VMIDs. Templates are the *source* images
    (typically < 90000), so the sim guard does NOT apply. Best-effort per ID."""
    # Track which IDs were unlocked or failed.
    unlocked: List[int] = []
    failed: List[int] = []
    # Unlock each template, logging failures.
    for tid in template_ids:
        try:
            await _run(["qm", "unlock", str(int(tid))], check=False)
            unlocked.append(int(tid))
        except (PveError, ValueError) as e:
            logger.warning(f"unlock_template: qm unlock {tid} failed: {e}")
            failed.append(int(tid) if str(tid).lstrip('-').isdigit() else tid)
    # Report the result.
    return {"action": "unlock_template", "unlocked": unlocked, "failed": failed}


async def clear_provision_lock() -> Dict[str, Any]:
    """Kill hung ``qm clone|list`` processes and unlock stuck VMs — the cs bash
    ``clear_provision_lock`` recovery path. Non-destructive; no vmid guard
    (unlock is safe). The cs flock/cooldown state files are owned by the USB
    provision loop (Phase E); they're removed best-effort if present."""
    # Count of processes signalled.
    killed = 0
    # SIGTERM any stuck qm clone/list processes, then SIGKILL survivors.
    rc, out, _ = await _run(["pgrep", "-f", r"^qm (clone|list)"], check=False, timeout=10)
    pids = [int(p) for p in out.decode().split() if p.isdigit()]
    for pid in pids:
        try:
            await _run(["kill", "-TERM", str(pid)], check=False, timeout=5)
            killed += 1
        except PveError:
            pass
    if pids:
        await asyncio.sleep(3)
        await _run(["pkill", "-KILL", "-f", r"^qm (clone|list)"], check=False, timeout=5)

    # Unlock VMs flagged 'locked' in qm list (admin recovery — unlock is safe).
    # IDs we unlocked.
    unlocked: List[int] = []
    rc, out, _ = await _run(["qm", "list"], check=False, timeout=20)
    if rc == 0:
        for line in out.decode().splitlines()[1:]:
            parts = line.split(None, 3)
            if len(parts) >= 3 and parts[0].isdigit() and parts[2] == "locked":
                vid = int(parts[0])
                try:
                    await _run(["qm", "unlock", str(vid)], check=False)
                    unlocked.append(vid)
                except PveError:
                    pass

    # Best-effort: clear cs provision-halt/cooldown markers if present (Phase E
    # owns these; harmless to touch if absent).
    # Only needed here.
    import os
    for p in ("/var/lib/pxmx/provision.lock",
              "/var/lib/pxmx/provision_halt.cache",
              "/var/lib/pxmx/provision_cooldown_reset"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass

    # Report what was killed and unlocked.
    return {"action": "clear_provision_lock", "killed_qm_pids": killed,
            "unlocked_vmids": unlocked}


async def clear_usb_quarantine(bus_path: Optional[str] = None) -> Dict[str, Any]:
    """Clear USB dongle-quarantine state for a bus (or all). The quarantine
    store is populated by the USB provision loop (Phase E); until then this
    is a safe no-op that ensures the store is empty/cleared on demand."""
    # Only needed here.
    import json as _json
    import os
    # Quarantine store path.
    path = "/var/lib/pxmx/usb_quarantine.json"
    # Any write failure is logged and reported.
    try:
        # Make sure the directory exists.
        os.makedirs("/var/lib/pxmx", exist_ok=True)
        if bus_path:
            # Clear one bus entry, preserve the rest.
            # Load the current store, treating a bad file as empty.
            data: Dict[str, Any] = {}
            if os.path.exists(path) and os.path.getsize(path) > 0:
                with open(path) as f:
                    try:
                        data = _json.load(f) or {}
                    except _json.JSONDecodeError:
                        data = {}
            # Drop this bus and save the rest.
            data.pop(bus_path, None)
            with open(path, "w") as f:
                _json.dump(data, f)
            return {"action": "clear_usb_quarantine", "bus": bus_path, "cleared": True}
        # Clear all.
        with open(path, "w") as f:
            _json.dump({}, f)
        return {"action": "clear_usb_quarantine", "bus": None, "cleared": True}
    except OSError as e:
        logger.warning(f"clear_usb_quarantine: could not write {path}: {e}")
        return {"action": "clear_usb_quarantine", "cleared": False, "error": str(e)}


# ── Long-op primitives (Phase E: delete / reclone / clone_lxc / backup / reseed)
#
# These wrap the qm/pct/vzdump/qmrestore invocations the long ops drive. The
# mutating VM-targeted ones funnel through assert_sim_vm exactly like the fast
# commands; the template/source VMIDs (below the 90000 floor) are NOT guarded
# because they are the clone sources, not sim guests.


def _parse_kv(text: str) -> Dict[str, str]:
    """Parse ``qm config``/``pct config`` ``key: value`` output into a dict."""
    # Split each "key: value" line on the first colon.
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        out[k.strip()] = v.strip()
    # Return the parsed config.
    return out


async def qm_config(vmid: int) -> Dict[str, str]:
    """Read-only ``qm config <vmid>`` → dict. No guard (read-only)."""
    # Read the config; empty dict on failure.
    rc, out, _ = await _run(["qm", "config", str(vmid)], check=False, timeout=20)
    if rc != 0:
        return {}
    # Parse the key/value lines.
    return _parse_kv(out.decode())


async def pct_config(vmid: int) -> Dict[str, str]:
    """Read-only ``pct config <vmid>`` → dict. No guard (read-only)."""
    # Read the config; empty dict on failure.
    rc, out, _ = await _run(["pct", "config", str(vmid)], check=False, timeout=20)
    if rc != 0:
        return {}
    # Parse the key/value lines.
    return _parse_kv(out.decode())


async def qm_set(vmid: int, *args: str, protected: Optional[Set[int]] = None) -> None:
    """``qm set <vmid> <args...>`` — best-effort config mutation (guarded)."""
    # Refuse non-sim VMs, then apply the settings.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["qm", "set", str(vid), *args], check=False, timeout=30)


async def pct_set(vmid: int, *args: str, protected: Optional[Set[int]] = None) -> None:
    """``pct set <vmid> <args...>`` — best-effort config mutation (guarded)."""
    # Refuse non-sim VMs, then apply the settings.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["pct", "set", str(vid), *args], check=False, timeout=30)


async def qm_clone(template: Any, vmid: Any, name: str, *,
                   protected: Optional[Set[int]] = None, pool: Optional[str] = None,
                   timeout: int = 600) -> None:
    """``qm clone <template> <vmid> --name <name> [--pool <pool>]``. Template is
    the source (below the sim floor, unguarded); the target vmid is guarded.

    ``pool`` places the new VM in a Proxmox resource pool at CLONE time — the
    only moment it can be set in one shot (``qm set`` has no --pool; retrofitting
    an existing VM needs ``pvesh set /pools/<id>``, see :func:`pool_add_vms`)."""
    # Refuse a non-sim target VMID.
    vid = assert_sim_vm(vmid, protected or set())
    # Clone command, with the pool if given.
    argv = ["qm", "clone", str(int(template)), str(vid), "--name", name]
    if pool:
        argv += ["--pool", str(pool)]
    # Run the clone.
    await _run(argv, timeout=timeout)


# NOTE: pool LISTING lives in vm_inventory.list_pools (via the Proxmox API,
# already strict about requiring a dict with a poolid). A second shell-based
# implementation here shadowed the existing PXMX_LIST_POOLS handler and parsed a
# pvesh schema payload into fake pools named "command"/"poolid". Do not re-add
# one — reuse vm_inventory.list_pools.


async def pool_add_vms(pool: str, vmids: List[int]) -> Dict[str, Any]:
    """Add existing VMs to a resource pool (``pvesh set /pools/<id> --vms a,b``).

    Used to retrofit VMs that were cloned before a pool was configured. Proxmox
    errors if a VM already belongs to ANOTHER pool, so those are reported rather
    than silently skipped — moving a VM between pools is an operator decision."""
    # Clean inputs; nothing to do without a pool and VMs.
    pool = str(pool or "").strip()
    vms = [int(v) for v in (vmids or [])]
    if not pool or not vms:
        return {"status": "SUCCESS", "added": 0, "message": "nothing to do"}
    # Add the VMs to the pool.
    rc, out, err = await _run(
        ["pvesh", "set", f"/pools/{pool}", "--vms", ",".join(str(v) for v in vms)],
        check=False, timeout=60)
    # Report errors with the command's output.
    if rc != 0:
        return {"status": "ERROR", "added": 0,
                "message": (err or out or b"").decode("utf-8", "replace")[:300]}
    # Success: report how many were added.
    return {"status": "SUCCESS", "added": len(vms)}


async def pct_clone(source: Any, vmid: Any, hostname: str, *,
                    protected: Optional[Set[int]] = None, timeout: int = 600) -> None:
    """``pct clone <source> <vmid> --hostname <hostname>``. Source unguarded."""
    # Refuse a non-sim target, then clone.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["pct", "clone", str(int(source)), str(vid), "--hostname", hostname],
               timeout=timeout)


async def qm_start(vmid: Any, protected: Optional[Set[int]] = None) -> None:
    """Guarded ``qm start <vmid>`` (qemu). Used by the provision flow to boot a freshly cloned VM."""
    # Refuse non-sim VMs, then start it.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["qm", "start", str(vid)], timeout=60)


async def pct_start(vmid: Any, protected: Optional[Set[int]] = None) -> None:
    """Guarded ``pct start <vmid>`` (lxc). Used by the provision flow to boot a freshly cloned CT."""
    # Refuse non-sim VMs, then start it.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["pct", "start", str(vid)], timeout=60)


async def _qemu_pid(vmid: int) -> Optional[int]:
    """Best-effort QEMU pid lookup (bash _destroy_guest_only 1768-1777)."""
    # Try the pid files first.
    for p in (f"/run/qemu-server/{vmid}.pid", f"/var/run/qemu-server/{vmid}.pid"):
        try:
            with open(p) as f:
                pid = int(f.read().strip())
            if pid > 0:
                return pid
        except (OSError, ValueError):
            continue
    # Fall back to pgrep. Prefer the space-bounded, precise pattern first (bash
    # 1776-1777) so vmid 100 doesn't match qemu carrying vmid 1001; only then
    # fall back to the broader `qemu.*{vmid}` match.
    # Then try pgrep patterns.
    for pat in (rf"[[:space:]]{vmid}[[:space:]]", f"qemu.*{vmid}"):
        rc, out, _ = await _run(["pgrep", "-f", pat], check=False, timeout=10)
        for line in out.decode().split():
            if line.isdigit():
                return int(line)
    # Not found.
    return None


async def qm_stop_force(vmid: Any, protected: Optional[Set[int]] = None) -> None:
    """Tiered force-stop mirroring bash _destroy_guest_only (1763-1785): timeout 5
    → forceStop 1 → timeout 1, then a QEMU pid kill + systemd kill if still
    running. Guarded target."""
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Try progressively harder qm stop options.
    for flag in (["--timeout", "5"], ["--forceStop", "1"], ["--timeout", "1"]):
        await _run(["qm", "stop", str(vid), "--skiplock", *flag], check=False, timeout=30)
    # Still running: kill the QEMU process (or its systemd unit) directly.
    if not await wait_stopped(vid, "qemu", 15):
        pid = await _qemu_pid(vid)
        if pid:
            await _run(["kill", "-9", str(pid)], check=False, timeout=5)
        else:
            await _run(["systemctl", "kill", "--signal=SIGKILL",
                        f"qemu-server@{vid}.service"], check=False, timeout=10)
        await asyncio.sleep(3)
    # Wait for it to stop.
    await wait_stopped(vid, "qemu", 20)


async def qm_destroy(vmid: Any, protected: Optional[Set[int]] = None,
                     timeout: int = 300) -> "tuple[bool, str]":
    """``qm destroy --skiplock --purge --destroy-unreferenced-disks``. On failure,
    emergency-kill QEMU and retry once (bash 1796-1807).

    Returns ``(ok, reason)`` — ``reason`` is ``""`` on success, else the actual
    ``qm`` stderr (or a "config still present after purge" note). Previously this
    dropped stderr (``rc, _, _``), so a failed shed could only be reported as a
    generic "locked/busy or purge timeout" guess; now the real cause is logged +
    surfaced to the delete-gate trace on the auto-prov card."""
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Destroy the VM, its disks and its backup-job entries.
    argv = ["qm", "destroy", str(vid), "--skiplock", "--purge",
            "--destroy-unreferenced-disks"]
    # First attempt; keep the error text.
    rc, _, err = await _run(argv, check=False, timeout=timeout)
    reason = err.decode(errors="replace").strip()
    if rc == 0:
        # Post-destroy gate (bash _wait_guest_gone 1811-1814): don't claim
        # success until the config/disk is actually gone, so a reclone at the
        # same VMID can't race a still-purging disk.
        if await wait_guest_gone(vid, "qemu", 360):
            return True, ""
    elif not await guest_exists(vid, "qemu"):
        return True, ""          # rc!=0 because the VM is ALREADY gone → success
    else:
        logger.warning("destroy VM %s: first `qm destroy` rc=%s: %s",
                       vid, rc, reason or "(no stderr)")
    # Still present → emergency-kill QEMU + retry once (bash 1796-1807).
    pid = await _qemu_pid(vid)
    if pid:
        await _run(["kill", "-9", str(pid)], check=False, timeout=5)
    await _run(["systemctl", "kill", "--signal=SIGKILL",
                f"qemu-server@{vid}.service"], check=False, timeout=10)
    await asyncio.sleep(5)
    rc, _, err = await _run(argv, check=False, timeout=timeout)
    reason = err.decode(errors="replace").strip() or reason
    if rc == 0 and await wait_guest_gone(vid, "qemu", 360):
        return True, ""
    if not await guest_exists(vid, "qemu"):
        return True, ""          # gone after the kill/retry → success
    # Still present: log and report the error.
    msg = reason or f"`qm destroy` exited {rc}; VM {vid} config still present"
    logger.error("destroy VM %s failed: %s", vid, msg)
    return False, msg


async def pct_stop(vmid: Any, protected: Optional[Set[int]] = None) -> None:
    """Guarded ``pct stop`` for an lxc sim VM, escalating through ``--force`` → ``--skiplock`` → plain until stopped."""
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Try each stop option until it stops.
    for flag in (["--force"], ["--skiplock"], []):
        await _run(["pct", "stop", str(vid), *flag], check=False, timeout=120)
        if await wait_stopped(vid, "lxc", 10):
            return


async def pct_destroy(vmid: Any, protected: Optional[Set[int]] = None,
                      timeout: int = 300) -> "tuple[bool, str]":
    """``pct destroy`` with the bash fallback ladder (1755-1761).

    Returns ``(ok, reason)`` — the last ``pct`` stderr across the flag ladder on
    failure (previously dropped), so a failed shed reports the real cause."""
    # Refuse non-sim VMs; keep the last error text.
    vid = assert_sim_vm(vmid, protected or set())
    reason = ""
    # Try each destroy option set in turn.
    for flag in (["--skiplock", "--purge", "--force"], ["--purge", "--force"],
                 ["--skiplock", "--purge"], ["--skiplock"], []):
        rc, _, err = await _run(["pct", "destroy", str(vid), *flag],
                                check=False, timeout=timeout)
        if rc == 0:
            # Post-destroy gate (bash _wait_guest_gone 1811-1814).
            if await wait_guest_gone(vid, "lxc", 360):
                return True, ""
            msg = f"`pct destroy` returned 0 but CT {vid} config still present after 360s"
            logger.error("destroy CT %s: %s", vid, msg)
            return False, msg
        # Keep the latest error text.
        reason = err.decode(errors="replace").strip() or reason
        if not await guest_exists(vid, "lxc"):
            return True, ""          # already gone → idempotent success
    # Every option failed.
    logger.error("destroy CT %s: all `pct destroy` variants failed: %s",
                 vid, reason or "(no stderr)")
    return False, reason or "pct destroy failed (all variants)"


async def wait_stopped(vmid: int, kind: str, timeout: int) -> bool:
    """Poll ``qm/pct status`` until the guest is stopped or timeout elapses."""
    # Tool for the guest type and the deadline.
    bin_ = "pct" if kind == "lxc" else "qm"
    deadline = time.time() + timeout
    # Check every 2 seconds until stopped.
    while time.time() < deadline:
        rc, out, _ = await _run([bin_, "status", str(vmid)], check=False, timeout=15)
        if rc == 0 and "running" not in out.decode().lower():
            return True
        await asyncio.sleep(2)
    # Timed out.
    return False


async def qm_guest_exec(vmid: Any, *cmd: str,
                        protected: Optional[Set[int]] = None) -> bool:
    """``qm guest exec <vmid> ...`` — best-effort (guest agent may be absent)."""
    # Refuse non-sim VMs, then run the command in the guest.
    vid = assert_sim_vm(vmid, protected or set())
    rc, _, _ = await _run(["qm", "guest", "exec", str(vid), *cmd],
                          check=False, timeout=30)
    # Success means the qm command worked.
    return rc == 0


async def qm_agent_ping(vmid: Any, protected: Optional[Set[int]] = None,
                        timeout: int = 10) -> bool:
    """Return True if the qemu guest-agent on ``vmid`` responds to ``qm agent ping`` (guest is up + agent live)."""
    # Refuse non-sim VMs, then ping the guest agent.
    vid = assert_sim_vm(vmid, protected or set())
    rc, _, _ = await _run(["qm", "agent", str(vid), "ping"], check=False, timeout=timeout)
    # Responding means up.
    return rc == 0


async def guest_exists(vmid: int, kind: str) -> bool:
    """One-shot: True if the guest's config still exists (``qm/pct config`` rc 0).

    A destroy that fails because the guest is ALREADY GONE (a concurrent shed, a
    prior tick, an admin delete, or a slow purge that finished after the
    wait_guest_gone window) is an IDEMPOTENT SUCCESS — "gone" is the goal state.
    Treating it as a failure was the "did NOT complete but the VM is actually
    deleted" bug: the delete gate then skipped clear_assignment and retried a
    ghost VMID every tick, racking up destroy-fails toward a bogus orphan."""
    # Ask for the config; success means it still exists.
    bin_ = "pct" if kind == "lxc" else "qm"
    rc, _, _ = await _run([bin_, "config", str(vmid)], check=False, timeout=15)
    return rc == 0


async def wait_guest_gone(vmid: int, kind: str, timeout: int = 360) -> bool:
    """Poll until the guest's config/disk is fully gone after a destroy (bash
    ``_wait_guest_gone`` 1811-1814 — 360s default). ``qm/pct config`` returns
    non-zero once the VMID no longer exists, so the caller can't race a
    reclone/clone into a still-purging VMID. Read-only (no guard)."""
    # Tool for the guest type and the deadline.
    bin_ = "pct" if kind == "lxc" else "qm"
    deadline = time.time() + timeout
    # Check every 5 seconds until the config is gone.
    while time.time() < deadline:
        rc, _, _ = await _run([bin_, "config", str(vmid)], check=False, timeout=15)
        if rc != 0:
            return True  # config gone → disk cleanup done
        await asyncio.sleep(5)
    # Timed out.
    return False


async def qm_guest_exec_shell_out(vmid: Any, script: str, *,
                                  exec_timeout: int = 20,
                                  outer_timeout: int = 30,
                                  protected: Optional[Set[int]] = None) -> Optional[str]:
    """Like ``qm_guest_exec_shell`` but returns the guest's STDOUT, not just rc.

    ``qm guest exec`` prints a JSON envelope -- {"exitcode":0,"out-data":"..."} --
    so the guest's actual output has to be pulled out of ``out-data``. Returns
    None when the exec fails or the envelope cannot be parsed; callers treat that
    as "unknown", never as "empty".
    """
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Run the script in the guest and wait for it.
    rc, out, _ = await _run(["qm", "guest", "exec", str(vid),
                             "--timeout", str(exec_timeout), "--",
                             "bash", "-c", script],
                            check=False, timeout=outer_timeout)
    # The exec failed: unknown.
    if rc != 0 or not out:
        return None
    # Pull the output out of the JSON envelope.
    try:
        import json as _json
        return str((_json.loads(out) or {}).get("out-data") or "")
    except Exception:  # noqa: BLE001 — non-JSON envelope: hand back the raw text
        return out


async def qm_guest_exec_shell(vmid: Any, script: str, *,
                              exec_timeout: int = 60,
                              outer_timeout: int = 90,
                              powershell: bool = False,
                              protected: Optional[Set[int]] = None) -> Optional[bool]:
    """Run bash (or Windows PowerShell when requested) with an explicit PVE
    ``--timeout`` (synchronous — PVE waits for completion before returning).

    Returns True/False for the GUEST script's exit status, or None when the
    result is UNKNOWN (qm itself failed, or the envelope had no exitcode).

    CRITICAL: this used to ``return rc == 0`` — the exit code of the ``qm``
    PROCESS, not of the script inside the guest. ``qm guest exec`` returns 0
    whenever the exec MECHANISM worked and reports the guest's real status in
    its JSON envelope ({"exitcode":N,"exited":1,"out-data":...}). So every
    predicate built on this was permanently True: the hostname audit's
    ``[ "$(hostname)" = "<expected>" ]`` compare always said "matches" and never
    re-stamped a single misnamed clone; the lsusb dongle-presence probe always
    said "present"; every guest-health check always said "healthy". Actions
    fared no better — a hostname stamp that failed INSIDE the guest was recorded
    as successful, which is one way a clone ends up misnamed in the first place.

    Mirrors the bash hostname/override writes (proxmox-agent.sh 2025-2046):
    ``qm guest exec <vmid> --timeout <t> -- bash -c '<script>'``. The explicit
    ``--timeout`` is mandatory — without it PVE defaults to async
    fire-and-forget and the caller races the next step. ``hostnamectl`` is
    deliberately avoided here (D-Bus may be unready post-boot and can hang)."""
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Run the script in the guest and wait for it.
    shell = (["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script]
             if powershell else ["bash", "-c", script])
    rc, out, _ = await _run(["qm", "guest", "exec", str(vid),
                             "--timeout", str(exec_timeout), "--", *shell],
                            check=False, timeout=outer_timeout)
    if rc != 0 or not out:
        return None                      # the exec itself failed → UNKNOWN
    # Parse the JSON envelope.
    try:
        import json as _json
        env = _json.loads(out)
    except Exception:  # noqa: BLE001 — non-JSON envelope → unknown, never "ok"
        return None
    # No exit code in the envelope: unknown.
    if not isinstance(env, dict) or env.get("exitcode") is None:
        return None
    # True if the guest script exited 0.
    try:
        return int(env["exitcode"]) == 0
    except (TypeError, ValueError):
        return None


async def vzdump(vmid: Any, dumpdir: str, *, compress: str = "zstd",
                 mode: str = "snapshot", protected: Optional[Set[int]] = None,
                 timeout: int = 1800) -> None:
    """``vzdump <vmid> --compress zstd --mode snapshot --dumpdir <dir>``."""
    # Refuse non-sim VMs, then back it up.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["vzdump", str(vid), "--compress", compress, "--mode", mode,
                "--dumpdir", dumpdir], timeout=timeout)


async def qmrestore(path: str, vmid: Any, *, force: bool = True,
                    protected: Optional[Set[int]] = None,
                    timeout: int = 600) -> None:
    """``qmrestore <file> <vmid> [--force]``. Target vmid guarded."""
    # Refuse non-sim VMs.
    vid = assert_sim_vm(vmid, protected or set())
    # Restore command, overwriting if force is set.
    args = ["qmrestore", path, str(vid)]
    if force:
        args.append("--force")
    # Run the restore.
    await _run(args, timeout=timeout)


async def qm_template(vmid: Any, protected: Optional[Set[int]] = None) -> None:
    """``qm template <vmid>`` (reseed templating step)."""
    # Refuse non-sim VMs, then convert it to a template.
    vid = assert_sim_vm(vmid, protected or set())
    await _run(["qm", "template", str(vid)], timeout=120)


async def list_backup_storages() -> Dict[str, Any]:
    """This host's Proxmox storages that can hold backups (content=backup) plus
    the node hostname — feeds the Setup → Hypervisors backup-storage dropdown.
    Read-only; best-effort (empty list if pvesm is unavailable)."""
    # This host's name and the storage list.
    import socket
    host = socket.gethostname()
    storages: List[str] = []
    # Parallel name→type map (pvesm status cols: name type status total used
    # avail). Lets callers filter non-file storages (e.g. ``pbs`` — vzdump-to-PBS
    # pushes dedup chunks, not a single streamable .vma.zst). Existing consumers
    # that only read ``storages`` (names) are unaffected.
    storage_types: Dict[str, str] = {}
    # Ask for storages that can hold backups.
    rc, out, _ = await _run(["pvesm", "status", "--content", "backup"],
                            check=False, timeout=15)
    if rc == 0:
        # Record each storage's name and type, once each.
        for line in out.decode(errors="replace").splitlines()[1:]:
            parts = line.split()
            if parts:
                name = parts[0]
                stype = parts[1] if len(parts) > 1 else ""
                if name not in storages:
                    storages.append(name)
                    storage_types[name] = stype
    # Return them for this host.
    return {"hosts": [{"hostname": host, "storages": storages,
                       "storage_types": storage_types}]}


async def list_all_vmids() -> List[int]:
    """All qemu + lxc VMIDs present on this host (read-only). Used by the USB
    provision loop to find free slots and reconcile stale bus state."""
    # Start with the qemu VMIDs.
    ids: List[int] = list(await list_qemu_vmids())
    # Add the container VMIDs.
    rc, out, _ = await _run(["pct", "list"], check=False, timeout=20)
    if rc == 0:
        for line in out.decode().splitlines()[1:]:
            parts = line.split()
            if parts and parts[0].isdigit():
                ids.append(int(parts[0]))
    # Return them all.
    return ids


# ── VNC console (agent-terminates-WSS) ──────────────────────────────────────
#
# The agent runs ON the Proxmox host, so localhost:8006 is the local PVE API
# proxy (cluster-wide). We create a VNC ticket via REST using a Proxmox API
# token, then open the vncwebsocket to localhost:8006 with the SAME
# PVEAPIToken header that created the ticket — Proxmox's /vncwebsocket
# requires the creating token's identity (ticket+port alone are rejected; see
# the upstream reference .scratch-shpe/client-sim/webui-spoke/server.py:6242-
# 6287). The returned px_ws is owned by the caller, which relays frames over
# the existing agent↔spoke↔hub WS legs (multiplexed VNC_* JSON messages).

async def open_vnc_ws(vmid: Any, node: str, kind: str, api_token: str):
    """POST the vncproxy and open the vncwebsocket to localhost:8006.

    Returns ``(px_ws, ticket, port)``. ``px_ws`` is an open websockets
    connection the caller MUST close on teardown. Raises ``PveError`` on any
    failure (the caller emits VNC_ERROR up)."""
    # Imported here so they're only needed when a console is opened.
    import urllib.parse
    import ssl
    import websockets
    import httpx

    # Guest type (default qemu), VMID, node, and the API token header.
    k = (kind or "qemu").lower()
    if k not in ("qemu", "lxc"):
        k = "qemu"
    vid = int(vmid)
    pve_node = (node or "localhost").strip() or "localhost"
    headers = {"Authorization": f"PVEAPIToken={api_token}"}

    # Ask the local API for a VNC proxy ticket.
    vncproxy_url = (
        f"https://localhost:8006/api2/json/nodes/"
        f"{urllib.parse.quote(pve_node, safe='')}/{k}/{vid}/vncproxy"
    )
    async with httpx.AsyncClient(verify=False, timeout=20.0) as client:
        resp = await client.post(vncproxy_url, headers=headers, data={"websocket": 1})
    # A non-200 reply is an error.
    if resp.status_code != 200:
        raise PveError(f"vncproxy returned {resp.status_code}: {resp.text[:200]}")
    # Parse the JSON body.
    try:
        body = resp.json() or {}
    except Exception as exc:
        raise PveError(f"vncproxy bad json: {exc}")
    # It must contain a data object with a ticket and port.
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        raise PveError("vncproxy returned no data object")
    ticket = str(data.get("ticket") or "").strip()
    port = data.get("port")
    if not ticket or port is None:
        raise PveError("vncproxy did not return ticket+port")

    # TLS context that accepts the host's self-signed certificate.
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE
    # WebSocket URL with the port and ticket.
    params = urllib.parse.urlencode({"port": port, "vncticket": ticket})
    ws_url = (
        f"wss://localhost:8006/api2/json/nodes/"
        f"{urllib.parse.quote(pve_node, safe='')}/{k}/{vid}/vncwebsocket?{params}"
    )

    # websockets renamed extra_headers → additional_headers (v13+). Probe the
    # signature so this works on either the agent's pinned or a newer lib.
    # Only needed here.
    import inspect
    # Connection options.
    connect_kwargs: Dict[str, Any] = {
        "ssl": ssl_ctx,
        "open_timeout": 20,
        "max_size": None,
        # Disable the websockets library's keepalive PING. Proxmox's
        # /vncwebsocket is a raw binary bridge to QEMU's VNC socket and does
        # NOT reply to WS PING control frames, so the library default
        # ping_interval=20 / ping_timeout=20 sends a PING once the VNC goes
        # idle (~20s after the RFB handshake), Proxmox never PONGs, and the
        # library raises ConnectionClosed — tearing down the console at
        # ~15-20s. RFB has its own liveness via the framebuffer, so no WS
        # keepalive is needed here.
        "ping_interval": None,
    }
    # Pass the auth header under the name this websockets version uses.
    hdr_key = "additional_headers" if "additional_headers" in inspect.signature(
        websockets.connect).parameters else "extra_headers"
    connect_kwargs[hdr_key] = headers

    # Open the WebSocket and return it with the ticket and port.
    px_ws = await websockets.connect(ws_url, **connect_kwargs)
    return px_ws, ticket, int(port)
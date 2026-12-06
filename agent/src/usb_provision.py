"""Client-Simulation USB dongle blacklist + orphan-VM tracking for the unified
pxmx agent.

Ports two host-side safety pieces from ``cs/proxmox/proxmox-agent.sh`` (the
full USB provisioning loop arrives in Phase E):

1. **Dongle-driver blacklist** (bash ``blacklist_dongle_drivers``, lines
   1415-1484) — scans ``/sys/bus/usb/devices`` for USB devices whose ``vid:pid``
   is in the configured dongle set, finds the kernel driver bound to each
   interface child, writes a stable ``/etc/modprobe.d/cs-dongle-blacklist.conf``,
   runs ``depmod -a``, and ``rmmod``s the currently-loaded drivers. This keeps
   the host kernel from grabbing dongles (WiFi adapters etc.) that must be
   passed through to sim VMs. The driver set is *discovered*, not hardcoded.

2. **Orphan-VM registry** (bash ``increment_destroy_fail_count`` etc., lines
   1319-1371) — when a VM destroy fails ``DESTROY_MAX_FAILS`` (3) times, the VM
   is declared an orphan: the bus is force-released for re-provisioning and the
   VMID is appended to ``/var/lib/pxmx/orphan_vms.json``. The call sites
   (destroy success/failure) arrive with Phase E's destroy path; this module
   provides the registry helpers now so Phase E just calls them.
"""

# Standard library imports.
import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

# Shared agent logger.
logger = logging.getLogger("PxmxAgent")

# State directory and the blacklist file we write.
PXMLIB = "/var/lib/pxmx"
DONGLE_BLACKLIST_CONF = "/etc/modprobe.d/cs-dongle-blacklist.conf"

# Bus-map + orphan-registry persistence lives in usb_state_store; the dongle
# quarantine + destroy-fail + bus-exclusion state lives in usb_quarantine. Both
# are re-exported here so existing usb_provision.X callers (and this module's own
# unqualified calls in the provisioning brain) are unchanged. usb_state_store
# owns USB_STATE_FILE / ORPHAN_VMS_FILE; usb_quarantine owns USB_QUARANTINE_FILE
# / DESTROY_FAILS_FILE.
from .usb_state_store import (  # noqa: E402
    ORPHAN_VMS_FILE, USB_STATE_FILE,
    _read_orphans, _write_orphans, add_orphan_vm, remove_orphan_vm,
    get_orphan_vms, _new_usb_state, load_usb_state, save_usb_state,
    clear_assignment, clear_recovery_state, prune_ghost_vms, set_assignment,
    reconcile_bus_map, bus_for_vmid, stamp_post_prov_reboot,
)
from .usb_quarantine import (  # noqa: E402
    USB_QUARANTINE_FILE, DESTROY_FAILS_FILE, QUARANTINE_MAX_FAILS,
    QUARANTINE_RECOVERY_S, DESTROY_MAX_FAILS, QUARANTINE_PERMANENT_STRIKES,
    _USB_DMESG_ERROR_RE, _DMESG_USB_WINDOW_S, _DMESG_USB_QUARANTINE_MIN,
    exclude_bus, clear_excluded_buses, clear_quarantine,
    _read_quarantine, _save_quarantine, scan_dmesg_usb_errors, quarantine_bus,
    _read_destroy_fails, _save_destroy_fails, record_destroy_fail,
    clear_destroy_fails,
)
# Resource sampling ring + cache + auto-delete gate live in usb_resource_gate.
# The brain (run_provision_loop) reads/writes its provision-halt + 1h-average
# state by qualified access (usb_resource_gate._provision_halt = ... etc.); the
# gate/sampling functions are re-exported so existing callers are unchanged.
from . import usb_resource_gate  # noqa: E402
from .usb_resource_gate import (  # noqa: E402
    sample_resources, _current_cpu_pct, _resource_1h_average,
    current_provision_halt, current_delete_gate,
    _run_delete_gate, _load_delete_gate_cooldown, _save_delete_gate_cooldown,
    _load_resource_cache, _save_resource_cache,
)

# Valid lowercase vid:pid.
_VIDPID_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}$")


# ── usb_config readers (cs-spoke schema) ───────────────────────────────────
# The cs speak (relayed to this agent verbatim by the LM hub's cs_bridge) publishes
# ``client_simulation.usb_config`` with ``usb_vidpids`` = a JSON array of
# ``{vidpid, type, label}`` dicts and ``usb_ignored_vidpids`` = a JSON array of
# bare lowercased vidpid strings. These helpers read that schema (with legacy
# ``dongle_vidpids`` / ``certified_types`` fallbacks for non-LM-managed agents).

def _parse_vidpid_items(raw: Any) -> List[Any]:
    """Coerce a usb_vidpids/usb_ignored_vidpids value (JSON string, list, or
    legacy comma string) into a list of items (dicts or bare strings)."""
    # Nothing configured.
    if raw is None:
        return []
    # Already a list.
    if isinstance(raw, list):
        return raw
    # Blank string.
    s = str(raw).strip()
    if not s:
        return []
    # JSON array string.
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, ValueError):
            return []
    # Legacy comma-separated string.
    return [p.strip() for p in s.split(",") if p.strip()]


def _usb_cfg(agent) -> Dict[str, Any]:
    """The cs ``usb_config`` section of the agent config (empty dict if absent)."""
    # Nested lookup with empty-dict defaults.
    return (agent.config.get("client_simulation") or {}).get("usb_config") or {}


def _dongle_vidpids(agent) -> Set[str]:
    """The certified dongle VID:PID set (lowercased ``vid:pid``). Reads the
    cs-spoke ``usb_config.vidpids`` array of ``{vidpid,...}`` dicts (the key the
    cs spoke's ``usb_config_payload`` emits), with legacy
    ``usb_vidpids``/``dongle_vidpids``/``certified_types`` fallbacks for older
    spoke builds. Empty until the hub delivers usb_config — the blacklist +
    telemetry classify as no-op/unknown."""
    # Read the current key, falling back to older keys.
    cfg = _usb_cfg(agent)
    items = _parse_vidpid_items(cfg.get("vidpids"))
    if not items:  # legacy fallbacks (older cs spoke builds)
        items = (_parse_vidpid_items(cfg.get("usb_vidpids"))
                 or _parse_vidpid_items(cfg.get("dongle_vidpids"))
                 or list(cfg.get("certified_types") or []))
    # Keep only valid vid:pid values.
    out: Set[str] = set()
    for v in items:
        vp = (v.get("vidpid") if isinstance(v, dict) else v)
        s = str(vp or "").strip().lower()
        if _VIDPID_RE.match(s):
            out.add(s)
    return out


def _certified_types(agent) -> Dict[str, str]:
    """``{vidpid: type}`` from the certified list (default ``wireless``). Reads
    the cs-spoke ``usb_config.vidpids`` array (legacy ``usb_vidpids`` fallback)."""
    # Read the list (with legacy fallback).
    cfg = _usb_cfg(agent)
    items = _parse_vidpid_items(cfg.get("vidpids"))
    if not items:  # legacy fallback (older cs spoke builds)
        items = _parse_vidpid_items(cfg.get("usb_vidpids"))
    # Map each valid entry to its type.
    out: Dict[str, str] = {}
    for v in items:
        if not isinstance(v, dict):
            continue
        vp = str(v.get("vidpid") or "").strip().lower()
        if _VIDPID_RE.match(vp):
            out[vp] = str(v.get("type") or "wireless")
    return out


def _ignored_vidpids(agent) -> Set[str]:
    """The ignored dongle VID:PID set (lowercased) from the cs-spoke
    ``usb_config.ignored_vidpids`` array (legacy ``usb_ignored_vidpids`` fallback)."""
    # Read the list (with legacy fallback).
    cfg = _usb_cfg(agent)
    out: Set[str] = set()
    items = _parse_vidpid_items(cfg.get("ignored_vidpids"))
    if not items:  # legacy fallback (older cs spoke builds)
        items = _parse_vidpid_items(cfg.get("usb_ignored_vidpids"))
    # Keep only valid vid:pid values.
    for v in items:
        vp = (v.get("vidpid") if isinstance(v, dict) else v)
        s = str(vp or "").strip().lower()
        if _VIDPID_RE.match(s):
            out.add(s)
    return out


def _pci_vidpid_set(raw: Any) -> Set[str]:
    """Coerce a t1/t3_pci_vidpids config value (JSON array of bare ``vid:pid``
    strings, list, or comma-string) into a lowercased, regex-validated set."""
    # Keep only valid vid:pid values.
    out: Set[str] = set()
    for v in _parse_vidpid_items(raw):
        vp = (v.get("vidpid") if isinstance(v, dict) else v)
        s = str(vp or "").strip().lower()
        if _VIDPID_RE.match(s):
            out.add(s)
    return out


def _t1_pci_vidpids(agent) -> Set[str]:
    """T1 PCI-passthrough VID:PID set (configurable, Setup → Proxmox). A VM whose
    hostpci device matches one of these is T1 — never torn down. Empty until the
    hub delivers usb_config."""
    return _pci_vidpid_set(_usb_cfg(agent).get("t1_pci_vidpids"))


def _t3_pci_vidpids(agent) -> Set[str]:
    """T3 PCI-passthrough VID:PID set (configurable, Setup → Proxmox). A VM whose
    hostpci device matches one of these is T3 — never torn down."""
    return _pci_vidpid_set(_usb_cfg(agent).get("t3_pci_vidpids"))


def _t2_pci_vidpids(agent) -> Set[str]:
    """T2 USB-CONTROLLER card VID:PID set (optional).

    Unlike T1/T3 this does not gate anything — a T2 dongle is claimed by USB, not
    by PCI passthrough. It exists so a controller card can be NAMED as a
    configured T2 card instead of merely inferred: several controller models are
    fitted across these hosts, and 'not on the T1 or T3 list' is a weaker claim
    than 'on the T2 list'. Empty is fine and normal.
    """
    return _pci_vidpid_set(_usb_cfg(agent).get("t2_pci_vidpids"))


async def cs_pci_telemetry(agent) -> Dict[str, List[Dict[str, Any]]]:
    """Present host PCI devices matching the T1/T3 allow-lists — for the WebUI PCI
    tab. Returns ``{'t1_pci_devices': [...], 't3_pci_devices': [...]}``, each a list
    of ``{address, vidpid, name}`` (the agent's ``_run`` shells out to lspci, so
    this is async). Best-effort — empty list on any failure, never raises."""
    # Only needed here.
    from . import pve_cmds
    # Look up present devices for each list; failures leave that list empty.
    out: Dict[str, List[Dict[str, Any]]] = {"t1_pci_devices": [], "t3_pci_devices": []}
    for key, vidpids in (("t1_pci_devices", _t1_pci_vidpids(agent)),
                         ("t3_pci_devices", _t3_pci_vidpids(agent))):
        try:
            found = await pve_cmds.list_host_pci_by_vidpid(vidpids)  # {addr: vidpid}
            out[key] = [{"address": a, "vidpid": v, "name": v}
                        for a, v in sorted(found.items())]
        except Exception as e:  # noqa: BLE001
            logger.debug("cs_pci_telemetry %s failed: %s", key, e)
    return out


def _sim_pool(agent) -> Optional[str]:
    """Proxmox resource pool that auto-provisioned sim clients join, or None.

    Set in the WebUI (Config -> auto-provisioning) and delivered in usb_config.
    Applied at CLONE time, which is the only one-shot way to set it (``qm set``
    has no --pool). A pool that does not exist makes the clone fail, so the UI
    populates its dropdown from the pools the hosts actually report rather than
    letting an operator free-type one."""
    # Blank means no pool.
    v = str(_usb_cfg(agent).get("sim_pool") or "").strip()
    return v or None


# Process-lifetime cache of sim pool names already confirmed to exist (or just
# created) on THIS host — so _ensure_sim_pool only ever hits /pools once per
# pool name instead of every provisioning tick.
_verified_sim_pools: set = set()


async def _ensure_sim_pool(agent) -> Optional[str]:
    """Resolve the configured sim pool and create it if this host doesn't
    have it yet.

    usb_config's sim_pool is ONE value pushed to every host uniformly, but the
    WebUI dropdown that sets it only lists pools that already exist on the
    host the operator happened to be looking at when they picked one — a pool
    that's real on one Proxmox cluster does not exist on a different,
    unrelated cluster/standalone host. Since a clone with --pool <missing>
    fails outright (\"403 Permission check failed\"), that mismatch previously
    wedged auto-provisioning on the other host FOREVER, identically on every
    retry, with no path to recover short of an operator manually creating the
    pool. Self-heal instead: create the pool here the first time it's needed.
    Best-effort — on failure, clone still surfaces its own error same as
    before (no regression), just without ever getting a second chance."""
    # Nothing to do if unset or already checked.
    pool = _sim_pool(agent)
    if not pool or pool in _verified_sim_pools:
        return pool
    # Only needed here.
    from . import vm_inventory
    # Use the pool if it exists, else create it; remember it either way.
    try:
        existing = await vm_inventory.list_pools(agent)
        if any(p.get("poolid") == pool for p in existing):
            _verified_sim_pools.add(pool)
            return pool
        await agent._pvesh_action("create", "/pools", "--poolid", pool)
        logger.info("provision loop: created missing Proxmox pool '%s' "
                    "(configured as the sim pool)", pool)
        _verified_sim_pools.add(pool)
    except Exception as e:  # noqa: BLE001 — best-effort, never blocks the pass
        logger.warning("provision loop: could not verify/create sim pool "
                       "'%s': %s", pool, e)
    return pool


def _host_t1_excluded(agent) -> bool:
    """Per-host T1 opt-out. A host in ``usb_config.t1_exclude_hosts`` does NOT get
    its T1 controller PCI-passed — e.g. a T1 card wired to USB HUBS that you want
    used in HUB MODE, so the dongles on it stay on the host USB bus and pass
    through individually as T2/USB clients instead of the whole card → one T1 VM.

    Match is case-insensitive, exact OR prefix (so 'sim-svr-05' matches a full
    hostname 'sim-svr-05' and a prefix like 'sim-svr-05-...'). Empty list = every
    host with a matching controller runs T1 (the default)."""
    # Our hostname; none means not excluded.
    hn = (getattr(agent, "hostname", "") or "").strip().lower()
    if not hn:
        return False
    # Exclusion list (list or comma/space string).
    raw = _usb_cfg(agent).get("t1_exclude_hosts")
    items = raw if isinstance(raw, list) else str(raw or "").replace(",", " ").split()
    # Excluded if any entry matches exactly or as a prefix.
    for h in items:
        entry = str(h or "").strip().lower()
        if entry and (hn == entry or hn.startswith(entry)):
            return True
    return False


def _host_t3_excluded(agent) -> bool:
    """Per-host T3 opt-out, mirroring ``_host_t1_excluded`` for
    ``usb_config.t3_exclude_hosts``. Same case-insensitive exact-or-prefix match;
    empty list = every host with a matching controller runs T3 (the default)."""
    # Our hostname; none means not excluded.
    hn = (getattr(agent, "hostname", "") or "").strip().lower()
    if not hn:
        return False
    # Exclusion list (list or comma/space string).
    raw = _usb_cfg(agent).get("t3_exclude_hosts")
    items = raw if isinstance(raw, list) else str(raw or "").replace(",", " ").split()
    # Excluded if any entry matches exactly or as a prefix.
    for h in items:
        entry = str(h or "").strip().lower()
        if entry and (hn == entry or hn.startswith(entry)):
            return True
    return False


# Cache the per-VM tier map — passthrough rarely changes, and resolving PCI
# (qm config + lspci) for every VM on each ~60s telemetry tick is wasteful.
# Cached tier map and its lifetime in seconds.
_vm_tier_cache: Dict[str, Any] = {"ts": 0.0, "tiers": {}}
_VM_TIER_TTL = 60.0


def usb_tiers_only(vms) -> Dict[str, str]:
    """T2 tiers alone, from the persisted USB state. NO subprocess, no awaits.

    compute_vm_tiers needs a `qm config` probe per VM to resolve T1/T3, and on a
    busy host that can blow its deadline -- at which point the caller falls back
    to the LAST-KNOWN map, which is empty on a fresh agent. The result was every
    VM rendering as unclassified with nothing obviously broken.

    T2 needs none of that: a VM holding a dongle is recorded in usb_state's
    bus_to_vmid, which is a local file. So the cheap majority stays classifiable
    even when the expensive part times out -- these hosts run ~14 T2 to 4 T1, so
    this recovers most of the picture rather than none of it.
    """
    # VMIDs that hold a dongle, per the saved USB state.
    try:
        st = load_usb_state()
        usb_vmids = {str(v) for v in (st.get("bus_to_vmid") or {}).values()
                     if str(v).lstrip("-").isdigit()}
    except Exception:  # noqa: BLE001
        return {}
    # Mark each non-template VM holding a dongle as T2.
    out: Dict[str, str] = {}
    for v in (vms or []):
        vid = v.get("vmid") if isinstance(v, dict) else v
        if vid in (None, ""):
            continue
        if isinstance(v, dict) and v.get("is_template"):
            continue
        if str(vid) in usb_vmids:
            out[str(vid)] = "t2"
    return out


async def compute_vm_tiers(agent, vms) -> Dict[str, str]:
    """Authoritative per-VM tier map ``{str(vmid): 't1'|'t2'|'t3'}``, classified by
    PASSTHROUGH — the reliable signal, independent of any guest self-report:
      * PCI passthrough matching t3_pci_vidpids → ``t3`` (protected)
      * PCI passthrough matching t1_pci_vidpids → ``t1`` (protected)
      * a USB dongle (vmid in usb_state) and no protecting PCI device → ``t2``
    PCI wins over USB so a T1/T3 device is never mislabeled T2. VMs with no
    determinable tier are omitted (the UI keeps its default). Cached ``_VM_TIER_TTL``
    seconds; templates are skipped. Consumed by ``_cs_telemetry_body`` (stamped
    per VM → cs spoke → Clients tab badge)."""
    # Serve from cache while fresh.
    now = time.time()
    if _vm_tier_cache["tiers"] and (now - _vm_tier_cache["ts"]) < _VM_TIER_TTL:
        return dict(_vm_tier_cache["tiers"])
    # Only needed here.
    from . import pve_cmds
    # PCI lists and the VMIDs holding dongles.
    t1_set = _t1_pci_vidpids(agent)
    t3_set = _t3_pci_vidpids(agent)
    st = load_usb_state()
    usb_vmids = {str(v) for v in (st.get("bus_to_vmid") or {}).values()
                 if str(v).lstrip("-").isdigit()}
    tiers: Dict[str, str] = {}
    # Per-VM PCI resolution runs in PARALLEL under a Semaphore(4) (was serial —
    # qm config per VM stacked linearly each cache refresh). kind comes from
    # v["type"] (already known from the VM list) so pci_passthrough_vidpids
    # skips its detect_guest_type probe, and the addr→vidpid lspci lookups are
    # memoized module-level in pve_cmds (PCI topology is static while running).
    # At most 4 config probes at a time.
    sem = asyncio.Semaphore(4)

    async def _classify(v) -> None:
        """Work out one VM's tier and record it in ``tiers``."""
        # Skip entries with no VMID.
        vid = v.get("vmid") if isinstance(v, dict) else v
        if vid in (None, ""):
            return
        svid = str(vid)
        # Check PCI passthrough first (not for templates).
        tier = None
        if (t1_set or t3_set) and not (isinstance(v, dict) and v.get("is_template")):
            async with sem:
                try:
                    pci = await pve_cmds.pci_passthrough_vidpids(
                        vid, v.get("type") if isinstance(v, dict) else None)
                except Exception:  # noqa: BLE001
                    pci = set()
            # PCI matches decide T3 or T1.
            if pci & t3_set:
                tier = "t3"
            elif pci & t1_set:
                tier = "t1"
        # Otherwise a dongle makes it T2.
        if tier is None and svid in usb_vmids:
            tier = "t2"
        if tier:
            tiers[svid] = tier

    # Classify all VMs, then cache the result.
    await asyncio.gather(*[_classify(v) for v in (vms or [])])
    _vm_tier_cache.update({"ts": now, "tiers": tiers})
    return dict(tiers)


# ── auto-provisioning brain (cs webui-spoke/server.py brain-loop port) ────
# The cs spoke's brain gates cloning on the ``usb_auto_provision`` toggle and
# host resource thresholds, and can auto-delete the newest sim VM under load
# (cs ``server.py`` 10020-10294 + ``proxmox-agent.sh`` 2648-2666/5005-5060). In
# the LM topology the cs spoke is only a relay, so the brain runs here, inside
# the pxmx agent's ``run_provision_loop`` (called every ~60s by
# ``_usb_provision_loop``). The hub side (toggle/store/push/status) is already
# complete; this is the missing consumer.

VMID_AUDIT_INTERVAL_S = 300    # cs line 3619
# A dongle bus-excluded on admin VM delete (anti-churn) auto-returns to service
# after this cooldown, so an exclusion is never permanent. Configurable per
# tenant via usb_config usb_exclude_cooldown / exclude_cooldown.
EXCLUDE_COOLDOWN_S = 900
# Grace before reclone-on-detach fires: a present dongle whose passthrough dropped
# (interface driver != usbfs) on a running VM is only recloned after it's stayed
# detached this long, so a VM that's mid-start (dongle briefly [none] before QEMU
# grabs it) isn't needlessly recloned.
_DETACHED_GRACE_S = float(os.environ.get("LM_PXMX_DETACHED_GRACE_S", "120") or 120)
# Cap on reclone-on-detach before giving up. A dongle that keeps dropping its
# passthrough (physical flap / bad port / dying dongle) can't be fixed by
# rebuilding the VM — recloning it forever just thrashes (destroy+clone every few
# minutes). After this many reclones inside the window we QUARANTINE the bus
# instead (the user's "if all attempts to recover fail, QT the dongle"); the
# strike count is keyed by BUS so it survives the VM being destroyed each reclone.
_DETACH_RECLONE_MAX = int(os.environ.get("LM_PXMX_DETACH_RECLONE_MAX", "3") or 3)
_DETACH_STRIKE_WINDOW_S = float(os.environ.get("LM_PXMX_DETACH_STRIKE_WINDOW_S", "3600") or 3600)
# Per-client dongle-health watchdog: verify the GUEST actually sees its dongle
# (in-guest lsusb) and, if not, escalate a recovery ladder across ticks. Runs at
# most every _HEALTH_CHECK_INTERVAL_S; a given bus advances one ladder stage no
# more often than _HEALTH_ATTEMPT_COOLDOWN_S (so the guest has time to recover
# between attempts). Ladder, in order — last resort quarantines the dongle.
_HEALTH_CHECK_INTERVAL_S = float(os.environ.get("LM_PXMX_HEALTH_INTERVAL_S", "300") or 300)
_HEALTH_ATTEMPT_COOLDOWN_S = float(os.environ.get("LM_PXMX_HEALTH_COOLDOWN_S", "180") or 180)
_HEALTH_LADDER = ["usb_reset", "reattach", "reboot", "reclone", "quarantine"]
# Every automatic reclone is preceded by a reboot; the VM gets this long to come
# back healthy before it is recloned.
_REBOOT_BEFORE_RECLONE_S = float(
    os.environ.get("LM_PXMX_REBOOT_BEFORE_RECLONE_S", "900") or 900)
# Sub-ladder for a dongle that IS lsusb-visible in the guest but not working
# (no driver bound / never associated / firmware crash). usb_reset + reattach
# are pointless here — the device already enumerated — so a reboot (reload the
# driver / re-init the radio) is the right first move, then reclone, then
# quarantine. no_gateway is handled separately (alarm only, never escalated).
_HEALTH_LADDER_VISIBLE = ["reboot", "reclone", "quarantine"]
# Consecutive bad probes before a lsusb-VISIBLE-but-broken class (no_driver /
# no_assoc / no_gateway) is CONFIRMED — surfaced in the UI, alarmed, escalated.
# A client running a flood sim (dns_fail/dhcp_fail) transiently knocks its own
# gateway/adapter offline for the ≤600s burst, which at the 300s probe cadence
# can span a probe or two; ~3 probes (~15 min sustained) outlasts any burst +
# its AIMD recovery, so an expected flood never false-flags a healthy dongle.
_VISIBLE_CONFIRM = int(os.environ.get("LM_PXMX_HEALTH_VISIBLE_CONFIRM", "3") or 3)
# Max hostname re-stamp+reboot attempts before the audit gives up re-stamping a
# VM in place (so a box that can't take the stamp doesn't reboot-loop). Past the
# cap the VM is destroyed instead — see hostname_audit_and_restamp — so the
# provisioning loop reclones a fresh one rather than leaving it misnamed forever.
_HOSTNAME_FIX_MAX = int(os.environ.get("LM_PXMX_HOSTNAME_FIX_MAX", "3") or 3)
# Max VMs the hostname audit will re-stamp+REBOOT in a single pass. Without this
# the audit acted on its whole backlog at once: when the always-true predicate in
# qm_guest_exec_shell was fixed, every silently-mismatched VM on a host became
# actionable in the SAME pass and the audit rebooted them together — the fleet
# went offline and, once the clients aged out, their sim tags were cleared. The
# audit runs every _HEALTH_CHECK_INTERVAL_S (300s), so a small cap still
# converges a host in minutes while keeping the fleet serving.
_HOSTNAME_FIX_MAX_PER_PASS = int(
    os.environ.get("LM_PXMX_HOSTNAME_FIX_PER_PASS", "2") or 2)
# Same protection for the dongle-health ladder, whose lsusb presence probe was
# fixed in the same change (it had always reported "dongle present").
_HEALTH_MAX_PER_PASS = int(
    os.environ.get("LM_PXMX_HEALTH_MAX_PER_PASS", "2") or 2)

# First (immediate) post-clone reboot settle window: once the freshly-cloned
# guest's QGA agent first answers, let the box run at least this long before
# yanking it into the hostname/sim_phy reboot. Rebooting too soon after first
# boot corrupted some clients (filesystem/services not yet settled). Timer
# starts when the agent ping comes up, not at clone completion. Env-tunable.
_FIRST_REBOOT_SETTLE_S = float(os.environ.get("FIRST_REBOOT_SETTLE_S", "60") or 60)

VMID_AUDIT_FILE = f"{PXMLIB}/vmid_audit.json"

# Resource sampling ring + cache + delete-gate cooldown live in
# usb_resource_gate; the brain reads/writes its 1h-average + provision-halt
# state there (see the re-export block above).

# In-process brain state, reported up via telemetry (rebuilt each pass).
_prov_run: Dict[str, Any] = {"running": False, "items": []}

# Stuck-run watchdog: if a provision pass's asyncio.gather never returns (a
# clone/reclaim hung — e.g. destroy_vm blocked on a VM that won't stop), the
# _provision_loop body never advances past `await run_provision_loop`, so
# _provision_loop_last_run goes stale AND _prov_run.running stays True → the
# "prov_run active" gate short-circuits every subsequent tick → permanent
# wedge ("under threshold but not deploying"). When a run is older than this,
# the next pass force-clears it and proceeds. The orphaned gather (still
# pending) writes to its OWN captured run dict (see this_run in
# run_provision_loop), not the global, so it can't clobber the fresh run.
PROV_RUN_STUCK_S = 600.0

# VMIDs currently being torn down by the delete gate, mapped to the epoch the
# destroy was issued. A destroy completes fast and the VM then vanishes from the
# `vms` list, so without this the "deleting" transition is invisible between two
# ~10s telemetry ticks. We stamp the vmid just before destroy and keep it for a
# short TTL (current_deleting_vmids) so at least one telemetry frame surfaces the
# 🔴 deleting state to the WebUI VM list. Mirrors the original's
# usb_state[].prov_status == "tearing_down".
_deleting: Dict[int, float] = {}
_DELETING_TTL_S = 30.0

# Same idea for reclones — VMIDs currently being recloned (destroy + clone +
# boot + guest-agent wait), surfaced to the WebUI VM list as a "Recloning" badge.
# Longer TTL than deleting because a reclone runs for minutes (the guest-agent
# wait alone is up to ~10m); the mark is REFRESHED as the reclone progresses
# (mark_recloning is called at each phase) and cleared on completion, so the TTL
# is only a backstop if the agent dies mid-reclone.
_recloning: Dict[int, float] = {}
_RECLONING_TTL_S = 180.0

# Fleet "Reclone All" batch state — the progress bar on the hub's Fleet Reclone
# tile. One batch at a time (a second Reclone All while one is running is
# rejected by the handler). Shape mirrors the first-version webui-spoke
# ``reclone_state`` (renderRecloneStatus): {status, current_vm, phase, total,
# completed, failed, started_at, type, log:[{vmid,name,status,timestamp}],
# last_run}. ``status`` ∈ running|completed|failed|idle. Empty dict = idle.
# Published to telemetry by ``current_reclone_state`` (mirrors
# ``current_prov_run`` / ``current_reclone_vmids``).
_reclone_state: Dict[str, Any] = {}
# Real batches finish in minutes. A "running" batch older than this has no
# live task actually driving it — the batch's asyncio.Task got cancelled
# (e.g. client_simulation toggled off mid-run via _stop_cs_tasks) before it
# reached end_reclone_batch(), or something else killed it without cleanup.
# clear_reclone_state() uses this as a staleness escape hatch so an operator
# isn't stuck forever behind a "stop it first" that can no longer do anything
# (the task the stop flag would have been checked by is already gone).
_RECLONE_STALE_S = 3600
# Set by request_reclone_stop(); the fleet-reclone batch loop checks it before
# starting each remaining VM and aborts the rest. Cleared on start_reclone_batch.
_reclone_stop: bool = False

# Auto-provisioning pause during a destructive template refresh
# (agent REFRESH_TEMPLATE): the agent wipes the host's sim VMs + template and
# restores a backup, so the provision loop must NOT clone/teardown/shed while
# that runs. Set by the refresh worker around the sequence.
_refresh_paused = False


def set_refresh_paused(value: bool) -> None:
    """Pause or resume the background refresh (stored in a module flag)."""
    # Store as a plain bool.
    global _refresh_paused
    _refresh_paused = bool(value)


def refresh_paused() -> bool:
    """Whether the background refresh is paused."""
    # Read the module flag.
    return _refresh_paused

# The delete-gate decision trace (_delete_gate) lives in usb_resource_gate
# (surfaced via its current_* accessors, re-exported above). Its ``reason``
# already carries the 1h cpu/mem averages vs their thresholds, which is why the
# separate gate_averages telemetry key + its accessor were removed.

# Auto-provision diagnostic state — WHY the last pass provisioned nothing (or did).
# Surfaced in CS_TELEMETRY → WebUI Auto-Provisioning card so a silent gate (no
# dongle_vidpids / no template ids / no eligible dongles) is visible in the UI
# without grepping the agent log. ``run_provision_loop`` sets these every tick;
# ``current_*`` accessors feed the telemetry body (mirror _provision_halt/_prov_run).
_provision_reason: Optional[str] = None
_provision_cfg_snapshot: Dict[str, Any] = {}
_provision_loop_last_run: float = 0.0
_auto_provision_on: bool = False


def _normalize_toggle(v: Any) -> str:
    """Turn a toggle value into ``"on"`` or ``"off"`` (truthy words mean on)."""
    # Normalise and compare against the truthy words.
    s = str(v or "").strip().lower()
    return "on" if s in ("on", "1", "true", "yes", "enabled") else "off"


def _toggle_on(usb_cfg: Dict[str, Any]) -> bool:
    """Whether auto-provision is ON. Gates ALL cloning — T2 USB *and* the T1/T3
    PCI pass — so a false positive here provisions VMs the operator turned off.

    The toggle arrives under two key names: ``usb_auto_provision`` (the key the
    hub UI writes — routes.cs_toggle_auto_provision — and the SOURCE the cs spoke
    derives the other from: cs_settings sets ``auto_provision`` =
    normalize(usb_auto_provision)) or ``auto_provision`` (older lm-spoke
    full-payload path). They are a source + its mirror, NOT independent votes.

    The hub's toggle pushes ONLY ``usb_auto_provision`` (a partial config update),
    so a stale ``auto_provision`` can linger in the agent's merged config after
    the UI flips off. The previous OR-of-both then kept provisioning alive — T1/T3
    controllers got cloned with auto-prov visibly off. Fix: honor the
    authoritative ``usb_auto_provision`` whenever it is present; fall back to
    ``auto_provision`` only when usb_auto_provision is absent from the blob
    entirely. A present-but-off authoritative key now wins over a stale mirror."""
    # Use the first key that is set; the hub UI's key wins.
    for key in ("usb_auto_provision", "auto_provision"):
        if key in usb_cfg and str(usb_cfg.get(key) or "").strip() != "":
            return _normalize_toggle(usb_cfg.get(key)) == "on"
    return False


def _cfg_first(usb_cfg: Dict[str, Any], keys: tuple, default: Any = None) -> Any:
    """First non-empty value among ``keys`` (union of the two relay schemas)."""
    # Return the first set value.
    for k in keys:
        v = usb_cfg.get(k)
        if v is not None and str(v).strip() != "":
            return v
    return default


def _pct_setting(usb_cfg: Dict[str, Any], key: str, default: int) -> int:
    """Read a 0-100 percentage setting, clamped; the default if unset or invalid."""
    # Raw value.
    v = usb_cfg.get(key)
    # Blank means default; otherwise parse and clamp.
    try:
        if v is None or str(v).strip() == "":
            return default
        return max(0, min(100, int(str(v).strip())))
    except (TypeError, ValueError):
        return default


def current_prov_run() -> Dict[str, Any]:
    """Live provision-run state (``{running, items:[{vmid,vidpid,status}]}``)
    for the telemetry body (cs ``_default_provision_run_state`` 3576-3586)."""
    return dict(_prov_run)


def current_deleting_vmids() -> List[int]:
    """VMIDs the delete gate is currently tearing down (TTL-pruned).

    Stamped just before ``destroy_vm`` and kept for ``_DELETING_TTL_S`` so the
    brief deleting window survives at least one telemetry tick; the WebUI VM
    list renders these as 🔴 deleting. Prunes expired entries as a side effect."""
    # Drop entries older than the TTL, then list the rest.
    now = time.time()
    for vmid in [v for v, ts in _deleting.items() if now - ts > _DELETING_TTL_S]:
        _deleting.pop(vmid, None)
    return sorted(_deleting.keys())


def mark_deleting(vmid: int) -> None:
    """Mark/refresh a VMID as currently being torn down. Called from
    ``cs_sim.destroy_vm`` (the shared choke point for the manual ``delete_vm``
    long-op, the reclone flow, and the missing-dongle shed gate) so EVERY
    destroy surfaces a 🔴 deleting telemetry frame — without this an operator's
    mass delete showed the VMs as "running" until qm actually destroyed them
    and the next ~15s telemetry tick dropped them from the list. The shed gate
    also stamps directly, but that's harmless (same vmid, refreshes the ts)."""
    # Stamp the time; ignore bad VMIDs.
    try:
        _deleting[int(vmid)] = time.time()
    except (TypeError, ValueError):
        pass


def mark_recloning(vmid: int) -> None:
    """Mark/refresh a VMID as currently recloning (called at each reclone phase
    so the "Recloning" badge stays live for the minutes a reclone takes)."""
    # Stamp the time; ignore bad VMIDs.
    try:
        _recloning[int(vmid)] = time.time()
    except (TypeError, ValueError):
        pass


def clear_recloning(vmid: int) -> None:
    """Drop a VMID's recloning mark (reclone finished or failed)."""
    # Remove the mark; ignore bad VMIDs.
    try:
        _recloning.pop(int(vmid), None)
    except (TypeError, ValueError):
        pass


def current_reclone_vmids() -> List[int]:
    """VMIDs currently being recloned (TTL-pruned). The WebUI VM list renders
    these as a "Recloning" badge. Prunes expired entries as a side effect."""
    # Drop entries older than the TTL, then list the rest.
    now = time.time()
    for vmid in [v for v, ts in _recloning.items() if now - ts > _RECLONING_TTL_S]:
        _recloning.pop(vmid, None)
    return sorted(_recloning.keys())


# ── Fleet "Reclone All" batch tracker ────────────────────────────────────────
# Mutators are called by cs_sim._reclone_all around each per-VM reclone. The
# accessors feed the telemetry body (current_reclone_state) so the hub's Fleet
# Reclone progress bar advances live. One batch at a time.
def current_reclone_state() -> Dict[str, Any]:
    """Live fleet-reclone batch state for the telemetry body → hub Fleet Reclone
    progress bar. Empty dict when idle (no batch running/just-finished)."""
    return dict(_reclone_state)


def clear_reclone_state() -> bool:
    """Clear a FINISHED reclone batch's state (failed count + per-VM log).

    After a batch ends, _reclone_state keeps status/failed/log so the operator
    can see what happened -- but nothing ever clears it, so a batch that failed
    two VMs a week ago still renders as red errors under Reclone All forever,
    and a later clean run is read against stale failures.

    REFUSES while a batch is running: clearing mid-run would blank the progress
    bar the operator is watching and lose the record of what just failed. Stop it
    first (proxmox_reclone_stop), then clear.

    EXCEPTION: a "running" batch older than _RECLONE_STALE_S is treated as
    abandoned and cleared anyway. _reclone_all's asyncio.Task is what's
    supposed to reach end_reclone_batch() and flip status out of "running" —
    if that task got cancelled (e.g. client_simulation toggled off mid-run)
    it never gets there, so status sticks at "running" forever with no task
    left to stop. Without this, "stop it first" is permanent advice that can
    no longer do anything.
    """
    global _reclone_state
    # Running: refuse unless it has been stuck long enough to count as abandoned.
    if _reclone_state.get("status") == "running":
        age = time.time() - float(_reclone_state.get("started_at") or 0)
        if age < _RECLONE_STALE_S:
            return False
    # Clear the state.
    _reclone_state = {}
    return True


def start_reclone_batch(total: int, rtype: str = "manual") -> bool:
    """Begin a fleet-reclone batch. Returns False (refuses) if one is already
    running — the handler treats that as a 409/conflict so a second click while
    a batch is active is rejected, not interleaved."""
    global _reclone_state, _reclone_stop
    # Refuse a second batch.
    if _reclone_state.get("status") == "running":
        return False
    # Reset the stop flag and start fresh state.
    _reclone_stop = False
    _reclone_state = {
        "status": "running",
        "current_vm": None,
        "phase": "",
        "total": int(total or 0),
        "completed": 0,
        "failed": 0,
        "started_at": time.time(),
        "type": rtype or "manual",
        "log": [],
    }
    return True


def request_reclone_stop() -> bool:
    """Signal a running fleet-reclone batch to stop after its in-flight VMs
    finish. Returns False (no-op) when no batch is running."""
    # Only a running batch can be stopped.
    global _reclone_stop
    if _reclone_state.get("status") != "running":
        return False
    # Set the stop flag.
    _reclone_stop = True
    return True


def reclone_stop_requested() -> bool:
    """True once request_reclone_stop() fired for the current batch."""
    return _reclone_stop


def mark_reclone_progress(vmid: int, phase: str, name: str = "") -> None:
    """Set the current VM + phase (destroying/cloning/starting/...) for the
    live progress bar. Refreshes the per-VM "Recloning" badge too."""
    # Ignore when no batch is running.
    if _reclone_state.get("status") != "running":
        return
    # Record the current VM and phase.
    _reclone_state["current_vm"] = int(vmid) if vmid is not None else None
    _reclone_state["phase"] = str(phase or "")
    # Remember the VM's name for the log.
    if name:
        _reclone_state.setdefault("_names", {})[int(vmid)] = str(name)


def mark_reclone_vm_done(vmid: int, ok: bool, name: str = "") -> None:
    """Record one VM's terminal outcome + bump completed/failed. ``ok`` True →
    completed, False → failed. Called after each per-VM reclone resolves."""
    # Ignore when no batch is running.
    if _reclone_state.get("status") != "running":
        return
    # Append the outcome to the log.
    now = time.time()
    _reclone_state["log"].append({
        "vmid": int(vmid) if vmid is not None else None,
        "name": str(name) if name else _reclone_state.get("_names", {}).get(int(vmid), ""),
        "status": "completed" if ok else "failed",
        "timestamp": now,
    })
    # Bump the matching counter.
    if ok:
        _reclone_state["completed"] = int(_reclone_state.get("completed", 0)) + 1
    else:
        _reclone_state["failed"] = int(_reclone_state.get("failed", 0)) + 1
    # Clear the current VM if it was this one.
    if _reclone_state.get("current_vm") == (int(vmid) if vmid is not None else None):
        _reclone_state["current_vm"] = None
        _reclone_state["phase"] = ""


def end_reclone_batch(status: str = "completed") -> None:
    """Finalize a batch: set terminal status + archive it to ``last_run`` so the
    card can show "Last run: … · N completed · N failed". The state stays
    populated (terminal) so the final frame surfaces; the next batch
    start_reclone_batch overwrites it. ``status`` ∈ completed|failed|interrupted."""
    global _reclone_state
    # Nothing to finalise.
    if not _reclone_state:
        return
    # Copy the state and mark it finished.
    st = dict(_reclone_state)
    st["status"] = status or "completed"
    st["ended_at"] = time.time()
    # Summary for the "last run" line.
    st["last_run"] = {
        "timestamp": st["ended_at"],
        "completed": int(st.get("completed", 0)),
        "failed": int(st.get("failed", 0)),
        "type": st.get("type", ""),
    }
    # Drop the transient _names map before publishing.
    # Drop the internal name map and publish the final state.
    st.pop("_names", None)
    _reclone_state = st


def current_provision_reason() -> Optional[str]:
    """The last pass's outcome / gate reason (``"no dongle_vidpids configured"``,
    ``"auto-provision disabled"``, ``"no template ids configured"``,
    ``"resource gate"``, ``"prov_run active"``, ``"slot cap reached"``,
    ``"no eligible dongles"``, or ``"provisioning: attempted N, provisioned M"``)
    for the telemetry body + WebUI card. None until the first pass runs."""
    return _provision_reason


def current_provision_cfg_snapshot() -> Dict[str, Any]:
    """The provision config as the loop saw it last tick (``dongle_vidpids``
    count, ``image1_template_id``/``image2_template_id`` bools, ``max_slots``,
    ``vmid_range``, ``active_usb_vms``) so the UI can show WHICH precondition is
    missing. Empty until the first pass runs."""
    return dict(_provision_cfg_snapshot)


# ── Per-host VMID batch derivation ──────────────────────────────────────────
# Port of proxmox-agent.sh:122-172: each proxmox host runs its own batch of sim
# VMs, the VMID block derived from the host's trailing numeric suffix so ranges
# don't collide across hosts (svr-01→90001-90024, svr-02→90025-90048,
# svr-003→90049-90072). An explicit non-default vmid_start/vmid_end from the cs
# spoke (per-host override / manual range for >25 slots) wins over the derived
# block; vm_set_override (1-99, legacy VM_SET_OVERRIDE) replaces the batch id.

# VMID block size per host and the default range.
_VMID_BLOCK_STRIDE = 24
_VMID_DEFAULT_START = 90000
_VMID_DEFAULT_END = 99999


def _host_suffix_id(hostname: str, vm_set_override: Any = 0) -> int:
    """Trailing numeric suffix of a proxmox hostname → 1-based batch id
    (svr-02→2, svr-003→3, no-suffix→1). ``vm_set_override`` (1-99) replaces the
    derived id, mirroring the legacy ``VM_SET_OVERRIDE``."""
    # A valid override wins.
    if vm_set_override:
        try:
            o = int(vm_set_override)
            if 1 <= o <= 99:
                return o
        except (TypeError, ValueError):
            pass
    # Otherwise use the hostname's trailing number (1 if none).
    m = re.search(r'(\d+)$', (hostname or '').strip())
    n = int(m.group(1)) if m else 1
    return max(1, n)


def _host_vmid_range(hostname: str, max_slots: int,
                     cfg_start: Any, cfg_end: Any,
                     vm_set_override: Any = 0) -> Tuple[int, int, int, bool]:
    """Resolve this host's sim-VMID range.

    Returns ``(start, end, batch_id, derived)``. When the cs spoke sent an
    explicit non-default ``vmid_start``/``vmid_end`` (per-host override or a
    manual range for >25 slots), that range wins (``derived=False``).
    Otherwise the block is derived from the hostname suffix (``derived=True``):
    ``start = 90000 + (batch_id-1)*24 + 1``, ``end = start + max_slots - 1``.
    """
    # Is either end at its default?
    start_default = (cfg_start in (None, "") or int(cfg_start) == _VMID_DEFAULT_START)
    end_default = (cfg_end in (None, "") or int(cfg_end) == _VMID_DEFAULT_END)
    # An explicit range wins.
    if not (start_default and end_default):
        s = int(cfg_start) if cfg_start not in (None, "") else _VMID_DEFAULT_START
        e = int(cfg_end) if cfg_end not in (None, "") else _VMID_DEFAULT_END
        return s, e, _host_suffix_id(hostname, vm_set_override), False
    # Otherwise derive the block from the host number.
    bid = _host_suffix_id(hostname, vm_set_override)
    s = _VMID_DEFAULT_START + (bid - 1) * _VMID_BLOCK_STRIDE + 1
    e = s + max(1, max_slots) - 1
    return s, e, bid, True


# ── Sim-VM hostnames ─────────────────────────────────────────────────────────
# The legacy cs/proxmox/client-setup.conf mapped every sim VMID to a realistic
# random client hostname (c90025→kbell, c90026→ibennett, …) — 10000 entries,
# VMID 90001-100000. That identity did not carry over to the unified agent
# (which named VMs sim-{vmid}-{type}). Ship the same map (vm_names.json, next
# to this module) and look it up at clone time so a VMID always gets the same
# deterministic human name across re-clones; fall back to sim-{vmid}-{type} when
# the VMID is outside the mapped range.

# Name map, loaded on first use.
_VM_NAMES: Optional[Dict[str, str]] = None


def _vm_name(vmid: int) -> Optional[str]:
    """Realistic hostname for a sim VMID from the legacy client-setup.conf map,
    or None if ``vmid`` is outside the 90001-100000 mapped range."""
    global _VM_NAMES
    # Load the name map once (empty on error).
    if _VM_NAMES is None:
        try:
            with open(os.path.join(os.path.dirname(__file__), "vm_names.json")) as f:
                _VM_NAMES = json.load(f) or {}
        except (OSError, json.JSONDecodeError):
            _VM_NAMES = {}
    # Look up the VMID.
    return _VM_NAMES.get(str(vmid))


def _hostname_stamp_script(name: str) -> str:
    """In-guest hostname stamp: write /etc/hostname + /etc/hosts and PIN cloud-init
    ``preserve_hostname`` so a later cloud-init pass can't revert it. Deliberately
    writes files instead of ``hostnamectl`` (D-Bus may be unready post-boot and can
    hang). Shared by the initial-clone stamp, the reclone stamp, AND the hostname
    audit re-stamp so all three write IDENTICALLY."""
    # Shell commands that set the hostname and keep cloud-init from undoing it.
    return (
        f"echo '{name}' > /etc/hostname; "
        f"sed -i 's/^127\\.0\\.1\\.1.*/127.0.1.1\\t{name}/' /etc/hosts 2>/dev/null || true; "
        "mkdir -p /etc/cloud/cloud.cfg.d; "
        "echo 'preserve_hostname: true' > /etc/cloud/cloud.cfg.d/99_preserve_hostname.cfg; "
        "rm -f /var/lib/cloud/sem/config_set_hostname 2>/dev/null || true"
    )


def current_provision_loop_running() -> bool:
    """True if the provision loop task has ticked recently (heartbeat < 180s,
    i.e. 3× the 60s cadence — mirrors cs ``STALE_SECS=180``). False before the
    first tick or after the task has died/stalled, so the UI can flag a crashed
    loop separately from a gated-but-running one."""
    return (time.time() - _provision_loop_last_run) < 180.0


def current_auto_provision_on() -> bool:
    """The last toggle reading (``usb_auto_provision``/``auto_provision``). For
    the UI to confirm the tenant toggle actually reached this host."""
    return _auto_provision_on


def _load_vmid_gap_last_run() -> float:
    """Read when the VMID gap audit last ran (0 if unknown)."""
    # Read the timestamp from the audit file if it has content.
    try:
        if os.path.exists(VMID_AUDIT_FILE) and os.path.getsize(VMID_AUDIT_FILE) > 0:
            with open(VMID_AUDIT_FILE) as f:
                return float(json.load(f).get("last_run") or 0.0)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        pass
    return 0.0


def _save_vmid_gap_last_run(ts: float) -> None:
    """Save when the VMID gap audit last ran (best-effort)."""
    # Write the timestamp to the audit file.
    try:
        os.makedirs(PXMLIB, exist_ok=True)
        with open(VMID_AUDIT_FILE, "w") as f:
            json.dump({"last_run": float(ts)}, f)
    except OSError:
        pass


def _provisioning_vmids() -> Set[int]:
    """VMIDs currently mid-clone (prov_run items with status 'provisioning')."""
    # Collect the VMIDs of items still provisioning.
    out: Set[int] = set()
    for it in _prov_run.get("items") or []:
        if str(it.get("status") or "") == "provisioning":
            try:
                out.add(int(it.get("vmid") or 0))
            except (TypeError, ValueError):
                pass
    return out


def _read_sysfs(path: str) -> str:
    """Read a sysfs file, stripped and lowercased; empty string if unreadable."""
    # Read the file; empty on error.
    try:
        with open(path) as f:
            return f.read().strip().lower()
    except OSError:
        return ""


def _discover_bound_dongle_drivers(dongle_vidpids: Set[str]) -> Set[str]:
    """Scan /sys/bus/usb/devices for dongle devices and collect the kernel
    drivers bound to their interface children (bash 1419-1440)."""
    # List USB devices; none if unreadable.
    drivers: Set[str] = set()
    base = "/sys/bus/usb/devices"
    try:
        entries = os.listdir(base)
    except OSError:
        return drivers
    # For each device (not interface) entry.
    for name in entries:
        dev = os.path.join(base, name)
        if not os.path.isdir(dev):
            continue
        if ":" in name:
            continue  # skip interface entries like "1-5:1.0"
        # Its vid:pid; skip if not a dongle.
        vid = _read_sysfs(os.path.join(dev, "idVendor"))
        pid = _read_sysfs(os.path.join(dev, "idProduct"))
        if not vid or not pid:
            continue
        vidpid = f"{vid}:{pid}"
        if vidpid not in dongle_vidpids:
            continue
        # Interface children: <bus>:1.0, <bus>:1.1, ... → their bound driver.
        # Collect the driver bound to each of its interfaces.
        for child in entries:
            if not child.startswith(f"{name}:"):
                continue
            drv_link = os.path.join(base, child, "driver")
            try:
                if os.path.islink(drv_link):
                    drv = os.path.basename(os.path.realpath(drv_link))
                    if drv and drv != ".":
                        drivers.add(drv)
            except OSError:
                continue
    return drivers


def _render_blacklist_conf(drivers: List[str]) -> str:
    """Text for the modprobe blacklist file, one driver per line."""
    # One "blacklist" line per driver.
    body = "\n".join(f"blacklist {d}" for d in sorted(drivers))
    # Header plus the lines.
    return (
        "# Auto-generated by pxmx client-sim agent — do not edit manually\n"
        "# Prevents the host from binding to USB dongles used for VM passthrough\n"
        f"{body}\n"
    )


async def blacklist_dongle_drivers(agent) -> Dict[str, Any]:
    """Write the modprobe blacklist for bound dongle drivers and rmmod them.
    Idempotent (only writes on diff). Returns the blacklisted driver list."""
    # Only needed here.
    import asyncio
    from . import pve_cmds

    # No dongles configured: nothing to do.
    dongles = _dongle_vidpids(agent)
    if not dongles:
        return {"action": "blacklist_dongle_drivers", "drivers": [], "note": "no dongle vidpids configured"}
    # Find drivers bound to dongles; none means nothing to do.
    drivers = _discover_bound_dongle_drivers(dongles)
    if not drivers:
        return {"action": "blacklist_dongle_drivers", "drivers": []}

    # Render the file and read the current one.
    rendered = _render_blacklist_conf(sorted(drivers))
    try:
        existing = ""
        if os.path.exists(DONGLE_BLACKLIST_CONF):
            with open(DONGLE_BLACKLIST_CONF) as f:
                existing = f.read()
    except OSError as e:
        logger.warning(f"blacklist_dongle_drivers: read conf failed: {e}")
        existing = ""

    # Changed: write it and rebuild module dependencies.
    if existing != rendered:
        try:
            with open(DONGLE_BLACKLIST_CONF, "w") as f:
                f.write(rendered)
            await pve_cmds._run(["depmod", "-a"], check=False, timeout=20)
            logger.info(f"Driver blacklist updated: {sorted(drivers)}")
        except OSError as e:
            logger.warning(f"blacklist_dongle_drivers: write failed (non-root?): {e}")
            return {"action": "blacklist_dongle_drivers", "drivers": sorted(drivers), "written": False}

    # Unload currently-loaded drivers so the blacklist takes effect now (not
    # just next boot). Non-fatal if a driver is in use.
    # Unload each driver that is loaded now.
    unloaded: List[str] = []
    for drv in sorted(drivers):
        rc, out, _ = await pve_cmds._run(["lsmod"], check=False, timeout=10)
        loaded = any(line.split()[0] == drv for line in out.decode().splitlines() if line.split())
        if not loaded:
            continue
        rc, _, _ = await pve_cmds._run(["rmmod", drv], check=False, timeout=10)
        if rc == 0:
            unloaded.append(drv)
            logger.info(f"Unloaded driver: {drv}")
        else:
            logger.warning(f"Could not unload driver {drv} (in use?) — blacklist takes effect on next boot")

    # Detach the host driver per-INTERFACE from any present, UNASSIGNED certified
    # dongle so a newly-certified adapter is passthrough-ready NOW — even when the
    # module-wide rmmod above failed "in use" (another dongle still using the
    # driver). Skips buses assigned to a VM (never disturb a live passthrough). This
    # is the "detach the driver when a dongle is certified" behaviour: certifying a
    # vidpid puts it in ``dongles``, so the next blacklist tick frees it.
    # Release dongles not assigned to a VM from their host drivers.
    unbound: List[str] = []
    try:
        _st = load_usb_state()
        _assigned = set((_st.get("bus_to_vmid") or {}).keys())
        unbound = force_unbind_dongle_drivers(dongles, skip_buses=_assigned).get("unbound", [])
        if unbound:
            logger.info("blacklist_dongle_drivers: force-unbound %d certified dongle "
                        "interface(s) from the host driver", len(unbound))
    except Exception as e:  # noqa: BLE001 — detach is best-effort
        logger.warning(f"blacklist_dongle_drivers: force-unbind failed: {e}")
    return {"action": "blacklist_dongle_drivers", "drivers": sorted(drivers),
            "unloaded": unloaded, "unbound": unbound}


def force_unbind_dongle_drivers(dongle_vidpids: Set[str],
                                skip_buses: Optional[Set[str]] = None) -> Dict[str, Any]:
    """Force-release each present dongle from its HOST kernel driver by unbinding
    the driver at the INTERFACE level (``/sys/bus/usb/drivers/<drv>/unbind``). This
    frees a driver-bound dongle for USB passthrough WITHOUT a reboot — surgical
    (doesn't rmmod the module), so it works even when the driver is "in use" by
    other devices (the case where blacklist_dongle_drivers' rmmod fails). Buses in
    ``skip_buses`` (dongles currently assigned to a VM) are left alone so a working
    passthrough isn't disturbed. Best-effort; never raises."""
    # Result and the devices directory.
    skip_buses = skip_buses or set()
    out: Dict[str, Any] = {"action": "force_unbind_dongle_drivers",
                           "unbound": [], "failed": [], "drivers": []}
    base = "/sys/bus/usb/devices"
    # List devices; none if unreadable.
    try:
        entries = os.listdir(base)
    except OSError:
        return out
    # For each dongle device not assigned to a VM.
    drivers: Set[str] = set()
    for name in entries:
        if ":" in name:            # skip interface entries; we want the device
            continue
        if name in skip_buses:     # assigned to a VM — don't disturb it
            continue
        dev = os.path.join(base, name)
        if not os.path.isdir(dev):
            continue
        # Skip anything that isn't a dongle.
        vid = _read_sysfs(os.path.join(dev, "idVendor"))
        pid = _read_sysfs(os.path.join(dev, "idProduct"))
        if not vid or not pid or f"{vid}:{pid}" not in dongle_vidpids:
            continue
        for child in entries:      # its interface children: <name>:1.0, ...
            if not child.startswith(f"{name}:"):
                continue
            # Find the interface's bound driver.
            drv_link = os.path.join(base, child, "driver")
            try:
                if not os.path.islink(drv_link):
                    continue
                drv = os.path.basename(os.path.realpath(drv_link))
            except OSError:
                continue
            if not drv or drv == ".":
                continue
            # Unbind the interface from it.
            drivers.add(drv)
            try:
                with open(f"/sys/bus/usb/drivers/{drv}/unbind", "w") as f:
                    f.write(child)
                out["unbound"].append(child)
                logger.info(f"force-unbind: released {child} from host driver {drv}")
            except OSError as e:
                out["failed"].append(child)
                logger.warning(f"force-unbind: could not unbind {child} from {drv}: {e}")
    # Report the drivers seen.
    out["drivers"] = sorted(drivers)
    return out


def _bus_attached(bus: str) -> bool:
    """True if the dongle at USB ``bus`` is currently handed to QEMU — any of its
    interfaces is bound to the ``usbfs`` driver. A PRESENT dongle whose interfaces
    are ``[none]`` (or a host wifi driver) is NOT actually in its VM, even if the
    VM config still names it (the dropped-passthrough case reclone-on-detach
    recovers). Best-effort — a probe error reads as 'attached' so a transient
    sysfs hiccup never triggers a spurious reclone."""
    # Attached if any interface is bound to usbfs; errors count as attached.
    base = "/sys/bus/usb/devices"
    try:
        for child in os.listdir(base):
            if not child.startswith(f"{bus}:"):
                continue
            drv = os.path.basename(os.path.realpath(os.path.join(base, child, "driver")))
            if drv == "usbfs":
                return True
        return False
    except OSError:
        return True


async def _guest_sees_dongle(vid: int, vidpid) -> "Optional[bool]":
    """True/False whether the GUEST's ``lsusb`` lists ``vidpid``; None when the
    guest agent isn't responding (booting / no QGA) so the watchdog can't tell and
    must NOT escalate on a blind guess."""
    # Only needed here.
    from . import pve_cmds
    # Nothing to look for.
    if not vidpid:
        return None
    # No guest agent means unknown; else grep lsusb in the guest.
    try:
        if not await pve_cmds.qm_agent_ping(vid):
            return None
        return await pve_cmds.qm_guest_exec_shell(
            vid, f"lsusb 2>/dev/null | grep -qiF '{vidpid}'",
            exec_timeout=15, outer_timeout=25)
    except Exception:  # noqa: BLE001 — QGA hiccup → 'unknown', skip
        return None


async def _guest_health_probe(vid: int) -> "Optional[Dict[str, bool]]":
    """READ-ONLY in-guest health probe over QGA — the connectivity/driver signals
    the host and the hub API can't see. Returns a dict of booleans, or None when
    the guest agent isn't responding (caller must NOT escalate on a blind guess).
    Each check is a shell one-liner whose EXIT CODE is the signal
    (qm_guest_exec_shell returns rc==0):
      netdev_present : a wl* (wifi dongle) netdev exists → the driver is loaded &
                       bound. FALSE = USB enumerated but NO netdev = driver not
                       loaded (the reboot-fixes-it case; the "flag it" state).
      associated     : the default route rides a wl* iface → the dongle associated.
      gateway_ok     : the default gateway answers a ping → real L3 connectivity.
      driver_crash   : recent dmesg shows a wifi firmware crash / mass deauth →
                       a reboot/reclone won't help; swap/quarantine the dongle.
    This is exactly the signal set that closes the "lsusb-visible but not working"
    hole (driver unbound / never associated / associated-but-no-gateway)."""
    # Only needed here.
    from . import pve_cmds
    # Each check is a shell command whose exit code is the answer.
    checks = {
        "netdev_present": "ls /sys/class/net 2>/dev/null | grep -qE '^wl'",
        "associated":     "ip route show default 2>/dev/null | grep -qE 'dev wl'",
        "gateway_ok":     "ping -c1 -W2 \"$(ip route 2>/dev/null | awk '/default/{print $3; exit}')\" >/dev/null 2>&1",
        "driver_crash":   "dmesg 2>/dev/null | tail -300 | grep -qiE 'firmware crash|deauthenticat|rtw.*fail|rtl8.*firmware'",
        # sees_aps: does the radio see ANY AP at all? A dongle that enumerates,
        # loads its driver, and still scans NOTHING in an AP-saturated lab is
        # failed hardware -- distinct from "not associated", which is equally
        # consistent with a wrong PSK or a downed SSID. Reads CACHED scan
        # results only (nmcli --rescan no / iw scan dump): triggering an active
        # scan would disrupt a working client, and this check runs fleet-wide.
        "sees_aps":       ("nmcli -t -f SSID dev wifi list --rescan no 2>/dev/null "
                           "| grep -q . || "
                           "iw dev \"$(ls /sys/class/net 2>/dev/null | grep -m1 -E '^wl')\" "
                           "scan dump 2>/dev/null | grep -q '^BSS'"),
        # radio_dead_hint: the radio reports an IMPOSSIBLE transmit power, which
        # means it never completed RF init. A working dongle sits around 13-20
        # dBm; a dead one reports -100. Observed on a failed Archer T2U Nano
        # (2357:011e) whose driver bound cleanly, whose netdev reached
        # UP,LOWER_UP, and which still refused every scan -- nothing else in this
        # probe set could tell it apart from "no APs in range".
        #
        # This is a HINT, never a verdict on its own: some Realtek out-of-tree
        # drivers report a bogus txpower regardless of actual state, so acting on
        # it alone would quarantine healthy dongles. It only carries weight when
        # the radio is ALSO not associated and seeing nothing, and it is
        # confirmed by _guest_radio_scan_refused() before anything is shed.
        # Read-only (iw dev info), so it is safe to run fleet-wide -- unlike an
        # active scan, which would disrupt a working client.
        "radio_dead_hint": (
            "W=$(ls /sys/class/net 2>/dev/null | grep -m1 -E '^wl'); "
            "[ -n \"$W\" ] || exit 1; "
            "tp=$(iw dev \"$W\" info 2>/dev/null "
            "| sed -n 's/.*txpower \\(-\\{0,1\\}[0-9]\\{1,\\}\\).*/\\1/p' | head -1); "
            "[ -n \"$tp\" ] && [ \"$tp\" -le -50 ]"
        ),
    }
    # No guest agent means unknown; else run each check.
    try:
        if not await pve_cmds.qm_agent_ping(vid):
            return None
        out: "Dict[str, bool]" = {}
        for name, script in checks.items():
            out[name] = bool(await pve_cmds.qm_guest_exec_shell(
                vid, script, exec_timeout=15, outer_timeout=25))
        return out
    except Exception:  # noqa: BLE001 — QGA hiccup → 'unknown', skip
        return None


async def _guest_radio_scan_refused(vid: int) -> "Optional[bool]":
    """Confirm a dead radio by asking the driver to scan and seeing it REFUSE.

    This is the one signal a simulation cannot fake, and that distinction is the
    whole point. assoc_fail / ssidpw_fail and friends make a client fail to JOIN,
    and a client in a dead RF corner sees nothing either -- both look identical
    to ``sees_aps == False``, which is why the ladder has to be sim-aware and
    slow. But no simulation, and no absence of APs, makes the kernel reject the
    scan request itself. ``command failed: Operation not permitted (-1)`` means
    the driver declined, i.e. the hardware never brought RF up.

    Deliberately NOT part of _guest_health_probe: this triggers an ACTIVE scan,
    which disrupts a working client's association and scan cache. It is only
    called once a client is already classified as broken, where there is nothing
    left to disrupt.

    Returns True (refused → dead), False (scan worked → NOT a dead radio), or
    None when the guest agent did not answer — callers must not escalate on None.
    """
    # Only needed here.
    from . import pve_cmds
    # Bring the wifi interface up and see if a scan is refused.
    script = (
        "W=$(ls /sys/class/net 2>/dev/null | grep -m1 -E '^wl'); "
        "[ -n \"$W\" ] || exit 1; "
        "ip link set \"$W\" up 2>/dev/null; "
        # rc==0 only when the scan was REFUSED. An empty-but-successful scan
        # exits non-zero here and is therefore NOT treated as a dead radio.
        "iw dev \"$W\" scan 2>&1 "
        "| grep -qiE 'not permitted|not supported|network is down|resource busy'"
    )
    # No guest agent means unknown; else run the scan check.
    try:
        if not await pve_cmds.qm_agent_ping(vid):
            return None
        return bool(await pve_cmds.qm_guest_exec_shell(
            vid, script, exec_timeout=30, outer_timeout=45))
    except Exception:  # noqa: BLE001 — QGA hiccup → unknown, never escalate
        return None


async def _guest_failure_sim_active(vid: int) -> "Optional[bool]":
    """Is this client running a sim that DELIBERATELY breaks association?

    assoc_fail / ssidpw_fail / auth_fail / port_flap exist to make a client fail
    to associate -- that is the product working. To the dongle-health ladder it
    is indistinguishable from a broken radio, so without this the fleet would
    reboot, reclone and finally QUARANTINE the dongles of every client running an
    intentional failure sim, destroying their VMs mid-test.

    Resolved by the client's OWN parser (ini-parser + common.sh: derive_username,
    derive_bucket, the user-overrides simulation_id pin) rather than re-reading
    simulation.conf here -- the bucket/user/global merge has real precedence
    rules and a second implementation of them would drift.

    Returns None when it cannot be determined; callers treat that as "maybe",
    not "no". Getting this wrong in the permissive direction leaves a broken
    dongle un-quarantined for a while; getting it wrong the other way destroys a
    working test VM. The no_scan class is never gated on this, so a genuinely
    dead radio is still caught regardless.
    """
    # Only needed here.
    from . import pve_cmds
    # Use the client's own scripts to find its simulation and check its type.
    script = (
        "set +e; "
        "[ -r /usr/local/scripts/simulation.conf ] || exit 3; "
        ". /usr/local/scripts/ini-parser.sh >/dev/null 2>&1 || exit 3; "
        ". /usr/local/scripts/common.sh    >/dev/null 2>&1 || exit 3; "
        "process_ini_file /usr/local/scripts/simulation.conf >/dev/null 2>&1 || exit 3; "
        "derive_username >/dev/null 2>&1; derive_bucket >/dev/null 2>&1; "
        "sid=\"s${bucket}\"; "
        "u=$(get_value \"$username\" simulation_id 2>/dev/null); "
        "case \"$u\" in s[0-9]) sid=\"$u\";; esac; "
        "for k in assoc_fail ssidpw_fail auth_fail port_flap; do "
        "  v=$(get_value \"$sid\" \"$k\" 2>/dev/null); "
        "  [ \"$v\" = on ] && { echo ACTIVE; exit 0; }; "
        "done; echo IDLE; exit 0"
    )
    # Run it; no answer means unknown.
    try:
        out = await pve_cmds.qm_guest_exec_shell_out(vid, script)
    except Exception:  # noqa: BLE001
        return None
    if out is None:
        return None
    # ACTIVE or IDLE from the output.
    t = (out or "").strip()
    if "ACTIVE" in t:
        return True
    if "IDLE" in t:
        return False
    return None          # exit 3 / unparseable -> unknown, NOT "no"


async def _guest_visible_ssids(vid: int) -> "Optional[list]":
    """The SSIDs this client's radio can currently SEE, from its cached scan.

    Turns "no_scan" from a verdict into evidence: an empty list on a box whose
    neighbours see a dozen APs is a dead radio, and for no_assoc it answers the
    next question immediately -- is the SSID we want even on air? Read-only and
    CACHE-ONLY (nmcli --rescan no / iw scan dump): forcing a live scan would
    disrupt a working client, and this runs per unhealthy client per probe.

    Returns None when it cannot be determined (QGA down, no tooling) -- callers
    must not read that as "sees nothing", which is the whole point of the check.
    """
    # Only needed here.
    from . import pve_cmds
    # List cached scan results as "signal|ssid", strongest first.
    script = (
        "nmcli -t -f SIGNAL,SSID dev wifi list --rescan no 2>/dev/null "
        "| awk -F: 'NF>1 && $2!=\"\" {print $1\"|\"$2}' | sort -rn | head -12; "
        "test -s /dev/null"
    )
    # Run it; no answer means unknown.
    try:
        out = await pve_cmds.qm_guest_exec_shell_out(vid, script)
    except Exception:  # noqa: BLE001
        return None
    if out is None:
        return None
    # Parse each line, keeping each SSID once.
    seen, rows = set(), []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line or "|" not in line:
            continue
        sig, _, ssid = line.partition("|")
        ssid = ssid.strip()
        if not ssid or ssid in seen:
            continue
        seen.add(ssid)
        try:
            rows.append({"ssid": ssid, "signal": int(sig)})
        except ValueError:
            rows.append({"ssid": ssid, "signal": None})
    return rows


def _classify_guest_health(probe) -> str:
    """Map a _guest_health_probe result to a state + the remediation it implies:
      unknown    (QGA down)                → never escalate blind
      no_driver  (USB present, no netdev)  → reboot (cheap) / flag in UI
      radio_dead (netdev up, sees NO APs, impossible txpower) → RF never came up
                 → straight to quarantine once confirmed; reboot/reclone cannot
                   fix hardware and only burn provisioning cycles
      no_scan    (netdev up, sees NO APs)  → dead radio → reclone/swap/quarantine
      no_assoc   (netdev up, sees APs, not associated) → dongle/RF suspect
      no_gateway (associated, no L3)       → INFRA problem → ALARM, do NOT reclone
      healthy.

    no_scan vs no_assoc matters because they imply different faults: a radio
    that scans NOTHING is almost certainly dead hardware, while one that sees
    APs but will not join is equally consistent with a wrong PSK or a downed
    SSID -- an infra/config fault a reclone should not be chasing. Both climb
    the same ladder today; separating them makes the UI honest and leaves room
    to treat them differently later."""
    # Check from the most basic failure up.
    if probe is None:
        return "unknown"
    if not probe.get("netdev_present"):
        return "no_driver"
    if not probe.get("associated"):
        # Only consult sees_aps on the NOT-associated path. An associated client
        # may legitimately hold an empty scan cache, so testing it fleet-wide
        # would false-flag healthy dongles.
        if probe.get("sees_aps") is False:
            # radio_dead is a STRICTER no_scan: the radio also reports an
            # impossible txpower, so it never completed RF init. Kept separate
            # because it earns a different remedy — a reboot or reclone cannot
            # revive hardware that never brought RF up, and climbing the full
            # ladder just burns provisioning cycles on a dongle that will never
            # work. Still only a candidate here: the caller confirms with
            # _guest_radio_scan_refused() before shedding anything.
            if probe.get("radio_dead_hint"):
                return "radio_dead"
            return "no_scan"
        return "no_assoc"
    # Associated but no gateway.
    if not probe.get("gateway_ok"):
        return "no_gateway"
    return "healthy"


def build_idle_reason(culled: Dict[str, List[str]], any_present: bool,
                      sim_phy: str) -> str:
    """The provision loop's reason string when no dongle is left to place a VM on.

    That state is NOT automatically a fault. The fleet is meant to run EVERY
    dongle, so "every dongle is already driving a VM" is the goal, and reporting
    it as ``no eligible dongles`` made a fully-deployed host read as broken on
    the Auto-Provisioning card.

    So: lead with the deployed COUNT whenever at least one dongle is in use, and
    reserve the fault wording for when nothing is deployed and something is
    genuinely wrong (none present, all sidelined, all the wrong type). Sidelined
    counts still ride along — "8 in use; 2 quarantined" must not read the same
    as a clean 8.

    Callers that key on this string must accept BOTH prefixes; see
    ``fleet_health_alert._eval_dongle_shed``.
    """
    # Count dongles in use and list the sidelined groups.
    n_assigned = len(culled.get("assigned") or [])
    sidelined = []
    if culled.get("quarantined"):
        sidelined.append(f"{len(culled['quarantined'])} quarantined")
    if culled.get("excluded"):
        sidelined.append(f"{len(culled['excluded'])} excluded")
    if culled.get("type"):
        sidelined.append(f"{len(culled['type'])} wrong type for sim_phy={sim_phy}")
    # Some in use: report the deployed count.
    if n_assigned:
        return (f"all dongles deployed ({n_assigned} in use"
                + (f"; {', '.join(sidelined)}" if sidelined else "") + ")")
    # None in use: explain why.
    detail = "; ".join(f"{k}={v}" for k, v in culled.items() if v)
    if not any_present:
        detail = "none present"
    elif not detail:
        detail = f"none match sim_phy={sim_phy}"
    return f"no eligible dongles ({detail})"


def recently_actioned_vmids(now: Optional[float] = None,
                            within_s: Optional[float] = None) -> Set[int]:
    """VMIDs the dongle-health ladder acted on recently.

    For OTHER recovery paths to skip: a VM the ladder just rebooted is silent by
    design for a minute or two, and reads identically to a hung guest.
    """
    # Time now and the window to look back.
    now = time.time() if now is None else now
    win = _HEALTH_ATTEMPT_COOLDOWN_S if within_s is None else within_s
    out: Set[int] = set()
    # Collect VMIDs whose last health action falls inside the window.
    try:
        for rec in (load_usb_state().get("dongle_health") or {}).values():
            r = rec or {}
            ts, vid = r.get("last_attempt"), r.get("vmid")
            if (isinstance(ts, (int, float)) and vid not in (None, "")
                    and 0 <= (now - float(ts)) < win):
                try:
                    out.add(int(vid))
                except (TypeError, ValueError):
                    continue
    except Exception as e:  # noqa: BLE001 — never block a caller on this
        logger.debug("recently_actioned_vmids: %s", e)
    return out


def _usb_port_reset(bus: str) -> bool:
    """Host-side USB reset — de-authorize then re-authorize the device so it
    re-enumerates (the guest's usb-host sees a re-plug). Best-effort."""
    # Toggle the device's authorized flag off then on.
    path = f"/sys/bus/usb/devices/{bus}/authorized"
    try:
        with open(path, "w") as f:
            f.write("0")
        with open(path, "w") as f:
            f.write("1")
        # Record it. The kernel logs this as "USB disconnect" + "new ... USB
        # device", and disconnect is a category the diagnostic counts as
        # evidence -- so without this the agent's own recovery attempts read
        # back as proof the dongle is failing.
        # Note the reset so it isn't mistaken for a fault.
        try:
            from . import usb_diagnostics as _ud
            _ud.record_port_reset(bus)
        except Exception:  # noqa: BLE001 — attribution is never worth a failure
            pass
        return True
    except OSError as e:  # noqa: BLE001
        logger.warning(f"usb reset {bus}: {e}")
        return False


async def _reattach_usb(vid: int, bus: str) -> bool:
    """Hot detach + re-add the bus passthrough (``qm set -delete usbN`` then
    ``-usbN host=<bus>``) so QEMU re-grabs the dongle without a full reboot.

    Recorded like usb_reset: this DELIBERATELY takes the dongle away from the
    VM, which the detach detector would otherwise count as the dongle dropping
    its own passthrough -- three of those and the bus is quarantined for
    "chronic detach" on perfectly good hardware.
    """
    # Only needed here.
    from . import pve_cmds
    # Note the reset so it isn't mistaken for a fault.
    try:
        from . import usb_diagnostics as _ud
        _ud.record_port_reset(bus)
    except Exception:  # noqa: BLE001 — attribution is never worth a failure
        pass
    # Read the VM config.
    try:
        cfg = await pve_cmds.qm_config(vid)
    except Exception:  # noqa: BLE001
        return False
    # Find the usbN entry for this bus.
    key = next((k for k, v in (cfg or {}).items()
                if str(k).startswith("usb") and f"host={bus}" in str(v)), None)
    if not key:
        return False
    # Remove it, wait, then add it back.
    await pve_cmds._run(["qm", "set", str(vid), "-delete", key], check=False, timeout=30)
    await asyncio.sleep(1)
    await pve_cmds._run(["qm", "set", str(vid), f"-{key}", f"host={bus}"], check=False, timeout=30)
    return True


async def dongle_health_check_and_recover(agent, present) -> int:
    """Per-client dongle-health watchdog + recovery ladder. For each RUNNING dongle
    VM whose dongle is attached host-side (usbfs):

    * Guest can't ``lsusb`` it (``not_visible``) → the bus ladder: usb_reset ->
      reattach -> reboot -> reclone -> quarantine (``_HEALTH_LADDER``).
    * lsusb-visible but the in-guest probe says it's not WORKING:
        - ``no_driver`` / ``no_assoc`` (incl. firmware crash) → the VISIBLE
          sub-ladder reboot -> reclone -> quarantine (``_HEALTH_LADDER_VISIBLE``);
          usb_reset/reattach are useless once the device already enumerated.
        - ``no_gateway`` (associated but gateway unreachable) → ALARM ONLY, never
          escalated: it's an UPSTREAM/infra fault, not the dongle, and recloning
          would just churn the fleet.
    * ``healthy`` clears the bus's fail counter.

    One stage per bus per _HEALTH_ATTEMPT_COOLDOWN_S so the guest can recover
    between attempts. Returns the number of VMs acted on. Never raises."""
    # Only needed here.
    import time as _t
    from . import pve_cmds, cs_sim
    # Load state: bus map, ladder progress and in-guest health.
    st = load_usb_state()
    b2v = st.get("bus_to_vmid") or {}
    health = st.setdefault("dongle_health", {})
    gh = st.setdefault("guest_health", {})   # per-bus in-guest state → CS telemetry
    # Time now, count of VMs acted on, and whether state needs saving.
    now = _t.time()
    acted = 0
    dirty = False

    def _set_gh(bus, vid, state, probe=None):
        """Record the per-bus in-guest health state; dirty + ALARM only on CHANGE.
        no_gateway/no_driver/not_visible are logged at ERROR (loud alarm — these
        are the states the operator must see); no_assoc at WARNING."""
        nonlocal dirty
        # Store the new state; on a change, mark dirty and log problems.
        prev = (gh.get(bus) or {}).get("state")
        gh[bus] = {"state": state, "probe": probe, "vmid": vid, "at": now}
        if prev != state:
            dirty = True
            if state != "healthy":
                lvl = (logging.ERROR if state in ("no_gateway", "no_driver",
                                                  "not_visible") else logging.WARNING)
                logger.log(lvl, "dongle health: VM %s bus %s → %s (probe=%s)",
                           vid, bus, state, probe)

    async def _escalate(bus, vid, ladder, reason):
        """Climb *ladder* one stage per cooldown for a broken dongle on *bus*.
        Shared by the lsusb-invisible path (_HEALTH_LADDER) and the visible-but-
        broken path (_HEALTH_LADDER_VISIBLE). One stage per _HEALTH_ATTEMPT_
        COOLDOWN_S so the guest has time to recover between attempts."""
        nonlocal dirty, acted
        # A QUARANTINED bus is one the system has already given up on -- and a
        # PERMANENT one (5 strikes) is never coming back on its own. Climbing the
        # recovery ladder on it is pure thrash: usb_reset writes authorized 0/1,
        # which the kernel logs as a disconnect plus an instant re-enumeration,
        # so the agent manufactures the very "flapping" that quarantined the bus.
        # Measured on svr-01: 1005 such events in 24h on ONE controller, while
        # three identical nodes logged zero. The provisioning paths all consult
        # _read_quarantine(); this path never did.
        #
        # Non-permanent quarantine still self-clears after an hour and gets
        # retried by the normal provisioning pass, so nothing is lost by not
        # resetting it here.
        try:
            # Skip buses already quarantined for good.
            _qt = (_read_quarantine() or {}).get(bus) or {}
            if _qt.get("permanent") or int(_qt.get("fails", 0)) >= QUARANTINE_MAX_FAILS:
                return
        except Exception:  # noqa: BLE001 — never block recovery on a read error
            pass
        # This bus's ladder progress and the wait it needs.
        h = health.setdefault(bus, {"fails": 0, "last_attempt": 0.0, "stage": ""})
        cooldown = (_REBOOT_BEFORE_RECLONE_S if h.get("stage") == "reboot"
                    else _HEALTH_ATTEMPT_COOLDOWN_S)
        # Wait out the cooldown.
        if now - float(h.get("last_attempt", 0)) < cooldown:
            return                                     # cooling down
        # Next stage on the ladder; record the attempt.
        stage = ladder[min(h["fails"], len(ladder) - 1)]
        h["fails"] += 1
        h["last_attempt"] = now
        h["stage"] = stage
        # Stamp the VM so guest_watchdog can tell that THIS ladder just acted on
        # it. The two recovery paths are independent and each honours only its
        # OWN cooldown, so without this the ladder can qm_stop_force/qm_start a
        # VM and the watchdog -- probing 300s later, mid-boot -- reads it as hung
        # and escalates to its own reset. Two recovery systems fighting over one
        # VM, each provoking the other's trigger.
        # Remember the VM, mark state dirty and count the action.
        h["vmid"] = vid
        dirty = True
        acted += 1
        logger.warning("dongle health: VM %s bus %s %s — recovery stage '%s' "
                       "(attempt %d)", vid, bus, reason, stage, h["fails"])
        # Run the chosen stage.
        try:
            # Reset the USB port.
            if stage == "usb_reset":
                _usb_port_reset(bus)
            # Detach and reattach the passthrough.
            elif stage == "reattach":
                await _reattach_usb(vid, bus)
            # Hard-stop and restart the VM.
            elif stage == "reboot":
                await pve_cmds.qm_stop_force(vid)
                await asyncio.sleep(2)
                await pve_cmds.qm_start(vid)
            # Destroy the VM and forget the bus so a fresh VM is provisioned.
            elif stage == "reclone":
                await cs_sim.destroy_vm(agent, vid, bus=bus)
                b2v.pop(bus, None)
                (st.get("vmid_to_bus") or {}).pop(str(vid), None)
                health.pop(bus, None)
                gh.pop(bus, None)                      # loop re-provisions a fresh VM
            # Quarantine the bus, destroy the VM and forget the bus.
            elif stage == "quarantine":
                quarantine_bus(bus, "dongle unrecoverable — " + reason)
                await cs_sim.destroy_vm(agent, vid, bus=bus)
                b2v.pop(bus, None)
                (st.get("vmid_to_bus") or {}).pop(str(vid), None)
                health.pop(bus, None)
                gh.pop(bus, None)
                logger.error("dongle health: bus %s QUARANTINED (unrecoverable) — "
                             "replace/inspect the dongle", bus)
        except Exception as e:  # noqa: BLE001 — one bad recovery never kills the loop
            logger.warning("dongle health: stage '%s' for VM %s failed: %s",
                           stage, vid, e)
    # Check each dongle that has a VM.
    for bus, vmid in list(b2v.items()):
        # Stop once this pass has acted on enough VMs.
        if acted >= _HEALTH_MAX_PER_PASS:
            logger.info("dongle health: per-pass cap (%d) reached — remaining "
                        "unhealthy clients are handled on later passes",
                        _HEALTH_MAX_PER_PASS)
            break
        # Skip bad VMIDs.
        try:
            vid = int(vmid)
        except (TypeError, ValueError):
            continue
        # Only watch a present + host-attached (usbfs) dongle; the host-detached
        # case is reclone-on-detach's job, not this one.
        if bus not in present or not _bus_attached(bus):
            dirty = health.pop(bus, None) is not None or dirty
            dirty = gh.pop(bus, None) is not None or dirty
            continue
        # Only running VMs are checked; clear state for stopped ones.
        try:
            running = bool((await pve_cmds.vm_status(vid)).get("running"))
        except Exception:  # noqa: BLE001
            running = False
        if not running:
            dirty = health.pop(bus, None) is not None or dirty
            dirty = gh.pop(bus, None) is not None or dirty
            continue
        # Ask the guest whether it sees the dongle.
        seen = await _guest_sees_dongle(vid, present[bus].get("vidpid"))
        if seen is None:
            continue                                   # QGA down — can't tell
        if seen:
            # lsusb-visible does NOT mean WORKING — the dongle can be enumerated
            # but have no driver bound, never associate, or associate with no
            # gateway. Deeper READ-ONLY probe classifies it; act on the class.
            # Visible: probe whether it actually works.
            _hp = await _guest_health_probe(vid)
            _hs = _classify_guest_health(_hp)
            if _hs == "unknown":
                continue                               # QGA down mid-probe — keep last-known
            if _hs == "healthy":
                _set_gh(bus, vid, "healthy", _hp)      # clears badge + any bad streak
                dirty = health.pop(bus, None) is not None or dirty
                continue
            # Visible-but-broken (no_driver / no_assoc / no_gateway). DEBOUNCE
            # (_VISIBLE_CONFIRM): require consecutive bad probes before we surface
            # the badge / alarm / escalate, so a flood sim's expected transient
            # gateway loss never false-flags a healthy dongle. gh carries the
            # running streak; the badge stays clear (state=healthy) until confirmed.
            # Count consecutive identical bad results; act only once confirmed.
            g = gh.get(bus) or {}
            streak = int(g.get("streak", 0)) + 1 if g.get("cand") == _hs else 1
            confirmed = streak >= _VISIBLE_CONFIRM
            # Capture what the radio can SEE for the wifi-side faults. Only for
            # those states (not every unhealthy client) so a no_driver box, whose
            # radio cannot scan by definition, does not pay for a guest exec.
            # For scan/association faults, also note which SSIDs it can see.
            _ssids = g.get("ssids")
            if _hs in ("no_scan", "no_assoc", "radio_dead"):
                _got = await _guest_visible_ssids(vid)
                if _got is not None:
                    _ssids = _got
            # Store the candidate state (shown as healthy until confirmed).
            gh[bus] = {"state": _hs if confirmed else "healthy", "cand": _hs,
                       "streak": streak, "probe": _hp, "vmid": vid, "at": now,
                       "ssids": _ssids}
            dirty = True
            if not confirmed:
                continue                               # still watching — no action yet
            if streak == _VISIBLE_CONFIRM:             # alarm once, on confirmation
                _lvl = (logging.ERROR
                        if _hs in ("no_gateway", "no_driver", "no_scan", "radio_dead")
                        else logging.WARNING)
                logger.log(_lvl, "dongle health: VM %s bus %s CONFIRMED %s over %d "
                           "probes (probe=%s)", vid, bus, _hs, streak, _hp)
            # SSID VISIBLE + a deliberate failure sim running => the client is
            # SUPPOSED to be unassociated. Do not climb the ladder: rebooting,
            # recloning and finally quarantining a dongle mid-test destroys a
            # working VM and the test with it. Operator rule: "if a failure sim
            # is running but the SSID is seen, do not QT the dongle; if no SSID
            # is seen that is ALWAYS a problem."
            #
            # Scoped to no_assoc ONLY. no_scan (radio sees nothing at all) is
            # never gated on this — no failure sim makes a radio blind, so that
            # stays a hardware fault and still escalates to quarantine.
            # No association: hold off if a failure simulation may be the cause.
            if _hs == "no_assoc":
                _fs = await _guest_failure_sim_active(vid)
                if _fs is not False:      # True or UNKNOWN -> hold off
                    gh[bus] = dict(gh.get(bus) or {},
                                   held_by_sim=True, held_unknown=(_fs is None))
                    if streak == _VISIBLE_CONFIRM:
                        logger.info(
                            "dongle health: VM %s bus %s no_assoc but a failure "
                            "sim is %s and APs ARE visible — NOT escalating "
                            "(intentional test failure, not a bad dongle)",
                            vid, bus, "active" if _fs else "indeterminate")
                    dirty = health.pop(bus, None) is not None or dirty
                    continue
                gh[bus] = dict(gh.get(bus) or {}, held_by_sim=False,
                               held_unknown=False)
            # No gateway is a network problem: alarm only, never escalate.
            if _hs == "no_gateway":
                # Associated (L2 up) but the gateway is unreachable ~15 min → an
                # UPSTREAM/infra problem, NOT the dongle. Rebooting/recloning won't
                # fix it and just CHURNS the fleet — ALARM only, NEVER escalate.
                # Clear the recovery counter (not a dongle fault). This is the
                # mid-run-broken-client hole, now visible in the Hub UI ('no gw').
                dirty = health.pop(bus, None) is not None or dirty
                continue
            # Possibly dead radio: confirm by checking whether a scan is refused.
            if _hs == "radio_dead":
                # Confirm before shedding. The txpower hint alone is not enough:
                # some Realtek out-of-tree drivers report a bogus value on a
                # perfectly good dongle, and quarantining working hardware is a
                # worse outcome than a slow ladder. _guest_radio_scan_refused
                # asks the driver to scan and checks whether it REFUSES — the one
                # signal no simulation and no absence of APs can produce.
                _refused = await _guest_radio_scan_refused(vid)
                if _refused is not True:
                    # Unconfirmed (scan worked, or QGA went away). Fall back to
                    # the normal no_scan handling rather than trusting the hint.
                    logger.info(
                        "dongle health: VM %s bus %s looked radio_dead (impossible "
                        "txpower) but the scan was %s — treating as no_scan and "
                        "climbing the normal ladder",
                        vid, bus,
                        "accepted" if _refused is False else "indeterminate")
                    await _escalate(bus, vid, _HEALTH_LADDER_VISIBLE,
                                    "lsusb-visible but no_scan")
                    continue
                # Proven dead: RF never initialised. A reboot or reclone cannot
                # revive hardware, and climbing the ladder would burn several
                # provisioning cycles and a VM rebuild before reaching the same
                # place. Go straight to the quarantine rung.
                logger.error(
                    "dongle health: VM %s bus %s RADIO DEAD — impossible txpower "
                    "AND the driver refused to scan. Neither is producible by a "
                    "failure sim, so this is hardware. Quarantining the bus "
                    "without climbing the ladder (probe=%s)", vid, bus, _hp)
                await _escalate(bus, vid, ["quarantine"],
                                "radio never initialised (txpower impossible, "
                                "scan refused)")
                continue
            # no_driver / no_assoc confirmed → climb the VISIBLE-broken sub-ladder
            # (reboot → reclone → quarantine); usb_reset/reattach are useless once
            # the device already enumerated in the guest.
            # Other faults climb the visible ladder.
            await _escalate(bus, vid, _HEALTH_LADDER_VISIBLE,
                            "lsusb-visible but %s" % _hs)
            continue
        # Not visible in the guest: climb the full ladder.
        _set_gh(bus, vid, "not_visible")               # guest can't even lsusb it
        await _escalate(bus, vid, _HEALTH_LADDER, "not visible in guest")
    # Save state if anything changed.
    if dirty:
        save_usb_state(st)
    return acted


def current_visible_ssids() -> "Dict[str, list]":
    """``{str(vmid): [{ssid, signal}, ...]}`` — what each unhealthy client's radio
    can SEE, for stamping onto CS telemetry beside the health state. Turns a
    no_scan verdict into evidence (empty list while its neighbours see a dozen
    APs = dead radio) and answers the obvious no_assoc follow-up: is the SSID we
    want even on air? Absent for healthy clients — never collected for them."""
    try:
        # Map each VM to the SSIDs recorded for it.
        out: "Dict[str, list]" = {}
        for rec in (load_usb_state().get("guest_health") or {}).values():
            vid, ssids = rec.get("vmid"), rec.get("ssids")
            if vid is not None and isinstance(ssids, list):
                out[str(vid)] = ssids
        return out
    except Exception:  # noqa: BLE001
        return {}


def current_guest_health() -> "Dict[str, str]":
    """``{str(vmid): in-guest health state}`` from ``usb_state.guest_health`` —
    for stamping the CS telemetry VM rows so the Hub UI can flag a dongle that is
    lsusb-visible but has no driver / never associated / has no gateway. States:
    healthy / no_driver / no_scan / no_assoc / no_gateway / not_visible.
    Best-effort."""
    try:
        # Map each VM to its recorded health state.
        out: "Dict[str, str]" = {}
        for rec in (load_usb_state().get("guest_health") or {}).values():
            vid, state = rec.get("vmid"), rec.get("state")
            if vid is not None and state:
                out[str(vid)] = state
        return out
    except Exception:  # noqa: BLE001
        return {}


async def hostname_audit_and_restamp(agent) -> int:
    """Audit EVERY managed sim VM's IN-GUEST hostname against its expected
    identity (``_vm_name(vmid)`` from vm_names.json) and re-stamp + reboot any
    whose clone-time stamp silently failed.

    Covers all tiers. This used to walk ``bus_to_vmid`` — the USB dongle map,
    i.e. T2 only — so T1/T3 PCI-passthrough VMs were never audited and a
    mis-stamped one stayed misnamed (and therefore untagged) forever — the guest still carries the TEMPLATE
    hostname (e.g. ``sim-rpi-0000``). A mis-named clone never matches its
    registered client, so it gets no sim tags and reports the wrong identity;
    this converges it. The Proxmox config name (``qm clone --name``) is set
    separately and stays correct, so it CAN'T be trusted as the actual hostname —
    we ask the guest over QGA.

    Fire-and-forget: re-stamp (idempotent) then reboot to apply; the NEXT pass
    verifies (non-blocking — never waits out a reboot). Throttled per VM via
    ``usb_state['hostname_fix']`` {attempts,last} and capped at _HOSTNAME_FIX_MAX
    so a box that can't take the stamp doesn't reboot-loop. Past the cap the VM
    is destroyed (PVE-side, no QGA needed) so the provisioning loop reclones a
    fresh one into the freed slot on a later pass — re-stamp+reboot alone used
    to just give up silently forever past the cap (operator/reclone territory,
    with nothing ever surfacing it). Never raises. Returns VMs re-stamped
    (does NOT count destroys — those free a slot rather than fix one in place)."""
    # Only needed here.
    import time as _t
    from . import pve_cmds
    from . import cs_guard
    # Load state: bus map and per-VM fix attempts.
    st = load_usb_state()
    b2v = st.get("bus_to_vmid") or {}
    fixes = st.setdefault("hostname_fix", {})
    # Time now, count of VMs fixed, and whether state needs saving.
    now = _t.time()
    acted = 0
    dirty = False
    # Candidate VMs = every managed sim VM on this host, NOT just the dongle map.
    # bus_to_vmid holds T2 (USB) VMs only — that is literally how compute_vm_tiers
    # defines T2 — so auditing it alone left T1/T3 (PCI-passthrough) VMs with NO
    # hostname enforcement. A mis-stamped T1 kept the template hostname forever,
    # never matched its registered client, and so never got sim tags. There is no
    # pci_to_vmid map to add (PCI auto-provisioning is still pending), so
    # enumerate the host and filter with the standard sim guard: the 90000 floor
    # plus the protected set. vm_names.json is keyed by vmid across the whole
    # range and is tier-agnostic, so the identity source already covers T1/T3.
    # Gather candidates: VMs in the dongle map first.
    protected = _protected_vmids(agent)
    candidates: List[int] = []
    seen_vids = set()
    b2v_vids = set()
    for vmid in list(b2v.values()):
        try:
            vid = int(vmid)
        except (TypeError, ValueError):
            continue
        b2v_vids.add(vid)
        if vid not in seen_vids:
            seen_vids.add(vid)
            candidates.append(vid)
    # Then every other simulation VM on the host.
    try:
        for vid in await pve_cmds.list_qemu_vmids():
            if vid in seen_vids:
                continue
            if not cs_guard.is_sim_vm(vid, protected):
                continue          # below the 90000 floor or protected — never touch
            seen_vids.add(vid)
            candidates.append(vid)
    except Exception as e:  # noqa: BLE001 — fall back to the dongle map alone
        logger.debug("hostname audit: host VM enumeration failed (%s) — "
                     "auditing the dongle map only", e)
    # Check each candidate.
    for vid in candidates:
        # Stop once this pass has acted on enough VMs.
        if acted >= _HOSTNAME_FIX_MAX_PER_PASS:
            logger.info("hostname audit: per-pass cap (%d) reached — remaining "
                        "misnamed VMs converge on later passes",
                        _HOSTNAME_FIX_MAX_PER_PASS)
            break
        # The name it should have; skip if none.
        expected = _vm_name(vid)
        if not expected:
            continue                                   # unmapped vmid — no identity to enforce
        if vid not in b2v_vids:
            # Newly in scope (non-T2). Templates share the sim VMID range and a
            # template must never be re-stamped or rebooted, so check explicitly
            # rather than relying on "its QGA is down" — a running template would
            # otherwise be a candidate. T2s came from the dongle map and are
            # provisioned clones by construction, so they skip the extra call.
            try:
                if await pve_cmds.is_template(vid, "qemu"):
                    continue
            except Exception:  # noqa: BLE001 — unknown → treat as template, skip
                continue
        # This VM's fix history; skip while cooling down.
        rec = fixes.get(str(vid)) or {}
        if now - float(rec.get("last", 0)) < _HEALTH_ATTEMPT_COOLDOWN_S:
            continue                                   # let a just-fired reboot/destroy come back
        # Too many attempts: destroy it so it gets recloned.
        if int(rec.get("attempts", 0)) >= _HOSTNAME_FIX_MAX:
            # Re-stamp+reboot never took after _HOSTNAME_FIX_MAX tries. This used
            # to just `continue` (skip) forever — the strike record sat here with
            # nothing else ever reading it (unlike guest_health's telemetry
            # pipeline), so the VM was silently abandoned: it kept the template
            # hostname, never matched its registered client, and no operator was
            # ever told. Destroy it instead — PVE-side, so it doesn't need QGA up
            # (which may be exactly why the stamp never took) — and the
            # provisioning loop's normal reconcile (the same mechanism
            # reclone-on-detach below uses) notices the freed slot/dongle and
            # clones a fresh VM into it on a later pass. Works for T1/T2/T3 alike
            # (destroy_vm resolves bus itself when omitted). On failure the strike
            # record's `last` is bumped so this retries next pass instead of
            # being skipped forever by this same check.
            try:
                from . import cs_sim
                await cs_sim.destroy_vm(agent, vid, protected=protected)
                fixes.pop(str(vid), None)  # fresh clone (new vmid) starts with a clean slate
                dirty = True
                logger.error("hostname audit: VM %s still misnamed after %d "
                             "re-stamp attempts — destroyed for reclone",
                             vid, _HOSTNAME_FIX_MAX)
            except Exception as de:  # noqa: BLE001 — best-effort; retried next pass
                fixes[str(vid)] = {**rec, "last": now}
                dirty = True
                logger.warning("hostname audit: reclone-on-giveup for VM %s "
                               "failed (%s) — will retry next pass", vid, de)
            continue
        # Ask the guest its hostname (skip if the guest agent is down).
        try:
            if not await pve_cmds.qm_agent_ping(vid):
                continue                               # QGA down — can't audit
            # READ the hostname and compare here, rather than expressing the
            # compare as an in-guest exit code. Two reasons: the exit-code form
            # silently always-passed for as long as qm_guest_exec_shell returned
            # the qm process rc (see its docstring), and the actual name is what
            # an operator needs in the log — "wrong hostname" without saying what
            # it IS turns every occurrence into an ssh session.
            actual = await pve_cmds.qm_guest_exec_shell_out(
                vid, "hostname", exec_timeout=15, outer_timeout=25)
            # No answer or empty: no evidence, try later.
            if actual is None:
                continue                 # UNKNOWN (exec failed) — no strike, retry later
            actual = actual.strip()
            if not actual:
                continue                 # empty is not evidence of a mismatch
            # Correct: clear any strikes.
            if actual == expected:
                dirty = fixes.pop(str(vid), None) is not None or dirty  # clear any strike
                continue
            # MISMATCH → re-stamp the correct hostname, then reboot to apply.
            # Wrong: count the attempt.
            attempts = int(rec.get("attempts", 0)) + 1
            logger.warning("hostname audit: VM %s wrong in-guest hostname "
                           "(is '%s', expected '%s') — re-stamp + reboot "
                           "(attempt %d/%d)",
                           vid, actual, expected, attempts, _HOSTNAME_FIX_MAX)
            # Re-stamp the hostname (up to 3 tries).
            stamped = False
            for _ in range(3):
                if await pve_cmds.qm_guest_exec_shell(
                        vid, _hostname_stamp_script(expected),
                        exec_timeout=60, outer_timeout=90):
                    stamped = True
                    break
                await asyncio.sleep(3)
            # Stamped: reboot to apply.
            if stamped:
                try:
                    await pve_cmds.qm_guest_exec(vid, "reboot")  # fire-and-forget (agent dies)
                except Exception:  # noqa: BLE001
                    pass
                acted += 1
            # Record the attempt.
            fixes[str(vid)] = {"attempts": attempts, "last": now,
                               "expected": expected, "actual": actual,
                               "stamped": stamped}
            dirty = True
            # Out of attempts: warn that it will be destroyed next pass.
            if attempts >= _HOSTNAME_FIX_MAX:
                logger.error("hostname audit: VM %s still misnamed after %d re-stamp "
                             "attempts (is '%s', expected '%s') — will destroy for "
                             "reclone next pass", vid, attempts, actual, expected)
        except Exception as e:  # noqa: BLE001 — one bad VM never sinks the audit
            logger.warning("hostname audit: VM %s check/restamp failed: %s", vid, e)
    # Save state if anything changed.
    if dirty:
        save_usb_state(st)
    return acted


# ── USB provision state + quarantine (Phase E) ────────────────────────────
# The vmid↔bus state doc (usb_state.json) + orphan registry live in
# usb_state_store; the dongle quarantine + destroy-fail + bus-exclusion state
# lives in usb_quarantine (both re-exported below). The provision loop +
# delete/reclone long-op tasks run on the single asyncio event loop so no lock
# is needed.


async def _vm_usb_bus(vid: int, *, cfg: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """The host USB BUS PATH a qemu VM passes through (``usbN: host=<bus>`` →
    ``<bus>``), or None. Only the bus-path form (e.g. ``5-1.4``) counts — a
    ``host=<vid>:<pid>`` vidpid passthrough isn't our bus-tracked model."""
    # Only needed here.
    from . import pve_cmds
    # Read the VM config.
    if cfg is None:
        try:
            cfg = await pve_cmds.qm_config(vid)
        except Exception:  # noqa: BLE001
            return None
    # Return the bus from the first usbN host=<bus> entry.
    for k, v in (cfg or {}).items():
        if str(k).startswith("usb") and "host=" in str(v):
            val = str(v).split("host=", 1)[1].split(",", 1)[0].strip()
            if val and ":" not in val:
                return val
    return None


async def _vm_has_pci_passthrough(vid: int) -> bool:
    """True if the VM has ANY ``hostpciN`` line — i.e. it is a T1/T3 PCI VM.

    The VMID allocator needs this because a T1/T3 VM is EXACTLY "a VM with no
    USB passthrough", which is also the shape of a half-cloned zombie. Without
    this check the T2 allocator walked from the bottom of the block, found the
    freshly-provisioned T1 VMs (which deliberately keep no usb_state), classed
    them as zombies and DESTROYED them to take their VMIDs for dongles.

    Observed on a clean build: T1 took 90001-90004 with all four controllers at
    15:50, T2 reclaimed them, T1 re-provisioned the same four cards onto 90005+
    at 16:01, T2 ate those too, and the cycle repeated until the dongles ran out
    — leaving the surviving T1s at the TOP of the block (90012-90015). Read from
    the outside that looks like "T1 provisioned last"; it was actually T1 going
    first every time and being eaten. Each cycle also cost four clone+destroy
    pairs, which is real load on the host."""
    # Only needed here.
    from . import pve_cmds
    # Read the config; on error assume it has PCI.
    try:
        cfg = await pve_cmds.qm_config(vid)
    except Exception:  # noqa: BLE001 — unknown → treat as occupied, never reclaim
        return True
    # Any hostpciN entry.
    return any(str(k).startswith("hostpci") for k in (cfg or {}))


async def _vm_has_usb_passthrough(vid: int) -> bool:
    """True if the VM has ANY usb passthrough — ``host=<bus>`` OR
    ``host=<vid:pid>`` — i.e. it's a real dongle VM, NOT a half-cloned zombie.

    Distinct from ``_vm_usb_bus`` (which returns None for the vidpid form): the
    VMID allocator uses this to tell a legit-but-untracked dongle VM (skip it —
    never destroy a real client just because tracking was lost) from a true
    zombie clone (no usb → safe to reclaim). A vidpid-passthrough dongle VM is
    invisible to ``reconcile_bus_map``/``reconcile_vm_configs`` (they re-track
    via ``_vm_usb_bus``), so without this check the allocator would destroy it
    every pass — the 'legit running client keeps getting killed / the reclaim
    hangs and wedges the loop' bug.

    Conservative on uncertainty: a ``qm_config`` failure returns True (treat as
    'might be a real VM, don't destroy') — destroying a real client because a
    transient Proxmox RPC failed is far worse than skipping a real zombie for
    one tick (the next pass retries once the RPC is back)."""
    # Only needed here.
    from . import pve_cmds
    # Read the config; on error assume real.
    try:
        cfg = await pve_cmds.qm_config(vid)
    except Exception:  # noqa: BLE001 — conservative: assume real, skip reclaim
        return True
    # Any usbN host= entry.
    for k, v in (cfg or {}).items():
        if str(k).startswith("usb") and "host=" in str(v):
            return True
    return False


async def reconcile_vm_configs(agent, start: int, end: int,
                               present, now: float, existing,
                               excluded_buses: set[str] | None = None) -> bool:
    """Rebuild bus_to_vmid from each sim VM's ACTUAL usb passthrough (source of
    truth = ``qm config``), so a dongle-backed VM that fell out of the state file
    is re-tracked instead of stranded (a stranded VM is invisible to the
    missing-dongle teardown, which only iterates bus_to_vmid — the "12 VMs, 4
    tracked, nothing sheds" case). Only UNTRACKED sim-range VMs are inspected
    (one ``qm config`` each — ~zero cost once everything is tracked). A present
    dongle → active tracking; an absent dongle → tracked + missing_since=now so
    the teardown counts it down and sheds it. Non-passthrough VMs are never
    touched. USB/IP-owned or intended buses must not be adopted. Returns True
    if anything was re-tracked."""
    # Only needed here.
    from . import pve_cmds
    # VMIDs already tracked.
    st = load_usb_state()
    tracked = {int(v) for v in (st.get("bus_to_vmid") or {}).values()
               if str(v).lstrip("-").isdigit()}
    changed = False
    # Check each untracked, non-template VM in our range.
    for vid in sorted(int(x) for x in existing if str(x).lstrip("-").isdigit()):
        if vid < start or vid > end or vid in tracked:
            continue
        if await pve_cmds.is_template(vid):
            continue
        # Its USB bus; skip if none.
        bus = await _vm_usb_bus(vid)
        if not bus or (excluded_buses and bus in excluded_buses):
            continue  # don't adopt a USB/IP-owned or intended reservation
        # Track it under that bus.
        image = int((st.get("vmid_to_image") or {}).get(str(vid), 1) or 1)
        st.setdefault("bus_to_vmid", {})[bus] = str(vid)
        st.setdefault("vmid_to_bus", {})[str(vid)] = bus
        st.setdefault("vmid_to_image", {})[str(vid)] = image
        # Present clears the missing timer; absent starts it.
        if bus in present:
            st.setdefault("missing_since", {}).pop(bus, None)
            _label = "present"
        else:
            st.setdefault("missing_since", {}).setdefault(bus, now)
            _label = "MISSING — shed countdown started"
        changed = True
        logger.info("reconcile_vm_configs: re-tracked VM %s → bus %s [%s]",
                    vid, bus, _label)
    # Save if anything changed.
    if changed:
        save_usb_state(st)
    return changed


async def release_stale_assignments(existing) -> int:
    """Release bus_to_vmid entries whose VM no longer ACTUALLY passes the dongle
    through — the VM is gone, was reconfigured onto a DIFFERENT bus (dongle
    re-enumerated to a new port after replug), or lost its usb passthrough
    entirely. ``reconcile_vm_configs`` only ADDS (re-tracks); without this a bus
    stays "assigned" FOREVER after heavy delete/recreate/replug thrashing, so the
    freed dongle never becomes eligible again — the "no eligible dongles
    (assigned=[...])" stall. A vidpid-form passthrough (has usb but no bus-path we
    can read via ``_vm_usb_bus``) is left ALONE — can't verify it by bus, so
    conservatively keep it (never strand a real client). A STOPPED VM whose config
    still names this bus is also kept (it legitimately owns the dongle). Returns
    the number released."""
    # Load state and the set of existing VMs.
    st = load_usb_state()
    b2v = st.get("bus_to_vmid") or {}
    existset = {int(x) for x in existing if str(x).lstrip("-").isdigit()}
    released = 0
    # Check each tracked bus.
    for bus, vmid in list(b2v.items()):
        try:
            vid = int(vmid)
        except (TypeError, ValueError):
            continue
        stale = False
        # Stale if the VM is gone, moved buses, or lost its passthrough.
        if vid not in existset:
            stale = True                                    # VM gone
        else:
            actual = await _vm_usb_bus(vid)
            if actual == bus:
                continue                                    # VM passes through THIS bus — valid
            if actual is not None:
                stale = True                                # VM moved to a different bus
            elif not await _vm_has_usb_passthrough(vid):
                stale = True                                # VM has NO passthrough → lost its dongle
            # else: vidpid-form passthrough (host=vid:pid) — can't verify, keep
        # Release a stale bus.
        if stale:
            b2v.pop(bus, None)
            if (st.get("vmid_to_bus") or {}).get(str(vid)) == bus:
                st["vmid_to_bus"].pop(str(vid), None)
            (st.get("missing_since") or {}).pop(bus, None)
            released += 1
            logger.info("provision loop: released stale assignment bus %s -> VM %s "
                        "(gone / reconfigured / no passthrough) — dongle re-eligible", bus, vid)
    # Save if anything was released.
    if released:
        save_usb_state(st)
    return released


# ── present-dongle discovery ──────────────────────────────────────────────


def scan_present_dongles(dongle_vidpids: Set[str],
                          certified_types: Optional[Dict[str, str]] = None, *,
                          include_exported: bool = True
                          ) -> Dict[str, Dict[str, Any]]:
    """Scan /sys/bus/usb/devices for currently-present dongles whose vid:pid is
    in the configured set (bash ``scan_usb_devices`` 1537-1620). Returns
    ``{bus_path: {vidpid, product, type}}``. ``type`` comes from the certified
    map (default 'wireless'). Exporters use the raw default; local provisioning
    passes ``include_exported=False`` to exclude USB/IP-owned devices."""
    # Results and the devices directory.
    from .remote_usb import _bound_busids
    exported = set() if include_exported else _bound_busids()
    certified_types = certified_types or {}
    out: Dict[str, Dict[str, Any]] = {}
    base = "/sys/bus/usb/devices"
    # List devices; none if unreadable.
    try:
        entries = os.listdir(base)
    except OSError:
        return out
    # Each device entry that is a configured dongle.
    for name in entries:
        if ":" in name or name in exported:
            continue
        dev = os.path.join(base, name)
        if not os.path.isdir(dev):
            continue
        vid = _read_sysfs(os.path.join(dev, "idVendor"))
        pid = _read_sysfs(os.path.join(dev, "idProduct"))
        if not vid or not pid:
            continue
        vidpid = f"{vid}:{pid}"
        if vidpid not in dongle_vidpids:
            continue
        # Product label from the first interface's product field, else the
        # sysfs product file.
        # Record its name and type.
        product = _read_sysfs(os.path.join(dev, "product")) or name
        out[name] = {"vidpid": vidpid, "product": product,
                     "type": str(certified_types.get(vidpid, "wireless"))}
    return out


async def _require_local_usb(bus: str, agent) -> None:
    """Reject a USB bus that USB/IP owns, including exports begun mid-clone.

    ``agent`` is required: the export intent lives on it, so a caller that
    omits it would silently skip the intent check (the bug this guards)."""
    from .remote_usb import _bound_busids, export_intent_busids
    owned = (await asyncio.to_thread(_bound_busids)
             | await asyncio.to_thread(export_intent_busids, agent))
    if bus in owned:
        raise RuntimeError(f"USB bus {bus} is exported through USB/IP")


async def _teardown_exported_usb_vms(agent) -> List[int]:
    """Retire exported-bus guests, reporting failures without starving other work."""
    from . import cs_guard, cs_sim, pve_cmds
    from .remote_usb import (
        _bound_busids,
        export_intent_busids,
        parse_qemu_usb_reservations,
    )
    agent._remote_usb_teardown_failures = {}
    exported = (await asyncio.to_thread(_bound_busids)
                | await asyncio.to_thread(export_intent_busids, agent))
    if not exported or not getattr(agent, "cs_enabled", False):
        return []
    # Read live configs, not stale assignments; failed/orphaned destroys retry.
    protected = _protected_vmids(agent)
    torn_down = []
    for vid in await pve_cmds.list_qemu_vmids():
        if not cs_guard.is_sim_vm(vid, protected):
            continue
        try:
            async with cs_sim._vm_lock(agent, vid):
                cfg = await pve_cmds.qm_config(vid)
                protected = _protected_vmids(agent)
                if not cs_guard.is_sim_vm(vid, protected) or str(cfg.get("template", 0)) == "1":
                    continue
                busids, vidpids = parse_qemu_usb_reservations([
                    "\n".join(f"{key}: {value}" for key, value in cfg.items())
                ])
                bound = await asyncio.to_thread(_bound_busids)
                current = bound | await asyncio.to_thread(export_intent_busids, agent)
                conflicts = busids & exported & current
                if not conflicts:
                    if vidpids and current:
                        logger.warning("remote USB: VM %s has a VID:PID reservation; "
                                       "cannot safely attribute it to an export bus", vid)
                    continue
                # Already-bound cleanup remains independent of saved assignments.
                eligible = conflicts & bound
                intent_only = conflicts - bound
                if intent_only and not eligible:
                    state = await asyncio.to_thread(load_usb_state)
                    assignments = state.get("bus_to_vmid") or {}
                    for candidate in sorted(intent_only):
                        if str(assignments.get(candidate)) == str(vid):
                            eligible.add(candidate)
                        else:
                            logger.warning(
                                "remote USB: VM %s bus %s blocks export: "
                                "no matching Client-Sim assignment", vid, candidate)
                if not eligible:
                    continue
                bus = sorted(eligible)[0]
                logger.warning("remote USB: tearing down local CS VM %s: bus %s is selected for export",
                               vid, bus)
                result = await cs_sim.destroy_vm(agent, vid, bus=bus, protected=protected)
                if not result.get("ok"):
                    raise RuntimeError(result.get("reason") or "destroy did not complete")
                torn_down.append(vid)
        except (pve_cmds.PveError, cs_guard.GuardError, RuntimeError, OSError) as exc:
            agent._remote_usb_teardown_failures[str(vid)] = str(exc)
            logger.warning("remote USB teardown of VM %s failed; retrying next pass: %s",
                           vid, exc)
    return torn_down


# Cached lsusb names and when they were read.
_LSUSB_CACHE: Dict[str, Any] = {"ts": 0.0, "map": {}}


def _lsusb_descriptions() -> Dict[str, str]:
    """``{vidpid: 'Vendor Product' string}`` resolved by ``lsusb`` (usb.ids), so
    the WebUI USB page can show the full device name (e.g. ``Realtek
    Semiconductor Corp. RTL8192EU 802.11b/g/n WLAN Adapter``) per dongle instead
    of the terse sysfs ``product`` (``802.11n NIC``). Cached ~60s — the vid:pid →
    name mapping is static — so the per-tick telemetry build doesn't fork lsusb
    every time. Best-effort: empty on any failure (lsusb / usb.ids absent)."""
    # Serve from cache for 60 seconds.
    now = time.time()
    if now - float(_LSUSB_CACHE.get("ts", 0)) < 60 and _LSUSB_CACHE.get("map"):
        return _LSUSB_CACHE["map"]
    # Run lsusb and map each vid:pid to its description.
    out: Dict[str, str] = {}
    try:
        import subprocess
        r = subprocess.run(["lsusb"], capture_output=True, text=True, timeout=5)
        for line in (r.stdout or "").splitlines():
            # "Bus 011 Device 003: ID 0bda:818b Realtek Semiconductor Corp. RTL8192EU …"
            m = re.search(r"\bID\s+([0-9a-fA-F]{4}:[0-9a-fA-F]{4})\s+(.+?)\s*$", line)
            if m:
                vp = m.group(1).lower()
                desc = m.group(2).strip()
                if desc and vp not in out:
                    out[vp] = desc
    except Exception:  # noqa: BLE001 — lsusb missing / no usb.ids → no descriptions
        pass
    # Cache a non-empty result.
    if out:
        _LSUSB_CACHE["ts"] = now
        _LSUSB_CACHE["map"] = out
    return out


def _dongle_recovery_view(hh: Optional[dict], dr: Optional[dict],
                          gh_state: Optional[dict] = None) -> Optional[Dict[str, Any]]:
    """Live recovery-in-progress state for one assigned bus, for the WebUI USB
    page so an operator can see WHY a VM is recloning and WHICH dongle is the
    problem BEFORE it lands in quarantine. Two sources (guest-blind wins if both):
      * ``dongle_health`` — the guest-blind ladder: the dongle is attached
        host-side (usbfs) but the GUEST can't see it, climbing usb_reset →
        reattach → reboot → reclone → quarantine.
      * ``detach_reclones`` — detach strikes: the passthrough keeps dropping
        (present but NOT usbfs), reclone attempts before the bus is quarantined.
    Returns None for a healthy dongle (no entry in either map)."""
    # Health ladder entry present.
    if hh:
        stage = str(hh.get("stage") or "")
        n = int(hh.get("fails", 0))
        # The same dongle_health entry backs two ladders — disambiguate by the
        # guest_health class so the operator sees the RIGHT reason: 'not_visible'
        # → the guest-blind ladder; no_driver/no_assoc → the visible-but-broken
        # ladder (device enumerates but has no working driver / never associated).
        # Visible but not working.
        gs = str((gh_state or {}).get("state") or "")
        if gs in ("no_driver", "no_assoc", "no_scan"):
            _max = len(_HEALTH_LADDER_VISIBLE)
            _what = ("USB present but no driver loaded" if gs == "no_driver"
                     else "radio sees NO APs — dead dongle suspected" if gs == "no_scan"
                     else "driver up but not associated")
            return {"state": "guest_broken", "stage": stage, "attempts": n,
                    "max": _max, "last_attempt": hh.get("last_attempt"),
                    "reason": f"{_what} — recovery stage '{stage}' "
                              f"(attempt {n} of {_max})"}
        # Guest can't see the dongle.
        return {"state": "guest_blind", "stage": stage, "attempts": n,
                "max": len(_HEALTH_LADDER), "last_attempt": hh.get("last_attempt"),
                "reason": f"guest can't see the dongle — recovery stage "
                          f"'{stage}' (attempt {n} of {len(_HEALTH_LADDER)})"}
    # Detach strikes.
    if dr:
        n = int(dr.get("n", 0))
        return {"state": "detached", "stage": "reclone", "attempts": n,
                "max": _DETACH_RECLONE_MAX, "last_attempt": dr.get("last"),
                "reason": f"passthrough dropped (present but not usbfs) — reclone "
                          f"{n} of {_DETACH_RECLONE_MAX}; quarantines the dongle "
                          f"after {_DETACH_RECLONE_MAX}"}
    return None


def cs_usb_telemetry(agent) -> Dict[str, List[Dict[str, Any]]]:
    """Build the USB portion of this host's CS telemetry body by scanning
    ``/sys/bus/usb/devices`` and classifying each present device against the
    hub-delivered certified/ignored vidpid sets:

    * certified  → ``present_usb``  (entry: ``{bus_path, vidpid, product, type}``)
    * ignored    → dropped (never reported)
    * otherwise  → ``unknown_usb``  (entry: ``{bus_path, vidpid, name}``)

    ``usb_state`` is the assigned-dongle state from ``load_usb_state()``
    (entry: ``{vmid, bus_path, missing_since, name, vidpid, prov_status}``,
    prov_status ``missing`` when the bus is past the missing timeout else
    ``active``), with name/vidpid back-filled from the present scan.

    Best-effort: any failure returns empty lists (the cs speak tolerates
    empty). Mirrors the legacy cs bash agent's telemetry body so the cs speak's
    ``_apply_proxmox_telemetry_state`` ingests it unchanged."""
    # Empty result used on failure.
    empty: Dict[str, List[Dict[str, Any]]] = {"usb_state": [], "present_usb": [],
                                              "unknown_usb": [], "quarantine": [],
                                              "excluded": []}
    # Build everything; any failure returns the empty result.
    try:
        # Configured sets and device names.
        certified = _dongle_vidpids(agent)
        ignored = _ignored_vidpids(agent)
        ctypes = _certified_types(agent)
        descmap = _lsusb_descriptions()   # {vidpid: full lsusb/usb.ids name}
        # Result lists, and certified devices by bus.
        present: List[Dict[str, Any]] = []
        unknown: List[Dict[str, Any]] = []
        present_by_bus: Dict[str, Dict[str, Any]] = {}
        base = "/sys/bus/usb/devices"
        # List devices.
        try:
            entries = os.listdir(base)
        except OSError:
            entries = []
        # Classify each device entry.
        for name in entries:
            if ":" in name:
                continue  # interface child, not a device
            dev = os.path.join(base, name)
            if not os.path.isdir(dev):
                continue
            # Its vid:pid, name and description.
            vid = _read_sysfs(os.path.join(dev, "idVendor"))
            pid = _read_sysfs(os.path.join(dev, "idProduct"))
            if not vid or not pid:
                continue
            vidpid = f"{vid}:{pid}"
            product = _read_sysfs(os.path.join(dev, "product")) or name
            desc = descmap.get(vidpid, "")
            # Certified: report as present.
            if vidpid in certified:
                entry = {"bus_path": name, "vidpid": vidpid,
                         "product": product, "description": desc,
                         "type": str(ctypes.get(vidpid, "wireless"))}
                present.append(entry)
                present_by_bus[name] = entry
            # Ignored: skip.
            elif vidpid in ignored:
                continue
            # Anything else: report as unknown.
            else:
                unknown.append({"bus_path": name, "vidpid": vidpid,
                                "name": product, "description": desc})

        # Physical location resolver for the PROBLEM dongles only. The slot
        # table and roster are read once here rather than per entry.
        # Load the diagnostics helpers for location and card info.
        try:
            from . import usb_diagnostics as _usbdiag
            _slots = _usbdiag._pci_slot_map()
            _roster = _usbdiag._load_roster()
            def _loc(b):
                """Physical location label for bus ``b`` ("" on error)."""
                # Look it up; empty on error.
                try:
                    return _usbdiag.location_for(b, _slots, _roster)
                except Exception:
                    return ""
            def _ctrl(b):
                """Controller for bus ``b`` ("" on error)."""
                # Look it up; empty on error.
                try:
                    return _usbdiag.controller_for(b, _roster)
                except Exception:
                    return ""
            # T1/T3 allow-lists from hub config -- the same sets that classify a
            # PASSED-THROUGH device. Resolved once per telemetry pass.
            # Configured card lists for each tier.
            _t1_vp, _t3_vp = _t1_pci_vidpids(agent), _t3_pci_vidpids(agent)
            _t2_vp = _t2_pci_vidpids(agent)
            def _card_ports(b):
                """Number of ports on the card behind bus ``b`` (0 on error)."""
                # Port count of the owning card, stamped so the quarantine panel
                # can say "port 3 of 4" without a second lookup.
                # Count them; 0 on error.
                try:
                    return _usbdiag.ports_on_bus(b)
                except Exception:
                    return 0
            def _card_devices(b):
                """Number of devices behind the root hub for bus ``b`` (0 on error)."""
                # Devices currently present on the whole card. Paired with
                # card_ports (maxchild) this gives "6 of 7 ports populated",
                # which is the pair an operator needs: maxchild identifies the
                # card MODEL (the 4- and 7-port cards here share a vid:pid, so
                # the id alone cannot), device_count says how loaded it is.
                # Count devices on that root hub; 0 on error.
                try:
                    num = str(b or "").split("-", 1)[0]
                    return _usbdiag._devices_behind_root_hub(f"usb{num}")
                except Exception:
                    return 0
            def _card_role(b):
                """Which KIND of card this is, per config: t1 / t3 / t2.

                There are several controller models in these hosts, so a bare
                vid:pid still leaves 'which card is this' to a lookup. Matching
                the configured T1/T3 PCI allow-lists answers it directly. A card
                on neither list that is HOSTING DONGLES is the T2 path by
                definition -- T2 is the USB-dongle tier -- and this is only ever
                called for a bus that has a dongle on it.
                """
                # The card's vid:pid; none means unknown.
                vp = (_card(b) or "").lower()
                if not vp:
                    return "", ""
                # Match the configured lists.
                if vp in _t1_vp:
                    return "t1", "config"
                if vp in _t3_vp:
                    return "t3", "config"
                if vp in _t2_vp:
                    return "t2", "config"
                # Not on any configured list. A card HOSTING DONGLES is the T2
                # path by definition, and this is only called for a bus with a
                # dongle on it -- but that is a DERIVATION, not something the
                # config asserts, so it is reported as inferred. Populating
                # t2_pci_vidpids upgrades it to "config" and names the model.
                return "t2", "inferred"
            def _card(b):
                """PCI vid:pid of the card behind bus ``b`` ("" on error)."""
                # vid:pid of the CONTROLLER CARD, kept as its own field rather
                # than only embedded in the location string: the entry already
                # carries the DONGLE's vidpid, and two identical-looking ids on
                # one row are ambiguous unless they are labelled separately.
                # Look it up; empty on error.
                try:
                    return _usbdiag.pci_location(_usbdiag.controller_for(b, _roster),
                                                 _slots).get("vidpid") or ""
                except Exception:
                    return ""
        # Helpers unavailable: use versions that return empty values.
        except Exception:          # older/partial agent -- never break telemetry
            def _loc(b):
                """Fallback: no location."""
                return ""
            def _ctrl(b):
                """Fallback: no controller."""
                return ""
            def _card(b):
                """Fallback: no card."""
                return ""
            def _card_ports(b):
                """Fallback: no ports."""
                return 0
            def _card_devices(b):
                """Fallback: no devices."""
                return 0
            def _card_role(b):
                """Fallback: no role."""
                return "", ""
        # Assigned-dongle rows, from the saved state.
        usb_state: List[Dict[str, Any]] = []
        try:
            st = load_usb_state()
        except Exception as exc:  # noqa: BLE001
            logger.debug("cs_usb_telemetry: load_usb_state failed: %s", exc)
            st = _new_usb_state()
        # Per-bus state maps.
        # How long each bus has been missing.
        missing_since = st.get("missing_since") or {}
        # Post-clone settle reboot schedule (stamped by set_assignment): surface
        # reboot_at so the WebUI can show "reboot in Xm" for a freshly-cloned VM.
        post_prov_reboot = st.get("post_prov_reboot") or {}
        # Live recovery-in-progress state per bus so the WebUI USB page can show
        # WHY a VM is recloning + WHICH dongle is failing BEFORE it quarantines:
        # dongle_health = guest-blind ladder ({fails,stage}); detach_reclones =
        # passthrough-drop strikes ({n}). See _dongle_recovery_view.
        dongle_health = st.get("dongle_health") or {}
        detach_reclones = st.get("detach_reclones") or {}
        guest_health = st.get("guest_health") or {}
        # Missing-dongle shed deadline for the WebUI countdown: the teardown fires
        # when now - missing_since >= missing_timeout, so shed_at = missing_since +
        # missing_timeout (same units the teardown compares — accurate regardless
        # of the min/sec relay convention). 0 = teardown disabled (no deadline).
        # Missing-dongle timeout from config.
        usb_cfg = _usb_cfg(agent)
        missing_timeout = int(_cfg_first(usb_cfg,
                              ("usb_missing_timeout_seconds", "usb_missing_timeout",
                               "missing_timeout"), 0) or 0)
        # One row per assigned bus.
        for bus, vmid in (st.get("bus_to_vmid") or {}).items():
            pe = present_by_bus.get(bus) or {}
            ms = missing_since.get(bus)
            rpr = post_prov_reboot.get(str(vmid)) or {}
            usb_state.append({
                "vmid": vmid,
                "bus_path": bus,
                "missing_since": ms,
                "missing_timeout_s": missing_timeout,
                "shed_at": (float(ms) + missing_timeout)
                           if (ms is not None and missing_timeout > 0) else None,
                "name": pe.get("product") or bus,
                "vidpid": pe.get("vidpid") or "",
                "prov_status": "missing" if ms is not None else "active",
                "reboot_at": rpr.get("reboot_at"),
                "cloned_at": rpr.get("cloned_at"),
                # Live recovery state (None when healthy) — the "why is this
                # recloning" the WebUI USB page shows per dongle.
                "recovery": _dongle_recovery_view(dongle_health.get(bus),
                                                  detach_reclones.get(bus),
                                                  guest_health.get(bus)),
            })
            # Where to go LOOK -- stamped ONLY on problem dongles: one that is
            # climbing the recovery ladder or has gone missing. A healthy dongle
            # does not need finding, and this costs a sysfs walk per entry.
            # Add card/location details for buses with a problem.
            if usb_state[-1]["recovery"] or ms is not None:
                usb_state[-1]["location"] = _loc(bus)
                usb_state[-1]["pci_address"] = _ctrl(bus)
                usb_state[-1]["card_vidpid"] = _card(bus)
                usb_state[-1]["card_ports"] = _card_ports(bus)
                usb_state[-1]["card_devices"] = _card_devices(bus)
                usb_state[-1]["card_role"], usb_state[-1]["card_role_source"] = _card_role(bus)
        # Quarantined dongles (dmesg kernel USB errors — the ONLY quarantine path)
        # for the WebUI badge: bus-id + reason + when, so an admin can see WHY a
        # dongle is sidelined and that it auto-recovers after QUARANTINE_RECOVERY_S.
        # Quarantined buses, from the quarantine file.
        quarantined: List[Dict[str, Any]] = []
        try:
            qt = _read_quarantine()
        except Exception as exc:  # noqa: BLE001
            logger.debug("cs_usb_telemetry: read quarantine failed: %s", exc)
            qt = {}
        # Time now, for countdowns.
        _now = time.time()
        # Report only buses that are actually quarantined.
        for bus, entry in (qt or {}).items():
            e = entry or {}
            permanent = bool(e.get("permanent"))
            if not permanent and int(e.get("fails", 0)) < QUARANTINE_MAX_FAILS:
                continue
            # Present-device info and when it was quarantined.
            pe = present_by_bus.get(bus) or {}
            since = e.get("since")
            # Absolute epoch the 1h auto-recovery re-eligibles this bus — the
            # WebUI QT badge counts down to it live (since + QUARANTINE_RECOVERY_S).
            # A PERMANENT bus (5 strikes) never auto-recovers → no recovers_at.
            recovers_at = (float(since) + QUARANTINE_RECOVERY_S) \
                if (since is not None and not permanent) else None
            # Build its row.
            quarantined.append({
                "bus_path": bus,
                # Where to go LOOK. Only stamped on problem dongles (quarantined
                # + excluded) -- the healthy ones don't need finding, and this
                # costs a sysfs walk per entry.
                "location": _loc(bus),
                "pci_address": _ctrl(bus),
                "card_vidpid": _card(bus),
                "card_ports": _card_ports(bus),
                "card_devices": _card_devices(bus),
                **dict(zip(("card_role", "card_role_source"), _card_role(bus))),
                "reason": e.get("reason") or "quarantined",
                "since": since,
                # 5-strike state — permanent buses never auto-recover; strikes is
                # the count of quarantine episodes (1..QUARANTINE_PERMANENT_STRIKES).
                "permanent": permanent,
                "strikes": int(e.get("strikes", 0)),
                # Absolute recovery target (epoch seconds) for the live badge.
                "recovers_at": recovers_at,
                # Seconds until the 1h auto-recovery clears it (clamped >=0).
                "recovers_in_s": max(0, int(recovers_at - _now))
                                 if recovers_at is not None else None,
                "present": bus in present_by_bus,
                "name": pe.get("product") or bus,
                "vidpid": pe.get("vidpid") or "",
            })
        # Excluded buses (destroy-fail / anti-churn exclusions set on admin
        # delete). The provision loop culls these exactly like quarantine, so an
        # "available dongles" count that ignores them OVERCOUNTS. Time-limited:
        # cleared once the bus goes absent or exclude_cooldown elapses, so ship
        # expires_at/expires_in_s for a live countdown. A legacy bare-1 value
        # (pre-timestamp) has no since → already expired, reported as None.
        # Excluded buses with their cooldown expiry.
        excluded: List[Dict[str, Any]] = []
        for bus, val in (st.get("excluded_buses") or {}).items():
            since = float(val) if isinstance(val, (int, float)) and float(val) > 1e9 else None
            expires_at = (since + EXCLUDE_COOLDOWN_S) if since is not None else None
            pe = present_by_bus.get(bus) or {}
            excluded.append({
                "bus_path": bus,
                "location": _loc(bus),
                "pci_address": _ctrl(bus),
                "card_vidpid": _card(bus),
                "card_ports": _card_ports(bus),
                "card_devices": _card_devices(bus),
                **dict(zip(("card_role", "card_role_source"), _card_role(bus))),
                "since": since,
                "expires_at": expires_at,
                "expires_in_s": max(0, int(expires_at - _now))
                                if expires_at is not None else None,
                "present": bus in present_by_bus,
                "name": pe.get("product") or bus,
                "vidpid": pe.get("vidpid") or "",
            })
        # The USB telemetry.
        return {"usb_state": usb_state, "present_usb": present,
                "unknown_usb": unknown, "quarantine": quarantined,
                "excluded": excluded}
    except Exception as exc:  # noqa: BLE001
        logger.warning("cs_usb_telemetry: failed: %s", exc)
        return empty


def _hub_reserve_enabled(agent) -> bool:
    """Whether hub-attached dongles are held as a reserve (default ON).

    Off via ``usb_hub_reserve: false`` for a host that genuinely needs every
    dongle in service at once and accepts the shared-bandwidth trade.
    """
    # Unset means on; strings like "off" mean off.
    v = _usb_cfg(agent).get("usb_hub_reserve")
    if v is None:
        return True
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(v)


def _bus_sort_key(bus: str):
    """Selection order for a dongle bus: DIRECT card ports before hub-attached.

    A dotted path means a hub tier -- ``16-2.1`` is port 1 of a hub plugged into
    port 2 -- and every extra tier is a worse place to put a client:

      * the whole tier shares ONE upstream link and ONE 500mA budget, while each
        direct card port gets its own. An 802.11ac dongle draws ~300-450mA under
        load, so a loaded hub is where power-related faults show up first;
      * the hub is an additional component that can fail, taking every dongle
        behind it with it;
      * hub-attached bus paths RENUMBER across reboots (direct card ports do
        not), so anything pinned to one is the first to go stale.

    So fill the direct ports first and treat hub ports as spillover. Depth is
    the primary key; the numeric path breaks ties so 16-3 sorts before 16-10
    (a plain string sort gets that backwards).
    """
    # Hub depth, then the numeric path parts.
    depth = str(bus).count(".")
    parts = tuple(int(p) if p.isdigit() else 0
                  for p in re.split(r"[-.]", str(bus)))
    return (depth, parts, str(bus))


def _sim_phy_accepts(sim_phy: str, device_type: str) -> bool:
    """Whether a dongle of ``device_type`` may be used for the configured ``sim_phy``."""
    # sim_phy is the sim VM's required physical layer (cs domain:
    # wireless | ethernet | any). device_type is the dongle class from the
    # LM usb_vidpids `type` field (wireless | wired | storage | other). A sim
    # requiring "ethernet" wants a *wired* dongle — map wired <-> ethernet so
    # the wired/wireless selector the tenant sets in LM is actually enforced.
    # "storage" (a real, known-incompatible class) only matches sim_phy == "any".
    # Any type allowed.
    if sim_phy == "any":
        return True
    # An UNCLASSIFIED dongle ("other"/unknown/empty) is not filtered out on type:
    # the admin certified it, so provision it regardless of sim_phy. Only a KNOWN
    # mismatch (e.g. a "wired"/"storage" dongle when the sim wants "wireless") is
    # excluded. This stops a wireless dongle that got certified as "other" (the
    # certify UI's per-row type inference) from being wrongly rejected.
    # Unknown types are allowed.
    if device_type in ("other", "unknown", ""):
        return True
    # Exact match, or ethernet accepting wired.
    if sim_phy == device_type:
        return True
    if sim_phy == "ethernet" and device_type == "wired":
        return True
    return False


async def run_provision_loop(agent) -> Dict[str, Any]:
    """One USB-provision pass — the cs auto-provisioning "brain".

    Ports ``cs/webui-spoke/server.py`` 10020-10294 + ``proxmox-agent.sh``
    5005-5060/2648-2666 into the pxmx agent (the LM cs spoke is only a relay, so
    the brain runs here). Layers, in order:

    1. Tear down local guests on USB/IP exports, then reconcile stale usb_state.
    2. **Toggle gate**: ``usb_auto_provision`` off → telemetry-only pass (reconcile
       only, except USB/IP conflict teardown).
    3. **provision_halt** + **resource thresholds**: cpu/mem 1h averages vs the
       provision/delete/ceiling thresholds.
    4. **Delete gate**: over the delete threshold → destroy the newest USB VM
       (highest VMID) + enter a 300s cooldown (anti-churn).
    5. **missing-dongle teardown**: destroy VMs whose dongle vanished past the
       (now correctly-read) timeout.
    6. **VMID-gap audit**: every 300s, delete the highest VMID above the lowest
       gap so the next pass refills from the hole.
    7. **resource_ok gate + slot cap**: only clone when resources are under the
       provision threshold, not in cooldown/ceiling, no prov_run already active,
       and under ``usb_max_slots``.

    Returns a summary the ``provision_unassigned`` long-op reports as its result.
    """
    global _prov_run, _provision_reason, _provision_cfg_snapshot, \
        _provision_loop_last_run, _auto_provision_on
    # Local import to avoid an import cycle.
    from . import pve_cmds, remote_usb  # local to avoid a top-level import cycle
    # Settings and the certified dongle list.
    cs_cfg = agent.config.get("client_simulation") or {}
    usb_cfg = cs_cfg.get("usb_config") or {}
    dongle_vidpids = _dongle_vidpids(agent)
    # Heartbeat: the loop is alive. Stamped before any gate so
    # current_provision_loop_running() flips true on the very first tick (lets the
    # UI distinguish "loop not running" from "loop running but gated").
    # Heartbeat for the "loop is running" check.
    _provision_loop_last_run = time.time()

    # Template-refresh pause: while a REFRESH_TEMPLATE wipes + restores this host,
    # do NOTHING (no shed/clone/teardown) so we don't fight the refresh.
    # Paused during a template refresh.
    if _refresh_paused:
        _provision_reason = "template refresh in progress"
        return {"provisioned": 0, "torn_down": 0, "reason": _provision_reason}

    # Safety resource delete gate runs FIRST, before the provisioning
    # preconditions (dongle_vidpids / templates) below — a provisioning config
    # gap must NEVER disable the CPU/mem shed. Only when auto-provision is on.
    # Returns the VMID it shed (or None); counted into torn_down below.
    # Read the toggle; run the delete gate early if it is on.
    ap_on = _toggle_on(usb_cfg)
    _auto_provision_on = ap_on
    _early_shed = await _run_delete_gate(agent, usb_cfg) if ap_on else None

    # Export cleanup cannot starve the safety shed or require clone prerequisites.
    exported_torn_down = await _teardown_exported_usb_vms(agent)

    # No dongles configured: nothing to provision.
    if not dongle_vidpids:
        # Silent gate made loud — this is the #1 cause of "nothing provisions" and
        # previously left no log line at all. Surface it in the log + telemetry.
        _provision_reason = "no dongle_vidpids configured"
        _provision_cfg_snapshot = {"dongle_vidpids": 0, "image1_template_id": False,
                                    "image2_template_id": False, "max_slots": None,
                                    "vmid_range": {}, "active_usb_vms": None}
        logger.warning("auto-provision: no dongle_vidpids configured — certify USB "
                       "vid:pid values in the Simulations UI so dongles can be matched")
        return {"provisioned": 0,
                "torn_down": len(exported_torn_down) + int(_early_shed is not None),
                "reason": "no dongle_vidpids configured"}

    # ap_on already computed above (before the early delete gate).
    # The cs spoke emits the certified list as ``vidpids`` (a list of
    # {vidpid, type} dicts), not a ``certified_types`` {vidpid: type} map — so
    # build the map via the accessor (which reads ``vidpids``) instead of the
    # stale legacy key. Used to tag each present dongle with its dongle class.
    # Dongle types, which type to simulate, and whether to use every dongle.
    certified_types = _certified_types(agent)
    sim_phy = str(usb_cfg.get("sim_phy") or "any").lower()
    use_all = bool(usb_cfg.get("use_all_dongles", False))
    # Same self-heal as the template-id validation just below: usb_config's
    # sim_pool is one value pushed to every host, so make sure THIS host
    # actually has it before any clone this pass tries to join it (a missing
    # pool otherwise fails every single clone attempt identically, forever).
    # Make sure the sim pool exists.
    await _ensure_sim_pool(agent)
    # Validate the configured template ids are actually runnable Proxmox
    # templates before trusting them as clone sources — a stale/deleted
    # template id would otherwise fail every clone silently (bash
    # resolve_template_vmid, proxmox-agent.sh:901-944). Falls back to the
    # lowest-numbered valid template on the cluster if the configured one no
    # longer checks out; stays None (as before) when nothing is configured.
    # Template VMs for each image and the split between them.
    img1 = await _resolve_template_vmid(usb_cfg.get("image1_template_id"))
    img2 = await _resolve_template_vmid(usb_cfg.get("image2_template_id"))
    img1_pct = int(usb_cfg.get("image1_pct", 50) or 50)
    # N-image clone sources. Generic image_count + image{i}_template_id/_pct,
    # falling back to the legacy image1/image2 + image1_pct pair. Each entry is
    # {"num": i, "template": <resolved vmid>, "pct": <int 0-100>}; the selection
    # loop below fills the fleet to these proportions. See _resolve_images.
    images = await _resolve_images(usb_cfg, img1, img2, img1_pct)
    # Per-host VMID batch: the cs speak emits vmid_start/vmid_end in usb_config
    # (defaults 90000/99999). When those are at the default the agent derives
    # this host's block from its own hostname suffix (svr-02→90025-90048, stride
    # 24) so each proxmox server runs its own batch and ranges don't collide —
    # a port of proxmox-agent.sh:122-172 that the unified agent was missing. An
    # explicit non-default vmid_start/vmid_end (cs-spoke per-host override or a
    # manual range for >25 slots) wins over the derived block; vm_set_override
    # (1-99, legacy VM_SET_OVERRIDE) replaces the batch id.
    max_slots = int(_cfg_first(usb_cfg, ("usb_max_slots", "max_slots"), 24) or 24)
    start, end, batch_id, _range_derived = _host_vmid_range(
        getattr(agent, "hostname", "") or "",
        max_slots,
        usb_cfg.get("vmid_start"), usb_cfg.get("vmid_end"),
        usb_cfg.get("vm_set_override") or 0,
    )
    # missing_timeout: accept the union of relay key names (webui-spoke sends
    # usb_missing_timeout, lm-spoke sends missing_timeout) — the old single-key
    # read (usb_missing_timeout_seconds, which nothing sends) left the teardown
    # block dead under both relay paths.
    missing_timeout = int(_cfg_first(usb_cfg,
                                     ("usb_missing_timeout_seconds", "usb_missing_timeout",
                                      "missing_timeout"), 0) or 0)
    # How long a dongle stays bus-excluded after an admin VM delete before the
    # loop auto-returns it to service (never permanent). Tenant-configurable.
    exclude_cooldown = int(_cfg_first(usb_cfg,
                                      ("usb_exclude_cooldown", "exclude_cooldown"),
                                      EXCLUDE_COOLDOWN_S) or EXCLUDE_COOLDOWN_S)
    # Default 1 (sequential), matching bash's explicit safety default
    # (RECLONE_CONCURRENCY=1, proxmox-agent.sh:114) — parallel clones are an
    # explicit admin opt-in, not the out-of-the-box behavior; N simultaneous
    # `qm clone` disk copies can swamp host I/O/CPU on a box already running
    # sim VMs.
    concurrency = max(1, int(usb_cfg.get("reclone_concurrency", 1) or 1))

    # Config snapshot for telemetry: lets the UI show WHICH precondition is missing
    # (dongle_vidpids count, template ids set, slot cap, vmid range). active_usb_vms
    # is filled after the slot cap is evaluated below.
    _auto_provision_on = ap_on
    _provision_cfg_snapshot = {
        "dongle_vidpids": len(dongle_vidpids),
        "image1_template_id": bool(img1),
        "image2_template_id": bool(img2),
        "max_slots": max_slots,
        "vmid_range": {"start": start, "end": end, "batch_id": batch_id},
        "active_usb_vms": None,
    }

    # Resource state (sampled each tick by _usb_provision_loop → sample_resources).
    # CPU and memory history, their 1-hour averages, and the latest CPU sample.
    _cpu_hist = usb_resource_gate.cpu_samples()
    _mem_hist = usb_resource_gate.mem_samples()
    cpu_avg = _resource_1h_average(_cpu_hist)
    mem_avg = _resource_1h_average(_mem_hist)
    cpu_instant = _cpu_hist[-1][1] if _cpu_hist else None
    # Surface the exact 1h averages the gates decide on (WebUI shows these next
    # to the display CPU 1H / Mem 1H so the operator sees what auto-prov uses).

    # Load state, existing VMs, present dongles and the time.
    state = load_usb_state()
    existing = set(await pve_cmds.list_all_vmids())
    present = await asyncio.to_thread(
        scan_present_dongles, dongle_vidpids, certified_types, include_exported=False)
    exported_buses = await asyncio.to_thread(remote_usb._bound_busids)
    exported_buses |= await asyncio.to_thread(remote_usb.export_intent_busids, agent)
    now = time.time()

    # 1. Reconcile: drop every tracked VM no longer on the host. Symmetric prune
    # (bus_to_vmid by value + vmid_to_bus by key) so a ghost stranded in
    # bus_to_vmid after a partial clear is caught — the old vmid_to_bus-only loop
    # missed it, and the delete gate (which selects from bus_to_vmid) then
    # fixated on that ghost forever. Reload after a prune so the rest of the pass
    # sees the cleaned state.
    if prune_ghost_vms(existing):
        state = load_usb_state()
    # 1a. Bijection reconcile: drop bus_to_vmid entries that disagree with
    # vmid_to_bus (a VM re-provisioned onto a new bus left its old reverse entry,
    # so it showed under two vid:pids in the certified-USB table). Self-heals the
    # existing stale entries; set_assignment now prevents new ones.
    _busfix = reconcile_bus_map()
    if _busfix:
        logger.info("provision reconcile: cleared stale bus_to_vmid entries for VMID(s) %s", _busfix)
        state = load_usb_state()
    # 1b. Re-track from source of truth: rebuild bus_to_vmid from each sim VM's
    # actual usb passthrough (qm config), so a dongle-backed VM that fell out of
    # the state file is re-tracked (present → active; absent dongle → missing +
    # countdown) instead of stranded/invisible to the teardown. Self-heals the
    # "N VMs but only M tracked, nothing sheds" case.
    if await reconcile_vm_configs(
            agent, start, end, present, now, existing, excluded_buses=exported_buses):
        state = load_usb_state()
    # 1c. Release STALE assignments: a bus mapped to a VM that no longer actually
    # passes that dongle through (VM deleted+recreated, dongle re-enumerated to a
    # new bus, or the VM lost its passthrough). reconcile_vm_configs above only
    # re-tracks; without this the bus stays "assigned" forever and the dongle never
    # becomes eligible again — the "no eligible dongles (assigned=[...])" stall
    # after heavy thrashing.
    _released = await release_stale_assignments(existing)
    if _released:
        logger.info("provision reconcile: released %d stale dongle assignment(s)", _released)
        state = load_usb_state()
    # Remember each tracked bus's vidpid while it's actually present, so a
    # dongle that later moves to a different bus path (unplugged/replugged
    # into a different physical port) can still be matched by vidpid below
    # (bash build_usb_state_json 1565-1572: "use live-scanned vidpid... update
    # stored value so it persists after the dongle goes physically missing").
    # Remember each assigned dongle's vid:pid by bus.
    for bus in list(state["bus_to_vmid"]):
        if bus in present:
            state.setdefault("vidpid_by_bus", {})[bus] = present[bus].get("vidpid")
    # Bus exclusions (set on admin delete, anti-churn) are TIME-LIMITED: clear a
    # bus once it goes absent (unplugged) OR the exclude cooldown elapses, so a
    # deleted dongle returns to service automatically instead of staying excluded
    # forever. A legacy bare-1 value (pre-timestamp) has since=0 → treated as
    # already expired, so old permanent exclusions self-heal on the next pass.
    for bus in list(state["excluded_buses"]):
        v = state["excluded_buses"].get(bus)
        since = float(v) if isinstance(v, (int, float)) and float(v) > 1e9 else 0.0
        if bus not in present or now - since >= exclude_cooldown:
            state["excluded_buses"].pop(bus, None)
            logger.info("provision loop: bus exclusion cleared for %s (%s)", bus,
                        "unplugged" if bus not in present
                        else f"cooldown {exclude_cooldown}s elapsed")
    # Auto-recover quarantine after QUARANTINE_RECOVERY_S (1h) — present OR absent.
    # Quarantine is now dmesg-ONLY (a real kernel USB hardware-fault signal), so a
    # still-plugged quarantined dongle MUST be retried eventually: a transient
    # kernel hiccup (cable jiggle, port reset) shouldn't sideline a good dongle
    # forever. After 1h it gets a fresh provisioning attempt; if the kernel errors
    # are still firing, scan_dmesg_usb_errors re-quarantines it next pass. Absent
    # dongles clear on the same 1h clock so a replug starts clean.
    #
    # Strike-aware recovery: a bus that re-quarantines QUARANTINE_PERMANENT_STRIKES
    # times is marked permanent — those NEVER auto-recover (operator clears them).
    # Non-permanent: reset fails=0 (re-eligible for a retry) but PRESERVE the
    # strike/first_strike/last_strike history so the next quarantine increments
    # toward permanent. We no longer pop the entry (that would lose strike history).
    # Clear the fail count on quarantined buses whose recovery time has passed.
    quarantine = _read_quarantine()
    changed = False
    # Check each quarantined bus.
    for bus in list(quarantine):
        entry = quarantine[bus] or {}
        if entry.get("permanent"):
            continue  # permanent buses never auto-recover
        if int(entry.get("fails", 0)) < QUARANTINE_MAX_FAILS:
            continue  # already recovered/eligible this cycle
        # Recovery time passed: reset the fail count.
        since = entry.get("since")
        if since is not None and now - float(since) >= QUARANTINE_RECOVERY_S:
            entry["fails"] = 0
            quarantine[bus] = entry
            changed = True
            logger.info("provision loop: quarantine auto-recovered for %s "
                        "(%s — %ds elapsed, %s; strikes=%d/%d)",
                        bus, entry.get("reason", ""), QUARANTINE_RECOVERY_S,
                        "still present" if bus in present else "absent",
                        int(entry.get("strikes", 0)), QUARANTINE_PERMANENT_STRIKES)
    # Save if anything changed.
    if changed:
        _save_quarantine(quarantine)

    # 1c. Post-provisioning retry queue — runs unconditionally (matches bash
    # calling _run_post_prov_retry_queue independently of the AUTO_PROVISION
    # toggle, proxmox-agent.sh:5068): a VM already cloned before the toggle
    # was switched off still deserves its update.sh retry / 1h reclone.
    if await _run_post_prov_retry_queue(agent, state):
        save_usb_state(state)

    # 1d. Post-clone settle reboot queue — runs unconditionally too: a VM cloned
    # before auto-provision was toggled off still deserves its +15-min settle
    # reboot. Fires a graceful QGA reboot once reboot_at (cloned_at + 900s) is
    # reached, then pops the entry. Persisted in usb_state.json (survives
    # agent restart). Stamped by usb_state_store.set_assignment, the choke
    # point both clone paths (first-clone + reclone) hit, and by finish_clone
    # for every clone incl. T1/T3 PCI.
    if await _run_post_prov_reboot_queue(agent, state):
        save_usb_state(state)

    # VMs torn down this pass (including the early shed).
    torn_down: List[int] = list(exported_torn_down)
    if _early_shed is not None:
        torn_down.append(_early_shed)

    # 2. Toggle gate — ownership conflicts were handled before this gate.
    if not ap_on:
        save_usb_state(state)
        usb_resource_gate._provision_halt = None
        _provision_reason = "auto-provision disabled"
        logger.debug("auto-provision: usb_auto_provision=off — telemetry-only pass")
        return {"provisioned": 0, "torn_down": len(torn_down),
                "reason": "auto-provision disabled"}

    # 2b. Migrate to per-host batches: destroy agent-owned sim VMs whose VMIDs
    #     fall outside this host's batch range (created under the old flat
    #     90000-99999 default, before the hostname-suffix derivation was ported).
    #     Only touches VMs tracked in the sim state — never clone templates
    #     (100/200) or the user's real VMs, which aren't in state. Idempotent:
    #     once the out-of-range VMs are gone this is a no-op each tick.
    out_of_range = [(int(v), b) for v, b in state["vmid_to_bus"].items()
                    if not (start <= int(v) <= end)]
    if out_of_range:
        from . import cs_sim  # deferred — cs_sim imports usb_provision
        logger.info("auto-provision: %d sim VM(s) outside batch range %d-%d "
                    "(batch %d) — tearing down (migrating to per-host batches)",
                    len(out_of_range), start, end, batch_id)
        # Destroy each and drop it from the state.
        for vmid, bus in out_of_range:
            try:
                await cs_sim.destroy_vm(agent, vmid, bus=bus)
            except Exception as e:  # noqa: BLE001
                logger.warning("auto-provision: migration teardown of %s failed: %s",
                               vmid, e)
            state["vmid_to_bus"].pop(str(vmid), None)
            state["bus_to_vmid"].pop(bus, None)
            state["vmid_to_image"].pop(str(vmid), None)
            state["missing_since"].pop(bus, None)
            torn_down.append(vmid)
        save_usb_state(state)

    # 3. Provision thresholds (cs defaults: prov 80 / ceiling 90). The DELETE
    #    thresholds are read inside _run_delete_gate — the resource shed runs
    #    early now (before these provisioning preconditions).
    # Thresholds above which provisioning halts.
    cpu_prov_thr = _pct_setting(usb_cfg, "cpu_provision_threshold", 80)
    cpu_prov_ceil = _pct_setting(usb_cfg, "cpu_provision_ceiling", 90)
    mem_prov_thr = _pct_setting(usb_cfg, "mem_provision_threshold", 80)

    # provision_halt: over the provision threshold → halt (cs agent.sh 2648-2666).
    # The published dict must carry the four numeric fields the WebUI
    # AUTO-PROV cell reads (csProvThrottleBadge: cpu_pct/cpu_threshold/mem_pct/
    # mem_threshold) — the bash agent emits these (proxmox-agent.sh:2514-2526);
    # omitting them renders "CPU ?% ≥ ?%" placeholders in the Overview column.
    # Halt provisioning while the averages are over threshold.
    cpu_over_prov = cpu_avg is not None and cpu_avg >= cpu_prov_thr
    mem_over_prov = mem_avg is not None and mem_avg >= mem_prov_thr
    if cpu_over_prov or mem_over_prov:
        usb_resource_gate._provision_halt = {
            "halted": True,
            "reason": "cpu" if cpu_over_prov else "mem",
            "cpu_pct": round(cpu_avg, 1) if cpu_avg is not None else None,
            "cpu_threshold": cpu_prov_thr,
            "mem_pct": round(mem_avg, 1) if mem_avg is not None else None,
            "mem_threshold": mem_prov_thr,
            "ts": int(now),
        }
    else:
        usb_resource_gate._provision_halt = None

    # 4. Resource delete gate ALREADY RAN early (before the provisioning
    #    preconditions) in _run_delete_gate, which also published the
    #    _delete_gate decision trace. Reload the cooldown it may have set so the
    #    provision gate below still respects "don't clone right after a shed",
    #    and mark delete_queued from that early result.
    cooldown_until = _load_delete_gate_cooldown()
    delete_queued = _early_shed is not None

    # 4b. Bus-migration reconciliation (bash reconcile_present_usb_state,
    # proxmox-agent.sh:1509-1556, called right before the missing-dongle scan
    # below). A dongle unplugged and replugged into a DIFFERENT physical port
    # gets a new bus path from the kernel, even though it's the exact same
    # device (same vidpid). Without this, the old bus just starts accumulating
    # missing_since and eventually tears down + reprovisions a VM the dongle
    # never actually left — while the new bus sits there unrecognized. Follow
    # the vidpid to its new bus instead, as long as that bus isn't already
    # claimed by a different tracked VM.
    vidpid_by_bus = state.setdefault("vidpid_by_bus", {})
    # Follow dongles that moved to a new bus.
    for old_bus, vmid in list(state["bus_to_vmid"].items()):
        if old_bus in exported_buses:
            continue
        if old_bus in present:
            continue  # still on the same bus — nothing to migrate
        # Its vid:pid; skip if unknown.
        vidpid = vidpid_by_bus.get(old_bus)
        if not vidpid:
            continue
        # Find the same vid:pid on another present bus.
        new_bus = next((b for b, info in present.items()
                        if info.get("vidpid") == vidpid and b != old_bus
                        and b not in exported_buses), None)
        if not new_bus:
            continue
        # Skip if a different VM already owns the new bus.
        other_vmid = state["bus_to_vmid"].get(new_bus)
        if other_vmid and other_vmid != vmid:
            continue  # new bus already claimed by a different tracked VM
        # Move the assignment to the new bus.
        state["bus_to_vmid"].pop(old_bus, None)
        state["missing_since"].pop(old_bus, None)
        vidpid_by_bus.pop(old_bus, None)
        state["vmid_to_bus"][vmid] = new_bus
        state["bus_to_vmid"][new_bus] = vmid
        state["missing_since"].pop(new_bus, None)
        vidpid_by_bus[new_bus] = vidpid
        logger.info(f"provision loop: USB dongle {vidpid} moved from {old_bus} "
                   f"to {new_bus}, following assignment for VM {vmid}")

    # 4c. Faulty-dongle quarantine from kernel USB errors. A flaky port/dongle
    #     logs 'usb 3-1.2: device descriptor read error -71' etc.; quarantine
    #     that bus so it isn't re-provisioned. Only quarantine buses we actually
    #     care about (currently present OR tracked with a VM) so a random USB
    #     device's error can't strand an unrelated bus. A quarantined dongle that
    #     also drops off enumeration is torn down by the missing-dongle sweep
    #     below; the quarantine keeps it from being immediately re-cloned.
    # Count recent kernel USB errors per bus.
    try:
        dmesg_errs = await scan_dmesg_usb_errors()
    except Exception as _e:  # noqa: BLE001
        dmesg_errs = {}
        # WARNING, not debug: this is the ONLY automatic quarantine path, and a
        # debug-level swallow is what hid a permanent TypeError here for the
        # entire life of the function — quarantine never fired and nothing said so.
        logger.warning("provision loop: dmesg USB scan failed (%s) — dongle "
                       "quarantine detection is INACTIVE this pass", _e)
    # Quarantine watched buses with too many errors.
    if dmesg_errs:
        _watched = set(present) | set(state.get("bus_to_vmid") or {})
        for _bus, _n in dmesg_errs.items():
            if _n >= _DMESG_USB_QUARANTINE_MIN and _bus in _watched:
                if int((_read_quarantine().get(_bus) or {}).get("fails", 0)) < QUARANTINE_MAX_FAILS:
                    quarantine_bus(_bus, f"kernel USB errors ({_n} in {_DMESG_USB_WINDOW_S}s)")
                    logger.warning(
                        "auto-provision: quarantined bus %s — %d kernel USB error(s) "
                        "in %ds (faulty port/dongle; will not be re-provisioned)",
                        _bus, _n, _DMESG_USB_WINDOW_S)

    # 5. Missing-dongle teardown (only when the toggle is on).
    if missing_timeout <= 0 and state["bus_to_vmid"]:
        # missing_timeout=0 DISABLES the dongle-missing shed entirely — a removed/
        # unapproved dongle would never tear down its VM. Surface it so it isn't
        # silently off (Setup → Proxmox → "Destroy after N minutes"; 0 = never).
        logger.warning(
            "auto-provision: usb_missing_timeout is 0 — dongle-missing teardown is "
            "DISABLED; a removed/unapproved dongle will NOT shed its VM. Set a "
            "non-zero 'Destroy after' timeout to enable it. (%d tracked dongles)",
            len(state["bus_to_vmid"]))
    # Tear down VMs whose dongle has been missing past the timeout.
    if missing_timeout > 0:
        from . import cs_sim  # deferred — cs_sim imports usb_provision
        # Check each assigned bus.
        for bus, vmid in list(state["bus_to_vmid"].items()):
            if bus in exported_buses:
                continue
            # Present: clear its missing timer.
            if bus in present:
                state["missing_since"].pop(bus, None)
                continue
            # Newly missing: start the timer.
            since = state["missing_since"].get(bus)
            if since is None:
                state["missing_since"][bus] = now
                continue
            # Missing too long: destroy the VM and forget the bus.
            if now - float(since) >= missing_timeout:
                try:
                    await cs_sim.destroy_vm(agent, int(vmid), bus=bus)
                    torn_down.append(int(vmid))
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"provision loop: teardown of {vmid} failed: {e}")
                state["bus_to_vmid"].pop(bus, None)
                state["vmid_to_bus"].pop(vmid, None)
                state["missing_since"].pop(bus, None)

    # 5b. Reclone-on-detach: a bus that is PRESENT but NOT handed to QEMU
    # (``_bus_attached`` false) on a RUNNING VM whose config names it = a dropped
    # passthrough (USB reset / re-enum; QEMU never re-grabbed the dongle → the sim
    # has no wifi). The missing-dongle teardown above can't see it (the dongle is
    # present, not missing). Destroy the VM so the freed dongle is re-provisioned
    # fresh (re-grabs it on the new VM's boot). A short grace avoids recloning a VM
    # that's mid-start (dongle briefly [none] before QEMU attaches). Same enable
    # gate as the missing-dongle shed.
    if ap_on and missing_timeout > 0:
        from . import cs_sim  # deferred — cs_sim imports usb_provision
        # Per-bus detach timers, reclone counts and restart times.
        detached_since = state.setdefault("detached_since", {})
        detach_reclones = state.setdefault("detach_reclones", {})
        detach_restarted = state.setdefault("detach_restarted", {})
        # Check each assigned bus for a dropped passthrough.
        for bus, vmid in list(state["bus_to_vmid"].items()):
            # Absent or still attached: clear the detach timers.
            if bus not in present or _bus_attached(bus):
                detached_since.pop(bus, None)
                detach_restarted.pop(bus, None)
                # Prune the strike counter only after a full window of quiet — NOT
                # the instant it re-attaches (a reclone briefly re-grabs the dongle
                # before it flaps again; clearing here would reset the count every
                # cycle and never converge to quarantine).
                # Forget old reclone strikes once the window passes.
                _rc = detach_reclones.get(bus)
                if _rc and (now - float(_rc.get("last", 0))) > _DETACH_STRIKE_WINDOW_S:
                    detach_reclones.pop(bus, None)
                continue
            # Present but detached — only reclone a RUNNING VM (a stopped VM has no
            # passthrough by design; leave it alone).
            # Only running VMs count; clear the timer otherwise.
            try:
                _running = bool((await pve_cmds.vm_status(int(vmid))).get("running"))
            except Exception:  # noqa: BLE001 — conservative: skip on probe error
                _running = False
            if not _running:
                detached_since.pop(bus, None)
                continue
            # Newly detached: start the timer.
            since = detached_since.get(bus)
            if since is None:
                detached_since[bus] = now
                continue
            # Detached past the grace period.
            if now - float(since) >= _DETACHED_GRACE_S:
                # Did WE take this dongle away? usb_reset and reattach both
                # detach it from the VM on purpose, and that is byte-for-byte
                # what "the dongle dropped its passthrough" looks like from
                # here. Without this check the recovery ladder feeds the detach
                # detector, three strikes quarantine the bus for "chronic
                # detach", and known-good hardware is permanently sidelined by
                # the very machinery meant to rescue it. Observed exactly that.
                #
                # The window spans the grace period plus the attribution window,
                # so a reset that landed just before the grace expired still
                # counts as ours.
                try:
                    from . import usb_diagnostics as _ud
                    if _ud.agent_reset_recently(
                            bus, _DETACHED_GRACE_S + _ud.RESET_ATTRIBUTION_S, now):
                        logger.info("provision loop: bus %s detached right after an "
                                    "agent-initiated reset/reattach — not counting a "
                                    "strike", bus)
                        detached_since.pop(bus, None)   # re-arm, no strike
                        continue
                except Exception:  # noqa: BLE001 — fail OPEN: still detect faults
                    pass
                # Reboot before reclone: a cold restart makes QEMU re-grab the
                # dongle. Reclone only if it is still detached 15 min later.
                # First, try restarting the VM.
                restarted_at = detach_restarted.get(bus)
                if restarted_at is None:
                    logger.warning("provision loop: bus %s detached from RUNNING VM %s "
                                   "— restarting the VM before any reclone", bus, vmid)
                    detach_restarted[bus] = now
                    detached_since.pop(bus, None)
                    try:
                        await pve_cmds.qm_stop_force(int(vmid))
                        await asyncio.sleep(2)
                        await pve_cmds.qm_start(int(vmid))
                    except Exception as e:  # noqa: BLE001
                        logger.warning("provision loop: restart of %s failed: %s", vmid, e)
                    continue
                # Give the restart time to work.
                if now - float(restarted_at) < _REBOOT_BEFORE_RECLONE_S:
                    continue
                # Then count reclone strikes in this window.
                detach_restarted.pop(bus, None)
                rec = detach_reclones.get(bus)
                if rec and (now - float(rec.get("first", now))) > _DETACH_STRIKE_WINDOW_S:
                    rec = None  # window expired → fresh episode
                n = int((rec or {}).get("n", 0))
                # Too many strikes: quarantine the bus and destroy the VM.
                if n >= _DETACH_RECLONE_MAX:
                    # Reclone hasn't converged — the dongle keeps dropping its
                    # passthrough. Rebuilding the VM can't fix flapping hardware, so
                    # stop thrashing this bus: quarantine it (loop skips it; escalates
                    # to permanent after QUARANTINE_PERMANENT_STRIKES) and destroy the
                    # current VM to free the slot. Do NOT re-provision onto it.
                    logger.error("provision loop: bus %s detached %d× on VM %s despite "
                                 "reclones — quarantining the dongle (chronic flap; "
                                 "reclone can't fix hardware)", bus, n, vmid)
                    try:
                        quarantine_bus(bus, "chronic detach — passthrough keeps dropping")
                    except Exception as e:  # noqa: BLE001
                        logger.warning("provision loop: quarantine of %s failed: %s", bus, e)
                    try:
                        await cs_sim.destroy_vm(agent, int(vmid), bus=bus)
                        torn_down.append(int(vmid))
                    except Exception as e:  # noqa: BLE001
                        logger.warning("provision loop: quarantine-destroy of %s failed: %s", vmid, e)
                    state["bus_to_vmid"].pop(bus, None)
                    state["vmid_to_bus"].pop(str(vmid), None)
                    detached_since.pop(bus, None)
                    (state.get("missing_since") or {}).pop(bus, None)
                    detach_reclones.pop(bus, None)  # episode closed — quarantine owns it now
                    continue
                # Otherwise reclone: destroy the VM and record the strike.
                logger.warning("provision loop: bus %s detached from RUNNING VM %s "
                               "(present but not usbfs) — recloning to re-grab the "
                               "dongle (attempt %d/%d)", bus, vmid, n + 1, _DETACH_RECLONE_MAX)
                try:
                    await cs_sim.destroy_vm(agent, int(vmid), bus=bus)
                    torn_down.append(int(vmid))
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"provision loop: detach-reclone destroy of {vmid} failed: {e}")
                state["bus_to_vmid"].pop(bus, None)
                state["vmid_to_bus"].pop(str(vmid), None)
                detached_since.pop(bus, None)
                (state.get("missing_since") or {}).pop(bus, None)
                detach_reclones[bus] = {"n": n + 1,
                                        "first": float((rec or {}).get("first", now)),
                                        "last": now}
        # Save the detach bookkeeping.
        save_usb_state(state)

    # 5c. Per-client dongle-health watchdog (in-guest lsusb + recovery ladder).
    # Throttled — probing every guest is a QGA round-trip each. Recovers a dongle
    # that's attached host-side but the GUEST can't see (firmware wedge): usb_reset
    # -> reattach -> reboot -> reclone -> quarantine (last resort).
    # Run the dongle health check on its interval.
    if ap_on and (now - float(getattr(agent, "_last_dongle_health_check", 0.0))) >= _HEALTH_CHECK_INTERVAL_S:
        agent._last_dongle_health_check = now
        try:
            _hacted = await dongle_health_check_and_recover(agent, present)
            if _hacted:
                logger.info("dongle health: acted on %d unhealthy client(s)", _hacted)
                state = load_usb_state()   # recovery may have released assignments
        except Exception as e:  # noqa: BLE001 — watchdog must never sink the pass
            logger.warning("dongle health watchdog failed: %s", e)

    # 5d. Hostname audit — a clone whose in-guest hostname stamp silently failed
    # keeps the TEMPLATE hostname (e.g. sim-rpi-0000), so it never matches its
    # registered client (no sim tags, wrong identity). Re-stamp the correct name
    # (_vm_name(vmid)) + reboot to apply. Same 300s throttle as the health check.
    # Run the hostname audit on its interval.
    if ap_on and (now - float(getattr(agent, "_last_hostname_audit", 0.0))) >= _HEALTH_CHECK_INTERVAL_S:
        agent._last_hostname_audit = now
        try:
            _nfixed = await hostname_audit_and_restamp(agent)
            if _nfixed:
                logger.info("hostname audit: re-stamped %d misnamed clone(s)", _nfixed)
                state = load_usb_state()
        except Exception as e:  # noqa: BLE001 — audit must never sink the pass
            logger.warning("hostname audit failed: %s", e)

    # Repair legacy hints/type changes without rebooting or replacing guests.
    if ap_on and now - float(getattr(agent, "_last_usb_phy_audit", 0.0)) >= _HEALTH_CHECK_INTERVAL_S:
        agent._last_usb_phy_audit = now
        try:
            await _reconcile_usb_phy_overrides(agent, state, present)
        except Exception as e:  # noqa: BLE001 — audit must never sink the pass
            logger.warning("USB PHY audit failed: %s", e)

    # 6. VMID-gap audit (every VMID_AUDIT_INTERVAL_S; bypasses delete cooldown).
    #    Compaction: shed the highest VMID above the lowest gap so the next pass
    #    refills the hole — but ONLY when every present dongle is already assigned
    #    (full-but-sparse). When a present dongle is unassigned the allocator
    #    refills the lowest gap on its own, so shedding here would only churn a
    #    legit high VM (the "delete 90001 → 90008 destroyed-then-recloned" bug).
    #    May delete a VM and mutate state — persist before the early returns
    #    below so the audit's bookkeeping isn't lost on a "no templates"/"not
    #    ordered"/"resource gate" exit (the next pass's reconcile would
    #    otherwise self-heal it, but saving keeps the state honest immediately).
    # Refresh the host VM list — steps 1-5 above may have destroyed VMs (missing-
    # dongle teardown / batch-range migration), so the existing snapshot from the
    # top of the pass is stale; the audit needs the live list to tell a real
    # untracked dongle VM (occupied → not a gap) from a truly free slot.
    # Re-list VMs and run the VMID gap audit.
    existing = set(await pve_cmds.list_all_vmids())
    await _vmid_gap_audit(agent, state, start, end, now, existing, present)
    save_usb_state(state)

    # usb_config MUST have arrived before we provision anything. The hub delivers
    # it after the agent connects, so every agent RESTART opens a window where
    # _usb_cfg is empty — and in that window _t1_pci_vidpids/_t3_pci_vidpids are
    # empty too, which makes the T1/T3 pass below a silent no-op while the T2 pass
    # still runs. The T2 VMs it creates then hold the dongles plugged into the
    # controller cards, and a controller whose dongle a T2 VM owns can no longer be
    # PCI-passed — so T1 stays blocked until those VMs are torn down. Net effect:
    # "the first VMs were T2" and T1 never gets its cards, which is exactly
    # backwards from the mandatory T1 -> T3 -> T2 order.
    #
    # Waiting costs one tick on a cold start; provisioning the wrong tier costs a
    # manual teardown, so hold until we can actually tell the tiers apart.
    # No usb_config yet: hold off cloning.
    if not _usb_cfg(agent):
        _provision_reason = "usb_config not delivered yet"
        logger.info("auto-provision: usb_config has not arrived from the spoke yet "
                    "— holding off provisioning this tick so the T1/T3 PCI pass "
                    "isn't skipped (which would let T2 claim the controllers' "
                    "dongles and block T1)")
        return {"provisioned": 0, "torn_down": len(torn_down),
                "reason": _provision_reason}

    # No templates: nothing to clone from.
    if not images:
        # Silent gate made loud — the #2 cause of "nothing provisions"; previously
        # returned with no log line. Surface it in the log + telemetry.
        _provision_reason = "no template ids configured"
        logger.warning("auto-provision: no clone-source template_id resolved — set "
                        "the VM Images (clone-source templates) in the Simulations UI "
                        "so VMs can be cloned")
        return {"provisioned": 0, "torn_down": len(torn_down),
                "reason": "no template ids configured"}

    # 7. resource_ok gate + prov_run-already-active + slot cap before cloning.
    # Delete cooldown and CPU ceiling checks.
    in_delete_cooldown = now < cooldown_until
    ceil_hit = cpu_instant is not None and cpu_instant >= cpu_prov_ceil
    # No data yet (cold start, or get_node_stats failing) → DO NOT gate: the card
    # documents "Values apply only after a full hour of telemetry data is
    # available", so absent data means provision freely, not block. The old
    # ``cpu_avg is not None and cpu_avg < thr`` form inverted this — None → False
    # → "resource gate" fired forever on a fresh / failed-sampling agent even
    # though there was no resource pressure at all.
    # OK to clone only when no gate is blocking.
    resource_ok = (
        not delete_queued
        and not in_delete_cooldown
        and not ceil_hit
        and (cpu_avg is None or cpu_avg < cpu_prov_thr)
        and (mem_avg is None or mem_avg < mem_prov_thr)
    )
    # Blocked: record which gate.
    if not resource_ok:
        # Pin the sub-cause so "resource gate" is self-diagnosing on the card
        # instead of a generic label — the user can't tell cpu/mem/cooldown/ceil
        # apart from "resource gate" alone (the original "should not fire" report
        # was un-diagnosable from the card).
        if in_delete_cooldown:
            sub = f"delete cooldown ({int(cooldown_until - now)}s left)"
        elif delete_queued:
            sub = "delete just queued"
        elif ceil_hit:
            sub = f"cpu ceiling {cpu_instant:.0f}% >= {cpu_prov_ceil:.0f}%"
        elif cpu_avg is not None and cpu_avg >= cpu_prov_thr:
            sub = f"cpu {cpu_avg:.0f}% >= {cpu_prov_thr:.0f}%"
        elif mem_avg is not None and mem_avg >= mem_prov_thr:
            sub = f"mem {mem_avg:.0f}% >= {mem_prov_thr:.0f}%"
        else:
            sub = "unknown"
        _provision_reason = f"resource gate ({sub})"
        logger.info(
            "auto-provision gate: suppressing clone (cpu_avg=%s mem_avg=%s "
            "cpu_instant=%s delete_queued=%s cooldown=%s ceil=%s halt=%s)",
            cpu_avg, mem_avg, cpu_instant, delete_queued, in_delete_cooldown,
            ceil_hit, usb_resource_gate._provision_halt)
        # Skip cloning this pass.
        return {"provisioned": 0, "torn_down": len(torn_down),
                "reason": _provision_reason}

    # ── T1/T3 FIRST — PCI-passthrough the controller cards before the T2 USB pass ──
    # A T1/T3 device is a PCI USB controller with the sim dongle plugged into it.
    # Passing the WHOLE controller through removes that dongle from the HOST usb
    # bus, so the T2 dongle scan below can't grab it — and the host cannot PCI-pass
    # a controller whose dongle a T2 VM already holds via usb passthrough, so T1/T3
    # MUST be provisioned first. The count of present controllers is the natural cap
    # (each maps to exactly one VM). Same clone-source template as T2 for now
    # (dedicated t1/t3 images come later). Runs under the same toggle + resource
    # gate; a no-op when no t1/t3_pci_vidpids are configured.
    # Provision the T1 and T3 PCI tiers first, unless this host opts out.
    pci_provisioned = 0
    if ap_on and images:
        _pci_tpl = images[0]["template"]
        # Per-host T1 opt-out: an excluded host keeps its T1 controller in HUB MODE —
        # skip the PCI pass so its dongles stay on the USB bus and the T2 pass below
        # picks them up as individual USB clients.
        if _host_t1_excluded(agent):
            logger.info("auto-provision: host %s in t1_exclude_hosts — skipping T1 (hub "
                        "mode: dongles pass through as T2/USB instead of PCI)",
                        getattr(agent, "hostname", "?"))
        else:
            pci_provisioned += await _provision_pci_tier(agent, "t1", _t1_pci_vidpids(agent), _pci_tpl, start, end, state)
        # Per-host T3 opt-out, same rationale as T1 above.
        if _host_t3_excluded(agent):
            logger.info("auto-provision: host %s in t3_exclude_hosts — skipping T3 (hub "
                        "mode: dongles pass through as T2/USB instead of PCI)",
                        getattr(agent, "hostname", "?"))
        else:
            pci_provisioned += await _provision_pci_tier(agent, "t3", _t3_pci_vidpids(agent), _pci_tpl, start, end, state)
        # Save their follow-up entries.
        if pci_provisioned:
            logger.info("auto-provision: provisioned %d T1/T3 PCI VM(s) this tick", pci_provisioned)
            save_usb_state(state)  # persist their settle-reboot / retry entries

    # A previous run is still marked as running.
    if _prov_run.get("running"):
        # Stuck-run watchdog: a prior pass that never completed (a clone/reclaim
        # hung) leaves _prov_run.running=True, which would short-circuit this and
        # every future tick at this gate → permanent wedge. If the run is older
        # than PROV_RUN_STUCK_S, force-clear it and let this tick proceed. The
        # orphaned gather writes to its captured run dict, not the global.
        # Stuck too long: clear it; otherwise skip this pass.
        _st = _prov_run.get("started_at")
        if _st and (now - _st) > PROV_RUN_STUCK_S:
            logger.warning(
                "provision loop: prior run stuck %ss (started %s) — force-clearing "
                "to un-wedge (a clone/reclaim likely hung). The orphaned gather's "
                "late writes go to its own run dict, not this fresh one.",
                int(now - _st), _st)
            _prov_run = {"running": False, "items": [], "started_at": 0,
                         "total": 0, "completed": 0, "failed": 0}
        else:
            _provision_reason = "prov_run active"
            logger.info("auto-provision gate: prov_run already active — skipping trigger")
            return {"provisioned": pci_provisioned, "torn_down": len(torn_down),
                    "reason": "prov_run active"}
    # Stop at the slot cap.
    active_usb_vms = len(state["vmid_to_bus"])
    _provision_cfg_snapshot["active_usb_vms"] = active_usb_vms
    if active_usb_vms >= max_slots:
        _provision_reason = "slot cap reached"
        logger.info("auto-provision: slot cap reached (%d >= %d) — stop provisioning",
                    active_usb_vms, max_slots)
        return {"provisioned": pci_provisioned, "torn_down": len(torn_down),
                "reason": "slot cap reached"}

    # Provisioning pass: pick unassigned, non-excluded, non-quarantined dongles
    # that match sim_phy (preferred) — plus overflow if use_all_dongles.
    # Sort present dongles into usable, overflow and set-aside groups.
    quarantine = _read_quarantine()
    preferred, overflow = [], []
    # Per-bus cull reasons so "no eligible dongles" names WHICH gate dropped each
    # dongle (assigned / excluded / quarantined / type-mismatch) instead of a
    # generic label — the exact diagnosability fix the resource gate already got.
    culled: Dict[str, List[str]] = {"assigned": [], "excluded": [],
                                    "quarantined": [], "type": []}
    # Check each present dongle.
    for bus, info in present.items():
        # Already assigned or excluded: set aside.
        if bus in exported_buses:
            culled["excluded"].append(bus)
            continue
        if state["bus_to_vmid"].get(bus):
            culled["assigned"].append(bus)
            continue
        if state["excluded_buses"].get(bus):
            culled["excluded"].append(bus)
            continue
        # Only skip a bus once it has actually reached QUARANTINE_MAX_FAILS —
        # quarantine is now dmesg-ONLY (quarantine_bus sets fails=MAX in one shot),
        # but gate on the count anyway so a partial/stale entry can't sideline a
        # good dongle. Gate on the count, not mere file presence. A PERMANENT bus
        # (QUARANTINE_PERMANENT_STRIKES reached) is always skipped — its fails is
        # kept at MAX and the recovery sweep never resets it.
        # Quarantined: set aside.
        qentry = quarantine.get(bus) or {}
        if qentry.get("permanent") or int(qentry.get("fails", 0)) >= QUARANTINE_MAX_FAILS:
            culled["quarantined"].append(
                f"{bus}({qentry.get('fails')}{'/P' if qentry.get('permanent') else ''})")
            continue
        # Matching type is preferred; others are overflow only with use_all.
        dtype = info["type"]
        if _sim_phy_accepts(sim_phy, dtype):
            preferred.append(bus)
        elif use_all and sim_phy in ("wireless", "ethernet"):
            overflow.append(bus)
        else:
            culled["type"].append(f"{bus}:{dtype}")

    # Direct card ports first, hub-attached last -- within each tier, so the
    # sim_phy preference still outranks topology (a matching dongle behind a hub
    # is still better than a non-matching one on the card).
    # Direct ports first, then hub ports.
    preferred.sort(key=_bus_sort_key)
    overflow.sort(key=_bus_sort_key)
    ordered = preferred + overflow
    # ── hub dongles are a RESERVE, not just last in line ────────────────────
    # Ordering alone does not achieve "use hub dongles as backup": with more
    # slots than dongles the loop provisions EVERY free bus in the same pass, so
    # hub-attached ones get consumed too and are merely started later.
    #
    # Holding them back until no direct port is free makes them a genuine hot
    # spare -- they come into service only when a direct port is assigned,
    # quarantined, excluded or gone. Self-correcting without extra bookkeeping:
    # the loop re-evaluates every pass, so the moment direct capacity runs out
    # the reserve is released, and when a direct port frees up the reserve is
    # simply not drawn on again.
    #
    # A hub tier shares one upstream link and one 500mA budget, so keeping
    # clients off it while the card has room is also the better placement.
    # Hold hub-attached dongles back while direct ports are free.
    if _hub_reserve_enabled(agent):
        _direct = [b for b in ordered if "." not in str(b)]
        _hubbed = [b for b in ordered if "." in str(b)]
        if _direct and _hubbed:
            logger.info("provision: holding %d hub-attached dongle(s) in reserve "
                        "while %d direct card port(s) are still free (%s)",
                        len(_hubbed), len(_direct), ", ".join(_hubbed[:6]))
            ordered = _direct
        elif _hubbed:
            logger.info("provision: no free direct card ports — releasing %d "
                        "reserve dongle(s) behind hub(s)", len(_hubbed))
    # Nothing to place: record why.
    if not ordered:
        # Nothing left to place a VM on. That is NOT automatically a fault: the
        # fleet is meant to run every dongle, so "every dongle is already driving
        # a VM" is the GOAL STATE, not a shortage. Reporting it as "no eligible
        # dongles" made a fully-deployed host read as broken on the card.
        #
        # So lead with the deployed count whenever at least one dongle is in use,
        # and only fall back to the fault wording when nothing is deployed and
        # something is genuinely wrong (none present, all sidelined, all the
        # wrong type). Sidelined counts still ride along — a host at
        # "8 deployed, 2 quarantined" must not look identical to a clean 8.
        _provision_reason = build_idle_reason(culled, bool(present), sim_phy)
        logger.info("auto-provision: %s", _provision_reason)
        return {"provisioned": pci_provisioned, "torn_down": len(torn_down)}

    # Fresh VM list, image-1 count and protected VMs.
    existing_after = set(await pve_cmds.list_all_vmids())
    img1_count = sum(1 for v in state["vmid_to_image"].values() if v == 1)
    protected = _protected_vmids(agent)

    # Limit concurrent clones.
    sem = asyncio.Semaphore(concurrency)
    # Serializes the find-a-free-VMID + reserve step across concurrent _do calls
    # (reclone_concurrency > 1) so two dongles can't both pick the same vid — the
    # "two dongles both got 90078" race that desyncs bus_to_vmid/vmid_to_bus and
    # wedges the loop on a colliding clone. The clone itself runs OUTSIDE the lock
    # (only the pick+reserve is the critical section); the reservation is rolled
    # back on clone failure so the vid stays reusable.
    _alloc_lock = asyncio.Lock()
    # Stagger + CPU-ramp-ceiling pacing (bash 2786-2819) — only matters when an
    # admin explicitly raises reclone_concurrency above the sequential default,
    # so N parallel `qm clone`s don't all pile onto the host CPU at once. A
    # shared admission counter (not just the semaphore) gives every clone in
    # the batch a stable "am I the 1st/2nd/3rd..." position regardless of
    # gather()'s scheduling order, and a shared halt flag stops any clone not
    # yet admitted once the ceiling is crossed (bash reverts the whole
    # remaining batch for the same reason).
    _admission_lock = asyncio.Lock()
    _admitted = [0]
    _pacing_halted = [False]
    # Live auto-provision-toggle abort: the toggle is read once at the top of the
    # pass, but the operator can turn it OFF mid-batch. This shared flag lets any
    # not-yet-started clone halt (mirrors _pacing_halted) so flipping off stops the
    # batch within a clone or two instead of marching to the slot cap.
    _toggle_halted = [False]

    # prov_run live state (cs _default_provision_run_state 3576-3586): one item
    # per dongle, status provisioning → done/failed as each clone settles.
    # Per-dongle run items, published for telemetry.
    items = [{"vmid": None, "vidpid": present[b].get("vidpid", ""),
              "bus": b, "status": "provisioning"} for b in ordered]
    this_run = {"running": True, "items": items,
                "started_at": int(now), "total": len(ordered),
                "completed": 0, "failed": 0}
    _prov_run = this_run   # publish for telemetry
    item_by_bus = {b: items[i] for i, b in enumerate(ordered)}

    async def _do(bus: str) -> bool:
        """Clone and set up one VM for the dongle on ``bus``; True if it succeeded."""
        # The pacing branch below publishes a 'pacing' halt into the resource
        # gate's state (usb_resource_gate._provision_halt) so telemetry sees it.
        # This dongle's info.
        info = present[bus]
        # ── Stagger + CPU-ramp admission pacing runs OUTSIDE the semaphore: a
        # staggered clone's 14s admission sleep must NOT hold a sem slot idle
        # (that head-of-line-blocked the next clone for the whole stagger). Only
        # the real clone work below is bounded by ``sem``.
        # Take an admission number.
        async with _admission_lock:
            my_slot = _admitted[0]
            _admitted[0] += 1
        # After the first clone, wait and stop the batch if CPU is too high.
        if my_slot > 0 and concurrency > 1:
            await asyncio.sleep(14)
            cpu_now = await _current_cpu_pct(agent)
            if cpu_now is not None and cpu_now >= cpu_prov_ceil:
                _pacing_halted[0] = True
                # Surface pacing in telemetry so the WebUI AUTO-PROV cell's
                # 'pacing' branch fires (csProvThrottleBadge r==='pacing').
                # Pacing is a transient in-batch ramp abort, not a sustained
                # halt; the next provision-loop cycle re-evaluates cpu/mem and
                # reassigns _provision_halt, so this shows for ~1 cycle.
                # cpu_threshold is the ramp ceiling (cpu_prov_ceil), matching
                # the bash agent (proxmox-agent.sh:2803). Pacing can fire on an
                # instantaneous spike above the ceiling even when the 1h avg is
                # below the provision threshold — in that case this is the ONLY
                # halt signal, which is exactly when the pacing badge should show.
                usb_resource_gate._provision_halt = {
                    "halted": True,
                    "reason": "pacing",
                    "cpu_pct": round(cpu_now, 1),
                    "cpu_threshold": cpu_prov_ceil,
                    "mem_pct": round(mem_avg, 1) if mem_avg is not None else None,
                    "mem_threshold": mem_prov_thr,
                    "ts": int(time.time()),
                }
                logger.warning(
                    "provision loop: pacing — CPU %.0f%% >= ramp ceiling %s%% "
                    "— stopping batch after %d clone(s)",
                    cpu_now, cpu_prov_ceil, my_slot)
                item_by_bus[bus]["status"] = "failed"
                return False
        # One clone at a time (up to the concurrency limit).
        async with sem:
            # Batch already halted.
            if _pacing_halted[0]:
                item_by_bus[bus]["status"] = "failed"
                return False
            # Live toggle re-check: re-read usb_auto_provision from agent.config
            # (the hub/spoke pushes the change live) so turning auto-provision OFF
            # mid-batch halts every clone not yet started, instead of the batch
            # running to the slot cap. A clone already past this point finishes —
            # a running ``qm clone`` can't be safely aborted. Log once on the flip.
            # Stop if auto-provision was turned off mid-batch.
            if not _toggle_halted[0] and not _toggle_on(
                    (agent.config.get("client_simulation") or {}).get("usb_config") or {}):
                _toggle_halted[0] = True
                logger.info("auto-provision: usb_auto_provision turned OFF mid-batch "
                            "— halting remaining clone(s)")
            if _toggle_halted[0]:
                item_by_bus[bus]["status"] = "cancelled"
                return False
            # The clone-source templates (image1/2_template_id) must stay OUTSIDE
            # the allocation pool: a sim VM must never grab a template's VMID
            # (cloning "from" a sim VM, or colliding when a deleted template's
            # VMID is reused on reclone). They are fixed, cluster-consistent
            # VMIDs, not allocation candidates — exclude them explicitly in
            # addition to existing_after (which already covers present templates
            # but not a just-deleted one mid-reclone).
            # Template VMIDs, which must never be reused.
            templates = set()
            for _t in ([_im["template"] for _im in images] + [img1, img2]):
                try:
                    _tv = int(_t)
                    if _tv > 0:
                        templates.add(_tv)
                except (TypeError, ValueError):
                    pass
            # Find a free vmid in the sim range AND reserve it atomically BEFORE
            # the clone. A vid in Proxmox (existing_after) but NOT in our own
            # vmid_to_bus tracking is either a true zombie (a leftover from a
            # prior failed clone/destroy — bash clone_vm_for_usb's pre-clone
            # zombie cleanup, proxmox-agent.sh:1900-1949) OR a legit dongle VM
            # that fell out of the state file (e.g. a vidpid-passthrough VM
            # invisible to reconcile_bus_map/reconcile_vm_configs, which re-track
            # via _vm_usb_bus — bus-path form only). Reclaim ONLY a true zombie
            # (no usb passthrough); a real dongle VM is SKIPPED so the allocator
            # moves to the next vid and leaves the running client alone —
            # destroying it every pass was the "legit client keeps getting killed
            # / the reclaim hangs and wedges the loop" bug. The reserve-before-
            # clone (under _alloc_lock) stops two concurrent _do calls both
            # picking the same vid (the "two dongles both got 90078" race); the
            # reservation is rolled back on clone failure so the vid stays
            # reusable next pass.
            # Pick a free VMID in our range (one allocator at a time).
            async with _alloc_lock:
                vid = start
                while vid <= end:
                    # Skip VMIDs already assigned or used by templates.
                    if str(vid) in state["vmid_to_bus"] or vid in templates:
                        vid += 1
                        continue
                    # VMID taken by an existing VM.
                    if vid in existing_after:
                        # Never touch protected VMs.
                        if vid in protected:
                            vid += 1
                            continue
                        if await _vm_has_usb_passthrough(vid):
                            # Real dongle VM, just untracked — DON'T destroy.
                            # Skip to the next vid; reconcile will eventually
                            # re-track it (or it stays harmlessly untracked).
                            vid += 1
                            continue
                        if await _vm_has_pci_passthrough(vid):
                            # T1/T3 PCI VM. It has no usb0 and keeps no
                            # usb_state BY DESIGN, so the zombie test below
                            # would happily destroy it and hand its VMID to a
                            # dongle — which is exactly what was happening, in a
                            # loop, every provision pass.
                            logger.debug("provision loop: VMID %s is a T1/T3 PCI VM "
                                         "— skipping (not a zombie)", vid)
                            vid += 1
                            continue
                        # A leftover half-clone is reclaimed; otherwise move on.
                        if not await _reclaim_zombie_vmid(agent, vid):
                            vid += 1
                            continue
                        existing_after.discard(vid)
                    # Reserve now, before the clone, so a concurrent _do can't
                    # grab the same vid. Rolled back on clone failure below.
                    # Claim it.
                    state["vmid_to_bus"][str(vid)] = bus
                    break
            # Range full: give up.
            if vid > end:
                logger.info("provision loop: no free VM slot — stopping")
                item_by_bus[bus]["status"] = "failed"
                return False
            # Show the chosen VMID.
            item_by_bus[bus]["vmid"] = vid
            # N-way weighted fill: pick the configured image whose current share
            # is furthest BELOW its target (ceil of pct% of the post-clone total).
            # Generalizes the old 2-image IMAGE1_PCT split to any number of images
            # (image_count + image{i}_template_id/_pct — see _resolve_images).
            # Count VMs per image to keep the configured split.
            total = len(state["vmid_to_image"]) + 1
            _counts = {}
            for _v in state["vmid_to_image"].values():
                try:
                    _counts[int(_v)] = _counts.get(int(_v), 0) + 1
                except (TypeError, ValueError):
                    pass
            # Pick the image furthest below its share.
            _pick = None
            _best = None
            for _im in images:
                _deficit = ((_im["pct"] * total + 99) // 100) - _counts.get(_im["num"], 0)
                if _pick is None or _deficit > _best:
                    _pick, _best = _im, _deficit
            # Its number and template; no template means failure.
            image_num = _pick["num"] if _pick else 1
            template = _pick["template"] if _pick else None
            if not template:
                # Roll back the pre-clone reservation — no VM was created.
                state["vmid_to_bus"].pop(str(vid), None)
                item_by_bus[bus]["status"] = "failed"
                return False
            # Clone and set up the VM, then record it.
            try:
                await _clone_and_provision(agent, vid, bus, info, int(template),
                                            image_num, state)
                state["bus_to_vmid"][bus] = str(vid)
                state["vmid_to_image"][str(vid)] = image_num
                existing_after.add(vid)
                item_by_bus[bus]["status"] = "done"
                return True
            # Failure: free the VMID and clean up the partial VM.
            except Exception as e:  # noqa: BLE001
                logger.warning(f"provision loop: clone {vid} on {bus} failed: {e}")
                # Roll back the pre-clone reservation so the vid is reusable next
                # pass (the clone never produced a tracked VM).
                state["vmid_to_bus"].pop(str(vid), None)
                # Tear down the half-cloned VM so it doesn't linger as a zombie
                # (bash _teardown 1880-1906 stops+destroys+clears state on failure).
                from . import cs_sim
                try:
                    await cs_sim.destroy_vm(agent, vid, bus=bus)
                except Exception as te:  # noqa: BLE001
                    logger.warning(f"provision loop: teardown of partial {vid}: {te}")
                # Do NOT quarantine the dongle for a clone failure — a failed clone
                # is almost never the dongle's fault (VMID collision, missing
                # template, lock contention, host disk/CPU, etc.). Quarantining
                # here sidelines good dongles for non-dongle reasons and is the
                # root of the "3 idle dongles stuck, not turning up clients" bug.
                # A dongle is quarantined ONLY for kernel USB (dmesg) errors on its
                # bus — a real hardware-fault signal (step 4c above).
                # Mark it failed.
                item_by_bus[bus]["status"] = "failed"
                return False

    # Bound the gather wall-clock to PROV_RUN_STUCK_S. _kill_and_reap already
    # prevents a single D-state clone/qm child from wedging a _do forever, but a
    # _do is a chain of awaits (clone → start → guest-exec → agent-ping) and any
    # FUTURE unbounded await would otherwise trap the gather forever — blocking
    # run_provision_loop, stalling _provision_loop_last_run (loop_running=false),
    # and denying the stuck-run watchdog its next tick to force-clear. On timeout
    # wait_for cancels the pending _do tasks (each _run/_pvesh kill+reaps its
    # child via _kill_and_reap on CancelledError); items still 'provisioning' are
    # marked 'failed' so this_run completes and the loop advances. 600s matches
    # the watchdog's existing "stuck" definition, so a legitimately slow _do
    # would already have been flagged stuck by it.
    # Run all clones, giving up after the stuck limit.
    try:
        results = await asyncio.wait_for(
            asyncio.gather(*[_do(b) for b in ordered], return_exceptions=True),
            timeout=PROV_RUN_STUCK_S,
        )
    # Timed out: mark unfinished items failed.
    except asyncio.TimeoutError:
        logger.warning(
            "provision pass gather timed out after %ss — a clone/reclaim wedged "
            "in an unreapable subprocess; cancelling pending _do tasks",
            int(PROV_RUN_STUCK_S))
        for it in items:
            if it.get("status") == "provisioning":
                it["status"] = "failed"
        results = []
    # Save state and count the results.
    save_usb_state(state)
    provisioned = sum(1 for r in results if r is True)
    # A mid-batch toggle-off marks the un-started clones 'cancelled' (not 'failed')
    # so the telemetry/UI shows the batch was stopped on purpose, not that it broke.
    cancelled = sum(1 for it in items if it.get("status") == "cancelled")
    # Write to THIS run's dict (captured at publish), not the global _prov_run.
    # If the stuck-run watchdog reassigns the global to a fresh run while this
    # gather was hung, writing to the global here would clobber the fresh run;
    # this_run keeps the orphan's late writes isolated.
    # Close out the run record.
    this_run["running"] = False
    this_run["completed"] = provisioned
    this_run["cancelled"] = cancelled
    this_run["failed"] = len(ordered) - provisioned - cancelled
    this_run["completed_at"] = int(time.time())
    # Reason line for the UI.
    if cancelled:
        _provision_reason = (f"auto-provision turned off mid-batch — provisioned "
                             f"{provisioned}, cancelled {cancelled} of {len(ordered)}")
    else:
        _provision_reason = f"provisioning: attempted {len(ordered)}, provisioned {provisioned}"
    # Summary.
    return {"provisioned": provisioned + pci_provisioned, "torn_down": len(torn_down),
            "attempted": len(ordered), "cancelled": cancelled}


async def _vmid_gap_audit(agent, state: Dict[str, Any],
                          start: int, end: int, now: float,
                          existing: Set[int],
                          present: Dict[str, Any]) -> None:
    """Detect VMID gaps in the assigned sim range and delete the highest VMID
    above the lowest gap so the next provision pass refills the hole (cs
    10256-10324). Runs at most once per ``VMID_AUDIT_INTERVAL_S``; bypasses the
    delete-gate cooldown (corrective bookkeeping, not load-shedding).

    Two guards keep this a true compaction toward a dense prefix from ``start``
    (N dongles → 90001…9000N) instead of legit-VM churn:

    - **No shed when a dongle can refill the gap.** If any present dongle is
      unassigned, the allocator refills the lowest gap on its own — now if the
      dongle is eligible, or once a bus exclusion/quarantine on it clears. The
      shed is only needed when EVERY present dongle is already assigned
      (full-but-sparse, e.g. 8 dongles all on 90010-90017 with 90001-90009
      empty): the only way to fill the low gap is to free a high slot. Spares
      (dongles > max_slots) and a dongle shortage (dongles < max_slots) both
      fall out of the same "unassigned present dongle → refill, don't shed" rule.

    - **An occupied-but-untracked low vid is not a gap.** A vid on the host with
      a USB passthrough but absent from ``vmid_to_bus`` is a real (untracked
      vidpid-form) dongle VM the allocator now SKIPS (pxmx 96d2144). Counting it
      as a gap made the audit shed the highest tracked VM every pass trying to
      "fill" an occupied slot — perpetual churn. It's filled, not a gap (same
      ``_vm_has_usb_passthrough`` test the allocator uses)."""
    # Offload the vmid-gap state file I/O off the event loop — on a busy
    # Proxmox host with contended storage even this tiny read/write can stall
    # the loop long enough to miss the ACCEPTED window for a relayed command
    # (py-spy caught the loop parked in json.load here during a bulk delete).
    # Run at most once per interval; record this run.
    if now - await asyncio.to_thread(_load_vmid_gap_last_run) < VMID_AUDIT_INTERVAL_S:
        return
    await asyncio.to_thread(_save_vmid_gap_last_run, now)
    # Guard 1 — don't churn a legit high VM when a dongle can refill the gap. A
    # present dongle whose bus isn't in bus_to_vmid is unassigned; the allocator
    # will refill the lowest gap from it (now if eligible, or when an
    # exclusion/quarantine on it clears). Only compact when every present dongle
    # is already assigned. A bus still in bus_to_vmid counts as assigned
    # (missing-dongle teardown only drops it after missing_timeout, not same
    # tick), so a dongle that just unplugged doesn't read as "unassigned" here.
    # A free present dongle can fill a gap itself, so do nothing.
    bus_to_vmid = state.get("bus_to_vmid") or {}
    if any(bus not in bus_to_vmid for bus in present):
        return
    # VMIDs assigned in our range.
    try:
        assigned = sorted(int(v) for v in state["vmid_to_bus"].keys()
                          if start <= int(v) <= end)
    except (TypeError, ValueError):
        return
    # Active = not currently provisioning (in-flight clones aren't stable yet).
    # Ignore VMs still being cloned; need at least two.
    provisioning = _provisioning_vmids()
    active = [v for v in assigned if v not in provisioning]
    if len(active) < 2:
        return
    # Find the lowest gap below the highest VMID.
    active_set = set(active)
    gap_max = active[-1]
    lowest_gap: Optional[int] = None
    for chk in range(start, gap_max):
        # Filled slots are not gaps.
        if chk in active_set:
            continue
        # Guard 2 — a vid on the host with a USB *or* PCI passthrough but NOT
        # tracked is a real VM (an untracked vidpid-form dongle, or a T1/T3 PCI
        # VM, which is never tracked by design): occupied, not a fillable gap.
        # Skip it (the allocator skips it too); otherwise the audit sheds the
        # highest tracked VM every pass trying to fill an occupied slot. A vid
        # not on the host is truly free → a real gap. Only on-host vids cost a
        # qm_config, so the stale-existing race is limited to a 1-tick miss.
        # Untracked VMs with passthrough are not gaps either.
        if chk in existing and (await _vm_has_usb_passthrough(chk)
                                or await _vm_has_pci_passthrough(chk)):
            continue
        lowest_gap = chk
        break
    # No gap: done.
    if lowest_gap is None:
        return
    # The highest VM above the gap is the one to delete.
    above_gap = [v for v in active if v > lowest_gap]
    if not above_gap:
        return
    target = max(above_gap)
    # Its bus; skip if unknown.
    bus = state["vmid_to_bus"].get(str(target))
    if not bus:
        return
    # Deferred to avoid an import cycle.
    from . import cs_sim  # deferred — cs_sim imports usb_provision
    # Destroy it and drop it from the state.
    try:
        await cs_sim.destroy_vm(agent, target, bus=bus)
        state["bus_to_vmid"].pop(bus, None)
        state["vmid_to_bus"].pop(str(target), None)
        state["vmid_to_image"].pop(str(target), None)
        state["missing_since"].pop(bus, None)
        logger.info("auto-provision vmid-gap audit: deleted VM %s to fill gap at %s",
                    target, lowest_gap)
    except Exception as e:  # noqa: BLE001
        logger.warning("auto-provision vmid-gap audit: delete %s failed: %s",
                       target, e)


def _pci_short(addr: str) -> str:
    """Normalize a PCI address to its domain-less short form (``01:00.0``) so
    full-domain (``0000:01:00.0``) and short forms compare equal."""
    # Strip a leading "0000:" domain.
    a = str(addr or "").strip().lower()
    return a[5:] if a.startswith("0000:") else a


# PCI controllers held by an in-flight reclone (short addr → vmid). Between the
# reclone's destroy and its re-attach the controller and VMID look free; the
# T1/T3 provisioner must not hand them to a new VM in that window.
# PCI addresses held for a reclone, mapped to the VMID.
_pci_reclone_hold: Dict[str, int] = {}


def hold_pci_for_reclone(addr: str, vmid: int) -> None:
    """Reserve the PCI address for a VM being recloned."""
    # Store by short address.
    _pci_reclone_hold[_pci_short(addr)] = int(vmid)


def release_pci_hold(addr: str) -> None:
    """Drop the reservation on a PCI address."""
    # Remove by short address.
    _pci_reclone_hold.pop(_pci_short(addr), None)


async def _pci_addrs_in_use(agent) -> Set[str]:
    """Short-form PCI addresses already attached to ANY VM (its ``hostpciN``
    lines) or held by a reclone — so the T1/T3 provisioner never double-passes
    a controller."""
    # Only needed here.
    from . import pve_cmds
    # Start with held addresses; list all VMs.
    used: Set[str] = set(_pci_reclone_hold)
    try:
        vmids = await pve_cmds.list_all_vmids()
    except Exception:  # noqa: BLE001
        return used
    # Add every hostpciN address from each VM's config.
    for vid in vmids:
        try:
            cfg = await pve_cmds.qm_config(vid)
        except Exception:  # noqa: BLE001
            continue
        for k, v in (cfg or {}).items():
            if str(k).startswith("hostpci"):
                addr = str(v).split(",")[0].strip()
                if addr:
                    used.add(_pci_short(addr))
    return used


async def _free_pci_controllers(agent, pci_vidpids) -> List[tuple]:
    """Present T1/T3 controllers NOT yet passed through to any VM.

    Returns ``[(full_domain_addr, vidpid)]`` — the addr in the form
    ``qm set -hostpciN`` expects. Empty when none configured/present."""
    # Only needed here.
    from . import pve_cmds
    # Present controllers matching the list.
    present = await pve_cmds.list_host_pci_by_vidpid(pci_vidpids)  # {addr: vidpid}
    if not present:
        return []
    # Drop the ones already in use.
    used = await _pci_addrs_in_use(agent)
    return [(addr, vp) for addr, vp in present.items() if _pci_short(addr) not in used]


async def _clone_and_provision_pci(agent, vmid: int, pci_addr: str, vidpid: str,
                                   template: int, tier: str,
                                   state: Optional[Dict[str, Any]] = None) -> bool:
    """Clone ``template`` → ``vmid`` and PCI-passthrough the whole T1/T3 controller
    at ``pci_addr`` (the sim dongle plugged into it comes with the card). Mirrors
    ``_clone_and_provision`` but attaches ``-hostpci0`` instead of ``-usb0`` and
    keeps NO bus assignment — a T1/T3 VM is identified by its hostpci vidpid via
    ``compute_vm_tiers`` and protected by the delete gate. It still gets the same
    post-clone finish (``finish_clone``), recorded in ``state``. NOTE: the clone-source template must be q35 + IOMMU-ready for hostpci
    to attach; validate on the host. Returns True if cloned + started."""
    # Only needed here.
    from . import pve_cmds
    # Protected VMs and the new VM's name.
    protected = _protected_vmids(agent)
    name = _vm_name(vmid) or f"sim-{vmid}-{tier}"
    # Clone, set autostart, and attach the controller.
    await pve_cmds.qm_clone(template, vmid, name, protected=protected,
                            pool=_sim_pool(agent), timeout=600)
    await pve_cmds.qm_set(vmid, "--onboot", "1", "--startup", "order=2,up=60", protected=protected)
    await pve_cmds.qm_set(vmid, "-hostpci0", f"{pci_addr},pcie=1", protected=protected)
    # Optional VLAN bridge for the NIC.
    vlan = (agent.config.get("client_simulation") or {}).get("usb_config", {}).get("vlan_nic")
    if vlan:
        await pve_cmds.qm_set(vmid, "-net0", f"virtio,bridge={vlan}", protected=protected)
    # Start it and finish setup.
    await pve_cmds.qm_start(vmid, protected=protected)
    logger.info("provision loop: %s VM %s cloned + PCI passthrough %s (%s)",
                tier.upper(), vmid, pci_addr, vidpid)
    await finish_clone(agent, vmid, name, state)
    return True


async def _provision_pci_tier(agent, tier: str, pci_vidpids, template: int,
                              start: int, end: int,
                              state: Optional[Dict[str, Any]] = None) -> int:
    """Provision one T1/T3 VM per FREE controller (the physical device count is the
    natural cap). Allocates the lowest free VMID in the guarded [start,end] block
    (above the 90000 floor, skipping PROTECTED + in-use ids). Returns the count."""
    # Only needed here.
    from . import pve_cmds
    # Nothing configured.
    if not pci_vidpids or not template:
        return 0
    # Free controllers; none means nothing to do.
    free = await _free_pci_controllers(agent, pci_vidpids)
    if not free:
        return 0
    # VMIDs we must not use.
    protected = _protected_vmids(agent)
    try:
        in_use = set(await pve_cmds.list_all_vmids())
    except Exception:  # noqa: BLE001
        in_use = set()
    in_use |= set(_pci_reclone_hold.values())
    # One VM per free controller.
    provisioned = 0
    for addr, vidpid in free:
        # Lowest free VMID in range.
        vmid = None
        for cand in range(int(start), int(end) + 1):
            if cand < _VMID_DEFAULT_START or cand in in_use or cand in protected:
                continue
            vmid = cand
            in_use.add(cand)
            break
        # Range full: stop.
        if vmid is None:
            logger.warning("provision loop: %s — no free VMID in %s-%s for controller %s",
                           tier.upper(), start, end, addr)
            break
        # Clone it.
        try:
            await _clone_and_provision_pci(agent, vmid, addr, vidpid, template, tier, state)
            provisioned += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("provision loop: %s clone failed for controller %s: %s",
                           tier.upper(), addr, e)
    return provisioned


async def _clone_and_provision(agent, vmid: int, bus: str,
                                info: Dict[str, Any], template: int,
                                image_num: int, state: Dict[str, Any]) -> None:
    """Clone a template → vmid, attach the USB dongle, start, then the shared
    post-clone finish (``finish_clone``) (bash ``clone_vm_for_usb`` 1943-2098).

    ``state`` is the caller's in-memory usb_state (shared, not reloaded from
    disk here) — a post-prov-retry entry is written straight into it rather
    than through its own load/save round trip, because the caller's `_do()`
    saves the WHOLE state object once at the end of the tick; a separate
    load+save here would get silently overwritten by that later blanket save.
    """
    # Only needed here.
    from . import pve_cmds
    await _require_local_usb(bus, agent)
    # Protected VMs and the new VM's name.
    protected = _protected_vmids(agent)
    name = _vm_name(vmid) or f"sim-{vmid}-{info.get('type', 'wireless')}"
    # Clone, set autostart, and attach the dongle.
    await pve_cmds.qm_clone(template, vmid, name, protected=protected,
                            pool=_sim_pool(agent), timeout=600)
    await pve_cmds.qm_set(vmid, "--onboot", "1", "--startup", "order=2,up=60",
                         protected=protected)
    await _require_local_usb(bus, agent)
    await pve_cmds.qm_set(vmid, "-usb0", f"host={bus}", protected=protected)
    # Optional VLAN NIC (usb_cfg.vlan_nic e.g. "vlan20") — best-effort.
    # Optional VLAN bridge for the NIC.
    vlan = (agent.config.get("client_simulation") or {}).get("usb_config", {}).get("vlan_nic")
    if vlan:
        await pve_cmds.qm_set(vmid, "-net0", f"virtio,bridge={vlan}",
                              protected=protected)
    # Start it, record the assignment, and finish setup.
    await _require_local_usb(bus, agent)
    await pve_cmds.qm_start(vmid, protected=protected)
    set_assignment(vmid, bus, image_num)
    await finish_clone(agent, vmid, name, state, bus=bus, image_num=image_num,
                       dtype=info.get("type", "wireless"))


def _usb_sim_phy(dtype: str) -> Optional[str]:
    """Translate certified USB media tags to the client's transport enum."""
    return {"wired": "ethernet", "ethernet": "ethernet",
            "wireless": "wireless"}.get(str(dtype).strip().lower())


async def _write_usb_phy_override(agent, vmid: int, dtype: str, *,
                                  cfg: Optional[Dict[str, Any]] = None,
                                  bus: Optional[str] = None) -> bool:
    """Write only a whitelisted PHY, acknowledging the guest exit status.

    Device metadata never becomes executable shell input. Compare before writing
    so periodic repair leaves an unchanged guest untouched. The file is data,
    not a sourced configuration script, on both client platforms.
    """
    from . import pve_cmds
    # Validate the media tag and refuse protected or unavailable guests.
    phy = _usb_sim_phy(dtype)
    if phy is None:
        logger.warning("USB PHY: VM %s has unsupported network media type %r; "
                       "leaving its guest configuration unchanged", vmid, dtype)
        return False
    if cfg is None:
        try:
            cfg = await pve_cmds.qm_config(vmid)
        except (pve_cmds.PveError, OSError) as exc:
            logger.warning("USB PHY: cannot read VM %s configuration: %s", vmid, exc)
            return False
    if (not cfg or str(cfg.get("template", "0")) == "1"
            or vmid in _protected_vmids(agent)):
        logger.warning("USB PHY: refusing unavailable/protected/template VM %s", vmid)
        return False
    # USB writes must still own the VM's current configured bus.
    # Ownership means the VM's configured bus plus no USB/IP export intent.
    # A temporarily unplugged dongle may retain its data-only hint for reconnect;
    # this write never attaches a device or changes a host/guest assignment.
    if bus is not None:
        if await _vm_usb_bus(vmid, cfg=cfg) != bus:
            logger.warning("USB PHY: VM %s no longer owns bus %s", vmid, bus)
            return False
        try:
            await _require_local_usb(bus, agent)
        except RuntimeError as exc:
            logger.warning("USB PHY: not updating VM %s: %s", vmid, exc)
            return False
    # Build platform-specific, atomic writes from the whitelisted enum only.
    windows = str(cfg.get("ostype", "")).startswith("win")
    if windows:
        script = (
            "$ErrorActionPreference='Stop'; "
            "$p='C:\\Scripts\\usb-phy-override.conf'; "
            f"$v='sim_phy={phy}'; "
            "if (!(Test-Path -LiteralPath $p) -or "
            "([IO.File]::ReadAllText($p) -cne ($v+\"`n\"))) { "
            "$t=$p+'.tmp'; [IO.File]::WriteAllText($t,$v+\"`n\","
            "(New-Object Text.UTF8Encoding($false))); "
            "Move-Item -LiteralPath $t -Destination $p -Force }; exit 0"
        )
    else:
        script = (
            "p=/usr/local/scripts/usb-phy-override.conf; "
            f"v='sim_phy={phy}'; "
            'cmp -s "$p" <(printf "%s\\n" "$v") || { '
            'umask 022; t="$p.tmp.$$"; '
            'printf "%s\\n" "$v" > "$t" && chmod 0644 "$t" && mv -f "$t" "$p"; }'
        )
    # Only the acknowledged guest exit status confirms the file was applied.
    kwargs = {"powershell": True} if windows else {}
    try:
        ok = await pve_cmds.qm_guest_exec_shell(
            vmid, script, exec_timeout=60, outer_timeout=90,
            protected=_protected_vmids(agent), **kwargs)
    except (pve_cmds.PveError, OSError) as exc:
        logger.warning("USB PHY: guest write failed on VM %s: %s", vmid, exc)
        return False
    if ok is not True:
        logger.warning("USB PHY: VM %s did not confirm sim_phy=%s (result=%r)",
                       vmid, phy, ok)
    return ok is True


async def _reconcile_usb_phy_overrides(agent, state: Dict[str, Any],
                                       present: Dict[str, Any]) -> None:
    """Repair assigned guests at the existing health floor with bounded QGA work."""
    types = _certified_types(agent)
    sem = asyncio.Semaphore(2)

    async def repair(bus: str, vmid: int, dtype: str) -> None:
        """Check current ownership immediately before an acknowledged hint write."""
        async with sem:
            await _write_usb_phy_override(agent, vmid, dtype, bus=bus)

    jobs = []
    for bus, vmid in sorted(state.get("bus_to_vmid", {}).items()):
        info = present.get(bus)
        if not info or state.get("vmid_to_bus", {}).get(str(vmid)) != bus:
            continue
        dtype = types.get(str(info.get("vidpid", "")).lower())
        if _usb_sim_phy(dtype or "") is not None:
            jobs.append(repair(bus, int(vmid), dtype))
    await asyncio.gather(*jobs)


async def finish_clone(agent, vmid: int, name: str,
                       state: Optional[Dict[str, Any]], *,
                       bus: Optional[str] = None, image_num: int = 1,
                       dtype: str = "") -> bool:
    """Post-clone steps shared by EVERY clone path — USB auto-provision, T1/T3
    PCI auto-provision and reclone — so a VM comes up the same way however it
    was cloned (bash ``clone_vm_for_usb`` 1999-2098):

      1. queue the +15-min settle reboot (``post_prov_reboot``);
      2. wait for the guest agent (40 x 10s ping + 5s sleep, ~10 min);
      3. stamp the hostname (3 tries) and, for a USB dongle, ``sim_phy``;
      4. let the guest settle ``_FIRST_REBOOT_SETTLE_S`` from agent-up, then
         reboot it so the hostname/sim_phy take effect;
      5. once it is back, run ``update.sh``. If it doesn't come back within
         5 min, queue it for the post-prov retry (check every 10 min,
         reclone after 1h).

    Two reboots on purpose: #4 applies the first-boot bits; the +15-min one
    restarts the box after it has pulled its engine config.

    ``state`` is the caller's in-memory usb_state, which the caller saves (a
    separate load+save here would be overwritten by that later save). Pass None
    when there is no such caller (reclone) and the queues are saved here.
    ``bus`` is None for a T1/T3 (PCI) VM. Returns True only if the guest came
    back from the reboot and any required USB PHY hint was acknowledged."""
    # Only needed here.
    from . import pve_cmds
    protected = _protected_vmids(agent)
    # Stamped first: guest_watchdog treats the VM as freshly cloned (not hung)
    # from this stamp on.
    # Queue the settle reboot.
    st = load_usb_state() if state is None else state
    stamp_post_prov_reboot(st, vmid, bus, image_num)
    if state is None:
        save_usb_state(st)
    # A reclone keeps its "Recloning" badge (short TTL) live through the waits.
    # Whether this is a reclone (to keep its badge alive).
    recloning = int(vmid) in _recloning

    def _keepalive() -> None:
        """Refresh the "recloning" mark during long waits."""
        # Only for reclones.
        if recloning:
            mark_recloning(vmid)

    # Wait for the guest agent.
    agent_up_at = None
    for _ in range(40):
        _keepalive()
        if await pve_cmds.qm_agent_ping(vmid, protected=protected, timeout=10):
            agent_up_at = time.time()
            break
        await asyncio.sleep(5)
    # hostnamectl is deliberately avoided (D-Bus may be unready post-boot and
    # can hang the task) — the script writes /etc/hostname + /etc/hosts.
    # Stamp the hostname (up to 3 tries).
    host_script = _hostname_stamp_script(name)
    for _ in range(3):
        if await pve_cmds.qm_guest_exec_shell(vmid, host_script, exec_timeout=60,
                                              outer_timeout=90, protected=protected):
            break
        await asyncio.sleep(5)
    # USB dongle: tell the guest its type.
    phy_ok = not dtype
    if dtype:
        for _ in range(3):
            if await _write_usb_phy_override(agent, vmid, dtype, bus=bus):
                phy_ok = True
                break
            await asyncio.sleep(5)
    # It's no longer an orphan.
    remove_orphan_vm(vmid)

    # A freshly-cloned guest can corrupt if rebooted too soon after first boot.
    # Wait out the settle time before rebooting.
    if agent_up_at is not None:
        remaining = _FIRST_REBOOT_SETTLE_S - (time.time() - agent_up_at)
        if remaining > 0:
            logger.info(f"provision loop: VM {vmid} first-reboot settle — "
                        f"waiting {int(remaining)}s before reboot")
            await asyncio.sleep(remaining)
    _keepalive()
    # `qm guest exec ... reboot` never replies (the agent dies with the guest).
    # Reboot the guest.
    try:
        await pve_cmds.qm_guest_exec(vmid, "reboot", protected=protected)
    except Exception:  # noqa: BLE001
        pass
    # Wait up to 5 minutes for it to come back.
    came_back = False
    deadline = time.time() + 300
    while time.time() < deadline:
        await asyncio.sleep(5)
        _keepalive()
        if await pve_cmds.qm_agent_ping(vmid, protected=protected, timeout=10):
            came_back = True
            break
    # Back: run update.sh.
    if came_back:
        try:
            await pve_cmds.qm_guest_exec_shell(
                vmid, "bash /usr/local/scripts/update.sh",
                exec_timeout=300, outer_timeout=360, protected=protected)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"provision loop: update.sh failed on VM {vmid} "
                           f"(will retry on next boot): {e}")
        _keepalive()
    # Not back: queue it for retries.
    if not came_back or not phy_ok:
        now_ts = time.time()
        st = load_usb_state() if state is None else state
        st.setdefault("post_prov_retry", {})[str(vmid)] = {
            "start_ts": now_ts, "last_ts": now_ts, "bus": bus,
            "image_num": image_num, "device_type": dtype}
        if state is None:
            save_usb_state(st)
        logger.warning("provision loop: VM %s needs post-prov retry "
                       "(guest_back=%s, USB_PHY_confirmed=%s)",
                       vmid, came_back, phy_ok)
    return came_back and phy_ok


async def _run_post_prov_retry_queue(agent, state: Dict[str, Any]) -> bool:
    """Retry VMs whose post-clone reboot didn't come back in time (bash
    ``_run_post_prov_retry_queue``, proxmox-agent.sh:2188-2272). Every 10
    minutes: ping the guest again; if it responds, run update.sh and clear
    the retry entry; past 1 hour unresponsive, destroy the VM so the normal
    provisioning pass reclones it fresh. Returns True if ``state`` was
    mutated (caller should persist it)."""
    # Nothing queued.
    retry = state.get("post_prov_retry") or {}
    if not retry:
        return False
    # Local imports.
    from . import cs_sim, pve_cmds  # local: pve_cmds is imported per-function
    # Protected VMs, time, and whether state changed.
    protected = _protected_vmids(agent)
    now = time.time()
    mutated = False
    # Check each entry.
    for vmid_s, entry in list(retry.items()):
        vmid = int(vmid_s)
        # Retry every 10 minutes.
        if now - float(entry.get("last_ts", 0)) < 600:
            continue
        # Drop entries whose bus no longer matches.
        bus = entry.get("bus")
        if state["vmid_to_bus"].get(vmid_s) != bus:
            logger.info(f"post-prov retry: VM {vmid} bus mismatch (stale entry) — dropping")
            retry.pop(vmid_s, None)
            mutated = True
            continue
        # Drop entries whose VM is gone.
        cfg = await pve_cmds.qm_config(vmid)
        if not cfg:
            logger.info(f"post-prov retry: VM {vmid} no longer exists — dropping retry entry")
            retry.pop(vmid_s, None)
            mutated = True
            continue
        # Time since cloning; ping the guest.
        elapsed = now - float(entry.get("start_ts", now))
        responded = await pve_cmds.qm_agent_ping(vmid, protected=protected, timeout=10)
        # Responded: run update.sh and drop the entry.
        if responded:
            dtype = entry.get("device_type")
            if dtype and not await _write_usb_phy_override(
                    agent, vmid, dtype, cfg=cfg, bus=bus):
                # A healthy VM with a failed write must never enter the
                # unresponsive-guest destruction branch.
                entry["last_ts"] = now
                mutated = True
                continue
            logger.info(f"post-prov retry: VM {vmid} guest agent responded after "
                       f"{int(elapsed)}s — running update.sh")
            try:
                await pve_cmds.qm_guest_exec_shell(
                    vmid, "bash /usr/local/scripts/update.sh",
                    exec_timeout=300, outer_timeout=360, protected=protected)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"post-prov retry: update.sh failed on VM {vmid}: {e}")
            retry.pop(vmid_s, None)
            mutated = True
        # Over an hour: destroy the VM so it is recloned.
        elif elapsed > 3600:
            logger.warning(f"post-prov retry: VM {vmid} unresponsive for >1h — "
                           "destroying; provision loop will reclone")
            retry.pop(vmid_s, None)
            mutated = True
            try:
                await cs_sim.destroy_vm(agent, vmid, bus=bus, protected=protected)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"post-prov retry: destroy of {vmid} failed: {e}")
            # destroy_vm persists its own clear_assignment write independently;
            # mirror it into OUR in-memory state too so the caller's very next
            # save_usb_state(state) call doesn't stomp that write with a stale
            # copy that still shows this vmid assigned (same pattern as the
            # out-of-range batch-migration teardown above).
            state["bus_to_vmid"].pop(bus, None)
            state["vmid_to_bus"].pop(vmid_s, None)
            state["vmid_to_image"].pop(vmid_s, None)
            state["missing_since"].pop(bus, None)
            state.get("vidpid_by_bus", {}).pop(bus, None)
        # Otherwise try again later.
        else:
            entry["last_ts"] = now
            mutated = True
    return mutated


async def _run_post_prov_reboot_queue(agent, state: Dict[str, Any]) -> bool:
    """Post-clone settle reboot sweep. Every clone (first-clone AND reclone)
    stamps a ``post_prov_reboot[vmid] = {cloned_at, reboot_at, bus, image_num}``
    entry in ``usb_state.json`` (via ``usb_state_store.set_assignment``, the
    shared choke point both clone paths hit). This sweep, run at the top of
    every provision-loop tick alongside ``_run_post_prov_retry_queue``, fires
    a graceful QGA reboot once ``now >= reboot_at`` (default 15 min after the
    clone completed), then pops the entry — so a freshly-cloned box gets a
    clean restart after its settle/update window. Survives an agent restart
    because it lives in ``usb_state.json``. Returns True if ``state`` was
    mutated (caller should persist it)."""
    # Nothing queued.
    q = state.get("post_prov_reboot") or {}
    if not q:
        return False
    # Local import.
    from . import pve_cmds  # local: pve_cmds is imported per-function
    # Protected VMs, time, and whether state changed.
    protected = _protected_vmids(agent)
    now = time.time()
    mutated = False
    # Check each entry; skip ones not yet due.
    for vmid_s, entry in list(q.items()):
        vmid = int(vmid_s)
        if now < float(entry.get("reboot_at", 0)):
            continue
        bus = entry.get("bus")
        # Stale entry — the VM was reassigned to a different bus (reclone onto
        # a new dongle would overwrite its entry via set_assignment, but a
        # partial clear could strand one). Drop without rebooting.
        # Drop entries whose bus no longer matches.
        if state["vmid_to_bus"].get(vmid_s) != bus:
            logger.info(f"post-prov reboot: VM {vmid} bus mismatch (stale entry) — dropping")
            q.pop(vmid_s, None)
            mutated = True
            continue
        # Drop entries whose VM is gone.
        cfg = await pve_cmds.qm_config(vmid)
        if not cfg:
            logger.info(f"post-prov reboot: VM {vmid} no longer exists — dropping reboot entry")
            q.pop(vmid_s, None)
            mutated = True
            continue
        # Due — fire a graceful QGA reboot (matches the immediate post-clone
        # reboot idiom at _clone_and_provision: lets in-flight updates flush).
        # qm_guest_exec is fire-and-forget on reboot — the guest agent dies —
        # so swallow the channel-died error; the reboot was already issued.
        # Fall back to a hardware qm reset (vm_action_any) if QGA won't take it.
        # Reboot through the guest agent, falling back to a Proxmox reboot.
        try:
            await pve_cmds.qm_guest_exec(vmid, "reboot", protected=protected)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"post-prov reboot: QGA reboot failed for VM {vmid}: {e}; "
                            "falling back to qm reset")
            try:
                await pve_cmds.vm_action_any(vmid, "reboot")
            except Exception as e2:  # noqa: BLE001
                logger.warning(f"post-prov reboot: qm reset fallback also failed "
                               f"for VM {vmid}: {e2}")
        # Log it and drop the entry.
        logger.info(f"post-prov reboot: VM {vmid} rebooted "
                    f"{int(now - float(entry.get('cloned_at', now)))}s after clone")
        q.pop(vmid_s, None)
        mutated = True
    return mutated


def _protected_vmids(agent) -> Set[int]:
    """VMIDs that must never be touched, from the cs config."""
    # Resolve them with the guard helper.
    from .cs_guard import resolve_protected_vmids
    return resolve_protected_vmids(agent.config.get("client_simulation"))


async def _is_runnable_template(vmid: int) -> bool:
    """True if ``vmid`` exists and is marked as a Proxmox template (bash
    vmid_is_runnable_template: ``qm status`` succeeds + ``template: 1`` in
    config). ``qm_config`` already returns ``{}`` for a nonexistent vmid, so
    a missing/deleted template id falls straight through to False."""
    # Local import.
    from . import pve_cmds  # local: pve_cmds is imported per-function
    # Template flag from the config.
    cfg = await pve_cmds.qm_config(vmid)
    return cfg.get("template") == "1"


def _normalize_image_pcts(images: list) -> None:
    """Coerce each image's ``pct`` to 0-100. Images with a missing/invalid pct
    split the remaining share evenly; if NOTHING is set, split 100 evenly. Keeps
    the weighted-fill selection sane regardless of what the UI/config sent."""
    # Nothing to do.
    if not images:
        return
    # Clamp valid values; collect the ones without a value.
    unassigned = []
    assigned = 0
    for im in images:
        try:
            im["pct"] = max(0, min(100, int(im.get("pct"))))
            assigned += im["pct"]
        except (TypeError, ValueError):
            im["pct"] = None
            unassigned.append(im)
    # Split the leftover share among those without a value.
    if unassigned:
        rem = max(0, 100 - assigned)
        share = rem // len(unassigned)
        for im in unassigned:
            im["pct"] = share
        unassigned[-1]["pct"] += rem - share * len(unassigned)
    # All zero: split 100 evenly.
    if sum(im["pct"] for im in images) == 0:
        share = 100 // len(images)
        for im in images:
            im["pct"] = share
        images[-1]["pct"] += 100 - share * len(images)


async def _resolve_images(usb_cfg: Dict[str, Any], legacy_img1: Any = None,
                          legacy_img2: Any = None, legacy_img1_pct: int = 50) -> list:
    """Resolve the configured clone-source images into an ordered list of
    ``{"num": i, "template": <vmid>, "pct": <int>}``.

    Generic shape: ``image_count`` + ``image{i}_template_id`` + ``image{i}_pct``
    (i = 1..count). Legacy fallback (image_count absent/<=0): the already-resolved
    ``image1``/``image2`` + ``image1_pct`` pair (image2 gets the remaining %).
    Images whose template can't be resolved are dropped; pcts are normalized to
    sum ~100 so the fleet fills to the intended proportions."""
    # Number of images configured.
    try:
        count = int(usb_cfg.get("image_count") or 0)
    except (TypeError, ValueError):
        count = 0
    # Build the list of images with a resolved template.
    images: list = []
    # Generic form: image1..imageN.
    if count > 0:
        for i in range(1, count + 1):
            t = await _resolve_template_vmid(usb_cfg.get(f"image{i}_template_id"))
            if not t:
                continue
            images.append({"num": i, "template": int(t), "pct": usb_cfg.get(f"image{i}_pct")})
    # Legacy form: two images.
    else:
        if legacy_img1:
            images.append({"num": 1, "template": int(legacy_img1), "pct": legacy_img1_pct})
        if legacy_img2:
            images.append({"num": 2, "template": int(legacy_img2), "pct": None})
    # Normalise the shares.
    _normalize_image_pcts(images)
    return images


async def _resolve_template_vmid(configured: Any) -> Optional[int]:
    """Resolve the configured clone-source — accepts EITHER a vmid (numeric) OR
    a template NAME (text). Returns the resolved vmid, or None when nothing is
    configured (callers' existing "no template configured" gates still apply)
    or when a NAME can't be resolved to exactly one vmid.

    Numeric entry (``100``, ``101``): the original behavior — use the vmid
    directly if it exists (template-flagged or NOT; ``qm clone`` clones a plain
    stopped VM just as well), else fall back to the lowest-numbered
    ``template: 1`` VM on the cluster (bash resolve_template_vmid,
    proxmox-agent.sh:933-944). A missing numeric id is recoverable, so the
    fallback is appropriate.

    Name entry (text with chars+digits, e.g. ``debian-12-template``): look up
    the vmid whose NAME matches exactly, scoped to THIS node. On a cluster every
    node carries its OWN same-named template at a different vmid, so the match is
    filtered to the local node (``/cluster/resources`` node ownership) — the
    clone runs locally, so the local copy is the only valid source.
      * exactly one match on this node  → that vmid.
      * no match on this node           → log an error + return None (NO silent
        fallback — a name typo/cross-node-only template shouldn't clone from the
        wrong image).
      * multiple matches on this SAME node → log an error + return None (a real
        local duplicate; refuse to pick rather than clone from the wrong source).
        The operator must make the name unique (rename one VM) or use the VMID."""
    # Local import.
    from . import pve_cmds  # local: pve_cmds is imported per-function
    # Nothing configured.
    raw = str(configured).strip() if configured is not None else ""
    if not raw:
        return None
    # ── numeric → vmid lookup (original path) ─────────────────────────────
    # Numeric: use it if it exists, else the lowest template on the cluster.
    if raw.lstrip("-").isdigit():
        cvid = int(raw)
        # Exists as any VM (qm_config returns {} only for a nonexistent vmid) →
        # use it directly, template-flagged or not.
        if await pve_cmds.qm_config(cvid):
            return cvid
        logger.warning(f"provision loop: configured clone-source vmid {cvid} does "
                       "not exist on this host — searching the cluster for a "
                       "template to fall back to")
        for vid in sorted(await pve_cmds.list_qemu_vmids()):
            if vid != cvid and await _is_runnable_template(vid):
                logger.warning(f"provision loop: falling back to template vmid {vid}")
                return vid
        logger.error(f"provision loop: clone-source vmid {cvid} does not exist and "
                    "no template was found on the cluster — clones will fail")
        return None
    # ── non-numeric → resolve by NAME, scoped to the LOCAL node ───────────
    # On a cluster, /cluster/resources sees every node's copy of the same-named
    # template; the clone is local, so only THIS node's copy is a valid source.
    # Name: look for an exact match on this node.
    local_node = await pve_cmds.local_node_name()
    cluster_vms = await pve_cmds.list_qemu_vms_cluster()
    local_matches = [vid for vid, name, node in cluster_vms
                     if name == raw and node == local_node]
    # Exactly one: use it.
    if len(local_matches) == 1:
        return local_matches[0]
    # None here: explain where it is, if anywhere.
    if not local_matches:
        # Distinguish "nowhere" from "only on other nodes" for an actionable log.
        other_nodes = sorted({node for vid, name, node in cluster_vms if name == raw})
        if other_nodes:
            logger.warning(f"provision loop: clone-source template {raw!r} is not on "
                        f"this node ({local_node}) — it exists on {other_nodes}. A "
                        f"clone runs locally; put a copy named {raw!r} on this node "
                        "or use the VMID. Clones will fail.")
        else:
            logger.warning(f"provision loop: configured clone-source template name "
                        f"{raw!r} not found on this node ({local_node}) — clones "
                        "will fail (check the VM name / use the VMID instead)")
        return None
    # Several matches: refuse to pick.
    logger.warning(f"provision loop: configured clone-source template name "
                f"{raw!r} matches multiple vmids {sorted(local_matches)} on this "
                f"node ({local_node}) — refusing to pick; clones will fail (make "
                "the template name unique or use the VMID)")
    return None


async def _reclaim_zombie_vmid(agent, vid: int) -> bool:
    """Force-destroy a leftover VM config at ``vid`` that Proxmox still has
    but our own state no longer tracks — almost always a zombie left behind
    by a prior failed clone/destroy (bash clone_vm_for_usb's pre-clone
    zombie cleanup, proxmox-agent.sh:1900-1949). Returns True if ``vid`` is
    now free to clone into; False to leave it alone and try the next vmid
    (mirrors bash giving up on this one vmid, not the whole dongle)."""
    # Only needed here.
    from . import cs_sim
    # Try to destroy it.
    try:
        r = await cs_sim.destroy_vm(agent, vid)
    except Exception as e:  # noqa: BLE001 — GuardError or a pve_cmds failure
        logger.warning(f"provision loop: zombie reclaim of {vid} failed: {e}")
        return False
    # Success frees the VMID.
    if r.get("ok"):
        logger.warning(f"provision loop: reclaimed zombie VMID {vid} "
                       "(existed in Proxmox with no tracked assignment)")
        return True
    logger.warning(f"provision loop: could not destroy zombie VMID {vid} — skipping")
    return False
"""pxmx Proxmox host agent — ``ProxmoxAgent``.

Runs **on** a Proxmox node and is the only component with ``qm``/``pct``
clone/destroy access, so all VM-mutating work happens here. It connects (over
WS, via the pxmx spoke/control plane — ``wss://<spoke>:443/ws/agent`` standalone
default; ``ws://127.0.0.1:8443`` loopback via the hub ``/ws/agent`` byte-proxy;
``ws://:8766`` legacy no-cert fallback) and:

- Emits the cs telemetry body (``_cs_telemetry_body``) shaped to mirror the
  legacy cs bash agent's telemetry, consumed by the cs spoke's
  ``ProxmoxDeploy.ingest_telemetry`` — node summary, enriched VMs, versions,
  VMID range, vm-set/template-lock/provision-halt flags, USB state from
  ``usb_provision.cs_usb_telemetry``, plus ``provision_halt`` and ``prov_run``.
- Relays cs events upstream and runs the USB auto-provisioning brain
  (``_usb_provision_loop`` → ``usb_provision.run_provision_loop``) — this is
  the single brain in the LM topology (the cs spoke is relay-only).
- Dispatches cs commands (fast + long ops) and runs the watchdogs.

Provenance: Phase D1/G port of the legacy ``cs/proxmox/proxmox-agent.sh`` bash
agent (retired in Phase G). Audience: pxmx developers; see the repo
``ARCHITECTURE.md`` for topology and ``README.md`` for operators.
"""

# ── Dependency self-heal (must run BEFORE the third-party imports below) ──────
# A skewed auto-update / partial install can leave the venv missing a declared
# dep (e.g. psutil — the generic-agent crash-loop root cause) → hard crash at
# `import psutil` below, crash-looping the agent under Restart=always. dep_guard
# is stdlib-only (vendored as a sibling so it imports with no third-party deps
# and no lm-core dependency — keep in sync with lm/core/src/dep_guard.py); it
# parses agent/requirements.txt, find_spec-checks each top-level package, and
# runs `pip install -r` in this venv if any are missing. LM_DEP_GUARD_DISABLE=1
# opts out.
from .dep_guard import ensure_requirements as _ensure_requirements
import os as _os
_req = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))),
                     "requirements.txt")
_ensure_requirements(_req)
# Clean up the temporary names so they don't leak into the module.
del _os, _ensure_requirements, _req

# Standard library and third-party imports.
import asyncio
import base64
import collections
import hashlib
import json
import re
import ssl
import uuid
import time
import importlib
import logging
import psutil
import argparse
import os
import socket
import sys
import tempfile
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit
# Signing helpers and the agent's own modules.
from .security_utils import MessageSigner, encode_frame, split_frame
from . import cs_commands
from .hw_identity import collect_hw_identity
from . import host_tuning
from . import cs_sim
from . import watchdogs
from . import usb_provision
from . import remote_usb
from . import usb_diagnostics
from . import guest_watchdog
from . import pve_cmds
from . import cs_guard
from . import managed_crontab
from . import console_relay
from . import template_ops
from . import vm_inventory

class _AuthError(Exception):
    """Raised when the spoke rejects our credentials (wrong secret)."""

class WebSocketLogHandler(logging.Handler):
    """Relays agent log records (INFO+, own loggers only) to the hub via
    AGENT_LOG — so Setup → Agent Logs shows them AND the AppBuilder module can
    read agent errors without anyone touching the box's CLI. This is a hard
    requirement: once the agent is connected, the hub must see its logs.

    Installed ONCE for the agent's lifetime (not per-connection). While the
    socket is down (startup, between reconnects) records are buffered in a
    bounded ring and flushed on the next connect, so nothing logged during a
    gap is lost — the previous per-connection add/remove dropped every record
    outside an active connection (startup + disconnect windows)."""

    # Only relay records from loggers whose names start with these prefixes.
    # HubDiscovery is included so the agent's same-box-vs-remote / ws-vs-wss
    # decision (the key TLS troubleshooting fact) reaches the hub via AGENT_LOG,
    # not just the local pxmx-agent.log.
    _RELAY_PREFIXES = ("PxmxAgent", "ProxmoxAgent", "HubDiscovery")

    def __init__(self, agent, buffer_size: int = 1000):
        """Set the relay level to INFO and create the bounded buffer for records logged while
        disconnected.
        """
        # Relay INFO and above only.
        super().__init__(level=logging.INFO)
        # Keep the agent (for its socket) and a bounded buffer.
        self.agent = agent
        self._buffer: "collections.deque" = collections.deque(maxlen=buffer_size)

    def emit(self, record):
        """Relay one log record to the hub, or buffer it while disconnected."""
        # Ignore records from other libraries.
        if not record.name.startswith(self._RELAY_PREFIXES):
            return
        # Format the record; a formatting failure is reported the standard way.
        try:
            item = (self.format(record), record.levelname)
        except Exception:
            self.handleError(record)
            return
        # Connected → send now; disconnected (or no running loop yet) → buffer
        # for flush on the next connect so the hub still receives it.
        if self.agent.websocket is not None:
            if not self._dispatch(item):
                self._buffer.append(item)
        else:
            self._buffer.append(item)

    def _dispatch(self, item) -> bool:
        """Schedule a send on the running loop. Returns False (caller buffers)
        when there is no running loop."""
        try:
            # Need a running event loop to schedule the send.
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        # Send in the background.
        loop.create_task(self.agent.send_log(item[0], item[1]))
        return True

    def flush_buffered(self) -> None:
        """Drain buffered records after a (re)connect. Called from the async
        connect flow (running loop present). Best-effort: send_log itself never
        raises, so a still-flaky socket just re-drops rather than blocking."""
        # Send each buffered record in order.
        while self._buffer:
            self._dispatch(self._buffer.popleft())

def get_log_path():
    """Resolve the agent log file path.

    Logs under ``/var/log/lm`` alongside the hub + spokes (the pxmx installer
    creates /var/log/lm and chowns it so the systemd service can write here).
    Falls back to a local ``logs/`` dir if that path isn't writable (e.g. run
    by hand as an unprivileged user without the install step).
    """
    # Use the shared log path if we can write to it.
    primary = "/var/log/lm/pxmx-agent.log"
    try:
        with open(primary, "a") as f:
            pass
        return primary
    # Otherwise log under ./logs.
    except Exception:
        local_dir = os.path.join(os.getcwd(), "logs")
        os.makedirs(local_dir, exist_ok=True)
        return os.path.join(local_dir, "pxmx-agent.log")

# Use the shared logging setup if available, else a simple fallback.
try:
    from logging_setup import configure_logging, set_log_level
except ImportError:
    try:
        from core.src.logging_setup import configure_logging, set_log_level
    except ImportError:
        import logging as _logging
        _FMT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        _DFMT = '%Y-%m-%d %H:%M:%S'
        def configure_logging(default_level=_logging.INFO, *, log_file=None, **_):
            """
            Fallback logging setup: basicConfig with the standard format, to a file and the console
            if given.
            """
            # File plus console handlers when a log file is given.
            handlers = ([_logging.FileHandler(log_file), _logging.StreamHandler()]
                        if log_file else None)
            _logging.basicConfig(level=default_level, force=True,
                                 format=_FMT, datefmt=_DFMT, handlers=handlers)
        def set_log_level(enabled):
            """Fallback: switch every logger between DEBUG and INFO and return the level used."""
            # Apply the level to the root logger and every named logger.
            level = _logging.DEBUG if enabled else _logging.INFO
            _logging.getLogger().setLevel(level)
            for _n in list(_logging.root.manager.loggerDict):
                _logging.getLogger(_n).setLevel(level)
            return level
# Set up logging to the chosen file.
_log_path = get_log_path()
configure_logging(log_file=_log_path)
# When writing to the canonical /var/log/lm file, the systemd unit captures
# stderr into the SAME file (StandardError=append:/var/log/lm/pxmx-agent.log).
# configure_logging attaches a stderr StreamHandler alongside the FileHandler,
# which would write every record twice into that one file. Drop the stderr
# StreamHandler in that case so each record lands once (the FileHandler writes
# it; raw interpreter tracebacks still reach the file via systemd's stderr
# capture). Keep the StreamHandler for the local fallback path so a manual run
# still shows on the console.
if _log_path == "/var/log/lm/pxmx-agent.log":
    for _h in list(logging.getLogger().handlers):
        if isinstance(_h, logging.StreamHandler) and not isinstance(_h, logging.FileHandler):
            logging.getLogger().removeHandler(_h)
# This module's logger.
logger = logging.getLogger("PxmxAgent")


# Commands whose handler can run long enough to blow the spoke's send_to_agent
# timeout (and the hub's request_response) on a big cluster. While one of these
# runs, the agent emits AGENT_PROGRESS keepalives so the upstream deadlines are
# extended instead of the request being killed. Fast commands finish before the
# first keepalive interval and never emit a frame.
# Commands that send keepalive progress frames while running.
_KEEPALIVE_CMDS = frozenset({
    "GET_VM_LIST", "GET_NODE_STATS", "GET_SYSTEM_STATS", "RUN_COMMAND",
    "PXMX_NODE_MAINTENANCE", "PXMX_NODE_REBOOT",
})
# 50 MB circular-log cap for the standalone Proxmox agent. This box runs OFF the
# hub (no lm/core on path), so it uses the inline configure_logging fallback
# above and does NOT inherit core's log-cap watchdog — replicate it here so
# /var/log/lm/pxmx-agent.log can't grow unbounded and fill the Proxmox host.
# Truncate-in-place (open(path,"w")) at the cap: both the FileHandler fd and
# systemd's StandardError=append: fd resume at offset 0 after the truncate, so
# the file stays a single circular file with NO backups to maintain. Daemon
# thread, best-effort (never crashes the agent). LM_LOG_MAX_BYTES=0 disables.
def _start_pxmx_log_cap_watchdog(log_file, interval=30.0):
    """Start a daemon thread that truncates any .log file in the log directory once it exceeds
    LM_LOG_MAX_BYTES (default 50 MB; 0 disables).
    """
    # Only needed here.
    import threading
    # Size limit from the environment, default 50 MB.
    try:
        max_bytes = int((os.environ.get("LM_LOG_MAX_BYTES") or "").strip())
    except (TypeError, ValueError):
        max_bytes = 50 * 1024 * 1024
    # Zero or negative disables the watchdog.
    if max_bytes <= 0:
        return
    # Directory whose .log files are capped.
    log_dir = os.path.dirname(log_file) or "/var/log/lm"

    def _loop():
        """Every ``interval`` seconds, truncate any oversized .log file in the directory."""
        # Run forever in the background thread.
        while True:
            try:
                # Check each .log file.
                for _name in os.listdir(log_dir):
                    if not _name.endswith(".log"):
                        continue
                    _p = os.path.join(log_dir, _name)
                    try:
                        # Truncate it in place if it's over the limit.
                        if os.path.isfile(_p) and os.path.getsize(_p) > max_bytes:
                            with open(_p, "w"):
                                pass  # O_TRUNC in place — same inode, no backups
                    except Exception:
                        pass
            except Exception:
                pass
            # Wait before checking again.
            time.sleep(interval)

    # Start the watchdog thread.
    threading.Thread(target=_loop, name="pxmx-log-cap-watchdog",
                     daemon=True).start()


# Start the log size watchdog now.
_start_pxmx_log_cap_watchdog(_log_path)


# Per-agent update-recovery state dir. Separate from the hub's /var/lib/lm/state
# and the spokes' /var/lib/lm/<spoke_id>/ so a co-located box never collides.
# The external health-gate watchdog (lm-component-update-restart) reads the
# pending manifest + healthy marker here and rolls back a failed self-update.
# Update-recovery state directory.
AGENT_STATE_DIR = os.environ.get("LM_PXMX_STATE_DIR", "/var/lib/pxmx/update-state")

# Last hub-pushed agent config, persisted so a self-update restart (or any
# restart) re-enters client-simulation mode from last-known config instead of
# sitting idle until the hub happens to re-push UPDATE_CONFIG — which, on a
# co-located/loaded box, can be lost in the spoke's request backlog and leave
# auto-provisioning silently off. Root-only (same dir as usb_state.json).
# Where the last config pushed by the spoke is saved.
AGENT_CONFIG_FILE = os.environ.get(
    "LM_PXMX_CONFIG_FILE", "/var/lib/pxmx/agent_config.json")

# Defaults used to complete a pinned spoke URL.
_AGENT_WS_PATH = "/ws/agent"
_AGENT_DEFAULT_SCHEME = "wss"
_AGENT_DEFAULT_PORT = "443"
# Max time the per-VM tier probe may take before the telemetry loop ships the
# frame anyway (with last-known tiers). Normal is ~4s; this only trips when a
# mass delete/clone makes the per-VM passthrough probes block on locked VMs.
_TIERS_DEADLINE_S = float(os.environ.get("LM_PXMX_TIERS_DEADLINE_S", "8") or 8)
# Deadlines for the two REMAINING unbounded awaits in the telemetry hot loop.
# collect and compute_vm_tiers were bounded after earlier stalls, but
# cs_pci_telemetry (shells out to lspci per device) and the CS_TELEMETRY send
# were not — so on a host busy provisioning/deleting the loop could sit in one of
# them for tens of seconds. The loop had already CHOSEN the 3s active cadence;
# the delay was the body, not the sleep, which is why the UI showed a 45s-old
# frame while the agent reported interval_s=3s.
_PCI_DEADLINE_S = float(os.environ.get("LM_PXMX_PCI_DEADLINE_S", "8") or 8)
_CS_SEND_DEADLINE_S = float(os.environ.get("LM_PXMX_CS_SEND_DEADLINE_S", "10") or 10)
# Missing-dongle diagnostics shell out to journalctl + uhubctl, so they get the
# same bounded treatment as the PCI scan. Purely informational — a timeout ships
# the last-known snapshot rather than holding up the VM data the operator waits
# on. Runs on a slow cadence (see _USB_DIAG_INTERVAL_S): the kernel-log window is
# a day wide, so re-scanning it every telemetry tick is pure waste.
_USB_DIAG_DEADLINE_S = float(os.environ.get("LM_PXMX_USB_DIAG_DEADLINE_S", "20") or 20)
_USB_DIAG_INTERVAL_S = float(os.environ.get("LM_PXMX_USB_DIAG_INTERVAL_S", "300") or 300)
# Ceiling on the 3s "provisioning is active" telemetry cadence. A burst that
# runs longer than this is not a burst -- it is something stuck (classically a
# failing USB controller looping reclone-on-detach), and 20 ticks/min of
# synchronous sysfs walking neither fixes it nor observes anything new.
_FAST_CADENCE_MAX_S = float(os.environ.get("LM_PXMX_FAST_CADENCE_MAX_S", "600") or 600)
_FAST_CADENCE_BACKOFF_S = float(os.environ.get("LM_PXMX_FAST_CADENCE_BACKOFF_S", "15") or 15)
# Guest-agent watchdog sweep. Generous vs the others because a hard recovery
# waits up to STOP_WAIT_S for a VM to stop, and several may need it in one pass.
_GUEST_WD_DEADLINE_S = float(os.environ.get("LM_PXMX_GUEST_WD_DEADLINE_S", "180") or 180)
# Overall watchdog on the metrics+vms+nodes collect. Even with per-call deadlines
# inside get_vm_list/get_node_stats, a mass op — or a lock held by a stuck
# delete/clone that the collect blocks on — can wedge the whole telemetry tick for
# minutes (the frozen "tick #N" the operator saw: no fresh frame leaves the agent,
# so every downstream cache keeps serving the last one). Hard-bound it so the loop
# ALWAYS advances; on timeout reuse the last-known snapshot for one tick and retry.
_COLLECT_DEADLINE_S = float(os.environ.get("LM_PXMX_COLLECT_DEADLINE_S", "25") or 25)


def _normalize_spoke_url(url: Optional[str]) -> Optional[str]:
    """Fill in a pinned ``spoke_url``'s scheme/port/path with sane defaults.

    ``websockets.connect()`` dials whatever URL it's given verbatim — no
    rewriting. Auto-discovery (``discovery.discover_hub_url``) already builds a
    fully-formed ``wss://host:443/ws/agent`` URL itself, but a manually-pinned
    ``--spoke-url``/``SPOKE_URL`` is often given as just a bare host or
    ``host:port`` (missing scheme and/or the ``/ws/agent`` path). Rather than
    connect to the wrong thing and fail with a cryptic
    ``1008 policy violation: unexpected path`` (or a bare-TCP scheme error),
    default each missing piece: scheme -> ``wss``, port -> ``443``,
    path -> ``/ws/agent``. Fixing it up front means it's simply never wrong to
    begin with, instead of retrying reactively after a connection failure.
    Idempotent: an already-fully-specified URL passes through unchanged;
    ``None``/``""``/``"auto"`` are left alone (the auto-discovery sentinel).
    """
    # Leave empty and "auto" alone.
    if not url or url == "auto":
        return url
    # Add the default scheme if missing.
    raw = url.strip()
    if "://" not in raw:
        raw = f"{_AGENT_DEFAULT_SCHEME}://{raw}"
    # Split the URL into parts.
    parts = urlsplit(raw)
    scheme = parts.scheme or _AGENT_DEFAULT_SCHEME
    netloc = parts.netloc
    # No port on the netloc (ignoring a bracketed IPv6 host's own colons) ->
    # default to 443. A bare "host" with no "://" at all lands here too, since
    # urlsplit puts everything after a missing scheme into .path, not .netloc
    # — handled above by prepending the default scheme first.
    host_part = netloc.rsplit("]", 1)[-1] if netloc else netloc
    if netloc and ":" not in host_part:
        netloc = f"{netloc}:{_AGENT_DEFAULT_PORT}"
    # Use the agent path unless the URL already ends with it.
    path = parts.path.rstrip("/")
    if not path.endswith(_AGENT_WS_PATH):
        path = _AGENT_WS_PATH
    # Rebuild the URL.
    return urlunsplit((scheme, netloc, path, "", ""))


def _deep_merge_config(base, incoming):
    """Recursively merge ``incoming`` into a copy of ``base``: nested dicts are
    merged key-by-key, every other value (scalars, lists) is replaced wholesale.

    UPDATE_CONFIG arrives from TWO sources with DIFFERENT partial payloads — the
    UI/agent-config save (``{client_simulation:{enabled,tenant_id}}``) and the
    hub CS bridge (``{client_simulation:{enabled,tenant_id,usb_config:{...}}}``).
    A blind ``self.config = data`` let each push clobber the other's keys — the
    enabled/tenant-only save wiped ``client_simulation.usb_config.vidpids`` and
    the provision loop then reported "no dongle_vidpids configured" until the
    next bridge push. Merging keeps sibling sub-trees intact; ``vidpids`` (a
    list) is still replaced whole, so removing a dongle type still takes effect.
    """
    # Non-dicts: the incoming value replaces the base.
    if not isinstance(base, dict) or not isinstance(incoming, dict):
        return incoming
    # Merge nested dicts key by key; replace everything else.
    out = dict(base)
    for k, v in incoming.items():
        if isinstance(out.get(k), dict) and isinstance(v, dict):
            out[k] = _deep_merge_config(out[k], v)
        else:
            out[k] = v
    # Return the merged copy.
    return out


def _sd_notify(state: str) -> None:
    """Best-effort systemd notification (READY=1 / WATCHDOG=1).

    Pairs with ``WatchdogSec=`` + ``NotifyAccess=main`` in the
    lm-pxmx-agent.service unit (Phase G): the heartbeat loop pings WATCHDOG=1
    every tick so systemd can detect a hung event loop. No-op when
    ``NOTIFY_SOCKET`` is unset (non-systemd / standalone runs), so it is safe
    to call unconditionally.
    """
    # Not running under systemd: nothing to do.
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    # Send the state over the notify socket; errors are ignored.
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            # Abstract-socket addresses start with '@' (Linux convention).
            sock.connect("\0" + addr[1:] if addr.startswith("@") else addr)
            sock.sendall(state.encode())
        finally:
            sock.close()
    except Exception:
        pass


def get_version():
    """Return the pxmx agent version from the VERSION file, or ``"unknown"``.

    Searches candidate paths in priority order. The self-update git checkout
    (``.pxmx_repo/VERSION``) is checked FIRST: it's a tracked file refreshed to
    the current ``.NN`` on every ``git pull``, so an agent originally installed
    BEFORE the .NN migration (whose ``install_dir/VERSION`` is a stale old-
    format copy that self-update never overwrote) still reports the current
    .NN instead of the stale value. Falls back to the install_dir copy, the
    source tree (dev), then CWD."""
    # Candidate VERSION files in priority order.
    here = os.path.dirname(os.path.abspath(__file__))
    paths = [
        os.path.join(here, "..", ".pxmx_repo", "VERSION"),  # self-update checkout — current .NN
        os.path.join(here, "..", "VERSION"),                 # install_dir/VERSION (install_agent.sh copy)
        os.path.join(here, "..", "..", "VERSION"),           # dev source tree: pxmx/VERSION
        "VERSION",                                           # CWD (last resort)
    ]
    # Return the first non-empty one.
    for p in paths:
        try:
            if os.path.exists(p):
                with open(p) as f:
                    v = f.read().strip()
                    if v:
                        return v
        except Exception:
            pass
    # None found.
    return "unknown"


def _ws_keepalive_env(name: str, default: float) -> float:
    """Env-overridable WebSocket keepalive knob (seconds) for the agent's
    ``websockets.connect`` to the spoke. Mirrors the hub/spoke legs in lm core
    (control_plane._ws_keepalive_env) so all three WS legs of a VNC console
    session agree. The websockets library default 20s/20s is too tight — a long
    synchronous agent command can block the loop past 20s and the spoke's
    ping_timeout would tear down the WS, killing every in-flight VNC console.
    Clamped to >=5s. See open_vnc_ws (pve_cmds) for the Proxmox-leg exception."""
    # Read the value, at least 5 seconds; fall back to the default on bad input.
    try:
        return max(5.0, float(os.environ.get(name, str(default))))
    except Exception:
        return default


# Version string reported to the spoke.
version = get_version()


async def os_reboot_guarded(reboot_local=None) -> Dict[str, Any]:
    """Reboot this Proxmox host only through a safety guard.

    A multi-node cluster goes through ``pve_cmds.reboot_ha_node``, which re-checks
    live that this host is a member, is in HA maintenance and has no running
    guests, and fails closed. A conclusively standalone host (one local node
    entry, no cluster) is allowed only with no drain running, failed or aborted
    and no guest running. Any other or unreadable topology is refused.
    ``reboot_local`` is the callback, called only once the guard allows it.
    Production leaves it None, which runs ``os_update.reboot_node``; tests inject
    a harmless fake so no real reboot can ever run."""
    if reboot_local is None:
        from . import os_update

        async def reboot_local():
            """Schedule the real reboot off the event loop (only reached once the guard allows)."""
            return await asyncio.to_thread(os_update.reboot_node)

    # Resolve this node's name, then decide from the cluster topology.
    node = await pve_cmds.local_node_name()
    rows = await pve_cmds._pvesh_json("/cluster/status")
    if not isinstance(rows, list):
        return {"status": "ERROR", "node": node,
                "message": "refusing to reboot: could not read this host's cluster topology"}
    nodes = [r for r in rows if isinstance(r, dict) and r.get("type") == "node"]
    if len(nodes) > 1 or any(isinstance(r, dict) and r.get("type") == "cluster" for r in rows):
        # A cluster: the HA-maintenance guard decides, unchanged.
        return await pve_cmds.reboot_ha_node(node, reboot_local)
    if not _is_standalone_self(rows, node):
        return {"status": "ERROR", "node": node,
                "message": "refusing to reboot: this host's cluster topology is ambiguous"}
    return await _reboot_standalone(node, reboot_local)


def _is_standalone_self(rows: list, node: str) -> bool:
    """True only when the cluster status is exactly one node entry, flagged local,
    with this host's name and no cluster entry: a conclusively standalone host."""
    if len(rows) != 1 or not isinstance(rows[0], dict):
        return False
    entry = rows[0]
    name = str(entry.get("name") or "")
    return (entry.get("type") == "node" and entry.get("local") in (1, True)
            and bool(name) and name == node)


async def _reboot_standalone(node: str, reboot_local) -> Dict[str, Any]:
    """Reboot a standalone PXMX host only when no maintenance drain is running,
    failed or was aborted, and no guest is running on it. Standalone hosts have
    no HA stack, so the drain's shutdown of guests is the only safety check."""
    # Any drain state other than a clean finish refuses: a running drain may still be moving guests.
    if (pve_cmds._drain_active() or pve_cmds._drain_failure() or pve_cmds._drain_abort
            or pve_cmds._drain_was_aborted()):
        return {"status": "ERROR", "node": node,
                "message": "refusing to reboot: a maintenance drain is running, failed or was aborted"}
    guests = await pve_cmds.running_guests_strict(node)
    if guests is None:
        return {"status": "ERROR", "node": node,
                "message": f"refusing to reboot: could not list the guests on {node}"}
    if guests:
        return {"status": "ERROR", "node": node, "running_guests": guests,
                "message": f"refusing to reboot: {len(guests)} guest(s) still running on {node}"}
    res = await reboot_local()
    res = res if isinstance(res, dict) else {"status": "ERROR", "message": "no result"}
    res["node"] = node
    return res


def _looks_like_boot_id(value: str) -> bool:
    """True only for a canonical hyphenated UUID, the form the Linux kernel reports in
    /proc/sys/kernel/random/boot_id. Parsing with uuid.UUID rejects all-dashes and short hex;
    comparing the canonical form rejects braces, the urn: prefix and unhyphenated hex.
    Case is ignored, since the kernel's text is lowercase but a UUID is case-insensitive."""
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return str(parsed) == value.lower()


def _strict_reboot_required(stat=os.lstat) -> bool:
    """Treat unreadable reboot markers as unknown, not as absent."""
    for path in ("/var/run/reboot-required", "/run/reboot-required"):
        try:
            stat(path)
            return True
        except FileNotFoundError:
            continue
    return False


def _unknown_live_status(scan_id: str, error: str) -> Dict[str, Any]:
    """Keep independently sampled status unknown when boot binding fails."""
    unknown = {"state": "unknown", "value": None, "error": error}
    return {"schema": "pxmx-os-live-status-v1", "scan_id": scan_id,
            "boot_id": dict(unknown), "reboot_required": dict(unknown),
            "maintenance": dict(unknown)}


async def os_update_check_reply(refresh: bool, *, check_updates, read_boot_id, cluster_info,
                                maintenance_status=None) -> Dict[str, Any]:
    """Build the OS_UPDATE_CHECK reply: the update list, cluster info, the maintenance feature,
    and this kernel's boot ID so the hub can confirm that a reboot really happened.

    An unreadable ID (``OSError``) or an empty or malformed one is reported as ``""`` with a
    warning, so a new hub refuses to verify a reboot rather than mistaking the failure for an
    old agent. The ``reboot-boot-id`` feature is advertised either way. Any other exception is
    a bug and propagates to the dispatcher's error handler. The three callables are injected
    so tests can pass harmless fakes. ``maintenance_status`` is an optional provider; when it is
    given, its ``'status'`` read is attached on a clustered host and ``maintenance-safety-v1`` is
    advertised. ``maintenance-safety-v2`` (native request proof) is advertised too, unless that status
    says ``maintenance_requests_supported`` is false. A PveError from it is reported in place of the
    status, so the inventory still arrives. The check result is copied and stripped of any cluster,
    status and v1/v2 markers it carries (it may be cached), so only this call's live data is advertised."""
    # The update check and the boot-ID read are blocking file/command work: run them off the loop.
    # Work on a copy and drop any HA proof the (possibly cached) check result carries: only what this
    # call reads from the live cluster and provider may be advertised, never an old reply's proof.
    result = dict(await asyncio.to_thread(check_updates, refresh))
    result.pop("pve_cluster", None)
    result.pop("maintenance_status", None)
    result["features"] = [f for f in (result.get("features") or [])
                          if f not in ("maintenance-safety-v1", "maintenance-safety-v2")]
    cluster = await cluster_info()
    if cluster:
        result["pve_cluster"] = cluster
    new_features = ["maintenance", "reboot-boot-id", "maintenance-preflight-v1"]
    if maintenance_status is not None:
        # Advertised only with the provider, so a reply without one keeps the old feature contract.
        new_features.append("maintenance-safety-v1")
        if cluster:
            try:
                result["maintenance_status"] = await maintenance_status("status")
            except pve_cmds.PveError as exc:
                result["maintenance_status"] = {"status": "ERROR", "message": str(exc)}
        if (result.get("maintenance_status") or {}).get("maintenance_requests_supported") is not False:
            new_features.append("maintenance-safety-v2")
    # Keep the existing features in order, drop repeats, and add ours once.
    # Standalone hosts too: maintenance shuts guests down before a reboot.
    result["features"] = list(dict.fromkeys(result["features"] + new_features))
    boot = ""
    try:
        raw = await asyncio.to_thread(read_boot_id)
    except OSError as e:
        logger.warning("kernel boot id unreadable (%s); reporting it empty", e)
    else:
        boot = raw.strip() if isinstance(raw, str) else ""
        if _looks_like_boot_id(boot):
            boot = boot.lower()  # the kernel's canonical lowercase form, so hub comparisons match
        else:
            logger.warning("kernel boot id is empty or malformed (%r); reporting it empty", raw)
            boot = ""
    result["boot_id"] = boot
    return result


# Commands whose completion changes what telemetry reports. Once each one's response is sent,
# the telemetry loop is woken so the change reaches the hub without waiting for the next tick.
_TELEMETRY_WAKE_CMDS = frozenset({
    "OS_UPDATE_APPLY", "OS_UPDATE_APPLY_PACKAGES", "OS_MAINTENANCE",
    "PXMX_NODE_MAINTENANCE", "PXMX_NODE_REBOOT", "OS_REBOOT"})

_OS_SCAN_REPLY_TIMEOUT_S = 210


async def _require_maintenance_spoke_guard(data: Dict[str, Any]) -> None:
    """An old spoke must not bypass cluster-wide serialization during a rolling update."""
    if data.get("_maintenance_guarded") is True:
        return
    _, clustered, _ = await pve_cmds._maintenance_topology()
    if clustered:
        raise pve_cmds.PveError("update the owning maintenance relay to verify cluster safety; no enable was sent")


class ProxmoxAgent:
    """The pxmx host agent — runs on a Proxmox node and owns all VM-mutating work.

    Connects to the pxmx spoke agent listener (``wss://<spoke>:443/ws/agent``
    standalone default, or ``ws://127.0.0.1:8443`` loopback reached via the
    hub ``/ws/agent`` byte-proxy; ``ws://:8766`` is the legacy no-cert
    fallback), authenticates, then runs the telemetry/USB-provision/cs-
    command/watchdog loops. See the module docstring.
    """

    def __init__(self, spoke_url: str, agent_id: str, secret: Optional[str] = None,
                 spoke_ip: Optional[str] = None):
        """Set up the agent's identity, credentials, caches, session tables and log relay."""
        # Two ways to point the agent at its spoke:
        #   * spoke_ip  — the operator supplies ONLY an IP/host; the agent probes
        #     the known /ws/agent listener endpoints (wss:443, ws:8767, …) at
        #     startup and picks the live one, so scheme/port/path are auto-
        #     determined (see _resolve_spoke_url → discovery.resolve_agent_url).
        #   * spoke_url — a fully-pinned ws(s)://host:port/ws/agent (legacy /
        #     power-user). A concrete spoke_url always wins over spoke_ip.
        # When only spoke_ip is given we start on the resolve sentinel ("") so
        # run() → _resolve_spoke_url does the probing (and re-probes on failure).
        self.spoke_ip = (spoke_ip or "").strip() or None
        if spoke_url:
            self.spoke_url = _normalize_spoke_url(spoke_url)   # explicit pin wins
        elif self.spoke_ip:
            self.spoke_url = ""                                 # probe in _resolve_spoke_url
        else:
            self.spoke_url = _normalize_spoke_url(spoke_url)    # None/"" → hub auto-discovery
        # Agent id and its shared secret.
        # A hub-assigned (tenant-prefixed) id, persisted by SET_AGENT_ID, beats the
        # hostname / pinned --id so the agent keeps it across restarts.
        # A cloned .env (different machine fingerprint) must not inherit the
        # origin's assigned id.
        _assigned = self._env_get("AGENT_ID_ASSIGNED")
        _stored_fp = self._env_get("INSTALL_UUID_MACHINE")
        _cur_fp = self._machine_fingerprint() if _stored_fp else ""
        if _assigned and (not self._env_get("INSTALL_UUID")
                          or (_stored_fp and _cur_fp and _stored_fp != _cur_fp)):
            _assigned = ""
        self.agent_id = _assigned or agent_id
        self.secret = secret or self._load_secret()
        # No secret is OK — we will connect without one and wait for approval.
        # Optional tenant-scoped onboarding key (installer's --onboarding-psk /
        # --tenant-hint, persisted to .env like the secret). Presented on the
        # zero-touch handshake only — see _connect_once — so the hub can
        # auto-approve + bind this agent to the hinted tenant without an admin
        # click, mirroring how a hub-direct spoke self-provisions with a PSK.
        self.onboarding_psk = self._load_env_field("ONBOARDING_PSK")
        self.tenant_hint = self._load_env_field("TENANT_HINT")

        self.websocket = None
        # Seed from the last hub-pushed config so a restart (esp. a self-update)
        # can resume client-simulation mode immediately instead of idling until
        # the hub re-pushes UPDATE_CONFIG. Refreshed on every UPDATE_CONFIG.
        self.config: Dict[str, Any] = self._load_persisted_config()
        # True once the hub (re)confirms client_simulation config THIS session (an
        # UPDATE_CONFIG carrying client_simulation). The USB-provision loop waits for
        # this before acting so it never provisions on a stale cached toggle — e.g.
        # auto-prov turned OFF while this spoke was down (the cache still says ON).
        self._cs_config_synced: bool = False
        # Remote USB only acts after the hub confirms its current pairing.
        self._remote_usb_config_synced: bool = False
        self._remote_usb_status: Dict[str, Any] = {"status": "waiting_for_hub_config"}
        self.signer = MessageSigner(self.secret or "")
        self.hostname = socket.gethostname()
        self.agent_type = "pxmx-agent"
        # Stable install UUID (minted at first start, persisted to .env) + the
        # current OS hostname are sent on every connect so the hub can detect a
        # clone-and-rename of this Proxmox node and carry over its agent config
        # rather than treating it as a brand-new agent. prep-for-imaging strips
        # INSTALL_UUID from .env so a cloned node mints a fresh identity.
        self.install_uuid = self._ensure_install_uuid()

        # Proxmox cluster name — resolved on first telemetry push; defaults to hostname.
        # Re-resolved periodically (not just once) so a host that joins a cluster
        # after the agent starts, or hits a transient pvesh failure, picks up the
        # real cluster name instead of reporting its own hostname forever.
        self.cluster_name: str = self.hostname
        self._cluster_resolved: bool = False
        self._cluster_name_ts: float = 0.0
        self._cluster_name_ttl: float = 300.0
        # Set when a maintenance/OS/reboot command has been answered, so the one telemetry loop
        # refreshes now instead of waiting out its interval. Cleared at the start of each pass.
        self._telemetry_wakeup = asyncio.Event()
        self._os_scan_wakeup = asyncio.Event()
        self._os_scan_task = None
        self._os_scan_signal = None
        self._os_scan_result = None
        self._os_scan_invalidated = False
        self._os_refresh_state = "unknown"
        self._os_refresh_at = None
        self._os_refresh_boot_id = ""
        self._os_refresh_warnings = []
        self._os_refresh_blocker = ""
        # 5s TTL memo for /cluster/resources: the telemetry loop calls
        # get_vm_list() and get_node_stats() back-to-back every ~60s, and BOTH
        # issued a separate pvesh /cluster/resources round-trip — doubling the
        # work each tick. The 5s TTL is short enough to expire before the next
        # 60s tick (no cross-tick staleness) but long enough to let the second
        # caller in a tick reuse the first's fetch.
        self._cluster_resources_cache: Optional[list] = None
        self._cluster_resources_ts: float = 0.0
        self._cluster_resources_ttl: float = 5.0

        # Longer (120s) TTL memo for the local node's image-capable storages,
        # shipped in the CS telemetry ``node`` summary so the hub WebUI's fleet
        # template-refresh modal can offer a "Destination storage" dropdown from
        # cached telemetry (no live per-open round-trip, which fails when there
        # is no dedicated hypervisor spoke). Storages change rarely, so a 120s
        # TTL keeps this off the ~60s hot loop's pvesh budget while staying fresh
        # enough. Last-known value survives a transient pvesh miss.
        self._cs_storages_cache: Optional[list] = None
        self._cs_storages_ts: float = 0.0
        self._cs_storages_ttl: float = 120.0
        self._last_storages: list = []

        # Prime psutil's non-blocking CPU sampler. cpu_percent(interval=None)
        # measures since the PREVIOUS call, so the first post-prime reading in
        # collect_metrics reflects usage since this prime (startup→first tick).
        # This lets collect_metrics use interval=None instead of interval=1,
        # which BLOCKED the whole agent event loop for 1s per telemetry tick.
        psutil.cpu_percent(interval=None)

        # ── Client Simulation mode (unified agent) ──────────────────────────────
        # When self.config["client_simulation"]["enabled"] is true, the agent
        # activates the cs feature set (USB provisioning, watchdogs, reseed, etc.)
        # as background asyncio tasks. This is the task-group seam every later
        # phase builds on; for now the group is empty and the toggle is logged.
        self.cs_enabled: bool = False
        self._cs_tasks: set = set()
        # Long-op (Phase E) + token-provision (Phase F) tasks. Cancelled on
        # CS-disable / disconnect so a toggled-off host stops mutating VMs.
        self._cs_long_ops: set = set()

        # ── VNC console (agent-terminates-WSS) ──────────────────────────────
        # Per-session state for browser→Proxmox VNC relays. session_id →
        # {"down_q": asyncio.Queue, "px_ws": websockets conn | None, "tasks": []}.
        # down_q buffers browser frames until the Proxmox WSS is open, then the
        # drain task forwards them. The console API token (root@pam!lm-vnc) is
        # provisioned once via local pvesh and cached in memory for the agent's
        # lifetime — its secret is NEVER logged (only its existence).
        self._vnc_sessions: Dict[str, Dict[str, Any]] = {}
        self._console_token: Optional[str] = None
        # Interactive host-shell (xterm terminal) sessions — {session_id: {master_fd,
        # proc, tasks}}. A PTY bash on THIS node, relayed to the browser like VNC.
        self._shell_sessions: Dict[str, Dict[str, Any]] = {}
        # Cached root@pam!cs-hub Proxmox API token (created locally via pvesh,
        # relayed up for the cs spoke's sim-tag sync). Provisioned once + cached
        # for the agent's lifetime, re-emitted on later triggers. See
        # _ensure_cs_hub_token.
        self._cs_hub_token: Optional[str] = None

        # Hub log relay — installed ONCE here (not per-connection) so records
        # from the very first startup line onward are captured; buffered while
        # the socket is down and flushed on each connect. Requirement: the hub
        # must have every agent's logs (Setup → Agent Logs + AppBuilder) without
        # needing the box's CLI.
        self._ws_log_handler = WebSocketLogHandler(self)
        # Match the canonical format/datefmt used by configure_logging (see
        # logging_setup.DEFAULT_FORMAT/DEFAULT_DATEFMT) so log lines streamed to
        # the hub WebUI Agent Logs view are byte-identical in shape to the
        # journal/file lines. Without datefmt, asctime falls back to the logging
        # default which appends milliseconds (...,123) — inconsistent with every
        # other log surface in the fleet.
        self._ws_log_handler.setFormatter(
            logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s',
                              datefmt='%Y-%m-%d %H:%M:%S'))
        logging.getLogger().addHandler(self._ws_log_handler)
        self._install_uncaught_exception_relay()

    def _load_env_field(self, key: str) -> Optional[str]:
        """Read a single ``KEY=value`` line from the installer-written .env —
        same file + parsing convention as ``_load_secret``. Used for fields
        that, like the agent secret, are only ever pinned via .env (written by
        install_agent.sh at install time) and never baked into the systemd
        unit's ExecStart args, so they don't show up in `ps`/the unit file."""
        # Path of the installer-written .env file.
        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        env_path = os.path.abspath(env_path)
        # Return the first non-empty value for this key.
        try:
            if os.path.exists(env_path):
                with open(env_path) as f:
                    for line in f:
                        if line.startswith(f"{key}="):
                            val = line.split("=", 1)[1].strip()
                            if val:
                                return val
        except Exception:
            pass
        # Not set.
        return None

    def _load_secret(self) -> Optional[str]:
        """Load the agent's shared secret: from .env first, then other configured sources."""
        # 1. Prefer the hub-provisioned secret persisted to .env. This is the
        #    authoritative secret — it is the control plane's own agent_secret,
        #    handed to us on approval (see _save_secret), so it is guaranteed to
        #    match. Checking it first means we survive an agent restart (e.g. a
        #    self-update) without needing re-approval.
        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        env_path = os.path.abspath(env_path)
        try:
            if os.path.exists(env_path):
                with open(env_path) as f:
                    for line in f:
                        if line.startswith("AGENT_SECRET="):
                            val = line.split("=", 1)[1].strip()
                            if val:
                                return val
        except Exception:
            pass
        # 2. No .env secret → go zero-touch (connect without a secret and wait for
        #    admin approval, which provisions the matching secret via _save_secret).
        #
        #    We deliberately do NOT fall back to /etc/lm-agent/config.json here. That
        #    file is written by install_pxmx.sh on the *hub*, not by install_agent.sh
        #    on the node, so on a node it is either absent or a stale copy from a
        #    manual deploy. A stale value there will never match the control plane's
        #    current agent_secret, so using it only guarantees a "bad secret" reject
        #    followed by a zero-touch re-approval — an infinite flap that keeps the
        #    agent out of connected_agents and invisible in the UI. Trusting only the
        #    provisioned .env secret (+ zero-touch when absent) breaks that loop.
        return None

    def _save_secret(self, secret: str):
        """Persist a provisioned secret to .env so it survives restarts."""
        # Path of the .env file.
        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        env_path = os.path.abspath(env_path)
        # Rewrite .env without any old secret line, then append the new one.
        try:
            lines = []
            if os.path.exists(env_path):
                with open(env_path) as f:
                    lines = [l for l in f if not l.startswith("AGENT_SECRET=")]
            lines.append(f"AGENT_SECRET={secret}\n")
            with open(env_path, "w") as f:
                f.writelines(lines)
            logger.info(f"Provisioned secret saved to {env_path}")
        # A failure is logged; the secret still works for this run.
        except Exception as e:
            logger.error(f"Could not save provisioned secret: {e}")

    def _clear_secret(self):
        """Clear the provisioned (.env) secret and go zero-touch.

        Called when the spoke rejects our secret (the control plane's agent_secret
        rotated, or our .env value is stale). We wipe .env's AGENT_SECRET and drop to
        zero-touch so the admin can re-approve and re-provision a matching secret.

        We intentionally do NOT fall back to /etc/lm-agent/config.json (see _load_secret):
        that file is a hub-side artifact, stale-or-absent on the node, and falling back to
        it is what used to drive the "bad secret → bad secret → zero-touch" flap.
        """
        # Path of the .env file.
        env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
        env_path = os.path.abspath(env_path)
        # Rewrite .env without the secret line.
        try:
            if os.path.exists(env_path):
                with open(env_path) as f:
                    lines = [l for l in f if not l.startswith("AGENT_SECRET=")]
                with open(env_path, "w") as f:
                    f.writelines(lines)
        except Exception as e:
            logger.warning(f"Could not clear secret from .env: {e}")
        # Forget the secret in memory and stop signing.
        self.secret = None
        self.signer = MessageSigner("")

    def _env_path(self) -> str:
        """Absolute path to the agent .env (/opt/lm/pxmx/agent/.env in production)."""
        return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))

    def _load_persisted_config(self) -> Dict[str, Any]:
        """Load the last hub-pushed agent config from disk (empty dict if none
        or unreadable). Lets a restart resume client-simulation mode without
        waiting for the hub to re-push UPDATE_CONFIG."""
        # Read and parse the saved config if present.
        try:
            if os.path.exists(AGENT_CONFIG_FILE) and os.path.getsize(AGENT_CONFIG_FILE) > 0:
                with open(AGENT_CONFIG_FILE) as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
        # Unreadable file: log it and start with no config.
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(f"Could not load persisted config {AGENT_CONFIG_FILE}: {e}")
        return {}

    def _save_persisted_config(self, config: Dict[str, Any]) -> None:
        """Persist the latest hub-pushed agent config (best-effort, root-only)."""
        # Write to a temp file and rename it into place.
        try:
            os.makedirs(os.path.dirname(AGENT_CONFIG_FILE), exist_ok=True)
            tmp = AGENT_CONFIG_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(config, f)
            os.replace(tmp, AGENT_CONFIG_FILE)
        except OSError as e:
            logger.warning(f"Could not persist config {AGENT_CONFIG_FILE}: {e}")

    def _install_uncaught_exception_relay(self) -> None:
        """Route uncaught *synchronous* exceptions through the PxmxAgent logger
        (which relays to the hub) before the interpreter's default handler runs,
        so a crash's traceback reaches Setup → Agent Logs + AppBuilder, not only
        the local file via systemd stderr capture. The asyncio-task counterpart
        is installed in run() once the loop exists."""
        # Keep the previous hook so it still runs.
        _prev = sys.excepthook

        def _hook(exc_type, exc, tb):
            """Log an uncaught exception (except Ctrl-C) through the relayed logger, then call the
            previous hook.
            """
            # Log it unless it's a Ctrl-C; always pass it on.
            try:
                if not issubclass(exc_type, KeyboardInterrupt):
                    logger.error("Uncaught exception", exc_info=(exc_type, exc, tb))
            finally:
                _prev(exc_type, exc, tb)

        # Install the hook.
        sys.excepthook = _hook

    def _asyncio_exception_relay(self, loop, context) -> None:
        """asyncio loop exception handler — logs unhandled task exceptions via
        the PxmxAgent logger so they relay to the hub, then defers to the
        default handler for local reporting."""
        # The exception (if any) and the message.
        exc = context.get("exception")
        msg = context.get("message") or "unhandled asyncio exception"
        # Log with the traceback when there is one.
        if exc is not None:
            logger.error("Uncaught asyncio exception: %s", msg, exc_info=exc)
        else:
            logger.error("asyncio error: %s", msg)
        # Then let asyncio's default handler report it too.
        loop.default_exception_handler(context)

    def _machine_fingerprint(self) -> str:
        """Stable per-MACHINE id, used to detect a cloned .env (identity copied
        onto a different physical box). /etc/machine-id first (regenerated per
        clone by most provisioning), then the SMBIOS/DMI product UUID. '' if
        neither is readable — binding is skipped (fail-open, never blind re-mint)."""
        # Return the first readable, non-empty machine id.
        for path in ("/etc/machine-id", "/var/lib/dbus/machine-id",
                     "/sys/class/dmi/id/product_uuid"):
            try:
                with open(path) as f:
                    v = f.read().strip()
                if v:
                    return v
            except Exception:
                continue
        # None readable.
        return ""

    def _env_get(self, key: str) -> str:
        """Read one ``KEY=value`` from the agent .env; "" if missing or unreadable."""
        # Path of the .env file.
        env_path = self._env_path()
        # Return the value of the first matching line.
        try:
            if os.path.exists(env_path):
                with open(env_path) as f:
                    for line in f:
                        if line.startswith(f"{key}="):
                            return line.split("=", 1)[1].strip()
        except Exception:
            pass
        # Not found.
        return ""

    def _env_upsert(self, updates: dict) -> None:
        """Write/replace each key in ``updates`` in .env (create the file/keys if absent)."""
        # Existing lines minus the keys being replaced.
        env_path = self._env_path()
        lines = []
        if os.path.exists(env_path):
            with open(env_path) as f:
                lines = [l for l in f if not any(l.startswith(f"{k}=") for k in updates)]
        # Append the new values and write the file.
        for k, v in updates.items():
            lines.append(f"{k}={v}\n")
        with open(env_path, "w") as f:
            f.writelines(lines)

    def _apply_assigned_agent_id(self, data: dict, websocket) -> dict:
        """Adopt the id the hub assigned (SET_AGENT_ID) and reconnect under it.

        Refuses a bad id or a request aimed at another install_uuid. The id is
        persisted to .env (AGENT_ID_ASSIGNED) before the ack so a restart keeps it;
        the socket is closed shortly after the ack so the run loop re-handshakes
        with the new id (the spoke authenticates by the shared agent secret, not by
        id, so no re-approval is needed).
        """
        new_id = str((data or {}).get("agent_id") or "").strip()
        target_uuid = str((data or {}).get("install_uuid") or "").strip()
        # Only a well-formed id.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", new_id):
            return {"status": "ERROR", "message": "invalid agent_id"}
        # Only the agent the hub meant (same-named agents differ by install_uuid).
        if not target_uuid or target_uuid != self.install_uuid:
            return {"status": "ERROR", "message": "install_uuid mismatch"}
        if new_id == self.agent_id:
            return {"status": "SUCCESS", "message": "already using this id"}
        try:
            self._env_upsert({"AGENT_ID_ASSIGNED": new_id})
        except Exception as e:  # noqa: BLE001
            return {"status": "ERROR", "message": f"could not persist agent id: {e}"}
        logger.info("Hub assigned agent id %s -> %s; reconnecting", self.agent_id, new_id)

        async def _reconnect():
            """Close the socket after the ack (sent under the old id) has gone out."""
            await asyncio.sleep(1.0)
            self.agent_id = new_id
            try:
                await websocket.close()
            except Exception:  # noqa: BLE001
                pass
        asyncio.create_task(_reconnect())
        return {"status": "SUCCESS", "message": f"agent id set to {new_id}"}

    def _ensure_install_uuid(self) -> str:
        """Return this agent's stable install UUID, minting + persisting it on first start.

        MACHINE-BOUND (mirrors BaseControlPlane._ensure_install_uuid): the UUID is
        pinned to this box's machine fingerprint via ``INSTALL_UUID_MACHINE``. A VM
        clone copies the whole .env, so without this a cloned Proxmox host would
        present the ORIGIN's agent UUID and the hub would collapse both onto one
        hypervisor (the "N agents, one UUID" trap). If a cloned .env lands on a
        DIFFERENT machine (stored fingerprint != this box), we mint a FRESH UUID so
        the clone registers as its own agent. A missing stored fingerprint on an
        existing UUID = a pre-binding install: backfill the fingerprint, keep UUID.
        We trust only what lands on disk: a failed write returns '' (no correlation).
        """
        # Any failure returns "" (no identity correlation).
        try:
            # This machine's fingerprint and any saved UUID.
            cur_fp = self._machine_fingerprint()
            existing = self._env_get("INSTALL_UUID")
            if existing:
                # The machine the UUID was minted on.
                stored_fp = self._env_get("INSTALL_UUID_MACHINE")
                if cur_fp and stored_fp and stored_fp != cur_fp:
                    logger.warning(
                        "INSTALL_UUID %s… was minted on a different machine "
                        "(fingerprint %s… != this box %s…) — cloned .env detected; "
                        "minting a fresh agent identity so this clone does not step "
                        "on the origin hypervisor.",
                        existing[:8], stored_fp[:8], cur_fp[:8])
                    new_uuid = str(uuid.uuid4())
                    self._env_upsert({"INSTALL_UUID": new_uuid,
                                      "INSTALL_UUID_MACHINE": cur_fp,
                                      "AGENT_ID_ASSIGNED": ""})
                    return self._env_get("INSTALL_UUID")
                if cur_fp and not stored_fp:
                    self._env_upsert({"INSTALL_UUID_MACHINE": cur_fp})
                return existing
            # No UUID yet: mint one bound to this machine.
            new_uuid = str(uuid.uuid4())
            upd = {"INSTALL_UUID": new_uuid, "AGENT_ID_ASSIGNED": ""}
            if cur_fp:
                upd["INSTALL_UUID_MACHINE"] = cur_fp
            self._env_upsert(upd)
            logger.info(f"Install UUID minted and saved to {self._env_path()}")
            return self._env_get("INSTALL_UUID")
        # Write failed: log it.
        except Exception as e:
            logger.warning(f"Could not ensure INSTALL_UUID in .env: {e}")
            return ""

    # ── Local pvesh helpers ───────────────────────────────────────────────────

    def _pvesh_bin(self) -> str:
        """Locate the pvesh binary; checks common Proxmox install paths."""
        # Return the first pvesh that exists, else rely on PATH.
        for candidate in ["/usr/bin/pvesh", "/usr/sbin/pvesh", "pvesh"]:
            if candidate == "pvesh":
                return candidate  # fall back to PATH
            if os.path.isfile(candidate):
                return candidate
        return "pvesh"

    async def _pvesh(self, path: str) -> Any:
        """Run pvesh get <path> locally and return parsed JSON. No auth needed."""
        # Start pvesh get with JSON output.
        bin_ = self._pvesh_bin()
        proc = await asyncio.create_subprocess_exec(
            bin_, "get", path, "--output-format", "json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Wait up to 15 seconds.
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            # MUST kill the child on timeout AND on cancellation. Callers wrap
            # this in an OUTER wait_for (vm_interfaces: 4s per VM;
            # annotate_vm_interfaces: 12s for the whole gather) — when that outer
            # deadline fires it cancels us here, and a bare wait_for leaves the
            # pvesh child running. A QGA query to an unresponsive/booting guest
            # blocks for a long time, so every telemetry tick would orphan pvesh
            # processes that pile up, saturate host CPU (100%), and slow ALL
            # pvesh — the runaway behind the fleet-wide 10-20 min telemetry lag.
            # _kill_and_reap bounds the reap so a D-state pvesh (stuck on storage
            # I/O / wedged USB passthrough) can't wedge this coroutine — and the
            # telemetry loop — forever after the kill.
            await pve_cmds._kill_and_reap(proc)
            raise
        # Non-zero exit is an error.
        if proc.returncode != 0:
            raise RuntimeError(stderr.decode().strip() or f"pvesh exited {proc.returncode}")
        # Parse the JSON.
        return json.loads(stdout.decode())

    async def _pvesh_action(self, verb: str, path: str, *args: str,
                             json_out: bool = True, timeout: int = 20) -> Any:
        """Run pvesh <verb> <path> [*args] locally. ``verb`` is create/delete/put/
        set/etc. Returns parsed JSON (when json_out) or stdout text. Raises
        RuntimeError on non-zero exit. Used by token provisioning (Phase F)."""
        # Build the command line.
        bin_ = self._pvesh_bin()
        cmd = [bin_, verb, path, *args]
        if json_out:
            cmd += ["--output-format", "json"]
        # Start pvesh.
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Wait within the timeout.
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            # Kill+reap on timeout/cancel; _kill_and_reap bounds the reap so a
            # D-state pvesh can't wedge this coroutine after the kill.
            await pve_cmds._kill_and_reap(proc)
            raise
        # Non-zero exit is an error.
        if proc.returncode != 0:
            raise RuntimeError(stderr.decode().strip() or f"pvesh {verb} exited {proc.returncode}")
        # Return text, or parsed JSON when possible.
        if not json_out:
            return stdout.decode()
        try:
            return json.loads(stdout.decode())
        except json.JSONDecodeError:
            return stdout.decode()

    def _pvenode_bin(self) -> str:
        """Locate the pvenode binary (same pve-manager package as pvesh)."""
        # Return the first pvenode that exists, else rely on PATH.
        for candidate in ["/usr/bin/pvenode", "/usr/sbin/pvenode", "pvenode"]:
            if candidate == "pvenode":
                return candidate  # fall back to PATH
            if os.path.isfile(candidate):
                return candidate
        return "pvenode"

    # pvenode writes the cert files FIRST, then restarts pveproxy. On a loaded
    # node the restart can take many minutes — we can't predict how fast the
    # cert will install/restart, so we (a) give pvenode a generous wait, and
    # (b) on timeout verify the deployed cert by fingerprint instead of trusting
    # the process exit. The cert is "deployed" once it's on disk; pveproxy
    # finishes reloading on its own. See _pveproxy_cert_matches.
    # Where pveproxy's certificate lives and how long to wait for it to update.
    _PVEPROXY_CERT_PATH = "/etc/pve/local/pveproxy-ssl.pem"
    _PVENODE_WAIT_TIMEOUT = 600.0  # 10 min — generous upper bound for a slow pveproxy restart

    @staticmethod
    def _leaf_der_fingerprint(pem_text: str) -> Optional[str]:
        """SHA256 of the first (leaf) cert's DER in a PEM cert/chain, or None.
        Comparing fingerprints (not raw bytes) is robust to any whitespace /
        newline normalization pvenode does when it writes pveproxy-ssl.pem."""
        # Find the first certificate in the PEM text.
        try:
            m = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
                          pem_text, re.S)
            if not m:
                return None
            # Convert to DER and hash it.
            der = ssl.PEM_cert_to_DER_cert(m.group(0))
            return hashlib.sha256(der).hexdigest() if der else None
        except Exception:
            return None

    def _pveproxy_cert_matches(self, fullchain: str) -> bool:
        """True if the deployed pveproxy cert matches ``fullchain``'s leaf (by
        SHA256 of the DER). pvenode writes the cert file BEFORE restarting
        pveproxy, so this is the authoritative 'is the cert actually deployed'
        check — independent of whether the pvenode process finished or timed
        out during a slow restart. Returns False if the file is absent or
        unreadable (not a Proxmox node, or pvenode hasn't written it yet)."""
        # Fingerprint of the cert we want; can't compare without one.
        want = self._leaf_der_fingerprint(fullchain)
        if not want:
            return False
        # Fingerprint of the deployed cert (unreadable means no match).
        try:
            with open(self._PVEPROXY_CERT_PATH, "rb") as f:
                got = self._leaf_der_fingerprint(f.read().decode(errors="replace"))
        except OSError:
            return False
        # Match only if both exist and are equal.
        return bool(got) and want == got

    async def install_cert(self, fullchain: str, privkey: str,
                           node: str = "") -> Dict[str, Any]:
        """Install a custom TLS cert on this node's pveproxy (the Proxmox web UI
        + API listener). The le spoke (via the hub) supplies the PEM fullchain +
        unencrypted privkey; we write them to root-only temp files and call
        ``pvenode cert set <cert> <key> --force --restart``, which writes
        ``/etc/pve/local/pveproxy-ssl.{pem,key}`` and restarts pveproxy — the
        same endpoint as the WebUI's Node→Certificates→Upload Custom Certificate.

        The agent runs ON a Proxmox node, so it installs on its local node only
        (``self.hostname``); the spoke routes INSTALL_CERT to the agent that
        owns the target node. ``node`` is accepted for a sanity check + log
        clarity but pvenode has no --node flag (it is inherently local).

        The private key is written to a 0600 temp file pvenode reads, then
        unlinked — it is never logged (mirrors the Proxmox-token-secret rule).

        Success detection: we can't predict how fast the cert will transfer or
        how long pveproxy's restart will take, so we don't fail a deploy solely
        on a timeout. pvenode writes the cert files BEFORE restarting pveproxy,
        so if the wait times out during a slow restart we verify the deployed
        cert by fingerprint — SUCCESS if it matches (pveproxy finishes reloading
        on its own), ERROR only if the cert genuinely isn't on disk."""
        # Validate the PEM inputs.
        fullchain = (fullchain or "").strip()
        privkey = (privkey or "").strip()
        if not fullchain or "BEGIN CERTIFICATE" not in fullchain:
            return {"status": "ERROR", "message": "missing or invalid fullchain PEM"}
        if not privkey or "PRIVATE KEY" not in privkey:
            return {"status": "ERROR", "message": "missing or invalid private key PEM"}
        # pvenode only works on the local node; warn if another was asked for.
        if node and node.lower() != self.hostname.lower():
            logger.warning("INSTALL_CERT: requested node '%s' != local '%s'; "
                           "pvenode installs on the local node only",
                           node, self.hostname)

        # Idempotent: if pveproxy is ALREADY serving this exact cert (fingerprint
        # match), skip pvenode + the pveproxy restart entirely and report SUCCESS
        # now. A re-push — the hub retrying after a lost ack on a flaky link, or
        # an overlapping target hitting the same node — then costs nothing and,
        # crucially, does NOT restart pveproxy again. That removes the "always
        # deploying / keeps restarting" churn, and the fast SUCCESS is far more
        # likely to reach the hub before the connection blips (settling the le
        # ledger so the retry loop stops). Only a genuinely NEW cert runs
        # `pvenode cert set --restart` below.
        if self._pveproxy_cert_matches(fullchain):
            logger.info("INSTALL_CERT: pveproxy already serving this cert on %s — "
                        "no-op (idempotent, no restart)", self.hostname)
            return {"status": "SUCCESS",
                    "message": f"cert already deployed on {self.hostname} "
                               f"(unchanged — no restart)"}

        # Root-only temp files for the cert and key.
        cert_fd, cert_path = tempfile.mkstemp(prefix="pve-cert-", suffix=".pem")
        key_fd, key_path = tempfile.mkstemp(prefix="pve-key-", suffix=".pem")
        # Clean up the temp files whatever happens.
        try:
            # Write the cert and key, then restrict permissions.
            os.write(cert_fd, fullchain.encode())
            os.close(cert_fd)
            os.write(key_fd, privkey.encode())
            os.close(key_fd)
            os.chmod(cert_path, 0o600)
            os.chmod(key_path, 0o600)
            # Run pvenode to install the cert and restart pveproxy.
            bin_ = self._pvenode_bin()
            proc = await asyncio.create_subprocess_exec(
                bin_, "cert", "set", cert_path, key_path, "--force", "--restart",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            # Wait for it, up to the timeout.
            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=self._PVENODE_WAIT_TIMEOUT)
            except asyncio.TimeoutError:
                # Slow pveproxy restart. The cert files are written before the
                # restart, so verify the deploy instead of trusting the wait:
                # if the cert is on disk, pveproxy will finish reloading on its
                # own — report SUCCESS. Kill the lingering pvenode so it can't
                # wedge a subsequent install.
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
                # Timed out: success only if the cert is already on disk.
                if self._pveproxy_cert_matches(fullchain):
                    logger.info("INSTALL_CERT: pveproxy cert installed on %s "
                                "(fingerprint verified after slow restart)", self.hostname)
                    return {"status": "SUCCESS",
                            "message": f"cert installed on {self.hostname} "
                                       f"(pveproxy cert verified on disk; restart was slow)"}
                logger.warning("INSTALL_CERT: pvenode timed out on %s and cert not on disk",
                               self.hostname)
                return {"status": "ERROR",
                        "message": "pvenode cert set timed out and cert not on disk "
                                   "(pveproxy restart hung?)"}
            # pvenode failed: build the error text.
            if proc.returncode != 0:
                err = (stderr.decode().strip() or stdout.decode().strip()
                       or f"pvenode exited {proc.returncode}")
                # pvenode writes the cert files BEFORE restarting pveproxy, so a
                # non-zero exit is usually a slow/among-warning pveproxy restart
                # (e.g. `command 'systemctl restart pveproxy' failed` while the
                # cert IS already on disk), not a failed cert write. Verify by
                # fingerprint before failing — same authoritative check as the
                # timeout path: if the cert is deployed, pveproxy finishes
                # reloading on its own, so report SUCCESS (the deploy succeeded).
                # This is the "cert landed on the node but the UI shows failed"
                # symptom. Only a cert that genuinely isn't on disk is an ERROR.
                # Still treat it as installed if the cert made it to disk.
                if self._pveproxy_cert_matches(fullchain):
                    logger.info("INSTALL_CERT: pvenode exited %s on %s but cert "
                                "verified on disk — treating as installed (%s)",
                                proc.returncode, self.hostname, err[:200])
                    return {"status": "SUCCESS",
                            "message": f"cert installed on {self.hostname} "
                                       f"(verified on disk; pvenode reported: {err[:200]})"}
                logger.warning("INSTALL_CERT: pvenode failed on %s and cert not on "
                               "disk — %s", self.hostname, err[:200])
                return {"status": "ERROR",
                        "message": f"pvenode cert set failed: {err[:300]}"}
            # Success.
            logger.info("INSTALL_CERT: pveproxy cert installed on %s (pvenode restart)",
                        self.hostname)
            return {"status": "SUCCESS",
                    "message": f"cert installed on {self.hostname} (pveproxy restarted)"}
        # pvenode isn't installed.
        except FileNotFoundError:
            return {"status": "ERROR", "message": "pvenode not found (not a Proxmox node?)"}
        # Any other failure.
        except Exception as e:  # noqa: BLE001
            return {"status": "ERROR", "message": f"install_cert failed: {str(e)[:300]}"}
        finally:
            # Remove the temp files.
            for p in (cert_path, key_path):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    # ── Template backup + refresh ─────────────────────────────────────────────
    # Extracted to template_ops.py (free functions); these thin wrappers keep the
    # _connect_once dispatch chain (self.<method>) untouched.
    def _start_template_backup(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Start a background template backup (delegates to template_ops)."""
        return template_ops.start_template_backup(data)

    def _start_template_refresh(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Start a background template refresh (delegates to template_ops)."""
        return template_ops.start_template_refresh(self, data)

    async def _fetch_cluster_name(self) -> str:
        """Returns the Proxmox cluster name, or this node's hostname for standalone nodes."""
        # Read the cluster status; any failure falls back to the hostname.
        try:
            items = await self._pvesh("/cluster/status")
            # Return the cluster entry's name.
            for item in (items if isinstance(items, list) else []):
                if item.get("type") == "cluster":
                    return item.get("name", self.hostname)
        except Exception as e:
            logger.warning(f"Could not fetch cluster name via pvesh: {e}")
        # Standalone node: use the hostname.
        return self.hostname

    async def collect_metrics(self) -> Dict[str, Any]:
        """Agent host OS metrics. cpu_percent uses interval=None (non-blocking,
        since-last-call) — primed once in __init__; interval=1 stalled the event
        loop 1s per telemetry tick."""
        # CPU, memory and disk usage plus a timestamp.
        return {
            "cpu_usage":    psutil.cpu_percent(interval=None),
            "memory_usage": psutil.virtual_memory().percent,
            "disk_usage":   psutil.disk_usage('/').percent,
            "timestamp":    time.time(),
        }

    async def _cluster_resources(self) -> list:
        """``/cluster/resources`` with a 5s TTL — get_vm_list + get_node_stats
        both consume this view and previously each issued its own pvesh round-
        trip per telemetry tick. On a hit the cached list is returned without a
        pvesh call; the 5s TTL expires before the next ~60s tick so cross-tick
        reads always re-fetch fresh data. Raises on failure so callers fall
        through to their per-node fallback paths (same as a bare _pvesh error)."""
        # Serve the cache while fresh.
        now = time.time()
        if (self._cluster_resources_cache is not None
                and (now - self._cluster_resources_ts) < self._cluster_resources_ttl):
            return self._cluster_resources_cache
        # Otherwise fetch and cache it.
        resources = await self._pvesh("/cluster/resources")
        self._cluster_resources_cache = resources
        self._cluster_resources_ts = now
        return resources

    async def _local_node_storages(self) -> list:
        """The local node's image-capable storages with a 120s TTL memo, for the
        CS telemetry ``node`` summary (hub fleet-refresh "Destination storage"
        dropdown). Returns ``[{storage, type, avail, total, shared}]``; ``[]`` on
        failure. The TTL keeps this off the per-tick pvesh budget (storages
        rarely change) while a hit avoids a round-trip every ~60s frame."""
        # Serve the cache while fresh.
        now = time.time()
        if (self._cs_storages_cache is not None
                and (now - self._cs_storages_ts) < self._cs_storages_ttl):
            return self._cs_storages_cache
        # Fetch this node's image storages and cache them.
        node = str(getattr(self, "_local_node", "") or self.hostname or "").strip()
        storages = await self.list_node_storages(node, "images") if node else []
        self._cs_storages_cache = storages
        self._cs_storages_ts = now
        return storages

    async def get_node_stats(self) -> Dict[str, Any]:
        """Per-node stats (see _collect_node_stats), each node flagged with
        ``maintenance`` from the cluster's HA status so the hub can show which
        nodes are in HA maintenance mode — even when someone set it outside LM.
        The flag is left off when the HA status can't be read."""
        result = await self._collect_node_stats()
        nodes = result.get("nodes") if isinstance(result, dict) else None
        if nodes:
            try:
                in_maint = await pve_cmds.ha_maintenance_nodes()
            except Exception as e:  # noqa: BLE001 — never sink the node stats
                logger.debug("HA maintenance status unavailable: %r", e)
                in_maint = None
            if in_maint is not None:
                for n in nodes:
                    n["maintenance"] = str(n.get("node") or "") in in_maint
        return result

    async def _collect_node_stats(self) -> Dict[str, Any]:
        """Per-node stats via local pvesh — no API credentials required.

        Uses /cluster/resources (type=node) as primary source — same daemon that
        powers Proxmox's own UI, so cpu values are always current.  Falls back to
        per-node /status if the cluster endpoint is unavailable.
        """
        try:
            # Primary: /cluster/resources filtered for nodes — cpu from pvestatd (always live)
            try:
                # Primary: node rows from /cluster/resources.
                resources = await self._cluster_resources()
                nodes = []
                # Build a stats entry for each node row.
                for r in (resources if isinstance(resources, list) else []):
                    if r.get("type") != "node":
                        continue
                    # Name and memory figures.
                    node_name = r.get("node", "")
                    mem_used  = r.get("mem", 0)
                    mem_total = r.get("maxmem", 1)
                    nodes.append({
                        "cluster":         self.cluster_name,
                        "node":            node_name,
                        "status":          r.get("status", "unknown"),
                        "cpu_usage":       round(r.get("cpu", 0) * 100, 1),
                        "cpu_cores":       r.get("maxcpu", 0),
                        "mem_used":        mem_used,
                        "mem_total":       mem_total,
                        "mem_pct":         round(mem_used / max(mem_total, 1) * 100, 1),
                        "uptime":          r.get("uptime", 0),
                        "proxmox_version": "",
                    })
                # /cluster/resources doesn't carry pveversion, so the Proxmox
                # version would always be blank here. Fetch it once from the
                # first node's /status (PVE version is cluster-wide) and fill it
                # into every node — otherwise the hub's Nodes "Version" column
                # always shows "—". Best-effort: stays "" if the lookup fails.
                # Add the Proxmox version from the first node's status.
                if nodes:
                    try:
                        stat = await self._pvesh(f"/nodes/{nodes[0]['node']}/status")
                        pve_ver = (stat or {}).get("pveversion", "")
                    except Exception as e:
                        logger.warning(f"pveversion lookup failed: {e}")
                        pve_ver = ""
                    if pve_ver:
                        for n in nodes:
                            n["proxmox_version"] = pve_ver
                # Return the nodes if we found any.
                if nodes:
                    return {"nodes": nodes, "cluster": self.cluster_name}
            except Exception as e:
                # str(e) is often EMPTY on a pvesh/quorum failure — !r keeps the
                # exception type visible so this never logs a blank reason.
                logger.warning(f"cluster/resources unavailable for nodes ({e!r}), "
                               f"falling back to per-node status")

            # Fallback: per-node /status (cpu resets to 0 on first call — less
            # accurate). For a REMOTE node, pvesh proxies /nodes/<n>/status over
            # SSH — so a node that is down (or the cluster is inquorate) makes
            # this block on a dead-host TCP connect EVERY tick, stalling the
            # telemetry loop (the "ssh: connect to <ip> port 22: No route to
            # host" / empty "Node stats error:" spam). Two guards: (1) SKIP nodes
            # /nodes already reports as not "online" — never SSH a known-dead
            # node; (2) run the survivors CONCURRENTLY under a short per-call
            # deadline so one slow node can't serialize-block the rest.
            # Fallback: list the nodes and split online from offline.
            raw_nodes = await self._pvesh("/nodes")
            candidates, offline = [], []
            for n in (raw_nodes if isinstance(raw_nodes, list) else []):
                (candidates if str(n.get("status", "")).lower() == "online"
                 else offline).append(n)
            # LOG the down member(s) by name — a dead node is a real operational
            # signal the operator needs to see; we skip the SSH poll but not the
            # visibility. WARNING, throttled by the ~60s telemetry tick.
            # Log nodes being skipped because they're offline.
            if offline:
                logger.warning(
                    "cluster node(s) not online — skipping status poll (no SSH): %s",
                    ", ".join(f"{n.get('node','?')}={n.get('status','?')}" for n in offline))

            async def _node_stat(n: Dict[str, Any]) -> Optional[Dict[str, Any]]:
                """Fetch one online node's status (8 s limit) as a stats entry; None on failure."""
                # Node name.
                node_name = n.get("node", "")
                # Read the node's status; a failure only skips this node.
                try:
                    stat = await asyncio.wait_for(
                        self._pvesh(f"/nodes/{node_name}/status"), timeout=8)
                    # Memory and CPU details.
                    mem      = stat.get("memory", {})
                    cpu_info = stat.get("cpuinfo", {})
                    # Build the stats entry.
                    return {
                        "cluster":         self.cluster_name,
                        "node":            node_name,
                        "status":          n.get("status", "unknown"),
                        "cpu_usage":       round(stat.get("cpu", 0) * 100, 1),
                        "cpu_cores":       cpu_info.get("cpus", n.get("maxcpu", 0)),
                        "mem_used":        mem.get("used", n.get("mem", 0)),
                        "mem_total":       mem.get("total", n.get("maxmem", 0)),
                        "mem_pct":         round(mem.get("used", 0) / max(mem.get("total", 1), 1) * 100, 1),
                        "uptime":          stat.get("uptime", n.get("uptime", 0)),
                        "proxmox_version": stat.get("pveversion", ""),
                    }
                except Exception as e:  # noqa: BLE001 — one node must not sink the rest
                    logger.warning(f"Node status error for {node_name}: {e}")
                    return None

            # Query all online nodes concurrently and keep the successful ones.
            results = await asyncio.gather(*[_node_stat(n) for n in candidates],
                                           return_exceptions=True)
            nodes = [r for r in results if isinstance(r, dict)]
            return {"nodes": nodes, "cluster": self.cluster_name}
        except Exception as e:
            # !r so a pvesh/quorum failure with an EMPTY message still logs its
            # type (was the blank "Node stats error:" line).
            logger.error(f"Node stats error: {e!r}")
            return {"nodes": [], "error": str(e) or type(e).__name__}

    # ── VM/CT inventory + interface enrichment ────────────────────────────────
    # Extracted to vm_inventory.py (free functions taking ``agent``); these thin
    # wrappers keep the externally-called entry points (dispatch + cs_sim's
    # agent.get_vm_list()) untouched.
    async def list_pools(self) -> list:
        """List Proxmox resource pools (delegates to vm_inventory)."""
        return await vm_inventory.list_pools(self)

    async def list_node_isos(self, node: str) -> list:
        """List ISO images available on a node (delegates to vm_inventory)."""
        return await vm_inventory.list_node_isos(self, node)

    async def list_node_storages(self, node: str, content_filter: str = "images") -> list:
        """List a node's storages that hold the given content type (delegates to vm_inventory)."""
        return await vm_inventory.list_node_storages(self, node, content_filter)

    async def get_vm_list(self) -> Dict[str, Any]:
        """Return the VM/CT inventory (delegates to vm_inventory)."""
        return await vm_inventory.get_vm_list(self)

    async def send_log(self, message: str, level: str):
        """Send an AGENT_LOG message upstream (relayed to AppBuilder by the Hub)."""
        # Best-effort: a send failure is ignored.
        try:
            # Build the AGENT_LOG message.
            log_msg = {
                "header": {
                    "message_id":   str(uuid.uuid4()),
                    "timestamp":    time.time(),
                    "sender_id":    self.agent_id,
                    "destination_id": "pxmx-spoke",
                },
                "payload": {
                    "type": "AGENT_LOG",
                    "data": {"message": message, "level": level,
                             "hostname": self.hostname, "agent_type": self.agent_type},
                },
            }
            # Sign and send it.
            await self.websocket.send(encode_frame(self.signer, log_msg))
        except Exception:
            pass

    async def _emit_command_progress(self, websocket, corr_id: str, cmd_type: str,
                                     interval: float = 8.0):
        """Emit periodic AGENT_PROGRESS keepalives while a slow command runs so
        the hosting spoke extends its send_to_agent deadline (and, in turn, the
        hub extends request_response) instead of timing out on a busy backend —
        e.g. GET_NODE_STATS / GET_VM_LIST against a large Proxmox cluster.

        correlation_id == the command's corr_id so the spoke matches the
        outstanding waiter. Runs as a background task; the receive loop cancels
        it the instant the handler returns. Best-effort — a send failure just
        stops the emitter (the command result path owns real error handling)."""
        # Runs until cancelled.
        try:
            # Every interval, send a "still working" frame for this command.
            while True:
                await asyncio.sleep(interval)
                frame = {
                    "header": {
                        "message_id":   str(uuid.uuid4()),
                        "correlation_id": corr_id,
                        "timestamp":    time.time(),
                        "sender_id":    self.agent_id,
                        "destination_id": "pxmx-spoke",
                    },
                    "payload": {"type": "AGENT_PROGRESS",
                                "data": {"command": cmd_type, "state": "working"}},
                }
                await websocket.send(encode_frame(self.signer, frame))
                logger.debug("AGENT_PROGRESS keepalive sent for %s (%s)",
                             cmd_type, str(corr_id)[:8])
        # Cancelled when the command finishes.
        except asyncio.CancelledError:
            pass
        except Exception as e:  # noqa: BLE001 — socket closed mid-handle
            logger.debug("progress emitter stopped for %s: %s", cmd_type, e)

    async def send_cs_event(self, event_type: str, data: Dict[str, Any]):
        """Emit a Client-Simulation event (CS_WATCHDOG_EVENT / CS_HW_RESET_EVENT /
        CS_PROGRESS / CS_COMMAND_RESULT / CS_TOKEN_RESULT / CS_TELEMETRY / CS_LOG)
        up to the spoke. Mirrors send_log; the payload ``type`` is the event_type
        so the hub's AGENT_RELAY_UP dispatcher can route CS_* payloads to the cs
        spoke. Best-effort: never raises (watchdogs must proceed even if the
        socket is gone)."""
        # Best-effort: any failure is ignored.
        try:
            # Build the event message.
            msg = {
                "header": {
                    "message_id":    str(uuid.uuid4()),
                    "timestamp":     time.time(),
                    "sender_id":     self.agent_id,
                    "destination_id": "pxmx-spoke",
                },
                "payload": {
                    "type": event_type,
                    "data": {**data, "hostname": self.hostname,
                             "agent_id": self.agent_id},
                },
            }
            # Bound the send: a backpressured hub must not hang this best-effort
            # emit (and, via callers, the telemetry loop). TimeoutError is caught
            # below like any other send failure.
            await asyncio.wait_for(
                self.websocket.send(encode_frame(self.signer, msg)), timeout=10.0)
        except Exception:
            pass

    # ── Console/shell relay (VNC + host-shell) ────────────────────────────────
    # Extracted to console_relay.py (free functions taking ``agent``); these thin
    # wrappers keep the _connect_once dispatch chain (self.<method>) untouched.
    async def send_vnc_event(self, event_type: str, data: Dict[str, Any]):
        """Send a VNC relay event upstream (delegates to console_relay)."""
        await console_relay.send_vnc_event(self, event_type, data)

    async def _start_vnc_session(self, session_id: str, vmid: Any,
                                 node: str, kind: str) -> str:
        """Open a VNC console session for a VM (delegates to console_relay)."""
        return await console_relay.start_vnc_session(self, session_id, vmid, node, kind)

    async def _vnc_teardown(self, session_id: str, send_disconnect: bool) -> None:
        """Close a VNC session, optionally telling the hub (delegates to console_relay)."""
        await console_relay.vnc_teardown(self, session_id, send_disconnect)

    async def send_shell_event(self, event_type: str, data: Dict[str, Any]):
        """Send a host-shell relay event upstream (delegates to console_relay)."""
        await console_relay.send_shell_event(self, event_type, data)

    async def _start_shell_session(self, session_id: str) -> None:
        """Open a host-shell session (delegates to console_relay)."""
        await console_relay.start_shell_session(self, session_id)

    def _shell_write(self, session_id: str, data: bytes) -> None:
        """Write input to a host-shell session (delegates to console_relay)."""
        console_relay.shell_write(self, session_id, data)

    def _shell_resize(self, session_id: str, rows: int, cols: int) -> None:
        """Resize a host-shell session's terminal (delegates to console_relay)."""
        console_relay.shell_resize(self, session_id, rows, cols)

    async def _shell_teardown(self, session_id: str, send_disconnect: bool) -> None:
        """Close a host-shell session, optionally telling the hub (delegates to console_relay)."""
        await console_relay.shell_teardown(self, session_id, send_disconnect)

    # ── Self-update ───────────────────────────────────────────────────────────

    def _repo_branch(self, repo_dir: str) -> str:
        """Branch this agent checkout is on, defaulting to ``main``.

        The agent self-updates by pulling its own checkout, so pinning "main"
        here would drag a dev/qa host back onto main on the next update sweep.
        Detached HEAD (or any git failure) falls back to main."""
        # Only needed here.
        import subprocess
        # Ask git for the current branch name.
        try:
            out = subprocess.check_output(
                ["git", "-C", repo_dir, "rev-parse", "--abbrev-ref", "HEAD"],
                timeout=10, stderr=subprocess.DEVNULL,
            ).decode().strip()
            return out if out and out != "HEAD" else "main"
        # Any failure: main.
        except Exception:
            return "main"

    def _git_behind_count(self, repo_dir: str) -> int:
        """Return number of commits the local repo is behind its remote branch."""
        # Only needed here.
        import subprocess
        # Fetch from the remote.
        subprocess.check_call(
            ["git", "-C", repo_dir, "fetch", "--quiet"],
            timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # Count commits between HEAD and the remote branch.
        branch = self._repo_branch(repo_dir)
        out = subprocess.check_output(
            ["git", "-C", repo_dir, "rev-list", "--count", f"HEAD..origin/{branch}"],
            timeout=10,
        )
        return int(out.decode().strip())

    def _apply_update(self, install_dir: str, repo_dir: str):
        """Pull latest code, sync to install dir, pip install, then restart.

        Snapshots the install-dir code + writes a pending-update manifest BEFORE
        the copytree swap, and schedules the external health-gate watchdog
        (``lm-component-update-restart``) before restarting. The watchdog checks
        the ``healthy`` marker + ``systemctl`` state and, if the new code crashes
        at boot, restores the pre-swap snapshot (the agent install dir is NOT a
        git repo, so rollback is a file-tree restore, not ``git reset``), marks
        the version bad, and restarts us. A version already marked bad is skipped
        here so we never crash-loop into the same broken release. Best-effort: if
        the watchdog script isn't installed yet (pre-reinstall), the Popen fails
        silently and we degrade to the pre-rollback behavior (restart, no rollback).
        """
        # Only needed here.
        import subprocess, shutil, pathlib
        from . import update_recovery as ur
        # Current version, deployed-commit marker, and branch.
        current = get_version()
        marker_path = pathlib.Path(install_dir) / ".pxmx_deployed_sha"
        _branch = self._repo_branch(repo_dir)
        # Fetch and read the remote branch's commit ("" on failure).
        try:
            subprocess.check_call(
                ["git", "-C", repo_dir, "fetch", "--quiet", "origin", _branch],
                timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            remote_hash = subprocess.check_output(
                ["git", "-C", repo_dir, "rev-parse", f"origin/{_branch}"], timeout=10
            ).decode().strip()
        except Exception:
            remote_hash = ""
        # Commit currently deployed, if recorded.
        installed_hash = ""
        try:
            installed_hash = marker_path.read_text().strip()
        except OSError:
            pass
        if remote_hash and installed_hash == remote_hash:
            return  # installed tree already matches the remote commit
        # Commit hash is the authoritative "did anything actually change"
        # signal — matches ab/lm's self-update, and unlike VERSION
        # (bumped by a SEPARATE CI job on push) it can never silently stop
        # advancing. The old `new_ver == current` gate depended on that CI
        # job keeping VERSION in lockstep with every real commit; the moment
        # it falls behind (or is retired — planned once the fleet is on this
        # fix), this gate would read "unchanged" FOREVER even though
        # `git pull` kept succeeding — the agent would silently stop
        # deploying real code changes with no error, while git itself
        # reported the checkout as up to date. trigger_update() calls this
        # with NO prior behind-count gate, so this check must stay — its
        # BASIS is what changed, not its presence.
        # Record HEAD, pull the latest code, then record the new HEAD.
        old_hash = subprocess.check_output(
            ["git", "-C", repo_dir, "rev-parse", "HEAD"], timeout=10
        ).decode().strip()
        subprocess.check_call(
            ["git", "-C", repo_dir, "pull", "--rebase", "--autostash"],
            timeout=60, stdout=subprocess.DEVNULL,
        )
        new_hash = subprocess.check_output(
            ["git", "-C", repo_dir, "rev-parse", "HEAD"], timeout=10
        ).decode().strip()
        # The version lives at the repo root (VERSION), NOT agent/VERSION —
        # reading agent/VERSION always missed (no such file) and made the
        # "same version — no restart" short-circuit never fire. Still read
        # here (below the hash gate) — update_recovery's snapshot/rollback
        # bookkeeping is keyed by these version STRINGS, not commit hashes;
        # unaffected by this fix as long as the version-bump CI keeps running.
        new_ver_path = pathlib.Path(repo_dir) / "VERSION"
        new_ver = new_ver_path.read_text().strip() if new_ver_path.exists() else "?"
        if installed_hash and new_hash == installed_hash:
            return  # genuinely nothing new to deploy
        # Skip a known-bad version (rolled back before) so we don't crash-loop
        # into the same broken release.
        try:
            if ur.is_version_bad(new_ver, state_dir=AGENT_STATE_DIR):
                logger.warning(
                    f"pxmx-agent update to {new_ver} skipped (marked bad — rolled "
                    f"back before); staying on {current}.")
                ur.clear_pending(state_dir=AGENT_STATE_DIR)
                return
        except Exception as e:  # pragma: no cover - update_recovery unavailable
            logger.debug(f"bad-version check skipped: {e}")
        # new_ver can legitimately equal current here (the hash gate above is
        # authoritative; the version-bump CI can lag a real commit by a cycle) —
        # include the hash so the log line still shows something changed.
        logger.info(f"Updating pxmx-agent {current} → {new_ver} "
                   f"({old_hash[:7]} → {new_hash[:7]})")
        # Snapshot the current install-dir code BEFORE the swap so the watchdog
        # can restore it (file-tree rollback — the install dir is non-git) if the
        # new code crashes at boot. belt-and-suspenders alongside the version record.
        ts = time.strftime("%Y%m%d-%H%M%S")
        try:
            backup_dir = ur.snapshot_code(install_dir, ts, tree_list=["src"],
                                          state_dir=AGENT_STATE_DIR)
            # Verify the snapshot captured a COMPLETE tree before trusting it as a
            # rollback target. A truncated snapshot (the cs-svr-05 20:40 corruption)
            # is worse than no update — it strands rollback on broken code. If we
            # can't take a valid snapshot we ABORT the update (return) rather than
            # swap in new code with no way back; the next cycle retries.
            _snap = pathlib.Path(backup_dir) / "src" / "agent.py"
            if not (_snap.is_file()
                    and "async def run(self)" in _snap.read_text(errors="replace")):
                logger.error("pre-update snapshot at %s is INCOMPLETE (src/agent.py "
                             "missing/truncated) — aborting update to keep a valid "
                             "rollback point; retrying next cycle.", backup_dir)
                return
            ur.write_pending(backup_dir, from_version=current, to_version=new_ver,
                             ts=ts, state_dir=AGENT_STATE_DIR,
                             extra={"service_unit": "lm-pxmx-agent", "deadline": 90,
                                    "from_commit": installed_hash or old_hash,
                                    "to_commit": new_hash})
        except Exception as e:
            logger.error("pre-update snapshot failed (%s) — aborting update to keep "
                         "a valid rollback point; retrying next cycle.", e)
            return
        # Copy from the repo's agent directory into the install directory.
        src = pathlib.Path(repo_dir) / "agent"
        dst = pathlib.Path(install_dir)
        # ATOMIC per-item swap. The old code did `rmtree(dest)` then an in-place
        # `copytree` — if the update was interrupted mid-copytree (killed, OOM,
        # host bounce) it left a PARTIAL src/ tree that bricked startup (the
        # cs-svr-05 0.09 crash-loop: a truncated agent.py whose run() returned
        # immediately). Now each item is built under a `.new-<pid>` temp path
        # FULLY first (dest untouched), then renamed into place — so dest is
        # always either the complete old tree or the complete new tree, never a
        # half-written one. A crash leaves only stale temp dirs, cleaned below.
        # Swap each item in (skipping the local .env and venv).
        pid = os.getpid()
        for item in src.iterdir():
            if item.name in {".env", "venv"}:
                continue
            # Final path and temp paths for this item.
            dest = dst / item.name
            tmp_new = dst / f".{item.name}.new-{pid}"
            tmp_old = dst / f".{item.name}.old-{pid}"
            for _p in (tmp_new, tmp_old):   # clear leftovers from a prior aborted run
                if _p.is_dir():
                    shutil.rmtree(_p, ignore_errors=True)
                elif _p.exists():
                    try:
                        _p.unlink()
                    except OSError:
                        pass
            # Directories: copy fully, move the old aside, move the new in, delete the old.
            if item.is_dir():
                shutil.copytree(str(item), str(tmp_new))   # full copy; dest intact
                if dest.exists():
                    os.rename(str(dest), str(tmp_old))      # move old aside (atomic)
                os.rename(str(tmp_new), str(dest))          # move new in (atomic)
                shutil.rmtree(str(tmp_old), ignore_errors=True)
            # Files: copy then atomically replace.
            else:
                shutil.copy2(str(item), str(tmp_new))
                os.replace(str(tmp_new), str(dest))         # atomic file replace
        # Refresh install_dir/VERSION from the repo root so an agent installed
        # before the .NN migration doesn't keep a stale old-format copy that
        # get_version() would fall back to. Mirrors install_agent.sh.
        try:
            shutil.copy2(str(pathlib.Path(repo_dir) / "VERSION"), str(dst / "VERSION"))
        except Exception as e:
            logger.warning(f"self-update: could not refresh {dst}/VERSION: {e}")
        # Record the deployed commit.
        try:
            marker_path.write_text(new_hash + "\n")
        except Exception as e:
            logger.warning(f"self-update: could not write deployed SHA marker: {e}")
        # Reinstall requirements if the venv exists.
        pip = dst / "venv" / "bin" / "pip"
        req = dst / "requirements.txt"
        if pip.exists() and req.exists():
            subprocess.check_call([str(pip), "install", "-r", str(req), "-q"], timeout=120)
        # Schedule the external health-gate watchdog. The agent runs as root, so
        # no sudo — the script re-execs via systemd-run to escape our cgroup so it
        # survives our exit. Best-effort: a missing script (pre-reinstall) fails
        # silently and we just restart with no rollback (the pre-rollback behavior).
        try:
            subprocess.Popen(
                ["/usr/local/bin/lm-component-update-restart",
                 "--unit", "lm-pxmx-agent", "--state-dir", AGENT_STATE_DIR,
                 "--install-dir", str(dst), "--deadline", "90",
                 "--recovery-py", os.path.abspath(ur.__file__)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:  # pragma: no cover - script missing / not executable
            logger.debug(f"could not schedule update watchdog: {e}")
        # Clear the healthy marker BEFORE restarting so the new version MUST
        # re-prove health (re-auth → _touch_healthy_marker). Otherwise our own
        # marker survives into a broken new version that never clears it (e.g. a
        # corrupt tree whose run() returns before run()'s own clear), and the
        # rollback watchdog sees a "healthy" marker and declines to roll back —
        # exactly how the cs-svr-05 crash-loop escaped the safety net.
        try:
            self._clear_healthy_marker()
        except Exception:  # noqa: BLE001
            pass
        logger.info("Self-update applied — exiting so systemd relaunches on the new code")
        # Exit NON-ZERO (3) and let systemd relaunch us. We deliberately do NOT
        # `systemctl restart` ourselves: that runs inside our own cgroup, so
        # systemd's stop-phase SIGTERM kills the `systemctl` child mid-transaction
        # and can strand the agent offline (the anti-pattern lm core removed). The
        # unit's Restart=always relaunches on any exit; the nonzero code also keeps
        # us correct if the unit ever moves to Restart=on-failure, matching core's
        # BaseControlPlane restart contract (os._exit(3)).
        os._exit(3)

    async def trigger_update(self) -> None:
        """Force an immediate self-update check (Phase E ``update_agent`` long op).
        Runs the blocking git pull + sync + restart in an executor; returns if
        there is no repo or no new version (``_apply_update`` os._exit(3)s when
        it actually applies, so the caller's terminal result is only reached
        when the agent was already current)."""
        # Only needed here.
        import pathlib
        # Install directory and its self-update git checkout.
        install_dir = str(pathlib.Path(__file__).resolve().parent.parent)
        repo_dir = str(pathlib.Path(install_dir) / ".pxmx_repo")
        # No checkout: nothing to update from.
        if not os.path.isdir(os.path.join(repo_dir, ".git")):
            logger.warning("trigger_update: no .pxmx_repo checkout — skipping")
            return
        # Run the blocking update in a worker thread.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._apply_update, install_dir, repo_dir)

    # ── Proxmox API token provisioning (Phase F) ──────────────────────────────
    # The cs spoke has no pvesh, so the hub asks this agent to create the cs-hub
    # API token (root@pam!cs-hub) via the local pvesh. The token secret transits
    # the hub (unavoidable — the cs spoke must store it for sim-tag sync); it is
    # NEVER logged here and is zeroized after forwarding (the local `secret`
    # var is dropped when the task returns).

    async def _ensure_cs_hub_token(self, request_id: str = "auto", *, force: bool = False) -> None:
        """Provision (once, cached) the ``root@pam!cs-hub`` Proxmox API token and
        relay it up as ``CS_TOKEN_RESULT`` so the cs spoke (which has no pvesh)
        can call the Proxmox API for sim-tag sync — with NO manual key setup.

        Mirrors ``_ensure_console_token``: Proxmox never re-reveals a token secret
        after creation, so we delete+create ONCE (via local pvesh, as root on the
        Proxmox host) and cache the value for the agent's lifetime; later triggers
        (CS re-enable / cs-spoke reconnect / hub re-request) just RE-EMIT the
        cached value rather than rotating it — a rotation would invalidate the
        token the cs spoke is already using. ``force=True`` rotates. Best-effort;
        the secret is never logged. Mirrors bash ``handle_create_proxmox_token``."""
        # Token user and name.
        TOKEN_ID = "cs-hub"
        USER = "root@pam"
        if self._cs_hub_token and not force:
            # Already have it — re-send so a freshly-(re)connected cs spoke picks
            # it up. No pvesh, no rotation.
            await self.send_cs_event("CS_TOKEN_RESULT",
                                     {"request_id": request_id, "status": "provisioned",
                                      "token": self._cs_hub_token})
            return
        # Any failure is logged and reported as an error.
        try:
            # Delete any old token so a fresh secret is issued.
            try:
                await self._pvesh_action("delete",
                                         f"/access/users/{USER}/token/{TOKEN_ID}",
                                         json_out=False, timeout=10)
            except Exception:
                pass  # token may not exist yet — expected
            # Create the token (no privilege separation).
            data = await self._pvesh_action(
                "create", f"/access/users/{USER}/token/{TOKEN_ID}",
                "--privsep", "0", timeout=20)
            # Pull the secret from the reply.
            secret = ""
            if isinstance(data, dict):
                secret = str(data.get("value") or "").strip()
            # No secret: report the error.
            if not secret:
                logger.error(f"cs-hub token provision {request_id}: pvesh returned no value")
                await self.send_cs_event("CS_TOKEN_RESULT",
                                          {"request_id": request_id, "status": "error",
                                           "error": "pvesh returned no token value"})
                return
            # Cache the full token string and send it to the cs spoke.
            self._cs_hub_token = f"{USER}!{TOKEN_ID}={secret}"
            await self.send_cs_event("CS_TOKEN_RESULT",
                                     {"request_id": request_id, "status": "provisioned",
                                      "token": self._cs_hub_token})
            # Drop the local copy of the secret.
            del secret
            logger.info(f"Proxmox cs-hub token root@pam!cs-hub provisioned + relayed "
                        f"(request_id={request_id}, value not logged)")
        except Exception as e:  # noqa: BLE001
            logger.error(f"cs-hub token provision {request_id} failed: {e}")
            await self.send_cs_event("CS_TOKEN_RESULT",
                                      {"request_id": request_id, "status": "error",
                                       "error": str(e)[:300]})

    # Back-compat: the hub's CS_CREATE_PROXMOX_TOKEN path calls this name. Route
    # it through the cached provisioner so a re-request re-emits the SAME token
    # instead of rotating one the cs spoke is already using.
    async def _provision_proxmox_token(self, request_id: str) -> None:
        """
        Old entry point for token provisioning; returns the cached token, creating it on first use.
        """
        await self._ensure_cs_hub_token(request_id)

    async def _update_check_loop(self):
        """Check for new versions every 10 minutes and self-update when found."""
        # Only needed here.
        import pathlib
        await asyncio.sleep(120)  # wait before first check
        # Check forever; errors are logged at debug level and retried.
        while True:
            try:
                # Install directory and its self-update checkout.
                install_dir = str(pathlib.Path(__file__).resolve().parent.parent)
                repo_dir = str(pathlib.Path(install_dir) / ".pxmx_repo")
                # No checkout: check again later.
                if not os.path.isdir(os.path.join(repo_dir, ".git")):
                    await asyncio.sleep(600)
                    continue
                # Count new commits in a worker thread.
                loop = asyncio.get_running_loop()
                behind = await loop.run_in_executor(
                    None, self._git_behind_count, repo_dir
                )
                # Behind: apply the update (the process exits if it does).
                if behind > 0:
                    logger.info(f"Agent is {behind} commit(s) behind — applying update")
                    await loop.run_in_executor(
                        None, self._apply_update, install_dir, repo_dir
                    )
            except Exception as e:
                logger.debug(f"Update check: {e}")
            # Wait 10 minutes between checks.
            await asyncio.sleep(600)

    def _tiers_fallback(self, vms) -> Dict[str, str]:
        """Best tier map available when compute_vm_tiers could not finish.

        Prefers the last SUCCESSFUL map; falls back to the USB-only
        classification, which needs no subprocess. The old fallback was
        last-known-or-EMPTY, and last-known is empty on a fresh agent -- so a
        host whose first few passes timed out shipped every VM unclassified and
        stayed that way. Observed as the Class column reading all-unknown fleet
        wide while the agent was CPU-starved.
        """
        # Use the last good map if we have one.
        last = getattr(self, "_last_tiers", None)
        if last:
            return dict(last)
        # Otherwise classify by USB only.
        try:
            return usb_provision.usb_tiers_only((vms or {}).get("vms", []) or [])
        except Exception as e:  # noqa: BLE001
            logger.debug("tiers fallback failed: %s", e)
            return {}

    async def _slow_jobs_loop(self):
        """Periodic jobs that are NOT part of building a telemetry frame.

        These used to run INLINE in the telemetry loop, and that starved the
        systemd watchdog: ``_sd_watchdog_loop`` feeds WatchdogSec only while a
        telemetry tick COMPLETES (``_last_tick_done_ts``), so a guest-watchdog
        pass — bounded at 180s, and legitimately slow when it stops/starts a
        hung VM — held the tick open far past ``WatchdogSec=60``. systemd then
        killed the agent as hung and restarted it, forever:

            lm-pxmx-agent.service: Watchdog timeout (limit 1min)!
            lm-pxmx-agent.service: Scheduled restart job

        A ~70s kill/restart cycle on every host, which is what took the fleet
        down. The liveness signal must track the telemetry loop ALONE, so slow
        work belongs off it. Nothing is lost: the telemetry body only ever reads
        the CACHED results (``_last_usb_diag`` / ``current_guest_watchdog()``),
        so decoupling changes no frame content.

        Each job keeps its own cadence + deadline and its own error isolation —
        one failing must not stop the other.
        """
        await asyncio.sleep(45)   # let boot + the first telemetry ticks settle
        # Run forever, checking each job's schedule every 15 seconds.
        while True:
            now = time.time()
            # Time for the USB diagnostic: run it within its deadline and log a summary.
            if (now - getattr(self, "_last_usb_diag_ts", 0.0)) >= _USB_DIAG_INTERVAL_S:
                self._last_usb_diag_ts = now
                try:
                    self._last_usb_diag = await asyncio.wait_for(
                        usb_diagnostics.collect(self), timeout=_USB_DIAG_DEADLINE_S)
                    # Log the OUTCOME, not just failures. An empty USB
                    # diagnostics panel has two very different causes -- the
                    # agent never ran a collect, or it ran and found nothing --
                    # and without a success line the log cannot tell them apart,
                    # which is exactly the question asked when the panel is
                    # blank. One line per interval, so it is cheap.
                    _d = self._last_usb_diag or {}
                    logger.info(
                        "usb_diagnostics: present=%s known=%s missing=%s "
                        "lost_since_boot=%s passed_through=%s controllers=%s "
                        "boot_baseline=%s",
                        _d.get("present_count"), _d.get("known_count"),
                        len(_d.get("missing") or []),
                        len(_d.get("lost_since_boot") or []),
                        len(_d.get("passed_through") or []),
                        len(_d.get("controllers") or []),
                        (_d.get("boot_baseline") or {}).get("count"))
                except asyncio.TimeoutError:
                    logger.warning("usb_diagnostics exceeded %.0fs — keeping the "
                                   "last-known dongle diagnostic", _USB_DIAG_DEADLINE_S)
                except Exception as e:  # noqa: BLE001
                    # WARNING, not debug. A debug-level swallow here is how the
                    # bytes/str TypeError went unnoticed while every host
                    # reported an empty diagnostic -- the same way the dmesg
                    # quarantine scanner silently never fired for months. A
                    # collector that fails every cycle must be loud.
                    logger.warning("usb_diagnostics failed: %s: %s",
                                   type(e).__name__, e, exc_info=True)
            # Time for the guest watchdog: run a pass if client simulation is on.
            if (now - getattr(self, "_last_guest_wd_ts", 0.0)) >= guest_watchdog.WATCHDOG_INTERVAL_S:
                self._last_guest_wd_ts = now
                try:
                    if self.cs_enabled:
                        await asyncio.wait_for(guest_watchdog.run_pass(self),
                                               timeout=_GUEST_WD_DEADLINE_S)
                except asyncio.TimeoutError:
                    logger.warning("guest_watchdog pass exceeded %.0fs — abandoning "
                                   "this sweep; it resumes next cadence",
                                   _GUEST_WD_DEADLINE_S)
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"guest_watchdog failed: {e}")
            await asyncio.sleep(15)

    async def _sd_watchdog_loop(self):
        """Feed systemd's WatchdogSec only while the telemetry loop is ACTUALLY
        ADVANCING. Pairs with WatchdogSec=60 + NotifyAccess=main in
        lm-pxmx-agent.service. No-op outside systemd (_sd_notify checks
        NOTIFY_SOCKET).

        This used to ping on a bare timer, which reported liveness for the
        watchdog coroutine rather than for the agent. An agent whose telemetry
        had seized still ran the event loop, so ``asyncio.sleep`` kept returning
        and systemd was told "healthy" every 20s indefinitely — three hosts sat
        wedged for six hours with `Restart=always` never firing, because nothing
        had crashed. ``_COLLECT_DEADLINE_S`` above already names this failure
        ("the frozen tick #N the operator saw"); the liveness signal simply was
        not wired to it.

        Progress = ``_last_tick_done_ts``, stamped only when a telemetry tick
        COMPLETES (a raising tick takes the except path and leaves it untouched).
        Deliberately NOT gated on the websocket: a disconnected-but-healthy agent
        keeps ticking and must keep feeding, which is the property the old fixed
        cadence was protecting. Stop feeding and systemd restarts us inside
        WatchdogSec.
        """
        def _env_int(name, default, floor=1):
            """Read an integer from the environment, at least ``floor``; the default if unset or
            invalid.
            """
            # Parse and clamp; fall back to the default on bad input.
            try:
                return max(floor, int(os.environ.get(name, str(default))))
            except (TypeError, ValueError):
                return default

        interval = _env_int("LM_SD_NOTIFY_INTERVAL_S", 20, floor=5)
        # A tick is overdue after N cadences (the cadence itself is dynamic: ~60s
        # idle, ~3s during provisioning), floored so a slow collect on a busy host
        # — bounded by _COLLECT_DEADLINE_S — can never look like a stall.
        stall_mult = _env_int("LM_PXMX_WATCHDOG_STALL_MULT", 3)
        stall_floor = _env_int("LM_PXMX_WATCHDOG_STALL_FLOOR_S", 180)
        # Before the first tick completes (startup: spoke resolve, auth, first
        # collect) there is no progress signal yet, so feed unconditionally.
        startup_grace = _env_int("LM_PXMX_WATCHDOG_STARTUP_GRACE_S", 300)
        # When we started (for the startup grace period).
        started = time.time()

        _sd_notify("READY=1")  # harmless under Type=simple
        # When we stopped feeding systemd, if we have.
        starved_since = None
        # Check progress every interval.
        while True:
            # Feed unless telemetry has stalled.
            feed, why = True, ""
            try:
                # Time the last telemetry tick finished.
                last = getattr(self, "_last_tick_done_ts", None)
                # None yet: stall only after the startup grace period.
                if last is None:
                    if (time.time() - started) > startup_grace:
                        feed = False
                        why = (f"no telemetry tick completed within {startup_grace}s of start")
                else:
                    # Otherwise: stalled if the last tick is older than the threshold.
                    cadence = getattr(self, "_last_interval_s", None) or 60
                    stall_after = max(stall_floor, stall_mult * cadence)
                    age = time.time() - last
                    if age > stall_after:
                        feed = False
                        why = (f"last telemetry tick completed {age:.0f}s ago "
                               f"(cadence {cadence}s, stall threshold {stall_after:.0f}s)")
            except Exception as e:  # noqa: BLE001
                # Fail OPEN: a defect in this check must never restart a healthy
                # agent. Only an affirmative stall verdict withholds the ping.
                logger.debug("sd watchdog progress check failed (feeding anyway): %s", e)
                feed, why = True, ""

            # Healthy: ping systemd (and log recovery if we were starved).
            if feed:
                if starved_since is not None:
                    logger.warning("agent watchdog: telemetry advancing again after %.0fs "
                                   "— resuming systemd pings", time.time() - starved_since)
                    starved_since = None
                try:
                    _sd_notify("WATCHDOG=1")
                except Exception:  # noqa: BLE001
                    pass
            elif starved_since is None:
                # Log the verdict ONCE; systemd restarts us within WatchdogSec.
                starved_since = time.time()
                logger.error("agent watchdog: WEDGED — %s. Withholding systemd pings so "
                             "WatchdogSec restarts this agent.", why)
            await asyncio.sleep(interval)

    async def _resolve_spoke_url(self) -> None:
        """Turn the resolve sentinel (``""``/``"auto"``/``None``) into a concrete
        ``ws(s)://host:port/ws/agent`` URL.

        Two sources, in order:
          1. ``self.spoke_ip`` — the operator gave ONLY an IP. Probe its known
             agent-listener endpoints (wss:443, ws:8767, wss:8443, ws:8766) and
             use the first that answers a WebSocket upgrade, so scheme/port/path
             are auto-determined. If nothing answers yet (spoke still booting) we
             leave the sentinel so the next reconnect re-probes — never fatal.
          2. Otherwise auto-discover the hub box via DNS (``lm-hub.<suffix>``)
             then mDNS and target its pxmx-agent listener.
        Best-effort throughout: on no result the sentinel is left in place so
        run()'s reconnect loop retries."""
        # Already have a concrete URL.
        if self.spoke_url not in ("", "auto", None):
            return
        # Load the discovery helpers (package or flat import).
        try:
            from .discovery import discover_hub_url, resolve_agent_url
        except ImportError:
            try:
                from discovery import discover_hub_url, resolve_agent_url
            except ImportError:
                logger.warning("discovery module unavailable — cannot resolve the "
                               "spoke; pass --spoke-ip/--spoke-url or set SPOKE_IP/SPOKE_URL.")
                return

        # 1. Operator supplied only an IP → probe its /ws/agent endpoints.
        if self.spoke_ip:
            url = await asyncio.to_thread(resolve_agent_url, self.spoke_ip, 5.0)
            if url:
                self.spoke_url = url
                logger.info(f"Resolved spoke agent listener at {self.spoke_url} "
                            f"(from --spoke-ip {self.spoke_ip})")
            else:
                logger.warning(
                    f"No agent listener answered at {self.spoke_ip} yet "
                    "(spoke still booting, or wrong IP) — will re-probe on reconnect.")
            return

        # 2. No IP given → fall back to hub auto-discovery.
        # No IP given: auto-discover the hub.
        url = await asyncio.to_thread(discover_hub_url, 5.0, None, True)
        if url:
            self.spoke_url = _normalize_spoke_url(url)
            logger.info(f"Auto-discovered hub (agent listener) at {self.spoke_url}")
        else:
            logger.warning("Hub auto-discovery found no hub (no lm-hub DNS record / "
                           "mDNS broadcast); will retry on reconnect. Pass --spoke-ip to pin.")

    # ── Update-recovery healthy marker ──────────────────────────────────────
    def _clear_healthy_marker(self) -> None:
        """Drop a stale ``healthy`` marker on boot so a fresh start must re-prove
        health (the external update watchdog treats the marker as the positive
        "new code booted OK" signal)."""
        try:
            # Delete the marker if it exists.
            m = os.path.join(AGENT_STATE_DIR, "healthy")
            if os.path.exists(m):
                os.remove(m)
        except Exception:  # pragma: no cover - state dir missing / not writable
            pass

    def _touch_healthy_marker(self) -> None:
        """Mark the agent healthy after spoke auth completes — the watchdog's
        positive health signal (presence => new code booted + authed)."""
        try:
            # Create the empty marker file.
            os.makedirs(AGENT_STATE_DIR, exist_ok=True)
            open(os.path.join(AGENT_STATE_DIR, "healthy"), "w").close()
        except Exception as e:  # pragma: no cover - state dir not writable
            logger.debug(f"could not write healthy marker: {e}")

    async def run(self):
        """Main agent loop — connect, auth, run telemetry/provision/command/watchdog tasks, reconnect with backoff.

        Spawns the self-update check loop and the systemd watchdog loop, then
        reconnects forever (exponential-ish backoff) on socket loss; re-raises
        on repeated auth failure so a bad secret doesn't spin forever.
        """
        # Only needed here.
        import websockets
        # Route uncaught asyncio-task exceptions through the PxmxAgent logger so
        # their tracebacks relay to the hub (Setup → Agent Logs + AppBuilder),
        # not just the local file. Set here because the loop is now running.
        # Log uncaught asyncio task exceptions through the relayed logger.
        try:
            asyncio.get_running_loop().set_exception_handler(self._asyncio_exception_relay)
        except Exception:  # noqa: BLE001
            pass
        # Clear any stale healthy marker from a prior boot — a fresh start must
        # re-prove health (re-auth with the spoke) before the update watchdog
        # treats it as the "new code booted OK" signal. Without this a
        # crash-looping new version could inherit a stale marker and the watchdog
        # would never roll back.
        # Fresh start must re-prove health; reset backoff and auth-failure count.
        self._clear_healthy_marker()
        backoff = 5
        _consecutive_auth_fails = 0
        self._start_os_scan(True)
        # Start the self-update and systemd watchdog loops.
        asyncio.create_task(self._update_check_loop())
        asyncio.create_task(self._sd_watchdog_loop())
        asyncio.create_task(remote_usb.run_loop(self))
        # Host tuning, re-asserted on every start. The installer applies the
        # same settings, but an installer-only change reaches NEW hosts and
        # silently skips every deployed one -- which is how a setting ends up
        # true on some boxes and not others with nothing reporting it. Off the
        # event loop: it shells out to systemctl.
        asyncio.create_task(asyncio.to_thread(host_tuning.apply_all))
        # Slow periodic jobs, deliberately OFF the telemetry loop so they
        # can never starve the systemd watchdog (see _slow_jobs_loop).
        asyncio.create_task(self._slow_jobs_loop())
        # Work out the spoke URL, then connect forever.
        await self._resolve_spoke_url()
        while True:
            # Re-discover each pass while the URL is still the sentinel so a hub
            # that comes up after this agent (or moves) is found without a restart.
            if self.spoke_url in ("", "auto", None):
                await self._resolve_spoke_url()
            # If resolution STILL didn't produce a usable URL (spoke booting, probe
            # missed), do NOT dial — connecting to an empty URL raises
            # "InvalidURI: scheme isn't ws or wss", logging a spurious drop and
            # burning a backoff cycle (the reconnect blip seen on the Details page).
            # Wait briefly and re-probe on the next pass instead.
            if self.spoke_url in ("", "auto", None):
                await asyncio.sleep(5)
                continue
            # One connection; return means it closed cleanly.
            try:
                await self._connect_once()
                backoff = 5  # reset on clean disconnect
                _consecutive_auth_fails = 0
                # Reconnect diagnostics — surfaced on the Details page (remote
                # boxes have no console). A clean return = the socket dropped
                # (spoke/hub restart or net blip); we reconnect on the next pass.
                self._reconnect_count = getattr(self, "_reconnect_count", 0) + 1
                self._last_disconnect_reason = "connection closed (spoke/hub restart or network)"
                self._last_disconnect_ts = time.time()
            # Credentials rejected.
            except _AuthError:
                _consecutive_auth_fails += 1
                self._last_disconnect_reason = "auth rejected by spoke — awaiting admin approval"
                self._last_disconnect_ts = time.time()
                logger.warning(
                    "Authentication rejected by spoke — clearing stale secret and "
                    "retrying zero-touch (will await re-approval). "
                    "Approve this Proxmox node agent from the LM WebUI: Setup → Spokes & Agents (Agents tile)."
                )
                self._clear_secret()
                # If the fallback static secret is also rejected, force zero-touch so
                # the admin can re-provision rather than looping on a bad secret.
                if _consecutive_auth_fails >= 2 and self.secret:
                    logger.warning("Pre-configured secret also rejected — entering zero-touch provisioning.")
                    self.secret = None
                await asyncio.sleep(5)
            # Network or WebSocket failure.
            except (OSError, websockets.exceptions.WebSocketException) as e:
                self._last_disconnect_reason = f"connect failed: {type(e).__name__}: {str(e)[:120]}"
                self._last_disconnect_ts = time.time()
                logger.warning(f"Connection to {self.spoke_url} failed: {e} — retrying in {backoff}s")
                # If the operator pinned only an IP, a failure may mean the spoke
                # restarted on a different scheme/port (e.g. gained/lost its TLS
                # cert). Drop back to the resolve sentinel so the next pass
                # re-probes its endpoints instead of hammering a now-stale URL.
                if self.spoke_ip:
                    self.spoke_url = ""
                await asyncio.sleep(backoff)
                # Cap at 20s (was 120s): the agent↔spoke link is LAN, and the
                # spoke restarts often (updates / cert-arm / mTLS). A 120s cap
                # left the agent disconnected up to 2 min after a spoke bounce
                # — a big slice of the "several-minute lag after an update". 20s
                # keeps reconnect prompt without hammering a genuinely-down spoke.
                backoff = min(backoff * 2, 20)
            # Anything else.
            except Exception as e:
                logger.error(f"Unexpected error: {e} — retrying in {backoff}s")
                await asyncio.sleep(backoff)
                # Cap at 20s (was 120s): the agent↔spoke link is LAN, and the
                # spoke restarts often (updates / cert-arm / mTLS). A 120s cap
                # left the agent disconnected up to 2 min after a spoke bounce
                # — a big slice of the "several-minute lag after an update". 20s
                # keeps reconnect prompt without hammering a genuinely-down spoke.
                backoff = min(backoff * 2, 20)

    def _wss_ssl_context(self, spoke_url: str):
        """Build the SSL context for a ``wss://`` connect to the spoke.

        Returns ``(ssl_ctx, mode_str)``. ``ssl_ctx`` is None only on a build
        failure or a misconfigured CA path — the caller then connects with
        ``ssl=None`` and ``websockets`` refuses a ``wss://`` URI ("ssl=None is
        incompatible with a wss:// URI"), so the agent retry-loops with the
        error logged rather than silently degrading security.

        Modes (mirror ``BaseControlPlane._client_ssl_ctx`` in lm core):
          * verify OFF (default) — ``ssl._create_unverified_context()``:
            encrypted but the spoke cert is NOT authenticated (lab default
            while cert deployment is in progress).
          * verify ON (``LM_HUB_TLS_VERIFY=1``):
            - ``LM_HUB_CA_CERT`` set + readable → ``create_default_context(
              cafile=…)`` pins the spoke CA (self-signed / private-CA case).
            - no CA path → ``create_default_context()`` trusts the SYSTEM
              store (public-CA / Let's Encrypt case) — so an LE-signed spoke
              cert verifies with ``LM_HUB_TLS_VERIFY=1`` alone, no CA file
              (previously the agent required a pinned CA even for public CAs,
              so the agent→spoke leg couldn't verify an LE cert without one).
            - CA path set but MISSING → log ERROR + return ``(None, …)``:
              never silently downgrade an operator who asked for verification
              to an unverified context (the footgun: they'd believe the spoke
              cert is authenticated when it isn't).
        """
        # Only needed here.
        import ssl as _ssl
        # Plain ws:// needs no TLS context.
        if not (spoke_url or "").lower().startswith("wss://"):
            return None, "plaintext (loopback/legacy)"
        # Build the context; failure means no TLS.
        try:
            # Verification requested.
            if os.environ.get("LM_HUB_TLS_VERIFY", "0").strip() in ("1", "true", "yes"):
                # Optional CA file to pin.
                ca = os.environ.get("LM_HUB_CA_CERT", "").strip()
                if ca and not os.path.isfile(ca):
                    logger.error("wss: LM_HUB_TLS_VERIFY=1 but CA path %s does not "
                                 "exist — refusing to silently downgrade to "
                                 "unverified. Fix the path or unset LM_HUB_TLS_VERIFY.", ca)
                    return None, "TLS disabled (CA path missing)"
                # Pin the given CA.
                if ca:
                    ctx = _ssl.create_default_context(cafile=ca)
                    return ctx, f"TLS verified (CA={ca})"
                # No pinned CA → system trust store (public-CA / Let's Encrypt).
                ctx = _ssl.create_default_context()
                return ctx, "TLS verified (system trust store)"
            # NOTE: the public name is ssl.create_default_context(); the
            # unverified builder is the PRIVATE ssl._create_unverified_context()
            # (leading underscore). Calling ssl.create_unverified_context()
            # raises AttributeError → ssl_ctx=None → websockets rejects
            # ssl=None on a wss:// URI and the agent retry-loops forever.
            ctx = _ssl._create_unverified_context()
            return ctx, "TLS unverified (self-signed cert)"
        except Exception as e:
            logger.warning(f"wss SSL context build failed: {e}; connecting without TLS")
            return None, "TLS disabled (context build failed)"

    def _verified_frame(self, message: str) -> Optional[Dict[str, Any]]:
        """Return the parsed body of a post-auth frame signed with our secret, else None.

        The spoke (agent_hosting.send_to_agent) signs every frame it sends after
        auth as ``<sig>.<body>``. An unsigned frame, a frame signed with another
        key, or any frame while we hold no secret is an injection: it would
        otherwise reach RUN_COMMAND / WRITE_FILE, which run as root. This mirrors
        the spoke's own rule (BaseControlPlane drops unsigned frames).
        """
        # Split off the signature and verify it over the exact received bytes.
        sig, body = split_frame(message)
        if not sig or not self.secret or not self.signer.verify_bytes(body.encode(), sig):
            logger.warning("Unsigned or invalid signature — dropping")
            return None
        # Parse only after the signature checks out.
        return json.loads(body)

    async def _connect_once(self):
        """Make one connection to the spoke: authenticate (or wait for approval), then run the
        command/telemetry loops until the socket closes.
        """
        # Only needed here.
        import websockets
        logger.info(f"pxmx-agent {version} connecting to {self.spoke_url}...")

        # TLS: a wss:// spoke_url gets an SSL context (verify-off by default;
        # LM_HUB_TLS_VERIFY=1 verifies — pinned CA via LM_HUB_CA_CERT, else the
        # system trust store for a public-CA / Let's Encrypt spoke cert). ws://
        # stays plaintext. Mirrors BaseControlPlane._client_ssl_ctx in lm core.
        ssl_ctx, _tls_mode = self._wss_ssl_context(self.spoke_url)
        # INFO so the mode reaches the hub via the WebSocketLogHandler relay
        # (PxmxAgent prefix); pairs with the "Connection to ... failed" warning
        # in run() to form a TLS troubleshooting trail.
        logger.info("TLS mode: %s", _tls_mode)

        # WS keepalive: 30s ping / 90s pong timeout (env-overridable via
        # LM_WS_PING_INTERVAL_S / LM_WS_PING_TIMEOUT_S) to match the hub<->spoke
        # and spoke->agent legs — NOT the websockets library default 20s/20s.
        # See _ws_keepalive_env above for why the default kills idle VNC sessions.
        # Open the WebSocket with the configured keepalive settings.
        async with websockets.connect(
            self.spoke_url, ssl=ssl_ctx,
            ping_interval=_ws_keepalive_env("LM_WS_PING_INTERVAL_S", 30.0),
            ping_timeout=_ws_keepalive_env("LM_WS_PING_TIMEOUT_S", 90.0),
        ) as websocket:
            # Keep a reference for other senders.
            self.websocket = websocket

            # 1. Agent → Spoke handshake
            # Send without secret if we don't have one yet (zero-touch provisioning)
            # Handshake: our id plus a secret or onboarding credentials.
            handshake: Dict[str, Any] = {"agent_id": self.agent_id}
            if self.secret:
                handshake["secret"] = self.secret
            elif self.onboarding_psk and self.tenant_hint:
                # Zero-touch onboarding key: relayed by the spoke to the hub for
                # tenant-scoped validation. Only relevant pre-approval — once
                # provisioned, self.secret takes over and this stops being sent.
                handshake["onboarding_psk"] = self.onboarding_psk
                handshake["tenant_hint"] = self.tenant_hint
            # install_uuid + hostname let the hub detect a clone-and-rename of this
            # node and carry over the agent's config/approval. Empty install_uuid =
            # .env unwritable → hub skips correlation (agent treated as before).
            # Identify the install and host.
            if self.install_uuid:
                handshake["install_uuid"] = self.install_uuid
            if self.hostname:
                handshake["hostname"] = self.hostname
            # Send the handshake.
            await websocket.send(json.dumps(handshake))

            # 2. Hub response — may be APPROVAL_REQUIRED, HUB_VERIFIED, or 1008 close
            # Wait up to 5 seconds for the spoke's reply; a policy close means auth failed.
            try:
                hub_proof = json.loads(await asyncio.wait_for(websocket.recv(), timeout=5.0))
            except Exception as exc:
                if "1008" in str(exc) or "policy violation" in str(exc).lower() or "Authentication" in str(exc):
                    raise _AuthError(str(exc)) from exc
                raise

            # The spoke's answer.
            hub_status = hub_proof.get("status")

            # ── Zero-touch: pending admin approval ────────────────────────────
            if hub_status == "APPROVAL_REQUIRED":
                logger.info(
                    f"Agent '{self.agent_id}' is waiting for admin approval. "
                    "Approve this Proxmox node agent from the LM WebUI: Setup → Spokes & Agents (Agents tile)."
                )
                # Wait for the approval message.
                async for raw in websocket:
                    # Onboarding status frames ({"status":...}) are raw JSON;
                    # signed frames are <sig>.<body>. Accept either.
                    msg = json.loads(raw if raw[:1] == "{" else split_frame(raw)[1])
                    # Approved: save the issued secret and reconnect with it.
                    if msg.get("status") == "APPROVED":
                        provisioned_secret = msg.get("secret")
                        if provisioned_secret:
                            logger.info(f"Agent '{self.agent_id}' approved! Reconnecting with provisioned secret.")
                            self.secret = provisioned_secret
                            self.signer = MessageSigner(self.secret)
                            self._save_secret(provisioned_secret)
                        return  # retry loop reconnects with the new secret
                return  # connection closed before approval

            # ── Normal authenticated flow ─────────────────────────────────────
            if hub_status != "HUB_VERIFIED":
                logger.error(f"Spoke failed identity proof: {hub_proof}")
                await websocket.close(1008, "Spoke identity not verified")
                raise _AuthError(f"Spoke identity proof failed: {hub_proof}")

            # Confirm and finish authentication.
            await websocket.send(json.dumps({"status": "HUB_OK"}))
            logger.info("Spoke identity verified. Auth complete.")
            # New code booted + authed with the spoke → mark healthy. The external
            # update watchdog treats this marker as the "new version is good"
            # signal; its absence past the deadline triggers a rollback.
            self._touch_healthy_marker()

            # Flush anything logged while the socket was down (startup,
            # reconnect gap) now that we're connected + authed, then continue
            # streaming live. The handler itself stays installed for the
            # process lifetime (added in __init__).
            self._ws_log_handler.flush_buffered()

            # Start the heartbeat and telemetry loops.
            heartbeat_task = asyncio.create_task(self._heartbeat_loop())
            telemetry_task = asyncio.create_task(self._telemetry_loop())

            # Resume client-simulation mode from persisted config if the hub
            # hasn't (re-)pushed UPDATE_CONFIG this session. Without this a
            # self-update restart drops CS mode — and auto-provisioning with
            # it — until the hub happens to re-push, which can be lost in a
            # loaded spoke's request backlog. The websocket is up here, so
            # telemetry/CS frames can flow. A later UPDATE_CONFIG just refreshes
            # self.config (same enabled state → no redundant restart).
            # Restore client simulation if the saved config had it on.
            if not self.cs_enabled and bool(
                    (self.config.get("client_simulation") or {}).get("enabled")):
                logger.info("Resuming client_simulation mode from persisted config")
                await self._set_cs_enabled(True)

            # Handle incoming commands until the socket closes.
            try:
                async for message in websocket:
                    # Wire form <sig>.<body>: verify the RECEIVED body bytes
                    # directly, parse once (matches the hub's new frame format).
                    # Drop unsigned or forged frames (see _verified_frame).
                    msg_data = self._verified_frame(message)
                    if msg_data is None:
                        continue

                    # Unpack the command type, data and correlation id.
                    payload  = msg_data.get("payload", {})
                    cmd_type = payload.get("type")
                    data     = payload.get("data", {})
                    corr_id  = msg_data.get("header", {}).get("correlation_id")

                    # DEBUG, not INFO: routine per-command trace (polls arrive
                    # continuously); meaningful commands log their own INFO line
                    # (e.g. UPDATE_CONFIG → "client_simulation enabled=true").
                    # See logging-observability-contract.md (normalization).
                    logger.debug(f"Command: {cmd_type}")
                    # Default reply for unknown commands.
                    result = {"status": "ERROR", "message": "Unknown command"}

                    # Keepalive: for potentially-slow commands, emit periodic
                    # AGENT_PROGRESS frames while the handler runs so the spoke
                    # (and hub) extend their response deadlines instead of timing
                    # out on a busy backend. Cancelled just before the ack below.
                    # For slow commands, send progress pings so the spoke does not time out.
                    _prog_task = None
                    if cmd_type in _KEEPALIVE_CMDS and corr_id:
                        _prog_task = asyncio.create_task(
                            self._emit_command_progress(websocket, corr_id, cmd_type))

                    # Merge new config, save it, and react to changed settings.
                    if cmd_type == "UPDATE_CONFIG":
                        try:
                            data = remote_usb.filter_stale_remote_usb_config(
                                self.config, data)
                        except ValueError as exc:
                            result = {"status": "ERROR", "message": str(exc)}
                        else:
                            old_cs = bool((self.config.get("client_simulation") or {}).get("enabled"))
                            # Deep-merge, don't wholesale-replace: partial pushes from
                            # the UI save (enabled/tenant only) and the CS bridge
                            # (full usb_config) otherwise clobber each other, wiping
                            # client_simulation.usb_config. See _deep_merge_config.
                            self.config = _deep_merge_config(self.config, data)
                            # Persist the MERGED config so a restart resumes from the
                            # full last-known config (not just the last partial push).
                            self._save_persisted_config(self.config)
                            # The hub has (re)confirmed current settings this session.
                            if "client_simulation" in (data or {}):
                                self._cs_config_synced = True
                            if "remote_usb" in (data or {}):
                                self._remote_usb_config_synced = True
                            # Turn client simulation on or off if it changed.
                            new_cs = bool((self.config.get("client_simulation") or {}).get("enabled"))
                            if old_cs != new_cs:
                                await self._set_cs_enabled(new_cs)
                            # Managed crontab: apply immediately when included.
                            if "managed_crontab" in data:
                                self._managed_crontab_status = await managed_crontab.apply_managed_crontab(
                                    self.config.get("managed_crontab") or "")
                                self._last_cron_reconcile = time.time()
                            result = {"status": "SUCCESS", "message": "Config updated"}

                    # VM list.
                    elif cmd_type == "GET_VM_LIST":
                        result = await self.get_vm_list()

                    # Node stats.
                    elif cmd_type == "GET_NODE_STATS":
                        result = await self.get_node_stats()

                    # System metrics.
                    elif cmd_type == "GET_SYSTEM_STATS":
                        result = await self.collect_metrics()

                    # Change the log level.
                    elif cmd_type == "SET_LOG_LEVEL":
                        level = set_log_level(data.get("enabled"))
                        result = {"status": "SUCCESS",
                                  "message": f"Log level → {logging.getLevelName(level)}"}

                    # The hub renames this agent (tenant-prefixed id). Verified against
                    # our install_uuid so a same-named sibling can't be renamed by mistake.
                    elif cmd_type == "SET_AGENT_ID":
                        result = self._apply_assigned_agent_id(data, websocket)

                    # Run a local command in a worker thread.
                    elif cmd_type == "RUN_COMMAND":
                        # Remote Console: the hub relayed a signed RUN_COMMAND
                        # down through the owning spoke (Global-Admin gated +
                        # audit-logged at the hub). allow_shell mirrors the WebUI
                        # Debug knob; the runner enforces the allowlist otherwise,
                        # a timeout, and an output cap. Off the loop (subprocess).
                        try:
                            from .command_runner import run_local_command
                            result = await asyncio.to_thread(
                                run_local_command,
                                data.get("command", ""),
                                bool(data.get("allow_shell", False)),
                                float(data.get("timeout", 30.0) or 30.0))
                        except Exception as _rce:
                            result = {"ok": False, "rc": None, "stdout": "", "stderr": "",
                                      "truncated": False, "error": f"runner error: {_rce}"}

                    # Client-simulation sub-commands.
                    elif cmd_type == "CS_COMMAND":
                        # Client-Simulation command. Fast commands (start/stop/
                        # reboot/snapshot vm, batches, unlock_template,
                        # clear_provision_lock, clear_usb_quarantine) are sync
                        # (<15s). Long ops (delete_vm, reclone_vm, clone_lxc,
                        # provision_unassigned, backup, reseed, update_agent) use
                        # the accepted+progress+terminal CS_COMMAND_RESULT pattern
                        # (Phase E) — handle_cs_command spawns them and returns
                        # ACCEPTED. Guarded by cs_guard; ERROR if CS is off.
                        result = await cs_commands.handle_cs_command(
                            self, data.get("action"), data or {})

                    # Create the Proxmox token in the background and reply right away.
                    elif cmd_type == "CS_CREATE_PROXMOX_TOKEN":
                        # Phase F: hub asks us to create the cs-hub Proxmox API
                        # token (we have local pvesh; the cs spoke doesn't). Ack
                        # accepted immediately; the token task emits
                        # CS_TOKEN_RESULT up (hub → CS_STORE_PROXMOX_TOKEN).
                        request_id = data.get("request_id")
                        task = asyncio.create_task(
                            self._provision_proxmox_token(request_id))
                        self._cs_long_ops.add(task)
                        task.add_done_callback(self._cs_long_ops.discard)
                        result = {"status": "ACCEPTED", "request_id": request_id}

                    # Single VM action.
                    elif cmd_type == "PXMX_VM_ACTION":
                        # Hypervisors view lifecycle: start/stop/reboot/snapshot
                        # ANY vmid (unguarded — real tenant VMs, not the sim
                        # 90000 floor). Fast qm/pct ops; the spoke allows a 30s
                        # window for stop/snapshot. `kind` (qemu/lxc) is passed
                        # by the hub to skip a detect_guest_type round-trip.
                        try:
                            res = await pve_cmds.vm_action_any(
                                data.get("vmid"), data.get("action"),
                                kind=data.get("type"),
                                snapshot_name=data.get("snapshot_name"),
                                backup_opts=data.get("backup"))
                            result = {"status": "SUCCESS", **res}
                        except pve_cmds.PveError as e:
                            result = {"status": "ERROR", "message": str(e)}

                    # Same action on many VMs, at most 6 at a time.
                    elif cmd_type == "PXMX_VM_ACTION_BULK":
                        # ONE message → the SAME action on MANY VMs on this node
                        # (the Hypervisors bulk start/stop/reboot/snapshot/backup),
                        # instead of one PXMX_VM_ACTION per VM. Run bounded-
                        # concurrent; one VM's failure never sinks the rest. Each
                        # item: {vmid, type?, snapshot_name?, backup?}.
                        _items = data.get("items") or []
                        _action = data.get("action")
                        _sem = asyncio.Semaphore(6)

                        async def _bulk_one(it):
                            """Run the action on one VM and return a per-VM result (never raises).
                            """
                            # Limit concurrency.
                            async with _sem:
                                try:
                                    r = await pve_cmds.vm_action_any(
                                        it.get("vmid"), _action, kind=it.get("type"),
                                        snapshot_name=it.get("snapshot_name"),
                                        backup_opts=it.get("backup"))
                                    return {"vmid": it.get("vmid"), "ok": True, **r}
                                except pve_cmds.PveError as e:
                                    return {"vmid": it.get("vmid"), "ok": False, "error": str(e)}
                                except Exception as e:  # noqa: BLE001
                                    return {"vmid": it.get("vmid"), "ok": False, "error": str(e)}

                        # Run all and collect the results.
                        _res = await asyncio.gather(
                            *[_bulk_one(it) for it in _items if isinstance(it, dict)])
                        result = {"status": "SUCCESS", "results": list(_res)}

                    # List storages usable for backups.
                    elif cmd_type == "PXMX_LIST_STORAGE":
                        # Backup-capable storages on this host for the Setup →
                        # Hypervisors dropdown (auto-list-from-host).
                        try:
                            result = {"status": "SUCCESS",
                                      **(await pve_cmds.list_backup_storages())}
                        except Exception as e:
                            result = {"status": "ERROR", "message": str(e)}

                    # Change the tenant tag on VMs.
                    elif cmd_type == "PXMX_RETAG_TENANT":
                        # Cross-tenant migration: swap a tenant's proxmox_tag on
                        # every VM/CT that carries it (old_tag -> new_tag).
                        try:
                            result = await pve_cmds.retag_tenant(
                                data.get("old_tag", ""), data.get("new_tag", ""))
                        except Exception as e:
                            result = {"status": "ERROR", "message": str(e)}

                    # Read-only evidence; never start the preflight or a recovery action.
                    elif cmd_type == "PXMX_SAFETY_EVIDENCE":
                        result = await pve_cmds.diagnostic_response(
                            pve_cmds.safety_evidence(), timeout=10, description="safety evidence")

                    elif cmd_type == "PXMX_DRAIN_RECHECK":
                        result = await pve_cmds.diagnostic_response(
                            pve_cmds.drain_recheck(), timeout=10, description="drain recheck")

                    elif cmd_type == "PXMX_EVAC_OBSERVATION":
                        result = await pve_cmds.diagnostic_response(
                            pve_cmds.evac_observation(), timeout=15, description="evacuation observation")

                    # Node maintenance mode.
                    elif cmd_type == "OS_MAINTENANCE":
                        # HA maintenance mode around a hub auto-reboot of a
                        # clustered host (see pve_cmds.node_maintenance).
                        try:
                            action = str((data or {}).get("action") or "status")
                            if action == "enable" or action.startswith("enable-preflight:"):
                                await _require_maintenance_spoke_guard(data or {})
                            result = await pve_cmds.node_maintenance(
                                action)
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    # HA maintenance on/off for any node of this cluster (the
                    # hub's Hypervisors → Nodes "Maintenance" button).
                    elif cmd_type == "PXMX_NODE_MAINTENANCE":
                        try:
                            if (data or {}).get("enable") is True:
                                await _require_maintenance_spoke_guard(data or {})
                            result = await pve_cmds.set_ha_node_maintenance(
                                (data or {}).get("node"), (data or {}).get("enable"))
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    # Reboot a node that is in HA maintenance mode (pve_cmds re-checks it live).
                    elif cmd_type == "PXMX_NODE_REBOOT":
                        async def _reboot_this_host():
                            """Reboot this host the way OS_REBOOT does, refused while provisioning runs."""
                            from . import os_update
                            if (usb_provision.current_prov_run().get("running")
                                    or usb_provision.current_reclone_state().get("status") == "running"
                                    or usb_provision.current_deleting_vmids()):
                                return {"status": "ERROR",
                                        "message": "refusing to reboot: provisioning work is running"}
                            return await asyncio.to_thread(os_update.reboot_node)
                        try:
                            result = await pve_cmds.reboot_ha_node(
                                (data or {}).get("node"), _reboot_this_host)
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    # OS updates and reboot, refused while provisioning work is running.
                    elif cmd_type in ("OS_UPDATE_CHECK", "OS_UPDATE_APPLY",
                                      "OS_UPDATE_APPLY_PACKAGES", "OS_REBOOT"):
                        # Fleet OS updates, hub-orchestrated. The agent runs ON the
                        # Proxmox HOST, so this is the one node type where an
                        # update touches the hypervisor itself — hence
                        # dist-upgrade (what Proxmox documents) and NEVER an
                        # automatic reboot: the host is running the whole client
                        # fleet. A reboot is a separate explicit action (the
                        # operator's button, or the hub's Auto-reboot, which
                        # first puts a clustered host into HA maintenance).
                        #
                        # Refuses while a provision/reclone batch is running: an
                        # apt transaction that restarts pve services mid-clone is
                        # how you get a half-created VM — and a reboot is worse.
                        # OS_UPDATE_APPLY_PACKAGES upgrades only the listed
                        # packages; OS_REBOOT is the operator's explicit reboot.
                        try:
                            from . import os_update
                            # Check whether provisioning, recloning or deletes are in progress.
                            busy = None
                            try:
                                pr = usb_provision.current_prov_run()
                                if pr.get("running"):
                                    busy = "a provisioning batch is running"
                                elif usb_provision.current_reclone_state().get("status") == "running":
                                    busy = "a reclone batch is running"
                                elif usb_provision.current_deleting_vmids():
                                    busy = "VMs are being deleted"
                            except Exception:  # noqa: BLE001 — never block on a status probe
                                busy = None
                            # Busy: refuse anything but a check.
                            if cmd_type != "OS_UPDATE_CHECK" and busy:
                                verb = "reboot" if cmd_type == "OS_REBOOT" else "apply updates"
                                result = {"status": "ERROR", "busy": True,
                                          "message": f"refusing to {verb}: {busy}"}
                            # Check: list updates and add cluster info.
                            elif cmd_type == "OS_UPDATE_CHECK":
                                result = await self._os_scan_check(
                                    bool((data or {}).get("refresh", True)))
                            elif (cmd_type in ("OS_UPDATE_APPLY", "OS_UPDATE_APPLY_PACKAGES")
                                  and self._os_scan_task and not self._os_scan_task.done()):
                                result = {"status": "ERROR", "busy": True,
                                          "message": "OS update scan is running; retry after it finishes"}
                            # Install selected packages.
                            elif cmd_type == "OS_UPDATE_APPLY_PACKAGES":
                                self._invalidate_os_scan()
                                result = await asyncio.to_thread(
                                    os_update.apply_updates,
                                    list((data or {}).get("packages") or []))
                            # Reboot.
                            elif cmd_type == "OS_REBOOT":
                                # Guarded: refused unless this host is in live HA maintenance with no guests.
                                result = await os_reboot_guarded()
                            # Install all updates.
                            else:
                                self._invalidate_os_scan()
                                result = await asyncio.to_thread(os_update.apply_updates)
                            # Tag the reply with this node.
                            result.setdefault("status", "SUCCESS")
                            result["node_id"] = self.agent_id
                            result["hostname"] = self.hostname
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    # Report who this agent is and where it connects.
                    elif cmd_type == "PXMX_GET_IDENTITY":
                        # "Where does this agent think it is pointing?" Each pxmx
                        # host is meant to dial its OWN cs spoke; when telemetry
                        # lands on the wrong spoke (or nowhere), the pinned URL is
                        # the fact that settles it. A spoke can only ask agents
                        # CONNECTED to it, so the fleet answer is assembled by
                        # asking every spoke — an agent under none is connected
                        # nowhere.
                        try:
                            result = {
                                "status": "SUCCESS",
                                "agent_id": self.agent_id,
                                "hostname": self.hostname,
                                "spoke_url": self.spoke_url or "",
                                "spoke_ip": self.spoke_ip or "",
                            }
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_POOL_ADD_VMS":
                        # Retrofit: add already-cloned sim VMs to the pool. The
                        # pool is normally set at CLONE time (qm clone --pool),
                        # so this exists only for VMs provisioned before a pool
                        # was configured. Guarded to the sim VMID range so it can
                        # never sweep a non-sim VM into the pool.
                        try:
                            # Target pool and the VMs we must never touch.
                            _pool = str((data or {}).get("pool") or "").strip()
                            _prot = usb_provision._protected_vmids(self)
                            # Candidate VMs: the requested ones, or every VM on the node.
                            _req = (data or {}).get("vmids")
                            if _req:
                                _cand = [int(v) for v in _req]
                            else:
                                _cand = await pve_cmds.list_qemu_vmids()
                            # Only simulation VMs are added; report the rest as skipped.
                            _vms = [v for v in _cand if cs_guard.is_sim_vm(v, _prot)]
                            _skipped = [v for v in _cand if v not in _vms]
                            result = await pve_cmds.pool_add_vms(_pool, _vms)
                            result["skipped_not_sim"] = _skipped
                        except Exception as e:  # noqa: BLE001
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_APPLY_SIM_TAGS":
                        # sim-tag sync (moved off the cs spoke's Proxmox-API path).
                        # The cs spoke computes {vmid: [sim- tags]} from the client
                        # registry and sends it here; we apply via local qm/pct so
                        # tagging never PUTs to the API (was storming CS telemetry).
                        #
                        # NON-BLOCKING + single-flight. Applying tags is several
                        # `qm/pct set` (each up to 30s) + a `pvesh` read; awaiting
                        # that inline would stall this SERIAL receive loop
                        # (`async for message`), delaying clone/delete/telemetry —
                        # that block was the original "agent stuck setting labels"
                        # stall. Run it as a background task and ACK immediately;
                        # skip if a prior apply is still running (the spoke re-
                        # dispatches the latest desired map on the next change, so
                        # tags never fall behind). apply_sim_tags is idempotent and
                        # best-effort per VM, so a dropped/failed run self-heals.
                        # Skip if a previous tag pass is still running.
                        _prev = getattr(self, "_sim_tag_apply_task", None)
                        if _prev is not None and not _prev.done():
                            result = {"status": "ACCEPTED", "skipped": "in_progress"}
                        # Otherwise start one in the background and reply right away.
                        else:
                            _task = asyncio.create_task(
                                pve_cmds.apply_sim_tags(data.get("tags") or {}))
                            self._sim_tag_apply_task = _task
                            self._cs_long_ops.add(_task)
                            _task.add_done_callback(self._cs_long_ops.discard)
                            result = {"status": "ACCEPTED"}

                    elif cmd_type == "PXMX_CLONE_VM":
                        # Clone-from-template: any tenant may clone a VM that
                        # lives in a configured template pool (the hub resolves
                        # the template unique_id and the cloning tenant's
                        # proxmox_tag, then routes here on the template's node).
                        # We auto-assign a free VMID, clone the template, and tag
                        # the new VM for the cloning tenant so the next VM sync
                        # attributes it to them. The agent runs on the
                        # template's node (the spoke routes by unique_id node),
                        # so qm/pct clone operates on the local template.
                        try:
                            # Resolve the template vmid + node + kind. The hub
                            # sends template_unique_id "<cluster>/<node>/<vmid>"
                            # (and the same value as unique_id for routing), or
                            # explicit vmid/node/type.
                            # Work out node and template VMID from the unique id, or from separate
                            # fields.
                            tuid = data.get("template_unique_id") or data.get("unique_id") or ""
                            if tuid and "/" in tuid:
                                parts = tuid.split("/")
                                node = parts[-2] if len(parts) >= 3 else ""
                                template_vmid = parts[-1]
                            else:
                                node = data.get("node") or ""
                                template_vmid = data.get("template_vmid")
                            # Template and name are required.
                            if template_vmid is None:
                                raise pve_cmds.PveError(
                                    "template_vmid or template_unique_id required")
                            name = (data.get("name") or "").strip()
                            if not name:
                                raise pve_cmds.PveError("name is required")
                            # Detect the guest type if not given.
                            kind = (data.get("type") or "").lower()
                            if kind not in ("qemu", "lxc"):
                                kind = await pve_cmds.detect_guest_type(
                                    int(template_vmid))
                            # Pick a free VMID if not given.
                            new_vmid = data.get("new_vmid")
                            if new_vmid is None:
                                new_vmid = await pve_cmds.next_free_vmid()
                            # Tenant labels to apply to the new VM: the hub sends
                            # tenant_tags (a list — typically the tenant display
                            # name as the visible label + the proxmox_tag which the
                            # Hypervisor→NetBox VM sync matches on). A single
                            # tenant_tag string is accepted for back-compat.
                            # Tenant tags and optional pool.
                            ttags_in = data.get("tenant_tags") or (
                                [data.get("tenant_tag")] if data.get("tenant_tag") else [])
                            tenant_tags = [str(t).strip() for t in ttags_in
                                           if str(t).strip()]
                            pool = (data.get("pool") or "").strip() or None
                            # Clone the template → new VMID. full clone so the
                            # new VM has its own disk (templates are shared).
                            # pool places the new VM in a Proxmox resource pool
                            # when the user selected one (both qm/pct clone take
                            # --pool).
                            await pve_cmds.clone_vm_any(
                                template_vmid, new_vmid, name, kind, pool=pool)
                            # Tag the new VM for the cloning tenant. Inherit the
                            # template's existing tags (clone copies config, but
                            # we set explicitly so the tenant labels are present
                            # even if the template had none) and append the tenant
                            # labels (dedup, case-insensitive). Best-effort: a tag
                            # failure does not undo a successful clone.
                            # Read the template's tags.
                            tags = []
                            try:
                                cfg = await self._pvesh(
                                    f"/nodes/{node}/{kind}/{int(template_vmid)}/config")
                                raw = (cfg or {}).get("tags", "")
                                tags = [t.strip() for t in str(raw).split(";")
                                        if t.strip()]
                            except Exception as e:
                                logger.warning("clone: could not read template "
                                                "tags for %s/%s: %s", node,
                                                template_vmid, e)
                            # Add any tenant tags not already present.
                            lower_tags = {t.lower() for t in tags}
                            for tt in tenant_tags:
                                if tt.lower() not in lower_tags:
                                    tags.append(tt)
                                    lower_tags.add(tt.lower())
                            # Apply the tags to the new VM.
                            if tags:
                                try:
                                    await pve_cmds.set_tags_any(
                                        new_vmid, kind, tags)
                                except pve_cmds.PveError as e:
                                    logger.warning("clone: tag set failed for new "
                                                   "VM %s: %s", new_vmid, e)
                            # Describe the new VM.
                            result = {
                                "status": "SUCCESS",
                                "unique_id": f"{self.cluster_name}/{node}/{new_vmid}",
                                "cluster": self.cluster_name,
                                "node": node,
                                "vmid": int(new_vmid),
                                "name": name,
                                "type": kind,
                                "pool": pool or "",
                                "template_vmid": int(template_vmid),
                                "tags": tags,
                            }
                        except pve_cmds.PveError as e:
                            result = {"status": "ERROR", "message": str(e)}
                        except Exception as e:
                            logger.exception("PXMX_CLONE_VM failed")
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_LIST_POOLS":
                        # Proxmox resource pool list for the clone/create-VM UI's
                        # pool dropdown. Best-effort; [] when /pools is unavailable.
                        # List resource pools.
                        try:
                            pools = await self.list_pools()
                            result = {"status": "SUCCESS", "pools": pools,
                                      "cluster": self.cluster_name}
                        except Exception as e:
                            logger.exception("PXMX_LIST_POOLS failed")
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_LIST_ISOS":
                        # ISO images on a node for the create-VM-from-ISO flow.
                        # pvesh /nodes/{node}/storage is cluster-wide, so this
                        # works for any node in the agent's cluster.
                        # List ISO images on the node.
                        try:
                            node = data.get("node") or ""
                            isos = await self.list_node_isos(node)
                            result = {"status": "SUCCESS", "isos": isos,
                                      "node": node, "cluster": self.cluster_name}
                        except Exception as e:
                            logger.exception("PXMX_LIST_ISOS failed")
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_LIST_STORAGES":
                        # Storages on a node accepting 'images' (boot-disk targets)
                        # for the create-VM-from-ISO disk dropdown.
                        # List storages with the given content type.
                        try:
                            node = data.get("node") or ""
                            content_filter = data.get("content") or "images"
                            storages = await self.list_node_storages(node, content_filter)
                            result = {"status": "SUCCESS", "storages": storages,
                                      "node": node, "cluster": self.cluster_name}
                        except Exception as e:
                            logger.exception("PXMX_LIST_STORAGES failed")
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "PXMX_DRIVE_HEALTH":
                        # Drive health monitoring: query SSD wear levels via smartctl
                        # with multi-vendor support and cciss/auto fallback.
                        # Load the drive health module and read the report.
                        try:
                            try:
                                from . import drive_health
                            except (ImportError, ValueError):
                                import drive_health
                            result = await drive_health.get_drive_health_for_ui()
                            result["status"] = "SUCCESS"
                        except Exception as e:
                            logger.exception("PXMX_DRIVE_HEALTH failed")
                            result = {"status": "ERROR", "message": str(e), "drives": [],
                                      "summary": {"total_drives": 0, "healthy": 0, "warning": 0, "critical": 0, "unknown": 0}}
                        # Tag the reply with node, cluster and version.
                        result["node"] = result.get("node") or self.hostname
                        result["cluster"] = result.get("cluster") or self.cluster_name
                        result["agent_version"] = getattr(self, "version", "unknown")

                    elif cmd_type == "PXMX_INSTALL_SSACLI":
                        # Install HPE SSA CLI tools if not present.
                        # Install the HP ssacli tool if needed.
                        try:
                            try:
                                from . import drive_health
                            except (ImportError, ValueError):
                                import drive_health
                            result = await asyncio.to_thread(drive_health.install_ssacli_if_needed)
                            result["status"] = "SUCCESS" if result.get("installed") else "ERROR"
                            result["node"] = self.hostname
                        except Exception as e:
                            logger.exception("PXMX_INSTALL_SSACLI failed")
                            result = {"status": "ERROR", "message": str(e), "installed": False}


                    elif cmd_type == "PXMX_CREATE_VM":
                        # Create a new qemu VM from an ISO (build-your-own-VM). The
                        # hub resolves the target node's agent (agent_id) and sends
                        # the ISO volid + disk/memory/cores config. We auto-assign
                        # a free VMID, create via pvesh (cluster-wide — works for
                        # any node in this cluster), tag the new VM with the acting
                        # tenant's labels (name + proxmox_tag), and optionally
                        # place it in a pool. The VM is created stopped; the user
                        # boots the ISO and installs via the VNC console.
                        try:
                            # Required fields: node, name and ISO.
                            node = (data.get("node") or "").strip()
                            if not node:
                                raise pve_cmds.PveError("node is required")
                            name = (data.get("name") or "").strip()
                            if not name:
                                raise pve_cmds.PveError("name is required")
                            volid = (data.get("volid") or "").strip()
                            if not volid:
                                raise pve_cmds.PveError("volid (ISO) is required")
                            # Pick a free VMID if not given.
                            new_vmid = data.get("new_vmid")
                            if new_vmid is None:
                                new_vmid = await pve_cmds.next_free_vmid()
                            # Tenant tags, pool and hardware sizes (with defaults).
                            ttags_in = data.get("tenant_tags") or (
                                [data.get("tenant_tag")] if data.get("tenant_tag") else [])
                            tenant_tags = [str(t).strip() for t in ttags_in if str(t).strip()]
                            tags_joined = ";".join(tenant_tags)
                            pool = (data.get("pool") or "").strip() or None
                            memory_mb = int(data.get("memory_mb") or 2048)
                            cores = int(data.get("cores") or 2)
                            disk_storage = (data.get("disk_storage") or "").strip() or "local-lvm"
                            disk_gb = int(data.get("disk_gb") or 32)
                            bridge = (data.get("bridge") or "vmbr0").strip() or "vmbr0"
                            # pvesh create /nodes/{node}/qemu (cluster-wide API).
                            # qm create arguments.
                            args = [
                                "--vmid", str(new_vmid),
                                "--name", name,
                                "--cdrom", volid,
                                "--memory", str(memory_mb),
                                "--cores", str(cores),
                                "--scsi0", f"{disk_storage}:{disk_gb}",
                                "--net0", f"virtio,bridge={bridge}",
                                "--ostype", "l26",
                            ]
                            # Optional pool and tags.
                            if pool:
                                args += ["--pool", pool]
                            if tags_joined:
                                args += ["--tags", tags_joined]
                            # Create the VM.
                            await self._pvesh_action(
                                "create", f"/nodes/{node}/qemu", *args,
                                json_out=True, timeout=120)
                            # Describe the new VM.
                            result = {
                                "status": "SUCCESS",
                                "unique_id": f"{self.cluster_name}/{node}/{new_vmid}",
                                "cluster": self.cluster_name,
                                "node": node,
                                "vmid": int(new_vmid),
                                "name": name,
                                "type": "qemu",
                                "pool": pool or "",
                                "tags": tenant_tags,
                            }
                        except pve_cmds.PveError as e:
                            result = {"status": "ERROR", "message": str(e)}
                        except Exception as e:
                            logger.exception("PXMX_CREATE_VM failed")
                            result = {"status": "ERROR", "message": str(e)}

                    elif cmd_type == "VNC_START":
                        # Hub→spoke→agent: open a Proxmox vncwebsocket HERE and
                        # relay frames over the existing agent↔spoke WS (agent-
                        # terminates-WSS model). Awaited synchronously so the
                        # Proxmox ticket (the RFB VNC password noVNC must
                        # present) is returned to the hub → browser; without it
                        # noVNC auths with an empty password and Proxmox drops
                        # the RFB session. down_q buffers browser frames until
                        # the WSS is open. vmid is unguarded — Hypervisors
                        # console targets real tenant VMs, not the sim floor.
                        # Session id is required.
                        session_id = data.get("session_id") or ""
                        if not session_id:
                            result = {"status": "ERROR",
                                      "message": "VNC_START requires session_id",
                                      "session_id": session_id}
                        # New session: register it and start the console proxy.
                        elif session_id not in self._vnc_sessions:
                            self._vnc_sessions[session_id] = {
                                "down_q": asyncio.Queue(), "px_ws": None, "tasks": [],
                            }
                            try:
                                ticket = await self._start_vnc_session(
                                    session_id, data.get("vmid"),
                                    data.get("node"), data.get("type"))
                            except Exception as e:
                                logger.warning(f"VNC start {session_id} failed: {e}")
                                await self.send_vnc_event("VNC_ERROR",
                                    {"session_id": session_id, "error": str(e)[:300]})
                                self._vnc_sessions.pop(session_id, None)
                                result = {"status": "ERROR",
                                          "message": str(e)[:300],
                                          "session_id": session_id}
                            # Started: return the ticket.
                            else:
                                result = {"status": "SUCCESS",
                                          "session_id": session_id,
                                          "ticket": ticket}
                        # Already started: return its existing ticket.
                        else:
                            sess = self._vnc_sessions.get(session_id)
                            if sess is None:
                                result = {"status": "ERROR",
                                          "message": "VNC session not found",
                                          "session_id": session_id}
                            else:
                                result = {"status": "SUCCESS",
                                          "session_id": session_id,
                                          "ticket": sess.get("ticket", "")}

                    elif cmd_type == "VNC_FRAME_DOWN":
                        # Browser→Proxmox frame. Buffer onto the session's
                        # down_q (the drain task forwards to the WSS). No ack —
                        # high-volume; `continue` skips the AGENT_RESPONSE send
                        # so we don't ack every keystroke.
                        # Queue the browser's bytes for the console session.
                        session_id = data.get("session_id") or ""
                        sess = self._vnc_sessions.get(session_id) if session_id else None
                        if sess is not None:
                            try:
                                raw = base64.b64decode(data.get("data") or "")
                                sess["down_q"].put_nowait(raw)
                            except Exception:
                                pass
                        # No reply for streamed frames.
                        continue

                    elif cmd_type == "VNC_DISCONNECT":
                        # Browser closed the console (or hub tore down). Close
                        # the Proxmox WSS + drop the session. Don't re-emit
                        # VNC_DISCONNECT up — the hub initiated this side.
                        # Tear down the session in the background.
                        session_id = data.get("session_id") or ""
                        if session_id:
                            asyncio.create_task(
                                self._vnc_teardown(session_id, send_disconnect=False))
                        result = {"status": "OK", "session_id": session_id}

                    elif cmd_type == "SHELL_START":
                        # Hub→spoke→agent: open a PTY bash on THIS node and relay
                        # it to the browser (agent-terminates-PTY, mirrors VNC).
                        # Gated hub-side (admin + opt-in toggle + audit).
                        # New session: register it and start the shell.
                        session_id = data.get("session_id") or ""
                        if session_id and session_id not in self._shell_sessions:
                            self._shell_sessions[session_id] = {"master_fd": None, "tasks": []}
                            try:
                                await self._start_shell_session(session_id)
                                result = {"status": "SUCCESS", "session_id": session_id}
                            except Exception as e:
                                logger.warning("SHELL start %s failed: %s", session_id, e)
                                await self.send_shell_event("SHELL_ERROR",
                                    {"session_id": session_id, "error": str(e)[:300]})
                                self._shell_sessions.pop(session_id, None)
                                result = {"status": "ERROR", "message": str(e)[:300],
                                          "session_id": session_id}
                        # Already running.
                        else:
                            result = {"status": "SUCCESS", "session_id": session_id}

                    elif cmd_type == "SHELL_IN":
                        # Browser→PTY keystrokes. No ack (high-volume) — write to
                        # the PTY and `continue` past the AGENT_RESPONSE send.
                        # Write the keystrokes to the shell.
                        session_id = data.get("session_id") or ""
                        if session_id:
                            try:
                                self._shell_write(session_id, base64.b64decode(data.get("data") or ""))
                            except Exception:
                                pass
                        # No reply for streamed input.
                        continue

                    elif cmd_type == "SHELL_RESIZE":
                        # Resize the terminal; no reply.
                        session_id = data.get("session_id") or ""
                        if session_id:
                            self._shell_resize(session_id, data.get("rows", 24), data.get("cols", 80))
                        continue

                    elif cmd_type == "SHELL_DISCONNECT":
                        # Tear down the shell in the background.
                        session_id = data.get("session_id") or ""
                        if session_id:
                            asyncio.create_task(
                                self._shell_teardown(session_id, send_disconnect=False))
                        result = {"status": "OK", "session_id": session_id}

                    elif cmd_type == "INSTALL_CERT":
                        # Hub-brokered cert distribution: the le spoke issued/
                        # renewed a Let's Encrypt cert and the hub pushes it
                        # here to install on this node's pveproxy. We install on
                        # the LOCAL node (pvenode is inherently local); the spoke
                        # routed this to us because we own `identifier`/node.
                        # Install the certificate.
                        result = await self.install_cert(
                            data.get("fullchain", ""), data.get("privkey", ""),
                            node=data.get("identifier") or data.get("node") or "")

                    elif cmd_type == "START_BACKUP":
                        # Hub-triggered template backup: vzdump this VM and stream
                        # the archive to the hub's template repo. ACK immediately;
                        # the long vzdump+upload runs in the background and reports
                        # progress via the token'd /progress endpoint on the hub.
                        # Start a template backup.
                        result = self._start_template_backup(data)

                    elif cmd_type == "REFRESH_TEMPLATE":
                        # Hub-triggered destructive refresh: pause auto-prov, wipe
                        # this host's sim VMs, restore the backup to the template
                        # VMID, resume auto-prov. ACK now; runs in the background.
                        # Refresh a template.
                        result = self._start_template_refresh(data)

                    # Build the signed reply.
                    resp = {
                        "header": {
                            "message_id":   str(uuid.uuid4()),
                            "correlation_id": corr_id,
                            "timestamp":    time.time(),
                            "sender_id":    self.agent_id,
                            "destination_id": "pxmx-spoke",
                        },
                        "payload": {"type": "AGENT_RESPONSE", "data": result},
                    }
                    # Stop progress pings and send the reply.
                    if _prog_task is not None:
                        _prog_task.cancel()
                    await self._send_command_reply(websocket, cmd_type, encode_frame(self.signer, resp))

            finally:
                # Socket closed: stop the background loops.
                heartbeat_task.cancel()
                telemetry_task.cancel()
                # Clear the socket reference. _HubLogRelayHandler.emit gates on
                # `agent.websocket is not None` to decide send-now vs buffer; the
                # attribute was only ever assigned on connect, so after the FIRST
                # connect it stayed truthy forever and the bounded-deque buffer
                # path became unreachable. Every record then spawned a
                # fire-and-forget task against a dead socket for the whole
                # disconnect gap. Reset it so the buffer works as designed.
                self.websocket = None
                # Handler stays installed (added in __init__) so records logged
                # during the disconnect gap are buffered and flushed on the next
                # connect, instead of being dropped.

    def _start_os_scan(self, refresh: bool) -> None:
        """Start one agent-owned scan without delaying the connection loop."""
        self._os_scan_result = None
        self._os_scan_invalidated = False
        self._os_scan_signal = {
            "schema": "pxmx-os-update-scan-v1", "scan_id": str(uuid.uuid4()),
            "state": "scanning", "boot_id": "", "started_at": time.time(),
            "finished_at": None, "refresh": refresh,
        }
        self._os_scan_wakeup.set()
        self._os_scan_task = asyncio.create_task(self._run_os_scan())

    async def _run_os_scan(self) -> None:
        """Collect one boot-bound package sample and publish its lifecycle."""
        signal = self._os_scan_signal
        failure = "package inventory failed; check the agent logs"
        refresh_failed = signal["refresh"]
        try:
            failure = "kernel boot identity unavailable"
            boot = await asyncio.to_thread(usb_diagnostics.boot_id)
            boot = boot.strip().lower() if isinstance(boot, str) else ""
            if not _looks_like_boot_id(boot):
                self._os_refresh_state = "unknown"
                self._os_refresh_at = None
                self._os_refresh_boot_id = ""
                raise ValueError("kernel boot identity unavailable")
            if boot != self._os_refresh_boot_id:
                self._os_refresh_state = "unknown"
                self._os_refresh_at = None
                self._os_refresh_boot_id = boot
                self._os_refresh_warnings = []
                self._os_refresh_blocker = ""
            signal["boot_id"] = boot
            self._os_scan_wakeup.set()
            failure = "package inventory failed; check the agent logs"
            updater = await asyncio.to_thread(importlib.import_module, ".os_update", __package__)
            result = await asyncio.to_thread(updater.check_updates, signal["refresh"])
            failure = "kernel boot identity changed or unavailable"
            after = await asyncio.to_thread(usb_diagnostics.boot_id)
            if not isinstance(after, str) or after.strip().lower() != boot:
                self._os_refresh_state = "unknown"
                self._os_refresh_at = None
                self._os_refresh_boot_id = ""
                raise ValueError("kernel boot identity changed or unavailable")
            failure = "package inventory failed; check the agent logs"
            if (not isinstance(result, dict) or result.get("status") not in ("SUCCESS", "ERROR")
                    or not isinstance(result.get("eligible"), bool)
                    or not isinstance(result.get("reboot_required"), bool)):
                raise ValueError("package inventory failed")
            warnings = result.get("warnings") or []
            blocker = result.get("apply_blocker") or ""
            failure = "package list refresh incomplete; check APT sources and agent logs"
            if (not isinstance(warnings, list) or any(not isinstance(w, str) for w in warnings)
                    or not isinstance(blocker, str)):
                raise ValueError("malformed package inventory")
            refresh_failed = bool(signal["refresh"] and (
                result["status"] != "SUCCESS"
                or any(w.startswith(("package lists not refreshed:", "apt-get update "))
                       for w in warnings)
                or blocker.startswith("package lists not refreshed")))
            if signal["refresh"]:
                self._os_refresh_state = ("failed" if refresh_failed else
                                          "succeeded" if result["eligible"] else "unknown")
                self._os_refresh_at = time.monotonic() if self._os_refresh_state == "succeeded" else None
                self._os_refresh_warnings = list(warnings) if refresh_failed else []
                self._os_refresh_blocker = blocker if refresh_failed else ""
            elif self._os_refresh_state == "failed":
                result = dict(result)
                result["warnings"] = list(dict.fromkeys(self._os_refresh_warnings + warnings))
                result["apply_blocker"] = blocker or self._os_refresh_blocker
            self._os_scan_result = dict(result)
            self._os_scan_result_at = time.monotonic()
            if result["status"] == "SUCCESS" and not refresh_failed:
                signal["state"] = "completed"
            else:
                signal["state"] = "error"
                signal["error"] = failure if refresh_failed else "package inventory failed; check the agent logs"
        except Exception as exc:  # noqa: BLE001 — expose failure, not a stale inventory
            logger.warning("OS update scan failed (%s)", type(exc).__name__)
            self._os_scan_result = None
            signal["state"] = "error"
            signal["error"] = failure
            if signal["refresh"] and self._os_refresh_boot_id:
                self._os_refresh_state = "failed"
                self._os_refresh_at = None
                self._os_refresh_warnings = []
                self._os_refresh_blocker = ""
        finally:
            signal["finished_at"] = time.time()
            self._os_scan_wakeup.set()

    def _invalidate_os_scan(self) -> None:
        """Invalidate the cached sample before a package-changing operation."""
        self._os_scan_result = None
        self._os_scan_invalidated = True
        self._os_refresh_state = "unknown"
        self._os_refresh_at = None
        self._os_refresh_boot_id = ""
        self._os_refresh_warnings = []
        self._os_refresh_blocker = ""
        if self._os_scan_signal:
            self._os_scan_signal = {**self._os_scan_signal, "state": "error",
                                    "error": "package status invalidated by an update"}
        self._os_scan_wakeup.set()

    def _os_scan_snapshot(self) -> Dict[str, Any]:
        """Report elapsed sample age using this agent's monotonic clock."""
        signal = dict(self._os_scan_signal)
        signal["age_seconds"] = (max(0.0, time.monotonic() - self._os_scan_result_at)
                                 if signal["state"] == "completed" else None)
        signal["refresh_state"] = self._os_refresh_state
        signal["refresh_age_seconds"] = (max(0.0, time.monotonic() - self._os_refresh_at)
                                         if self._os_refresh_state == "succeeded" else None)
        return signal

    async def _os_scan_check(self, refresh: bool) -> Dict[str, Any]:
        """Return a live or same-boot cached result without overlapping scans."""
        deadline = time.monotonic() + _OS_SCAN_REPLY_TIMEOUT_S
        while True:
            task = self._os_scan_task
            if task and not task.done():
                running_refresh = self._os_scan_signal["refresh"]
                try:
                    async with asyncio.timeout(max(0, deadline - time.monotonic())):
                        await asyncio.shield(task)
                except asyncio.TimeoutError:
                    return {"status": "ERROR", "message": "OS update scan is still running",
                            "scan_state": "scanning", "boot_id": self._os_scan_signal["boot_id"],
                            "os_update_scan": self._os_scan_snapshot()}
                if refresh and not running_refresh:
                    continue
                break
            if (refresh or self._os_scan_signal is None or self._os_scan_invalidated
                    or self._os_scan_signal["state"] == "error"):
                if time.monotonic() >= deadline:
                    signal = self._os_scan_snapshot() if self._os_scan_signal else None
                    return {"status": "ERROR", "message": "OS update scan wait timed out",
                            "scan_state": signal["state"] if signal else "unknown",
                            "boot_id": signal["boot_id"] if signal else "",
                            "os_update_scan": signal}
                self._start_os_scan(refresh)
                continue
            if (self._os_scan_result is not None
                    and time.monotonic() - self._os_scan_result_at > 300):
                self._start_os_scan(False)
                continue
            break
        signal = self._os_scan_snapshot()
        if self._os_scan_result is None:
            return {"status": "ERROR", "message": "OS update scan unavailable or failed",
                    "scan_state": "error", "boot_id": signal["boot_id"],
                    "os_update_scan": signal}
        sample = dict(self._os_scan_result)
        try:
            before_boot = await asyncio.to_thread(usb_diagnostics.boot_id)
            result = await os_update_check_reply(
                refresh, check_updates=lambda _: sample,
                read_boot_id=usb_diagnostics.boot_id, cluster_info=pve_cmds.cluster_info,
                maintenance_status=pve_cmds.node_maintenance)
            updater = await asyncio.to_thread(importlib.import_module, ".os_update", __package__)
            result["reboot_required"] = await asyncio.to_thread(updater._reboot_required)
            try:
                marker = await asyncio.to_thread(_strict_reboot_required)
                marker_status = {"state": "verified", "value": marker}
            except OSError:
                marker_status = {"state": "unknown", "value": None,
                                 "error": "reboot_marker_unavailable"}
            after_boot = await asyncio.to_thread(usb_diagnostics.boot_id)
        except Exception as exc:  # noqa: BLE001 — preserve scan provenance on metadata failure
            logger.warning("OS update status metadata unavailable (%s)", type(exc).__name__)
            signal = self._os_scan_snapshot()
            return {"status": "ERROR", "message": "OS update status metadata unavailable",
                    "scan_state": signal["state"], "boot_id": signal["boot_id"],
                    "os_update_scan": signal,
                    "live_status": _unknown_live_status(signal["scan_id"], "live_status_unavailable")}
        current = self._os_scan_snapshot()
        if current["scan_id"] != signal["scan_id"] or current["state"] != signal["state"]:
            return {"status": "ERROR", "message": "OS update sample changed during check",
                    "scan_state": current["state"], "boot_id": current["boot_id"],
                    "os_update_scan": current,
                    "live_status": _unknown_live_status(current["scan_id"], "sample_changed")}
        if result.get("boot_id") != signal["boot_id"]:
            self._invalidate_os_scan()
            self._os_scan_signal["boot_id"] = ""
            return {"status": "ERROR", "message": "OS update sample boot identity unavailable",
                    "scan_state": "error", "boot_id": "",
                    "os_update_scan": self._os_scan_snapshot(),
                    "live_status": _unknown_live_status(signal["scan_id"], "boot_identity_unavailable")}
        same_boot = (isinstance(before_boot, str) and isinstance(after_boot, str)
                     and before_boot.strip().lower() == signal["boot_id"]
                     and after_boot.strip().lower() == signal["boot_id"])
        if not same_boot:
            self._invalidate_os_scan()
            self._os_scan_signal["boot_id"] = ""
            return {"status": "ERROR", "message": "OS update live status boot identity unavailable",
                    "scan_state": "error", "boot_id": "",
                    "os_update_scan": self._os_scan_snapshot(),
                    "live_status": _unknown_live_status(signal["scan_id"], "boot_identity_unavailable")}
        maintenance = result.get("maintenance_status")
        if not result.get("pve_cluster"):
            maintenance_proof = {"state": "unknown", "value": None,
                                 "error": "topology_unverified"}
        elif (isinstance(maintenance, dict) and maintenance.get("status") == "SUCCESS"
              and maintenance.get("clustered") is True
              and all(type(maintenance.get(key)) is bool for key in
                      ("maintenance", "draining", "busy", "maintenance_intent_pending"))):
            maintenance_proof = {"state": "verified", "value": maintenance}
        else:
            maintenance_proof = {"state": "unknown", "value": None,
                                 "error": "maintenance_status_unavailable"}
        signal = self._os_scan_snapshot()
        result.update(scan_state=signal["state"], os_update_scan=signal,
                      live_status={"schema": "pxmx-os-live-status-v1",
                                   "scan_id": signal["scan_id"],
                                   "boot_id": {"state": "verified", "value": signal["boot_id"]},
                                   "reboot_required": marker_status,
                                   "maintenance": maintenance_proof})
        if signal["state"] == "completed":
            result["scan_checked_at"] = signal["finished_at"]
        return result

    async def _heartbeat_loop(self):
        """Send a heartbeat every 30 seconds until the socket fails."""
        # Loop until cancelled or a send fails.
        while True:
            try:
                self._os_scan_wakeup.clear()
                # Build and send the heartbeat, then wait.
                data = await asyncio.get_running_loop().run_in_executor(None, collect_hw_identity)
                if self._os_scan_signal is not None:
                    data["os_update_scan"] = self._os_scan_snapshot()
                msg = {
                    "header": {"message_id": str(uuid.uuid4()), "timestamp": time.time(),
                               "sender_id": self.agent_id, "destination_id": "pxmx-spoke"},
                    "payload": {"type": "AGENT_HEARTBEAT", "data": data},
                }
                await self.websocket.send(encode_frame(self.signer, msg))
                try:
                    async with asyncio.timeout(30):
                        await self._os_scan_wakeup.wait()
                except asyncio.TimeoutError:
                    pass
            # Let cancellation through.
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # The socket is gone. RETURN instead of retrying every 5s forever:
                # the connection owner cancels this task and reconnects, so the old
                # behaviour just spun on a dead socket, emitting an ERROR record
                # every 5s for the whole disconnect gap — each of which the log
                # relay then tried to ship over that same dead socket.
                logger.warning("Heartbeat send failed (%s) — ending heartbeat; "
                               "the connect loop will reconnect.", e)
                return

    async def _telemetry_loop(self):
        """Collect metrics, VM list and node stats each cycle and send them as telemetry."""
        # Loop until cancelled; each pass sends one frame.
        while True:
            try:
                # Clear a wake left by an earlier command, so only a completion after this point shortens the next wait.
                self._telemetry_wakeup.clear()
                # Start time of this pass.
                _body_t0 = time.time()
                # Resolve cluster name on startup, then re-check every TTL — a host
                # can join/leave a Proxmox cluster, or the first lookup can hit a
                # transient pvesh failure, so this must not be a one-shot resolution.
                # Re-read the cluster name when its cache expires.
                if (_body_t0 - self._cluster_name_ts) >= self._cluster_name_ttl:
                    resolved = await self._fetch_cluster_name()
                    if resolved != self.cluster_name:
                        logger.info(f"Cluster name resolved: {resolved}")
                    self.cluster_name = resolved
                    self._cluster_resolved = True
                    self._cluster_name_ts = _body_t0

                # Per-phase timing for the telemetry-freshness diagnostic (surfaced
                # on the VM Server detail page). These three pvesh-backed calls are
                # the usual stall points on a loaded host — recording how long each
                # took, per tick, is what pinpoints WHERE the lag is.
                # Run the three independent collects CONCURRENTLY (they were
                # serial → wall-time was their SUM), each under its OWN deadline.
                # PER-PHASE degradation, not all-or-nothing: a single slow phase
                # (typically get_vm_list on a multi-node cluster, whose guest-agent
                # enrichment proxies over SSH to remote nodes) no longer sinks the
                # whole tick — the phases that finished ship LIVE data while only
                # the slow one falls back to its last-known snapshot. Previously the
                # outer wait_for cancelled all three on the first timeout, so a
                # stalled vm_list blanked nodes+metrics too (host read vms=0 nodes=0)
                # AND the per-phase timings were discarded (_m/_v/_n = -1), leaving
                # the operator no way to see WHICH call hung. Now the freshness
                # panel names the culprit with its real elapsed.
                async def _timed(name, coro):
                    """(name, value|None, elapsed_ms, error|None). Bounds the phase
                    at _COLLECT_DEADLINE_S; never raises except on task cancellation
                    (which must propagate so a reconnect can tear the loop down)."""
                    # Run the coroutine within the deadline and time it.
                    _t0 = time.time()
                    try:
                        _r = await asyncio.wait_for(coro, timeout=_COLLECT_DEADLINE_S)
                        return name, _r, int((time.time() - _t0) * 1000), None
                    except asyncio.CancelledError:
                        raise
                    except Exception as _e:  # noqa: BLE001
                        return name, None, int((time.time() - _t0) * 1000), _e
                # Run the three collectors in parallel.
                _phase = {n: (val, ms, err) for (n, val, ms, err) in await asyncio.gather(
                    _timed("metrics",    self.collect_metrics()),
                    _timed("vm_list",    self.get_vm_list()),
                    _timed("node_stats", self.get_node_stats()))}
                # Unpack each result.
                (_m_val, _m_ms, _m_err) = _phase["metrics"]
                (_v_val, _v_ms, _v_err) = _phase["vm_list"]
                (_n_val, _n_ms, _n_err) = _phase["node_stats"]

                # Each phase independently: keep the LIVE value on success (and
                # refresh its last-known cache); on failure reuse THIS phase's
                # last-known snapshot so a slow phase degrades to stale WITHOUT
                # blanking the phases that succeeded. The loop still always
                # advances and RELAYS — a frozen loop makes the host age out to
                # "offline" on the hub even though the agent is still connected; a
                # 'telemetry stale' badge is honest, going dark is not. _*_ms
                # carries the REAL elapsed even on failure so the freshness
                # diagnostic points at the culprit (~25000ms reads as "stalled").
                # Use fresh results, or the last good ones where a phase failed.
                if _m_err is None:
                    metrics = self._last_metrics = _m_val
                else:
                    metrics = getattr(self, "_last_metrics", None) or {}
                if _v_err is None:
                    vms = self._last_vms = _v_val
                else:
                    vms = getattr(self, "_last_vms", None) or {"vms": []}
                if _n_err is None:
                    nodes = self._last_nodes = _n_val
                else:
                    nodes = getattr(self, "_last_nodes", None) or {"nodes": []}

                # stale iff ANY phase fell back. Name the failed phase(s) + how long
                # each ran before its deadline — turns the old opaque "collect
                # exceeded 25s" into an actionable "vm_list=25000ms (TimeoutError)"
                # while the other phases still shipped live.
                # Log any phases that failed.
                _failed = [(n, _phase[n][1], _phase[n][2])
                           for n in ("metrics", "vm_list", "node_stats")
                           if _phase[n][2] is not None]
                self._collect_stale = bool(_failed)
                if _failed:
                    logger.warning(
                        "telemetry phase(s) failed/exceeded %.0fs — last-known for "
                        "those, live for the rest: %s", _COLLECT_DEADLINE_S,
                        ", ".join(f"{n}={ms}ms ({type(e).__name__}: {e})"
                                  for (n, ms, e) in _failed))
                # Record phase timings and count this pass.
                self._last_phase_ms = {
                    "metrics_ms":    _m_ms,
                    "vm_list_ms":    _v_ms,
                    "node_stats_ms": _n_ms,
                }
                self._telemetry_iter = getattr(self, "_telemetry_iter", 0) + 1

                # Log collector errors.
                if vms.get("error"):
                    logger.error(f"get_vm_list error: {vms['error']}")
                if nodes.get("error"):
                    logger.error(f"get_node_stats error: {nodes['error']}")

                # Counts for logging.
                _vm_n = len(vms.get('vms', []))
                _node_n = len(nodes.get('nodes', []))
                # Per-tick detail stays DEBUG (chatty, every ~60s).
                logger.debug(f"Telemetry: {_vm_n} VMs, {_node_n} nodes")
                # Throttled INFO liveness+state line (~every 5 min) so the operator
                # can see CS mode + VM count + why provisioning is/isn't running
                # from the INFO log and the hub (Setup → Agent Logs) WITHOUT
                # enabling DEBUG — the normalization demoted the per-tick line, so
                # this restores a periodic heartbeat that also surfaces the #1
                # question ("is CS mode on?"). cs_mode=off → VM Server will be empty.
                # Every 5 minutes, log a one-line status.
                _now = time.time()
                if _now - getattr(self, "_last_status_log", 0.0) >= 300:
                    self._last_status_log = _now
                    _reason = None
                    # Include why provisioning is running, if it is.
                    if self.cs_enabled:
                        try:
                            from . import usb_provision as _up
                            _reason = _up.current_provision_reason()
                        except Exception:
                            _reason = None
                    logger.info("status: cs_mode=%s vms=%d nodes=%d%s",
                                "on" if self.cs_enabled else "off", _vm_n, _node_n,
                                f" provision={_reason}" if _reason else "")

                # Managed-crontab drift-correct — re-reconcile every ~10 min so a
                # hand-edited block is restored to the pushed content (also runs on
                # the first tick → applies the persisted config after a restart).
                # config.get is None until the operator has ever set it, so we
                # NEVER touch root's crontab on a node that doesn't use this.
                # Every 10 minutes, re-apply the managed crontab.
                _cron = self.config.get("managed_crontab")
                if _cron is not None and (_now - getattr(self, "_last_cron_reconcile", 0.0) >= 600):
                    self._last_cron_reconcile = _now
                    try:
                        self._managed_crontab_status = await managed_crontab.apply_managed_crontab(_cron or "")
                    except Exception:  # noqa: BLE001 — telemetry must not die on a cron error
                        pass

                # Build the telemetry frame.
                msg = {
                    "header": {"message_id": str(uuid.uuid4()), "timestamp": time.time(),
                               "sender_id": self.agent_id, "destination_id": "pxmx-spoke"},
                    "payload": {
                        "type": "AGENT_TELEMETRY",
                        "data": {
                            "metrics":      metrics,
                            "vms":          vms,
                            "nodes":        nodes,
                            "agent_id":     self.agent_id,
                            "hostname":     self.hostname,
                            "cluster_name": self.cluster_name,
                            # Agent version (pxmx repo's .NN) so the spoke can
                            # expose it via GET_AGENTS and the Hub Diagnostics
                            # page shows a real version instead of "unknown".
                            # `version` is computed at module load (get_version).
                            "agent_version": version,
                            "remote_usb": self._remote_usb_status,
                        },
                    },
                }
                # Bound the send so a backpressured hub can't hang here and
                # freeze the telemetry loop (defeating the collect watchdogs). On
                # timeout, log and skip THIS frame — the loop advances.
                # Send it, giving up after 10 seconds.
                try:
                    await asyncio.wait_for(
                        self.websocket.send(encode_frame(self.signer, msg)),
                        timeout=10.0)
                except asyncio.TimeoutError:
                    logger.warning("AGENT_TELEMETRY send exceeded 10s (backpressured "
                                   "hub) — skipping this frame")

                # ── Client-Simulation telemetry (Phase D1) ───────────────────
                # When CS is enabled, also push a CS_TELEMETRY frame carrying the
                # per-host Proxmox snapshot the cs spoke ingests into its
                # proxmox_states and re-relays as CS_TELEMETRY to the hub, which
                # caches it for the Simulations/VM Server view. Piggybacks on the
                # 60s tick (the bash agent pushed every 3s; HEALTH_STALE_SECS=180
                # gives ample margin). send_cs_event injects hostname + agent_id.
                _usb_sig = None   # USB present-set for the fast-tick trigger below
                # Client-simulation telemetry.
                if self.cs_enabled:
                    try:
                        # Classify each VM's tier by passthrough (cached ~60s) in
                        # this async context, then stamp it into the sync body.
                        _t_e = time.time()
                        # Tier probing (per-VM passthrough) is the ONE collect phase
                        # with no deadline. During a mass delete/clone its probes
                        # block on VMs mid ``qm destroy`` (lock contention) and can
                        # hang for MINUTES — unbounded, it stalled the WHOLE frame,
                        # so the already-fresh (reduced) VM list waited behind it:
                        # the "deletes take 5-10 min to show in the UI" lag. Bound it
                        # and, on timeout, ship the frame NOW with the current
                        # vms/nodes and the LAST-KNOWN tiers (tiers change slowly, so
                        # reusing them one tick is harmless; the VM list is what the
                        # operator is waiting on).
                        # Compute VM tiers within the deadline, falling back if slow.
                        try:
                            tiers = await asyncio.wait_for(
                                usb_provision.compute_vm_tiers(
                                    self, (vms or {}).get("vms", []) or []),
                                timeout=_TIERS_DEADLINE_S)
                            self._last_tiers = tiers
                        except asyncio.TimeoutError:
                            tiers = self._tiers_fallback(vms)
                            logger.warning(
                                "compute_vm_tiers exceeded %.0fs (busy host / mass op) "
                                "— shipping telemetry with %d fallback tier(s) so VM "
                                "changes aren't held up", _TIERS_DEADLINE_S, len(tiers))
                        except Exception as _te:
                            logger.warning("compute_vm_tiers failed: %s", _te)
                            tiers = self._tiers_fallback(vms)
                        (self._last_phase_ms or {})["tiers_ms"] = int((time.time() - _t_e) * 1000)
                        # Present T1/T3 PCI devices (host lspci ∩ the t1/t3 allow-lists)
                        # for the WebUI PCI tab. Best-effort; cache so a transient lspci
                        # miss keeps the last-known list instead of blanking the tab.
                        # Collect PCI device info within the deadline, keeping the last list if
                        # slow.
                        try:
                            # Bounded like tiers: lspci can block on a host under
                            # heavy qm load, and the PCI tab is cosmetic next to
                            # the VM list the operator is actually waiting on.
                            self._last_pci = await asyncio.wait_for(
                                usb_provision.cs_pci_telemetry(self),
                                timeout=_PCI_DEADLINE_S)
                        except asyncio.TimeoutError:
                            self._last_pci = getattr(self, "_last_pci", None) or {"t1_pci_devices": [], "t3_pci_devices": []}
                            logger.warning(
                                "cs_pci_telemetry exceeded %.0fs (busy host) — shipping "
                                "telemetry with the last-known PCI list", _PCI_DEADLINE_S)
                        except Exception as _pe:  # noqa: BLE001
                            logger.debug(f"cs_pci_telemetry failed: {_pe}")
                            self._last_pci = getattr(self, "_last_pci", None) or {"t1_pci_devices": [], "t3_pci_devices": []}
                        # Local node's image-capable storages for the hub fleet
                        # refresh "Destination storage" dropdown. 120s TTL memo +
                        # bounded like PCI/tiers so a slow pvesh can't stall the
                        # loop; on timeout keep the last-known list.
                        # Collect local storages within the deadline.
                        try:
                            self._last_storages = await asyncio.wait_for(
                                self._local_node_storages(), timeout=_PCI_DEADLINE_S)
                        except asyncio.TimeoutError:
                            logger.warning(
                                "local_node_storages exceeded %.0fs (busy host) — "
                                "shipping telemetry with the last-known storage list",
                                _PCI_DEADLINE_S)
                        except Exception as _se:  # noqa: BLE001
                            logger.debug(f"local_node_storages failed: {_se}")
                        # Build and send the cs telemetry.
                        cs_body = self._cs_telemetry_body(vms, nodes, tiers)
                        # Bounded like the AGENT_TELEMETRY send above. An
                        # unbounded send stalls the WHOLE loop behind a
                        # backpressured spoke/hub — precisely when the operator
                        # most needs the stream (a mass clone/delete generates the
                        # most traffic AND the most UI churn).
                        try:
                            await asyncio.wait_for(
                                self.send_cs_event("CS_TELEMETRY", cs_body),
                                timeout=_CS_SEND_DEADLINE_S)
                        except asyncio.TimeoutError:
                            logger.warning(
                                "CS_TELEMETRY send exceeded %.0fs (backpressured spoke) "
                                "— skipping this frame; the loop keeps ticking",
                                _CS_SEND_DEADLINE_S)
                        # Signature of the present USB set (dongles). A plug/unplug
                        # must propagate in seconds, but a USB change flips none of
                        # the VM/node/prov flags — so fold it into the fast-tick
                        # diff below (was: dongles waited out the full 60s tick).
                        # Fingerprint the USB devices seen.
                        try:
                            _all_usb = ((cs_body.get("present_usb") or [])
                                        + (cs_body.get("unknown_usb") or [])
                                        + (cs_body.get("usb_state") or []))
                            _usb_sig = frozenset(
                                f"{(u or {}).get('bus_path') or (u or {}).get('bus') or ''}"
                                f":{(u or {}).get('vidpid') or ''}"
                                for u in _all_usb)
                        except Exception:  # noqa: BLE001 — sig is a hint only
                            _usb_sig = None
                    except Exception as e:
                        logger.debug(f"CS_TELEMETRY emit failed: {e}")

                # Near-real-time on ANY VM/node-set OR USB change — not only
                # auto-prov ops. A manually created/removed VM, a node that just
                # joined, a dongle plugged/unplugged, or the settle right AFTER an
                # auto-prov burst does NOT flip the "active" flags below, so
                # without this they'd wait out the full 60s idle tick before the
                # VM Server / Overview / USB view reflects them. Diff this tick's
                # vmid set + node count + USB present-set vs the last; on a change,
                # open a short fast-tick window so it propagates in seconds.
                # Fingerprint VMs, their states, node count and USB devices.
                try:
                    _sig = (
                        frozenset(str(v.get("vmid")) for v in (vms or {}).get("vms", [])
                                  if v.get("vmid") is not None),
                        # Coarse per-VM status hash: a manual start/stop/reboot
                        # leaves the vmid-set unchanged, so without this a power
                        # change waited the full 60s idle tick. Folding it in
                        # opens the same 15s fast-tick window a vmid add/remove does.
                        frozenset((str(v.get("vmid")), str(v.get("status")))
                                  for v in (vms or {}).get("vms", [])
                                  if v.get("vmid") is not None),
                        len((nodes or {}).get("nodes", []) or []),
                        _usb_sig,
                    )
                except Exception:  # noqa: BLE001
                    _sig = None
                # Changed: tick fast for a while (not on the first pass).
                if _sig is not None and _sig != getattr(self, "_last_vm_sig", None):
                    # Skip the very first tick (last is None → establishing baseline).
                    if getattr(self, "_last_vm_sig", None) is not None:
                        self._vm_change_fast_until = _now + 15   # settle window (s)
                    self._last_vm_sig = _sig

                # Adaptive cadence: the auto-prov / delete / reclone state rides
                # the CS_TELEMETRY frame, so a fixed 60s tick made the WebUI lag
                # (or miss) VMs coming up. While auto-prov is ACTIVELY provisioning,
                # deleting, or recloning — OR just after ANY VM/node change (above)
                # — tick fast (~3s, the old bash cadence) so the UI shows changes in
                # near real time; fall back to 60s when idle.
                # Normal cadence is 60 seconds.
                interval = 60
                # Tick every 3 seconds while provisioning, deleting or recloning.
                if self.cs_enabled:
                    try:
                        pr = usb_provision.current_prov_run()
                        active = (bool(pr.get("running"))
                                  or any(str(it.get("status") or "") == "provisioning"
                                         for it in (pr.get("items") or []))
                                  or bool(usb_provision.current_deleting_vmids())
                                  or usb_provision.current_reclone_state().get("status") == "running")
                        if active:
                            interval = 3
                            # CEILING on the fast cadence. 3s exists so the UI
                            # tracks a provisioning BURST in near real time --
                            # something that finishes in a minute or two. It was
                            # never meant to be a steady state, and there is a
                            # fault mode that makes it one: a failing controller
                            # detaches dongles continuously, reclone-on-detach
                            # keeps a reclone permanently "running", `active`
                            # never goes false, and the agent sits at 20 telemetry
                            # ticks a MINUTE indefinitely -- each one a synchronous
                            # sysfs walk. Reported as the agent eating CPU.
                            #
                            # This surfaced only once scan_dmesg_usb_errors was
                            # repaired (it had raised on every call since it was
                            # written, so quarantine never fired and no reclone
                            # storm was possible). Correct detection, uncapped
                            # response.
                            #
                            # After _FAST_CADENCE_MAX_S of CONTINUOUS fast ticking,
                            # back off: sustained activity means something is stuck,
                            # and polling it 20x/min is not what unsticks it.
                            # Note when fast ticking started; cap it if it has lasted too long.
                            _fs = getattr(self, "_fast_since", None)
                            if _fs is None:
                                self._fast_since = _now
                            elif (_now - _fs) > _FAST_CADENCE_MAX_S:
                                interval = _FAST_CADENCE_BACKOFF_S
                                if not getattr(self, "_fast_capped", False):
                                    self._fast_capped = True
                                    logger.warning(
                                        "telemetry cadence capped: provisioning/reclone has been "
                                        "continuously active for %.0fs — backing off %ss->%ss. "
                                        "A reclone that never completes usually means a failing "
                                        "USB controller detaching dongles in a loop; check the "
                                        "quarantine list for several ports on ONE card.",
                                        _now - _fs, 3, _FAST_CADENCE_BACKOFF_S)
                        # Idle: reset the fast-tick state.
                        else:
                            if getattr(self, "_fast_capped", False):
                                logger.info("telemetry cadence back to normal — "
                                            "provisioning/reclone idle")
                            self._fast_since = None
                            self._fast_capped = False
                    except Exception:  # noqa: BLE001 — cadence hint only
                        pass
                # Recent VM change: tick fast too (unless capped).
                if _now < getattr(self, "_vm_change_fast_until", 0):
                    # The VM-change burst is self-limiting (a short window after a
                    # change), so it is not capped -- but it must not undercut the
                    # cap above, or the ceiling would be trivially bypassed.
                    interval = min(interval, 3) if not getattr(self, "_fast_capped", False) else interval
                # Record the cadence chosen this tick + when we finished, so the
                # detail page can show the effective interval and the true gap
                # between telemetry frames (not just the per-phase durations).
                # Record the cadence and that this tick finished (the watchdog reads these).
                self._last_interval_s = interval
                self._last_tick_done_ts = time.time()
                # TOTAL loop-body time, separate from the per-collect phases. The
                # phases only cover the bounded collects; a stall anywhere else
                # (PCI probe, a backpressured send) showed up ONLY as a stale
                # frame age with healthy-looking phase_ms, which reads as
                # "spoke/hub relay lag" when the agent itself is the one stuck.
                # Recording it makes body-vs-sleep answerable at a glance.
                # Record how long the pass took.
                try:
                    (self._last_phase_ms or {})["body_ms"] = int((self._last_tick_done_ts - _body_t0) * 1000)
                except Exception:  # noqa: BLE001 — diagnostics only
                    pass
                # Wait for the next pass, or for a command completion that wakes the loop early.
                await self._wait_for_telemetry_tick(interval)
            # Any error: log and retry in 10 seconds.
            except Exception as e:
                logger.error(f"Telemetry push failed: {e}")
                await asyncio.sleep(10)

    async def _send_command_reply(self, websocket, cmd_type: str, frame) -> None:
        """Send one encoded command reply, then wake telemetry when ``cmd_type`` changed what it reports.

        The wake runs even when the send fails: the command already ran on this host, so the next
        telemetry pass must show it. Ordinary requests and read-only checks never wake the loop."""
        try:
            await websocket.send(frame)
        finally:
            if cmd_type in _TELEMETRY_WAKE_CMDS:
                self._telemetry_wakeup.set()

    async def _wait_for_telemetry_tick(self, interval: float) -> None:
        """Wait up to ``interval`` seconds for the next telemetry pass.

        A command completion sets ``_telemetry_wakeup`` and ends the wait early. Only the timeout
        is the normal scheduled tick; cancellation propagates so a reconnect can tear the loop down."""
        try:
            await asyncio.wait_for(self._telemetry_wakeup.wait(), timeout=interval)
        except TimeoutError:
            pass

    def _cs_telemetry_body(self, vms_resp: Dict[str, Any],
                           nodes_resp: Dict[str, Any],
                           tiers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        """Build the Client-Simulation telemetry body for this host.

        Shaped to mirror the legacy cs bash agent's telemetry body (consumed by
        the cs spoke's ``ProxmoxDeploy.ingest_telemetry``): a ``node`` summary,
        the enriched ``vms`` list, agent/pve versions, the assigned VMID range,
        vm-set/template-lock/provision-halt flags, and USB device state
        (``present_usb``/``unknown_usb``/``usb_state``) from
        ``usb_provision.cs_usb_telemetry`` — a live /sys/bus/usb/devices scan
        classified against the hub-delivered certified/ignored vidpid sets.
        Hostname/agent_id are added by ``send_cs_event``.
        """
        # Client-simulation settings.
        cs_cfg = self.config.get("client_simulation") or {}

        # First node's stats make up the node summary.
        nodes_list = (nodes_resp or {}).get("nodes", []) or []
        first = nodes_list[0] if nodes_list else {}
        mem_used = first.get("mem_used", 0) or 0
        mem_total = first.get("mem_total", 0) or 0
        node = {
            "hostname":     self.hostname,
            "cluster":       self.cluster_name,
            "status":        first.get("status", "unknown"),
            "cpu_percent":   first.get("cpu_usage", 0),
            "mem_used_kb":   int(mem_used / 1024) if mem_used else 0,
            "mem_total_kb":  int(mem_total / 1024) if mem_total else 0,
            "proxmox_version": first.get("proxmox_version", ""),
            # Image-capable storages on this host (qmrestore --storage targets),
            # so the hub fleet template-refresh modal can offer a destination-
            # storage dropdown from cached telemetry. Refreshed on a 120s TTL in
            # the telemetry loop; [] until the first successful scan.
            "storages":      list(getattr(self, "_last_storages", []) or []),
        }

        def _is_template(v: Dict[str, Any]) -> bool:
            """True if the VM is a template, or is tagged or named as one."""
            # Honor the real Proxmox ``template: 1`` flag first — a VM converted
            # with ``qm template`` carries this even when it has no "template"
            # tag and a non-template name (the case that misfiled templates as
            # 'Other'). int flags from /cluster/resources: 1 = template.
            # Proxmox template flag.
            if int(v.get("template", 0) or 0):
                return True
            # Template tag.
            tags = [str(t).lower() for t in (v.get("tags") or [])]
            if any(t in ("template", "tmpl", "is-template") for t in tags):
                return True
            # Template name prefix.
            name = str(v.get("name", "")).lower()
            return name.startswith(("template-", "tmpl-"))

        # Per-VM tier, health and visible Wi-Fi data (advisory; empty on error).
        tiers = tiers or {}
        try:
            _health = usb_provision.current_guest_health()
        except Exception:  # noqa: BLE001 — health is advisory; never block a frame
            _health = {}
        try:
            _ssids = usb_provision.current_visible_ssids()
        except Exception:  # noqa: BLE001 — same: advisory, never blocks a frame
            _ssids = {}
        # Scope the VM list to THIS node. get_vm_list sources /cluster/resources,
        # which is cluster-WIDE, so on a 4-node cluster every host was reporting
        # the whole cluster's VMs — all four agents shipped the identical
        # "vms=73" while their USB counts differed, and the per-host card showed
        # a cluster total where an operator reads a local one. Each entry
        # carries the owning ``node`` (vm_inventory._vm_entry), so the filter is
        # exact.
        #
        # Fail OPEN: if the node name can't be resolved, or no VM matches it
        # (name mismatch / an older agent that predates the ``node`` field),
        # keep the unfiltered list. Showing a cluster-wide count is a much
        # smaller failure than blanking the fleet's VM list entirely.
        # Keep only VMs on this node, warning once if none match.
        _all_vms = (vms_resp or {}).get("vms", []) or []
        _local = str(getattr(self, "_local_node", "") or self.hostname or "").strip()
        if _local and _all_vms:
            _mine = [v for v in _all_vms
                     if str(((v or {}).get("node") or "")).strip() == _local]
            if _mine:
                _all_vms = _mine
            elif not getattr(self, "_warned_node_scope", False):
                self._warned_node_scope = True
                logger.warning(
                    "cs telemetry: no VM reports node=%r (seen: %s) — shipping the "
                    "UNFILTERED cluster-wide list; the per-host VM count will be a "
                    "cluster total", _local,
                    sorted({str((v or {}).get("node") or "?") for v in _all_vms})[:5])
        # Build the per-VM records.
        vms = []
        for v in _all_vms:
            v = v or {}
            vms.append({
                "vmid":            v.get("vmid"),
                "name":            v.get("name"),
                "status":          v.get("status", "unknown"),
                "type":            v.get("type", "qemu"),
                "cpu":             v.get("cpu", 0),
                "mem":             v.get("mem_bytes", 0) or 0,
                "maxmem":          v.get("mem_bytes", 0) or 0,
                "is_template":     _is_template(v),
                "tags":            v.get("tags", []),
                "node":            v.get("node", ""),
                # Authoritative tier (t1/t2/t3) by passthrough — the cs spoke maps
                # this vmid → client hostname and stamps it on the Clients row so
                # csClassifyClient renders the correct badge (T3 especially, which
                # has no USB dongle and would otherwise fall to the T1 default).
                "tier":            tiers.get(str(v.get("vmid"))),
                # In-guest health of this VM's dongle (QGA probe): healthy /
                # no_driver / no_assoc / no_gateway / not_visible. The cs spoke
                # maps vmid→client and stamps it on the Clients row so the Hub UI
                # can flag "USB present but no driver loaded", etc. None = no data.
                "health":          _health.get(str(v.get("vmid"))),
                # What this client's radio can see. Only present for wifi-side
                # faults (no_scan / no_assoc) — healthy clients are not probed.
                "visible_ssids":   _ssids.get(str(v.get("vmid"))),
                "_agent_hostname": self.hostname,
            })

        # Mirror the allocator's actual range resolution so the UI shows the
        # VMID block this host really uses. The cs speak sends flat
        # vmid_start/vmid_end (default 90000/99999); when those are at the
        # default the allocator derives a per-host block from this host's
        # hostname suffix (svr-02→90025-90048), so reporting the flat default
        # here would be wrong. Resolve the same way (incl. vm_set_override).
        # This host's VMID range.
        _usb = cs_cfg.get("usb_config") or {}
        _max_slots = int(usb_provision._cfg_first(
            _usb, ("usb_max_slots", "max_slots"), 24) or 24)
        _vstart, _vend, _batch_id, _ = usb_provision._host_vmid_range(
            self.hostname, _max_slots,
            _usb.get("vmid_start"), _usb.get("vmid_end"),
            _usb.get("vm_set_override") or cs_cfg.get("vm_set_override") or 0,
        )
        vmid_range = {"start": _vstart, "end": _vend, "batch_id": _batch_id}

        # USB passthrough detail: scan /sys/bus/usb/devices and classify against
        # the hub-delivered certified/ignored vidpid sets. Best-effort → empty
        # lists on any failure (the cs spoke tolerates empty).
        # Scan USB devices.
        try:
            usb = usb_provision.cs_usb_telemetry(self)
        except Exception as exc:  # noqa: BLE001
            logger.warning("cs telemetry: usb scan failed: %s", exc)
            usb = {"usb_state": [], "present_usb": [], "unknown_usb": [],
                   "quarantine": [], "excluded": []}

        # The full telemetry body.
        return {
            "node":             node,
            "vms":              vms,
            "agent_version":    get_version(),
            "pve_version":      first.get("proxmox_version", ""),
            "vmid_range":       vmid_range,
            "vm_set_override":  int(cs_cfg.get("vm_set_override", 0) or 0),
            "effective_vm_set": max(1, int(cs_cfg.get("effective_vm_set", 1) or 1)),
            "template_lock":    str(cs_cfg.get("template_lock", "") or ""),
            "provision_halt":   usb_provision.current_provision_halt(),
            "delete_gate":      usb_provision.current_delete_gate(),
            "prov_run":         usb_provision.current_prov_run(),
            "deleting_vmids":   usb_provision.current_deleting_vmids(),
            "reclone_vmids":    usb_provision.current_reclone_vmids(),
            "reclone_state":    usb_provision.current_reclone_state(),
            "managed_crontab_status": getattr(self, "_managed_crontab_status", None),
            "usb_state":        usb.get("usb_state") or [],
            "present_usb":      usb.get("present_usb") or [],
            "unknown_usb":      usb.get("unknown_usb") or [],
            # Quarantined dongles (dmesg kernel USB errors — bus-id + reason +
            # strikes + recovers_in_s). cs_usb_telemetry has always returned this,
            # but the frame dropped it here, so the cs spoke's body.get("quarantine")
            # was permanently [] → the WebUI QT tile and fleet 🚫 N QT pill never
            # rendered and a sidelined dongle was only visible in the auto-provision
            # card's "no eligible dongles (quarantined=[...])" reason string.
            "quarantine":       usb.get("quarantine") or [],
            # Excluded buses (destroy-fail / anti-churn). Culled by the provision
            # loop exactly like quarantine, so the WebUI "available dongles" count
            # must subtract these too or it overcounts.
            "excluded":         usb.get("excluded") or [],
            # Missing-dongle diagnostics + probable cause (roster of every dongle
            # ever seen vs what's on the bus now, kernel evidence, autosuspend
            # settings, controllers, uhubctl PPPS capability). Collected on a slow
            # cadence by _slow_jobs_loop (deliberately OFF this loop).
            "usb_diagnostics":  getattr(self, "_last_usb_diag", None) or {},
            # Guest-agent watchdog: last sweep's outcome (checked/responding +
            # which VMs were reset / power-cycled / started). Surfaced so an
            # unexplained VM restart is attributable instead of a mystery.
            "guest_watchdog":   guest_watchdog.current_guest_watchdog(),
            # Per-VM persisted record (last_ok / last_ping_error* /
            # ping_error_streak) — durable across passes, unlike the
            # single-pass "guest_watchdog" summary above. A ping that TIMES
            # OUT (the guest's virtio-serial socket itself is wedged — the
            # single strongest "OS genuinely hung" signal) now escalates
            # normally, but this is what makes that streak visible after the
            # fact instead of only a since-scrolled-away log line.
            "guest_watchdog_state": guest_watchdog.current_guest_watchdog_state(),
            # Present T1/T3 PCI devices (host lspci ∩ the allow-lists) — WebUI PCI tab.
            "t1_pci_devices":   (getattr(self, "_last_pci", None) or {}).get("t1_pci_devices", []),
            "t3_pci_devices":   (getattr(self, "_last_pci", None) or {}).get("t3_pci_devices", []),
            # Auto-provision diagnostic — WHY the last pass provisioned nothing
            # (or did). Surfaced through the cs spoke → hub cache → WebUI
            # Auto-Provisioning card so a silent gate (no dongle_vidpids / no
            # template ids / no eligible dongles) is visible without grepping the
            # agent log. ``loop_running`` is a heartbeat (3× the 60s cadence); it
            # is False before the first tick or after the loop task has died.
            "provision": {
                "cs_enabled":         bool(self.cs_enabled),
                "loop_running":       usb_provision.current_provision_loop_running(),
                "auto_provision_on": usb_provision.current_auto_provision_on(),
                "reason":            usb_provision.current_provision_reason(),
                "halt":              usb_provision.current_provision_halt(),
                "config":           usb_provision.current_provision_cfg_snapshot(),
            },
            # ── Telemetry-freshness diagnostic ──────────────────────────────
            # Stamps HOW and WHEN this frame was produced on the agent, so the
            # VM Server detail page can show where the delay is: agent gen age,
            # per-phase collect durations (the pvesh calls that stall on a
            # loaded host), the effective cadence, and the loop iteration.
            # The cs spoke adds ingested_at and the hub adds cached_at, giving a
            # per-hop age chain: agent → spoke → hub → WebUI.
            "telemetry": {
                "gen_ts":       time.time(),                       # frame built at (agent clock)
                "agent_id":     self.agent_id,
                "hostname":     self.hostname,
                "agent_version": get_version(),
                "cs_enabled":   bool(self.cs_enabled),
                "iter":         getattr(self, "_telemetry_iter", 0),
                "interval_s":   getattr(self, "_last_interval_s", None),  # cadence of the PREVIOUS tick
                "last_tick_done_ts": getattr(self, "_last_tick_done_ts", None),
                "phase_ms":     dict(getattr(self, "_last_phase_ms", {}) or {}),
                # True when THIS frame carries a reused snapshot because the live
                # collect failed/timed out — the frame still flows (keeps the host
                # in-contact) but the VM/node data is stale. The hub read path shows
                # a 'telemetry stale' badge instead of a false 'fresh'.
                "stale_collect": bool(getattr(self, "_collect_stale", False)),
                "vm_count":     len(vms),
                "node_count":   len(nodes_list),
                # Reconnect context (Details page): how many times the WS has
                # dropped, and why/when it last dropped — so a "just bounced,
                # back now" reads as expected rather than alarming on a remote box.
                "reconnect_count":       getattr(self, "_reconnect_count", 0),
                "last_disconnect_reason": getattr(self, "_last_disconnect_reason", None),
                "last_disconnect_age_s": (int(time.time() - self._last_disconnect_ts)
                                          if getattr(self, "_last_disconnect_ts", None) else None),
            },
        }

    # ── Client Simulation mode actuation ──────────────────────────────────────
    # The hub pushes self.config["client_simulation"] down via UPDATE_CONFIG
    # (see the UPDATE_CONFIG handler above). When the enabled flag flips we start
    # or stop the CS background task group. Phase A only logs the transition;
    # later phases spawn the real tasks (_cs_telemetry_loop, _usb_provision_loop,
    # _hw_watchdog_loop, _vm_agent_watchdog_loop) inside _start_cs_tasks.

    async def _set_cs_enabled(self, enabled: bool) -> None:
        """Turn client simulation on or off, starting or stopping its background tasks."""
        # Turning on: start the cs tasks and make sure the hub token exists.
        if enabled and not self.cs_enabled:
            self.cs_enabled = True
            cs_cfg = self.config.get("client_simulation") or {}
            logger.info(f"client_simulation enabled=true (tenant={cs_cfg.get('tenant_id')})")
            await self._start_cs_tasks()
            # Auto-provision + relay the cs-hub Proxmox API token so the cs spoke
            # can sim-tag VMs with NO manual key setup. Background (pvesh create
            # takes a couple seconds) so it never delays CS startup; cached +
            # re-emitted on later enables (see _ensure_cs_hub_token).
            _tok_task = asyncio.create_task(self._ensure_cs_hub_token("auto"))
            self._cs_long_ops.add(_tok_task)
            _tok_task.add_done_callback(self._cs_long_ops.discard)
        # Turning off: stop the cs tasks.
        elif not enabled and self.cs_enabled:
            self.cs_enabled = False
            logger.info("client_simulation disabled")
            await self._stop_cs_tasks()

    async def _start_cs_tasks(self) -> None:
        """Spawn the Client Simulation background tasks (Phases C/E).

        - hw_watchdog_loop: kernel-journal Tier-1/Tier-2 hardware fault scan.
        - vm_agent_watchdog_loop: per sim-VM guest-agent ping → warn → soft reboot.
        - _usb_blacklist_loop: periodically (re)writes the dongle-driver modprobe
          blacklist so the host kernel never grabs passthrough dongles.
        - _usb_provision_loop: scan → reconcile → tear down missing-dongle VMs →
          clone+provision unassigned dongles (Phase E). No-ops cleanly when no
          dongle_vidpids / templates are configured.
        Each loop no-ops cleanly (logs + returns) when its feature is disabled or
        its precondition is absent, so spawning them unconditionally on CS-enable
        is safe.
        """
        # Start each loop and keep it in the task set.
        self._cs_tasks.add(asyncio.create_task(watchdogs.hw_watchdog_loop(self)))
        self._cs_tasks.add(asyncio.create_task(watchdogs.vm_agent_watchdog_loop(self)))
        self._cs_tasks.add(asyncio.create_task(self._usb_blacklist_loop()))
        self._cs_tasks.add(asyncio.create_task(self._usb_provision_loop()))
        logger.info("CS task group started: hw_watchdog, vm_agent_watchdog, "
                    "usb_blacklist, usb_provision")

    async def _usb_blacklist_loop(self) -> None:
        """Re-apply the dongle-driver blacklist every 5 min. Idempotent
        (usb_provision.blacklist_dongle_drivers only writes on diff) and a no-op
        when no dongle_vidpids are configured (pre-Phase D)."""
        # Re-apply every 5 minutes; errors are logged and retried.
        while True:
            try:
                await usb_provision.blacklist_dongle_drivers(self)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"usb_blacklist_loop: {e}")
            await asyncio.sleep(300)

    async def _usb_provision_loop(self) -> None:
        """Periodic USB-provision pass (Phase E). No-ops when no dongle_vidpids
        are configured. Interval defaults to 60s (env USB_PROVISION_INTERVAL_S)."""
        # Pass interval, at least 15 seconds.
        interval = 60
        try:
            interval = max(15, int(os.environ.get("USB_PROVISION_INTERVAL_S", "60")))
        except Exception:
            pass
        # Guard: never provision on a STALE cached toggle. Wait for the hub to
        # (re)confirm config this session (an UPDATE_CONFIG carrying
        # client_simulation) before the first provision pass. If it doesn't within
        # USB_PROVISION_CONFIG_WAIT_S (default 300), proceed on cached config with a
        # warning so a genuinely hub-offline host still auto-provisions eventually.
        # Replaces the old fixed 10s settle, which raced the hub's reconnect push
        # and provisioned VMs on the stale toggle before the fresh OFF arrived.
        cfg_wait_s = 300
        try:
            cfg_wait_s = max(0, int(os.environ.get("USB_PROVISION_CONFIG_WAIT_S", "300")))
        except Exception:
            pass
        # Wait up to the limit for the hub to send its config.
        waited = 0.0
        while not self._cs_config_synced and waited < cfg_wait_s:
            await asyncio.sleep(2)
            waited += 2
        # Log whether the config arrived.
        if self._cs_config_synced:
            logger.info("usb_provision: hub config confirmed after %.0fs — starting provision passes", waited)
        else:
            logger.warning("usb_provision: hub config NOT confirmed after %ds — proceeding on cached config; "
                           "auto-provision may act on stale settings until the hub reconnects", cfg_wait_s)
        # Run a pass each interval; errors are logged and retried.
        while True:
            try:
                # Feed the rolling 1h cpu/mem window the auto-provision brain
                # gates on (cs _record_resource_samples). Sampled on the same
                # cadence as the provision loop.
                # sample_resources is async (Proxmox node stats via pvesh) —
                # awaited here on the same cadence as the provision pass.
                await usb_provision.sample_resources(self)
                await usb_provision.run_provision_loop(self)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"usb_provision_loop: {e}")
            await asyncio.sleep(interval)

    async def _stop_cs_tasks(self) -> None:
        """Cancel every running CS background task + any in-flight long op /
        token-provision task and clear the groups. A disabled host stops
        mutating VMs immediately."""
        # Cancel and forget the background loops.
        for task in list(self._cs_tasks):
            task.cancel()
        self._cs_tasks.clear()
        # Cancel and forget in-flight long operations.
        for task in list(self._cs_long_ops):
            task.cancel()
        self._cs_long_ops.clear()
        logger.info("CS task group stopped (background + long ops)")


if __name__ == "__main__":
    # Command-line options.
    parser = argparse.ArgumentParser()
    # --spoke-ip is the normal way to pin the agent: supply ONLY the spoke's IP
    # (or hostname) and the agent probes its known /ws/agent endpoints to work
    # out the scheme + port + path itself (see _resolve_spoke_url →
    # discovery.resolve_agent_url). No need to know wss-vs-ws or 443-vs-8767.
    parser.add_argument("--spoke-ip", default=os.getenv("SPOKE_IP") or None,
                        help="spoke IP/host to dial; scheme+port+/ws/agent are auto-determined")
    # --spoke-url is the OPTIONAL power-user / legacy form: a fully-pinned
    # ws(s)://host:port/ws/agent. It wins over --spoke-ip. When neither is
    # supplied (and no SPOKE_IP/SPOKE_URL env) the agent auto-discovers the hub
    # box via DNS (lm-hub.<dns-suffix>) then mDNS and targets its agent listener.
    parser.add_argument("--spoke-url", default=os.getenv("SPOKE_URL") or None,
                        help="fully-pinned ws(s)://host:port/ws/agent (advanced; "
                             "prefer --spoke-ip)")
    # --id is OPTIONAL: when not supplied the agent derives its id from the
    # current OS hostname at startup, so a cloned+renamed Proxmox node reconnects
    # under a new id (correlated to the old one via the install UUID by the hub)
    # instead of being frozen to the hostname captured at install. A pinned --id
    # (install_pxmx.sh printed cmd / explicit --id) wins.
    parser.add_argument("--id", default=None)
    parser.add_argument("--secret")
    args = parser.parse_args()
    # Default the agent id to the hostname.
    if not args.id:
        # Derived id = the bare hostname (no "-agent" suffix). A pinned --id
        # still wins; only the unpinned/derived case is affected.
        args.id = socket.gethostname()

    # Start the agent; Ctrl-C exits quietly.
    try:
        agent = ProxmoxAgent(args.spoke_url, args.id, args.secret,
                             spoke_ip=args.spoke_ip)
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass

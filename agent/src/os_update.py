"""Fleet OS-package updates (apt) for spokes, agents and the hub.

DISTINCT FROM THE LM CODE UPDATE PATH. ``update_pipeline.py`` /
``messaging/self_update.py`` ship *our* code (git/tarball + SPOKE_UPDATE
fan-out). This module updates the underlying OPERATING SYSTEM packages of the
box a node runs on. The two are deliberately separate: they have different
blast radii, different approval requirements, and different failure modes, and
conflating them would let a routine code push drag a kernel upgrade along with
it.

Design decisions (operator-chosen, see the WebUI panel):
  * ``apt-get dist-upgrade`` — what Proxmox documents for PVE hosts; plain
    ``upgrade`` silently holds back kernel/PVE transitions and the host drifts.
  * NEVER auto-reboot. Kernel/PVE updates commonly need one, and these hosts are
    running the client fleet. We report ``reboot_required`` and stop; rebooting
    is a separate, explicit operator action.
  * Eligibility is DETECTED, never assumed from "the node reports in". The fleet
    is not homogeneous: TrueNAS SCALE is Debian underneath but appliance-managed
    (apt corrupts its own updater), OPNsense is FreeBSD, and `nw` nodes are
    switches/APs with no host at all. Those are reported as unmanaged WITH A
    REASON rather than hidden, so "up to date" is never confused with "not
    covered".

Selective patching: ``apply_updates(packages=[...])`` upgrades ONLY the named
packages (``apt-get install --only-upgrade``) instead of the whole node. An
empty list is refused — it must never silently widen into a full dist-upgrade.

Privilege: apt and reboot need root. Root nodes (generic agent, pxmx host
agent) run apt directly; nodes running as ``svc_lm`` (hub, cs spoke, standalone
dns/dhcp) go through ``sudo -n /usr/local/bin/lm-os-update`` — a root-owned
helper with a fixed set of actions (``scripts/lm-os-update``), installed with a
matching sudoers rule. Without it a check still works but apply is reported as
blocked WITH the reason, rather than failing mid-run.

Fixing a blocked node: ``fix_access(username, password)`` takes a root (or
sudo-capable) login typed ONCE by whoever owns the node and uses it to install
that helper + sudoers rule. The password only ever goes to su/sudo's prompt over
a pty; it is never stored, logged or put on a command line. After that the node
patches with no password, through the same narrow rule as an installer-built one.

Everything here is synchronous subprocess work; callers run it via
``asyncio.to_thread`` so a 10-minute dist-upgrade never blocks the event loop.

VENDORED: ``pxmx/agent/src/os_update.py`` is a verbatim copy. Change both.
"""
from __future__ import annotations

# base64 safely ships the helper file over a shell; logging for diagnostics.
import base64
import logging
# os/pwd for paths and users; pty/select drive su/sudo password prompts.
import os
import pty
import pwd
# re validates names; shlex quotes shell args; shutil finds binaries.
import re
import select
import shlex
import shutil
# signal/subprocess/time run and time-limit the apt and helper commands.
import signal
import subprocess
import time
# Type hints only.
from typing import Any, Dict, List, Optional

# Named logger for OS-update messages.
logger = logging.getLogger("OsUpdate")

# apt needs an explicit non-interactive posture or a changed config file opens a
# prompt on stdin that nothing will ever answer — the process then hangs until
# the timeout, mid-upgrade, which is the worst place to be interrupted.
_APT_ENV = {
    **os.environ,
    "DEBIAN_FRONTEND": "noninteractive",
    "APT_LISTCHANGES_FRONTEND": "none",
    "NEEDRESTART_MODE": "a",
}
# dpkg options: keep existing config files, take the package default for new ones.
_APT_CONF = [
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]

# Subprocess timeouts for check (list) and apply (upgrade) runs.
CHECK_TIMEOUT_S = 180
APPLY_TIMEOUT_S = 3600      # a PVE dist-upgrade on a slow mirror genuinely takes this long

# Wait for the dpkg lock rather than dying with rc=100 when another apt user
# (a role deploy, unattended-upgrades) is mid-run. Each wait MUST stay under the
# subprocess timeout above, or we would kill apt for waiting as instructed and
# report a timeout instead of the queue it was politely sitting in.
_CHECK_LOCK_TIMEOUT_S = 120
_APPLY_LOCK_TIMEOUT_S = 600
_DPKG_PENDING = "dpkg has unfinished work"


def _lock_flags(timeout_s: int) -> List[str]:
    """Return apt options telling it to wait up to timeout_s for the dpkg lock."""
    # apt's lock-wait option.
    return ["-o", f"DPkg::Lock::Timeout={timeout_s}"]


# Capabilities this node understands beyond the original check/apply-all. The
# hub only offers package selection / reboot for nodes that report them.
FEATURES = ["packages", "reboot", "fix_access"]

# Root helper install path, its source in this repo, its sudoers rule, and the fix timeout.
HELPER = "/usr/local/bin/lm-os-update"
HELPER_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "..", "..", "scripts", "lm-os-update")
SUDOERS_FILE = "/etc/sudoers.d/lm-os-update"
FIX_ACCESS_TIMEOUT_S = 120
# Valid Linux user names.
_USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]*$")
# Debian package name, optionally arch-qualified. Same rule as the helper's.
_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.\-]*(:[a-z0-9\-]+)?$")
# apt prints "404  Not Found" (two spaces) when a repository no longer has a file.
_APT_404_RE = re.compile(r"\b404\s+Not Found", re.IGNORECASE)


def _apt_failure_hint(stderr: str) -> str:
    """Distinguish stale package indexes from a missing repository."""
    if "unable to change to root gid" in (stderr or ""):
        return " — check the service's systemd capability bounds for sudo; reinstall the corrected unit"
    if _APT_404_RE.search(stderr or ""):
        return (" — refresh package lists and check mirror synchronization; if the "
                "repository still returns 404, this OS release may be past "
                "end of support (its repository moved to an archive); fix the apt "
                "sources or upgrade the OS")
    return ""


def _is_root() -> bool:
    """True when running as root (or on a platform without geteuid)."""
    # Missing geteuid (non-POSIX) counts as root.
    return getattr(os, "geteuid", lambda: 0)() == 0


def _privileged(action: str, args: Optional[List[str]] = None) -> List[str]:
    """argv for a root-only step: direct when root, else via the sudo helper."""
    # Non-root nodes go through the sudo helper with the same action name.
    args = list(args or [])
    if not _is_root():
        return ["sudo", "-n", HELPER, action, *args]
    # Root nodes run the equivalent command directly.
    direct = {
        "update": ["apt-get", "update", "-qq", "-o", "APT::Update::Error-Mode=any",
                   *_lock_flags(_CHECK_LOCK_TIMEOUT_S)],
        "dist-upgrade": ["apt-get", "dist-upgrade", "-y", *_APT_CONF,
                         *_lock_flags(_APPLY_LOCK_TIMEOUT_S)],
        "upgrade-only": ["apt-get", "install", "--only-upgrade", "-y", *_APT_CONF,
                         *_lock_flags(_APPLY_LOCK_TIMEOUT_S)],
        # Lock diagnostics must use a predictable locale for the retry check.
        "configure": ["env", "LC_ALL=C", "dpkg", "--force-confdef", "--force-confold",
                      "--configure", "-a"],
        "reboot": ["shutdown", "-r", "+1", "LM: operator-approved reboot"],
    }
    return direct[action] + args


def _privilege_blocker() -> str:
    """Why this node can't run apt/reboot itself ("" when it can)."""
    # Root, or the helper is installed: nothing blocks.
    if _is_root() or os.path.exists(HELPER):
        return ""
    # Otherwise explain how to fix it.
    return ("this node runs as a non-root user and the lm-os-update helper is not "
            "installed — use Fix access (one-time root password) or re-run the "
            "node's installer")


def _run(argv: List[str], timeout: float) -> subprocess.CompletedProcess:
    """Run a command with captured text output, a timeout, and the non-interactive apt env."""
    # Capture stdout/stderr as text and apply the apt env.
    return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=timeout, env=_APT_ENV)


def detect_capability() -> Dict[str, Any]:
    """Can this node be OS-updated by us, and how?

    Returns ``{eligible, manager, flavor, reason}``. ``reason`` is always set
    when ``eligible`` is False so the UI can say WHY a node is unmanaged instead
    of silently omitting it.
    """
    # Appliance checks come FIRST: TrueNAS SCALE ships apt, so an apt-first probe
    # would happily classify it as eligible and then break its updater.
    if os.path.exists("/usr/bin/midclt") or os.path.exists("/etc/truenas"):
        return {"eligible": False, "manager": None, "flavor": "truenas",
                "reason": "TrueNAS is appliance-managed — update it from its own UI "
                          "(apt here corrupts the appliance updater)"}
    # OPNsense is FreeBSD; apt does not apply.
    if os.path.exists("/usr/local/sbin/opnsense-version"):
        return {"eligible": False, "manager": None, "flavor": "opnsense",
                "reason": "OPNsense is FreeBSD and appliance-managed — update it "
                          "from its own UI"}
    # No apt-get at all: not Debian-family.
    if not shutil.which("apt-get"):
        return {"eligible": False, "manager": None, "flavor": "unknown",
                "reason": "no apt-get on this node — not a Debian-family host"}
    # Debian-family host; note whether it is Proxmox.
    flavor = "proxmox" if shutil.which("pveversion") else "debian"
    return {"eligible": True, "manager": "apt", "flavor": flavor, "reason": ""}


def _reboot_required() -> bool:
    """Debian marks this file; Proxmox kernel updates set it too."""
    # Either location of the marker file means a reboot is pending.
    return os.path.exists("/var/run/reboot-required") or os.path.exists("/run/reboot-required")


def _parse_upgradable(text: str) -> List[Dict[str, str]]:
    """Parse ``apt list --upgradable`` into ``[{package, candidate, current}]``.

    Line shape: ``pkg/suite 1.2.3 amd64 [upgradable from: 1.2.2]``. Anything that
    doesn't match is skipped rather than guessed at — a half-parsed package name
    in an approval UI is worse than a missing row.

    The suite is kept and used to flag SECURITY updates (``*-security``, and
    Proxmox's own ``pve-*`` repos carry security fixes too). dist-upgrade applies
    everything regardless; the flag exists so the approval panel can show what a
    batch actually contains rather than just a count.
    """
    # Parsed rows.
    out: List[Dict[str, str]] = []
    # Skip blank lines, the "Listing..." header, and anything without a suite.
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("Listing") or "/" not in line:
            continue
        # Pull package, suite, candidate version, and current version.
        m = re.match(r"^([^/\s]+)/(\S+)\s+(\S+)\s+\S+\s+\[upgradable from:\s*([^\]]+)\]", line)
        if not m:
            continue
        # Flag security updates by suite name.
        suite = m.group(2)
        out.append({"package": m.group(1), "suite": suite,
                    "candidate": m.group(3), "current": m.group(4).strip(),
                    "security": bool(re.search(r"security", suite, re.I))})
    return out


def os_release() -> Dict[str, str]:
    """``{"id": "debian", "codename": "trixie"}`` from /etc/os-release."""
    # Read KEY=value lines; a missing file yields empty fields.
    info: Dict[str, str] = {}
    try:
        with open("/etc/os-release") as f:
            for line in f:
                key, _, value = line.strip().partition("=")
                info[key] = value.strip().strip('"')
    except OSError:
        pass
    # Return just the distro id and codename.
    return {"id": info.get("ID", ""), "codename": info.get("VERSION_CODENAME", "")}


def installed_packages() -> List[List[str]]:
    """Installed packages for the hub's CVE lookup (``os_cve``).

    Rows are ``[package, version]``, or ``[package, version, source,
    source_version]`` when the source package differs — CVEs are tracked per
    source package. Read-only; [] if dpkg-query fails."""
    # dpkg-query format: status, package, version, source package, source version.
    fmt = "${db:Status-Abbrev}\t${Package}\t${Version}\t${source:Package}\t${source:Version}\n"
    # Run dpkg-query; on failure return nothing.
    try:
        r = _run(["dpkg-query", "-W", "-f", fmt], CHECK_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning("dpkg-query failed: %s", exc)
        return []
    # Keep installed ("ii") rows; add source fields only when they differ.
    rows: List[List[str]] = []
    for line in (r.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) != 5 or not parts[0].startswith("ii"):
            continue
        _, pkg, ver, src, src_ver = parts
        rows.append([pkg, ver] if (src, src_ver) == (pkg, ver) else [pkg, ver, src, src_ver])
    return rows


def _refresh_lists() -> subprocess.CompletedProcess:
    """Retry only APT lists-lock contention; DPkg::Lock::Timeout does not cover it."""
    started = time.monotonic()
    while True:
        remaining = CHECK_TIMEOUT_S - (time.monotonic() - started)
        if remaining <= 0:
            raise subprocess.TimeoutExpired("apt-get update", CHECK_TIMEOUT_S)
        result = _run(_privileged("update"), remaining)
        busy = "Could not get lock /var/lib/apt/lists/lock" in (result.stderr or "")
        if not result.returncode or not busy or time.monotonic() - started >= _CHECK_LOCK_TIMEOUT_S:
            return result
        time.sleep(5)


def _dpkg_blocker() -> str:
    """Numeric dpkg journal entries mean an active or interrupted transaction."""
    try:
        if any(name.isdecimal() for name in os.listdir("/var/lib/dpkg/updates")):
            return _DPKG_PENDING
    except OSError as exc:
        logger.warning("Cannot inspect dpkg journal: %s", exc)
        return "cannot inspect dpkg journal; check /var/lib/dpkg/updates and its permissions before retrying"
    return ""


def _supports_dpkg_configure() -> bool:
    """Check for the fixed recovery action without changing package state."""
    if _is_root():
        return True
    result = _run([HELPER, "supports-configure"], 30)
    if result.returncode == 0 and result.stdout.strip() == "dpkg-configure-v1":
        return True
    if result.returncode == 2 and "usage: lm-os-update" in (result.stderr or ""):
        return False
    raise RuntimeError(f"cannot check OS update helper: {(result.stderr or '').strip()[-300:]}")


def _configure_dpkg(deadline: float | None = None) -> subprocess.CompletedProcess:
    """Finish interrupted configuration, waiting only for a recognized dpkg lock."""
    started = time.monotonic()
    deadline = deadline if deadline is not None else started + APPLY_TIMEOUT_S
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("dpkg --configure -a", APPLY_TIMEOUT_S)
        result = _run(_privileged("configure"), remaining)
        # Debian dpkg emits its lock description, not APT's lock-path diagnostic.
        busy = re.search(r"^dpkg: error: dpkg (?:frontend|database) lock (?:is|was) "
                         r"locked by [^\r\n]+ process\b",
                         result.stderr or "", re.IGNORECASE | re.MULTILINE)
        if not result.returncode or not busy or time.monotonic() - started >= _APPLY_LOCK_TIMEOUT_S:
            return result
        time.sleep(5)


def check_updates(refresh: bool = True) -> Dict[str, Any]:
    """List pending OS package updates. Read-only — never installs anything."""
    # Not eligible: return an empty, successful result with the reason.
    cap = detect_capability()
    if not cap["eligible"]:
        return {"status": "SUCCESS", "eligible": False, "reason": cap["reason"],
                "flavor": cap["flavor"], "packages": [], "count": 0,
                "reboot_required": False}
    # Non-fatal warnings and whether we have privilege to refresh.
    warnings: List[str] = []
    blocker = _privilege_blocker()
    # Cached inventory is still useful, but never install from a failed refresh.
    if refresh and blocker:
        warnings.append("package lists not refreshed: " + blocker)
    elif refresh:
        try:
            r = _refresh_lists()
            # Older installed helpers may return zero after a partial fetch.
            err = r.stderr or ""
            if r.returncode or "Failed to fetch" in err or "Some index files failed" in err:
                warnings.append(f"apt-get update incomplete (exit {r.returncode}): "
                                f"{(r.stderr or '').strip()[:300]}{_apt_failure_hint(r.stderr)}")
        except subprocess.TimeoutExpired:
            warnings.append(f"apt-get update timed out after {CHECK_TIMEOUT_S}s")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"apt-get update failed: {exc}")
    refresh_failed = bool(warnings)
    helper_needs_upgrade = False
    journal_blocker = _dpkg_blocker() if not blocker else ""
    if journal_blocker == _DPKG_PENDING:
        try:
            if _supports_dpkg_configure():
                warnings.append("unfinished dpkg configuration will be resumed when patching")
                journal_blocker = ""
            else:
                helper_needs_upgrade = True
                blocker = ("OS update helper needs an upgrade to repair interrupted packages; "
                           "use Fix access with a root or sudo login")
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            blocker = f"cannot check OS update helper: {exc}"
    apply_blocker = blocker or journal_blocker
    if not apply_blocker and refresh_failed:
        hint = _apt_failure_hint(warnings[0])
        if not hint and "/var/lib/apt/lists/lock" in warnings[0]:
            hint = " — APT lists are locked; wait for the other package job to finish"
        apply_blocker = "package lists not refreshed; check APT sources and retry" + hint
    features = FEATURES if blocker or not apply_blocker else [f for f in FEATURES if f != "fix_access"]
    # List upgradable packages; a failure here is an error.
    try:
        r = _run(["apt", "list", "--upgradable"], CHECK_TIMEOUT_S)
        if r.returncode:
            raise RuntimeError(f"apt list exited {r.returncode}")
        pkgs = _parse_upgradable(r.stdout)
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "eligible": True, "flavor": cap["flavor"],
                "message": f"listing upgradable packages failed: {exc}",
                "packages": [], "count": 0, "reboot_required": _reboot_required(),
                "warnings": warnings, "apply_blocker": apply_blocker or "package listing failed",
                "helper_needs_upgrade": helper_needs_upgrade,
                "features": features if blocker else [f for f in features if f != "fix_access"]}
    # Count security updates and return the full result plus the CVE inventory.
    sec = sum(1 for p in pkgs if p.get("security"))
    return {"status": "SUCCESS", "eligible": True, "flavor": cap["flavor"],
            "packages": pkgs, "count": len(pkgs),
            "security_count": sec, "other_count": len(pkgs) - sec,
            "reboot_required": _reboot_required(), "warnings": warnings,
            "features": features, "apply_blocker": apply_blocker,
            "helper_needs_upgrade": helper_needs_upgrade,
            "os": os_release(), "installed": installed_packages()}


def apply_updates(packages: Optional[List[str]] = None) -> Dict[str, Any]:
    """Upgrade the node. NEVER reboots, whatever the outcome.

    ``packages=None`` → ``apt-get dist-upgrade -y`` (everything).
    ``packages=[...]`` → ``apt-get install --only-upgrade`` of just those; names
    no longer pending are skipped and reported. An empty list is refused.

    Returns the package count applied plus ``reboot_required`` so the caller can
    surface a badge. Output is tail-capped: a dist-upgrade log is enormous and
    the useful part is the end.
    """
    # Only eligible nodes are upgraded.
    cap = detect_capability()
    if not cap["eligible"]:
        # Refuse rather than fall back to something clever. An "update" path that
        # improvises on an appliance is exactly how you break one.
        return {"status": "ERROR", "eligible": False, "reason": cap["reason"],
                "message": f"refusing to apply updates: {cap['reason']}"}
    # Need root or the helper.
    blocker = _privilege_blocker()
    if blocker:
        return {"status": "ERROR", "eligible": True, "message": blocker,
                "reboot_required": _reboot_required()}
    # Packages actually upgraded and those skipped as no longer pending.
    selected: List[str] = []
    skipped: List[str] = []
    # Selective mode: require at least one name and validate every name.
    if packages is not None:
        names = [str(p).strip() for p in packages if str(p).strip()]
        if not names:
            return {"status": "ERROR", "eligible": True,
                    "message": "no packages selected"}
        bad = [p for p in names if not _PKG_RE.match(p)]
        if bad:
            return {"status": "ERROR", "eligible": True,
                    "message": f"invalid package name(s): {', '.join(bad[:10])}"}
    # Refresh and snapshot what is pending before the upgrade.
    before = check_updates(refresh=True)
    if before.get("apply_blocker") or before.get("status") != "SUCCESS" or not before.get("eligible"):
        return {"status": "ERROR", "eligible": before.get("eligible", True),
                "message": (before.get("apply_blocker") or before.get("message")
                            or before.get("reason") or "package preflight failed"),
                "reboot_required": _reboot_required()}
    # Selective mode: avoid even recovery when there is no requested work.
    if packages is not None:
        pending = {p.get("package") for p in before.get("packages") or []}
        selected = [p for p in dict.fromkeys(names) if p in pending]
        skipped = [p for p in dict.fromkeys(names) if p not in pending]
        # Nothing left to do: report success without running apt.
        if not selected:
            return {"status": "SUCCESS", "eligible": True, "flavor": cap["flavor"],
                    "mode": "packages", "applied": 0, "packages_applied": [],
                    "skipped": skipped, "remaining": int(before.get("count") or 0),
                    "reboot_required": _reboot_required(),
                    "message": "none of the selected packages are still pending"}
    # Older root-owned helpers retain their previous behavior until Fix access upgrades them.
    recovery_output = ""
    helper_warning = ""
    deadline = time.monotonic() + APPLY_TIMEOUT_S
    try:
        if not _supports_dpkg_configure():
            helper_warning = ("\nWarning: the installed OS update helper cannot repair interrupted "
                              "packages; upgrade it using Fix access or the installer.\n")
            logger.warning("%s", helper_warning.strip())
        else:
            recovery = _configure_dpkg(deadline)
            recovery_output = (recovery.stdout or "") + (recovery.stderr or "")
            if recovery.returncode:
                return {"status": "ERROR", "eligible": True, "returncode": recovery.returncode,
                        "message": f"dpkg configuration failed: {recovery_output.strip()[-300:]}",
                        "output": recovery_output[-4000:], "reboot_required": _reboot_required()}
            journal_blocker = _dpkg_blocker()
            if journal_blocker:
                return {"status": "ERROR", "eligible": True,
                        "message": f"dpkg configuration could not be verified: {journal_blocker}",
                        "reboot_required": _reboot_required()}
            # Configuration can finish an already-unpacked selected package.
            refreshed = check_updates(refresh=False)
            if (refreshed.get("apply_blocker") or refreshed.get("status") != "SUCCESS"
                    or not refreshed.get("eligible")):
                return {"status": "ERROR", "eligible": True,
                        "message": refreshed.get("apply_blocker") or refreshed.get("message")
                                   or "could not verify packages after dpkg configuration",
                        "reboot_required": _reboot_required()}
            if packages is not None:
                pending = {p.get("package") for p in refreshed.get("packages") or []}
                selected = [p for p in dict.fromkeys(names) if p in pending]
                skipped = [p for p in dict.fromkeys(names) if p not in pending]
                if not selected:
                    return {"status": "SUCCESS", "eligible": True, "flavor": cap["flavor"],
                            "mode": "packages", "applied": max(0, int(before["count"]) -
                                                                int(refreshed["count"])),
                            "packages_applied": [], "skipped": skipped,
                            "remaining": int(refreshed["count"]), "output": recovery_output[-4000:],
                            "reboot_required": _reboot_required(),
                            "message": "none of the selected packages are still pending"}
    except subprocess.TimeoutExpired:
        return {"status": "ERROR", "eligible": True,
                "message": "dpkg configuration timed out; the host may be mid-configuration; "
                           "check it before retrying",
                "reboot_required": _reboot_required()}
    except (OSError, RuntimeError) as exc:
        return {"status": "ERROR", "eligible": True, "message": str(exc),
                "reboot_required": _reboot_required()}
    argv = _privileged("upgrade-only", selected) if packages is not None else _privileged("dist-upgrade")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return {"status": "ERROR", "eligible": True,
                "message": "dpkg recovery exhausted the update time limit; upgrade was not started",
                "reboot_required": _reboot_required()}
    # Run the upgrade; a timeout or launch failure is reported, never retried.
    try:
        r = _run(argv, remaining)
    except subprocess.TimeoutExpired:
        return {"status": "ERROR", "eligible": True,
                "message": f"upgrade exceeded {APPLY_TIMEOUT_S}s — the host may be "
                           "mid-upgrade; check it before retrying",
                "reboot_required": _reboot_required()}
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "eligible": True, "message": str(exc),
                "reboot_required": _reboot_required()}
    # Re-list (no refresh) to count what was applied.
    after = check_updates(refresh=False)
    verified = (after.get("status") == "SUCCESS" and after.get("eligible")
                and not after.get("apply_blocker") and not _dpkg_blocker())
    if not verified and not r.returncode:
        return {"status": "ERROR", "eligible": True, "reboot_required": _reboot_required(),
                "message": "upgrade completed but remaining updates could not be verified; recheck before retrying"}
    # Success flag and a label for the error message.
    ok = r.returncode == 0
    step = "dist-upgrade" if packages is None else "package upgrade"
    # Result with counts, reboot flag, and the tail of the output.
    return {
        "status": "SUCCESS" if ok else "ERROR",
        "eligible": True,
        "flavor": cap["flavor"],
        "mode": "all" if packages is None else "packages",
        "packages_applied": selected,
        "skipped": skipped,
        "returncode": r.returncode,
        "applied": (max(0, int(before["count"]) - int(after["count"]))
                    if verified else None),
        "remaining": after.get("count") if verified else None,
        "reboot_required": _reboot_required(),
        "output": ((recovery_output + (r.stdout or "") + (r.stderr or ""))
                   [-4000 + len(helper_warning):] + helper_warning),
        "message": "" if ok else f"{step} exited {r.returncode}: "
                                 f"{(r.stderr or '').strip()[-300:]}"
                                 f"{_apt_failure_hint(r.stderr)}",
    }


def reboot_node() -> Dict[str, Any]:
    """Schedule a reboot in one minute (``shutdown -r +1``).

    Only ever called on an explicit operator action. The delay lets this node
    answer the hub before it goes down; ``shutdown -c`` on the host cancels it.
    """
    # Only eligible nodes can be rebooted.
    cap = detect_capability()
    if not cap["eligible"]:
        return {"status": "ERROR", "eligible": False,
                "message": f"refusing to reboot: {cap['reason']}"}
    # Need root or the helper.
    blocker = _privilege_blocker()
    if blocker:
        return {"status": "ERROR", "eligible": True, "message": blocker}
    # Schedule the reboot; report a launch failure or non-zero exit.
    try:
        r = _run(_privileged("reboot"), 30)
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "eligible": True, "message": str(exc)}
    if r.returncode != 0:
        return {"status": "ERROR", "eligible": True,
                "message": f"shutdown exited {r.returncode}: "
                           f"{(r.stderr or '').strip()[:300]}"}
    return {"status": "SUCCESS", "eligible": True,
            "message": "reboot scheduled in 1 minute"}


def _run_with_password(argv: List[str], password: str, max_prompts: int,
                       timeout: int) -> "tuple[int, str]":
    """Run ``argv`` on a pty, typing ``password`` at each password prompt.

    su only reads a password from a terminal, hence the pty. At most
    ``max_prompts`` prompts are answered; one more means the password was
    rejected, so the child is killed instead of left waiting. Returns
    ``(returncode, output)`` with the password scrubbed from the output.
    """
    # Fork a child on a new pty and exec the command in it.
    pid, fd = pty.fork()
    if pid == 0:  # child
        try:
            os.execvp(argv[0], argv)
        finally:
            os._exit(127)
    # Output so far, how much of it was already answered, and a deadline.
    out = b""
    answered_upto = 0
    answers = 0
    deadline = time.monotonic() + timeout
    killed = False
    try:
        # Read output until the child exits, the deadline passes, or a password is rejected.
        while True:
            if time.monotonic() > deadline:
                killed = True
                break
            # Wait briefly for output so the deadline is checked regularly.
            ready, _, _ = select.select([fd], [], [], 0.5)
            if not ready:
                continue
            # Read output; EIO or EOF means the child is done.
            try:
                chunk = os.read(fd, 1024)
            except OSError:  # EIO: the child closed the terminal
                break
            if not chunk:
                break
            out += chunk
            # Answer a new "Password:" prompt, unless we already used every allowed answer.
            pending = out[answered_upto:]
            if b"assword" in pending.lower() and pending.rstrip().endswith(b":"):
                if answers >= max_prompts:
                    killed = True
                    break
                os.write(fd, password.encode() + b"\n")
                answers += 1
                answered_upto = len(out)
    finally:
        # Kill the child if we gave up; always close the pty and reap it.
        if killed:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        os.close(fd)
        _, status = os.waitpid(pid, 0)
    # Exit code (-1 when killed), and output with the password scrubbed.
    rc = os.waitstatus_to_exitcode(status) if not killed else -1
    text = out.decode(errors="replace").replace(password, "***")
    return rc, text


def _install_script(helper: bytes, svc_user: str) -> str:
    """The root-side shell script: install the helper, then the sudoers rule.

    The helper travels inside the script (base64), so root never executes a
    file the service user could have edited. The sudoers rule is written to a
    dotted temp name (sudo ignores those) and only moved into place once
    ``visudo`` accepts it.
    """
    # Encode the helper and build the sudoers line.
    b64 = base64.b64encode(helper).decode()
    rule = f"{svc_user} ALL=(ALL) NOPASSWD: {HELPER} *"
    # The helper goes in LAST: its presence is what marks the node unblocked,
    # so a failure earlier leaves the node blocked and "Fix access" retryable.
    return "\n".join([
        "set -e",
        "umask 022",
        "mkdir -p /etc/sudoers.d",
        f"echo {shlex.quote(rule)} > {SUDOERS_FILE}.new",
        f"chmod 0440 {SUDOERS_FILE}.new",
        f"visudo -cf {SUDOERS_FILE}.new",
        f"mv -f {SUDOERS_FILE}.new {SUDOERS_FILE}",
        f"echo {b64} | base64 -d > {HELPER}.new",
        f"chown root:root {HELPER}.new",
        f"chmod 0755 {HELPER}.new",
        f"mv -f {HELPER}.new {HELPER}",
    ])


def fix_access(username: str, password: str) -> Dict[str, Any]:
    """One-time: let a non-root node patch itself from now on.

    Uses an operator-typed login (``root`` via su, or a sudo-capable user via
    su + sudo) to install the lm-os-update helper and its sudoers rule. The
    password is used for this one call and then dropped.
    """
    # Already unblocked: nothing to do.
    if not _privilege_blocker():
        try:
            if _supports_dpkg_configure():
                return {"status": "SUCCESS", "message": "updates are already enabled on this node"}
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            logger.warning("Cannot check installed OS update helper before reinstall: %s", exc)
    # Default to root; validate the user name and require a password.
    username = (username or "root").strip()
    if not _USER_RE.match(username):
        return {"status": "ERROR", "message": "invalid username"}
    if not password:
        return {"status": "ERROR", "message": "a password is required"}
    # Read the helper script from this checkout.
    try:
        with open(HELPER_SOURCE, "rb") as f:
            helper = f.read()
    except OSError:
        return {"status": "ERROR",
                "message": "helper script not found on this node — update LM on it first"}
    # The service user gets the sudoers rule; wrap the install script for su -c.
    svc_user = pwd.getpwuid(os.geteuid()).pw_name
    command = "sh -c " + shlex.quote(_install_script(helper, svc_user))
    # root needs one prompt (su); another user needs su then sudo.
    if username == "root":
        max_prompts = 1
    else:
        command = "sudo -S -p Password: " + command
        max_prompts = 2
    # Run it via su on a pty, typing the password.
    try:
        rc, output = _run_with_password(["su", username, "-c", command], password,
                                        max_prompts, FIX_ACCESS_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001
        return {"status": "ERROR", "message": f"could not run su: {exc}"}
    # Failed, or still blocked: report why.
    if rc != 0 or _privilege_blocker():
        tail = output.strip().splitlines()[-1:] or [""]
        reason = "wrong password or not allowed" if rc == -1 else tail[0][:200]
        return {"status": "ERROR", "message": f"fix failed as {username}: {reason}"}
    # Confirm sudo now accepts the helper without a password.
    check = _run(["sudo", "-n", "-l", HELPER, "update"], 30)
    if check.returncode != 0:
        return {"status": "ERROR",
                "message": "helper installed but sudo still refuses it — check "
                           f"{SUDOERS_FILE} on the node"}
    try:
        if not _supports_dpkg_configure():
            return {"status": "ERROR", "message": "installed helper does not support dpkg recovery"}
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"status": "ERROR", "message": f"could not verify installed helper: {exc}"}
    # Log and report success.
    logger.warning("os-update: helper + sudoers installed via %s", username)
    return {"status": "SUCCESS", "message": f"updates enabled (installed via {username})"}

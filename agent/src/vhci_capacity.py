"""Prepare and verify maximum USB/IP VHCI capacity on a Proxmox node.

The in-tree ``vhci_hcd`` is compiled with 8 ports and 1 controller. Those limits
are compile-time constants (``VHCI_HC_PORTS``, ``VHCI_NR_HCS``), not module
parameters, so raising them needs a rebuilt module. This helper has two parts:

* ``install`` (run by install_agent.sh) and the importer's kernel-change repair
  only QUEUE a build. The DKMS transaction itself runs in the supervised transient
  unit ``lm-vhci-build.service`` (see "Build lifecycle" below), never in the
  installer or an agent thread. It reconstructs the source attested by the authenticated
  Proxmox kernel package and uses DKMS build-only; it never installs a DKMS module.
  It checks Secure Boot, signature enforcement,
  the signing key, headers, Module.symvers and vermagic first, and fails
  closed: any doubt leaves the in-tree module in place and records the reason.
* ``ensure_capacity`` (run from the remote USB importer loop) reads sysfs and
  only swaps modules when the loaded one is not the verified build. The swap
  uses ``modprobe -r`` without force, so the kernel itself refuses to unload a
  module that is in use, and it rolls back to the in-tree module on failure.

Nothing here reboots, enrols MOK keys, changes Secure Boot or signature
enforcement, or force-unloads a module. Kernel-change rebuilds run in a
background worker and may install required packages and fetch that kernel's
exact Proxmox source; the importer loop is not blocked. A queued or building record
whose unit is not running is a fence that needs an operator (never a retry).

Target: 15 ports x 8 controllers = 120 ports per speed pool
(one USB2 pool and one USB3 pool), within stock usbip's 8-bit port range.
"""

import fcntl
import gzip
import hashlib
import json
import logging
import lzma
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

logger = logging.getLogger("PxmxAgent")

TARGET_HC_PORTS = 15
TARGET_NR_HCS = 8
PORTS_PER_POOL = TARGET_HC_PORTS * TARGET_NR_HCS  # 120 per USB2 or USB3 pool
MODULE = "vhci_hcd"
DKMS_NAME = "lm-vhci-hcd"
MARKER_PATH = Path("/var/lib/pxmx/vhci_capacity.json")
PLATFORM_DIR = Path("/sys/devices/platform")
SYS_MODULE_DIR = Path("/sys/module") / MODULE
SB_EFIVAR = Path("/sys/firmware/efi/efivars/SecureBoot-8be4df61-93ca-11d2-aa0d-00e098032b8c")
EFI_ROOT = Path("/sys/firmware/efi")
SIG_ENFORCE = Path("/sys/module/module/parameters/sig_enforce")
MOK_PUB = Path("/var/lib/dkms/mok.pub")
SOURCE_DIR = Path("/var/lib/pxmx/vhci-build")
DKMS_SRC_DIR = Path("/usr/src")
DKMS_TREE = Path("/var/lib/dkms")
ARTIFACT_ROOT = Path("/var/lib/pxmx/vhci-artifacts")
# Failed reloads are not retried for this long, so a host that rolled back does
# not detach its importers again on every reconcile pass.
BACKOFF_S = 6 * 3600
# The upstream files the DKMS module is built from; everything else comes from
# the in-tree header set that the patched vhci.h includes.
VHCI_SOURCES = ("vhci_hcd.c", "vhci_sysfs.c", "vhci_tx.c", "vhci_rx.c", "vhci.h", "usbip_common.h")
MAKEFILE = (
    "obj-m += vhci-hcd.o\n"
    "vhci-hcd-y := vhci_hcd.o vhci_sysfs.o vhci_tx.o vhci_rx.o\n"
)


def _run(argv, timeout=120, cwd=None):
    """Run a host command without raising; callers judge the return code."""
    try:
        return subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        result = subprocess.CompletedProcess(argv, 127, "", str(exc))
        # A timeout kills only the direct child; the build guard must not trust what is left.
        result.timed_out = isinstance(exc, subprocess.TimeoutExpired)
        # not_executed is True only when the OS could not start the program at all. A program
        # that ran and itself exited 127 carries no such flag, so 127 alone proves nothing.
        result.not_executed = isinstance(exc, OSError)
        return result


def _tail(result) -> str:
    """Return the last useful line of a command's output for a status reason."""
    text = (result.stderr or result.stdout or "").strip()
    return text[-300:] if text else f"exit {result.returncode}"


def _read(path):
    """Return a stripped text file, or None when it cannot be read."""
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _kernel() -> str:
    """Return the running kernel release (the value a DKMS build must match)."""
    return os.uname().release


# Two host-wide lock files next to the marker. They are created once and never
# unlinked, so every process locks the same inode. Lock order is always build
# lock first, then marker lock; the marker lock is held only for short reads and
# writes, so the importer never waits behind a long build.
BUILD_LOCK_NAME = "vhci_capacity.build.lock"
MARKER_LOCK_NAME = "vhci_capacity.marker.lock"
# How long the install CLI waits for a running build before reporting it busy.
CLI_BUILD_WAIT_S = 5.0
# A marker lock is only held for a few milliseconds, so a short wait is generous.
MARKER_LOCK_WAIT_S = 5.0


def _lock_path(name: str) -> Path:
    """Return a lock file beside the marker; computed per call so tests can redirect it."""
    return MARKER_PATH.parent / name


def _flock(path: Path, timeout: float):
    """Take an exclusive flock on ``path``; return its fd, or None when still busy after ``timeout``.

    Raises OSError when the lock file cannot be opened or locked, so callers can fail
    closed. The fd is close-on-exec so a child process never inherits the lock.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0), 0o644)
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.05)
        except OSError:
            os.close(fd)
            raise


def _release_lock(fd) -> None:
    """Release a flock taken by _flock and close its fd; the lock file itself stays."""
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError as exc:
        logger.warning("cannot unlock VHCI capacity lock: %s", exc)
    finally:
        os.close(fd)


def _new_build_id() -> str:
    """Return a unique identity for one build or install record."""
    return uuid.uuid4().hex


def _read_marker() -> tuple:
    """Return (state, record) for the capacity record: "absent", "ok" or "bad".

    "bad" covers unreadable, malformed and non-object content. A bad record is never
    read as a fresh, empty one, so corruption cannot authorise a build or a load.
    """
    try:
        text = MARKER_PATH.read_text()
    except FileNotFoundError:
        return "absent", {}
    except (OSError, UnicodeError):
        return "bad", {}
    try:
        value = json.loads(text)
    except ValueError:
        return "bad", {}
    return ("ok", value) if isinstance(value, dict) else ("bad", {})


def load_marker() -> dict:
    """Load the persisted capacity record; a missing or bad file reads as an empty record.

    Decisions that must tell "absent" from "corrupt" use _read_marker instead.
    """
    return _read_marker()[1]


def _identity(marker: dict) -> tuple:
    """Return the build identity a runtime write must still match before it lands."""
    return (marker.get("build_id"), marker.get("status"), marker.get("kernel"),
            marker.get("artifact_sha256"))


def _legacy_initial_report(marker: dict) -> bool:
    """Recognize only status-only reports emitted by the released first-install path."""
    # Reject records carrying anything beyond a complete runtime-only report.
    if set(marker) != {"runtime_status", "runtime_reason", "runtime_checked_at"}:
        return False
    stamp, status, reason = (marker["runtime_checked_at"], marker["runtime_status"],
                             marker["runtime_reason"])
    if (isinstance(stamp, bool) or not isinstance(stamp, (int, float))
            or (isinstance(stamp, float) and not math.isfinite(stamp))):
        return False
    if not isinstance(reason, str):
        return False
    # The old agent wrote these for both missing and empty records; their origins are indistinguishable.
    default = "in-tree vhci_hcd in use: no verified build; install_agent.sh has not succeeded"
    if status == "unsupported":
        return reason == default
    if status != "degraded":
        return False
    return bool(re.fullmatch(
        r"loaded vhci_hcd is not the verified build for \S+ \(srcversion [^)]*, in-tree [^)]*\) "
        r"and was left in place \(not force-unloaded\); " + re.escape(default), reason)
        or re.fullmatch(r"in-tree vhci_hcd in use: .+; the VHCI build unit is not provably idle", reason))


def _sync_path(path) -> None:
    """Flush a file or directory to stable storage by path; raise OSError on failure.

    fsync on a read-only descriptor flushes the inode. This is the one durability seam:
    every step that must reach disk before the next goes through it.
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_state_dirs() -> None:
    """Make the state directory and its parent durable before a fence is trusted.

    A directory that mkdir just created is a new entry in its parent, so both are synced
    whether this call or an earlier installer created them.
    """
    MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    _sync_path(MARKER_PATH.parent)
    _sync_path(MARKER_PATH.parent.parent)


def _write_marker_file(data: dict) -> bool:
    """Durably replace the marker with ``data``; a failure is logged, never raised.

    Order: write a unique temp file, set its mode, sync it, rename it over the marker,
    then sync the directory so the new name is durable. A failure after the rename also
    returns False: the visible record may be the new one, so callers keep any fence and
    neither launch nor report success.
    """
    text = json.dumps(data, sort_keys=True) + "\n"
    temporary = None
    try:
        # A unique temp file per write, so two writers never share an intermediate path.
        MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(prefix=MARKER_PATH.name + ".", suffix=".tmp",
                                             dir=MARKER_PATH.parent)
        with os.fdopen(handle, "w") as stream:
            stream.write(text)
            stream.flush()
        os.chmod(temporary, 0o644)  # the mode is set before the file is synced
        _sync_path(temporary)
        os.replace(temporary, MARKER_PATH)
    except OSError as exc:
        logger.warning("cannot persist VHCI capacity record %s: %s", MARKER_PATH, exc)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError as cleanup:
                logger.warning("cannot remove temporary VHCI record %s: %s", temporary, cleanup)
        return False
    try:
        _sync_path(MARKER_PATH.parent)  # the rename is durable only once its directory is synced
    except OSError as exc:
        logger.warning("VHCI capacity record %s written but its directory sync failed: %s; "
                       "the record is not confirmed", MARKER_PATH, exc)
        return False
    return True


def save_marker(data: dict) -> bool:
    """Persist the capacity record under the short marker lock; a failure is logged, not raised.

    The record is status only, so a write failure must not stop the importer loop.
    The runtime then reports the record as missing, which is the loud, safe result.
    """
    try:
        fd = _flock(_lock_path(MARKER_LOCK_NAME), MARKER_LOCK_WAIT_S)
    except OSError as exc:
        logger.warning("cannot lock VHCI capacity record: %s; not written", exc)
        return False
    if fd is None:
        logger.warning("VHCI capacity record lock busy; not written")
        return False
    try:
        return _write_marker_file(data)
    finally:
        _release_lock(fd)


def _update_marker(snapshot: dict, updates: dict, initial_kernel: str | None = None) -> bool:
    """Compare-and-set runtime fields; return False and write nothing if the build changed.

    ``snapshot`` is the record the caller read. A newer install or build has a different
    identity, so a stale report or repair result cannot replace it. ``None`` in
    ``updates`` removes that field. An initial kernel records a retryable refusal for
    an absent marker or a recognized legacy report, never an arbitrary incomplete record.
    """
    try:
        fd = _flock(_lock_path(MARKER_LOCK_NAME), MARKER_LOCK_WAIT_S)
    except OSError as exc:
        logger.warning("cannot lock VHCI capacity record: %s; runtime status not written", exc)
        return False
    if fd is None:
        logger.warning("VHCI capacity record lock busy; runtime status not written")
        return False
    try:
        state, current = _read_marker()
        # A status write never lands over a fence or a corrupt record: both need an operator.
        if state == "bad" or _read_fence()[0] != "absent":
            logger.warning("VHCI runtime status not written: the build record is fenced or unreadable")
            return False
        # Runtime reports must not replace a newer build's result.
        if _identity(current) != _identity(snapshot):
            logger.info("VHCI runtime result dropped: the build record changed since it was read")
            return False
        if state == "absent" and initial_kernel is None:
            logger.warning("VHCI runtime status not written: no build record exists")
            return False
        if state == "ok" and not any(k in current for k in ("status", "kernel", "build_id")):
            if initial_kernel is None or not _legacy_initial_report(current):
                logger.warning("VHCI runtime status not written: incomplete build record")
                return False
        if initial_kernel is not None and (state == "absent" or _legacy_initial_report(current)):
            current.update({"status": "unsupported", "kernel": initial_kernel,
                            "checked_at": time.time(), "build_id": _new_build_id(),
                            "reason": "VHCI build not possible: build unit status unknown"})
        for name, value in updates.items():
            if value is None:
                current.pop(name, None)
            else:
                current[name] = value
        return _write_marker_file(current)
    finally:
        _release_lock(fd)


# ── Build lifecycle: a dedicated systemd unit runs every DKMS transaction ─────
# The agent and the installer only SCHEDULE a build; they never run it. The
# transaction runs in one fixed-name transient unit, so it lives outside
# lm-pxmx-agent's cgroup and survives an agent or installer restart.
#   * ExitType=cgroup keeps the unit active until EVERY process in its cgroup has
#     exited, even after the worker itself died (needs systemd >= 250, and cannot
#     be combined with Type=oneshot, so Type=exec is used).
#   * KillMode=control-group and RuntimeMaxSec bound a hung build.
#   * The marker carries an unguessable token and a durable ``queued`` claim written
#     BEFORE the launch, then ``building``, then a terminal state. A queued/building
#     record whose unit is not running is a FENCE: it is never read as success and
#     never retried automatically; an operator must review it (see docs/pxmx.md).
BUILD_UNIT = "lm-vhci-build.service"
SCHEDULE_LOCK_NAME = "vhci_capacity.schedule.lock"
SCHEDULE_LOCK_WAIT_S = 30.0  # the installer may wait for a concurrent scheduler
IMPORTER_SCHEDULE_WAIT_S = 2.0  # the importer loop must not wait long
LAUNCH_TIMEOUT_S = 30
WORKER_LOCK_WAIT_S = 900.0  # a reload in progress holds the build lock only briefly
# Backstop for a stuck build (sum of the per-command timeouts is about 2.5 hours).
BUILD_RUNTIME_MAX_S = 3 * 3600
SYSTEMD_MIN_VERSION = 250  # first release with ExitType=cgroup
CGROUP_ROOT = Path("/sys/fs/cgroup")
PROC_SELF_CGROUP = Path("/proc/self/cgroup")
QUIET_GRACE_S = 10.0  # how long a finished command's stragglers may take to exit
FENCE_STATUSES = ("queued", "building")
# Commands that change no build state; every other command is a mutating build command.
READ_ONLY_COMMANDS = ("modinfo", "dpkg", "dpkg-query", "apt-cache", "mokutil")
RECOVERY_HINT = ("operator maintenance required: automatic VHCI builds are stopped (fail closed). "
                 "Do not retry, reload or change any lm-vhci-hcd DKMS state until an operator has "
                 "confirmed the build unit and its cgroup are fully stopped and has reviewed the "
                 "partial build; nothing is retried or cleaned up automatically")


class BuildFenceError(RuntimeError):
    """The build's process state cannot be proven finished; keep the fence, undo nothing."""


def _raise(exc: OSError) -> None:
    """Re-raise a directory-walk error so an unreadable cgroup is never read as empty."""
    raise exc


def _cgroup_pids(directory: Path):
    """Return every pid in a cgroup v2 directory and all its descendants, or None if unprovable.

    Any read error, a missing cgroup.procs or a non-numeric entry gives None, so the
    caller fails closed. Nested groups are included: a child may create sub-cgroups.
    """
    pids = set()
    if not Path(directory).is_dir():
        return None  # a missing or unreadable root is unproven, never "empty"
    try:
        # Every visited group, nested ones included, must have a readable cgroup.procs; a
        # subtree that cannot be read is unproven, never empty.
        for current, _dirs, _files in os.walk(directory, onerror=_raise):
            pids.update(int(item) for item in (Path(current) / "cgroup.procs").read_text().split())
    except (OSError, ValueError):
        return None
    return pids


def _show_unit(run, *names):
    """Return the requested ``systemctl show`` properties of the build unit, or None if unavailable."""
    argv = ["systemctl", "show", BUILD_UNIT]
    for name in names:
        argv += ["-p", name]
    result = run(argv, timeout=15)
    if result.returncode:
        return None
    props = dict(line.split("=", 1) for line in (result.stdout or "").splitlines() if "=" in line)
    return props if all(name in props for name in names) else None


def _unit_state(run):
    """Return (state, detail) for the build unit: "inactive", "busy" or "unknown".

    Only inactive allows a new build. Anything not provably idle, including a systemctl
    failure or a leftover process in the unit's cgroup after the unit went inactive, is
    busy or unknown: nothing mutates, reloads or resolves a possibly half-built module.
    """
    props = _show_unit(run, "LoadState", "ActiveState", "SubState", "ControlGroup")
    if props is None:
        return "unknown", "systemctl cannot report the build unit status"
    active = props["ActiveState"]
    if active in ("active", "activating", "deactivating", "reloading", "refreshing", "maintenance"):
        return "busy", f"build unit is {active} ({props['SubState']})"
    if active not in ("inactive", "failed"):
        return "unknown", f"build unit has unrecognised state '{active}'"
    group = props["ControlGroup"]
    if group:
        # systemd still names a cgroup: it must be provably empty. A missing or unreadable
        # directory is unknown, never inactive.
        pids = _cgroup_pids(CGROUP_ROOT / group.lstrip("/"))
        if pids is None:
            return "unknown", "cannot read the build unit's cgroup"
        if pids:
            return "busy", "build unit is inactive but its cgroup still has processes"
    return "inactive", f"build unit is {active}"


def _systemd_problem(run):
    """Return why this host cannot run the supervised build unit, or None when it can."""
    result = run(["systemctl", "--version"], timeout=15)
    found = re.match(r"systemd (\d+)", result.stdout or "") if not result.returncode else None
    if not found:
        return "cannot determine the systemd version"
    if int(found.group(1)) < SYSTEMD_MIN_VERSION:
        return (f"systemd {found.group(1)} is older than {SYSTEMD_MIN_VERSION}, which "
                "ExitType=cgroup needs; the build is not run in-process instead")
    if not (CGROUP_ROOT / "cgroup.controllers").exists():
        return "the unified cgroup v2 hierarchy is not mounted"
    return None


def _launch_argv(token: str) -> list:
    """Return the systemd-run command that starts the worker as the fixed transient unit."""
    return ["systemd-run", f"--unit={BUILD_UNIT}", "--collect", "--quiet", "--no-ask-password",
            "--description=LM VHCI DKMS build",
            "-p", "Type=exec", "-p", "ExitType=cgroup", "-p", "KillMode=control-group",
            "-p", f"RuntimeMaxSec={BUILD_RUNTIME_MAX_S}", "-p", "SendSIGKILL=yes",
            sys.executable, str(Path(__file__).resolve()), "build", "--token", token]


def _cas_token(token, statuses, updates=None, replace=None) -> bool:
    """Write the marker only if it still carries this build token in one of ``statuses``.

    ``updates`` merges fields (None removes one); ``replace`` swaps the whole record.
    Returns False and writes nothing when a newer record or another token is present.
    """
    try:
        fd = _flock(_lock_path(MARKER_LOCK_NAME), MARKER_LOCK_WAIT_S)
    except OSError as exc:
        logger.warning("cannot lock VHCI capacity record: %s; build state not written", exc)
        return False
    if fd is None:
        logger.warning("VHCI capacity record lock busy; build state not written")
        return False
    try:
        current = load_marker()
        # Only the worker holding this claim may change its lifecycle state.
        if current.get("build_token") != token or current.get("status") not in statuses:
            return False
        data = dict(replace) if replace is not None else dict(current)
        for name, value in (updates or {}).items():
            if value is None:
                data.pop(name, None)
            else:
                data[name] = value
        return _write_marker_file(data)
    finally:
        _release_lock(fd)


def _finish_claim(token, record: dict, statuses) -> None:
    """Write a terminal record for this claim, then retire its fence; raise BuildFenceError.

    Order is the safety argument. First the terminal record is written and synced while the
    fence still stands. A failure there keeps the fence. Only then is the matching fence
    unlinked and its directory synced. If the unlink fails the fence stays authoritative.
    If only the directory sync fails, the terminal record is already durable; a fence that
    reappears after a crash keeps the host fail-closed, which is never a false success.
    """
    if not _fence_matches(token):
        raise BuildFenceError("the build fence does not match this claim; result not recorded")
    if not _cas_token(token, statuses, replace=record):
        raise BuildFenceError("the build record changed or could not be written durably; "
                              "result not recorded, the fence is kept")
    path = _fence_path()
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass  # already gone; the directory sync below still makes the removal durable
    except OSError as exc:
        raise BuildFenceError(f"the terminal record is durable but the build fence could not be "
                              f"removed ({exc}); the fence stays authoritative") from exc
    try:
        _sync_path(path.parent)
    except OSError as exc:
        raise BuildFenceError(f"the terminal record is durable and the fence is removed, but its "
                              f"directory sync failed ({exc}); a fence may reappear after a crash "
                              "and stays fail-closed") from exc


def _note_fence(token, reason: str) -> None:
    """Persist an operator-maintenance reason on the queued/building record, keeping the fence."""
    updates = {"fence_reason": reason, "runtime_status": "degraded",
               "runtime_reason": f"{reason}; {RECOVERY_HINT}", "runtime_checked_at": time.time()}
    if not _cas_token(token, FENCE_STATUSES, updates):
        logger.warning("VHCI fence reason not recorded (record changed): %s", reason)


def _persist_fence(marker: dict, why: str, run) -> None:
    """Record the operator-maintenance reason for an idle-unit fence seen by reconciliation.

    Under the schedule lock (so a scheduler between its claim and launch is never mislabelled)
    and only after the unit is re-proven idle and the record is still the same unfinished claim.
    The CAS uses the record's own token, a legacy tokenless one included; the fence is kept.
    """
    if marker.get("fence_reason"):
        return
    try:
        lock = _flock(_lock_path(SCHEDULE_LOCK_NAME), 0)
    except OSError as exc:
        logger.warning("cannot take the VHCI schedule lock to record a fence: %s", exc)
        return
    if lock is None:
        return  # a scheduler is active right now; the next pass records it
    try:
        if _unit_state(run)[0] == "inactive":
            current = load_marker()
            if (current.get("status") in FENCE_STATUSES
                    and current.get("build_token") == marker.get("build_token")):
                _note_fence(current.get("build_token"), why)
    finally:
        _release_lock(lock)


FENCE_NAME = "vhci_capacity.fence.json"  # fixed name, beside the marker; authoritative over it


def _fence_path() -> Path:
    """Return the fence file path; computed per call so tests can redirect the state dir."""
    return MARKER_PATH.parent / FENCE_NAME


def _read_fence() -> tuple:
    """Return (state, record) for the fence: "absent", "ok", or "bad" (fail closed).

    A fence is "ok" only when it is a JSON object naming a token, kernel and build_id.
    Any other read result, including an unreadable path, is "bad" and blocks the build.
    """
    try:
        text = _fence_path().read_text()
    except FileNotFoundError:
        return "absent", {}
    except (OSError, UnicodeError):
        return "bad", {}
    try:
        value = json.loads(text)
    except ValueError:
        return "bad", {}
    if not isinstance(value, dict) or not all(
            isinstance(value.get(key), str) and value.get(key) for key in ("token", "kernel", "build_id")):
        return "bad", {}
    return "ok", value


def _block_reason():
    """Return why scheduling and loading must not trust the build state, or None when they may.

    A fence blocks even when it is well formed and matches the visible record: a fence is
    authoritative, and a surviving fence is operator maintenance, never recovered here.
    A corrupt record blocks for the same reason, since it cannot prove the build state.
    """
    state, _ = _read_fence()
    if state == "ok":
        return "a VHCI build fence is present"
    if state == "bad":
        return "the VHCI build fence is unreadable or malformed"
    if _read_marker()[0] == "bad":
        return "the VHCI capacity record is unreadable or malformed"
    return None


def _create_fence(record: dict) -> None:
    """Create the fence exclusively and make it durable (file, then its directory).

    O_EXCL never replaces an existing fence. Any OSError is raised and the caller must not
    launch; whatever was written stays as conservative evidence.
    """
    path = _fence_path()
    text = json.dumps(record, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o644)
    with os.fdopen(fd, "w") as stream:
        stream.write(text)
        stream.flush()
    _sync_path(path)
    _sync_path(path.parent)


def _fence_matches(token: str) -> bool:
    """Return True when the fence file is well formed and carries this token."""
    state, fence = _read_fence()
    return state == "ok" and fence.get("token") == token


def _record_unsupported(kernel: str, problem: str, initial_only: bool = False,
                        first_attempt: bool = False) -> None:
    """Persist an explicit unsupported record when no build could be queued on this host.

    Compare-and-set on the record read first: a concurrent claim, a fence or a verified
    install is never overwritten, and neither is a corrupt record. The kernel and checked_at
    let _needs_build retry after the normal backoff, once systemd or cgroup v2 support
    appears. ``initial_only`` writes only over a marker that names no kernel and no status
    (a first install, possibly with runtime fields), so an existing build record is never
    replaced by it. ``first_attempt`` additionally requires an absent marker or a known
    legacy report at the moment of the write.
    """
    if _block_reason() is not None:
        return
    snapshot = load_marker()
    if snapshot.get("status") in FENCE_STATUSES or snapshot.get("status") == "installed":
        return
    if initial_only and (snapshot.get("kernel") or snapshot.get("status")):
        return
    record = {"status": "unsupported", "kernel": kernel, "checked_at": time.time(),
              "build_id": _new_build_id(), "reason": f"VHCI build not possible on this host: {problem}"}
    try:
        fd = _flock(_lock_path(MARKER_LOCK_NAME), MARKER_LOCK_WAIT_S)
    except OSError as exc:
        logger.warning("cannot lock VHCI capacity record: %s; unsupported status not written", exc)
        return
    if fd is None:
        logger.warning("VHCI capacity record lock busy; unsupported status not written")
        return
    try:
        # Preserve a claim or install that arrived while this refusal was being prepared.
        state, current = _read_marker()
        eligible = state == "absent" or (state == "ok" and _legacy_initial_report(current))
        if (_block_reason() is None and _identity(current) == _identity(snapshot)
                and (not first_attempt or eligible)):
            _write_marker_file(record)
    finally:
        _release_lock(fd)


def schedule_build(kernel: str, run=_run, reason: str = "", fields: dict | None = None,
                   lock_wait: float = SCHEDULE_LOCK_WAIT_S, initial: bool = False) -> dict:
    """Queue one supervised build; return {"status", "reason"} and never run DKMS here.

    status is one of queued, busy, unknown, fenced, unavailable. Independent schedulers
    (installer, importer, another process) serialise on the schedule lock and on the
    fixed unit name. Nothing is launched while the unit is not provably idle or while a
    queued/building record has no running unit.
    """
    try:
        lock = _flock(_lock_path(SCHEDULE_LOCK_NAME), lock_wait)
    except OSError as exc:
        return {"status": "unavailable", "reason": f"cannot take the VHCI schedule lock: {exc}"}
    if lock is None:
        return {"status": "busy", "reason": "another process is scheduling the VHCI build"}
    try:
        return _schedule_locked(kernel, run, reason, fields or {}, initial)
    finally:
        _release_lock(lock)


def _schedule_locked(kernel: str, run, reason: str, fields: dict, initial: bool = False) -> dict:
    """Claim the marker durably, then launch the unit; runs under the schedule lock."""
    # Step 1: systemd must support the supervised unit, else fail closed (no in-process build).
    problem = _systemd_problem(run)
    if problem:
        _record_unsupported(kernel, problem, first_attempt=initial)
        return {"status": "unavailable", "reason": problem}
    # Step 2: the unit must be provably idle.
    state, detail = _unit_state(run)
    if state != "inactive":
        if state == "unknown":
            # A first install with an unknown unit must leave a retryable record: with no kernel
            # on file _needs_build never fires, so the host would never retry. No claim, no launch.
            _record_unsupported(kernel, f"build unit status unknown ({detail})",
                                initial_only=True, first_attempt=initial)
        return {"status": state, "reason": f"{detail}; no second build is started"}
    # Step 3: a fence, a corrupt record, or an unfinished claim with an idle unit blocks the build.
    # The legacy claim (no fence file) still fails closed on its own status.
    marker = load_marker()
    block = _block_reason()
    if block is not None or marker.get("status") in FENCE_STATUSES:
        why = block or ("an earlier VHCI build was queued or started but never recorded a result "
                        f"(launch or worker died); {detail}")
        if marker.get("status") in FENCE_STATUSES:
            _note_fence(marker.get("build_token"), why)
        return {"status": "fenced", "reason": f"{why}; {RECOVERY_HINT}"}
    # Step 4: make the state directory durable, then write the claim (synced before and after
    # its rename) and only then the fence. Any failure here means no launch.
    try:
        _sync_state_dirs()
    except OSError as exc:
        return {"status": "unavailable", "reason": f"the VHCI state directory could not be made durable; nothing started: {exc}"}
    token = secrets.token_hex(16)
    claim = {"status": "queued", "kernel": kernel, "checked_at": time.time(),
             "build_id": _new_build_id(), "build_token": token,
             "reason": f"verified module build for {kernel} queued in {BUILD_UNIT}"}
    claim.update(fields)
    if initial:
        # Recheck the complete first-attempt record and fence under the same lock as the write.
        try:
            fd = _flock(_lock_path(MARKER_LOCK_NAME), MARKER_LOCK_WAIT_S)
        except OSError as exc:
            return {"status": "unavailable", "reason": f"cannot lock the build record: {exc}"}
        if fd is None:
            return {"status": "busy", "reason": "the build record lock is busy"}
        try:
            state, current = _read_marker()
            if (_read_fence()[0] != "absent" or
                    not (state == "absent" or (state == "ok" and _legacy_initial_report(current)))):
                return {"status": "busy", "reason": "the initial build record changed; nothing started"}
            if state == "ok":
                logger.warning("recovering a legacy VHCI runtime-only first-install report")
            if not _write_marker_file(claim):
                return {"status": "unavailable", "reason": "the build claim could not be recorded; nothing started"}
        finally:
            _release_lock(fd)
    elif not save_marker(claim):
        return {"status": "unavailable", "reason": "the build claim could not be recorded; nothing started"}
    try:
        _create_fence({"token": token, "kernel": kernel, "build_id": claim["build_id"], "unit": BUILD_UNIT})
    except OSError as exc:
        return {"status": "unavailable",
                "reason": f"the build fence could not be made durable; nothing started (the queued claim stays as evidence): {exc}"}
    # Step 5: launch. Only an OSError executing systemd-run (explicit metadata, never an exit
    # code 127 that the program itself may have returned) releases the claim; else unknown.
    launched = run(_launch_argv(token), timeout=LAUNCH_TIMEOUT_S)
    if launched.returncode == 0:
        return {"status": "queued", "reason": f"{reason}; queued in {BUILD_UNIT}"}
    if getattr(launched, "not_executed", False) is True and not getattr(launched, "timed_out", False):
        release = {"status": "unsupported", "kernel": kernel, "checked_at": time.time(),
                   "build_id": _new_build_id(),
                   "reason": f"systemd-run could not be executed; no build started: {_tail(launched)}"}
        try:
            _finish_claim(token, release, ("queued",))
        except BuildFenceError as exc:
            return {"status": "unavailable", "reason": f"{release['reason']}; the claim stays fenced: {exc}"}
        return {"status": "unavailable", "reason": release["reason"]}
    why = f"launch status unknown ({_tail(launched)}); the build may or may not be running"
    _note_fence(token, why)
    return {"status": "unknown", "reason": f"{why}; {RECOVERY_HINT}"}


def _own_cgroup():
    """Return this process's cgroup v2 directory when it is the build unit's, else None."""
    lines = (_read(PROC_SELF_CGROUP) or "").splitlines()
    if len(lines) != 1 or not lines[0].startswith("0::"):
        return None
    path = lines[0][3:]
    return CGROUP_ROOT / path.lstrip("/") if Path(path).name == BUILD_UNIT else None


def _only_worker_in_cgroup() -> bool:
    """Prove the unit's whole cgroup tree holds only this worker, waiting briefly for stragglers.

    Unprovable (cgroup unreadable, not our unit) counts as not proven. A process group
    kill is never used as evidence: a child may setsid, but it cannot leave the cgroup.
    """
    deadline = time.monotonic() + QUIET_GRACE_S
    while True:
        directory = _own_cgroup()
        pids = _cgroup_pids(directory) if directory is not None else None
        if pids == {os.getpid()}:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


class BuildRunner:
    """Command runner for the worker: every mutating command is followed by a cgroup proof.

    ``_install_locked`` accepts only this type, so no build step can bypass the proof.
    A timeout or an unprovable cgroup raises BuildFenceError before any undo or terminal
    write; the marker keeps its queued/building fence.
    """

    def __init__(self, base, token, proof=_only_worker_in_cgroup):
        """Wrap ``base`` (the raw runner) for the build identified by ``token``."""
        self.base, self.token, self.proof = base, token, proof

    def __call__(self, argv, timeout=120, cwd=None):
        """Run one command; for a mutating one, prove no descendants remain before returning."""
        try:
            result = self.base(argv, timeout=timeout, cwd=cwd)
        except OSError as exc:
            raise BuildFenceError(f"{argv[0]} runner failed; completion is unproven: {exc}") from exc
        if getattr(result, "timed_out", False):
            raise BuildFenceError(f"{argv[0]} timed out; processes it started may still be running")
        if argv[0] not in READ_ONLY_COMMANDS:
            self.assert_quiet()
        return result

    def assert_quiet(self) -> None:
        """Raise BuildFenceError unless the unit's cgroup holds only the worker."""
        if not self.proof():
            raise BuildFenceError("cannot prove the build unit's cgroup holds only the worker")

    def finish(self, record: dict, statuses=("building",)) -> None:
        """Write a terminal record for this token, only after the cgroup is proven quiet."""
        self.assert_quiet()
        _finish_claim(self.token, record, statuses)


def _unit_property_problem(run):
    """Return why this unit was not started with the required supervision, or None."""
    props = _show_unit(run, "Type", "ExitType", "KillMode", "RuntimeMaxUSec")
    if props is None:
        return "cannot read the build unit's properties"
    if (props["Type"], props["ExitType"], props["KillMode"]) != ("exec", "cgroup", "control-group"):
        return (f"build unit is not supervised as required (Type={props['Type']}, "
                f"ExitType={props['ExitType']}, KillMode={props['KillMode']})")
    if props["RuntimeMaxUSec"] in ("", "0", "infinity"):
        return "build unit has no RuntimeMaxSec bound"
    return None


def _abort_unstarted(runner: BuildRunner, kernel: str, reason: str) -> int:
    """Record that the worker could not begin (nothing was mutated) and exit nonzero."""
    record = {"status": "unsupported", "kernel": kernel, "checked_at": time.time(),
              "build_id": _new_build_id(), "reason": reason}
    try:
        runner.finish(record, statuses=("queued",))
    except BuildFenceError as exc:
        _note_fence(runner.token, f"{reason}; {exc}")
    print(f"vhci_capacity: unsupported: {reason}")
    return 3


def _worker_claim_refusal(token: str):
    """Return why this worker must not run, or None when the fence and the queued claim agree.

    Reads only. Requires an intact fence for this token, an intact record still queued under
    the same token, and matching build_id and kernel between the two. Anything else is a
    refusal that leaves the fence exactly as it is.
    """
    state, fence = _read_fence()
    if state != "ok":
        return "the build fence is missing, unreadable or malformed"
    state, marker = _read_marker()
    if state != "ok":
        return "the capacity record is unreadable or malformed"
    if marker.get("status") != "queued" or marker.get("build_token") != token:
        return "the queued claim is not this build (stale or superseded token)"
    if (fence.get("token") != token or fence.get("kernel") != marker.get("kernel")
            or fence.get("build_id") != marker.get("build_id")):
        return "the build fence does not match the queued claim"
    return None


def build_worker(token: str, run=_run) -> int:
    """Run the DKMS transaction; valid only as the process of the build unit.

    Refuses to run anywhere else (including an agent thread or the installer). Takes the
    host build lock, moves queued to building under the same token, runs the install flow
    and exits. Any fence error leaves the record queued/building with a reason.
    """
    if not token or _own_cgroup() is None:
        print("vhci_capacity: build refused: it runs only inside its systemd unit", file=sys.stderr)
        return 2
    # The fence and the queued claim must agree before anything is written or mutated.
    refusal = _worker_claim_refusal(token)
    if refusal is not None:
        print(f"vhci_capacity: build refused: {refusal}; the fence is left as it is", file=sys.stderr)
        return 2
    runner = BuildRunner(run, token)
    kernel = _kernel()
    try:
        lock = _flock(_lock_path(BUILD_LOCK_NAME), WORKER_LOCK_WAIT_S)
    except OSError as exc:
        return _abort_unstarted(runner, kernel, f"cannot take the VHCI build lock: {exc}")
    if lock is None:
        return _abort_unstarted(runner, kernel, "the VHCI build lock stayed busy; build not started")
    try:
        problem = _unit_property_problem(run)
        if problem:
            return _abort_unstarted(runner, kernel, problem)
        building = {"status": "building", "checked_at": time.time(),
                    "reason": f"building the verified module for {kernel}"}
        # The building transition is synced before any DKMS command; if it is not durable, stop.
        if not _cas_token(token, ("queued",), building):
            print("vhci_capacity: build not started: the building record could not be made durable; "
                  "the fence is kept", file=sys.stderr)
            return 3
        try:
            record = _install_locked(runner)
        except BuildFenceError as exc:
            _note_fence(token, f"build children could not be proven finished: {exc}")
            return 3
        except Exception as exc:  # DKMS state is unknown after a crash: keep the fence
            _note_fence(token, f"build worker crashed; DKMS state unknown: {exc}")
            return 3
        # The terminal record is already saved; the exit code must not call a refusal a success.
        return 0 if record.get("status") == "installed" else 1
    finally:
        _release_lock(lock)


def count_runtime_capacity() -> dict:
    """Count live VHCI controllers and per-controller HS/SS ports from sysfs.

    Upstream vhci_sysfs.c attaches every controller's status file to the first
    controller directory: ``vhci_hcd.0/status`` for controller 0 and
    ``vhci_hcd.0/status.<index>`` for the others. Controllers are counted from the
    ``vhci_hcd.<index>`` directories. A missing or unreadable status file is an
    error, never a count of zero.
    """
    # Count the controller directories and take their indices in order.
    indices = []
    for path in PLATFORM_DIR.glob("vhci_hcd.*"):
        suffix = path.name[len("vhci_hcd."):]
        if path.is_dir() and suffix.isdigit():
            indices.append(int(suffix))
    indices.sort()
    result = {"controllers": len(indices), "hs": [], "ss": []}
    shared = PLATFORM_DIR / "vhci_hcd.0"
    for index in indices:
        # Controller 0 uses "status"; the others use "status.<index>" in the same directory.
        name = "status" if index == 0 else f"status.{index}"
        try:
            lines = (shared / name).read_text().splitlines()
        except OSError as exc:
            return {"controllers": len(indices), "error": str(exc)}
        # Each status line starts with the hub speed, "hs" or "ss".
        counts = {"hs": 0, "ss": 0}
        for line in lines:
            first = line.split()[:1]
            if first and first[0] in counts:
                counts[first[0]] += 1
        result["hs"].append(counts["hs"])
        result["ss"].append(counts["ss"])
    return result


def verify_capacity(capacity: dict):
    """Return None when the live tree shows the full target, else the reason."""
    if capacity.get("error"):
        return f"cannot read vhci sysfs: {capacity['error']}"
    if capacity["controllers"] != TARGET_NR_HCS:
        return (f"{capacity['controllers']} VHCI controllers loaded "
                f"(target {TARGET_NR_HCS})")
    for speed in ("hs", "ss"):
        counts = set(capacity[speed])
        if counts != {TARGET_HC_PORTS}:
            return (f"{speed.upper()} ports per controller {sorted(counts)} "
                    f"(target {TARGET_HC_PORTS})")
    return None


def secure_boot_enabled(path=None, efi_root=None):
    """Return True/False for Secure Boot, or None when EFI state is unknown."""
    path = path or SB_EFIVAR
    efi_root = efi_root or EFI_ROOT
    if not path.exists():
        return None if efi_root.exists() else False
    try:
        data = path.read_bytes()
    except OSError:
        return None
    # EFI variable layout: 4 attribute bytes, then the one-byte value.
    if len(data) < 5 or data[4] not in (0, 1):
        return None
    return data[4] == 1


def signature_enforced(sig_enforce_text, kernel_config_text) -> bool:
    """Return True when the running kernel rejects untrusted module signatures.

    When neither source can be read the answer is True, so an unknown kernel
    configuration is treated as enforced (fail closed).
    """
    if sig_enforce_text is not None and sig_enforce_text.strip() == "Y":
        return True
    if kernel_config_text and re.search(r"^CONFIG_MODULE_SIG_FORCE=y", kernel_config_text, re.M):
        return True
    return sig_enforce_text is None and kernel_config_text is None


def key_trusted(run=_run) -> bool:
    """Return True only when the DKMS signing key is already enrolled in the kernel's trust chain."""
    if not MOK_PUB.exists():
        return False
    result = run(["mokutil", "--test-key", str(MOK_PUB)])
    return result.returncode == 0 and "already enrolled" in (result.stdout + result.stderr)


def _package_field(run, package: str, field: str) -> str:
    """Read one field from a downloaded Debian package, or fail closed."""
    result = run(["dpkg-deb", "-f", package, field])
    if result.returncode or not result.stdout.strip():
        raise ValueError(f"cannot read {field} from the downloaded kernel package")
    return result.stdout.strip()


def _regular_package_member(root: Path, relative: Path) -> Path:
    """Return a regular extracted member only when no path component is a symlink."""
    if relative.is_absolute() or any(part in (".", "..") for part in relative.parts):
        raise ValueError("invalid package member path")
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink in authenticated package member path")
    if not current.is_file():
        raise ValueError(f"authenticated package member {relative} is missing")
    return current


def _kernel_image(kernel: str) -> Path:
    """Return the installed kernel image for this release."""
    return Path("/boot") / f"vmlinuz-{kernel}"


def _attested_package(kernel: str, original: str, work: Path, run):
    """Authenticate the installed kernel package and compare its stock module bytes."""
    # Bind both the running image and rollback module to one installed package.
    if not re.fullmatch(r"[0-9][A-Za-z0-9.+~-]*-pve", kernel):
        raise ValueError("unsupported Proxmox kernel release")
    image = str(_kernel_image(kernel))
    owner = run(["dpkg-query", "-S", image])
    if owner.returncode or ": " not in owner.stdout:
        raise ValueError(f"cannot identify the package owning {image}")
    binary, owned_image = owner.stdout.strip().rsplit(": ", 1)
    if owned_image != image:
        raise ValueError(f"kernel package does not own the exact image {image}")
    allowed = (f"proxmox-kernel-{kernel}", f"proxmox-kernel-{kernel}-signed")
    if binary not in allowed:
        raise ValueError(f"unsupported kernel image package {binary}")
    module_owner = run(["dpkg-query", "-S", original])
    if (module_owner.returncode
            or module_owner.stdout.strip() != f"{binary}: {original}"):
        raise ValueError("the stock VHCI module is not owned by the kernel image package")
    query = run(["dpkg-query", "-W", "-f", "${Version}|${Architecture}|${db:Status-Status}", binary])
    parts = query.stdout.strip().split("|")
    if query.returncode or len(parts) != 3 or parts[2] != "installed":
        raise ValueError("cannot identify the exact installed kernel package")
    version, arch = parts[:2]
    native_arch = run(["dpkg", "--print-architecture"])
    if (native_arch.returncode or native_arch.stdout.strip() != arch
            or not re.fullmatch(r"[A-Za-z0-9.+:~\-]+", version)
            or not re.fullmatch(r"[a-z0-9]+", arch)):
        raise ValueError("invalid or non-native installed kernel package identity")
    # Download the exact installed version through authenticated apt metadata.
    download = work / "package"
    download.mkdir()
    result = run(["apt-get", "-o", "Acquire::AllowInsecureRepositories=false",
                  "-o", "APT::Get::AllowUnauthenticated=false", "download",
                  f"{binary}:{arch}={version}"], timeout=1800, cwd=str(download))
    packages = list(download.glob("*.deb"))
    if result.returncode or len(packages) != 1 or packages[0].is_symlink():
        raise ValueError(f"cannot download the exact authenticated kernel package: {_tail(result)}")
    deb = str(packages[0])
    for field, expected in (("Package", binary), ("Version", version), ("Architecture", arch)):
        if _package_field(run, deb, field) != expected:
            raise ValueError(f"downloaded kernel package {field} does not match the installed package")
    extracted = work / "package-contents"
    result = run(["dpkg-deb", "-x", deb, str(extracted)], timeout=1800)
    if result.returncode:
        raise ValueError(f"cannot extract authenticated kernel package: {_tail(result)}")
    # Compare package bytes before trusting its source provenance.
    relative = Path(original).relative_to("/")
    stock = _regular_package_member(extracted, relative)
    stock_digest = _artifact_digest(str(stock))
    if not stock_digest or stock_digest != _artifact_digest(original):
        raise ValueError("installed stock VHCI module differs from the authenticated package")
    package_image = _regular_package_member(extracted, Path(image).relative_to("/"))
    image_digest = _artifact_digest(str(package_image))
    if not image_digest or image_digest != _artifact_digest(image):
        raise ValueError("installed kernel image differs from the authenticated package")
    source = _regular_package_member(extracted, Path("usr/share/doc") / binary / "SOURCE")
    lines = source.read_text().splitlines()
    if (len(lines) != 2 or lines[0] != "git clone git://git.proxmox.com/git/pve-kernel.git"
            or not re.fullmatch(r"git checkout [0-9a-f]{40}", lines[1])):
        raise ValueError("authenticated kernel package has an unsupported SOURCE record")
    return {"package": binary, "version": version, "architecture": arch,
            "commit": lines[1].removeprefix("git checkout "), "stock": stock,
            "image_sha256": image_digest, "stock_sha256": stock_digest}


def _source_command(run, argv, cwd=None, timeout=300):
    """Run one reconstruction command and reject any failed step."""
    result = run(argv, cwd=str(cwd) if cwd else None, timeout=timeout)
    if result.returncode:
        raise ValueError(f"{argv[0]} source reconstruction failed: {_tail(result)}")
    return result.stdout.strip()


def _git_source(run, args, cwd=None, timeout=300):
    """Run git with isolated configuration while preserving configured network proxies."""
    env = ["env", "-i", "PATH=/usr/bin:/bin", "HOME=/nonexistent", "LC_ALL=C",
           "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null",
           "GIT_TERMINAL_PROMPT=0"]
    for key in ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY"):
        if key in os.environ:
            env.append(f"{key}={os.environ[key]}")
    return _source_command(run, env + ["git"] + args, cwd=cwd, timeout=timeout)


def _fetch_git_commit(run, directory: Path, url: str, commit: str):
    """Fetch exactly one attested commit without evaluating repository configuration."""
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid source commit")
    directory.mkdir()
    _git_source(run, ["init", "-q", str(directory)])
    _git_source(run, ["-C", str(directory), "fetch", "--depth=1", "--no-tags",
                      url, commit], timeout=3600)
    if _git_source(run, ["-C", str(directory), "rev-parse", "FETCH_HEAD"]) != commit:
        raise ValueError("fetched source commit differs from the attested commit")
    _git_source(run, ["-C", str(directory), "checkout", "--detach", "-q", commit], timeout=1800)
    if _git_source(run, ["-C", str(directory), "rev-parse", "HEAD"]) != commit:
        raise ValueError("checked out source commit differs from the attested commit")


def _validate_source_recipe(packaging: Path) -> None:
    """Reject packaging layouts whose source preparation has not been verified."""
    recipe = _regular_package_member(packaging, Path("Makefile")).read_text()
    recipe = re.sub(r"^(KERNEL_MAJ|KERNEL_MIN|KERNEL_PATCHLEVEL|KREL)=.*$",
                    r"\1=<VERSION>", recipe, flags=re.M)
    if hashlib.sha256(recipe.encode()).hexdigest() != "254caa4bb155293492f89feefb7e62cdfb937f7adf8d0c58e7dd3afa7d82d00b":
        raise ValueError("unsupported Proxmox kernel source preparation recipe")
    rules = _regular_package_member(packaging, Path("debian/rules"))
    if _artifact_digest(str(rules)) != "938fa45122c2ab1b71888f79d57e9c62c1ded16f2340d8aca68ff71080333dd7":
        raise ValueError("unsupported Proxmox kernel packaging rules")


def _reconstruct_source(work: Path, attestation: dict, run) -> Path:
    """Rebuild the vendor source tree from the binary package's attested commit."""
    # Follow the attested packaging commit to its exact kernel gitlink.
    packaging = work / "packaging"
    _fetch_git_commit(run, packaging, "https://git.proxmox.com/git/pve-kernel.git",
                      attestation["commit"])
    _validate_source_recipe(packaging)
    gitlink = _git_source(run, ["-C", str(packaging), "ls-tree", "HEAD", "submodules/ubuntu-kernel"])
    match = re.fullmatch(r"160000 commit ([0-9a-f]{40})\tsubmodules/ubuntu-kernel", gitlink)
    if not match:
        raise ValueError("attested packaging commit has no supported kernel gitlink")
    kernel = work / "kernel"
    _fetch_git_commit(run, kernel, "https://git.proxmox.com/git/mirror_ubuntu-kernels.git",
                      match.group(1))
    makefile = _regular_package_member(kernel, Path("Makefile"))
    text = makefile.read_text()
    if len(re.findall(r"^EXTRAVERSION.*$", text, re.M)) != 1:
        raise ValueError("kernel Makefile has an unsupported EXTRAVERSION")
    release = attestation["package"].removeprefix("proxmox-kernel-").removesuffix("-signed")
    extra = release[release.find("-"):]
    makefile.write_text(re.sub(r"^EXTRAVERSION.*$", f"EXTRAVERSION={extra}", text, flags=re.M))
    for name in ("debian", "debian.master"):
        path = kernel / name
        if path.is_symlink() or not path.is_dir():
            raise ValueError(f"unsupported kernel source directory {name}")
        shutil.rmtree(path)
    patch_dir = packaging / "patches" / "kernel"
    if patch_dir.is_symlink() or not patch_dir.is_dir() or patch_dir.parent.is_symlink():
        raise ValueError("unsupported vendor patch directory")
    patches = sorted(patch_dir.glob("*.patch"))
    if not patches or any(p.is_symlink() or not p.is_file() for p in patches):
        raise ValueError("vendor patch series is empty or contains an unsafe patch")
    # Replay the vendor's complete ordered patch series.
    for patch in patches:
        _source_command(run, ["patch", "--batch", "-p1", "--input", str(patch)],
                        cwd=kernel, timeout=300)
    for name in VHCI_SOURCES:
        _regular_package_member(kernel, Path("drivers/usb/usbip") / name)
    return kernel / "drivers/usb/usbip"


def patch_header(text: str) -> str:
    """Return vhci.h with the two compile-time limits pinned to the target.

    Upstream defines each macro as a ``CONFIG_USBIP_<name>`` override with a
    numeric default inside ``#ifdef/#else/#endif``. The whole block is replaced by
    one literal ``#define`` so the kernel config cannot override the target. A
    plain numeric ``#define`` is accepted too. Raises ValueError unless each macro
    has exactly one definition in one of those two shapes, so an unexpected
    layout fails the build instead of producing a half-patched module.
    """
    for name, value in (("VHCI_HC_PORTS", TARGET_HC_PORTS), ("VHCI_NR_HCS", TARGET_NR_HCS)):
        config = f"CONFIG_USBIP_{name}"
        block = re.compile(
            rf"^#ifdef[ \t]+{config}[ \t]*\n"
            rf"#define[ \t]+{name}[ \t]+{config}[ \t]*\n"
            rf"#else[ \t]*\n"
            rf"#define[ \t]+{name}[ \t]+\d+[ \t]*\n"
            rf"#endif[^\n]*\n", re.M)
        literal = re.compile(rf"^#define[ \t]+{name}[ \t]+\d+[ \t]*$", re.M)
        defines = re.findall(rf"^[ \t]*#[ \t]*define[ \t]+{name}\b", text, re.M)
        blocks, literals = block.findall(text), literal.findall(text)
        # The block holds two defines (override and default); a bare literal holds one.
        # Every define must belong to that one shape; anything else is refused.
        if not ((len(blocks) == 1 and len(defines) == 2 and len(literals) == 1)
                or (not blocks and len(literals) == 1 and len(defines) == 1)):
            raise ValueError(f"{name} is not defined exactly once in vhci.h")
        replacement = f"#define {name} {value}\n"
        if blocks:
            text = block.sub(lambda _m, r=replacement: r, text)
        else:
            text = literal.sub(replacement.rstrip("\n"), text)
    return text


def _dkms_conf(version: str) -> str:
    """Return the DKMS build configuration with automatic installation disabled."""
    # AUTOINSTALL is off: a new kernel must never get a DKMS build from an old source
    # snapshot. Builds happen only through the verified path in install().
    return (
        f'PACKAGE_NAME="{DKMS_NAME}"\n'
        f'PACKAGE_VERSION="{version}"\n'
        'BUILT_MODULE_NAME[0]="vhci-hcd"\n'
        'DEST_MODULE_LOCATION[0]="/updates/dkms"\n'
        'AUTOINSTALL="no"\n'
        'MAKE[0]="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}/${PACKAGE_VERSION}/build"\n'
        'CLEAN="make -C ${kernel_source_dir} M=${dkms_tree}/${PACKAGE_NAME}/${PACKAGE_VERSION}/build clean"\n'
    )


def stage_dkms_source(usbip_dir: Path, version: str, module_version: str) -> Path:
    """Copy the upstream sources into a DKMS tree with the limits patched in."""
    # The unique compiled version distinguishes this artifact from earlier builds.
    dest = DKMS_SRC_DIR / f"{DKMS_NAME}-{version}"
    dest.mkdir(parents=True, exist_ok=False)
    for name in VHCI_SOURCES:
        shutil.copy2(usbip_dir / name, dest / name)
    header = dest / "vhci.h"
    header.write_text(patch_header(header.read_text()))
    source = dest / "vhci_hcd.c"
    text = source.read_text()
    if re.search(r"^\s*MODULE_VERSION\s*\(", text, re.M):
        raise ValueError("vhci_hcd.c already declares a module version")
    if not re.fullmatch(r"lm-vhci-[0-9a-f]{64}", module_version):
        raise ValueError("invalid VHCI module version")
    source.write_text(text + f'\nMODULE_VERSION("{module_version}");\n')
    (dest / "Makefile").write_text(MAKEFILE)
    (dest / "dkms.conf").write_text(_dkms_conf(version))
    return dest


def _vermagic_tail(vermagic: str) -> str:
    """Return the vermagic flags after the release string (modversions, SMP, preempt...)."""
    return " ".join(vermagic.split()[1:])


def _modinfo(run, field: str, target: str = MODULE) -> str:
    """Return one modinfo field for a module name or path, or an empty string."""
    result = run(["modinfo", "-F", field, target])
    return result.stdout.strip() if result.returncode == 0 else ""


def _build_dir(kernel: str) -> Path:
    """Return the running kernel's headers/build tree (the DKMS build target)."""
    return Path(f"/lib/modules/{kernel}/build")


def _in_tree_dir(kernel: str) -> Path:
    """Return the directory that holds the distribution's own vhci-hcd module."""
    return Path(f"/lib/modules/{kernel}/kernel/drivers/usb/usbip")


def _in_tree_file(kernel: str) -> str:
    """Return the distribution's own vhci-hcd file for ``kernel`` (compressed or not), or an empty string.

    Only the in-tree directory is searched, never modinfo's answer: that can name a DKMS or
    third-party override, which must never become the rollback source. A candidate must be
    a regular file whose symlink-resolved parent is the symlink-resolved in-tree directory,
    and carry a suffix ``_plain_module`` can read. Anything else is not a candidate.
    """
    directory = _in_tree_dir(kernel)
    real_dir = Path(os.path.realpath(directory))
    for candidate in sorted(directory.glob("vhci-hcd.ko*")):
        if candidate.is_symlink():
            continue
        if candidate.suffix not in (".ko", ".xz", ".gz", ".zst"):
            continue
        real = Path(os.path.realpath(candidate))
        if real.is_file() and real.parent == real_dir:
            return str(candidate)
    return ""


def _artifact_digest(path: str) -> str | None:
    """Return a file's SHA-256 digest, or None when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with Path(path).open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _publish_artifacts(build_id: str, built: Path, stock: Path, stock_digest: str) -> dict:
    """Durably publish unique application-owned copies of the built and stock modules."""
    # Sync each new directory entry before a terminal marker can release the fence.
    if not re.fullmatch(r"[0-9a-f]{64}", build_id):
        raise ValueError("invalid artifact build identity")
    if ARTIFACT_ROOT.is_symlink() or ARTIFACT_ROOT.parent.is_symlink():
        raise ValueError("VHCI artifact root is a symlink")
    ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not ARTIFACT_ROOT.is_dir():
        raise ValueError("VHCI artifact root is not a directory")
    _sync_path(ARTIFACT_ROOT.parent)
    _sync_path(ARTIFACT_ROOT.parent.parent)
    directory = ARTIFACT_ROOT / build_id
    directory.mkdir(mode=0o700)
    _sync_path(ARTIFACT_ROOT)
    built_digest = _artifact_digest(str(built))
    if not built_digest or not stock_digest:
        raise ValueError("cannot read build or stock artifact")
    published = {}
    # Copy and verify both artifacts before making the directory durable.
    for label, src, filename, expected in (
        ("artifact", built, "patched.ko", built_digest),
        ("original", stock, "original" + "".join(stock.suffixes), stock_digest),
    ):
        dest = directory / filename
        with src.open("rb") as source, dest.open("xb") as target:
            shutil.copyfileobj(source, target)
            target.flush()
        if _artifact_digest(str(dest)) != expected:
            raise ValueError(f"{label} artifact changed while publishing")
        _sync_path(dest)
        published[label] = str(dest)
        published[f"{label}_sha256"] = expected
    _sync_path(directory)
    return published


def _resolved_module(run) -> str:
    """Return the file ``modinfo -n`` resolves vhci_hcd to (what modprobe would load)."""
    result = run(["modinfo", "-n", MODULE])
    return result.stdout.strip() if result.returncode == 0 else ""


def _attestation_problem(attestation: dict, kernel: str, original: str, run):
    """Recheck package, kernel, stock bytes and module resolution after a build."""
    # Revalidate ownership and content because package state can change during a build.
    if _kernel() != kernel:
        return "running kernel changed during the build"
    package = attestation["package"]
    if package not in (f"proxmox-kernel-{kernel}", f"proxmox-kernel-{kernel}-signed"):
        return "recorded kernel package identity is invalid"
    for owned in (str(_kernel_image(kernel)), original):
        owner = run(["dpkg-query", "-S", owned])
        if owner.returncode or owner.stdout.strip() != f"{package}: {owned}":
            return "kernel image or stock module package ownership changed"
    query = run(["dpkg-query", "-W", "-f", "${Version}|${Architecture}|${db:Status-Status}", package])
    expected = f"{attestation['version']}|{attestation['architecture']}|installed"
    if query.returncode or query.stdout.strip() != expected:
        return "installed kernel package changed during the build"
    if _artifact_digest(str(_kernel_image(kernel))) != attestation["image_sha256"]:
        return "installed kernel image changed during the build"
    if _artifact_digest(original) != attestation["stock_sha256"]:
        return "installed stock VHCI module changed during the build"
    if not _same_file(_resolved_module(run), original):
        return "another module overrides the stock VHCI module"
    return None


def _same_file(first: str, second: str) -> bool:
    """Return True when two non-empty paths name the same file after symlinks."""
    return bool(first and second) and os.path.realpath(first) == os.path.realpath(second)


def _built_module(kernel: str, version: str) -> Path:
    """Find exactly one regular DKMS build output for the running architecture."""
    if DKMS_TREE.is_symlink():
        raise ValueError("DKMS tree is a symlink")
    relative = Path(DKMS_NAME) / version / kernel
    directory = DKMS_TREE / relative
    candidates = list(directory.glob("*/module/vhci-hcd.ko"))
    expected = relative / os.uname().machine / "module" / "vhci-hcd.ko"
    if len(candidates) != 1 or candidates[0] != DKMS_TREE / expected:
        raise ValueError("DKMS did not produce exactly one module for the running architecture")
    return _regular_package_member(DKMS_TREE, expected)


def _verify_built(kernel: str, in_tree: str, enforced: bool, run, artifact: str):
    """Check a build-only artifact's compatibility and signature metadata."""
    built_magic = _modinfo(run, "vermagic", artifact)
    if not built_magic.startswith(kernel + " ") or _vermagic_tail(built_magic) != _vermagic_tail(in_tree):
        return None, f"built vermagic '{built_magic}' does not match in-tree '{in_tree}'"
    if enforced and not _modinfo(run, "signer", artifact):
        return None, "built module is unsigned while signature enforcement is active"
    return artifact, ""


def _headers_ready(build: Path, kernel: str) -> bool:
    """Return True when the kernel build tree matches the running release and exports symbols."""
    return (_read(build / "include/config/kernel.release") == kernel
            and (build / "Module.symvers").exists())


def _ensure_prereqs(kernel: str, run):
    """Install the build tools and matching headers when missing, or return a reason."""
    # Refresh apt metadata only if a tool or the running kernel's headers are missing.
    build = _build_dir(kernel)
    tools = ("dkms", "mokutil", "git", "patch", "zstd")
    missing = [tool for tool in tools if not shutil.which(tool)]
    needs_headers = not _headers_ready(build, kernel)
    if missing or needs_headers:
        updated = run(["apt-get", "update", "-qq"], timeout=600)
        if updated.returncode:
            return f"apt metadata update failed: {_tail(updated)}"
        if missing:
            installed = run(["apt-get", "install", "-y", *missing], timeout=1800)
            if installed.returncode:
                return f"build tool installation failed: {_tail(installed)}"
    if needs_headers:
        for package in (f"proxmox-headers-{kernel}", f"pve-headers-{kernel}",
                        f"linux-headers-{kernel}"):
            if run(["apt-cache", "show", package]).returncode == 0:
                if run(["apt-get", "install", "-y", package], timeout=1800).returncode == 0:
                    break
    # Confirm installation actually provided all prerequisites.
    missing = [tool for tool in tools if not shutil.which(tool)]
    if missing:
        return f"build tools unavailable after installation: {', '.join(missing)}"
    if not _headers_ready(build, kernel):
        return f"kernel headers for {kernel} are missing or do not match the running kernel"
    return None


def install(run=_run) -> dict:
    """Installer entry point: schedule the supervised build; never run DKMS in this process.

    A recorded build that still verifies is returned unchanged (idempotent re-run).
    Otherwise the build is queued in the transient systemd unit and this returns at once:
    the unit outlives this process and the agent. The printed status is the truth about
    the queue, including "unknown" and "fenced". Never raises for an expected refusal.
    """
    kernel = _kernel()
    previous = load_marker()
    if (previous.get("status") == "installed" and previous.get("kernel") == kernel
            and _block_reason() is None and _artifact_problem(previous, run) is None):
        print(f"vhci_capacity: installed: {previous.get('reason', 'verified build already in place')}")
        return previous
    result = schedule_build(kernel, run, "installer requested the verified build")
    print(f"vhci_capacity: {result['status']}: {result['reason']}")
    return result


def _install_locked(run) -> dict:
    """Build and install the patched vhci_hcd for the running kernel; return the record.

    Runs only inside the build unit's worker, under the build lock, with a BuildRunner.
    Never raises for an expected refusal. Each refusal is saved in the record and
    printed, so the status is explicit and the in-tree module stays in place. A
    BuildFenceError propagates: nothing is undone and no terminal state is written.
    """
    if not isinstance(run, BuildRunner):
        raise TypeError("the VHCI build runs only through the supervised BuildRunner")
    kernel = _kernel()
    original = {}

    def stop(status: str, reason: str) -> dict:
        """Record and print a refusal; the in-tree module is left untouched."""
        record = {"status": status, "reason": reason, "kernel": kernel, "build_id": _new_build_id(),
                  "checked_at": time.time(), "original_path": original.get("path", "")}
        run.finish(record)
        print(f"vhci_capacity: {status}: {reason}")
        return record

    prereq_reason = _ensure_prereqs(kernel, run)
    if prereq_reason:
        return stop("unsupported", prereq_reason)

    # Signing is only needed where the kernel enforces it. Under enforcement the
    # only acceptable key is one the running kernel already trusts.
    sb = secure_boot_enabled()
    enforced = sb is not False or signature_enforced(
        _read(SIG_ENFORCE), _read(Path(f"/boot/config-{kernel}")))
    if enforced and not key_trusted(run):
        return stop("operator_maintenance_required",
                    "Secure Boot or module signature enforcement is active and the DKMS "
                    "signing key is not enrolled. Enrolling it needs an operator maintenance "
                    "reboot, which this agent never triggers. In-tree vhci_hcd left in place.")

    build = _build_dir(kernel)
    if "usbip_" not in (_read(build / "Module.symvers") or ""):
        return stop("unsupported", "Module.symvers does not export the usbip symbols")

    path = _in_tree_file(kernel)
    if not path:
        # Without the distribution's own file there is no rollback source, so nothing is built.
        return stop("unsupported", f"the distribution's vhci-hcd is absent under {_in_tree_dir(kernel)}; "
                                   "there is no in-tree module to roll back to, so nothing is built")
    original["path"] = path
    in_tree = _modinfo(run, "vermagic", path)
    if not in_tree.startswith(kernel + " "):
        return stop("unsupported", f"in-tree vhci_hcd vermagic '{in_tree}' does not match {kernel}")

    if SOURCE_DIR.is_symlink() or SOURCE_DIR.parent.is_symlink():
        return stop("unsupported", "VHCI source working directory is a symlink")
    try:
        SOURCE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        work = Path(tempfile.mkdtemp(prefix="build-", dir=SOURCE_DIR))
    except OSError as exc:
        return stop("unsupported", f"cannot create a source working directory: {exc}")
    fenced = False
    try:
        attestation = _attested_package(kernel, path, work, run)
        problem = _attestation_problem(attestation, kernel, path, run)
        if problem:
            return stop("unsupported", problem)
        usbip_dir = _reconstruct_source(work, attestation, run)
        build_id = secrets.token_hex(32)
        module_version = "lm-vhci-" + build_id
        dkms_version = "lm" + build_id
        staged = stage_dkms_source(usbip_dir, dkms_version, module_version)
        added = run(["dkms", "add", "-m", DKMS_NAME, "-v", dkms_version], timeout=300)
        if added.returncode:
            return stop("unsupported", f"dkms add failed: {_tail(added)}")
        built = run(["dkms", "build", "-m", DKMS_NAME, "-v", dkms_version, "-k", kernel],
                    timeout=1800)
        if built.returncode:
            return stop("unsupported", f"dkms build failed: {_tail(built)}")
        problem = _attestation_problem(attestation, kernel, path, run)
        if problem:
            return stop("unsupported", problem)
        enforced_now = secure_boot_enabled() is not False or signature_enforced(
            _read(SIG_ENFORCE), _read(Path(f"/boot/config-{kernel}")))
        if enforced_now and not key_trusted(run):
            return stop("operator_maintenance_required", "module signing policy changed during the build")
        artifact = str(_built_module(kernel, dkms_version))
        _, problem = _verify_built(kernel, in_tree, enforced_now, run, artifact)
        if problem:
            return stop("unsupported", problem)
        if _modinfo(run, "version", artifact) != module_version:
            return stop("unsupported", "built module version does not match the unique build identity")
        published = _publish_artifacts(build_id, Path(artifact), attestation["stock"],
                                       attestation["stock_sha256"])
        _, problem = _verify_built(kernel, in_tree, enforced_now, run, published["artifact"])
        if problem or _modinfo(run, "version", published["artifact"]) != module_version:
            return stop("unsupported", problem or "published module version differs from the build identity")
        problem = _attestation_problem(attestation, kernel, path, run)
        if problem:
            return stop("unsupported", problem)
        record = {"status": "installed", "kernel": kernel, "build_id": build_id,
                  "checked_at": time.time(), "source_package": attestation["package"],
                  "source_version": attestation["version"], "source_commit": attestation["commit"],
                  "architecture": attestation["architecture"], "image_sha256": attestation["image_sha256"],
                  "artifact": published["artifact"], "artifact_sha256": published["artifact_sha256"],
                  "srcversion": _modinfo(run, "srcversion", published["artifact"]),
                  "module_version": module_version, "original_path": path,
                  "original_sha256": published["original_sha256"],
                  "recovery_path": published["original"], "staged": str(staged),
                  "reason": (f"verified build for {kernel}; active once the importer reloads "
                             f"vhci_hcd (no reboot needed)")}
        run.finish(record)
        print(f"vhci_capacity: installed: {record['reason']}")
        return record
    except BuildFenceError:
        fenced = True
        raise
    except (OSError, ValueError, UnicodeError) as exc:
        return stop("unsupported", f"verified build failed: {exc}")
    finally:
        if not fenced:
            run.assert_quiet()
            try:
                shutil.rmtree(work)
            except OSError as exc:
                logger.warning("cannot remove completed VHCI source work directory %s: %s", work, exc)


def _report(marker: dict, status: str, reason: str, detached: bool = False,
            initial_kernel: str | None = None) -> dict:
    """Record a runtime status when it changes, if the build record is still the one read.

    A stale snapshot (a newer install or build landed since) is never written back.
    """
    # A legacy first-install report must still reach _update_marker so its CAS and checks can write the record.
    legacy_initial = initial_kernel is not None and _legacy_initial_report(marker)
    if (marker.get("runtime_status"), marker.get("runtime_reason")) != (status, reason) or legacy_initial:
        updates = {"runtime_status": status, "runtime_reason": reason, "runtime_checked_at": time.time()}
        if _update_marker(marker, updates, initial_kernel):
            marker.update(updates)
            log = logger.info if status == "active" else logger.warning
            log("vhci_hcd capacity %s: %s", status, reason)
    return {"status": status, "reason": reason, "detached": detached}


def _backing_off(marker: dict) -> bool:
    """Return True while a recent failed reload should not be retried."""
    failed_at = marker.get("last_repair_failed_at")
    return isinstance(failed_at, (int, float)) and time.time() - failed_at < BACKOFF_S


def _live_problem(marker: dict):
    """Return None when the loaded module is the verified build at full capacity, else the reason."""
    expected = marker.get("module_version")
    loaded = _read(SYS_MODULE_DIR / "version")
    if not isinstance(expected, str) or not re.fullmatch(r"lm-vhci-[0-9a-f]{64}", expected) or loaded != expected:
        return f"loaded vhci_hcd is not the verified build (module version {loaded or 'none'})"
    return verify_capacity(count_runtime_capacity())


def _load_plain(run, marker: dict | None = None) -> None:
    """Load vhci_hcd the way the importer always did; raise when that fails.

    With a ``marker``, a failed load first records a degraded runtime status and
    reason, so ``summary()`` no longer reports an earlier active state. Callers
    that do not own the marker pass None.
    """
    loaded = run(["modprobe", MODULE], timeout=60)
    if loaded.returncode:
        reason = f"modprobe vhci_hcd failed ({loaded.returncode}): {_tail(loaded)}"
        if marker is not None:
            _report(marker, "degraded", reason)
        raise RuntimeError(reason)


def _in_tree_failure(marker: dict | None, reason: str) -> None:
    """Record a degraded unverified load when the marker is ours, then raise like a failed plain load."""
    if marker is not None:
        _report(marker, "degraded", reason)
    raise RuntimeError(reason)


class ArtifactIntegrityError(RuntimeError):
    """Raised when a DKMS artifact no longer matches its verified record."""


def _load_verified(run, marker: dict) -> None:
    """Insert a private copy of the verified DKMS artifact, never mutable DKMS bytes."""
    # Refuse stale metadata before copying any module bytes.
    problem = _artifact_problem(marker, run)
    if problem:
        raise ArtifactIntegrityError(problem)
    artifact = Path(marker["artifact"])
    try:
        workdir = Path(tempfile.mkdtemp(prefix="vhci-verified-"))
    except OSError as exc:
        raise RuntimeError(f"cannot create a temporary directory for the verified artifact: {exc}") from exc
    try:
        private = workdir / artifact.name
        try:
            shutil.copyfile(artifact, private)
        except OSError as exc:
            raise ArtifactIntegrityError(f"cannot copy verified artifact: {exc}") from exc
        # Verify the copy itself to catch replacement during the copy operation.
        if _artifact_digest(str(private)) != marker["artifact_sha256"]:
            raise ArtifactIntegrityError("verified artifact changed while it was copied")
        loadable, error = _plain_module(str(private), workdir, run)
        if loadable is None:
            raise ArtifactIntegrityError(f"verified artifact cannot be prepared: {error}")
        # Load the prerequisite separately, then insert only the checked copy.
        core = run(["modprobe", "usbip_core"], timeout=60)
        if core.returncode:
            raise RuntimeError(f"usbip_core did not load ({_tail(core)})")
        loaded = run(["insmod", loadable], timeout=60)
        if loaded.returncode:
            raise RuntimeError(f"insmod of verified vhci_hcd failed ({_tail(loaded)})")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _load_in_tree(run, marker: dict | None, allow_modprobe: bool = True) -> None:
    """Load vhci_hcd for an unverified state without ever letting modprobe pick a DKMS build.

    ``updates/dkms`` outranks the in-tree module, so a bare ``modprobe`` can load a
    stale build. When ``modinfo -n`` already names the in-tree file, plain modprobe
    is safe and runs as before. Otherwise usbip_core loads and the in-tree file is
    inserted directly (decompressed into a temp copy when needed). An absent or
    unpreparable in-tree module raises, as a failed plain load does.

    ``allow_modprobe`` is False when no build lock is held. A concurrent build could
    install a DKMS module between the resolution check and modprobe, so the plain path
    is then skipped and only the explicit in-tree file is inserted.
    """
    kernel = _kernel()
    in_tree = _in_tree_file(kernel)
    resolved = _resolved_module(run)
    if in_tree and allow_modprobe and _same_file(resolved, in_tree):
        _load_plain(run, marker)
        return
    if not in_tree:
        _in_tree_failure(marker, f"in-tree vhci_hcd for {kernel} is absent; not loading "
                                 f"'{resolved or 'nothing'}' that modinfo resolves to")
    try:
        workdir = Path(tempfile.mkdtemp(prefix="vhci-intree-"))
    except OSError as exc:
        _in_tree_failure(marker, f"cannot create a temporary directory for in-tree vhci_hcd: {exc}")
    try:
        # insmod does not resolve dependencies, so usbip_core is loaded first.
        core = run(["modprobe", "usbip_core"], timeout=60)
        if core.returncode:
            _in_tree_failure(marker, f"usbip_core did not load ({_tail(core)}); in-tree vhci_hcd not loaded")
        loadable, error = _plain_module(in_tree, workdir, run)
        if loadable is None:
            _in_tree_failure(marker, f"in-tree vhci_hcd cannot be prepared: {error}")
        back = run(["insmod", loadable], timeout=60)
        if back.returncode:
            _in_tree_failure(marker, f"insmod of in-tree vhci_hcd failed ({_tail(back)})")
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _load_unverified(run, marker: dict | None, reason: str, allow_modprobe: bool = True) -> dict:
    """Bring up vhci_hcd for an unverified state, and report it truthfully.

    A module that is already loaded is never force-unloaded: it is not the verified
    build for this kernel, so the status is degraded and the verified rebuild/swap
    path recovers it later. Otherwise the in-tree module is loaded (see _load_in_tree).
    Pass ``marker=None`` when a build thread owns the marker.
    """
    if SYS_MODULE_DIR.exists():
        # srcversion can collide across different binaries, so it is diagnostic only.
        loaded = _read(SYS_MODULE_DIR / "srcversion")
        in_tree = _in_tree_file(_kernel())
        in_tree_sv = _modinfo(run, "srcversion", in_tree) if in_tree else ""
        status = "degraded"
        text = (f"loaded vhci_hcd is not the verified build for {_kernel()} "
                f"(srcversion {loaded or 'none'}, in-tree {in_tree_sv or 'unknown'}) and was left in place "
                f"(not force-unloaded); {reason}")
    else:
        _load_in_tree(run, marker, allow_modprobe)
        status, text = "unsupported", reason
    if marker is not None:
        return _report(marker, status, text)
    return {"status": status, "reason": text, "detached": False}


def _fail(marker: dict, reason: str, detached: bool) -> dict:
    """Record a failed reload, start the retry window, and report degraded.

    The retry stamp is compare-and-set, so a stale failure never lands on a newer build.
    """
    stamp = time.time()
    if _update_marker(marker, {"last_repair_failed_at": stamp}):
        marker["last_repair_failed_at"] = stamp
    return _report(marker, "degraded", reason, detached)


def _plain_module(original: str, workdir: Path, run):
    """Return (path insmod can load, error) for the in-tree file, decompressing a copy if needed.

    The original file is only read. Compressed modules (.ko.zst/.xz/.gz) are
    decompressed into ``workdir`` because insmod cannot be relied on to do it.
    """
    suffix = Path(original).suffix
    # An uncompressed module can be inserted directly.
    if suffix == ".ko":
        return original, ""
    target = workdir / "vhci-hcd.ko"
    try:
        # Decompress compressed package artifacts into a temporary copy.
        if suffix == ".xz":
            target.write_bytes(lzma.open(original).read())
        elif suffix == ".gz":
            target.write_bytes(gzip.open(original).read())
        elif suffix == ".zst":
            done = run(["zstd", "-d", "-q", "-f", original, "-o", str(target)], timeout=60)
            if done.returncode or not target.exists():
                return None, f"zstd could not decompress {original}: {_tail(done)}"
        else:
            return None, f"unsupported module compression '{suffix}' for {original}"
    except (OSError, EOFError, lzma.LZMAError) as exc:
        return None, f"cannot decompress {original}: {exc}"
    return str(target), ""


def _prepare_recovery(marker: dict, workdir: Path, run):
    """Prepare a digest-checked private stock copy before unloading any module."""
    # Validate recovery before disturbing the current module.
    problem = _recovery_problem(marker, run)
    if problem:
        raise ArtifactIntegrityError(problem)
    original = marker["recovery_path"]
    private = workdir / Path(original).name
    try:
        shutil.copyfile(original, private)
    except OSError as exc:
        raise ArtifactIntegrityError(f"cannot copy authenticated stock module: {exc}") from exc
    if _artifact_digest(str(private)) != marker["original_sha256"]:
        raise ArtifactIntegrityError("authenticated stock module changed during copy")
    # Compare live metadata after inserting this exact private copy.
    expected_version = _modinfo(run, "version", str(private))
    expected_src = _modinfo(run, "srcversion", str(private))
    if expected_version and expected_version == marker.get("module_version"):
        raise ArtifactIntegrityError("stock and patched module versions are identical")
    if not expected_src:
        raise ArtifactIntegrityError("the original module's srcversion is unreadable")
    loadable, error = _plain_module(str(private), workdir, run)
    if loadable is None:
        raise ArtifactIntegrityError(error)
    return loadable, expected_src, expected_version


def _insert_recovery(loadable: str, expected_src: str, expected_version: str, marker: dict, run):
    """Insert a prepared stock copy and confirm its live metadata."""
    # Explicit insertion avoids a foreign module selected by modprobe.
    core = run(["modprobe", "usbip_core"], timeout=60)
    if core.returncode:
        raise RuntimeError(f"usbip_core did not load ({_tail(core)})")
    back = run(["insmod", loadable], timeout=60)
    if back.returncode:
        raise RuntimeError(f"insmod of authenticated stock module failed ({_tail(back)})")
    # Check live metadata without treating srcversion alone as a unique identity.
    live = _read(SYS_MODULE_DIR / "srcversion")
    if not live:
        raise RuntimeError("the loaded srcversion is unreadable")
    if live != expected_src:
        kind = "the patched build" if live == marker.get("srcversion") else f"unexpected build {live}"
        raise RuntimeError(f"{kind} is loaded, not the in-tree module")
    version_path = SYS_MODULE_DIR / "version"
    loaded_version = _read(version_path)
    if expected_version:
        if loaded_version != expected_version:
            raise RuntimeError("the loaded module version differs from stock")
    elif version_path.exists():
        raise RuntimeError("loaded module has an unexpected version")


def _load_recovery(run, marker: dict) -> None:
    """Load only the authenticated stock artifact when a verified build cannot load."""
    try:
        workdir = Path(tempfile.mkdtemp(prefix="vhci-rollback-"))
    except OSError as exc:
        raise RuntimeError(f"cannot create a temporary recovery directory: {exc}") from exc
    try:
        loadable, expected_src, expected_version = _prepare_recovery(marker, workdir, run)
        _insert_recovery(loadable, expected_src, expected_version, marker, run)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _rollback(marker: dict, run) -> str:
    """Restore the authenticated stock copy after a failed reload."""
    # Prepare a verified recovery copy before attempting any unload.
    try:
        workdir = Path(tempfile.mkdtemp(prefix="vhci-rollback-"))
    except OSError as exc:
        return f"rollback FAILED (cannot create a temporary directory: {exc}); manual recovery needed"
    try:
        try:
            loadable, expected_src, expected_version = _prepare_recovery(marker, workdir, run)
        except ArtifactIntegrityError as exc:
            return f"rollback unproven: {exc}; nothing was unloaded or inserted; manual recovery needed"
        unloaded = run(["modprobe", "-r", MODULE], timeout=60)
        if unloaded.returncode and SYS_MODULE_DIR.exists():
            return "rollback could not unload the patched build; manual recovery needed"
        try:
            _insert_recovery(loadable, expected_src, expected_version, marker, run)
        except RuntimeError as exc:
            return f"rollback unproven: {exc}; manual recovery needed"
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return "in-tree vhci_hcd restored"


def _swap(marker: dict, detach_all, run, problem: str) -> dict:
    """Detach imports, ask the kernel to unload, load the verified build, verify, or roll back."""
    try:
        detach_all()
    except Exception as exc:
        return _fail(marker, f"{problem}; could not detach USB/IP ports before reload: {exc}", False)
    # No -f: the kernel refuses to unload a module that is still in use.
    unload = run(["modprobe", "-r", MODULE], timeout=60)
    if unload.returncode:
        return _fail(marker, f"{problem}; the kernel refused to unload vhci_hcd: {_tail(unload)}", True)
    try:
        _load_verified(run, marker)
        after = _live_problem(marker)
    except (RuntimeError, OSError) as exc:
        # Expected filesystem/load failures after the unload must still reach the rollback.
        after = f"verified build load failed: {exc}"
    if after is None:
        if "last_repair_failed_at" in marker and _update_marker(marker, {"last_repair_failed_at": None}):
            marker.pop("last_repair_failed_at")
        return _report(marker, "active",
                       f"verified build loaded: {TARGET_NR_HCS} controllers x {TARGET_HC_PORTS} ports "
                       f"per pool ({PORTS_PER_POOL} per USB2 or USB3 pool)", True)
    rollback = _rollback(marker, run)
    return _fail(marker, f"{problem}; reload failed: {after}; {rollback}", True)


def _needs_build(marker: dict, kernel: str) -> bool:
    """Return True when a rebuild for the running kernel is due.

    Due when no record exists, the record names another kernel, or this kernel's
    last attempt failed at least BACKOFF_S ago. Known legacy first-install runtime
    reports also qualify; other records without a kernel, maintenance refusals and
    unfinished claims do not.
    """
    recorded = marker.get("kernel")
    if marker.get("status") in FENCE_STATUSES:
        return False
    if not recorded:
        return _legacy_initial_report(marker) or (not marker and _read_marker()[0] == "absent")
    if recorded != kernel:
        return True
    checked = marker.get("checked_at")
    return (marker.get("status") == "unsupported"
            and isinstance(checked, (int, float)) and time.time() - checked >= BACKOFF_S)


def _build_reason(marker: dict, kernel: str) -> str:
    """Describe why a build for ``kernel`` is starting, given the record that was read."""
    old = marker.get("kernel")
    if not old:
        return f"no verified build for {kernel}; building one in the background (no reboot needed)"
    if old != kernel:
        return (f"verified build is for kernel {old}, running {kernel}; building a new one "
                "from this kernel's source in the background (no reboot needed)")
    return f"retrying the verified build for {kernel} in the background"


def _start_build(marker: dict, kernel: str, run, runtime_reason: str | None = None):
    """Queue the supervised build; return (queued, text) with the real scheduling outcome.

    Never runs DKMS in this thread. The durable claim is written before the launch inside
    schedule_build, so if the attempt cannot be recorded or launched no build starts.
    ``text`` says "not started (status)" with the reason whenever ``queued`` is False.
    """
    reason = _build_reason(marker, kernel)
    fields = {}
    if runtime_reason is not None:
        fields = {"runtime_status": "degraded", "runtime_reason": f"{runtime_reason}; {reason}",
                  "runtime_checked_at": time.time()}
    result = schedule_build(kernel, run, reason, fields, lock_wait=IMPORTER_SCHEDULE_WAIT_S,
                            initial=not marker.get("kernel"))
    if result["status"] == "queued":
        return True, reason
    return False, f"{reason}; not started ({result['status']}): {result['reason']}"


def _handle_artifact_problem(marker: dict, kernel: str, run, problem: str) -> dict:
    """Keep an invalid artifact unloaded, use authenticated stock fallback, and schedule repair.

    Runs under the build lock. An absent module is loaded only from the saved, verified
    stock copy; an unverifiable recovery copy is an error, never a fallback to raw bytes.
    """
    if _backing_off(marker):
        if not SYS_MODULE_DIR.exists():
            _load_recovery(run, marker)
        return _report(marker, "degraded", f"{problem}; rebuild suppressed during the repair backoff")
    try:
        if not SYS_MODULE_DIR.exists():
            _load_recovery(run, marker)
    finally:
        # An in-tree load error still propagates; the scheduling outcome is logged for it.
        queued, text = _start_build(marker, kernel, run, runtime_reason=problem)
        if not queued:
            logger.warning("VHCI repair build not queued: %s", text)
    if queued:
        return {"status": "degraded", "reason": f"{problem}; {text}", "detached": False}
    # Compare-and-set on the snapshot: a newer claim or build is never overwritten.
    return _report(marker, "degraded", f"{problem}; {text}")


def _recovery_problem(marker: dict, run):
    """Validate the authenticated stock copy and its still-installed package."""
    # A recovery artifact is usable only for its recorded running kernel.
    kernel = _kernel()
    if marker.get("kernel") != kernel:
        return f"verified recovery is for kernel {marker.get('kernel')}, running {kernel}"
    original = marker.get("original_path")
    if not isinstance(original, str) or not original:
        return "in-tree vhci_hcd path is missing from the verified build record"
    if not _same_file(original, _in_tree_file(kernel)):
        return (f"recorded in-tree path {original} is not the distribution's vhci-hcd "
                f"({_in_tree_file(kernel) or 'absent'}); rebuild required")
    build_id = marker.get("build_id")
    if not isinstance(build_id, str) or not re.fullmatch(r"[0-9a-f]{64}", build_id):
        return "verified build identity is missing or invalid"
    if ARTIFACT_ROOT.is_symlink() or ARTIFACT_ROOT.parent.is_symlink():
        return "VHCI artifact root is a symlink"
    recovery = ARTIFACT_ROOT / build_id / ("original" + "".join(Path(original).suffixes))
    if marker.get("recovery_path") != str(recovery):
        return "authenticated recovery artifact path is invalid"
    try:
        _regular_package_member(ARTIFACT_ROOT, recovery.relative_to(ARTIFACT_ROOT))
    except ValueError as exc:
        return str(exc)
    digest = marker.get("original_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return "authenticated original module digest is missing or invalid"
    if _artifact_digest(str(recovery)) != digest:
        return "authenticated recovery artifact changed since verification"
    # Recheck that the installed package and its bytes still match the record.
    required = ("source_package", "source_version", "architecture", "image_sha256")
    if any(not isinstance(marker.get(key), str) or not marker[key] for key in required):
        return "verified kernel package identity is incomplete"
    attestation = {"package": marker["source_package"], "version": marker["source_version"],
                   "architecture": marker["architecture"], "image_sha256": marker["image_sha256"],
                   "stock_sha256": digest}
    return _attestation_problem(attestation, kernel, original, run)


def _artifact_problem(marker: dict, run):
    """Return None only while the recorded artifact still meets build and signature checks."""
    # The patched artifact is trusted only while its recovery path remains valid.
    problem = _recovery_problem(marker, run)
    if problem:
        return problem
    artifact = ARTIFACT_ROOT / marker["build_id"] / "patched.ko"
    if marker.get("artifact") != str(artifact):
        return "verified artifact path is invalid"
    try:
        _regular_package_member(ARTIFACT_ROOT, artifact.relative_to(ARTIFACT_ROOT))
    except ValueError as exc:
        return str(exc)
    expected_digest = marker.get("artifact_sha256")
    if not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
        return "verified artifact has no valid integrity digest; rebuild required"
    if _artifact_digest(str(artifact)) != expected_digest:
        return f"staged artifact {artifact} changed since verification; rebuild required"
    # Recheck kernel compatibility, signing policy and the unique build identity.
    kernel = _kernel()
    original = marker["original_path"]
    in_tree_magic = _modinfo(run, "vermagic", original)
    enforced = secure_boot_enabled() is not False or signature_enforced(
        _read(SIG_ENFORCE), _read(Path(f"/boot/config-{kernel}")))
    if enforced and not key_trusted(run):
        return "module signature enforcement is active but the DKMS signing key is not trusted"
    verified, problem = _verify_built(kernel, in_tree_magic, enforced, run, str(artifact))
    if problem:
        return f"verified DKMS artifact no longer passes validation: {problem}"
    if not _same_file(verified, str(artifact)):
        return f"validated DKMS artifact differs from recorded file {artifact}"
    expected = marker.get("module_version")
    if (not isinstance(expected, str) or not re.fullmatch(r"lm-vhci-[0-9a-f]{64}", expected)
            or _modinfo(run, "version", str(artifact)) != expected):
        return "staged artifact module version does not match its unique build identity"
    return None


def _busy(run, why: str) -> dict:
    """Report a busy build lock without touching the marker or the loaded module.

    Only an absent module is loaded, and only from the explicit in-tree file (no modprobe),
    because a build in another process may be changing module resolution right now.
    """
    if not SYS_MODULE_DIR.exists():
        _load_in_tree(run, None, allow_modprobe=False)
    return {"status": "busy", "reason": f"{why}; the recorded build state is kept unchanged",
            "detached": False}


def ensure_capacity(detach_all, run=_run) -> dict:
    """Make sure the importer has the verified VHCI build loaded, or say why not.

    ``detach_all`` detaches every live USB/IP port; it is called only right before
    a reload. Returns ``{"status", "reason", "detached"}``. ``detached`` tells the
    caller that its view of live ports is stale. Only a failed plain load raises,
    as it always did. The build lock is taken without waiting: a long build elsewhere
    gives a busy status instead of blocking the importer. Every unverified load goes
    through _load_unverified, so a stale DKMS build is never loaded and a loaded
    module is never force-unloaded.
    """
    # A build unit that is running, stopping or of unknown status may be changing the DKMS
    # module: only the explicit in-tree file may load, and the marker is not touched.
    state, detail = _unit_state(run)
    if state != "inactive":
        why = f"in-tree vhci_hcd in use: {detail}; the VHCI build unit is not provably idle"
        if state == "unknown":
            # Do not leave summary() showing unknown or a stale "active"; the CAS drops this
            # write if a newer claim or build record has landed since the read.
            _report(load_marker(), "degraded", why, initial_kernel=_kernel())
        return _load_unverified(run, None, why, allow_modprobe=False)
    try:
        lock = _flock(_lock_path(BUILD_LOCK_NAME), 0)
    except OSError as exc:
        logger.warning("cannot take the VHCI build lock: %s; leaving the module as is", exc)
        return _busy(run, f"cannot take the VHCI build lock ({exc})")
    if lock is None:
        return _busy(run, "another VHCI build or reload is in progress in another process")
    try:
        # Re-read after the lock: a build that just finished may have changed the record.
        return _ensure_locked(load_marker(), detach_all, run)
    finally:
        _release_lock(lock)


def _ensure_locked(marker: dict, detach_all, run) -> dict:
    """Run the verified-build state machine while the build lock is held."""
    kernel = _kernel()
    block = _block_reason()
    if block is not None:
        # A fence or corrupt record is never trusted: in-tree file only, no DKMS resolution.
        if marker.get("status") in FENCE_STATUSES:
            _persist_fence(marker, marker.get("fence_reason") or block, run)
        return _load_unverified(run, None, f"in-tree vhci_hcd in use: {block}; {RECOVERY_HINT}",
                                allow_modprobe=False)
    if marker.get("status") in FENCE_STATUSES:
        # Queued/building with an idle unit: the build never recorded a result, so a partial
        # DKMS module may exist. No success is inferred, no retry, no modprobe or reload.
        why = marker.get("fence_reason") or ("a VHCI build was queued or started but never "
                                             "recorded a result")
        _persist_fence(marker, why, run)
        return _load_unverified(run, None, f"in-tree vhci_hcd in use: {why}; {RECOVERY_HINT}",
                                allow_modprobe=False)
    if marker.get("status") != "installed" or marker.get("kernel") != kernel:
        if _needs_build(marker, kernel):
            reason = _build_reason(marker, kernel)
            try:
                # Load the in-tree fallback before the build can change resolution.
                result = _load_unverified(run, None, f"in-tree vhci_hcd in use: {reason}")
            finally:
                # An in-tree load error still propagates; the scheduling outcome is logged for it.
                queued, text = _start_build(marker, kernel, run)
                if not queued:
                    logger.warning("VHCI build not queued: %s", text)
            if queued:
                return result
            # Report the real outcome, not "building"; the CAS keeps a newer record intact.
            return _report(marker, result["status"],
                           f"{result['reason']}; {text[len(reason) + 2:]}")
        reason = marker.get("reason") or "no verified build; install_agent.sh has not succeeded"
        return _load_unverified(run, marker, f"in-tree vhci_hcd in use: {reason}")
    problem = _artifact_problem(marker, run)
    if problem:
        return _handle_artifact_problem(marker, kernel, run, problem)
    if not SYS_MODULE_DIR.exists():
        try:
            _load_verified(run, marker)
        except ArtifactIntegrityError as exc:
            return _handle_artifact_problem(marker, kernel, run, str(exc))
        except RuntimeError as exc:
            _report(marker, "degraded", f"verified build load failed: {exc}")
            raise
    problem = _live_problem(marker)
    if problem is None:
        return _report(marker, "active",
                       f"verified build loaded: {TARGET_NR_HCS} controllers x {TARGET_HC_PORTS} ports per pool")
    if _backing_off(marker):
        return _report(marker, "degraded",
                       f"{problem}; reload suppressed until the retry window after the last failure ends")
    return _swap(marker, detach_all, run, problem)


def summary() -> dict:
    """Return the last recorded status for the agent's status report.

    A fence or a corrupt record is reported degraded even when the visible record says
    installed: the fence is authoritative over the record.
    """
    marker = load_marker()
    block = _block_reason()
    if block is not None:
        recorded = marker.get("runtime_reason") or marker.get("reason", "")
        reason = "; ".join(part for part in (block, recorded, RECOVERY_HINT) if part)
        return {"status": "degraded", "reason": reason,
                "checked_at": marker.get("runtime_checked_at") or marker.get("checked_at")}
    return {
        "status": marker.get("runtime_status") or marker.get("status") or "unknown",
        "reason": marker.get("runtime_reason") or marker.get("reason", ""),
        "checked_at": marker.get("runtime_checked_at") or marker.get("checked_at"),
    }


def main(argv=None) -> int:
    """Run ``install`` or ``status``; install exits nonzero unless a build is queued or in place."""
    args = sys.argv[1:] if argv is None else argv
    if args == ["install"]:
        result = install()
        # queued, installed and busy (a build already in progress) are normal; the rest
        # (unavailable, unknown, fenced) means no build was started.
        return 0 if result.get("status") in ("queued", "installed", "busy") else 1
    if len(args) == 3 and args[0] == "build" and args[1] == "--token":
        return build_worker(args[2])
    if args == ["status"]:
        print(json.dumps(summary(), sort_keys=True))
        return 0
    print("usage: vhci_capacity.py install|status (build --token T is private to the build unit)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

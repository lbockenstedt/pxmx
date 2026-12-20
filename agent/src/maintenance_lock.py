"""Host-local maintenance operation lock (``maintenance_operation_lock``).

A nonblocking, exclusive ``fcntl.flock`` on a persistent lock file, held as an
async context manager for the whole live operation.

Callers must hold this lock over ALL of their checks and mutations, including
every awaited step inside the ``async with`` block. Taking it only around the
mutation leaves a window where a second cooperating process can run the same
maintenance between the check and the write.

Scope: host-local and advisory. It serialises only cooperating processes on
this host that take this same lock file. It does NOT lock HA peers or external
operators, and it is separate from the ``pve_cmds`` task-state flock.

Contention fails closed at once with ``MaintenanceLockBusy``; it never waits.
Invalid lock files and filesystem errors raise ``MaintenanceLockError``; there
is no success fallback.

Rules the implementation keeps:

* The lock file is opened with ``O_CREAT``, mode 0600 and close-on-exec. It is
  never unlinked, because unlinking a held lock lets a second process lock a
  new inode while the first still holds the old one.
* It must be a regular file. A symlink is refused by ``O_NOFOLLOW``, so the
  open itself cannot follow one. A platform without ``O_NOFOLLOW`` fails closed
  rather than using a check-then-open, which a symlink swap could race.
* The lock is released by closing its fd, so every exit path closes it.
* All blocking directory, file and lock calls run in a worker thread through
  ``asyncio.to_thread``. If the waiting task is cancelled while the acquisition
  thread is still running, the acquisition keeps running shielded, and a done
  callback closes the fd it later returns, so no lock leaks.
"""
import asyncio
import errno
import fcntl
import logging
import os
import stat
from contextlib import asynccontextmanager
from pathlib import Path

log = logging.getLogger(__name__)

_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_LOCK_MODE = 0o600


class MaintenanceLockBusy(RuntimeError):
    """Another cooperating process on this host already holds the maintenance lock."""


class MaintenanceLockError(RuntimeError):
    """The lock file or its directory is invalid or unusable. The caller must not proceed."""


_raw_close = os.close  # indirection so tests can inject a close failure


def _close_fd(fd: int) -> None:
    """Close ``fd`` and raise ``MaintenanceLockError`` if the close fails.

    If close fails, whether the lock was released may be unknown.
    """
    try:
        _raw_close(fd)
    except OSError as exc:
        raise MaintenanceLockError(f"closing maintenance lock fd {fd} failed: {exc}") from exc


def _close_quietly(fd: int) -> None:
    """Close ``fd`` on a failure path where another error is already being raised; log a close error."""
    try:
        _close_fd(fd)
    except MaintenanceLockError:
        log.exception("closing maintenance lock fd %s failed", fd)


def _acquire_sync(path: Path) -> int:
    """Create the lock file if needed, take the nonblocking exclusive flock, and return its fd.

    Runs in a worker thread. On any failure the fd is closed before the error is
    raised, so a failed acquisition never leaves a lock behind.
    """
    # Without O_NOFOLLOW a symlink swapped in after any lstat check would be followed,
    # so fail closed before touching the filesystem.
    if not _NOFOLLOW:
        raise MaintenanceLockError(
            f"O_NOFOLLOW is unavailable; refusing to open maintenance lock {path}")
    try:
        # Create the parent directory on first use; a file in its place fails here.
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | _NOFOLLOW | _CLOEXEC, _LOCK_MODE)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise MaintenanceLockError(f"maintenance lock path is a symlink: {path}") from exc
        raise MaintenanceLockError(f"cannot open maintenance lock {path}: {exc}") from exc
    try:
        # Only a regular file may serve as the lock; a FIFO or directory is refused.
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise MaintenanceLockError(f"maintenance lock is not a regular file: {path}")
        # Enforce 0600 on a file that already exists with looser permissions.
        if stat.S_IMODE(st.st_mode) != _LOCK_MODE:
            os.fchmod(fd, _LOCK_MODE)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        _close_quietly(fd)
        raise MaintenanceLockBusy(f"maintenance lock is held by another process: {path}") from exc
    except MaintenanceLockError:
        _close_quietly(fd)
        raise
    except OSError as exc:
        _close_quietly(fd)
        raise MaintenanceLockError(f"cannot lock maintenance lock {path}: {exc}") from exc
    except BaseException:
        _close_quietly(fd)
        raise
    return fd


def _close_late_acquisition(task: asyncio.Future) -> None:
    """Done callback for an acquisition whose waiter was cancelled.

    The acquisition thread may still succeed after the waiter is gone. Its fd
    would then never be closed, and the lock would stay held for good. This
    callback closes that fd and logs any unexpected acquisition error.
    """
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        if isinstance(exc, MaintenanceLockBusy):
            log.info("maintenance lock busy after cancellation: %s", exc)
        else:
            log.warning("maintenance lock acquisition failed after cancellation: %s", exc)
        return
    _close_quietly(task.result())


def _log_close_failure(task: asyncio.Future) -> None:
    """Done callback for a close whose waiter was cancelled: log its error so it is not lost."""
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("maintenance lock close failed after cancellation: %s", exc, exc_info=exc)


async def _release(fd: int, surface: bool) -> None:
    """Close ``fd`` in a shielded thread. ``surface`` decides whether a close error is raised.

    On normal exit (``surface=True``) the error is raised, so the caller never sees
    success while the lock may still be held. On an error or cancellation exit the
    body's own exception wins, so the close error is only logged.
    """
    close = asyncio.ensure_future(asyncio.to_thread(_close_fd, fd))
    try:
        await asyncio.shield(close)
    except asyncio.CancelledError:
        # The close thread keeps running; observe its result when it finishes.
        close.add_done_callback(_log_close_failure)
        raise
    except MaintenanceLockError as exc:
        if surface:
            raise
        log.error("maintenance lock close failed during error exit: %s", exc, exc_info=exc)


@asynccontextmanager
async def maintenance_operation_lock(path):
    """Hold the host-local maintenance lock at ``path`` for the whole ``async with`` block.

    Raises ``MaintenanceLockBusy`` at once if another process holds the lock,
    and ``MaintenanceLockError`` if the lock file is invalid or unusable. Both
    fail closed: the block never runs. The fd is closed on normal exit, on an
    exception, and on cancellation inside the block.

    Callers must hold this lock over all of their checks and mutations, and
    the lock covers only cooperating processes on this host. It does not lock
    HA peers or external operators.
    """
    # Run the acquisition as its own task, so a cancelled waiter does not cancel the thread's work.
    acquire = asyncio.ensure_future(asyncio.to_thread(_acquire_sync, Path(path)))
    try:
        fd = await asyncio.shield(acquire)
    except asyncio.CancelledError:
        # The thread may still acquire the lock; close that fd when it finishes.
        acquire.add_done_callback(_close_late_acquisition)
        raise
    try:
        yield
    except BaseException:
        # The body failed or was cancelled; its error stays the one raised.
        await _release(fd, surface=False)
        raise
    # Normal exit: a close failure is raised to the caller.
    await _release(fd, surface=True)

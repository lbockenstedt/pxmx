"""Tests for the host-local maintenance operation lock (``maintenance_lock``).

Real ``fcntl.flock`` on real files under pytest's ``tmp_path``. Contention is
modelled with a second, separately opened fd, which ``flock`` treats as a
competing lock holder. No /var/lib path, no network, no subprocess.
"""
import asyncio
import fcntl
import importlib.util
import os
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"


def _load():
    spec = importlib.util.spec_from_file_location(
        "maintenance_lock_under_test", SRC / "maintenance_lock.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ml = _load()
lock = ml.maintenance_operation_lock


def _can_lock(path: Path) -> bool:
    """Return True when a separately opened fd can take the flock right now; release it at once."""
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(fd)
    return True


async def _acquire_until(path: Path, timeout: float = 5.0) -> None:
    """Acquire then release the lock, retrying while a late acquisition still holds it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            async with lock(path):
                return
        except ml.MaintenanceLockBusy:
            if loop.time() > deadline:
                raise
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_acquire_and_release_creates_0600_regular_file(tmp_path):
    path = tmp_path / "state" / "maint.lock"
    async with lock(path):
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert not _can_lock(path)
    assert _can_lock(path)


@pytest.mark.asyncio
async def test_existing_lock_file_mode_is_corrected_to_0600(tmp_path):
    path = tmp_path / "maint.lock"
    path.write_text("")
    os.chmod(path, 0o644)
    async with lock(path):
        pass
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.asyncio
async def test_contender_fails_closed_immediately(tmp_path):
    path = tmp_path / "maint.lock"
    async with lock(path):
        # A second acquisition must raise at once, never wait for the holder.
        with pytest.raises(ml.MaintenanceLockBusy):
            await asyncio.wait_for(_enter(path), timeout=5)


async def _enter(path):
    async with lock(path):
        pass


@pytest.mark.asyncio
async def test_separately_opened_fd_contends(tmp_path):
    path = tmp_path / "maint.lock"
    async with lock(path):
        other = os.open(path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other)


@pytest.mark.asyncio
async def test_lock_released_on_exception_inside_context(tmp_path):
    path = tmp_path / "maint.lock"
    with pytest.raises(ValueError):
        async with lock(path):
            raise ValueError("boom")
    assert _can_lock(path)


@pytest.mark.asyncio
async def test_lock_released_on_cancellation_inside_context(tmp_path):
    path = tmp_path / "maint.lock"
    inside = asyncio.Event()

    async def holder():
        async with lock(path):
            inside.set()
            await asyncio.Event().wait()  # never set: waits until cancelled

    task = asyncio.create_task(holder())
    await asyncio.wait_for(inside.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert _can_lock(path)
    await _acquire_until(path)


@pytest.mark.asyncio
async def test_cancel_while_acquisition_thread_blocked_then_late_success_closes_fd(
        tmp_path, monkeypatch):
    path = tmp_path / "maint.lock"
    real_acquire = ml._acquire_sync
    entered = threading.Event()
    release = threading.Event()
    closed_late = []

    def slow_acquire(p):
        # Hold the worker thread inside the acquisition until the test releases it.
        entered.set()
        release.wait(10)
        return real_acquire(p)

    real_close = ml._close_fd

    def spy_close(fd):
        closed_late.append(fd)
        real_close(fd)

    monkeypatch.setattr(ml, "_acquire_sync", slow_acquire)
    monkeypatch.setattr(ml, "_close_fd", spy_close)

    async def waiter():
        async with lock(path):
            pass  # pragma: no cover - never reached: cancelled during acquisition

    task = asyncio.create_task(waiter())
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # The thread is still blocked before its open, so no lock is held yet.
    assert not path.exists()
    release.set()

    # The late acquisition succeeds, its done callback closes the fd, and a new
    # contender can take the lock. Only that close releases the flock.
    await _acquire_until(path)
    assert len(closed_late) >= 1


@pytest.mark.asyncio
async def test_acquisition_error_when_parent_is_a_file(tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    with pytest.raises(ml.MaintenanceLockError):
        async with lock(blocker / "maint.lock"):
            pass  # pragma: no cover


@pytest.mark.asyncio
async def test_acquisition_error_when_lock_path_is_a_directory(tmp_path):
    path = tmp_path / "maint.lock"
    path.mkdir()
    with pytest.raises(ml.MaintenanceLockError):
        async with lock(path):
            pass  # pragma: no cover


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFO support")
@pytest.mark.asyncio
async def test_acquisition_error_when_lock_path_is_a_fifo(tmp_path):
    path = tmp_path / "maint.lock"
    os.mkfifo(path)
    with pytest.raises(ml.MaintenanceLockError):
        await asyncio.wait_for(_enter(path), timeout=5)


@pytest.mark.asyncio
async def test_symlink_lock_path_is_refused_and_target_untouched(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("keep")
    path = tmp_path / "maint.lock"
    os.symlink(target, path)
    with pytest.raises(ml.MaintenanceLockError):
        async with lock(path):
            pass  # pragma: no cover
    assert target.read_text() == "keep"


@pytest.mark.asyncio
async def test_unsupported_nofollow_fails_closed_without_touching_filesystem(
        tmp_path, monkeypatch):
    # Platforms without O_NOFOLLOW must refuse outright, not fall back to a
    # check-then-open that a symlink swap could race.
    monkeypatch.setattr(ml, "_NOFOLLOW", 0)
    path = tmp_path / "sub" / "maint.lock"
    with pytest.raises(ml.MaintenanceLockError, match="O_NOFOLLOW"):
        async with lock(path):
            pass  # pragma: no cover
    assert not path.exists()
    assert not (tmp_path / "sub").exists()


@pytest.mark.asyncio
async def test_close_failure_surfaces_on_normal_exit(tmp_path, monkeypatch):
    path = tmp_path / "maint.lock"
    real_close = ml._raw_close

    def failing_close(fd):
        real_close(fd)  # the fd really is closed, so the flock is released
        raise OSError(5, "injected EIO")

    monkeypatch.setattr(ml, "_raw_close", failing_close)
    with pytest.raises(ml.MaintenanceLockError, match="closing"):
        async with lock(path):
            pass
    assert _can_lock(path)


@pytest.mark.asyncio
async def test_close_failure_on_error_exit_keeps_body_error_and_logs(
        tmp_path, monkeypatch, caplog):
    path = tmp_path / "maint.lock"
    real_close = ml._raw_close

    def failing_close(fd):
        real_close(fd)
        raise OSError(5, "injected EIO")

    monkeypatch.setattr(ml, "_raw_close", failing_close)
    with caplog.at_level("ERROR", logger=ml.log.name):
        with pytest.raises(ValueError, match="body"):
            async with lock(tmp_path / "maint.lock"):
                raise ValueError("body")
    assert any("close failed" in r.getMessage() for r in caplog.records)
    assert _can_lock(tmp_path / "maint.lock")


@pytest.mark.asyncio
async def test_close_failure_after_cancel_is_logged_by_shielded_close(
        tmp_path, monkeypatch, caplog):
    path = tmp_path / "maint.lock"
    real_close = ml._raw_close
    close_started = threading.Event()
    release = threading.Event()

    def slow_failing_close(fd):
        # Block inside the shielded close so cancellation lands while it runs.
        close_started.set()
        release.wait(10)
        real_close(fd)
        raise OSError(5, "injected EIO")

    monkeypatch.setattr(ml, "_raw_close", slow_failing_close)
    inside = asyncio.Event()

    async def holder():
        async with lock(path):
            inside.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(holder())
    await asyncio.wait_for(inside.wait(), timeout=5)
    task.cancel()  # cancels the body; cleanup then awaits the blocked close
    assert await asyncio.to_thread(close_started.wait, 5)
    task.cancel()  # cancels the shielded close await itself
    with pytest.raises(asyncio.CancelledError):
        await task
    with caplog.at_level("ERROR", logger=ml.log.name):
        release.set()  # let the close thread finish and fail
        for _ in range(500):
            if any("after cancellation" in r.getMessage() for r in caplog.records):
                break
            await asyncio.sleep(0.01)
    assert any("after cancellation" in r.getMessage() for r in caplog.records)
    assert _can_lock(path)



@pytest.mark.asyncio
async def test_lock_file_is_never_deleted(tmp_path):
    path = tmp_path / "maint.lock"
    async with lock(path):
        ino = path.stat().st_ino
    async with lock(path):
        assert path.stat().st_ino == ino
    assert path.stat().st_ino == ino


@pytest.mark.asyncio
async def test_fd_is_close_on_exec(tmp_path, monkeypatch):
    if not hasattr(os, "O_CLOEXEC"):
        pytest.skip("no O_CLOEXEC on this OS")
    path = tmp_path / "maint.lock"
    seen = []
    real_acquire = ml._acquire_sync

    def spy_acquire(p):
        fd = real_acquire(p)
        seen.append(fd)
        return fd

    monkeypatch.setattr(ml, "_acquire_sync", spy_acquire)
    async with lock(path):
        assert fcntl.fcntl(seen[0], fcntl.F_GETFD) & fcntl.FD_CLOEXEC


# Child process: load the module from its file, take the lock, report it, and
# hold it until stdin reaches EOF. Exiting then releases the lock.
_CHILD = """
import asyncio, importlib.util, sys
spec = importlib.util.spec_from_file_location("ml_child", sys.argv[1])
ml = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ml)

async def main():
    async with ml.maintenance_operation_lock(sys.argv[2]):
        print("LOCKED", flush=True)
        await asyncio.to_thread(sys.stdin.read)

asyncio.run(main())
"""


@pytest.mark.asyncio
async def test_separate_process_holds_then_releases_lock(tmp_path):
    path = tmp_path / "maint.lock"
    script = tmp_path / "child_hold.py"  # helper script lives under tmp_path only
    script.write_text(_CHILD)
    proc = subprocess.Popen(
        [sys.executable, str(script), str(SRC / "maintenance_lock.py"), str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        # Bounded wait for the child to report that it holds the lock.
        ready = await asyncio.wait_for(asyncio.to_thread(proc.stdout.readline), timeout=15)
        assert ready.strip() == "LOCKED"

        # Another process holds it, so this one must fail closed at once.
        with pytest.raises(ml.MaintenanceLockBusy):
            await asyncio.wait_for(_enter(path), timeout=5)

        # Closing the child's stdin lets it exit, which closes its fd and releases the flock.
        proc.stdin.close()
        assert await asyncio.wait_for(asyncio.to_thread(proc.wait, 15), timeout=20) == 0
        await _acquire_until(path)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=15)
        proc.stdout.close()


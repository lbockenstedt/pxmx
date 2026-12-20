"""Durable host-local task-intent store (pve_cmds._save_task_intent and friends).

Fake filesystems only under tmp_path. No pvesh, no Proxmox, no reboot. The
shutdown-journal tests at the bottom are regression checks for the helper that
_save_shutdown now shares with the task store.
"""
import asyncio
import copy
import importlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")
SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_nm")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_nm"] = _pkg


def _load(name):
    """Load a module from agent/src under the synthetic package (same harness as the siblings)."""
    spec = importlib.util.spec_from_file_location(f"pxmx_agent_src_nm.{name}", SRC / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


_load("cs_guard")
pve_cmds = _load("pve_cmds")
# pve_cmds imports maintenance_tasks relatively, so it is already loaded here.
mt = importlib.import_module("pxmx_agent_src_nm.maintenance_tasks")
PveError = pve_cmds.PveError


NODE_NAME = "pve1"


def make_upid(vmid=101, typ="qmigrate", node=NODE_NAME):
    """A well-formed qemu migrate UPID for the given vmid."""
    return f"UPID:{node}:0000ABCD:0001F00E:5F3A2B1C:{typ}:{vmid}:root@pam:"


def rec(upid=None, vmid=101, kind="qemu", action="migrate", node="pve1", ha_released=True):
    """A tracker intent record (upid None for the first save)."""
    return {"version": 1, "node": node, "vmid": vmid, "kind": kind,
            "action": action, "ha_released": ha_released, "upid": upid}


@pytest.fixture
def state(tmp_path, monkeypatch):
    """Point the task store at tmp_path and return the state file path."""
    path = tmp_path / "pve_maintenance_task.json"
    monkeypatch.setattr(pve_cmds, "_TASK_STATE", path)
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", tmp_path / "pve_maintenance_task.lock")
    return path


# --- first intent, UPID update, refusals -------------------------------------

def test_missing_file_loads_none(state):
    assert pve_cmds._load_task_intent() is None


def test_first_intent_is_saved_and_loaded(state):
    pve_cmds._save_task_intent(rec())
    assert pve_cmds._load_task_intent() == rec()
    assert json.loads(state.read_text()) == rec()


def test_valid_upid_update_is_the_one_allowed_transition(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert pve_cmds._load_task_intent() == rec(upid=make_upid())


def test_upid_without_a_saved_intent_is_refused(state):
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert not state.exists()


@pytest.mark.parametrize("second", [
    rec(),                                     # identical duplicate intent
    rec(vmid=102),                             # other guest
    rec(action="stop"),                        # other action
    rec(kind="lxc"),                           # other kind
    rec(node="pve2"),                          # other node
])
def test_second_intent_is_refused_and_file_unchanged(state, second):
    pve_cmds._save_task_intent(rec())
    before = state.read_bytes()
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(second)
    assert state.read_bytes() == before


def test_existing_upid_is_never_replaced(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    before = state.read_bytes()
    other_valid = "UPID:pve1:0000ABCE:0001F00F:5F3A2B1D:qmigrate:101:root@pam:"
    for attempt in (rec(upid=make_upid()),        # same UPID again
                    rec(upid=other_valid),        # a different valid UPID for the same action
                    rec()):                       # an intent over a saved UPID
        with pytest.raises(PveError):
            pve_cmds._save_task_intent(attempt)
    assert state.read_bytes() == before


def test_other_task_upid_is_refused_during_transition(state):
    pve_cmds._save_task_intent(rec())
    before = state.read_bytes()
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec(vmid=102, upid=make_upid(vmid=102)))
    assert state.read_bytes() == before


@pytest.mark.parametrize("bad", [
    rec(ha_released=False),
    rec(action="reboot"),
    rec(kind="vm"),
    rec(upid="not-a-upid"),
    rec(upid=make_upid(typ="hamigrate")),        # HA wrapper UPID
    {**rec(), "extra": 1},
    {k: v for k, v in rec().items() if k != "kind"},
    None,
    "record",
])
def test_invalid_record_is_refused_and_nothing_written(state, bad):
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(bad)
    assert not state.exists()


# --- corrupt or unreadable state fails closed --------------------------------

@pytest.mark.parametrize("text", [
    "{not json",
    "[]",
    "null",
    '"record"',
    json.dumps({"shutdown": [{"vmid": 101, "kind": "qemu"}]}),  # shutdown journal shape
    json.dumps({**rec(), "extra": 1}),
    json.dumps(rec(ha_released=False)),
    json.dumps({"version": 1}),
])
def test_corrupt_or_wrong_shape_state_fails_closed(state, text):
    state.write_text(text)
    before = state.read_bytes()
    with pytest.raises(PveError):
        pve_cmds._load_task_intent()
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec())
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert state.read_bytes() == before


def test_non_utf8_state_fails_closed(state):
    state.write_bytes(b"\xff\xfe\x00garbage")
    with pytest.raises(PveError):
        pve_cmds._load_task_intent()
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec())
    assert state.read_bytes() == b"\xff\xfe\x00garbage"


def test_unreadable_state_fails_closed(state):
    state.mkdir()  # a directory where the file should be: read fails with OSError
    with pytest.raises(PveError):
        pve_cmds._load_task_intent()
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec())
    assert state.is_dir()


# --- serialization across processes -------------------------------------------

def test_second_writer_in_another_process_gets_a_lock_conflict(state, tmp_path):
    lock = tmp_path / "pve_maintenance_task.lock"
    script = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", script, str(lock)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(PveError, match="locked"):
            pve_cmds._save_task_intent(rec())
        assert not state.exists()
    finally:
        holder.kill()
        holder.wait()
    pve_cmds._save_task_intent(rec())  # released: the same write now succeeds
    assert pve_cmds._load_task_intent() == rec()


def test_lock_file_is_persistent_and_not_removed(state, tmp_path):
    pve_cmds._save_task_intent(rec())
    assert (tmp_path / "pve_maintenance_task.lock").exists()


# --- durability: failures keep the previous record ----------------------------

def test_fsync_failure_keeps_previous_record_and_cleans_temp(state, tmp_path, monkeypatch):
    pve_cmds._save_task_intent(rec())
    before = state.read_bytes()

    def boom(fd):
        raise OSError("fsync failed")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "fsync", boom)
        with pytest.raises(PveError):
            pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert state.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pve_maintenance_task.json",
                                                          "pve_maintenance_task.lock"]


def test_replace_failure_keeps_previous_record_and_cleans_temp(state, tmp_path, monkeypatch):
    pve_cmds._save_task_intent(rec())
    before = state.read_bytes()

    def boom(src, dst):
        raise OSError("rename failed")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "replace", boom)
        with pytest.raises(PveError):
            pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert state.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pve_maintenance_task.json",
                                                          "pve_maintenance_task.lock"]


def test_directory_fsync_failure_is_reported_not_hidden(state, monkeypatch):
    """The rename has happened, so the new record may be visible; the caller must see an error."""
    pve_cmds._save_task_intent(rec())
    real_dir_sync = pve_cmds._fsync_dir
    renamed = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        real_replace(src, dst)
        renamed.append(dst)

    def fail_after_rename(path):
        # Fail only the state directory's sync that follows the rename.
        if renamed and Path(path) == state.parent:
            raise OSError("dir fsync failed")
        real_dir_sync(path)

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "replace", tracking_replace)
        m.setattr(pve_cmds, "_fsync_dir", fail_after_rename)
        with pytest.raises(PveError):
            pve_cmds._save_task_intent(rec(upid=make_upid()))
    # The new UPID is visible even though the call failed, so a retry is refused.
    assert pve_cmds._load_task_intent() == rec(upid=make_upid())
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec(upid=make_upid()))


def test_clean_up_touches_only_our_temp_file(state, tmp_path, monkeypatch):
    stale = tmp_path / "pve_maintenance_task.json.other.tmp"
    stale.write_text("someone else's file")
    pve_cmds._save_task_intent(rec())

    def boom(src, dst):
        raise OSError("rename failed")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "replace", boom)
        with pytest.raises(PveError):
            pve_cmds._save_task_intent(rec(upid=make_upid()))
    assert stale.read_text() == "someone else's file"


def ancestors(p):
    """Every directory holding a component of ``p``, root first (what the helper must sync)."""
    return list(reversed(Path(p).parents))


@pytest.fixture
def sync_trace(monkeypatch):
    """Record the directory each _fsync_dir call syncs; the real sync still runs."""
    real = pve_cmds._fsync_dir
    seen = []

    def traced(path):
        seen.append(Path(path))
        real(path)

    monkeypatch.setattr(pve_cmds, "_fsync_dir", traced)
    return seen


def test_each_created_directory_entry_is_synced_in_creation_order(tmp_path, sync_trace):
    base = tmp_path / "a" / "b" / "c"
    pve_cmds._ensure_durable_dirs(base)
    assert base.is_dir()
    # a, b and c are created in tmp_path, a and a/b; every holder is synced root first.
    assert sync_trace == ancestors(base)
    assert tmp_path / "a" in sync_trace and tmp_path / "a" / "b" in sync_trace


def test_already_present_but_unsynced_race_still_syncs_parent_and_ancestors(tmp_path, sync_trace):
    """A concurrent process created a/b and crashed before syncing its entry.

    Our exists() check sees a/b as pre-existing; it must still be synced, along
    with every ancestor, because we cannot tell it was ever made durable.
    """
    base = tmp_path / "a" / "b"
    base.mkdir(parents=True)  # created without any sync: the simulated crashed creator
    pve_cmds._ensure_durable_dirs(base / "c")
    assert sync_trace == ancestors(base / "c")
    assert base in sync_trace  # the requested path's parent
    assert tmp_path / "a" in sync_trace


def test_ancestor_sync_failure_is_raised(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    real = pve_cmds._fsync_dir

    def failing(path):
        if Path(path) == tmp_path:
            raise OSError("sync failed")
        real(path)

    monkeypatch.setattr(pve_cmds, "_fsync_dir", failing)
    with pytest.raises(OSError, match="sync failed"):
        pve_cmds._ensure_durable_dirs(tmp_path / "a")


def test_lock_first_path_syncs_each_directory_it_creates(tmp_path, monkeypatch, sync_trace):
    lock = tmp_path / "x" / "y" / "task.lock"
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", lock)
    os.close(pve_cmds._lock_task_state())
    assert lock.exists()
    assert sync_trace == ancestors(lock.parent)


def test_first_save_on_missing_directory_syncs_creation_before_success(tmp_path, monkeypatch, sync_trace):
    base = tmp_path / "var" / "lib" / "lm"
    monkeypatch.setattr(pve_cmds, "_TASK_STATE", base / "pve_maintenance_task.json")
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", base / "pve_maintenance_task.lock")
    pve_cmds._save_task_intent(rec())
    # The lock-first pass syncs the holders of base; the write's own pass repeats
    # them; then the rename's directory sync runs on base itself.
    assert sync_trace == ancestors(base) + ancestors(base) + [base]
    assert pve_cmds._load_task_intent() == rec()


def test_directory_sync_failure_blocks_save(tmp_path, monkeypatch):
    base = tmp_path / "new" / "lm"
    monkeypatch.setattr(pve_cmds, "_TASK_STATE", base / "t.json")
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", base / "t.lock")
    real = pve_cmds._fsync_dir

    def failing(path):
        if Path(path) == tmp_path / "new":  # the entry for the directory this call created
            raise OSError("sync failed")
        real(path)

    monkeypatch.setattr(pve_cmds, "_fsync_dir", failing)
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec())
    assert not (base / "t.json").exists()
    monkeypatch.setattr(pve_cmds, "_fsync_dir", real)
    # The lock fd was closed on failure, so a later save is not blocked.
    pve_cmds._save_task_intent(rec())
    assert pve_cmds._load_task_intent() == rec()


@pytest.mark.asyncio
async def test_directory_sync_failure_blocks_submit(tmp_path, monkeypatch):
    base = tmp_path / "new" / "lm"
    monkeypatch.setattr(pve_cmds, "_TASK_STATE", base / "t.json")
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", base / "t.lock")
    real = pve_cmds._fsync_dir

    def failing(path):
        if Path(path) == tmp_path / "new":
            raise OSError("sync failed")
        real(path)

    monkeypatch.setattr(pve_cmds, "_fsync_dir", failing)
    submitted = []

    async def persist(record):
        await asyncio.to_thread(pve_cmds._save_task_intent, record)

    async def submit():
        submitted.append(True)
        return make_upid()

    with pytest.raises(PveError):
        await mt.start_maintenance_task(NODE_NAME, 101, "qemu", "migrate", ha_released=True,
                                        persist=persist, submit=submit)
    assert submitted == []


def test_concurrent_creator_is_tolerated_and_its_entry_still_synced(tmp_path, monkeypatch, sync_trace):
    target = tmp_path / "race"
    real_mkdir = os.mkdir

    def racing_mkdir(path, *args, **kwargs):
        if Path(path) == target:
            real_mkdir(path)  # the other writer wins the race
            raise FileExistsError(path)
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(pve_cmds.os, "mkdir", racing_mkdir)
    pve_cmds._ensure_durable_dirs(target)
    assert target.is_dir()
    assert sync_trace == ancestors(target)


def test_file_in_the_way_fails_as_pve_error(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    monkeypatch.setattr(pve_cmds, "_TASK_STATE", blocker / "t.json")
    monkeypatch.setattr(pve_cmds, "_TASK_LOCK", blocker / "t.lock")
    with pytest.raises(PveError):
        pve_cmds._save_task_intent(rec())
    assert blocker.read_text() == "not a directory"


def test_temp_cleanup_failure_is_logged_and_original_error_kept(tmp_path, monkeypatch, caplog):
    path = tmp_path / "state.json"

    def bad_replace(src, dst):
        raise OSError("rename failed")

    def bad_unlink(p):
        raise OSError("unlink denied")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "replace", bad_replace)
        m.setattr(pve_cmds.os, "unlink", bad_unlink)
        with caplog.at_level(logging.WARNING, logger="PxmxAgent"):
            with pytest.raises(OSError, match="rename failed"):
                pve_cmds._write_json_durably(path, {"a": 1})
    assert any("could not remove temp file" in r.getMessage() for r in caplog.records)


def test_task_store_is_separate_from_the_shutdown_journal(state, tmp_path, monkeypatch):
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", tmp_path / "pve_maintenance.json")
    pve_cmds._save_task_intent(rec())
    assert pve_cmds._load_shutdown() == []
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    assert pve_cmds._load_task_intent() == rec()


# --- pre-existing shutdown journal: regression checks -------------------------

@pytest.fixture
def maint(tmp_path, monkeypatch):
    """Point the shutdown journal at tmp_path and return its state file path."""
    path = tmp_path / "pve_maintenance.json"
    monkeypatch.setattr(pve_cmds, "_MAINT_STATE", path)
    return path


def test_shutdown_roundtrip_writes_the_same_json_shape(maint):
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    assert json.loads(maint.read_text()) == {"shutdown": [{"vmid": 200, "kind": "qemu"}]}
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


def test_shutdown_empty_list_removes_the_file(maint):
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])
    pve_cmds._save_shutdown([])
    assert not maint.exists()
    assert pve_cmds._load_shutdown() == []


def test_shutdown_empty_list_with_no_file_is_a_noop(maint):
    pve_cmds._save_shutdown([])
    assert not maint.exists()


def test_shutdown_corrupt_file_still_raises(maint):
    maint.write_text("{bad")
    with pytest.raises(PveError):
        pve_cmds._load_shutdown()


def test_shutdown_failed_replace_keeps_previous_and_removes_temp(maint, tmp_path, monkeypatch):
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])

    def boom(src, dst):
        raise OSError("rename failed")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.os, "replace", boom)
        with pytest.raises(PveError, match="maintenance state not saved"):
            pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}, {"vmid": 201, "kind": "qemu"}])
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pve_maintenance.json"]


def test_shutdown_failed_unlink_raises_pve_error(maint, monkeypatch):
    pve_cmds._save_shutdown([{"vmid": 200, "kind": "qemu"}])

    def boom(self):
        raise PermissionError("denied")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.Path, "unlink", boom)
        with pytest.raises(PveError, match="maintenance state not saved"):
            pve_cmds._save_shutdown([])
    assert pve_cmds._load_shutdown() == [{"vmid": 200, "kind": "qemu"}]


# --- _clear_task_intent: exact, locked, fail-closed removal -------------------

OTHER_UPID = "UPID:pve1:0000ABCE:0001F00F:5F3A2B1D:qmigrate:101:root@pam:"


def _lock_is_free():
    """True when this process can take the task lock right now (no leaked fd or flock)."""
    os.close(pve_cmds._lock_task_state())
    return True


def test_clear_valid_intent_removes_the_file_and_syncs_the_directory(state, sync_trace):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    sync_trace.clear()
    pve_cmds._clear_task_intent(rec(upid=make_upid()))
    assert not state.exists()
    assert pve_cmds._load_task_intent() is None
    assert sync_trace[-1] == state.parent  # the removal is synced last


def test_write_after_clear_is_possible(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    pve_cmds._clear_task_intent(rec(upid=make_upid()))
    pve_cmds._save_task_intent(rec(vmid=102))  # a fresh first intent for another guest
    assert pve_cmds._load_task_intent() == rec(vmid=102)


def test_clear_without_upid_is_refused_and_file_unchanged(state):
    pve_cmds._save_task_intent(rec())
    before = state.read_bytes()
    with pytest.raises(PveError, match="no UPID"):
        pve_cmds._clear_task_intent(rec())
    assert state.read_bytes() == before


@pytest.mark.parametrize("bad", [
    rec(ha_released=False),
    rec(upid="not-a-upid"),
    {**rec(upid=make_upid()), "extra": 1},
    None,
    "record",
])
def test_clear_invalid_expected_is_refused_and_file_unchanged(state, bad):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    before = state.read_bytes()
    with pytest.raises(PveError):
        pve_cmds._clear_task_intent(bad)
    assert state.read_bytes() == before


@pytest.mark.parametrize("other", [
    rec(upid=OTHER_UPID),                                   # same action, different UPID
    rec(vmid=102, upid=make_upid(vmid=102)),                # other guest
    rec(action="stop", upid=make_upid(typ="qmstop")),       # other action
])
def test_clear_mismatch_is_refused_and_file_unchanged(state, other):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    before = state.read_bytes()
    with pytest.raises(PveError, match="changed"):
        pve_cmds._clear_task_intent(other)
    assert state.read_bytes() == before


def test_clear_missing_journal_is_refused(state):
    with pytest.raises(PveError, match="no task intent"):
        pve_cmds._clear_task_intent(rec(upid=make_upid()))
    assert not state.exists()


def test_clear_twice_second_call_is_refused(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    pve_cmds._clear_task_intent(rec(upid=make_upid()))
    with pytest.raises(PveError, match="no task intent"):
        pve_cmds._clear_task_intent(rec(upid=make_upid()))


@pytest.mark.parametrize("text", ["{not json", "[]", json.dumps({"version": 1})])
def test_clear_corrupt_journal_is_refused_and_file_unchanged(state, text):
    state.write_text(text)
    before = state.read_bytes()
    with pytest.raises(PveError):
        pve_cmds._clear_task_intent(rec(upid=make_upid()))
    assert state.read_bytes() == before


def test_clear_lock_contention_is_refused_and_file_kept(state, tmp_path):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    lock = tmp_path / "pve_maintenance_task.lock"
    script = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('ready', flush=True)\n"
        "time.sleep(30)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", script, str(lock)],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "ready"
        with pytest.raises(PveError, match="locked"):
            pve_cmds._clear_task_intent(rec(upid=make_upid()))
        assert state.exists()
    finally:
        holder.kill()
        holder.wait()
    pve_cmds._clear_task_intent(rec(upid=make_upid()))  # released: the clear now succeeds
    assert not state.exists()


def test_clear_unlink_failure_is_refused_keeps_file_and_releases_lock(state, monkeypatch):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    before = state.read_bytes()

    def boom(self):
        raise PermissionError("denied")

    with monkeypatch.context() as m:
        m.setattr(pve_cmds.Path, "unlink", boom)
        with pytest.raises(PveError, match="not cleared"):
            pve_cmds._clear_task_intent(rec(upid=make_upid()))
    assert state.read_bytes() == before
    assert _lock_is_free()


def test_clear_directory_fsync_failure_is_reported_as_uncertain(state, monkeypatch):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    real = pve_cmds._fsync_dir

    def failing(path):
        # Fail only the sync that follows the unlink; earlier lock-path syncs pass.
        if Path(path) == state.parent and not state.exists():
            raise OSError("dir fsync failed")
        real(path)

    monkeypatch.setattr(pve_cmds, "_fsync_dir", failing)
    with pytest.raises(PveError, match="uncertain"):
        pve_cmds._clear_task_intent(rec(upid=make_upid()))
    # The unlink already happened, so the record is gone even though the call failed.
    assert not state.exists()
    assert _lock_is_free()


def test_clear_releases_lock_on_every_refusal(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    for bad in (rec(), rec(upid=OTHER_UPID), None):
        with pytest.raises(PveError):
            pve_cmds._clear_task_intent(bad)
        assert _lock_is_free()


def test_stale_clear_never_removes_a_newer_record(state):
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=make_upid()))
    stale = rec(upid=make_upid())
    pve_cmds._clear_task_intent(stale)
    # A newer task is recorded after the first one was cleared.
    pve_cmds._save_task_intent(rec())
    pve_cmds._save_task_intent(rec(upid=OTHER_UPID))
    before = state.read_bytes()
    with pytest.raises(PveError, match="changed"):
        pve_cmds._clear_task_intent(stale)  # the old record no longer matches
    assert state.read_bytes() == before
    assert pve_cmds._load_task_intent() == rec(upid=OTHER_UPID)


@pytest.fixture
def ha_state(state, tmp_path, monkeypatch):
    """Keep the HA recovery journal and its shared lock in the temporary directory."""
    path = tmp_path / "pve_ha_recovery.json"
    monkeypatch.setattr(pve_cmds, "_HA_RECOVERY_STATE", path)
    return path


def ha_record():
    """A planned HA recovery record."""
    return {
        "version": 1, "node": "pve1",
        "boot_id": "238fb6b5-4323-4afd-961a-7aa61d8e0237",
        "new_boot_id": None, "phase": "preparing",
        "resources": [{"sid": "vm:101", "original_state": None,
                       "state_present": False, "digest": "abc", "phase": "planned"}],
    }


def test_ha_recovery_store_persists_one_transition_at_a_time(ha_state):
    recovery = importlib.import_module("pxmx_agent_src_nm.ha_recovery")
    first = ha_record()
    pve_cmds._save_ha_recovery(None, first)
    pending = recovery.advance_resource(first, "vm:101", "stop_pending", digest="abc")
    pve_cmds._save_ha_recovery(first, pending)
    assert pve_cmds._load_ha_recovery() == pending
    with pytest.raises(PveError, match="changed"):
        pve_cmds._save_ha_recovery(first, pending)
    assert json.loads(ha_state.read_text()) == pending


def test_ha_recovery_corrupt_file_never_looks_empty(ha_state):
    ha_state.write_text("{bad")
    with pytest.raises(PveError, match="invalid"):
        pve_cmds._load_ha_recovery()
    with pytest.raises(PveError):
        pve_cmds._save_ha_recovery(None, ha_record())
    assert ha_state.read_text() == "{bad"


def test_ha_recovery_store_rejects_skipped_and_stale_updates(ha_state):
    first = ha_record()
    pve_cmds._save_ha_recovery(None, first)
    skipped = copy.deepcopy(first)
    skipped["resources"][0]["phase"] = "ignored"
    with pytest.raises(PveError, match="transition invalid"):
        pve_cmds._save_ha_recovery(first, skipped)
    with pytest.raises(PveError, match="changed"):
        pve_cmds._save_ha_recovery(None, first)
    assert pve_cmds._load_ha_recovery() == first


def test_ha_recovery_clear_requires_exact_completed_record(ha_state):
    recovery = importlib.import_module("pxmx_agent_src_nm.ha_recovery")
    value = ha_record()
    pve_cmds._save_ha_recovery(None, value)
    with pytest.raises(PveError, match="incomplete"):
        pve_cmds._clear_ha_recovery(value)
    for phase in ("stop_pending", "stopped", "ignore_pending", "ignored"):
        new = recovery.advance_resource(value, "vm:101", phase, digest="abc")
        pve_cmds._save_ha_recovery(value, new)
        value = new
    new = recovery.arm_reboot(value)
    pve_cmds._save_ha_recovery(value, new)
    value = new
    new = recovery.mark_reboot_dispatch(value)
    pve_cmds._save_ha_recovery(value, new)
    value = new
    new = recovery.confirm_reboot(value, "412cd0c1-bc61-442b-8b2e-fb37b743ac11")
    pve_cmds._save_ha_recovery(value, new)
    value = new
    for phase in ("start_pending", "started", "restore_pending", "restored"):
        new = recovery.advance_resource(value, "vm:101", phase, digest="def")
        pve_cmds._save_ha_recovery(value, new)
        value = new
    new = recovery.complete_recovery(value)
    pve_cmds._save_ha_recovery(value, new)
    changed = copy.deepcopy(new)
    changed["resources"][0]["digest"] = "different"
    with pytest.raises(PveError, match="changed"):
        pve_cmds._clear_ha_recovery(changed)
    pve_cmds._clear_ha_recovery(new)
    assert pve_cmds._load_ha_recovery() is None


def test_ha_recovery_failed_write_keeps_previous_state(ha_state, monkeypatch):
    recovery = importlib.import_module("pxmx_agent_src_nm.ha_recovery")
    first = ha_record()
    pve_cmds._save_ha_recovery(None, first)
    pending = recovery.advance_resource(first, "vm:101", "stop_pending", digest="abc")

    def fail(_src, _dst):
        """Simulate a failed atomic replacement."""
        raise OSError("rename failed")

    monkeypatch.setattr(pve_cmds.os, "replace", fail)
    with pytest.raises(PveError, match="not saved"):
        pve_cmds._save_ha_recovery(first, pending)
    assert pve_cmds._load_ha_recovery() == first


@pytest.mark.parametrize("corrupt", [False, True])
def test_ha_recovery_blocks_other_maintenance_and_reboots(ha_state, monkeypatch, corrupt):
    if corrupt:
        ha_state.write_text("{bad")
    else:
        pve_cmds._save_ha_recovery(None, ha_record())
    calls = []

    async def topology():
        """Report a clustered local node."""
        return "pve1", True

    async def members():
        """Report cluster members."""
        return ["pve1", "pve2"]

    async def no_drain():
        """Report no active OS-update drain."""
        return False

    async def unexpected(*args, **kwargs):
        """Record an unexpected external action."""
        calls.append((args, kwargs))
        raise AssertionError("an external action must not run")

    monkeypatch.setattr(pve_cmds, "_maintenance_topology", topology)
    monkeypatch.setattr(pve_cmds, "cluster_node_names", members)
    monkeypatch.setattr(pve_cmds, "_os_update_drain_pending", no_drain)
    monkeypatch.setattr(pve_cmds, "_drain_task", None)
    monkeypatch.setattr(pve_cmds, "_drain_abort", False)
    monkeypatch.setattr(pve_cmds, "_run", unexpected)
    for action in ("enable", "disable", "status"):
        result = asyncio.run(pve_cmds.node_maintenance(action))
        assert result["status"] == "ERROR" and "HA recovery" in result["message"]
    for enable in (True, False):
        result = asyncio.run(pve_cmds.set_ha_node_maintenance("pve2", enable))
        assert result["status"] == "ERROR" and "HA recovery" in result["message"]
    result = asyncio.run(pve_cmds.reboot_ha_node("pve2", unexpected))
    assert result["status"] == "ERROR" and "HA recovery" in result["message"]
    assert not calls

"""Behavioural tests for maintenance_tasks (fake callbacks only; no Proxmox, no I/O)."""
import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "maintenance_tasks_under_test",
    Path(__file__).resolve().parent.parent / "src" / "maintenance_tasks.py")
mt = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mt)

NODE = "pve1"
VMID = 101
# Expected Proxmox worker types, written out here so the test does not just
# echo the module's own table.
WORKER = {
    ("qemu", "migrate"): "qmigrate", ("qemu", "shutdown"): "qmshutdown",
    ("qemu", "stop"): "qmstop", ("qemu", "start"): "qmstart",
    ("lxc", "migrate"): "vzmigrate", ("lxc", "shutdown"): "vzshutdown",
    ("lxc", "stop"): "vzstop", ("lxc", "start"): "vzstart",
}
COMBOS = sorted(WORKER)
# HA wrapper worker types: a UPID of these must never validate or classify.
HA_TYPES = ("hastop", "hastart", "hamigrate", "harelocate", "hastate")


def make_upid(node=NODE, vmid=VMID, typ="qmigrate", user="root@pam"):
    """A well-formed Proxmox UPID; defaults to a qemu migrate task."""
    return f"UPID:{node}:0000ABCD:0001F00E:5F3A2B1C:{typ}:{vmid}:{user}:"


def upid_for(kind="qemu", action="migrate", **kw):
    """A well-formed UPID with the worker type for (kind, action)."""
    return make_upid(typ=WORKER[(kind, action)], **kw)


class Recorder:
    """Fake persist/submit pair that logs call order and can be told to fail."""

    def __init__(self, upid=None, submit_exc=None, persist_fail_on=()):
        self.events = []
        self.records = []
        self.upid = make_upid() if upid is None else upid
        self.submit_exc = submit_exc
        self.persist_fail_on = set(persist_fail_on)  # 1-based persist call numbers
        self.persist_calls = 0

    async def persist(self, record):
        """Store a copy of the record, or raise on a call number told to fail."""
        self.persist_calls += 1
        self.events.append("persist")
        if self.persist_calls in self.persist_fail_on:
            raise OSError("disk full")
        self.records.append(json.loads(json.dumps(record)))

    async def submit(self):
        """Return the configured UPID, or raise the configured exception."""
        self.events.append("submit")
        if self.submit_exc is not None:
            raise self.submit_exc
        return self.upid


def saved(upid=None, node=NODE, vmid=VMID, kind="qemu", action="migrate", ha_released=True):
    """A saved intent record with the given UPID (None for intent-only)."""
    return {"version": 1, "node": node, "vmid": vmid, "kind": kind,
            "action": action, "ha_released": ha_released, "upid": upid}


def reply(**data):
    """A decoded task-status object as pvesh returns it (no REST envelope)."""
    base = {"upid": make_upid(), "node": NODE, "id": str(VMID),
            "status": "running", "type": "qmigrate"}
    base.update(data)
    return base


# --- submission ----------------------------------------------------------

async def run(rec, kind="qemu", action="migrate", node=NODE, vmid=VMID, ha_released=True):
    """Call start_maintenance_task with the recorder's fake callbacks."""
    return await mt.start_maintenance_task(node, vmid, kind, action, ha_released=ha_released,
                                           persist=rec.persist, submit=rec.submit)


@pytest.mark.asyncio
async def test_normal_submission_persists_intent_then_upid():
    rec = Recorder()
    upid = await run(rec)
    assert upid == make_upid()
    assert rec.records == [saved(), saved(upid=upid)]
    assert rec.records[0]["upid"] is None
    assert rec.records[0]["version"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,action", COMBOS)
async def test_each_kind_and_action_accepts_its_own_worker_type(kind, action):
    rec = Recorder(upid=upid_for(kind, action))
    upid = await run(rec, kind=kind, action=action)
    assert upid == upid_for(kind, action)
    assert rec.records[-1] == saved(upid=upid, kind=kind, action=action)


@pytest.mark.asyncio
async def test_intent_is_persisted_before_submit():
    rec = Recorder(upid=upid_for("lxc", "stop"))
    await run(rec, kind="lxc", action="stop")
    assert rec.events == ["persist", "submit", "persist"]


@pytest.mark.asyncio
async def test_no_submit_when_first_persist_fails():
    rec = Recorder(persist_fail_on={1})
    with pytest.raises(OSError):
        await run(rec, action="shutdown")
    assert "submit" not in rec.events
    assert rec.records == []


@pytest.mark.asyncio
async def test_submit_exception_propagates_and_keeps_intent():
    rec = Recorder(submit_exc=RuntimeError("proxmox 500"))
    with pytest.raises(RuntimeError, match="proxmox 500"):
        await run(rec, action="start")
    # Only the intent was saved; nothing was cleared and no success was invented.
    assert rec.records == [saved(action="start")]
    assert rec.persist_calls == 1


@pytest.mark.asyncio
async def test_submit_cancellation_propagates_and_keeps_intent():
    rec = Recorder(submit_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await run(rec)
    assert rec.records == [saved()]


@pytest.mark.asyncio
async def test_failed_upid_persist_propagates_without_success():
    rec = Recorder(persist_fail_on={2})
    with pytest.raises(OSError):
        await run(rec)
    # The intent with upid None is still the saved state; submit ran once.
    assert rec.events == ["persist", "submit", "persist"]
    assert rec.records == [saved()]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    "not-a-upid",
    make_upid(node="pve2"),
    make_upid(vmid=102),
    make_upid(typ=""),
    make_upid(user=""),
    make_upid(user="root/pam"),
    make_upid(user="root pam"),
    make_upid(user="root\tpam"),
    make_upid(user="root\x01pam"),
    make_upid(typ="qmi\x07grate"),
    make_upid(user="rö\xf6t@pam"),
    "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam",  # no trailing colon
    "UPID:pve1:0000ABCD:0001F00E:qmigrate:101:root@pam:",  # only two hex fields
    "UPID:pve1:0000ABCG:0001F00E:5F3A2B1C:qmigrate:101:root@pam:",  # non-hex pid
    "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:\n",  # trailing junk
    "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam: ",
    "UPID:pve1:0000ABCD::5F3A2B1C:qmigrate:101:root@pam:",  # empty hex field
    None,
    123,
])
async def test_invalid_upid_from_submit_is_rejected(bad):
    rec = Recorder()
    rec.upid = bad  # set after construction: Recorder(upid=None) would fall back to a valid UPID
    with pytest.raises(ValueError):
        await run(rec)
    # Only the intent was persisted; the bad UPID was never saved or returned.
    assert rec.records == [saved()]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,action,other", [
    (c[0], c[1], o) for c in COMBOS for o in COMBOS if o != c])
async def test_upid_of_a_different_action_or_kind_is_rejected(kind, action, other):
    """A UPID of another action (or kind) on the same VM must not mark this action done."""
    rec = Recorder(upid=upid_for(*other))
    with pytest.raises(ValueError):
        await run(rec, kind=kind, action=action)
    assert rec.records == [saved(kind=kind, action=action)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ha_type", HA_TYPES)
async def test_ha_wrapper_upid_is_rejected(ha_type):
    rec = Recorder(upid=make_upid(typ=ha_type))
    with pytest.raises(ValueError):
        await run(rec)
    assert rec.records == [saved()]


@pytest.mark.asyncio
@pytest.mark.parametrize("ha_released", [False, None, 0, 1, "yes", "true"])
async def test_guest_not_out_of_ha_is_refused_before_any_callback(ha_released):
    rec = Recorder()
    with pytest.raises(ValueError):
        await run(rec, ha_released=ha_released)
    assert rec.events == []


@pytest.mark.asyncio
async def test_user_with_api_token_bang_is_accepted():
    rec = Recorder(upid=make_upid(user="root@pam!tok"))
    upid = await run(rec)
    assert upid == make_upid(user="root@pam!tok")


@pytest.mark.asyncio
@pytest.mark.parametrize("node,vmid,kind,action", [
    (NODE, True, "qemu", "migrate"),       # bool is not an int
    (NODE, 0, "qemu", "migrate"),
    (NODE, -5, "qemu", "migrate"),
    (NODE, "101", "qemu", "migrate"),
    (NODE, 101.0, "qemu", "migrate"),
    ("pve1\n", VMID, "qemu", "migrate"),   # trailing newline must not pass
    ("pve 1", VMID, "qemu", "migrate"),
    ("pve/1", VMID, "qemu", "migrate"),
    ("", VMID, "qemu", "migrate"),
    (NODE, VMID, "vm", "migrate"),
    (NODE, VMID, "qemu", "delete"),
    (NODE, VMID, "qemu", "reboot"),
    (NODE, VMID, "qemu", "hamigrate"),     # HA wrapper names are not actions
])
async def test_invalid_identity_is_rejected_before_any_callback(node, vmid, kind, action):
    rec = Recorder()
    with pytest.raises(ValueError):
        await run(rec, kind=kind, action=action, node=node, vmid=vmid)
    assert rec.events == []


# --- classification ------------------------------------------------------

def test_running_reply_is_running():
    assert mt.classify_task_status(saved(make_upid()), reply(status="running")) == "running"


def test_stopped_ok_is_success():
    r = reply(status="stopped", exitstatus="OK")
    assert mt.classify_task_status(saved(make_upid()), r) == "success"


@pytest.mark.parametrize("exit_value", [
    "migration aborted", "ERROR", "OK ", "ok", "connection refused", "0",
])
def test_stopped_nonblank_nonok_exit_is_failed(exit_value):
    r = reply(status="stopped", exitstatus=exit_value)
    assert mt.classify_task_status(saved(make_upid()), r) == "failed"


@pytest.mark.parametrize("exit_value", ["", " ", "\t", "\n", " \t\r\n "])
def test_blank_exitstatus_is_unknown_not_failed(exit_value):
    r = reply(status="stopped", exitstatus=exit_value)
    assert mt.classify_task_status(saved(make_upid()), r) == "unknown"


@pytest.mark.parametrize("r", [
    reply(status="stopped"),                       # exitstatus missing
    reply(status="stopped", exitstatus=None),
    reply(status="stopped", exitstatus=0),         # not a string
    reply(status="stopped", exitstatus=["OK"]),
    reply(status="weird"),
    reply(status=None),
    {k: v for k, v in reply().items() if k != "status"},  # no status field
])
def test_unrecognised_status_is_unknown(r):
    assert mt.classify_task_status(saved(make_upid()), r) == "unknown"


def test_intent_without_upid_is_always_unknown():
    # Even a perfectly good running reply cannot identify a task without a UPID.
    assert mt.classify_task_status(saved(None), reply(status="running")) == "unknown"


@pytest.mark.parametrize("r", [
    {"data": reply(status="stopped", exitstatus="OK")},   # REST envelope
    {"data": reply(status="running")},
    {"data": None},
    {**reply(status="stopped", exitstatus="OK"), "data": {}},  # envelope key on a direct object
])
def test_rest_envelope_fails_closed(r):
    assert mt.classify_task_status(saved(make_upid()), r) == "unknown"


@pytest.mark.parametrize("r", [
    None,
    "running",
    ["running"],
    0,
    {},
])
def test_missing_or_malformed_reply_is_unknown(r):
    assert mt.classify_task_status(saved(make_upid()), r) == "unknown"


@pytest.mark.parametrize("override", [
    {"upid": make_upid(vmid=102)},
    {"upid": make_upid(user="other@pam")},
    {"upid": make_upid(node="pve2")},
    {"upid": "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:X"},
    {"upid": None},
    {"node": "pve2"},
    {"node": None},
    {"id": "102"},
    {"id": 102},
    {"id": True},                  # bool is not a vmid
    {"id": None},
    {"id": "101 "},
])
def test_mismatched_identity_in_reply_is_unknown(override):
    r = reply(status="stopped", exitstatus="OK", **override)
    assert mt.classify_task_status(saved(make_upid()), r) == "unknown"


@pytest.mark.parametrize("kind,action", COMBOS)
def test_reply_type_must_equal_the_upid_type(kind, action):
    """Only this kind/action's own worker type may classify; any other type is unknown."""
    up = upid_for(kind, action)
    rec = saved(up, kind=kind, action=action)
    good = reply(upid=up, status="stopped", exitstatus="OK", type=WORKER[(kind, action)])
    assert mt.classify_task_status(rec, good) == "success"
    for other in COMBOS:
        if other == (kind, action):
            continue
        bad = reply(upid=up, status="stopped", exitstatus="OK", type=WORKER[other])
        assert mt.classify_task_status(rec, bad) == "unknown", other
    for ha_type in HA_TYPES:
        bad = reply(upid=up, status="stopped", exitstatus="OK", type=ha_type)
        assert mt.classify_task_status(rec, bad) == "unknown", ha_type


def test_integer_id_matching_vmid_is_accepted():
    r = reply(status="running", id=VMID)
    assert mt.classify_task_status(saved(make_upid()), r) == "running"


def test_record_saved_with_different_node_is_compared_to_reply_node():
    rec = saved(make_upid(node="pve2"), node="pve2")
    r = reply(status="stopped", exitstatus="OK", upid=make_upid(node="pve2"), node="pve2")
    assert mt.classify_task_status(rec, r) == "success"


def test_api_token_user_is_accepted_in_classification():
    up = make_upid(user="root@pam!tok")
    assert mt.classify_task_status(saved(up), reply(upid=up, status="running")) == "running"


@pytest.mark.parametrize("bad_record", [
    {**saved(), "extra": 1},                       # extra key
    {k: v for k, v in saved().items() if k != "kind"},  # missing key
    {k: v for k, v in saved().items() if k != "ha_released"},
    {**saved(), "version": 2},
    {**saved(), "version": True},
    {**saved(), "vmid": True},
    {**saved(), "node": "pve 1"},
    {**saved(), "action": "reboot"},
    {**saved(), "kind": "vm"},
    {**saved(make_upid(vmid=999))},                # upid for another vmid
    {**saved(make_upid(node="pve9"))},             # upid for another node
    {**saved(upid_for("qemu", "stop"))},           # stop UPID saved against a migrate intent
    {**saved(upid_for("lxc", "migrate"))},         # lxc UPID saved against a qemu intent
    {**saved(make_upid(typ="hamigrate"))},         # HA wrapper UPID
    {**saved(make_upid(typ="hastop"))},
    {**saved(), "ha_released": False},
    {**saved(), "ha_released": "yes"},
    {**saved(), "upid": "not-a-upid"},
    None,
    "record",
])
def test_invalid_record_raises(bad_record):
    with pytest.raises(ValueError):
        mt.classify_task_status(bad_record, reply(status="running"))


def test_saved_intent_is_json_safe():
    rec = saved(make_upid())
    assert json.loads(json.dumps(rec)) == rec


def test_classifier_is_pure_and_does_not_mutate_inputs():
    rec = saved(make_upid())
    r = reply(status="stopped", exitstatus="OK")
    before = json.dumps([rec, r], sort_keys=True)
    assert mt.classify_task_status(rec, r) == "success"
    assert json.dumps([rec, r], sort_keys=True) == before


# --- await_maintenance_task (async completion, fake callbacks only) -------

OK_REPLY = {"status": "stopped", "exitstatus": "OK"}


class Fakes:
    """Harmless async fakes for the completion helper; they log every call."""

    def __init__(self, replies=(), verify_result=True, verify_exc=None,
                 read_exc=None, sleep_exc=None, clear_exc=None):
        self.replies = list(replies)  # one reply per poll, in order
        self.verify_result = verify_result
        self.verify_exc = verify_exc
        self.read_exc = read_exc
        self.sleep_exc = sleep_exc
        self.clear_exc = clear_exc
        self.reads = []
        self.sleeps = 0
        self.verifies = []
        self.clears = []

    async def read_status(self, upid):
        """Return the next scripted reply, or raise the configured exception."""
        self.reads.append(upid)
        if self.read_exc is not None:
            raise self.read_exc
        return self.replies.pop(0)

    async def sleep(self):
        """Count a sleep; raise the configured exception if one is set."""
        self.sleeps += 1
        if self.sleep_exc is not None:
            raise self.sleep_exc

    async def verify_postconditions(self, rec):
        """Record the record it was given and return the configured result."""
        self.verifies.append(rec)
        if self.verify_exc is not None:
            raise self.verify_exc
        return self.verify_result

    async def clear(self, rec):
        """Record the record it was given; raise if configured to fail."""
        self.clears.append(rec)
        if self.clear_exc is not None:
            raise self.clear_exc


async def complete(rec, fakes, attempts=3):
    """Call await_maintenance_task with the fakes' callbacks."""
    return await mt.await_maintenance_task(
        rec, read_status=fakes.read_status, verify_postconditions=fakes.verify_postconditions,
        clear=fakes.clear, sleep=fakes.sleep, attempts=attempts)


@pytest.mark.asyncio
async def test_running_then_success_verifies_and_clears_once():
    f = Fakes(replies=[reply(status="running"), reply(**OK_REPLY)])
    assert await complete(saved(make_upid()), f) == "success"
    assert f.reads == [make_upid(), make_upid()]
    assert f.sleeps == 1
    assert f.verifies == [saved(make_upid())]
    assert f.clears == [saved(make_upid())]


@pytest.mark.asyncio
async def test_unknown_then_success_completes():
    f = Fakes(replies=[{}, reply(**OK_REPLY)])  # {} is unknown: no matching identity
    assert await complete(saved(make_upid()), f) == "success"
    assert f.sleeps == 1
    assert len(f.clears) == 1


@pytest.mark.asyncio
async def test_timeout_is_uncertain_and_sleeps_only_between_polls():
    f = Fakes(replies=[reply(status="running")] * 3)
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await complete(saved(make_upid()), f, attempts=3)
    assert len(f.reads) == 3
    assert f.sleeps == 2  # no sleep after the last poll
    assert f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_single_attempt_timeout_never_sleeps():
    f = Fakes(replies=[{}])
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await complete(saved(make_upid()), f, attempts=1)
    assert f.sleeps == 0 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_failed_task_raises_failed_and_leaves_journal_untouched():
    f = Fakes(replies=[reply(status="running"), reply(status="stopped", exitstatus="migration aborted")])
    with pytest.raises(mt.MaintenanceTaskFailed):
        await complete(saved(make_upid()), f)
    assert len(f.reads) == 2
    assert f.sleeps == 1  # the one sleep before the second poll only
    assert f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_failed_on_first_poll_has_no_sleep():
    f = Fakes(replies=[reply(status="stopped", exitstatus="ERROR")])
    with pytest.raises(mt.MaintenanceTaskFailed):
        await complete(saved(make_upid()), f)
    assert f.sleeps == 0 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_missing_upid_is_refused_before_any_callback():
    f = Fakes(replies=[reply(**OK_REPLY)])
    with pytest.raises(ValueError):
        await complete(saved(None), f)
    assert f.reads == [] and f.sleeps == 0 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
@pytest.mark.parametrize("attempts", [0, -1, True, False, 1.0, "3", None])
async def test_invalid_attempts_is_refused_before_any_callback(attempts):
    f = Fakes(replies=[reply(**OK_REPLY)])
    with pytest.raises(ValueError):
        await complete(saved(make_upid()), f, attempts=attempts)
    assert f.reads == [] and f.sleeps == 0 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_invalid_record_is_refused_before_any_callback():
    f = Fakes(replies=[reply(**OK_REPLY)])
    with pytest.raises(ValueError):
        await complete({**saved(make_upid()), "action": "reboot"}, f)
    assert f.reads == [] and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"upid": make_upid(vmid=102)},
    {"upid": make_upid(user="other@pam")},
    {"node": "pve2"},
    {"id": "102"},
    {"id": True},
    {"type": "vzmigrate"},          # another kind's worker type
    {"type": "hamigrate"},          # HA wrapper type
])
async def test_wrong_task_identity_never_completes(override):
    f = Fakes(replies=[reply(**{**OK_REPLY, **override})])
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await complete(saved(make_upid()), f, attempts=1)
    assert f.verifies == [] and f.clears == []


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [False, None, 0, 1, "yes", "True", [True], {"ok": True}])
async def test_postcondition_that_is_not_exactly_true_is_uncertain(result):
    f = Fakes(replies=[reply(**OK_REPLY)], verify_result=result)
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await complete(saved(make_upid()), f)
    assert len(f.verifies) == 1
    assert f.clears == []


@pytest.mark.asyncio
async def test_postcondition_true_is_required_to_clear():
    f = Fakes(replies=[reply(**OK_REPLY)], verify_result=True)
    assert await complete(saved(make_upid()), f) == "success"
    assert len(f.clears) == 1


@pytest.mark.asyncio
async def test_read_status_failure_propagates_and_stops():
    f = Fakes(read_exc=OSError("pvesh timed out"))
    with pytest.raises(OSError, match="pvesh"):
        await complete(saved(make_upid()), f)
    assert f.sleeps == 0 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_read_status_cancellation_propagates_and_stops():
    f = Fakes(replies=[reply(status="running")])
    f.read_status = _cancel_on_second_read(f)
    with pytest.raises(asyncio.CancelledError):
        await complete(saved(make_upid()), f)
    assert f.sleeps == 1 and f.verifies == [] and f.clears == []


def _cancel_on_second_read(f):
    """A read_status that returns running once, then raises CancelledError."""
    calls = []

    async def read_status(upid):
        calls.append(upid)
        if len(calls) > 1:
            raise asyncio.CancelledError()
        return reply(status="running")
    return read_status


@pytest.mark.asyncio
async def test_sleep_failure_propagates_without_another_poll():
    f = Fakes(replies=[reply(status="running"), reply(**OK_REPLY)], sleep_exc=RuntimeError("loop closed"))
    with pytest.raises(RuntimeError, match="loop closed"):
        await complete(saved(make_upid()), f)
    assert len(f.reads) == 1 and f.verifies == [] and f.clears == []


@pytest.mark.asyncio
async def test_verify_failure_propagates_and_never_clears():
    f = Fakes(replies=[reply(**OK_REPLY)], verify_exc=RuntimeError("HA query failed"))
    with pytest.raises(RuntimeError, match="HA query"):
        await complete(saved(make_upid()), f)
    assert len(f.verifies) == 1 and f.clears == []


@pytest.mark.asyncio
async def test_verify_cancellation_propagates_and_never_clears():
    f = Fakes(replies=[reply(**OK_REPLY)], verify_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await complete(saved(make_upid()), f)
    assert f.clears == []


@pytest.mark.asyncio
async def test_clear_failure_propagates_after_one_clear_attempt():
    f = Fakes(replies=[reply(**OK_REPLY)], clear_exc=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        await complete(saved(make_upid()), f)
    assert len(f.verifies) == 1 and len(f.clears) == 1


@pytest.mark.asyncio
async def test_clear_cancellation_propagates():
    f = Fakes(replies=[reply(**OK_REPLY)], clear_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await complete(saved(make_upid()), f)
    assert len(f.clears) == 1


@pytest.mark.asyncio
async def test_callbacks_mutating_their_copy_do_not_change_the_original():
    original = saved(make_upid())
    before = json.dumps(original, sort_keys=True)
    f = Fakes(replies=[reply(**OK_REPLY)])

    async def verify(rec):
        """Mutate the copy it is given, then pass."""
        f.verifies.append(rec)
        rec["upid"] = None
        rec["vmid"] = 999
        return True

    async def clear(rec):
        """Record a snapshot of the copy it is given, then mutate the copy."""
        f.clears.append(json.loads(json.dumps(rec)))
        rec["ha_released"] = False
        rec.clear()

    assert await mt.await_maintenance_task(
        original, read_status=f.read_status, verify_postconditions=verify,
        clear=clear, sleep=f.sleep, attempts=1) == "success"
    assert json.dumps(original, sort_keys=True) == before
    assert f.clears == [saved(make_upid())]  # clear got an unmutated snapshot
    assert f.clears[0] is not original and f.verifies[0] is not original


@pytest.mark.asyncio
async def test_read_status_receives_only_the_upid_string():
    f = Fakes(replies=[reply(**OK_REPLY)])
    await complete(saved(make_upid()), f, attempts=1)
    assert f.reads == [make_upid()]
    assert type(f.reads[0]) is str


# --- guest_task_argv (pure pvesh argv) ----------------------------------

TAIL = ["--output-format", "json"]


def expected_argv(kind, action, vmid=VMID, node=NODE):
    """The argv for one combo with no target or timeout, written out by hand."""
    if action == "migrate":
        return None  # migrate needs a target; covered below with explicit argv
    return ["pvesh", "create", f"/nodes/{node}/{kind}/{vmid}/status/{action}", *TAIL]


@pytest.mark.parametrize("kind,action", [c for c in COMBOS if c[1] != "migrate"])
def test_status_actions_use_status_path_without_extra_flags(kind, action):
    assert mt.guest_task_argv(NODE, VMID, kind, action) == expected_argv(kind, action)


@pytest.mark.parametrize("kind,flag", [("qemu", ["--online", "1"]), ("lxc", ["--restart", "1"])])
def test_migrate_uses_migrate_path_with_target_and_kind_flag(kind, flag):
    argv = mt.guest_task_argv(NODE, VMID, kind, "migrate", target="pve2")
    assert argv == ["pvesh", "create", f"/nodes/pve1/{kind}/101/migrate",
                    "--target", "pve2", *flag, *TAIL]


@pytest.mark.parametrize("kind,action", COMBOS)
def test_every_argv_ends_with_json_output_and_has_no_shell(kind, action):
    target = "pve2" if action == "migrate" else None
    argv = mt.guest_task_argv(NODE, VMID, kind, action, target=target)
    assert argv[-2:] == TAIL
    assert argv[:2] == ["pvesh", "create"]
    assert all(type(a) is str for a in argv)
    assert all(not any(ch in a for ch in " ;|&$`\n") for a in argv)


@pytest.mark.parametrize("timeout", [0, 1, 300])
def test_shutdown_timeout_is_added_for_shutdown(timeout):
    argv = mt.guest_task_argv(NODE, VMID, "qemu", "shutdown", shutdown_timeout=timeout)
    assert argv == ["pvesh", "create", "/nodes/pve1/qemu/101/status/shutdown",
                    "--timeout", str(timeout), *TAIL]


def test_shutdown_without_timeout_omits_the_flag():
    argv = mt.guest_task_argv(NODE, VMID, "lxc", "shutdown")
    assert "--timeout" not in argv


@pytest.mark.parametrize("target", [None, "", "pve 2", "pve2/x", "pve2\n", "pve2;rm", 5, True])
def test_migrate_without_a_valid_target_is_rejected(target):
    with pytest.raises(ValueError):
        mt.guest_task_argv(NODE, VMID, "qemu", "migrate", target=target)


@pytest.mark.parametrize("kind", ["qemu", "lxc"])
def test_migrate_to_the_same_node_is_rejected(kind):
    with pytest.raises(ValueError):
        mt.guest_task_argv(NODE, VMID, kind, "migrate", target=NODE)


@pytest.mark.parametrize("kind,action", [c for c in COMBOS if c[1] != "migrate"])
def test_target_is_rejected_for_non_migrate_actions(kind, action):
    with pytest.raises(ValueError):
        mt.guest_task_argv(NODE, VMID, kind, action, target="pve2")


@pytest.mark.parametrize("kind,action", [c for c in COMBOS if c[1] != "shutdown"])
def test_shutdown_timeout_is_rejected_outside_shutdown(kind, action):
    target = "pve2" if action == "migrate" else None
    with pytest.raises(ValueError):
        mt.guest_task_argv(NODE, VMID, kind, action, target=target, shutdown_timeout=30)


@pytest.mark.parametrize("timeout", [-1, True, False, "30", 1.5, 30.0])
def test_invalid_shutdown_timeout_is_rejected(timeout):
    with pytest.raises(ValueError):
        mt.guest_task_argv(NODE, VMID, "qemu", "shutdown", shutdown_timeout=timeout)


@pytest.mark.parametrize("node,vmid,kind,action", [
    ("pve 1", VMID, "qemu", "start"),
    ("", VMID, "qemu", "start"),
    ("pve1;rm", VMID, "qemu", "start"),
    (NODE, 0, "qemu", "start"),
    (NODE, True, "qemu", "start"),
    (NODE, "101", "qemu", "start"),
    (NODE, VMID, "vm", "start"),
    (NODE, VMID, "qemu", "delete"),
    (NODE, VMID, "qemu", "hamigrate"),  # HA wrapper names are not actions
    (NODE, VMID, "lxc", "hastop"),
])
def test_invalid_identity_is_rejected(node, vmid, kind, action):
    with pytest.raises(ValueError):
        mt.guest_task_argv(node, vmid, kind, action)


# --- parse_submitted_upid (strict pvesh output) -------------------------

def encode_upid(upid):
    """The bytes pvesh prints for a UPID: one JSON string."""
    return json.dumps(upid).encode("utf-8")


@pytest.mark.parametrize("kind,action", COMBOS)
def test_each_combo_parses_its_own_upid(kind, action):
    up = upid_for(kind, action)
    assert mt.parse_submitted_upid(encode_upid(up), NODE, VMID, kind, action) == up


def test_trailing_newline_around_the_json_string_is_accepted():
    up = upid_for("qemu", "migrate")
    assert mt.parse_submitted_upid((encode_upid(up) + b"\n"), NODE, VMID, "qemu", "migrate") == up


@pytest.mark.parametrize("raw", [
    make_upid().encode("utf-8"),                    # plain text, no fallback
    b'{"upid": "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:"}',
    b"123",
    b"null",
    b"true",
    b'["UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:"]',
    b'"UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:',  # truncated JSON
    b"",
    b"\xff\xfe",                                    # not UTF-8
    b'"\xff"',
])
def test_non_json_string_output_is_rejected(raw):
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(raw, NODE, VMID, "qemu", "migrate")


@pytest.mark.parametrize("raw", [
    make_upid(),          # str, not bytes
    encode_upid(make_upid()).decode("utf-8"),
    None,
])
def test_non_bytes_output_is_rejected(raw):
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(raw, NODE, VMID, "qemu", "migrate")


@pytest.mark.parametrize("kind,action", COMBOS)
def test_upid_of_another_combo_is_rejected(kind, action):
    other = [c for c in COMBOS if c != (kind, action)][0]
    raw = encode_upid(upid_for(*other))
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(raw, NODE, VMID, kind, action)


@pytest.mark.parametrize("ha_type", HA_TYPES)
def test_ha_wrapper_upid_is_rejected(ha_type):
    raw = encode_upid(make_upid(typ=ha_type))
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(raw, NODE, VMID, "qemu", "migrate")


@pytest.mark.parametrize("up", [
    make_upid(node="pve2"),
    make_upid(vmid=102),
    make_upid(user="root/pam"),
    "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:X",
    "UPID:pve1:0000ABCG:0001F00E:5F3A2B1C:qmigrate:101:root@pam:",
    "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam: ",
])
def test_malformed_or_wrong_identity_upid_is_rejected(up):
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(encode_upid(up), NODE, VMID, "qemu", "migrate")


@pytest.mark.parametrize("node,vmid,kind,action", [
    ("pve 1", VMID, "qemu", "migrate"),
    (NODE, VMID, "vm", "migrate"),
    (NODE, VMID, "qemu", "delete"),
    (NODE, 0, "qemu", "migrate"),
])
def test_invalid_identity_is_rejected_before_parsing(node, vmid, kind, action):
    with pytest.raises(ValueError):
        mt.parse_submitted_upid(encode_upid(make_upid()), node, vmid, kind, action)


# --- execute_maintenance_task (in-memory orchestration) -----------------

MIGRATE_ARGV = ["pvesh", "create", "/nodes/pve1/qemu/101/migrate",
                "--target", "pve2", "--online", "1", "--output-format", "json"]


class Harness:
    """In-memory run, one journal slot and callbacks; every call is logged in ``events``."""

    def __init__(self, *, stdout=None, rc=0, run_exc=None, run_result=None, replies=None,
                 verify_result=True, verify_exc=None, clear_exc=None, persist_fail_on=()):
        self.events = []
        self.journal = None  # the single journal slot; None once cleared
        self.persist_calls = 0
        self.persist_fail_on = set(persist_fail_on)  # 1-based persist call numbers
        self.stdout = encode_upid(make_upid()) if stdout is None else stdout
        self.rc = rc
        self.run_exc = run_exc
        self.run_result = run_result
        self.replies = [reply(**OK_REPLY)] if replies is None else list(replies)
        self.verify_result = verify_result
        self.verify_exc = verify_exc
        self.clear_exc = clear_exc
        self.argv = None

    async def run(self, argv):
        """Log the argv; return the configured (rc, stdout, stderr) or raise."""
        self.events.append("run")
        self.argv = argv
        if self.run_exc is not None:
            raise self.run_exc
        if self.run_result is not None:
            return self.run_result
        return (self.rc, self.stdout, b"")

    async def persist(self, rec):
        """Store a JSON copy in the journal slot, or raise for a call told to fail."""
        self.persist_calls += 1
        self.events.append("persist")
        if self.persist_calls in self.persist_fail_on:
            raise OSError("disk full")
        self.journal = json.loads(json.dumps(rec))

    async def read_status(self, upid):
        """Log the poll and return the next scripted reply."""
        self.events.append("read")
        return self.replies.pop(0)

    async def sleep(self):
        """Log a sleep."""
        self.events.append("sleep")

    async def verify(self, rec):
        """Log the verification and return the configured result or raise."""
        self.events.append("verify")
        if self.verify_exc is not None:
            raise self.verify_exc
        return self.verify_result

    async def clear(self, rec):
        """Log the clear; empty the journal slot unless configured to fail first."""
        self.events.append("clear")
        if self.clear_exc is not None:
            raise self.clear_exc
        self.journal = None

    def call(self, *, action="migrate", target="pve2", shutdown_timeout=None,
             ha_released=True, attempts=3, kind="qemu"):
        """Start execute_maintenance_task with this harness's callbacks."""
        return mt.execute_maintenance_task(
            NODE, VMID, kind, action, ha_released=ha_released, target=target,
            shutdown_timeout=shutdown_timeout, run=self.run, persist=self.persist,
            read_status=self.read_status, verify_postconditions=self.verify,
            clear=self.clear, sleep=self.sleep, attempts=attempts)


@pytest.mark.asyncio
async def test_full_order_save_submit_record_poll_verify_clear():
    h = Harness(replies=[reply(status="running"), reply(**OK_REPLY)])
    assert await h.call() == "success"
    assert h.argv == MIGRATE_ARGV
    assert h.events == ["persist", "run", "persist", "read", "sleep", "read", "verify", "clear"]
    assert h.journal is None  # cleared only after verification


@pytest.mark.asyncio
async def test_journal_holds_intent_then_upid_before_polling():
    seen = []

    async def probe_read(upid):
        """Check the journal state at the first poll, then return success."""
        seen.append(h.journal)
        return reply(**OK_REPLY)

    h = Harness()
    h.read_status = probe_read
    await h.call()
    assert seen == [saved(make_upid())]  # the exact UPID record was journaled first


@pytest.mark.asyncio
async def test_shutdown_with_timeout_builds_the_expected_argv_and_completes():
    up = upid_for("lxc", "shutdown")
    h = Harness(stdout=encode_upid(up), replies=[reply(upid=up, type="vzshutdown", **OK_REPLY)])
    assert await h.call(kind="lxc", action="shutdown", target=None, shutdown_timeout=30) == "success"
    assert h.argv == ["pvesh", "create", "/nodes/pve1/lxc/101/status/shutdown",
                      "--timeout", "30", "--output-format", "json"]
    assert h.journal is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [
    {"attempts": 0},
    {"attempts": True},
    {"attempts": "3"},
    {"ha_released": False},
    {"ha_released": "yes"},
    {"target": None},                          # migrate without a target
    {"target": NODE},                          # migrate to the same node
    {"action": "stop", "target": "pve2"},      # target outside migrate
    {"action": "migrate", "shutdown_timeout": 5},
    {"kind": "vm"},
    {"action": "hamigrate", "target": None},
])
async def test_invalid_input_persists_and_runs_nothing(kwargs):
    h = Harness()
    with pytest.raises((ValueError, mt.MaintenanceSubmitRejected)):
        await h.call(**kwargs)
    assert h.events == []
    assert h.journal is None


@pytest.mark.asyncio
async def test_first_persist_failure_means_no_run():
    h = Harness(persist_fail_on={1})
    with pytest.raises(OSError):
        await h.call()
    assert h.events == ["persist"]
    assert h.journal is None


@pytest.mark.asyncio
async def test_upid_persist_failure_keeps_the_no_upid_intent():
    h = Harness(persist_fail_on={2})
    with pytest.raises(OSError):
        await h.call()
    assert h.events == ["persist", "run", "persist"]
    assert h.journal == saved(None)  # outcome unknown: intent kept, nothing resubmitted


@pytest.mark.asyncio
@pytest.mark.parametrize("rc", [1, 255, -1, None, False, True, "0", 0.0])
async def test_non_zero_or_malformed_rc_keeps_the_intent(rc):
    h = Harness(rc=rc)
    with pytest.raises(mt.MaintenanceSubmitRejected):
        await h.call()
    assert h.events == ["persist", "run"]
    assert h.journal == saved(None)


@pytest.mark.asyncio
async def test_run_returning_wrong_shape_keeps_the_intent():
    h = Harness(run_result=[0, encode_upid(make_upid()), b""])  # a list, not a 3-tuple
    with pytest.raises(mt.MaintenanceSubmitRejected):
        await h.call()
    assert h.journal == saved(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stdout", [
    make_upid().encode("utf-8"),                       # plain text, no fallback
    b"",
    b"\xff\xfe",
    b'{"upid": "UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:"}',
    b'"UPID:pve1:0000ABCD:0001F00E:5F3A2B1C:qmigrate:101:root@pam:',
])
async def test_bad_stdout_raises_and_keeps_the_intent(stdout):
    h = Harness(stdout=stdout)
    with pytest.raises(ValueError):
        await h.call()
    assert h.events == ["persist", "run"]
    assert h.journal == saved(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("ha_type", HA_TYPES)
async def test_ha_wrapper_upid_keeps_the_intent(ha_type):
    h = Harness(stdout=encode_upid(make_upid(typ=ha_type)))
    with pytest.raises(ValueError):
        await h.call()
    assert h.events == ["persist", "run"]
    assert h.journal == saved(None)


@pytest.mark.asyncio
async def test_upid_of_another_action_keeps_the_intent():
    h = Harness(stdout=encode_upid(upid_for("qemu", "stop")))
    with pytest.raises(ValueError):
        await h.call()
    assert h.journal == saved(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [RuntimeError("pvesh vanished"), asyncio.CancelledError()])
async def test_run_exception_or_cancellation_propagates_and_keeps_the_intent(exc):
    h = Harness(run_exc=exc)
    with pytest.raises(type(exc)):
        await h.call()
    assert h.events == ["persist", "run"]
    assert h.journal == saved(None)


@pytest.mark.asyncio
async def test_failed_task_retains_the_upid_record():
    h = Harness(replies=[reply(status="stopped", exitstatus="migration aborted")])
    with pytest.raises(mt.MaintenanceTaskFailed):
        await h.call()
    assert h.events == ["persist", "run", "persist", "read"]
    assert h.journal == saved(make_upid())


@pytest.mark.asyncio
async def test_unknown_status_timeout_retains_the_upid_record():
    h = Harness(replies=[{}])
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await h.call(attempts=1)
    assert h.journal == saved(make_upid())
    assert "verify" not in h.events and "clear" not in h.events


@pytest.mark.asyncio
async def test_postcondition_not_true_retains_the_upid_record():
    h = Harness(verify_result="yes")
    with pytest.raises(mt.MaintenanceTaskUncertain):
        await h.call()
    assert h.events[-1] == "verify"
    assert "clear" not in h.events
    assert h.journal == saved(make_upid())


@pytest.mark.asyncio
async def test_clear_failure_propagates_and_retains_the_upid_record():
    h = Harness(clear_exc=OSError("disk full"))
    with pytest.raises(OSError, match="disk full"):
        await h.call()
    assert h.events[-2:] == ["verify", "clear"]
    assert h.journal == saved(make_upid())


@pytest.mark.asyncio
async def test_clear_cancellation_propagates_and_retains_the_upid_record():
    h = Harness(clear_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await h.call()
    assert h.journal == saved(make_upid())


@pytest.mark.asyncio
async def test_verify_cancellation_propagates_and_retains_the_upid_record():
    h = Harness(verify_exc=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await h.call()
    assert "clear" not in h.events
    assert h.journal == saved(make_upid())


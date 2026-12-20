"""Behavioural tests for ha_maintenance.plan_ha_host_bound_vms (pure, no I/O)."""
import copy
import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "ha_maintenance_under_test",
    Path(__file__).resolve().parent.parent / "src" / "ha_maintenance.py")
ham = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ham)

NODE = "pve1"


def bound(text):
    """Fake classifier: only input marked HOSTBOUND is host-bound."""
    return "HOSTBOUND" in text


def plan(guests=None, ha=None, status=None, configs=None):
    """Run the planner with a running host-bound HA VM 100 by default."""
    g = [{"vmid": 100, "status": "running"}] if guests is None else guests
    h = [{"sid": "vm:100", "state": "started"}] if ha is None else ha
    s = {"service_status": {"vm:100": {"node": NODE, "state": "started"}}} \
        if status is None else status
    c = {100: "hostpci0: HOSTBOUND"} if configs is None else configs
    return ham.plan_ha_host_bound_vms(NODE, g, h, s, c, bound)


def test_explicit_state_planned():
    assert plan() == [{"sid": "vm:100", "vmid": 100, "original_node": NODE,
                       "original_ha_state": "started",
                       "original_state_present": True}]


def test_enabled_state_preserved():
    rec = plan(ha=[{"sid": "vm:100", "state": "enabled"}])[0]
    assert rec["original_ha_state"] == "enabled"


def test_implicit_state_defaults_started():
    rec = plan(ha=[{"sid": "vm:100"}])[0]
    assert rec["original_ha_state"] == "started"
    assert rec["original_state_present"] is False


def test_mapped_vm_returns_none():
    assert plan(configs={100: "hostpci0: mapping=gpu"}) == []


def test_non_ha_vm_not_inspected():
    # No config supplied at all: a non-HA guest must not be looked at.
    assert plan(ha=[], configs={}) == []


def test_stopped_and_template_skipped():
    guests = [{"vmid": 100, "status": "stopped"},
              {"vmid": 101, "status": "running", "template": 1}]
    ha = [{"sid": "vm:100"}, {"sid": "vm:101"}]
    assert plan(guests=guests, ha=ha, status={"service_status": {}},
                configs={}) == []


def test_external_ct_resource_ignored():
    ha = [{"sid": "vm:100"}, {"sid": "ct:100", "state": "ignored"}]
    assert len(plan(ha=ha)) == 1


def test_ignored_running_resource_fails():
    with pytest.raises(ValueError, match="ignored"):
        plan(ha=[{"sid": "vm:100", "state": "ignored"}])


@pytest.mark.parametrize("svc", [
    {}, {"node": "pve2", "state": "started"},
    {"node": NODE, "state": "starting"}, {"node": NODE, "state": "migrate"},
    {"node": NODE}, {"state": "started"}])
def test_bad_service_status_fails(svc):
    with pytest.raises(ValueError):
        plan(status={"service_status": {"vm:100": svc} if svc else {}})


def test_unexpected_requested_state_fails():
    with pytest.raises(ValueError, match="requested"):
        plan(ha=[{"sid": "vm:100", "state": "stopped"}])


@pytest.mark.parametrize("configs", [{}, {100: ""}, {100: "  \n"}, {100: None},
                                     {100: b"hostpci0"}])
def test_missing_or_bad_config_fails(configs):
    with pytest.raises(ValueError, match="config"):
        plan(configs=configs)


@pytest.mark.parametrize("kwargs", [
    {"guests": {"vmid": 100}}, {"guests": ["x"]},
    {"guests": [{"vmid": "100", "status": "running"}]},
    {"guests": [{"vmid": True, "status": "running"}]},
    {"guests": [{"vmid": 0, "status": "running"}]},
    {"guests": [{"vmid": 100}]},
    {"guests": [{"vmid": 100, "status": "unknown"}]},
    {"guests": [{"vmid": 100, "status": "paused"}]},
    {"guests": [{"vmid": 100, "status": ""}]},
    {"ha": {}}, {"ha": ["x"]}, {"ha": [{"state": "started"}]},
    {"ha": [{"sid": "vm:abc"}]}, {"ha": [{"sid": "qemu:100"}]},
    {"ha": [{"sid": "vm:0100"}]}, {"ha": [{"sid": "vm:100", "state": 1}]},
    {"status": []}, {"status": {}}, {"status": {"service_status": []}},
    {"configs": []}])
def test_malformed_inputs_fail(kwargs):
    with pytest.raises(ValueError):
        plan(**kwargs)


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.parametrize("flag", ["1", "0", "", 2, -1, 1.0, "yes", [], {}])
def test_malformed_template_flag_fails(status, flag):
    g = [{"vmid": 100, "status": status, "template": flag}]
    with pytest.raises(ValueError, match="template"):
        plan(guests=g)


@pytest.mark.parametrize("flag", [None, False, 0])
def test_ordinary_template_flags_still_planned(flag):
    g = [{"vmid": 100, "status": "running", "template": flag}]
    assert len(plan(guests=g)) == 1


@pytest.mark.parametrize("status", ["running", "stopped"])
@pytest.mark.parametrize("flag", [True, 1])
def test_template_flag_skips(status, flag):
    g = [{"vmid": 100, "status": status, "template": flag}]
    assert plan(guests=g, configs={}) == []


def test_comment_only_live_config_fails():
    with pytest.raises(ValueError, match="config"):
        plan(configs={100: "# note\n\n  # more"})


def test_duplicate_guest_fails():
    g = [{"vmid": 100, "status": "running"}, {"vmid": 100, "status": "stopped"}]
    with pytest.raises(ValueError, match="duplicate guest"):
        plan(guests=g)


def test_duplicate_ha_sid_fails():
    with pytest.raises(ValueError, match="duplicate HA"):
        plan(ha=[{"sid": "vm:100"}, {"sid": "vm:100"}])


def test_empty_node_fails():
    with pytest.raises(ValueError):
        ham.plan_ha_host_bound_vms("", [], [], {"service_status": {}}, {}, bound)


# --- validate_ha_stop_transition -------------------------------------------

SID = "vm:100"
MASTER = "pve1"
DIGEST = "sha256:abc"


def snap(state, ts, uid, master=MASTER, node=NODE, svc_node=NODE, online="online"):
    """Build one decoded manager_status mapping for SID in the given state."""
    return {"master_node": master, "timestamp": ts,
            "node_status": {node: online},
            "service_status": {SID: {"node": svc_node, "state": state,
                                     "uid": uid}}}


def stop_args(**over):
    """Keyword args for a valid started -> request_stop -> stopped sequence."""
    args = dict(before=snap("started", 1.0, "u1"),
                requested=snap("request_stop", 2.0, "u2"),
                stopped=snap("stopped", 3.0, "u3"),
                sid=SID, node=NODE,
                resource={"sid": SID, "state": "stopped", "digest": DIGEST},
                guest_node=NODE, guest_state="stopped")
    args.update(over)
    return args


def stop(**over):
    """Run the validator with one or more arguments overridden."""
    return ham.validate_ha_stop_transition(**stop_args(**over))


def test_valid_stop_sequence_returns_none():
    assert stop() is None


@pytest.mark.parametrize("over", [
    {"requested": snap("request_stop", 1.0, "u2")},          # equal to before
    {"stopped": snap("stopped", 2.0, "u3")},                  # equal to requested
    {"stopped": snap("stopped", 1.5, "u3")},                  # out of order
    {"before": snap("started", 2.0, "u1")},                   # before >= requested
    {"before": snap("started", 3.0, "u1")},                   # before >= stopped
])
def test_stale_equal_or_out_of_order_timestamps_fail(over):
    with pytest.raises(ValueError, match="timestamp"):
        stop(**over)


@pytest.mark.parametrize("ts", ["1", None, True, False, float("nan"),
                                float("inf"), float("-inf"), [], {}])
@pytest.mark.parametrize("slot", ["before", "requested", "stopped"])
def test_nonnumeric_timestamp_fails(slot, ts):
    base = stop_args()[slot]
    bad = dict(base, timestamp=ts)
    with pytest.raises(ValueError):
        stop(**{slot: bad})


@pytest.mark.parametrize("slot", ["before", "requested", "stopped"])
def test_missing_timestamp_fails(slot):
    bad = dict(stop_args()[slot])
    del bad["timestamp"]
    with pytest.raises(ValueError, match="timestamp"):
        stop(**{slot: bad})


@pytest.mark.parametrize("over", [
    # node not online or absent in any snapshot
    {"before": snap("started", 1.0, "u1", online="offline")},
    {"requested": snap("request_stop", 2.0, "u2", online="unknown")},
    {"stopped": dict(snap("stopped", 3.0, "u3"), node_status={"pve2": "online"})},
    {"stopped": dict(snap("stopped", 3.0, "u3"), node_status="online")},
    # service placed on another node, or with no node
    {"requested": snap("request_stop", 2.0, "u2", svc_node="pve2")},
    {"before": dict(snap("started", 1.0, "u1"),
                    service_status={SID: {"state": "started", "uid": "u1"}})},
    # wrong guest node / state, or resource / digest
    {"guest_node": "pve2"},
    {"guest_node": None},
    {"guest_state": "started"},
    {"guest_state": "running"},
    {"resource": {"sid": SID, "state": "started", "digest": DIGEST}},
    {"resource": {"sid": SID, "state": "stopped", "digest": ""}},
    {"resource": {"sid": SID, "state": "stopped"}},
    {"resource": {"sid": SID, "state": "stopped", "digest": 7}},
    {"resource": {"sid": "vm:101", "state": "stopped", "digest": DIGEST}},
    {"resource": ["vm:100"]},
    {"resource": None},
    # master differs or is missing
    {"requested": snap("request_stop", 2.0, "u2", master="pve2")},
    {"stopped": snap("stopped", 3.0, "u3", master="")},
    {"before": {k: v for k, v in snap("started", 1.0, "u1").items()
                if k != "master_node"}},
    # wrong SID-state for each step
    {"before": snap("request_stop", 1.0, "u1")},
    {"requested": snap("stopped", 2.0, "u2")},
    {"requested": snap("started", 2.0, "u2")},
    {"stopped": snap("request_stop", 3.0, "u3")},
    {"stopped": snap("started", 3.0, "u3")},
    # uid missing, empty, non-string, or repeated (non-consecutive too)
    {"before": dict(snap("started", 1.0, "u1"),
                    service_status={SID: {"node": NODE, "state": "started"}})},
    {"requested": snap("request_stop", 2.0, "")},
    {"requested": snap("request_stop", 2.0, 2)},
    {"stopped": snap("stopped", 3.0, "u1")},                 # repeats before
    {"requested": snap("request_stop", 2.0, "u1")},          # consecutive dup
    {"stopped": snap("stopped", 3.0, "u2")},                 # consecutive dup
])
def test_wrong_stop_evidence_fails(over):
    with pytest.raises(ValueError):
        stop(**over)


@pytest.mark.parametrize("sid", ["ct:100", "vm:0", "vm:0100", "qemu:100",
                                 "vm:abc", "", None, 100])
def test_non_vm_or_malformed_sid_fails(sid):
    with pytest.raises(ValueError):
        stop(sid=sid)


@pytest.mark.parametrize("node", ["", None, 1])
def test_empty_or_bad_node_fails(node):
    with pytest.raises(ValueError):
        stop(node=node)


@pytest.mark.parametrize("slot", ["before", "requested", "stopped"])
@pytest.mark.parametrize("bad", [None, [], "snapshot", ["manager_status"],
                                 {"manager_status": {}}])
def test_malformed_snapshot_fails(slot, bad):
    with pytest.raises(ValueError):
        stop(**{slot: bad})


@pytest.mark.parametrize("slot", ["before", "requested", "stopped"])
@pytest.mark.parametrize("bad", ["service_status_missing", "service_list",
                                 "node_status_list"])
def test_malformed_mappings_fail(slot, bad):
    base = dict(stop_args()[slot])
    if bad == "service_status_missing":
        del base["service_status"]
    elif bad == "service_list":
        base["service_status"] = [base["service_status"]]
    else:
        base["node_status"] = [NODE]
    with pytest.raises(ValueError):
        stop(**{slot: base})


def test_envelope_instead_of_manager_status_fails():
    # The outer envelope wraps manager_status; the validator must reject it.
    wrapped = {"manager_status": snap("started", 1.0, "u1")}
    with pytest.raises(ValueError):
        stop(before=wrapped)


def test_inputs_not_mutated_on_success_or_failure():
    args = stop_args()
    frozen = copy.deepcopy(args)
    assert ham.validate_ha_stop_transition(**args) is None
    assert args == frozen
    args = stop_args(requested=snap("request_stop", 1.0, "u2"))
    frozen = copy.deepcopy(args)
    with pytest.raises(ValueError):
        ham.validate_ha_stop_transition(**args)
    assert args == frozen

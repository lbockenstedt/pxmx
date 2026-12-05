"""VHCI build lifecycle: a supervised unit runs every DKMS build, and every doubt fails closed.

systemd, cgroup v2 and the unit's processes are all mocked (see vhci_fakes.FakeSystemd), so
nothing here needs Linux, root or systemd. Which real-Linux semantics these mocks cannot
prove is listed in the report that accompanies this change (ExitType=cgroup keeping the unit
active, RuntimeMaxSec kills, transient-unit launch flags, cgroup.procs recursion).
"""

import json
import os
import pathlib
import shutil
import subprocess
import threading

import pytest

from src import vhci_capacity as vc
from test_vhci_capacity import (  # noqa: F401  (fixtures and helpers shared with the main tests)
    ARTIFACT, IN_TREE_PATH, KERNEL, ORIGINAL_SRC, PATCHED, _detach_recorder, _in_tree_setup, _set_live,
    _installed_marker, _prepare_install, _run_factory, host, install_host)
from vhci_fakes import FakeSystemd

STALE = {"status": "installed", "kernel": "6.8.11-2-pve"}


@pytest.fixture
def sysd(host, monkeypatch):
    """A FakeSystemd with the real _unit_state, and this worker's own pid as the only process."""
    fake = FakeSystemd(host, monkeypatch)
    fake.set_procs([os.getpid()])
    return fake


def _claimed(sysd, run=None, **fields):
    """Schedule one build through the real scheduler and return (token, result)."""
    run = sysd.wrap(run or _run_factory([]))
    result = vc.schedule_build(KERNEL, run, "test", fields)
    assert result["status"] == "queued", result
    token = sysd.launches[-1][-1]
    sysd.active = "inactive"  # the worker is exercised by calling build_worker directly
    return token, result


def _calls_named(calls, *names):
    """Return the recorded commands whose program or first argument is one of ``names``."""
    return [c for c in calls if c[0] in names or c[:2] in [tuple(n.split()) for n in names]]


# ── scheduling ───────────────────────────────────────────────────────────────

def test_old_systemd_fails_closed_without_claim_or_in_process_build(sysd):
    """systemd < 250 has no ExitType=cgroup: no claim, no launch, never an in-process build."""
    sysd.version = 249
    result = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert result["status"] == "unavailable" and "ExitType=cgroup" in result["reason"]
    assert sysd.launches == []
    kept = vc.load_marker()  # an explicit unsupported record, no claim
    assert kept["status"] == "unsupported" and kept["kernel"] == KERNEL and "build_token" not in kept


def test_cgroup_v1_host_fails_closed(sysd):
    """Without the unified hierarchy there is no recursive proof, so nothing is scheduled."""
    (sysd.root / "cgroup.controllers").unlink()
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unavailable"
    assert sysd.launches == []


def test_unknown_unit_status_blocks_launch_and_claim(sysd):
    """If systemctl cannot report the unit, no build is claimed or started.

    The first install leaves a retryable unsupported record (kernel and checked_at), never a
    claim, so a later reconcile can retry after the backoff.
    """
    original = sysd._systemctl
    sysd._systemctl = lambda argv: (original(argv) if argv[1] == "--version"
                                    else subprocess.CompletedProcess(argv, 1, "", "no bus"))
    result = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert result["status"] == "unknown" and sysd.launches == []
    marker = vc.load_marker()
    assert marker["status"] == "unsupported" and marker["kernel"] == KERNEL and marker["checked_at"]
    assert "build_token" not in marker


def test_launch_uses_a_supervised_independent_unit(sysd):
    """The unit is a fixed-name service with ExitType=cgroup, Type=exec (not oneshot) and a bound."""
    vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    argv = sysd.launches[0]
    assert f"--unit={vc.BUILD_UNIT}" in argv and "--collect" in argv
    props = {argv[i + 1] for i, a in enumerate(argv) if a == "-p"}
    assert {"Type=exec", "ExitType=cgroup", "KillMode=control-group",
            f"RuntimeMaxSec={vc.BUILD_RUNTIME_MAX_S}"} <= props
    assert "Type=oneshot" not in props and 0 < vc.BUILD_RUNTIME_MAX_S <= 6 * 3600
    # Not a scope, a user unit or a child of the agent's cgroup: it is a system service.
    assert not {"--scope", "--user", "--pipe", "--wait"} & set(argv)
    assert argv[-4:-2] == [str(pathlib.Path(vc.__file__).resolve()), "build"]
    assert len(argv[-1]) >= 32  # unguessable token


def test_claim_is_durable_before_the_launch(sysd):
    """The queued marker with the token exists before systemd-run runs."""
    seen = {}

    def on_launch(argv):
        """Capture the marker at the moment of launch."""
        seen.update(vc.load_marker())

    sysd.on_launch = on_launch
    vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert seen["status"] == "queued" and seen["build_token"] == sysd.launches[0][-1]


def test_independent_concurrent_schedulers_start_exactly_one_build(sysd):
    """Two schedulers racing (installer and importer) launch one unit; the other sees busy."""
    barrier, results = threading.Barrier(2), []
    run = sysd.wrap(_run_factory([]))

    def scheduler():
        """Wait for the other scheduler, then try to queue a build."""
        barrier.wait()
        results.append(vc.schedule_build(KERNEL, run)["status"])

    threads = [threading.Thread(target=scheduler) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(10) for t in threads]
    assert sorted(results) == ["busy", "queued"] and len(sysd.launches) == 1


def test_unit_active_blocks_a_second_build_after_main_exit(sysd):
    """Worker dead but a child alive: the unit stays active, so nothing else is scheduled."""
    token, _ = _claimed(sysd)
    sysd.active = "deactivating"  # ExitType=cgroup: the unit lives while any process does
    for state in ("active", "activating", "deactivating"):
        sysd.active = state
        assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "busy"
    assert len(sysd.launches) == 1 and vc.load_marker()["build_token"] == token


def test_inactive_unit_with_a_leftover_cgroup_process_is_busy(sysd):
    """An inactive unit whose cgroup still holds a process (even nested) is not idle."""
    sysd.leftover_group = True
    sysd.set_procs([], nested=[4242])
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "busy"
    sysd.set_procs([])
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "inactive"
    (sysd.group / "cgroup.procs").unlink()
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "unknown"


def test_early_launcher_death_fails_closed_even_if_work_never_started(sysd):
    """A crash between the claim and systemd-run leaves a fence: no retry, no inferred success."""
    def dying(argv, timeout=None, cwd=None):
        """Die like a killed launcher when asked to start the unit."""
        if argv[0] == "systemd-run":
            raise KeyboardInterrupt("launcher killed")
        return sysd.wrap(_run_factory([]))(argv, timeout=timeout, cwd=cwd)

    with pytest.raises(KeyboardInterrupt):
        vc.schedule_build(KERNEL, dying)
    assert vc.load_marker()["status"] == "queued" and sysd.launches == []
    again = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert again["status"] == "fenced" and sysd.launches == []
    marker = vc.load_marker()
    assert marker["status"] == "queued" and "operator maintenance" in marker["runtime_reason"]
    assert marker["fence_reason"] and vc.summary()["status"] == "degraded"


def test_launch_failure_with_unknown_outcome_is_fenced_honestly(sysd):
    """systemd-run failing after the claim is reported unknown and fenced, never as queued."""
    sysd.launch_rc = 1
    result = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert result["status"] == "unknown" and "may or may not be running" in result["reason"]
    sysd.launch_rc = 0
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "fenced"
    assert len(sysd.launches) == 1


def test_oserror_executing_systemd_run_releases_the_claim(sysd):
    """Only a real OSError (never executed) frees the claim for a later retry."""
    sysd.launch_rc, sysd.launch_oserror = 127, True
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unavailable"
    assert vc.load_marker()["status"] == "unsupported" and "build_token" not in vc.load_marker()


@pytest.mark.parametrize("timeout", [False, True])
def test_ambiguous_exit_127_or_timeout_keeps_the_fence(sysd, timeout):
    """systemd-run may exit 127 itself after sending the request, or time out: unknown, fenced."""
    sysd.launch_rc, sysd.launch_timeout = 127, timeout
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unknown"
    assert vc.load_marker()["status"] == "queued" and vc.load_marker()["fence_reason"]
    sysd.launch_rc = 0
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "fenced"
    assert len(sysd.launches) == 1


def test_production_run_marks_only_oserror_as_not_executed(monkeypatch):
    """_run's metadata tells a missing program from one that ran and exited 127."""
    def missing(*a, **k):
        raise FileNotFoundError("systemd-run")
    monkeypatch.setattr(vc.subprocess, "run", missing)
    assert vc._run(["systemd-run"]).not_executed is True
    monkeypatch.setattr(vc.subprocess, "run",
                        lambda argv, **k: subprocess.CompletedProcess(argv, 127, "", "ran"))
    assert not getattr(vc._run(["systemd-run"]), "not_executed", False)

    def slow(*a, **k):
        raise subprocess.TimeoutExpired("x", 1)
    monkeypatch.setattr(vc.subprocess, "run", slow)
    result = vc._run(["systemd-run"])
    assert result.timed_out is True and result.not_executed is False


def test_nested_cgroup_without_procs_file_is_unprovable(sysd):
    """A nested group missing (or with a malformed) cgroup.procs fails closed, never empty."""
    sysd.set_procs([os.getpid()])
    assert vc._cgroup_pids(sysd.group) == {os.getpid()}
    (sysd.group / "child" / "cgroup.procs").unlink()
    assert vc._cgroup_pids(sysd.group) is None and not vc._only_worker_in_cgroup()
    (sysd.group / "child" / "cgroup.procs").write_text("not-a-pid\n")
    assert vc._cgroup_pids(sysd.group) is None
    deeper = sysd.group / "child" / "deeper"
    deeper.mkdir()
    (sysd.group / "child" / "cgroup.procs").write_text("")
    assert vc._cgroup_pids(sysd.group) is None  # deeper has no cgroup.procs


def test_recovery_hint_gives_no_blind_delete_or_dkms_instructions():
    """The operator wording is fail-closed: no marker deletion, no DKMS remove advice."""
    text = vc.RECOVERY_HINT.lower()
    assert "operator maintenance required" in text and "fail closed" in text
    for banned in ("delete", "rm ", "dkms remove", "unlink"):
        assert banned not in text


@pytest.mark.parametrize("status,token", [("queued", "T"), ("building", "T"), ("building", None)])
def test_reconciliation_alone_exposes_the_fence_in_summary(sysd, host, monkeypatch, status, token):
    """ensure_capacity on an idle unit persists a degraded operator reason; the fence is kept."""
    _in_tree_setup(host, monkeypatch)
    marker = {"status": status, "kernel": KERNEL}
    if token:
        marker["build_token"] = token
    vc.save_marker(marker)
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    summary = vc.summary()
    assert summary["status"] == "degraded" and "operator maintenance required" in summary["reason"]
    kept = vc.load_marker()
    assert kept["status"] == status and kept.get("build_token") == token and kept["fence_reason"]
    stamp = kept["runtime_checked_at"]
    vc.ensure_capacity(_detach_recorder([]), run)  # idempotent: no rewrite
    assert vc.load_marker()["runtime_checked_at"] == stamp and sysd.launches == []


def test_fence_is_not_written_while_a_scheduler_holds_its_lock(sysd, host, monkeypatch):
    """A scheduler between claim and launch is not mislabelled as a fence."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"status": "queued", "kernel": KERNEL, "build_token": "T"})
    lock = vc._flock(vc._lock_path(vc.SCHEDULE_LOCK_NAME), 0)
    try:
        vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    finally:
        vc._release_lock(lock)
    assert "fence_reason" not in vc.load_marker()


def _stale_installed(**extra):
    """Return an installed record for another kernel (a kernel update is due)."""
    return dict(STALE, srcversion=PATCHED, original_path=IN_TREE_PATH, artifact=ARTIFACT["path"],
                artifact_sha256=vc._artifact_digest(ARTIFACT["path"]), **extra)


def _break(sysd, how):
    """Make scheduling fail in the named way and return the expected status word."""
    if how == "unavailable":
        sysd.version = 249
    elif how == "unknown":
        sysd.launch_rc = 1
    elif how == "busy":
        sysd.active = "active"
    return how


@pytest.mark.parametrize("how", ["unavailable", "unknown", "busy"])
def test_kernel_update_reports_the_real_scheduling_outcome(sysd, host, monkeypatch, how):
    """A build that was not queued is never described as building; the load result is kept."""
    _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_stale_installed())
    _break(sysd, how)
    calls = []
    # With the unit busy the gate answers first; the other two reach the scheduler.
    result = vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(_run_factory(calls)))
    if how == "busy":
        assert "not provably idle" in result["reason"] and sysd.launches == []
        return
    assert f"not started ({how})" in result["reason"]
    assert "in-tree vhci_hcd in use" in result["reason"]
    marker = vc.load_marker()
    if how == "unknown":  # a newer fenced claim exists and is never overwritten
        assert marker["status"] == "queued" and "launch status unknown" in marker["runtime_reason"]
    else:
        assert marker["status"] == "installed" and "not started (unavailable)" in marker["runtime_reason"]


@pytest.mark.parametrize("how", ["unavailable", "unknown"])
def test_artifact_repair_reports_the_real_scheduling_outcome(sysd, host, monkeypatch, how):
    """A repair that could not be queued says so instead of claiming a build is running."""
    _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_installed_marker())
    pathlib.Path(ARTIFACT["path"]).write_bytes(b"changed")
    _break(sysd, how)
    def insert_stock(argv):
        """Model the authenticated stock module appearing in sysfs."""
        _set_live(host, ORIGINAL_SRC, controllers=1, hs=8, ss=8)
        return (0, "")
    result = vc.ensure_capacity(_detach_recorder([]),
                                sysd.wrap(_run_factory([], {("insmod",): insert_stock})))
    assert result["status"] == "degraded" and f"not started ({how})" in result["reason"]
    assert "changed since verification" in result["reason"]


def test_scheduling_failure_does_not_hide_the_in_tree_load_error(sysd, host, monkeypatch):
    """If the in-tree load raises, that error propagates and the scheduling failure is logged."""
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: host / "nowhere")
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_stale_installed())
    sysd.version = 249
    with pytest.raises(RuntimeError, match="in-tree vhci_hcd"):
        vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert sysd.launches == []


def test_worker_death_then_idle_unit_is_a_fence_not_success_or_retry(sysd, host, monkeypatch):
    """After the unit goes idle with the claim unfinished: no success inferred, no auto retry."""
    token, _ = _claimed(sysd)
    assert vc._cas_token(token, ("queued",), {"status": "building"})  # worker began, then died
    calls = []
    run = sysd.wrap(_run_factory(calls))
    _in_tree_setup(host, monkeypatch)
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] in ("degraded", "unsupported") and "operator maintenance" in result["reason"]
    assert ("modprobe", "vhci_hcd") not in calls and not _calls_named(calls, "dkms", "depmod", "apt-get")
    assert vc.schedule_build(KERNEL, run)["status"] == "fenced"
    assert len(sysd.launches) == 1 and vc.load_marker()["status"] == "building"


def test_fence_never_resolves_or_modprobes_a_partial_dkms_module(sysd, host, monkeypatch):
    """With a fence and no module loaded, only the explicit in-tree file is inserted."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker({"status": "building", "kernel": KERNEL, "build_token": "T"})
    calls = []
    vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(_run_factory(calls)))
    assert ("modprobe", "vhci_hcd") not in calls
    assert ("insmod", str(module)) in calls and len(sysd.launches) == 0


def test_busy_unit_gates_ensure_capacity_before_any_reload(sysd, host, monkeypatch):
    """A running (or unknown) unit means no swap, no modprobe -r and no verified-build load."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"status": "installed", "kernel": KERNEL, "srcversion": PATCHED,
                    "original_path": IN_TREE_PATH, "artifact": ARTIFACT["path"],
                    "artifact_sha256": vc._artifact_digest(ARTIFACT["path"])})
    for active, fail in (("active", False), ("inactive", True)):
        sysd.active, sysd.show_fails = active, fail
        calls = []
        vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(_run_factory(calls)))
        assert not [c for c in calls if c == "detach" or (c[0] == "modprobe" and "-r" in c)
                    or c[0] in ("insmod", "dkms")]


# ── the worker ───────────────────────────────────────────────────────────────

class Dkms:
    """Scripted build host for worker tests: counts commands and shapes dkms results."""

    def __init__(self, sysd, install_host, monkeypatch):
        """Prepare the install flow and the command recorder."""
        self.sysd = sysd
        self.calls, inner = _prepare_install(install_host, monkeypatch)
        self.inner = sysd.wrap(inner)
        self.install = None  # optional callable(argv) -> CompletedProcess for dkms build

    def run(self, argv, timeout=None, cwd=None):
        """Route dkms build to the script, everything else to the shared fake."""
        if self.install and argv[:2] == ["dkms", "build"]:
            self.calls.append(tuple(argv))
            return self.install(argv)
        return self.inner(argv, timeout=timeout, cwd=cwd)

    def undone(self):
        """Return the undo commands that ran."""
        return _calls_named(self.calls, "depmod", "dkms remove")


@pytest.fixture
def build(sysd, install_host, monkeypatch):
    """A claimed build plus a scripted host; returns (token, host)."""
    monkeypatch.setattr(vc, "_artifact_digest", vc._artifact_digest)
    scripted = Dkms(sysd, install_host, monkeypatch)
    token, _ = _claimed(sysd)
    return token, scripted


def test_worker_refuses_to_run_outside_its_unit(sysd, tmp_path):
    """The private build command is inert in an agent thread, the installer or a shell."""
    vc.PROC_SELF_CGROUP.write_text("0::/system.slice/lm-pxmx-agent.service\n")
    calls = []
    assert vc.build_worker("tok", sysd.wrap(_run_factory(calls))) == 2
    assert vc.main(["build", "--token", "tok"]) == 2 and calls == []


def test_worker_with_a_stale_token_changes_nothing(build):
    """A worker whose claim is not the recorded one writes nothing and runs nothing."""
    token, scripted = build
    before = vc.load_marker()
    assert vc.build_worker("not-the-token", scripted.run) == 2
    assert vc.load_marker() == before and not _calls_named(scripted.calls, "dkms", "apt-get")


def test_worker_success_records_installed_only_after_the_cgroup_is_quiet(build):
    """Queued -> building -> installed under one token; the terminal record drops the token."""
    token, scripted = build
    states = []
    original = vc._cas_token

    def watching(tok, statuses, updates=None, replace=None):
        """Record each transition the worker attempts."""
        states.append((statuses, (replace or updates or {}).get("status")))
        return original(tok, statuses, updates, replace)

    vc._cas_token = watching
    try:
        assert vc.build_worker(token, scripted.run) == 0
    finally:
        vc._cas_token = original
    assert states == [(("queued",), "building"), (("building",), "installed")]
    marker = vc.load_marker()
    assert marker["status"] == "installed" and "build_token" not in marker


def test_timeout_with_an_escaped_grandchild_keeps_the_fence_and_never_undoes(build):
    """TimeoutExpired kills only the direct child; the unit keeps the fence and nothing is undone."""
    token, scripted = build

    def timing_out(argv):
        """A dkms that timed out while a setsid grandchild is still alive in the unit cgroup."""
        scripted.sysd.set_procs([os.getpid()], nested=[31337])
        result = subprocess.CompletedProcess(argv, 127, "", "timed out")
        result.timed_out = True
        return result

    scripted.install = timing_out
    assert vc.build_worker(token, scripted.run) == 3
    marker = vc.load_marker()
    assert marker["status"] == "building" and marker["build_token"] == token
    assert "could not be proven finished" in marker["fence_reason"]
    assert scripted.undone() == []
    assert vc.schedule_build(KERNEL, scripted.sysd.wrap(_run_factory([])))["status"] in ("busy", "fenced")


def test_a_failed_command_with_a_surviving_child_never_undoes(build):
    """dkms exits nonzero but a descendant survives: unprovable, so no undo and no terminal state."""
    token, scripted = build

    def failing(argv):
        """dkms fails while a descendant keeps running."""
        scripted.sysd.set_procs([os.getpid()], nested=[777])
        return subprocess.CompletedProcess(argv, 1, "", "build error")

    scripted.install = failing
    assert vc.build_worker(token, scripted.run) == 3
    assert vc.load_marker()["status"] == "building" and scripted.undone() == []


def test_success_is_not_recorded_while_a_child_remains(build):
    """A terminal installed record is never advertised while the cgroup still has children."""
    token, scripted = build

    def installing(argv):
        """dkms reports success but leaves a background child."""
        scripted.sysd.set_procs([os.getpid(), 888])
        return subprocess.CompletedProcess(argv, 0, "", "")

    scripted.install = installing
    assert vc.build_worker(token, scripted.run) == 3
    assert vc.load_marker()["status"] == "building"


def test_a_known_failure_with_a_quiet_cgroup_may_undo_and_records_it(build):
    """A quiet build failure records a terminal failure without modifying installed modules."""
    token, scripted = build
    scripted.install = lambda argv: subprocess.CompletedProcess(argv, 1, "", "build error")
    assert vc.build_worker(token, scripted.run) == 1
    marker = vc.load_marker()
    assert marker["status"] == "unsupported" and "build_token" not in marker
    assert scripted.undone() == []
    assert "build error" in marker["reason"]


def test_worker_exits_nonzero_for_unsupported_prerequisites(build, monkeypatch):
    """A prerequisite refusal is recorded as unsupported and the unit exits nonzero."""
    token, scripted = build
    monkeypatch.setattr(vc, "_ensure_prereqs", lambda kernel, run: "headers missing")
    assert vc.build_worker(token, scripted.run) == 1
    marker = vc.load_marker()
    assert marker["status"] == "unsupported" and marker["reason"] == "headers missing"


def test_worker_exits_nonzero_for_operator_maintenance(build, monkeypatch):
    """An unenrolled signing key is recorded as operator_maintenance_required; exit is nonzero."""
    token, scripted = build
    monkeypatch.setattr(vc, "secure_boot_enabled", lambda path=None: True)
    monkeypatch.setattr(vc, "key_trusted", lambda run: False)
    assert vc.build_worker(token, scripted.run) == 1
    marker = vc.load_marker()
    assert marker["status"] == "operator_maintenance_required" and "never triggers" in marker["reason"]


def test_unprovable_cgroup_fails_closed(build):
    """A cgroup that cannot be read is never read as empty."""
    token, scripted = build
    (scripted.sysd.group / "cgroup.procs").unlink()
    assert vc.build_worker(token, scripted.run) == 3
    assert vc.load_marker()["status"] == "building" and scripted.undone() == []


def test_a_crash_in_the_flow_keeps_the_fence(build):
    """An unexpected exception leaves the DKMS state unknown: fence, no undo, no terminal write."""
    token, scripted = build

    def boom(argv):
        """dkms blows up in the worker."""
        raise OSError("disk exploded")

    scripted.install = boom
    assert vc.build_worker(token, scripted.run) == 3
    assert vc.load_marker()["status"] == "building" and "disk exploded" in vc.load_marker()["fence_reason"]
    assert scripted.undone() == []


def test_unit_without_required_supervision_aborts_before_any_mutation(build):
    """If the unit was not created with ExitType=cgroup, the worker refuses before touching DKMS."""
    token, scripted = build
    scripted.sysd.props["ExitType"] = "main"
    assert vc.build_worker(token, scripted.run) == 3
    assert not _calls_named(scripted.calls, "dkms", "apt-get")
    assert vc.load_marker()["status"] == "unsupported" and "ExitType" in vc.load_marker()["reason"]


def test_compare_and_set_never_clobbers_newer_state(sysd):
    """A late worker or scheduler holding an old token cannot overwrite a newer record."""
    token, _ = _claimed(sysd)
    vc.save_marker({"status": "installed", "kernel": KERNEL, "build_token": "newer"})
    assert not vc._cas_token(token, ("queued", "building"), {"status": "building"})
    runner = vc.BuildRunner(_run_factory([]), token, lambda: True)
    with pytest.raises(vc.BuildFenceError):
        runner.finish({"status": "installed"}, statuses=("queued",))
    assert vc.load_marker()["build_token"] == "newer"


def test_marker_temp_files_are_unique(sysd, tmp_path):
    """Concurrent writers never share a temp path, so one cannot clobber the other's record."""
    names = set()
    original = vc.tempfile.mkstemp

    def spying(*args, **kwargs):
        """Record each temp file name the marker writer creates."""
        handle, name = original(*args, **kwargs)
        names.add(name)
        return handle, name

    vc.tempfile.mkstemp = spying
    try:
        for index in range(5):
            vc.save_marker({"status": "unsupported", "n": index})
    finally:
        vc.tempfile.mkstemp = original
    assert len(names) == 5


# ── no path bypasses the worker ──────────────────────────────────────────────

def test_the_build_flow_refuses_a_plain_runner(install_host):
    """_install_locked cannot be called with an unguarded runner, so no caller skips the proof."""
    with pytest.raises(TypeError):
        vc._install_locked(_run_factory([]))


def test_helper_has_no_in_process_build_path():
    """No thread or direct DKMS call exists outside the guarded flow."""
    source = pathlib.Path(vc.__file__).read_text()
    assert "threading" not in source and "install(run, build_lock" not in source
    assert source.count('"dkms", "build"') == 1
    assert '"dkms", "install"' not in source


@pytest.mark.parametrize("entry", ["installer_cli", "kernel_update", "artifact_repair", "empty_inventory"])
def test_every_entry_point_only_schedules_the_unit(entry, sysd, host, monkeypatch):
    """Installer CLI, kernel change, artifact repair and an empty inventory never run DKMS themselves."""
    monkeypatch.setattr(vc, "_install_locked",
                        lambda run: pytest.fail("the build ran outside the build unit"))
    calls = []
    run = sysd.wrap(_run_factory(calls))
    monkeypatch.setattr(vc, "_run", run)
    _in_tree_setup(host, monkeypatch)
    if entry == "installer_cli":
        assert vc.install(run)["status"] == "queued"
    else:
        marker = dict(STALE, srcversion=PATCHED, original_path=IN_TREE_PATH, artifact=ARTIFACT["path"],
                      artifact_sha256=vc._artifact_digest(ARTIFACT["path"]))
        if entry != "kernel_update":
            marker["kernel"] = KERNEL
            pathlib.Path(ARTIFACT["path"]).write_bytes(b"changed")
        vc.save_marker(marker)
        # An empty inventory still runs the capacity check; the detach callback is never needed.
        vc.ensure_capacity(lambda: pytest.fail("no detach on a queued build"), run)
    assert len(sysd.launches) == 1 and not _calls_named(calls, "dkms", "depmod", "apt-get")


def test_installer_and_agent_restarts_do_not_start_or_kill_the_worker(sysd, host, monkeypatch):
    """Restarts re-run the schedulers; the busy unit makes them no-ops and nothing signals it."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker(dict(STALE, srcversion=PATCHED, original_path=IN_TREE_PATH, artifact=ARTIFACT["path"],
                        artifact_sha256=vc._artifact_digest(ARTIFACT["path"])))
    calls = []
    run = sysd.wrap(_run_factory(calls))
    vc.ensure_capacity(_detach_recorder(calls), run)
    assert len(sysd.launches) == 1 and sysd.active == "active"
    for _ in range(3):  # installer reruns and agent restarts while the worker is still running
        vc.install(run)
        vc.ensure_capacity(_detach_recorder(calls), run)
    assert len(sysd.launches) == 1 and sysd.active == "active"
    assert not [c for c in calls if isinstance(c, tuple) and c[0] in ("kill", "systemctl")]
    assert vc.load_marker()["status"] == "queued"


def test_installer_script_only_queues_the_build():
    """install_agent.sh calls the helper's non-fatal install, which queues; it never invokes build."""
    text = (pathlib.Path(__file__).resolve().parents[1] / "install_agent.sh").read_text()
    block = text[text.index("USB/IP VHCI capacity"):text.index("# ── Kernel crash-hardening")].split("\n", 1)[1]
    commands = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))
    assert "vhci_capacity.py\" install" in commands and " build" not in commands
    assert "dkms" not in commands and "systemd-run" not in commands


# ── unsupported hosts, unprovable cgroups, unknown unit state ───────────────

def test_unsupported_first_install_is_recorded_and_retried_after_backoff(sysd, host, monkeypatch):
    """No kernel was recorded before, so the refusal must record it or the importer never retries."""
    sysd.version = 249
    run = sysd.wrap(_run_factory([]))
    assert vc.schedule_build(KERNEL, run)["status"] == "unavailable"
    kept = vc.load_marker()
    assert kept["status"] == "unsupported" and kept["kernel"] == KERNEL and kept["checked_at"]
    assert vc.summary()["status"] == "unsupported"
    assert not vc._needs_build(kept, KERNEL)  # inside the backoff
    kept["checked_at"] -= vc.BACKOFF_S + 1
    assert vc._needs_build(kept, KERNEL)  # after it, a later pass retries
    sysd.version = 252  # prerequisites appear
    assert vc.schedule_build(KERNEL, run)["status"] == "queued"


@pytest.mark.parametrize("existing", [
    {"status": "queued", "kernel": KERNEL, "build_token": "T"},
    {"status": "building", "kernel": KERNEL, "build_token": "T"},
    {"status": "installed", "kernel": KERNEL, "build_id": "good"}])
def test_unsupported_refusal_never_overwrites_a_claim_or_install(sysd, existing):
    """A concurrent claim, a fence or a verified install survives the refusal."""
    sysd.version = 249
    vc.save_marker(dict(existing))
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unavailable"
    assert vc.load_marker() == existing


def _unit_status_unknown(sysd):
    """Make systemctl show fail while --version still answers; return a toggle to heal it."""
    healthy, state = sysd._systemctl, {"broken": True}

    def systemctl(argv):
        """Fail every unit query while broken; answer --version and healthy queries normally."""
        if argv[1] == "--version" or not state["broken"]:
            return healthy(argv)
        return subprocess.CompletedProcess(argv, 1, "", "no bus")

    sysd._systemctl = systemctl
    return state


def test_unknown_first_install_is_retried_through_ensure_capacity_after_backoff(sysd, host, monkeypatch):
    """Initial unknown systemctl show: no launch while unknown, none inside backoff, retry after it.

    Regression: an empty marker never retried, because _needs_build needs a recorded kernel.
    """
    broken = _unit_status_unknown(sysd)
    run = sysd.wrap(_run_factory([]))
    assert vc.install(run)["status"] == "unknown"
    assert sysd.launches == []
    first = vc.load_marker()
    assert first["status"] == "unsupported" and first["kernel"] == KERNEL and first["checked_at"]
    # Still unknown on a later reconcile: no launch, and the retryable record keeps its identity.
    vc.ensure_capacity(_detach_recorder([]), run)
    assert sysd.launches == []
    kept = vc.load_marker()
    assert (kept["status"], kept["kernel"], kept["checked_at"]) == (
        first["status"], first["kernel"], first["checked_at"])
    # systemd recovers, but still inside the backoff: nothing is launched yet.
    broken["broken"] = False
    vc.ensure_capacity(_detach_recorder([]), run)
    assert sysd.launches == []
    # After the ordinary backoff, a reconcile retries and launches exactly one build.
    marker = vc.load_marker()
    marker["checked_at"] -= vc.BACKOFF_S + 1
    vc.save_marker(marker)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1 and vc.load_marker()["status"] == "queued"


@pytest.mark.parametrize("existing", [
    {"status": "queued", "kernel": KERNEL, "build_token": "T"},
    {"status": "building", "kernel": KERNEL, "build_token": "T"},
    {"status": "installed", "kernel": KERNEL, "build_id": "good"}])
def test_unknown_status_never_overwrites_a_claim_or_install(sysd, existing):
    """With the unit unknown, a fence or a verified install is left exactly as it was."""
    vc.save_marker(dict(existing))
    _unit_status_unknown(sysd)
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unknown"
    assert sysd.launches == [] and vc.load_marker() == existing



def test_unsupported_record_loses_to_a_claim_landing_meanwhile(sysd, monkeypatch):
    """The CAS drops the write when the record changed between the read and the write."""
    snapshot_claim = {"status": "queued", "kernel": KERNEL, "build_token": "NEW", "build_id": "n"}
    real = vc.load_marker
    calls = []

    def stale_read_then_claim():
        """Return the empty snapshot once, with a newer claim landing right after the read."""
        if not calls:
            calls.append(1)
            vc.save_marker(snapshot_claim)
            return {}
        return real()
    monkeypatch.setattr(vc, "load_marker", stale_read_then_claim)
    vc._record_unsupported(KERNEL, "old systemd")
    monkeypatch.setattr(vc, "load_marker", real)
    assert vc.load_marker() == snapshot_claim


@pytest.mark.parametrize("status,code", [("queued", 0), ("installed", 0), ("busy", 0),
                                         ("unavailable", 1), ("unknown", 1), ("fenced", 1)])
def test_install_cli_exit_code_tells_the_truth(monkeypatch, status, code):
    """Only queued, installed or busy exit 0; no build started means nonzero."""
    monkeypatch.setattr(vc, "install", lambda: {"status": status, "reason": "r"})
    assert vc.main(["install"]) == code


def test_installer_on_unsupported_host_reports_and_records_it(sysd, monkeypatch):
    """End to end: install() on old systemd reports unavailable, records it, starts nothing."""
    sysd.version = 249
    monkeypatch.setattr(vc, "_kernel", lambda: KERNEL)
    result = vc.install(sysd.wrap(_run_factory([])))
    assert result["status"] == "unavailable" and sysd.launches == []
    assert vc.summary()["status"] == "unsupported"


def test_cgroup_pids_missing_root_is_unprovable(tmp_path):
    """A missing root directory is unproven, not an empty cgroup."""
    assert vc._cgroup_pids(tmp_path / "gone") is None
    (tmp_path / "empty").mkdir()
    assert vc._cgroup_pids(tmp_path / "empty") is None  # no cgroup.procs at the root either


def test_named_but_missing_control_group_is_unknown_not_inactive(sysd):
    """systemctl names a ControlGroup whose directory is gone: fail closed as unknown."""
    sysd.leftover_group = True
    shutil.rmtree(sysd.group)
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "unknown"
    sysd.group.mkdir(parents=True)
    (sysd.group / "cgroup.procs").write_text("")
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "inactive"
    (sysd.group / "cgroup.procs").unlink()
    assert vc._unit_state(sysd.wrap(_run_factory([])))[0] == "unknown"


@pytest.mark.parametrize("previous", [{}, {"status": "installed", "kernel": KERNEL, "build_id": "g",
                                           "runtime_status": "active", "runtime_reason": "loaded"}])
def test_unknown_unit_state_is_persisted_as_degraded(sysd, host, monkeypatch, previous):
    """With no record, or a stale 'active', summary() shows the unknown unit state."""
    _in_tree_setup(host, monkeypatch)
    if previous:
        vc.save_marker(dict(previous))
    sysd.show_fails = True
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    summary = vc.summary()
    assert summary["status"] == "degraded" and "not provably idle" in summary["reason"]
    for name, value in previous.items():
        if not name.startswith("runtime_"):
            assert vc.load_marker()[name] == value
    assert sysd.launches == []


def test_existing_importer_recovers_from_initial_unknown_unit(sysd, host, monkeypatch):
    """A transient first status failure must not permanently suppress the first build."""
    _in_tree_setup(host, monkeypatch)
    broken = _unit_status_unknown(sysd)
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    assert vc.summary()["status"] == "degraded"
    first = vc.load_marker()
    assert first["status"] == "unsupported" and first["kernel"] == KERNEL
    broken["broken"] = False
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not sysd.launches
    first["checked_at"] -= vc.BACKOFF_S + 1
    vc.save_marker(first)
    vc.ensure_capacity(_detach_recorder([]), run)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1


@pytest.mark.parametrize("existing", [{}, {"reason": "incomplete record"}])
def test_unknown_unit_does_not_make_an_existing_incomplete_record_retryable(
        sysd, host, monkeypatch, existing):
    """An incomplete existing record is not a first attempt, even after a status failure."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker(existing)
    broken = _unit_status_unknown(sysd)
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    broken["broken"] = False
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not sysd.launches
    assert vc.load_marker() == existing


@pytest.mark.parametrize(("status", "reason"), [
    ("unsupported", "in-tree vhci_hcd in use: no verified build; install_agent.sh has not succeeded"),
    ("degraded", "loaded vhci_hcd is not the verified build for 7.0.14-31-pve "
     "(srcversion ABC, in-tree DEF) and was left in place (not force-unloaded); "
     "in-tree vhci_hcd in use: no verified build; install_agent.sh has not succeeded"),
    ("degraded", "in-tree vhci_hcd in use: systemctl cannot report the build unit status; "
     "the VHCI build unit is not provably idle"),
])
def test_existing_importer_recovers_legacy_runtime_only_report(sysd, host, monkeypatch, status, reason):
    """Released agents could save these status-only records before the first build."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"runtime_status": status, "runtime_reason": reason, "runtime_checked_at": 1.0})
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1


def test_arbitrary_runtime_only_record_is_not_treated_as_legacy(sysd, host, monkeypatch):
    """An incomplete record with no known legacy report is never an initial build."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"runtime_status": "degraded", "runtime_reason": "operator note",
                    "runtime_checked_at": 1.0})
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches


def test_legacy_report_records_unknown_unit_then_retries(sysd, host, monkeypatch):
    """A later unknown unit is shown and retried without losing legacy recovery."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"runtime_status": "unsupported",
                    "runtime_reason": "in-tree vhci_hcd in use: no verified build; "
                                      "install_agent.sh has not succeeded",
                    "runtime_checked_at": 1.0})
    broken = _unit_status_unknown(sysd)
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    assert vc.summary()["status"] == "degraded" and not sysd.launches
    marker = vc.load_marker()
    assert marker["status"] == "unsupported" and marker["kernel"] == KERNEL
    broken["broken"] = False
    marker["checked_at"] -= vc.BACKOFF_S + 1
    vc.save_marker(marker)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1


def test_legacy_degraded_unknown_unit_report_is_recorded_as_unsupported(sysd, host, monkeypatch):
    """A legacy degraded report with the unknown-unit reason is still recorded as unsupported.

    Regression: _report skipped the write because its runtime status and reason were unchanged,
    so the retryable unsupported record and its checked_at were never written.
    """
    _in_tree_setup(host, monkeypatch)
    unknown_reason = ("in-tree vhci_hcd in use: systemctl cannot report the build unit status; "
                      "the VHCI build unit is not provably idle")
    vc.save_marker({"runtime_status": "degraded", "runtime_reason": unknown_reason,
                    "runtime_checked_at": 1.0})
    broken = _unit_status_unknown(sysd)
    run = sysd.wrap(_run_factory([]))
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not sysd.launches
    first = vc.load_marker()
    assert first["status"] == "unsupported" and first["kernel"] == KERNEL and first["checked_at"]
    # Still unknown on a second reconcile: no launch, and checked_at is not refreshed.
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not sysd.launches
    assert vc.load_marker()["checked_at"] == first["checked_at"]
    # systemd recovers, but still inside the backoff: nothing is launched.
    broken["broken"] = False
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not sysd.launches
    # After the backoff, two reconciles launch exactly one build.
    marker = vc.load_marker()
    marker["checked_at"] -= vc.BACKOFF_S + 1
    vc.save_marker(marker)
    vc.ensure_capacity(_detach_recorder([]), run)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1


@pytest.mark.parametrize("replacement", [
    {},
    {"runtime_status": "degraded", "runtime_reason": "operator note", "runtime_checked_at": 1.0},
    {"status": "installed", "kernel": KERNEL, "build_id": "new"},
])
@pytest.mark.parametrize("legacy", [False, True])
def test_initial_build_does_not_replace_changed_record(sysd, host, monkeypatch, replacement, legacy):
    """Recheck eligibility under the marker lock immediately before writing the claim."""
    _in_tree_setup(host, monkeypatch)
    if legacy:
        vc.save_marker({"runtime_status": "unsupported",
                        "runtime_reason": "in-tree vhci_hcd in use: no verified build; "
                                          "install_agent.sh has not succeeded",
                        "runtime_checked_at": 1.0})
    original = vc._sync_state_dirs

    def replace_before_claim():
        """Simulate another process writing a different record while scheduling."""
        original()
        vc.save_marker(replacement)

    monkeypatch.setattr(vc, "_sync_state_dirs", replace_before_claim)
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches and vc.load_marker() == replacement


def test_initial_unsupported_does_not_replace_changed_incomplete_record(sysd, host, monkeypatch):
    """A prerequisite failure cannot turn a concurrent incomplete record into a retry."""
    _in_tree_setup(host, monkeypatch)

    def unsupported_after_write(run):
        """Create an incomplete record before the prerequisite failure is recorded."""
        vc.save_marker({})
        return "systemd unsupported"

    monkeypatch.setattr(vc, "_systemd_problem", unsupported_after_write)
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches and vc.load_marker() == {}


@pytest.mark.parametrize("stamp", [True, float("nan"), float("inf"), "1"])
def test_invalid_legacy_timestamps_do_not_authorize_build(sysd, host, monkeypatch, stamp):
    """Malformed runtime-only records must not authorize an initial build."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"runtime_status": "unsupported",
                    "runtime_reason": "in-tree vhci_hcd in use: no verified build; "
                                      "install_agent.sh has not succeeded",
                    "runtime_checked_at": stamp})
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches


def test_legacy_report_with_fence_never_starts_build(sysd, host, monkeypatch):
    """A legacy-looking report does not override the durable fence."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"runtime_status": "unsupported",
                    "runtime_reason": "in-tree vhci_hcd in use: no verified build; "
                                      "install_agent.sh has not succeeded",
                    "runtime_checked_at": 1.0})
    _fence_file().write_text("{}")
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches and _fence_file().exists()


def test_unknown_unit_state_does_not_overwrite_a_newer_claim(sysd, host, monkeypatch):
    """The degraded write is a CAS: a claim that lands after the read is kept."""
    _in_tree_setup(host, monkeypatch)
    sysd.show_fails = True
    claim = {"status": "queued", "kernel": KERNEL, "build_token": "NEW", "build_id": "n"}
    real = vc.load_marker
    state = {"first": True}

    def stale_then_claim():
        """Return an empty record once, with a claim landing right after."""
        if state["first"]:
            state["first"] = False
            vc.save_marker(claim)
            return {}
        return real()
    monkeypatch.setattr(vc, "load_marker", stale_then_claim)
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    monkeypatch.setattr(vc, "load_marker", real)
    assert vc.load_marker() == claim


# ── durable fence: ordering, injected failures and fail-closed reads ─────────
# The fence is a fixed-name file beside the marker. Durability steps go through
# vc._sync_path, so a test can record each step and inject a failure at it. The spy is
# installed with raising=False so the same tests show the missing behaviour on the old code.

FENCE_NAME = "vhci_capacity.fence.json"


def _fence_file() -> pathlib.Path:
    """Return the fixed-name fence path beside the marker."""
    return vc.MARKER_PATH.parent / FENCE_NAME


def _durability_log(monkeypatch, fail=None):
    """Record every durability sync as (target, fence_present, marker_status).

    ``fail(index, target)`` may return True to make that sync raise OSError.
    """
    log = []

    def sync(path):
        """Record one durability step and inject the failure the test asks for."""
        target = str(path)
        log.append((target, _fence_file().exists(), vc.load_marker().get("status")))
        if fail is not None and fail(len(log) - 1, target):
            raise OSError(f"injected sync failure at {target}")

    monkeypatch.setattr(vc, "_sync_path", sync, raising=False)
    return log


def _kinds(log):
    """Name each log entry: a sync by what it flushed, or a launch/mutation event."""
    names = []
    for entry in log:
        target = entry[0]
        if target in ("launch", "mutate"):
            names.append(target)
        elif target == str(vc.MARKER_PATH.parent):
            names.append("dir")
        elif target == str(vc.MARKER_PATH.parent.parent):
            names.append("parent")
        elif target == str(_fence_file()):
            names.append("fence")
        elif target.startswith(str(vc.MARKER_PATH) + "."):
            names.append("temp")
        else:
            names.append(target)
    return names


def test_claim_and_fence_are_durable_before_systemd_run(sysd, host, monkeypatch):
    """Order: state dir, its parent, claim temp file, claim rename's dir sync, fence file, fence dir, launch."""
    log = _durability_log(monkeypatch)
    sysd.on_launch = lambda argv: log.append(("launch", None, None))
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "queued"
    assert _kinds(log) == ["dir", "parent", "temp", "dir", "fence", "dir", "launch"]
    assert log[4][1] is True and log[5][1] is True  # the fence stood when it was synced


@pytest.mark.parametrize("index", range(6))
def test_any_durability_failure_before_launch_means_no_launch(sysd, host, monkeypatch, index):
    """A failed step (parent, temp, rename dir, fence file, fence dir) never launches the unit."""
    _durability_log(monkeypatch, fail=lambda i, target: i == index)
    result = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    assert result["status"] == "unavailable" and sysd.launches == []
    evidence = vc.load_marker().get("status") == "queued" or _fence_file().exists()
    again = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    if evidence:  # a visible claim or fence is conservative evidence: never a second launch
        assert again["status"] == "fenced" and sysd.launches == []
    else:
        assert again["status"] == "queued"


def test_fence_creation_failure_means_no_launch_and_fences_the_claim(sysd, host, monkeypatch):
    """An exclusive create that fails leaves the queued claim as evidence; nothing launches."""
    real_open = os.open

    def refuse(path, flags, *args, **kwargs):
        """Fail only the fence creation; every other open is real."""
        if str(path) == str(_fence_file()):
            raise OSError("injected fence creation failure")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(vc.os, "open", refuse)
    result = vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))
    monkeypatch.setattr(vc.os, "open", real_open)
    assert result["status"] == "unavailable" and sysd.launches == []
    assert vc.load_marker()["status"] == "queued"
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "fenced"


def test_building_transition_failure_stops_before_any_mutation(build, monkeypatch):
    """If the building record cannot be synced, the worker mutates nothing and keeps the fence."""
    token, scripted = build
    _durability_log(monkeypatch, fail=lambda i, target: i == 0)
    assert vc.build_worker(token, scripted.run) == 3
    assert not _calls_named(scripted.calls, "dkms", "apt-get")
    assert _fence_file().exists() and vc.load_marker()["status"] == "queued"


def test_worker_syncs_building_before_mutating_and_terminal_before_unlinking(build, monkeypatch):
    """Building is durable before the first DKMS command; the terminal record is durable while the fence stands."""
    token, scripted = build
    log = _durability_log(monkeypatch)

    def run(argv, timeout=None, cwd=None):
        """Log each DKMS command, then run it through the scripted host."""
        if argv[0] == "dkms":
            log.append(("mutate", None, None))
        return scripted.run(argv, timeout=timeout, cwd=cwd)

    assert vc.build_worker(token, run) == 0
    kinds = _kinds(log)
    assert kinds[:2] == ["temp", "dir"] and log[1][2] == "building" and log[1][1] is True
    assert kinds.index("mutate") > 1
    assert log[-2] == (str(vc.MARKER_PATH.parent), True, "installed")  # terminal, fence still present
    assert log[-1] == (str(vc.MARKER_PATH.parent), False, "installed")  # after the fence is removed


def test_terminal_directory_sync_failure_keeps_fence_and_fences_the_visible_install(build, monkeypatch):
    """A visible installed record with a fence that could not be confirmed is fenced everywhere."""
    token, scripted = build

    def fail(index, target):
        """Fail the directory sync that follows the terminal rename."""
        return target == str(vc.MARKER_PATH.parent) and _fence_file().exists() \
            and vc.load_marker().get("status") == "installed"

    _durability_log(monkeypatch, fail=fail)
    assert vc.build_worker(token, scripted.run) == 3
    assert vc.load_marker()["status"] == "installed" and _fence_file().exists()
    assert vc.summary()["status"] == "degraded"
    launches = len(scripted.sysd.launches)  # the fixture's own claim launch is the only one
    assert vc.schedule_build(KERNEL, scripted.sysd.wrap(_run_factory([])))["status"] == "fenced"
    assert len(scripted.sysd.launches) == launches


def test_unlink_failure_keeps_the_fence_authoritative(build, monkeypatch):
    """The terminal record is durable, but if the fence cannot be removed it stays authoritative."""
    token, scripted = build
    real_unlink = os.unlink

    def refuse(path, *args, **kwargs):
        """Fail only the fence removal."""
        if str(path) == str(_fence_file()):
            raise OSError("injected unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(vc.os, "unlink", refuse)
    assert vc.build_worker(token, scripted.run) == 3
    monkeypatch.setattr(vc.os, "unlink", real_unlink)
    assert _fence_file().exists() and vc.load_marker()["status"] == "installed"
    assert vc.summary()["status"] == "degraded"


def test_directory_sync_failure_after_unlink_is_reported_not_success(build, monkeypatch):
    """The fence is gone but its removal could not be synced: the worker reports failure."""
    token, scripted = build
    _durability_log(monkeypatch,
                    fail=lambda index, target: target == str(vc.MARKER_PATH.parent)
                    and not _fence_file().exists())
    assert vc.build_worker(token, scripted.run) == 3
    assert not _fence_file().exists() and vc.load_marker()["status"] == "installed"


def test_worker_refuses_a_fence_for_another_claim_and_keeps_it(build):
    """A fence whose token differs from the queued claim is never removed or used."""
    token, scripted = build
    record = json.loads(_fence_file().read_text())
    record["token"] = "other"
    _fence_file().write_text(json.dumps(record, sort_keys=True))
    before = vc.load_marker()
    assert vc.build_worker(token, scripted.run) == 2
    assert _fence_file().read_text() and vc.load_marker() == before
    assert not _calls_named(scripted.calls, "dkms", "apt-get")


def test_worker_without_its_fence_changes_nothing(build):
    """A queued claim with no fence is not a build authorisation."""
    token, scripted = build
    _fence_file().unlink()
    before = vc.load_marker()
    assert vc.build_worker(token, scripted.run) == 2
    assert vc.load_marker() == before and not _calls_named(scripted.calls, "dkms", "apt-get")


@pytest.mark.parametrize("damage", ["marker_garbage", "marker_dir", "fence_garbage", "fence_dir", "fence_empty",
                                    "marker_non_utf8", "fence_non_utf8"])
def test_damaged_record_or_fence_is_fail_closed_on_every_path(sysd, host, monkeypatch, damage):
    """Malformed, unreadable or empty state fences scheduling, loads only the in-tree file, and says so."""
    _in_tree_setup(host, monkeypatch)
    if damage in ("marker_non_utf8", "fence_non_utf8"):
        path = vc.MARKER_PATH if damage == "marker_non_utf8" else _fence_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff")
    elif damage == "marker_garbage":
        vc.MARKER_PATH.parent.mkdir(parents=True, exist_ok=True)
        vc.MARKER_PATH.write_text("{not json")
    elif damage == "marker_dir":
        vc.MARKER_PATH.mkdir(parents=True)
    elif damage == "fence_garbage":
        _fence_file().parent.mkdir(parents=True, exist_ok=True)
        _fence_file().write_text("{")
    elif damage == "fence_dir":
        _fence_file().parent.mkdir(parents=True, exist_ok=True)
        _fence_file().mkdir()
    else:
        _fence_file().parent.mkdir(parents=True, exist_ok=True)
        _fence_file().write_text("")
    calls = []
    run = sysd.wrap(_run_factory(calls))
    assert vc.schedule_build(KERNEL, run)["status"] == "fenced"
    vc.ensure_capacity(_detach_recorder([]), run)
    assert not any(call[:2] == ["modprobe", vc.MODULE] for call in calls)
    assert not _calls_named(calls, "dkms") and sysd.launches == []
    assert vc.summary()["status"] == "degraded"


def test_installed_record_with_a_fence_is_not_an_early_success(sysd, host, monkeypatch):
    """A visible installed record does not short-circuit install() while a fence stands."""
    vc.save_marker(_installed_marker())
    _fence_file().write_text(json.dumps({"token": "T", "kernel": KERNEL, "build_id": "b"}))
    monkeypatch.setattr(vc, "_artifact_problem", lambda marker, run: None)
    result = vc.install(sysd.wrap(_run_factory([])))
    assert result["status"] == "fenced" and sysd.launches == []
    assert vc.summary()["status"] == "degraded"


def test_status_writers_leave_a_fence_or_a_corrupt_record_alone(sysd, host):
    """Runtime status and unsupported writes never overwrite an authoritative fence or a corrupt record."""
    vc.save_marker(_installed_marker())
    _fence_file().write_text(json.dumps({"token": "T", "kernel": KERNEL, "build_id": "b"}))
    before = vc.MARKER_PATH.read_text()
    assert vc._update_marker(vc.load_marker(), {"runtime_status": "active"}) is False
    vc._record_unsupported(KERNEL, "stale problem")
    assert vc.MARKER_PATH.read_text() == before

    _fence_file().unlink()
    vc.MARKER_PATH.write_text("{corrupt")
    assert vc._update_marker({}, {"runtime_status": "active"}) is False
    vc._record_unsupported(KERNEL, "stale problem")
    assert vc.MARKER_PATH.read_text() == "{corrupt"


def test_fenced_paths_do_not_deadlock_on_the_marker_lock(sysd, host, monkeypatch):
    """Scheduling, reconciliation and status all finish while a fence stands (lock order held)."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"status": "building", "kernel": KERNEL, "build_token": "T", "build_id": "b"})
    _fence_file().write_text(json.dumps({"token": "T", "kernel": KERNEL, "build_id": "b"}))
    run = sysd.wrap(_run_factory([]))
    done = []

    def work():
        """Exercise every fenced entry point under the same locks."""
        vc.schedule_build(KERNEL, run)
        vc.ensure_capacity(_detach_recorder([]), run)
        vc.summary()
        done.append(True)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(10)
    assert done == [True] and sysd.launches == []


def test_provably_unlaunched_claim_retires_its_fence_after_a_durable_terminal(sysd, host, monkeypatch):
    """systemd-run that never executed: the terminal record is synced first, then the fence is removed."""
    log = _durability_log(monkeypatch)
    sysd.launch_rc, sysd.launch_oserror = 127, True
    assert vc.schedule_build(KERNEL, sysd.wrap(_run_factory([])))["status"] == "unavailable"
    assert not _fence_file().exists() and vc.load_marker()["status"] == "unsupported"
    assert log[-2] == (str(vc.MARKER_PATH.parent), True, "unsupported")
    assert log[-1] == (str(vc.MARKER_PATH.parent), False, "unsupported")

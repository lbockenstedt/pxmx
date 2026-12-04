"""Deterministic stand-ins for systemd, cgroup v2 and the build unit.

Nothing here needs systemd, root or Linux: ``systemctl`` and ``systemd-run`` answers come
from a small state machine, and the unit's cgroup tree is a directory of ``cgroup.procs``
files under a temp path.
"""

import subprocess

from src import vhci_capacity as vc

UNIT_GROUP = "system.slice/" + vc.BUILD_UNIT


class FakeSystemd:
    """Mocked systemd manager plus the build unit's cgroup tree."""

    def __init__(self, tmp_path, monkeypatch, version=252):
        """Redirect the cgroup root to ``tmp_path`` and start with an idle, absent unit."""
        self.version = version
        self.active = "inactive"
        self.launch_rc = 0
        self.launch_oserror = False  # the OS could not execute systemd-run at all
        self.launch_timeout = False  # systemd-run timed out
        self.launches = []  # every systemd-run argv, in order
        self.on_launch = None  # callback(argv) run when a launch succeeds
        self.show_fails = False
        self.leftover_group = False  # an inactive unit whose cgroup still exists
        self.props = {"Type": "exec", "ExitType": "cgroup", "KillMode": "control-group",
                      "RuntimeMaxUSec": "3h"}
        self.root = tmp_path / "cgroup"
        self.group = self.root / UNIT_GROUP
        self.group.mkdir(parents=True)
        (self.root / "cgroup.controllers").write_text("cpu memory\n")
        self.set_procs([])
        monkeypatch.setattr(vc, "CGROUP_ROOT", self.root)
        proc = tmp_path / "proc-self-cgroup"
        proc.write_text("0::/" + UNIT_GROUP + "\n")
        monkeypatch.setattr(vc, "PROC_SELF_CGROUP", proc)
        monkeypatch.setattr(vc, "QUIET_GRACE_S", 0.0)

    def set_procs(self, pids, nested=None):
        """Write the unit's cgroup.procs, plus optional pids in a nested child cgroup."""
        (self.group / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in pids))
        child = self.group / "child"
        child.mkdir(exist_ok=True)
        (child / "cgroup.procs").write_text("".join(f"{pid}\n" for pid in (nested or [])))

    def wrap(self, base):
        """Return a runner that answers systemctl/systemd-run here and defers the rest to ``base``."""
        def run(argv, timeout=None, cwd=None):
            """Dispatch one command."""
            if argv[0] == "systemctl":
                return self._systemctl(argv)
            if argv[0] == "systemd-run":
                return self._systemd_run(argv)
            return base(argv, timeout=timeout, cwd=cwd)
        return run

    def _systemctl(self, argv):
        """Answer ``systemctl --version`` and ``systemctl show``."""
        if self.show_fails:
            return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, f"systemd {self.version} (x)\n", "")
        names = [argv[i + 1] for i, item in enumerate(argv) if item == "-p"]
        values = {"LoadState": "loaded" if self.active != "inactive" else "not-found",
                  "ActiveState": self.active, "SubState": "running" if self.active == "active" else "dead",
                  "ControlGroup": "/" + UNIT_GROUP if (self.active != "inactive" or self.leftover_group) else ""}
        values.update(self.props)
        return subprocess.CompletedProcess(argv, 0, "".join(f"{n}={values[n]}\n" for n in names), "")

    def _systemd_run(self, argv):
        """Record a launch; on success the unit becomes active and ``on_launch`` may run the worker."""
        self.launches.append(list(argv))
        if self.launch_rc:
            result = subprocess.CompletedProcess(argv, self.launch_rc, "", "launch failed")
            result.not_executed = self.launch_oserror
            result.timed_out = self.launch_timeout
            return result
        self.active = "active"
        if self.on_launch:
            self.on_launch(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

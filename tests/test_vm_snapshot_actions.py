"""PXMX_VM_ACTION list_snapshots / delete_snapshot — used by the hub's shared
VM snapshot service (scheduled snapshots and pre-patch snapshots) to prune old
snapshots."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from test_vm_destroy_action import _AGENTS, _CP, _run, _runner  # noqa: E402
from proxmox_spoke import ProxmoxSpoke  # noqa: E402


def _act(cp, **data):
    sp = ProxmoxSpoke("px-1", {}, control_plane=cp)
    return _run(sp.handle_command("PXMX_VM_ACTION", {
        "unique_id": "PXMX/pve1/101", "vmid": 101, "node": "pve1", "type": "qemu", **data}))


def test_list_snapshots_returns_oldest_first_without_current():
    listing = [{"name": "current", "parent": "b"},
               {"name": "b", "snaptime": 200, "description": "lm-hub"},
               {"name": "a", "snaptime": 100}]
    cp = _CP(_AGENTS, {"/snapshot": _runner(stdout=json.dumps(listing))})
    res = _act(cp, action="list_snapshots")
    assert res["status"] == "SUCCESS", res
    assert [s["name"] for s in res["snapshots"]] == ["a", "b"]
    assert cp.cmds[-1][1] == "pvesh get /nodes/pve1/qemu/101/snapshot --output-format json"


def test_list_snapshots_surfaces_a_failure():
    cp = _CP(_AGENTS, {"/snapshot": _runner(rc=2, ok=False, stderr="no such VM")})
    res = _act(cp, action="list_snapshots")
    assert res["status"] == "ERROR"


def test_delete_snapshot_uses_cluster_api_on_vm_node():
    cp = _CP(_AGENTS)
    res = _act(cp, action="delete_snapshot", snapshot_name="lm-prepatch-202611010100")
    assert res["status"] == "SUCCESS", res
    # The delete goes out through the cluster API, then a re-list verifies it
    # actually stuck (a delete can exit 0 yet leave the snapshot behind).
    assert any("pvesh delete /nodes/pve1/qemu/101/snapshot/lm-prepatch-202611010100" in c
               for _, c in cp.cmds)
    assert cp.cmds[-1][1] == "pvesh get /nodes/pve1/qemu/101/snapshot --output-format json"
    # Empty re-list output → nothing named remains → deleted.
    assert res["deleted"] is True


def test_delete_snapshot_reports_false_success_when_snapshot_remains():
    # The pvesh delete exited 0 but the re-list still shows the snapshot:
    # the spoke must report deleted=False so the hub schedules recovery
    # instead of believing the false success.
    listing = json.dumps([{"name": "lm-prepatch-202611010100", "snaptime": 100}])
    cp = _CP(_AGENTS, {"snapshot --output-format json": _runner(stdout=listing)})
    res = _act(cp, action="delete_snapshot", snapshot_name="lm-prepatch-202611010100")
    assert res["status"] == "SUCCESS", res
    assert res["deleted"] is False


def test_recover_snapshot_unlocks_then_force_deletes_and_verifies():
    # Recovery for a stuck delete: local qm unlock + qm delsnapshot --force
    # (verified on the box), then a re-list to confirm the snapshot is gone.
    cp = _CP(_AGENTS)
    res = _act(cp, action="recover_snapshot", snapshot_name="lms-4f87f6-20261128002013")
    assert res["status"] == "SUCCESS", res
    assert cp.cmds[-2][1] == ("qm unlock 101 2>/dev/null || true; "
                              "qm delsnapshot 101 lms-4f87f6-20261128002013 --force")
    assert cp.cmds[-1][1] == "pvesh get /nodes/pve1/qemu/101/snapshot --output-format json"
    assert res["deleted"] is True


def test_recover_snapshot_needs_a_name():
    res = _act(_CP(_AGENTS), action="recover_snapshot")
    assert res["status"] == "ERROR" and "snapshot_name" in res["message"]



def test_snapshot_uses_cluster_api_on_vm_node():
    # The agent handling the VM may run on another cluster node, where a
    # plain `qm snapshot` can't see the VM (nodes/<other>/qemu-server/N.conf).
    cp = _CP(_AGENTS)
    res = _act(cp, action="snapshot", snapshot_name="lm-prepatch-202611040100")
    assert res["status"] == "SUCCESS", res
    assert "pvesh create /nodes/pve1/qemu/101/snapshot --snapname lm-prepatch-202611040100" in cp.cmds[-1][1]


def test_delete_snapshot_needs_a_name():
    res = _act(_CP(_AGENTS), action="delete_snapshot")
    assert res["status"] == "ERROR" and "snapshot_name" in res["message"]


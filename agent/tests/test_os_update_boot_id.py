"""OS_UPDATE_CHECK replies carry the kernel boot ID and advertise `reboot-boot-id`, so the hub
can confirm a reboot really happened. The helper is driven with fake check/boot-ID/cluster
callables: no real update check, no /proc read, no reboot."""
import asyncio
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest

os.environ.setdefault("LM_DEP_GUARD_DISABLE", "1")
SRC = Path(__file__).resolve().parent.parent / "src"
_pkg = types.ModuleType("pxmx_agent_src_bi")
_pkg.__path__ = [str(SRC)]
sys.modules["pxmx_agent_src_bi"] = _pkg
_spec = importlib.util.spec_from_file_location(
    "pxmx_agent_src_bi.agent", SRC / "agent.py", submodule_search_locations=[str(SRC)])
agent = importlib.util.module_from_spec(_spec)
sys.modules["pxmx_agent_src_bi.agent"] = agent
_spec.loader.exec_module(agent)

BOOT = "3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f42"


def _check(features=None, updates=None):
    """A fake os_update.check_updates that records its refresh argument."""
    seen = []

    def _f(refresh):
        seen.append(refresh)
        out = {"status": "SUCCESS", "updates": list(updates or [])}
        if features is not None:
            out["features"] = list(features)
        return out
    return _f, seen


def _no_cluster():
    async def _f():
        return {}
    return _f


def _reply(check, boot, cluster=None, refresh=True):
    """Run the real helper with the given fakes and return its reply."""
    return asyncio.run(agent.os_update_check_reply(
        refresh, check_updates=check, read_boot_id=boot,
        cluster_info=cluster or _no_cluster()))


def test_valid_boot_id_is_reported_and_feature_advertised():
    check, seen = _check(updates=[{"name": "pve-kernel"}])
    r = _reply(check, lambda: BOOT + "\n")
    assert r["boot_id"] == BOOT, r
    assert "reboot-boot-id" in r["features"] and "maintenance" in r["features"], r
    assert r["updates"] == [{"name": "pve-kernel"}] and r["status"] == "SUCCESS"
    assert seen == [True]


def test_refresh_argument_is_passed_through():
    check, seen = _check()
    _reply(check, lambda: BOOT, refresh=False)
    assert seen == [False]


def test_empty_read_reports_empty_boot_id_and_still_advertises_the_feature():
    check, _ = _check()
    r = _reply(check, lambda: "")
    assert r["boot_id"] == "", r
    assert "reboot-boot-id" in r["features"], r


def test_whitespace_only_read_is_empty_not_a_boot_id():
    check, _ = _check()
    r = _reply(check, lambda: "  \n")
    assert r["boot_id"] == "" and "reboot-boot-id" in r["features"], r


def test_failing_read_reports_empty_and_never_raises():
    def _boom():
        raise OSError("no /proc")
    check, _ = _check()
    r = _reply(check, _boom)
    assert r["boot_id"] == "" and "reboot-boot-id" in r["features"], r
    assert r["status"] == "SUCCESS", r


def test_non_string_read_is_reported_as_empty():
    check, _ = _check()
    for value in (None, 0, b"abc", ["x"]):
        r = _reply(check, lambda v=value: v)
        assert r["boot_id"] == "", (value, r)


def test_existing_features_are_kept_and_not_duplicated_by_the_helper():
    check, _ = _check(features=["usb-check"])
    r = _reply(check, lambda: BOOT)
    assert r["features"] == ["usb-check", "maintenance", "reboot-boot-id",
                             "maintenance-preflight-v1"], r


def test_missing_feature_list_still_gets_the_maintenance_and_boot_id_features():
    check, _ = _check(features=None)
    r = _reply(check, lambda: BOOT)
    assert r["features"] == ["maintenance", "reboot-boot-id", "maintenance-preflight-v1"], r


def test_cluster_info_is_added_only_when_present():
    async def _cluster():
        return {"name": "lab", "node": "pve1", "nodes": 2}
    check, _ = _check()
    assert _reply(check, lambda: BOOT, cluster=_cluster)["pve_cluster"] == {
        "name": "lab", "node": "pve1", "nodes": 2}
    assert "pve_cluster" not in _reply(check, lambda: BOOT)


def test_the_helper_makes_no_real_os_call_beyond_the_injected_ones():
    # Only the three injected callables run; the reply is built from their results alone.
    calls = []

    def _check_fake(refresh):
        calls.append("check")
        return {"status": "SUCCESS", "updates": []}

    def _boot_fake():
        calls.append("boot")
        return BOOT

    async def _cluster_fake():
        calls.append("cluster")
        return {}
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=_check_fake, read_boot_id=_boot_fake, cluster_info=_cluster_fake))
    assert calls == ["check", "cluster", "boot"] and r["boot_id"] == BOOT


def test_unreadable_boot_id_logs_a_warning(caplog):
    def _no_proc():
        raise OSError("no /proc")
    check, _ = _check()
    with caplog.at_level("WARNING", logger="PxmxAgent"):
        r = _reply(check, _no_proc)
    assert r["boot_id"] == ""
    assert any("unreadable" in rec.getMessage() and rec.levelname == "WARNING"
               for rec in caplog.records), caplog.records


def test_empty_or_malformed_boot_id_logs_a_warning(caplog):
    check, _ = _check()
    for value in ("", "not a uuid!!", 42):
        caplog.clear()
        with caplog.at_level("WARNING", logger="PxmxAgent"):
            r = _reply(check, lambda v=value: v)
        assert r["boot_id"] == "", (value, r)
        assert any("empty or malformed" in rec.getMessage() for rec in caplog.records), value


def test_valid_boot_id_logs_no_warning(caplog):
    check, _ = _check()
    with caplog.at_level("WARNING", logger="PxmxAgent"):
        _reply(check, lambda: BOOT)
    assert not [rec for rec in caplog.records if "boot id" in rec.getMessage()], caplog.records


def test_unexpected_read_error_propagates_instead_of_being_hidden():
    def _bug():
        raise RuntimeError("unexpected")
    check, _ = _check()
    with pytest.raises(RuntimeError, match="unexpected"):
        _reply(check, _bug)


def test_repeated_features_are_deduplicated_and_existing_order_kept():
    # check_updates already supplies maintenance and reboot-boot-id, plus a repeat of its own.
    check, _ = _check(features=["maintenance", "usb-check", "reboot-boot-id", "usb-check"])
    r = _reply(check, lambda: BOOT)
    assert r["features"] == ["maintenance", "usb-check", "reboot-boot-id",
                             "maintenance-preflight-v1"], r


MALFORMED_BOOT_IDS = [
    "--------",                                     # all dashes
    "3f9c2b1e",                                     # short hex (8 digits)
    "3f9c2b1e-0a7d-4c55",                           # truncated UUID
    "3f9c2b1e0a7d4c559e216b8d7a0c1f42",             # 32 hex, no hyphens
    "{3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f42}",       # braces
    "urn:uuid:3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f42",  # urn prefix
    "3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f4",          # last group one digit short
    "3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f42-extra",   # trailing group
    "zzzzzzzz-0a7d-4c55-9e21-6b8d7a0c1f42",         # non-hex digits
    "3f9c2b1e-0a7d-4c55-9e21-6b8d7a0c1f4 2",        # embedded space
]


def test_malformed_boot_ids_are_reported_empty_with_a_warning(caplog):
    check, _ = _check()
    for value in MALFORMED_BOOT_IDS:
        caplog.clear()
        with caplog.at_level("WARNING", logger="PxmxAgent"):
            r = _reply(check, lambda v=value: v)
        assert r["boot_id"] == "", (value, r)
        assert any("empty or malformed" in rec.getMessage() for rec in caplog.records), value


def test_uppercase_uuid_is_accepted_and_reported_in_canonical_lowercase():
    check, _ = _check()
    r = _reply(check, lambda: BOOT.upper() + "\n")
    assert r["boot_id"] == BOOT, r


def _cluster_fake():
    """cluster_info for a two-node cluster, so the reply is a clustered host's."""
    async def _f():
        return {"name": "lab", "node": "pve1", "nodes": 2}
    return _f


def _provider(result=None, error=None):
    """A maintenance status provider that records each action it is asked for."""
    asked = []

    async def _p(action):
        asked.append(action)
        if error is not None:
            raise error
        return dict(result)
    return _p, asked


def test_without_a_provider_the_feature_contract_is_unchanged():
    check, _ = _check(features=["existing"])
    r = _reply(check, lambda: BOOT, cluster=_cluster_fake())
    assert "maintenance-safety-v1" not in r["features"] and "maintenance_status" not in r, r
    assert r["features"] == ["existing", "maintenance", "reboot-boot-id", "maintenance-preflight-v1"], r


def test_clustered_host_with_a_provider_attaches_the_raw_status():
    status = {"status": "SUCCESS", "node": "pve1", "maintenance": False, "busy": False}
    provider, asked = _provider(status)
    check, _ = _check(updates=[{"name": "pve-kernel"}])
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_cluster_fake(), maintenance_status=provider))
    assert r["maintenance_status"] == status and asked == ["status"], r
    assert "maintenance-safety-v1" in r["features"] and r["updates"] == [{"name": "pve-kernel"}], r


def test_known_unsupported_backend_drops_a_cached_v2_marker_but_keeps_v1_and_other_features():
    # A cached or mutated check reply may already carry v2; a known-unsupported backend must not advertise it.
    status = {"status": "SUCCESS", "node": "pve1", "maintenance": False,
              "maintenance_requests_supported": False}
    provider, _ = _provider(status)
    check, _ = _check(features=["existing", "maintenance-safety-v1", "maintenance-safety-v2"])
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_cluster_fake(), maintenance_status=provider))
    assert "maintenance-safety-v2" not in r["features"], r
    assert r["features"] == ["existing", "maintenance", "reboot-boot-id", "maintenance-preflight-v1",
                             "maintenance-safety-v1"], r


def test_a_supported_backend_advertises_v1_and_v2_once_after_the_generic_features():
    provider, _ = _provider({"status": "SUCCESS", "maintenance": False, "maintenance_requests_supported": True})
    check, _ = _check(features=["existing", "maintenance-safety-v2"])
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_cluster_fake(), maintenance_status=provider))
    assert r["features"] == ["existing", "maintenance", "reboot-boot-id", "maintenance-preflight-v1",
                             "maintenance-safety-v1", "maintenance-safety-v2"], r


def _stale_check():
    """A check_updates whose (cached) result still carries an earlier cluster, status and v1/v2 proof."""
    cached = {"status": "SUCCESS", "updates": [{"name": "pve-kernel"}], "packages": ["p"], "boot_id": "old",
              "features": ["existing", "maintenance-safety-v1", "maintenance-safety-v2"],
              "pve_cluster": {"name": "old", "node": "pve9", "nodes": 3},
              "maintenance_status": {"status": "SUCCESS", "maintenance": False,
                                     "maintenance_requests_supported": True}}

    def _f(_refresh):
        return cached
    return _f, cached


def test_a_cached_result_never_lends_its_ha_proof_when_cluster_and_provider_are_absent():
    # The provider and the cluster data are gone now: nothing of the old proof may come back.
    check, cached = _stale_check()
    r = _reply(check, lambda: BOOT)
    assert "pve_cluster" not in r and "maintenance_status" not in r, r
    assert not {"maintenance-safety-v1", "maintenance-safety-v2"} & set(r["features"]), r
    assert r["features"] == ["existing", "maintenance", "reboot-boot-id", "maintenance-preflight-v1"], r
    # Generic data is kept, and the cached object itself is not mutated.
    assert r["updates"] == [{"name": "pve-kernel"}] and r["packages"] == ["p"], r
    assert "pve_cluster" in cached and cached["features"][-1] == "maintenance-safety-v2", cached


def test_a_cached_result_with_a_provider_but_no_cluster_gets_no_old_status_or_cluster():
    provider, asked = _provider({"status": "SUCCESS", "maintenance": False})
    check, _ = _stale_check()
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_no_cluster(), maintenance_status=provider))
    assert "pve_cluster" not in r and "maintenance_status" not in r and asked == [], r
    assert r["features"].count("maintenance-safety-v1") == 1, r


def test_a_cached_result_with_a_cluster_but_no_provider_gets_only_the_live_cluster():
    check, _ = _stale_check()
    r = _reply(check, lambda: BOOT, cluster=_cluster_fake())
    assert r["pve_cluster"] == {"name": "lab", "node": "pve1", "nodes": 2}, r
    assert "maintenance_status" not in r and "maintenance-safety-v1" not in r["features"], r
    assert "maintenance-safety-v2" not in r["features"], r


def test_a_pve_error_from_the_provider_is_reported_and_the_inventory_still_arrives():
    provider, _ = _provider(error=agent.pve_cmds.PveError("HA manager status is unreadable"))
    check, _ = _check(updates=[{"name": "pve-kernel"}])
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_cluster_fake(), maintenance_status=provider))
    assert r["maintenance_status"] == {"status": "ERROR", "message": "HA manager status is unreadable"}, r
    assert r["status"] == "SUCCESS" and r["updates"] == [{"name": "pve-kernel"}], r


@pytest.fixture(autouse=True)
def _ha_boot_verified(monkeypatch):
    """HA startup counts as verified here; the verifier is tested in test_maintenance_ha_proof.py."""
    monkeypatch.setattr(agent.pve_cmds, "_ha_boot_verified", True)
    monkeypatch.setattr(agent.pve_cmds, "_ha_boot_task", None)
    monkeypatch.setattr(agent.pve_cmds, "_HA_ONLINE_TIMEOUT_S", 1)  # fail fast, never a real 40 s wait
    monkeypatch.setattr(agent.pve_cmds, "_HA_ONLINE_POLL_S", 0.01)


@pytest.mark.parametrize("local", ["unknown", "offline"])
def test_production_status_provider_never_verifies_an_unexpected_local_state(monkeypatch, tmp_path, local):
    """Through the real node_maintenance provider: the raw status says maintenance unverified, so the
    hub cannot take it as a clear, while the OS inventory still arrives."""
    pve = agent.pve_cmds
    monkeypatch.setattr(pve, "_MAINT_STATE", tmp_path / "m.json")

    async def topology():
        return "pve1", True, ["pve1", "pve2"]

    async def ha(_node):
        return {"node_status": {"pve1": local, "pve2": "online"}, "service_status": {}}, [], set()

    async def no_guests(_node):
        return []
    monkeypatch.setattr(pve, "_maintenance_topology", topology)
    monkeypatch.setattr(pve, "_ha_state", ha)
    monkeypatch.setattr(pve, "running_guests_strict", no_guests)
    check, _ = _check(updates=[{"name": "pve-kernel"}])
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_cluster_fake(), maintenance_status=pve.node_maintenance))
    status = r["maintenance_status"]
    assert status["status"] == "ERROR" and status["maintenance"] is None, r
    assert status["maintenance"] is not False and "unverified" in status["message"], r
    assert r["status"] == "SUCCESS" and r["updates"] == [{"name": "pve-kernel"}], r



def test_standalone_host_does_not_ask_the_provider():
    provider, asked = _provider({"status": "SUCCESS"})
    check, _ = _check()
    r = asyncio.run(agent.os_update_check_reply(
        True, check_updates=check, read_boot_id=lambda: BOOT,
        cluster_info=_no_cluster(), maintenance_status=provider))
    assert asked == [] and "maintenance_status" not in r, r
    assert "maintenance-safety-v1" in r["features"], r


# ---- cluster_info: an unreadable topology is never a clear standalone inventory ----

_CLUSTER_ROWS = [{"type": "cluster", "name": "lab"},
                 {"type": "node", "name": "pve1", "local": 1, "online": 1},
                 {"type": "node", "name": "pve2", "local": 0, "online": 1}]


def _status_world(monkeypatch, rows):
    """Serve ``rows`` as pvesh ``/cluster/status`` (``None`` means the read fails) to the real
    cluster_info, whose topology proof also needs the matching local node name."""
    async def _run(argv, **_kw):
        """Answer only the cluster status read."""
        if rows is None or argv[2:3] != ["/cluster/status"]:
            return 1, b"", b"boom"
        return 0, json.dumps(rows).encode(), b""
    monkeypatch.setattr(agent.pve_cmds, "_run", _run)


def _stale_clustered_check(refresh):
    """A cached check result still carrying the proof of an earlier clustered reply."""
    return {"status": "SUCCESS", "updates": [], "pve_cluster": {"name": "lab", "node": "pve1", "nodes": 2},
            "maintenance_status": {"status": "SUCCESS", "maintenance": False},
            "features": ["maintenance-safety-v1", "maintenance-safety-v2"]}


@pytest.mark.parametrize("rows", [
    None, [], {"data": "x"}, ["pve1"],
    [{"type": "cluster", "name": "lab"}, {"type": "node", "name": "pve2", "local": 0, "online": 1}],
    [{"type": "node", "name": "pve1", "local": 0}],
], ids=["unreadable", "empty", "not-a-list", "non-dict-row", "cluster-without-local", "standalone-without-local"])
def test_unreadable_topology_cannot_yield_a_clear_standalone_inventory(monkeypatch, rows):
    _status_world(monkeypatch, rows)
    # Even with a stale cached clustered result, no SUCCESS standalone reply comes out of it.
    with pytest.raises(agent.pve_cmds.PveError):
        asyncio.run(agent.os_update_check_reply(
            True, check_updates=_stale_clustered_check, read_boot_id=lambda: BOOT,
            cluster_info=agent.pve_cmds.cluster_info))


@pytest.mark.parametrize("rows", [
    [{"type": "cluster", "name": ""}, *_CLUSTER_ROWS[1:]],
    [{"type": "cluster", "name": "   "}, *_CLUSTER_ROWS[1:]],
    [{"type": "cluster"}, *_CLUSTER_ROWS[1:]],
], ids=["empty-name", "blank-name", "no-name"])
def test_a_cluster_with_a_blank_name_is_an_error_not_a_standalone_host(monkeypatch, rows):
    _status_world(monkeypatch, rows)
    with pytest.raises(agent.pve_cmds.PveError):
        asyncio.run(agent.pve_cmds.cluster_info())


def test_a_verified_standalone_host_reports_no_cluster_and_drops_stale_proof(monkeypatch):
    _status_world(monkeypatch, [{"type": "node", "name": "pve1", "local": 1}])
    assert asyncio.run(agent.pve_cmds.cluster_info()) == {}
    reply = asyncio.run(agent.os_update_check_reply(
        True, check_updates=_stale_clustered_check, read_boot_id=lambda: BOOT,
        cluster_info=agent.pve_cmds.cluster_info))
    assert "pve_cluster" not in reply and "maintenance_status" not in reply, reply
    assert "maintenance-safety-v2" not in reply["features"], reply


def test_a_real_cluster_reports_name_node_and_member_count(monkeypatch):
    _status_world(monkeypatch, _CLUSTER_ROWS)
    assert asyncio.run(agent.pve_cmds.cluster_info()) == {"name": "lab", "node": "pve1", "nodes": 2}


# ---- the maintenance relay guard: only an exact _maintenance_guarded=True lets a cluster proceed ----

def _topology(clustered):
    """A fake ``_maintenance_topology`` for a clustered or a standalone host."""
    async def _f():
        """The strict three-tuple: node, clustered, every member."""
        return ("pve1", True, ["pve1", "pve2"]) if clustered else ("pve1", False, ["pve1"])
    return _f


@pytest.mark.parametrize("data", [{}, {"_maintenance_guarded": False}, {"_maintenance_guarded": "true"},
                                  {"_maintenance_guarded": 1}, {"_maintenance_guarded": None}],
                         ids=["missing", "false", "string", "int", "none"])
def test_a_clustered_host_refuses_a_request_without_the_exact_guard_marker(monkeypatch, data):
    monkeypatch.setattr(agent.pve_cmds, "_maintenance_topology", _topology(True))
    with pytest.raises(agent.pve_cmds.PveError, match="owning maintenance relay"):
        asyncio.run(agent._require_maintenance_spoke_guard(data))


def test_a_clustered_host_accepts_the_exact_guard_marker(monkeypatch):
    monkeypatch.setattr(agent.pve_cmds, "_maintenance_topology", _topology(True))
    asyncio.run(agent._require_maintenance_spoke_guard({"_maintenance_guarded": True}))


def test_a_standalone_host_keeps_the_legacy_path_without_a_marker(monkeypatch):
    monkeypatch.setattr(agent.pve_cmds, "_maintenance_topology", _topology(False))
    asyncio.run(agent._require_maintenance_spoke_guard({}))


def test_an_unreadable_topology_refuses_the_unmarked_request(monkeypatch):
    async def broken():
        """The topology cannot be proven."""
        raise agent.pve_cmds.PveError("cluster status unreadable; nothing changed")
    monkeypatch.setattr(agent.pve_cmds, "_maintenance_topology", broken)
    with pytest.raises(agent.pve_cmds.PveError):
        asyncio.run(agent._require_maintenance_spoke_guard({}))

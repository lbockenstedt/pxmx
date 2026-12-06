"""Tests for update_recovery.clear_bad_versions_older_than parity with LM.

Verifies that full lowercase 40- or 64-hex SHA entries are preserved while
numeric version cleanup still works as before.
"""
import importlib.util
import json
import pathlib
import shutil
import tempfile
import pytest

# Load PXMX agent/src/update_recovery directly by absolute path so the test
# never picks up LM's copy when CI sets PYTHONPATH to lm/core/src.
_MODULE_NAME = "pxmx_update_recovery"
_MODULE_PATH = str(pathlib.Path(__file__).parent.parent / "src" / "update_recovery.py")
_spec = importlib.util.spec_from_file_location(_MODULE_NAME, _MODULE_PATH)
_pxmx_ur = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_pxmx_ur)

clear_bad_versions_older_than = _pxmx_ur.clear_bad_versions_older_than
read_bad_versions = _pxmx_ur.read_bad_versions
_write_bad_versions = _pxmx_ur._write_bad_versions
restore_snapshot = _pxmx_ur.restore_snapshot


@pytest.fixture
def state_dir():
    """Create an isolated temp directory for bad-version state."""
    d = tempfile.mkdtemp()
    yield d
    shutil.rmtree(d)


def _populate(state_dir: str, versions: list) -> None:
    """Write *versions* into the bad-version registry of *state_dir*."""
    _write_bad_versions(set(versions), state_dir)


@pytest.mark.parametrize(
    "sha",
    [
        "a" * 40,
        "a" * 64,
        "1" * 40,
    ],
)
def test_sha_preserved_and_version_cleared(state_dir: str, sha: str) -> None:
    """SHA entries survive clear; numeric versions below threshold are removed."""
    _populate(state_dir, [sha, "1.0.9", "1.0.10"])

    removed = clear_bad_versions_older_than("1.0.10", state_dir)

    assert removed == 1, f"expected 1 removal, got {removed}"
    remaining = read_bad_versions(state_dir)
    assert sha in remaining, f"SHA {sha} should be preserved"
    assert "1.0.10" in remaining, "1.0.10 should remain"
    assert "1.0.9" not in remaining, "1.0.9 should be removed"


def test_sha_marker_preserved_after_cleanup(state_dir: str) -> None:
    """SHA survives clear_bad_versions_older_than; numeric is removed."""
    data = json.dumps({"versions": [42, "a" * 40]})
    path = pathlib.Path(state_dir) / "bad_versions.json"
    path.write_text(data)
    removed = clear_bad_versions_older_than("1.0.10", state_dir)
    assert removed == 1
    remaining = read_bad_versions(state_dir)
    assert "a" * 40 in remaining
    assert 42 not in remaining


# ── restore_snapshot tests ────────────────────────────────────────────────


@pytest.fixture
def snap_trees(tmp_path):
    """Create a backup_dir with two tree subdirs (src, WebUI)."""
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / "src").mkdir()
    (backup / "src" / "a.py").write_text("# src\n")
    (backup / "WebUI").mkdir()
    (backup / "WebUI" / "app.js").write_text("// WebUI\n")
    return backup, tmp_path / "target"


def test_required_tree_failure_returns_false(snap_trees, monkeypatch, caplog, capsys) -> None:
    """First required tree copy fails → ok=False, optional still attempted."""
    backup_dir, hub_root = snap_trees
    real_copytree = shutil.copytree

    def copytree(src, dst, **kwargs):
        if pathlib.Path(src) == backup_dir / "src":
            raise OSError("required copy failed")
        return real_copytree(src, dst, **kwargs)

    monkeypatch.setattr(_pxmx_ur.shutil, "copytree", copytree)
    assert restore_snapshot(str(backup_dir), str(hub_root), tree_list=["src", "WebUI"]) is False
    assert (hub_root / "WebUI" / "app.js").read_text() == "// WebUI\n"
    assert "required snapshot tree could not be restored" in caplog.text
    assert "snapshot restored from" not in caplog.text
    from types import SimpleNamespace

    args = SimpleNamespace(backup_dir=str(backup_dir), hub_root=str(hub_root),
                           tree=["src", "WebUI"], chown_user=None)
    assert _pxmx_ur._cli_rollback(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False
    assert "restore failed" in result["reason"]


def test_required_tree_success_returns_true(snap_trees, monkeypatch) -> None:
    """Required tree copies successfully → ok=True even if optional fails."""
    backup_dir, hub_root = snap_trees
    real_copytree = shutil.copytree

    def copytree(src, dst, **kwargs):
        if pathlib.Path(src) == backup_dir / "WebUI":
            raise OSError("optional copy failed")
        return real_copytree(src, dst, **kwargs)

    monkeypatch.setattr(_pxmx_ur.shutil, "copytree", copytree)
    assert restore_snapshot(str(backup_dir), str(hub_root), tree_list=["src", "WebUI"]) is True
    assert (hub_root / "src" / "a.py").read_text() == "# src\n"

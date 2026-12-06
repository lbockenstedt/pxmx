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

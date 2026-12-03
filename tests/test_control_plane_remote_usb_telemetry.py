"""Tests for Remote USB telemetry in the PXMX spoke's agent roster."""

import ast
import asyncio
import time
from pathlib import Path
from typing import Any, Dict, Optional

_PXMX = Path(__file__).resolve().parent.parent


def _telemetry_handler():
    """Load the production handler without importing unrelated spoke dependencies."""
    path = _PXMX / "src" / "control_plane.py"
    tree = ast.parse(path.read_text())
    control_plane = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "PxmxControlPlane"
    )
    handler = next(
        node for node in control_plane.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "_on_agent_telemetry"
    )
    module = ast.fix_missing_locations(ast.Module(body=[handler], type_ignores=[]))
    namespace = {"Any": Any, "Dict": Dict, "Optional": Optional, "time": time}
    exec(compile(module, str(path), "exec"), namespace)
    return namespace["_on_agent_telemetry"]


def test_remote_usb_telemetry_is_cached_in_the_agent_roster():
    """Expose the agent's runtime USB/IP status to PXMX roster consumers."""
    control_plane = type("ControlPlane", (), {
        "modules": {},
        "_save_disk_cache": lambda self: None,
    })()
    record = {}
    status = {"status": "active", "exported": 1, "imported": 0}

    asyncio.run(_telemetry_handler()(
        control_plane, "agent-1", record, {"remote_usb": status}))

    assert record["remote_usb"] == status


def test_malformed_remote_usb_telemetry_is_cleared_from_the_agent_roster():
    """Do not retain stale USB/IP status when a peer sends malformed telemetry."""
    control_plane = type("ControlPlane", (), {
        "modules": {},
        "_save_disk_cache": lambda self: None,
    })()
    record = {"remote_usb": {"status": "active"}}

    asyncio.run(_telemetry_handler()(
        control_plane, "agent-1", record, {"remote_usb": ["invalid"]}))

    assert record["remote_usb"] == {}

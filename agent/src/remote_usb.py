"""Reconcile allowlisted USB/IP exports and imports on a Proxmox host."""

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from . import vhci_capacity


logger = logging.getLogger("PxmxAgent")
_USBIP_PORT = 3240
_VHCI_DEVICE = Path("/sys/devices/platform/vhci_hcd.0")
_NFT_TABLE = "lm_remote_usb"
_STATE_PATH = Path("/var/lib/pxmx/remote_usb_state.json")
_VIDPID_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{4}$")
_BUSID_RE = re.compile(r"^\d+-[\d.]+$")
_REMOTE_BUSID_RE = re.compile(r"^\s*([\d]+-[\d.]+):\s+")
_REMOTE_VIDPID_RE = re.compile(r"\(([0-9a-f]{4}:[0-9a-f]{4})\)", re.IGNORECASE)
_PORT_RE = re.compile(r"^\s*Port\s+(\d+):", re.MULTILINE)
_IMPORTED_SOURCE_RE = re.compile(r"^\s*\S+\s+->\s+usbip://([0-9.]+):[0-9]+/(\d+-[\d.]+)\s*$")
_QEMU_USB_RE = re.compile(r"^\s*usb\d+\s*:\s*(.*)$", re.MULTILINE)
_HOST_RE = re.compile(r"(?:^|,)\s*host=([^,]+)")


def _private_ipv4(value: Any) -> str:
    """Return a normalized RFC1918 IPv4 address or raise for unsafe inputs."""
    try:
        address = ipaddress.ip_address(str(value).strip())
    except ValueError as exc:
        raise ValueError("USB/IP requires a valid private IPv4 address") from exc
    private_networks = (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    )
    if address.version != 4 or not any(address in network for network in private_networks):
        raise ValueError("USB/IP is restricted to RFC1918 IPv4 addresses")
    return str(address)


def _vidpids(values: Any) -> set[str]:
    """Normalize a USB/IP allowlist, ignoring malformed entries."""
    if not isinstance(values, list):
        return set()
    return {
        value.strip().lower()
        for value in values
        if isinstance(value, str) and _VIDPID_RE.fullmatch(value.strip().lower())
    }


def filter_stale_remote_usb_config(current: Any, incoming: Any) -> dict:
    """Drop only stale USB settings while preserving unrelated config updates."""
    # Validate the incoming config and inspect the saved revision.
    if not isinstance(incoming, dict):
        raise ValueError("Agent config must be an object")
    current_revision = current.get("remote_usb_revision") if isinstance(current, dict) else None
    valid_current = (
        isinstance(current_revision, int)
        and not isinstance(current_revision, bool)
        and current_revision >= 0
    )
    # Prevent legacy partial updates from replacing an established USB pairing.
    if "remote_usb_revision" not in incoming:
        if valid_current and "remote_usb" in incoming:
            filtered = dict(incoming)
            filtered.pop("remote_usb", None)
            return filtered
        return incoming
    # Reject malformed and out-of-order revisions while preserving other keys.
    revision = incoming.get("remote_usb_revision")
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("Remote USB config revision must be a non-negative integer")
    if valid_current and revision < current_revision:
        filtered = dict(incoming)
        filtered.pop("remote_usb", None)
        filtered.pop("remote_usb_revision", None)
        return filtered
    return incoming


def parse_export_busids(output: str) -> set[str]:
    """Parse bus IDs from Linux usbip's human-readable remote export listing."""
    return {
        match.group(1)
        for line in (output or "").splitlines()
        if (match := _REMOTE_BUSID_RE.match(line))
        and _BUSID_RE.fullmatch(match.group(1))
    }


def parse_export_devices(output: str) -> dict[str, str]:
    """Parse remote bus IDs and VID:PIDs from usbip's export listing."""
    devices = {}
    for line in (output or "").splitlines():
        busid = _REMOTE_BUSID_RE.match(line)
        vidpid = _REMOTE_VIDPID_RE.search(line)
        if (busid and _BUSID_RE.fullmatch(busid.group(1)) and vidpid
                and _VIDPID_RE.fullmatch(vidpid.group(1).lower())):
            devices[busid.group(1)] = vidpid.group(1).lower()
    return devices


def parse_imported_ports(output: str, *,
                         vidpids: dict[str, str] | None = None) -> dict[str, int]:
    """Parse ports and optionally collect live VID:PIDs from the same snapshot."""
    ports: dict[str, int] = {}
    current_port = None
    current_address = None
    current_busid = None
    current_vidpid = None
    for line in (output or "").splitlines():
        match = _PORT_RE.match(line)
        if match:
            # Finish the previous complete record before moving to this port.
            if current_port is not None and current_address and current_busid:
                key = f"{current_address}/{current_busid}"
                ports[key] = current_port
                if vidpids is not None and current_vidpid:
                    vidpids[key] = current_vidpid
            current_port = int(match.group(1))
            current_address = None
            current_busid = None
            current_vidpid = None
            continue
        if current_port is None:
            continue
        if product := _REMOTE_VIDPID_RE.search(line):
            current_vidpid = product.group(1).lower()
        if "Remote host:" in line:
            current_address = line.split("Remote host:", 1)[1].strip()
        elif "Remote busid:" in line:
            current_busid = line.split("Remote busid:", 1)[1].strip()
        elif match := _IMPORTED_SOURCE_RE.match(line):
            current_address, current_busid = match.groups()
    # Include the final record, which has no following port marker.
    if current_port is not None and current_address and current_busid:
        key = f"{current_address}/{current_busid}"
        ports[key] = current_port
        if vidpids is not None and current_vidpid:
            vidpids[key] = current_vidpid
    return ports


def _imported_ports(*, vidpids: dict[str, str] | None = None) -> dict[str, int]:
    """Return live ports, optionally collecting their device certificate IDs."""
    result = _run(["usbip", "port"], timeout=15, check=False)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        if "open vhci_driver" in detail.casefold() and not _VHCI_DEVICE.exists():
            return {}
        raise RuntimeError(
            "usbip port returned %d: %s" % (result.returncode, detail)
        )
    return parse_imported_ports(result.stdout, vidpids=vidpids)


def _wait_for_import(key: str) -> dict[str, int]:
    """Allow bounded kernel enumeration before rejecting a successful attach."""
    deadline = time.monotonic() + 5
    detail = ""
    while True:
        try:
            current = _imported_ports()
        except RuntimeError as exc:
            detail = str(exc)
        else:
            if key in current:
                return current
            detail = "device not yet present in usbip port"
        # A successful attach precedes asynchronous VHCI device enumeration.
        if time.monotonic() >= deadline:
            raise RuntimeError(f"usbip attach verification failed for {key}: {detail}")
        time.sleep(0.25)


def parse_qemu_usb_reservations(contents: list[str]) -> tuple[set[str], set[str]]:
    """Return bus IDs and VID:PIDs already assigned in QEMU VM configs."""
    busids: set[str] = set()
    vidpids: set[str] = set()
    for text in contents:
        for line in _QEMU_USB_RE.findall(text or ""):
            match = _HOST_RE.search(line)
            if not match:
                continue
            host = match.group(1).strip().lower()
            if _VIDPID_RE.fullmatch(host):
                vidpids.add(host)
            elif re.fullmatch(r"\d+-[\d.]+", host):
                busids.add(host)
    return busids, vidpids


def _bound_busids() -> set[str]:
    """Return currently exported devices so stale state cannot skip a rebind."""
    driver_dir = Path("/sys/bus/usb/drivers/usbip-host")
    try:
        return {
            entry.name for entry in driver_dir.iterdir()
            if _BUSID_RE.fullmatch(entry.name)
        }
    except FileNotFoundError:
        return set()


def firewall_rules(listen_address: str | None, clients: list[str]) -> str:
    """Build an atomic nftables update that denies USB/IP except exact peers."""
    lines = [f"flush chain inet {_NFT_TABLE} input"]
    if listen_address:
        listen = _private_ipv4(listen_address)
        for client in sorted({_private_ipv4(item) for item in clients}):
            lines.append(
                f"add rule inet {_NFT_TABLE} input ip daddr {listen} "
                f"tcp dport {_USBIP_PORT} ip saddr {client} accept"
            )
    lines.append(f"add rule inet {_NFT_TABLE} input tcp dport {_USBIP_PORT} drop")
    return "\n".join(lines) + "\n"


def _run(argv: list[str], *, input_text: str | None = None,
         timeout: int = 30, check: bool = True) -> subprocess.CompletedProcess:
    """Run a bounded host command and surface failures with useful output."""
    result = subprocess.run(
        argv, input=input_text, capture_output=True, text=True, timeout=timeout,
    )
    if check and result.returncode:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"{argv[0]} failed ({result.returncode}): {detail[:400]}")
    return result


def _load_state() -> dict:
    """Load this manager's persisted USB/IP ownership state."""
    # A missing state file is a normal first-run condition.
    try:
        value = json.loads(_STATE_PATH.read_text())
    except FileNotFoundError:
        return {"bound": [], "attached": {}}
    if not isinstance(value, dict):
        raise ValueError("USB/IP state file is not a JSON object")
    attached = value.get("attached")
    # Validate persisted identifiers before using them in host commands.
    return {
        "bound": [
            item for item in value.get("bound", [])
            if isinstance(item, str) and _BUSID_RE.fullmatch(item)
        ] if isinstance(value.get("bound", []), list) else [],
        "attached": {
            str(key): int(port)
            for key, port in (attached.items() if isinstance(attached, dict) else [])
            if isinstance(key, str) and str(port).isdigit()
        },
    }


def _save_state(state: dict) -> None:
    """Atomically persist manager-owned USB/IP bus and port IDs."""
    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = _STATE_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True) + "\n")
    os.replace(temporary, _STATE_PATH)


def _ensure_dependencies() -> None:
    """Install USB/IP tools and nftables only when the feature is enabled."""
    if shutil.which("usbip") and shutil.which("usbipd") and shutil.which("nft"):
        return
    _run(["apt-get", "update", "-qq"], timeout=180)
    _run(["apt-get", "install", "-y", "usbip", "nftables"], timeout=300)
    if not (shutil.which("usbip") and shutil.which("usbipd") and shutil.which("nft")):
        raise RuntimeError("USB/IP or nftables tools are still unavailable after installation")


def _ensure_firewall() -> None:
    """Create the dedicated input chain without touching other firewall rules."""
    table = _run(["nft", "list", "table", "inet", _NFT_TABLE], check=False)
    chain = (None if table.returncode else
             _run(["nft", "list", "chain", "inet", _NFT_TABLE, "input"], check=False))
    if table.returncode or chain.returncode:
        commands = []
        if table.returncode:
            commands.append(f"add table inet {_NFT_TABLE}")
        commands.extend([
            f"add chain inet {_NFT_TABLE} input {{ type filter hook input priority -100; policy accept; }}",
            f"add rule inet {_NFT_TABLE} input tcp dport {_USBIP_PORT} drop",
        ])
        _run(["nft", "-f", "-"], input_text="\n".join(commands) + "\n")


def _apply_firewall(listen_address: str | None, clients: list[str]) -> None:
    """Install a fail-closed, exact source/destination filter for USB/IP."""
    _ensure_firewall()
    _run(["nft", "-f", "-"], input_text=firewall_rules(listen_address, clients))


def _usbip_service() -> str:
    """Install and start a foreground systemd service for usbipd."""
    executable = shutil.which("usbipd")
    if not executable:
        raise RuntimeError("usbipd is not installed")
    unit = (
        "[Unit]\nDescription=LM Remote USB/IP server\nAfter=network.target\n\n"
        "[Service]\nType=simple\nExecStart=" + executable + "\n"
        "Restart=on-failure\nRestartSec=3\n\n[Install]\nWantedBy=multi-user.target\n"
    )
    service_path = Path("/etc/systemd/system/lm-remote-usbipd.service")
    if not service_path.exists() or service_path.read_text() != unit:
        temporary = service_path.with_suffix(".tmp")
        temporary.write_text(unit)
        os.replace(temporary, service_path)
        _run(["systemctl", "daemon-reload"])
    _run(["systemctl", "start", "lm-remote-usbipd.service"])


def _stop_usbip_service() -> None:
    """Stop only the service managed by this module."""
    if shutil.which("systemctl"):
        _run(["systemctl", "stop", "lm-remote-usbipd.service"], check=False)


def _remove_firewall() -> None:
    """Remove only the dedicated firewall table after the daemon has stopped."""
    _run(["nft", "delete", "table", "inet", _NFT_TABLE], check=False)


def _disable_exporter(state: dict) -> None:
    """Block USB/IP first, then release only this manager's exports."""
    table_exists = False
    if shutil.which("nft"):
        table_exists = _run(
            ["nft", "list", "table", "inet", _NFT_TABLE], check=False
        ).returncode == 0
    if table_exists:
        _apply_firewall(None, [])
    _release_exports(state)
    _stop_usbip_service()
    if table_exists:
        _remove_firewall()


def _assigned_busids(agent: Any) -> set[str]:
    """Reserve both local assignments and buses with a clone in flight."""
    if not getattr(agent, "cs_enabled", False):
        return set()
    from . import usb_provision
    state = usb_provision.load_usb_state()
    assigned = {str(busid) for busid in (state.get("bus_to_vmid") or {})}
    for item in (usb_provision.current_prov_run() or {}).get("items", []):
        if item.get("status") == "provisioning" and item.get("bus"):
            assigned.add(str(item["bus"]))
    return assigned


def _qemu_reservations() -> tuple[set[str], set[str]]:
    """Read configured QEMU USB passthroughs before choosing new exports."""
    config_dir = Path("/etc/pve/qemu-server")
    contents = []
    for path in config_dir.glob("*.conf"):
        try:
            contents.append(path.read_text(errors="replace"))
        except OSError as exc:
            raise RuntimeError(f"cannot inspect VM USB assignments in {path}: {exc}") from exc
    return parse_qemu_usb_reservations(contents)


def _present_allowlisted(allowed_vidpids: set[str], assigned: set[str]) -> set[str]:
    """Keep live certified exports; exclude local reservations from new exports."""
    from . import usb_provision
    present = usb_provision.scan_present_dongles(allowed_vidpids)
    reserved_busids, reserved_vidpids = _qemu_reservations()
    exported = _bound_busids()
    return {
        busid for busid, device in present.items()
        if busid in exported or (
            busid not in assigned
            and busid not in reserved_busids
            and str(device.get("vidpid", "")).lower() not in reserved_vidpids
        )
    }


def _unbind(busids: list[str]) -> None:
    """Release only bus IDs recorded as bound by this manager."""
    for busid in busids:
        if not _BUSID_RE.fullmatch(busid):
            continue
        _run(["usbip", "unbind", "-b", busid], timeout=15, check=False)


def _release_exports(state: dict) -> None:
    """Release persisted and live USB/IP bindings before disabling exports."""
    busids = set(state.get("bound", [])) | _bound_busids()
    _unbind(sorted(busids))
    state["bound"] = []


def _reconcile_exporter(config: dict, agent: Any, state: dict) -> tuple[int, dict]:
    """Apply exporter firewall, bind certified USB devices, and start usbipd."""
    # Validate peer inputs and install the peer-only firewall before binding.
    listen = _private_ipv4(config.get("address"))
    clients = sorted({_private_ipv4(item) for item in config.get("allowed_clients", [])})
    allowed = _vidpids(config.get("vidpids"))
    _apply_firewall(listen, clients)
    if not clients or not allowed:
        _stop_usbip_service()
        _release_exports(state)
        return 0, state
    _run(["modprobe", "usbip_host"])
    desired = _present_allowlisted(allowed, _assigned_busids(agent))
    previous = set(state.get("bound", []))
    current = _bound_busids()
    # Remove stale kernel bindings before binding the current certified set.
    _unbind(sorted((previous | current) - desired))
    for busid in sorted(desired):
        if busid not in current:
            _run(["usbip", "bind", "-b", busid], timeout=15)
    state["bound"] = sorted(desired)
    _usbip_service()
    return len(desired), state


def _detach_all_imports(ports: dict[str, int]) -> None:
    """Detach every live USB/IP port so the VHCI module can be reloaded safely."""
    for port in ports.values():
        _run(["usbip", "detach", "-p", str(port)], timeout=15)
    # A detach can return 0 while usbip still lists the port for a moment, so poll
    # boundedly (same pattern as _wait_for_import) instead of checking once.
    deadline = time.monotonic() + 5
    while _imported_ports():
        if time.monotonic() >= deadline:
            raise RuntimeError("USB/IP ports are still attached after detach")
        time.sleep(0.25)


def _check_importer_capacity(current: dict[str, int]) -> dict[str, int]:
    """Monitor VHCI capacity independently of whether certified devices are available."""
    vhci_capacity.ensure_capacity(
        lambda: _detach_all_imports(dict(current)), run=vhci_capacity._run
    )
    return _imported_ports()


def _reconcile_importer(sources: list[dict], state: dict) -> tuple[int, dict]:
    """Attach certified remote USB devices and detach stale manager-owned ports."""
    desired: dict[str, str] = {}
    live_vidpids: dict[str, str] = {}
    current = _imported_ports(vidpids=live_vidpids)
    attached = dict(state.get("attached") or {})
    # Restrict remote candidates to VID:PIDs in the platform-certified list.
    try:
        for source in sources:
            address = _private_ipv4(source.get("address"))
            allowed = _vidpids(source.get("vidpids"))
            if not allowed:
                continue
            # usbipd omits in-use devices from list -r; certify live imports too.
            for key in current:
                if (key.rsplit("/", 1)[0] == address
                        and live_vidpids.get(key) in allowed):
                    desired[key] = address
            output = _run(["usbip", "list", "-r", address], timeout=20).stdout
            for busid, vidpid in parse_export_devices(output).items():
                if vidpid in allowed:
                    desired[f"{address}/{busid}"] = address
    except Exception as exc:
        # An incomplete source list cannot prove existing imports remain allowed.
        for port in current.values():
            try:
                _run(["usbip", "detach", "-p", str(port)], timeout=15, check=False)
            except Exception as detach_exc:
                logger.warning(
                    "Remote USB fail-closed detach failed for port %s: %s",
                    port, detach_exc)
        try:
            remaining = _imported_ports()
        except Exception:
            state["attached"] = dict(current)
            raise
        state["attached"] = dict(remaining)
        if sources:
            remaining = _check_importer_capacity(remaining)
            state["attached"] = dict(remaining)
        if remaining:
            raise RuntimeError(
                "USB/IP source discovery failed and existing imports could not all be detached"
            ) from exc
        raise

    # Live kernel state also recovers stale attachments when the state file is lost.
    pre_detach = dict(current)
    for key, port in list(current.items()):
        if key not in desired:
            try:
                _run(["usbip", "detach", "-p", str(port)], timeout=15)
            except Exception as detach_exc:
                logger.warning(
                    "Remote USB detach failed for port %s: %s", port, detach_exc)
            current.pop(key, None)
            attached.pop(key, None)

    # Verify that all stale imports were actually detached.
    try:
        remaining = _imported_ports()
    except Exception:
        state["attached"] = pre_detach
        raise
    stale_live = {k for k in remaining if k not in desired}
    if stale_live:
        state["attached"] = dict(remaining)
        raise RuntimeError(
            "usbip detach failed: stale imports still attached: %s" % stale_live
        )

    # Discard saved ownership entries that the kernel no longer reports.
    for key in list(attached):
        if key not in current:
            attached.pop(key, None)

    if sources:
        # Keep the capacity monitor running even when no certified device is available.
        # Re-read the live ports whatever the reload reported: a detach can remove
        # some ports before it fails, and detached=False would leave them in the snapshot.
        current = _check_importer_capacity(current)
        attached = {}
    # Attach only remaining approved devices and refresh kernel port numbers.
    for key, address in desired.items():
        if key in current:
            attached[key] = current[key]
            continue
        busid = key.rsplit("/", 1)[1]
        if not _BUSID_RE.fullmatch(busid):
            continue
        _run(["usbip", "attach", "-r", address, "-b", busid], timeout=30)
        current = _wait_for_import(key)
        attached[key] = current[key]
    state["attached"] = attached
    return len(attached), state


def reconcile(config: dict, agent: Any) -> dict:
    """Apply the desired exporter/importer roles and return a status snapshot."""
    # Normalize role config and recover the last known ownership state.
    state = _load_state()
    exporter = config.get("exporter") if isinstance(config, dict) else None
    importer = config.get("importer") if isinstance(config, dict) else None
    exporter = exporter if isinstance(exporter, dict) else {}
    importer = importer if isinstance(importer, dict) else {}
    export_enabled = exporter.get("enabled") is True
    sources = importer.get("sources") if isinstance(importer.get("sources"), list) else []
    import_enabled = bool(sources)

    # Inspect live imports too; saved state can be missing after an agent restart.
    live_imports = _imported_ports() if shutil.which("usbip") else {}
    if (not export_enabled and not import_enabled and not state["bound"]
            and not state["attached"] and not _bound_busids() and not live_imports):
        if shutil.which("systemctl"):
            _stop_usbip_service()
        if shutil.which("nft"):
            _remove_firewall()
        return {"status": "disabled", "exported": 0, "imported": 0, "checked_at": time.time()}

    exported_count = 0
    # Dependencies are needed only while either role has desired state.
    try:
        _ensure_dependencies()
    except Exception:
        _disable_exporter(state)
        _save_state(state)
        raise
    if export_enabled:
        try:
            exported_count, state = _reconcile_exporter(exporter, agent, state)
        except Exception:
            _disable_exporter(state)
            _save_state(state)
            raise
    else:
        _disable_exporter(state)

    # An importer outage must not tear down a healthy local exporter.
    import_error = None
    imported_count = 0
    try:
        imported_count, state = _reconcile_importer(sources, state)
    except Exception as exc:
        import_error = str(exc)[:240]
        imported_count = len(state.get("attached") or {})

    # Persist successful partial state and report each role independently.
    _save_state(state)
    if export_enabled:
        if not exporter.get("allowed_clients"):
            exporter_status = "waiting_for_pairing"
        elif not _vidpids(exporter.get("vidpids")) or not exported_count:
            exporter_status = "waiting_for_devices"
        else:
            exporter_status = "active"
    else:
        exporter_status = "disabled"
    if import_error:
        importer_status = "error"
    elif import_enabled:
        importer_status = "active" if imported_count else "waiting_for_devices"
    else:
        importer_status = "disabled"
    if import_error:
        return {
            "status": "partial" if exporter_status == "active" else "error",
            "message": f"importer: {import_error}",
            "exported": exported_count,
            "imported": imported_count,
            "exporter_status": exporter_status,
            "importer_status": importer_status,
            "vhci_capacity": vhci_capacity.summary() if import_enabled else None,
            "checked_at": time.time(),
        }
    if exported_count or imported_count:
        status = "active"
    elif exporter_status == "waiting_for_pairing" and not import_enabled:
        status = "waiting_for_pairing"
    elif export_enabled or import_enabled:
        status = "waiting_for_devices"
    else:
        status = "disabled"
    return {
        "status": status,
        "exported": exported_count,
        "imported": imported_count,
        "exporter_status": exporter_status,
        "importer_status": importer_status,
        "vhci_capacity": vhci_capacity.summary() if import_enabled else None,
        "checked_at": time.time(),
    }


def _tenant_scope_error(config: dict, agent: Any) -> str | None:
    """Return a fail-closed reason when USB/IP config no longer matches agent scope."""
    remote = config if isinstance(config, dict) else {}
    exporter = remote.get("exporter") if isinstance(remote.get("exporter"), dict) else {}
    importer = remote.get("importer") if isinstance(remote.get("importer"), dict) else {}
    active = exporter.get("enabled") is True or bool(importer.get("sources"))
    if not active:
        return None
    expected = str(remote.get("owner_tenant_id") or "").strip().casefold()
    cs_config = (getattr(agent, "config", {}) or {}).get("client_simulation") or {}
    actual = str(cs_config.get("tenant_id") or "").strip().casefold()
    if not expected or not actual or expected != actual:
        return "remote USB tenant does not match the agent's current tenant"
    if importer.get("sources") and cs_config.get("enabled") is not True:
        return "Client Simulation must remain enabled for a USB/IP importer"
    return None


def export_intent_busids(agent: Any) -> set[str]:
    """Return present certified buses only for a valid hub-confirmed exporter."""
    # Never authorize local VM retirement from unconfirmed or invalid pairing data.
    if not getattr(agent, "_remote_usb_config_synced", False):
        return set()
    config = getattr(agent, "config", {}) or {}
    remote = config.get("remote_usb") or {}
    if not isinstance(remote, dict) or _tenant_scope_error(remote, agent):
        return set()
    exporter = remote.get("exporter")
    if not isinstance(exporter, dict) or exporter.get("enabled") is not True:
        return set()
    allowed = _vidpids(exporter.get("vidpids"))
    clients = exporter.get("allowed_clients")
    if not allowed or not isinstance(clients, list) or not clients:
        return set()
    try:
        _private_ipv4(exporter.get("address"))
        for client in clients:
            _private_ipv4(client)
    except ValueError:
        return set()
    # Match the exporter's certified-device scan, before local reservations filter it.
    from . import usb_provision
    return set(usb_provision.scan_present_dongles(allowed))


async def run_loop(agent: Any) -> None:
    """Periodically apply hub-confirmed USB/IP config away from the event loop."""
    while True:
        if getattr(agent, "_remote_usb_config_synced", False):
            try:
                # Disable stale bindings if an agent's tenant or CS role changed.
                usb_config = agent.config.get("remote_usb") or {}
                scope_error = _tenant_scope_error(usb_config, agent)
                if scope_error:
                    await asyncio.to_thread(reconcile, {}, agent)
                    agent._remote_usb_status = {
                        "status": "blocked",
                        "message": scope_error,
                        "checked_at": time.time(),
                    }
                    await asyncio.sleep(30)
                    continue
                agent._remote_usb_status = await asyncio.to_thread(
                    reconcile, usb_config, agent
                )
                failures = dict(getattr(agent, "_remote_usb_teardown_failures", {}))
                if failures:
                    agent._remote_usb_status.update({
                        "status": ("error" if agent._remote_usb_status.get("status") == "error"
                                   else "partial"),
                        "message": "; ".join(filter(None, [
                            agent._remote_usb_status.get("message"),
                            "Local Client-Sim VM teardown failed; retrying",
                        ])),
                        "local_vm_teardown_failures": failures,
                    })
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("remote_usb reconcile failed: %s", exc, exc_info=True)
                agent._remote_usb_status = {
                    "status": "error", "message": str(exc)[:240], "checked_at": time.time(),
                }
        await asyncio.sleep(30)

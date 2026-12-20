"""Check the generated non-root bridge unit independently of the host agent."""
from pathlib import Path


def test_bridge_bounds_sudo_without_granting_ambient_privileges():
    """Only the sudo child needs the identity and audit capabilities."""
    text = (Path(__file__).resolve().parents[1] / "install_pxmx.sh").read_text()
    unit = text.split("cat <<EOF > /etc/systemd/system/lm-pxmx.service", 1)[1].split("\nEOF", 1)[0]
    settings = dict(line.split("=", 1) for line in unit.splitlines() if line.startswith(
        ("AmbientCapabilities=", "CapabilityBoundingSet=")))
    assert settings["AmbientCapabilities"] == "CAP_NET_BIND_SERVICE"
    assert set(settings["CapabilityBoundingSet"].split()) == {
        "CAP_NET_BIND_SERVICE", "CAP_SETUID", "CAP_SETGID", "CAP_SETPCAP", "CAP_AUDIT_WRITE"}

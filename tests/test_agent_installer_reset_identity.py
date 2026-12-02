"""agent/install_agent.sh keeps INSTALL_UUID on re-install and drops it on --reset-identity.

Runs the real secret-preservation and .env-writing sections of the installer
(extracted by their section markers) against a temp INSTALL_DIR.
"""
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "agent" / "install_agent.sh"


def _write_env(tmp_path, reset):
    """Run the installer's .env sections with an existing .env; return the new .env text."""
    lines = SCRIPT.read_text().splitlines()
    start = next(i for i, l in enumerate(lines) if l.startswith("# ── Preserve existing AGENT_SECRET"))
    end = next(i for i, l in enumerate(lines) if l.startswith("# ── Systemd service"))
    (tmp_path / ".env").write_text(
        "AGENT_SECRET=oldsecret\nINSTALL_UUID=714d7a14-aaaa\nINSTALL_UUID_MACHINE=fp1\n")
    harness = (
        f'INSTALL_DIR="{tmp_path}"; RESET_IDENTITY={1 if reset else 0}\n'
        'AGENT_SECRET=""; ONBOARDING_PSK=""; TENANT_HINT=""; SPOKE_IP=""; SPOKE_URL=""; AGENT_ID_LINE=""\n'
        + "\n".join(lines[start:end]) + "\n"
    )
    subprocess.run(["bash", "-c", harness], check=True, capture_output=True)
    return (tmp_path / ".env").read_text()


def test_reinstall_keeps_install_uuid_and_secret(tmp_path):
    env = _write_env(tmp_path, reset=False)
    assert "INSTALL_UUID=714d7a14-aaaa" in env
    assert "INSTALL_UUID_MACHINE=fp1" in env
    assert "AGENT_SECRET=oldsecret" in env


def test_reset_identity_drops_install_uuid_and_secret(tmp_path):
    env = _write_env(tmp_path, reset=True)
    assert "INSTALL_UUID" not in env
    assert "AGENT_SECRET=\n" in env

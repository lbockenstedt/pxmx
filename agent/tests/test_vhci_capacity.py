"""VHCI capacity: maxima verification, fail-closed install, safe reload and wiring.

Every host effect is faked: sysfs trees, the marker, the kernel release and the
command runner. Nothing here loads a module, runs apt or touches /var/lib/pxmx.
"""

import pathlib
import shutil
import subprocess
import sys
import itertools

import pytest

from src import remote_usb, vhci_capacity as vc
from vhci_fakes import FakeSystemd

KERNEL = "6.8.12-4-pve"
PATCHED = "PATCHEDSRC"
ORIGINAL_SRC = "ORIGINALSRC"
BUILD_VERSION = "lm-vhci-" + "a" * 64
BUILD_ID = "a" * 64
IN_TREE_PATH = "/lib/modules/6.8.12-4-pve/kernel/drivers/usb/usbip/vhci-hcd.ko.zst"
ARTIFACT = {}  # path of the fake DKMS artifact that modinfo -n resolves to
INSTALL_BLOCK_END = "# ── Kernel crash-hardening"
INSTALLER = pathlib.Path(__file__).resolve().parents[1] / "install_agent.sh"


def _set_live(root, srcversion, controllers, hs=15, ss=15):
    """Write a fake sysfs tree shaped like upstream vhci_sysfs.c.

    Every controller directory ``platform/vhci_hcd.N`` is created, but the status
    files all live under ``platform/vhci_hcd.0``: ``status`` for controller 0 and
    ``status.N`` for the others. Directories other than vhci_hcd.0 stay empty.
    """
    module = root / "module" / "vhci_hcd"
    module.mkdir(parents=True, exist_ok=True)
    (module / "srcversion").write_text(srcversion + "\n")
    version = module / "version"
    if srcversion == PATCHED:
        version.write_text(BUILD_VERSION + "\n")
    else:
        version.unlink(missing_ok=True)
    platform = root / "platform"
    for old in platform.glob("vhci_hcd.*") if platform.exists() else []:
        for child in old.iterdir():
            child.unlink()
        old.rmdir()
    for index in range(controllers):
        (platform / f"vhci_hcd.{index}").mkdir(parents=True, exist_ok=True)
        lines = ["hub port sta spd dev sockfd local_busid"]
        lines += [f"hs {port:04d} 004 000 00000000 000000 0-0" for port in range(hs)]
        lines += [f"ss {port:04d} 004 000 00000000 000000 0-0" for port in range(ss)]
        name = "status" if index == 0 else f"status.{index}"
        (platform / "vhci_hcd.0" / name).write_text("\n".join(lines) + "\n")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Point the helper at a temp sysfs, marker and kernel; return the fake root."""
    monkeypatch.setattr(vc, "PLATFORM_DIR", tmp_path / "platform")
    monkeypatch.setattr(vc, "SYS_MODULE_DIR", tmp_path / "module" / "vhci_hcd")
    monkeypatch.setattr(vc, "MARKER_PATH", tmp_path / "state" / "vhci_capacity.json")
    monkeypatch.setattr(vc, "_kernel", lambda: KERNEL)
    monkeypatch.setattr(vc, "secure_boot_enabled", lambda path=None: False)
    monkeypatch.setattr(vc, "signature_enforced", lambda sig, cfg: False)
    _set_live(tmp_path, ORIGINAL_SRC, controllers=8, hs=1, ss=1)
    root = tmp_path / "state" / "artifacts"
    monkeypatch.setattr(vc, "ARTIFACT_ROOT", root)
    artifact = root / BUILD_ID / "patched.ko"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("patched")
    ARTIFACT["path"] = str(artifact)
    ARTIFACT.pop("build_version", None)
    image = tmp_path / "vmlinuz"
    image.write_text("kernel")
    monkeypatch.setattr(vc, "_kernel_image", lambda kernel: image)
    _place_in_tree(tmp_path, monkeypatch)
    return tmp_path


def _installed_marker(**extra):
    """Return a marker as install() leaves it for the running kernel."""
    recovery = vc.ARTIFACT_ROOT / BUILD_ID / ("original" + "".join(pathlib.Path(IN_TREE_PATH).suffixes))
    original = pathlib.Path(IN_TREE_PATH)
    recovery.write_bytes(original.read_bytes() if original.is_file() else b"in-tree")
    marker = {"status": "installed", "kernel": KERNEL, "srcversion": PATCHED,
              "module_version": BUILD_VERSION, "build_id": BUILD_ID,
              "original_path": IN_TREE_PATH, "artifact": ARTIFACT["path"],
              "recovery_path": str(recovery), "original_sha256": vc._artifact_digest(str(recovery)),
              "source_package": f"proxmox-kernel-{KERNEL}-signed", "source_version": "6.8.12-4",
              "architecture": "amd64", "image_sha256": vc._artifact_digest(str(vc._kernel_image(KERNEL))),
              "artifact_sha256": vc._artifact_digest(ARTIFACT["path"])}
    marker.update(extra)
    return marker


def _run_factory(calls, handlers=None):
    """Return a fake command runner that records argv and answers from handlers."""
    handlers = handlers or {}

    def run(argv, timeout=None, cwd=None):
        if argv[0] not in ("modinfo", "dpkg-query"):  # read-only lookups are not interesting call history
            calls.append(tuple(argv))
        for prefix, handler in handlers.items():
            if tuple(argv[:len(prefix)]) == prefix:
                code, out = handler(argv)
                return subprocess.CompletedProcess(argv, code, out, "")
        if argv[:2] == ["modinfo", "-n"]:
            return subprocess.CompletedProcess(argv, 0, IN_TREE_PATH + "\n", "")
        if argv[:2] == ["dpkg-query", "-S"]:
            return subprocess.CompletedProcess(argv, 0, f"proxmox-kernel-{KERNEL}-signed: {argv[2]}\n", "")
        if argv[:2] == ["dpkg-query", "-W"]:
            return subprocess.CompletedProcess(argv, 0, "6.8.12-4|amd64|installed", "")
        if argv[:2] == ["modinfo", "-F"]:
            field, target = argv[2], argv[3] if len(argv) > 3 else "vhci_hcd"
            is_artifact = target == ARTIFACT["path"]
            values = {
                "vermagic": f"{KERNEL} SMP mod_unload modversions",
                "srcversion": PATCHED if is_artifact else ORIGINAL_SRC,
                "version": BUILD_VERSION if is_artifact else "",
                "signer": "test-key" if is_artifact else "",
            }
            return subprocess.CompletedProcess(argv, 0, values.get(field, "") + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return run


def _build(run, proof=lambda: True):
    """Run the build transaction the way the unit's worker does: a building claim, then the flow.

    The claim comes with its fence, as the scheduler writes it, so the terminal record can
    be written and the fence retired the same way it is for a real build.
    """
    if vc.load_marker().get("build_token") != "T":
        vc.save_marker({"status": "building", "kernel": KERNEL, "build_token": "T", "build_id": "claim"})
    if not vc._fence_matches("T"):
        vc._create_fence({"token": "T", "kernel": KERNEL, "build_id": "claim"})
    return vc._install_locked(vc.BuildRunner(run, "T", proof))


# ── maxima verification ──────────────────────────────────────────────────────

def test_verify_capacity_accepts_exact_target(host):
    """8 controllers with 15 HS and 15 SS ports each is the full 120-per-pool target."""
    _set_live(host, PATCHED, controllers=8)
    assert vc.verify_capacity(vc.count_runtime_capacity()) is None
    assert vc.PORTS_PER_POOL == 120 and (vc.TARGET_HC_PORTS, vc.TARGET_NR_HCS) == (15, 8)


@pytest.mark.parametrize("controllers,hs,ss,fragment", [
    (1, 15, 15, "1 VHCI controllers"),
    (8, 8, 15, "HS ports per controller"),
    (8, 15, 1, "SS ports per controller"),
])
def test_verify_capacity_names_the_shortfall(host, controllers, hs, ss, fragment):
    """Each shortfall is reported with the measured value, never as success."""
    _set_live(host, PATCHED, controllers=controllers, hs=hs, ss=ss)
    reason = vc.verify_capacity(vc.count_runtime_capacity())
    assert reason and fragment in reason


def test_real_layout_8_controllers_verifies(host):
    """Upstream layout: status files exist only under vhci_hcd.0, and 8 controllers verify.

    Without the fix, the count read vhci_hcd.N/status, which does not exist for N > 0,
    so the full target was reported as an unreadable-sysfs error.
    """
    _set_live(host, PATCHED, controllers=8)
    platform = host / "platform"
    assert (platform / "vhci_hcd.0" / "status.7").is_file()
    assert not (platform / "vhci_hcd.5" / "status").exists()
    capacity = vc.count_runtime_capacity()
    assert capacity["controllers"] == 8
    assert vc.verify_capacity(capacity) is None


def test_missing_nonzero_status_fails_closed(host):
    """A controller whose status.N file is missing is an explicit error, never a short count."""
    _set_live(host, PATCHED, controllers=8)
    (host / "platform" / "vhci_hcd.0" / "status.7").unlink()
    reason = vc.verify_capacity(vc.count_runtime_capacity())
    assert reason and reason.startswith("cannot read vhci sysfs")


def test_verify_capacity_reports_unreadable_sysfs(host):
    """A status file that cannot be read is an explicit error, not a count of zero."""
    _set_live(host, PATCHED, controllers=1)
    status = host / "platform" / "vhci_hcd.0" / "status"
    status.unlink()
    status.mkdir()
    reason = vc.verify_capacity(vc.count_runtime_capacity())
    assert reason and reason.startswith("cannot read vhci sysfs")


def test_verify_capacity_with_no_controllers_is_not_loaded(host):
    """With no VHCI controllers the reason says so; it never passes."""
    _set_live(host, PATCHED, controllers=0)
    assert "0 VHCI controllers" in vc.verify_capacity(vc.count_runtime_capacity())


def test_patch_header_raises_both_limits_to_target():
    """Both compile-time macros are rewritten exactly once to 15 and 8."""
    text = "#define VHCI_HC_PORTS 8\n#define VHCI_NR_HCS 1\n"
    patched = vc.patch_header(text)
    assert "#define VHCI_HC_PORTS 15" in patched
    assert "#define VHCI_NR_HCS 8" in patched


@pytest.mark.parametrize("text", [
    "#define VHCI_NR_HCS 1\n",
    "#define VHCI_HC_PORTS 8\n#define VHCI_HC_PORTS 8\n#define VHCI_NR_HCS 1\n",
])
def test_patch_header_refuses_unexpected_layout(text):
    """A missing or duplicated macro fails the build instead of a half-patched module."""
    with pytest.raises(ValueError):
        vc.patch_header(text)


REAL_HEADER = """#ifdef CONFIG_USBIP_VHCI_HC_PORTS
#define VHCI_HC_PORTS CONFIG_USBIP_VHCI_HC_PORTS
#else
#define VHCI_HC_PORTS 8
#endif

#ifdef CONFIG_USBIP_VHCI_NR_HCS
#define VHCI_NR_HCS CONFIG_USBIP_VHCI_NR_HCS
#else
#define VHCI_NR_HCS 1
#endif
"""


def test_patch_header_handles_the_real_conditional_form():
    """The upstream #ifdef/#else block is replaced by one literal define per macro."""
    patched = vc.patch_header(REAL_HEADER)
    assert "#define VHCI_HC_PORTS 15\n" in patched and "#define VHCI_NR_HCS 8\n" in patched
    assert "CONFIG_USBIP" not in patched and "#ifdef" not in patched and "#else" not in patched


@pytest.mark.parametrize("text", [
    REAL_HEADER.replace("#else\n#define VHCI_HC_PORTS 8\n", "#else\n#define VHCI_HC_PORTS 8\n#define VHCI_HC_PORTS 9\n"),
    REAL_HEADER.replace("#define VHCI_NR_HCS CONFIG_USBIP_VHCI_NR_HCS", "#define VHCI_NR_HCS 4"),
    REAL_HEADER + "#define VHCI_NR_HCS 1\n",
])
def test_patch_header_refuses_a_changed_conditional_layout(text):
    """A conditional block that differs from upstream's shape is refused."""
    with pytest.raises(ValueError):
        vc.patch_header(text)


def test_staged_module_gets_unique_version_and_rejects_existing_declaration(tmp_path, monkeypatch):
    """A fresh source carries its identity; an existing version is never overwritten."""
    monkeypatch.setattr(vc, "DKMS_SRC_DIR", tmp_path / "dkms")
    source = tmp_path / "source"
    source.mkdir()
    for name in vc.VHCI_SOURCES:
        (source / name).write_text(REAL_HEADER if name == "vhci.h" else "/* source */\n")
    staged = vc.stage_dkms_source(source, "fresh", BUILD_VERSION)
    assert f'MODULE_VERSION("{BUILD_VERSION}");' in (staged / "vhci_hcd.c").read_text()
    (source / "vhci_hcd.c").write_text('MODULE_VERSION("other");\n')
    with pytest.raises(ValueError, match="already declares"):
        vc.stage_dkms_source(source, "other", BUILD_VERSION)


def test_live_identity_does_not_accept_colliding_srcversion(host):
    """Matching srcversion and full geometry cannot identify a different module."""
    _set_live(host, PATCHED, controllers=8)
    (vc.SYS_MODULE_DIR / "version").write_text("lm-vhci-" + "b" * 64)
    assert "not the verified build" in vc._live_problem(_installed_marker())
    (vc.SYS_MODULE_DIR / "version").unlink()
    assert "not the verified build" in vc._live_problem(_installed_marker())
    (vc.SYS_MODULE_DIR / "version").write_text(BUILD_VERSION)
    assert vc._live_problem(_installed_marker()) is None


def test_artifact_version_must_match_marker(host, intree):
    """A missing or mismatched module version never authorizes the artifact."""
    for version in (None, "lm-vhci-" + "b" * 64, "invalid"):
        assert "module version" in vc._artifact_problem(
            _installed_marker(module_version=version), _run_factory([]))
    assert vc._artifact_problem(_installed_marker(), _run_factory([])) is None


def test_secure_boot_and_enforcement_detection(tmp_path, monkeypatch):
    """Secure Boot is read from the EFI variable; enforcement fails closed when unknown."""
    monkeypatch.setattr(vc, "EFI_ROOT", tmp_path)
    enabled = tmp_path / "sb"
    enabled.write_bytes(b"\x06\x00\x00\x00\x01")
    disabled = tmp_path / "sb0"
    disabled.write_bytes(b"\x06\x00\x00\x00\x00")
    assert vc.secure_boot_enabled(enabled) is True
    assert vc.secure_boot_enabled(disabled) is False
    assert vc.secure_boot_enabled(tmp_path / "absent", tmp_path / "non-efi") is False
    efi_root = tmp_path / "efi"
    efi_root.mkdir()
    assert vc.secure_boot_enabled(tmp_path / "absent", efi_root) is None
    assert vc.secure_boot_enabled(enabled, efi_root) is True
    malformed = tmp_path / "malformed"
    malformed.write_bytes(b"\x06\x00")
    assert vc.secure_boot_enabled(malformed, efi_root) is None
    assert vc.signature_enforced("Y", None) is True
    assert vc.signature_enforced("N", "CONFIG_MODULE_SIG_FORCE=y\n") is True
    assert vc.signature_enforced("N", "# CONFIG_MODULE_SIG_FORCE is not set\n") is False
    assert vc.signature_enforced(None, None) is True  # cannot tell: fail closed


# ── source package derivation ────────────────────────────────────────────────

def _package_runner(image, original, *, payload=b"stock", image_payload=b"kernel image",
                    source_commit="a" * 40,
                    package_version="7.0.14-31", owner=None):
    """Simulate an authenticated package and the relevant dpkg metadata."""
    kernel = "7.0.14-31-pve"
    binary = f"proxmox-kernel-{kernel}-signed"
    commands = []

    def run(argv, timeout=None, cwd=None):
        commands.append(argv)
        if argv[:2] == ["dpkg-query", "-S"]:
            name = owner or binary
            return subprocess.CompletedProcess(argv, 0, f"{name}: {argv[2]}\n", "")
        if argv[:2] == ["dpkg-query", "-W"]:
            return subprocess.CompletedProcess(argv, 0, "7.0.14-31|amd64|installed", "")
        if argv[:2] == ["dpkg", "--print-architecture"]:
            return subprocess.CompletedProcess(argv, 0, "amd64\n", "")
        if argv[0] == "apt-get":
            (pathlib.Path(cwd) / "kernel.deb").write_bytes(b"package")
        elif argv[:2] == ["dpkg-deb", "-f"]:
            values = {"Package": binary, "Version": package_version, "Architecture": "amd64"}
            return subprocess.CompletedProcess(argv, 0, values[argv[3]], "")
        elif argv[:2] == ["dpkg-deb", "-x"]:
            dest = pathlib.Path(argv[3])
            stock = dest / original.relative_to("/")
            stock.parent.mkdir(parents=True)
            stock.write_bytes(payload)
            image_copy = dest / image.relative_to("/")
            image_copy.parent.mkdir(parents=True, exist_ok=True)
            image_copy.write_bytes(image_payload)
            source = dest / "usr/share/doc" / binary / "SOURCE"
            source.parent.mkdir(parents=True)
            source.write_text("git clone git://git.proxmox.com/git/pve-kernel.git\n"
                              f"git checkout {source_commit}\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return commands, run


def test_authenticated_package_binds_commit_and_stock_module(tmp_path, monkeypatch):
    """The package identity, SOURCE commit and stock bytes are checked together."""
    original = tmp_path / "vhci-hcd.ko"
    original.write_bytes(b"stock")
    image = tmp_path / "vmlinuz"
    image.write_bytes(b"kernel image")
    monkeypatch.setattr(vc, "_kernel_image", lambda kernel: image)
    commands, run = _package_runner(image, original)
    record = vc._attested_package("7.0.14-31-pve", str(original), tmp_path, run)
    assert record["commit"] == "a" * 40 and record["stock"].read_bytes() == b"stock"
    assert any("APT::Get::AllowUnauthenticated=false" in command for command in commands)


@pytest.mark.parametrize("kwargs", [
    {"payload": b"different"},
    {"image_payload": b"different image"},
    {"source_commit": "not-a-commit"},
    {"package_version": "7.0.14-32"},
    {"owner": "unrelated-package"},
])
def test_authenticated_package_rejects_mismatches(tmp_path, monkeypatch, kwargs):
    """A foreign, mismatched or malformed package cannot authorize a build."""
    original = tmp_path / "vhci-hcd.ko"
    original.write_bytes(b"stock")
    image = tmp_path / "vmlinuz"
    image.write_bytes(b"kernel image")
    monkeypatch.setattr(vc, "_kernel_image", lambda kernel: image)
    _, run = _package_runner(image, original, **kwargs)
    with pytest.raises(ValueError):
        vc._attested_package("7.0.14-31-pve", str(original), tmp_path, run)


def test_authenticated_package_rejects_symlinked_member(tmp_path):
    """Extracted package members cannot escape through a symlink."""
    root = tmp_path / "extracted"
    root.mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        vc._regular_package_member(root, pathlib.Path("link/anything"))


def test_source_reconstruction_rejects_unknown_recipe_before_fetching_kernel(tmp_path, monkeypatch):
    """Unrecognized packaging recipes never cause a guessed kernel build."""
    fetched = []

    def fetch(run, directory, url, commit):
        fetched.append(url)
        directory.mkdir()
        (directory / "Makefile").write_text("different recipe\n")

    monkeypatch.setattr(vc, "_fetch_git_commit", fetch)
    with pytest.raises(ValueError, match="unsupported Proxmox kernel source preparation"):
        vc._reconstruct_source(tmp_path, {"commit": "a" * 40}, _run_factory([]))
    assert fetched == ["https://git.proxmox.com/git/pve-kernel.git"]


def test_source_reconstruction_rejects_invalid_kernel_gitlink(tmp_path, monkeypatch):
    """A missing or non-gitlink kernel reference is never fetched."""
    fetched = []

    def fetch(run, directory, url, commit):
        fetched.append(url)
        directory.mkdir()

    monkeypatch.setattr(vc, "_fetch_git_commit", fetch)
    monkeypatch.setattr(vc, "_validate_source_recipe", lambda package: None)
    monkeypatch.setattr(vc, "_git_source", lambda *args, **kwargs: "100644 blob " + "a" * 40)
    with pytest.raises(ValueError, match="no supported kernel gitlink"):
        vc._reconstruct_source(tmp_path, {"commit": "a" * 40}, _run_factory([]))
    assert len(fetched) == 1


def test_published_artifacts_are_unique_and_match_verified_bytes(tmp_path, monkeypatch):
    """Publishing copies both verified modules and never overwrites an existing build."""
    root = tmp_path / "state" / "artifacts"
    monkeypatch.setattr(vc, "ARTIFACT_ROOT", root)
    built, stock = tmp_path / "built.ko", tmp_path / "stock.ko.zst"
    built.write_bytes(b"built")
    stock.write_bytes(b"stock")
    digest = vc._artifact_digest(str(stock))
    record = vc._publish_artifacts("a" * 64, built, stock, digest)
    assert pathlib.Path(record["artifact"]).read_bytes() == b"built"
    assert pathlib.Path(record["original"]).read_bytes() == b"stock"
    assert record["original_sha256"] == digest
    with pytest.raises(FileExistsError):
        vc._publish_artifacts("a" * 64, built, stock, digest)


def test_publishing_rejects_changed_stock_and_symlinked_root(tmp_path, monkeypatch):
    """A changed stock copy or symlinked destination cannot be published."""
    root = tmp_path / "state" / "artifacts"
    monkeypatch.setattr(vc, "ARTIFACT_ROOT", root)
    built, stock = tmp_path / "built.ko", tmp_path / "stock.ko"
    built.write_bytes(b"built")
    stock.write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed while publishing"):
        vc._publish_artifacts("a" * 64, built, stock, "b" * 64)
    link = tmp_path / "link"
    link.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(vc, "ARTIFACT_ROOT", link)
    with pytest.raises(ValueError, match="symlink"):
        vc._publish_artifacts("b" * 64, built, stock, "b" * 64)


def test_dkms_build_output_must_be_unique_and_not_symlinked(tmp_path, monkeypatch):
    """Only one real module for the running architecture can be published."""
    monkeypatch.setattr(vc, "DKMS_TREE", tmp_path)
    directory = tmp_path / vc.DKMS_NAME / "build" / KERNEL / vc.os.uname().machine / "module"
    directory.mkdir(parents=True)
    module = directory / "vhci-hcd.ko"
    module.write_bytes(b"built")
    assert vc._built_module(KERNEL, "build") == module
    other = directory.parent.parent / "other" / "module" / "vhci-hcd.ko"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"duplicate")
    with pytest.raises(ValueError, match="exactly one"):
        vc._built_module(KERNEL, "build")
    other.unlink()
    module.unlink()
    target = tmp_path / "outside"
    target.write_bytes(b"built")
    module.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        vc._built_module(KERNEL, "build")


# ── install: fail-closed refusals ────────────────────────────────────────────

def test_prerequisites_install_missing_source_and_recovery_tools(monkeypatch, tmp_path):
    """Source reconstruction and compressed recovery dependencies are installed as needed."""
    missing = {"git", "patch", "zstd"}
    monkeypatch.setattr(vc, "_build_dir", lambda kernel: tmp_path)
    monkeypatch.setattr(vc, "_headers_ready", lambda build, kernel: True)
    monkeypatch.setattr(vc.shutil, "which", lambda tool: None if tool in missing else "/usr/bin/" + tool)
    calls = []

    def run(argv, **kwargs):
        """Simulate a successful package installation."""
        calls.append(argv)
        if argv[:3] == ["apt-get", "install", "-y"]:
            missing.clear()
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert vc._ensure_prereqs(KERNEL, run) is None
    assert calls == [["apt-get", "update", "-qq"], ["apt-get", "install", "-y", "git", "patch", "zstd"]]


def test_prerequisites_report_apt_failure(monkeypatch, tmp_path):
    """A failed package index update is reported before attempting installation."""
    monkeypatch.setattr(vc, "_build_dir", lambda kernel: tmp_path)
    monkeypatch.setattr(vc, "_headers_ready", lambda build, kernel: False)
    calls = []

    def run(argv, **kwargs):
        """Fail the index refresh."""
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "repository unavailable")

    assert "repository unavailable" in vc._ensure_prereqs(KERNEL, run)
    assert calls == [["apt-get", "update", "-qq"]]


@pytest.fixture
def install_host(host, monkeypatch, tmp_path):
    """Make install() reach the step under test: prerequisites present, enforcement off."""
    build = tmp_path / "build"
    (build / "include" / "config").mkdir(parents=True)
    (build / "include" / "config" / "kernel.release").write_text(KERNEL + "\n")
    (build / "Module.symvers").write_text("0x1 usbip_recv vmlinux EXPORT_SYMBOL\n")
    monkeypatch.setattr(vc, "_build_dir", lambda kernel: build)
    monkeypatch.setattr(vc, "DKMS_SRC_DIR", tmp_path / "usr-src")
    monkeypatch.setattr(vc, "SOURCE_DIR", tmp_path / "vhci-build")
    monkeypatch.setattr(vc, "_ensure_prereqs", lambda kernel, run: None)
    monkeypatch.setattr(vc, "secure_boot_enabled", lambda path=None: False)
    monkeypatch.setattr(vc, "signature_enforced", lambda sig, cfg: False)
    token_hex = vc.secrets.token_hex
    build_ids = itertools.count(2)
    monkeypatch.setattr(vc.secrets, "token_hex",
                        lambda n: f"{next(build_ids):064x}" if n == 32 else token_hex(n))
    _place_in_tree(tmp_path, monkeypatch)  # the distribution's file exists unless a test removes it
    return tmp_path


def _modinfo_handler(artifact_vermagic="{k} SMP mod_unload modversions", srcversion=PATCHED):
    """Answer modinfo for the in-tree module (vhci_hcd) and the built artifact."""
    def handler(argv):
        if argv[1] == "-n":
            return (0, IN_TREE_PATH)
        field, target = argv[2], argv[3] if len(argv) > 3 else "vhci_hcd"
        if target in ("vhci_hcd", IN_TREE_PATH):
            values = {"filename": IN_TREE_PATH, "vermagic": f"{KERNEL} SMP mod_unload modversions"}
        else:
            values = {"vermagic": artifact_vermagic.format(k=KERNEL), "srcversion": srcversion,
                      "signer": "", "version": ARTIFACT.get("build_version", BUILD_VERSION)}
        return (0, values.get(field, ""))
    return handler


def test_install_refuses_when_enforced_and_key_not_enrolled(install_host, monkeypatch):
    """Under Secure Boot an unenrolled key means maintenance; no build or dkms runs."""
    monkeypatch.setattr(vc, "secure_boot_enabled", lambda path=None: True)
    calls = []
    run = _run_factory(calls, {("mokutil",): lambda a: (1, "not enrolled")})
    (install_host / "mok.pub").write_text("x")
    monkeypatch.setattr(vc, "MOK_PUB", install_host / "mok.pub")
    record = _build(run)
    assert record["status"] == "operator_maintenance_required"
    assert "reboot" in record["reason"]
    assert not any(c[0] in ("dkms", "apt-get") for c in calls)


def test_install_refuses_when_package_attestation_fails(install_host, monkeypatch):
    """Unverifiable package provenance prevents any DKMS build."""
    calls, run = _prepare_install(install_host, monkeypatch)
    def reject(*args):
        raise ValueError("package attestation failed")
    monkeypatch.setattr(vc, "_attested_package", reject)
    record = _build(run)
    assert record["status"] == "unsupported"
    assert "package attestation failed" in record["reason"]
    assert not any(c[0] == "dkms" for c in calls)


def test_install_refuses_when_built_vermagic_mismatches(install_host, monkeypatch):
    """A built module whose vermagic differs from the in-tree module is refused."""
    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): _modinfo_handler(artifact_vermagic="6.8.11-2-pve SMP mod_unload modversions"),
    })
    record = _build(run)
    assert record["status"] == "unsupported"
    assert "does not match in-tree" in record["reason"]
    assert vc.load_marker()["status"] == "unsupported"


def test_install_records_verified_build_and_patched_source(install_host, monkeypatch):
    """A verified build is recorded with its srcversion; the staged header carries 15/8."""
    calls, run = _prepare_install(install_host, monkeypatch)
    record = _build(run)
    assert record["status"] == "installed"
    assert record["srcversion"] == PATCHED
    assert record["artifact_sha256"] == vc._artifact_digest(record["artifact"])
    staged = (pathlib.Path(record["staged"]) / "vhci.h").read_text()
    assert "#define VHCI_HC_PORTS 15" in staged and "#define VHCI_NR_HCS 8" in staged
    assert any(call[:2] == ("dkms", "build") for call in calls)
    assert not any(call[:2] in (("dkms", "install"), ("dkms", "remove")) for call in calls)
    assert vc.load_marker()["status"] == "installed"


def test_install_rejects_reused_binary_with_old_module_version(install_host, monkeypatch):
    """A DKMS artifact from an earlier build cannot satisfy a new build claim."""
    handler = _modinfo_handler()
    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): lambda argv: (0, "lm-vhci-" + "b" * 64)
        if argv[:3] == ["modinfo", "-F", "version"] else handler(argv),
    })
    record = _build(run)
    assert record["status"] == "unsupported"
    assert "unique build identity" in record["reason"]


def test_install_never_publishes_success_when_artifact_sync_fails(install_host, monkeypatch):
    """A failed artifact fsync cannot produce an installed marker."""
    calls, run = _prepare_install(install_host, monkeypatch)
    real_sync = vc._sync_path

    def fail_artifact(path):
        """Fail only when syncing the published binary."""
        if pathlib.Path(path).name == "patched.ko":
            raise OSError("disk sync failed")
        real_sync(path)

    monkeypatch.setattr(vc, "_sync_path", fail_artifact)
    record = _build(run)
    assert record["status"] == "unsupported" and "disk sync failed" in record["reason"]
    assert vc.load_marker()["status"] == "unsupported"
    assert not any(c[:2] in (("dkms", "install"), ("dkms", "remove")) for c in calls)


# ── runtime: ensure_capacity ─────────────────────────────────────────────────

def _detach_recorder(calls, error=None):
    """Return a detach_all stub that records its call, or raises when asked to."""
    def detach_all():
        calls.append("detach")
        if error:
            raise RuntimeError(error)
    return detach_all


def _place_in_tree(host, monkeypatch, name="vhci-hcd.ko.zst"):
    """Create the distribution's vhci-hcd file and make it this test's in-tree module.

    The file sits alone in a temp in-tree directory, and IN_TREE_PATH is pointed at it, so
    any marker these tests record names a real, discoverable distribution module.
    """
    intree = host / "intree"
    shutil.rmtree(intree, ignore_errors=True)
    intree.mkdir()
    module = intree / name
    module.write_text("in-tree")
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: intree)
    monkeypatch.setattr(sys.modules[__name__], "IN_TREE_PATH", str(module))
    return module


def _in_tree_setup(host, monkeypatch, name="vhci-hcd.ko"):
    """Place the distribution's vhci-hcd file for the running kernel and return its path."""
    return _place_in_tree(host, monkeypatch, name)


@pytest.fixture
def intree(host, monkeypatch):
    """Provide the distribution's vhci-hcd file (see _place_in_tree) and return its path."""
    return _place_in_tree(host, monkeypatch)


def test_loaded_unverified_module_is_degraded_and_not_unloaded(host):
    """(c) A loaded but unverified vhci_hcd is reported degraded; nothing is unloaded or reloaded."""
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert result["status"] == "degraded" and result["detached"] is False
    assert "not the verified build" in result["reason"] and "left in place" in result["reason"]
    assert "headers missing" in result["reason"]
    assert calls == [] and vc.summary()["status"] == "degraded"


def test_plain_in_tree_resolution_still_uses_modprobe(host, monkeypatch):
    """(b) When modinfo resolves to the in-tree file, the plain modprobe runs as before."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    run = _run_factory(calls, {("modinfo", "-n"): lambda a: (0, f"{module}\n")})
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "unsupported" and "headers missing" in result["reason"]
    assert calls == [("modprobe", "vhci_hcd")]


def test_stale_dkms_resolution_on_kernel_change_loads_in_tree_by_insmod(host, monkeypatch):
    """(a) A kernel change with modinfo resolving a stale updates/dkms build never runs bare modprobe."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    sysd = FakeSystemd(host, monkeypatch)
    _finishing_worker(sysd, [])
    vc.save_marker(_installed_marker(kernel="6.8.11-2-pve"))
    calls = []
    run = _run_factory(calls, {("modinfo", "-n"): lambda a: (0, ARTIFACT["path"])})
    result = vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(run))
    assert result["status"] == "unsupported" and "building" in result["reason"]
    assert ("modprobe", "vhci_hcd") not in calls
    assert calls.index(("modprobe", "usbip_core")) < calls.index(("insmod", str(module)))


def test_changed_artifact_same_path_loads_only_in_tree_and_starts_rebuild(host, monkeypatch):
    """A same-path replacement is never loaded; the importer falls back and schedules repair."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_installed_marker())
    pathlib.Path(ARTIFACT["path"]).write_bytes(b"changed")

    sysd = FakeSystemd(host, monkeypatch)
    calls = []

    def insert_stock(argv):
        _set_live(host, ORIGINAL_SRC, controllers=1, hs=8, ss=8)
        return (0, "")

    result = vc.ensure_capacity(_detach_recorder(calls),
                                sysd.wrap(_run_factory(calls, {("insmod",): insert_stock})))

    assert result["status"] == "degraded" and "changed since verification" in result["reason"]
    assert vc.summary()["status"] == "degraded"
    assert "changed since verification" in vc.summary()["reason"]
    assert vc.load_marker()["status"] == "queued" and len(sysd.launches) == 1
    assert any(call[0] == "insmod" and "vhci-rollback-" in call[1] for call in calls)


def test_changed_artifact_while_module_loaded_does_not_detach_or_unload(host, monkeypatch):
    """Drift on disk degrades the state but leaves a verified running module untouched."""
    _set_live(host, PATCHED, controllers=8)
    vc.save_marker(_installed_marker())
    pathlib.Path(ARTIFACT["path"]).write_bytes(b"changed")
    monkeypatch.setattr(vc, "_start_build",
                        lambda marker, kernel, run, runtime_reason=None: (True, "building verified module"))
    calls = []

    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))

    assert result["status"] == "degraded" and "changed since verification" in result["reason"]
    assert not any(call == "detach" or (isinstance(call, tuple) and call[:2] == ("modprobe", "-r"))
                   for call in calls)
    assert not any(isinstance(call, tuple) and call[0] == "insmod" for call in calls)


def test_missing_module_does_not_load_tampered_stock(host, monkeypatch):
    """A changed distribution module is not used as a fallback for an absent VHCI."""
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_installed_marker())
    pathlib.Path(IN_TREE_PATH).write_bytes(b"tampered")
    monkeypatch.setattr(vc, "_start_build", lambda *args, **kwargs: (True, "repair queued"))
    calls = []
    with pytest.raises(vc.ArtifactIntegrityError, match="stock VHCI module changed"):
        vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert not any(isinstance(call, tuple) and call[0] in ("insmod", "modprobe") for call in calls)


def test_missing_module_does_not_load_tampered_recovery_copy(host, monkeypatch):
    """A changed private recovery artifact cannot be inserted on fallback."""
    shutil.rmtree(vc.SYS_MODULE_DIR)
    marker = _installed_marker()
    vc.save_marker(marker)
    pathlib.Path(marker["recovery_path"]).write_bytes(b"tampered")
    monkeypatch.setattr(vc, "_start_build", lambda *args, **kwargs: (True, "repair queued"))
    calls = []
    with pytest.raises(vc.ArtifactIntegrityError, match="recovery artifact changed"):
        vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert not any(isinstance(call, tuple) and call[0] in ("insmod", "modprobe") for call in calls)


def test_legacy_marker_without_digest_is_not_blessed(host, monkeypatch):
    """A marker without an integrity digest schedules a rebuild instead of hashing current bytes as trusted."""
    marker = _installed_marker()
    marker.pop("artifact_sha256")
    vc.save_marker(marker)
    builds = []
    monkeypatch.setattr(vc, "_start_build",
                        lambda previous, kernel, run, runtime_reason=None:
                        builds.append(kernel) or (True, "building verified module"))
    calls = []

    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))

    assert result["status"] == "degraded" and "no valid integrity digest" in result["reason"]
    assert builds == [KERNEL]
    assert "artifact_sha256" not in vc.load_marker()
    assert not any(isinstance(call, tuple) and call[0] == "insmod" for call in calls)


def test_verified_load_uses_private_copy(host, monkeypatch, intree):
    """A verified module is copied, digest-checked and inserted from a private temporary path."""
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_installed_marker())
    loaded = []

    def insert(argv):
        loaded.append((argv[1], pathlib.Path(argv[1]).read_bytes()))
        _set_live(host, PATCHED, controllers=8)
        return (0, "")

    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls),
                                _run_factory(calls, {("insmod",): insert}))

    assert result["status"] == "active"
    assert len(loaded) == 1 and loaded[0][1] == b"patched"
    assert loaded[0][0] != ARTIFACT["path"] and "vhci-verified-" in loaded[0][0]
    assert ("modprobe", "usbip_core") in calls
    assert ("modprobe", "vhci_hcd") not in calls


def test_artifact_changed_during_private_copy_is_never_inserted(host, monkeypatch):
    """A file changed between verification and copy fails closed and uses the in-tree module."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker(_installed_marker())
    builds = []
    monkeypatch.setattr(vc, "_start_build",
                        lambda marker, kernel, run, runtime_reason=None:
                        builds.append(kernel) or (True, "building verified module"))
    copyfile = shutil.copyfile

    def replace_before_copy(source, destination):
        if str(source) == ARTIFACT["path"]:
            pathlib.Path(source).write_bytes(b"changed during copy")
        return copyfile(source, destination)

    monkeypatch.setattr(vc.shutil, "copyfile", replace_before_copy)
    calls = []
    def insert_stock(argv):
        _set_live(host, ORIGINAL_SRC, controllers=1, hs=8, ss=8)
        return (0, "")

    result = vc.ensure_capacity(_detach_recorder(calls),
                                _run_factory(calls, {("insmod",): insert_stock}))

    assert result["status"] == "degraded" and "changed while it was copied" in result["reason"]
    assert builds == [KERNEL]
    assert any(call[0] == "insmod" and "vhci-rollback-" in call[1] for call in calls)


def test_unverified_load_prepares_compressed_in_tree_module(host, monkeypatch):
    """A .ko.zst in-tree module is decompressed to a temp copy, and only that copy is inserted."""
    module = _in_tree_setup(host, monkeypatch, name="vhci-hcd.ko.zst")
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})

    def fake_zstd(argv):
        """Write the decompressed copy where _plain_module asks for it."""
        pathlib.Path(argv[-1]).write_bytes(b"decompressed")
        return (0, "")

    calls = []
    vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls, {
        ("zstd",): fake_zstd, ("modinfo", "-n"): lambda a: (0, ARTIFACT["path"])}))
    insmod = next(c for c in calls if isinstance(c, tuple) and c[0] == "insmod")
    assert insmod[1].endswith("vhci-hcd.ko") and insmod[1] != str(module)
    assert calls.index(("modprobe", "usbip_core")) < calls.index(insmod)
    assert ("modprobe", "vhci_hcd") not in calls


def test_unverified_load_without_in_tree_module_fails_closed(host, monkeypatch):
    """With no in-tree file, a stale build is never loaded: the load raises and the status is degraded."""
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: host / "missing")
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    with pytest.raises(RuntimeError, match="is absent"):
        vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert not [c for c in calls if isinstance(c, tuple) and c[0] in ("modprobe", "insmod")]
    assert vc.summary()["status"] == "degraded"


def test_loaded_module_matching_in_tree_srcversion_is_unverified_without_unload(host, monkeypatch):
    """Matching srcversion alone cannot prove which binary is loaded."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    run = _run_factory(calls, {("modinfo", "-F", "srcversion"): lambda a: (0, f"{ORIGINAL_SRC}\n")})
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "degraded" and result["detached"] is False
    assert "not the verified build" in result["reason"] and "headers missing" in result["reason"]
    assert calls == [] and vc.summary()["status"] == "degraded"


@pytest.mark.parametrize("in_tree_srcversion", ["STALESRC", ""])
def test_loaded_module_with_stale_or_unknown_srcversion_is_degraded_without_unload(
        host, monkeypatch, in_tree_srcversion):
    """A mismatched or unreadable in-tree srcversion leaves the loaded module unverified: degraded, not unloaded."""
    _in_tree_setup(host, monkeypatch)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    run = _run_factory(calls, {("modinfo", "-F", "srcversion"): lambda a: (0, f"{in_tree_srcversion}\n")})
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "degraded" and result["detached"] is False
    assert "not the verified build" in result["reason"] and "left in place" in result["reason"]
    assert calls == [] and vc.summary()["status"] == "degraded"


def test_loaded_module_without_srcversion_is_degraded_without_unload(host, monkeypatch):
    """A loaded module with no readable srcversion cannot match the in-tree file, so it is degraded and kept."""
    _in_tree_setup(host, monkeypatch)
    (vc.SYS_MODULE_DIR / "srcversion").unlink()
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    calls = []
    run = _run_factory(calls, {("modinfo", "-F", "srcversion"): lambda a: (0, f"{ORIGINAL_SRC}\n")})
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "degraded" and "srcversion none" in result["reason"]
    assert calls == []


def test_dkms_config_never_autoinstalls():
    """(d) The DKMS config sets AUTOINSTALL="no" explicitly, never "yes"."""
    conf = vc._dkms_conf("1.0")
    assert 'AUTOINSTALL="no"' in conf and 'AUTOINSTALL="yes"' not in conf


def test_ensure_raises_only_when_the_plain_load_fails(host, monkeypatch):
    """The in-tree fallback keeps the old behaviour: a failed modprobe raises."""
    module = _in_tree_setup(host, monkeypatch)
    shutil.rmtree(vc.SYS_MODULE_DIR)
    vc.save_marker({})
    run = _run_factory([], {("modinfo", "-n"): lambda a: (0, f"{module}\n"),
                            ("modprobe",): lambda a: (1, "not found")})
    with pytest.raises(RuntimeError, match="modprobe vhci_hcd failed"):
        vc.ensure_capacity(_detach_recorder([]), run)


def test_ensure_refuses_a_build_for_another_kernel(host, monkeypatch):
    """A record for an older kernel is never loaded on the running one."""
    monkeypatch.setattr(vc, "install", lambda run: {})
    calls = []
    vc.save_marker(_installed_marker(kernel="6.8.11-2-pve"))
    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert result["status"] == "degraded"
    assert "verified build is for kernel 6.8.11-2-pve" in result["reason"]
    assert "detach" not in calls


def test_ensure_is_active_without_touching_the_module(host, intree):
    """The verified build at full capacity needs no detach and no reload."""
    _set_live(host, PATCHED, controllers=8)
    vc.save_marker(_installed_marker())
    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert result == {"status": "active", "reason": result["reason"], "detached": False}
    assert calls == [] and vc.load_marker()["runtime_status"] == "active"


def test_ensure_swaps_to_verified_build_and_reports_active(host, intree):
    """Detach, unload without force, load the verified build, verify the live counts."""
    vc.save_marker(_installed_marker())

    def handler_unload(argv):
        _set_live(host, "UNLOADED", controllers=0)
        return (0, "")

    def handler_load(argv):
        inserted.append((argv[1], pathlib.Path(argv[1]).read_bytes()))
        _set_live(host, PATCHED, controllers=8)
        return (0, "")

    calls = []
    inserted = []
    run = _run_factory(calls, {("modprobe", "-r"): handler_unload, ("insmod",): handler_load})
    _set_live(host, ORIGINAL_SRC, controllers=8, hs=1, ss=1)
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "active" and result["detached"] is True
    assert calls[:3] == ["detach", ("modprobe", "-r", "vhci_hcd"), ("modprobe", "usbip_core")]
    assert len(inserted) == 1 and inserted[0][1] == b"patched"
    assert inserted[0][0] != ARTIFACT["path"] and "vhci-verified-" in inserted[0][0]
    assert "-f" not in calls[1]


def test_ensure_leaves_module_when_kernel_refuses_unload(host, monkeypatch, intree):
    """An in-use module is not forced out: the in-tree module stays and the reason says why."""
    vc.save_marker(_installed_marker())
    calls = []

    def production_command(argv, **kwargs):
        """Return a refused unload through the production VHCI command runner."""
        calls.append(tuple(argv))
        if argv[:2] == ["dpkg-query", "-S"]:
            return subprocess.CompletedProcess(argv, 0, f"proxmox-kernel-{KERNEL}-signed: {argv[2]}\n", "")
        if argv[:2] == ["dpkg-query", "-W"]:
            return subprocess.CompletedProcess(argv, 0, "6.8.12-4|amd64|installed", "")
        if argv[:2] == ["modinfo", "-n"]:
            return subprocess.CompletedProcess(argv, 0, IN_TREE_PATH + "\n", "")
        if argv[:2] == ["modinfo", "-F"]:
            field, target = argv[2], argv[3] if len(argv) > 3 else "vhci_hcd"
            is_artifact = target == ARTIFACT["path"]
            values = {
                "vermagic": f"{KERNEL} SMP mod_unload modversions",
                "srcversion": PATCHED if is_artifact else ORIGINAL_SRC,
                "version": BUILD_VERSION if is_artifact else "",
                "signer": "test-key" if is_artifact else "",
            }
            return subprocess.CompletedProcess(argv, 0, values.get(field, "") + "\n", "")
        if argv[:3] == ["modprobe", "-r", vc.MODULE]:
            return subprocess.CompletedProcess(argv, 1, "", "Module vhci_hcd is in use.")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(vc.subprocess, "run", production_command)
    result = vc.ensure_capacity(_detach_recorder(calls), run=vc._run)
    assert result["status"] == "degraded" and "refused to unload" in result["reason"]
    assert ("modprobe", "vhci_hcd") not in calls
    assert ("modprobe", "-r", vc.MODULE) in calls
    assert vc.load_marker()["last_repair_failed_at"] > 0


def test_source_commands_use_supervised_production_runner(host, monkeypatch, tmp_path):
    """Source reconstruction passes its working directory through the supervised runner."""
    calls = []

    def production_command(argv, capture_output, text, timeout, cwd=None):
        """Record the production runner's arguments."""
        calls.append((tuple(argv), cwd))
        return subprocess.CompletedProcess(argv, 0, "", "")

    runner = vc.BuildRunner(vc._run, "T", lambda: True)
    monkeypatch.setattr(vc.subprocess, "run", production_command)
    vc._source_command(runner, ["patch", "--batch", "-p1"], cwd=tmp_path)
    assert calls == [(("patch", "--batch", "-p1"), str(tmp_path))]


def _rollback_run(host, calls, original, zstd=True, insmod_code=0):
    """Return a runner where the verified build loads short and rollback can be observed."""
    def load_short(argv):
        _set_live(host, PATCHED, controllers=8, hs=1, ss=1)
        return (0, "")

    def insert_original(argv):
        calls.append(("loaded-content", pathlib.Path(argv[1]).read_bytes()))
        _set_live(host, ORIGINAL_SRC, controllers=8, hs=1, ss=1)
        return (insmod_code, "insmod: ERROR" if insmod_code else "")

    def fake_zstd(argv):
        pathlib.Path(argv[-1]).write_bytes(b"zstd-plain")
        return (0, "")

    def insert_module(argv):
        if "vhci-verified-" in argv[1]:
            return load_short(argv)
        return insert_original(argv)

    handlers = {("insmod",): insert_module}
    if zstd:
        handlers[("zstd",)] = fake_zstd
    return _run_factory(calls, handlers)


def _rollback_result(host, original, **kwargs):
    """Run ensure_capacity with a short build and the given in-tree original; return (result, calls)."""
    vc.save_marker(_installed_marker(original_path=original))
    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls), _rollback_run(host, calls, original, **kwargs))
    return result, calls


def test_ensure_rolls_back_compressed_zst_original(host, intree):
    """A .ko.zst original is decompressed to a temp copy, usbip_core is reloaded, then insmod runs."""
    result, calls = _rollback_result(host, IN_TREE_PATH)
    assert result["status"] == "degraded"
    assert "reload failed" in result["reason"] and "in-tree vhci_hcd restored" in result["reason"]
    assert ("loaded-content", b"zstd-plain") in calls
    assert calls.index(("modprobe", "usbip_core")) < next(
        i for i, c in enumerate(calls) if c[0] == "insmod")
    assert not any(c[:2] == ("modprobe", "-f") for c in calls if isinstance(c, tuple))


def test_ensure_rolls_back_plain_ko_from_private_copy(host, monkeypatch):
    """An uncompressed stock module is inserted only from a digest-checked private copy."""
    original = _place_in_tree(host, monkeypatch, "vhci-hcd.ko")
    original.write_bytes(b"plain")
    result, calls = _rollback_result(host, IN_TREE_PATH)
    assert "in-tree vhci_hcd restored" in result["reason"]
    assert ("loaded-content", b"plain") in calls and original.read_bytes() == b"plain"
    assert any(c[0] == "insmod" and "vhci-rollback-" in c[1] for c in calls if isinstance(c, tuple))


@pytest.mark.parametrize("suffix,opener", [(".ko.xz", "lzma"), (".ko.gz", "gzip")])
def test_ensure_rolls_back_xz_and_gz_originals(host, monkeypatch, suffix, opener):
    """xz and gz originals are decompressed in Python; the original file stays untouched."""
    import gzip
    import lzma
    original = _place_in_tree(host, monkeypatch, "vhci-hcd" + suffix)
    packed = (lzma if opener == "lzma" else gzip).compress(b"module-bytes")
    original.write_bytes(packed)
    result, calls = _rollback_result(host, IN_TREE_PATH, zstd=False)
    assert "in-tree vhci_hcd restored" in result["reason"]
    assert ("loaded-content", b"module-bytes") in calls
    assert original.read_bytes() == packed


def test_rollback_reports_failed_decompression(host, intree):
    """If zstd cannot restore in-tree fallback, only the verified build was inserted."""
    result, calls = _rollback_result(host, IN_TREE_PATH, zstd=False)
    assert "rollback unproven" in result["reason"] and "manual recovery" in result["reason"]
    insertions = [call[1] for call in calls if isinstance(call, tuple) and call[0] == "insmod"]
    assert len(insertions) == 1 and "vhci-verified-" in insertions[0]


def test_stale_original_is_refused_before_any_unload(host, intree):
    """A recorded original that is not the in-tree file is refused by the artifact check: no unload, no insert."""
    result, calls = _rollback_result(host, "/lib/modules/x/vhci-hcd.ko.bz2")
    assert "is not the distribution's vhci-hcd" in result["reason"] and "restored" not in result["reason"]
    assert not [c for c in calls if isinstance(c, tuple) and c[:2] == ("modprobe", "-r")]
    assert not [c for c in calls if isinstance(c, tuple) and c[0] == "insmod"
                and "vhci-verified-" in c[1]]


def _fail_mkdtemp(monkeypatch, *prefixes):
    """Make tempfile.mkdtemp raise OSError for the given prefixes only (others work normally)."""
    real = vc.tempfile.mkdtemp

    def fake(*args, **kwargs):
        """Fail like a full /tmp for the named prefixes."""
        if kwargs.get("prefix") in prefixes:
            raise OSError(28, "No space left on device")
        return real(*args, **kwargs)

    monkeypatch.setattr(vc.tempfile, "mkdtemp", fake)


def test_swap_temp_failure_on_verified_load_rolls_back(host, monkeypatch, intree):
    """A /tmp failure after the unload still restores the in-tree module and reports detached."""
    _fail_mkdtemp(monkeypatch, "vhci-verified-")
    result, calls = _rollback_result(host, IN_TREE_PATH)
    assert result["status"] == "degraded" and result["detached"] is True
    assert "temporary directory" in result["reason"] and "in-tree vhci_hcd restored" in result["reason"]
    assert ("loaded-content", b"zstd-plain") in calls
    saved = vc.load_marker()
    assert saved["runtime_status"] == "degraded" and "temporary directory" in saved["runtime_reason"]


def test_swap_temp_failure_in_verified_load_and_rollback_reports_manual_recovery(host, monkeypatch, intree):
    """When rollback cannot get a temp dir either, the reason says FAILED and stays degraded/detached."""
    _fail_mkdtemp(monkeypatch, "vhci-verified-", "vhci-rollback-")
    result, calls = _rollback_result(host, IN_TREE_PATH)
    assert result["status"] == "degraded" and result["detached"] is True
    assert "rollback" in result["reason"] and "FAILED" in result["reason"]
    assert "manual recovery" in result["reason"]
    assert not any(c[0] == "insmod" for c in calls if isinstance(c, tuple))
    saved = vc.load_marker()
    assert saved["runtime_status"] == "degraded" and "FAILED" in saved["runtime_reason"]


def test_swap_rollback_only_temp_failure_is_reported(host, monkeypatch, intree):
    """A short verified build plus a rollback /tmp failure is a FAILED rollback, not an exception."""
    _fail_mkdtemp(monkeypatch, "vhci-rollback-")
    result, _calls = _rollback_result(host, IN_TREE_PATH)
    assert result["status"] == "degraded" and result["detached"] is True
    assert "FAILED" in result["reason"] and "manual recovery" in result["reason"]


def test_swap_catches_oserror_from_live_verification_and_rolls_back(host, monkeypatch, intree):
    """An expected OSError from live verification after the unload still triggers the rollback."""
    real = vc._live_problem

    def broken(marker):
        """Model sysfs becoming unreadable during verification."""
        if vc._read(vc.SYS_MODULE_DIR / "srcversion") != PATCHED:
            return real(marker)  # before the swap: behave normally
        raise OSError("sysfs unreadable")

    monkeypatch.setattr(vc, "_live_problem", broken)
    result, _calls = _rollback_result(host, IN_TREE_PATH)
    assert result["status"] == "degraded" and result["detached"] is True
    assert "sysfs unreadable" in result["reason"] and "in-tree vhci_hcd restored" in result["reason"]


def test_swap_does_not_swallow_unexpected_exceptions(host, monkeypatch, intree):
    """Only expected RuntimeError/OSError are handled; a programming error still propagates."""
    real = vc._live_problem

    def broken(marker):
        """Model a bug, not a filesystem failure."""
        if vc._read(vc.SYS_MODULE_DIR / "srcversion") != PATCHED:
            return real(marker)  # before the swap: behave normally
        raise KeyError("bug")

    monkeypatch.setattr(vc, "_live_problem", broken)
    vc.save_marker(_installed_marker(original_path=IN_TREE_PATH))
    calls = []
    with pytest.raises(KeyError):
        vc.ensure_capacity(_detach_recorder(calls), _rollback_run(host, calls, IN_TREE_PATH))


def test_load_verified_temp_failure_is_runtime_error(host, monkeypatch):
    """With the module absent, a temp-dir failure surfaces as RuntimeError, not a raw OSError."""
    _fail_mkdtemp(monkeypatch, "vhci-verified-")
    marker = _installed_marker(original_path=IN_TREE_PATH)
    monkeypatch.setattr(vc, "_artifact_problem", lambda m, run: None)
    with pytest.raises(RuntimeError, match="temporary directory"):
        vc._load_verified(_run_factory([]), marker)


def test_load_in_tree_temp_failure_reports_degraded_and_raises(host, monkeypatch):
    """An in-tree load that cannot get a temp dir records a truthful degraded reason and raises."""
    _fail_mkdtemp(monkeypatch, "vhci-intree-")
    marker = _installed_marker(original_path=IN_TREE_PATH)
    vc.save_marker(marker)
    monkeypatch.setattr(vc, "_in_tree_file", lambda kernel: IN_TREE_PATH)
    monkeypatch.setattr(vc, "_resolved_module", lambda run: "/lib/modules/x/updates/dkms/vhci-hcd.ko")
    with pytest.raises(RuntimeError, match="temporary directory"):
        vc._load_in_tree(_run_factory([]), vc.load_marker())
    saved = vc.load_marker()
    assert saved["runtime_status"] == "degraded" and "temporary directory" in saved["runtime_reason"]


def _identity_result(host, live, original_srcversion=ORIGINAL_SRC, live_missing=False, stock_versionless=False):
    """Roll back with an in-tree insmod that leaves ``live`` loaded; return the result reason."""
    vc.save_marker(_installed_marker(original_path=IN_TREE_PATH))
    calls = []
    inner = _rollback_run(host, calls, IN_TREE_PATH)

    def run(argv, timeout=None, cwd=None):
        """Answer the original's srcversion as given and fake the in-tree load's live state."""
        if argv[:3] == ["modinfo", "-F", "srcversion"] and "vhci-rollback-" in argv[3]:
            return subprocess.CompletedProcess(argv, 0 if original_srcversion else 1, original_srcversion, "")
        done = inner(argv, timeout=timeout, cwd=cwd)
        if argv[0] == "insmod" and "vhci-verified-" not in argv[1]:
            if live_missing:
                (vc.SYS_MODULE_DIR / "srcversion").unlink()
            else:
                _set_live(host, live, controllers=8, hs=1, ss=1)
                if stock_versionless:
                    (vc.SYS_MODULE_DIR / "version").unlink(missing_ok=True)
        return done

    return vc.ensure_capacity(_detach_recorder(calls), run)["reason"]


def test_rollback_is_restored_only_when_srcversion_matches_original(host, intree):
    """The live srcversion equal to the original's is the one proven in-tree restore."""
    assert "in-tree vhci_hcd restored" in _identity_result(host, ORIGINAL_SRC)


def test_rollback_accepts_srcversion_collision_after_loading_authenticated_stock(host, intree):
    """A srcversion collision is safe after explicit insertion of the verified stock copy."""
    reason = _identity_result(host, PATCHED, PATCHED, stock_versionless=True)
    assert "in-tree vhci_hcd restored" in reason


@pytest.mark.parametrize("live,original,missing,why", [
    (PATCHED, ORIGINAL_SRC, False, "the patched build is loaded"),
    ("THIRDSRC", ORIGINAL_SRC, False, "unexpected build THIRDSRC"),
    (ORIGINAL_SRC, ORIGINAL_SRC, True, "loaded srcversion is unreadable"),
    (ORIGINAL_SRC, "", False, "original module's srcversion is unreadable"),
    (PATCHED, PATCHED, False, "unexpected version"),
])
def test_rollback_without_identity_proof_needs_manual_recovery(host, intree, live, original, missing, why):
    """Patched, third, unreadable or ambiguous identities are never reported as restored."""
    reason = _identity_result(host, live, original, missing)
    assert "rollback unproven" in reason and why in reason and "manual recovery" in reason
    assert "in-tree vhci_hcd restored" not in reason


def test_ensure_does_not_retry_inside_backoff_window(host):
    """After a failed reload, importers are not detached again until the window ends."""
    import time
    vc.save_marker(_installed_marker(last_repair_failed_at=time.time()))
    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls), _run_factory(calls))
    assert result["status"] == "degraded" and "suppressed" in result["reason"]
    assert calls == []


def test_ensure_stops_when_ports_cannot_be_detached(host, intree):
    """A failed detach aborts the swap before any unload is attempted."""
    vc.save_marker(_installed_marker())
    calls = []
    result = vc.ensure_capacity(_detach_recorder(calls, error="port 1 still attached"), _run_factory(calls))
    assert result["status"] == "degraded" and "could not detach" in result["reason"]
    assert not any(c[:2] == ("modprobe", "-r") for c in calls if isinstance(c, tuple))


def test_failed_verified_load_replaces_an_earlier_active_status(host, intree):
    """A failed verified load after an active run is recorded as degraded, and still raises."""
    import shutil
    vc.save_marker(_installed_marker(runtime_status="active", runtime_reason="verified build loaded"))
    shutil.rmtree(vc.SYS_MODULE_DIR)  # module absent: the importer must load it
    calls = []
    run = _run_factory(calls, {("modprobe",): lambda a: (1, "not found")})
    with pytest.raises(RuntimeError, match="usbip_core did not load"):
        vc.ensure_capacity(_detach_recorder(calls), run)
    status = vc.summary()
    assert status["status"] == "degraded" and "usbip_core did not load" in status["reason"]


def test_marker_write_failure_is_logged_not_raised(host, monkeypatch):
    """A failing marker write must not stop the importer loop."""
    monkeypatch.setattr(vc, "MARKER_PATH", pathlib.Path("/proc/forbidden/marker.json"))
    assert vc.save_marker({"status": "x"}) is False


# ── install: module path, artifact and preservation ──────────────────────────

def _prepare_install(install_host, monkeypatch, handlers_extra=None, header=REAL_HEADER):
    """Stage a fake source tree and return (calls, run) for install()."""
    usbip = install_host / "usbip"
    usbip.mkdir()
    for name in vc.VHCI_SOURCES:
        (usbip / name).write_text(header if name == "vhci.h" else "/* src */\n")
    def attest(kernel, original, work, run):
        return {"package": f"proxmox-kernel-{kernel}-signed", "version": "6.8.12-4",
                "architecture": "amd64", "commit": "f" * 40,
                "image_sha256": vc._artifact_digest(str(vc._kernel_image(kernel))),
                "stock_sha256": vc._artifact_digest(original), "stock": pathlib.Path(original)}

    def built_module(kernel, version):
        ARTIFACT["build_version"] = "lm-vhci-" + version.removeprefix("lm")
        built = install_host / "build-output" / "vhci-hcd.ko"
        built.parent.mkdir(exist_ok=True)
        if not built.exists():
            built.write_text("patched")
        return built

    monkeypatch.setattr(vc, "_attested_package", attest)
    monkeypatch.setattr(vc, "_reconstruct_source", lambda work, record, run: usbip)
    monkeypatch.setattr(vc, "_built_module", built_module)
    handlers = {("modinfo",): _modinfo_handler()}
    handlers.update(handlers_extra or {})
    calls = []
    return calls, _run_factory(calls, handlers)


def test_install_stages_the_real_conditional_header(install_host, monkeypatch):
    """The staged vhci.h of a real source tree is patched to the 15/8 target."""
    calls, run = _prepare_install(install_host, monkeypatch)
    record = _build(run)
    assert record["status"] == "installed"
    staged = (pathlib.Path(record["staged"]) / "vhci.h").read_text()
    assert "#define VHCI_HC_PORTS 15" in staged and "CONFIG_USBIP" not in staged


def test_install_revalidates_same_path_artifact_before_idempotent_return(install_host, monkeypatch):
    """The installer re-queues nothing while the record verifies, and queues a rebuild once bytes change."""
    calls, run = _prepare_install(install_host, monkeypatch)
    first = _build(run)
    assert first["status"] == "installed"
    queued = []
    monkeypatch.setattr(vc, "schedule_build", lambda kernel, run, reason, *a, **k:
                        queued.append(kernel) or {"status": "queued", "reason": reason})
    calls.clear()
    assert vc.install(run) == first
    assert not calls and not queued

    pathlib.Path(first["artifact"]).write_bytes(b"replaced in place")
    assert vc.install(run)["status"] == "queued" and queued == [KERNEL]
    # The worker (not install) then rebuilds and records the new digest.
    vc.save_marker({"status": "building", "kernel": KERNEL, "build_token": "T", "build_id": "claim"})
    second = _build(run)
    assert second["status"] == "installed"
    assert second["artifact_sha256"] == vc._artifact_digest(second["artifact"])
    assert second["artifact"] != first["artifact"]
    assert any(call[:2] == ("dkms", "build") for call in calls)


def test_install_refuses_when_modinfo_resolves_to_foreign_override(install_host, monkeypatch):
    """A foreign override prevents a build, rather than becoming the recovery source."""
    elsewhere = install_host / "elsewhere" / "vhci-hcd.ko"
    elsewhere.parent.mkdir()
    elsewhere.write_text("x")
    handler = _modinfo_handler()
    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): lambda a: (0, str(elsewhere)) if a[1] == "-n" else handler(a)})
    record = _build(run)
    assert record["status"] == "unsupported" and "overrides" in record["reason"]
    assert vc.load_marker()["status"] == "unsupported"


def test_install_refuses_when_nothing_resolves(install_host, monkeypatch):
    """A missing module resolution (no artifact) is refused."""
    handler = _modinfo_handler()
    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): lambda a: (1, "") if a[1] == "-n" else handler(a)})
    assert "overrides" in _build(run)["reason"]


def test_failed_replacement_keeps_the_previous_artifact(install_host, monkeypatch):
    """A failed build leaves the previous private artifact intact without DKMS removal."""
    artifact = pathlib.Path(ARTIFACT["path"])
    artifact.write_text("OLD-GOOD")

    def failing_install(argv):
        return (1, "build error")

    calls, run = _prepare_install(install_host, monkeypatch, {("dkms", "build"): failing_install})
    record = _build(run)
    assert record["status"] == "unsupported" and "dkms build failed" in record["reason"]
    assert artifact.read_text() == "OLD-GOOD"
    assert not any(c[:2] in (("dkms", "remove"), ("dkms", "install")) for c in calls)


def test_failed_verification_also_restores_the_previous_artifact(install_host, monkeypatch):
    """A build that fails verification leaves the previous private artifact intact."""
    artifact = pathlib.Path(ARTIFACT["path"])
    artifact.write_text("OLD-GOOD")

    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): _modinfo_handler(artifact_vermagic="6.8.11-2-pve SMP")})
    assert _build(run)["status"] == "unsupported"
    assert artifact.read_text() == "OLD-GOOD"


# ── in-tree rollback source: only the distribution's own file ────────────────

def _third_party(path):
    """Write a fake third-party vhci-hcd (a custom or external DKMS module) and return its path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("third-party")
    return path


def _resolves_to(override, state):
    """Return a modinfo answer naming ``override`` until the build is installed, then the artifact.

    Both ``modinfo -n`` and ``modinfo -F filename`` answer the override, as they do where a
    custom or external DKMS module shadows the distribution's file.
    """
    base = _modinfo_handler()

    def handler(argv):
        """Answer resolution questions with the current selection; defer the other fields."""
        if argv[1] == "-n" or "filename" in argv:
            return (0, ARTIFACT["path"] if state["built"] else str(override))
        return base(argv)
    return handler


@pytest.mark.parametrize("where", ["kernel-updates/extra", "external-dkms"])
def test_install_refuses_a_foreign_override(install_host, monkeypatch, where):
    """A custom or external DKMS override is refused before a build starts."""
    override = _third_party(install_host / where / "vhci-hcd.ko")
    state = {"built": False}
    calls, run = _prepare_install(install_host, monkeypatch, {
        ("modinfo",): _resolves_to(override, state)})
    record = _build(run)
    assert record["status"] == "unsupported" and "overrides" in record["reason"]
    assert not any(call[0] == "dkms" for call in calls)


def test_install_without_in_tree_file_refuses_before_any_dkms_transaction(install_host, monkeypatch, tmp_path):
    """(b) With no distribution file there is nothing to roll back to: refuse, and run no DKMS or source fetch."""
    absent = tmp_path / "no-intree"
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: absent)
    override = _third_party(install_host / "kernel-updates" / "extra" / "vhci-hcd.ko")
    state = {"built": False}
    calls, run = _prepare_install(install_host, monkeypatch, {("modinfo",): _resolves_to(override, state)})
    fetched = []
    monkeypatch.setattr(vc, "_attested_package", lambda *args: fetched.append(args))
    record = _build(run)
    assert record["status"] == "unsupported"
    assert f"absent under {absent}" in record["reason"] and "nothing is built" in record["reason"]
    assert record["original_path"] == ""
    assert fetched == [] and not any(c[0] in ("dkms", "apt-get") for c in calls)
    assert vc.load_marker()["status"] == "unsupported"


@pytest.mark.parametrize("kind", ["custom-updates-extra", "external-dkms", "stale-copy",
                                  "escaping-symlink", "missing"])
def test_rollback_never_loads_an_original_that_is_not_the_in_tree_file(host, intree, tmp_path, kind):
    """(c) A marker whose original is custom, external, copied, escaping or missing is never inserted or unloaded."""
    if kind == "custom-updates-extra":
        original = _third_party(host / "kernel-updates" / "extra" / "vhci-hcd.ko.zst")
    elif kind == "external-dkms":
        original = _third_party(tmp_path / "external-dkms" / "vhci-hcd.ko.zst")
    elif kind == "stale-copy":
        original = tmp_path / "stale" / "vhci-hcd.ko.zst"
        original.parent.mkdir()
        original.write_bytes(intree.read_bytes())
    elif kind == "escaping-symlink":
        outside = _third_party(tmp_path / "outside" / "vhci-hcd.ko.xz")
        original = intree.parent / "vhci-hcd.ko.xz"
        original.symlink_to(outside)
    else:
        original = host / "gone" / "vhci-hcd.ko.zst"
    vc.save_marker(_installed_marker(original_path=str(original)))
    calls = []
    reason = vc._rollback(vc.load_marker(), _rollback_run(host, calls, IN_TREE_PATH))
    assert reason.startswith("rollback unproven") and "manual recovery" in reason
    assert "restored" not in reason
    assert not [c for c in calls if isinstance(c, tuple) and c[0] in ("modprobe", "insmod")]


def test_installed_marker_with_a_custom_original_fails_the_artifact_check(host, intree):
    """(c) A previously installed record naming a custom original is no longer accepted as installed."""
    custom = _third_party(host / "kernel-updates" / "extra" / "vhci-hcd.ko.zst")
    problem = vc._artifact_problem(_installed_marker(original_path=str(custom)), _run_factory([]))
    assert problem and "in-tree" in problem


def test_normal_installed_marker_for_the_in_tree_file_still_verifies(host, intree):
    """(d) A record against the distribution's own file passes the artifact check unchanged."""
    assert vc._artifact_problem(_installed_marker(), _run_factory([])) is None


def test_in_tree_file_accepts_directory_symlinks_and_compressed_suffixes(tmp_path, monkeypatch):
    """(d) A /lib-style directory symlink to the real in-tree directory is accepted, with a .ko.xz name."""
    real = tmp_path / "usr" / "usbip"
    real.mkdir(parents=True)
    module = real / "vhci-hcd.ko.xz"
    module.write_bytes(b"x")
    link = tmp_path / "lib" / "usbip"
    link.parent.mkdir()
    link.symlink_to(real)
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: link)
    assert vc._in_tree_file(KERNEL) == str(link / "vhci-hcd.ko.xz")
    assert vc._same_file(vc._in_tree_file(KERNEL), str(module))


def test_in_tree_file_rejects_directories_unreadable_suffixes_and_escaping_symlinks(tmp_path, monkeypatch):
    """(c) A directory, a suffix _plain_module cannot read, or a file symlink leaving the in-tree dir is no candidate."""
    intree_dir = tmp_path / "intree"
    intree_dir.mkdir()
    outside = _third_party(tmp_path / "outside" / "vhci-hcd.ko.xz")
    (intree_dir / "vhci-hcd.ko.xz").symlink_to(outside)
    (intree_dir / "vhci-hcd.ko.gz").mkdir()
    (intree_dir / "vhci-hcd.ko.bak").write_text("x")
    monkeypatch.setattr(vc, "_in_tree_dir", lambda kernel: intree_dir)
    assert vc._in_tree_file(KERNEL) == ""


def test_plain_module_refuses_unknown_compression(tmp_path):
    """The compression refusal itself (now unreachable from rollback for unknown names) still holds."""
    loadable, error = vc._plain_module(str(tmp_path / "vhci-hcd.ko.bz2"), tmp_path, _run_factory([]))
    assert loadable is None and "unsupported module compression" in error


# ── runtime: kernel change, backoff, artifact checks ─────────────────────────

def _fake_install(attempts, status="installed", **extra):
    """Return an install() stand-in that counts attempts and records a marker."""
    def install(run):
        attempts.append(1)
        marker = _installed_marker(status=status, checked_at=__import__("time").time())
        marker.update(extra)
        vc.save_marker(marker)
        return marker
    return install


@pytest.fixture(autouse=True)
def _idle_build_unit(monkeypatch):
    """Report the build unit idle unless a test installs a FakeSystemd or its own state."""
    monkeypatch.setattr(vc, "_unit_state", lambda run: ("inactive", "build unit is inactive"))


def _finishing_worker(sysd, outcomes, status="installed", **extra):
    """Make each launch behave like a worker that finishes at once and records ``status``."""
    def on_launch(argv):
        """Record the terminal marker under the launched token, then let the unit go idle."""
        outcomes.append(argv[-1])
        marker = _installed_marker(status=status, checked_at=__import__("time").time())
        marker.update(extra)
        vc._finish_claim(argv[-1], marker, ("queued",))
        sysd.active = "inactive"
    sysd.on_launch = on_launch


def test_existing_importer_without_marker_queues_one_initial_build(host, monkeypatch, intree):
    """An agent upgraded without rerunning its installer must prepare VHCI once."""
    sysd, attempts = FakeSystemd(host, monkeypatch), []
    _finishing_worker(sysd, attempts)
    run = sysd.wrap(_run_factory([]))
    result = vc.ensure_capacity(_detach_recorder([]), run)
    assert result["status"] == "degraded" and "building" in result["reason"]
    assert len(attempts) == 1 and len(sysd.launches) == 1
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(sysd.launches) == 1


def test_existing_empty_record_is_not_treated_as_missing(host, monkeypatch):
    """An existing but incomplete record is not a fresh installation."""
    sysd = FakeSystemd(host, monkeypatch)
    vc.save_marker({})
    vc.ensure_capacity(_detach_recorder([]), sysd.wrap(_run_factory([])))
    assert not sysd.launches


def test_changed_kernel_queues_one_build_then_activates(host, monkeypatch, intree):
    """A kernel update queues exactly one unit build; the next pass activates it."""
    # The loaded module is an older unverified build, not the in-tree file (whose srcversion is ORIGINAL_SRC).
    _set_live(host, "OLDBUILDSRC", controllers=8, hs=1, ss=1)
    sysd, attempts = FakeSystemd(host, monkeypatch), []
    _finishing_worker(sysd, attempts)
    vc.save_marker(_installed_marker(kernel="6.8.11-2-pve"))
    calls = []
    first = vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(_run_factory(calls)))
    assert first["status"] == "degraded" and "building" in first["reason"]
    assert "verified build is for kernel 6.8.11-2-pve" in first["reason"]
    assert len(attempts) == 1 and len(sysd.launches) == 1

    def handler_load(argv):
        _set_live(host, PATCHED, controllers=8)
        return (0, "")

    run = sysd.wrap(_run_factory(calls, {("modprobe", "-r"): lambda a: (0, ""), ("insmod",): handler_load}))
    second = vc.ensure_capacity(_detach_recorder(calls), run)
    assert second["status"] == "active" and len(attempts) == 1


def test_failed_build_is_not_retried_inside_backoff(host, monkeypatch):
    """After a failed attempt for this kernel no new build is queued until BACKOFF_S passes."""
    sysd, attempts = FakeSystemd(host, monkeypatch), []
    _finishing_worker(sysd, attempts, status="unsupported", reason="no source")
    vc.save_marker(_installed_marker(kernel="6.8.11-2-pve"))
    run = sysd.wrap(_run_factory([]))
    for _ in range(3):
        result = vc.ensure_capacity(_detach_recorder([]), run)
    assert len(attempts) == 1 and result["status"] == "degraded"
    marker = vc.load_marker()
    marker["checked_at"] -= vc.BACKOFF_S + 1
    vc.save_marker(marker)
    vc.ensure_capacity(_detach_recorder([]), run)
    assert len(attempts) == 2


def test_operator_maintenance_and_unknown_kernel_never_build(host, monkeypatch):
    """Only a kernel change or an expired backoff builds; maintenance refusals stay put."""
    sysd = FakeSystemd(host, monkeypatch)
    run = sysd.wrap(_run_factory([]))
    vc.save_marker({"status": "operator_maintenance_required", "kernel": KERNEL,
                    "checked_at": 0, "reason": "enroll key"})
    vc.ensure_capacity(_detach_recorder([]), run)
    vc.save_marker({"status": "unsupported", "reason": "headers missing"})
    vc.ensure_capacity(_detach_recorder([]), run)
    assert sysd.launches == []


def test_runtime_fails_closed_when_the_artifact_is_missing(host, monkeypatch):
    """A recorded artifact that is gone is never reported active and nothing is swapped."""
    _set_live(host, PATCHED, controllers=8)
    vc.save_marker(_installed_marker())
    pathlib.Path(ARTIFACT["path"]).unlink()
    calls, sysd = [], FakeSystemd(host, monkeypatch)
    result = vc.ensure_capacity(_detach_recorder(calls), sysd.wrap(_run_factory(calls)))
    assert result["status"] == "degraded" and "missing" in result["reason"]
    assert calls == []  # only a queued repair (systemd-run) happens; no module is touched
    assert len(sysd.launches) == 1


def test_runtime_fails_closed_when_modinfo_points_elsewhere(host):
    """If modprobe would now load another file, the verified build is not claimed."""
    _set_live(host, PATCHED, controllers=8)
    vc.save_marker(_installed_marker())
    calls = []
    run = _run_factory(calls, {("modinfo", "-n"): lambda a: (0, "/lib/modules/x/vhci-hcd.ko.zst")})
    result = vc.ensure_capacity(_detach_recorder(calls), run)
    assert result["status"] == "degraded" and "overrides" in result["reason"]
    assert "detach" not in calls


# ── importer monitor wiring ──────────────────────────────────────────────────

def test_importer_reattaches_ports_lost_to_a_partial_detach(monkeypatch):
    """A reload whose detach removes one port and then fails still reattaches the approved device."""
    first, second = "172.16.4.10/1-7", "172.16.4.10/1-8"
    live = {first: 0, second: 1}
    calls = []

    def fake_ensure(detach, run=None):
        """Run the detach the way ensure_capacity does; a failed detach reports degraded, not detached."""
        try:
            detach()
        except Exception as exc:
            return {"status": "degraded", "reason": str(exc), "detached": False}
        return {"status": "active", "reason": "ok", "detached": True}

    monkeypatch.setattr(vc, "ensure_capacity", fake_ensure)
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kw: dict(live))

    def run(argv, **_kwargs):
        """Serve both exports; port 0 detaches, port 1 fails, and attach brings the first device back."""
        if argv[:3] == ["usbip", "list", "-r"]:
            output = ("       1-7: Realtek : unknown (0bda:c811)\n"
                      "       1-8: Realtek : unknown (0bda:c811)\n")
            return subprocess.CompletedProcess(argv, 0, output, "")
        if argv[:3] == ["usbip", "detach", "-p"]:
            calls.append(("detach", argv[3]))
            if argv[3] == "1":
                raise subprocess.CalledProcessError(1, argv, "detach failed")
            for key, port in list(live.items()):
                if str(port) == argv[3]:
                    del live[key]
        if argv[:2] == ["usbip", "attach"]:
            calls.append("attach")
            live[first] = 2
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", run)
    count, state = remote_usb._reconcile_importer(
        [{"address": "172.16.4.10", "vidpids": ["0bda:c811"]}], {"attached": {first: 0, second: 1}})
    assert ("detach", "0") in calls and "attach" in calls
    assert count == 2 and state["attached"] == {first: 2, second: 1}


def test_importer_reattaches_after_a_verified_reload(monkeypatch):
    """When the reload detached live ports, the importer re-attaches the desired device."""
    key = "172.16.4.10/1-7"
    live = {key: 0}
    calls = []

    def fake_ensure(detach, run=None):
        """Run the detach the way ensure_capacity would, then report it."""
        assert run is vc._run
        detach()
        return {"status": "active", "reason": "ok", "detached": True}

    monkeypatch.setattr(vc, "ensure_capacity", fake_ensure)
    monkeypatch.setattr(remote_usb, "_imported_ports", lambda **_kw: dict(live))

    def run(argv, **_kwargs):
        """Serve the export listing; detach ends the import and attach brings it back."""
        if argv[:3] == ["usbip", "list", "-r"]:
            output = "       1-7: Realtek : unknown (0bda:c811)\n"
            return subprocess.CompletedProcess(argv, 0, output, "")
        if argv[:3] == ["usbip", "detach", "-p"]:
            calls.append("detach")
            live.clear()
        if argv[:2] == ["usbip", "attach"]:
            calls.append("attach")
            live[key] = 1
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(remote_usb, "_run", run)
    count, state = remote_usb._reconcile_importer(
        [{"address": "172.16.4.10", "vidpids": ["0bda:c811"]}], {"attached": {key: 0}})
    assert calls == ["detach", "attach"]
    assert count == 1 and state["attached"] == {key: 1}


# ── installer wiring ─────────────────────────────────────────────────────────

def _installer_block():
    """Return the VHCI installer block, from its heading to the next section."""
    text = INSTALLER.read_text()
    start = text.index("USB/IP VHCI capacity")
    return text[start:text.index(INSTALL_BLOCK_END, start)]


def test_installer_runs_the_helper_non_fatally():
    """install_agent.sh invokes the installed helper and never aborts on its refusal."""
    block = _installer_block()
    assert 'python3 "$INSTALL_DIR/src/vhci_capacity.py" install' in block
    assert "|| echo" in block


def test_installer_block_never_reboots_or_forces_or_changes_secure_boot():
    """Command lines in the VHCI block carry no reboot, force unload, MOK or SB change."""
    commands = [line for line in _installer_block().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    text = "\n".join(commands).lower()
    for banned in ("reboot", "rmmod -f", "modprobe -f", "modprobe -r -f", "mokutil --import",
                   "mokutil --disable", "--disable-sb", "mokutil --reset", "shutdown"):
        assert banned not in text, banned


def test_helper_source_has_no_forced_unload_or_reboot():
    """The helper never builds a forced unload, reboot, shutdown or MOK/SB change argv."""
    source = pathlib.Path(vc.__file__).read_text()
    # "--force" is allowed only for dkms (rebuild this kernel's module); unloads never force.
    for banned in ('"reboot"', '"shutdown"', '"rmmod"', '"--import"', '"--disable-validation"',
                   '"-f", MODULE', '"mokutil", "--import"', '"--all"'):
        assert banned not in source, banned

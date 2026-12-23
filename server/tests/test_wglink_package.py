"""WGLink releases retain exact source, license, version, and file provenance."""

from __future__ import annotations

from collections.abc import Iterator
import errno
import hashlib
import importlib.util
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

import pytest

from server.tests._symlinks import requires_symlinks


ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "scripts" / "build_wglink_package.py"
INSTALLER = ROOT / "scripts" / "install_wglink.py"


@pytest.fixture
def short_tmp_path() -> Iterator[Path]:
    """A fixture root short enough to install under on Windows.

    Installing materializes the payload under a directory named for the full
    40-character source commit, so pytest's own ``tmp_path`` prefix pushes the
    deepest packaged file past Windows' 260-character path limit. Keep the root
    short rather than relaxing a limit the shipped Windows bundle really has.
    """
    root = Path(tempfile.mkdtemp(prefix="wg2-"))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _load_builder():
    spec = importlib.util.spec_from_file_location("build_wglink_package_test", BUILDER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_installer():
    spec = importlib.util.spec_from_file_location("install_wglink_test", INSTALLER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_setup_choice_records_usage_without_touching_addins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from server.cadlink.usage import read_usage

    installer = _load_installer()
    data = tmp_path / "WG data"
    addins = tmp_path / "absent Fusion" / "AddIns"
    monkeypatch.setenv("WG2_DATA_DIR", str(data))
    monkeypatch.setenv("WG2_FUSION_ADDINS_DIR", str(addins))

    def forbidden(*args, **kwargs):
        pytest.fail("recording a setup choice reached an add-in operation")

    for name in ("default_addins_dir", "install", "uninstall", "managed_target", "state_root", "_load_builder"):
        monkeypatch.setattr(installer, name, forbidden)
    assert installer.main(["--record-setup-choice"]) == 0
    record = read_usage(data)
    assert record is not None and record["reason"] == "setup-task"
    assert not addins.parent.exists()
    assert sorted(p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file()) == [
        "integrations/wglink/cadlink-in-use.json",
    ]
    output = capsys.readouterr()
    assert len(output.out.splitlines()) == 1 and not output.err


def test_setup_choice_write_failure_returns_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    installer = _load_installer()
    blocked = tmp_path / "not a directory"
    blocked.write_text("keep", encoding="utf-8")
    monkeypatch.setenv("WG2_DATA_DIR", str(blocked))
    assert installer.main(["--record-setup-choice"]) == 1
    output = capsys.readouterr()
    assert not output.out and "Could not record the setup choice for the Waveguide Generator add-in in Fusion:" in output.err
    assert str(blocked) in output.err
    assert blocked.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize('other', [
    ['--uninstall', '--yes'], ['--archive', 'package.zip'], ['--offline-only'],
    ['--replace-external'], ['--print-managed-target'], ['--python', 'python.exe'],
])
def test_setup_choice_is_exclusive_with_addin_actions(other: list[str]) -> None:
    installer = _load_installer()
    with pytest.raises(SystemExit) as exc:
        installer.main(['--record-setup-choice', *other])
    assert exc.value.code == 2


def _source(tmp_path: Path, commit: str) -> Path:
    root = tmp_path / "wglink"
    addin = root / "fusion-addins" / "WGLink"
    (addin / "resources" / "insert").mkdir(parents=True)
    (root / "scripts").mkdir()
    (addin / "WGLink.py").write_text("def run(_context): pass\n", encoding="utf-8")
    (addin / "WGLink.manifest").write_text(
        json.dumps({"version": "0.1.1"}), encoding="utf-8"
    )
    (addin / "wglink_core.py").write_text(
        'PACKAGED_RUNTIME_FILE = "wglink_runtime.json"\n', encoding="utf-8"
    )
    (addin / "resources" / "insert" / "16x16.png").write_bytes(b"png")
    (root / "scripts" / "wglink_resample.py").write_text(
        "# exact resampler\n", encoding="utf-8"
    )
    (root / "LICENSE").write_text("AGPL test fixture\n", encoding="utf-8")
    return root


def _spec(commit: str) -> dict[str, object]:
    return {
        "schema": 1,
        "repository": "https://example.invalid/wglink.git",
        "commit": commit,
        "license": "AGPL-3.0-or-later",
        "addinVersion": "0.1.1",
    }


def _wg_root(tmp_path: Path, commit: str, *, version: str = "9.8.7") -> Path:
    root = tmp_path / "Waveguide Generator with spaces"
    (root / "integrations" / "wglink").mkdir(parents=True)
    (root / "shared").mkdir()
    (root / "integrations" / "wglink" / "source.json").write_text(
        json.dumps(_spec(commit)), encoding="utf-8"
    )
    (root / "shared" / "version.json").write_text(
        json.dumps({"version": version}), encoding="utf-8"
    )
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    return root


def _package(tmp_path: Path, commit: str) -> tuple[Path, Path]:
    builder = _load_builder()
    source = _source(tmp_path, commit)
    root = _wg_root(tmp_path, commit)
    archive = tmp_path / "wglink.zip"
    builder.build_package(
        source,
        archive,
        spec=_spec(commit),
        version="9.8.7",
        observed_commit=commit,
    )
    return root, archive


class _SimulatedCrash(BaseException):
    """An abrupt termination which deliberately bypasses ``except Exception``."""


def test_package_is_deterministic_and_records_every_source_hash(tmp_path: Path):
    builder = _load_builder()
    commit = "a" * 40
    source = _source(tmp_path, commit)
    first = tmp_path / "first.zip"
    second = tmp_path / "second.zip"

    builder.build_package(
        source, first, spec=_spec(commit), version="9.8.7", observed_commit=commit
    )
    builder.build_package(
        source, second, spec=_spec(commit), version="9.8.7", observed_commit=commit
    )

    assert first.read_bytes() == second.read_bytes()
    with zipfile.ZipFile(first) as archive:
        names = set(archive.namelist())
        provenance = json.loads(archive.read("wglink/provenance.json"))
        assert provenance["sourceCommit"] == commit
        assert provenance["sourceLicense"] == "AGPL-3.0-or-later"
        assert provenance["waveguideGeneratorVersion"] == "9.8.7"
        assert "wglink/LICENSE" in names
        assert "wglink/scripts/wglink_resample.py" in names
        assert "wglink/fusion-addins/WGLink/wglink_core.py" in names
        assert names == set(provenance["files"]) | {"wglink/provenance.json"}
        for name, expected in provenance["files"].items():
            assert hashlib.sha256(archive.read(name)).hexdigest() == expected


def test_package_refuses_a_checkout_other_than_the_reviewed_commit(tmp_path: Path):
    builder = _load_builder()
    source = _source(tmp_path, "a" * 40)

    with pytest.raises(builder.PackageError, match="unpinned"):
        builder.build_package(
            source,
            tmp_path / "wrong.zip",
            spec=_spec("a" * 40),
            version="1.0.0",
            observed_commit="b" * 40,
        )


def test_package_refuses_wglink_without_the_managed_runtime_contract(tmp_path: Path):
    builder = _load_builder()
    commit = "a" * 40
    source = _source(tmp_path, commit)
    (source / "fusion-addins" / "WGLink" / "wglink_core.py").write_text(
        "# old checkout\n", encoding="utf-8"
    )

    with pytest.raises(builder.PackageError, match="packaged-runtime contract"):
        builder.build_package(
            source,
            tmp_path / "old.zip",
            spec=_spec(commit),
            version="1.0.0",
            observed_commit=commit,
        )


def test_default_fusion_addins_locations_cover_both_supported_platforms(tmp_path: Path):
    installer = _load_installer()
    home = tmp_path / "home"
    appdata = tmp_path / "Roaming"
    current = (
        home
        / "Library"
        / "Application Support"
        / "Autodesk"
        / "Autodesk Fusion"
        / "API"
        / "AddIns"
    )
    assert installer.default_addins_dir("macos", home=home, environ={}) == current
    legacy = current.parents[2] / "Autodesk Fusion 360" / "API" / "AddIns"
    legacy.mkdir(parents=True)
    assert installer.default_addins_dir("macos", home=home, environ={}) == legacy
    assert installer.default_addins_dir(
        "windows", home=home, environ={"APPDATA": str(appdata)}
    ) == appdata / "Autodesk" / "Autodesk Fusion" / "API" / "AddIns"
    windows_legacy = (
        appdata / "Autodesk" / "Autodesk Fusion 360" / "API" / "AddIns"
    )
    windows_legacy.mkdir(parents=True)
    assert installer.default_addins_dir(
        "windows", home=home, environ={"APPDATA": str(appdata)}
    ) == windows_legacy
    assert installer.default_addins_dir("linux", home=home, environ={}) is None


def test_operation_lock_serializes_processes_and_is_released_by_a_crash(
    short_tmp_path: Path,
):
    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    addins.mkdir()
    ready = short_tmp_path / "lock-ready"
    release = short_tmp_path / "lock-release"
    child_code = """
import importlib.util
import os
from pathlib import Path
import sys
import time

spec = importlib.util.spec_from_file_location("install_wglink_lock_child", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with module._operation_lock(Path(sys.argv[2]), timeout=2.0):
    Path(sys.argv[3]).write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while not Path(sys.argv[4]).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    os._exit(0)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", child_code, str(INSTALLER), str(addins), str(ready), str(release)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), child.communicate(timeout=1)

        with pytest.raises(installer.InstallError, match="still running"):
            with installer._operation_lock(addins, timeout=0.1):
                pass

        release.write_text("release", encoding="utf-8")
        stdout, stderr = child.communicate(timeout=5)
        assert child.returncode == 0, (stdout, stderr)

        # os._exit bypassed the child's context-manager cleanup. The kernel,
        # not a stale lock-file convention, releases ownership on process death.
        with installer._operation_lock(addins, timeout=0.5):
            pass
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_installed_copy_points_to_wgs_existing_python_and_verified_resampler(
    short_tmp_path: Path,
):
    installer = _load_installer()
    commit = "a" * 40
    root, archive = _package(short_tmp_path, commit)
    addins = short_tmp_path / "Fusion profile" / "API" / "AddIns"

    status, target = installer.install(
        root=root,
        platform="macos",
        addins_dir=addins,
        archive_path=archive,
    )

    assert status == "installed"
    assert target == addins.resolve() / "WGLink"
    runtime = json.loads((target / installer.RUNTIME_FILE).read_text(encoding="utf-8"))
    marker = json.loads((target / installer.INSTALL_MARKER).read_text(encoding="utf-8"))
    assert Path(runtime["python"]) == (root / ".venv" / "bin" / "python").resolve()
    assert (Path(runtime["root"]) / "scripts" / "wglink_resample.py").is_file()
    assert marker == {
        "schema": 1,
        "managedBy": "waveguide-generator",
        "waveguideGeneratorRoot": str(root.resolve()),
        "waveguideGeneratorVersion": "9.8.7",
        "sourceCommit": commit,
        "addinVersion": "0.1.1",
    }
    assert (Path(runtime["root"]) / "LICENSE").read_text(encoding="utf-8") == (
        "AGPL test fixture\n"
    )

    resampler = Path(runtime["root"]) / "scripts" / "wglink_resample.py"
    resampler.write_text("# tampered after install\n", encoding="utf-8")

    second_status, second_target = installer.install(
        root=root,
        platform="macos",
        addins_dir=addins,
        archive_path=archive,
    )
    assert (second_status, second_target) == ("installed", target)
    assert resampler.read_text(encoding="utf-8") == "# exact resampler\n"


@pytest.mark.parametrize("platform_name,install_platform", [("win32", "windows"), ("darwin", "macos")])
def test_install_marker_root_derives_the_advertised_installed_launcher(
    tmp_path: Path, platform_name: str, install_platform: str,
) -> None:
    from launchers.backend_start import installed_launcher_argv

    installer = _load_installer()
    commit = "a" * 40
    package_root, archive = _package(tmp_path, commit)
    if platform_name == "win32":
        root = tmp_path / "WG install" / "app"
        launcher = root.parent / "Waveguide Generator.exe"
    else:
        root = tmp_path / "WG.app" / "Contents" / "Resources" / "app"
        launcher = root.parent.parent / "MacOS" / "Waveguide Generator"
    root.parent.mkdir(parents=True)
    package_root.rename(root)
    launcher.parent.mkdir(parents=True, exist_ok=True)
    if platform_name == "win32":
        signature = b"WG_NATIVE_ENSURE_BACKEND_V1"
        launcher.write_bytes(b"MZ fixture " + signature)
        (root.parent / "Waveguide Generator.ensure-backend-v1").write_bytes(signature)
    else:
        launcher.write_text("#!/bin/sh\n", encoding="utf-8")
        launcher.chmod(0o755)

    status, target = installer.install(
        root=root,
        platform=install_platform,
        addins_dir=tmp_path / "AddIns",
        archive_path=archive,
        python=root / ".venv" / "bin" / "python",
        data_dir=tmp_path / "data",
    )
    assert status == "installed"
    assert target is not None
    marker = json.loads((target / installer.INSTALL_MARKER).read_text(encoding="utf-8"))
    # Pin the existing schema independently of the installer's field constant:
    # adding a field also breaks ownership checks in older WG installations.
    assert set(marker) == {
        "schema", "managedBy", "waveguideGeneratorRoot",
        "waveguideGeneratorVersion", "sourceCommit", "addinVersion",
    }
    assert installer._valid_install_marker(marker, root)
    assert not installer._valid_install_marker({**marker, "launcher": str(launcher)}, root)
    marker_root = Path(marker["waveguideGeneratorRoot"])
    assert marker_root == root.resolve()
    # Mirror WGLink's derivation, without calling WG's launcher helper for it.
    if platform_name == "win32":
        derived_launcher = marker_root.parent / "Waveguide Generator.exe"
    else:
        derived_launcher = marker_root.parent.parent / "MacOS" / "Waveguide Generator"
    assert [str(derived_launcher)] == [str(launcher.resolve())] == installed_launcher_argv(
        environ={"WG2_BUNDLE": "1", "WG2_APP_ROOT": str(root)},
        platform_name=platform_name,
    )


def test_payload_directory_shortens_the_commit_without_weakening_identity(
    short_tmp_path: Path,
):
    """The payload directory name costs 12 characters of the commit, not 40.

    Windows MAX_PATH is 260 and this segment sits deep inside the WG root, so
    the full commit was a sixth of the budget. Identity is unaffected: the
    payload still carries the whole commit in provenance.json.
    """

    installer = _load_installer()
    commit = "a" * 40
    root, archive = _package(short_tmp_path, commit)
    addins = short_tmp_path / "AddIns"

    installer.install(
        root=root,
        platform="macos",
        addins_dir=addins,
        archive_path=archive,
    )

    payloads = root / "integrations" / "wglink" / "runtime" / "payloads"
    directories = [path for path in payloads.iterdir() if path.is_dir()]
    assert len(directories) == 1
    assert directories[0].name == f"wg-9.8.7-source-{commit[:12]}"

    provenance = json.loads(
        (directories[0] / "wglink" / "provenance.json").read_text(encoding="utf-8")
    )
    assert provenance["sourceCommit"] == commit


def test_developer_marker_wins_over_a_stale_wg_ownership_marker(
    short_tmp_path: Path,
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "a" * 40)
    addins = short_tmp_path / "AddIns"
    installer.install(root=root, addins_dir=addins, archive_path=archive)
    target = addins.resolve() / "WGLink"
    developer_marker = target / installer.DEVELOPER_MARKER
    developer_marker.write_text('{"managed": "elsewhere"}\n', encoding="utf-8")

    status, observed = installer.install(
        root=root,
        addins_dir=addins,
        archive_path=archive,
    )
    assert (status, observed) == ("preserved-external", target)
    assert developer_marker.is_file()

    status, observed = installer.uninstall(root=root, addins_dir=addins)
    assert (status, observed) == ("preserved-external", target)
    assert developer_marker.is_file()
    assert (target / installer.INSTALL_MARKER).is_file()


@pytest.mark.parametrize("ownership", [
    "managed", "hand-copied", "developer", "wrong-root", "invalid-schema",
    "invalid-pin", "malformed",
    pytest.param("symlink-target", marks=requires_symlinks),
    pytest.param("symlink-marker", marks=requires_symlinks),
])
def test_windows_upgrade_query_and_install_share_the_ownership_gate(
    short_tmp_path: Path, ownership: str, capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise the query setup uses, then the actual offline update it gates."""

    installer = _load_installer()
    root, archive = _package(short_tmp_path, "a" * 40)
    addins = short_tmp_path / "AddIns"
    options = dict(root=root, platform="windows", addins_dir=addins, archive_path=archive)
    assert installer.install(**options)[0] == "installed"
    target = addins.resolve() / "WGLink"
    marker_path = target / installer.INSTALL_MARKER
    marker = json.loads(marker_path.read_text())
    # An older version/pin is still owned and must be refreshed, not refused.
    marker.update(waveguideGeneratorVersion="0.3.5", addinVersion="0.2.1", sourceCommit="b" * 40)
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    sentinel = target / "old-payload.txt"
    sentinel.write_bytes(b"keep only for unowned copies")
    if ownership == "hand-copied":
        marker_path.unlink()
    elif ownership == "developer":
        (target / installer.DEVELOPER_MARKER).write_text("{}", encoding="utf-8")
    elif ownership in {"wrong-root", "invalid-schema", "invalid-pin"}:
        field, value = {
            "wrong-root": ("waveguideGeneratorRoot", str(short_tmp_path / "other-WG")),
            "invalid-schema": ("schema", True),
            "invalid-pin": ("sourceCommit", "not-a-pin"),
        }[ownership]
        marker_path.write_text(json.dumps({**marker, field: value}), encoding="utf-8")
    elif ownership == "malformed":
        marker_path.write_text("{", encoding="utf-8")
    elif ownership.startswith("symlink-"):
        link = target if ownership == "symlink-target" else marker_path
        original = link.with_name(link.name + ".original")
        link.rename(original)
        link.symlink_to(original, target_is_directory=ownership == "symlink-target")
    before = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
    query = installer.main([
        "--print-managed-target", "--root", str(root), "--platform", "windows",
        "--addins-dir", str(addins),
    ])
    assert query == (0 if ownership == "managed" else 1)
    capsys.readouterr()
    status, observed = installer.install(**options, offline_only=True)
    assert observed == target
    if ownership == "managed":
        assert status == "installed" and not sentinel.exists()
        updated = json.loads(marker_path.read_text())
        assert updated["sourceCommit"] == "a" * 40
        assert updated["waveguideGeneratorVersion"] == "9.8.7"
        assert updated["addinVersion"] == "0.1.1"
    else:
        assert status == "preserved-external" and sentinel.exists()
        after = {path.relative_to(target): path.read_bytes() for path in target.rglob("*") if path.is_file()}
        assert after == before
        if ownership == "symlink-target":
            assert target.is_symlink()
        elif ownership == "symlink-marker":
            assert marker_path.is_symlink()


def test_symlinked_ownership_marker_is_never_treated_as_managed(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "a" * 40)
    addins = short_tmp_path / "AddIns"
    installer.install(root=root, addins_dir=addins, archive_path=archive)
    target = addins.resolve() / "WGLink"
    marker = target / installer.INSTALL_MARKER
    real_is_symlink = Path.is_symlink

    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda path: path == marker or real_is_symlink(path),
    )

    assert not installer.is_managed_target(target, root)


def test_platform_install_preserves_a_developer_managed_copy(tmp_path: Path):
    installer = _load_installer()
    root = _wg_root(tmp_path, "a" * 40)
    addins = tmp_path / "AddIns"
    target = addins / "WGLink"
    target.mkdir(parents=True)
    developer_file = target / "developer.py"
    developer_file.write_text("keep me\n", encoding="utf-8")

    status, observed = installer.install(
        root=root, platform="macos", addins_dir=addins
    )

    assert (status, observed) == ("preserved-external", target.resolve())
    assert developer_file.read_text(encoding="utf-8") == "keep me\n"
    assert not (root / "integrations" / "wglink" / "runtime").exists()


def test_tampered_package_is_refused_before_an_existing_install_changes(short_tmp_path: Path):
    installer = _load_installer()
    commit = "a" * 40
    root, archive = _package(short_tmp_path, commit)
    addins = short_tmp_path / "AddIns"
    installer.install(
        root=root, platform="macos", addins_dir=addins, archive_path=archive
    )
    target = addins.resolve() / "WGLink"
    before = (target / "WGLink.py").read_bytes()
    tampered = short_tmp_path / "tampered.zip"
    with zipfile.ZipFile(archive) as original, zipfile.ZipFile(tampered, "w") as changed:
        for info in original.infolist():
            data = original.read(info)
            if info.filename.endswith("/WGLink.py"):
                data += b"# tampered\n"
            changed.writestr(info, data)

    with pytest.raises(installer.InstallError, match="hash mismatch"):
        installer.install(
            root=root,
            platform="macos",
            addins_dir=addins,
            archive_path=tampered,
        )

    assert (target / "WGLink.py").read_bytes() == before


def test_uninstall_recovers_an_external_copy_moved_before_an_install_crash(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "a" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    external = target / "external.py"
    external.write_text("keep me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_moving_previous(path: Path, destination: Path):
        result = real_rename(path, destination)
        if path == target and Path(destination).name == "previous":
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_moving_previous)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    assert not target.exists()
    journal = addins / installer.TRANSACTION_JOURNAL
    assert journal.is_file()

    status, observed = installer.uninstall(root=root, addins_dir=addins)

    assert (status, observed) == ("preserved-external", target)
    assert external.read_text(encoding="utf-8") == "keep me\n"
    assert not journal.exists()
    assert not list(addins.glob(".WGLink-install-*"))


def test_recovery_finishes_an_install_that_crashes_after_publication(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "b" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    (target / "external.py").write_text("replace me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_publishing(path: Path, destination: Path):
        result = real_rename(path, destination)
        if (
            Path(destination) == target
            and path.name == "WGLink"
            and path.parent.name.startswith(".WGLink-install-")
        ):
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_publishing)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    journal = addins / installer.TRANSACTION_JOURNAL
    transaction = json.loads(journal.read_text(encoding="utf-8"))
    previous = addins / transaction["workspace"] / "previous"
    assert (target / "WGLink.py").is_file()
    assert (previous / "external.py").is_file()

    observed = installer.managed_target(root=root, addins_dir=addins)

    assert observed == target
    assert installer.is_managed_target(target, root)
    assert not journal.exists()
    assert not previous.exists()
    assert not list(addins.glob(".WGLink-install-*"))


def test_recovery_tolerates_generated_bytecode_after_publication(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "b" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    (target / "external.py").write_text("replace me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_publishing(path: Path, destination: Path):
        result = real_rename(path, destination)
        if (
            Path(destination) == target
            and path.name == "WGLink"
            and path.parent.name.startswith(".WGLink-install-")
        ):
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_publishing)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    journal = addins / installer.TRANSACTION_JOURNAL
    transaction = json.loads(journal.read_text(encoding="utf-8"))
    previous = addins / transaction["workspace"] / "previous"
    bytecode = target / "__pycache__" / "wglink_core.cpython-311.pyc"
    bytecode.parent.mkdir()
    bytecode.write_bytes(b"generated while Fusion imported WGLink")

    observed = installer.managed_target(root=root, addins_dir=addins)

    assert observed == target
    assert bytecode.is_file()
    assert not journal.exists()
    assert not previous.exists()


@pytest.mark.parametrize(
    "extra_name",
    (
        "__pycache__/not_packaged.cpython-311.pyc",
        "__pycache__/wglink_core.pyc",
        "wglink_core.cpython-311.pyc",
    ),
)
def test_recovery_rejects_unrelated_or_nonstandard_bytecode(
    short_tmp_path: Path, monkeypatch, extra_name: str
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "b" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    (target / "external.py").write_text("keep me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_publishing(path: Path, destination: Path):
        result = real_rename(path, destination)
        if (
            Path(destination) == target
            and path.name == "WGLink"
            and path.parent.name.startswith(".WGLink-install-")
        ):
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_publishing)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    journal = addins / installer.TRANSACTION_JOURNAL
    transaction = json.loads(journal.read_text(encoding="utf-8"))
    previous = addins / transaction["workspace"] / "previous"
    extra = target.joinpath(*PurePosixPath(extra_name).parts)
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_bytes(b"not a permitted generated cache file")

    with pytest.raises(installer.InstallError, match="unexpected installed target"):
        installer.managed_target(root=root, addins_dir=addins)

    assert journal.is_file()
    assert extra.is_file()
    assert (previous / "external.py").read_text(encoding="utf-8") == "keep me\n"


def test_recovery_keeps_the_backup_when_the_published_payload_was_tampered(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "b" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    (target / "external.py").write_text("keep me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_publishing(path: Path, destination: Path):
        result = real_rename(path, destination)
        if (
            Path(destination) == target
            and path.name == "WGLink"
            and path.parent.name.startswith(".WGLink-install-")
        ):
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_publishing)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    journal = addins / installer.TRANSACTION_JOURNAL
    transaction = json.loads(journal.read_text(encoding="utf-8"))
    previous = addins / transaction["workspace"] / "previous"
    (target / "WGLink.py").write_text("# incomplete after crash\n", encoding="utf-8")

    with pytest.raises(installer.InstallError, match="unexpected installed target"):
        installer.managed_target(root=root, addins_dir=addins)

    assert journal.is_file()
    assert (target / "WGLink.py").read_text(encoding="utf-8") == (
        "# incomplete after crash\n"
    )
    assert (previous / "external.py").read_text(encoding="utf-8") == "keep me\n"


def test_recovery_refuses_a_journal_owned_by_another_wg_root(
    short_tmp_path: Path, monkeypatch
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "c" * 40)
    other_root = _wg_root(short_tmp_path / "other", "d" * 40)
    addins = short_tmp_path / "AddIns"
    target = addins.resolve() / "WGLink"
    target.mkdir(parents=True)
    (target / "external.py").write_text("keep me\n", encoding="utf-8")
    real_rename = Path.rename

    def crash_after_moving_previous(path: Path, destination: Path):
        result = real_rename(path, destination)
        if path == target and Path(destination).name == "previous":
            raise _SimulatedCrash
        return result

    monkeypatch.setattr(Path, "rename", crash_after_moving_previous)
    with pytest.raises(_SimulatedCrash):
        installer.install(
            root=root,
            addins_dir=addins,
            archive_path=archive,
            replace_external=True,
        )
    monkeypatch.setattr(Path, "rename", real_rename)

    journal = addins / installer.TRANSACTION_JOURNAL
    transaction = json.loads(journal.read_text(encoding="utf-8"))
    previous = addins / transaction["workspace"] / "previous"
    with pytest.raises(installer.InstallError, match="belongs to a different"):
        installer.uninstall(root=other_root, addins_dir=addins)

    assert journal.is_file()
    assert (previous / "external.py").is_file()
    installer._recover_install_transaction(addins.resolve(), root.resolve())
    assert (target / "external.py").read_text(encoding="utf-8") == "keep me\n"


def test_uninstall_removes_only_the_copy_managed_by_this_wg_root(short_tmp_path: Path):
    installer = _load_installer()
    commit = "a" * 40
    root, archive = _package(short_tmp_path, commit)
    addins = short_tmp_path / "AddIns"
    installer.install(
        root=root, platform="macos", addins_dir=addins, archive_path=archive
    )

    status, target = installer.uninstall(
        root=root, platform="macos", addins_dir=addins
    )

    assert status == "removed"
    assert not target.exists()
    assert (root / "integrations" / "wglink" / "runtime").is_dir()
    # The operation lock goes with the last of WGLink's entries on Windows (the
    # 0.3.4 uninstall left a lone .WGLink-install.lock in Fusion's AddIns); POSIX
    # keeps it so a waiter never wins an unlinked file.
    assert [entry.name for entry in addins.iterdir()] == (
        [] if sys.platform == "win32" else [installer.TRANSACTION_LOCK]
    )


def test_uninstall_keeps_the_lock_while_anything_of_wglinks_remains(short_tmp_path: Path):
    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    external = addins / "WGLink"
    external.mkdir(parents=True)
    (external / "WGLink.py").write_text("# the user's own\n", encoding="utf-8")

    status, _target = installer.uninstall(root=short_tmp_path, platform="macos", addins_dir=addins)

    assert status == "preserved-external"
    assert (external / "WGLink.py").is_file()
    assert (addins / installer.TRANSACTION_LOCK).is_file()


def test_uninstall_removes_a_lock_an_earlier_install_left_on_its_own_only_on_windows(short_tmp_path: Path):
    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    addins.mkdir()
    (addins / installer.TRANSACTION_LOCK).write_bytes(b"\0")
    (addins / "OtherAddIn").mkdir()

    installer.uninstall(root=short_tmp_path, platform="macos", addins_dir=addins)

    expected = ["OtherAddIn"] if sys.platform == "win32" else [installer.TRANSACTION_LOCK, "OtherAddIn"]
    assert sorted(entry.name for entry in addins.iterdir()) == sorted(expected)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows refuses to delete an open file")
def test_uninstall_leaves_the_lock_to_a_process_that_has_it_open(short_tmp_path: Path):
    """Another WGLink operation that has opened the lock and is waiting for it
    keeps it: Windows refuses the delete, and nothing is replaced underneath it."""

    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    addins.mkdir()
    lock = addins / installer.TRANSACTION_LOCK
    lock.write_bytes(b"\0")
    ready = short_tmp_path / "open-ready"
    release = short_tmp_path / "open-release"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys, time\nfrom pathlib import Path\n"
            "with open(sys.argv[1], 'r+b'):\n"
            "    Path(sys.argv[2]).write_text('ready')\n"
            "    deadline = time.monotonic() + 10\n"
            "    while not Path(sys.argv[3]).exists() and time.monotonic() < deadline:\n"
            "        time.sleep(0.01)\n",
            str(lock),
            str(ready),
            str(release),
        ]
    )
    try:
        deadline = time.monotonic() + 5.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()

        installer.uninstall(root=short_tmp_path, platform="macos", addins_dir=addins)

        assert lock.is_file()
    finally:
        release.write_text("release", encoding="utf-8")
        child.wait(timeout=10)


def test_posix_uninstall_never_unlinks_the_lock_it_holds(short_tmp_path: Path, monkeypatch):
    """A process whose code does not re-check the path could win the unlinked
    inode while another caller creates a new file: POSIX keeps the lock file."""

    if sys.platform == "win32":
        pytest.skip("Windows deletes the lock after closing it")
    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    addins.mkdir()
    unlinked: list[Path] = []
    unlink = Path.unlink
    monkeypatch.setattr(
        Path, "unlink", lambda self, *a, **k: unlinked.append(self) or unlink(self, *a, **k)
    )

    with installer._operation_lock(addins, discard_when_unused=True):
        pass

    assert installer.TRANSACTION_LOCK not in [path.name for path in unlinked]
    assert (addins / installer.TRANSACTION_LOCK).is_file()


def test_a_lock_won_on_a_removed_file_is_given_up_for_the_one_the_path_names(
    short_tmp_path: Path, monkeypatch
):
    """A lock file removed while a waiter has it open (an older uninstall, or
    anything else) leaves the waiter a file nobody else can see: it must open
    the path again."""

    installer = _load_installer()
    addins = short_tmp_path / "AddIns"
    addins.mkdir()
    opened: list[Path] = []
    open_lock_file = installer._open_lock_file
    answers = iter([False, True])
    monkeypatch.setattr(
        installer, "_open_lock_file", lambda path: opened.append(path) or open_lock_file(path)
    )
    monkeypatch.setattr(installer, "_names_locked_file", lambda _path, _handle: next(answers))

    with installer._operation_lock(addins, timeout=1.0):
        pass

    assert opened == [addins / installer.TRANSACTION_LOCK] * 2


@pytest.mark.parametrize("other_installation", [False, True])
def test_uninstall_preserves_shared_payloads_and_cache(
    short_tmp_path: Path, monkeypatch, capsys, other_installation: bool
):
    installer = _load_installer()
    root, archive = _package(short_tmp_path, "a" * 40)
    data = short_tmp_path / "data"
    monkeypatch.setenv("WG2_BUNDLE", "1")
    monkeypatch.setenv("WG2_DATA_DIR", str(data))
    addins = short_tmp_path / "AddIns-a"
    installer.install(root=root, addins_dir=addins, archive_path=archive)
    state = installer.state_root(root, data_dir=data)
    cache = installer._cache_path(state, "9.8.7", "a" * 40)
    cache.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(archive, cache)

    def fingerprint(directory):
        return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}

    if other_installation:
        other_root = _wg_root(short_tmp_path / "other", "a" * 40)
        other_addins = short_tmp_path / "AddIns-b"
        installer.install(root=other_root, addins_dir=other_addins, archive_path=archive)
        other_target = other_addins / "WGLink"
        before_other = fingerprint(other_target)
        first_pointer = json.loads((addins / "WGLink" / "wglink_runtime.json").read_text())
        other_pointer = json.loads((other_target / "wglink_runtime.json").read_text())
        assert first_pointer["root"] == other_pointer["root"]
    before_state = fingerprint(state)
    assert before_state

    assert installer.main([
        "--uninstall", "--yes", "--root", str(root), "--addins-dir", str(addins)
    ]) == 0

    assert not (addins / "WGLink").exists()
    assert state.is_dir() and fingerprint(state) == before_state
    assert "preserved shared runtime payloads and package cache" in capsys.readouterr().out
    if other_installation:
        assert fingerprint(other_target) == before_other
        assert Path(other_pointer["root"]).is_dir()


def test_fetch_uses_a_disposable_checkout_of_the_exact_commit(tmp_path: Path):
    installer = _load_installer()
    source = _source(tmp_path, "unused")
    subprocess_commands = (
        ["git", "init", "--quiet"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "WGLink package test"],
        ["git", "add", "."],
        ["git", "commit", "--quiet", "-m", "fixture"],
    )
    for command in subprocess_commands:
        assert subprocess.run(command, cwd=source).returncode == 0
    commit = (
        subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=source,
            capture_output=True,
            text=True,
            check=True,
        )
        .stdout.strip()
    )
    root = _wg_root(tmp_path / "wg", commit)
    source_spec = _spec(commit)
    source_spec["repository"] = str(source)
    (root / "integrations" / "wglink" / "source.json").write_text(
        json.dumps(source_spec), encoding="utf-8"
    )

    package = installer._fetch_package(root, installer.state_root(root))

    provenance, _payloads = installer.verify_package(package, root=root)
    assert provenance["sourceCommit"] == commit
    assert package.is_file()


def test_fetch_never_renames_the_package_across_volumes(tmp_path: Path, monkeypatch):
    """A rename cannot cross volumes.

    The Windows RC runner keeps TEMP on C: and the checkout on D:, so moving an
    archive built in the system temporary directory into the checkout's cache
    failed the bundle build with WinError 17. Put the temporary directory on a
    pretend second volume and refuse any rename that leaves it, as Windows does.
    """

    installer = _load_installer()
    source = _source(tmp_path, "unused")
    for command in (
        ["git", "init", "--quiet"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "WGLink package test"],
        ["git", "add", "."],
        ["git", "commit", "--quiet", "-m", "fixture"],
    ):
        assert subprocess.run(command, cwd=source).returncode == 0
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    # The source has moved on since the pin: the package must hold the pinned
    # commit's files, not the latest ones.
    (source / "fusion-addins" / "WGLink" / "WGLink.py").write_text(
        "def run(_context): raise SystemExit\n", encoding="utf-8"
    )
    subprocess.run(["git", "commit", "--quiet", "-am", "later"], cwd=source, check=True)
    root = _wg_root(tmp_path / "wg", commit)
    spec = _spec(commit)
    spec["repository"] = str(source)
    (root / "integrations" / "wglink" / "source.json").write_text(
        json.dumps(spec), encoding="utf-8"
    )
    other_volume = tmp_path / "other-volume"
    other_volume.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(other_volume))
    replace = Path.replace

    def replace_within_one_volume(self: Path, target):
        if self.is_relative_to(other_volume) != Path(target).is_relative_to(other_volume):
            raise OSError(errno.EXDEV, "Invalid cross-device link", str(self), None, str(target))
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", replace_within_one_volume)

    package = installer._fetch_package(root, installer.state_root(root))

    provenance, payloads = installer.verify_package(package, root=root)
    assert provenance["sourceCommit"] == commit
    [packaged] = [data for name, data in payloads.items() if name.endswith("/WGLink.py")]
    assert packaged == b"def run(_context): pass\n"
    assert list(package.parent.iterdir()) == [package]


@pytest.mark.parametrize("member", [
    "wglink/D:/outside.txt", "wglink/D:outside.txt", "wglink/file:stream",
    "wglink/NUL.txt", "wglink/file.", "wglink/file ",
    "wglink/./alias.txt", "wglink//alias.txt", "wglink/../outside.txt",
    "wglink/fusion-addins/WGLink/WGLINK.PY",
])
def test_unsafe_or_aliased_payload_is_refused_before_materialization(
    tmp_path: Path, member: str,
) -> None:
    installer = _load_installer()
    root, archive = _package(tmp_path, "a" * 40)
    with zipfile.ZipFile(archive) as original:
        payloads = {name: original.read(name) for name in original.namelist()}
    payloads[member] = b"must not be written"
    provenance = json.loads(payloads["wglink/provenance.json"])
    provenance["files"][member] = hashlib.sha256(payloads[member]).hexdigest()
    payloads["wglink/provenance.json"] = json.dumps(provenance).encode()
    with zipfile.ZipFile(archive, "w") as edited:
        for name, data in payloads.items():
            edited.writestr(name, data)
    state = installer.state_root(root)
    with pytest.raises(installer.InstallError, match="unsafe member|duplicate member"):
        installer._materialize_runtime(archive, root=root, state=state)
    assert not (state / "payloads").exists()
    assert not (root / "integrations/wglink/runtime/payloads").exists()


def test_a_shipped_package_installs_with_no_network_at_all(tmp_path: Path):
    """The point of shipping the archive in the release.

    ``repository`` here is an address nothing can reach, so any fetch would
    fail. An installed application must still be able to bring its add-in up to
    the pin, because it can neither build the package nor write one into its own
    code-signed app layer.
    """

    installer = _load_installer()
    commit = "c" * 40
    root, archive = _package(tmp_path, commit)
    shipped = installer.shipped_package(root, "9.8.7", commit)
    shipped.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(archive, shipped)
    addins = tmp_path / "AddIns"

    status, target = installer.install(
        root=root,
        addins_dir=addins,
        data_dir=tmp_path / "data",
        offline_only=True,
    )

    assert status == "installed"
    assert (target / "WGLink.py").is_file()
    marker = json.loads((target / installer.INSTALL_MARKER).read_text(encoding="utf-8"))
    assert marker["sourceCommit"] == commit


def test_offline_only_refuses_cache_when_the_shipped_package_is_missing(
    short_tmp_path: Path,
):
    installer = _load_installer()
    commit = "e" * 40
    root, archive = _package(short_tmp_path, commit)
    state = installer.state_root(root)
    cached = installer._cache_path(state, "9.8.7", commit)
    cached.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(archive, cached)
    addins = short_tmp_path / "AddIns"

    with pytest.raises(installer.InstallError, match="does not contain its package for the Waveguide Generator add-in in Fusion"):
        installer.install(root=root, addins_dir=addins, offline_only=True)

    assert cached.is_file()
    assert not (addins / "WGLink").exists()


def test_a_bundle_keeps_its_writable_state_out_of_the_application(
    tmp_path: Path, monkeypatch
):
    """An app layer is read-only and code-signed. Writing payloads into it is
    what made a packaged Waveguide Generator unable to install its own add-in."""

    installer = _load_installer()
    root = _wg_root(tmp_path, "d" * 40)
    data = tmp_path / "data"

    monkeypatch.delenv("WG2_BUNDLE", raising=False)
    assert installer.state_root(root, data_dir=data) == (
        root / "integrations" / "wglink" / "runtime"
    )

    monkeypatch.setenv("WG2_BUNDLE", "1")
    bundled = installer.state_root(root, data_dir=data)
    assert root not in bundled.parents and bundled != root
    assert bundled.parts[-2:] == ("wglink", "runtime")


def test_the_package_is_the_same_archive_whatever_the_host_does_to_line_endings(
    tmp_path: Path, monkeypatch
):
    """A build host must not be able to change what the release ships.

    Once a release carries this archive it is inside the app layer's
    ``treeSha256``, and ``release.yml`` asserts that the Windows and macOS hosts
    produce an identical layer. The add-in repository declares no ``text``
    attribute for its sources and Git for Windows defaults to
    ``core.autocrlf=true``, so an inherited checkout would arrive CRLF on one
    host and LF on the other: measured before the fix, 13 of 43 members differed,
    each longer by a byte a line, and the two archives hashed differently.

    ``GIT_CONFIG_GLOBAL`` is what makes this reproducible off Windows -- it is
    the host configuration the fetch would otherwise inherit.
    """

    installer = _load_installer()
    source = _source(tmp_path, "unused")
    for command in (
        ["git", "init", "--quiet"],
        ["git", "config", "user.email", "test@example.invalid"],
        ["git", "config", "user.name", "WGLink package test"],
        ["git", "add", "."],
        ["git", "commit", "--quiet", "-m", "fixture"],
    ):
        assert subprocess.run(command, cwd=source).returncode == 0
    commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=source,
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    root = _wg_root(tmp_path, commit)
    spec = _spec(commit)
    spec["repository"] = str(source)
    (root / "integrations" / "wglink" / "source.json").write_text(
        json.dumps(spec), encoding="utf-8"
    )

    digests = []
    for index, autocrlf in enumerate(("false", "true")):
        config = tmp_path / f"gitconfig-{index}"
        config.write_text(f"[core]\n\tautocrlf = {autocrlf}\n", encoding="utf-8")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        package = installer._fetch_package(root, tmp_path / f"state-{index}")
        digests.append(hashlib.sha256(package.read_bytes()).hexdigest())

    assert digests[0] == digests[1]

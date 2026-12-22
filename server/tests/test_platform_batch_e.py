from __future__ import annotations

import json
import logging
import os
from pathlib import Path

import pytest

from server.platform import instance
from server.platform.instance import InstanceAlreadyRunning, InstanceLock
from server.platform.logging_setup import _rotate_if_needed, flush_logs, setup_logging
from server.platform.paths import (
    data_paths,
    ensure_data_layout,
    migrate_legacy_data_dir,
    resolve_data_dir,
)


def test_data_dir_macos_layout(tmp_path: Path) -> None:
    root = resolve_data_dir(system="Darwin", environ={}, home=tmp_path)
    assert root == tmp_path / "Library" / "Application Support" / "WaveguideGenerator"


def test_data_dir_windows_layout(tmp_path: Path) -> None:
    appdata = tmp_path / "Roaming"
    assert resolve_data_dir(system="Windows", environ={"APPDATA": str(appdata)}) == (
        appdata / "WaveguideGenerator"
    )


@pytest.mark.parametrize("xdg", [None, "xdg-data"])
def test_data_dir_linux_layout(tmp_path: Path, xdg: str | None) -> None:
    environ = {} if xdg is None else {"XDG_DATA_HOME": str(tmp_path / xdg)}
    expected_parent = tmp_path / ".local" / "share" if xdg is None else tmp_path / xdg
    assert resolve_data_dir(system="Linux", environ=environ, home=tmp_path) == (
        expected_parent / "WaveguideGenerator"
    )


def test_old_only_data_directory_is_moved_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    parent = tmp_path / "Library" / "Application Support"
    old = parent / "WaveguideGenerator2"
    new = parent / "WaveguideGenerator"
    old.mkdir(parents=True)
    (old / "marker").write_text("legacy", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="wg.paths"):
        result = migrate_legacy_data_dir(system="Darwin", environ={}, home=tmp_path)

    assert result.state == "moved"
    assert not old.exists()
    assert (new / "marker").read_text(encoding="utf-8") == "legacy"
    assert f"Moved legacy data directory from {old} to {new}" in caplog.text


def test_new_only_data_directory_is_untouched(tmp_path: Path) -> None:
    parent = tmp_path / "Library" / "Application Support"
    new = parent / "WaveguideGenerator"
    new.mkdir(parents=True)
    marker = new / "marker"
    marker.write_text("current", encoding="utf-8")

    result = migrate_legacy_data_dir(system="Darwin", environ={}, home=tmp_path)

    assert result.state == "unchanged"
    assert marker.read_text(encoding="utf-8") == "current"
    assert not (parent / "WaveguideGenerator2").exists()


def test_both_data_directories_warn_and_current_directory_wins(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    parent = tmp_path / "Library" / "Application Support"
    old = parent / "WaveguideGenerator2"
    new = parent / "WaveguideGenerator"
    old.mkdir(parents=True)
    new.mkdir()
    (old / "marker").write_text("legacy", encoding="utf-8")
    (new / "marker").write_text("current", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="wg.paths"):
        result = migrate_legacy_data_dir(system="Darwin", environ={}, home=tmp_path)

    assert result.state == "both_exist"
    assert result.new == new
    assert (old / "marker").read_text(encoding="utf-8") == "legacy"
    assert (new / "marker").read_text(encoding="utf-8") == "current"
    assert "using the current directory" in caplog.text


def test_data_dir_override_and_subdirectories(tmp_path: Path) -> None:
    override = tmp_path / "isolated-v2"
    paths = ensure_data_layout(environ={"WG2_DATA_DIR": str(override)})
    assert paths == data_paths(override)
    assert [path.is_dir() for path in (paths.root, paths.db, paths.logs, paths.locks)] == [
        True,
        True,
        True,
        True,
    ]
    assert "Waveguide Generator" not in str(paths.root)


def test_instance_lock_acquire_conflict_and_release(tmp_path: Path) -> None:
    first = InstanceLock(tmp_path)
    first.acquire(3100)
    try:
        with pytest.raises(InstanceAlreadyRunning) as captured:
            InstanceLock(tmp_path).acquire(3101)
        assert captured.value.info.pid == first._pid
        assert captured.value.info.port == 3100
    finally:
        first.release()
    # Advisory locks retain the metadata inode after release; a new process
    # locks and overwrites that same file instead of racing an unlink/recreate.
    assert (tmp_path / "server.pid").exists()
    replacement = InstanceLock(tmp_path)
    replacement.acquire(3101)
    replacement.release()


def test_instance_lock_replaces_stale_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lock_path = tmp_path / "server.pid"
    lock_path.write_text(json.dumps({"pid": 999_999_999, "port": 3100}), encoding="utf-8")

    def consulted(pid: int) -> bool:
        raise AssertionError(f"the advisory lock decides, not the recorded pid {pid}")

    monkeypatch.setattr(instance, "_pid_is_running", consulted)

    lock = InstanceLock(tmp_path)
    info = lock.acquire(3102)
    try:
        recorded = json.loads(lock_path.read_text(encoding="utf-8"))
        assert (info.pid, info.port) == (os.getpid(), 3102)
        assert (recorded["pid"], recorded["port"]) == (os.getpid(), 3102)
    finally:
        lock.release()


def test_requested_port_precedence_and_validation() -> None:
    assert instance.requested_port(environ={}) == 3100
    assert instance.requested_port(environ={"WG2_PORT": "3210"}) == 3210
    assert instance.requested_port(3220, environ={"WG2_PORT": "3210"}) == 3220
    with pytest.raises(ValueError, match="1 to 65535"):
        instance.requested_port(environ={"WG2_PORT": "not-a-port"})


def test_logging_rotates_five_megabyte_file(tmp_path: Path) -> None:
    limit = 5 * 1024 * 1024  # The promise itself, not the constant under test.
    paths = ensure_data_layout(tmp_path)
    log_path, backup = paths.logs / "server.log", paths.logs / "server.log.1"
    previous = b"previous run\n".ljust(limit, b"\0")

    log_path.write_bytes(previous[:-1])
    _rotate_if_needed(log_path)
    assert not backup.exists()
    assert log_path.read_bytes() == previous[:-1]

    log_path.write_bytes(previous)
    root = logging.getLogger()
    level, handlers = root.level, tuple(root.handlers)
    try:
        setup_logging(paths)
        flush_logs()
        assert backup.read_bytes() == previous
        assert b"previous run" not in log_path.read_bytes()
    finally:
        flush_logs()
        for handler in tuple(root.handlers):
            if handler not in handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(level)

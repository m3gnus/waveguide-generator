from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
MACOS = ROOT / "launchers" / "macos"
COMMAND = MACOS / "launch-wg.command"
APP_EXECUTABLE = (
    MACOS / "Waveguide Generator.app" / "Contents" / "MacOS" / "Waveguide Generator"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_finder_app_delegates_to_the_validated_command_launcher() -> None:
    source = _read(APP_EXECUTABLE)
    assert "launchers/macos/launch-wg.command" in source
    assert "exec \"$LAUNCHER\"" in source
    assert "-m launchers.statusapp" not in source
    assert "scripts/bootstrap.py" not in source
    assert "WG2_FINDER_APP=1" in source


def test_there_is_exactly_one_macos_launcher() -> None:
    """The dev variant is retired; its rebuild lives in the single launcher.

    Two launchers was the whole complaint: the normal one told the user to quit
    and run the other whenever the frontend was stale.
    """

    commands = sorted(path.name for path in MACOS.glob("*.command"))
    assert commands == ["launch-wg.command"]


def test_the_launcher_never_changes_git_or_calls_the_retired_launcher() -> None:
    source = _read(COMMAND)
    assert "git pull" not in source
    assert "git fetch" not in source
    # The retired launcher must not be delegated to or advised. It may still be
    # named in a comment explaining where this build step came from, so only
    # executable lines are checked.
    code = [
        line for line in source.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert not [line for line in code if "launch-wg-dev" in line]


def _launch(tmp_path: Path, *, freshness: int, dist: bool = True, vite: bool = True,
            build_fails: bool = False, **environment: str) -> tuple[subprocess.CompletedProcess[str], list[str], Path]:
    """Run the real launcher in a disposable checkout whose Python and npm only log."""

    checkout = tmp_path / "checkout"
    launcher = checkout / COMMAND.relative_to(ROOT)
    for path in ("launch/serve.py", "server/__init__.py", "launchers/statusapp/__main__.py",
                 "scripts/frontend_freshness.py", "frontend/package.json"):
        (checkout / path).parent.mkdir(parents=True, exist_ok=True)
        (checkout / path).write_text("", encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.write_bytes(COMMAND.read_bytes())
    index = checkout / "frontend" / "dist" / "index.html"
    if dist:
        index.parent.mkdir()
        index.write_text("previous build", encoding="utf-8")
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    shims = tmp_path / "bin"
    shims.mkdir()
    programs = {
        shims / "python": f'''echo "python $*" >> "{calls}"
case "$*" in *" --check "*) exit {freshness};; esac
''',
        shims / "npm": f'''echo "npm $*" >> "{calls}"
[ "$PWD" = "$(cd "{checkout}/frontend" && pwd)" ] || exit 8
{"exit 1" if build_fails else 'mkdir -p dist && echo "new build" > dist/index.html'}
''',
    }
    if vite:
        programs[checkout / "frontend" / "node_modules" / ".bin" / "vite"] = ""
    for path, body in programs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
        path.chmod(0o755)
    # WG2_FINDER_APP stays unset: with it the launcher would open an alert.
    result = subprocess.run(
        ["/bin/bash", str(launcher), "--no-gui"], cwd=tmp_path, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
        env={"HOME": str(tmp_path), "PATH": f"{shims}:/usr/bin:/bin", "WG2_PYTHON": str(shims / "python"), **environment},
    )
    return result, calls.read_text(encoding="utf-8").splitlines(), index


CHECK = "python {checkout}/scripts/frontend_freshness.py --check --quiet"
MARK = "python {checkout}/scripts/frontend_freshness.py --mark --quiet"
BUILD = "npm run build"
START = "python -m launchers.statusapp --no-gui"


@pytest.mark.skipif(os.name == "nt", reason="the macOS launcher is a bash script")
@pytest.mark.parametrize("scenario, expected, served, warning", [
    pytest.param({"freshness": 0}, [CHECK, START], "previous build", None, id="fresh"),
    pytest.param({"freshness": 1}, [CHECK, BUILD, MARK, START], "new build\n", None, id="stale"),
    pytest.param({"freshness": 1, "dist": False}, [CHECK, BUILD, MARK, START], "new build\n", None, id="never-built"),
    pytest.param({"freshness": 1, "WG2_SKIP_FRONTEND_BUILD": "1"}, [START], "previous build", None, id="skipped"),
    pytest.param({"freshness": 2}, [CHECK, START], "previous build", "could not run", id="check-broken"),
    pytest.param({"freshness": 1, "vite": False}, [CHECK, START], "previous build", "cannot rebuild it", id="cannot-build"),
    pytest.param({"freshness": 1, "build_fails": True}, [CHECK, BUILD, START], "previous build",
                 "The frontend build failed", id="build-fails"),
])
def test_the_launcher_rebuilds_when_it_can_and_starts_regardless(
    tmp_path: Path, scenario: dict, expected: list[str], served: str, warning: str | None
) -> None:
    """No Node, no node_modules, or a failed build must not cost the app."""

    result, calls, index = _launch(tmp_path, **scenario)

    assert result.returncode == 0, result.stdout + result.stderr
    checkout = index.parents[2].resolve()
    # An explicit WG2_PYTHON is first asked whether it can import the server.
    assert calls == ["python -c import fastapi, uvicorn", *(line.format(checkout=checkout) for line in expected)]
    assert index.read_text(encoding="utf-8") == served
    assert ("WARNING" in result.stdout) == (warning is not None)
    assert warning is None or warning in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="the macOS launcher is a bash script")
def test_a_missing_frontend_build_is_named_rather_than_raised(tmp_path: Path) -> None:
    """Without dist the server dies in starlette, several frames deep.

    "Directory '.../frontend/dist' does not exist" reaching a user as a Python
    traceback is exactly the "it can't start" this launcher exists to prevent.
    """

    result, calls, index = _launch(tmp_path, freshness=1, dist=False, build_fails=True)

    assert result.returncode == 1
    assert "frontend/dist/index.html is missing" in result.stdout
    assert "npm run build" in result.stdout.split("ERROR:", 1)[1]
    assert BUILD in calls and START not in calls
    assert not index.exists()


def test_macos_launchers_are_executable() -> None:
    for path in (COMMAND, APP_EXECUTABLE):
        relative = path.relative_to(ROOT)
        mode = subprocess.run(
            ["git", "ls-files", "--stage", "--", relative.as_posix()],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.split(maxsplit=1)[0]
        assert mode == "100755", f"{relative} is not executable in the Git index"

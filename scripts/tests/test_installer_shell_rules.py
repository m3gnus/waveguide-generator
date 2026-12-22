"""Static rules for the shipped POSIX installer scripts, checked on every OS."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = (
    ROOT / "installers" / "macos" / "dmg-install.command",
    ROOT / "installers" / "linux" / "bundle-install.sh",
)
# `return` with no operand, as its own command: at the end of a line, before
# `;`, `}` or `)`, or after `||` / `&&`.
BARE_RETURN = re.compile(r"(?:^|[;&|{(]|\bthen|\bdo|\belse)\s*return\s*(?:$|[;})])")


def code_lines(path: Path) -> list[tuple[int, str]]:
    lines = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.split("#", 1)[0] if not line.lstrip().startswith("#!") else ""
        if stripped.strip():
            lines.append((number, stripped))
    return lines


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_every_return_states_its_status(script: Path) -> None:
    """Bash 5 makes a bare `return` inside a trap handler (cleanup runs in the
    EXIT trap) report the status from before the trap, not the last test's.
    Bash 3.2, macOS's /bin/sh, does not, so only Linux showed it: every
    identity check in rollback failed there. An explicit status is safe in
    every shell."""

    bare = [f"{script.name}:{number}: {line.strip()}" for number, line in code_lines(script)
            if BARE_RETURN.search(line)]
    assert bare == [], "bare return:\n" + "\n".join(bare)


def test_the_rule_finds_each_bare_return_form() -> None:
    for line in ("    return", "    [ -e x ] || return", "  if x; then return; fi", "{ y; return; }", "f() ( return )"):
        assert BARE_RETURN.search(line), line
    for line in ("    return 0", "    return 1", '    return "$status"', "    return $?", "# return"):
        assert not BARE_RETURN.search(line.split("#", 1)[0]), line


def test_the_stress_series_run_on_demand_only() -> None:
    """The full-count installer series are an on-demand evidence run; the
    default suite and the landing gate keep a few runs of each."""

    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "installer-stress.yml").read_text(encoding="utf-8"))
    trigger = workflow.get("on", workflow.get(True))
    assert set(trigger) == {"workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["stress"]["env"] == {"WG_STRESS": "1"}
    source = (ROOT / "scripts" / "tests" / "test_installer_review_followups.py").read_text(encoding="utf-8")
    assert 'SERIES_RUNS = 50 if STRESS else 5' in source
    assert 'ROLLBACK_BATCHES = 10 if STRESS else 1' in source


def test_the_default_installer_sample_keeps_every_function_and_both_ends() -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("scripts_tests_conftest", ROOT / "scripts" / "tests" / "conftest.py")
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    assert conftest._spread(1, 2) == {0}
    assert conftest._spread(40, 2) == {0, 39}
    assert conftest._spread(3, 3) == {0, 1, 2}
    assert conftest._spread(5, 1) == {4}
    assert conftest.INSTALLER_DEFAULT_CASES >= 2


def test_hosted_macos_runs_one_case_per_installer_function(monkeypatch) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("scripts_tests_conftest", ROOT / "scripts" / "tests" / "conftest.py")
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    monkeypatch.setattr(conftest.sys, "platform", "darwin")
    monkeypatch.setenv("CI", "true")
    assert conftest._installer_cases_per_function() == conftest.INSTALLER_HOSTED_MACOS_CASES == 1
    monkeypatch.setattr(conftest.sys, "platform", "linux")
    assert conftest._installer_cases_per_function() == conftest.INSTALLER_DEFAULT_CASES
    monkeypatch.delenv("CI")
    monkeypatch.setattr(conftest.sys, "platform", "darwin")
    assert conftest._installer_cases_per_function() == conftest.INSTALLER_DEFAULT_CASES


_COLLECTION_PROBE = """
import json, os, pathlib, sys
import pytest

class Probe:
    items = []
    def pytest_collection_finish(self, session):
        for item in session.items:
            if not hasattr(item, "callspec"):
                continue
            skipped = item.get_closest_marker("skip") is not None or any(
                mark.args and mark.args[0] is True for mark in item.iter_markers("skipif"))
            platform = item.callspec.params.get("install")
            self.items.append([item.path.name, item.originalname, item.callspec.id, platform, skipped])

probe = Probe()
code = pytest.main(["--collect-only", "-q", "-p", "no:cacheprovider", *sys.argv[2:]], plugins=[probe])
pathlib.Path(sys.argv[1]).write_text(json.dumps(probe.items))
sys.exit(code)
"""


def _collected(tmp_path: Path, **environment: str) -> dict[tuple[str, str], list[tuple[str, str | None, bool]]]:
    """Every installer case a real collection selects, by test function."""
    output = tmp_path / "collected.json"
    inherited = {key: value for key, value in os.environ.items()
                 if key not in ("CI", "WG_STRESS", "WG_INSTALLER_ALL_CASES") and not key.startswith("PYTEST_")}
    files = ("test_installer_review_followups.py", "test_linux_bundle_install_update.py", "test_dmg_install_update.py")
    result = subprocess.run(
        [sys.executable, "-c", _COLLECTION_PROBE, str(output), *(f"scripts/tests/{name}" for name in files)],
        cwd=ROOT, env={**inherited, **environment}, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    groups: dict[tuple[str, str], list[tuple[str, str | None, bool]]] = {}
    for file, function, case, platform, skipped in json.loads(output.read_text(encoding="utf-8")):
        groups.setdefault((file, function), []).append((case, platform, skipped))
    return groups


@pytest.mark.skipif(sys.platform == "win32", reason="the installer files are POSIX only")
def test_the_installer_sample_spends_no_slot_on_a_case_that_cannot_run(tmp_path: Path) -> None:
    """Impossible platform and parameter pairs leave before sampling, so each
    installer that has a runnable case for a function gets one by default."""

    everything = _collected(tmp_path, WG_INSTALLER_ALL_CASES="1")
    default = _collected(tmp_path)
    hosted = _collected(tmp_path, CI="true")
    assert set(everything) == set(default) == set(hosted)
    # The pairs that used to take a slot and then skip after a full install.
    registration = everything["test_installer_review_followups.py", "test_group_signals_during_resource_registration"]
    assert ("macos-stage_link", "macos", True) in registration
    assert ("linux-stage_link", "linux", False) in registration
    for function, cases in everything.items():
        runnable = {platform for _, platform, skipped in cases if not skipped}
        if not runnable:
            continue
        assert not [case for case in default[function] if case[2]], function
        assert {platform for _, platform, _ in default[function]} == runnable, function
        assert not [case for case in hosted[function] if case[2]], function
        if sys.platform == "darwin":
            assert len(hosted[function]) == 1, function
            if "macos" in runnable:
                assert hosted[function][0][1] == "macos", function
    # The rollback of the desktop files is interrupted in the middle, not only at its ends.
    recovery = default["test_linux_bundle_install_update.py", "test_every_row_recovers_at_every_state_boundary"]
    assert [case for case, _, _ in recovery] == ["before-0-staged", "before-2-displace_intent", "after-1-restored"]
    # A skip in the body is invisible to the sampler: declare it with the mark.
    source = (ROOT / "scripts" / "tests" / "test_installer_review_followups.py").read_text(encoding="utf-8")
    skips = [line.strip() for line in source.splitlines() if line.startswith("    ") and "pytest.skip(" in line]
    assert skips == [
        'pytest.skip("POSIX shell installers", allow_module_level=True)',
        "pytest.skip('requires an account subject to directory write permissions')",
        "pytest.skip('shell unavailable')",
    ]

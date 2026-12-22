from __future__ import annotations

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from scripts import bootstrap


def test_bootstrap_provisions_the_official_engine_whatever_the_retired_setting_says(monkeypatch):
    monkeypatch.setenv("WG2_BEAT_PROVIDER", "hbb")
    monkeypatch.delenv("WG2_SKIP_GPU_PROVISION", raising=False)
    monkeypatch.delenv("WG2_SKIP_BEAT_CPU_PROVISION", raising=False)
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Linux")
    calls = []
    monkeypatch.setattr(bootstrap, "_run", lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0))
    bootstrap._provision_beat_runtime(Path("python"))
    module = "server.solver.beat_runtime.cli"
    assert calls == [["python", "-c", "import beat_engine"],
                     ["python", "-m", module, "--if-gpu"], ["python", "-m", module, "--backend", "cpu"]]


def test_optional_official_engine_absent_skips_setup(tmp_path, monkeypatch):
    monkeypatch.setenv("WG2_BEAT_PROVIDER", "official")
    # Neither opt-out nor the platform may be what keeps the later stages away.
    monkeypatch.delenv("WG2_SKIP_GPU_PROVISION", raising=False)
    monkeypatch.delenv("WG2_SKIP_BEAT_CPU_PROVISION", raising=False)
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Linux")
    calls = []
    monkeypatch.setattr(bootstrap, "_run", lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=1))
    bootstrap._provision_beat_runtime(tmp_path / "python")
    assert calls == [[str(tmp_path / "python"), "-c", "import beat_engine"]]


@pytest.mark.parametrize("skip,remaining", [
    ("WG2_SKIP_GPU_PROVISION", ["--backend", "cpu"]),
    ("WG2_SKIP_BEAT_CPU_PROVISION", ["--if-gpu"]),
])
def test_official_bootstrap_preserves_skip_flags(monkeypatch, skip, remaining):
    monkeypatch.setenv("WG2_BEAT_PROVIDER", "official")
    monkeypatch.delenv("WG2_SKIP_GPU_PROVISION", raising=False)
    monkeypatch.delenv("WG2_SKIP_BEAT_CPU_PROVISION", raising=False)
    monkeypatch.setenv(skip, "1")
    # Linux prepares both runtimes, so only the flag can remove a stage.
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Linux")
    calls = []
    monkeypatch.setattr(bootstrap, "_run", lambda command, **kwargs: calls.append(command) or SimpleNamespace(returncode=0))
    bootstrap._provision_beat_runtime(Path("python"))
    assert calls == [["python", "-c", "import beat_engine"],
                     ["python", "-m", "server.solver.beat_runtime.cli", *remaining]]


def test_official_provision_failure_keeps_bootstrap_nonfatal(monkeypatch, capsys):
    monkeypatch.setenv("WG2_BEAT_PROVIDER", "official")
    monkeypatch.delenv("WG2_SKIP_BEAT_CPU_PROVISION", raising=False)
    monkeypatch.setattr(bootstrap.platform, "system", lambda: "Windows")
    monkeypatch.setattr(bootstrap, "_run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    bootstrap._provision_beat_cpu_runtime(Path("python"))
    assert "WARNING" in capsys.readouterr().out


def test_app_module_is_importable_from_bootstrap_subprocess_cwd(tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    # Force absence even if a developer has the optional engine installed.
    (tmp_path / "beat_engine.py").write_text("raise ImportError('absent fixture engine')\n")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("WG2_BEAT_RUNTIME_DIR", str(tmp_path / "data"))
    root = tmp_path / "runtime"
    command = [sys.executable, "-m", "server.solver.beat_runtime.cli"]
    completed = bootstrap._run([*command, "status", "--backend", "cpu", "--dir", str(root)])
    assert completed.returncode == 0
    assert json.loads(capfd.readouterr().out)["cpu"]["state"] == "package-unusable"
    completed = bootstrap._run([*command, "--backend", "cpu", "--dir", str(root)])
    assert completed.returncode == 1 and "not importable" in capfd.readouterr().err
    assert not root.exists() and not (tmp_path / "data").exists()

"""The host report must show declared-vs-installed, and shout when they differ."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from scripts import check_backends
from server.integration import installed as installed_module
from server.integration import provenance as provenance_module


_PINNED = {"hornlab-metal-bem": "a" * 40, "hornlab-waveguide-mesher": "b" * 40}


def _environment(
    monkeypatch: pytest.MonkeyPatch,
    pinned: dict[str, str],
    installed: dict[str, str | None],
) -> None:
    installed_module.clear_measurement_cache()
    monkeypatch.setattr(
        provenance_module, "_release_identity", lambda: ("9.9.9", dict(pinned))
    )
    monkeypatch.setattr(
        installed_module,
        "measure_installed_commit",
        lambda name: installed.get(name),
    )


@pytest.fixture(autouse=True)
def _clear_cache() -> Iterator[None]:
    installed_module.clear_measurement_cache()
    yield
    installed_module.clear_measurement_cache()


def test_a_matching_environment_lists_every_module_without_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _environment(monkeypatch, _PINNED, dict(_PINNED))

    assert check_backends.report_dependency_drift() == []

    printed = capsys.readouterr().out
    assert "Pinned dependencies:" in printed
    for name in _PINNED:
        assert name in printed
    assert "matches" in printed
    assert "WARNING" not in printed
    assert "DRIFTED" not in printed
    printed.encode("ascii")  # any Windows console code page can show it


def test_a_drifted_module_is_named_and_visibly_abnormal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _environment(
        monkeypatch,
        _PINNED,
        {"hornlab-metal-bem": "a" * 40, "hornlab-waveguide-mesher": "9" * 40},
    )

    assert check_backends.report_dependency_drift() == ["hornlab-waveguide-mesher"]

    printed = capsys.readouterr().out
    assert "DRIFTED" in printed
    assert "WARNING" in printed
    assert "hornlab-waveguide-mesher" in printed
    assert "requirements-pins.txt" in printed
    printed.encode("ascii")


def test_an_unmeasurable_module_is_reported_rather_than_assumed_correct(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _environment(monkeypatch, _PINNED, {"hornlab-metal-bem": "a" * 40})

    assert check_backends.report_dependency_drift() == ["hornlab-waveguide-mesher"]

    printed = capsys.readouterr().out
    assert "NOT MEASURED" in printed
    assert "WARNING" in printed
    printed.encode("ascii")


def _probes(
    monkeypatch: pytest.MonkeyPatch, *, metal: bool = False, beat: bool = False, bempp: bool = False
) -> list[str]:
    """Replace the capability probes with fixed answers; return the calls made."""
    from server.solver import beat as beat_module, bempp as bempp_module, metal as metal_module, official_beat

    calls: list[str] = []

    def status(name: str, available: bool) -> dict[str, object]:
        calls.append(name)
        return {"available": available, "reason": f"{name} test reason"}

    def statuses() -> dict[str, dict[str, object]]:
        calls.append("official")
        return {backend: {"available": beat and backend == "cpu", "reason": f"official {backend}"}
                for backend in beat_module.BEAT_BACKENDS}

    monkeypatch.setattr(metal_module, "metal_status", lambda: status("metal", metal))
    monkeypatch.setattr(bempp_module, "bempp_status", lambda: status("bempp", bempp))
    monkeypatch.setattr(bempp_module, "_missing_windows_runtime_dlls", lambda: ())
    monkeypatch.setattr(official_beat, "production_statuses", statuses)
    return calls


@pytest.mark.parametrize("available,code", [(True, 0), (False, 1)])
def test_drift_does_not_change_the_can_this_host_solve_exit_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], available: bool, code: int
) -> None:
    # ``main`` exits non-zero for exactly one claim: no backend can run here.
    # Drift is a different, weaker statement and must not be smuggled into it.
    _environment(monkeypatch, _PINNED, {**_PINNED, "hornlab-waveguide-mesher": "9" * 40})
    _probes(monkeypatch, beat=available)

    assert check_backends.main() == code

    printed = capsys.readouterr().out
    assert "WARNING" in printed and "DRIFTED" in printed
    assert ("no solve backend can run on this host" in printed) is not available


def test_the_backend_gate_probes_official_beat_whatever_the_retired_setting_says(monkeypatch, capsys):
    from server.solver import beat

    monkeypatch.setenv("WG2_BEAT_PROVIDER", "hbb")
    monkeypatch.setattr(check_backends, "report_dependency_drift", lambda: [])
    calls = _probes(monkeypatch, beat=True)

    assert check_backends.main() == 0
    assert calls == ["metal", "official", "bempp"]
    printed = capsys.readouterr().out
    for backend in beat.BEAT_BACKENDS:
        label = beat.BEAT_BACKEND_LABELS.get(backend, f"BEAT ({backend})")
        state = "ready" if backend == "cpu" else "not available"
        assert printed.count(f"  {label}: {state}\n    official {backend}\n") == 1


@pytest.mark.parametrize("only", ("metal", "beat", "bempp"))
def test_one_available_backend_is_enough(monkeypatch, only: str) -> None:
    monkeypatch.setattr(check_backends, "report_dependency_drift", lambda: [])
    _probes(monkeypatch, **{only: True})
    assert check_backends.main() == 0

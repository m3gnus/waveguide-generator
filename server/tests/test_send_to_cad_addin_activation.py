"""Send to CAD brings a WGLink that cannot pick it up to the shipped add-in.

Field report (2026-12): every Send ended in "WGLink in Fusion cannot take this
model. Restart Fusion to update WGLink", whether Fusion was open or closed.
The add-ins WG 0.3.5 and 0.3.6 shipped report delivery version 3 but, with
automatic coordination off (their default), cannot pick up a Send. WG only
replaces an add-in for a CAD Link user, and a Send never counted as use, so an
add-in WG did not install stayed for good and restarting Fusion could not help.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.cadlink import usage
from server.cadlink.fusion import addin_update
from server.exports import api
from test_cad_fusion_outcomes import _ipc
from test_send_to_cad_pickup import _report


def _fusion(monkeypatch, state: str) -> None:
    from server.cadlink.fusion import fusion_status

    monkeypatch.setattr(fusion_status, "fusion_process_state", lambda **_: state)


def _notice(monkeypatch, tmp_path, verdict, detail=""):
    """The notice after an activation pass that decided ``verdict``."""

    monkeypatch.setattr(addin_update, "last_refresh", lambda: {"verdict": verdict, "detail": detail})
    return api._handoff_waiting_notice(tmp_path)


def test_a_send_counts_as_cad_link_use_and_runs_one_activation_pass(monkeypatch, tmp_path):
    passes = []
    monkeypatch.setattr(
        addin_update, "refresh_and_log",
        lambda data_dir=None: passes.append(data_dir) or ("replaced", "replaced it"),
    )
    assert usage.cadlink_in_use(data_dir=tmp_path, owned_addin=False) is False

    assert api._activate_wglink_for_send(tmp_path) == ("replaced", "replaced it")
    assert usage.read_usage(tmp_path)["reason"] == "send-to-cad"
    assert usage.cadlink_in_use(data_dir=tmp_path, owned_addin=False) is True
    assert passes == [tmp_path]


def test_a_send_keeps_the_first_recorded_reason(monkeypatch, tmp_path):
    monkeypatch.setattr(addin_update, "refresh_and_log", lambda data_dir=None: ("current", ""))
    usage.record_usage(tmp_path, "setup-task")
    api._activate_wglink_for_send(tmp_path)
    assert usage.read_usage(tmp_path)["reason"] == "setup-task"


def test_a_failed_activation_never_fails_the_send(monkeypatch, tmp_path):
    def broken(data_dir=None):
        raise OSError("AddIns is unreadable")

    monkeypatch.setattr(addin_update, "refresh_and_log", broken)
    assert api._activate_wglink_for_send(tmp_path) is None


def test_the_pass_reaches_a_hand_installed_addin_only_after_a_send(tmp_path):
    """The real activation pass, on a WGLink with no marker and Fusion closed."""

    addins = tmp_path / "AddIns"
    (addins / "WGLink").mkdir(parents=True)
    (addins / "WGLink" / "WGLink.py").write_text("# copied in by hand\n")
    data = tmp_path / "data"
    data.mkdir()

    def run():
        return addin_update.activate_wglink(
            addins_dir=addins, data_dir=data,
            fusion_running=lambda: False, confirmed=lambda: (True, ""),
        )

    assert run().verdict == "not-in-use"
    usage.record_usage(data, "send-to-cad")
    # Past the use gate: a source tree ships no package, so it stops there;
    # an installed bundle replaces the copy from the package it ships.
    assert run().verdict in {"replaced", "unavailable"}


def test_an_addin_without_pickup_gets_a_remedy_that_matches_the_activation(monkeypatch, tmp_path):
    _report(tmp_path, pickup=False)
    _fusion(monkeypatch, "running")
    assert _notice(monkeypatch, tmp_path, "pending", "") == addin_update.PICKUP_PENDING_MESSAGE
    assert _notice(monkeypatch, tmp_path, "awaiting-startup", "") == addin_update.PICKUP_PENDING_MESSAGE
    assert _notice(monkeypatch, tmp_path, "updated", "") == addin_update.PICKUP_RESTART_MESSAGE
    assert _notice(monkeypatch, tmp_path, "current", "") == addin_update.PICKUP_RESTART_MESSAGE
    external = _notice(
        monkeypatch, tmp_path, "external",
        "C:\\AddIns\\WGLink is managed by another Waveguide Generator at C:\\Old; left alone",
    )
    assert "another Waveguide Generator installation owns it (" in external
    assert "Update WGLink from that installation" in external
    assert "CAD Link panel" not in external
    disabled = _notice(monkeypatch, tmp_path, "disabled", "WG2_WGLINK_REFRESH=0")
    assert "automatic WGLink updates are turned off" in disabled
    assert "CAD Link panel" not in disabled
    failed = _notice(monkeypatch, tmp_path, "failed", "AddIns is unreadable")
    assert "WG could not update it (AddIns is unreadable)" in failed
    assert "CAD Link panel" in failed
    assert _notice(monkeypatch, tmp_path, "", "") == addin_update.PICKUP_PENDING_MESSAGE
    assert "Quit and reopen WG" in _notice(monkeypatch, tmp_path, "superseded", "x")
    for verdict in ("external", "disabled", "failed", "unsupported", "not-detected", "superseded"):
        assert "Restart Fusion to update WGLink" not in _notice(monkeypatch, tmp_path, verdict, "x")


def test_the_pending_remedy_sends_again_with_fusion_closed(monkeypatch, tmp_path):
    """Nothing retries a verdict a Send left, so the remedy is the Send itself:
    with Fusion closed it runs the pass and starts Fusion with the new add-in."""

    _report(tmp_path, pickup=False)
    _fusion(monkeypatch, "running")
    remedy = _notice(monkeypatch, tmp_path, "pending", "")
    assert "Close Fusion, then send the model again from WG" in remedy
    assert "open Fusion and send" not in remedy


def test_a_waiting_operation_names_the_same_remedy_as_the_send(monkeypatch, tmp_path):
    from server.cadlink import api as cadlink_api

    _report(tmp_path, pickup=False)
    _fusion(monkeypatch, "running")
    monkeypatch.setattr(addin_update, "last_refresh", lambda: {"verdict": "pending", "detail": ""})
    monkeypatch.setattr(cadlink_api, "operation_summary", lambda row, store=None: {"fusionDelivery": "waiting"})
    summary = cadlink_api._fusion_delivery_summary({}, tmp_path)
    assert summary["message"] == addin_update.PICKUP_PENDING_MESSAGE == api._handoff_waiting_notice(tmp_path)

    _report(tmp_path, pickup=True)
    summary = cadlink_api._fusion_delivery_summary({}, tmp_path)
    assert summary["message"].startswith("Waiting for Fusion to receive this request.")


def test_a_closed_fusion_that_now_starts_the_shipped_addin_needs_no_notice(monkeypatch, tmp_path):
    _report(tmp_path, pickup=False, age=3600)
    _fusion(monkeypatch, "closed")
    assert _notice(monkeypatch, tmp_path, "replaced", "") is None
    assert _notice(monkeypatch, tmp_path, "current", "") is None
    # Closed, but WG could not change it: the next start loads the old one again.
    assert _notice(monkeypatch, tmp_path, "failed", "the install lock is held") is not None


@pytest.mark.parametrize("pickup", [True, False])
def test_an_addin_that_picks_up_or_coordinates_gets_no_notice(monkeypatch, tmp_path, pickup):
    report = _report(tmp_path, pickup=pickup)
    _fusion(monkeypatch, "running")
    if not pickup:
        # Automatic coordination on: an older add-in still reads the inbox.
        report["diagnostics"]["activation"]["automaticCoordination"] = True
        (_ipc(tmp_path) / ".fusion-status.json").write_text(json.dumps(report))
    assert _notice(monkeypatch, tmp_path, "pending", "") is None


def test_the_route_activates_before_it_raises_fusion(monkeypatch, tmp_path):
    calls = []

    @contextmanager
    def operation(request, stages):
        yield SimpleNamespace(attach=lambda response: None, check=lambda: None,
                              progress=lambda *_: None, begin_commit=lambda *_: None)

    monkeypatch.setattr(api, "request_operation", operation)
    monkeypatch.setattr(api, "export_wglink_sync", lambda *a, **k: {"bundlePath": "b"})
    monkeypatch.setattr(api, "_activate_wglink_for_send",
                        lambda data_dir: calls.append("activate") or ("updated", ""))
    monkeypatch.setattr(api, "_handoff_waiting_notice",
                        lambda data_dir: calls.append("notice") or None)
    monkeypatch.setattr(api, "focus_cad", lambda: calls.append("focus") or "launched")
    state = SimpleNamespace(
        data_dir=tmp_path, cadlink_store=None,
        cad_workspace=SimpleNamespace(selected_path=lambda: Path(tmp_path)),
    )
    payload = SimpleNamespace(
        expected_fusion_instance_id=None, expected_fusion_document_id=None,
        expected_fusion_return_state_hash=None,
    )
    result = asyncio.run(api.export_wglink(
        payload, SimpleNamespace(app=SimpleNamespace(state=state)), "key", None,
    ))
    assert calls == ["activate", "notice", "focus"]
    assert result["cadLaunch"] == "launched"

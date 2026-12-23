"""A return reaches a solve only whole, under its own decision, and in its turn."""

from __future__ import annotations

import errno
from pathlib import Path
import shutil
import time

import pytest

from server.cadlink.intake import ingest
from server.cadlink.interpretation import domain_decision as dd
from server.cadlink.joblane.failure_codes import return_failure_code
from server.cadlink.joblane.job_shims import sweep_pending_solves
from server.cadlink.joblane.preparation import RETAIN_TRANSIENT, RETAINED, _retain
from server.jobs.runtime.imported_refusals import _imported_request_refusal

from cad_backends import JobsHarness
from test_cad_preparation import _accept, _received
from test_cadlink_domain_automatic import HORN_THROAT, _bundle, _horn, _ingest
from test_cadlink_domain_decision import _job_request, _solve_verdicts_quiet


@pytest.fixture
def h(tmp_path: Path):
    harness = JobsHarness(tmp_path)
    harness.runtime._ensure_prep_lane = lambda: None  # Admission only: nothing is prepared.
    try:
        yield harness
    finally:
        harness.close()


def _fill_the_disk_during_the_step(monkeypatch) -> list[str]:
    """The disk fills with half of the STEP written; the other members still fit."""

    real, torn = ingest._copy_member, []

    def copy(source: str, destination: str) -> None:
        if not source.endswith(".step"):
            return real(source, destination)
        content = Path(source).read_bytes()
        Path(destination).write_bytes(content[: len(content) // 2])
        torn.append(destination)
        raise OSError(errno.ENOSPC, "No space left on device", destination)

    monkeypatch.setattr(ingest, "_copy_member", copy)
    return torn


def test_a_return_cut_short_by_a_full_disk_is_kept_only_once_it_is_whole(h, monkeypatch) -> None:
    _, manifest = _received(h)
    bundles = h.data_dir / "imports" / "bundles"
    with monkeypatch.context() as full:
        torn = _fill_the_disk_during_the_step(full)
        outcome, code = _retain(h.store, h.data_dir, h.workspace, "cmd-1")
    assert torn
    assert outcome == RETAIN_TRANSIENT  # Not acknowledged: the delivery waits for another pass.
    assert code == "disk_full"  # The reason shown is the one the user can act on.
    assert list(bundles.iterdir()) == []
    assert h.row()["snapshot_json"] is None
    assert h.jobs_store.latest_cad_job("cmd-1") is None

    # Room again: the same operation is retained and admitted once.
    assert _retain(h.store, h.data_dir, h.workspace, "cmd-1") == (RETAINED, None)
    kept = ingest.retained_snapshot_path(h.data_dir, manifest)
    assert list(bundles.iterdir()) == [kept]
    assert ingest.read_snapshot(kept, retained=True).manifest_sha256 == manifest
    assert h._loop.run(sweep_pending_solves(h.context())) == 1
    assert h._loop.run(sweep_pending_solves(h.context())) == 0


def test_a_decision_from_another_return_authorizes_no_solve(tmp_path: Path) -> None:
    record = _ingest(_bundle(tmp_path, "horn", _horn, HORN_THROAT), tmp_path / "data")
    assert dd.decision_problem(record) is None
    assert _imported_request_refusal(_job_request(record), record) is None

    # Its sealed decision and its mesh are untouched; only the return they are filed under differs.
    moved = {**record, "manifest_sha256": "sha256:" + "0" * 64}
    assert dd.decision_problem(moved) == "its domain decision is about another snapshot"
    refusal = _imported_request_refusal(_job_request(moved), moved)
    assert refusal is not None and refusal[0] == dd.MISMATCH_CODE
    assert _solve_verdicts_quiet(moved) == dd.MISMATCH_CODE


def test_a_solve_behind_a_full_page_of_waiting_ones_is_still_admitted(h) -> None:
    bundle, manifest = _received(h, "waiting-0")
    waiting = ["waiting-0", *(f"waiting-{index}" for index in range(1, 100))]
    for operation_id in waiting[1:]:
        _accept(h.store, operation_id, bundle, manifest)
    _accept(h.store, "ready", bundle, manifest)
    # Each failed a moment ago and is not due for another try during this test.
    h.runtime._cad_admission_retries = {name: (1, time.monotonic() + 3600) for name in waiting}

    assert h._loop.run(sweep_pending_solves(h.context())) == 1
    assert h.jobs_store.latest_cad_job("ready")["status"] == "preparing"
    assert [name for name in waiting if h.jobs_store.latest_cad_job(name) is not None] == []
    assert h._loop.run(sweep_pending_solves(h.context())) == 0


@pytest.mark.parametrize("text, code", [
    (str(OSError(errno.ENOSPC, "No space left on device", "copy")), "disk_full"),
    ("[WinError 112] There is not enough space on the disk: 'copy'", "disk_full"),
    (str(PermissionError(errno.EACCES, "Permission denied", "copy")), "return_unavailable"),
])
def test_a_failed_folder_copy_is_classified_by_the_file_errors_it_collected(text, code) -> None:
    assert return_failure_code(shutil.Error([("other", "copy", "[Errno 5] Input/output error"), ("source", "copy", text)])) == code

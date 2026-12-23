"""The CAD Link project surface: one folder per project, its captured models.

These routes are what turns a pile of runs into "this project, in order, and
the Fusion model each stretch of it came from". The contract they have to keep
is that a project's runs and its captured CAD documents always name the same
folder -- the two used to be derived independently and could disagree.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from server.app import create_app
from server.cadlink.store import CadLinkStore
from server.cadlink.api import (
    ArchiveRunDocumentRequest,
    archive_run_document,
    download_project_document,
    list_project_documents,
)
from server.workspace.archive import archive_cad_document
from server.tests.cad_document_fixtures import identify_document
from server.tests._symlinks import requires_symlinks


@pytest.fixture(autouse=True)
def temporary_documents_in_test_directory(tmp_path: Path, monkeypatch) -> None:
    from server.cadlink import api

    monkeypatch.setattr(api, "temporary_directory_root", lambda: str(tmp_path))


def response_bytes(response) -> bytes:
    async def read():
        return b"".join([chunk async for chunk in response.body_iterator])

    return asyncio.run(read())


def project(app, *, filename: str = "Tritonia.cfg") -> tuple[str, str]:
    """Register one design and return its (design_id, lineage_id)."""

    saved = app.state.cadlink_store.save(
        requested=None,
        design_hash="sha256:" + hashlib.sha256(filename.encode()).hexdigest(),
        filename=filename,
        snapshot_builder=lambda identity: f"CadLink = {{\nDesignId = {identity.design_id}\n}}\n",
        saved_at="2026-08-20T12:00:00Z",
    )
    return saved["identity"].design_id, saved["identity"].lineage_id


def capture(app, runs: Path, tmp_path: Path, stem: str, digest: str, *, at: str) -> None:
    bundle = tmp_path / "wgreturn" / f"{digest}.wgreturn"
    bundle.mkdir(parents=True, exist_ok=True)
    (bundle / "document.f3d").write_bytes(f"model-{digest}".encode())
    relative = archive_cad_document(
        bundle,
        {
            "ingest_id": f"wgi_{digest}",
            "return_id": f"wgr_{digest}",
            "created_at": at,
            "document": {
                "name": "Tritonia",
                "native_id": None,
                "return_state_hash": f"sha256:{digest}",
                "file": "document.f3d",
            },
        },
        runs,
        stem,
    )

    projects = app.state.cadlink_store.list_designs()
    lineage = projects[0]["lineage_id"] if projects else app.state.cadlink_store.list_cad_document_projects()[0]["lineage_id"]
    identify_document(app, runs / stem / relative, lineage, f"sha256:{digest}")


def app_with_runs(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "data")
    runs = tmp_path / "runs"
    runs.mkdir()
    app.state.workspace.select(runs)
    return app, runs


def test_a_project_lists_only_its_newest_captured_model(tmp_path: Path) -> None:
    """The project-level cad/ folder keeps only the newest model state.

    Capturing a second return state prunes the first, so the listing (which
    reads that folder directly) reports one item, not one per return.
    """

    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    capture(app, runs, tmp_path, "Tritonia", "bbb", at="2026-08-21T09:00:00Z")

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert listing["archiveStem"] == "Tritonia"
    assert [item["returnStateHash"] for item in listing["items"]] == ["sha256:bbb"]
    assert listing["items"][0]["filename"] == "Tritonia_260821-0900_bbb.f3d"
    assert listing["items"][0]["bytes"] == len(b"model-bbb")


def test_a_model_whose_file_was_removed_is_still_listed_as_unavailable(
    tmp_path: Path,
) -> None:
    """The record must not vanish with the file.

    A run in the history still came from that model. Dropping the row would
    silently reattribute those runs to whichever model is listed next.
    """

    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    (runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.f3d").unlink()

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert listing["items"] == [
        {
            "returnStateHash": "sha256:aaa",
            "documentName": "Tritonia",
            "ingestId": json.loads((runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.json").read_text())["ingestId"],
            "returnId": "wgr_aaa",
            "capturedAt": "2026-08-20T09:00:00Z",
            "filename": None,
            "bytes": None,
        }
    ]


def test_downloading_a_model_hands_back_the_archived_file(tmp_path: Path) -> None:
    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")

    response = asyncio.run(
        download_project_document(lineage_id, "sha256:aaa", SimpleNamespace(app=app))
    )

    assert response_bytes(response) == b"model-aaa"
    assert "Tritonia_260820-0900_aaa.f3d" in response.headers["content-disposition"]


def test_downloading_a_model_that_was_never_captured_says_why(tmp_path: Path) -> None:
    app, _runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            download_project_document(lineage_id, "sha256:never", SimpleNamespace(app=app))
        )

    assert refused.value.status_code == 404
    assert "may not have been captured" in str(refused.value.detail)


def test_a_malformed_return_state_hash_is_refused_before_touching_disk(
    tmp_path: Path,
) -> None:
    app, _runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)

    for malformed in ("../../etc/passwd", "sha256:aaa/../../x", "a" * 200):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(
                download_project_document(lineage_id, malformed, SimpleNamespace(app=app))
            )
        assert refused.value.status_code == 422


def test_an_unknown_project_is_not_found(tmp_path: Path) -> None:
    app, _runs = app_with_runs(tmp_path)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(list_project_documents("wgl_nope", SimpleNamespace(app=app)))

    assert refused.value.status_code == 404


def test_an_older_project_is_found_beyond_the_recent_design_head_cap(
    tmp_path: Path,
) -> None:
    app, _runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app, filename="Older Project.cfg")
    store = app.state.cadlink_store
    start = datetime(2026, 8, 21, tzinfo=timezone.utc)
    for index in range(500):
        saved_at = (start + timedelta(seconds=index)).isoformat().replace("+00:00", "Z")
        store.save(
            requested=None,
            design_hash="sha256:" + hashlib.sha256(f"newer-{index}".encode()).hexdigest(),
            filename=f"newer-{index}.cfg",
            snapshot_builder=lambda identity: f"DesignId={identity.design_id}",
            saved_at=saved_at,
        )
    assert lineage_id not in {
        str(row["lineage_id"]) for row in store.list_designs(limit=500)
    }

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert listing["archiveStem"] == "Older Project"
    assert listing["items"] == []


def test_run_and_project_modes_both_pin_the_shared_version(tmp_path: Path) -> None:
    app, runs = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    app.state.jobs_runtime.store.initialize()
    app.state.jobs_runtime.store.create_job({
        "id": "run-14", "status": "complete", "created_at": "now", "updated_at": "now",
        "queued_at": "now", "config_json": {"geometry": {"type": "imported"}}, "config_summary_json": {},
        "task_metadata": {"archive": {"key": "lineage:test", "folder": "Tritonia", "run": "14_Tritonia"},
                          "imported_geometry": {"anchor_lineage_id": lineage, "document": {"return_state_hash": "sha256:aaa"}}},
    })
    request = ArchiveRunDocumentRequest(jobId="run-14")

    app.state.cad_workspace.set_capture_mode("project")
    first = asyncio.run(archive_run_document(request, SimpleNamespace(app=app)))
    app.state.cad_workspace.set_capture_mode("run")
    again = asyncio.run(archive_run_document(request, SimpleNamespace(app=app)))
    assert first == again == {"placed": True, "relativePath": "cad/Tritonia_260820-0900_aaa.pinned.f3d", "modelFile": "cad/Tritonia_260820-0900_aaa.pinned.f3d"}
    assert not (runs / "Tritonia" / "14_Tritonia").exists()
    assert len(list((runs / "Tritonia").rglob("*.f3d"))) == 1
    assert (runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.pinned.cad.json").is_file()


def test_a_client_cannot_name_the_archive_folder() -> None:
    """The run owns where it is archived; only its id is accepted."""

    with pytest.raises(ValidationError) as refused:
        ArchiveRunDocumentRequest.model_validate({"jobId": "run-14", "subdirectory": "Tritonia/14"})
    assert [(error["type"], error["loc"]) for error in refused.value.errors()] == [
        ("extra_forbidden", ("subdirectory",))
    ]


def test_the_capture_and_the_run_agree_on_one_folder_after_a_rename(
    tmp_path: Path,
) -> None:
    """The whole point of freezing the archive stem.

    Filing used to derive the folder from the CAD document name while the run
    archive derived it from the job's own label, so renaming a run stranded its
    Fusion model in a folder the run never appeared in.
    """

    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    store = app.state.cadlink_store

    claimed = store.claim_archive_stem(lineage_id, preferred="Tritonia")
    assert claimed == "Tritonia"
    # A later return from a document that has since been renamed must not open
    # a second folder: the first claim is the project's folder for good.
    assert store.claim_archive_stem(lineage_id, preferred="Tritonia rev B") == "Tritonia"

    capture(app, runs, tmp_path, claimed, "aaa", at="2026-08-20T09:00:00Z")
    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert listing["archiveStem"] == "Tritonia"
    assert [item["returnStateHash"] for item in listing["items"]] == ["sha256:aaa"]


def test_a_lineage_with_no_recorded_name_falls_back_to_the_design_file(
    tmp_path: Path,
) -> None:
    app, _runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app, filename="Big Horn.cfg")

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert listing["archiveStem"] == "Big Horn"
    assert listing["items"] == []
    # Listing must not claim a name: only an actual filing decides the folder.
    assert (app.state.cadlink_store.get_lineage_cad_names(lineage_id) or {}).get(
        "archive_stem"
    ) in (None, "")


def test_the_project_folder_is_revealed_only_once_it_exists(tmp_path: Path) -> None:
    from server.cadlink.api import reveal_project_folder

    app, _runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)

    with pytest.raises(HTTPException) as refused:
        asyncio.run(reveal_project_folder(lineage_id, SimpleNamespace(app=app)))

    assert refused.value.status_code == 404
    assert "Solve a run" in str(refused.value.detail)


def test_a_sidecar_that_cannot_be_read_is_skipped_not_fatal(tmp_path: Path) -> None:
    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    (runs / "Tritonia" / "cad" / "broken.json").write_text("{not json", encoding="utf-8")

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert [item["returnStateHash"] for item in listing["items"]] == ["sha256:aaa"]


def test_listing_reports_the_folder_it_read(tmp_path: Path) -> None:
    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)

    listing = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))

    assert json.loads(json.dumps(listing["folder"])) == str(
        (runs / "Tritonia").resolve()
    )


def test_a_document_authored_in_cad_becomes_a_project_of_its_own(
    tmp_path: Path,
) -> None:
    """Geometry authored in CAD used to belong to no project at all.

    Its runs carried no lineage, so they dropped out of the very history they
    were listed above, and the panel named itself after whatever document
    Fusion had open instead of after the project it was actually on.
    """

    app, _runs = app_with_runs(tmp_path)
    store = app.state.cadlink_store
    urn = "urn:adsk.wipprod:dm.lineage:Jur0DxWKR12JPVdr3BLhEQ"

    lineage_id = store.claim_cad_document_lineage(urn, "260627 - BoxHorn v10")
    assert lineage_id
    # The urn is the identity, so a second return from the same document is the
    # same project rather than a second one.
    assert store.claim_cad_document_lineage(urn, "260627 - BoxHorn v11") == lineage_id
    # The stem is the server-normalised ASCII folder key, not the document name:
    # two documents whose names differ only in punctuation would otherwise share
    # one folder. The readable name lives in document_name.
    assert store.claim_archive_stem(lineage_id, preferred="260627 - BoxHorn v10") == (
        "260627_-_BoxHorn_v10"
    )

    # A rename moves the label but never the folder: the captured .f3d already
    # lives there.
    assert store.claim_cad_document_lineage(urn, "BoxHorn final") == lineage_id
    names = store.get_lineage_cad_names(lineage_id) or {}
    assert names["document_name"] == "BoxHorn final"
    assert names["archive_stem"] == "260627_-_BoxHorn_v10"


def test_a_cad_only_project_is_listed_and_its_folder_resolves(tmp_path: Path) -> None:
    from server.cadlink.api import list_designs

    app, runs = app_with_runs(tmp_path)
    store = app.state.cadlink_store
    lineage_id = store.claim_cad_document_lineage(
        "urn:adsk.wipprod:dm.lineage:cad-only", "BoxHorn"
    )
    store.claim_archive_stem(lineage_id, preferred="BoxHorn")

    listing = asyncio.run(list_designs(SimpleNamespace(app=app)))
    entry = next(
        item for item in listing["items"] if item["lineageId"] == lineage_id
    )
    assert entry["designId"] is None
    assert entry["documentName"] == "BoxHorn"
    assert entry["archiveStem"] == "BoxHorn"

    # It has no design row, so the folder used to 404 rather than resolve.
    capture(app, runs, tmp_path, "BoxHorn", "ccc", at="2026-08-23T09:00:00Z")
    documents = asyncio.run(list_project_documents(lineage_id, SimpleNamespace(app=app)))
    assert documents["archiveStem"] == "BoxHorn"
    assert [item["returnStateHash"] for item in documents["items"]] == ["sha256:ccc"]


def test_a_design_project_reports_what_cad_calls_it(tmp_path: Path) -> None:
    from server.cadlink.api import list_designs

    app, _runs = app_with_runs(tmp_path)
    store = app.state.cadlink_store
    _design_id, lineage_id = project(app)
    store.record_cad_document(lineage_id, "urn:adsk.wipprod:dm.lineage:wg", "Tritonia M")

    listing = asyncio.run(list_designs(SimpleNamespace(app=app)))
    entry = next(item for item in listing["items"] if item["lineageId"] == lineage_id)
    assert entry["documentName"] == "Tritonia M"

    # First writer wins on the document: a second lineage cannot steal it.
    _other_design_id, other_lineage = project(app, filename="Other.cfg")
    store.record_cad_document(
        other_lineage, "urn:adsk.wipprod:dm.lineage:wg", "Tritonia M"
    )
    assert (store.get_lineage_cad_names(other_lineage) or {}).get(
        "document_native_id"
    ) in (None, "")


def test_ingestion_gives_a_cad_authored_return_a_project(tmp_path: Path) -> None:
    from server.cadlink.intake.ingest import _resolve_project

    store = CadLinkStore(tmp_path / "cadlink.db")
    urn = "urn:adsk.wipprod:dm.lineage:party"

    resolved = _resolve_project(store, None, urn, "260627 - BoxHorn v10")

    assert resolved is not None
    assert resolved["design_id"] is None
    assert resolved["document_name"] == "260627 - BoxHorn v10"
    assert resolved["archive_stem"] == "260627_-_BoxHorn_v10"
    # The same document is the same project on every later return.
    again = _resolve_project(store, None, urn, "260627 - BoxHorn v10")
    assert again is not None
    assert again["lineage_id"] == resolved["lineage_id"]


def test_a_return_with_no_document_identity_claims_nothing(tmp_path: Path) -> None:
    from server.cadlink.intake.ingest import _resolve_project

    store = CadLinkStore(tmp_path / "cadlink.db")

    assert _resolve_project(store, None, None, "Untitled") is None
    assert store.list_cad_document_projects() == []


def test_a_cad_authored_run_joins_the_project_its_document_owns(
    tmp_path: Path,
) -> None:
    from server.jobs.runtime.cad_lane import _cad_authored_project

    store = CadLinkStore(tmp_path / "cadlink.db")
    urn = "urn:adsk.wipprod:dm.lineage:party"
    lineage_id = store.claim_cad_document_lineage(urn, "BoxHorn")
    store.claim_archive_stem(lineage_id, preferred="BoxHorn")

    record = {
        "project": {"lineage_id": lineage_id, "archive_stem": "BoxHorn"},
        "document": {"native_id": urn, "name": "BoxHorn"},
    }
    assert asyncio.run(_cad_authored_project(store, record)) == (lineage_id, "BoxHorn")

    # A return ingested before projects existed carries no project block, but
    # the claim is keyed on the document, so the document still finds it.
    legacy = {"document": {"native_id": urn, "name": "BoxHorn"}}
    assert asyncio.run(_cad_authored_project(store, legacy)) == (lineage_id, "BoxHorn")

    # A document nothing has claimed still belongs to no project.
    unknown = {"document": {"native_id": "urn:adsk:unknown", "name": "Other"}}
    assert asyncio.run(_cad_authored_project(store, unknown)) == (None, None)


def legacy_capture(app, runs: Path, stem: str, digest: str, *, content: bytes) -> None:
    """Write a document exactly as the pre-friendly-name archiver did.

    Real legacy files predate this test suite's ``capture`` helper, so this
    reproduces the old ``sha256_<digest>.f3d`` naming directly rather than
    going through ``archive_cad_document``, which now only ever writes the
    new friendly name.
    """

    directory = runs / stem / "cad"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"sha256_{digest}.f3d").write_bytes(content)
    (directory / f"sha256_{digest}.json").write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "documentName": "Tritonia",
                "nativeId": None,
                "returnStateHash": f"sha256:{digest}",
                "ingestId": f"wgi_{digest}",
                "returnId": f"wgr_{digest}",
                "capturedAt": "2026-08-19T09:00:00Z",
            }
        ),
        encoding="utf-8",
    )

    lineage = app.state.cadlink_store.list_designs()[0]["lineage_id"]
    identify_document(app, directory / f"sha256_{digest}.f3d", lineage, f"sha256:{digest}")


def test_downloading_a_legacy_named_model_serves_its_own_filename(tmp_path: Path) -> None:
    """A document captured before the friendly-name change stays readable.

    ``sha256_<digest>.f3d`` is not renamed on disk, and the download route
    must still hand back that exact name -- not a name recomputed to look
    like the new convention.
    """

    app, runs = app_with_runs(tmp_path)
    _design_id, lineage_id = project(app)
    legacy_capture(app, runs, "Tritonia", "aaa", content=b"legacy-model-aaa")

    response = asyncio.run(
        download_project_document(lineage_id, "sha256:aaa", SimpleNamespace(app=app))
    )

    assert response_bytes(response) == b"legacy-model-aaa"
    assert "sha256_aaa.f3d" in response.headers["content-disposition"]


def test_a_second_capture_of_a_legacy_document_is_a_no_op(tmp_path: Path) -> None:
    """Re-archiving a return already filed under the legacy name writes nothing new."""

    app, runs = app_with_runs(tmp_path)
    project(app)
    legacy_capture(app, runs, "Tritonia", "aaa", content=b"legacy-model-aaa")

    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")

    assert sorted(path.name for path in (runs / "Tritonia" / "cad").iterdir()) == [
        "sha256_aaa.f3d",
        "sha256_aaa.json",
    ]


def older_run_document(tmp_path: Path):
    import shutil

    app, runs = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    relative = "68_cad-import/68_cad-import.f3d"
    old = runs / "Tritonia" / relative
    old.parent.mkdir()
    source = runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.f3d"
    shutil.copy2(source, old)
    shutil.copy2(source.with_suffix(".json"), old.with_suffix(".cad.json"))
    capture(app, runs, tmp_path, "Tritonia", "bbb", at="2026-08-21T09:00:00Z")
    document = runs / "Tritonia" / relative
    document.with_suffix(".csv").write_text("frequency,spl\n100,90\n")
    identify_document(app, document, lineage, "sha256:aaa")
    return app, lineage, document


def test_pruned_model_is_listed_and_downloaded_from_its_run_copy(tmp_path: Path) -> None:
    app, lineage, document = older_run_document(tmp_path)
    request = SimpleNamespace(app=app)
    listing = asyncio.run(list_project_documents(lineage, request))
    assert [item["returnStateHash"] for item in listing["items"]] == ["sha256:bbb", "sha256:aaa"]
    assert listing["items"][1]["filename"] == document.name
    response = asyncio.run(download_project_document(lineage, "sha256:aaa", request))
    assert response_bytes(response) == b"model-aaa"
    assert document.read_bytes() == b"model-aaa"


@pytest.mark.parametrize("damage", [
    "wrong-hash", "no-sidecar", "bad-sidecar",
    *(pytest.param(link, marks=requires_symlinks) for link in ("linked-file", "linked-sidecar", "linked-folder")),
])
def test_run_lookup_refuses_unverified_or_linked_files(tmp_path: Path, damage: str) -> None:
    app, lineage, document = older_run_document(tmp_path)
    sidecar = document.with_suffix(".cad.json")
    if damage == "wrong-hash":
        payload = json.loads(sidecar.read_text())
        payload["returnStateHash"] = "sha256:aaab"
        sidecar.write_text(json.dumps(payload))
    elif damage == "no-sidecar":
        sidecar.unlink()
    elif damage == "bad-sidecar":
        sidecar.write_text("{broken")
    elif damage in {"linked-file", "linked-sidecar"}:
        target = document if damage == "linked-file" else sidecar
        outside = tmp_path / target.name
        target.rename(outside)
        target.symlink_to(outside)
    else:
        outside = tmp_path / "outside"
        document.parent.rename(outside)
        document.parent.symlink_to(outside, target_is_directory=True)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(download_project_document(lineage, "sha256:aaa", SimpleNamespace(app=app)))
    assert refused.value.status_code == 404


def test_open_uses_the_same_pruned_run_copy(tmp_path: Path, monkeypatch) -> None:
    from fastapi.testclient import TestClient
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)
    opened = []
    monkeypatch.setattr(api, "open_cad_document", opened.append)
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.post(f"/api/cadlink/projects/{lineage}/documents/sha256:aaa/open")
    assert response.status_code == 200
    assert response.json()["status"] == "opened"
    assert len(opened) == 1
    assert opened[0] != document
    assert opened[0].name == document.name
    assert opened[0].read_bytes() == b"model-aaa"
    assert "new document" in response.json()["message"]
    assert client.post(f"/api/cadlink/projects/{lineage}/documents/sha256:missing/open").status_code == 404
    assert client.post(f"/api/cadlink/projects/{lineage}/documents/bad*hash/open").status_code == 422
    assert len(opened) == 1


def test_disabled_launch_shows_the_run_folder_without_starting_fusion(tmp_path: Path, monkeypatch) -> None:
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    monkeypatch.setenv("WG2_CAD_LAUNCH", "0")
    monkeypatch.setattr(api.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("CAD launch is disabled"))
    commands = []
    monkeypatch.setattr(api.subprocess, "Popen", lambda command, **_kwargs: commands.append(command))
    listing = asyncio.run(list_project_documents(lineage, SimpleNamespace(app=app)))
    assert listing["launchDisabled"] is True
    assert listing["fileManager"] == "Finder"
    response = asyncio.run(api.open_project_document(lineage, "sha256:aaa", SimpleNamespace(app=app)))
    assert response["status"] == "revealed"
    assert commands == [["open", str(document.parent)]]


def test_open_reports_installation_errors(tmp_path: Path, monkeypatch) -> None:
    from server.cadlink import api

    app, lineage, _document = older_run_document(tmp_path)
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)

    def fail(_path):
        raise RuntimeError("Install Fusion 360 to open this file.")

    monkeypatch.setattr(api, "open_cad_document", fail)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(api.open_project_document(lineage, "sha256:aaa", SimpleNamespace(app=app)))
    assert refused.value.status_code == 409
    assert "Install Fusion 360" in refused.value.detail
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


def test_open_refuses_other_archived_file_types(tmp_path: Path, monkeypatch) -> None:
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    document = document.parent.parent / "cad" / "Tritonia_260821-0900_bbb.f3d"
    document.rename(document.with_suffix(".step"))
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("Not a Fusion file"))
    with pytest.raises(HTTPException) as refused:
        asyncio.run(api.open_project_document(lineage, "sha256:bbb", SimpleNamespace(app=app)))
    assert refused.value.status_code == 422


@requires_symlinks
@pytest.mark.parametrize("operation", ["list", "download", "open"])
def test_project_root_cannot_link_to_another_project(tmp_path: Path, operation: str) -> None:
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    folder = document.parent.parent
    other = folder.with_name("OtherProject")
    folder.rename(other)
    folder.symlink_to(other, target_is_directory=True)
    request = SimpleNamespace(app=app)
    with pytest.raises(HTTPException) as refused:
        if operation == "list":
            asyncio.run(api.list_project_documents(lineage, request))
        elif operation == "download":
            asyncio.run(api.download_project_document(lineage, "sha256:aaa", request))
        else:
            asyncio.run(api.open_project_document(lineage, "sha256:aaa", request))
    assert refused.value.status_code == 422


@pytest.mark.parametrize("damage", ["replacement", "other-lineage", "missing-ingest", "manifest-changed", "no-checksum"])
def test_run_fallback_requires_trusted_document_evidence(tmp_path: Path, monkeypatch, damage: str) -> None:
    from server.cadlink import api
    from server.cadlink.intake.ingest import retained_snapshot_path

    app, lineage, document = older_run_document(tmp_path)
    sidecar = document.with_suffix(".cad.json")
    payload = json.loads(sidecar.read_text())
    row = app.state.cadlink_store.get_ingest(payload["ingestId"])
    retained = retained_snapshot_path(app.state.data_dir, row["manifest_sha256"])
    if damage == "replacement":
        # A planted pair claims the genuine old hash and ingestion id. Even
        # equal-size replacement bytes must fail the actual checksum check.
        document.unlink()
        document = document.with_name("replacement.f3d")
        document.write_bytes(b"forged-aa")
        sidecar.rename(document.with_suffix(".cad.json"))
    elif damage == "other-lineage":
        _design, lineage = project(app, filename="Other.cfg")
        monkeypatch.setattr(api, "_project_archive_stem", lambda *_args: "Tritonia")
    elif damage == "missing-ingest":
        payload["ingestId"] = "wgi_missing"
        sidecar.write_text(json.dumps(payload))
    elif damage == "manifest-changed":
        (retained / "wgreturn.json").write_text("{}")
    else:
        manifest = json.loads((retained / "wgreturn.json").read_text())
        del manifest["files"]["document.f3d"]["sha256"]
        raw = json.dumps(manifest).encode()
        new_hash = "sha256:" + hashlib.sha256(raw).hexdigest()
        new_retained = retained_snapshot_path(app.state.data_dir, new_hash)
        new_retained.mkdir()
        (new_retained / "wgreturn.json").write_bytes(raw)
        record = json.loads(row["record_json"])
        record["manifest_sha256"] = new_hash
        new_row = app.state.cadlink_store.allocate_ingest(
            manifest_sha256=new_hash, artifact_sha256="sha256:unused",
            record_builder=lambda _id, _at: json.dumps(record),
        )
        payload["ingestId"] = new_row["ingest_id"]
        sidecar.write_text(json.dumps(payload))
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("Unverified document opened"))
    for handler in (api.download_project_document, api.open_project_document):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(handler(lineage, "sha256:aaa", SimpleNamespace(app=app)))
        assert refused.value.status_code == 404, handler.__name__


@pytest.mark.parametrize("operation", ["list", "download-and-open"])
@pytest.mark.parametrize("component", ["project", "intermediate", "run", "cad"])
def test_reparse_directories_cannot_alias_another_archive(tmp_path: Path, monkeypatch, operation: str, component: str) -> None:
    from server.cadlink import api
    from server.platform import acl_repair

    app, lineage, document = older_run_document(tmp_path)
    project_folder = document.parent.parent
    # Two levels ensure every intermediate component is inspected, rather than
    # just the project and the file's immediate parent.
    nested = project_folder / "nested"
    nested.mkdir()
    destination = nested / document.parent.name
    document.parent.rename(destination)
    document = destination / document.name
    target = {
        "project": project_folder,
        "intermediate": nested,
        "run": destination,
        "cad": project_folder / "cad",
    }[component]
    original = acl_repair._is_reparse_point
    monkeypatch.setattr(acl_repair, "_is_reparse_point", lambda path: Path(path) == target or original(path))
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("Linked archive opened"))
    request = SimpleNamespace(app=app)
    if component != "project" and operation == "list":
        listing = asyncio.run(api.list_project_documents(lineage, request))
        blocked = "sha256:bbb" if component == "cad" else "sha256:aaa"
        assert not any(item["returnStateHash"] == blocked and item["filename"] for item in listing["items"])
        return
    digest = "sha256:bbb" if component == "cad" else "sha256:aaa"
    calls = (
        {"list": lambda: api.list_project_documents(lineage, request)}
        if operation == "list"
        else {
            "download": lambda: api.download_project_document(lineage, digest, request),
            "open": lambda: api.open_project_document(lineage, digest, request),
        }
    )
    for name, call in calls.items():
        with pytest.raises(HTTPException) as refused:
            asyncio.run(call())
        assert refused.value.status_code == (422 if component == "project" else 404), name


@pytest.mark.parametrize("legacy_folder", ["cad-import", "Older_v10"])
@pytest.mark.parametrize("stored_provenance", [True, False])
def test_recorded_run_path_finds_verified_model_after_root_override(tmp_path: Path, legacy_folder: str, stored_provenance: bool) -> None:
    """The current model name/root cannot strand an existing per-run .f3d."""
    app, lineage, document = older_run_document(tmp_path)
    import shutil
    old_run = tmp_path / 'previous-runs' / legacy_folder / '68_cad-import'
    old_run.parent.mkdir(parents=True)
    shutil.move(str(document.parent), old_run)
    original = old_run / document.name
    jobs = app.state.jobs_runtime.store
    jobs.initialize()
    owner = app.state.cadlink_store.find_latest_design_for_lineage(lineage)
    legacy_ingest = app.state.cadlink_store.allocate_ingest(
        manifest_sha256='sha256:ownership', artifact_sha256='sha256:ownership',
        record_builder=lambda ingest_id, created_at: json.dumps({
            'ingest_id': ingest_id, 'anchor': {'design_id': owner['design_id']},
            'document': {'return_state_hash': 'sha256:aaa'},
        }))
    imported_metadata = {'anchor_lineage_id': lineage,
                         'document': {'return_state_hash': 'sha256:aaa'}} if stored_provenance else {}
    jobs.create_job({
        'id': 'old-run', 'status': 'complete', 'created_at': 'then', 'updated_at': 'then',
        'queued_at': 'then', 'config_json': {'geometry': {'type': 'imported', 'ingest_id': legacy_ingest['ingest_id']}}, 'config_summary_json': {},
        'task_metadata': {'archived_path': str(old_run), 'archived_at': 'then',
                          'imported_geometry': imported_metadata},
    })
    override = tmp_path / 'override' / 'runs'
    override.mkdir(parents=True)
    app.state.workspace.select(override)
    request = SimpleNamespace(app=app)
    listing = asyncio.run(list_project_documents(lineage, request))
    assert [item['returnStateHash'] for item in listing['items']] == ['sha256:aaa']
    response = asyncio.run(download_project_document(lineage, 'sha256:aaa', request))
    assert response_bytes(response) == original.read_bytes()
    assert original.read_bytes() == b'model-aaa'
    assert jobs.get_job_row('old-run')['task_metadata']['archived_path'] == str(old_run)
    # Every fallback still goes through the retained manifest verification.
    original.write_bytes(b'tampered')
    with pytest.raises(HTTPException) as caught:
        asyncio.run(download_project_document(lineage, 'sha256:aaa', request))
    assert caught.value.status_code == 404


def test_run_document_placement_uses_recorded_root_and_refuses_offline(tmp_path):
    app, root_a = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, root_a, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    old_run = root_a / "Tritonia" / "14_Tritonia"
    old_run.mkdir()
    jobs = app.state.jobs_runtime.store
    jobs.initialize()
    jobs.create_job({
        "id": "run-14", "status": "complete", "created_at": "now", "updated_at": "now",
        "queued_at": "now", "config_json": {"geometry": {"type": "imported"}}, "config_summary_json": {},
        "task_metadata": {"archived_path": str(old_run),
                          "archive": {"key": "lineage:test", "folder": "Tritonia", "run": "14_Tritonia"},
                          "imported_geometry": {"anchor_lineage_id": lineage, "document": {"return_state_hash": "sha256:aaa"}}},
    })
    root_b = tmp_path / "new-runs"
    root_b.mkdir()
    app.state.workspace.select(root_b)
    app.state.cad_workspace.set_capture_mode("run")
    request = ArchiveRunDocumentRequest(jobId="run-14")
    result = asyncio.run(archive_run_document(request, SimpleNamespace(app=app)))
    assert result == {"placed": True, "relativePath": "cad/Tritonia_260820-0900_aaa.pinned.f3d", "modelFile": "cad/Tritonia_260820-0900_aaa.pinned.f3d"}
    assert (old_run.parent / result["relativePath"]).read_bytes() == b"model-aaa"
    assert list(old_run.iterdir()) == []
    assert list(root_b.iterdir()) == []
    root_a.rename(tmp_path / "offline")
    result = asyncio.run(archive_run_document(request, SimpleNamespace(app=app)))
    assert result["placed"] is False and result["retryable"] is True
    assert f"The folder for this run is not available: {root_a}" in result["reason"]
    assert not root_a.exists()
    assert list(root_b.iterdir()) == []


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize("operation", ["list", "download", "open", "pin"])
def test_every_cad_candidate_requires_the_retained_checksum(tmp_path, monkeypatch, pinned, operation):
    from server.cadlink import api
    from server.workspace.archive import pin_cad_document

    app, runs = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    document = runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.f3d"
    if pinned:
        document.with_suffix(".json").rename(document.with_suffix(".cad.json"))
    document.write_bytes(b"forged-aa")  # same size, same genuine sidecar
    request = SimpleNamespace(app=app)
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("Tampered model opened"))
    if operation == "list":
        listing = asyncio.run(api.list_project_documents(lineage, request))
        assert listing["items"][0]["filename"] is None
    elif operation == "pin":
        assert pin_cad_document(runs, "Tritonia", "sha256:aaa", verify_document=lambda path: api._verified_run_document(request, lineage, "sha256:aaa", path)) is None
    else:
        handler = api.download_project_document if operation == "download" else api.open_project_document
        with pytest.raises(HTTPException) as refused:
            asyncio.run(handler(lineage, "sha256:aaa", request))
        assert refused.value.status_code == 404


def archived_run_under_a_previous_root(app, runs: Path, lineage: str, tmp_path: Path) -> Path:
    """Record a run in ``runs``, then choose another, empty Runs folder."""

    old_run = runs / "Tritonia" / "14_Tritonia"
    old_run.mkdir()
    jobs = app.state.jobs_runtime.store
    jobs.initialize()
    jobs.create_job({
        "id": "old-run", "status": "complete", "created_at": "then", "updated_at": "then", "queued_at": "then",
        "config_json": {"geometry": {"type": "imported"}}, "config_summary_json": {},
        "task_metadata": {"archived_path": str(old_run), "archived_at": "then",
                          "imported_geometry": {"anchor_lineage_id": lineage, "document": {"return_state_hash": "sha256:aaa"}}},
    })
    override = tmp_path / "override-runs"
    override.mkdir()
    app.state.workspace.select(override)
    return override


@pytest.mark.parametrize("operation", ["list", "download", "open"])
def test_recorded_root_finds_pinned_cad_file_after_runs_override(tmp_path, monkeypatch, operation):
    """The pin an earlier WG wrote: only the sidecar is renamed."""
    from server.cadlink import api

    app, runs = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    document = runs / "Tritonia" / "cad" / "Tritonia_260820-0900_aaa.f3d"
    document.with_suffix(".json").rename(document.with_suffix(".cad.json"))
    override = archived_run_under_a_previous_root(app, runs, lineage, tmp_path)
    request = SimpleNamespace(app=app)
    opened = []
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)
    monkeypatch.setattr(api, "open_cad_document", opened.append)
    if operation == "list":
        listing = asyncio.run(api.list_project_documents(lineage, request))
        assert listing["items"][0]["filename"] == document.name
    elif operation == "download":
        response = asyncio.run(api.download_project_document(lineage, "sha256:aaa", request))
        assert response_bytes(response) == document.read_bytes()
    else:
        assert asyncio.run(api.open_project_document(lineage, "sha256:aaa", request))["status"] == "opened"
        assert len(opened) == 1 and opened[0] != document
        assert opened[0].read_bytes() == document.read_bytes()
    assert list(override.iterdir()) == []


def test_a_pinned_model_under_a_previous_runs_folder_is_served_only_while_unchanged(tmp_path, monkeypatch):
    from server.cadlink import api
    from server.workspace.archive import pin_cad_document

    app, runs = app_with_runs(tmp_path)
    _design, lineage = project(app)
    capture(app, runs, tmp_path, "Tritonia", "aaa", at="2026-08-20T09:00:00Z")
    request = SimpleNamespace(app=app)
    pinned = runs / "Tritonia" / pin_cad_document(
        runs, "Tritonia", "sha256:aaa",
        verify_document=lambda path: api._verified_run_document(request, lineage, "sha256:aaa", path),
    )
    assert pinned.name == "Tritonia_260820-0900_aaa.pinned.f3d"
    archived_run_under_a_previous_root(app, runs, lineage, tmp_path)
    opened = []
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)
    monkeypatch.setattr(api, "open_cad_document", opened.append)

    def listed():
        return asyncio.run(api.list_project_documents(lineage, request))["items"][0]["filename"]

    assert listed() == pinned.name
    response = asyncio.run(api.download_project_document(lineage, "sha256:aaa", request))
    assert response_bytes(response) == b"model-aaa"
    assert asyncio.run(api.open_project_document(lineage, "sha256:aaa", request))["status"] == "opened"
    assert [path.read_bytes() for path in opened] == [b"model-aaa"]

    pinned.write_bytes(b"forged-aa")  # the same size
    assert listed() is None
    for handler in (api.download_project_document, api.open_project_document):
        with pytest.raises(HTTPException) as refused:
            asyncio.run(handler(lineage, "sha256:aaa", request))
        assert refused.value.status_code == 404, handler.__name__
    assert len(opened) == 1


@pytest.mark.parametrize("operation", ["download", "open"])
@pytest.mark.parametrize("change", ["replace", "overwrite"])
def test_swap_after_lookup_is_refused(tmp_path, monkeypatch, operation, change):
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    original_resolve = api._resolve_project_document

    async def resolve_then_swap(*args):
        candidate = await original_resolve(*args)
        if change == "replace":
            replacement = candidate.with_name("replacement.f3d")
            replacement.write_bytes(b"forged-aa")
            replacement.replace(candidate)
        else:
            candidate.write_bytes(b"forged-aa")
        return candidate

    monkeypatch.setattr(api, "_resolve_project_document", resolve_then_swap)
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)
    monkeypatch.setattr(api, "open_cad_document", lambda _path: pytest.fail("Unverified document opened"))
    handler = api.download_project_document if operation == "download" else api.open_project_document
    with pytest.raises(HTTPException) as refused:
        asyncio.run(handler(lineage, "sha256:aaa", SimpleNamespace(app=app)))
    assert refused.value.status_code == 404
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


@pytest.mark.parametrize("operation", ["download", "open"])
def test_archive_changes_after_copy_do_not_change_delivered_bytes(tmp_path, monkeypatch, operation):
    from fastapi.testclient import TestClient
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    original_copy = api._verified_document_copy
    copies = []

    def copy_then_change(*args):
        copy, stream, checksum = original_copy(*args)
        copies.append(copy)
        document.write_bytes(b"forged-aa")
        return copy, stream, checksum

    monkeypatch.setattr(api, "_verified_document_copy", copy_then_change)
    monkeypatch.delenv("WG2_CAD_LAUNCH", raising=False)
    opened = []
    monkeypatch.setattr(api, "open_cad_document", lambda path: opened.append(path.read_bytes()))
    client = TestClient(app, base_url="http://127.0.0.1")
    url = f"/api/cadlink/projects/{lineage}/documents/sha256:aaa"
    if operation == "download":
        response = client.get(url)
        assert response.status_code == 200 and response.content == b"model-aaa"
        assert document.name in response.headers["content-disposition"]
        assert not copies[0].exists()  # The response owns cleanup.
    else:
        response = client.post(url + "/open")
        assert response.status_code == 200 and opened == [b"model-aaa"]
        assert copies[0].read_bytes() == b"model-aaa"  # Fusion may read it later.


@pytest.mark.skipif(os.name == "nt", reason="Windows may deny renaming an open file")
@pytest.mark.parametrize("byte_range,expected", [(None, b"model-aaa"), ("bytes=0-4", b"model")])
def test_download_streams_the_verified_handle_even_if_its_path_is_replaced(tmp_path, monkeypatch, byte_range, expected):
    from fastapi.testclient import TestClient
    from server.cadlink import api

    app, lineage, _document = older_run_document(tmp_path)
    original_copy = api._verified_document_copy

    def replace_private_path(*args):
        copy, stream, checksum = original_copy(*args)
        copy.rename(copy.with_name("displaced.f3d"))
        copy.write_bytes(b"forged-aa")
        return copy, stream, checksum

    monkeypatch.setattr(api, "_verified_document_copy", replace_private_path)
    client = TestClient(app, base_url="http://127.0.0.1")
    response = client.get(
        f"/api/cadlink/projects/{lineage}/documents/sha256:aaa",
        headers={"Range": byte_range} if byte_range else {},
    )
    assert response.status_code == (206 if byte_range else 200) and response.content == expected
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


def test_download_ranges_use_verified_content_and_clean_up(tmp_path):
    from fastapi.testclient import TestClient

    app, lineage, _document = older_run_document(tmp_path)
    client = TestClient(app, base_url="http://127.0.0.1")
    url = f"/api/cadlink/projects/{lineage}/documents/sha256:aaa"
    single = client.get(url, headers={"Range": "bytes=0-4"})
    assert single.status_code == 206
    assert single.content == b"model"
    assert single.headers["content-range"] == "bytes 0-4/9"
    assert single.headers["content-length"] == "5"
    assert single.headers["content-encoding"] == "identity"

    resumed = client.get(url, headers={"Range": "bytes=5-", "If-Range": single.headers["etag"]})
    assert resumed.status_code == 206 and resumed.content == b"-aaa"
    assert resumed.headers["etag"] == single.headers["etag"]

    multiple = client.get(url, headers={"Range": "bytes=0-1,4-5"})
    assert multiple.status_code == 206
    assert multiple.headers["content-type"].startswith("multipart/byteranges; boundary=")
    assert b"Content-Range: bytes 0-1/9\r\n\r\nmo\r\n" in multiple.content
    assert b"Content-Range: bytes 4-5/9\r\n\r\nl-\r\n" in multiple.content
    assert len(multiple.content) == int(multiple.headers["content-length"])

    unsatisfied = client.get(url, headers={"Range": "bytes=99-"})
    assert unsatisfied.status_code == 416
    assert unsatisfied.headers["content-range"] == "bytes */9"
    assert client.get(url, headers={"Range": "bytes=broken"}).status_code == 400
    full = client.get(url, headers={"Range": "bytes=0-4", "If-Range": '"not-current"'})
    assert full.status_code == 200 and full.content == b"model-aaa"
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


def test_in_place_change_during_copy_is_refused(tmp_path, monkeypatch):
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    document.write_bytes(b"a" * (1024 * 1024) + b"original")
    identify_document(app, document, lineage, "sha256:aaa")
    path_open = Path.open
    fdopen = os.fdopen

    class ChangingStream:
        def __init__(self, stream):
            self.stream = stream
            self.changed = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def fileno(self):
            return self.stream.fileno()

        def read(self, size):
            chunk = self.stream.read(size)
            if not self.changed:
                self.changed = True
                with path_open(document, "r+b") as writer:
                    writer.seek(1024 * 1024)
                    writer.write(b"modified")
            return chunk

    def open_with_change(descriptor, *args, **kwargs):
        stream = fdopen(descriptor, *args, **kwargs)
        return ChangingStream(stream) if os.fstat(descriptor).st_ino == document.stat().st_ino else stream

    monkeypatch.setattr(os, "fdopen", open_with_change)
    with pytest.raises(HTTPException) as refused:
        api._verified_document_copy(SimpleNamespace(app=app), lineage, "sha256:aaa", document)
    assert refused.value.status_code == 404
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


@requires_symlinks
@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="The platform has no no-follow open flag")
def test_link_swapped_in_at_open_is_refused(tmp_path, monkeypatch):
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    target = tmp_path / "outside.f3d"
    target.write_bytes(document.read_bytes())
    open_fd = os.open

    def swap_link(path, flags, *args, **kwargs):
        if path == document:
            document.unlink()
            document.symlink_to(target)
        return open_fd(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_link)
    with pytest.raises(HTTPException) as refused:
        api._verified_document_copy(SimpleNamespace(app=app), lineage, "sha256:aaa", document)
    assert refused.value.status_code == 404
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


@pytest.mark.skipif(not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"), reason="POSIX FIFO flags required")
def test_fifo_swapped_in_at_open_is_refused_without_blocking(tmp_path, monkeypatch):
    from server.cadlink import api

    app, lineage, document = older_run_document(tmp_path)
    open_fd = os.open

    def swap_fifo(path, flags, *args, **kwargs):
        if path == document:
            document.unlink()
            os.mkfifo(document)
            assert flags & os.O_NONBLOCK
        return open_fd(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_fifo)
    with pytest.raises(HTTPException) as refused:
        api._verified_document_copy(SimpleNamespace(app=app), lineage, "sha256:aaa", document)
    assert refused.value.status_code == 404
    assert not list(tmp_path.glob("wg2-fusion-document-*"))


def test_lookup_prefers_verified_cad_then_legacy_run_copy(tmp_path):
    from server.cadlink import api
    from server.workspace.archive import captured_cad_document

    app, lineage, old = older_run_document(tmp_path)
    directory = old.parent.parent / "cad"
    current = directory / "Tritonia_260820-0900_aaa.f3d"
    current.write_bytes(old.read_bytes())
    current.with_suffix(".cad.json").write_bytes(old.with_suffix(".cad.json").read_bytes())
    request = SimpleNamespace(app=app)
    verify = lambda path: api._verified_run_document(request, lineage, "sha256:aaa", path)
    assert captured_cad_document(directory.parent.parent, "Tritonia", "sha256:aaa", verify_run_document=verify) == current
    current.write_bytes(b"forged-aa")
    assert captured_cad_document(directory.parent.parent, "Tritonia", "sha256:aaa", verify_run_document=verify) == old

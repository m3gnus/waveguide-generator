from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any

import pytest

from server.app import create_app
from server.jobs import api as jobs_api
from server.jobs.api import create_jobs_router
from server.jobs.models import SolveRequest
from server.jobs.result_basis import with_result_basis


async def _request_with_headers(
    app: Any,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    query: str = "",
) -> tuple[int, bytes, dict[str, str]]:
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {
                "type": "http.request",
                "body": json.dumps(body).encode() if body is not None else b"",
                "more_body": False,
            }
        # A live connection's receive() blocks until the client actually goes
        # away. Returning http.disconnect here instead lets starlette's
        # disconnect listener race a StreamingResponse and sometimes cancel it
        # before http.response.start -- "No response returned" on a loaded
        # runner.
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    headers = [(b"host", b"127.0.0.1:3100")]
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "root_path": "",
            "headers": headers,
            "client": ("127.0.0.1", 1234),
            "server": ("127.0.0.1", 3100),
        },
        receive,
        send,
    )
    start = next(item for item in sent if item["type"] == "http.response.start")
    response_body = b"".join(
        item.get("body", b"") for item in sent if item["type"] == "http.response.body"
    )
    response_headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in start.get("headers", [])
    }
    return start["status"], response_body, response_headers


async def _request(
    app: Any,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    query: str = "",
) -> tuple[int, bytes]:
    status, response_body, _ = await _request_with_headers(
        app,
        method,
        path,
        body=body,
        query=query,
    )
    return status, response_body


@pytest.mark.parametrize("hold", ["restart", "retirement", "both"])
def test_solve_plans_and_submit_share_hold_refusal_without_admission(tmp_path, monkeypatch, hold):
    from server.tests._asgi import SOLVE_BODY
    from server.tests.test_imported_jobs import _request as imported_request

    monkeypatch.setenv("WG2_ENABLE_DRYRUN", "1")

    async def scenario():
        app = create_app(data_dir=tmp_path / "data", solver_warmup=False)
        runtime = app.state.jobs_runtime
        approval = app.state.update_restart
        retirement = app.state.retirement_hold
        if hold in {"retirement", "both"}:
            retirement.hold("test retirement")
        if hold in {"restart", "both"}:
            approval.approve("test-update")
        expected_message = approval.refusal() or retirement.refusal()

        def unexpected(*_args, **_kwargs):
            pytest.fail("held plans and submissions must not enter admission or allocate work")

        monkeypatch.setattr(runtime, "validate_submission", unexpected)
        monkeypatch.setattr(runtime, "plan_imported", unexpected)
        monkeypatch.setattr(runtime, "submit", unexpected)
        monkeypatch.setattr(runtime.cadlink_store, "touch_ingest", unexpected)
        imported = imported_request("wgi_" + "0" * 26).model_dump(mode="json")
        parametric = {**SOLVE_BODY, "client_request_id": "held-request"}
        imported["client_request_id"] = "held-request"
        try:
            errors = []
            for path, body in (
                ("/api/solve/plan", parametric),
                ("/api/solve/imported-plan", imported),
                ("/api/solve", parametric),
                ("/api/solve", imported),
            ):
                status, raw = await _request(app, "POST", path, body=body)
                assert status == 409
                errors.append(json.loads(raw)["error"])
            assert all(error == errors[0] for error in errors)
            assert errors[0]["code"] == "update_restart_pending"
            assert errors[0]["message"] == expected_message
            assert errors[0]["retryable"] is True
            assert errors[0]["client_request_id"] == "held-request"
            assert approval.pending == ("test-update" if hold != "retirement" else None)
            assert retirement.held == (hold != "restart")
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_large_archive_snapshot_serialization_keeps_event_loop_responsive() -> None:
    class Runtime:
        async def start(self) -> None:
            pass

        async def shutdown(self) -> None:
            pass

        async def get_archive_snapshot(self, _job_id: str) -> dict[str, object]:
            return {"schema_version": 1, "artifact": "x" * (64 * 1024 * 1024)}

    route = next(
        route
        for route in create_jobs_router(Runtime()).routes  # type: ignore[arg-type]
        if route.path == "/api/jobs/{job_id}/archive-snapshot"
    )

    async def exercise() -> tuple[bytes, float, set[str], list[int]]:
        gaps: list[float] = []
        stop = asyncio.Event()

        async def ticker() -> None:
            previous = asyncio.get_running_loop().time()
            while not stop.is_set():
                await asyncio.sleep(0.005)
                current = asyncio.get_running_loop().time()
                gaps.append(current - previous)
                previous = current

        chunk_threads: set[str] = set()
        chunk_sizes: list[int] = []
        original_json_chunks = jobs_api._json_chunks

        def recording_json_chunks(value):
            for chunk in original_json_chunks(value):
                chunk_threads.add(threading.current_thread().name)
                chunk_sizes.append(len(chunk))
                yield chunk

        jobs_api._json_chunks = recording_json_chunks
        ticker_task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        try:
            response = await route.endpoint("large", members="held")
            body = b"".join([chunk async for chunk in response.body_iterator])
        finally:
            jobs_api._json_chunks = original_json_chunks
            stop.set()
            await ticker_task
        return body, max(gaps), chunk_threads, chunk_sizes

    body, largest_gap, chunk_threads, chunk_sizes = asyncio.run(exercise())

    assert len(body) > 64 * 1024 * 1024
    # What this test is really about: serializing a 64 MiB snapshot with one
    # json.dumps() on the loop stalled it. Assert the two structural properties
    # the fix put in place -- the snapshot is encoded on a worker thread rather
    # than the loop, and it is emitted in bounded chunks instead of one
    # unbounded encode -- and keep only a coarse responsiveness bound. A
    # wall-clock threshold tight enough to catch the regression is not
    # separable from scheduling jitter on a shared CI runner, where this same
    # ticker has been measured at 94 ms with the loop never blocked at all.
    assert chunk_threads and "MainThread" not in chunk_threads
    assert max(chunk_sizes) < 1024 * 1024, f"largest chunk was {max(chunk_sizes)} bytes"
    assert largest_gap < 1.0


def _solve_body(delay_ms: int = 1) -> dict[str, Any]:
    return {
        "design": {
            "formula": "OSSE",
            "L": 120,
            "a": 45,
            "simulation": {"f1": 300, "f2": 3000, "num_frequencies": 4},
        },
        "options": {"engine": "dryrun", "stage_delay_ms": delay_ms},
    }


def _complete_job(
    job_id: str,
    *,
    request: SolveRequest | None = None,
    stored_design: bool = True,
    mesh_discarded: bool = True,
) -> dict[str, Any]:
    solve_request = request or SolveRequest.model_validate(_solve_body(delay_ms=0))
    config = solve_request.model_dump(mode="json") if stored_design else {}
    now = "2026-08-12T00:00:00"
    return {
        "id": job_id,
        "status": "complete",
        "created_at": now,
        "updated_at": now,
        "queued_at": now,
        "started_at": now,
        "completed_at": now,
        "progress": 1.0,
        "stage": "complete",
        "stage_message": "Complete",
        "config_json": config,
        "config_summary_json": {"formula_type": "OSSE"},
        "has_results": False,
        "has_mesh_artifact": not mesh_discarded,
        "script_snapshot": (
            solve_request.design_snapshot.model_dump(mode="json")
            if stored_design and solve_request.design_snapshot is not None
            else None
        ),
        "task_metadata": (
            {"mesh_discarded_at": now} if mesh_discarded else {}
        ),
    }


def test_openapi_documents_complete_jobs_surface(tmp_path: Path) -> None:
    schema = create_app(data_dir=tmp_path).openapi()
    paths = schema["paths"]
    assert {
        "/api/solve",
        "/api/solve/plan",
        "/api/stop/{job_id}",
        "/api/jobs/{job_id}/retry",
        "/api/status/{job_id}",
        "/api/results/{job_id}",
        "/api/results/{job_id}/field-plane",
        "/api/jobs/{job_id}/archive-snapshot",
        "/api/mesh-artifact/{job_id}",
        "/api/radiation-impedance/{job_id}",
        "/api/radiation-impedance/{job_id}/presentation",
        "/api/jobs",
        "/api/jobs/{job_id}/metadata",
        "/api/jobs/clear-failed",
        "/api/jobs/{job_id}",
    } <= set(paths)
    solve_schema = paths["/api/solve"]["post"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    assert "$ref" in solve_schema
    plan_schema = paths["/api/solve/plan"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert plan_schema == {"$ref": "#/components/schemas/SolvePlanResponse"}
    job_properties = schema["components"]["schemas"]["JobItem"]["properties"]
    assert {"run_number", "parent_job_id", "solve_options", "cad_setup"} <= set(job_properties)
    result_schema = paths["/api/results/{job_id}"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    assert result_schema["discriminator"]["propertyName"] == "result_kind"
    assert {item["$ref"] for item in result_schema["oneOf"]} == {
        "#/components/schemas/ParametricResultEnvelope",
        "#/components/schemas/MultiChannelResultEnvelope",
    }
    result_headers = paths["/api/results/{job_id}"]["get"]["responses"]["200"][
        "headers"
    ]
    assert set(result_headers) == {"ETag", "X-WG-Results-SHA256"}
    presentation_schema = paths[
        "/api/radiation-impedance/{job_id}/presentation"
    ]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert presentation_schema == {
        "$ref": "#/components/schemas/RadiationImpedancePresentation"
    }
    field_plane_error_schema = paths["/api/results/{job_id}/field-plane"]["post"][
        "responses"
    ]["422"]["content"]["application/json"]["schema"]
    assert "#/components/schemas/FieldPlaneUnavailableResponse" in {
        item["$ref"] for item in field_plane_error_schema["anyOf"]
    }
    unavailable_properties = schema["components"]["schemas"][
        "FieldPlaneUnavailableResponse"
    ]["properties"]
    assert unavailable_properties["detail"]["type"] == "string"
    assert unavailable_properties["error_contract_version"]["const"] == 1
    assert set(unavailable_properties["code"]["enum"]) == {
        "unsupported_axisymmetric_formulation",
        "unsupported_coupled_infinite_baffle",
        "unsupported_per_band_mesh_ladder",
        "unsupported_ground_plane",
    }
    assert unavailable_properties["remedy"]["type"] == "string"


def test_solve_body_validation_uses_versioned_error_envelope(tmp_path: Path) -> None:
    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        for path in ("/api/solve", "/api/solve/plan"):
            status, raw = await _request(
                app,
                "POST",
                path,
                body={"client_request_id": "  external-invalid-7  ", "options": {}},
            )

            assert status == 422
            failure = json.loads(raw)
            assert failure["detail"] == "Solve request body is invalid"
            assert failure["error"] == {
                "schema_version": 1,
                "code": "invalid_request",
                "stage": "input",
                "message": "Solve request body is invalid",
                "retryable": False,
                "details": {
                    "validation_errors": [
                        {
                            "type": "missing",
                            "loc": ["body", "geometry"],
                            "msg": "Field required",
                            "input": {
                                "client_request_id": "  external-invalid-7  ",
                                "options": {},
                            },
                        }
                    ]
                },
                "client_request_id": "external-invalid-7",
            }

        status, raw = await _request(
            app,
            "POST",
            "/api/solve",
            body={"client_request_id": 17, "options": {}},
        )
        assert status == 422
        assert json.loads(raw)["error"]["client_request_id"] is None

        # Validation behavior on every other jobs route remains FastAPI's default.
        status, raw = await _request(
            app,
            "PATCH",
            "/api/jobs/missing/metadata",
            body={"rating": "not-an-integer"},
        )
        assert status == 422
        unrelated = json.loads(raw)
        assert isinstance(unrelated["detail"], list)
        assert "error" not in unrelated

        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("status", ["complete", "running"])
def test_delete_protection_bypass_is_explicit_preserves_files_and_keeps_active_guard(tmp_path, status):
    from fastapi import FastAPI

    async def scenario():
        app = create_app(data_dir=tmp_path)
        runtime = app.state.jobs_runtime
        runtime.store.initialize()
        await runtime.start()
        row = _complete_job("protected")
        row["status"] = status
        runtime.store.create_job(row)
        log = runtime.store._job_log_path("protected")
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_bytes(b"retained log")
        fem = runtime.store._fem_field_path("protected")
        fem.parent.mkdir(parents=True, exist_ok=True)
        fem.write_bytes(b"retained field")
        protected = []
        cleanup = []

        async def fail_protection(row):
            protected.append(row["id"])
            raise OSError("Conflicting file: example.pinned.f3d")

        runtime.protect_cad_document = fail_protection
        api = FastAPI()
        api.include_router(create_jobs_router(runtime, after_delete=lambda: cleanup.append(True)))
        try:
            for query in ("", "skip_model_protection=false"):
                code, raw = await _request(api, "DELETE", "/api/jobs/protected", query=query)
                assert code == 409
                detail = json.loads(raw)["detail"]
                if status == "complete":
                    assert detail == {"code": "model_protection_failed", "message": "Conflicting file: example.pinned.f3d"}
                else:
                    assert detail == "This run is still going. Stop it, then remove it."
                assert runtime.store.get_job_row("protected") is not None
            code, raw = await _request(api, "DELETE", "/api/jobs/protected", query="skip_model_protection=true")
            if status == "complete":
                assert code == 200 and json.loads(raw)["deleted"] is True
                assert runtime.store.get_job_row("protected") is None
                assert protected == ["protected", "protected"]
            else:
                assert code == 409
                assert runtime.store.get_job_row("protected") is not None
                assert not protected
            assert log.read_bytes() == b"retained log"
            assert fem.read_bytes() == b"retained field"
            assert not cleanup
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_dryrun_http_lifecycle_metadata_results_and_delete(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("WG2_ENABLE_DRYRUN", "1")

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        solve_body = _solve_body()
        solve_body["parent_job_id"] = "parent-job"
        solve_body["client_request_id"] = "external-run-7"
        solve_body["client_metadata"] = {"campaign": "api-contract"}
        status, raw = await _request(app, "POST", "/api/solve", body=solve_body)
        assert status == 200
        accepted = json.loads(raw)
        job_id = accepted["job_id"]
        assert accepted["client_request_id"] == "external-run-7"
        await app.state.jobs_runtime.wait_idle()

        status, raw = await _request(app, "GET", f"/api/status/{job_id}")
        assert status == 200
        detail = json.loads(raw)
        assert detail["status"] == "complete"
        assert detail["client_request_id"] == "external-run-7"
        assert detail["client_metadata"] == {"campaign": "api-contract"}
        assert detail["run_number"] == 1
        assert detail["parent_job_id"] == "parent-job"
        assert detail["solve_options"]["engine"] == "dryrun"
        assert detail["solve_options"]["stage_delay_ms"] == 1
        assert detail["has_mesh_artifact"] is True
        status, raw, result_headers = await _request_with_headers(
            app, "GET", f"/api/results/{job_id}"
        )
        assert status == 200
        results = json.loads(raw)
        assert len(results["frequencies"]) == 4
        assert results["result_kind"] == "parametric"
        assert results["client_request_id"] == "external-run-7"
        assert results["client_metadata"] == {"campaign": "api-contract"}
        assert results["provenance"]["request_sha256"]
        assert len(result_headers["x-wg-results-sha256"]) == 64
        assert result_headers["etag"] == (
            f'"sha256:{result_headers["x-wg-results-sha256"]}"'
        )
        store = app.state.jobs_runtime.store
        stored_result = store.get_results_payload(job_id)
        # Results are served with their read-time excitation identity (6947a69d6);
        # the stored text and digest stay untouched.
        assert "excitation_normalization" not in json.loads(stored_result[0])["metadata"]
        assert with_result_basis(*stored_result, store.get_job_row(job_id)) == (
            raw.decode("utf-8"),
            result_headers["x-wg-results-sha256"],
        )
        assert results["metadata"]["excitation_normalization"] == "acceleration_legacy"
        stored_mesh = app.state.jobs_runtime.store.get_mesh_artifact(job_id)
        assert stored_mesh is not None
        status, raw, headers = await _request_with_headers(
            app, "GET", f"/api/jobs/{job_id}/archive-snapshot"
        )
        assert status == 200
        archive_snapshot = json.loads(raw)
        # An archive keeps the exact stored payload (test_run_archive.py); only
        # the results endpoint adds the read-time excitation identity. The mesh
        # stays on the server, held for write-export.
        hold = archive_snapshot.pop("hold")
        assert archive_snapshot == {
            "schema_version": 1,
            "results": json.loads(stored_result[0]),
            "results_sha256": stored_result[1],
            "mesh_artifact": {"member": "mesh", "bytes": len(stored_mesh.encode("utf-8"))},
            "pressure_bases": [],
            "radiation_impedance": None,
        }
        assert app.state.jobs_runtime.archive_holds.lookup(hold, job_id, "mesh") == stored_mesh.encode("utf-8")
        assert headers["cache-control"] == "no-store"
        assert headers["x-wg-archive-snapshot-version"] == "1"
        status, raw, headers = await _request_with_headers(
            app, "GET", f"/api/mesh-artifact/{job_id}"
        )
        assert status == 200
        assert raw == stored_mesh.encode("utf-8")
        assert headers["content-type"] == "text/plain; charset=utf-8"
        assert "x-wg2-mesh-regenerated" not in headers
        assert "x-wg2-mesher-version" not in headers
        status, raw = await _request(app, "GET", "/api/mesh-artifact/unknown-job")
        assert status == 404
        assert json.loads(raw)["detail"] == "This run no longer exists. Select another run."
        status, raw = await _request(
            app,
            "PATCH",
            f"/api/jobs/{job_id}/metadata",
            body={"label": "  Reference  ", "rating": 5},
        )
        assert status == 200 and json.loads(raw) == {"status": "ok"}
        status, raw = await _request(app, "GET", "/api/jobs", query="limit=10&offset=0")
        item = json.loads(raw)["items"][0]
        assert item["label"] == "Reference" and item["rating"] == 5
        assert item["run_number"] == 1
        assert item["parent_job_id"] == "parent-job"
        status, raw = await _request(app, "DELETE", f"/api/jobs/{job_id}")
        assert status == 200 and json.loads(raw)["deleted"] is True
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_cad_submission_replay_after_missing_outcome_returns_the_same_job(
    tmp_path: Path, monkeypatch
) -> None:
    """A failed CAD outcome POST leaves a marker, so remount replays the solve."""

    monkeypatch.setenv("WG2_ENABLE_DRYRUN", "1")

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        solve_body = _solve_body(delay_ms=25)
        solve_body["client_request_id"] = "cad-solve:cmd-remount"

        first_status, first_raw = await _request(
            app, "POST", "/api/solve", body=solve_body
        )
        # Simulate outcome persistence failing after creation: no terminal
        # ledger entry is written, and the browser remount submits the marker.
        replay_status, replay_raw = await _request(
            app, "POST", "/api/solve", body=solve_body
        )

        assert (first_status, replay_status) == (200, 200)
        first_id = json.loads(first_raw)["job_id"]
        assert json.loads(replay_raw)["job_id"] == first_id
        with sqlite3.connect(app.state.jobs_runtime.store.db_path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM simulation_jobs").fetchone()[0] == 1
            assert conn.execute(
                "SELECT submission_key, job_id FROM job_submissions"
            ).fetchone() == ("cad-solve:cmd-remount", first_id)

        changed = json.loads(json.dumps(solve_body))
        changed["design"]["L"] = 121
        conflict_status, conflict_raw = await _request(
            app, "POST", "/api/solve", body=changed
        )
        assert conflict_status == 409
        assert json.loads(conflict_raw)["error"]["code"] == "submission_key_conflict"

        await app.state.jobs_runtime.wait_idle()
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_discarded_mesh_is_regenerated_from_stored_design_for_each_download(
    tmp_path: Path, monkeypatch
) -> None:
    import server.jobs.runtime.core as jobs_runtime
    import server.mesh.builder as mesh_builder

    request = SolveRequest.model_validate(
        {
            **_solve_body(delay_ms=0),
            "design": {
                **_solve_body(delay_ms=0)["design"],
                "mesh": {"length_segments": 17, "angular_segments": 28},
            },
        }
    )
    calls: list[tuple[float | None, float | None, bool]] = []
    regenerated_mesh = "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n// regenerated\n"

    async def fake_build_solver_mesh(design, options, *, force_rebuild=False, cancel_cb=None, progress_cb=None):
        calls.append(
            (
                design.root.mesh.length_segments.constant_value(),
                design.root.mesh.angular_segments.constant_value(),
                force_rebuild,
            )
        )
        return {"msh_text": regenerated_mesh}

    monkeypatch.setattr(mesh_builder, "build_solver_mesh", fake_build_solver_mesh)
    monkeypatch.setattr(
        jobs_runtime.importlib.metadata,
        "version",
        lambda package: "7.8.9" if package == "hornlab-waveguide-mesher" else "unknown",
    )

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()
        store.create_job(_complete_job("discarded", request=request))

        for _ in range(2):
            status, raw, headers = await _request_with_headers(
                app, "GET", "/api/mesh-artifact/discarded"
            )
            assert status == 200
            assert raw == regenerated_mesh.encode("utf-8")
            assert headers["content-type"] == "text/plain; charset=utf-8"
            assert headers["x-wg2-mesh-regenerated"] == "1"
            assert headers["x-wg2-mesher-version"] == "7.8.9"
            assert store.get_mesh_artifact("discarded") is None

        assert calls == [(17.0, 28.0, True), (17.0, 28.0, True)]
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_discarded_mesh_regenerates_on_the_domain_the_job_solved(
    tmp_path: Path, monkeypatch
) -> None:
    """A quarter-domain solve must not come back as a full-domain mesh.

    ``mesh.quadrants`` in the snapshot is only what the user *declared*; symmetry
    resolution is free to pick a smaller domain and the solve ran on that one, so
    the rebuild has to replay the resolution the job recorded.
    """

    import server.mesh.builder as mesh_builder

    body = _solve_body(delay_ms=0)
    request = SolveRequest.model_validate(
        {**body, "design": {**body["design"], "mesh": {"quadrants": 1234}}}
    )
    rebuilt_quadrants: list[float | None] = []

    async def fake_build_solver_mesh(design, options, *, force_rebuild=False, cancel_cb=None, progress_cb=None):
        rebuilt_quadrants.append(design.root.mesh.quadrants.constant_value())
        return {"msh_text": "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"}

    monkeypatch.setattr(mesh_builder, "build_solver_mesh", fake_build_solver_mesh)

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()

        reduced = _complete_job("reduced", request=request)
        reduced["task_metadata"]["symmetry"] = {
            "requested": "auto",
            "resolved_quadrants": 1,
        }
        store.create_job(reduced)
        # No recorded resolution: a v1 row, whose declared domain is the one v1
        # meshed. Leave it alone rather than assuming a full domain for it.
        store.create_job(_complete_job("unrecorded", request=request))

        for job_id in ("reduced", "unrecorded"):
            status, _raw, headers = await _request_with_headers(
                app, "GET", f"/api/mesh-artifact/{job_id}"
            )
            assert status == 200
            assert headers["x-wg2-mesh-regenerated"] == "1"

        assert rebuilt_quadrants == [1.0, 1234.0]
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize('sizes,depth,contract,stored,status,panel', [
    *((sizes, 90, None, False, status, panel)
      for sizes, status in (([20,24,28,32], 410), ([20,20], 200), ([-1,0], 200))
      for panel in ('front_resolution', 'back_resolution')),
    # These never look at either panel's sizes.
    ([20,24],0,None,False,200,'front_resolution'),
    ([20,24],90,'per-quadrant-v1',False,200,'front_resolution'),
    ([20,24],90,None,True,200,'front_resolution'),
])
def test_mesh_regeneration_guards_legacy_quadrant_resolution_semantics(
    tmp_path, monkeypatch, sizes, depth, contract, stored, status, panel,
) -> None:
    import server.mesh.builder as mesh_builder

    body = _solve_body(delay_ms=0)
    request = SolveRequest.model_validate({**body, 'design': {
        **body['design'], 'enclosure': {'depth':depth, panel:sizes},
    }})
    calls = []

    async def fake_build(design, options, *, force_rebuild=False, cancel_cb=None, progress_cb=None):
        calls.append(design)
        return {'msh_text':'regenerated'}

    monkeypatch.setattr(mesh_builder, 'build_solver_mesh', fake_build)

    async def scenario():
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()
        row = _complete_job('legacy-resolution', request=request, mesh_discarded=not stored)
        if stored:
            row['task_metadata']['rating'] = 5
        row['task_metadata']['symmetry'] = {'resolved_quadrants':1}
        if contract:
            row['task_metadata']['enclosure_resolution_contract'] = contract
        store.create_job(row)
        if stored:
            store.store_mesh_artifact('legacy-resolution', 'original')
        actual, raw, headers = await _request_with_headers(app, 'GET', '/api/mesh-artifact/legacy-resolution')
        assert actual == status
        if status == 410:
            assert 'used only the first front/back value' in json.loads(raw)['detail']
            assert calls == []
            assert 'x-wg2-mesh-regenerated' not in headers
        elif stored:
            assert raw == b'original'
            assert calls == []
        else:
            assert len(calls) == 1
            assert calls[0].root.mesh.quadrants.constant_value() == 1
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_discarded_mesh_without_stored_design_remains_gone(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()
        store.create_job(_complete_job("no-design", stored_design=False))

        status, raw, headers = await _request_with_headers(
            app, "GET", "/api/mesh-artifact/no-design"
        )
        assert status == 410
        assert "no design was stored" in json.loads(raw)["detail"]
        assert "x-wg2-mesh-regenerated" not in headers
        assert store.get_mesh_artifact("no-design") is None
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_a_discarded_imported_mesh_is_never_rebuilt_from_its_stored_design(tmp_path: Path, monkeypatch) -> None:
    """An imported run can keep a design that reopens; it is not what was solved."""

    from server.jobs.design_availability import resolve_job_design
    from server.mesh import builder

    async def build(*_args, **_kwargs):
        pytest.fail("a design is not the mesh of an imported run")

    monkeypatch.setattr(builder, "build_solver_mesh", build)

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()
        job = _complete_job("imported-run")
        assert resolve_job_design(job["script_snapshot"]).reopenable
        job["config_json"] = {"geometry": {"type": "imported", "ingest_id": "wgi_gone"}}
        store.create_job(job)

        status, raw, headers = await _request_with_headers(app, "GET", "/api/mesh-artifact/imported-run")
        assert status == 410
        assert "solved from imported geometry" in json.loads(raw)["detail"]
        assert "x-wg2-mesh-regenerated" not in headers
        assert store.get_mesh_artifact("imported-run") is None
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_dryrun_submit_is_rejected_when_guard_is_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("WG2_ENABLE_DRYRUN", raising=False)

    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        status, raw = await _request(app, "POST", "/api/solve", body=_solve_body())
        assert status == 503
        failure = json.loads(raw)
        assert "WG2_ENABLE_DRYRUN=1" in failure["detail"]
        blocker = failure["error"]["details"]["blocker"]
        assert blocker["engine"] == "dryrun"
        assert blocker["message"] == failure["detail"]
        assert failure["error"] == {
            "schema_version": 1,
            "code": "engine_unavailable",
            "stage": "submission",
            "message": failure["detail"],
            "retryable": False,
            "details": {"blocker": blocker},
            "client_request_id": None,
        }
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_metadata_patch_maps_malformed_stored_merge_shape_to_422(tmp_path: Path) -> None:
    async def scenario() -> None:
        app = create_app(data_dir=tmp_path)
        store = app.state.jobs_runtime.store
        store.initialize()
        now = "2026-08-12T00:00:00"
        store.create_job(
            {
                "id": "imported",
                "status": "complete",
                "created_at": now,
                "updated_at": now,
                "queued_at": now,
                "completed_at": now,
                "progress": 1.0,
                "stage": "complete",
                "stage_message": "complete",
                "config_json": {"design": {"formula": "OSSE", "L": 120}},
                "config_summary_json": {"formula_type": "OSSE"},
                "task_metadata": {"exported_files": "not-a-list"},
            }
        )

        status, raw = await _request(
            app,
            "PATCH",
            "/api/jobs/imported/metadata",
            body={"exported_files": ["fixed.step"]},
        )

        assert status == 422
        assert json.loads(raw) == {
            "detail": "WG could not finish this request and has recorded the problem."
        }
        await app.state.jobs_runtime.shutdown()

    asyncio.run(scenario())


def test_completed_fem_job_status_and_list_preserve_solve_path(tmp_path):
    paths = {'first-fem': 'interior-fem', 'second-fem': 'coupled-fem-bem'}

    async def scenario():
        app = create_app(data_dir=tmp_path)
        runtime = app.state.jobs_runtime
        runtime.store.initialize()
        for job_id, solve_path in paths.items():
            row = _complete_job(job_id)
            row['task_metadata']['solve_path'] = solve_path
            runtime.store.create_job(row)
        try:
            for job_id, solve_path in paths.items():
                status, raw = await _request(app, 'GET', f'/api/status/{job_id}')
                assert status == 200
                assert json.loads(raw)['solve_path'] == solve_path
            status, raw = await _request(app, 'GET', '/api/jobs')
            assert status == 200
            assert {item['id']: item['solve_path'] for item in json.loads(raw)['items']} == paths
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("state", ["unavailable", "unprepared", "disabled"])
def test_retry_saved_beat_metal_preserves_engine_blocker(tmp_path, state):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from server.jobs.runtime import JobRuntime
    from server.jobs.store import JobStore
    from server.tests.test_engine_policy import info, registry, request

    engines = registry(info("beat-metal", state), info("beat-cpu"))
    store = JobStore(tmp_path / "jobs.db")
    runtime = JobRuntime(store, engine_registry=engines)
    app = FastAPI()
    app.include_router(create_jobs_router(runtime))
    saved_request = request("parametric")
    with TestClient(app) as client:
        store.create_job(_complete_job("saved-metal", request=saved_request))
        plan = client.post("/api/solve/plan", json=saved_request.model_dump(mode="json"))
        retry = client.post("/api/jobs/saved-metal/retry")
        assert retry.status_code == 503
        error = retry.json()["error"]
        assert error["stage"] == "retry"
        blocker = error["details"]["blocker"]
        assert blocker == plan.json()["readiness"]
        assert blocker["engine"] == "beat-metal"
        prepare = next((r for r in blocker["remedies"] if r["kind"] == "prepare"), None)
        assert bool(prepare) == (state != "unavailable")
        if prepare:
            assert bool(prepare["disabled_reason"]) == (state == "disabled")
        assert store.list_jobs()[1] == 1

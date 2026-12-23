"""POST /api/solver-mesh: the viewport's window onto the real solver artifact."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from server.design.schema import DesignConfig
from server.engines.registry import EngineInfo, EngineRegistry
from server.jobs.mesh_preview import mount_solver_mesh, solver_mesh_response
from server.jobs.models import SolveOptions, SolveRequest
from server.jobs.operation_progress import mount_operation_progress
from server.jobs.runtime.core import (
    EngineUnavailableError,
    SymmetryValidationError,
    _execution_request,
    resolve_submission,
)
from server.mesh import builder as mesh_builder
from server.mesh.builder import clear_solver_mesh_cache


async def _preview_response(*args, **kwargs):
    return await solver_mesh_response(
        *args, engine_registry=EngineRegistry(detector=lambda: []), **kwargs
    )


def test_request_stages_wait_for_validation_and_finish_on_cache_hits(monkeypatch):
    import httpx2 as httpx

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        checking, checked = asyncio.Event(), asyncio.Event()
        calls = []

        async def worker(*args, **kwargs):
            entered.set()
            await release.wait()
            return await _stub_worker(calls)(*args, **kwargs)

        async def advisory(*_args):
            checking.set()
            await checked.wait()

        monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
        monkeypatch.setattr(mesh_builder, "_preview_wall_advisory", advisory)
        app = FastAPI()
        mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
        mount_operation_progress(app)
        key = str(uuid4())
        body = {"design": _rosse().model_dump(mode="json")}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            pending = asyncio.create_task(client.post("/api/solver-mesh", json=body, headers={"X-WG-Operation-Id": key}))
            await asyncio.wait_for(entered.wait(), 2)
            path = f"/api/operation-progress/{key}"
            assert (await client.get(path)).json() == {"stages": ["resolve"], "total": 4}
            release.set()
            await asyncio.wait_for(checking.wait(), 2)
            assert (await client.get(path)).json() == {"stages": ["resolve", "mesh"], "total": 4}
            checked.set()
            first = await pending
            final = {"stages": ["resolve", "mesh", "check", "publish"], "total": 4}
            assert json.loads(first.headers["X-WG-Operation-Stages"]) == final
            assert (await client.get(path)).json() == final
            cached = await client.post("/api/solver-mesh", json=body, headers={"X-WG-Operation-Id": str(uuid4())})
            ordinary = await client.post("/api/solver-mesh", json=body)
            assert json.loads(cached.headers["X-WG-Operation-Stages"]) == final
            assert cached.json() == ordinary.json()
            cold = first.json()
            cold["stats"]["mesh_cache_hit"] = True
            assert cold == cached.json()
            assert calls == [1]

    clear_solver_mesh_cache()
    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize("outcome", ["refusal", "Stop", "disconnect"])
def test_request_stage_cleanup_keeps_queued_build_cancellation_independent(monkeypatch, outcome):
    import httpx2 as httpx
    from server.jobs.request_cancellation import RequestCancellation

    watchers = []
    original = RequestCancellation.__init__

    def capture(self, *args, **kwargs):
        original(self, *args, **kwargs)
        watchers.append(self)

    monkeypatch.setattr(RequestCancellation, "__init__", capture)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def worker(*args, **kwargs):
            entered.set()
            await release.wait()
            kwargs["cancel_cb"]()
            if outcome == "refusal":
                raise ValueError("The mouth needs more space. Increase the mouth size.")
            return await _stub_worker([])(*args, **kwargs)

        monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
        monkeypatch.setattr(mesh_builder, "_preview_wall_advisory", _no_advisory)
        app = FastAPI()
        mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
        mount_operation_progress(app)
        body = {"design": _rosse().model_dump(mode="json")}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            first = asyncio.create_task(client.post("/api/solver-mesh", json=body, headers={"X-WG-Operation-Id": str(uuid4())}))
            await asyncio.wait_for(entered.wait(), 2)
            if outcome == "refusal":
                release.set()
                assert (await first).status_code == 422
            else:
                key = str(uuid4())
                second = asyncio.create_task(client.post("/api/solver-mesh", json=body, headers={"X-WG-Operation-Id": key}))
                for _ in range(100):
                    if len(watchers) == 2:
                        break
                    await asyncio.sleep(0.001)
                assert len(watchers) == 2
                if outcome == "Stop":
                    assert (await client.delete(f"/api/operation-progress/{key}")).status_code == 204
                else:
                    # The request watcher raises the same checkpoint exception
                    # on disconnect; exercise it while queued behind another build.
                    watchers[-1].disconnected.set()
                assert (await asyncio.wait_for(second, 2)).status_code == 499
                assert not first.done()
                release.set()
                assert (await first).status_code == 200
            await asyncio.wait_for(asyncio.gather(*(w.watcher for w in watchers), return_exceptions=True), 1)
            assert all(w.watcher.done() for w in watchers)
            assert mesh_builder._solver_mesh_cache._builds == {}

    clear_solver_mesh_cache()
    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


async def _no_advisory(*_args):
    pass


def test_strict_crossing_refusal_keeps_guidance_in_http_and_job_failures(monkeypatch):
    from server.jobs.runtime.core import _failure_message
    from server.preview.errors import public_error_message

    async def crossing_worker(*args, **kwargs):
        result = await _stub_worker([])(*args, **kwargs)
        result["integrity"].update(valid=False, self_intersection={
            "checked": True, "proper_crossing_count": 2, "coplanar_overlap_count": 1,
        })
        return result

    monkeypatch.setattr(mesh_builder, "run_mesh_build", crossing_worker)
    clear_solver_mesh_cache()

    async def scenario():
        with pytest.raises(RuntimeError) as failed:
            await mesh_builder.build_solver_mesh(_rosse(), {"mesh_validation_mode": "strict"})
        expected = str(failed.value)
        assert "3 self-intersecting triangle pairs" in expected
        assert mesh_builder.SELF_INTERSECTION_REMEDY in expected
        assert _failure_message(failed.value) == expected
        with pytest.raises(HTTPException) as refused:
            await _preview_response(_rosse(), "auto", options=SolveOptions(mesh_validation_mode="strict"))
        assert refused.value.status_code == 422
        assert refused.value.detail == expected
        assert public_error_message(RuntimeError("private worker detail"), domain_values=False) is None

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def test_overlapping_mesh_misses_share_build_but_keep_request_validation(monkeypatch):
    calls = []
    monkeypatch.setattr(mesh_builder, "_preview_wall_advisory", _no_advisory)

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def worker(*args, **kwargs):
            entered.set()
            await release.wait()
            result = await _stub_worker(calls)(*args, **kwargs)
            result["integrity"]["self_intersection"] = {"checked": True}
            return result

        monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
        first = asyncio.create_task(mesh_builder.build_solver_mesh(_rosse(), {"mesh_validation_mode": "off"}))
        await entered.wait()
        second = asyncio.create_task(mesh_builder.build_solver_mesh(_rosse(), {"mesh_validation_mode": "strict"}))
        await asyncio.sleep(0)
        release.set()
        a, b = await asyncio.gather(first, second)
        assert calls == [1]
        assert not a["stats"]["mesh_cache_hit"] and b["stats"]["mesh_cache_hit"]
        assert a["stats"]["mesh_validation_mode"] == "off"
        assert b["stats"]["mesh_validation_mode"] == "strict"
        a["stats"]["warnings"].append("request-only")
        assert "request-only" not in b["stats"]["warnings"]
        await mesh_builder.build_solver_mesh(_rosse(), {}, force_rebuild=True)
        assert calls == [1, 1]

    clear_solver_mesh_cache()
    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize("cancel_builder", [False, True])
def test_mesh_build_waiters_keep_independent_cancellation(monkeypatch, cancel_builder):
    from server.jobs.request_cancellation import ClientDisconnected

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        cancelled = False
        calls = []

        def check():
            if cancelled:
                raise ClientDisconnected()

        async def worker(*args, **kwargs):
            entered.set()
            await release.wait()
            if kwargs.get("cancel_cb"):
                kwargs["cancel_cb"]()
            return await _stub_worker(calls)(*args, **kwargs)

        async def advisory(*_args):
            pass

        monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
        monkeypatch.setattr(mesh_builder, "_preview_wall_advisory", advisory)
        first = asyncio.create_task(mesh_builder.build_solver_mesh(_rosse(), {}, cancel_cb=check if cancel_builder else None))
        await entered.wait()
        second = asyncio.create_task(mesh_builder.build_solver_mesh(_rosse(), {}, cancel_cb=None if cancel_builder else check))
        await asyncio.sleep(0)
        cancelled = True
        if cancel_builder:
            release.set()
            with pytest.raises(ClientDisconnected):
                await first
            assert (await second)["stats"]["mesh_cache_hit"] is False
        else:
            with pytest.raises(ClientDisconnected):
                await asyncio.wait_for(second, 1)
            assert not first.done()
            release.set()
            assert (await first)["stats"]["mesh_cache_hit"] is False
        assert calls == [1]
        assert mesh_builder._solver_mesh_cache._builds == {}

    clear_solver_mesh_cache()
    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def _rosse(**extra: Any) -> DesignConfig:
    """Circular R-OSSE: resolves to a quarter domain (see test_symmetry.py)."""

    return DesignConfig.model_validate(
        {
            "formula": "R-OSSE",
            "R": 150,
            "r0": 12.7,
            "a": 60,
            "a0": 15.5,
            **extra,
        }
    )


STUB_MSH = "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n"


@pytest.mark.parametrize("error_type", ["ConfigError", "MesherError"])
def test_mesher_refusals_return_422_with_the_readable_message(monkeypatch, error_type):
    from hornlab_mesher.config_parser import ConfigError
    from hornlab_mesher.mesher import MesherError

    message = "The enclosure leaves 0.00 mm of baffle beside the mouth on the top; set the top margin to at least 0.1 mm."
    error = {"ConfigError": ConfigError, "MesherError": MesherError}[error_type]

    async def refuse(*args, **kwargs):
        raise error(message)

    monkeypatch.setattr(mesh_builder, "build_solver_mesh", refuse)
    app = FastAPI()
    mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
    with TestClient(app) as client:
        response = client.post("/api/solver-mesh", json={"design": _rosse().model_dump(mode="json")})
    assert response.status_code == 422
    assert response.json()["detail"] == message


def _stub_worker(calls: list[int]):
    async def worker(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        return {
            "msh_text": STUB_MSH,
            "stats": {
                "triangle_count": 4,
                "vertex_count": 4,
                "warnings": [],
            },
            "integrity": {"valid": True},
            "metadata": {},
        }

    return worker


def test_parametric_limit_reports_facts_and_accepts_the_same_cached_mesh(monkeypatch):
    from server.mesh.builder import MAX_SOLVER_MESH_ARTIFACT_TRIANGLES

    calls = []

    async def worker(*args, **kwargs):
        result = await _stub_worker(calls)(*args, **kwargs)
        result["stats"]["triangle_count"] = MAX_SOLVER_MESH_ARTIFACT_TRIANGLES + 1
        return result

    monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
    clear_solver_mesh_cache()
    app = FastAPI()
    mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
    try:
        with TestClient(app) as client:
            body = {"design": _rosse().model_dump(mode="json")}
            refused = client.post("/api/solver-mesh", json=body)
            assert refused.status_code == 409
            facts = refused.json()["detail"]
            assert facts["code"] == "mesh_too_large"
            assert (facts["triangles"], facts["limit"]) == (MAX_SOLVER_MESH_ARTIFACT_TRIANGLES + 1, MAX_SOLVER_MESH_ARTIFACT_TRIANGLES)
            accepted = client.post("/api/solver-mesh", json={**body, "options": {
                "mesh_limit_override": True, "mesh_limit_override_key": facts["mesh_cache_key"],
            }})
            assert accepted.status_code == 200
            assert accepted.json()["stats"]["mesh_cache_hit"] is True
            assert len(calls) == 1
            again = client.post("/api/solver-mesh", json=body)
            assert again.status_code == 409
            changed = client.post("/api/solver-mesh", json={**body, "symmetry": "full", "options": {
                "mesh_limit_override": True, "mesh_limit_override_key": facts["mesh_cache_key"],
            }})
            assert changed.status_code == 409
    finally:
        clear_solver_mesh_cache()


def test_parametric_memory_refusal_returns_plain_words(monkeypatch):
    from server.mesh.errors import SolverMemoryTooLarge

    async def refuse(*_args, **_kwargs):
        raise SolverMemoryTooLarge("developer-only memory details")

    monkeypatch.setattr(mesh_builder, "build_solver_mesh", refuse)
    app = FastAPI()
    mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
    with TestClient(app) as client:
        response = client.post("/api/solver-mesh", json={"design": _rosse().model_dump(mode="json")})
    assert response.status_code == 422
    assert response.json()["detail"] == SolverMemoryTooLarge.USER_MESSAGE


def test_parametric_choice_key_matches_the_actual_solve_geometry(monkeypatch):
    from server.mesh.builder import MAX_SOLVER_MESH_ARTIFACT_TRIANGLES

    calls = []

    async def worker(*args, **kwargs):
        result = await _stub_worker(calls)(*args, **kwargs)
        result["stats"]["triangle_count"] = MAX_SOLVER_MESH_ARTIFACT_TRIANGLES + 1
        return result

    registry = EngineRegistry(
        detector=lambda: [EngineInfo("bempp", True, "test", "test")],
        factory=lambda _name: object(),
    )
    monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
    clear_solver_mesh_cache()

    async def scenario():
        design = _rosse(mesh={"wall_thickness": 0})
        options = SolveOptions(engine="bempp")
        with pytest.raises(HTTPException) as refused:
            await solver_mesh_response(design, None, options=options, engine_registry=registry)
        key = refused.value.detail["mesh_cache_key"]
        options = options.model_copy(update={"mesh_limit_override": True, "mesh_limit_override_key": key})
        request = SolveRequest.model_validate({"design": design, "options": options})
        resolved = await resolve_submission(request, registry)
        execution = _execution_request(
            resolved.request, resolved_quadrants=resolved.symmetry_metadata["resolved_quadrants"],
        )
        accepted = await mesh_builder.build_solver_mesh(execution.design, execution.options)
        assert accepted["stats"]["mesh_cache_key"] == key
        assert accepted["stats"]["mesh_cache_hit"] is True
        assert len(calls) == 1

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def test_missing_memory_forecast_does_not_show_developer_details(monkeypatch, caplog):
    from server.mesh.errors import MesherEstimateUnavailable

    async def refuse(*_args, **_kwargs):
        raise MesherEstimateUnavailable("internal estimate missing")

    monkeypatch.setattr(mesh_builder, "build_solver_mesh", refuse)
    app = FastAPI()
    mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
    with caplog.at_level("ERROR"), TestClient(app) as client:
        response = client.post("/api/solver-mesh", json={"design": _rosse().model_dump(mode="json")})
    assert response.status_code == 422
    assert response.json()["detail"] == MesherEstimateUnavailable.USER_MESSAGE
    assert "internal estimate missing" in caplog.text


def test_response_shape_cut_planes_and_cache_key_stability(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker(calls))
    clear_solver_mesh_cache()

    async def scenario() -> None:
        first = await _preview_response(_rosse(), "auto")
        assert first["msh_text"] == STUB_MSH
        assert first["stats"]["triangle_count"] == 4
        assert first["stats"]["vertex_count"] == 4
        assert first["stats"]["warnings"] == []
        assert first["stats"]["mesh_cache_hit"] is False
        assert isinstance(first["stats"]["mesh_cache_key"], str)
        assert len(first["stats"]["mesh_cache_key"]) == 64
        # Circular R-OSSE resolves to the quarter domain: both origin cuts.
        assert first["quadrants"] == 1
        assert first["cut_planes"] == ["x0", "y0"]

        second = await _preview_response(_rosse(), "auto")
        assert second["stats"]["mesh_cache_key"] == first["stats"]["mesh_cache_key"]
        assert second["stats"]["mesh_cache_hit"] is True

        # Frequency edits act after mesh generation and must be cache hits.
        frequency_edit = await _preview_response(
            _rosse(simulation={"f1": 500, "f2": 5_000, "num_frequencies": 20}),
            "auto",
        )
        assert (
            frequency_edit["stats"]["mesh_cache_key"]
            == first["stats"]["mesh_cache_key"]
        )
        assert frequency_edit["stats"]["mesh_cache_hit"] is True

        # A geometry edit is a different artifact.
        geometry_edit = await _preview_response(_rosse(R=170), "auto")
        assert (
            geometry_edit["stats"]["mesh_cache_key"]
            != first["stats"]["mesh_cache_key"]
        )

    try:
        asyncio.run(scenario())
        assert len(calls) == 2
    finally:
        clear_solver_mesh_cache()


def test_requested_domain_follows_the_solve_symmetry_mode(monkeypatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker(calls))
    clear_solver_mesh_cache()

    async def scenario() -> None:
        full = await _preview_response(_rosse(), "full")
        assert full["quadrants"] == 1234
        assert full["cut_planes"] == []

        half = await _preview_response(_rosse(), "half_xz")
        assert half["quadrants"] == 12
        assert half["cut_planes"] == ["y0"]

        # Invalid forced symmetry previews the valid automatic domain.
        refused = await _preview_response(
            _rosse(
                enclosure={
                    "depth": 60,
                    "space_l": 20,
                    "space_r": 30,
                    "space_t": 25,
                    "space_b": 25,
                }
            ),
            "quarter",
        )
        assert refused["quadrants"] == 12
        assert "model does not have the mirror planes" in refused["plan"]["refusal"]
        assert refused["msh_text"] == STUB_MSH

    try:
        asyncio.run(scenario())
        # Full, half_xz, and the asymmetric enclosure are distinct artifacts.
        assert len(calls) == 3
    finally:
        clear_solver_mesh_cache()


def test_disconnect_flag_abandons_the_build_as_499(monkeypatch) -> None:
    async def worker(fn, design_dump, *args: Any, cancel_cb, **kwargs: Any):
        # Yield so the disconnect watcher task gets its first poll in, the way
        # a real build yields by running on the worker thread.
        await asyncio.sleep(0.01)
        cancel_cb()
        raise AssertionError("cancel checkpoint should have raised")

    monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
    clear_solver_mesh_cache()

    async def scenario() -> None:
        async def already_gone() -> bool:
            return True

        with pytest.raises(HTTPException) as refusal:
            await _preview_response(_rosse(), "auto", already_gone)
        assert refusal.value.status_code == 499

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def test_real_build_returns_a_parseable_reduced_artifact() -> None:
    pytest.importorskip("gmsh")
    pytest.importorskip("hornlab_mesher")
    from server.solver.beat_adapter.mesh import read_surface

    clear_solver_mesh_cache()

    async def scenario() -> None:
        response = await _preview_response(_rosse(), "auto")
        surface = read_surface(response["msh_text"])
        assert len(surface.faces) == response["stats"]["triangle_count"] > 0
        assert 2 in surface.tags  # the driven throat
        assert response["cut_planes"] == ["x0", "y0"]
        # The artifact entered the shared cache under the solve's own key.
        again = await _preview_response(_rosse(), "auto")
        assert again["stats"]["mesh_cache_hit"] is True
        assert (
            again["stats"]["mesh_cache_key"] == response["stats"]["mesh_cache_key"]
        )
        assert again["msh_text"] == response["msh_text"]

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize(
    ("design_extra", "options", "quadrants", "wall"),
    [
        ({}, {"ground_plane": {"enabled": True, "axis": "y", "height_m": 1.0}}, 14, 5),
        ({"simulation": {"sim_type": "infinite-baffle"}}, {"engine": "bempp"}, 1234, None),
        ({"mesh": {"wall_thickness": 0}}, {"engine": "bempp"}, 1, 5),
        ({}, {"engine": "bempp", "mesh_validation_mode": "off"}, 1, 5),
        ({}, {"engine": "bempp", "accuracy": "accurate"}, 1, 5),
    ],
)
def test_preview_builds_the_solve_execution_geometry_and_reuses_its_cache(
    monkeypatch, design_extra, options, quadrants, wall,
) -> None:
    seen = []
    stub = _stub_worker([])

    async def worker(fn, design_dump, **kwargs):
        seen.append(DesignConfig.model_validate(design_dump))
        return await stub(fn, design_dump, **kwargs)

    registry = EngineRegistry(
        detector=lambda: [EngineInfo(
            "bempp", True, "test", "test",
            mountings=("free-standing", "infinite-baffle", "ground-plane"),
            ground_plane_axes=("x", "y", "z"),
        )],
        factory=lambda name: object(),
    )
    monkeypatch.setattr(mesh_builder, "run_mesh_build", worker)
    clear_solver_mesh_cache()

    async def scenario():
        request = SolveRequest.model_validate({"design": _rosse(**design_extra), "options": options})
        resolved = await resolve_submission(request, registry)
        execution = _execution_request(resolved.request, resolved_quadrants=quadrants)
        preview = await solver_mesh_response(
            request.design, None, options=request.options, engine_registry=registry,
        )
        assert preview["quadrants"] == resolved.symmetry_metadata["resolved_quadrants"] == quadrants
        assert seen == [execution.design]
        thickness = seen[0].root.mesh.wall_thickness
        assert (thickness.constant_value() if thickness is not None else None) == wall
        assert preview["plan"]["engine"] == resolved.engine_name
        assert preview["plan"]["adjustments"] == resolved.symmetry_metadata["solver_plan"].get("adjustments", [])
        # The actual solve adapter calls this builder with these execution inputs.
        solved = await mesh_builder.build_solver_mesh(execution.design, execution.options)
        assert solved["stats"]["mesh_cache_hit"] is True
        assert solved["stats"]["mesh_cache_key"] == preview["stats"]["mesh_cache_key"]
        assert len(seen) == 1
        assert request.design == _rosse(**design_extra)  # no mutation of the source

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize("engine", ["auto", "bempp", "dryrun", "beat-cpu"])
@pytest.mark.parametrize("accuracy", ["fast", "accurate"])
def test_unavailable_engine_refuses_solve_but_keeps_preview(monkeypatch, engine, accuracy):
    registry = EngineRegistry(detector=lambda: [])
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()

    async def scenario():
        request = SolveRequest.model_validate({
            "design": _rosse(), "options": {"engine": engine, "accuracy": accuracy},
        })
        with pytest.raises(EngineUnavailableError):
            await resolve_submission(request, registry)
        preview = await solver_mesh_response(
            request.design, None, options=request.options, engine_registry=registry,
        )
        assert preview["quadrants"] == 1
        assert preview["msh_text"] == STUB_MSH
        assert preview["plan"]["refusal"]
        if engine == "bempp":
            assert preview["plan"]["adjustments"][0]["effective_mm"] == 5

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def test_unavailable_bempp_still_applies_infinite_baffle_domain(monkeypatch):
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()
    try:
        preview = asyncio.run(solver_mesh_response(
            _rosse(simulation={"sim_type": "infinite-baffle"}), None,
            options=SolveOptions(engine="bempp"),
            engine_registry=EngineRegistry(detector=lambda: []),
        ))
        assert preview["quadrants"] == 1234
        assert preview["cut_planes"] == []
        assert preview["plan"]["adjustments"] == []
    finally:
        clear_solver_mesh_cache()


def test_legacy_body_and_nested_solve_options_reach_the_route(monkeypatch):
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()
    app = FastAPI()
    mount_solver_mesh(app, EngineRegistry(detector=lambda: []))
    try:
        with TestClient(app) as client:
            design = _rosse().model_dump(mode="json")
            legacy = client.post("/api/solver-mesh", json={"design": design, "symmetry": "full"})
            assert legacy.status_code == 200
            assert legacy.json()["quadrants"] == 1234
            default = client.post("/api/solver-mesh", json={"design": design})
            assert default.status_code == 200
            assert default.json()["quadrants"] == 1
            nested = client.post("/api/solver-mesh", json={
                "design": design, "options": {"engine": "bempp", "symmetry": "half_yz"},
            })
            assert nested.status_code == 200
            assert nested.json()["quadrants"] == 14
            assert nested.json()["plan"]["adjustments"][0]["effective_mm"] == 5
    finally:
        clear_solver_mesh_cache()


def test_real_bempp_preview_contains_the_defaulted_wall_mesh():
    pytest.importorskip("gmsh")
    pytest.importorskip("hornlab_mesher")
    clear_solver_mesh_cache()
    registry = EngineRegistry(detector=lambda: [])

    async def scenario():
        defaulted = await solver_mesh_response(
            _rosse(mesh={"wall_thickness": 0}), None,
            options=SolveOptions(engine="bempp"), engine_registry=registry,
        )
        explicit = await solver_mesh_response(
            _rosse(mesh={"wall_thickness": 5}), None,
            options=SolveOptions(engine="bempp"), engine_registry=registry,
        )
        bare = await solver_mesh_response(
            _rosse(mesh={"wall_thickness": 0}), None,
            options=SolveOptions(), engine_registry=registry,
        )
        assert defaulted["msh_text"] == explicit["msh_text"]
        assert explicit["stats"]["mesh_cache_hit"] is True
        assert defaulted["stats"]["mesh_cache_key"] == explicit["stats"]["mesh_cache_key"]
        assert defaulted["stats"]["mesh_cache_key"] != bare["stats"]["mesh_cache_key"]
        # A closed wall contributes outer and rim triangles absent from the shell.
        assert defaulted["stats"]["triangle_count"] > bare["stats"]["triangle_count"]
        assert defaulted["plan"]["adjustments"][0]["effective_mm"] == 5
        assert explicit["plan"]["adjustments"] == []

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


def test_unavailable_auto_engine_still_resolves_floor_domain(monkeypatch):
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()
    try:
        preview = asyncio.run(solver_mesh_response(
            _rosse(), None,
            options=SolveOptions(ground_plane={"enabled": True, "axis": "y"}),
            engine_registry=EngineRegistry(detector=lambda: []),
        ))
        assert preview["quadrants"] == 14
        assert preview["cut_planes"] == ["x0"]
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize(
    ("design_extra", "options", "reason", "quadrants"),
    [
        ({}, {"accuracy": "accurate", "ground_plane": {"enabled": True}}, "cannot solve above a rigid ground plane", 14),
        ({}, {"accuracy": "accurate", "symmetry": "half_xz"}, "does not support the xz half symmetry", 12),
        ({"simulation": {"sim_type": "infinite-baffle"}}, {"accuracy": "accurate"}, "cannot solve a coupled infinite baffle", 1),
        ({}, {"symmetry": "quarter", "ground_plane": {"enabled": True}}, "ground plane", 14),
        ({"simulation": {"sim_type": "infinite-baffle"}}, {"ground_plane": {"enabled": True}}, "two different half-space boundaries", 1234),
        ({}, {"engine": "beat-metal", "ground_plane": {"enabled": True}}, "cannot solve above a rigid ground plane", 14),
        ({"simulation": {"sim_type": "infinite-baffle"}}, {"engine": "beat-metal"}, "cannot solve a coupled infinite baffle", 1),
        ({"simulation": {"sim_type": "infinite-baffle"}}, {"engine": "bempp", "symmetry": "quarter"}, "requires Full symmetry", 1234),
        ({}, {"engine": "beat-metal", "symmetry": "half_xz"}, "does not support the xz half symmetry", 12),
    ],
)
def test_geometry_refusals_still_preview_mesh_and_reason(monkeypatch, design_extra, options, reason, quadrants):
    registry = EngineRegistry(
        detector=lambda: [EngineInfo(
            "beat-metal", True, "test", "test", symmetry_domains=("full", "half-yz", "quarter"),
        ), EngineInfo(
            "bempp", True, "test", "test",
            mountings=("free-standing", "infinite-baffle", "ground-plane"),
        )],
        factory=lambda name: object(),
    )
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()

    async def scenario():
        request = SolveRequest.model_validate({"design": _rosse(**design_extra), "options": options})
        with pytest.raises(SymmetryValidationError) as refused:
            await resolve_submission(request, registry)
        assert reason in str(refused.value)
        preview = await solver_mesh_response(
            request.design, None, options=request.options, engine_registry=registry,
        )
        assert preview["msh_text"] == STUB_MSH
        assert preview["stats"]["triangle_count"] == 4
        assert preview["quadrants"] == quadrants
        assert preview["plan"]["refusal"] == str(refused.value)

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize("options", [
    {"engine": "auto", "ground_plane": {"enabled": True}},
    {"engine": "bempp", "ground_plane": {"enabled": True}},
    {"engine": "auto", "accuracy": "accurate", "ground_plane": {"enabled": True}},
    {"engine": "auto", "accuracy": "accurate", "symmetry": "half_xz"},
    {"engine": "beat-metal", "accuracy": "accurate", "ground_plane": {"enabled": True}},
    {"engine": "beat-metal", "accuracy": "accurate", "symmetry": "half_xz"},
    {"engine": "dryrun"},
])
def test_unavailable_engine_plan_solve_and_mesh_preview_share_the_blocker(tmp_path, options):
    from server.jobs.api import create_jobs_router
    from server.jobs.runtime.core import JobRuntime
    from server.jobs.store import JobStore

    registry = EngineRegistry(detector=lambda: [])
    runtime = JobRuntime(JobStore(tmp_path / "jobs.sqlite"), engine_registry=registry)
    app = FastAPI()
    app.include_router(create_jobs_router(runtime))
    request = SolveRequest.model_validate({"design": _rosse(), "options": options})
    preview = asyncio.run(resolve_submission(request, registry, preview=True))
    blocker = preview.symmetry_metadata["solver_plan"]["readiness"]
    with TestClient(app) as client:
        body = request.model_dump(mode="json")
        solve = client.post("/api/solve", json=body)
        plan = client.post("/api/solve/plan", json=body)
    assert solve.status_code == 503
    assert solve.json()["error"]["details"]["blocker"] == blocker
    assert solve.json()["detail"] == blocker["message"]
    assert plan.status_code == 200
    assert plan.json()["readiness"] == blocker
    assert plan.json()["engine_substitution"] is None
    assert blocker["code"] == "engine_unavailable"
    assert preview.symmetry_metadata["solver_plan"]["refusal"] == blocker["message"]


def test_validation_mode_rechecks_cached_mesh_without_rebuilding(monkeypatch):
    calls = []
    worker = _stub_worker(calls)

    async def invalid_worker(*args, **kwargs):
        result = await worker(*args, **kwargs)
        result["integrity"]["valid"] = False
        return result

    monkeypatch.setattr(mesh_builder, "run_mesh_build", invalid_worker)
    clear_solver_mesh_cache()

    async def scenario():
        warned = await _preview_response(_rosse(), "auto", options=SolveOptions(mesh_validation_mode="warn"))
        with pytest.raises(HTTPException) as refused:
            await _preview_response(_rosse(), "auto", options=SolveOptions(mesh_validation_mode="strict"))
        assert refused.value.status_code == 422
        assert refused.value.detail == "WG could not finish this request and has recorded the problem."
        repeated = await _preview_response(_rosse(), "auto", options=SolveOptions(mesh_validation_mode="warn"))
        assert repeated["stats"]["mesh_cache_hit"] is True
        assert repeated["stats"]["mesh_cache_key"] == warned["stats"]["mesh_cache_key"]
        assert calls == [1]

    try:
        asyncio.run(scenario())
    finally:
        clear_solver_mesh_cache()


@pytest.mark.parametrize("available", [False, True])
def test_bare_native_bempp_refusal_still_previews_geometry(monkeypatch, available):
    from server.tests.test_native_formulas import design_payload

    design = DesignConfig.model_validate(design_payload("OSSE-AXIAL"))
    monkeypatch.setattr(mesh_builder, "run_mesh_build", _stub_worker([]))
    clear_solver_mesh_cache()
    try:
        preview = asyncio.run(solver_mesh_response(
            design, None, options=SolveOptions(engine="bempp"),
            engine_registry=EngineRegistry(
                detector=lambda: [EngineInfo("bempp", available, "test", "test")],
                factory=lambda name: object(),
            ),
        ))
        assert preview["msh_text"] == STUB_MSH
        reason = "BEMPP requires a closed body"
        assert reason in preview["plan"]["refusal"]
    finally:
        clear_solver_mesh_cache()

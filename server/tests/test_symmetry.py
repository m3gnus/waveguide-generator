from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from server.app import create_app
from server.design.schema import DesignConfig, Expr
from server.engines.dryrun import DryRunEngine
from server.engines.registry import EngineInfo, EngineRegistry
from server.jobs.models import SolveRequest
from server.jobs.runtime import JobRuntime, SymmetryValidationError
from server.jobs.store import JobStore
from server.solver.metal import MetalEngine
from server.solver.symmetry import resolve_symmetry, validate_symmetry_mode


def _rosse(**extra) -> DesignConfig:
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


def _rotated_guiding_curve() -> DesignConfig:
    return DesignConfig.model_validate(
        {
            "formula": "OSSE",
            "L": 120,
            "r0": 12.7,
            "a": 60,
            "a0": 15.5,
            "guiding_curve": {
                "curve_type": 1,
                "width": 40,
                "aspect_ratio": 1.5,
                "distance": 0.5,
                "rotation": 25,
            },
        }
    )


def test_circular_rosse_resolves_to_quarter() -> None:
    resolution = resolve_symmetry(_rosse())
    assert resolution.quadrants == 1
    assert resolution.xz is True
    assert resolution.yz is True
    assert resolution.reasons == {"xz": [], "yz": []}


def test_design_symmetry_endpoint_returns_the_live_resolution(tmp_path: Path) -> None:
    application = create_app(data_dir=tmp_path)
    endpoint = next(
        route.endpoint
        for route in application.routes
        if getattr(route, "path", None) == "/api/design/symmetry"
    )
    response = asyncio.run(endpoint(_rosse()))
    assert response["quadrants"] == 1
    assert response["xz"] is True
    assert response["yz"] is True


def test_rotated_guiding_curve_resolves_full_with_geometric_reasons() -> None:
    resolution = resolve_symmetry(_rotated_guiding_curve())
    assert resolution.quadrants == 1234
    assert resolution.xz is False
    assert resolution.yz is False
    assert "sampled horn surface misses the xz mirror" in resolution.reasons["xz"][0]
    assert "sampled horn surface misses the yz mirror" in resolution.reasons["yz"][0]


def test_vertical_offset_keeps_both_planes() -> None:
    """A rigid +y placement cannot destroy a mirror plane.

    ``_solver_mesher_config`` drops the offset in every domain, so the reduced
    mesh is still cut on y=0 and reconstructs about y=0.  Vetoing the xz plane
    here used to push every vertically offset design onto a half (or full)
    domain that solves to the same answer at two (or four) times the cost.
    """

    resolution = resolve_symmetry(_rosse(mesh={"vertical_offset": 2}))
    assert resolution.quadrants == 1
    assert resolution.xz is True
    assert resolution.yz is True
    assert resolution.reasons == {"xz": [], "yz": []}


@pytest.mark.parametrize("offset", [12.5, -12.5])
def test_either_sign_of_vertical_offset_is_dropped_from_the_quarter_solve_and_cad(offset: float) -> None:
    from server.exports.cad_geometry import cad_mesher_config
    from server.mesh.builder import _solver_mesher_config

    design = _rosse(scale=2, mesh={"vertical_offset": offset})
    resolution = resolve_symmetry(design)
    assert resolution.quadrants == 1
    assert resolution.reasons == {"xz": [], "yz": []}
    # The job runtime writes the resolved domain into the design it builds.
    solved = design.model_copy(deep=True)
    solved.root.mesh.quadrants = Expr(value=float(resolution.quadrants))
    solve = _solver_mesher_config(solved)["mesh"]
    assert (int(solve["quadrants"]), solve["verticalOffset"]) == (1, 0.0)
    assert cad_mesher_config(design)["mesh"]["verticalOffset"] == 0.0
    # The placement stays with the design itself.
    assert design.root.mesh.vertical_offset.value == offset


def test_asymmetric_enclosure_spacing_kills_matching_plane() -> None:
    resolution = resolve_symmetry(
        _rosse(
            enclosure={
                "depth": 60,
                "space_l": 20,
                "space_r": 30,
                "space_t": 25,
                "space_b": 25,
            }
        )
    )
    assert resolution.quadrants == 12
    assert resolution.xz is True
    assert resolution.yz is False
    assert "space_l=20" in resolution.reasons["yz"][0]


@pytest.mark.parametrize(
    "dim_mm, quadrants, rejected",
    [
        ([220, 150, 200, 150], 12, "yz"),
        ([200, 150, 200, 170], 14, "xz"),
        ([200, 150, 200, 150], 1, None),
    ],
)
def test_enclosure_dim_decides_its_plane(dim_mm, quadrants, rejected) -> None:
    """ATH's Mesh.Enclosure.Dim replaces the margins, and the mesher refuses a
    reduced build whose Dim differs across a cut plane: so it must decide the
    plane here, not leave a quarter the mesher then refuses."""

    resolution = resolve_symmetry(_rosse(enclosure={"depth": 60, "dim_mm": dim_mm}))
    assert resolution.quadrants == quadrants
    for plane in ("xz", "yz"):
        assert getattr(resolution, plane) is (plane != rejected)
    if rejected is not None:
        assert resolution.reasons[rejected] == [
            "enclosure Dim +X=220 mm differs from -X=200 mm" if rejected == "yz"
            else "enclosure Dim +Y=150 mm differs from -Y=170 mm"
        ]
        with pytest.raises(ValueError, match="Dim"):
            validate_symmetry_mode("quarter", resolution)


def test_auto_domain_of_an_asymmetric_dim_box_builds() -> None:
    """The domain AUTO picks for an asymmetric Dim box is one the mesher accepts."""

    from hornlab_mesher.config_builder import build_geometry_params
    from server.mesh.builder import _solver_mesher_config

    design = _rosse(enclosure={"depth": 60, "dim_mm": [220, 150, 200, 150]})
    config = _solver_mesher_config(design)
    config["mesh"]["quadrants"] = resolve_symmetry(design).quadrants
    build_geometry_params(config)  # the mesher's reduced-domain Dim guard
    config["mesh"]["quadrants"] = 1
    with pytest.raises(Exception, match="symmetric enclosure Dim"):
        build_geometry_params(config)


def test_wire_answer_keeps_its_six_fields() -> None:
    resolution = resolve_symmetry(_rosse())
    assert list(resolution.as_dict()) == [
        "quadrants", "xz", "yz", "reasons", "tolerance_mm", "relative_tolerance",
    ]
    assert set(resolution.plane_verdicts) == {"x0", "y0"}
    assert all(verdict["accepted"] for verdict in resolution.plane_verdicts.values())


def test_wg_tolerance_constants_are_the_mesher_exact_class() -> None:
    from hornlab_mesher.symmetry import TOLERANCES

    from server.solver.symmetry import (
        SYMMETRY_ABSOLUTE_TOLERANCE_MM,
        SYMMETRY_RELATIVE_TOLERANCE,
    )

    assert TOLERANCES["exact"].relative == SYMMETRY_RELATIVE_TOLERANCE
    assert TOLERANCES["exact"].floor_mm == SYMMETRY_ABSOLUTE_TOLERANCE_MM


def test_forced_absent_plane_is_rejected_without_mutating_design(
    tmp_path: Path,
) -> None:
    request = SolveRequest(
        design=_rotated_guiding_curve(),
        options={"engine": "dryrun", "symmetry": "half_xz", "stage_delay_ms": 0},
    )

    async def scenario() -> None:
        runtime = JobRuntime(
            JobStore(tmp_path / "jobs.db"),
            engine_registry=EngineRegistry(
                detector=lambda: [EngineInfo("dryrun", True, "test", "builtin")],
                factory=lambda _name: DryRunEngine(),
            ),
        )
        with pytest.raises(SymmetryValidationError, match="model does not have the mirror planes.*Choose Full model"):
            await runtime.submit(request)
        await runtime.shutdown()

    asyncio.run(scenario())
    assert request.design.root.mesh.quadrants is None


def test_auto_override_is_visible_without_rewriting_snapshot(tmp_path: Path) -> None:
    request = SolveRequest.model_validate(
        {
            "design": {
                "formula": "R-OSSE",
                "R": 150,
                "r0": 12.7,
                "a": 60,
                "a0": 15.5,
                "mesh": {"quadrants": 14},
                "simulation": {"f1": 500, "f2": 1000},
            },
            "options": {"engine": "dryrun", "symmetry": "auto", "stage_delay_ms": 0},
        }
    )

    async def scenario() -> None:
        runtime = JobRuntime(
            JobStore(tmp_path / "record.db"),
            engine_registry=EngineRegistry(
                detector=lambda: [EngineInfo("dryrun", True, "test", "builtin")],
                factory=lambda _name: DryRunEngine(),
            ),
        )
        job_id = await runtime.submit(request)
        await runtime.wait_idle()
        job = await runtime.get_job(job_id)
        results = await runtime.get_results(job_id)
        assert job["symmetry"]["requested"] == "auto"
        assert job["symmetry"]["resolved_quadrants"] == 1
        assert job["symmetry"]["design_quadrants"] == "14"
        assert job["script_snapshot"]["design"]["mesh"]["quadrants"]["value"] == 14
        assert results["metadata"]["symmetry"]["resolved_quadrants"] == 1
        assert results["metadata"]["solve_path"] == "full-3d"
        assert results["metadata"]["solve_wall_time_seconds"] >= 0
        await runtime.shutdown()

    asyncio.run(scenario())
    assert request.design.root.mesh.quadrants is not None
    assert request.design.root.mesh.quadrants.value == 14


def _metal_request(mode: str = "auto", *, diagonal_angle: float = 45.0) -> SolveRequest:
    return SolveRequest.model_validate(
        {
            "design": {
                "formula": "R-OSSE",
                "R": 150,
                "r0": 12.7,
                "a": 60,
                "a0": 15.5,
                "simulation": {
                    "solver_mode": mode,
                    "f1": 500,
                    "f2": 1000,
                    "num_frequencies": 2,
                },
            },
            "options": {
                "engine": "metal",
                "solver_mode": mode,
                "polar_config": {"inclination": diagonal_angle},
            },
        }
    )


def test_metal_legacy_auto_always_uses_the_full_3d_path(monkeypatch) -> None:
    from server.solver import engine_run, metal

    async def fake_mesh(*_args, **_kwargs):
        return {
            "msh_text": "mesh",
            "stats": {"triangle_count": 1},
            "metadata": {},
        }

    monkeypatch.setattr(engine_run, "build_solver_mesh", fake_mesh)
    monkeypatch.setattr(
        metal,
        "solve_metal_from_msh_text",
        lambda *_args, **_kwargs: {"metadata": {"solver_backend": "metal"}},
    )

    async def scenario() -> None:
        outcome = await MetalEngine().run(
            _metal_request(diagonal_angle=35.0),
            cancel_cb=lambda: None,
            stage_cb=lambda *_args: None,
        )
        metadata = outcome.results["metadata"]
        assert metadata["solve_path"] == "full-3d"
        assert metadata["solve_path_reason"] == (
            "legacy solver_mode='auto' defaults to native full 3D"
        )

    asyncio.run(scenario())

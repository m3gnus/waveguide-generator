"""One solve-domain record from every path (``domain-decision-v2``, stage 1).

``server/solver/domain_record.py``: a parametric design, a CAD return (linked
or authored in CAD), an imported mesh file and a compiled design assembly all
state their domain in the same record, with each plane's verdict, what was
expected and a non-blocking finding when a plane is lost. The fixtures are
real: designs through ``DesignConfig``, CAD returns through the production
ingest, a mesh file and an assembly through the models API. The test design
is a generic offset quarter (an OSSE horn 80 mm up, in a symmetric box).
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

import pytest

from server.cadlink.interpretation import domain_decision as dd
from server.engines import registry
from server.jobs.models import JobStatusResponse, SolveRequest
from server.jobs.runtime import JobRuntime, resolve_submission
from server.jobs.store import JobStore
from server.solver import domain_record as dr
# The assembly tests' own fixtures: ``compiled_app``, and ``own_build_session``,
# which gives each test its own build session. Without it this test shares the
# module-wide session of whichever assembly test ran before it in the same
# worker, and a compile of revision 1 after that test's revision 2 is
# (correctly) superseded: no prepared record.
from test_assembly_submission import compiled_app, own_build_session  # noqa: F401 - fixtures


#: The generic test design: an offset quarter (symmetric about x = 0 and,
#: once the 80 mm vertical offset is taken out, y = 0).
OFFSET_QUARTER = {
    "formula": "OSSE",
    "L": 60,
    "a": 45,
    "r0": 12.7,
    "mesh": {"vertical_offset": 80, "quadrants": 1},
    "enclosure": {"depth": 120, "space_l": 25, "space_r": 25, "space_t": 25, "space_b": 25},
}
#: The same horn with its box taller above the throat: x = 0 only.
TALL_ABOVE = copy.deepcopy(OFFSET_QUARTER)
TALL_ABOVE["enclosure"]["space_t"] = 185

#: Every field a ``cad-domain-decision-v1`` decision carried, and its frame's.
#: (As the 23 Nov live record has them: written out, not read from the code.)
V1_FIELDS = {
    "cad_cuts", "confidence", "contract", "evidence", "frame", "identity", "input_reading",
    "oblique_cuts", "off_centre_cuts", "offered_changes", "reflected_axes", "reflection",
    "refusal", "resolved_reading", "solver_domain", "sources", "wg_cut_planes",
}
V1_FRAME_FIELDS = {"solver_from_cad", "determinant", "proper", "axis", "up", "allowed_axes"}


def _request(design: dict[str, Any], **options: Any) -> SolveRequest:
    return SolveRequest.model_validate(
        {
            "design": {
                **design,
                "simulation": {"f1": 500, "f2": 8000, "num_frequencies": 3, "sim_type": "freestanding"},
            },
            "options": {"engine": "auto", "symmetry": "auto", **options},
        }
    )


def _bempp_registry() -> registry.EngineRegistry:
    return registry.EngineRegistry(
        detector=lambda: [
            registry.EngineInfo(
                "bempp", True, "test", "1",
                mountings=("free-standing", "ground-plane", "infinite-baffle"),
                ground_plane_axes=("x", "y", "z"),
            )
        ],
        factory=lambda name: object(),
    )


def _resolve(request: SolveRequest) -> dict[str, Any]:
    resolution = asyncio.run(resolve_submission(request, _bempp_registry()))
    assert resolution.domain_decision is not None
    return resolution.domain_decision


def _assert_record(record: dict[str, Any], producer: str) -> None:
    assert record["contract"] == dr.CONTRACT
    assert record["producer"] == producer
    assert set(record["planes"]) == {"x0", "y0"}
    for plane, entry in record["planes"].items():
        assert entry["used"] is (plane in record["solver_domain"]["planes"]), (plane, entry)
    assert record["solver_domain"]["multiplier"] == 2 ** len(record["solver_domain"]["planes"])


# ----------------------------------------------------------------- parametric


def test_a_parametric_offset_quarter_records_a_quarter_it_expected() -> None:
    record = _resolve(_request(OFFSET_QUARTER))

    _assert_record(record, dr.PRODUCER_PARAMETRIC)
    assert record["solver_domain"] == {"planes": ["x0", "y0"], "fraction": "quarter", "multiplier": 4}
    assert record["expected"] == {
        "planes": ["x0", "y0"], "fraction": "quarter", "by": "design", "detail": None,
    }
    for entry in record["planes"].values():
        assert entry["geometry"] == "accepted"
        assert entry["tolerance_class"] == "exact"
        assert entry["tolerance_mm"] > 0
    assert record["findings"] == []


def test_a_parametric_record_carries_the_sampled_mirror_evidence() -> None:
    """Each parametric plane states what the mirror check measured (stage 2)."""
    from server.solver.symmetry import resolve_symmetry

    request = _request(OFFSET_QUARTER)
    record = _resolve(request)
    resolution = resolve_symmetry(request.design)
    for plane, entry in record["planes"].items():
        verdict = resolution.plane_verdicts[plane]
        assert verdict["accepted"] is True
        assert entry["points_tested"] == verdict["points_tested"] > 0
        assert entry["points_off"] == 0
        assert entry["role_mismatches"] == 0
        assert entry["worst_off_mm"] is None
        assert entry["max_residual_mm"] == verdict["max_residual_step_units"]
        assert 0 <= entry["max_residual_mm"] <= entry["tolerance_mm"]
        assert entry["tolerance_mm"] == verdict["tolerance_step_units"] == resolution.tolerance_mm
    # The box above the throat is taller: y0 is rejected by the box, not by
    # the surface, so the surface's numbers are not offered as its evidence.
    tall = _resolve(_request(TALL_ABOVE))["planes"]["y0"]
    assert tall["geometry"] == "rejected" and "space_t=185" in tall["detail"]
    assert tall["points_tested"] is None and tall["points_off"] is None
    assert tall["max_residual_mm"] is None and tall["worst_off_mm"] is None


def test_a_parametric_surface_that_does_not_mirror_records_its_miss() -> None:
    """A horn whose coverage leans to one side: x0 rejected by the surface itself."""
    from server.solver.symmetry import resolve_symmetry

    leaning = {"formula": "OSSE", "L": 60, "a": "45+5*cos(p)", "r0": 12.7}
    request = _request(leaning)
    record = _resolve(request)
    verdict = resolve_symmetry(request.design).plane_verdicts["x0"]
    x0 = record["planes"]["x0"]
    assert x0["geometry"] == "rejected" and x0["used"] is False
    assert x0["points_off"] == verdict["points_off_model"] > 0
    assert x0["points_tested"] == verdict["points_tested"]
    assert x0["worst_off_mm"] == verdict["worst_off_model_distance_step_units"] > x0["tolerance_mm"]
    assert "misses the yz mirror" in x0["detail"]
    assert record["planes"]["y0"]["geometry"] == "accepted"
    assert record["findings"] == []


def test_a_parametric_box_taller_above_rejects_y0_with_the_reason() -> None:
    record = _resolve(_request(TALL_ABOVE))

    assert record["solver_domain"]["planes"] == ["x0"]
    assert record["expected"]["planes"] == ["x0"]
    y0 = record["planes"]["y0"]
    assert y0["geometry"] == "rejected" and y0["used"] is False and y0["dropped_by"] is None
    assert "space_t=185" in y0["detail"]
    # Expected and solved agree: nothing was lost.
    assert record["findings"] == []


def test_a_ground_plane_drops_y0_by_the_users_choice_and_raises_nothing() -> None:
    record = _resolve(_request(OFFSET_QUARTER, ground_plane={"enabled": True, "axis": "y", "height_m": 1.0}))

    assert record["solver_domain"]["planes"] == ["x0"]
    assert record["expected"]["planes"] == ["x0", "y0"]
    assert record["planes"]["y0"]["geometry"] == "accepted"
    assert record["planes"]["y0"]["dropped_by"] == dr.DROPPED_BY_GROUND_PLANE
    assert dr.lost_planes(record) == ["y0"]
    assert record["findings"] == []


def test_a_forced_full_domain_is_the_users_choice_and_raises_nothing() -> None:
    record = _resolve(_request(OFFSET_QUARTER, symmetry="full"))

    assert record["solver_domain"]["planes"] == []
    assert {entry["dropped_by"] for entry in record["planes"].values()} == {dr.DROPPED_BY_USER_MODE}
    assert record["findings"] == []


def _infinite_baffle(**options: Any) -> SolveRequest:
    request = _request({**OFFSET_QUARTER, "enclosure": None}, engine="bempp", **options)
    request.design.root.simulation.sim_type = "infinite-baffle"
    return request


def test_an_engine_limit_with_no_user_fix_is_recorded_without_a_note() -> None:
    """BEMPP's coupled infinite baffle solves the whole model: nothing the user can change."""

    record = _resolve(_infinite_baffle())

    assert record["solver_domain"]["planes"] == []
    assert record["expected"]["planes"] == ["x0", "y0"]
    assert {entry["dropped_by"] for entry in record["planes"].values()} == {dr.DROPPED_BY_ENGINE}
    assert dr.lost_planes(record) == ["x0", "y0"]
    assert record["findings"] == []


def test_forced_full_on_an_engine_that_also_needs_it_is_the_users_choice() -> None:
    """The user's own Symmetry is the reason, decided before the engine's (review P2-1)."""

    record = _resolve(_infinite_baffle(symmetry="full"))

    assert {entry["dropped_by"] for entry in record["planes"].values()} == {dr.DROPPED_BY_USER_MODE}
    assert record["findings"] == []


def _verdict(*, xz: bool, yz: bool, tolerance: float = 0.05) -> Any:
    from server.solver.symmetry import SymmetryResolution

    return SymmetryResolution(quadrants=1, xz=xz, yz=yz, reasons={"xz": [], "yz": []}, tolerance_mm=tolerance)


def test_an_unexplained_parametric_loss_is_never_silent() -> None:
    record = dr.parametric_decision(
        _verdict(xz=True, yz=True), sampled=True, resolved_quadrants=14, requested_mode="auto",
        ground_blocked_plane=None, native_formula=False,
    )
    assert record["planes"]["y0"]["dropped_by"] == dr.DROPPED_BY_UNKNOWN
    (finding,) = record["findings"]
    assert finding["detail"] == (
        "This design is a quarter model, but WG solves it as a half: the top/bottom (y = 0) "
        "mirror was lost because WG could not use it for this solve."
    )


def test_a_native_formula_expects_nothing_and_loses_nothing() -> None:
    record = _resolve(_request({"formula": "SOURCE-DISK"}))

    assert record["expected"] is None
    assert {entry["dropped_by"] for entry in record["planes"].values()} == {dr.DROPPED_BY_NATIVE_FORMULA}
    assert record["findings"] == []


def test_a_design_that_could_not_be_sampled_expects_nothing() -> None:
    """A sampling failure resolves to full: that is "unknown", not "no planes"."""

    from server.solver.symmetry import _failed_resolution, resolution_was_sampled

    failed = _failed_resolution("mesher symmetry sampling failed: test")
    assert not resolution_was_sampled(failed)
    assert resolution_was_sampled(_verdict(xz=True, yz=True))
    assert dr.design_expectation(failed, sampled=False) is None
    record = dr.parametric_decision(
        failed, sampled=False, resolved_quadrants=1234, requested_mode="auto",
        ground_blocked_plane=None, native_formula=False,
    )
    assert record["expected"] is None and record["findings"] == []
    assert {entry["geometry"] for entry in record["planes"].values()} == {"not-tested"}


def _lost(planes: dict[str, Any], *, producer: str = dr.PRODUCER_CAD_LINKED, solved: tuple[str, ...] = ()) -> str:
    record = dr.decision_record(
        producer=producer, domain_planes=list(solved),
        planes={plane: {**dr.plane_entry("accepted", used=plane in solved), **entry} for plane, entry in planes.items()},
        expected=dr.expectation(["x0", "y0"], by="design"),
    )
    (finding,) = record["findings"]
    return finding["detail"]


def test_a_role_mismatch_states_its_real_cause() -> None:
    """Geometry within tolerance, a driver mirrored onto a wall: no "0 mm" (Neon P1-3)."""

    detail = _lost({"y0": {
        "geometry": "rejected", "points_off": 0, "points_tested": 49, "worst_off_mm": None,
        "max_residual_mm": 0.0001, "tolerance_mm": 0.313, "role_mismatches": 49,
        "detail": "49 sampled points mirror onto a face of a different role",
    }}, solved=("x0",))
    assert "0 mm" not in detail and "different role" not in detail
    assert "the top/bottom (y = 0) mirror was lost because a driver, port or other source surface" in detail


def test_large_distances_and_shared_reasons_read_plainly() -> None:
    detail = _lost({
        plane: {"geometry": "rejected", "points_off": 900, "points_tested": 1000,
                "worst_off_mm": 1517.2, "tolerance_mm": 0.313}
        for plane in ("x0", "y0")
    })
    assert detail == (
        "This design is a quarter model, but WG solves the returned CAD model as the whole model: "
        "the left/right (x = 0) and top/bottom (y = 0) mirrors were lost because the model differs "
        "from its mirror image by up to 1517 mm (900 of 1000 checked points; WG allows 0.313 mm). "
        "If the model was not meant to change in CAD, update it from its design and send it again "
        "to solve it as a quarter."
    )


def test_one_failed_cut_gives_the_other_plane_its_own_reason() -> None:
    entries = dr.cad_plane_entries(
        {"requested_mode": "auto", "planes": {}},
        domain_planes=[],
        verification={"fallback": {
            "reason": "the reduced boundary is closed on y0", "rejected_cut_planes": ["x0", "y0"],
            "detected_planes": ["x0"], "capped_planes": ["y0"],
        }},
    )
    assert entries["y0"]["dropped_with"] == [] and entries["x0"]["dropped_with"] == ["y0"]
    detail = _lost(entries)
    assert "closed on" not in detail
    assert detail.endswith(
        "the left/right (x = 0) mirror was lost because WG solves the whole model when one of its "
        "cuts fails its mesh check, and the top/bottom (y = 0) cut did; the top/bottom (y = 0) "
        "mirror was lost because WG's cut there did not pass its mesh check."
    )


def test_a_refused_cut_records_no_mirror_verdict_it_never_had() -> None:
    """The cutter refused: its candidates are not "accepted" (Neon P1-4)."""

    entries = dr.cad_plane_entries(
        {"requested_mode": "auto", "planes": {}},
        domain_planes=[],
        verification={"fallback": {
            "reason": "cut-refused: OCC cut lost retained portions", "rejected_cut_planes": [],
            "detected_planes": ["x0", "y0"], "capped_planes": [],
        }},
    )
    assert {entry["geometry"] for entry in entries.values()} == {"not-tested"}
    assert {entry["dropped_by"] for entry in entries.values()} == {dr.DROPPED_BY_VERIFICATION}
    # Authored in CAD: nothing was known to mirror, so nothing is expected or lost.
    assert dr.geometry_expectation(entries) is None


def test_a_failed_cut_recovery_is_not_the_users_full_setting() -> None:
    failure = [{"code": "asymmetric-section", "message": "the cut section is not symmetric"}]
    entries = dr.cad_plane_entries(
        {"requested_mode": "full", "planes": {}}, domain_planes=[],
        recovery_failures={"x0": failure},
    )
    assert entries["x0"]["dropped_by"] == dr.DROPPED_BY_RECOVERY
    assert entries["y0"]["dropped_by"] == dr.DROPPED_BY_RECOVERY and entries["y0"]["dropped_with"] == ["x0"]
    assert "Symmetry is set" not in str(entries)


def test_a_horn_only_assembly_blames_no_woofer() -> None:
    record = {"producer": "design-assembly", "symmetry": {"domain_planes": []},
              "radiators": [{"radiator_id": "hf", "role": "HF", "state": "compiled"}]}
    decision = dr.imported_decision(record)
    assert decision is not None
    assert {entry["dropped_by"] for entry in decision["planes"].values()} == {None}


def test_a_historical_auto_cut_file_expects_what_its_geometry_gave() -> None:
    record = {
        "producer": "mesh-file",
        "symmetry": {"domain_planes": ["x0"], "cut_planes": ["x0"]},
        "source_file": {"auto_cut": True, "transform": {"symmetry_report": {"note": "y0 does not mirror"}}},
    }
    decision = dr.imported_decision(record)
    assert decision is not None
    assert decision["planes"]["x0"]["geometry"] == "accepted"
    assert decision["expected"]["by"] == "geometry"
    assert decision["planes"]["y0"]["detail"] == "y0 does not mirror"


def test_a_parametric_job_keeps_its_record_and_serves_it(tmp_path: Path) -> None:
    from server.engines.dryrun import DryRunEngine

    async def submit() -> tuple[dict[str, Any], dict[str, Any]]:
        runtime = JobRuntime(
            JobStore(tmp_path / "jobs.db"),
            engine_registry=registry.EngineRegistry(
                detector=lambda: [registry.EngineInfo("dryrun", True, "test", "1")],
                factory=lambda _name: DryRunEngine(),
            ),
        )
        try:
            job_id = await runtime.submit(_request(OFFSET_QUARTER, engine="dryrun", stage_delay_ms=1))
            await runtime.wait_idle()
            return runtime.store.get_job_row(job_id), await runtime.get_job(job_id)
        finally:
            await runtime.shutdown()

    row, item = asyncio.run(submit())
    recorded = row["task_metadata"]["domain_decision"]
    _assert_record(recorded, dr.PRODUCER_PARAMETRIC)
    assert recorded["solver_domain"]["planes"] == ["x0", "y0"]
    # Beside the existing symmetry metadata, which stays for replay.
    assert row["task_metadata"]["symmetry"]["resolved_quadrants"] == 1
    assert item["domain_decision"] == recorded
    assert JobStatusResponse.model_validate(item).domain_decision == recorded
    # A run saved before the record existed serves exactly what it served.
    earlier = JobStatusResponse.model_validate({**item, "domain_decision": None})
    assert "domain_decision" not in earlier.model_dump(mode="json")


# ------------------------------------------------------- file mesh / assembly


def test_a_mesh_file_records_its_declared_domain(tmp_path: Path) -> None:
    from server.cadlink.store import CadLinkStore
    from server.jobs.models_api import register_mesh
    from test_mesh_import import registration

    store = CadLinkStore.for_data_dir(tmp_path)
    try:
        record = register_mesh(store, tmp_path, registration())
    finally:
        store.close()
    decision = dr.imported_decision(record)
    assert decision is not None
    _assert_record(decision, dr.PRODUCER_FILE_MESH)
    assert decision["solver_domain"]["planes"] == []
    assert decision["expected"] == {"planes": [], "fraction": "full", "by": "declaration", "detail": None}
    assert {entry["geometry"] for entry in decision["planes"].values()} == {"not-tested"}
    assert decision["findings"] == []


def test_a_mesh_file_declared_half_is_declared_not_lost() -> None:
    record = {"producer": "mesh-file", "symmetry": {"domain_planes": ["x0"], "cut_planes": []},
              "source_file": {"domain_planes": ["x0"]}}
    decision = dr.imported_decision(record)
    assert decision is not None
    assert decision["solver_domain"]["planes"] == ["x0"]
    assert decision["planes"]["x0"]["geometry"] == "declared"
    assert decision["expected"]["planes"] == ["x0"]
    assert decision["findings"] == []


def test_a_design_assembly_job_records_the_whole_model(
    compiled_app: Any, own_build_session: None  # noqa: F811
) -> None:
    from test_assembly_submission import compile_body, setup_for
    from test_models_api import call

    app, runtime, _store = compiled_app

    async def scenario() -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            compiled = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            record = compiled["prepared"]
            accepted = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                "prepared_id": record["ingest_id"], "client_request_id": "press-domain",
                "setup": setup_for(record, engine="metal")})
            row = await asyncio.to_thread(runtime.store.get_job_row, accepted["job_id"])
            return row, await runtime.get_job(accepted["job_id"])
        finally:
            await runtime.shutdown()

    row, item = asyncio.run(scenario())
    recorded = row["task_metadata"]["domain_decision"]
    _assert_record(recorded, dr.PRODUCER_DESIGN_ASSEMBLY)
    assert recorded["solver_domain"] == {"planes": [], "fraction": "full", "multiplier": 1}
    assert {entry["dropped_by"] for entry in recorded["planes"].values()} == {dr.DROPPED_BY_WOOFER}
    # Nothing to compare against yet (centred-woofer halves are a later task).
    assert recorded["expected"] is None and recorded["findings"] == []
    assert item["domain_decision"] == recorded


# ------------------------------------------------------------------------ CAD


@pytest.fixture(scope="module")
def full_horn_record(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """A fresh copy of one ingested full CAD horn, built on first use.

    A callable, so the build runs inside a test, under its per-test fixtures.
    """

    built: list[dict[str, Any]] = []

    def record() -> dict[str, Any]:
        pytest.importorskip("gmsh")
        from test_cadlink_domain_automatic import HORN_THROAT, _bundle, _horn, _ingest

        if not built:
            root = tmp_path_factory.mktemp("full-horn")
            built.append(_ingest(_bundle(root, "full", _horn, HORN_THROAT), root / "data"))
        return copy.deepcopy(built[0])

    return record


def test_an_unlinked_cad_quarter_records_each_planes_evidence(full_horn_record: Any) -> None:
    record = full_horn_record()
    decision = record["domain_decision"]

    _assert_record(decision, dr.PRODUCER_CAD_UNLINKED)
    assert dd.decision_problem(record) is None
    assert decision["solver_domain"]["planes"] == ["x0", "y0"]
    for plane in ("x0", "y0"):
        entry = decision["planes"][plane]
        verdict = record["symmetry"]["planes"][plane]
        assert entry["geometry"] == "accepted" and entry["tolerance_class"] == "fitted"
        assert entry["tolerance_mm"] == pytest.approx(verdict["tolerance_step_units"])
        assert entry["max_residual_mm"] == pytest.approx(verdict["max_residual_step_units"])
        assert entry["points_tested"] == verdict["points_tested"] and entry["points_off"] == 0
    # Authored in CAD: the geometry's own verdict is what is expected.
    assert decision["expected"]["by"] == "geometry"
    assert decision["expected"]["planes"] == ["x0", "y0"]
    assert decision["findings"] == []
    assert decision["verification"]["verified"] is True
    assert decision["frame"]["solver_from_input"] == decision["frame"]["solver_from_cad"]
    assert decision["frame"]["canonical_translation_mm"] == [0.0, 0.0, 0.0]
    assert not any(item["kind"] == dr.LOST_PLANE_KIND for item in record["findings"])


def _sent_return_of(tmp_path: Path, body: dict[str, Any], echoed: dict[str, Any], name: str) -> Path:
    """Send ``body`` to CAD for real, and echo ``echoed`` back as the design config."""

    from server.design.schema import DesignConfig
    from test_cadlink_ingest_symmetry import _sent_design_bundle

    bundle = _sent_design_bundle(tmp_path, DesignConfig.model_validate(body), name=name)
    manifest_path = bundle / "wgreturn.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["instances"][0]["config"] = DesignConfig.model_validate(echoed).model_dump(
        mode="json", by_alias=True
    )
    manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return bundle


def test_a_linked_offset_quarter_expects_its_designs_quarter_and_keeps_it(tmp_path: Path) -> None:
    pytest.importorskip("gmsh")
    from test_cadlink_ingest_symmetry import _ingest

    record = _ingest(tmp_path, _sent_return_of(tmp_path, OFFSET_QUARTER, OFFSET_QUARTER, "sent"))
    decision = record["domain_decision"]

    _assert_record(decision, dr.PRODUCER_CAD_LINKED)
    assert dd.decision_problem(record) is None
    assert decision["expected"] == {
        "planes": ["x0", "y0"], "fraction": "quarter", "by": "design", "detail": None,
    }
    assert decision["solver_domain"]["planes"] == ["x0", "y0"]
    assert decision["findings"] == []


def test_a_linked_return_that_lost_y0_says_which_plane_and_why(tmp_path: Path) -> None:
    """The design in WG is a quarter; the body came back taller above the throat.

    The mirror check rejects y = 0 and the model solves as a half. The record
    keeps the evidence and raises the non-blocking note the design asks for
    (decision 6), on the model card and on every run solved from it.
    """

    pytest.importorskip("gmsh")
    from test_cadlink_ingest_symmetry import _ingest

    record = _ingest(tmp_path, _sent_return_of(tmp_path, TALL_ABOVE, OFFSET_QUARTER, "sent-centred"))
    decision = record["domain_decision"]

    assert dd.decision_problem(record) is None
    assert decision["solver_domain"]["planes"] == ["x0"]
    assert decision["expected"]["planes"] == ["x0", "y0"]
    y0 = decision["planes"]["y0"]
    verdict = record["symmetry"]["planes"]["y0"]
    assert y0["geometry"] == "rejected" and y0["used"] is False
    assert y0["points_off"] == verdict["points_off_model"] > 0
    assert y0["worst_off_mm"] == pytest.approx(verdict["worst_off_model_distance_step_units"])

    (finding,) = decision["findings"]
    assert finding["kind"] == dr.LOST_PLANE_KIND and finding["blocking"] is False
    assert finding["lost_planes"] == ["y0"]
    worst = f"{verdict['worst_off_model_distance_step_units']:.0f} mm"
    assert finding["detail"] == (
        "This design is a quarter model, but WG solves the returned CAD model as a half: "
        f"the top/bottom (y = 0) mirror was lost because the model differs from its mirror image "
        f"by up to {worst} ({verdict['points_off_model']} of {verdict['points_tested']} checked "
        f"points; WG allows {verdict['tolerance_step_units']:.3g} mm). If the model was not meant "
        "to change in CAD, update it from its design and send it again to solve it as a quarter."
    )
    # On the model card, with the record's other notes; never blocking.
    noted = [item for item in record["findings"] if item["kind"] == dr.LOST_PLANE_KIND]
    assert len(noted) == 1 and noted[0]["detail"] == finding["detail"]
    assert noted[0]["blocking"] is False and noted[0]["id"].startswith("finding-symmetry-plane-lost-")


def test_a_linked_quarter_whose_cut_failed_its_mesh_check_names_the_loss(tmp_path: Path) -> None:
    pytest.importorskip("gmsh")
    from server.cadlink.intake.isolated import _inject_mesh_child_fault
    from test_cadlink_ingest_symmetry import _horn_bundle, _ingest

    bundle = _horn_bundle(tmp_path, "capped")
    with _inject_mesh_child_fault("leaking-reduced-domain"):
        record = _ingest(tmp_path, bundle)
    decision = record["domain_decision"]

    assert decision["solver_domain"]["planes"] == []
    for plane in ("x0", "y0"):
        assert decision["planes"][plane]["geometry"] == "accepted"
        assert decision["planes"][plane]["dropped_by"] == dr.DROPPED_BY_VERIFICATION
    # Both mirror verdicts survive the fallback rebuild (``plane_verdicts``).
    assert decision["planes"]["x0"]["points_tested"] > 0
    (finding,) = decision["findings"]
    assert finding["lost_planes"] == ["x0", "y0"]
    assert finding["detail"] == (
        "This design is a quarter model, but WG solves the returned CAD model as the whole model: "
        "the left/right (x = 0) and top/bottom (y = 0) mirrors were lost because WG's cut there "
        "did not pass its mesh check."
    )
    # On the model card it is the viewport's mesh-recovery line, not a second note.
    kinds = [item["kind"] for item in record["findings"]]
    assert kinds.count("symmetry-cut-unverified") == 1
    assert dr.LOST_PLANE_KIND not in kinds
    assert decision["verification"]["fallback_reason"]


# -------------------------------------------------------------- v1 readers


def _as_v1(record: dict[str, Any]) -> dict[str, Any]:
    """The same record as an earlier build sealed it (``cad-domain-decision-v1``)."""

    earlier = copy.deepcopy(record)
    earlier["domain_decision"] = dd.v1_projection(record["domain_decision"])
    return earlier


def test_v2_keeps_every_v1_field_and_v1_records_still_read(full_horn_record: Any) -> None:
    record = full_horn_record()
    decision = record["domain_decision"]
    assert V1_FIELDS <= set(decision) and V1_FRAME_FIELDS <= set(decision["frame"])
    assert set(dd.V1_FIELDS) == V1_FIELDS and set(dd.V1_FRAME_FIELDS) == V1_FRAME_FIELDS

    earlier = _as_v1(record)
    # A v1 record is still a valid record, read exactly as before.
    assert dd.decision_problem(earlier) is None
    v1_summary = dd.decision_summary(earlier)
    v2_summary = dd.decision_summary(record)
    assert v1_summary is not None and v2_summary is not None
    assert set(v1_summary) == set(v2_summary)
    for key in v1_summary.keys() - {"contract", "decision_sha256"}:
        assert v1_summary[key] == v2_summary[key], key
    # A job saved under the v1 decision still matches its v1 record.
    saved = {"imported_geometry": {"domain_decision": v1_summary}}
    assert dd.job_decision_problem(saved, earlier) is None
    # A v1 record has no v2 record for its job: the job keeps its summary.
    assert dr.imported_decision(earlier) is None
    core = dr.imported_decision(record)
    assert core == {key: decision[key] for key in dr.RECORD_FIELDS} | {
        "decision_sha256": decision["identity"]["decision_sha256"]
    }


def test_the_v1_projection_reproduces_what_the_last_v1_build_sealed(full_horn_record: Any) -> None:
    """Against a frozen decision the base build (d514e2655) wrote, not against itself."""

    golden = json.loads(
        (Path(__file__).parent / "fixtures/domain-decision-v1/full-horn-d514e2655.json").read_text()
    )
    record = full_horn_record()
    projected = dd.v1_projection(record["domain_decision"])
    # The bundle's bytes (a STEP header's timestamp) and their mesh are this run's.
    run_bound = {"snapshot_sha256", "mesh_content_sha256", "observations_sha256", "decision_sha256"}
    for decision in (projected, golden):
        for key in run_bound:
            decision["identity"].pop(key)
    by_id = projected["sources"]["by_id"]["throat"]
    for key in ("parent_area_mm2", "retained_area_mm2", "retained_fraction"):
        assert by_id[key] == pytest.approx(golden["sources"]["by_id"]["throat"][key], rel=1e-9)
        by_id[key] = golden["sources"]["by_id"]["throat"][key]
    assert projected == golden


def test_the_canonical_translation_is_stage_3s_origin_shift(tmp_path: Path) -> None:
    """A legacy offset link, moved 80 mm down: the decision states that very move."""

    pytest.importorskip("gmsh")
    from server.mesh.imported import origin_shift_translation_mm
    from test_cadlink_ingest_symmetry import _horn_bundle, _ingest

    record = _ingest(
        tmp_path, _horn_bundle(tmp_path, "legacy", vertical_offset_mm=80.0, echoed_offset_mm=0.0)
    )
    frame = record["domain_decision"]["frame"]
    moved = origin_shift_translation_mm(record["normalisation"]["vertical_recentre"])
    assert moved[1] == pytest.approx(-80.0, abs=1e-6)
    assert frame["canonical_translation_mm"] == list(moved)
    assert frame["translation_reason"] == "throat centre"
    assert frame["solver_from_input"] == record["normalisation"]["matrix"]


# -- step E: a plane mirrored on the CAD slack ---------------------------------


def _cad_symmetry(x0: dict[str, Any], y0: dict[str, Any] | None = None) -> dict[str, Any]:
    def verdict(**fields: Any) -> dict[str, Any]:
        return {"accepted": True, "points_tested": 98, "points_off_model": 0, "role_mismatches": 0,
                "tolerance_step_units": 1.65, "quiet_residual_step_units": 0.0825,
                "max_residual_step_units": 0.0, "worst_off_model_distance_step_units": None,
                "feature_mismatches": 0, "reason": "geometry and caller roles mirror within tolerance",
                **fields}

    return {"requested_mode": "auto", "tolerance_step_units": 1.65,
            "planes": {"x0": verdict(**x0), "y0": verdict(**(y0 or {}))}}


def _cad_record(symmetry: dict[str, Any], solved: tuple[str, ...] = ("x0", "y0")) -> dict[str, Any]:
    planes = dr.cad_plane_entries(symmetry, domain_planes=list(solved))
    return dr.decision_record(producer=dr.PRODUCER_CAD_UNLINKED, domain_planes=list(solved),
                              planes=planes, expected=dr.geometry_expectation(planes))


def test_a_plane_mirrored_on_the_cad_slack_raises_a_calm_note_with_its_residual() -> None:
    record = _cad_record(_cad_symmetry({"max_residual_step_units": 0.4}, {"max_residual_step_units": 1e-6}))
    assert record["planes"]["x0"]["quiet_residual_mm"] == pytest.approx(0.0825)
    (finding,) = record["findings"]
    assert finding == {
        "kind": dr.APPROXIMATE_PLANE_KIND,
        "blocking": False,
        "approximate_planes": ["x0"],
        "max_residual_mm": {"x0": 0.4},
        "detail": (
            "The model mirrors left/right (x = 0) to within 0.4 mm, not exactly (WG allows up to "
            "1.65 mm for a model from CAD). WG keeps its positive side and mirrors that exactly."
        ),
    }


def test_both_planes_on_the_slack_share_one_note() -> None:
    record = _cad_record(_cad_symmetry({"max_residual_step_units": 0.4}, {"max_residual_step_units": 1.2}))
    (finding,) = record["findings"]
    assert finding["approximate_planes"] == ["x0", "y0"]
    assert "left/right (x = 0) to within 0.4 mm and top/bottom (y = 0) to within 1.2 mm" in finding["detail"]


def test_no_note_for_a_quiet_residual_an_unused_plane_or_a_rejection() -> None:
    assert _cad_record(_cad_symmetry({"max_residual_step_units": 0.08}))["findings"] == []
    # x0 on the slack but not solved mirrored (the user forced full, say): no
    # approximation in the solve, so no note.
    unused = _cad_record(_cad_symmetry({"max_residual_step_units": 0.4}), solved=("y0",))
    assert not any(item["kind"] == dr.APPROXIMATE_PLANE_KIND for item in unused["findings"])
    rejected = _cad_record(
        _cad_symmetry({"accepted": False, "max_residual_step_units": 3.0, "points_off_model": 4}),
        solved=("y0",))
    assert not any(item["kind"] == dr.APPROXIMATE_PLANE_KIND for item in rejected["findings"])


def test_records_without_a_quiet_residual_read_as_before() -> None:
    """A verdict from before step E (or a parametric one) has no quiet
    residual: its plane entry has no new key, and it raises no note."""

    symmetry = _cad_symmetry({"max_residual_step_units": 0.4})
    for verdict in symmetry["planes"].values():
        del verdict["quiet_residual_step_units"]
    record = _cad_record(symmetry)
    assert "quiet_residual_mm" not in record["planes"]["x0"]
    assert record["findings"] == []


def _glitched_box(path: Path) -> None:
    # A solid box 0.4 mm longer on +x than on -x (a CAD glitch): about 0.24 %
    # of its 165 mm diagonal, above the old 0.05 %, within the 1 % slack.
    from test_cadlink_domain_automatic import _box

    _box(path, x=(-60.0, 60.4), discs=[(0.0, 0.0, 10.0)], solid=True)


def test_a_glitched_cad_return_is_cut_and_its_card_says_the_residual(tmp_path: Path) -> None:
    pytest.importorskip("gmsh")
    from test_cadlink_domain_automatic import _bundle, _faces_near, _ingest

    record = _ingest(_bundle(tmp_path, "glitched", _glitched_box, _faces_near((0.0, 0.0, 0.0))),
                     tmp_path / "data")
    decision = record["domain_decision"]
    assert decision["solver_domain"]["planes"] == ["x0", "y0"]
    x0 = decision["planes"]["x0"]
    assert x0["geometry"] == "accepted" and x0["used"] is True
    assert x0["quiet_residual_mm"] < x0["max_residual_mm"] < x0["tolerance_mm"]
    assert x0["max_residual_mm"] == pytest.approx(0.4, abs=0.01)
    notes = [item for item in record["findings"] if item["kind"] == dr.APPROXIMATE_PLANE_KIND]
    assert len(notes) == 1 and notes[0]["blocking"] is False
    assert notes[0]["approximate_planes"] == ["x0"]
    assert "left/right (x = 0) to within 0.4 mm" in notes[0]["detail"]
    assert notes[0] == {"id": notes[0]["id"], **decision["findings"][0]}


def _box_with_source_disc(path: Path, *, box_shift: float, disc_x: float) -> None:
    """A solid 600 x 400 x 200 box (x shifted by ``box_shift``) with a 25 mm
    source disc at (``disc_x``, 0) on its top face (z = 0, radiating +z)."""
    from server.mesh.gmsh_worker import _run_in_gmsh_session

    def build() -> None:
        import gmsh

        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.clear()
        occ = gmsh.model.occ
        box = occ.addBox(-300.0 + box_shift, -200.0, -200.0, 600.0, 400.0, 200.0)
        occ.fragment([(3, box)], [(2, occ.addDisk(disc_x, 0.0, 0.0, 12.5, 12.5))])
        occ.synchronize()
        gmsh.write(str(path))
        gmsh.clear()

    _run_in_gmsh_session(build)


@pytest.mark.parametrize(("box_shift", "disc_x"), [(0.3, 0.3), (0.0, 0.15), (0.0, 0.5)])
def test_a_source_that_does_not_keep_its_share_of_a_wg_cut_gives_up_that_cut(
    tmp_path: Path, box_shift: float, disc_x: float,
) -> None:
    """Review A P1-1: a box shifted 0.3 mm (x0 accepted within the CAD slack),
    or a coplanar source disc 0.15-0.5 mm off x = 0 on a centred box: the cut
    on x0 keeps the wrong share of the source. That fails the cut, not the
    model: WG gives the cut up and solves fewer planes, never refuses."""
    pytest.importorskip("gmsh")
    from test_cadlink_domain_automatic import _bundle, _faces_near, _ingest

    bundle = _bundle(
        tmp_path, f"share-{box_shift}-{disc_x}",
        lambda path: _box_with_source_disc(path, box_shift=box_shift, disc_x=disc_x),
        _faces_near((disc_x, 0.0, 0.0)),
    )
    record = _ingest(bundle, tmp_path / "data")
    decision = record["domain_decision"]
    assert "x0" not in decision["solver_domain"]["planes"]
    assert decision["planes"]["x0"]["dropped_by"] == dr.DROPPED_BY_VERIFICATION
    attempts = record["symmetry_verification"]["fallback"]["attempts"]
    assert any(item["outcome"] == "cut-refused" and "x0" in item["wg_cut_planes"]
               and "retained fraction" in item["reason"] for item in attempts)

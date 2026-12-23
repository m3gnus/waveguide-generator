"""Portable solve inputs reconstructed through ordinary registration/ingestion.

Packages carry original evidence, never trusted ingestion rows or approvals.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import threading
import tempfile
from typing import Annotated, Any, Literal, Mapping

from fastapi import APIRouter, FastAPI, HTTPException, Request, Response
import numpy as np
from pydantic import Field, JsonValue

from server.jobs.body_index import SkinDistanceIndex
from server.jobs.design_reader import read_request
from server.contracts import JobModel
from server.contracts.canonical import canonical_utf8_strict_json
from server.jobs.models_api import MeshRegistration, begin_file_preparation, prepare_registration, public_record, register_mesh
from server.cadlink.store import StaleAttempt, file_model_id
from server.cadlink.intake.ingest import ingest_bundle, read_snapshot
from server.cadlink.intake.readings import ensure_frame_suggestion, decide_record_frame, store_frame_decision, record_frame_decision, record_preparation_diagnostic
from server.cadlink.wgreturn import _parse_manifest, _portable_member_name, validate_manifest
from server.cadlink.intake.isolation import ChildRefusal
from server.cadlink.interpretation.domain_decision import decision_problem
from server.jobs.models import ImportedGeometrySource, SolveRequest
from server.jobs.runtime.core import _solved_under_legacy_axial
from server.jobs.runtime.cad_lane import _imported_symmetry_metadata
from server.mesh.artifact import ImportedMeshArtifactError, read_verified_import_mesh
from server.mesh.errors import MeshTooLarge, SolverMemoryTooLarge
from server.mesh.file_import import FileMesh, MAX_MESH_BYTES, mesh_text, parse_file_mesh, prepare_file_mesh
from server.jobs.request_cancellation import ClientDisconnected, RequestCancellation
from server.jobs.operation_progress import request_operation
from server.mesh.preparation_fence import PreparationSuperseded
from server.mesh.child import MesherChildError, MesherCrashError
from server.mesh.prepared_gc import prepared_mesh_use
from server.mesh.records import get_prepared_mesh
from server.mesh.imported import SYMMETRY_SNAP_TOLERANCE_MM, ImportedMeshError, _orientation_warnings, _tag_areas, describe_solver_mesh
from server.solver.imported import AXIAL_CONTRACT_VERSION, imported_domain_planes
from server.platform.temp_session import temporary_directory_root

MAX_REPLAY_BYTES = 64 * 1024 * 1024
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


def _digest(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class MeshReplayInputs(JobModel):
    schema_version: Literal[1]
    kind: Literal["wg-file-mesh-replay"]
    numerical_contract: Literal["imported-free-space-v1"]
    axial_contract: str
    registration: MeshRegistration
    original_sha256: Digest
    solver_msh_text: str = Field(min_length=1, max_length=32 * 1024 * 1024)
    solver_sha256: Digest
    request: SolveRequest
    # Historical provenance is informational, never a capability or approval.
    result_provenance: dict[str, JsonValue] = Field(default_factory=dict)


class MeshReplayPackage(MeshReplayInputs):
    content_sha256: Digest


class CadReplayPreparation(JobModel):
    symmetry_mode: Literal["auto", "full", "half", "quarter"] = "auto"
    surface_deviation_mm: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    solver_frame: Literal["+x", "-x", "+y", "-y", "+z", "-z"]


#: What a CAD record's symmetry report says about its solve: the planes the
#: solver mirrors, which of them the CAD author cut and which WG cut, and which
#: kept side was reflected. The rest (the candidates, the mirror evidence, the
#: rules) is how a build reached it, and changes with the symmetry rules.
SYMMETRY_DECISION_FIELDS = (
    "mode", "requested_mode", "domain_planes", "cut_planes", "declared_cut_planes", "reflected_planes",
)


#: What an interpretation measures on a mesh: it moves with the triangulation
#: while the surface stays the same. What was concluded from it does not.
MESH_MEASUREMENTS = frozenset({
    "negative_vertices", "positive_vertices", "on_plane_vertices", "rim_edges", "rigid_cut_rim_edges",
    "cap_triangles", "cap_area_mm2", "other_open_edges", "free_edges",
    "meshed_area_before_mm2", "meshed_area_after_mm2",
})
#: The digests a domain decision holds of the mesh and of what was measured on it.
MESH_DIGESTS = frozenset({"decision_sha256", "mesh_content_sha256", "observations_sha256"})

#: How far a corner of either mesh may lie from the other, as a multiple of the
#: longest edge of the triangle nearest to it. A flat triangle across a quarter
#: turn is 0.207 of its edge from the arc. Over 49 models meshed before and after
#: the move to gmsh 5 the largest was 0.235; a missing 5 mm fin or groove is 0.29
#: or more.
SAVED_MESH_CHORD_FACTOR = 0.27
#: How far a corner of the saved mesh may lie from the rebuilt one, as a multiple of
#: how far the rebuilt triangles were measured from the CAD surface. That samples
#: some triangles only and can read low: the largest ratio over those models was 2.22.
SAVED_MESH_DEVIATION_FACTOR = 2.5
#: No triangle is farther off its surface than this multiple of its longest edge (a
#: ball's octant is 0.299); a measurement that says so found the wrong side of a ball.
BELIEVABLE_DEVIATION_FACTOR = 0.3
#: What a coarser or finer triangulation of a curved surface changes: each piece's
#: area, and the triangle count. An older build meshed the sides of some fillets with
#: the flat walls' size: its meshes hold as few as half the triangles, never many more.
SAVED_MESH_REL_TOLERANCE = 1.0e-2
SAVED_MESH_COUNT_RATIO = (0.25, 1.1)

#: A package this build's symmetry rules exported whose mesh or settings are
#: not what its CAD model gives here.
CAD_REPLAY_MISMATCH = (
    "The mesh or settings saved in this file do not match its CAD model as this WG version "
    "prepares it, so the run cannot be reopened. "
    "Open it with the version that saved it, or send the model again from CAD and start a new solve."
)
#: A package exported under other rules (an earlier build's, or a newer
#: one's) whose mesh or decision this build's preparation does not reproduce.
#: The cause may be the rules, the mesher's platform or the originals, so the
#: message names none of them.
CAD_REPLAY_OTHER_RULES = (
    "Preparing this run's CAD model here does not give the saved mesh and settings, "
    "so the run cannot be reopened exactly. "
    "Open it where it was saved, or send the model again from CAD and start a new solve."
)


class CadReplayMismatch(ValueError):
    """A reconstructed CAD record does not match its package. ``failed`` names
    the comparisons that failed, for the developers; the message is the user's."""

    def __init__(self, message: str, failed: list[str]) -> None:
        super().__init__(message)
        self.failed = failed


class CadReplayInterpretation(JobModel):
    # Only solve interpretation, never storage, provenance approvals or a row.
    # Every field is re-derived by ingestion and compared, never adopted; only
    # the package's mesh can be (``_saved_mesh_build``).
    normalisation: dict[str, JsonValue]
    symmetry: dict[str, JsonValue]
    domain_interpretation: dict[str, JsonValue]
    domain_decision: dict[str, JsonValue]
    sources: list[dict[str, JsonValue]]
    source_tags: dict[str, int]
    tag_map: dict[str, JsonValue]
    identity: dict[str, JsonValue]
    anchor: dict[str, JsonValue]
    polar_grid_derivation: dict[str, JsonValue]
    role_resolution: dict[str, JsonValue]
    post_cut_source_areas: dict[str, JsonValue]

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> CadReplayInterpretation:
        if set(cls.model_fields) - record.keys():
            raise ValueError("This CAD run has no complete retained interpretation. Prepare and solve it again before exporting replay.")
        return cls.model_validate({key: record[key] for key in cls.model_fields})

    def solve_form(self, *, other_rules: bool = False, other_mesh: bool = False) -> CadReplayInterpretation:
        """This interpretation as a replay compares it: only what the solve uses.

        The domain decision is compared as its v1 fields (``v1_projection``):
        everything the solve reads. What v2 added describes the decision
        (what was expected, per-plane evidence, the note's sentence) and may be
        worded or evaluated differently by a later build without changing the
        mesh or the physics; a package an earlier build exported holds v1 only.

        ``other_rules``: the package was exported under symmetry rules other
        than this build's (an earlier build's, or a newer one's), so its
        symmetry report is compared as its decision
        (:data:`SYMMETRY_DECISION_FIELDS`), not as the evidence those rules
        gathered.

        ``other_mesh``: this build triangulated the model differently, so what
        was counted on a mesh (:data:`MESH_MEASUREMENTS`) is compared as
        whether there was any. The conclusions drawn from it, the planes,
        sources, areas and frame are compared as they are.
        """

        from server.cadlink.interpretation.domain_decision import v1_projection

        update: dict[str, Any] = {"domain_decision": v1_projection(self.domain_decision)}
        if other_rules:
            update["symmetry"] = {key: self.symmetry.get(key) for key in SYMMETRY_DECISION_FIELDS}
        if other_mesh:
            decision = _without_measurements(update["domain_decision"])
            decision["identity"] = {key: value for key, value in decision["identity"].items() if key not in MESH_DIGESTS}
            update.update(domain_decision=decision, domain_interpretation=_without_measurements(self.domain_interpretation))
        return self.model_copy(update=update)


def _without_measurements(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: bool(item) if key in MESH_MEASUREMENTS else _without_measurements(item)
                for key, item in value.items()}
    return [_without_measurements(item) for item in value] if isinstance(value, list) else value


class CadMeshReplayPackage(JobModel):
    schema_version: Literal[1]
    kind: Literal["wg-cad-mesh-replay"]
    numerical_contract: Literal["imported-free-space-v1"]
    axial_contract: str
    # Original evidence, not an ingestion row or a frame approval.
    manifest_text: str = Field(min_length=1, max_length=1024 * 1024)
    members_base64: dict[str, str]
    preparation: CadReplayPreparation
    interpretation: CadReplayInterpretation
    solver_msh_text: str = Field(min_length=1, max_length=32 * 1024 * 1024)
    solver_sha256: Digest
    solve_model_sha256: Digest
    request: SolveRequest
    content_sha256: Digest


ReplayPackage = Annotated[MeshReplayPackage | CadMeshReplayPackage, Field(discriminator="kind")]


def _package_inputs(package: MeshReplayInputs | CadMeshReplayPackage) -> dict[str, Any]:
    if isinstance(package, CadMeshReplayPackage):
        return package.model_dump(mode="json", exclude={"content_sha256"})
    return _inputs(package)


def _validate_cad_request(request: SolveRequest, record: dict[str, Any] | None = None) -> None:
    geometry = request.geometry
    if record is not None:
        producer = record.get("producer") or "cad"
        if producer != "cad" or record.get("native_source"):
            raise ValueError(f"Replay for {producer} models is not available yet. Keep this run's retained model in WG.")
    if not isinstance(geometry, ImportedGeometrySource):
        raise ValueError("Mesh replay requires an imported file mesh or CAD surface.")
    if geometry.required_features:
        raise ValueError("Native source replay is not available yet. Keep this run's retained model in WG.")
    if geometry.mesh is None:
        raise ValueError("CAD replay needs its recorded mesh sizes. Prepare and solve the CAD model again.")
    if geometry.acknowledged_findings or geometry.skipped_source_ids:
        raise ValueError("Replay cannot carry finding approvals or skipped CAD sources yet. Resolve the findings and solve again.")
    if request.options.engine in {"auto", "beat"}:
        raise ValueError("Mesh replay requires the run's resolved engine, not Auto.")
    if request.options.solver_mode not in {"auto", "full_3d"} or request.options.mesh_ladder != "off":
        raise ValueError("FEM/coupled or mesh-ladder replay is not available yet. Keep the retained model in WG.")
    if record is not None:
        if record.get("fem_regions") or record.get("coupled_exterior") or (record.get("evidence") or {}).get("fem_air_volumes"):
            raise ValueError("FEM/coupled replay is not available yet. Keep this run's retained model in WG.")
        if any(item.get("blocking") for item in record.get("findings", [])):
            raise ValueError("Replay cannot carry CAD finding approvals yet. Resolve the findings and solve again.")
        _imported_symmetry_metadata(record, requested=request.options.symmetry)


def _cad_manifest(manifest_text: str) -> dict[str, Any]:
    manifest = validate_manifest(_parse_manifest(manifest_text.encode("utf-8")))
    if manifest["instances"]:
        raise ValueError("Linked CAD replay needs design history that this package cannot carry yet. Keep the retained model in WG.")
    scope = manifest["scope"]
    if scope.get("fem_regions") or scope.get("fem_air_volumes"):
        raise ValueError("FEM/coupled replay is not available yet. Keep the retained model in WG.")
    return manifest


def _cad_preparation(record: dict[str, Any]) -> CadReplayPreparation:
    frame = (record.get("normalisation") or {}).get("solver_frame") or {}
    preparation = record.get("preparation_options")
    if not preparation or not frame.get("axis"):
        raise ValueError("This CAD run predates retained replay settings. Prepare and solve the model again before exporting replay.")
    if preparation.get("area_drift_overrides") or record.get("mesh_limit_override"):
        raise ValueError("Replay cannot carry preparation overrides yet. Prepare and solve without overrides before exporting replay.")
    interpretation = record.get("domain_interpretation") or {}
    if (interpretation.get("evidence") or {}).get("source") in {"user", "user-lineage", "lineage"}:
        raise ValueError("This model uses a retained domain reading. Send it with its domain declared in CAD, then solve and export again.")
    return CadReplayPreparation(symmetry_mode=preparation["symmetry_mode"],
        surface_deviation_mm=preparation.get("surface_deviation_mm"), solver_frame=frame["axis"])


def _build_cad_package(request: SolveRequest, record: dict[str, Any], solver_text: str, store: Any) -> dict[str, Any]:
    _validate_cad_request(request, record)
    try:
        bundle = read_snapshot(record.get("bundle_store_path") or "", retained=True)
    except (OSError, ValueError) as exc:
        raise ValueError("The retained CAD originals are unavailable or changed. Send the model again and solve before exporting replay.") from exc
    if bundle.manifest_sha256 != request.geometry.manifest_sha256 or bundle.artifact_sha256 != request.geometry.artifact_sha256:
        raise ValueError("The retained CAD originals do not match this run. Send the model again and solve before exporting replay.")
    manifest_text = bundle.manifest_path.read_bytes().decode("utf-8")
    _cad_manifest(manifest_text)
    if record_frame_decision(store, record) is None:
        raise ValueError("Replay cannot carry a manual or unrecorded solver-frame choice yet. Keep this run's retained model in WG.")
    if _digest(manifest_text) != bundle.manifest_sha256:
        raise ValueError("The retained CAD manifest changed during export. Export the replay again.")
    members = {}
    for name, path in bundle.members.items():
        declared = bundle.manifest["files"][name]
        if declared.get("purpose") == "cad-document":
            continue
        raw = path.read_bytes()
        if len(raw) != declared["size_bytes"] or "sha256:" + hashlib.sha256(raw).hexdigest() != declared["sha256"]:
            raise ValueError("The retained CAD originals changed during export. Send the model again and solve before exporting replay.")
        members[name] = base64.b64encode(raw).decode("ascii")
    preparation = _cad_preparation(record)
    if not record.get("solve_model_sha256"):
        raise ValueError("This CAD run predates retained interpretation identity. Prepare and solve it again before exporting replay.")
    request.parent_job_id = None
    request.client_request_id = None
    package = CadMeshReplayPackage(
        schema_version=1, kind="wg-cad-mesh-replay", numerical_contract="imported-free-space-v1",
        axial_contract=AXIAL_CONTRACT_VERSION, manifest_text=manifest_text,
        members_base64=members,
        preparation=preparation, interpretation=CadReplayInterpretation.from_record(record),
        solver_msh_text=solver_text, solver_sha256=_digest(solver_text),
        solve_model_sha256=record["solve_model_sha256"], request=request,
        content_sha256="sha256:" + "0" * 64,
    )
    return _seal_package(package)


def _inputs(package: MeshReplayInputs) -> dict[str, Any]:
    payload = package.model_dump(mode="json", exclude={"content_sha256"})
    # New optional preparation fields must not alter historical package checksums.
    if payload["registration"]["roles"] is None:
        payload["registration"].pop("roles")
    for field, default in (("domain_planes", []), ("reflect_planes", None), ("remove_lid_planes", []), ("auto_cut", False)):
        if payload["registration"][field] == default:
            payload["registration"].pop(field)
    return payload


def _validate_file_request(request: SolveRequest, record: dict[str, Any] | None = None) -> None:
    geometry = request.geometry
    if not isinstance(geometry, ImportedGeometrySource):
        raise ValueError("Mesh replay requires an imported file mesh.")
    if geometry.required_features or geometry.mesh is not None or geometry.acknowledged_findings:
        raise ValueError("CAD/native mesh replay needs a typed CAD package; export its retained CAD inputs instead.")
    if request.options.engine in {"auto", "beat"}:
        raise ValueError("Mesh replay requires the run's resolved engine, not Auto.")
    if (request.options.solver_mode not in {"auto", "full_3d"}
            or request.options.mesh_ladder != "off"):
        raise ValueError("Mesh replay supports surface meshes without a mesh ladder.")
    if record is not None:
        _imported_symmetry_metadata(record, requested=request.options.symmetry)


@dataclass(frozen=True)
class CapturedReplayInputs:
    """Verified, request-local values; encoding never reopens their paths."""

    registration: MeshRegistration
    request: SolveRequest
    solver_text: str
    original_sha256: str
    solver_sha256: str
    result_provenance: dict[str, Any]


def capture_mesh_replay(runtime: Any, store: Any, job_id: str) -> CapturedReplayInputs | dict[str, Any]:
    snapshot = runtime.store.get_archive_snapshot(job_id)
    if snapshot is None:
        raise LookupError("Run not found.")
    job = snapshot["job"]
    if job["status"] != "complete":
        raise ValueError("Complete the run before exporting its mesh replay package.")
    request = read_request(job["config_json"])
    if not isinstance(request.geometry, ImportedGeometrySource):
        raise ValueError("Mesh replay requires an imported file mesh or CAD surface.")
    record = get_prepared_mesh(store, request.geometry.ingest_id)
    if record is None:
        raise ValueError("This run's retained inputs were removed. Reimport the model and solve before exporting replay.")
    file_mesh = record.get("producer") == "mesh-file"
    (_validate_file_request if file_mesh else _validate_cad_request)(request, record)
    if (request.geometry.manifest_sha256 != record["manifest_sha256"]
            or request.geometry.artifact_sha256 != record["artifact_sha256"]):
        raise ValueError("The retained import does not match this run's admitted hashes.")
    axial_ids = [channel.id for channel in request.geometry.drive_channels
                 if channel.motion == "axial" and channel.exterior_transducer is None]
    if axial_ids and (not snapshot["results_text"] or _solved_under_legacy_axial(snapshot["results_text"], axial_ids)):
        raise ValueError("This run has no compatible per-source axial result contract. Start a new solve before exporting replay.")
    solver_text = read_verified_import_mesh(record)
    if snapshot["mesh_text"] is not None and snapshot["mesh_text"] != solver_text:
        raise ValueError("The run's exact solver mesh is unavailable. Reimport and solve the original mesh.")
    if not file_mesh:
        return _build_cad_package(request, record, solver_text, store)
    original_path = Path(record["mesh_store_path"]).parent / "original.msh"
    with original_path.open("rb") as handle:
        original = handle.read(MAX_MESH_BYTES + 1)
    if len(original) > MAX_MESH_BYTES:
        raise ValueError("The retained original mesh exceeds the mesh import limit.")
    original_text = original.decode("utf-8")
    source = record["source_file"]
    original_sha256 = _digest(original_text)
    if original_sha256 != source["original_sha256"]:
        raise ValueError("The retained original mesh changed. Reimport and solve it before exporting replay.")
    registration = MeshRegistration(
        filename=source["filename"], msh_text=original_text,
        units=source["transform"]["units"], forward=source["transform"]["forward"],
        up=source["transform"]["up"], source_tags=source["source_tags"],
        roles=source.get("roles"), auto_cut=source.get("auto_cut", False),
        domain_planes=source.get("domain_planes", []), reflect_planes=source.get("reflect_planes"),
        remove_lid_planes=source.get("remove_lid_planes", []),
    )
    results = json.loads(snapshot["results_text"]) if snapshot["results_text"] else {}
    return CapturedReplayInputs(registration, request, solver_text, original_sha256,
                                _digest(solver_text), results.get("provenance") or {})


def encode_mesh_replay(captured: CapturedReplayInputs | dict[str, Any], *, prepared: tuple[FileMesh, dict[str, Any]] | None = None) -> dict[str, Any]:
    if isinstance(captured, dict):
        return captured
    registration = captured.registration
    mesh, _ = prepared if prepared is not None else prepare_file_mesh(
        parse_file_mesh(registration.msh_text), registration.units, registration.forward, registration.up,
        domain_planes=registration.domain_planes, reflect_planes=registration.reflect_planes,
        remove_lid_planes=registration.remove_lid_planes, roles=registration.driven_roles(), auto_cut=registration.auto_cut,
        historical_reconstruction=True,
    )
    if mesh_text(mesh) != captured.solver_text:
        raise ValueError("The original mesh no longer reconstructs the run's solver mesh.")
    # Remove local job ancestry and a spent submission key, keeping the entire
    # resolved geometry/options rather than a lossy display projection.
    request = captured.request.model_copy(update={"parent_job_id": None, "client_request_id": None})
    inputs = MeshReplayInputs(
        schema_version=1, kind="wg-file-mesh-replay", numerical_contract="imported-free-space-v1",
        axial_contract=AXIAL_CONTRACT_VERSION,
        registration=registration,
        original_sha256=captured.original_sha256, solver_msh_text=captured.solver_text,
        solver_sha256=captured.solver_sha256, request=request,
        result_provenance=captured.result_provenance,
    )
    return _seal_package(inputs)


def _seal_package(inputs: MeshReplayInputs | CadMeshReplayPackage) -> dict[str, Any]:
    payload = _package_inputs(inputs)
    content = canonical_utf8_strict_json(payload)
    if len(content.encode("utf-8")) + 100 > MAX_REPLAY_BYTES:
        raise ValueError("The mesh replay package exceeds the 64 MiB limit.")
    return {**payload, "content_sha256": _digest(content)}


def build_mesh_replay(runtime: Any, store: Any, job_id: str, *, prepared: tuple[FileMesh, dict[str, Any]] | None = None, registration_only: bool = False) -> Any:
    captured = capture_mesh_replay(runtime, store, job_id)
    if registration_only and isinstance(captured, CapturedReplayInputs):
        return captured.registration
    return encode_mesh_replay(captured, prepared=prepared)


def _checked_registration(package: MeshReplayPackage | CadMeshReplayPackage) -> MeshRegistration | None:
    content = canonical_utf8_strict_json(_package_inputs(package))
    if len(content.encode("utf-8")) + 100 > MAX_REPLAY_BYTES:
        raise ValueError("The mesh replay package exceeds the 64 MiB limit.")
    if _digest(content) != package.content_sha256:
        raise ValueError("Mesh replay checksum mismatch. Open an unchanged exported package.")
    if package.axial_contract != AXIAL_CONTRACT_VERSION:
        raise ValueError("This replay uses a different source-motion contract. Open it with a compatible WG version.")
    if isinstance(package, CadMeshReplayPackage):
        _validate_cad_request(package.request)
        _cad_manifest(package.manifest_text)
        if _digest(package.solver_msh_text) != package.solver_sha256:
            raise ValueError("The solver mesh checksum does not match the replay package.")
        return None
    _validate_file_request(package.request)
    body = package.registration
    if _digest(body.msh_text) != package.original_sha256:
        raise ValueError("The original mesh checksum does not match the replay package.")
    return body


def restore_mesh_replay(
    runtime: Any, store: Any, data_dir: Path, package: MeshReplayPackage | CadMeshReplayPackage, lock: Any, *,
    prepared: tuple[FileMesh, dict[str, Any]] | None = None, commit_guard: Any = None,
) -> dict[str, Any]:
    body = _checked_registration(package)
    if isinstance(package, CadMeshReplayPackage):
        return _restore_cad_mesh(runtime, store, data_dir, package, lock, commit_guard=commit_guard)
    assert body is not None
    mesh, transform = prepared if prepared is not None else prepare_file_mesh(parse_file_mesh(body.msh_text), body.units, body.forward, body.up,
                                domain_planes=body.domain_planes, reflect_planes=body.reflect_planes,
                                remove_lid_planes=body.remove_lid_planes, roles=body.driven_roles(), auto_cut=body.auto_cut,
                                historical_reconstruction=True)
    # Reconstruct, do not trust a packaged solver mesh or a transform matrix.
    reconstructed = mesh_text(mesh)
    if (_digest(package.solver_msh_text) != package.solver_sha256
            or reconstructed != package.solver_msh_text):
        raise ValueError("The solver mesh does not match the original mesh and declared transform.")

    def validate_record(candidate: dict[str, Any]) -> None:
        _validate_file_request(package.request, candidate)
        runtime._validate_imported_model_setup(package.request.geometry, candidate)
        # The admitted hashes must describe the packaged original and transform.
        if (package.request.geometry.manifest_sha256 != candidate["manifest_sha256"]
                or package.request.geometry.artifact_sha256 != candidate["artifact_sha256"]):
            raise ValueError("The request hashes do not match the packaged mesh and assignments.")

    # The same original prepared the same way is one retained mesh, so a lost
    # response or simultaneous open reuses it (models_api.register_mesh). One
    # backend owns this data directory; the lock keeps the two opens in order.
    # A replay in progress holds off prepared-mesh collection until it answers.
    with lock, prepared_mesh_use():
        record = register_mesh(store, data_dir, body, validate_record=validate_record, prepared=(mesh, transform), commit_guard=commit_guard)
        request = package.request.model_copy(deep=True)
        request.geometry.ingest_id = record["ingest_id"]
        request.geometry.manifest_sha256 = record["manifest_sha256"]
        request.geometry.artifact_sha256 = record["artifact_sha256"]
        request.parent_job_id = None
        request.client_request_id = None
        runtime._validate_imported_model_setup(request.geometry, record)
        return {
            "record": {
                **public_record(record, file_model_id(record["artifact_sha256"])),
                "msh_text": reconstructed,
            },
            "request": request.model_dump(mode="json"),
        }


def _surface_parts(mesh: FileMesh) -> np.ndarray:
    """One row per connected piece of each tagged surface: what its triangulation does not change.

    The tag and the Euler characteristic (a hole, a handle or a tear changes
    it), then the piece's area, area vector, first moment and enclosed-volume
    integral, which move with its size, facing, place and winding.
    """

    from hornlab_mesher.symmetry import edge_connected_components

    rows = []
    for tag in np.unique(mesh.tags):
        tagged = mesh.triangles[mesh.tags == tag]
        pieces = edge_connected_components(tagged)
        for piece in np.unique(pieces):
            faces = tagged[pieces == piece]
            edges = np.unique(np.sort(faces[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1), axis=0)
            a, b, c = (mesh.points[faces[:, corner]] for corner in range(3))
            vectors = np.cross(b - a, c - a) / 2
            areas = np.linalg.norm(vectors, axis=1)
            rows.append([
                tag, len(np.unique(faces)) - len(edges) + len(faces),
                areas.sum(), *vectors.sum(axis=0), *(areas[:, None] * (a + b + c) / 3).sum(axis=0),
                (vectors * a).sum() / 3,
            ])
    return np.asarray(rows, dtype=float)


def _corner_distances_mm(mesh: FileMesh, other: FileMesh) -> np.ndarray:
    """How far each corner of ``mesh`` lies from ``other``'s surface of its tag, and the longest edge there."""

    return np.hstack([
        SkinDistanceIndex(other.points[other.triangles[other.tags == tag]] * 1000.0).query(
            mesh.points[np.unique(mesh.triangles[mesh.tags == tag])] * 1000.0, return_sizes=True)
        for tag in np.unique(other.tags)
    ])


def _other_surface(saved: FileMesh, rebuilt: FileMesh, deviation_mm: float) -> str | None:
    """Why ``saved`` is not another triangulation of ``rebuilt``'s tagged surface, or None.

    ``deviation_mm`` is how far ``rebuilt``'s triangles may be from the CAD
    surface. Both meshes have their corners on that surface, so a corner of one
    is off the other only by how far the triangle there cuts the curve short.
    """

    from scipy.optimize import linear_sum_assignment

    if saved.names != rebuilt.names or set(saved.tags) != set(rebuilt.tags):
        return "its surface groups are named or tagged differently"
    counts = len(saved.triangles), len(rebuilt.triangles)
    if not SAVED_MESH_COUNT_RATIO[0] <= counts[0] / counts[1] <= SAVED_MESH_COUNT_RATIO[1]:
        return f"it has {counts[0]} triangles where this model gives {counts[1]}"
    if len(np.unique(saved.triangles)) != len(saved.points):
        return "it has corners no triangle uses"
    corners = [np.stack((mesh.points.min(axis=0), mesh.points.max(axis=0))) for mesh in (saved, rebuilt)]
    # Where the outline is round, its farthest point need not be a corner of either.
    if np.abs(corners[0] - corners[1]).max() * 1000.0 > deviation_mm + SYMMETRY_SNAP_TOLERANCE_MM:
        return "its outer dimensions differ"
    ours, theirs = _surface_parts(rebuilt), _surface_parts(saved)
    if len(ours) != len(theirs):
        return "a surface has another shape, place, facing or opening"
    size = float(np.linalg.norm(corners[1][1] - corners[1][0]))
    allowed = SAVED_MESH_REL_TOLERANCE * ours[:, 2:3] * np.array([1.0] * 4 + [size] * 4)
    off = np.abs(theirs[None] - ours[:, None])
    same = (off[:, :, :2] == 0).all(axis=2) & (off[:, :, 2:] <= allowed[:, None]).all(axis=2)
    if not same[linear_sum_assignment(~same)].all():
        return "a surface has another shape, place, facing or opening"
    for mesh, other, limit_mm in ((saved, rebuilt, SAVED_MESH_DEVIATION_FACTOR * deviation_mm), (rebuilt, saved, np.inf)):
        apart, longest = _corner_distances_mm(mesh, other)
        allowed = np.minimum(limit_mm, SAVED_MESH_CHORD_FACTOR * longest) + SYMMETRY_SNAP_TOLERANCE_MM
        worst = int((apart - allowed).argmax())
        if apart[worst] > allowed[worst]:
            return f"a corner is {apart[worst]:.3g} mm off the other mesh, where {allowed[worst]:.3g} mm is allowed"
    return None


def _saved_mesh_build(
    built: Mapping[str, Any], saved_text: str, transition_mm: float,
) -> tuple[dict[str, Any] | None, str | None]:
    """``built`` with the replay file's mesh in place of its own, or why that mesh is not used.

    ``(None, None)`` when both are the same bytes: the ordinary build stands.
    The saved mesh must be the surface this build just meshed, and is judged
    and described by what judges and describes every prepared CAD mesh
    (``describe_solver_mesh``). What could only be measured while meshing the
    CAD model is left out. ``transition_mm`` is the request's.
    """

    from hornlab_mesher import OccSurfaceRole, estimate_solve_cost
    from hornlab_mesher.step_import import StepFaceGroup, StepLabelSelector, mesh_frequency_validation

    if saved_text == built["msh_text"]:
        return None, None
    planes = imported_domain_planes(built)
    measured = built["metadata"]
    deviation = measured.get("surface_deviation") or {}
    # At least what was asked, which is all that is known where the build could not measure itself.
    deviation_mm = float(measured["surface_deviation_mm"])
    peak_mm = float(deviation.get("peak_mm") or 0.0)
    if peak_mm <= BELIEVABLE_DEVIATION_FACTOR * float(deviation.get("peak_facet_longest_edge_mm") or 0.0):
        deviation_mm = max(deviation_mm, peak_mm)
    try:
        saved = parse_file_mesh(saved_text)
        problem = _other_surface(saved, parse_file_mesh(str(built["msh_text"])), deviation_mm)
        if problem is not None:
            return None, problem
        points_mm = saved.points * 1000.0
        frequency = mesh_frequency_validation(
            points_mm, saved.triangles, saved.tags,
            [StepFaceGroup(str(source["name"]), StepLabelSelector(str(source["name"])), OccSurfaceRole(str(source["name"])),
                           tag=int(source["tag"]), resolution_mm=float(source["requested_resolution_mm"]))
             for source in measured["mesh_frequency_validation"]["per_source"].values()],
            unit_scale_to_m=1.0e-3, requested_max_frequency_hz=None, transition_mm=transition_mm,
        )
        described = describe_solver_mesh(
            points_mm, saved.triangles, saved.tags, frequency=frequency, domain_planes=planes,
            # The same surface, wound the same way: the same warnings hold.
            orientation_warnings=_orientation_warnings(measured["postprocess"]),
        )
    except (ValueError, ImportedMeshError, MeshTooLarge, SolverMemoryTooLarge) as exc:
        return None, str(exc)
    verification = described["symmetry_verification"]
    if planes and not verification["verified"]:
        return None, f"its symmetry cut does not verify: {verification['reason']}"
    adopted = {
        **built,
        "msh_text": saved_text,
        "stats": described["stats"],
        "integrity": described["integrity"],
        "metadata": {
            # The settings; the steps and results of meshing stay with the rebuilt mesh.
            **{key: measured[key] for key in ("surface_deviation_mm", "tag_namespace", "tag_map", "occ_tessellation")},
            "element_shape": described["integrity"]["element_quality"],
            "mesh_frequency_validation": frequency,
            # Marks the record's mesh as the replay file's own.
            "adopted_from_replay": {"rebuilt_mesh_sha256": _digest(str(built["msh_text"]))},
        },
        "symmetry_verification": {**(built.get("symmetry_verification") or {}), **verification},
        "sizing_estimate": {
            **built["sizing_estimate"], "measured": estimate_solve_cost(len(saved.triangles)).to_dict(),
        },
    }
    if built.get("reflection"):
        # A reflection keeps every area, so the saved mesh had these before it too.
        areas = {str(tag): area for tag, area in _tag_areas(points_mm, saved.triangles, saved.tags).items()}
        reflection = {**built["reflection"], "final_tag_areas": areas}
        if "tag_areas" in reflection:
            reflection.update(triangle_count=len(saved.triangles),
                              tag_areas={tag: {"before": area, "after": area} for tag, area in areas.items()})
        adopted["reflection"] = reflection
    return adopted, None


def _restore_cad_mesh(runtime: Any, store: Any, data_dir: Path, package: CadMeshReplayPackage,
                            lock: Any, *, commit_guard: Any = None) -> dict[str, Any]:
    from server.mesh.imported import SYMMETRY_RULES
    from server.mesh.prepared_record import solve_model_sha256

    manifest = _cad_manifest(package.manifest_text)
    # The originals are always prepared by this build. When that gives the
    # package's mesh byte for byte, a package this build's symmetry rules
    # exported must come back whole: the same interpretation, the same solve
    # identity. One exported under any other rules (none recorded, ``-v1``..
    # ``-v4``, or a newer build's) must give the same interpretation and the
    # same symmetry decision, and the package's own solve identity must be the
    # one its symmetry report gives that record.
    #
    # When only the triangulation differs (another gmsh, another platform),
    # the record adopts the package's mesh (``_saved_mesh_build``). The
    # interpretation is then compared without what was counted on a mesh, and
    # the package's own decision and solve identity must be the ones its mesh
    # and interpretation give that record. Anything else keeps the rebuilt
    # mesh, and the comparison below refuses it.
    package_rules = package.interpretation.symmetry.get("symmetry_rules")
    other_rules = package_rules != SYMMETRY_RULES
    saved_mesh_problem: str | None = None

    def adopt_mesh(built: Mapping[str, Any]) -> dict[str, Any] | None:
        nonlocal saved_mesh_problem
        adopted, saved_mesh_problem = _saved_mesh_build(
            built, package.solver_msh_text, float(package.request.geometry.mesh.transition_mm))
        return adopted

    def validate_record(record: dict[str, Any]) -> None:
        other_mesh = "adopted_from_replay" in ((record.get("mesh") or {}).get("metadata") or {})
        try:
            _validate_cad_request(package.request, record)
        except ValueError as exc:
            raise CadReplayMismatch(str(exc), ["cad_request"]) from exc
        try:
            runtime._validate_imported_model_setup(package.request.geometry, record)
        except ValueError as exc:
            raise CadReplayMismatch(str(exc), ["imported_model_setup"]) from exc
        try:
            form = CadReplayInterpretation.from_record(record).solve_form(other_rules=other_rules, other_mesh=other_mesh)
            expected_form = package.interpretation.solve_form(other_rules=other_rules, other_mesh=other_mesh)
        except ValueError as exc:
            raise CadReplayMismatch(str(exc), ["retained_interpretation"]) from exc
        try:
            preparation = _cad_preparation(record)
        except ValueError as exc:
            raise CadReplayMismatch(str(exc), ["cad_preparation"]) from exc
        # The record as the package states it, where the two may differ.
        sealed = dict(record)
        if other_rules:
            sealed["symmetry"] = package.interpretation.symmetry
        if other_mesh:
            sealed["domain_interpretation"] = package.interpretation.domain_interpretation
            sealed["domain_decision"] = package.interpretation.domain_decision
        failed = [name for name, differs in (
            ("manifest_sha256", record["manifest_sha256"] != package.request.geometry.manifest_sha256),
            ("artifact_sha256", record["artifact_sha256"] != package.request.geometry.artifact_sha256),
            ("preparation", preparation != package.preparation),
        ) if differs]
        failed += [f"interpretation.{field}" for field in CadReplayInterpretation.model_fields
                   if getattr(form, field) != getattr(expected_form, field)]
        if other_mesh and decision_problem(sealed) is not None:
            failed.append("package_domain_decision")
        if solve_model_sha256(sealed) != package.solve_model_sha256:
            failed.append("solve_model_sha256")
        try:
            actual_mesh = read_verified_import_mesh(record)
        except ImportedMeshArtifactError:
            # Do not expose the local artifact path in a replay refusal.
            actual_mesh = None
        if actual_mesh is None or actual_mesh != package.solver_msh_text:
            failed.append("solver_mesh")
        if failed:
            raise CadReplayMismatch(CAD_REPLAY_OTHER_RULES if other_rules else CAD_REPLAY_MISMATCH, failed)

    # Use the same strict bundle reader and ingest writer as a CAD delivery.
    # No packaged record, cache sidecar, matrix or approval is adopted; its
    # solver mesh is only as ``adopt_mesh`` allows.
    with lock, prepared_mesh_use(), tempfile.TemporaryDirectory(prefix="wg-replay-", dir=temporary_directory_root()) as temporary:
        root = Path(temporary) / "replay.wgreturn"
        root.mkdir()
        (root / "wgreturn.json").write_bytes(package.manifest_text.encode("utf-8"))
        expected = {name for name, member in manifest["files"].items() if member.get("purpose") != "cad-document"}
        if set(package.members_base64) != expected:
            raise ValueError("The replay package has missing or extra CAD originals. Open an unchanged exported package.")
        for name, encoded in package.members_base64.items():
            normalized, _ = _portable_member_name(name, "replay member")
            target = root / normalized
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(encoded, validate=True))
        bundle = read_snapshot(root, retained=True)
        if bundle.manifest_sha256 != package.request.geometry.manifest_sha256:
            raise ValueError("The CAD manifest checksum does not match the recorded request.")
        prep_options = package.preparation.model_dump(mode="json")
        try:
            record = ingest_bundle(root, package.request.geometry.mesh.model_dump(mode="json"), [], store, data_dir,
                prep_options=prep_options, retained_copy=True, defer_viewport=True,
                validate_record=validate_record, reuse_existing=True, adopt_mesh=adopt_mesh, commit_guard=commit_guard,
                # A replay tests every plane itself and leaves the store alone.
                symmetry_verdict_store=False)
        except CadReplayMismatch as exc:
            # Which comparison failed is the developers' (a real earlier
            # package refused, or a defect in this check); the user's message
            # only says what happened and what to do.
            record_preparation_diagnostic(
                "cad-replay-mismatch",
                {"manifest_sha256": package.request.geometry.manifest_sha256,
                 "package_symmetry_rules": package_rules, "symmetry_rules": SYMMETRY_RULES,
                 "failed": list(exc.failed), "saved_mesh_problem": saved_mesh_problem},
                phase="mesh-replay", names=[str((manifest.get("document") or {}).get("name") or "")],
            )
            raise
        suggestion = ensure_frame_suggestion(store, record)
        choice = decide_record_frame(store, record, suggestion)
        if choice is not None:
            if choice.axis != package.preparation.solver_frame:
                raise ValueError("This WG version chooses another automatic solver frame for this model. Open with the exporting version, or prepare the model and start a new solve.")
            store_frame_decision(store, record, choice, suggestion)
        request = package.request.model_copy(deep=True)
        request.geometry.ingest_id = record["ingest_id"]
        request.parent_job_id = None
        request.client_request_id = None
        store.touch_ingest(record["ingest_id"])
        # CAD's existing rail consumes its ordinary public ingestion record.
        return {"record": {**record, "producer": "cad", "model_id": store.get_ingest(record["ingest_id"])["model_id"],
                           "msh_text": package.solver_msh_text},
                "request": request.model_dump(mode="json")}


def mount_mesh_replay(application: FastAPI) -> None:
    router = APIRouter(tags=["Mesh replay"])
    runtime = application.state.jobs_runtime
    store = application.state.cadlink_store
    lock = threading.Lock()

    @router.get("/api/jobs/{job_id}/mesh-replay")
    async def export_package(job_id: str, http_request: Request, response: Response) -> dict[str, Any]:
        with request_operation(http_request, ("resolve", "mesh", "check", "write")) as operation:
            try:
                operation.check()
                captured = await asyncio.to_thread(capture_mesh_replay, runtime, store, job_id)
                operation.check()
                operation.progress("resolve")
                prepared = await prepare_registration(captured.registration, operation.check, historical_reconstruction=True) if isinstance(captured, CapturedReplayInputs) else None
                operation.check()
                operation.progress("mesh")
                package = await asyncio.to_thread(encode_mesh_replay, captured, prepared=prepared)
                operation.check()
                operation.progress("check")
                operation.progress("write")
                operation.attach(response)
                return package
            except LookupError as exc:
                raise HTTPException(404, str(exc)) from exc
            except (OSError, UnicodeError, ValueError) as exc:
                raise HTTPException(409, str(exc)) from exc

    @router.post("/api/mesh-replay")
    async def open_package(body: ReplayPackage, http_request: Request) -> dict[str, Any]:
        if runtime._restart_pending():
            raise HTTPException(409, "WG is about to restart for an update. Open this run after the restart.")
        cancellation = RequestCancellation(http_request.is_disconnected)
        try:
            registration = await asyncio.to_thread(_checked_registration, body)
            guard = begin_file_preparation(application, file_model_id(body.original_sha256 if isinstance(body, MeshReplayPackage) else body.solver_sha256), http_request, body.content_sha256)
            cancellation.commit_guard = guard
            prepared = await prepare_registration(registration, cancellation.check, historical_reconstruction=True) if registration is not None else None
            cancellation.check()
            restored = await asyncio.to_thread(
                restore_mesh_replay, runtime, store, Path(application.state.data_dir), body, lock,
                prepared=prepared, commit_guard=cancellation.current,
            )
            cancellation.check()
            if isinstance(body, CadMeshReplayPackage):
                # Read-only ordinary geometry admission, with no job allocation.
                await runtime._validate_imported_submission(read_request(restored["request"]))
            return restored
        except ClientDisconnected as exc:
            raise HTTPException(499, "Opening this mesh was cancelled. Select the run again.") from exc
        except (StaleAttempt, PreparationSuperseded) as exc:
            raise HTTPException(409, "A newer mesh is already on screen.") from exc
        except (MesherChildError, MesherCrashError, ChildRefusal) as exc:
            raise HTTPException(422, str(exc)) from exc
        except (OSError, UnicodeError, ValueError) as exc:
            raise HTTPException(422, str(exc)) from exc
        finally:
            cancellation.close()

    application.include_router(router)

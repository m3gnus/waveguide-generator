"""CAD-return ingestion orchestration, freshness verdicts, and CAS storage."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
import contextlib
from dataclasses import dataclass
import hashlib
from importlib.metadata import PackageNotFoundError, version
import json
import logging
import math
import os
from pathlib import Path
import secrets
import shutil
import stat
import time
from typing import Any

from server.platform.json_file import staged_json, write_json_atomic
from server.contracts.canonical import canonical_normalized_bytes as _canonical
from server.contracts.geometry import DOMAIN_FRACTION_BY_PLANE_COUNT, beat_supports_cut_planes

from server.cadlink.intake.isolated import (
    build_coupled_mesh_isolated,
    build_fem_region_mesh_isolated,
    build_imported_mesh_isolated,
    build_imported_viewport_mesh_isolated,
)
from server.cadlink.intake.isolation import ChildRefusal, MESH_BUDGET
from server.cadlink.build_flags import fem_regions_enabled
from server.cadlink.limits import MAX_WGRETURN_JSON_BYTES
from server.cadlink.store import CadLinkStore, StaleAttempt
from server.cadlink.snapshot_mesh import SnapshotMesh, snapshot_mesh
from server.jobs.design_reader import parse
from server.preview.geometry_identity import geometry_hash_for_design
from server.mesh.imported import (
    ImportedMeshDependencyError,
    RoleResolutionError,
    validate_imported_sizes,
    verify_artifact_reduced_orientation,
)
from server.mesh.artifact import mesh_text_sha256, read_verified_import_mesh
from server.mesh.errors import MeshTooLarge, SolverMemoryTooLarge
from server.mesh.prepared_gc import prepared_mesh_use
from server.mesh.prepared_record import seal_prepared_record, solve_model_sha256 as solve_model_sha256
from server.integration.mesher_identity import mesher_identity
from server.platform.paths import data_paths
from server.platform.staging import publish_staging_directory
from server.solver.imported import imported_domain_planes

from server.cadlink.interpretation.cut_recovery import (
    ASYMMETRIC_SECTION,
    MESH_DENIED,
    CutRecovery,
    Failure,
    assess_cut_recovery,
    cut_plane_options,
    frame_flip_problem,
    recovery_options,
    reflected_cad_planes,
    side_of_source,
)
from server.cadlink.interpretation.domain_decision import decide_domain_and_frame
from server.cadlink.interpretation.domain_interpretation import (
    DECLARATION,
    READING_AS_SHOWN,
    USER,
    USER_LINEAGE,
    DomainPlan,
    EvidenceOutcome,
    apply_evidence,
    evidence_refusal_message,
    interpretation_finding,
    observe_record_mesh,
)
from server.cadlink.intake.readings import remember_provenance_reading, resolve_domain_plan
from server.cadlink.interpretation.solver_frame import (
    AS_MODELLED,
    allowed_axes,
    frame_matrix,
    frame_spec,
    is_unlinked_manifest,
    record_solver_frame,
    spec_matrix,
)
from server.cadlink.intake.readings import resolve_for_manifest
from server.cadlink.wgreturn import (
    WgReturnBundle,
    WgReturnChanged,
    WgReturnError,
    WgReturnIntegrityError,
    declared_domain_planes,
    read_wgreturn,
)


logger = logging.getLogger(__name__)


# v4 verifies the auto-cut against the meshed boundary and recentres a
# vertically offset return onto its mirror plane, so a v3 mesh is a different
# artifact for the same inputs and must not be served from the cache.
# v5: the meshing stage now records a geometric self-intersection report, so a
# v4 sidecar would be reused without one and its mesh would go unchecked.
# Element sizing moved from a segments-per-2pi curvature rule to a constant-
# sagitta field (``IMPORTED_SURFACE_DEVIATION_MM``) WITHOUT a contract bump, and
# that is a deliberate decision rather than an oversight.
#
# A bump would be the conservative choice: it would invalidate every cached mesh
# so that no design could hold one mesh from each rule. It would also silently
# re-mesh every existing CAD project on its next ingest and move its acoustics,
# for projects whose owners did not ask for a new mesh. the maintainer chose to leave
# existing projects alone and have the new rule govern from the next ingest
# onwards (2026-08-27).
#
# What makes that safe rather than merely cheap is that the two rules are
# already distinguishable per mesh: ``build_imported_mesh`` records its OCC
# settings under ``occ_tessellation``, where a segments mesh carries
# ``curvature_segments`` and a sagitta mesh carries ``surface_deviation_mm``.
# The mix is visible in the artifact, not hidden behind a shared version string.
# Anything that changes a project's inputs re-keys it into the new rule anyway.
IMPORT_MESH_PIPELINE_CONTRACT = "wg-import-solve-v5"
IMPORT_VIEWPORT_PIPELINE_CONTRACT = "wg-import-viewport-v2"
# The semantics every v5 key so far was made under: the fingerprint of
# ``meshing_semantics()`` as those constants stand. A mesh key names the
# semantics only when they differ from these. So no existing key changes and no
# project re-meshes (the 2026-08-27 decision above still holds), while any later
# change of a WG-internal sizing constant, with every keyed input unchanged, is
# a distinct preparation identity (docs/architecture/CAD-OPERATIONS.md,
# "Preparation identity"). Retained runs keep the mesh their record names.
_BASELINE_MESHING_SEMANTICS = "sha256:79aa14dff0812302be2bd64c494913fd39f370466ca80458ce285f6a63c173c8"


def meshing_semantics() -> dict[str, Any]:
    """The WG-internal constants that decide what a solver mesh is for given inputs."""

    from server.mesh import imported as meshing
    from hornlab_mesher import tessellation
    from hornlab_mesher.symmetry import TOLERANCES as CAD_MIRROR_TOLERANCES

    semantics = {
        "surface_deviation_mm": meshing.IMPORTED_SURFACE_DEVIATION_MM,
        "surface_deviation_min_mm": meshing.IMPORTED_SURFACE_DEVIATION_MIN_MM,
        "surface_deviation_max_mm": meshing.IMPORTED_SURFACE_DEVIATION_MAX_MM,
        "sagitta_flat_curvature": tessellation._SAGITTA_FLAT_CURVATURE,
        "sagitta_grid_samples": tessellation._SAGITTA_GRID_SAMPLES,
        "sagitta_quantise_log": tessellation._SAGITTA_QUANTISE_LOG,
        # M1c-auto lets an already-cut open shell reduce on a second valid
        # plane. Older cached declared halves must not be reused as halves.
        "precut_reduction_contract": "smallest-domain-v1",
        # Padded OCC bounds no longer turn a planar B-spline cut rim into a
        # crossing curve. Re-evaluate preparations refused under the old guard.
        "precut_section_contract": "planar-line-moments-v1",
        # Failed cut recovery discards provisional cuts before domain gates.
        "cut_recovery_fallback": "full-domain-v1",
        # A linked return is recentred by the y of its returned throat -- the
        # throat axis's pierce point of the throat plane, which is also its
        # observation origin. Before this an offset WGLink return kept its
        # placement, so it was meshed as a half where its design solves as a
        # quarter; those cached halves must not be served again.
        "linked_return_frame": "recentred-throat-centre-v1",
        # One reduced-mesh check (hornlab_mesher.symmetry.verify_reduced_mesh)
        # also refuses a face lying in a cut plane, and a failed reduction now
        # gives up one WG cut at a time (x0 kept first) instead of every one:
        # a cached whole model may now be a half.
        "reduced_verification": "shared-verify-reduced-mesh-v1",
        "degrade_policy": "per-plane-v1",
        # Stage 4b: the mirror test also refuses a one-sided small hole, boss
        # or sharp edge (a plane cut before may now be kept whole): cached
        # meshes are rebuilt.
        "mirror_check": "certified-tessellation-small-features-v1",
        # Solids cut as solids: the same faces renumbered, other mesh bytes.
        "cut_route": "solids-as-solids-v1",
        # Stage 4c: open shells (and a solid cut that fails) cut as one shell:
        # the same faces renumbered, a lost periodic face converted alone.
        "shell_cut": "one-shell-v1",
        # Step E: one CAD mirror-matching tolerance, 1 % of the diagonal (was
        # 0.05 %): a model kept whole before may now be a half or a quarter.
        "mirror_tolerance_rel": CAD_MIRROR_TOLERANCES["fitted"].relative,
    }
    # Rounded: a constant computed at import (``math.log``) may differ in its
    # last bit between platforms' maths libraries, and the fingerprint must not.
    return {
        name: round(value, 12) if isinstance(value, float) else value
        for name, value in semantics.items()
    }


def meshing_semantics_fingerprint() -> str:
    return "sha256:" + hashlib.sha256(_canonical(meshing_semantics())).hexdigest()


#: The entries of :func:`meshing_semantics` that size the solve's surface mesh
#: and nothing else; every other entry decides the normalised model itself.
_SURFACE_SIZING_SEMANTICS = frozenset({
    "surface_deviation_mm",
    "surface_deviation_min_mm",
    "surface_deviation_max_mm",
    "sagitta_flat_curvature",
    "sagitta_grid_samples",
    "sagitta_quantise_log",
})


def _model_semantics_fingerprint() -> str:
    """The fingerprint of the semantics that decide the normalised model (not its sizing)."""

    model = {
        name: value
        for name, value in meshing_semantics().items()
        if name not in _SURFACE_SIZING_SEMANTICS
    }
    return "sha256:" + hashlib.sha256(_canonical(model)).hexdigest()


def _semantics_key_entry() -> dict[str, str]:
    fingerprint = meshing_semantics_fingerprint()
    return {} if fingerprint == _BASELINE_MESHING_SEMANTICS else {"meshing_semantics": fingerprint}


class IngestRefusal(ValueError):
    """A stage-labelled validation or consistency refusal."""

    def __init__(
        self,
        stage: str,
        message: str,
        *,
        reason_code: str | None = None,
        corruption: bool = False,
        symmetry_plane: str | None = None,
        area_drift_sources: list[str] | tuple[str, ...] = (),
        user_worded: bool = False,
    ) -> None:
        self.symmetry_plane = symmetry_plane
        self.stage = stage
        #: The refusal without its stage label.
        self.detail = message
        #: A modelling rule the user fixes in their model, stated in their
        #: terms: never WG's failure (``joblane.failure_codes``).
        self.user_worded = user_worded
        self.reason_code = reason_code
        self.corruption = corruption
        self.area_drift_sources = tuple(area_drift_sources)
        super().__init__(message if user_worded else f"{stage}: {message}")


def _fem_rule(exc: BaseException) -> bool:
    """A FEM region refusal the user fixes in their model: a typed region
    error (symmetry, a group its faces do not match), or the regions' shared
    wall-clock budget running out."""

    from server.mesh.fem_regions import FemRegionMeshError

    return isinstance(exc, FemRegionMeshError) or (
        isinstance(exc, ChildRefusal) and exc.details.get("budget_exhausted") is True
    )


def _finding_id(kind: str, identity: Any) -> str:
    digest = hashlib.sha256(_canonical({"kind": kind, "identity": identity})).hexdigest()[:16]
    return f"finding-{kind}-{digest}"


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "not-installed"


def _fingerprints_match(first: Any, second: Any) -> bool | None:
    """Compare two body fingerprints: ``True``/``False``, or ``None`` if unreadable.

    A non-finite volume or bound is unreadable evidence, never a match: every
    comparison against NaN is false, so without the check below a NaN would
    pass every tolerance test and read as an unmodified body.
    """
    if not isinstance(first, Mapping) or not isinstance(second, Mapping):
        return None
    try:
        if bool(first["is_solid"]) != bool(second["is_solid"]):
            return False
        volume_a = float(first["volume_mm3"])
        volume_b = float(second["volume_mm3"])
        if not (math.isfinite(volume_a) and math.isfinite(volume_b)):
            return None
        volume_tolerance = max(1.0e-3, 1.0e-6 * max(abs(volume_a), abs(volume_b)))
        if abs(volume_a - volume_b) > volume_tolerance:
            return False
        bbox_a = [float(item) for item in first["bbox_mm"]]
        bbox_b = [float(item) for item in second["bbox_mm"]]
        if len(bbox_a) != 6 or len(bbox_b) != 6:
            return None
        if not all(math.isfinite(value) for value in (*bbox_a, *bbox_b)):
            return None
        for left, right in zip(bbox_a, bbox_b, strict=True):
            tolerance = max(1.0e-4, 1.0e-7 * max(abs(left), abs(right)))
            if abs(left - right) > tolerance:
                return False
    except (KeyError, TypeError, ValueError):
        return None
    return True


def validate_registry_echoes(manifest: Mapping[str, Any], store: CadLinkStore) -> None:
    """Refuse a local ledger row that contradicts CAD's immutable echoes."""

    for instance in manifest["instances"]:
        row = store.get_export(str(instance["export_id"]))
        if row is None:
            continue
        comparisons = {
            "design_id": (row["design_id"], instance.get("design_id")),
            "sequence": (row["sequence"], instance.get("export_sequence")),
            "design_hash": (row["design_hash"], instance.get("design_hash")),
            "geometry_hash": (row["geometry_hash"], instance.get("geometry_hash")),
            "bundle_id": (row["bundle_id"], instance.get("origin_bundle_id")),
        }
        for field, (registered, echoed) in comparisons.items():
            if registered != echoed:
                raise IngestRefusal(
                    "stage 3 consistency gate",
                    f"export {instance['export_id']!r} contradicts {field}: "
                    f"registry={registered!r}, return={echoed!r}",
                    corruption=True,
                )


def validate_scope_inventory(manifest: Mapping[str, Any]) -> None:
    """Re-check CAD's exterior inventory before importing its STEP member."""

    included = list(manifest["scope"]["included"])
    expected = int(manifest["assembly"]["n_bodies_expected"])
    if len(included) != expected:
        raise IngestRefusal(
            "stage 2 scope gate",
            f"scope.included has {len(included)} exterior bodies but "
            f"assembly.n_bodies_expected is {expected}",
        )


def evaluate_instance_freshness(
    instance: Mapping[str, Any],
    store: CadLinkStore,
    *,
    recompute: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    """Prioritise freshness holds over body-edit notes and retain supporting facts."""

    instance_id = str(instance["instance_id"])
    evidence = instance["body_evidence"]
    body_state = str(evidence["local_body_state"])
    fingerprint_match = _fingerprints_match(
        evidence.get("baseline_fingerprint"), evidence.get("observed_fingerprint")
    )
    facts: list[dict[str, Any]] = []
    body_diverged = body_state in {"modified", "missing"} or (
        body_state == "unmodified" and fingerprint_match is False
    )
    if body_diverged:
        facts.append({"kind": "body-evidence-diverged", "local_body_state": body_state, "fingerprints_match": fingerprint_match})

    head = store.get_design(str(instance["design_id"]))
    design_changed = False
    generator_changed = False
    evidence_errors: list[str] = []
    recompute_error: str | None = None
    regenerated: str | None = None
    if head is None:
        facts.append({"kind": "registry-design-missing", "design_id": instance["design_id"]})
    else:
        if instance.get("design_hash") is None:
            evidence_errors.append("return is missing design_hash evidence")
        else:
            design_changed = str(head["design_hash"]) != str(instance["design_hash"])
            if design_changed:
                facts.append({"kind": "design-hash-changed", "registry": head["design_hash"], "return": instance["design_hash"]})
        if instance.get("geometry_hash") is None:
            evidence_errors.append("return is missing geometry_hash evidence")
        else:
            try:
                if recompute is not None:
                    regenerated = recompute(head)
                else:
                    regenerated = geometry_hash_for_design(parse(str(head["snapshot_text"])).design)
                generator_changed = regenerated != str(instance["geometry_hash"])
                if generator_changed:
                    facts.append({"kind": "geometry-hash-changed", "regenerated": regenerated, "return": instance["geometry_hash"]})
            except Exception as exc:  # freshness must never make ingestion crash
                recompute_error = f"{type(exc).__name__}: {exc}"
                evidence_errors.append(recompute_error)
        if body_state == "unknown" or fingerprint_match is None:
            evidence_errors.append("body evidence is missing or unreadable")
        for evidence_error in dict.fromkeys(evidence_errors):
            facts.append({"kind": "freshness-evidence-unreadable", "error": evidence_error})

    # A body edit is a note only when no other freshness difference needs review.
    if head is None:
        verdict = "missing_design"
        error = None
    elif design_changed:
        verdict = "design_changed"
        error = None
    elif generator_changed:
        verdict = "generator_changed"
        error = None
    elif evidence_errors:
        verdict = "unknown"
        error = "; ".join(dict.fromkeys(evidence_errors))
    elif body_diverged:
        verdict = "body_modified"
        error = None
    else:
        verdict = "current"
        error = None
    result = {
        "instance_id": instance_id,
        "verdict": verdict,
        "local_body_state": body_state,
        "fingerprints_match": fingerprint_match,
        "error": error,
        "facts": facts,
        "finding_id": None,
    }
    if verdict != "current":
        result["finding_id"] = _finding_id("freshness", {"instance_id": instance_id, "verdict": verdict})
    return result


def compute_freshness(
    manifest: Mapping[str, Any],
    store: CadLinkStore,
    *,
    recompute: Callable[[Mapping[str, Any]], str] | None = None,
) -> dict[str, Any]:
    if not manifest["instances"]:
        finding_id = _finding_id("freshness", {"verdict": "unlinked"})
        return {"verdict": "unlinked", "instances": [], "finding_id": finding_id}
    results = [
        evaluate_instance_freshness(instance, store, recompute=recompute)
        for instance in manifest["instances"]
    ]
    return {"verdict": "per-instance", "instances": results}


def instance_identity_inventory(
    manifest: Mapping[str, Any], *, selected_instance_id: str | None
) -> dict[str, Any]:
    """Project the return's body/placement/source/channel addressing graph.

    ``design_id`` and ``export_id`` intentionally do not appear as join keys:
    repeated placements can share both.  Every downstream identity is rooted
    at the CAD-authored ``instance_id`` and keeps the artifact's native body,
    source, and default-channel addresses intact.
    """

    raw_sources = list(manifest["sources"])
    included = list(manifest["scope"]["included"])
    inventory = []
    for instance in manifest["instances"]:
        instance_id = str(instance["instance_id"])
        sources = [
            source
            for source in raw_sources
            if source.get("instance_id") == instance_id
        ]
        inventory.append(
            {
                "instance_id": instance_id,
                "design_id": instance.get("design_id"),
                "body_object_ids": sorted(
                    str(body["object_id"])
                    for body in included
                    if body.get("wglink_instance_id") == instance_id
                ),
                "assembly_from_link": instance["assembly_from_link"],
                "source_ids": sorted(str(source["id"]) for source in sources),
                "default_drive_channel_ids": sorted(
                    {str(source["default_drive_channel_id"]) for source in sources}
                ),
            }
        )
    return {
        "schema_version": 1,
        "selected_instance_id": selected_instance_id,
        "solver_anchor_instance_id": manifest["coordinate_system"].get(
            "solver_anchor_instance_id"
        ),
        "instances": sorted(inventory, key=lambda item: item["instance_id"]),
    }


#: Bodies left out on purpose -- hidden, or excluded with Declare Body -- are
#: information, never a blocking finding, whatever severity an older add-in
#: states. One carrying a painted source is refused by the add-in itself.
_DELIBERATE_SKIPS = frozenset({"hidden_body", "excluded_body"})


def _scope_findings(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    findings = []
    for index, skip in enumerate(manifest["scope"]["skipped"]):
        if skip.get("severity") != "degraded" or skip.get("kind") in _DELIBERATE_SKIPS:
            continue
        identity = {
            "index": index,
            "object_id": skip.get("object_id"),
            "kind": skip.get("kind"),
            "reason": skip.get("reason"),
        }
        findings.append(
            {
                "id": _finding_id("scope-degradation", identity),
                "kind": "scope-degradation",
                "blocking": True,
                "evidence_path": f"$.scope.skipped[{index}]",
                "object_id": skip.get("object_id"),
                "reason": skip.get("reason"),
            }
        )
    return findings


def _linked_design_expectation(manifest: Mapping[str, Any], anchor_id: Any) -> dict[str, Any] | None:
    """What a linked return's design gives: WG's own verdict for the echoed config.

    ``instances[].config`` is the design config WG shipped with the export,
    echoed back by the CAD app (``recorded_vertical_offset_mm``). None for a
    return with no WG instance, a config this build cannot read, or a design
    WG cannot sample (a native formula, a sampling failure): the geometry's
    own verdict is then what the decision expects. ``resolve_symmetry`` is
    memoised on the design's mesher config, so a design open in this session
    (``POST /api/design/symmetry``) costs nothing here; a cold one about 1 s.
    """

    if anchor_id is None:
        return None
    instance = next(
        (item for item in manifest["instances"] if str(item.get("instance_id")) == str(anchor_id)),
        None,
    )
    config = instance.get("config") if isinstance(instance, Mapping) else None
    if not isinstance(config, Mapping):
        return None
    from server.jobs.design_reader import read_design
    from server.solver.domain_record import design_expectation
    from server.solver.symmetry import resolution_was_sampled, resolve_symmetry

    try:
        # The one saved-design reader: an older echoed config is migrated.
        design = read_design(dict(config))
    except (ValueError, TypeError, KeyError):
        return None
    resolution = resolve_symmetry(design)
    return design_expectation(resolution, sampled=resolution_was_sampled(resolution))


def _stale_link_findings(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A note for each included body the add-in marked degraded.

    The add-in marks an included body degraded when it comes from a linked
    component that is out of date in Fusion: the STEP holds the copy Fusion
    shows, so it solves, but the user must hear why the scope is degraded
    and how to bring the link up to date.
    """

    findings = []
    for index, item in enumerate(manifest["scope"]["included"]):
        if item.get("severity") != "degraded" and item.get("external_reference") != "resolved-stale":
            continue
        name = item.get("name") or item.get("object_id") or "A body"
        identity = {"index": index, "object_id": item.get("object_id")}
        findings.append(
            {
                "id": _finding_id("stale-linked-body", identity),
                "kind": "stale-linked-body",
                "blocking": False,
                "evidence_path": f"$.scope.included[{index}]",
                "object_id": item.get("object_id"),
                "reason": (
                    f"{name} comes from a linked component that is out of date in Fusion, "
                    "so WG solves the copy Fusion shows now. To solve the latest version, "
                    "update the out-of-date link in Fusion and send the model again."
                ),
            }
        )
    return findings


CAD_DOCUMENT_PURPOSE = "cad-document"


def cad_document_member(manifest: Mapping[str, Any]) -> str | None:
    """The captured native CAD file in a return bundle, if the add-in wrote one."""

    files = manifest.get("files")
    if not isinstance(files, Mapping):
        return None
    for name, record in files.items():
        if isinstance(record, Mapping) and record.get("purpose") == CAD_DOCUMENT_PURPOSE:
            return str(name)
    return None


#: How long a `.wg2-import-bundle-*` directory must have gone untouched before
#: it counts as abandoned. A staging directory is only ever a copy of one
#: bundle, whose largest member is capped at `MAX_STEP_INPUT_BYTES`, so no live
#: copy can still be running a day after its directory was last written to --
#: while a copy that a kill or a power cut left behind never will be again.
_ABANDONED_STAGING_AGE = 24 * 60 * 60
_STAGING_PREFIX = ".wg2-import-bundle-"
#: A retained copy that was replaced waits here, beside the copy that replaced
#: it, until the publication it was moved aside for has gone through.
_SUPERSEDED_SUFFIX = ".superseded-"


def _is_the_bundle(copy: Path, bundle: WgReturnBundle) -> bool:
    """Whether the tree at `copy` still is the bundle whose digest names it.

    Re-reading is what makes this a check rather than a hope: `read_wgreturn`
    hashes every member against the manifest's own table, and derives
    `manifest_sha256` from the manifest bytes. So an equal `manifest_sha256`
    says the whole tree is byte-for-byte what was accepted -- apart from the
    captured CAD document, which WG deliberately does not keep.

    The `artifact_sha256` comparison below is *implied* by that equality rather
    than independent of it -- it is the assembly's declared hash, read out of
    the same manifest (`wgreturn.py`, `read_wgreturn`). It is kept as a cheap
    restatement of what this copy is for, not as a second check.
    """

    try:
        found = read_wgreturn(copy, absent_purposes=frozenset({CAD_DOCUMENT_PURPOSE}))
    except (WgReturnError, OSError, ValueError):
        return False
    return (
        found.manifest_sha256 == bundle.manifest_sha256
        and found.artifact_sha256 == bundle.artifact_sha256
    )


def _copy_member(source: str, destination: str) -> None:
    """`shutil.copy2`, and then get the bytes it wrote onto the disk.

    `os.replace` orders the copy against concurrent *readers*; it is not a
    durability barrier. On APFS, and on ext4's default `data=ordered`, the
    rename can reach stable storage while the file data has not, so an unclean
    shutdown can leave a tree of holes under a name that asserts a manifest
    digest -- the one corruption content addressing cannot express.

    The flush is on a descriptor opened for *writing*, as every other flush in
    this application is. `os.fsync` is `_commit()` on Windows, which calls
    `FlushFileBuffers`; that API wants `GENERIC_WRITE` on the handle and fails
    with `ERROR_ACCESS_DENIED` otherwise, so flushing the read descriptor a
    verification pass would open is documented to fail there.

    A filesystem that refuses the flush anyway costs this copy its durability
    across a crash, and nothing else: a torn copy is caught and replaced when
    it is read (`_is_the_bundle`, `preparation._retained_manifest`). Failing
    the retention instead would take CAD Link down for the sake of hardening.
    """

    shutil.copy2(source, destination)
    # `copy2` preserves the source's mode, and a member the user or Fusion
    # marked read-only cannot then be opened for writing -- on Windows that is
    # the read-only attribute, and the open fails there too. The write bit goes
    # back before the copy is published, so the member keeps the mode it came
    # with; without this the flush is silently skipped for exactly those files.
    restore: int | None = None
    try:
        mode = os.stat(destination).st_mode
        if not mode & stat.S_IWUSR:
            os.chmod(destination, mode | stat.S_IWUSR)
            restore = mode
        descriptor = os.open(destination, os.O_WRONLY)
    except OSError as exc:
        # Everything here is best effort, including finding out the mode: the
        # docstring above promises that a flush WG cannot perform costs this
        # copy its durability and nothing else, and raising out of the copy
        # would cost the retention instead.
        logger.warning("Could not open %s to flush it: %s", Path(destination).name, exc)
        _restore_mode(destination, restore)
        return
    try:
        os.fsync(descriptor)
    except OSError as exc:
        logger.warning(
            "This filesystem refused to flush %s, so WG's copy of it is not "
            "crash-durable; a torn copy is replaced when it is read. (%s)",
            Path(destination).name,
            exc,
        )
    finally:
        os.close(descriptor)
        _restore_mode(destination, restore)


def _restore_mode(path: str, mode: int | None) -> None:
    """Put back a mode `_copy_member` widened so it could flush the file."""

    if mode is None:
        return
    with contextlib.suppress(OSError):
        os.chmod(path, mode)


def _flush_tree(staged: Path) -> None:
    """Flush the staged tree's directories; `_copy_member` flushed its files.

    The directory entries matter as much as the bytes: a member name may carry
    path segments (`wgreturn.py`, `_portable_member_name`), and a rename that
    is durable while an intermediate directory's entry is not leaves exactly
    the tree-of-holes state the file flushes exist to prevent.
    """

    for member in sorted(staged.rglob("*")):
        if member.is_dir() and not member.is_symlink():
            _flush_directory(member)
    _flush_directory(staged)


def _flush_directory(path: Path) -> None:
    """Best effort: a directory cannot be opened for `fsync` on Windows."""

    if os.name == "nt":
        return
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _sweep_abandoned_staging(parent: Path, keep: Path, *, cache_json: bool = False) -> None:
    """Remove staging leftovers nothing can still be using.

    Only known staging directories, superseded copies, or cache JSON stages,
    by the entry's own modification time, so a copy another attempt is
    making right now is left alone -- and a retained `<digest>.wgreturn` copy,
    however old, is never a candidate.
    """

    cutoff = time.time() - _ABANDONED_STAGING_AGE
    try:
        candidates = list(parent.iterdir())
    except OSError:
        return
    for candidate in candidates:
        leftover = (
            candidate.name.startswith((_STAGING_PREFIX, ".wg2-import-mesh-", ".wg2-import-viewport-"))
            or _SUPERSEDED_SUFFIX in candidate.name
        )
        json_stage = cache_json and candidate.name.startswith(".") and ".json." in candidate.name
        if candidate == keep or not (leftover or json_stage):
            continue
        try:
            if candidate.is_symlink() or not (candidate.is_file() if json_stage else candidate.is_dir()):
                continue
            if candidate.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        logger.info("Removing an abandoned import staging leftover: %s", candidate.name)
        if json_stage:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            shutil.rmtree(candidate, ignore_errors=True)


def copy_manifest_bytes(copy: Path) -> bytes | None:
    """A retained copy's ``wgreturn.json``, when it still hashes to the copy's own name.

    The directory's name *is* the manifest's sha256 (``retained_snapshot_path``),
    so this one small hash is what makes the path a claim about the content.
    None on a mismatch; an ``OSError`` reading it propagates.
    """

    raw = (copy / "wgreturn.json").read_bytes()
    return raw if hashlib.sha256(raw).hexdigest() == copy.name.removesuffix(".wgreturn") else None


def _manifest_names_copy(copy: Path) -> bool:
    try:
        return copy_manifest_bytes(copy) is not None
    except OSError:
        return False


def _stage_bundle_cas(
    bundle: WgReturnBundle, imports_root: Path
) -> tuple[Path, Path | None, Path | None, bool]:
    """Copy a verified bundle completely before entering the registry transaction."""

    destination = imports_root / "bundles" / f"{bundle.manifest_sha256.removeprefix('sha256:')}.wgreturn"
    replacing = False
    if destination.is_dir():
        if Path(bundle.path).resolve() == destination.resolve() and _manifest_names_copy(destination):
            # The bundle *is* WG's retained copy, verified when it was read for
            # this ingest. Re-reading it here could not put verified bytes in
            # its place (they would come from the same directory), and nothing
            # meshed reads it unverified: the mesh child hashed its STEP, and
            # every later preparation verifies the copy before using it. Its
            # manifest is re-hashed against the directory name, for one small
            # read: a copy replaced meanwhile takes the full check below.
            return destination, None, None, False
        if _is_the_bundle(destination, bundle):
            # Content addressing doing its job: the same return is kept once.
            return destination, None, None, False
        # The copy under this digest is not the bundle the digest names -- a
        # torn write, a truncated member, an edit. The path is the only claim
        # anything downstream has about the content, so WG does not hand it out
        # again; it has verified bytes in its hands right now, and puts those
        # there instead.
        logger.warning(
            "The retained copy %s is not the bundle it is named for; replacing it.",
            destination.name,
        )
        replacing = True
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = publish_staging_directory(destination.parent, _STAGING_PREFIX)
    staged = temporary / destination.name
    # A captured Fusion archive is tens of megabytes and is not geometry WG
    # solves from -- it is there for the user's own archive. Copying it here too
    # would put a second copy in the hidden data directory for every return.
    document = cad_document_member(bundle.manifest)
    excluded = {Path(document).name} if document else set()
    try:
        shutil.copytree(
            bundle.path,
            staged,
            symlinks=False,
            ignore=lambda _directory, names: [name for name in names if name in excluded],
            copy_function=_copy_member,
        )
        if not _is_the_bundle(staged, bundle):
            # `copytree` re-reads the source, so the bundle verified above is
            # not necessarily the bundle that was copied: it can have been
            # replaced in between by a different, internally valid one. Those
            # bytes are not what this digest names, and are refused rather than
            # published under it.
            raise WgReturnIntegrityError(
                "The return bundle changed while WG was retaining it. "
                "Send it again from Fusion."
            )
        _flush_tree(staged)
        _sweep_abandoned_staging(destination.parent, temporary)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return destination, staged, temporary, replacing


def retained_snapshot_path(data_dir: str | Path, manifest_sha256: str) -> Path:
    """Where WG keeps its copy of the return whose manifest hashes to this."""

    digest = str(manifest_sha256).removeprefix("sha256:")
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError(f"not a manifest hash: {manifest_sha256!r}")
    return data_paths(data_dir).root / "imports" / "bundles" / f"{digest}.wgreturn"


def read_snapshot(bundle_path: str | Path, *, retained: bool = False) -> WgReturnBundle:
    """Read a return, or WG's retained copy of one, which has no captured CAD document."""

    if not retained:
        return read_wgreturn(bundle_path)
    return read_wgreturn(bundle_path, absent_purposes=frozenset({CAD_DOCUMENT_PURPOSE}))


def retain_snapshot(
    bundle_path: str | Path,
    data_dir: str | Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> dict[str, str]:
    """Verify a return bundle and keep its bytes in WG's own storage.

    A snapshot is accepted only once this returns (CAD-OPERATIONS.md, "Artifact
    acceptance"): the copy under ``<data>/imports/bundles`` is content-addressed
    by the manifest, so the same snapshot is kept once, and preparation reads
    the copy, never the exchange folder. A bundle whose manifest no longer
    hashes to ``expected_manifest_sha256`` is refused.
    """

    bundle = read_wgreturn(bundle_path)
    if expected_manifest_sha256 is not None:
        expected = expected_manifest_sha256
        if not expected.startswith("sha256:"):
            expected = f"sha256:{expected}"
        if bundle.manifest_sha256 != expected:
            raise WgReturnChanged(
                "The return bundle changed after Fusion asked WG to solve it. "
                "Send it again from Fusion."
            )
    imports_root = data_paths(data_dir).root / "imports"
    destination, staged, staged_root, replacing = _stage_bundle_cas(bundle, imports_root)
    try:
        _publish_staged_bundle(destination, staged, replace_existing=replacing)
    finally:
        if staged_root is not None:
            shutil.rmtree(staged_root, ignore_errors=True)
    return {
        "manifest_sha256": bundle.manifest_sha256,
        "artifact_sha256": bundle.artifact_sha256,
        "retained_path": str(destination),
    }


def _publish_staged_bundle(
    destination: Path, staged: Path | None, *, replace_existing: bool = False
) -> None:
    if staged is None:
        return
    superseded: Path | None = None
    if destination.is_dir():
        if not replace_existing:
            # Another attempt published the same digest while this one copied.
            # Both copies verified, so either is the bundle: the first one wins
            # and this one is thrown away with its staging directory.
            return
        # A directory cannot be renamed over on either platform, so the copy WG
        # could not verify moves aside first. It moves to a *sibling*, not into
        # the staging directory: that directory is removed unconditionally when
        # retention ends, and `_is_the_bundle` also reports False for a copy it
        # merely could not open, so a transiently unreadable but intact copy
        # would otherwise be destroyed along with the replacement that failed
        # to land. Here a stop between the two renames leaves it for the sweep.
        superseded = destination.parent / (
            f"{destination.name}{_SUPERSEDED_SUFFIX}{secrets.token_hex(6)}"
        )
        try:
            os.replace(destination, superseded)
        except FileNotFoundError:
            superseded = None  # another attempt has already dealt with it
        else:
            # A rename does not touch the inode's mtime, so without this the
            # copy arrives here carrying however old the retained copy was --
            # and the sweep, which goes by mtime, would be free to take it
            # from a concurrent attempt still between these two renames.
            with contextlib.suppress(OSError):
                os.utime(superseded, None)
    try:
        os.replace(staged, destination)
    except OSError:
        if not destination.is_dir():
            raise
    _flush_directory(destination.parent)
    if superseded is not None:
        # Only now: the copy it replaced is on disk until the replacement is.
        shutil.rmtree(superseded, ignore_errors=True)


def _cache_key(
    bundle: WgReturnBundle,
    manifest: Mapping[str, Any],
    sizes: Mapping[str, Any],
    skipped_source_ids: list[str],
    options: Mapping[str, Any],
    transformed_geometry_hash: str,
) -> str:
    instances = list(manifest["instances"])
    anchor_id = manifest["coordinate_system"].get("solver_anchor_instance_id")
    if anchor_id is None and len(instances) == 1:
        anchor_id = instances[0]["instance_id"]
    anchor = next((item for item in instances if item["instance_id"] == anchor_id), None)
    from server.mesh.imported import allocate_imported_tags, rigid_inverse

    solver_frame_axis = options.get("solver_frame")
    transform = (
        rigid_inverse(anchor["assembly_from_link"]).tolist()
        if anchor is not None
        else spec_matrix(solver_frame_axis).tolist()
        if solver_frame_axis is not None
        else [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
    )

    payload = {
        "import_pipeline_contract": IMPORT_MESH_PIPELINE_CONTRACT,
        "artifact_sha256": bundle.artifact_sha256,
        "manifest_sha256": bundle.manifest_sha256,
        "normalisation_transform": transform,
        "transformed_geometry_hash": transformed_geometry_hash,
        "source_table": manifest["sources"],
        "sizes": sizes,
        "skipped_source_ids": sorted(skipped_source_ids),
        "prep_options": options,
        **({"surface_sizing_contract": "wg-surface-sizing-v1"} if options.get("surface_groups") else {}),
        "tags": allocate_imported_tags(
            manifest["sources"], skipped_source_ids=skipped_source_ids
        ),
        "mesher_version": _package_version("hornlab-waveguide-mesher"),
        "mesher_identity": mesher_identity(),
        "gmsh_version": _package_version("gmsh"),
        **_semantics_key_entry(),
    }
    return hashlib.sha256(_canonical(payload)).hexdigest()


def _cache_lookup_key(
    bundle: WgReturnBundle,
    manifest: Mapping[str, Any],
    sizes: Mapping[str, Any],
    skipped_source_ids: list[str],
    options: Mapping[str, Any],
) -> str:
    """Address the measured-hash index without pretending it is geometry."""

    return hashlib.sha256(
        _canonical(
            {
                "import_pipeline_contract": IMPORT_MESH_PIPELINE_CONTRACT,
                "artifact_sha256": bundle.artifact_sha256,
                "manifest_sha256": bundle.manifest_sha256,
                "sources": manifest["sources"],
                "instances": manifest["instances"],
                "sizes": sizes,
                "skipped_source_ids": sorted(skipped_source_ids),
                "options": options,
                **({"surface_sizing_contract": "wg-surface-sizing-v1"} if options.get("surface_groups") else {}),
                "mesher_version": _package_version("hornlab-waveguide-mesher"),
                "mesher_identity": mesher_identity(),
                "gmsh_version": _package_version("gmsh"),
                **_semantics_key_entry(),
            }
        )
    ).hexdigest()


def _viewport_cache_lookup_key(
    bundle: WgReturnBundle,
    manifest: Mapping[str, Any],
    skipped_source_ids: list[str],
    options: Mapping[str, Any],
) -> str:
    """Index visual tessellation independently of acoustic mesh sizing.

    The display mesh is cut from the same normalised model as the solve mesh,
    so it is keyed by the meshing semantics that decide that model: a change
    to how a return is framed (``linked_return_frame``) moves it, and a key
    blind to it would serve the old frame's tessellation beside the new solve
    mesh. The solve's surface sizing constants are left out: the display mesh
    is tessellated by its own settings (``imported_viewport_tessellation_settings``).
    They could change the model only by changing which healing rung meshes,
    and that depends on the solve sizes too, which this key never names; the
    geometry hash check on every read is what guards that case.
    """

    from server.mesh.imported import allocate_imported_tags

    return hashlib.sha256(
        _canonical(
            {
                "viewport_pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
                "artifact_sha256": bundle.artifact_sha256,
                "manifest_sha256": bundle.manifest_sha256,
                "sources": manifest["sources"],
                "instances": manifest["instances"],
                "skipped_source_ids": sorted(skipped_source_ids),
                "prep_options": options,
                "tags": allocate_imported_tags(
                    manifest["sources"], skipped_source_ids=skipped_source_ids
                ),
                "mesher_version": _package_version("hornlab-waveguide-mesher"),
                "mesher_identity": mesher_identity(),
                "gmsh_version": _package_version("gmsh"),
                "model_semantics": _model_semantics_fingerprint(),
            }
        )
    ).hexdigest()


def _judge_cached_reduced_winding(
    built: Mapping[str, Any], cache_key: str
) -> dict[str, Any] | None:
    """Accept a cached reduced mesh only once its winding has been judged.

    ``verify_imported_reduced_mesh`` runs where a reduced mesh is built, and
    nothing in the cache key names the rule the cached mesh was wound by: a
    quarter an earlier build cached -- wound from a rear-facing source, inside
    out -- sits under the very key a current build computes. Bumping the
    contract would re-mesh every project (the 2026-08-27 decision above), so
    the cached arrays are judged here instead. An inverted or unreadable one is
    a miss and is rebuilt; a sound one that predates the verdict gains it.
    """

    planes = imported_domain_planes({"symmetry": built.get("symmetry")})
    if not planes:
        return dict(built)
    try:
        orientation = verify_artifact_reduced_orientation(
            str(built["msh_text"]), cut_planes=planes
        )
    except ValueError as exc:
        logger.warning("Cached imported mesh %s is unreadable (%s); rebuilding it", cache_key, exc)
        return None
    if orientation["inverted_component_count"]:
        logger.warning(
            "Cached imported mesh %s has %s of %s reduced component(s) wound against "
            "the model they mirror; rebuilding it",
            cache_key,
            orientation["inverted_component_count"],
            orientation["component_count"],
        )
        return None
    accepted = dict(built)
    verification = accepted.get("symmetry_verification")
    if isinstance(verification, Mapping) and "reduced_orientation" not in verification:
        accepted["symmetry_verification"] = {
            **verification,
            "reduced_orientation": orientation,
        }
    return accepted


def _load_cached_mesh(
    mesh_path: Path, metadata_path: Path, *, exact_bytes: bool = False,
) -> dict[str, Any] | None:
    """A cached mesh and its sidecar, when the bytes still hash to the sidecar's digest.

    ``exact_bytes`` reads an artifact :func:`_write_cache` wrote with
    ``exact_bytes=True`` as those bytes, without newline translation.
    """
    if not mesh_path.is_file() or not metadata_path.is_file():
        return None
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        msh_text = (
            mesh_path.read_bytes().decode("utf-8")
            if exact_bytes
            else mesh_path.read_text(encoding="utf-8")
        )
        expected = str(metadata["content_sha256"])
        if mesh_text_sha256(msh_text) != expected:
            return None
        return {**metadata, "msh_text": msh_text}
    except (KeyError, OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _write_cache(
    mesh_path: Path, metadata_path: Path, result: Mapping[str, Any], *, exact_bytes: bool = False,
) -> None:
    mesh_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = publish_staging_directory(mesh_path.parent, ".wg2-import-mesh-")
    _sweep_abandoned_staging(mesh_path.parent, temporary, cache_json=True)
    try:
        staged_mesh = temporary / mesh_path.name
        msh_text = str(result["msh_text"])
        if exact_bytes:
            staged_mesh.write_bytes(msh_text.encode("utf-8"))
        else:
            staged_mesh.write_text(msh_text, encoding="utf-8")
        sidecar = {
            key: value
            for key, value in result.items()
            if key not in {"msh_text", "viewport_msh_text"}
        }
        # The sidecar is the cache commit marker. Binding it to the exact mesh
        # bytes makes a replaced/truncated artifact a miss instead of minting a
        # new ingestion record that blesses the altered bytes as solver input.
        sidecar["content_sha256"] = mesh_text_sha256(msh_text)
        metadata_bytes = _canonical(sidecar) + b"\n"
        # Metadata is the commit marker: publish mesh first, metadata last.
        with staged_json(
            metadata_path, metadata_bytes, sync_file=False, creation_mode=0o666,
        ) as publish_metadata:
            os.replace(staged_mesh, mesh_path)
            publish_metadata()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)


def _write_viewport_cache(
    mesh_path: Path,
    metadata_path: Path,
    viewport: Mapping[str, Any],
    *,
    transformed_geometry_hash: str,
    healing: Mapping[str, Any],
) -> dict[str, Any]:
    msh_text = str(viewport["msh_text"])
    metadata = {
        "content_sha256": mesh_text_sha256(msh_text),
        "transformed_geometry_hash": transformed_geometry_hash,
        "healing_mode": str(healing.get("mode") or "none"),
        "healing_options": list(healing.get("options") or ()),
        "stats": viewport["stats"],
        "metadata": viewport["metadata"],
    }
    mesh_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = publish_staging_directory(mesh_path.parent, ".wg2-import-viewport-")
    _sweep_abandoned_staging(mesh_path.parent, temporary, cache_json=True)
    try:
        staged_mesh = temporary / mesh_path.name
        staged_mesh.write_text(msh_text, encoding="utf-8")
        metadata_bytes = _canonical(metadata) + b"\n"
        # Stage both files before publishing mesh, then its metadata commit marker.
        with staged_json(
            metadata_path, metadata_bytes, sync_file=False, creation_mode=0o666,
        ) as publish_metadata:
            os.replace(staged_mesh, mesh_path)
            publish_metadata()
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return {**metadata, "msh_text": msh_text}


def _viewport_paths(imports_root: Path, cache_key: str) -> tuple[Path, Path]:
    root = imports_root / "viewports"
    return root / f"{cache_key}.msh", root / f"{cache_key}.json"


def _viewport_index_path(imports_root: Path, lookup_key: str) -> Path:
    return imports_root / "viewports" / "index" / f"{lookup_key}.txt"


def _indexed_viewport_artifact(
    imports_root: Path, lookup_key: str, *, expected_geometry_hash: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """The display artifact a viewport lookup key names, and its content key.

    The index is a shortcut, not evidence. The artifact is served only when its
    file name is the digest of its own bytes and, once the solve mesh is known
    (``expected_geometry_hash``), its sidecar names the normalised geometry that
    mesh was cut from: a tessellation of any other model would be drawn where
    the solve mesh is not. With no expected hash the artifact is only a hint
    that one may exist. Nothing comes back for a refused artifact.
    """

    cache_key = _read_cas_index(_viewport_index_path(imports_root, lookup_key))
    if cache_key is None:
        return None, None
    artifact = _load_cached_mesh(*_viewport_paths(imports_root, cache_key))
    if artifact is None or artifact.get("content_sha256") != f"sha256:{cache_key}":
        return None, None
    if expected_geometry_hash is not None and (
        not expected_geometry_hash
        or artifact.get("transformed_geometry_hash") != expected_geometry_hash
    ):
        return None, None
    return cache_key, artifact


def _read_cas_index(index_path: Path) -> str | None:
    """The 64-hex content key an index entry names, or None if unusable."""

    try:
        indexed = index_path.read_text(encoding="ascii").strip()
    except OSError:
        return None
    if len(indexed) == 64 and all(character in "0123456789abcdef" for character in indexed):
        return indexed
    return None


def _write_cas_index(index_path: Path, cache_key: str) -> None:
    """Point an index entry at a content key, atomically.

    Ingests and deferred builds write in threads of one process, so the
    staging name is unique per write, not per process: two writers never
    share (and truncate or remove) one staging file, and ``os.replace`` makes
    the entry whole either way.
    """

    index_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = index_path.with_name(
        f".{index_path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    )
    try:
        temporary.write_text(cache_key + "\n", encoding="ascii")
        os.replace(temporary, index_path)
    finally:
        temporary.unlink(missing_ok=True)


#: Bumped when what a cached mirror verdict means changes.
SYMMETRY_VERDICT_CACHE_CONTRACT = "wg-symmetry-verdicts-v1"


def _symmetry_verdict_key(
    bundle: WgReturnBundle,
    manifest: Mapping[str, Any],
    skipped_source_ids: list[str],
    options: Mapping[str, Any],
) -> str:
    """Address the mirror verdicts of one normalised model, not of one mesh.

    The mirror test reads the STEP as placed and healed, with the roles the
    sources give its faces -- everything here -- and not the mesh sizes, so a
    re-mesh at new sizes finds the verdicts its geometry already has. Healing
    options are the second level, inside the stored verdicts.
    """

    return hashlib.sha256(
        _canonical(
            {
                "symmetry_verdict_contract": SYMMETRY_VERDICT_CACHE_CONTRACT,
                "artifact_sha256": bundle.artifact_sha256,
                "manifest_sha256": bundle.manifest_sha256,
                "sources": manifest["sources"],
                "instances": manifest["instances"],
                "skipped_source_ids": sorted(skipped_source_ids),
                "options": _verdict_options(options),
                "mesher_version": _package_version("hornlab-waveguide-mesher"),
                "mesher_identity": mesher_identity(),
                "gmsh_version": _package_version("gmsh"),
                "model_semantics": _model_semantics_fingerprint(),
            }
        )
    ).hexdigest()


#: Preparation options that only size the mesh, or only narrow which planes
#: are cut: a plane's mirror verdict does not depend on them.
_VERDICT_NEUTRAL_OPTIONS = frozenset({
    "surface_deviation_mm", "rigid_face_sizes_mm", "fem_rejected_symmetry_planes",
})


def _verdict_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """``options`` without what cannot change a mirror verdict (a surface
    group keeps its selectors and roles, not its mesh size)."""

    kept = {key: value for key, value in options.items() if key not in _VERDICT_NEUTRAL_OPTIONS}
    groups = kept.get("surface_groups")
    if isinstance(groups, list):
        kept["surface_groups"] = [
            {key: value for key, value in group.items() if key != "size_mm"}
            if isinstance(group, Mapping) else group
            for group in groups
        ]
    return kept


def _symmetry_verdict_path(imports_root: Path, key: str) -> Path:
    return imports_root / "symmetry-verdicts" / f"{key}.json"


_VERDICT_FIELDS = ("plane", "accepted", "reason", "points_tested")


def _read_symmetry_verdicts(path: Path) -> dict[str, dict[str, Any]]:
    """Stored verdicts by healing key, then plane; empty when absent, unreadable
    or malformed in any part (a miss, never an error)."""

    from server.mesh.imported import ImportedMeshError, symmetry_verdict_healing

    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(stored, dict) or stored.get("contract") != SYMMETRY_VERDICT_CACHE_CONTRACT:
        return {}
    verdicts = stored.get("verdicts")
    if not isinstance(verdicts, dict):
        return {}
    for healing, planes in verdicts.items():
        try:
            symmetry_verdict_healing(healing)
        except (ImportedMeshError, ValueError, TypeError):
            return {}
        if not isinstance(planes, dict):
            return {}
        for plane, verdict in planes.items():
            if (not isinstance(verdict, dict) or verdict.get("plane") != plane
                    or not isinstance(verdict.get("accepted"), bool)
                    or any(field not in verdict for field in _VERDICT_FIELDS)):
                return {}
    return {str(healing): {str(plane): dict(verdict) for plane, verdict in planes.items()}
            for healing, planes in verdicts.items()}


def _write_symmetry_verdicts(path: Path, verdicts: Mapping[str, Mapping[str, Any]]) -> None:
    """Merge ``verdicts`` into the stored ones, atomically (best effort: a
    failed write only means the next build tests the planes again)."""

    merged = _read_symmetry_verdicts(path)
    for healing, planes in verdicts.items():
        merged.setdefault(str(healing), {}).update(
            {str(plane): dict(verdict) for plane, verdict in dict(planes).items()})
    try:
        write_json_atomic(path, _canonical({"contract": SYMMETRY_VERDICT_CACHE_CONTRACT,
                                            "verdicts": merged}) + b"\n", sync_file=False)
    except OSError as exc:
        logger.warning("Could not store mirror verdicts at %s (%s)", path, exc)


def _viewport_geometry_lookup_key(lookup_key: str, transformed_geometry_hash: str) -> str:
    """The display index entry of one normalised model of one return.

    :func:`_viewport_cache_lookup_key` does not name the acoustic sizes, and
    the sizes choose the healing rung, so two ingests of one return can share
    it with different geometry. Keyed by the geometry too, each has its own
    entry (and its own deferred build): neither replaces the other's, and
    switching between them is never a rebuild.
    """

    return hashlib.sha256(
        _canonical(
            {
                "viewport_lookup_key": lookup_key,
                "transformed_geometry_hash": transformed_geometry_hash,
            }
        )
    ).hexdigest()


def _publish_viewport_artifact(
    imports_root: Path,
    generated: Mapping[str, Any],
    *,
    transformed_geometry_hash: str,
    healing: Mapping[str, Any],
    lookup_key: str,
) -> tuple[dict[str, Any], str, Path]:
    """Store one display tessellation under its own content digest.

    The digest is the file name, so a reader that finds this artifact through
    the lookup index can prove it read the bytes that were written without
    consulting any record. That is what lets the deferred build publish into a
    record that was already sealed.
    """

    digest = mesh_text_sha256(str(generated["msh_text"]))
    cache_key = digest.removeprefix("sha256:")
    mesh_path, metadata_path = _viewport_paths(imports_root, cache_key)
    artifact = _write_viewport_cache(
        mesh_path,
        metadata_path,
        generated,
        transformed_geometry_hash=transformed_geometry_hash,
        healing=healing,
    )
    try:
        _write_cas_index(_viewport_index_path(imports_root, lookup_key), cache_key)
    except OSError:
        # The content-addressed artifact and record remain valid; a later
        # ingest can simply regenerate the lookup index.
        pass
    return artifact, cache_key, mesh_path


def _resolve_project(
    store: CadLinkStore,
    design_id: str | None,
    native_id: str | None,
    document_name: str | None,
) -> dict[str, Any] | None:
    """Which project this return belongs to, claiming one if it has none.

    A WG-originated return already has a project: the lineage of the design it
    was exported from. Geometry authored in CAD has no design at all, and used
    to end up in no project either -- so its runs carried no lineage and were
    dropped from the very history they were listed above, and its captured
    document was filed under a folder no run ever wrote to. For those, the
    Fusion document itself is the project.
    """

    lineage_id: str | None = None
    if design_id:
        row = store.get_design(design_id)
        lineage_id = str((row or {}).get("lineage_id") or "").strip() or None
        if lineage_id:
            store.record_cad_document(lineage_id, native_id, document_name)
    elif native_id:
        lineage_id = store.claim_cad_document_lineage(native_id, document_name)
    if not lineage_id:
        return None
    return {
        "lineage_id": lineage_id,
        "design_id": design_id,
        "document_native_id": native_id,
        "document_name": document_name,
        # The one folder the captured document and every run of it share.
        "archive_stem": store.claim_archive_stem(
            lineage_id, preferred=document_name
        ),
    }


def _design_target_hint(store: CadLinkStore, design_ids: set[str]) -> str:
    """Name the design a return targets, as the user would recognise it.

    The registry filename is what the CAD-linked designs list shows, so it is
    what a refusal has to say. A design id that this workspace has never seen
    is the other actionable case and must not read as a mere identifier: the
    user's next move is to open that workspace, not to hunt for the design in
    this one.
    """

    described: list[str] = []
    for design_id in sorted(design_ids):
        filename = ""
        try:
            row = store.get_design(design_id)
        except Exception:  # pragma: no cover - a lookup must not mask the gate
            row = None
        if isinstance(row, Mapping):
            filename = str(row.get("filename") or "").strip()
        logger.warning("CAD return design target: %s (%s)", design_id, filename or "not in this workspace")
        described.append(f"“{filename}”" if filename else "a design that is not in this workspace")
    return "; ".join(described)


def _requested_solver_frame(
    manifest: Mapping[str, Any], prep_options: Mapping[str, Any] | None
) -> str:
    """The solver frame axis this preparation meshes an unlinked return in.

    A request names only the forward axis. Its complete frame -- the roll,
    from the document up the return states -- is the current contract's
    (``solver_frame.frame_spec``), never the caller's.
    """

    requested = (prep_options or {}).get("solver_frame")
    if requested is None:
        return AS_MODELLED
    try:
        frame_matrix(requested)
    except ValueError as exc:
        raise IngestRefusal("stage 4 STEP import + normalisation", f"solver frame: {exc}") from exc
    if not is_unlinked_manifest(manifest):
        if requested == AS_MODELLED:
            return AS_MODELLED
        raise IngestRefusal(
            "stage 4 STEP import + normalisation",
            "solver frame: this return is linked to a WG design and is solved in its "
            "design's frame; a solver frame applies only to a model authored in CAD",
        )
    allowed = allowed_axes(manifest)
    if requested not in allowed:
        raise IngestRefusal(
            "stage 4 STEP import + normalisation",
            "solver frame: this return is declared as a half or quarter model, whose "
            f"mirror planes contain only {', '.join(allowed)}",
        )
    return str(requested)


_IDENTITY_FINDINGS = frozenset({"geometry-overrode-paint", "source-paint-missing"})


def _source_identity_problem(built: Mapping[str, Any], skipped_source_ids: list[str]) -> str | None:
    """Why this build's sources are not validated identities, or None.

    A mirror doubles each source as the same identity; a source resolved by
    geometry against its paint, or dropped, is not one WG can mirror on the
    strength of recorded evidence alone.
    """

    for item in built.get("role_findings") or []:
        if isinstance(item, Mapping) and item.get("kind") in _IDENTITY_FINDINGS:
            return f"source {item.get('source_id') or '?'} could not be identified by its own faces"
    for source_id, resolution in (built.get("role_resolution") or {}).items():
        if isinstance(resolution, Mapping) and resolution.get("skipped") and source_id not in skipped_source_ids:
            return f"source {source_id} was not found on the model"
    return None


def _reconstruction_integrity_problem(built: Mapping[str, Any]) -> str | None:
    """Why mirroring this arrived mesh would reproduce overlapping geometry."""

    integrity = built.get("integrity")
    report = integrity.get("self_intersection") if isinstance(integrity, Mapping) else None
    if not isinstance(report, Mapping) or report.get("checked") is not True:
        return "the model's self-intersection check is unavailable"
    proper = report.get("proper_crossing_count")
    coplanar = report.get("coplanar_overlap_count")
    if not isinstance(proper, int) or isinstance(proper, bool):
        return "the model's self-intersection report is invalid"
    if not isinstance(coplanar, int) or isinstance(coplanar, bool):
        return "the model's self-intersection report is invalid"
    if proper > 0 or coplanar > 0:
        return (
            "the model intersects itself "
            f"({proper} crossing(s), {coplanar} coplanar overlap(s)); "
            "a mirrored reconstruction would overlap"
        )
    return None


def _side_identity_problem(manifest: Mapping[str, Any]) -> str | None:
    """Why a mirror would make one side's source stand in for the other's, or None.

    Overseer condition 3 (stage 3): a source identified as the left or right
    one has its own counterpart on the other side, which the mirror image
    would impersonate.
    """

    for source in manifest.get("sources") or ():
        side = side_of_source(source) if isinstance(source, Mapping) else None
        if side is not None:
            return (
                f"source {source.get('id')} is identified as the {side} one, so its mirror "
                "image would stand in for the other side's own source"
            )
    return None


def _mesher_denial(message: str) -> str:
    """The mesher's reason a mirrored reading failed, without its stage prefix."""

    text = message.rsplit("symmetry:", 1)[-1].strip()
    return text.rstrip(".") or "the meshed boundary denies the cut"


def _admit_return(
    store: CadLinkStore,
    manifest: Mapping[str, Any],
    expected_design_id: str | None,
    expected_instance_id: str | None,
) -> str | None:
    """Stage 2: the project and instance gates; the instance this return is prepared as."""

    returned_design_ids = {
        str(instance["design_id"])
        for instance in manifest["instances"]
        if isinstance(instance, Mapping) and instance.get("design_id")
    }
    # A return that names its design names its target, and that name is the
    # only thing here that can. This gate used to fall open whenever the caller
    # named no design -- which is exactly what an unlinked open model sends --
    # so a return exported from design A was prepared into whatever the app
    # happened to have open: the right geometry, silently, in the wrong
    # project. A named target is required whenever the bundle carries one, and
    # the fallback is now a refusal the user can act on rather than a build.
    #
    # A bundle that names no design at all is CAD-authored geometry, which has
    # no other project to belong to. That half stays open on purpose: closing
    # it would break the whole author-in-CAD workflow.
    if returned_design_ids:
        if expected_design_id is None:
            raise IngestRefusal(
                "stage 2 project gate",
                "This model belongs to the WG design it was exported from "
                f"({_design_target_hint(store, returned_design_ids)}). Open its workspace and choose that "
                "design from File → CAD-linked designs before preparing it",
                user_worded=True,
            )
        if expected_design_id not in returned_design_ids:
            raise IngestRefusal(
                "stage 2 project gate",
                "The selected model belongs to another CAD-linked project "
                f"({_design_target_hint(store, returned_design_ids)}); "
                "open that project from File → CAD-linked designs before preparing it",
                user_worded=True,
            )
    matching_design_instances = [
        instance
        for instance in manifest["instances"]
        if expected_design_id is not None
        and instance.get("design_id") == expected_design_id
    ]
    if expected_instance_id is None and len(matching_design_instances) > 1:
        raise IngestRefusal(
            "stage 2 instance gate",
            "The selected model contains more than one instance of this "
            "design; choose the linked instance before preparing it",
            user_worded=True,
        )
    resolved_instance_id = expected_instance_id
    if resolved_instance_id is None and len(matching_design_instances) == 1:
        resolved_instance_id = str(matching_design_instances[0]["instance_id"])
    elif (
        resolved_instance_id is None
        and expected_design_id is None
        and len(manifest["instances"]) == 1
    ):
        resolved_instance_id = str(manifest["instances"][0]["instance_id"])
    if resolved_instance_id is not None:
        selected_instances = [
            instance
            for instance in manifest["instances"]
            if instance.get("instance_id") == resolved_instance_id
        ]
        if len(selected_instances) != 1:
            raise IngestRefusal(
                "stage 2 instance gate",
                "The selected CAD instance is missing or appears more than once. Choose one current instance in CAD Link, then prepare it again.",
                user_worded=True,
            )
        selected_instance = selected_instances[0]
        if (
            expected_design_id is not None
            and selected_instance.get("design_id") != expected_design_id
        ):
            raise IngestRefusal(
                "stage 2 instance gate",
                "The selected CAD instance belongs to another design. Open that design in CAD Link, or choose this design’s instance.",
                user_worded=True,
            )
        anchor_instance_id = manifest["coordinate_system"].get(
            "solver_anchor_instance_id"
        )
        if anchor_instance_id is not None and anchor_instance_id != resolved_instance_id:
            logger.warning("Selected CAD instance %r is not the return's solver anchor %r", resolved_instance_id, anchor_instance_id)
            raise IngestRefusal(
                "stage 2 instance gate",
                "The selected instance is not the model’s solve anchor. "
                "Choose the anchor instance in CAD Link, or send this instance again.",
                user_worded=True,
            )
    return resolved_instance_id


@dataclass(frozen=True)
class MeshPreparation:
    """The normalised preparation a mesh of one snapshot is made under.

    ``lookup_key`` addresses the mesh cache for exactly these inputs
    (``_cache_lookup_key``): two presses whose keys agree ask for the same
    mesh, and keys that differ ask for another one.
    """

    authored_mesh: SnapshotMesh | None
    sizes: dict[str, Any]
    options: dict[str, Any]
    solver_frame_axis: str
    solver_frame: dict[str, Any] | None
    plan: DomainPlan
    lookup_key: str


def mesh_preparation(
    store: CadLinkStore,
    bundle: WgReturnBundle,
    mesh: Mapping[str, Any],
    skipped_source_ids: list[str],
    prep_options: Mapping[str, Any] | None = None,
    *,
    resolve_confirmed_frame: bool = False,
    admit: Callable[[], None] | None = None,
) -> MeshPreparation:
    """Normalise a preparation's sizes and options as ingestion meshes them.

    The one owner of the options a prepared mesh is made under: the
    snapshot's own mesh settings, the solver frame, the declared cut planes,
    the domain interpretation and the surface groups. A caller's
    ``solver_frame`` and ``domain_interpretation`` are never taken as stated.
    Raises :class:`IngestRefusal` for a preparation that cannot be made.

    The scope inventory and registry echoes are checked here too, so a
    snapshot that contradicts them prepares nothing. ``admit`` is ingestion's
    project and instance gates (``_admit_return``), run once the frame is
    read and before the sizes are, so every refusal keeps its order.
    """

    manifest = bundle.manifest
    authored_mesh = snapshot_mesh(manifest, skipped_source_ids=skipped_source_ids)
    if authored_mesh is not None:
        mesh = authored_mesh.sizes
        prep_options = {
            **dict(prep_options or {}), "symmetry_mode": authored_mesh.symmetry_mode,
        }
    # The solver frame of a return with no WG instance (server/cadlink/
    # solver_frame.py): a statement about which frame this preparation meshes
    # in, and a linked return is always meshed in its anchor's frame. The modelled frame is today's and is never written
    # into the options, so every mesh cached before the contract keeps its key.
    if resolve_confirmed_frame and is_unlinked_manifest(manifest):
        resolved = resolve_for_manifest(store, manifest, bundle.manifest_sha256)
        prep_options = {
            **dict(prep_options or {}),
            "solver_frame": resolved.axis if resolved is not None else AS_MODELLED,
        }
    solver_frame_axis = _requested_solver_frame(manifest, prep_options)
    if admit is not None:
        admit()
    normalized_mesh = validate_imported_sizes(
        manifest["sources"], mesh, skipped_source_ids=skipped_source_ids
    )
    if mesh.get("surface_groups") is not None:
        normalized_mesh["surface_groups"] = deepcopy(mesh["surface_groups"])
    validate_scope_inventory(manifest)
    validate_registry_echoes(manifest, store)
    options = dict(prep_options or {})
    options.pop("surface_groups", None)
    if normalized_mesh.get("surface_groups") is not None:
        options["surface_groups"] = normalized_mesh["surface_groups"]
    options.pop("solver_frame", None)
    # A caller never states the domain interpretation: it is resolved here,
    # from the return and the store, like the declaration below.
    options.pop("domain_interpretation", None)
    # The complete frame, not only its axis, so the mesh cache key and the
    # mesher both see the transform (contract v2 fixes the roll). The modelled
    # frame is the identity under every up rule and is still never written.
    solver_frame = (
        frame_spec(solver_frame_axis, manifest) if is_unlinked_manifest(manifest) else None
    )
    if solver_frame_axis != AS_MODELLED:
        options["solver_frame"] = solver_frame
    # The domain declaration comes from the CAD bundle, never from the request:
    # it is a statement about the geometry that arrived, and a caller must not
    # be able to assert it over the top of one. It joins the options here so it
    # is part of the mesh cache key -- the same STEP declared differently is a
    # different solve.
    options["declared_cut_planes"] = list(declared_domain_planes(manifest))
    if solver_frame_axis != AS_MODELLED and options["declared_cut_planes"]:
        # The declared CAD planes turn with the frame into the solver's mirror
        # planes. A side the rotation puts negative is normalised by the mesher
        # as for any hand-declared negative-side cut, so nothing is reflected.
        options = cut_plane_options(options, options["declared_cut_planes"])
        options.pop("reflect_planes", None)
    _refuse_fem_domain(manifest, options, options["declared_cut_planes"], final_domain=False)
    # M1c-auto: the evidence for this snapshot's domain (domain_interpretation).
    # A reading that changes what is solved enters the cache key; with no
    # evidence the key is exactly what it was before.
    plan = resolve_domain_plan(store, manifest, bundle.manifest_sha256)
    if plan.identity() is not None and not plan.evidenced_planes:
        options["domain_interpretation"] = plan.identity()
    lookup_key = _cache_lookup_key(bundle, manifest, normalized_mesh, skipped_source_ids, options)
    return MeshPreparation(
        authored_mesh=authored_mesh,
        sizes=normalized_mesh,
        options=options,
        solver_frame_axis=solver_frame_axis,
        solver_frame=solver_frame,
        plan=plan,
        lookup_key=lookup_key,
    )


def ingest_bundle(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """:func:`_ingest_bundle`, with prepared-mesh collection held off meanwhile.

    A cache hit adopts a mesh file another record already names; no
    collection may decide that file is unused while this runs.
    """

    with prepared_mesh_use():
        return _ingest_bundle(*args, **kwargs)


def _ingest_bundle(
    bundle_path: str | Path,
    mesh: Mapping[str, Any],
    skipped_source_ids: list[str],
    store: CadLinkStore,
    data_dir: str | Path,
    *,
    prep_options: Mapping[str, Any] | None = None,
    expected_design_id: str | None = None,
    expected_instance_id: str | None = None,
    recompute_freshness: Callable[[Mapping[str, Any]], str] | None = None,
    defer_viewport: bool = False,
    commit_guard: Callable[[Any], bool] | None = None,
    retained_copy: bool = False,
    resolve_confirmed_frame: bool = False,
    validate_record: Callable[[dict[str, Any]], None] | None = None,
    reuse_existing: bool = False,
    adopt_mesh: Callable[[Mapping[str, Any]], dict[str, Any] | None] | None = None,
    verified_bundle: WgReturnBundle | None = None,
    symmetry_verdict_store: bool = True,
) -> dict[str, Any]:
    """Run the nine ingestion stages and persist the immutable WG verdict.

    ``resolve_confirmed_frame`` meshes a return with no WG instance in the
    solver frame its project confirmed (``readings.resolve_for_manifest``),
    as modelled until one is; it is how a UI's ingest shows what would be
    solved without the request naming a frame. Backend preparation resolves the
    frame itself and passes it in ``prep_options``.

    ``commit_guard`` is a preparation attempt's fence: it runs inside the
    transaction that publishes the record, so an attempt that lost its
    operation commits nothing.
    ``retained_copy`` says ``bundle_path`` is WG's retained copy of a return
    (``retain_snapshot``), which carries no captured CAD document. Replay's
    ``validate_record`` checks the reconstructed interpretation before publication;
    with ``reuse_existing`` it also judges any retained candidate before reuse.
    ``adopt_mesh`` is replay's too: handed the finished build, it returns that
    build carrying the replay file's own solve mesh, or None to keep the one
    built here. Everything the record says about its mesh is then said about
    the adopted one.

    ``defer_viewport`` publishes the record as soon as the solver mesh exists,
    leaving the display tessellation to :func:`build_deferred_viewport`. That
    tessellation is two thirds of a cold ingestion's wall clock and nothing
    downstream of the record needs it, so waiting for it only delays the moment
    the user can see the geometry they asked WG to solve. A cached display
    artifact is still adopted here: it costs a file read, not a mesh.

    ``verified_bundle`` is ``bundle_path`` already read and verified by the
    caller in this same preparation pass (``preparation_inputs._verified_copy``);
    stage 1 adopts it instead of hashing every member again. The STEP it names
    is still hashed by the mesh child that opens it.
    """

    if verified_bundle is not None:
        if Path(verified_bundle.path).resolve() != Path(bundle_path).resolve():
            raise ValueError("verified_bundle was read from another path than bundle_path")
        bundle = verified_bundle
    else:
        try:
            bundle = read_snapshot(bundle_path, retained=retained_copy)
        except Exception as exc:
            raise IngestRefusal("stage 1 bundle validation", str(exc)) from exc
    manifest = bundle.manifest
    # Portable replay asks this same owner to adopt an intact preparation of
    # the originals. Its callback checks the entire requested interpretation,
    # not only the bundle identity. No packaged row is ever inserted.
    if reuse_existing and validate_record is not None:
        # The columns are the record's own identity; the record is still checked.
        for raw in store.ingest_records_for(bundle.manifest_sha256, bundle.artifact_sha256):
            candidate = json.loads(raw)
            if (candidate.get("manifest_sha256") != bundle.manifest_sha256
                    or candidate.get("artifact_sha256") != bundle.artifact_sha256):
                continue
            try:
                validate_record(candidate)
                retained = read_snapshot(candidate["bundle_store_path"], retained=True)
                if retained.manifest_sha256 != bundle.manifest_sha256 or retained.artifact_sha256 != bundle.artifact_sha256:
                    continue
            except (OSError, ValueError):
                continue
            if commit_guard is not None and not commit_guard(None):
                raise StaleAttempt("the preparation was superseded before reuse")
            store.touch_ingest(candidate["ingest_id"])
            return candidate
    admitted: list[str | None] = []
    prepared = mesh_preparation(
        store, bundle, mesh, skipped_source_ids, prep_options,
        resolve_confirmed_frame=resolve_confirmed_frame,
        admit=lambda: admitted.append(
            _admit_return(store, manifest, expected_design_id, expected_instance_id)
        ),
    )
    resolved_instance_id = admitted[0]
    scope_findings = _scope_findings(manifest)
    authored_mesh = prepared.authored_mesh
    normalized_mesh = prepared.sizes
    options = prepared.options
    requested_preparation = {
        "symmetry_mode": str(options.get("symmetry_mode") or "auto"),
        "area_drift_overrides": sorted({str(item) for item in options.get("area_drift_overrides") or ()}),
        "surface_deviation_mm": options.get("surface_deviation_mm"),
    }
    solver_frame_axis = prepared.solver_frame_axis
    solver_frame = prepared.solver_frame
    plan = prepared.plan
    # A declared cut and a sided source contradict each other in the
    # manifest alone. Reject that combination before any STEP meshing.
    if plan.source == DECLARATION:
        # (A declared linked throat is matched by its geometry contract rather
        # than its paint, so the paint check that guards evidence is not asked.)
        identity = _side_identity_problem(manifest)
        if identity is not None:
            logger.warning("Declared cut source identity diagnostic: %s", identity)
            raise IngestRefusal(
                "stage 6 symmetry",
                "This cut model has a driver marked for only one side. "
                "Send the whole model, or change that driver's name in Sources & Mesh… "
                "if it should be mirrored.",
                user_worded=True,
            )
    imports_root = data_paths(data_dir).root / "imports"

    # Display artifacts read by their geometry-blind key, before any solve
    # mesh exists, so the final lookup does not read the same file again.
    viewport_hints: dict[str, tuple[str | None, dict[str, Any] | None]] = {}

    def viewport_hint(opts: Mapping[str, Any]) -> tuple[str, str | None, dict[str, Any] | None]:
        lookup = _viewport_cache_lookup_key(bundle, manifest, skipped_source_ids, opts)
        if lookup not in viewport_hints:
            viewport_hints[lookup] = _indexed_viewport_artifact(
                imports_root, lookup, expected_geometry_hash=None
            )
        return (lookup, *viewport_hints[lookup])

    def viewport_may_exist(opts: Mapping[str, Any]) -> bool:
        """Whether a display mesh may already exist; only a hint before the solve mesh."""

        return viewport_hint(opts)[2] is not None

    def viewport_for(
        opts: Mapping[str, Any], geometry_hash: str,
    ) -> tuple[str, str, str | None, Path, dict[str, Any] | None]:
        """The display mesh of this solve's own model, if one exists."""

        hint_key = _viewport_cache_lookup_key(bundle, manifest, skipped_source_ids, opts)
        lookup = _viewport_geometry_lookup_key(hint_key, geometry_hash)
        hinted = viewport_hints.get(hint_key)
        if hinted is not None and hinted[1] is not None and (
            hinted[1].get("transformed_geometry_hash") == geometry_hash
        ):
            key, artifact = hinted
        else:
            key, artifact = _indexed_viewport_artifact(
                imports_root, lookup, expected_geometry_hash=geometry_hash
            )
            if artifact is None and hinted is None:
                # One published under the geometry-blind key alone.
                key, artifact = _indexed_viewport_artifact(
                    imports_root, hint_key, expected_geometry_hash=geometry_hash
                )
        if key is not None and artifact is not None:
            with contextlib.suppress(OSError):
                if _read_cas_index(_viewport_index_path(imports_root, lookup)) != key:
                    _write_cas_index(_viewport_index_path(imports_root, lookup), key)
        mesh_file, _metadata_file = _viewport_paths(imports_root, key or ".pending")
        return lookup, hint_key, key, mesh_file, artifact

    def mesh_for(opts: Mapping[str, Any], *, include_viewport: bool, deadline: float | None = None) -> tuple[dict[str, Any], str, bool, Path]:
        """The solve mesh for ``opts``: served from the content-addressed cache, or built."""

        lookup_key = _cache_lookup_key(
            bundle, manifest, normalized_mesh, skipped_source_ids, opts
        )
        index_path = imports_root / "meshes" / "index" / f"{lookup_key}.txt"
        cache_key = _read_cas_index(index_path)
        mesh_path = imports_root / "meshes" / f"{cache_key}.msh" if cache_key else imports_root / "meshes" / ".pending.msh"
        metadata_path = imports_root / "meshes" / f"{cache_key}.json" if cache_key else imports_root / "meshes" / ".pending.json"
        built = _load_cached_mesh(mesh_path, metadata_path) if cache_key else None
        if built is not None:
            try:
                expected_cache_key = _cache_key(
                    bundle,
                    manifest,
                    normalized_mesh,
                    skipped_source_ids,
                    opts,
                    str(built["transformed_geometry_hash"]),
                )
            except (KeyError, TypeError, ValueError):
                built = None
            else:
                # The lookup index is only a shortcut from immutable bundle inputs
                # to measured geometry. It is not itself evidence: require the
                # sidecar's stored geometry hash to reproduce the indexed CAS key.
                if expected_cache_key != cache_key:
                    built = None
        if built is not None:
            built = _judge_cached_reduced_winding(built, str(cache_key))
        cache_hit = built is not None
        if built is None:
            # Mirror verdicts this geometry already has (any mesh sizes). A
            # replay tests every plane itself.
            verdict_path = _symmetry_verdict_path(
                imports_root, _symmetry_verdict_key(bundle, manifest, skipped_source_ids, opts))
            use_store = symmetry_verdict_store
            known_verdicts = _read_symmetry_verdicts(verdict_path) if use_store else {}
            try:
                # A returned bundle's assembly.step is external CAD, so it is
                # opened in a disposable child with its own deadline and memory
                # budget (``docs/plans/STEP-PARSER-ISOLATION.md``). A crash, hang,
                # or over-budget parse in there is this refusal, and there is no
                # in-process retry behind it.
                built = build_imported_mesh_isolated(
                    bundle.assembly_path,
                    manifest,
                    normalized_mesh,
                    skipped_source_ids=skipped_source_ids,
                    options=dict(opts),
                    include_viewport_mesh=include_viewport,
                    expected_sha256=bundle.artifact_sha256,
                    expected_size_bytes=bundle.artifact_size_bytes,
                    **({"deadline": deadline} if deadline is not None else {}),
                    **({"known_symmetry_verdicts": known_verdicts} if known_verdicts else {}),
                )
            except (ImportedMeshDependencyError, MeshTooLarge, SolverMemoryTooLarge):
                raise
            except ChildRefusal as exc:
                if deadline is not None and exc.details.get("budget_exhausted") is True:
                    raise _fem_timeout(_fem_labels(manifest["scope"]["fem_regions"])) from exc
                # A refusal from a child that ran is already in the server log with
                # its exit and output tail; the user's refusal keeps stage and wording.
                raise IngestRefusal(
                    exc.stage, exc.detail, reason_code=exc.details.get("reason_code"),
                    user_worded=_fem_rule(exc),
                ) from exc
            except Exception as exc:
                message = str(exc)
                stage = "stage 7 meshing"
                for marker, labelled in (
                    ("scope gate:", "stage 2 scope gate"),
                    ("STEP import + normalisation:", "stage 4 STEP import + normalisation"),
                    ("normalisation:", "stage 4 STEP import + normalisation"),
                    ("role resolution:", "stage 5 role resolution"),
                    ("symmetry:", "stage 6 symmetry"),
                ):
                    if marker in message:
                        stage = labelled
                        break
                user_worded = isinstance(exc, RoleResolutionError) and bool(exc.user_message and exc.next_step)
                if user_worded:
                    logger.warning("Source selection diagnostic: %s", exc)
                    message = f"{exc.user_message} {exc.next_step}"
                raise IngestRefusal(
                    stage,
                    message,
                    user_worded=user_worded,
                    area_drift_sources=(
                        exc.area_drift_sources
                        if isinstance(exc, RoleResolutionError)
                        else ()
                    ),
                ) from exc
            learned = built.pop("symmetry_verdict_cache", None)
            if isinstance(learned, dict) and learned and use_store:
                _write_symmetry_verdicts(verdict_path, learned)
            cache_key = _cache_key(
                bundle,
                manifest,
                normalized_mesh,
                skipped_source_ids,
                opts,
                str(built["transformed_geometry_hash"]),
            )
            mesh_path = imports_root / "meshes" / f"{cache_key}.msh"
            metadata_path = imports_root / "meshes" / f"{cache_key}.json"
            _write_cache(mesh_path, metadata_path, built)
            _write_cas_index(index_path, cache_key)
        assert built is not None
        assert cache_key is not None
        return built, cache_key, cache_hit, mesh_path

    # The model as it arrived is always meshed first when evidence asks for a
    # mirror: the detector reads that mesh, and a reading that does not apply
    # (the model is whole again) solves exactly it. With no evidence it is the
    # only mesh, as before.
    evidence_outcome: EvidenceOutcome | None = None
    applied_planes: tuple[str, ...] = ()
    reflected_planes: tuple[str, ...] = ()
    recovery: CutRecovery | None = None
    if plan.evidenced_planes:
        shown = mesh_for(options, include_viewport=False)
        observations = observe_record_mesh(shown[0])
        evidence_outcome = apply_evidence(
            plan,
            observations,
            identity_problem=(
                # Evidence never overrides a failed flip condition: the
                # confirmed frame is judged first, and never reset.
                frame_flip_problem(plan.evidenced_planes, solver_frame_axis)
                or _source_identity_problem(shown[0], skipped_source_ids)
                or _side_identity_problem(manifest)
                or _reconstruction_integrity_problem(shown[0])
            ),
        )
        if evidence_outcome.refusal is not None:
            raise IngestRefusal("stage 6 symmetry", evidence_refusal_message(plan, evidence_outcome.refusal))
        chosen = shown
        if evidence_outcome.applied:
            # The same preparation as a hand declaration of these planes, in
            # the frame the model is solved in: the CAD planes and their kept
            # sides turn with it into the solver's mirror planes. A cut whose
            # mesh lies on the negative side is reflected onto the positive
            # side the solver mirrors (stage 3).
            mirrored_options = {
                **cut_plane_options(options, evidence_outcome.applied, negative=evidence_outcome.reflect),
                "domain_interpretation": {**(plan.identity() or {}), "applied": list(evidence_outcome.applied)},
            }
            if not mirrored_options["reflect_planes"]:
                # Exactly the options (and so the mesh key) a positive-side
                # cut was prepared under before reflection existed.
                mirrored_options.pop("reflect_planes")
            try:
                chosen = mesh_for(
                    mirrored_options,
                    include_viewport=not defer_viewport and not viewport_may_exist(mirrored_options),
                )
            except IngestRefusal as exc:
                if plan.strict:
                    raise IngestRefusal(
                        "stage 6 symmetry",
                        evidence_refusal_message(plan, _mesher_denial(str(exc))),
                    ) from exc
                evidence_outcome = EvidenceOutcome(
                    (),
                    {plane: _mesher_denial(str(exc)) for plane in evidence_outcome.applied},
                    None,
                )
            else:
                options = mirrored_options
                applied_planes = evidence_outcome.applied
                # In the solver frame: a turned frame can undo or make a reflection.
                reflected_planes = reflected_cad_planes(options)
        built, cache_key, cache_hit, mesh_path = chosen
    else:
        built, cache_key, cache_hit, mesh_path = mesh_for(
            options, include_viewport=not defer_viewport and not viewport_may_exist(options)
        )
        observations = observe_record_mesh(built)
    # Stage 3: a model already cut in CAD that no evidence mirrored. Solved as
    # shown it would be part of a speaker in free space, so it is recovered as
    # the reduced domain of the whole speaker when every flip condition holds
    # (``cut_recovery.py``) -- reflected when the cut kept the negative side --
    # and otherwise refused at solve, naming the condition that failed. A
    # declaration, a linked return and the user's own "as shown" are theirs.
    if (
        not applied_planes
        and plan.manifest_domain != "declared"
        and is_unlinked_manifest(manifest)
        and not (plan.source in (USER, USER_LINEAGE) and plan.reading == READING_AS_SHOWN)
    ):
        recovery = assess_cut_recovery(
            observations,
            sources=list(manifest["sources"]),
            radiation_axis=solver_frame_axis,
            identity_problem=_source_identity_problem(built, skipped_source_ids),
            integrity_problem=_reconstruction_integrity_problem(built),
            absent_sources=set(skipped_source_ids)
            | {
                str(source_id)
                for source_id, resolution in (built.get("role_resolution") or {}).items()
                if isinstance(resolution, Mapping) and resolution.get("skipped")
            },
        )
        if recovery.recoverable:
            recovered_options = recovery_options(options, recovery, plan_identity=plan.identity())
            try:
                recovered = mesh_for(recovered_options, include_viewport=not defer_viewport)
            except IngestRefusal as exc:
                denial = _mesher_denial(str(exc))
                recovery = recovery.with_failure(
                    Failure(ASYMMETRIC_SECTION, denial.split(ASYMMETRIC_SECTION + ":", 1)[1].strip())
                    if ASYMMETRIC_SECTION + ":" in denial
                    else Failure(MESH_DENIED, f"its reduced mesh does not verify ({denial})")
                )
                # Discard every provisional WG cut before later domain/frame
                # gates. Keep the failed recovery on this record, even when a
                # full-domain mesh is valid; a later axis retry must not erase it.
                options = {**options, "symmetry_mode": "full"}
                built, cache_key, cache_hit, mesh_path = mesh_for(
                    options, include_viewport=not defer_viewport
                )
                observations = observe_record_mesh(built)
            else:
                options = recovered_options
                built, cache_key, cache_hit, mesh_path = recovered
                applied_planes = tuple(recovered_options["domain_interpretation"]["applied"])
                reflected_planes = reflected_cad_planes(options)
    # AUTO may reduce only when every declared air domain supports the same
    # plane. Rebuild the exterior with rejected planes excluded so its artifact,
    # replay recipe, polar grid and all FEM meshes retain one domain decision.
    fem_symmetry_notes = []
    fem_rejected: dict[str, dict[str, Any]] = {}
    # A rejected mirror can force another exterior import. Queueing, staging
    # and rebuilding that exterior all consume the original region budget.
    fem_deadline = time.monotonic() + FEM_REGIONS_WALL_TIME_S
    while True:
        reflected = (set(reflected_planes) | set(options.get("reflect_planes", ()))
                     | set((built.get("symmetry") or {}).get("reflected_planes", ())))
        reflected.update(p for p, verdict in ((built.get("symmetry") or {}).get("planes") or {}).items()
                         if verdict.get("reflected"))
        if manifest["scope"].get("fem_regions") and reflected:
            raise IngestRefusal("stage 6 symmetry", "The author-cut model keeps the negative side; "
                                "FEM regions need the positive side. Export the positive side instead.", user_worded=True)
        try:
            coupled_exterior, coupled_regions = _mesh_coupled_regions(
                bundle, imports_root, built, normalized_mesh, options, applied_planes, deadline=fem_deadline,
            )
            fem_regions = _mesh_fem_regions(
                bundle, imports_root, coupled_regions, deadline=fem_deadline, exterior=built)
        except IngestRefusal as exc:
            # Never turn parser/mesh failures or an author's declared cut into
            # a fallback. Only a failed FEM mirror on a WG candidate is optional.
            plane = exc.symmetry_plane
            candidates = set((built.get("symmetry") or {}).get("cut_planes") or ())
            protected = set(options["declared_cut_planes"]) | set(applied_planes)
            if (plane not in candidates or options.get("symmetry_mode", "auto") != "auto"
                    or plane in protected):
                raise
            # A failed x mirror on a WG-cut quarter would leave a y-only
            # half. Reject that unsupported domain before another STEP import.
            # An author cut is immutable, even when it cannot be solved.
            losses = {plane: str(exc)}
            remaining = (candidates - {plane}) | protected
            if not beat_supports_cut_planes(remaining):
                limit = _horizontal_fem_refusal(_fem_labels(manifest["scope"]["fem_regions"]))
                if "y0" in protected:
                    raise limit from exc
                losses["y0"] = str(limit)
            verdicts = (built.get("symmetry") or {}).get("planes") or {}
            for lost, reason in losses.items():
                fem_rejected[lost] = {
                    "reason": reason,
                    "verdict": verdicts.get(lost),
                    "dropped_with": [
                        earlier for earlier in fem_rejected if lost == "y0" and earlier == "x0"
                    ],
                }
                fem_symmetry_notes.append({"plane": lost, "reason": reason})
            options["fem_rejected_symmetry_planes"] = [
                *options.get("fem_rejected_symmetry_planes", ()), *losses]
            _check_fem_deadline(fem_deadline, _fem_labels(manifest["scope"]["fem_regions"]))
            built, cache_key, cache_hit, mesh_path = mesh_for(
                options, include_viewport=not defer_viewport, deadline=fem_deadline,
            )
            if not applied_planes:
                observations = observe_record_mesh(built)
        else:
            break
    adopted = adopt_mesh(built) if adopt_mesh is not None else None
    if adopted is not None:
        # Kept under a key of its own that no lookup index names and no
        # preparation computes, so a CAD delivery of the same model never
        # gets it; the rebuilt mesh stays the one its cache address serves.
        built, cache_hit = adopted, False
        cache_key = hashlib.sha256(_canonical({
            "adopted_in_place_of": cache_key,
            "content_sha256": mesh_text_sha256(str(built["msh_text"])),
        })).hexdigest()
        mesh_path = imports_root / "meshes" / f"{cache_key}.msh"
        _write_cache(mesh_path, mesh_path.with_suffix(".json"), built)
        if not applied_planes:
            observations = observe_record_mesh(built)
    # Now that the solve mesh is known, a cached tessellation is served only
    # when it was cut from the same normalised model.
    (
        viewport_lookup_key,
        viewport_hint_key,
        viewport_cache_key,
        viewport_mesh_path,
        viewport_artifact,
    ) = viewport_for(options, str(built["transformed_geometry_hash"]))
    viewport_cache_hit = viewport_artifact is not None
    # What the record states about the frame this mesh was meshed in (None
    # for a linked return, which carries the design's own normalisation).
    record_normalisation = (
        {
            **built["normalisation"],
            "solver_frame": record_solver_frame(
                manifest, solver_frame, domain_planes=applied_planes
            ),
        }
        if is_unlinked_manifest(manifest)
        else built["normalisation"]
    )
    mesh_content_sha256 = mesh_text_sha256(str(built["msh_text"]))
    # The one domain decision (``domain_decision.py``): made here, once, on the
    # mesh this snapshot is solved with; the model card, the Solve card's plan,
    # the preparation, every submission and the job all read it.
    domain_interpretation, domain_decision = decide_domain_and_frame(
        plan,
        observations,
        built,
        manifest_sha256=bundle.manifest_sha256,
        declared_planes=list(declared_domain_planes(manifest)),
        applied=applied_planes,
        outcome=evidence_outcome,
        cache_identity=options.get("domain_interpretation"),
        normalisation=record_normalisation,
        recovery=recovery.to_json() if recovery is not None and recovery.planes else None,
        reflected=reflected_planes,
        manifest_sources=list(manifest["sources"]),
        skipped_source_ids=set(skipped_source_ids)
        | {
            str(source_id)
            for source_id, resolution in built.get("role_resolution", {}).items()
            if resolution.get("skipped")
        },
        mesh_content_sha256=mesh_content_sha256,
        expected=_linked_design_expectation(
            manifest, built["normalisation"].get("anchor_instance_id")
        ),
        fem_rejected=fem_rejected,
    )

    viewport_failure_reason: str | None = None
    viewport_deferred = False
    if viewport_artifact is None and defer_viewport:
        viewport_deferred = True
    elif viewport_artifact is None:
        generated_viewport: dict[str, Any] | None = None
        if built.get("viewport_msh_text") is not None:
            generated_viewport = {
                "msh_text": built["viewport_msh_text"],
                "stats": built["viewport_mesh"]["stats"],
                "metadata": built["viewport_mesh"]["metadata"],
            }
        # Rebuilt from the recipe unless this very build already tried the
        # tessellation in line (``viewport_mesh`` is set only by that attempt):
        # a cached solve mesh, or one built while a cached tessellation looked
        # usable that the geometry check above then refused.
        elif (cache_hit or "viewport_mesh" not in built) and isinstance(
            built.get("viewport_recipe"), Mapping
        ):
            try:
                generated_viewport = build_imported_viewport_mesh_isolated(
                    bundle.assembly_path,
                    manifest,
                    built["viewport_recipe"],
                    expected_geometry_hash=str(built["transformed_geometry_hash"]),
                    tag_allocation=built["tag_allocation"],
                    expected_sha256=bundle.artifact_sha256,
                    expected_size_bytes=bundle.artifact_size_bytes,
                )
            except Exception as exc:
                viewport_failure_reason = f"{type(exc).__name__}: {exc}"
        if generated_viewport is not None:
            try:
                (
                    viewport_artifact,
                    viewport_cache_key,
                    viewport_mesh_path,
                ) = _publish_viewport_artifact(
                    imports_root,
                    generated_viewport,
                    transformed_geometry_hash=str(built["transformed_geometry_hash"]),
                    healing=built["healing"],
                    lookup_key=viewport_lookup_key,
                )
                # The geometry-blind hint the next ingest reads first.
                with contextlib.suppress(OSError):
                    _write_cas_index(
                        _viewport_index_path(imports_root, viewport_hint_key),
                        str(viewport_cache_key),
                    )
            except Exception as exc:
                viewport_artifact = None
                viewport_failure_reason = f"{type(exc).__name__}: {exc}"
        elif viewport_failure_reason is None:
            viewport_state = built.get("viewport_mesh")
            if isinstance(viewport_state, Mapping):
                viewport_failure_reason = str(
                    viewport_state.get("reason") or "visual tessellation unavailable"
                )
            else:
                viewport_failure_reason = "visual tessellation unavailable"
    freshness = compute_freshness(manifest, store, recompute=recompute_freshness)

    findings = list(scope_findings)
    findings.extend(_stale_link_findings(manifest))
    # One note per lost plane (``domain_record.lost_plane_finding``). A plane
    # lost only to WG's own failed cut is the viewport's mesh-recovery line
    # (``symmetry-cut-unverified`` below); a FEM refusal of a plane the note
    # names is said once, by the note. The record's other notes (a plane
    # mirrored on the CAD slack) always go through.
    from server.solver.domain_record import LOST_PLANE_KIND

    record_notes = [
        dict(item) for item in domain_decision.get("findings") or []
        if item.get("kind") != LOST_PLANE_KIND or not all(
            ((domain_decision.get("planes") or {}).get(plane) or {}).get("dropped_by")
            == "verification"
            for plane in item.get("lost_planes") or []
        ) or not isinstance(
            (built.get("symmetry_verification") or {}).get("fallback"), Mapping
        )
    ]
    noted = {plane for item in record_notes for plane in item.get("lost_planes") or []}
    # A FEM region mirrored only on the CAD slack says so like the model does.
    from server.solver.domain_record import fem_region_approximate_finding

    solved_planes = imported_domain_planes({"symmetry": built.get("symmetry")})
    for region in fem_regions:
        verdicts = (region.get("stats") or {}).get("mirror_verdicts")
        region_note = fem_region_approximate_finding(
            str(region.get("name") or region.get("region_id")), verdicts or {},
            domain_planes=solved_planes) if verdicts else None
        if region_note is not None:
            region_note["region_id"] = region.get("region_id")
            findings.append({"id": _finding_id(region_note["kind"], {"cache_key": cache_key, **region_note}),
                             **region_note})
    for note in fem_symmetry_notes:
        if note["plane"] in noted:
            continue
        findings.append({"id": _finding_id("fem-symmetry-fallback", note),
                         "kind": "fem-symmetry-fallback", "blocking": False, **note})
    from server.solver.coupled_admission import fem_termination_problem

    termination = fem_termination_problem(
        manifest["scope"].get("fem_regions", []), has_exterior=bool(manifest.get("sources"))
    )
    if termination:
        kind, reason = termination
        findings.append({"id": _finding_id(kind, reason), "kind": kind,
                         "blocking": False, "reason": reason})
    freshness_records = freshness.get("instances") or []
    if freshness.get("verdict") == "unlinked":
        findings.append({"id": freshness["finding_id"], "kind": "freshness", "blocking": False, "verdict": "unlinked"})
    for item in freshness_records:
        if item["verdict"] != "current":
            # Editing the exported body in Fusion is normal modelling work.
            # Keep the difference in the run's record, without asking to solve it.
            findings.append({"id": item["finding_id"], "kind": "freshness", "blocking": item["verdict"] != "body_modified", "instance_id": item["instance_id"], "verdict": item["verdict"]})
    # A pre-1.1 bundle with no document signature cannot be compared for
    # staleness. Recording it on the bundle is not enough: an unsurfaced
    # degradation is the silent one this schema version exists to end, so it
    # becomes a finding like any other. Not blocking -- the geometry is fine and
    # solvable, it is only the freshness answer that is unavailable.
    for degradation in getattr(bundle, "degradations", ()):
        findings.append(
            {
                "id": _finding_id("stale-detection-unavailable", degradation),
                "kind": "stale-detection-unavailable",
                "blocking": False,
                "reason": degradation,
            }
        )
    verification = built.get("symmetry_verification")
    verification = verification if isinstance(verification, Mapping) else {}
    declared_planes = list(declared_domain_planes(manifest))
    if declared_planes:
        # Not a warning: the reduction was asked for, checked against the mesh,
        # and granted. It is recorded so the run says which domain it solved.
        findings.append(
            {
                "id": _finding_id(
                    "declared-reduced-domain",
                    {"cache_key": cache_key, "planes": declared_planes},
                ),
                "kind": "declared-reduced-domain",
                "blocking": False,
                "declared_cut_planes": declared_planes,
                "detail": (
                    "the return declares it was already cut on "
                    + ", ".join(declared_planes)
                    + "; the meshed boundary confirms each plane is open, and "
                    "the solver mirrors it rather than solving a partial model."
                ),
            }
        )
    # M1c-auto replaced the blocking "set Model domain" finding: a model that
    # looks cut is solved as shown, or mirrored on recorded evidence, and the
    # model card states which. The finding only records it, blocking nothing.
    # A plane the model was expected to give and the solve lost
    # (``domain_record.lost_plane_finding``): said where the model's other
    # notes are, never silently.
    for lost in record_notes:
        findings.append(
            {"id": _finding_id(lost["kind"], {"cache_key": cache_key, **lost}), **lost}
        )
    interpreted = interpretation_finding(domain_interpretation, decision=domain_decision)
    if interpreted is not None:
        findings.append(
            {
                "id": _finding_id(interpreted["kind"], {"cache_key": cache_key, **interpreted}),
                **interpreted,
            }
        )
    fallback = verification.get("fallback")
    if isinstance(fallback, Mapping):
        # The full mesh has passed the same validity gates as any other solve.
        # Losing an optimisation is a developer matter, never an approval gate.
        # Worded from the planes actually solved: a declared or recovered CAD
        # half keeps its plane when only WG's own cut was dropped.
        solved_domain = SOLVED_DOMAIN_BY_PLANES.get(
            len(imported_domain_planes({"symmetry": built.get("symmetry")})), "quarter"
        )
        # A half WG cut itself (its other cut failed) is not "as cut in CAD".
        cut_in_cad = not list(fallback.get("kept_cut_planes") or [])
        lost_planes = [
            *list(fallback.get("rejected_cut_planes") or []),
            *list(fallback.get("refused_cut_planes") or []),
        ]
        findings.append(
            {
                "id": _finding_id(
                    "symmetry-cut-unverified",
                    {"cache_key": cache_key, "reason": fallback.get("reason")},
                ),
                "kind": "symmetry-cut-unverified",
                "blocking": False,
                "rejected_cut_planes": list(fallback.get("rejected_cut_planes") or []),
                "detected_planes": list(fallback.get("detected_planes") or []),
                "capped_planes": list(fallback.get("capped_planes") or []),
                "off_plane_free_edge_count": fallback.get("off_plane_free_edge_count"),
                "solved_domain": solved_domain,
                "cut_in_cad": cut_in_cad,
                "detail": symmetry_fallback_detail(
                    solved_domain, cut_in_cad=cut_in_cad, lost_planes=lost_planes
                ),
            }
        )
    if built["healing"]["performed"]:
        findings.append({"id": _finding_id("healing-performed", {"mode": built["healing"]["mode"], "cache_key": cache_key}), "kind": "healing-performed", "blocking": False, "mode": built["healing"]["mode"], "detail": "WG repaired the mesh and can solve this model."})
    for item in built.get("role_findings", []):
        kind = str(item.get("kind"))
        if kind in {
            "geometry-overrode-paint",
            "source-paint-missing",
            "source-area-drift-override",
        }:
            findings.append({"id": _finding_id(kind, item), "kind": kind, "blocking": True, **{key: value for key, value in item.items() if key != "kind"}})
    for source_id in sorted(skipped_source_ids):
        findings.append({"id": _finding_id("source-skip", source_id), "kind": "source-skip", "blocking": True, "source_id": source_id})
    for source_id, resolution in built.get("role_resolution", {}).items():
        if resolution.get("skipped") and source_id not in skipped_source_ids:
            findings.append({"id": _finding_id("source-skip", {"source_id": source_id, "reason": resolution.get("reason")}), "kind": "source-skip", "blocking": True, "source_id": source_id, "reason": resolution.get("reason")})

    (
        bundle_destination,
        staged_bundle,
        staged_bundle_root,
        replacing_bundle,
    ) = _stage_bundle_cas(bundle, imports_root)
    effective_skipped_source_ids = sorted(
        set(skipped_source_ids)
        | {
            str(source_id)
            for source_id, resolution in built.get("role_resolution", {}).items()
            if resolution.get("skipped")
        }
    )
    effective_mesh = {
        **normalized_mesh,
        "source_size_mm": {
            source_id: size
            for source_id, size in normalized_mesh["source_size_mm"].items()
            if source_id not in effective_skipped_source_ids
        },
    }

    anchor_instance_id = built["normalisation"].get("anchor_instance_id")
    anchor_design_id = next(
        (
            str(instance["design_id"])
            for instance in manifest["instances"]
            if instance["instance_id"] == anchor_instance_id
            and instance.get("design_id")
        ),
        None,
    )
    document_meta = manifest.get("document") or {}
    document_native_id = str(document_meta.get("native_id") or "").strip() or None
    document_name = str(document_meta.get("name") or "").strip() or None
    # Resolved out here rather than inside ``publish``: that callback already
    # runs inside ``allocate_ingest``'s transaction, and a claim written from
    # within it would be a nested write on the same connection.
    project = _resolve_project(
        store, anchor_design_id, document_native_id, document_name
    )

    def publish(ingest_id: str, created_at: str) -> str:
        anchor_instance_id = built["normalisation"].get("anchor_instance_id")
        anchor_instance = next(
            (
                instance
                for instance in manifest["instances"]
                if instance["instance_id"] == anchor_instance_id
            ),
            None,
        )
        record: dict[str, Any] = {
            "ingest_id": ingest_id,
            "created_at": created_at,
            "return_id": manifest["return"]["id"],
            "acoustic_domain": "free-space",
            "manifest_sha256": bundle.manifest_sha256,
            "artifact_sha256": bundle.artifact_sha256,
            "bundle_store_path": str(bundle_destination),
            "mesh_store_path": str(mesh_path),
            "mesh_cache_key": cache_key,
            "mesh_content_sha256": mesh_content_sha256,
            "mesh_cache_hit": cache_hit,
            "viewport_mesh": (
                {
                    "available": True,
                    "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
                    "store_path": str(viewport_mesh_path),
                    "cache_key": viewport_cache_key,
                    "content_sha256": viewport_artifact["content_sha256"],
                    "cache_hit": viewport_cache_hit,
                    "transformed_geometry_hash": viewport_artifact[
                        "transformed_geometry_hash"
                    ],
                    "stats": viewport_artifact["stats"],
                    "metadata": viewport_artifact["metadata"],
                }
                if viewport_artifact is not None
                else {
                    "available": False,
                    "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
                    # The lookup key is derived from the bundle and the prep
                    # options alone, so it is knowable before the tessellation
                    # exists. Recording it is what lets a sealed record point at
                    # an artifact built after it was sealed, without the record
                    # ever being rewritten.
                    "pending": True,
                    "lookup_key": viewport_lookup_key,
                    "reason": "visual tessellation is still being prepared",
                }
                if viewport_deferred
                else {
                    "available": False,
                    "reason": viewport_failure_reason
                    or "visual tessellation unavailable",
                }
            ),
            "scope": {
                "status": manifest["scope"]["status"],
                "degraded_skip_count": len(scope_findings),
                "included": manifest["scope"]["included"],
                "skipped": manifest["scope"]["skipped"],
            },
            "evidence": {
                "instances": [
                    {
                        "instance_id": instance["instance_id"],
                        "local_body_state": instance["body_evidence"]["local_body_state"],
                        "baseline_fingerprint": instance["body_evidence"].get("baseline_fingerprint"),
                        "observed_fingerprint": instance["body_evidence"].get("observed_fingerprint"),
                        "observed_at": instance["body_evidence"]["observed_at"],
                    }
                    for instance in manifest["instances"]
                ],
                "fem_air_volumes": manifest["scope"]["fem_air_volumes"],
                "fem_regions": _fem_region_evidence(manifest),
            },
            "identity": instance_identity_inventory(
                manifest, selected_instance_id=resolved_instance_id
            ),
            "consistency": {"status": "accepted", "checked_instances": len(manifest["instances"])},
            "normalisation": record_normalisation,
            "anchor": (
                {
                    "instance_id": anchor_instance["instance_id"],
                    "design_id": anchor_instance["design_id"],
                    "throat_frame": built["normalisation"].get(
                        "anchor_throat_frame"
                    ),
                }
                if anchor_instance is not None
                else {
                    "instance_id": None,
                    "design_id": None,
                    "throat_frame": None,
                }
            ),
            # The archive names a captured Fusion document by the return state
            # it belongs to, and a run record has to say which document it came
            # from. Both facts are in the manifest; neither survived into the
            # record, so a solved run could not be traced back to its document.
            "document": {
                "name": str((manifest.get("document") or {}).get("name") or ""),
                "native_id": (manifest.get("document") or {}).get("native_id"),
                "return_state_hash": (manifest.get("assembly") or {}).get(
                    "signature_hash"
                ),
                "file": cad_document_member(manifest),
            },
            # Which project this return belongs to. Without it a CAD-authored
            # document has no lineage anywhere downstream, so its runs cannot
            # be grouped with it and its archive folder is derived twice.
            "project": project,
            "sources": manifest["sources"],
            "mesh_sizes": effective_mesh,
            # The mesh cache address of the preparation this record was asked
            # for (``mesh_preparation``), before WG's own domain decisions: a
            # press asking for the same preparation computes the same key. An
            # adopted mesh is at no such address, so it names none.
            **({"mesh_lookup_key": prepared.lookup_key} if adopted is None else {}),
            # The setup preparation options it was asked for, so a screen
            # restoring another setup knows this mesh is not that one's.
            "preparation_options": requested_preparation,
            **({"mesh_snapshot": deepcopy(manifest["mesh"])} if authored_mesh is not None else {}),
            "skipped_source_ids": effective_skipped_source_ids,
            "role_resolution": built["role_resolution"],
            "role_findings": built.get("role_findings", []),
            "symmetry": built["symmetry"],
            "symmetry_verification": built.get("symmetry_verification"),
            # A cut kept on the negative side, reflected at mesh level onto
            # the side the solver mirrors (``reflect_triangle_mesh``); None
            # when the mesh was not reflected.
            "reflection": built.get("reflection"),
            "domain_interpretation": domain_interpretation,
            "domain_decision": domain_decision,
            # What each source actually kept through the cut, measured rather
            # than assumed. It was computed and dropped before, which left the
            # reduction with no observable evidence at all outside the mesher.
            "post_cut_source_areas": built.get("post_cut_source_areas") or {},
            "healing": built["healing"],
            "freshness": freshness,
            "polar_grid_derivation": built["polar_grid_derivation"],
            "sizing_estimate": built["sizing_estimate"],
            "tag_namespace": built["tag_allocation"]["tag_namespace"],
            "tag_map": built["tag_allocation"]["tag_map"],
            "source_tags": built["tag_allocation"]["source_tags"],
            "mesh": {"stats": built["stats"], "metadata": built["metadata"], "integrity": built["integrity"]},
            "transformed_geometry_hash": built["transformed_geometry_hash"],
            "findings": findings,
            "finding_ids": [item["id"] for item in findings],
            # The user chose Solve anyway over the triangle ceiling for this
            # mesh: a Solve of it carries the choice, so it is not asked again.
            **({"mesh_limit_override": True} if options.get("mesh_limit_override") is True else {}),
        }
        # Cross-ingestion run matching must cover the prepared solver input,
        # including the domain and source interpretation. The viewport's
        # centre/area fingerprint is deliberately insufficient for this.
        if fem_regions:
            record["fem_regions"] = fem_regions
        if coupled_exterior is not None:
            record["coupled_exterior"] = coupled_exterior
        # Replay validates a freshly reconstructed record before either the row
        # or its retained bundle becomes visible, like file registration does.
        if validate_record is not None:
            validate_record(record)
        sealed = seal_prepared_record(record, producer="cad")
        _publish_staged_bundle(
            bundle_destination, staged_bundle, replace_existing=replacing_bundle
        )
        return sealed

    try:
        row = store.allocate_ingest(
            manifest_sha256=bundle.manifest_sha256,
            artifact_sha256=bundle.artifact_sha256,
            record_builder=publish,
            commit_guard=commit_guard,
        )
    finally:
        if staged_bundle_root is not None:
            shutil.rmtree(staged_bundle_root, ignore_errors=True)
    published = json.loads(str(row["record_json"]))
    _record_mesh_recovery_diagnostic(published)
    try:
        remember_provenance_reading(store, published)
    except Exception:  # noqa: BLE001 - memory for the next version, never this one's outcome
        logger.warning("Could not remember the domain reading of %s", published.get("ingest_id"), exc_info=True)
    return published


#: What a solve mesh is of the model, by the number of planes it is mirrored on.
SOLVED_DOMAIN_BY_PLANES = DOMAIN_FRACTION_BY_PLANE_COUNT


def symmetry_fallback_detail(
    solved_domain: str, *, cut_in_cad: bool = True, lost_planes: Iterable[str] = ()
) -> str:
    """The one calm line for a symmetry fallback, worded from what is solved.

    ``cut_in_cad`` is False when WG itself cut the reduced domain it kept
    (one of its cuts survived where another failed its check); the line then
    names the mirror it lost (``lost_planes``).
    """

    if solved_domain == "full":
        return "WG will solve the whole model; symmetry could not be used for this one."
    if not cut_in_cad:
        from server.solver.domain_record import mirror_words

        lost = [plane for plane in ("x0", "y0") if plane in set(lost_planes)]
        named = " and ".join(mirror_words(plane) for plane in lost) or "other"
        return (
            f"WG will solve the {solved_domain} model; it could not use the {named} "
            "symmetry plane for this one."
        )
    return (
        f"WG will solve the {solved_domain} model as cut in CAD; it could not use any "
        "further symmetry for this one."
    )


def _record_mesh_recovery_diagnostic(record: Mapping[str, Any]) -> None:
    """One structured developer record for a successful mesh recovery, cached or new.

    Keep technical evidence here and in the immutable preparation, rather than
    asking the user to approve a correct but slower mesh. Deliberately select
    fields: bundle paths and exception strings are not diagnostic identifiers.
    """
    fallback = (record.get("symmetry_verification") or {}).get("fallback")
    healing = record.get("healing") or {}
    if not fallback and not healing.get("performed"):
        return
    diagnostic = {
        "event": "cad_mesh_recovery",
        "ingest_id": record["ingest_id"],
        "manifest_sha256": record["manifest_sha256"],
        "mesh_cache_key": record["mesh_cache_key"],
        "cache_hit": record["mesh_cache_hit"],
        "user_outcome": "proceed",
        "solved_planes": list(imported_domain_planes(record)),
        "symmetry_fallback": fallback,
        "healing": {key: healing.get(key) for key in (
            "performed", "mode", "options", "topology_before", "topology_after",
        )},
    }
    # The application file formatter persists message text. Keep the JSON in
    # that text as well as extra so structured evidence survives server.log.
    logger.warning("CAD mesh recovery accepted: %s", json.dumps(diagnostic, sort_keys=True),
                   extra={"cad_mesh_recovery": diagnostic})


# One aggregate budget for all region children, queueing, staging and publication.
# Density and region count remain entirely user-selected.
FEM_REGIONS_WALL_TIME_S = MESH_BUDGET.wall_time_s
_FEM_TIMEOUT_MESSAGE = "preparing the FEM regions took too long. Simplify these regions in CAD, then send the model again."


def _fem_timeout(labels: str) -> IngestRefusal:
    return IngestRefusal("stage 7 meshing", f"{labels}: {_FEM_TIMEOUT_MESSAGE}", user_worded=True)


def _check_fem_deadline(deadline: float, labels: str) -> None:
    if time.monotonic() >= deadline:
        raise _fem_timeout(labels)


def _horizontal_fem_refusal(labels: str) -> IngestRefusal:
    return IngestRefusal("stage 6 symmetry", f"{labels}: This solve cannot use only a horizontal symmetry cut. "
                            "Send the whole model, or include the vertical symmetry cut "
                            "when preparing it.", symmetry_plane="y0", user_worded=True)


def _fem_labels(regions: list[dict[str, Any]]) -> str:
    return "; ".join(
        f"FEM region {region['name']!r}" + "".join(
            f", group {group['name']!r}" for group in region["surface_groups"]
            if group["kind"] == "interface"
        ) for region in regions
    )


def _refuse_fem_domain(manifest: Mapping[str, Any], options: Mapping[str, Any], planes: Any, *,
                       final_domain: bool = True) -> str:
    """Check declarations early, then engine coverage after AUTO chooses its cuts."""
    regions = manifest["scope"].get("fem_regions", [])
    if not regions:
        return ""
    if not fem_regions_enabled():
        raise IngestRefusal(
            "stage 7 meshing",
            "This model contains FEM regions, which are turned off in WG. Remove the FEM regions in CAD before sending the model again.",
            user_worded=True,
        )
    from server.solver.coupled_admission import fem_group_options_problem

    problem = fem_group_options_problem(regions)
    if problem:
        code, message = problem
        raise IngestRefusal("stage 2 scope gate", message, reason_code=code, user_worded=True)
    # Shared moving groups are retained here: the CAD declaration does not
    # carry WG's driver spec. Admission checks multi-region channels against
    # the chosen electrodynamic drivers before any solve can start.
    labels = _fem_labels(regions)
    planes = set(planes)
    if any(p not in {"x0", "y0"} for p in planes):
        raise IngestRefusal("stage 7 meshing", f"{labels}: FEM regions cannot use this symmetry cut. Send the whole model, or cut it only on the horizontal or vertical centre plane.", user_worded=True)
    if final_domain and not beat_supports_cut_planes(planes):
        raise _horizontal_fem_refusal(labels)
    return labels


def _mesh_coupled_regions(
    bundle: WgReturnBundle, imports_root: Path, exterior: Mapping[str, Any],
    sizes: Mapping[str, Any], options: Mapping[str, Any], applied_planes: Any,
    *, deadline: float | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Gate all air/material contacts; retain a coupled skin only for interfaces.

    Even one interior-only region replays/fingerprints the assembly and runs
    Boolean overlap checks. That child exits before mesh generation, leaving
    the independent FEM child responsible for its retained mesh.
    """
    regions = bundle.manifest["scope"].get("fem_regions", [])
    if not regions:
        return None, {}
    labels = _refuse_fem_domain(bundle.manifest, options, (
        *applied_planes, *declared_domain_planes(bundle.manifest),
        *imported_domain_planes({"symmetry": exterior.get("symmetry")}),
    ))
    interfaces = [region for region in regions
                  if any(group["kind"] == "interface" for group in region["surface_groups"])]
    if deadline is None:
        deadline = time.monotonic() + FEM_REGIONS_WALL_TIME_S

    _check_fem_deadline(deadline, labels)
    from server.contracts.wglink_protocol import source_physical_name

    recipe = exterior.get("viewport_recipe")
    if not isinstance(recipe, Mapping):
        raise IngestRefusal("stage 7 meshing", f"{labels}: normalisation mismatch: exterior replay recipe is missing.")
    names = {}
    allocation = exterior["tag_allocation"]
    source_by_id = {source["id"]: source for source in bundle.manifest["sources"]}
    for raw_tag, indices in recipe["groups_by_tag"].items():
        tag = int(raw_tag)
        entry = allocation["tag_map"][str(tag)]
        source_id = entry.get("source_id")
        if source_id is None or not indices:
            continue
        source = source_by_id[source_id]
        name = source_physical_name(tag, source_id, source.get("instance_id"), source["role"])
        names[name] = {"indices": indices, "size_mm": sizes["source_size_mm"][source_id],
                       "kind": {"kind": "moving", "drive_channel_id": source["default_drive_channel_id"]}}
    members = {region["region_id"]: {
        "path": str(bundle.members[region["file"]]), **bundle.manifest["files"][region["file"]],
    } for region in regions}
    try:
        coupled = build_coupled_mesh_isolated(
            bundle.assembly_path, regions, members=members, recipe=recipe,
            expected_geometry_hash=exterior["transformed_geometry_hash"],
            normalisation_matrix=exterior["normalisation"]["matrix"], sizes=sizes, exterior_names=names,
            domain_planes=imported_domain_planes({"symmetry": exterior.get("symmetry")}),
            cut_planes=tuple((exterior.get("symmetry") or {}).get("cut_planes") or ()),
            expected_sha256=bundle.artifact_sha256, expected_size_bytes=bundle.artifact_size_bytes,
            deadline=deadline,
            contacts_only=not interfaces,
        )
    except Exception as exc:
        message = exc.detail if isinstance(exc, ChildRefusal) else str(exc)
        # Region refusals name the declared regions themselves; label only
        # a refusal that names none.
        if "FEM region" not in message:
            message = f"{labels}: {message}"
        raise IngestRefusal("stage 7 meshing", message,
                            symmetry_plane=getattr(exc, "symmetry_plane", None),
                            user_worded=_fem_rule(exc)) from exc
    _check_fem_deadline(deadline, labels)
    if not interfaces:
        return None, {}
    built = coupled["exterior"]
    digest = mesh_text_sha256(built["msh_text"])
    lookup_key = hashlib.sha256(_canonical({
        "pipeline_contract": "wg-import-coupled-v1", "assembly": bundle.artifact_sha256,
        "regions": regions, "members": {r["file"]: bundle.manifest["files"][r["file"]] for r in regions},
        "recipe": recipe, "sizes": sizes, "names": names, "mesher": mesher_identity(),
        "symmetry": exterior.get("symmetry"),
    })).hexdigest()
    key = hashlib.sha256(_canonical({"lookup_key": lookup_key, "sha256": digest})).hexdigest()
    path = imports_root / "meshes" / key / "coupled" / "exterior.msh"
    try:
        _write_cache(path, path.with_suffix(".json"), built, exact_bytes=True)
        retained = {"mesh_store_path": str(path), "mesh_cache_key": key, "mesh_lookup_key": lookup_key,
                    "mesh_content_sha256": digest, "mesh_size_bytes": len(built["msh_text"].encode("utf-8")),
                    "stats": built["stats"], "physical_names": built["physical_names"],
                    "normalisation_matrix": built["normalisation_matrix"]}
        if "surface_group_resolution" in built:
            retained["surface_group_resolution"] = built["surface_group_resolution"]
        read_verified_import_mesh(retained)
    except Exception as exc:
        raise IngestRefusal(
            "stage 7 meshing", f"{labels}: could not publish and verify the coupled exterior mesh artifact: {exc}",
        ) from exc
    _check_fem_deadline(deadline, labels)
    return retained, coupled["regions"]


def _fem_region_lookup_key(
    region: Mapping[str, Any], member: Mapping[str, Any], exterior: Mapping[str, Any] | None,
    *, coupled_sha256: str | None = None,
) -> str:
    """The inputs a FEM region mesh is named by (and, coupled, the coupled mesh's bytes)."""

    return hashlib.sha256(_canonical({
        "pipeline_contract": "wg-import-fem-v1",
        "region": region, "member": member, "mesher": mesher_identity(),
        "symmetry": (exterior or {}).get("symmetry"),
        "normalisation_matrix": ((exterior or {}).get("normalisation") or {}).get("matrix"),
        **({"coupled_sha256": coupled_sha256} if coupled_sha256 is not None else {}),
    })).hexdigest()


def _fem_meshing_fingerprint() -> str | None:
    """A digest of WG's own code that turns a FEM region member into its mesh.

    Region meshing lives in WG (``fem_regions``, run by the child's
    ``_task_fem_region``), not in the mesher, and no hand-kept version string
    has ever tracked it. So the cache index is keyed by the code itself: any
    edit to it is a miss, which costs at most the rebuild every ingest made
    before the index existed. None when the source cannot be read (a build
    without sources), and then nothing is served from the index.
    """

    import inspect

    from server.cadlink.intake import child_main
    from server.mesh import fem_regions, imported

    try:
        sources = [
            inspect.getsource(fem_regions),
            inspect.getsource(child_main._task_fem_region),
            # Everything that places a region in the solve frame.
            inspect.getsource(imported.replay_solver_placement),
            inspect.getsource(imported.apply_rigid_normalisation),
            inspect.getsource(imported.apply_origin_shift),
            inspect.getsource(imported.rigid_occ_motion),
            inspect.getsource(imported._axis_angle_matrix),
            inspect.getsource(imported._translation_matrix),
        ]
    except (OSError, TypeError):
        return None
    return "sha256:" + hashlib.sha256("\0".join(sources).encode("utf-8")).hexdigest()


def _fem_region_index_path(imports_root: Path, lookup_key: str) -> Path | None:
    """Where a region mesh's cache index lives, or None when it may not be served.

    The record's ``mesh_lookup_key`` names the artifact and stays exactly what
    it was. The index is keyed by more: everything else a region mesh depends
    on -- gmsh, the mesher package, and WG's own region meshing code -- so a
    change to any of them is a miss, never an old mesh served for new code.
    """

    fingerprint = _fem_meshing_fingerprint()
    if fingerprint is None:
        return None
    index_key = hashlib.sha256(_canonical({
        "pipeline_contract": "wg-import-fem-index-v1",
        "lookup_key": lookup_key,
        "gmsh_version": _package_version("gmsh"),
        "mesher_version": _package_version("hornlab-waveguide-mesher"),
        "fem_meshing": fingerprint,
    })).hexdigest()
    return imports_root / "meshes" / "index" / f"{index_key}.txt"


def _cached_fem_region(
    imports_root: Path, index_path: Path, lookup_key: str, region: Mapping[str, Any]
) -> dict[str, Any] | None:
    """A region mesh this index names, when its bytes still are what it was named for.

    The index is a shortcut, not evidence, exactly as for the exterior mesh:
    the artifact's own name must be reproduced from the record's lookup key and
    the digest of the bytes read back.
    """

    key = _read_cas_index(index_path)
    if key is None:
        return None
    path = imports_root / "meshes" / key / "fem" / f"region-{region['region_id']}.msh"
    built = _load_cached_mesh(path, path.with_suffix(".json"), exact_bytes=True)
    if built is None or hashlib.sha256(
        _canonical({"lookup_key": lookup_key, "sha256": built["content_sha256"]})
    ).hexdigest() != key:
        return None
    return built


def _solver_placement(exterior: Mapping[str, Any]) -> dict[str, Any]:
    """How the exterior was placed in the solve frame, for a region to repeat.

    The exterior's two recorded operations (``replay_solver_placement``), so
    a region meshed on its own lands exactly where the exterior did. An
    exterior without a replay recipe is placed by its solve matrix alone. The
    replay must reproduce the exterior's solve matrix, so a partial recipe
    (no matrix, or a recentred exterior whose shift is missing) is refused in
    the child rather than placing the region elsewhere.
    """

    recipe = exterior.get("viewport_recipe")
    if not isinstance(recipe, Mapping):
        return {"normalisation_matrix": exterior["normalisation"]["matrix"]}
    return {
        key: recipe[key]
        for key in ("normalisation_matrix", "recentre_translation_mm")
        if key in recipe
    }


def _mesh_fem_regions(
    bundle: WgReturnBundle, imports_root: Path, coupled: Mapping[str, Any] | None = None,
    *, deadline: float | None = None, exterior: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Mesh every declared member after the exterior, retaining verified inputs."""

    regions = bundle.manifest["scope"].get("fem_regions", [])
    if not regions:
        return []
    if not fem_regions_enabled():
        raise IngestRefusal(
            "stage 7 meshing",
            "This model contains FEM regions, which are turned off in WG. Remove the FEM regions in CAD before sending the model again.",
            user_worded=True,
        )
    records = []
    if deadline is None:
        deadline = time.monotonic() + FEM_REGIONS_WALL_TIME_S

    for region in regions:
        _check_fem_deadline(deadline, f"FEM region {region['name']!r}")
        member = bundle.manifest["files"][region["file"]]
        is_coupled = region["region_id"] in (coupled or {})
        # A region meshed on its own is named by its inputs alone, so its
        # cached artifact is found before any child is started. (A coupled
        # region's name also binds the coupled mesh, built by the caller.)
        own_lookup_key = None if is_coupled else _fem_region_lookup_key(region, member, exterior)
        cached_index = (
            None if own_lookup_key is None
            else _fem_region_index_path(imports_root, own_lookup_key)
        )
        try:
            built = (coupled or {}).get(region["region_id"])
            if built is None and cached_index is not None:
                built = _cached_fem_region(imports_root, cached_index, own_lookup_key, region)
            cache_hit = built is not None and not is_coupled
            if built is None:
                built = build_fem_region_mesh_isolated(
                    bundle.members[region["file"]], region,
                    expected_sha256=member["sha256"],
                    expected_size_bytes=member["size_bytes"],
                    deadline=deadline,
                    **({"placement": _solver_placement(exterior),
                        "normalisation_matrix": exterior["normalisation"]["matrix"],
                        "domain_planes": imported_domain_planes({"symmetry": exterior.get("symmetry")}),
                        "cut_planes": tuple((exterior.get("symmetry") or {}).get("cut_planes") or ())}
                       if exterior and (exterior.get("normalisation") or {}).get("matrix") is not None else {}),
                )
        except Exception as exc:
            # Typed face-matching errors already name the group. Child crashes
            # and timeouts also block ingestion, with the region added here.
            raise IngestRefusal(
                "stage 7 meshing", f"FEM region {region['name']!r}: {exc}",
                symmetry_plane=getattr(exc, "symmetry_plane", None),
                user_worded=_fem_rule(exc),
            ) from exc
        _check_fem_deadline(deadline, f"FEM region {region['name']!r}")
        digest = mesh_text_sha256(built["msh_text"])
        lookup_key = _fem_region_lookup_key(
            region, member, exterior, coupled_sha256=digest if is_coupled else None,
        )
        # Bind the path to output bytes as well as inputs: a later meshing run
        # cannot overwrite the artifact named by an immutable older record.
        key = hashlib.sha256(_canonical({"lookup_key": lookup_key, "sha256": digest})).hexdigest()
        path = imports_root / "meshes" / key / "fem" / f"region-{region['region_id']}.msh"
        try:
            if not cache_hit:
                _write_cache(path, path.with_suffix(".json"), built, exact_bytes=True)
                if cached_index is not None:
                    _write_cas_index(cached_index, key)
            retained = {
                **region,
                "member_sha256": member["sha256"],
                "member_size_bytes": member["size_bytes"],
                "mesh_store_path": str(path),
                "mesh_cache_key": key,
                "mesh_lookup_key": lookup_key,
                "mesh_content_sha256": digest,
                "mesh_size_bytes": len(built["msh_text"].encode("utf-8")),
                "stats": built["stats"],
                "physical_names": built["physical_names"],
                **({"normalisation_matrix": built["normalisation_matrix"]} if "normalisation_matrix" in built else {}),
            }
            read_verified_import_mesh(retained)
        except Exception as exc:
            raise IngestRefusal(
                "stage 7 meshing", f"FEM region {region['name']!r}: could not publish "
                f"and verify its mesh artifact: {exc}",
            ) from exc
        _check_fem_deadline(deadline, f"FEM region {region['name']!r}")
        records.append(retained)
    return records


def _fem_region_evidence(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "region_id": region["region_id"],
            "name": region["name"],
            "file": region["file"],
            "sha256": manifest["files"][region["file"]]["sha256"],
            "surface_groups": [
                {
                    "group_id": group["group_id"],
                    "name": group["name"],
                    "kind": group["kind"],
                    "face_count": len(group["faces"]),
                    **({"lining": dict(group["lining"])} if "lining" in group else {}),
                    **({"relative_level_db": group["relative_level_db"]} if "relative_level_db" in group else {}),
                }
                for group in region["surface_groups"]
            ],
        }
        for region in manifest["scope"].get("fem_regions", [])
    ]


def current_fem_evidence(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Derive missing region evidence from the sealed return's verified manifest.

    The digest binds these bytes to the manifest validated during ingestion,
    without reapplying today's feature admission flag to an accepted return.
    Persisted ingestion records remain immutable.
    """

    evidence = record.get("evidence")
    evidence = evidence if isinstance(evidence, Mapping) else {}
    if "fem_regions" in evidence:
        return evidence
    if record.get("producer") == "native" or "native_source" in record:
        # A native source has no wgreturn manifest and cannot declare regions.
        return {**evidence, "fem_regions": []}
    try:
        bundle_path = Path(record["bundle_store_path"])
        manifest_path = bundle_path / "wgreturn.json"
        if bundle_path.is_symlink() or manifest_path.is_symlink():
            raise ValueError("retained manifest is a symlink")
        with manifest_path.open("rb") as handle:
            raw_manifest = handle.read(MAX_WGRETURN_JSON_BYTES + 1)
        if len(raw_manifest) > MAX_WGRETURN_JSON_BYTES:
            raise ValueError("retained manifest exceeds the size limit")
        digest = "sha256:" + hashlib.sha256(raw_manifest).hexdigest()
        if digest != record.get("manifest_sha256"):
            raise ValueError("retained manifest digest mismatch")
        manifest = json.loads(raw_manifest)
        if not isinstance(manifest, Mapping) or not isinstance(manifest.get("scope"), Mapping):
            raise ValueError("retained manifest has no scope")
        regions = _fem_region_evidence(manifest)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        raise IngestRefusal(
            "FEM evidence",
            "The retained return manifest cannot be verified; re-ingest this return before solving.",
        ) from exc
    return {**evidence, "fem_regions": regions}


def get_ingestion_record(store: CadLinkStore, ingest_id: str) -> dict[str, Any] | None:
    from server.mesh.records import get_prepared_mesh

    return get_prepared_mesh(store, ingest_id)


def deferred_viewport_lookup_key(record: Mapping[str, Any]) -> str | None:
    """The lookup key of a record whose display artifact is still coming."""

    viewport = record.get("viewport_mesh")
    if not isinstance(viewport, Mapping) or viewport.get("pending") is not True:
        return None
    key = viewport.get("lookup_key")
    return str(key) if isinstance(key, str) and len(key) == 64 else None


def current_viewport_record(record: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a view of a persisted record that obeys today's viewport contract.

    Ingestion records are immutable, so records sealed before the viewport
    contract was recorded cannot be rewritten.  Their saved artifact or index
    key is deliberately not trusted as current.  Instead, derive a v2-namespaced
    migration key and expose the record as pending; the ordinary deferred path
    then builds and verifies the artifact under that key.
    """

    viewport = record.get("viewport_mesh")
    if not isinstance(viewport, Mapping):
        return record
    # A record sealed before the in-line ingest checked the display mesh's
    # geometry can name one cut from another model (an older frame or healing
    # rung). It is not shown; it is rebuilt like a pre-contract one.
    foreign = viewport.get("available") is True and viewport.get(
        "transformed_geometry_hash"
    ) != record.get("transformed_geometry_hash")
    if viewport.get("pipeline_contract") == IMPORT_VIEWPORT_PIPELINE_CONTRACT and not foreign:
        return record
    if viewport.get("available") is not True and viewport.get("pending") is not True:
        return record
    legacy_identity = (
        viewport.get("lookup_key")
        or viewport.get("cache_key")
        or viewport.get("content_sha256")
        or "unknown"
    )
    lookup_key = hashlib.sha256(
        _canonical(
            {
                "viewport_pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
                "legacy_viewport_identity": legacy_identity,
                "artifact_sha256": record.get("artifact_sha256"),
                "manifest_sha256": record.get("manifest_sha256"),
                "transformed_geometry_hash": record.get("transformed_geometry_hash"),
            }
        )
    ).hexdigest()
    return {
        **record,
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
            "reason": "the saved display tessellation predates the current contract",
        },
    }


def resolve_deferred_viewport(
    record: Mapping[str, Any], data_dir: str | Path
) -> dict[str, Any] | None:
    """Read a deferred display artifact, or None while it does not exist yet.

    The record cannot vouch for this artifact -- it was sealed before the
    artifact was built -- so the two independent facts that make it trustworthy
    are checked here instead: the file name is the digest of its own bytes, and
    its sidecar names the same normalized geometry the solve mesh was cut from.
    """

    lookup_key = deferred_viewport_lookup_key(record)
    if lookup_key is None:
        return None
    imports_root = data_paths(data_dir).root / "imports"
    cache_key, artifact = _indexed_viewport_artifact(
        imports_root,
        lookup_key,
        expected_geometry_hash=str(record.get("transformed_geometry_hash") or ""),
    )
    if artifact is None:
        return None
    return {**artifact, "cache_key": cache_key}


def build_deferred_viewport(
    record: Mapping[str, Any], data_dir: str | Path
) -> dict[str, Any] | None:
    """:func:`_build_deferred_viewport`, with prepared-mesh collection held off meanwhile."""

    with prepared_mesh_use():
        return _build_deferred_viewport(record, data_dir)


def _build_deferred_viewport(
    record: Mapping[str, Any], data_dir: str | Path
) -> dict[str, Any] | None:
    """Tessellate the display mesh for an already-published record.

    Everything this needs was written down before the record was sealed: the
    staged bundle holds the STEP and its manifest, and the solve mesh's sidecar
    holds the recipe, the tag allocation and the geometry hash the tessellation
    must reproduce. So this reads the same inputs the in-line path used and
    produces a byte-identical artifact -- it is the same build, moved.
    """

    lookup_key = deferred_viewport_lookup_key(record)
    if lookup_key is None:
        return None
    imports_root = data_paths(data_dir).root / "imports"
    existing = resolve_deferred_viewport(record, data_dir)
    if existing is not None:
        return existing

    bundle_root = Path(str(record.get("bundle_store_path") or ""))
    try:
        manifest = json.loads((bundle_root / "wgreturn.json").read_text(encoding="utf-8"))
        sidecar = json.loads(
            Path(str(record["mesh_store_path"])).with_suffix(".json").read_text(encoding="utf-8")
        )
    except (KeyError, OSError, ValueError) as exc:
        raise IngestRefusal("stage 7 meshing", f"deferred viewport inputs are unreadable: {exc}") from exc
    recipe = sidecar.get("viewport_recipe")
    if not isinstance(recipe, Mapping):
        raise IngestRefusal(
            "stage 7 meshing",
            "the cached solve mesh carries no viewport recipe; re-ingest the CAD return",
        )
    assembly_path = bundle_root / str(manifest["assembly"]["file"])
    assembly_record = manifest["files"][str(manifest["assembly"]["file"])]
    generated = build_imported_viewport_mesh_isolated(
        assembly_path,
        manifest,
        recipe,
        expected_geometry_hash=str(record["transformed_geometry_hash"]),
        tag_allocation=sidecar["tag_allocation"],
        expected_sha256=str(assembly_record["sha256"]),
        expected_size_bytes=int(assembly_record["size_bytes"]),
    )
    artifact, cache_key, _ = _publish_viewport_artifact(
        imports_root,
        generated,
        transformed_geometry_hash=str(record["transformed_geometry_hash"]),
        healing=sidecar.get("healing") or {},
        lookup_key=lookup_key,
    )
    return {**artifact, "cache_key": cache_key}


__all__ = [
    "IngestRefusal",
    "build_deferred_viewport",
    "compute_freshness",
    "current_fem_evidence",
    "current_viewport_record",
    "deferred_viewport_lookup_key",
    "evaluate_instance_freshness",
    "get_ingestion_record",
    "ingest_bundle",
    "resolve_deferred_viewport",
    "validate_registry_echoes",
    "validate_scope_inventory",
]

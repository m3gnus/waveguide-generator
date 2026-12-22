"""Freshness, consistency, persistence, and endpoint transport contracts."""

from __future__ import annotations

from copy import deepcopy
from functools import partial
import json
import hashlib
import math
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import asyncio
import logging

import pytest
import numpy as np
from fastapi import HTTPException
from pydantic import ValidationError

from server.cadlink.intake import returns_folder
from server.app import create_app
from server.cadlink.api import (
    CadReturnIngestRequest,
    get_design,
    get_ingest,
    get_ingest_viewport_mesh,
    list_designs,
    list_returns,
    post_ingest,
)
from server.cadlink.identity import SaveIdentity
from server.cadlink.intake.ingest import (
    IMPORT_MESH_PIPELINE_CONTRACT,
    IMPORT_VIEWPORT_PIPELINE_CONTRACT,
    IngestRefusal,
    _cache_key,
    _cache_lookup_key,
    _viewport_cache_lookup_key,
    _canonical,
    build_deferred_viewport,
    compute_freshness,
    current_viewport_record,
    deferred_viewport_lookup_key,
    evaluate_instance_freshness,
    ingest_bundle,
    instance_identity_inventory,
    _scope_findings,
    _stale_link_findings,
    resolve_deferred_viewport,
    validate_registry_echoes,
)
from server.mesh.imported import (
    IMPORTED_SURFACE_DEVIATION_MAX_MM,
    imported_tessellation_settings,
    IMPORTED_SURFACE_DEVIATION_MIN_MM,
    IMPORTED_SURFACE_DEVIATION_MM,
    ImportedMeshDependencyError,
    polar_grid_from_symmetry,
)
from server.mesh.artifact import mesh_text_sha256
from server.cadlink.wgreturn import WgReturnBundle
from server.cadlink.store import CadLinkStore
from server.engines.registry import EngineInfo, EngineRegistry
from server.jobs.models import SolveRequest
from server.jobs.runtime import JobRuntime
from server.jobs.store import JobStore
from server.mesh.gmsh_worker import _run_in_gmsh_session
from server.solver import metal
from test_cadlink_wgreturn import _manifest as wgreturn_manifest, write_bundle
from server.tests._symlinks import requires_symlinks


def _fingerprint(volume: float = 1.0):
    return {"is_solid": True, "volume_mm3": volume, "bbox_mm": [0, 0, 0, 1, 1, 1]}


def _instance(**updates):
    value = {"instance_id": "i", "design_id": "d", "export_id": "e", "export_sequence": 1, "design_hash": "dh", "geometry_hash": "gh", "origin_bundle_id": "b", "body_evidence": {"local_body_state": "unmodified", "baseline_fingerprint": _fingerprint(), "observed_fingerprint": _fingerprint()}}
    value.update(updates)
    return value


class _Store:
    def __init__(self, design=None, export=None):
        self.design = design
        self.export = export
    def get_design(self, _design_id):
        return self.design
    def get_export(self, _export_id):
        return self.export


@pytest.mark.parametrize(
    ("instance", "design", "recomputed", "verdict"),
    [
        (_instance(body_evidence={"local_body_state": "modified", "baseline_fingerprint": _fingerprint(), "observed_fingerprint": _fingerprint(2)}), {"design_hash": "dh"}, "gh", "body_modified"),
        (_instance(), None, "gh", "missing_design"),
        (_instance(), {"design_hash": "other"}, "gh", "design_changed"),
        (_instance(), {"design_hash": "dh"}, "other", "generator_changed"),
        (_instance(), {"design_hash": "dh"}, "gh", "current"),
    ],
)
def test_freshness_precedence_rows(instance, design, recomputed, verdict) -> None:
    result = evaluate_instance_freshness(instance, _Store(design), recompute=lambda _head: recomputed)
    assert result["verdict"] == verdict
    assert (result["finding_id"] is None) == (verdict == "current")


def test_freshness_recompute_failure_is_unknown_and_empty_instances_are_unlinked() -> None:
    result = evaluate_instance_freshness(_instance(), _Store({"design_hash": "dh"}), recompute=lambda _head: (_ for _ in ()).throw(RuntimeError("boom")))
    assert result["verdict"] == "unknown"
    assert "boom" in result["error"]
    assert compute_freshness({"instances": []}, _Store())["verdict"] == "unlinked"


def test_freshness_hash_rows_precede_unreadable_body_evidence() -> None:
    unreadable = _instance(
        body_evidence={
            "local_body_state": "unmodified",
            "baseline_fingerprint": None,
            "observed_fingerprint": _fingerprint(),
        }
    )
    changed = evaluate_instance_freshness(
        unreadable, _Store({"design_hash": "dh"}), recompute=lambda _head: "other"
    )
    assert changed["verdict"] == "generator_changed"

    unknown = evaluate_instance_freshness(
        unreadable, _Store({"design_hash": "dh"}), recompute=lambda _head: "gh"
    )
    assert unknown["verdict"] == "unknown"


def test_freshness_design_change_precedes_body_edits_and_other_errors() -> None:
    contradictory = _instance(
        body_evidence={
            "local_body_state": "unmodified",
            "baseline_fingerprint": _fingerprint(),
            "observed_fingerprint": _fingerprint(2),
        }
    )
    row_one = evaluate_instance_freshness(
        contradictory,
        _Store({"design_hash": "other"}),
        recompute=lambda _head: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert row_one["verdict"] == "design_changed"
    assert any(fact["kind"] == "body-evidence-diverged" for fact in row_one["facts"])

    row_three = evaluate_instance_freshness(
        _instance(),
        _Store({"design_hash": "other"}),
        recompute=lambda _head: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert row_three["verdict"] == "design_changed"


def test_freshness_null_design_hash_is_unknown_when_no_later_row_matches() -> None:
    result = evaluate_instance_freshness(
        _instance(design_hash=None),
        _Store({"design_hash": "dh"}),
        recompute=lambda _head: "gh",
    )
    assert result["verdict"] == "unknown"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("field", ["volume_mm3", "bbox_mm"])
def test_freshness_nonfinite_fingerprint_is_unreadable_not_a_match(field, value) -> None:
    observed = _fingerprint()
    if field == "volume_mm3":
        observed["volume_mm3"] = value
    else:
        observed["bbox_mm"] = [0, 0, value, 1, 1, 1]
    for baseline, seen in ((_fingerprint(), observed), (observed, observed)):
        result = evaluate_instance_freshness(
            _instance(
                body_evidence={
                    "local_body_state": "unmodified",
                    "baseline_fingerprint": baseline,
                    "observed_fingerprint": seen,
                }
            ),
            _Store({"design_hash": "dh"}),
            recompute=lambda _head: "gh",
        )
        assert result["fingerprints_match"] is None
        assert result["verdict"] == "unknown"


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("hidden_body", "hidden bodies are excluded by policy"),
        # Declare Body... -> exclude: the user's own choice, recorded as info by
        # the add-in; an older add-in may still state it as degraded.
        ("excluded_body", "excluded by the user"),
    ],
)
def test_a_degraded_hidden_or_excluded_body_stays_in_scope_without_becoming_a_finding(
    kind: str, reason: str
) -> None:
    skipped = {
        "kind": kind,
        "object_id": "body-1",
        "reason": reason,
        "severity": "degraded",
    }
    manifest = {"scope": {"skipped": [skipped]}}

    assert _scope_findings(manifest) == []
    assert manifest["scope"]["skipped"] == [skipped]


def test_a_degraded_non_hidden_skip_remains_a_blocking_finding() -> None:
    manifest = {
        "scope": {
            "skipped": [{
                "kind": "unsupported_body",
                "object_id": "unsupported-1",
                "reason": "the body cannot be exported",
                "severity": "degraded",
            }]
        }
    }

    findings = _scope_findings(manifest)

    assert len(findings) == 1
    assert findings[0]["kind"] == "scope-degradation"
    assert findings[0]["blocking"] is True


def test_a_stale_linked_body_is_a_note_that_says_what_and_how() -> None:
    manifest = {
        "scope": {
            "included": [
                {"object_id": "body-1", "name": "horn", "external_reference": "none", "severity": "info"},
                {"object_id": "body-2", "name": "baffle", "external_reference": "resolved-stale",
                 "severity": "degraded"},
            ],
            "skipped": [],
        }
    }

    findings = _stale_link_findings(manifest)

    assert _scope_findings(manifest) == []
    assert len(findings) == 1
    [finding] = findings
    assert finding["kind"] == "stale-linked-body"
    assert finding["blocking"] is False
    assert finding["evidence_path"] == "$.scope.included[1]"
    assert finding["reason"].startswith("baffle comes from a linked component that is out of date in Fusion")
    assert "update the out-of-date link in Fusion and send the model again" in finding["reason"]


def test_consistency_contradiction_is_corruption() -> None:
    row = {"design_id": "other", "sequence": 1, "design_hash": "dh", "geometry_hash": "gh", "bundle_id": "b"}
    with pytest.raises(IngestRefusal) as caught:
        validate_registry_echoes({"instances": [_instance()]}, _Store(export=row))
    assert caught.value.corruption is True


def test_instance_inventory_keeps_body_transform_source_and_channel_addresses_distinct() -> None:
    manifest = {
        "coordinate_system": {"solver_anchor_instance_id": "instance-b"},
        "scope": {
            "included": [
                {"object_id": "body-b", "wglink_instance_id": "instance-b"},
                {"object_id": "body-a", "wglink_instance_id": "instance-a"},
            ]
        },
        "instances": [
            {"instance_id": "instance-b", "design_id": "wgd_shared", "assembly_from_link": [[2]]},
            {"instance_id": "instance-a", "design_id": "wgd_shared", "assembly_from_link": [[1]]},
        ],
        "sources": [
            {"id": "source-b", "instance_id": "instance-b", "default_drive_channel_id": "drive-b"},
            {"id": "source-a", "instance_id": "instance-a", "default_drive_channel_id": "drive-a"},
        ],
    }

    inventory = instance_identity_inventory(
        manifest, selected_instance_id="instance-b"
    )

    assert inventory == {
        "schema_version": 1,
        "selected_instance_id": "instance-b",
        "solver_anchor_instance_id": "instance-b",
        "instances": [
            {
                "instance_id": "instance-a",
                "design_id": "wgd_shared",
                "body_object_ids": ["body-a"],
                "assembly_from_link": [[1]],
                "source_ids": ["source-a"],
                "default_drive_channel_ids": ["drive-a"],
            },
            {
                "instance_id": "instance-b",
                "design_id": "wgd_shared",
                "body_object_ids": ["body-b"],
                "assembly_from_link": [[2]],
                "source_ids": ["source-b"],
                "default_drive_channel_ids": ["drive-b"],
            },
        ],
    }


def test_ingest_refuses_repeated_design_without_exact_anchor_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = {
        "coordinate_system": {"solver_anchor_instance_id": "instance-a"},
        "instances": [
            {"instance_id": "instance-a", "design_id": "wgd_shared"},
            {"instance_id": "instance-b", "design_id": "wgd_shared"},
        ],
    }
    monkeypatch.setattr(
        "server.cadlink.intake.ingest.read_wgreturn",
        lambda _path, **_kwargs: SimpleNamespace(manifest=manifest),
    )
    store = CadLinkStore(tmp_path / "cadlink.db")

    with pytest.raises(IngestRefusal, match="choose the linked instance"):
        ingest_bundle(
            tmp_path,
            {},
            [],
            store,
            tmp_path,
            expected_design_id="wgd_shared",
        )
    with pytest.raises(IngestRefusal, match="not the model’s solve anchor.*Choose the anchor instance"):
        ingest_bundle(
            tmp_path,
            {},
            [],
            store,
            tmp_path,
            expected_design_id="wgd_shared",
            expected_instance_id="instance-b",
        )


def test_ingest_store_round_trip(tmp_path: Path) -> None:
    store = CadLinkStore(tmp_path / "cadlink.db")
    row = store.allocate_ingest(manifest_sha256="sha256:m", artifact_sha256="sha256:a", record_builder=lambda ingest_id, created: json.dumps({"ingest_id": ingest_id, "created_at": created}))
    assert row["ingest_id"].startswith("wgi_")
    assert store.get_ingest(row["ingest_id"]) == row


def _built_for_source(source_id: str) -> dict:
    """What the isolated mesh child returns for a one-source return."""

    symmetry = {
        "cut_planes": [],
        "planes": {axis: {"accepted": False} for axis in ("x0", "y0", "z0")},
    }
    return {
        "msh_text": "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n",
        "transformed_geometry_hash": "sha256:" + "3" * 64,
        "normalisation": {"matrix": np.eye(4)},
        "role_resolution": {source_id: {"surfaces": [1]}},
        "role_findings": [],
        "symmetry": symmetry,
        "healing": {"performed": False, "mode": "none"},
        "polar_grid_derivation": polar_grid_from_symmetry(symmetry),
        "sizing_estimate": {"triangles": 1},
        "tag_allocation": {
            "tag_namespace": "wg-import-v1",
            "tag_map": {
                "1": {"source_id": None, "instance_id": None, "role": "rigid"},
                "101": {"source_id": source_id, "instance_id": "instance-1", "role": "HF"},
            },
            "source_tags": {source_id: 101},
        },
        "stats": {"triangle_count": 1},
        "metadata": {},
        "integrity": {"valid": True},
        "viewport_mesh": {"available": False, "reason": "not needed for contract test"},
    }


@pytest.fixture
def bundle_publication_ingest(monkeypatch, tmp_path: Path):
    manifest = wgreturn_manifest(b"STEP")
    source_id = manifest["sources"][0]["id"]
    bundle = write_bundle(tmp_path / "returns", manifest, step=b"STEP")
    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated",
                        lambda *_args, **_kwargs: _built_for_source(source_id))
    store = CadLinkStore(tmp_path / "cadlink.db")
    data_dir = tmp_path / "data"
    try:
        yield partial(
            ingest_bundle, bundle,
            {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8}},
            [], store, data_dir, expected_design_id=manifest["instances"][0]["design_id"],
        ), store, data_dir
    finally:
        store.close()


def test_refused_record_validation_leaves_no_ingest_or_retained_bundle(
    bundle_publication_ingest,
) -> None:
    prepare, store, data_dir = bundle_publication_ingest
    validated = []

    def refuse(record):
        validated.append(record["ingest_id"])
        assert not Path(record["bundle_store_path"]).exists()
        assert store.get_ingest(record["ingest_id"]) is None
        raise IngestRefusal("record validation", "reconstructed interpretation differs")

    with pytest.raises(IngestRefusal, match="reconstructed interpretation differs"):
        prepare(validate_record=refuse)

    assert len(validated) == 1
    assert store.ingest_records() == []
    # The staged copy must also be removed when validation refuses publication.
    assert list((data_dir / "imports" / "bundles").iterdir()) == []


def test_default_ingest_publishes_bundle_once_and_cache_hit_preserves_it(
    bundle_publication_ingest, monkeypatch,
) -> None:
    from server.cadlink.intake import ingest

    prepare, store, data_dir = bundle_publication_ingest
    publish = ingest._publish_staged_bundle
    publications = []

    def counted_publish(destination, staged, **kwargs):
        if staged is not None:
            publications.append(destination)
        publish(destination, staged, **kwargs)

    monkeypatch.setattr(ingest, "_publish_staged_bundle", counted_publish)
    first = prepare()
    retained = Path(first["bundle_store_path"])
    assert publications == [retained]
    assert first["mesh_cache_hit"] is False
    snapshot = ingest.read_snapshot(retained, retained=True)
    assert snapshot.manifest_sha256 == first["manifest_sha256"]
    # This return is unsigned, so WG cannot tell whether it is out of date. The
    # user must be able to read that: the reader's words reach the record.
    (degradation,) = snapshot.degradations
    original_bytes = {p.relative_to(retained): p.read_bytes() for p in retained.rglob("*") if p.is_file()}
    original_stat = retained.stat()

    monkeypatch.setattr(ingest, "build_imported_mesh_isolated",
                        lambda *_args, **_kwargs: pytest.fail("cache hit must reuse the mesh"))
    second = prepare()

    assert second["mesh_cache_hit"] is True
    assert second["ingest_id"] != first["ingest_id"]
    assert second["bundle_store_path"] == str(retained)
    assert publications == [retained]
    assert retained.stat().st_ino == original_stat.st_ino
    assert {p.relative_to(retained): p.read_bytes() for p in retained.rglob("*") if p.is_file()} == original_bytes
    assert list((data_dir / "imports" / "bundles").iterdir()) == [retained]
    assert len(store.ingest_records()) == 2
    for record in (first, second):
        (finding,) = [item for item in record["findings"] if item["kind"] == "stale-detection-unavailable"]
        assert finding["blocking"] is False
        assert finding["reason"] == degradation


def test_ingest_retains_declared_fem_region_evidence(monkeypatch, tmp_path: Path) -> None:
    from server.tests.test_fem_regions_gate import _fem_bundle

    monkeypatch.setenv("WG2_FEM_REGIONS", "1")
    bundle = _fem_bundle(tmp_path / "returns")
    path = bundle / "wgreturn.json"
    manifest = json.loads(path.read_text())
    face = {"area_mm2": 100.0, "centroid_mm": [0.0, 0.0, 0.0],
            "normal": [0.0, 0.0, 1.0], "bbox_mm": [[0.0, 0.0, 0.0], [10.0, 10.0, 0.0]]}
    manifest["scope"]["fem_regions"][0]["surface_groups"] = [
        {"group_id": "port", "name": "Port", "kind": "interface", "mesh_size_mm": 4.0, "faces": [face]},
        {"group_id": "walls", "name": "Walls", "kind": "rigid", "mesh_size_mm": 8.0, "faces": [face, face]},
    ]
    path.write_text(json.dumps(manifest))
    source_id = manifest["sources"][0]["id"]
    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated",
                        lambda *_args, **_kwargs: _built_for_source(source_id))
    monkeypatch.setattr("server.cadlink.intake.ingest.build_fem_region_mesh_isolated",
                        lambda *_args, **_kwargs: {
                            "msh_text": "$MeshFormat\n4.1 0 8\n$EndMeshFormat\n",
                            "stats": {"tetrahedra": 1, "nodes": 4, "surface_groups": {}},
                            "physical_names": {},
                        })
    # This contract fixture has placeholder STEP/mesh bytes. Real coupled
    # closure and artifact verification are covered in test_fem_coupling.
    monkeypatch.setattr("server.cadlink.intake.ingest._mesh_coupled_regions",
                        lambda *_args, **_kwargs: (None, {}))
    store = CadLinkStore(tmp_path / "cadlink.db")
    try:
        record = ingest_bundle(bundle, {
            "rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8},
        }, [], store, tmp_path / "data", expected_design_id=manifest["instances"][0]["design_id"])
        expected = [{
            "region_id": "rear-chamber", "name": "Rear chamber",
            "file": "fem-regions/rear-chamber.step",
            "sha256": manifest["files"]["fem-regions/rear-chamber.step"]["sha256"],
            "surface_groups": [
                {"group_id": "port", "name": "Port", "kind": "interface", "face_count": 1},
                {"group_id": "walls", "name": "Walls", "kind": "rigid", "face_count": 2},
            ],
        }]
        assert record["evidence"]["fem_regions"] == expected
        stored = json.loads(store.get_ingest(record["ingest_id"])["record_json"])
        assert stored["evidence"]["fem_regions"] == expected
    finally:
        store.close()


def test_a_real_source_identity_bundle_survives_into_the_ingest_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The real reader and the real ingest orchestration; only the mesh child is replaced."""

    source_id = "cad-authored-source-17"
    manifest = wgreturn_manifest(b"STEP")
    manifest["required_features"].append("source-identity-v1")
    manifest["sources"][0]["id"] = source_id
    bundle = write_bundle(tmp_path / "returns", manifest, step=b"STEP")
    meshed: list[object] = []

    def build(*args, **kwargs):
        meshed.append(args)
        return _built_for_source(source_id)

    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated", build)
    store = CadLinkStore(tmp_path / "cadlink.db")

    record = ingest_bundle(
        bundle,
        {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8}},
        [],
        store,
        tmp_path / "data",
        expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M",
    )

    assert len(meshed) == 1
    assert [source["id"] for source in record["sources"]] == [source_id]
    stored = json.loads(store.get_ingest(record["ingest_id"])["record_json"])
    assert [source["id"] for source in stored["sources"]] == [source_id]


@pytest.mark.parametrize("declared", [True, False])
def test_an_untrimmed_source_id_is_refused_at_stage_1_only_when_identity_is_declared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, declared: bool
) -> None:
    source_id = " cad-authored-source-17"
    manifest = wgreturn_manifest(b"STEP")
    if declared:
        manifest["required_features"].append("source-identity-v1")
    manifest["sources"][0]["id"] = source_id
    bundle = write_bundle(tmp_path / "returns", manifest, step=b"STEP")
    meshed: list[object] = []

    def build(*args, **kwargs):
        meshed.append(args)
        return _built_for_source(source_id)

    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated", build)
    store = CadLinkStore(tmp_path / "cadlink.db")

    def ingest() -> dict:
        return ingest_bundle(
            bundle,
            {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8}},
            [],
            store,
            tmp_path / "data",
            expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M",
        )

    if declared:
        with pytest.raises(IngestRefusal) as caught:
            ingest()
        assert caught.value.stage == "stage 1 bundle validation"
        assert "source-identity-v1 source identity must be trimmed" in str(caught.value)
        assert meshed == []
    else:
        # Without the feature the id keeps its legacy acceptance, end to end.
        record = ingest()
        assert len(meshed) == 1
        assert [source["id"] for source in record["sources"]] == [source_id]


# WGLink's longest source role and the instance id it mints (a UUID).
_LONGEST_WGLINK_ROLE = "PASSIVE_CARDIOID"
_WGLINK_INSTANCE_ID = "3f2c9a4e-8b1d-4c6f-9e2a-7d5b1c0e8f43"


def test_the_source_identity_byte_limit_fits_the_worst_case_physical_name() -> None:
    """The arithmetic behind SOURCE_IDENTITY_MAX_BYTES, checked against the real formatter."""

    from server.cadlink.limits import MAX_WGRETURN_JSON_BYTES
    from server.cadlink.wgreturn import GMSH_PHYSICAL_NAME_MAX_BYTES, SOURCE_IDENTITY_MAX_BYTES
    from server.mesh.imported import FIRST_SOURCE_TAG, _physical_name

    assert len(_WGLINK_INSTANCE_ID) == 36
    minimal_source = {
        "id": "a", "role": "HF", "required": True, "default_drive_channel_id": "d",
        "patch_policy": "single-connected", "expected_connected_components": 1,
        "selectors": {"advanced_face_indices": [0]},
        "observed": {"face_count": 1, "total_area_mm2": 1, "per_face_area_mm2": [1], "bodies": []},
    }
    # A fifth tag digit needs more sources than a manifest can hold.
    fifth_digit_sources = 10_000 - FIRST_SOURCE_TAG
    assert fifth_digit_sources * len(json.dumps(minimal_source, separators=(",", ":"))) > MAX_WGRETURN_JSON_BYTES

    def name_bytes(identity: str) -> int:
        return len(_physical_name(9_999, identity, _WGLINK_INSTANCE_ID, _LONGEST_WGLINK_ROLE).encode("utf-8"))

    assert name_bytes("x" * SOURCE_IDENTITY_MAX_BYTES) <= GMSH_PHYSICAL_NAME_MAX_BYTES
    assert name_bytes("x" * (SOURCE_IDENTITY_MAX_BYTES + 1)) > GMSH_PHYSICAL_NAME_MAX_BYTES


def test_a_max_length_source_identity_meshes_for_real_with_its_physical_name_intact(
    tmp_path: Path,
) -> None:
    """No stub: gmsh writes the name, and ingestion checks it is all there."""

    gmsh = pytest.importorskip("gmsh")
    from hornlab_mesher.cad import write_step
    from hornlab_mesher.geometry import PointGridHornGeometry
    from hornlab_mesher.step_import import advanced_face_order, gmsh_surface_tags
    from server.cadlink.wgreturn import SOURCE_IDENTITY_MAX_BYTES

    n_phi, n_length = 16, 6
    inner = np.empty((n_phi, n_length + 1, 3), dtype=float)
    for phi_index in range(n_phi):
        phi = math.tau * phi_index / n_phi
        for length_index in range(n_length + 1):
            fraction = length_index / n_length
            radius = 10.0 + 20.0 * fraction
            inner[phi_index, length_index] = (radius * math.cos(phi), radius * math.sin(phi), 60.0 * fraction)
    outer = inner.copy()
    radial = np.linalg.norm(outer[:, :, :2], axis=2)
    outer[:, :, 0] *= (radial + 4.0) / radial
    outer[:, :, 1] *= (radial + 4.0) / radial
    geometry = PointGridHornGeometry(inner_points=inner, outer_points=outer, wall_thickness_mm=4.0)

    bundle = tmp_path / "workspace" / "wgreturn" / "identity.wgreturn"
    bundle.mkdir(parents=True)
    step_path, info = _run_in_gmsh_session(write_step, geometry, bundle / "assembly.step", open_throat=False)
    step = step_path.read_bytes()

    def plane_face() -> tuple[int, float]:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.clear()
        gmsh.model.occ.importShapes(str(step_path), highestDimOnly=True)
        gmsh.model.occ.synchronize()
        surfaces = gmsh_surface_tags()
        faces = advanced_face_order(step_path)
        surface = next(tag for tag in surfaces if str(gmsh.model.getType(2, tag)).casefold() == "plane")
        area = float(gmsh.model.occ.getMass(2, surface))
        gmsh.clear()
        return faces[surfaces.index(surface)], area

    face_id, area = _run_in_gmsh_session(plane_face)
    source_id = "s" * SOURCE_IDENTITY_MAX_BYTES
    manifest = wgreturn_manifest(step)
    manifest["required_features"].append("source-identity-v1")
    manifest["assembly"]["bbox_mm"] = [list(info.bounding_box_mm[0]), list(info.bounding_box_mm[1])]
    manifest["coordinate_system"]["solver_anchor_instance_id"] = _WGLINK_INSTANCE_ID
    manifest["scope"]["included"][0]["wglink_instance_id"] = _WGLINK_INSTANCE_ID
    manifest["scope"]["skipped"] = []
    instance = manifest["instances"][0]
    instance["instance_id"] = _WGLINK_INSTANCE_ID
    # The tiny horn's throat: a 20 mm disc in the z=0 plane, axis +z, in the link frame.
    instance["source_contract"] = {
        "role": "HF", "throat_z_mm": 0,
        "throat_plane_link": {"origin_mm": [0, 0, 0], "normal": [0, 0, 1]},
        "axis_link": {"origin_mm": [0, 0, 0], "direction": [0, 0, 1]},
        "throat_diameter_mm": 20.0, "expected_disc_area_mm2": math.pi * 100.0,
    }
    manifest["sources"] = [{
        "id": source_id,
        "role": _LONGEST_WGLINK_ROLE,
        "instance_id": _WGLINK_INSTANCE_ID,
        "required": True,
        "default_drive_channel_id": "drive-passive-cardioid",
        "patch_policy": "single-connected",
        "expected_connected_components": 1,
        "selectors": {"advanced_face_indices": [face_id]},
        "observed": {"face_count": 1, "total_area_mm2": area, "per_face_area_mm2": [area], "bodies": ["speaker"]},
        "suggested_resolution_mm": 8,
    }]
    (bundle / "wgreturn.json").write_text(json.dumps(manifest), encoding="utf-8")
    data_dir = tmp_path / "data"

    record = _run_in_gmsh_session(
        ingest_bundle,
        bundle,
        {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8}},
        [],
        CadLinkStore(data_dir / "cadlink.db"),
        data_dir,
        expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M",
        expected_instance_id=_WGLINK_INSTANCE_ID,
    )

    expected = (
        f"wg-import-v1|tag=101|source_id={source_id}|"
        f"instance_id={_WGLINK_INSTANCE_ID}|role={_LONGEST_WGLINK_ROLE}"
    )
    assert len(expected.encode("utf-8")) <= 128
    assert f'"{expected}"' in Path(record["mesh_store_path"]).read_text(encoding="utf-8")
    assert int(record["mesh"]["stats"]["tag_counts"]["101"]) > 0


def test_endpoint_validates_workspace_and_returns_pipeline_record(monkeypatch, tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    workspace = tmp_path / "workspace"
    bundle = workspace / "wgreturn" / "speaker.wgreturn"
    bundle.mkdir(parents=True)
    app.state.cad_workspace.select(workspace)
    expected = {"ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C", "report_sha256": "sha256:test", "findings": []}
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "server.cadlink.api.ingest_bundle",
        lambda *_args, **kwargs: captured.update(kwargs) or expected,
    )
    payload = CadReturnIngestRequest.model_validate({"bundlePath": "wgreturn/speaker.wgreturn", "mesh": {"rigidSizeMm": 20, "transitionMm": 40, "sourceSizeMm": {"source-hf": 4}}, "skippedSourceIds": [], "areaDriftOverrides": ["source-lf", "source-hf"], "expectedDesignId": "wgd_speaker", "expectedInstanceId": "instance-a"})
    response = asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    # With the model the record is filed under ('' for none): a Solve names it.
    assert response == {**expected, "model_id": ""}
    assert captured["expected_design_id"] == "wgd_speaker"
    assert captured["expected_instance_id"] == "instance-a"
    # Exactly these options, because all of them are part of the mesh cache key.
    default_options = {"area_drift_overrides": ["source-hf", "source-lf"], "symmetry_mode": "auto"}
    assert captured["prep_options"] == default_options
    payload = CadReturnIngestRequest.model_validate({
        **payload.model_dump(by_alias=True), "surfaceDeviationMm": 0.2, "meshLimitOverride": True,
    })
    asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    assert captured["prep_options"] == {
        **default_options, "surface_deviation_mm": 0.2, "mesh_limit_override": True,
    }
    # The options that exist only for scripts/measure_imported_mesh_deviation.py
    # would mesh this return by another rule, and cache that mesh for it.
    request = {"bundlePath": "wgreturn/speaker.wgreturn", "mesh": {"rigidSizeMm": 20, "transitionMm": 40, "sourceSizeMm": {}}}
    CadReturnIngestRequest.model_validate(request)
    for extra in (
        "unexpected", "sizingRule", "sizing_rule", "sagittaGridSamples", "sagitta_grid_samples",
        "measureDeviation", "measure_deviation",
    ):
        with pytest.raises(ValidationError, match="extra_forbidden"):
            CadReturnIngestRequest.model_validate({**request, extra: True})


def _import_cache_keys() -> dict[str, str]:
    """The keys of one fixed return: its solve mesh, that mesh's index, its display mesh."""

    manifest = wgreturn_manifest(b"STEP")
    bundle = SimpleNamespace(artifact_sha256="sha256:" + "1" * 64, manifest_sha256="sha256:" + "2" * 64)
    sizes = {"rigid_size_mm": 20.0, "transition_mm": 30.0, "source_size_mm": {"source-hf": 4.0}}
    options = {"symmetry_mode": "auto"}
    return {
        "solve": _cache_key(bundle, manifest, sizes, [], options, "sha256:" + "3" * 64),
        "solve-lookup": _cache_lookup_key(bundle, manifest, sizes, [], options),
        "viewport": _viewport_cache_lookup_key(bundle, manifest, [], options),
    }


def _keys_moved_by(monkeypatch, contract: str) -> set[str]:
    from server.cadlink.intake import ingest

    before = _import_cache_keys()
    assert _import_cache_keys() == before
    monkeypatch.setattr(ingest, contract, "a-later-contract")
    after = _import_cache_keys()
    return {name for name in before if after[name] != before[name]}


def test_the_sizing_change_does_not_re_mesh_existing_projects(monkeypatch) -> None:
    """A sizing-rule change that leaves the cache key alone, deliberately.

    Bumping ``IMPORT_MESH_PIPELINE_CONTRACT`` would invalidate every cached mesh
    and silently re-mesh every existing CAD project on its next ingest, moving
    acoustics whose owners did not ask for a new mesh. the maintainer chose to leave
    them alone (2026-08-27): the sagitta rule governs from the next ingest of
    changed inputs onward.

    That is only safe because the two rules stay distinguishable per mesh rather
    than behind one shared version string -- a segments mesh records
    ``curvature_segments`` in ``occ_tessellation`` and a sagitta mesh records
    ``surface_deviation_mm``. If a future change makes the rules
    indistinguishable in the artifact, this decision has to be revisited and the
    contract bumped, so both halves are pinned here together.
    """

    assert IMPORT_MESH_PIPELINE_CONTRACT == "wg-import-solve-v5"

    sizes = {"rigid_size_mm": 20.0, "source_size_mm": {"source-hf": 4.0}}
    sagitta = imported_tessellation_settings(sizes)
    assert "surface_deviation_mm" in sagitta
    assert "curvature_segments" not in sagitta

    # The key is a pure function of its inputs, so an unchanged project keeps
    # resolving to the mesh it already has, until the contract is bumped.
    assert _keys_moved_by(monkeypatch, "IMPORT_MESH_PIPELINE_CONTRACT") == {"solve", "solve-lookup"}


def test_viewport_sizing_change_invalidates_cached_display_meshes(monkeypatch) -> None:
    assert IMPORT_VIEWPORT_PIPELINE_CONTRACT == "wg-import-viewport-v2"
    assert _keys_moved_by(monkeypatch, "IMPORT_VIEWPORT_PIPELINE_CONTRACT") == {"viewport"}


def test_a_meshing_semantics_change_rekeys_the_display_tessellation(monkeypatch) -> None:
    """The display mesh is cut from the solve's normalised model, so it is keyed alike.

    ``linked_return_frame`` moved offset linked returns onto y = 0. The solve
    mesh key followed it; the display key did not, so a return ingested before
    that change was drawn from its old, unmoved tessellation.
    """

    from server.cadlink.intake import ingest

    manifest = wgreturn_manifest(b"STEP")
    bundle = SimpleNamespace(artifact_sha256="sha256:" + "1" * 64, manifest_sha256="sha256:" + "2" * 64)
    options = {"symmetry_mode": "auto"}
    before = _viewport_cache_lookup_key(bundle, manifest, [], options)
    real = ingest.meshing_semantics
    monkeypatch.setattr(
        ingest, "meshing_semantics", lambda: {**real(), "linked_return_frame": "a-later-frame-rule"}
    )
    assert _viewport_cache_lookup_key(bundle, manifest, [], options) != before
    framed = _viewport_cache_lookup_key(bundle, manifest, [], options)
    # The solve's surface sizing does not tessellate the display mesh.
    monkeypatch.setattr(
        ingest,
        "meshing_semantics",
        lambda: {**real(), "linked_return_frame": "a-later-frame-rule", "surface_deviation_mm": 0.123},
    )
    assert _viewport_cache_lookup_key(bundle, manifest, [], options) == framed


def test_a_sealed_record_with_another_models_display_mesh_is_rebuilt_on_read() -> None:
    """A record sealed before the in-line geometry check can name a foreign display mesh."""

    geometry_hash = "sha256:" + "3" * 64
    viewport = {
        "available": True,
        "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
        "store_path": "/nonexistent/viewport.msh",
        "cache_key": "4" * 64,
        "content_sha256": mesh_text_sha256("old visual"),
        "transformed_geometry_hash": geometry_hash,
    }
    record = {
        "ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C",
        "manifest_sha256": "sha256:" + "1" * 64,
        "artifact_sha256": "sha256:" + "2" * 64,
        "transformed_geometry_hash": geometry_hash,
        "viewport_mesh": viewport,
    }
    assert current_viewport_record(record) is record
    moved = {**record, "transformed_geometry_hash": "sha256:" + "5" * 64}
    served = current_viewport_record(moved)
    assert served["viewport_mesh"]["available"] is False
    assert served["viewport_mesh"]["pending"] is True
    assert deferred_viewport_lookup_key(served) is not None


@pytest.fixture
def stub_display_ingest(monkeypatch, tmp_path: Path):
    """``ingest_bundle`` with the solve and display children stubbed.

    ``geometry["hash"]`` is the normalised model the next solve build reports;
    ``geometry["inline_fails"]`` makes the in-line tessellation fail. ``calls``
    records every child the ingest started.
    """

    from server.cadlink.intake import ingest

    manifest = wgreturn_manifest(b"STEP")
    source_id = manifest["sources"][0]["id"]
    bundle = write_bundle(tmp_path / "returns", manifest, step=b"STEP")
    geometry: dict[str, object] = {"hash": "sha256:" + "3" * 64, "inline_fails": False}
    calls: list[str] = []

    def tessellation(geometry_hash: str) -> dict:
        return {
            "msh_text": f"$MeshFormat\n2.2 0 8\n$EndMeshFormat\n$Comment {geometry_hash}\n",
            "stats": {"domain": "full"},
            "metadata": {},
        }

    def build(*_args, include_viewport_mesh=True, **_kwargs):
        calls.append("solve" + (" + display" if include_viewport_mesh else ""))
        built = {
            **_built_for_source(source_id),
            "transformed_geometry_hash": geometry["hash"],
            "viewport_recipe": {"normalisation_matrix": np.eye(4).tolist()},
        }
        built.pop("viewport_mesh")
        if include_viewport_mesh and geometry["inline_fails"]:
            built["viewport_mesh"] = {"available": False, "reason": "ImportedMeshError: no display"}
        elif include_viewport_mesh:
            display = tessellation(str(geometry["hash"]))
            built["viewport_msh_text"] = display["msh_text"]
            built["viewport_mesh"] = {"available": True, "stats": display["stats"], "metadata": {}}
        return built

    def replay(*_args, expected_geometry_hash, **_kwargs):
        calls.append("display from recipe")
        return tessellation(expected_geometry_hash)

    monkeypatch.setattr(ingest, "build_imported_mesh_isolated", build)
    monkeypatch.setattr(ingest, "build_imported_viewport_mesh_isolated", replay)
    store = CadLinkStore(tmp_path / "cadlink.db")
    data_dir = tmp_path / "data"

    def prepare(rigid_size_mm: float, *, defer_viewport: bool = False) -> dict:
        return ingest_bundle(
            bundle,
            {"rigid_size_mm": rigid_size_mm, "transition_mm": 30, "source_size_mm": {source_id: 8}},
            [], store, data_dir, expected_design_id=manifest["instances"][0]["design_id"],
            defer_viewport=defer_viewport,
        )

    try:
        yield SimpleNamespace(prepare=prepare, geometry=geometry, calls=calls, data_dir=data_dir)
    finally:
        store.close()


def test_a_cached_display_mesh_of_other_geometry_is_rebuilt_not_served(stub_display_ingest) -> None:
    """In line as when deferred: a display mesh is served only for the solve's geometry.

    The display lookup key does not name the acoustic sizes, so a resized
    return finds the tessellation it had before -- right while the normalised
    model is the same, wrong once it moved. The second build below normalises
    to other geometry; its record must not carry the first build's display mesh.
    """

    stub = stub_display_ingest
    old_hash, new_hash = stub.geometry["hash"], "sha256:" + "4" * 64
    first = stub.prepare(20)
    stub.geometry["hash"] = new_hash
    second = stub.prepare(18)

    assert first["viewport_mesh"]["transformed_geometry_hash"] == old_hash
    assert second["transformed_geometry_hash"] == new_hash
    viewport = second["viewport_mesh"]
    assert viewport["available"] is True
    assert viewport["cache_hit"] is False
    assert viewport["transformed_geometry_hash"] == new_hash
    assert viewport["content_sha256"] != first["viewport_mesh"]["content_sha256"]
    assert new_hash in Path(viewport["store_path"]).read_text(encoding="utf-8")
    # The stale tessellation looked usable before the solve mesh existed, so
    # the solve was built alone and the display mesh made from its recipe.
    assert stub.calls == ["solve + display", "solve", "display from recipe"]


def test_two_sizings_with_two_models_keep_their_own_display_meshes(stub_display_ingest) -> None:
    """Switching between them is a cache hit each way, never a rebuild."""

    stub = stub_display_ingest
    first = stub.prepare(20)
    stub.geometry["hash"] = "sha256:" + "4" * 64
    second = stub.prepare(18)
    stub.geometry["hash"] = "sha256:" + "3" * 64
    stub.calls.clear()
    again = stub.prepare(20)
    stub.geometry["hash"] = "sha256:" + "4" * 64
    other_again = stub.prepare(18)

    assert again["viewport_mesh"]["cache_hit"] is True
    assert again["viewport_mesh"]["content_sha256"] == first["viewport_mesh"]["content_sha256"]
    assert other_again["viewport_mesh"]["cache_hit"] is True
    assert other_again["viewport_mesh"]["content_sha256"] == second["viewport_mesh"]["content_sha256"]
    assert "display from recipe" not in stub.calls


def test_a_deferred_ingest_never_adopts_another_models_display_mesh(stub_display_ingest) -> None:
    stub = stub_display_ingest
    stub.prepare(20)
    new_hash = "sha256:" + "4" * 64
    stub.geometry["hash"] = new_hash
    deferred = stub.prepare(18, defer_viewport=True)

    assert deferred["viewport_mesh"]["available"] is False
    assert deferred["viewport_mesh"]["pending"] is True
    # Deferred, nothing reads the display index before the solve mesh exists.
    assert stub.calls == ["solve + display", "solve"]
    assert resolve_deferred_viewport(deferred, stub.data_dir) is None
    built = build_deferred_viewport(deferred, stub.data_dir)
    assert built is not None
    assert built["transformed_geometry_hash"] == new_hash
    assert resolve_deferred_viewport(deferred, stub.data_dir)["content_sha256"] == built["content_sha256"]


def test_an_indexed_display_mesh_that_is_not_its_own_digest_is_rebuilt(stub_display_ingest) -> None:
    stub = stub_display_ingest
    first = stub.prepare(20)
    viewports = stub.data_dir / "imports" / "viewports"
    key = first["viewport_mesh"]["cache_key"]
    impostor = "f" * 64
    for suffix in (".msh", ".json"):
        (viewports / f"{impostor}{suffix}").write_bytes((viewports / f"{key}{suffix}").read_bytes())
    for index in (viewports / "index").glob("*.txt"):
        index.write_text(impostor + "\n", encoding="ascii")
    stub.calls.clear()
    second = stub.prepare(18)

    assert second["viewport_mesh"]["available"] is True
    assert second["viewport_mesh"]["cache_hit"] is False
    assert second["viewport_mesh"]["cache_key"] == key
    assert stub.calls == ["solve + display"]


def test_a_failed_in_line_display_mesh_is_not_tried_again(stub_display_ingest) -> None:
    stub = stub_display_ingest
    stub.geometry["inline_fails"] = True
    record = stub.prepare(20)

    assert record["viewport_mesh"] == {"available": False, "reason": "ImportedMeshError: no display"}
    assert stub.calls == ["solve + display"]


def test_surface_deviation_is_bounded_to_the_band_where_the_dial_has_authority() -> None:
    """Outside the band the label stops being true, so the band is the contract.

    Below the floor the triangle count runs away for fidelity the solver cannot
    use. Above the ceiling the request is coarser than the user's own rigid
    target, ``Mesh.MeshSizeMax`` sets the peak instead, and the mesh stops
    responding to the dial at all -- measured, peak deviation is identical at
    0.40 and 0.50 mm on the reference return.
    """

    base = {
        "bundlePath": "wgreturn/speaker.wgreturn",
        "mesh": {"rigidSizeMm": 20, "transitionMm": 40, "sourceSizeMm": {"source-hf": 4}},
    }
    for accepted in (IMPORTED_SURFACE_DEVIATION_MIN_MM, IMPORTED_SURFACE_DEVIATION_MM, IMPORTED_SURFACE_DEVIATION_MAX_MM):
        payload = CadReturnIngestRequest.model_validate({**base, "surfaceDeviationMm": accepted})
        assert payload.surface_deviation_mm == pytest.approx(accepted)

    for refused in (0.0, -0.1, IMPORTED_SURFACE_DEVIATION_MIN_MM / 2, IMPORTED_SURFACE_DEVIATION_MAX_MM * 2):
        with pytest.raises(ValidationError):
            CadReturnIngestRequest.model_validate({**base, "surfaceDeviationMm": refused})

    # Omitted must stay omitted rather than becoming an explicit default: it is
    # part of the mesh cache key.
    assert CadReturnIngestRequest.model_validate(base).surface_deviation_mm is None


@pytest.mark.parametrize(("suggested", "effective"), [(3.5, 3.5), (4, 6)])
def test_return_listing_reads_cheap_inventory_and_marks_bad_manifests(
    tmp_path: Path, suggested: float, effective: float,
) -> None:
    app = create_app(data_dir=tmp_path / "data")
    workspace = tmp_path / "workspace"
    good = workspace / "wgreturn" / "speaker.wgreturn"
    bad = workspace / "wgreturn" / "broken.wgreturn"
    good.mkdir(parents=True)
    bad.mkdir()
    (good / "wgreturn.json").write_text(
        json.dumps(
            {
                "document": {
                    "name": "Speaker v4",
                    "native_id": "fusion:doc-a",
                    "request_id": "request-a",
                },
                "return": {"id": "wgr_listing"},
                "instances": [{"instance_id": "instance-a", "design_id": "wgd_speaker"}],
                "sources": [
                    {
                        "id": "source-hf",
                        "role": " hf ",
                        "required": True,
                        "suggested_resolution_mm": suggested,
                        "default_drive_channel_id": "drive-hf",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (bad / "wgreturn.json").write_text("{not json", encoding="utf-8")
    os.utime(good, (200, 200))
    os.utime(bad, (100, 100))
    app.state.cad_workspace.select(workspace)

    result = asyncio.run(list_returns(SimpleNamespace(app=app)))

    assert [item["name"] for item in result["items"]] == [
        "speaker.wgreturn",
        "broken.wgreturn",
    ]
    assert result["items"][1]["readable"] is False
    assert result["items"][1]["reason"]
    assert result["items"][1]["documentNativeId"] is None
    assert result["items"][0] == {
        "name": "speaker.wgreturn",
        "bundlePath": "wgreturn/speaker.wgreturn",
        "meshSnapshot": None,
        "defaultMesh": {
            "rigid_size_mm": 25, "transition_mm": 100,
            "source_size_mm": {"source-hf": effective},
        },
        "modifiedAt": result["items"][0]["modifiedAt"],
        "readable": True,
        "documentName": "Speaker v4",
        "documentNativeId": "fusion:doc-a",
        "projectLineageId": None,
        "requestId": "request-a",
        "returnId": "wgr_listing",
        "sourceCount": 1,
        "instanceCount": 1,
        # A bundle written before the declaration existed is a full model, and
        # says so rather than saying nothing.
        "declaredCutPlanes": [],
        "designIds": ["wgd_speaker"],
        "solverAnchorInstanceId": None,
        "instances": [
            {
                "instanceId": "instance-a",
                "designId": "wgd_speaker",
                "occurrencePath": None,
                "bodyObjectIds": [],
                "bodyFingerprintHash": None,
                "transformHash": None,
                "sourceIds": [],
                "driveChannelIds": [],
            }
        ],
        "sources": [
            {
                "id": "source-hf",
                "role": "HF",
                "instanceId": None,
                "required": True,
                "suggestedResolutionMm": suggested,
                "defaultDriveChannelId": "drive-hf",
            }
        ],
    }


def test_return_inventory_parses_only_new_or_changed_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(data_dir=tmp_path / "data")
    workspace = tmp_path / "workspace"
    manifests: list[Path] = []
    for index in range(2):
        bundle = workspace / "wgreturn" / f"speaker-{index}.wgreturn"
        bundle.mkdir(parents=True)
        manifest = bundle / "wgreturn.json"
        manifest.write_text(
            json.dumps(
                {
                    "document": {"name": f"Speaker {index}"},
                    "instances": [
                        {"instance_id": f"instance-{index}", "design_id": "wgd_speaker"}
                    ],
                    "sources": [],
                }
            ),
            encoding="utf-8",
        )
        manifests.append(manifest)
    app.state.cad_workspace.select(workspace)


    original_parse = returns_folder.parse_return_manifest
    parsed: list[Path] = []

    def counted_parse(path: Path):
        parsed.append(path)
        return original_parse(path)

    monkeypatch.setattr(returns_folder, "parse_return_manifest", counted_parse)

    first = asyncio.run(list_returns(SimpleNamespace(app=app)))
    second = asyncio.run(list_returns(SimpleNamespace(app=app)))
    previous = manifests[1].stat().st_mtime_ns
    manifests[1].write_text(
        manifests[1].read_text(encoding="utf-8").replace("Speaker 1", "Speaker X"),
        encoding="utf-8",
    )
    os.utime(manifests[1], ns=(previous + 1_000_000, previous + 1_000_000))
    third = asyncio.run(list_returns(SimpleNamespace(app=app)))

    assert len(first["items"]) == len(second["items"]) == len(third["items"]) == 2
    assert parsed == [manifests[0].resolve(), manifests[1].resolve(), manifests[1].resolve()]


def test_ingest_refuses_a_return_from_another_active_project(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        "server.cadlink.intake.ingest.read_wgreturn",
        lambda _path, **_kwargs: SimpleNamespace(
            manifest={"instances": [{"design_id": "wgd_other"}]},
        ),
    )

    with pytest.raises(IngestRefusal, match="another CAD-linked project") as refused:
        ingest_bundle(
            tmp_path / "other.wgreturn",
            {},
            [],
            CadLinkStore(tmp_path / "cadlink.db"),
            tmp_path / "data",
            expected_design_id="wgd_current",
        )

    assert refused.value.stage == "stage 2 project gate"


def test_ingest_refuses_a_design_owned_return_when_no_design_is_named(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog,
) -> None:
    """The reported defect: bundle names design A, the open model is not A.

    An unlinked model sends no design id at all, and that used to skip the gate
    entirely -- so a return exported from design A was prepared into whatever
    was open. The bundle names its target; an unnamed one is a refusal.
    """

    monkeypatch.setattr(
        "server.cadlink.intake.ingest.read_wgreturn",
        lambda _path, **_kwargs: SimpleNamespace(
            manifest={"instances": [{"design_id": "wgd_tritonia"}]},
        ),
    )

    with pytest.raises(IngestRefusal) as refused:
        ingest_bundle(
            tmp_path / "tritonia.wgreturn",
            {},
            [],
            CadLinkStore(tmp_path / "cadlink.db"),
            tmp_path / "data",
            expected_design_id=None,
        )

    assert refused.value.stage == "stage 2 project gate"
    message = str(refused.value)
    # Actionable: it names the design the geometry belongs to, says that this
    # workspace does not have it, and says what to do next.
    assert "wgd_tritonia" not in message
    assert "wgd_tritonia" in caplog.text
    assert "not in this workspace" in message
    assert "CAD-linked designs" in message


def test_ingest_refusal_names_a_known_target_design_by_its_registry_filename(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    store = CadLinkStore(tmp_path / "cadlink.db")
    saved = store.save(
        requested=None,
        design_hash="sha256:" + hashlib.sha256(b"tritonia").hexdigest(),
        filename="260308Tritonia-M.cfg",
        snapshot_builder=lambda identity: f"DesignId={identity.design_id}",
        saved_at="2026-09-04T13:47:17Z",
    )
    design_id = saved["identity"].design_id
    monkeypatch.setattr(
        "server.cadlink.intake.ingest.read_wgreturn",
        lambda _path, **_kwargs: SimpleNamespace(
            manifest={"instances": [{"design_id": design_id}]},
        ),
    )

    with pytest.raises(IngestRefusal) as refused:
        ingest_bundle(
            tmp_path / "tritonia.wgreturn",
            {},
            [],
            store,
            tmp_path / "data",
            expected_design_id="wgd_something_else",
        )

    assert "260308Tritonia-M.cfg" in str(refused.value)
    assert "not in this workspace" not in str(refused.value)


def test_ingest_still_accepts_a_cad_authored_return_that_names_no_design(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Geometry authored in CAD has no design, so it has no other project.

    The gate must not close on this: it is the whole CAD-authored workflow,
    and closing it would be a different silent breakage.
    """

    reached: list[str] = []

    def refuse_at_the_next_stage(*_args, **_kwargs):
        reached.append("sizes")
        raise AssertionError("stage 2 was passed")

    monkeypatch.setattr(
        "server.cadlink.intake.ingest.read_wgreturn",
        lambda _path, **_kwargs: SimpleNamespace(
            manifest={
                "instances": [{"instance_id": "anchor", "design_id": None}],
                "coordinate_system": {"solver_anchor_instance_id": "anchor"},
                "sources": [],
            },
        ),
    )
    monkeypatch.setattr(
        "server.cadlink.intake.ingest.validate_imported_sizes", refuse_at_the_next_stage
    )

    with pytest.raises(AssertionError, match="stage 2 was passed"):
        ingest_bundle(
            tmp_path / "cad-authored.wgreturn",
            {},
            [],
            CadLinkStore(tmp_path / "cadlink.db"),
            tmp_path / "data",
            expected_design_id="wgd_whatever_is_open",
        )

    assert reached == ["sizes"]


def test_design_registry_routes_list_heads_and_open_the_exact_snapshot(
    tmp_path: Path,
) -> None:
    app = create_app(data_dir=tmp_path / "data")
    store = app.state.cadlink_store
    stored_hash = "sha256:" + hashlib.sha256(b"design").hexdigest()
    saved = store.save(
        requested=None,
        design_hash=stored_hash,
        filename="speaker.cfg",
        snapshot_builder=lambda identity: (
            f"CadLink = {{\nDesignId = {identity.design_id}\n}}\n"
        ),
        saved_at="2026-08-20T12:00:00Z",
    )
    design_id = saved["identity"].design_id

    listing = asyncio.run(list_designs(SimpleNamespace(app=app)))
    snapshot = asyncio.run(get_design(design_id, SimpleNamespace(app=app)))

    assert listing["items"] == [
        {
            "designId": design_id,
            "lineageId": saved["identity"].lineage_id,
            "editVersion": 1,
            "designHash": stored_hash,
            "filename": "speaker.cfg",
            "archiveStem": "speaker",
            "documentName": None,
            "branchedFromDesignId": None,
            "branchedFromEditVersion": None,
            "exportCount": 0,
            "lastExportedAt": None,
            "createdAt": "2026-08-20T12:00:00Z",
            "updatedAt": "2026-08-20T12:00:00Z",
        }
    ]
    assert snapshot == {
        "designId": design_id,
        "lineageId": saved["identity"].lineage_id,
        "editVersion": 1,
        "filename": "speaker.cfg",
        "updatedAt": "2026-08-20T12:00:00Z",
        "text": saved["text"],
    }


def test_design_registry_lists_one_project_using_its_newest_lineage_head(
    tmp_path: Path,
) -> None:
    store = CadLinkStore(tmp_path / "cadlink.db")
    app = SimpleNamespace(state=SimpleNamespace(cadlink_store=store))
    first = store.save(
        requested=None,
        design_hash="sha256:" + hashlib.sha256(b"first").hexdigest(),
        filename="first-name.cfg",
        snapshot_builder=lambda identity: f"DesignId={identity.design_id};first",
        saved_at="2026-08-20T10:00:00Z",
    )
    stale = SaveIdentity.model_validate(
        {
            "designId": first["identity"].design_id,
            "lineageId": first["identity"].lineage_id,
            "baseEditVersion": 1,
        }
    )
    store.save(
        requested=stale,
        design_hash="sha256:" + hashlib.sha256(b"updated").hexdigest(),
        filename="older-head-name.cfg",
        snapshot_builder=lambda identity: f"DesignId={identity.design_id};updated",
        saved_at="2026-08-21T10:00:00Z",
    )
    fork = store.save(
        requested=stale,
        design_hash="sha256:" + hashlib.sha256(b"fork").hexdigest(),
        filename="canonical-name.cfg",
        snapshot_builder=lambda identity: f"DesignId={identity.design_id};fork",
        saved_at="2026-08-22T10:00:00Z",
    )

    listing = asyncio.run(list_designs(SimpleNamespace(app=app)))

    assert len(listing["items"]) == 1
    assert listing["items"][0]["designId"] == fork["identity"].design_id
    assert listing["items"][0]["lineageId"] == first["identity"].lineage_id
    assert listing["items"][0]["filename"] == "canonical-name.cfg"
    assert listing["items"][0]["archiveStem"] == "canonical-name"


def test_return_listing_allows_an_omitted_source_resolution_suggestion(
    tmp_path: Path,
) -> None:
    app = create_app(data_dir=tmp_path / "data")
    workspace = tmp_path / "workspace"
    bundle = workspace / "wgreturn" / "speaker.wgreturn"
    bundle.mkdir(parents=True)
    (bundle / "wgreturn.json").write_text(
        json.dumps(
            {
                "document": {"name": "Speaker"},
                "instances": [{"instance_id": "instance-a"}],
                "sources": [
                    {
                        "id": "source-hf",
                        "role": "HF",
                        "required": True,
                        "default_drive_channel_id": "drive-hf",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    app.state.cad_workspace.select(workspace)

    result = asyncio.run(list_returns(SimpleNamespace(app=app)))

    assert result["items"][0]["readable"] is True
    assert result["items"][0]["sources"][0]["suggestedResolutionMm"] is None


@requires_symlinks
def test_return_listing_rejects_escaping_symlinks_and_plain_files_and_explains_bad_sizes(
    tmp_path: Path,
) -> None:
    app = create_app(data_dir=tmp_path / "data")
    workspace = tmp_path / "workspace"
    returns = workspace / "wgreturn"
    returns.mkdir(parents=True)
    outside = tmp_path / "outside.wgreturn"
    outside.mkdir()
    (returns / "escape.wgreturn").symlink_to(outside, target_is_directory=True)
    (returns / "plain.wgreturn").write_text("not a directory", encoding="utf-8")
    invalid = returns / "invalid-size.wgreturn"
    invalid.mkdir()
    (invalid / "wgreturn.json").write_text(
        json.dumps(
            {
                "document": {"name": "Invalid"},
                "instances": [],
                "sources": [
                    {
                        "id": "source-hf",
                        "role": "HF",
                        "required": True,
                        "suggested_resolution_mm": 0,
                        "default_drive_channel_id": "drive-hf",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    app.state.cad_workspace.select(workspace)

    result = asyncio.run(list_returns(SimpleNamespace(app=app)))

    assert [item["name"] for item in result["items"]] == ["invalid-size.wgreturn"]
    assert result["items"][0]["readable"] is False
    assert "positive" in result["items"][0]["reason"]


def test_return_listing_reports_an_unconfigured_wglink_folder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("WG2_CAD_COORDINATION", raising=False)
    app = create_app(data_dir=tmp_path / "data")
    result = asyncio.run(list_returns(SimpleNamespace(app=app)))
    # The coordination gate rides on the listing (server/cadlink/coordination.py).
    assert result == {"items": [], "cadFolderConfigured": False, "coordination": "off"}


def test_endpoint_error_mapping_and_workspace_guards(monkeypatch, tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    payload = CadReturnIngestRequest.model_validate(
        {
            "bundlePath": "wgreturn/speaker.wgreturn",
            "mesh": {
                "rigidSizeMm": 20,
                "transitionMm": 40,
                "sourceSizeMm": {"source-hf": 4},
            },
        }
    )
    with pytest.raises(Exception) as no_workspace:
        asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    assert no_workspace.value.status_code == 409

    workspace = tmp_path / "workspace"
    (workspace / "wgreturn" / "speaker.wgreturn").mkdir(parents=True)
    app.state.cad_workspace.select(workspace)
    escaped = payload.model_copy(update={"bundle_path": "wgreturn/../outside.wgreturn"})
    with pytest.raises(Exception) as traversal:
        asyncio.run(post_ingest(escaped, SimpleNamespace(app=app)))
    assert traversal.value.status_code == 422

    # The relative-path rule is the containment guard, not a formatting
    # preference: an absolute bundlePath names a location the workspace root
    # never bounded. Adding a second permitted area for Onshape returns must
    # not turn this into a way in.
    for absolute in (
        str((workspace / "wgreturn" / "speaker.wgreturn").resolve()),
        "/etc/speaker.wgreturn",
    ):
        with pytest.raises(Exception) as unbounded:
            asyncio.run(
                post_ingest(
                    payload.model_copy(update={"bundle_path": absolute}),
                    SimpleNamespace(app=app),
                )
            )
        assert unbounded.value.status_code == 422
        assert "must be a relative path" in unbounded.value.detail

    monkeypatch.setattr(
        "server.cadlink.api.ingest_bundle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            IngestRefusal("stage 3 consistency gate", "corrupt", corruption=True)
        ),
    )
    with pytest.raises(Exception) as conflict:
        asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    assert conflict.value.status_code == 409
    # A damaged copy is WG's own failure: told calmly, its text for developers only.
    assert conflict.value.detail["code"] == "snapshot_invalid"
    assert conflict.value.detail["failure"] == "internal"
    assert conflict.value.detail["diagnostic"] == "stage 3 consistency gate: corrupt"

    monkeypatch.setattr(
        "server.cadlink.api.ingest_bundle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            IngestRefusal(
                "stage 5 role resolution",
                "source 'source-hf' area drift exceeds 1%",
                area_drift_sources=["source-hf"],
            )
        ),
    )
    with pytest.raises(Exception) as drift:
        asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    assert drift.value.status_code == 422
    assert drift.value.detail == {
        "message": "stage 5 role resolution: source 'source-hf' area drift exceeds 1%",
        "area_drift_sources": ["source-hf"],
    }

    monkeypatch.setattr(
        "server.cadlink.api.ingest_bundle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ImportedMeshDependencyError("missing gmsh")
        ),
    )
    with pytest.raises(Exception) as unavailable:
        asyncio.run(post_ingest(payload, SimpleNamespace(app=app)))
    assert unavailable.value.status_code == 503
    assert unavailable.value.detail["code"] == "preparation_failed"
    assert "missing gmsh" not in unavailable.value.detail["message"]


def test_get_ingest_reads_store_off_event_loop(monkeypatch, tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path / "data")
    ingest_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    expected = {"ingest_id": ingest_id, "evidence": {"fem_regions": []}}
    calls = []

    async def fake_to_thread(function, *args):
        calls.append((function, args))
        if function.__name__ == "current_fem_evidence":
            return function(*args)
        return expected

    monkeypatch.setattr("server.cadlink.api.asyncio.to_thread", fake_to_thread)
    assert asyncio.run(get_ingest(ingest_id, SimpleNamespace(app=app))) == {**expected, "model_id": ""}
    assert calls


@pytest.mark.parametrize("manifest_state", ["verified", "missing", "changed", "unlinked"])
def test_legacy_ingest_api_derives_fem_evidence_from_verified_manifest(
    tmp_path: Path, monkeypatch, manifest_state,
) -> None:
    from server.cadlink.intake.ingest import current_fem_evidence, retain_snapshot
    from server.cadlink.wgreturn import read_wgreturn
    from server.tests.test_fem_regions_gate import _fem_bundle

    monkeypatch.setenv("WG2_FEM_REGIONS", "1")
    original = _fem_bundle(tmp_path / "returns")
    bundle = read_wgreturn(original)
    retained = retain_snapshot(original, tmp_path / "data")
    manifest_path = Path(retained["retained_path"]) / "wgreturn.json"
    record = {
        "bundle_store_path": retained["retained_path"],
        "manifest_sha256": bundle.manifest_sha256,
        "evidence": {"fem_air_volumes": [], "instances": []},
    }
    expected = current_fem_evidence(record)
    if manifest_state == "missing":
        manifest_path.unlink()
    elif manifest_state == "changed":
        manifest_path.write_text(manifest_path.read_text() + " ")
    elif manifest_state == "unlinked":
        record.pop("bundle_store_path")
    # Accepted evidence remains readable even after the intake feature is disabled.
    monkeypatch.setenv("WG2_FEM_REGIONS", "0")
    store = CadLinkStore(tmp_path / "cadlink.db")
    row = store.allocate_ingest(
        manifest_sha256=bundle.manifest_sha256,
        artifact_sha256=bundle.artifact_sha256,
        record_builder=lambda ingest_id, _now: json.dumps({**record, "ingest_id": ingest_id}),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(cadlink_store=store)))
    try:
        if manifest_state == "verified":
            served = asyncio.run(get_ingest(row["ingest_id"], request))
            assert served["evidence"] == expected
            assert served["evidence"]["fem_regions"][0]["region_id"] == "rear-chamber"
        else:
            # Viewing stays possible; only solving refuses an unverifiable record.
            served = asyncio.run(get_ingest(row["ingest_id"], request))
            assert "fem_regions" not in served["evidence"]
            with pytest.raises(IngestRefusal, match="re-ingest this return"):
                current_fem_evidence(json.loads(store.get_ingest(row["ingest_id"])["record_json"]))
        persisted = json.loads(store.get_ingest(row["ingest_id"])["record_json"])
        assert "fem_regions" not in persisted["evidence"]
    finally:
        store.close()


def test_viewport_mesh_endpoint_distinguishes_absence_and_corruption(
    monkeypatch, tmp_path: Path
) -> None:
    ingest_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    app = SimpleNamespace(state=SimpleNamespace(cadlink_store=object()))
    current_record: dict[str, object] = {"ingest_id": ingest_id}

    async def fake_to_thread(function, *args):
        if function.__name__ == "get_ingestion_record":
            return current_record
        return function(*args)

    monkeypatch.setattr("server.cadlink.api.asyncio.to_thread", fake_to_thread)
    with pytest.raises(HTTPException) as absent:
        asyncio.run(
            get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app))
        )
    assert absent.value.status_code == 404

    viewport_path = tmp_path / "viewport.msh"
    viewport_path.write_text("visual", encoding="utf-8")
    current_record = {
        "ingest_id": ingest_id,
        "viewport_mesh": {
            "available": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "store_path": str(viewport_path),
            "content_sha256": mesh_text_sha256("different"),
        },
    }
    with pytest.raises(HTTPException) as corrupt:
        asyncio.run(
            get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app))
        )
    assert corrupt.value.status_code == 409

    current_record["viewport_mesh"]["content_sha256"] = mesh_text_sha256("visual")  # type: ignore[index]
    response = asyncio.run(
        get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app))
    )
    assert response.body == b"visual"


@pytest.mark.parametrize("legacy_kind", ["available", "pending"])
def test_viewport_endpoint_rebuilds_a_persisted_pre_v2_artifact_or_lookup(
    monkeypatch, tmp_path: Path, legacy_kind: str
) -> None:
    """A sealed legacy record cannot make its old display mesh current."""

    ingest_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    geometry_hash = "sha256:" + "3" * 64
    legacy_key = "4" * 64
    old_path = tmp_path / "old-viewport.msh"
    old_path.write_text("old visual", encoding="utf-8")
    legacy_viewport = (
        {
            "available": True,
            "store_path": str(old_path),
            "cache_key": legacy_key,
            "content_sha256": mesh_text_sha256("old visual"),
        }
        if legacy_kind == "available"
        else {
            "available": False,
            "pending": True,
            "lookup_key": legacy_key,
        }
    )
    if legacy_kind == "pending":
        _write_deferred_viewport_cas(
            tmp_path, legacy_key, "old visual", geometry_hash
        )
    record = {
        "ingest_id": ingest_id,
        "manifest_sha256": "sha256:" + "1" * 64,
        "artifact_sha256": "sha256:" + "2" * 64,
        "transformed_geometry_hash": geometry_hash,
        "viewport_mesh": legacy_viewport,
    }
    app = SimpleNamespace(
        state=SimpleNamespace(cadlink_store=object(), data_dir=str(tmp_path))
    )

    async def fake_to_thread(function, *args, **kwargs):
        if function.__name__ == "get_ingestion_record":
            return record
        return function(*args, **kwargs)

    monkeypatch.setattr("server.cadlink.api.asyncio.to_thread", fake_to_thread)
    scheduled: list[dict[str, object]] = []
    monkeypatch.setattr(
        "server.cadlink.api._schedule_deferred_viewport",
        lambda published, _data_dir, *_args: scheduled.append(dict(published)),
    )

    pending = asyncio.run(get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app)))
    assert pending.status_code == 202
    assert pending.body == b""
    assert len(scheduled) == 1
    upgraded = scheduled[0]
    viewport = upgraded["viewport_mesh"]
    assert isinstance(viewport, dict)
    assert viewport["pending"] is True
    assert viewport["pipeline_contract"] == IMPORT_VIEWPORT_PIPELINE_CONTRACT
    assert viewport["lookup_key"] != legacy_key

    _write_deferred_viewport_cas(
        tmp_path,
        str(viewport["lookup_key"]),
        "v2 visual",
        str(record["transformed_geometry_hash"]),
    )
    ready = asyncio.run(get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app)))
    assert ready.status_code == 200
    assert ready.body == b"v2 visual"


def _write_deferred_viewport_cas(
    data_dir: Path, lookup_key: str, msh_text: str, geometry_hash: str
) -> str:
    """Publish one display artifact the way the deferred build does."""

    viewports = data_dir / "imports" / "viewports"
    (viewports / "index").mkdir(parents=True, exist_ok=True)
    cache_key = mesh_text_sha256(msh_text).removeprefix("sha256:")
    (viewports / f"{cache_key}.msh").write_text(msh_text, encoding="utf-8")
    (viewports / f"{cache_key}.json").write_bytes(
        _canonical(
            {
                "content_sha256": f"sha256:{cache_key}",
                "transformed_geometry_hash": geometry_hash,
                "healing_mode": "none",
                "healing_options": [],
                "stats": {},
                "metadata": {},
            }
        )
        + b"\n"
    )
    (viewports / "index" / f"{lookup_key}.txt").write_text(cache_key + "\n", encoding="ascii")
    return cache_key


def test_deferred_viewport_resolves_only_a_self_consistent_artifact(tmp_path: Path) -> None:
    lookup_key = "a" * 64
    geometry_hash = "sha256:" + "b" * 64
    record = {
        "ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C",
        "transformed_geometry_hash": geometry_hash,
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
        },
    }
    assert deferred_viewport_lookup_key(record) == lookup_key
    # Nothing published yet: pending is not the same as broken.
    assert resolve_deferred_viewport(record, tmp_path) is None

    _write_deferred_viewport_cas(tmp_path, lookup_key, "visual", geometry_hash)
    resolved = resolve_deferred_viewport(record, tmp_path)
    assert resolved is not None
    assert resolved["msh_text"] == "visual"

    # The sealed record cannot vouch for an artifact built after it, so the
    # normalized geometry the artifact names is the link that has to hold.
    foreign = {**record, "transformed_geometry_hash": "sha256:" + "c" * 64}
    assert resolve_deferred_viewport(foreign, tmp_path) is None

    # A record that never deferred must not start resolving by lookup key.
    settled = {**record, "viewport_mesh": {"available": False, "reason": "unavailable"}}
    assert deferred_viewport_lookup_key(settled) is None
    assert resolve_deferred_viewport(settled, tmp_path) is None


def test_viewport_endpoint_answers_202_while_a_deferred_tessellation_is_building(
    monkeypatch, tmp_path: Path
) -> None:
    ingest_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    lookup_key = "a" * 64
    geometry_hash = "sha256:" + "b" * 64
    record = {
        "ingest_id": ingest_id,
        "transformed_geometry_hash": geometry_hash,
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
        },
    }
    app = SimpleNamespace(
        state=SimpleNamespace(cadlink_store=object(), data_dir=str(tmp_path))
    )

    async def fake_to_thread(function, *args, **kwargs):
        if function.__name__ == "get_ingestion_record":
            return record
        return function(*args, **kwargs)

    monkeypatch.setattr("server.cadlink.api.asyncio.to_thread", fake_to_thread)
    scheduled: list[str] = []
    monkeypatch.setattr(
        "server.cadlink.api._schedule_deferred_viewport",
        lambda published, data_dir, *_args: scheduled.append(str(published["ingest_id"])),
    )

    pending = asyncio.run(get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app)))
    assert pending.status_code == 202
    # Nothing was in flight, so asking restarted the build rather than leaving
    # the caller to wait for an artifact no one is producing.
    assert scheduled == [ingest_id]

    _write_deferred_viewport_cas(tmp_path, lookup_key, "visual", geometry_hash)
    ready = asyncio.run(get_ingest_viewport_mesh(ingest_id, SimpleNamespace(app=app)))
    assert ready.status_code == 200
    assert ready.body == b"visual"


def test_a_queued_cad_solve_builds_its_display_mesh_before_the_viewer_asks(
    monkeypatch, tmp_path: Path
) -> None:
    """E6 (23 Nov): the viewer opened a Fusion solve's model and waited on 202s.

    Binding the solve starts the deferred build in the background; a viewer
    asking meanwhile joins that same build instead of starting another.
    """
    from server.cadlink import api

    ingest_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    lookup_key = "9" * 64
    geometry_hash = "sha256:" + "8" * 64
    record = {
        "ingest_id": ingest_id,
        "transformed_geometry_hash": geometry_hash,
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
        },
    }
    monkeypatch.setattr(
        api, "get_ingestion_record", lambda _store, wanted: record if wanted == ingest_id else None
    )
    release = threading.Event()
    builds: list[str] = []

    def build(built_record, data_dir):
        builds.append(str(built_record["ingest_id"]))
        assert release.wait(timeout=2)
        _write_deferred_viewport_cas(Path(data_dir), lookup_key, "visual", geometry_hash)
        return {"msh_text": "visual"}

    monkeypatch.setattr(api, "build_deferred_viewport", build)
    published: list[dict[str, object]] = []
    state = SimpleNamespace(
        cadlink_store=object(), data_dir=str(tmp_path),
        jobs_runtime=SimpleNamespace(events=SimpleNamespace(publish=published.append)),
    )
    viewer = SimpleNamespace(app=SimpleNamespace(state=state))

    async def run() -> None:
        api._start_prepared_viewport(state, ingest_id)
        # A preparation WG no longer has starts nothing.
        api._start_prepared_viewport(state, "wgi_01J5A8QK3M9T2XVBH0RD7NWE6D")
        for _ in range(200):
            if lookup_key in api._DEFERRED_VIEWPORTS:
                break
            await asyncio.sleep(0.01)
        task = api._DEFERRED_VIEWPORTS[lookup_key]
        pending = await get_ingest_viewport_mesh(ingest_id, viewer)
        assert pending.status_code == 202
        assert api._DEFERRED_VIEWPORTS[lookup_key] is task
        assert api.background_work_in_flight()
        release.set()
        await task
        ready = await get_ingest_viewport_mesh(ingest_id, viewer)
        assert ready.status_code == 200
        assert ready.body == b"visual"

    asyncio.run(run())

    assert builds == [ingest_id]
    assert published == [{"v": 1, "kind": "cadViewportReady", "ingestId": ingest_id}]


def test_a_display_mesh_that_cannot_start_is_logged_with_its_preparation(
    monkeypatch, tmp_path: Path, caplog
) -> None:
    from server.cadlink import api

    def unreadable(_store, _ingest_id):
        raise OSError("store unavailable")

    monkeypatch.setattr(api, "get_ingestion_record", unreadable)
    state = SimpleNamespace(cadlink_store=object(), data_dir=str(tmp_path), jobs_runtime=None)

    async def run() -> None:
        api._start_prepared_viewport(state, "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C")
        await asyncio.gather(*list(api._BACKGROUND_TASKS))

    with caplog.at_level(logging.WARNING, logger="server.cadlink.api"):
        asyncio.run(run())

    assert "Could not start the display mesh of wgi_01J5A8QK3M9T2XVBH0RD7NWE6C" in caplog.text
    assert "store unavailable" in caplog.text


def test_deferred_viewport_publishes_a_ready_event(monkeypatch, tmp_path: Path) -> None:
    from server.cadlink import api

    lookup_key = "d" * 64
    record = {
        "ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C",
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
        },
    }
    published: list[dict[str, object]] = []
    events = SimpleNamespace(publish=lambda message: published.append(message))
    monkeypatch.setattr(api, "build_deferred_viewport", lambda *_args: {"msh_text": "visual"})

    async def run() -> None:
        api._schedule_deferred_viewport(record, tmp_path, events)
        task = api._DEFERRED_VIEWPORTS[lookup_key]
        await task

    asyncio.run(run())

    assert published == [{
        "v": 1,
        "kind": "cadViewportReady",
        "ingestId": record["ingest_id"],
    }]


def test_one_deferred_build_notifies_every_ingest_waiting_on_its_key(
    monkeypatch, tmp_path: Path
) -> None:
    from server.cadlink import api

    lookup_key = "e" * 64
    first = {
        "ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C",
        "viewport_mesh": {
            "available": False,
            "pending": True,
            "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
            "lookup_key": lookup_key,
        },
    }
    second = {
        **first,
        "ingest_id": "wgi_01J5A8QK3M9T2XVBH0RD7NWE6D",
    }
    release = threading.Event()
    builds: list[str] = []

    def build(record, _data_dir):
        builds.append(str(record["ingest_id"]))
        assert release.wait(timeout=2)
        return {"msh_text": "visual"}

    published: list[dict[str, object]] = []
    events = SimpleNamespace(publish=lambda message: published.append(message))
    monkeypatch.setattr(api, "build_deferred_viewport", build)

    async def run() -> None:
        api._schedule_deferred_viewport(first, tmp_path, events)
        api._schedule_deferred_viewport(second, tmp_path, events)
        task = api._DEFERRED_VIEWPORTS[lookup_key]
        release.set()
        await task

    asyncio.run(run())

    assert builds == [first["ingest_id"]]
    assert {message["ingestId"] for message in published} == {
        first["ingest_id"],
        second["ingest_id"],
    }


@pytest.mark.parametrize("recovered_by_endpoint", [False, True])
def test_every_ingest_requesting_a_shared_build_gets_its_ready_event(
    monkeypatch, tmp_path: Path, recovered_by_endpoint: bool
) -> None:
    """A 202 joins its ingest to either a current or recovered build."""

    from server.cadlink import api

    lookup_key = "f" * 64
    first_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6C"
    second_id = "wgi_01J5A8QK3M9T2XVBH0RD7NWE6D"
    records = {
        ingest_id: {
            "ingest_id": ingest_id,
            "transformed_geometry_hash": "sha256:" + "b" * 64,
            "viewport_mesh": {
                "available": False,
                "pending": True,
                "pipeline_contract": IMPORT_VIEWPORT_PIPELINE_CONTRACT,
                "lookup_key": lookup_key,
            },
        }
        for ingest_id in (first_id, second_id)
    }
    build_started = threading.Event()
    release = threading.Event()
    builds: list[str] = []

    def build(record, _data_dir):
        builds.append(str(record["ingest_id"]))
        build_started.set()
        assert release.wait(timeout=2)
        return {"msh_text": "visual"}

    published: list[dict[str, object]] = []
    events = SimpleNamespace(publish=lambda message: published.append(message))
    app = SimpleNamespace(
        state=SimpleNamespace(
            cadlink_store=object(),
            data_dir=str(tmp_path),
            jobs_runtime=SimpleNamespace(events=events),
        )
    )
    real_to_thread = asyncio.to_thread

    async def fake_to_thread(function, *args, **kwargs):
        if function.__name__ == "get_ingestion_record":
            return records[str(args[-1])]
        return await real_to_thread(function, *args, **kwargs)

    monkeypatch.setattr(api.asyncio, "to_thread", fake_to_thread)
    monkeypatch.setattr(api, "build_deferred_viewport", build)

    async def run() -> list[int]:
        statuses = []
        if recovered_by_endpoint:
            response = await get_ingest_viewport_mesh(
                first_id, SimpleNamespace(app=app)
            )
            statuses.append(response.status_code)
        else:
            api._schedule_deferred_viewport(records[first_id], tmp_path, events)
        assert await real_to_thread(build_started.wait, 2)
        response = await get_ingest_viewport_mesh(second_id, SimpleNamespace(app=app))
        statuses.append(response.status_code)
        release.set()
        await api._DEFERRED_VIEWPORTS[lookup_key]
        return statuses

    statuses = asyncio.run(run())

    assert statuses == ([202, 202] if recovered_by_endpoint else [202])
    assert builds == [first_id]
    assert {message["ingestId"] for message in published} == {first_id, second_id}


def test_canonical_json_coerces_numpy_values() -> None:
    assert json.loads(_canonical({"scalar": np.int64(3), "array": np.array([1.5])})) == {
        "array": [1.5],
        "scalar": 3,
    }


def test_ingestion_record_publishes_role_findings_and_numpy_metadata(
    monkeypatch, tmp_path: Path
) -> None:
    bundle_path = tmp_path / "fixture.wgreturn"
    bundle_path.mkdir()
    manifest_path = bundle_path / "wgreturn.json"
    assembly_path = bundle_path / "assembly.step"
    manifest_path.write_text("{}", encoding="utf-8")
    assembly_path.write_text("STEP", encoding="utf-8")
    manifest = {
        "return": {"id": "wgr_01J5A8QK3M9T2XVBH0RD7NWE6C"},
        "coordinate_system": {"solver_anchor_instance_id": None},
        "assembly": {"n_bodies_expected": 1},
        "scope": {
            "included": [{}],
            "skipped": [],
            "status": "clean",
            "fem_air_volumes": [],
        },
        "instances": [],
        "sources": [{"id": "source-hf", "role": "HF", "instance_id": None}],
    }
    bundle = WgReturnBundle(
        path=bundle_path,
        manifest_path=manifest_path,
        manifest=manifest,
        manifest_sha256="sha256:" + "1" * 64,
        assembly_path=assembly_path,
        artifact_sha256="sha256:" + "2" * 64,
        artifact_size_bytes=assembly_path.stat().st_size,
        members={"assembly.step": assembly_path},
    )
    built = {
        "msh_text": "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n",
        "viewport_msh_text": "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n$Comments\nviewport\n$EndComments\n",
        "viewport_mesh": {
            "available": True,
            "stats": {"triangle_count": np.int64(4), "domain": "full"},
            "metadata": {"purpose": "cad-viewport"},
        },
        "transformed_geometry_hash": "sha256:" + "3" * 64,
        "normalisation": {"matrix": np.eye(4)},
        "role_resolution": {"source-hf": {"surfaces": [1]}},
        "role_findings": [
            {"kind": "source-paint-missing", "source_id": "source-hf"}
        ],
        "symmetry": {
            "cut_planes": [],
            "planes": {
                "x0": {"accepted": False},
                "y0": {"accepted": False},
                "z0": {"accepted": False},
            },
        },
        "healing": {"performed": False, "mode": "none"},
        "polar_grid_derivation": polar_grid_from_symmetry(
            {
                "cut_planes": [],
                "planes": {
                    "x0": {"accepted": False},
                    "y0": {"accepted": False},
                    "z0": {"accepted": False},
                },
            }
        ),
        "sizing_estimate": {"triangles": np.int64(1)},
        "tag_allocation": {
            "tag_namespace": "wg-import-v1",
            "tag_map": {
                "1": {"source_id": None, "instance_id": None, "role": "rigid"},
                "101": {
                    "source_id": "source-hf",
                    "instance_id": None,
                    "role": "HF",
                },
            },
            "source_tags": {"source-hf": 101},
        },
        "stats": {"triangle_count": np.int64(1)},
        "metadata": {"numpy_array": np.array([1, 2])},
        "integrity": {"valid": np.bool_(True)},
    }
    monkeypatch.setattr("server.cadlink.intake.ingest.read_wgreturn", lambda _path, **_kwargs: bundle)
    isolated_integrity: dict[str, object] = {}

    def build_isolated(*_args, **kwargs):
        isolated_integrity.update(kwargs)
        return built

    build_calls = 0

    def counted_build_isolated(*args, **kwargs):
        nonlocal build_calls
        build_calls += 1
        return build_isolated(*args, **kwargs)

    monkeypatch.setattr(
        "server.cadlink.intake.ingest.build_imported_mesh_isolated", counted_build_isolated
    )
    record = ingest_bundle(
        bundle_path,
        {
            "rigid_size_mm": 20,
            "transition_mm": 30,
            "source_size_mm": {"source-hf": 8},
        },
        [],
        CadLinkStore(tmp_path / "cadlink.db"),
        tmp_path / "data",
    )
    assert record["role_findings"] == [
        {"kind": "source-paint-missing", "source_id": "source-hf"}
    ]
    assert any(item["kind"] == "source-paint-missing" for item in record["findings"])
    unlinked = next(
        item
        for item in record["findings"]
        if item["kind"] == "freshness" and item.get("verdict") == "unlinked"
    )
    assert unlinked["blocking"] is False
    assert record["mesh"]["metadata"]["numpy_array"] == [1, 2]
    assert record["viewport_mesh"]["available"] is True
    assert record["viewport_mesh"]["stats"]["triangle_count"] == 4
    assert Path(record["viewport_mesh"]["store_path"]).read_text(encoding="utf-8").endswith(
        "$EndComments\n"
    )
    assert isolated_integrity["expected_sha256"] == bundle.artifact_sha256
    assert isolated_integrity["expected_size_bytes"] == bundle.artifact_size_bytes

    cached_mesh = Path(record["mesh_store_path"])
    cached_sidecar = cached_mesh.with_suffix(".json")
    sidecar = json.loads(cached_sidecar.read_text(encoding="utf-8"))
    assert sidecar["content_sha256"] == mesh_text_sha256(str(built["msh_text"]))
    cached_mesh.write_text("altered solver geometry", encoding="utf-8")

    rebuilt = ingest_bundle(
        bundle_path,
        {
            "rigid_size_mm": 20,
            "transition_mm": 30,
            "source_size_mm": {"source-hf": 8},
        },
        [],
        CadLinkStore(tmp_path / "cadlink.db"),
        tmp_path / "data",
    )
    assert rebuilt["mesh_cache_hit"] is False
    assert build_calls == 2
    assert cached_mesh.read_text(encoding="utf-8") == built["msh_text"]
    assert rebuilt["mesh_content_sha256"] == record["mesh_content_sha256"]

    mismatched_sidecar = json.loads(cached_sidecar.read_text(encoding="utf-8"))
    mismatched_sidecar["transformed_geometry_hash"] = "sha256:" + "4" * 64
    cached_sidecar.write_bytes(_canonical(mismatched_sidecar) + b"\n")
    mismatched_key = ingest_bundle(
        bundle_path,
        {
            "rigid_size_mm": 20,
            "transition_mm": 30,
            "source_size_mm": {"source-hf": 8},
        },
        [],
        CadLinkStore(tmp_path / "cadlink.db"),
        tmp_path / "data",
    )
    assert mismatched_key["mesh_cache_hit"] is False
    assert build_calls == 3

    legacy_sidecar = json.loads(cached_sidecar.read_text(encoding="utf-8"))
    del legacy_sidecar["content_sha256"]
    cached_sidecar.write_bytes(_canonical(legacy_sidecar) + b"\n")
    legacy_cache = ingest_bundle(
        bundle_path,
        {
            "rigid_size_mm": 20,
            "transition_mm": 30,
            "source_size_mm": {"source-hf": 8},
        },
        [],
        CadLinkStore(tmp_path / "cadlink.db"),
        tmp_path / "data",
    )
    assert legacy_cache["mesh_cache_hit"] is False
    assert build_calls == 4


def test_visual_mesh_failure_is_advisory_and_does_not_create_healing_finding(
    monkeypatch, tmp_path: Path
) -> None:
    bundle_path = tmp_path / "visual-failure.wgreturn"
    bundle_path.mkdir()
    manifest_path = bundle_path / "wgreturn.json"
    assembly_path = bundle_path / "assembly.step"
    manifest_path.write_text("{}", encoding="utf-8")
    assembly_path.write_text("STEP", encoding="utf-8")
    manifest = {
        "return": {"id": "wgr_01J5A8QK3M9T2XVBH0RD7NWE6C"},
        "coordinate_system": {"solver_anchor_instance_id": None},
        "assembly": {"n_bodies_expected": 1},
        "scope": {
            "included": [{}], "skipped": [], "status": "clean", "fem_air_volumes": [],
        },
        "instances": [],
        "sources": [],
    }
    bundle = WgReturnBundle(
        path=bundle_path,
        manifest_path=manifest_path,
        manifest=manifest,
        manifest_sha256="sha256:" + "1" * 64,
        assembly_path=assembly_path,
        artifact_sha256="sha256:" + "2" * 64,
        artifact_size_bytes=assembly_path.stat().st_size,
        members={"assembly.step": assembly_path},
    )
    symmetry = {
        "cut_planes": [],
        "planes": {axis: {"accepted": False} for axis in ("x0", "y0", "z0")},
    }
    built = {
        "msh_text": "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n",
        "transformed_geometry_hash": "sha256:" + "3" * 64,
        "normalisation": {"matrix": np.eye(4), "anchor_instance_id": None},
        "role_resolution": {},
        "role_findings": [],
        "symmetry": symmetry,
        "healing": {"performed": False, "mode": "none", "options": []},
        "polar_grid_derivation": polar_grid_from_symmetry(symmetry),
        "sizing_estimate": {"triangles": 1},
        "tag_allocation": {
            "tag_namespace": "wg-import-v1",
            "tag_map": {"1": {"source_id": None, "instance_id": None, "role": "rigid"}},
            "source_tags": {},
        },
        "stats": {"triangle_count": 1},
        "metadata": {},
        "integrity": {"valid": True},
        "viewport_mesh": {"available": False, "reason": "visual tessellation failed"},
    }
    monkeypatch.setattr("server.cadlink.intake.ingest.read_wgreturn", lambda _path, **_kwargs: bundle)
    monkeypatch.setattr(
        "server.cadlink.intake.ingest.build_imported_mesh_isolated", lambda *_args, **_kwargs: built
    )
    record = ingest_bundle(
        bundle_path,
        {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {}},
        [],
        CadLinkStore(tmp_path / "cadlink.db"),
        tmp_path / "data",
    )
    assert record["viewport_mesh"] == {
        "available": False,
        "reason": "visual tessellation failed",
    }
    assert record["healing"]["performed"] is False
    assert all(item["kind"] != "healing-performed" for item in record["findings"])


def test_occ_ingest_end_to_end_writes_tag_names_reuses_cache_and_solves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gmsh = pytest.importorskip("gmsh")
    from hornlab_mesher.cad import write_step
    from hornlab_mesher.geometry import PointGridHornGeometry

    n_phi = 16
    n_length = 6
    inner = np.empty((n_phi, n_length + 1, 3), dtype=float)
    for phi_index in range(n_phi):
        phi = math.tau * phi_index / n_phi
        for length_index in range(n_length + 1):
            fraction = length_index / n_length
            radius = 10.0 + 20.0 * fraction
            inner[phi_index, length_index] = (
                radius * math.cos(phi),
                radius * math.sin(phi),
                60.0 * fraction,
            )
    outer = inner.copy()
    radial = np.linalg.norm(outer[:, :, :2], axis=2)
    scale = (radial + 4.0) / radial
    outer[:, :, 0] *= scale
    outer[:, :, 1] *= scale
    geometry = PointGridHornGeometry(
        inner_points=inner,
        outer_points=outer,
        wall_thickness_mm=4.0,
    )

    bundle = tmp_path / "workspace" / "wgreturn" / "tiny.wgreturn"
    bundle.mkdir(parents=True)
    step_path, info = _run_in_gmsh_session(
        write_step, geometry, bundle / "assembly.step", open_throat=False
    )
    step = step_path.read_bytes()
    from hornlab_mesher.step_import import advanced_face_order, gmsh_surface_tags

    def measure_surfaces() -> tuple[int, float, int, float, int]:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.clear()
        gmsh.model.occ.importShapes(str(step_path), highestDimOnly=True)
        gmsh.model.occ.synchronize()
        surface_tags = gmsh_surface_tags()
        face_ids = advanced_face_order(step_path)
        source_surface = next(
            surface
            for surface in surface_tags
            if str(gmsh.model.getType(2, surface)).casefold() == "plane"
        )
        source_face_id = face_ids[surface_tags.index(source_surface)]
        area = float(gmsh.model.occ.getMass(2, source_surface))
        second_surface = next(
            surface for surface in surface_tags if surface != source_surface
        )
        second_face_id = face_ids[surface_tags.index(second_surface)]
        second_area = float(gmsh.model.occ.getMass(2, second_surface))
        second_center = np.asarray(gmsh.model.occ.getCenterOfMass(2, second_surface))
        mirrored_surface = next(
            surface
            for surface in surface_tags
            if surface not in {source_surface, second_surface}
            and np.allclose(
                gmsh.model.occ.getCenterOfMass(2, surface),
                [-second_center[0], second_center[1], second_center[2]],
                atol=1.0e-6,
            )
            and float(gmsh.model.occ.getMass(2, surface))
            == pytest.approx(second_area, rel=1.0e-9)
        )
        mirrored_face_id = face_ids[surface_tags.index(mirrored_surface)]
        gmsh.clear()
        return source_face_id, area, second_face_id, second_area, mirrored_face_id

    source_face_id, area, second_face_id, second_area, mirrored_face_id = (
        _run_in_gmsh_session(measure_surfaces)
    )
    manifest = {
        "wgreturn_version": "1.0",
        "required_features": [
            "checksummed-files-v1",
            "assembly-frame-v1",
            "instance-records-v1",
        ],
        "return": {
            "id": "wgr_01J5A8QK3M9T2XVBH0RD7NWE6C",
            "created_at": "2026-08-12T09:14:03Z",
        },
        "generator": {
            "adapter": "test",
            "adapter_version": "1",
            "cad_app": "test",
            "cad_version": "1",
        },
        "document": {"name": "tiny", "native_id": None},
        "coordinate_system": {
            "length_unit": "mm",
            "handedness": "right",
            "matrix_convention": "row-major-local-to-parent",
            "solver_anchor_instance_id": None,
        },
        "assembly": {
            "file": "assembly.step",
            "n_bodies_expected": 1,
            "bbox_mm": [list(info.bounding_box_mm[0]), list(info.bounding_box_mm[1])],
        },
        "files": {
            "assembly.step": {
                "sha256": "sha256:" + hashlib.sha256(step).hexdigest(),
                "size_bytes": len(step),
                "media_type": "model/step",
                "purpose": "exterior-assembly",
            }
        },
        "scope": {
            "selection": "root",
            "included": [
                {
                    "object_id": "tiny",
                    "name": "tiny",
                    "body_kind": "solid",
                    "visible": True,
                    "external_reference": "local",
                    "wglink_instance_id": None,
                }
            ],
            "skipped": [],
            "fem_air_volumes": [],
            "status": "clean",
        },
        "instances": [],
        "sources": [
            {
                "id": "source-mf",
                "role": "MF",
                "instance_id": None,
                "required": True,
                "default_drive_channel_id": "drive-mf",
                "patch_policy": "single-connected",
                "expected_connected_components": 1,
                "selectors": {"advanced_face_indices": [source_face_id]},
                "observed": {
                    "face_count": 1,
                    "total_area_mm2": area,
                    "per_face_area_mm2": [area],
                    "bodies": ["tiny"],
                },
                "suggested_resolution_mm": 8,
            },
            {
                "id": "source-hf-left",
                "role": "HF",
                "instance_id": None,
                "required": True,
                "default_drive_channel_id": "drive-hf-left",
                "patch_policy": "single-connected",
                "expected_connected_components": 1,
                "selectors": {"advanced_face_indices": [second_face_id]},
                "observed": {
                    "face_count": 1,
                    "total_area_mm2": second_area,
                    "per_face_area_mm2": [second_area],
                    "bodies": ["tiny"],
                },
                "suggested_resolution_mm": 8,
            },
            {
                "id": "source-hf-right",
                "role": "HF",
                "instance_id": None,
                "required": True,
                "default_drive_channel_id": "drive-hf-right",
                "patch_policy": "single-connected",
                "expected_connected_components": 1,
                "selectors": {"advanced_face_indices": [mirrored_face_id]},
                "observed": {
                    "face_count": 1,
                    "total_area_mm2": second_area,
                    "per_face_area_mm2": [second_area],
                    "bodies": ["tiny"],
                },
                "suggested_resolution_mm": 8,
            },
        ],
        "acoustics": None,
    }
    (bundle / "wgreturn.json").write_text(
        json.dumps(manifest, sort_keys=True), encoding="utf-8"
    )
    sizes = {
        "rigid_size_mm": 20,
        "transition_mm": 30,
        "source_size_mm": {
            "source-hf-left": 8,
            "source-hf-right": 8,
            "source-mf": 8,
        },
    }
    data_dir = tmp_path / "data"
    store = CadLinkStore(data_dir / "cadlink.db")
    def ingest_three() -> tuple[dict, dict, dict]:
        gmsh.option.setNumber("General.Terminal", 0)
        first = ingest_bundle(bundle, sizes, [], store, data_dir, expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M")
        second = ingest_bundle(bundle, sizes, [], store, data_dir, expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M")
        changed_sizes = deepcopy(sizes)
        changed_sizes["rigid_size_mm"] = 18
        third = ingest_bundle(bundle, changed_sizes, [], store, data_dir, expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M")
        return first, second, third

    first, second, third = _run_in_gmsh_session(ingest_three)

    assert first["mesh_cache_hit"] is False
    assert second["mesh_cache_hit"] is True
    assert third["mesh_cache_hit"] is False
    assert first["mesh_content_sha256"] == second["mesh_content_sha256"]
    assert first["viewport_mesh"]["available"] is True
    assert first["viewport_mesh"]["stats"]["domain"] == "full"
    assert second["viewport_mesh"]["cache_hit"] is True
    assert third["viewport_mesh"]["cache_hit"] is True
    assert first["viewport_mesh"]["content_sha256"] == third["viewport_mesh"]["content_sha256"]
    assert first["viewport_mesh"]["store_path"] != first["mesh_store_path"]

    # Deferring the display tessellation must move it, not change it: the same
    # bundle ingested into an empty cache publishes as soon as the solve mesh
    # exists, and the artifact built behind that record is the same bytes the
    # in-line path produced.
    deferred_dir = tmp_path / "deferred-data"
    deferred_store = CadLinkStore(deferred_dir / "cadlink.db")
    deferred = _run_in_gmsh_session(
        ingest_bundle, bundle, sizes, [], deferred_store, deferred_dir, defer_viewport=True
    )
    assert deferred["viewport_mesh"]["available"] is False
    assert deferred["viewport_mesh"]["pending"] is True
    assert deferred["mesh_content_sha256"] == first["mesh_content_sha256"]
    assert resolve_deferred_viewport(deferred, deferred_dir) is None
    built = build_deferred_viewport(deferred, deferred_dir)
    assert built is not None
    assert built["content_sha256"] == first["viewport_mesh"]["content_sha256"]
    assert built["transformed_geometry_hash"] == deferred["transformed_geometry_hash"]
    # A second call is the restart path: it finds the published artifact rather
    # than tessellating the same geometry again.
    assert build_deferred_viewport(deferred, deferred_dir)["msh_text"] == built["msh_text"]
    assert resolve_deferred_viewport(deferred, deferred_dir) is not None
    assert first["normalisation"]["assembly_frame_is_solver_frame"] is True
    assert set(first["tag_map"]) == {"1", "101", "102", "103"}
    assert first["symmetry"]["planes"]["x0"]["accepted"] is False
    assert first["symmetry"]["planes"]["x0"]["role_mismatches"] > 0
    assert int(first["mesh"]["stats"]["tag_counts"]["102"]) > 0
    assert int(first["mesh"]["stats"]["tag_counts"]["103"]) > 0
    mesh_text = Path(first["mesh_store_path"]).read_text(encoding="utf-8")
    assert '"wg-import-v1|rigid"' in mesh_text
    assert '"wg-import-v1|tag=101|source_id=source-mf|instance_id=null|role=MF"' in mesh_text
    assert '"wg-import-v1|tag=102|source_id=source-hf-left|instance_id=null|role=HF"' in mesh_text
    assert '"wg-import-v1|tag=103|source_id=source-hf-right|instance_id=null|role=HF"' in mesh_text

    bad_bundle = tmp_path / "workspace" / "wgreturn" / "bad-placement.wgreturn"
    bad_bundle.mkdir()
    (bad_bundle / "assembly.step").write_bytes(step)
    bad_manifest = deepcopy(manifest)
    bad_manifest["return"]["id"] = "wgr_01J5A8QK3M9T2XVBH0RD7NWE6D"
    bad_manifest["coordinate_system"]["solver_anchor_instance_id"] = "anchor"
    bad_manifest["scope"]["included"][0]["wglink_instance_id"] = "anchor"
    bad_manifest["instances"] = [
        {
            "instance_id": "anchor",
            "design_id": "wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M",
            "lineage_id": None,
            "edit_version": 1,
            "design_hash": "sha256:" + "1" * 64,
            "export_id": "wge_01J4Y2ZD000000000000000000",
            "export_sequence": 1,
            "geometry_hash": "sha256:" + "2" * 64,
            "origin_bundle_id": "wgb_01J4Y2ZF000000000000000000",
            "build_mode": "freestanding",
            "parameter_prefix": "wg_bad_",
            "occurrence_path": "bad",
            # A centimetre value accidentally treated as millimetres: 1 -> 10.
            "assembly_from_link": [
                [1, 0, 0, 0],
                [0, 1, 0, 0],
                [0, 0, 1, 10],
                [0, 0, 0, 1],
            ],
            "chirality": "original",
            "body_evidence": {
                "local_body_state": "unmodified",
                "baseline_fingerprint": _fingerprint(),
                "observed_fingerprint": _fingerprint(),
                "observed_at": "2026-08-12T09:14:03Z",
            },
            "source_contract": {
                "role": "HF",
                "throat_z_mm": -4,
                "throat_plane_link": {
                    "origin_mm": [0, 0, -4],
                    "normal": [0, 0, 1],
                },
                "axis_link": {
                    "origin_mm": [0, 0, -4],
                    "direction": [0, 0, 1],
                },
                "throat_diameter_mm": math.sqrt(4.0 * area / math.pi),
                "expected_disc_area_mm2": area,
            },
        }
    ]
    bad_manifest["sources"] = [
        {
            "id": "source-hf",
            "role": "HF",
            "instance_id": "anchor",
            "required": True,
            "default_drive_channel_id": "drive-hf",
            "patch_policy": "single-connected",
            "expected_connected_components": 1,
            "selectors": {"linked_throat": {"instance_id": "anchor"}},
            "observed": {
                "face_count": 1,
                "total_area_mm2": area,
                "per_face_area_mm2": [area],
                "bodies": ["tiny"],
            },
            "suggested_resolution_mm": 8,
        }
    ]
    (bad_bundle / "wgreturn.json").write_text(
        json.dumps(bad_manifest, sort_keys=True), encoding="utf-8"
    )
    def ingest_bad_bundle() -> None:
        gmsh.option.setNumber("General.Terminal", 0)
        ingest_bundle(
            bad_bundle,
            {
                "rigid_size_mm": 20,
                "transition_mm": 30,
                "source_size_mm": {"source-hf": 8},
            },
            [],
            store,
            data_dir,
            expected_design_id="wgd_01J4Y2WZQK8Z3TFD3E7V9XKQ4M",
        )

    with pytest.raises(IngestRefusal, match=r"anchor throat face.*residual 10"):
        _run_in_gmsh_session(ingest_bad_bundle)

    monkeypatch.setattr(
        metal, "metal_status", lambda: {"available": True, "reason": "ok"}
    )
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(
        metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs)
    )

    def native_result() -> SimpleNamespace:
        return SimpleNamespace(
            frequencies_hz=np.asarray([100.0, 200.0]),
            observation_angles_deg=np.asarray([-180.0, 0.0, 180.0]),
            observation_planes=["horizontal", "vertical", "diagonal"],
            pressure_complex=np.ones((2, 3, 3), dtype=np.complex128) * 20.0e-6,
            directivity_db=np.zeros((2, 3, 3)),
            impedance=np.ones(2, dtype=np.complex128),
            solver_log=[],
            timings={},
            native_diagnostics=[],
        )

    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _path, sources, _config, frequencies_hz=None: [
            native_result() for _source in sources
        ],
    )
    registry = EngineRegistry(
        detector=lambda: [
            EngineInfo(
                name="metal",
                available=True,
                reason="test conformance engine",
                version="test",
                # Imported geometry goes only to an engine that declares it.
                geometry_sources=("parametric", "imported"),
            )
        ],
        factory=lambda name: metal.MetalEngine() if name == "metal" else None,
    )
    request = SolveRequest.model_validate(
        {
            "geometry": {
                "type": "imported",
                "ingest_id": first["ingest_id"],
                "manifest_sha256": first["manifest_sha256"],
                "artifact_sha256": first["artifact_sha256"],
                "drive_channels": [
                    {"id": "drive-mf", "source_ids": ["source-mf"]},
                    {"id": "drive-hf-left", "source_ids": ["source-hf-left"]},
                    {"id": "drive-hf-right", "source_ids": ["source-hf-right"]},
                ],
                "mesh": first["mesh_sizes"],
                "acknowledged_findings": [
                    f'{first["report_sha256"]}:{finding["id"]}'
                    for finding in first["findings"]
                    if finding.get("blocking")
                ],
            },
            "options": {
                "engine": "metal",
                "frequencies_hz": [100.0, 200.0],
                "polar_config": {"angle_range": [-180.0, 180.0, 5]},
            },
        }
    )

    # A CAD-authored model solves only once its project confirmed the frame it
    # was meshed in (server/cadlink/interpretation/solver_frame.py); this one was modelled
    # along +z and prepared as modelled.
    from server.cadlink.intake.readings import confirm_frame

    assert first["normalisation"]["solver_frame"]["axis"] == "+z"
    confirm_frame(store, first, "+z")

    async def solve_conformance_record() -> dict[str, object]:
        runtime = JobRuntime(
            JobStore(data_dir / "jobs-conformance.db"),
            engine_registry=registry,
            cadlink_store=store,
        )
        try:
            job_id = await runtime.submit(request)
            for _ in range(300):
                row = runtime.store.get_job_row(job_id)
                if row["status"] in {"complete", "error"}:
                    break
                await asyncio.sleep(0.01)
            assert row["status"] == "complete", row.get("error_message")
            return await runtime.get_results(job_id)
        finally:
            await runtime.shutdown()

    results = asyncio.run(solve_conformance_record())
    assert results["channel_order"] == [
        "drive-mf",
        "drive-hf-left",
        "drive-hf-right",
    ]
    assert set(results["channels"]) == {
        "drive-mf",
        "drive-hf-left",
        "drive-hf-right",
    }
    assert results["metadata"]["observation_origin_effective"] == "throat"


def test_an_isolated_mesh_refusal_publishes_nothing_and_poisons_no_cache(
    monkeypatch, tmp_path: Path
) -> None:
    """The gate's failure policy, at the one place it could be violated.

    A timeout or crash inside the mesh child must be an ordinary stage-labelled
    refusal: no ingestion record, no half-written mesh in the store, and above
    all no cache index entry, because a poisoned index would serve the failure
    to the next import as though it were an artifact.
    """

    from server.cadlink.intake.isolation import ChildRefusal

    bundle_path = tmp_path / "fixture.wgreturn"
    bundle_path.mkdir()
    manifest_path = bundle_path / "wgreturn.json"
    assembly_path = bundle_path / "assembly.step"
    manifest_path.write_text("{}", encoding="utf-8")
    assembly_path.write_text("STEP", encoding="utf-8")
    manifest = {
        "return": {"id": "wgr_01J5A8QK3M9T2XVBH0RD7NWE6C"},
        "coordinate_system": {"solver_anchor_instance_id": None},
        "assembly": {"n_bodies_expected": 1},
        "scope": {"included": [{}], "skipped": [], "status": "clean", "fem_air_volumes": []},
        "instances": [],
        "sources": [{"id": "source-hf", "role": "HF", "instance_id": None}],
    }
    bundle = WgReturnBundle(
        path=bundle_path,
        manifest_path=manifest_path,
        manifest=manifest,
        manifest_sha256="sha256:" + "1" * 64,
        assembly_path=assembly_path,
        artifact_sha256="sha256:" + "2" * 64,
        artifact_size_bytes=assembly_path.stat().st_size,
        members={"assembly.step": assembly_path},
    )

    def refuse(*_args, **_kwargs):
        raise ChildRefusal(
            "stage 7 meshing",
            "the isolated CAD child exceeded its 600 second deadline and was "
            "stopped with its descendants",
        )

    monkeypatch.setattr("server.cadlink.intake.ingest.read_wgreturn", lambda _path, **_kwargs: bundle)
    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated", refuse)

    store = CadLinkStore(tmp_path / "cadlink.db")
    data_dir = tmp_path / "data"
    with pytest.raises(IngestRefusal) as caught:
        ingest_bundle(
            bundle_path,
            {"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {"source-hf": 8}},
            [],
            store,
            data_dir,
        )

    assert caught.value.stage == "stage 7 meshing"
    assert "exceeded its 600 second deadline" in str(caught.value)

    imports_root = data_dir / "imports"
    written = sorted(path.name for path in imports_root.rglob("*") if path.is_file())
    assert written == [], f"a refused ingest left artifacts behind: {written}"
    store.initialize()
    # The immutable record table is where a partial publication would show up.
    rows = store._connect().execute("SELECT COUNT(*) FROM ingests").fetchone()
    assert rows[0] == 0


def test_native_source_records_carry_no_fem_regions_and_read_no_manifest(tmp_path: Path) -> None:
    from server.cadlink.intake.ingest import current_fem_evidence

    record = {
        "producer": "native",
        "bundle_store_path": str(tmp_path / "native"),  # holds source.json, not wgreturn.json
        "manifest_sha256": "sha256:" + "0" * 64,
        "native_source": {"channel": "drive-hf"},
    }
    assert current_fem_evidence(record) == {"fem_regions": []}


@pytest.mark.parametrize("verified", [False, True])
def test_get_older_ingest_marks_only_unverified_evidence(tmp_path, monkeypatch, verified):
    from server.cadlink import api
    ingest_id = "wgi_" + "0" * 26
    record = {"ingest_id": ingest_id, "evidence": {"fem_air_volumes": []},
              "bundle_store_path": str(tmp_path), "manifest_sha256": "sha256:" + "0" * 64}
    if verified:
        raw = json.dumps({"scope": {"fem_regions": []}}).encode()
        (tmp_path / "wgreturn.json").write_bytes(raw)
        record["manifest_sha256"] = "sha256:" + hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(api, "get_ingestion_record", lambda *args: record)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(cadlink_store=None)))
    served = asyncio.run(get_ingest(ingest_id, request))
    if verified:
        assert "evidence_unverified" not in served
        assert served["evidence"]["fem_regions"] == []
    else:
        assert served["evidence_unverified"] is True
        assert served["evidence"] == record["evidence"]
    assert "evidence_unverified" not in record  # Stored/restored evidence stays immutable.


@pytest.mark.parametrize("fallback,healed", [(True, False), (False, True), (True, True)])
def test_valid_mesh_recoveries_are_advisory_and_record_one_diagnostic(
    monkeypatch, tmp_path: Path, caplog, fallback: bool, healed: bool,
) -> None:
    manifest = wgreturn_manifest(b"STEP")
    source_id = manifest["sources"][0]["id"]
    bundle = write_bundle(tmp_path / "returns", manifest, step=b"STEP")
    built = _built_for_source(source_id)
    if fallback:
        built["symmetry_verification"] = {"verified": True, "fallback": {
            "rejected_cut_planes": ["x0", "y0"], "reason": "the reduced domain leaks",
            "off_plane_free_edge_count": 11,
        }}
    if healed:
        built["healing"] = {"performed": True, "mode": "sew-faces", "options": ["sew_faces"]}
    monkeypatch.setattr("server.cadlink.intake.ingest.build_imported_mesh_isolated",
                        lambda *_args, **_kwargs: built)
    store = CadLinkStore(tmp_path / "cadlink.db")
    try:
        record = ingest_bundle(bundle, {
            "rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {source_id: 8},
        }, [], store, tmp_path / "data", expected_design_id=manifest["instances"][0]["design_id"])
        recovery = [f for f in record["findings"] if f["kind"] in {
            "symmetry-cut-unverified", "healing-performed",
        }]
        assert len(recovery) == int(fallback) + int(healed)
        assert all(not f["blocking"] for f in recovery)
        assert all(f["id"] not in f["detail"] for f in recovery)
        diagnostics = [r.cad_mesh_recovery for r in caplog.records if hasattr(r, "cad_mesh_recovery")]
        assert len(diagnostics) == 1
        # Production's plain-text log formatter must retain the JSON evidence.
        logged = next(r.getMessage() for r in caplog.records if hasattr(r, "cad_mesh_recovery"))
        assert json.loads(logged.split(": ", 1)[1]) == diagnostics[0]
        assert diagnostics[0]["ingest_id"] == record["ingest_id"]
        assert diagnostics[0]["healing"]["performed"] == healed
        assert diagnostics[0]["solved_planes"] == []
    finally:
        store.close()


@pytest.mark.parametrize("returned", [None, "invalid", ["invalid"], {"id": "wgr_inventory"}])
def test_return_inventory_tolerates_missing_or_malformed_return_identity(tmp_path: Path, returned) -> None:
    from server.cadlink.intake.returns_folder import return_inventory

    bundle = tmp_path / "wgreturn" / "speaker.wgreturn"
    bundle.mkdir(parents=True)
    manifest = {"document": {"name": "Speaker"}, "instances": [], "sources": []}
    if returned is not None:
        manifest["return"] = returned
    (bundle / "wgreturn.json").write_text(json.dumps(manifest), encoding="utf-8")
    item, _manifest, _path = return_inventory(tmp_path)[0]
    assert item["readable"] is True
    assert item["returnId"] == (returned["id"] if isinstance(returned, dict) else None)

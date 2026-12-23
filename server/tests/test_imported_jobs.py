from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from dataclasses import dataclass
from io import BytesIO
import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from server.cadlink.store import CadLinkStore
from server.engines.registry import EngineInfo
from server.jobs.models import (
    ChannelCombineSpec,
    DriverSpec,
    ImportedGeometrySource,
    JobStatusResponse,
    SolveRequest,
)
from server.jobs.api import create_jobs_router
from server.jobs.runtime import EngineUnavailableError, ImportedSolveRefusal, JobRuntime
from server.jobs.runtime.cad_lane import _imported_symmetry_metadata
from server.jobs.runtime.core import _replay_request
from server.jobs.store import JobStore
from server.mesh.imported import polar_grid_from_symmetry
from server.solver import engine_run, imported_channels, metal
from server.solver.base import EngineRunResult
from server.solver.imported import (
    ImportedSymmetryUnsupportedError,
    imported_domain_planes,
    mesh_text_sha256,
)
from server.solver.result_mapping import REFERENCE_RHO_C
from server.tests.test_driver_lem import piston_air_mass_kg


MANIFEST_SHA = "sha256:" + "1" * 64
ARTIFACT_SHA = "sha256:" + "2" * 64
REPORT_SHA = "sha256:" + "3" * 64


def test_late_imported_read_failure_preserves_acknowledged_stop(tmp_path, monkeypatch, caplog):
    import threading
    from server.jobs.runtime import core
    from server.tests.test_jobs_store import _job

    entered, release = threading.Event(), threading.Event()

    def read(*_args):
        entered.set()
        assert release.wait(5)
        raise RuntimeError("retained mesh read failed")

    monkeypatch.setattr(core, "get_ingestion_record", read)

    async def scenario():
        runtime = JobRuntime(JobStore(tmp_path / "late-failure.db"), cadlink_store=object())
        runtime.store.initialize()
        row = _job("late-import")
        row["config_json"] = _request("wgi_" + "0" * 26).model_dump(mode="json")
        runtime.store.create_job(row)

        async def started():
            pass

        monkeypatch.setattr(runtime, "start", started)
        running = asyncio.create_task(runtime._run_job(row["id"], runtime.store.get_job_row(row["id"])))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await runtime.stop(row["id"]))["status"] == "cancelled"
            cancelled = runtime.store.get_job_row(row["id"])
            release.set()
            await running
            assert runtime.store.get_job_row(row["id"]) == cancelled
            assert [event["type"] for event in runtime.store.replay_events(0)] == ["cancelled"]
        finally:
            release.set()
            await running

    asyncio.run(scenario())
    assert "retained mesh read failed" in caplog.text


@pytest.mark.parametrize("status", ["cancelled", "complete", "error"])
def test_failure_settlement_does_not_replace_terminal_rows(tmp_path, status):
    from server.tests.test_jobs_store import _job

    async def scenario():
        store = JobStore(tmp_path / "terminal.db")
        store.initialize()
        store.create_job(_job("terminal", status))
        before = store.get_job_row("terminal")
        runtime = JobRuntime(store)
        try:
            await runtime._fail_job("terminal", "late preparation failure")
            assert store.get_job_row("terminal") == before
            assert store.replay_events(0) == []
        finally:
            store.close()

    asyncio.run(scenario())


def _geometry(ingest_id: str) -> dict[str, Any]:
    return {
        "type": "imported",
        "ingest_id": ingest_id,
        "manifest_sha256": MANIFEST_SHA,
        "artifact_sha256": ARTIFACT_SHA,
        "drive_channels": [
            {"id": "left", "source_ids": ["source-a", "source-b"]},
            {"id": "right", "source_ids": ["source-c"]},
        ],
        "mesh": {
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {
                "source-a": 3.0,
                "source-b": 3.0,
                "source-c": 4.0,
            },
        },
    }


def _request(ingest_id: str, **geometry_changes: Any) -> SolveRequest:
    geometry = _geometry(ingest_id)
    geometry.update(geometry_changes)
    return SolveRequest.model_validate(
        {
            "geometry": geometry,
            "options": {
                "engine": "metal",
                "frequencies_hz": [100.0, 500.0, 1000.0],
                "polar_config": {"angle_range": [-180.0, 180.0, 37]},
            },
        }
    )


@pytest.mark.parametrize("preparing", [True, False], ids=["preparing", "settled"])
@pytest.mark.parametrize("detection", ["pending", "failed"])
def test_imported_beat_cpu_refresh_restores_the_complete_capability_row(
    monkeypatch: pytest.MonkeyPatch, preparing: bool, detection: str,
) -> None:
    """A ready CPU must accept CAD while the GPU probe is slow or has failed."""

    from server.diagnostics.capabilities import capabilities_payload
    from server.engines import registry
    from server.jobs.runtime.core import resolve_imported_submission
    from server.solver import beat, beat_cpu_runtime, bempp

    monkeypatch.setattr(registry, "CAPABILITIES_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(beat_cpu_runtime, "cpu_preparation_in_flight", lambda: preparing)
    from server.solver import official_beat
    statuses = {
        backend: {"available": backend == "cpu", "reason": "CPU ready" if backend == "cpu" else "no device",
                  "version": "test", "surface_traces": True, "state": "ready" if backend == "cpu" else "no-device"}
        for backend in beat.BEAT_BACKENDS
    }
    monkeypatch.setattr(official_beat, "production_statuses", lambda **kwargs: statuses)
    monkeypatch.setattr(registry, "_official_runtime_statuses", lambda: statuses)
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ready"})
    monkeypatch.setattr(bempp, "bempp_status", lambda: {"available": False, "reason": "no OpenCL"})
    engine_registry = registry.EngineRegistry(factory=lambda name: SimpleNamespace(name=name))
    qualification_thread = engine_registry._qualification_thread

    async def scenario() -> None:
        release = asyncio.Event()
        if detection == "failed":
            release.set()

        async def probe(function, *args, **kwargs):
            if "beat-cpu" in kwargs.get("names", ()):
                await release.wait()
                if detection == "failed":
                    raise RuntimeError("startup BEAT detection failed")
            return await qualification_thread(function, *args, **kwargs)

        monkeypatch.setattr(engine_registry, "_qualification_thread", probe)
        try:
            initial = await engine_registry.capabilities()
            cpu = next(info for info in initial if info.name == "beat-cpu")
            if detection == "pending":
                assert not cpu.available
                assert "imported" not in cpu.geometry_sources
            else:
                # The 0.01 s capabilities wait can return before a slow runner
                # finishes the other engines' probes; wait for the failed
                # detection itself rather than assume it is already done.
                async with asyncio.timeout(5):
                    await asyncio.wait({engine_registry._initial_probe_task})
                assert engine_registry._initial_probe_task.done()
            # The preparation notification can arrive before the full BEAT
            # detection publishes, or recover a row cleared by _failed_detection.
            engine_registry._cpu_readiness_changed()
            await asyncio.sleep(0)
            async with asyncio.timeout(1):
                while engine_registry._refresh_task is not None:
                    await asyncio.shield(engine_registry._refresh_task)
                    await asyncio.sleep(0)
            payload = await capabilities_payload(engine_registry)
            cpu = next(info for info in payload["engines"] if info["name"] == "beat-cpu")
            assert cpu["available"] is True
            assert payload["cpuPreparationInFlight"] is preparing
            request = _request("wgi_" + "0" * 26)
            request.options.engine = "beat-cpu"
            resolution = await resolve_imported_submission(
                request, engine_registry, symmetry_metadata={"resolved_quadrants": 14},
            )
            assert resolution.engine_name == "beat-cpu"
            assert cpu["geometry_sources"] == ("parametric", "imported")
            assert cpu["symmetry_domains"] == ("full", "half-yz", "quarter")
            assert cpu["formulations"] == ("full-3d",)
            assert cpu["mountings"] == ("free-standing",)
            assert cpu["field_traces"] is True
            assert cpu["di_sphere"] is True

            # A late startup publication must also be repaired by the refresh.
            release.set()
            await engine_registry._initial_probe_task
            async with asyncio.timeout(1):
                while engine_registry._refresh_task is not None:
                    await asyncio.shield(engine_registry._refresh_task)
                    await asyncio.sleep(0)
            again = await resolve_imported_submission(request, engine_registry)
            assert again.engine_name == "beat-cpu"
        finally:
            release.set()
            await engine_registry.shutdown_prewarm()

    asyncio.run(scenario())


def test_geometry_union_round_trip_and_legacy_rewrite() -> None:
    imported = _request("wgi_" + "0" * 26)
    assert isinstance(imported.geometry, ImportedGeometrySource)
    assert SolveRequest.model_validate(imported.model_dump(mode="json")) == imported

    legacy = SolveRequest.model_validate(
        {"design": {"formula": "OSSE", "L": 120, "a": 40}, "design_revision": 7}
    )
    dumped = legacy.model_dump(mode="json")
    assert dumped["geometry"]["type"] == "parametric"
    assert dumped["geometry"]["design_revision"] == 7
    assert "design" not in dumped

    with pytest.raises(ValidationError, match="cannot be combined"):
        SolveRequest.model_validate(
            {"geometry": dumped["geometry"], "design": dumped["geometry"]["design"]}
        )
    with pytest.raises(ValidationError, match="extra_forbidden"):
        SolveRequest.model_validate(
            {
                "geometry": {
                    **_geometry("wgi_" + "0" * 26),
                    "design": dumped["geometry"]["design"],
                },
                "options": {"frequencies_hz": [100, 200]},
            }
        )


def test_passive_cardioid_request_fields_are_additive_and_keep_areas_distinct() -> None:
    request = _request(
        "wgi_" + "0" * 26,
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.009471859930646809,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
        passive_cardioid_invert_port=True,
        passive_cardioid_coupled=True,
    )
    geometry = request.geometry
    assert isinstance(geometry, ImportedGeometrySource)
    assert geometry.passive_cardioid_enabled is True
    assert geometry.model_port_area_m2 == 0.05
    assert geometry.bem_port_area_m2 == 0.009471859930646809
    assert request.model_dump(mode="json")["geometry"]["passive_cardioid_coupled"] is True

    with pytest.raises(ValidationError, match="requires model_port_area_m2 to equal"):
        _request(
            "wgi_" + "0" * 26,
            passive_cardioid_rear_volume_l=6.0,
            passive_cardioid_port_length_mm=25.0,
            model_port_area_m2=0.05,
            bem_port_area_m2=0.01,
            port_area_source="bem_aperture",
            passive_cardioid_foam_resistance_pa_s_m3=0.0,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("passive_cardioid_port_length_mm", 25.0),
        ("model_port_area_m2", 0.05),
        ("bem_port_area_m2", 0.01),
        ("port_area_source", "user"),
        ("passive_cardioid_foam_resistance_pa_s_m3", 10_000.0),
        ("passive_cardioid_invert_port", False),
        ("passive_cardioid_coupled", True),
    ],
)
def test_passive_cardioid_fields_are_rejected_when_disabled(
    field: str, value: Any
) -> None:
    with pytest.raises(ValidationError, match="require passive_cardioid_rear_volume_l"):
        _request("wgi_" + "0" * 26, **{field: value})


def test_coupled_cardioid_reserves_derived_channel_id() -> None:
    geometry = _geometry("wgi_" + "0" * 26)
    geometry["drive_channels"][0]["id"] = "passive_cardioid"
    geometry.update(
        {
            "passive_cardioid_rear_volume_l": 6.0,
            "passive_cardioid_port_length_mm": 25.0,
            "model_port_area_m2": 0.05,
            "bem_port_area_m2": 0.01,
            "port_area_source": "user",
            "passive_cardioid_foam_resistance_pa_s_m3": 10_000.0,
            "passive_cardioid_coupled": True,
        }
    )

    with pytest.raises(ValidationError, match="reserved for coupled output"):
        SolveRequest.model_validate(
            {"geometry": geometry, "options": {"frequencies_hz": [100, 200]}}
        )


def test_coupled_cardioid_refuses_combine_containing_mf_channel() -> None:
    """The MF basis is unit-acceleration under a coupled campaign, so a
    crossover naming it would sum two different drive domains."""

    mf_channel = SimpleNamespace(id="mf")
    combine = SimpleNamespace(members=["mf", "hf"])

    refusal = metal._cardioid_combine_refusal(mf_channel, combine)

    assert refusal is not None
    assert "'mf'" in refusal
    assert "passive_cardioid" in refusal


def test_coupled_cardioid_allows_a_combine_that_omits_the_mf_channel() -> None:
    """Other driver-bearing channels are scaled normally, so refusing them too
    would reject a configuration that is physically fine."""

    mf_channel = SimpleNamespace(id="mf")

    assert (
        metal._cardioid_combine_refusal(
            mf_channel, SimpleNamespace(members=["hf", "superhf"])
        )
        is None
    )
    # No coupled campaign, or no crossover at all, is likewise nothing to refuse.
    assert metal._cardioid_combine_refusal(None, SimpleNamespace(members=["mf"])) is None
    assert metal._cardioid_combine_refusal(mf_channel, None) is None


def test_coupled_cardioid_refuses_an_mf_driver_that_also_states_a_rear_volume() -> None:
    """The coupled path applies passive_cardioid_rear_volume_l and never reads
    DriverSpec.rear_volume_l, so accepting both silently solved the wrong
    chamber."""

    mf_channel = SimpleNamespace(
        id="mf", driver=SimpleNamespace(rear_volume_l=6.0)
    )

    refusal = metal._cardioid_rear_volume_refusal(mf_channel)

    assert refusal is not None
    assert "'mf'" in refusal
    assert "rear_volume_l" in refusal
    assert "passive_cardioid_rear_volume_l" in refusal


def test_coupled_cardioid_rear_volume_refusal_ignores_everything_else() -> None:
    """Only the channel the campaign actually owns loses its rear volume, so
    refusing any other configuration would reject a legitimate sealed box."""

    assert metal._cardioid_rear_volume_refusal(None) is None
    assert (
        metal._cardioid_rear_volume_refusal(SimpleNamespace(id="mf", driver=None))
        is None
    )
    assert (
        metal._cardioid_rear_volume_refusal(
            SimpleNamespace(id="mf", driver=SimpleNamespace(rear_volume_l=None))
        )
        is None
    )


def test_passive_cardioid_aperture_mapping_resolves_imported_lr_names() -> None:
    aperture_tags, port_names, mf_source_id = metal._passive_cardioid_apertures(
        {"PORT_EXIT_L": 10, "PORT_EXIT_R": 11, "source-mf": 101},
        {"sources": [{"id": "source-mf", "role": "MF"}]},
    )

    assert aperture_tags == {
        "PORT_EXIT_L": [10],
        "PORT_EXIT_R": [11],
        "MF": [101],
    }
    assert port_names == ["PORT_EXIT_L", "PORT_EXIT_R"]
    assert mf_source_id == "source-mf"


def test_passive_cardioid_aperture_mapping_resolves_the_renamed_role() -> None:
    # PASSIVE_CARDIOID is the name the add-in authors since the rename; it
    # wins over a legacy PORT_EXIT tag if both are somehow present.
    aperture_tags, port_names, mf_source_id = metal._passive_cardioid_apertures(
        {"passive_cardioid": 12, "PORT_EXIT": 10, "source-mf": 101},
        {"sources": [{"id": "source-mf", "role": "MF"}]},
    )

    assert aperture_tags == {"passive_cardioid": [12], "MF": [101]}
    assert port_names == ["passive_cardioid"]
    assert mf_source_id == "source-mf"


def test_passive_cardioid_aperture_mapping_resolves_renamed_lr_halves() -> None:
    aperture_tags, port_names, _ = metal._passive_cardioid_apertures(
        {"PASSIVE_CARDIOID_L": 3, "PASSIVE_CARDIOID_R": 4, "source-mf": 101},
        {"sources": [{"id": "source-mf", "role": "MF"}]},
    )

    assert aperture_tags == {
        "PASSIVE_CARDIOID_L": [3],
        "PASSIVE_CARDIOID_R": [4],
        "MF": [101],
    }
    assert port_names == ["PASSIVE_CARDIOID_L", "PASSIVE_CARDIOID_R"]


def test_frequency_reconciliation_rejects_same_length_different_values() -> None:
    with pytest.raises(ValueError, match="grids cannot be reconciled"):
        metal._frequency_value_indices(
            np.asarray([100.0, 200.0]),
            np.asarray([100.0, 250.0]),
            consumer_name="consumer",
            requested_name="campaign",
        )


def test_passive_cardioid_campaign_reconciles_grid_and_writes_face_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @dataclass(frozen=True)
    class Config:
        progress_callback: Any = None
        on_frequency_result: Any = None
        source_velocity_profiles: Any = None

    calls: dict[str, Any] = {}

    def solve_matrix(
        _mesh: Path,
        aperture_tags: dict[str, list[int]],
        frequencies_hz: np.ndarray,
        config: Config,
    ) -> Any:
        calls["aperture_tags"] = aperture_tags
        calls["frequencies_hz"] = frequencies_hz.copy()
        for index, frequency in enumerate(frequencies_hz):
            config.progress_callback(index, len(frequencies_hz), float(frequency))
        count = len(frequencies_hz)
        matrix = np.zeros((count, 2, 2), dtype=np.complex128)
        matrix[:, 0, 0] = 10.0 + 1.0j
        matrix[:, 1, 1] = 20.0 + 2.0j
        matrix[:, 0, 1] = matrix[:, 1, 0] = 3.0 + 0.5j
        return metal.radiation_impedance.RadiationImpedanceResult(
            frequencies_hz=np.asarray(frequencies_hz, dtype=np.float64),
            aperture_names=["PORT_EXIT", "MF"],
            aperture_area_m2={"PORT_EXIT": 0.01, "MF": 0.02},
            impedance_matrix=matrix,
            solver_logs=[],
        )

    monkeypatch.setattr(
        metal.radiation_impedance, "solve_aperture_matrix", solve_matrix
    )
    geometry = _request(
        "wgi_" + "0" * 26,
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.01,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
    ).geometry
    assert isinstance(geometry, ImportedGeometrySource)
    record = {
        "source_tags": {"PORT_EXIT": 10, "source-mf": 101},
        "sources": [{"id": "source-mf", "role": "MF"}],
        "mesh": {
            "metadata": {
                "mesh_frequency_validation": {
                    "per_source": {
                        "source-mf": {"effective_max_valid_frequency_hz": 600.0}
                    }
                }
            }
        },
    }
    stages: list[tuple[str, float, str]] = []
    cancellations = 0

    def cancel() -> None:
        nonlocal cancellations
        cancellations += 1

    campaign = metal._run_passive_cardioid_campaign(
        tmp_path / "mesh.msh",
        Config(),
        geometry,
        record,
        np.asarray([100.0, 500.0, 1000.0]),
        stage_callback=lambda *args: stages.append(args),
        cancellation_callback=cancel,
    )

    assert calls["aperture_tags"] == {"PORT_EXIT": [10], "MF": [101]}
    # The 600 Hz edge-check estimate is reported, never applied: the campaign
    # (and so radiation.npz and the coupled channel) covers the whole grid.
    assert calls["frequencies_hz"].tolist() == [100.0, 500.0, 1000.0]
    assert campaign["consumer_indices"].tolist() == [0, 1, 2]
    assert campaign["edge_check_min_hz"] == 600.0
    assert cancellations == 5
    assert {stage for stage, _fraction, _message in stages} == {
        "radiation_impedance"
    }
    with np.load(BytesIO(campaign["artifact"]), allow_pickle=False) as data:
        assert set(data.files) == {
            "frequencies_hz",
            "aperture_names",
            "aperture_area_m2",
            "aperture_tag",
            "solver_impedance_matrix",
            "engineering_impedance_matrix",
            "in_phase_termination_load",
            "in_phase_aperture_names",
            "reciprocity_max_abs",
            "reciprocity_max_rel",
            "passivity_min_eig",
            "passivity_min_eig_reciprocal",
            "passivity_ok",
        }
        # READ every value, do not merely list the names. np.savez accepts a
        # dict and stores it as a 0-d object array; the NAME then appears in
        # data.files exactly like a real array, and only the read fails with
        # "Object arrays cannot be loaded when allow_pickle=False". A names-only
        # assertion therefore stays green on an archive no consumer can open --
        # which is precisely what shipped before this loop existed. Every
        # consumer reads with allow_pickle=False, so every key must survive it,
        # and this guards additions nobody has written yet.
        for name in data.files:
            value = data[name]
            assert value.dtype != object, f"{name} is an object array"
        assert data["aperture_names"].tolist() == ["PORT_EXIT", "MF"]
        assert data["aperture_tag"].tolist() == [10, 101]
        # The in-phase reduction covers the ports only; MF contributes mutual
        # columns to the matrix but is not part of the port-only load.
        assert data["in_phase_aperture_names"].tolist() == ["PORT_EXIT"]
def test_legacy_top_level_parametric_wire_is_accepted_through_http_api() -> None:
    class CapturingRuntime:
        def __init__(self) -> None:
            self.request: SolveRequest | None = None

        async def start(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

        async def submit(self, request: SolveRequest) -> str:
            self.request = request
            return "job-legacy"

    runtime = CapturingRuntime()
    app = FastAPI()
    app.include_router(create_jobs_router(runtime))  # type: ignore[arg-type]
    payload = json.dumps(
        {
            "design": {"formula": "OSSE", "L": 120, "a": 40},
            "design_revision": 4,
            "options": {"engine": "dryrun"},
        }
    ).encode("utf-8")

    async def post() -> tuple[int, dict[str, Any]]:
        sent: list[dict[str, Any]] = []
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/solve",
                "raw_path": b"/api/solve",
                "query_string": b"",
                "root_path": "",
                "headers": [
                    (b"host", b"127.0.0.1"),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                ],
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 80),
            },
            receive,
            send,
        )
        start = next(item for item in sent if item["type"] == "http.response.start")
        body = b"".join(
            item.get("body", b"")
            for item in sent
            if item["type"] == "http.response.body"
        )
        return int(start["status"]), json.loads(body)

    status, body = asyncio.run(post())
    assert status == 200
    assert body == {"job_id": "job-legacy"}
    assert runtime.request is not None
    assert runtime.request.geometry.type == "parametric"
    assert runtime.request.design_revision == 4


def test_solve_request_design_accessor_is_deliberate() -> None:
    parametric = SolveRequest.model_validate(
        {"design": {"formula": "OSSE", "L": 120, "a": 40}}
    )
    assert parametric.design is parametric.geometry.design

    imported = _request("wgi_" + "0" * 26)
    with pytest.raises(
        AttributeError,
        match="geometry type 'imported'.*request.geometry.*ImportedGeometrySource",
    ):
        _ = imported.design
    assert getattr(imported, "design", None) is None


def test_polar_derivation_maps_only_solver_observation_axes() -> None:
    derivation = polar_grid_from_symmetry(
        {
            "planes": {
                "x0": {"accepted": True},
                "y0": {"accepted": False},
                "z0": {"accepted": True},
            },
            "cut_planes": ["x0"],
        }
    )
    assert set(derivation["axes"]) == {"horizontal", "vertical", "diagonal"}
    assert derivation["axes"]["horizontal"]["minimum_deg"] == 0.0
    assert derivation["axes"]["vertical"]["minimum_deg"] == -180.0
    assert derivation["axes"]["diagonal"]["minimum_deg"] == -180.0
    assert "z" not in derivation["axes"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {
                "drive_channels": [
                    {"id": "same", "source_ids": ["source-a", "source-b"]},
                    {"id": "same", "source_ids": ["source-c"]},
                ]
            },
            "channel ids must be unique",
        ),
        (
            {
                "drive_channels": [
                    {"id": "a", "source_ids": ["source-a", "source-b"]},
                    {"id": "b", "source_ids": ["source-b", "source-c"]},
                ]
            },
            "exactly one drive channel",
        ),
        (
            {
                "mesh": {
                    "rigid_size_mm": 8,
                    "transition_mm": 20,
                    "source_size_mm": {"source-a": 3, "source-b": 3},
                }
            },
            "cover exactly",
        ),
        (
            {
                "drive_channels": [
                    {"id": "a", "source_ids": ["source-a"], "motion": "radial"}
                ],
                "mesh": {
                    "rigid_size_mm": 8,
                    "transition_mm": 20,
                    "source_size_mm": {"source-a": 3},
                },
            },
            "normal.*axial",
        ),
    ],
)
def test_imported_channel_and_mesh_validation(change: dict[str, Any], message: str) -> None:
    geometry = _geometry("wgi_" + "0" * 26)
    geometry.update(change)
    with pytest.raises(ValidationError, match=message):
        SolveRequest.model_validate(
            {"geometry": geometry, "options": {"frequencies_hz": [100, 200]}}
        )


#: A flat surface with a triangle per source tag, each facing +z and each with a
#: node on x = 0, so the record's x0 mirror cuts every source: the axial axis of
#: any of them resolves to exactly +z.
AXIAL_MSH = """$MeshFormat
2.2 0 8
$EndMeshFormat
$PhysicalNames
4
2 1 "wg-import-v1|rigid"
2 101 "wg-import-v1|tag=101|source_id=source-a|instance_id=i|role=HF"
2 102 "wg-import-v1|tag=102|source_id=source-b|instance_id=i|role=MF"
2 103 "wg-import-v1|tag=103|source_id=source-c|instance_id=null|role=LF"
$EndPhysicalNames
$Nodes
3
1 0 0 0
2 0.01 0 0
3 0 0.01 0
$EndNodes
$Elements
4
1 2 2 1 1 1 2 3
2 2 2 101 101 1 2 3
3 2 2 102 102 1 2 3
4 2 2 103 103 1 2 3
$EndElements
"""


def _record(mesh_path: Path, *, findings: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    msh_text = mesh_path.read_text(encoding="utf-8")
    symmetry = {
        "cut_planes": ["x0"],
        "planes": {
            "x0": {"accepted": True},
            "y0": {"accepted": False},
            "z0": {"accepted": False},
        },
    }
    return {
        "manifest_sha256": MANIFEST_SHA,
        "artifact_sha256": ARTIFACT_SHA,
        "report_sha256": REPORT_SHA,
        "mesh_store_path": str(mesh_path),
        "mesh_cache_key": "4" * 64,
        "mesh_content_sha256": mesh_text_sha256(msh_text),
        "mesh_sizes": _geometry("wgi_" + "0" * 26)["mesh"],
        "skipped_source_ids": [],
        "sources": [
            {"id": "source-a", "required": True},
            {"id": "source-b", "required": True},
            {"id": "source-c", "required": False},
        ],
        "source_tags": {"source-a": 101, "source-b": 102, "source-c": 103},
        "domain_interpretation": {
            "observations": {
                "planes": {
                    plane: {
                        "negative_vertices": 0, "positive_vertices": 1,
                        "rim_edges": 0, "rigid_cut_rim_edges": 0, "solver_plane": plane,
                        "cap_triangles": 0, "wg_cut": False,
                    }
                    for plane in ("x0", "y0", "z0")
                }
            }
        },
        "tag_namespace": "wg-import-v1",
        "tag_map": {
            "1": {"source_id": None, "instance_id": None, "role": "rigid"},
            "101": {"source_id": "source-a", "instance_id": "i", "role": "HF"},
            "102": {"source_id": "source-b", "instance_id": "i", "role": "MF"},
            "103": {"source_id": "source-c", "instance_id": None, "role": "LF"},
        },
        "anchor": {
            "instance_id": "i",
            "design_id": None,
            "throat_frame": {
                "axis": [0.0, 0.0, 1.0],
                "origin_m": [0.0, 0.08, 0.0],
                "u": [1.0, 0.0, 0.0],
                "v": [0.0, 1.0, 0.0],
                "mouth_center_m": [0.0, 0.08, 0.0],
                "source_center_m": [0.0, 0.08, 0.0],
            },
        },
        "symmetry": symmetry,
        "polar_grid_derivation": polar_grid_from_symmetry(symmetry),
        "mesh": {
            "stats": {"triangle_count": 3},
            "metadata": {
                "mesh_frequency_validation": {
                    "frequency_policy": "global_warn_source_hard",
                    "global_max_valid_frequency_hz": 800.0,
                    "per_source": {
                        source_id: {"effective_max_valid_frequency_hz": 1200.0}
                        for source_id in ("source-a", "source-b", "source-c")
                    },
                }
            },
        },
        "evidence": {"fem_air_volumes": [], "fem_regions": []},
        "findings": findings or [],
    }


def _roled_record(mesh_path: Path) -> dict[str, Any]:
    """A record whose sources carry driver bands, a name, and a rigid role.

    ``left`` drives source-a and source-b, ``right`` drives source-c, so this
    exercises a multi-source channel taking the first band it finds beside a
    structural role that names no driver.
    """

    record = _record(mesh_path)
    record["sources"] = [
        {"id": "source-a", "required": True, "role": "hf", "label": "HF throat"},
        {"id": "source-b", "required": True, "role": "rigid"},
        {"id": "source-c", "required": False, "role": "LF"},
    ]
    return record


def _identity_record_changes() -> dict[str, Any]:
    matrix = [
        [1.0, 0.0, 0.0, 0.0],
        [0.0, 1.0, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    return {
        "sources": [
            {"id": "source-a", "required": True, "instance_id": "instance-a"},
            {"id": "source-b", "required": True, "instance_id": "instance-a"},
            {"id": "source-c", "required": False, "instance_id": "instance-b"},
        ],
        # Deliberately omit schema_version to prove that first-slice ingestion
        # rows remain readable while downstream provenance is always versioned.
        "identity": {
            "selected_instance_id": "instance-a",
            "solver_anchor_instance_id": "instance-a",
            "instances": [
                {
                    "instance_id": "instance-a",
                    "design_id": "wgd-shared",
                    "body_object_ids": ["body-a"],
                    "assembly_from_link": matrix,
                    "source_ids": ["source-a", "source-b"],
                    "default_drive_channel_ids": ["left"],
                },
                {
                    "instance_id": "instance-b",
                    "design_id": "wgd-shared",
                    "body_object_ids": ["body-b"],
                    "assembly_from_link": matrix,
                    "source_ids": ["source-c"],
                    "default_drive_channel_ids": ["right"],
                },
            ],
        },
    }


#: Metal as the production detector declares it: today the one engine whose
#: geometry sources include ``imported``. Imported selection reads this
#: declaration, so a fake registry has to publish it too.
_METAL_IMPORTED = EngineInfo(
    "metal", True, "test", "test", geometry_sources=("parametric", "imported")
)


class _PausedRegistry:
    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()

    async def capabilities(self) -> tuple[EngineInfo, ...]:
        return (_METAL_IMPORTED,)

    async def get_engine(self, _name: str) -> Any:
        self.calls += 1
        if self.calls == 1:
            return SimpleNamespace(name="metal")
        await self.release.wait()
        return None

    async def unavailable_reason(self, _name: str) -> str | None:
        return None


class _AlwaysRegistry:
    def __init__(self, engine: Any) -> None:
        self.engine = engine

    async def capabilities(self) -> tuple[EngineInfo, ...]:
        return (_METAL_IMPORTED,)

    async def get_engine(self, _name: str) -> Any:
        return self.engine

    async def unavailable_reason(self, _name: str) -> str | None:
        return None


class _HoldingEngine:
    """Solves until it is stopped, polling the cancel callback as real engines do."""

    name = "metal"

    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def run(self, *_args: Any, cancel_cb: Any, **_kwargs: Any) -> EngineRunResult:
        self.started.set()
        while True:
            cancel_cb()
            await asyncio.sleep(0.01)


class _DeclaredRegistry(_PausedRegistry):
    """A paused registry whose capability snapshot the test writes."""

    def __init__(self, *engines: EngineInfo) -> None:
        super().__init__()
        self.engines = engines

    async def capabilities(self) -> tuple[EngineInfo, ...]:
        return self.engines

    async def get_engine(self, name: str) -> Any:
        info = next((item for item in self.engines if item.name == name), None)
        if info is None or not info.available:
            return None
        return await super().get_engine(name)

    async def unavailable_reason(self, name: str) -> str | None:
        info = next((item for item in self.engines if item.name == name), None)
        return info.reason if info is not None else None


async def _runtime_fixture(
    tmp_path: Path,
    record_changes: dict[str, Any] | None = None,
    lineage_cad_names: dict[str, str | None] | None = None,
    mesh_text: str = "$MeshFormat\n2.2 0 8\n$EndMeshFormat\n",
) -> tuple[JobRuntime, str, dict[str, Any]]:
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(mesh_text, encoding="utf-8")
    record = _record(mesh_path)
    record.update(record_changes or {})
    cad_store = CadLinkStore(tmp_path / "cadlink.db")
    if lineage_cad_names is not None:
        saved = cad_store.save(
            requested=None,
            design_hash="sha256:" + "5" * 64,
            filename="anchored.cfg",
            snapshot_builder=lambda identity: (
                f"CadLink = {{\nDesignId = {identity.design_id}\n}}\n"
            ),
            saved_at="2026-08-20T12:00:00Z",
        )
        identity = saved["identity"]
        record["anchor"]["design_id"] = identity.design_id
        cad_store.record_lineage_cad_names(
            identity.lineage_id,
            bundle_stem=lineage_cad_names.get("bundle_stem"),
            archive_stem=lineage_cad_names.get("archive_stem"),
        )

    def build(ingest_id: str, created_at: str) -> str:
        return json.dumps({**record, "ingest_id": ingest_id, "created_at": created_at})

    row = cad_store.allocate_ingest(
        manifest_sha256=MANIFEST_SHA,
        artifact_sha256=ARTIFACT_SHA,
        record_builder=build,
    )
    runtime = JobRuntime(
        JobStore(tmp_path / "jobs.db"),
        engine_registry=_PausedRegistry(),  # type: ignore[arg-type]
        cadlink_store=cad_store,
    )
    return runtime, str(row["ingest_id"]), record


@pytest.mark.parametrize(
    ("bundle_stem", "archive_stem", "expected"),
    [
        ("old-bundle-name", "claimed-archive-name", "claimed-archive-name"),
        (None, "archive-without-bundle", "archive-without-bundle"),
        ("legacy-bundle-name", None, "legacy-bundle-name"),
    ],
)
def test_imported_jobs_use_the_lineage_archive_stem_before_legacy_bundle_stem(
    tmp_path: Path,
    bundle_stem: str | None,
    archive_stem: str | None,
    expected: str,
) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            lineage_cad_names={
                "bundle_stem": bundle_stem,
                "archive_stem": archive_stem,
            },
        )
        try:
            job_id = await runtime.submit(_request(ingest_id))
            row = runtime.store.get_job_row(job_id)
            assert row is not None
            assert runtime._serialize_job(row)["cad_source"]["archive_stem"] == expected
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_coupled_cardioid_topology_is_rejected_during_submission(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        mesh_sizes = {
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {
                "source-a": 3.0,
                "source-mf": 3.0,
                "PORT_EXIT": 4.0,
            },
        }
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            {
                "sources": [
                    {"id": "source-a", "role": "HF", "required": True},
                    {"id": "source-mf", "role": "MF", "required": True},
                    {"id": "PORT_EXIT", "role": "OTHER", "required": False},
                ],
                "source_tags": {"source-a": 101, "source-mf": 102, "PORT_EXIT": 103},
                "mesh_sizes": mesh_sizes,
            },
        )
        request = _request(
            ingest_id,
            drive_channels=[
                {"id": "hf", "source_ids": ["source-a"]},
                # A driver-less MF channel used to fail only after both solves.
                {"id": "mf", "source_ids": ["source-mf"]},
                {"id": "port", "source_ids": ["PORT_EXIT"]},
            ],
            mesh=mesh_sizes,
            passive_cardioid_rear_volume_l=6.0,
            passive_cardioid_port_length_mm=25.0,
            model_port_area_m2=0.05,
            bem_port_area_m2=0.01,
            port_area_source="user",
            passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
            passive_cardioid_coupled=True,
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(request)
            assert caught.value.reason_code == "passive_cardioid_topology"
            assert "driver model" in str(caught.value)
            assert runtime.store.list_jobs()[1] == 0
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_submit_persists_ingestion_mesh_summary_and_availability(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _record_data = await _runtime_fixture(tmp_path)
        try:
            request = _request(ingest_id)
            request.options.frequencies_hz = [100.0, 20_000.0]
            job_id = await runtime.submit(request)
            row = runtime.store.get_job_row(job_id)
            assert row is not None
            assert row["config_summary_json"]["formula_type"] == "cad-import"
            assert "global_frequency_caveat" not in row["task_metadata"]["imported_geometry"]
            assert runtime.store.get_mesh_artifact(job_id).startswith("$MeshFormat")
            serialized = runtime._serialize_job(row)
            assert serialized["design_availability"]["source"] == "cad-import"
            assert serialized["design_availability"]["reopenable"] is False
            assert serialized["design_availability"]["reason_code"] == "imported_geometry"
            assert serialized["design_availability"]["reason"] == (
                "Solved from a Fusion return; there are no WG parameters to edit."
            )
            runtime.store.mutate_job_metadata(job_id, {"imported_geometry": {
                **row["task_metadata"]["imported_geometry"], "anchor_design_id": "design-anchor",
            }})
            anchored = runtime._serialize_job(runtime.store.get_job_row(job_id))
            assert anchored["design_availability"] == serialized["design_availability"]
            assert serialized["cad_setup"] == row["config_json"]["geometry"]
            assert serialized["cad_provenance"] is None
            assert "cad" not in row["task_metadata"]
            assert _replay_request(row).model_dump(mode="json") == SolveRequest.model_validate(
                row["config_json"]
            ).model_dump(mode="json")
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_legacy_imported_job_recovers_project_provenance_from_ingest(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        runtime, _first_ingest_id, record = await _runtime_fixture(tmp_path)
        cad_store = runtime.cadlink_store
        assert cad_store is not None
        saved = cad_store.save(
            requested=None,
            design_hash="sha256:" + "d" * 64,
            filename="Tritonia-V.cfg",
            snapshot_builder=lambda _identity: "legacy snapshot",
        )
        identity = saved["identity"]
        cad_store.record_lineage_cad_names(
            identity.lineage_id,
            bundle_stem="Tritonia-V",
            archive_stem="Tritonia-V-project",
        )

        def build(ingest_id: str, created_at: str) -> str:
            return json.dumps({
                **record,
                "ingest_id": ingest_id,
                "created_at": created_at,
                "anchor": {
                    **record["anchor"],
                    "design_id": identity.design_id,
                },
                "document": {
                    "name": "Tritonia V",
                    "return_state_hash": "sha256:return-state",
                },
            })

        ingest = cad_store.allocate_ingest(
            manifest_sha256=MANIFEST_SHA,
            artifact_sha256=ARTIFACT_SHA,
            record_builder=build,
        )
        try:
            job_id = await runtime.submit(_request(str(ingest["ingest_id"])))
            runtime.store.mutate_job_metadata(job_id, {
                # This is the shape written by the affected historical jobs.
                "imported_geometry": {
                    "ingest_id": ingest["ingest_id"],
                    "anchor_design_id": identity.design_id,
                },
            })

            item = await runtime.get_job(job_id)

            assert item["cad_source"] == {
                "ingest_id": ingest["ingest_id"],
                # Resolved from the ingest's model, as the record files it.
                "model_id": identity.lineage_id,
                # A run from before setup revisions were recorded names none.
                "setup_revision_id": None,
                "design_id": identity.design_id,
                "lineage_id": identity.lineage_id,
                "archive_stem": "Tritonia-V-project",
                "manifest_sha256": MANIFEST_SHA,
                "transformed_geometry_hash": record.get("transformed_geometry_hash"),
                "solve_model_sha256": record.get("solve_model_sha256"),
                "document_name": "Tritonia V",
                "return_state_hash": "sha256:return-state",
                "identity": None,
                # A historical job recorded no domain decision: it states none.
                "domain_decision": None,
            }
            assert item["cad_setup"] == runtime.store.get_job_row(job_id)[
                "config_json"
            ]["geometry"]
            assert (
                JobStatusResponse.model_validate(item).cad_source.lineage_id
                == identity.lineage_id
            )
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_imported_run_retains_versioned_instance_body_transform_source_and_drive_provenance(
    tmp_path: Path,
) -> None:
    class IdentityEngine:
        name = "metal"

        async def run(self, *_args: Any, **_kwargs: Any) -> EngineRunResult:
            return EngineRunResult(
                results={
                    "frequencies": [],
                    "channels": {
                        "left": {"frequencies": [], "metadata": {"drive_channel_id": "left"}},
                        "right": {"frequencies": [], "metadata": {"drive_channel_id": "right"}},
                    },
                    "channel_order": ["left", "right"],
                    "metadata": {},
                }
            )

    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(
            tmp_path, _identity_record_changes()
        )
        runtime.engine_registry = _AlwaysRegistry(IdentityEngine())  # type: ignore[assignment]
        try:
            job_id = await runtime.submit(_request(ingest_id))
            await runtime.wait_idle()
            row = runtime.store.get_job_row(job_id)
            assert row["status"] == "complete", row.get("error_message")
            identity = row["task_metadata"]["imported_geometry"]["identity"]
            assert identity["schema_version"] == 1
            assert identity["selected_instance_id"] == "instance-a"
            assert identity["instances"][1]["body_object_ids"] == ["body-b"]
            assert identity["instances"][1]["assembly_from_link"][3] == [0.0, 0.0, 0.0, 1.0]
            assert identity["drive_channels"] == [
                {
                    "drive_channel_id": "left",
                    "source_ids": ["source-a", "source-b"],
                    "instance_ids": ["instance-a"],
                },
                {
                    "drive_channel_id": "right",
                    "source_ids": ["source-c"],
                    "instance_ids": ["instance-b"],
                },
            ]
            assert runtime._serialize_job(row)["cad_source"]["identity"] == identity
            assert runtime._serialize_job(row)["cad_source"]["transformed_geometry_hash"] == record.get("transformed_geometry_hash")
            assert runtime._serialize_job(row)["cad_source"]["solve_model_sha256"] == record.get("solve_model_sha256")
            results = await runtime.get_results(job_id)
            assert results["provenance"]["cad_identity"] == identity
            assert results["channels"]["left"]["metadata"]["cad_identity"] == identity
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_submission_refuses_a_contradictory_cad_source_owner(tmp_path: Path) -> None:
    async def scenario() -> None:
        changes = _identity_record_changes()
        changes["sources"][0]["instance_id"] = "instance-b"
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, changes)
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "cad_identity_invalid"
            assert "saved copy of this model" in str(caught.value)
            assert runtime.store.list_jobs()[1] == 0
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.slow
def test_current_report_acknowledgement_and_imported_retry(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            {"findings": [{"id": "finding-a", "blocking": True}]},
        )
        runtime.engine_registry = _AlwaysRegistry(_HoldingEngine())  # type: ignore[assignment]
        try:
            request = _request(
                ingest_id,
                acknowledged_findings=[f"{REPORT_SHA}:finding-a"],
            )
            source_id = await runtime.submit(request)
            retry_id = await runtime.retry(source_id)
            retried = runtime.store.get_job_row(retry_id)
            assert retried["parent_job_id"] == source_id
            assert retried["config_json"]["geometry"]["ingest_id"] == ingest_id
            assert retried["config_json"]["geometry"]["acknowledged_findings"] == [
                f"{REPORT_SHA}:finding-a"
            ]
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def _unlinked_changes(axis: str | None = "+z") -> dict[str, Any]:
    """A record prepared from a return with no WG instance (CAD-authored)."""

    from server.cadlink.interpretation.solver_frame import CONTRACT, frame_matrix

    normalisation: dict[str, Any] = {
        "anchor_instance_id": None,
        "assembly_frame_is_solver_frame": axis in (None, "+z"),
        "matrix": frame_matrix(axis or "+z").tolist(),
    }
    if axis is not None:
        normalisation["solver_frame"] = {
            "contract": CONTRACT,
            "axis": axis,
            "requirement": {"contract": CONTRACT, "export_frame": "root-component"},
            "allowed_axes": ["+z", "-z", "+x", "-x", "+y", "-y"],
            "matrix": frame_matrix(axis).tolist(),
        }
    return {
        "anchor": {
            "instance_id": None,
            "design_id": None,
            "throat_frame": {
                "axis": [0.0, 0.0, 1.0],
                "origin_m": [0.0, 0.0, 0.0],
                "u": [1.0, 0.0, 0.0],
                "v": [0.0, 1.0, 0.0],
                "mouth_center_m": [0.0, 0.0, 0.0],
                "source_center_m": [0.0, 0.0, 0.0],
            },
        },
        "normalisation": normalisation,
        "project": {"lineage_id": "wgl_cad_authored"},
        "freshness": {
            "verdict": "unlinked",
            "instances": [],
            "finding_id": "unlinked-mode",
        },
        "findings": [
            {
                "id": "unlinked-mode",
                "kind": "freshness",
                "blocking": False,
                "verdict": "unlinked",
            }
        ],
    }


def test_unlinked_freshness_finding_does_not_block_a_confirmed_frame(tmp_path: Path) -> None:
    """The unlinked finding stays informational; the confirmed frame is the gate."""

    from server.cadlink.intake.readings import confirm_frame

    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, _unlinked_changes())
        try:
            confirm_frame(runtime.cadlink_store, {**record, "ingest_id": ingest_id}, "+z")
            job_id = await runtime.submit(_request(ingest_id))
            assert runtime.store.get_job_row(job_id) is not None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_an_unlinked_record_with_no_confirmed_frame_is_refused_at_submission(
    tmp_path: Path,
) -> None:
    """``/api/solve`` and every other submission meet the frame gate.

    A record nobody chose an axis for and WG never decided one for (no
    preparation stored a decision) is still refused: the gate reads a recorded
    answer, it never invents one. A Fusion preparation always records one, so
    its submissions never meet this (see the next test).
    """

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes())
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "frame_confirmation_required"
            _assert_prepare_again(str(caught.value))
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_a_record_whose_axis_its_reduced_domain_cannot_use_is_refused_as_the_design(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never "confirm the frame again": the whole model is needed (``reduced_axis_not_allowed``)."""

    from server.jobs.runtime import core

    monkeypatch.setattr(core, "frame_axis_not_allowed", lambda _store, _record, _suggestion: "+y")

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes())
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "reduced_axis_not_allowed"
            message = str(caught.value)
            assert "cannot be solved along its radiation axis (+y)" in message
            assert message.endswith("Send the whole model from Fusion.")
            # The user's sentence, never prefixed with its reason code.
            assert not message.startswith("reduced_axis_not_allowed")
            assert "frame_confirmation_required" not in message
            assert "+y" in caught.value.details["statement"]
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def _assert_prepare_again(message: str) -> None:
    """A submission that shows no axis is never asked to choose one."""

    words = message.split("frame_confirmation_required: ", 1)[-1]
    assert "Prepare it again" in words
    assert "choose" not in words.lower() and "confirm" not in words.lower()


def test_a_record_an_earlier_build_prepared_on_a_fallback_is_prepared_again_calmly(tmp_path: Path) -> None:
    """Unreleased frame-infer-v3 builds meshed along a weak fallback without storing it.

    A retry or restart of such a run has no recorded decision: it is refused
    with "prepare it again", never with a frame question.
    """

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes("-z"))
        runtime.cadlink_store.record_frame_suggestion(
            MANIFEST_SHA, "frame-infer-v3",
            {"status": "ask", "axis": None, "reasonCode": "sources-not-visible"}, ingest_id,
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "frame_confirmation_required"
            _assert_prepare_again(str(caught.value))
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("axis", ["+z", "-x"])
@pytest.mark.parametrize("provenance", ["automatic", "automatic-fallback"])
def test_the_frame_decision_stored_at_preparation_admits_submission_and_retry(
    tmp_path: Path, axis: str, provenance: str
) -> None:
    """One recorded decision: submission and retry read it, with no frame question.

    Nothing is re-derived from a survey cache keyed by algorithm version, so a
    later algorithm, a weak verdict or no verdict at all changes nothing.
    """

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes(axis))
        runtime.cadlink_store.record_frame_decision(
            ingest_id, {"axis": axis, "provenance": provenance, "reasonCode": "evidence-weak"}
        )
        runtime.cadlink_store.record_frame_suggestion(
            MANIFEST_SHA, "frame-infer-v9", {"status": "automatic", "axis": "+y"}, ingest_id
        )
        try:
            source_id = await runtime.submit(_request(ingest_id))
            assert runtime.store.get_job_row(source_id) is not None
            # A retry or restart revalidates the same record through the same
            # gate (``_validate_imported_submission``), reading the same decision.
            again = await runtime._validate_imported_submission(_request(ingest_id))
            assert again.record["ingest_id"] == ingest_id
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_a_decision_for_another_axis_than_the_record_was_meshed_in_is_refused(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes("+z"))
        runtime.cadlink_store.record_frame_decision(ingest_id, {"axis": "-x", "provenance": "automatic"})
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "frame_confirmation_required"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def _released_035_changes(axis: str) -> dict[str, Any]:
    """A record as released 0.3.5 prepared it: its own solver frame and matrix.

    0.3.5's ``record_solver_frame`` (contract v2, the resolved up and the
    ``spec_matrix`` of that frame), the matrix it meshed in, and the
    ``frame-infer-v1`` survey it cached.
    """

    from server.cadlink.interpretation.solver_frame import CONTRACT_V2, frame_spec, spec_matrix

    spec = frame_spec(axis, {})
    matrix = spec_matrix(spec).tolist()
    changes = _unlinked_changes(axis)
    changes["normalisation"] = {
        **changes["normalisation"],
        "assembly_frame_is_solver_frame": False,
        "matrix": matrix,
        "solver_frame": {
            "contract": CONTRACT_V2,
            "axis": axis,
            "up": spec["up"],
            "up_source": spec["up_source"],
            "document_up": spec.get("document_up"),
            "requirement": {"contract": CONTRACT_V2, "export_frame": "root-component", "document_up": None},
            "allowed_axes": ["+z", "-z", "+x", "-x", "+y", "-y"],
            "matrix": matrix,
        },
    }
    return changes


@pytest.mark.parametrize("algorithm", ["frame-infer-v1", "frame-infer-v2"])
@pytest.mark.parametrize(("status", "admitted"), [("automatic", True), ("ask", False)])
def test_a_run_prepared_under_frame_infer_v2_keeps_its_confident_axis(
    tmp_path: Path, status: str, admitted: bool, algorithm: str
) -> None:
    """Prepared before decisions were stored, along a confident automatic -x.

    ``frame-infer-v1`` is released 0.3.5's survey, with the record 0.3.5
    wrote; ``frame-infer-v2`` an earlier dev build's. Retry and restart read
    that survey's own cached verdict for its snapshot, never the current
    algorithm's (which has no entry), so no frame question appears. A weak
    verdict was never solved automatically and still is not.
    """

    changes = _released_035_changes("-x") if algorithm == "frame-infer-v1" else _unlinked_changes("-x")

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, changes)
        runtime.cadlink_store.record_frame_suggestion(
            MANIFEST_SHA, algorithm,
            {"status": status, "axis": "-x" if status == "automatic" else None}, ingest_id,
        )
        try:
            if admitted:
                job_id = await runtime.submit(_request(ingest_id))
                assert runtime.store.get_job_row(job_id) is not None
                again = await runtime._validate_imported_submission(_request(ingest_id))
                assert again.record["ingest_id"] == ingest_id
            else:
                with pytest.raises(ImportedSolveRefusal) as caught:
                    await runtime.submit(_request(ingest_id))
                assert caught.value.reason_code == "frame_confirmation_required"
                _assert_prepare_again(str(caught.value))
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_a_legacy_unlinked_record_is_refused_even_when_the_project_confirmed(
    tmp_path: Path,
) -> None:
    from server.cadlink.interpretation.solver_frame import CONTRACT

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, _unlinked_changes(axis=None))
        runtime.cadlink_store.record_frame_confirmation(
            "lineage:wgl_cad_authored",
            {"contract": CONTRACT, "export_frame": "root-component"},
            "+z",
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "frame_confirmation_required"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.slow
def test_retrying_an_unlinked_job_after_the_frame_changed_is_refused(tmp_path: Path) -> None:
    from server.cadlink.intake.readings import confirm_frame

    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, _unlinked_changes("+y"))
        engine = _HoldingEngine()
        runtime.engine_registry = _AlwaysRegistry(engine)  # type: ignore[assignment]
        stored = {**record, "ingest_id": ingest_id}
        try:
            confirm_frame(runtime.cadlink_store, stored, "+y")
            source_id = await runtime.submit(_request(ingest_id))
            await asyncio.wait_for(engine.started.wait(), timeout=30)
            confirm_frame(runtime.cadlink_store, stored, "-x")
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.retry(source_id)
            assert caught.value.reason_code == "frame_confirmation_required"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_a_queued_unlinked_job_runs_in_its_own_frame_after_a_later_confirmation(
    tmp_path: Path,
) -> None:
    """Execution never re-reads confirmations: a queued job keeps the axis it was submitted in."""

    from server.cadlink.interpretation.solver_frame import frame_matrix
    from server.cadlink.intake.readings import confirm_frame

    gate = asyncio.Event()
    seen: list[dict[str, Any]] = []

    class GatedEngine:
        name = "metal"

        async def run(
            self,
            _request: SolveRequest,
            *,
            cancel_cb: Any,
            stage_cb: Any,
            imported_record: dict[str, Any],
            artifact_cb: Any = None,
            **_port_kwargs,
        ) -> EngineRunResult:
            seen.append(imported_record["normalisation"])
            if len(seen) == 1:
                await gate.wait()
            return EngineRunResult(
                results={
                    "channels": {"left": {}, "right": {}},
                    "channel_order": ["left", "right"],
                    "metadata": {},
                },
                msh_text=imported_record["_execution_msh_text"],
                mesh_stats={"triangle_count": 3},
            )

    async def scenario() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, _unlinked_changes("+y"))
        runtime.engine_registry = _AlwaysRegistry(GatedEngine())  # type: ignore[assignment]
        stored = {**record, "ingest_id": ingest_id}
        try:
            confirm_frame(runtime.cadlink_store, stored, "+y")
            first = await runtime.submit(_request(ingest_id))
            queued = await runtime.submit(_request(ingest_id))
            # The frame is confirmed again, elsewhere, while the second job waits.
            confirm_frame(runtime.cadlink_store, stored, "-x")
            gate.set()
            rows = []
            for job_id in (first, queued):
                for _ in range(300):
                    row = runtime.store.get_job_row(job_id)
                    if row["status"] in {"complete", "error"}:
                        break
                    await asyncio.sleep(0.01)
                rows.append(row)
            return rows, list(seen)
        finally:
            await runtime.shutdown()

    rows, frames = asyncio.run(scenario())

    assert [row["status"] for row in rows] == ["complete", "complete"], [
        row.get("error_message") for row in rows
    ]
    assert len(frames) == 2
    for frame in frames:
        assert frame["solver_frame"]["axis"] == "+y"
        assert frame["matrix"] == frame_matrix("+y").tolist()


def test_a_linked_record_is_not_gated_by_any_frame_confirmation(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path)
        try:
            job_id = await runtime.submit(_request(ingest_id))
            assert runtime.store.get_job_row(job_id) is not None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_missing_ingestion_record_is_typed(tmp_path: Path) -> None:
    async def scenario() -> None:
        runtime = JobRuntime(
            JobStore(tmp_path / "jobs.db"),
            engine_registry=_PausedRegistry(),  # type: ignore[arg-type]
            cadlink_store=CadLinkStore(tmp_path / "cadlink.db"),
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request("wgi_" + "0" * 26))
            assert caught.value.reason_code == "ingest_not_found"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
def test_skipped_sources_must_be_optional(tmp_path: Path, required: bool) -> None:
    async def scenario() -> None:
        sources = [
            {"id": "source-a", "required": True},
            {"id": "source-b", "required": True},
            {"id": "source-c", "required": required},
        ]
        mesh_sizes = {
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {"source-a": 3.0, "source-b": 3.0},
        }
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            {
                "sources": sources,
                "skipped_source_ids": ["source-c"],
                "mesh_sizes": mesh_sizes,
            },
        )
        geometry = _geometry(ingest_id)
        geometry["drive_channels"] = [
            {"id": "left", "source_ids": ["source-a", "source-b"]}
        ]
        geometry["mesh"] = mesh_sizes
        geometry["skipped_source_ids"] = ["source-c"]
        request = SolveRequest.model_validate(
            {
                "geometry": geometry,
                "options": {
                    "engine": "metal",
                    "frequencies_hz": [100, 1000],
                    "polar_config": {"angle_range": [-180, 180, 37]},
                },
            }
        )
        try:
            if required:
                with pytest.raises(ImportedSolveRefusal) as caught:
                    await runtime.submit(request)
                assert caught.value.reason_code == "required_source_skipped"
            else:
                job_id = await runtime.submit(request)
                assert runtime.store.get_mesh_artifact(job_id) is not None
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("evidence", [
    {"fem_air_volumes": [{"file": "fem/air.step"}], "fem_regions": []},
    {"fem_air_volumes": [], "fem_regions": [{"region_id": "rear-chamber"}]},
    {"fem_air_volumes": [{"required": False}], "fem_regions": [{"region_id": "rear-chamber"}]},
    {"fem_air_volumes": [{"required": True}], "fem_regions": [{"region_id": "rear-chamber"}]},
], ids=["required-volume", "region-only", "region-with-optional-volume", "region-with-required-volume"])
def test_required_fem_volume_needs_exterior_only_override(tmp_path: Path, evidence) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            {"evidence": evidence},
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "fem_required"
            if evidence.get("fem_regions"):
                assert "FEM regions" in str(caught.value)
            if any(volume.get("required", True) for volume in evidence.get("fem_air_volumes", [])):
                assert "required FEM air volumes" in str(caught.value)
            message = " ".join(str(caught.value).split())
            remedy = ("Send the return again so WG can prepare its FEM regions" if evidence.get("fem_regions")
                      else "Declare these volumes as FEM regions with the Waveguide Generator add-in in Fusion and send again")
            assert f"{remedy}, or choose exterior-only to solve without the FEM air." in message
            request = _request(ingest_id, exterior_only=True)
            assert await runtime.submit(request)
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def _legacy_fem_record_changes(tmp_path: Path, monkeypatch) -> dict[str, Any]:
    from server.cadlink.intake.ingest import retain_snapshot
    from server.cadlink.wgreturn import read_wgreturn
    from server.tests.test_fem_regions_gate import _fem_bundle

    monkeypatch.setenv("WG2_FEM_REGIONS", "1")
    original = _fem_bundle(tmp_path / "returns")
    bundle = read_wgreturn(original)
    retained = retain_snapshot(original, tmp_path / "data")
    return {
        "evidence": {"fem_air_volumes": []},
        "bundle_store_path": retained["retained_path"],
        "manifest_sha256": bundle.manifest_sha256,
    }


@pytest.mark.parametrize("exterior_only", [False, True])
def test_legacy_fem_record_without_retained_manifest_refuses_submission(
    tmp_path: Path, exterior_only,
) -> None:
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, {
            "evidence": {"fem_air_volumes": []},
        })
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id, exterior_only=exterior_only))
            assert caught.value.reason_code == "ingest_record_incomplete"
            assert "re-ingest this return" in str(caught.value)
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded-regions", "retained-manifest"])
def test_recovered_fem_job_is_refused_before_engine_fetch(tmp_path: Path, monkeypatch, legacy) -> None:
    calls = []

    class UnreachableRegistry(_PausedRegistry):
        async def get_engine(self, name):
            calls.append(name)
            raise AssertionError("a recovered FEM refusal must precede engine fetch")

    async def scenario() -> None:
        changes = _legacy_fem_record_changes(tmp_path, monkeypatch) if legacy else {
            "evidence": {"fem_air_volumes": [], "fem_regions": [{"region_id": "rear-chamber"}]},
        }
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, changes)
        request = _request(ingest_id, manifest_sha256=record["manifest_sha256"])
        try:
            with pytest.raises(ImportedSolveRefusal) as submitted:
                await runtime.submit(request)
            assert submitted.value.reason_code == "fem_required"
        finally:
            await runtime.shutdown()

        # Bypass submission as a persisted queued row from the earlier build does.
        recovered = JobRuntime(
            JobStore(tmp_path / "jobs.db"),
            engine_registry=UnreachableRegistry(),
            cadlink_store=CadLinkStore(tmp_path / "cadlink.db"),
        )
        now = datetime.now(timezone.utc).isoformat()
        recovered.store.initialize()
        recovered.store.create_job({
            "id": "fem-queued", "status": "queued", "created_at": now,
            "updated_at": now, "queued_at": now,
            "config_json": request.model_dump(mode="json"), "config_summary_json": {},
            "task_metadata": {"symmetry": {"resolved_quadrants": 1234}},
            "progress": 0, "has_results": False, "has_mesh_artifact": False,
            "stage": "queued", "stage_message": "Queued",
        }, initial_event=("queued", {"status": "queued"}))
        try:
            await recovered.start()
            await recovered.wait_idle()
            row = recovered.store.get_job_row("fem-queued")
            assert row["status"] == "error"
            assert row["error_message"] == str(submitted.value)
            assert row["has_results"] is False
            assert calls == []
            events = recovered.store.replay_events(0)
            failed = [event for event in events if event["type"] == "failed"]
            assert len(failed) == 1
            assert failed[0]["payload"]["message"] == str(submitted.value)
        finally:
            await recovered.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True], ids=["recorded-regions", "retained-manifest"])
def test_exterior_only_result_records_ignored_fem_regions(tmp_path: Path, monkeypatch, legacy) -> None:
    class ExteriorEngine:
        name = "metal"

        async def run(self, *_args, **_kwargs):
            return EngineRunResult(results={
                "frequencies": [], "metadata": {}, "channels": {
                    "left": {"frequencies": [], "metadata": {"drive_channel_id": "left"}},
                    "right": {"frequencies": [], "metadata": {"drive_channel_id": "right"}},
                }, "channel_order": ["left", "right"],
            })

    async def scenario() -> None:
        changes = _legacy_fem_record_changes(tmp_path, monkeypatch) if legacy else {
            "evidence": {"fem_air_volumes": [], "fem_regions": [{"region_id": "rear-chamber"}]},
        }
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, changes)
        runtime.engine_registry = _AlwaysRegistry(ExteriorEngine())
        try:
            job_id = await runtime.submit(_request(ingest_id, exterior_only=True, manifest_sha256=record["manifest_sha256"]))
            await runtime.wait_idle()
            row = runtime.store.get_job_row(job_id)
            assert row["status"] == "complete", row.get("error_message")
            metadata = (await runtime.get_results(job_id))["metadata"]
            assert metadata["exterior_only"] is True
            assert metadata["fem_exclusion"] == {
                "excluded": True, "declared_volume_count": 0, "declared_region_count": 1,
                "region_ids": ["rear-chamber"], "reason": "Phase 2 exterior_only override",
            }
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("evidence", [None, "invalid", ["invalid"], {
    "fem_air_volumes": [], "fem_regions": [{}, None, "invalid", {"region_id": "rear-chamber"}],
}], ids=["null", "string", "list", "missing-region-id"])
def test_malformed_fem_evidence_does_not_crash_result_metadata(tmp_path: Path, evidence) -> None:
    class ExteriorEngine:
        name = "metal"

        async def run(self, *_args, imported_record, **_kwargs):
            # Exercise the metadata seam after a full solve with malformed evidence.
            imported_record["evidence"] = evidence
            return EngineRunResult(results={
                "frequencies": [], "metadata": {}, "channels": {
                    "left": {"frequencies": [], "metadata": {"drive_channel_id": "left"}},
                    "right": {"frequencies": [], "metadata": {"drive_channel_id": "right"}},
                }, "channel_order": ["left", "right"],
            })

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path)
        runtime.engine_registry = _AlwaysRegistry(ExteriorEngine())
        try:
            job_id = await runtime.submit(_request(ingest_id, exterior_only=True))
            await runtime.wait_idle()
            row = runtime.store.get_job_row(job_id)
            assert row["status"] == "complete", row.get("error_message")
            metadata = (await runtime.get_results(job_id))["metadata"]
            if isinstance(evidence, dict):
                assert metadata["fem_exclusion"]["region_ids"] == ["rear-chamber"]
            else:
                assert "fem_exclusion" not in metadata
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mutate_request", "record_changes", "reason"),
    [
        (
            lambda value, _record: value.geometry.__setattr__("skipped_source_ids", ["unknown"]),
            {}, "unknown_skipped_source",
        ),
        (
            lambda value, _record: (
                value.geometry.__setattr__("skipped_source_ids", ["source-a"]),
                value.geometry.drive_channels[0].source_ids.remove("source-a"),
                value.geometry.mesh.source_size_mm.pop("source-a"),
            ),
            {}, "required_source_skipped",
        ),
        (lambda _value, _record: None, {"mesh_sizes": None}, "ingest_record_incomplete"),
        (lambda _value, _record: None, {"identity": []}, "cad_identity_invalid"),
        (lambda _value, _record: None, {"identity": {"schema_version": 99}}, "cad_identity_unsupported"),
        (lambda _value, _record: None, _unlinked_changes(), "frame_confirmation_required"),
        (
            lambda value, _record: value.geometry.__setattr__("manifest_sha256", "sha256:" + "9" * 64),
            {},
            "ingest_sha_mismatch",
        ),
        (
            lambda value, _record: value.geometry.__setattr__(
                "acknowledged_findings", ["sha256:" + "8" * 64 + ":finding-a"]
            ),
            {"findings": [{"id": "finding-a", "blocking": True}]},
            "unacknowledged_findings",
        ),
        (
            lambda value, _record: value.options.__setattr__("engine", "bempp"),
            {},
            "imported_engine_unsupported",
        ),
        (
            lambda _value, _record: None,
            {"infinite_baffle": True},
            "imported_infinite_baffle_unsupported",
        ),
        (
            lambda value, _record: value.options.polar_config.__setattr__(
                "inclination", 30.0
            ),
            {},
            "imported_diagonal_inclination_unsupported",
        ),
        (
            lambda value, _record: value.options.__setattr__("engine", "dryrun"),
            {},
            "imported_engine_unsupported",
        ),
        (
            lambda value, _record: value.geometry.mesh.__setattr__(
                "rigid_size_mm", 9.0
            ),
            {},
            "mesh_sizes_mismatch",
        ),
        (
            lambda value, _record: value.options.__setattr__("symmetry", "full"),
            {},
            "imported_symmetry_mismatch",
        ),
        (
            lambda _value, _record: None,
            {"sources": None},
            "ingest_record_incomplete",
        ),
        (
            lambda _value, _record: None,
            {"skipped_source_ids": ["source-c"]},
            "skipped_sources_mismatch",
        ),
        (
            lambda _value, _record: None,
            {
                "sources": [
                    {"id": "source-a", "required": True},
                    {"id": "source-b", "required": True},
                    {"id": "source-c", "required": False},
                    {"id": "source-d", "required": True},
                ]
            },
            "drive_source_coverage",
        ),
        (
            lambda _value, record: Path(record["mesh_store_path"]).unlink(),
            {},
            "ingest_mesh_unavailable",
        ),
        (
            lambda _value, record: Path(record["mesh_store_path"]).write_text(
                "corrupt", encoding="utf-8"
            ),
            {},
            "ingest_mesh_unavailable",
        ),
    ],
)
def test_imported_submit_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate_request: Any,
    record_changes: dict[str, Any],
    reason: str,
) -> None:
    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, record_changes)
        runtime.engine_registry = _AlwaysRegistry(SimpleNamespace(name="metal"))
        try:
            request = _request(ingest_id)
            mutate_request(request, record)
            # Neither a refused plan nor a refused submit may compose provenance.
            async def unexpected_allocation(*args, **kwargs):
                pytest.fail("refusal must precede archive and job composition")
            monkeypatch.setattr(runtime, "_prepare_imported_submission", unexpected_allocation)
            planning_error = None
            try:
                plan = await runtime.plan_imported(request)
            except (ImportedSolveRefusal, EngineUnavailableError) as exc:
                planning_error = exc
            with pytest.raises((ImportedSolveRefusal, EngineUnavailableError)) as caught:
                await runtime.submit(request)
            if planning_error is not None:
                assert type(planning_error) is type(caught.value)
                assert str(planning_error) == str(caught.value)
                assert planning_error.details == caught.value.details
            else:
                assert plan["engine"] is None
                assert plan["reason"] == str(caught.value)
                assert plan["readiness"] == caught.value.details.get("blocker")
            assert runtime.store.list_jobs()[1] == 0
            app = FastAPI()
            app.include_router(create_jobs_router(runtime))
            body = request.model_dump(mode="json")
            status, planned = await _asgi_post(app, "/api/solve/imported-plan", body)
            submitted_status, submitted = await _asgi_post(app, "/api/solve", body)
            assert submitted_status in {422, 503}
            if status == 200:
                assert planned["engine"] is None
                assert planned["reason"] == submitted["detail"]
            else:
                assert status == submitted_status
                assert planned["detail"] == submitted["detail"]
            assert runtime.store.list_jobs()[1] == 0
            if reason == "imported_engine_unsupported":
                assert caught.value.blocker.engine == request.options.engine
            else:
                assert caught.value.reason_code == reason
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_z0_cut_refuses_at_submit_and_solver_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def submit_scenario() -> tuple[SolveRequest, dict[str, Any]]:
        runtime, ingest_id, record = await _runtime_fixture(
            tmp_path, {"symmetry": {"cut_planes": ["z0"]}}
        )
        try:
            with pytest.raises(ImportedSolveRefusal) as caught:
                await runtime.submit(_request(ingest_id))
            assert caught.value.reason_code == "imported_symmetry_unsupported"
            return _request(ingest_id), record
        finally:
            await runtime.shutdown()

    request, record = asyncio.run(submit_scenario())
    record["symmetry"] = {"cut_planes": ["z0"]}
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    with pytest.raises(ImportedSymmetryUnsupportedError, match="z0"):
        metal.solve_imported_metal_from_msh_text("msh", request, record)


def _native_result() -> SimpleNamespace:
    frequencies = np.asarray([100.0, 200.0])
    return SimpleNamespace(
        frequencies_hz=frequencies,
        observation_angles_deg=np.asarray([-180.0, 0.0, 180.0]),
        observation_planes=["horizontal"],
        pressure_complex=np.ones((2, 1, 3), dtype=np.complex128) * 20.0e-6,
        directivity_db=np.zeros((2, 1, 3)),
        impedance=np.ones(2, dtype=np.complex128) * (1j * REFERENCE_RHO_C),
        solver_log=[],
        timings={},
        native_diagnostics=[],
    )


@pytest.mark.parametrize(
    "wrap_source_result",
    [False, True],
    ids=["single-source-fast-path", "multi-source-wrapper"],
)
def test_single_channel_imported_stream_accepts_metal_entry_shapes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wrap_source_result: bool,
) -> None:
    streamed: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))

    def solve_multi(
        _mesh: str,
        sources: list[dict[int, complex]],
        config: Any,
        frequencies_hz: list[float] | None = None,
    ) -> list[SimpleNamespace]:
        assert sources == [{101: 1.0 + 0.0j}]
        assert frequencies_hz == [100.0, 200.0]
        complete = _native_result()
        source_entry = {
            "observation_angles_deg": complete.observation_angles_deg,
            "observation_planes": complete.observation_planes,
            "observation_pressure_complex": complete.pressure_complex[0],
            "observation_directivity_db": complete.directivity_db[0],
            "impedance": complete.impedance[0],
        }
        entry = {"source_results": [source_entry]} if wrap_source_result else source_entry
        assert config.on_frequency_result(0, 100.0, entry) is True
        return [complete]

    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    request = _request(
        "wgi_" + "0" * 26,
        drive_channels=[{"id": "left", "source_ids": ["source-a"]}],
        mesh={
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {"source-a": 3.0},
        },
    )
    request.options.frequencies_hz = [100.0, 200.0]
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")

    response = metal.solve_imported_metal_from_msh_text(
        "msh",
        request,
        _roled_record(mesh_path),
        result_callback=lambda index, result: streamed.append((index, result)),
    )

    assert response["result_kind"] == "multi_channel"
    assert response["channel_order"] == ["left"]
    assert response["channels"]["left"]["metadata"]["role"] == "HF"
    assert len(streamed) == 1
    assert streamed[0][0] == 0
    provisional = streamed[0][1]
    assert provisional["result_kind"] == "multi_channel"
    assert provisional["channel_order"] == ["left"]
    assert list(provisional["channels"]) == ["left"]
    # A live frame is labelled the same way the finished channel is.
    assert provisional["channels"]["left"]["metadata"]["role"] == "HF"
    assert provisional["channels"]["left"]["metadata"]["source_labels"] == ["HF throat"]


def test_multi_source_orchestration_uses_channel_bases_and_anchor_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )

    def config(**kwargs: Any) -> SimpleNamespace:
        captured["config"] = kwargs
        return SimpleNamespace(**kwargs)

    def solve_multi(
        _mesh: str,
        sources: list[dict[int, complex]],
        _config: Any,
        frequencies_hz: list[float] | None = None,
    ) -> list[SimpleNamespace]:
        captured["sources"] = sources
        captured["frequencies_hz"] = frequencies_hz
        results = [_native_result() for _ in sources]
        for index, result in enumerate(results, start=1):
            result.surface_pressure_complex = np.full(
                (2, 3), complex(index, -index), dtype=np.complex128
            )
            result.surface_neumann_complex = np.full(
                (2, 3), complex(-index, index), dtype=np.complex128
            )
        return results

    monkeypatch.setattr(metal, "native_config", config)
    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    monkeypatch.setattr(
        engine_run,
        "build_solver_mesh",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("imported jobs must never rebuild geometry")
        ),
    )
    request = _request("wgi_" + "0" * 26)
    request.options.frequencies_hz = [100.0, 200.0]
    request.geometry.drive_channels[1].motion = "axial"
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(AXIAL_MSH, encoding="utf-8")
    record = _record(mesh_path)
    record["mesh"]["stats"]["vertex_count"] = 3

    async def run() -> EngineRunResult:
        return await metal.MetalEngine().run(
            request,
            cancel_cb=lambda: None,
            stage_cb=lambda *_args: None,
            imported_record=record,
        )

    outcome = asyncio.run(run())
    response = outcome.results

    assert captured["sources"] == [
        {101: 1.0 + 0.0j, 102: 1.0 + 0.0j},
        {103: 1.0 + 0.0j},
    ]
    assert captured["config"]["frame_override"].origin.tolist() == [0.0, 0.08, 0.0]
    assert captured["config"]["native_symmetry_plane"] == "yz"
    assert set(captured["config"]["source_velocity_profiles"]) == {101, 102, 103}
    assert isinstance(captured["config"]["source_velocity_profiles"][103], metal.AxialProfile)
    # Each axial source moves along its own resolved axis; a normal channel's
    # sources carry none, and the legacy frame-axis rule is never asked for.
    assert captured["config"]["source_axes"] == {103: (0.0, 0.0, 1.0)}
    right = response["channels"]["right"]["metadata"]
    assert right["axial_contract"] == "per-source-axis-v2"
    assert right["source_axes"][0]["snapped_to"] == "+z"
    assert "axial_contract" not in response["channels"]["left"]["metadata"]
    assert response["channel_order"] == ["left", "right"]
    assert set(response["channels"]) == {"left", "right"}
    assert response["result_kind"] == "multi_channel"
    assert response["result_contract_version"] == 2
    assert response["metadata"]["result_contract_version"] == 2
    assert "impedance" not in response["channels"]["left"]
    assert response["channels"]["left"]["metadata"]["impedance_omitted"] == (
        "multi-source channel: per-patch impedance is not a channel impedance"
    )
    assert "impedance" in response["channels"]["right"]
    assert response["metadata"]["observation_origin_effective"] == "throat"
    assert response["metadata"]["observation_frame_basis"]["origin_m"] == [
        0.0,
        0.08,
        0.0,
    ]
    assert outcome.field_traces is not None
    assert [channel.channel_id for channel in outcome.field_traces.channels] == [
        "left",
        "right",
    ]
    np.testing.assert_array_equal(
        outcome.field_traces.channels[0].pressure_p1,
        np.full((2, 3), 1 - 1j, dtype=np.complex128),
    )

    allocated = {"1", "101", "102", "103"}

    def assert_no_tag_keys(value: Any, path: tuple[str, ...] = ()) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                next_path = (*path, str(key))
                if path != ("metadata", "tag_map"):
                    assert str(key) not in allocated, next_path
                assert_no_tag_keys(item, next_path)
        elif isinstance(value, list):
            for item in value:
                assert_no_tag_keys(item, path)

    assert_no_tag_keys(response)


def test_channel_driver_scaling_includes_retained_pressure_and_neumann_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scales = np.asarray([2 + 3j, -1 + 0.5j], dtype=np.complex128)
    monkeypatch.setattr(
        imported_channels,
        "channel_drive_scaling",
        lambda *_args, **_kwargs: (scales, {}),
    )
    result = _native_result()
    result.surface_pressure_complex = np.ones((2, 3), dtype=np.complex128)
    result.surface_neumann_complex = np.full((2, 2), 4 - 2j, dtype=np.complex128)
    result.radiated_power_surface_w = np.asarray([1.0, 2.0])
    result.radiated_power_sphere_w = np.asarray([3.0, 4.0])
    channel = SimpleNamespace(
        source_ids=["source-a"],
        driver=object(),
    )

    imported_channels.apply_channel_driver(
        channel,
        result,
        {
            "sources": [
                {
                    "id": "source-a",
                    "observed": {"total_area_mm2": 1000.0},
                }
            ]
        },
        {"source-a": 101},
        drive_voltage_v=2.83,
        rg_ohm=0.0,
    )

    np.testing.assert_array_equal(
        result.surface_pressure_complex,
        np.ones((2, 3), dtype=np.complex128) * scales[:, None],
    )
    np.testing.assert_array_equal(
        result.surface_neumann_complex,
        np.full((2, 2), 4 - 2j, dtype=np.complex128) * scales[:, None],
    )
    np.testing.assert_array_equal(
        result.radiated_power_surface_w,
        np.asarray([1.0, 2.0]) * np.square(np.abs(scales)),
    )
    np.testing.assert_array_equal(
        result.radiated_power_sphere_w,
        np.asarray([3.0, 4.0]) * np.square(np.abs(scales)),
    )


def test_frequency_validity_estimates_are_not_exposed_as_result_caveats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(
        metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result() for _ in sources
        ],
    )
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _record(mesh_path)
    record["mesh"]["metadata"]["mesh_frequency_validation"][
        "requested_max_frequency_hz"
    ] = 20_000.0

    above = _request("wgi_" + "0" * 26)
    above.options.frequencies_hz = [100.0, 20_000.0]
    above_response = metal.solve_imported_metal_from_msh_text("msh", above, record)
    assert "global_frequency_caveat" not in above_response["metadata"]


def _metal_config_has_source_axes() -> bool:
    try:
        import dataclasses

        from hornlab_metal_bem import SolveConfig
    except ImportError:
        return False
    return "source_axes" in {field.name for field in dataclasses.fields(SolveConfig)}


@pytest.mark.parametrize(
    "axial",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                not _metal_config_has_source_axes(),
                reason="installed hornlab-metal-bem lacks SolveConfig.source_axes",
            ),
        ),
    ],
    ids=["normal", "axial"],
)
def test_unlinked_frame_fallback_and_real_mixed_motion_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, axial: bool
) -> None:
    captured: dict[str, Any] = {}
    real_native_config = metal.native_config
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})

    def solve_multi(
        _mesh: str,
        sources: list[dict[int, complex]],
        config: Any,
        frequencies_hz: list[float] | None = None,
    ) -> list[SimpleNamespace]:
        captured["config"] = config
        return [_native_result() for _ in sources]

    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    assert real_native_config is not None
    request = _request("wgi_" + "0" * 26)
    request.options.frequencies_hz = [100.0, 200.0]
    if axial:
        request.geometry.drive_channels[1].motion = "axial"
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(AXIAL_MSH, encoding="utf-8")
    record = _record(mesh_path)
    record["anchor"] = {"instance_id": None, "design_id": None, "throat_frame": None}
    record["normalisation"] = {"assembly_frame_is_solver_frame": True}
    response = metal.solve_imported_metal_from_msh_text(AXIAL_MSH, request, record)
    assert captured["config"].frame_override.origin.tolist() == [0.0, 0.0, 0.0]
    assert response["metadata"]["observation_origin_effective"] == "throat"


def test_execution_uses_job_mesh_after_import_cache_is_deleted(tmp_path: Path) -> None:
    class CapturingEngine:
        name = "metal"

        async def run(
            self,
            _request: SolveRequest,
            *,
            cancel_cb: Any,
            stage_cb: Any,
            imported_record: dict[str, Any],
            artifact_cb: Any = None,
            **_port_kwargs,
        ) -> EngineRunResult:
            assert imported_record["_execution_mesh_source"] == "job-artifact"
            assert imported_record["_execution_msh_text"].startswith("$MeshFormat")
            return EngineRunResult(
                results={
                    "channels": {"left": {}, "right": {}},
                    "channel_order": ["left", "right"],
                    "metadata": {},
                },
                msh_text=imported_record["_execution_msh_text"],
                mesh_stats={"triangle_count": 3},
            )

    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(tmp_path)
        runtime.engine_registry = _AlwaysRegistry(CapturingEngine())  # type: ignore[assignment]
        try:
            job_id = await runtime.submit(_request(ingest_id))
            Path(record["mesh_store_path"]).unlink()
            for _ in range(100):
                row = runtime.store.get_job_row(job_id)
                if row["status"] in {"complete", "error"}:
                    break
                await asyncio.sleep(0.01)
            assert row["status"] == "complete", row.get("error_message")
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("same_text", [True, False], ids=["read-back", "changed"])
def test_a_run_does_not_write_back_the_mesh_it_read_from_its_own_row(
    tmp_path: Path, same_text: bool,
) -> None:
    """The job row already holds the imported mesh the run read from it."""

    class ReportingEngine:
        name = "metal"

        async def run(
            self, _request: SolveRequest, *, cancel_cb: Any, stage_cb: Any,
            imported_record: dict[str, Any], artifact_cb: Any = None, **_port_kwargs,
        ) -> EngineRunResult:
            text = imported_record["_execution_msh_text"]
            text = text if same_text else text + "\n"
            await artifact_cb(text, {"triangle_count": 3})
            return EngineRunResult(
                results={"channels": {"left": {}, "right": {}},
                         "channel_order": ["left", "right"], "metadata": {}},
                msh_text=text, mesh_stats={"triangle_count": 3},
            )

    async def scenario() -> None:
        runtime, ingest_id, _record = await _runtime_fixture(tmp_path)
        runtime.engine_registry = _AlwaysRegistry(ReportingEngine())  # type: ignore[assignment]
        writes: list[str | None] = []
        store_mesh_artifact = runtime.store.store_mesh_artifact

        def spy(job_id: str, msh_text: str | None) -> None:
            writes.append(msh_text)
            store_mesh_artifact(job_id, msh_text)

        runtime.store.store_mesh_artifact = spy  # type: ignore[method-assign]
        try:
            job_id = await runtime.submit(_request(ingest_id))
            submitted = runtime.store.get_mesh_artifact(job_id)
            for _ in range(100):
                row = runtime.store.get_job_row(job_id)
                if row["status"] in {"complete", "error"}:
                    break
                await asyncio.sleep(0.01)
            assert row["status"] == "complete", row.get("error_message")
            assert row["has_mesh_artifact"]
            stored = runtime.store.get_mesh_artifact(job_id)
            if same_text:
                assert writes == [None]
                assert stored == submitted
            else:
                assert writes == [submitted + "\n"]
                assert stored == submitted + "\n"
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_reduced_orientation_verdict_is_judged_once_per_artifact(monkeypatch) -> None:
    from server.mesh import imported as imported_mesh

    from hornlab_mesher.symmetry import reduced_mesh_orientation

    imported_mesh._artifact_orientations.clear()
    text = _quarter_box_mesh(inverted=True)
    expected = reduced_mesh_orientation(
        *imported_mesh.gmsh22_triangle_arrays(text), ("x0", "y0"), expected_volume_sign=1,
    )
    parses = []
    parse = imported_mesh.gmsh22_triangle_arrays
    monkeypatch.setattr(imported_mesh, "gmsh22_triangle_arrays", lambda t: parses.append(1) or parse(t))
    first = imported_mesh.verify_artifact_reduced_orientation(text, cut_planes=["x0", "y0"])
    first["inverted_component_count"] = -1  # a caller's edit never reaches the next one
    again = imported_mesh.verify_artifact_reduced_orientation(text, cut_planes=("x0", "y0"))
    other = imported_mesh.verify_artifact_reduced_orientation(text, cut_planes=["x0"])
    fixed = imported_mesh.verify_artifact_reduced_orientation(
        _quarter_box_mesh(inverted=False), cut_planes=["x0", "y0"],
    )
    assert again == expected and again["inverted_component_count"] > 0
    assert other == reduced_mesh_orientation(*parse(text), ("x0",), expected_volume_sign=1)
    assert fixed["inverted_component_count"] == 0
    assert len(parses) == 3
    imported_mesh._artifact_orientations.clear()


def _quarter_box_mesh(*, inverted: bool, offset_yz: bool = False) -> str:
    """A closed box's quarter, open on x = 0 and y = 0, as an ASCII Gmsh 2.2 artifact.

    Wound outward, as the whole box it mirrors is, or with every triangle
    reversed: what a mesher that wound a reduced component from a rear-facing
    source returned, and what an earlier build cached and recorded without
    checking. It is closed modulo its cut planes and perfectly consistent, so
    only its winding tells the two apart.
    """

    corners = [
        (0, 0, 0), (1, 0, 0), (0, 1, 0), (1, 1, 0),
        (0, 0, 1), (1, 0, 1), (0, 1, 1), (1, 1, 1),
    ]
    outward = [
        (1, 3, 7), (1, 7, 5), (2, 6, 7), (2, 7, 3),
        (0, 2, 3), (0, 3, 1), (4, 5, 7), (4, 7, 6),
    ]
    nodes = [
        f"{index + 1} {0.1 * x:g} {0.1 * y - (0.05 if offset_yz else 0):g} "
        f"{0.1 * z - (0.05 if offset_yz else 0):g}"
        for index, (x, y, z) in enumerate(corners)
    ]
    elements = []
    for index, (a, b, c) in enumerate(outward):
        if inverted:
            b, c = c, b
        tag = 101 if index == 0 else 1
        elements.append(f"{index + 1} 2 2 {tag} {tag} {a + 1} {b + 1} {c + 1}")
    return "\n".join(
        [
            "$MeshFormat", "2.2 0 8", "$EndMeshFormat",
            "$Nodes", str(len(nodes)), *nodes, "$EndNodes",
            "$Elements", str(len(elements)), *elements, "$EndElements", "",
        ]
    )


def test_a_stored_reduced_record_wound_inside_out_is_refused_before_a_job_exists(
    tmp_path: Path,
) -> None:
    """A record an earlier build prepared is checked when it is solved.

    Ingestion checks the winding of a reduced mesh it builds, but a record
    written before that check existed names a mesh nobody judged. Every engine
    would solve it inside out, so the plan and the submission refuse it with the
    remedy, instead of trusting the record's digest alone.
    """

    quarter = _domain_changes(["x0", "y0"])
    registry = _DeclaredRegistry(_metal())

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(
            _submit_record(
                tmp_path / "submit",
                registry,
                "metal",
                quarter,
                mesh_text=_quarter_box_mesh(inverted=True),
            )
        )
    assert caught.value.reason_code == "imported_reduced_mesh_inverted"
    assert "Send it again from Fusion" in str(caught.value)

    async def plan() -> dict[str, Any]:
        (tmp_path / "plan").mkdir()
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path / "plan", quarter, mesh_text=_quarter_box_mesh(inverted=True)
        )
        # A registry that never pauses: a plan that skipped the check would
        # answer here, and fail this test, rather than wait on a held adapter.
        runtime.engine_registry = _AdapterRegistry(_metal())  # type: ignore[assignment]
        try:
            return await runtime.plan_imported(_plan_request(ingest_id, "auto"))
        finally:
            await runtime.shutdown()

    with pytest.raises(ImportedSolveRefusal) as planned:
        asyncio.run(plan())
    assert planned.value.reason_code == "imported_reduced_mesh_inverted"

    # The same quarter wound outward is solved as before.
    row = asyncio.run(
        _submit_record(
            tmp_path / "outward",
            _DeclaredRegistry(_metal()),
            "metal",
            quarter,
            mesh_text=_quarter_box_mesh(inverted=False),
        )
    )
    assert row["config_json"]["options"]["engine"] == "metal"
    # A full domain is not judged here: its outward winding is the mesher's
    # own contract for a closed body, as ``hornlab_mesher.symmetry.reduced_mesh_orientation`` says.
    full = _domain_changes([])
    row = asyncio.run(
        _submit_record(
            tmp_path / "full",
            _DeclaredRegistry(_metal()),
            "metal",
            full,
            mesh_text=_quarter_box_mesh(inverted=True),
        )
    )
    assert row["config_json"]["options"]["engine"] == "metal"


def test_a_job_queued_with_an_inverted_reduced_mesh_never_reaches_an_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job queued before the upgrade is checked again when it runs.

    Its stored mesh artifact matches its record's digest, so the digest check
    alone would hand it to the engine. The submission that queued it is played
    here by one with no winding check, as an earlier build's was.
    """

    calls: list[str] = []

    class RecordingEngine:
        name = "metal"

        async def run(self, *_args: Any, **_kwargs: Any) -> EngineRunResult:
            calls.append("run")
            raise AssertionError("an inverted reduced mesh reached the engine")

    async def scenario() -> dict[str, Any]:
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path,
            _domain_changes(["x0", "y0"]),
            mesh_text=_quarter_box_mesh(inverted=True),
        )
        runtime.engine_registry = _AlwaysRegistry(RecordingEngine())  # type: ignore[assignment]
        try:
            with monkeypatch.context() as earlier_build:
                earlier_build.setattr(
                    "server.jobs.runtime.core._refuse_inverted_reduced_mesh",
                    lambda *_args, **_kwargs: None,
                    raising=False,
                )
                job_id = await runtime.submit(_request(ingest_id))
            for _ in range(200):
                row = runtime.store.get_job_row(job_id)
                if row["status"] in {"complete", "error"}:
                    break
                await asyncio.sleep(0.01)
            return row
        finally:
            await runtime.shutdown()

    row = asyncio.run(scenario())

    assert row["status"] == "error"
    assert "imported_reduced_mesh_inverted" in row["error_message"]
    assert "Send it again from Fusion" in row["error_message"]
    assert calls == []


def _native_result_3f() -> SimpleNamespace:
    frequencies = np.asarray([100.0, 500.0, 1000.0])
    return SimpleNamespace(
        frequencies_hz=frequencies,
        observation_angles_deg=np.asarray([-180.0, 0.0, 180.0]),
        observation_planes=["horizontal"],
        pressure_complex=np.ones((3, 1, 3), dtype=np.complex128) * 20.0e-6,
        directivity_db=np.zeros((3, 1, 3)),
        impedance=np.ones(3, dtype=np.complex128) * (1j * REFERENCE_RHO_C),
        solver_log=[],
        timings={},
        native_diagnostics=[],
    )


def _coupled_failure_fixture() -> tuple[SolveRequest, dict[str, Any]]:
    driver = {
        "sd_cm2": 210.0,
        "bl_t_m": 10.5,
        "re_ohm": 5.3,
        "le_mh": 0.5,
        "mmd_g": 12.0,
        "cms_m_per_n": 4.0e-4,
        "rms_kg_per_s": 1.2,
    }
    request = _request(
        "wgi_" + "0" * 26,
        drive_channels=[
            {"id": "mf", "source_ids": ["source-mf"], "driver": driver},
            {"id": "port", "source_ids": ["PORT_EXIT"]},
        ],
        mesh={
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {"source-mf": 3.0, "PORT_EXIT": 3.0},
        },
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.01,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
        passive_cardioid_coupled=True,
    )
    record = {
        "sources": [
            {
                "id": "source-mf",
                "role": "MF",
                "observed": {"total_area_mm2": 21_000.0},
            },
            {"id": "PORT_EXIT", "role": "OTHER"},
        ],
        "source_tags": {"source-mf": 101, "PORT_EXIT": 10},
        "symmetry": {"cut_planes": ["x0"]},
        "normalisation": {"assembly_frame_is_solver_frame": True},
        "mesh": {"metadata": {"mesh_frequency_validation": {"per_source": {}}}},
    }
    return request, record


def test_cardioid_campaign_failure_keeps_main_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request, record = _coupled_failure_fixture()
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _source in sources
        ],
    )
    monkeypatch.setattr(
        metal,
        "_run_passive_cardioid_campaign",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("matrix campaign exploded")
        ),
    )

    response = metal.solve_imported_metal_from_msh_text("msh", request, record)

    assert response["channel_order"] == ["mf", "port"]
    assert set(response["channels"]) == {"mf", "port"}
    assert response["metadata"]["passive_cardioid"] == {
        "enabled": True,
        "coupled": True,
        "status": "failed",
        "reason": "matrix campaign exploded",
    }
    assert "_radiation_impedance_npz" not in response


def test_cardioid_campaign_degradation_does_not_swallow_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CancelledAtCheckpoint(RuntimeError):
        pass

    request, record = _coupled_failure_fixture()
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _source in sources
        ],
    )
    monkeypatch.setattr(
        metal,
        "_run_passive_cardioid_campaign",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            CancelledAtCheckpoint("cancelled")
        ),
    )

    def cancel() -> None:
        raise CancelledAtCheckpoint("cancelled")

    with pytest.raises(CancelledAtCheckpoint, match="cancelled"):
        metal.solve_imported_metal_from_msh_text(
            "msh", request, record, cancellation_callback=cancel
        )


@pytest.mark.parametrize("mass_fraction,count", [(None, 1), (None, 2), (0.2, 1), (0.3, 1), (0.3 + 1e-6, 1), (0.49, 1)])
def test_coupled_cardioid_adds_derived_channel_and_defers_mf_driver_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mass_fraction: float | None, count: int
) -> None:
    driver = {
        "count": count,
        "sd_cm2": 210.0,
        "bl_t_m": 10.5,
        "re_ohm": 5.3,
        "le_mh": 0.5,
        "mmd_g": 12.0,
        "cms_m_per_n": 4.0e-4,
        "rms_kg_per_s": 1.2,
        "xmax_mm": 5.0,
    }
    if mass_fraction is not None:
        from server.solver.driver_lem import hornlab_driver

        model = hornlab_driver(DriverSpec.model_validate({**driver, "mmd_g": None, "mms_g": 100.0}))
        _, correction, _ = metal.driver_coupling._effective_mmd(
            model, model.derive(), metal.radiation_impedance.RHO_AIR
        )
        driver.pop("mmd_g")
        driver["mms_g"] = correction * 1000 / mass_fraction
    solve = metal.driver_coupling.coupled_cardioid_response
    cone_loads = []

    def respond(*args, **kwargs):
        cone_loads.append(kwargs["z_mm"])
        result = solve(*args, **kwargs)
        if mass_fraction == metal.driver_coupling.MMD_CORRECTION_WARN:
            from dataclasses import replace

            result = replace(result, diagnostics={
                **result.diagnostics, "mmd_correction_fraction": mass_fraction,
            })
        return result

    monkeypatch.setattr(metal.driver_coupling, "coupled_cardioid_response", respond)
    request = _request(
        "wgi_" + "0" * 26,
        drive_channels=[
            {"id": "mf", "source_ids": ["source-mf"], "driver": driver},
            {"id": "port", "source_ids": ["PORT_EXIT"]},
        ],
        mesh={
            "rigid_size_mm": 8.0,
            "transition_mm": 20.0,
            "source_size_mm": {"source-mf": 3.0, "PORT_EXIT": 3.0},
        },
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.01,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
        passive_cardioid_invert_port=True,
        passive_cardioid_coupled=True,
    )
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _record(mesh_path)
    record["sources"] = [
        {
            "id": "source-mf",
            "role": "MF",
            "observed": {"total_area_mm2": 21_000.0},
        },
        {
            "id": "PORT_EXIT",
            "role": "OTHER",
            "observed": {"total_area_mm2": 10_000.0},
        },
    ]
    record["source_tags"] = {"source-mf": 101, "PORT_EXIT": 10}
    # An MF edge-check estimate below the top of the grid (100/500/1000 Hz) is
    # metadata only: it must not cut the campaign or the coupled channel.
    record["mesh"]["metadata"]["mesh_frequency_validation"]["per_source"] = {
        "source-mf": {"effective_max_valid_frequency_hz": 600.0}
    }

    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})

    def solve_multi(
        _mesh: str,
        sources: list[dict[int, complex]],
        _config: Any,
        frequencies_hz: list[float] | None = None,
    ) -> list[SimpleNamespace]:
        assert sources == [{101: 1.0 + 0.0j}, {10: 1.0 + 0.0j}]
        mf = _native_result_3f()
        port = _native_result_3f()
        mf.radiated_power_surface_w = np.asarray([1.0, 2.0, 3.0])
        mf.radiated_power_sphere_w = np.asarray([1.1, 2.1, 3.1])
        mf.radiated_power_sphere_coverage_sr = 4.0 * np.pi
        port.radiated_power_surface_w = np.asarray([0.5, 0.6, 0.7])
        port.radiated_power_sphere_w = np.asarray([0.55, 0.65, 0.75])
        port.radiated_power_sphere_coverage_sr = 4.0 * np.pi
        port.pressure_complex *= 0.5
        return [mf, port]

    def solve_matrix(
        _mesh: Path,
        aperture_tags: dict[str, list[int]],
        frequencies_hz: np.ndarray,
        _config: Any,
    ) -> Any:
        assert aperture_tags == {"PORT_EXIT": [10], "MF": [101]}
        matrix = np.zeros((len(frequencies_hz), 2, 2), dtype=np.complex128)
        matrix[:, 0, 0] = 100.0 + 20.0j
        matrix[:, 1, 1] = 120.0 + 25.0j
        matrix[:, 0, 1] = matrix[:, 1, 0] = 10.0 + 2.0j
        return metal.radiation_impedance.RadiationImpedanceResult(
            frequencies_hz=np.asarray(frequencies_hz, dtype=np.float64),
            aperture_names=["PORT_EXIT", "MF"],
            aperture_area_m2={"PORT_EXIT": 0.01, "MF": 0.021},
            impedance_matrix=matrix,
            solver_logs=[],
        )

    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    monkeypatch.setattr(
        metal.radiation_impedance, "solve_aperture_matrix", solve_matrix
    )
    response = metal.solve_imported_metal_from_msh_text("msh", request, record)

    assert response["channel_order"] == ["mf", "port", "passive_cardioid"]
    assert response["channels"]["mf"]["metadata"]["driver_coupling_deferred_to"] == (
        "passive_cardioid"
    )
    # Native watts [1, 2, 3], reported on the RMS basis of the SPL.
    assert response["channels"]["mf"]["metadata"]["radiated_power"]["surface_w"] == [
        2.0,
        4.0,
        6.0,
    ]
    derived = response["channels"]["passive_cardioid"]
    assert "radiated_power" not in derived["metadata"]
    assert derived["metadata"]["impedance_units"] == "ohms"
    assert derived["metadata"]["impedance_drive"] == "voltage"
    assert derived["metadata"]["impedance_phase_convention"] == (
        "engineering_exp_plus_jwt"
    )
    assert derived["metadata"]["passive_cardioid"]["port_area_source"] == "user"
    assert derived["metadata"]["driver"]["spec"]["xmax_mm"] == 5.0
    # The cone carries its solved front load and the air behind it.
    hz = np.array([100.0, 500.0, 1000.0])
    rear = 2j * np.pi * hz * piston_air_mass_kg(0.021, hz) / (count * 0.021 ** 2)
    np.testing.assert_allclose(cone_loads[0], 120.0 - 25.0j + rear, rtol=1e-12)
    mass_warnings = [
        warning for warning in derived["metadata"]["warnings"]
        if "radiation mass" in warning
    ]
    should_warn = mass_fraction is not None and mass_fraction > metal.driver_coupling.MMD_CORRECTION_WARN
    assert bool(mass_warnings) == should_warn
    assert derived["metadata"]["passive_cardioid"]["warnings"] == mass_warnings
    assert derived["metadata"]["warning_count"] == len(derived["metadata"]["warnings"])
    assert derived["metadata"]["passive_cardioid"]["mmd_correction_g"] == pytest.approx(
        correction * 1000 if mass_fraction is not None else 0.0
    )
    assert len(derived["impedance"]["real"]) == 3
    assert response["metadata"]["passive_cardioid"]["coupled"] is True
    assert response["metadata"]["passive_cardioid"]["frequencies_hz"] == [100.0, 500.0, 1000.0]
    assert response["metadata"]["passive_cardioid"]["edge_check_min_hz"] == 600.0
    assert "validity_cap_hz" not in response["metadata"]["passive_cardioid"]
    assert isinstance(response["_radiation_impedance_npz"], bytes)
    with np.load(BytesIO(response["_radiation_impedance_npz"]), allow_pickle=False) as data:
        assert data["frequencies_hz"].tolist() == [100.0, 500.0, 1000.0]


def test_channels_carry_their_ingest_band_role_and_source_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _ in sources
        ],
    )
    request = _request("wgi_" + "0" * 26)
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")

    roled = metal.solve_imported_metal_from_msh_text(
        "msh", request, _roled_record(mesh_path)
    )
    left = roled["channels"]["left"]["metadata"]
    right = roled["channels"]["right"]["metadata"]
    assert left["role"] == "HF"
    assert left["source_ids"] == ["source-a", "source-b"]
    assert left["source_labels"] == ["HF throat", "source-b"]
    assert right["role"] == "LF"
    assert "source_labels" not in right

    unroled_record = _roled_record(mesh_path)
    unroled_record["sources"][2] = {"id": "source-c", "required": False}
    unroled = metal.solve_imported_metal_from_msh_text(
        "msh", request, unroled_record
    )
    assert unroled["channels"]["right"]["metadata"]["role"] is None


def test_combined_channel_is_appended_with_contract_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _ in sources
        ],
    )
    request = _request(
        "wgi_" + "0" * 26,
        # level_match off keeps identical unit fields an exact allpass sum,
        # so the SPL identity below is exact rather than grid-dependent.
        combine={
            "members": ["left", "right"],
            "crossovers_hz": [500.0],
            "level_match": False,
        },
    )
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _roled_record(mesh_path)
    # ``left`` deliberately lists HF before LF. Source order is authored CAD
    # order, not crossover order, so its identity must still be the lower band.
    record["sources"][1]["role"] = "LF"
    record["sources"][2]["role"] = "HF"

    async def run() -> dict[str, Any]:
        outcome = await metal.MetalEngine().run(
            request,
            cancel_cb=lambda: None,
            stage_cb=lambda *_args: None,
            imported_record=record,
        )
        return outcome.results

    response = asyncio.run(run())

    assert response["channel_order"] == ["left", "right", "combined"]
    # The final envelope mirrors the per-channel grids as one sorted top-level
    # union so frequency-shaped consumers need not walk the channels.
    assert response["frequencies"] == [100.0, 500.0, 1000.0]
    combined = response["channels"]["combined"]
    assert "impedance" not in combined
    assert combined["metadata"]["impedance_omitted"] == (
        "combined channel: member drives differ; no single impedance exists"
    )
    payload = combined["metadata"]["combine"]
    assert payload["type"] == "filtered_time_aligned_sum"
    assert payload["members"] == ["left", "right"]
    assert response["channels"]["left"]["metadata"]["role"] == "LF"
    assert payload["member_roles"] == ["LF", "HF"]
    assert payload["crossovers_hz"] == [500.0]
    assert combined["metadata"]["derived_from_channels"] == ["left", "right"]
    assert combined["metadata"]["drive_channel_id"] == "combined"
    assert combined["metadata"]["source_ids"] == ["source-a", "source-b", "source-c"]
    assert combined["metadata"]["phase_time_convention"] == "exp(+ikr)"
    assert combined["frequencies"] == [100.0, 500.0, 1000.0]
    assert combined["spl_on_axis"]["spl"][0] is not None
    assert "horizontal" in combined["directivity"]
    # Identical unit fields through an LR4 pair sum to an allpass: the
    # combined on-axis SPL matches the members'.
    member_spl = response["channels"]["left"]["spl_on_axis"]["spl"]
    assert combined["spl_on_axis"]["spl"] == pytest.approx(member_spl, abs=1e-6)
    # The members keep their own contract untouched.
    assert "combine" not in response["channels"]["left"]["metadata"]


def test_live_imported_combine_uses_group_physical_bases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(metal, "native_solve_multi_source", lambda _mesh, sources, _config, frequencies_hz=None:
                        [_native_result_3f() for _ in sources])
    request = _request("wgi_" + "0" * 26,
        drive_channels=[{"id": "a", "source_ids": ["source-a"]}, {"id": "b", "source_ids": ["source-b"]},
                        {"id": "c", "source_ids": ["source-c"]}],
        driver_groups=[{"id": "mid", "channel_ids": ["a", "b"], "label": "Mid pair"}],
        combine={"members": ["mid", "c"], "crossovers_hz": [500.], "level_match": False, "align": False})
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _roled_record(mesh_path)
    record["sources"][0]["role"] = record["sources"][1]["role"] = "MF"
    record["sources"][2]["role"] = "HF"
    response = metal.solve_imported_metal_from_msh_text("msh", request, record)
    assert response["channel_order"] == ["a", "b", "c", "combined"]
    metadata = response["channels"]["combined"]["metadata"]
    assert metadata["derived_from_channels"] == ["a", "b", "c"]
    assert metadata["source_ids"] == ["source-a", "source-b", "source-c"]
    assert metadata["combine"]["member_channels"] == {"mid": ["a", "b"], "c": ["c"]}
    assert metadata["combine"]["member_roles"] == ["MF", "HF"]
    assert metadata["combine"]["member_labels"] == ["Mid pair", None]


def test_combine_wire_validation_refuses_structural_defects() -> None:
    with pytest.raises(ValidationError, match="unknown drive channels"):
        _request(
            "wgi_" + "0" * 26,
            combine={"members": ["left", "missing"], "crossovers_hz": [500.0]},
        )
    with pytest.raises(ValidationError, match="collides with a drive channel id"):
        _request(
            "wgi_" + "0" * 26,
            combine={
                "id": "left",
                "members": ["left", "right"],
                "crossovers_hz": [500.0],
            },
        )
    with pytest.raises(ValidationError, match="exactly one crossover"):
        _request(
            "wgi_" + "0" * 26,
            combine={"members": ["left", "right"], "crossovers_hz": [300.0, 500.0]},
        )
    with pytest.raises(ValidationError, match="strictly ascending"):
        ChannelCombineSpec(
            members=["lf", "mf", "hf"], crossovers_hz=[500.0, 300.0]
        )
    with pytest.raises(ValidationError, match="must be unique"):
        _request(
            "wgi_" + "0" * 26,
            combine={"members": ["left", "left"], "crossovers_hz": [500.0]},
        )


def test_combine_crossover_outside_the_solved_band_refuses() -> None:
    with pytest.raises(ValidationError, match="outside the solved band"):
        _request(
            "wgi_" + "0" * 26,
            combine={"members": ["left", "right"], "crossovers_hz": [5000.0]},
        )
    # A per-channel spec is held to the same band.
    with pytest.raises(ValidationError, match="outside the solved band"):
        _request(
            "wgi_" + "0" * 26,
            combine={
                "members": ["left", "right"],
                "channels": {
                    "left": {"lp": {"family": "lr", "order": 4, "fc_hz": 5000.0}},
                    "right": {"hp": {"family": "lr", "order": 4, "fc_hz": 5000.0}},
                },
            },
        )


def test_combine_spec_v2_validates_and_expands_the_legacy_form() -> None:
    legacy = ChannelCombineSpec(members=["lf", "mf", "hf"], crossovers_hz=[300.0, 3000.0])
    resolved = legacy.resolved()
    assert resolved["reference"] == "hf"
    assert resolved["channels"]["mf"] == {
        "hp": {"family": "lr", "order": 4, "fc_hz": 300.0},
        "lp": {"family": "lr", "order": 4, "fc_hz": 3000.0},
        "gain": {"mode": "auto"},
        "delay": {"mode": "auto"},
        "invert": None,
    }
    assert legacy.linked_crossovers_hz() == [300.0, 3000.0]
    assert legacy.corner_frequencies_hz() == [300.0, 3000.0]

    off = ChannelCombineSpec(
        members=["lf", "hf"], crossovers_hz=[900.0], level_match=False, align=False
    ).resolved()["channels"]
    assert off["lf"]["gain"] == {"mode": "manual", "db": 0.0}
    assert off["lf"]["delay"] == {"mode": "manual", "ms": 0.0}

    per_channel = ChannelCombineSpec.model_validate(
        {
            "members": ["lf", "hf"],
            "reference": "lf",
            "channels": {
                "lf": {
                    "lp": {"family": "butterworth", "order": 3, "fc_hz": 800.0},
                    "gain": {"mode": "manual", "db": -1.5},
                },
                "hf": {
                    "hp": {"family": "bessel", "order": 4, "fc_hz": 1200.0},
                    "delay": {"mode": "manual", "ms": 0.4},
                    "invert": True,
                },
            },
        }
    )
    assert per_channel.resolved_reference == "lf"
    # An unlinked pair has no single crossover to report.
    assert per_channel.linked_crossovers_hz() == [None]
    assert per_channel.corner_frequencies_hz() == [800.0, 1200.0]

    with pytest.raises(ValidationError, match="crossovers_hz or a per-channel"):
        ChannelCombineSpec(members=["lf", "hf"])
    with pytest.raises(ValidationError, match="must name exactly the members"):
        ChannelCombineSpec.model_validate(
            {"members": ["lf", "hf"], "channels": {"lf": {}}}
        )
    with pytest.raises(ValidationError, match="is not one of the members"):
        ChannelCombineSpec.model_validate(
            {"members": ["lf", "hf"], "crossovers_hz": [900.0], "reference": "sub"}
        )
    with pytest.raises(ValidationError, match="must sit below its low-pass"):
        ChannelCombineSpec.model_validate(
            {
                "members": ["lf", "hf"],
                "channels": {
                    "lf": {"lp": {"family": "lr", "order": 4, "fc_hz": 900.0}},
                    "hf": {
                        "hp": {"family": "lr", "order": 4, "fc_hz": 900.0},
                        "lp": {"family": "lr", "order": 4, "fc_hz": 400.0},
                    },
                },
            }
        )
    with pytest.raises(ValidationError, match="supports orders"):
        ChannelCombineSpec.model_validate(
            {
                "members": ["lf", "hf"],
                "channels": {
                    "lf": {"lp": {"family": "lr", "order": 3, "fc_hz": 900.0}},
                    "hf": {"hp": {"family": "lr", "order": 4, "fc_hz": 900.0}},
                },
            }
        )
    with pytest.raises(ValidationError, match="a manual gain needs db"):
        ChannelCombineSpec.model_validate(
            {
                "members": ["lf", "hf"],
                "crossovers_hz": [900.0],
                "channels": {
                    "lf": {"gain": {"mode": "manual"}},
                    "hf": {},
                },
            }
        )


def test_recombine_from_stored_bases_updates_and_adds_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.jobs.models import ChannelCombineSpec
    from server.solver.recombine import RecombineError, recombine_stored_results

    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _ in sources
        ],
    )
    # Solved WITHOUT a combine spec: bases alone must allow adding one later.
    request = _request("wgi_" + "0" * 26)
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _roled_record(mesh_path)

    async def run() -> Any:
        return await metal.MetalEngine().run(
            request,
            cancel_cb=lambda: None,
            stage_cb=lambda *_args: None,
            imported_record=record,
        )

    outcome = asyncio.run(run())
    assert outcome.channel_bases is not None
    assert outcome.results["channel_order"] == ["left", "right"]

    spec = ChannelCombineSpec(members=["left", "right"], crossovers_hz=[500.0])
    updated = recombine_stored_results(
        outcome.results, outcome.channel_bases, spec, request
    )
    assert updated["channel_order"] == ["left", "right", "combined"]
    payload = updated["channels"]["combined"]["metadata"]["combine"]
    assert payload["crossovers_hz"] == [500.0]
    assert payload["member_roles"] == ["HF", "LF"]
    assert updated["channels"]["combined"]["metadata"]["recombined"] is True
    # The members keep the bands and names the solve stamped on them.
    assert updated["channels"]["left"]["metadata"]["role"] == "HF"
    assert updated["channels"]["left"]["metadata"]["source_labels"] == [
        "HF throat",
        "source-b",
    ]
    assert updated["channels"]["right"]["metadata"]["role"] == "LF"
    assert "impedance" not in updated["channels"]["combined"]
    # The reply carries the flags the store persists, so the new sum is
    # judged from its members the moment it is drawn.
    combined_flags = updated["channels"]["combined"]["metadata"]["power_qualification"]
    assert set(combined_flags["members"]) == {"left", "right"}
    assert updated["metadata"]["power_qualification_version"] == 1
    # The original envelope is not mutated in place.
    assert outcome.results["channel_order"] == ["left", "right"]

    # Recombining again with a different crossover replaces the channel.
    respec = ChannelCombineSpec(members=["left", "right"], crossovers_hz=[800.0])
    again = recombine_stored_results(updated, outcome.channel_bases, respec, request)
    assert again["channel_order"] == ["left", "right", "combined"]
    assert again["channels"]["combined"]["metadata"]["combine"]["crossovers_hz"] == [800.0]

    # The route's body model is this spec, so the per-channel form reaches the
    # solver through exactly the same door as the legacy triple.
    per_channel = ChannelCombineSpec.model_validate(
        {
            "members": ["left", "right"],
            "reference": "left",
            "channels": {
                "left": {
                    "lp": {"family": "butterworth", "order": 3, "fc_hz": 600.0},
                    "gain": {"mode": "manual", "db": -1.0},
                },
                "right": {
                    "hp": {"family": "butterworth", "order": 3, "fc_hz": 600.0},
                    "delay": {"mode": "manual", "ms": 0.2},
                },
            },
        }
    )
    per_channel_results = recombine_stored_results(
        updated, outcome.channel_bases, per_channel, request
    )
    per_channel_payload = per_channel_results["channels"]["combined"]["metadata"][
        "combine"
    ]
    assert per_channel_payload["type"] == "filtered_time_aligned_sum"
    assert per_channel_payload["reference"] == "left"
    assert per_channel_payload["crossovers_hz"] == [600.0]
    assert per_channel_payload["channels"]["left"]["lp"] == {
        "family": "butterworth",
        "order": 3,
        "fc_hz": 600.0,
    }
    assert per_channel_payload["gains_db"]["left"] == pytest.approx(-1.0)
    assert per_channel_payload["delays_ms"]["right"] == pytest.approx(0.2)
    assert set(per_channel_payload["pairs"]) == {"left-right"}

    with pytest.raises(RecombineError, match="outside the solved band"):
        recombine_stored_results(
            updated,
            outcome.channel_bases,
            ChannelCombineSpec(members=["left", "right"], crossovers_hz=[5000.0]),
            request,
        )
    with pytest.raises(RecombineError, match="outside the solved band"):
        recombine_stored_results(
            updated,
            outcome.channel_bases,
            ChannelCombineSpec.model_validate(
                {
                    "members": ["left", "right"],
                    "channels": {
                        "left": {
                            "lp": {"family": "lr", "order": 4, "fc_hz": 5000.0}
                        },
                        "right": {
                            "hp": {"family": "lr", "order": 4, "fc_hz": 5000.0}
                        },
                    },
                }
            ),
            request,
        )
    with pytest.raises(RecombineError, match="unknown drive channels"):
        recombine_stored_results(
            updated,
            outcome.channel_bases,
            ChannelCombineSpec(members=["left", "missing"], crossovers_hz=[500.0]),
            request,
        )


def test_driver_channel_scales_fields_and_reports_electrical_impedance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(
        metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs)
    )
    monkeypatch.setattr(metal, "native_config", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(
        metal,
        "native_solve_multi_source",
        lambda _mesh, sources, _config, frequencies_hz=None: [
            _native_result_3f() for _ in sources
        ],
    )
    driver = {
        "sd_cm2": 210.0,
        "bl_t_m": 10.5,
        "re_ohm": 5.3,
        "le_mh": 0.5,
        "mmd_g": 12.0,
        "cms_m_per_n": 4.0e-4,
        "rms_kg_per_s": 1.2,
    }
    request = _request(
        "wgi_" + "0" * 26,
        drive_channels=[
            {"id": "left", "source_ids": ["source-a", "source-b"]},
            {"id": "right", "source_ids": ["source-c"], "driver": driver},
        ],
    )
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text("msh", encoding="utf-8")
    record = _record(mesh_path)
    record["sources"] = [
        {"id": "source-a", "required": True},
        {"id": "source-b", "required": True},
        {
            "id": "source-c",
            "required": False,
            "observed": {"total_area_mm2": 21_000.0},
        },
    ]

    async def run() -> Any:
        return await metal.MetalEngine().run(
            request,
            cancel_cb=lambda: None,
            stage_cb=lambda *_args: None,
            imported_record=record,
        )

    outcome = asyncio.run(run())
    channels = outcome.results["channels"]

    # The undriven multi-source channel keeps the unit-drive contract.
    plain = channels["left"]
    assert "impedance" not in plain
    assert "driver" not in plain["metadata"]

    driven = channels["right"]
    metadata = driven["metadata"]
    assert metadata["impedance_units"] == "ohms"
    assert metadata["impedance_quantity"] == "electrical_input_impedance"
    assert metadata["impedance_phase_convention"] == "engineering_exp_plus_jwt"
    assert metadata["impedance_drive"] == "voltage"
    assert metadata["drive"] == {"voltage_v": 2.83, "rg_ohm": 0.0}
    assert metadata["driver"]["source_id"] == "source-c"
    assert metadata["driver"]["source_area_m2"] == pytest.approx(0.021)
    assert metadata["driver"]["spec"]["sd_cm2"] == 210.0
    assert "electrical_impedance_ohm" not in metadata["driver"]
    z_real = driven["impedance"]["real"]
    assert len(z_real) == 3 and all(value > 0 for value in z_real)

    # The voltage scaling moved the absolute level away from the unit basis.
    unit_spl = plain["spl_on_axis"]["spl"]
    driven_spl = driven["spl_on_axis"]["spl"]
    assert all(
        abs(a - b) > 1.0 for a, b in zip(driven_spl, unit_spl, strict=True)
    )

    # Bases carry the scaled fields, so recombination stays consistent.
    from server.solver.combine import deserialize_channel_bases

    bundle = deserialize_channel_bases(outcome.channel_bases)
    scaled = bundle["results_by_id"]["right"].pressure_complex
    assert not np.allclose(scaled, np.ones_like(scaled) * 20.0e-6)


def test_imported_native_leak_check_follows_the_verified_ingest_record() -> None:
    """The native rim check is enabled exactly where ingestion vouched for it.

    It used to be hard-disabled for every imported solve, so a leaking reduced
    domain was mirrored and solved in silence. It now follows the ingestion
    record's own off-plane open-edge count, and stays off where an open rim is
    real geometry or where the record predates the count.
    """

    check = metal._imported_check_open_edges
    assert check({"mesh": {"integrity": {"off_plane_open_edge_count": 0}}}) is True
    assert check({"mesh": {"integrity": {"off_plane_open_edge_count": 12}}}) is False
    assert check({"mesh": {"integrity": {"valid": True}}}) is False
    assert check({"mesh": {}}) is False
    assert check({}) is False


# --------------------------------- CAD returns that arrived already reduced


def _declared_half_symmetry() -> dict[str, Any]:
    """An ingestion record for a return the CAD author cut before exporting.

    Nothing was cut during preparation, so ``cut_planes`` is empty; the domain
    the solver must mirror is the plane the author declared.
    """

    return {
        "cut_planes": [],
        "declared_cut_planes": ["y0"],
        "domain_planes": ["y0"],
        "planes": {"y0": {"plane": "y0", "accepted": True, "source": "declared-by-cad-author"}},
    }


def test_a_declared_half_resolves_as_a_half_and_never_as_a_full_domain(
    tmp_path: Path,
) -> None:
    """Reading ``cut_planes`` here would solve an open shell in free space.

    The half arrived already cut, so the preparation removed nothing and the
    cut list is empty. The domain is what the CAD author declared, and both the
    submit gate and the Metal entry have to agree on it or the mesh is mirrored
    by one and not the other.
    """

    symmetry = _declared_half_symmetry()
    record = {"symmetry": symmetry}

    assert imported_domain_planes(record) == ("y0",)
    metadata = _imported_symmetry_metadata(record, "auto")
    assert metadata["resolved"] == "half_xz"
    assert metadata["resolved_quadrants"] == 12
    assert metadata["native_symmetry_plane"] == "xz"
    assert metadata["cut_planes"] == ["y0"]
    assert metadata["source"] == "cad-ingestion-domain-planes"

    # An explicit request has to match the domain that was actually returned.
    assert _imported_symmetry_metadata(record, "half_xz")["resolved"] == "half_xz"
    with pytest.raises(ImportedSolveRefusal) as refusal:
        _imported_symmetry_metadata(record, "full")
    assert refusal.value.reason_code == "imported_symmetry_mismatch"

    # A record written before domain_planes existed keeps its old meaning.
    legacy = {"symmetry": {"cut_planes": ["x0"]}}
    assert imported_domain_planes(legacy) == ("x0",)
    assert _imported_symmetry_metadata(legacy, "auto")["resolved"] == "half_yz"
    assert imported_domain_planes({"symmetry": {}}) == ()


def test_a_reduced_domain_and_a_ground_plane_on_the_same_plane_are_refused(
    tmp_path: Path,
) -> None:
    """A mirror plane is touched; a floor must be stood clear of.

    The design path subtracts the blocked plane before anything is meshed. An
    imported mesh already exists and cannot be re-cut, so the pair is refused
    with the plane named rather than handed to an engine that would mirror the
    model into the floor.
    """

    record = {"symmetry": _declared_half_symmetry()}

    with pytest.raises(ImportedSolveRefusal) as refusal:
        _imported_symmetry_metadata(record, "auto", "y")
    assert refusal.value.reason_code == "imported_symmetry_ground_plane_conflict"
    assert refusal.value.details["blocked_symmetry_plane"] == "xz"
    assert refusal.value.details["native_symmetry_plane"] == "xz"

    # The orthogonal plane is a legitimate combination and stays allowed.
    assert _imported_symmetry_metadata(record, "auto", "x")["resolved"] == "half_xz"
    # A quarter is blocked by either floor, because it mirrors on both planes.
    quarter = {"symmetry": {"cut_planes": [], "domain_planes": ["x0", "y0"]}}
    for axis in ("x", "y"):
        with pytest.raises(ImportedSolveRefusal) as caught:
            _imported_symmetry_metadata(quarter, "auto", axis)
        assert caught.value.reason_code == "imported_symmetry_ground_plane_conflict"
    # A full domain has no mirror plane to collide with a floor.
    full = {"symmetry": {"cut_planes": [], "domain_planes": []}}
    assert _imported_symmetry_metadata(full, "auto", "y")["resolved"] == "full"


# Imported engine selection reads each engine's declared geometry sources. It
# used to be a hard-coded name test in JobRuntime.submit -- "bempp", "dryrun"
# and every "beat*" refused, AUTO rewritten to "metal" -- so nothing an engine
# declared could change which engine took a CAD return.


def _metal(*, available: bool = True, reason: str = "test metal") -> EngineInfo:
    return EngineInfo(
        "metal",
        available,
        reason,
        "test",
        geometry_sources=("parametric", "imported"),
    )


def _bempp(*, sources: tuple[str, ...] = ("parametric",)) -> EngineInfo:
    return EngineInfo("bempp", True, "test bempp", "test", geometry_sources=sources)


async def _submit_with(
    tmp_path: Path, registry: _DeclaredRegistry, engine: str
) -> dict[str, Any]:
    runtime, ingest_id, _ = await _runtime_fixture(tmp_path)
    runtime.engine_registry = registry  # type: ignore[assignment]
    request = _request(ingest_id)
    request.options.engine = engine
    try:
        job_id = await runtime.submit(request)
        return runtime.store.get_job_row(job_id)
    finally:
        await runtime.shutdown()


def test_imported_explicit_engine_is_accepted_for_its_declared_capability(
    tmp_path: Path,
) -> None:
    registry = _DeclaredRegistry(_metal(), _bempp(sources=("parametric", "imported")))

    row = asyncio.run(_submit_with(tmp_path, registry, "bempp"))

    assert row["config_json"]["options"]["engine"] == "bempp"
    plan = row["config_summary_json"]["symmetry"]["solver_plan"]
    assert plan["engine"] == "bempp"
    assert plan["formulation"] == "full-3d"
    assert plan["reason"] == "explicit engine='bempp' declares imported geometry"
    assert plan["eligibility_reasons"] == []


def test_imported_auto_selects_metal_while_it_is_the_first_capable_engine(
    tmp_path: Path,
) -> None:
    row = asyncio.run(_submit_with(tmp_path, _DeclaredRegistry(_metal(), _bempp()), "auto"))

    assert row["config_json"]["options"]["engine"] == "metal"
    symmetry = row["config_summary_json"]["symmetry"]
    # The domain the ingestion artifact describes is kept; the plan is added.
    assert symmetry["source"] == "cad-ingestion-domain-planes"
    assert symmetry["solver_plan"]["engine"] == "metal"
    assert symmetry["solver_plan"]["reason"].startswith("AUTO selected")
    assert symmetry["solver_plan"]["eligibility_reasons"] == []


def test_imported_auto_walks_the_capability_order_past_an_unavailable_engine(
    tmp_path: Path,
) -> None:
    registry = _DeclaredRegistry(
        _metal(available=False, reason="no Apple GPU"),
        _bempp(sources=("parametric", "imported")),
    )

    row = asyncio.run(_submit_with(tmp_path, registry, "auto"))

    assert row["config_json"]["options"]["engine"] == "bempp"
    plan = row["config_summary_json"]["symmetry"]["solver_plan"]
    assert plan["engine"] == "bempp"
    assert plan["eligibility_reasons"] == ["metal: unavailable (no Apple GPU)"]


@pytest.mark.parametrize("engine", ["bempp", "beat-cpu", "beat"])
def test_imported_explicit_engine_without_the_capability_is_refused_naming_capable_engines(
    tmp_path: Path, engine: str
) -> None:
    registry = _DeclaredRegistry(
        _metal(), _bempp(), EngineInfo("beat-cpu", True, "test beat", "test")
    )

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_submit_with(tmp_path, registry, engine))

    assert caught.value.reason_code == "imported_engine_unsupported"
    assert caught.value.details["engine"] == ("beat-cpu" if engine == "beat" else engine)
    assert caught.value.details["capable_engines"] == ["metal"]
    assert caught.value.details["blocker"]["code"] == "imported_engine_unsupported"


def test_imported_auto_without_an_available_capable_engine_is_unavailable(
    tmp_path: Path,
) -> None:
    registry = _DeclaredRegistry(_metal(available=False, reason="Metal needs an Apple GPU"), _bempp())

    with pytest.raises(EngineUnavailableError) as caught:
        asyncio.run(_submit_with(tmp_path, registry, "auto"))

    assert caught.value.blocker.engine == "metal"
    assert "Metal needs an Apple GPU" in str(caught.value)


def test_imported_explicit_capable_engine_that_is_unavailable_stays_unavailable(
    tmp_path: Path,
) -> None:
    registry = _DeclaredRegistry(_metal(available=False, reason="Metal needs an Apple GPU"))

    with pytest.raises(EngineUnavailableError) as caught:
        asyncio.run(_submit_with(tmp_path, registry, "metal"))

    assert caught.value.blocker.engine == "metal"
    assert "Metal needs an Apple GPU" in caught.value.blocker.message


def test_resolve_imported_submission_is_one_named_function_beside_resolve_submission() -> None:
    from server.jobs.runtime.core import SubmissionResolution, resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    prepared = {"requested": "auto", "resolved": "full", "resolved_quadrants": 1234}

    resolution = asyncio.run(
        resolve_imported_submission(
            request, _AlwaysDeclaredRegistry(_metal(), _bempp()), symmetry_metadata=prepared
        )
    )

    assert isinstance(resolution, SubmissionResolution)
    assert resolution.engine_name == "metal"
    assert resolution.request.options.engine == "metal"
    assert resolution.symmetry_metadata["resolved_quadrants"] == 1234
    assert resolution.symmetry_metadata["solver_plan"]["engine"] == "metal"
    # Neither of the caller's inputs is edited in place.
    assert request.options.engine == "auto"
    assert "solver_plan" not in prepared

    parametric = SolveRequest.model_validate(
        {"design": {"formula": "OSSE", "L": 120, "a": 40}}
    )
    with pytest.raises(ValueError, match="imported geometry"):
        asyncio.run(
            resolve_imported_submission(parametric, _AlwaysDeclaredRegistry(_metal()))
        )


# BEAT CPU declares imported geometry for Fast. Declaring it is not the
# whole test: selection also reads the engine's symmetry domains, its imported
# features and its adapter's preflight, and refuses a ground plane everywhere.


def _beat_cpu(*, available: bool = True, reason: str = "test beat") -> EngineInfo:
    return EngineInfo(
        "beat-cpu",
        available,
        reason,
        "test",
        geometry_sources=("parametric", "imported"),
        symmetry_domains=("full", "half-yz", "quarter"),
    )


def _y_only_half() -> dict[str, Any]:
    symmetry = {
        "cut_planes": ["y0"],
        "planes": {
            "x0": {"accepted": False},
            "y0": {"accepted": True},
            "z0": {"accepted": False},
        },
    }
    return {"symmetry": symmetry, "polar_grid_derivation": polar_grid_from_symmetry(symmetry)}


async def _submit_record(
    tmp_path: Path,
    registry: Any,
    engine: str,
    record_changes: dict[str, Any] | None = None,
    *,
    mesh_text: str | None = None,
    ground_plane: bool = False,
) -> dict[str, Any]:
    kwargs = {} if mesh_text is None else {"mesh_text": mesh_text}
    tmp_path.mkdir(parents=True, exist_ok=True)
    runtime, ingest_id, _ = await _runtime_fixture(tmp_path, record_changes, **kwargs)
    runtime.engine_registry = registry  # type: ignore[assignment]
    request = _request(ingest_id)
    request.options.engine = engine
    request.options.ground_plane.enabled = ground_plane
    try:
        job_id = await runtime.submit(request)
        return runtime.store.get_job_row(job_id)
    finally:
        await runtime.shutdown()


def test_imported_auto_takes_beat_cpu_where_no_metal_runs(tmp_path: Path) -> None:
    registry = _DeclaredRegistry(
        _metal(available=False, reason="no Apple GPU"), _bempp(sources=("parametric", "imported")), _beat_cpu()
    )

    row = asyncio.run(_submit_with(tmp_path, registry, "auto"))

    assert row["config_json"]["options"]["engine"] == "beat-cpu"
    plan = row["config_summary_json"]["symmetry"]["solver_plan"]
    assert plan["engine"] == "beat-cpu"
    assert plan["eligibility_reasons"] == [
        "metal: unavailable (no Apple GPU)",
    ]


@pytest.mark.parametrize("beat_ready, quadrants, expected", [
    (True, 1234, "beat-cpu"), (False, 1234, "bempp"), (True, 12, "bempp"),
])
def test_imported_fast_auto_prefers_beat_cpu_and_retains_bempp_fallback(
    monkeypatch: pytest.MonkeyPatch, beat_ready: bool, quadrants: int, expected: str
) -> None:
    from server.jobs.runtime.core import plan_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    assert request.options.accuracy == "fast"
    registry = _DeclaredRegistry(
        _beat_cpu(available=beat_ready, reason="runtime provisioning"),
        _bempp(sources=("parametric", "imported")),
    )
    # The preflight and resolver both ask for adapters; neither should pause.
    async def get_engine(name):
        return SimpleNamespace(name=name)
    monkeypatch.setattr(registry, "get_engine", get_engine)
    plan = asyncio.run(plan_imported_submission(
        request, registry, symmetry_metadata={"resolved_quadrants": quadrants},
    ))

    assert plan["engine"] == expected
    assert [entry["name"] for entry in plan["engines"]] == ["beat-cpu", "bempp"]
    if expected == "bempp":
        assert plan["engines"][0]["solves"] is False
        assert plan["engines"][1]["solves"] is True


def test_imported_explicit_beat_cpu_refuses_a_y_only_half_by_name(tmp_path: Path) -> None:
    registry = _DeclaredRegistry(_metal(), _beat_cpu())

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_submit_record(tmp_path, registry, "beat-cpu", _y_only_half()))

    # The user's pick is refused with the reason and the engines that can
    # take this return here -- never swapped for one of them.
    assert caught.value.reason_code == "imported_engine_unsupported"
    assert "y-only half" in str(caught.value)
    assert "supply a whole model" in str(caught.value)
    assert "cut on x = 0" in str(caught.value)
    assert caught.value.details["engine"] == "beat-cpu"
    assert caught.value.details["reason_code"] == "imported_symmetry_unsupported_by_engine"
    assert caught.value.details["capable_engines"] == ["metal"]
    assert "Use Metal-BEM (different solver — results will differ)" in str(caught.value)


def test_imported_accurate_refuses_xz_half_without_switching_to_metal(tmp_path: Path) -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    request.options.accuracy = "accurate"
    registry = _AlwaysDeclaredRegistry(_metal(), _beat_cpu())
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(resolve_imported_submission(
            request,
            registry,
            symmetry_metadata={"resolved_quadrants": 12},
        ))
    assert "beat-cpu cannot solve" in str(caught.value)
    assert "Use Metal-BEM (different solver — results will differ)" in str(caught.value)
    assert caught.value.details["engine"] == "beat-cpu"


def test_imported_accurate_selects_ready_beat_gpu() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    request.options.accuracy = "accurate"
    beat_metal = EngineInfo(
        "beat-metal", True, "ready", "1",
        geometry_sources=("parametric",),
        symmetry_domains=("full", "half-yz", "quarter"),
    )
    resolution = asyncio.run(
        resolve_imported_submission(request, _AlwaysDeclaredRegistry(_metal(), beat_metal, _beat_cpu()))
    )

    assert resolution.engine_name == "beat-metal"
    assert resolution.request.options.accuracy == "accurate"
    assert resolution.request.options.engine == "beat-metal"


@pytest.mark.parametrize(
    ("platform", "metal_ready", "gpu", "expected"),
    [
        ("mac", True, "beat-metal", "metal"),
        ("cuda", False, "beat-cuda", "beat-cpu"),
        ("rocm", False, "beat-rocm", "beat-cpu"),
        ("cpu", False, None, "beat-cpu"),
    ],
)
def test_fast_auto_imported_resolution_keeps_legacy_platform_table(
    platform: str, metal_ready: bool, gpu: str | None, expected: str,
) -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    gpu_info = [] if gpu is None else [EngineInfo(
        gpu, True, platform, "1", geometry_sources=("parametric",),
        symmetry_domains=("full", "half-yz", "quarter"),
    )]
    engines = _AlwaysDeclaredRegistry(_metal(available=metal_ready), *gpu_info, _beat_cpu())
    resolved = asyncio.run(resolve_imported_submission(request, engines))
    assert resolved.engine_name == expected
    assert resolved.request.options.accuracy == "fast"


class _AlwaysDeclaredRegistry(_DeclaredRegistry):
    """A declared registry that hands out its engines on every call."""

    async def get_engine(self, name: str) -> Any:
        info = next((item for item in self.engines if item.name == name), None)
        return SimpleNamespace(name=name) if info is not None and info.available else None


def _fast_gpu(name: str, *, available: bool = True) -> EngineInfo:
    """A BEAT accelerator as the production detector declares it in Fast."""

    return EngineInfo(
        name, available, "test", "1", geometry_sources=("parametric",),
        symmetry_domains=("full", "half-yz", "quarter"),
    )


def test_explicit_beat_metal_takes_imported_geometry_in_fast() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "beat-metal"
    assert request.options.accuracy == "fast"
    engines = _AlwaysDeclaredRegistry(_metal(), _fast_gpu("beat-metal"), _beat_cpu())
    resolved = asyncio.run(resolve_imported_submission(request, engines))
    # The user's pick is kept: never swapped for Metal or BEAT CPU.
    assert resolved.engine_name == "beat-metal"
    assert resolved.request.options.accuracy == "fast"
    plan = resolved.symmetry_metadata["solver_plan"]
    assert plan["requested"] == "beat-metal"


@pytest.mark.parametrize("requested", ["auto", "metal", "beat-cpu"])
def test_the_fast_plan_offers_beat_metal_without_resolving_to_it(requested: str) -> None:
    """The selector's verdict is "if picked"; AUTO's resolution is unchanged."""

    from server.jobs.runtime.core import plan_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = requested
    engines = _AlwaysDeclaredRegistry(_metal(), _fast_gpu("beat-metal"), _beat_cpu())
    plan = asyncio.run(plan_imported_submission(request, engines))
    verdicts = {entry["name"]: entry for entry in plan["engines"]}
    assert verdicts["beat-metal"]["solves"] is True
    assert plan["engine"] == ("beat-cpu" if requested == "beat-cpu" else "metal")


def test_beat_cuda_fast_refusal_offers_beat_metal_and_never_an_empty_auto() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "beat-cuda"
    with_metal = _AlwaysDeclaredRegistry(
        _metal(available=False), _fast_gpu("beat-cuda"), _fast_gpu("beat-metal"),
        _beat_cpu(available=False),
    )
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(resolve_imported_submission(request, with_metal))
    assert "BEAT \u00b7 Metal" in str(caught.value) or "beat-metal" in str(caught.value)
    assert caught.value.details["capable_engines"] == ["beat-metal"]

    nothing = _AlwaysDeclaredRegistry(
        _metal(available=False), _fast_gpu("beat-cuda"), _beat_cpu(available=False)
    )
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(resolve_imported_submission(request, nothing))
    message = str(caught.value)
    assert "choose Accurate" in message
    assert "AUTO" not in message


@pytest.mark.parametrize("engine", ["beat-metal", "beat-cuda", "beat-rocm"])
@pytest.mark.parametrize("accuracy", ["fast", "accurate"])
def test_explicit_beat_gpu_not_detected_says_it_is_unavailable(
    engine: str, accuracy: str,
) -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = engine
    request.options.accuracy = accuracy
    with pytest.raises(EngineUnavailableError, match=f"'{engine}' is unavailable"):
        asyncio.run(resolve_imported_submission(request, _AlwaysDeclaredRegistry(_metal(), _beat_cpu())))


@pytest.mark.parametrize("engine", ["beat-cuda", "beat-rocm"])
def test_imported_plan_for_undetected_gpu_returns_unavailable(engine: str) -> None:
    from server.jobs.runtime.core import plan_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = engine
    plan = asyncio.run(plan_imported_submission(
        request, _AlwaysDeclaredRegistry(_metal(), _beat_cpu())
    ))

    assert plan["requested"] == engine
    assert plan["engine"] is None
    assert plan["code"] == "engine_unavailable"
    assert f"'{engine}' is unavailable" in plan["reason"]
    assert request.options.engine == engine


def test_explicit_beat_metal_fast_is_capable_in_the_imported_plan() -> None:
    from server.jobs.runtime.imported_refusals import _imported_capabilities

    infos = [_metal(), _fast_gpu("beat-metal"), _fast_gpu("beat-cuda"), _beat_cpu()]
    declared = _imported_capabilities(infos, "fast", "beat-metal")
    assert "imported" in declared["beat-metal"].geometry_sources
    assert "imported" not in declared["beat-cuda"].geometry_sources
    # Naming another engine, or AUTO, exposes no Fast accelerator.
    for engine in ("auto", "beat", "beat-cpu", "metal"):
        untouched = _imported_capabilities(infos, "fast", engine)
        assert "imported" not in untouched["beat-metal"].geometry_sources


@pytest.mark.parametrize("gpu", ["beat-cuda", "beat-rocm"])
def test_explicit_beat_cuda_or_rocm_fast_is_refused_with_the_real_way_forward(gpu: str) -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = gpu
    unprovisioned_cpu = _beat_cpu(available=False, reason="not provisioned")
    engines = _AlwaysDeclaredRegistry(
        _metal(), _fast_gpu(gpu), _fast_gpu("beat-metal"), unprovisioned_cpu
    )
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(resolve_imported_submission(request, engines))
    message = str(caught.value)
    assert "solves CAD returns only in Accurate" in message
    assert "choose Accurate" in message
    assert "Use beat-metal" in message
    assert "Use Metal-BEM (different solver — results will differ)" in message
    # A machine without a provisioned BEAT CPU is never sent to it.
    assert "CPU" not in message
    assert caught.value.reason_code == "imported_engine_unsupported"
    assert "beat-cpu" not in caught.value.details["capable_engines"]
    assert caught.value.details["capable_engines"] == ["beat-metal", "metal"]


@pytest.mark.parametrize("gpu", ["beat-metal", "beat-cuda", "beat-rocm"])
def test_explicit_beat_gpu_accurate_is_still_accepted(gpu: str) -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = gpu
    request.options.accuracy = "accurate"
    resolved = asyncio.run(
        resolve_imported_submission(request, _AlwaysDeclaredRegistry(_metal(), _fast_gpu(gpu)))
    )
    assert resolved.engine_name == gpu
    assert resolved.request.options.engine == gpu
    assert resolved.request.options.accuracy == "accurate"


def test_fast_auto_never_resolves_to_beat_metal_when_metal_is_absent() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request("wgi_" + "0" * 26)
    request.options.engine = "auto"
    engines = _AlwaysDeclaredRegistry(_metal(available=False), _fast_gpu("beat-metal"), _beat_cpu())
    assert asyncio.run(resolve_imported_submission(request, engines)).engine_name == "beat-cpu"


def test_imported_accurate_refuses_passive_cardioid_without_switching_to_metal() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request(
        "wgi_" + "0" * 26,
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.009471859930646809,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
    )
    request.options.engine = "auto"
    request.options.accuracy = "accurate"
    metal = EngineInfo(
        "metal", True, "ready", "1",
        geometry_sources=("parametric", "imported"),
        imported_features=("passive-cardioid",),
    )
    with pytest.raises(ImportedSolveRefusal, match="different solver — results will differ"):
        asyncio.run(resolve_imported_submission(request, _AlwaysDeclaredRegistry(metal, _beat_cpu())))


def test_imported_auto_passes_beat_cpu_over_for_a_y_only_half(tmp_path: Path) -> None:
    # Where Metal runs, AUTO still takes it: it mirrors every imported cut set.
    with_metal = _DeclaredRegistry(_metal(), _beat_cpu())
    row = asyncio.run(_submit_record(tmp_path / "metal", with_metal, "auto", _y_only_half()))
    assert row["config_json"]["options"]["engine"] == "metal"

    # The compatible Metal backend is absent; preparation/installation can lift
    # that blocker. The present BEAT CPU cannot mirror this domain.
    without_metal = _DeclaredRegistry(_metal(available=False, reason="no Apple GPU"), _beat_cpu())
    with pytest.raises(EngineUnavailableError) as caught:
        asyncio.run(_submit_record(tmp_path / "cpu", without_metal, "auto", _y_only_half()))
    assert caught.value.blocker.engine == "metal"
    assert "no Apple GPU" in str(caught.value)
    assert not any(r.kind == "use_engine" for r in caught.value.blocker.remedies)


@pytest.mark.parametrize("engine", ["auto", "metal", "beat-cpu"])
def test_an_imported_ground_plane_is_refused_at_submission_on_every_engine(
    tmp_path: Path, engine: str
) -> None:
    registry = _DeclaredRegistry(_metal(), _beat_cpu())
    full = {"symmetry": _symmetry_full(), "polar_grid_derivation": polar_grid_from_symmetry(_symmetry_full())}

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_submit_record(tmp_path, registry, engine, full, ground_plane=True))

    assert caught.value.reason_code == "imported_ground_plane_unsupported"
    assert "on any engine" in str(caught.value)


def _symmetry_full() -> dict[str, Any]:
    return {
        "cut_planes": [],
        "planes": {name: {"accepted": False} for name in ("x0", "y0", "z0")},
    }


def test_a_passive_cardioid_return_goes_only_to_an_engine_that_declares_it() -> None:
    from server.jobs.runtime.core import resolve_imported_submission

    request = _request(
        "wgi_" + "0" * 26,
        passive_cardioid_rear_volume_l=6.0,
        passive_cardioid_port_length_mm=25.0,
        model_port_area_m2=0.05,
        bem_port_area_m2=0.009471859930646809,
        port_area_source="user",
        passive_cardioid_foam_resistance_pa_s_m3=10_000.0,
    )
    metal_with_campaign = EngineInfo(
        "metal",
        True,
        "test",
        "test",
        geometry_sources=("parametric", "imported"),
        imported_features=("passive-cardioid",),
    )

    request.options.engine = "beat-cpu"
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(
            resolve_imported_submission(
                request, _AlwaysDeclaredRegistry(metal_with_campaign, _beat_cpu())
            )
        )
    assert caught.value.reason_code == "imported_engine_unsupported"
    assert caught.value.details["reason_code"] == "imported_feature_unsupported_by_engine"
    assert caught.value.details["capable_engines"] == ["metal"]
    assert "passive-cardioid" in str(caught.value)

    request.options.engine = "auto"
    resolution = asyncio.run(
        resolve_imported_submission(
            request, _AlwaysDeclaredRegistry(metal_with_campaign, _beat_cpu())
        )
    )
    assert resolution.engine_name == "metal"


class _AdapterRegistry(_DeclaredRegistry):
    """A declared registry whose adapters are the real ones."""

    async def get_engine(self, name: str) -> Any:
        from server.engines.registry import create_engine

        info = next((item for item in self.engines if item.name == name), None)
        return create_engine(name) if info is not None and info.available else None


# Admission compiles every requested source; this fixture must contain the
# three source tags in _geometry, not just the anchor source.
_TILTED_HALF_MESH = """$MeshFormat
2.2 0 8
$EndMeshFormat
$Nodes
4
1 0.01 0 0
2 0 0.02 0
3 0 0 0.03
4 0.01 0.02 0.03
$EndNodes
$Elements
4
1 2 2 1 1 1 2 3
2 2 2 101 2 1 2 4
3 2 2 102 3 2 3 4
4 2 2 103 4 1 3 4
$EndElements
"""


def test_the_beat_adapter_preflight_refuses_a_return_at_submission(tmp_path: Path) -> None:
    """A frame BEAT would have to move its mirror for is refused before a job exists."""

    angle = math.radians(30.0)
    tilted = {
        "axis": [math.sin(angle), 0.0, math.cos(angle)],
        "u": [math.cos(angle), 0.0, -math.sin(angle)],
        "v": [0.0, 1.0, 0.0],
        "origin_m": [0.0, 0.0, 0.0],
        "mouth_center_m": [0.0, 0.0, 0.0],
        "source_center_m": [0.0, 0.0, 0.0],
    }
    changes = {"anchor": {"instance_id": "i", "design_id": None, "throat_frame": tilted}}

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(
            _submit_record(
                tmp_path,
                _AdapterRegistry(_metal(available=False), _beat_cpu()),
                "beat-cpu",
                changes,
                mesh_text=_TILTED_HALF_MESH,
            )
        )

    assert caught.value.reason_code == "imported_engine_unsupported"
    assert caught.value.details["reason_code"] == "imported_return_unsupported_by_engine"
    # Metal is unavailable in this fixture, so nothing here can take it.
    assert caught.value.details["capable_engines"] == []
    assert "would move that plane" in str(caught.value)
    assert not any(r["kind"] == "use_engine" for r in caught.value.details["blocker"]["remedies"])


def _record_mesh_with_open_edges(tmp_path: Path, count: int | None) -> dict[str, Any]:
    """The shared record's ``mesh`` entry, with or without an open-edge count."""

    shape = tmp_path / "record-shape.msh"
    shape.write_text("$MeshFormat\n2.2 0 8\n$EndMeshFormat\n", encoding="utf-8")
    mesh = _record(shape)["mesh"]
    if count is not None:
        mesh["integrity"] = {"off_plane_open_edge_count": count}
    return mesh


@pytest.mark.parametrize(("open_edges", "named"), [(None, []), (0, ["bempp"])])
def test_an_explicit_refusal_names_only_engines_whose_own_verdict_takes_the_record(
    tmp_path: Path, open_edges: int | None, named: list[str]
) -> None:
    """"Engines that can" is each engine's own verdict, preflight included.

    BEAT · CPU cannot mirror a y-only half. BEMPP declares imported geometry
    and mirrors one, but its own preflight refuses a record that cannot show
    it has no free rim -- one with no open-edge count. The refusal used to
    name it from its declaration alone, while the selector showed it refused.
    With the count present BEMPP takes the record, and is named.
    """

    changes = _y_only_half()
    changes["mesh"] = _record_mesh_with_open_edges(tmp_path, open_edges)
    registry = _AdapterRegistry(
        _metal(available=False, reason="no Apple GPU"),
        _bempp(sources=("parametric", "imported")),
        _beat_cpu(),
    )

    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_submit_record(tmp_path / "submit", registry, "beat-cpu", changes))

    assert caught.value.details["engine"] == "beat-cpu"
    assert caught.value.details["reason_code"] == "imported_symmetry_unsupported_by_engine"
    assert caught.value.details["capable_engines"] == named
    assert [r["engine"] for r in caught.value.details["blocker"]["remedies"] if r["kind"] == "use_engine"] == named

    # The selector shows the same engines as able to take it, and the plan's
    # refusal names the same list.
    plan = asyncio.run(_plan(tmp_path / "plan", registry, "beat-cpu", changes))
    assert [name for name, entry in _verdicts(plan).items() if entry["solves"]] == named
    assert plan["readiness"] == caught.value.details["blocker"]


# The imported plan: every engine's verdict on one ingested return, read by the
# solver selector, from the same function a submission resolves with.


_POSITIVE_MESH = _TILTED_HALF_MESH


def _plan_request(ingest_id: str, engine: str, **geometry_changes: Any) -> SolveRequest:
    request = _request(ingest_id, **geometry_changes)
    request.options.engine = engine
    return request


async def _plan(
    tmp_path: Path,
    registry: Any,
    engine: str,
    record_changes: dict[str, Any] | None = None,
    *,
    ground_plane: bool = False,
    **geometry_changes: Any,
) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    runtime, ingest_id, _ = await _runtime_fixture(
        tmp_path, record_changes, mesh_text=_POSITIVE_MESH
    )
    runtime.engine_registry = registry  # type: ignore[assignment]
    request = _plan_request(ingest_id, engine, **geometry_changes)
    request.options.ground_plane.enabled = ground_plane
    try:
        return await runtime.plan_imported(request)
    finally:
        await runtime.shutdown()


def _verdicts(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in plan["engines"]}


@pytest.mark.parametrize("unrelated_error", [None, "driver.Sd must be positive finite"])
def test_driver_mass_refused_in_plan_and_submission_without_a_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unrelated_error: str | None
) -> None:
    if unrelated_error is not None:
        from hornlab_sim.methods import driver_coupling

        def fail(*args, **kwargs):
            raise ValueError(unrelated_error)

        monkeypatch.setattr(driver_coupling, "_effective_mmd", fail)
    registry = _DeclaredRegistry(_metal(), _beat_cpu())
    sources = [
        {"id": source, "required": source != "source-c",
         "observed": {"total_area_mm2": 21000.0}}
        for source in ("source-a", "source-b", "source-c")
    ]

    async def check() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path, {"sources": sources}, mesh_text=_POSITIVE_MESH
        )
        runtime.engine_registry = registry
        request = _request(ingest_id, drive_channels=[
            {"id": "left", "source_ids": ["source-a", "source-b"]},
            {"id": "right", "source_ids": ["source-c"], "driver": {
                "sd_cm2": 210.0, "bl_t_m": 10.5, "re_ohm": 5.3,
                "mms_g": 1.0, "cms_m_per_n": 4e-4, "rms_kg_per_s": 1.2,
            }},
        ])
        try:
            plan = await runtime.plan_imported(request)
            assert plan["engine"] is None
            assert plan["code"] == ("driver_invalid" if unrelated_error else "driver_mass_invalid")
            assert "Channel 'right'" in plan["reason"]
            if unrelated_error is None:
                assert "exceeds 50%" in plan["reason"]
                assert "Verify Sd in cm2 and Mms in grams" in plan["reason"]
            else:
                assert plan["reason"] == f"driver_invalid: Channel 'right': {unrelated_error}"
            assert all(entry["stage"] == "request" for entry in plan["engines"])
            with pytest.raises(ImportedSolveRefusal) as refused:
                await runtime.submit(request)
            assert str(refused.value) == plan["reason"]
            assert runtime.store.list_jobs() == ([], 0)
        finally:
            await runtime.shutdown()

    asyncio.run(check())


def test_missing_mass_helper_allows_plan_and_submission(tmp_path, monkeypatch, caplog) -> None:
    from hornlab_sim.methods import driver_coupling

    monkeypatch.delattr(driver_coupling, "_effective_mmd")

    async def check() -> None:
        sources = [
            {"id": source, "required": source != "source-c",
             "observed": {"total_area_mm2": 21000.0}}
            for source in ("source-a", "source-b", "source-c")
        ]
        runtime, ingest_id, _ = await _runtime_fixture(
            tmp_path, {"sources": sources}, mesh_text=_POSITIVE_MESH
        )
        runtime.engine_registry = _AlwaysRegistry(SimpleNamespace(name="metal"))
        request = _request(ingest_id, drive_channels=[
            {"id": "left", "source_ids": ["source-a", "source-b"]},
            {"id": "right", "source_ids": ["source-c"], "driver": {
                "sd_cm2": 210.0, "bl_t_m": 10.5, "re_ohm": 5.3,
                "mms_g": 1.0, "cms_m_per_n": 4e-4, "rms_kg_per_s": 1.2,
            }},
        ])
        try:
            plan = await runtime.plan_imported(request)
            assert plan["engine"] == "metal"
            job_id = await runtime.submit(request)
            assert runtime.store.get_job_row(job_id) is not None
        finally:
            await runtime.shutdown()

    asyncio.run(check())
    assert "Driver mass preflight unavailable" in caplog.text


def _open_half_observations(*, negative: bool, rigid_cut: bool = True, wg_cut: bool = False) -> dict[str, Any]:
    return {
        "domain_interpretation": {
            "reading": "as-shown",
            "observations": {
                "planes": {
                    "x0": {
                        "negative_vertices": 4965 if negative else 0,
                        "positive_vertices": 0 if negative else 4965,
                        "rim_edges": 149,
                        "rigid_cut_rim_edges": 149 if rigid_cut else 0,
                        "solver_plane": "x0",
                        "cap_triangles": 0,
                        "sources_bisected": ["source-a"],
                        "wg_cut": wg_cut,
                    },
                    "y0": {"rim_edges": 0, "rigid_cut_rim_edges": 0, "solver_plane": "y0", "wg_cut": False},
                    "z0": {"rim_edges": 0, "rigid_cut_rim_edges": 0, "solver_plane": "z0", "wg_cut": False},
                },
            },
        },
    }


@pytest.mark.parametrize("negative", [True, False], ids=["negative-side", "positive-side"])
@pytest.mark.parametrize("engine", ["auto", "metal", "beat-cpu", "bempp"])
def test_open_half_refused_in_plan_and_submission_before_engine_selection(
    tmp_path: Path, negative: bool, engine: str
) -> None:
    changes = {**_domain_changes([]), **_open_half_observations(negative=negative)}
    registry = _DeclaredRegistry(
        _metal(), _bempp(sources=("parametric", "imported")), _beat_cpu()
    )
    message = (
        "The model is open along x = 0 (149 rim edges), so WG would solve half a "
        "speaker in free space. Send the uncut model — WG finds the symmetry "
        "and reduces it automatically."
    )

    plan = asyncio.run(_plan(tmp_path / "plan", registry, engine, changes))
    assert plan["engine"] is None
    assert plan["code"] == "imported_open_half_shell"
    assert plan["reason"] == f"imported_open_half_shell: {message}"
    assert all(
        verdict["stage"] == "request" and verdict["code"] == "imported_open_half_shell"
        and verdict["reason"] == message
        for verdict in plan["engines"]
    )
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_submit_record(tmp_path / "submit", registry, engine, changes))
    assert caught.value.reason_code == "imported_open_half_shell"
    assert str(caught.value) == plan["reason"]


def test_standalone_source_sheet_with_no_cut_evidence_remains_eligible(tmp_path: Path) -> None:
    # A source sheet can have a free edge on the plane, the plane can pass
    # through it, and it can lie to one side. Its own boundary is not a cut in
    # the rigid shell, so it must not be mistaken for half a loudspeaker.
    changes = {**_domain_changes([]), **_open_half_observations(negative=False, rigid_cut=False)}
    row = asyncio.run(_submit_record(tmp_path, _DeclaredRegistry(_metal()), "metal", changes))
    assert row["config_json"]["options"]["engine"] == "metal"


def test_legacy_record_without_observations_is_checked_at_every_entry(tmp_path: Path) -> None:
    """An earlier record's verified mesh exposes an enclosure-only cut."""

    calls: list[str] = []

    class RecordingEngine:
        name = "metal"

        async def run(self, *_args: Any, **_kwargs: Any) -> EngineRunResult:
            calls.append("run")
            raise AssertionError("legacy cut reached the engine")

    async def scenario() -> None:
        runtime, ingest_id, record = await _runtime_fixture(
            tmp_path,
            {**_domain_changes([]), "domain_interpretation": None},
            mesh_text=_quarter_box_mesh(inverted=False, offset_yz=True),
        )
        assert record["domain_interpretation"] is None
        runtime.engine_registry = _AlwaysRegistry(RecordingEngine())  # type: ignore[assignment]
        request = _request(ingest_id)
        try:
            plan = await runtime.plan_imported(request)
            assert plan["code"] == "imported_open_half_shell"
            assert all(item["code"] == "imported_open_half_shell" for item in plan["engines"])
            with pytest.raises(ImportedSolveRefusal) as submitted:
                await runtime.submit(request)
            assert submitted.value.reason_code == "imported_open_half_shell"

            # Simulate a queued row persisted by an earlier build, then restart.
            await runtime.shutdown()
            recovered = JobRuntime(
                JobStore(tmp_path / "jobs.db"),
                engine_registry=_AlwaysRegistry(RecordingEngine()),  # type: ignore[arg-type]
                cadlink_store=CadLinkStore(tmp_path / "cadlink.db"),
            )
            queued_id = "legacy-queued"
            now = datetime.now(timezone.utc).isoformat()
            recovered.store.initialize()
            recovered.store.create_job(
                {
                    "id": queued_id, "status": "queued", "created_at": now,
                    "updated_at": now, "queued_at": now,
                    "config_json": request.model_dump(mode="json"),
                    "config_summary_json": {},
                    "task_metadata": {"symmetry": {"resolved_quadrants": 1234}},
                    "progress": 0, "has_results": False,
                    "has_mesh_artifact": False, "stage": "queued",
                    "stage_message": "Queued",
                },
                initial_event=("queued", {"status": "queued"}),
            )
            await recovered.start()
            await recovered.wait_idle()
            row = recovered.store.get_job_row(queued_id)
            assert row["status"] == "error"
            assert "imported_open_half_shell" in row["error_message"]
            with pytest.raises(ImportedSolveRefusal) as retried:
                await recovered.retry(queued_id)
            assert retried.value.reason_code == "imported_open_half_shell"
            assert calls == []
            await recovered.shutdown()
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_legacy_record_whose_mesh_cannot_be_observed_asks_for_a_fresh_send(tmp_path: Path) -> None:
    from server.jobs.runtime.imported_refusals import _imported_open_half_refusal

    empty = tmp_path / "empty.msh"
    empty.write_text("$MeshFormat\n2.2 0 8\n$EndMeshFormat\n", encoding="utf-8")
    record = {**_record(empty), **_domain_changes([]), "domain_interpretation": None}
    unreadable = _imported_open_half_refusal(record, empty.read_text(encoding="utf-8"))
    assert unreadable is not None
    assert unreadable[0] == "ingest_domain_observations_unavailable"
    assert "Send the model again" in unreadable[1]

    missing = {**record, "mesh_store_path": str(tmp_path / "gone.msh")}
    unavailable = _imported_open_half_refusal(missing)
    assert unavailable is not None
    assert unavailable[0] == "ingest_domain_observations_unavailable"


@pytest.mark.parametrize("kind", ["declared-half", "wg-cut-full"])
def test_validated_reduction_remains_eligible_despite_an_open_rim(
    tmp_path: Path, kind: str
) -> None:
    planes = ["x0"] if kind == "declared-half" else ["x0", "y0"]
    changes = {
        **_domain_changes(planes),
        **_open_half_observations(negative=False, wg_cut=kind == "wg-cut-full"),
    }
    row = asyncio.run(
        _submit_record(
            tmp_path, _DeclaredRegistry(_metal()), "metal", changes,
            mesh_text=_quarter_box_mesh(inverted=False),
        )
    )
    assert row["config_json"]["options"]["engine"] == "metal"


def test_the_imported_plan_names_every_engines_verdict_and_the_resolved_engine(
    tmp_path: Path,
) -> None:
    registry = _AdapterRegistry(
        _metal(available=False, reason="no Apple GPU"), _bempp(), _beat_cpu()
    )

    plan = asyncio.run(_plan(tmp_path, registry, "auto"))

    assert plan["engine"] == "beat-cpu"
    assert plan["code"] is None
    assert plan["domain"] == "half_yz"
    verdicts = _verdicts(plan)
    assert list(verdicts) == ["metal", "beat-cpu", "bempp"]
    assert verdicts["metal"]["solves"] is False
    assert verdicts["metal"]["stage"] == "availability"
    assert verdicts["metal"]["reason"] == "unavailable (no Apple GPU)"
    assert verdicts["bempp"]["solves"] is False
    assert verdicts["bempp"]["reason"] == "does not solve imported CAD geometry"
    assert verdicts["beat-cpu"]["solves"] is True


def test_the_imported_plan_refuses_an_explicit_engine_without_swapping_it(
    tmp_path: Path,
) -> None:
    registry = _AdapterRegistry(_metal(), _bempp(), _beat_cpu())

    plan = asyncio.run(_plan(tmp_path, registry, "bempp"))

    # The user's pick is refused with the engines that could, never swapped.
    assert plan["engine"] is None
    assert plan["requested"] == "bempp"
    assert plan["code"] == "imported_engine_unsupported"
    assert "Use Metal-BEM (different solver — results will differ)" in plan["reason"]
    assert "beat-cpu" in plan["reason"]
    assert _verdicts(plan)["metal"]["solves"] is True


def test_the_imported_plan_marks_every_engine_for_a_request_no_engine_takes(
    tmp_path: Path,
) -> None:
    registry = _AdapterRegistry(_metal(), _beat_cpu())
    full = {
        "symmetry": _symmetry_full(),
        "polar_grid_derivation": polar_grid_from_symmetry(_symmetry_full()),
    }

    plan = asyncio.run(_plan(tmp_path, registry, "auto", full, ground_plane=True))

    assert plan["engine"] is None
    assert plan["code"] == "imported_ground_plane_unsupported"
    assert {entry["stage"] for entry in plan["engines"]} == {"request"}
    assert not any(entry["solves"] for entry in plan["engines"])


async def _asgi_post(app: FastAPI, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """POST through the ASGI app, as the legacy-wire test above does."""

    payload = json.dumps(body).encode("utf-8")
    sent: list[dict[str, Any]] = []
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if delivered:
            return {"type": "http.disconnect"}
        delivered = True
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"127.0.0.1"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode("ascii")),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 80),
        },
        receive,
        send,
    )
    start = next(item for item in sent if item["type"] == "http.response.start")
    raw = b"".join(item.get("body", b"") for item in sent if item["type"] == "http.response.body")
    return int(start["status"]), json.loads(raw)


def test_the_imported_plan_route_answers_and_refuses_through_http(tmp_path: Path) -> None:
    async def scenario() -> tuple[tuple[int, dict[str, Any]], tuple[int, dict[str, Any]]]:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, mesh_text=_POSITIVE_MESH)
        runtime.engine_registry = _AdapterRegistry(_metal(), _beat_cpu())  # type: ignore[assignment]
        app = FastAPI()
        app.include_router(create_jobs_router(runtime))
        try:
            answered = await _asgi_post(
                app,
                "/api/solve/imported-plan",
                _plan_request(ingest_id, "beat-cpu").model_dump(mode="json"),
            )
            missing = await _asgi_post(
                app,
                "/api/solve/imported-plan",
                _plan_request("wgi_" + "9" * 26, "auto").model_dump(mode="json"),
            )
        finally:
            await runtime.shutdown()
        return answered, missing

    (status, answered), (missing_status, missing) = asyncio.run(scenario())

    assert status == 200
    assert answered["engine"] == "beat-cpu"
    assert {entry["name"] for entry in answered["engines"]} == {"metal", "beat-cpu"}
    assert missing_status == 422
    assert "ingest_not_found" in json.dumps(missing)


# The guard the solver-choice structure asks for: for every engine the real
# detector registers, and each kind of return, the selector's verdict and the
# explicit submission's outcome follow from that engine's declaration alone.


def _y_only_changes() -> dict[str, Any]:
    return _y_only_half()


def _domain_changes(planes: list[str]) -> dict[str, Any]:
    symmetry = {
        "cut_planes": list(planes),
        "planes": {name: {"accepted": name in planes} for name in ("x0", "y0", "z0")},
    }
    # The throat on both mirror planes, as a symmetric return's is; the shared
    # fixture's sits 80 mm up, which an engine's own preflight may refuse.
    on_planes = {
        "axis": [0.0, 0.0, 1.0],
        "origin_m": [0.0, 0.0, 0.0],
        "u": [1.0, 0.0, 0.0],
        "v": [0.0, 1.0, 0.0],
        "mouth_center_m": [0.0, 0.0, 0.0],
        "source_center_m": [0.0, 0.0, 0.0],
    }
    return {
        "symmetry": symmetry,
        "polar_grid_derivation": polar_grid_from_symmetry(symmetry),
        "anchor": {"instance_id": "i", "design_id": None, "throat_frame": on_planes},
    }


_CARDIOID = {
    "passive_cardioid_rear_volume_l": 6.0,
    "passive_cardioid_port_length_mm": 25.0,
    "model_port_area_m2": 0.05,
    "bem_port_area_m2": 0.009471859930646809,
    "port_area_source": "user",
    "passive_cardioid_foam_resistance_pa_s_m3": 10_000.0,
}

@dataclass(frozen=True)
class _GuardFixture:
    """One kind of imported return, as the facts that decide which engines take it."""

    planes: tuple[str, ...] = ()
    #: The record's off-plane open-edge count; None for a record too old to say.
    open_edge_count: int | None = 0
    #: A throat frame BEAT would have to rotate its mirror plane out of place for.
    tilted: bool = False
    cardioid: bool = False
    ground_plane: bool = False


_GUARD_FIXTURES = {
    "full": _GuardFixture(),
    "x0-half": _GuardFixture(planes=("x0",)),
    "y0-half": _GuardFixture(planes=("y0",)),
    "quarter": _GuardFixture(planes=("x0", "y0")),
    "ground-plane": _GuardFixture(ground_plane=True),
    "passive-cardioid": _GuardFixture(cardioid=True),
    # Each refused by one engine's own adapter preflight, the stage only the
    # record and its mesh can answer, and never by a declaration.
    "tilted-x0-half": _GuardFixture(planes=("x0",), tilted=True),
    "no-open-edge-count": _GuardFixture(planes=("x0",), open_edge_count=None),
}

_GUARD_QUADRANTS = {(): 1234, ("x0",): 14, ("y0",): 12, ("x0", "y0"): 1}


def _tilted_throat_frame() -> dict[str, list[float]]:
    """A throat axis tilted 30 degrees about y: BEAT's rotation would move x = 0."""

    angle = math.radians(30.0)
    return {
        "axis": [math.sin(angle), 0.0, math.cos(angle)],
        "u": [math.cos(angle), 0.0, -math.sin(angle)],
        "v": [0.0, 1.0, 0.0],
        "origin_m": [0.0, 0.0, 0.0],
        "mouth_center_m": [0.0, 0.0, 0.0],
        "source_center_m": [0.0, 0.0, 0.0],
    }


def _guard_expected_capable(fixture: _GuardFixture, assembly_backend: str) -> set[str]:
    """Which engines should take the return, from what each is documented to do.

    Written from the capability record, not read back from the detector, so a
    declaration that drifts -- BEMPP offering imported geometry on numba -- is
    caught rather than echoed back as the prediction:

    * Metal mirrors every imported domain and runs the passive cardioid;
    * BEAT CPU mirrors full, x0-half and quarter domains, runs no campaign,
      and needs a frame that leaves its mirror plane where it is; an explicit
      BEAT Metal pick takes the same returns, in Fast as well as Accurate;
    * BEMPP takes imported geometry only while it assembles on OpenCL, runs no
      campaign, and needs a record that shows it has no free rim;
    * no engine takes a ground plane under imported geometry.
    """

    if fixture.ground_plane:
        return set()
    capable = {"metal"}
    if fixture.planes != ("y0",) and not fixture.cardioid and not fixture.tilted:
        capable.update({"beat-cpu", "beat-metal"})
    if (
        assembly_backend == "opencl"
        and not fixture.cardioid
        and fixture.open_edge_count == 0
    ):
        capable.add("bempp")
    return capable


class _DetectedRegistry:
    """The production detector's declarations, every probe available, real adapters."""

    def __init__(self, engines: list[EngineInfo]) -> None:
        self.engines = tuple(engines)

    async def capabilities(self) -> tuple[EngineInfo, ...]:
        return self.engines

    async def get_engine(self, name: str) -> Any:
        from server.engines.registry import create_engine

        return create_engine(name)

    async def unavailable_reason(self, name: str) -> str | None:
        return None


@pytest.mark.parametrize("assembly_backend", ["numba", "opencl"])
@pytest.mark.parametrize("fixture", sorted(_GUARD_FIXTURES))
def test_imported_outcomes_follow_from_each_engines_declared_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str, assembly_backend: str
) -> None:
    """The selector and the submission follow each engine's own capability.

    For every engine the real detector registers -- BEMPP probed on both of its
    assembly backends -- and each kind of return, the plan's verdict and the
    explicit submission agree with the prediction: the engine's declaration
    plus its adapter's own preflight on this record, asked directly. And the
    engines that take the return are the ones each is documented to take.
    """

    from server.engines.registry import create_engine, detect_engines, engine_supports_symmetry
    from server.jobs.runtime.core import resolve_imported_submission
    from server.solver import beat, bempp, official_beat

    available = {"available": True, "reason": "ok", "version": "t"}
    monkeypatch.setattr(metal, "metal_status", lambda: dict(available))
    monkeypatch.setattr(
        bempp,
        "bempp_status",
        lambda: dict(available, assembly_backend=assembly_backend),
    )
    monkeypatch.setattr(
        beat,
        "beat_backend_statuses",
        lambda: {name: dict(available, backend=name) for name in beat.BEAT_BACKENDS},
    )
    # The unset provider is official; stub its readiness alongside HBB so the
    # declaration/adapter contract is tested without a machine runtime.
    monkeypatch.setattr(
        official_beat,
        "production_statuses",
        lambda: {name: dict(available, backend=name) for name in beat.BEAT_BACKENDS},
    )
    engines = detect_engines(environ={})
    registry = _DetectedRegistry(engines)
    facts = _GUARD_FIXTURES[fixture]
    quadrants = _GUARD_QUADRANTS[facts.planes]
    geometry_changes = _CARDIOID if facts.cardioid else {}
    needed = {"passive-cardioid"} if facts.cardioid else set()
    record_changes = _domain_changes(list(facts.planes))
    record_changes["mesh"] = _record_mesh_with_open_edges(tmp_path, facts.open_edge_count)
    if facts.tilted:
        record_changes["anchor"] = {
            "instance_id": "i",
            "design_id": None,
            "throat_frame": _tilted_throat_frame(),
        }

    async def scenario() -> dict[str, tuple[bool, bool, bool, str | None]]:
        runtime, ingest_id, record = await _runtime_fixture(
            tmp_path, record_changes, mesh_text=_POSITIVE_MESH
        )
        runtime.engine_registry = registry  # type: ignore[assignment]
        outcomes: dict[str, tuple[bool, bool, bool, str | None]] = {}
        try:
            for info in engines:
                request = _plan_request(ingest_id, info.name, **geometry_changes)
                request.options.ground_plane.enabled = facts.ground_plane
                declared = (
                    (
                        "imported" in info.geometry_sources
                        # An explicit beat-metal pick takes imported geometry in
                        # Fast (the plan request's accuracy) as well as Accurate.
                        or info.name == "beat-metal"
                    )
                    and engine_supports_symmetry(info, quadrants)
                    and needed <= set(info.imported_features)
                    and not facts.ground_plane
                )
                # The adapter's own verdict on this record, asked directly: the
                # stage the plan and the submission must both run.
                preflight = (
                    getattr(create_engine(info.name), "imported_preflight", None)
                    if declared
                    else None
                )
                predicted = declared and (
                    not callable(preflight) or preflight(record, _POSITIVE_MESH) is None
                )
                # Isolate declarations and preflight; setup admission has a parity table.
                from server.jobs.runtime.core import plan_imported_submission
                plan = await plan_imported_submission(
                    request, registry,
                    symmetry_metadata=_imported_symmetry_metadata(record, "auto"),
                    imported_record=record, imported_msh_text=_POSITIVE_MESH,
                )
                verdict = next(
                    (entry for entry in plan["engines"] if entry["name"] == info.name),
                    {},
                )
                try:
                    resolution = await resolve_imported_submission(
                        request,
                        registry,
                        symmetry_metadata=_imported_symmetry_metadata(record, "auto"),
                        imported_record=record,
                        imported_msh_text=_POSITIVE_MESH,
                    )
                    submitted = resolution.engine_name == info.name
                except (ImportedSolveRefusal, EngineUnavailableError):
                    submitted = False
                outcomes[info.name] = (
                    predicted,
                    bool(verdict.get("solves", False)),
                    submitted,
                    verdict.get("stage"),
                )
        finally:
            await runtime.shutdown()
        return outcomes

    outcomes = asyncio.run(scenario())

    assert outcomes, "the detector registered no engine"
    for name, (predicted, listed, submitted, _stage) in outcomes.items():
        assert listed == predicted, f"{fixture}/{assembly_backend}: selector verdict for {name}"
        assert submitted == predicted, f"{fixture}/{assembly_backend}: submission outcome for {name}"
    capable = {name for name, (predicted, _, _, _) in outcomes.items() if predicted}
    assert capable == _guard_expected_capable(facts, assembly_backend), (
        f"{fixture}/{assembly_backend}"
    )
    # The preflight fixtures are refused where they claim to be: at the
    # adapter's preflight, the stage a declaration-only guard cannot see.
    if fixture == "tilted-x0-half":
        assert outcomes["beat-cpu"][3] == "preflight"
    if fixture == "no-open-edge-count" and assembly_backend == "opencl":
        assert outcomes["bempp"][3] == "preflight"


def test_a_job_keeps_the_cad_provenance_it_was_submitted_with(tmp_path: Path) -> None:
    """R11: the CAD record rides on the job, not on the wire request."""

    provenance = {
        "operation_id": "op-1",
        "setup": {"revision_id": "wgs_a", "digest": "d" * 64, "origin": "wg_defaults"},
        "frame": {"axis": "+z", "provenance": "automatic", "confirmed": False, "requirement": {}},
        "preparation": {"preparation_id": "wgi_a", "approvals": []},
    }

    async def scenario() -> None:
        runtime, ingest_id, _record_data = await _runtime_fixture(tmp_path)
        try:
            request = _request(ingest_id)
            wire_before = request.model_dump(mode="json")
            job_id = await runtime.submit(request, cad_provenance=provenance)
            row = runtime.store.get_job_row(job_id)
            assert row is not None
            assert row["task_metadata"]["cad"] == provenance
            assert runtime._serialize_job(row)["cad_provenance"] == provenance
            # Nothing of it reaches the stored wire request.
            assert row["config_json"] == SolveRequest.model_validate(
                row["config_json"]
            ).model_dump(mode="json")
            assert "cad" not in json.dumps(row["config_json"]).replace("cad-import", "")
            assert request.model_dump(mode="json") == wire_before
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


# Axial source motion selects its engine from the resolved source axes: BEAT
# drives an axial source only along +-z, Metal and BEMPP along any axis.


def _flat_axial_msh(tilt_degrees: float) -> str:
    """AXIAL_MSH with every source face tilted about x: its axis is (0, -sin, cos)."""

    tilt = math.radians(tilt_degrees)
    rows = AXIAL_MSH.splitlines()
    nodes = rows.index("$Nodes")
    rows[nodes + 4] = f"3 0 {0.01 * math.cos(tilt):.12g} {0.01 * math.sin(tilt):.12g}"
    return "\n".join(rows) + "\n"


def _axial_geometry_changes() -> dict[str, Any]:
    return {
        "drive_channels": [
            {"id": "left", "source_ids": ["source-a", "source-b"], "motion": "axial"},
            {"id": "right", "source_ids": ["source-c"]},
        ]
    }


async def _resolve_axial(tmp_path: Path, registry: Any, engine: str, mesh_text: str, planes: bool = True):
    from server.jobs.runtime.core import resolve_imported_submission

    tmp_path.mkdir(parents=True, exist_ok=True)
    changes: dict[str, Any] = {"mesh": _record_mesh_with_open_edges(tmp_path, 0)}
    runtime, ingest_id, record = await _runtime_fixture(tmp_path, changes, mesh_text=mesh_text)
    try:
        request = _request(ingest_id, **_axial_geometry_changes())
        request.options.engine = engine
        return await resolve_imported_submission(
            request,
            registry,
            symmetry_metadata={"resolved_quadrants": 14 if planes else 1234},
            imported_record={**record, "ingest_id": ingest_id},
            imported_msh_text=mesh_text,
        )
    finally:
        await runtime.shutdown()


def test_auto_takes_beat_for_an_axis_along_z_and_passes_it_over_for_a_tilted_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.solver import bempp as bempp_module

    # A BEMPP whose module takes explicit axes, whatever the installed one is.
    monkeypatch.setattr(bempp_module, "SolveConfig", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(bempp_module, "_load_api", lambda: True)
    metal_off = _metal(available=False, reason="no Apple GPU")
    flat = asyncio.run(
        _resolve_axial(tmp_path / "flat", _AdapterRegistry(metal_off, _beat_cpu()), "auto", _flat_axial_msh(0.0))
    )
    assert flat.engine_name == "beat-cpu"

    # 10 degrees off z: BEAT cannot drive it, so with nothing else the refusal
    # names BEAT's reason; with BEMPP present AUTO takes BEMPP instead.
    tilted = _flat_axial_msh(10.0)
    with pytest.raises(EngineUnavailableError, match="z axis only"):
        asyncio.run(
            _resolve_axial(tmp_path / "tilted", _AdapterRegistry(metal_off, _beat_cpu()), "auto", tilted)
        )
    registry = _AdapterRegistry(metal_off, _beat_cpu(), _bempp(sources=("parametric", "imported")))
    other = asyncio.run(_resolve_axial(tmp_path / "other", registry, "auto", tilted))
    assert other.engine_name == "bempp"
    # An explicit BEAT is refused by name, never swapped.
    with pytest.raises(ImportedSolveRefusal, match="z axis only") as caught:
        asyncio.run(_resolve_axial(tmp_path / "explicit", registry, "beat-cpu", tilted))
    assert caught.value.details["capable_engines"] == ["bempp"]


def test_a_closed_axial_source_is_refused_for_every_engine_before_a_job(tmp_path: Path) -> None:
    tetra = "\n".join(
        [
            "$MeshFormat", "2.2 0 8", "$EndMeshFormat", "$Nodes", "4",
            "1 0 0 0", "2 0.01 0 0", "3 0 0.01 0", "4 0 0 0.01", "$EndNodes",
            "$Elements", "4",
            "1 2 2 101 101 1 3 2", "2 2 2 101 101 1 2 4", "3 2 2 101 101 2 3 4", "4 2 2 101 101 3 1 4",
            "$EndElements", "",
        ]
    )
    registry = _AdapterRegistry(_metal(), _beat_cpu())
    with pytest.raises(ImportedSolveRefusal) as caught:
        asyncio.run(_resolve_axial(tmp_path, registry, "auto", tetra))
    assert caught.value.reason_code == "imported_axial_source_unresolvable"
    assert "tag 101" in str(caught.value) and "no outward axis" in str(caught.value)


def test_a_module_that_rejects_source_axes_makes_metal_unavailable_not_a_frame_axis_solve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})
    monkeypatch.setattr(metal, "ObservationConfig", lambda **kwargs: SimpleNamespace(**kwargs))
    seen: list[dict[str, Any]] = []

    def old_config(**kwargs: Any) -> SimpleNamespace:
        seen.append(kwargs)
        if "source_axes" in kwargs:
            raise TypeError("native_config() got an unexpected keyword argument 'source_axes'")
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(metal, "native_config", old_config)
    monkeypatch.setattr(
        metal, "native_solve_multi_source",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("must not solve")),
    )
    request = _request("wgi_" + "0" * 26)
    request.geometry.drive_channels[1].motion = "axial"
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(AXIAL_MSH, encoding="utf-8")

    with pytest.raises(metal.MetalUnavailable, match="does not support per-source axial axes"):
        metal.solve_imported_metal_from_msh_text(AXIAL_MSH, request, _record(mesh_path))

    assert "source_axes" in seen[-1]


def test_metal_and_bempp_preflight_refuse_axial_when_their_module_lacks_source_axes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dataclasses

    import hornlab_metal_bem

    @dataclasses.dataclass
    class OldConfig:
        freq_min_hz: float = 0.0

    channels = _request("wgi_" + "0" * 26, **_axial_geometry_changes()).geometry.drive_channels
    plain = _request("wgi_" + "0" * 26).geometry.drive_channels
    monkeypatch.setattr(hornlab_metal_bem, "SolveConfig", OldConfig)
    assert metal.MetalEngine().imported_preflight({}, "", drive_channels=channels) == (
        "Installed hornlab-metal-bem does not support per-source axial axes."
    )
    assert metal.MetalEngine().imported_preflight({}, "", drive_channels=plain) is None
    assert metal.MetalEngine().imported_preflight({}, "") is None

    class NewConfig(OldConfig):
        source_axes: dict | None = None

    monkeypatch.setattr(hornlab_metal_bem, "SolveConfig", dataclasses.dataclass(NewConfig))
    assert metal.MetalEngine().imported_preflight({}, "", drive_channels=channels) is None


def test_auto_skips_metal_for_axial_when_its_module_lacks_source_axes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import dataclasses

    import hornlab_metal_bem

    @dataclasses.dataclass
    class OldConfig:
        freq_min_hz: float = 0.0

    monkeypatch.setattr(hornlab_metal_bem, "SolveConfig", OldConfig)
    registry = _AdapterRegistry(_metal(), _beat_cpu())
    picked = asyncio.run(_resolve_axial(tmp_path, registry, "auto", _flat_axial_msh(0.0)))
    assert picked.engine_name == "beat-cpu"
    with pytest.raises(ImportedSolveRefusal, match="does not support per-source axial axes"):
        asyncio.run(_resolve_axial(tmp_path / "explicit", registry, "metal", _flat_axial_msh(0.0)))


def test_retry_refuses_a_run_whose_axial_sources_were_solved_under_the_frame_axis_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def results(**channel_metadata: Any) -> str:
        return json.dumps({"channels": {"left": {"metadata": {"source_motion": "axial", **channel_metadata}}}})

    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, mesh_text=AXIAL_MSH)
        runtime.engine_registry = _AlwaysRegistry(_HoldingEngine())  # type: ignore[assignment]
        try:
            request = _request(ingest_id, **_axial_geometry_changes())
            source_id = await runtime.submit(request)
            # No stored result yet: nothing was solved under the old rule.
            await runtime.retry(source_id)

            monkeypatch.setattr(runtime.store, "get_results_text", lambda _job: results())
            with pytest.raises(ImportedSolveRefusal, match="earlier frame-axis rule") as caught:
                await runtime.retry(source_id)
            assert caught.value.reason_code == "imported_axial_legacy_retry"
            assert "new solve" in str(caught.value)

            # Explicitly legacy, or no motion metadata at all, or the channel
            # missing: none shows a per-source-axis solve, so none may retry.
            for text in (
                results(axial_contract="legacy-frame-axis-v1"),
                json.dumps({"channels": {"left": {"metadata": {}}}}),
                json.dumps({"channels": {}}),
            ):
                monkeypatch.setattr(runtime.store, "get_results_text", lambda _job, text=text: text)
                with pytest.raises(ImportedSolveRefusal) as legacy:
                    await runtime.retry(source_id)
                assert legacy.value.reason_code == "imported_axial_legacy_retry"

            monkeypatch.setattr(
                runtime.store, "get_results_text",
                lambda _job: results(axial_contract="per-source-axis-v2"),
            )
            await runtime.retry(source_id)
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


@pytest.mark.skipif(
    not _metal_config_has_source_axes(),
    reason="installed hornlab-metal-bem lacks SolveConfig.source_axes",
)
@pytest.mark.parametrize(
    "motions",
    [("axial", "axial"), ("normal", "axial"), ("axial", "normal")],
    ids=["all-axial", "mixed", "mixed-reversed"],
)
def test_real_metal_config_takes_axial_sources_whatever_the_mix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, motions: tuple[str, str]
) -> None:
    """The module's own SolveConfig validates the axes against declared tags."""

    captured: dict[str, Any] = {}
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})

    def solve_multi(_mesh: str, sources: list[dict[int, complex]], config: Any, frequencies_hz: Any = None):
        captured["config"] = config
        return [_native_result() for _ in sources]

    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    request = _request("wgi_" + "0" * 26)
    request.options.frequencies_hz = [100.0, 200.0]
    for channel, motion in zip(request.geometry.drive_channels, motions, strict=True):
        channel.motion = motion
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(AXIAL_MSH, encoding="utf-8")
    record = _record(mesh_path)
    record["anchor"] = {"instance_id": None, "design_id": None, "throat_frame": None}
    record["normalisation"] = {"assembly_frame_is_solver_frame": True}

    metal.solve_imported_metal_from_msh_text(AXIAL_MSH, request, record)

    config = captured["config"]
    axial_tags = {101, 102, 103} if motions == ("axial", "axial") else (
        {103} if motions[1] == "axial" else {101, 102}
    )
    assert set(config.source_axes) == axial_tags
    assert {101, 102, 103} <= set(config.velocity_sources)


@pytest.mark.skipif(
    not _metal_config_has_source_axes(),
    reason="installed hornlab-metal-bem lacks SolveConfig.source_axes",
)
def test_real_metal_config_takes_a_single_axial_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(metal, "metal_status", lambda: {"available": True, "reason": "ok"})

    def solve_multi(_mesh: str, sources: list[dict[int, complex]], config: Any, frequencies_hz: Any = None):
        captured["config"] = config
        return [_native_result() for _ in sources]

    monkeypatch.setattr(metal, "native_solve_multi_source", solve_multi)
    request = _request(
        "wgi_" + "0" * 26,
        drive_channels=[{"id": "tweeter", "source_ids": ["source-a"], "motion": "axial"}],
        mesh={"rigid_size_mm": 8.0, "transition_mm": 20.0, "source_size_mm": {"source-a": 3.0}},
    )
    request.options.frequencies_hz = [100.0, 200.0]
    mesh_path = tmp_path / "imported.msh"
    mesh_path.write_text(AXIAL_MSH, encoding="utf-8")
    record = _record(mesh_path)
    record["anchor"] = {"instance_id": None, "design_id": None, "throat_frame": None}
    record["normalisation"] = {"assembly_frame_is_solver_frame": True}
    record["skipped_source_ids"] = ["source-b", "source-c"]

    metal.solve_imported_metal_from_msh_text(AXIAL_MSH, request, record)

    assert set(captured["config"].source_axes) == {101}
    assert 101 in captured["config"].velocity_sources


def test_f2_bound_cad_retry_carries_inputs_without_the_parents_lifecycle(tmp_path: Path) -> None:
    provenance = {
        "operation_id": "op-retry",
        "setup": {"revision_id": "wgs_a", "digest": "d" * 64, "origin": "wg_defaults"},
        "frame": {"axis": "+z", "provenance": "automatic", "confirmed": False, "requirement": {}},
        "preparation": {"preparation_id": "wgi_a", "report_sha256": "report", "blocking_finding_ids": [], "approvals": []},
        "snapshot": {"document_name": "Speaker", "manifest_sha256": MANIFEST_SHA, "artifact_sha256": ARTIFACT_SHA, "project_lineage_id": None},
        "return_state_hash": "state", "frame_axis_shown": "+z",
        "refusal": {"code": "interrupted", "message": "Parent stopped"},
        "last_stage": "ready", "manual_waiting": True, "solve_again_press_sha256": "parent-press",
    }
    async def flow():
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path)
        runtime._ensure_scheduler = lambda: None
        runtime.engine_registry = _AlwaysRegistry(SimpleNamespace(name="metal"))
        try:
            request = _request(ingest_id)
            request.client_request_id = "cad-solve:op-retry"
            parent = await runtime.submit(request, cad_provenance=provenance)
            runtime.store.update_job(parent, status="error")
            child_id = await runtime.retry(parent)
            child = runtime.store.get_job_row(child_id)
            cad = child["task_metadata"]["cad"]
            assert cad == {**{k: v for k, v in provenance.items() if k not in {"refusal", "last_stage", "manual_waiting", "solve_again_press_sha256"}}, "retried_from": parent}
            for key in ("setup", "frame", "preparation", "operation_id"):
                assert cad[key] == provenance[key]
            assert child["config_json"]["client_request_id"] is None and child["parent_job_id"] == parent
            assert runtime._serialize_job(child)["cad_state"]["state"] == "accepted"
            assert runtime.store.latest_cad_job("op-retry")["id"] == parent
            # A bound retry is not an unfinished intent, even if its parent
            # carried stale preparation bookkeeping before the retry.
            assert runtime.store.dismiss_cad_intents("op-retry") == ([], [])
            assert runtime.store.get_job_row(child_id) is not None
            assert not any(item["return_state_hash"] == "state" for item in runtime.store.unreleased_cad_return_states())
            direct = await runtime.submit(_request(ingest_id))
            direct_child = await runtime.retry(direct)
            assert runtime.store.get_job_row(direct_child)["task_metadata"].get("cad") is None
            assert runtime._serialize_job(runtime.store.get_job_row(direct_child))["cad_state"] is None
        finally:
            await runtime.shutdown()
    asyncio.run(flow())


@pytest.mark.parametrize('entrypoint', ['plan_imported_submission', 'resolve_imported_submission', 'submit'])
def test_imported_geometry_wait_is_off_loop_cancellable_and_holds_no_lane(monkeypatch, tmp_path, entrypoint):
    import threading
    import time
    from server.jobs.runtime import core
    from server.solver.component_symmetry import check_geometry, GeometryCheckCancelled
    from server.solver.metal_permit import MetalPermit

    started, ended = threading.Event(), threading.Event()
    thread_ids = []
    def inspect(*args):
        thread_ids.append(threading.get_ident())
        started.set()
        try:
            deadline = time.monotonic() + .5
            while True:
                check_geometry()
                if time.monotonic() >= deadline:
                    raise AssertionError('geometry work did not receive a cancellation token')
                time.sleep(.001)
        except GeometryCheckCancelled:
            ended.set()
            raise
    monkeypatch.setattr(core, '_imported_request_refusal', inspect)
    async def exercise():
        permit = MetalPermit()
        request = _request('wgi_' + '0' * 26)
        request.options.engine = 'auto'
        registry = _DeclaredRegistry(_metal(), _bempp())
        monkeypatch.setattr(core, 'process_metal_permit', lambda: permit)
        if entrypoint == 'submit':
            store = JobStore(tmp_path / 'cancel.db')
            store.initialize()
            runtime = JobRuntime(store, engine_registry=registry, metal_permit=permit)
            async def started_runtime():
                pass
            async def prepared(*args):
                return SimpleNamespace(request=request, record={}, msh_text=None, symmetry_metadata={})
            monkeypatch.setattr(runtime, 'start', started_runtime)
            monkeypatch.setattr(runtime, '_validate_imported_submission', prepared)
            task = asyncio.create_task(runtime.submit(request))
        else:
            task = asyncio.create_task(getattr(core, entrypoint)(request, registry))
        deadline = asyncio.get_running_loop().time() + 1
        while not started.is_set():
            assert asyncio.get_running_loop().time() < deadline
            await asyncio.sleep(.001)
        assert thread_ids[0] != threading.get_ident()
        # The process solve permit remains available while admission inspects.
        async with asyncio.timeout(.5):
            async with permit.solve():
                assert not ended.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert ended.is_set()  # Cancellation has drained the checking worker.
        if entrypoint == 'submit':
            assert not runtime._queue
            store.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('cancel_task', [False, True], ids=['job-stop', 'task-cancel'])
def test_job_geometry_recheck_is_off_loop_and_cancellable(monkeypatch, tmp_path, cancel_task):
    import threading
    import time
    from server.jobs.runtime import core
    from server.solver.component_symmetry import check_geometry
    from server.solver.metal_permit import MetalPermit

    started, ended = threading.Event(), threading.Event()
    thread_ids = []
    def inspect(*args):
        thread_ids.append(threading.get_ident())
        started.set()
        try:
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline:
                check_geometry()
                time.sleep(.001)
            raise AssertionError('job geometry did not receive cancellation')
        finally:
            ended.set()
    monkeypatch.setattr(core, '_imported_request_refusal', inspect)
    # Reach the recovered-job geometry seam without invoking unrelated ingest
    # policy; the worker below stands in for a slow FEM mesh read.
    monkeypatch.setattr(core, '_refuse_imported_fem', lambda *a: {})
    monkeypatch.setattr(core, '_refuse_inverted_reduced_mesh', lambda *a: None)
    monkeypatch.setattr(core, '_imported_decision_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_job_decision_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_side_identity_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_open_half_refusal', lambda *a: None)

    async def exercise():
        runtime, ingest_id, record = await _runtime_fixture(tmp_path, {'fem_regions': [{}]})
        request = _request(ingest_id)
        request.options.engine = 'beat-cpu'
        runtime.store.initialize()
        now = datetime.now(timezone.utc).isoformat()
        runtime.store.create_job({
            'id': 'geometry-check', 'status': 'running', 'created_at': now,
            'updated_at': now, 'queued_at': now,
            'config_json': request.model_dump(mode='json'), 'config_summary_json': {},
            'task_metadata': {}, 'progress': 0, 'stage': 'setup',
            'has_results': False, 'has_mesh_artifact': False,
        })
        async def already_started():
            pass
        monkeypatch.setattr(runtime, 'start', already_started)
        permit = MetalPermit()
        task = None
        try:
            async with permit.solve():
                coroutine = runtime._run_job('geometry-check', runtime.store.get_job_row('geometry-check'))
                task = asyncio.create_task(coroutine)
                async with asyncio.timeout(.5):
                    while not started.is_set():
                        await asyncio.sleep(.001)
                assert thread_ids[0] != threading.get_ident()
                # This callback runs while geometry is pending and the job's
                # solve lane remains held by its existing lifecycle.
                await asyncio.sleep(.01)
                assert not ended.is_set()
                if cancel_task:
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, .5)
                else:
                    assert (await runtime.stop('geometry-check'))['status'] == 'cancelling'
                    await asyncio.wait_for(task, .5)
                    assert runtime.store.get_job_row('geometry-check')['status'] == 'cancelled'
                assert ended.is_set()
        finally:
            if task is not None:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            runtime.store.close()
            runtime.cadlink_store.close()
    asyncio.run(exercise())


@pytest.mark.parametrize('failure_source', ['mesh-read', 'cancel-check'])
def test_task_cancel_drain_worker_error_preserves_running_job(monkeypatch, tmp_path, caplog, failure_source):
    import threading
    from server.jobs.runtime import core

    started, release, ended = threading.Event(), threading.Event(), threading.Event()
    def fail_worker(error):
        started.set()
        try:
            assert release.wait(1), 'worker was not released after task cancellation'
            raise error
        finally:
            ended.set()
    def inspect(*args):
        fail_worker(OSError('mesh read failed during cancellation'))
    monkeypatch.setattr(core, '_imported_request_refusal', inspect)
    monkeypatch.setattr(core, '_refuse_imported_fem', lambda *a: {})
    monkeypatch.setattr(core, '_refuse_inverted_reduced_mesh', lambda *a: None)
    monkeypatch.setattr(core, '_imported_decision_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_job_decision_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_side_identity_refusal', lambda *a: None)
    monkeypatch.setattr(core, '_imported_open_half_refusal', lambda *a: None)

    async def exercise():
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, {'fem_regions': [{}]})
        request = _request(ingest_id)
        request.options.engine = 'beat-cpu'
        runtime.store.initialize()
        now = datetime.now(timezone.utc).isoformat()
        runtime.store.create_job({
            'id': 'drain-error', 'status': 'running', 'created_at': now,
            'updated_at': now, 'queued_at': now,
            'config_json': request.model_dump(mode='json'), 'config_summary_json': {},
            'task_metadata': {}, 'progress': 0, 'stage': 'setup',
            'has_results': False, 'has_mesh_artifact': False,
        })
        async def already_started():
            pass
        monkeypatch.setattr(runtime, 'start', already_started)
        if failure_source == 'cancel-check':
            main_thread = threading.get_ident()
            original_check = runtime._check_cancelled
            def check(job_id):
                if threading.get_ident() != main_thread:
                    fail_worker(core.JobNotFoundError(job_id))
                original_check(job_id)
            monkeypatch.setattr(runtime, '_check_cancelled', check)
        task = asyncio.create_task(runtime._run_job('drain-error', runtime.store.get_job_row('drain-error')))
        try:
            async with asyncio.timeout(.5):
                while not started.is_set():
                    await asyncio.sleep(.001)
            task.cancel('orphan recovery')
            await asyncio.sleep(0)  # Enter the cancel drain before the worker fails.
            release.set()
            with pytest.raises(asyncio.CancelledError, match='orphan recovery'):
                await asyncio.wait_for(task, .5)
            assert ended.is_set()
            row = runtime.store.get_job_row('drain-error')
            assert row['status'] == 'running'
            assert row['error_message'] is None
            assert 'Geometry worker failed while draining task cancellation' in caplog.text
            assert ('OSError' if failure_source == 'mesh-read' else 'JobNotFoundError') in caplog.text
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            runtime.store.close()
            runtime.cadlink_store.close()
    asyncio.run(exercise())


def test_async_job_recheck_reuses_admission_verdict_by_mesh_content(monkeypatch):
    from server.jobs.models import DriveChannel
    from server.jobs.runtime import core
    from server.solver import component_symmetry
    from server.tests.test_fem_electrodynamic import driver
    from server.tests.test_fem_engine_route import region_input
    from server.tests.test_fem_termination import _closed_domain

    item = region_input()
    record = {'fem_regions': [dict(item.record, mesh_store_path='admitted.msh')],
              'domain_interpretation': _closed_domain()}
    request = _request('wgi_' + '0' * 26)
    request.options.engine = 'beat-cpu'
    request.geometry.drive_channels = [DriveChannel(id='fem', source_ids=[], motion='axial',
                                                    exterior_transducer=driver())]
    monkeypatch.setattr('server.mesh.artifact.read_verified_fem_region_mesh', lambda *a: 'verified')
    monkeypatch.setattr('server.mesh.fem_regions.read_fem_region_domain', lambda *a: item.domain)
    component_symmetry._verdicts.clear()
    original = component_symmetry._infer_component_symmetry
    calls = []
    def infer(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(component_symmetry, '_infer_component_symmetry', infer)
    async def exercise():
        assert await core._imported_request_refusal_async(request, record) is None
        record['fem_regions'][0]['mesh_store_path'] = 'execution.msh'
        assert await core._imported_request_refusal_async(request, record, cancel_check=lambda: None) is None
        assert len(calls) == 1
        # A new mesh at the same artifact path must receive its own verdict.
        item.domain.points_mm[:] += [0., 0., 1.]
        assert await core._imported_request_refusal_async(request, record, cancel_check=lambda: None) is None
        assert len(calls) == 2
    asyncio.run(exercise())


@pytest.mark.parametrize("extent", [{}, {"minimum_deg": -180, "maximum_deg": 180}])
@pytest.mark.parametrize("grid", [(0, 180, 37), (0, 160, 11)])
def test_effective_polar_plan_matches_the_submitted_job(tmp_path, extent, grid) -> None:
    """The HTTP plan and persisted execution request share one polar owner."""
    async def scenario() -> None:
        runtime, ingest_id, _ = await _runtime_fixture(tmp_path, {
            "polar_grid_derivation": {"axes": {axis: extent for axis in ("horizontal", "vertical", "diagonal")}},
        }, mesh_text=_POSITIVE_MESH)
        runtime.engine_registry = _AdapterRegistry(_metal())
        app = FastAPI()
        app.include_router(create_jobs_router(runtime))
        request = _request(ingest_id)
        request.options.polar_config.angle_range = grid
        request.options.polar_config.angle_step = 7
        request.options.polar_config.enabled_axes = ["horizontal"]
        request.options.polar_config.inclination = 35
        before = request.model_dump(mode="json")
        try:
            status, plan = await _asgi_post(app, "/api/solve/imported-plan", before)
            assert status == 200, plan
            job_id = await runtime.submit(request)
            row = runtime.store.get_job_row(job_id)
            assert row["config_json"]["options"]["polar_config"] == plan["effective_polar_config"]
            assert plan["effective_polar_config"]["angle_range"] == [-180, 180, 73 if grid[2] == 37 else 24]
            assert plan["effective_polar_config"]["enabled_axes"] == ["horizontal", "vertical", "diagonal"]
            assert plan["effective_polar_config"]["inclination"] == 45
            assert request.model_dump(mode="json") == before
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())

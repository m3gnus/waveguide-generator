"""A compiled design assembly solved through the one model Solve: admission to job creation.

The mesh is a real design-mesher build; engines are declared, never run.
"""

from __future__ import annotations

import asyncio
import copy
import json
import uuid

import pytest

from server.cadlink.store import CadLinkStore, design_model_id
from server.contracts.source_roles import prepared_inventory_sha256
from server.engines.registry import EngineInfo
from server.jobs.models_api import mount_models_api
from server.jobs.runtime import JobRuntime
from server.jobs.store import JobStore
from test_design_assembly_record import HORN, UID, W1, assembly, woofer
from test_models_api import call

from fastapi import FastAPI

DRIVER = dict(version=1, re_ohm=6.0, le_h=0.0005, bl_n_per_a=7.0, mmd_kg=0.02,
              cms_m_per_n=0.001, rms_n_s_per_m=1.5, motion_axis=[0.0, 0.0, 1.0])
ENGINES = (
    EngineInfo("metal", True, "ready", "1", geometry_sources=("parametric", "imported"),
               imported_features=("passive-cardioid", "exterior-transducers")),
    EngineInfo("bempp", True, "ready", "1", geometry_sources=("parametric", "imported")),
    EngineInfo("beat-cpu", True, "ready", "1", geometry_sources=("parametric", "imported"),
               imported_features=("exterior-transducers",)),
)


class _Declared:
    """Declares the engines; hands back an inert stand-in, never running a solve."""

    async def capabilities(self):
        return ENGINES

    async def get_engine(self, name):
        from types import SimpleNamespace

        return SimpleNamespace(name=name)

    async def unavailable_reason(self, _name):
        return None


def setup_for(record, *, engine, drivers=False, combine=True, processing=None):
    channels = []
    for excitation in record["excitations"]:
        channel = {"id": excitation["id"], "source_ids": excitation["source_ids"], "motion": excitation["motion"]}
        if drivers and excitation["id"] != "horn-throat":
            channel["exterior_transducer"] = DRIVER
        channels.append(channel)
    groups = [
        {"id": group["id"], "label": group["label"], "channel_ids": group["members"],
         "member_processing": {member: (processing or {}).get(member, {}) for member in group["members"]}}
        for group in record["signal_groups"] if group["members"]
    ]
    geometry = {"required_features": ["wg-design-assembly-v1"], "drive_channels": channels, "driver_groups": groups}
    if combine:
        lf, hf = groups[1]["id"], groups[0]["id"]
        geometry["combine"] = {"members": [lf, hf], "reference": hf, "channels": {
            lf: {"lp": {"family": "lr", "order": 4, "fc_hz": 800}},
            hf: {"hp": {"family": "lr", "order": 4, "fc_hz": 800}},
        }}
    return {"schema_version": 1, "geometry": geometry, "options": {
        "engine": engine, "frequencies_hz": [200.0, 800.0, 2000.0],
        "polar_config": {"enabled_axes": ["horizontal"], "spherical_theta_count": 5, "spherical_phi_count": 8}}}


@pytest.fixture(autouse=True)
def own_build_session():
    """Each test is its own client: revisions are ordered within a build session only."""
    global SESSION
    SESSION = str(uuid.uuid4())


@pytest.fixture
def compiled_app(tmp_path):
    store = CadLinkStore.for_data_dir(tmp_path)
    store.initialize()
    runtime = JobRuntime(JobStore.for_data_dir(tmp_path), cadlink_store=store,
                         engine_registry=_Declared())
    runtime.store.initialize()
    app = FastAPI()
    app.state.cadlink_store, app.state.jobs_runtime, app.state.data_dir = store, runtime, tmp_path
    mount_models_api(app)
    yield app, runtime, store
    store.close()


SESSION = str(uuid.uuid4())


def assert_nothing_admitted(runtime, store, record):
    """A refused press leaves no job and does not make its setup the model's."""
    assert runtime.store.list_jobs() == ([], 0)
    retained = json.loads(store.get_ingest(record["ingest_id"])["record_json"])
    assert store.get_model_setup(record["model_id"], prepared_inventory_sha256(retained)) is None


def compile_body(revision=1, **changes):
    dump = {**copy.deepcopy(HORN), "assembly": assembly(woofer()), **changes}
    return {"design": dump, "design_uid": UID, "design_name": "Front horn", "design_revision": revision,
            "build_session": SESSION}


def test_assembly_jobs_are_created_through_the_model_solve_for_each_engine(compiled_app):
    app, runtime, store = compiled_app

    async def scenario():
        try:
            compiled = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            record = compiled["prepared"]
            model_id = compiled["model"]["model_id"]
            assert model_id == design_model_id(UID)
            jobs = []
            presses = (("metal", False), ("beat-cpu", True), ("beat-cpu", False), ("metal", True))
            for press, (engine, drivers) in enumerate(presses):
                accepted = await call(app, "POST", f"/api/models/{model_id}/solve", {
                    "prepared_id": record["ingest_id"], "client_request_id": f"press-{press}",
                    "setup": setup_for(record, engine=engine, drivers=drivers)})
                jobs.append(accepted["job_id"])
            assert len(set(jobs)) == 4
            for job_id, (engine, drivers) in zip(jobs, presses):
                row = await asyncio.to_thread(runtime.store.get_job_row, job_id)
                plan = row["task_metadata"]["solver_plan"]
                assert (row["config_json"]["options"]["engine"], plan["requested"], plan["engine"]) == (engine,) * 3
                geometry = row["config_json"]["geometry"]
                assert geometry["required_features"] == ["wg-design-assembly-v1"]
                assert row["task_metadata"]["imported_geometry"]["model_id"] == model_id
                assert row["config_summary_json"]["import_origin"] == "design-assembly"
                assert row["script_snapshot"] is None
                channels = {c["id"]: c for c in geometry["drive_channels"]}
                assert ("exterior_transducer" in channels[W1]) is drivers
                assert channels["horn-throat"]["motion"] == "normal" and channels[W1]["motion"] == "axial"
                assert [g["member_processing"] for g in geometry["driver_groups"]]
                assert geometry["combine"]["members"][1] == record["signal_groups"][0]["id"]
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_an_assembly_solve_keeps_the_pressed_design_even_when_the_record_was_reused(compiled_app):
    from server.jobs.design_availability import resolve_job_design
    from server.jobs.models import ImportedGeometrySource

    app, runtime, _store = compiled_app
    runtime._ensure_scheduler = lambda: None  # admission only; no engine is run

    async def scenario():
        try:
            original = compile_body()
            original["design"]["R"] = {"raw": "100"}
            compiled = await call(app, "POST", "/api/models/assembly/compile", original)
            current = compile_body(2)
            current["design"]["assembly"]["signal_groups"][0]["label"] = "Renamed HF"
            current["design"]["R"] = {"raw": "100"}
            reused = await call(app, "POST", "/api/models/assembly/compile", current)
            record = reused["prepared"]
            assert reused["reused"] and record["ingest_id"] == compiled["prepared"]["ingest_id"]
            assert record["design"]["revision"] == 1
            path = f"/api/models/{compiled['model']['model_id']}/solve"
            body = {"prepared_id": record["ingest_id"], "client_request_id": "design-press",
                    "setup": setup_for(record, engine="metal"), "design": current["design"]}
            accepted = await call(app, "POST", path, body)
            job_id = accepted["job_id"]
            snapshot = {"version": 1, "design": current["design"]}
            row = runtime.store.get_job_row(job_id)
            assert row["script_snapshot"] == snapshot
            assert row["script_snapshot"]["design"]["R"] == {"raw": "100"}
            assert resolve_job_design(snapshot).as_availability() == {
                "reopenable": True, "source": "v2-snapshot", "reason_code": "ok", "reason": None, "note": None,
            }
            detail = await runtime.get_job(job_id)
            listed, total = await runtime.list_jobs(status=None, limit=10, offset=0)
            assert total == 1 and listed[0]["script_snapshot"] == detail["script_snapshot"] == snapshot
            # Imported history still replays the compiled mesh, rather than
            # trying the ordinary parametric path (which refuses assemblies).
            assert detail["design_availability"]["source"] == "cad-import"
            assert detail["design_availability"]["reason_code"] == "imported_geometry"
            assert not detail["design_availability"]["reopenable"]
            assert isinstance((await runtime.get_effective_request(job_id)).geometry, ImportedGeometrySource)
            assert (await runtime.get_mesh_artifact_download(job_id)).content

            # Another press, including another design label, deduplicates to
            # this job and never rewrites its snapshot.
            other = copy.deepcopy(body)
            other["client_request_id"] = "design-double-click"
            other["design"]["assembly"]["signal_groups"][0]["label"] = "Another label"
            assert (await call(app, "POST", path, other))["job_id"] == job_id
            assert runtime.store.get_job_row(job_id)["script_snapshot"] == snapshot
            runtime.store.update_job(job_id, status="complete")
            assert (await call(app, "POST", path, body))["job_id"] == job_id
            assert (await call(app, "POST", path, other))["job_id"] == job_id
            changed = {**body, "design": other["design"]}
            refused = await call(app, "POST", path, changed, expected=409)
            assert refused["error"]["code"] == "submission_key_conflict"
            assert runtime.store.list_jobs()[1] == 1

            retried = await runtime.retry(job_id)
            assert retried != job_id
            assert runtime.store.get_job_row(retried)["script_snapshot"] == snapshot
            assert isinstance((await runtime.get_effective_request(retried)).geometry, ImportedGeometrySource)
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("source", ["hf", "woofer", "disabled-woofer"])
def test_solve_refuses_unfinished_sketch_even_with_matching_prepared_record(compiled_app, source):
    from hornlab_mesher.source_contour import dome
    from server.cadlink.intake.design_assembly import compile_spec_digest
    from server.design.schema import DesignConfig
    from test_assembly_diaphragms import document, needs_diaphragm_mesher, sketched_design

    if source != 'disabled-woofer' and needs_diaphragm_mesher.args[0]:
        pytest.skip(needs_diaphragm_mesher.kwargs['reason'])

    app, runtime, store = compiled_app
    runtime._ensure_scheduler = lambda: None

    async def scenario():
        try:
            current = compile_body()
            current["design"] = sketched_design().model_dump(mode="json")
            target = current["design"]["assembly"]["woofers"][0]
            name = target["label"]
            if source == "hf":
                current["design"]["assembly"]["hf_source"] = {
                    "kind": "sketched", "diaphragm": document(dome(12.7, 3), "normal")}
                name = "HF diaphragm"
            elif source == "disabled-woofer":
                target["enabled"] = False
            compiled = await call(app, "POST", "/api/models/assembly/compile", current)
            record = compiled["prepared"]
            for draft, change in {
                "unfinished": {"status": "unfinished"},
                "pending": {"authoring": {"version": "wg-source-authoring-v2", "pending": True}},
            }.items():
                design = copy.deepcopy(current["design"])
                edited = design["assembly"]
                (edited["hf_source"] if source == "hf" else edited["woofers"][0]["shape"]).update(change)
                # The draft keeps its last valid document and the exact compile digest.
                assert compile_spec_digest(DesignConfig.model_validate(design)) == record["manifest_sha256"], draft
                setup = setup_for(record, engine="beat-cpu", combine=False)
                for channel, excitation in zip(setup["geometry"]["drive_channels"], record["excitations"]):
                    channel["patch_weights"] = excitation["patch_weights"]
                refused = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                    "prepared_id": record["ingest_id"], "client_request_id": f"draft-press-{draft}",
                    "setup": setup, "design": design}, expected=422)
                assert refused["error"]["code"] == "design_refused", draft
                assert f"Finish or revert the {name} sketch before solving" in refused["error"]["message"], draft
                assert_nothing_admitted(runtime, store, record)
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_an_assembly_solve_refuses_a_design_that_does_not_describe_its_record(compiled_app):
    app, runtime, store = compiled_app
    runtime._ensure_scheduler = lambda: None

    async def scenario():
        try:
            current = compile_body()
            compiled = await call(app, "POST", "/api/models/assembly/compile", current)
            record = compiled["prepared"]
            for change in ("geometry", "invalid", "no-assembly", "unbuildable"):
                design = copy.deepcopy(current["design"])
                if change == "geometry":
                    design["assembly"]["woofers"][0]["placement"]["gap_mm"] = 20
                elif change == "invalid":
                    design["formula"] = "not-a-formula"
                elif change == "unbuildable":
                    design["source"] = {"contours": "unsupported contour"}
                else:
                    design.pop("assembly")
                refused = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                    "prepared_id": record["ingest_id"], "client_request_id": f"changed-design-{change}",
                    "setup": setup_for(record, engine="metal"), "design": design,
                }, expected=422)
                expected = "design_changed" if change == "geometry" else "design_refused"
                assert refused["error"]["code"] == expected, change
                assert "Solve again" in refused["error"]["message"], change
                assert_nothing_admitted(runtime, store, record)
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_drivers_on_an_engine_without_coupling_are_refused_with_the_reason(compiled_app):
    app, runtime, _store = compiled_app

    async def scenario():
        try:
            compiled = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            record = compiled["prepared"]
            refused = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                "prepared_id": record["ingest_id"], "client_request_id": "press-bempp",
                "setup": setup_for(record, engine="bempp", drivers=True)}, expected=422)
            assert "coupled exterior transducers" in refused["error"]["message"]
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_an_assembly_setup_is_held_to_its_record(compiled_app):
    app, runtime, store = compiled_app

    def drops_the_feature(geometry):
        geometry.update(required_features=[])

    def asks_for_maximum_output(geometry):
        geometry["combine"]["channels"].update({next(iter(geometry["combine"]["channels"])): {"gain": {"mode": "max"}}})

    def drops_a_channel(geometry):
        geometry.pop("combine")
        geometry["driver_groups"] = None
        geometry["drive_channels"].pop()

    cases = (
        (drops_the_feature, "native_source_contract", "negotiates exactly its compiled record's feature"),
        (asks_for_maximum_output, "setup_refused", "maximum-output gain is not available with coupled exterior drivers"),
        (drops_a_channel, "native_source_contract", "channels must match the compiled radiator excitations"),
    )

    async def scenario():
        try:
            compiled = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            record = compiled["prepared"]
            for change, code, reason in cases:
                setup = setup_for(record, engine="beat-cpu", drivers=True)
                change(setup["geometry"])
                refused = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                    "prepared_id": record["ingest_id"], "client_request_id": f"press-{change.__name__}",
                    "setup": setup}, expected=422)
                assert refused["error"]["code"] == code, change.__name__
                assert reason in refused["error"]["message"]
                assert_nothing_admitted(runtime, store, record)
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_cone_excitation_cannot_be_redefined_by_a_solve_setup(compiled_app):
    app, runtime, store = compiled_app

    async def scenario():
        try:
            compiled = await call(app, "POST", "/api/models/assembly/compile",
                                  compile_body(assembly=assembly(woofer(shape="ath_cone"))))
            record = compiled["prepared"]
            for contradiction in ("normal-motion", "split-patches", "reversed-axis", "tilted-axis"):
                setup = setup_for(record, engine="beat-cpu", drivers=True, combine=False)
                setup["geometry"]["driver_groups"] = None
                channel = setup["geometry"]["drive_channels"][1]
                assert len(channel["source_ids"]) > 1
                if contradiction == "normal-motion":
                    channel.pop("exterior_transducer")
                    channel["motion"] = "normal"
                elif contradiction == "split-patches":
                    setup["geometry"]["drive_channels"][1:] = [
                        {"id": source, "source_ids": [source], "motion": "normal"}
                        for source in channel["source_ids"]]
                else:
                    channel["exterior_transducer"] = {**DRIVER, "motion_axis":
                        [0.0, 0.0, -1.0] if contradiction == "reversed-axis" else [1.0, 0.0, 1.0]}
                refused = await call(app, "POST", f"/api/models/{compiled['model']['model_id']}/solve", {
                    "prepared_id": record["ingest_id"], "client_request_id": contradiction, "setup": setup},
                    expected=422)
                assert refused["error"]["code"] == "native_source_contract", contradiction
                assert "excitation" in refused["error"]["message"], contradiction
                assert_nothing_admitted(runtime, store, record)
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_compile_omits_only_a_mesh_the_client_already_holds(compiled_app, monkeypatch):
    from server.jobs import models_api

    app, runtime, _store = compiled_app

    async def scenario():
        try:
            first = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            known = first["prepared"]
            original_with_mesh = models_api._prepared_with_mesh

            def no_transfer(*_args):
                pytest.fail("An unchanged mesh must not be read for retransmission")

            monkeypatch.setattr(models_api, "_prepared_with_mesh", no_transfer)
            offset = compile_body(2)
            offset["design"]["mesh"]["vertical_offset"] = 80
            offset["known_prepared_id"] = known["ingest_id"]
            reused = await call(app, "POST", "/api/models/assembly/compile", offset)
            assert reused["reused"]
            assert "msh_text" not in reused["prepared"]
            # The hydrated record is byte-for-byte the same geometry and metadata.
            assert {**reused["prepared"], "msh_text": known["msh_text"]} == known

            monkeypatch.setattr(models_api, "_prepared_with_mesh", original_with_mesh)
            unknown = {**offset, "design_revision": 3, "known_prepared_id": "wgi_unknown"}
            retransmitted = await call(app, "POST", "/api/models/assembly/compile", unknown)
            assert retransmitted["prepared"] == known

            moved = compile_body(4)
            moved["known_prepared_id"] = known["ingest_id"]
            moved["design"]["assembly"]["woofers"][0]["placement"]["gap_mm"] = 20
            changed = await call(app, "POST", "/api/models/assembly/compile", moved)
            assert not changed["reused"]
            assert changed["prepared"]["ingest_id"] != known["ingest_id"]
            assert changed["prepared"]["msh_text"] != known["msh_text"]
        finally:
            await runtime.shutdown()

    asyncio.run(scenario())


def test_a_compiled_assembly_with_a_damaged_mesh_is_built_again(compiled_app):
    from pathlib import Path

    from server.mesh.artifact import mesh_text_sha256

    app, runtime, store = compiled_app

    async def scenario():
        try:
            first = (await call(app, "POST", "/api/models/assembly/compile", compile_body()))["prepared"]
            retained = json.loads(store.get_ingest(first["ingest_id"])["record_json"])
            path = Path(retained["mesh_store_path"])
            damaged = bytearray(path.read_bytes())
            digit = damaged.rindex(b"1")
            damaged[digit:digit + 1] = b"2"
            path.write_bytes(damaged)

            # The design is the same and the client says it holds the old mesh.
            again = {**compile_body(2), "known_prepared_id": first["ingest_id"]}
            rebuilt = await call(app, "POST", "/api/models/assembly/compile", again)
            assert not rebuilt["reused"]
            prepared = rebuilt["prepared"]
            assert prepared["ingest_id"] != first["ingest_id"]
            record = json.loads(store.get_ingest(prepared["ingest_id"])["record_json"])
            assert mesh_text_sha256(prepared["msh_text"]) == record["mesh_content_sha256"]
            assert prepared["msh_text"] == first["msh_text"]
            model = await call(app, "GET", f"/api/models/{rebuilt['model']['model_id']}")
            assert model["latest_prepared"]["ingest_id"] == prepared["ingest_id"]

            third = await call(app, "POST", "/api/models/assembly/compile", compile_body(3))
            assert third["reused"] and third["prepared"]["ingest_id"] == prepared["ingest_id"]
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())


def test_a_stale_record_is_never_reused_after_the_geometry_changes(compiled_app):
    app, runtime, _store = compiled_app

    async def scenario():
        try:
            first = await call(app, "POST", "/api/models/assembly/compile", compile_body())
            moved = compile_body(2)
            moved["design"]["assembly"]["woofers"][0]["placement"]["gap_mm"] = 20
            second = await call(app, "POST", "/api/models/assembly/compile", moved)
            assert second["prepared"]["ingest_id"] != first["prepared"]["ingest_id"]
            model = await call(app, "GET", f"/api/models/{first['model']['model_id']}")
            assert model["latest_prepared"]["ingest_id"] == second["prepared"]["ingest_id"]
            assert json.dumps(model["latest_prepared"]["design"]["revision"]) == "2"
        finally:
            await runtime.shutdown()
    asyncio.run(scenario())

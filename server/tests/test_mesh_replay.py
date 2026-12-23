"""Replay packages carry inputs across empty databases, never CAD approvals."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
import numpy as np
import pytest

from server.cadlink.store import CadLinkStore
from server.contracts.canonical import canonical_utf8_strict_json
from server.jobs.api import create_jobs_router
from server.jobs.mesh_replay import _digest, build_mesh_replay, mount_mesh_replay
from server.jobs.runtime import JobRuntime
from server.jobs.store import JobStore
from test_imported_jobs import _AlwaysRegistry
from test_jobs_api import _request
from test_jobs_api import _solve_body
from test_mesh_import import RecordingEngine, register_mesh, registration, request
from test_file_mesh_roles_symmetry import box_mesh
from server.mesh.file_import import mesh_text, parse_file_mesh


def test_parametric_replay_export_checks_geometry_before_reading_file_fields():
    runtime = SimpleNamespace(store=SimpleNamespace(get_archive_snapshot=lambda _id: {
        "job": {"status": "complete", "config_json": _solve_body(0)},
    }))
    with pytest.raises(ValueError, match="requires an imported file mesh"):
        build_mesh_replay(runtime, None, "parametric-run")


def test_cad_replay_other_rules_wording_avoids_jargon():
    from server.jobs.mesh_replay import CAD_REPLAY_OTHER_RULES

    lowered = CAD_REPLAY_OTHER_RULES.lower()
    assert lowered
    assert "symmetry rules" not in lowered
    assert "interpretation" not in lowered
    # A differing mesh may come from the platform or the originals, not only
    # from a build's rules: the message blames neither symmetry nor a version.
    assert "symmetry" not in lowered
    assert "version" not in lowered


def app_for(data_dir):
    store = CadLinkStore.for_data_dir(data_dir)
    engine = RecordingEngine()
    runtime = JobRuntime(JobStore.for_data_dir(data_dir), cadlink_store=store,
                         engine_registry=_AlwaysRegistry(engine))
    runtime.store.initialize()
    app = FastAPI()
    app.state.data_dir, app.state.cadlink_store, app.state.jobs_runtime = data_dir, store, runtime
    mount_mesh_replay(app)
    app.include_router(create_jobs_router(runtime))
    return app, store, runtime, engine


async def call(app, method, path, body=None, expected=200):
    status, raw = await _request(app, method, path, body=body)
    assert status == expected, (status, raw)
    return json.loads(raw)


async def exported(app, store, runtime):
    record = register_mesh(store, app.state.data_dir, registration(units="cm", forward="+x", up="+z"))
    body = request(record)
    body.options.frequencies_hz = [103.0, 201.5, 1001.0]
    body.options.polar_config.distance = 3.25
    body.geometry.drive_voltage_v = 1.7
    job_id = await runtime.submit(body)
    await runtime.wait_idle()
    package = await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay")
    return record, job_id, package


def rehash(package):
    package["content_sha256"] = _digest(canonical_utf8_strict_json(
        {key: value for key, value in package.items() if key != "content_sha256"}
    ))


def package_solve_identity(package):
    """The solve identity a CAD package's own fields give its embedded mesh."""
    from server.mesh.prepared_record import solve_model_sha256

    interpretation = package['interpretation']
    return solve_model_sha256({
        'mesh_content_sha256': _digest(package['solver_msh_text']),
        **{key: interpretation[key] for key in (
            'normalisation', 'symmetry', 'domain_interpretation', 'source_tags', 'tag_map', 'identity')},
    })


def as_exported_under(package, rules, **symmetry):
    """``package`` as a build under earlier symmetry ``rules`` sealed it."""
    earlier = deepcopy(package)
    earlier['interpretation']['symmetry'].update(symmetry)
    if rules is None:
        earlier['interpretation']['symmetry'].pop('symmetry_rules')
    else:
        earlier['interpretation']['symmetry']['symmetry_rules'] = rules
    earlier['solve_model_sha256'] = package_solve_identity(earlier)
    rehash(earlier)
    return earlier


def test_package_rehydrates_idempotently_in_fresh_workspace_and_uses_ordinary_solve(tmp_path):
    async def scenario():
        app, store, runtime, engine = app_for(tmp_path / "origin")
        try:
            record, job_id, package = await exported(app, store, runtime)
            first_request = runtime.store.get_job_row(job_id)["config_json"]
            first_mesh = engine.calls[0][1]
            # The source no longer exists at its original location.
            Path(record["mesh_store_path"]).with_name("original.msh").unlink()
            assert (await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay", expected=409))["detail"]
        finally:
            await runtime.shutdown()
            store.close()

        app, store, runtime, engine = app_for(tmp_path / "fresh")
        try:
            assert (await _request(app, "GET", "/api/cadlink/returns"))[0] == 404
            restored, same = await asyncio.gather(
                call(app, "POST", "/api/mesh-replay", package),
                call(app, "POST", "/api/mesh-replay", package),
            )
            assert same == restored
            assert runtime.store.list_jobs()[1] == 0
            assert restored["record"]["ingest_id"] != record["ingest_id"]
            assert restored["record"]["producer"] == "mesh-file"
            assert restored["record"]["msh_text"] == first_mesh
            body = deepcopy(restored["request"])
            assert body["options"] == first_request["options"]
            assert body["geometry"] == {
                **first_request["geometry"], "ingest_id": restored["record"]["ingest_id"],
            }
            assert body["client_request_id"] is None and body["parent_job_id"] is None
            body["client_request_id"] = "fresh-replay-press"
            accepted = await call(app, "POST", "/api/solve", body)
            assert await call(app, "POST", "/api/solve", body) == accepted
            await runtime.wait_idle()
            assert runtime.store.get_job_row(accepted["job_id"])["status"] == "complete"
            assert len(engine.calls) == 1
            assert engine.calls[0][1] == first_mesh
            assert engine.calls[0][0]["options"] == first_request["options"]
            # The mapping, like the retained mesh, survives a backend restart.
            store.close()
            store.initialize()
            assert await call(app, "POST", "/api/mesh-replay", package) == restored
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("change,rehash_after", [
    (lambda p: p["registration"].update(units="m"), False),
    (lambda p: p.update(solver_msh_text=p["solver_msh_text"] + "changed"), True),
    (lambda p: p["registration"].update(up="+x"), True),
    (lambda p: p.update(original_sha256="sha256:" + "0" * 64), True),
    (lambda p: p.update(schema_version=999), False),
    (lambda p: p.update(kind="wg-cad-replay"), False),
    (lambda p: p.update(axial_contract="future-axis-contract"), True),
    (lambda p: p.update(mesh_store_path="/untrusted/mesh.msh"), True),
    (lambda p: p["registration"].update(normalisation={"assembly_frame_is_solver_frame": True}), True),
    (lambda p: p["request"]["options"].update(engine="auto"), True),
    (lambda p: p["request"]["geometry"].update(required_features=["native-source-contour-v1"]), True),
    (lambda p: p["request"]["geometry"].update(drive_channels=[{"id": "wrong", "source_ids": ["wrong"]}]), True),
    (lambda p: p["request"]["geometry"].update(drive_channels=[]), True),
    (lambda p: p["request"]["geometry"].update(manifest_sha256="sha256:" + "0" * 64), True),
])
def test_corrupt_or_unsupported_packages_are_refused_before_registration(tmp_path, change, rehash_after):
    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)
        try:
            _, _, original = await exported(app, store, runtime)
            package = deepcopy(original)
            change(package)
            if rehash_after:
                rehash(package)
            before = list((tmp_path / "imports" / "files").iterdir())
            await call(app, "POST", "/api/mesh-replay", package, expected=422)
            assert list((tmp_path / "imports" / "files").iterdir()) == before
            assert len(store.list_model_ingests("mesh-file:" + original["original_sha256"])) == 1
            assert runtime.store.list_jobs()[1] == 1
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


def test_replay_uses_verified_import_after_job_mesh_pruning(tmp_path):
    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)
        try:
            _, job_id, package = await exported(app, store, runtime)
            runtime.store.prune_terminal_jobs(prune_results=False, mesh_grace_minutes=0)
            assert runtime.store.get_mesh_artifact(job_id) is None
            assert await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay") == package
            # A conflicting *present* artifact still fails closed.
            runtime.store.store_mesh_artifact(job_id, "changed")
            await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay", expected=409)
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("contract", [None, "frame-axis-v1", "per-source-axis-v2"])
def test_export_checks_recorded_axial_semantics_instead_of_relabelling(tmp_path, contract):
    async def scenario():
        app, store, runtime, engine = app_for(tmp_path)
        original_run = engine.run

        async def run(body, *, imported_record, **kwargs):
            result = await original_run(body, imported_record=imported_record, **kwargs)
            if contract:
                result.results["channels"]["group_2"]["metadata"]["axial_contract"] = contract
            return result

        engine.run = run
        try:
            record = register_mesh(store, tmp_path, registration())
            body = request(record)
            body.geometry.drive_channels[0].motion = "axial"
            job_id = await runtime.submit(body)
            await runtime.wait_idle()
            path = f"/api/jobs/{job_id}/mesh-replay"
            if contract != "per-source-axis-v2":
                response = await call(app, "GET", path, expected=409)
                assert "axial" in response["detail"]
            else:
                package = await call(app, "GET", path)
                opened = await call(app, "POST", "/api/mesh-replay", package)
                assert opened["request"]["geometry"]["drive_channels"][0]["motion"] == "axial"
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("producer", ["native", "design-assembly", "cadlink"])
def test_cad_runs_are_not_relabelled_as_portable_file_meshes(tmp_path, monkeypatch, producer):
    async def scenario():
        from server.jobs import mesh_replay

        app, store, runtime, _ = app_for(tmp_path)
        try:
            record, job_id, _ = await exported(app, store, runtime)
            monkeypatch.setattr(mesh_replay, "get_prepared_mesh", lambda *_: {**record, "producer": producer})
            response = await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay", expected=409)
            assert f"Replay for {producer} models" in response["detail"]
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


def test_explicit_file_roles_survive_replay_into_a_fresh_store(tmp_path):
    async def scenario():
        app, store, runtime, _ = app_for(tmp_path / "origin")
        try:
            record = register_mesh(store, app.state.data_dir, registration(
                source_tags=[], roles={1: "RIGID", 2: "MF"},
            ))
            job_id = await runtime.submit(request(record))
            await runtime.wait_idle()
            package = await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay")
            assert package["registration"]["roles"] == {"1": "RIGID", "2": "MF"}
        finally:
            await runtime.shutdown()
            store.close()
        app, store, runtime, _ = app_for(tmp_path / "fresh")
        try:
            restored = await call(app, "POST", "/api/mesh-replay", package)
            assert restored["record"]["sources"][0]["role"] == "MF"
            assert restored["record"]["manifest_sha256"] == record["manifest_sha256"]
        finally:
            await runtime.shutdown()
            store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("symmetry", ["auto", "quarter"])
@pytest.mark.parametrize("remove_lids", [False, True])
def test_reflected_role_mesh_replays_its_reduced_domain_in_a_fresh_store(tmp_path, symmetry, remove_lids):
    async def scenario():
        app, store, runtime, engine = app_for(tmp_path / "origin")
        try:
            original = box_mesh(planes=("x0", "y0"), negative=("x0",), capped=("x0", "y0") if remove_lids else ())
            roles = {101: "HF", 102: "MF"}
            if remove_lids:
                for axis, tag in ((0, 103), (1, 104)):
                    original.tags[np.all(original.points[original.triangles, axis] == 0, axis=1)] = tag
                    original.names[tag] = "Cut face"
                    roles[tag] = "RIGID"
            record = register_mesh(store, app.state.data_dir, registration(
                msh_text=mesh_text(original), units="m", source_tags=[],
                roles=roles, domain_planes=["x0", "y0"],
                remove_lid_planes=["x0", "y0"] if remove_lids else [],
            ))
            body = request(record)
            body.geometry.drive_channels[0].id = "hf"
            body.geometry.drive_channels[0].source_ids = ["group_101"]
            body.geometry.drive_channels.append(body.geometry.drive_channels[0].model_copy(update={"id": "mf", "source_ids": ["group_102"]}))
            body.options.symmetry = symmetry
            job_id = await runtime.submit(body)
            await runtime.wait_idle()
            assert runtime.store.get_job_row(job_id)["status"] == "complete"
            package = await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay")
            assert package["registration"]["roles"] == {str(tag): role for tag, role in roles.items()}
            assert package["registration"]["domain_planes"] == ["x0", "y0"]
            if remove_lids:
                assert package["registration"]["remove_lid_planes"] == ["x0", "y0"]
            else:
                assert "remove_lid_planes" not in package["registration"]
            first_mesh = engine.calls[0][1]
        finally:
            await runtime.shutdown()
            store.close()
        app, store, runtime, _ = app_for(tmp_path / "fresh")
        try:
            opened = await call(app, "POST", "/api/mesh-replay", package)
            assert opened["record"]["msh_text"] == first_mesh
            assert opened["record"]["symmetry"]["domain_planes"] == ["x0", "y0"]
            assert opened["record"]["symmetry"]["reflected_planes"] == ["x0"]
            assert [source["role"] for source in opened["record"]["sources"]] == ["HF", "MF"]
            if remove_lids:
                assert opened["record"]["source_file"]["transform"]["removed_lids"] == record["source_file"]["transform"]["removed_lids"]
                assert {group["tag"] for group in opened["record"]["summary"]["groups"]} == {1, 101, 102}
            corrupt = deepcopy(package)
            corrupt["request"]["options"]["symmetry"] = "full"
            rehash(corrupt)
            await call(app, "POST", "/api/mesh-replay", corrupt, expected=422)
        finally:
            await runtime.shutdown()
            store.close()
    asyncio.run(scenario())


def test_base_v1_fixture_opens_without_changing_historical_checksums(tmp_path):
    # Captured by the unmodified 1ade1eec7 exporter, before this change.
    raw = (Path(__file__).parent / 'fixtures/mesh_replay/file-v1.wgreplay').read_bytes()
    package = json.loads(raw)

    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)
        try:
            opened = await call(app, 'POST', '/api/mesh-replay', package)
            assert opened['record']['msh_text'] == package['solver_msh_text']
            expected = deepcopy(package['request'])
            expected['geometry']['ingest_id'] = opened['record']['ingest_id']
            assert opened['request'] == expected
            assert runtime.store.list_jobs()[1] == 0
            assert (Path(__file__).parent / 'fixtures/mesh_replay/file-v1.wgreplay').read_bytes() == raw
        finally:
            await runtime.shutdown()
            store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('planes', [('y0',), ('x0', 'y0')])
def test_cad_reduced_replay_rebuilds_originals_offline_and_solves_exactly(tmp_path, planes, monkeypatch):
    from server.cadlink.intake.ingest import ingest_bundle
    from server.cadlink.intake.readings import ensure_frame_suggestion, decide_record_frame, store_frame_decision
    from test_cadlink_ingest_symmetry import _reduced_bundle, _SIZES

    async def scenario():
        app, store, runtime, engine = app_for(tmp_path / 'origin')
        bundle = _reduced_bundle(tmp_path, 'half', planes=planes, unlinked=True)
        member_name = 'assembly.step'
        if len(planes) == 2:
            # Bundle collision keys are case-folded; actual members retain case.
            member_name = 'Geometry/Assembly.STEP'
            (bundle / 'Geometry').mkdir()
            (bundle / 'assembly.step').rename(bundle / member_name)
            manifest_path = bundle / 'wgreturn.json'
            manifest = json.loads(manifest_path.read_text())
            manifest['assembly']['file'] = member_name
            manifest['files'][member_name] = manifest['files'].pop('assembly.step')
            manifest_path.write_text(json.dumps(manifest))
        try:
            record = await asyncio.to_thread(ingest_bundle, bundle, _SIZES, [], store, app.state.data_dir,
                                            prep_options={'symmetry_mode': 'auto'}, defer_viewport=True)
            suggestion = ensure_frame_suggestion(store, record)
            choice = decide_record_frame(store, record, suggestion)
            assert choice.axis == '+z'
            store_frame_decision(store, record, choice, suggestion)
            body = request(record, mesh=record['mesh_sizes'], drive_channels=[{
                'id': 'hf-channel', 'source_ids': ['source-hf'], 'motion': 'normal',
            }])
            body.geometry.drive_voltage_v = 2.7
            body.options.symmetry = 'auto'
            body.options.polar_config.distance = 3.25
            job_id = await runtime.submit(body)
            await runtime.wait_idle()
            assert runtime.store.get_job_row(job_id)['status'] == 'complete'
            original_request = runtime.store.get_job_row(job_id)['config_json']
            package = await call(app, 'GET', f'/api/jobs/{job_id}/mesh-replay')
            assert package['kind'] == 'wg-cad-mesh-replay'
            assert package['solver_msh_text'] == engine.calls[0][1]
            assert 'store_path' not in json.dumps(package)
            # Removal keeps replay unavailable and does not mislabel it as a file.
            Path(record['bundle_store_path'], member_name).unlink()
            failure = await call(app, 'GET', f'/api/jobs/{job_id}/mesh-replay', expected=409)
            assert 'retained CAD originals' in failure['detail']
        finally:
            await runtime.shutdown()
            store.close()
        app, store, runtime, engine = app_for(tmp_path / 'fresh')
        try:
            assert runtime.store.list_jobs()[1] == 0
            opened, second = await asyncio.gather(call(app, 'POST', '/api/mesh-replay', package),
                                                  call(app, 'POST', '/api/mesh-replay', package))
            assert opened == second
            assert len(store.ingest_records()) == 1
            assert runtime.store.list_jobs()[1] == 0
            expected = deepcopy(original_request)
            expected['geometry']['ingest_id'] = opened['record']['ingest_id']
            expected['client_request_id'] = expected['parent_job_id'] = None
            assert opened['request'] == expected
            assert opened['record']['symmetry'] == record['symmetry']
            assert set(planes) <= set(record['symmetry']['domain_planes'])
            assert opened['record']['solve_model_sha256'] == record['solve_model_sha256']
            assert opened['record']['sources'] == record['sources']
            assert opened['record']['domain_decision'] == record['domain_decision']
            assert opened['record']['normalisation'] == record['normalisation']
            store.close()
            store.initialize()
            assert await call(app, 'POST', '/api/mesh-replay', package) == opened
            # A package an earlier build exported holds its cad-domain-decision-v1
            # decision: it still opens, compared field for field as that build sealed it.
            from server.cadlink.interpretation.domain_decision import CAD_V1_CONTRACT, v1_projection
            earlier = deepcopy(package)
            earlier['interpretation']['domain_decision'] = v1_projection(package['interpretation']['domain_decision'])
            assert earlier['interpretation']['domain_decision']['contract'] == CAD_V1_CONTRACT
            rehash(earlier)
            assert await call(app, 'POST', '/api/mesh-replay', earlier) == opened
            # What v2 adds describes the decision, never the solve: a later
            # build that words or evaluates it differently still opens it.
            described = deepcopy(package)
            decision = described['interpretation']['domain_decision']
            decision['expected'] = None
            decision['findings'] = [{'kind': 'symmetry-plane-lost', 'detail': 'other words'}]
            for entry in decision['planes'].values():
                entry['detail'] = 'other evidence words'
            rehash(described)
            assert await call(app, 'POST', '/api/mesh-replay', described) == opened
            # ... and only while every v1 field agrees.
            tampered = deepcopy(earlier)
            tampered['interpretation']['domain_decision']['input_reading'] = 'open-sheet'
            rehash(tampered)
            from server.jobs.mesh_replay import CAD_REPLAY_MISMATCH
            failure = await call(app, 'POST', '/api/mesh-replay', tampered, expected=422)
            assert failure['detail'] == CAD_REPLAY_MISMATCH
            # Checksums are not capabilities: rehashed false physics must fail too.
            changes = [
                (lambda p: p.update(solver_msh_text=p['solver_msh_text'] + 'changed'), False),
                (lambda p: p['members_base64'].update({member_name: 'dGFtcGVy'}), True),
                (lambda p: p.update(solve_model_sha256='sha256:' + '0' * 64), True),
                (lambda p: p['interpretation']['normalisation'].update(assembly_frame_is_solver_frame=False), True),
                (lambda p: p['interpretation']['source_tags'].update({'source-hf': 102}), True),
                (lambda p: p['request']['geometry'].update(drive_channels=[]), True),
                (lambda p: p['request']['options'].update(symmetry='full'), True),
                (lambda p: p['preparation'].update(solver_frame='+x'), True),
                (lambda p: p['members_base64'].update({'../escape.step': 'AA=='}), True),
                (lambda p: p.update(mesh_store_path='/untrusted/mesh'), True),
                (lambda p: p['request']['options'].update(engine='auto'), True),
                (lambda p: p['request']['options'].update(solver_mode='fem'), True),
            ]
            for change, hash_again in changes:
                corrupted = deepcopy(package)
                change(corrupted)
                if hash_again:
                    rehash(corrupted)
                await call(app, 'POST', '/api/mesh-replay', corrupted, expected=422)
                assert len(store.ingest_records()) == 1
                assert runtime.store.list_jobs()[1] == 0
        finally:
            await runtime.shutdown()
            store.close()
        # The earlier build's package, opened cold: no record of this build to reuse.
        app, store, runtime, engine = app_for(tmp_path / 'fresh-v1')
        try:
            cold = await call(app, 'POST', '/api/mesh-replay', earlier)
            assert cold['record']['domain_decision']['contract'] == 'domain-decision-v2'
            assert cold['record']['solve_model_sha256'] == record['solve_model_sha256']
        finally:
            await runtime.shutdown()
            store.close()
        # A package exported under earlier symmetry rules is checked against
        # the mesh it embeds, never rebuilt under those rules: this build
        # prepares the originals, and the embedded mesh, the interpretation and
        # the symmetry decision must be what it makes. The evidence those
        # rules gathered is theirs, bound only by the package's solve identity.
        from server.jobs import mesh_replay
        from server.jobs.mesh_replay import CAD_REPLAY_OTHER_RULES, SYMMETRY_DECISION_FIELDS
        from server.mesh.imported import SYMMETRY_RULES

        diagnostics = []
        monkeypatch.setattr(mesh_replay, 'record_preparation_diagnostic',
                            lambda stage, evidence, **kwargs: diagnostics.append((stage, evidence, kwargs)))
        from server.mesh.prepared_record import solve_model_sha256

        app, store, runtime, engine = app_for(tmp_path / 'fresh-earlier')
        try:
            for rules in (None, 'shared-check-per-plane-v1', 'shared-check-per-plane-v3',
                          'shared-check-per-plane-v4'):
                older = as_exported_under(package, rules, candidate_planes=['x0', 'y0'], sample_points=1)
                assert older['solve_model_sha256'] != package['solve_model_sha256']
                opened_older = await call(app, 'POST', '/api/mesh-replay', older)
                assert opened_older['record']['msh_text'] == package['solver_msh_text']
                assert opened_older['record']['symmetry']['symmetry_rules'] == SYMMETRY_RULES
                assert solve_model_sha256({**opened_older['record'], 'symmetry': older['interpretation']['symmetry']}) \
                    == older['solve_model_sha256']
                assert len(store.ingest_records()) == 1
            assert runtime.store.list_jobs()[1] == 0
            # Its decision, its embedded mesh and its own seal are checked.
            mesh = package['solver_msh_text']
            symmetry = package['interpretation']['symmetry']
            assert symmetry['reflected_planes'] == [] and 'z0' not in symmetry['cut_planes']
            decision_only = ['interpretation.symmetry']
            refused = [
                (as_exported_under(package, None, domain_planes=symmetry['domain_planes'][:-1]), decision_only),
                (as_exported_under(package, None, reflected_planes=['y0']), decision_only),
                (as_exported_under(package, None, cut_planes=[*symmetry['cut_planes'], 'z0']), decision_only),
            ]
            # 1 mm along the axis: the same triangles, another place.
            moved = deepcopy(package)
            shifted = parse_file_mesh(mesh)
            shifted.points[:, 2] += 1e-3
            moved['solver_msh_text'] = mesh_text(shifted)
            moved['solver_sha256'] = _digest(moved['solver_msh_text'])
            refused.append((as_exported_under(moved, None), ['solve_model_sha256', 'solver_mesh']))
            unsealed = as_exported_under(package, None)
            unsealed['interpretation']['symmetry']['sample_points'] = 1
            rehash(unsealed)
            refused.append((unsealed, ['solve_model_sha256']))
            tags = as_exported_under(package, None)
            tags['interpretation']['source_tags'] = {'source-hf': 102}
            tags['solve_model_sha256'] = package_solve_identity(tags)
            rehash(tags)
            refused.append((tags, ['interpretation.source_tags', 'solve_model_sha256']))
            assert diagnostics == []
            for wrong, failed in refused:
                assert set(SYMMETRY_DECISION_FIELDS) <= set(wrong['interpretation']['symmetry'])
                failure = await call(app, 'POST', '/api/mesh-replay', wrong, expected=422)
                # Its own message says what happened and what to do; which
                # comparison failed goes only to the developer diagnostics.
                assert failure['detail'] == CAD_REPLAY_OTHER_RULES
                stage, evidence, kwargs = diagnostics.pop()
                assert (stage, kwargs['phase']) == ('cad-replay-mismatch', 'mesh-replay')
                assert evidence['failed'] == failed
                assert evidence['package_symmetry_rules'] is None
                assert evidence['symmetry_rules'] == SYMMETRY_RULES
                assert evidence['manifest_sha256'] == package['request']['geometry']['manifest_sha256']
            assert diagnostics == []
            # Pre-check refusals keep their own user message and still record a diagnostic.
            from server.jobs.runtime.imported_refusals import ImportedSolveRefusal

            openable = as_exported_under(
                package, 'shared-check-per-plane-v4', candidate_planes=['x0', 'y0'], sample_points=1
            )
            setup_message = 'Skipped sources do not match the prepared model.'
            expected_setup_detail = str(ImportedSolveRefusal('skipped_sources_mismatch', setup_message))
            with monkeypatch.context() as m:
                def fail_setup(_geometry, _record):
                    raise ImportedSolveRefusal('skipped_sources_mismatch', setup_message)
                m.setattr(runtime, '_validate_imported_model_setup', fail_setup)
                failure = await call(app, 'POST', '/api/mesh-replay', openable, expected=422)
            assert failure['detail'] == expected_setup_detail
            assert len(diagnostics) == 1
            stage, evidence, kwargs = diagnostics.pop()
            assert (stage, kwargs['phase']) == ('cad-replay-mismatch', 'mesh-replay')
            assert evidence['failed'] == ['imported_model_setup']
            assert evidence['package_symmetry_rules'] == 'shared-check-per-plane-v4'
            assert evidence['symmetry_rules'] == SYMMETRY_RULES
            assert evidence['manifest_sha256'] == package['request']['geometry']['manifest_sha256']

            request_message = 'Requested symmetry does not match the prepared model.'
            with monkeypatch.context() as m:
                def fail_symmetry(_record, *, requested=None):
                    raise ValueError(request_message)
                m.setattr(mesh_replay, '_imported_symmetry_metadata', fail_symmetry)
                failure = await call(app, 'POST', '/api/mesh-replay', openable, expected=422)
            assert failure['detail'] == request_message
            assert len(diagnostics) == 1
            stage, evidence, kwargs = diagnostics.pop()
            assert (stage, kwargs['phase']) == ('cad-replay-mismatch', 'mesh-replay')
            assert evidence['failed'] == ['cad_request']
            assert evidence['package_symmetry_rules'] == 'shared-check-per-plane-v4'
            assert evidence['symmetry_rules'] == SYMMETRY_RULES
            assert evidence['manifest_sha256'] == package['request']['geometry']['manifest_sha256']
            assert diagnostics == []

            # The record's own retained interpretation and preparation settings
            # are refused the same way: their message, and a diagnostic.
            interpretation_message = 'This CAD run has no complete retained interpretation.'
            preparation_message = 'Replay cannot carry preparation overrides yet.'

            def fail_interpretation(_record):
                raise ValueError(interpretation_message)

            def fail_preparation(_record):
                raise ValueError(preparation_message)

            def unavailable_mesh(_record):
                raise mesh_replay.ImportedMeshArtifactError("private path to a missing mesh")

            for target, name, replacement, message, failed in (
                (mesh_replay, 'read_verified_import_mesh', unavailable_mesh,
                 mesh_replay.CAD_REPLAY_OTHER_RULES, ['solver_mesh']),
                (mesh_replay.CadReplayInterpretation, 'from_record', fail_interpretation,
                 interpretation_message, ['retained_interpretation']),
                (mesh_replay, '_cad_preparation', fail_preparation, preparation_message, ['cad_preparation']),
            ):
                with monkeypatch.context() as m:
                    m.setattr(target, name, replacement)
                    failure = await call(app, 'POST', '/api/mesh-replay', openable, expected=422)
                assert failure['detail'] == message
                # The retained record's miss is silent; only the rebuild's refusal is recorded.
                assert len(diagnostics) == 1
                stage, evidence, kwargs = diagnostics.pop()
                assert (stage, kwargs['phase']) == ('cad-replay-mismatch', 'mesh-replay')
                assert evidence['failed'] == failed
                assert evidence['package_symmetry_rules'] == 'shared-check-per-plane-v4'
            assert diagnostics == []
            assert len(store.ingest_records()) == 1

            # A refusal of the retained record alone is a reuse miss, not a
            # failure: the rebuild opens the run and nothing is recorded.
            refusals = []
            retained_id = json.loads(store.ingest_records()[0])['ingest_id']
            read_preparation = mesh_replay._cad_preparation

            def refuse_retained_once(record):
                if not refusals:
                    refusals.append(record['ingest_id'])
                    raise ValueError(preparation_message)
                return read_preparation(record)

            with monkeypatch.context() as m:
                m.setattr(mesh_replay, '_cad_preparation', refuse_retained_once)
                await call(app, 'POST', '/api/mesh-replay', openable)
            assert refusals == [retained_id]
            assert diagnostics == []
        finally:
            await runtime.shutdown()
            store.close()
        app, store, runtime, engine = app_for(tmp_path / 'fresh')
        try:
            accepted = await call(app, 'POST', '/api/solve', opened['request'])
            await runtime.wait_idle()
            assert runtime.store.get_job_row(accepted['job_id'])['status'] == 'complete'
            assert len(engine.calls) == 1
            assert engine.calls[0][1] == package['solver_msh_text']
            assert engine.calls[0][0]['options'] == original_request['options']
        finally:
            await runtime.shutdown()
            store.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("field,value", [("fem_regions", [{}]), ("coupled_exterior", {"mesh_size_bytes": 1}),
                                         ("evidence", {"fem_air_volumes": [{}]})])
def test_typed_surface_replay_refuses_all_retained_fem_evidence(field, value):
    from server.jobs.mesh_replay import _validate_cad_request
    record = {"producer": "cad", field: value}
    body = request({"ingest_id": "wgi_" + "0" * 26, "manifest_sha256": "sha256:" + "1" * 64,
                    "artifact_sha256": "sha256:" + "2" * 64},
                   mesh={"rigid_size_mm": 20, "transition_mm": 30, "source_size_mm": {"group_2": 8}})
    with pytest.raises(ValueError, match="FEM/coupled replay is not available"):
        _validate_cad_request(body, record)


# Where cad-half-68bdc4662.wgreplay was exported (``server/tests/_frozen_bytes.py``).
CAD_HALF_68BDC4662_PLATFORM = 'Darwin-arm64'


def test_a_cad_replay_exported_before_the_shared_reduced_mesh_check_opens_on_its_embedded_mesh(tmp_path, monkeypatch):
    """A package from 68bdc4662 (declared planes among the cut candidates, all-or-nothing fallback).

    Its declared y0 half had WG cut x0 under the earlier symmetry rules. It
    carries no ``symmetry_rules``, so it is checked against the mesh it
    embeds: this build prepares the originals under its own rules, which must
    give another triangulation of the same surface (gmsh 4.15.2 made the saved
    one: 470 triangles, gmsh 5 makes 472) and make the same symmetry decision,
    and the package's own solve identity must be the one its symmetry report
    gives that record. The record then holds the saved mesh.

    The symmetry decision is portable and checked everywhere. How far another
    platform's triangulation is from the saved one is only known on the
    platform that exported the package (``server/tests/_frozen_bytes.py``).
    """

    pytest.importorskip('gmsh')
    from server.jobs import mesh_replay
    from server.jobs.mesh_replay import SYMMETRY_DECISION_FIELDS
    from server.mesh.imported import SYMMETRY_RULES
    from server.mesh.prepared_record import solve_model_sha256
    from server.tests._frozen_bytes import off_frozen_platform

    raw = (Path(__file__).parent / 'fixtures/mesh_replay/cad-half-68bdc4662.wgreplay').read_bytes()
    package = json.loads(raw)
    assert 'symmetry_rules' not in package['interpretation']['symmetry']
    assert package_solve_identity(package) == package['solve_model_sha256']
    rebuilt = []
    ingest = mesh_replay.ingest_bundle

    def observed_ingest(*args, validate_record, **kwargs):
        def validate(record):
            rebuilt.append(record)
            validate_record(record)
        return ingest(*args, validate_record=validate, **kwargs)

    monkeypatch.setattr(mesh_replay, 'ingest_bundle', observed_ingest)

    def decision(symmetry):
        return {key: symmetry.get(key) for key in SYMMETRY_DECISION_FIELDS}

    async def scenario():
        app, store, runtime, _engine = app_for(tmp_path)
        try:
            status, raw_response = await _request(app, 'POST', '/api/mesh-replay', body=package)
            # Prepared by this build's rules, not the exporting build's.
            assert rebuilt[0]['symmetry']['symmetry_rules'] == SYMMETRY_RULES
            assert decision(rebuilt[0]['symmetry']) == decision(package['interpretation']['symmetry'])
            assert decision(package['interpretation']['symmetry'])['domain_planes'] == ['x0', 'y0']
            elsewhere = off_frozen_platform(CAD_HALF_68BDC4662_PLATFORM)
            if elsewhere:
                assert status == 200 or (status == 422 and json.loads(raw_response)['detail']
                                         == mesh_replay.CAD_REPLAY_OTHER_RULES), (status, raw_response)
                return elsewhere
            assert status == 200, raw_response
            opened = json.loads(raw_response)
            record = opened['record']
            assert record['msh_text'] == package['solver_msh_text']
            assert mesh_replay.read_verified_import_mesh(record) == package['solver_msh_text']
            assert decision(record['symmetry']) == decision(package['interpretation']['symmetry'])
            assert solve_model_sha256({**record, 'symmetry': package['interpretation']['symmetry']}) \
                == package['solve_model_sha256']
            assert opened['request']['geometry']['ingest_id'] == record['ingest_id']
            assert await call(app, 'POST', '/api/mesh-replay', package) == opened
            assert len(store.ingest_records()) == 1
        finally:
            await runtime.shutdown()
            store.close()
        return None

    elsewhere = asyncio.run(scenario())
    if elsewhere:
        pytest.skip(elsewhere)

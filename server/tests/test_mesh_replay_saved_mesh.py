"""A CAD replay whose model this build triangulates differently opens on its saved mesh.

``cad-half-68bdc4662.wgreplay`` holds a gmsh 4.15.2 mesh of 470 triangles; gmsh 5
makes 472 of the same model. Its refusals here are packages that are consistent in
themselves (every digest and the solve identity recomputed), so only the check named
stands between them and a solve.
"""

import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
from functools import partial
import json
from pathlib import Path

import numpy as np
import pytest

from server.cadlink.intake.ingest import build_deferred_viewport, ingest_bundle
from server.cadlink.interpretation.domain_decision import _sha256, decision_problem, decision_sha256
from server.jobs import mesh_replay
from server.jobs.mesh_replay import _digest, _other_surface, _saved_mesh_build
from server.mesh.artifact import read_verified_import_mesh
from server.mesh.file_import import FileMesh, mesh_text, parse_file_mesh
from server.mesh.imported import SYMMETRY_RULES
from server.mesh.prepared_record import solve_model_sha256
from server.solver.imported_channels import imported_validity_metadata
from server.tests._frozen_bytes import off_frozen_platform
import test_cadlink_domain_automatic
from test_cadlink_cut_reflection import _box_bundle
from test_cadlink_domain_automatic import _ingest
from test_file_mesh_roles_symmetry import box_mesh
from test_mesh_replay import CAD_HALF_68BDC4662_PLATFORM, app_for, call, package_solve_identity, rehash

FIXTURE = Path(__file__).parent / "fixtures/mesh_replay/cad-half-68bdc4662.wgreplay"


def reseal(package):
    """Every digest a package holds, recomputed from what it now holds."""

    interpretation = package["interpretation"]
    package["solver_sha256"] = _digest(package["solver_msh_text"])
    decision = interpretation["domain_decision"]
    decision["identity"]["mesh_content_sha256"] = package["solver_sha256"]
    decision["identity"]["observations_sha256"] = _sha256(interpretation["domain_interpretation"]["observations"])
    decision["identity"]["decision_sha256"] = decision_sha256(decision)
    package["solve_model_sha256"] = package_solve_identity(package)
    rehash(package)
    return package


async def solve(app, runtime, opened, press):
    accepted = await call(app, "POST", "/api/solve", {**opened["request"], "client_request_id": press})
    await runtime.wait_idle()
    assert runtime.store.get_job_row(accepted["job_id"])["status"] == "complete"
    return accepted["job_id"]


@pytest.fixture(scope="module")
def packages(tmp_path_factory):
    """The saved package as its build sealed it, and as this build exports the opened run."""

    pytest.importorskip("gmsh")
    elsewhere = off_frozen_platform(CAD_HALF_68BDC4662_PLATFORM)
    if elsewhere:
        pytest.skip(elsewhere)
    other = json.loads(FIXTURE.read_bytes())

    async def export():
        app, store, runtime, _ = app_for(tmp_path_factory.mktemp("exporting"))
        try:
            opened = await call(app, "POST", "/api/mesh-replay", other)
            job_id = await solve(app, runtime, opened, "export-press")
            return await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay")
        finally:
            await runtime.shutdown()
            store.close()

    own = asyncio.run(export())
    assert own["interpretation"]["symmetry"]["symmetry_rules"] == SYMMETRY_RULES
    assert "symmetry_rules" not in other["interpretation"]["symmetry"]
    assert own["solver_msh_text"] == other["solver_msh_text"]
    # The helper changes nothing about a package that is already consistent.
    for package in (own, other):
        assert reseal(deepcopy(package)) == package
    return {"own-rules": own, "other-rules": other}


@pytest.mark.parametrize("rules", ["own-rules", "other-rules"])
def test_the_saved_mesh_is_opened_solved_and_exported_again(tmp_path, packages, rules):
    package = packages[rules]
    saved = package["solver_msh_text"]

    async def scenario():
        app, store, runtime, engine = app_for(tmp_path / "opened")
        try:
            opened = await call(app, "POST", "/api/mesh-replay", package)
            record = opened["record"]
            # Every statement about the mesh is about the saved one.
            assert record["msh_text"] == read_verified_import_mesh(record) == saved
            assert record["mesh_content_sha256"] == package["solver_sha256"]
            assert record["mesh"]["stats"]["triangle_count"] == 470
            assert record["mesh"]["stats"]["tag_counts"] == {"1": 462, "101": 8}
            assert record["sizing_estimate"]["measured"]["n_triangles"] == 470
            assert record["mesh"]["integrity"]["off_plane_open_edge_count"] == 0
            assert "surface_deviation" not in record["mesh"]["metadata"]
            validity = imported_validity_metadata(record)
            assert validity["source-hf"]["effective_max_valid_frequency_hz"] == pytest.approx(8433, rel=0.05)
            assert record["domain_interpretation"] == package["interpretation"]["domain_interpretation"]
            assert decision_problem(record) is None
            assert record["solve_model_sha256"] == solve_model_sha256(record)
            if rules == "own-rules":
                assert record["solve_model_sha256"] == package["solve_model_sha256"]
            assert "mesh_lookup_key" not in record
            # Repeated and simultaneous opens, and a restart, reuse the one record.
            assert await asyncio.gather(*(call(app, "POST", "/api/mesh-replay", package) for _ in range(2))) \
                == [opened, opened]
            store.close()
            store.initialize()
            assert await call(app, "POST", "/api/mesh-replay", package) == opened
            assert len(store.ingest_records()) == 1
            job_id = await solve(app, runtime, opened, "press")
            assert [run[1] for run in engine.calls] == [saved]
            assert runtime.store.get_mesh_artifact(job_id) == saved
            exported = await call(app, "GET", f"/api/jobs/{job_id}/mesh-replay")
            assert exported["solver_msh_text"] == saved
            assert exported["solve_model_sha256"] == record["solve_model_sha256"]
        finally:
            await runtime.shutdown()
            store.close()
        app, store, runtime, _ = app_for(tmp_path / "again")
        try:
            again = await call(app, "POST", "/api/mesh-replay", exported)
            assert again["record"]["msh_text"] == saved
            assert again["record"]["solve_model_sha256"] == record["solve_model_sha256"]
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("delivered_first", [False, True])
def test_a_cad_delivery_of_the_same_model_never_gets_the_saved_mesh(tmp_path, packages, delivered_first):
    package = packages["own-rules"]
    saved = package["solver_msh_text"]

    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)

        bundle = tmp_path / "sent.wgreturn"
        bundle.mkdir()
        (bundle / "wgreturn.json").write_bytes(package["manifest_text"].encode())
        for name, encoded in package["members_base64"].items():
            (bundle / name).write_bytes(base64.b64decode(encoded))

        async def deliver():
            return await asyncio.to_thread(
                ingest_bundle, bundle, package["request"]["geometry"]["mesh"], [], store, tmp_path,
                prep_options=package["preparation"], defer_viewport=True)

        try:
            if delivered_first:
                assert (await deliver())["mesh_cache_hit"] is False
            opened = (await call(app, "POST", "/api/mesh-replay", package))["record"]
            assert opened["msh_text"] == read_verified_import_mesh(opened) == saved
            delivered = await deliver()
            # Served from the cache (the replay's own rebuild fills it too), and not the saved mesh.
            assert delivered["mesh_cache_hit"] is True
            assert delivered["mesh"]["stats"]["triangle_count"] == 468
            assert read_verified_import_mesh(delivered) != saved
            assert delivered["mesh_store_path"] != opened["mesh_store_path"]
            assert delivered["solve_model_sha256"] != opened["solve_model_sha256"]
            index = [path.read_text().strip() for path in (tmp_path / "imports/meshes/index").iterdir()]
            assert delivered["mesh_cache_key"] in index and opened["mesh_cache_key"] not in index
            # ... and no delivery disturbed the opened run, whose display mesh can still be made.
            assert read_verified_import_mesh(opened) == saved
            assert (await call(app, "POST", "/api/mesh-replay", package))["record"]["ingest_id"] == opened["ingest_id"]
            display = await asyncio.to_thread(build_deferred_viewport, opened, tmp_path)
            assert display["transformed_geometry_hash"] == opened["transformed_geometry_hash"]
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


def _moved(mesh):
    # Along the axis, by more than the triangles are off the CAD surface.
    mesh.points[:, 2] += 2e-3
    return mesh


def _scaled(mesh):
    mesh.points[:] *= 1.05
    return mesh


def _holed(mesh):
    keep = np.arange(len(mesh.triangles)) != int(np.argmin(_areas(mesh)))
    return FileMesh(mesh.points, mesh.triangles[keep], mesh.tags[keep], mesh.names)


def _retagged(mesh):
    mesh.tags[int(np.flatnonzero(mesh.tags == 101)[0])] = 1
    return mesh


def _renamed(mesh):
    return FileMesh(mesh.points, mesh.triangles, mesh.tags,
                    {tag: name.replace("role=HF", "role=MF") for tag, name in mesh.names.items()})


def _flipped(mesh):
    return FileMesh(mesh.points, mesh.triangles[:, [0, 2, 1]], mesh.tags, mesh.names)


def _off_the_mirror(mesh):
    # One rim corner a thousandth of a millimetre off the x = 0 mirror plane.
    corner = int(np.flatnonzero((mesh.points[:, 0] == 0) & (mesh.points[:, 1] > 1e-3))[0])
    mesh.points[corner, 0] = 1e-6
    return mesh


def _dented(mesh):
    # One wall corner three millimetres in, away from every opening and source: too little for any area to show.
    rim = np.unique(mesh.triangles[mesh.tags == 101])
    depth = mesh.points[:, 2]
    free = (mesh.points[:, 0] > 5e-3) & (mesh.points[:, 1] > 5e-3) & (depth > depth.min() + 5e-3) & (depth < depth.max() - 5e-3)
    corner = int(np.setdiff1d(np.flatnonzero(free), rim)[0])
    mesh.points[corner] *= 1 - 3e-3 / np.linalg.norm(mesh.points[corner])
    return mesh


def _areas(mesh):
    a, b, c = (mesh.points[mesh.triangles[:, corner]] for corner in range(3))
    return np.linalg.norm(np.cross(b - a, c - a), axis=1) / 2


@pytest.mark.parametrize("rules", ["own-rules", "other-rules"])
@pytest.mark.parametrize("change,problem", [
    (_moved, "its outer dimensions differ"),
    (_scaled, "its outer dimensions differ"),
    (_holed, "a surface has another shape, place, facing or opening"),
    (_retagged, "a surface has another shape, place, facing or opening"),
    (_flipped, "a surface has another shape, place, facing or opening"),
    (_renamed, "its surface groups are named or tagged differently"),
    (_off_the_mirror, "its symmetry cut does not verify"),
    (_dented, "a corner is "),
])
def test_a_package_with_another_mesh_is_refused(tmp_path, monkeypatch, packages, rules, change, problem):
    package = deepcopy(packages[rules])
    package["solver_msh_text"] = mesh_text(change(parse_file_mesh(package["solver_msh_text"])))
    refuse(tmp_path, monkeypatch, reseal(package), rules, "solver_mesh", problem)


def test_the_same_mesh_written_another_way_is_accepted(tmp_path, packages):
    """The control for the refusals above: their rewriting and resealing alone refuse nothing."""

    package = deepcopy(packages["other-rules"])
    package["solver_msh_text"] = mesh_text(parse_file_mesh(package["solver_msh_text"]))
    assert package["solver_msh_text"] != packages["other-rules"]["solver_msh_text"]
    reseal(package)

    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)
        try:
            opened = await call(app, "POST", "/api/mesh-replay", package)
            assert opened["record"]["msh_text"] == package["solver_msh_text"]
        finally:
            await runtime.shutdown()
            store.close()

    asyncio.run(scenario())


def refuse(tmp_path, monkeypatch, package, rules, failed, problem=None):
    diagnostics = []
    monkeypatch.setattr(mesh_replay, "record_preparation_diagnostic",
                        lambda stage, evidence, **_kwargs: diagnostics.append(evidence))

    async def scenario():
        app, store, runtime, _ = app_for(tmp_path)
        try:
            answer = await call(app, "POST", "/api/mesh-replay", package, expected=422)
            assert store.ingest_records() == []
            return answer["detail"]
        finally:
            await runtime.shutdown()
            store.close()

    detail = asyncio.run(scenario())
    assert detail == (mesh_replay.CAD_REPLAY_MISMATCH if rules == "own-rules" else mesh_replay.CAD_REPLAY_OTHER_RULES)
    assert failed in diagnostics[0]["failed"]
    if problem is None:
        # The solve identity covers most of these fields, so it may fail with them.
        assert [name for name in diagnostics[0]["failed"] if name == failed or name != "solve_model_sha256"] == [failed]
        assert diagnostics[0]["saved_mesh_problem"] is None
    else:
        assert diagnostics[0]["saved_mesh_problem"].startswith(problem)


def _set(*path, value):
    def change(package):
        target = package
        for key in path[:-1]:
            target = target[key]
        assert target[path[-1]] != value
        target[path[-1]] = value
    return change


@pytest.mark.parametrize("rules", ["own-rules", "other-rules"])
@pytest.mark.parametrize("change,failed,sealed", [
    # What decides the physics is compared exactly, however the mesh was made.
    (_set("interpretation", "symmetry", "reflected_planes", value=["x0"]), "interpretation.symmetry", True),
    (_set("interpretation", "domain_interpretation", "conclusions", "y0", "status", value="straddles"),
     "interpretation.domain_interpretation", True),
    # A count may differ; an opening that is not there may not.
    (_set("interpretation", "domain_interpretation", "observations", "other_open_edges", value=3),
     "interpretation.domain_interpretation", True),
    (_set("interpretation", "domain_decision", "confidence", value="refused"), "interpretation.domain_decision", True),
    (_set("interpretation", "sources", 0, "role", value="MF"), "interpretation.sources", True),
    (_set("interpretation", "anchor", "design_id", value="other"), "interpretation.anchor", True),
    (_set("interpretation", "polar_grid_derivation", "axes", "horizontal", "minimum_deg", value=-180.0),
     "interpretation.polar_grid_derivation", True),
    (_set("interpretation", "post_cut_source_areas", "source-hf", "retained_child_area_mm2", value=1.0),
     "interpretation.post_cut_source_areas", True),
    # The package's own statements must hold together.
    (_set("interpretation", "domain_decision", "identity", "observations_sha256", value="sha256:" + "0" * 64),
     "package_domain_decision", False),
    (_set("solve_model_sha256", value="sha256:" + "0" * 64), "solve_model_sha256", False),
])
def test_a_saved_mesh_does_not_excuse_other_differences(tmp_path, monkeypatch, packages, rules, change, failed, sealed):
    package = deepcopy(packages[rules])
    change(package)
    (reseal if sealed else rehash)(package)
    refuse(tmp_path, monkeypatch, package, rules, failed)


# -- the comparison itself, on every platform -------------------------------------------


def _other_diagonals(mesh):
    """The same flat faces, two triangles in each cut along the other diagonal."""

    triangles = mesh.triangles.copy()
    changed = 0
    for first in range(len(triangles)):
        for second in range(first + 1, len(triangles)):
            shared = sorted(set(triangles[first]) & set(triangles[second]))
            if len(shared) != 2 or mesh.tags[first] != mesh.tags[second]:
                continue
            a, b = shared
            while triangles[first][0] in shared:
                triangles[first] = np.roll(triangles[first], 1)
            apex, a, b = triangles[first]
            other = next(int(node) for node in triangles[second] if node not in shared)
            replacement = np.array([[apex, a, other], [other, b, apex]])
            corners = mesh.points[replacement]
            normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
            before = mesh.points[triangles[first]]
            normal = np.cross(before[1] - before[0], before[2] - before[0])
            areas = np.linalg.norm(normals, axis=1)
            # Both new triangles face the same way, so the four corners are flat and convex.
            if areas.min() > 0.2 * np.linalg.norm(normal) and np.allclose(
                    normals / areas[:, None], normal / np.linalg.norm(normal), rtol=0, atol=1e-9):
                triangles[[first, second]] = replacement
                changed += 1
                break
        if changed == 4:
            return FileMesh(mesh.points, triangles, mesh.tags, mesh.names)
    raise AssertionError("the mesh has flat quadrilaterals")


def _refined(mesh, count=None):
    """The first ``count`` triangles (all of them by default) split in three."""

    count = len(mesh.triangles) if count is None else count
    points, triangles, tags = mesh.points.tolist(), mesh.triangles[count:].tolist(), mesh.tags[count:].tolist()
    for (a, b, c), tag in zip(mesh.triangles[:count], mesh.tags[:count], strict=True):
        points.append(mesh.points[[a, b, c]].mean(axis=0).tolist())
        centre = len(points) - 1
        triangles += [[a, b, centre], [b, c, centre], [c, a, centre]]
        tags += [tag] * 3
    return FileMesh(np.asarray(points), np.asarray(triangles), np.asarray(tags), mesh.names)


def _built(mesh, planes=()):
    return {
        "msh_text": mesh_text(mesh), "symmetry": {"domain_planes": list(planes)},
        "sizing_estimate": {}, "reflection": None,
        "metadata": {
            "surface_deviation": {"peak_mm": 0.0}, "surface_deviation_mm": 0.15, "tag_namespace": "wg-import-v1",
            "tag_map": {}, "occ_tessellation": {}, "postprocess": {}, "mesh_frequency_validation": {"per_source": {
                "hf": {"name": "hf", "tag": 101, "requested_resolution_mm": 8.0},
                "mf": {"name": "mf", "tag": 102, "requested_resolution_mm": 8.0}}},
        },
    }


@pytest.mark.parametrize("planes", [(), ("x0",), ("x0", "y0")])
def test_another_triangulation_of_the_same_surface_is_adopted(planes):
    mesh = box_mesh(planes=planes)
    other = _other_diagonals(mesh)
    assert mesh_text(other) != mesh_text(mesh)
    adopted, problem = _saved_mesh_build(_built(mesh, planes), mesh_text(other), 30.0)
    assert problem is None
    assert adopted["msh_text"] == mesh_text(other)
    # The same bytes adopt nothing: the ordinary record stands.
    assert _saved_mesh_build(_built(mesh, planes), mesh_text(mesh), 30.0) == (None, None)


def _with_shell(mesh, *, flipped=False, dx=0.0):
    """The box with a small closed shell inside it, which its outer dimensions do not show."""

    small = box_mesh()
    points = small.points * 0.1 + np.array([0.08 + dx, 0.08, 0.1])
    faces = small.triangles[:, [0, 2, 1]] if flipped else small.triangles
    return FileMesh(np.concatenate((mesh.points, points)), np.concatenate((mesh.triangles, faces + len(mesh.points))),
                    np.concatenate((mesh.tags, np.ones(len(faces), dtype=int))), mesh.names)


def _unused_corner(mesh):
    return FileMesh(np.concatenate((mesh.points, [[0.1, 0.1, 0.1]])), mesh.triangles, mesh.tags, mesh.names)


def _degenerate(mesh):
    first = mesh.triangles[0]
    return FileMesh(mesh.points, np.concatenate((mesh.triangles, [[first[0], first[0], first[1]]])),
                    np.concatenate((mesh.tags, [mesh.tags[0]])), mesh.names)


def _with_patches(*places):
    """The box with small square patches of one tag, each its own piece, standing inside it."""

    box = box_mesh()
    points, triangles, tags = box.points, box.triangles, box.tags
    for x in places:
        square = np.array([[0, 0, 0], [0.01, 0, 0], [0.01, 0.01, 0], [0, 0.01, 0]]) + [x, 0.1, 0.1]
        triangles = np.concatenate((triangles, np.array([[0, 1, 2], [0, 2, 3]]) + len(points)))
        points, tags = np.concatenate((points, square)), np.concatenate((tags, [1, 1]))
    return FileMesh(points, triangles, tags, box.names)


def test_pieces_are_matched_one_by_one():
    near, apart = _with_patches(0.08, 0.11), _with_patches(0.05, 0.14)
    # Together the two patches have the same area, centre and volume in both.
    assert np.allclose(*(sum(mesh_replay._surface_parts(mesh)[-2:, 2:]) for mesh in (near, apart)), atol=1e-12)
    assert _other_surface(near, near, 0.0) is None
    assert _other_surface(apart, near, 1e3) == "a surface has another shape, place, facing or opening"
    # As many pieces, and each like one of the others: still not the same pieces.
    assert _other_surface(_with_patches(0.05, 0.05, 0.14), _with_patches(0.05, 0.14, 0.14), 1e3) is not None


def test_a_saved_corner_may_be_as_far_off_as_the_rebuilt_triangles_are():
    mesh = box_mesh()
    dented = FileMesh(mesh.points.copy(), mesh.triangles, mesh.tags, mesh.names)
    wall = np.isclose(mesh.points, [0.2, 0.1, 0.15]).all(axis=1)
    assert wall.sum() == 1
    dented.points[wall, 0] -= 1e-4
    assert _other_surface(dented, mesh, 0.1 / 2.5) is None
    assert "a corner is 0.1 mm off" in _other_surface(dented, mesh, 0.09 / 2.5)


def test_a_round_outline_may_end_between_corners():
    mesh = box_mesh()
    longer = FileMesh(mesh.points * [1, 1, 1 + 5e-5 / np.ptp(mesh.points[:, 2])], mesh.triangles, mesh.tags, mesh.names)
    off_mm = np.abs(longer.points - mesh.points).max() * 1000
    assert _other_surface(longer, mesh, off_mm) is None
    assert _other_surface(longer, mesh, off_mm - 0.001) == "its outer dimensions differ"


def _tube(sides):
    """An open half tube of 12 mm radius and 40 mm length with ``sides`` flat sides."""

    angles = np.linspace(0, np.pi, sides + 1)
    ring = np.column_stack((0.012 * np.cos(angles), 0.012 * np.sin(angles)))
    points = np.concatenate([np.column_stack((ring, np.full(len(ring), z))) for z in (0.0, 0.04)])
    low = np.arange(sides)
    faces = np.concatenate((np.column_stack((low, low + 1, low + sides + 2)),
                            np.column_stack((low, low + sides + 2, low + sides + 1))))
    return FileMesh(points, faces, np.ones(len(faces), dtype=int), {1: "wg-import-v1|rigid"})


def test_a_coarser_saved_mesh_is_accepted_and_a_much_finer_one_is_not():
    fine, off_mm = _tube(24), 12 * (1 - np.cos(np.pi / 48))
    # Its corners lie on the fine tube's own, the fine tube's off its flat sides.
    assert _other_surface(_tube(8), fine, off_mm) is None
    assert _other_surface(_tube(5), fine, off_mm) == "it has 10 triangles where this model gives 48"
    assert _other_surface(_tube(24), _tube(16), 12 * (1 - np.cos(np.pi / 32))) == (
        "it has 48 triangles where this model gives 32")


def _plate(pit_mm=None):
    """A 400 mm plate of 40 mm squares with a flange; one square may have a pit in its middle."""

    side = np.arange(11) * 0.04
    points = np.array([[x, y, -0.03 if y == 0 else 0.0] for y in side for x in side])
    faces = [face for row in range(10) for low in range(row * 11, row * 11 + 10)
             for face in ((low, low + 1, low + 12), (low, low + 12, low + 11))]
    if pit_mm is not None:
        low = 5 * 11 + 5
        faces = [face for face in faces if face not in ((low, low + 1, low + 12), (low, low + 12, low + 11))]
        faces += [(a, b, len(points)) for a, b in ((low, low + 1), (low + 1, low + 12), (low + 12, low + 11), (low + 11, low))]
        points = np.concatenate((points, [[0.22, 0.22, -pit_mm * 1e-3]]))
    return FileMesh(points, np.array(faces), np.ones(len(faces), dtype=int), {1: "wg-import-v1|rigid"})


def test_a_detail_the_saved_mesh_lacks_is_refused():
    """Every saved corner is on the rebuilt mesh; only the rebuilt corner in the pit is off the saved one."""

    allowed_mm = 0.27 * np.hypot(40, 40)
    assert _other_surface(_plate(), _plate(pit_mm=allowed_mm - 0.1), 0.15) is None
    assert _other_surface(_plate(), _plate(pit_mm=allowed_mm + 0.1), 0.15).startswith("a corner is 15.4 mm off")


def test_the_nearest_triangle_sets_the_limit_not_the_largest():
    """The same missing pit beside one long triangle elsewhere on the model."""

    def with_long(mesh):
        extra = np.array([[2.0, 0, 0], [4.0, 0, 0], [4.0, 0.4, 0]])
        return FileMesh(np.concatenate((mesh.points, extra)),
                        np.concatenate((mesh.triangles, [np.arange(3) + len(mesh.points)])),
                        np.append(mesh.tags, 1), mesh.names)

    assert _other_surface(with_long(_plate()), with_long(_plate(pit_mm=18)), 0.15).startswith("a corner is ")


@pytest.mark.parametrize("measured,accepted_mm", [
    ({"peak_mm": 0.0, "peak_facet_longest_edge_mm": 0.0}, 0.375),
    ({"peak_mm": 0.4, "peak_facet_longest_edge_mm": 10.0}, 1.0),
    # The far side of a ball, not how far any triangle is off it.
    ({"peak_mm": 199.9, "peak_facet_longest_edge_mm": 11.0}, 0.375),
    (None, 0.375),
])
def test_the_measured_deviation_is_used_only_where_a_triangle_can_be_that_far_off(measured, accepted_mm):
    mesh = box_mesh()
    built = _built(mesh)
    built["metadata"]["surface_deviation"] = measured

    def problem(dent_mm):
        dented = FileMesh(mesh.points.copy(), mesh.triangles, mesh.tags, mesh.names)
        dented.points[np.isclose(mesh.points, [0.2, 0.1, 0.15]).all(axis=1), 0] -= dent_mm * 1e-3
        return _saved_mesh_build(built, mesh_text(dented), 30.0)[1]

    assert problem(accepted_mm - 0.02) is None
    assert problem(accepted_mm + 0.02).startswith("a corner is ")


def test_a_recovered_reflected_cut_is_described_from_the_saved_mesh(tmp_path):
    """Every statement an ordinary record makes about its mesh, made about the saved one."""

    pytest.importorskip("gmsh")
    saved = {}

    def adopt(built):
        saved["text"] = mesh_text(_refined(_other_diagonals(parse_file_mesh(built["msh_text"])), 1))
        adopted, problem = _saved_mesh_build(built, saved["text"], 30.0)
        assert problem is None
        saved["build"] = adopted
        return adopted

    bundle = _box_bundle(tmp_path, "neg-box")
    ordinary = _ingest(bundle, tmp_path / "ordinary")
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(test_cadlink_domain_automatic, "ingest_bundle", partial(ingest_bundle, adopt_mesh=adopt))
        record = _ingest(bundle, tmp_path / "adopted")
    assert ordinary["reflection"]["axes"] == ["x"]
    assert read_verified_import_mesh(record) == saved["text"] != read_verified_import_mesh(ordinary)
    assert decision_problem(record) is None
    # The cut was read from the model as it arrived, which this mesh does not change.
    assert record["domain_interpretation"] == ordinary["domain_interpretation"]
    only_while_meshing = {"surface_deviation", "postprocess", "topology"}
    held, usual = record["mesh"], ordinary["mesh"]
    assert set(held["metadata"]) == set(usual["metadata"]) - only_while_meshing | {"adopted_from_replay"}
    assert set(held["stats"]) == set(usual["stats"]) and set(held["integrity"]) == set(usual["integrity"])
    assert set(record["symmetry_verification"]) == set(ordinary["symmetry_verification"])
    assert set(record["reflection"]) == set(ordinary["reflection"])
    mesh = parse_file_mesh(saved["text"])
    areas = {str(tag): _areas(mesh)[mesh.tags == tag].sum() * 1e6 for tag in np.unique(mesh.tags)}
    assert record["reflection"]["triangle_count"] == held["stats"]["triangle_count"] == len(mesh.triangles)
    assert record["reflection"]["final_tag_areas"] == pytest.approx(areas)
    assert {tag: area["before"] for tag, area in record["reflection"]["tag_areas"].items()} == pytest.approx(areas)
    # The limit is this mesh's own: the other diagonals are longer or shorter edges.
    ours, theirs = imported_validity_metadata(record), imported_validity_metadata(ordinary)
    assert set(ours) == set(theirs) and ours
    for source in ours:
        assert set(ours[source]) == set(theirs[source])
        assert ours[source]["effective_max_valid_frequency_hz"] > 0


def _pinhole(mesh, *, open_=False):
    """One triangle with a tiny one inside it; ``open_`` leaves that one out. No area shows it."""

    corners = mesh.triangles[0]
    centre = mesh.points[corners].mean(axis=0)
    a, b, c = corners
    d, e, f = range(len(mesh.points), len(mesh.points) + 3)
    ring = [[a, b, d], [b, e, d], [b, c, e], [c, f, e], [c, a, f], [a, d, f]] + ([] if open_ else [[d, e, f]])
    return FileMesh(
        np.concatenate((mesh.points, centre + (mesh.points[corners] - centre) * 1e-3)),
        np.concatenate((mesh.triangles[1:], ring)),
        np.concatenate((mesh.tags[1:], np.full(len(ring), mesh.tags[0]))), mesh.names)


@pytest.mark.parametrize("base,change,problem", [
    (box_mesh, _flipped, "a surface has another shape"),
    (box_mesh, _holed, "a surface has another shape"),
    (lambda: _pinhole(box_mesh()), lambda _mesh: _pinhole(box_mesh(), open_=True), "a surface has another shape"),
    (lambda: _with_shell(box_mesh()), lambda _mesh: _with_shell(box_mesh(), flipped=True), "a surface has another shape"),
    (lambda: _with_shell(box_mesh()), lambda _mesh: _with_shell(box_mesh(), dx=1e-3), "a corner is 1 mm off"),
    (box_mesh, _refined, "it has 144 triangles where this model gives 48"),
    (box_mesh, _unused_corner, "it has corners no triangle uses"),
    (box_mesh, _degenerate, "meshing: postprocessed imported mesh failed topology"),
])
def test_what_no_triangulation_changes_must_agree(base, change, problem):
    mesh = base()
    adopted, found = _saved_mesh_build(_built(mesh), mesh_text(change(base())), 30.0)
    assert adopted is None
    assert found.startswith(problem)


def test_the_saved_mesh_is_held_to_the_size_limits(monkeypatch):
    from server.mesh import builder

    mesh = box_mesh()
    other = mesh_text(_other_diagonals(mesh))
    with monkeypatch.context() as limited:
        limited.setattr(builder, "MAX_SOLVER_MESH_ARTIFACT_TRIANGLES", 10)
        adopted, problem = _saved_mesh_build(_built(mesh), other, 30.0)
        assert adopted is None and "triangles" in problem
    with monkeypatch.context() as limited:
        limit = replace(builder.dense_solver_memory_limit(), bytes=1)
        limited.setattr(builder, "dense_solver_memory_limit", lambda: limit)
        adopted, problem = _saved_mesh_build(_built(mesh), other, 30.0)
        assert adopted is None and "memory" in problem
    assert _saved_mesh_build(_built(mesh), "not a mesh", 30.0)[0] is None
    assert _other_surface(mesh, mesh, 0.0) is None

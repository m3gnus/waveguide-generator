"""The experimental assembly mesh STL: the assembly's own solver mesh, every surface in it.

The real design mesher builds the geometries here (in process, as tests run
it). The ordinary STL export is covered, unchanged, by its own tests.
"""

from __future__ import annotations

import asyncio
from collections import Counter
import copy
import importlib.util
import struct

from fastapi import HTTPException
import numpy as np
import pytest

from server.exports import api, core
from server.exports.api import ExportRequest
from server.exports.core import ASSEMBLY_STL_NOTICE, assembly_stl
from server.mesh.builder import AssemblyRefusal, _build_assembly_sync
from server.mesh.file_import import parse_file_mesh
from test_design_assembly_record import HORN, assembly, woofer

needs_diaphragm_mesher = pytest.mark.skipif(
    importlib.util.find_spec("hornlab_mesher.design_diaphragm") is None,
    reason="installed mesher predates sketched diaphragms",
)

_TINY_MSH = """$MeshFormat
2.2 0 8
$EndMeshFormat
$Nodes
4
1 0 0 0
2 0.01 0 0
3 0 0.02 0
4 0 0 0.03
$EndNodes
$Elements
3
1 2 2 1 1 1 2 3
2 2 2 2 2 1 3 4
3 2 2 7 7 2 3 4
$EndElements
"""


def _built(msh: str = _TINY_MSH, *, source_tags=None, multiplier=1.0, warnings=()):
    return {
        "msh_text": msh,
        "metadata": {"source_tags": {"w/cone": 7} if source_tags is None else source_tags},
        "stats": {"units": "m", "domain_multiplier": multiplier, "warnings": list(warnings)},
    }


def _facets(data: bytes) -> np.ndarray:
    count = struct.unpack_from("<I", data, 80)[0]
    assert len(data) == 84 + 50 * count
    records = np.frombuffer(data, dtype=np.dtype(
        [("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")]), count=count, offset=84)
    corners = records["v"].astype(float)
    # Every stored normal is the unit normal of the corners written beside it.
    normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    lengths = np.linalg.norm(normals, axis=1)
    assert np.all(lengths > 0)
    np.testing.assert_allclose(records["n"], normals / lengths[:, None], atol=1e-3)
    return corners


def _oriented(corners: np.ndarray) -> Counter:
    """How often each float32 triangle occurs, whichever corner is written first.

    Reversing a triangle's winding gives a different key.
    """
    turned = (
        min(triangle[start:] + triangle[:start] for start in range(3))
        for triangle in ([tuple(corner) for corner in t] for t in np.asarray(corners, dtype=np.float32).tolist())
    )
    return Counter(map(tuple, turned))


def _expected_mm(mesh, triangles: np.ndarray) -> np.ndarray:
    # The same (x, vertical, axial) -> (x, -vertical, axial) millimetres as the
    # STL export. That is a reflection, so the last two corners swap to keep the
    # mesh's normal side.
    points = np.column_stack((mesh.points[:, 0] * 1000.0, -mesh.points[:, 1] * 1000.0, mesh.points[:, 2] * 1000.0))
    return points[triangles[:, [0, 2, 1]]]


def _check_every_surface(built, data: bytes) -> None:
    mesh = parse_file_mesh(built["msh_text"])
    facets = _facets(data)
    assert len(facets) == len(mesh.triangles)
    written = _oriented(facets)
    for tag in {int(tag) for tag in np.unique(mesh.tags)}:
        assert _oriented(_expected_mm(mesh, mesh.triangles[mesh.tags == tag])) <= written, tag
    assert written == _oriented(_expected_mm(mesh, mesh.triangles))
    # Millimetres, not the mesher's metres: the box alone is hundreds of mm.
    assert np.ptp(facets.reshape(-1, 3), axis=0).max() > 100.0


def test_every_tag_is_written_in_millimetres_with_the_notice() -> None:
    result = assembly_stl(_built(warnings=["Large mesh."]), "asm")
    facets = _facets(result.data)
    assert result.data[:3] == b"asm"
    assert len(facets) == 3
    # Tag 2 (the throat) and tag 7 (a woofer patch) are not dropped, as the horn STL drops them.
    assert _oriented(facets) == _oriented(np.asarray([
        [[0, 0, 0], [0, -20, 0], [10, 0, 0]],
        [[0, 0, 0], [0, 0, 30], [0, -20, 0]],
        [[10, 0, 0], [0, 0, 30], [0, -20, 0]],
    ], dtype=float))
    assert result.warning == f"{ASSEMBLY_STL_NOTICE} Large mesh."
    for words in ("solver resolution", "diaphragm", "no mechanical mounting holes", "not for fabrication"):
        assert words in ASSEMBLY_STL_NOTICE


def test_unexpected_units_are_refused_before_scaling() -> None:
    built = _built()
    built["stats"]["units"] = "mm"
    with pytest.raises(AssemblyRefusal, match="metres"):
        assembly_stl(built)


def test_a_symmetry_cut_is_refused() -> None:
    with pytest.raises(AssemblyRefusal, match="full model only"):
        assembly_stl(_built(multiplier=2.0))
    with pytest.raises(AssemblyRefusal, match="full model only"):
        assembly_stl({**_built(), "stats": {}})


def test_a_declared_source_surface_missing_from_the_mesh_is_refused() -> None:
    with pytest.raises(RuntimeError, match="tags 9"):
        assembly_stl(_built(source_tags={"w/cone": 7, "w/cap": 9}))


def test_no_assembly_is_refused_before_any_build(monkeypatch) -> None:
    async def no_build(*_args, **_kwargs):
        raise AssertionError("an export without an assembly must not mesh")

    monkeypatch.setattr(core, "run_mesh_build", no_build)
    request = ExportRequest.model_validate({"design": copy.deepcopy(HORN), "designRevision": 3})
    with pytest.raises(HTTPException) as refused:
        asyncio.run(api.export_assembly_stl(request))
    assert refused.value.status_code == 422
    assert refused.value.detail == AssemblyRefusal.NO_ASSEMBLY


def test_an_unfinished_sketch_is_refused_before_any_build(monkeypatch) -> None:
    from test_assembly_diaphragms import sketched_design

    async def no_build(*_args, **_kwargs):
        raise AssertionError("an unfinished sketch must not mesh")

    monkeypatch.setattr(core, "run_mesh_build", no_build)
    config = sketched_design()
    config.root.assembly.woofers[0].shape.status = "unfinished"
    with pytest.raises(AssemblyRefusal, match="Finish or revert the Woofer aa sketch before exporting"):
        asyncio.run(core.build_assembly_stl(config))


def test_route_exports_the_real_assembly_mesh_through_the_export_child(monkeypatch) -> None:
    lanes, seen = [], []
    real_build, real_serialize = core.run_mesh_build, core.assembly_stl

    async def observed(fn, *args, lane, **kwargs):
        lanes.append((fn, lane))
        return await real_build(fn, *args, lane=lane, **kwargs)

    def kept(built, model_name):
        seen.append(built)
        return real_serialize(built, model_name)

    monkeypatch.setattr(core, "run_mesh_build", observed)
    monkeypatch.setattr(core, "assembly_stl", kept)
    body = {**copy.deepcopy(HORN), "assembly": assembly(woofer())}
    request = ExportRequest.model_validate({"design": body, "designRevision": 4, "baseName": "front horn.cfg"})
    response = asyncio.run(api.export_assembly_stl(request))
    # The production assembly builder, in the killable export child's lane.
    assert lanes == [(_build_assembly_sync, "aux")]
    assert response.media_type == "application/sla"
    assert response.headers["Content-Disposition"] == 'attachment; filename="front_horn_assembly.stl"'
    assert response.headers["X-Design-Revision"] == "4"
    assert response.headers["X-Export-Warning"].startswith(ASSEMBLY_STL_NOTICE)

    [built] = seen
    source_tags = {int(tag) for tag in built["metadata"]["source_tags"].values()}
    mesh = parse_file_mesh(built["msh_text"])
    # The woofer's moving surface is in the mesh, and so in the file.
    assert source_tags and source_tags <= {int(tag) for tag in mesh.tags}
    _check_every_surface(built, response.body)


@needs_diaphragm_mesher
def test_sketched_diaphragm_patches_are_in_the_file() -> None:
    from test_assembly_diaphragms import sketched_design

    built = _build_assembly_sync(sketched_design().model_dump(mode="json"))
    patches = {source: int(tag) for source, tag in built["metadata"]["source_tags"].items()}
    assert any(source.endswith("/surround") for source in patches)
    mesh = parse_file_mesh(built["msh_text"])
    assert set(patches.values()) <= {int(tag) for tag in mesh.tags}
    _check_every_surface(built, assembly_stl(built).data)

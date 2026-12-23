"""Numerical and HTTP-sized checks for the binding v1 export contracts."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import struct

from hornlab_mesher.cad import CadInfo
import numpy as np
import pytest

from server.design.schema import DesignConfig
from server.exports import api
from server.exports.api import ExportRequest
from server.exports import core
from server.exports.core import (
    StepSolidResult,
    StlResult,
    _build_step_solid_sync,
    _build_step_sync,
    binary_stl,
    profile_csv,
    validate_export_segments,
)


def _design(**mesh: int) -> DesignConfig:
    return DesignConfig.model_validate(
        {
            "formula": "OSSE",
            "L": 120,
            "a": 45,
            "mesh": mesh,
        }
    )


def _post_asgi(path: str, payload: dict) -> tuple[int, bytes]:
    """POST JSON through the real ASGI app so FastAPI resolves query defaults."""

    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(api.router)
    target, _, query = path.partition("?")
    body = json.dumps(payload, default=str).encode()

    async def call() -> tuple[int, bytes]:
        messages: list[dict] = []
        delivered = False
        response_complete = asyncio.Event()

        async def receive() -> dict:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": body, "more_body": False}
            # End-of-body is not a client disconnect. Keep the client alive
            # while threaded exports run, as a real ASGI transport does.
            await response_complete.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            messages.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": target,
                "raw_path": target.encode(),
                "query_string": query.encode(),
                "root_path": "",
                "headers": [
                    (b"host", b"testserver"),
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
                "client": ("testclient", 123),
                "server": ("testserver", 80),
            },
            receive,
            send,
        )
        status = next(
            int(m["status"]) for m in messages if m["type"] == "http.response.start"
        )
        chunks = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )
        return status, chunks

    return asyncio.run(call())


def _request() -> ExportRequest:
    return ExportRequest.model_validate(
        {
            "design": _design().model_dump(mode="json"),
            "designRevision": 57,
            "baseName": "demo horn.cfg",
        }
    )


def test_export_sizing_ignores_the_design_segment_controls() -> None:
    """The retired multipliers: exports size themselves, so these do not move it."""

    from server.exports.core import _stl_grid_plan, _surface_grid_plan

    sparse = _design(length_segments=10, angular_segments=51, corner_segments=2)
    dense = _design(length_segments=100, angular_segments=200, corner_segments=20)
    assert _stl_grid_plan(sparse)[0] == _stl_grid_plan(dense)[0]
    assert _surface_grid_plan(sparse) == _surface_grid_plan(dense)


def test_segment_controls_are_still_validated_even_though_unused() -> None:
    validate_export_segments(_design(length_segments=10))
    with pytest.raises(ValueError, match="supported export range"):
        validate_export_segments(_design(length_segments=1.0e308))


def test_binary_stl_filters_to_horn_and_applies_mm_axis_transform() -> None:
    vertices = [
        0.001, 0.002, 0.003,
        0.004, 0.002, 0.003,
        0.001, 0.006, 0.003,
        0.001, 0.002, 0.008,
    ]
    data = binary_stl(vertices, [0, 1, 2, 0, 2, 3], [1, 2], "contract")
    assert len(data) == 84 + 50
    assert data[:8] == b"contract"
    assert struct.unpack_from("<I", data, 80)[0] == 1
    record = struct.unpack_from("<12fH", data, 84)
    assert record[-1] == 0
    assert record[:3] == pytest.approx((0.0, 0.0, 1.0))
    # Solver coordinates are (x, vertical, axial); this is v1's named
    # (x, axial, vertical) -> (x, -vertical, axial) compatibility transform.
    # That reflection reverses handedness, so the exporter must swap the last
    # two vertices to retain the solver mesh's +Z normal.
    assert record[3:6] == pytest.approx((1.0, -2.0, 3.0))
    assert record[6:9] == pytest.approx((1.0, -6.0, 3.0))
    assert record[9:12] == pytest.approx((4.0, -2.0, 3.0))


def _stl_through_build(monkeypatch, formula: str) -> bytes:
    from types import SimpleNamespace

    async def fake_mesh(_fn, _dump, _work_dir, *, lane):
        assert lane == "aux"
        return {
            "vertices": [0.001, 0.002, 0.003, 0.004, 0.002, 0.003, 0.001, 0.006, 0.003, 0.001, 0.002, 0.008],
            "indices": [0, 1, 2, 0, 2, 3, 1, 2, 3],
            "surfaceTags": [1, 2, 3],
            "warnings": [],
        }

    monkeypatch.setattr(core, "run_mesh_build", fake_mesh)
    design = SimpleNamespace(formula=formula, model_dump=lambda mode="json": {})
    return asyncio.run(core.build_stl(design, "disk")).data


@pytest.mark.parametrize(("formula", "facets"), [("SOURCE-DISK", 2), ("R-OSSE", 1)])
def test_stl_export_uses_mesher_printable_surface_tags(monkeypatch, formula, facets) -> None:
    import hornlab_mesher
    from hornlab_mesher import printable_surface_tags

    selected = []
    serialize = core.binary_stl

    def capture_tags(*args, keep_tags):
        selected.append(keep_tags)
        return serialize(*args, keep_tags=keep_tags)

    monkeypatch.setattr(core, "binary_stl", capture_tags)
    data = _stl_through_build(monkeypatch, formula)
    # The disk keeps its rigid and source triangles; a horn keeps tag 1 only.
    assert struct.unpack_from("<I", data, 80)[0] == facets
    assert len(data) == 84 + facets * 50
    assert selected == [printable_surface_tags({"formula": formula})]
    selected.clear()
    monkeypatch.setattr(hornlab_mesher, "printable_surface_tags", lambda config: (3,))
    _stl_through_build(monkeypatch, formula)
    assert selected == [(3,)]


def test_a_real_horn_stl_is_one_consistently_oriented_surface(monkeypatch) -> None:
    """No holes, no overlaps, open only at the throat and the mouth, normals as meshed."""

    built = []
    export = core._export_child

    async def keep(*args):
        built.append(await export(*args))
        return built[-1]

    monkeypatch.setattr(core, "_export_child", keep)
    design = DesignConfig.model_validate(
        {"formula": "OSSE", "L": 60, "a": 45, "a0": 10, "r0": 12.7, "mesh": {"wall_thickness": 0}}
    )
    data = asyncio.run(core.build_stl(design)).data
    records = np.frombuffer(data, offset=84, dtype=np.dtype(
        [("n", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")]))
    assert len(records) == struct.unpack_from("<I", data, 80)[0]

    # Join the facets by equal corner coordinates, as a slicer does.
    points, corner = np.unique(records["v"].reshape(-1, 3), axis=0, return_inverse=True)
    facets = corner.reshape(-1, 3)
    corners = points[facets].astype(float)
    normals = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    assert np.all(np.linalg.norm(normals, axis=1) > 0)
    assert np.all(np.einsum("ij,ij->i", normals, records["n"]) > 0)

    edges = Counter((int(a), int(b)) for facet in facets for a, b in zip(facet, np.roll(facet, -1)))
    assert set(edges.values()) == {1}, "two facets run along an edge in the same direction"
    rim = {a: b for a, b in edges if (b, a) not in edges}
    loops = []
    while rim:
        start, following = rim.popitem()
        loop = [start]
        while following != start:
            loop.append(following)
            following = rim.pop(following)
        loops.append(points[loop])
    radii = sorted(float(np.hypot(loop[:, 0], loop[:, 1]).mean()) for loop in loops)
    assert len(radii) == 2
    assert radii[0] == pytest.approx(12.7, abs=0.01)
    assert radii[1] == pytest.approx(float(np.hypot(points[:, 0], points[:, 1]).max()), abs=0.01)
    for loop in loops:
        assert np.ptp(loop[:, 2]) == pytest.approx(0, abs=1e-3)

    # Consistent orientation can still be consistently inside out: every facet
    # keeps the side its solver triangle faces, seen through the export's (x, -y, z).
    [mesh] = built
    vertices = np.asarray(mesh["vertices"], dtype=float).reshape(-1, 3)
    triangles = np.asarray(mesh["indices"]).reshape(-1, 3)[np.asarray(mesh["surfaceTags"]) == 1]
    a, b, c = np.moveaxis(vertices[triangles], 1, 0)
    facing = np.cross(b - a, c - a) * (1, -1, 1)
    assert len(facing) == len(normals)
    assert np.all(np.einsum("ij,ij->i", facing, normals) > 0)


def test_profile_csv_axes_units_rows_and_closed_slices() -> None:
    points = np.asarray(
        [
            [[10, 20, 30], [40, 50, 60]],
            [[70, 80, 90], [100, 110, 120]],
        ],
        dtype=float,
    )
    profiles = profile_csv(points, "profiles")
    assert profiles.startswith("# x_cm;y_cm;z_cm\r\n1.000000;2.000000;3.000000\r\n")
    assert "\r\n\r\n" in profiles
    slices = profile_csv(points, "slices")
    rows = slices.split("\r\n")
    assert rows[1] == "1.000000;2.000000;3.000000"
    assert rows[3] == rows[1]


_STEP_STUB = "ISO-10303-21;\nADVANCED_FACE\nB_SPLINE_SURFACE\nEND-ISO-10303-21;\n"


def _surface_result(step_text: str = _STEP_STUB, warning: str | None = None):
    from server.exports.core import StepSurfaceResult

    return StepSurfaceResult(step_text=step_text, warning=warning)


def _step_result(step_text: str = _STEP_STUB) -> StepSolidResult:
    return StepSolidResult(
        step_text=step_text,
        cad_info=CadInfo(
            path=Path("waveguide.step"),
            body="solid",
            n_faces=12,
            volume_mm3=345.0,
            bounding_box_mm=((-1.0, -2.0, 0.0), (1.0, 2.0, 120.0)),
            throat_opened=True,
        ),
    )


def test_step_route_returns_geometry_filename_content_type_and_revision(monkeypatch) -> None:
    async def fake_build(_design):
        return _step_result()

    monkeypatch.setattr(api, "build_step_solid", fake_build)
    response = asyncio.run(api.export_step(_request(), body="solid"))
    assert response.body == _STEP_STUB.encode()
    assert response.media_type == "model/step"
    assert response.headers["x-design-revision"] == "57"
    assert response.headers["content-disposition"] == 'attachment; filename="demo_horn.step"'
    assert "ADVANCED_FACE" in response.body.decode()


def test_solid_step_builder_captures_mesher_cad_info() -> None:
    result = _build_step_solid_sync(_design().model_dump(mode="json"))

    assert isinstance(result, StepSolidResult)
    assert result.step_text.startswith("ISO-10303-21;")
    assert result.cad_info.body in ("solid", "surface")
    assert result.cad_info.n_faces > 0
    assert result.cad_info.bounding_box_mm[0] != result.cad_info.bounding_box_mm[1]
    assert result.cad_info.units == "mm"


_STEP_SOLID_STUB = (
    "ISO-10303-21;\n"
    "HEADER;\n"
    "FILE_DESCRIPTION((''),'');\n"
    "FILE_NAME('waveguide.step','',(''),(''),'','','');\n"
    "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));\n"
    "ENDSEC;\n"
    "DATA;\n"
    "#1 = ADVANCED_FACE('',(#2),#3,.T.);\n"
    "#4 = B_SPLINE_SURFACE_WITH_KNOTS('',3,3,((#5)));\n"
    "ENDSEC;\n"
    "END-ISO-10303-21;\n"
)


def test_solid_step_puts_the_throat_at_the_origin_on_a_reduced_declared_domain(
    monkeypatch,
) -> None:
    """The solid STEP has its throat centre at the origin, as Send to CAD has.

    Intentional change (23 Nov 2026): the CAD geometry used to keep
    mesh.vertical_offset, so an 80 mm offset design put its throat 80 mm above
    the Fusion document origin and the return path had to undo it. Now both
    CAD outputs share the solve's frame, and a CAD program places the part.
    The CAD geometry (``cad_geometry``) still reopens a reduced domain: an
    ATH-imported design declaring ``Mesh.Quadrants = 1`` exports a full part.
    """

    import hornlab_mesher.cad as mesher_cad

    captured: list = []
    frames: list = []

    def fake_write(geometry, path, *, link_frame=False):
        captured.append(geometry)
        frames.append(link_frame)
        Path(path).write_text(_STEP_SOLID_STUB, encoding="utf-8")
        return path, _step_result().cad_info

    monkeypatch.setattr(mesher_cad, "write_step", fake_write)
    design = DesignConfig.model_validate(
        {
            "formula": "OSSE",
            "L": 120,
            "a": 45,
            "scale": 2,
            "mesh": {"quadrants": 1, "vertical_offset": 30},
        }
    )
    result = _build_step_solid_sync(design.model_dump(mode="json"))

    assert result.step_text.startswith("ISO-10303-21;")
    assert len(captured) == 1
    # A part is never a quarter of itself, whatever domain the solve declares.
    assert captured[0].closed
    # The design keeps its 60 mm (30 through Scale 2); the part does not.
    assert design.root.mesh.vertical_offset.value == 30
    assert captured[0].vertical_offset_mm == 0.0
    throat = np.asarray(captured[0].inner_points)[:, 0, :]
    np.testing.assert_allclose(throat.mean(axis=0), [0.0, 0.0, 0.0], atol=1e-9)
    # Written in the WGLink bundle's frame, so a throat off z = 0 (an ATH
    # slot) lands where the body Fusion lofts does.
    assert frames == [True]


def _header_positions(step_text: str) -> list[int]:
    header = step_text.partition("HEADER;")[2].partition("ENDSEC;")[0]
    return [
        header.find(keyword)
        for keyword in ("FILE_DESCRIPTION", "FILE_NAME", "FILE_SCHEMA")
    ]


def test_both_step_bodies_write_an_iso_10303_21_header() -> None:
    """OpenCASCADE 7.7+ writes file_name before file_description.

    Fusion tolerates it; CATIA reads the product structure and drops every
    shape, which looks like an empty tree rather than an import error. Both
    export bodies have to correct it, and a mesher pin bump must not undo it.
    """

    design = _design().model_dump(mode="json")

    for step_text in (
        _build_step_solid_sync(design).step_text,
        _build_step_sync(design).step_text,
    ):
        positions = _header_positions(step_text)
        assert all(position >= 0 for position in positions), step_text[:400]
        assert positions == sorted(positions), step_text[:400]


def test_the_surface_step_declares_the_ap214_is_schema() -> None:
    """Both ends of the CAD round trip have to claim the same schema.

    Left to itself OpenCASCADE 7.8 declares the 1998 AP214 *committee draft*
    while writing an ``APPLICATION_PROTOCOL_DEFINITION`` in the same file that
    says ``'international standard'``, so the header contradicts the data
    section and contradicts Fusion, which writes AP214 IS. The export sets the
    identifier explicitly instead of taking whatever the linked OCC defaults to.
    """

    step_text = _build_step_sync(_design().model_dump(mode="json")).step_text
    schema = step_text.partition("FILE_SCHEMA")[2].partition(";")[0]
    assert core.STEP_SCHEMA_IDENTIFIER in schema, schema
    # The committee-draft identifier differs only in its final field group, so
    # assert on the whole string rather than on "214" appearing somewhere.
    assert "10303 214 1 1 1 1" not in schema, schema
    # And the file it contradicted still says the same thing it always did, so
    # the two now agree rather than having been made to agree by rewriting both.
    assert "APPLICATION_PROTOCOL_DEFINITION('international standard'" in step_text


def test_public_builders_return_their_result_objects() -> None:
    """The shape each public builder promises, including the one that changed.

    ``build_step`` returned a bare ``str`` before the surface export had a
    warning to carry. Nothing outside this repository imports it, and the route
    is its only caller, but it is in ``core.__all__`` -- so the contract is
    written down here rather than left to be rediscovered from a traceback.
    """

    from server.exports.core import StepSolidResult, StepSurfaceResult, StlResult

    assert {"step_text", "warning"} <= set(StepSurfaceResult.__dataclass_fields__)
    assert {"step_text", "cad_info", "warning"} <= set(
        StepSolidResult.__dataclass_fields__
    )
    assert {"data", "warning"} <= set(StlResult.__dataclass_fields__)
    # Every one of them defaults to no warning, so a builder that has nothing to
    # report stays silent without having to say so.
    for kind in (StepSurfaceResult, StepSolidResult, StlResult):
        assert kind.__dataclass_fields__["warning"].default is None


def test_core_all_contains_public_builders() -> None:
    assert {
        "build_profiles",
        "build_step",
        "build_step_solid",
        "build_stl",
    } <= set(core.__all__)


def test_step_route_body_selects_the_solid_or_the_inner_surface(monkeypatch) -> None:
    called: list[str] = []

    async def fake_solid(_design, **_callbacks):
        called.append("solid")
        return _step_result()

    async def fake_surface(_design, **_callbacks):
        called.append("surface")
        return _surface_result()

    monkeypatch.setattr(api, "build_step_solid", fake_solid)
    monkeypatch.setattr(api, "build_step", fake_surface)
    asyncio.run(api.export_step(_request(), body="solid"))
    asyncio.run(api.export_step(_request(), body="surface"))
    assert called == ["solid", "surface"]


# --- a sizing compromise has to leave the server ---------------------------
#
# The planner has always been able to ship a grid that missed its target or was
# never measured against one. Until this was plumbed the note it wrote went to
# the log and nowhere else, so the STEP routes served a compromised file that
# looked exactly like a clean one.


_SIZING_WARNING = "This geometry did not reach its 0.1 mm target before the refinement budget ran out."


def test_the_surface_step_route_carries_a_sizing_warning_to_the_client(monkeypatch) -> None:
    async def fake_surface(_design, **_callbacks):
        return _surface_result(warning=_SIZING_WARNING)

    monkeypatch.setattr(api, "build_step", fake_surface)
    response = asyncio.run(api.export_step(_request(), body="surface"))
    assert response.headers["X-Export-Warning"] == _SIZING_WARNING


def test_the_surface_step_route_stays_quiet_when_nothing_was_compromised(monkeypatch) -> None:
    async def fake_surface(_design, **_callbacks):
        return _surface_result()

    monkeypatch.setattr(api, "build_step", fake_surface)
    response = asyncio.run(api.export_step(_request(), body="surface"))
    assert "X-Export-Warning" not in response.headers


def test_the_solid_step_route_carries_its_own_sizing_warning(monkeypatch) -> None:
    """The solid sizes itself too, and falls back when it cannot measure."""

    async def fake_solid(_design, **_callbacks):
        return replace(_step_result(), warning=_SIZING_WARNING)

    monkeypatch.setattr(api, "build_step_solid", fake_solid)
    response = asyncio.run(api.export_step(_request(), body="solid"))
    assert response.headers["X-Export-Warning"] == _SIZING_WARNING


def test_the_surface_builder_hands_on_the_plans_own_warning(monkeypatch) -> None:
    """Not a stub of the route: the builder reads the plan and passes it up."""

    from server.exports import core
    from server.exports.sizing import GridPlan

    monkeypatch.setattr(
        core,
        "_surface_grid_plan",
        lambda _design: GridPlan(64, 40, 0.5, 5_120, warning=_SIZING_WARNING),
    )
    result = core._build_step_sync(_design().model_dump(mode="json"))
    assert result.warning == _SIZING_WARNING
    assert result.step_text.startswith("ISO-10303-21;")


def test_step_route_defaults_to_the_solid_over_http(monkeypatch) -> None:
    """A request with no ?body= must reach the solid builder.

    Calling ``export_step`` directly leaves ``body`` as the unresolved Query
    default, which compares equal to nothing and quietly takes the surface
    branch -- so the default has to be checked through the ASGI app.
    """

    called: list[str] = []

    async def fake_solid(_design, **_callbacks):
        called.append("solid")
        return _step_result()

    async def fake_surface(_design, **_callbacks):
        called.append("surface")
        return _surface_result()

    monkeypatch.setattr(api, "build_step_solid", fake_solid)
    monkeypatch.setattr(api, "build_step", fake_surface)

    status, payload = _post_asgi("/api/export/step", _request().model_dump(by_alias=True))
    assert status == 200, payload
    assert called == ["solid"]

    status, payload = _post_asgi(
        "/api/export/step?body=surface", _request().model_dump(by_alias=True)
    )
    assert status == 200, payload
    assert called == ["solid", "surface"]


def test_stl_and_each_profile_route_echo_revision_and_contract_filenames(monkeypatch) -> None:
    async def fake_stl(_design, _name):
        return StlResult(data=b" " * 80 + struct.pack("<I", 0))

    def fake_profiles(_design, kind):
        return f"# {kind}\r\n"

    monkeypatch.setattr(api, "build_stl", fake_stl)
    monkeypatch.setattr(api, "build_profiles", fake_profiles)
    stl = asyncio.run(api.export_stl(_request()))
    assert stl.media_type == "application/sla"
    assert stl.headers["content-disposition"].endswith('"demo_horn.stl"')
    assert struct.unpack_from("<I", stl.body, 80)[0] == 0
    assert "x-export-warning" not in stl.headers
    for kind in ("profiles", "slices"):
        response = asyncio.run(api.export_profiles(_request(), kind))
        assert response.media_type == "text/csv"
        assert response.headers["x-design-revision"] == "57"
        assert response.headers["content-disposition"].endswith(f'"demo_horn_{kind}.csv"')


def test_an_oversized_stl_is_served_with_its_warning_not_refused(monkeypatch) -> None:
    """The backstop reports itself. A file the user asked for still arrives."""

    async def fake_stl(_design, _name):
        return StlResult(
            data=b" " * 80 + struct.pack("<I", 0),
            warning="coarsened to roughly 150,000 triangles",
        )

    monkeypatch.setattr(api, "build_stl", fake_stl)
    response = asyncio.run(api.export_stl(_request()))
    assert response.status_code == 200
    assert response.headers["x-export-warning"] == "coarsened to roughly 150,000 triangles"
    assert struct.unpack_from("<I", response.body, 80)[0] == 0


# --- a large export says how large it is, and is still served -------------
#
# A STEP file is about 97% CARTESIAN_POINT records, so its size is the grid the
# fidelity search chose. A design that needs a fine grid gets a big file. The
# note exists so that is not a surprise, and so a user about to send the same
# geometry back through the CAD link knows it is heading toward the 64 MiB
# refusal budget on CAD input. It is a note; nothing here may become a gate.


def _step_text_of(size_bytes: int) -> str:
    """A STEP-shaped body of an exact byte length, cheap to build."""

    stub = "ISO-10303-21;\nDATA;\n"
    tail = "\nENDSEC;\nEND-ISO-10303-21;\n"
    filler = "#1 = CARTESIAN_POINT('',(0.,0.,0.));"
    body = (filler * (1 + size_bytes // len(filler)))[
        : size_bytes - len(stub) - len(tail)
    ]
    text = stub + body + tail
    assert len(text.encode()) == size_bytes
    return text


def test_a_large_step_export_is_served_whole_with_a_size_note(monkeypatch) -> None:
    oversize = api.EXPORT_SIZE_NOTE_BYTES + 1024 * 1024

    async def fake_surface(_design, **_callbacks):
        return _surface_result(step_text=_step_text_of(oversize))

    monkeypatch.setattr(api, "build_step", fake_surface)
    response = asyncio.run(api.export_step(_request(), body="surface"))

    # Served whole. This is the rule the note must never turn into a gate:
    # an export is never refused for being large.
    assert response.status_code == 200
    assert len(response.body) == oversize
    note = response.headers["x-export-warning"]
    assert "17.0 MiB" in note, note
    assert "16.0 MiB" in note, note
    assert "64.0 MiB" in note, note
    assert "nothing was coarsened or refused for its size" in note


def test_an_export_at_the_size_threshold_says_nothing(monkeypatch) -> None:
    """The header means a compromise was made, so it must not fire routinely."""

    async def fake_surface(_design, **_callbacks):
        return _surface_result(step_text=_step_text_of(api.EXPORT_SIZE_NOTE_BYTES))

    monkeypatch.setattr(api, "build_step", fake_surface)
    response = asyncio.run(api.export_step(_request(), body="surface"))
    assert len(response.body) == api.EXPORT_SIZE_NOTE_BYTES
    assert "x-export-warning" not in response.headers


def test_a_size_note_joins_a_sizing_warning_rather_than_replacing_it(
    monkeypatch,
) -> None:
    """A compromised grid and a large file are two facts about one export."""

    async def fake_surface(_design, **_callbacks):
        return _surface_result(
            step_text=_step_text_of(api.EXPORT_SIZE_NOTE_BYTES + 1024 * 1024),
            warning=_SIZING_WARNING,
        )

    monkeypatch.setattr(api, "build_step", fake_surface)
    response = asyncio.run(api.export_step(_request(), body="surface"))
    note = response.headers["x-export-warning"]
    assert note.startswith(_SIZING_WARNING)
    assert "This export is 17.0 MiB" in note


def test_the_size_note_never_becomes_a_refusal_limit() -> None:
    """The threshold is a note; ``MAX_STEP_INPUT_BYTES`` is the only gate.

    They are also different things -- one bounds what this app will *read*, the
    other only decides when an export it *wrote* says how big it is -- so the
    note must sit well below it rather than shadow it.
    """

    from server.cadlink.limits import MAX_STEP_INPUT_BYTES

    assert MAX_STEP_INPUT_BYTES == 64 * 1024 * 1024
    assert api.EXPORT_SIZE_NOTE_BYTES == 16 * 1024 * 1024
    assert api.EXPORT_SIZE_NOTE_BYTES < MAX_STEP_INPUT_BYTES


def test_an_ordinary_sized_stl_and_profile_csv_carry_no_size_note(monkeypatch) -> None:
    """The note is uniform across the geometry routes and silent on small files."""

    async def fake_stl(_design, _name):
        return StlResult(data=b" " * 80 + struct.pack("<I", 0))

    def fake_profiles(_design, kind):
        return f"# {kind}\r\n"

    monkeypatch.setattr(api, "build_stl", fake_stl)
    monkeypatch.setattr(api, "build_profiles", fake_profiles)
    assert "x-export-warning" not in asyncio.run(api.export_stl(_request())).headers
    csv = asyncio.run(api.export_profiles(_request(), "profiles"))
    assert "x-export-warning" not in csv.headers
    assert csv.body == b"# profiles\r\n"


def test_a_warning_with_a_non_latin1_character_does_not_break_the_response(
    monkeypatch,
) -> None:
    async def fake_stl(_design, _name):
        return StlResult(data=b" " * 80 + struct.pack("<I", 0), warning="trimmed \u2014 see log")

    monkeypatch.setattr(api, "build_stl", fake_stl)
    response = asyncio.run(api.export_stl(_request()))
    assert response.status_code == 200
    assert "trimmed" in response.headers["x-export-warning"]

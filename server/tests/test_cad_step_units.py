"""A return's STEP may be written in inches; its manifest is always in millimetres."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from server.mesh.gmsh_worker import _run_in_gmsh_session
from server.mesh.tagged_msh import parse_tagged_msh
from server.solver.imported_channels import record_source_area_m2
from test_cadlink_domain_automatic import _bundle, _faces_near, _ingest

gmsh = pytest.importorskip("gmsh")

SIZE_MM = (60.0, 40.0, 100.0)
MM_UNIT = "( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) )"
INCH_UNIT = "( CONVERSION_BASED_UNIT('INCH',#900001) LENGTH_UNIT() NAMED_UNIT(#900002) )"
INCH_ENTITIES = f"""#900001 = LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(25.4),#900003);
#900002 = DIMENSIONAL_EXPONENTS(1.,0.,0.,0.,0.,0.,0.);
#900003 = {MM_UNIT};
ENDSEC;
END-ISO-10303-21;"""


def _box(path: Path, unit_mm: float) -> None:
    def write() -> None:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.clear()
        x, y, z = (length / unit_mm for length in SIZE_MM)
        gmsh.model.occ.addBox(-x / 2, -y / 2, 0.0, x, y, z)
        gmsh.model.occ.synchronize()
        gmsh.write(str(path))
        gmsh.clear()

    _run_in_gmsh_session(write)


def _inch_box(path: Path) -> None:
    _box(path, 25.4)
    text = path.read_text(encoding="ascii")
    assert text.count(MM_UNIT) == 1
    text = text.replace(MM_UNIT, INCH_UNIT)
    head, end = text.rsplit("ENDSEC;", 1)
    assert end.strip() == "END-ISO-10303-21;"
    path.write_text(head + INCH_ENTITIES + "\n", encoding="ascii")


@pytest.mark.parametrize(
    "geometry", [lambda path: _box(path, 1.0), _inch_box], ids=["millimetres", "inches"]
)
def test_the_solve_mesh_has_the_models_real_size_whatever_unit_its_step_uses(tmp_path: Path, geometry) -> None:
    bundle = _bundle(tmp_path, "box", geometry, _faces_near((0.0, 0.0, SIZE_MM[2])))
    record = _ingest(bundle, tmp_path / "data", symmetry_mode="full")

    # The solve mesh is in metres.
    points, _triangles, _tags, _names = parse_tagged_msh(
        Path(record["mesh_store_path"]).read_text(encoding="utf-8")
    )
    np.testing.assert_allclose(np.ptp(points, axis=0), np.asarray(SIZE_MM) / 1000.0, rtol=1e-6)
    (source_id,) = record["source_tags"]
    assert source_id == "throat"
    assert record_source_area_m2(record, source_id) == pytest.approx(60.0 * 40.0 * 1e-6, rel=1e-6)

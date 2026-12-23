"""The curvature size of an imported surface reaches every edge along it.

gmsh meshes edges first and fills each face from them. An edge between a flat
wall and a fillet that got the wall's size leaves the fillet a chamfer, and a
source rim that did not follow its horn's wall loses a tenth of the source.
"""

import math

import numpy as np
import pytest

from server.mesh import imported

gmsh = pytest.importorskip("gmsh")

DEVIATION_MM = 0.15
WALL_MM = 20.0


def fillet_size(radius):
    return 2.0 * math.sqrt(2.0 * DEVIATION_MM * radius)


@pytest.fixture
def model():
    gmsh.initialize(["wg", "-nopopup"], False)
    gmsh.option.setNumber("General.Terminal", 0)
    yield gmsh.model
    gmsh.finalize()


def mesh():
    fields = imported._sagitta_sizing_fields(
        gmsh, deviation_mm=DEVIATION_MM, size_min_mm=1.0, size_max_mm=WALL_MM)
    minimum = gmsh.model.mesh.field.add("Min")
    gmsh.model.mesh.field.setNumbers(minimum, "FieldsList", fields)
    gmsh.model.mesh.field.setAsBackgroundMesh(minimum)
    for option, value in {"MeshSizeExtendFromBoundary": 0, "MeshSizeMin": 1.0, "MeshSizeMax": WALL_MM,
                          "MeshSizeFromCurvature": 0, "Algorithm": 6}.items():
        gmsh.option.setNumber(f"Mesh.{option}", value)
    gmsh.model.mesh.generate(2)


def edge_size(curve):
    return gmsh.model.occ.getMass(1, curve) / len(gmsh.model.mesh.getElements(1, curve)[1][0])


@pytest.mark.parametrize("box,radius", [((180, 140, 130), 12), ((200, 160, 160), 8), ((200, 120, 100), 5)])
def test_a_fillets_long_edges_get_the_fillets_size(model, box, radius):
    solid = model.occ.addBox(0, 0, 0, *box)
    model.occ.synchronize()
    model.occ.fillet([solid], [curve for _dim, curve in model.getEntities(1)], [radius])
    model.occ.synchronize()
    mesh()
    straight = [curve for _dim, curve in model.getEntities(1) if model.getType(1, curve) == "Line"]
    assert len(straight) == 24
    assert max(map(edge_size, straight)) <= fillet_size(radius) * 1.05
    # The fillets are round: a flat triangle across one would be 0.29 radii off it.
    deviation = imported.measure_surface_deviation(gmsh)
    assert deviation["peak_mm"] < 0.08 * radius
    # The walls between them are still meshed at their own size.
    walls = [surface for _dim, surface in model.getEntities(2) if model.getType(2, surface) == "Plane"]
    longest = 0.0
    for surface in walls:
        nodes = np.asarray(model.mesh.getElements(2, surface)[2][0]).reshape(-1, 3)
        corners = np.array([[model.mesh.getNode(node)[0] for node in triangle] for triangle in nodes])
        longest = max(longest, np.linalg.norm(corners - np.roll(corners, 1, axis=1), axis=2).max())
    assert longest > 0.8 * WALL_MM


@pytest.mark.parametrize("arcs", [1, 4])
def test_an_unsewn_source_rim_follows_the_wall_around_it(model, arcs):
    """A disc in a cone's throat, each with its own edge there, split alike or not."""

    wall = model.occ.addCone(0, 0, 0, 0, 0, 60, 10, 30)
    model.occ.synchronize()
    sheets = [pair for pair in model.getEntities(2) if model.getType(*pair) == "Cone"]
    ends = [pair for pair in model.getEntities(2) if pair not in sheets]
    model.occ.remove([(3, wall)])
    model.occ.remove(ends, recursive=False)
    rim = [model.occ.addCircle(0, 0, 0, 10, angle1=2 * math.pi * k / arcs, angle2=2 * math.pi * (k + 1) / arcs)
           for k in range(arcs)]
    disc = model.occ.addPlaneSurface([model.occ.addCurveLoop(rim)])
    model.occ.synchronize()
    on_disc = {curve for _dim, curve in model.getBoundary([(2, disc)], oriented=False)}
    assert len(on_disc) == arcs
    # The two rims are separate edges in the same place.
    assert set(imported._unsewn_edges(gmsh)[sheets[0][1]]) == on_disc
    mesh()
    assert max(map(edge_size, on_disc)) <= fillet_size(10) * 1.2
    nodes = model.mesh.getElements(2, disc)[2][0]
    corners = np.array([model.mesh.getNode(node)[0] for node in nodes]).reshape(-1, 3, 3)
    area = np.linalg.norm(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1).sum() / 2
    assert area == pytest.approx(math.pi * 100, rel=0.03)


def test_a_loose_source_follows_a_rim_two_sewn_faces_share(model):
    """A solid with a conical hole through it: the hole's rim belongs to the cone and the back."""

    box = model.occ.addBox(-40, -40, 0, 80, 80, 60)
    model.occ.cut([(3, box)], [(3, model.occ.addCone(0, 0, 0, 0, 0, 60, 10, 30))])
    disc = model.occ.addDisk(0, 0, 0, 10, 10)
    model.occ.synchronize()
    (rim,) = (curve for _dim, curve in model.getBoundary([(2, disc)], oriented=False))
    beside = imported._unsewn_edges(gmsh)
    around = [surface for surface, edges in beside.items() if edges == [rim]]
    assert sorted(model.getType(2, surface) for surface in around) == ["Cone", "Plane"]
    (shared,) = beside[disc]
    assert len(model.getAdjacencies(1, shared)[0]) == 2
    mesh()
    # The same number of edges on both, so the two rims' corners coincide.
    assert edge_size(rim) == pytest.approx(edge_size(shared))
    assert edge_size(rim) <= fillet_size(10) * 1.2


def test_a_face_too_narrow_for_the_sample_grid_still_gets_its_size(model):
    """A half millimetre strip running askew over a cylinder."""

    tube = model.occ.addCylinder(0, 0, 0, 0, 0, 200, 10)
    slab = model.occ.addBox(-30, -0.25, -100, 60, 0.5, 300)
    model.occ.rotate([(3, slab)], 0, 0, 100, 1, 0, 0, 0.4)
    model.occ.intersect([(3, tube)], [(3, slab)])
    model.occ.synchronize()
    plain = {}
    from hornlab_mesher.tessellation import sagitta_background_view
    sagitta_background_view(gmsh, deviation_mm=DEVIATION_MM, size_min_mm=1.0, size_max_mm=WALL_MM, surface_views=plain)
    surfaces = {surface for _dim, surface in model.getEntities(2)}
    assert surfaces - set(plain), "the model no longer has a face the plain sampling misses"
    mesh()
    # Without its own size the strip is 0.33 mm off the cylinder.
    assert imported.measure_surface_deviation(gmsh)["peak_mm"] < 1.3 * DEVIATION_MM


def test_a_sewn_model_pairs_nothing_and_a_pole_is_no_edge(model):
    model.occ.addSphere(0, 0, 0, 20)
    model.occ.addSphere(40, 0, 0, 20)
    model.occ.addBox(100, 0, 0, 10, 10, 10)
    model.occ.synchronize()
    assert imported._unsewn_edges(gmsh) == {}
    mesh()

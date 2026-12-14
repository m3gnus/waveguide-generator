"""Export-owned geometry sizing, decoupled from the solver mesh.

An export is an artifact for CAD or a 3D printer, so how densely it samples the
analytic surface is a *fidelity* question. It used to be a solver question:
``mesh.throat_resolution`` / ``mesh.mouth_resolution`` sized the CAD point grid
and ``mesh.max_triangles`` -- a solve-time warning threshold -- became a hard
export refusal. Refining an acoustic mesh therefore made every STEP roughly
20x slower and 10x larger, and could make an STL impossible to export at all,
while the export's own segment controls moved the result by one grid row.

The sizing here reads none of those fields. Each planner measures how far the
analytic surface actually strays from what the artifact will contain and
refines until that is inside a fixed tolerance:

* ``measure_deviation`` samples the analytic surface at twice a candidate grid
  and measures each sample's *distance to the surface the artifact will
  contain* -- not to the interpolation evaluated at a matching index, which is
  a different place on the surface whenever sampling is non-uniform. It reports
  per direction and per fit, because the exports interpolate differently: STL
  facets are linear, and the solid STEP is a degree-3 fit. Geometries with
  corner arcs have no doubled angular lattice to compare against at all -- the
  builder samples an arc at the same angles whatever the count -- so those take
  ``_non_nested_deviation``, which searches for the cell rather than indexing
  it, and reports no cubic model.
* ``plan_grid`` chooses angular and axial segment counts directly, for the two
  exports that pin their own grid.
* ``plan_cad_resolution`` chooses the millimetre sampling target the solid
  STEP's builder refines against, because ``write_step_from_config`` reaches
  its grid only through that knob.

Measured on the seed R-OSSE against the pinned mesher (35a4426), the cubic
estimate tracks the deviation of the written STEP -- read back through OCC and
probed with gmsh's own closest-point -- to within a factor of 1.5, on the
conservative side.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import logging
import math
from typing import Any, Callable, Mapping

import numpy as np

from server.mesh.inner_grid import EXPORT_CORNER_SEGMENTS as EXPORT_CORNER_SEGMENTS

from server.preview.construction import retain_mesher_construction

logger = logging.getLogger(__name__)

# --- the tolerances, and the one ceiling ---------------------------------

#: Deviation the exported CAD surface may have from the analytic formula.
#: 20 um is an order of magnitude finer than the positional accuracy of any
#: process that consumes the file (CNC finishing ~50 um, SLA XY pixel ~35 um,
#: FDM ~100 um and up). The CAD master is deliberately tighter than the print
#: tolerance below: downstream operations refine against it, so it must not be
#: the accuracy floor. Not a UI knob -- an export has no grid controls.
STEP_SURFACE_TOLERANCE_MM = 0.020

#: Chord deviation the exported triangles may have from the analytic surface.
#: 0.1 mm is at or below every common layer height (FDM 0.1-0.3 mm, SLA
#: 0.025-0.1 mm) and well inside a 0.4 mm nozzle, so it is print resolution
#: rather than screen resolution. Densifying past it buys nothing a printer can
#: reproduce, which is the whole complaint this replaces.
STL_CHORD_TOLERANCE_MM = 0.10

#: Generous backstop on the exported triangle count. It is not a refusal: a
#: plan that would exceed it is trimmed back to it and the export says so.
#: The useful fidelity range for a waveguide tops out near 78,000 triangles,
#: so this sits well clear of it rather than cutting through the middle the way
#: the 50,000-triangle solve threshold did.
STL_TRIANGLE_CEILING = 150_000

_MIN_ANGULAR, _MAX_ANGULAR = 32, 720
_MIN_LENGTH, _MAX_LENGTH = 16, 480
_PROBE_ANGULAR, _PROBE_LENGTH = 96, 56

_MIN_CAD_RESOLUTION_MM, _MAX_CAD_RESOLUTION_MM = 1.0, 64.0
_PROBE_CAD_RESOLUTION_MM = 24.0
#: What the solid STEP samples at when no probe passed the tolerance test, and
#: the coarsest sampling a plan that was not fully verified may use. Finer than
#: the search's first probe, and coarse enough for the mesher to build a solid
#: in seconds; the search's own last probe is never used instead, because with
#: nothing passed it is usually the 1 mm floor, which takes minutes.
_FALLBACK_CAD_RESOLUTION_MM = 12.0

_GRID_ATTEMPTS = 6
_CAD_ATTEMPTS = 6

# Chord (linear) deviation falls as n^-2; a cubic fit falls far faster. The
# exponents only set the step size of the search, which re-measures after every
# move, so an imperfect one costs an extra probe rather than a wrong answer.
_LINEAR_EXPONENT = 2.0
_CUBIC_EXPONENT = 4.0

#: The cubic estimate models what a degree-3 fit does *locally*, so it stops
#: being conservative once the grid is too coarse for that fit to follow the
#: geometry globally. Measured against the written STEP on the seed R-OSSE
#: (pinned mesher 35a4426), read back through OCC and probed with gmsh's own
#: closest-point, the estimate over-reports true deviation while the chord is
#: at or under about 0.36 mm and under-reports past it:
#:
#:     chord 0.182 -> estimate/true 1.22   chord 0.528 -> 0.59
#:     chord 0.245 -> 1.39                 chord 0.691 -> 0.37
#:     chord 0.355 -> 1.13                 chord 0.901 -> 0.23
#:
#: A cubic acceptance therefore also requires the chord inside this bound. It
#: is a validity floor for the measurement, not a second fidelity target --
#: which is why it is stated in chord terms rather than as a tolerance anyone
#: would read as a promise. On this design it is what binds, and the export
#: lands three orders of magnitude inside its stated tolerance as a result.
_CUBIC_VALIDITY_CHORD_MM = 0.35

# Midpoint of a segment from four consecutive samples. The interior weights are
# the uniform cubic (Catmull-Rom) midpoint; the one-sided sets are the same
# cubic Lagrange polynomial evaluated half a step in from an end.
_CUBIC_INTERIOR = np.array([-1.0, 9.0, 9.0, -1.0]) / 16.0
_CUBIC_FIRST = np.array([0.3125, 0.9375, -0.3125, 0.0625])
_CUBIC_LAST = _CUBIC_FIRST[::-1]


@dataclass(frozen=True)
class SurfaceDeviation:
    """How far the analytic surface strays from each interpolation, in mm.

    ``cubic_modelled`` is false when the reading carries no cubic model at all.
    The cubic estimate is a *uniform* cubic through the samples, so it says
    nothing about a ring whose samples are unevenly spaced -- which is exactly
    what corner-arc insertion produces. The cubic fields then repeat the linear
    ones so nothing reads as better than measured, and every cubic consumer
    must fall back rather than accept on them.

    ``nested_cubic`` is the cubic reading from the nested 2x lattice alone,
    before the detuned aliasing cross-check is folded into the cubic fields.
    It is ``None`` when no nested lattice exists. Only the CAD planner reads
    it, and only once no probe has passed the full test.
    """

    angular_linear: float
    angular_cubic: float
    axial_linear: float
    axial_cubic: float
    cubic_modelled: bool = True
    nested_cubic: float | None = None

    def of(self, direction: str, fit: str) -> float:
        """Deviation in one direction, under one interpolation."""

        try:
            return {
                ("angular", "linear"): self.angular_linear,
                ("angular", "cubic"): self.angular_cubic,
                ("axial", "linear"): self.axial_linear,
                ("axial", "cubic"): self.axial_cubic,
            }[(direction, fit)]
        except KeyError:
            raise ValueError(f"unsupported export fit: {direction}/{fit}") from None

    def for_fit(self, angular: str, axial: str) -> float:
        """Deviation for one artifact's own pair of interpolations."""

        return max(self.of("angular", angular), self.of("axial", axial))

    @property
    def cubic_estimate_is_valid(self) -> bool:
        """Whether the grid is fine enough for the cubic estimate to be safe."""

        return self.cubic_modelled and (
            max(self.angular_linear, self.axial_linear) <= _CUBIC_VALIDITY_CHORD_MM
        )


@dataclass(frozen=True)
class GridPlan:
    """Segment counts an export pins, and what they were measured to buy."""

    angular: int
    length: int
    deviation_mm: float | None
    triangles: int
    warning: str | None = None


@dataclass(frozen=True)
class CadPlan:
    """Millimetre sampling target for the solid STEP's own grid refinement.

    A plan the tolerance search accepted has a ``deviation_mm`` and no
    ``warning``. Any other plan carries a ``warning``: the file is still
    written, but its deviation was not fully verified and the export says so
    rather than implying the tolerance was met. ``deviation_mm`` is then the
    nested reading at the chosen sampling when one exists, else ``None``.
    """

    resolution_mm: float
    deviation_mm: float | None
    warning: str | None = None
    #: The mesher's ``ResolvedGeometry`` for the probe this plan came from, so
    #: the writer reuses it instead of resolving the same config again. None
    #: when the plan's sampling was never probed (the fixed fallback, or a cap
    #: below the probe). Not part of the plan's value.
    resolved: Any = field(default=None, compare=False, repr=False)
    #: Why no probe passed the full test, for a plan with a ``warning``: one of
    #: ``CAD_FALLBACK_REASONS``. None for an accepted plan. A diagnostic only:
    #: it never changes the sampling, so it is not part of the plan's value.
    fallback_reason: str | None = field(default=None, compare=False)


#: Why ``plan_cad_resolution`` fell back, as ``CadPlan.fallback_reason``:
#:
#: * ``probe_exception`` -- resolving or building a probe raised;
#: * ``probe_unsampled`` -- a probe resolved to too few segments to measure;
#: * ``unmeasurable`` -- ``measure_deviation`` could make no comparison, with
#:   its own reason appended when it gives one:
#:   ``unmeasurable_axial_not_nested`` -- the angular lattice does not nest
#:   (corner arcs) and refining the length alone moves the coarse stations too
#:   (curvature-graded stations), ``unmeasurable_reference_not_finer`` -- the
#:   dense angular reference resolved no finer, ``unmeasurable_detuned_unresolved``
#:   -- the detuned lattice resolved to the nested one;
#: * ``non_nested_grid`` -- the grid does not nest (corner arcs), so the reading
#:   is a chord with no cubic model behind it;
#: * ``detuned_mismatch`` -- the nested reading met the target but the detuned
#:   cross-check did not (the unconfirmed plan);
#: * ``search_stalled`` -- the search could refine no further;
#: * ``budget_exhausted`` -- every attempt ran without a probe passing;
#: * ``nested_not_converging`` -- a finer probe's nested reading rose above the
#:   nested pass it was refining, so that pass bounds nothing.
CAD_FALLBACK_REASONS = (
    "probe_exception",
    "probe_unsampled",
    "unmeasurable",
    "unmeasurable_axial_not_nested",
    "unmeasurable_reference_not_finer",
    "unmeasurable_detuned_unresolved",
    "non_nested_grid",
    "detuned_mismatch",
    "search_stalled",
    "budget_exhausted",
    "nested_not_converging",
)


#: What ``plan_grid`` asks for a candidate grid: the deviation, and the counts
#: the builder resolved the request to. ``None`` means "not measurable here",
#: and the caller must fall back rather than believe a number.
Measurement = Callable[
    [Mapping[str, Any], int, int], "tuple[SurfaceDeviation, int, int] | None"
]


def estimated_triangles(angular: int, length: int) -> int:
    """Triangles a pinned grid yields: two per cell, plus a rim allowance.

    Measured against the pinned mesher on the seed R-OSSE, this is within 2%
    of the tag-1 count for every grid in the useful range.
    """

    return 2 * int(angular) * int(length)


def _point_grid(
    params: Mapping[str, Any], angular: int, length: int
) -> tuple[np.ndarray, int, int]:
    """Sample the analytic inner surface at a requested grid size.

    The builder snaps the request (angular counts go to a multiple of four,
    among other rules), so the *resolved* counts come back with the points and
    every caller works from those rather than from what it asked for.

    Export config resolution retains authored ATH construction in ``params``
    before this point; keep those transient keys in every candidate grid.
    """

    from hornlab_mesher.config_builder import build_point_grid

    grid = build_point_grid(
        {**params, "angularSegments": int(angular), "lengthSegments": int(length)}
    )
    n_phi = int(grid["grid_n_phi"])
    n_length = int(grid["grid_n_length"])
    points = np.asarray(grid["inner_points"], dtype=float)
    if points.size != n_phi * (n_length + 1) * 3:
        raise RuntimeError("HornLab inner point grid has an inconsistent size")
    return points.reshape(n_phi, n_length + 1, 3), n_phi, n_length


def _cubic_axial_midpoints(points: np.ndarray) -> np.ndarray:
    """Cubic estimate of every axial cell midpoint, one-sided at the ends.

    The ends are not clamped to the chord: an R-OSSE's curvature peaks at the
    mouth roll-back, so a linear end swamps the whole measurement -- it read
    0.090 mm where the written STEP was 0.0004 mm out.
    """

    columns = points.shape[1]
    if columns < 4:
        return 0.5 * (points[:, :-1] + points[:, 1:])
    out = np.empty((points.shape[0], columns - 1, 3), dtype=float)
    w = _CUBIC_INTERIOR
    out[:, 1:-1] = (
        w[0] * points[:, :-3]
        + w[1] * points[:, 1:-2]
        + w[2] * points[:, 2:-1]
        + w[3] * points[:, 3:]
    )
    out[:, 0] = sum(weight * points[:, i] for weight, i in zip(_CUBIC_FIRST, range(4)))
    out[:, -1] = sum(weight * points[:, i] for weight, i in zip(_CUBIC_LAST, range(-4, 0)))
    return out


def _angular_midpoints(grid: np.ndarray, fit: str) -> np.ndarray:
    """Where the written surface sits between two neighbouring profiles."""

    if fit == "linear":
        return 0.5 * (grid + np.roll(grid, -1, axis=0))
    if fit == "cubic":
        ring = [np.roll(grid, shift, axis=0) for shift in (1, 0, -1, -2)]
        return sum(w * r for w, r in zip(_CUBIC_INTERIOR, ring))
    raise ValueError(f"unsupported export fit: {fit}")


def _axial_midpoints(grid: np.ndarray, fit: str) -> np.ndarray:
    """Where the written surface sits between two neighbouring rings."""

    if fit == "linear":
        return 0.5 * (grid[:, :-1] + grid[:, 1:])
    if fit == "cubic":
        return _cubic_axial_midpoints(grid)
    raise ValueError(f"unsupported export fit: {fit}")


def _refined(coarse: np.ndarray, fit: str) -> np.ndarray:
    """Densify a grid to 2x the way the artifact interpolates between samples.

    The result is what the written surface looks like halfway between every
    pair of samples: the chord for ``linear``, a uniform cubic for ``cubic``.
    A cell's middle is the tensor product of the two -- the operator applied
    across the ring midpoints it already has. Averaging the four edge midpoints
    instead drops the curvature correction in one direction, which put the
    cell centres 250x further out than the edges around them and made a cubic
    fit look no better than the chord it replaces.
    """

    n_phi, columns, _ = coarse.shape
    angular_mid = _angular_midpoints(coarse, fit)
    axial_mid = _axial_midpoints(coarse, fit)
    out = np.empty((2 * n_phi, 2 * columns - 1, 3), dtype=float)
    out[::2, ::2] = coarse
    out[1::2, ::2] = angular_mid
    out[::2, 1::2] = axial_mid
    out[1::2, 1::2] = _angular_midpoints(axial_mid, fit)
    return out


def _triangle_distance(
    p: np.ndarray, a: np.ndarray, b: np.ndarray, c: np.ndarray
) -> np.ndarray:
    """Exact distance from each point to its own triangle, vectorised."""

    ab, ac, ap = b - a, c - a, p - a
    d1 = np.einsum("...i,...i->...", ab, ap)
    d2 = np.einsum("...i,...i->...", ac, ap)
    bp = p - b
    d3 = np.einsum("...i,...i->...", ab, bp)
    d4 = np.einsum("...i,...i->...", ac, bp)
    cp = p - c
    d5 = np.einsum("...i,...i->...", ab, cp)
    d6 = np.einsum("...i,...i->...", ac, cp)
    va = d3 * d6 - d5 * d4
    vb = d5 * d2 - d1 * d6
    vc = d1 * d4 - d3 * d2
    denominator = va + vb + vc
    with np.errstate(divide="ignore", invalid="ignore"):
        v = np.where(denominator != 0.0, vb / denominator, 0.0)
        w = np.where(denominator != 0.0, vc / denominator, 0.0)
        t_ab = np.where((d1 - d3) != 0.0, d1 / (d1 - d3), 0.0)
        t_ac = np.where((d2 - d6) != 0.0, d2 / (d2 - d6), 0.0)
        bc_denominator = (d4 - d3) + (d5 - d6)
        t_bc = np.where(bc_denominator != 0.0, (d4 - d3) / bc_denominator, 0.0)
    closest = a + v[..., None] * ab + w[..., None] * ac
    for mask, candidate in (
        (
            (va <= 0) & ((d4 - d3) >= 0) & ((d5 - d6) >= 0),
            b + np.clip(t_bc, 0.0, 1.0)[..., None] * (c - b),
        ),
        ((vb <= 0) & (d2 >= 0) & (d6 <= 0), a + np.clip(t_ac, 0.0, 1.0)[..., None] * ac),
        ((vc <= 0) & (d1 >= 0) & (d3 <= 0), a + np.clip(t_ab, 0.0, 1.0)[..., None] * ab),
        ((d6 >= 0) & (d5 <= d6), c),
        ((d3 >= 0) & (d4 <= d3), b),
        ((d1 <= 0) & (d2 <= 0), a),
    ):
        closest = np.where(mask[..., None], candidate, closest)
    return np.linalg.norm(p - closest, axis=-1)


def _distance_to_cells(
    reference: np.ndarray,
    surface: np.ndarray,
    row_index: np.ndarray,
    col_index: np.ndarray,
    offsets: tuple[tuple[int, int], ...],
) -> np.ndarray:
    """Distance from each sample to the nearest of a few nearby surface cells.

    Measuring distance to the *surface* rather than to the interpolation
    evaluated at a matching index is what makes this independent of how the
    builder distributes its samples. The index form over-reported a sharp OSSE
    sevenfold -- 0.356 mm against a written 0.052 mm -- because a non-uniform
    axial map puts the same index at a different place on the surface, while it
    tracked the seed R-OSSE to 3% and so looked sound on one design.
    """

    n_phi, columns, _ = surface.shape
    best: np.ndarray | None = None
    for row_offset, col_offset in offsets:
        rows = (row_index + row_offset) % n_phi
        cols = np.clip(col_index + col_offset, 0, columns - 2)
        next_rows = (rows + 1) % n_phi
        corner_00 = surface[rows[:, None], cols[None, :]]
        corner_10 = surface[next_rows[:, None], cols[None, :]]
        corner_11 = surface[next_rows[:, None], cols[None, :] + 1]
        corner_01 = surface[rows[:, None], cols[None, :] + 1]
        distance = np.minimum(
            _triangle_distance(reference, corner_00, corner_10, corner_11),
            _triangle_distance(reference, corner_00, corner_11, corner_01),
        )
        best = distance if best is None else np.minimum(best, distance)
    assert best is not None
    return best


_NEIGHBOURING_CELLS = ((-1, -1), (-1, 0), (0, -1), (0, 0))


def _distance_to_surface(reference: np.ndarray, surface: np.ndarray) -> np.ndarray:
    """Measure a separately sampled reference against a candidate surface.

    The proportional index is only a cell locator.  The distance itself is to
    the nearby triangles, so this remains valid when the builder's axial map is
    non-uniform and corresponding indices are not corresponding points.

    It is *not* valid when the two angular lattices are unrelated -- corner-arc
    insertion makes a ring's samples bunch where the proportional index says
    they are evenly spread, so the located cell can be a long way from the
    nearest one and the reading is an arbitrary over-report.  Use
    ``distance_to_facets`` there, which searches for the cell instead of
    assuming it.
    """

    surface_rows, surface_columns, _ = surface.shape
    reference_rows, reference_columns, _ = reference.shape
    rows = np.floor(
        np.arange(reference_rows) * surface_rows / reference_rows
    ).astype(int)
    columns = np.floor(
        np.arange(reference_columns)
        * (surface_columns - 1)
        / max(1, reference_columns - 1)
    ).astype(int)
    columns = np.minimum(columns, surface_columns - 2)
    return _distance_to_cells(
        reference, surface, rows, columns, _NEIGHBOURING_CELLS
    )


# --- correspondence-free measurement, for lattices that do not nest ---------


def nearest_ring_index(points: np.ndarray, ring: np.ndarray) -> np.ndarray:
    """Index of the closest sample of one closed ring, for each point."""

    offset = points[:, None, :] - ring[None, :, :]
    return np.einsum("nmi,nmi->nm", offset, offset).argmin(axis=1)


def quad_distance(
    points: np.ndarray,
    surface: np.ndarray,
    rows: np.ndarray,
    bands: np.ndarray,
) -> np.ndarray:
    """Exact distance from each point to named cells of a phi-periodic grid.

    ``rows`` and ``bands`` are both ``(len(points), candidates)``: each point
    carries its own shortlist of cells. A cell is the two triangles a facet
    export writes, and the same pair spans a ruled loft band, so this is the
    surface both artifacts actually contain between four grid samples.
    """

    n_phi = surface.shape[0]
    following = (rows + 1) % n_phi
    corner_00 = surface[rows, bands]
    corner_10 = surface[following, bands]
    corner_11 = surface[following, bands + 1]
    corner_01 = surface[rows, bands + 1]
    query = points[:, None, :]
    return np.minimum(
        _triangle_distance(query, corner_00, corner_10, corner_11),
        _triangle_distance(query, corner_00, corner_11, corner_01),
    )


def distance_to_facets(
    reference: np.ndarray,
    surface: np.ndarray,
    base_band: np.ndarray,
    *,
    band_halo: int = 1,
    row_halo: int = 2,
) -> np.ndarray:
    """Distance from a reference grid to a candidate surface, cell searched.

    ``base_band[c]`` says which axial band reference column ``c`` falls in,
    which the caller knows exactly because the builder's axial map *is* nested
    under doubling even where its angular map is not. Nothing is assumed about
    the angular direction: the cell is found by searching the ring for the
    nearest sample, so corner-arc insertion cannot mislocate it.

    Narrowing the shortlist can only drop cells that are further away, and the
    cells themselves are the exact geometry, so an imperfect search over-reports
    and never under-reports. That is the direction a fidelity measurement has to
    err in.
    """

    reference_rows, columns, _ = reference.shape
    n_phi, surface_columns, _ = surface.shape
    n_band = surface_columns - 1
    offsets = np.arange(-row_halo, row_halo + 1)
    out = np.empty((reference_rows, columns))
    for column in range(columns):
        base = int(base_band[column])
        bands = np.unique(
            np.clip(np.arange(-band_halo, band_halo + 1) + base, 0, n_band - 1)
        )
        points = reference[:, column]
        # Located once, on the band the column belongs to, and reused for its
        # neighbours: consecutive rings differ by one axial step, so the nearest
        # sample moves by less than the halo. Locating per band tripled the cost
        # of the search for readings that matched.
        near = nearest_ring_index(points, surface[:, base])
        candidate_rows = (near[:, None] + offsets[None, :]) % n_phi
        best = np.full(reference_rows, np.inf)
        for band in bands:
            best = np.minimum(
                best,
                quad_distance(
                    points,
                    surface,
                    candidate_rows,
                    np.full_like(candidate_rows, band),
                ).min(axis=1),
            )
        out[:, column] = best
    return out


def _cubic_weights(position: float, nodes: tuple[int, int, int, int]) -> np.ndarray:
    """Lagrange weights at one parameter position for four sample indices."""

    weights = np.ones(4, dtype=float)
    for index, node in enumerate(nodes):
        for other in nodes:
            if other != node:
                weights[index] *= (position - other) / (node - other)
    return weights


def _cubic_resample_axis(
    points: np.ndarray, target_count: int, *, axis: int, periodic: bool
) -> np.ndarray:
    """Evaluate the planner's cubic model at an independently sampled lattice."""

    source_count = points.shape[axis]
    positions = (
        np.arange(target_count, dtype=float) * source_count / target_count
        if periodic
        else np.linspace(0.0, source_count - 1, target_count)
    )
    samples = []
    for position in positions:
        base = int(math.floor(position))
        if periodic:
            nodes = (base - 1, base, base + 1, base + 2)
            indices = [node % source_count for node in nodes]
        elif base < 1:
            nodes = (0, 1, 2, 3)
            indices = list(nodes)
        elif base >= source_count - 2:
            nodes = tuple(range(source_count - 4, source_count))
            indices = list(nodes)
        else:
            nodes = (base - 1, base, base + 1, base + 2)
            indices = list(nodes)
        selected = np.take(points, indices, axis=axis)
        weights = _cubic_weights(position, nodes)
        shape = [1] * selected.ndim
        shape[axis] = 4
        samples.append(np.sum(selected * weights.reshape(shape), axis=axis))
    return np.stack(samples, axis=axis)


def _cubic_resample(coarse: np.ndarray, rows: int, columns: int) -> np.ndarray:
    angular = _cubic_resample_axis(coarse, rows, axis=0, periodic=True)
    return _cubic_resample_axis(angular, columns, axis=1, periodic=False)


#: Angular request offsets for the independent references the non-nested path
#: measures against. The first is roughly a doubling, the second is detuned so
#: the two samplings cannot share a phase with each other or with the candidate.
_NON_NESTED_REFERENCE_OFFSETS = (0, 5)


def axial_band_of_column(reference_columns: int, n_length: int) -> np.ndarray:
    """Which band of an ``n_length``-band grid each reference column sits in.

    Only meaningful for a reference sampled at a whole multiple of the
    candidate's own length count, which is what the callers here build: the
    builder's axial map *is* nested under refinement even for the geometries
    whose angular map is not.
    """

    factor = (reference_columns - 1) // n_length
    return np.clip(np.arange(reference_columns) // max(1, factor), 0, n_length - 1)


def _non_nested_deviation(
    params: Mapping[str, Any],
    angular: int,
    coarse: np.ndarray,
    n_phi: int,
    n_length: int,
    why: list[str] | None = None,
) -> tuple[SurfaceDeviation, int, int] | None:
    """Measure a candidate whose doubled angular lattice does not nest.

    Rounded-rectangle morphs and guiding curves insert corner-arc samples, so
    doubling the angular request never reproduces the coarse ring: requesting 96
    resolves to 108 and its nominal double resolves to 228, and even the request
    that *does* resolve to 216 rows samples different angles (17.73 mm apart at
    worst). Searching for a request whose lattice nests is therefore not just
    expensive, it has no answer, and the old code returned ``None`` here -- which
    shipped the unmeasured probe grid.

    Both directions are still measurable, just not the same way:

    * the axial map nests, so refining only the length gives exact axial
      midpoints at matching angular indices, and the reading for the axial
      direction is the same one the nested path takes;
    * the angular direction is measured against independently sampled dense
      references with ``distance_to_facets``, which searches for the cell rather
      than assuming an index correspondence.

    Everything the dense references see beyond the axial reading is attributed
    to the angular direction, because that is where it comes from: a cell's own
    interior deviates by the two directions together, and the axial half of it
    is already accounted for exactly.
    """

    axial, axial_phi, axial_length = _point_grid(params, angular, 2 * n_length)
    if (
        axial_phi != n_phi
        or axial_length != 2 * n_length
        or not np.allclose(axial[:, ::2], coarse, rtol=0.0, atol=1e-9)
    ):
        _note(why, "axial_not_nested")
        return None

    # Exact, and pure: same angular indices, analytic points halfway between
    # two rings, measured against the cells those rings span.
    rows = np.arange(n_phi)
    columns = np.minimum(np.arange(2 * n_length + 1) // 2, n_length - 1)
    axial_linear = float(
        _distance_to_cells(axial, coarse, rows, columns, ((0, 0),))[:, 1::2].max()
    )

    band = axial_band_of_column(2 * n_length + 1, n_length)
    angular_edge = 0.0
    face = 0.0
    for offset in _NON_NESTED_REFERENCE_OFFSETS:
        reference, reference_phi, reference_length = _point_grid(
            params, 2 * angular + offset, 2 * n_length
        )
        if reference_length != 2 * n_length or reference_phi <= n_phi:
            _note(why, "reference_not_finer")
            return None
        dense = distance_to_facets(reference, coarse, band)
        # Same split as the nested path: samples on a ring station speak for the
        # ring direction, and samples between two stations sit inside a cell and
        # belong to both directions at once.
        angular_edge = max(angular_edge, float(dense[:, ::2].max()))
        face = max(face, float(dense[:, 1::2].max()))
    angular_linear = max(angular_edge, face)
    axial_linear = max(axial_linear, face)
    return (
        SurfaceDeviation(
            angular_linear=angular_linear,
            angular_cubic=angular_linear,
            axial_linear=axial_linear,
            axial_cubic=axial_linear,
            cubic_modelled=False,
        ),
        n_phi,
        n_length,
    )


def _note(why: list[str] | None, reason: str) -> None:
    if why is not None:
        why.append(reason)


def measure_deviation(
    params: Mapping[str, Any], angular: int, length: int, why: list[str] | None = None
) -> tuple[SurfaceDeviation, int, int] | None:
    """Measure how far the analytic surface strays from what will be written.

    The reference is the same builder sampled at exactly twice the resolved
    grid, so every odd sample is a point of the analytic surface lying inside a
    cell of the grid the artifact pins. Each is then measured against the
    surface that cell will actually contain -- the chord for a facet, a uniform
    cubic for a fitted patch -- which makes this a direct reading of deviation
    rather than a curvature heuristic, and it needs no extra dependency.

    Geometries with corner arcs have no nested doubling at all, and take
    ``_non_nested_deviation`` instead: a chord reading, no cubic model.

    Returns ``None`` only when neither comparison can be made -- so callers fall
    back to a fixed conservative size instead of trusting a bad number. When it
    does, it appends why to ``why`` if given: ``axial_not_nested`` or
    ``reference_not_finer`` (the non-nested path), or ``detuned_unresolved``.
    """

    coarse, n_phi, n_length = _point_grid(params, angular, length)
    fine, fine_phi, fine_length = _point_grid(params, 2 * n_phi, 2 * n_length)
    if (
        fine_phi != 2 * n_phi
        or fine_length != 2 * n_length
        or not np.allclose(fine[::2, ::2], coarse, rtol=0.0, atol=1e-9)
    ):
        return _non_nested_deviation(params, angular, coarse, n_phi, n_length, why)

    # A facet export contains the coarse cells themselves, so each analytic
    # sample is measured against the cell it falls inside. A fitted export
    # contains a smooth surface through the same points, approximated here by
    # its own 2x subdivision -- at that density every sample sits on a vertex,
    # so the four cells meeting there are the ones to measure against.
    rows = np.arange(fine.shape[0])
    cols = np.arange(fine.shape[1])
    linear = _distance_to_cells(
        fine, coarse, rows // 2, np.minimum(cols // 2, n_length - 1), ((0, 0),)
    )
    cubic = _distance_to_cells(
        fine, _refined(coarse, "cubic"), rows, cols, _NEIGHBOURING_CELLS
    )

    # A nested 2x lattice alone can alias an expression-capable surface.  For
    # example, cos(192*p) has exactly the same value at every point of a 96-ring
    # candidate and its 192-ring reference, despite changing between them.  A
    # slightly detuned lattice probes different phases.  This is a bounded
    # numerical check rather than a proof over arbitrary user expressions, but
    # accepting requires both independent samplings to agree.
    detuned, detuned_phi, detuned_length = _point_grid(
        params, 2 * n_phi + 4, 2 * n_length + 1
    )
    if detuned_phi == fine_phi and detuned_length == fine_length:
        _note(why, "detuned_unresolved")
        return None
    detuned_linear = float(_distance_to_surface(detuned, coarse).max())
    detuned_cubic = float(
        np.linalg.norm(
            detuned
            - _cubic_resample(coarse, detuned_phi, detuned_length + 1),
            axis=2,
        ).max()
    )
    # Samples on an angular edge speak for the ring direction and those on an
    # axial edge for the profile direction; a cell's own middle belongs to both,
    # and is where a two-triangle facet is furthest from the surface.
    face_linear = float(linear[1::2, 1::2].max())
    face_cubic = float(cubic[1::2, 1::2].max())
    angular_nested = max(float(cubic[1::2, ::2].max()), face_cubic)
    axial_nested = max(float(cubic[::2, 1::2].max()), face_cubic)
    deviation = SurfaceDeviation(
        angular_linear=max(float(linear[1::2, ::2].max()), face_linear, detuned_linear),
        angular_cubic=max(angular_nested, detuned_cubic),
        axial_linear=max(float(linear[::2, 1::2].max()), face_linear, detuned_linear),
        axial_cubic=max(axial_nested, detuned_cubic),
        nested_cubic=max(angular_nested, axial_nested),
    )
    return deviation, n_phi, n_length


def _scaled(count: int, factor: float, low: int, high: int) -> int:
    return int(min(high, max(low, round(count * factor))))


def _refined_count(count: int, ratio: float, exponent: float, low: int, high: int) -> int:
    """Next count for one direction, from that direction's own error ratio.

    A direction that needs refining always moves by at least one segment. The
    two used to share a single rounded factor, which let a search stall: a grid
    sitting 1% outside its tolerance scaled the axial count by 1.006, rounded
    back to itself, and then spent every remaining attempt refining the
    direction that was already inside.
    """

    factor = min(2.0, max(0.5, ratio ** (1.0 / exponent)))
    scaled = _scaled(count, factor, low, high)
    if ratio > 1.0 and scaled <= count:
        scaled = min(high, count + 1)
    elif ratio < 1.0 and scaled >= count:
        scaled = max(low, count - 1)
    return scaled


#: How many times a step may be enlarged before the builder resolves it to a
#: grid it has not already measured. Eight covers the widest snap seen here (a
#: request rounds up to a multiple of eight before corner arcs are added) with
#: room to spare, and each try costs one point-grid build, not a measurement.
_REQUEST_STEP_ATTEMPTS = 8


def _next_distinct_request(
    params: Mapping[str, Any],
    request: tuple[int, int],
    previous_request: tuple[int, int],
    previous_resolved: tuple[int, int],
) -> tuple[int, int]:
    """Push a request until each moving direction resolves somewhere new.

    Angular requests snap up to a multiple of eight and then gain a sample per
    corner arc, so 131, 133, 134 and 136 all name the same 148-row grid on the
    rounded-rectangle morph. A search that moves by one segment at a time spent
    four of its six probes re-measuring that grid -- while the length hunted
    either side of its own optimum, which made every probe look like a new grid
    -- and shipped the last reading it took, 0.102 mm, just outside its own
    0.10 mm target. Each direction is therefore checked on its own, and steps by
    a fraction of its count so the move stays proportional at any grid size.
    """

    angular, length = request
    direction = (
        (angular > previous_request[0]) - (angular < previous_request[0]),
        (length > previous_request[1]) - (length < previous_request[1]),
    )
    if direction == (0, 0):
        return request
    for _ in range(_REQUEST_STEP_ATTEMPTS):
        _, n_phi, n_length = _point_grid(params, angular, length)
        stuck = (
            direction[0] != 0 and n_phi == previous_resolved[0],
            direction[1] != 0 and n_length == previous_resolved[1],
        )
        if not any(stuck):
            break
        moved = angular, length
        if stuck[0]:
            angular = min(
                _MAX_ANGULAR,
                max(_MIN_ANGULAR, angular + direction[0] * max(1, angular // 24)),
            )
        if stuck[1]:
            length = min(
                _MAX_LENGTH,
                max(_MIN_LENGTH, length + direction[1] * max(1, length // 24)),
            )
        if (angular, length) == moved:
            break
    return angular, length


def plan_grid(
    params: Mapping[str, Any],
    *,
    angular: tuple[str, float],
    axial: tuple[str, float],
    triangle_ceiling: int | None = None,
    measure: Measurement = measure_deviation,
    max_attempts: int = _GRID_ATTEMPTS,
) -> GridPlan:
    """Choose the coarsest grid that meets each direction's own tolerance.

    ``angular`` and ``axial`` are each ``(fit, tolerance_mm)``: the fit names
    how the artifact interpolates between samples in that direction, so the
    measurement matches what will actually be written. Refinement is a measured
    loop, not a formula -- every probe reads the real deviation and scales each
    direction from its own share of it, so a design whose curvature a formula
    would misjudge costs an extra probe rather than fidelity.

    ``measure`` is the reading the search believes. It defaults to the analytic
    one above, which is right for an artifact whose surface *is* the sampled
    grid; the surface STEP passes its own, because a spline lofted through the
    same points is not the chord between them.

    ``max_attempts`` bounds the probes. The default suits a reading that falls
    about as fast as the step model expects; a measurement whose error decays
    more slowly needs more of them to arrive, and says so where it asks.

    The counts a plan carries are *requests*, not the grid the builder resolves
    them to, because every consumer hands them straight back to the builder.
    Reporting resolved counts made a corner-arc design ask for the count it had
    just measured, get another twelve rows inserted, and write a grid that no
    reading described. Wherever there is a reading ``triangles`` is still the
    *resolved* cell count, because that is the artifact's real size; on the
    unmeasured fallback below there is nothing resolved to report and it is the
    request's own estimate, as it always was.
    """

    angular_fit, angular_tolerance = angular
    axial_fit, axial_tolerance = axial
    wants_cubic = "cubic" in (angular_fit, axial_fit)
    exponent = _CUBIC_EXPONENT if wants_cubic else _LINEAR_EXPONENT
    angular_count, length_count = _PROBE_ANGULAR, _PROBE_LENGTH
    tolerance_for_report = min(angular_tolerance, axial_tolerance)
    best: GridPlan | None = None
    finest: GridPlan | None = None
    # Whether the finest plan's own reading was one the search would have been
    # willing to accept had it been inside the tolerance. A cubic estimate on a
    # grid too coarse to validate it is not, and the two say different things.
    finest_validated = True
    stalled = False
    for _ in range(max_attempts):
        measured = measure(params, angular_count, length_count)
        if measured is None:
            plan = GridPlan(
                angular_count,
                length_count,
                None,
                estimated_triangles(angular_count, length_count),
            )
            # A candidate that already met the tolerance is still a measured,
            # passing grid: losing the reading on a *finer* probe says nothing
            # about it, so that keeps its silence. Falling back with nothing
            # measured is the case the user cannot otherwise see.
            if best is not None:
                return _ceiling_trimmed(best, triangle_ceiling, tolerance_for_report)
            return _ceiling_trimmed(
                _with_warning(plan, _unmeasured_warning(tolerance_for_report)),
                triangle_ceiling,
                tolerance_for_report,
                meets_target=False,
            )
        deviation, resolved_angular, resolved_length = measured
        angular_ratio = deviation.of("angular", angular_fit) / angular_tolerance
        axial_ratio = deviation.of("axial", axial_fit) / axial_tolerance
        plan = GridPlan(
            angular_count,
            length_count,
            deviation.for_fit(angular_fit, axial_fit),
            estimated_triangles(resolved_angular, resolved_length),
        )
        trustworthy = deviation.cubic_estimate_is_valid or not wants_cubic
        if finest is None or plan.triangles > finest.triangles:
            finest = plan
            finest_validated = trustworthy
        if max(angular_ratio, axial_ratio) <= 1.0 and trustworthy:
            if best is None or plan.triangles < best.triangles:
                best = plan
            # Comfortably inside: one trim toward the requirement, keeping this
            # fit if the smaller grid turns out to miss it.
            if max(angular_ratio, axial_ratio) > 0.5:
                break
        elif best is not None:
            break
        if not trustworthy:
            # Too coarse to trust a cubic reading at all. Refine on the chord,
            # which is measured directly and is valid at every size.
            chord = _CUBIC_VALIDITY_CHORD_MM
            angular_ratio = max(angular_ratio, deviation.angular_linear / chord)
            axial_ratio = max(axial_ratio, deviation.axial_linear / chord)
            step_exponent = _LINEAR_EXPONENT
        else:
            step_exponent = exponent
        if max(angular_ratio, axial_ratio) > 1.0:
            # Something misses, so this is a refining step, not the trim toward
            # the requirement above. A direction that already meets its
            # tolerance holds: trimming it here made the length hunt between 49
            # and 50 segments -- 0.0993 mm and 0.1031 mm -- for four probes
            # while the ring direction, the one that actually missed, crept up
            # by a segment at a time and never arrived.
            angular_ratio = max(angular_ratio, 1.0)
            axial_ratio = max(axial_ratio, 1.0)
        next_angular = _refined_count(
            angular_count, angular_ratio, step_exponent, _MIN_ANGULAR, _MAX_ANGULAR
        )
        next_length = _refined_count(
            length_count, axial_ratio, step_exponent, _MIN_LENGTH, _MAX_LENGTH
        )
        next_angular, next_length = _next_distinct_request(
            params,
            (next_angular, next_length),
            (angular_count, length_count),
            (resolved_angular, resolved_length),
        )
        if (next_angular, next_length) == (angular_count, length_count):
            stalled = True
            break
        angular_count, length_count = next_angular, next_length
    # Nothing met the tolerance inside the attempt budget: ship the finest grid
    # tried, with the deviation it was measured at, rather than an unmeasured
    # guess. The ceiling below still applies.
    #
    # It also says so. Shipping a grid that missed its target used to be silent,
    # which made a compromise the export had measured invisible to the person
    # holding the file. An accepted grid returns first and still carries
    # nothing, so only a compromise is ever announced.
    if best is not None:
        return _ceiling_trimmed(best, triangle_ceiling, tolerance_for_report)
    if finest is not None and finest.deviation_mm is not None:
        # Three different things can land here and they are not the same claim:
        # a reading that exceeded the target, and a reading inside it that the
        # search would not accept because the model behind it was never
        # validated on a grid this coarse.
        warning = (
            _unmet_warning(finest.deviation_mm, tolerance_for_report, stalled)
            if finest_validated or finest.deviation_mm > tolerance_for_report
            else _unvalidated_warning(
                finest.deviation_mm, tolerance_for_report, stalled
            )
        )
        fallback = _with_warning(finest, warning)
    else:
        fallback = _with_warning(
            finest
            or GridPlan(
                angular_count,
                length_count,
                None,
                estimated_triangles(angular_count, length_count),
            ),
            _unmeasured_warning(tolerance_for_report),
        )
    return _ceiling_trimmed(
        fallback, triangle_ceiling, tolerance_for_report, meets_target=False
    )


def _unmeasured_warning(tolerance_mm: float) -> str:
    """What to say when nothing measurable came back for any candidate."""

    return (
        f"This geometry could not be measured against its {tolerance_mm:g} mm "
        "target here, so the export used its fallback grid and wrote the file "
        "anyway; its deviation is unverified rather than known to be met."
    )


def _unconfirmed_warning(resolution_mm: float, tolerance_mm: float) -> str:
    """What to say when only the nested reading met the target."""

    return (
        f"The STEP surface was sampled at {resolution_mm:.3g} mm, but its accuracy "
        f"against the {tolerance_mm:g} mm target could not be fully verified at "
        "that sampling. Check fine surface detail in your CAD program before "
        "machining or printing."
    )


def _unaccepted_cad_plan(
    tolerance_mm: float, nested: CadPlan | None, reason: str
) -> CadPlan:
    """The STEP sampling when no probe passed the full test.

    ``nested`` is the coarsest probe whose nested cubic reading met the target,
    if any. It is capped at the fixed fallback: the detuned check it failed is
    the guard against an expression surface aliasing the nested lattice, which
    reads exactly like the graded-station case, so an unconfirmed plan never
    samples coarser than a design with no reading at all. ``reason`` is why the
    search stopped (``CAD_FALLBACK_REASONS``); it is recorded, never acted on.
    """

    if reason not in CAD_FALLBACK_REASONS:
        # Recorded as given: a diagnostic must never fail an export. The
        # sizing tests keep every call site's reason in the list.
        logger.warning("CAD sampling fallback reason %r is not in CAD_FALLBACK_REASONS", reason)
    if nested is None:
        return CadPlan(
            _FALLBACK_CAD_RESOLUTION_MM,
            None,
            _unmeasured_warning(tolerance_mm),
            fallback_reason=reason,
        )
    resolution = min(nested.resolution_mm, _FALLBACK_CAD_RESOLUTION_MM)
    # A capped plan was not itself measured; only the coarser probe was.
    probed = resolution == nested.resolution_mm
    return CadPlan(
        resolution,
        nested.deviation_mm if probed else None,
        _unconfirmed_warning(resolution, tolerance_mm),
        resolved=nested.resolved if probed else None,
        fallback_reason=reason,
    )


def _search_end(stalled: bool) -> str:
    return (
        "the search could refine no further"
        if stalled
        else "the refinement budget ran out"
    )


def _unmet_warning(deviation_mm: float, tolerance_mm: float, stalled: bool) -> str:
    """What to say when every candidate was measured and none met the target."""

    return (
        f"This geometry did not reach its {tolerance_mm:g} mm target before "
        f"{_search_end(stalled)}; the export was written on the finest grid "
        f"tried, measured at {deviation_mm:.4g} mm, so fine detail is smoother "
        "than the target."
    )


def _unvalidated_warning(
    deviation_mm: float, tolerance_mm: float, stalled: bool
) -> str:
    """What to say when the number is inside the target but does not bound it.

    A cubic estimate on a grid too coarse to validate it reads low; that is why
    the search declines to accept such a grid in the first place. Reporting it
    as "did not reach the target" would be false -- the number is inside it --
    and reporting nothing would pass an unvalidated estimate off as a
    measurement. Neither claim is available, so the note makes the distinction.
    """

    return (
        f"This export could not confirm its {tolerance_mm:g} mm target before "
        f"{_search_end(stalled)}. The finest grid tried reads {deviation_mm:.4g}"
        " mm, but on a grid this coarse that reading is an estimate the export "
        "could not validate, so it is not a bound on the real deviation."
    )


def _with_warning(plan: GridPlan, warning: str) -> GridPlan:
    """Add a warning to a plan, keeping any it already carries."""

    if not plan.warning:
        return replace(plan, warning=warning)
    return replace(plan, warning=f"{plan.warning} {warning}")


def _ceiling_trimmed(
    plan: GridPlan,
    ceiling: int | None,
    tolerance_mm: float,
    *,
    meets_target: bool = True,
) -> GridPlan:
    """Trim a plan back to the backstop ceiling, and say so. Never refuse.

    ``meets_target`` is whether the plan being trimmed was measured to hold the
    tolerance. It only changes the wording, and it has to: the note used to say
    the untrimmed grid "needs about N triangles to hold" the target, which is a
    claim about a grid the search may have just reported as missing it. Two
    compromises are two facts, and the second must not contradict the first.

    The counts are requests and ``plan.triangles`` is what the builder resolved
    them to, so the trim scales the plan's *own* triangle count rather than
    recomputing one from the requests. On a corner-arc design the builder
    inserts rows the request does not name, and a backstop that could not see
    them would sit a few percent above its own ceiling.
    """

    if ceiling is None or plan.triangles <= ceiling:
        return plan
    # Whatever the plan already had to say still holds: a grid can both miss its
    # target and be too large for the ceiling, and reporting only the second
    # would hide the first.
    carried = plan.warning
    angular, length = plan.angular, plan.length
    per_cell = plan.triangles / max(1, plan.angular * plan.length)
    resolved = lambda a, ell: per_cell * a * ell  # noqa: E731 - one local rule
    # Rounding a single scale factor can land just over the ceiling, and a
    # backstop that overshoots its own number is not a backstop. Step down
    # until it does not, or until the floors stop it.
    for _ in range(_GRID_ATTEMPTS):
        factor = math.sqrt(ceiling / resolved(angular, length))
        angular = _scaled(angular, min(factor, 0.99), _MIN_ANGULAR, _MAX_ANGULAR)
        length = _scaled(length, min(factor, 0.99), _MIN_LENGTH, _MAX_LENGTH)
        if resolved(angular, length) <= ceiling:
            break
        if (angular, length) == (_MIN_ANGULAR, _MIN_LENGTH):
            break
    triangles = int(round(resolved(angular, length)))
    trimmed = (
        (
            f"This geometry needs about {plan.triangles:,} triangles to hold "
            f"{tolerance_mm:g} mm; the export was coarsened to roughly "
            f"{triangles:,} to stay inside its {ceiling:,}-triangle ceiling, "
            "so fine detail is smoother than the target."
        )
        if meets_target
        else (
            f"That grid would also have needed about {plan.triangles:,} "
            f"triangles, so it was coarsened further to roughly {triangles:,} "
            f"to stay inside this export's {ceiling:,}-triangle ceiling."
        )
    )
    return GridPlan(
        angular,
        length,
        None,
        triangles,
        warning=f"{carried} {trimmed}" if carried else trimmed,
    )


def plan_cad_resolution(
    config: Mapping[str, Any], *, tolerance_mm: float = STEP_SURFACE_TOLERANCE_MM
) -> CadPlan:
    """Choose the mm sampling target the CAD geometry's grid refinement uses.

    The mesher owns its own curvature-driven refinement and is reachable only
    through the millimetre resolutions, so this searches those rather than
    segment counts. Nothing here reads the design's solver resolutions: that
    coupling is the defect.

    Each probe resolves ``config`` at a candidate sampling, and the plan keeps
    the resolved geometry of the probe it came from (``CadPlan.resolved``). Pass
    the exact config the CAD writer will build (``cad_geometry``: full model,
    export corner arcs) so that geometry is the one written.
    """

    from hornlab_mesher.config_builder import build_geometry_params, resolve_geometry

    config = retain_mesher_construction(config)
    resolution = _PROBE_CAD_RESOLUTION_MM
    best: CadPlan | None = None
    nested: CadPlan | None = None
    stalled = False
    not_converging = False
    for _ in range(_CAD_ATTEMPTS):
        probe = _with_resolution(config, resolution)
        try:
            resolved = resolve_geometry(probe)
            params, _, _ = build_geometry_params(probe)
        except Exception:  # noqa: BLE001 - a probe must never fail the export
            logger.debug("CAD sampling probe at %.3g mm raised", resolution, exc_info=True)
            return _unaccepted_cad_plan(tolerance_mm, nested, "probe_exception")
        metadata = resolved.sampling_metadata
        angular = int(metadata.get("geometrySampleAngularSegments") or 0)
        length = int(metadata.get("geometrySampleLengthSegments") or 0)
        if angular < 4 or length < 2:
            return _unaccepted_cad_plan(tolerance_mm, nested, "probe_unsampled")
        why: list[str] = []
        measured = measure_deviation(params, angular, length, why)
        # No reading at all, or a reading with no cubic model behind it: the
        # solid STEP is a degree-3 fit, and the correspondence-free chord the
        # non-nested path returns says nothing about one. Fall back to the fixed
        # conservative sampling exactly as an absent reading always has, rather
        # than accept a grid on a number that does not describe this artifact.
        if measured is None:
            reason = f"unmeasurable_{why[-1]}" if why else "unmeasurable"
            return _unaccepted_cad_plan(tolerance_mm, nested, reason)
        if not measured[0].cubic_modelled:
            return _unaccepted_cad_plan(tolerance_mm, nested, "non_nested_grid")
        deviation, _, _ = measured
        value = deviation.for_fit("cubic", "cubic")
        chord = max(deviation.angular_linear, deviation.axial_linear)
        passes = value <= tolerance_mm and deviation.cubic_estimate_is_valid
        if (
            best is None
            and not passes
            and nested is not None
            and resolution < nested.resolution_mm
            and deviation.nested_cubic is not None
            and nested.deviation_mm is not None
            and deviation.nested_cubic > nested.deviation_mm
        ):
            # Refining raised the nested reading. A reading that converges only
            # falls as the grid refines, so the pass was a lucky sample, not a
            # bound: on a 1.2 m R-OSSE mouth it read 0.008 mm at 4.5 mm and
            # 0.014 mm at 2.9 mm. Trusting it wrote a 436 x 700 grid -- a 63 MB
            # Send to CAD bundle and a solid check of over two minutes -- where
            # the fixed fallback takes seconds. Nothing finer will be accepted
            # either (the detuned reading never passed), so stop here and take
            # the fallback a design with no usable reading gets. A finer probe
            # that passes outright is accepted on its own reading instead.
            nested = None
            not_converging = True
            break
        if passes:
            if best is None or resolution > best.resolution_mm:
                best = CadPlan(resolution, value, resolved=resolved)
            # Once a probe is accepted, a later unmeasurable one keeps the fixed
            # fallback it always took, never an unconfirmed reading.
            nested = None
            if value > 0.25 * tolerance_mm:
                break
        elif best is not None:
            break
        elif (
            deviation.nested_cubic is not None
            and deviation.nested_cubic <= tolerance_mm
            and deviation.cubic_estimate_is_valid
            and (nested is None or resolution > nested.resolution_mm)
        ):
            # The detuned cross-check can fail at every resolution while the
            # nested reading passes: on curvature-graded stations its samples
            # do not land where the uniform resample assumes, and the gap does
            # not shrink with refinement. An aliasing expression surface looks
            # the same, which is why the plan this feeds is capped. Kept only
            # for when nothing passes.
            nested = CadPlan(resolution, deviation.nested_cubic, resolved=resolved)
        if value <= 0.0 and chord <= 0.0:
            stalled = True
            break
        # Move on whichever binds. The two terms answer to this knob very
        # differently -- measured on the seed R-OSSE the chord is close to
        # linear in it while the cubic deviation goes as roughly its fourth
        # power -- so each gets its own exponent. Sharing one made the search
        # crawl and time out into the fallback.
        factors = []
        if value > 0.0:
            factors.append((tolerance_mm / value) ** (1.0 / _CUBIC_EXPONENT))
        if chord > 0.0:
            factors.append(_CUBIC_VALIDITY_CHORD_MM / chord)
        if not factors:
            stalled = True
            break
        factor = min(1.6, max(0.4, min(factors)))
        next_resolution = min(
            _MAX_CAD_RESOLUTION_MM, max(_MIN_CAD_RESOLUTION_MM, resolution * factor)
        )
        if math.isclose(next_resolution, resolution, rel_tol=1e-3):
            stalled = True
            break
        resolution = next_resolution
    if best is not None:
        return best
    # Nothing passed inside the attempt budget. The compromise is reported
    # rather than left to the log.
    if not_converging:
        reason = "nested_not_converging"
    elif nested is not None:
        reason = "detuned_mismatch"
    else:
        reason = "search_stalled" if stalled else "budget_exhausted"
    return _unaccepted_cad_plan(tolerance_mm, nested, reason)


def _with_resolution(config: Mapping[str, Any], resolution: float) -> dict[str, Any]:
    working = dict(config)
    mesh = dict(working.get("mesh") or {})
    mesh["throatResolution"] = float(resolution)
    mesh["mouthResolution"] = float(resolution)
    mesh["rearResolution"] = float(resolution)
    working["mesh"] = mesh
    return working


def facet_element_size_mm(
    params: Mapping[str, Any], angular: int, length: int
) -> float:
    """Element size at which a pinned grid meshes to two triangles per cell.

    With ``preserveGrid`` the CAD faces *are* the grid's cells, so any element
    size below the longest cell edge subdivides faces that already sit inside
    tolerance -- triangles that cost file size and buy no accuracy. Measured on
    the seed R-OSSE against the pinned mesher, the tag-1 count reaches its
    2*A*L floor exactly here and does not fall further above it.
    """

    grid, _, _ = _point_grid(params, angular, length)
    angular_chord = np.linalg.norm(np.roll(grid, -1, axis=0) - grid, axis=2).max()
    axial_chord = np.linalg.norm(grid[:, 1:] - grid[:, :-1], axis=2).max()
    return float(max(angular_chord, axial_chord))

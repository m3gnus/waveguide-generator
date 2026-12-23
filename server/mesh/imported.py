"""Authoritative imported-STEP mesh construction for CAD-return ingestion.

Imported physical tags are a separate namespace.  This module therefore uses
opaque mesher roles and an explicit tag map and never passes imported geometry
through the parametric surface-tag contract.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import logging
import math
import re
from pathlib import Path
import tempfile
import time
from typing import Any, NamedTuple

import numpy as np

from server.contracts.canonical import canonical_ascii_strict_json

from server.contracts.wglink_protocol import (
    MESH_DEFAULTS,
    SOURCE_ROLES,
    canonical_source_role as _protocol_source_role,
    source_physical_name,
)
from server.contracts.geometry import (
    CUT_PLANE_AXIS,
    FIRST_SOURCE_TAG as FIRST_SOURCE_TAG,
    SUPPORTED_CUT_PLANES as SUPPORTED_CUT_PLANES,
    SYMMETRY_PLANE_AXIS as REFLECTION_AXIS,
    SYMMETRY_PLANE_AXIS as DOMAIN_PLANE_AXIS,
    beat_supports_cut_planes,
    imported_symmetry_from_cut_planes,
)

from server.mesh.builder import (
    MAX_SOLVER_MESH_ARTIFACT_TRIANGLES,
    _dense_solver_memory_limit_stats,
    _enforce_artifact_triangle_ceiling,
    _enforce_dense_solver_memory_ceiling,
    _enforce_premesh_memory,
    _self_intersection_warnings,
)
from server.mesh.cache import SolverMeshArtifactCache
from server.mesh.gmsh22 import read_msh
from server.mesh.integrity import (
    mesh_element_quality_report,
    mesh_integrity_report,
    mesh_self_intersection_report,
)
from server.platform.temp_session import temporary_directory_root

logger = logging.getLogger(__name__)


def _unsewn_edges(gmsh: Any) -> dict[int, list[int]]:
    """For each surface, the edges of other surfaces that run along its own.

    A sewn model's faces share their edges. An unsewn face has edges of its
    own in the same place as its neighbours': a source disc in a horn's throat,
    for one, whether the horn's own faces share that rim or not. Two edges run
    along each other when points inside one lie on the other.
    """

    owners = {}
    for _dim, curve in gmsh.model.getEntities(1):
        surfaces = gmsh.model.getAdjacencies(1, curve)[0]
        if len(surfaces):
            owners[curve] = {int(surface) for surface in surfaces}
    if all(len(surfaces) > 1 for surfaces in owners.values()):
        return {}
    curves = np.array(list(owners))
    boxes = np.array([gmsh.model.getBoundingBox(1, curve) for curve in owners])
    # An edge shrunk to a point (a sphere's pole) has no curve to measure from.
    real = (boxes[:, 3:] - boxes[:, :3]).max(axis=1) > UNSEWN_EDGE_TOLERANCE_MM
    curves, boxes = curves[real], boxes[real]
    loose = np.array([len(owners[curve]) == 1 for curve in curves], dtype=bool)

    @lru_cache(maxsize=None)
    def inside(curve: int) -> list[float]:
        lower, upper = gmsh.model.getParametrizationBounds(1, curve)
        return gmsh.model.getValue(
            1, curve, (lower[0] + (upper[0] - lower[0]) * np.linspace(0.05, 0.95, 10)).tolist()).tolist()

    def lies_on(curve: int, other: int) -> bool:
        nearest = np.asarray(gmsh.model.getClosestPoint(1, other, inside(curve))[0])
        apart = np.linalg.norm((nearest - inside(curve)).reshape(-1, 3), axis=1)
        return int((apart <= UNSEWN_EDGE_TOLERANCE_MM).sum()) >= 2

    beside: dict[int, set[int]] = {}
    for index in np.flatnonzero(loose):
        curve = int(curves[index])
        apart = np.maximum(boxes[index, :3] - boxes[:, 3:], boxes[:, :3] - boxes[index, 3:]).max(axis=1)
        near = apart <= UNSEWN_EDGE_TOLERANCE_MM
        # Two loose edges meet once: at the earlier one.
        near[:index + 1] &= ~loose[:index + 1]
        for other in map(int, curves[near]):
            if owners[curve] & owners[other] or not (lies_on(curve, other) or lies_on(other, curve)):
                continue
            for surface in owners[curve]:
                beside.setdefault(surface, set()).add(other)
            for surface in owners[other]:
                beside.setdefault(surface, set()).add(curve)
    return {surface: sorted(edges) for surface, edges in beside.items()}


def _sagitta_sizing_fields(gmsh: Any, **kwargs: Any) -> list[int]:
    """One curvature size field per surface, for the ``Min`` field to join.

    Two surfaces of different curvature meet in an edge both of them size. In
    one shared view gmsh finds either one's value there, and which one depends
    on its version: a fillet whose long edges got the flat wall's size was
    meshed as a chamfer. As separate fields, each kept on its surface and the
    edges along it, an edge gets the finer of the two.
    """

    # Keep import-only intake paths free of the mesher package's heavy imports.
    from hornlab_mesher.tessellation import sagitta_background_view

    views: dict[int, int] = {}
    sagitta_background_view(gmsh, surface_views=views, **kwargs)
    if any(surface not in views for _dim, surface in gmsh.model.getEntities(2)):
        # A face so narrow that no whole cell of its sample grid fits inside it.
        covered: dict[int, int] = {}
        sagitta_background_view(gmsh, surface_views=covered, cover_trim_boundary=True, **kwargs)
        views = {**covered, **views}
    beside = _unsewn_edges(gmsh)
    fields = []
    for surface, view in views.items():
        field = gmsh.model.mesh.field.add("PostView")
        gmsh.model.mesh.field.setNumber(field, "ViewTag", view)
        fields.append(_restrict_sizing_field(gmsh, field, [surface], curves=beside.get(surface, ())))
    return fields


def measure_surface_deviation(gmsh: Any, **kwargs: Any) -> dict[str, Any]:
    from hornlab_mesher.tessellation import observe_surface_deviation

    return observe_surface_deviation(gmsh, **kwargs)


TAG_NAMESPACE = "wg-import-v1"
#: The symmetry rules this build meshes under, recorded on every record
#: (``symmetry["symmetry_rules"]``) and so in every CAD replay package: the
#: shared reduced-mesh check and per-plane degrade, the fast mirror check with
#: its one-sided small-feature check, solids cut as solids and anything else
#: as one shell, the face-by-face cut only as a checked last resort (stage 4c),
#: and (v5, step E) one mirror-matching tolerance for CAD models, 1 % of the
#: model's diagonal (``hornlab_mesher.symmetry.TOLERANCES["fitted"]``), so a
#: plane refused before may now be cut.
#: Records built before carry no rules or ``shared-check-per-plane-v1``..``v4``;
#: a replay of their packages is checked against the mesh it embeds
#: (``server/jobs/mesh_replay.py``), never rebuilt under those rules.
SYMMETRY_RULES = "shared-check-per-plane-v5"


def parse_source_physical_name(
    name: str, *, legacy_source_ids: bool = False,
) -> dict[str, Any] | None:
    """Read WG surface descriptors; wglink_protocol.source_physical_name writes sources.

    This WG-owned descriptor home also writes the rigid-wall name. Only the
    exact descriptor grammar is accepted, and legacy source roles are returned
    in their canonical spelling. Other names are left for caller-owned hints.

    Retained coupled-exterior names historically admitted source_id fields
    without the descriptor grammar, including empty and repeated fields. This
    explicit mode returns all such fields in order without validating the rest
    of the name; strict descriptor consumers retain their existing behavior.
    """
    if legacy_source_ids:
        return {"source_ids": tuple(
            part[len("source_id="):] for part in name.split("|")
            if part.startswith("source_id=")
        )}
    if name == f"{TAG_NAMESPACE}|rigid":
        return {"role": "RIGID"}
    match = re.fullmatch(
        rf"{re.escape(TAG_NAMESPACE)}\|tag=([1-9][0-9]*)\|source_id=([^|]+)"
        r"\|instance_id=([^|]+)\|role=([^|]+)",
        name,
    )
    if match is None:
        return None
    role = _protocol_source_role(match[4])
    if role not in SOURCE_ROLES:
        return None
    return {
        "tag": int(match[1]),
        "source_id": match[2],
        "instance_id": None if match[3] == "null" else match[3],
        "role": role,
    }


RIGID_TAG = 1
# Tag values match hornlab_mesher.tags; server/tests/test_geometry_contract.py
# checks that, so importing here does not load the mesher at startup.

AREA_REL_TOLERANCE = 0.01
PLANE_DISTANCE_MM = 0.05
NORMAL_ANGLE_DEG = 0.1
# Cut-plane vertices are snapped exactly onto the plane by ``postprocess_mesh``
# (``symmetry_snap_tolerance`` below), so the free-edge detector only needs a
# band wide enough to absorb float noise.
SYMMETRY_SNAP_TOLERANCE_MM = 1.0e-4
#: How close two unsewn faces' edges run to count as the same edge for sizing.
UNSEWN_EDGE_TOLERANCE_MM = 1.0e-2
# A linked return is recentred by where its throat came back, and only where a
# mirror plane through that throat is at least the model's own y midpoint. The
# band matches the auto-cutter's own mirror tolerance so a recentring can never
# be looser than the test it feeds; the absolute floor also says when a throat
# is already on y = 0.
VERTICAL_OFFSET_MIDPOINT_TOLERANCE_REL = 5.0e-4
VERTICAL_OFFSET_MIDPOINT_TOLERANCE_MM = 0.05
# Not the solver path's dial any more -- the sagitta field below supplies that
# sizing, and ``Mesh.MeshSizeFromCurvature`` is 0 for the solver mesh unless
# the measurement scaffold asks for this rule back. It survives as the shipped
# rule's value, which is what the sweep below measures against, and it is still
# the number the CAD *viewport* path works in: the viewport keeps meshing by
# segments-per-2pi (``IMPORTED_VIEWPORT_CURVATURE_SEGMENTS`` below), so on this
# branch the viewport and the solver mesh no longer spend curvature the same
# way. It used to mean: OCC's linear target size alone can leave tight fillets
# and curved imported baffles visibly faceted, so ask Gmsh for 24 elements
# around a full circle. The refinement limit under it is still live.
IMPORTED_CURVATURE_SEGMENTS = 24
IMPORTED_CURVATURE_REFINEMENT_LIMIT = 2.0
# Constant-sagitta sizing: every panel is allowed the same chord deviation from
# the true surface, in millimetres, via h = 2*sqrt(2*R*delta). This replaced
# ``Mesh.MeshSizeFromCurvature``, a segments-per-2pi rule (h ~= 2*pi*R/N) that
# spends element size in proportion to curvature radius, over-refining small
# fillets while under-refining large sweeps.
#
# MEASURED on a three-way box-horn return at rigid 30 / hf 4 / mf 15 / lf 30
# mm, every facet of every mesh projected onto the OCC face it was meshed from,
# by ``scripts/measure_imported_mesh_deviation.py`` -- which is committed, so
# these rows can be reproduced rather than believed. Both rules are meshed and
# measured through that one path.
#
#   rule              tris     peak     p95      rms
#   segments=12      5,671   1.5365   0.2975   0.1458
#   segments=16      6,989   1.2542   0.2312   0.1221
#   segments=24     10,252   0.9872   0.1451   0.0816   <- the shipped default
#   segments=32     13,177   0.8215   0.1087   0.0653
#   segments=48     17,510   0.6210   0.0760   0.0416
#   delta=0.10      13,748   0.4474   0.0819   0.0428
#   delta=0.15      10,086   0.7384   0.1226   0.0615   <- default
#   delta=0.20       8,334   0.9112   0.1547   0.0772
#   delta=0.25       7,442   1.2125   0.1917   0.0922
#   delta=0.30       6,783   1.2125   0.2233   0.1042
#   delta=0.40       6,005   1.5365   0.2805   0.1248
#   delta=0.50       5,505   1.5365   0.3437   0.1448
#
# The sagitta rule dominates the segments rule over the whole useful range, and
# the margin widens as the mesh refines. The cleanest single comparison is
# delta=0.15 against the shipped segments=24: at 1.6% FEWER triangles it is 25%
# better on peak, 16% on p95 and 25% on rms. Matching quality instead of cost,
# the triangle saving against segments=24 is 14% at equal p95, 21% at equal rms
# and 21% at equal peak -- a real win, and smaller than the 31-44% this branch
# once claimed, because that figure was quoted at an undisclosed loss of
# quality.
#
# The default is 0.15 mm, the point that is not worse than the rule it replaces
# on anything: against segments=24 it is 25% better on peak, 16% on p95 and 25%
# on rms while using 1.6% FEWER triangles. Bumping the cache key re-meshes every
# existing project, and a forced re-mesh is defensible when it hands everyone a
# better mesh; 0.20 would hand them a cheaper worse one, and anyone who wants
# that 19% triangle saving can turn the dial down. It is not 0.30, which this
# branch proposed before the two defects below were found and which sits inside
# the saturated region described next.
#
# It also buys BANDWIDTH, which is the part nobody expected. The wall frequency
# limit was predicted here to be "probably clamp-dominated and unchanged", and
# it is neither -- per source, on the reference return:
#
#   segments=24    lf 1525   mf 1846   hf 3620 Hz
#   delta=0.15     lf 1757   mf 2119   hf 5347 Hz     +48% on HF
#   delta=0.20     lf 1484   mf 1870   hf 3944 Hz
#   delta=0.30     lf 1665   mf 2002   hf 3116 Hz
#
# ``effective_max_valid_frequency_hz`` is consumed by the pipeline, unlike peak
# deviation, so this is the dial's most concrete benefit and the one that most
# nearly justifies the change on its own. Only the HF row responds cleanly;
# lf/mf bounce because their limits are set by the largest facet on a
# size-clamped source patch.
#
# CONFIRMED ON FIVE GEOMETRIES from the bundle store, not one -- the earlier
# rounds each rested on a single model. delta=0.15 against segments=24:
#
#   box-horn (10,252 tris)      -1.6% tris   peak -25%   p95 -16%   rms -25%
#   box-horn b (10,238)         -1.5% tris   peak -18%   p95 -18%   rms -26%
#   201x208x130 (7,160)        +11.4% tris   peak -73%   p95  -3%   rms -17%
#   49x44 rigid=4 (6,502)        dial inert, see below
#   27x27 (172)                +17.4% tris   peak -45%   p95 -37%   rms -32%
#
# The 201x208x130 model is the clearest case for the change: segments=24 leaves
# a 2.54 mm worst facet on it against a 15 mm rigid target, which the sagitta
# rule cuts to 0.69 mm. That is the failure mode the rule was designed for --
# segments-per-2pi under-refines large-radius sweeps -- and it is far worse in
# the wild than on the model this branch was developed against. On that model
# even delta=0.20 is strictly better than segments=24: FEWER triangles and 64%
# less peak.
#
# WHERE THE DIAL IS INERT. On a model whose rigid target is already fine, the
# sagitta request exceeds ``Mesh.MeshSizeMax`` everywhere and the user's own
# target sets the whole mesh: the 49x44 model at rigid 4 mm produces byte-
# identical output at 0.10, 0.15 and 0.20. That is correct -- an explicit size
# request should win -- but it means the dial's authority is model-dependent,
# and a UI must not promise a knob that does nothing on half the models.
#
# WHERE THE DIAL STOPS WORKING. Peak deviation saturates: 1.2125 mm at both
# delta=0.25 and 0.30, then 1.5365 mm at both 0.40 and 0.50 -- and 1.5365 is
# also, to every digit, the peak of segments=12. It is the same facet every
# time, on the same surface, with a longest edge of ~35.9 mm. Above roughly
# 0.35 mm both rules are asking for elements coarser than the user's rigid
# target, so ``Mesh.MeshSizeMax`` sets the peak and the deviation dial has no
# authority over the quantity it is named after. That is why the band stops at
# 0.35 rather than at 0.5: inside the band the label is honest.
#
# TWO DEFECTS, both found by measuring rather than by reading, and both fixed
# here. Every number this branch recorded before them is void, including the
# two grounds it was parked on:
#
# * The trim mask never ran. ``gmsh.model.isInside`` returns the NUMBER of
#   points inside, one integer, not a flag per point; read as an array it is
#   length 1, so the shape guard under it fell back to "all inside" on every
#   face it was ever given. See ``_parametric_trim_mask``.
# * The size field was not piecewise-constant. Each cell corner was quantised
#   separately and gmsh interpolated between the three, so the field varied
#   continuously across a cell -- the exact behaviour the ladder exists to
#   prevent. A cell now takes the finest of its corners and carries one level.
#   Taking the finest is a choice, not a recovery: the comment said one value
#   per cell without saying which, and the finest is the reading that cannot
#   silently coarsen a corner that asked for detail.
#
# The mask alone, isolated at delta=0.2, is worth 14-20% on all three metrics:
# 7,542 tris / peak 1.0787 / p95 0.1799 / rms 0.0963 with it reverted, against
# 8,334 / 0.9112 / 0.1547 / 0.0772 with it -- for 10.5% MORE triangles, which
# looks backwards until you know how a ``PostView`` resolves overlap.
#
# It does not take the minimum. Where two ``ST`` cells cover the same point,
# ``gmsh.view.probe`` returns the LAST one added, whatever its value: two cells
# on one footprint carrying 30 and 2 probe as 2.0 in that order and 30.0 when
# the order is reversed (gmsh 4.15.2). The view is built by iterating
# ``getEntities(2)``, so before the mask a coarse OUT-OF-TRIM cell from a
# later-iterated surface silently overrode the correct fine sizing of an
# earlier one -- and which surface won was decided by OCC entity order, a
# property of how the CAD system happened to emit the STEP, not of the
# geometry. That is the real shape of the bug. It was not merely sampling
# outside the trim; it was coarsening real geometry by an arbitrary rule.
#
# So the extra triangles are the cost of no longer being wrongly coarsened, and
# the fidelity gain is the same fact seen from the other side: the overridden
# regions were where deviation was worst. Uncovered points are safe either way
# -- probing returns no value at all rather than zero, so a hole falls through
# to the other fields and to ``Mesh.MeshSizeMax``.
#
# A residual, for whoever ships this: masking removes nearly all overlap, but
# adjacent faces can still overlap slightly at a shared edge, and there the
# same order-dependence applies in miniature. The order-independent form is to
# give each surface its OWN ``PostView`` field and let the ``Min`` field
# resolve them, which is the semantics this wanted in the first place. Not done
# here: it is a design change, and it should be measured, not assumed.
#
# What that changes: peak deviation is now MONOTONIC in the dial. The parking
# decision's first and strongest ground was that it was not (1.109 mm at 0.2,
# 1.047 at 0.3) and that the dial therefore did not govern its own quantity.
# That was an artifact of these two defects plus the saturation above, not a
# property of constant-sagitta sizing.
#
# CLOSED, so it is not attempted again: raising the parameter-grid resolution
# was recorded here as the cheapest and highest-leverage thing to try next, on
# the theory that the sampling grid was missing curvature peaks between
# samples. Measured at 12 / 24 / 48 / 96 samples, it is not. 12 is genuinely
# too coarse (peak 1.100 at delta=0.2 against 0.911 at 24), 24 to 48 is flat --
# identical peak at both deltas, ~1% fewer triangles for 32% more build time --
# and 96 is WORSE (peak 1.018 at delta=0.2) for triple the build time. 24 is
# already at the knee.
#
# EVERY BLOCKER THAT ONCE STOOD HERE IS CLOSED. Kept as a list because each one
# resolved differently, and two resolved opposite to the prediction written
# beside them:
#
# * The mesh cache key. ``IMPORT_MESH_PIPELINE_CONTRACT`` deliberately stays at
#   "wg-import-solve-v5" -- see the reasoning at its definition. A bump would
#   re-mesh every existing CAD project on its next ingest and move acoustics
#   nobody asked to have moved; the maintainer chose to leave them alone (2026-08-27).
#   The mix stays visible because ``occ_tessellation`` below records which rule
#   built each mesh.
# * ``docs/reference/openapi.v1.json`` is regenerated and carries
#   ``surfaceDeviationMm``. Regenerating it AFTER merging main mattered: the
#   textual merge of a generated file had left the document advertising both
#   dials at once.
# * The wall frequency limit per delta is measured, and the prediction that it
#   was "probably clamp-dominated and unchanged" was wrong in the useful
#   direction: lf 1525 -> 1757, mf 1846 -> 2119, hf 3620 -> 5347 Hz. Unlike
#   peak deviation, ``effective_max_valid_frequency_hz`` is consumed by the
#   pipeline, so this is the dial's largest real effect.
# * ``sizing_rule`` in ``build_imported_mesh`` remains measurement scaffolding
#   and does not reach the API. ``post_ingest`` builds ``prep_options`` as a
#   literal allowlist for exactly this reason.
#
# TWO RESULTS WORTH KEEPING whichever rule eventually wins:
#
# * Sampling a size field from a throwaway coarse mesh makes meshing decisions
#   depend on sub-micron coordinate noise, because gmsh lays that mesh out in
#   world space: the same body meshed before and after recentring came out with
#   different triangle counts (188 vs 184, then 186 vs 194). That is why the
#   surviving field is sampled on an intrinsic parameter grid and quantised.
# * Nothing in this pipeline measured the geometric fidelity of a solver mesh
#   until ``measure_surface_deviation`` below. A sizing rule was asked for a
#   deviation and never once asked what it delivered, which is how a table
#   describing a discarded variant survived two commits unchallenged.
IMPORTED_SURFACE_DEVIATION_MM = MESH_DEFAULTS["surface_deviation_mm"]
IMPORTED_SURFACE_DEVIATION_MIN_MM = 0.1
IMPORTED_SURFACE_DEVIATION_MAX_MM = 0.35
# The CAD viewport is a presentation artifact, not an acoustic discretisation.
# Its sizing is therefore scale/curvature driven and explicitly capped for the
# browser instead of inheriting source-frequency or rigid-wall solve targets.
IMPORTED_VIEWPORT_CURVATURE_SEGMENTS = 48
IMPORTED_VIEWPORT_SCALE_DIVISOR = 40.0
IMPORTED_VIEWPORT_MIN_SIZE_MM = 1.0
IMPORTED_VIEWPORT_MAX_SIZE_MM = 25.0
IMPORTED_VIEWPORT_MIN_REFINEMENT = 4.0
IMPORTED_VIEWPORT_MAX_TRIANGLES = 350_000
IMPORTED_VIEWPORT_MAX_ATTEMPTS = 3
IMPORTED_VIEWPORT_COARSENING_FACTOR = 1.5


def _keep_identity_neutral(
    report: dict[str, Any], seen: set[tuple[tuple[str, ...], str]],
    healing: tuple[str, ...], planes: Iterable[str],
) -> None:
    """Keep the record's symmetry report independent of the verdict store.

    The mesher's per-plane check counts are diagnostics, and a plane whose
    verdict came from the store reads as tested: only a plane this build
    already used is reported as reused. Records the planes now used.
    """
    report.pop("mirror_check_points", None)
    reused = [plane for plane in report.get("reused_verdict_planes") or ()
              if (healing, plane) in seen]
    if reused:
        report["reused_verdict_planes"] = reused
    else:
        report.pop("reused_verdict_planes", None)
    seen.update((healing, plane) for plane in planes)


def symmetry_verdict_healing_key(healing_options: Iterable[str]) -> str:
    """The JSON key of a healing-option tuple in ``symmetry_verdict_cache``."""
    return json.dumps([str(option) for option in healing_options])


def symmetry_verdict_healing(key: str) -> tuple[str, ...]:
    """The healing-option tuple a ``symmetry_verdict_cache`` key names."""
    values = json.loads(key)
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ImportedMeshError("symmetry: malformed cached verdict key")
    return tuple(values)


class ImportedMeshError(ValueError):
    """A typed imported-geometry refusal."""

    def __init__(self, message: str, *, diagnostic: str | None = None, user_action: bool = False):
        self.diagnostic = diagnostic if diagnostic is not None else message
        self.user_action = user_action
        super().__init__(message)


class SymmetryCutRefused(Exception):
    """The mesher's cutter refused to cut the model to its symmetry domain.

    Raised inside one build attempt and always caught by
    :func:`build_imported_mesh`, which tries fewer planes and, last, the whole
    model: the cut, not the model, failed, so the full domain is still
    solvable.
    """

    def __init__(
        self, message: str, *, planes: Iterable[str] = (),
        verdicts: Mapping[str, Any] | None = None,
    ) -> None:
        #: The planes the refused cut was for (the mirror test accepted them).
        self.planes = tuple(str(plane) for plane in planes)
        #: The mirror verdicts that chose that cut, by plane.
        self.verdicts = dict(verdicts or {})
        super().__init__(message)


def degrade_wg_cut_candidates(
    wg_cut_planes: Iterable[str], failed_planes: Iterable[str] = ()
) -> list[tuple[str, ...]]:
    """The WG cut-plane sets to try, in order, after a reduced domain failed.

    Only planes WG cut are ever in play; a declared plane is not the caller's
    to drop. A failure that names some of WG's planes drops those and keeps the
    rest. A failure that names none (a leak, a reversed winding, a refused
    cut) cannot tell which cut caused it, so x0 is tried alone -- the
    left/right half is the one every engine solves -- and then none. A WG-cut
    top/bottom-only half is not offered until stage 6 (BEAT has none). The
    last set is always ``()``: the whole model, which is always solvable.

    >>> degrade_wg_cut_candidates(("x0", "y0"))
    [('x0',), ()]
    >>> degrade_wg_cut_candidates(("x0", "y0"), ("y0",))
    [('x0',), ()]
    >>> degrade_wg_cut_candidates(("x0", "y0"), ("x0",))
    [()]
    >>> degrade_wg_cut_candidates(("y0",))
    [()]
    """

    requested = set(wg_cut_planes)
    planes = tuple(plane for plane in SUPPORTED_CUT_PLANES if plane in requested)
    failed = set(failed_planes)
    kept = tuple(plane for plane in planes if plane not in failed)
    if failed and kept:
        candidates = [kept, ()]
    elif not failed and len(planes) > 1:
        candidates = [*((plane,) for plane in planes), ()]
    else:
        candidates = [()]
    # TODO(unified symmetry stage 6): offer the y0-only half again once a
    # solve can re-prepare it for an engine that cannot mirror it. BEAT has no
    # top/bottom-only half, so until then a quarter that keeps only y0 would
    # be refused by BEAT where the whole model solves everywhere.
    return [candidate for candidate in candidates if beat_supports_cut_planes(candidate)]


class RoleResolutionError(ImportedMeshError):
    """Source roles could not be resolved without guessing."""

    def __init__(
        self, message: str, *, area_drift_sources: Iterable[str] = (), invalid_selector: bool = False,
        user_message: str | None = None, next_step: str | None = None
    ) -> None:
        self.user_message = user_message
        self.next_step = next_step
        self.area_drift_sources = tuple(str(source_id) for source_id in area_drift_sources)
        # A checksum-bound identifier absent from its own STEP is an export/
        # mapping failure, not a source choice the user can repair in CAD.
        self.invalid_selector = invalid_selector
        super().__init__(message)


class ImportedMeshDependencyError(RuntimeError):
    """The native STEP/mesh engine is not installed or importable."""


class ImportedSizeRefusal(ImportedMeshError):
    """Only authored mesh-size choices qualify as user action here."""

    def __init__(self, message: str, *, diagnostic: str | None = None):
        super().__init__(message, diagnostic=diagnostic, user_action=True)


def validate_imported_sizes(
    sources: Iterable[Mapping[str, Any]],
    sizes: Mapping[str, Any],
    *,
    skipped_source_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Require explicit positive sizes covering every non-skipped source."""

    skipped = set(skipped_source_ids)
    expected = {str(source["id"]) for source in sources} - skipped
    rigid = sizes.get("rigid_size_mm")
    transition = sizes.get("transition_mm")
    source_sizes = sizes.get("source_size_mm")
    for name, value in (("rigid_size_mm", rigid), ("transition_mm", transition)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ImportedSizeRefusal(f"{'Walls' if name == 'rigid_size_mm' else 'Transition'} must be a positive finite size. Enter it in Sources & Mesh….")
        if not math.isfinite(float(value)) or float(value) <= 0.0:
            raise ImportedSizeRefusal(f"{'Walls' if name == 'rigid_size_mm' else 'Transition'} must be a positive finite size. Enter it in Sources & Mesh….")
    if not isinstance(source_sizes, Mapping):
        raise ImportedSizeRefusal("Driver mesh sizes are missing. Set a size for each driver in Sources & Mesh….")
    actual = {str(key) for key in source_sizes}
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        details = []
        if missing:
            details.append(f"missing {missing}")
        if extra:
            details.append(f"extra {extra}")
        raise ImportedSizeRefusal(
            "Some driver mesh sizes are missing or belong to a different model. Open Sources & Mesh… and set a size for each current driver.",
            diagnostic="Driver mesh sizes: " + "; ".join(details)
        )
    normalized: dict[str, float] = {}
    for source_id, value in source_sizes.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ImportedSizeRefusal("A driver mesh size is zero, negative or not finite. Enter a positive size for each driver in Sources & Mesh….")
        number = float(value)
        if not math.isfinite(number) or number <= 0.0:
            raise ImportedSizeRefusal("A driver mesh size is zero, negative or not finite. Enter a positive size for each driver in Sources & Mesh….")
        normalized[str(source_id)] = number
    return {
        "rigid_size_mm": float(rigid),
        "transition_mm": float(transition),
        "source_size_mm": normalized,
    }


def imported_tessellation_settings(
    sizes: Mapping[str, Any], *, deviation_mm: float | None = None
) -> dict[str, float | int]:
    """Bounded constant-sagitta OCC tessellation derived from validated sizes.

    ``surface_deviation_mm`` is the dial: the chord deviation every panel is
    allowed from the true surface. Sizing may still refine to half the finest
    explicit target and never exceeds the user's rigid target, so a decorative
    fillet cannot drag the whole mesh down.
    """

    values = [float(sizes["rigid_size_mm"]), *map(float, sizes["source_size_mm"].values())]
    finest = min(values)
    return {
        "surface_deviation_mm": (
            IMPORTED_SURFACE_DEVIATION_MM if deviation_mm is None else float(deviation_mm)
        ),
        "mesh_size_min_mm": finest / IMPORTED_CURVATURE_REFINEMENT_LIMIT,
        "mesh_size_max_mm": float(sizes["rigid_size_mm"]),
        "algorithm": 6,
    }


def imported_viewport_tessellation_settings(
    bounds_mm: Iterable[float], *, retry: int = 0
) -> dict[str, float | int]:
    """Return bounded visual-only sizing for a full-domain OCC model."""

    bounds = np.asarray(list(bounds_mm), dtype=float)
    if bounds.shape != (6,) or not np.isfinite(bounds).all():
        raise ImportedMeshError("viewport meshing: model bounds are invalid")
    diagonal = float(np.linalg.norm(bounds[3:] - bounds[:3]))
    if diagonal <= 0.0:
        raise ImportedMeshError("viewport meshing: model bounds are empty")
    if retry < 0 or retry >= IMPORTED_VIEWPORT_MAX_ATTEMPTS:
        raise ImportedMeshError("viewport meshing: invalid coarsening retry")
    base_max = min(
        IMPORTED_VIEWPORT_MAX_SIZE_MM,
        max(IMPORTED_VIEWPORT_MIN_SIZE_MM, diagonal / IMPORTED_VIEWPORT_SCALE_DIVISOR),
    )
    coarsening = IMPORTED_VIEWPORT_COARSENING_FACTOR**retry
    mesh_max = base_max * coarsening
    return {
        "model_diagonal_mm": diagonal,
        "mesh_size_min_mm": mesh_max / IMPORTED_VIEWPORT_MIN_REFINEMENT,
        "mesh_size_max_mm": mesh_max,
        "curvature_segments_per_2pi": max(
            16,
            int(round(IMPORTED_VIEWPORT_CURVATURE_SEGMENTS / coarsening)),
        ),
        "algorithm": 6,
        "retry": retry,
    }


def allocate_imported_tags(
    sources: Iterable[Mapping[str, Any]], *, skipped_source_ids: Iterable[str] = ()
) -> dict[str, Any]:
    """Allocate deterministic collision-free tags and their complete meaning."""

    source_list = list(sources)
    normalized_ids = [str(source["id"]) for source in source_list]
    seen_ids: set[str] = set()
    duplicate_id_set: set[str] = set()
    for source_id in normalized_ids:
        if source_id in seen_ids:
            duplicate_id_set.add(source_id)
        else:
            seen_ids.add(source_id)
    duplicate_ids = sorted(duplicate_id_set)
    if duplicate_ids:
        raise ImportedMeshError(
            "tag allocation: duplicate normalized source ids are not allowed: "
            f"{duplicate_ids}"
        )

    skipped = set(skipped_source_ids)
    tag_map: dict[str, dict[str, Any]] = {
        str(RIGID_TAG): {"source_id": None, "instance_id": None, "role": "rigid"}
    }
    source_tags: dict[str, int] = {}
    tag = FIRST_SOURCE_TAG
    for source in source_list:
        source_id = str(source["id"])
        if source_id in skipped:
            continue
        source_tags[source_id] = tag
        tag_map[str(tag)] = {
            "source_id": source_id,
            "instance_id": source.get("instance_id"),
            "role": str(source["role"]),
        }
        tag += 1
    return {
        "tag_namespace": TAG_NAMESPACE,
        "rigid_tag": RIGID_TAG,
        "source_tags": source_tags,
        "tag_map": tag_map,
    }


def rigid_inverse(matrix: Any, *, tolerance: float = 1.0e-6) -> np.ndarray:
    """Validate a right-handed rigid placement and return its inverse."""

    value = np.asarray(matrix, dtype=float)
    if value.shape != (4, 4) or not np.isfinite(value).all():
        raise ImportedMeshError("normalisation: assembly_from_link must be a finite 4x4 matrix")
    if not np.allclose(value[3], [0.0, 0.0, 0.0, 1.0], atol=tolerance, rtol=0.0):
        raise ImportedMeshError("normalisation: assembly_from_link last row must be [0,0,0,1]")
    rotation = value[:3, :3]
    if not np.allclose(rotation.T @ rotation, np.eye(3), atol=tolerance, rtol=0.0):
        raise ImportedMeshError("normalisation: assembly_from_link rotation is not orthonormal within 1e-6")
    determinant = float(np.linalg.det(rotation))
    if determinant < 0.0:
        raise ImportedMeshError(
            f"normalisation: assembly_from_link is mirrored (det={determinant:.9g}); chirality is unsupported"
        )
    if abs(determinant - 1.0) > tolerance:
        raise ImportedMeshError(
            f"normalisation: assembly_from_link determinant {determinant:.9g} is not +1 within 1e-6"
        )
    inverse = np.eye(4)
    inverse[:3, :3] = rotation.T
    inverse[:3, 3] = -(rotation.T @ value[:3, 3])
    return inverse


def rigid_occ_motion(
    matrix: Any, *, tolerance: float = 1.0e-6
) -> tuple[tuple[float, float, float], float, tuple[float, float, float]]:
    """Split a rigid 4x4 into the OCC rotation and translation that apply it.

    Returns ``(axis, angle_rad, translation_mm)``: rotate right-handed about
    ``axis`` through the origin by ``angle_rad`` in ``[0, pi]``, then
    translate. A zero angle comes back with the +z axis.

    ``gmsh.model.occ.affineTransform`` goes through OpenCASCADE's
    ``BRepBuilderAPI_GTransform``, which rewrites every analytic surface as a
    B-spline even for a proper rotation: a planar throat stays flat to 1e-12
    mm but is no longer a ``Plane``, and role resolution refuses it.
    ``rotate`` and ``translate`` are ``gp_Trsf`` moves that keep each surface
    its type. This is a pure function of the matrix, so two callers holding
    the same matrix issue bit-identical OCC calls.
    """

    value = np.asarray(matrix, dtype=float)
    if value.shape != (4, 4) or not np.isfinite(value).all():
        raise ImportedMeshError("normalisation: rigid transform must be a finite 4x4 matrix")
    r = value[:3, :3]
    if (
        not np.allclose(value[3], [0.0, 0.0, 0.0, 1.0], atol=tolerance, rtol=0.0)
        or not np.allclose(r.T @ r, np.eye(3), atol=tolerance, rtol=0.0)
        or abs(float(np.linalg.det(r)) - 1.0) > tolerance
    ):
        raise ImportedMeshError("normalisation: transform is not a proper rigid motion within 1e-6")
    # Shepperd's method: derive the largest quaternion component from the
    # diagonal, so no branch divides by a small number, including near 180 deg.
    trace = float(np.trace(r))
    pick = int(np.argmax((trace, r[0, 0], r[1, 1], r[2, 2])))
    if pick == 0:
        s = 2.0 * math.sqrt(1.0 + trace)
        w, x, y, z = 0.25 * s, (r[2, 1] - r[1, 2]) / s, (r[0, 2] - r[2, 0]) / s, (r[1, 0] - r[0, 1]) / s
    elif pick == 1:
        s = 2.0 * math.sqrt(1.0 + r[0, 0] - r[1, 1] - r[2, 2])
        w, x, y, z = (r[2, 1] - r[1, 2]) / s, 0.25 * s, (r[0, 1] + r[1, 0]) / s, (r[0, 2] + r[2, 0]) / s
    elif pick == 2:
        s = 2.0 * math.sqrt(1.0 - r[0, 0] + r[1, 1] - r[2, 2])
        w, x, y, z = (r[0, 2] - r[2, 0]) / s, (r[0, 1] + r[1, 0]) / s, 0.25 * s, (r[1, 2] + r[2, 1]) / s
    else:
        s = 2.0 * math.sqrt(1.0 - r[0, 0] - r[1, 1] + r[2, 2])
        w, x, y, z = (r[1, 0] - r[0, 1]) / s, (r[0, 2] + r[2, 0]) / s, (r[1, 2] + r[2, 1]) / s, 0.25 * s
    vector = np.asarray((x, y, z), dtype=float)
    if w < 0.0:
        w, vector = -w, -vector
    sine = float(np.linalg.norm(vector))
    translation = (float(value[0, 3]), float(value[1, 3]), float(value[2, 3]))
    if sine == 0.0:
        return (0.0, 0.0, 1.0), 0.0, translation
    axis = vector / sine
    return (float(axis[0]), float(axis[1]), float(axis[2])), 2.0 * math.atan2(sine, float(w)), translation


def _axis_angle_matrix(axis: Iterable[float], angle: float) -> np.ndarray:
    k = np.asarray(tuple(axis), dtype=float)
    cross = np.array([[0.0, -k[2], k[1]], [k[2], 0.0, -k[0]], [-k[1], k[0], 0.0]])
    return np.eye(3) + math.sin(angle) * cross + (1.0 - math.cos(angle)) * (cross @ cross)


def apply_rigid_normalisation(gmsh: Any, dim_tags: Any, matrix: Any) -> np.ndarray:
    """Move imported OCC bodies by a rigid matrix and return the move applied.

    The solve and the viewport replay both call this with the same recorded
    matrix, so their models agree bit for bit -- the viewport's geometry
    fingerprint check depends on it. An identity is not applied at all.
    """

    value = np.asarray(matrix, dtype=float)
    if np.allclose(value, np.eye(4)):
        return np.eye(4)
    axis, angle, translation = rigid_occ_motion(value)
    if angle != 0.0:
        gmsh.model.occ.rotate(dim_tags, 0.0, 0.0, 0.0, *axis, angle)
    if any(translation):
        gmsh.model.occ.translate(dim_tags, *translation)
    gmsh.model.occ.synchronize()
    applied = np.eye(4)
    applied[:3, :3] = _axis_angle_matrix(axis, angle)
    applied[:3, 3] = translation
    return applied


def apply_origin_shift(
    gmsh: Any, dim_tags: Any, translation_mm: Any, applied: np.ndarray
) -> np.ndarray:
    """Move normalised OCC bodies by an origin shift; return the whole move applied.

    The second of the two operations that place a CAD return in the solver
    frame (:func:`replay_solver_placement`). ``applied`` is the rigid
    normalisation already made, and the result is the solve's
    ``normalisation["matrix"]``: ``applied`` itself when there is no shift.
    """

    try:
        shift = np.asarray(translation_mm, dtype=float)
    except (TypeError, ValueError):
        shift = np.asarray(())
    if shift.shape != (3,) or not np.isfinite(shift).all():
        raise ImportedMeshError("normalisation: an origin shift must be three finite millimetre values")
    if not shift.any():
        return applied
    gmsh.model.occ.translate(dim_tags, *(float(value) for value in shift))
    gmsh.model.occ.synchronize()
    return _translation_matrix(*shift) @ applied


class SolverPlacement(NamedTuple):
    """What :func:`replay_solver_placement` applied."""

    #: Solver-from-assembly: the solve's ``normalisation["matrix"]``.
    matrix: np.ndarray
    #: The rigid normalisation alone, as applied.
    rigid: np.ndarray
    #: The origin shift translated by afterwards (zero for none).
    shift_mm: np.ndarray


#: How far a replayed placement may differ from the solve's recorded matrix.
REPLAY_MATRIX_TOLERANCE = 1.0e-9


def replay_solver_placement(
    gmsh: Any, dim_tags: Any, recipe: Mapping[str, Any], *, expected: Any = None
) -> SolverPlacement:
    """Place OCC bodies exactly as the solve placed its CAD return.

    The solve applies the rigid normalisation and then the origin shift
    (:class:`OriginShiftDecision`) as two OCC operations, and ``recipe`` (the
    solve's ``viewport_recipe``) records them as ``normalisation_matrix`` and
    ``recentre_translation_mm``. They are replayed as those two: composed into
    one move the model would round differently, and the viewport and
    coupled-FEM replays verify the solve's geometry fingerprint bit for bit.
    Every replay (viewport, coupled exterior, FEM regions) goes through here,
    so all of them land in the solve's frame.

    A malformed recipe is refused before anything moves: the matrix must be
    a proper rigid 4x4 (checked even near the identity, which
    :func:`apply_rigid_normalisation` skips), and an absent
    ``recentre_translation_mm`` is no shift while a present one must be three
    finite numbers. ``expected`` (the solve's ``normalisation["matrix"]``)
    is the matrix the replay must reproduce, to
    :data:`REPLAY_MATRIX_TOLERANCE`.
    """

    if not isinstance(recipe, Mapping):
        raise ImportedMeshError("normalisation: the placement recipe is missing")
    try:
        matrix = np.asarray(recipe.get("normalisation_matrix"), dtype=float)
    except (TypeError, ValueError):
        matrix = np.asarray(())
    if matrix.shape != (4, 4) or not np.isfinite(matrix).all():
        raise ImportedMeshError("normalisation: the recorded normalisation matrix is invalid")
    rigid_occ_motion(matrix)
    raw_shift = recipe.get("recentre_translation_mm")
    shift = (0.0, 0.0, 0.0) if raw_shift is None else raw_shift
    applied = apply_rigid_normalisation(gmsh, dim_tags, matrix)
    total = apply_origin_shift(gmsh, dim_tags, shift, applied)
    if expected is not None and not np.allclose(
        total, np.asarray(expected, dtype=float), atol=REPLAY_MATRIX_TOLERANCE, rtol=0.0
    ):
        raise ImportedMeshError("normalisation: the replayed placement differs from the solve's matrix")
    return SolverPlacement(total, applied, np.asarray(shift, dtype=float))


#: How far a reflected triangle's normal may differ from the reflected normal
#: (unit normals, so an absolute bound); anything more is a wrong winding.
REFLECTION_NORMAL_TOLERANCE = 1.0e-9


def reflect_triangle_mesh(
    points: Any, triangles: Any, planes: Iterable[str], *, tags: Any = None
) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Reflect a triangle mesh across coordinate planes through the origin.

    Stage 3's reflection contract: a model already cut in CAD that kept the
    negative side of a mirror plane is the mirror image of the model WG's
    solver expects (the positive side), so its *mesh* is reflected -- never
    its OCC geometry (``occ.affineTransform`` rewrites planes as B-splines)
    and never as a ``det = -1`` solver frame (:func:`rigid_inverse` refuses
    one). Each reflection negates one coordinate; the triangle winding is
    reversed once per reflection, so an odd number reverses it and two (a
    quarter kept in the negative quadrant, a rotation by 180 degrees) leave it
    as it was. The winding is what gives every normal the solver reads,
    sources included, so a normal ``n`` becomes ``R n``: that is checked here,
    per triangle, together with every triangle's area and each tag's total.

    Returns the reflected points and triangles (new arrays; tags are
    untouched, each triangle keeps its row) and the record of what was done.
    """

    requested = [str(plane) for plane in planes]
    unknown = [plane for plane in requested if plane not in REFLECTION_AXIS]
    if unknown:
        raise ImportedMeshError(
            f"symmetry: a mesh is reflected only across {', '.join(REFLECTION_AXIS)}, got {unknown}"
        )
    if len(set(requested)) != len(requested):
        raise ImportedMeshError("symmetry: reflection planes must not repeat")
    ordered = [plane for plane in REFLECTION_AXIS if plane in set(requested)]
    source_points = np.asarray(points, dtype=float).reshape(-1, 3)
    source_triangles = np.asarray(triangles, dtype=np.int64).reshape(-1, 3)
    reflection = np.eye(3)
    for plane in ordered:
        reflection[REFLECTION_AXIS[plane], REFLECTION_AXIS[plane]] = -1.0
    parity = len(ordered) % 2
    reflected_points = source_points @ reflection.T
    reflected_triangles = (
        source_triangles[:, [0, 2, 1]].copy() if parity else source_triangles.copy()
    )

    def normals(pts: np.ndarray, tris: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        if not len(tris):
            return np.zeros((0, 3)), np.zeros(0)
        cross = np.cross(pts[tris[:, 1]] - pts[tris[:, 0]], pts[tris[:, 2]] - pts[tris[:, 0]])
        doubled = np.linalg.norm(cross, axis=1)
        unit = np.divide(cross, doubled[:, None], out=np.zeros_like(cross), where=doubled[:, None] > 0.0)
        return unit, 0.5 * doubled

    before_normals, before_areas = normals(source_points, source_triangles)
    after_normals, after_areas = normals(reflected_points, reflected_triangles)
    normal_error = (
        float(np.max(np.linalg.norm(after_normals - before_normals @ reflection.T, axis=1)))
        if len(before_normals)
        else 0.0
    )
    area_error = float(np.max(np.abs(after_areas - before_areas))) if len(before_areas) else 0.0
    if normal_error > REFLECTION_NORMAL_TOLERANCE or area_error > 1.0e-9 * max(
        1.0, float(np.max(before_areas)) if len(before_areas) else 1.0
    ):
        raise ImportedMeshError(
            "symmetry: the reflected mesh does not carry its normals and areas "
            f"(normal error {normal_error:.3g}, area error {area_error:.3g})"
        )
    tag_areas: dict[str, dict[str, float]] = {}
    if tags is not None:
        tag_array = np.asarray(tags).reshape(-1)
        for tag in np.unique(tag_array):
            mask = tag_array == tag
            tag_areas[str(int(tag))] = {
                "before": float(before_areas[mask].sum()),
                "after": float(after_areas[mask].sum()),
            }
    record = {
        "implemented": True,
        "planes": ordered,
        "axes": ["xyz"[REFLECTION_AXIS[plane]] for plane in ordered],
        "parity": parity,
        "winding_reversed": bool(parity),
        "determinant": float(np.linalg.det(reflection)),
        "triangle_count": int(len(source_triangles)),
        "max_normal_error": normal_error,
        "max_area_error": area_error,
        "tag_areas": tag_areas,
    }
    return reflected_points, reflected_triangles, record


#: How far from perpendicular a curve may meet a mirror plane of a model cut
#: in CAD. CAD curves are exact, so this only absorbs spline fitting.
SECTION_ANGLE_TOLERANCE_DEG = 1.0
#: How close to a mirror plane a curve end must be to be on it (mm).
SECTION_PLANE_TOLERANCE_MM = 1.0e-3


def _curve_lies_in_section_plane(gmsh: Any, curve: int, axis: int, box: Sequence[float]) -> bool:
    if abs(box[axis]) <= SECTION_PLANE_TOLERANCE_MM and abs(box[axis + 3]) <= SECTION_PLANE_TOLERANCE_MM:
        return True
    # OCC pads imported B-spline bounds by the edge tolerance, which can be
    # larger than our plane tolerance. Its exact line moments distinguish a
    # planar cut rim from a curve that actually leaves the plane. Do not infer
    # containment from a few samples, or widen the crossing-curve tolerance.
    try:
        center = gmsh.model.occ.getCenterOfMass(1, curve)
        mass = float(gmsh.model.occ.getMass(1, curve))
        inertia = np.asarray(gmsh.model.occ.getMatrixOfInertia(1, curve), dtype=float).reshape(3, 3)
    except Exception:  # An unavailable moment cannot exempt a crossing.
        return False
    if mass <= 0 or not math.isfinite(mass) or not np.isfinite(inertia).all():
        return False
    if not math.isfinite(center[axis]) or abs(center[axis]) > SECTION_PLANE_TOLERANCE_MM:
        return False
    diagonal = np.diag(inertia)
    # I is about the curve's centre of mass: trace(I)/2 - I_aa is
    # integral((coordinate_a - centre_a)^2 ds). Only roundoff counts as zero.
    moment = float(diagonal.sum() / 2 - diagonal[axis])
    roundoff = 32 * np.finfo(float).eps * float(np.abs(diagonal).sum())
    return abs(moment) <= roundoff


def asymmetric_section(gmsh: Any, planes: Iterable[str]) -> list[dict[str, Any]]:
    """Curves that meet a pre-cut mirror plane at an angle, in the OCC model.

    A model cut on its own symmetry plane is continued smoothly by its mirror
    image, so every curve that ends on the plane -- a driver's rim, a port's
    edge, a wall's edge -- meets it at a right angle. A curve that meets it
    at an angle would kink in the mirrored model: the cut went through
    something that is not symmetric about the plane (an off-centre driver, an
    off-axis port), and mirroring would build another speaker. Conservative:
    a symmetric shape with a corner on the plane (a diamond cut through its
    points) is refused too. Curves lying in the plane are the cut's own rim.
    Read on the exact CAD curves, never on the mesh.
    """

    found: list[dict[str, Any]] = []
    axes = [REFLECTION_AXIS[plane] for plane in planes if plane in REFLECTION_AXIS]
    if not axes:
        return found
    cosine = math.cos(math.radians(SECTION_ANGLE_TOLERANCE_DEG))
    for _dim, curve in gmsh.model.getEntities(1):
        box = gmsh.model.getBoundingBox(1, curve)
        try:
            low, high = gmsh.model.getParametrizationBounds(1, curve)
        except Exception:  # noqa: BLE001 - a curve without a parametrisation has no tangent
            continue
        for axis in axes:
            if _curve_lies_in_section_plane(gmsh, curve, axis, box):
                continue  # lies in the plane
            for parameter in (float(low[0]), float(high[0])):
                point = np.asarray(gmsh.model.getValue(1, curve, [parameter]), dtype=float)
                if abs(point[axis]) > SECTION_PLANE_TOLERANCE_MM:
                    continue
                tangent = np.asarray(gmsh.model.getDerivative(1, curve, [parameter]), dtype=float)[:3]
                length = float(np.linalg.norm(tangent))
                if length <= 0.0:
                    continue
                if abs(float(tangent[axis])) / length < cosine:
                    found.append(
                        {
                            "plane": "xyz"[axis] + "0",
                            "curve": int(curve),
                            "point_mm": [round(float(value), 6) for value in point],
                            "angle_from_normal_deg": round(
                                math.degrees(math.acos(min(1.0, abs(float(tangent[axis])) / length))), 3
                            ),
                        }
                    )
    return found


def _reflect_raw_mesh(raw_mesh: Any, planes: Sequence[str]) -> dict[str, Any]:
    """Reflect gmsh's raw meshio mesh in place, before post-processing reads it."""

    points = np.asarray(raw_mesh.points, dtype=float)
    blocks = [index for index, block in enumerate(raw_mesh.cells) if block.type == "triangle"]
    if not blocks:
        raise ImportedMeshError("meshing: the mesh to reflect holds no triangles")
    physical = (raw_mesh.cell_data or {}).get("gmsh:physical")
    record: dict[str, Any] | None = None
    reflected_points = points
    tag_areas: dict[str, dict[str, float]] = {}
    for index in blocks:
        block = raw_mesh.cells[index]
        tags = physical[index] if physical is not None else None
        reflected_points, triangles, record = reflect_triangle_mesh(
            points, block.data, planes, tags=tags
        )
        block.data = triangles
        for tag, areas in record["tag_areas"].items():
            held = tag_areas.setdefault(tag, {"before": 0.0, "after": 0.0})
            held["before"] += areas["before"]
            held["after"] += areas["after"]
    assert record is not None
    raw_mesh.points = reflected_points
    return {**record, "tag_areas": tag_areas, "triangle_count": int(
        sum(len(raw_mesh.cells[index].data) for index in blocks)
    )}


def _translation_matrix(dx: float, dy: float, dz: float) -> np.ndarray:
    matrix = np.eye(4)
    matrix[:3, 3] = (float(dx), float(dy), float(dz))
    return matrix


def _transform_point(matrix: np.ndarray, point: Iterable[float]) -> np.ndarray:
    homogeneous = np.append(np.asarray(tuple(point), dtype=float), 1.0)
    return (matrix @ homogeneous)[:3]


def _transform_direction(matrix: np.ndarray, direction: Iterable[float]) -> np.ndarray:
    return matrix[:3, :3] @ np.asarray(tuple(direction), dtype=float)


def transformed_source_contract(
    contract: Mapping[str, Any], total: np.ndarray
) -> dict[str, Any]:
    """A link-space source contract's throat datums moved by ``total``."""

    plane = contract["throat_plane_link"]
    axis = contract["axis_link"]
    return {
        **contract,
        "plane_origin_mm": _transform_point(total, plane["origin_mm"]),
        "plane_normal": _transform_direction(total, plane["normal"]),
        "axis_origin_mm": _transform_point(total, axis["origin_mm"]),
        "axis_direction": _transform_direction(total, axis["direction"]),
    }


class ThroatDisc(NamedTuple):
    """The disc a throat contract describes: its centre (mm), its unit normal,
    and how far the contract's axis is tilted from that normal (degrees)."""

    centre_mm: np.ndarray
    normal: np.ndarray
    axis_tilt_deg: float


def throat_disc(
    contract: Mapping[str, Any], *, max_tilt_deg: float | None = None
) -> ThroatDisc:
    """Where the contract's throat axis pierces its throat plane, in mm.

    That point is the centre of the throat disc. The plane's own origin is not:
    it is any point of the plane, and a CAD app reports whichever one its datum
    happens to carry. WGLink's ``WG_THROAT_PLANE`` is an offset of the link
    component's XY plane, so its origin is the link origin projected onto it,
    while ``WG_AXIS`` -- the intersection of ``WG_SOLVER_CUT_PLANE_X`` and
    ``WG_GEOM_MIDPLANE_Y`` -- passes through the throat centre at
    ``y = mesh.vertical_offset``. ``contract`` is a transformed contract
    (``plane_origin_mm``, ``plane_normal``, ``axis_origin_mm``,
    ``axis_direction``).

    ``max_tilt_deg`` refuses an axis further than that from the plane normal;
    without it only an axis lying in the plane, which never pierces it, is
    refused.
    """

    normal = np.asarray(contract["plane_normal"], dtype=float)
    normal_length = float(np.linalg.norm(normal))
    direction = np.asarray(contract["axis_direction"], dtype=float)
    direction_length = float(np.linalg.norm(direction))
    if normal_length <= 0.0 or direction_length <= 0.0:
        raise RoleResolutionError(
            "role resolution: this throat contract has a degenerate throat plane "
            "or axis, so the centre of its throat disc is undefined"
        )
    normal = normal / normal_length
    direction = direction / direction_length
    along = float(np.dot(direction, normal))
    tilt_deg = math.degrees(math.acos(min(1.0, abs(along))))
    minimum = 1.0e-9 if max_tilt_deg is None else math.cos(math.radians(max_tilt_deg))
    if abs(along) < minimum:
        raise RoleResolutionError(
            "role resolution: this throat's axis is not perpendicular to its own "
            f"throat plane (off by {tilt_deg:.4g} "
            "degrees), so the centre of the disc it describes is undefined"
        )
    plane_origin = np.asarray(contract["plane_origin_mm"], dtype=float)
    axis_origin = np.asarray(contract["axis_origin_mm"], dtype=float)
    centre = axis_origin + direction * (
        float(np.dot(plane_origin - axis_origin, normal)) / along
    )
    return ThroatDisc(centre_mm=centre, normal=normal, axis_tilt_deg=tilt_deg)


@dataclass(frozen=True)
class DeclaredDiscReduction:
    """What a declared pre-cut domain does to one linked throat's disc.

    ``retained_fraction`` is the share of the contract's disc that survived,
    ``cut_directions`` are the unit in-plane directions the removed halves were
    taken from, and ``centroid_offset_mm`` is where the retained region's
    centroid therefore sits relative to the disc's centre. All three are
    derived from the *contract's own* geometry against the declared planes,
    never from the face being tested, so a face cannot talk its way into a
    different expectation than the one it has to meet.

    The centroid is a closed form, not an estimate. The validated contract
    describes a filled circular disc and nothing else: both writer
    (``wglink_send._source_contract``) and reader
    (``server/cadlink/wgreturn.py``) refuse a contract whose
    ``expected_disc_area_mm2`` is not ``pi*throat_diameter_mm^2/4`` within 1%.
    A disc of radius ``r`` cut through its centre leaves a half whose centroid
    is ``4r/(3*pi)`` along the retained direction, and a quarter -- two
    perpendicular cuts -- puts that same distance on each of the two
    directions.

    It is compared at the ordinary position tolerance, and it fits: measured on
    this repository's own horn fixture, whose throat is a 16-segment spline
    approximation of a circle rather than an exact one, the half's centroid
    lands 0.0149 mm from the prediction and the quarter's 0.0150 mm, against a
    tolerance of 0.1358 mm. The 1% area slack the contract permits moves the
    radius by 0.5% and the prediction by the same 0.5%, which scales with the
    tolerance rather than against it.
    """

    retained_fraction: float
    cut_directions: tuple[tuple[float, float, float], ...]
    clear_axes: tuple[int, ...]
    centroid_offset_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)


def declared_disc_reduction(
    contract: Mapping[str, Any],
    declared_cut_planes: Sequence[str],
    *,
    tolerance_mm: float = PLANE_DISTANCE_MM,
) -> DeclaredDiscReduction:
    """Decide what a declared domain leaves of this throat, or refuse to guess.

    A declared plane does one of exactly two supported things to a throat disc.
    It can miss it -- the disc lies wholly on the retained side, which is the
    ordinary shape of a source that has a mirror twin the cut removed -- and
    then the whole disc is still there. Or it can pass through the disc's
    centre, and then exactly half of it is, because the disc is symmetric about
    its own centre.

    Anything else is refused with the measurement, because there is no honest
    answer: a plane that clips a disc off-centre leaves a circular segment
    whose area is not a fixed fraction of anything, and a plane that removes
    the disc entirely leaves no source at all. Guessing a half there is how a
    wrong face gets accepted as a throat.
    """

    planes = tuple(str(plane) for plane in declared_cut_planes)
    if not planes:
        return DeclaredDiscReduction(1.0, (), ())
    # The contract's disc lies in the throat plane and the throat axis is its
    # normal. If the two are not parallel, the disc a declared cut would halve
    # is not the face being matched, and the direction its centroid would move
    # in is undefined -- so this is refused rather than approximated.
    centre, normal, _tilt = throat_disc(contract, max_tilt_deg=NORMAL_ANGLE_DEG)
    radius = 0.5 * float(contract["throat_diameter_mm"])

    fraction = 1.0
    cuts: list[tuple[float, float, float]] = []
    clear: list[int] = []
    for plane in planes:
        axis_index = DOMAIN_PLANE_AXIS.get(plane)
        if axis_index is None:
            raise RoleResolutionError(
                f"role resolution: declared cut plane {plane!r} is not one this "
                "throat matching understands"
            )
        world = np.zeros(3, dtype=float)
        world[axis_index] = 1.0
        in_plane = world - float(np.dot(world, normal)) * normal
        span = float(np.linalg.norm(in_plane))
        # How far the disc reaches along this world axis, and where its centre
        # sits relative to the plane at coordinate zero.
        reach = radius * span
        offset = float(centre[axis_index])
        if offset - reach >= -tolerance_mm:
            clear.append(axis_index)
            continue
        if abs(offset) <= tolerance_mm and reach > tolerance_mm:
            fraction *= 0.5
            cuts.append(tuple(float(value) for value in in_plane / span))
            continue
        raise RoleResolutionError(
            f"role resolution: the return declares it was cut on {plane}, but "
            f"that plane crosses this throat's disc {offset:+.4g} mm off its "
            f"centre (disc reach {reach:.4g} mm). A declared cut is supported "
            "only where it misses a source or passes through its centre; this "
            "one would leave a partial disc of no known area",
            user_message="The symmetry cut crosses the throat away from its centre.",
            next_step="Send the whole model, or move the cut through the throat centre before sending it again.",
        )
    if len(cuts) == 2:
        skew = abs(float(np.dot(np.asarray(cuts[0]), np.asarray(cuts[1]))))
        if skew > 1.0e-3:
            raise RoleResolutionError(
                "role resolution: the two declared cut planes are not "
                "perpendicular within this throat's own plane, so the retained "
                "wedge is not a quarter of its disc"
            )
    # Where the retained region's centroid sits: 4r/(3*pi) along each direction
    # a half was taken from. Zero when nothing was cut, which is how the
    # full-domain gate stays literally the same check.
    offset = np.zeros(3, dtype=float)
    for cut in cuts:
        offset = offset + np.asarray(cut, dtype=float) * (
            4.0 * radius / (3.0 * math.pi)
        )
    return DeclaredDiscReduction(
        fraction,
        tuple(cuts),
        tuple(clear),
        tuple(float(value) for value in offset),
    )


def geometry_candidate_matches(candidate: Mapping[str, Any], contract: Mapping[str, Any]) -> bool:
    """Apply the linked-throat geometry gates to one measured face.

    ``retained_area_fraction`` is what :func:`declared_disc_reduction` derived
    from the contract, not from this face. It defaults to 1.0, so a full-domain
    return is judged exactly as before.

    The position gate is one check at one tolerance, whether or not a domain was
    declared. ``centroid_axis_distance_mm`` is the distance between the face's
    measured centroid and the place the contract says the retained region's
    centroid must be -- the axis itself for a full disc, and
    ``DeclaredDiscReduction.centroid_offset_mm`` away from it for a declared
    half or quarter. A same-area face translated anywhere else, in any
    direction, fails it: the reduction moves the target, it does not widen it.
    """

    diameter = float(contract["throat_diameter_mm"])
    axis_limit = max(0.10, 0.005 * diameter)
    fraction = float(candidate.get("retained_area_fraction", 1.0))
    expected = float(contract["expected_disc_area_mm2"]) * fraction
    return (
        bool(candidate.get("planar"))
        and float(candidate.get("plane_distance_mm", math.inf)) <= PLANE_DISTANCE_MM
        and float(candidate.get("normal_angle_deg", math.inf)) <= NORMAL_ANGLE_DEG
        and float(candidate.get("centroid_axis_distance_mm", math.inf)) <= axis_limit
        and not bool(candidate.get("crosses_declared_plane", False))
        and abs(float(candidate.get("area_mm2", 0.0)) - expected) / expected
        <= AREA_REL_TOLERANCE
    )


def resolve_instance_source(
    source: Mapping[str, Any],
    candidates: Iterable[Mapping[str, Any]],
    painted_faces: Iterable[int],
    *,
    local_body_state: str,
) -> dict[str, Any]:
    """Implement the five-row linked-throat geometry/paint decision table."""

    matches = [dict(item) for item in candidates if bool(item.get("matches", True))]
    painted = {int(item) for item in painted_faces}
    source_id = str(source["id"])
    if not matches:
        raise RoleResolutionError(
            f"role resolution: source {source_id!r} has no geometric throat candidate; "
            f"local_body_state={local_body_state!r}"
        , user_message='The horn throat no longer matches a face in this model.', next_step='In Fusion, open Sources & Mesh…, select the throat face again, then send the model.')
    if len(matches) >= 2:
        faces = [int(item["face_id"]) for item in matches]
        raise RoleResolutionError(
            f"role resolution: source {source_id!r} has {len(matches)} geometric throat candidates {faces}"
        , user_message='More than one face matches the horn throat.', next_step='In Fusion, open Sources & Mesh… and keep one throat face for this source, then send the model.')
    face = int(matches[0]["face_id"])
    extras = sorted(painted - {face})
    if extras:
        method = "geometry-overrode-paint"
    elif face in painted:
        method = "geometry+paint-corroborated"
    else:
        method = "geometry"
    return {
        "source_id": source_id,
        "surfaces": [face],
        "method": method,
        "painted": face in painted,
        "demoted_painted_surfaces": extras,
        "candidate": matches[0],
    }


def resolve_user_source(
    source: Mapping[str, Any],
    mechanisms: Mapping[str, Iterable[int]],
    *,
    face_areas_mm2: Mapping[int, float],
    connected_components: int,
    vocabulary: Mapping[str, Iterable[str]] | None = None,
    allow_area_drift: bool = False,
    selection_kind: str = "source",
) -> dict[str, Any]:
    """Resolve all declared user selectors with agreement and drift gates."""

    source_id = str(source["id"])
    resolved = {name: frozenset(int(face) for face in faces) for name, faces in mechanisms.items()}
    nonempty = {name: faces for name, faces in resolved.items() if faces}
    if not nonempty:
        if bool(source.get("required")):
            vocab = vocabulary or {}
            shells = ", ".join(sorted(vocab.get("shell_names", ()))) or "(none)"
            styles = ", ".join(sorted(vocab.get("appearance_labels", ()))) or "(none)"
            raise RoleResolutionError(
                f"role resolution: required {selection_kind} {source_id!r} is missing. "
                f"Available shell names: {shells}. Available style names: {styles}"
            , user_message='A required driver has no selected faces in this model.', next_step='In Fusion, open Sources & Mesh…, select the driver faces again, then send the model.')
        return {"source_id": source_id, "skipped": True, "reason": "optional source selectors matched no faces"}
    sets = list(nonempty.values())
    if any(faces != sets[0] for faces in sets[1:]):
        detail = {name: sorted(faces) for name, faces in resolved.items()}
        raise RoleResolutionError(
            f"role resolution: {selection_kind} {source_id!r} selector mechanisms disagree: {detail}"
        , user_message='The selected driver faces disagree with their saved selection.', next_step='In Fusion, open Sources & Mesh…, select the driver faces again, then send the model.')
    faces = sorted(sets[0])
    expected_components = int(source["expected_connected_components"])
    if connected_components != expected_components:
        raise RoleResolutionError(
            f"role resolution: {selection_kind} {source_id!r} has {connected_components} connected components; "
            f"expected {expected_components} for {source['patch_policy']}"
        , user_message='The selected driver faces have a different number of separate pieces.', next_step='In Fusion, open Sources & Mesh… and reselect the intended driver faces, then send the model.')
    observed = source["observed"]
    if len(faces) != int(observed["face_count"]):
        raise RoleResolutionError(
            f"role resolution: {selection_kind} {source_id!r} face count changed from "
            f"{observed['face_count']} to {len(faces)}"
        , user_message='The number of selected driver faces has changed.', next_step='In Fusion, open Sources & Mesh…, select the driver faces again, then send the model.')
    area = sum(float(face_areas_mm2[face]) for face in faces)
    expected_area = float(observed["total_area_mm2"])
    if not math.isfinite(expected_area) or expected_area <= 0:
        raise RoleResolutionError(f"role resolution: {selection_kind} {source_id!r} expected area must be finite and positive")
    drift = abs(area - expected_area) / expected_area
    if drift > AREA_REL_TOLERANCE and not allow_area_drift:
        raise RoleResolutionError(
            f"role resolution: {selection_kind} {source_id!r} area drift is {drift:.3%} "
            f"({expected_area:.9g} -> {area:.9g} mm^2), exceeding 1%",
            area_drift_sources=[source_id] if selection_kind == "source" else [],
         user_message='The selected driver area differs from the saved area by more than 1%.', next_step='Reselect the driver faces in Sources & Mesh…, or enable Accept area drift for that driver and prepare again.')
    return {
        "source_id": source_id,
        "surfaces": faces,
        "method": "declared-selectors",
        "origins": sorted(nonempty),
        "connected_components": connected_components,
        "area_mm2": area,
        "area_relative_drift": drift,
        "area_drift_overridden": drift > AREA_REL_TOLERANCE,
        "skipped": False,
    }


def recorded_vertical_offset_mm(instance: Mapping[str, Any] | None) -> float | None:
    """Read ``mesh.vertical_offset`` from the WG config the CAD app echoes back.

    ``instances[].config`` is the exact design config WG shipped with the
    export: ``DesignConfig.model_dump(mode="json", by_alias=True)`` in
    ``server/exports/wglink_geometry.py``. ``DesignConfig`` is a root model,
    so that dump is the formula config itself -- ``mesh`` is a top-level key,
    with no ``root`` wrapper. It is the design's offset at the time of this
    return, which a link inserted earlier need not carry, so the recentre is
    read from the returned throat and this value is recorded beside it for a
    reader. It is opaque to the return schema, so every level is tolerated as
    missing and nothing here may raise.
    """

    if not isinstance(instance, Mapping):
        return None
    node: Any = instance.get("config")
    for key in ("mesh", "vertical_offset"):
        if not isinstance(node, Mapping):
            return None
        node = node.get(key)
    if isinstance(node, Mapping):
        node = node.get("value")
    if isinstance(node, bool) or not isinstance(node, (int, float)):
        return None
    value = float(node)
    return value if math.isfinite(value) else None


def throat_is_off_the_mirror_plane(throat_centre_y_mm: float | None) -> bool:
    """Whether a returned throat sits off ``y = 0`` far enough to recentre."""

    return (
        throat_centre_y_mm is not None
        and abs(float(throat_centre_y_mm)) > VERTICAL_OFFSET_MIDPOINT_TOLERANCE_MM
    )


@dataclass(frozen=True)
class OriginShiftDecision:
    """The one origin rule for a linked CAD return: whether, and how far, it moves.

    Made by :func:`resolve_origin_shift` and applied by
    :func:`apply_origin_shift`. Every return with a linked anchor goes through
    it: a Fusion link inserted with its throat at the origin (bundle 1.3), a
    Fusion link inserted earlier with ``Mesh.VerticalOffset`` baked in (1.2),
    and every Onshape link, which stays in the placed frame for good
    (``server/exports/wglink_geometry.py``). An unlinked return has no throat
    datum, so it is never moved here.

    Only y can be off. The rigid normalisation (the inverse of the anchor's
    ``assembly_from_link``) already undoes wherever the CAD program put the
    part, so what is left is the link-local frame, which the mesher builds
    about the horn axis at x = y = 0. ``Mesh.VerticalOffset`` is the one
    placement the mesher ever baked into it, and it is a +y move
    (``hornlab_mesher.datums.cad_frame_shift_mm``): there is no x offset for
    a return to carry.

    :meth:`as_record` is ``normalisation["vertical_recentre"]`` with the keys
    it has always had; retained records and replay packages carry it.
    """

    recorded_offset_mm: float | None
    throat_centre_y_mm: float | None
    applied: bool
    applied_offset_mm: float
    reason: str
    #: The model's y midpoint, its distance from the throat, and the tolerance
    #: it was held to -- measured only for a throat off y = 0.
    midpoint: tuple[float, float, float] | None = None

    @property
    def translation_mm(self) -> tuple[float, float, float]:
        """The solver-frame move: the throat's y back onto y = 0, or none."""

        return origin_shift_translation_mm(self.as_record())

    def as_record(self) -> dict[str, Any]:
        record: dict[str, Any] = {
            "recorded_offset_mm": self.recorded_offset_mm,
            "applied_offset_mm": self.applied_offset_mm,
            "applied": self.applied,
            "throat_centre_y_mm": self.throat_centre_y_mm,
        }
        if self.midpoint is not None:
            record["model_y_midpoint_mm"] = self.midpoint[0]
            record["midpoint_residual_mm"] = self.midpoint[1]
            record["midpoint_tolerance_mm"] = self.midpoint[2]
        record["reason"] = self.reason
        return record


def origin_shift_translation_mm(record: Any) -> tuple[float, float, float]:
    """The solver-frame move a ``normalisation["vertical_recentre"]`` record states.

    The one reading of that record: :attr:`OriginShiftDecision.translation_mm`
    is this, and anything that describes the move from a sealed record (a
    domain decision, a replay) reads it here rather than from the record's
    keys. No record, or one that did not move, is no move.
    """

    if not isinstance(record, Mapping) or not record.get("applied"):
        return (0.0, 0.0, 0.0)
    return (0.0, -float(record.get("applied_offset_mm") or 0.0), 0.0)


def resolve_origin_shift(
    recorded_offset_mm: float | None,
    *,
    bounds_mm: tuple[float, ...] | None,
    throat_centre_y_mm: float | None,
) -> OriginShiftDecision:
    """Decide whether to move a placed CAD return back onto its mirror plane.

    A linked return arrives with its throat wherever the CAD link put it. A
    link inserted with ``mesh.vertical_offset`` baked in has its horizontal
    mirror plane at the throat, ``y = offset`` -- and keeps that offset for
    life, whatever the design's offset is changed to later in WG. A link built
    with the throat at the origin has it at ``y = 0``. The native solvers can
    only mirror across coordinate planes, so an offset return used to lose the
    quarter reduction outright -- the exact regression
    ``server/solver/symmetry.py`` was fixed for on the parametric side.

    So the move is read from the returned geometry, not from the design: it is
    the y of the returned throat -- where the anchor's throat axis pierces its
    throat plane (:func:`throat_disc`) -- and it is made only where the
    model's own y midpoint confirms a mirror plane through that throat.
    Folding it into the normalisation puts the solve frame back at the origin,
    where the parametric solve frame has always been (commit 3a3e803), and
    every frame derived from the same matrix -- throat datum, observation
    origin, viewport -- moves with it. A throat already at ``y = 0`` is never
    moved, whatever the body's midpoint or the recorded offset says. The
    design's recorded offset is kept in the record for a reader only.

    ``bounds_mm`` (the normalised model's) is needed only for a throat off
    ``y = 0``; see :func:`throat_is_off_the_mirror_plane`.
    """

    def unmoved(reason: str, midpoint: tuple[float, float, float] | None = None) -> OriginShiftDecision:
        return OriginShiftDecision(
            recorded_offset_mm, throat_centre_y_mm, False, 0.0, reason, midpoint
        )

    if throat_centre_y_mm is None:
        return unmoved("the returned throat's position is not known")
    if not throat_is_off_the_mirror_plane(throat_centre_y_mm):
        return unmoved("the returned throat is already on y = 0")
    if bounds_mm is None:
        raise ValueError("an off-axis throat needs the model's bounds to confirm its mirror plane")
    throat_y = float(throat_centre_y_mm)
    lower = np.asarray(bounds_mm[:3], dtype=float)
    upper = np.asarray(bounds_mm[3:], dtype=float)
    midpoint = 0.5 * float(lower[1] + upper[1])
    diagonal = float(np.linalg.norm(upper - lower))
    tolerance = max(
        VERTICAL_OFFSET_MIDPOINT_TOLERANCE_MM,
        VERTICAL_OFFSET_MIDPOINT_TOLERANCE_REL * diagonal,
    )
    residual = abs(midpoint - throat_y)
    measured = (midpoint, residual, tolerance)
    if residual > tolerance:
        return unmoved(
            f"the returned throat at y = {throat_y:.9g} mm is not the returned "
            f"model's y midpoint {midpoint:.9g} mm",
            measured,
        )
    return OriginShiftDecision(
        recorded_offset_mm,
        throat_centre_y_mm,
        True,
        throat_y,
        "the returned throat is the returned model's y midpoint",
        measured,
    )


def verify_imported_reduced_mesh(
    points_mm: Any,
    triangles: Any,
    *,
    cut_planes: Iterable[str],
) -> dict[str, Any]:
    """The shared reduced-mesh check, as an imported solid is judged.

    ``hornlab_mesher.symmetry.verify_reduced_mesh`` re-reads the cut from the
    mesh that was actually written, by a detector that knows nothing about
    what was cut. An imported reduced domain is a closed solid modulo its cut
    planes, wound outward: a capped plane meshes as a rigid baffle instead of
    a mirror, an off-plane free edge is a hole the mirrored solve radiates
    through, and an inverted component reverses every normal. Each produces a
    wrong answer rather than an error, so none may pass silently.

    Uncut returns are not judged: a full domain has no mirror to be wrong
    about, and an imported open shell (a standalone source sheet, say) is a
    legitimate acoustic surface whose rim is real. The planes the detector
    finds open on a full domain are reported as ``undeclared_open_planes``.
    """

    from hornlab_mesher.symmetry import FAILURE_INVERTED, verify_reduced_mesh

    verdict = verify_reduced_mesh(
        np.asarray(points_mm, dtype=float),
        np.asarray(triangles, dtype=np.int64),
        tuple(str(plane) for plane in cut_planes),
        closed=True,
        expected_volume_sign=1,
        snap_tolerance_mm=SYMMETRY_SNAP_TOLERANCE_MM,
    )
    record = verdict.to_dict()
    if not verdict.cut_planes:
        record["undeclared_open_planes"] = [
            plane for plane in verdict.detected_planes if plane in ("x0", "y0")
        ]
    if FAILURE_INVERTED in verdict.failure_codes:
        # What this mesher can still reduce: a component wound from a source
        # that faces the bore agrees with its parent, which is why the flat
        # throat disc keeps its cut.
        record["remedy"] = "Tag a source face that faces the bore to keep the reduction."
    return record


def gmsh22_triangle_arrays(msh_text: str) -> tuple[np.ndarray, np.ndarray]:
    """Node coordinates and triangle corner rows of an ASCII Gmsh 2.2 artifact.

    The imported solver artifact is always written as ASCII Gmsh 2.2
    (``build_imported_mesh``). A text without a ``$Nodes`` or ``$Elements``
    section holds no surface, and answers empty arrays; anything else that does
    not parse is a ``ValueError``.
    """

    artifact = read_msh(msh_text)
    version = artifact.version
    if version is None:
        raise ValueError("the mesh artifact is not an ASCII Gmsh 2.2 mesh")
    if len(version) < 2 or not version[0].startswith("2.") or version[1] != "0":
        raise ValueError(
            "the mesh artifact is not an ASCII Gmsh 2.2 mesh "
            f"(format {' '.join(version)!r})"
        )
    empty = (np.zeros((0, 3), dtype=float), np.zeros((0, 3), dtype=np.int64))
    nodes, elements = artifact.nodes, artifact.elements
    if nodes is None or elements is None:
        return empty

    def malformed(detail: str) -> ValueError:
        return ValueError(f"the mesh artifact holds malformed Gmsh nodes or elements: {detail}")

    for section in (nodes, elements):
        if section.problem is not None:
            raise malformed(section.problem[1])
        if section is nodes and section.truncated:
            raise malformed("the mesh artifact is missing Gmsh nodes")
    for _row, count, kind in elements.triangle_problems:
        if kind == "short":
            raise malformed("the mesh artifact holds a triangle without three nodes")
        raise malformed("a triangle row holds a field that is not an integer")
    corners = artifact.corner_indices
    if np.any(corners < 0):
        missing = elements.triangle_node_ids[corners < 0][0]
        raise malformed(repr(str(int(missing))))
    points = np.array(nodes.points, dtype=float).reshape(-1, 3)
    if not len(corners):
        return points, empty[1]
    return points, np.array(corners, dtype=np.int64)


def verify_artifact_reduced_orientation(
    msh_text: str, *, cut_planes: Iterable[str]
) -> dict[str, Any]:
    """The reduced-mesh winding check on a stored solver mesh artifact.

    The build judges the arrays it just made. A reduced mesh WG did not just
    build -- one served from the ingestion cache, or named by a stored record
    -- was made under whatever winding rule its build had, and nothing in its
    cache key or its digest says which. This judges it from the bytes the
    solver will read. Raises ``ValueError`` when they do not parse.
    """

    planes = tuple(str(plane) for plane in cut_planes)
    key = (
        hashlib.sha256(msh_text.encode("utf-8")).hexdigest()
        + ":" + canonical_ascii_strict_json(list(planes))
    )
    cached = _artifact_orientations.get(key)
    if cached is not None:
        return cached["orientation"]
    from hornlab_mesher.symmetry import reduced_mesh_orientation

    points, triangles = gmsh22_triangle_arrays(msh_text)
    orientation = reduced_mesh_orientation(points, triangles, planes, expected_volume_sign=1)
    _artifact_orientations.put(key, {"orientation": orientation})
    return orientation


# The same imported artifact is judged by the solve plan, the submission and
# the job's own start, usually in one process. The verdict is a pure function
# of the bytes and the cut planes, so it is kept by their digest; a cache hit
# returns a copy, never the stored verdict.
_artifact_orientations = SolverMeshArtifactCache(max_entries=32, max_bytes=1024 * 1024)


def _reduced_orientation_kwargs() -> dict[str, str]:
    """Ask the mesher to orient a reduced component from its mirrored parent.

    WG meshes solids and orients a full-domain import outward by signed volume,
    so a reduced domain must be wound the same way or it solves a different
    model. ``hornlab_mesher`` revisions without
    ``REDUCED_ORIENTATION_MIRRORED_PARENT`` orient a reduced component from its
    tagged source instead, and invert it when that source faces away from the
    open axis. :func:`verify_imported_reduced_mesh` catches that result, and
    the reduction is discarded rather than solved inverted.
    """

    from hornlab_mesher import step_import

    mode = getattr(step_import, "REDUCED_ORIENTATION_MIRRORED_PARENT", None)
    return {"reduced_orientation": mode} if mode else {}


def polar_grid_from_symmetry(symmetry_report: Mapping[str, Any]) -> dict[str, Any]:
    """Pin full sweeps on rejected planes and one-sided sweeps only on cuts."""

    planes = symmetry_report.get("planes") or {}
    axes: dict[str, dict[str, Any]] = {}
    x_accepted = bool((planes.get("x0") or {}).get("accepted"))
    y_accepted = bool((planes.get("y0") or {}).get("accepted"))
    # Polar one-sidedness follows the transverse mirror planes, not a fictitious
    # front/back polar axis: horizontal <- x0, vertical <- y0, and a diagonal
    # sweep is one-sided only when both transverse mirrors were accepted. z0 has
    # no implication for any observation plane swept by the solver.
    for axis, plane, accepted in (
        ("horizontal", "x0", x_accepted),
        ("vertical", "y0", y_accepted),
        ("diagonal", "x0+y0", x_accepted and y_accepted),
    ):
        axes[axis] = {
            "plane": plane,
            "symmetry_accepted": accepted,
            "minimum_deg": 0.0 if accepted else -180.0,
            "maximum_deg": 180.0,
            "may_widen_not_narrow": True,
        }
    # A plane the CAD author cut before exporting bounds the sweep exactly as
    # one WG cut here does, so the echo names the solved domain rather than the
    # subset of it this preparation happened to remove.
    domain = symmetry_report.get("domain_planes")
    if domain is None:
        domain = symmetry_report.get("cut_planes") or []
    return {"axes": axes, "cut_planes": list(domain)}


def _face_components(gmsh: Any, faces: Iterable[int]) -> int:
    faces = {int(face) for face in faces}
    if not faces:
        return 0
    # Each edge is consumed once. Scanning all remaining faces for every
    # visited face was quadratic for large disconnected surface groups.
    edge_faces: dict[int, set[int]] = {}
    face_edges: dict[int, list[int]] = {}
    for face in faces:
        face_edges[face] = [abs(tag) for dim, tag in
                            gmsh.model.getBoundary([(2, face)], oriented=False) if dim == 1]
        for edge in face_edges[face]:
            edge_faces.setdefault(edge, set()).add(face)
    count = 0
    remaining = set(faces)
    while remaining:
        count += 1
        stack = [remaining.pop()]
        while stack:
            for edge in face_edges[stack.pop()]:
                neighbors = edge_faces.pop(edge, set()) & remaining
                remaining -= neighbors
                stack.extend(neighbors)
    return count


def _restrict_sizing_field(
    gmsh: Any, field: int, surfaces: Sequence[int], *, curves: Sequence[int] = (),
    volumes: Sequence[int] | None = None,
) -> int:
    """Keep a sizing field on its declared mesh entities."""
    restricted = gmsh.model.mesh.field.add("Restrict")
    gmsh.model.mesh.field.setNumber(restricted, "InField", field)
    gmsh.model.mesh.field.setNumbers(restricted, "SurfacesList", surfaces)
    if curves:
        gmsh.model.mesh.field.setNumbers(restricted, "CurvesList", curves)
    if volumes is not None:
        gmsh.model.mesh.field.setNumbers(restricted, "VolumesList", volumes)
    return restricted


def _restricted_surface_size(
    gmsh: Any, surfaces: Sequence[int], size_mm: float, *, volumes: Sequence[int] | None = None,
) -> int:
    """Constant target on these surfaces; infinity elsewhere for the Min field."""
    constant = gmsh.model.mesh.field.add("MathEval")
    gmsh.model.mesh.field.setString(constant, "F", str(size_mm))
    return _restrict_sizing_field(gmsh, constant, surfaces, volumes=volumes)


def _source_size_field(
    gmsh: Any, surfaces: Sequence[int], *, size_min: float, size_max: float, transition_mm: float,
) -> int:
    """Grade from a source target to the exterior ceiling over its transition.

    ``transition_mm`` is the gmsh DistMax grading distance in mm from the source
    to wall sizing, not a target element size.
    """
    distance = gmsh.model.mesh.field.add("Distance")
    gmsh.model.mesh.field.setNumbers(distance, "SurfacesList", surfaces)
    threshold = gmsh.model.mesh.field.add("Threshold")
    for key, value in {
        "InField": distance, "SizeMin": size_min, "SizeMax": size_max,
        "DistMin": 0.0, "DistMax": transition_mm,
    }.items():
        gmsh.model.mesh.field.setNumber(threshold, key, value)
    return threshold


def _surface_group_size_targets(sizes: Mapping[str, Any], group_sizes: Iterable[float]) -> list[float]:
    """Effective exterior targets: groups can coarsen; sources clamp to walls."""
    wall = float(sizes["rigid_size_mm"])
    return [wall, *(min(float(size), wall) for size in sizes["source_size_mm"].values()),
            *map(float, group_sizes)]


def _surface_group_sizing_fields(
    gmsh: Any, *, rigid_sizes: Sequence[tuple[Sequence[int], float]],
    source_sizes: Sequence[tuple[Sequence[int], float]], sizes: Mapping[str, Any],
    size_max_mm: float, surface_only_grading: bool = False,
) -> tuple[list[int], dict[int, float]]:
    """One sizing owner for plain and coupled exteriors with surface groups.

    Memberships must be disjoint and already remapped through OCC operations.
    Shared points use the finer adjacent target. Source grading may refine a
    nearby rigid group, but never caps every coarse group at the wall target.
    """
    fields: list[int] = []
    targets: dict[int, float] = {}
    wall = float(sizes["rigid_size_mm"])
    clamped_sources = [(surfaces, min(float(size), wall)) for surfaces, size in source_sizes]
    for surfaces, size in [*rigid_sizes, *clamped_sources]:
        fields.append(_restricted_surface_size(gmsh, surfaces, size))
        targets.update(dict.fromkeys(surfaces, size))
    point_sizes: dict[int, float] = {}
    for surface, target in targets.items():
        for dim, point in gmsh.model.getBoundary([(2, surface)], recursive=True, oriented=False):
            if dim == 0:
                point_sizes[point] = min(point_sizes.get(point, target), target)
    for point, target in point_sizes.items():
        gmsh.model.mesh.setSize([(0, point)], target)
    for surfaces, size in clamped_sources:
        field = _source_size_field(
            gmsh, surfaces, size_min=size, size_max=size_max_mm,
            transition_mm=float(sizes["transition_mm"]),
        )
        # Coupled air volumes have their own sizing. Exterior source grading
        # must not impose its distant ceiling throughout those volumes.
        if surface_only_grading:
            field = _restrict_sizing_field(gmsh, field, sorted(targets))
        fields.append(field)
    return fields, targets


def _selector_mechanisms(
    selectors: Mapping[str, Any],
    *,
    styled: Mapping[str, list[int]],
    named: Mapping[str, list[int]],
    face_order: Sequence[int],
    ordered_surfaces: Sequence[int],
    requested_appearance_labels: Sequence[str],
    requested_shell_names: Sequence[str],
) -> dict[str, set[int]]:
    """One STEP selector lookup for sources and rigid sizing groups."""

    mechanisms: dict[str, set[int]] = {}
    if selectors.get("appearance_labels"):
        mechanisms["appearance_labels"] = _lookup_faces(
            selectors["appearance_labels"],
            styled,
            requested_labels=requested_appearance_labels,
        )
    if selectors.get("shell_names"):
        mechanisms["shell_names"] = _lookup_faces(
            selectors["shell_names"],
            named,
            requested_labels=requested_shell_names,
        )
    if selectors.get("advanced_face_indices"):
        mechanisms["advanced_face_indices"] = (
            _advanced_face_identifier_surfaces(
                selectors["advanced_face_indices"],
                face_order,
                ordered_surfaces,
            )
        )
    return mechanisms


def _lookup_faces(
    labels: Iterable[str],
    groups: Mapping[str, list[int]],
    *,
    requested_labels: Iterable[str] | None = None,
) -> set[int]:
    """Resolve case-insensitive labels with the legacy guarded port alias."""

    result: set[int] = set()
    folded: dict[str, set[int]] = {}
    labels_by_folded: dict[str, list[str]] = {}
    for raw_label, raw_faces in groups.items():
        label = str(raw_label)
        folded_label = label.casefold()
        faces = {int(face) for face in raw_faces}
        previous = folded.get(folded_label)
        labels_by_folded.setdefault(folded_label, []).append(label)
        if previous is not None and previous != faces:
            raise RoleResolutionError(
                "role resolution: case-insensitive STEP labels collide with "
                "different face sets: "
                f"{labels_by_folded[folded_label]}"
            , user_message='Two source face groups have names that differ only by letter case.', next_step='Give those groups distinct names in CAD, then send the model again.')
        folded[folded_label] = faces
    label_values = tuple(labels)
    selected = {str(label).casefold() for label in label_values}
    requested = {
        str(label).casefold()
        for label in (label_values if requested_labels is None else requested_labels)
    }
    for label in selected:
        matches = folded.get(label)
        if matches is None and label in {"port_exit_l", "port_exit_r"}:
            # The generic label is a fallback only.  If it was explicitly
            # requested it owns its own match and must not satisfy an alias.
            if "port_exit" not in requested:
                matches = folded.get("port_exit")
        result.update(matches or ())
    return result


def _advanced_face_identifier_surfaces(
    identifiers: Iterable[int],
    face_order: Iterable[int],
    ordered_surfaces: Iterable[int],
) -> set[int]:
    """Map checksum-bound STEP ADVANCED_FACE identifiers to OCC surfaces."""

    mapping = {
        int(identifier): int(surface)
        for identifier, surface in zip(face_order, ordered_surfaces, strict=True)
    }
    selected: set[int] = set()
    for raw_identifier in identifiers:
        identifier = int(raw_identifier)
        try:
            selected.add(mapping[identifier])
        except KeyError as exc:
            raise RoleResolutionError(
                "role resolution: advanced_face_indices contains unknown "
                f"STEP ADVANCED_FACE identifier {identifier}; available identifiers "
                f"are {sorted(mapping)}", invalid_selector=True,
            ) from exc
    return selected


def _assert_disjoint_source_claims(
    resolutions: Mapping[str, Mapping[str, Any]],
) -> None:
    owner_by_face: dict[int, str] = {}
    for source_id, resolution in resolutions.items():
        if resolution.get("skipped"):
            continue
        for raw_face in resolution.get("surfaces", ()):
            face = int(raw_face)
            previous = owner_by_face.get(face)
            if previous is not None and previous != source_id:
                raise RoleResolutionError(
                    f"role resolution: sources {previous!r} and {source_id!r} "
                    f"both resolve STEP/OCC face {face}"
                , user_message='Two sources claim the same face.', next_step='In Fusion, open Sources & Mesh… and select separate faces for each source, then send the model.')
            owner_by_face[face] = source_id


def _reconcile_source_paint(
    sources: Iterable[Mapping[str, Any]],
    resolutions: Mapping[str, dict[str, Any]],
    painted_by_source: Mapping[str, set[int]],
    *,
    skipped_source_ids: Iterable[str] = (),
    skipped_paint: Iterable[int] = (),
) -> tuple[set[int], list[dict[str, Any]], list[int]]:
    """Reconcile shared labels only after every live source owns its faces."""

    source_list = list(sources)
    skipped = set(skipped_source_ids)
    _assert_disjoint_source_claims(resolutions)
    claims_by_source = {
        source_id: {int(face) for face in outcome.get("surfaces", ())}
        for source_id, outcome in resolutions.items()
        if not outcome.get("skipped")
    }
    claimed = set().union(*claims_by_source.values()) if claims_by_source else set()
    label_owners: dict[str, set[str]] = {}
    for source in source_list:
        source_id = str(source["id"])
        if source_id in skipped:
            continue
        for label in source["selectors"].get("appearance_labels", ()):
            label_owners.setdefault(str(label).casefold(), set()).add(source_id)

    explained_paint = {int(face) for face in skipped_paint} | claimed
    findings: list[dict[str, Any]] = []
    for source in source_list:
        source_id = str(source["id"])
        outcome = resolutions[source_id]
        linked = source["selectors"].get("linked_throat")
        if linked is None or outcome.get("skipped"):
            continue
        own = claims_by_source[source_id]
        other_claimed = claimed - own
        painted = painted_by_source.get(source_id, set())
        extras = sorted(painted - own - other_claimed)
        outcome["painted"] = bool(own & painted)
        outcome["demoted_painted_surfaces"] = extras
        if extras:
            outcome["method"] = "geometry-overrode-paint"
            findings.append(
                {
                    "kind": "geometry-overrode-paint",
                    "source_id": source_id,
                    "surfaces": extras,
                }
            )
            labels = {
                str(label).casefold()
                for label in source["selectors"].get("appearance_labels", ())
            }
            if labels and all(len(label_owners.get(label, ())) == 1 for label in labels):
                explained_paint.update(extras)
        elif own & painted:
            outcome["method"] = "geometry+paint-corroborated"
        else:
            outcome["method"] = "geometry"
            findings.append({"kind": "source-paint-missing", "source_id": source_id})

    paint_sets = [
        {int(face) for face in faces} for faces in painted_by_source.values()
    ]
    relevant_painted = set().union(
        *paint_sets, {int(face) for face in skipped_paint}
    )
    return claimed, findings, sorted(relevant_painted - explained_paint)


def _post_cut_source_area_record(
    source_id: str,
    *,
    parent_area_mm2: float,
    retained_child_area_mm2: float,
    predicted_retained_fraction: float,
) -> dict[str, float]:
    retained_fraction = (
        retained_child_area_mm2 / parent_area_mm2 if parent_area_mm2 else 0.0
    )
    relative_share_error = (
        abs(retained_fraction - predicted_retained_fraction)
        / predicted_retained_fraction
        if predicted_retained_fraction
        else math.inf
    )
    record = {
        "parent_area_mm2": parent_area_mm2,
        "retained_child_area_mm2": retained_child_area_mm2,
        "retained_fraction": retained_fraction,
        "predicted_retained_fraction": predicted_retained_fraction,
        "relative_share_error": relative_share_error,
    }
    if relative_share_error > AREA_REL_TOLERANCE:
        raise ImportedMeshError(
            f"symmetry: source {source_id!r} retained fraction "
            f"{retained_fraction:.9g} differs from predicted post-cut share "
            f"{predicted_retained_fraction:.9g} by {relative_share_error:.3%}"
        )
    return record


def surface_normal(gmsh: Any, surface: int) -> np.ndarray:
    """A face's unit normal at the middle of its parameter range (zero when gmsh has none)."""
    lower, upper = gmsh.model.getParametrizationBounds(2, surface)
    params = [(float(lower[0]) + float(upper[0])) / 2.0, (float(lower[1]) + float(upper[1])) / 2.0]
    normal = np.asarray(gmsh.model.getNormal(surface, params), dtype=float).reshape(-1, 3)[0]
    length = float(np.linalg.norm(normal))
    return normal / length if length > 0.0 else normal


_physical_name = source_physical_name


def _mesh_arrays(mesh: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    triangles = np.asarray(mesh.cells_dict.get("triangle", []), dtype=np.int64)
    try:
        tags = np.asarray(mesh.cell_data_dict["gmsh:physical"]["triangle"], dtype=np.int32)
    except KeyError as exc:
        raise ImportedMeshError("meshing: imported mesh has no physical tags") from exc
    return np.asarray(mesh.points, dtype=float), triangles, tags


def _tag_areas(points: np.ndarray, triangles: np.ndarray, tags: np.ndarray) -> dict[int, float]:
    """Each physical tag's total triangle area, in the points' units squared."""

    if not len(triangles):
        return {}
    p0, p1, p2 = points[triangles[:, 0]], points[triangles[:, 1]], points[triangles[:, 2]]
    areas = 0.5 * np.linalg.norm(np.cross(p1 - p0, p2 - p0), axis=1)
    return {int(tag): float(areas[tags == tag].sum()) for tag in np.unique(tags)}


#: How far a source's meshed area may move between the reflected raw mesh and
#: the post-processed solver mesh (welding and degenerate-sliver removal only).
REFLECTED_SOURCE_AREA_REL_TOLERANCE = 1.0e-6


def _geometry_fingerprint(geometries: Iterable[Any]) -> str:
    return "sha256:" + hashlib.sha256(
        canonical_ascii_strict_json(
            [
                {"center_mm": list(center), "area_mm2": area}
                for center, area in geometries
            ]
        ).encode("utf-8")
    ).hexdigest()


def _surface_model_bounds_mm(gmsh: Any, surfaces: Iterable[int]) -> tuple[float, ...]:
    boxes = [gmsh.model.getBoundingBox(2, int(surface)) for surface in surfaces]
    if not boxes:
        raise ImportedMeshError("viewport meshing: imported model has no surfaces")
    lower = np.min(np.asarray([box[:3] for box in boxes], dtype=float), axis=0)
    upper = np.max(np.asarray([box[3:] for box in boxes], dtype=float), axis=0)
    return tuple(float(value) for value in np.concatenate((lower, upper)))


OCC_HEALING_OPTIONS = (
    "Geometry.OCCFixDegenerated",
    "Geometry.OCCFixSmallEdges",
    "Geometry.OCCFixSmallFaces",
    "Geometry.OCCSewFaces",
)


def hollow_body_healing_refusal(assembly_path: str | Path) -> str:
    """The refusal text for sewing a file that holds a body with interior voids.

    Written as one place rather than at each call site because it has to state
    two measurements and a remedy, and a refusal that only says "unsupported"
    strands the user in CAD with nothing to try.
    """

    labels = step_void_solid_labels(assembly_path)
    named = ", ".join(labels) if labels else "an unnamed hollow body"
    return (
        f"healing gate: {Path(assembly_path).name} contains a body with interior "
        f"voids ({named}), and the OCC healing ladder cannot repair it without "
        "changing its geometry. Measured with gmsh 4.15.2 on a 40 mm box minus a "
        "fully enclosed r=10 mm sphere: sewing alone dissolves the body, leaving "
        "zero volumes and its faces loose; sewing with Geometry.OCCMakeSolids "
        "rebuilds one volume by filling the void and dropping the inner shell, "
        "turning 59811.21 mm^3 into 64000.00 mm^3 -- the solid box. Neither "
        "result is this body, so neither is offered. Repair the body in CAD so "
        "it meshes without healing, or export it so it does not need healing -- "
        "for example with the cavity opened to the outside, or as separate "
        "bodies. Only the sewing repairs refuse: a hollow body that meshes as "
        "exported is never sewn and never reaches this gate."
    )


def apply_occ_healing_options(
    gmsh: Any,
    options: Iterable[str],
    *,
    declared_solids: int,
    void_solids: int,
    assembly_path: str | Path,
) -> dict[str, int]:
    """Set the OCC healing options for one import, sewing included.

    **Sewing without ``Geometry.OCCMakeSolids`` destroys solids.**
    ``OCCSewFaces`` stitches the faces back into a shell and stops there; OCC
    never re-wraps the result in a solid, so a STEP whose only body is one
    ``MANIFOLD_SOLID_BREP`` imports as zero volumes and one parentless surface
    per face. Measured with gmsh 4.15.2 on a six-faced solid STEP: one volume
    and no orphan surfaces unhealed, zero volumes and six orphan surfaces on
    both the sew rung and the full rung, one volume again with ``OCCMakeSolids``
    alongside. ``OCCMakeSolids`` is the documented other half of the pair -- it
    rebuilds a solid from each closed shell the sewing produced -- so the two
    move together, and this is the single place that decides that.

    What the missing half costs is more than a lost volume. The scope gate then
    reads the faces where the manifest declared one body and refuses with a
    count mismatch the healer manufactured, and because that refusal is raised
    on the healed attempt it *replaces* the mesh failure the healing was called
    in to repair.

    ``declared_solids`` is why the pairing is not unconditional. Rebuilding a
    solid is only ever restoration -- a file that declares no
    ``MANIFOLD_SOLID_BREP`` has no solid to restore, and any volume OCC makes
    there is invention. That is not hypothetical: two exactly coincident
    surface bodies sew into a closed shell, and ``OCCMakeSolids`` turns it into
    a zero-volume solid, after which the same gate counts the sheets once as
    declared surface models and once as a volume nobody exported. Reading the
    file's own solid count costs one text scan and keeps the option to the job
    it is here for.

    ``void_solids`` is the case where *neither* setting is right, so this
    refuses instead of choosing. A ``BREP_WITH_VOIDS`` body is a solid, so
    ``declared_solids`` counts it and the pairing above would duly turn
    ``OCCMakeSolids`` on -- and gmsh 4.15.2 then rebuilds the outer shell into a
    volume, discards the void's shell, and hands back a body of the wrong mass
    with the right entity counts. Measured on a 40 mm box minus a fully enclosed
    r=10 mm sphere: 59811.21 mm^3 unhealed, no volume at all sewn without
    ``OCCMakeSolids``, 64000.00 mm^3 -- the solid box -- sewn with it. The first
    failure is loud and the second is silent, which makes "pick the lesser evil"
    a choice between a lie and a stumble; see
    :func:`hollow_body_healing_refusal`. Only the sewing rungs are affected, so
    a hollow body that meshes as exported still meshes, exactly as before.

    Every option is written on every call, including the ones that are off.
    Gmsh options outlive ``gmsh.clear()`` and the fallback ladder runs several
    attempts in one session, so an unwritten option is the previous rung's.

    An option name this module does not know is a refusal too. Silently
    dropping it read as "applied" to every caller, and the recipe replay in
    :func:`build_imported_viewport_mesh` feeds this function strings out of a
    stored bundle -- exactly the caller a typo can reach without a test seeing
    it.
    """

    selected = {str(value) for value in options}
    unknown = sorted(selected.difference(OCC_HEALING_OPTIONS))
    if unknown:
        raise ImportedMeshError(
            "healing gate: unknown OCC healing option "
            f"{', '.join(unknown)}; this import knows only "
            f"{', '.join(OCC_HEALING_OPTIONS)}"
        )
    applied = {name: int(name in selected) for name in OCC_HEALING_OPTIONS}
    if applied["Geometry.OCCSewFaces"] and int(void_solids) > 0:
        raise ImportedMeshError(hollow_body_healing_refusal(assembly_path))
    applied["Geometry.OCCMakeSolids"] = int(
        bool(applied["Geometry.OCCSewFaces"]) and int(declared_solids) > 0
    )
    for option_name, value in applied.items():
        gmsh.option.setNumber(option_name, value)
    return applied


def tessellated_bounds_mm(
    gmsh: Any, assembly_path: str | Path, normalization: Any
) -> tuple[float, ...]:
    """The bounds of the normalised model, measured on its tessellation.

    OCC's own box for a B-spline face is its control polygon's, padded, and is
    not symmetric for a symmetric body: a mesher-written enclosure horn
    symmetric about ``y = 80`` reads a box midpoint of 77.05 mm that way, and
    90.05 mm wide on one side of ``x = 0`` against 104.01 mm on the other. The
    tessellated box is within the tessellation's deflection of the surface.

    It is measured on a second import in a scratch model, because measuring it
    stores a triangulation on every face, which changes every later OCC box of
    those faces -- the model being meshed keeps its own state.
    """

    current = gmsh.model.getCurrent()
    gmsh.model.add("wgreturn-bounds")
    try:
        imported = _import_occ_root_bodies(gmsh, assembly_path)
        apply_rigid_normalisation(gmsh, imported, normalization)
        previous = gmsh.option.getNumber("Geometry.OCCBoundsUseStl")
        gmsh.option.setNumber("Geometry.OCCBoundsUseStl", 1)
        try:
            return tuple(float(value) for value in gmsh.model.getBoundingBox(-1, -1))
        finally:
            gmsh.option.setNumber("Geometry.OCCBoundsUseStl", previous)
    finally:
        gmsh.model.remove()
        gmsh.model.setCurrent(current)


def _import_occ_root_bodies(gmsh: Any, assembly_path: str | Path) -> list[tuple[int, int]]:
    """Import all STEP topology and return only independently transformable bodies.

    Gmsh's ``highestDimOnly=True`` discards a standalone source sheet whenever
    the same STEP also contains a solid. Importing every dimension preserves
    that interface. The roots are then the volumes plus surfaces that are not
    constituent faces of a volume, so an affine transform is applied exactly
    once to each body.
    """

    return _import_occ_bodies(gmsh, assembly_path, group_bodies=False)[0]


def _import_occ_bodies(
    gmsh: Any, assembly_path: str | Path, *, group_bodies: bool = True,
) -> tuple[list[tuple[int, int]], list[list[tuple[int, int]]]]:
    """Import the STEP once and classify it: its roots and its body groups.

    The roots are :func:`_import_occ_root_bodies`'s and the groups are
    :func:`occ_body_groups`'s, read from **one** adjacency query per surface:
    the query that finds a surface free also returns the curves the grouping
    joins it by. The groups name roots only, never curves, and a rigid move
    keeps every root's tag and every shared curve shared, so they stay true of
    this import until it is cleared. They are never valid for another import.
    """

    imported = gmsh.model.occ.importShapes(str(assembly_path), highestDimOnly=False)
    gmsh.model.occ.synchronize()
    if not imported:
        return [], []
    volumes = [(3, int(tag)) for _dim, tag in gmsh.model.getEntities(3)]
    roots = volumes.copy()
    free_surfaces: list[tuple[tuple[int, int], list[int]]] = []
    for _dim, tag in gmsh.model.getEntities(2):
        parents, curves = gmsh.model.getAdjacencies(2, int(tag))
        if len(parents) == 0:
            root = (2, int(tag))
            roots.append(root)
            if group_bodies:
                free_surfaces.append((root, [int(curve) for curve in curves]))
    return roots, _group_free_surfaces(volumes, free_surfaces) if group_bodies else []


def occ_body_groups(gmsh: Any, roots: Sequence[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """Group transformable roots into the bodies a STEP file declares.

    :func:`_import_occ_root_bodies` answers "what must an affine transform touch
    exactly once", and every face of an open shell is a separate answer to that.
    It is **not** an answer to "how many bodies is this", and the two were the
    same list until a surface body arrived with more than one face in it.

    CAD's own count, in ``wglink_send.count_step_bodies``, is one per
    ``MANIFOLD_SOLID_BREP`` or ``SHELL_BASED_SURFACE_MODEL``; the add-in refuses
    its own export when its inventory disagrees, so the manifest is *known* to
    be counting bodies. A Fusion surface body is exported as
    ``SHELL_BASED_SURFACE_MODEL('name', (#open_shell))`` -- which is what
    ``hornlab_mesher.step_import._parse_named_shell_faces`` is written against --
    and OCC imports that one shell as one free surface per face. A 26-face
    half model therefore arrived here as 26 "bodies" against a manifest
    declaring 1, and the gate refused a file that was correct.

    A solid is one body. Free surfaces are grouped by **shared bounding
    curves**, transitively: two faces of one shell meet along an edge, and two
    separate shells do not. That is what keeps this from being "call every free
    face one body" -- an undeclared second shell shares no curve with the first,
    so it is still a second body and the gate still fires.

    Faces that touch only at a vertex count as separate bodies. That
    over-counts a non-manifold shell rather than under-counting a stray one,
    which is the safe direction for a gate whose job is to refuse surprises.
    """

    volumes = [root for root in roots if root[0] == 3]
    surfaces = [root for root in roots if root[0] == 2]
    return _group_free_surfaces(
        volumes,
        [
            ((dim, int(tag)), [int(curve) for curve in gmsh.model.getAdjacencies(2, int(tag))[1]])
            for dim, tag in surfaces
        ],
    )


def _group_free_surfaces(
    volumes: Sequence[tuple[int, int]],
    free_surfaces: Sequence[tuple[tuple[int, int], Sequence[int]]],
) -> list[list[tuple[int, int]]]:
    """:func:`occ_body_groups` given each free surface's bounding curves."""

    groups: list[list[tuple[int, int]]] = [[volume] for volume in volumes]
    if not free_surfaces:
        return groups
    surfaces = [surface for surface, _curves in free_surfaces]

    parent = {tag: tag for _dim, tag in surfaces}

    def find(tag: int) -> int:
        while parent[tag] != tag:
            parent[tag] = parent[parent[tag]]
            tag = parent[tag]
        return tag

    faces_by_curve: dict[int, list[int]] = {}
    for (_dim, tag), curves in free_surfaces:
        for curve in curves:
            faces_by_curve.setdefault(int(curve), []).append(int(tag))
    for shared in faces_by_curve.values():
        first = find(shared[0])
        for other in shared[1:]:
            root = find(other)
            if root != first:
                parent[root] = first

    by_component: dict[int, list[tuple[int, int]]] = {}
    for dim, tag in surfaces:
        by_component.setdefault(find(int(tag)), []).append((dim, int(tag)))
    groups.extend(by_component.values())
    return groups


def _step_text_without_comments(
    assembly_path: str | Path, *, step_text: str | None = None
) -> str:
    """Read a STEP file with its ``/* */`` comments removed, strings intact.

    Comments and strings are removed before any entity is counted. A body name
    is free text: without this, a part called ``SHELL_BASED_SURFACE_MODEL``
    would add a body, and a commented-out one would too. The two must be
    found in **one** left-to-right pass, which is what the mesher's
    ``strip_step_comments`` does: stripping comments first lets a body *named*
    ``a /* b`` open a comment that swallows the bodies after it.
    """

    from hornlab_mesher.step_text import read_step_text, strip_step_comments

    if step_text is None:
        step_text = read_step_text(Path(assembly_path))
    return strip_step_comments(step_text)


#: The two entity types CAD counts a body by. Deliberately the same rule and
#: the same spelling as the producer's ``wglink_send.count_step_bodies``: this
#: gate compares its result against a number that rule produced, so any
#: difference between them is a disagreement about what a body is.
_STEP_SURFACE_BODY = re.compile(r"\bSHELL_BASED_SURFACE_MODEL\s*\(", re.I)
_STEP_SOLID_BODY = re.compile(r"\bMANIFOLD_SOLID_BREP\s*\(", re.I)
#: A solid with interior voids. In EXPRESS ``brep_with_voids`` is a *subtype of*
#: ``manifold_solid_brep``, and Part 21 writes the most specific type, so a
#: hollow body appears in the file under this spelling and under no other: the
#: rule above does not see it. It is one body -- one closed outer shell, plus
#: one oriented closed shell per void -- and it is counted as one solid body.
#:
#: **Counting it is not the same question as healing it.** This constant answers
#: "how many bodies", :func:`step_void_solid_labels` and the refusal built from
#: it answer "may this file be sewn", and the two must not be collapsed: adding
#: this spelling to :data:`_STEP_SOLID_BODY` alone would turn ``OCCMakeSolids``
#: on for a hollow body and fill its void silently. See
#: :func:`apply_occ_healing_options`.
_STEP_VOID_SOLID_BODY = re.compile(r"\bBREP_WITH_VOIDS\s*\(", re.I)
#: The name a hollow body carries, read from the *unstripped* text on the
#: refusal path only, so the message can say which body it is about.
_STEP_VOID_SOLID_NAMED = re.compile(
    r"\bBREP_WITH_VOIDS\s*\(\s*'((?:''|[^'])*)'", re.I
)


def step_void_solid_labels(assembly_path: str | Path) -> list[str]:
    """Name every ``BREP_WITH_VOIDS`` body in the file, in file order.

    A separate scan from :func:`declared_step_bodies`, and deliberately so: this
    one reads names, which are free text a counter must never trust, and it runs
    only when a refusal is already being written. Nothing gated reads it.

    An unnamed body -- gmsh's own STEP writer emits ``BREP_WITH_VOIDS('',...)``
    -- gets a positional label instead, because "the second hollow body" is
    still something a user can find in CAD and an empty quote is not.
    """

    text = _step_text_without_comments(assembly_path)
    labels: list[str] = []
    for index, name in enumerate(_STEP_VOID_SOLID_NAMED.findall(text), start=1):
        cleaned = name.replace("''", "'").strip()
        labels.append(f"'{cleaned}'" if cleaned else f"unnamed hollow body {index}")
    return labels


def declared_step_bodies(
    assembly_path: str | Path, *, step_text: str | None = None
) -> dict[str, int]:
    """How many bodies the STEP file itself declares, counted by entity.

    **By entity, never by name.** ``parse_named_shell_faces`` is the right tool
    for "which faces belong to the body called X" and the wrong one for "how
    many bodies are there": it skips a model with no name and keys the rest by
    name, so two unnamed models count as none and two models sharing a name
    count as one. A name is not an identity -- the producer's own counter does
    not look at names at all.

    That is not a theoretical gap. Two touching bodies whose boundaries are
    merely *coincident* rather than shared are sewn into one connected
    component by the healing this gate runs, so on such a file the name-keyed
    count and the geometric count are both 1 while the file says 2.

    A hollow solid counts once, under ``solid_breps``, alongside the plain ones:
    ``BREP_WITH_VOIDS`` is a subtype of ``MANIFOLD_SOLID_BREP``, so it *is* a
    solid B-rep body, and a box with a bubble in it is one body to CAD, to the
    manifest, and here. ``void_solids`` is a subset of that total reported
    separately, and it is not a body count -- it is the answer to a different
    question, asked by :func:`apply_occ_healing_options`.

    ``step_text`` is the file's text when the caller has already read it
    (``read_step_text``), so one build reads the file once.
    """

    from hornlab_mesher.step_text import blank_step_strings

    text = blank_step_strings(_step_text_without_comments(assembly_path, step_text=step_text))
    void_solids = len(_STEP_VOID_SOLID_BODY.findall(text))
    return {
        "surface_models": len(_STEP_SURFACE_BODY.findall(text)),
        "solid_breps": len(_STEP_SOLID_BODY.findall(text)) + void_solids,
        "void_solids": void_solids,
    }


def scope_body_count(
    gmsh: Any,
    roots: Sequence[tuple[int, int]],
    *,
    declared: Mapping[str, int],
    groups: Sequence[Sequence[tuple[int, int]]] | None = None,
) -> dict[str, Any]:
    """How many exterior bodies this STEP has, from the file and the geometry.

    Two readings, and the larger wins, because they miss different things.

    * **The file's own inventory** (:func:`declared_step_bodies`) is the
      authority on how many bodies CAD exported, and the only thing that can
      tell two bodies apart when they touch. It is counted by entity, so an
      unnamed or duplicately-named model still counts.
    * **The geometry** (:func:`occ_body_groups`) is the only thing that can see
      a body the file did *not* declare -- a second, disconnected sheet inside
      one declared model.

    Neither is a superset of the other, so the gate takes both. What that
    buys, stated precisely rather than universally: **no body can hide that
    either the file's own body rule or shared-curve connectivity would show.**
    A body that is neither declared separately nor geometrically separable --
    two touching sheets inside one declared model -- reads as one here, and
    reads as one to the producer too, so the two sides still agree, which is
    what this gate compares.

    Volumes get the same treatment for the same reason: OCC reports what it
    managed to import, the file reports what was meant to be there.

    ``groups`` is :func:`_import_occ_bodies`'s grouping of these same roots,
    when the caller holds it; it is read again from the model otherwise.
    """

    if groups is None:
        groups = occ_body_groups(gmsh, roots)
    elif sorted(root for group in groups for root in group) != sorted(roots):
        raise ImportedMeshError("scope gate: body grouping does not match the imported STEP roots")
    volumes = [group for group in groups if any(dim == 3 for dim, _tag in group)]
    surface_components = len(groups) - len(volumes)
    surface_bodies = max(int(declared.get("surface_models", 0)), surface_components)
    solids = max(int(declared.get("solid_breps", 0)), len(volumes))
    return {
        "count": solids + surface_bodies,
        "solids": solids,
        "imported_volumes": len(volumes),
        "declared_surface_models": int(declared.get("surface_models", 0)),
        "declared_solid_breps": int(declared.get("solid_breps", 0)),
        "connected_surface_components": surface_components,
        "surface_bodies": surface_bodies,
    }


def build_imported_viewport_mesh(
    assembly_path: str | Path,
    manifest: Mapping[str, Any],
    recipe: Mapping[str, Any],
    *,
    expected_geometry_hash: str,
    tag_allocation: Mapping[str, Any],
) -> dict[str, Any]:
    """Build one advisory full-domain display mesh in a fresh OCC model.

    This pass deliberately runs after the acoustic artifact is complete. It
    reimports the same STEP with the winning healing options and proves the
    normalized geometry fingerprint before tessellating. Any exception is
    caught by the ingestion caller and can never trigger solver healing.
    """

    try:
        import gmsh
        import meshio
        from hornlab_mesher import OccSurfaceRole
        from hornlab_mesher.step_import import (
            StepFaceGroup,
            StepLabelSelector,
            anchor_surface_order,
            gmsh_surface_geometries,
            gmsh_surface_tags,
            postprocess_mesh,
        )
    except ImportError as exc:
        raise ImportedMeshDependencyError(
            "CAD viewport meshing requires hornlab-waveguide-mesher, gmsh, and meshio"
        ) from exc

    reference = [
        (tuple(float(value) for value in item[0]), float(item[1]))
        for item in recipe.get("surface_order_reference", ())
    ]
    raw_groups = recipe.get("groups_by_tag")
    if not isinstance(raw_groups, Mapping):
        raise ImportedMeshError("viewport meshing: physical-group recipe is missing")

    gmsh.clear()
    try:
        gmsh.model.add("wgreturn-viewport")
        # The recipe records the options the solve was *given*, not the options
        # that were set. ``OCCMakeSolids`` is derived here from the same two
        # inputs the solve derived it from -- the sew flag and the file's own
        # solid count -- so the replay reproduces the solve bit for bit without
        # the recipe format changing and without older bundles replaying
        # differently. The fingerprint check below is what makes that matter:
        # a viewport that healed differently would fail it.
        viewport_bodies = declared_step_bodies(assembly_path)
        apply_occ_healing_options(
            gmsh,
            recipe.get("healing_options", ()),
            declared_solids=viewport_bodies["solid_breps"],
            void_solids=viewport_bodies["void_solids"],
            assembly_path=assembly_path,
        )
        imported = _import_occ_root_bodies(gmsh, assembly_path)
        if not imported:
            raise ImportedMeshError("viewport meshing: assembly STEP contains no OCC geometry")
        # The same calls, on the same recorded recipe, as the solve.
        replay_solver_placement(gmsh, imported, recipe)

        surfaces = gmsh_surface_tags()
        geometries = gmsh_surface_geometries(surfaces)
        observed_hash = _geometry_fingerprint(geometries)
        if observed_hash != expected_geometry_hash:
            raise ImportedMeshError(
                "viewport meshing: normalized geometry fingerprint differs from solve truth"
            )
        ordered_surfaces = (
            anchor_surface_order(surfaces, geometries, reference)
            if reference
            else surfaces
        )

        source_by_id = {str(source["id"]): source for source in manifest["sources"]}
        source_specs = []
        for raw_tag, raw_indices in raw_groups.items():
            tag = int(raw_tag)
            indices = [int(value) for value in raw_indices]
            if any(index < 0 or index >= len(ordered_surfaces) for index in indices):
                raise ImportedMeshError("viewport meshing: physical-group surface index is invalid")
            selected = [int(ordered_surfaces[index]) for index in indices]
            if not selected:
                continue
            gmsh.model.addPhysicalGroup(2, selected, tag)
            if tag == RIGID_TAG:
                gmsh.model.setPhysicalName(2, tag, "wg-import-v1|rigid")
                continue
            tag_entry = tag_allocation["tag_map"].get(str(tag))
            if not isinstance(tag_entry, Mapping) or tag_entry.get("source_id") is None:
                raise ImportedMeshError(f"viewport meshing: unknown physical tag {tag}")
            source_id = str(tag_entry["source_id"])
            source = source_by_id[source_id]
            role = str(source["role"])
            gmsh.model.setPhysicalName(
                2,
                tag,
                _physical_name(tag, source_id, source.get("instance_id"), role),
            )
            source_specs.append(
                StepFaceGroup(
                    source_id,
                    StepLabelSelector(source_id),
                    OccSurfaceRole(role),
                    tag=tag,
                    resolution_mm=0.0,
                )
            )

        bounds_mm = _surface_model_bounds_mm(gmsh, surfaces)
        last_error: Exception | None = None
        for retry in range(IMPORTED_VIEWPORT_MAX_ATTEMPTS):
            settings = imported_viewport_tessellation_settings(bounds_mm, retry=retry)
            try:
                gmsh.model.mesh.clear()
                points = [tag for dim, tag in gmsh.model.getEntities(0) if dim == 0]
                if points:
                    gmsh.model.mesh.setSize(
                        [(0, point) for point in points],
                        float(settings["mesh_size_max_mm"]),
                    )
                gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
                gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 1)
                gmsh.option.setNumber("Mesh.MeshSizeMin", settings["mesh_size_min_mm"])
                gmsh.option.setNumber("Mesh.MeshSizeMax", settings["mesh_size_max_mm"])
                gmsh.option.setNumber(
                    "Mesh.MeshSizeFromCurvature",
                    settings["curvature_segments_per_2pi"],
                )
                gmsh.option.setNumber("Mesh.Algorithm", settings["algorithm"])
                gmsh.option.setNumber("Mesh.SaveAll", 0)
                gmsh.option.setNumber("Mesh.MshFileVersion", 2.2)
                gmsh.option.setNumber("Mesh.Binary", 0)
                gmsh.model.mesh.generate(2)
                with tempfile.TemporaryDirectory(
                    prefix="wg2-imported-viewport-", dir=temporary_directory_root()
                ) as temporary:
                    raw_path = Path(temporary) / "raw.msh"
                    gmsh.write(str(raw_path))
                    raw_mesh = meshio.read(raw_path)
                    processed, repair, topology = postprocess_mesh(
                        raw_mesh,
                        source_specs,
                        symmetry_planes=(),
                        tolerance=5.0e-3,
                    )
                    points_mm, triangles, tags = _mesh_arrays(processed)
                    if len(triangles) > IMPORTED_VIEWPORT_MAX_TRIANGLES:
                        raise ImportedMeshError(
                            "viewport meshing: generated "
                            f"{len(triangles):,} triangles, exceeding the "
                            f"{IMPORTED_VIEWPORT_MAX_TRIANGLES:,} browser ceiling"
                        )
                    if len(triangles) == 0:
                        raise ImportedMeshError("viewport meshing: generated no triangles")
                    processed.points = points_mm * 1.0e-3
                    final_path = Path(temporary) / "viewport.msh"
                    meshio.write(final_path, processed, file_format="gmsh22", binary=False)
                    msh_text = final_path.read_text(encoding="utf-8", errors="replace")
                bounds_min = np.min(points_mm, axis=0) * 1.0e-3
                bounds_max = np.max(points_mm, axis=0) * 1.0e-3
                unique_tags, counts = np.unique(tags, return_counts=True)
                return {
                    "msh_text": msh_text,
                    "stats": {
                        "vertex_count": int(len(points_mm)),
                        "triangle_count": int(len(triangles)),
                        "tag_counts": {
                            str(int(tag)): int(count)
                            for tag, count in zip(unique_tags, counts, strict=True)
                        },
                        "units": "m",
                        "domain": "full",
                        "bounds_m": {
                            "min_x": float(bounds_min[0]),
                            "min_y": float(bounds_min[1]),
                            "min_z": float(bounds_min[2]),
                            "max_x": float(bounds_max[0]),
                            "max_y": float(bounds_max[1]),
                            "max_z": float(bounds_max[2]),
                        },
                    },
                    "metadata": {
                        "purpose": "cad-viewport",
                        "source_geometry_hash": observed_hash,
                        "tessellation": settings,
                        "triangle_ceiling": IMPORTED_VIEWPORT_MAX_TRIANGLES,
                        "attempt_count": retry + 1,
                        "postprocess": repair,
                        "topology": topology,
                    },
                }
            except Exception as exc:
                last_error = exc
        assert last_error is not None
        raise ImportedMeshError(
            f"viewport meshing: all bounded tessellation attempts failed: {last_error}"
        ) from last_error
    finally:
        gmsh.clear()


def _orientation_warnings(repair: Mapping[str, Any]) -> list[str]:
    """Surface any component whose global orientation is still a guess.

    Where the mesher supports it, a symmetry-reduced component is wound from
    its mirrored parent, like the full model (``_reduced_orientation_kwargs``),
    and only one wound within its volume's noise floor reaches the rules
    below. Otherwise it is oriented from its tagged source cap. That
    projection abstains for several reasons, and the mesher answers each
    differently, so a reader cannot tell them apart from one count:

    * **A cap is present but cannot be projected** -- no unique non-cut axis
      (a single-plane cut, or a three-plane octant), or a degenerate net cap
      normal. The mesher asks the throat collar, one cap at a time, requiring
      agreement. That verdict is the acoustic one and needs no warning.
    * **The collar declines too** -- no wall band, a cancelling cap, or a
      reading too near an even split. Only then does the signed volume decide,
      and it answers "outward from the capped region", which is the acoustic
      contract only where the meshed region is the solid.
    * **The volume is within its own noise floor**, so nothing decides and the
      winding ships as imported.
    * **The component carries no source cap at all**, so nothing says which
      side the fluid is on and the mesher declines to guess.

    Nothing else in the pipeline notices an inverted open component, so say so
    rather than shipping a mesh whose source phase may be reversed.

    Read defensively, and note that the counters are not interchangeable across
    pins. Against a mesher older than the collar there is no
    ``bore_alignment_*`` at all and every judged component reports as a volume
    fallback; against a mesher older than the source-less abstention, the
    source-less case reported as a volume fallback too. Each branch below
    therefore says what the mesher *used*, which stays true under every pin,
    rather than why some other oracle was unavailable.
    """

    warnings: list[str] = []
    unresolved = int(repair.get("unresolved_symmetry_components") or 0)
    if unresolved:
        warnings.append(
            f"{unresolved} symmetry-reduced component(s) have no usable orientation "
            "anchor and a signed volume within its own noise floor; their outward "
            "direction was left as imported and may be inverted"
        )
    flipped = int(repair.get("symmetry_volume_fallback_flipped") or 0)
    if flipped:
        warnings.append(
            f"{flipped} symmetry-reduced component(s) were re-oriented from their "
            "signed volume rather than from a source cap; that orients outward, "
            "which is correct only where the meshed region is the solid"
        )
    unjudged = int(repair.get("unjudged_symmetry_no_source") or 0)
    if unjudged:
        warnings.append(
            f"{unjudged} symmetry-reduced component(s) carry no tagged source cap, "
            "so their orientation was left exactly as imported and may be inverted; "
            "check that every source face kept its label through STEP import"
        )
    # Deliberately not warned about: the collar reaching a verdict from the
    # source cap (bore_alignment_kept, bore_alignment_flipped), and a reduced
    # component wound like the full model it mirrors against its source cap's
    # rule (symmetry_source_parent_conflicts, ``_reduced_orientation_kwargs``:
    # a throat plug's rear face, or a collar read on the outside of a solid
    # wall). Each is the right winding, and a warning that says "no action is
    # needed" is how a user learns to ignore warnings. The counts stay in the
    # mesh metadata (``postprocess``) for a developer, are logged here at
    # debug, and ``verify_imported_reduced_mesh`` still judges the winding.
    corrected = int(repair.get("bore_alignment_flipped") or 0)
    conflicts = int(repair.get("symmetry_source_parent_conflicts") or 0)
    if corrected or conflicts:
        logger.debug(
            "imported orientation: %d component(s) re-oriented from their source "
            "cap; %d reduced component(s) wound like their full model against "
            "their source cap (%s)",
            corrected,
            conflicts,
            repair.get("reduced_orientation"),
        )
    return warnings


def _validated_surface_deviation(value: Any) -> float | None:
    """Read the optional per-ingest max-surface-deviation override, in mm."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ImportedMeshError("Max surface deviation needs a size in millimetres. Enter a number in Max surface deviation.")
    number = float(value)
    if not math.isfinite(number):
        raise ImportedMeshError("Max surface deviation is not finite. Enter a finite number in Max surface deviation.")
    if not IMPORTED_SURFACE_DEVIATION_MIN_MM <= number <= IMPORTED_SURFACE_DEVIATION_MAX_MM:
        raise ImportedMeshError(
            "Max surface deviation must be between "
            f"{IMPORTED_SURFACE_DEVIATION_MIN_MM} and {IMPORTED_SURFACE_DEVIATION_MAX_MM} mm. Change Max surface deviation."
        )
    return number


def describe_solver_mesh(
    points_mm: np.ndarray,
    triangles: np.ndarray,
    tags: np.ndarray,
    *,
    frequency: Mapping[str, Any],
    domain_planes: Iterable[str],
    orientation_warnings: Iterable[str] = (),
    mesh_sizes: Mapping[str, Any] | None = None,
    mesh_limit_override: bool = False,
) -> dict[str, Any]:
    """Judge a finished solver mesh and state what is measured on it.

    One path for a mesh WG has just built and for one a replay file carries
    (``server/jobs/mesh_replay.py``): the size limits, the topology check and
    the shared reduced-mesh check, then the ``stats``, ``integrity`` and
    ``symmetry_verification`` a record holds. ``frequency`` is that mesh's
    ``mesh_frequency_validation``. A mesh over a limit or with a broken
    topology raises; a cut that does not verify is reported, for the caller.
    """

    domain_planes = tuple(domain_planes)
    if len(triangles) == 0:
        raise ImportedMeshError("meshing: imported mesh contains no triangles")
    _enforce_artifact_triangle_ceiling(
        int(len(triangles)), mesh_sizes=mesh_sizes, domain_planes=domain_planes,
        mesh_limit_override=mesh_limit_override,
    )
    imported_symmetry = imported_symmetry_from_cut_planes(domain_planes)
    dense = _enforce_dense_solver_memory_ceiling(
        triangles,
        imported_symmetry.quadrants,
        tags=tags,
    )
    integrity = mesh_integrity_report(points_mm * 1.0e-3, triangles, symmetry_plane_axes=tuple(DOMAIN_PLANE_AXIS[plane] for plane in domain_planes if plane in DOMAIN_PLANE_AXIS))
    if not integrity.get("valid"):
        raise ImportedMeshError(
            "meshing: postprocessed imported mesh failed topology integrity checks: "
            f"{integrity}"
        )
    # ``integrity`` deliberately excludes open edges from ``valid`` because
    # an imported open shell is legal; the reduced domain is where an open
    # edge stops being legal, and the shared reduced-mesh check judges it,
    # from the arrays the solver will read.
    verification = verify_imported_reduced_mesh(
        points_mm,
        triangles,
        cut_planes=domain_planes,
    )
    # The integrity report's own count of the same thing, kept in the
    # record beside the check's.
    verification["integrity_off_plane_open_edge_count"] = int(
        integrity.get("off_plane_open_edge_count") or 0
    )
    # Imported geometry is where coincident or interpenetrating faces are
    # most likely: nothing upstream guarantees the CAD was a clean solid.
    # Reported, never fatal -- an import that is otherwise sound should not
    # become unusable, and the same warning channel carries it as for a
    # generated mesh.
    integrity["self_intersection"] = mesh_self_intersection_report(
        points_mm * 1.0e-3, triangles
    )
    # Reported beside the crossing check and with the same disposition, for the
    # same reason: it is a quality signal, not a topology error, and folding it
    # into integrity["valid"] would hard-fail models that solve today. Measured
    # over the archived mesh library, 14 of 52 meshes hold at least one triangle
    # under the threshold -- so a gate here would reject a quarter of the
    # library on the day it landed, exactly as a strict self-intersection
    # default would have.
    integrity["element_quality"] = mesh_element_quality_report(
        points_mm * 1.0e-3, triangles
    )
    bounds_min = np.min(points_mm, axis=0) * 1.0e-3
    bounds_max = np.max(points_mm, axis=0) * 1.0e-3
    unique_tags, counts = np.unique(tags, return_counts=True)
    tag_counts = {str(int(tag)): int(count) for tag, count in zip(unique_tags, counts, strict=True)}
    return {
        "stats": {
            "vertex_count": int(len(points_mm)),
            "triangle_count": int(len(triangles)),
            "tag_counts": tag_counts,
            "units": "m",
            "source": "hornlab_waveguide_mesher_step_import",
            "generated_by": "hornlab-waveguide-mesher",
            "bounds_m": {"min_x": float(bounds_min[0]), "min_y": float(bounds_min[1]), "min_z": float(bounds_min[2]), "max_x": float(bounds_max[0]), "max_y": float(bounds_max[1]), "max_z": float(bounds_max[2])},
            "domain_multiplier": float(dense["domain_multiplier"]),
            "artifact_actual_domain_triangle_limit": MAX_SOLVER_MESH_ARTIFACT_TRIANGLES,
            **_dense_solver_memory_limit_stats(dense["limit"]),
            "dense_solver_memory_estimate_bytes": dense["estimated_bytes"],
            "dense_solver_used_vertex_count": dense["used_vertex_count"],
            "dense_solver_metal_dof_count": dense["metal_dof_count"],
            "dense_solver_metal_estimate_bytes": dense["metal_bytes"],
            "dense_solver_bempp_estimate_bytes": dense["bempp_bytes"],
            "dense_solver_domain_multiplier": dense["domain_multiplier"],
            "dense_solver_metal_bytes_per_dof_squared": dense[
                "metal_bytes_per_dof_squared"
            ],
            "dense_solver_bempp_bytes_per_vertex_squared": dense[
                "bempp_bytes_per_vertex_squared"
            ],
            "dense_solver_aperture_triangle_count": dense[
                "aperture_triangle_count"
            ],
            "warnings": [
                *list(frequency.get("warnings") or []),
                *_self_intersection_warnings(integrity["self_intersection"]),
                *orientation_warnings,
            ],
            "integrity": integrity,
        },
        "integrity": integrity,
        "symmetry_verification": verification,
    }


def build_imported_mesh(
    assembly_path: str | Path,
    manifest: Mapping[str, Any],
    sizes: Mapping[str, Any],
    *,
    skipped_source_ids: Iterable[str] = (),
    options: Mapping[str, Any] | None = None,
    include_viewport_mesh: bool = True,
    deadline: float | None = None,
    known_symmetry_verdicts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build, tag, post-process and inspect one validated CAD-return STEP.

    ``deadline`` (a ``time.monotonic()`` value; the mesh child passes its own)
    bounds the optional reduced retries after a failed reduction, so the
    whole-model fallback is never starved of time.

    ``known_symmetry_verdicts`` are mirror verdicts an earlier build of this
    very geometry recorded (``result["symmetry_verdict_cache"]``: by healing
    options, then plane), whatever its mesh sizes: the mirror test does not
    depend on them, so those planes are not tested again.

    Internal ``options["surface_groups"]`` is an optional list of
    ``{group_id, name, size_mm, selectors, observed}``. Selectors and observed
    use the user-source shape (appearance labels, shell names or STEP face
    indices; face count and areas). G1 supplies this from the validated snapshot.
    Membership is resolved before cutting and inherited by every child face.
    Absent/empty groups retain the legacy field graph and mesh bytes.
    """

    try:
        import gmsh
        import meshio
        from hornlab_mesher import (
            OccAutoCutResult,
            OccSurfaceGroup,
            OccSurfaceRole,
            OccSurfaceSelector,
            Region,
            auto_cut_occ_geometry,
            estimate_mesh_cost,
            estimate_solve_cost,
        )
        from hornlab_mesher.step_import import (
            StepFaceGroup,
            StepLabelSelector,
            StepFaceOrderError,
            advanced_face_order_for_surfaces,
            anchor_surface_order,
            gmsh_surface_geometries,
            gmsh_surface_tags,
            mesh_frequency_validation,
            postprocess_mesh,
            run_occ_healing_fallbacks,
        )
    except ImportError as exc:
        raise ImportedMeshDependencyError(
            "CAD-return ingestion requires hornlab-waveguide-mesher, gmsh, and meshio"
        ) from exc

    source_list = list(manifest["sources"])
    skipped = set(skipped_source_ids)
    declared = {str(source["id"]): source for source in source_list}
    unknown_skips = skipped - set(declared)
    required_skips = {source_id for source_id in skipped if bool(declared[source_id]["required"])}
    if unknown_skips:
        raise ImportedMeshError(f"role resolution: unknown skipped source ids {sorted(unknown_skips)}")
    if required_skips:
        raise ImportedMeshError(f"role resolution: required sources cannot be skipped: {sorted(required_skips)}")
    normalized_sizes = validate_imported_sizes(source_list, sizes, skipped_source_ids=skipped)
    allocation = allocate_imported_tags(source_list, skipped_source_ids=skipped)
    options = dict(options or {})
    surface_groups = options.get("surface_groups")
    if surface_groups is None:
        surface_groups = []
    if not isinstance(surface_groups, list):
        raise ImportedMeshError("surface groups must be a list")
    surface_names: dict[str, str] = {}
    for group in surface_groups:
        if not isinstance(group, Mapping):
            raise ImportedMeshError("surface group must be an object")
        group_id = group.get("group_id")
        size = group.get("size_mm")
        if not isinstance(group_id, str) or not group_id or group_id in surface_names:
            raise ImportedMeshError("surface group ids must be nonempty and unique")
        internal_name = f"surface-group:{group_id}"
        if internal_name in declared:
            raise ImportedMeshError("surface group identity conflicts with a source")
        if type(size) not in (int, float) or not math.isfinite(size) or size <= 0:
            raise ImportedMeshError("surface group size must be finite and positive")
        if not isinstance(group.get("selectors"), Mapping) or not isinstance(group.get("observed"), Mapping):
            raise ImportedMeshError("surface group needs selectors and observed face counts and areas")
        surface_names[group_id] = internal_name
    if surface_groups and options.get("rigid_face_sizes_mm"):
        raise ImportedMeshError("surface groups cannot be combined with native rigid face sizes")
    tessellation = imported_tessellation_settings(
        normalized_sizes,
        deviation_mm=_validated_surface_deviation(options.get("surface_deviation_mm")),
    )
    if surface_groups:
        targets = _surface_group_size_targets(
            normalized_sizes, (group["size_mm"] for group in surface_groups),
        )
        tessellation["mesh_size_max_mm"] = max(targets)
        tessellation["mesh_size_min_mm"] = min(targets) / IMPORTED_CURVATURE_REFINEMENT_LIMIT
    symmetry_mode = str(options.get("symmetry_mode") or "auto")
    if symmetry_mode not in {"auto", "full"}:
        raise ImportedMeshError("symmetry: symmetryMode must be 'auto' or 'full'")
    # Mirror verdicts by healing options, then plane: one geometry, one test.
    verdict_cache: dict[tuple[str, ...], dict[str, Any]] = {}
    # (healing, plane) pairs this build has already used: only their reuse is
    # reported, so a build that found its verdicts in the store records
    # exactly what a build that tested them would.
    seen_planes: set[tuple[tuple[str, ...], str]] = set()
    if known_symmetry_verdicts:
        for healing_key, planes in known_symmetry_verdicts.items():
            verdict_cache[symmetry_verdict_healing(healing_key)] = {
                str(plane): dict(verdict) for plane, verdict in dict(planes).items()
            }
    # The CAD author's declaration that the returned bodies ARE the reduced
    # domain. It is not a request to cut: there is nothing left to remove, and
    # the mesher's own detector correctly declines a plane the model does not
    # straddle. What it changes is the *interpretation* -- these planes are the
    # solver's mirrors -- which is why the two are kept apart everywhere below:
    # ``cut.planes`` is what this preparation removed, ``domain_planes`` is what
    # the solver must mirror, and only the first may predict a halved source
    # area.
    declared_cut_planes = tuple(
        str(plane) for plane in (options.get("declared_cut_planes") or ())
    )
    unsupported = [
        plane for plane in declared_cut_planes if plane not in SUPPORTED_CUT_PLANES
    ]
    if unsupported:
        raise ImportedMeshError(
            "symmetry: declared cut planes may only name "
            f"{', '.join(SUPPORTED_CUT_PLANES)}, got {sorted(unsupported)}"
        )
    if len(set(declared_cut_planes)) != len(declared_cut_planes):
        raise ImportedMeshError("symmetry: declared cut planes must not repeat")
    declared_cut_planes = tuple(
        plane for plane in SUPPORTED_CUT_PLANES if plane in set(declared_cut_planes)
    )
    # Planes read as cut on recorded evidence (M1c-auto) are prepared exactly
    # as declared ones; only the wording of a refusal and the report's plane
    # source differ.
    interpretation = options.get("domain_interpretation")
    interpreted = (
        isinstance(interpretation, Mapping)
        and bool(interpretation.get("applied"))
    )
    recovered = interpreted and isinstance(
        (interpretation or {}).get("recovered"), Mapping
    )
    # Stage 3: the planes of a CAD cut that kept the NEGATIVE side, whose mesh
    # is reflected onto the positive side the solver mirrors
    # (:func:`reflect_triangle_mesh`). Only a plane this preparation mirrors
    # as already cut can be one: a reflection is how that cut is solved.
    reflect_planes = tuple(
        str(plane) for plane in (options.get("reflect_planes") or ())
    )
    if reflect_planes:
        if not interpreted:
            raise ImportedMeshError(
                "symmetry: a mesh is reflected only for a cut WG read from the model"
            )
        stray = [plane for plane in reflect_planes if plane not in declared_cut_planes]
        if stray or len(set(reflect_planes)) != len(reflect_planes):
            raise ImportedMeshError(
                "symmetry: reflection planes must be distinct cut planes, got "
                f"{list(reflect_planes)} for cut planes {list(declared_cut_planes)}"
            )
        reflect_planes = tuple(
            plane for plane in SUPPORTED_CUT_PLANES if plane in set(reflect_planes)
        )
    if declared_cut_planes and symmetry_mode == "full":
        # Forcing the full domain disables WG's cutter; it cannot restore a half
        # the author already removed, so accepting the pair would solve a half
        # model as a whole one.
        raise ImportedMeshError(
            "symmetry: this return is declared already cut on "
            f"{', '.join(declared_cut_planes)}, so the full domain cannot be "
            "forced. Return the whole model from CAD to solve it whole."
        )
    raw_area_drift_overrides = options.get("area_drift_overrides", ())
    if not isinstance(raw_area_drift_overrides, (list, tuple, set, frozenset)):
        raise ImportedMeshError("role resolution: areaDriftOverrides must be an array of source ids")
    area_drift_overrides = {str(source_id) for source_id in raw_area_drift_overrides}
    unknown_area_overrides = area_drift_overrides - set(declared)
    if unknown_area_overrides:
        raise ImportedMeshError(
            "role resolution: areaDriftOverrides names unknown sources "
            f"{sorted(unknown_area_overrides)}"
        )

    instances = list(manifest["instances"])
    instance_by_id = {str(instance["instance_id"]): instance for instance in instances}
    anchor_id = manifest["coordinate_system"].get("solver_anchor_instance_id")
    if anchor_id is None and len(instances) == 1:
        anchor_id = instances[0]["instance_id"]
    # A return with no WG instance has no throat frame of its own: it is meshed
    # in the solver frame its project confirmed (server/cadlink/interpretation/solver_frame.py),
    # the assembly frame as modelled (+z) until then. The one matrix producer is
    # ``spec_matrix``, which the preview reads as well.
    from server.contracts.solver_frame import AS_MODELLED, spec_axis, spec_matrix

    solver_frame = options.get("solver_frame")
    if solver_frame is not None and anchor_id is not None:
        raise ImportedMeshError(
            "normalisation: a solver frame applies only to a return with no WG instance"
        )
    if (
        solver_frame is not None
        and declared_cut_planes
        and options.get("cut_planes_frame") != "solver"
    ):
        # Cut planes are stated in the assembly frame unless the caller turned
        # them into the solver's (``cut_recovery.cut_plane_options``); planes
        # left in CAD terms would mirror the wrong side of a rotated model.
        raise ImportedMeshError(
            "symmetry: the cut planes of a model meshed in a rotated solver frame "
            "must be stated as the solver's mirror planes"
        )
    if reflect_planes and anchor_id is not None:
        # A linked throat is matched against its design's contract in the
        # design's frame; a reflected copy of it is not that throat.
        raise ImportedMeshError(
            "symmetry: only a model authored in CAD is reflected onto its mirrored side"
        )
    try:
        # An axis (contract v1, as earlier releases named it) or a complete
        # frame (v2, which also fixes the roll); ``spec_matrix`` reads both.
        solver_frame_axis = AS_MODELLED if solver_frame is None else spec_axis(solver_frame)
        frame = spec_matrix(AS_MODELLED if solver_frame is None else solver_frame)
    except ValueError as exc:
        raise ImportedMeshError(f"normalisation: {exc}") from exc
    normalization = (
        frame
        if anchor_id is None
        else rigid_inverse(instance_by_id[str(anchor_id)]["assembly_from_link"])
    )
    recorded_offset_mm = recorded_vertical_offset_mm(
        None if anchor_id is None else instance_by_id[str(anchor_id)]
    )
    normalisation_record = {
        "anchor_instance_id": anchor_id,
        "assembly_frame_is_solver_frame": anchor_id is None and solver_frame_axis == AS_MODELLED,
        "matrix": normalization.tolist(),
        "rigid_tolerance": 1.0e-6,
        "post_transform_gate_mm": PLANE_DISTANCE_MM,
    }
    if anchor_id is None and solver_frame_axis != AS_MODELLED:
        # Rotated into the solver frame, so the assembly frame no longer is it.
        # The observation frame every engine reads is the solver's own: +Z from
        # the origin, where the author modelled the throat.
        normalisation_record["anchor_throat_frame"] = {
            "axis": [0.0, 0.0, 1.0],
            "origin_m": [0.0, 0.0, 0.0],
            "u": [1.0, 0.0, 0.0],
            "v": [0.0, 1.0, 0.0],
            "mouth_center_m": [0.0, 0.0, 0.0],
            "source_center_m": [0.0, 0.0, 0.0],
        }

    # The file's own body inventory, read once: the scope gate reads it below,
    # and the healing options read it before the import that the gate then
    # measures. Both readings must come from the same scan of the same file.
    #
    # The file is read once for every text reading this build makes: the body
    # inventory and the named and styled face groups depend only on its bytes,
    # so they are the same for every attempt of the healing ladder and every
    # fallback rebuild. The text itself is not kept: it is up to the size
    # limit of the file, and meshing runs under a memory budget.
    from hornlab_mesher.step_text import (
        parse_named_shell_faces_from_text,
        parse_styled_face_groups_from_text,
        read_step_text,
    )

    step_text = read_step_text(Path(assembly_path))
    declared_bodies = declared_step_bodies(assembly_path, step_text=step_text)
    named_step = parse_named_shell_faces_from_text(step_text)
    styled_step = parse_styled_face_groups_from_text(step_text)
    del step_text

    # The recentre's bounds depend only on the file and the normalisation, so
    # they are measured once -- by the first attempt, the unhealed import --
    # and every rung of the ladder reads the same answer instead of importing
    # the STEP a second time again.
    recentre_bounds: list[tuple[float, ...]] = []

    def anchor_throat_centre_y_mm(applied: np.ndarray) -> float | None:
        """Where the anchor's throat is, in y, in the normalised model."""

        if anchor_id is None:
            return None
        instance = instance_by_id[str(anchor_id)]
        contract = instance.get("source_contract")
        if contract is None:
            return None
        placement = np.asarray(instance["assembly_from_link"], dtype=float)
        try:
            disc = throat_disc(transformed_source_contract(contract, applied @ placement))
        except RoleResolutionError:
            return None
        return float(disc.centre_mm[1])

    def recentre_bounds_mm(throat_centre_y_mm: float | None) -> tuple[float, ...] | None:
        if not throat_is_off_the_mirror_plane(throat_centre_y_mm):
            return None
        if not recentre_bounds:
            recentre_bounds.append(tessellated_bounds_mm(gmsh, assembly_path, normalization))
        return recentre_bounds[0]

    # The unhealed import supplies the topology reference used by the fallback
    # ladder.  Only mesh-generation failure is allowed to enter that ladder.
    def attempt(
        *,
        occ_healing_options: Iterable[str] = (),
        surface_order_reference: list[Any] | None = None,
        wg_cut_candidates: tuple[str, ...] | None = None,
        surface_face_reference: list[int] | None = None,
    ) -> dict[str, Any]:
        gmsh.clear()
        gmsh.model.add("wgreturn-import")
        healing_options = tuple(occ_healing_options)
        apply_occ_healing_options(
            gmsh,
            healing_options,
            declared_solids=declared_bodies["solid_breps"],
            void_solids=declared_bodies["void_solids"],
            assembly_path=assembly_path,
        )
        # Classified once, as imported: the scope gate below reads these groups
        # of this attempt's own roots rather than querying the topology again.
        imported, body_groups = _import_occ_bodies(gmsh, assembly_path)
        if not imported:
            raise ImportedMeshError("STEP import + normalisation: assembly STEP contains no OCC geometry")
        # Rigid moves, never ``affineTransform``: a general affine transform
        # turns the throat plane into a B-spline that role resolution refuses
        # (see :func:`rigid_occ_motion`). The datums below ride the matrix
        # actually applied.
        applied_normalization = apply_rigid_normalisation(gmsh, imported, normalization)
        # The normalisation and the origin shift are the two operations every
        # replay repeats (:func:`replay_solver_placement`). The shift reads the
        # returned throat and, only for a throat off y = 0, the bounds of the
        # normalised model (measured once, above).
        throat_centre_y_mm = anchor_throat_centre_y_mm(applied_normalization)
        origin_shift = resolve_origin_shift(
            recorded_offset_mm,
            bounds_mm=recentre_bounds_mm(throat_centre_y_mm),
            throat_centre_y_mm=throat_centre_y_mm,
        )
        solver_from_assembly = apply_origin_shift(
            gmsh, imported, origin_shift.translation_mm, applied_normalization
        )
        normalisation_record["matrix"] = solver_from_assembly.tolist()
        normalisation_record["vertical_recentre"] = origin_shift.as_record()
        if declared_cut_planes:
            # Overseer condition 3, on the exact CAD curves: nothing crossing
            # a pre-cut mirror plane may meet it at an angle. No declaration,
            # recorded evidence or reading overrides it.
            kinks = asymmetric_section(gmsh, declared_cut_planes)
            if kinks:
                worst = max(kinks, key=lambda item: item["angle_from_normal_deg"])
                raise ImportedMeshError(
                    "symmetry: asymmetric-section: "
                    f"{len(kinks)} curve end(s) meet the cut on {worst['plane'][0]} = 0 at an "
                    f"angle (up to {worst['angle_from_normal_deg']:.1f} degrees from square, at "
                    f"{', '.join(f'{value:.1f}' for value in worst['point_mm'])} mm), so the "
                    "model is not symmetric about it: the cut passes through a driver, port "
                    "or other feature off its centre, and the mirror would build another speaker"
                )
        surfaces = gmsh_surface_tags()
        if surface_face_reference is None:
            # ADVANCED_FACE id of each surface, matched by geometry in the model
            # as placed (normalisation and recentre included). Record order is
            # not gmsh's surface order for every file, so it is never assumed;
            # an ambiguous or failed match refuses the return.
            addressed_faces = sorted(
                {
                    int(identifier)
                    for source in [*source_list, *surface_groups]
                    for identifier in source["selectors"].get("advanced_face_indices", ())
                }
            )
            rigid_size_selectors = options.get("rigid_face_sizes_mm", {})
            if not isinstance(rigid_size_selectors, dict) or any(type(k) is not int for k in rigid_size_selectors):
                raise ImportedMeshError("rigid face sizes must use integer STEP selectors")
            addressed_faces = sorted(set(addressed_faces) | set(rigid_size_selectors))
            try:
                face_order = advanced_face_order_for_surfaces(
                    Path(assembly_path),
                    list(surfaces),
                    model_from_step=solver_from_assembly,
                    addressed_faces=addressed_faces,
                )
            except StepFaceOrderError as exc:
                raise ImportedMeshError(
                    f"STEP import + normalisation: STEP faces cannot be mapped to OCC surfaces: {exc}"
                ) from exc
        else:
            # A healed attempt: its surfaces are re-anchored to the unhealed
            # order below, and healing may have moved the geometry the mapping
            # reads, so the unhealed attempt's mapping is carried over.
            face_order = list(surface_face_reference)
        if len(surfaces) != len(face_order):
            raise ImportedMeshError(
                "STEP import + normalisation: STEP/Gmsh surface count mismatch "
                f"({len(face_order)} ADVANCED_FACE records, {len(surfaces)} OCC surfaces)"
            )
        geometries = gmsh_surface_geometries(surfaces)
        transformed_geometry_hash = _geometry_fingerprint(geometries)
        ordered_surfaces = surfaces
        reanchor_residuals: list[dict[str, Any]] = []
        if surface_order_reference is not None:
            ordered_surfaces = anchor_surface_order(surfaces, geometries, surface_order_reference)
            geometry_by_tag = dict(zip(surfaces, geometries, strict=True))
            for index, (reference_center, reference_area) in enumerate(surface_order_reference):
                tag = ordered_surfaces[index]
                healed_center, healed_area = geometry_by_tag[tag]
                area_rel = abs(float(healed_area) - float(reference_area)) / max(float(reference_area), 1.0e-12)
                centroid_mm = float(np.linalg.norm(np.asarray(healed_center) - np.asarray(reference_center)))
                reanchor_residuals.append(
                    {
                        "reference_index": index,
                        "surface": int(tag),
                        "area_relative_error": area_rel,
                        "centroid_distance_mm": centroid_mm,
                    }
                )
        face_to_surface = dict(zip(face_order, ordered_surfaces, strict=True))
        named = {name: [face_to_surface[face] for face in faces if face in face_to_surface] for name, faces in named_step.items()}
        styled = {name: [face_to_surface[face] for face in faces if face in face_to_surface] for name, faces in styled_step.items()}

        # Bodies, not transformable roots: an open shell is one body however
        # many faces it has, and two shells are two bodies however much they
        # touch. See :func:`scope_body_count` for why both sources are read.
        body_inventory = scope_body_count(
            gmsh, imported, declared=declared_bodies, groups=body_groups
        )
        body_count = int(body_inventory["count"])
        expected_bodies = int(manifest["assembly"]["n_bodies_expected"])
        if body_count != expected_bodies:
            raise ImportedMeshError(
                f"scope gate: STEP contains {body_count} exterior bodies; manifest declares {expected_bodies}"
            )

        transformed_contracts: dict[str, dict[str, Any]] = {}
        for instance in instances:
            contract = instance.get("source_contract")
            if contract is None:
                continue
            placement = np.asarray(instance["assembly_from_link"], dtype=float)
            # Every datum rides the same matrix as the geometry, recentring
            # included: the throat frame is the observation origin, so a datum
            # left at the CAD placement would put the polar origin one vertical
            # offset away from the throat it names.
            transformed_contracts[str(instance["instance_id"])] = transformed_source_contract(
                contract, solver_from_assembly @ placement
            )
        if anchor_id is not None:
            anchor_contract = transformed_contracts.get(str(anchor_id))
            if anchor_contract is None:
                raise ImportedMeshError("STEP import + normalisation: anchor source_contract is missing")
            axis = np.asarray(anchor_contract["axis_direction"], dtype=float)
            axis /= np.linalg.norm(axis)
            reference = np.asarray([1.0, 0.0, 0.0], dtype=float)
            if abs(float(np.dot(reference, axis))) > 0.9:
                reference = np.asarray([0.0, 1.0, 0.0], dtype=float)
            horizontal = reference - float(np.dot(reference, axis)) * axis
            horizontal /= np.linalg.norm(horizontal)
            vertical = np.cross(axis, horizontal)
            # The observation origin is the throat disc's centre, where the
            # axis pierces the throat plane -- not the plane datum's own
            # origin, which on a WGLink return is the link origin projected
            # onto the plane, one vertical offset below the throat.
            #
            # A tilted axis is recorded and flagged rather than refused: the
            # linked-throat face match below still bounds where the throat can
            # be, and refusing here would reject returns that resolve today.
            # The flag uses the declared-cut path's own perpendicularity limit.
            disc = throat_disc(anchor_contract)
            throat_origin_m = disc.centre_mm * 1.0e-3
            tilt_within_limit = disc.axis_tilt_deg <= NORMAL_ANGLE_DEG
            if not tilt_within_limit:
                logger.warning(
                    "CAD return throat axis is %.4g degrees off its throat plane's "
                    "normal (limit %g); the observation origin is where that axis "
                    "pierces the plane",
                    disc.axis_tilt_deg,
                    NORMAL_ANGLE_DEG,
                )
            normalisation_record["anchor_manifest_throat_plane"] = {
                # The plane datum as the CAD app reported it: any point of the
                # plane. WGLink's is the link origin projected onto it, which
                # is not the throat.
                "origin_mm": [float(value) for value in anchor_contract["plane_origin_mm"]],
                "normal": [float(value) for value in anchor_contract["plane_normal"]],
                # The throat frame's origin: where the throat axis pierces this
                # plane (``throat_disc``), not ``origin_mm`` above.
                "throat_centre_mm": [float(value) for value in disc.centre_mm],
                "axis_tilt_deg": disc.axis_tilt_deg,
                "axis_tilt_limit_deg": NORMAL_ANGLE_DEG,
                "axis_tilt_within_limit": tilt_within_limit,
            }
            normalisation_record["anchor_throat_frame"] = {
                "axis": [float(value) for value in axis],
                "origin_m": [float(value) for value in throat_origin_m],
                "u": [float(value) for value in horizontal],
                "v": [float(value) for value in vertical],
                "mouth_center_m": [float(value) for value in throat_origin_m],
                "source_center_m": [float(value) for value in throat_origin_m],
            }

        resolutions: dict[str, dict[str, Any]] = {}
        painted_by_source: dict[str, set[int]] = {}
        skipped_paint: set[int] = set()
        findings: list[dict[str, Any]] = []
        areas = {surface: float(gmsh.model.occ.getMass(2, surface)) for surface in surfaces}
        requested_appearance_labels = [
            label
            for source in [*source_list, *surface_groups]
            for label in source["selectors"].get("appearance_labels", ())
        ]
        requested_shell_names = [
            label
            for source in [*source_list, *surface_groups]
            for label in source["selectors"].get("shell_names", ())
        ]
        for source in source_list:
            source_id = str(source["id"])
            selectors = source["selectors"]
            if source_id in skipped:
                resolutions[source_id] = {"source_id": source_id, "skipped": True, "reason": "explicitly skipped by request"}
                skipped_paint.update(
                    _lookup_faces(
                        selectors.get("appearance_labels", ()),
                        styled,
                        requested_labels=requested_appearance_labels,
                    )
                )
                continue
            linked = selectors.get("linked_throat")
            if linked is not None:
                instance_id = str(linked["instance_id"])
                contract = transformed_contracts.get(instance_id)
                if contract is None:
                    state = instance_by_id[instance_id]["body_evidence"]["local_body_state"]
                    raise RoleResolutionError(
                        f"role resolution: source {source_id!r} has no source_contract; local_body_state={state!r}"
                    )
                plane_origin = np.asarray(contract["plane_origin_mm"], dtype=float)
                plane_normal = np.asarray(contract["plane_normal"], dtype=float)
                plane_normal /= np.linalg.norm(plane_normal)
                axis_origin = np.asarray(contract["axis_origin_mm"], dtype=float)
                axis_direction = np.asarray(contract["axis_direction"], dtype=float)
                axis_direction /= np.linalg.norm(axis_direction)
                # What the declaration does to THIS throat, decided once from
                # the contract's own disc rather than per face. A source that
                # keeps its whole disc -- one whose mirror twin the cut removed
                # -- keeps its full expected area and its full position gate.
                reduction = declared_disc_reduction(contract, declared_cut_planes)
                expected_centroid_offset = np.asarray(
                    reduction.centroid_offset_mm, dtype=float
                )
                measured: list[dict[str, Any]] = []
                for surface in surfaces:
                    center = np.asarray(gmsh.model.occ.getCenterOfMass(2, surface), dtype=float)
                    planar = str(gmsh.model.getType(2, surface)).casefold() == "plane"
                    try:
                        face_normal = surface_normal(gmsh, surface)
                        angle = math.degrees(math.acos(min(1.0, max(-1.0, abs(float(np.dot(face_normal, plane_normal)))))))
                    except Exception:
                        angle = math.inf
                    delta = center - axis_origin
                    lateral = delta - np.dot(delta, axis_direction) * axis_direction
                    # How far the centroid is from where the contract says it
                    # must be. Without a declared cut that place is the axis, so
                    # this is the distance to the axis exactly as before.
                    residual = lateral - expected_centroid_offset
                    face_bbox = tuple(
                        float(value)
                        for value in gmsh.model.getBoundingBox(2, int(surface))
                    )
                    # Measured confirmation, independent of the contract: no
                    # part of a retained face may sit on the removed side of a
                    # declared plane.
                    crosses = any(
                        face_bbox[DOMAIN_PLANE_AXIS[plane]] < -PLANE_DISTANCE_MM
                        for plane in declared_cut_planes
                    )
                    axis_distance = float(np.linalg.norm(residual))
                    candidate = {
                        "face_id": surface,
                        "planar": planar,
                        "plane_distance_mm": abs(float(np.dot(center - plane_origin, plane_normal))),
                        "normal_angle_deg": angle,
                        "centroid_axis_distance_mm": axis_distance,
                        "area_mm2": areas[surface],
                        "retained_area_fraction": reduction.retained_fraction,
                        "expected_centroid_offset_mm": [
                            float(value) for value in expected_centroid_offset
                        ],
                        "crosses_declared_plane": crosses,
                    }
                    candidate["matches"] = geometry_candidate_matches(candidate, contract)
                    if candidate["matches"]:
                        measured.append(candidate)
                painted = _lookup_faces(
                    selectors.get("appearance_labels", ()),
                    styled,
                    requested_labels=requested_appearance_labels,
                )
                painted_by_source[source_id] = painted
                if not measured and instance_id == str(anchor_id):
                    plausible = [
                        {
                            "face_id": surface,
                            "planar": str(gmsh.model.getType(2, surface)).casefold()
                            == "plane",
                            "plane_distance_mm": abs(
                                float(
                                    np.dot(
                                        np.asarray(
                                            gmsh.model.occ.getCenterOfMass(2, surface),
                                            dtype=float,
                                        )
                                        - plane_origin,
                                        plane_normal,
                                    )
                                )
                            ),
                            "area_mm2": areas[surface],
                        }
                        for surface in surfaces
                    ]
                    if plausible:
                        # The same expectation the gate used, so the diagnostic
                        # names the face nearest to what was actually sought.
                        expected_area = (
                            float(contract["expected_disc_area_mm2"])
                            * reduction.retained_fraction
                        )
                        nearest = min(
                            plausible,
                            key=lambda item: (
                                abs(item["area_mm2"] - expected_area) / expected_area,
                                item["plane_distance_mm"],
                            ),
                        )
                        raise ImportedMeshError(
                            "STEP import + normalisation: anchor throat face did not "
                            "resolve after placement; nearest area-compatible face "
                            f"{nearest['face_id']} has plane residual "
                            f"{nearest['plane_distance_mm']:.9g} mm "
                            f"(planar={nearest['planar']})"
                            + (
                                "; this return declares it was already cut on "
                                + ", ".join(declared_cut_planes)
                                + ", so the throat contract is matched against the "
                                "retained fraction of its disc"
                                if declared_cut_planes
                                else ""
                            )
                        )
                outcome = resolve_instance_source(
                    source,
                    measured,
                    (),
                    local_body_state=str(instance_by_id[instance_id]["body_evidence"]["local_body_state"]),
                )
                if instance_id == str(anchor_id):
                    candidate = outcome["candidate"]
                    normalisation_record["anchor_resolved_throat"] = {
                        "source_id": source_id,
                        "surface": int(candidate["face_id"]),
                        "plane_residual_mm": float(candidate["plane_distance_mm"]),
                        "normal_residual_deg": float(candidate["normal_angle_deg"]),
                        "plane_gate_mm": PLANE_DISTANCE_MM,
                        "normal_gate_deg": NORMAL_ANGLE_DEG,
                    }
                    if (
                        float(candidate["plane_distance_mm"]) > PLANE_DISTANCE_MM
                        or float(candidate["normal_angle_deg"]) > NORMAL_ANGLE_DEG
                    ):
                        raise ImportedMeshError(
                            "STEP import + normalisation: resolved anchor throat face "
                            f"{candidate['face_id']} has plane residual "
                            f"{candidate['plane_distance_mm']:.9g} mm and normal residual "
                            f"{candidate['normal_angle_deg']:.9g} deg"
                        )
            else:
                mechanisms = _selector_mechanisms(
                    selectors, styled=styled, named=named, face_order=face_order,
                    ordered_surfaces=ordered_surfaces,
                    requested_appearance_labels=requested_appearance_labels,
                    requested_shell_names=requested_shell_names,
                )
                union = set().union(*mechanisms.values()) if mechanisms else set()
                outcome = resolve_user_source(
                    source,
                    mechanisms,
                    face_areas_mm2=areas,
                    connected_components=_face_components(gmsh, union),
                    vocabulary={"shell_names": named, "appearance_labels": styled},
                    allow_area_drift=source_id in area_drift_overrides,
                )
                painted_by_source[source_id] = set(
                    mechanisms.get("appearance_labels", ())
                )
                if outcome.get("area_drift_overridden"):
                    findings.append(
                        {
                            "kind": "source-area-drift-override",
                            "source_id": source_id,
                            "area_relative_drift": outcome["area_relative_drift"],
                        }
                    )
            resolutions[source_id] = outcome

        claimed, paint_findings, unclaimed = _reconcile_source_paint(
            source_list,
            resolutions,
            painted_by_source,
            skipped_source_ids=skipped,
            skipped_paint=skipped_paint,
        )
        findings.extend(paint_findings)
        if unclaimed:
            raise RoleResolutionError(
                f"role resolution: painted source faces match no declared source: {unclaimed}"
            )

        rigid = sorted(set(surfaces) - claimed)
        surface_order_index = {
            int(surface): index for index, surface in enumerate(ordered_surfaces)
        }
        viewport_groups_by_tag: dict[str, list[int]] = {
            str(RIGID_TAG): [surface_order_index[int(surface)] for surface in rigid]
        }
        for source in source_list:
            source_id = str(source["id"])
            outcome = resolutions.get(source_id) or {}
            if outcome.get("skipped"):
                continue
            source_tag = int(allocation["source_tags"][source_id])
            viewport_groups_by_tag[str(source_tag)] = [
                surface_order_index[int(surface)] for surface in outcome["surfaces"]
            ]
        groups = [
            OccSurfaceGroup("rigid", OccSurfaceSelector(rigid), OccSurfaceRole("rigid"))
        ]
        for source in source_list:
            source_id = str(source["id"])
            outcome = resolutions.get(source_id) or {}
            if outcome.get("skipped"):
                continue
            groups.append(
                OccSurfaceGroup(
                    source_id,
                    OccSurfaceSelector(outcome["surfaces"]),
                    # Symmetry is permitted within one source identity only.
                    # The display role (HF/MF/etc.) is intentionally too broad.
                    OccSurfaceRole(source_id),
                )
            )

        surface_resolutions: dict[str, dict[str, Any]] = {}
        grouped_faces: set[int] = set()
        for group in surface_groups:
            group_id = group["group_id"]
            mechanisms = _selector_mechanisms(
                group["selectors"], styled=styled, named=named, face_order=face_order,
                ordered_surfaces=ordered_surfaces,
                requested_appearance_labels=requested_appearance_labels,
                requested_shell_names=requested_shell_names,
            )
            union = set().union(*mechanisms.values()) if mechanisms else set()
            components = _face_components(gmsh, union)
            # Unlike sources, a wall group can contain any number of disconnected
            # patches. Selector agreement, face count and area gates are shared.
            resolution = resolve_user_source(
                {**group, "id": group_id, "required": True,
                 "expected_connected_components": components},
                mechanisms, face_areas_mm2=areas, connected_components=components,
                vocabulary={"shell_names": named, "appearance_labels": styled},
                selection_kind="surface group",
            )
            selected = set(resolution["surfaces"])
            if selected & claimed:
                raise RoleResolutionError(f"surface group {group_id!r} overlaps a source")
            if selected & grouped_faces:
                raise RoleResolutionError("a face belongs to more than one surface group")
            grouped_faces.update(selected)
            surface_resolutions[group_id] = resolution
            groups.append(OccSurfaceGroup(
                surface_names[group_id], OccSurfaceSelector(sorted(selected)),
                OccSurfaceRole(surface_names[group_id]),
            ))
        if surface_groups:
            groups[0] = OccSurfaceGroup(
                "rigid", OccSurfaceSelector(sorted(set(rigid) - grouped_faces)),
                OccSurfaceRole("rigid"),
            )

        source_bboxes = {
            source_id: {
                int(face): tuple(
                    float(value) for value in gmsh.model.getBoundingBox(2, int(face))
                )
                for face in resolution.get("surfaces", ())
            }
            for source_id, resolution in resolutions.items()
            if not resolution.get("skipped")
        }
        # A model already cut open in CAD (declared, or read so on recorded
        # evidence) is all open surfaces. Its remaining plane is still mirror
        # tested and cut like any other: the smallest model the checks allow
        # (PLAN.md M1c-auto), verified below with the declared planes.
        precut_open_shell = bool(declared_cut_planes) and all(
            dim == 2 for dim, _tag in imported
        )
        if any(dim == 2 for dim, _tag in imported) and not precut_open_shell:
            # A standalone source sheet is an intentionally open acoustic
            # surface. Cutting surface roots independently can weld their
            # edges into another shell and create nonmanifold topology, so
            # these returns preserve the full domain even without volume roots.
            cut = OccAutoCutResult(
                (),
                tuple(groups),
                {},
                {
                    "mode": "auto-cut",
                    "cut_planes": [],
                    "note": "surface root bodies preserve the full domain",
                },
            )
        else:
            # ``wg_cut_candidates`` is set only by the per-plane degrade in
            # :func:`build_imported_mesh`: the planes WG may still cut after a
            # reduced domain failed (``()`` is none). It narrows, never widens.
            # A plane the CAD author already cut is never a candidate.
            base_candidates = tuple(
                p for p in SUPPORTED_CUT_PLANES
                if p not in options.get("fem_rejected_symmetry_planes", ())
                and p not in declared_cut_planes
            ) if symmetry_mode == "auto" else ()
            candidate_planes = tuple(
                p for p in base_candidates
                if wg_cut_candidates is None or p in wg_cut_candidates
            )
            # The mirror verdicts this very geometry (same STEP, placement and
            # healing) already gave in an earlier attempt are not tested again.
            known = verdict_cache.setdefault(tuple(healing_options), {})
            try:
                cut = auto_cut_occ_geometry(
                    groups,
                    planes=candidate_planes,
                    known_verdicts={p: known[p] for p in candidate_planes if p in known},
                    shell_cut=True,
                )
            except RuntimeError as exc:
                # The cutter proves the retained portions survive its cut and
                # refuses otherwise ("OCC cut lost retained portions ..."). That
                # is a failed optimisation, not a bad model: the caller tries
                # fewer planes through the same path as a cut that does not
                # verify. Input errors (ValueError) still propagate.
                if not candidate_planes:
                    raise
                refused_report = getattr(exc, "report", None)
                verdicts = dict((refused_report or {}).get("planes") or {})
                known.update(verdicts)
                seen_planes.update((tuple(healing_options), plane) for plane in candidate_planes)
                raise SymmetryCutRefused(
                    str(exc),
                    planes=getattr(exc, "accepted_planes", candidate_planes),
                    verdicts=verdicts,
                ) from exc
            known.update(dict(cut.report.get("planes") or {}))
            _keep_identity_neutral(cut.report, seen_planes, tuple(healing_options), candidate_planes)
            if wg_cut_candidates is not None or symmetry_mode != "auto":
                # (A forced full domain has always carried the first note.)
                left_out = [
                    plane for plane in base_candidates
                    if plane not in (wg_cut_candidates or ())
                ]
                cut.report["note"] = (
                    "symmetry reduction disabled after the reduced domain "
                    "failed post-mesh verification"
                    if not wg_cut_candidates
                    else ", ".join(left_out) + " left uncut after the reduced domain "
                    "failed post-mesh verification"
                )
        # A declared plane is checked against the MESH, not against the OCC
        # bounding box: a trimmed B-spline's OCC box bounds its control hull,
        # not its surface, and on this repository's own horn fixture that box
        # reaches 7.4 mm past a face that a real CAD cut put exactly on the
        # plane. ``verify_imported_reduced_mesh`` below reads the vertices themselves,
        # which is exact, and the tail of this function refuses on its verdict.
        if declared_cut_planes:
            overlapping = [plane for plane in cut.planes if plane in declared_cut_planes]
            if overlapping:
                # Unreachable while the model really is reduced -- the cutter
                # only accepts a plane the model straddles -- and worth failing
                # loudly rather than halving a half.
                raise ImportedMeshError(
                    "symmetry: WG cut "
                    + ", ".join(overlapping)
                    + " on a return that declares it was already cut there"
                )
        domain_planes = tuple(
            plane
            for plane in SUPPORTED_CUT_PLANES
            if plane in set(declared_cut_planes) | set(cut.planes)
        )
        cut.report["declared_cut_planes"] = list(declared_cut_planes)
        cut.report["domain_planes"] = list(domain_planes)
        if declared_cut_planes:
            # ``polar_grid_from_symmetry`` reads per-plane acceptance, and a
            # declared plane is as much a mirror as a cut one. It is recorded
            # with its own source so the report never claims WG tested it.
            planes_report = dict(cut.report.get("planes") or {})
            for plane in declared_cut_planes:
                planes_report[plane] = {
                    "plane": plane,
                    "accepted": True,
                    "source": (
                        "recovered-from-geometry"
                        if recovered and plane in (interpretation or {}).get("applied", ())
                        else "interpreted-from-evidence"
                        if interpreted and plane in (interpretation or {}).get("applied", ())
                        else "declared-by-cad-author"
                    ),
                    "reflected": plane in reflect_planes,
                    "reason": (
                        "the return declares this plane was cut in CAD; the "
                        "meshed boundary is verified below"
                    ),
                }
            cut.report["planes"] = planes_report
        cut.report["cut_planes"] = list(cut.planes)
        cut_groups = {group.name: list(group.selector.surface_tags) for group in cut.groups}
        cut_area_provenance: dict[str, dict[str, float]] = {}
        for source in source_list:
            source_id = str(source["id"])
            if source_id not in cut_groups:
                continue
            before_area = sum(areas[face] for face in resolutions[source_id]["surfaces"])
            after_area = sum(float(gmsh.model.occ.getMass(2, face)) for face in cut_groups[source_id])
            # A face lying in a cut plane, within the cut's own band (not
            # the wider mirror-matching tolerance), keeps its whole area.
            tolerance = float(cut.report.get("cut_band_step_units") or 0.0)
            predicted_area = 0.0
            for face in resolutions[source_id]["surfaces"]:
                face_fraction = 1.0
                for plane in cut.planes:
                    axis = CUT_PLANE_AXIS[plane]
                    bbox = source_bboxes[source_id][int(face)]
                    coincident = (
                        max(abs(float(bbox[axis])), abs(float(bbox[axis + 3])))
                        <= tolerance
                    )
                    if not coincident:
                        face_fraction *= 0.5
                predicted_area += areas[int(face)] * face_fraction
            predicted_fraction = predicted_area / before_area if before_area else 0.0
            try:
                cut_area_provenance[source_id] = _post_cut_source_area_record(
                    source_id,
                    parent_area_mm2=before_area,
                    retained_child_area_mm2=after_area,
                    predicted_retained_fraction=predicted_fraction,
                )
            except ImportedMeshError as exc:
                if not cut.planes:
                    raise
                # A source that does not keep its share of a cut WG chose (a
                # source a fraction of a millimetre off a plane the mirror test
                # accepted within its slack) fails that cut, not the model:
                # every WG cut is an optimisation, so fewer planes are tried.
                raise SymmetryCutRefused(
                    str(exc), planes=cut.planes,
                    verdicts={plane: verdict for plane, verdict in
                              (cut.report.get("planes") or {}).items() if plane in cut.planes},
                ) from exc

        for group in surface_groups:
            group_id = group["group_id"]
            selected = cut_groups[surface_names[group_id]]
            surface_resolutions[group_id].update({
                "size_mm": float(group["size_mm"]), "retained_surfaces": selected,
                "retained_area_mm2": sum(float(gmsh.model.occ.getMass(2, face)) for face in selected),
            })

        gmsh.model.removePhysicalGroups()
        rigid_surfaces = cut_groups.get("rigid", [])
        if surface_groups:
            rigid_surfaces = sorted(set(rigid_surfaces).union(
                *(cut_groups[surface_names[group["group_id"]]] for group in surface_groups)
            ))
        if rigid_surfaces:
            gmsh.model.addPhysicalGroup(2, rigid_surfaces, RIGID_TAG)
            gmsh.model.setPhysicalName(2, RIGID_TAG, "wg-import-v1|rigid")
        step_specs = []
        for source in source_list:
            source_id = str(source["id"])
            if source_id in skipped or resolutions[source_id].get("skipped"):
                continue
            tag = allocation["source_tags"][source_id]
            selected = cut_groups[source_id]
            gmsh.model.addPhysicalGroup(2, selected, tag)
            gmsh.model.setPhysicalName(
                2,
                tag,
                _physical_name(tag, source_id, source.get("instance_id"), str(source["role"])),
            )
            step_specs.append(
                StepFaceGroup(
                    source_id,
                    StepLabelSelector(source_id),
                    OccSurfaceRole(str(source["role"])),
                    tag=tag,
                    resolution_mm=normalized_sizes["source_size_mm"][source_id],
                )
            )

        fields: list[int] = []
        surface_targets: dict[int, float] = {}
        if surface_groups:
            fields, surface_targets = _surface_group_sizing_fields(
                gmsh,
                rigid_sizes=[(cut_groups["rigid"], normalized_sizes["rigid_size_mm"]), *(
                    (cut_groups[surface_names[group["group_id"]]], float(group["size_mm"]))
                    for group in surface_groups
                )],
                source_sizes=[(cut_groups[spec.name], spec.resolution_mm) for spec in step_specs],
                sizes=normalized_sizes, size_max_mm=tessellation["mesh_size_max_mm"],
            )
        else:
            all_points = [tag for dim, tag in gmsh.model.getEntities(0) if dim == 0]
            if all_points:
                gmsh.model.mesh.setSize([(0, point) for point in all_points], normalized_sizes["rigid_size_mm"])
        # Exact STEP selectors can refine rigid structural faces without
        # promoting them to source roles or refining every planar box face.
        # This internal native adapter option is limited to the full domain;
        # a cut/healed selector must never silently address another surface.
        rigid_face_sizes = options.get("rigid_face_sizes_mm", {})
        if not isinstance(rigid_face_sizes, dict):
            raise ImportedMeshError("rigid face sizes must be a selector/size mapping")
        if rigid_face_sizes and (domain_planes or cut.planes):
            raise ImportedMeshError("rigid face sizes require an unchanged full domain")
        for identifier, size in rigid_face_sizes.items():
            if (type(identifier) is not int or identifier not in face_to_surface
                    or face_to_surface[identifier] not in rigid_surfaces
                    or type(size) not in (int, float) or not math.isfinite(size) or size <= 0):
                raise ImportedMeshError("rigid face size must address a current rigid STEP face with a positive size")
            fields.append(_restricted_surface_size(
                gmsh, [face_to_surface[identifier]], min(size, normalized_sizes["rigid_size_mm"])
            ))
        for spec in step_specs:
            surfaces_for_source = cut_groups[spec.name]
            if options.get("native_source_size_limits", False):
                if options["native_source_size_limits"] is not True or domain_planes or cut.planes:
                    raise ImportedMeshError("native source size limits require an unchanged full domain")
                # Distance fields sample curved surfaces and can report nonzero
                # distance on the very surface they refine. An exact Restrict
                # field binds the native hard limit to its resolved source faces.
                fields.append(_restricted_surface_size(gmsh, surfaces_for_source, spec.resolution_mm))
            if surface_groups:
                continue
            fields.append(_source_size_field(
                gmsh, surfaces_for_source, size_min=spec.resolution_mm,
                size_max=normalized_sizes["rigid_size_mm"], transition_mm=normalized_sizes["transition_mm"],
            ))
        # The sagitta view samples each surface's own parameter grid and never
        # meshes anything -- the throwaway-coarse-mesh route was tried and
        # rejected for making the field depend on absolute position, as
        # ``sagitta_background_view`` explains. It is built here only because
        # the ``PostView`` field has to exist before it can join the Min field
        # below.
        # MEASUREMENT SCAFFOLD, candidate branch only. The two rules have to be
        # meshed and measured through one code path or the comparison is
        # between a pipeline and a memory of a pipeline -- which is how this
        # branch's original table came to describe a variant that had already
        # been thrown away. ``segments`` restores the shipped
        # ``Mesh.MeshSizeFromCurvature`` rule so both can be swept here.
        sizing_rule = str(options.get("sizing_rule") or "sagitta")
        if sizing_rule not in {"sagitta", "segments"}:
            raise ImportedMeshError("mesh.sizingRule must be 'sagitta' or 'segments'")
        if sizing_rule == "sagitta":
            from hornlab_mesher.tessellation import _SAGITTA_GRID_SAMPLES, TessellationError

            try:
                fields += _sagitta_sizing_fields(
                    gmsh,
                    deviation_mm=float(tessellation["surface_deviation_mm"]),
                    size_min_mm=float(tessellation["mesh_size_min_mm"]),
                    size_max_mm=float(tessellation["mesh_size_max_mm"]),
                    samples=int(options.get("sagitta_grid_samples") or _SAGITTA_GRID_SAMPLES),
                )
            except TessellationError as exc:
                raise ImportedMeshError(str(exc)) from exc
        minimum = gmsh.model.mesh.field.add("Min")
        gmsh.model.mesh.field.setNumbers(minimum, "FieldsList", fields)
        gmsh.model.mesh.field.setAsBackgroundMesh(minimum)
        gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
        gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 1)
        gmsh.option.setNumber("Mesh.MeshSizeMin", tessellation["mesh_size_min_mm"])
        gmsh.option.setNumber("Mesh.MeshSizeMax", tessellation["mesh_size_max_mm"])
        gmsh.option.setNumber(
            "Mesh.MeshSizeFromCurvature",
            # Superseded by the sagitta field above, unless the scaffold asked
            # for the shipped rule instead.
            0
            if sizing_rule == "sagitta"
            else int(options.get("curvature_segments") or IMPORTED_CURVATURE_SEGMENTS),
        )
        gmsh.option.setNumber("Mesh.Algorithm", tessellation["algorithm"])

        regions = []
        for surface in rigid_surfaces:
            target = surface_targets[surface] if surface_groups else normalized_sizes["rigid_size_mm"]
            regions.append(Region(float(gmsh.model.occ.getMass(2, surface)), target, label="rigid", role="shadow"))
        for spec in step_specs:
            for surface in cut_groups[spec.name]:
                regions.append(Region(float(gmsh.model.occ.getMass(2, surface)), spec.resolution_mm, label=spec.name, role="source"))
        sizing_cost = estimate_mesh_cost(regions)
        _enforce_premesh_memory(
            sizing_cost.n_triangles, imported_symmetry_from_cut_planes(domain_planes).quadrants,
        )
        mesh_error: Exception | None = None
        try:
            gmsh.model.mesh.generate(2)
        except Exception as exc:  # only this failure is entitled to healing
            mesh_error = exc
        deviation: dict[str, Any] | None = None
        if mesh_error is None:
            deviation = measure_surface_deviation(
                gmsh, triangle_budget=0 if options.get("measure_deviation") else 256,
            )
        state = {
            "surface_deviation": deviation,
            "mesh_generation_error": mesh_error,
            "surface_order_reference": geometries,
            "surface_order": ordered_surfaces,
            "surface_face_order": face_order,
            "reanchor_residuals": reanchor_residuals,
            "role_resolution": resolutions,
            "role_findings": findings,
            "symmetry": cut.report,
            "post_cut_source_areas": cut_area_provenance,
            "source_specs": step_specs,
            "cut_groups": cut_groups,
            "topology_occ": {
                "points": len(gmsh.model.getEntities(0)),
                "curves": len(gmsh.model.getEntities(1)),
                "surfaces": len(gmsh.model.getEntities(2)),
                "volumes": len(gmsh.model.getEntities(3)),
            },
            "transformed_geometry_hash": transformed_geometry_hash,
            "viewport_recipe": {
                "normalisation_matrix": normalization.tolist(),
                # Replayed as a second operation, in this order, so the
                # viewport model is bit-for-bit the model the fingerprint was
                # taken from (:func:`replay_solver_placement`).
                "recentre_translation_mm": list(origin_shift.translation_mm),
                "healing_options": list(healing_options),
                "surface_order_reference": [
                    [list(center), float(area)]
                    for center, area in (surface_order_reference or geometries)
                ],
                "groups_by_tag": viewport_groups_by_tag,
            },
        }
        if surface_groups:
            state["surface_group_resolution"] = surface_resolutions
            # Replay addresses the original ordered faces, before either the
            # exterior cut or the coupled material/air fragmentation.
            state["viewport_recipe"]["surface_sizing_groups"] = {
                group["group_id"]: {
                    "indices": [surface_order_index[face]
                                for face in surface_resolutions[group["group_id"]]["surfaces"]],
                    "size_mm": float(group["size_mm"]),
                } for group in surface_groups
            }
        if mesh_error is not None:
            return state

        with tempfile.TemporaryDirectory(
            prefix="wg2-imported-mesh-", dir=temporary_directory_root()
        ) as temporary:
            raw_path = Path(temporary) / "raw.msh"
            # Named, not left to gmsh: 5.0 writes 4.2 by default, and meshio
            # reads no later than 4.1.
            gmsh.option.setNumber("Mesh.MshFileVersion", 4.1)
            gmsh.write(str(raw_path))
            raw_mesh = meshio.read(raw_path)
            # The kept negative side becomes the positive side the solver
            # mirrors, before anything judges the mesh: every check below --
            # welding, winding, the cut, leaks, orientation, source areas,
            # integrity -- then reads the final solver mesh itself.
            reflection = (
                _reflect_raw_mesh(raw_mesh, reflect_planes) if reflect_planes else None
            )
            processed, repair, topology = postprocess_mesh(
                raw_mesh,
                step_specs,
                symmetry_planes=domain_planes,
                tolerance=5.0e-3,
                symmetry_snap_tolerance=SYMMETRY_SNAP_TOLERANCE_MM,
                **_reduced_orientation_kwargs(),
            )
            points_mm, triangles, tags = _mesh_arrays(processed)
            # The mesher moves any reduced domain it finds on a negative side
            # onto the positive one itself. After WG's own reflection there is
            # none left, so a reflection by the mesher here would be a second,
            # unrecorded one: that is refused rather than solved.
            mesher_reflected = [
                str(axis)
                for axis in (topology.get("axis_normalization") or {}).get("reflected_axes") or []
            ]
            if reflect_planes and mesher_reflected:
                raise ImportedMeshError(
                    "symmetry: the reflected mesh was reflected again across "
                    f"{', '.join(mesher_reflected)} while it was post-processed"
                )
            if reflection is not None:
                reflection["final_tag_areas"] = {
                    str(int(tag)): float(value)
                    for tag, value in _tag_areas(points_mm, triangles, tags).items()
                }
            elif mesher_reflected:
                # A hand-declared negative-side cut the mesher normalised: the
                # same reflection, recorded so the record says it happened.
                reflection = {
                    "implemented": True,
                    "planes": [f"{axis}0" for axis in mesher_reflected],
                    "axes": mesher_reflected,
                    "parity": len(mesher_reflected) % 2,
                    "winding_reversed": bool(len(mesher_reflected) % 2),
                    "by": "mesher-normalisation",
                }
            frequency = mesh_frequency_validation(
                points_mm,
                triangles,
                tags,
                step_specs,
                unit_scale_to_m=1.0e-3,
                requested_max_frequency_hz=None,
                transition_mm=normalized_sizes["transition_mm"],
            )
            processed.points = points_mm * 1.0e-3
            final_path = Path(temporary) / "imported.msh"
            meshio.write(final_path, processed, file_format="gmsh22", binary=False)
            msh_text = final_path.read_text(encoding="utf-8", errors="replace")
        expected_physical_names = {
            RIGID_TAG: "wg-import-v1|rigid",
            **{
                int(allocation["source_tags"][str(source["id"])]): _physical_name(
                    int(allocation["source_tags"][str(source["id"])]),
                    str(source["id"]),
                    source.get("instance_id"),
                    str(source["role"]),
                )
                for source in source_list
                if str(source["id"]) in allocation["source_tags"]
                and not resolutions[str(source["id"])].get("skipped")
            },
        }
        missing_physical_names = {
            tag: name
            for tag, name in expected_physical_names.items()
            if f'"{name}"' not in msh_text
        }
        if missing_physical_names:
            raise ImportedMeshError(
                "meshing: written artifact is missing allocated physical names "
                f"{missing_physical_names}"
            )
        described = describe_solver_mesh(
            points_mm, triangles, tags, frequency=frequency, domain_planes=domain_planes,
            orientation_warnings=_orientation_warnings(repair), mesh_sizes=normalized_sizes,
            mesh_limit_override=(options or {}).get("mesh_limit_override") is True,
        )
        integrity = described["integrity"]
        verification = described["symmetry_verification"]
        verification["declared_cut_planes"] = list(declared_cut_planes)
        if reflection is not None and reflection.get("tag_areas"):
            # Every source keeps its area through the reflection and the
            # post-processing of the reflected mesh: the solve drives exactly
            # the source surface the model had.
            drifted = {
                tag: (areas["before"], reflection["final_tag_areas"].get(tag, 0.0))
                for tag, areas in reflection["tag_areas"].items()
                if int(tag) != RIGID_TAG
                and abs(reflection["final_tag_areas"].get(tag, 0.0) - areas["before"])
                > REFLECTED_SOURCE_AREA_REL_TOLERANCE * max(areas["before"], 1.0e-12)
            }
            reflection["source_areas_preserved"] = not drifted
            if drifted and verification["verified"]:
                verification.update(
                    {
                        "verified": False,
                        "failure_codes": [*verification["failure_codes"], "reflected-source-area"],
                        "reason": "a reflected source did not keep its area: "
                        + ", ".join(
                            f"tag {tag} {before:.6g} -> {after:.6g} mm2"
                            for tag, (before, after) in sorted(drifted.items())
                        ),
                    }
                )
        if reflection is not None:
            reflection.setdefault("by", "wg-mesh-reflection")
        state["reflection"] = reflection
        state["symmetry_verification"] = verification
        # estimate_mesh_cost is an area/h^2 model whose 2.33 constant was
        # validated on the parametric point-grid path, which meshes with
        # curvature sizing OFF. This path runs Mesh.MeshSizeFromCurvature, so
        # the number is a floor rather than a forecast: on a representative
        # return it read 2,825 triangles against 10,252 actual, and 0.128 GB
        # against 2.38 GB -- 3.6x out on triangles and ~19x out on RAM, in the
        # optimistic direction. The mesh already exists by this point, so
        # publish the measured cost beside the floor and mark which is which.
        sizing_estimate = sizing_cost.to_dict()
        sizing_estimate["basis"] = "area-over-h-squared"
        sizing_estimate["curvature_aware"] = False
        sizing_estimate["is_lower_bound"] = True
        sizing_estimate["measured"] = estimate_solve_cost(int(len(triangles))).to_dict()
        state.update(
            {
                "msh_text": msh_text,
                "stats": described["stats"],
                "integrity": integrity,
                "metadata": {
                    "surface_deviation": state["surface_deviation"],
                    "surface_deviation_mm": tessellation["surface_deviation_mm"],
                    "element_shape": integrity["element_quality"],
                    "tag_namespace": TAG_NAMESPACE,
                    "tag_map": allocation["tag_map"],
                    "postprocess": repair,
                    "topology": topology,
                    "mesh_frequency_validation": frequency,
                    "occ_tessellation": tessellation,
                },
                "sizing_estimate": sizing_estimate,
            }
        )
        return state

    def build(
        *, wg_cut_candidates: tuple[str, ...] | None = None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        unhealed_faces: list[int] | None = None

        def run(**kwargs: Any) -> dict[str, Any]:
            if kwargs.get("surface_order_reference") is not None:
                kwargs["surface_face_reference"] = unhealed_faces
            return attempt(wg_cut_candidates=wg_cut_candidates, **kwargs)

        unhealed = run()
        unhealed_faces = list(unhealed["surface_face_order"])
        if unhealed.get("mesh_generation_error") is None:
            return unhealed, {
                "attempted": False,
                "performed": False,
                "mode": "none",
                "trigger": "unhealed-mesh-succeeded",
                "options": [],
                "original_mesh_error": None,
                "rejected_attempts": [],
                "topology_before": unhealed["topology_occ"],
                "topology_after": unhealed["topology_occ"],
                "selector_reanchor": {"required": False, "matched_surfaces": len(unhealed["surface_order"]), "max_area_relative_error": 0.0, "max_centroid_distance_mm": 0.0, "residuals": [], "gates": {"area_rel": 0.02, "centroid_mm": 5.0}},
                "roles_became_ambiguous": [],
            }
        original = unhealed["mesh_generation_error"]
        healed, mode, rejected_attempts = run_occ_healing_fallbacks(
            run,
            original_mesh_error=original,
            original_traceback=original.__traceback__,
            surface_order_reference=unhealed["surface_order_reference"],
        )
        # The options the winning attempt was actually given, read back off that
        # attempt. This was a hardcoded copy of the ladder's rung table, which
        # would have gone on reporting the old options the day a rung changed --
        # and the report is what the viewport replay and the finding are built
        # from, so a stale copy here misreports twice.
        mode_options = list(healed["viewport_recipe"]["healing_options"])
        return healed, {
            "attempted": True,
            "performed": True,
            "mode": mode,
            "trigger": "unhealed-mesh-failed",
            "options": mode_options,
            "original_mesh_error": str(original),
            "rejected_attempts": rejected_attempts,
            "topology_before": unhealed["topology_occ"],
            "topology_after": healed["topology_occ"],
            "selector_reanchor": {
                "required": True,
                "matched_surfaces": len(healed["surface_order"]),
                "max_area_relative_error": max((item["area_relative_error"] for item in healed["reanchor_residuals"]), default=0.0),
                "max_centroid_distance_mm": max((item["centroid_distance_mm"] for item in healed["reanchor_residuals"]), default=0.0),
                "residuals": healed["reanchor_residuals"],
                "gates": {"area_rel": 0.02, "centroid_mm": 5.0},
            },
            "roles_became_ambiguous": [],
        }

    # A reduced domain the mesh does not confirm is re-meshed with fewer WG
    # cuts rather than refused: every plane WG cut is an optimisation, and the
    # full domain is always solvable and always right. Only WG's own cuts are
    # given up, one plane at a time where the check names one
    # (:func:`degrade_wg_cut_candidates`); a plane the CAD author cut is never
    # dropped (the model's other half is not in the STEP), and its failure is
    # refused below. Each attempt is a fresh OCC import (``attempt`` clears
    # gmsh), so no half-cut state carries over. The finding says what was
    # given up and why (``server/cadlink/intake/ingest.py``).
    declared = tuple(declared_cut_planes)
    attempts: list[dict[str, Any]] = []
    first_rejection: dict[str, Any] | None = None
    first_domain_planes = 0
    # Every mirror verdict any attempt reached, the earliest per plane: the
    # record states what was known about each plane, whichever attempt knew it.
    seen_verdicts: dict[str, Any] = {}
    pending: list[tuple[str, ...] | None] = [None]
    # The degrade order is planned once, from the first failure, and then
    # only walked: a later failure never re-plans (that bounds the attempts).
    planned = False
    longest_build_s = 0.0
    result: dict[str, Any] | None = None
    while pending:
        wg_candidates = pending.pop(0)
        if wg_candidates and deadline is not None and longest_build_s > 0.0:
            # An optional reduced retry runs only while the time left covers it
            # and, after it, the whole model: a half retry is about twice a
            # quarter build and the whole model about 2**planes times one, so a
            # quarter needs 2 + 4 = 6 quarter builds of time left. Otherwise
            # the whole model is meshed now.
            needed = longest_build_s * (2 + 2 ** max(first_domain_planes, 1))
            if deadline - time.monotonic() < needed:
                for skipped in [wg_candidates, *(item for item in pending if item)]:
                    attempts.append(
                        {"wg_cut_planes": list(skipped), "outcome": "skipped-for-time",
                         "reason": "not enough of the meshing time left to try it and then "
                         "mesh the whole model", "failure_codes": [], "failed_planes": []}
                    )
                pending = [()]
                continue
        started = time.monotonic()
        try:
            result, healing = build(wg_cut_candidates=wg_candidates)
        except SymmetryCutRefused as refused:
            longest_build_s = max(longest_build_s, time.monotonic() - started)
            # The cutter could not keep every retained portion of the model:
            # a failed optimisation, judged like an unverified cut.
            for plane, verdict in refused.verdicts.items():
                seen_verdicts.setdefault(plane, verdict)
            refused_planes = tuple(plane for plane in refused.planes if plane not in declared)
            attempts.append(
                {
                    "wg_cut_planes": list(refused_planes),
                    "outcome": "cut-refused",
                    "reason": f"cut-refused: {refused}",
                    "failure_codes": ["cut-refused"],
                    "failed_planes": [],
                }
            )
            if not planned:
                planned = True
                first_domain_planes = len(refused_planes) + len(declared)
                pending = degrade_wg_cut_candidates(refused_planes)
            continue
        longest_build_s = max(longest_build_s, time.monotonic() - started)
        verification = result.get("symmetry_verification")
        for plane, verdict in ((result.get("symmetry") or {}).get("planes") or {}).items():
            if plane not in declared:
                seen_verdicts.setdefault(plane, verdict)
        wg_cut = tuple(str(plane) for plane in (result.get("symmetry") or {}).get("cut_planes") or ())
        if (
            symmetry_mode != "auto"
            or not isinstance(verification, Mapping)
            or verification.get("verified", True)
            or not wg_cut
        ):
            break
        failed = tuple(str(plane) for plane in verification.get("failed_planes") or ())
        attempts.append(
            {
                "wg_cut_planes": list(wg_cut),
                "outcome": "unverified",
                "reason": verification.get("reason"),
                "failure_codes": list(verification.get("failure_codes") or []),
                "failed_planes": list(failed),
            }
        )
        if any(plane in declared for plane in failed):
            # The check names a plane the CAD author cut: giving up WG's own
            # cuts cannot mend it, so the refusal below is reached directly.
            break
        if first_rejection is None:
            first_rejection = dict(verification)
        if not planned:
            planned = True
            first_domain_planes = len(verification.get("cut_planes") or ())
            pending = degrade_wg_cut_candidates(
                wg_cut, tuple(plane for plane in failed if plane in wg_cut)
            )
        result = None
    if result is None:
        # Unreachable: the last candidate is always ``()``, which cuts nothing
        # and so can be neither refused by the cutter nor degraded further.
        raise ImportedMeshError("symmetry: no symmetry attempt produced a mesh")
    # Which symmetry rules built this record: a replay reads it to tell a
    # package of this build from one exported before it.
    result["symmetry"]["symmetry_rules"] = SYMMETRY_RULES
    if any(verdict_cache.values()):
        # For the caller's geometry-keyed cache; never part of the record.
        result["symmetry_verdict_cache"] = {
            symmetry_verdict_healing_key(healing): dict(planes)
            for healing, planes in verdict_cache.items() if planes
        }
    if attempts:
        final_cut = [str(plane) for plane in (result.get("symmetry") or {}).get("cut_planes") or []]
        attempts.append({"wg_cut_planes": final_cut, "outcome": "kept"})
        tried = {
            outcome: [
                plane for plane in SUPPORTED_CUT_PLANES
                if plane not in final_cut
                and any(plane in item["wg_cut_planes"] for item in attempts if item["outcome"] == outcome)
            ]
            for outcome in ("unverified", "cut-refused")
        }
        rejected = first_rejection or {}
        result["symmetry_verification"] = {
            **result.get("symmetry_verification", {}),
            "fallback": {
                "reason": attempts[0]["reason"],
                # Every WG plane a reduced mesh was built with and then failed
                # its check, and every plane only a refused cut was for: across
                # all attempts, not only the first.
                "rejected_cut_planes": tried["unverified"],
                "refused_cut_planes": [
                    plane for plane in tried["cut-refused"] if plane not in tried["unverified"]
                ],
                "kept_cut_planes": final_cut,
                "detected_planes": (
                    list(rejected.get("detected_planes") or [])
                    if first_rejection is not None
                    else list(tried["cut-refused"])
                ),
                "capped_planes": list(rejected.get("capped_planes") or []),
                "off_plane_free_edge_count": rejected.get("off_plane_free_edge_count"),
                "off_plane_free_edge_samples": list(
                    rejected.get("off_plane_free_edge_samples") or []
                ),
                "remedy": rejected.get("remedy"),
                "reduced_orientation": rejected.get("reduced_orientation"),
                "plane_verdicts": {
                    plane: seen_verdicts[plane]
                    for plane in SUPPORTED_CUT_PLANES if plane in seen_verdicts
                },
                "attempts": attempts,
            },
        }
    solved_planes = set((result.get("symmetry") or {}).get("domain_planes") or [])
    if not set(declared) <= solved_planes:
        raise ImportedMeshError(
            "symmetry: a plane the return declares was cut in CAD is missing from the "
            f"solved domain ({sorted(set(declared) - solved_planes)})"
        )
    # A declared reduced domain has no full-domain version to fall back to: the
    # missing half is not in the STEP. Meshing what arrived and solving it as a
    # whole model would answer a different question, so this refuses instead --
    # the one case where the fallback above is the wrong kindness.
    verification = result.get("symmetry_verification")
    if (
        declared_cut_planes
        and isinstance(verification, Mapping)
        and not verification.get("verified", True)
    ):
        if interpreted:
            # Read as cut on recorded evidence rather than declared: the caller
            # (``domain_interpretation``) words the refusal for its evidence.
            raise ImportedMeshError(
                "symmetry: the meshed boundary denies the cut on "
                + ", ".join(declared_cut_planes)
                + f": {verification.get('reason')}"
            )
        raise ImportedMeshError(
            "symmetry: this return declares it was already cut on "
            + ", ".join(declared_cut_planes)
            + f", but the meshed boundary denies it: {verification.get('reason')}. "
            + (
                f"{verification['remedy']} Or return the whole model."
                if verification.get("remedy")
                else "Leave the cut faces open and free of other holes, or return "
                "the whole model."
            )
        )
    result["symmetry"]["requested_mode"] = symmetry_mode
    result["symmetry"]["declared_cut_planes"] = list(declared_cut_planes)
    result["symmetry"]["reflected_planes"] = list(
        (result.get("reflection") or {}).get("planes") or []
    )
    result.setdefault("reflection", None)
    result.pop("mesh_generation_error", None)
    result.pop("surface_order_reference", None)
    result.pop("surface_order", None)
    result.pop("surface_face_order", None)
    result.pop("reanchor_residuals", None)
    result.pop("source_specs", None)
    result.pop("cut_groups", None)
    result["normalisation"] = normalisation_record
    result["tag_allocation"] = allocation
    result["healing"] = healing
    result["polar_grid_derivation"] = polar_grid_from_symmetry(result["symmetry"])
    if include_viewport_mesh:
        try:
            viewport = build_imported_viewport_mesh(
                assembly_path,
                manifest,
                result["viewport_recipe"],
                expected_geometry_hash=str(result["transformed_geometry_hash"]),
                tag_allocation=allocation,
            )
            result["viewport_msh_text"] = viewport["msh_text"]
            result["viewport_mesh"] = {
                "available": True,
                "stats": viewport["stats"],
                "metadata": viewport["metadata"],
            }
        except Exception as exc:
            result["viewport_mesh"] = {
                "available": False,
                "reason": f"{type(exc).__name__}: {exc}",
            }
    return result


__all__ = [
    "FIRST_SOURCE_TAG",
    "ImportedMeshError",
    "ImportedMeshDependencyError",
    "OriginShiftDecision",
    "RoleResolutionError",
    "SolverPlacement",
    "TAG_NAMESPACE",
    "allocate_imported_tags",
    "apply_origin_shift",
    "apply_rigid_normalisation",
    "build_imported_mesh",
    "build_imported_viewport_mesh",
    "degrade_wg_cut_candidates",
    "geometry_candidate_matches",
    "verify_imported_reduced_mesh",
    "imported_viewport_tessellation_settings",
    "origin_shift_translation_mm",
    "polar_grid_from_symmetry",
    "replay_solver_placement",
    "resolve_instance_source",
    "resolve_origin_shift",
    "resolve_user_source",
    "rigid_inverse",
    "rigid_occ_motion",
    "surface_normal",
    "validate_imported_sizes",
]

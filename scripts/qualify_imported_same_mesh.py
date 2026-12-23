"""Same-mesh qualification of imported CAD solving across the engines.

One verified record -- the same mesh, source tags, anchor frame, excitation and
frequencies -- goes to every engine that can run here, and the complex
per-channel responses and channel sums are compared at every observation point
(the horizontal, vertical and diagonal polar cuts and the DI sphere), never
magnitudes alone. Every engine is judged against analytic references at fixed
ceilings, chosen from a recorded Metal refinement ladder, and must converge at
a least order. Normal-motion same-mesh tolerances follow from those ceilings;
the axial threshold is an explicitly empirical regression threshold. All are
fixed independently of what the engines under test return in the current run.

Run it on a host with Metal and a provisioned BEAT CPU runtime:

    python scripts/qualify_imported_same_mesh.py --json results.json --markdown report.md

Metal and BEAT CPU are the minimum pair; a run that must also cover another
engine names it with ``--require`` (repeatable) and fails if it is unavailable:

    python scripts/qualify_imported_same_mesh.py --require beat-metal

BEMPP joins every fixture only on an OpenCL device; its numba backend is
never used here.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import sys
import time
from typing import Any, Callable, Mapping, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.jobs.models import SolveRequest  # noqa: E402
from server.mesh.imported import polar_grid_from_symmetry  # noqa: E402
from server.solver.combine import deserialize_channel_bases  # noqa: E402
from server.solver.imported import config_supports_source_axes, mesh_text_sha256  # noqa: E402

#: Air properties used by this qualification for every engine.
AIR_DENSITY = 1.2041
SOUND_SPEED = 343.0
OBSERVATION_DISTANCE_M = 2.0
SPHERE_RADIUS_M = 0.1

#: Solved frequencies. ka runs 0.18 to 2.7 on the 0.1 m sphere; 1715 Hz is its
#: first interior Dirichlet resonance (ka = pi), where the two formulations are
#: expected to part.
FREQUENCIES_HZ = (100.0, 300.0, 700.0, 1200.0, 1500.0)

#: (polar rings, azimuthal points) for the refinement ladder. Every density has
#: meridians on x = 0 and y = 0 and an equator, so the same sphere can be split
#: into hemispheres or cut to a half or a quarter on exact planes.
LADDER = ((8, 16), (16, 32), (32, 64))
REFERENCE_LEVEL = 1

#: Fixed ceilings on the complex error against the analytic answer, per body
#: and ladder level (224, 960 and 3,968 triangles): 1.5x the recorded Metal
#: ladder, rounded up to two significant figures. The recorded worst error
#: over every point and frequency (docs/validation/2026-09, WG 4dca8d33):
#:
#:     Metal pulsating    5.08e-02  1.24e-02  5.61e-03  ->  7.7e-02  1.9e-02  8.5e-03
#:     BEAT pulsating     5.41e-02  1.35e-02  3.36e-03     (0.70, 0.71, 0.40 of it)
#:
#: Single precision needs almost none of the headroom: an engine against
#: itself differs by at most 7.0e-5 (BEAT) and 8.0e-6 (Metal), under 1 % of the
#: smallest ceiling. The headroom is for a second engine on the same mesh --
#: BEAT read 1.07x Metal at L0 -- and for the next engine to be qualified.
#: Nothing an engine returns moves a ceiling, so an engine that is wrong
#: everywhere fails here, where it used to widen its own same-mesh tolerance.
ANALYTIC_CEILINGS: dict[str, tuple[float, ...]] = {
    "pulsating": (7.7e-2, 1.9e-2, 8.5e-3),
}

#: The least order in element size (the longest edge) at which an engine's
#: worst analytic error must fall from the coarsest ladder sphere to the
#: finest, whose edges are 3.9x shorter. The recorded ladder reads 1.62
#: (Metal, pulsating: its complex-wavenumber error levels off near 5e-3) and
#: 2.04 (BEAT). An error that does not fall
#: with the mesh -- a sign, a gain, a wrong constant -- reads about 0.
MINIMUM_ORDER = 1.0

#: The same-mesh tolerance per level, from the ceilings alone: two engines
#: that each meet the ceiling C are within 2C of each other on that body (the
#: triangle inequality), C the larger body's ceiling at that level. At the
#: reference level, where the same-mesh fixtures run, it is 5.4e-2. Recorded
#: as fixed values: the larger ceiling came from the oscillating sphere, a
#: rigid axial motion that has been removed, and dropping that body must not
#: tighten what was qualified against it.
SAME_MESH_TOLERANCE: tuple[float, ...] = (2.2e-1, 5.4e-2, 1.7e-2)

#: BEAT Metal against BEAT CPU on one record. They run the same Julia solver
#: and formulation in Float32, so unlike two different solvers they differ only
#: by single-precision noise, and the bound is far tighter than the analytic
#: ceilings. Measured at af6c05d6 on an Apple Silicon host: worst relative
#: error 8.3e-5 (hemispheres, per channel and sum), 9.2e-5 (off-axis cap),
#: 3.55e-4 (cap impedance) and 6.26e-4 (horn quarter return). 2e-3 keeps about
#: three times the headroom over the worst and is 25 times tighter than
#: ``SAME_MESH_TOLERANCE[1]``, so a GPU-specific error at the 1e-2 level fails.
BEAT_METAL_VS_CPU_TOLERANCE = 2.0e-3


def pair_tolerance(a: str, b: str, default: float) -> float:
    """The same-mesh bound for one engine pair: tighter for BEAT Metal vs CPU."""

    if {a, b} == {"beat-metal", "beat-cpu"}:
        return BEAT_METAL_VS_CPU_TOLERANCE
    return default


# ---------------------------------------------------------------- geometry


def uv_sphere(radius: float, rings: int, segments: int) -> tuple[np.ndarray, np.ndarray]:
    """A latitude-longitude sphere, outward wound, poles as fans."""

    if rings % 2 or segments % 4:
        raise ValueError("rings must be even and segments a multiple of 4")
    vertices = [np.asarray([0.0, 0.0, radius])]
    for ring in range(1, rings):
        theta = math.pi * ring / rings
        for segment in range(segments):
            phi = 2.0 * math.pi * segment / segments
            vertices.append(
                radius
                * np.asarray(
                    [math.sin(theta) * math.cos(phi), math.sin(theta) * math.sin(phi), math.cos(theta)]
                )
            )
    vertices.append(np.asarray([0.0, 0.0, -radius]))
    points = np.asarray(vertices)
    south = len(points) - 1

    def ring_index(ring: int, segment: int) -> int:
        return 1 + (ring - 1) * segments + (segment % segments)

    faces: list[tuple[int, int, int]] = []
    for segment in range(segments):
        faces.append((0, ring_index(1, segment), ring_index(1, segment + 1)))
        faces.append((south, ring_index(rings - 1, segment + 1), ring_index(rings - 1, segment)))
    for ring in range(1, rings - 1):
        for segment in range(segments):
            a = ring_index(ring, segment)
            b = ring_index(ring, segment + 1)
            c = ring_index(ring + 1, segment)
            d = ring_index(ring + 1, segment + 1)
            faces += [(a, c, d), (a, d, b)]
    triangles = np.asarray(faces, dtype=int)
    normals = np.cross(
        points[triangles[:, 1]] - points[triangles[:, 0]],
        points[triangles[:, 2]] - points[triangles[:, 0]],
    )
    centroids = points[triangles].mean(axis=1)
    inward = np.einsum("ij,ij->i", normals, centroids) < 0.0
    triangles[inward] = triangles[inward][:, ::-1]
    return points, triangles


def gmsh22(points: np.ndarray, triangles: np.ndarray, tags: np.ndarray) -> str:
    names = {1: "wg-import-v1|rigid"}
    for tag in sorted({int(value) for value in tags}):
        names.setdefault(tag, f"wg-import-v1|tag={tag}")
    rows = ["$MeshFormat", "2.2 0 8", "$EndMeshFormat", "$PhysicalNames", str(len(names))]
    rows += [f'2 {tag} "{name}"' for tag, name in sorted(names.items())]
    rows += ["$EndPhysicalNames", "$Nodes", str(len(points))]
    rows += [f"{index} {x:.17g} {y:.17g} {z:.17g}" for index, (x, y, z) in enumerate(points, 1)]
    rows += ["$EndNodes", "$Elements", str(len(triangles))]
    rows += [
        f"{index} 2 2 {int(tag)} {int(tag)} {a + 1} {b + 1} {c + 1}"
        for index, ((a, b, c), tag) in enumerate(zip(triangles, tags), 1)
    ]
    rows.append("$EndElements")
    return "\n".join(rows) + "\n"


def keep_side(
    points: np.ndarray, triangles: np.ndarray, tags: np.ndarray, planes: Sequence[str]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """The positive side of each named cut, as a CAD author would return it."""

    centroids = points[triangles].mean(axis=1)
    keep = np.ones(len(triangles), dtype=bool)
    for plane in planes:
        keep &= centroids[:, {"x0": 0, "y0": 1}[plane]] > 0.0
    used = np.unique(triangles[keep])
    remap = -np.ones(len(points), dtype=int)
    remap[used] = np.arange(len(used))
    return points[used], remap[triangles[keep]], tags[keep]


def rotation_matrix(axis: Sequence[float], degrees: float) -> np.ndarray:
    k = np.asarray(axis, dtype=float)
    k /= np.linalg.norm(k)
    angle = math.radians(degrees)
    cross = np.asarray([[0, -k[2], k[1]], [k[2], 0, -k[0]], [-k[1], k[0], 0]])
    return np.eye(3) + math.sin(angle) * cross + (1 - math.cos(angle)) * cross @ cross


# ---------------------------------------------------------------- analytic


def pulsating_sphere(radius: float, frequency_hz: float, distance: float) -> complex:
    """Pressure per unit outward normal acceleration, e^{-iwt}, outgoing e^{+ikr}.

    Independent pulsating-sphere reference: ``rho a^2 / r * e^{ik(r-a)} / (1 - ika)``.
    """

    k = 2.0 * math.pi * frequency_hz / SOUND_SPEED
    return complex(
        AIR_DENSITY * radius**2 / distance * np.exp(1j * k * (distance - radius)) / (1.0 - 1j * k * radius)
    )


def oscillating_sphere(
    radius: float, frequency_hz: float, distance: float, cos_theta: np.ndarray
) -> np.ndarray:
    """A rigid sphere oscillating along an axis, per unit acceleration along it.

    Same convention as :func:`pulsating_sphere`: e^{-iwt}, outgoing e^{+ikr},
    pressure per unit acceleration of the surface (``dp/dr = -rho a_n`` there,
    with ``a_n = cos(theta)`` for a rigid motion of unit acceleration along the
    axis). The l = 1 outgoing wave ``p = A cos(theta) h1(kr)`` meets that at
    ``A = -rho / (k h1'(ka))``, so ``p = -rho cos(theta) h1(kr) / (k h1'(ka))``
    with ``h1 = j1 + i y1``; its ``k -> 0`` limit is the incompressible dipole
    ``rho a^3 cos(theta) / (2 r^2)``. ``cos_theta`` is the cosine of the angle
    between the observation direction and the motion axis.
    """

    from scipy.special import spherical_jn, spherical_yn

    k = 2.0 * math.pi * frequency_hz / SOUND_SPEED
    h1 = spherical_jn(1, k * distance) + 1j * spherical_yn(1, k * distance)
    h1_prime = spherical_jn(1, k * radius, derivative=True) + 1j * spherical_yn(
        1, k * radius, derivative=True
    )
    return -AIR_DENSITY * np.asarray(cos_theta) * h1 / (k * h1_prime)


# ---------------------------------------------------------------- records


IDENTITY_FRAME = {
    "axis": [0.0, 0.0, 1.0],
    "u": [1.0, 0.0, 0.0],
    "v": [0.0, 1.0, 0.0],
    "origin_m": [0.0, 0.0, 0.0],
    "mouth_center_m": [0.0, 0.0, 0.0],
    "source_center_m": [0.0, 0.0, 0.0],
}


def frame_from(rotation: np.ndarray, origin: Sequence[float]) -> dict[str, list[float]]:
    origin = [float(value) for value in origin]
    return {
        "axis": [float(value) for value in rotation[:, 2]],
        "u": [float(value) for value in rotation[:, 0]],
        "v": [float(value) for value in rotation[:, 1]],
        "origin_m": origin,
        "mouth_center_m": origin,
        "source_center_m": origin,
    }


def record_for(
    msh_text: str,
    source_tags: Mapping[str, int],
    *,
    frame: Mapping[str, Any] = IDENTITY_FRAME,
    domain_planes: Sequence[str] = (),
) -> dict[str, Any]:
    symmetry = {
        "cut_planes": [],
        "declared_cut_planes": list(domain_planes),
        "domain_planes": list(domain_planes),
        "planes": {name: {"accepted": name in domain_planes} for name in ("x0", "y0", "z0")},
    }
    return {
        "manifest_sha256": "sha256:" + "1" * 64,
        "artifact_sha256": "sha256:" + "2" * 64,
        "mesh_content_sha256": mesh_text_sha256(msh_text),
        "_execution_msh_text": msh_text,
        "sources": [
            {"id": source_id, "required": True, "role": "LF"} for source_id in source_tags
        ],
        "source_tags": dict(source_tags),
        "tag_namespace": "wg-import-v1",
        "tag_map": {},
        "anchor": {"instance_id": "anchor", "design_id": None, "throat_frame": dict(frame)},
        "symmetry": symmetry,
        "polar_grid_derivation": polar_grid_from_symmetry(symmetry),
        "mesh": {
            "stats": {"triangle_count": 0, "vertex_count": 0},
            "metadata": {},
            # Closed bodies: Metal's native open-edge check follows this count.
            "integrity": {"off_plane_open_edge_count": 0},
        },
        "evidence": {"fem_air_volumes": []},
        "findings": [],
    }


def request_for(
    record: Mapping[str, Any],
    channels: Sequence[Mapping[str, Any]],
    *,
    engine: str,
    frequencies: Sequence[float] = FREQUENCIES_HZ,
) -> SolveRequest:
    sources = list(record["source_tags"])
    return SolveRequest.model_validate(
        {
            "geometry": {
                "type": "imported",
                "ingest_id": "wgi_" + "0" * 26,
                "manifest_sha256": record["manifest_sha256"],
                "artifact_sha256": record["artifact_sha256"],
                "drive_channels": list(channels),
                "mesh": {
                    "rigid_size_mm": 8.0,
                    "transition_mm": 20.0,
                    "source_size_mm": {source_id: 8.0 for source_id in sources},
                },
            },
            "options": {
                "engine": engine,
                "frequencies_hz": list(frequencies),
                "polar_config": {
                    "angle_range": [-180.0, 180.0, 73],
                    "distance": OBSERVATION_DISTANCE_M,
                    "enabled_axes": ["horizontal", "vertical", "diagonal"],
                },
            },
        }
    )


# ---------------------------------------------------------------- engines


def engine_adapter(name: str) -> Any:
    from server.engines.registry import create_engine

    return create_engine(name)


#: The engines the harness can put on the same mesh, in comparison order.
#: beat-metal runs the request in Fast, the mode a user's explicit BEAT-Metal
#: pick sends; BEAT does not see accuracy, so this is also what Accurate runs.
QUALIFIED_ENGINES = ("metal", "beat-cpu", "beat-metal", "bempp")


def available_engines() -> dict[str, str]:
    """Which of the qualified engines can run here, with the reason if not."""

    from server.engines.registry import detect_engines

    wanted = set(QUALIFIED_ENGINES)
    status: dict[str, str] = {}
    for info in detect_engines():
        if info.name not in wanted:
            continue
        if info.name == "bempp" and info.available:
            from server.solver.bempp import bempp_status

            backend = str(bempp_status().get("assembly_backend") or bempp_status().get("backend") or "")
            if "opencl" not in backend.lower():
                status[info.name] = f"not qualified here: assembly backend {backend or 'unknown'} is not OpenCL"
                continue
        status[info.name] = "available" if info.available else f"unavailable: {info.reason}"
    return status


def engine_supports_axial(engine: str) -> bool:
    """Check the same SolveConfig capability as WG's imported preflights.

    BEAT implements its axial drive without ``source_axes``. Metal and BEMPP
    need that option even when their engines are otherwise available here.
    """

    if engine in ("beat-cpu", "beat-metal"):
        return True
    from importlib import import_module

    module = import_module({"metal": "hornlab_metal_bem", "bempp": "hornlab_bempp_bem"}[engine])
    return config_supports_source_axes(getattr(module, "SolveConfig", None))


@dataclass
class Solved:
    engine: str
    channel_ids: list[str]
    frequencies_hz: np.ndarray
    angles_deg: np.ndarray
    planes: list[str]
    pressure: dict[str, np.ndarray]  # channel -> (F, planes, angles)
    sphere: dict[str, np.ndarray | None]  # channel -> (F, points) or None
    sphere_theta_deg: np.ndarray | None
    sphere_phi_deg: np.ndarray | None
    wall_seconds: float
    metadata: dict[str, Any] = field(default_factory=dict)
    #: channel -> complex source-average pressure per unit acceleration, for a
    #: single-source channel; None where the contract omits it.
    impedance: dict[str, np.ndarray | None] = field(default_factory=dict)

    def total(self, block: str = "pressure") -> np.ndarray:
        values = [getattr(self, block)[channel] for channel in self.channel_ids]
        return np.sum(values, axis=0)

    def observations(self, channel: str | None = None) -> np.ndarray:
        """Every complex observation of one channel (or the sum), flattened per frequency."""

        pressure = self.total() if channel is None else self.pressure[channel]
        rows = [pressure.reshape(pressure.shape[0], -1)]
        spheres = self.sphere if channel is not None else None
        sphere = (
            self.total("sphere")
            if channel is None and all(value is not None for value in self.sphere.values())
            else (spheres or {}).get(channel)
        )
        if sphere is not None:
            rows.append(np.asarray(sphere).reshape(sphere.shape[0], -1))
        return np.concatenate(rows, axis=1)


    def combined(self, weights: Mapping[str, complex]) -> np.ndarray:
        """Every complex observation of a weighted sum of channels, flattened per frequency."""

        pressure = sum(weight * self.pressure[channel] for channel, weight in weights.items())
        rows = [np.asarray(pressure).reshape(pressure.shape[0], -1)]
        if all(self.sphere[channel] is not None for channel in weights):
            sphere = sum(weight * np.asarray(self.sphere[channel]) for channel, weight in weights.items())
            rows.append(np.asarray(sphere).reshape(sphere.shape[0], -1))
        return np.concatenate(rows, axis=1)


class EngineAnswerMismatch(RuntimeError):
    """An engine's result does not answer the request it was given."""


def verified(
    solved: Solved, engine: str, channel_ids: Sequence[str], frequencies: Sequence[float]
) -> Solved:
    """``solved`` came from ``engine`` and answers the channels and frequencies asked.

    Comparing whatever came back would compare an engine with itself after a
    substitution, and would judge one frequency of five against an analytic
    reference built from the result's own frequency axis.
    """

    block = solved.metadata.get("solver_engine")
    reported = block.get("engine") if isinstance(block, Mapping) else None
    if reported != engine:
        raise EngineAnswerMismatch(
            f"a solve asked of {engine!r} reports solver_engine.engine {reported!r}"
        )
    wanted = [str(name) for name in channel_ids]
    if sorted(solved.channel_ids) != sorted(wanted):
        raise EngineAnswerMismatch(
            f"{engine} answered channels {solved.channel_ids}, not the requested {wanted}"
        )
    axis = np.asarray(frequencies, dtype=float)
    answered = np.asarray(solved.frequencies_hz, dtype=float)
    if answered.shape != axis.shape or not np.allclose(answered, axis, rtol=1e-9, atol=0.0):
        raise EngineAnswerMismatch(
            f"{engine} answered frequencies {answered.tolist()}, not the requested {axis.tolist()}"
        )
    return solved


def solve(engine: str, record: Mapping[str, Any], channels: Sequence[Mapping[str, Any]], **kwargs: Any) -> Solved:
    request = request_for(record, channels, engine=engine, **kwargs)
    adapter = engine_adapter(engine)
    started = time.perf_counter()
    outcome = asyncio.run(
        adapter.run(
            request,
            cancel_cb=lambda: None,
            stage_cb=lambda *_: None,
            imported_record=dict(record),
        )
    )
    wall = time.perf_counter() - started
    bases = deserialize_channel_bases(outcome.channel_bases)
    first = bases["results_by_id"][bases["channel_ids"][0]]
    solved = Solved(
        engine=engine,
        channel_ids=list(bases["channel_ids"]),
        frequencies_hz=np.asarray(bases["frequencies_hz"], dtype=float),
        angles_deg=np.asarray(first.observation_angles_deg, dtype=float),
        planes=list(first.observation_planes),
        pressure={
            channel: np.asarray(bases["results_by_id"][channel].pressure_complex)
            for channel in bases["channel_ids"]
        },
        sphere={
            channel: (
                None
                if bases["results_by_id"][channel].sphere_pressure_complex is None
                else np.asarray(bases["results_by_id"][channel].sphere_pressure_complex)
            )
            for channel in bases["channel_ids"]
        },
        sphere_theta_deg=first.sphere_theta_deg,
        sphere_phi_deg=first.sphere_phi_deg,
        wall_seconds=wall,
        metadata={
            "solver_engine": outcome.results.get("metadata", {}).get("solver_engine"),
            "axial": _axial_identity(outcome.results["channels"], bases["channel_ids"]),
        },
        impedance={
            channel: _channel_impedance(outcome.results["channels"].get(channel, {}))
            for channel in bases["channel_ids"]
        },
    )
    return verified(
        solved, engine, [str(channel["id"]) for channel in channels], request.options.frequencies_hz
    )


def _axial_identity(channels: Mapping[str, Any], channel_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Each axial channel's recorded contract version and resolved source axes."""

    found: dict[str, dict[str, Any]] = {}
    for channel in channel_ids:
        block = channels.get(channel, {})
        metadata = block.get("metadata") if isinstance(block, Mapping) else None
        if isinstance(metadata, Mapping) and metadata.get("source_motion") == "axial":
            found[str(channel)] = {
                "axial_contract": metadata.get("axial_contract"),
                "source_axes": list(metadata.get("source_axes") or []),
            }
    return found


def _channel_impedance(channel: Mapping[str, Any]) -> np.ndarray | None:
    block = channel.get("impedance")
    if not isinstance(block, Mapping) or "real" not in block:
        return None
    return np.asarray(block["real"], dtype=float) + 1j * np.asarray(block["imaginary"], dtype=float)


# ---------------------------------------------------------------- metrics


def relative_error(candidate: np.ndarray, reference: np.ndarray) -> np.ndarray:
    """Per-frequency complex L2 error of ``candidate`` against ``reference``."""

    candidate = np.asarray(candidate).reshape(candidate.shape[0], -1)
    reference = np.asarray(reference).reshape(reference.shape[0], -1)
    return np.linalg.norm(candidate - reference, axis=1) / np.linalg.norm(reference, axis=1)


def observation_directions(
    solved: Solved, frame: Mapping[str, Any] = IDENTITY_FRAME
) -> tuple[np.ndarray, np.ndarray | None]:
    """Unit observation directions in solver coordinates: polar (planes, angles, 3), sphere (points, 3).

    The engines' own grids: theta is the angle from the frame axis, the
    horizontal cut leans toward ``u``, the vertical toward ``v``, the diagonal
    toward ``(u + v) / sqrt(2)``, and the sphere's phi runs from ``u`` toward ``v``.
    """

    axis, u, v = (np.asarray(frame[name], dtype=float) for name in ("axis", "u", "v"))
    transverse = {"horizontal": u, "vertical": v, "diagonal": (u + v) / math.sqrt(2.0)}
    angles = np.radians(np.asarray(solved.angles_deg, dtype=float))
    polar = np.stack(
        [
            np.cos(angles)[:, None] * axis[None, :] + np.sin(angles)[:, None] * transverse[plane][None, :]
            for plane in solved.planes
        ]
    )
    if solved.sphere_theta_deg is None:
        return polar, None
    theta = np.radians(np.asarray(solved.sphere_theta_deg, dtype=float))
    phi = np.radians(np.asarray(solved.sphere_phi_deg, dtype=float))
    sphere = (
        (np.sin(theta) * np.cos(phi))[:, None] * u[None, :]
        + (np.sin(theta) * np.sin(phi))[:, None] * v[None, :]
        + np.cos(theta)[:, None] * axis[None, :]
    )
    return polar, sphere


def analytic_observations(
    solved: Solved,
    kind: str,
    radius: float = SPHERE_RADIUS_M,
    *,
    include_sphere: bool = True,
    axis: Sequence[float] = (0.0, 0.0, 1.0),
    frame: Mapping[str, Any] = IDENTITY_FRAME,
) -> np.ndarray:
    """The analytic answer at every observation point (``axis`` is the oscillating motion axis)."""

    directions = None
    if kind == "oscillating":
        unit = np.asarray(axis, dtype=float)
        unit = unit / np.linalg.norm(unit)
        directions = observation_directions(solved, frame)
    rows = []
    for frequency in solved.frequencies_hz:
        if kind == "pulsating":
            value = pulsating_sphere(radius, frequency, OBSERVATION_DISTANCE_M)
            polar = np.full((len(solved.planes), len(solved.angles_deg)), value, dtype=complex)
            sphere_count = 0 if solved.sphere_theta_deg is None else len(solved.sphere_theta_deg)
            sphere = np.full(sphere_count, value, dtype=complex)
        elif kind == "oscillating":
            polar_directions, sphere_directions = directions
            polar = oscillating_sphere(radius, frequency, OBSERVATION_DISTANCE_M, polar_directions @ unit)
            sphere = (
                np.zeros(0, dtype=complex)
                if sphere_directions is None
                else oscillating_sphere(radius, frequency, OBSERVATION_DISTANCE_M, sphere_directions @ unit)
            )
        else:
            raise ValueError(f"no analytic reference for a {kind!r} body")
        parts = [polar.reshape(-1)]
        if include_sphere and solved.sphere_theta_deg is not None:
            parts.append(sphere.reshape(-1))
        rows.append(np.concatenate(parts))
    return np.asarray(rows)


# ---------------------------------------------------------------- fixtures


def sphere_mesh(level: int, *, split: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    rings, segments = LADDER[level]
    points, triangles = uv_sphere(SPHERE_RADIUS_M, rings, segments)
    centroids = points[triangles].mean(axis=1)
    tags = np.where(centroids[:, 2] >= 0.0, 101, 102) if split else np.full(len(triangles), 101)
    return points, triangles, tags


ONE_CHANNEL = [{"id": "both", "source_ids": ["top", "bottom"]}]
TWO_CHANNELS = [
    {"id": "top", "source_ids": ["top"]},
    {"id": "bottom", "source_ids": ["bottom"]},
]
HEMISPHERE_TAGS = {"top": 101, "bottom": 102}


@dataclass
class Row:
    fixture: str
    engine: str
    compared_with: str
    quantity: str
    errors: list[float]
    tolerance: float | None = None
    note: str = ""
    #: A lower bound, for a non-vacuity row: the fixture must produce at least
    #: this much difference at every frequency, or the rows it guards pass
    #: without testing anything.
    minimum: float | None = None
    skipped: bool = False

    @property
    def worst(self) -> float:
        return float(np.max(self.errors))

    @property
    def least(self) -> float:
        return float(np.min(self.errors))

    @property
    def passed(self) -> bool | None:
        if self.skipped:
            return None
        if self.tolerance is None and self.minimum is None:
            return None
        return (self.tolerance is None or self.worst <= self.tolerance) and (
            self.minimum is None or self.least >= self.minimum
        )


def max_edge(points: np.ndarray, triangles: np.ndarray) -> float:
    corners = points[triangles]
    edges = np.concatenate(
        [corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 1], corners[:, 0] - corners[:, 2]]
    )
    return float(np.max(np.linalg.norm(edges, axis=1)))


#: A same-engine exact equivalence -- linearity, a mirror image, a reduced
#: domain against the whole, the same triangles moved -- differs only by
#: single-precision assembly: measured up to 7.0e-5 on BEAT and 8.0e-6 on
#: Metal. 1e-3 is about fourteen times the larger; a sign flip reads 2.0.
EXACT_TOLERANCE = 1.0e-3


def ladder_edges() -> list[float]:
    """The longest edge of each ladder sphere: the element size an order is measured in."""

    return [max_edge(*uv_sphere(SPHERE_RADIUS_M, rings, segments)) for rings, segments in LADDER]


def observed_order(worst_per_level: Sequence[float]) -> float:
    """The order in element size at which an error falls from the first ladder level to the last.

    An error of exactly zero, or not finite, has no order and reads NaN, which
    fails any lower bound: no discretisation is exact.
    """

    first, last = float(worst_per_level[0]), float(worst_per_level[-1])
    if not (first > 0.0 and last > 0.0 and math.isfinite(first) and math.isfinite(last)):
        return float("nan")
    edges = ladder_edges()
    return math.log(first / last) / math.log(edges[0] / edges[-1])


def run(engines: Sequence[str], report: Callable[[str], None] = print) -> dict[str, Any]:
    if len(engines) < 2:
        # Nothing to compare: every same-mesh row would be absent, and a run
        # that compared nothing must not report success.
        raise ValueError(f"the same-mesh qualification needs at least two engines, got {list(engines)}")
    rows: list[Row] = []
    timings: dict[str, float] = {}

    def record_row(row: Row) -> Row:
        rows.append(row)
        report(
            f"{row.fixture:52s} {row.engine:9s} vs {row.compared_with:12s} {row.quantity:20s} "
            f"worst {row.worst:.3e}"
            + (
                f"  tol {row.tolerance:.2e} {'PASS' if row.passed else 'FAIL'}"
                if row.tolerance is not None
                else (
                    f"  least {row.least:.3e} >= {row.minimum:.2e} {'PASS' if row.passed else 'FAIL'}"
                    if row.minimum is not None
                    else ""
                )
            )
        )
        return row

    # Fixture 2: the analytic breathing sphere on the refinement ladder. It is
    # split into two hemisphere tags, solved as one merged channel and as two
    # channels whose bases must sum to it.
    level_errors: dict[tuple[str, str, int], np.ndarray] = {}
    ladder_worst: dict[tuple[str, str, str], list[float]] = {}
    cases = (("one channel", ONE_CHANNEL), ("two channels", TWO_CHANNELS))
    for level in range(len(LADDER)):
        for kind in ("pulsating",):
            points, triangles, tags = sphere_mesh(level, split=True)
            text = gmsh22(points, triangles, tags)
            record = record_for(text, HEMISPHERE_TAGS)
            for engine in engines:
                solved_cases = {}
                for label, channels in cases:
                    solved = solve(engine, record, channels)
                    solved_cases[label] = solved
                    timings[f"{kind}-L{level}-{label}-{engine}"] = solved.wall_seconds
                    errors = relative_error(solved.observations(), analytic_observations(solved, kind))
                    ladder_worst.setdefault((kind, engine, label), []).append(float(np.max(errors)))
                    level_errors[(kind, engine, level)] = np.maximum(level_errors.get((kind, engine, level), 0.0), errors)
                    record_row(Row(f"{kind} sphere L{level} ({len(triangles)} tri), {label}", engine, "analytic", "complex, all points", errors.tolist(), tolerance=ANALYTIC_CEILINGS[kind][level], note="fixed ceiling, from the recorded Metal ladder"))
                if kind == "pulsating":
                    split = relative_error(
                        solved_cases["two channels"].observations(),
                        solved_cases["one channel"].observations(),
                    )
                    record_row(Row(f"pulsating sphere L{level}, two-channel sum", engine, "one channel", "complex, all points", split.tolist(), tolerance=EXACT_TOLERANCE, note="linearity: the bases of two tags sum to their merged tag"))

    # Convergence, judged: each engine's worst analytic error must fall with
    # the mesh at the least order, for one and for two channels on their own. The ceilings bound it at each level; this
    # catches an error that sits under them without falling.
    last = len(LADDER) - 1
    for engine in engines:
        for kind in ANALYTIC_CEILINGS:
            for label, _channels in cases:
                series = ladder_worst[(kind, engine, label)]
                record_row(Row(f"{kind} sphere: observed order, L0 to L{last}, {label}", engine, "refinement", "order in element size", [observed_order(series)], minimum=MINIMUM_ORDER, note="worst errors " + ", ".join(f"{value:.3e}" for value in series)))
    for level in range(len(LADDER)):
        report(f"same-mesh tolerance at L{level}: {SAME_MESH_TOLERANCE[level]:.3e} (twice the larger fixed ceiling)")

    # Fixture 1 on the analytic bodies: the same record into every engine.
    level = REFERENCE_LEVEL
    points, triangles, tags = sphere_mesh(level, split=True)
    h_ref = max_edge(points, triangles)
    text = gmsh22(points, triangles, tags)
    record = record_for(text, HEMISPHERE_TAGS)
    pairs = [(a, b) for index, a in enumerate(engines) for b in engines[index + 1 :]]
    for label, channels in (("one channel", ONE_CHANNEL), ("two channels", TWO_CHANNELS)):
        solved = {engine: solve(engine, record, channels) for engine in engines}
        for a, b in pairs:
            for channel in solved[a].channel_ids:
                errors = relative_error(solved[a].observations(channel), solved[b].observations(channel))
                record_row(Row(f"same mesh: hemispheres, normal, {label}, {channel}", a, b, "complex per channel", errors.tolist(), tolerance=pair_tolerance(a, b, SAME_MESH_TOLERANCE[level])))
            if len(solved[a].channel_ids) > 1:
                errors = relative_error(solved[a].observations(), solved[b].observations())
                record_row(Row(f"same mesh: hemispheres, normal, {label}, channel sum", a, b, "complex channel sum", errors.tolist(), tolerance=pair_tolerance(a, b, SAME_MESH_TOLERANCE[level])))

    rotation = rotation_matrix([1.0, -0.4, 0.7], 131.0)
    offset = np.asarray([0.21, -0.37, 0.52])

    # Fixture 4: a sphere whose source is an off-axis cap
    # centred at 30 degrees of azimuth -- between +x and +y, nearer +x -- so
    # no mirror or swap leaves its field alone. A u mirror, a v mirror (a
    # handedness error) and a u/v swap each move the cap and change the field,
    # which an on-axis source cannot show. Moved and turned
    # in CAD, it must give the unmoved answer on each engine, and the engines
    # must agree with each other on the turned copy.
    points, triangles, _tags = sphere_mesh(level, split=False)
    centroids = points[triangles].mean(axis=1)
    toward = np.asarray([math.cos(math.radians(30.0)), math.sin(math.radians(30.0)), 0.0])
    cap_tags = np.where(centroids @ toward > 0.6 * SPHERE_RADIUS_M, 101, 1)
    cap = [{"id": "cap", "source_ids": ["cap"]}]
    straight_cap = record_for(gmsh22(points, triangles, cap_tags), {"cap": 101})
    moved_cap = record_for(
        gmsh22(points @ rotation.T + offset, triangles, cap_tags),
        {"cap": 101},
        frame=frame_from(rotation, offset),
    )
    turned_by_engine: dict[str, Solved] = {}
    for engine in engines:
        base = solve(engine, straight_cap, cap)
        turned = solve(engine, moved_cap, cap)
        turned_by_engine[engine] = turned
        errors = relative_error(turned.observations(), base.observations())
        record_row(Row("rotated + translated off-axis cap", engine, "unmoved", "complex, all points", errors.tolist(), tolerance=EXACT_TOLERANCE, note="fixture 4: u and v must map as well as the axis"))
        horizontal = base.planes.index("horizontal")
        vertical = base.planes.index("vertical")
        # Non-vacuity, judged: a u/v swap or a v mirror changes the cut each of
        # these measures by that much. The moved-vs-unmoved rows normalise
        # over every point, so the change they would see is this diluted by
        # the cut's share -- still far above the exact tolerance, which is why
        # each must stand well clear of it.
        asymmetry = relative_error(base.pressure["cap"][:, horizontal, :], base.pressure["cap"][:, vertical, :])
        record_row(Row("off-axis cap: horizontal differs from vertical", engine, "vertical cut", "complex, polar", asymmetry.tolist(), minimum=10.0 * EXACT_TOLERANCE, note="non-vacuity: a u/v swap changes the field"))
        handedness = relative_error(base.pressure["cap"][:, vertical, ::-1], base.pressure["cap"][:, vertical, :])
        record_row(Row("off-axis cap: vertical cut differs from its mirror", engine, "mirrored", "complex, polar", handedness.tolist(), minimum=10.0 * EXACT_TOLERANCE, note="non-vacuity: a v mirror (handedness) changes the field"))
    for a, b in pairs:
        errors = relative_error(turned_by_engine[a].observations(), turned_by_engine[b].observations())
        record_row(Row("rotated + translated off-axis cap", a, b, "complex, all points", errors.tolist(), tolerance=pair_tolerance(a, b, SAME_MESH_TOLERANCE[level])))
        za, zb = turned_by_engine[a].impedance["cap"], turned_by_engine[b].impedance["cap"]
        if za is not None and zb is not None:
            record_row(Row("off-axis cap: source-average pressure (impedance)", a, b, "complex impedance", (np.abs(za - zb) / np.abs(zb)).tolist(), tolerance=pair_tolerance(a, b, SAME_MESH_TOLERANCE[level])))

    # Fixture 5: two instances of one body, apart, sources on one channel and
    # then on two. Normal motion, per the fixture's own caveat. The two-channel
    # sum must equal the one-channel solve, and each instance keeps its own
    # identity: the channel named for it must equal a solve in which it is the
    # only source and the other instance is rigid, which is what an undriven
    # source is. The sum cannot see a swap of the two identities, and neither
    # can a mirror of a mirror-symmetric pair, so the right instance is also
    # raised 0.15 m: no symmetry of the pair makes a swapped answer look right.
    points, triangles, _tags = sphere_mesh(0, split=False)
    left, right = np.asarray([-0.3, 0.0, 0.0]), np.asarray([0.3, 0.0, 0.15])
    both_points = np.concatenate([points + left, points + right])
    both_triangles = np.concatenate([triangles, triangles + len(points)])

    def instance_tags(left_tag: int, right_tag: int) -> np.ndarray:
        return np.concatenate([np.full(len(triangles), left_tag), np.full(len(triangles), right_tag)])

    twins = record_for(gmsh22(both_points, both_triangles, instance_tags(101, 102)), {"left": 101, "right": 102})
    alone = {
        "hf-left": ("left", record_for(gmsh22(both_points, both_triangles, instance_tags(101, 1)), {"left": 101})),
        "hf-right": ("right", record_for(gmsh22(both_points, both_triangles, instance_tags(1, 102)), {"right": 102})),
    }
    for engine in engines:
        one = solve(engine, twins, [{"id": "hf", "source_ids": ["left", "right"]}])
        two = solve(engine, twins, [{"id": "hf-left", "source_ids": ["left"]}, {"id": "hf-right", "source_ids": ["right"]}])
        errors = relative_error(two.observations(), one.observations())
        record_row(Row("repeated HF: two bodies, two-channel sum", engine, "one channel", "complex, all points", errors.tolist(), tolerance=EXACT_TOLERANCE, note=f"identities kept: {two.channel_ids}"))
        for channel, (source, lone) in alone.items():
            single = solve(engine, lone, [{"id": channel, "source_ids": [source]}])
            errors = relative_error(two.observations(channel), single.observations(channel))
            record_row(Row(f"repeated HF: {channel} is its own instance", engine, "that instance alone", "complex, all points", errors.tolist(), tolerance=EXACT_TOLERANCE, note="the other instance rigid; a swapped identity reads as the difference below"))
        distinct = relative_error(two.observations("hf-left"), two.observations("hf-right"))
        record_row(Row("repeated HF: the two instances differ", engine, "each other", "complex, all points", distinct.tolist(), minimum=10.0 * EXACT_TOLERANCE, note="non-vacuity: the identity rows can see a swap"))

    # Fixture 6: an x0 half and an x0+y0 quarter of the same sphere, as a CAD
    # author would return them already cut, against the whole sphere.
    points, triangles, tags = sphere_mesh(level, split=True)
    whole = record_for(gmsh22(points, triangles, tags), HEMISPHERE_TAGS)
    for planes in (("x0",), ("x0", "y0")):
        cut_points, cut_triangles, cut_tags = keep_side(points, triangles, tags, planes)
        cut = record_for(gmsh22(cut_points, cut_triangles, cut_tags), HEMISPHERE_TAGS, domain_planes=planes)
        for engine in engines:
            full = solve(engine, whole, ONE_CHANNEL)
            reduced = solve(engine, cut, ONE_CHANNEL)
            errors = relative_error(reduced.observations(), full.observations())
            record_row(Row(f"{'+'.join(planes)} return vs whole, normal", engine, "whole", "complex, all points", errors.tolist(), tolerance=EXACT_TOLERANCE, note="fixture 6: reduced domain executed natively"))

    return {"rows": rows, "timings": timings, "level_errors": level_errors, "same_mesh_tolerance": {level: SAME_MESH_TOLERANCE[level] for level in range(len(LADDER))}, "reference_edge_m": h_ref}


# ------------------------------------------------------------ axial rows

#: Two axial channels on the equator-split sphere: the front hemisphere (tag
#: ``top``, faces +z) and the back one (tag ``bottom``, faces -z). Their
#: inferred axes are +z and -z (outward net area vector, no sign vote), so a
#: rigid oscillation of unit acceleration along +z is ``front - back``: on the
#: front ``v_n = n.z = psi_front`` and on the back ``v_n = n.z = -psi_back``.
AXIAL_CHANNELS = [
    {"id": "front", "source_ids": ["top"], "motion": "axial"},
    {"id": "back", "source_ids": ["bottom"], "motion": "axial"},
]
#: ``front - back``: the rigid oscillation along +z (channel weights).
OSCILLATION_ALONG_Z = {"front": 1.0, "back": -1.0}
AXIAL_CONTRACT = "per-source-axis-v2"

#: Fixed ceilings on the complex error of ``front - back`` against the analytic
#: oscillating sphere, per ladder level (224, 960 and 3,968 triangles): 1.5x
#: the worst analytic error measured on this Mac (Metal and BEAT CPU; BEMPP
#: joins only on an OpenCL device, so its axial rows are owed), rounded up to two
#: significant figures -- the convention of :data:`ANALYTIC_CEILINGS`. The
#: worst error over every point and frequency, full domain:
#:
#:     Metal oscillating  6.81e-02  1.76e-02  5.27e-03  ->  1.1e-01  2.7e-02  8.0e-03
#:     BEAT  oscillating  6.71e-02  1.72e-02  4.33e-03     (0.98, 0.98, 0.82 of it)
#:
AXIAL_ANALYTIC_CEILINGS: tuple[float, ...] = (1.1e-1, 2.7e-2, 8.0e-3)

#: EMPIRICAL regression threshold: Metal vs BEAT CPU measured 3.2e-3 on a
#: single hemisphere and 2.3e-3 on ``front - back``, whole or reduced; BEAT
#: Metal vs CPU measured <= 7.2e-5. The fixed 5.0e-3 gives 1.5x headroom over
#: the larger Metal-vs-BEAT disagreement, rounded up.
#: DERIVED bound, independently: by the triangle inequality, two engines each
#: meeting the reference-level analytic ceiling differ by at most twice that
#: ceiling, 2 x 2.7e-2 = 5.4e-2, using the SAME_MESH_TOLERANCE convention.
#: The empirical threshold is deliberately tighter to catch regressions.
AXIAL_SAME_MESH_TOLERANCE = 5.0e-3

#: Angle and axis of the tilted fixture: the two-hemisphere sphere turned so
#: its inferred axes are +-R z, on none of the solver axes (BEAT must refuse).
TILT_ROTATION = rotation_matrix([1.0, -0.4, 0.7], 131.0)


def axial_axes_row(fixture: str, engine: str, solved: Solved, expected: Mapping[str, Sequence[float]], *, tolerance: float = 1.0e-9) -> Row:
    """The contract version and axes an engine recorded, against the ones inferred here."""

    errors = []
    for channel, axis in expected.items():
        recorded = solved.metadata.get("axial", {}).get(channel)
        if not recorded or recorded.get("axial_contract") != AXIAL_CONTRACT or len(recorded["source_axes"]) != 1:
            raise EngineAnswerMismatch(f"{engine} records no {AXIAL_CONTRACT} axis for channel {channel!r}: {recorded}")
        errors.append(np.max(np.abs(np.asarray(recorded["source_axes"][0]["axis"]) - np.asarray(axis))))
    return Row(fixture, engine, "inferred axes", "resolved axis vector", [float(np.max(errors))], tolerance=tolerance, note=f"{AXIAL_CONTRACT}; axes recorded in the result metadata")


def run_axial(engines: Sequence[str], report: Callable[[str], None] = print) -> dict[str, Any]:
    """The axial rows: the oscillating sphere from two axial hemispheres, and a tilted copy."""

    rows: list[Row] = []
    timings: dict[str, float] = {}
    errors_by_level: dict[tuple[str, int], np.ndarray] = {}

    def record_row(row: Row) -> Row:
        rows.append(row)
        if row.skipped:
            report(f"{row.fixture:52s} {row.engine:9s} SKIP: {row.note}")
            return row
        report(
            f"{row.fixture:52s} {row.engine:9s} vs {row.compared_with:12s} {row.quantity:20s} worst {row.worst:.3e}"
            + (f"  tol {row.tolerance:.2e} {'PASS' if row.passed else 'FAIL'}" if row.tolerance is not None else (f"  least {row.least:.3e} >= {row.minimum:.2e} {'PASS' if row.passed else 'FAIL'}" if row.minimum is not None else ""))
        )
        return row

    eligible: list[str] = []
    for engine in engines:
        if engine_supports_axial(engine):
            eligible.append(engine)
        else:
            record_row(Row("axial rows", engine, "", "capability", [0.0], skipped=True, note="pinned module lacks SolveConfig.source_axes"))
    if len(eligible) < 2:
        # No same-mesh pair can be qualified. Report before returning, and do
        # not solve even the lone eligible engine or claim an axial pass.
        for engine in eligible:
            record_row(Row("axial rows", engine, "", "availability", [0.0], skipped=True, note="fewer than two axial-capable engines available here"))
        return {"rows": rows, "timings": timings, "level_errors": errors_by_level, "verdict": "skipped"}
    engines = eligible

    def solve_axial(engine: str, record: Mapping[str, Any], tag: str) -> Solved:
        solved = solve(engine, record, AXIAL_CHANNELS)
        timings[f"{tag}-{engine}"] = solved.wall_seconds
        return solved

    def dipole(solved: Solved, **kwargs: Any) -> np.ndarray:
        return analytic_observations(solved, "oscillating", **kwargs)

    pairs = [(a, b) for index, a in enumerate(engines) for b in engines[index + 1 :]]
    z_axes = {"front": (0.0, 0.0, 1.0), "back": (0.0, 0.0, -1.0)}

    # Full domain on the ladder: front - back against the analytic oscillating sphere.
    reference: dict[str, Solved] = {}
    for level in range(len(LADDER)):
        points, triangles, tags = sphere_mesh(level, split=True)
        record = record_for(gmsh22(points, triangles, tags), HEMISPHERE_TAGS)
        for engine in engines:
            solved = solve_axial(engine, record, f"axial-L{level}")
            record_row(axial_axes_row(f"oscillating sphere L{level}: axes", engine, solved, z_axes))
            errors = relative_error(solved.combined(OSCILLATION_ALONG_Z), dipole(solved))
            errors_by_level[(engine, level)] = errors
            record_row(Row(f"oscillating sphere L{level} ({len(triangles)} tri), front - back", engine, "analytic", "complex, all points", errors.tolist(), tolerance=AXIAL_ANALYTIC_CEILINGS[level], note="fixed ceiling, from the measured ladder"))
            if level == REFERENCE_LEVEL:
                reference[engine] = solved
                wrong = relative_error(solved.combined({"front": 1.0, "back": 1.0}), dipole(solved))
                record_row(Row("oscillating sphere: front + back is not the dipole", engine, "analytic", "complex, all points", wrong.tolist(), minimum=10.0 * EXACT_TOLERANCE, note="non-vacuity: the wrong polarity is far from the analytic answer"))
    last = len(LADDER) - 1
    for engine in engines:
        series = [float(np.max(errors_by_level[(engine, level)])) for level in range(len(LADDER))]
        record_row(Row(f"oscillating sphere: observed order, L0 to L{last}", engine, "refinement", "order in element size", [observed_order(series)], minimum=MINIMUM_ORDER, note="worst errors " + ", ".join(f"{value:.3e}" for value in series)))

    for a, b in pairs:
        for label, weights in (("front", {"front": 1.0}), ("back", {"back": 1.0}), ("front - back", OSCILLATION_ALONG_Z)):
            errors = relative_error(reference[a].combined(weights), reference[b].combined(weights))
            record_row(Row(f"same mesh: axial hemispheres, {label}", a, b, "complex per channel" if len(weights) == 1 else "complex channel difference", errors.tolist(), tolerance=pair_tolerance(a, b, AXIAL_SAME_MESH_TOLERANCE)))

    # Reduced domains, exactly as a CAD author returns them: the axes lie in the
    # symmetry subspace, so the reduction is executed natively.
    points, triangles, tags = sphere_mesh(REFERENCE_LEVEL, split=True)
    reduced_solved: dict[tuple[str, ...], dict[str, Solved]] = {}
    for planes in (("x0",), ("x0", "y0")):
        cut_points, cut_triangles, cut_tags = keep_side(points, triangles, tags, planes)
        cut = record_for(gmsh22(cut_points, cut_triangles, cut_tags), HEMISPHERE_TAGS, domain_planes=planes)
        reduced_solved[planes] = {}
        for engine in engines:
            solved = solve_axial(engine, cut, f"axial-{'+'.join(planes)}")
            reduced_solved[planes][engine] = solved
            record_row(axial_axes_row(f"{'+'.join(planes)} oscillating sphere: axes", engine, solved, z_axes))
            errors = relative_error(solved.combined(OSCILLATION_ALONG_Z), dipole(solved))
            record_row(Row(f"{'+'.join(planes)} oscillating sphere, front - back", engine, "analytic", "complex, all points", errors.tolist(), tolerance=AXIAL_ANALYTIC_CEILINGS[REFERENCE_LEVEL], note="reduced domain executed natively"))
            errors = relative_error(solved.combined(OSCILLATION_ALONG_Z), reference[engine].combined(OSCILLATION_ALONG_Z))
            record_row(Row(f"{'+'.join(planes)} oscillating sphere, front - back", engine, "whole", "complex, all points", errors.tolist(), tolerance=EXACT_TOLERANCE, note="the same engine, reduced against whole"))
        for a, b in pairs:
            errors = relative_error(reduced_solved[planes][a].combined(OSCILLATION_ALONG_Z), reduced_solved[planes][b].combined(OSCILLATION_ALONG_Z))
            record_row(Row(f"same mesh: {'+'.join(planes)} axial hemispheres, front - back", a, b, "complex channel difference", errors.tolist(), tolerance=pair_tolerance(a, b, AXIAL_SAME_MESH_TOLERANCE)))

    # The whole fixture turned to a non-axis angle, frame left as it is: the
    # inferred axes are +-R z, and the analytic dipole points along R z.
    tilted_points = points @ TILT_ROTATION.T
    tilted = record_for(gmsh22(tilted_points, triangles, tags), HEMISPHERE_TAGS)
    tilted_axis = TILT_ROTATION[:, 2]
    tilted_axes = {"front": tilted_axis, "back": -tilted_axis}
    tilted_solved: dict[str, Solved] = {}
    for engine in engines:
        if engine.startswith("beat-"):
            record_row(beat_refusal_row("tilted oscillating sphere", engine, tilted, AXIAL_CHANNELS))
            continue
        solved = solve_axial(engine, tilted, "axial-tilted")
        tilted_solved[engine] = solved
        record_row(axial_axes_row("tilted oscillating sphere: axes", engine, solved, tilted_axes))
        errors = relative_error(solved.combined(OSCILLATION_ALONG_Z), dipole(solved, axis=tilted_axis))
        record_row(Row("tilted oscillating sphere, front - back", engine, "analytic", "complex, all points", errors.tolist(), tolerance=AXIAL_ANALYTIC_CEILINGS[REFERENCE_LEVEL], note="axes on none of X, Y, Z; the analytic dipole is turned with them"))
    tilted_pairs = [(a, b) for a, b in pairs if a in tilted_solved and b in tilted_solved]
    for a, b in tilted_pairs:
        errors = relative_error(tilted_solved[a].combined(OSCILLATION_ALONG_Z), tilted_solved[b].combined(OSCILLATION_ALONG_Z))
        record_row(Row("same mesh: tilted axial hemispheres, front - back", a, b, "complex channel difference", errors.tolist(), tolerance=pair_tolerance(a, b, AXIAL_SAME_MESH_TOLERANCE)))
    return {"rows": rows, "timings": timings, "level_errors": errors_by_level, "verdict": "failed" if any(row.passed is False for row in rows) else "passed"}


def beat_refusal_row(fixture: str, engine: str, record: Mapping[str, Any], channels: Sequence[Mapping[str, Any]]) -> Row:
    """BEAT drives +-z only: a tilted axial source must be refused by name, never solved."""

    from server.solver.beat import BeatUnavailable
    from server.solver.beat_imported import ImportedBeatRefusal, imported_beat_preflight

    reason = imported_beat_preflight(record, record["_execution_msh_text"], channels)
    refused_at_run = False
    message = ""
    try:
        asyncio.run(
            engine_adapter(engine).run(
                request_for(record, channels, engine=engine),
                cancel_cb=lambda: None,
                stage_cb=lambda *_: None,
                imported_record=dict(record),
            )
        )
    except (ImportedBeatRefusal, BeatUnavailable) as exc:
        refused_at_run, message = True, str(exc)
    ok = bool(reason) and "Axial source tag" in reason and "BEAT" in reason and refused_at_run and "Axial source tag" in message
    return Row(fixture, engine, "refusal", "refused by name", [0.0 if ok else 1.0], tolerance=0.0, note=f"preflight: {reason}")


def write_markdown(path: Path, result: Mapping[str, Any], status: Mapping[str, str], environment: Mapping[str, Any]) -> None:
    lines = [
        "# Imported CAD solving: same-mesh qualification",
        "",
        f"Generated by `scripts/qualify_imported_same_mesh.py` on {environment['generated_at']}.",
        "",
        "## Environment",
        "",
    ]
    lines += [f"- {key}: `{value}`" for key, value in environment.items() if key != "generated_at"]
    lines += ["", "Engines:", ""]
    lines += [f"- `{name}`: {state}" for name, state in status.items()]
    lines += ["", "## Discretisation error on the analytic bodies", "", "Worst complex error over every observation point and frequency, per refinement level.", "", "| Engine | Body | " + " | ".join(f"L{level}" for level in range(len(LADDER))) + " |", "| --- | --- |" + " --- |" * len(LADDER)]
    engines_seen = sorted({engine for (_kind, engine, _level) in result["level_errors"]})
    for engine in engines_seen:
        for kind in ("pulsating",):
            values = [float(np.max(result["level_errors"][(kind, engine, level)])) for level in range(len(LADDER))]
            lines.append(f"| {engine} | {kind} | " + " | ".join(f"{value:.2e}" for value in values) + " |")
    for engine in sorted({engine for (engine, _level) in result.get("axial_errors", {})}):
        values = [float(np.max(result["axial_errors"][(engine, level)])) for level in range(len(LADDER))]
        lines.append(f"| {engine} | oscillating (front - back) | " + " | ".join(f"{value:.2e}" for value in values) + " |")
    lines += ["", "Fixed analytic ceilings, from the recorded Metal ladder: " + "; ".join(f"{kind} " + ", ".join(f"L{level} {value:.1e}" for level, value in enumerate(values)) for kind, values in ANALYTIC_CEILINGS.items()) + f". Least observed order across the ladder: {MINIMUM_ORDER:g}."]
    lines += ["", "Same-mesh tolerance per level (twice the larger ceiling): " + ", ".join(f"L{level} {value:.2e}" for level, value in result["same_mesh_tolerance"].items()) + f"; exact-equivalence tolerance {EXACT_TOLERANCE:.0e}."]
    lines += ["", "## Results"]
    if "axial_verdict" in result:
        lines += ["", f"Axial verdict: **{result['axial_verdict']}**."]
    lines += ["", "| Fixture | Engine | Against | Quantity | Worst | Tolerance | Verdict |", "| --- | --- | --- | --- | --- | --- | --- |"]
    for row in result["rows"]:
        verdict = f"skip: {row.note}" if row.skipped else ("" if row.passed is None else ("pass" if row.passed else "**FAIL**"))
        if row.tolerance is not None:
            tolerance = f"{row.tolerance:.2e}"
        elif row.minimum is not None:
            tolerance = f"≥ {row.minimum:.2e} (least {row.least:.2e})"
        else:
            tolerance = ""
        worst = "—" if row.skipped else f"{row.worst:.2e}"
        lines.append(f"| {row.fixture} | {row.engine} | {row.compared_with} | {row.quantity} | {worst} | {tolerance} | {verdict} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def environment_facts() -> dict[str, Any]:
    """What the run measured: platform, interpreter, and each solver's pin.

    Repository-relative facts only; no host name or local path is recorded.
    """

    import importlib.metadata as metadata
    import platform
    import subprocess
    from datetime import datetime, timezone

    facts: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
    }
    try:
        facts["waveguide-generator"] = subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "--short=8", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        facts["waveguide-generator"] = "unknown"
    for dist in ("hornlab-metal-bem", "beat-engine", "hornlab-bempp-bem"):
        try:
            distribution = metadata.distribution(dist)
            direct = json.loads(distribution.read_text("direct_url.json") or "{}")
            commit = (direct.get("vcs_info") or {}).get("commit_id", "")[:7]
            facts[dist] = f"{distribution.version} @ {commit or 'no VCS record'}"
        except metadata.PackageNotFoundError:
            facts[dist] = "not installed"
    return facts


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--markdown", type=Path)
    parser.add_argument(
        "--skip-ingest",
        action="store_true",
        help="run only the record-level fixtures, not the real CAD returns",
    )
    parser.add_argument(
        "--require",
        action="append",
        default=[],
        choices=list(QUALIFIED_ENGINES),
        metavar="ENGINE",
        help="fail unless this engine is available (repeatable), e.g. --require beat-metal",
    )
    parser.add_argument(
        "--axial-only",
        action="store_true",
        help="run only the axial rows (oscillating sphere from two axial hemispheres, tilted copy)",
    )
    args = parser.parse_args(argv)
    status = available_engines()
    engines = [name for name in QUALIFIED_ENGINES if status.get(name) == "available"]
    print("engines:", json.dumps(status, indent=2))
    missing = [name for name in ("metal", "beat-cpu") if name not in engines]
    if missing:
        # Without both there is no pair: every same-mesh row would be absent
        # and every tolerance one engine's alone, and a run that compared
        # nothing must not report success.
        print(f"Not available here: {', '.join(missing)}. The qualification needs Metal and BEAT-CPU together.")
        return 2
    absent = [name for name in args.require if name not in engines]
    if absent:
        # A run that silently skipped a named engine would read as qualifying it.
        print(f"Required engine not available here: {', '.join(absent)}.")
        return 2
    environment = environment_facts()
    if args.axial_only:
        result = {"rows": [], "timings": {}, "level_errors": {}, "same_mesh_tolerance": {}, "reference_edge_m": 0.0}
    else:
        result = run(engines)
    axial = run_axial(engines)
    result["rows"] += axial["rows"]
    result["timings"].update(axial["timings"])
    result["axial_errors"] = axial["level_errors"]
    result["axial_verdict"] = axial["verdict"]
    print(f"Axial verdict: {result['axial_verdict']}")
    result["ingest_facts"] = {}
    if not args.skip_ingest and not args.axial_only:
        import tempfile

        from scripts.qualify_ingest_level import run_ingest_level

        def record_row(row: Row) -> Row:
            result["rows"].append(row)
            verdict = "" if row.passed is None else ("PASS" if row.passed else "FAIL")
            print(f"{row.fixture:52s} {row.engine:9s} vs {row.compared_with:12s} worst {row.worst:.3e} {verdict}")
            return row

        with tempfile.TemporaryDirectory() as tmp:
            result["ingest_facts"] = run_ingest_level(engines, Path(tmp), record_row)
    if args.json:
        args.json.write_text(
            json.dumps(
                {
                    "environment": environment,
                    "engines": status,
                    "discretisation_errors": {
                        f"{engine}/{kind}/L{level}": errors.tolist()
                        for (kind, engine, level), errors in result["level_errors"].items()
                    },
                    "analytic_ceilings": {kind: list(values) for kind, values in ANALYTIC_CEILINGS.items()},
                    "axial_errors": {
                        f"{engine}/oscillating/L{level}": errors.tolist()
                        for (engine, level), errors in result["axial_errors"].items()
                    },
                    "axial_analytic_ceilings": list(AXIAL_ANALYTIC_CEILINGS),
                    "axial_same_mesh_tolerance": AXIAL_SAME_MESH_TOLERANCE,
                    "axial_verdict": result["axial_verdict"],
                    "minimum_order": MINIMUM_ORDER,
                    "same_mesh_tolerance": result["same_mesh_tolerance"],
                    "exact_tolerance": EXACT_TOLERANCE,
                    "reference_edge_m": result["reference_edge_m"],
                    "frequencies_hz": list(FREQUENCIES_HZ),
                    "rows": [
                        {
                            "fixture": row.fixture,
                            "engine": row.engine,
                            "compared_with": row.compared_with,
                            "quantity": row.quantity,
                            "errors": row.errors,
                            "worst": None if row.skipped else row.worst,
                            "tolerance": row.tolerance,
                            "minimum": row.minimum,
                            "passed": row.passed,
                            "skipped": row.skipped,
                            "note": row.note,
                        }
                        for row in result["rows"]
                    ],
                    "timings_s": result["timings"],
                    "ingest_facts": result["ingest_facts"],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    if args.markdown:
        write_markdown(args.markdown, result, status, environment)
    failed = [row for row in result["rows"] if row.passed is False]
    for row in failed:
        # Either bound can be the one missed, and a lower-bound row has no
        # tolerance to print.
        missed = []
        if row.tolerance is not None and not row.worst <= row.tolerance:
            missed.append(f"{row.worst:.3e} > {row.tolerance:.3e}")
        if row.minimum is not None and not row.least >= row.minimum:
            missed.append(f"least {row.least:.3e} < {row.minimum:.3e}")
        print(f"FAIL: {row.fixture} ({row.engine} vs {row.compared_with}): {'; '.join(missed)}")
    if failed:
        return 1
    if result["axial_verdict"] == "skipped":
        # Match the engine-availability exit code, after writing reports so
        # skipped axial qualification cannot look like a successful run.
        print("Not available here: fewer than two axial-capable engines. Axial qualification skipped.")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

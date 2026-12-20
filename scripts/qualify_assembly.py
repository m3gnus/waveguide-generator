"""Qualification of the design assembly: the horn and its front-baffle woofers.

Every case is a real design compiled by the design-assembly producer
(``server/cadlink/intake/design_assembly.py``) with the real design mesher,
then turned into the request each engine would receive through the same
composition the model Solve uses (``compose_solve_request``):

- ``horn-only``: the horn's classic source alone. Its compiled mesh must be
  the ordinary design mesh -- identical points, connectivity and throat
  source mask after the file normalisation every prepared mesh gets.
- ``horn-woofer``: one flat piston below the mouth, in its own LF group.
- ``two-woofers``: a piston below and one spaced from it, in one LF group with
  different member delay and polarity.
- ``controls``: a recessed piston and an ATH cone, each with an exterior
  driver: the BEAT v3 request carries the horn as a prescribed ideal source
  beside the woofers' voltage ports, in one coupled request.

``--extended`` adds two cases:

- ``sketched-diaphragm``: a sketched cone woofer at fixed velocity whose
  surround moves against its cone; every request must carry the record's
  signed patch weights. It needs a mesher that builds sketched diaphragms.
- ``wired-lf``: two driven woofers wired through a series inductor, with the
  design's own crossover. Coupled engines receive the network and report its
  input impedance; the other engines are refused, as the app refuses them.

The geometry phase runs anywhere the design mesher does. The solve phase is
opt-in (``--solve``): it runs each case on every engine available here,
through the job runtime, and checks what comes back. Valid solves retain the
on-axis spectra and driver impedances. Differences from BEAT CPU are descriptive
and do not establish an acoustic acceptance threshold. Run it on a host with
Metal and a provisioned BEAT runtime:

    python scripts/qualify_assembly.py --json assembly.json
    python scripts/qualify_assembly.py --solve --require beat-cpu --require metal --json assembly.json
    python scripts/qualify_assembly.py --extended --solve --require beat-cpu --json assembly.json
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.contracts.assembly import ASSEMBLY_RECORD_FEATURE, HF_RADIATOR_ID  # noqa: E402

DESIGN_UID = "wgu_01JQ4A5SEMB7Y0000000000000"
W1 = "00000000-0000-4000-8000-00000000a001"
W2 = "00000000-0000-4000-8000-00000000a002"
G_HF = "00000000-0000-4000-8000-00000000b001"
G_LF = "00000000-0000-4000-8000-00000000b002"
N_LF = "00000000-0000-4000-8000-00000000c001"

HORN: dict[str, Any] = {
    "formula": "R-OSSE", "R": 100, "r0": 12.7, "a0": 15.5, "a": 25, "k": 2, "m": 0.85,
    "b": 0.2, "r": 0.4, "q": 3.4, "tmax": 1,
    "mesh": {"quadrants": 1234, "throat_resolution": 8, "mouth_resolution": 20,
             "rear_resolution": 40, "angular_segments": 32, "length_segments": 12},
    "enclosure": {"depth": 200, "space_l": 30, "space_t": 30, "space_r": 30, "space_b": 450,
                  "front_resolution": 30, "back_resolution": 50, "edge_radius": 10},
}

#: A bare driver with plausible small-woofer parameters; its axis is the assembly's.
DRIVER: dict[str, Any] = {
    "version": 1, "re_ohm": 6.0, "le_h": 0.0005, "bl_n_per_a": 7.0, "mmd_kg": 0.02,
    "cms_m_per_n": 0.001, "rms_n_s_per_m": 1.5,
}
MOTION_AXIS = [0.0, 0.0, 1.0]

#: The engines this harness can run, and the ones that solve exterior drivers.
QUALIFIED_ENGINES = ("beat-cpu", "beat-metal", "metal", "bempp")
COUPLED_ENGINES = frozenset({"beat-cpu", "beat-metal", "metal"})
FREQUENCIES_HZ = (200.0, 500.0, 1000.0, 2000.0)

#: Both woofers in parallel behind a series inductor (SI values).
WIRING: dict[str, Any] = {"id": N_LF, "label": "LF network", "network": {"kind": "series", "children": [
    {"kind": "L", "value": 0.0015},
    {"kind": "parallel", "children": [{"kind": "driver", "radiator_id": W1}, {"kind": "driver", "radiator_id": W2}]},
]}}
#: The design's saved crossover: the combine wire, by signal group id.
CROSSOVER: dict[str, Any] = {"members": [G_LF, G_HF], "reference": G_HF, "channels": {
    G_LF: {"lp": {"family": "lr", "order": 4, "fc_hz": 600}, "gain": {"mode": "manual", "db": -3},
           "delay": {"mode": "manual", "ms": 0}},
    G_HF: {"hp": {"family": "lr", "order": 4, "fc_hz": 600}, "gain": {"mode": "manual", "db": 0},
           "delay": {"mode": "manual", "ms": 0.1}},
}}

def _woofer(identity: str, placement: Mapping[str, Any], *, shape: Mapping[str, Any] | None = None,
            radius_mm: float = 80.0) -> dict[str, Any]:
    return {"id": identity, "label": f"Woofer {identity[-1]}", "radius_mm": radius_mm,
            "shape": dict(shape or {"kind": "piston"}), "placement": dict(placement), "resolution_mm": 25}


def _assembly(woofers: Sequence[Mapping[str, Any]], members: Sequence[Mapping[str, Any]] = (),
              drivers: Mapping[str, Any] | None = None) -> dict[str, Any]:
    groups = [{"id": G_HF, "label": "HF", "members": [{"radiator_id": HF_RADIATOR_ID}]}]
    if woofers:
        groups.append({"id": G_LF, "label": "LF", "members": list(members) or [
            {"radiator_id": woofer["id"]} for woofer in woofers]})
    assembly: dict[str, Any] = {"woofers": [dict(woofer) for woofer in woofers], "signal_groups": groups}
    if drivers:
        assembly["drivers"] = {key: {"exterior_transducer": dict(value)} for key, value in drivers.items()}
    return assembly


def _sketched_shape() -> dict[str, Any]:
    """A cone diaphragm drawn in the source editor; its surround moves against the cone."""

    from hornlab_mesher.source_contour import ContourDrive, cone
    from server.source_editor import canonical_document

    contour = cone(75, 25, cap_radius_mm=20, cap_height_mm=6, surround_width_mm=5, surround_depth_mm=-1)
    drive = ContourDrive("motor", tuple((segment.id, -0.25 if segment.id == "surround" else 1.0)
                                        for segment in contour.segments if segment.role == "moving"), "axial")
    return {"kind": "sketched", "diaphragm": canonical_document(contour, drive)}


def cases(*, extended: bool = False) -> dict[str, dict[str, Any]]:
    """The qualification designs, by case name; ``extended`` appends the sketched and wired cases."""

    below = {"anchor": "below", "gap_mm": 10}
    spaced = {"anchor": "free", "x_mm": 0, "y_mm": -400, "spacing_to": {"radiator_id": W1, "distance_mm": 175}}
    assemblies = {
        "horn-only": _assembly([]),
        "horn-woofer": _assembly([_woofer(W1, below)]),
        "two-woofers": _assembly(
            [_woofer(W1, below), _woofer(W2, spaced)],
            members=[{"radiator_id": W1}, {"radiator_id": W2, "delay_ms": 0.25, "invert": True, "weight": 0.8}],
        ),
        "controls": _assembly(
            [_woofer(W1, below, shape={"kind": "piston", "recess_mm": 10}), _woofer(W2, spaced, shape={"kind": "ath_cone"})],
            drivers={W1: DRIVER, W2: DRIVER},
        ),
    }
    if extended:
        assemblies["sketched-diaphragm"] = _assembly([_woofer(W1, below, shape=_sketched_shape())])
        assemblies["wired-lf"] = {
            **_assembly([_woofer(W1, below), _woofer(W2, spaced)], drivers={W1: DRIVER, W2: DRIVER}),
            "wiring_groups": [copy.deepcopy(WIRING)], "crossover": {"enabled": True, "spec": copy.deepcopy(CROSSOVER)},
        }
    return {name: {**copy.deepcopy(HORN), "assembly": assembly} for name, assembly in assemblies.items()}


# ---------------------------------------------------------------- compile


def compile_case(store: Any, data_dir: Path, dump: Mapping[str, Any], *, revision: int) -> dict[str, Any]:
    """Compile one design with the design-assembly producer; returns its sealed record."""

    from server.cadlink.intake.design_assembly import AssemblyBuildFence, compile_design_assembly

    outcome = asyncio.run(compile_design_assembly(
        store, data_dir, dict(dump), design_uid=DESIGN_UID, design_name="Assembly qualification",
        design_revision=revision, fence=AssemblyBuildFence(),
    ))
    if outcome.get("status") != "published":
        raise RuntimeError(f"the compile was not published: {outcome.get('status')}")
    return outcome["record"]


def compiled_mesh_text(record: Mapping[str, Any]) -> str:
    return Path(record["mesh_store_path"]).read_text(encoding="utf-8")


def horn_only_identity(record: Mapping[str, Any], dump: Mapping[str, Any]) -> dict[str, bool]:
    """Whether a horn-only compile is the ordinary design mesh, after file normalisation.

    The ordinary build goes through the same normalisation every prepared
    mesh gets; the throat is tag 2 in both, and the compiled record names it.
    """

    from server.design.schema import DesignConfig
    from server.mesh.builder import _build_sync
    from server.mesh.file_import import parse_file_mesh, prepare_file_mesh

    horn = {key: value for key, value in dump.items() if key != "assembly"}
    ordinary = _build_sync(DesignConfig.model_validate(horn).model_dump(mode="json"))
    expected, _ = prepare_file_mesh(parse_file_mesh(ordinary["msh_text"]), "m", "+z", "+y")
    return compare_meshes(parse_file_mesh(compiled_mesh_text(record)), expected,
                          compiled_throat_tag=int(record["source_tags"][HF_RADIATOR_ID]))


def compare_meshes(compiled: Any, ordinary: Any, *, compiled_throat_tag: int, ordinary_throat_tag: int = 2) -> dict[str, bool]:
    """Identical points, connectivity and throat source masks, exactly."""

    same_shape = compiled.points.shape == ordinary.points.shape and compiled.triangles.shape == ordinary.triangles.shape
    return {
        "points": bool(same_shape and np.array_equal(compiled.points, ordinary.points)),
        "connectivity": bool(same_shape and np.array_equal(compiled.triangles, ordinary.triangles)),
        "source_mask": bool(same_shape and np.array_equal(
            np.asarray(compiled.tags) == compiled_throat_tag, np.asarray(ordinary.tags) == ordinary_throat_tag)),
    }


def inventory(record: Mapping[str, Any]) -> dict[str, Any]:
    """What a compiled record offers a solve, without its paths or hashes."""

    return {
        "triangles": int(record["mesh"]["stats"]["triangle_count"]),
        "sources": {source["id"]: {"role": source["role"], "area_mm2": source["observed"]["total_area_mm2"]}
                    for source in record["sources"]},
        "radiators": {radiator["radiator_id"]: radiator["state"] for radiator in record["radiators"]},
        "excitations": [excitation["id"] for excitation in record["excitations"]],
        "signal_groups": {group["label"]: list(group["members"]) for group in record["signal_groups"]},
        "symmetry": record["symmetry"].get("solved_domain"),
    }


# ---------------------------------------------------------------- setups


def solve_setup(record: Mapping[str, Any], assembly: Mapping[str, Any], engine: str) -> tuple[dict[str, Any], str | None]:
    """The setup the front end sends for one engine, with its explanation if drivers fall back.

    Drivers bind to radiators by identity. Engines without coupled exterior
    drivers solve every radiator at its prescribed velocity, and say so; a
    wired design retains its drivers so the runtime can check eligibility.
    """

    drivers = assembly.get("drivers") or {}
    wiring = assembly.get("wiring_groups") or []
    coupled = engine in COUPLED_ENGINES or bool(wiring)
    channels = []
    for excitation in record["excitations"]:
        channel: dict[str, Any] = {"id": excitation["id"], "source_ids": list(excitation["source_ids"]),
                                   "motion": excitation["motion"]}
        weights = excitation.get("patch_weights") or {}
        # Unit weights are the default; signed sketch weights must reach the request.
        if any(weight != 1.0 for weight in weights.values()):
            channel["patch_weights"] = dict(weights)
        if coupled and excitation["id"] in drivers:
            channel["exterior_transducer"] = {**drivers[excitation["id"]]["exterior_transducer"], "motion_axis": MOTION_AXIS}
        channels.append(channel)
    compiled = {channel["id"] for channel in channels}
    groups = []
    for group in assembly["signal_groups"]:
        members = [member for member in group["members"] if member["radiator_id"] in compiled]
        if not members:
            continue
        processing = {member["radiator_id"]: {key: member[key] for key in ("weight", "delay_ms", "invert") if key in member}
                      for member in members}
        groups.append({"id": group["id"], "label": group["label"], "channel_ids": [m["radiator_id"] for m in members],
                       "member_processing": processing})
    geometry: dict[str, Any] = {"required_features": [ASSEMBLY_RECORD_FEATURE], "drive_channels": channels,
                                "driver_groups": groups}
    if any("exterior_transducer" in channel for channel in channels):
        geometry["drive_voltage_v"] = 2.83
    if wiring:
        geometry["wiring_groups"] = copy.deepcopy(list(wiring))
    crossover = assembly.get("crossover") or {}
    if crossover.get("enabled") and crossover.get("spec"):
        geometry["combine"] = copy.deepcopy(crossover["spec"])
    elif len(groups) == 2:
        hf, lf = groups[0]["id"], groups[1]["id"]
        geometry["combine"] = {"members": [lf, hf], "reference": hf, "channels": {
            lf: {"lp": {"family": "lr", "order": 4, "fc_hz": 800}},
            hf: {"hp": {"family": "lr", "order": 4, "fc_hz": 800}}}}
    notice = None
    if drivers and not coupled:
        notice = f"{engine} solves every radiator at its prescribed velocity; the drivers need BEAT or Metal-BEM."
    setup = {"schema_version": 1, "geometry": geometry, "options": {
        "engine": engine, "frequencies_hz": list(FREQUENCIES_HZ),
        "polar_config": {"enabled_axes": ["horizontal", "vertical"], "spherical_theta_count": 5, "spherical_phi_count": 8}}}
    return setup, notice


def compose(record: Mapping[str, Any], setup: Mapping[str, Any], *, client_request_id: str) -> Any:
    """The request the model Solve makes of this record and setup."""

    from server.cadlink.joblane.project_setup import compose_solve_request
    from server.jobs.imported_setup import validate_setup

    return compose_solve_request(validate_setup(dict(setup)), record, client_request_id=client_request_id)


def coupled_plan(record: Mapping[str, Any], request: Any, engine: str = "beat-cpu") -> dict[str, Any]:
    """The one v3 request a coupled solve sends: prescribed sources beside driver ports.

    The geometry preflight is the engine's own: BEAT CPU's float64 wire, or
    the float32 wire BEAT Metal and Metal-BEM share.
    """

    from server.solver import beat_transducer_imported as transducers

    msh_text = compiled_mesh_text(record)
    channels = list(request.geometry.drive_channels)
    sources, ports, indices = transducers.excitation_plan(record, msh_text, channels)
    drivers = transducers.drivers_for(record, channels)
    return {
        "ideal_source_count": len(sources),
        "ports": list(ports),
        "driver_ports": [driver.port_id for driver in drivers],
        "channel_ports": {key: list(value) for key, value in indices.items()},
        "preflight": transducers.preflight(record, msh_text, channels,
                                           backend="cpu" if engine == "beat-cpu" else "metal"),
    }


def geometry_phase(data_dir: Path, engines: Sequence[str] = QUALIFIED_ENGINES, *, extended: bool = False) -> dict[str, Any]:
    """Compile every case and compose every engine's request; nothing is solved.

    A design the producer refuses (an older mesher and a sketch) is reported,
    not skipped; so is each engine the app refuses for a case.
    """

    from server.cadlink.store import CadLinkStore
    from server.mesh.builder import AssemblyRefusal

    store = CadLinkStore.for_data_dir(data_dir)
    store.initialize()
    report: dict[str, Any] = {"cases": {}, "refused": {}}
    try:
        for revision, (name, dump) in enumerate(cases(extended=extended).items(), start=1):
            try:
                record = compile_case(store, data_dir, dump, revision=revision)
            except AssemblyRefusal as exc:
                report["refused"][name] = str(exc)
                continue
            entry: dict[str, Any] = {"record": record, "dump": dump, "inventory": inventory(record), "requests": {}}
            if name == "horn-only":
                entry["horn_only_identity"] = horn_only_identity(record, dump)
            for engine in engines:
                setup, notice = solve_setup(record, dump["assembly"], engine)
                request = compose(record, setup, client_request_id=f"qualify-{name}-{engine}")
                summary: dict[str, Any] = {"setup": setup, "notice": notice, "request": request,
                                           "transducer_channels": [channel.id for channel in request.geometry.drive_channels
                                                                   if channel.exterior_transducer is not None]}
                if summary["transducer_channels"] and engine in COUPLED_ENGINES:
                    summary["coupled_plan"] = coupled_plan(record, request, engine)
                entry["requests"][engine] = summary
            report["cases"][name] = entry
    finally:
        store.close()
    return report


def geometry_verdicts(report: Mapping[str, Any]) -> list[str]:
    """Every geometry-phase failure, as a sentence; empty when the phase passes."""

    from server.design.schema import AssemblyWiringGroup
    from server.solve_request import ChannelCombineSpec

    failures = [f"{name}: the design did not compile: {reason}" for name, reason in report.get("refused", {}).items()]
    for name, entry in report["cases"].items():
        identity = entry.get("horn_only_identity")
        if identity is not None:
            failures += [f"{name}: compiled horn-only {key} differ from the ordinary design mesh"
                         for key, same in identity.items() if not same]
        assembly = entry["dump"]["assembly"]
        wanted = [HF_RADIATOR_ID, *(woofer["id"] for woofer in assembly["woofers"] if woofer.get("enabled", True))]
        if entry["inventory"]["excitations"] != wanted:
            failures.append(f"{name}: excitations {entry['inventory']['excitations']} are not the radiators {wanted}")
        wiring = [AssemblyWiringGroup.model_validate(group) for group in assembly.get("wiring_groups") or []]
        crossover = assembly.get("crossover") or {}
        weights = {excitation["id"]: excitation.get("patch_weights") or dict.fromkeys(excitation["source_ids"], 1.0)
                   for excitation in entry["record"]["excitations"]}
        for woofer in assembly["woofers"]:
            shape = woofer.get("shape", {})
            if shape.get("kind") == "sketched" and woofer.get("enabled", True):
                expected = {f"{woofer['id']}/{key}": value
                            for key, value in shape["diaphragm"]["drive"]["weights"].items()}
                if weights.get(woofer["id"]) != expected:
                    failures.append(f"{name}: compiled patch weights differ from the sketch drive")
        for engine, summary in entry["requests"].items():
            geometry = summary["request"].geometry
            if list(geometry.wiring_groups) != wiring:
                failures.append(f"{name}/{engine}: the wiring networks are not the design's")
            if crossover.get("enabled") and crossover.get("spec") and geometry.combine != ChannelCombineSpec.model_validate(crossover["spec"]):
                failures.append(f"{name}/{engine}: the combined result is not the design's crossover")
            for channel in geometry.drive_channels:
                if (channel.patch_weights or dict.fromkeys(channel.source_ids, 1.0)) != weights.get(channel.id):
                    failures.append(f"{name}/{engine}: patch weights of {channel.id} are not the compiled excitation's")
            drivers = set((assembly.get("drivers") or {}))
            if (engine in COUPLED_ENGINES or wiring) and set(summary["transducer_channels"]) != drivers:
                failures.append(f"{name}/{engine}: drivers {sorted(drivers)} are not all coupled")
            if not wiring and engine not in COUPLED_ENGINES and summary["transducer_channels"]:
                failures.append(f"{name}/{engine}: a prescribed-velocity engine was sent exterior drivers")
            if drivers and not wiring and engine not in COUPLED_ENGINES and not summary["notice"]:
                failures.append(f"{name}/{engine}: the prescribed-velocity fallback is not explained")
            wanted_processing = {member["radiator_id"]: {"weight": float(member.get("weight", 1.0)),
                                                         "delay_ms": float(member.get("delay_ms", 0.0)),
                                                         "invert": bool(member.get("invert", False))}
                                 for group in assembly["signal_groups"] for member in group["members"]}
            sent = {channel: item.model_dump() for group in summary["request"].geometry.driver_groups or []
                    for channel, item in (group.member_processing or {}).items()}
            for channel, item in sent.items():
                if item != wanted_processing.get(channel):
                    failures.append(f"{name}/{engine}: member processing of {channel} is {item}, not {wanted_processing.get(channel)}")
            if set(sent) != set(entry["inventory"]["excitations"]):
                failures.append(f"{name}/{engine}: member processing names {sorted(sent)}, not every compiled radiator")
            plan = summary.get("coupled_plan")
            if plan is not None:
                if plan["preflight"] is not None:
                    failures.append(f"{name}/{engine}: the coupled preflight refused: {plan['preflight']}")
                if plan["ideal_source_count"] < 1:
                    failures.append(f"{name}/{engine}: the horn is not a prescribed ideal source of the coupled request")
                if not set(plan["driver_ports"]) <= set(plan["ports"]):
                    failures.append(f"{name}/{engine}: a driver port is missing from the excitation order")
                if len(set(plan["ports"])) != len(plan["ports"]):
                    failures.append(f"{name}/{engine}: the excitation order repeats a port")
    return failures


# ---------------------------------------------------------------- solve


def available_engines() -> dict[str, str]:
    from server.engines.registry import detect_engines

    status = {}
    for info in detect_engines():
        if info.name in QUALIFIED_ENGINES:
            status[info.name] = "available" if info.available else f"unavailable: {info.reason}"
    return status


def result_findings(results: Mapping[str, Any], *, channel_ids: Sequence[str], driver_ids: Sequence[str],
                    combined_id: str | None, frequencies_hz: Sequence[float] = FREQUENCIES_HZ,
                    polar_axes: Sequence[str] = ("horizontal", "vertical"), angle_count: int | None = None) -> list[str]:
    """What is wrong with one finished job's results, as sentences."""

    findings: list[str] = []
    expected = np.asarray(frequencies_hz, dtype=float)

    def finite(value: Any, shape: tuple[int, ...]) -> bool:
        try:
            array = np.asarray(value, dtype=object)
            return (array.shape == shape and array.size > 0
                    and all(type(item) in {float, int} and math.isfinite(item) for item in array.flat))
        except (TypeError, ValueError):
            return False

    def axis(block: Mapping[str, Any]) -> bool:
        values = block.get("frequencies")
        return finite(values, expected.shape) and np.allclose(values, expected, rtol=0, atol=1e-8)

    channels = results.get("channels") if isinstance(results.get("channels"), Mapping) else {}
    for channel_id in [*channel_ids, *([combined_id] if combined_id else [])]:
        if channel_id not in channels:
            findings.append(f"channel {channel_id} is missing from the results")
            continue
        channel = channels[channel_id] if isinstance(channels[channel_id], Mapping) else {}
        spl = channel.get("spl_on_axis")
        if (not isinstance(spl, Mapping) or not axis(channel) or not axis(spl)
                or not finite(spl.get("spl"), expected.shape) or not finite(spl.get("phase_degrees"), expected.shape)):
            findings.append(f"channel {channel_id} lacks finite SPL/phase at every requested frequency")
        patterns = channel.get("directivity")
        phases = channel.get("directivity_phase")
        for plane in polar_axes:
            for label, block in (("directivity", patterns), ("directivity phase", phases)):
                values = block.get(plane) if isinstance(block, Mapping) else None
                try:
                    points = angle_count if angle_count is not None else len(values[0])
                except (TypeError, IndexError):
                    points = 0
                if not finite(values, (len(expected), points, 2)):
                    findings.append(f"channel {channel_id} lacks finite {plane} {label} with the requested dimensions")
        metadata = channel.get("metadata")
        if isinstance(metadata, Mapping) and (metadata.get("failures") or metadata.get("failure_count")
                                              or metadata.get("partial_success")):
            findings.append(f"channel {channel_id} reports solve/postprocessing failures")
    metadata = results.get("metadata")
    if isinstance(metadata, Mapping) and (metadata.get("failures") or metadata.get("failure_count") or metadata.get("partial_success")):
        findings.append("the result envelope reports solve/postprocessing failures")
    for driver_id in driver_ids:
        channel = channels.get(driver_id) if isinstance(channels.get(driver_id), Mapping) else {}
        impedance = channel.get("impedance")
        metadata = channel.get("metadata") if isinstance(channel.get("metadata"), Mapping) else {}
        if (not isinstance(impedance, Mapping) or not axis(impedance)
                or not finite(impedance.get("real"), expected.shape)
                or not finite(impedance.get("imaginary"), expected.shape)
                or metadata.get("impedance_quantity") != "electrical_input_impedance"
                or metadata.get("impedance_units") != "ohms"):
            findings.append(f"driver channel {driver_id} lacks finite electrical impedance at every requested frequency")
    return findings


def spectra(results, channel_ids, driver_ids, combined_id):
    """Retain only validated on-axis quantities, keyed by stable channel identity.

    ``basis`` is what the pressure is per: a channel's own source normalization,
    or for a derived channel its members' (engines differ, e.g. unit velocity
    against unit acceleration), so only like quantities are compared.
    """

    def basis(channel, seen=()):
        metadata = channel.get("metadata") if isinstance(channel, Mapping) else None
        metadata = metadata if isinstance(metadata, Mapping) else {}
        members = metadata.get("derived_from_channels")
        if metadata.get("source_normalization") is None and isinstance(members, list):
            # An unreadable or cyclic member is an unknown basis, never a crash.
            return "+".join(sorted(
                "unknown" if not isinstance(member, str) or member in seen
                else str(basis(results["channels"].get(member), (*seen, member)))
                for member in members))
        return metadata.get("source_normalization")

    output = {}
    for key in [*channel_ids, *([combined_id] if combined_id else [])]:
        channel = results["channels"][key]
        axis = channel["spl_on_axis"]
        output[key] = {"hz": axis["frequencies"], "spl_db": axis["spl"], "phase_deg": axis["phase_degrees"],
                       "basis": basis(channel)}
        if key in driver_ids:
            z = channel["impedance"]
            output[key].update(real_ohm=z["real"], imag_ohm=z["imaginary"])
    return output


def comparable(reference, candidate):
    return (reference.geometry == candidate.geometry
            and reference.options.model_dump(exclude={"engine"}) == candidate.options.model_dump(exclude={"engine"}))


def compare_spectra(reference, candidate):
    """Compare like excitations only, including phase across the wrap boundary."""
    if reference.keys() != candidate.keys():
        return None
    comparisons = {}
    for key, base in reference.items():
        other = candidate[key]
        if (base.keys() != other.keys() or base.get("basis") != other.get("basis")
                or not np.array_equal(base["hz"], other["hz"])):
            return None
        delta = {field: np.asarray(other[field]) - np.asarray(base[field])
                 for field in base if field not in ("hz", "basis")}
        row = {"max_abs_spl_db": float(np.max(np.abs(delta["spl_db"]))),
               "max_abs_phase_deg": float(np.max(np.abs((delta["phase_deg"] + 180) % 360 - 180)))}
        if "real_ohm" in delta:
            row["max_abs_impedance_ohm"] = float(np.max(np.hypot(delta["real_ohm"], delta["imag_ohm"])))
        comparisons[key] = row
    return comparisons


async def _solve(data_dir: Path, report: Mapping[str, Any], engines: Sequence[str], timeout_s: float,
                 *, on_result: Any = None) -> dict[str, Any]:
    """Run ordinary jobs; optionally inspect a completed job's retained bases.

    ``on_result(runtime, job_id, results, request)`` is awaited before the runtime closes,
    so measurement harnesses can reuse this driver without another job loop.
    """
    from server.cadlink.store import CadLinkStore
    from server.engines.registry import EngineRegistry
    from server.jobs.runtime import JobRuntime
    from server.jobs.store import JobStore

    cad = CadLinkStore.for_data_dir(data_dir)
    cad.initialize()
    runtime = JobRuntime(JobStore.for_data_dir(data_dir), engine_registry=EngineRegistry(), cadlink_store=cad)
    runtime.store.initialize()
    await runtime.start()
    solved: dict[str, Any] = {}
    try:
        for name, entry in report["cases"].items():
            for engine in engines:
                summary = entry["requests"][engine]
                request = summary["request"]
                started = time.monotonic()
                outcome: dict[str, Any] = {"status": "failed", "notice": summary["notice"], "findings": []}
                try:
                    # The same read-only capability/admission owner as the app.
                    # Installed modules alone do not establish support for this case.
                    plan = await runtime.plan_imported(request)
                    if getattr(request.geometry, "wiring_groups", None) and engine not in COUPLED_ENGINES:
                        verdict = next((item for item in plan.get("engines", []) if item["name"] == engine), {})
                        reason = verdict.get("reason") or ""
                        if (plan["engine"] is None and verdict.get("solves") is False
                                and verdict.get("stage") == "capability"
                                and verdict.get("code") == "imported_feature_unsupported_by_engine"
                                and "coupled exterior transducers" in reason):
                            outcome.update(status="not-applicable", reason=reason, expected_refusal=True)
                        elif (plan["engine"] is None and verdict.get("solves") is False
                              and verdict.get("stage") == "declaration"
                              and verdict.get("code") == "imported_engine_unsupported"):
                            # This engine cannot even take imported geometry. It never
                            # reached the wiring check, so do not credit it under --require.
                            outcome.update(status="not-applicable", reason=reason, code=verdict["code"])
                        else:
                            outcome["findings"].append("runtime did not refuse unsupported wiring as expected")
                        solved[f"{name}/{engine}"] = outcome
                        continue
                    if plan["engine"] != engine:
                        outcome.update(status="not-applicable", reason=plan["reason"], code=plan.get("code"))
                        solved[f"{name}/{engine}"] = outcome
                        continue
                    job_id = await runtime.submit(request)
                    job = await runtime.get_job(job_id)
                    while job["status"] not in {"complete", "error", "cancelled"}:
                        if time.monotonic() - started > timeout_s:
                            await runtime.stop(job_id)
                            outcome["findings"] = ["the solve exceeded its qualification timeout"]
                            break
                        await asyncio.sleep(0.5)
                        job = await runtime.get_job(job_id)
                    outcome["status"] = job["status"]
                    if job["status"] == "complete":
                        results = await runtime.get_results(job_id)
                        combine = request.geometry.combine
                        polar = request.options.polar_config
                        # A wiring network is a result channel with its own input impedance.
                        # Measurement harnesses reuse this loop with requests that predate wiring.
                        networks = [group.id for group in getattr(request.geometry, "wiring_groups", None) or []]
                        channel_ids = [channel.id for channel in request.geometry.drive_channels] + networks
                        driver_ids = [*summary["transducer_channels"], *networks]
                        combined_id = getattr(combine, "id", None)
                        outcome["findings"] = result_findings(
                            results,
                            channel_ids=channel_ids,
                            driver_ids=driver_ids,
                            combined_id=combined_id,
                            frequencies_hz=request.options.frequencies_hz, polar_axes=polar.enabled_axes,
                            angle_count=polar.angle_range[2])
                        if not outcome["findings"] and on_result is None:
                            outcome["spectra"] = spectra(results, channel_ids, driver_ids, combined_id)
                        if on_result is not None:
                            outcome["measurement"] = await on_result(runtime, job_id, results, request)
                    elif not outcome["findings"]:
                        outcome["findings"] = [f"the job ended {job['status']}: {job.get('error') or ''}".strip()]
                except Exception as exc:
                    outcome["findings"] = [f"{type(exc).__name__}: {exc}"]
                outcome["wall_seconds"] = round(time.monotonic() - started, 2)
                solved[f"{name}/{engine}"] = outcome
    finally:
        await runtime.shutdown()
        cad.close()
    for name in report["cases"]:
        reference = solved.get(f"{name}/beat-cpu", {}).get("spectra")
        for engine in engines:
            outcome = solved[f"{name}/{engine}"]
            if engine == "beat-cpu" or "spectra" not in outcome:
                continue
            if not reference:
                outcome["comparison_skipped"] = "BEAT CPU reference unavailable."
                continue
            requests = report["cases"][name]["requests"]
            if not comparable(requests["beat-cpu"]["request"], requests[engine]["request"]):
                outcome["comparison_skipped"] = "Geometry, excitation, processing or solver options differ from BEAT CPU."
                continue
            delta = compare_spectra(reference, outcome["spectra"])
            bases = {key: (reference[key].get("basis"), spectrum.get("basis"))
                     for key, spectrum in outcome["spectra"].items() if key in reference}
            if delta is None and any(ours != theirs for ours, theirs in bases.values()):
                outcome["comparison_skipped"] = (
                    "Pressure is per a different source basis than BEAT CPU's: "
                    + "; ".join(f"{key}: {theirs} vs {ours}" for key, (ours, theirs) in sorted(bases.items())
                                if ours != theirs) + ".")
            elif delta is None:
                outcome["comparison_skipped"] = "Channels, quantities or frequencies differ from BEAT CPU."
            else:
                outcome["difference_from_beat_cpu"] = delta
    return solved


# ---------------------------------------------------------------- report


def public_report(report: Mapping[str, Any], solved: Mapping[str, Any] | None, failures: Sequence[str]) -> dict[str, Any]:
    """The JSON evidence: no local paths, no hashes of this host's files."""

    return {
        "verdict": "pass" if not failures else "fail",
        "failures": list(failures),
        "cases": {name: {
            "inventory": entry["inventory"],
            **({"horn_only_identity": entry["horn_only_identity"]} if "horn_only_identity" in entry else {}),
            "requests": {engine: {
                "notice": summary["notice"],
                "transducer_channels": summary["transducer_channels"],
                **({"coupled_plan": {key: value for key, value in summary["coupled_plan"].items()}}
                   if "coupled_plan" in summary else {}),
            } for engine, summary in entry["requests"].items()},
        } for name, entry in report["cases"].items()},
        **({"refused": dict(report["refused"])} if report.get("refused") else {}),
        **({"solves": dict(solved)} if solved is not None else {}),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--solve", action="store_true", help="also solve every case on the engines available here")
    parser.add_argument("--extended", action="store_true",
                        help="also qualify a sketched diaphragm and wired LF drivers with their crossover")
    parser.add_argument("--require", action="append", default=[], choices=QUALIFIED_ENGINES,
                        help="fail unless this engine is available (repeatable)")
    parser.add_argument("--timeout", type=float, default=1800.0, help="seconds allowed per solve")
    parser.add_argument("--json", type=Path, help="write the evidence here")
    args = parser.parse_args(argv)

    from server.platform.temp_session import TemporarySession

    session = TemporarySession.create()
    session.activate()
    try:
        return _run(args, session.path)
    finally:
        session.close(remove=True)


def _run(args: argparse.Namespace, session_path: Path) -> int:
    with tempfile.TemporaryDirectory(prefix="wg-qualify-assembly-", dir=session_path) as folder:
        data_dir = Path(folder)
        report = geometry_phase(data_dir, extended=args.extended)
        failures = geometry_verdicts(report)
        solved = None
        if args.solve:
            status = available_engines()
            missing = [engine for engine in args.require if status.get(engine) != "available"]
            failures += [f"{engine} is required but {status.get(engine, 'not detected')}" for engine in missing]
            engines = [engine for engine in QUALIFIED_ENGINES if status.get(engine) == "available"]
            solved = asyncio.run(_solve(data_dir, report, engines, args.timeout)) if engines else {}
            for name in report["cases"]:
                for engine in QUALIFIED_ENGINES:
                    key = f"{name}/{engine}"
                    if key not in solved:
                        solved[key] = {"status": "unavailable", "reason": status.get(engine, "not detected"), "findings": []}
                    if engine in args.require and solved[key]["status"] != "complete" and not solved[key].get("expected_refusal"):
                        failures.append(f"{key}: required engine did not complete this case ({solved[key]['status']})")
            failures += [f"{key}: {finding}" for key, outcome in solved.items() for finding in outcome["findings"]]
        evidence = public_report(report, solved, failures)
    text = json.dumps(evidence, indent=2, sort_keys=True)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8")
    print(text if not args.json else f"{evidence['verdict']}: {len(failures)} failure(s); evidence in {args.json.name}")
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())

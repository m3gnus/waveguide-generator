"""Name every ATH setting that a new import drops, or reads differently from ATH.

Notes only: nothing here changes a design. The measurements are ATH V2026-09a's.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .solve_block import _ATH_POLAR_PREFIX, _classify_block, _items, _js_number, _parse_range

logger = logging.getLogger(__name__)

Note = tuple[str, str, str]

_PLAIN_NUMBER = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_FREQUENCY_KEYS = {"f1", "F1", "f2", "F2", "NumFrequencies", "SimType"}
_FILE_NOTE = "ATH's own file, report and mesh program settings are not used: WG has its own exports and mesh."
_LE_NOTE = "ATH's driver model (LE) is not used: WG solves with a plain driven source. Choose a driver in WG instead."
#: Settings ATH reads only as ``Morph.<name>``/``GCurve.<name>``, never from a block.
UNUSED_BLOCKS = ("Morph", "GCurve", "GCURVE")
#: The end of a sweep the file leaves open: the editor's panel fills in 16 kHz, a request without it 20 kHz.
_OPEN_END = "16,000 Hz (20,000 Hz from the command line)"
#: Solver items WG has no use for. Anything else under ``ABEC.`` gets the general note.
_SOLVER_NOTES = {
    "MeshFrequency": "ABEC.MeshFrequency is not used: WG sizes the mesh by the resolutions in mm only.",
    "Curves": "ABEC.Curves is not used: WG has its own result curves.",
    "Contours": "ABEC.Contours is not used: WG has its own field plot.",
}


def dropped_item_notes(items: Iterable[tuple[str, str, str]], number: Callable[[str], float | None]) -> list[Note]:
    """WG's wording for what the mesher reports as ignored.

    WG does use the sweep and the polar maps, so ``solver_notes`` judges those.
    """

    notes: list[Note] = []
    for name, value, reason in items:
        if any(part.startswith("_") for part in name.split(":", 1)[0].split(".")):
            continue  # switched off by the author
        family, _, member = name.partition(".")
        member = member.split(":", 1)[0]
        if name.startswith(_ATH_POLAR_PREFIX) or name == "Scale.Z":
            continue
        if family == "Output" and number(value) == 0:
            continue  # an export ATH does not write either
        if family in {"ABEC", "Simulation"}:
            if member in _FREQUENCY_KEYS:
                continue
            if member == "Abscissa":
                if number(value) == 1:
                    continue
                note = f"{name} = {value} is not used: WG spaces the frequencies logarithmically. Change it in Solve options."
            elif member == "SimProfile":
                if (profile := number(value)) is not None and profile < 0:
                    continue
                note = (f"{name} = {value} is not used: ATH would solve this one profile as a round horn. "
                        "WG solves the horn itself.")
            else:
                note = _SOLVER_NOTES.get(member, f"{name} is not used: WG has its own solve settings.")
        elif family == "LE":
            note = _LE_NOTE
        elif (family in {"Output", "Gmsh", "OutputRootDir", "MeshCmd", "GnuplotPath"}
              or name.split(":", 1)[0] in {"Report", "GridExport", "FRDExport", "RespExport"}
              or name in {"Mesh.Algorithm", "Mesh.Binary", "Mesh.MshFileVersion", "Mesh.Wireframe"}):
            note = _FILE_NOTE
        else:
            note = f"{name} is not used: {reason}."
        notes.append((name, value, note))
    return notes


def solver_notes(simulation: Mapping[str, Any], blocks: Mapping[str, Any],
                 number: Callable[[str], float | None]) -> list[Note]:
    """The frequency sweep and polar maps, where WG solves something else."""

    return _sweep_notes(simulation, number) + _polar_notes(blocks)


def _sweep_notes(simulation: Mapping[str, Any], number: Callable[[str], float | None]) -> list[Note]:
    from .defaults import default_sweep_start_hz

    stated = {key: simulation.get(key) for key in ("f1", "f2", "num_frequencies")}
    if all(value is None for value in stated.values()):
        return [("ABEC.f1", "",
                 f"The file gives no frequency range (ABEC.f1, f2). WG solves {default_sweep_start_hz():g} to {_OPEN_END} at 32 points; "
                 "ATH would use 800 to 12,000 Hz at 20.")]
    notes: list[Note] = []
    values = {key: None if value is None else number(str(value)) for key, value in stated.items()}
    for key, left_out in (
        ("f1", f"WG starts at {default_sweep_start_hz():g} Hz; ATH would use 800 Hz."),
        ("f2", f"WG ends at {_OPEN_END}; ATH would use 12,000 Hz."),
        ("num_frequencies", "WG solves 32 points; ATH would use 20."),
    ):
        name = "ABEC.NumFrequencies" if key == "num_frequencies" else f"ABEC.{key}"
        if stated[key] is None:
            notes.append((name, "", f"{name} is left out. {left_out}"))
        elif values[key] is None:
            notes.append((name, str(stated[key]), f"{name} = {stated[key]} cannot be read. "
                                                  "Enter a number before you solve."))
    low, high = values["f1"], values["f2"]
    if stated["f1"] is None:
        low = default_sweep_start_hz()
    if stated["f2"] is None:
        high = 16_000.0
    if low is not None and (low <= 0 or (high is not None and high <= low)):
        key = "f1" if stated["f2"] is None or low <= 0 else "f2"
        notes.append((f"ABEC.{key}", str(stated[key]),
                      "WG cannot use this frequency range. Set the start and end of the sweep before you solve."))
    count = values["num_frequencies"]
    if count is not None and not (count.is_integer() and 1 <= count <= 401):
        notes.append(("ABEC.NumFrequencies", str(stated["num_frequencies"]),
                      f"ABEC.NumFrequencies = {stated['num_frequencies']} cannot be used: WG needs a whole number "
                      "from 1 to 401. Change it before you solve."))
    return notes


def _polar_notes(blocks: Mapping[str, Any]) -> list[Note]:
    names = sorted((name for name in blocks if name.startswith(_ATH_POLAR_PREFIX)), key=str.casefold)
    if not names:
        return []
    notes: list[Note] = []
    first = _items(blocks[names[0]])
    if "MapAngleRange" in first and _parse_range(first["MapAngleRange"]) is None:
        notes.append((f"{names[0]}.MapAngleRange", first["MapAngleRange"],
                      f"{names[0]}.MapAngleRange needs a start, a larger end and a number of points, with commas between them. "
                      "WG uses 0 to 180 degrees at 37 points."))
    tilts: list[tuple[str, str, float]] = []
    for name in names:
        items = _items(blocks[name])

        def same(key: str) -> bool:
            read = _parse_range if key == "MapAngleRange" else _js_number
            return items.get(key) == first.get(key) or read(items.get(key)) == read(first.get(key)) is not None

        other = [key for key in ("MapAngleRange", "Distance", "NormAngle") if not same(key)]
        if other:
            notes.append((name, ", ".join(other),
                          f"WG uses one angle range, distance and normalisation angle for all polar maps, and takes them "
                          f"from {names[0]}. ATH uses {name}'s own {' and '.join(other)}."))
        tilt = _js_number(items.get("Inclination"))
        if _classify_block(name, items) == "diagonal":
            if tilt is not None:
                tilts.append((name, str(items["Inclination"]), tilt))
        elif tilt is not None and tilt % 360 >= 180:
            notes.append((f"{name}.Inclination", str(items["Inclination"]),
                          f"{name}.Inclination = {items['Inclination']} is the opposite half of the plane WG shows. "
                          "It matters only if the horn is not symmetrical."))
        if items.get("BasePlane", "zx").strip().lower() != "zx":
            notes.append((f"{name}.BasePlane", items["BasePlane"],
                          f"{name}.BasePlane = {items['BasePlane']} is not used: WG measures from the default plane, zx."))
        if "SID" in items:
            notes.append((f"{name}.SID", items["SID"],
                          f"{name}.SID is not used: WG's polar maps are not limited to one source."))
        if "Curves" in items:
            notes.append((f"{name}.Curves", items["Curves"],
                          f"{name}.Curves is not used: WG has its own result curves."))
    for name, value, tilt in tilts[:-1]:
        if tilt != tilts[-1][2]:
            notes.append((f"{name}.Inclination", value,
                          f"WG shows one tilted plane, {tilts[-1][1]} degrees from {tilts[-1][0]}. "
                          f"The {value} degrees of {name} are not used."))
    return notes


def geometry_notes(
    flat: Mapping[str, str], blocks: Mapping[str, Mapping[str, str]], formula: str, mesher_config: Mapping[str, Any],
    *, number: Callable[[str], float | None], uses_azimuth: Callable[[Any], bool],
) -> list[Note]:
    """Settings that give another horn, source or mesh than ATH's."""

    stated = dict(flat)
    for block, prefix in (("MORPH", "Morph"), ("Mesh", "Mesh"), ("Mesh.Enclosure", "Mesh.Enclosure")):
        for key, value in blocks.get(block, {}).items():
            stated[f"{prefix}.{key}"] = value
    notes: list[Note] = []

    def add(key: str, note: str) -> None:
        notes.append((key, stated.get(key, ""), note))

    def value(key: str) -> float | None:
        return number(stated[key]) if key in stated else None

    for name in UNUSED_BLOCKS:
        if any(not key.startswith("_") for key in blocks.get(name, {})):
            used = "Morph" if name == "Morph" else "GCurve"
            notes.append((name, "", f"The {name} = {{...}} block is not used. "
                                    f"Write its settings as {used}.<name> = <value> to use them."))

    morphed = value("Morph.TargetShape") in (1, 2)
    guided = "GCurve.Type" in stated and value("GCurve.Type") != 0
    first_only = ["Throat.Ext.Length"]
    if morphed:
        first_only += [f"Morph.{key}" for key in ("TargetWidth", "TargetHeight", "CornerRadius", "Rate", "FixedPart")]
    if guided:
        first_only += [f"GCurve.{key}" for key in ("Width", "AspectRatio", "Rot")]
    for key in first_only:
        if key not in stated or _PLAIN_NUMBER.fullmatch(stated[key].strip()):
            continue
        first = _PLAIN_NUMBER.match(stated[key].strip())
        if first and not uses_azimuth(stated[key]) and number(stated[key]) == float(first[0]):
            continue
        reading = ("uses the formula's value at p = 0" if key == "Morph.FixedPart" and uses_azimuth(stated[key])
                   else "works out the whole formula")
        add(key, f"ATH reads only the first number written in {key}; WG {reading}.")

    if morphed and "Morph.AllowShrinkage" in stated and value("Morph.AllowShrinkage") not in (None, 0, 1):
        add("Morph.AllowShrinkage", f"ATH reads Morph.AllowShrinkage = {stated['Morph.AllowShrinkage']} as no; "
                                    "WG reads it as yes. Write 0 or 1.")
    if guided:
        if "GCurve.Width" not in stated:
            add("GCurve.Width", "GCurve.Width is left out. ATH stops with an error; WG builds the horn without the guiding curve.")
        if value("GCurve.Type") == 2 and not any(key.startswith("GCurve.SF.") for key in stated):
            count = len([part for part in stated.get("GCurve.SF", "").split(",") if part.strip()])
            if count > 6:
                add("GCurve.SF", "ATH ignores a GCurve.SF list of more than six numbers and uses its default curve; "
                                 "WG uses the first six.")
            elif count < 2:  # two to five are refused when the horn is built
                add("GCurve.SF", "GCurve.SF does not hold six numbers with commas between them. "
                                 "ATH uses its default curve; WG's curve is another one.")
    if formula == "OSSE" and (slot := value("Slot.Length")) is not None and slot < 0:
        add("Slot.Length", "ATH applies a negative Slot.Length to an OSSE horn; WG leaves it out.")
    if formula == "OSSE" and "OSSE" not in blocks and {"Term.k", "OS.k"} <= stated.keys() and value("Term.k") != value("OS.k"):
        add("Term.k", "Term.k is not used, because the file also gives OS.k. Which of the two ATH follows is not known.")
    profile = next((blocks[name] for name in ("R-OSSE", "ROSSE") if name in blocks), {})
    if uses_azimuth(profile.get("tmax")):
        notes.append(("R-OSSE.tmax", profile["tmax"],
                      "ATH follows the formula in R-OSSE.tmax around the horn; WG uses its value at p = 0."))

    boxed = bool(mesher_config.get("enclosure"))
    if not boxed and ("Mesh.Enclosure" in blocks or any(
            key.startswith("Mesh.Enclosure.") and not key.startswith("Mesh.Enclosure._") for key in stated)):
        # WG's own files switch the box off this way; ATH's default depth is the horn's length + 100 mm.
        if "Mesh.Enclosure.Depth" in stated:
            add("Mesh.Enclosure.Depth", "The enclosure is not built, because its Depth is 0. The horn is imported without a box.")
        else:
            add("Mesh.Enclosure.Depth", "The enclosure is not built, because the file gives no Mesh.Enclosure.Depth. "
                                        "ATH would build one 100 mm deeper than the horn. Add a Depth to import the box.")
    if (not boxed and mesher_config.get("simType") != 1 and value("Mesh.RearShape") in (None, 0)
            and (wall := value("Mesh.WallThickness")) is not None and wall <= 0):
        add("Mesh.WallThickness", f"Mesh.WallThickness = {stated['Mesh.WallThickness']}: WG builds an open horn with no "
                                  "outer wall. ATH would use a 0.1 mm wall.")
    if value("Mesh.VerticalOffset") not in (None, 0):
        add("Mesh.VerticalOffset", "ATH moves the horn by Mesh.VerticalOffset. WG keeps the number, but builds, solves "
                                   "and exports the horn at 0.")
    if boxed:
        _enclosure_notes(stated, mesher_config, add)
    _mesh_notes(stated, blocks, mesher_config, add, number, uses_azimuth)
    return notes


def _enclosure_notes(stated: Mapping[str, str], mesher_config: Mapping[str, Any], add: Callable[[str, str], None]) -> None:
    from hornlab_mesher.config_builder import resolve_enclosure_bounds

    prefix = "Mesh.Enclosure."
    if f"{prefix}EdgeRadius" in stated:
        try:
            bounds = resolve_enclosure_bounds(mesher_config, warn_prefix=None) or {}
        except Exception:  # noqa: BLE001 - an unbuildable box is refused where it is built
            logger.info("the enclosure edge could not be checked for the import report", exc_info=True)
            bounds = {}
        asked, built = mesher_config["enclosure"].get("edge_mm"), bounds.get("clamped_edge")
        if isinstance(asked, (int, float)) and built is not None and asked > built + 1e-6:
            add(f"{prefix}EdgeRadius", f"An edge radius of {asked:g} mm does not fit the enclosure's margin. WG limits it "
                                       f"to {built:.4g} mm; ATH builds the size asked for.")
    missing = [key for key in ("FrontResolution", "BackResolution") if prefix + key not in stated]
    if missing:
        add(prefix + missing[0], f"The file gives no enclosure {' or '.join(missing)}. WG uses the mouth's mesh size there; "
                                 "ATH would use a coarser one.")


def _mesh_notes(
    stated: Mapping[str, str], blocks: Mapping[str, Mapping[str, str]], mesher_config: Mapping[str, Any],
    add: Callable[[str, str], None], number: Callable[[str], float | None], uses_azimuth: Callable[[Any], bool],
) -> None:
    for key in ("Mesh.ZMapPoints", "Mesh.ZMap"):
        if key in stated and (key == "Mesh.ZMapPoints" or "Mesh.ZMapPoints" not in stated):
            add(key, f"WG places the mesh rows by {key}. ATH places them elsewhere or ignores the list. "
                     "The wall is the same but for its coarseness.")
    segments = number(stated.get("Mesh.AngularSegments", ""))
    corner = number(stated.get("Mesh.CornerSegments", "6"))
    if number(stated.get("Morph.TargetShape", "")) == 1 and segments and corner is not None:
        # A quarter turn needs two intervals beside its corner arc. ATH does
        # without when they do not fit; the mesher adds profiles.
        if -(-segments // 8) * 2 - max(3, corner - 1) < 2:
            add("Mesh.CornerSegments", "Mesh.AngularSegments is too low for the rectangle's corners. ATH cuts the corners; "
                                       "WG adds profiles there, which is closer to the rectangle asked for.")
    turned = "GCurve.Rot" in stated or any(
        uses_azimuth(value) for items in (stated, *blocks.values()) for value in items.values())
    if "Mesh.Quadrants" not in stated and turned and _is_lopsided(mesher_config):
        add("Mesh.Quadrants", "The file gives no Mesh.Quadrants, and the horn is not symmetrical. WG builds the whole horn; "
                              "ATH would build one quarter and mirror it.")


def _is_lopsided(mesher_config: Mapping[str, Any]) -> bool:
    """Whether the whole horn differs from its first quarter, mirrored."""

    from hornlab_mesher.config_builder import build_geometry_params
    from hornlab_mesher.profile_sampling import build_point_grid_arrays
    from hornlab_mesher.symmetry import evaluate_point_grid_symmetry

    try:
        params = build_geometry_params(mesher_config)[0]
        # The shape decides, not the mesh: a fixed sampling keeps a fine file quick.
        grid = build_point_grid_arrays({**params, "wallThickness": 0, "quadrants": "1234",
                                        "angularSegments": 48, "lengthSegments": 12, "zMapPoints": None})["inner_grid"]
        return not all(plane.accepted for plane in evaluate_point_grid_symmetry({"inner": grid}).values())
    except Exception:  # noqa: BLE001 - a horn that cannot be sampled is refused where it is built
        logger.info("the horn's symmetry could not be checked for the import report", exc_info=True)
        return False

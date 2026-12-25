"""Parser and v1-compatible serializer for ATH/MWG text configurations.

The lexer mirrors ``src/config/index.js:266-338``: semicolon comments, one
top-level block at a time, first-equals splitting, raw values, and passthrough
block rows.  Stable writer order mirrors ``src/export/mwgConfig.js:46-295``.
"""

from __future__ import annotations

import ast
import json
import logging
import math
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Callable, Iterator, Literal, Mapping

from pydantic import ValidationError

from server.contracts.canonical import canonical_ascii_json

from .uid import validate_design_uid
from .ath_import_defaults import apply_ath_import_defaults
from .migrate import MigrationApplication, apply_migrations
from .native import OSSE_BODY_KEYS
from .text_import import (
    AthImportError, ath_import_failure, validate_ath_mesher_config,
    GEOMETRY_STAMP_LABEL, NATIVE_GEOMETRY_VERSION, TEXT_IMPORT_VERSION, TEXT_IMPORT_VERSIONS,
    uses_current_ath_import, uses_ath_v3_import,
)
from .text_syntax import (
    BLOCK_START as _BLOCK_START,
    LINE_BREAK as _LINE_BREAK,
    has_balanced_braces as _has_balanced_braces,
    is_complete_legacy_function as _is_complete_legacy_function,
    line_is_config_block_syntax as _is_block_syntax,
    without_comment as _without_comment,
)
from .schema import (
    ConfigBlock,
    DesignConfig,
    Expr,
    FreeformConfig,
    ICWConfig,
    ICW_ADVANCED_KEYS,
    OSSEConfig,
    ROSSEConfig,
)

if TYPE_CHECKING:
    from .cad_link import CadLink


logger = logging.getLogger(__name__)


_MWG_SNIFF = re.compile(r";\s*(?:Parameter|MWG) config", re.IGNORECASE)
_PRIVATE_BLOCK_START = re.compile(r"(?m)^\s*(?:WG\.(?:NativeDesign|Geometry|Solve)|CadLink)\s*=\s*\{")
_DESIGN_FORMAT = 2
# ATH's report block, which carries the design's name in its ``Title``.
_REPORT_BLOCK = "Report"
_WG_SOLVE_BLOCK = "WG.Solve"
# `WG.Solve` keys that describe the machine rather than the design: what a host
# can run is not a property of a file that moves between hosts. They are kept
# verbatim on read and dropped only when WG rewrites the design, so the set is
# also what the open report names -- one source of truth, so the keys that are
# ignored and the keys that are reported cannot drift apart. Each entry carries
# why it is not portable and what to choose instead.
_MACHINE_SOLVE_ADVICE: tuple[tuple[str, str, str], ...] = (
    ("Engine", "Which backend runs a solve depends on the host", "the engine"),
    (
        "SolverMode",
        "Which formulations a host can run depends on the machine",
        "the solver path",
    ),
)
_MACHINE_SOLVE_KEYS = frozenset(key for key, _why, _choose in _MACHINE_SOLVE_ADVICE)
_DESIGN_FORMAT_STAMP = re.compile(r"\bdesign-format\s*:\s*(\d+)\b", re.IGNORECASE)
_DESIGN_UID_STAMP = re.compile(r"^;\s*Waveguide Generator design-id:\s*(\S*)\s*$", re.IGNORECASE)
_GEOMETRY_STAMP = re.compile(r"^;\s*Waveguide Generator geometry-interpretation:\s*(\S+)\s*$", re.IGNORECASE)


class TextConfigError(ValueError):
    """A source-located syntax or design validation failure."""

    # Preserve the same explicit guidance marker without broadening which
    # exception types the native-validation catches handle.
    public_message = AthImportError.public_message


def _text_syntax_refusal(message: str, *, program_owned: bool = False) -> TextConfigError:
    error = TextConfigError(message)
    if program_owned:
        return error
    from hornlab_mesher.errors import ath_refusal
    error.user_refusal = ath_refusal(message)
    if message.startswith("unterminated block "):
        block = message.removeprefix("unterminated block ").removesuffix(" at end of file")
        error.user_refusal.user_message = f"The ATH block {block} is not closed."
    return error



@dataclass
class _RawBlock:
    items: dict[str, str] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    entries: list[str] = field(default_factory=list)


def _semantic_fingerprint(design: DesignConfig) -> str:
    return canonical_ascii_json(design.model_dump(mode="json"))


@dataclass(frozen=True)
class IgnoredSetting:
    """A setting the file states, the solve does not read, and the report names.

    `key` is the fully qualified spelling as written, `value` is what the file
    said, and `note` is the sentence shown to the user. The value is reported,
    never checked: a key that is not honoured must not also be a parse error.
    """

    key: str
    value: str
    note: str


def _ignored_setting(key: str, value: str, why: str, choose: str) -> IgnoredSetting:
    stated = f"states {value!r}" if value else "is stated without a value"
    return IgnoredSetting(
        key=f"{_WG_SOLVE_BLOCK}.{key}",
        value=value,
        note=(
            f"{_WG_SOLVE_BLOCK}.{key} {stated}. {why}, so the solve ignores "
            f"it. Choose {choose} in Solve options."
        ),
    )


@dataclass
class ParsedDesign:
    """A validated design plus all text-only material needed for lossless I/O."""

    design: DesignConfig
    dialect: Literal["mwg", "ath"]
    migrations: list[MigrationApplication] = field(default_factory=list)
    comments: list[str] = field(default_factory=list)
    raw_values: dict[str, str] = field(default_factory=dict)
    cadlink: CadLink | None = None
    design_uid: str | None = None
    source_text: str | None = None
    _initial_fingerprint: str = ""
    ignored_profile: list[IgnoredSetting] = field(default_factory=list)

    def __post_init__(self) -> None:
        stamps = {match[1] for comment in self.comments if (match := _DESIGN_UID_STAMP.fullmatch(comment))}
        if len(stamps) > 1:
            logger.warning("Conflicting design-id stamps; treating file as unstamped")
            stamps.clear()
            self.design_uid = None
        try:
            self.design_uid = validate_design_uid(self.design_uid or next(iter(stamps), None))
        except ValueError as exc:
            raise TextConfigError("design-id must be a wgu_ ULID") from exc
        if not self._initial_fingerprint:
            self._initial_fingerprint = _semantic_fingerprint(self.design)

    @property
    def extra_keys(self) -> dict[str, str]:
        return self.design.extra_keys

    @property
    def extra_blocks(self) -> dict[str, ConfigBlock]:
        return self.design.extra_blocks

    @property
    def migration_names(self) -> list[str]:
        return [item.name for item in self.migrations]

    @property
    def ignored_settings(self) -> list[IgnoredSetting]:
        """Stated `WG.Solve` keys the solve never reads, in a fixed order.

        Computed from the retained passthrough block on every read rather than
        recorded at parse, because parse must stay lossless: an untouched open
        and save still returns the author's own bytes, keys included, and they
        leave only when WG rewrites the design.
        """

        block = self.extra_blocks.get(_WG_SOLVE_BLOCK)
        if block is None:
            return list(self.ignored_profile)
        return [
            _ignored_setting(key, value, why, choose)
            for key, why, choose in _MACHINE_SOLVE_ADVICE
            if (value := block.items.get(key)) is not None
        ] + self.ignored_profile

    def semantic_data(self) -> dict[str, Any]:
        """Return the JSON/API meaning used by the corpus round-trip law."""

        return self.design.model_dump(mode="json")


def _validate_serialized_key(key: str) -> None:
    if _LINE_BREAK.search(key) is not None or not _has_balanced_braces(key):
        raise TextConfigError(f"unsafe config key {key!r}")
    if _is_block_syntax(key):
        raise TextConfigError(f"config key contains block syntax: {key!r}")


def _validate_serialized_value(value: str, *, key: str) -> None:
    has_newline = _LINE_BREAK.search(value) is not None
    legacy_function = _is_complete_legacy_function(value) if has_newline else False
    if has_newline and not legacy_function:
        raise TextConfigError(f"value for {key!r} contains a structural newline")
    if not _has_balanced_braces(value):
        raise TextConfigError(f"value for {key!r} contains unbalanced braces")
    if value.strip().startswith("function anonymous(") and not legacy_function:
        raise TextConfigError(f"value for {key!r} is an incomplete legacy function")
    if not legacy_function and any(
        _is_block_syntax(line) for line in value.splitlines()
    ):
        raise TextConfigError(f"value for {key!r} contains config block syntax")


def _append_block_entry(lines: list[str], entry: str, *, block: str) -> None:
    if _LINE_BREAK.search(entry) is not None:
        raise TextConfigError(f"entry in block {block!r} contains a structural newline")
    if _is_block_syntax(entry):
        raise TextConfigError(f"entry in block {block!r} contains config block syntax")
    lines.append(entry)


def _collect_function(lines: list[str], index: int, first_value: str) -> tuple[str, int]:
    """Recover multiline Function#toString values found in 143 v1 snapshots."""

    raw = [first_value]
    depth = first_value.count("{") - first_value.count("}")
    opened = "{" in first_value
    index += 1
    while index < len(lines):
        part = lines[index].strip()
        raw.append(part)
        if "{" in part:
            opened = True
        depth += part.count("{") - part.count("}")
        index += 1
        if opened and depth <= 0:
            break
    if not opened or depth > 0:
        raise TextConfigError("unterminated function expression at end of file")
    return "\n".join(raw), index


def _lex(text: str, repeats: list[tuple[str, _RawBlock]] | None = None) -> tuple[dict[str, str], dict[str, _RawBlock], list[str], dict[str, str]]:
    flat: dict[str, str] = {}
    blocks: dict[str, _RawBlock] = {}
    comments: list[str] = []
    raw_values: dict[str, str] = {}
    lines = text.splitlines()
    current: str | None = None
    enclosure_source: str | None = None
    enclosure_sources: set[str] = set()
    index = 0
    while index < len(lines):
        original = lines[index]
        stripped = original.strip()
        if ";" in original:
            comment = original[original.index(";") :].strip()
            if comment:
                if current is None:
                    comments.append(comment)
                else:
                    blocks[current].comments.append(comment)
        line = _without_comment(original)
        index += 1
        if not line:
            if current is not None and stripped:
                blocks[current].entries.append(stripped)
            continue
        match = _BLOCK_START.fullmatch(line)
        if match:
            if current is not None:
                if current == "Mesh.Enclosure" and enclosure_source is None:
                    from hornlab_mesher.config_parser import ATH_LF_BLOCKS

                    name = match.group(1)
                    if name in ATH_LF_BLOCKS:
                        if name in enclosure_sources:
                            raise _text_syntax_refusal(f"block 'Mesh.Enclosure.{name}' appears more than once", program_owned=bool(_PRIVATE_BLOCK_START.search(text)))
                        enclosure_sources.add(name)
                        enclosure_source = name
                        # Match the mesher's nested LF reader, including an
                        # empty block (reported as an omitted-radius source).
                        blocks[current].items.setdefault(name, "")
                        continue
                raise _text_syntax_refusal(f"nested block {match.group(1)!r} inside {current!r}", program_owned=bool(_PRIVATE_BLOCK_START.search(text)))
            current = match.group(1)
            enclosure_sources = set()
            if current in blocks and not current.startswith("_") and repeats is not None:
                repeats.append((current, blocks[current]))
            blocks[current] = _RawBlock()
            continue
        if line == "}":
            if current is None:
                raise _text_syntax_refusal("unexpected block terminator", program_owned=bool(_PRIVATE_BLOCK_START.search(text)))
            if enclosure_source is not None:
                enclosure_source = None
                continue
            current = None
            continue
        if enclosure_source is not None:
            if "=" not in line:
                raise _text_syntax_refusal(f"cannot read member of Mesh.Enclosure.{enclosure_source}: {line!r}", program_owned=bool(_PRIVATE_BLOCK_START.search(text)))
            # Keep one enclosure-member path for nested and dotted syntax.
            prefix = f"{enclosure_source}."
            if line.startswith("_"):
                prefix = "_" + prefix
                line, stripped = line[1:], stripped[1:]
            line, stripped = prefix + line, prefix + stripped
        if current is not None:
            blocks[current].entries.append(stripped)
        if current in {"Freeform.H.Points", "Freeform.V.Points"}:
            # Named point tokens contain '=' but remain rows, never block keys.
            blocks[current].lines.append(line)
            continue
        if "=" in line:
            key, value = (part.strip() for part in line.split("=", 1))
            if value.startswith("function anonymous("):
                value, index = _collect_function(lines, index - 1, value)
                if current is not None:
                    blocks[current].entries.extend(value.splitlines()[1:])
            qualified = f"{current}.{key}" if current else key
            raw_values[qualified] = value
            if current is None:
                flat[key] = value
            else:
                blocks[current].items[key] = value
            continue
        if current is not None:
            blocks[current].lines.append(line)
    if current is not None:
        if enclosure_source is not None:
            current += "." + enclosure_source
        raise _text_syntax_refusal(f"unterminated block {current!r} at end of file", program_owned=bool(_PRIVATE_BLOCK_START.search(text)))
    return flat, blocks, comments, raw_values


_COMMON_MAP: dict[str, tuple[str, ...]] = {
    "Scale": ("scale",),
    "Coverage.Mode": ("coverage_mode",),
    "Length.Mode": ("length_mode",),
    "Throat.Ext.Angle": ("throat_ext_angle",),
    "Throat.Ext.Length": ("throat_ext_length",),
    "Slot.Length": ("slot_length",),
    "Morph.TargetShape": ("morph", "target_shape"),
    "Morph.Exponent": ("morph", "target_exponent"),
    "Morph.TargetWidth": ("morph", "target_width"),
    "Morph.TargetHeight": ("morph", "target_height"),
    "Morph.CornerRadius": ("morph", "corner_radius"),
    "Morph.Rate": ("morph", "rate"),
    "Morph.FixedPart": ("morph", "fixed_part"),
    "Morph.AllowShrinkage": ("morph", "allow_shrinkage"),
    "Mesh.AngularSegments": ("mesh", "angular_segments"),
    "Mesh.CornerSegments": ("mesh", "corner_segments"),
    "Mesh.ThroatSegments": ("mesh", "throat_segments"),
    "Mesh.LengthSegments": ("mesh", "length_segments"),
    "Mesh.ThroatResolution": ("mesh", "throat_resolution"),
    "Mesh.MouthResolution": ("mesh", "mouth_resolution"),
    "Mesh.ThroatSliceDensity": ("mesh", "throat_slice_density"),
    "Mesh.SamplingMode": ("mesh", "sampling_mode"),
    "Mesh.ZMapPoints": ("mesh", "z_map_points"),
    "Mesh.ZMap": ("mesh", "z_map_points"),
    "Mesh.VerticalOffset": ("mesh", "vertical_offset"),
    "Mesh.Quadrants": ("mesh", "quadrants"),
    "Mesh.WallThickness": ("mesh", "wall_thickness"),
    "Mesh.RearResolution": ("mesh", "rear_resolution"),
    "Mesh.ApertureResolutionScale": ("mesh", "aperture_resolution_scale"),
    "Mesh.MaxTriangles": ("mesh", "max_triangles"),
    "Mesh.AllowLargeMesh": ("mesh", "allow_large_mesh"),
    "Mesh.MaxEdge": ("mesh", "max_edge"),
    "Output.STL": ("output", "stl"),
    "Output.MSH": ("output", "msh"),
    "Source.Shape": ("source", "shape"),
    "Source.Radius": ("source", "radius"),
    "Source.Curv": ("source", "curvature"),
    "Source.Velocity": ("source", "velocity"),
    "Source.Contours": ("source", "contours"),
    "Source.VelocityConvention": ("source", "velocity_convention"),
    "Simulation.F1": ("simulation", "f1"),
    "ABEC.f1": ("simulation", "f1"),
    "ABEC.F1": ("simulation", "f1"),
    "Simulation.F2": ("simulation", "f2"),
    "ABEC.f2": ("simulation", "f2"),
    "ABEC.F2": ("simulation", "f2"),
    "Simulation.NumFrequencies": ("simulation", "num_frequencies"),
    "ABEC.NumFrequencies": ("simulation", "num_frequencies"),
    "Simulation.SimType": ("simulation", "sim_type"),
    "ABEC.SimType": ("simulation", "sim_type"),
    "Simulation.SolverMode": ("simulation", "solver_mode"),
}

_OSSE_MAP: dict[str, tuple[str, ...]] = {
    "Coverage.Angle": ("a",),
    "Length": ("L",),
    "Term.n": ("n",),
    "Term.q": ("q",),
    "Term.s": ("s",),
    "Throat.Angle": ("a0",),
    "OS.k": ("k",),
    "OS.h": ("h",),
    "Throat.Profile": ("throat_profile",),
    "Rot": ("rotation",),
    "GCurve.Type": ("guiding_curve", "curve_type"),
    "GCurve.Dist": ("guiding_curve", "distance"),
    "GCurve.Width": ("guiding_curve", "width"),
    "GCurve.AspectRatio": ("guiding_curve", "aspect_ratio"),
    "GCurve.SE.n": ("guiding_curve", "superellipse_n"),
    "GCurve.SF": ("guiding_curve", "superformula"),
    "GCurve.SF.a": ("guiding_curve", "sf_a"),
    "GCurve.SF.b": ("guiding_curve", "sf_b"),
    "GCurve.SF.m1": ("guiding_curve", "sf_m1"),
    "GCurve.SF.m2": ("guiding_curve", "sf_m2"),
    "GCurve.SF.n1": ("guiding_curve", "sf_n1"),
    "GCurve.SF.n2": ("guiding_curve", "sf_n2"),
    "GCurve.SF.n3": ("guiding_curve", "sf_n3"),
    "GCurve.Rot": ("guiding_curve", "rotation"),
    "CircArc.Radius": ("circ_arc_radius",),
    "CircArc.TermAngle": ("circ_arc_term_angle",),
}


def _put(payload: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    target = payload
    for name in path[:-1]:
        target = target.setdefault(name, {})
    target[path[-1]] = value


_GENERATED_DOUBLING = re.compile(r"\s*2\s*\*\s*\(")


def _unwrap_generated_doubling(value: str) -> str | None:
    """Undo the writer's ``2*(<raw>)`` spelling, matching parens properly.

    A greedy ``2\\s*\\*\\s*\\((.*)\\)`` stops at the *last* closing paren, so a
    hand-written ``Throat.Diameter = 2*(a)*(b)`` unwrapped to the unbalanced
    fragment ``a)*(b``.  Only the writer's own spelling -- where the paren that
    matches the opening one is the final character -- may be unwrapped; anything
    else has to fall through to the general ``(<value>) / 2`` path.
    """

    opening = _GENERATED_DOUBLING.match(value)
    if opening is None:
        return None
    start = opening.end()
    depth = 1
    for index in range(start, len(value)):
        character = value[index]
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return value[start:index] if not value[index + 1 :].strip() else None
    return None


def _numeric_or_expression_divide_by_two(value: str) -> Any:
    generated = _unwrap_generated_doubling(value)
    if generated is not None:
        return generated
    try:
        number = float(value)
        return number / 2.0 if math.isfinite(number) else value
    except ValueError:
        return f"({value}) / 2"


def _formula(flat: Mapping[str, str], blocks: Mapping[str, _RawBlock], *, v2: bool = False) -> str:
    if "FREEFORM" in blocks or "Freeform.Length" in flat or any(
        key.startswith("Freeform.") for key in blocks
    ):
        return "FREEFORM"
    # Saved v1/native ROSSE was an unconsumed block unless stretch was active.
    # Fresh v2 imports follow the mesher's R-OSSE alias even when dormant.
    from .throat_stretch import text_number

    alias = blocks.get("ROSSE")
    if "R-OSSE" in blocks or (alias is not None and (v2 or all(
        text_number(alias.items.get(key, "0")) != 0 for key in ("s1", "s2")
    ))):
        return "R-OSSE"
    if "ICW" in blocks:
        return "ICW"
    if "OSSE" in blocks or any(key in flat for key in ("Coverage.Angle", "Length", "Term.n")):
        return "OSSE"
    raise TextConfigError("could not find an OSSE, R-OSSE, ICW, or FREEFORM design")


def _profile_block_name(formula: str, blocks: Mapping[str, _RawBlock]) -> str | None:
    """Keep the source spelling separate from the canonical formula."""

    names = ("R-OSSE", "ROSSE") if formula == "R-OSSE" else (formula,)
    return next((name for name in names if name in blocks), None)


def _legacy_sections(flat: dict[str, str], blocks: Mapping[str, _RawBlock]) -> set[str]:
    """Flatten ATH section blocks used by the three v1 fixtures."""

    consumed: set[str] = set()
    prefixes = {"MORPH": "Morph", "Mesh": "Mesh", "Source": "Source", "Simulation": "Simulation"}
    for block_name, prefix in prefixes.items():
        block = blocks.get(block_name)
        if block is None:
            continue
        consumed.add(block_name)
        for key, value in block.items.items():
            flat.setdefault(f"{prefix}.{key}", value)
    return consumed


_ENCLOSURE_FLAT_PREFIX = "Mesh.Enclosure."


def _enclosure(
    blocks: Mapping[str, _RawBlock], flat: Mapping[str, str] | None = None, *, v2: bool = False
) -> dict[str, Any] | None:
    block = blocks.get("Mesh.Enclosure")
    # ATH also spells the members as top-level dotted keys, which the mesher
    # importer reads; a member in the block wins over the same dotted key.
    flat_items = {
        key[len(_ENCLOSURE_FLAT_PREFIX):]: value
        for key, value in (flat or {}).items()
        if key.startswith(_ENCLOSURE_FLAT_PREFIX)
    }
    if block is None and not flat_items:
        return None
    block = _RawBlock(items={**flat_items, **(block.items if block else {})})
    result: dict[str, Any] = {}
    mapping = {
        "Depth": "depth",
        "EdgeRadius": "edge_radius",
        "EdgeType": "edge_type",
        "FrontResolution": "front_resolution",
        "BackResolution": "back_resolution",
    }
    for source, target in mapping.items():
        if source in block.items:
            result[target] = block.items[source]
    if "Dim" in block.items:
        # The design mesher owns ATH's Dim reading (four positive distances).
        from hornlab_mesher.config_parser import ConfigError, ath_enclosure_dim

        try:
            result["dim_mm"] = list(ath_enclosure_dim(block.items["Dim"]))
        except ConfigError as exc:
            raise TextConfigError(ath_import_failure(exc)) from exc
    if "Spacing" in block.items:
        parts = [part.strip() for part in block.items["Spacing"].split(",")]
        if v2 and len(parts) != 4:
            raise TextConfigError("Mesh.Enclosure.Spacing must list four margins (+x, +y, -x, -y)")
        order = ("space_r", "space_t", "space_l", "space_b") if v2 else ("space_l", "space_t", "space_r", "space_b")
        for target, value in zip(order, parts):
            result[target] = value
    return result


_FREEFORM_FLAT_ITEMS = frozenset(
    {
        "Freeform.Length",
        "Freeform.ThroatRadius",
        "Freeform.ThroatAngle",
        "Freeform.OvershootPolicy",
        "Freeform.InflectionPolicy",
        "Freeform.Shared",
        *{f"Freeform.{axis}.{key}" for axis in ("H", "V") for key in
          ("ThroatJoin", "MouthJoin", "ThroatHandle", "MouthHandle",
           "ThroatPointAngle", "MouthPointAngle", "ThroatRadius", "Inactive")},
    }
)
_FREEFORM_BLOCKS = frozenset(
    {
        "Freeform.H",
        "Freeform.V",
        "Freeform.H.Points",
        "Freeform.V.Points",
        "Freeform.CrossSections",
    }
)
_FREEFORM_PROFILE_ITEMS = frozenset(
    {
        "MouthRadius",
        "MouthAngle",
        "ThroatAngle",
        "ThroatTangentScale",
        "MouthTangentScale",
        "ThroatJoin", "MouthJoin", "ThroatHandle", "MouthHandle",
        "ThroatPointAngle", "MouthPointAngle", "ThroatRadius", "Inactive",
    }
)
_FREEFORM_STATION_SHAPES = frozenset(
    {"circle", "ellipse", "superellipse", "rounded_rectangle"}
)


def _finite(raw: str, location: str) -> float:
    try:
        value = float(raw)
    except (OverflowError, TypeError, ValueError) as exc:
        raise TextConfigError(f"{location} must be a finite number") from exc
    if not math.isfinite(value):
        raise TextConfigError(f"{location} must be a finite number")
    return value


def _finite_expression(raw: str, location: str) -> float:
    """Resolve a scalar for grammar checks without replacing its authored source."""

    try:
        # CFG FREEFORM has no text_import_version: DesignConfig interprets its
        # numeric sources as WG expressions (base-10 log, natural ln). Resolve
        # with that same Expr context before converting physical z to t.
        value = Expr.model_validate(raw, context={"expression_dialect": "wg-v1"}).constant_value()
    except (OverflowError, TypeError, ValueError) as exc:
        raise TextConfigError(f"{location} must be a finite scalar expression") from exc
    if value is None:
        raise TextConfigError(f"{location} must be a finite scalar expression")
    return value


def _validate_block_items(block_name: str, block: _RawBlock, allowed: frozenset[str]) -> None:
    unknown = next((key for key in block.items if key not in allowed), None)
    if unknown is not None:
        raise TextConfigError(f"{block_name} item {unknown}: unknown item name")


def _handle(raw: str, label: str) -> list[float]:
    parts = raw.split(",")
    if len(parts) != 2:
        raise TextConfigError(f"{label}: expected dz,dr")
    return [_finite(part, label) for part in parts]


def _freeform_flag(raw: str, label: str) -> bool:
    if raw not in {"0", "1"}:
        raise TextConfigError(f"{label}: expected 1 or 0")
    return raw == "1"


def _point(raw: str, block_name: str, row: int, length: float) -> dict[str, Any]:
    parts = raw.split()
    if any(part == "corner" or "=" in part for part in parts[2:]):
        if len(parts) < 2:
            raise TextConfigError(f"{block_name} row {row}: expected z r")
        result = _point(" ".join(parts[:2]), block_name, row, length)
        names = {"a": "angle_deg", "aout": "angle_out_deg", "hin": "handle_in", "hout": "handle_out"}
        for token in parts[2:]:
            if token == "corner":
                key, value = "join", "corner"
            elif "=" in token and token.split("=", 1)[0] in names:
                name, raw_value = token.split("=", 1)
                key = names[name]
                if name in {"hin", "hout"}:
                    value = _handle(raw_value, f"{block_name} row {row} {name}")
                else:
                    angle = _finite_expression(raw_value, f"{block_name} row {row} {name}")
                    if not -90 < angle < 90:
                        raise TextConfigError(f"{block_name} row {row}: angle must be between -90 and 90")
                    value = raw_value
            else:
                raise TextConfigError(f"{block_name} row {row}: unknown token {token!r}")
            if key in result:
                raise TextConfigError(f"{block_name} row {row}: repeated {key}")
            result[key] = value
        return result
    if len(parts) not in (2, 3, 4):
        raise TextConfigError(f"{block_name} row {row}: expected 2, 3, or 4 numeric values")
    values = [
        (_finite if index == 0 else _finite_expression)(part, f"{block_name} row {row} column {index + 1}")
        for index, part in enumerate(parts)
    ]
    if not 0 < values[0] < length:
        raise TextConfigError(f"{block_name} row {row}: z must be strictly between 0 and {length:g}")
    if values[1] <= 0:
        raise TextConfigError(f"{block_name} row {row}: radius must be greater than 0")
    if len(values) >= 3 and not -90 < values[2] < 90:
        raise TextConfigError(f"{block_name} row {row}: angle must be between -90 and 90")
    if len(values) == 4 and not 0 < values[3] <= 3:
        raise TextConfigError(f"{block_name} row {row}: strength must be greater than 0 and at most 3")
    result = {"t": values[0] / length, "r": parts[1]}
    if len(parts) >= 3:
        result["angle_deg"] = parts[2]
    if len(parts) == 4:
        result["strength"] = parts[3]
    return result


def _freeform_payload(flat: Mapping[str, str], blocks: Mapping[str, _RawBlock]) -> dict[str, Any]:
    length = flat.get("Freeform.Length")
    throat_radius = flat.get("Freeform.ThroatRadius")
    if length is None or throat_radius is None:
        raise TextConfigError("FREEFORM requires Freeform.Length and Freeform.ThroatRadius")
    length_value = _finite_expression(length, "Freeform.Length")
    throat_radius_value = _finite_expression(throat_radius, "Freeform.ThroatRadius")
    if length_value <= 0:
        raise TextConfigError("Freeform.Length must be greater than 0")
    if throat_radius_value <= 0:
        raise TextConfigError("Freeform.ThroatRadius must be greater than 0")

    def profile(axis: str) -> dict[str, Any]:
        block_name = f"Freeform.{axis}"
        original = blocks.get(block_name)
        info = _RawBlock(items={**(original.items if original else {}), **{
            key: flat[f"{block_name}.{key}"] for key in _FREEFORM_PROFILE_ITEMS
            if f"{block_name}.{key}" in flat
        }})
        if "MouthRadius" not in info.items:
            raise TextConfigError(f"{block_name} requires MouthRadius")
        _validate_block_items(block_name, info, _FREEFORM_PROFILE_ITEMS)
        if axis == "H" and "Inactive" in info.items:
            raise TextConfigError("Freeform.H.Inactive is not supported; shared profiles use H")
        mouth_radius = _finite_expression(info.items["MouthRadius"], f"{block_name}.MouthRadius")
        if mouth_radius <= 0:
            raise TextConfigError(f"{block_name}.MouthRadius must be greater than 0")
        points_block_name = f"{block_name}.Points"
        points_block = blocks.get(points_block_name, _RawBlock())
        _validate_block_items(points_block_name, points_block, frozenset())
        rows = points_block.lines
        if len(rows) > 62:
            raise TextConfigError(f"{points_block_name} contains more than 62 interior anchors")
        interior = [
            _point(row, points_block_name, index + 1, length_value)
            for index, row in enumerate(rows)
        ]
        z_values = [float(point["t"]) * length_value for point in interior]
        if any(right <= left for left, right in zip(z_values, z_values[1:])):
            raise TextConfigError(f"{points_block_name} z values must be strictly increasing")
        points = [{"t": 0, "r": info.items.get("ThroatRadius", throat_radius)}]
        points.extend(interior)
        points.append({"t": 1, "r": info.items["MouthRadius"]})
        for prefix, point, handle_name in (("Throat", points[0], "handle_out"), ("Mouth", points[-1], "handle_in")):
            if f"{prefix}Join" in info.items:
                point["join"] = info.items[f"{prefix}Join"]
            if f"{prefix}Handle" in info.items:
                point[handle_name] = _handle(info.items[f"{prefix}Handle"], f"{block_name}.{prefix}Handle")
            if f"{prefix}PointAngle" in info.items:
                point["angle_deg"] = info.items[f"{prefix}PointAngle"]
        result = {
            "points": points,
            "throat_angle_deg": info.items.get(
                "ThroatAngle", flat.get("Freeform.ThroatAngle")
            ),
            "mouth_angle_deg": info.items.get("MouthAngle"),
        }
        if "ThroatTangentScale" in info.items:
            result["throat_tangent_scale"] = info.items["ThroatTangentScale"]
        if "MouthTangentScale" in info.items:
            result["mouth_tangent_scale"] = info.items["MouthTangentScale"]
        return result

    stations: list[dict[str, Any]] = []
    station_block = blocks.get("Freeform.CrossSections")
    if station_block is None:
        raise TextConfigError("FREEFORM requires a Freeform.CrossSections block")
    _validate_block_items("Freeform.CrossSections", station_block, frozenset())
    station_t: list[float] = []
    for index, row in enumerate(station_block.lines):
        parts = row.split()
        if len(parts) not in (2, 3):
            raise TextConfigError(f"Freeform.CrossSections row {index + 1}: expected 2 or 3 values")
        t_value = _finite_expression(parts[0], f"Freeform.CrossSections row {index + 1} column 1")
        if not 0 <= t_value <= 1:
            raise TextConfigError(f"Freeform.CrossSections row {index + 1}: t must be between 0 and 1")
        if parts[1] not in _FREEFORM_STATION_SHAPES:
            raise TextConfigError(
                f"Freeform.CrossSections row {index + 1}: unknown shape {parts[1]!r}"
            )
        station: dict[str, Any] = {"t": parts[0], "shape": parts[1]}
        if len(parts) == 3:
            if parts[2].startswith("ratio:"):
                _finite_expression(
                    parts[2].split(":", 1)[1],
                    f"Freeform.CrossSections row {index + 1} corner ratio",
                )
                station["corner_ratio"] = parts[2].split(":", 1)[1]
            elif parts[1] == "superellipse":
                _finite_expression(parts[2], f"Freeform.CrossSections row {index + 1} exponent")
                station["exponent"] = parts[2]
            elif parts[1] == "rounded_rectangle":
                _finite_expression(parts[2], f"Freeform.CrossSections row {index + 1} corner radius")
                station["corner_radius_mm"] = parts[2]
            else:
                raise TextConfigError(
                    f"Freeform.CrossSections row {index + 1}: {parts[1]} rows must contain exactly 2 values"
                )
        station_t.append(t_value)
        stations.append(station)
    if len(stations) < 2:
        raise TextConfigError("Freeform.CrossSections requires at least two station rows")
    if len(stations) > 32:
        raise TextConfigError("Freeform.CrossSections permits at most 32 station rows")
    if any(right <= left for left, right in zip(station_t, station_t[1:])):
        raise TextConfigError("Freeform.CrossSections t values must be strictly increasing")
    if station_t[0] != 0 or stations[0]["shape"] not in {"circle", "ellipse"}:
        raise TextConfigError('the first Freeform.CrossSections station must be "0 circle" or "0 ellipse"')
    if station_t[-1] != 1:
        raise TextConfigError("the last Freeform.CrossSections station must have t = 1")
    result = {
        "formula": "FREEFORM",
        "length": length,
        "profile_h": profile("H"),
        "profile_v": profile("V"),
        "cross_sections": stations,
        "inflection_policy": flat.get("Freeform.InflectionPolicy"),
    }
    inactive = flat.get("Freeform.V.Inactive", blocks.get("Freeform.V", _RawBlock()).items.get("Inactive"))
    if inactive is not None and inactive != "1":
        raise TextConfigError("Freeform.V.Inactive: expected 1")
    if "Freeform.Shared" in flat:
        result["shared_profile"] = _freeform_flag(flat["Freeform.Shared"], "Freeform.Shared")
        if inactive is not None and not result["shared_profile"]:
            raise TextConfigError("Freeform.V.Inactive = 1 conflicts with Freeform.Shared = 0")
    elif inactive is not None:
        result["shared_profile"] = True
    if "Freeform.OvershootPolicy" in flat:
        result["overshoot_policy"] = flat["Freeform.OvershootPolicy"]
    if any("corner_ratio" in station for station in stations):
        # Migration 001 samples the historical literal-only meridians. Its
        # numeric fallback cannot resolve Expr source; refuse that combination
        # before it can silently convert a ratio using a different geometry.
        def literal(value: str | None, location: str) -> None:
            if value is None:
                return
            try:
                _finite(value, location)
            except TextConfigError as exc:
                raise TextConfigError(
                    f"{location}: legacy corner-ratio conversion requires literal numbers"
                ) from exc

        literal(length, "Freeform.Length")
        for axis in ("H", "V"):
            meridian = result[f"profile_{axis.lower()}"]
            for index, point in enumerate(meridian["points"]):
                literal(point["r"], f"Freeform.{axis} point {index + 1} radius")
                if point.get("angle_deg") is not None:
                    literal(point["angle_deg"], f"Freeform.{axis} point {index + 1} angle")
                    literal(point.get("strength"), f"Freeform.{axis} point {index + 1} strength")
            for prefix, point in (("throat", meridian["points"][0]), ("mouth", meridian["points"][-1])):
                if point.get("angle_deg") is None:
                    for suffix in ("angle_deg", "tangent_scale"):
                        literal(meridian.get(f"{prefix}_{suffix}"), f"Freeform.{axis}.{prefix}_{suffix}")
        for index, station in enumerate(stations):
            if "corner_ratio" in station:
                literal(station["t"], f"Freeform.CrossSections row {index + 1} t")
                literal(station["corner_ratio"], f"Freeform.CrossSections row {index + 1} corner ratio")
    return result


# ATH items that ATH applies and this importer has no model for. In an ATH file
# each one is refused by name: dropping it built a different, simpler horn with
# nothing on screen but a key count. The reasons follow the mesher importer's
# own table. Keys that ATH itself ignores (typos, solver and export settings)
# are not listed: they import and are shown by name as preserved.
_UNSUPPORTED_ATH_REASONS: dict[str, str] = {
    "Horn.Part": "the two-profile (Horn.Part) geometry is not implemented",
    "HornGeometry": "the two-profile (Horn.Part) geometry is not implemented",
    "Horn.Adapter": "the two-profile (Horn.Part) geometry is not implemented",
    "Throat.Ext.Ctrl": "controls require a fresh ATH import with top-level coordinates and a scalar, unterminated OSSE body",
    "Rollback": "the rollback mouth termination is not implemented",
    "Mesh.Roundover": "scalar form is unsupported: ATH requires a Radius/Segments block",
    "Profile": "a profile read from a point file is not implemented",
    "FusionRotaryProfile": "the rotary profile with flange and joint is not implemented",
    "BEE": "the LF enclosure is not implemented",
    "Source.Array": "source arrays are not implemented",
    "LFSource": "LF sources are read only as Mesh.Enclosure members (LFSource.A and LFSource.B)",
    "Source.Contours": "contour-drawn (dome) sources are not implemented; WG would solve "
    "with its default throat source",
    "Mesh.ThroatSegments": "the throat-extension slice count is read but never built; use Mesh.ZMapPoints",
    "Mesh.ThroatSliceDensity": "the throat slice density is read but never built",
    "Coverage.Mode": "the coverage mode is read but never built",
    "Plan": "user-defined enclosure plans are not implemented; use Depth and Spacing",
}
# Applied by ATH only inside the R-OSSE block; a top-level copy is ignored by ATH.
_ATH_ROSSE_BLOCK_ONLY = {
    "arcterm": "the arc termination changes ATH's geometry and is not implemented",
}
_ATH_ENCLOSURE_MEMBERS = frozenset(
    {"Depth", "EdgeRadius", "EdgeType", "FrontResolution", "BackResolution", "Spacing"}
)


def _ath_enclosure_member(member: str) -> bool:
    """Read by WG: the box members, and the LF sources and Dim the design mesher reads."""

    from hornlab_mesher.config_parser import ATH_ENCLOSURE_LF_KEYS

    return member in _ATH_ENCLOSURE_MEMBERS or member in ATH_ENCLOSURE_LF_KEYS
# R-OSSE block members measured against ATH (the importer's profile aliases).
# `Rot`, `Length` and `Scale` are read from inside the block by neither ATH nor
# this importer (reported as ignored); every other member is unmeasured and
# refused.
_ATH_ROSSE_MEMBERS = frozenset(
    {"R", "r0", "a", "Coverage.Angle", "a0", "Throat.Angle", "k", "OS.k", "Term.k",
     "r", "m", "b", "q", "Term.q", "tmax", "s1", "s2", "trunc",
     "Throat.Diameter", "Throat.Profile", "Rot", "Length", "Scale",
     "Throat.Ext.Length", "Throat.Ext.Angle", "Slot.Length"}
)


# Values at which an otherwise unsupported item changes nothing in ATH: no
# separate axial scale (1), single profile (1), no mouth roundover (0),
# rollback switched off (0).
_ATH_NOOP_VALUES = {"Scale.Z": 1.0, "HornGeometry": 1.0, "Mesh.Roundover": 0.0, "Rollback": 0.0}


def _ath_number(raw: str) -> float | None:
    """Evaluate a finite ATH value with the importer's profile evaluator."""
    from hornlab_mesher.profile_common import eval_param

    from .throat_stretch import text_number

    try:
        value = float(eval_param(text_number(raw)))
    except (TypeError, ValueError, ArithmeticError, SyntaxError):
        return None
    return value if math.isfinite(value) else None


def _references_azimuth(value: Any) -> bool:
    """Whether an ATH expression refers to the azimuth `p`."""
    if not isinstance(value, str):
        return False
    try:
        tree = ast.parse(value.replace("^", "**"), mode="eval")
    except (SyntaxError, ValueError):
        return False
    return any(isinstance(node, ast.Name) and node.id == "p" for node in ast.walk(tree))


def _ath_is_noop(
    name: str, value: str, table: Mapping[str, float] = _ATH_NOOP_VALUES, *, fresh: bool = True
) -> bool:
    """Whether an item is at the constant value at which ATH ignores it.

    In a fresh ATH file a value that refers to the azimuth is never a no-op:
    ATH evaluates `Scale.Z = 1+0.5*sin(p)` per azimuth, so the value at p = 0
    does not stand for the horn. The mesher's importer refuses these too. A
    WG-saved file (`fresh=False`) keeps the p = 0 reading it was saved with.
    """
    if fresh and _references_azimuth(value):
        return False
    return name in table and _ath_number(value) == table[name]


def _ath_rollback_disabled(flat: Mapping[str, str], *, fresh: bool = True) -> bool:
    return "Rollback" in flat and _ath_is_noop("Rollback", flat["Rollback"], fresh=fresh)


def _ath_name(name: str) -> str:
    return name.split(":", 1)[0].strip()


def _ath_unsupported_reason(name: str) -> str | None:
    base = _ath_name(name)
    if base.startswith("_"):
        return None
    if base.startswith("LFSource"):
        return _UNSUPPORTED_ATH_REASONS["LFSource"]
    if base.startswith("Source.Velocity."):
        return "per-source velocity profiles are not implemented"
    if base == "Rollback" or base.startswith("Rollback."):
        return _UNSUPPORTED_ATH_REASONS["Rollback"]
    if base.startswith("Horn.Part"):
        return _UNSUPPORTED_ATH_REASONS["Horn.Part"]
    if base in {"Plan", "Dim"}:  # meaningful only inside Mesh.Enclosure
        return None
    return _UNSUPPORTED_ATH_REASONS.get(base)


def _refuse_unsupported_ath_items(
    flat: Mapping[str, str],
    blocks: Mapping[str, _RawBlock],
    *,
    formula: str,
    block_name: str | None,
) -> None:
    """Refuse ATH items that change ATH's model and that WG would drop.

    Runs for ATH-format files only, whether or not stretch is active. WG's own
    files (`; Parameter config` header) keep their passthrough semantics: what
    WG writes it reads back, extras included.
    """

    rollback_disabled = _ath_rollback_disabled(flat)

    def inactive_rollback(name: str) -> bool:
        base = _ath_name(name)
        return rollback_disabled and (base == "Rollback" or base.startswith("Rollback."))

    def live(block: _RawBlock) -> bool:
        # An empty block, or one whose members are all parked, applies nothing.
        return any(not key.startswith("_") for key in block.items) or any(
            entry.strip() and not entry.strip().startswith(("_", ";", "#"))
            for entry in (*block.entries, *block.lines)
        )

    def varying(name: str, value: str, reason: str) -> str:
        # A no-op at p = 0 is not a no-op where ATH evaluates the rest of the turn.
        if _ath_name(name) in _ATH_NOOP_VALUES and _references_azimuth(value):
            return reason + "; this value refers to the azimuth p, so its p = 0 value does not stand for the horn"
        return reason

    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(written: str, reason: str) -> None:
        if written not in seen:
            seen.add(written)
            found.append((written, reason))

    # `Mesh = { ... }` and `Source = { ... }` blocks are ATH's section spelling
    # of the dotted keys.
    dotted = dict(flat)
    for section in ("Mesh", "Source"):
        if section in blocks:
            for key, value in blocks[section].items.items():
                dotted.setdefault(f"{section}.{key}", value)
    for key, value in dotted.items():
        if inactive_rollback(key):
            continue
        reason = _ath_unsupported_reason(key)
        if reason is not None:
            if not _ath_is_noop(_ath_name(key), value):
                add(key, varying(key, value, reason))
        elif key.startswith(_ENCLOSURE_FLAT_PREFIX):
            member = key[len(_ENCLOSURE_FLAT_PREFIX):]
            if not _ath_enclosure_member(member) and not member.startswith("_"):
                add(key, _UNSUPPORTED_ATH_REASONS.get(
                    member, "this enclosure member is not implemented; WG reads Depth, "
                    "EdgeRadius, EdgeType, FrontResolution, BackResolution and Spacing"))
        elif key == "Mesh.RearShape" and _ath_number(value) not in {1.0, 3.0}:
            add(key, f"Mesh.RearShape = {value} is not supported; only the full rear (1) and Opus rear (3) are implemented")
    for name, block in blocks.items():
        if name == "Mesh.Roundover":
            continue
        if inactive_rollback(name):
            continue
        reason = _ath_unsupported_reason(name)
        if reason is not None:
            if live(block):
                add(f"{_ath_name(name)} = {{...}}", reason)
            continue
        base = _ath_name(name)
        if base == "Mesh.Enclosure":
            for key in block.items:
                if key.startswith("_") or _ath_enclosure_member(key):
                    continue
                add(f"Mesh.Enclosure.{key}", _UNSUPPORTED_ATH_REASONS.get(
                    key, "this enclosure member is not implemented; WG reads Depth, "
                    "EdgeRadius, EdgeType, FrontResolution, BackResolution and Spacing"))
        elif base in ("OSSE", "R-OSSE", "ROSSE"):
            for key, value in block.items.items():
                inner = _ath_unsupported_reason(key)
                if inner is None and base != "OSSE":
                    inner = _ATH_ROSSE_BLOCK_ONLY.get(key)
                if inner is not None and not _ath_is_noop(_ath_name(key), value) and not inactive_rollback(key):
                    add(f"{base}.{key}", varying(key, value, inner))
        # Only enclosure LF children reach `items`, as dotted members. The
        # lexer refuses other nesting.
    # The selected profile block's Throat.Profile wins over the top-level one.
    selected_items = blocks[block_name].items if block_name is not None else {}
    profile = selected_items.get("Throat.Profile", flat.get("Throat.Profile"))
    if _ath_number(profile or "") == 3 and block_name is None:
        from hornlab_mesher.config_parser import ConfigError, _reject_unsupported_ath_keys

        try:
            _reject_unsupported_ath_keys(flat, selected_items, {}, {})
        except ConfigError as exc:
            raise TextConfigError(ath_import_failure(exc)) from exc
    if profile is not None and _ath_number(profile) != 1.0:
        add("Throat.Profile", f"Throat.Profile = {profile} is not measured against ATH; only the "
            "OS-SE profile (1) is")
    if formula == "R-OSSE" and block_name is not None:
        for key in blocks[block_name].items:
            if key.startswith("_") or key in _ATH_ROSSE_MEMBERS:
                continue
            if _ath_unsupported_reason(key) is None:
                add(f"{block_name}.{key}", "this member has not been measured against ATH's "
                    "R-OSSE output, so it cannot be imported without risking a different horn")
    if found:
        details = "; ".join(f"{written} ({reason})" for written, reason in found)
        raise TextConfigError(
            f"unsupported item(s) in ATH config: {details}. ATH applies these and this "
            "importer would drop them, building a different model than the file "
            "describes. Remove them, or prefix a name with '_' to disable it."
        )


# Unread ATH items WG states in the open report instead of refusing: ATH ignores
# them for geometry, or they only shape ABEC's subdomain interfaces, which a WG
# solve never builds. Everything else WG does not read is refused by name.
_ATH_IGNORED_WITH_NOTE = {
    "Mesh.SubdomainSlices": "it only places ABEC subdomain interfaces, which a WG solve does not build",
    "Mesh.InterfaceOffset": "it only places ABEC subdomain interfaces, which a WG solve does not build",
    "Mesh.InterfaceResolution": "it only sizes ABEC subdomain interfaces, which a WG solve does not build",
}
# ATH mesh-output switches. The mesher ignores them too; listed here so a WG
# paired with a mesher that predates that change still accepts them.
_ATH_MESH_OUTPUT_KEYS = frozenset({"Mesh.Algorithm", "Mesh.Binary", "Mesh.MshFileVersion", "Mesh.Wireframe"})
# Top-level members that ATH reads only inside the R-OSSE block.
_ATH_BLOCK_ONLY_AT_TOP = frozenset({"arcterm", "trunc"})
_ATH_NAMESPACES_IGNORING_UNKNOWN = ("Morph.", "MORPH.", "GCurve.", "GCURVE.")
_ATH_UNREAD_NOOP_VALUES = {"Rot": 0.0}
# Blocks WG reads (or ATH ignores) in some layout; a profile block beside the
# selected one, or a Mesh/Source section, is accounted for elsewhere.
_ATH_READ_BLOCKS = frozenset(
    {"OSSE", "R-OSSE", "ROSSE", "Mesh", "Source", "Mesh.Enclosure", "Mesh.Roundover", "Morph", "MORPH", "GCurve", "GCURVE"}
)


def _refuse_unread_ath_items(
    extra_keys: Mapping[str, str],
    extra_blocks: Mapping[str, Any],
    ignored: list[IgnoredSetting],
) -> None:
    """Refuse every ATH item that survives only as passthrough, by name.

    What the importer neither builds nor knows to be harmless used to import as
    a simpler horn: unknown keys, typos and items the mesher builds but WG does
    not translate. The harmless set is the mesher's own ignore list (output,
    project and solver items), so the two importers cannot drift; reasons and
    near-miss hints come from the mesher too.
    """

    from hornlab_mesher import config_parser as mesher

    def parked(name: str) -> bool:
        return any(part.startswith("_") for part in name.split(":", 1)[0].split("."))

    # Keys WG reads in some layout. Left over here they are keys ATH ignores in
    # this one (r0 beside an R-OSSE block, the unselected profile block...), so
    # they are not unknown. `Rot` is read only beside OSSE; leftover it is
    # judged below.
    read = ({*_COMMON_MAP, *_OSSE_MAP, *_ATH_ROSSE_MEMBERS, "Coverage.Angle", "Throat.Diameter",
             "Throat.Angle", "Length", "Term.n", "Term.s", "Term.k", "Term.q", "OS.k", "OS.h", "n", "s", "h"}
            - {"Rot", *_ATH_BLOCK_ONLY_AT_TOP})
    candidates = sorted(read)
    found: list[tuple[str, str | None]] = []
    for key, value in extra_keys.items():
        if parked(key) or mesher._ath_item_ignored(key, block=False) or key in _ATH_MESH_OUTPUT_KEYS:
            continue
        # Judged by the named pass (`_refuse_unsupported_ath_items`), which has
        # already accepted these at their no-op values.
        if _ath_unsupported_reason(key) is not None or key in ("Mesh.RearShape", "Throat.Profile"):
            continue
        if key in read:
            continue
        if key.startswith(_ATH_NAMESPACES_IGNORING_UNKNOWN):
            ignored.append(IgnoredSetting(
                key=key, value=value,
                note=f"ATH has no {key} key and ignores it, so it has no effect here either.",
            ))
            continue
        if key in _ATH_IGNORED_WITH_NOTE:
            ignored.append(IgnoredSetting(
                key=key, value=value, note=f"{key} is not applied: {_ATH_IGNORED_WITH_NOTE[key]}.",
            ))
            continue
        if key in _ATH_BLOCK_ONLY_AT_TOP:
            ignored.append(IgnoredSetting(
                key=key, value=value,
                note=f"ATH reads {key} only inside the R-OSSE block, so it has no effect at top level.",
            ))
            continue
        if _ath_is_noop(key, value, _ATH_UNREAD_NOOP_VALUES):
            continue
        reason = (
            _UNSUPPORTED_ATH_REASONS.get(key)
            or mesher._UNSUPPORTED_ATH_REASONS.get(key)
            or mesher._ath_refusal_reason(key, candidates)
            or "WG does not read this key and ATH may apply it"
        )
        found.append((key, reason))
    for name in extra_blocks:
        base = name.split(":", 1)[0].strip()
        if parked(name) or mesher._ath_item_ignored(name, block=True):
            continue
        if (base.startswith(_ATH_NAMESPACES_IGNORING_UNKNOWN) or base in _ATH_READ_BLOCKS
                or _ath_unsupported_reason(base) is not None or base.startswith("WG.")):
            continue
        reason = (
            _UNSUPPORTED_ATH_REASONS.get(base)
            or mesher._UNSUPPORTED_ATH_REASONS.get(base)
            or "WG does not read this block and ATH may apply it"
        )
        found.append((f"{base} = {{...}}", reason))
    if found:
        details = "; ".join(f"{written} ({reason})" for written, reason in found)
        raise TextConfigError(
            f"unsupported item(s) in ATH config: {details}. ATH applies or would reject "
            "these and this importer does not read them, building a different model than "
            "the file describes. Remove them, or prefix a name with '_' to disable it."
        )


def _build_payload(
    flat_source: Mapping[str, str],
    blocks: Mapping[str, _RawBlock],
    *,
    dialect: Literal["mwg", "ath"],
    ignored_profile: list[IgnoredSetting],
    refuse_unsupported: bool = False,
    v2: bool = False,
    v3: bool = False,
    truncation_enabled: bool = False,
) -> dict[str, Any]:
    from .throat_stretch import coefficient, text_number, validate_composition

    flat = dict(flat_source)
    formula = _formula(flat, blocks, v2=v2)
    # Validate every supplied occurrence, including sections ATH ignores.
    for items in (flat, *(block.items for block in blocks.values())):
        for key in ("s1", "s2"):
            if key in items:
                try:
                    coefficient(text_number(items[key]), key)
                except ValueError as exc:
                    raise TextConfigError(str(exc)) from exc
    block_name = _profile_block_name(formula, blocks)
    selected = blocks[block_name].items if block_name is not None else flat
    if dialect == "ath" and not selected:
        # An empty ATH selector leaves the formula controls at top level.
        selected = flat
    stretch = {key: text_number(selected[key]) for key in ("s1", "s2") if key in selected}
    active_stretch = stretch.get("s1", 0) != 0 and stretch.get("s2", 0) != 0
    if block_name is not None and formula in {"OSSE", "R-OSSE"} and (active_stretch or dialect == "ath"):
        in_block = [key for key in ("Throat.Ext.Length", "Throat.Ext.Angle", "Slot.Length") if key in blocks[block_name].items]
        if in_block:
            raise TextConfigError(
                f"{', '.join(in_block)} must be top-level keys — ATH ignores them inside "
                f"the {formula if dialect == 'ath' else block_name} block; move them out of the block"
            )
    if formula not in {"OSSE", "R-OSSE"} and any(text_number(items[key]) != 0 for items in (flat, *(block.items for block in blocks.values())) for key in ("s1", "s2") if key in items):
        message = ("OSSE/R-OSSE shape keys are not valid with formula ICW" if formula == "ICW"
                   else f"formula {formula} does not accept OSSE/R-OSSE profile coefficient keys")
        raise TextConfigError(message)
    if dialect == "ath" and formula == "OSSE" and active_stretch and not any(key in selected for key in ("L", "Length")):
        raise TextConfigError("ATH OSSE text configs must set Length")
    refusal_keys = {*flat, *selected, *blocks} if dialect == "ath" and active_stretch else set()
    multi_source = sorted(key for key in refusal_keys if key == "Source.Contours"
                          or key.startswith(("LFSource", "Source.Velocity.")))
    if dialect == "ath" and refuse_unsupported and v2 and "Source.Contours" in {*flat, *selected, *blocks}:
        # Fresh contour imports use the mesher's diagnostic even without
        # throat stretch. Saved v1/native files retain their original reader.
        from hornlab_mesher.config_parser import ConfigError, _reject_unsupported_ath_keys
        try:
            _reject_unsupported_ath_keys(flat, selected, {}, {name: block.items for name, block in blocks.items()})
        except ConfigError as exc:
            raise TextConfigError(ath_import_failure(exc)) from exc
    if multi_source:
        raise TextConfigError(
            "multi-source ATH configs are not supported by this mesher "
            f"(saw {', '.join(multi_source)}); only the single cap/disc throat source is implemented"
        )
    if active_stretch:
        throat_profile = selected.get("Throat.Profile", flat.get("Throat.Profile"))
        if throat_profile is not None and text_number(throat_profile) != 1:
            raise TextConfigError(f"Throat.Profile = {text_number(throat_profile)} is not supported; only the OS-SE profile (1) is implemented")
    rollback = sorted(key for key in refusal_keys if key == "Rollback" or key.startswith("Rollback."))
    if rollback and not _ath_rollback_disabled(flat, fresh=refuse_unsupported):
        raise TextConfigError(f"Rollback is not supported by this mesher (saw {', '.join(rollback)})")
    if dialect == "ath" and refuse_unsupported:
        _refuse_unsupported_ath_items(flat, blocks, formula=formula, block_name=block_name)
    composition = {**stretch}
    for key in ("Throat.Ext.Length", "Throat.Ext.Angle", "Slot.Length"):
        if key in flat:
            composition[key] = text_number(flat[key])
    # V1/native retain block Rot precedence. Current imports ignore it.
    # Top-level rotation also participates in stretch composition validation.
    if "Rot" in selected and formula == "OSSE" and not v2:
        composition["Rot"] = text_number(selected["Rot"])
    elif "Rot" in flat:
        composition["Rot"] = text_number(flat["Rot"])
    guide_items: dict[str, str] = {}
    if active_stretch:
        # Match the mesher's namespace and block precedence exactly.
        for prefix in ("GCurve.", "GCURVE."):
            guide_items.update({key[len(prefix):]: value for key, value in flat.items() if key.startswith(prefix)})
        for name in ("GCurve", "GCURVE"):
            if name in blocks:
                guide_items.update(blocks[name].items)
        for key, value in guide_items.items():
            name = "GCurve." + key
            if name in _OSSE_MAP:
                composition[name] = text_number(value)
    try:
        validate_composition(composition, formula, length_supplied="Length" in flat)
    except ValueError as exc:
        raise TextConfigError(str(exc)) from exc
    if active_stretch and formula == "R-OSSE" and all(composition.get(k, 0) != 0 for k in ("GCurve.Type", "GCurve.Width")):
        raise TextConfigError("throat stretch geometry is invalid: guiding curves are only supported with formula OSSE")
    ath_radius = None
    if dialect == "ath" and formula in {"OSSE", "R-OSSE"} and "Throat.Diameter" in selected:
        # Reuse the mesher's bounded numeric-expression evaluator. Validate
        # the selected diameter even when an explicit r0 owns the radius.
        from hornlab_mesher.profile_common import eval_param

        diameter = text_number(selected["Throat.Diameter"])
        try:
            if _references_azimuth(diameter):
                raise ValueError("azimuth-varying diameter is unsupported")
            ath_radius = eval_param(diameter) / 2.0
        except (SyntaxError, TypeError, ValueError, OverflowError) as exc:
            raise TextConfigError(
                f"Throat.Diameter must be a positive finite number; got {diameter!r}. "
                "Use a numeric value or constant numeric expression in millimetres; "
                "azimuth-varying diameter expressions are not supported."
            ) from exc
        if not math.isfinite(ath_radius) or ath_radius <= 0:
            raise TextConfigError(
                f"Throat.Diameter must be a positive finite number that yields a positive radius; got {diameter!r}"
            )
    # The mesher maps aliases in this order, regardless of their source order.
    profile_aliases = (
        ("r0", "r0"), ("a", "a"), ("Coverage.Angle", "a"),
        ("a0", "a0"), ("Throat.Angle", "a0"),
        ("k", "k"), ("OS.k", "k"), ("Term.k", "k"), ("q", "q"), ("Term.q", "q"),
    )
    if formula == "OSSE":
        profile_aliases += (
            ("L", "L"), ("Length", "L"), ("n", "n"), ("Term.n", "n"),
            ("s", "s"), ("Term.s", "s"), ("h", "h"), ("OS.h", "h"), ("Rot", "rotation"),
        )
    elif formula == "R-OSSE":
        profile_aliases += tuple((key, key) for key in ("R", "m", "b", "r", "tmax"))
    active_aliases = dict(profile_aliases) if active_stretch else {}
    consumed_blocks = _legacy_sections(flat, blocks)
    consumed_blocks.add("CadLink")
    consumed_keys: set[str] = set()
    if formula == "FREEFORM":
        payload = _freeform_payload(flat, blocks)
        consumed_keys.update(key for key in flat if key in _FREEFORM_FLAT_ITEMS)
        consumed_blocks.update(key for key in blocks if key in _FREEFORM_BLOCKS)
    else:
        payload = {"formula": formula}
        formula_block = blocks.get(block_name) if block_name is not None else None
        if formula_block:
            consumed_blocks.add(block_name)
            for key, value in formula_block.items.items():
                if key == 'trunc' and formula == 'R-OSSE' and dialect == 'ath' and truncation_enabled:
                    # The mesher owns the bounded construction and validates
                    # this member below before it becomes persisted data.
                    continue
                if v2 and formula == "OSSE" and key == "Rot":
                    ignored_profile.append(IgnoredSetting(
                        key="OSSE.Rot", value=value,
                        note="ATH ignores OSSE.Rot; use top-level Rot.",
                    ))
                    continue
                # Active ATH profiles consume only the mesher's profile keys.
                # Global Scale is top-level; R-OSSE Rot/Length are ignored in
                # the block, even though their top-level copies can refuse.
                if dialect == "ath" and (
                    (active_stretch and (
                        key == "Scale" or (formula == "R-OSSE" and key not in {
                            *active_aliases, "s1", "s2", "Throat.Diameter", "Throat.Profile",
                        })
                    )) or (v3 and formula == "R-OSSE" and key == "Rot")
                ):
                    note = f"ATH ignores {key} inside the {block_name} profile block. "
                    note += ("Global Scale is read only at top level." if key == "Scale" else
                             f"ATH does not read it from the block, so it has no effect "
                             f"on the imported geometry; {key} is not applied.")
                    ignored_profile.append(IgnoredSetting(
                        key=f"{block_name}.{key}", value=value, note=note,
                    ))
                elif key == "Scale":
                    payload["scale"] = value
                elif key in ("s1", "s2"):
                    if formula in {"OSSE", "R-OSSE"}:
                        payload[key] = text_number(value)
                elif active_stretch and key in active_aliases:
                    payload[active_aliases[key]] = value
                elif formula in {"OSSE", "R-OSSE"} and key == "Throat.Diameter":
                    if dialect == "ath":
                        # Selected ATH radius precedence is handled below.
                        continue
                    elif "r0" not in formula_block.items:
                        payload["r0"] = _numeric_or_expression_divide_by_two(value)
                elif dialect == "ath" and active_stretch and formula == "R-OSSE" and key == "Throat.Profile":
                    # Already validated above; not an R-OSSE profile field.
                    continue
                elif formula == "OSSE" and key == "Term.k":
                    payload["k"] = value
                elif formula == "OSSE" and key in _OSSE_MAP:
                    _put(payload, _OSSE_MAP[key], value)
                else:
                    payload[key] = value

    if active_stretch or v2:
        for key, target in profile_aliases:
            if key in selected and not (v2 and key == "Rot"):
                payload[target] = selected[key]
                if v2 and selected is flat:
                    consumed_keys.add(key)
    if formula in {"OSSE", "R-OSSE"}:
        payload.update(stretch)
    consumed_keys.update(key for key in ("s1", "s2") if key in flat)

    for key, path in _COMMON_MAP.items():
        if key in flat:
            _put(payload, path, flat[key])
            consumed_keys.add(key)

    if formula == "OSSE":
        for key, path in _OSSE_MAP.items():
            if key in flat:
                # A populated ATH OSSE block owns the formula parameters;
                # Rot alone has the mesher's explicit top-level fallback.
                block = blocks.get("OSSE")
                if not block or not block.items or (not active_stretch and not v2) or key.startswith("GCurve.") or key.startswith("CircArc.") or (key == "Throat.Profile" and key not in block.items):
                    _put(payload, path, flat[key])
                elif key == "Rot" and (v2 or "Rot" not in block.items):
                    _put(payload, path, flat[key])
                consumed_keys.add(key)
        if dialect != "ath" and "Throat.Diameter" in flat and (not active_stretch or (block_name is None and "r0" not in selected)):
            payload["r0"] = _numeric_or_expression_divide_by_two(flat["Throat.Diameter"])
            consumed_keys.add("Throat.Diameter")
        if dialect == "ath":
            # ATH's own defaults for OSSE keys the file may omit (Ath 4.8.2 User
            # Guide 4.1.1), matching hornlab_mesher.config_parser. Leaving them
            # unset instead falls through to the mesher's native-config defaults
            # (a0 = 15.5, s = 0), which silently rebuilds the throat at a
            # different opening angle -- and with it the auto source cap, whose
            # radius is r0/sin(a0). ATH's Throat.Angle = 0 makes that radius
            # infinite, i.e. a flat source; 15.5 domes it by ~1.7 mm.
            # ATH's binary defaults an omitted Term.s to 0.5, not the guide's
            # 0.7: an explicit 0.5 gives byte-identical output (measured on
            # V2025-12 and V2026-09a), and 0.7 widens the mouth by a fifth.
            payload.setdefault("a0", 0)
            payload.setdefault("s", 0.5)
            if v2:
                payload.setdefault("a", 45)

    if dialect == "ath" and formula in {"OSSE", "R-OSSE"}:
        if v2 and formula == "OSSE" and block_name and "r0" in blocks[block_name].items:
            if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", blocks[block_name].items["r0"].strip()):
                raise TextConfigError("OSSE.r0 must be a literal number; ATH reads only a leading number from expressions")
        if formula == "R-OSSE":
            # Selected R-OSSE controls own the profile even without active
            # stretch, including flat controls beside an empty selector.
            for key, target in profile_aliases:
                if key in selected:
                    payload[target] = selected[key]
                    if selected is flat:
                        consumed_keys.add(key)
        if "r0" in selected:
            payload["r0"] = selected["r0"]
        elif ath_radius is not None:
            payload["r0"] = ath_radius
        elif active_stretch:
            # The raw ATH radius default participates in global Scale.
            payload["r0"] = 12.7
        if "Throat.Diameter" in flat:
            consumed_keys.add("Throat.Diameter")
        if v2 and formula == "R-OSSE":
            for key, value in {"R": 200, "a": 40, "a0": 0, "r": .25, "m": .9, "b": .4, "q": 3.5}.items():
                payload.setdefault(key, value)

    if dialect == "ath" and formula != "FREEFORM":
        # ATH's Length is the nominal axial depth of the whole device, so
        # Slot.Length is carved OUT of it; the application's own default treats
        # Length as the flare alone and adds the slot on top. Without this an
        # ATH import with a slot is built too long, and an azimuthally varying
        # Slot.Length -- ATH's own m2-clone uses 45 - 42*sin(2*p)^4 -- tilts the
        # mouth out of plane, which an infinite-baffle build rejects outright.
        # hornlab_mesher.config_parser stamps the same mode on its ATH path.
        payload.setdefault("length_mode", "total")

    if active_stretch and formula == "OSSE":
        for key, value in guide_items.items():
            name = "GCurve." + key
            if name in _OSSE_MAP:
                _put(payload, _OSSE_MAP[name], value)
        consumed_blocks.update(name for name in ("GCurve", "GCURVE") if name in blocks)
        consumed_keys.update(key for key in flat if key.startswith(("GCurve.", "GCURVE.")))

    enclosure = _enclosure(blocks, flat if dialect == "ath" and (refuse_unsupported or v2) else None, v2=v2)
    if enclosure is not None:
        payload["enclosure"] = enclosure
        consumed_blocks.add("Mesh.Enclosure")
        if dialect == "ath" and (refuse_unsupported or v2):
            consumed_keys.update(
                key for key in flat
                if key.startswith(_ENCLOSURE_FLAT_PREFIX)
                and _ath_enclosure_member(key[len(_ENCLOSURE_FLAT_PREFIX):])
            )

    if v2:
        mesh = payload.setdefault("mesh", {})
        for key, target in (("Mesh.RearShape", "ath_rear_shape"),
                            ("Mesh.RearShape.FrontOffset", "ath_rear_front_offset"),
                            ("Mesh.RearShape.Step", "ath_rear_step")):
            if key in flat:
                mesh[target] = _ath_number(flat[key])
                if mesh[target] is None:
                    raise TextConfigError(f"{key} must be a finite number")
                consumed_keys.add(key)
        if "Mesh.Roundover" in blocks:
            block = blocks["Mesh.Roundover"]
            unknown = [key for key in block.items if key not in {"Radius", "Segments"} and not key.startswith("_")]
            if unknown or block.lines:
                raise TextConfigError("unsupported Mesh.Roundover member(s): " + ", ".join(unknown or block.lines))
            mesh["ath_roundover"] = {"radius": block.items.get("Radius"), "segments": block.items.get("Segments", 5)}
            consumed_blocks.add("Mesh.Roundover")
        if "NAC" in flat:
            try:
                number = Decimal(flat["NAC"])
                if not number.is_finite() or number != number.to_integral_value():
                    raise ValueError("expected an integer")
                payload["ath_nac"] = int(number)
            except (ValueError, InvalidOperation) as exc:
                raise TextConfigError(f"NAC must be a finite integer, got {flat['NAC']!r}") from exc
            payload["ath_nac_present"] = True
            consumed_keys.add("NAC")
            ignored_profile.append(IgnoredSetting(key="NAC", value=flat["NAC"], note="NAC presence preserves Mesh.AngularSegments without the CornerSegments addition; its value only controls ATH ring-spline splitting and is ignored."))
        if mesh.get("ath_rear_shape") == 3:
            mesh.setdefault("ath_rear_front_offset", 40)
            mesh.setdefault("ath_rear_step", 25)

    if v3 and formula in {"OSSE", "R-OSSE"}:
        # The native parser owns the values and section precedence. Consume
        # these here, then retain its validated values below before schema load.
        consumed_keys.update(key for key in ("Scale.Z", "Mesh.ThroatExtSegments") if key in flat)
        if formula == "R-OSSE" and "Rot" in flat:
            payload["rotation"] = flat["Rot"]
            consumed_keys.add("Rot")

    for key, target in (("_athAxialSamplingRule", "ath_axial_sampling_rule"), ("_athNacPresent", "ath_nac_present")):
        if key in flat:
            payload[target] = flat[key]
            consumed_keys.add(key)
    if truncation_enabled:
        consumed_keys.add('_athRosseTrunc')

    payload["extra_keys"] = {key: value for key, value in flat.items() if key not in consumed_keys}
    payload["extra_blocks"] = {
        name: ConfigBlock(
            items=block.items,
            lines=block.lines,
            comments=block.comments,
            entries=block.entries,
        ).model_dump()
        for name, block in blocks.items()
        if name not in consumed_blocks
    }
    if dialect == "ath" and refuse_unsupported:
        _refuse_unread_ath_items(payload["extra_keys"], payload["extra_blocks"], ignored_profile)
    return payload


def _ath_enclosure_items(flat: Mapping[str, str], blocks: Mapping[str, _RawBlock]) -> dict[str, str]:
    """``Mesh.Enclosure`` members as the design mesher's text parser merges them."""

    block = blocks.get("Mesh.Enclosure")
    return {
        **{key[len(_ENCLOSURE_FLAT_PREFIX):]: value for key, value in flat.items()
           if key.startswith(_ENCLOSURE_FLAT_PREFIX) and len(key) > len(_ENCLOSURE_FLAT_PREFIX)},
        **(block.items if block is not None else {}),
    }


def _apply_ath_lf_sources(
    payload: dict[str, Any], enclosure_items: Mapping[str, str], quadrants: Any,
    mesher_config: Mapping[str, Any], ignored: list[IgnoredSetting],
) -> None:
    """Import ATH ``Mesh.Enclosure.LFSource.A``/``B`` as design assembly woofers.

    The design mesher reads the blocks and reports its normalisation (an
    omitted weight driven at 0 dB, zero or repeated SIDs left unset, B kept
    in full domain); WG mints the radiator identities and keeps ATH's
    placement relations. The box is ATH's own: the mesher's default depth and
    margins fill only what the file leaves out, and nothing is enlarged.
    """

    import uuid

    from hornlab_mesher.config_parser import ConfigError, ath_enclosure_sources

    from server.contracts.assembly import HF_RADIATOR_ID

    try:
        rows, notes, override = ath_enclosure_sources(enclosure_items, quadrants=quadrants)
    except ConfigError as exc:
        raise TextConfigError(ath_import_failure(exc)) from exc
    ignored.extend(IgnoredSetting(key=key, value=value, note=note) for key, value, note in notes)
    if not rows:
        return
    if override is not None:
        payload.setdefault("mesh", {})["quadrants"] = override
    resolved = mesher_config.get("enclosure") or {}
    enclosure = payload.setdefault("enclosure", {})
    if enclosure.get("depth") is None:
        enclosure["depth"] = resolved["depth_mm"]
    for name in ("space_l", "space_t", "space_r", "space_b"):
        if enclosure.get(name) is None and resolved.get(name + "_mm") is not None:
            enclosure[name] = resolved[name + "_mm"]
    woofers: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = [
        {"id": str(uuid.uuid4()), "label": "HF", "members": [{"radiator_id": HF_RADIATOR_ID}]}
    ]
    for row in rows:
        radiator = str(uuid.uuid4())
        ath = {"key": row["ath"]["key"],
               **{name: row["ath"][name] for name in ("weight", "sid") if name in row["ath"]}}
        woofers.append({
            "id": radiator, "label": row["label"], "enabled": True, "radius_mm": row["radius_mm"],
            "shape": dict(row["shape"]), "resolution_mm": row["resolution_mm"],
            "placement": dict(row["placement"]), "drive": row["drive"]["kind"], "ath": ath,
        })
        # A stated nonzero DrivingWeight scales the prescribed velocity; its
        # sign is polarity. Zero is a rigid, undriven diaphragm (``drive``).
        weight = ath.get("weight")
        member: dict[str, Any] = {"radiator_id": radiator}
        if weight not in (None, 0):
            if abs(weight) != 1:
                member["weight"] = abs(weight)
            if weight < 0:
                member["invert"] = True
        groups.append({"id": str(uuid.uuid4()), "label": row["label"], "members": [member]})
    payload["assembly"] = {"woofers": woofers, "signal_groups": groups}


def _name_unused_settings(
    ignored: list[IgnoredSetting], dropped: list[tuple[str, str, str]], payload: Mapping[str, Any],
    geometry: tuple[Mapping[str, str], Mapping[str, _RawBlock], Mapping[str, Any]] | None = None,
) -> None:
    """Add what a new import drops or reads differently from ATH, each setting once."""

    from .ath_import_notes import dropped_item_notes, geometry_notes, solver_notes

    changed: list[tuple[str, str, str]] = []
    if geometry is not None:
        flat, blocks, mesher_config = geometry
        changed = geometry_notes(flat, {name: block.items for name, block in blocks.items()}, payload,
                                 mesher_config, number=_ath_number, uses_azimuth=_references_azimuth)
    named = {item.key for item in ignored}
    for key, value, note in (
        *changed,
        *solver_notes(payload.get("simulation", {}), payload.get("extra_blocks", {}), _ath_number),
        *dropped_item_notes(dropped, _ath_number),
    ):
        if key not in named:
            named.add(key)
            ignored.append(IgnoredSetting(key=key, value=value, note=note))


def _mesher_validation_text(
    flat: Mapping[str, str], blocks: Mapping[str, _RawBlock], comments: list[str],
    payload: Mapping[str, Any], ignored: list[IgnoredSetting], *, preserve_passthrough: bool = False,
    fresh: bool = False,
) -> str:
    """Keep ATH profile precedence while parking WG's nongeometry extensions.

    WG accepts evaluated no-op switches, inactive enclosure preconfiguration,
    and solve metadata that the mesher's stricter text reader does not read.
    Normalize only those already checked cases before its geometry validation.
    """
    from .ath_import_notes import UNUSED_BLOCKS

    ignored_names = {item.key for item in ignored}
    # A fresh file reaches this point only after `_refuse_unsupported_ath_items`
    # refused azimuth-dependent no-op values; a saved one keeps its reading.
    rollback_off = _ath_rollback_disabled(flat, fresh=False)

    def items(source: Mapping[str, str], prefix: str = "") -> list[str]:
        rows = []
        for key, value in source.items():
            name = prefix + key
            if preserve_passthrough and name in payload.get("extra_keys", {}):
                continue
            if preserve_passthrough and name == "Source.VelocityConvention":
                # WG's explicit solver convention is saved metadata, outside
                # ATH's geometry vocabulary. Keep it in the design payload.
                continue
            if (name in ignored_names and name not in {"OSSE.Rot", "NAC"}) or name.startswith("WG."):
                continue
            if rollback_off and (name == "Rollback" or name.startswith("Rollback.")):
                continue
            if not (name == "Scale.Z" and uses_ath_v3_import(payload.get("text_import_version"))) and _ath_is_noop(name, value, fresh=False):
                continue
            if name in {"Mesh.RearShape", "Throat.Profile", "OSSE.Throat.Profile"}:
                number = _ath_number(value)
                if number is not None:
                    value = str(number)
            if name == "Rot" and _ath_number(value) == 0:
                value = "0"
            rows.append(f"{key} = {value}")
        return rows

    rows = list(comments)
    rows.extend(items(flat))
    enclosure = payload.get("enclosure")
    # Even a zero-depth enclosure conflicts with an explicit infinite baffle
    # in the mesher's fresh-import contract. Do not hide that authored pair.
    explicit_baffle = _ath_number(flat.get("ABEC.SimType", flat.get("Simulation.SimType", ""))) == 1
    # ATH builds the box for LF sources or Dim whatever Depth says, with the
    # design mesher's measured default depth; they are never preconfiguration.
    lf_box = any(_ath_enclosure_member(key) and key not in _ATH_ENCLOSURE_MEMBERS
                 for key in _ath_enclosure_items(flat, blocks))
    inactive_enclosure = (enclosure is not None
                          and _ath_number(str(enclosure.get("depth", "0"))) == 0
                          and not explicit_baffle and not lf_box)
    if inactive_enclosure:
        rows = [row for row in rows if not row.startswith(_ENCLOSURE_FLAT_PREFIX)]
        if payload.get("simulation", {}).get("sim_type") is None:
            rows.append("ABEC.SimType = 2")
    for name, block in blocks.items():
        if preserve_passthrough and name in payload.get("extra_blocks", {}):
            continue
        if fresh and name in UNUSED_BLOCKS and name in payload.get("extra_blocks", {}):
            continue  # WG builds without them and says so; the mesher's reader would use them
        if name == "CadLink" or name.startswith("WG.") or (inactive_enclosure and name == "Mesh.Enclosure"):
            continue
        if rollback_off and (name == "Rollback" or name.startswith("Rollback.")):
            continue
        if _ath_unsupported_reason(name) is not None and not any(
            not key.startswith("_") for key in block.items
        ) and not block.lines:
            continue
        rows.extend([f"{name} = {{", *items(block.items, name + "."), *block.lines, "}"])
    return "\n".join(rows)


PayloadImporter = Callable[[Mapping[str, Any]], tuple[dict[str, Any], list[MigrationApplication]]]


_REREAD = threading.local()
#: What the mesher's text parser says about a design's own ATH bookkeeping:
#: the items it ignores and the axial rule it picks, which WG records itself
#: (``ParsedDesign.ignored_profile``, ``ath_axial_sampling_rule``), and the
#: Mesh.RearShape = 3 wall clamp, which is the same on every read. They are
#: news once, when an ATH file is first imported.
_REREAD_NOTICES = (
    "[hornlab-mesher] ignoring ",
    "[hornlab-mesher] NAC present: ",
    "[hornlab-mesher] ATH axial sampling rule ",
    "[hornlab-mesher] Mesh.RearShape = 3 clamps ",
    "[hornlab-mesher] saved v1 geometry retains",
)


class _SavedDesignRereadFilter(logging.Filter):
    """Drop those notices while this thread re-reads a design WG saved.

    Every hash, freshness check and job read of an imported design goes back
    through the mesher's validation, and each one used to log the same seven
    lines again. Thread-scoped, so a first import running on another thread
    still logs its own.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(_REREAD, "active", False):
            return True
        return not str(record.msg).startswith(_REREAD_NOTICES)


_MESHER_PARSER_LOG = logging.getLogger("hornlab_mesher.config_parser")
_MESHER_PARSER_LOG.addFilter(_SavedDesignRereadFilter())


@contextmanager
def _saved_design_reread(active: bool) -> Iterator[None]:
    previous = getattr(_REREAD, "active", False)
    _REREAD.active = previous or active
    try:
        yield
    finally:
        _REREAD.active = previous


def parse(text: str, *, migrate: bool = True, import_payload: PayloadImporter = apply_migrations) -> ParsedDesign:
    """Keep authored ATH refusal metadata through the existing text wrapper.

    Load boundaries may supply an explicit saved-payload reader. The default
    performs only structural migrations and refuses retired table designs at
    schema validation; it never imports or fits geometry.
    """
    try:
        return _parse(text, migrate=migrate, import_payload=import_payload)
    except TextConfigError as exc:
        if (isinstance(text, str) and not _PRIVATE_BLOCK_START.search(text)
                and getattr(exc, "user_refusal", None) is None
                and getattr(exc, "public_message", None) is None):
            exc.user_refusal = _text_syntax_refusal(str(exc)).user_refusal
        raise


def _parse(text: str, *, migrate: bool = True, import_payload: PayloadImporter = apply_migrations) -> ParsedDesign:
    """Parse and validate a v1 text design, preserving raw expressions/extras.

    Dialect sniffing exactly mirrors ``src/geometry/params.js:65-67`` as called
    by ``src/modules/design/useCases.js:33-35``.
    """

    if not isinstance(text, str):
        raise TypeError("text must be a string")
    if text.lstrip("\ufeff \t\r\n").startswith("{"):
        # Only a JSON object naming the LOOKUP formula is a JSON design; any
        # other text keeps the config parser and its established refusals.
        try:
            payload = json.loads(text.removeprefix("\ufeff"))
        except ValueError:
            payload = None
        if isinstance(payload, dict) and payload.get("formula") == "LOOKUP":
            try:
                payload, applications = import_payload(payload)
                design = DesignConfig.model_validate(payload)
            except (ValueError, TypeError) as exc:
                raise TextConfigError(f"invalid Custom profile input: {exc}") from exc
            return ParsedDesign(design=design, dialect="mwg", migrations=applications)
    repeated: list[tuple[str, _RawBlock]] = []
    flat, blocks, comments, raw_values = _lex(text.removeprefix("\ufeff"), repeated)
    for comment in comments:
        for match in _DESIGN_FORMAT_STAMP.finditer(comment):
            version = int(match.group(1))
            if version > _DESIGN_FORMAT:
                raise TextConfigError(
                    f"unsupported design format {version}; "
                    f"this application supports up to {_DESIGN_FORMAT}"
                )
    from .cad_link import CadLink

    cadlink: CadLink | None = None
    if raw_cadlink := blocks.get("CadLink"):
        try:
            cadlink = CadLink.from_block(
                ConfigBlock(
                    items=raw_cadlink.items,
                    lines=raw_cadlink.lines,
                    comments=raw_cadlink.comments,
                    entries=raw_cadlink.entries,
                )
            )
        except (TypeError, ValueError, ValidationError) as exc:
            raise TextConfigError(f"invalid CadLink block: {exc}") from exc
    dialect: Literal["mwg", "ath"] = "mwg" if _MWG_SNIFF.search(text) else "ath"
    if dialect == "ath" and repeated and not any(_GEOMETRY_STAMP.match(c) for c in comments):
        from hornlab_mesher import config_parser as mesher_parser

        # Merge only fresh ATH profiles. Saved/native files keep their earlier
        # last-block reading; the mesher owns ATH's member precedence. Without
        # its shared helper, retain the existing repeated-profile refusal.
        ath_profile_members = getattr(mesher_parser, "ath_profile_members", None)
        profile_repeats = (
            {name for name, _block in repeated if name in mesher_parser._PROFILE_BLOCKS}
            if callable(ath_profile_members) else set()
        )
        for name in profile_repeats:
            declarations = [block for key, block in repeated if key == name] + [blocks[name]]
            blocks[name] = _RawBlock(
                items=ath_profile_members(block.items for block in declarations),
                lines=[line for block in declarations for line in block.lines],
                comments=[comment for block in declarations for comment in block.comments],
                entries=[entry for block in declarations for entry in block.entries],
            )

        # Retain earlier copies so an empty final Mesh cannot hide populated
        # members that ATH would merge. Only entirely empty Mesh copies are safe.
        populated_mesh = any(block.items or block.lines for name, block in repeated if name == "Mesh")
        repeated = [
            (name, block) for name, block in repeated
            if name not in profile_repeats and not mesher_parser._ath_item_ignored(name, block=True)
            and not (name == "Mesh" and not populated_mesh
                     and not blocks[name].items and not blocks[name].lines)
        ]
    if dialect == "ath" and repeated and not any(_GEOMETRY_STAMP.match(c) for c in comments):
        # Only profile merging is qualified here. Keep refusing other active
        # repeated blocks; WG's own files retain their passthrough semantics.
        raise TextConfigError(
            f"block {repeated[0][0]!r} appears more than once; ATH merges repeated "
            "blocks member by member and this importer does not. Combine "
            "the copies into one block, or prefix a copy with '_' to park it"
        )
    ignored_profile: list[IgnoredSetting] = []
    versions = {match.group(1) for comment in comments if (match := _GEOMETRY_STAMP.match(comment))}
    if len(versions) > 1:
        raise TextConfigError("conflicting geometry interpretation stamps")
    version = next(iter(versions), None)
    if version is not None and version not in {*TEXT_IMPORT_VERSIONS, NATIVE_GEOMETRY_VERSION}:
        raise TextConfigError("This design was saved by a newer version of WG. Update WG to open it.")
    native = blocks.get("WG.NativeDesign")
    if native is not None:
        from .native import NATIVE_FORMULAS

        if dialect != "mwg" or version != NATIVE_GEOMETRY_VERSION:
            raise TextConfigError("WG.NativeDesign requires a native WG design file")
        if flat or set(blocks) - {"WG.NativeDesign", "CadLink", "Report", "WG.Solve"}:
            raise TextConfigError("Native WG files cannot mix native and legacy geometry controls")
        if set(native.items) != {"Payload"} or native.lines:
            raise TextConfigError("WG.NativeDesign requires exactly one JSON Payload")
        try:
            payload = json.loads(native.items["Payload"])
            if not isinstance(payload, dict) or payload.get("formula") not in NATIVE_FORMULAS | {"LOOKUP"}:
                raise ValueError("WG.NativeDesign requires a native formula")
            for name in ("Report", "WG.Solve"):
                if name in blocks:
                    block = blocks[name]
                    payload.setdefault("extra_blocks", {})[name] = ConfigBlock(
                        items=block.items, lines=block.lines, comments=block.comments, entries=block.entries
                    ).model_dump()
            payload, applications = import_payload(payload)
            design = DesignConfig.model_validate(payload)
        except (ValueError, TypeError) as exc:
            raise TextConfigError(f"invalid native design: {exc}") from exc
        return ParsedDesign(
            design=design, dialect="mwg", comments=comments, source_text=None if applications else text, migrations=applications,
            cadlink=cadlink, _initial_fingerprint=_semantic_fingerprint(design),
        )
    geometry_dialect = "mwg" if version == NATIVE_GEOMETRY_VERSION else "ath" if version in TEXT_IMPORT_VERSIONS else dialect
    import_version = version if version in TEXT_IMPORT_VERSIONS else TEXT_IMPORT_VERSION if geometry_dialect == "ath" else None
    if dialect == "ath" and version is None and "OSSE" in blocks:
        from hornlab_mesher.text_import import ath_axial_sampling_rule, ath_osse_block_noops

        try:
            _, ath_version = ath_axial_sampling_rule(text)
        except ValueError as exc:
            raise TextConfigError(ath_import_failure(exc, setting="ATH version comments")) from exc
        for key, value, note in ath_osse_block_noops(
                flat, {name: block.items for name, block in blocks.items()}, ath_version=ath_version):
            if key.startswith("OSSE."):
                blocks["OSSE"].items.pop(key.removeprefix("OSSE."))
            else:
                flat.pop(key)
            ignored_profile.append(IgnoredSetting(key, value, note))
    controls_config = None
    if dialect == "ath" and version is None and "Throat.Ext.Ctrl" in flat:
        # The mesher owns ATH interpretation and certification. Only fresh,
        # previously refused inputs can enter the native controls construction.
        from hornlab_mesher.config_parser import ConfigError, collect_ignored_ath_items, parse_text_config
        try:
            with collect_ignored_ath_items() as dropped:
                controls_config = parse_text_config(text)
        except (ConfigError, ValueError) as exc:
            raise TextConfigError(ath_import_failure(exc, setting="Throat.Ext.Ctrl")) from exc
        flat = dict(flat)
        flat.pop("Throat.Ext.Ctrl")
    truncation_enabled = version is None and dialect == 'ath'
    if '_athRosseTrunc' in flat:
        if flat['_athRosseTrunc'].strip() != '1' or not uses_ath_v3_import(import_version):
            raise TextConfigError('R-OSSE.trunc needs a current import and _athRosseTrunc = 1. Re-import a copy of the original file.')
        truncation_enabled = True
    # Refuse only files that are ATH by their own text and carry no WG stamp. A WG-saved file that
    # carries the text-import geometry stamp is read with ATH geometry but keeps
    # native passthrough semantics, so it never becomes unopenable.
    payload = _build_payload(
        flat, blocks, dialect=geometry_dialect, ignored_profile=ignored_profile,
        refuse_unsupported=dialect == "ath" and version is None,
        v2=uses_current_ath_import(import_version),
        v3=uses_ath_v3_import(import_version),
        truncation_enabled=truncation_enabled,
    )
    if controls_config is not None:
        from .native import controls_import_payload
        _name_unused_settings(ignored_profile, dropped, payload)
        payload.update(controls_import_payload(controls_config))
        try:
            design = DesignConfig.model_validate(payload)
        except (ValueError, TypeError) as exc:
            raise TextConfigError(ath_import_failure(exc, setting="Throat.Ext.Ctrl")) from exc
        return ParsedDesign(
            design=design, dialect=dialect, comments=comments, cadlink=cadlink,
            source_text=None, _initial_fingerprint=_semantic_fingerprint(design),
            ignored_profile=ignored_profile,
            migrations=[MigrationApplication(
                "ath-exact-throat-controls",
                "Imported the six throat coordinates as native exact controls. "
                "The supplied body-join corner is preserved. Save in WG format to retain this construction.",
            )],
        )
    geometry_controls = blocks.get("WG.Geometry")
    if geometry_controls is not None:
        if version is None or set(geometry_controls.items) != {"Payload"} or geometry_controls.lines:
            raise TextConfigError("WG.Geometry requires a stamped WG design and exactly one JSON Payload")
        try:
            controls = json.loads(geometry_controls.items["Payload"])
            if not isinstance(controls, dict) or set(controls) - {"cross_section", "depth_margin_mm", "icw", "assembly", "surface_deviation_mm", "osse_expression_dialects"}:
                raise ValueError("unknown WG.Geometry controls")
            if "osse_expression_dialects" in controls:
                dialects = controls["osse_expression_dialects"]
                if payload["formula"] != "OSSE" or not isinstance(dialects, dict) or set(dialects) - OSSE_BODY_KEYS.keys():
                    raise ValueError("OSSE expression dialects require shared OSSE body fields")
                for name, expression_dialect in dialects.items():
                    if expression_dialect not in {"ath", "wg-v1"} or not isinstance(payload.get(name), str):
                        raise ValueError("OSSE expression dialects require an expression and ath or wg-v1")
                    payload[name] = {"raw": payload[name], "dialect": expression_dialect}
            if "icw" in controls:
                advanced = controls["icw"]
                if payload["formula"] != "ICW":
                    raise ValueError("advanced ICW controls require an ICW design")
                if not isinstance(advanced, dict) or set(advanced) - set(ICW_ADVANCED_KEYS):
                    raise ValueError("unknown advanced ICW controls")
                payload.update(advanced)
            if "cross_section" in controls:
                payload["cross_section"] = controls["cross_section"]
            if "depth_margin_mm" in controls:
                payload.setdefault("enclosure", {})["depth_margin_mm"] = controls["depth_margin_mm"]
            if "assembly" in controls:
                payload["assembly"] = controls["assembly"]
            if "surface_deviation_mm" in controls:
                payload.setdefault("mesh", {})["surface_deviation_mm"] = controls["surface_deviation_mm"]
            payload["extra_blocks"].pop("WG.Geometry", None)
        except (ValueError, TypeError) as exc:
            raise TextConfigError(f"invalid WG.Geometry controls: {exc}") from exc
    fresh_ath = version is None and dialect == "ath" and payload["formula"] != "FREEFORM"
    if import_version is not None and payload["formula"] != "FREEFORM":
        payload["text_import_version"] = import_version
        if fresh_ath:
            ignored_profile.extend(IgnoredSetting(*entry) for entry in apply_ath_import_defaults(payload))
    if uses_current_ath_import(payload.get("text_import_version")):
        from hornlab_mesher.text_import import ath_axial_sampling_rule
        try:
            rule, _echo = ath_axial_sampling_rule(text)
        except ValueError as exc:
            raise TextConfigError(ath_import_failure(exc, setting="ATH version comments")) from exc
        payload.setdefault("ath_axial_sampling_rule", rule)
        payload.setdefault("ath_nac_present", False)
    applications: list[MigrationApplication] = []
    if migrate:
        try:
            payload, applications = import_payload(payload)
        except (OverflowError, ValueError) as exc:
            raise TextConfigError(str(exc)) from exc
    mesh_payload = payload.get("mesh", {})
    fresh_axial_source = False
    if (fresh_ath or uses_ath_v3_import(payload.get("text_import_version"))
            or mesh_payload.get("ath_roundover") is not None or mesh_payload.get("ath_rear_shape") == 3):
        # The mesher owns the bounded combinations and their named diagnostics.
        # This is config validation only; no surfaces or mesh jobs are built.
        from hornlab_mesher.config_parser import ConfigError, collect_ignored_ath_items, parse_text_config
        try:
            validation_text = _mesher_validation_text(
                flat, blocks, comments, payload, ignored_profile,
                preserve_passthrough=uses_ath_v3_import(version), fresh=version is None,
            )
            # Only a text WG saved (it carries WG's geometry stamp) is a
            # re-read; any unstamped text keeps every notice.
            with _saved_design_reread(version is not None), collect_ignored_ath_items() as dropped:
                mesher_config = parse_text_config(validation_text)
            if uses_ath_v3_import(import_version):
                from hornlab_mesher.text_import import ATH_AXIAL_RULE_KEY

                # WG persists this metadata explicitly; the native text reader
                # selects its default from the ATH header instead.
                mesher_config[ATH_AXIAL_RULE_KEY] = payload["ath_axial_sampling_rule"]
                if "Scale.Z" in flat and "athAxialScale" not in mesher_config:
                    from hornlab_mesher.profile_common import eval_param

                    # Retain an explicitly authored no-op for later edits. The
                    # native reader has accepted it; reuse its scalar evaluator.
                    mesher_config["athAxialScale"] = eval_param(flat["Scale.Z"])
            validate_ath_mesher_config(mesher_config)
        except AthImportError as exc:
            raise TextConfigError(exc.args[0]) from exc
        except (ConfigError, ValueError) as exc:
            raise TextConfigError(ath_import_failure(
                exc, profile_block=_profile_block_name(payload["formula"], blocks),
            )) from exc
        if uses_ath_v3_import(import_version):
            if 'athRosseTruncMm' in mesher_config:
                payload['ath_rosse_trunc_mm'] = mesher_config['athRosseTruncMm']
            if "athAxialScale" in mesher_config:
                payload["ath_axial_scale"] = mesher_config["athAxialScale"]
            if "athThroatExtSegments" in mesher_config.get("mesh", {}):
                payload.setdefault("mesh", {})["ath_throat_ext_segments"] = mesher_config["mesh"]["athThroatExtSegments"]
        if fresh_ath:
            # Acceptance of this enum is the capability check: the pinned
            # parser refuses it, so its existing imports keep their reading.
            # For newly accepted input, use the mesher's resolved block/dotted
            # precedence rather than WG's legacy section flattening.
            velocity = mesher_config.get("source", {}).get("sourceVelocity")
            if velocity == 2:
                payload.setdefault("source", {})["velocity"] = velocity
                fresh_axial_source = True
            _apply_ath_lf_sources(payload, _ath_enclosure_items(flat, blocks),
                                  flat.get("Mesh.Quadrants"), mesher_config, ignored_profile)
            _name_unused_settings(ignored_profile, dropped, payload, (flat, blocks, mesher_config))
    try:
        design = DesignConfig.model_validate(payload)
    except ValidationError as exc:
        raise TextConfigError(str(exc)) from exc
    if fresh_axial_source:
        from server.design.source_motion import source_motion

        # Newly accepted axial imports need an explicit editor convention.
        # Saved designs retain their existing convention and numeric reading.
        motion = source_motion(design.root.source)
        if motion == "axial":
            design.root.source.velocity_convention = motion
    block_name = _profile_block_name(design.formula, blocks)
    return ParsedDesign(
        design=design,
        dialect=dialect,
        migrations=applications,
        comments=comments,
        raw_values=raw_values,
        cadlink=cadlink,
        # Imported LF sources were given radiator identities here, which the
        # ATH text does not carry: keep them by never re-writing that text.
        source_text=None if fresh_ath and design.root.assembly is not None else text,
        ignored_profile=ignored_profile + [
            IgnoredSetting(
                key=f"{name}.{key}" if name else key,
                value=value,
                note=f"ATH reads {key} from the {block_name or design.formula} profile section. This value is ignored; move it into that section to use it.",
            )
            for name, items in [("", flat), *((name, block.items) for name, block in blocks.items())]
            for key, value in items.items()
            if key in {"s1", "s2"} and (
                (name == "" and block_name is not None and (
                    geometry_dialect != "ath" or bool(blocks[block_name].items)
                )) or (name != "" and name != block_name)
            )
        ],
    )


def _text(value: Expr | tuple[Expr, Expr, Expr, Expr] | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, tuple):
        return ",".join(item.text() for item in value)
    return value.text() if isinstance(value, Expr) else str(value)


def _sim_type_text(value: str | None) -> str | None:
    return {"infinite-baffle": "1", "freestanding": "2"}.get(value, value)


def _line(
    lines: list[str],
    key: str,
    value: Expr | tuple[Expr, Expr, Expr, Expr] | str | None,
) -> None:
    if value is not None:
        text = _text(value)
        _validate_serialized_key(key)
        _validate_serialized_value(text, key=key)
        lines.append(f"{key} = {text}")


def _block(
    lines: list[str],
    name: str,
    items: list[
        tuple[str, Expr | tuple[Expr, Expr, Expr, Expr] | str | None]
    ],
    rows: list[str] | None = None,
    *,
    emit_empty: bool = False,
) -> None:
    if not emit_empty and not any(value is not None for _, value in items) and not rows:
        return
    if _BLOCK_START.fullmatch(f"{name} = {{") is None:
        raise TextConfigError(f"unsafe config block name {name!r}")
    lines.append(f"{name} = {{")
    for key, value in items:
        _line(lines, key, value)
    for row in rows or []:
        _append_block_entry(lines, row, block=name)
    lines.append("}")


def _serialize_freeform(lines: list[str], config: FreeformConfig) -> None:
    profile_h, profile_v = config.profile_h, config.profile_v
    length = config.length
    throat_radius = profile_h.points[0].r if profile_h.points else None
    lines.extend(
        [
            "; FREEFORM point rows in mm: z r [angleDeg]",
            "; FREEFORM station rows: t shape [exponent|cornerRadiusMm]",
        ]
    )
    _line(lines, "Freeform.Length", length)
    _line(lines, "Freeform.ThroatRadius", throat_radius)
    _line(lines, "Freeform.ThroatAngle", profile_h.throat_angle_deg)
    _line(lines, "Freeform.InflectionPolicy", config.inflection_policy)
    if config.shared_profile is not None:
        _line(lines, "Freeform.Shared", "1" if config.shared_profile else "0")
    if config.shared_profile:
        _line(lines, "Freeform.V.Inactive", "1")

    def handle_text(handle: tuple[float, float] | None) -> str | None:
        return None if handle is None else ",".join(repr(v) for v in handle)

    for axis, profile in (("H", profile_h), ("V", profile_v)):
        _block(
            lines,
            f"Freeform.{axis}",
            [
                ("MouthRadius", profile.points[-1].r if profile.points else None),
                ("ThroatAngle", profile.throat_angle_deg),
                ("MouthAngle", profile.mouth_angle_deg),
                ("ThroatRadius", profile.points[0].r if axis == "V" and config.shared_profile and profile.points[0].r != throat_radius else None),
                ("ThroatJoin", "corner" if profile.points[0].join == "corner" else None),
                ("MouthJoin", "corner" if profile.points[-1].join == "corner" else None),
                ("ThroatHandle", handle_text(profile.points[0].handle_out)),
                ("MouthHandle", handle_text(profile.points[-1].handle_in)),
                ("ThroatPointAngle", profile.points[0].angle_deg),
                ("MouthPointAngle", profile.points[-1].angle_deg),
            ],
        )
        rows = []
        for point in profile.points[1:-1]:
            point_t = point.t.constant_value()
            length_value = length.constant_value()
            assert point_t is not None and length_value is not None
            z_mm = round(point_t * length_value, 12)
            values = [_text(Expr(value=z_mm)), _text(point.r)]
            extended = (point.join == "corner" or point.angle_out_deg is not None
                        or point.handle_in is not None or point.handle_out is not None)
            if point.angle_deg is not None:
                values.append(("a=" if extended else "") + _text(point.angle_deg))
            if point.angle_out_deg is not None:
                values.append("aout=" + _text(point.angle_out_deg))
            if point.join == "corner":
                values.append("corner")
            for name, handle in (("hin", point.handle_in), ("hout", point.handle_out)):
                if handle is not None:
                    values.append(f"{name}={handle_text(handle)}")
            rows.append(" ".join(values))
        _block(lines, f"Freeform.{axis}.Points", [], rows)
    rows = []
    for station in config.cross_sections:
        values = [_text(station.t), station.shape]
        if station.shape == "superellipse" and station.exponent is not None:
            values.append(_text(station.exponent))
        elif station.shape == "rounded_rectangle" and station.corner_radius_mm is not None:
            values.append(_text(station.corner_radius_mm))
        rows.append(" ".join(values))
    _block(lines, "Freeform.CrossSections", [], rows)


def _serialize_enclosure(lines: list[str], config: Any, *, v2: bool = False) -> None:
    if config is None:
        return
    spacing = None
    spaces = [config.space_l, config.space_t, config.space_r, config.space_b]
    if v2:
        spaces[0], spaces[2] = spaces[2], spaces[0]
    if any(value is not None for value in spaces):
        spacing = ",".join(_text(value) for value in spaces)
    _block(
        lines,
        "Mesh.Enclosure",
        [
            ("Depth", config.depth),
            ("EdgeRadius", config.edge_radius),
            ("EdgeType", config.edge_type),
            ("Spacing", spacing),
            ("Dim", ",".join(format(value, ".15g") for value in config.dim_mm) if config.dim_mm is not None else None),
            ("FrontResolution", config.front_resolution),
            ("BackResolution", config.back_resolution),
        ],
    )


def _block_without_machine_solve_keys(name: str, block: ConfigBlock) -> ConfigBlock:
    """Drop obsolete per-machine execution choices from canonical design files."""

    if name != _WG_SOLVE_BLOCK:
        return block

    def portable_entry(entry: str) -> bool:
        assignment = _without_comment(entry)
        if "=" not in assignment:
            return True
        return assignment.split("=", 1)[0].strip() not in _MACHINE_SOLVE_KEYS

    return block.model_copy(
        update={
            "items": {
                key: value
                for key, value in block.items.items()
                if key not in _MACHINE_SOLVE_KEYS
            },
            "entries": [entry for entry in block.entries if portable_entry(entry)],
        }
    )


def _emit_block(lines: list[str], name: str, block: ConfigBlock) -> None:
    """Write one passthrough block, preferring its verbatim imported rows."""

    if _BLOCK_START.fullmatch(f"{name} = {{") is None:
        raise TextConfigError(f"unsafe config block name {name!r}")
    block = _block_without_machine_solve_keys(name, block)
    lines.append(f"{name} = {{")
    if block.entries:
        for entry in block.entries:
            _append_block_entry(lines, entry, block=name)
    else:
        for comment in block.comments:
            if not comment.lstrip().startswith(";"):
                raise TextConfigError(f"unsafe comment in block {name!r}")
            _append_block_entry(lines, comment, block=name)
        for row in block.lines:
            _append_block_entry(lines, row, block=name)
        for key, value in block.items.items():
            _line(lines, key, value)
    lines.append("}")


def _serialize_canonical(
    design: DesignConfig,
    comments: list[str] | None = None,
    cadlink: CadLink | None = None,
    design_uid: str | None = None,
) -> str:
    config = design.root
    lines = [
        "; Parameter config",
        f"; Waveguide Generator design-format: {_DESIGN_FORMAT}",
        f"; {GEOMETRY_STAMP_LABEL} {config.text_import_version or NATIVE_GEOMETRY_VERSION}",
    ]
    if config.ath_axial_sampling_rule == "ath-v2025-06":
        lines.append("; Ath version V2025-06")
    for comment in comments or []:
        if comment not in lines and "Generated:" not in comment and not _GEOMETRY_STAMP.match(comment) and not _DESIGN_UID_STAMP.match(comment):
            if _LINE_BREAK.search(comment) is not None or not comment.lstrip().startswith(";"):
                raise TextConfigError("unsafe preserved config comment")
            lines.append(comment)
    if cadlink is not None:
        lines.extend(cadlink.block_lines())
    from .native import NATIVE_FORMULAS

    if config.formula in NATIVE_FORMULAS:
        # JSON retains all native literal controls at full precision, including
        # independent cubic pairs. Escape semicolons for the CFG comment lexer.
        payload = config.model_dump(mode="json")
        for name in ("Report", "WG.Solve"):
            if name in payload["extra_blocks"]:
                block = ConfigBlock.model_validate(payload["extra_blocks"].pop(name))
                _emit_block(lines, name, block)
        encoded = json.dumps(payload, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        _block(lines, "WG.NativeDesign", [("Payload", encoded.replace(";", "\\u003b"))])
        return _with_design_uid_stamp("\n".join(lines) + "\n", design_uid)
    controls: dict[str, Any] = {}
    if isinstance(config, OSSEConfig) and config.text_import_version is None:
        # CFG spells expressions as raw text. Keep explicit native semantics
        # alongside it when the last feature has returned to plain OSSE.
        dialects = {name: "ath" for name in OSSE_BODY_KEYS
                    if isinstance(expression := getattr(config, name), Expr)
                    and expression.model_dump().get("dialect") == "ath"}
        if dialects:
            controls["osse_expression_dialects"] = dialects
    if config.mesh.surface_deviation_mm is not None:
        controls["surface_deviation_mm"] = config.mesh.surface_deviation_mm
    if config.cross_section.exponent != 2 or config.cross_section.aspect_ratio != 1:
        controls["cross_section"] = config.cross_section.model_dump()
    if config.enclosure is not None and config.enclosure.depth_margin_mm is not None:
        controls["depth_margin_mm"] = config.enclosure.depth_margin_mm
    if config.assembly is not None:
        # The integrated Sources and baffle assembly is WG-only; ATH ignores it.
        controls["assembly"] = config.assembly.model_dump(mode="json")
    if isinstance(config, ICWConfig):
        advanced = {key: value for key, value in config.model_dump(mode="json").items() if key in ICW_ADVANCED_KEYS}
        if advanced:
            # WG.Geometry is a WG-only block that ATH ignores, so it is legal under any WG stamp.
            controls["icw"] = advanced
    if controls:
        encoded = json.dumps(controls, ensure_ascii=True, allow_nan=False, separators=(",", ":")).replace(";", "\\u003b")
        _block(lines, "WG.Geometry", [("Payload", encoded)])
    # The design's name leads the file.
    #
    # ``Report`` is ATH's block and stays passthrough, but WG writes its
    # ``Title`` from the design name, and a name buried under two hundred lines
    # of geometry is a name nobody reads. It is emitted here rather than with
    # the other extra blocks at the end; the trailing loop skips it.
    report = config.extra_blocks.get(_REPORT_BLOCK)
    if report is not None:
        _emit_block(lines, _REPORT_BLOCK, report)
    _line(lines, "Scale", config.scale)
    if config.ath_axial_scale is not None:
        _line(lines, "Scale.Z", str(config.ath_axial_scale))
    if isinstance(config, ROSSEConfig):
        _line(lines, "Rot", config.rotation)
    _line(lines, "_athAxialSamplingRule", config.ath_axial_sampling_rule)
    if isinstance(config, ROSSEConfig) and config.ath_rosse_trunc_mm is not None:
        _line(lines, '_athRosseTrunc', '1')
    if config.ath_nac_present is not None:
        _line(lines, "_athNacPresent", "1" if config.ath_nac_present else "0")
    if config.ath_nac is not None:
        _line(lines, "NAC", str(config.ath_nac))

    if isinstance(config, FreeformConfig):
        _serialize_freeform(lines, config)
    elif isinstance(config, ROSSEConfig):
        _block(
            lines,
            "R-OSSE",
            [(key, getattr(config, key)) for key in ("R", "a", "a0", "b", "k", "m", "q", "r", "r0", "tmax", "s1", "s2")]
            + ([('trunc', str(config.ath_rosse_trunc_mm))] if config.ath_rosse_trunc_mm is not None else []),
            emit_empty=True,
        )
    elif isinstance(config, ICWConfig):
        _block(
            lines,
            "ICW",
            [
                (key, getattr(config, key))
                for key in (
                    "r0",
                    "a",
                    "a0",
                    "k",
                    "q",
                    "L",
                    "R",
                    "coverage_angle",
                    "hold_start",
                    "hold_end",
                    "n_coeff",
                    "termination",
                    "theta1_deg",
                    "depth",
                    "curl",
                )
            ],
            emit_empty=True,
        )
    elif isinstance(config, OSSEConfig):
        # Keep old files byte-identical when stretch is absent. For stretch,
        # ATH reads coefficients and formula scalars from the OSSE block.
        stretch_items = []
        if config.s1 is not None or config.s2 is not None:
            stretch_items = [(key, getattr(config, path)) for key, path in (
                ("L", "L"), ("a", "a"), ("a0", "a0"), ("r0", "r0"),
                ("k", "k"), ("s", "s"), ("n", "n"), ("q", "q"), ("h", "h"),
                ("Rot", "rotation"), ("s1", "s1"), ("s2", "s2"),
            )]
        _block(lines, "OSSE", stretch_items, emit_empty=True)
        _line(lines, "Throat.Profile", config.throat_profile)
        _line(lines, "Throat.Ext.Angle", config.throat_ext_angle)
        _line(lines, "Throat.Ext.Length", config.throat_ext_length)
        _line(lines, "Slot.Length", config.slot_length)
        _line(lines, "Coverage.Angle", config.a)
        _line(lines, "Length", config.L)
        _line(lines, "Term.n", config.n)
        _line(lines, "Term.q", config.q)
        _line(lines, "Term.s", config.s)
        _line(lines, "Throat.Angle", config.a0)
        if config.r0 is not None:
            if config.r0.raw is not None:
                _line(lines, "Throat.Diameter", f"2*({config.r0.raw})")
            elif config.r0.value is not None:
                _line(lines, "Throat.Diameter", Expr(value=config.r0.value * 2))
        if config.throat_profile is None:
            _line(lines, "Throat.Profile", Expr(value=1))
        _line(lines, "OS.k", config.k)
        _line(lines, "OS.h", config.h)
        _line(lines, "Rot", config.rotation)
        guide = config.guiding_curve
        for key, value in (
            ("GCurve.Type", guide.curve_type),
            ("GCurve.Dist", guide.distance),
            ("GCurve.Width", guide.width),
            ("GCurve.AspectRatio", guide.aspect_ratio),
            ("GCurve.SE.n", guide.superellipse_n),
            ("GCurve.SF", guide.superformula),
            ("GCurve.SF.a", guide.sf_a),
            ("GCurve.SF.b", guide.sf_b),
            ("GCurve.SF.m1", guide.sf_m1),
            ("GCurve.SF.m2", guide.sf_m2),
            ("GCurve.SF.n1", guide.sf_n1),
            ("GCurve.SF.n2", guide.sf_n2),
            ("GCurve.SF.n3", guide.sf_n3),
            ("GCurve.Rot", guide.rotation),
        ):
            _line(lines, key, value)
        profile = config.throat_profile
        # An expression profile (value None, raw set) may resolve to the legacy arc, so keep its keys.
        if profile is not None and (profile.value == 3 or (profile.value is None and profile.raw is not None)):
            _line(lines, "CircArc.Radius", config.circ_arc_radius)
            _line(lines, "CircArc.TermAngle", config.circ_arc_term_angle)

    if not isinstance(config, OSSEConfig):
        _line(lines, "Throat.Ext.Angle", config.throat_ext_angle)
        _line(lines, "Throat.Ext.Length", config.throat_ext_length)
        _line(lines, "Slot.Length", config.slot_length)
    _line(lines, "Coverage.Mode", config.coverage_mode)
    _line(lines, "Length.Mode", config.length_mode)

    morph = config.morph
    for key, value in (
        ("Morph.CornerRadius", morph.corner_radius),
        ("Morph.FixedPart", morph.fixed_part),
        ("Morph.Rate", morph.rate),
        ("Morph.TargetShape", morph.target_shape),
        ("Morph.Exponent", morph.target_exponent),
        ("Morph.TargetWidth", morph.target_width),
        ("Morph.TargetHeight", morph.target_height),
        ("Morph.AllowShrinkage", morph.allow_shrinkage),
    ):
        _line(lines, key, value)
    _serialize_enclosure(lines, config.enclosure, v2=uses_current_ath_import(config.text_import_version))

    mesh = config.mesh
    if mesh.ath_throat_ext_segments is not None:
        _line(lines, "Mesh.ThroatExtSegments", str(mesh.ath_throat_ext_segments))
    if mesh.ath_roundover is not None:
        _block(lines, "Mesh.Roundover", [("Radius", str(mesh.ath_roundover.radius)), ("Segments", str(mesh.ath_roundover.segments))])
    for key, value in (("Mesh.RearShape", mesh.ath_rear_shape),
                       ("Mesh.RearShape.FrontOffset", mesh.ath_rear_front_offset),
                       ("Mesh.RearShape.Step", mesh.ath_rear_step)):
        if value is not None:
            _line(lines, key, str(value))
    for key, value in (
        ("Mesh.AngularSegments", mesh.angular_segments),
        ("Mesh.CornerSegments", mesh.corner_segments),
        ("Mesh.ThroatSegments", mesh.throat_segments),
        ("Mesh.LengthSegments", mesh.length_segments),
        ("Mesh.ThroatResolution", mesh.throat_resolution),
        ("Mesh.MouthResolution", mesh.mouth_resolution),
        ("Mesh.ThroatSliceDensity", mesh.throat_slice_density),
        ("Mesh.SamplingMode", mesh.sampling_mode),
        ("Mesh.ZMapPoints", mesh.z_map_points),
        ("Mesh.VerticalOffset", mesh.vertical_offset),
        ("Mesh.Quadrants", mesh.quadrants),
        ("Mesh.WallThickness", mesh.wall_thickness),
        ("Mesh.RearResolution", mesh.rear_resolution),
        ("Mesh.ApertureResolutionScale", mesh.aperture_resolution_scale),
        ("Mesh.MaxTriangles", mesh.max_triangles),
        ("Mesh.AllowLargeMesh", mesh.allow_large_mesh),
        ("Mesh.MaxEdge", mesh.max_edge),
        ("Output.STL", config.output.stl),
        ("Output.MSH", config.output.msh),
        ("Source.Shape", config.source.shape),
        ("Source.Radius", config.source.radius),
        ("Source.Curv", config.source.curvature),
        ("Source.Velocity", config.source.velocity),
        ("Source.Contours", config.source.contours),
        ("Source.VelocityConvention", config.source.velocity_convention),
        ("Simulation.F1", config.simulation.f1),
        ("Simulation.F2", config.simulation.f2),
        ("Simulation.NumFrequencies", config.simulation.num_frequencies),
        ("Simulation.SimType", _sim_type_text(config.simulation.sim_type)),
    ):
        _line(lines, key, value)

    for key, value in config.extra_keys.items():
        _line(lines, key, value)
    for name, block in config.extra_blocks.items():
        if name == _REPORT_BLOCK:
            continue
        _emit_block(lines, name, block)
    return _with_design_uid_stamp("\n".join(lines) + "\n", design_uid)


def _with_design_uid_stamp(text: str, uid: str | None) -> str:
    """Remove every whole-line/inline stamp, then emit one canonical header."""

    lines = []
    for line in text.splitlines(keepends=True):
        prefix, separator, comment = line.partition(";")
        if separator and _DESIGN_UID_STAMP.fullmatch(";" + comment.strip()):
            if prefix.strip():
                newline = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
                lines.append(prefix + newline)
        else:
            lines.append(line)
    if uid is not None:
        index = 0
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped and not stripped.startswith(";"):
                break
            if _GEOMETRY_STAMP.match(stripped) or _DESIGN_FORMAT_STAMP.search(stripped):
                index = i + 1
        newline = "\r\n" if "\r\n" in text else "\n"
        if index and not lines[index - 1].endswith(("\n", "\r")):
            lines[index - 1] += newline
        lines.insert(index, f"; Waveguide Generator design-id: {uid}{newline}")
    return "".join(lines)


def serialize(
    design: ParsedDesign | DesignConfig, *, cadlink: CadLink | None = None,
    design_uid: str | None = None,
) -> str:
    """Serialize in stable v1 order, preserving pristine source except id stamps."""

    design_uid = validate_design_uid(design_uid)
    if isinstance(design, ParsedDesign):
        uid = design_uid or design.design_uid
        if (
            design.source_text is not None
            and not any(
                item.name == "004_freeform_solved_tangent_contract"
                for item in design.migrations
            )
            and not (uid and design.source_text.lstrip("\ufeff \t\r\n").startswith("{"))
            and (cadlink is None or cadlink == design.cadlink)
            and _semantic_fingerprint(design.design) == design._initial_fingerprint
        ):
            return _with_design_uid_stamp(design.source_text, uid)
        return _serialize_canonical(
            design.design,
            design.comments,
            design.cadlink if cadlink is None else cadlink,
            uid,
        )
    if isinstance(design, DesignConfig):
        return _serialize_canonical(design, cadlink=cadlink, design_uid=design_uid)
    raise TypeError("serialize expects ParsedDesign or DesignConfig")


__all__ = [
    "IgnoredSetting",
    "ParsedDesign",
    "TextConfigError",
    "parse",
    "serialize",
]

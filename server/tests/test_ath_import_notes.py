"""New ATH imports name every setting WG drops, or reads differently from ATH."""

from __future__ import annotations

import asyncio
import io

import pytest
from pydantic import ValidationError

from hornlab_mesher.config_builder import resolve_geometry

from server.design.text_import import GEOMETRY_STAMP_LABEL
from server.design.textcfg import TextConfigError, parse
from server.design_io.api import open_design
from server.jobs.models import SolveRequest
from server.mesh.builder import _solver_mesher_config
from server.preview.translate import design_to_mesher_config

MESH = "Mesh.AngularSegments = 32\nMesh.LengthSegments = 20\n"
OSSE = "OSSE = {\n L = 120\n r0 = 12.7\n a0 = 10\n a = 45\n s = 0.7\n k = 1\n n = 4\n q = 0.995\n}\n" + MESH
R_OSSE = ("R-OSSE = {\n R = 140\n r0 = 18\n a0 = 5\n a = 50\n k = 1\n r = 0.4\n b = 0.2\n m = 0.85\n q = 3.4\n"
          " tmax = 0.9+0.05*sin(p)\n}\n") + MESH
SWEEP = "ABEC.f1 = 100\nABEC.f2 = 20000\nABEC.NumFrequencies = 40\n"
RECTANGLE = "Morph.TargetShape = 1\nMorph.TargetWidth = 400\nMorph.TargetHeight = 300\n"
SUPERFORMULA = "GCurve.Type = 2\nGCurve.Width = 200\n"
BOX = "Mesh.Enclosure = {\n Depth = 200\n Spacing = 25,25,25,25\n FrontResolution = 20\n BackResolution = 30\n%s}\n"


def polar(name: str, items: str) -> str:
    return f"ABEC.Polars:{name} = {{\n NormAngle = 0\n{items}}}\n"


H = polar("H", " MapAngleRange = 0,90,19\n Distance = 2\n")


def notes(text: str) -> dict[str, str]:
    ignored = parse(text).ignored_settings
    assert len({item.key for item in ignored}) == len(ignored), "a setting is named twice"
    return {item.key: item.note for item in ignored}


def test_a_file_wg_follows_completely_gets_no_notes() -> None:
    assert notes(OSSE + SWEEP + "ABEC.Abscissa = 1\nABEC.SimProfile = -1\n" + H) == {}


@pytest.mark.parametrize(("text", "expected"), [
    ("Output.STL = 1\n", {"Output.STL": "own file"}),
    ("Output.STL = 0\n", {}),
    ("Report = {\n Title = x\n}\n", {"Report": "own file"}),
    ("Mesh.Algorithm = 5\n", {"Mesh.Algorithm": "own file"}),
    ("LE.Voltage = 2\n", {"LE.Voltage": "driver model"}),
    ("ABEC.Abscissa = 2\n", {"ABEC.Abscissa": "logarithmically"}),
    ("ABEC.SimProfile = 0\n", {"ABEC.SimProfile": "round horn"}),
    ("ABEC.MeshFrequency = 1000\n", {"ABEC.MeshFrequency": "in mm only"}),
    ("Length = 100\n", {"Length": "OSSE block's L"}),
    ("_Output.STL = 1\n", {}),
    (H + polar("V", " MapAngleRange = 0,180,37\n Distance = 2.0\n"), {"ABEC.Polars:V": "own MapAngleRange."}),
    (H + polar("V", " MapAngleRange = 0,90,19\n Distance = 2\n Inclination = 270\n"),
     {"ABEC.Polars:V.Inclination": "opposite half"}),
    (H + polar("A", " MapAngleRange = 0,90,19\n Distance = 2\n Inclination = 35\n")
     + polar("B", " MapAngleRange = 0,90,19\n Distance = 2\n Inclination = 60\n"),
     {"ABEC.Polars:A.Inclination": "60 degrees from ABEC.Polars:B"}),
    (polar("H", " MapAngleRange = 0,90\n Distance = 2\n"), {"ABEC.Polars:H.MapAngleRange": "a larger end"}),
    ("Slot.Length = -7\n", {"Slot.Length": "WG leaves it out"}),
    ("Throat.Ext.Length = 5+5\n", {"Throat.Ext.Length": "whole formula"}),
    ("GCurve.Type = 1\n", {"GCurve.Width": "ATH stops with an error"}),
    (SUPERFORMULA, {"GCurve.SF": "default curve"}),
    (SUPERFORMULA + "GCurve.SF = 1,1,4,4,4,4,9\n", {"GCurve.SF": "first six"}),
    (SUPERFORMULA + "GCurve.SF = 1,1,4,4,4,4\n", {}),
    ("ABEC.SimType = 2\nMesh.WallThickness = 0\n", {"Mesh.WallThickness": "0.1 mm wall"}),
    ("ABEC.SimType = 1\nMesh.WallThickness = 0\n", {}),
    ("Mesh.VerticalOffset = 20\n", {"Mesh.VerticalOffset": "at 0"}),
    ("Mesh.ZMapPoints = 0.4,0.2,0.7,0.6\n", {"Mesh.ZMapPoints": "wall is the same"}),
    (BOX % " EdgeRadius = 300\n", {"Mesh.Enclosure.EdgeRadius": "limits it"}),
    (BOX % " EdgeRadius = 5\n", {}),
    ("Morph = {\n TargetShape = 1\n}\n", {"Morph": "Morph.<name>"}),
    ("Morph = {\n TargetShape = 3\n}\n", {"Morph": "is not used"}),
    # Unused, so it says nothing about the horn's symmetry either.
    ("GCurve = {\n Type = 1\n Width = 200\n AspectRatio = 0.5+0.1*sin(p)\n Rot = 20\n}\n", {"GCurve": "is not used"}),
    ("GCURVE = {\n Type = 1\n Width = 200\n}\n", {"GCURVE": "GCurve.<name>"}),
])
def test_each_setting_is_named_with_what_wg_does(text: str, expected: dict[str, str]) -> None:
    found = notes(OSSE + SWEEP + text)
    assert found.keys() == expected.keys()
    for key, words in expected.items():
        assert words in found[key]


@pytest.mark.parametrize(("sweep", "expected"), [
    ("", {"ABEC.f1": "(ABEC.f1, f2). WG solves 50 to 16,000 Hz (20,000 Hz from the command line) "
                    "at 32 points; ATH would use 800 to 12,000 Hz at 20."}),
    (SWEEP.replace("ABEC.f1 = 100\n", ""), {"ABEC.f1": "WG starts at 50 Hz; ATH would use 800 Hz."}),
    (SWEEP.replace("ABEC.NumFrequencies = 40\n", ""), {"ABEC.NumFrequencies": "WG solves 32 points; ATH would use 20."}),
    (SWEEP.replace("ABEC.f2 = 20000\n", ""), {"ABEC.f2": "is left out. WG ends at 16,000 Hz (20,000 Hz "
                                                         "from the command line); ATH would use 12,000 Hz."}),
])
def test_the_frequency_range_wg_solves_instead_is_named(sweep: str, expected: dict[str, str]) -> None:
    found = notes(OSSE + sweep)
    assert found.keys() == expected.keys()
    for key, words in expected.items():
        assert words in found[key]


@pytest.mark.parametrize(("sweep", "key", "words"), [
    (SWEEP.replace("40", "17.5"), "ABEC.NumFrequencies", "whole number from 1 to 401"),
    (SWEEP.replace("40", "1000"), "ABEC.NumFrequencies", "whole number from 1 to 401"),
    (SWEEP.replace("ABEC.f1 = 100", "ABEC.f1 = low"), "ABEC.f1", "Enter a number before you solve"),
    (SWEEP.replace("= 100", "= 30000"), "ABEC.f2", "cannot use this frequency range"),
    ("ABEC.f2 = 20\nABEC.NumFrequencies = 40\n", "ABEC.f2", "cannot use this frequency range"),
])
def test_a_sweep_wg_refuses_is_named_and_is_refused(sweep: str, key: str, words: str) -> None:
    text = OSSE + sweep
    assert words in notes(text)[key]
    design = asyncio.run(open_design(text))["design"]
    with pytest.raises(ValidationError):
        SolveRequest.model_validate({"design": design, "options": {}})


def built(text: str) -> tuple[float, float]:
    mouth = resolve_geometry(_solver_mesher_config(parse(text).design)).geometry.inner_points[:, -1, :2]
    return tuple(abs(mouth).max(axis=0))


@pytest.mark.parametrize("enclosure", [
    BOX.replace(" Depth = 200\n", "") % "", BOX.replace("200", "0") % "", "Mesh.Enclosure = {\n}\n",
    "Mesh.Enclosure = {\n _Depth = 200\n}\n", "Mesh.Enclosure.Spacing = 25,25,25,25\n",
    "Mesh.Enclosure = {\n Dim = 200,200,200,200\n}\n", "Mesh.Enclosure = {\n Depth =\n}\n",
])
@pytest.mark.parametrize("simtype", ["", "ABEC.SimType = 2\n"])
def test_an_enclosure_without_a_depth_is_named_and_is_refused(simtype: str, enclosure: str) -> None:
    text = OSSE + SWEEP + simtype + enclosure
    assert notes(text).keys() == {"Mesh.Enclosure.Depth"}
    with pytest.raises(Exception, match="depth"):
        built(text)
    built(OSSE + SWEEP + BOX % "")


GUIDE = "%s = {\n Type = 1\n Width = 200\n AspectRatio = 0.5\n}\n"


@pytest.mark.parametrize("name", ["GCurve", "GCURVE"])
def test_a_guiding_curve_block_note_says_whether_wg_uses_it(name: str) -> None:
    stretched = OSSE.replace(" q = 0.995\n", " q = 0.995\n s1 = 0.5\n s2 = 0.05\n") + SWEEP
    for text, used in ((OSSE + SWEEP, False), (stretched, True)):
        assert (built(text + GUIDE % name) != built(text)) is used
        assert notes(text + GUIDE % name)[name].startswith("WG uses" if used else f"The {name}")


@pytest.mark.parametrize(("rear", "named"), [("", True), ("Mesh.RearShape = 1\n", True), ("Mesh.RearShape = 3\n", False)])
def test_a_zero_wall_is_named_where_wg_builds_an_open_horn(rear: str, named: bool) -> None:
    text = OSSE + SWEEP + "ABEC.SimType = 2\nMesh.WallThickness = 0\n" + rear
    assert ("Mesh.WallThickness" in notes(text)) is named


def test_the_command_line_names_settings_that_share_a_note() -> None:
    from server.cli.render import render_human

    ignored = [{"key": key, "value": "1", "note": note} for key, note in
               notes(OSSE + SWEEP + "Output.STL = 1\nOutput.MSH = 1\nSlot.Length = -7\n").items()]
    out = io.StringIO()
    render_human({"file": "a.cfg", "settingsSource": "file", "ignoredSettings": ignored,
                  "engine": {"requested": "auto"}}, out)
    assert "Output.STL: ATH's own" in out.getvalue() and "Output.MSH: ATH's own" in out.getvalue()
    assert "Slot.Length: ATH applies" not in out.getvalue()


def test_values_ath_reads_only_in_part_are_named() -> None:
    found = notes(OSSE + SWEEP + RECTANGLE.replace("400", "400+40").replace("300", "300*1")
                  + "Morph.FixedPart = 0.4*sin(p)^2\nMorph.AllowShrinkage = 2\n")
    # 300*1 reads the same either way.
    assert found.keys() == {"Morph.TargetWidth", "Morph.FixedPart", "Morph.AllowShrinkage"}
    assert "value at p = 0" in found["Morph.FixedPart"]
    assert "value at p = 0" in notes(R_OSSE + SWEEP)["R-OSSE.tmax"]


# ATH V2026-09a exports, corner radius 35: ATH has fewer profiles than WG exactly here.
@pytest.mark.parametrize(("segments", "corner", "differs"), [
    (16, None, True), (16, 4, True), (24, None, True), (24, 4, False), (32, None, False), (32, 7, False),
    (32, 8, True), (40, 8, False), (40, 12, True), (64, 12, False), (64, 16, True),
])
def test_added_corner_profiles_are_named(segments: int, corner: int | None, differs: bool) -> None:
    text = OSSE.replace("AngularSegments = 32", f"AngularSegments = {segments}") + SWEEP + RECTANGLE
    text += "Morph.CornerRadius = 35\n" + (f"Mesh.CornerSegments = {corner}\n" if corner else "")
    assert ("Mesh.CornerSegments" in notes(text)) is differs


@pytest.mark.parametrize(("angle", "extra", "differs"), [
    ("45+5*sin(p)", "", True), ("45+5*sin(p)^2", "", False), ("45+5*sin(p)", "Mesh.Quadrants = 1234\n", False),
    ("45+5*sin(p)^2", "Mesh.AngularSegments = 48\n", False),
    ("45", "GCurve.Type = 1\nGCurve.Width = 200\nGCurve.AspectRatio = 0.5\nGCurve.Rot = 20\n", True),
])
def test_a_lopsided_horn_without_quadrants_is_named(angle: str, extra: str, differs: bool) -> None:
    for r0 in ("12.7", "18.005"):  # the second puts points on a rounding edge
        text = OSSE.replace("a = 45", f"a = {angle}").replace("r0 = 12.7", f"r0 = {r0}")
        assert ("Mesh.Quadrants" in notes(text + SWEEP + extra)) is differs


def test_new_imports_get_aths_sharp_enclosure_edge_and_saved_ones_keep_theirs() -> None:
    text = OSSE + SWEEP + BOX % ""
    fresh = parse(text)
    assert fresh.ignored_settings == []
    assert float(design_to_mesher_config(fresh.design)["enclosure"]["edge"]) == 0
    assert float(design_to_mesher_config(parse(OSSE + SWEEP + BOX % " EdgeRadius = 7\n").design)["enclosure"]["edge"]) == 7
    saved = parse(f"; {GEOMETRY_STAMP_LABEL} ath-2026-09a-v3\n{text}")
    assert design_to_mesher_config(saved.design)["enclosure"].get("edge", 18) == 18


@pytest.mark.parametrize("version", ["ath-2026-09a-v3", "ath-2026-09a-v4", "native-v1"])
def test_saved_designs_get_no_notes(version: str) -> None:
    text = f"; {GEOMETRY_STAMP_LABEL} {version}\n{OSSE}Output.STL = 1\nSlot.Length = -7\nMesh.VerticalOffset = 20\n"
    assert parse(text).ignored_settings == []


def test_an_unknown_morph_shape_is_refused_only_for_new_imports() -> None:
    text = OSSE + SWEEP + RECTANGLE.replace("TargetShape = 1", "TargetShape = 3")
    with pytest.raises(TextConfigError, match="Morph.TargetShape.* = 3 is not supported"):
        parse(text)
    parse(f"; {GEOMETRY_STAMP_LABEL} ath-2026-09a-v3\n{text}")

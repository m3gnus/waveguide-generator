"""ATH text import refuses what ATH applies and WG cannot build.

Fixtures in ``fixtures/ath_integrity`` are the configs run through ATH
(V2025-12, key rows repeated on V2026-09a) in the model-integrity triage.
Mouth radii quoted below are ATH's own ``profiles`` output for those configs.
"""
from __future__ import annotations

from server.design.text_import import TEXT_IMPORT_VERSION, ath_import_failure
from server.design.schema import DesignConfig

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException
from hornlab_mesher import config_parser as mesher_parser

from server.design.textcfg import (
    TextConfigError, _GEOMETRY_STAMP, _MWG_SNIFF, _formula, _lex, parse, serialize,
)
from server.design_io.api import open_design
from server.preview.translate import design_to_mesher_config
from server.tests._ath_contract import saved_v1, stated_notes

FIXTURES = Path(__file__).parent / "fixtures" / "ath_integrity"
PROFILE_MERGE_SUPPORTED = callable(getattr(mesher_parser, "ath_profile_members", None))

BASE = """OSSE = {
 L = 120
 r0 = 12.7
 a0 = 7
 k = 1.5
 a = 45
 s = 0.7
 n = 4
 q = 0.995
}
ABEC.SimType = 2
"""


def fixture(name: str) -> str:
    return (FIXTURES / f"{name}.cfg").read_text()


def mouth_radius(text: str) -> float:
    from hornlab_mesher.profile_formulas import calculate_osse

    profile = design_to_mesher_config(parse(text).design)["profile"]
    return calculate_osse(float(profile["L"]), 0.0, profile)[1]


def geometry_bytes(design: DesignConfig) -> tuple[bytes, bytes | None]:
    from hornlab_mesher.config_builder import build_geometry_params
    from hornlab_mesher.profile_sampling import build_point_grid_arrays

    params = build_geometry_params(design_to_mesher_config(design))[0]
    grid = build_point_grid_arrays(params)
    outer = grid["outer_grid"]
    return grid["inner_grid"].tobytes(), None if outer is None else outer.tobytes()


def assert_repeated_profile_refused(text: str) -> None:
    with pytest.raises(TextConfigError, match="appears more than once") as caught:
        parse(text)
    assert "Combine the copies into one block" in str(caught.value)
    with pytest.raises(HTTPException) as opened:
        asyncio.run(open_design(text))
    assert opened.value.status_code == 422
    assert opened.value.detail == {
        "type": "parse_error",
        "message": f"{caught.value}. Correct the named value or line in the ATH text, then import it again.",
    }


UNSUPPORTED = {
    "Horn.Part:1": BASE + "Horn.Part:1 = {\n L = 50\n}\n",
    "Throat.Ext.Ctrl": BASE + "Throat.Ext.Ctrl = 1\n",
    "Rollback": BASE + "Rollback.StartAt = 0.8\nRollback.Angle = 180\n",
    "Mesh.RearShape": BASE + "Mesh.RearShape = 2\n",
    "LFSource.Below": BASE + "LFSource.Below = {\n Spacing = 20\n Radius = 10\n}\n",
    "Source.Velocity.1": BASE + "Source.Velocity.1 = 1\n",
    "Source.Array": BASE + "Source = {\n Shape = 1\n Array = 3\n}\n",
    "BEE": BASE + "BEE = {\n x = 1\n}\n",
    "Mesh.Roundover": BASE + "Mesh = {\n Roundover = 10\n}\n",
    "Mesh.Enclosure.Plan": BASE + "Mesh.Enclosure = {\n Depth = 200\n Plan = bigbox\n}\n",
    "Throat.Profile": BASE.replace(" q = 0.995\n", " q = 0.995\n Throat.Profile = 2\n"),
}


@pytest.mark.parametrize("key", sorted(UNSUPPORTED))
def test_unsupported_ath_items_are_refused_by_name_without_stretch(key: str) -> None:
    reason = "Throat.Ext.Ctrl.*needs six finite coordinates" if key == "Throat.Ext.Ctrl" else "unsupported item"
    with pytest.raises(TextConfigError, match=reason) as caught:
        parse(UNSUPPORTED[key])
    assert key.split(":")[0] in str(caught.value)


def test_the_scale_z_fixture_opens_with_the_axial_override() -> None:
    opened = asyncio.run(open_design(fixture("scalez")))
    design = DesignConfig.model_validate(opened["design"])
    assert design.root.text_import_version == TEXT_IMPORT_VERSION
    assert design.root.ath_axial_scale == 0.5


def test_parked_items_do_not_refuse() -> None:
    assert parse(BASE + "_Scale.Z = 0.5\n_BEE = {\n x = 1\n}\n").dialect == "ath"


@pytest.mark.parametrize(
    "extra",
    [
        "Morph.TargetShape = 1\nMorph.Width = 300\n",
        "ABEC.SimProfile = 1\n",
        "Mesh.SubdomainSlices = 5\nMesh.InterfaceOffset = 5\n",
        "Gmsh.Algorithm = 5\nMeshCmd = x\n",
    ],
)
def test_harmless_and_ignored_ath_keys_still_import(extra: str) -> None:
    assert parse(BASE + extra).dialect == "ath"


def test_native_wg_files_keep_their_passthrough_semantics() -> None:
    text = "; Parameter config\n" + BASE + "Scale.Z = 0.5\n"
    parsed = parse(text)
    assert parsed.dialect == "mwg"
    assert parsed.extra_keys["Scale.Z"] == "0.5"
    assert "Scale.Z = 0.5" in serialize(parsed)


def test_typo_fixture_is_refused_by_name_with_the_near_miss() -> None:
    with pytest.raises(TextConfigError, match=r"Coverage\.Angel \(did you mean Coverage\.Angle\?\)"):
        parse(fixture("typo"))


def test_a_repeated_profile_imports_like_aths_merged_config() -> None:
    if not PROFILE_MERGE_SUPPORTED:
        assert_repeated_profile_refused(fixture("repeated"))
        return
    expected = parse(fixture("merged")).design
    parsed = parse(fixture("repeated"))
    assert parsed.design == expected
    opened = asyncio.run(open_design(fixture("repeated")))
    assert DesignConfig.model_validate(opened["design"]) == expected
    assert parse(serialize(parsed)).design == expected
    assert geometry_bytes(parse(serialize(parsed.design)).design) == geometry_bytes(expected)
    # The merged spelling ATH writes to config.txt has ATH's mouth radius.
    assert mouth_radius(fixture("repeated")) == pytest.approx(83.743, abs=1e-3)
    assert mouth_radius(fixture("merged")) == pytest.approx(83.743, abs=1e-3)


def test_a_parked_repeat_is_not_a_repeat() -> None:
    assert parse(BASE + "_OSSE = {\n L = 1\n}\n_OSSE = {\n L = 2\n}\n").dialect == "ath"


@pytest.mark.parametrize(("name", "key"), [("r_arcterm", "arcterm"), ("r_trunc", "trunc")])
def test_r_osse_arcterm_and_trunc_are_refused(name: str, key: str) -> None:
    for text in (fixture(name), fixture(name).replace("s1 = 0.5", "s1 = 0").replace("s2 = 0.05", "s2 = 0")):
        with pytest.raises(TextConfigError) as caught:
            parse(text)
        assert f"R-OSSE.{key}" in str(caught.value)


def test_r_osse_rot_stays_ignored_with_an_accurate_note() -> None:
    parsed = parse(fixture("r_rot"))
    assert parsed.design == parse(fixture("r_base")).design
    item, *others = stated_notes(parsed)
    assert {other.key for other in others} == {"Mesh.ZMapPoints", "GridExport:s1"}
    assert item.key == "R-OSSE.Rot"
    assert "has no effect" in item.note
    assert "does not change the imported geometry" not in item.note


def test_an_omitted_term_s_defaults_to_aths_0_5() -> None:
    omitted = parse(fixture("second"))
    assert omitted.design.root.s.constant_value() == 0.5
    explicit = fixture("second").replace(" a = 30\n", " a = 30\n s = 0.5\n")
    assert mouth_radius(fixture("second")) == mouth_radius(explicit)
    # ATH: device width 144.74 mm, i.e. a mouth radius of 72.37 mm.
    assert mouth_radius(fixture("second")) == pytest.approx(72.369, abs=1e-3)
    assert mouth_radius(fixture("second").replace(" a = 30\n", " a = 30\n s = 0.7\n")) > 82.0


@pytest.mark.parametrize(
    "extra",
    [
        "Source.Contours = {\n dome 1 2\n}\n",
        "Source.Contours = dome\n",
        "Source = {\n Shape = 1\n Contours = dome\n}\n",
    ],
)
def test_source_contours_are_refused_by_name_without_stretch(extra: str) -> None:
    with pytest.raises(TextConfigError, match="Source.Contours"):
        parse(BASE + extra)


def test_a_top_level_trunc_is_ignored_as_ath_ignores_it() -> None:
    # ATH ignores a top-level trunc; only the R-OSSE block member applies.
    assert parse(BASE + "trunc = 41\n").dialect == "ath"
    with pytest.raises(TextConfigError, match=r"R-OSSE\.trunc"):
        parse(fixture("r_trunc"))


def test_native_files_keep_repeated_passthrough_blocks_byte_for_byte() -> None:
    report = "Report = {\n Title = a\n}\n"
    text = "; Parameter config\n" + BASE + report + report.replace("= a", "= b")
    parsed = parse(text)
    assert parsed.dialect == "mwg"
    assert serialize(parsed) == serialize(parse(serialize(parsed)))
    assert parse(BASE + report + report).dialect == "ath"


def test_a_wg_stamped_file_keeps_native_passthrough_for_unsupported_keys() -> None:
    # A file WG wrote (geometry stamp, native header) is never refused on reopen.
    native = parse("; Parameter config\n" + BASE + "Scale.Z = 0.5\n")
    assert parse(serialize(native)).extra_keys["Scale.Z"] == "0.5"
    imported = parse(BASE + "Gmsh.Algorithm = 5\n")
    saved = serialize(imported)
    assert parse(saved).extra_keys["Gmsh.Algorithm"] == "5"
    # A stamped file keeps even a key an unstamped ATH file would be refused for.
    stamped = "; Waveguide Generator geometry-interpretation: native-v1\n" + BASE + "Coverage.Angel = 60\n"
    assert parse(stamped).extra_keys["Coverage.Angel"] == "60"
    stamped = "; Waveguide Generator geometry-interpretation: native-v1\n" + BASE + "Scale.Z = 0.5\n"
    assert parse(stamped).extra_keys["Scale.Z"] == "0.5"


def test_top_level_enclosure_keys_build_the_enclosure_like_the_block() -> None:
    flat = parse(BASE + "Mesh.Enclosure.Depth = 200\nMesh.Enclosure.Spacing = 20,10,20,10\n")
    block = parse(BASE + "Mesh.Enclosure = {\n Depth = 200\n Spacing = 20,10,20,10\n}\n")
    assert flat.design.root.enclosure is not None
    assert flat.design.root.enclosure == block.design.root.enclosure
    assert not any(key.startswith("Mesh.Enclosure.") for key in flat.extra_keys)
    both = parse(BASE + "Mesh.Enclosure.Depth = 100\nMesh.Enclosure = {\n Depth = 200\n}\n")
    assert both.design.root.enclosure.depth.value == 200


@pytest.mark.parametrize("member", ["Plan", "Dim", "Bogus"])
def test_top_level_unsupported_enclosure_members_are_refused_by_name(member: str) -> None:
    with pytest.raises(TextConfigError, match=rf"Mesh\.Enclosure\.{member}"):
        parse(BASE + f"Mesh.Enclosure.Depth = 200\nMesh.Enclosure.{member} = 3\n")


def test_a_stamped_wg_file_keeps_flat_enclosure_keys_as_passthrough() -> None:
    # A file WG saved before flat Mesh.Enclosure.* keys were read must keep its
    # model: the stamp, not the new reader, decides the geometry.
    text = ("; Parameter config\n; Waveguide Generator geometry-interpretation: ath-2026-08c-v1\n"
            + BASE + "Mesh.Enclosure.Depth = 300\n")
    parsed = parse(text)
    assert parsed.design.root.enclosure is None
    assert parsed.extra_keys["Mesh.Enclosure.Depth"] == "300"


@pytest.mark.parametrize(
    "extra",
    [
        "Scale.Z = 1\n",
        "Scale.Z = 0.5+0.5\n",
        "HornGeometry = 1\n",
        "HornGeometry = 2-1\n",
        "Mesh.Roundover = 0\n",
        "Rollback = 0\n",
        "Mesh.RearShape = 1\n",
        "Mesh.RearShape = 3-2\n",
        "Throat.Profile = 1\n",
        "BEE = {\n}\n",
        "BEE = {\n _x = 1\n}\n",
        "LFSource.Below = {\n}\n",
    ],
)
def test_no_op_values_of_unsupported_items_still_import(extra: str) -> None:
    assert parse(BASE + extra).dialect == "ath"


@pytest.mark.parametrize(
    "extra, key",
    [
        ("Mesh.RearShape = 1+1\n", "Mesh.RearShape"),
        ("Scale.Z = foo\n", "Scale.Z"),
        ("Mesh.Roundover = 2*5\n", "Mesh.Roundover"),
        ("HornGeometry = 1+1\n", "HornGeometry"),
        ("HornGeometry = foo\n", "HornGeometry"),
    ],
)
def test_expression_values_are_evaluated_before_the_check(extra: str, key: str) -> None:
    with pytest.raises(TextConfigError, match="Scale.Z" if key == "Scale.Z" else "unsupported item") as caught:
        parse(BASE + extra)
    assert key in str(caught.value)


def test_a_constant_unit_scale_z_imports_as_the_horn_without_it() -> None:
    saved_v2 = "; Waveguide Generator geometry-interpretation: ath-2026-09a-v2\n"
    plain = parse(saved_v2 + BASE).design
    for value in ("1", "0.5+0.5", "cos(0)"):
        design = parse(saved_v2 + BASE + f"Scale.Z = {value}\n").design
        assert design.extra_keys == {"Scale.Z": value}
        assert design_to_mesher_config(design) == design_to_mesher_config(plain)


# Each value equals the item's no-op value at p = 0 only. ATH evaluates an
# azimuth expression around the turn (a reference Scale.Z = 1+0.5*sin(p) file
# scales the profile by up to 5.68 mm), so p = 0 must not stand for the horn.
AZIMUTH_DEPENDENT_NOOPS = {
    "Scale.Z": "Scale.Z = 1+0.5*sin(p)\n",
    "HornGeometry": "HornGeometry = 1+sin(p)\n",
    "Mesh.Roundover": "Mesh.Roundover = sin(p)\n",
    "Rollback": "Rollback = sin(p)\nRollback.StartAt = 0.8\n",
}
ROSSE_BASE = (BASE.replace("OSSE = {\n L = 120\n", "R-OSSE = {\n R = 150\n b = 0.2\n m = 0.8\n r = 0.4\n tmax = 1\n")
              .replace(" s = 0.7\n n = 4\n", ""))


@pytest.mark.parametrize("family, base", [("OSSE", BASE), ("R-OSSE", ROSSE_BASE),
                                        ("ROSSE", ROSSE_BASE.replace("R-OSSE", "ROSSE"))])
def test_profile_merge_reaches_geometry_and_canonical_save(family: str, base: str) -> None:
    dimension = "L" if family == "OSSE" else "R"
    initial_dimension = "120" if family == "OSSE" else "150"
    text = (base + f"{family} = {{\n {dimension} = 80\n a = 30+5*sin(p)^2\n Rot = 30\n}}\n"
            + f"{family} = {{\n r0 = 11\n Rot = 0\n}}\n{family} = {{\n}}\nRot = 10\n")
    merged = base.replace(f"{dimension} = {initial_dimension}", f"{dimension} = 80").replace(
        "a = 45", "a = 30+5*sin(p)^2"
    ).replace("r0 = 12.7", "r0 = 11") + "Rot = 10\n"
    sampling = "Mesh.AngularSegments = 8\nMesh.LengthSegments = 20\nMesh.WallThickness = 2\n"
    if not PROFILE_MERGE_SUPPORTED:
        assert_repeated_profile_refused(text + sampling)
        return
    parsed, expected = [parse(source + sampling) for source in (text, merged)]
    assert parsed.design == expected.design
    assert {item.key for item in parsed.ignored_settings} >= {f"{family}.Rot"}
    assert design_to_mesher_config(parsed.design) == design_to_mesher_config(expected.design)
    assert geometry_bytes(parsed.design) == geometry_bytes(expected.design) == geometry_bytes(
        parse(serialize(parsed.design)).design
    )


@pytest.mark.parametrize("header", [
    "; Parameter config\n",
    "; Waveguide Generator geometry-interpretation: native-v1\n",
    "; Waveguide Generator geometry-interpretation: ath-2026-08c-v1\n",
    "; Waveguide Generator geometry-interpretation: ath-2026-09a-v2\n",
    "; Waveguide Generator geometry-interpretation: ath-2026-09a-v3\n",
])
def test_saved_repeated_profiles_retain_the_last_block_reading(header: str) -> None:
    last = "OSSE = {\n L = 80\n r0 = 10\n a = 30\n}\n"
    parsed = parse(header + BASE + last)
    expected = parse(header + last + "ABEC.SimType = 2\n")
    assert parsed.design == expected.design
    assert serialize(parsed) == header + BASE + last
    assert geometry_bytes(parse(serialize(parsed.design)).design) == geometry_bytes(expected.design)


@pytest.mark.parametrize("member", ["Bogus = 2", "Throat.Ext.Length = 4", "frexp = frexp(1)"])
def test_profile_merge_does_not_hide_unsupported_earlier_members(member: str) -> None:
    text = BASE.replace(" L = 120", f" {member}\n L = 120") + "OSSE = {\n a = 30\n}\n"
    match = member.split(" =")[0] if PROFILE_MERGE_SUPPORTED else "appears more than once"
    with pytest.raises(TextConfigError, match=match):
        parse(text)


def test_profile_merge_does_not_hide_malformed_earlier_rows() -> None:
    text = BASE.replace(" L = 120", " broken row\n L = 120") + "OSSE = {\n a = 30\n}\n"
    match = "broken row" if PROFILE_MERGE_SUPPORTED else "appears more than once"
    with pytest.raises(TextConfigError, match=match):
        parse(text)


@pytest.mark.parametrize("sections", [
    "Report = {\n x = 1\n}\nReport = {\n y = 2\n}\n",
    "Mesh = {\n}\nMesh = {\n ; empty\n}\n",
])
def test_legacy_repeated_blocks_open_without_mesher_merge_helper(monkeypatch, sections: str) -> None:
    monkeypatch.delattr(mesher_parser, "ath_profile_members", raising=False)
    text = BASE + sections
    parsed = parse(text)
    assert serialize(parsed) == text
    assert DesignConfig.model_validate(asyncio.run(open_design(text))["design"]) == parsed.design
    assert geometry_bytes(parsed.design) == geometry_bytes(parse(BASE).design)
    assert geometry_bytes(parse(serialize(parsed.design)).design) == geometry_bytes(parsed.design)


@pytest.mark.parametrize("family, base", [("OSSE", BASE), ("R-OSSE", ROSSE_BASE),
                                        ("ROSSE", ROSSE_BASE.replace("R-OSSE", "ROSSE"))])
def test_repeated_profiles_without_mesher_merge_helper_still_refuse(monkeypatch, family: str, base: str) -> None:
    monkeypatch.delattr(mesher_parser, "ath_profile_members", raising=False)
    assert_repeated_profile_refused(base + f"{family} = {{\n a = 30\n}}\n")


@pytest.mark.parametrize(
    "text, key",
    [
        *((BASE + extra, key) for key, extra in AZIMUTH_DEPENDENT_NOOPS.items()),
        (BASE + "Scale.Z = 1+0*p\n", "Scale.Z"),
        (BASE + "Scale.Z = 1+0.5*sin(p)^2\n", "Scale.Z"),
        (BASE + "Mesh = {\n Roundover = sin(p)\n}\n", "Mesh.Roundover"),
        (BASE.replace(" q = 0.995\n", " q = 0.995\n Scale.Z = 1+0.5*sin(p)\n"), "OSSE.Scale.Z"),
    ],
)
def test_azimuth_dependent_no_op_values_are_refused_by_name(text: str, key: str) -> None:
    with pytest.raises(TextConfigError, match=key) as caught:
        parse(text)
    assert key in str(caught.value)
    if key == "Scale.Z":
        assert "“Scale.Z” must be a positive finite constant" in str(caught.value)
        assert "Change or remove" in str(caught.value)
    elif key == "OSSE.Scale.Z":
        from hornlab_mesher.config_parser import ConfigError, parse_text_config
        with pytest.raises(ConfigError) as native:
            parse_text_config(text)
        assert str(caught.value) == ath_import_failure(native.value)
    else:
        assert "refers to the azimuth p" in str(caught.value)


def test_an_azimuth_dependent_rosse_rotation_is_applied() -> None:
    design = parse(ROSSE_BASE + "Rot = sin(p)\n").design
    assert design.root.rotation.raw == "sin(p)"
    assert design_to_mesher_config(design)["profile"]["rot"] == "sin(p)"


@pytest.mark.parametrize("key", sorted(AZIMUTH_DEPENDENT_NOOPS))
@pytest.mark.parametrize("rear", ["", "Mesh.RearShape = 3\nMesh.WallThickness = 5\n"])
def test_saved_designs_keep_their_reading_of_azimuth_dependent_no_ops(key: str, rear: str) -> None:
    # A WG-saved file opens with the reading it was saved with. The Opus rear
    # also sends it through the mesher's validator.
    extra = AZIMUTH_DEPENDENT_NOOPS[key]
    head = "; Parameter config\n; Waveguide Generator geometry-interpretation: ath-2026-09a-v2\n"
    saved = parse(head + BASE + rear + extra)
    plain = parse(head + BASE + rear)
    assert saved.design.model_dump(exclude={"extra_keys"}) == plain.design.model_dump(exclude={"extra_keys"})
    assert extra in serialize(saved)


def test_throat_profile_expression_is_evaluated() -> None:
    with pytest.raises(TextConfigError, match="Throat.Profile"):
        parse(BASE.replace(" q = 0.995\n", " q = 0.995\n Throat.Profile = 1+2\n"))
    assert parse(BASE.replace(" q = 0.995\n", " q = 0.995\n Throat.Profile = 0+1\n")).dialect == "ath"


def test_a_stamped_file_is_not_refused_for_a_repeated_block() -> None:
    stamp = "; Waveguide Generator geometry-interpretation: ath-2026-08c-v1\n"
    text = stamp + BASE + "Report = {\n Title = a\n}\nReport = {\n Title = b\n}\n"
    assert parse(text) is not None
    assert parse(BASE + "Report = {\n Title = a\n}\nReport = {\n Title = b\n}\n").dialect == "ath"


@pytest.mark.parametrize("name", ["GridExport:a", "Report", "ABEC.Project"])
def test_repeated_ignored_blocks_import(name: str) -> None:
    text = BASE + f"{name} = {{\n x = 1\n}}\n{name} = {{\n y = 2\n}}\n"
    assert parse(text).dialect == "ath"


def test_repeated_empty_mesh_blocks_import_like_the_mesher() -> None:
    from hornlab_mesher.config_parser import parse_text_config

    text = BASE + "Mesh = {\n}\nMesh = {\n ; empty\n}\n"
    assert parse(text).dialect == "ath"
    assert parse_text_config(text)["formula"] == "OSSE"


@pytest.mark.parametrize("sections", [
    "Mesh = {\n AngularSegments = 32\n}\nMesh = {\n}\n",
    "Mesh = {\n}\nMesh = {\n AngularSegments = 32\n}\n",
    "Mesh = {\n}\nMesh = {\n AngularSegments = 32\n}\nMesh = {\n}\n",
])
def test_repeated_blocks_that_would_lose_members_are_still_refused(sections: str) -> None:
    with pytest.raises(TextConfigError, match="more than once"):
        parse(BASE + sections)


def _corpus_files() -> list[Path]:
    import os

    root = Path(__file__).resolve().parents[2]
    files = [root / "docs/validation/abec-g8-circsym-ib/g8_osse_circsym_ib.cfg",
             root / "docs/validation/abec-g8-circsym-ib/ath-config-as-run.txt",
             root / "server/tests/data/260308tritonia-q.txt"]
    # Optional corpora, skipped when absent: the mesher's ATH import fixtures
    # (sibling checkout), the v1 ATH fixtures and any extra directory, named in
    # HORNLAB_ATH_CORPUS (os.pathsep-separated), scanned recursively for *.cfg.
    files += sorted((root.parent / "hornlab-waveguide-mesher/tests/fixtures/ath_import").rglob("*.cfg"))
    for entry in filter(None, os.environ.get("HORNLAB_ATH_CORPUS", "").split(os.pathsep)):
        files += sorted(Path(entry).rglob("*.cfg"))
    return [path for path in files if path.is_file()]


@pytest.mark.parametrize("path", _corpus_files(), ids=lambda p: p.name)
def test_no_ath_corpus_file_is_refused_by_the_integrity_checks(path: Path) -> None:
    source = path.read_text(errors="replace")
    # Retain the original no-new-refusal assertions for saved v1 documents.
    try:
        parse(saved_v1(source))
    except TextConfigError as exc:
        # Files that are not designs, or that fail for older reasons, are not
        # this module's concern; only its own refusals count.
        assert "unsupported item" not in str(exc), f"{path.name}: {exc}"
        assert "appears more than once" not in str(exc), f"{path.name}: {exc}"
    # Recognition precedes the fresh-import oracle, just as it precedes WG's
    # v2 stamp. The corpus also contains native WG files and unrelated configs.
    # For those, assert the outcome classes measured at WG 279caea0 directly:
    # malformed block terminators and missing designs refuse with these exact
    # messages; native/stamped and FREEFORM designs remain accepted.
    try:
        flat, blocks, comments, _ = _lex(source.removeprefix("\ufeff"))
    except TextConfigError as exc:
        assert str(exc) == "unexpected block terminator"
        with pytest.raises(TextConfigError) as actual:
            parse(source)
        assert str(actual.value) == "unexpected block terminator"
        return
    try:
        formula = _formula(flat, blocks, v2=True)
    except TextConfigError as exc:
        message = "could not find an OSSE, R-OSSE, ICW, or FREEFORM design"
        assert str(exc) == message
        with pytest.raises(TextConfigError) as actual:
            parse(source)
        assert str(actual.value) == message
        return
    if (_MWG_SNIFF.search(source) or any(_GEOMETRY_STAMP.match(c) for c in comments)
            or formula == "FREEFORM"):
        parse(source)
        return
    # Every recognised fresh ATH design must agree with the mesher, including
    # refusal; native detail is logged and WG supplies display guidance.
    # ConfigError must never escape WG's API.
    from hornlab_mesher.config_parser import ConfigError, parse_text_config

    try:
        parse_text_config(source)
    except ConfigError as reference:
        with pytest.raises(TextConfigError) as actual:
            parse(source)
        assert str(actual.value) == ath_import_failure(reference)
    else:
        assert parse(source).design.root.text_import_version == TEXT_IMPORT_VERSION


@pytest.mark.parametrize("key", ["ABEC.SimType", "Simulation.SimType"])
@pytest.mark.parametrize("enclosure", [
    "Mesh.Enclosure = {\n Depth = 200\n}\n",
    "Mesh.Enclosure = {\n Depth = 0\n Spacing = 70,25,70,40\n}\n",
    "Mesh.Enclosure.Depth = 200\n",
    "Mesh.Enclosure.Depth = 0\n",
])
def test_fresh_baffle_enclosure_refusal_matches_mesher(key: str, enclosure: str) -> None:
    from server.tests._ath_contract import assert_v2_refusal

    text = BASE.replace("ABEC.SimType = 2", f"{key} = 1") + enclosure
    assert_v2_refusal(text)
    # Both legacy forms still accept the same authored combination.
    assert parse(saved_v1(text)).design.root.simulation.sim_type == "infinite-baffle"
    assert parse("; Parameter config\n" + text).design.root.simulation.sim_type == "infinite-baffle"


@pytest.mark.parametrize("source, message", [
    ('{\n "setting": 1\n}\n', "unexpected block terminator"),
    ("[bdist_rpm]\ndoc_files = docs/\n", "could not find an OSSE, R-OSSE, ICW, or FREEFORM design"),
    ("home = python-runtime\ninclude-system-site-packages = false\n", "could not find an OSSE, R-OSSE, ICW, or FREEFORM design"),
])
def test_unrelated_configs_keep_legacy_refusal_without_mesher_validation(monkeypatch, source: str, message: str) -> None:
    from hornlab_mesher import config_parser

    def unexpected_validation(*args, **kwargs):
        pytest.fail("unrecognised text must not reach mesher fresh-import validation")

    monkeypatch.setattr(config_parser, "parse_text_config", unexpected_validation)
    with pytest.raises(TextConfigError) as actual:
        parse(source)
    assert str(actual.value) == message


@pytest.mark.parametrize("stage", ["text", "geometry"])
def test_fresh_mesher_config_error_keeps_native_cause_and_displays_remedy(monkeypatch, stage: str) -> None:
    from hornlab_mesher import config_builder, config_parser

    reason = config_parser.ConfigError("fresh import refused")

    def refuse(text):
        raise reason

    if stage == "text":
        monkeypatch.setattr(config_parser, "parse_text_config", refuse)
    else:
        monkeypatch.setattr(config_builder, "build_geometry_params", refuse)
    with pytest.raises(TextConfigError) as actual:
        parse(BASE)
    assert str(actual.value) == ath_import_failure(reason)
    cause = actual.value
    while cause.__cause__ is not None:
        cause = cause.__cause__
    assert cause is reason
    assert parse(saved_v1(BASE)) is not None
    assert parse("; Parameter config\n" + BASE) is not None


def test_freeform_skips_ath_validation_and_import_metadata(monkeypatch) -> None:
    from hornlab_mesher import config_parser, text_import

    def unexpected_validation(*args, **kwargs):
        pytest.fail("FREEFORM is not a fresh ATH import")

    monkeypatch.setattr(config_parser, "parse_text_config", unexpected_validation)
    monkeypatch.setattr(text_import, "ath_axial_sampling_rule", unexpected_validation)
    parsed = parse("""Freeform.Length = 100
Freeform.ThroatRadius = 10
Freeform.H = {
 MouthRadius = 50
}
Freeform.V = {
 MouthRadius = 40
}
Freeform.CrossSections = {
 0 ellipse
 1 ellipse
}
""")
    assert parsed.design.root.text_import_version is None
    assert parsed.design.root.ath_axial_sampling_rule is None
    assert parsed.design.root.ath_nac_present is None


RBASE = """R-OSSE = {
 R = 150
 a = 45
 r0 = 12.7
 a0 = 10
 k = 1
 m = 0.8
 b = 0.3
 r = 0.4
 q = 3.4
}
ABEC.SimType = 2
"""

# Keys from the ATH feature-gap study that WG used to drop without a word.
# None carries s1/s2, so the refusal does not depend on throat stretch.
GAP_STUDY_KEYS = {
    "Throat.Ext.Ctrl": "Throat.Ext.Ctrl = 1,2,3,4,5,6\n",
    "Throat.Ext.r0": "Throat.Ext.r0 = 5\n",
    "Throat.Ext.Included": "Throat.Ext.Included = 1\n",
    "Throat.Ext.Segments": "Throat.Ext.Segments = 4\n",
    "NAC": "NAC = 4\n",
    "Mesh.InterfaceDraw": "Mesh.InterfaceDraw = 1\n",
    "MEH": "MEH = {\n x = 1\n}\n",
    "ZFix": "ZFix = 3\n",
    "ZFix.Stretched": "ZFix.Stretched = 3\n",
    "Profile": "Profile = foo.txt\n",
    "Coverage.Angel": "Coverage.Angel = 60\n",
    "Throat.Profile": "Throat.Profile = 3\n",
    "Mesh.Enclosure.Plan": "Mesh.Enclosure = {\n Depth = 200\n Plan = x\n}\n",
    "Mesh.Enclosure.Dim": "Mesh.Enclosure = {\n Depth = 200\n Dim = 3,4\n}\n",
    "Source.Contours": "Source.Contours = {\n dome 1 2\n}\n",
    "SourceCover.Radius": "SourceCover.Radius = 3\n",
    "Source.DuctResolution": "Source.DuctResolution = 3\n",
    "Source.SaveAs": "Source.SaveAs = x\n",
    "Source.VelocityProfile": "Source.VelocityProfile = 2\n",
    "AxiMorph": "AxiMorph = {\n a = 1\n}\n",
    "Superslot": "Superslot = 1\n",
    "Mod": "Mod = {\n a = 1\n}\n",
    "EXAR": "EXAR = 1\n",
    "Vanes": "Vanes = {\n a = 1\n}\n",
    "WallImpedance": "WallImpedance = 1\n",
    "FusionRotaryProfile": "FusionRotaryProfile = x\n",
    "Mesh.MouthArc": "Mesh.MouthArc = 1\n",
    "Mesh.LFEnclosure": "Mesh.LFEnclosure = 1\n",
    "Mesh.RearCubic": "Mesh.RearCubic = 1\n",
    "Mesh.ThroatExtSegments": "Mesh.ThroatExtSegments = 3\n",
    "Mesh.ZMapElementSize": "Mesh.ZMapElementSize = 3\n",
    "Mesh.WG": "Mesh.WG = 0\n",
    "Mesh.OpusRear": "Mesh.OpusRear = 1\n",
    "Mesh.RoundedEdge": "Mesh.RoundedEdge = 1\n",
    "Tickler": "Tickler = 1\n",
    "System4": "System4.a = 1\n",
    "Scale.Z": "Scale.Z = 2\n",
    "HornGeometry": "HornGeometry = 2\n",
    "Horn.Adapter": "Horn.Adapter = 1\n",
    "Horn.Part": "Horn.Part:1 = {\n H = 1\n}\n",
    "Rollback": "Rollback = 1\nRollback.Angle = 90\n",
    "LFSource": "LFSource.Below = {\n a = 1\n}\n",
    "BEE": "BEE = {\n a = 1\n}\n",
    "Source.Array": "Source.Array = 3\n",
    "Mesh.Roundover": "Mesh.Roundover = {\n Radius = 5\n}\n",
    "Mesh.RearShape": "Mesh.RearShape = 3\n",
}


@pytest.mark.parametrize("family, base", [("OSSE", BASE), ("R-OSSE", RBASE)])
@pytest.mark.parametrize("key", sorted(GAP_STUDY_KEYS))
def test_every_gap_study_key_has_transport_or_a_named_refusal(family: str, base: str, key: str) -> None:
    if key == "Throat.Profile" and family == "OSSE":
        opened = parse(base + GAP_STUDY_KEYS[key])
        assert opened.design == parse(base).design
        assert [item.key for item in stated_notes(opened)] == [key]
        assert "OSSE block" in stated_notes(opened)[0].note
        return
    if key == "Mesh.Enclosure.Dim":
        # Dim is read through the design mesher's contract (test_ath_lfsource.py):
        # four positive distances, or this named refusal.
        with pytest.raises(TextConfigError, match="“Mesh.Enclosure.Dim” must contain four"):
            parse(base + GAP_STUDY_KEYS[key])
        return
    if key in {"Scale.Z", "Mesh.ThroatExtSegments"}:
        design = parse(base + GAP_STUDY_KEYS[key]).design
        config = design_to_mesher_config(design)
        if key == "Scale.Z":
            assert config["athAxialScale"] == 2
        else:
            assert config["mesh"]["athThroatExtSegments"] == 3
        return
    if key == "Source.Contours":
        from server.tests._ath_contract import assert_v2_refusal
        assert_v2_refusal(base + GAP_STUDY_KEYS[key])
        return
    # These three controls now have qualified v2 transport. Check their exact
    # payloads here; the unsupported family composition still refuses by name.
    if key in {"NAC", "Mesh.RearShape", "Mesh.Roundover"}:
        if key == "Mesh.Roundover" and family == "R-OSSE":
            with pytest.raises(TextConfigError, match="“Mesh.Roundover” must be used with a supported horn shape"):
                parse(base + GAP_STUDY_KEYS[key])
            return
        config = design_to_mesher_config(parse(base + GAP_STUDY_KEYS[key]).design)
        assert config["_textImportVersion"] == TEXT_IMPORT_VERSION
        if key == "NAC":
            assert config["_athNacPresent"] is True
        elif key == "Mesh.RearShape":
            assert config["mesh"]["athRearShape"] == 3
            assert config["mesh"]["athRearFrontOffset"] == 40
            assert config["mesh"]["athRearStep"] == 25
        else:
            assert config["mesh"]["athRoundover"] == {"radius": 5, "segments": 5}
        return
    reason = "Throat.Ext.Ctrl.*needs six finite coordinates" if key == "Throat.Ext.Ctrl" else "unsupported item"
    with pytest.raises(TextConfigError, match=reason) as caught:
        parse(base + GAP_STUDY_KEYS[key])
    assert key.split(".")[-1] in str(caught.value) or key in str(caught.value)


@pytest.mark.parametrize("value", ["0", "0*1", "2-2", "sin(0)", "10", "1+1"])
def test_rot_beside_r_osse_reaches_the_mesher(value: str) -> None:
    design = parse(RBASE + f"Rot = {value}\n").design
    assert design.root.rotation.raw == value
    assert design_to_mesher_config(design)["profile"]["rot"] == value


@pytest.mark.parametrize("key", ["Mesh.Algorithm", "Mesh.Binary", "Mesh.MshFileVersion", "Mesh.Wireframe"])
def test_mesh_output_only_keys_import(key: str) -> None:
    assert parse(BASE + f"{key} = 2\n").dialect == "ath"
    assert parse(BASE + "Mesh = {\n" + f" {key[5:]} = 2\n" + "}\n").dialect == "ath"


@pytest.mark.parametrize("stretch", ["", "s1 = 0.5\ns2 = 0.5\n"])
@pytest.mark.parametrize("value", ["0", "0*1"])
def test_disabled_rollback_members_import(value: str, stretch: str) -> None:
    text = BASE.replace(" L = 120\n", " L = 120\n" + stretch)
    text += f"Rollback = {value}\nRollback.Angle = 180\nRollback.StartAt = 0.8\n"
    parsed = parse(text)
    assert parsed.dialect == "ath"
    assert parsed.extra_keys["Rollback.Angle"] == "180"


@pytest.mark.parametrize("switch", ["", "Rollback = 1\n", "Rollback = 1+1\n", "Rollback = foo\n"])
def test_rollback_members_are_refused_unless_explicitly_disabled(switch: str) -> None:
    with pytest.raises(TextConfigError, match=r"Rollback\.Angle"):
        parse(BASE + switch + "Rollback.Angle = 180\n")


@pytest.mark.parametrize("key", ["Mesh.SubdomainSlices", "Mesh.InterfaceOffset"])
def test_abec_interface_keys_import_and_are_named_in_the_report(key: str) -> None:
    parsed = parse(BASE + f"{key} = 5\n")
    assert [item.key for item in stated_notes(parsed)] == [key]
    assert "ABEC subdomain interfaces" in stated_notes(parsed)[0].note


def test_unknown_morph_and_gcurve_keys_are_ignored_as_ath_ignores_them() -> None:
    parsed = parse(BASE + "Morph.Widht = 3\nGCurve.Widht = 3\n")
    assert {item.key for item in stated_notes(parsed)} == {"Morph.Widht", "GCurve.Widht"}


def test_refusals_do_not_depend_on_throat_stretch() -> None:
    assert "s1" not in BASE and "s2" not in BASE
    for key in ("Rollback", "LFSource"):
        with pytest.raises(TextConfigError):
            parse(BASE + GAP_STUDY_KEYS[key])
    assert parse(BASE + GAP_STUDY_KEYS["Throat.Profile"]).design == parse(BASE).design


def test_parked_unknown_items_and_known_ignorable_items_import() -> None:
    text = BASE + "_NAC = 4\n_Vanes = {\n a = 1\n}\nGmsh.Algorithm = 5\nOutput.STL = 1\nLE.Rg = 3\nReport = {\n Title = a\n}\n"
    assert parse(text).dialect == "ath"


@pytest.mark.parametrize("key", ["Mesh.ThroatSegments", "Mesh.ThroatSliceDensity", "Coverage.Mode"])
def test_keys_wg_stores_but_never_builds_are_refused_by_name(key: str) -> None:
    with pytest.raises(TextConfigError, match=key.replace(".", r"\.")):
        parse(BASE + f"{key} = 3\n")
    assert parse("; Parameter config\n" + BASE + f"{key} = 3\n").dialect == "mwg"

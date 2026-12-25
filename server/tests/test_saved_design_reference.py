"""Saved OSSE, R-OSSE, ICW and ATH v3 designs keep the wall they were saved with.

Frozen from WG dfc74aa74 with mesher 3ae34e61, and never regenerated to make a
test pass: a difference here is a saved design that now builds another horn. Only
what WG and the mesher compute without gmsh is frozen -- the resolved mesher
configuration (preview and solve) and the sampled wall -- so a gmsh update
leaves these references alone. FREEFORM and LOOKUP designs have their own frozen
sets, and ``test_ath_core_import.py`` holds the ones from before ATH v2.

    python -m server.tests.test_saved_design_reference   # adds missing cases only
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from hornlab_mesher.config_builder import resolve_geometry

from server.design.schema import DesignConfig
from server.design.textcfg import parse, serialize
from server.preview.translate import design_to_mesher_config
from server.tests._frozen_bytes import off_frozen_platform
from server.tests.freeform_oldconfig_support import canonical, resolved_config

DATA = Path(__file__).parent / "data" / "saved_design_reference"
CASES = json.loads((DATA / "designs.json").read_text(encoding="utf-8"))
WALLS = ("inner_points", "outer_points")

#: Profiles kept per wall, spread around the horn.
PROFILES = 12

#: Millimetres. The references come from one platform; another libm moves these
#: points by rounding only. Changing every number in a configuration by one part
#: in 1e15 moved no point by more than 2e-11 mm, so 1e-9 leaves room for that and
#: is still far below any change a user could make or measure.
WALL_TOLERANCE_MM = 1e-9
#: Except the ICW curve fitted to end past vertical. Its fit stops within a band,
#: not at a point: the same rounding-sized change moves that wall by up to
#: 0.028 mm and can change its grid size, so its reference holds the wall only on
#: the platform that froze it, to the export's chord tolerance. Its configuration
#: is compared exactly everywhere.
WALL_TOLERANCES_MM = {"icw-enclosure-baffle": 0.1}
FROZEN_ON = "Darwin-arm64"
#: The default ICW curve is fitted too, and its fit stops at a point: Linux and
#: Windows were at most 1.3e-7 mm from this reference in CI. Elsewhere than on
#: the platform that froze it, that wall is held to 1e-6 mm.
FITTED_WALL_TOLERANCES_MM = {"icw-default": 1e-6}


def saved_design(case: dict[str, Any]) -> DesignConfig:
    if "text" in case:
        return parse(case["text"]).design
    return DesignConfig.model_validate(case["design"])


def wall_profiles(config: dict[str, Any]) -> dict[str, np.ndarray]:
    """Whole throat-to-mouth profiles, and the size of the grid they are from."""

    geometry = resolve_geometry(config).geometry
    found = {}
    for name in WALLS:
        if (points := getattr(geometry, name, None)) is not None:
            rows = np.arange(PROFILES) * len(points) // PROFILES
            found[name] = np.asarray(points)[rows]
            found[f"{name}.grid"] = np.asarray(points.shape)
    return found


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_a_saved_design_keeps_its_configuration_and_wall(case: dict[str, Any]) -> None:
    name = case["name"]
    saved = saved_design(case)
    assert saved.root.text_import_version == case["interpretation"]
    frozen = json.loads((DATA / f"{name}.config.json").read_text(encoding="utf-8"))
    reopened = DesignConfig.model_validate_json(saved.model_dump_json())
    for design in (saved, reopened):
        assert canonical(resolved_config(design)) == canonical(frozen), name
    if name in WALL_TOLERANCES_MM and off_frozen_platform(FROZEN_ON):
        return

    tolerance = WALL_TOLERANCES_MM.get(name, WALL_TOLERANCE_MM)
    if off_frozen_platform(FROZEN_ON):
        tolerance = FITTED_WALL_TOLERANCES_MM.get(name, tolerance)

    with np.load(DATA / "walls.npz") as walls:
        expected = {key.removeprefix(f"{name}:"): walls[key]
                    for key in walls if key.startswith(f"{name}:")}
    # Text keeps the spelling of a number ("16" for 16.0) and writes defaults
    # out, so a design saved as text is held to its wall, not to its dictionary.
    as_text = design_to_mesher_config(parse(serialize(saved)).design)
    for config in (frozen["translated"], as_text):
        actual = wall_profiles(config)
        assert actual.keys() == expected.keys()
        for wall, points in expected.items():
            assert actual[wall].shape == points.shape, f"{name}: {wall}"
            np.testing.assert_allclose(
                actual[wall], points, rtol=0, err_msg=f"{name}: {wall}",
                atol=tolerance,
            )


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_a_saved_design_keeps_its_automatic_source_cap(case: dict[str, Any]) -> None:
    """Frozen from WG 7be8757ba with mesher 8e9cccf6, before new ATH imports took ATH's cap."""

    name = case["name"]
    expected = json.loads((DATA / "source-caps.json").read_text(encoding="utf-8"))[name]
    for design in (saved_design(case), parse(serialize(saved_design(case))).design):
        geometry = resolve_geometry(design_to_mesher_config(design)).geometry
        assert geometry.source_auto_angle_deg == pytest.approx(expected["angle_deg"], rel=0, abs=1e-9)
        assert geometry.source_curv == expected["curv"]


def test_every_family_has_saved_designs() -> None:
    kinds = [(case["interpretation"], saved_design(case).formula) for case in CASES]
    for kind in ((None, "OSSE"), (None, "R-OSSE"), (None, "ICW"),
                 ("ath-2026-09a-v3", "OSSE"), ("ath-2026-09a-v3", "R-OSSE")):
        assert kinds.count(kind) >= 2, kind


def _freeze_missing() -> None:
    path = DATA / "walls.npz"
    walls = dict(np.load(path)) if path.exists() else {}
    for case in CASES:
        target = DATA / f"{case['name']}.config.json"
        if target.exists():
            continue
        config = resolved_config(saved_design(case))
        target.write_text(canonical(config), encoding="utf-8")
        walls |= {f"{case['name']}:{wall}": points
                  for wall, points in wall_profiles(config["translated"]).items()}
        print("froze", case["name"])
    np.savez_compressed(path, **walls)


if __name__ == "__main__":
    _freeze_missing()

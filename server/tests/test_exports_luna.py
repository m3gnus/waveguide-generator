"""Regression coverage for accepted Luna export findings."""

from __future__ import annotations

import asyncio

from fastapi import HTTPException
import pytest

from server.design.schema import DesignConfig
from server.exports import api
from server.exports.api import ExportRequest
from server.exports.wglink_service import normalize_base_name
from server.exports.core import (
    _prepared_design,
    binary_stl,
    validate_export_segments,
)


def _design(*, scale: float = 1.0, length_segments: float = 12) -> DesignConfig:
    return DesignConfig.model_validate(
        {
            "formula": "OSSE",
            "L": 60,
            "a": 30,
            "a0": 10,
            "r0": 10,
            "k": 1,
            "n": 4,
            "q": 0.99,
            "s": 0.8,
            "scale": scale,
            "mesh": {
                "length_segments": length_segments,
                "angular_segments": 12,
                "corner_segments": 4,
                "quadrants": 1234,
            },
        }
    )


def test_geometry_exports_pin_their_own_grid_but_profiles_keep_the_design_s() -> None:
    """Profile CSV rows are the artifact; a mesh grid is the export's to choose."""

    design = _design(length_segments=1)
    pinned = _prepared_design(design, grid=(120, 80))
    profile = _prepared_design(design, profile_sampling=True)
    assert pinned.root.mesh.angular_segments.value == 120
    assert pinned.root.mesh.length_segments.value == 80
    assert profile.root.mesh.length_segments.value == 1


def test_extreme_segment_input_becomes_422_not_overflow(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    request = ExportRequest.model_validate(
        {
            "design": _design(length_segments=1.0e308).model_dump(mode="json"),
            "designRevision": 1,
        }
    )

    async def validate(design: DesignConfig) -> str:
        validate_export_segments(design)
        return "unreachable"

    monkeypatch.setattr(api, "build_step", validate)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(api.export_step(request))
    assert caught.value.status_code == 422
    assert "supported export range" in caught.value.detail


@pytest.mark.parametrize("coordinate", [float("nan"), float("inf"), -float("inf")])
def test_binary_stl_rejects_nonfinite_coordinates(coordinate: float) -> None:
    vertices = [coordinate, 0, 0, 1, 0, 0, 0, 1, 0]
    with pytest.raises(ValueError, match="finite"):
        binary_stl(vertices, [0, 1, 2], [1])


def test_binary_stl_rejects_values_outside_float32_range() -> None:
    vertices = [1.0e100, 0, 0, 1, 0, 0, 0, 1, 0]
    with pytest.raises(ValueError, match="binary STL range"):
        binary_stl(vertices, [0, 1, 2], [1])


def test_base_name_only_strips_known_design_extensions() -> None:
    assert normalize_base_name("horn.cfg") == "horn"
    assert normalize_base_name("horn.TXT") == "horn"
    assert normalize_base_name("horn.mwg") == "horn"
    assert normalize_base_name("horn.v1") == "horn.v1"

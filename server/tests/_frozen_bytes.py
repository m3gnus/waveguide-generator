"""Where frozen mesh and STEP bytes are evidence.

Gmsh, OpenCASCADE and NumPy are not bit-reproducible across platforms. The
last bits of a coordinate depend on the operating system's libm and on the
SIMD paths a CPU selects, and Gmsh's meshing decisions follow those bits: the
same FREEFORM design meshes to 1116 nodes on macOS arm64 and to 1110 on one
Linux x86-64 host with identical package versions. A byte fixture therefore proves
compatibility only on the platform that froze it. There it is exact; anywhere
else a comparison would report the platform, not a change. There, callers
compare the measured shape with a small tolerance instead
(``hornlab_mesher.shape_summary``), beside what is portable exactly: a refusal
stays the same refusal, and equivalent options give equal bytes.
"""

from __future__ import annotations

from pathlib import Path
import platform
import tempfile
from typing import Any


def current_platform() -> str:
    return f"{platform.system()}-{platform.machine()}"


def off_frozen_platform(reference: str) -> str | None:
    """Return the skip reason when this is not the platform that froze the bytes."""
    here = current_platform()
    if here == reference:
        return None
    return f"byte fixture frozen on {reference}; {here} meshes differ by platform"


def measured_shape(content: str, kind: str) -> dict[str, Any]:
    """Measure mesh or STEP text: ``kind`` is ``mesh`` or ``step``."""
    from hornlab_mesher.shape_summary import mesh_shape, step_shape

    measure, suffix = {"mesh": (mesh_shape, ".msh"), "step": (step_shape, ".step")}[kind]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / f"artifact{suffix}"
        path.write_text(content, encoding="utf-8")
        return measure(path)


def assert_same_shape(frozen: dict[str, Any], actual: dict[str, Any], kind: str, label: str) -> None:
    from hornlab_mesher import shape_summary

    tolerance = {"mesh": shape_summary.MESH_TOLERANCE, "step": shape_summary.STEP_TOLERANCE}[kind]
    differences = shape_summary.shape_differences(frozen, actual, tolerance)
    assert not differences, f"{label}: {kind} shape differs: {'; '.join(differences)}"

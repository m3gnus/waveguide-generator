"""Job snapshot binding resets exclusions for a changed FEM set.

Each case drives a real job-lane preparation of a snapshot whose only region is
``current``, asked to solve the exterior alone.
"""
from __future__ import annotations

import pytest


@pytest.mark.parametrize("excluded", [None, ["old"], ["current"]], ids=["absent", "stale", "current"])
def test_job_owned_preparation_keeps_only_a_current_exterior_choice(tmp_path, monkeypatch, excluded):
    from cad_backends import make_harness
    from server.jobs import cad_preparation
    from server.tests.test_cad_preparation import _received, _revision, _setup

    harness = make_harness(tmp_path, "jobs")
    try:
        _received(harness)
        original = cad_preparation._retained_manifest
        def with_current_regions(retained):
            manifest = original(retained)
            return {**manifest, "scope": {**manifest["scope"],
                                         "fem_regions": [{"region_id": "current"}]}}
        monkeypatch.setattr(cad_preparation, "_retained_manifest", with_current_regions)
        setup = _setup()
        setup["geometry"]["exterior_only"] = True
        if excluded is not None:
            setup["geometry"]["exterior_only_region_ids"] = excluded
        summary = harness.prepare(setup_revision_id=_revision(harness.store, setup))
        assert summary["state"] == "accepted", summary
        assert harness.submitted[-1].geometry.exterior_only is (excluded == ["current"])
    finally:
        harness.close()

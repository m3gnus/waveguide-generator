"""The design-assembly qualification harness must be able to fail.

``scripts/qualify_assembly.py`` compiles real designs with the design mesher
and composes each engine's request as the model Solve does. Its geometry
phase runs here; each verdict is also pinned with an input that must fail it,
so a harness that cannot see a moved point, an uncoupled driver, a silent
fallback or a missing channel is caught here rather than on a qualification
host. The ``--extended`` cases (a sketched diaphragm, wired LF drivers with
their crossover) are held to the same standard.

The real solve run is opt-in (``WG2_QUALIFY_ASSEMBLY=1``): it needs BEAT and
Metal runtimes and takes minutes.
"""

from __future__ import annotations

import copy
import asyncio
import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from scripts import qualify_assembly as qual
from server.contracts.assembly import HF_RADIATOR_ID
from server.design.schema import DesignConfig


@pytest.fixture(scope="module")
def extended(tmp_path_factory):
    return qual.geometry_phase(tmp_path_factory.mktemp("qualify-assembly-extended"), extended=True)


@pytest.fixture(scope="module")
def report(extended):
    """The default phase's answer. ``--extended`` appends designs to the same
    ordered list and compiles each on its own, so the default designs' entries
    are the ones a default run makes; compiling them twice proved nothing."""
    default = qual.cases()
    return {section: {name: entry for name, entry in extended[section].items() if name in default}
            for section in ("cases", "refused")}


def test_every_case_is_a_valid_design_with_the_cases_it_names():
    designs = qual.cases()
    assert list(designs) == ["horn-only", "horn-woofer", "two-woofers", "controls"]
    for dump in designs.values():
        DesignConfig.model_validate(dump)
    members = designs["two-woofers"]["assembly"]["signal_groups"][1]["members"]
    assert members[0] != members[1] and members[1]["invert"] is True and members[1]["delay_ms"] > 0
    shapes = [woofer["shape"]["kind"] for woofer in designs["controls"]["assembly"]["woofers"]]
    assert shapes == ["piston", "ath_cone"] and set(designs["controls"]["assembly"]["drivers"]) == {qual.W1, qual.W2}


def test_the_geometry_phase_passes_on_the_real_design_mesher(report):
    assert list(report["cases"]) == list(qual.cases()) and report["refused"] == {}
    assert qual.geometry_verdicts(report) == []
    assert report["cases"]["horn-only"]["horn_only_identity"] == {"points": True, "connectivity": True, "source_mask": True}
    assert report["cases"]["horn-only"]["inventory"]["excitations"] == [HF_RADIATOR_ID]
    sources = report["cases"]["controls"]["inventory"]["sources"]
    assert {key.split("/")[-1] for key in sources} == {HF_RADIATOR_ID, "piston", "cap", "cone"}


def test_a_coupled_engine_sends_the_horn_beside_both_drivers_in_one_request(report):
    for engine in qual.COUPLED_ENGINES:
        summary = report["cases"]["controls"]["requests"][engine]
        plan = summary["coupled_plan"]
        assert summary["notice"] is None and plan["preflight"] is None
        assert plan["ideal_source_count"] == 1
        assert plan["ports"][0].endswith(HF_RADIATOR_ID)
        assert plan["driver_ports"] == [f"voltage:{qual.W1}", f"voltage:{qual.W2}"]
        assert plan["channel_ports"] == {HF_RADIATOR_ID: [0], qual.W1: [1], qual.W2: [2]}
    assert "metal" in qual.COUPLED_ENGINES
    summary = report["cases"]["controls"]["requests"]["bempp"]
    assert summary["transducer_channels"] == [] and "prescribed velocity" in summary["notice"]


def test_member_processing_reaches_the_request(report):
    request = report["cases"]["two-woofers"]["requests"]["metal"]["request"]
    processing = {channel: item.model_dump() for group in request.geometry.driver_groups
                  for channel, item in (group.member_processing or {}).items()}
    assert processing[qual.W2] == {"weight": 0.8, "delay_ms": 0.25, "invert": True}
    assert processing[qual.W1] == {"weight": 1.0, "delay_ms": 0.0, "invert": False}


def _mesh(points, triangles, tags):
    return SimpleNamespace(points=np.asarray(points, float), triangles=np.asarray(triangles), tags=np.asarray(tags))


def test_the_identity_check_sees_a_moved_point_a_rewired_face_and_a_moved_source():
    base = _mesh([[0, 0, 0], [1, 0, 0], [0, 1, 0], [1, 1, 0]], [[0, 1, 2], [1, 3, 2]], [2, 1])
    assert qual.compare_meshes(base, base, compiled_throat_tag=2) == {"points": True, "connectivity": True, "source_mask": True}
    moved = _mesh(base.points + [[0, 0, 1e-12], [0, 0, 0], [0, 0, 0], [0, 0, 0]], base.triangles, base.tags)
    assert qual.compare_meshes(moved, base, compiled_throat_tag=2)["points"] is False
    rewired = _mesh(base.points, [[0, 2, 1], [1, 3, 2]], base.tags)
    assert qual.compare_meshes(rewired, base, compiled_throat_tag=2)["connectivity"] is False
    retagged = _mesh(base.points, base.triangles, [7, 7])
    assert qual.compare_meshes(retagged, base, compiled_throat_tag=7)["source_mask"] is False
    assert qual.compare_meshes(retagged, base, compiled_throat_tag=2)["source_mask"] is False


def broken_copy(report):
    """A copy of the report whose verdict inputs can be changed without touching the fixture."""
    return {"cases": {name: {**entry, "inventory": copy.deepcopy(entry["inventory"]), "dump": copy.deepcopy(entry["dump"]),
                             **({"horn_only_identity": dict(entry["horn_only_identity"])} if "horn_only_identity" in entry else {}),
                             "refusals": dict(entry.get("refusals", {})),
                             "requests": {engine: {**summary, **({"coupled_plan": dict(summary["coupled_plan"])} if "coupled_plan" in summary else {})}
                                          for engine, summary in entry["requests"].items()}}
                      for name, entry in report["cases"].items()}}


@pytest.mark.parametrize(("change", "expected"), [
    (lambda r: r["cases"]["horn-only"]["horn_only_identity"].update(points=False), "points differ"),
    (lambda r: r["cases"]["controls"]["requests"]["beat-cpu"].update(transducer_channels=[]), "are not all coupled"),
    (lambda r: r["cases"]["controls"]["requests"]["bempp"].update(notice=None), "is not explained"),
    (lambda r: r["cases"]["controls"]["requests"]["bempp"].update(transducer_channels=[qual.W1]), "was sent exterior drivers"),
    (lambda r: r["cases"]["controls"]["requests"]["metal"].update(transducer_channels=[]), "are not all coupled"),
    (lambda r: r["cases"]["controls"]["requests"]["beat-cpu"]["coupled_plan"].update(preflight="open solid"), "preflight refused"),
    (lambda r: r["cases"]["controls"]["requests"]["beat-cpu"]["coupled_plan"].update(ideal_source_count=0), "not a prescribed ideal source"),
    (lambda r: r["cases"]["horn-woofer"]["inventory"].update(excitations=[HF_RADIATOR_ID]), "are not the radiators"),
    (lambda r: r["cases"]["two-woofers"]["dump"]["assembly"]["signal_groups"][1]["members"][1].update(delay_ms=0.5), "member processing"),
])
def test_each_geometry_verdict_can_fail(report, change, expected):
    broken = broken_copy(report)
    change(broken)
    failures = qual.geometry_verdicts(broken)
    assert any(expected in failure for failure in failures), failures


def good_results():
    f = list(qual.FREQUENCIES_HZ)
    channel = {"frequencies": f, "spl_on_axis": {"frequencies": f, "spl": [80.0] * len(f), "phase_degrees": [0.0] * len(f)},
               "directivity": {plane: [[[-180.0, -30.0], [0.0, 0.0], [180.0, -30.0]]] * len(f) for plane in ("horizontal", "vertical")},
               "directivity_phase": {plane: [[[-180.0, 10.0], [0.0, 0.0], [180.0, -10.0]]] * len(f) for plane in ("horizontal", "vertical")},
               "impedance": {"frequencies": f, "real": [6.0] * len(f), "imaginary": [1.0] * len(f)},
               "metadata": {"impedance_units": "ohms", "impedance_quantity": "electrical_input_impedance"}}
    return {"channels": {name: copy.deepcopy(channel) for name in ("horn-throat", qual.W1, "combined")}}


def findings(results):
    return qual.result_findings(results, channel_ids=["horn-throat", qual.W1], driver_ids=[qual.W1], combined_id="combined", angle_count=3)


def test_the_result_check_accepts_complete_physical_outputs():
    assert findings(good_results()) == []


@pytest.mark.parametrize("change", [
    lambda c: c.update(spl_on_axis=None),
    lambda c: c["spl_on_axis"].update(spl=[]),
    lambda c: c["spl_on_axis"].update(spl=[None] * 4),
    lambda c: c["spl_on_axis"].update(spl=[80.0, float("nan"), 80.0, 80.0]),
    lambda c: c["spl_on_axis"].update(phase_degrees=[None] * 4),
    lambda c: c["spl_on_axis"].update(frequencies=[200.0, 500.0, 1000.0, 3000.0]),
    lambda c: c.update(frequencies=[200.0]),
    lambda c: c.update(directivity={}),
    lambda c: c["directivity"].update(horizontal=[[[0.0, 0.0]]]),
    lambda c: c["directivity_phase"].update(vertical=[[[0.0, None]]] * 4),
    lambda c: c.update(impedance=None),
    lambda c: c["impedance"].update(real=[]),
    lambda c: c["impedance"].update(imaginary=[None] * 4),
    lambda c: c["impedance"].update(real=[6.0, float("inf"), 6.0, 6.0]),
    lambda c: c["impedance"].update(frequencies=[200.0, 500.0, 1000.0, 3000.0]),
    lambda c: c["metadata"].update(impedance_quantity="specific_acoustic_impedance"),
    lambda c: c["metadata"].update(failure_count=1),
    lambda c: c["metadata"].update(failures=[{"stage": "postprocess", "code": "missing_output"}]),
    lambda c: c["metadata"].update(partial_success=True),
])
def test_empty_null_nonfinite_wrong_shape_missing_frequency_and_postprocessing_outputs_fail(change):
    results = good_results()
    change(results["channels"][qual.W1])
    assert findings(results)


def test_frequency_axes_and_metadata_are_never_acoustic_evidence():
    results = {"channels": {"horn-throat": {"frequencies": [200.0], "spl_onaxis": [None]},
                           qual.W1: {"frequencies": [200.0], "impedance": {"real": [None], "imag": [None]}}}}
    assert findings(results)
    missing = good_results()
    del missing["channels"]["combined"]
    assert "channel combined is missing from the results" in findings(missing)
    envelope = good_results()
    envelope["metadata"] = {"failure_count": 1}
    assert "the result envelope reports solve/postprocessing failures" in findings(envelope)


@pytest.mark.parametrize("scenario", ["failure", "comparable", "different-drive", "distance", "no-cpu"])
def test_case_planning_skips_unsupported_engines_and_retains_real_solve_failures(tmp_path, monkeypatch, scenario):
    from server.contracts.solve_options import SolveOptions
    from server.jobs import runtime as runtime_module

    calls = []

    class Runtime:
        def __init__(self, store, **kwargs):
            self.store = store

        async def start(self):
            calls.append("start")

        async def shutdown(self):
            calls.append("shutdown")

        async def plan_imported(self, request):
            engine = request.options.engine
            return {"engine": None if engine == "bempp" else engine,
                    "reason": "imported geometry is unsupported", "code": "geometry_unsupported"}

        async def submit(self, request):
            calls.append(request.options.engine)
            if request.options.engine == "metal" and scenario == "failure":
                raise RuntimeError("real submission failure")
            return request.options.engine

        async def get_job(self, job_id):
            return {"status": "complete"}

        async def get_results(self, job_id):
            results = good_results()
            if job_id == "metal":
                results["channels"]["horn-throat"]["spl_on_axis"]["spl"][0] += 2
            return results

    engines = ["beat-cpu", "metal", "bempp"]
    if scenario == "no-cpu":
        engines.remove("beat-cpu")
    entries = {engine: {"notice": None, "transducer_channels": [], "request": SimpleNamespace(
        geometry=SimpleNamespace(drive_channels=[SimpleNamespace(id="horn-throat")], combine=None),
        options=SolveOptions(engine=engine, frequencies_hz=list(qual.FREQUENCIES_HZ),
            polar_config=dict(enabled_axes=["horizontal", "vertical"], angle_range=[-180, 180, 3])))} for engine in engines}
    if scenario == "distance":
        entries["metal"]["request"].options.polar_config.distance = 7.0
    if scenario == "different-drive":
        entries["metal"]["request"].geometry.drive_voltage_v = 1.0
    monkeypatch.setattr(runtime_module, "JobRuntime", Runtime)
    solved = asyncio.run(qual._solve(tmp_path, {"cases": {"one": {"requests": entries}}}, engines, 2))
    if scenario == "no-cpu":
        assert "unavailable" in solved["one/metal"]["comparison_skipped"]
        return
    assert solved["one/beat-cpu"]["status"] == "complete" and solved["one/beat-cpu"]["findings"] == []
    assert list(solved["one/beat-cpu"]["spectra"]) == ["horn-throat"]
    assert solved["one/bempp"]["status"] == "not-applicable"
    assert solved["one/bempp"]["reason"] == "imported geometry is unsupported"
    metal = solved["one/metal"]
    if scenario == "failure":
        assert metal["status"] == "failed" and "spectra" not in metal
        assert "real submission failure" in metal["findings"][0]
    elif scenario in {"different-drive", "distance"}:
        assert "excitation" in metal["comparison_skipped"]
        assert "difference_from_beat_cpu" not in metal
    else:
        assert metal["difference_from_beat_cpu"]["horn-throat"]["max_abs_spl_db"] == 2
    assert calls == ["start", "beat-cpu", "metal", "shutdown"]


@pytest.mark.parametrize("status", ["not-applicable", "unavailable", "failed"])
def test_required_engine_must_complete_every_case_and_program_owns_the_temporary_session(tmp_path, monkeypatch, status):
    from server.platform.temp_session import temporary_directory_root

    roots = []

    def inventory():
        roots.append(Path(temporary_directory_root()))
        assert roots[-1].is_dir()
        return {"beat-cpu": "available", "metal": "available"}

    async def solve(*args):
        return {"one/beat-cpu": {"status": "complete", "findings": []},
                "one/metal": {"status": status, "findings": []}}

    monkeypatch.setattr(qual, "geometry_phase", lambda path, extended=False: {"cases": {"one": {"inventory": {}, "requests": {}}}})
    monkeypatch.setattr(qual, "geometry_verdicts", lambda report: [])
    monkeypatch.setattr(qual, "available_engines", inventory)
    monkeypatch.setattr(qual, "_solve", solve)
    output = tmp_path / "evidence.json"
    assert qual.main(["--solve", "--require", "beat-cpu", "--require", "metal", "--json", str(output)]) == 1
    evidence = json.loads(output.read_text())
    assert evidence["verdict"] == "fail" and any("one/metal" in failure for failure in evidence["failures"])
    assert evidence["solves"]["one/metal"]["status"] == status
    assert not roots[0].exists()


def test_the_public_evidence_has_no_local_paths(report):
    text = repr(qual.public_report(report, None, []))
    assert "mesh_store_path" not in text and str(Path(report["cases"]["horn-only"]["record"]["mesh_store_path"]).parent) not in text


def test_the_harness_runs_only_as_a_program():
    source = Path(qual.__file__).read_text(encoding="utf-8")
    assert source.rstrip().endswith('if __name__ == "__main__":\n    raise SystemExit(main())')


@pytest.mark.skipif(os.environ.get("WG2_QUALIFY_ASSEMBLY") != "1", reason="needs BEAT and Metal runtimes; opt in with WG2_QUALIFY_ASSEMBLY=1")
def test_the_real_solve_qualification(tmp_path):
    assert qual.main(["--solve", "--require", "beat-cpu", "--require", "metal", "--json", str(tmp_path / "assembly.json")]) == 0

def test_acoustic_evidence_matches_identity_drive_and_frequency_and_wraps_phase():
    base = qual.spectra(good_results(), ["horn-throat", qual.W1], [qual.W1], "combined")
    base[qual.W1]["phase_deg"][1] = -179
    other = copy.deepcopy(base)
    other[qual.W1]["phase_deg"][1] = 179
    other[qual.W1]["real_ohm"][0] += 3
    other[qual.W1]["imag_ohm"][0] -= 4
    other["combined"]["spl_db"][2] -= 0.5
    delta = qual.compare_spectra(base, other)
    assert delta[qual.W1] == {"max_abs_spl_db": 0, "max_abs_phase_deg": 2, "max_abs_impedance_ohm": 5}
    assert delta["combined"]["max_abs_spl_db"] == 0.5
    assert "max_abs_impedance_ohm" not in delta["horn-throat"]
    assert qual.compare_spectra(base, qual.spectra(good_results(), ["horn-throat", qual.W1], [], "combined")) is None
    other["combined"]["hz"][0] += 1
    assert qual.compare_spectra(base, other) is None
    assert qual.compare_spectra(base, {}) is None

def test_spectra_per_unit_velocity_are_never_compared_with_spectra_per_unit_acceleration():
    def results(normalization):
        value = good_results()
        for name in ("horn-throat", qual.W1):
            value["channels"][name]["metadata"]["source_normalization"] = normalization
        value["channels"]["combined"]["metadata"]["derived_from_channels"] = [qual.W1, "horn-throat"]
        return qual.spectra(value, ["horn-throat", qual.W1], [qual.W1], "combined")

    velocity = results("native_rms_velocity")
    assert velocity["horn-throat"]["basis"] == "native_rms_velocity"
    assert velocity["combined"]["basis"] == "native_rms_velocity+native_rms_velocity"
    assert qual.compare_spectra(velocity, results("unit_normal_acceleration")) is None
    same = qual.compare_spectra(velocity, results("native_rms_velocity"))
    assert same["combined"] == {"max_abs_spl_db": 0, "max_abs_phase_deg": 0}

    odd = good_results()
    odd["channels"]["combined"]["metadata"]["derived_from_channels"] = ["combined", "absent", 7, ["x"]]
    assert "unknown" in qual.spectra(odd, [], [], "combined")["combined"]["basis"]  # a cycle or bad id never raises


def test_live_requests_are_comparable_only_with_the_same_drive_and_observations(report):
    for name, case in report["cases"].items():
        requests = case["requests"]
        cpu = requests["beat-cpu"]["request"]
        for engine in ("beat-metal", "metal"):
            assert qual.comparable(cpu, requests[engine]["request"]), (name, engine)
        if name == "controls":
            assert not qual.comparable(cpu, requests["bempp"]["request"])


#: A sketched diaphragm needs a mesher with the design diaphragm builder.
needs_diaphragm_mesher = pytest.mark.skipif(importlib.util.find_spec("hornlab_mesher.design_diaphragm") is None,
                                            reason="installed mesher predates sketched diaphragms")


def test_extended_cases_append_a_sketch_and_wired_drivers_and_keep_the_default_cases():
    from server.design.schema import AssemblyWiringGroup

    default = qual.cases()
    designs = qual.cases(extended=True)
    assert list(designs) == [*default, "sketched-diaphragm", "wired-lf"]
    assert {name: designs[name] for name in default} == default
    for dump in designs.values():
        DesignConfig.model_validate(dump)
    assert designs["sketched-diaphragm"]["assembly"]["woofers"][0]["shape"]["kind"] == "sketched"
    wired = designs["wired-lf"]["assembly"]
    assert set(wired["drivers"]) == {qual.W1, qual.W2} and wired["crossover"]["enabled"] is True
    assert AssemblyWiringGroup.model_validate(wired["wiring_groups"][0]).driver_ids() == [qual.W1, qual.W2]


def test_the_extended_geometry_phase_passes_and_reports_a_sketch_an_old_mesher_refuses(extended):
    failures = qual.geometry_verdicts(extended)
    if needs_diaphragm_mesher.args[0]:
        assert list(extended["refused"]) == ["sketched-diaphragm"]
        assert any(failure.startswith("sketched-diaphragm: the design did not compile") for failure in failures)
        failures = [failure for failure in failures if not failure.startswith("sketched-diaphragm:")]
    assert failures == []


def test_wired_drivers_reach_only_coupled_engines_with_their_network_and_crossover(extended):
    entry = extended["cases"]["wired-lf"]
    assert set(entry["requests"]) == set(qual.QUALIFIED_ENGINES)
    assert entry["requests"]["bempp"]["request"].geometry.wiring_groups[0].id == qual.N_LF
    for engine in qual.COUPLED_ENGINES:
        summary = entry["requests"][engine]
        geometry = summary["request"].geometry
        assert [group.id for group in geometry.wiring_groups] == [qual.N_LF]
        assert geometry.wiring_groups[0].driver_ids() == [qual.W1, qual.W2]
        assert summary["transducer_channels"] == [qual.W1, qual.W2] and summary["notice"] is None
        combine = geometry.combine.model_dump(mode="json")
        assert combine["members"] == [qual.G_LF, qual.G_HF]
        assert combine["channels"][qual.G_LF]["lp"]["fc_hz"] == 600 and combine["channels"][qual.G_HF]["hp"]["fc_hz"] == 600
        plan = summary["coupled_plan"]
        assert plan["preflight"] is None and plan["driver_ports"] == [f"voltage:{qual.W1}", f"voltage:{qual.W2}"]
        assert plan["channel_ports"] == {HF_RADIATOR_ID: [0], qual.W1: [1], qual.W2: [2]}


@needs_diaphragm_mesher
def test_a_sketched_diaphragm_keeps_its_signed_compiled_weights_in_every_request(extended):
    entry = extended["cases"]["sketched-diaphragm"]
    excitation = next(item for item in entry["record"]["excitations"] if item["id"] == qual.W1)
    assert excitation["motion"] == "axial" and excitation["patch_weights"][f"{qual.W1}/surround"] == -0.25
    assert set(entry["requests"]) == set(qual.QUALIFIED_ENGINES)
    for summary in entry["requests"].values():
        channels = {channel.id: channel for channel in summary["request"].geometry.drive_channels}
        assert channels[qual.W1].patch_weights == excitation["patch_weights"]
        assert channels[HF_RADIATOR_ID].patch_weights is None  # unit weights stay the default
        assert summary["transducer_channels"] == []


def _resend(entry, engine, **changes):
    summary = entry["requests"][engine]
    request = summary["request"]
    summary["request"] = request.model_copy(update={"geometry": request.geometry.model_copy(update=changes)})


def _signed(entry):
    record = entry["record"]
    entry["record"] = {**record, "excitations": [{**item, "patch_weights": dict.fromkeys(item["source_ids"], -1.0)}
                                                 for item in record["excitations"]]}


@pytest.mark.parametrize(("case", "change", "expected"), [
    ("wired-lf", lambda e: _resend(e, "metal", wiring_groups=[]), "wiring networks are not the design's"),
    ("wired-lf", lambda e: e["dump"]["assembly"]["wiring_groups"][0]["network"]["children"][0].update(value=0.002),
     "wiring networks are not the design's"),
    ("wired-lf", lambda e: e["dump"]["assembly"]["crossover"]["spec"]["channels"][qual.G_LF]["lp"].update(fc_hz=700),
     "not the design's crossover"),
    pytest.param("sketched-diaphragm", lambda e: e["dump"]["assembly"]["woofers"][0]["shape"]["diaphragm"]["drive"]["weights"].update(surround=0.25),
                 "differ from the sketch drive", marks=needs_diaphragm_mesher),
    ("horn-woofer", _signed, "patch weights"),
    pytest.param("sketched-diaphragm", lambda e: _resend(e, "beat-cpu", drive_channels=[
        channel.model_copy(update={"patch_weights": None}) for channel in e["requests"]["beat-cpu"]["request"].geometry.drive_channels]),
        "patch weights", marks=needs_diaphragm_mesher),
])
def test_each_extended_verdict_can_fail(extended, case, change, expected):
    broken = broken_copy(extended)
    change(broken["cases"][case])
    failures = qual.geometry_verdicts(broken)
    assert any(failure.startswith(case) and expected in failure for failure in failures), failures


@pytest.mark.parametrize("scenario", ["complete", "missing-network-impedance", "accepted-wiring", "engine-unavailable", "no-imports"])
def test_wired_networks_are_checked_and_compared_and_refused_engines_never_run(tmp_path, monkeypatch, scenario):
    from server.contracts.solve_options import SolveOptions
    from server.jobs import runtime as runtime_module

    calls = []

    class Runtime:
        def __init__(self, store, **kwargs):
            self.store = store

        async def start(self):
            calls.append("start")

        async def shutdown(self):
            calls.append("shutdown")

        async def plan_imported(self, request):
            calls.append(f"plan {request.options.engine}")
            if request.options.engine == "bempp" and scenario != "accepted-wiring":
                verdict = {"name": "bempp", "stage": "capability", "solves": False,
                           "code": "imported_feature_unsupported_by_engine",
                           "reason": "it does not implement coupled exterior transducers for imported geometry"}
                if scenario == "no-imports":
                    verdict.update(stage="declaration", code="imported_engine_unsupported", reason="no imports")
                if scenario == "engine-unavailable":
                    verdict.update(stage="availability", code="engine_unavailable", reason="missing library")
                return {"engine": None, "reason": "Wired woofers need a coupled engine", "engines": [verdict]}
            return {"engine": request.options.engine}

        async def submit(self, request):
            return request.options.engine

        async def get_job(self, job_id):
            return {"status": "complete"}

        async def get_results(self, job_id):
            results = good_results()
            network = copy.deepcopy(results["channels"][qual.W1])
            if job_id == "metal":
                network["impedance"]["real"][1] += 0.5
                if scenario == "missing-network-impedance":
                    del network["impedance"]
            results["channels"][qual.N_LF] = network
            return results

    geometry = SimpleNamespace(drive_channels=[SimpleNamespace(id="horn-throat"), SimpleNamespace(id=qual.W1)],
                               wiring_groups=[SimpleNamespace(id=qual.N_LF)], combine=SimpleNamespace(id="combined"))
    entries = {engine: {"notice": None, "transducer_channels": [qual.W1], "request": SimpleNamespace(
        geometry=geometry, options=SolveOptions(engine=engine, frequencies_hz=list(qual.FREQUENCIES_HZ),
            polar_config=dict(enabled_axes=["horizontal", "vertical"], angle_range=[-180, 180, 3])))}
        for engine in ("beat-cpu", "metal", "bempp")}
    report = {"cases": {"wired": {"requests": entries}}}
    monkeypatch.setattr(runtime_module, "JobRuntime", Runtime)
    solved = asyncio.run(qual._solve(tmp_path, report, ["beat-cpu", "metal", "bempp"], 2))
    assert calls == ["start", "plan beat-cpu", "plan metal", "plan bempp", "shutdown"]
    if scenario in ("accepted-wiring", "engine-unavailable"):
        assert "did not refuse" in solved["wired/bempp"]["findings"][0]
        return
    if scenario == "no-imports":
        assert solved["wired/bempp"]["status"] == "not-applicable"
        assert not solved["wired/bempp"].get("expected_refusal")
        return
    assert solved["wired/bempp"]["expected_refusal"]
    reference = solved["wired/beat-cpu"]["spectra"][qual.N_LF]
    assert reference["real_ohm"] == [6.0] * 4 and reference["imag_ohm"] == [1.0] * 4
    metal = solved["wired/metal"]
    if scenario == "complete":
        assert metal["difference_from_beat_cpu"][qual.N_LF]["max_abs_impedance_ohm"] == 0.5
        assert metal["difference_from_beat_cpu"][qual.W1]["max_abs_impedance_ohm"] == 0
    else:
        assert f"driver channel {qual.N_LF} lacks finite electrical impedance at every requested frequency" in metal["findings"]
        assert "spectra" not in metal


def test_the_extended_cases_are_opt_in(tmp_path, monkeypatch):
    seen = []

    def phase(path, extended=False):
        seen.append(extended)
        return {"cases": {}, "refused": {}}

    monkeypatch.setattr(qual, "geometry_phase", phase)
    monkeypatch.setattr(qual, "geometry_verdicts", lambda report: [])
    assert qual.main(["--json", str(tmp_path / "default.json")]) == 0
    assert qual.main(["--extended", "--json", str(tmp_path / "extended.json")]) == 0
    assert seen == [False, True]


def test_required_bempp_accepts_only_the_expected_wiring_refusal(tmp_path, monkeypatch):
    async def solve(*args):
        return {"wired-lf/bempp": {"status": "not-applicable", "expected_refusal": True, "findings": []}}

    monkeypatch.setattr(qual, "geometry_phase", lambda path, extended: {"cases": {"wired-lf": {"inventory": {}, "requests": {}}}})
    monkeypatch.setattr(qual, "geometry_verdicts", lambda report: [])
    monkeypatch.setattr(qual, "available_engines", lambda: {"bempp": "available"})
    monkeypatch.setattr(qual, "_solve", solve)
    assert qual.main(["--extended", "--solve", "--require", "bempp", "--json", str(tmp_path / "report.json")]) == 0

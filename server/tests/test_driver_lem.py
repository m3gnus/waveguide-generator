"""Driver LEM seam: unit conversion, z_self math, and voltage scaling."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from pydantic import ValidationError

from server.jobs.models import DriveChannel, DriverSpec, SolveRequest
from server.solver.driver_lem import (
    DriverMassLimitError,
    channel_drive_scaling,
    source_area_warning,
    hornlab_driver,
    one_way_peak_excursion_mm,
    rear_air_load,
    rear_air_mass_kg,
    self_impedance_from_surface_average,
    validate_driver_mass,
)


def _spec(**overrides: object) -> DriverSpec:
    base: dict[str, object] = {
        "sd_cm2": 210.0,
        "bl_t_m": 10.5,
        "re_ohm": 5.3,
        "le_mh": 0.5,
        "mmd_g": 12.0,
        "cms_m_per_n": 4.0e-4,
        "rms_kg_per_s": 1.2,
    }
    base.update(overrides)
    return DriverSpec.model_validate(base)


def test_hornresp_units_convert_to_si() -> None:
    driver = hornlab_driver(_spec(vas_l=20.0, cms_m_per_n=None))
    assert driver.Sd == pytest.approx(0.021)
    assert driver.Le == pytest.approx(5.0e-4)
    assert driver.Mmd == pytest.approx(0.012)
    assert driver.Vas == pytest.approx(0.020)
    assert driver.Re == pytest.approx(5.3)
    derived = driver.derive()
    assert derived.Cms is not None and derived.Fs is not None


def test_semi_inductance_pair_reaches_hornlab_sim_in_henries() -> None:
    """Le2 is on the wire in mH like Le; hornlab-sim's LR-2 branch is SI."""

    driver = hornlab_driver(_spec(le2_mh=1.4, re2_ohm=8.0))

    assert driver.le2_h == pytest.approx(1.4e-3)
    assert driver.re2_ohm == pytest.approx(8.0)
    # It is genuinely in the impedance, not just carried: the LR-2 branch adds
    # resistance where the plain Re+jwLe model has none.
    omega = np.array([2.0 * np.pi * 2_000.0])
    with_lr2 = driver.derive().blocked_electrical_impedance(omega)
    without = hornlab_driver(_spec()).derive().blocked_electrical_impedance(omega)
    assert with_lr2.real[0] > without.real[0]


def test_semi_inductance_defaults_to_the_legacy_plain_le_model() -> None:
    driver = hornlab_driver(_spec())
    assert driver.le2_h is None
    assert driver.re2_ohm is None


def test_spec_refuses_half_a_semi_inductance_pair() -> None:
    """hornlab-sim raises on a half-stated pair at solve time; the wire turns
    that into a 422 that names the missing field."""

    with pytest.raises(ValidationError, match="both le2_mh and re2_ohm"):
        _spec(le2_mh=1.4)
    with pytest.raises(ValidationError, match="both le2_mh and re2_ohm"):
        _spec(re2_ohm=8.0)


def test_source_area_warning_names_the_driver_count_a_patch_implies() -> None:
    """A patch holding two cones while count says one radiates half the volume
    velocity it should -- about 6 dB down, with the shape still looking right.

    Numbers are a reported three-way MF channel as solved: the ingest record's
    source-mf carries both cones (482.4 cm2, two connected components) while
    the spec said count=1.
    """

    warning = source_area_warning(482.4e-4, _spec(sd_cm2=220.0, count=1))

    assert warning is not None
    assert "2.19x" in warning
    assert "set count=2" in warning
    # Correcting the count silences it: 2 x 220 vs a 482 cm2 patch is the
    # ordinary geometric-versus-effective gap, not a missing driver.
    assert source_area_warning(482.4e-4, _spec(sd_cm2=220.0, count=2)) is None


def test_source_area_warning_stays_quiet_on_legitimate_area_mismatches() -> None:
    """Only an oversized patch is a missing driver. The two other real shapes
    from the same run must not cry wolf."""

    # A cone's geometric surface always exceeds its effective piston area.
    assert source_area_warning(641.8e-4, _spec(sd_cm2=552.0)) is None
    # A 45 mm compression diaphragm on a 1" throat: a 3:1 area step is exactly
    # right, because volume velocity is what crosses the junction.
    assert source_area_warning(5.1e-4, _spec(sd_cm2=16.0)) is None


def test_spec_requires_exactly_one_mass_and_one_stiffness() -> None:
    with pytest.raises(ValidationError, match="exactly one of mmd_g or mms_g"):
        _spec(mms_g=13.0)
    with pytest.raises(ValidationError, match="cms_m_per_n, vas_l, or fs_hz"):
        _spec(cms_m_per_n=None)


def test_driver_requires_single_source_normal_channel() -> None:
    with pytest.raises(ValidationError, match="single-source channel"):
        DriveChannel.model_validate(
            {
                "id": "pair",
                "source_ids": ["a", "b"],
                "driver": _spec().model_dump(mode="json", exclude_none=True),
            }
        )
    with pytest.raises(ValidationError, match="normal source motion"):
        DriveChannel.model_validate(
            {
                "id": "ax",
                "source_ids": ["a"],
                "motion": "axial",
                "driver": _spec().model_dump(mode="json", exclude_none=True),
            }
        )


def test_self_impedance_matches_the_addin_seam_by_hand() -> None:
    # z_self_eng = conj(-jω·⟨p⟩_raw)/S at 100 Hz, ⟨p⟩ = 2+1j, S = 0.01 m²:
    # -j·(2+1j) = 1-2j; ×ω; conjugate; /S.
    omega = 2.0 * np.pi * 100.0
    z = self_impedance_from_surface_average(
        np.asarray([100.0]), np.asarray([2.0 + 1.0j]), 0.01
    )
    expected = np.conjugate(omega * (1.0 - 2.0j)) / 0.01
    assert z[0] == pytest.approx(expected)


@pytest.mark.parametrize("surface_average", [False, True])
def test_result_basis_drives_numerically_identical_lem_output(surface_average):
    from types import SimpleNamespace
    from server.solver.imported_channels import apply_channel_driver, normalize_prescribed_result

    outputs = []
    frequencies = np.asarray([100., 1000.])
    for normalization in ("acceleration_legacy", "rms_velocity"):
        request = SolveRequest.model_validate({"geometry": {
            "type": "imported", "ingest_id": "wgi_" + "0" * 26,
            "manifest_sha256": "sha256:" + "1" * 64, "artifact_sha256": "sha256:" + "2" * 64,
            "excitation_normalization": normalization,
            "drive_channels": [{"id": "driver", "source_ids": ["source-c"], "driver": _spec()}],
        }, "options": {"frequencies_hz": frequencies.tolist()}})
        result = SimpleNamespace(frequencies_hz=frequencies,
                                 pressure_complex=np.full((2, 1, 1), 0.02 + 0.01j),
                                 impedance=np.full(2, 0.01 + 0.02j))
        if surface_average:
            result.surface_pressure_avg = {103: result.impedance.copy()}
        normalize_prescribed_result(result, request.geometry)
        payload = apply_channel_driver(request.geometry.drive_channels[0], result,
            {"sources": [{"id": "source-c", "observed": {"total_area_mm2": 21000.}}]},
            {"source-c": 103}, drive_voltage_v=2.83, rg_ohm=0.)
        outputs.append((result, payload))
    np.testing.assert_allclose(outputs[1][0].pressure_complex, outputs[0][0].pressure_complex, rtol=1e-14)
    for key in ("real", "imaginary"):
        np.testing.assert_allclose(outputs[1][1]["electrical_impedance_ohm"][key],
                                   outputs[0][1]["electrical_impedance_ohm"][key], rtol=1e-14)


def test_channel_scaling_produces_electrical_picture_and_warnings() -> None:
    freqs = np.geomspace(20.0, 2_000.0, 48)
    p_avg = np.full(freqs.size, 0.1 + 0.05j, dtype=np.complex128)
    scale_raw, payload = channel_drive_scaling(
        freqs,
        p_avg,
        0.021,
        _spec(xmax_mm=0.001),
        drive_voltage_v=2.83,
        rg_ohm=0.0,
    )
    assert scale_raw.shape == freqs.shape
    assert np.all(np.isfinite(scale_raw))
    electrical = payload["electrical_impedance_ohm"]
    z = np.asarray(electrical["real"]) + 1j * np.asarray(electrical["imaginary"])
    # Off resonance the input impedance approaches the voice coil; at the
    # resonance the motional term dominates and the magnitude peaks well
    # above Re.
    assert z.real.min() >= 5.3 * 0.9
    assert np.abs(z).max() > 2.0 * 5.3
    # The deliberately tiny Xmax must surface as a warning, never silently.
    assert any("exceeds Xmax" in warning for warning in payload["warnings"])
    assert payload["cone_excursion_mm"]["peak_mm"] > 0.001
    assert payload["cone_excursion_mm"]["quantity"] == "one_way_peak_displacement"


def test_driver_label_passes_through_to_the_metadata_payload() -> None:
    freqs = np.geomspace(20.0, 2_000.0, 8)
    p_avg = np.full(freqs.size, 0.1 + 0.05j, dtype=np.complex128)
    _scale_raw, payload = channel_drive_scaling(
        freqs,
        p_avg,
        0.021,
        _spec(label="  Acme 12ND  "),
        drive_voltage_v=2.83,
        rg_ohm=0.0,
    )
    assert payload["label"] == "Acme 12ND"
    assert payload["spec"]["label"] == "Acme 12ND"


def test_driver_label_defaults_to_none_and_strips_blank_to_none() -> None:
    assert _spec().label is None
    assert _spec(label="   ").label is None


@pytest.mark.parametrize("fraction", [0.2, 0.3 - 1e-6, 0.3 + 1e-6, 0.49])
def test_radiation_mass_warning_uses_the_coupling_threshold(fraction) -> None:
    from hornlab_sim.methods import driver_coupling, radiation_impedance

    driver = hornlab_driver(_spec(mmd_g=None, mms_g=100.0))
    _, correction, _ = driver_coupling._effective_mmd(
        driver, driver.derive(), radiation_impedance.RHO_AIR
    )
    spec = _spec(mmd_g=None, mms_g=correction * 1000 / fraction)
    validate_driver_mass(spec)
    _, payload = channel_drive_scaling(
        np.array([100.0]), np.array([0.1 + 0.05j]), 0.021,
        spec, drive_voltage_v=2.83, rg_ohm=0.0,
    )
    assert payload["mmd_correction_g"] == pytest.approx(correction * 1000)
    warnings = [message for message in payload["warnings"] if "radiation mass" in message]
    assert bool(warnings) == (fraction > driver_coupling.MMD_CORRECTION_WARN)


def test_exact_radiation_mass_warning_boundary_is_accepted_without_warning(monkeypatch) -> None:
    from hornlab_sim.methods import driver_coupling

    solve = driver_coupling.coupled_direct_radiator_response

    def at_boundary(*args, **kwargs):
        result = solve(*args, **kwargs)
        return replace(result, diagnostics={
            **result.diagnostics,
            "mmd_correction_fraction": driver_coupling.MMD_CORRECTION_WARN,
        })

    monkeypatch.setattr(driver_coupling, "coupled_direct_radiator_response", at_boundary)
    _, payload = channel_drive_scaling(
        np.array([100.0]), np.array([0j]), 0.021,
        _spec(mmd_g=None, mms_g=10.0), drive_voltage_v=2.83, rg_ohm=0.0,
    )
    assert not any("radiation mass" in warning for warning in payload["warnings"])


def test_mass_preflight_logs_and_skips_a_missing_private_helper(monkeypatch, caplog) -> None:
    from hornlab_sim.methods import driver_coupling

    monkeypatch.delattr(driver_coupling, "_effective_mmd")
    validate_driver_mass(_spec(mmd_g=None, mms_g=1.0))
    assert "Driver mass preflight unavailable" in caplog.text
    assert "solve-time mass check still applies" in caplog.text


@pytest.mark.parametrize("origin", ["derive", "helper"])
def test_mass_preflight_preserves_unrelated_validation_errors(monkeypatch, origin) -> None:
    from hornlab_sim.methods import driver, driver_coupling

    error = ValueError("driver.Sd must be positive finite")

    def fail(*args, **kwargs):
        raise error

    if origin == "derive":
        monkeypatch.setattr(driver.Driver, "derive", fail)
    else:
        monkeypatch.setattr(driver_coupling, "_effective_mmd", fail)
    with pytest.raises(ValueError) as caught:
        validate_driver_mass(_spec())
    assert caught.value is error
    assert not isinstance(caught.value, DriverMassLimitError)


@pytest.mark.parametrize("count", [1, 2])
def test_mass_refusal_is_load_independent_and_actionable(count) -> None:
    spec = _spec(mmd_g=None, mms_g=1.0, count=count)
    with pytest.raises(DriverMassLimitError, match="exceeds 50%.*Verify Sd in cm2.*Mmd"):
        validate_driver_mass(spec)
    with pytest.raises(DriverMassLimitError, match="exceeds 50%.*Verify Sd in cm2.*Mmd"):
        channel_drive_scaling(
            np.array([100.0]), np.array([0j]), 0.021,
            spec, drive_voltage_v=2.83, rg_ohm=0.0,
        )
    validate_driver_mass(_spec(mmd_g=1.0, count=count))


def test_excursion_converts_rms_phasor_magnitude_to_one_way_peak_mm() -> None:
    converted = one_way_peak_excursion_mm(np.asarray([0.001, 0.002]))

    assert converted == pytest.approx([np.sqrt(2.0), 2.0 * np.sqrt(2.0)])


def test_scaling_is_the_conjugated_engineering_acceleration() -> None:
    freqs = np.asarray([100.0, 400.0])
    p_avg = np.asarray([0.2 + 0.1j, 0.15 + 0.02j])
    area = 0.021
    spec = _spec()
    scale_raw, _payload = channel_drive_scaling(
        freqs, p_avg, area, spec, drive_voltage_v=2.83, rg_ohm=0.0
    )
    from hornlab_sim.methods import driver_coupling

    coupled = driver_coupling.coupled_direct_radiator_response(
        freqs,
        driver=hornlab_driver(spec),
        z_self=self_impedance_from_surface_average(freqs, p_avg, area) + rear_air_load(freqs, spec),
        drive_voltage_v=2.83,
        rg_ohm=0.0,
    )
    expected_eng = 1j * 2.0 * np.pi * freqs * coupled.cone_volume_velocity / area
    assert np.allclose(scale_raw, np.conjugate(expected_eng))


def test_driver_sheet_air_constants_are_the_driver_solves(monkeypatch) -> None:
    """The T/S sheet's derived Cms/Qes/air mass must use the rho and c this solve runs at.

    `frontend/src/design/driverDerived.ts` cannot ask the server for them on every
    keystroke, so it types them. `driverDerived.test.ts` holds what it computes to
    rho 1.2041 and c 343; this binds the real call to hold the coupled solve to the
    same two numbers. Change them together.
    """
    import inspect

    from hornlab_sim.methods import driver_coupling

    original = driver_coupling.coupled_direct_radiator_response
    seen: dict[str, float] = {}

    def spy(*args, **kwargs):
        bound = inspect.signature(original).bind(*args, **kwargs)
        bound.apply_defaults()
        seen["rho"] = float(bound.arguments["rho"])
        seen["c"] = float(bound.arguments["c"])
        return original(*args, **kwargs)

    monkeypatch.setattr(driver_coupling, "coupled_direct_radiator_response", spy)
    freqs = np.geomspace(20.0, 2_000.0, 8)
    channel_drive_scaling(
        freqs, np.full(freqs.size, 0.1 + 0.05j), 0.021, _spec(),
        drive_voltage_v=2.83, rg_ohm=0.0,
    )

    assert seen == {"rho": pytest.approx(1.2041, rel=1e-12), "c": pytest.approx(343.0, rel=1e-12)}


def piston_air_mass_kg(area_m2, frequencies_hz):
    """One side of a baffled piston, from the defining integral (Rayleigh) instead of production's Struve function."""
    x, weight = np.polynomial.legendre.leggauss(80)
    x, weight = (x + 1) * np.pi / 4, weight * np.pi / 4
    k2a = 4 * np.pi * np.asarray(frequencies_hz) / 343.0 * np.sqrt(area_m2 / np.pi)
    integral = (np.sin(k2a[:, None] * np.cos(x)) * np.sin(x) ** 2) @ weight / k2a
    return 8.0 * 1.2041 * (area_m2 / np.pi) ** 1.5 * integral


def _resonance_hz(spec):
    """Impedance peak of a driver whose front carries a baffled piston's low-frequency air mass."""
    freqs = np.linspace(20.0, 90.0, 7001)
    sd = spec.sd_cm2 * 1.0e-4
    area = sd * spec.count
    front_kg = 8.0 / 3.0 * 1.2041 * (sd / np.pi) ** 1.5
    # Raw solver pressure of an acoustic mass M: z_eng = j w M, and z_eng = conj(-j w p) / S.
    p_avg = np.full(freqs.size, front_kg / (spec.count * sd ** 2) * area, dtype=complex)
    _, payload = channel_drive_scaling(freqs, p_avg, area, spec, drive_voltage_v=2.83, rg_ohm=0.0)
    z = payload["electrical_impedance_ohm"]
    return freqs[np.argmax(np.hypot(z["real"], z["imaginary"]))]


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("sd_cm2,mms_g,fs", [(530.0, 60.0, 45.0), (210.0, 20.0, 40.0)])
def test_driver_on_a_baffle_resonates_at_its_datasheet_frequency(count, sd_cm2, mms_g, fs) -> None:
    sheet = dict(sd_cm2=sd_cm2, le_mh=0.0, cms_m_per_n=None, rms_kg_per_s=None, fs_hz=fs, qms=5.0, count=count)
    assert _resonance_hz(_spec(**sheet, mmd_g=None, mms_g=mms_g)) == pytest.approx(fs, abs=0.02)


def test_the_air_behind_the_cone_is_there_in_a_sealed_box_too() -> None:
    sd, mms, fs, volume = 0.053, 0.060, 45.0, 0.040
    spec = _spec(sd_cm2=530.0, le_mh=0.0, cms_m_per_n=None, rms_kg_per_s=None, fs_hz=fs, qms=5.0,
                 mmd_g=None, mms_g=60.0, rear_volume_l=40.0)
    stiffness = (2 * np.pi * fs) ** 2 * mms + 1.2041 * 343.0 ** 2 * sd ** 2 / volume
    assert _resonance_hz(spec) == pytest.approx(np.sqrt(stiffness / mms) / (2 * np.pi), rel=1e-3)


def test_the_air_behind_the_cone_fades_above_ka_1() -> None:
    spec = _spec()
    radius = np.sqrt(0.021 / np.pi)
    ka = np.array([0.01, 2.0, 20.0])
    mass = rear_air_mass_kg(ka * 343.0 / (2 * np.pi * radius), spec)
    assert mass[0] == pytest.approx(8.0 / 3.0 * 1.2041 * radius ** 3, rel=1e-4)
    # Tabulated Struve value H1(4) = 1.0697; X1(4) = 2 H1(4) / 4 against its low-frequency line 8 ka / 3 pi.
    assert mass[1] / mass[0] == pytest.approx(1.0697 / 2 / (16 / (3 * np.pi)), rel=1e-3)
    assert mass[2] < 0.01 * mass[0]

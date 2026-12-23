"""Voltage-driven driver coupling for imported drive channels.

Ports the Fusion add-in's proven seams onto WG's solve path, using the
pinned ``hornlab-sim`` for the lumped physics:

- z_self from the channel's area-weighted surface pressure:
  ``z_self_eng = conj(-jω·⟨p⟩_solver) / S`` (the add-in's
  ``_solver_surface_avg_to_self_impedance``). ``S`` is the source's full
  physical area — symmetry images move with the source, and ⟨p⟩ from a
  symmetry-reduced solve equals the full-domain average.
- The solve loads the front of the cone only. ``rear_air_load`` adds the air
  that moves along behind it, which the Mms -> Mmd rule took off both faces.
- Basis scaling in the result's declared excitation basis (legacy acceleration):
  ``p_V = (jω·U/S)·p_basis`` (using velocity here was the historical
  −6 dB/oct + −90° bug recorded in the add-in's July 2026 implementation
  history).

Convention boundary: ``hornlab_sim`` speaks engineering ``e^{+jωt}``;
solver fields are ``e^{-iωt}``. Engineering scale factors are applied to
raw fields as complex conjugates — the same single-boundary rule as
``server/solver/combine.py``.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np
from scipy.special import struve

from hornlab_sim.methods import driver, driver_coupling, radiation_impedance
from hornlab_sim.methods.driver_coupling import MMD_CORRECTION_WARN

from server.contracts.conventions import engineering_to_solver, solver_to_engineering
from server.contracts import DriverSpec
from .excitation_basis import pressure_per_velocity_scale

logger = logging.getLogger(__name__)


class DriverMassLimitError(ValueError):
    """The pinned coupling model refused the free-air mass correction."""


def hornlab_driver(spec: DriverSpec) -> driver.Driver:
    """Convert the Hornresp-unit wire spec into hornlab-sim's SI ``Driver``."""

    return driver.Driver(
        Sd=spec.sd_cm2 * 1.0e-4,
        Bl=spec.bl_t_m,
        Re=spec.re_ohm,
        Le=spec.le_mh * 1.0e-3,
        le2_h=spec.le2_mh * 1.0e-3 if spec.le2_mh is not None else None,
        re2_ohm=spec.re2_ohm,
        Mmd=spec.mmd_g * 1.0e-3 if spec.mmd_g is not None else None,
        Mms=spec.mms_g * 1.0e-3 if spec.mms_g is not None else None,
        Cms=spec.cms_m_per_n,
        Vas=spec.vas_l * 1.0e-3 if spec.vas_l is not None else None,
        Fs=spec.fs_hz,
        Rms=spec.rms_kg_per_s,
        Qms=spec.qms,
        n_drivers=spec.count,
    )


def self_impedance_from_surface_average(
    frequencies_hz: np.ndarray,
    surface_pressure_avg_raw: np.ndarray,
    area_m2: float,
    *, excitation_normalization: str = "acceleration_legacy",
) -> np.ndarray:
    """Engineering acoustic self-impedance from the raw solver ⟨p⟩ array."""

    raw = np.asarray(surface_pressure_avg_raw, dtype=np.complex128).reshape(-1)
    scale = pressure_per_velocity_scale(frequencies_hz, excitation_normalization)
    return solver_to_engineering(scale * raw) / float(area_m2)


def rear_air_mass_kg(frequencies_hz: np.ndarray, spec: DriverSpec) -> np.ndarray:
    """Air moving with the back of one cone, per frequency.

    The reactance of a baffled piston, ``rho c Sd X1(2ka)`` with ``X1(z) = 2 H1(z)/z`` (Beranek). At low
    frequencies it is one face of the free-air radiation mass; above ka = 1 it fades.
    """

    area = spec.sd_cm2 * 1.0e-4
    rho, c = radiation_impedance.RHO_AIR, radiation_impedance.C_AIR
    omega = 2.0 * np.pi * np.asarray(frequencies_hz, dtype=np.float64)
    z = 2.0 * omega / c * math.sqrt(area / math.pi)
    return rho * c * area * 2.0 * struve(1, z) / (z * omega)


def rear_air_load(frequencies_hz: np.ndarray, spec: DriverSpec) -> np.ndarray:
    """Engineering acoustic impedance of that air, for all of the channel's cones together.

    It is there in the open and in a sealed box, whose compliance is separate.
    """

    omega = 2.0 * np.pi * np.asarray(frequencies_hz, dtype=np.float64)
    return 1j * omega * rear_air_mass_kg(frequencies_hz, spec) / (spec.count * (spec.sd_cm2 * 1.0e-4) ** 2)


def validate_driver_mass(spec: DriverSpec) -> None:
    """Check mass before meshing with the pinned coupling model's own guard.

    Free-air mass depends on Sd/Mms and air density, not the solved load.
    hornlab-sim currently exposes this check only through its private helper.
    """

    effective_mmd = getattr(driver_coupling, "_effective_mmd", None)
    if not callable(effective_mmd):
        logger.warning(
            "Driver mass preflight unavailable: hornlab-sim _effective_mmd is missing; "
            "the solve-time mass check still applies"
        )
        return
    driver = hornlab_driver(spec)
    try:
        effective_mmd(
            driver, driver.derive(), radiation_impedance.RHO_AIR
        )
    except ValueError as exc:
        # The pinned helper has no typed exception for its mass-limit guard.
        if not str(exc).startswith("Mms free-air radiation-mass correction exceeds "):
            raise
        raise DriverMassLimitError(
            f"{exc}. Verify Sd in cm2 and Mms in grams against the driver "
            "datasheet, or supply the manufacturer's Mmd instead of Mms."
        ) from exc


def radiation_mass_warning(correction_kg: float, fraction: float) -> str | None:
    """Warn above hornlab-sim's accepted radiation-mass correction share."""

    if fraction > MMD_CORRECTION_WARN:
        return (
            f"Mms was converted to Mmd by subtracting {correction_kg * 1.0e3:.3f} g "
            f"of free-air radiation mass ({fraction:.1%} of Mms); "
            "verify Sd/Mms against the driver datasheet"
        )
    return None


def one_way_peak_excursion_mm(cone_excursion_m: np.ndarray) -> np.ndarray:
    """Convert an RMS displacement phasor magnitude to one-way peak millimetres.

    ``hornlab-sim`` solves from an RMS generator voltage, so the displacement
    magnitude it returns is RMS too. Driver Xmax is a one-way peak rating;
    comparing the two without this conversion overstates headroom by sqrt(2).
    """

    return np.asarray(cone_excursion_m, dtype=np.float64) * (1.0e3 * np.sqrt(2.0))


#: Below this the patch is simply bigger than the driver's effective piston
#: area -- a cone's geometric surface always is -- and nothing is wrong.
_AREA_RATIO_WARN = 1.5
#: How close the ratio must sit to a whole number before the warning dares
#: name a count. Wide enough to survive the geometric-versus-effective gap.
_AREA_RATIO_INTEGER_TOLERANCE = 0.3


def source_area_warning(area_m2: float, spec: DriverSpec) -> str | None:
    """Warn when a patch is too large for the drivers declared to fill it.

    The solved cone volume velocity is spread over the whole source patch
    (``scale = jw*U/S``), so a channel whose patch actually holds two drivers
    while ``count`` says one radiates half the volume velocity it should --
    about 6 dB down, silently, with a response shape that still looks right.
    Nothing else in the pipeline compares the two areas: the ingest record's
    area is checked against the *mesh*, never against the driver.

    Only an oversized patch is reported. A patch smaller than ``count * Sd``
    is the ordinary compression-driver case -- a 45 mm diaphragm feeding a
    1" throat is a 3:1 area ratio and entirely correct, because acoustic
    impedance is ``p/U`` and volume velocity is what crosses the junction.
    """

    sd_m2 = spec.sd_cm2 * 1.0e-4 * spec.count
    if sd_m2 <= 0.0:
        return None
    ratio = float(area_m2) / sd_m2
    if not math.isfinite(ratio) or ratio < _AREA_RATIO_WARN:
        return None
    suggestion = ""
    implied = round(ratio * spec.count)
    if (
        implied > spec.count
        and abs(ratio - implied / spec.count) <= _AREA_RATIO_INTEGER_TOLERANCE
    ):
        suggestion = f"; if this channel drives {implied} drivers, set count={implied}"
    return (
        f"source patch area {area_m2 * 1.0e4:.0f} cm2 is {ratio:.2f}x the modelled "
        f"radiating area (count {spec.count} x Sd {spec.sd_cm2:g} cm2), so the "
        f"solved volume velocity is spread over more area than the drivers fill"
        f"{suggestion}"
    )


def channel_drive_scaling(
    frequencies_hz: np.ndarray,
    surface_pressure_avg_raw: np.ndarray,
    area_m2: float,
    spec: DriverSpec,
    *,
    drive_voltage_v: float,
    rg_ohm: float,
    excitation_normalization: str = "acceleration_legacy",
) -> tuple[np.ndarray, dict[str, Any]]:
    """Solve the coupled driver and return the raw-field scale + metadata.

    The returned array multiplies the channel's raw fields in their stated basis;
    the payload records the electrical picture for the metadata
    contract (impedance in ohms, peak excursion, applied voltage).
    """

    frequencies = np.asarray(frequencies_hz, dtype=np.float64).reshape(-1)
    validate_driver_mass(spec)
    if float(area_m2) <= 0.0 or not np.isfinite(float(area_m2)):
        raise ValueError("driver coupling requires a positive finite source area")
    z_self = self_impedance_from_surface_average(
        frequencies, surface_pressure_avg_raw, area_m2,
        excitation_normalization=excitation_normalization,
    )
    driver = hornlab_driver(spec)
    coupled = driver_coupling.coupled_direct_radiator_response(
        frequencies,
        driver=driver,
        z_self=z_self + rear_air_load(frequencies, spec),
        rear_chamber_volume_m3=(
            spec.rear_volume_l * 1.0e-3 if spec.rear_volume_l is not None else None
        ),
        drive_voltage_v=drive_voltage_v,
        rg_ohm=rg_ohm,
    )
    # Convert cone velocity to the same basis as the retained pressure fields.
    basis_scale = pressure_per_velocity_scale(frequencies, excitation_normalization)
    scale_eng = np.conjugate(basis_scale) * coupled.cone_volume_velocity / float(area_m2)
    scale_raw = engineering_to_solver(scale_eng)

    excursion_mm = one_way_peak_excursion_mm(coupled.cone_excursion_m)
    peak_excursion_mm = float(np.max(excursion_mm)) if excursion_mm.size else 0.0
    warnings: list[str] = []
    area_warning = source_area_warning(float(area_m2), spec)
    if area_warning is not None:
        warnings.append(area_warning)
    if spec.xmax_mm is not None and peak_excursion_mm > spec.xmax_mm:
        warnings.append(
            f"peak cone excursion {peak_excursion_mm:.2f} mm exceeds Xmax "
            f"{spec.xmax_mm:g} mm at {drive_voltage_v:g} V"
        )
    mmd_correction_g = coupled.mmd_correction_kg * 1.0e3
    mass_warning = radiation_mass_warning(
        coupled.mmd_correction_kg, coupled.diagnostics["mmd_correction_fraction"]
    )
    if mass_warning is not None:
        warnings.append(mass_warning)
    payload: dict[str, Any] = {
        "drive_voltage_v": float(drive_voltage_v),
        "rg_ohm": float(rg_ohm),
        "label": spec.label,
        "spec": spec.model_dump(mode="json", exclude_none=True),
        "electrical_impedance_ohm": {
            "frequencies": frequencies.tolist(),
            "real": coupled.electrical_input_impedance.real.tolist(),
            "imaginary": coupled.electrical_input_impedance.imag.tolist(),
        },
        "cone_excursion_mm": {
            "frequencies": frequencies.tolist(),
            "peak_mm": peak_excursion_mm,
            "values": excursion_mm.tolist(),
            "quantity": "one_way_peak_displacement",
        },
        "mmd_correction_g": float(mmd_correction_g),
        "warnings": warnings,
        "scale_convention": (
            "engineering U/S velocity scale applied to exp(+ikr) "
            "solver fields as complex conjugates"
            if excitation_normalization == "rms_velocity" else
            "engineering jw*U/S acceleration scale applied to exp(+ikr) "
            "solver fields as complex conjugates"
        ),
    }
    return scale_raw, payload

"""Directivity index is one solid-angle-weighted power ratio, not H/V curves."""

from __future__ import annotations

import math

import numpy as np
import pytest

from server.solver.directivity_index import calculate_di_from_spherical_grid


def test_uniform_full_sphere_has_zero_di() -> None:
    theta = [0.0, 30.0, 90.0, 180.0]
    phi = [-180.0, -140.0, -10.0, 100.0]
    levels = np.full((2, len(theta), len(phi)), 37.5)

    assert calculate_di_from_spherical_grid(theta, phi, levels) == pytest.approx([0.0, 0.0])


def test_uniform_infinite_baffle_hemisphere_has_three_db_di() -> None:
    theta = [0.0, 30.0, 90.0]
    phi = [0.0, 90.0, 180.0, 270.0]
    levels = np.zeros((1, len(theta), len(phi)))

    assert calculate_di_from_spherical_grid(theta, phi, levels, hemisphere=True) == pytest.approx(
        [10.0 * math.log10(2.0)]
    )


def test_spherical_grid_uses_periodic_phi_cell_widths() -> None:
    theta = [0.0, 90.0, 180.0]
    phi = [0.0, 30.0, 180.0, 300.0]
    # One 20 dB notch per frequency, in the equatorial band (45 to 135 degrees,
    # sqrt(2)/2 of the sphere). The cell centred at zero spans -30 to 15 degrees
    # and the 30-degree cell 15 to 105, exactly the quarter of azimuth an
    # unweighted sample average would give both.
    grid = np.zeros((2, len(theta), len(phi)))
    grid[0, 1, 0] = -20.0
    grid[1, 1, 1] = -20.0

    assert calculate_di_from_spherical_grid(theta, phi, grid) == pytest.approx(
        [-10.0 * math.log10(1.0 - 0.99 * math.sqrt(2.0) / 2.0 * width / 360.0) for width in (45.0, 90.0)]
    )


def test_spherical_di_matches_the_analytic_power_integral_at_any_gain() -> None:
    theta = [0.0, 45.0, 90.0, 135.0, 180.0]
    phi = [0.0, 90.0, 180.0, 270.0]
    grid = np.zeros((1, len(theta), len(phi)))
    grid[0, 1:, :] = np.asarray([[-2.0], [-8.0], [-14.0], [-20.0]])

    # Each ring stands for the solid angle between the midpoints around it.
    edges = np.deg2rad([0.0, 22.5, 67.5, 112.5, 157.5, 180.0])
    levels = [0.0, -2.0, -8.0, -14.0, -20.0]
    power = sum(
        (math.cos(low) - math.cos(high)) * 10.0 ** (level / 10.0)
        for low, high, level in zip(edges, edges[1:], levels)
    ) / 2.0
    expected = pytest.approx([-10.0 * math.log10(power)])
    assert calculate_di_from_spherical_grid(theta, phi, grid) == expected
    # DI is relative to the axis, so an absolute level changes nothing.
    assert calculate_di_from_spherical_grid(theta, phi, grid + 17.0) == expected

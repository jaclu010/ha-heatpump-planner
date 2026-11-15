"""core.solar: sun elevation vs astral, Haurwitz clear sky, Kasten–Czeplak."""

from __future__ import annotations

import numpy as np
import pytest

from custom_components.heatpump_planner.core.solar import ghi_clear_sky_hour, ghi_from_cloud, sun_elevation

# (lat, lon, ts, astral 2.2 elevation without refraction), computed once with astral.sun.elevation
ASTRAL = [
    (59.33, 18.07, 1794654000, 12.1719),
    (59.33, 18.07, 1782037800, 53.9425),
    (-33.9, 151.2, 1768010400, 78.0605),
    (65.6, 22.1, 1773987300, 9.5356),
    (0.0, 0.0, 1790164800, 88.0871),
]


@pytest.mark.parametrize(("lat", "lon", "ts", "expected"), ASTRAL)
def test_elevation_matches_astral(lat: float, lon: float, ts: int, expected: float) -> None:
    assert sun_elevation(np.array([ts]), lat, lon)[0] == pytest.approx(expected, abs=0.01)


def test_vectorised() -> None:
    ts = np.array([row[2] for row in ASTRAL[:2]])
    assert sun_elevation(ts, 59.33, 18.07) == pytest.approx([12.1719, 53.9425], abs=0.01)


def test_night_is_zero() -> None:
    midnight = np.array([1794610800.0])  # 2026-11-14 00:00 Stockholm
    assert ghi_clear_sky_hour(midnight, 59.33, 18.07)[0] == 0.0
    assert ghi_from_cloud(midnight, np.array([0.0]), 59.33, 18.07)[0] == 0.0


def test_clear_sky_noon_plausible() -> None:
    noon = np.array([1794654000.0 - 1800])  # 11:30Z..12:30Z hour mean around solar noon in November
    ghi = ghi_clear_sky_hour(noon, 59.33, 18.07)[0]
    assert 150 < ghi < 250
    summer = ghi_clear_sky_hour(np.array([1782037800.0]), 59.33, 18.07)[0]
    assert 700 < summer < 900


def test_kasten_czeplak_monotonic_and_missing_cloud() -> None:
    hour = np.full(11, 1782037800.0)
    cloud = np.linspace(0, 100, 11)
    ghi = ghi_from_cloud(hour, cloud, 59.33, 18.07)
    assert np.all(np.diff(ghi) < 0)
    assert ghi[-1] == pytest.approx(0.25 * ghi[0])
    missing = ghi_from_cloud(hour[:1], np.array([np.nan]), 59.33, 18.07)[0]
    assert missing == pytest.approx(ghi_from_cloud(hour[:1], np.array([50.0]), 59.33, 18.07)[0])

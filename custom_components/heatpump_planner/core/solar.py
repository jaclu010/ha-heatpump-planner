"""Sun elevation (numpy), Haurwitz clear-sky GHI and the Kasten–Czeplak cloud correction."""

from __future__ import annotations

import numpy as np

HOUR_SAMPLES_S = (450.0, 1350.0, 2250.0, 3150.0)  # +7.5, 22.5, 37.5, 52.5 min
MISSING_CLOUD_PCT = 50.0


def sun_elevation(ts: np.ndarray, lat: float, lon: float) -> np.ndarray:
    """Geometric sun elevation in degrees (no refraction) at UTC epoch seconds `ts`."""
    n = np.asarray(ts, dtype=float) / 86400.0 + 2440587.5 - 2451545.0
    mean_lon = np.radians((280.460 + 0.9856474 * n) % 360)
    anomaly = np.radians((357.528 + 0.9856003 * n) % 360)
    ecl_lon = mean_lon + np.radians(1.915) * np.sin(anomaly) + np.radians(0.020) * np.sin(2 * anomaly)
    eps = np.radians(23.439 - 4e-7 * n)
    dec = np.arcsin(np.sin(eps) * np.sin(ecl_lon))
    ra = np.arctan2(np.cos(eps) * np.sin(ecl_lon), np.cos(ecl_lon))
    hour_angle = np.radians(((18.697374558 + 24.06570982441908 * n) % 24) * 15 + lon) - ra
    phi = np.radians(lat)
    sin_el = np.sin(phi) * np.sin(dec) + np.cos(phi) * np.cos(dec) * np.cos(hour_angle)
    return np.degrees(np.arcsin(np.clip(sin_el, -1.0, 1.0)))


def _haurwitz(ts: np.ndarray, lat: float, lon: float) -> np.ndarray:
    cos_z = np.sin(np.radians(sun_elevation(ts, lat, lon)))
    safe = np.where(cos_z > 0, cos_z, 1.0)
    return np.where(cos_z > 0, 1098.0 * cos_z * np.exp(-0.059 / safe), 0.0)


def ghi_clear_sky_hour(hour_start: np.ndarray, lat: float, lon: float) -> np.ndarray:
    """Haurwitz clear-sky GHI (W/m²) averaged over [t, t+1h) from 4 samples."""
    t = np.asarray(hour_start, dtype=float)
    return np.mean([_haurwitz(t + off, lat, lon) for off in HOUR_SAMPLES_S], axis=0)


def ghi_from_cloud(hour_start: np.ndarray, cloud_pct: np.ndarray, lat: float, lon: float) -> np.ndarray:
    """Hour-mean GHI from cloud cover (%): GHI_cs·(1 − 0.75·(c/100)^3.4); a missing cloud value counts as 50 %."""
    c = np.asarray(cloud_pct, dtype=float)
    c = np.clip(np.where(np.isnan(c), MISSING_CLOUD_PCT, c), 0.0, 100.0)
    return ghi_clear_sky_hour(hour_start, lat, lon) * (1.0 - 0.75 * (c / 100.0) ** 3.4)

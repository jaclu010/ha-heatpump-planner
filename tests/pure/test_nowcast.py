"""Nowcast bias correction, forecast-error statistics and lead margins."""

from __future__ import annotations

import math

import numpy as np
import pytest

from custom_components.heatpump_planner.core.nowcast import (
    ForecastErrorStats,
    NowcastState,
    correct,
    lead_margins,
    sun_bias,
)
from custom_components.heatpump_planner.core.types import WeatherSeries

T0 = 1_790_000_000 - 1_790_000_000 % 3600
EMPTY = NowcastState(None, None)


def series(t_out: list[float]) -> WeatherSeries:
    n = len(t_out)
    return WeatherSeries(
        start=T0,
        t_out=tuple(t_out),
        wind=(2.0,) * n,
        ghi=(0.0,) * n,
        cloud=(math.nan,) * n,
        ghi_estimated=False,
        source="test",
        fetched_at=T0,
    )


def test_night_bias_applied_and_fading() -> None:
    w = series([0.0] * 24)
    out, st, bias = correct(w, T0, 2.0, 0.0, EMPTY)
    assert bias == pytest.approx(2.0)
    assert st == NowcastState(2.0, T0)
    assert out.t_out[0] == pytest.approx(2.0)
    assert out.t_out[6] == pytest.approx(2.0 * math.exp(-1.0))
    assert out.t_out[23] == pytest.approx(2.0 * math.exp(-23 / 6))
    assert out.wind == w.wind


def test_clip_to_five_kelvin() -> None:
    _, st, bias = correct(series([0.0] * 4), T0, 9.0, 0.0, EMPTY)
    assert bias == 5.0 and st.night_bias == 5.0
    _, _, bias = correct(series([0.0] * 4), T0, -9.0, 0.0, EMPTY)
    assert bias == -5.0


def test_ghi_gate_reuses_decayed_night_bias() -> None:
    w = series([0.0] * 24)
    _, st, _ = correct(w, T0, 1.5, 10.0, EMPTY)
    later = T0 + 3 * 3600
    out, st2, bias = correct(w, later, 8.0, 400.0, st)  # sunny: the sun-heated 8 °C is ignored
    assert bias == pytest.approx(1.5 * math.exp(-0.5))
    assert st2 == st
    assert out.t_out[3] == pytest.approx(bias)
    _, _, none = correct(w, later, 8.0, 400.0, EMPTY)
    assert none == 0.0


def test_no_measurement_no_correction() -> None:
    w = series([1.0] * 4)
    out, st, bias = correct(w, T0, None, 0.0, NowcastState(2.0, T0))
    assert out is w and bias == 0.0 and st.night_bias == 2.0


def test_interpolates_forecast_now() -> None:
    _, _, bias = correct(series([0.0, 2.0]), T0 + 1800, 3.0, 0.0, EMPTY)
    assert bias == pytest.approx(2.0)


def test_sun_bias() -> None:
    ghi = np.array([0.0] * 10 + [500.0] * 10)
    t_fc = np.zeros(20)
    t_meas = np.where(ghi > 0, 4.0, 0.5)
    assert sun_bias(t_meas, t_fc, ghi) == pytest.approx(3.5)
    assert sun_bias(t_meas[:12], t_fc[:12], ghi[:12]) is None


def test_forecast_error_sigma_and_round_trip() -> None:
    stats = ForecastErrorStats()
    rng = np.random.default_rng(3)
    for k in range(60):
        issued = T0 + k * 3600
        for lead, sd in ((1, 0.5), (24, 2.0)):
            stats.record(issued, issued + lead * 3600, 10.0 + rng.choice([-sd, sd]))
    assert stats.sigma(1.0) is None
    for k in range(100):
        stats.observe(T0 + k * 3600 + 600, 10.0)
    assert stats.sigma(1.0) == pytest.approx(0.5)
    assert stats.sigma(24.0) == pytest.approx(2.0)
    assert stats.sigma(12.5) == pytest.approx(1.25)
    assert stats.sigma(48.0) == pytest.approx(2.0)
    again = ForecastErrorStats.from_dict(stats.to_dict())
    assert again.sigma(12.5) == pytest.approx(1.25)


def test_forecast_error_needs_48_pairs_and_drops_missed() -> None:
    stats = ForecastErrorStats()
    for k in range(47):
        stats.record(T0 + k * 3600, T0 + (k + 6) * 3600, 1.0)
    stats.record(T0, T0 + 3600, 1.0)
    stats.observe(T0 + 3 * 3600, 0.0)  # the lead-1 forecast is 2 h old: missed, dropped
    for k in range(47):
        stats.observe(T0 + (k + 6) * 3600, 0.0)
    assert stats.sigma(6.0) is None
    assert stats.to_dict()["pending"] == []


def test_lead_margins() -> None:
    m = lead_margins(100, lambda lead: None, 0.0)
    assert m[0] == pytest.approx(0.0025)
    assert m[3] == pytest.approx(0.01)
    assert m[99] == pytest.approx(0.25)
    wide = lead_margins(4, lambda lead: 6.0, 0.5)  # κ capped at 2
    assert wide[3] == pytest.approx(0.01 * 2 * 1.5)
    narrow = lead_margins(4, lambda lead: 0.3, 0.0)  # κ floored at 0.5
    assert narrow[3] == pytest.approx(0.005)
    assert lead_margins(2, lambda lead: 1.5, math.nan)[1] == pytest.approx(0.005)

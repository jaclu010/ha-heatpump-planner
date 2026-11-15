"""core.weather_parse: HA forecast rows, units, gap cut, cloud GHI, merge and persistence helpers."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from custom_components.heatpump_planner.core.types import WeatherSeries
from custom_components.heatpump_planner.core.weather_parse import (
    extend_persistence,
    merge,
    overlay_ghi,
    parse_forecast_rows,
)
from tests.fixtures import load_json

LAT, LON = 59.33, 18.07
T0 = 1794661200  # 2026-11-14T13:00Z, first fixture row


def f_to_c(f: float) -> float:
    return (f - 32) / 1.8


def kmh_to_ms(v: float) -> float:
    return v / 3.6


def _parse(ghi: str = "cloud") -> WeatherSeries:
    rows = load_json("weather/forecast_rows.json")["forecast"]
    return parse_forecast_rows(rows, f_to_c, kmh_to_ms, LAT, LON, 99, ghi)  # type: ignore[arg-type]


def test_units_converted() -> None:
    w = _parse()
    assert w.start == T0
    assert w.t_out[0] == pytest.approx(0.0)  # 32 °F
    assert w.wind[0] == pytest.approx(5.0)  # 18 km/h


def test_six_hourly_tail_cut_at_gap() -> None:
    w = _parse()
    assert len(w.t_out) == 30  # 30 hourly rows, then 6-hour steps are dropped
    assert w.start + (len(w.t_out) - 1) * 3600 == T0 + 29 * 3600


def test_missing_wind_interpolated_and_row_without_temperature_skipped() -> None:
    w = _parse()
    assert w.wind[3] == pytest.approx(5.0)


def test_cloud_ghi_estimate() -> None:
    w = _parse()
    assert w.ghi_estimated
    assert w.cloud[:2] == (0.0, 100.0)
    assert w.ghi[0] > w.ghi[1] > 0  # 13Z: some sun; overcast hour lower
    assert w.ghi[10] == 0.0  # 23Z night
    none = _parse("none")
    assert set(none.ghi) == {0.0} and not none.ghi_estimated


def test_interpolates_to_whole_hours() -> None:
    rows = [
        {"datetime": "2026-11-14T13:30:00+00:00", "temperature": 10.0},
        {"datetime": "2026-11-14T16:30:00+00:00", "temperature": 16.0},
    ]
    w = parse_forecast_rows(rows, float, float, LAT, LON, 0, "none")
    assert w.start == T0 + 3600
    assert w.t_out == pytest.approx((11.0, 13.0, 15.0))
    assert all(math.isnan(v) for v in w.wind)


def test_no_rows_raises() -> None:
    with pytest.raises(ValueError):
        parse_forecast_rows([{"datetime": "2026-11-14T13:00:00+00:00"}], float, float, LAT, LON, 0, "none")


def _series(start: int, values: list[float], ghi: list[float] | None = None) -> WeatherSeries:
    n = len(values)
    return WeatherSeries(
        start, tuple(values), (1.0,) * n, tuple(ghi or [0.0] * n), (50.0,) * n, False, "x", 0
    )


def test_merge_newer_wins_where_finite() -> None:
    old = _series(0, [1.0, 2.0, 3.0])
    new = _series(3600, [20.0, math.nan, 40.0])
    m = merge(old, new)
    assert m.start == 0
    assert m.t_out == (1.0, 20.0, 3.0, 40.0)


def test_overlay_ghi() -> None:
    w = replace(_series(0, [1.0, 1.0, 1.0], [5.0, 5.0, 5.0]), ghi_estimated=True)
    om = _series(3600, [0.0, 0.0], [100.0, math.nan])
    out = overlay_ghi(w, om)
    assert out.ghi == (5.0, 100.0, 5.0)
    assert out.ghi_estimated  # some hours still estimated
    full = overlay_ghi(w, _series(0, [0.0] * 3, [7.0] * 3))
    assert full.ghi == (7.0,) * 3 and not full.ghi_estimated
    assert overlay_ghi(w, None) is w


def test_extend_persistence() -> None:
    ghi = [float(h) for h in range(24)]
    w = _series(0, [5.0] * 24, ghi)
    out = extend_persistence(w, 30 * 3600, t_out_last=-2.0)
    assert len(out.t_out) == 30
    assert out.t_out[24:] == (-2.0,) * 6
    assert out.ghi[24:] == tuple(ghi[:6])  # same hour yesterday
    assert out.wind[-1] == 1.0
    assert extend_persistence(w, 10 * 3600) is w
    assert extend_persistence(w, 25 * 3600).t_out[-1] == 5.0

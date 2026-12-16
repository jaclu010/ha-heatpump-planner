"""v0.4.4: outdoor forecast verification (core.nowcast.ForecastVerification): leads, persistence, DST, window."""

from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heatpump_planner.core.nowcast import ForecastVerification

H = 3600
T0 = 1_798_000_000 - 1_798_000_000 % H  # an hour mark (UTC)


def run(fv: ForecastVerification, start: int, hours: int, forecast, measured, step_s: int = 900) -> None:
    """Ticks every `step_s`: issue (forecast(valid_ts, issued_ts)) and measure (measured(ts))."""
    for ts in range(start, start + hours * H, step_s):
        fv.issue(ts, lambda valid, ts=ts: forecast(valid, ts))
        fv.measure(ts, measured(ts))


def test_lead_bucketing_and_scores() -> None:
    """A forecast that is off by +0.5 K per hour of lead: each lead gets its own MAE and bias."""
    fv = ForecastVerification()
    run(fv, T0, 48, lambda valid, issued: 1.0 + 0.5 * round((valid - issued) / H), lambda ts: 1.0)
    st = fv.stats()
    # the forecast is issued at the first tick of the hour for the hour mark lead hours after the current hour
    assert st["1h"]["mae"] == pytest.approx(0.5) and st["1h"]["bias"] == pytest.approx(0.5)
    assert st["6h"]["bias"] == pytest.approx(3.0)
    assert st["24h"]["bias"] == pytest.approx(12.0)
    assert st["1h"]["n"] >= 40 and st["24h"]["n"] >= 20
    assert set(st) == {"1h", "6h", "24h"}


def test_negative_bias_and_mae_differ() -> None:
    fv = ForecastVerification(leads_h=(1,))
    flip = {0: 1.0, 1: -1.0}
    run(fv, T0, 30, lambda valid, issued: 2.0 + flip[(valid // H) % 2], lambda ts: 2.0)
    st = fv.stats()["1h"]
    assert st["mae"] == pytest.approx(1.0) and abs(st["bias"]) < 0.1


def test_one_forecast_per_valid_hour_and_lead() -> None:
    """Extra ticks or a replan in the same hour keep the first forecast (no double counting)."""
    fv = ForecastVerification(leads_h=(1,))
    fv.issue(T0 + 60, lambda valid: 5.0)
    fv.issue(T0 + 1800, lambda valid: 9.0)
    for ts in range(T0 + H - 1800, T0 + 2 * H + 60, 300):
        fv.measure(ts, 5.0)
    assert fv.stats()["1h"] == {"mae": 0.0, "bias": 0.0, "n": 1}


def test_measurements_within_half_an_hour_of_the_mark() -> None:
    fv = ForecastVerification(leads_h=(1,))
    fv.issue(T0, lambda valid: 0.0)
    fv.measure(T0 + H - 1801, 100.0)  # before the window
    fv.measure(T0 + H - 600, 1.0)
    fv.measure(T0 + H + 600, 3.0)
    fv.measure(T0 + H + 1800, 50.0)  # the window has closed: scores, and this one is not in it
    assert fv.stats()["1h"]["bias"] == pytest.approx(-2.0)


def test_unmeasured_hours_are_not_scored() -> None:
    fv = ForecastVerification(leads_h=(1,))
    fv.issue(T0, lambda valid: 0.0)
    fv.measure(T0 + 3 * H, None)
    assert fv.stats()["1h"]["n"] == 0 and not fv.to_dict()["pending"]


def test_restart_round_trip_through_json() -> None:
    a, b = ForecastVerification(), ForecastVerification()
    fc, meas = (lambda valid, issued: 1.0 + (valid // H) % 3), (lambda ts: 1.5)
    run(a, T0, 30, fc, meas)
    run(b, T0, 18, fc, meas)
    b = ForecastVerification.from_dict(json.loads(json.dumps(b.to_dict())))  # restart after 18 h
    run(b, T0 + 18 * H, 12, fc, meas)
    assert b.stats() == a.stats()
    assert ForecastVerification.from_dict({"days": {"x": 1}}).stats()["1h"]["n"] == 0  # damaged: afresh
    assert ForecastVerification.from_dict(None).stats()["6h"]["n"] == 0


def test_rolling_seven_days() -> None:
    fv = ForecastVerification(leads_h=(1,))
    run(fv, T0, 24, lambda valid, issued: 3.0, lambda ts: 1.0)  # a bad first day
    run(fv, T0 + 24 * H, 8 * 24, lambda valid, issued: 1.0, lambda ts: 1.0)
    st = fv.stats()["1h"]
    assert st["mae"] == pytest.approx(0.0) and 6 * 24 - 2 <= st["n"] <= 7 * 24


def test_dst_change_keeps_every_hour() -> None:
    """Across the end of summer time (local 02:00–03:00 twice) every UTC hour is scored once."""
    zone = ZoneInfo("Europe/Stockholm")
    start = int(datetime(2026, 10, 24, 12, tzinfo=zone).timestamp())
    fv = ForecastVerification(leads_h=(1,), days=30)
    run(
        fv, start, 30, lambda valid, issued: float((valid // H) % 5), lambda ts: float(((ts + 1800) // H) % 5)
    )
    st = fv.stats()["1h"]
    assert st["mae"] == pytest.approx(0.0, abs=1e-9)
    assert st["n"] == 29  # 30 h of ticks: marks 1..29 h after the start (the 30th is still open)

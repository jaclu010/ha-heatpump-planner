"""core.openmeteo_parse: URLs, radiation alignment, nulls."""

from __future__ import annotations

import math
from datetime import date

import pytest

from custom_components.heatpump_planner.core.openmeteo_parse import backfill_url, forecast_url, parse_hourly
from tests.fixtures import load_json


def test_forecast_url_rounds_to_two_decimals() -> None:
    assert forecast_url(59.33456, 18.06789, "best_match", 1, 3, None) == (
        "https://api.open-meteo.com/v1/forecast?latitude=59.33&longitude=18.07"
        "&hourly=temperature_2m,wind_speed_10m,shortwave_radiation,cloud_cover&past_days=1&forecast_days=3"
        "&wind_speed_unit=ms&timeformat=unixtime&models=best_match"
    )


def test_api_key_uses_customer_host() -> None:
    url = forecast_url(59.3, 18.1, "metno_seamless", 1, 3, "KEY")
    assert url.startswith("https://customer-api.open-meteo.com/v1/forecast?latitude=59.30&longitude=18.10")
    assert url.endswith("&models=metno_seamless&apikey=KEY")


def test_backfill_url() -> None:
    url = backfill_url(59.3, 18.1, "best_match", date(2026, 8, 1), date(2026, 10, 29), None)
    assert url.startswith("https://historical-forecast-api.open-meteo.com/v1/forecast?latitude=59.30")
    assert "&start_date=2026-08-01&end_date=2026-10-29&" in url


def test_radiation_shift_and_nulls() -> None:
    payload = load_json("openmeteo/forecast.json")
    hourly = payload["hourly"]
    w = parse_hourly(payload, 123, "open_meteo")
    assert w.start == hourly["time"][0]
    assert len(w.t_out) == len(w.ghi) == len(w.wind) == len(w.cloud) == 48
    assert w.ghi[:-1] == tuple(
        float(v) for v in hourly["shortwave_radiation"][1:]
    )  # value at T covers [T-1h, T)
    assert math.isnan(w.ghi[-1])
    assert math.isnan(w.t_out[10])  # null -> NaN
    assert w.t_out[0] == hourly["temperature_2m"][0]
    assert (w.source, w.fetched_at, w.ghi_estimated) == ("open_meteo", 123, False)


def test_missing_variable_is_nan() -> None:
    payload = load_json("openmeteo/forecast.json")
    del payload["hourly"]["cloud_cover"]
    assert all(math.isnan(c) for c in parse_hourly(payload, 0, "x").cloud)


@pytest.mark.parametrize(
    "payload",
    [
        {"error": True, "reason": "Forecast days is invalid."},
        {"hourly": {}},
        {"hourly": {"time": []}},
        {"hourly": {"time": [0, 7200]}},
        {"hourly": {"time": [0, 3600], "temperature_2m": [1.0]}},
    ],
)
def test_bad_payloads_raise(payload: dict) -> None:
    with pytest.raises(ValueError):
        parse_hourly(payload, 0, "open_meteo")

"""Open-Meteo forecast and historical-forecast URLs, and hourly JSON -> WeatherSeries."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date
from itertools import pairwise
from typing import Any

from .types import HOUR_S, WeatherSeries

HOURLY = "temperature_2m,wind_speed_10m,shortwave_radiation,cloud_cover"
FORECAST_HOST = "api.open-meteo.com"
BACKFILL_HOST = "historical-forecast-api.open-meteo.com"
BACKFILL_MAX_DAYS = 90


def _url(host: str, lat: float, lon: float, model: str, apikey: str | None, extra: str) -> str:
    if apikey:
        host = f"customer-{host}"
    url = (
        f"https://{host}/v1/forecast?latitude={lat:.2f}&longitude={lon:.2f}&hourly={HOURLY}"
        f"{extra}&wind_speed_unit=ms&timeformat=unixtime&models={model}"
    )
    return f"{url}&apikey={apikey}" if apikey else url


def forecast_url(
    lat: float, lon: float, model: str, past_days: int, forecast_days: int, apikey: str | None
) -> str:
    """Forecast request; lat/lon rounded to 2 decimals; the customer host when an API key is given."""
    return _url(
        FORECAST_HOST, lat, lon, model, apikey, f"&past_days={past_days}&forecast_days={forecast_days}"
    )


def backfill_url(lat: float, lon: float, model: str, start: date, end: date, apikey: str | None) -> str:
    """Historical-forecast request for [start, end] (inclusive dates, at most 90 days per call)."""
    return _url(
        BACKFILL_HOST, lat, lon, model, apikey, f"&start_date={start.isoformat()}&end_date={end.isoformat()}"
    )


def _floats(values: Sequence[Any] | None, n: int) -> list[float]:
    if values is None:
        return [math.nan] * n
    if len(values) != n:
        raise ValueError("hourly arrays differ in length")
    return [math.nan if v is None else float(v) for v in values]


def parse_hourly(payload: dict, fetched_at: int, source: str) -> WeatherSeries:
    """Hourly series. `shortwave_radiation[T]` is the mean over [T−1h, T) and is moved to the hour starting at
    T−1h, so `ghi[i]` covers [start+i·h, start+(i+1)·h); the last hour's GHI is NaN. Raises ValueError."""
    if payload.get("error"):
        raise ValueError(str(payload.get("reason", "error")))
    try:
        hourly = payload["hourly"]
        times = [int(t) for t in hourly["time"]]
    except (KeyError, TypeError, ValueError) as err:
        raise ValueError(f"unexpected Open-Meteo payload: {err!r}") from err
    if not times:
        raise ValueError("no hourly data")
    if any(b - a != HOUR_S for a, b in pairwise(times)):
        raise ValueError("hourly times are not contiguous")
    n = len(times)
    radiation = _floats(hourly.get("shortwave_radiation"), n)
    return WeatherSeries(
        start=times[0],
        t_out=tuple(_floats(hourly.get("temperature_2m"), n)),
        wind=tuple(_floats(hourly.get("wind_speed_10m"), n)),
        ghi=(*radiation[1:], math.nan),
        cloud=tuple(_floats(hourly.get("cloud_cover"), n)),
        ghi_estimated=False,
        source=source,
        fetched_at=fetched_at,
    )

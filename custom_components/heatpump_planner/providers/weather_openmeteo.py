"""Open-Meteo hourly forecast and historical-forecast backfill."""

from __future__ import annotations

import logging
from datetime import date, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..core.defaults import OM_INTERVAL_S, OM_JITTER_S
from ..core.openmeteo_parse import BACKFILL_MAX_DAYS, backfill_url, forecast_url, parse_hourly
from ..core.serialize import dump, load
from ..core.types import HOUR_S, WeatherSeries
from ..core.weather_parse import merge
from . import ProviderBase, ProviderError

_LOGGER = logging.getLogger(__name__)

SOURCE = "open_meteo"
PAST_DAYS = 1
FORECAST_DAYS = 3
HTTP_TIMEOUT_S = 30
BAD_REQUEST_BACKOFF_S = 3600


async def fetch_hourly(provider: ProviderBase, url: str, fetched_at: int) -> WeatherSeries:
    """GET and parse one Open-Meteo hourly response. 400 -> ProviderError("bad_request: …", 60 min)."""
    status, payload = await provider.get_json(url, HTTP_TIMEOUT_S)
    if status == 400:
        reason = payload.get("reason") if isinstance(payload, dict) else None
        raise ProviderError(f"bad_request: {reason or 'HTTP 400'}", BAD_REQUEST_BACKOFF_S)
    if status != 200:
        raise ProviderError(f"http_{status}")
    try:
        return parse_hourly(payload, fetched_at, SOURCE)
    except ValueError as err:
        raise ProviderError(f"schema: {err}") from err


async def fetch_backfill(provider: ProviderBase, lat: float, lon: float, model: str, apikey: str | None,
                         start: date, end: date, fetched_at: int) -> WeatherSeries | None:  # fmt: skip
    """Historical forecast for [start, end] in ≤ 90-day chunks; each chunk overlaps the next by one day so the
    shifted radiation has no hole at chunk borders. None (logged) on any failure."""
    series: WeatherSeries | None = None
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end + timedelta(days=1), chunk_start + timedelta(days=BACKFILL_MAX_DAYS - 1))
        url = backfill_url(lat, lon, model, chunk_start, chunk_end, apikey)
        try:
            chunk = await fetch_hourly(provider, url, fetched_at)
        except ProviderError as err:
            _LOGGER.warning("%s: backfill %s..%s failed: %s", provider.key, chunk_start, chunk_end, err)
            return None
        series = chunk if series is None else merge(chunk, series)
        chunk_start = chunk_end
        if chunk_end > end:
            break
    return series


class OpenMeteoProvider(ProviderBase):
    """Forecast every 60 min + 0–300 s jitter and once at start; keeps the last good series."""

    def __init__(
        self, hass: HomeAssistant, key: str, lat: float, lon: float, model: str, apikey: str | None
    ) -> None:
        super().__init__(hass, key)
        self.lat, self.lon, self.model, self.apikey = round(lat, 2), round(lon, 2), model, apikey
        self._series: WeatherSeries | None = None
        self._next_due: int | None = None

    async def _async_update(self, now: int, force: bool) -> None:
        if not force and (self._backing_off(now) or (self._next_due is not None and now < self._next_due)):
            return
        self._last_attempt = now
        url = forecast_url(self.lat, self.lon, self.model, PAST_DAYS, FORECAST_DAYS, self.apikey)
        self._series = await fetch_hourly(self, url, now)
        self._next_due = now + OM_INTERVAL_S + int(self._rng.uniform(0, OM_JITTER_S))
        self._success(now)
        self._notify()

    def series(self) -> WeatherSeries | None:
        return self._series

    async def async_backfill(self, start: date, end: date) -> WeatherSeries | None:
        now = int(dt_util.utcnow().timestamp())
        return await fetch_backfill(self, self.lat, self.lon, self.model, self.apikey, start, end, now)

    def _horizon_end(self) -> int | None:
        return self._series.start + len(self._series.t_out) * HOUR_S if self._series else None

    def _planned(self) -> int | None:
        return self._next_due

    def as_dict(self) -> dict:
        return {"series": dump(self._series) if self._series else None}

    def restore(self, d: dict) -> None:
        if d.get("series"):
            self._series = load(WeatherSeries, d["series"])

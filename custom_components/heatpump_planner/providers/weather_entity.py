"""HA weather entity via `weather.get_forecasts` (hourly), with Open-Meteo or cloud-estimated GHI."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date

import numpy as np
from homeassistant.const import UnitOfSpeed, UnitOfTemperature
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import SpeedConverter, TemperatureConverter

from ..core.defaults import WX_ENTITY_INTERVAL_S
from ..core.serialize import dump, load
from ..core.solar import ghi_from_cloud
from ..core.types import HOUR_S, WeatherSeries
from ..core.weather_parse import ENTITY_SOURCE, overlay_ghi, parse_forecast_rows
from . import ProviderBase, ProviderError
from .weather_openmeteo import OpenMeteoProvider, fetch_backfill

SERVICE_TIMEOUT_S = 10
BACKFILL_MODEL = "best_match"


class WeatherEntityProvider(ProviderBase):
    """Polls every 30 min and after the entity's state changes. `radiation` supplies GHI when the radiation
    source is `open_meteo` (a shared registry provider); otherwise GHI comes from cloud cover or is zero."""

    def __init__(self, hass: HomeAssistant, key: str, entity_id: str, radiation_source: str, lat: float,
                 lon: float, radiation: OpenMeteoProvider | None, apikey: str | None) -> None:  # fmt: skip
        super().__init__(hass, key)
        self.entity_id = entity_id
        self.radiation_source = radiation_source
        self.lat, self.lon, self.apikey = lat, lon, apikey
        self.radiation = radiation
        self._series: WeatherSeries | None = None
        self._dirty = False
        self._unsubs.append(async_track_state_change_event(hass, [entity_id], self._on_state_change))

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        self._dirty = True

    async def _async_update(self, now: int, force: bool) -> None:
        if self.radiation is not None:
            await self.radiation.async_refresh(now)
        if not (
            force
            or self._dirty
            or self._last_attempt is None
            or now - self._last_attempt >= WX_ENTITY_INTERVAL_S
        ):
            return
        self._dirty = False
        self._last_attempt = now
        state = self.hass.states.get(self.entity_id)
        if state is None:
            raise ProviderError("entity_missing")
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT_S):
                resp = await self.hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"type": "hourly"},
                    target={"entity_id": self.entity_id},
                    blocking=True,
                    return_response=True,
                )
        except (HomeAssistantError, TimeoutError) as err:
            raise ProviderError(f"service: {err!r}") from err
        entity_resp = (resp or {}).get(self.entity_id)
        if not isinstance(entity_resp, dict) or not isinstance(rows := entity_resp.get("forecast"), list):
            raise ProviderError("unavailable")  # an unavailable entity is skipped in the response
        units = self.hass.config.units
        to_c = TemperatureConverter.converter_factory(
            state.attributes.get("temperature_unit", units.temperature_unit), UnitOfTemperature.CELSIUS
        )
        to_ms = SpeedConverter.converter_factory(
            state.attributes.get("wind_speed_unit", units.wind_speed_unit), UnitOfSpeed.METERS_PER_SECOND
        )
        ghi_mode = "none" if self.radiation_source == "none" else "cloud"
        try:
            self._series = parse_forecast_rows(rows, to_c, to_ms, self.lat, self.lon, now, ghi_mode)
        except ValueError as err:
            raise ProviderError(f"no_data: {err}") from err
        self._success(now)
        self._notify()

    def series(self) -> WeatherSeries | None:
        """The entity's series; with Open-Meteo radiation, its GHI replaces the cloud estimate hour by hour."""
        if self._series is None or self.radiation is None:
            return self._series
        return overlay_ghi(self._series, self.radiation.series())

    async def async_backfill(self, start: date, end: date) -> WeatherSeries | None:
        """Open-Meteo history with the same radiation estimator as the forecast, for consistency."""
        if self.radiation is not None:
            return await self.radiation.async_backfill(start, end)
        now = int(dt_util.utcnow().timestamp())
        hist = await fetch_backfill(self, self.lat, self.lon, BACKFILL_MODEL, self.apikey, start, end, now)
        if hist is None:
            return None
        if self.radiation_source == "none":
            return replace(hist, ghi=(0.0,) * len(hist.ghi), source=ENTITY_SOURCE)
        hours = hist.start + HOUR_S * np.arange(len(hist.cloud))
        ghi = ghi_from_cloud(hours, np.asarray(hist.cloud), self.lat, self.lon)
        return replace(hist, ghi=tuple(ghi.tolist()), ghi_estimated=True, source=ENTITY_SOURCE)

    def _horizon_end(self) -> int | None:
        return self._series.start + len(self._series.t_out) * HOUR_S if self._series else None

    def as_dict(self) -> dict:
        return {"series": dump(self._series) if self._series else None}

    def restore(self, d: dict) -> None:
        if d.get("series"):
            self._series = load(WeatherSeries, d["series"])

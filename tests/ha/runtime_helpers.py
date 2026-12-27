"""Shared setup for the runtime tests: synthetic input entities, prices, Open-Meteo payloads, an entry.

`runtime_env` limits PLATFORMS to the mode select, so runtime tests do not depend on the other platforms.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HORIZON_H,
    CONF_INDOOR_ENTITIES,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_KIND,
    CONF_PRICE_SOURCE,
    CONF_PUMP_TYPE,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_WEATHER_SOURCE,
    DOMAIN,
)

TZ = "Europe/Stockholm"
START = datetime(2026, 11, 16, 11, 1, 0, tzinfo=UTC)  # Monday 12:01 local, between quarter ticks
OUTPUT = "number.offset"
OUTPUT_ATTRS = {"min": -10, "max": 10, "step": 1}
INDOOR, OUTDOOR, SUPPLY, PRICES = "sensor.indoor", "sensor.outdoor", "sensor.supply", "sensor.prices"
OM_FORECAST = "https://api.open-meteo.com/v1/forecast"
OM_BACKFILL = "https://historical-forecast-api.open-meteo.com/v1/forecast"
OPTIONS: dict[str, Any] = {
    CONF_PUMP_TYPE: "exhaust_air",
    CONF_INDOOR_ENTITIES: [INDOOR],
    CONF_OUTDOOR_ENTITY: OUTDOOR,
    CONF_SUPPLY_ENTITY: SUPPLY,
    CONF_SUPPLY_KIND: "calculated",
    CONF_PRICE_SOURCE: "entity",
    CONF_PRICE_ENTITY: PRICES,
    CONF_PRICE_KIND: "total",
    CONF_WEATHER_SOURCE: "open_meteo",
    CONF_HORIZON_H: 12,
}


@pytest.fixture
def runtime_env() -> Iterator[None]:
    """Only the select platform."""
    with patch("custom_components.heatpump_planner.PLATFORMS", [Platform.SELECT]):
        yield


def ts(dt: datetime) -> int:
    return int(dt.timestamp())


def price_attrs(start: int, days: int = 4, base: float = 1.0) -> dict[str, Any]:
    """15-min totals from `start` (UTC) for `days`: a double-peak daily profile."""
    rows = []
    for i in range(days * 96):
        t = start + i * 900
        hour = (t // 3600 + 1) % 24  # roughly local
        value = base + 0.6 * math.exp(-((hour - 8) ** 2) / 4) + 0.8 * math.exp(-((hour - 18) ** 2) / 4)
        rows.append(
            {
                "start": dt_util.utc_from_timestamp(t).isoformat(),
                "end": dt_util.utc_from_timestamp(t + 900).isoformat(),
                "total": round(value, 4),
            }
        )
    return {"prices": rows, "unit_of_measurement": "SEK/kWh"}


def openmeteo_payload(start: int, hours: int = 96, t_out: float = 0.0) -> dict[str, Any]:
    h0 = start - start % 3600
    return {
        "hourly": {
            "time": [h0 + i * 3600 for i in range(hours)],
            "temperature_2m": [t_out + 2 * math.sin(i / 24 * 2 * math.pi) for i in range(hours)],
            "wind_speed_10m": [2.0] * hours,
            "shortwave_radiation": [0.0] * hours,
            "cloud_cover": [80.0] * hours,
        }
    }


def mock_open_meteo(aioclient_mock: AiohttpClientMocker, start: int, *, exc: Exception | None = None) -> None:
    if exc is not None:
        aioclient_mock.get(OM_FORECAST, exc=exc)
        aioclient_mock.get(OM_BACKFILL, exc=exc)
        return
    aioclient_mock.get(OM_FORECAST, json=openmeteo_payload(start - 86400))
    aioclient_mock.get(OM_BACKFILL, status=500)


async def set_states(hass: HomeAssistant, *, indoor: float = 20.0, output: Any = 0, outdoor: float = 0.0,
                     supply: float = 31.0) -> None:  # fmt: skip
    hass.states.async_set(INDOOR, str(indoor), {"unit_of_measurement": "°C"})
    hass.states.async_set(OUTDOOR, str(outdoor), {"unit_of_measurement": "°C"})
    hass.states.async_set(SUPPLY, str(supply), {"unit_of_measurement": "°C"})
    hass.states.async_set(OUTPUT, str(output), OUTPUT_ATTRS)


async def prepare(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, **states: Any
) -> int:
    """Time zone, clock at START, input entities, price entity and Open-Meteo mocks; returns START epoch."""
    await hass.config.async_set_time_zone(TZ)
    freezer.move_to(START)
    now = ts(START)
    await set_states(hass, **states)
    day0 = ts(START.replace(hour=0, minute=0, second=0)) - 86400
    hass.states.async_set(PRICES, "1.0", price_attrs(day0))
    mock_open_meteo(aioclient_mock, now)
    return now


async def setup_entry(hass: HomeAssistant, options: dict[str, Any] | None = None, *,
                      entry_id: str = "planner1", minor_version: int = 2) -> MockConfigEntry:  # fmt: skip
    """A loaded entry at the current config-entry version (1.2); an older `minor_version` runs the migration."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Planner",
        entry_id=entry_id,
        minor_version=minor_version,
        unique_id=OUTPUT,
        data={CONF_OUTPUT_ENTITY: OUTPUT},
        options={**OPTIONS, **(options or {})},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def advance(hass: HomeAssistant, freezer: Any, seconds: float) -> None:
    """Move the clock and fire the time listeners due by then."""
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)  # ticks run as background tasks

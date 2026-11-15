"""InputReader: health, unit conversion, MQTT and zero blanks, validity attribute."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.heatpump_planner.const import (
    CONF_HW_ACTIVE_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_STALE_OUTDOOR_MIN,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MIN,
)
from custom_components.heatpump_planner.core.types import Health
from custom_components.heatpump_planner.inputs import InputReader

START = datetime(2026, 11, 16, 11, 1, tzinfo=UTC)
OPTS = {
    CONF_OUTPUT_ENTITY: "number.offset",
    CONF_INDOOR_ENTITIES: ["sensor.in"],
    CONF_INDOOR_VALIDITY_ATTRIBUTE: "valid",
    CONF_OUTDOOR_ENTITY: "sensor.out",
    CONF_POWER_ENTITY: "sensor.power",
    CONF_HW_ACTIVE_ENTITY: "sensor.priority",
    CONF_VENTILATION_ENTITY: "sensor.fan",
    CONF_VENTILATION_OK_MIN: 40,
    CONF_STALE_OUTDOOR_MIN: 10,
}


def _now() -> int:
    return int(dt_util.utcnow().timestamp())


async def test_readings(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    hass.states.async_set("number.offset", "-1.0", {"min": -3, "max": 3, "step": 1})
    hass.states.async_set("sensor.in", "20.4", {"unit_of_measurement": "°C", "valid": 1})
    hass.states.async_set("sensor.out", "32.0", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.power", "1200", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.priority", "Varmvatten")
    hass.states.async_set("sensor.fan", "30")
    reader = InputReader(hass, OPTS)
    snap = reader.read(_now())
    assert snap.output.value == -1.0 and (snap.output_min, snap.output_max, snap.output_step) == (-3, 3, 1)
    assert snap.indoor[0].value == 20.4 and snap.indoor[0].health == Health.OK
    assert snap.outdoor.value == 0.0 and snap.power.value == 1.2
    assert snap.hw_active is True and snap.vent_ok is False
    assert snap.dm.health == Health.NOT_CONFIGURED and snap.missing == ()

    # MQTT blank < 120 s holds the last value; a zero after > 0.3 kW is a blank too
    hass.states.async_set("sensor.power", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.out", "unavailable")
    freezer.tick(timedelta(seconds=60))
    snap = reader.read(_now())
    assert snap.power.value == 1.2 and snap.power.health == Health.OK
    assert snap.outdoor.value == 0.0 and snap.outdoor.health == Health.OK
    freezer.tick(timedelta(seconds=120))
    snap = reader.read(_now())
    assert snap.power.value == 0.0  # a real zero after 120 s
    assert snap.outdoor.health == Health.MISSING

    # stale override (10 min) and the validity attribute
    hass.states.async_set("sensor.out", "1.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.in", "19.0", {"unit_of_measurement": "°C", "valid": 0})
    freezer.tick(timedelta(minutes=11))
    snap = reader.read(_now())
    assert snap.outdoor.health == Health.STALE
    assert snap.indoor[0].health == Health.MISSING and snap.indoor[0].value is None


async def test_missing_entity(hass: HomeAssistant) -> None:
    snap = InputReader(hass, OPTS).read(_now())
    assert snap.output.health == Health.MISSING and "number.offset" in snap.missing
    assert snap.indoor[0].health == Health.MISSING
    assert snap.health()["indoor"] == Health.MISSING

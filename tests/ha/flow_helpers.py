"""Shared helpers for the flow tests: input entities, flow stepping with a translation check."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, section

from custom_components.heatpump_planner.const import DOMAIN

TRANSLATIONS = json.loads(
    (Path(__file__).parents[2] / "custom_components" / DOMAIN / "translations" / "en.json").read_text()
)
OUTPUT, INDOOR, OUTDOOR, SUPPLY = "number.offset", "sensor.indoor", "sensor.outdoor", "sensor.supply"
NORDPOOL_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
OM_FORECAST = "https://api.open-meteo.com/v1/forecast"
EMPTY_HP = {"power": {}, "state": {}, "zone": {}, "prior": {}, "supply": {}}


def set_inputs(hass: HomeAssistant, *, output: str = "0", attrs: dict[str, Any] | None = None) -> None:
    hass.states.async_set(OUTPUT, output, {"min": -10, "max": 10, "step": 1} if attrs is None else attrs)
    hass.states.async_set(INDOOR, "20.5", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(OUTDOOR, "1.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(SUPPLY, "31.0", {"unit_of_measurement": "°C", "device_class": "temperature"})


def check_translations(result: dict[str, Any], scope: str = "config") -> None:
    """Every step, field, section and menu option shown has an English translation."""
    if result["type"] not in (FlowResultType.FORM, FlowResultType.MENU):
        return
    step = TRANSLATIONS[scope]["step"][result["step_id"]]
    assert step["title"]
    if result["type"] == FlowResultType.MENU:
        assert set(result["menu_options"]) <= set(step["menu_options"])
        return
    for marker, value in result["data_schema"].schema.items():
        if isinstance(value, section):
            sec = step["sections"][str(marker)]
            assert {str(m) for m in value.schema.schema} <= set(sec["data"]), marker
        else:
            assert str(marker) in step["data"], marker
    for error in (result.get("errors") or {}).values():
        assert error in TRANSLATIONS[scope]["error"], error


async def configure(hass: HomeAssistant, flow_id: str, data: dict[str, Any], scope: str = "config") -> Any:
    manager = hass.config_entries.flow if scope == "config" else hass.config_entries.options
    result = await manager.async_configure(flow_id, data)
    check_translations(result, scope)
    return result


def suggested(result: dict[str, Any], key: str) -> Any:
    """Suggested value of a top-level field of a form."""
    for marker in result["data_schema"].schema:
        if str(marker) == key:
            return (marker.description or {}).get("suggested_value")
    raise KeyError(key)


def suggested_section(result: dict[str, Any], name: str) -> dict[str, Any]:
    """Suggested values of the fields inside a form section (fields without one are left out)."""
    for marker, value in result["data_schema"].schema.items():
        if str(marker) == name and isinstance(value, section):
            return {
                str(m): m.description["suggested_value"]
                for m in value.schema.schema
                if (getattr(m, "description", None) or {}).get("suggested_value") is not None
            }
    raise KeyError(name)

"""Options flow: every menu step merges into the options, one reload per save, cleared optional fields."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.config_flow import OPTIONS_GROUPS, OPTIONS_MENU
from custom_components.heatpump_planner.const import DOMAIN

from .flow_helpers import (
    EMPTY_HP,
    INDOOR,
    NORDPOOL_URL,
    OM_FORECAST,
    OUTDOOR,
    OUTPUT,
    SUPPLY,
    configure,
    set_inputs,
    suggested_section,
)
from .runtime_helpers import price_attrs

OPTIONS = {
    "name": "Planner", "pump_type": "exhaust_air", "indoor_entities": [INDOOR], "outdoor_entity": OUTDOOR,
    "supply_entity": SUPPLY, "supply_kind": "calculated", "price_source": "nordpool", "nordpool_area": "SE3",
    "nordpool_currency": "SEK", "vat_pct": 25.0, "weather_source": "open_meteo", "day_target": 20.0,
}  # fmt: skip


@pytest.fixture
def setup_calls() -> Iterator[AsyncMock]:
    """Count entry setups (each reload sets the entry up once) without starting a planner."""
    with (
        patch("custom_components.heatpump_planner.async_setup_entry", return_value=True) as setup,
        patch("custom_components.heatpump_planner.async_unload_entry", return_value=True),
    ):
        yield setup


@pytest.fixture
async def entry(hass: HomeAssistant, setup_calls: AsyncMock) -> AsyncIterator[MockConfigEntry]:
    set_inputs(hass)
    e = MockConfigEntry(domain=DOMAIN, unique_id=OUTPUT, data={"output_entity": OUTPUT}, options=OPTIONS,
                        title="Planner")  # fmt: skip
    e.add_to_hass(hass)
    assert await hass.config_entries.async_setup(e.entry_id)
    await hass.async_block_till_done()
    setup_calls.reset_mock()
    yield e
    await hass.config_entries.async_unload(e.entry_id)  # while the unload patch is active


async def open_step(hass: HomeAssistant, entry: MockConfigEntry, step: str) -> Any:
    """The top menu, then (v0.4.7) the group that holds `step`, then the step."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.MENU and list(result["menu_options"]) == list(OPTIONS_MENU)
    group = next((g for g, steps in OPTIONS_GROUPS.items() if step in steps), None)
    if group is not None:
        result = await configure(hass, result["flow_id"], {"next_step_id": group}, "options")
        assert result["type"] == FlowResultType.MENU and step in result["menu_options"]
    return await configure(hass, result["flow_id"], {"next_step_id": step}, "options")


async def save(hass: HomeAssistant, result: Any, data: dict[str, Any]) -> Any:
    result = await configure(hass, result["flow_id"], data, "options")
    await hass.async_block_till_done()
    return result


STEPS = [
    ("outputs", {"offset_min": -2, "offset_max": 2.0, "fallback_offset": -1, "limits": {"daily_write_budget": 12}},
     {"offset_min": -2, "offset_max": 2, "fallback_offset": -1, "daily_write_budget": 12}),
    ("comfort_advanced", {"band_below": 0.5, "morning_ramp_h": 1.5, "workday_entity": "binary_sensor.workday"},
     {"band_below": 0.5, "morning_ramp_h": 1.5, "workday_entity": "binary_sensor.workday"}),
    ("learning", {"training_since": "2026-11-01 12:00:00", "fit_hour": "04:00:00", "prior_tau_h": 60},
     {"training_since": "2026-11-01 12:00:00", "fit_hour": "04:00:00", "prior_tau_h": 60}),
    ("safety", {"lease_enabled": True, "lease_kind": "mqtt"}, {"lease_enabled": True, "lease_kind": "mqtt"}),
    ("advanced", {"horizon_h": 24, "fine_block_min": "60", "stale": {"stale_outdoor_min": 45}},
     {"horizon_h": 24, "fine_block_min": 60, "stale_outdoor_min": 45}),
    ("heat_pump", {**EMPTY_HP, "state": {"dm_entity": "sensor.dm"}, "prior": {"design_heat_kw": 6.0}},
     {"dm_entity": "sensor.dm", "design_heat_kw": 6.0}),
    ("price_fallback", {"fallback_source": "none"}, {"fallback_source": "none"}),
    ("price_model", {"vat_pct": 25, "grid": {"grid_winter_months": ["1", "2"]}},
     {"vat_pct": 25, "grid_winter_months": [1, 2]}),
]  # fmt: skip


@pytest.mark.parametrize(("step", "data", "expected"), STEPS, ids=[s[0] for s in STEPS])
async def test_step_merges_and_reloads_once(
    hass: HomeAssistant, entry: MockConfigEntry, setup_calls: AsyncMock, step: str, data: dict[str, Any],
    expected: dict[str, Any],
) -> None:  # fmt: skip
    result = await open_step(hass, entry, step)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == step
    result = await save(hass, result, data)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert {k: entry.options[k] for k in expected} == expected
    assert {k: entry.options[k] for k in OPTIONS if k not in expected} == {
        k: v for k, v in OPTIONS.items() if k not in expected
    }
    assert setup_calls.call_count == 1


async def test_prefilled_and_cleared_optional_entity(
    hass: HomeAssistant, entry: MockConfigEntry, setup_calls: AsyncMock
) -> None:
    result = await open_step(hass, entry, "sensors")
    shown = {str(k): (k.description or {}).get("suggested_value") for k in result["data_schema"].schema}
    assert shown["outdoor_entity"] == OUTDOOR and shown["indoor_entities"] == [INDOOR]
    await save(hass, result, {"indoor_entities": [INDOOR], "supply_entity": SUPPLY, "indoor_stale_h": 12})
    assert "outdoor_entity" not in entry.options
    assert entry.options["indoor_stale_h"] == 12 and entry.options["supply_entity"] == SUPPLY
    assert "indoor_adjust" not in entry.options  # the per-sensor page is its own menu entry
    assert setup_calls.call_count == 1


async def test_indoor_sensor_offsets_weights_and_stale(
    hass: HomeAssistant, entry: MockConfigEntry, setup_calls: AsyncMock
) -> None:
    """Per-sensor settings (own menu entry) are stored by entity id and shown again prefilled."""
    second = "sensor.ceiling"
    hass.states.async_set(second, "19.4", {"unit_of_measurement": "°C", "device_class": "temperature"})
    result = await open_step(hass, entry, "sensors")
    await save(hass, result, {"indoor_entities": [INDOOR, second], "outdoor_entity": OUTDOOR,
                              "supply_entity": SUPPLY})  # fmt: skip
    assert setup_calls.call_count == 1  # saved by the sensors page alone
    result = await open_step(hass, entry, "indoor_sensors")
    assert result["step_id"] == "indoor_sensors"
    assert INDOOR in result["description_placeholders"]["sensors"]
    keys = {str(k) for k in result["data_schema"].schema}
    assert keys == {f"sensor_{i}_{f}" for i in (1, 2) for f in ("offset", "weight", "stale_min")}
    bad = await save(hass, result, {"sensor_1_weight": 0, "sensor_2_weight": 0})
    assert bad["errors"] == {"base": "indoor_weights_zero"}
    await save(hass, bad, {"sensor_1_offset": 0.0, "sensor_1_weight": 2.0, "sensor_1_stale_min": 120,
                           "sensor_2_offset": 0.7, "sensor_2_weight": 0.5})  # fmt: skip
    assert entry.options["indoor_adjust"] == {
        INDOOR: {"offset": 0.0, "weight": 2.0, "stale_min": 120},
        second: {"offset": 0.7, "weight": 0.5, "stale_min": None},
    }
    result = await open_step(hass, entry, "sensors")
    await save(hass, result, {"indoor_entities": [second, INDOOR], "outdoor_entity": OUTDOOR,
                              "supply_entity": SUPPLY})  # fmt: skip
    result = await open_step(hass, entry, "indoor_sensors")
    shown = {str(k): (k.description or {}).get("suggested_value") for k in result["data_schema"].schema}
    assert shown["sensor_1_offset"] == 0.7 and shown["sensor_2_weight"] == 2.0  # follows the new order
    assert shown["sensor_2_stale_min"] == 120


async def test_validation_errors(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    result = await open_step(hass, entry, "outputs")
    result = await configure(
        hass, result["flow_id"], {"offset_min": 2, "offset_max": -2, "limits": {}}, "options"
    )
    assert result["errors"] == {"base": "offset_range"}
    result = await open_step(hass, entry, "power_tariff")
    tariff = {"tariff_enabled": True, "day": {}, "night": {}}
    result = await configure(hass, result["flow_id"], tariff, "options")
    assert result["errors"] == {"meter_entity": "meter_required"}
    result = await configure(hass, result["flow_id"], {**tariff, "meter_entity": "sensor.meter"}, "options")
    assert result["errors"] == {"base": "rate_required"}
    result = await open_step(hass, entry, "hot_water")  # v0.4.8: no checkbox; the temperatures still checked
    bad = {"tank": {"hw_normal_start_c": 50, "hw_normal_stop_c": 45}}
    result = await configure(hass, result["flow_id"], bad, "options")
    assert result["errors"] == {"base": "hw_temperature_order"}


async def test_folded_fields_keep_their_option_keys(
    hass: HomeAssistant, entry: MockConfigEntry, setup_calls: AsyncMock
) -> None:
    """v0.4.7: write limits, tank details and floor output limits sit in collapsed sections; the options stay
    flat under their v0.4.6 keys, prefilled from and saved back to them."""
    stored = {**OPTIONS, "daily_write_budget": 30, "hw_tank_l": 300, "lower_max_writes_day": 6}
    hass.config_entries.async_update_entry(entry, options=stored)
    await hass.async_block_till_done()
    setup_calls.reset_mock()
    result = await open_step(hass, entry, "outputs")
    assert suggested_section(result, "limits")["daily_write_budget"] == 30
    await save(hass, result, {"offset_min": -3, "offset_max": 3, "fallback_offset": 0,
                              "limits": {"daily_write_budget": 30, "up_per_write": 2}})  # fmt: skip
    assert "limits" not in entry.options and entry.options["up_per_write"] == 2
    assert entry.options["daily_write_budget"] == 30 and setup_calls.call_count == 1
    result = await open_step(hass, entry, "hot_water")
    assert suggested_section(result, "tank")["hw_tank_l"] == 300
    result = await open_step(hass, entry, "lower_zone")
    assert suggested_section(result, "output_limits")["lower_max_writes_day"] == 6


async def test_power_tariff_sections(
    hass: HomeAssistant, entry: MockConfigEntry, setup_calls: AsyncMock
) -> None:
    result = await open_step(hass, entry, "power_tariff")
    await save(hass, result, {
        "tariff_enabled": True, "meter_entity": "sensor.meter", "interval_min": "15",
        "day": {"day_rate_entity": "sensor.day_rate", "day_weekdays": ["0", "1", "2", "3", "4"]},
        "night": {"night_enabled": False},
    })  # fmt: skip
    o = entry.options
    assert o["tariff_enabled"] is True and o["interval_min"] == 15 and o["day_weekdays"] == [0, 1, 2, 3, 4]
    assert o["day_rate_entity"] == "sensor.day_rate" and o["night_enabled"] is False and o["day_top_n"] == 1
    assert setup_calls.call_count == 1


async def test_hot_water_select_options(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.states.async_set("select.hw_mode", "Normal", {"options": ["Normal", "Engångshöjning", "3 timmar"]})
    result = await open_step(hass, entry, "hot_water")
    result = await configure(hass, result["flow_id"], {"hw_output_entity": "select.hw_mode", "tank": {}},
                             "options")  # fmt: skip
    assert result["step_id"] == "hw_boost_option"
    options = result["data_schema"].schema
    boost = next(v for k, v in options.items() if str(k) == "hw_boost_option")
    assert [o["value"] for o in boost.config["options"]] == ["Normal", "Engångshöjning", "3 timmar"]
    await save(hass, result, {"hw_boost_option": "Engångshöjning", "hw_normal_option": "Normal"})
    assert entry.options["hw_boost_option"] == "Engångshöjning" and "hw_enabled" not in entry.options


async def test_price_and_weather_menus(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker, setup_calls: AsyncMock
) -> None:
    now = int(dt_util.utcnow().timestamp())
    hass.states.async_set("sensor.prices", "1.0", price_attrs(now - now % 900 - 3600, days=2))
    result = await open_step(hass, entry, "price")
    assert result["type"] == FlowResultType.MENU
    result = await configure(hass, result["flow_id"], {"next_step_id": "price_entity"}, "options")
    result = await configure(hass, result["flow_id"], {"price_entity": "sensor.prices", "price_kind": "total"},
                             "options")  # fmt: skip
    assert result["step_id"] == "price_entity_details"
    await save(hass, result, {"price_attribute": "prices"})
    assert entry.options["price_source"] == "entity" and entry.options["price_attribute"] == "prices"
    assert entry.options["nordpool_area"] == "SE3"  # other source settings stay for a later switch back

    aioclient_mock.get(OM_FORECAST, status=500)
    result = await open_step(hass, entry, "weather")
    result = await configure(hass, result["flow_id"], {"next_step_id": "weather_open_meteo"}, "options")
    data = {"om_model": "metno_seamless", "lat_override": 59.33, "lon_override": 18.07}
    result = await configure(hass, result["flow_id"], data, "options")
    assert result["errors"] == {"base": "cannot_connect"}
    await save(hass, result, {**data, "skip_validation": True})
    assert entry.options["lat_override"] == 59.33 and entry.options["om_model"] == "metno_seamless"
    assert "skip_validation" not in entry.options
    assert setup_calls.call_count == 2

    aioclient_mock.get(NORDPOOL_URL, json={})
    result = await open_step(hass, entry, "price")
    result = await configure(hass, result["flow_id"], {"next_step_id": "price_nordpool"}, "options")
    await save(hass, result, {"nordpool_area": "SE4"})
    assert entry.options["price_source"] == "nordpool" and entry.options["nordpool_currency"] == "SEK"


async def test_learning_shows_regime_breaks(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    result = await open_step(hass, entry, "learning")
    assert result["description_placeholders"] == {"breaks": "-"}


async def test_first_spot_source_asks_for_price_model(
    hass: HomeAssistant, entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker, setup_calls: AsyncMock
) -> None:
    """Total entity → Nord Pool: VAT, tax and markup are asked for before saving (never silently 0)."""
    total = {k: v for k, v in OPTIONS.items() if k != "vat_pct"}
    total |= {"price_source": "entity", "price_entity": "sensor.prices", "price_kind": "total"}
    hass.config_entries.async_update_entry(entry, options=total)
    await hass.async_block_till_done()
    setup_calls.reset_mock()
    aioclient_mock.get(NORDPOOL_URL, json={})
    result = await open_step(hass, entry, "price")
    result = await configure(hass, result["flow_id"], {"next_step_id": "price_nordpool"}, "options")
    result = await configure(hass, result["flow_id"], {"nordpool_area": "SE3"}, "options")
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "price_model"
    assert entry.options["price_source"] == "entity"  # nothing saved yet
    await save(hass, result, {"vat_pct": 25, "energy_tax": 0.45, "grid": {}})
    assert entry.options["price_source"] == "nordpool"
    assert entry.options["vat_pct"] == 25 and entry.options["energy_tax"] == 0.45


async def test_hot_water_temperature_order(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    result = await open_step(hass, entry, "hot_water")
    result = await configure(
        hass, result["flow_id"], {"tank": {"hw_normal_start_c": 50, "hw_normal_stop_c": 45}}, "options"
    )
    assert result["errors"] == {"base": "hw_temperature_order"}

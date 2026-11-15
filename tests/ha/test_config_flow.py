"""Config flow: every source path, validation errors, skip_validation, checklist, duplicates, autodetect."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.autodetect import (
    suggest_gain_hint,
    suggest_inputs,
    suggest_pump_type,
)
from custom_components.heatpump_planner.const import DOMAIN

from .flow_helpers import (
    EMPTY_HP,
    INDOOR,
    NORDPOOL_URL,
    OM_FORECAST,
    OUTDOOR,
    OUTPUT,
    SUPPLY,
    check_translations,
    configure,
    set_inputs,
    suggested,
    suggested_section,
)
from .runtime_helpers import price_attrs

SENSORS = {"indoor_entities": [INDOOR], "outdoor_entity": OUTDOOR, "supply_entity": SUPPLY,
           "supply_kind": "calculated"}  # fmt: skip


@pytest.fixture(autouse=True)
async def no_setup(hass: HomeAssistant) -> AsyncIterator[None]:
    """Creating the entry must not start a planner in these tests."""
    with (
        patch("custom_components.heatpump_planner.async_setup_entry", return_value=True),
        patch("custom_components.heatpump_planner.async_unload_entry", return_value=True),
    ):
        yield
        for entry in hass.config_entries.async_entries(DOMAIN):
            await hass.config_entries.async_unload(entry.entry_id)


async def start(hass: HomeAssistant, **user: Any) -> Any:
    set_inputs(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    check_translations(result)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "user"
    return await configure(hass, result["flow_id"], {"name": "House", "output_entity": OUTPUT,
                                                     "pump_type": "exhaust_air", **user})  # fmt: skip


async def to_price_menu(hass: HomeAssistant) -> Any:
    result = await start(hass)
    assert result["step_id"] == "sensors"
    result = await configure(hass, result["flow_id"], SENSORS)
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "price_source"
    return result


async def finish(hass: HomeAssistant, result: Any, aioclient_mock: AiohttpClientMocker) -> Any:
    """From the weather menu to the created entry with defaults."""
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "weather_source"
    aioclient_mock.get(OM_FORECAST, json={"hourly": {}})
    fid = result["flow_id"]
    result = await configure(hass, fid, {"next_step_id": "weather_open_meteo"})
    result = await configure(hass, fid, {"om_model": "best_match"})
    assert result["step_id"] == "comfort"
    result = await configure(hass, fid, {})
    assert result["step_id"] == "heat_pump"
    result = await configure(hass, fid, EMPTY_HP)
    assert result["step_id"] == "pump_checklist"
    result = await configure(hass, fid, {"acknowledged": True})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return result


async def test_nordpool_path_creates_entry(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    hass.config.country = "SE"
    hass.config.latitude = 59.3
    result = await to_price_menu(hass)
    assert "price_ha_nordpool" not in result["menu_options"]  # no core nordpool entry
    fid = result["flow_id"]
    result = await configure(hass, fid, {"next_step_id": "price_nordpool"})
    assert suggested(result, "nordpool_area") == "SE3" and suggested(result, "nordpool_currency") == "SEK"
    aioclient_mock.get(NORDPOOL_URL, json={"multiAreaEntries": []})
    result = await configure(hass, fid, {"nordpool_area": "SE3", "nordpool_currency": "SEK"})
    assert result["step_id"] == "price_fallback"
    result = await configure(hass, fid, {"fallback_source": "none"})
    assert result["step_id"] == "price_model"
    defaults = result["data_schema"]({"grid": {}})
    assert defaults["vat_pct"] == 25.0 and defaults["energy_tax"] == 0.45
    assert defaults["grid"]["grid_winter_months"] == ["11", "12", "1", "2", "3"]
    result = await configure(hass, fid, {"markup_fixed": 0.05, "grid": {"grid_fee_day": 0.20, "grid_fee_night": 0.10,
                                                                        "grid_winter_factor": 1.5}})  # fmt: skip
    result = await finish(hass, result, aioclient_mock)
    assert result["title"] == "House"
    assert result["data"] == {"output_entity": OUTPUT}
    opts = result["options"]
    assert opts["price_source"] == "nordpool" and opts["nordpool_area"] == "SE3"
    assert opts["nordpool_currency"] == "SEK" and opts["markup_fixed"] == 0.05
    assert opts["grid_winter_months"] == [11, 12, 1, 2, 3] and opts["grid_fee_day"] == 0.20
    assert opts["weather_source"] == "open_meteo" and opts["indoor_entities"] == [INDOOR]
    assert opts["pump_type"] == "exhaust_air" and opts["day_target"] == 20.0
    assert "skip_validation" not in opts and "acknowledged" not in opts and "power" not in opts
    assert result["result"].unique_id == OUTPUT


@pytest.mark.parametrize(("mock", "error"), [({"status": 204}, "no_data"), ({"status": 500}, "cannot_connect"),
                                            ({"exc": TimeoutError()}, "cannot_connect")])  # fmt: skip
async def test_nordpool_errors_and_skip(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock: dict[str, Any], error: str
) -> None:
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    await configure(hass, fid, {"next_step_id": "price_nordpool"})
    aioclient_mock.get(NORDPOOL_URL, **mock)
    result = await configure(hass, fid, {"nordpool_area": "FI"})
    assert result["errors"] == {"base": error}
    assert "skip_validation" in {str(k) for k in result["data_schema"].schema}
    result = await configure(hass, fid, {"nordpool_area": "FI", "skip_validation": True})
    assert result["step_id"] == "price_fallback"


async def test_core_nordpool_path(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    np_entry = MockConfigEntry(domain="nordpool", data={"areas": ["SE3", "SE4"], "currency": "SEK"})
    np_entry.add_to_hass(hass)
    calls = async_mock_service(hass, "nordpool", "get_prices_for_date", supports_response=SupportsResponse.ONLY,
                               response={"SE3": [{"start": "2026-11-16T00:00:00+00:00",
                                                  "end": "2026-11-16T00:15:00+00:00", "price": 1000.0}]})  # fmt: skip
    result = await to_price_menu(hass)
    assert "price_ha_nordpool" in result["menu_options"]
    fid = result["flow_id"]
    result = await configure(hass, fid, {"next_step_id": "price_ha_nordpool"})
    result = await configure(hass, fid, {"nordpool_entry": np_entry.entry_id, "nordpool_area": "SE4"})
    assert result["errors"] == {"base": "no_data"}  # the response has no SE4 rows
    result = await configure(hass, fid, {"nordpool_entry": np_entry.entry_id, "nordpool_area": "SE3"})
    assert result["step_id"] == "price_fallback"
    assert calls[-1].data["areas"] == ["SE3"] and calls[-1].data["config_entry"] == np_entry.entry_id
    result = await configure(hass, fid, {"fallback_source": "none"})
    result = await configure(hass, fid, {"grid": {}})
    result = await finish(hass, result, aioclient_mock)
    opts = result["options"]
    assert opts["price_source"] == "ha_nordpool" and opts["nordpool_currency"] == "SEK"
    assert opts["nordpool_entry"] == np_entry.entry_id and opts["vat_pct"] == 25.0


async def test_price_entity_path_and_parse_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    now = int(dt_util.utcnow().timestamp())
    hass.states.async_set("sensor.prices", "1.0", price_attrs(now - now % 900 - 3600, days=2))
    hass.states.async_set("sensor.bad_prices", "1.0", {"foo": 1})
    hass.states.async_set("input_number.price", "1.0")
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    result = await configure(hass, fid, {"next_step_id": "price_entity"})
    result = await configure(hass, fid, {"price_entity": "input_number.price", "price_kind": "total"})
    assert result["errors"] == {"price_entity": "price_entity_domain"}  # only sensor and event entities
    result = await configure(hass, fid, {"price_entity": "sensor.bad_prices", "price_kind": "total"})
    assert result["step_id"] == "price_entity_details"
    result = await configure(hass, fid, {})
    assert result["errors"] == {"base": "price_parse_failed"}
    assert "no price list found" in result["description_placeholders"]["detected"]

    result = await configure(hass, fid, {"price_unit": "auto"})  # still failing: no skip for a local entity
    assert result["errors"] == {"base": "price_parse_failed"}
    flow = hass.config_entries.flow.async_get(fid)
    assert flow["step_id"] == "price_entity_details"


async def test_price_entity_total_shows_grid_only(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    now = int(dt_util.utcnow().timestamp())
    hass.states.async_set("sensor.prices", "1.0", price_attrs(now - now % 900 - 3600, days=2))
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    await configure(hass, fid, {"next_step_id": "price_entity"})
    result = await configure(hass, fid, {"price_entity": "sensor.prices", "price_kind": "total"})
    assert (
        suggested(result, "price_attribute") == "prices" and suggested(result, "price_value_key") == "total"
    )
    assert "'prices'" in result["description_placeholders"]["detected"]
    result = await configure(hass, fid, {"price_attribute": "prices", "price_unit": "auto"})
    assert result["step_id"] == "price_fallback"
    result = await configure(hass, fid, {"fallback_source": "none"})
    assert result["step_id"] == "price_model"
    assert [str(k) for k in result["data_schema"].schema] == ["grid"]
    result = await configure(hass, fid, {"grid": {}})
    result = await finish(hass, result, aioclient_mock)
    opts = result["options"]
    assert opts["price_source"] == "entity" and opts["price_entity"] == "sensor.prices"
    assert opts["price_attribute"] == "prices" and "vat_pct" not in opts


async def test_fallback_entity_spot(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    now = int(dt_util.utcnow().timestamp())
    hass.states.async_set("sensor.spot", "1.0", price_attrs(now - now % 900 - 3600, days=2))
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    aioclient_mock.get(NORDPOOL_URL, json={})
    await configure(hass, fid, {"next_step_id": "price_nordpool"})
    await configure(hass, fid, {"nordpool_area": "NO1"})
    result = await configure(hass, fid, {"fallback_source": "entity"})
    assert result["step_id"] == "fallback_entity"
    result = await configure(hass, fid, {"fallback_entity": "sensor.spot", "fallback_kind": "spot"})
    assert result["step_id"] == "fallback_entity_details"
    result = await configure(hass, fid, {"fallback_value_key": "total"})
    assert result["step_id"] == "price_model"
    assert result["data_schema"]({"grid": {}})["vat_pct"] == 25.0  # NO default
    result = await configure(hass, fid, {"grid": {}})
    result = await finish(hass, result, aioclient_mock)
    opts = result["options"]
    assert opts["fallback_source"] == "entity" and opts["fallback_kind"] == "spot"
    assert opts["fallback_value_key"] == "total" and opts["nordpool_currency"] == "NOK"


async def test_fallback_core_nordpool(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    np_entry = MockConfigEntry(domain="nordpool", data={"areas": ["SE3"], "currency": "SEK"})
    np_entry.add_to_hass(hass)
    async_mock_service(hass, "nordpool", "get_prices_for_date", supports_response=SupportsResponse.ONLY,
                       response={"SE3": [{"start": "x", "end": "y", "price": 1.0}]})  # fmt: skip
    now = int(dt_util.utcnow().timestamp())
    hass.states.async_set("sensor.prices", "1.0", price_attrs(now - now % 900 - 3600, days=2))
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    await configure(hass, fid, {"next_step_id": "price_entity"})
    await configure(hass, fid, {"price_entity": "sensor.prices", "price_kind": "total"})
    await configure(hass, fid, {})
    result = await configure(hass, fid, {"fallback_source": "ha_nordpool"})
    assert result["step_id"] == "fallback_ha_nordpool"
    result = await configure(hass, fid, {"fallback_nordpool_entry": np_entry.entry_id,
                                         "fallback_nordpool_area": "SE3"})  # fmt: skip
    assert result["step_id"] == "price_model"
    assert "vat_pct" in {str(k) for k in result["data_schema"].schema}  # spot fallback needs the composition
    result = await finish(hass, await configure(hass, fid, {"grid": {}}), aioclient_mock)
    opts = result["options"]
    assert opts["fallback_nordpool_area"] == "SE3" and opts["nordpool_currency"] == "SEK"


async def test_open_meteo_error_and_skip(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    aioclient_mock.get(NORDPOOL_URL, json={})
    await configure(hass, fid, {"next_step_id": "price_nordpool"})
    await configure(hass, fid, {"nordpool_area": "FI"})
    await configure(hass, fid, {"fallback_source": "none"})
    result = await configure(hass, fid, {"grid": {}})
    await configure(hass, fid, {"next_step_id": "weather_open_meteo"})
    aioclient_mock.get(OM_FORECAST, status=500)
    result = await configure(hass, fid, {"om_model": "icon_seamless"})
    assert result["errors"] == {"base": "cannot_connect"}
    result = await configure(hass, fid, {"om_model": "icon_seamless", "skip_validation": True})
    assert result["step_id"] == "comfort"


async def test_weather_entity(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    rows = [{"datetime": f"2026-11-16T{h:02d}:00:00+00:00", "temperature": 1.0} for h in range(24)]
    async_mock_service(hass, "weather", "get_forecasts", supports_response=SupportsResponse.ONLY,
                       response={"weather.home": {"forecast": rows}, "weather.short": {"forecast": rows[:6]}})  # fmt: skip
    hass.states.async_set("weather.daily", "cloudy", {"supported_features": 1})
    hass.states.async_set("weather.short", "cloudy", {"supported_features": 3})
    hass.states.async_set("weather.home", "cloudy", {"supported_features": 3})
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    aioclient_mock.get(NORDPOOL_URL, json={})
    await configure(hass, fid, {"next_step_id": "price_nordpool"})
    await configure(hass, fid, {"nordpool_area": "FI"})
    await configure(hass, fid, {"fallback_source": "none"})
    await configure(hass, fid, {"grid": {}})
    await configure(hass, fid, {"next_step_id": "weather_entity"})
    result = await configure(hass, fid, {"weather_entity": "weather.daily"})
    assert result["errors"] == {"base": "weather_no_hourly"}
    assert "skip_validation" not in {str(k) for k in result["data_schema"].schema}
    result = await configure(hass, fid, {"weather_entity": "weather.short"})
    assert result["errors"] == {"base": "weather_no_data"}
    result = await configure(
        hass, fid, {"weather_entity": "weather.home", "radiation_source": "cloud_estimate"}
    )
    assert result["step_id"] == "comfort"
    await configure(hass, fid, {})
    await configure(hass, fid, EMPTY_HP)
    result = await configure(hass, fid, {"acknowledged": True})
    assert result["options"]["weather_source"] == "entity"
    assert result["options"]["radiation_source"] == "cloud_estimate"


async def _to_comfort(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> str:
    result = await to_price_menu(hass)
    fid = result["flow_id"]
    aioclient_mock.get(NORDPOOL_URL, json={})
    aioclient_mock.get(OM_FORECAST, json={})
    for data in ({"next_step_id": "price_nordpool"}, {"nordpool_area": "FI"}, {"fallback_source": "none"},
                 {"grid": {}}, {"next_step_id": "weather_open_meteo"}, {}):  # fmt: skip
        result = await configure(hass, fid, data)
    assert result["step_id"] == "comfort"
    return fid


async def test_comfort_validation_heat_pump_and_checklist(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    fid = await _to_comfort(hass, aioclient_mock)
    result = await configure(hass, fid, {"day_target": 20.0, "comfort_min": 19.8})
    assert result["errors"] == {"comfort_min": "floor_above_band"}
    result = await configure(hass, fid, {"day_target": 19.0, "comfort_min": 18.0, "quiet_floor": 17.5})
    assert result["errors"] == {"quiet_floor": "quiet_floor_low"}
    result = await configure(hass, fid, {"day_target": 19.0, "comfort_min": 18.0, "quiet_enabled": True,
                                         "quiet_setback": 2.0, "quiet_floor": 18.5})  # fmt: skip
    assert result["step_id"] == "heat_pump"
    hass.states.async_set("sensor.power", "1.0", {"device_class": "power", "unit_of_measurement": "kW"})
    result = await configure(hass, fid, {**EMPTY_HP, "power": {"power_entity": "sensor.power"},
                                         "prior": {"offset_gain_hint": 1.6}})  # fmt: skip
    assert result["step_id"] == "pump_checklist"
    result = await configure(hass, fid, {"acknowledged": False})
    assert result["errors"] == {"base": "not_acknowledged"}
    result = await configure(hass, fid, {"acknowledged": True})
    opts = result["options"]
    assert opts["power_entity"] == "sensor.power" and opts["offset_gain_hint"] == 1.6
    assert opts["quiet_enabled"] is True and opts["quiet_floor"] == 18.5 and opts["design_heat_kw"] == 5.0


@pytest.mark.parametrize(("state", "attrs", "error"), [
    ("abc", {"min": -10, "max": 10, "step": 1}, "output_not_numeric"),
    ("0", {"min": -10}, "output_no_range"),
    ("0", {"min": 0, "max": 1, "step": 0.5}, "output_range_small"),
])  # fmt: skip
async def test_output_validation(hass: HomeAssistant, state: str, attrs: dict[str, Any], error: str) -> None:
    set_inputs(hass, output=state, attrs=attrs)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await configure(hass, result["flow_id"], {"name": "x", "output_entity": OUTPUT,
                                                       "pump_type": "other"})  # fmt: skip
    assert result["errors"] == {"output_entity": error}


async def test_sensor_validation(hass: HomeAssistant, freezer: Any) -> None:
    result = await start(hass)
    fid = result["flow_id"]
    hass.states.async_set("sensor.hot", "60", {"device_class": "temperature"})
    result = await configure(hass, fid, {**SENSORS, "indoor_entities": [INDOOR, "sensor.hot"]})
    assert result["errors"] == {"indoor_entities": "indoor_implausible"}
    five = ["sensor.a", "sensor.b", "sensor.c", "sensor.d", "sensor.e"]
    for eid in five:
        hass.states.async_set(eid, "20", {"device_class": "temperature"})
    result = await configure(hass, fid, {**SENSORS, "indoor_entities": five})
    assert result["errors"] == {"indoor_entities": "indoor_count"}
    hass.states.async_set("sensor.cold", "-60", {"device_class": "temperature"})
    result = await configure(hass, fid, {**SENSORS, "outdoor_entity": "sensor.cold"})
    assert result["errors"] == {"outdoor_entity": "outdoor_implausible"}
    result = await configure(hass, fid, {**SENSORS, "supply_entity": "sensor.cold"})
    assert result["errors"] == {"supply_entity": "supply_implausible"}
    freezer.tick(2 * 86400)  # nothing reported for 48 h: warn once, then accept
    result = await configure(hass, fid, SENSORS)
    assert result["errors"] == {"base": "indoor_not_recent"}
    result = await configure(hass, fid, SENSORS)
    assert result["type"] == FlowResultType.MENU


async def test_duplicate_output_aborts(hass: HomeAssistant) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=OUTPUT, data={"output_entity": OUTPUT}).add_to_hass(hass)
    result = await start(hass)
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "already_configured"


_C = {"unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"}
_W = {"unit_of_measurement": "W", "device_class": "power", "state_class": "measurement"}
_KW = {"unit_of_measurement": "kW", "device_class": "power", "state_class": "measurement"}
_HZ = {"unit_of_measurement": "Hz", "state_class": "measurement"}
_KWH = {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"}
_HOURS = {"unit_of_measurement": "h", "device_class": "duration", "state_class": "total_increasing"}
# A NIBE exhaust-air pump over MQTT as it really reports: (domain, object id, name, state, attributes)
_HP1 = (
    ("number", "hp1_heating_curve_offset", "Heating curve offset", "0", {"min": -10, "max": 10, "step": 1}),
    ("sensor", "hp1_bt1_outdoor_temperature", "BT1 Outdoor Temperature", "2.6", _C),
    ("sensor", "hp1_mean_outdoor_temperature", "Mean Outdoor Temperature", "2.2", _C),
    ("sensor", "hp1_calculated_supply_temperature_s1", "Calculated Supply Temperature S1", "27.9", _C),
    ("sensor", "hp1_bt2_supply_line_temperature", "BT2 Supply Line Temperature", "unknown", _C),
    ("sensor", "hp1_bt61_supply_radiator_temperature", "BT61 Supply Radiator Temperature", "29.5", _C),
    ("sensor", "hp1_bt62_return_radiator_temperature", "BT62 Return Radiator Temperature", "27.1", _C),
    ("sensor", "hp1_bt50_room_temperature", "BT50 Room Temperature", "22.6", _C),
    ("sensor", "hp1_bt6_hot_water_load", "BT6 Hot Water Load", "50.4", _C),
    ("sensor", "hp1_bt7_hot_water_top", "BT7 Hot Water Top", "unknown", _C),  # register not polled
    ("sensor", "hp1_compressor_input_power", "Compressor Input Power", "380", _W),
    ("sensor", "hp1_compressor_frequency", "Compressor Frequency", "24.9", _HZ),
    ("sensor", "hp1_compressor_current_max_frequency", "Compressor Current Max Frequency", "97", _HZ),
    ("sensor", "hp1_max_compressor_frequency", "Max Compressor Frequency", "120", {"unit_of_measurement": "Hz"}),
    ("sensor", "hp1_min_compressor_frequency", "Min Compressor Frequency", "20", {"unit_of_measurement": "Hz"}),
    ("sensor", "hp1_degree_minutes", "Degree Minutes", "-233.1", {"state_class": "measurement"}),
    ("sensor", "hp1_dm_start_heating", "DM Start Heating", "-60", {}),
    ("sensor", "hp1_dm_diff_start_addition", "DM Diff Start Addition", "640", {}),
    ("sensor", "hp1_priority", "Priority", "Heating", {}),
    ("sensor", "hp1_compressor_energy_total", "Compressor Energy Total", "25000.5", _KWH),
    ("sensor", "hp1_compressor_starts", "Compressor Starts", "15000", {"state_class": "total_increasing"}),
    ("sensor", "hp1_compressor_operating_time", "Compressor Operating Time", "30000", _HOURS),
    ("sensor", "hp1_int_el_add_operating_time", "Int. el.add. Operating Time", "812.5", _HOURS),
    ("sensor", "hp1_int_el_add_power", "Int. el.add. Power", "0", _KW),
    ("sensor", "hp1_max_int_add_power_setting", "Max Int. Add. Power Setting", "6.5",
     {"unit_of_measurement": "kW", "device_class": "power"}),
    ("sensor", "hp1_heat_meter_heating", "Heat Meter Heating", "unknown", _KWH),
    ("sensor", "hp1_eb100_be1_current", "EB100-BE1 Current", "4.7", {"unit_of_measurement": "A"}),
    ("sensor", "hp1_fan_mode", "Fan Mode", "Normal", {}),
    ("sensor", "hp1_alarm", "Alarm", "No alarm", {}),
    ("sensor", "hp1_fuse_size", "Fuse Size", "20", {"unit_of_measurement": "A"}),
)  # fmt: skip
# Template sensors without a device that share the device's prefix
_HP1_LOOSE = (
    ("sensor", "hp1_eleffekt", "HP1 Eleffekt", "380", _W),
    ("sensor", "hp1_total_electrical_power", "House power", "1368", _W),
    ("sensor", "hp1_elpatron_energi", "HP1 Elpatron energi", "1.13", _KWH),
    ("sensor", "hp1_outdoor_temperature_filtered", "HP1 outdoor filtered", "2.5", _C),
)
HP1_OUTPUT = "number.hp1_heating_curve_offset"


def _hp1(hass: HomeAssistant) -> None:
    """The pump above: an MQTT device with its entities and states, plus device-less template sensors."""
    host = MockConfigEntry(domain="mqtt")
    host.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=host.entry_id, identifiers={("mqtt", "hp1")}, manufacturer="NIBE", model="F730"
    )
    ent_reg = er.async_get(hass)
    for rows, platform, device_id in ((_HP1, "mqtt", device.id), (_HP1_LOOSE, "template", None)):
        for domain, object_id, name, state, attrs in rows:
            ent_reg.async_get_or_create(domain, platform, object_id, suggested_object_id=object_id,
                                        device_id=device_id, original_name=name,
                                        config_entry=host if device_id else None)  # fmt: skip
            hass.states.async_set(f"{domain}.{object_id}", state, {**attrs, "friendly_name": name})


async def test_autodetect_real_device(hass: HomeAssistant) -> None:
    """Units, counters, settings and unknown states as a real pump reports them (the v0.1.0 symptoms: the
    heater's operating-time counter as its power, the unpolled BT7 as hot water, no power sensor)."""
    _hp1(hass)
    assert suggest_inputs(hass, HP1_OUTPUT) == {
        "outdoor_entity": "sensor.hp1_bt1_outdoor_temperature",  # device first, not the mean or a template
        "supply_entity": "sensor.hp1_calculated_supply_temperature_s1",
        "supply_kind": "calculated",
        "supply_measured_entity": "sensor.hp1_bt61_supply_radiator_temperature",  # BT2 is unknown
        "power_entity": "sensor.hp1_eleffekt",  # template without a device; not the house total
        "compressor_power_entity": "sensor.hp1_compressor_input_power",
        "aux_power_entity": "sensor.hp1_int_el_add_power",  # not the hours counter, the setting or the kWh
        "dm_entity": "sensor.hp1_degree_minutes",
        "compressor_freq_entity": "sensor.hp1_compressor_frequency",
        "max_freq_entity": "sensor.hp1_compressor_current_max_frequency",  # the live limit, not the setting
        "hw_active_entity": "sensor.hp1_priority",
        "hw_temp_entity": "sensor.hp1_bt6_hot_water_load",  # BT7 is unknown
        "adjacent_entity": "sensor.hp1_bt50_room_temperature",
    }
    # with values everywhere the preferred keyword wins; without a live limit the static setting is next
    hass.states.async_set("sensor.hp1_bt7_hot_water_top", "51.0", _C)
    hass.states.async_set("sensor.hp1_bt2_supply_line_temperature", "30.1", _C)
    hass.states.async_set("sensor.hp1_compressor_current_max_frequency", "unavailable", _HZ)
    out = suggest_inputs(hass, HP1_OUTPUT)
    assert out["hw_temp_entity"] == "sensor.hp1_bt7_hot_water_top"
    assert out["supply_measured_entity"] == "sensor.hp1_bt2_supply_line_temperature"
    assert out["max_freq_entity"] == "sensor.hp1_max_compressor_frequency"
    # no heater power sensor at all: nothing rather than a counter, setting or energy sensor
    er.async_get(hass).async_remove("sensor.hp1_int_el_add_power")
    hass.states.async_remove("sensor.hp1_int_el_add_power")
    assert "aux_power_entity" not in suggest_inputs(hass, HP1_OUTPUT)


async def test_autodetect_real_device_in_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The sensors step and the sectioned heat-pump step show the corrected suggestions (where v0.1.0 showed
    the heater's hours counter, the unpolled BT7 and no power sensor)."""
    _hp1(hass)
    set_inputs(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    fid = result["flow_id"]
    result = await configure(
        hass, fid, {"name": "x", "output_entity": HP1_OUTPUT, "pump_type": "exhaust_air"}
    )
    assert suggested(result, "outdoor_entity") == "sensor.hp1_bt1_outdoor_temperature"
    assert suggested(result, "supply_entity") == "sensor.hp1_calculated_supply_temperature_s1"
    aioclient_mock.get(NORDPOOL_URL, json={})
    aioclient_mock.get(OM_FORECAST, json={})
    sensors = {"indoor_entities": [INDOOR], "outdoor_entity": "sensor.hp1_bt1_outdoor_temperature",
               "supply_entity": "sensor.hp1_calculated_supply_temperature_s1", "supply_kind": "calculated"}  # fmt: skip
    for data in (sensors, {"next_step_id": "price_nordpool"}, {"nordpool_area": "FI"}, {"fallback_source": "none"},
                 {"grid": {}}, {"next_step_id": "weather_open_meteo"}, {}, {}):  # fmt: skip
        result = await configure(hass, fid, data)
    assert result["step_id"] == "heat_pump"
    assert suggested_section(result, "power") == {
        "power_entity": "sensor.hp1_eleffekt",
        "compressor_power_entity": "sensor.hp1_compressor_input_power",
        "aux_power_entity": "sensor.hp1_int_el_add_power",
    }
    assert suggested_section(result, "state") == {
        "dm_entity": "sensor.hp1_degree_minutes",
        "compressor_freq_entity": "sensor.hp1_compressor_frequency",
        "max_freq_entity": "sensor.hp1_compressor_current_max_frequency",
        "hw_active_entity": "sensor.hp1_priority",
        "hw_temp_entity": "sensor.hp1_bt6_hot_water_load",
    }
    assert suggested_section(result, "zone") == {"adjacent_entity": "sensor.hp1_bt50_room_temperature"}
    assert suggested_section(result, "supply") == {
        "supply_measured_entity": "sensor.hp1_bt61_supply_radiator_temperature"
    }


async def test_autodetect_after_a_rename(hass: HomeAssistant) -> None:
    """One renamed entity on the pump's device does not hide the device-less template power sensor."""
    _hp1(hass)
    er.async_get(hass).async_update_entity("sensor.hp1_fan_mode", new_entity_id="sensor.ventilation_mode")
    assert suggest_inputs(hass, HP1_OUTPUT)["power_entity"] == "sensor.hp1_eleffekt"


def _nibe_device(hass: HomeAssistant) -> None:
    """Registry entries only (no states yet): units and device classes come from the registry."""
    host = MockConfigEntry(domain="mqtt")
    host.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=host.entry_id, identifiers={("mqtt", "hp1")}, manufacturer="NIBE", model="F730"
    )
    ent_reg = er.async_get(hass)
    temp, power, hz = ("°C", "temperature"), ("W", "power"), ("Hz", None)
    for domain, object_id, name, unit in (
        ("number", "nibe_hp_heating_curve_offset", "Heating curve offset", (None, None)),
        ("sensor", "nibe_hp_bt1_outdoor_temperature", "BT1 Outdoor temperature", temp),
        ("sensor", "nibe_hp_bt1_average", "BT1 average", temp),
        ("sensor", "nibe_hp_calculated_supply_temperature_s1", "Calculated supply S1", temp),
        ("sensor", "nibe_hp_bt61_supply", "BT61 Supply", temp),
        ("sensor", "nibe_hp_eleffekt", "Eleffekt", power),
        ("sensor", "nibe_hp_total_electrical_power", "Total electrical power", power),
        ("sensor", "nibe_hp_compressor_input_power", "Compressor input power", power),
        ("sensor", "nibe_hp_int_el_add_power", "Int el add power", ("kW", "power")),
        ("sensor", "nibe_hp_degree_minutes", "Degree minutes", (None, None)),
        ("sensor", "nibe_hp_compressor_frequency", "Compressor frequency", hz),
        ("sensor", "nibe_hp_max_compressor_frequency", "Max compressor frequency", hz),
        ("sensor", "nibe_hp_priority", "Priority", (None, None)),
        ("sensor", "nibe_hp_bt7_hot_water_top", "BT7 Hot water top", temp),
        ("sensor", "nibe_hp_bt50_room_temperature", "BT50 Room temperature", temp),
        ("sensor", "nibe_hp_bt12_condenser_out", "BT12 Condenser out", temp),
    ):
        ent_reg.async_get_or_create(domain, "mqtt", object_id, suggested_object_id=object_id,
                                    device_id=device.id, original_name=name, unit_of_measurement=unit[0],
                                    original_device_class=unit[1])  # fmt: skip


async def test_autodetect_fake_registry(hass: HomeAssistant) -> None:
    _nibe_device(hass)
    out = suggest_inputs(hass, "number.nibe_hp_heating_curve_offset")
    assert out == {
        "outdoor_entity": "sensor.nibe_hp_bt1_outdoor_temperature",
        "supply_entity": "sensor.nibe_hp_calculated_supply_temperature_s1",
        "supply_kind": "calculated",
        "supply_measured_entity": "sensor.nibe_hp_bt61_supply",
        "power_entity": "sensor.nibe_hp_eleffekt",
        "compressor_power_entity": "sensor.nibe_hp_compressor_input_power",
        "aux_power_entity": "sensor.nibe_hp_int_el_add_power",
        "dm_entity": "sensor.nibe_hp_degree_minutes",
        "compressor_freq_entity": "sensor.nibe_hp_compressor_frequency",
        "max_freq_entity": "sensor.nibe_hp_max_compressor_frequency",
        "hw_active_entity": "sensor.nibe_hp_priority",
        "hw_temp_entity": "sensor.nibe_hp_bt7_hot_water_top",
        "adjacent_entity": "sensor.nibe_hp_bt50_room_temperature",
    }
    hass.states.async_set("number.nibe_hp_heating_curve_offset", "0", {"min": -10, "max": 10, "step": 1})
    assert suggest_pump_type(hass) == "exhaust_air"
    assert suggest_gain_hint(hass, "number.nibe_hp_heating_curve_offset") == {"offset_gain_hint": 1.6}
    assert suggest_inputs(hass, "number.unknown") == {} and suggest_gain_hint(hass, "number.unknown") == {}


async def test_autodetect_without_device_and_in_flow(hass: HomeAssistant) -> None:
    """Without a device (YAML MQTT entities) the object-id prefix is used; the flow shows the suggestions."""
    hass.states.async_set("number.heatpump_offset", "0", {"min": -10, "max": 10, "step": 1})
    hass.states.async_set("sensor.heatpump_outdoor", "1.0", {"device_class": "temperature"})
    hass.states.async_set("sensor.heatpump_degree_minutes", "-300")
    hass.states.async_set("sensor.other_outdoor", "1.0", {"device_class": "temperature"})
    set_inputs(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert suggest_pump_type(hass) == "other"
    result = await configure(hass, result["flow_id"], {"name": "x", "output_entity": "number.heatpump_offset",
                                                       "pump_type": "other"})  # fmt: skip
    assert suggested(result, "outdoor_entity") == "sensor.heatpump_outdoor"
    assert suggest_inputs(hass, "number.heatpump_offset")["dm_entity"] == "sensor.heatpump_degree_minutes"

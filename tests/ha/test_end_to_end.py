"""End to end: a fully configured example setup (synthetic entities, mocked Nord Pool and Open-Meteo), shadow
ticks with zero state-changing calls, then live with exactly one bounded write after the grace period."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_COMFORT_MIN,
    CONF_COMPRESSOR_FREQ_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DAY_END,
    CONF_DAY_RATE_ENTITY,
    CONF_DAY_START,
    CONF_DAY_TARGET,
    CONF_DM_ENTITY,
    CONF_EARLY_START_EARLIEST,
    CONF_EARLY_START_ENTITY,
    CONF_ENERGY_TAX,
    CONF_FALLBACK_ATTRIBUTE,
    CONF_FALLBACK_ENTITY,
    CONF_FALLBACK_KIND,
    CONF_FALLBACK_OFFSET,
    CONF_FALLBACK_SOURCE,
    CONF_FALLBACK_VALUE_KEY,
    CONF_GRID_DAY_END,
    CONF_GRID_DAY_START,
    CONF_GRID_FEE_DAY,
    CONF_GRID_FEE_ENTITY,
    CONF_GRID_FEE_ENTITY_INCLUDES_TAX,
    CONF_GRID_FEE_NIGHT,
    CONF_GRID_WINTER_FACTOR,
    CONF_GRID_WINTER_MONTHS,
    CONF_HP_POWER_FOR_BASE,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_ACTIVE_STATES,
    CONF_HW_ENABLED,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INTERVAL_MIN,
    CONF_LEASE_ENABLED,
    CONF_LEASE_KIND,
    CONF_MARKUP_FIXED,
    CONF_MAX_FREQ_ENTITY,
    CONF_METER_ENTITY,
    CONF_NIGHT_END,
    CONF_NIGHT_RATE_ENTITY,
    CONF_NIGHT_START,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_OFFSET_GAIN_HINT,
    CONF_OFFSET_MAX,
    CONF_OFFSET_MIN,
    CONF_OM_MODEL,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_PRICE_SOURCE,
    CONF_PUMP_TYPE,
    CONF_QUIET_ENABLED,
    CONF_QUIET_END_WEEKDAY,
    CONF_QUIET_END_WEEKEND,
    CONF_QUIET_FLOOR,
    CONF_QUIET_SETBACK,
    CONF_QUIET_START,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_SUPPLY_MEASURED_ENTITY,
    CONF_TARIFF_ENABLED,
    CONF_VAT_PCT,
    CONF_WEATHER_SOURCE,
    DOMAIN,
)
from custom_components.heatpump_planner.core.types import ControlTier, Mode
from custom_components.heatpump_planner.providers import price_nordpool

from .runtime_helpers import advance, mock_open_meteo, price_attrs, ts

TZ = "Europe/Stockholm"
CET = ZoneInfo("Europe/Oslo")
START = datetime(2026, 11, 16, 11, 1, 0, tzinfo=UTC)  # Monday 12:01 local
NP_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
OUTPUT = "number.hp_curve_offset"
OUTPUT_ATTRS = {"min": -10, "max": 10, "step": 1}
INDOOR = ("sensor.room_a_temperature", "sensor.room_b_temperature")
FALLBACK = "sensor.price_list"
STATES: dict[str, tuple[str, dict[str, Any]]] = {
    INDOOR[0]: ("19.4", {"unit_of_measurement": "°C"}),
    INDOOR[1]: ("19.4", {"unit_of_measurement": "°C"}),
    "sensor.hp_outdoor": ("0.0", {"unit_of_measurement": "°C"}),
    "sensor.hp_calculated_supply": ("31.0", {"unit_of_measurement": "°C"}),
    "sensor.hp_supply_bt61": ("30.5", {"unit_of_measurement": "°C"}),
    "sensor.hp_power": ("0.9", {"unit_of_measurement": "kW"}),
    "sensor.hp_compressor_power": ("0.85", {"unit_of_measurement": "kW"}),
    "sensor.hp_aux_power": ("0.0", {"unit_of_measurement": "kW"}),
    "sensor.hp_degree_minutes": ("-300", {}),
    "sensor.hp_compressor_frequency": ("45", {"unit_of_measurement": "Hz"}),
    "sensor.hp_max_compressor_frequency": ("94", {"unit_of_measurement": "Hz"}),
    "sensor.hp_priority": ("Värme", {}),
    "sensor.hp_hot_water_temperature": ("48.0", {"unit_of_measurement": "°C"}),
    "sensor.hp_adjacent_zone": ("22.0", {"unit_of_measurement": "°C"}),
    "sensor.grid_fee_now": ("0.45", {"unit_of_measurement": "SEK/kWh"}),
    "sensor.house_meter": ("1.4", {"unit_of_measurement": "kW"}),
    "sensor.power_rate_day": ("50.0", {"unit_of_measurement": "SEK/kW"}),
    "sensor.power_rate_night": ("20.0", {"unit_of_measurement": "SEK/kW"}),
    "input_boolean.night_mode": ("off", {}),
}
OPTIONS: dict[str, Any] = {  # every optional feature on, synthetic entity ids
    CONF_OFFSET_MIN: -3, CONF_OFFSET_MAX: 3, CONF_FALLBACK_OFFSET: 0,
    CONF_PUMP_TYPE: "exhaust_air", CONF_OFFSET_GAIN_HINT: 1.6,
    CONF_INDOOR_ENTITIES: list(INDOOR), CONF_OUTDOOR_ENTITY: "sensor.hp_outdoor",
    CONF_SUPPLY_ENTITY: "sensor.hp_calculated_supply", CONF_SUPPLY_KIND: "calculated",
    CONF_SUPPLY_MEASURED_ENTITY: "sensor.hp_supply_bt61",
    CONF_POWER_ENTITY: "sensor.hp_power", CONF_COMPRESSOR_POWER_ENTITY: "sensor.hp_compressor_power",
    CONF_AUX_POWER_ENTITY: "sensor.hp_aux_power", CONF_DM_ENTITY: "sensor.hp_degree_minutes",
    CONF_COMPRESSOR_FREQ_ENTITY: "sensor.hp_compressor_frequency",
    CONF_MAX_FREQ_ENTITY: "sensor.hp_max_compressor_frequency",
    CONF_HW_ACTIVE_ENTITY: "sensor.hp_priority", CONF_HW_ACTIVE_STATES: ["Varmvatten"],
    CONF_HW_TEMP_ENTITY: "sensor.hp_hot_water_temperature", CONF_ADJACENT_ENTITY: "sensor.hp_adjacent_zone",
    CONF_PRICE_SOURCE: "nordpool", CONF_NORDPOOL_AREA: "SE3", CONF_NORDPOOL_CURRENCY: "SEK",
    CONF_VAT_PCT: 25.0, CONF_MARKUP_FIXED: 0.05, CONF_ENERGY_TAX: 0.45,
    CONF_GRID_FEE_DAY: 0.20, CONF_GRID_FEE_NIGHT: 0.10, CONF_GRID_DAY_START: "07:00:00",
    CONF_GRID_DAY_END: "22:00:00", CONF_GRID_WINTER_MONTHS: [11, 12, 1, 2, 3], CONF_GRID_WINTER_FACTOR: 1.5,
    CONF_GRID_FEE_ENTITY: "sensor.grid_fee_now", CONF_GRID_FEE_ENTITY_INCLUDES_TAX: True,
    CONF_FALLBACK_SOURCE: "entity", CONF_FALLBACK_ENTITY: FALLBACK, CONF_FALLBACK_ATTRIBUTE: "prices",
    CONF_FALLBACK_VALUE_KEY: "total", CONF_FALLBACK_KIND: "total",
    CONF_WEATHER_SOURCE: "open_meteo", CONF_OM_MODEL: "best_match",
    CONF_DAY_TARGET: 20.0, CONF_COMFORT_MIN: 19.0, CONF_QUIET_ENABLED: True, CONF_QUIET_START: "22:00:00",
    CONF_QUIET_END_WEEKDAY: "06:30:00", CONF_QUIET_END_WEEKEND: "08:00:00", CONF_QUIET_SETBACK: 1.5,
    CONF_QUIET_FLOOR: 19.5, CONF_EARLY_START_ENTITY: "input_boolean.night_mode",
    CONF_EARLY_START_EARLIEST: "18:00:00",
    CONF_TARIFF_ENABLED: True, CONF_METER_ENTITY: "sensor.house_meter", CONF_INTERVAL_MIN: 60,
    CONF_DAY_RATE_ENTITY: "sensor.power_rate_day", CONF_DAY_START: "07:00:00", CONF_DAY_END: "22:00:00",
    CONF_NIGHT_RATE_ENTITY: "sensor.power_rate_night", CONF_NIGHT_START: "22:00:00",
    CONF_NIGHT_END: "07:00:00", CONF_HP_POWER_FOR_BASE: "sensor.hp_power",
    CONF_LEASE_ENABLED: True, CONF_LEASE_KIND: "mqtt",
    CONF_HW_ENABLED: False,
}  # fmt: skip
STATE_CHANGING = {
    ("number", "set_value"),
    ("input_number", "set_value"),
    ("select", "select_option"),
    ("input_select", "select_option"),
    ("switch", "turn_on"),
    ("switch", "turn_off"),
    ("input_boolean", "turn_on"),
    ("input_boolean", "turn_off"),
    ("mqtt", "publish"),
    ("counter", "increment"),
    ("input_datetime", "set_datetime"),
}


@pytest.fixture(autouse=True)
def no_tomorrow_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_nordpool, "TOMORROW_JITTER_S", 0)


def dayahead(day: date) -> dict[str, Any]:
    """Synthetic 96-slot DayAheadPrices payload (SEK/MWh) with a morning and an evening peak."""
    start = datetime(day.year, day.month, day.day, tzinfo=CET)
    entries = []
    for i in range(96):
        s = start + timedelta(minutes=15 * i)
        h = i / 4
        value = 400 + 500 * math.exp(-((h - 8) ** 2) / 3) + 700 * math.exp(-((h - 18) ** 2) / 3)
        entries.append({
            "deliveryStart": s.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "deliveryEnd": (s + timedelta(minutes=15)).astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "entryPerArea": {"SE3": round(value, 2)},
        })  # fmt: skip
    return {"multiAreaEntries": entries, "areaStates": [{"state": "Final", "areas": ["SE3"]}]}


async def _setup(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker) -> MockConfigEntry:
    await hass.config.async_set_time_zone(TZ)
    freezer.move_to(START)
    now = ts(START)
    for eid, (state, attrs) in STATES.items():
        hass.states.async_set(eid, state, attrs)
    hass.states.async_set(OUTPUT, "-3", OUTPUT_ATTRS)  # where a previous controller left it
    hass.states.async_set(FALLBACK, "1.5", price_attrs(now - now % 86400 - 86400, base=1.5))
    for k in range(-1, 3):
        day = (START + timedelta(days=k)).astimezone(CET).date()
        aioclient_mock.get(f"{NP_URL}?date={day.isoformat()}", json=dayahead(day))
    mock_open_meteo(aioclient_mock, now)
    entry = MockConfigEntry(
        domain=DOMAIN, title="Heat pump planner", unique_id=OUTPUT, data={CONF_OUTPUT_ENTITY: OUTPUT},
        options=OPTIONS,
    )  # fmt: skip
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_shadow_then_live(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    calls: list[tuple[str, str, dict[str, Any]]] = []
    hass.bus.async_listen(
        EVENT_CALL_SERVICE,
        lambda e: calls.append((e.data["domain"], e.data["service"], dict(e.data.get("service_data") or {}))),
    )
    writes: list[float] = []

    @callback
    def set_value(call: ServiceCall) -> None:  # the pump echoes our write with our context
        writes.append(float(call.data["value"]))
        hass.states.async_set(OUTPUT, str(call.data["value"]), OUTPUT_ATTRS, context=call.context)

    entry = await _setup(hass, freezer, aioclient_mock)
    # after setup: the number platform registers its own set_value; this one stands in for the pump's entity
    hass.services.async_register("number", "set_value", set_value)
    hass.services.async_register("mqtt", "publish", callback(lambda call: None))
    rt = entry.runtime_data
    coordinator = rt.coordinator
    assert coordinator.mode == Mode.SHADOW
    for at, note in (
        ("2026-11-02T12:00:00+00:00", "settings_change"),
        ("2026-11-09T12:00:00+00:00", "controller_off"),
    ):
        await hass.services.async_call(
            DOMAIN,
            "add_regime_break",
            {"config_entry_id": entry.entry_id, "at": at, "note": note},
            blocking=True,
        )
    assert len(rt.learner.regime_breaks) == 2

    # --- shadow: a few quarter ticks ------------------------------------------------------------------------
    await advance(hass, freezer, 61)  # first tick 60 s after start
    for _ in range(4):
        await advance(hass, freezer, 900)
    state = coordinator.data
    assert state.plan is not None and state.plan.blocks and state.plan.trajectory
    assert state.tier in (ControlTier.MPC, ControlTier.RULE)
    assert state.status in ("shadow_mpc", "shadow_rule")
    assert state.decision is not None and not state.decision.write
    assert state.price_now is not None and state.price_now > 0
    assert state.prices_tomorrow  # the fallback list already reaches past tomorrow
    assert state.record.t_in is not None
    reg = er.async_get(hass)
    status_eid = reg.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_status")
    assert status_eid and hass.states.get(status_eid).state == state.status
    assert not [c for c in calls if (c[0], c[1]) in STATE_CHANGING], calls
    assert writes == []

    # --- live: the first write comes after the grace period, and only one -----------------------------------
    mode_eid = reg.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_mode")
    await hass.services.async_call(
        "select", "select_option", {"entity_id": mode_eid, "option": "live"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert coordinator.mode == Mode.LIVE
    live_at = int(datetime.now(UTC).timestamp())
    assert writes == []  # nothing inside the grace period
    for _ in range(4):
        await advance(hass, freezer, 900)
        if writes:
            break
    assert len(writes) == 1, [r for r in coordinator.records][-4:]
    last_ts, value = rt.writer.last_write
    assert last_ts - live_at >= 300
    assert value == writes[0] and -3 <= value <= 3
    assert -2 <= value - (-3) <= 1  # step limits from the previous value
    assert hass.states.get(OUTPUT).state == str(int(value))
    assert any(c[:2] == ("mqtt", "publish") for c in calls)  # the heartbeat lease runs while live

    await advance(hass, freezer, 900)  # min interval holds the next one back
    assert len(writes) == 1
    assert coordinator.data.record.written is None or coordinator.data.record.written == value
    assert await hass.config_entries.async_unload(entry.entry_id)

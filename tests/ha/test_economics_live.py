"""Economics sensors live: pump energy and cost from the power input, the heater from aux, the history
attribute, last_reset, and the ledger surviving a reload from the store."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import CONF_AUX_POWER_ENTITY, CONF_POWER_ENTITY, DOMAIN
from custom_components.heatpump_planner.core.types import SLOT_S

from .runtime_helpers import START, advance, prepare, setup_entry, ts

POWER, AUX = "sensor.hp_power", "sensor.hp_aux"
KEYS = ("cost_today", "cost_month", "shift_gain_today", "shift_gain_month", "pump_energy_today",
        "pump_energy_month", "heater_energy_today", "heater_energy_month")  # fmt: skip


def _state(hass: HomeAssistant, entry: Any, key: str) -> Any:
    eid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{key}")
    return hass.states.get(eid or "")


@pytest.fixture
async def started(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker) -> Any:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(POWER, "2.0", {"unit_of_measurement": "kW"})
    hass.states.async_set(AUX, "0.0", {"unit_of_measurement": "kW"})
    entry = await setup_entry(hass, {CONF_POWER_ENTITY: POWER, CONF_AUX_POWER_ENTITY: AUX})
    await advance(hass, freezer, 61)
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_and_accounting(hass: HomeAssistant, freezer: Any, started: Any) -> None:
    for key in KEYS:
        st = _state(hass, started, key)
        assert st is not None, key
        assert st.attributes["state_class"] == "total"
    assert _state(hass, started, "cost_today").attributes["unit_of_measurement"] == hass.config.currency
    assert _state(hass, started, "cost_today").attributes["device_class"] == "monetary"
    assert _state(hass, started, "pump_energy_today").attributes["unit_of_measurement"] == "kWh"
    # START is 12:01 local; run two full quarters (12:15–12:45) at 2 kW pump, the second with 1 kW heater
    await advance(hass, freezer, 15 * 60)  # 12:16: the 12:00 bin (partly unknown before setup) closes
    hass.states.async_set(AUX, "1.0", {"unit_of_measurement": "kW"})
    await advance(hass, freezer, 15 * 60)  # 12:31
    await advance(hass, freezer, 15 * 60)  # 12:46
    rt = started.runtime_data
    led = rt.coordinator.econ
    t0 = ts(START) - ts(START) % SLOT_S
    assert led.records[t0 + SLOT_S][0] == pytest.approx(0.5, rel=0.02)
    assert led.records[t0 + 2 * SLOT_S][1] == pytest.approx(0.25, rel=0.05)
    energy = float(_state(hass, started, "pump_energy_today").state)
    assert energy == pytest.approx(sum(e for e, _ in led.records.values() if e is not None), abs=0.01)
    cost = _state(hass, started, "cost_today")
    price = led.prices[t0 + SLOT_S]
    assert float(cost.state) > 0
    assert led.today(hass.config.time_zone, rt.coordinator.data.now)["cost"] >= 0.5 * price * 0.98
    assert {"flat_cost", "gain_pct", "share_cheap_pct", "missing_h", "history", "planned_kwh"} <= set(
        cost.attributes
    )
    # the heater went on at 12:16: 14 min of the 12:15 bin and the whole 12:30 bin
    assert float(_state(hass, started, "heater_energy_today").state) == pytest.approx(
        0.25 * (14 / 15 + 1), abs=0.02
    )
    month = _state(hass, started, "cost_month")
    assert "peaks" in month.attributes and month.attributes["days"] == 1
    assert cost.attributes["last_reset"].startswith("2026-11-16T00:00:00")
    assert month.attributes["last_reset"].startswith("2026-11-01T00:00:00")
    unrecorded = cost.state_info["unrecorded_attributes"]
    assert "history" in unrecorded


async def test_ledger_survives_reload(hass: HomeAssistant, freezer: Any, started: Any) -> None:
    await advance(hass, freezer, 30 * 60)
    before = started.runtime_data.coordinator.econ.to_dict()
    assert before["records"]
    assert await hass.config_entries.async_reload(started.entry_id)
    await hass.async_block_till_done()
    after = started.runtime_data.coordinator.econ.to_dict()
    assert after["records"] == before["records"] and after["last_slot"] == before["last_slot"]


async def test_absent_without_power_input(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    assert _state(hass, entry, "cost_today") is None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_heater_sensors_need_the_aux_input(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(POWER, "2.0", {"unit_of_measurement": "kW"})
    entry = await setup_entry(hass, {CONF_POWER_ENTITY: POWER})
    assert _state(hass, entry, "cost_today") is not None
    assert _state(hass, entry, "heater_energy_today") is None
    await hass.config_entries.async_unload(entry.entry_id)

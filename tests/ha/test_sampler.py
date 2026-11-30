"""InputSampler live path: unit conversion, mappings, ventilation/defrost, energy meter, blanks."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.heatpump_planner.const import (
    CONF_ADJACENT_ENTITY,
    CONF_DEFROST_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_ACTIVE_STATES,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_METER_ENTITY,
    CONF_OUTDOOR_ENTITY,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MAX,
    CONF_VENTILATION_OK_MIN,
)
from custom_components.heatpump_planner.core.bins import BinAccumulator, TrainingBuffer
from custom_components.heatpump_planner.sampler import InputSampler, _BlankFilter, _Pipeline

START = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
OPTS = {
    CONF_OUTDOOR_ENTITY: "sensor.out_f",
    CONF_SUPPLY_ENTITY: "sensor.bt61",
    CONF_SUPPLY_KIND: "measured",
    CONF_ADJACENT_ENTITY: "sensor.bt50",
    CONF_METER_ENTITY: "sensor.energy",
    CONF_HW_ACTIVE_ENTITY: "select.prio",
    CONF_HW_ACTIVE_STATES: ["hot water"],
    CONF_VENTILATION_ENTITY: "sensor.fan",
    CONF_VENTILATION_OK_MIN: 40,
    CONF_VENTILATION_OK_MAX: 80,
    CONF_DEFROST_ENTITY: "binary_sensor.defrost",
    CONF_INDOOR_ENTITIES: ["sensor.room1"],
    CONF_INDOOR_VALIDITY_ATTRIBUTE: "valid",
}


def test_blank_filter_rules() -> None:
    f = _BlankFilter(power=True)
    assert f.feed(0, 1.0) == [(0, 1.0)]
    assert f.feed(10, None) == []  # blank starts
    assert f.feed(40, 0.0) == []  # MQTT reload reads 0 W
    assert f.feed(60, 1.1) == [(60, 1.1)]  # back within 120 s: the last value was held
    assert f.feed(100, 0.0) == []
    assert f.flush(219) == [] and f.flush(220) == [(100, 0.0)]  # a real zero from its start
    assert f.feed(300, 0.0) == [(300, 0.0)]  # zeros after zeros are real
    g = _BlankFilter(power=False)
    g.feed(0, 5.0)
    assert g.feed(10, 0.0) == [(10, 0.0)]  # zero-blank only for power columns
    assert g.feed(20, None) == [] and g.feed(200, 6.0) == [(20, None), (200, 6.0)]


async def test_live_mappings(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    hass.states.async_set("sensor.out_f", "32", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.bt61", "35.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.bt50", "22.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.energy", "100.0", {"unit_of_measurement": "kWh"})
    hass.states.async_set("select.prio", "Heating")
    hass.states.async_set("sensor.fan", "60", {})
    hass.states.async_set("binary_sensor.defrost", "off")
    hass.states.async_set("sensor.room1", "19.5", {"valid": 1})
    reports: list[tuple] = []
    acc, buf = BinAccumulator(), TrainingBuffer()
    sampler = InputSampler(hass, OPTS, acc, buf, lambda *a: reports.append(a))
    unsub = sampler.async_start()

    async def at(minutes: float, eid: str, state: str, attrs: dict | None = None) -> None:
        freezer.move_to(START + timedelta(minutes=minutes))
        hass.states.async_set(eid, state, attrs if attrs is not None else hass.states.get(eid).attributes)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    sampler.note("mode_live", int(START.timestamp()), 1.0)
    await at(3, "sensor.energy", "100.5")  # 0.5 kWh in 3 min = 10 kW
    await at(5, "select.prio", "HOT WATER")
    await at(6, "sensor.fan", "20")  # out of range for 3 min
    await at(9, "sensor.fan", "60")
    await at(10, "select.prio", "Heating")
    await at(12, "binary_sensor.defrost", "on")  # 3 min defrost
    await at(15, "binary_sensor.defrost", "off")
    await at(16, "sensor.bt50", "unavailable", {})
    await at(16.5, "sensor.room1", "19.8", {"valid": 0})  # invalid: not a report
    await at(17, "sensor.room1", "19.8", {"valid": 1})  # valid again after 30 s: a new value
    await at(20, "sensor.room1", "19.8", {})  # attribute missing counts as invalid
    freezer.move_to(START + timedelta(minutes=30))
    async_fire_time_changed(hass)  # the blank outlasts 120 s: unknown from minute 16
    await hass.async_block_till_done()
    rows = sampler.close(int(dt_util.utcnow().timestamp()))
    unsub()

    first, second = rows[0], rows[1]
    assert first["t_out"] == pytest.approx(0.0)
    assert first["ts_meas"] == 35.0 and first["ts_calc"] != first["ts_calc"]  # measured kind
    assert first["meter_kw"] == pytest.approx(10.0)  # held after the first difference
    assert first["hw"] == pytest.approx(5 / 15)
    assert first["vent_ok"] == pytest.approx(9 / 15)
    assert first["mode_live"] == 1.0
    assert second["t_adj"] == pytest.approx(22.0)  # 1 known minute (15–16) of the second bin
    assert [r[2] for r in reports] == [19.8]
    assert buf.events().value.tolist() == [19.5, 19.8]


async def test_restart_after_outage_leaves_gap_unknown(hass: HomeAssistant, freezer: Any) -> None:
    """Values held before HA stopped are not integrated across the downtime."""
    t0 = int(START.timestamp())
    acc = BinAccumulator()
    acc.add("t_out", t0, -5.0)
    acc.add("comp_kw", t0, 1.5)
    stored = acc.state(saved_at=t0 + 600)  # HA stops 10 min in
    freezer.move_to(START + timedelta(hours=6))
    hass.states.async_set("sensor.out_f", "32", {"unit_of_measurement": "°F"})
    restored = BinAccumulator.restore(stored)
    sampler = InputSampler(
        hass, {CONF_OUTDOOR_ENTITY: "sensor.out_f"}, restored, TrainingBuffer(), lambda *_: None
    )
    unsub = sampler.async_start()
    rows = sampler.close(t0 + 6 * 3600 + 900)
    unsub()
    assert rows[0]["t_out"] == -5.0 and rows[0]["comp_kw"] == 1.5
    assert all(math.isnan(r["t_out"]) and math.isnan(r["comp_kw"]) for r in rows[1:24])
    assert rows[24]["t_out"] == pytest.approx(0.0)


async def test_reload_keeps_held_values(hass: HomeAssistant, freezer: Any) -> None:
    t0 = int(START.timestamp())
    acc = BinAccumulator()
    acc.add("t_out", t0, -5.0)
    freezer.move_to(START + timedelta(minutes=10))
    restored = BinAccumulator.restore(acc.state(saved_at=t0 + 590))  # an options reload: seconds apart
    sampler = InputSampler(hass, {}, restored, TrainingBuffer(), lambda *_: None)
    unsub = sampler.async_start()
    rows = sampler.close(t0 + 900)
    unsub()
    assert rows[0]["t_out"] == -5.0


def test_meter_readings_across_a_gap_give_no_power() -> None:
    """v0.3: energy spanning more than the tariff interval (+ 5 min) is a gap, not one interval's load."""
    pipe = _Pipeline({"interval_min": 60}, BinAccumulator(), TrainingBuffer(), {}, None)
    assert pipe._meter_power(0, 100.0) is None
    assert pipe._meter_power(600, 100.5) == pytest.approx(3.0)
    assert pipe._meter_power(600 + 46 * 3600, 253.0) is None  # 46 h later: unknown, not 3.3 kW (or 153 kW)
    assert pipe._meter_power(600 + 46 * 3600 + 360, 253.3) == pytest.approx(3.0)
    pipe15 = _Pipeline({"interval_min": 15}, BinAccumulator(), TrainingBuffer(), {}, None)
    pipe15._meter_power(0, 1.0)
    assert pipe15._meter_power(1300, 1.5) is None  # > 15 + 5 min


async def test_hw_temp_column(hass: HomeAssistant, freezer: Any) -> None:
    """v0.3: the tank load sensor becomes the `hw_temp` bin column (the hot-water model learns from it)."""
    freezer.move_to(START)
    hass.states.async_set("sensor.bt7", "48.0", {"unit_of_measurement": "°C"})
    acc, buf = BinAccumulator(), TrainingBuffer()
    sampler = InputSampler(hass, {"hw_temp_entity": "sensor.bt7"}, acc, buf, lambda *a: None)
    unsub = sampler.async_start()
    freezer.move_to(START + timedelta(minutes=5))
    hass.states.async_set("sensor.bt7", "18.0", {"unit_of_measurement": "°C"})
    await hass.async_block_till_done()
    freezer.move_to(START + timedelta(minutes=30))
    rows = sampler.close(int(dt_util.utcnow().timestamp()))
    unsub()
    assert rows[0]["hw_temp"] == pytest.approx((48.0 * 5 + 18.0 * 10) / 15)

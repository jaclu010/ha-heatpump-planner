"""v0.3 WP3 in the coordinator: the draw pattern is learned from the training buffer, the pre-charge plan is
reported (shadow) even with hot water disabled, and drives the boost blocks once hot water is enabled."""

from __future__ import annotations

import math
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_AVOID_TARIFF_DAY,
    CONF_HW_MAX_PER_DAY,
    CONF_HW_OUTPUT_ENTITY,
    CONF_HW_TEMP_ENTITY,
    CONF_POWER_ENTITY,
    DOMAIN,
)
from custom_components.heatpump_planner.core.bins import COLUMNS
from custom_components.heatpump_planner.core.types import Mode
from custom_components.heatpump_planner.hotwater_ha import HW_PLAN_STATES

from ..pure.test_hwmodel import history
from .runtime_helpers import START, advance, prepare, setup_entry, ts

PRIO, TEMP, POWER, BOOST = "sensor.prio", "sensor.bt7", "sensor.hp_power", "switch.hw_boost"
BASE = {CONF_HW_ACTIVE_ENTITY: PRIO, CONF_HW_TEMP_ENTITY: TEMP, CONF_POWER_ENTITY: POWER}
TARIFF = {"tariff_enabled": True, "meter_entity": "sensor.meter", "day_rate": 50.0, "night_rate": 10.0}


def _rows_before_start() -> list[dict[str, float]]:
    bins = history()  # 21 days from 2 Nov local; shift so it ends at local midnight before START (16 Nov)
    shift = -7 * 86400
    return [
        {
            "t": int(t) + shift,
            **{c: float(bins.cols[c][i]) for c in COLUMNS if math.isfinite(bins.cols[c][i])},
        }
        for i, t in enumerate(bins.t)
        if int(t) + shift < ts(START) - ts(START) % 900
    ]


async def _setup(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker,
                 hw_mode: Mode | None = None, **opts: Any) -> Any:  # fmt: skip
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(PRIO, "off")
    hass.states.async_set(TEMP, "47.0", {"unit_of_measurement": "°C"})
    hass.states.async_set(POWER, "0.8", {"unit_of_measurement": "kW"})
    hass.states.async_set(BOOST, "off")
    entry = await setup_entry(hass, {**BASE, **opts})
    if hw_mode is not None:  # v0.4.8 hot-water control select
        await entry.runtime_data.coordinator.async_set_hw_mode(hw_mode)
    entry.runtime_data.buf.extend(_rows_before_start())
    await advance(hass, freezer, 61)
    return entry


def _plan_state(hass: HomeAssistant, entry: Any) -> Any:
    eid = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_hot_water_plan")
    return hass.states.get(eid or "")


async def test_shadow_report_with_hot_water_disabled(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup(hass, freezer, aioclient_mock)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.hw_pattern is not None and coordinator.hw_pattern.days >= 14
    assert coordinator.hw_blocks == ()  # disabled: nothing is executed
    st = _plan_state(hass, entry)
    assert st is not None
    attrs = st.attributes
    assert attrs["status"] == "ready" and attrs["enabled"] is False
    assert attrs["pattern"]["cycles_per_day"] == pytest.approx(5.0, abs=0.1)
    assert attrs["pattern"]["big_draw_hour"] == 16
    assert "would_boost" in attrs and "explanation" in attrs and attrs["explanation"]
    assert {"would_boost", "pattern", "best_rejected"} <= st.state_info["unrecorded_attributes"]
    # the pattern is persisted with the hot-water state
    assert coordinator.store_data()["hw"]["pattern"]["days"] == coordinator.hw_pattern.days


async def test_enabled_plan_drives_the_blocks(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup(hass, freezer, aioclient_mock, Mode.LIVE, **{CONF_HW_OUTPUT_ENTITY: BOOST})
    coordinator = entry.runtime_data.coordinator
    plan = coordinator.hw_plan
    assert plan is not None
    assert coordinator.hw_blocks == plan.blocks
    report = coordinator.data.hw_report
    assert report["enabled"] is True and len(report["would_boost"]) == len(plan.chosen)


async def test_learning_status_without_history(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(PRIO, "off")
    entry = await setup_entry(hass, {CONF_HW_ACTIVE_ENTITY: PRIO})
    await advance(hass, freezer, 61)
    assert entry.runtime_data.coordinator.hw_pattern is None
    st = _plan_state(hass, entry)
    assert st.attributes["status"] == "learning" and st.state == "learning"  # v0.4.6: unknown
    assert st.attributes["next_boost"] is None and "5" in st.attributes["explanation"]


async def test_stale_pattern_expires(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup(hass, freezer, aioclient_mock)
    coordinator = entry.runtime_data.coordinator
    assert coordinator.hw_pattern is not None
    hass.states.async_set(PRIO, "unavailable")  # the hot-water input breaks ...
    await advance(hass, freezer, 30 * 86400)  # ... and a month later no recent day has hot-water data
    assert coordinator.hw_pattern is None


async def test_owner_setup_shows_the_shadow_plan_or_why_not(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """v0.4.7: hot-water boosts off, the power tariff on with "avoid the day window" (the field setup): the
    sensor is never unknown. It shows the plan's verdict, the best time and its net against the minimum gain
    it must beat, the excluded times and the draw pattern it is based on."""
    entry = await _setup(hass, freezer, aioclient_mock, **{**TARIFF, CONF_HW_AVOID_TARIFF_DAY: True})
    st = _plan_state(hass, entry)
    assert st is not None and st.state in HW_PLAN_STATES and st.state != "unknown"
    attrs = st.attributes
    assert attrs["enabled"] is False and attrs["status"] == "ready" and attrs["pattern"]["days"] >= 14
    assert st.state == attrs["plan_state"]
    if st.state == "boost":
        assert attrs["next_boost"] == attrs["would_boost"][0]["start"] and attrs["gain"] is not None
    elif st.state == "not_worth_it":
        best = attrs["best_rejected"]
        assert attrs["next_boost"] is None and best is not None and attrs["required_gain"] is not None
        assert best["value"] < attrs["required_gain"]  # the margin decides, and the text says so
        key = "minimum gain" if best["value"] > 0 else "pays off"
        assert key in attrs["explanation"]
    else:
        assert attrs["excluded"] and "No possible" in attrs["explanation"]


async def test_no_slot_names_the_rules(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup(hass, freezer, aioclient_mock, **{CONF_HW_MAX_PER_DAY: 0})
    st = _plan_state(hass, entry)
    assert st.state == "no_slot" and st.attributes["next_boost"] is None
    assert st.attributes["excluded"]["per_day"] > 0 and "daily limit" in st.attributes["explanation"]

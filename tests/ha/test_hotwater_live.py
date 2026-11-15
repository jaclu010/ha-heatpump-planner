"""HotWaterExecutor: select boost and revert, switch with pending-off across restart, start conditions."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.const import EVENT_LOGBOOK_ENTRY
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.heatpump_planner.core.types import Health, HwBlock, Mode, Reading
from custom_components.heatpump_planner.hotwater_ha import HotWaterExecutor

from .exec_helpers import ENTRY, START, T0

SELECT = "select.hw_mode"
SWITCH = "switch.hw_boost"
SELECT_OPTS = {"hw_output_entity": SELECT, "hw_boost_option": "Engångshöjning", "hw_normal_option": "Normal"}
BLOCK = HwBlock(start=T0, end=T0 + 3600, kwh=1.5, planned_at=T0 - 7200, locked=True)
STOPS: list[Callable[[], None]] = []


def snap(active: bool = False, temp: float | None = 45.0, health: Health = Health.OK) -> Any:
    return SimpleNamespace(hw_active=active, hw_temp=Reading(temp, health, 60.0, "sensor.bt7"))


@pytest.fixture(autouse=True)
def _start(freezer: Any) -> Iterator[None]:
    freezer.move_to(START)
    yield
    while STOPS:
        STOPS.pop()()


def _executor(hass: HomeAssistant, enabled: bool = True, **options: Any) -> HotWaterExecutor:
    ex = HotWaterExecutor(hass, ENTRY, options)
    ex.enabled = enabled
    STOPS.append(ex.async_start())
    return ex


async def _advance(hass: HomeAssistant, freezer: Any, minutes: int) -> None:
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_select_boost_and_revert(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SELECT, "Normal", {"options": ["Normal", "Engångshöjning"]})
    calls = async_mock_service(hass, "select", "select_option")
    ex = _executor(hass, **SELECT_OPTS)
    assert await ex.async_tick(T0 + 60, (BLOCK,), Mode.LIVE, snap()) == "started"
    assert calls[0].data == {"entity_id": SELECT, "option": "Engångshöjning"}
    assert ex.last_boost_ts == T0 + 60 and ex.revert_ts == T0 + 60 + 90 * 60
    assert await ex.async_tick(T0 + 960, (BLOCK,), Mode.LIVE, snap()) is None  # same block: no retry
    hass.states.async_set(SELECT, "Engångshöjning")
    await _advance(hass, freezer, 89)
    assert len(calls) == 1
    await _advance(hass, freezer, 2)
    assert calls[-1].data == {"entity_id": SELECT, "option": "Normal"} and ex.revert_ts is None


async def test_select_self_ending_option_not_reverted(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SELECT, "Normal")
    calls = async_mock_service(hass, "select", "select_option")
    ex = _executor(hass, **SELECT_OPTS)
    await ex.async_tick(T0, (BLOCK,), Mode.LIVE, snap())
    await _advance(hass, freezer, 91)  # the pump went back to Normal by itself
    assert len(calls) == 1 and ex.revert_ts is None


async def test_switch_pending_off_across_restart(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SWITCH, "off")
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    saved: list = []

    async def save() -> None:
        saved.append(ex.as_dict())

    ex = HotWaterExecutor(hass, ENTRY, {"hw_output_entity": SWITCH, "hw_duration_min": 45}, save)
    ex.enabled = True
    stop = ex.async_start()
    assert await ex.async_tick(T0, (BLOCK,), Mode.LIVE, snap()) == "started"
    assert len(on) == 1 and saved[-1]["pending_off_ts"] == T0 + 45 * 60
    stop()  # HA stops before the turn-off
    await _advance(hass, freezer, 60)
    assert not off
    restarted = _executor(hass, hw_output_entity=SWITCH)
    restarted.restore(saved[-1])
    STOPS.append(restarted.async_start())  # already past: off at once
    await hass.async_block_till_done()
    assert [c.data for c in off] == [{"entity_id": SWITCH}] and restarted.pending_off_ts is None


async def test_switch_off_on_time(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SWITCH, "off")
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    ex = _executor(hass, hw_output_entity=SWITCH)
    await ex.async_tick(T0, (BLOCK,), Mode.LIVE, snap())
    await _advance(hass, freezer, 59)
    assert not off
    await _advance(hass, freezer, 2)
    assert len(off) == 1


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        (snap(active=True), "hw_priority"),
        (snap(temp=52.0), "hw_temp_high"),
        (snap(health=Health.STALE), "hw_temp_stale"),
    ],
)
async def test_start_conditions_skip(hass: HomeAssistant, snapshot: Any, reason: str) -> None:
    hass.states.async_set(SWITCH, "off")
    on = async_mock_service(hass, "switch", "turn_on")
    ex = _executor(hass, hw_output_entity=SWITCH)
    assert await ex.async_tick(T0, (BLOCK,), Mode.LIVE, snapshot) == f"skipped:{reason}"
    assert not on and ex.skipped_reason == reason
    assert await ex.async_tick(T0 + 900, (BLOCK,), Mode.LIVE, snap()) is None  # no retry in this window


async def test_unmapped_temperature_and_unavailable_output(hass: HomeAssistant) -> None:
    on = async_mock_service(hass, "switch", "turn_on")
    ex = _executor(hass, hw_output_entity=SWITCH)
    assert await ex.async_tick(T0, (BLOCK,), Mode.LIVE, snap()) == "skipped:output_unavailable"
    hass.states.async_set(SWITCH, "off")
    later = HwBlock(T0 + 7200, T0 + 10800, 1.5, T0, False)
    unmapped = snap(temp=None, health=Health.NOT_CONFIGURED)
    assert await ex.async_tick(T0 + 7200, (later,), Mode.LIVE, unmapped) == "started" and len(on) == 1


async def test_shadow_logbook_only(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Stockholm")
    hass.states.async_set(SWITCH, "off")
    on = async_mock_service(hass, "switch", "turn_on")
    events = async_capture_events(hass, EVENT_LOGBOOK_ENTRY)
    ex = _executor(hass, hw_output_entity=SWITCH, name="Planner")
    assert await ex.async_tick(T0, (BLOCK,), Mode.SHADOW, snap()) == "would_boost"
    await hass.async_block_till_done()
    assert not on and len(events) == 1
    assert events[0].data["message"] == "would boost hot water at 13:00"
    assert events[0].data["name"] == "Planner"


async def test_live_disabled_or_off_does_nothing(hass: HomeAssistant) -> None:
    hass.states.async_set(SWITCH, "off")
    on = async_mock_service(hass, "switch", "turn_on")
    assert (
        await _executor(hass, enabled=False, hw_output_entity=SWITCH).async_tick(
            T0, (BLOCK,), Mode.LIVE, snap()
        )
        is None
    )
    assert await _executor(hass, hw_output_entity=SWITCH).async_tick(T0, (BLOCK,), Mode.OFF, snap()) is None
    assert not on


async def test_boost_now_and_end_boost(hass: HomeAssistant) -> None:
    hass.states.async_set(SWITCH, "off")
    async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    ex = _executor(hass, hw_output_entity=SWITCH)
    assert await ex.async_boost_now()
    assert ex.pending_off_ts is not None
    assert await ex.async_end_boost()
    assert len(off) == 1 and ex.pending_off_ts is None
    assert not await ex.async_end_boost()


async def test_switch_off_retried_while_unavailable(hass: HomeAssistant, freezer: Any) -> None:
    """After a restart the MQTT switch is still unavailable: the turn-off waits for it (no silent no-op)."""
    off = async_mock_service(hass, "switch", "turn_off")
    hass.states.async_set(SWITCH, "unavailable")
    ex = _executor(hass, hw_output_entity=SWITCH)
    ex.restore({"pending_off_ts": T0 - 600})
    STOPS.append(ex.async_start())
    await hass.async_block_till_done()
    assert not off and ex.pending_off_ts == T0 - 600
    assert await ex.async_tick(T0 + 30, (), Mode.LIVE, snap()) is None  # a tick does not drop it either
    hass.states.async_set(SWITCH, "on")
    await _advance(hass, freezer, 2)
    assert [c.data for c in off] == [{"entity_id": SWITCH}] and ex.pending_off_ts is None


async def test_select_revert_retried_while_unavailable(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SELECT, "Engångshöjning")
    calls = async_mock_service(hass, "select", "select_option")
    ex = _executor(hass, **SELECT_OPTS)
    ex.restore({"revert_ts": T0 + 60})
    STOPS.append(ex.async_start())
    hass.states.async_set(SELECT, "unavailable")
    await _advance(hass, freezer, 2)
    assert not calls and ex.revert_ts == T0 + 60
    hass.states.async_set(SELECT, "Engångshöjning")
    await _advance(hass, freezer, 2)
    assert calls[-1].data == {"entity_id": SELECT, "option": "Normal"} and ex.revert_ts is None


async def test_failed_turn_off_is_retried(hass: HomeAssistant, freezer: Any) -> None:
    hass.states.async_set(SWITCH, "on")  # no switch.turn_off service yet: the call fails
    ex = _executor(hass, hw_output_entity=SWITCH)
    ex.restore({"pending_off_ts": T0 + 60})
    STOPS.append(ex.async_start())
    await _advance(hass, freezer, 2)
    assert ex.pending_off_ts == T0 + 60
    off = async_mock_service(hass, "switch", "turn_off")
    await _advance(hass, freezer, 2)
    assert len(off) == 1 and ex.pending_off_ts is None

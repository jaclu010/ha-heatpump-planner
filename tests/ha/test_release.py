"""Release writes: leaving live, HA stop (negative only), disable, remove."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.writer import OutputWriter

from .exec_helpers import START, T0, decision, make_writer, set_output

STOPS: list[Callable[[], None]] = []


@pytest.fixture(autouse=True)
def _stop_writers() -> Iterator[None]:
    yield
    while STOPS:
        STOPS.pop()()


@pytest.fixture
def calls(hass: HomeAssistant, freezer: Any) -> list:
    freezer.move_to(START)
    return async_mock_service(hass, "number", "set_value")


def _writer(hass: HomeAssistant, mode: Mode = Mode.LIVE, **options: Any) -> OutputWriter:
    w = make_writer(hass, mode, **options)
    STOPS.append(w.async_start())
    return w


async def _live_at(hass: HomeAssistant, calls: list, value: int, **options: Any) -> OutputWriter:
    """A live writer that has written `value` and seen it confirmed."""
    set_output(hass, 0)
    w = _writer(hass, **options)
    await w.async_apply(decision(value))
    set_output(hass, value, context=calls[-1].context)
    return w


async def test_leave_live_releases_our_value(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -2)
    assert await w.async_set_mode(Mode.SHADOW, T0)
    assert calls[-1].data["value"] == 0 and w.mode == Mode.SHADOW
    released = w.as_dict()["release_attempted"]
    assert released["value"] == 0 and released["reason"] == Reason.RELEASE_FALLBACK and released["ok"]


async def test_leave_live_to_off_uses_fallback_option(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -2, fallback_offset=-1)
    assert await w.async_set_mode(Mode.OFF, T0)
    assert calls[-1].data["value"] == -1


async def test_leave_live_keeps_foreign_value(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -2)
    set_output(hass, 1)  # someone else changed it since
    assert not await w.async_set_mode(Mode.SHADOW, T0)
    assert len(calls) == 1


async def test_leave_live_release_disabled(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -2, release_on_leave_live=False)
    assert not await w.async_set_mode(Mode.SHADOW, T0)
    assert len(calls) == 1


async def test_entering_live_writes_nothing(hass: HomeAssistant, calls: list) -> None:
    set_output(hass, -2)
    w = _writer(hass, Mode.SHADOW)
    assert not await w.async_set_mode(Mode.LIVE, T0)
    assert not calls and w.mode == Mode.LIVE


@pytest.mark.parametrize(("value", "written"), [(-2, True), (0, False), (2, False)])
async def test_stop_releases_only_negative(
    hass: HomeAssistant, calls: list, value: int, written: bool
) -> None:
    w = await _live_at(hass, calls, value)
    assert await w.async_stop_release() is written
    assert len(calls) == 1 + written
    if written:
        assert calls[-1].data["value"] == 0 and w.as_dict()["release_attempted"]["value"] == 0


async def test_stop_respects_option_and_mode(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -2, restore_on_stop=False)
    assert not await w.async_stop_release()
    w = await _live_at(hass, calls, -2)
    w.mode = Mode.SHADOW
    assert not await w.async_stop_release()


async def test_stop_release_records_failure(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    set_output(hass, -2)
    w = _writer(hass)  # no number.set_value service: the attempt fails, but is recorded
    assert not await w.async_stop_release()
    assert w.as_dict()["release_attempted"]["ok"] is False


async def test_disable_writes_fallback(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, 1)
    set_output(hass, 2)  # not ours any more: disable still releases
    assert await w.async_release_if_ours(only_if_ours=False)
    assert calls[-1].data["value"] == 0


async def test_disable_in_shadow_writes_nothing(hass: HomeAssistant, calls: list) -> None:
    set_output(hass, -2)
    w = _writer(hass, Mode.SHADOW)
    assert not await w.async_release_if_ours(only_if_ours=False)
    assert not calls


async def test_remove_writes_fallback_from_restored_state(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -3)
    restored = _writer(hass)  # async_remove_entry: a fresh writer on the stored state
    restored.restore(w.as_dict())
    assert await restored.async_release_if_ours()
    assert calls[-1].data["value"] == 0


async def test_remove_skips_foreign_value(hass: HomeAssistant, calls: list) -> None:
    w = await _live_at(hass, calls, -3)
    set_output(hass, -1)
    assert not await w.async_release_if_ours()
    assert len(calls) == 1


async def test_write_dropped_when_live_ends_during_save(hass: HomeAssistant, calls: list) -> None:
    """A planner write whose store save outlives live mode never reaches the output."""
    set_output(hass, 0)
    w = _writer(hass)
    gate = asyncio.Event()

    async def slow_save() -> None:
        await gate.wait()

    w._save = slow_save
    task = hass.async_create_task(w.async_apply(decision(-2)))
    await asyncio.sleep(0)
    assert await w.async_set_mode(Mode.SHADOW, T0) is False  # nothing of ours on the output yet
    gate.set()
    assert await task is False
    assert not calls and w.last_write is None and w.writes_last_24h(T0) == 0


async def test_leave_live_releases_unechoed_write(hass: HomeAssistant, calls: list) -> None:
    """Our write was accepted but the pump has not echoed it yet (MQTT round trip): still ours."""
    set_output(hass, 0)
    w = _writer(hass)
    assert await w.async_apply(decision(-2))
    assert await w.async_set_mode(Mode.SHADOW, T0)
    assert [c.data["value"] for c in calls] == [-2, 0]


async def test_stopped_writer_refuses_planner_writes(hass: HomeAssistant, calls: list) -> None:
    set_output(hass, 0)
    w = make_writer(hass)
    w.async_start()()
    assert not await w.async_apply(decision(-2))
    assert not calls


@pytest.mark.parametrize(("restart", "lease", "written"), [(True, True, False), (True, False, True),
                                                            (False, True, True), (False, False, True)])  # fmt: skip
async def test_restart_with_lease_keeps_the_offset(
    hass: HomeAssistant, calls: list, restart: bool, lease: bool, written: bool
) -> None:
    """A restart with the heartbeat lease enabled skips the stop release (no +3-step burst while HA comes
    back); a real stop, or a restart without the lease, still releases."""
    w = await _live_at(hass, calls, -3, lease_enabled=lease)
    assert await w.async_stop_release(restart=restart) is written
    assert len(calls) == 1 + written

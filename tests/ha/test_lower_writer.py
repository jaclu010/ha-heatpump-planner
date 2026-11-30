"""v0.4 LowerSetpointWriter: number / input_number / climate writes, external changes and holds, release."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.lower_writer import LowerSetpointWriter, setpoint_of

NUM, INUM, CLIMATE = "number.floor_sp", "input_number.floor_sp", "climate.floor"


async def _noop() -> None:
    return None


def _states(hass: HomeAssistant, value: float = 20.0) -> None:
    hass.states.async_set(NUM, str(value))
    hass.states.async_set(INUM, str(value))
    hass.states.async_set(CLIMATE, "heat", {"temperature": value, "current_temperature": 20.3})


@pytest.fixture
def calls(hass: HomeAssistant) -> dict[str, list]:
    return {
        "number": async_mock_service(hass, "number", "set_value"),
        "input_number": async_mock_service(hass, "input_number", "set_value"),
        "climate": async_mock_service(hass, "climate", "set_temperature"),
    }


def _writer(hass: HomeAssistant, mode: Mode = Mode.LIVE, **options: Any) -> LowerSetpointWriter:
    w = LowerSetpointWriter(hass, [NUM, INUM, CLIMATE], options, _noop)
    w.mode = mode
    w.async_start()
    return w


async def test_setpoint_of_reads_climate_attribute(hass: HomeAssistant) -> None:
    _states(hass, 21.5)
    assert setpoint_of(hass.states.get(CLIMATE)) == 21.5
    assert setpoint_of(hass.states.get(NUM)) == 21.5
    hass.states.async_set(NUM, "unavailable")
    assert setpoint_of(hass.states.get(NUM)) is None


async def test_writes_same_value_to_every_entity(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass)
    assert await w.async_write(21.0, Reason.CHARGE_SLAB_CHEAP)
    assert calls["number"][0].data == {"entity_id": NUM, "value": 21.0}
    assert calls["input_number"][0].data == {"entity_id": INUM, "value": 21.0}
    assert calls["climate"][0].data == {"entity_id": CLIMATE, "temperature": 21.0}
    assert w.last_write is not None and w.last_write[1] == 21.0 and len(w.write_times(w.last_write[0])) == 1


async def test_shadow_never_writes(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass, Mode.SHADOW)
    assert not await w.async_write(21.0, Reason.CHARGE_SLAB_CHEAP)
    assert not any(calls.values()) and w.last_write is None


async def test_external_change_holds_in_live_only(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass)
    hass.states.async_set(CLIMATE, "heat", {"temperature": 22.0}, context=Context(user_id="abc"))
    await hass.async_block_till_done()
    assert w.hold_until is not None and w.hold_reason == Reason.USER_OVERRIDE
    w.resume()
    w.mode = Mode.SHADOW
    hass.states.async_set(NUM, "19.0")
    await hass.async_block_till_done()
    assert w.hold_until is None  # shadow: recorded, no hold


async def test_own_write_is_not_external(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass)
    await w.async_write(21.0, Reason.CHARGE_SLAB_CHEAP)
    hass.states.async_set(NUM, "21.0")  # the echo of our value
    await hass.async_block_till_done()
    assert w.hold_until is None


async def test_release_only_when_ours(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass, lower_fallback_sp=20.5)
    await w.async_write(22.0, Reason.CHARGE_SLAB_CHEAP)
    _states(hass, 22.0)
    assert await w.async_set_mode(Mode.SHADOW, 20.0)
    assert calls["number"][-1].data["value"] == 20.5  # the fallback option
    w2 = _writer(hass)
    await w2.async_write(22.0, Reason.CHARGE_SLAB_CHEAP)
    _states(hass, 19.0)  # someone else changed it since
    n = len(calls["number"])
    assert not await w2.async_set_mode(Mode.OFF, 20.0)
    assert len(calls["number"]) == n


async def test_stop_release_not_on_restart(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass)
    await w.async_write(22.0, Reason.CHARGE_SLAB_CHEAP)
    _states(hass, 22.0)
    n = len(calls["climate"])
    assert not await w.async_stop_release(20.0, restart=True)
    assert len(calls["climate"]) == n
    assert await w.async_stop_release(20.0, restart=False)
    assert calls["climate"][-1].data["temperature"] == 20.0  # no fallback option: the lower target


async def test_persistence_round_trip(hass: HomeAssistant, calls: dict[str, list]) -> None:
    _states(hass)
    w = _writer(hass)
    await w.async_write(21.5, Reason.CHARGE_SLAB_CHEAP)
    hass.states.async_set(INUM, "23.0")
    await hass.async_block_till_done()
    data = w.as_dict()
    w2 = LowerSetpointWriter(hass, [NUM], {}, _noop)
    w2.restore(data)
    assert w2.last_write == w.last_write and w2.hold_until == w.hold_until and w2.hold_reason == w.hold_reason


async def test_device_rounding_is_our_echo(hass: HomeAssistant, calls: dict[str, list]) -> None:
    """A climate entity that rounds our 21.3 to its 0.5 step is our echo, not an external change."""
    _states(hass)
    hass.states.async_set(CLIMATE, "heat", {"temperature": 20.0, "target_temp_step": 0.5})
    w = LowerSetpointWriter(hass, [CLIMATE], {}, _noop)
    w.mode = Mode.LIVE
    w.async_start()
    await w.async_write(21.3, Reason.CHARGE_SLAB_CHEAP)
    hass.states.async_set(CLIMATE, "heat", {"temperature": 21.5, "target_temp_step": 0.5})
    await hass.async_block_till_done()
    assert w.hold_until is None and w.holds_our_value()


async def test_partial_failure_releases_the_entities_that_took_it(hass: HomeAssistant) -> None:
    """One entity fails: the one that took our value is still released; a write where all calls fail is
    taken back (no phantom write counting against the limits)."""
    _states(hass)
    num = async_mock_service(hass, "number", "set_value")
    w = LowerSetpointWriter(hass, [NUM, CLIMATE], {}, _noop)  # no climate service: that call fails
    w.mode = Mode.LIVE
    w.async_start()
    assert await w.async_write(22.0, Reason.CHARGE_SLAB_CHEAP)
    hass.states.async_set(NUM, "22.0")
    assert await w.async_set_mode(Mode.SHADOW, 20.0)
    assert [c.data["value"] for c in num] == [22.0, 20.0] and num[-1].data["entity_id"] == NUM
    w2 = LowerSetpointWriter(hass, [CLIMATE], {}, _noop)
    w2.mode = Mode.LIVE
    assert not await w2.async_write(21.0, Reason.CHARGE_SLAB_CHEAP)
    assert w2.last_write is None and not w2.write_times(10**10 - 1)


async def test_fallback_is_clamped_to_the_range(hass: HomeAssistant, calls: dict[str, list]) -> None:
    w = LowerSetpointWriter(hass, [NUM], {"lower_sp_max": 23.0}, _noop)
    assert w.fallback(24.5) == 23.0
    assert LowerSetpointWriter(hass, [NUM], {"lower_fallback_sp": 17.0}, _noop).fallback(20.0) == 18.0

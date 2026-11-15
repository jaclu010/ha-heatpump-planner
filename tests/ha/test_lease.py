"""Heartbeat lease: live publishes each tick, shadow nothing, leaving live publishes expires 0."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.heatpump_planner.core.types import Mode

from .exec_helpers import ENTRY, START, T0, make_writer, set_output

LEASE = {"lease_enabled": True, "lease_kind": "mqtt"}


@pytest.fixture
def mqtt(hass: HomeAssistant, freezer: Any) -> list:
    freezer.move_to(START)
    set_output(hass, -2)
    async_mock_service(hass, "number", "set_value")
    return async_mock_service(hass, "mqtt", "publish")


async def test_live_publishes_each_tick(hass: HomeAssistant, mqtt: list) -> None:
    w = make_writer(hass, **LEASE)
    await w.async_lease_beat(T0)
    await w.async_lease_beat(T0 + 900)
    assert len(mqtt) == 2
    call = mqtt[1]
    assert call.data["topic"] == f"heatpump_planner/{ENTRY}/heartbeat" and call.data["retain"] is True
    assert json.loads(call.data["payload"]) == {
        "ts": T0 + 900,
        "offset": -2.0,
        "fallback": 0,
        "expires": T0 + 2700,
    }


async def test_custom_topic(hass: HomeAssistant, mqtt: list) -> None:
    w = make_writer(hass, **LEASE, lease_topic="nibe/lease")
    await w.async_lease_beat(T0)
    assert mqtt[0].data["topic"] == "nibe/lease"


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.OFF])
async def test_not_live_publishes_nothing(hass: HomeAssistant, mqtt: list, mode: Mode) -> None:
    w = make_writer(hass, mode, **LEASE)
    await w.async_lease_beat(T0)
    assert not mqtt


async def test_lease_disabled_publishes_nothing(hass: HomeAssistant, mqtt: list) -> None:
    w = make_writer(hass)
    await w.async_lease_beat(T0)
    await w.async_set_mode(Mode.SHADOW, T0)
    assert not mqtt


async def test_leaving_live_publishes_expiry(hass: HomeAssistant, mqtt: list) -> None:
    w = make_writer(hass, **LEASE, release_on_leave_live=False)
    await w.async_lease_beat(T0)
    await w.async_set_mode(Mode.SHADOW, T0 + 60)
    assert json.loads(mqtt[-1].data["payload"]) == {"ts": T0 + 60, "expires": 0}
    await w.async_lease_beat(T0 + 900)
    await w.async_set_mode(Mode.OFF, T0 + 960)  # shadow -> off: no second expiry
    assert len(mqtt) == 2


async def test_missing_mqtt_is_tolerated(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    set_output(hass, 0)
    await make_writer(hass, **LEASE).async_lease_beat(T0)  # no mqtt.publish service: logged, not raised


@pytest.mark.parametrize(
    ("entity", "service", "data"),
    [
        ("input_datetime.lease", "set_datetime", {"timestamp": T0}),
        ("input_number.lease", "set_value", {"value": T0}),
        ("counter.lease", "increment", {}),
    ],
)
async def test_entity_lease(hass: HomeAssistant, mqtt: list, entity: str, service: str, data: dict) -> None:
    calls = async_mock_service(hass, entity.split(".")[0], service)
    w = make_writer(hass, lease_enabled=True, lease_kind="entity", lease_entity=entity)
    await w.async_lease_beat(T0)
    assert [c.data for c in calls] == [{"entity_id": entity, **data}]
    await w.async_set_mode(Mode.SHADOW, T0)
    assert not mqtt

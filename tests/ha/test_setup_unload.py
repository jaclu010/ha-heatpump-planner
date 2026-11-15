"""Setup with the network down, no network/recorder in setup, unload writes nothing and saves."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_PRICE_SOURCE,
    DOMAIN,
)
from custom_components.heatpump_planner.core.types import ControlTier, Mode, Reason, WriteDecision
from custom_components.heatpump_planner.history import HistoryLoader

from .runtime_helpers import advance, mock_open_meteo, prepare, runtime_env, setup_entry  # noqa: F401

pytestmark = pytest.mark.usefixtures("runtime_env")

NP_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
NORDPOOL = {CONF_PRICE_SOURCE: "nordpool", CONF_NORDPOOL_AREA: "SE3", CONF_NORDPOOL_CURRENCY: "SEK"}


async def test_setup_network_down(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    aioclient_mock.clear_requests()
    down = aiohttp.ClientError("down")
    aioclient_mock.get(NP_URL, exc=down)
    mock_open_meteo(aioclient_mock, 0, exc=down)
    with (
        patch.object(HistoryLoader, "async_states", AsyncMock(return_value={})) as states,
        patch.object(HistoryLoader, "async_stats", AsyncMock(return_value={})) as stats,
    ):
        entry = await setup_entry(hass, NORDPOOL)
        assert entry.state is ConfigEntryState.LOADED
        assert aioclient_mock.call_count == 0  # no network in setup
        states.assert_not_awaited()
        stats.assert_not_awaited()
        coordinator = entry.runtime_data.coordinator
        assert coordinator.data is not None and coordinator.mode == Mode.SHADOW

        await advance(hass, freezer, 61)  # first tick 60 s after start
        state = coordinator.data
        assert aioclient_mock.call_count > 0  # the tick refreshes the sources
        assert state.tier == ControlTier.RULE and state.status == "shadow_rule"
        assert state.prices is not None and not state.prices.total
        assert not state.price_status["primary"].ok
        assert state.decision is not None and not state.decision.write


async def test_mode_select_entity(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    reg = er.async_get(hass)
    entity_id = reg.async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_mode")
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None and state.state == "shadow"
    assert state.attributes["options"] == ["off", "shadow", "live"]
    await hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": "off"},
                                   blocking=True)  # fmt: skip
    assert entry.runtime_data.coordinator.mode == Mode.OFF
    assert hass.states.get(entity_id).state == "off"


async def test_unload_writes_nothing_and_saves(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-2)
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    await entry.runtime_data.coordinator.async_set_mode(Mode.LIVE)
    await advance(hass, freezer, 61)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert calls == []
    saved = hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]
    assert saved["mode"] == "live" and saved["records"]
    assert f"{DOMAIN}.{entry.entry_id}.history" in hass_storage


async def test_unload_removes_the_registry_listener(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """Input liveness follows entity-registry changes while loaded; an unload (every options save reloads)
    removes that listener, so no old InputReader stays subscribed. The reader uses the learned curve's
    supply clamps."""
    await prepare(hass, freezer, aioclient_mock)
    listeners = hass.bus.async_listeners
    before = listeners().get(er.EVENT_ENTITY_REGISTRY_UPDATED, 0)
    entry = await setup_entry(hass)
    rt = entry.runtime_data
    curve = rt.learner.model.curve
    assert rt.inputs.supply_clamps() == (curve.ts_min, curve.ts_max)
    liveness = rt.inputs.liveness
    liveness.newest("sensor.outdoor", {})  # builds the source groups
    assert liveness._keys is not None and listeners().get(er.EVENT_ENTITY_REGISTRY_UPDATED, 0) > before
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert listeners().get(er.EVENT_ENTITY_REGISTRY_UPDATED, 0) == before
    liveness.newest("sensor.outdoor", {})
    er.async_get(hass).async_get_or_create("sensor", "test", "late", suggested_object_id="late")
    await hass.async_block_till_done()
    assert liveness._keys is not None  # nothing invalidates the unloaded reader any more


async def test_reload_restores_mode(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    await entry.runtime_data.coordinator.async_set_mode(Mode.OFF)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.mode == Mode.OFF


async def test_remove_releases_live_output_and_deletes_stores(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-2)
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    rt = entry.runtime_data
    await rt.coordinator.async_set_mode(Mode.LIVE)
    rt.writer.restore({"last_write_ts": 1, "last_write_value": -2.0})  # the output holds our write
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert [c.data["value"] for c in calls] == [0]
    assert f"{DOMAIN}.{entry.entry_id}" not in hass_storage
    assert f"{DOMAIN}.{entry.entry_id}.history" not in hass_storage


async def test_disable_while_live_releases(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-2)
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    await entry.runtime_data.coordinator.async_set_mode(Mode.LIVE)
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert [c.data["value"] for c in calls] == [0]


async def test_unload_during_tick_writes_nothing(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """An options reload while a tick awaits its solve: the old tick ends without a write."""
    await prepare(hass, freezer, aioclient_mock, output=-2)
    calls = async_mock_service(hass, "number", "set_value")
    lease = async_mock_service(hass, "mqtt", "publish")
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_set_mode(Mode.LIVE)
    gate, entered = asyncio.Event(), asyncio.Event()
    real_result = coordinator._result

    async def slow_result(*args: Any) -> Any:
        entered.set()
        await gate.wait()
        return await real_result(*args)

    write = WriteDecision(True, -1, -1, Reason.HOLD_TARGET, False, ())
    with (
        patch.object(coordinator, "_result", slow_result),
        patch.object(coordinator, "_guard", return_value=(write, -1)),
    ):
        tick = hass.async_create_task(coordinator.async_tick(trigger="test"))
        await entered.wait()
        unload = hass.async_create_task(hass.config_entries.async_unload(entry.entry_id))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not unload.done()  # waits for the running tick
        gate.set()
        await tick
        assert await unload
    await hass.async_block_till_done()
    assert calls == [] and lease == []
    assert hass_storage[f"{DOMAIN}.{entry.entry_id}"]["data"]["writer"]["writes"] == []


async def test_set_mode_waits_for_running_tick(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    async with coordinator._lock:  # a tick in progress
        task = hass.async_create_task(coordinator.async_set_mode(Mode.OFF))
        for _ in range(5):
            await asyncio.sleep(0)
        assert coordinator.mode == Mode.SHADOW and not task.done()
    await task
    assert coordinator.mode == Mode.OFF
    assert await hass.config_entries.async_unload(entry.entry_id)

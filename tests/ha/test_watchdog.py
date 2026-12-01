"""Watchdog: a stalled tick raises planner_stalled and releases; an abandoned solve's result is ignored."""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner import coordinator as coordinator_mod
from custom_components.heatpump_planner.const import DOMAIN
from custom_components.heatpump_planner.core.planner import plan as real_plan
from custom_components.heatpump_planner.core.types import ControlTier, Mode, PlanResult

from .runtime_helpers import advance, prepare, runtime_env, setup_entry  # noqa: F401

pytestmark = pytest.mark.usefixtures("runtime_env")


async def test_stalled_tick_raises_issue_and_releases(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-2)
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_set_mode(Mode.LIVE)
    real_tick = coordinator._async_run_tick
    coordinator._async_run_tick = AsyncMock(return_value=coordinator.data)  # ticks never complete
    issue_id = f"{entry.entry_id}_planner_stalled"
    for _ in range(7):  # 35 min: not stalled yet
        await advance(hass, freezer, 300)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None and not calls
    for _ in range(2):  # > 40 min since setup
        await advance(hass, freezer, 300)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    assert coordinator.stalled and coordinator.data.status == "stalled"
    assert coordinator.data.tier == ControlTier.HOLD
    assert [c.data["value"] for c in calls] == [0]  # live at −2 < fallback 0: release

    coordinator._async_run_tick = real_tick
    await advance(hass, freezer, 900)
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None and not coordinator.stalled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def _settle(hass: HomeAssistant) -> None:
    """Let the executor finish and the future's done callbacks run (the loop clock is frozen)."""
    await hass.async_block_till_done()
    for _ in range(5):
        await asyncio.sleep(0)


async def _blocked_solve(hass: HomeAssistant, freezer: Any, monkeypatch: pytest.MonkeyPatch, coordinator: Any
                         ) -> tuple[threading.Event, list[PlanResult]]:  # fmt: skip
    """Start a tick whose MPC solve blocks; time out the coordinator's wait (20 s) and finish the tick."""
    release, slow = threading.Event(), []

    def plan(inp: Any, tier: ControlTier) -> PlanResult:
        result = real_plan(inp, tier)
        if tier == ControlTier.MPC and not slow:
            result = replace(result, requested_offset=3)
            slow.append(result)
            release.wait(30)
        return result

    monkeypatch.setattr(coordinator_mod, "plan", plan)
    task = hass.async_create_task(coordinator.async_tick(trigger="test"))
    for _ in range(100):
        if slow:
            break
        await hass.async_add_executor_job(threading.Event().wait, 0.05)
    freezer.tick(timedelta(seconds=25))
    async_fire_time_changed(hass)  # fires the solve timeout
    await task
    assert "solve_timeout" in coordinator.data.warnings and coordinator.data.tier == ControlTier.RULE
    return release, slow


async def test_abandoned_solve_ignored(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    release, slow = await _blocked_solve(hass, freezer, monkeypatch, coordinator)
    try:
        assert coordinator._solve is not None
        fut = coordinator._solve[0]
        freezer.tick(timedelta(seconds=61))
        await coordinator.async_watchdog()  # older than 60 s: abandoned
        assert coordinator._solve is None
    finally:
        release.set()
    await fut  # the late result has arrived (and been ignored) before the assertion
    await _settle(hass)
    assert coordinator.last_plan is not slow[0]  # the late result is ignored
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_late_solve_adopted_when_not_abandoned(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, monkeypatch: pytest.MonkeyPatch
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    release, slow = await _blocked_solve(hass, freezer, monkeypatch, coordinator)
    fut = coordinator._solve[0]
    release.set()
    await fut  # the solver thread is done; _late_result was registered first, so it has run
    await _settle(hass)
    assert coordinator.last_plan is slow[0] and coordinator._solve is None
    assert await hass.config_entries.async_unload(entry.entry_id)

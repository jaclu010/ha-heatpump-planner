"""Per-sensor indoor settings reach the estimator: comfort offset, zone weight and stale override."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .runtime_helpers import INDOOR, prepare, runtime_env, setup_entry  # noqa: F401

pytestmark = pytest.mark.usefixtures("runtime_env")
SMOKE = "sensor.smoke"


async def test_offsets_weights_and_stale_reach_the_estimator(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(SMOKE, "19.3", {"unit_of_measurement": "°C"})
    adjust = {INDOOR: {"offset": 0.0, "weight": 2.0, "stale_min": 120},
              SMOKE: {"offset": 0.7, "weight": 0.5, "stale_min": None}}  # fmt: skip
    entry = await setup_entry(hass, {"indoor_entities": [INDOOR, SMOKE], "indoor_adjust": adjust})
    est = entry.runtime_data.estimator
    sensors = est._sensors
    assert (sensors[INDOOR].offset, sensors[INDOOR].weight, sensors[INDOOR].stale_s) == (0.0, 2.0, 7200.0)
    assert (sensors[SMOKE].offset, sensors[SMOKE].weight) == (0.7, 0.5)
    t_in, _ = est.zone()
    assert t_in is not None and abs(t_in - (2 * 20.0 + 0.5 * (19.3 + 0.7)) / 2.5) < 0.05


async def test_defaults_without_settings(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    s = entry.runtime_data.estimator._sensors[INDOOR]
    assert (s.offset, s.weight, s.stale_s) == (0.0, 1.0, 24 * 3600.0)


def test_dm_forecast_looks_one_block_ahead() -> None:
    from dataclasses import replace

    from custom_components.heatpump_planner.coordinator import PlannerCoordinator
    from custom_components.heatpump_planner.core.planner import plan
    from custom_components.heatpump_planner.core.types import ControlTier

    from ..pure.plan_inputs import inputs

    r = plan(inputs(), ControlTier.MPC)
    blocks = list(r.blocks)
    blocks[0] = replace(blocks[0], dm_end=-200.0)
    blocks[1] = replace(blocks[1], dm_end=-450.0)
    blocks[2] = replace(blocks[2], dm_end=-900.0)
    r = replace(r, blocks=tuple(blocks))
    assert PlannerCoordinator._dm_forecast(r, r.blocks[0]) == -450.0
    assert PlannerCoordinator._dm_forecast(None, None) is None

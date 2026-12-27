"""Services: every service, the get_plan shape, override, regime breaks and validation errors."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner import learner as learner_mod
from custom_components.heatpump_planner.const import CONF_HW_OUTPUT_ENTITY, DOMAIN
from custom_components.heatpump_planner.core.types import ControlTier, Mode
from custom_components.heatpump_planner.writer import now_ts

from .runtime_helpers import advance, prepare, runtime_env, setup_entry  # noqa: F401

pytestmark = pytest.mark.usefixtures("runtime_env")


@pytest.fixture
async def entry(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker) -> Any:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set("switch.hw_boost", "off")
    e = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: "switch.hw_boost"})
    await e.runtime_data.coordinator.async_set_hw_mode(Mode.LIVE)
    await advance(hass, freezer, 61)
    yield e
    await hass.config_entries.async_unload(e.entry_id)


async def call(hass: HomeAssistant, service: str, **data: Any) -> Any:
    response = service == "get_plan"
    return await hass.services.async_call(DOMAIN, service, data, blocking=True, return_response=response)


async def test_replan_ticks(hass: HomeAssistant, entry: Any) -> None:
    coordinator = entry.runtime_data.coordinator
    before = len(coordinator.records)
    await call(hass, "replan", config_entry_id=entry.entry_id)
    assert len(coordinator.records) == before + 1


async def test_get_plan_shape(hass: HomeAssistant, entry: Any) -> None:
    resp = await call(hass, "get_plan")
    assert set(resp) == {"plan", "trajectory", "explanation", "health", "model", "prices"}
    assert resp["plan"] and {"start", "offset", "base_offset", "reason"} <= set(resp["plan"][0])
    assert len(resp["trajectory"][0]) == 2 and resp["explanation"]
    assert resp["health"]["indoor"] == "ok"
    assert resp["model"]["source"] == "prior" and resp["prices"]["currency"]


async def test_override_and_clear(hass: HomeAssistant, entry: Any, freezer: Any) -> None:
    coordinator = entry.runtime_data.coordinator
    await call(hass, "set_override", offset=2, duration={"hours": 1})
    assert coordinator.data.tier == ControlTier.OVERRIDE and coordinator.data.record.requested == 2
    assert coordinator.override is not None and coordinator.override[0] == 2
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_override", offset=20, duration={"hours": 1})
    assert err.value.translation_key == "offset_out_of_range"
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "set_override", offset=1, duration={"minutes": 5})
    assert err.value.translation_key == "duration_out_of_range"
    await call(hass, "clear_override")
    assert coordinator.override is None and coordinator.data.tier != ControlTier.OVERRIDE
    await call(hass, "set_override", offset=1, duration={"minutes": 10})
    await advance(hass, freezer, 900)  # expired
    assert coordinator.override is None and coordinator.data.tier != ControlTier.OVERRIDE


async def test_regime_breaks(hass: HomeAssistant, entry: Any) -> None:
    learner = entry.runtime_data.learner
    at = dt_util.utcnow() - timedelta(days=2)
    await call(hass, "add_regime_break", at=at.isoformat(), note="pump service")
    await call(hass, "add_regime_break", at=(at - timedelta(days=1)).isoformat())
    stamp = int(at.timestamp())
    assert [b[0] for b in learner.regime_breaks] == [stamp - 86400, stamp]
    assert learner.regime_breaks[1][1:] == ("pump service", "user")
    await call(hass, "remove_regime_break", at=(at + timedelta(minutes=5)).isoformat())
    assert [b[0] for b in learner.regime_breaks] == [stamp - 86400]
    await call(hass, "remove_regime_break", at=(at + timedelta(hours=5)).isoformat())  # none within 10 min
    assert len(learner.regime_breaks) == 1


async def test_refit_and_reset_model(
    hass: HomeAssistant, entry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    learner = entry.runtime_data.learner

    def fake_fit(buf: Any, prev: Any, *args: Any) -> tuple:
        return replace(prev, source="fit", fitted_at=now_ts()), {"house_accepted": True, "rejected": []}

    monkeypatch.setattr(learner_mod, "run_fit", fake_fit)
    await call(hass, "refit_model")
    assert learner.model.source == "fit" and learner.reports[-1]["reason"] == "service"
    since = dt_util.utcnow() - timedelta(days=3)
    await call(hass, "reset_model", since=since.isoformat())
    assert learner.model.source == "calibrated" and learner.training_since == int(since.timestamp())
    await call(hass, "reset_model")
    assert learner.training_since == now_ts()


async def test_boost_hot_water(hass: HomeAssistant, entry: Any) -> None:
    turn_on = async_mock_service(hass, "switch", "turn_on")
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "boost_hot_water")
    assert err.value.translation_key == "not_live"
    await entry.runtime_data.coordinator.async_set_mode(Mode.LIVE)
    await call(hass, "boost_hot_water")
    assert len(turn_on) == 1 and turn_on[0].data["entity_id"] == "switch.hw_boost"
    async_mock_service(hass, "switch", "turn_off")
    await entry.runtime_data.hw.async_end_boost()


async def test_entry_resolution(hass: HomeAssistant, entry: Any) -> None:
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "replan", config_entry_id="nope")
    assert err.value.translation_key == "entry_not_found"
    await setup_entry(hass, entry_id="planner2")
    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "replan")  # two entries: the id is required
    assert err.value.translation_key == "entry_not_found"
    await hass.config_entries.async_unload("planner2")

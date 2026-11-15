"""Reconfigure: a new output entity gets a new unique id, the curve back to its prior, writer state
cleared and the house model kept."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import DOMAIN
from custom_components.heatpump_planner.core.defaults import CURVE_G
from custom_components.heatpump_planner.core.types import Mode

from .flow_helpers import check_translations, configure
from .runtime_helpers import OUTPUT, OUTPUT_ATTRS, advance, prepare, setup_entry

NEW_OUTPUT = "number.offset2"


async def test_reconfigure_output(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    now = await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(NEW_OUTPUT, "0", OUTPUT_ATTRS)
    hass.states.async_set("number.taken", "0", OUTPUT_ATTRS)
    hass.states.async_set("number.tiny", "0", {"min": 0, "max": 1, "step": 1})
    MockConfigEntry(domain=DOMAIN, unique_id="number.taken", data={"output_entity": "number.taken"},
                    disabled_by=ConfigEntryDisabler.USER).add_to_hass(hass)  # fmt: skip
    entry = await setup_entry(hass)
    await advance(hass, freezer, 61)
    rt = entry.runtime_data
    rt.writer.restore({"last_write_ts": now, "last_write_value": -1.0, "writes": [[now, -1.0]]})
    model = rt.learner._model
    rt.learner._model = replace(model, house=replace(model.house, a=0.02), curve=replace(model.curve, g=2.5))

    result = await entry.start_reconfigure_flow(hass)
    check_translations(result)
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await configure(hass, result["flow_id"], {"output_entity": "number.tiny"})
    assert result["errors"] == {"output_entity": "output_range_small"}
    result = await configure(hass, result["flow_id"], {"output_entity": "number.taken"})
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "already_configured"

    result = await entry.start_reconfigure_flow(hass)
    result = await configure(hass, result["flow_id"], {"output_entity": NEW_OUTPUT})
    assert result["type"] == FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == NEW_OUTPUT and entry.data["output_entity"] == NEW_OUTPUT
    new = entry.runtime_data
    assert new is not rt and new.writer.last_write is None and new.writer.writes_last_24h(now) == 0
    assert new.learner.model.curve.g == CURVE_G  # back to the prior
    assert new.learner.model.house.a == 0.02  # house model kept
    await hass.config_entries.async_unload(entry.entry_id)


async def test_reconfigure_while_live_releases_old_output(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """The old output gets the fallback back; the new output starts in shadow."""
    now = await prepare(hass, freezer, aioclient_mock, output=-3)
    hass.states.async_set(NEW_OUTPUT, "0", OUTPUT_ATTRS)
    entry = await setup_entry(hass)
    calls = async_mock_service(hass, "number", "set_value")  # after the number platform registered its own
    rt = entry.runtime_data
    await rt.coordinator.async_set_mode(Mode.LIVE)
    rt.writer.restore({"last_write_ts": now, "last_write_value": -3.0, "writes": [[now, -3]]})  # ours

    result = await entry.start_reconfigure_flow(hass)
    result = await configure(hass, result["flow_id"], {"output_entity": NEW_OUTPUT})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert [(c.data["entity_id"], c.data["value"]) for c in calls] == [(OUTPUT, 0)]
    assert entry.runtime_data.coordinator.mode == Mode.SHADOW
    await hass.config_entries.async_unload(entry.entry_id)

"""v0.4.6 fixed daytime heater cap in Home Assistant: the option, the live write at the next tick (and only
one), an option change while live, the sensor's reason / explanation / attributes, diagnostics, and the repair
issue without a power tariff."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HEATER_ALLOWANCE_MIN_KW,
    CONF_HEATER_CAP_ENTITY,
    CONF_HEATER_DAY_FIXED_KW,
    CONF_HEATER_NIGHT_UNCAPPED,
    DOMAIN,
    OPTION_DEFAULTS,
)
from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.heatpump_planner.heater_text import explanation
from custom_components.heatpump_planner.issues import issue_id
from custom_components.heatpump_planner.sensor import CAP_REASONS, _heater_cap_attrs

from .runtime_helpers import OUTPUT_ATTRS, advance, prepare, runtime_env, setup_entry  # noqa: F401
from .test_heater_policy import CAP, CAP_ATTRS, HP, METER, TARIFF

FIXED = {**TARIFF, CONF_HEATER_CAP_ENTITY: CAP, CONF_HEATER_DAY_FIXED_KW: 2.0, CONF_HEATER_NIGHT_UNCAPPED: True,
         CONF_HEATER_ALLOWANCE_MIN_KW: 4.0}  # fmt: skip


@pytest.fixture
def cap_calls(hass: HomeAssistant) -> list:
    calls: list = []

    @callback
    def set_value(call: ServiceCall) -> None:
        eid = call.data["entity_id"]
        if eid == CAP:
            calls.append(call)
        hass.states.async_set(eid, str(call.data["value"]), CAP_ATTRS if eid == CAP else OUTPUT_ATTRS,
                              context=call.context)  # fmt: skip

    hass.services.async_register("number", "set_value", set_value)
    return calls


async def _start(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, opts: dict):
    await prepare(hass, freezer, aioclient_mock)  # Monday 12:01 local: the day group
    hass.states.async_set(METER, "3.0", {"unit_of_measurement": "kW"})
    hass.states.async_set(HP, "1000", {"unit_of_measurement": "W"})
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    entry = await setup_entry(hass, opts)
    await advance(hass, freezer, 61)
    return entry


def test_option_default_and_text() -> None:
    assert OPTION_DEFAULTS[CONF_HEATER_DAY_FIXED_KW] is None
    assert "heater_cap_fixed" in CAP_REASONS
    assert explanation("sv", Reason.HEATER_CAP_FIXED, 2.0) == "Elpatron max 2.0 kW (fast tak dagtid)."
    assert explanation("en", Reason.HEATER_CAP_FIXED, 0.0) == "Heater max 0.0 kW (fixed daytime cap)."
    assert explanation("sv-SE", Reason.HEATER_CAP_RELEASE, 6.5, uncapped=True) == (
        "Elpatron max 6.5 kW (natt, obegränsad)."
    )
    assert explanation("en", None, 2.0) == "" and explanation("en", "deadband", 2.0) == ""


@pytest.mark.usefixtures("runtime_env")
async def test_live_writes_the_fixed_cap_once(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    """Live at noon: one write of the fixed value, then nothing more for hours (the heater draws the cap, the
    house load moves); the sensor says why. An option change while live applies at the next tick, once."""
    entry = await _start(hass, freezer, aioclient_mock, FIXED)
    c = entry.runtime_data.coordinator
    await c.async_set_heater_mode(Mode.LIVE)
    await c.async_set_mode(Mode.LIVE)
    for k in range(16):  # four hours of ticks with a moving house load and the heater at the cap
        hass.states.async_set(METER, str(3.0 + (k % 3)), {"unit_of_measurement": "kW"}, force_update=True)
        await advance(hass, freezer, 900)
    assert [call.data["value"] for call in cap_calls] == [2.0]
    h = c.data.heater
    assert h["reason"] == "heater_cap_fixed" and h["planned_cap"] == 2.0 and h["fixed_kw"] == 2.0
    assert h["day_fixed_option_kw"] == 2.0 and h["fixed_inactive"] is None
    assert h["explanation"] == "Heater max 2.0 kW (fixed daytime cap)."
    assert h["allowance_kw"] is None and h["live"]["allowance_kw"] is None  # F_min is ignored
    attrs = _heater_cap_attrs(c.data, c)
    assert attrs["fixed_kw"] == 2.0 and attrs["explanation"] == h["explanation"]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["heater"]["report"]["day_fixed_option_kw"] == 2.0
    # an option change while live: the entry reloads, the next tick writes the new value, once
    hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_HEATER_DAY_FIXED_KW: 3.0})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    c = entry.runtime_data.coordinator
    await c.async_set_heater_mode(Mode.LIVE)
    await c.async_set_mode(Mode.LIVE)
    for _ in range(8):
        await advance(hass, freezer, 900)
    assert [call.data["value"] for call in cap_calls] == [2.0, 3.0]
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("runtime_env")
async def test_shadow_would_write_the_fixed_cap(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    entry = await _start(hass, freezer, aioclient_mock, FIXED)
    c = entry.runtime_data.coordinator
    await c.async_set_mode(Mode.LIVE)  # the heater select stays shadow
    for _ in range(8):
        await advance(hass, freezer, 900)
    h = c.data.heater
    assert not cap_calls
    assert h["shadow_cap"] == 2.0 and h["would_writes_24h"] == 1
    assert entry.runtime_data.heater_writer.shadow_write_times(int(freezer.time_to_freeze.timestamp()))
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("runtime_env")
async def test_no_tariff_raises_a_repair(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    """Without the power tariff there is no day group: the fixed cap is not applied and a repair says so."""
    entry = await _start(
        hass, freezer, aioclient_mock, {CONF_HEATER_CAP_ENTITY: CAP, CONF_HEATER_DAY_FIXED_KW: 2.0}
    )
    c = entry.runtime_data.coordinator
    await advance(hass, freezer, 900)
    assert c.heater_fixed_inactive() == "no_tariff" and c.data.heater["fixed_inactive"] == "no_tariff"
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, issue_id(entry.entry_id, "heater_fixed_no_tariff")) is not None
    assert c.data.heater["fixed_kw"] is None and c.data.heater["planned_cap"] == 6.5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_takes_the_fixed_cap(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    from homeassistant.data_entry_flow import FlowResultType
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from .flow_helpers import configure, set_inputs
    from .runtime_helpers import OUTPUT
    from .test_options_flow import OPTIONS

    set_inputs(hass)
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    with (
        patch("custom_components.heatpump_planner.async_setup_entry", return_value=True),
        patch("custom_components.heatpump_planner.async_unload_entry", return_value=True),
    ):
        e = MockConfigEntry(domain=DOMAIN, unique_id=OUTPUT, data={"output_entity": OUTPUT}, options=OPTIONS)
        e.add_to_hass(hass)
        assert await hass.config_entries.async_setup(e.entry_id)
        result = await hass.config_entries.options.async_init(e.entry_id)
        result = await configure(hass, result["flow_id"], {"next_step_id": "heater"}, "options")
        user = {CONF_HEATER_CAP_ENTITY: CAP, CONF_HEATER_DAY_FIXED_KW: 0.0, CONF_HEATER_NIGHT_UNCAPPED: True}
        result = await configure(hass, result["flow_id"], user, "options")
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert e.options[CONF_HEATER_DAY_FIXED_KW] == 0.0  # 0 = heater only at night (not "off")
        await hass.config_entries.async_unload(e.entry_id)

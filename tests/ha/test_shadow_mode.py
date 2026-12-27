"""Shadow mode: 24 h of quarter ticks make zero state-changing calls; would_write is shown."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner import coordinator as coordinator_module
from custom_components.heatpump_planner.const import (
    CONF_DM_ENTITY,
    CONF_HW_AVOID_TARIFF_DAY,
    CONF_HW_BOOST_OPTION,
    CONF_HW_MIN_SPREAD_PCT,
    CONF_HW_NORMAL_OPTION,
    CONF_HW_OUTPUT_ENTITY,
    CONF_LEASE_ENABLED,
    CONF_LEASE_KIND,
    CONF_UP_PER_WRITE,
    SETTING_HW_BOOST_ENABLED,
)
from custom_components.heatpump_planner.core.types import ControlTier, Mode, Reason

from .runtime_helpers import (  # noqa: F401
    INDOOR,
    OUTPUT,
    OUTPUT_ATTRS,
    advance,
    prepare,
    runtime_env,
    setup_entry,
)

pytestmark = pytest.mark.usefixtures("runtime_env")

HW_SELECT = "select.hot_water"
STATE_CHANGING = (
    ("number", "set_value"),
    ("input_number", "set_value"),
    ("select", "select_option"),
    ("input_select", "select_option"),
    ("switch", "turn_on"),
    ("switch", "turn_off"),
    ("input_boolean", "turn_on"),
    ("input_boolean", "turn_off"),
    ("mqtt", "publish"),
    ("input_datetime", "set_datetime"),
)
OPTS = {
    CONF_HW_OUTPUT_ENTITY: HW_SELECT,
    CONF_HW_BOOST_OPTION: "Boost",
    CONF_HW_NORMAL_OPTION: "Normal",
    CONF_HW_MIN_SPREAD_PCT: 5,
    CONF_HW_AVOID_TARIFF_DAY: False,
    CONF_LEASE_ENABLED: True,
    CONF_LEASE_KIND: "mqtt",
}


async def test_zero_state_changing_calls_over_24h(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-3)
    hass.states.async_set(HW_SELECT, "Normal", {"options": ["Normal", "Boost"]})
    calls = [c for domain, service in STATE_CHANGING for c in [async_mock_service(hass, domain, service)]]
    entry = await setup_entry(hass, OPTS)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_set_hw_mode(Mode.LIVE)  # v0.4.8: shadow only through the planner mode
    await coordinator.async_set_setting(SETTING_HW_BOOST_ENABLED, True)
    assert coordinator.mode == Mode.SHADOW

    would_write, tiers, hw_events = [], set(), []
    hass.bus.async_listen("logbook_entry", hw_events.append)
    for i in range(96):
        if i % 4 == 0:  # the indoor sensor reports now and then
            hass.states.async_set(
                INDOOR, f"{20.0 + 0.1 * ((i // 4) % 3 - 1):.1f}", {"unit_of_measurement": "°C"}
            )
        if i == 50:  # nibepi changes the offset: recorded, but no hold in shadow
            hass.states.async_set(OUTPUT, "-2", OUTPUT_ATTRS)
        await advance(hass, freezer, 900)
        state = coordinator.data
        tiers.add(state.tier)
        if state.would_write is not None:
            would_write.append(state.would_write)
        assert state.decision is not None and not state.decision.write
        assert state.decision.reason in (Reason.SHADOW,)

    assert all(not c for c in calls), [c for c in calls if c]
    assert ControlTier.MPC in tiers
    assert would_write and all(-3 <= v <= 3 for v in would_write)
    writer = entry.runtime_data.writer
    assert writer.last_write is None and writer.writes_last_24h(coordinator.data.now) == 0
    ext = writer.external
    assert ext.events and ext.events[-1][2] == -2.0
    assert ext.hold_until is None and ext.lockout_until is None
    assert len(coordinator.records) >= 96
    assert any(e.data.get("message", "").startswith("would boost hot water") for e in hw_events)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(("dm_state", "up"), [(None, 1), ("unavailable", 1), ("-200", 3)])
async def test_up_per_write_forced_to_one_without_dm(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, dm_state: str | None, up: int
) -> None:
    """No healthy DM input means no DM guard, so at most one step up per write."""
    await prepare(hass, freezer, aioclient_mock)
    options: dict[str, Any] = {CONF_UP_PER_WRITE: 3}
    if dm_state is not None:
        hass.states.async_set("sensor.dm", dm_state)
        options[CONF_DM_ENTITY] = "sensor.dm"
    entry = await setup_entry(hass, options)
    seen: list = []
    real = coordinator_module.decide_write
    with patch.object(coordinator_module, "decide_write", lambda g: seen.append(g) or real(g)):
        await advance(hass, freezer, 61)
    assert seen and seen[-1].limits.up_per_write == up
    assert await hass.config_entries.async_unload(entry.entry_id)

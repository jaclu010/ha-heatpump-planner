"""v0.4.8 hot-water control select (off / shadow / live): when it exists, its persistence, the refusal of live
without a boost output, the release of a running boost on leaving live, the shadow would-boost log, the
plan sensor's text per mode and the one-time migration of the retired `hw_enabled` option."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_BOOST_OPTION,
    CONF_HW_ENABLED,
    CONF_HW_NORMAL_OPTION,
    CONF_HW_OUTPUT_ENTITY,
    DOMAIN,
)
from custom_components.heatpump_planner.core.types import HwBlock, Mode
from custom_components.heatpump_planner.hotwater_ha import HotWaterExecutor, hw_plan_report

from .runtime_helpers import START, advance, prepare, setup_entry, ts
from .test_hotwater_plan_live import BOOST, PRIO, _plan_state
from .test_hotwater_plan_live import _setup as _setup_pattern

T0 = ts(START)
KEY = f"{DOMAIN}.planner1"
SELECT = "input_select.hw_mode"  # its service is mocked; select.* would also catch the planner's own
SELECT_OPTS = {
    CONF_HW_OUTPUT_ENTITY: SELECT,
    CONF_HW_BOOST_OPTION: "Engångshöjning",
    CONF_HW_NORMAL_OPTION: "Normal",
}


def _eid(hass: HomeAssistant, entry: Any) -> str:
    return er.async_get(hass).async_get_entity_id("select", DOMAIN, f"{entry.entry_id}_hw_control") or ""


async def _select(hass: HomeAssistant, entry: Any, option: str) -> None:
    await hass.services.async_call(
        "select", "select_option", {"entity_id": _eid(hass, entry), "option": option}, blocking=True
    )
    await hass.async_block_till_done()


# --- the select -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "exists"),
    [({}, False), ({CONF_HW_ACTIVE_ENTITY: PRIO}, True), ({CONF_HW_OUTPUT_ENTITY: BOOST}, True)],
)
async def test_select_exists_with_hot_water_and_starts_shadow(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, options: dict, exists: bool
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass, options)
    eid = _eid(hass, entry)
    assert bool(eid) is exists
    if exists:
        state = hass.states.get(eid)
        assert state.state == "shadow" and state.attributes["options"] == ["off", "shadow", "live"]
        reg = er.async_get(hass).async_get(eid)
        assert reg.unique_id == "planner1_hw_control" and reg.entity_category == "config"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_live_refused_without_an_output(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass, {CONF_HW_ACTIVE_ENTITY: PRIO})
    with pytest.raises(ServiceValidationError) as err:
        await _select(hass, entry, "live")
    assert err.value.translation_key == "hw_live_needs_output" and err.value.translation_domain == DOMAIN
    assert entry.runtime_data.coordinator.hw_mode == Mode.SHADOW
    assert hass.states.get(_eid(hass, entry)).state == "shadow"
    await _select(hass, entry, "off")  # off and shadow need no output
    assert entry.runtime_data.coordinator.hw_mode == Mode.OFF
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_transitions_are_persisted(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(BOOST, "off")
    entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST})
    c = entry.runtime_data.coordinator
    for option in ("off", "live", "shadow", "live"):
        await _select(hass, entry, option)
        assert c.hw_mode == Mode(option) and hass.states.get(_eid(hass, entry)).state == option
        assert hass_storage[KEY]["data"]["hw"]["mode"] == option
    assert c.hw_effective() == Mode.SHADOW  # the planner is in shadow: live boosts wait for it
    await c.async_set_mode(Mode.LIVE)
    assert c.hw_effective() == Mode.LIVE
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.coordinator.hw_mode == Mode.LIVE  # restored
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_stored_live_without_output_starts_shadow(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """The output was removed after live was chosen: the select shows shadow, never a live that cannot be."""
    await prepare(hass, freezer, aioclient_mock)
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": {"hw": {"mode": "live"}}}
    entry = await setup_entry(hass, {CONF_HW_ACTIVE_ENTITY: PRIO})
    assert entry.runtime_data.coordinator.hw_mode == Mode.SHADOW
    assert await hass.config_entries.async_unload(entry.entry_id)


# --- leaving live ends a running boost --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exit_by", ["select_shadow", "select_off", "planner_shadow", "planner_off", "unload"]
)
@pytest.mark.parametrize("kind", ["switch", "select"])
async def test_leaving_live_mid_boost_releases_at_once(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, exit_by: str, kind: str
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    if kind == "switch":
        hass.states.async_set(BOOST, "on")
        entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST})
        calls = async_mock_service(hass, "switch", "turn_off")  # after the switch platform registered its own
    else:
        hass.states.async_set(SELECT, "Engångshöjning", {"options": ["Normal", "Engångshöjning"]})
        entry = await setup_entry(hass, SELECT_OPTS)
        calls = async_mock_service(hass, "input_select", "select_option")
    c, hw = entry.runtime_data.coordinator, entry.runtime_data.hw
    await c.async_set_mode(Mode.LIVE)
    await _select(hass, entry, "live")
    if kind == "switch":  # a boost started 10 min ago, due to end in 50 min
        hw.pending_off_ts = T0 + 3000
    else:
        hw.revert_ts = T0 + 3000
    assert hw.boost_running and not calls
    if exit_by == "select_shadow":
        await _select(hass, entry, "shadow")
    elif exit_by == "select_off":
        await _select(hass, entry, "off")
    elif exit_by == "planner_shadow":
        await c.async_set_mode(Mode.SHADOW)
    elif exit_by == "planner_off":
        await c.async_set_mode(Mode.OFF)
    else:
        assert await hass.config_entries.async_unload(entry.entry_id)
    want = {"entity_id": BOOST} if kind == "switch" else {"entity_id": SELECT, "option": "Normal"}
    assert [call.data for call in calls] == [want]
    assert not hw.boost_running
    if exit_by != "unload":
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert len(calls) == 1  # nothing left to end on unload


async def test_no_release_without_a_running_boost_or_staying_live(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(BOOST, "on")
    entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST})
    calls = async_mock_service(hass, "switch", "turn_off")
    c, hw = entry.runtime_data.coordinator, entry.runtime_data.hw
    await _select(hass, entry, "live")  # the planner is in shadow: not effectively live
    hw.pending_off_ts = T0 + 3000
    await _select(hass, entry, "shadow")  # shadow -> shadow effectively: not leaving live
    assert not calls and hw.boost_running
    hw.pending_off_ts = None
    await c.async_set_mode(Mode.LIVE)
    await _select(hass, entry, "live")
    await _select(hass, entry, "shadow")  # leaving live, but no boost is running
    assert not calls
    assert await hass.config_entries.async_unload(entry.entry_id)


# --- shadow: the would-boost log --------------------------------------------------------------------------------


async def test_shadow_would_boost_log(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    hass.states.async_set(BOOST, "off")
    calls = async_mock_service(hass, "switch", "turn_on")
    ex = HotWaterExecutor(hass, "planner1", {CONF_HW_OUTPUT_ENTITY: BOOST})
    block = HwBlock(start=T0, end=T0 + 3600, kwh=1.5, planned_at=T0 - 7200, locked=True)
    snap = type("S", (), {"hw_active": False, "hw_temp": None})()
    assert await ex.async_tick(T0 + 60, (block,), Mode.SHADOW, snap) == "would_boost"
    assert await ex.async_tick(T0 + 960, (block,), Mode.SHADOW, snap) is None  # once per block
    assert not calls and list(ex.would_boosts) == [T0] and ex.would_boosts_24h(T0 + 960) == 1
    assert ex.would_boosts_24h(T0 + 86400 + 1) == 0  # a day later it is out of the window
    again = HotWaterExecutor(hass, "planner1", {CONF_HW_OUTPUT_ENTITY: BOOST})
    again.restore(ex.as_dict())
    assert list(again.would_boosts) == [T0]


# --- the plan and the sensor per mode (a learned pattern) ---------------------------------------------------------


async def test_shadow_plans_but_switches_nothing(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup_pattern(hass, freezer, aioclient_mock, **{CONF_HW_OUTPUT_ENTITY: BOOST})
    c = entry.runtime_data.coordinator
    assert c.hw_mode == Mode.SHADOW and c.hw_plan is not None
    assert c.hw_blocks == () and c.hw_would_blocks == c.hw_plan.blocks  # the heating plan sees no boosts
    attrs = _plan_state(hass, entry).attributes
    assert attrs["mode"] == "shadow" and attrs["effective_mode"] == "shadow" and attrs["enabled"] is False
    assert attrs["explanation"].startswith("Hot-water control in shadow: this is what it would do")
    assert "would_boosts_24h" in attrs and "last_would_boost" in attrs
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_off_reports_no_plan_and_keeps_the_pattern(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup_pattern(hass, freezer, aioclient_mock, **{CONF_HW_OUTPUT_ENTITY: BOOST})
    c = entry.runtime_data.coordinator
    await _select(hass, entry, "off")
    await advance(hass, freezer, 900)
    st = _plan_state(hass, entry)
    assert st.state == "off" and st.attributes["mode"] == "off" and st.attributes["next_boost"] is None
    assert st.attributes["would_boost"] == [] and st.attributes["pattern"]["days"] >= 14
    assert st.attributes["explanation"].startswith("Hot-water control is off: no boosts are planned or made")
    assert c.hw_plan is None and c.hw_blocks == () and c.hw_would_blocks == () and c.hw_pattern is not None
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_live_texts_follow_the_planner(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    entry = await _setup_pattern(hass, freezer, aioclient_mock, **{CONF_HW_OUTPUT_ENTITY: BOOST})
    c = entry.runtime_data.coordinator
    await _select(hass, entry, "live")
    await advance(hass, freezer, 900)
    attrs = _plan_state(hass, entry).attributes
    assert attrs["mode"] == "live" and attrs["effective_mode"] == "shadow" and attrs["enabled"] is True
    assert attrs["explanation"].startswith("Hot-water control is live, but the planner is in shadow")
    assert c.hw_blocks == c.hw_plan.blocks and c.hw_would_blocks == ()
    await c.async_set_mode(Mode.LIVE)
    await advance(hass, freezer, 900)
    attrs = _plan_state(hass, entry).attributes
    assert attrs["effective_mode"] == "live"  # v0.4.8: no boosting switch in between any more
    assert attrs["explanation"].startswith("Hot-water control is live: planned boosts are switched.")
    await c.async_set_mode(Mode.OFF)
    await advance(hass, freezer, 900)
    st = _plan_state(hass, entry)
    assert st.state == "off" and st.attributes["effective_mode"] == "off"
    assert st.attributes["explanation"].startswith("The planner is off")
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("lang", "hw_mode", "effective", "start"),
    [
        ("en", Mode.OFF, Mode.OFF, "Hot-water control is off"),
        ("en", Mode.SHADOW, Mode.SHADOW, "Hot-water control in shadow: this is what it would do"),
        ("en", Mode.LIVE, Mode.SHADOW, "Hot-water control is live, but the planner is in shadow"),
        ("en", Mode.LIVE, Mode.LIVE, "Hot-water control is live: planned boosts are switched."),
        ("en", Mode.SHADOW, Mode.OFF, "The planner is off"),
        ("sv", Mode.OFF, Mode.OFF, "Varmvattenstyrningen är av: inga höjningar planeras eller görs"),
        ("sv", Mode.SHADOW, Mode.SHADOW, "Varmvattenstyrningen är i skugga: så här skulle den göra"),
        ("sv", Mode.LIVE, Mode.SHADOW, "Varmvattenstyrningen är live, men planeraren är i skugga"),
        ("sv", Mode.LIVE, Mode.LIVE, "Varmvattenstyrningen är live: planerade höjningar kopplas in."),
        ("sv", Mode.SHADOW, Mode.OFF, "Planeraren är av"),
    ],
)
def test_explanation_per_mode(lang: str, hw_mode: Mode, effective: Mode, start: str) -> None:
    """Before a pattern is learned: the mode sentence, then (except off) that it is learning."""
    report = hw_plan_report(lang, None, None, hw_mode, effective, (None, None))
    assert report["explanation"].startswith(start)
    assert report["mode"] == str(hw_mode) and report["effective_mode"] == str(effective)
    assert report["plan_state"] == ("off" if effective == Mode.OFF else "learning")
    assert report["enabled"] is (hw_mode == Mode.LIVE)


# --- manual boost ---------------------------------------------------------------------------------------------


async def test_manual_boost_respects_the_select(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """v0.4.8: refused with the control off or without an output (and outside live, as before); in shadow and
    live it runs, as an explicit command."""
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(BOOST, "off")
    entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST})
    turn_on = async_mock_service(hass, "switch", "turn_on")
    async_mock_service(hass, "switch", "turn_off")
    c, hw = entry.runtime_data.coordinator, entry.runtime_data.hw

    async def boost() -> None:
        await hass.services.async_call(DOMAIN, "boost_hot_water", {}, blocking=True)

    with pytest.raises(ServiceValidationError) as err:
        await boost()
    assert err.value.translation_key == "not_live"  # the planner in shadow
    await c.async_set_mode(Mode.LIVE)
    await _select(hass, entry, "off")
    with pytest.raises(ServiceValidationError) as err:
        await boost()
    assert err.value.translation_key == "hw_control_off" and not turn_on
    for option in ("shadow", "live"):
        await _select(hass, entry, option)
        await boost()
        assert len(turn_on) == (1 if option == "shadow" else 2) and hw.boost_running
        await hw.async_end_boost()
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_manual_boost_refused_without_an_output(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass, {CONF_HW_ACTIVE_ENTITY: PRIO})
    await entry.runtime_data.coordinator.async_set_mode(Mode.LIVE)
    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(DOMAIN, "boost_hot_water", {}, blocking=True)
    assert err.value.translation_key == "hw_no_output"
    assert await hass.config_entries.async_unload(entry.entry_id)


# --- migration of the retired option and switch -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("hw_enabled", "output", "switch", "expected"),
    [
        (True, BOOST, True, Mode.LIVE),  # ticked, an output, the boosting switch on: boosts ran before
        (True, BOOST, False, Mode.SHADOW),  # the switch was off: no boosts before
        (True, BOOST, None, Mode.SHADOW),  # nothing stored yet: the switch's default (off)
        (False, BOOST, True, Mode.SHADOW),
        (True, None, True, Mode.SHADOW),
        (None, BOOST, True, Mode.SHADOW),  # never set: the old default (off) -> shadow
    ],
)
async def test_hw_enabled_option_migrates_to_the_select(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    hw_enabled: bool | None, output: str | None, switch: bool | None, expected: Mode,
) -> None:  # fmt: skip
    await prepare(hass, freezer, aioclient_mock)
    store = switch is not None
    if store:
        hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY,
                             "data": {"mode": "live", "settings": {"hw_boost_enabled": switch},
                                      "hw": {"blocks": [], "last_boost_ts": T0 - 86400}}}  # fmt: skip
    options: dict[str, Any] = {CONF_HW_ACTIVE_ENTITY: PRIO}
    if hw_enabled is not None:
        options[CONF_HW_ENABLED] = hw_enabled
    if output:
        options[CONF_HW_OUTPUT_ENTITY] = output
    entry = await setup_entry(hass, options, minor_version=1)  # a v0.4.7 entry
    assert entry.minor_version == 2 and CONF_HW_ENABLED not in entry.options
    assert entry.options[CONF_HW_ACTIVE_ENTITY] == PRIO  # the rest of the options unchanged
    c = entry.runtime_data.coordinator
    assert c.hw_mode == expected and hass.states.get(_eid(hass, entry)).state == str(expected)
    if store:
        hw = hass_storage[KEY]["data"]["hw"]
        assert hw["mode"] == str(expected) and hw["last_boost_ts"] == T0 - 86400  # the rest kept
        assert c.mode == Mode.LIVE
    assert "hw_boost_enabled" not in c.settings and "hw_boost_enabled" not in c.store_data()["settings"]
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_retired_boosting_switch_leaves_no_orphan(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """The v0.4.7 switch's registry entry is removed on setup; the other unique ids stay."""
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(BOOST, "off")
    entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST})
    reg = er.async_get(hass)
    old = reg.async_get_or_create("switch", DOMAIN, "planner1_hw_boost_enabled", config_entry=entry)
    before = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)} - {old.unique_id}
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    after = {e.unique_id for e in er.async_entries_for_config_entry(reg, entry.entry_id)}
    assert reg.async_get(old.entity_id) is None and after == before
    assert "planner1_hw_control" in after
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_migration_keeps_a_select_already_set(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass_storage[KEY] = {"version": 1, "minor_version": 1, "key": KEY, "data": {"hw": {"mode": "off"}}}
    entry = await setup_entry(hass, {CONF_HW_OUTPUT_ENTITY: BOOST, CONF_HW_ENABLED: True}, minor_version=1)
    assert entry.runtime_data.coordinator.hw_mode == Mode.OFF and CONF_HW_ENABLED not in entry.options
    assert await hass.config_entries.async_unload(entry.entry_id)

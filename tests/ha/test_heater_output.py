"""v0.4.2 heater max-power output: the writer (read-back, external hold, release), the runtime (shadow by
default, entities only when configured, lease payload, release on leaving live), and the options step."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant, ServiceCall, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HEATER_CAP_ENTITY,
    CONF_HEATER_NOMINAL_KW,
    DOMAIN,
    SETTING_HEATER_THRESHOLD,
)
from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.heatpump_planner.heater_writer import HeaterCapWriter
from custom_components.heatpump_planner.sensor import _heater_cap_attrs

from .runtime_helpers import OUTPUT, OUTPUT_ATTRS, advance, prepare, runtime_env, setup_entry  # noqa: F401

CAP = "number.heater_max_power"
CAP_ATTRS = {"min": 0.0, "max": 6.5, "step": 0.5, "unit_of_measurement": "kW"}
HEATER_OPTS = {CONF_HEATER_CAP_ENTITY: CAP}
HEATER_KEYS = {("select", "heater_control"), ("number", "heater_peak_threshold"), ("sensor", "heater_cap"),
               ("sensor", "heater_cap_reason")}  # fmt: skip


async def _noop() -> None:
    return None


@pytest.fixture
def cap_calls(hass: HomeAssistant) -> list:
    """number.set_value echoes with our context (the offset output and the heater cap share the service)."""
    calls: list = []

    @callback
    def set_value(call: ServiceCall) -> None:
        eid = call.data["entity_id"]
        attrs = CAP_ATTRS if eid == CAP else OUTPUT_ATTRS
        if eid == CAP:
            calls.append(call)
        hass.states.async_set(eid, str(call.data["value"]), attrs, context=call.context)

    hass.services.async_register("number", "set_value", set_value)
    return calls


def _writer(hass: HomeAssistant, mode: Mode = Mode.LIVE, **options: Any) -> HeaterCapWriter:
    w = HeaterCapWriter(hass, CAP, options, _noop)
    w.mode = mode
    w.async_start()
    return w


# --- writer ---------------------------------------------------------------------------------------------------


async def test_write_confirms_by_read_back(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass)
    assert w.nominal() == 6.5 and w.entity_range() == (0.0, 6.5, 0.5)
    assert await w.async_write(4.5, Reason.HEATER_CAP_PEAK)
    assert cap_calls[0].data == {"entity_id": CAP, "value": 4.5}
    assert w.current() == 4.5 and w.holds_our_value() and w.unconfirmed == 0
    assert w.last_write is not None and len(w.write_times(w.last_write[0])) == 1


async def test_shadow_never_writes(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass, Mode.SHADOW)
    assert not await w.async_write(4.5, Reason.HEATER_CAP_PEAK)
    assert not cap_calls and w.last_write is None


async def test_failed_write_is_taken_back(hass: HomeAssistant) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)  # no number.set_value service registered
    w = _writer(hass)
    assert not await w.async_write(4.5, Reason.HEATER_CAP_PEAK)
    assert w.last_write is None and not w.write_times(10**10)


async def test_external_change_holds_in_live(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass)
    hass.states.async_set(CAP, "3.0", CAP_ATTRS, context=Context(user_id="abc"))
    await hass.async_block_till_done()
    assert w.hold_until is not None
    w.resume()
    assert w.hold_until is None


async def test_release_on_leaving_live_only_if_ours(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass, **{CONF_HEATER_NOMINAL_KW: 6.0})
    assert w.nominal() == 6.0
    assert await w.async_write(3.0, Reason.HEATER_CAP_PEAK)
    assert await w.async_set_mode(Mode.SHADOW)
    assert cap_calls[-1].data["value"] == 6.0
    # someone else's value is left alone
    w.mode = Mode.LIVE
    assert await w.async_write(3.0, Reason.HEATER_CAP_PEAK)
    hass.states.async_set(CAP, "2.0", CAP_ATTRS)
    await hass.async_block_till_done()
    assert not await w.async_set_mode(Mode.OFF)


async def test_stop_release_and_restart_with_lease(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass, lease_enabled=True)
    assert await w.async_write(3.0, Reason.HEATER_CAP_PEAK)
    assert not await w.async_stop_release(restart=True)  # the lease covers a restart
    assert await w.async_stop_release(restart=False)
    assert cap_calls[-1].data["value"] == 6.5


async def test_persistence_round_trip(hass: HomeAssistant, cap_calls: list) -> None:
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass)
    assert await w.async_write(4.0, Reason.HEATER_CAP_PEAK)
    again = HeaterCapWriter(hass, CAP, {}, _noop)
    again.restore(w.as_dict())
    assert again.last_write == w.last_write and again.as_dict() == w.as_dict()


async def test_shadow_bookkeeping(hass: HomeAssistant, cap_calls: list) -> None:
    """v0.4.4: shadow keeps what live would have written (value and log), persisted, reset on a mode change and
    on a change from outside; nothing reaches the entity."""
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    w = _writer(hass, Mode.SHADOW)
    assert w.shadow_value() == 6.5 and w.shadow_last_write is None
    w.shadow_note(1000, 3.0, "binding")
    w.shadow_note(2000, 6.5, "leave_day")
    w.raise_since = 1500
    assert w.shadow_value() == 6.5 and w.shadow_last_write == (2000, 6.5)
    assert w.shadow_write_times(2000 + 3600) == (1000, 2000)
    assert w.shadow_write_times(1000 + 86400) == (2000,)
    again = HeaterCapWriter(hass, CAP, {}, _noop)
    again.restore(w.as_dict())
    assert again.as_dict() == w.as_dict() and again.raise_since == 1500
    w.shadow_note(3000, 2.5, "binding")
    hass.states.async_set(CAP, "5.0", CAP_ATTRS)  # set from outside: shadow follows, as live would
    await hass.async_block_till_done()
    assert w.shadow_value() == 5.0
    w.shadow_note(4000, 2.5, "binding")
    await w.async_set_mode(Mode.LIVE)
    assert w.shadow_value() == 5.0 and w.raise_since is None
    assert not cap_calls


# --- runtime --------------------------------------------------------------------------------------------------


async def _start(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, opts: dict | None = None
):
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    entry = await setup_entry(hass, HEATER_OPTS if opts is None else opts)
    await advance(hass, freezer, 61)
    return entry


@pytest.mark.usefixtures("runtime_env")
async def test_shadow_by_default_and_reported(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    entry = await _start(hass, freezer, aioclient_mock)
    c = entry.runtime_data.coordinator
    assert c.heater_mode == Mode.SHADOW
    await c.async_set_mode(Mode.LIVE)
    for _ in range(3):
        await advance(hass, freezer, 900)
    assert not cap_calls
    h = c.data.heater
    assert h["mode"] == "shadow" and h["effective_mode"] == "shadow" and h["nominal"] == 6.5
    assert h["current"] == 6.5
    assert h["would_writes_24h"] == 0 and h["shadow_cap"] == 6.5  # v0.4.4
    attrs = _heater_cap_attrs(
        c.data, c
    )  # v0.4.4: planned energy under its new name, the old keys for one version
    assert "heater_kwh_planned_24h" in attrs and "heater_kwh_24h" in attrs
    assert attrs["would_writes_24h"] == 0 and "guard_detail" in attrs
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["heater"]["mode"] == "shadow"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("runtime_env")
async def test_unconfigured_is_inert(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    entry = await _start(hass, freezer, aioclient_mock, opts={})
    c = entry.runtime_data.coordinator
    assert entry.runtime_data.heater_writer is None and c.data.heater == {}
    keys = {(e.domain, e.unique_id.removeprefix(f"{entry.entry_id}_"))
            for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)}  # fmt: skip
    assert not keys & HEATER_KEYS
    assert c.last_plan is not None and all(b.heater_cap is None for b in c.last_plan.blocks)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_select_and_threshold(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    entry = await _start(hass, freezer, aioclient_mock)
    eid = entry.entry_id
    reg = er.async_get(hass)
    keys = {
        (e.domain, e.unique_id.removeprefix(f"{eid}_")) for e in er.async_entries_for_config_entry(reg, eid)
    }
    assert HEATER_KEYS <= keys
    select = reg.async_get_entity_id("select", DOMAIN, f"{eid}_heater_control")
    assert hass.states.get(select).state == "shadow"
    number = reg.async_get_entity_id("number", DOMAIN, f"{eid}_heater_peak_threshold")
    assert float(hass.states.get(number).state) == 0.0  # unset: this month's peak
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 5.5}, blocking=True)
    c = entry.runtime_data.coordinator
    assert c.settings[SETTING_HEATER_THRESHOLD] == 5.5
    assert c._heater_threshold(None, [0]) == (5.5, ())
    await hass.services.async_call("select", "select_option", {"entity_id": select, "option": "live"},
                                   blocking=True)  # fmt: skip
    await hass.async_block_till_done(wait_background_tasks=True)
    assert c.heater_mode == Mode.LIVE
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("runtime_env")
async def test_live_release_and_lease_payload(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, cap_calls: list
) -> None:
    mqtt = async_mock_service(hass, "mqtt", "publish")
    entry = await _start(hass, freezer, aioclient_mock, opts={**HEATER_OPTS, "lease_enabled": True})
    c = entry.runtime_data.coordinator
    await c.async_set_heater_mode(Mode.LIVE)
    await c.async_set_mode(Mode.LIVE)
    hw = entry.runtime_data.heater_writer
    assert hw is not None and hw.mode == Mode.LIVE
    assert await hw.async_write(3.0, Reason.HEATER_CAP_PEAK)
    await advance(hass, freezer, 900)
    log = hw.writes_log()  # the plan restored nominal (no threshold), not before 15 min had passed
    assert log[-1][1:] == [6.5, str(Reason.HEATER_CAP_RELEASE)] and log[-1][0] - log[-2][0] >= 900
    payloads = [json.loads(m.data["payload"]) for m in mqtt if "heater_cap" in json.loads(m.data["payload"])]
    assert payloads and payloads[-1]["heater_fallback"] == 6.5
    assert float(hass.states.get(CAP).state) == 6.5 and c.data.heater["planned_cap"] == 6.5
    assert await hw.async_write(3.0, Reason.HEATER_CAP_PEAK)
    await c.async_set_mode(Mode.SHADOW)  # leaving live releases the heater to nominal (it held our value)
    assert float(hass.states.get(CAP).state) == 6.5 and cap_calls[-1].data["value"] == 6.5
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_heater_step(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from .flow_helpers import configure, set_inputs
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
        assert result["step_id"] == "heater"
        bad = await configure(hass, result["flow_id"], {CONF_HEATER_CAP_ENTITY: CAP, CONF_HEATER_NOMINAL_KW: 9.0},
                              "options")  # fmt: skip
        assert bad["errors"] == {CONF_HEATER_NOMINAL_KW: "heater_nominal_range"}
        result = await configure(hass, bad["flow_id"], {CONF_HEATER_CAP_ENTITY: CAP, "heater_dm_per_step": 50},
                                 "options")  # fmt: skip
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert e.options[CONF_HEATER_CAP_ENTITY] == CAP and e.options["heater_dm_per_step"] == 50
        assert e.options["heater_min_interval_min"] == 15 and e.options["heater_max_writes_day"] == 12
        await hass.config_entries.async_unload(e.entry_id)

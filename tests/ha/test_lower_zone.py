"""v0.4 lower zone at runtime: shadow by default, live writes (input_number + climate) only with the planner
live, holds and release, the report, store compatibility, the options steps and the conditional entities."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_LOWER_ENTITIES,
    CONF_LOWER_SETPOINT_ENTITIES,
    DOMAIN,
    SETTING_COMFORT_TARGET,
    SETTING_LOWER_TARGET,
)
from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.heatpump_planner.inputs import input_hints
from custom_components.heatpump_planner.storage import PlannerStore

from .runtime_helpers import OUTPUT, OUTPUT_ATTRS, advance, prepare, runtime_env, setup_entry  # noqa: F401

LOWER, INUM, CLIMATE = "sensor.downstairs", "input_number.floor_sp", "climate.floor"
LOWER_OPTS = {CONF_LOWER_ENTITIES: [LOWER], CONF_LOWER_SETPOINT_ENTITIES: [INUM, CLIMATE]}
LOWER_KEYS = {("number", "lower_comfort_target"), ("select", "lower_control"), ("sensor", "lower_setpoint"),
              ("sensor", "lower_temperature")}  # fmt: skip


def _lower_states(hass: HomeAssistant, sp: float = 19.0, t: float = 20.6) -> None:
    hass.states.async_set(LOWER, str(t), {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(INUM, str(sp), {"min": 15, "max": 25, "step": 0.5})
    hass.states.async_set(CLIMATE, "heat", {"temperature": sp, "current_temperature": t})


@pytest.fixture
def lower_calls(hass: HomeAssistant) -> dict[str, list]:
    """The setpoint entities echo our writes with our context."""
    calls: dict[str, list] = {"input_number": [], "climate": []}

    @callback
    def set_value(call: ServiceCall) -> None:
        calls["input_number"].append(call)
        hass.states.async_set(
            INUM, str(call.data["value"]), {"min": 15, "max": 25, "step": 0.5}, context=call.context
        )

    @callback
    def set_temperature(call: ServiceCall) -> None:
        calls["climate"].append(call)
        hass.states.async_set(
            CLIMATE, "heat", {"temperature": call.data["temperature"]}, context=call.context
        )

    hass.services.async_register("input_number", "set_value", set_value)
    hass.services.async_register("climate", "set_temperature", set_temperature)
    return calls


@pytest.fixture
def offset_calls(hass: HomeAssistant) -> list:
    @callback
    def set_value(call: ServiceCall) -> None:
        hass.states.async_set(OUTPUT, str(call.data["value"]), OUTPUT_ATTRS, context=call.context)

    hass.services.async_register("number", "set_value", set_value)
    return []


async def _start(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, opts: dict | None = None
):
    await prepare(hass, freezer, aioclient_mock)
    _lower_states(hass)
    entry = await setup_entry(hass, LOWER_OPTS if opts is None else opts)
    await advance(hass, freezer, 61)
    return entry


@pytest.mark.usefixtures("runtime_env", "offset_calls")
async def test_shadow_by_default_even_with_the_planner_live(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, lower_calls: dict[str, list]
) -> None:
    entry = await _start(hass, freezer, aioclient_mock)
    c = entry.runtime_data.coordinator
    assert c.lower_mode == Mode.SHADOW
    await c.async_set_mode(Mode.LIVE)
    for _ in range(4):
        await advance(hass, freezer, 900)
    assert not lower_calls["input_number"] and not lower_calls["climate"]
    lo = c.data.lower
    assert lo["effective_mode"] == "shadow" and lo["mode"] == "shadow"
    # not identified yet: planned as an adjacent zone, the target held, the shadow write reported
    assert lo["reason"] == str(Reason.LOW_ADJACENT) and not lo["joint"] and not lo["identified"]
    assert lo["setpoint"] == 20.0 and lo["would_write"] == 20.0 and lo["guard_reason"] == str(Reason.SHADOW)
    assert lo["t_low"] == pytest.approx(20.6) and lo["explanation"]
    assert c.data.health["lower"] == "ok"
    # v0.4.7: honest about the fit in use (none yet: the prior) and the loop states as an optional input
    assert lo["fit"] == "prior" and lo["fitted_at"] is None and lo["kappa"] is None
    assert lo["fit_reasons"] == ["lower_few_rows"]  # the start-up fit: too little data yet
    assert c.data.health["loops"] == "not_configured"  # no loop states configured
    assert {"input": "loops", "step": "lower_zone"} in input_hints(c.data.health)
    assert c._lower_inp is not None and c._lower_inp.t_low == pytest.approx(20.6)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["lower"]["mode"] == "shadow" and diag["lower"]["report"]["setpoint"] == 20.0


@pytest.mark.usefixtures("runtime_env", "offset_calls")
async def test_loop_states_floor_sensors_and_sensor_offsets(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """Loop states (on/off, PI %) aggregate with the always-open share; floor sensors give the slab;
    per-sensor offsets and weights combine the room sensors."""
    hass.states.async_set("binary_sensor.loop1", "on")
    hass.states.async_set("sensor.loop2_pi", "50", {"unit_of_measurement": "%"})
    hass.states.async_set("switch.loop3", "off")
    hass.states.async_set("sensor.floor1", "24.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.downstairs2", "21.0", {"unit_of_measurement": "°C"})
    opts = {
        **LOWER_OPTS, CONF_LOWER_ENTITIES: [LOWER, "sensor.downstairs2"],
        "loop_entities": ["binary_sensor.loop1", "sensor.loop2_pi", "switch.loop3"],
        "floor_entities": ["sensor.floor1"], "lower_open_share_pct": 25.0,
        "lower_adjust": {LOWER: {"offset": 0.4, "weight": 1.0}, "sensor.downstairs2": {"offset": 0.0, "weight": 3.0}},
    }  # fmt: skip
    entry = await _start(hass, freezer, aioclient_mock, opts=opts)
    lo = entry.runtime_data.coordinator.data.lower
    assert lo["g"] == pytest.approx(0.25 + 0.75 * 0.5)  # (1 + 0.5 + 0) / 3 of the thermostat loops
    assert entry.runtime_data.coordinator.data.health["loops"] == "ok"  # v0.4.7
    assert lo["t_slab"] == pytest.approx(24.0)
    assert lo["t_low"] == pytest.approx((21.0 * 1 + 21.0 * 3) / 4)  # 20.6 + 0.4 and 21.0


@pytest.mark.usefixtures("runtime_env", "offset_calls")
async def test_live_writes_then_holds_and_releases(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, lower_calls: dict[str, list]
) -> None:
    entry = await _start(hass, freezer, aioclient_mock)
    c = entry.runtime_data.coordinator
    await c.async_set_lower_mode(Mode.LIVE)
    for _ in range(2):
        await advance(hass, freezer, 900)
    assert not lower_calls["input_number"]  # the planner itself is still in shadow
    assert c.data.lower["effective_mode"] == "shadow"
    await c.async_set_mode(Mode.LIVE)
    for _ in range(3):
        await advance(hass, freezer, 900)
    assert [x.data["value"] for x in lower_calls["input_number"]] == [20.0]
    assert [x.data["temperature"] for x in lower_calls["climate"]] == [20.0]
    lw = entry.runtime_data.lower_writer
    assert lw.last_write is not None and lw.last_write[1] == 20.0
    # someone turns the thermostat up: held, nothing written over it
    hass.states.async_set(CLIMATE, "heat", {"temperature": 22.0})
    await hass.async_block_till_done()
    assert lw.hold_until is not None
    await advance(hass, freezer, 900)
    assert len(lower_calls["climate"]) == 1 and c.data.lower["guard_reason"] == str(Reason.EXTERNAL_HOLD)
    # leaving live: the input_number still holds our value and is released (to the fallback, the lower target);
    # the thermostat someone turned up is left alone
    await c.async_set_lower_mode(Mode.SHADOW)
    assert len(lower_calls["input_number"]) == 2 and lower_calls["input_number"][-1].data["value"] == 20.0
    assert len(lower_calls["climate"]) == 1
    lw.resume()
    await c.async_set_lower_mode(Mode.LIVE)
    await c.async_set_mode(Mode.SHADOW)  # the planner leaves live: release again (still ours)
    assert len(lower_calls["input_number"]) == 3 and len(lower_calls["climate"]) == 1
    assert lw.mode == Mode.SHADOW
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.usefixtures("runtime_env", "offset_calls")
async def test_no_lower_zone_is_v03(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    calls = async_mock_service(hass, "climate", "set_temperature")
    entry = await _start(hass, freezer, aioclient_mock, opts={})
    c = entry.runtime_data.coordinator
    for _ in range(2):
        await advance(hass, freezer, 900)
    assert c.data.lower == {} and "lower" not in c.data.health and c._lower_inp is None
    assert entry.runtime_data.lower_writer is None and not calls
    assert c.data.plan is not None and c.data.plan.lower is None
    assert c.store_data()["lower"]["writer"] == {"orphans": {}}


@pytest.mark.usefixtures("runtime_env")
async def test_v03_store_loads(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker,
                               hass_storage: dict[str, Any]) -> None:  # fmt: skip
    """A v0.3 store (no lower section, no lower target) loads: shadow, lower target = the comfort target."""
    await prepare(hass, freezer, aioclient_mock)
    _lower_states(hass)
    hass_storage[f"{DOMAIN}.planner1"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.planner1",
        "data": {"mode": "live", "settings": {SETTING_COMFORT_TARGET: 21.0}},
    }  # fmt: skip
    entry = await setup_entry(hass, LOWER_OPTS)
    c = entry.runtime_data.coordinator
    assert c.mode == Mode.LIVE and c.lower_mode == Mode.SHADOW
    assert c.settings[SETTING_LOWER_TARGET] == 21.0
    await c.async_save_now()
    data = await PlannerStore(hass, entry.entry_id).async_load()
    assert data["lower"]["mode"] == "shadow" and data["settings"][SETTING_LOWER_TARGET] == 21.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_lower_entities_only_with_a_lower_zone(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    _lower_states(hass)
    plain = await setup_entry(hass, {}, entry_id="plain")
    keys = {
        (e.domain, e.unique_id.removeprefix("plain_"))
        for e in er.async_entries_for_config_entry(er.async_get(hass), "plain")
    }
    assert not keys & LOWER_KEYS
    assert await hass.config_entries.async_unload(plain.entry_id)
    await hass.config_entries.async_remove(plain.entry_id)
    entry = await setup_entry(hass, LOWER_OPTS, entry_id="two")
    keys = {
        (e.domain, e.unique_id.removeprefix("two_"))
        for e in er.async_entries_for_config_entry(er.async_get(hass), "two")
    }
    assert LOWER_KEYS <= keys
    reg = er.async_get(hass)
    select = reg.async_get_entity_id("select", DOMAIN, "two_lower_control")
    assert hass.states.get(select).state == "shadow"
    await hass.services.async_call(
        "select", "select_option", {"entity_id": select, "option": "off"}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.coordinator.lower_mode == Mode.OFF
    number = reg.async_get_entity_id("number", DOMAIN, "two_lower_comfort_target")
    await hass.services.async_call("number", "set_value", {"entity_id": number, "value": 20.5}, blocking=True)
    assert entry.runtime_data.coordinator.settings[SETTING_LOWER_TARGET] == 20.5
    await advance(hass, freezer, 61)
    sensor = reg.async_get_entity_id("sensor", DOMAIN, "two_lower_temperature")
    assert float(hass.states.get(sensor).state) == pytest.approx(20.6)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_lower_zone_steps(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    from unittest.mock import patch

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from .flow_helpers import configure, set_inputs
    from .test_options_flow import OPTIONS

    set_inputs(hass)
    _lower_states(hass)
    with (
        patch("custom_components.heatpump_planner.async_setup_entry", return_value=True),
        patch("custom_components.heatpump_planner.async_unload_entry", return_value=True),
    ):
        e = MockConfigEntry(domain=DOMAIN, unique_id=OUTPUT, data={"output_entity": OUTPUT}, options=OPTIONS)
        e.add_to_hass(hass)
        assert await hass.config_entries.async_setup(e.entry_id)
        result = await hass.config_entries.options.async_init(e.entry_id)
        result = await configure(hass, result["flow_id"], {"next_step_id": "lower_zone"}, "options")
        assert result["step_id"] == "lower_zone"
        bad = await configure(hass, result["flow_id"], {CONF_LOWER_SETPOINT_ENTITIES: [INUM], "output_limits": {}},
                              "options")  # fmt: skip
        assert bad["errors"] == {CONF_LOWER_ENTITIES: "lower_sensor_required"}
        bad = await configure(hass, bad["flow_id"], {CONF_LOWER_ENTITIES: [LOWER], "output_limits": {
            "lower_sp_min": 21.0, "lower_sp_max": 21.0}}, "options")  # fmt: skip
        assert bad["errors"] == {"base": "lower_sp_range"}
        result = await configure(hass, bad["flow_id"], {CONF_LOWER_ENTITIES: [LOWER], CONF_LOWER_SETPOINT_ENTITIES:
                                                        [INUM, CLIMATE], "lower_open_share_pct": 12.5,
                                                        "output_limits": {}}, "options")  # fmt: skip
        assert result["step_id"] == "lower_sensors"
        assert LOWER in result["description_placeholders"]["sensors"]
        result = await configure(
            hass, result["flow_id"], {"sensor_1_offset": 0.3, "sensor_1_weight": 1.0}, "options"
        )
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert e.options[CONF_LOWER_ENTITIES] == [LOWER]
        assert e.options[CONF_LOWER_SETPOINT_ENTITIES] == [INUM, CLIMATE]
        assert e.options["lower_adjust"][LOWER]["offset"] == 0.3
        assert e.options["lower_sp_min"] == 18.0 and e.options["lower_min_interval_min"] == 60
        assert "indoor_adjust" not in e.options
        await hass.config_entries.async_unload(e.entry_id)


def test_new_options_have_defaults() -> None:
    """Every v0.4 option that is not an entity list has a default; the setpoint fallback defaults to the target."""
    from custom_components.heatpump_planner import const

    keys = {
        v
        for k, v in vars(const).items()
        if k.startswith("CONF_LOWER_") or k in ("CONF_LOOP_ENTITIES", "CONF_FLOOR_ENTITIES")
    }
    lists = {const.CONF_LOWER_ENTITIES, const.CONF_LOWER_SETPOINT_ENTITIES, const.CONF_LOOP_ENTITIES,
             const.CONF_FLOOR_ENTITIES}  # fmt: skip
    assert keys - lists <= set(const.OPTION_DEFAULTS)
    assert const.OPTION_DEFAULTS[const.CONF_LOWER_FALLBACK_SP] is None
    d = const.OPTION_DEFAULTS
    assert (d["lower_sp_min"], d["lower_sp_max"], d["lower_sp_step"]) == (18.0, 23.0, 0.5)
    assert (d["lower_min_interval_min"], d["lower_max_writes_day"]) == (60, 12)
    assert (d["lower_band_below"], d["lower_band_above"]) == (0.8, 0.8)


@pytest.mark.usefixtures("runtime_env", "offset_calls")
async def test_removed_setpoint_output_is_released(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, lower_calls: dict[str, list],
    hass_storage: dict[str, Any],
) -> None:  # fmt: skip
    """The planner wrote a setpoint while live; the output is then removed from the options: on the next
    setup the entity is set back to the fallback once, if it still holds that value."""
    await prepare(hass, freezer, aioclient_mock)
    _lower_states(hass, sp=18.5)
    hass_storage[f"{DOMAIN}.planner1"] = {
        "version": 1, "minor_version": 1, "key": f"{DOMAIN}.planner1",
        "data": {"mode": "live", "settings": {SETTING_COMFORT_TARGET: 20.0},
                 "lower": {"mode": "live", "writer": {"values": {INUM: 18.5, CLIMATE: 21.0}}}},
    }  # fmt: skip
    entry = await setup_entry(hass, {CONF_LOWER_ENTITIES: [LOWER]})  # no setpoint outputs any more
    await advance(hass, freezer, 61)
    assert [c.data["value"] for c in lower_calls["input_number"]] == [20.0]
    assert not lower_calls["climate"]  # it shows 18.5, not our 21.0: left alone
    assert entry.runtime_data.coordinator.store_data()["lower"]["writer"]["orphans"] == {}
    await advance(hass, freezer, 900)
    assert len(lower_calls["input_number"]) == 1  # once
    assert await hass.config_entries.async_unload(entry.entry_id)

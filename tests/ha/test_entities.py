"""Entities: every key and translation, unrecorded attributes, runtime settings that persist
and replan without a reload, and the conditional tariff / hot-water entities."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_DAY_RATE,
    CONF_HW_OUTPUT_ENTITY,
    CONF_METER_ENTITY,
    CONF_NIGHT_RATE,
    CONF_TARIFF_ENABLED,
    DOMAIN,
)
from custom_components.heatpump_planner.core.types import Reason

from .runtime_helpers import advance, prepare, setup_entry

TRANSLATIONS = Path(__file__).parents[2] / "custom_components" / DOMAIN / "translations"
BASE_KEYS = {
    "sensor": {"status", "requested_offset", "reason", "indoor_estimate", "effective_target", "price_now",
               "expected_savings_24h", "savings_today", "savings_month", "model_confidence", "last_write",
               "heartbeat"},
    "binary_sensor": {"quiet_night_active", "external_override", "input_problem", "prices_tomorrow"},
    "select": {"mode"},
    "number": {"comfort_target", "comfort_min", "flexibility", "max_authority", "quiet_setback", "quiet_floor"},
    "switch": {"quiet_night", "night_quiet", "quiet_no_boost"},
    "time": {"quiet_start", "quiet_end_weekday", "quiet_end_weekend"},
    "button": {"replan", "refit_model", "resume"},
}  # fmt: skip
# v0.4.7: the settings are configuration entities, the planner's own state diagnostics (ids unchanged)
DIAGNOSTIC = {
    "sensor": {"status", "model_confidence", "last_write", "heartbeat", "heater_cap_reason"},
    "binary_sensor": {"external_override", "input_problem", "prices_tomorrow"},
    "button": {"refit_model"},
}
EXTRA = {
    CONF_TARIFF_ENABLED: True, CONF_METER_ENTITY: "sensor.meter", CONF_DAY_RATE: 50.0, CONF_NIGHT_RATE: 20.0,
    CONF_HW_OUTPUT_ENTITY: "switch.hw_boost",
}  # fmt: skip


def _keys(hass: HomeAssistant, entry_id: str) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for e in er.async_entries_for_config_entry(er.async_get(hass), entry_id):
        out.setdefault(e.domain, set()).add(e.unique_id.removeprefix(f"{entry_id}_"))
    return out


def _eid(hass: HomeAssistant, entry: Any, domain: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{key}") or ""


def _state(hass: HomeAssistant, entry: Any, domain: str, key: str) -> Any:
    return hass.states.get(_eid(hass, entry, domain, key))


@pytest.fixture
async def started(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker) -> Any:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set("sensor.meter", "1.2", {"unit_of_measurement": "kW"})
    hass.states.async_set("switch.hw_boost", "off")
    entry = await setup_entry(hass, EXTRA)
    await advance(hass, freezer, 61)  # first tick
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


async def test_every_key_with_translation(hass: HomeAssistant, started: Any) -> None:
    en = json.loads((TRANSLATIONS / "en.json").read_text())["entity"]
    expected = {k: set(v) for k, v in BASE_KEYS.items()}
    expected["sensor"] |= {"month_peak_day", "month_peak_night", "next_hot_water_boost"}
    expected["switch"] |= {"tariff_active"}  # v0.4.8: no hot-water boosting switch
    expected["select"] |= {"hw_control"}  # v0.4.8
    assert _keys(hass, started.entry_id) == expected
    for e in er.async_entries_for_config_entry(er.async_get(hass), started.entry_id):
        key = e.unique_id.removeprefix(f"{started.entry_id}_")
        assert e.translation_key == key and e.has_entity_name
        assert en[e.domain][key]["name"]
        assert hass.states.get(e.entity_id) is not None
    # names come from the translations: device "Planner" + entity name
    for eid in (
        "sensor.planner_status",
        "sensor.planner_requested_offset",
        "number.planner_comfort_target",
        "switch.planner_night_settings",
        "switch.planner_quiet_night",
        "time.planner_night_starts",
        "button.planner_plan_now",
        "binary_sensor.planner_external_override",
        "select.planner_mode",
        "sensor.planner_month_peak_day",
    ):
        assert hass.states.get(eid) is not None, eid  # fmt: skip


async def test_entity_categories(hass: HomeAssistant, started: Any) -> None:
    """The device page groups the settings under Configuration and the planner's state under Diagnostic."""
    seen = set()
    for e in er.async_entries_for_config_entry(er.async_get(hass), started.entry_id):
        key = e.unique_id.removeprefix(f"{started.entry_id}_")
        if e.domain in ("number", "switch", "select", "time"):
            assert e.entity_category == EntityCategory.CONFIG, e.entity_id
        elif key in DIAGNOSTIC.get(e.domain, set()):
            assert e.entity_category == EntityCategory.DIAGNOSTIC, e.entity_id
            seen.add(key)
        else:
            assert e.entity_category is None, e.entity_id  # what the planner does: the primary entities
    assert seen == set().union(*DIAGNOSTIC.values()) - {"heater_cap_reason"}  # no heater output here


async def test_category_change_keeps_entity_ids(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """An entity registered before v0.4.7 (no category, renamed by the user) keeps its entity id and unique id
    and gains its category at the next start."""
    await prepare(hass, freezer, aioclient_mock)
    reg = er.async_get(hass)
    old = {
        ("number", "comfort_target"): "number.my_comfort_target",
        ("switch", "quiet_night"): "switch.my_night_settings",
        ("sensor", "status"): "sensor.planner_status",
    }
    for (domain, key), entity_id in old.items():
        reg.async_get_or_create(
            domain, DOMAIN, f"planner1_{key}", suggested_object_id=entity_id.split(".")[1]
        )
        assert reg.async_get(entity_id) is not None and reg.async_get(entity_id).entity_category is None
    entry = await setup_entry(hass)
    try:
        for (domain, key), entity_id in old.items():
            e = reg.async_get(entity_id)
            assert e is not None and e.unique_id == f"planner1_{key}", entity_id
            assert e.entity_category == (
                EntityCategory.DIAGNOSTIC if domain == "sensor" else EntityCategory.CONFIG
            )
    finally:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_states_and_attributes(hass: HomeAssistant, started: Any) -> None:
    status = _state(hass, started, "sensor", "status")
    assert status.state == "shadow_mpc"
    assert {"tier", "trust", "authority", "guard_reason", "would_write", "health", "last_records",
            "warnings"} <= set(status.attributes)  # fmt: skip
    assert status.attributes["options"][0] == "off"
    # v0.4.7: the optional fit inputs in the health, and a hint with the options step for each one not set
    health = status.attributes["health"]
    assert health["supply_measured"] == "not_configured" and health["freq"] == "not_configured"
    assert {"input": "supply_measured", "step": "heat_pump"} in status.attributes["hints"]
    assert {"input": "freq", "step": "heat_pump"} in status.attributes["hints"]
    assert "loops" not in health  # no lower zone configured
    offset = _state(hass, started, "sensor", "requested_offset")
    assert offset.state not in ("unknown", "unavailable")
    assert offset.attributes["plan"] and {"start", "offset", "reason"} <= set(offset.attributes["plan"][0])
    assert offset.attributes["attribution"] == "Weather data by Open-Meteo.com"
    assert 0 <= offset.attributes["writes_avoided_24h"] <= offset.attributes["wobbles_24h"]  # v0.4.5
    assert "settle" in offset.attributes
    reason = _state(hass, started, "sensor", "reason")
    assert reason.state in [str(r) for r in Reason] and "explanation" in reason.attributes
    price = _state(hass, started, "sensor", "price_now")
    assert price.attributes["unit_of_measurement"] == f"{hass.config.currency}/kWh"
    assert (
        float(price.state) > 0
        and len(price.attributes["prices"]) > 4
        and "attribution" not in price.attributes
    )
    savings = _state(hass, started, "sensor", "savings_today")
    assert savings.attributes["unit_of_measurement"] == hass.config.currency
    assert savings.attributes["state_class"] == "total" and savings.attributes["estimate"] is True
    assert "state_class" not in _state(hass, started, "sensor", "expected_savings_24h").attributes
    assert float(_state(hass, started, "sensor", "indoor_estimate").state) == pytest.approx(20.0, abs=0.5)
    assert _state(hass, started, "sensor", "effective_target").attributes["floor"] is not None
    target = _state(hass, started, "sensor", "effective_target").attributes
    night = _state(hass, started, "binary_sensor", "quiet_night_active")  # v0.4.5: the night settings
    assert (
        night.state == ("on" if target["night"] else "off") and night.attributes["quiet"] == target["quiet"]
    )
    assert _state(hass, started, "binary_sensor", "input_problem").state == "off"
    # the price entity's list reaches past tomorrow, even though the 12 h planning horizon is shorter
    assert _state(hass, started, "binary_sensor", "prices_tomorrow").state == "on"
    assert _state(hass, started, "sensor", "heartbeat").state not in ("unknown", "unavailable")
    peak = _state(hass, started, "sensor", "month_peak_day")
    assert peak.attributes["rate"] == 50.0 and {"peaks", "planned_peak", "cap_used"} <= set(peak.attributes)
    hw = _state(hass, started, "sensor", "next_hot_water_boost")
    assert {"blocks", "last_boost", "skipped_reason"} <= set(hw.attributes)
    model = _state(hass, started, "sensor", "model_confidence")
    assert model.attributes["source"] == "prior" and "curve" in model.attributes


async def test_unrecorded_attributes(hass: HomeAssistant, started: Any) -> None:
    def unrecorded(eid: str) -> frozenset[str]:
        return hass.states.get(eid).state_info["unrecorded_attributes"]

    assert {"health", "last_records"} <= unrecorded("sensor.planner_status")
    assert {"plan", "trajectory"} <= unrecorded("sensor.planner_requested_offset")
    assert "prices" in unrecorded("sensor.planner_price_now")
    assert "blocks" in unrecorded("sensor.planner_next_hot_water_boost")
    assert "events" in unrecorded("binary_sensor.planner_external_override")


async def test_runtime_settings_persist_and_replan(
    hass: HomeAssistant, started: Any, freezer: Any, hass_storage: dict[str, Any]
) -> None:
    rt = started.runtime_data
    coordinator = rt.coordinator
    with (
        patch.object(hass.config_entries, "async_reload") as reload,
        patch.object(coordinator, "request_replan", wraps=coordinator.request_replan) as replan,
    ):
        await hass.services.async_call("number", "set_value", {"entity_id": "number.planner_comfort_target",
                                                               "value": 21.0}, blocking=True)  # fmt: skip
        await hass.services.async_call("number", "set_value", {"entity_id": "number.planner_flexibility",
                                                               "value": 70}, blocking=True)  # fmt: skip
        await hass.services.async_call("switch", "turn_off", {"entity_id": _eid(hass, started, "switch", "quiet_no_boost")},
                                       blocking=True)  # fmt: skip
        await hass.services.async_call("time", "set_value", {"entity_id": "time.planner_night_starts",
                                                             "time": "22:30:00"}, blocking=True)  # fmt: skip
        assert [c.args[0] for c in replan.call_args_list] == [
            "setting:comfort_target",
            "setting:flexibility",
            "setting:quiet_no_boost",
            "setting:quiet_start",
        ]
        before = len(coordinator.records)
        await advance(hass, freezer, 125)  # debounced replan
        assert len(coordinator.records) == before + 1
        reload.assert_not_called()
    assert started.state is ConfigEntryState.LOADED and started.runtime_data is rt
    assert coordinator.settings["comfort_target"] == 21.0 and coordinator.settings["flexibility"] == 70
    assert hass.states.get("number.planner_comfort_target").state == "21.0"
    assert _state(hass, started, "switch", "quiet_no_boost").state == "off"
    assert hass.states.get("time.planner_night_starts").state == "22:30:00"
    await advance(hass, freezer, 31)  # delayed store save
    saved = hass_storage[f"{DOMAIN}.{started.entry_id}"]["data"]["settings"]
    assert saved["comfort_target"] == 21.0 and saved["quiet_start"] == "22:30:00"
    assert saved["quiet_no_boost"] is False and saved["flexibility"] == 70


async def test_buttons(hass: HomeAssistant, started: Any) -> None:
    rt = started.runtime_data
    before = len(rt.coordinator.records)
    await hass.services.async_call("button", "press", {"entity_id": "button.planner_plan_now"}, blocking=True)
    assert len(rt.coordinator.records) == before + 1
    with patch.object(rt.writer, "resume") as resume, patch.object(rt.learner, "request_fit") as fit:
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.planner_resume"}, blocking=True
        )
        await hass.services.async_call("button", "press", {"entity_id": "button.planner_refit_model"},
                                       blocking=True)  # fmt: skip
    resume.assert_called_once()
    fit.assert_called_once_with("button")


async def test_conditional_entities_absent(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    assert _keys(hass, entry.entry_id) == BASE_KEYS
    await hass.config_entries.async_unload(entry.entry_id)


async def test_quiet_time_fallback_note(hass: HomeAssistant, started: Any, caplog: Any) -> None:
    eid = _eid(hass, started, "time", "quiet_start")
    await hass.services.async_call("time", "set_value", {"entity_id": eid, "time": "15:00:00"}, blocking=True)
    assert "outside the allowed range" in caplog.text
    await started.runtime_data.coordinator.async_tick(trigger="replan")  # the note comes with the next state
    await hass.async_block_till_done()
    assert "quiet_start_fallback" in _state(hass, started, "sensor", "status").attributes["warnings"]

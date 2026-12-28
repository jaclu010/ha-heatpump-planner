"""Services: replan, model maintenance, regime breaks, override, hot water, get_plan."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.selector import ConfigEntrySelector
from homeassistant.util import dt as dt_util

from .const import CONF_HW_OUTPUT_ENTITY, DOMAIN
from .core import serialize
from .core.types import Mode
from .writer import now_ts

if TYPE_CHECKING:
    from .runtime import PlannerRuntime

ATTR_CONFIG_ENTRY_ID = "config_entry_id"
ATTR_SINCE = "since"
ATTR_AT = "at"
ATTR_NOTE = "note"
ATTR_OFFSET = "offset"
ATTR_DURATION = "duration"
ATTR_START = "start"

SERVICE_REPLAN = "replan"
SERVICE_REFIT_MODEL = "refit_model"
SERVICE_RESET_MODEL = "reset_model"
SERVICE_ADD_REGIME_BREAK = "add_regime_break"
SERVICE_REMOVE_REGIME_BREAK = "remove_regime_break"
SERVICE_SET_OVERRIDE = "set_override"
SERVICE_CLEAR_OVERRIDE = "clear_override"
SERVICE_BOOST_HOT_WATER = "boost_hot_water"
SERVICE_GET_PLAN = "get_plan"
SERVICE_CLEAR_MONTH_PEAK = "clear_month_peak"

OVERRIDE_MIN = timedelta(minutes=10)
OVERRIDE_MAX = timedelta(hours=24)
BREAK_MATCH_S = 600  # remove_regime_break: the nearest break within 10 min

_ENTRY = {vol.Optional(ATTR_CONFIG_ENTRY_ID): ConfigEntrySelector({"integration": DOMAIN})}
BASE_SCHEMA = vol.Schema(_ENTRY)
RESET_SCHEMA = vol.Schema({**_ENTRY, vol.Optional(ATTR_SINCE): cv.datetime})
ADD_BREAK_SCHEMA = vol.Schema(
    {**_ENTRY, vol.Required(ATTR_AT): cv.datetime, vol.Optional(ATTR_NOTE, default=""): cv.string}
)
REMOVE_BREAK_SCHEMA = vol.Schema({**_ENTRY, vol.Required(ATTR_AT): cv.datetime})
CLEAR_PEAK_SCHEMA = vol.Schema({**_ENTRY, vol.Optional(ATTR_START): cv.datetime})
OVERRIDE_SCHEMA = vol.Schema(
    {**_ENTRY, vol.Required(ATTR_OFFSET): vol.Coerce(int), vol.Required(ATTR_DURATION): cv.time_period}
)


def _error(key: str, **placeholders: str) -> ServiceValidationError:
    return ServiceValidationError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders or None
    )


def _runtime(hass: HomeAssistant, call: ServiceCall) -> PlannerRuntime:
    """The entry named by `config_entry_id`, or the only loaded one."""
    entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
    if entry_id is None:
        loaded = hass.config_entries.async_loaded_entries(DOMAIN)
        if len(loaded) != 1:
            raise _error("entry_not_found")
        return loaded[0].runtime_data
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        raise _error("entry_not_found")
    return entry.runtime_data


def _epoch(value: datetime) -> int:
    return int(dt_util.as_utc(value if value.tzinfo else value.replace(tzinfo=dt_util.get_default_time_zone()))
               .timestamp())  # fmt: skip


def plan_response(rt: PlannerRuntime) -> dict[str, Any]:
    """get_plan payload: plan blocks, trajectory, explanation, health, model and prices (JSON-safe)."""
    state = rt.coordinator.data
    result = state.plan if state is not None else None
    prices = state.prices if state is not None else None
    return {
        "plan": serialize.dump(list(result.blocks)) if result else [],
        "trajectory": [list(p) for p in result.trajectory] if result else [],
        "explanation": result.explanation if result else "",
        "health": {k: str(v) for k, v in state.health.items()} if state else {},
        "model": serialize.dump(rt.learner.model),
        "prices": {
            "start": prices.start,
            "total": [None if not math.isfinite(v) else v for v in prices.total],
            "estimated": list(prices.estimated),
            "currency": prices.currency,
            "known_until": prices.known_until,
        }
        if prices
        else None,
    }


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register every service."""

    async def replan(call: ServiceCall) -> None:
        await _runtime(hass, call).coordinator.async_tick(trigger="service")

    async def refit_model(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        await rt.learner.async_fit(reason="service")

    async def reset_model(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        since = call.data.get(ATTR_SINCE)
        await rt.learner.async_reset(_epoch(since) if since else None)

    async def add_regime_break(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        breaks = rt.learner.regime_breaks
        breaks.append((_epoch(call.data[ATTR_AT]), call.data[ATTR_NOTE], "user"))
        breaks.sort()
        rt.coordinator.async_schedule_save()

    async def remove_regime_break(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        at = _epoch(call.data[ATTR_AT])
        breaks = rt.learner.regime_breaks
        near = [b for b in breaks if abs(b[0] - at) <= BREAK_MATCH_S]
        if near:
            breaks.remove(min(near, key=lambda b: abs(b[0] - at)))
            rt.coordinator.async_schedule_save()

    async def set_override(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        offset, duration = call.data[ATTR_OFFSET], call.data[ATTR_DURATION]
        if not OVERRIDE_MIN <= duration <= OVERRIDE_MAX:
            raise _error("duration_out_of_range")
        snap = rt.inputs.read(now_ts())
        if not snap.output_min <= offset <= snap.output_max:
            raise _error("offset_out_of_range", min=f"{snap.output_min:g}", max=f"{snap.output_max:g}")
        rt.coordinator.set_override(offset, now_ts() + int(duration.total_seconds()))
        await rt.coordinator.async_tick(trigger="override")

    async def clear_override(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        rt.coordinator.clear_override()
        await rt.coordinator.async_tick(trigger="override")

    async def boost_hot_water(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        if rt.coordinator.mode != Mode.LIVE:
            raise _error("not_live")
        if not rt.options.get(CONF_HW_OUTPUT_ENTITY):  # v0.4.8: an explicit command, but within the select
            raise _error("hw_no_output")
        if rt.coordinator.hw_mode == Mode.OFF:
            raise _error("hw_control_off")
        if await rt.hw.async_boost_now():
            rt.coordinator.request_replan("hw_started")

    async def clear_month_peak(call: ServiceCall) -> None:
        rt = _runtime(hass, call)
        if rt.tariff.spec is None:
            raise _error("tariff_off")
        start = call.data.get(ATTR_START)
        if not rt.tariff.clear_peaks(_epoch(start) if start else None):
            raise _error("peak_not_found")
        rt.coordinator.async_schedule_save()
        rt.coordinator.request_replan("peak")

    async def get_plan(call: ServiceCall) -> ServiceResponse:
        return plan_response(_runtime(hass, call))

    for name, handler, schema in (
        (SERVICE_REPLAN, replan, BASE_SCHEMA),
        (SERVICE_REFIT_MODEL, refit_model, BASE_SCHEMA),
        (SERVICE_RESET_MODEL, reset_model, RESET_SCHEMA),
        (SERVICE_ADD_REGIME_BREAK, add_regime_break, ADD_BREAK_SCHEMA),
        (SERVICE_REMOVE_REGIME_BREAK, remove_regime_break, REMOVE_BREAK_SCHEMA),
        (SERVICE_SET_OVERRIDE, set_override, OVERRIDE_SCHEMA),
        (SERVICE_CLEAR_OVERRIDE, clear_override, BASE_SCHEMA),
        (SERVICE_BOOST_HOT_WATER, boost_hot_water, BASE_SCHEMA),
        (SERVICE_CLEAR_MONTH_PEAK, clear_month_peak, CLEAR_PEAK_SCHEMA),
    ):
        hass.services.async_register(DOMAIN, name, handler, schema=schema)
    hass.services.async_register(
        DOMAIN, SERVICE_GET_PLAN, get_plan, schema=BASE_SCHEMA, supports_response=SupportsResponse.ONLY
    )

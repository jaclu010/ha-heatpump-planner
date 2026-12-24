"""Schema builders and validators for the config and options flows: one pair per step.

Field keys are the option keys of `const.py`. Collapsed sections arrive as nested dicts; `normalize` flattens
them. Validators return error keys (`config.error.*` / `options.error.*`) and never raise.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from typing import Any

import aiohttp
import probatio as vol
from homeassistant.const import STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import section
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    AttributeSelector,
    AttributeSelectorConfig,
    BooleanSelector,
    ConfigEntrySelector,
    ConfigEntrySelectorConfig,
    DateTimeSelector,
    EntityFilterSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TimeSelector,
)
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_BAND_ABOVE,
    CONF_BAND_BELOW,
    CONF_BASE_QUANTILE,
    CONF_COMFORT_MIN,
    CONF_COMPRESSOR_FREQ_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DAILY_WRITE_BUDGET,
    CONF_DAY_MONTHS,
    CONF_DAY_RATE,
    CONF_DAY_RATE_ENTITY,
    CONF_DAY_TARGET,
    CONF_DAY_TOP_N,
    CONF_DAY_WEEKDAYS,
    CONF_DEFROST_ENTITY,
    CONF_DEFROST_STATES,
    CONF_DESIGN_HEAT_KW,
    CONF_DM_ENTITY,
    CONF_DM_GUARD_MARGIN,
    CONF_DOWN_PER_WRITE,
    CONF_EARLY_START_EARLIEST,
    CONF_EARLY_START_ENTITY,
    CONF_ENERGY_TAX,
    CONF_EXTERNAL_HOLD_MIN,
    CONF_FALLBACK_ATTRIBUTE,
    CONF_FALLBACK_END_KEY,
    CONF_FALLBACK_ENTITY,
    CONF_FALLBACK_KIND,
    CONF_FALLBACK_NORDPOOL_AREA,
    CONF_FALLBACK_NORDPOOL_ENTRY,
    CONF_FALLBACK_OFFSET,
    CONF_FALLBACK_SOURCE,
    CONF_FALLBACK_START_KEY,
    CONF_FALLBACK_UNIT,
    CONF_FALLBACK_VALUE_KEY,
    CONF_FINE_BLOCK_MIN,
    CONF_FINE_ZONE_H,
    CONF_FIT_HOUR,
    CONF_FLOOR_ENTITIES,
    CONF_GRID_DAY_END,
    CONF_GRID_DAY_START,
    CONF_GRID_FEE_DAY,
    CONF_GRID_FEE_ENTITY,
    CONF_GRID_FEE_ENTITY_INCLUDES_TAX,
    CONF_GRID_FEE_NIGHT,
    CONF_GRID_WINTER_FACTOR,
    CONF_GRID_WINTER_MONTHS,
    CONF_HEATER_ALLOWANCE_MIN_KW,
    CONF_HEATER_CAP_ENTITY,
    CONF_HEATER_DAY_FIXED_KW,
    CONF_HEATER_DM_PER_STEP,
    CONF_HEATER_MAX_WRITES_DAY,
    CONF_HEATER_MIN_INTERVAL_MIN,
    CONF_HEATER_NIGHT_UNCAPPED,
    CONF_HEATER_NOMINAL_KW,
    CONF_HEATER_STEP_KW,
    CONF_HORIZON_H,
    CONF_HP_POWER_FOR_BASE,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_ACTIVE_STATES,
    CONF_HW_AVOID_TARIFF_DAY,
    CONF_HW_BIG_DRAW_C,
    CONF_HW_BOOST_OPTION,
    CONF_HW_DURATION_MIN,
    CONF_HW_ENABLED,
    CONF_HW_KWH,
    CONF_HW_LUX_STOP_C,
    CONF_HW_MAX_PER_DAY,
    CONF_HW_MIN_GAP_H,
    CONF_HW_MIN_SPREAD_PCT,
    CONF_HW_NORMAL_OPTION,
    CONF_HW_NORMAL_START_C,
    CONF_HW_NORMAL_STOP_C,
    CONF_HW_OUTPUT_ENTITY,
    CONF_HW_RESPECT_QUIET,
    CONF_HW_START_BELOW_C,
    CONF_HW_TANK_L,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_STALE_H,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_INTERVAL_MIN,
    CONF_LARGE_LOAD_ENTITY,
    CONF_LAT_OVERRIDE,
    CONF_LEASE_ENABLED,
    CONF_LEASE_ENTITY,
    CONF_LEASE_KIND,
    CONF_LEASE_TOPIC,
    CONF_LON_OVERRIDE,
    CONF_LOOP_ENTITIES,
    CONF_LOWER_BAND_ABOVE,
    CONF_LOWER_BAND_BELOW,
    CONF_LOWER_ENTITIES,
    CONF_LOWER_FALLBACK_SP,
    CONF_LOWER_MAX_WRITES_DAY,
    CONF_LOWER_MIN_INTERVAL_MIN,
    CONF_LOWER_OPEN_SHARE_PCT,
    CONF_LOWER_SETPOINT_ENTITIES,
    CONF_LOWER_SP_MAX,
    CONF_LOWER_SP_MIN,
    CONF_LOWER_SP_STEP,
    CONF_MARKUP_FIXED,
    CONF_MARKUP_PCT,
    CONF_MAX_FREQ_ENTITY,
    CONF_MAX_SUPPLY_C,
    CONF_METER_ENTITY,
    CONF_METER_MAX_KW,
    CONF_MIN_WRITE_INTERVAL_MIN,
    CONF_MORNING_RAMP_H,
    CONF_NAME,
    CONF_NIGHT_ENABLED,
    CONF_NIGHT_MONTHS,
    CONF_NIGHT_RATE,
    CONF_NIGHT_RATE_ENTITY,
    CONF_NIGHT_TOP_N,
    CONF_NIGHT_WEEKDAYS,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_NORDPOOL_ENTRY,
    CONF_OFFSET_GAIN_HINT,
    CONF_OFFSET_MAX,
    CONF_OFFSET_MIN,
    CONF_OM_API_KEY,
    CONF_OM_MODEL,
    CONF_OTHER_ADDERS,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_END_KEY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_KIND,
    CONF_PRICE_START_KEY,
    CONF_PRICE_UNIT,
    CONF_PRICE_VALUE_KEY,
    CONF_PRIOR_TAU_H,
    CONF_PUMP_TYPE,
    CONF_QUIET_ENABLED,
    CONF_QUIET_END_WEEKDAY,
    CONF_QUIET_END_WEEKEND,
    CONF_QUIET_FLOOR,
    CONF_QUIET_SETBACK,
    CONF_QUIET_START,
    CONF_RADIATION_SOURCE,
    CONF_RELEASE_ON_LEAVE_LIVE,
    CONF_RESTORE_ON_STOP,
    CONF_ROBUST_CHECK,
    CONF_SUMMER_IDLE_TEMP,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_SUPPLY_MEASURED_ENTITY,
    CONF_SWITCH_COST_KWH,
    CONF_SWITCH_COST_PER_STEP_KWH,
    CONF_TARIFF_ENABLED,
    CONF_TARIFF_PRESET,
    CONF_TARIFF_SUMMER_MONTHS,
    CONF_TRAINING_SINCE,
    CONF_UP_PER_WRITE,
    CONF_USER_HOLD_MIN,
    CONF_VAT_ON_NEGATIVE_SPOT,
    CONF_VAT_PCT,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MAX,
    CONF_VENTILATION_OK_MIN,
    CONF_VENTILATION_OK_STATES,
    CONF_WEATHER_ENTITY,
    CONF_WORKDAY_ENTITY,
    CURRENCY_BY_COUNTRY,
    DOMAIN,
    FALLBACK_SOURCES,
    FINE_BLOCK_CHOICES_MIN,
    LEASE_KINDS,
    LEASE_TOPIC_TEMPLATE,
    NORDPOOL_AREAS,
    NORDPOOL_CURRENCIES,
    OM_MODELS,
    OPTION_DEFAULTS,
    PRICE_KINDS,
    PRICE_UNITS,
    PUMP_TYPES,
    RADIATION_SOURCES,
    SE_PRICE_MODEL_DEFAULTS,
    STALE_OPTION_KEYS,
    SUPPLY_KINDS,
    TARIFF_INTERVALS_MIN,
    TARIFF_PRESETS,
    VAT_BY_COUNTRY,
)
from .core import defaults as d
from .core.nordpool_parse import dayahead_url
from .core.openmeteo_parse import forecast_url
from .core.price_parse import describe, detect, parse
from .core.timegrid import cet_date
from .providers.price_chain import has_spot_source
from .providers.registry import price_list_spec

CONF_SKIP_VALIDATION = "skip_validation"
CONF_ACKNOWLEDGED = "acknowledged"
HTTP_TIMEOUT_S = 8
PRICE_MIN_H = 4
INDOOR_MAX = 4
INDOOR_RECENT_S = 86400
WEATHER_MIN_ROWS = 12
FORECAST_HOURLY = 2  # WeatherEntityFeature.FORECAST_HOURLY
HW_SELECT_DOMAINS = ("select", "input_select")

# Selector values are strings; these options are stored as ints (lists of ints).
INT_CHOICE_KEYS = frozenset({CONF_INTERVAL_MIN, CONF_FINE_BLOCK_MIN, CONF_GRID_WINTER_MONTHS, CONF_DAY_WEEKDAYS,
                             CONF_DAY_MONTHS, CONF_NIGHT_WEEKDAYS, CONF_NIGHT_MONTHS,
                             CONF_TARIFF_SUMMER_MONTHS})  # fmt: skip
# Number selectors return floats; these options are integers.
INT_KEYS = frozenset({CONF_LOWER_MIN_INTERVAL_MIN, CONF_LOWER_MAX_WRITES_DAY, CONF_OFFSET_MIN, CONF_OFFSET_MAX, CONF_FALLBACK_OFFSET, CONF_MIN_WRITE_INTERVAL_MIN,
                      CONF_UP_PER_WRITE, CONF_DOWN_PER_WRITE, CONF_DAILY_WRITE_BUDGET, CONF_EXTERNAL_HOLD_MIN,
                      CONF_USER_HOLD_MIN, CONF_HW_DURATION_MIN, CONF_HW_MAX_PER_DAY, CONF_HW_MIN_SPREAD_PCT,
                      CONF_DAY_TOP_N, CONF_NIGHT_TOP_N, CONF_HORIZON_H})  # fmt: skip
_TRANSIENT = (CONF_SKIP_VALIDATION, CONF_ACKNOWLEDGED)

# price option keys per role: (entity, kind, attribute, start_key, end_key, value_key, unit, np_entry, np_area)
ROLE_KEYS = {
    "primary": (CONF_PRICE_ENTITY, CONF_PRICE_KIND, CONF_PRICE_ATTRIBUTE, CONF_PRICE_START_KEY, CONF_PRICE_END_KEY,
                CONF_PRICE_VALUE_KEY, CONF_PRICE_UNIT, CONF_NORDPOOL_ENTRY, CONF_NORDPOOL_AREA),
    "fallback": (CONF_FALLBACK_ENTITY, CONF_FALLBACK_KIND, CONF_FALLBACK_ATTRIBUTE, CONF_FALLBACK_START_KEY,
                 CONF_FALLBACK_END_KEY, CONF_FALLBACK_VALUE_KEY, CONF_FALLBACK_UNIT, CONF_FALLBACK_NORDPOOL_ENTRY,
                 CONF_FALLBACK_NORDPOOL_AREA),
}  # fmt: skip


# --- selector helpers -----------------------------------------------------------------------------------------


def _entity(
    domain: str | list[str], device_class: str | None = None, multiple: bool = False
) -> EntitySelector:
    flt = EntityFilterSelectorConfig(domain=domain)
    if device_class:
        flt["device_class"] = device_class
    return EntitySelector(EntitySelectorConfig(filter=flt, multiple=multiple))


def _number(
    lo: float, hi: float, step: float | str, unit: str | None = None, slider: bool = False
) -> NumberSelector:
    cfg = NumberSelectorConfig(min=lo, max=hi, step=step,
                               mode=NumberSelectorMode.SLIDER if slider else NumberSelectorMode.BOX)  # fmt: skip
    if unit:
        cfg["unit_of_measurement"] = unit
    return NumberSelector(cfg)


def _money() -> NumberSelector:
    return NumberSelector(NumberSelectorConfig(min=-100, max=100, step="any", mode=NumberSelectorMode.BOX))


def _select(options: Sequence[Any], key: str | None = None, multiple: bool = False) -> SelectSelector:
    cfg = SelectSelectorConfig(options=[str(o) for o in options], multiple=multiple,
                               mode=SelectSelectorMode.DROPDOWN)  # fmt: skip
    if key:
        cfg["translation_key"] = key
    return SelectSelector(cfg)


def _labelled(options: Sequence[tuple[str, str]]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(
        options=[SelectOptionDict(value=v, label=label) for v, label in options], mode=SelectSelectorMode.DROPDOWN
    ))  # fmt: skip


def _texts() -> TextSelector:
    return TextSelector(TextSelectorConfig(multiple=True))


def _opt(key: str) -> vol.Optional:
    """Optional field with its OPTION_DEFAULTS default, if it has one."""
    if key in OPTION_DEFAULTS:
        return vol.Optional(key, default=_choice_str(key, OPTION_DEFAULTS[key]))
    return vol.Optional(key)


def _collapsed(fields: dict[Any, Any]) -> section:
    return section(vol.Schema(fields), {"collapsed": True})


def _choice_str(key: str, value: Any) -> Any:
    if key not in INT_CHOICE_KEYS:
        return value
    return [str(v) for v in value] if isinstance(value, list) else str(value)


# --- generic form plumbing ------------------------------------------------------------------------------------


def schema_keys(schema: vol.Schema) -> set[str]:
    """Every option key of a form, including those inside sections."""
    keys: set[str] = set()
    for marker, value in schema.schema.items():
        if isinstance(value, section):
            keys |= schema_keys(value.schema)
        else:
            keys.add(str(marker))
    return keys - set(_TRANSIENT)


def nest(schema: vol.Schema, values: Mapping[str, Any]) -> dict[str, Any]:
    """Flat option values -> the form's (sectioned) suggested values; int choices become strings."""
    out: dict[str, Any] = {}
    for marker, value in schema.schema.items():
        key = str(marker)
        if isinstance(value, section):
            out[key] = nest(value.schema, values)
        elif values.get(key) is not None:
            out[key] = _choice_str(key, values[key])
    return out


def normalize(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Flatten sections, drop empty values and transient fields, coerce ints."""
    out: dict[str, Any] = {}
    for key, value in user_input.items():
        if isinstance(value, dict):
            out.update(normalize(value))
        elif key in _TRANSIENT or value is None or value == "":
            continue
        elif key in INT_CHOICE_KEYS:
            out[key] = [int(v) for v in value] if isinstance(value, list) else int(value)
        elif key in INT_KEYS:
            out[key] = round(float(value))
        else:
            out[key] = value
    return out


def merge(options: Mapping[str, Any], schema: vol.Schema, user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Options with this form's fields replaced: a cleared optional field is removed."""
    keys = schema_keys(schema)
    return {**{k: v for k, v in options.items() if k not in keys}, **normalize(user_input)}


def with_skip(schema: vol.Schema, show: bool) -> vol.Schema:
    """Append the `skip_validation` checkbox after a failed network check."""
    if not show:
        return schema
    return schema.extend({vol.Optional(CONF_SKIP_VALIDATION, default=False): BooleanSelector()})


def _float(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _in_range(hass: HomeAssistant, entity_id: str | None, lo: float, hi: float) -> bool:
    """Numeric within [lo, hi], or unknown (not yet reported); a missing entity fails."""
    if not entity_id:
        return True
    state = hass.states.get(entity_id)
    if state is None:
        return False
    if state.state == STATE_UNKNOWN:
        return True
    value = _float(state.state)
    return value is not None and lo <= value <= hi


async def _http_status(hass: HomeAssistant, url: str) -> int | None:
    """HTTP status of one GET (8 s), None on a network error or timeout."""
    integration = await async_get_integration(hass, DOMAIN)
    headers = {"User-Agent": f"HomeAssistant-{DOMAIN}/{integration.version}"}
    try:
        async with async_get_clientsession(hass).get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_S)
        ) as resp:
            return resp.status
    except (aiohttp.ClientError, TimeoutError):
        return None


# --- user -----------------------------------------------------------------------------------------------------


def user_schema(pump_type: str) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_NAME, default=OPTION_DEFAULTS[CONF_NAME]): str,
        vol.Required(CONF_OUTPUT_ENTITY): _entity(["number", "input_number"]),
        vol.Required(CONF_PUMP_TYPE, default=pump_type): _select(PUMP_TYPES, "pump_type"),
    })  # fmt: skip


def reconfigure_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_OUTPUT_ENTITY): _entity(["number", "input_number"])})


def validate_output(hass: HomeAssistant, entity_id: str) -> str | None:
    """Exists, numeric or unknown, has min/max/step and at least 4 steps of range."""
    state = hass.states.get(entity_id)
    if state is None or (state.state != STATE_UNKNOWN and _float(state.state) is None):
        return "output_not_numeric"
    lo, hi, step = (_float(state.attributes.get(k)) for k in ("min", "max", "step"))
    if lo is None or hi is None or not step:
        return "output_no_range"
    if (hi - lo) / step < 4:
        return "output_range_small"
    return None


# --- sensors --------------------------------------------------------------------------------------------------


def sensors_schema(options_flow: bool = False) -> vol.Schema:
    schema = {
        vol.Required(CONF_INDOOR_ENTITIES): _entity("sensor", "temperature", multiple=True),
        vol.Optional(CONF_INDOOR_VALIDITY_ATTRIBUTE): str,
        vol.Optional(CONF_OUTDOOR_ENTITY): _entity("sensor", "temperature"),
        vol.Optional(CONF_SUPPLY_ENTITY): _entity("sensor", "temperature"),
        _opt(CONF_SUPPLY_KIND): _select(SUPPLY_KINDS, "supply_kind"),
    }
    if options_flow:
        schema[_opt(CONF_INDOOR_STALE_H)] = _number(1, 168, 1, "h")
    return vol.Schema(schema)


INDOOR_OFFSET_RANGE = (-3.0, 3.0)
INDOOR_WEIGHT_RANGE = (0.0, 10.0)
INDOOR_STALE_MIN_RANGE = (10, 10080)


def _adjust_key(i: int, field: str) -> str:
    return f"sensor_{i + 1}_{field}"


def indoor_adjust_schema(n: int) -> vol.Schema:
    """Per configured indoor sensor (by position): comfort offset, zone weight, optional stale override."""
    schema: dict[Any, Any] = {}
    for i in range(min(n, INDOOR_MAX)):
        schema[vol.Optional(_adjust_key(i, "offset"), default=0.0)] = _number(
            *INDOOR_OFFSET_RANGE, 0.05, "°C"
        )
        schema[vol.Optional(_adjust_key(i, "weight"), default=1.0)] = _number(*INDOOR_WEIGHT_RANGE, 0.1)
        schema[vol.Optional(_adjust_key(i, "stale_min"))] = _number(*INDOOR_STALE_MIN_RANGE, 1, "min")
    return vol.Schema(schema)


def indoor_adjust_form(indoor: list[str], adjust: Mapping[str, Any]) -> dict[str, Any]:
    """Stored per-entity settings -> the positional form fields."""
    out: dict[str, Any] = {}
    for i, eid in enumerate(indoor[:INDOOR_MAX]):
        cfg = adjust.get(eid) or {}
        out[_adjust_key(i, "offset")] = float(cfg.get("offset", 0.0))
        out[_adjust_key(i, "weight")] = float(cfg.get("weight", 1.0))
        if cfg.get("stale_min") is not None:
            out[_adjust_key(i, "stale_min")] = cfg["stale_min"]
    return out


def indoor_adjust_from_form(
    indoor: list[str], user_input: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Positional form fields -> {entity_id: settings} for the configured sensors; errors if no weight is left."""
    adjust: dict[str, Any] = {}
    for i, eid in enumerate(indoor[:INDOOR_MAX]):
        stale = user_input.get(_adjust_key(i, "stale_min"))
        adjust[eid] = {
            "offset": float(user_input.get(_adjust_key(i, "offset"), 0.0) or 0.0),
            "weight": float(user_input.get(_adjust_key(i, "weight"), 1.0)),
            "stale_min": int(stale) if stale not in (None, "") else None,
        }
    if adjust and sum(v["weight"] for v in adjust.values()) <= 0:
        return adjust, {"base": "indoor_weights_zero"}
    return adjust, {}


def indoor_list(hass: HomeAssistant, indoor: list[str]) -> str:
    """ "1: Name (entity_id)" lines for the step description."""
    lines = []
    for i, eid in enumerate(indoor[:INDOOR_MAX]):
        state = hass.states.get(eid)
        name = state.name if state is not None else eid
        lines.append(f"{i + 1}: {name} ({eid})")
    return "\n\n".join(lines) or "-"


def validate_sensors(hass: HomeAssistant, data: Mapping[str, Any], warned: bool) -> dict[str, str]:
    """Indoor 1–4 sensors at 5–35 °C, outdoor −45..45, supply 10..80 (unknown allowed). The "none reported in
    24 h" warning is shown once (`warned` = it was already shown for this selection)."""
    indoor = list(data.get(CONF_INDOOR_ENTITIES) or [])
    if not 1 <= len(indoor) <= INDOOR_MAX:
        return {CONF_INDOOR_ENTITIES: "indoor_count"}
    if not all(_in_range(hass, e, 5.0, 35.0) for e in indoor):
        return {CONF_INDOOR_ENTITIES: "indoor_implausible"}
    if not _in_range(hass, data.get(CONF_OUTDOOR_ENTITY), -45.0, 45.0):
        return {CONF_OUTDOOR_ENTITY: "outdoor_implausible"}
    if not _in_range(hass, data.get(CONF_SUPPLY_ENTITY), 10.0, 80.0):
        return {CONF_SUPPLY_ENTITY: "supply_implausible"}
    if not warned:
        now = dt_util.utcnow().timestamp()
        states = [hass.states.get(e) for e in indoor]
        if all(s is None or now - s.last_reported_timestamp > INDOOR_RECENT_S for s in states):
            return {"base": "indoor_not_recent"}
    return {}


# --- prices ---------------------------------------------------------------------------------------------------


def area_country(area: str | None) -> str | None:
    """Country code of a Nord Pool area (SE3 -> SE, GER -> DE)."""
    if not area:
        return None
    return {"GER": "DE", "TEL": "RO", "SYS": None}.get(area, area[:2])


def suggest_area(hass: HomeAssistant) -> str | None:
    """Area from the HA country; Sweden by latitude (a heuristic the user confirms)."""
    country, lat = hass.config.country, hass.config.latitude
    if country == "SE":
        return "SE1" if lat >= 65.0 else "SE2" if lat >= 62.0 else "SE3" if lat >= 57.0 else "SE4"
    return {"NO": "NO1", "DK": "DK1", "FI": "FI", "EE": "EE", "LT": "LT", "LV": "LV"}.get(country or "")


def area_currency(area: str | None) -> str:
    return CURRENCY_BY_COUNTRY.get(area_country(area) or "", "EUR")


def nordpool_schema() -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_NORDPOOL_AREA): _select(NORDPOOL_AREAS),
        vol.Optional(CONF_NORDPOOL_CURRENCY): _select(NORDPOOL_CURRENCIES),
    })  # fmt: skip


def nordpool_suggestions(hass: HomeAssistant) -> dict[str, str]:
    """Area from the location and its currency; an empty currency follows the chosen area."""
    area = suggest_area(hass)
    return {CONF_NORDPOOL_AREA: area, CONF_NORDPOOL_CURRENCY: area_currency(area)} if area else {}


async def validate_nordpool(hass: HomeAssistant, area: str, currency: str) -> str | None:
    """One fetch of today's prices: 200 ok, 204 no_data, anything else cannot_connect."""
    status = await _http_status(
        hass, dayahead_url(cet_date(int(dt_util.utcnow().timestamp())), area, currency)
    )
    return None if status == 200 else "no_data" if status == 204 else "cannot_connect"


def nordpool_entries(hass: HomeAssistant) -> list[Any]:
    """Loaded or not, the core `nordpool` config entries."""
    return hass.config_entries.async_entries("nordpool")


def ha_nordpool_schema(hass: HomeAssistant, role: str) -> vol.Schema:
    *_, entry_key, area_key = ROLE_KEYS[role]
    areas = sorted({a for e in nordpool_entries(hass) for a in e.data.get("areas") or []})
    return vol.Schema({
        vol.Required(entry_key): ConfigEntrySelector(ConfigEntrySelectorConfig(integration="nordpool")),
        vol.Required(area_key): _select(areas or NORDPOOL_AREAS),
    })  # fmt: skip


async def validate_ha_nordpool(hass: HomeAssistant, entry_id: str, area: str) -> str | None:
    """One `nordpool.get_prices_for_date` call for today must return at least one item for the area."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != "nordpool" or area not in (entry.data.get("areas") or [area]):
        return "no_data"
    data = {"config_entry": entry_id, "date": cet_date(int(dt_util.utcnow().timestamp())).isoformat(),
            "areas": [area]}  # fmt: skip
    try:
        async with asyncio.timeout(HTTP_TIMEOUT_S):
            resp = await hass.services.async_call(
                "nordpool", "get_prices_for_date", data, blocking=True, return_response=True
            )
    except (HomeAssistantError, TimeoutError, vol.Invalid):
        return "cannot_connect"
    rows = (resp or {}).get(area)
    return None if isinstance(rows, list) and rows else "no_data"


def price_entity_schema(role: str) -> vol.Schema:
    entity_key, kind_key, *_ = ROLE_KEYS[role]
    return vol.Schema({
        vol.Required(entity_key): _entity(["sensor", "event"]),
        vol.Required(kind_key, default="total"): _select(PRICE_KINDS, "price_kind"),
    })  # fmt: skip


def validate_price_entity_domain(options: Mapping[str, Any], role: str) -> dict[str, str]:
    """Only sensor and event entities carry price lists; the selector filter is not enforced server-side."""
    key = ROLE_KEYS[role][0]
    if str(options.get(key, "")).partition(".")[0] not in ("sensor", "event"):
        return {key: "price_entity_domain"}
    return {}


def price_details_schema(entity_id: str, role: str) -> vol.Schema:
    _, _, attribute, start_key, end_key, value_key, unit, *_ = ROLE_KEYS[role]
    return vol.Schema({
        vol.Optional(attribute): AttributeSelector(AttributeSelectorConfig(entity_id=entity_id)),
        vol.Optional(start_key): str,
        vol.Optional(end_key): str,
        vol.Optional(value_key): str,
        vol.Optional(unit, default="auto"): _select(PRICE_UNITS, "price_unit"),
    })  # fmt: skip


def price_details_suggestions(hass: HomeAssistant, entity_id: str, role: str) -> dict[str, Any]:
    """Attribute, start and value keys as `price_parse.detect` sees them."""
    _, _, attribute, start_key, _, value_key, *_ = ROLE_KEYS[role]
    state = hass.states.get(entity_id)
    found = detect(state.attributes) if state is not None else (None, None, None)
    return {k: v for k, v in zip((attribute, start_key, value_key), found, strict=True) if v}


def validate_price_entity(
    hass: HomeAssistant, options: Mapping[str, Any], role: str
) -> tuple[str | None, str]:
    """(error, detected): the parsed list must cover at least 4 h from now."""
    entity_id = options[ROLE_KEYS[role][0]]
    state = hass.states.get(entity_id)
    if state is None:
        return "price_parse_failed", "entity not found"
    now = int(dt_util.utcnow().timestamp())
    try:
        parsed = parse(state.attributes, price_list_spec(options, role),
                       state.attributes.get("unit_of_measurement"), hass.config.time_zone, now)  # fmt: skip
    except (TypeError, ValueError, KeyError) as err:
        return "price_parse_failed", f"{describe(state.attributes)} ({err})"
    ahead = sum(p.end - max(p.start, now) for p in parsed.points if p.end > now)
    if ahead < PRICE_MIN_H * 3600:
        return "price_parse_failed", describe(state.attributes)
    return None, describe(state.attributes)


def fallback_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_FALLBACK_SOURCE, default="none"): _select(FALLBACK_SOURCES,
                                                                                    "fallback_source")})  # fmt: skip


def price_model_defaults(hass: HomeAssistant, options: Mapping[str, Any]) -> dict[str, Any]:
    """Area-dependent defaults: SE1–SE4 get Swedish VAT, tax and winter months."""
    area = options.get(CONF_NORDPOOL_AREA) or options.get(CONF_FALLBACK_NORDPOOL_AREA)
    country = area_country(area) if area else hass.config.country
    out = {k: OPTION_DEFAULTS[k] for k in (CONF_VAT_PCT, CONF_MARKUP_FIXED, CONF_MARKUP_PCT, CONF_ENERGY_TAX,
                                           CONF_OTHER_ADDERS, CONF_GRID_FEE_DAY, CONF_GRID_FEE_NIGHT,
                                           CONF_GRID_DAY_START, CONF_GRID_DAY_END, CONF_GRID_WINTER_MONTHS,
                                           CONF_GRID_WINTER_FACTOR, CONF_GRID_FEE_ENTITY_INCLUDES_TAX,
                                           CONF_VAT_ON_NEGATIVE_SPOT)}  # fmt: skip
    if country == "SE":
        out.update(SE_PRICE_MODEL_DEFAULTS)
    else:
        out[CONF_VAT_PCT] = VAT_BY_COUNTRY.get(country or "", 0.0)
    return out


def price_model_schema(spot: bool, defaults: Mapping[str, Any]) -> vol.Schema:
    """Full composition for a spot source; for totals only the (collapsed) grid-fee section."""

    def opt(key: str) -> vol.Optional:
        return vol.Optional(key, default=_choice_str(key, defaults[key]))

    months = [str(m) for m in range(1, 13)]
    grid = {
        opt(CONF_GRID_FEE_DAY): _money(),
        opt(CONF_GRID_FEE_NIGHT): _money(),
        opt(CONF_GRID_DAY_START): TimeSelector(),
        opt(CONF_GRID_DAY_END): TimeSelector(),
        opt(CONF_GRID_WINTER_MONTHS): _select(months, "months", multiple=True),
        opt(CONF_GRID_WINTER_FACTOR): _number(0, 10, 0.05),
        vol.Optional(CONF_GRID_FEE_ENTITY): _entity("sensor"),
        opt(CONF_GRID_FEE_ENTITY_INCLUDES_TAX): BooleanSelector(),
    }
    schema: dict[Any, Any] = {}
    if spot:
        schema = {
            opt(CONF_VAT_PCT): _number(0, 50, 0.1, "%"),
            opt(CONF_MARKUP_FIXED): _money(),
            opt(CONF_MARKUP_PCT): _number(-50, 100, 0.1, "%"),
            opt(CONF_ENERGY_TAX): _money(),
            opt(CONF_OTHER_ADDERS): _money(),
            opt(CONF_VAT_ON_NEGATIVE_SPOT): BooleanSelector(),
        }
    schema[vol.Required("grid")] = _collapsed(grid)
    return vol.Schema(schema)


# A spot-kind source needs the full price composition (Nord Pool sources always deliver spot). The same rule
# decides whether the grid fee is added to `total` sources, so there is one definition.
any_spot = has_spot_source


# --- weather --------------------------------------------------------------------------------------------------


def _location_fields() -> dict[Any, Any]:
    return {
        vol.Optional(CONF_OM_API_KEY): str,
        vol.Optional(CONF_LAT_OVERRIDE): _number(-90, 90, 0.01),
        vol.Optional(CONF_LON_OVERRIDE): _number(-180, 180, 0.01),
    }


def open_meteo_schema(options_flow: bool = False) -> vol.Schema:
    schema = {_opt(CONF_OM_MODEL): _select(OM_MODELS, "om_model")}
    return vol.Schema({**schema, **(_location_fields() if options_flow else {})})


async def validate_open_meteo(hass: HomeAssistant, options: Mapping[str, Any]) -> str | None:
    lat = _float(options.get(CONF_LAT_OVERRIDE))
    lon = _float(options.get(CONF_LON_OVERRIDE))
    url = forecast_url(hass.config.latitude if lat is None else lat, hass.config.longitude if lon is None else lon,
                       options.get(CONF_OM_MODEL) or "best_match", 0, 1, options.get(CONF_OM_API_KEY))  # fmt: skip
    return None if await _http_status(hass, url) == 200 else "cannot_connect"


def weather_entity_schema(options_flow: bool = False) -> vol.Schema:
    schema = {
        vol.Required(CONF_WEATHER_ENTITY): _entity("weather"),
        _opt(CONF_RADIATION_SOURCE): _select(RADIATION_SOURCES, "radiation_source"),
    }
    return vol.Schema({**schema, **(_location_fields() if options_flow else {})})


async def validate_weather_entity(hass: HomeAssistant, entity_id: str) -> str | None:
    """Hourly forecasts supported, and `weather.get_forecasts` returns at least 12 rows."""
    state = hass.states.get(entity_id)
    if state is None or not int(state.attributes.get("supported_features") or 0) & FORECAST_HOURLY:
        return "weather_no_hourly"
    try:
        async with asyncio.timeout(HTTP_TIMEOUT_S):
            resp = await hass.services.async_call("weather", "get_forecasts", {"type": "hourly"},
                                                  target={"entity_id": entity_id}, blocking=True,
                                                  return_response=True)  # fmt: skip
    except (HomeAssistantError, TimeoutError, vol.Invalid):
        return "weather_no_data"
    rows = ((resp or {}).get(entity_id) or {}).get("forecast")
    return None if isinstance(rows, list) and len(rows) >= WEATHER_MIN_ROWS else "weather_no_data"


# --- comfort and heat pump ------------------------------------------------------------------------------------


def comfort_schema() -> vol.Schema:
    temp = _number(10, 25, 0.1, "°C")
    return vol.Schema({
        _opt(CONF_DAY_TARGET): _number(*d.COMFORT_TARGET_RANGE, 0.1, "°C"),
        _opt(CONF_COMFORT_MIN): temp,
        _opt(CONF_QUIET_ENABLED): BooleanSelector(),
        _opt(CONF_QUIET_START): TimeSelector(),
        _opt(CONF_QUIET_END_WEEKDAY): TimeSelector(),
        _opt(CONF_QUIET_END_WEEKEND): TimeSelector(),
        _opt(CONF_QUIET_SETBACK): _number(*d.QUIET_SETBACK_RANGE, 0.1, "°C"),
        _opt(CONF_QUIET_FLOOR): temp,
    })  # fmt: skip


def validate_comfort(data: Mapping[str, Any], band_below: float) -> dict[str, str]:
    """The hard floor lies below the comfort band; the quiet floor is not below the hard floor."""
    target = float(data.get(CONF_DAY_TARGET, OPTION_DEFAULTS[CONF_DAY_TARGET]))
    floor = float(data.get(CONF_COMFORT_MIN, OPTION_DEFAULTS[CONF_COMFORT_MIN]))
    if floor >= target - band_below:
        return {CONF_COMFORT_MIN: "floor_above_band"}
    if float(data.get(CONF_QUIET_FLOOR, OPTION_DEFAULTS[CONF_QUIET_FLOOR])) < floor:
        return {CONF_QUIET_FLOOR: "quiet_floor_low"}
    return {}


def heat_pump_schema() -> vol.Schema:
    power = _entity("sensor", "power")
    return vol.Schema({
        vol.Required("power"): _collapsed({
            vol.Optional(CONF_POWER_ENTITY): power,
            vol.Optional(CONF_COMPRESSOR_POWER_ENTITY): power,
            vol.Optional(CONF_AUX_POWER_ENTITY): power,
        }),
        vol.Required("state"): _collapsed({
            vol.Optional(CONF_DM_ENTITY): _entity("sensor"),
            vol.Optional(CONF_COMPRESSOR_FREQ_ENTITY): _entity("sensor"),
            vol.Optional(CONF_MAX_FREQ_ENTITY): _entity("sensor"),
            vol.Optional(CONF_HW_ACTIVE_ENTITY): _entity(["sensor", "binary_sensor", "select"]),
            _opt(CONF_HW_ACTIVE_STATES): _texts(),
            vol.Optional(CONF_HW_TEMP_ENTITY): _entity("sensor", "temperature"),
        }),
        vol.Required("zone"): _collapsed({
            vol.Optional(CONF_ADJACENT_ENTITY): _entity("sensor", "temperature"),
            vol.Optional(CONF_VENTILATION_ENTITY): _entity(["sensor", "select"]),
            vol.Optional(CONF_VENTILATION_OK_MIN): _number(-1000, 10000, "any"),
            vol.Optional(CONF_VENTILATION_OK_MAX): _number(-1000, 10000, "any"),
            vol.Optional(CONF_VENTILATION_OK_STATES): _texts(),
            vol.Optional(CONF_DEFROST_ENTITY): _entity(["binary_sensor", "sensor"]),
            vol.Optional(CONF_DEFROST_STATES): _texts(),
        }),
        vol.Required("prior"): _collapsed({
            _opt(CONF_DESIGN_HEAT_KW): _number(*d.DESIGN_HEAT_KW_RANGE, 0.1, "kW"),
            _opt(CONF_OFFSET_GAIN_HINT): _number(*d.OFFSET_GAIN_RANGE, 0.1, "°C"),
        }),
        vol.Required("supply"): _collapsed({
            vol.Optional(CONF_SUPPLY_MEASURED_ENTITY): _entity("sensor", "temperature"),
        }),
    })  # fmt: skip


def checklist_schema() -> vol.Schema:
    return vol.Schema({vol.Required(CONF_ACKNOWLEDGED, default=False): BooleanSelector()})


# --- options-only steps ---------------------------------------------------------------------------------------


def outputs_schema() -> vol.Schema:
    offset = _number(-10, 10, 1)
    minutes = _number(0, 1440, 5, "min")
    return vol.Schema({
        _opt(CONF_OFFSET_MIN): offset,
        _opt(CONF_OFFSET_MAX): offset,
        _opt(CONF_FALLBACK_OFFSET): offset,
        _opt(CONF_RELEASE_ON_LEAVE_LIVE): BooleanSelector(),
        _opt(CONF_RESTORE_ON_STOP): BooleanSelector(),
        vol.Required("limits"): _collapsed({  # v0.4.7: how often and how far per write, folded
            _opt(CONF_MIN_WRITE_INTERVAL_MIN): _number(*d.MIN_WRITE_INTERVAL_RANGE_MIN, 5, "min"),
            _opt(CONF_UP_PER_WRITE): _number(1, 5, 1),
            _opt(CONF_DOWN_PER_WRITE): _number(1, 5, 1),
            _opt(CONF_DAILY_WRITE_BUDGET): _number(1, 200, 1),
            _opt(CONF_EXTERNAL_HOLD_MIN): minutes,
            _opt(CONF_USER_HOLD_MIN): minutes,
            _opt(CONF_MAX_SUPPLY_C): _number(25, 75, 1, "°C"),
        }),
    })  # fmt: skip


def validate_outputs(data: Mapping[str, Any]) -> dict[str, str]:
    lo, hi = data.get(CONF_OFFSET_MIN, d.OFFSET_MIN), data.get(CONF_OFFSET_MAX, d.OFFSET_MAX)
    if not lo < hi or not lo <= data.get(CONF_FALLBACK_OFFSET, d.FALLBACK_OFFSET) <= hi:
        return {"base": "offset_range"}
    return {}


def comfort_advanced_schema() -> vol.Schema:
    return vol.Schema({
        _opt(CONF_BAND_BELOW): _number(0, 2, 0.1, "°C"),
        _opt(CONF_BAND_ABOVE): _number(0, 5, 0.1, "°C"),
        _opt(CONF_MORNING_RAMP_H): _number(0, 4, 0.25, "h"),
        vol.Optional(CONF_EARLY_START_ENTITY): _entity(["binary_sensor", "input_boolean"]),
        _opt(CONF_EARLY_START_EARLIEST): TimeSelector(),
        vol.Optional(CONF_WORKDAY_ENTITY): _entity("binary_sensor"),
        _opt(CONF_SUMMER_IDLE_TEMP): _number(5, 30, 0.5, "°C"),
    })  # fmt: skip


def _tariff_group(prefix: str) -> dict[Any, Any]:
    keys = {name: f"{prefix}_{name}" for name in ("rate", "rate_entity", "rate_summer", "start", "end", "weekdays",
                                                   "months", "top_n", "distinct_days", "weight")}  # fmt: skip
    return {
        vol.Optional(keys["rate"]): _number(0, 10000, "any"),
        vol.Optional(keys["rate_entity"]): _entity("sensor"),
        vol.Optional(keys["rate_summer"]): _number(0, 10000, "any"),
        _opt(keys["start"]): TimeSelector(),
        _opt(keys["end"]): TimeSelector(),
        _opt(keys["weekdays"]): _select([str(i) for i in range(7)], "weekdays", multiple=True),
        _opt(keys["months"]): _select([str(m) for m in range(1, 13)], "months", multiple=True),
        _opt(keys["top_n"]): _number(1, 10, 1),
        _opt(keys["distinct_days"]): BooleanSelector(),
        _opt(keys["weight"]): _number(0, 10, 0.05),
    }


def power_tariff_schema() -> vol.Schema:
    meter = EntitySelector(EntitySelectorConfig(filter=[
        EntityFilterSelectorConfig(domain="sensor", device_class="power"),
        EntityFilterSelectorConfig(domain="sensor", device_class="energy"),
    ]))  # fmt: skip
    return vol.Schema({
        _opt(CONF_TARIFF_ENABLED): BooleanSelector(),
        vol.Optional(CONF_METER_ENTITY): meter,
        _opt(CONF_INTERVAL_MIN): _select(TARIFF_INTERVALS_MIN),
        _opt(CONF_TARIFF_PRESET): _select(TARIFF_PRESETS, "tariff_preset"),
        vol.Required("day"): _collapsed(_tariff_group("day")),
        vol.Required("night"): _collapsed({_opt(CONF_NIGHT_ENABLED): BooleanSelector(), **_tariff_group("night")}),
        vol.Optional(CONF_HP_POWER_FOR_BASE): _entity("sensor", "power"),
        _opt(CONF_BASE_QUANTILE): _number(0.5, 1.0, 0.05),
        vol.Optional(CONF_LARGE_LOAD_ENTITY): _entity("binary_sensor"),
        _opt(CONF_TARIFF_SUMMER_MONTHS): _select([str(m) for m in range(1, 13)], "months", multiple=True),
        _opt(CONF_METER_MAX_KW): _number(1, 200, 0.1, "kW"),
    })  # fmt: skip


def validate_power_tariff(data: Mapping[str, Any]) -> dict[str, str]:
    """An enabled tariff needs a meter and a day rate (number or entity), and a night rate when used."""
    if not data.get(CONF_TARIFF_ENABLED):
        return {}
    if not data.get(CONF_METER_ENTITY):
        return {CONF_METER_ENTITY: "meter_required"}
    groups = [(CONF_DAY_RATE, CONF_DAY_RATE_ENTITY)]
    if data.get(CONF_NIGHT_ENABLED, True) and data.get(CONF_TARIFF_PRESET) != "single":
        groups.append((CONF_NIGHT_RATE, CONF_NIGHT_RATE_ENTITY))
    if any(data.get(rate) is None and not data.get(entity) for rate, entity in groups):
        return {"base": "rate_required"}
    return {}


def hot_water_schema() -> vol.Schema:
    return vol.Schema({
        _opt(CONF_HW_ENABLED): BooleanSelector(),
        vol.Optional(CONF_HW_OUTPUT_ENTITY): _entity(["select", "input_select", "switch", "input_boolean"]),
        _opt(CONF_HW_DURATION_MIN): _number(10, 240, 5, "min"),
        _opt(CONF_HW_START_BELOW_C): _number(20, 70, 1, "°C"),
        _opt(CONF_HW_MAX_PER_DAY): _number(1, 4, 1),
        _opt(CONF_HW_MIN_GAP_H): _number(1, 24, 0.5, "h"),
        _opt(CONF_HW_MIN_SPREAD_PCT): _number(0, 200, 5, "%"),
        _opt(CONF_HW_RESPECT_QUIET): BooleanSelector(),
        _opt(CONF_HW_AVOID_TARIFF_DAY): BooleanSelector(),
        vol.Required("tank"): _collapsed({  # v0.4.7: the tank and the pump's own hot-water settings, folded
            _opt(CONF_HW_KWH): _number(0.1, 10, 0.1, "kWh"),
            _opt(CONF_HW_TANK_L): _number(50, 1000, 10, "L"),
            _opt(CONF_HW_NORMAL_START_C): _number(20, 70, 1, "°C"),
            _opt(CONF_HW_NORMAL_STOP_C): _number(20, 75, 1, "°C"),
            _opt(CONF_HW_LUX_STOP_C): _number(20, 80, 1, "°C"),
            _opt(CONF_HW_BIG_DRAW_C): _number(5, 45, 1, "°C"),
        }),
    })  # fmt: skip


def lower_zone_schema() -> vol.Schema:
    """v0.4 lower zone (floor heating): sensors, loop states, setpoint outputs and their limits."""
    return vol.Schema({
        vol.Optional(CONF_LOWER_ENTITIES): _entity("sensor", "temperature", multiple=True),
        vol.Optional(CONF_FLOOR_ENTITIES): _entity("sensor", "temperature", multiple=True),
        vol.Optional(CONF_LOOP_ENTITIES): _entity(["binary_sensor", "sensor", "switch"], multiple=True),
        _opt(CONF_LOWER_OPEN_SHARE_PCT): _number(0, 100, 1, "%"),
        vol.Optional(CONF_LOWER_SETPOINT_ENTITIES): _entity(["number", "input_number", "climate"], multiple=True),
        vol.Required("output_limits"): _collapsed({  # v0.4.7: the setpoint range and write limits, folded
            _opt(CONF_LOWER_SP_MIN): _number(10, 30, 0.5, "°C"),
            _opt(CONF_LOWER_SP_MAX): _number(10, 30, 0.5, "°C"),
            _opt(CONF_LOWER_SP_STEP): _number(0.1, 1.0, 0.1, "°C"),
            _opt(CONF_LOWER_MIN_INTERVAL_MIN): _number(15, 720, 5, "min"),
            _opt(CONF_LOWER_MAX_WRITES_DAY): _number(1, 48, 1),
        }),
        vol.Optional(CONF_LOWER_FALLBACK_SP): _number(10, 30, 0.5, "°C"),
        _opt(CONF_LOWER_BAND_BELOW): _number(0.1, 3.0, 0.1, "°C"),
        _opt(CONF_LOWER_BAND_ABOVE): _number(0.1, 3.0, 0.1, "°C"),
    })  # fmt: skip


def validate_lower_zone(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    """1–4 lower room sensors at 5–35 °C (or none: no lower zone), a setpoint range that holds one step."""
    lower = list(data.get(CONF_LOWER_ENTITIES) or [])
    if len(lower) > INDOOR_MAX:
        return {CONF_LOWER_ENTITIES: "lower_count"}
    if not all(_in_range(hass, e, 5.0, 35.0) for e in lower):
        return {CONF_LOWER_ENTITIES: "indoor_implausible"}
    if data.get(CONF_LOWER_SETPOINT_ENTITIES) and not lower:
        return {CONF_LOWER_ENTITIES: "lower_sensor_required"}
    lo = float(data.get(CONF_LOWER_SP_MIN, OPTION_DEFAULTS[CONF_LOWER_SP_MIN]))
    hi = float(data.get(CONF_LOWER_SP_MAX, OPTION_DEFAULTS[CONF_LOWER_SP_MAX]))
    step = float(data.get(CONF_LOWER_SP_STEP, OPTION_DEFAULTS[CONF_LOWER_SP_STEP]))
    if hi - lo < step:
        return {"base": "lower_sp_range"}
    fb = data.get(CONF_LOWER_FALLBACK_SP)
    if fb is not None and not lo <= float(fb) <= hi:
        return {CONF_LOWER_FALLBACK_SP: "lower_fallback_range"}
    return {}


def heater_schema() -> vol.Schema:
    """v0.4.2 electric heater: its steps, and the optional max-power output with its write limits."""
    return vol.Schema({
        _opt(CONF_HEATER_DM_PER_STEP): _number(10, 500, 10),
        vol.Optional(CONF_HEATER_CAP_ENTITY): _entity(["number", "input_number"]),
        vol.Optional(CONF_HEATER_NOMINAL_KW): _number(0.5, 30, 0.5, "kW"),
        _opt(CONF_HEATER_STEP_KW): _number(0.1, 3.0, 0.1, "kW"),
        _opt(CONF_HEATER_MIN_INTERVAL_MIN): _number(5, 240, 5, "min"),
        _opt(CONF_HEATER_MAX_WRITES_DAY): _number(1, 48, 1),
        vol.Optional(CONF_HEATER_ALLOWANCE_MIN_KW): _number(0.5, 30, 0.5, "kW"),
        _opt(CONF_HEATER_NIGHT_UNCAPPED): BooleanSelector(),
        vol.Optional(CONF_HEATER_DAY_FIXED_KW): _number(0, 30, 0.5, "kW"),  # v0.4.6
    })  # fmt: skip


def validate_heater(hass: HomeAssistant, data: Mapping[str, Any]) -> dict[str, str]:
    """The output reports a numeric value; the nominal power (if set) lies within its range."""
    eid = data.get(CONF_HEATER_CAP_ENTITY)
    if not eid:
        return {}
    state = hass.states.get(str(eid))
    if state is None:
        return {CONF_HEATER_CAP_ENTITY: "heater_entity_missing"}
    nominal = data.get(CONF_HEATER_NOMINAL_KW)
    hi = state.attributes.get("max")
    try:
        if nominal is not None and hi is not None and float(nominal) > float(hi) + 1e-6:
            return {CONF_HEATER_NOMINAL_KW: "heater_nominal_range"}
    except (TypeError, ValueError):
        pass
    return {}


def validate_hot_water(data: Mapping[str, Any]) -> dict[str, str]:
    if data.get(CONF_HW_ENABLED) and not data.get(CONF_HW_OUTPUT_ENTITY):
        return {CONF_HW_OUTPUT_ENTITY: "hw_output_required"}
    temps = [float(data.get(k, OPTION_DEFAULTS[k])) for k in (CONF_HW_BIG_DRAW_C, CONF_HW_NORMAL_START_C,
                                                               CONF_HW_NORMAL_STOP_C, CONF_HW_LUX_STOP_C)]  # fmt: skip
    big, start, stop, lux = temps
    if not big < start < stop <= lux:
        return {"base": "hw_temperature_order"}
    return {}


def hw_option_schema(hass: HomeAssistant, entity_id: str) -> vol.Schema:
    """Boost and normal options from the select entity's `options` attribute."""
    state = hass.states.get(entity_id)
    options = [str(o) for o in (state.attributes.get("options") or [])] if state else []
    choices = _labelled([(o, o) for o in options]) if options else str
    return vol.Schema(
        {vol.Required(CONF_HW_BOOST_OPTION): choices, vol.Required(CONF_HW_NORMAL_OPTION): choices}
    )


def learning_schema() -> vol.Schema:
    return vol.Schema({
        vol.Optional(CONF_TRAINING_SINCE): DateTimeSelector(),
        _opt(CONF_FIT_HOUR): TimeSelector(),
        _opt(CONF_PRIOR_TAU_H): _number(*d.BOX_TAU_H, 1, "h"),
    })  # fmt: skip


def safety_schema(entry_id: str) -> vol.Schema:
    return vol.Schema({
        _opt(CONF_LEASE_ENABLED): BooleanSelector(),
        _opt(CONF_LEASE_KIND): _select(LEASE_KINDS, "lease_kind"),
        vol.Optional(CONF_LEASE_TOPIC, default=LEASE_TOPIC_TEMPLATE.format(entry_id=entry_id)): str,
        vol.Optional(CONF_LEASE_ENTITY): _entity(["input_datetime", "input_number", "counter"]),
        _opt(CONF_DM_GUARD_MARGIN): _number(0, 500, 10),
    })  # fmt: skip


def advanced_schema() -> vol.Schema:
    stale = {_opt(key): _number(1, 1440, 1, "min") for key in STALE_OPTION_KEYS.values()}
    return vol.Schema({
        _opt(CONF_HORIZON_H): _number(*d.HORIZON_RANGE_H, 1, "h"),
        _opt(CONF_FINE_ZONE_H): _number(*d.FINE_ZONE_RANGE_H, 0.5, "h"),
        _opt(CONF_FINE_BLOCK_MIN): _select(FINE_BLOCK_CHOICES_MIN),
        _opt(CONF_SWITCH_COST_KWH): _number(0, 1, 0.005, "kWh"),
        _opt(CONF_SWITCH_COST_PER_STEP_KWH): _number(0, 1, 0.005, "kWh"),
        _opt(CONF_ROBUST_CHECK): BooleanSelector(),
        vol.Required("stale"): _collapsed(stale),
    })  # fmt: skip

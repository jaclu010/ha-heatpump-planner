"""Constants for the Heat Pump Planner integration: domain, option keys and their defaults."""

from __future__ import annotations

from typing import Any, Final

from homeassistant.const import Platform

from .core import defaults as d
from .core.health import DEFAULT_RULES
from .core.types import ControlTier, Health, Mode, Reason, TrustLevel

__all__ = ["ControlTier", "Health", "Mode", "Reason", "TrustLevel"]  # enum re-exports; constants below

DOMAIN: Final = "heatpump_planner"

PLATFORMS: Final = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.SWITCH,
    Platform.TIME,
    Platform.BUTTON,
]

# --- Entry data ---------------------------------------------------------------------------------------------
CONF_OUTPUT_ENTITY: Final = "output_entity"

# --- Options: general ---------------------------------------------------------------------------------------
CONF_NAME: Final = "name"
CONF_PUMP_TYPE: Final = "pump_type"
CONF_OFFSET_GAIN_HINT: Final = "offset_gain_hint"
CONF_DESIGN_HEAT_KW: Final = "design_heat_kw"

# --- Options: indoor and supply -----------------------------------------------------------------------------
CONF_INDOOR_ENTITIES: Final = "indoor_entities"
CONF_INDOOR_VALIDITY_ATTRIBUTE: Final = "indoor_validity_attribute"
CONF_INDOOR_STALE_H: Final = "indoor_stale_h"
CONF_INDOOR_ADJUST: Final = "indoor_adjust"  # {entity_id: {"offset": K, "weight": w, "stale_min": min|None}}
CONF_OUTDOOR_ENTITY: Final = "outdoor_entity"
CONF_SUPPLY_ENTITY: Final = "supply_entity"
CONF_SUPPLY_KIND: Final = "supply_kind"
CONF_SUPPLY_MEASURED_ENTITY: Final = "supply_measured_entity"

# --- Options: heat-pump sensors -----------------------------------------------------------------------------
CONF_POWER_ENTITY: Final = "power_entity"
CONF_COMPRESSOR_POWER_ENTITY: Final = "compressor_power_entity"
CONF_AUX_POWER_ENTITY: Final = "aux_power_entity"
CONF_DM_ENTITY: Final = "dm_entity"
CONF_COMPRESSOR_FREQ_ENTITY: Final = "compressor_freq_entity"
CONF_MAX_FREQ_ENTITY: Final = "max_freq_entity"
CONF_HW_ACTIVE_ENTITY: Final = "hw_active_entity"
CONF_HW_ACTIVE_STATES: Final = "hw_active_states"
CONF_HW_TEMP_ENTITY: Final = "hw_temp_entity"
CONF_ADJACENT_ENTITY: Final = "adjacent_entity"

# --- Options: ventilation and defrost -----------------------------------------------------------------------
CONF_VENTILATION_ENTITY: Final = "ventilation_entity"
CONF_VENTILATION_OK_MIN: Final = "ventilation_ok_min"
CONF_VENTILATION_OK_MAX: Final = "ventilation_ok_max"
CONF_VENTILATION_OK_STATES: Final = "ventilation_ok_states"
CONF_DEFROST_ENTITY: Final = "defrost_entity"
CONF_DEFROST_STATES: Final = "defrost_states"

# --- Options: price -----------------------------------------------------------------------------------------
CONF_PRICE_SOURCE: Final = "price_source"
CONF_NORDPOOL_AREA: Final = "nordpool_area"
CONF_NORDPOOL_CURRENCY: Final = "nordpool_currency"
CONF_NORDPOOL_ENTRY: Final = "nordpool_entry"
CONF_PRICE_ENTITY: Final = "price_entity"
CONF_PRICE_KIND: Final = "price_kind"
CONF_PRICE_ATTRIBUTE: Final = "price_attribute"
CONF_PRICE_START_KEY: Final = "price_start_key"
CONF_PRICE_END_KEY: Final = "price_end_key"
CONF_PRICE_VALUE_KEY: Final = "price_value_key"
CONF_PRICE_UNIT: Final = "price_unit"
CONF_FALLBACK_SOURCE: Final = "fallback_source"
CONF_FALLBACK_NORDPOOL_AREA: Final = "fallback_nordpool_area"
CONF_FALLBACK_NORDPOOL_ENTRY: Final = "fallback_nordpool_entry"
CONF_FALLBACK_ENTITY: Final = "fallback_entity"
CONF_FALLBACK_KIND: Final = "fallback_kind"
CONF_FALLBACK_ATTRIBUTE: Final = "fallback_attribute"
CONF_FALLBACK_START_KEY: Final = "fallback_start_key"
CONF_FALLBACK_END_KEY: Final = "fallback_end_key"
CONF_FALLBACK_VALUE_KEY: Final = "fallback_value_key"
CONF_FALLBACK_UNIT: Final = "fallback_unit"

# --- Options: price model -----------------------------------------------------------------------------------
CONF_VAT_PCT: Final = "vat_pct"
CONF_MARKUP_FIXED: Final = "markup_fixed"
CONF_MARKUP_PCT: Final = "markup_pct"
CONF_ENERGY_TAX: Final = "energy_tax"
CONF_OTHER_ADDERS: Final = "other_adders"
CONF_GRID_FEE_DAY: Final = "grid_fee_day"
CONF_GRID_FEE_NIGHT: Final = "grid_fee_night"
CONF_GRID_DAY_START: Final = "grid_day_start"
CONF_GRID_DAY_END: Final = "grid_day_end"
CONF_GRID_WINTER_MONTHS: Final = "grid_winter_months"
CONF_GRID_WINTER_FACTOR: Final = "grid_winter_factor"
CONF_GRID_FEE_ENTITY: Final = "grid_fee_entity"
CONF_GRID_FEE_ENTITY_INCLUDES_TAX: Final = "grid_fee_entity_includes_tax"
CONF_VAT_ON_NEGATIVE_SPOT: Final = "vat_on_negative_spot"

# --- Options: weather ---------------------------------------------------------------------------------------
CONF_WEATHER_SOURCE: Final = "weather_source"
CONF_OM_MODEL: Final = "om_model"
CONF_OM_API_KEY: Final = "om_api_key"
CONF_LAT_OVERRIDE: Final = "lat_override"
CONF_LON_OVERRIDE: Final = "lon_override"
CONF_WEATHER_ENTITY: Final = "weather_entity"
CONF_RADIATION_SOURCE: Final = "radiation_source"

# --- Options: comfort seeds ---------------------------------------------------------------------------------
CONF_DAY_TARGET: Final = "day_target"
CONF_COMFORT_MIN: Final = "comfort_min"
CONF_QUIET_ENABLED: Final = "quiet_enabled"
CONF_QUIET_START: Final = "quiet_start"
CONF_QUIET_END_WEEKDAY: Final = "quiet_end_weekday"
CONF_QUIET_END_WEEKEND: Final = "quiet_end_weekend"
CONF_QUIET_SETBACK: Final = "quiet_setback"
CONF_QUIET_FLOOR: Final = "quiet_floor"

# --- Options: comfort advanced ------------------------------------------------------------------------------
CONF_BAND_BELOW: Final = "band_below"
CONF_BAND_ABOVE: Final = "band_above"
CONF_MORNING_RAMP_H: Final = "morning_ramp_h"
CONF_EARLY_START_ENTITY: Final = "early_start_entity"
CONF_EARLY_START_EARLIEST: Final = "early_start_earliest"
CONF_WORKDAY_ENTITY: Final = "workday_entity"
CONF_SUMMER_IDLE_TEMP: Final = "summer_idle_temp"

# --- Options: outputs ---------------------------------------------------------------------------------------
CONF_OFFSET_MIN: Final = "offset_min"
CONF_OFFSET_MAX: Final = "offset_max"
CONF_FALLBACK_OFFSET: Final = "fallback_offset"
CONF_RELEASE_ON_LEAVE_LIVE: Final = "release_on_leave_live"
CONF_RESTORE_ON_STOP: Final = "restore_on_stop"
CONF_MIN_WRITE_INTERVAL_MIN: Final = "min_write_interval_min"
CONF_UP_PER_WRITE: Final = "up_per_write"
CONF_DOWN_PER_WRITE: Final = "down_per_write"
CONF_DAILY_WRITE_BUDGET: Final = "daily_write_budget"
CONF_EXTERNAL_HOLD_MIN: Final = "external_hold_min"
CONF_USER_HOLD_MIN: Final = "user_hold_min"
CONF_MAX_SUPPLY_C: Final = "max_supply_c"

# --- Options: power tariff ----------------------------------------------------------------------------------
CONF_TARIFF_ENABLED: Final = "tariff_enabled"
CONF_METER_ENTITY: Final = "meter_entity"
CONF_INTERVAL_MIN: Final = "interval_min"
CONF_TARIFF_PRESET: Final = "tariff_preset"
CONF_DAY_RATE: Final = "day_rate"
CONF_DAY_RATE_ENTITY: Final = "day_rate_entity"
CONF_DAY_START: Final = "day_start"
CONF_DAY_END: Final = "day_end"
CONF_DAY_WEEKDAYS: Final = "day_weekdays"
CONF_DAY_MONTHS: Final = "day_months"
CONF_DAY_TOP_N: Final = "day_top_n"
CONF_DAY_DISTINCT_DAYS: Final = "day_distinct_days"
CONF_DAY_WEIGHT: Final = "day_weight"
CONF_NIGHT_ENABLED: Final = "night_enabled"
CONF_NIGHT_RATE: Final = "night_rate"
CONF_NIGHT_RATE_ENTITY: Final = "night_rate_entity"
CONF_NIGHT_START: Final = "night_start"
CONF_NIGHT_END: Final = "night_end"
CONF_NIGHT_WEEKDAYS: Final = "night_weekdays"
CONF_NIGHT_MONTHS: Final = "night_months"
CONF_NIGHT_TOP_N: Final = "night_top_n"
CONF_NIGHT_DISTINCT_DAYS: Final = "night_distinct_days"
CONF_NIGHT_WEIGHT: Final = "night_weight"
CONF_HP_POWER_FOR_BASE: Final = "hp_power_for_base"
CONF_BASE_QUANTILE: Final = "base_quantile"
CONF_LARGE_LOAD_ENTITY: Final = "large_load_entity"
CONF_METER_MAX_KW: Final = "meter_max_kw"
CONF_TARIFF_SUMMER_MONTHS: Final = "tariff_summer_months"
CONF_DAY_RATE_SUMMER: Final = "day_rate_summer"
CONF_NIGHT_RATE_SUMMER: Final = "night_rate_summer"

# --- Options: hot water -------------------------------------------------------------------------------------
CONF_HW_ENABLED: Final = "hw_enabled"  # retired in v0.4.8 (the hw_control select); read by the migration only
CONF_HW_OUTPUT_ENTITY: Final = "hw_output_entity"
CONF_HW_BOOST_OPTION: Final = "hw_boost_option"
CONF_HW_NORMAL_OPTION: Final = "hw_normal_option"
CONF_HW_DURATION_MIN: Final = "hw_duration_min"
CONF_HW_START_BELOW_C: Final = "hw_start_below_c"
CONF_HW_MAX_PER_DAY: Final = "hw_max_per_day"
CONF_HW_MIN_GAP_H: Final = "hw_min_gap_h"
CONF_HW_MIN_SPREAD_PCT: Final = "hw_min_spread_pct"
CONF_HW_RESPECT_QUIET: Final = "hw_respect_quiet"
CONF_HW_AVOID_TARIFF_DAY: Final = "hw_avoid_tariff_day"
CONF_HW_KWH: Final = "hw_kwh"
CONF_HW_TANK_L: Final = "hw_tank_l"
CONF_HW_NORMAL_START_C: Final = "hw_normal_start_c"
CONF_HW_NORMAL_STOP_C: Final = "hw_normal_stop_c"
CONF_HW_LUX_STOP_C: Final = "hw_lux_stop_c"
CONF_HW_BIG_DRAW_C: Final = "hw_big_draw_c"

# --- Options: lower zone (v0.4: floor heating on the same supply) -------------------------------------------
CONF_LOWER_ENTITIES: Final = "lower_entities"  # lower-zone room sensors
CONF_LOWER_ADJUST: Final = "lower_adjust"  # {entity_id: {"offset": K, "weight": w, "stale_min": min|None}}
CONF_FLOOR_ENTITIES: Final = "floor_entities"  # floor temperature sensors (optional)
CONF_LOOP_ENTITIES: Final = "loop_entities"  # loop heating on/off or PI output % (optional)
CONF_LOWER_OPEN_SHARE_PCT: Final = "lower_open_share_pct"  # loops that are always open, % of all loops
CONF_LOWER_SETPOINT_ENTITIES: Final = "lower_setpoint_entities"  # number / input_number / climate
CONF_LOWER_SP_MIN: Final = "lower_sp_min"
CONF_LOWER_SP_MAX: Final = "lower_sp_max"
CONF_LOWER_SP_STEP: Final = "lower_sp_step"
CONF_LOWER_MIN_INTERVAL_MIN: Final = "lower_min_interval_min"
CONF_LOWER_MAX_WRITES_DAY: Final = "lower_max_writes_day"
CONF_LOWER_FALLBACK_SP: Final = "lower_fallback_sp"  # None = the lower comfort target
CONF_LOWER_BAND_BELOW: Final = "lower_band_below"
CONF_LOWER_BAND_ABOVE: Final = "lower_band_above"

# --- Options: electric heater (v0.4.2) -----------------------------------------------------------------------
CONF_HEATER_CAP_ENTITY: Final = "heater_cap_entity"  # number: the heater's max power (kW), e.g. NIBE 47212
CONF_HEATER_NOMINAL_KW: Final = "heater_nominal_kw"  # the restore value; None = the entity's max
CONF_HEATER_STEP_KW: Final = "heater_step_kw"
CONF_HEATER_MIN_INTERVAL_MIN: Final = "heater_min_interval_min"
CONF_HEATER_MAX_WRITES_DAY: Final = "heater_max_writes_day"
CONF_HEATER_DM_PER_STEP: Final = "heater_dm_per_step"  # DM between heater steps (NIBE 47209)
# v0.4.3 heater-cap policy: the heat pump's minimum allowance in the day group (kW; None = v0.4.2), no heater
# cap in the night group
CONF_HEATER_ALLOWANCE_MIN_KW: Final = "heater_allowance_min_kw"
CONF_HEATER_NIGHT_UNCAPPED: Final = "heater_night_uncapped"
# v0.4.6: a fixed heater cap (kW) in the day tariff group, replacing the day allowance (None = off)
CONF_HEATER_DAY_FIXED_KW: Final = "heater_day_fixed_kw"

# --- Options: learning --------------------------------------------------------------------------------------
CONF_TRAINING_SINCE: Final = "training_since"
CONF_FIT_HOUR: Final = "fit_hour"
CONF_PRIOR_TAU_H: Final = "prior_tau_h"

# --- Options: safety ----------------------------------------------------------------------------------------
CONF_LEASE_ENABLED: Final = "lease_enabled"
CONF_LEASE_KIND: Final = "lease_kind"
CONF_LEASE_TOPIC: Final = "lease_topic"
CONF_LEASE_ENTITY: Final = "lease_entity"
CONF_DM_GUARD_MARGIN: Final = "dm_guard_margin"

# --- Options: advanced --------------------------------------------------------------------------------------
CONF_HORIZON_H: Final = "horizon_h"
CONF_FINE_ZONE_H: Final = "fine_zone_h"
CONF_FINE_BLOCK_MIN: Final = "fine_block_min"
CONF_SWITCH_COST_KWH: Final = "switch_cost_kwh"
CONF_SWITCH_COST_PER_STEP_KWH: Final = "switch_cost_per_step_kwh"
CONF_ROBUST_CHECK: Final = "robust_check"
CONF_STALE_OUTDOOR_MIN: Final = "stale_outdoor_min"
CONF_STALE_SUPPLY_MIN: Final = "stale_supply_min"
CONF_STALE_POWER_MIN: Final = "stale_power_min"
CONF_STALE_COMPRESSOR_MIN: Final = "stale_compressor_min"
CONF_STALE_AUX_MIN: Final = "stale_aux_min"
CONF_STALE_DM_MIN: Final = "stale_dm_min"
CONF_STALE_MAX_FREQ_MIN: Final = "stale_max_freq_min"
CONF_STALE_HW_TEMP_MIN: Final = "stale_hw_temp_min"
CONF_STALE_METER_MIN: Final = "stale_meter_min"
CONF_STALE_ADJACENT_MIN: Final = "stale_adjacent_min"
CONF_STALE_VENTILATION_MIN: Final = "stale_ventilation_min"

# core.health rule name -> option key overriding its stale threshold (minutes)
STALE_OPTION_KEYS: Final = {
    "outdoor": CONF_STALE_OUTDOOR_MIN,
    "supply": CONF_STALE_SUPPLY_MIN,
    "power": CONF_STALE_POWER_MIN,
    "compressor": CONF_STALE_COMPRESSOR_MIN,
    "aux": CONF_STALE_AUX_MIN,
    "dm": CONF_STALE_DM_MIN,
    "max_freq": CONF_STALE_MAX_FREQ_MIN,
    "hw_temp": CONF_STALE_HW_TEMP_MIN,
    "meter": CONF_STALE_METER_MIN,
    "adjacent": CONF_STALE_ADJACENT_MIN,
    "ventilation": CONF_STALE_VENTILATION_MIN,
}

# --- Selector values ----------------------------------------------------------------------------------------
PUMP_TYPES: Final = ("exhaust_air", "air_water", "ground", "other")
SUPPLY_KINDS: Final = ("calculated", "measured")
PRICE_SOURCES: Final = ("nordpool", "ha_nordpool", "entity")
FALLBACK_SOURCES: Final = ("none", "ha_nordpool", "entity")
PRICE_KINDS: Final = ("total", "spot")
PRICE_UNITS: Final = ("auto", "per_kwh", "per_mwh", "cents_per_kwh")
WEATHER_SOURCES: Final = ("open_meteo", "entity")
OM_MODELS: Final = ("best_match", "metno_seamless", "icon_seamless", "ecmwf_ifs025")
RADIATION_SOURCES: Final = ("open_meteo", "cloud_estimate", "none")
TARIFF_PRESETS: Final = ("day_night", "single", "top_n_days")
TARIFF_INTERVALS_MIN: Final = (60, 15)
LEASE_KINDS: Final = ("mqtt", "entity")
FINE_BLOCK_CHOICES_MIN: Final = (15, 30, 60)
NORDPOOL_AREAS: Final = (
    "EE", "LT", "LV", "AT", "BE", "FR", "GER", "NL", "PL", "DK1", "DK2", "FI",
    "NO1", "NO2", "NO3", "NO4", "NO5", "SE1", "SE2", "SE3", "SE4", "BG", "TEL", "SYS",
)  # fmt: skip
NORDPOOL_CURRENCIES: Final = ("BGN", "DKK", "EUR", "NOK", "PLN", "RON", "SEK")
CURRENCY_BY_COUNTRY: Final = {"SE": "SEK", "NO": "NOK", "DK": "DKK", "PL": "PLN"}  # else EUR
# VAT % by country, else 0. Non-SE values are best-effort; check your contract.
VAT_BY_COUNTRY: Final = {"SE": 25.0, "FI": 25.5, "NO": 25.0, "DK": 25.0}
LEASE_TOPIC_TEMPLATE: Final = "heatpump_planner/{entry_id}/heartbeat"


def _hms(minutes: int) -> str:
    """Minutes after midnight -> TimeSelector value "HH:MM:SS"."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}:00"


ALL_WEEKDAYS: Final = list(range(7))  # 0 = Monday
ALL_MONTHS: Final = list(range(1, 13))

# --- Option defaults. Keys absent here have no default (optional / suggested only). -------------------------
OPTION_DEFAULTS: Final[dict[str, Any]] = {
    CONF_NAME: "Heat pump planner",
    CONF_OFFSET_GAIN_HINT: d.CURVE_G,
    CONF_DESIGN_HEAT_KW: d.DESIGN_HEAT_KW,
    CONF_INDOOR_STALE_H: d.INDOOR_STALE_H,
    CONF_INDOOR_ADJUST: {},
    CONF_SUPPLY_KIND: "calculated",
    CONF_HW_ACTIVE_STATES: ["on", "hot_water", "dhw", "Varmvatten", "Hot water"],
    CONF_PRICE_SOURCE: "nordpool",
    CONF_PRICE_KIND: "total",
    CONF_PRICE_UNIT: "auto",
    CONF_FALLBACK_SOURCE: "none",
    CONF_FALLBACK_KIND: "total",
    CONF_FALLBACK_UNIT: "auto",
    CONF_VAT_PCT: 0.0,
    CONF_MARKUP_FIXED: 0.0,
    CONF_MARKUP_PCT: 0.0,
    CONF_ENERGY_TAX: 0.0,
    CONF_OTHER_ADDERS: 0.0,
    CONF_GRID_FEE_DAY: 0.0,
    CONF_GRID_FEE_NIGHT: 0.0,
    CONF_GRID_DAY_START: _hms(d.GRID_DAY_START_MIN),
    CONF_GRID_DAY_END: _hms(d.GRID_DAY_END_MIN),
    CONF_GRID_WINTER_MONTHS: [],
    CONF_GRID_WINTER_FACTOR: 1.0,
    CONF_GRID_FEE_ENTITY_INCLUDES_TAX: False,
    CONF_VAT_ON_NEGATIVE_SPOT: True,
    CONF_WEATHER_SOURCE: "open_meteo",
    CONF_OM_MODEL: "best_match",
    CONF_RADIATION_SOURCE: "open_meteo",
    CONF_DAY_TARGET: d.DAY_TARGET,
    CONF_COMFORT_MIN: d.DAY_TARGET - d.COMFORT_MIN_BELOW,
    CONF_QUIET_ENABLED: False,
    CONF_QUIET_START: _hms(d.QUIET_START_MIN),
    CONF_QUIET_END_WEEKDAY: _hms(d.QUIET_END_WEEKDAY_MIN),
    CONF_QUIET_END_WEEKEND: _hms(d.QUIET_END_WEEKEND_MIN),
    CONF_QUIET_SETBACK: d.QUIET_SETBACK,
    CONF_QUIET_FLOOR: d.DAY_TARGET - d.QUIET_FLOOR_BELOW,
    CONF_BAND_BELOW: d.BAND_BELOW,
    CONF_BAND_ABOVE: d.BAND_ABOVE,
    CONF_MORNING_RAMP_H: d.MORNING_RAMP_H,
    CONF_EARLY_START_EARLIEST: _hms(d.EARLY_START_EARLIEST_MIN),
    CONF_SUMMER_IDLE_TEMP: d.SUMMER_IDLE_TEMP,
    CONF_OFFSET_MIN: d.OFFSET_MIN,
    CONF_OFFSET_MAX: d.OFFSET_MAX,
    CONF_FALLBACK_OFFSET: d.FALLBACK_OFFSET,
    CONF_RELEASE_ON_LEAVE_LIVE: True,
    CONF_RESTORE_ON_STOP: True,
    CONF_MIN_WRITE_INTERVAL_MIN: d.MIN_WRITE_INTERVAL_S // 60,
    CONF_UP_PER_WRITE: d.UP_PER_WRITE,
    CONF_DOWN_PER_WRITE: d.DOWN_PER_WRITE,
    CONF_DAILY_WRITE_BUDGET: d.DAILY_WRITE_BUDGET,
    CONF_EXTERNAL_HOLD_MIN: d.EXTERNAL_HOLD_S // 60,
    CONF_USER_HOLD_MIN: d.USER_HOLD_S // 60,
    CONF_MAX_SUPPLY_C: d.MAX_SUPPLY_C,
    CONF_TARIFF_ENABLED: False,
    CONF_INTERVAL_MIN: 60,
    CONF_TARIFF_PRESET: "day_night",
    CONF_DAY_START: _hms(d.GRID_DAY_START_MIN),
    CONF_DAY_END: _hms(d.GRID_DAY_END_MIN),
    CONF_DAY_WEEKDAYS: ALL_WEEKDAYS,
    CONF_DAY_MONTHS: ALL_MONTHS,
    CONF_DAY_TOP_N: 1,
    CONF_DAY_DISTINCT_DAYS: False,
    CONF_DAY_WEIGHT: 1.0,
    CONF_NIGHT_ENABLED: True,
    CONF_NIGHT_START: _hms(d.GRID_DAY_END_MIN),
    CONF_NIGHT_END: _hms(d.GRID_DAY_START_MIN),
    CONF_NIGHT_WEEKDAYS: ALL_WEEKDAYS,
    CONF_NIGHT_MONTHS: ALL_MONTHS,
    CONF_NIGHT_TOP_N: 1,
    CONF_NIGHT_DISTINCT_DAYS: False,
    CONF_NIGHT_WEIGHT: 1.0,
    CONF_BASE_QUANTILE: d.BASE_QUANTILE,
    CONF_METER_MAX_KW: d.METER_MAX_KW,
    CONF_TARIFF_SUMMER_MONTHS: [],
    CONF_HW_DURATION_MIN: d.HW_DURATION_MIN,
    CONF_HW_START_BELOW_C: d.HW_START_BELOW_C,
    CONF_HW_MAX_PER_DAY: d.HW_MAX_PER_DAY,
    CONF_HW_MIN_GAP_H: d.HW_MIN_GAP_H,
    CONF_HW_MIN_SPREAD_PCT: round(d.HW_SPREAD_REL * 100),
    CONF_HW_RESPECT_QUIET: True,
    CONF_HW_AVOID_TARIFF_DAY: True,
    CONF_HW_KWH: d.HW_KWH,
    CONF_HW_TANK_L: d.HW_TANK_L,
    CONF_HW_NORMAL_START_C: d.HW_NORMAL_START_C,
    CONF_HW_NORMAL_STOP_C: d.HW_NORMAL_STOP_C,
    CONF_HW_LUX_STOP_C: d.HW_LUX_STOP_C,
    CONF_HW_BIG_DRAW_C: d.HW_BIG_DRAW_C,
    CONF_LOWER_ADJUST: {},
    CONF_LOWER_OPEN_SHARE_PCT: 0.0,
    CONF_LOWER_SP_MIN: d.LOWER_SP_MIN,
    CONF_LOWER_SP_MAX: d.LOWER_SP_MAX,
    CONF_LOWER_SP_STEP: d.LOWER_SP_STEP,
    CONF_LOWER_MIN_INTERVAL_MIN: d.LOWER_MIN_INTERVAL_MIN,
    CONF_LOWER_MAX_WRITES_DAY: d.LOWER_MAX_WRITES_DAY,
    CONF_LOWER_FALLBACK_SP: None,
    CONF_LOWER_BAND_BELOW: d.LOWER_BAND_BELOW,
    CONF_LOWER_BAND_ABOVE: d.LOWER_BAND_ABOVE,
    CONF_HEATER_NOMINAL_KW: None,
    CONF_HEATER_STEP_KW: d.HEATER_CAP_STEP_KW,
    CONF_HEATER_MIN_INTERVAL_MIN: d.HEATER_CAP_MIN_INTERVAL_MIN,
    CONF_HEATER_MAX_WRITES_DAY: d.HEATER_CAP_MAX_WRITES_DAY,
    CONF_HEATER_DM_PER_STEP: d.HEATER_DM_PER_STEP,
    CONF_HEATER_ALLOWANCE_MIN_KW: None,
    CONF_HEATER_NIGHT_UNCAPPED: False,
    CONF_HEATER_DAY_FIXED_KW: None,
    CONF_FIT_HOUR: _hms(d.FIT_TIME_MIN),
    CONF_PRIOR_TAU_H: d.PRIOR_TAU_H,
    CONF_LEASE_ENABLED: False,
    CONF_LEASE_KIND: "mqtt",
    CONF_DM_GUARD_MARGIN: d.DM_GUARD_MARGIN,
    CONF_HORIZON_H: d.HORIZON_H,
    CONF_FINE_ZONE_H: d.FINE_ZONE_H,
    CONF_FINE_BLOCK_MIN: d.FINE_BLOCK_MIN,
    CONF_SWITCH_COST_KWH: d.SWITCH_KWH,
    CONF_SWITCH_COST_PER_STEP_KWH: d.SWITCH_STEP_KWH,
    CONF_ROBUST_CHECK: True,
    **{key: DEFAULT_RULES[name].max_age_s / 60 for name, key in STALE_OPTION_KEYS.items()},
}

# Price-model defaults overriding OPTION_DEFAULTS when the Nord Pool area is SE1–SE4.
SE_PRICE_MODEL_DEFAULTS: Final[dict[str, Any]] = {
    CONF_VAT_PCT: VAT_BY_COUNTRY["SE"],
    CONF_ENERGY_TAX: 0.45,
    CONF_GRID_WINTER_MONTHS: [11, 12, 1, 2, 3],
    CONF_GRID_FEE_ENTITY_INCLUDES_TAX: True,
}

# --- Runtime settings: entity keys, persisted in PlannerStore["settings"] ----------------------------------
SETTING_COMFORT_TARGET: Final = "comfort_target"
SETTING_COMFORT_MIN: Final = "comfort_min"
SETTING_FLEXIBILITY: Final = "flexibility"
SETTING_MAX_AUTHORITY: Final = "max_authority"
SETTING_QUIET_NIGHT: Final = "quiet_night"  # v0.4.5: the night settings (target, band, floor) only
SETTING_NIGHT_QUIET: Final = "night_quiet"  # v0.4.5: quiet night (no boosting), split off "quiet_night"
SETTING_QUIET_NO_BOOST: Final = "quiet_no_boost"
SETTING_QUIET_SETBACK: Final = "quiet_setback"
SETTING_QUIET_FLOOR: Final = "quiet_floor"
SETTING_QUIET_START: Final = "quiet_start"
SETTING_QUIET_END_WEEKDAY: Final = "quiet_end_weekday"
SETTING_QUIET_END_WEEKEND: Final = "quiet_end_weekend"
SETTING_HW_BOOST_ENABLED: Final = (
    "hw_boost_enabled"  # retired in v0.4.8 (the hw_control select); migration only
)
SETTING_TARIFF_ACTIVE: Final = "tariff_active"
SETTING_LOWER_TARGET: Final = "lower_comfort_target"  # v0.4; seeded from the (upper) comfort target
SETTING_HEATER_THRESHOLD: Final = "heater_peak_threshold"  # v0.4.2 "Effekttak" (kW); None = this month's peak

# Settings without an option seed; the others are seeded from the options above.
SETTING_DEFAULTS: Final[dict[str, Any]] = {
    SETTING_FLEXIBILITY: d.FLEXIBILITY,
    SETTING_MAX_AUTHORITY: d.MAX_AUTHORITY,
    SETTING_QUIET_NO_BOOST: True,
    SETTING_NIGHT_QUIET: False,  # v0.4.5; an upgrade starts it at the night settings' state (storage)
    SETTING_TARIFF_ACTIVE: True,
}
DEFAULT_MODE: Final = Mode.SHADOW
DEFAULT_LOWER_MODE: Final = Mode.SHADOW  # v0.4 floor-heating control (select), independent of the mode
DEFAULT_HEATER_MODE: Final = Mode.SHADOW  # v0.4.2 heater control (select), independent of the mode
DEFAULT_HW_MODE: Final = Mode.SHADOW  # v0.4.8 hot-water control (select), independent of the mode


LOWER_ENTITY_KEYS: Final = frozenset(
    {"lower_comfort_target", "lower_control", "lower_setpoint", "lower_temperature"}
)


HEATER_ENTITY_KEYS: Final = frozenset(
    {"heater_control", "heater_peak_threshold", "heater_cap", "heater_cap_reason"}
)


def heater_configured(options: dict[str, Any] | Any) -> bool:
    """v0.4.2: the heater max-power output is configured."""
    return bool(options.get(CONF_HEATER_CAP_ENTITY))


HW_ENTITY_KEYS: Final = frozenset({"hw_control"})
RETIRED_ENTITY_KEYS: Final = frozenset({"hw_boost_enabled"})  # v0.4.8: the hot-water boosting switch


def hw_control_configured(options: dict[str, Any] | Any) -> bool:
    """v0.4.8: the hot-water control select exists (hot-water learning or a boost output is configured)."""
    return bool(options.get(CONF_HW_ACTIVE_ENTITY) or options.get(CONF_HW_OUTPUT_ENTITY))


def lower_configured(options: dict[str, Any] | Any) -> bool:
    """v0.4: a lower zone is configured (at least one lower-zone room sensor)."""
    return bool(options.get(CONF_LOWER_ENTITIES))

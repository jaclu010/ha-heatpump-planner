"""Input health: staleness and plausibility rules, MQTT-blank and zero-blank filters."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .defaults import (
    BLANK_TOLERANCE_S,
    CONSTANT_IDLE_KW,
    CONSTANT_MAX_H,
    CURVE_CLAMP_MARGIN,
    HEALTH_RULES,
    HEATING_SETTLE_S,
    ZERO_BLANK_PREV_KW,
)
from .types import HOUR_S, Health

BLANK_STATES = frozenset({"unavailable", "unknown"})
_TRUE_STRINGS = frozenset({"on", "true", "yes"})
_IDLE_AT_REST = frozenset({"power", "compressor", "aux", "freq"})  # an idle reading may hold for weeks
_WHILE_HEATING = frozenset({"supply", "dm"})  # only move while the pump heats the house


@dataclass(frozen=True)
class HealthRule:
    max_age_s: float | None  # None = never stale by age
    lo: float
    hi: float
    blank_tolerance_s: float = BLANK_TOLERANCE_S


DEFAULT_RULES: dict[str, HealthRule] = {
    name: HealthRule(max_age, lo, hi) for name, (max_age, lo, hi) in HEALTH_RULES.items()
}


def evaluate(value: float | None, age_s: float | None, rule: HealthRule) -> Health:
    """MISSING (None/NaN), then STALE (older than max_age_s), then IMPLAUSIBLE (outside [lo, hi]), else OK."""
    if value is None or math.isnan(value):
        return Health.MISSING
    if rule.max_age_s is not None and age_s is not None and age_s > rule.max_age_s:
        return Health.STALE
    if not rule.lo <= value <= rule.hi:
        return Health.IMPLAUSIBLE
    return Health.OK


def effective_age(own_s: float, source_s: float | None, constant_max_s: float | None) -> float:
    """Age that staleness is judged on.

    `own_s` is the time since the entity's own last report, `source_s` the time since the newest report of any
    sensor of the same source (device), None when unknown. A value that holds steady while its source keeps
    reporting is current, so the younger of the two counts; once the value has not changed for longer than
    `constant_max_s` (None = no limit, see `constant_max_s()`) the own age counts again, so a register that
    stopped updating on a live source still goes stale. A silent source makes both ages grow.
    """
    if source_s is None or (constant_max_s is not None and own_s > constant_max_s):
        return own_s
    return min(own_s, source_s)


def space_heating(compressor_kw: float | None, hw_off_s: float | None, outdoor_c: float | None,
                  summer_idle_c: float) -> bool:  # fmt: skip
    """The pump visibly heats the house: the compressor runs, hot water has been off for HEATING_SETTLE_S and
    it is colder than the summer-idle temperature. Degree minutes and the calculated supply move all the time
    then; a blocked heating season (summer, a hot-water run, cooling) may hold them still for weeks. None
    (unknown) never counts as heating."""
    return (
        compressor_kw is not None
        and compressor_kw > CONSTANT_IDLE_KW
        and hw_off_s is not None
        and hw_off_s >= HEATING_SETTLE_S
        and outdoor_c is not None
        and outdoor_c < summer_idle_c
    )


def constant_max_s(name: str, value: float | None, *, heating: bool, supply_clamps: tuple[float, float]
                   ) -> float | None:  # fmt: skip
    """Longest unchanged spell (s) of a sourced input on a live source before its own age counts again
    (CONSTANT_MAX_H); None = no limit. A value at rest has none: power inputs at or below CONSTANT_IDLE_KW, a
    supply within CURVE_CLAMP_MARGIN of `supply_clamps` (ts_min, ts_max), and supply and degree minutes while the
    pump is not `heating` (space_heating)."""
    hours = CONSTANT_MAX_H.get(name)
    if hours is None or value is None:
        return None
    if name in _IDLE_AT_REST and value <= CONSTANT_IDLE_KW:
        return None
    if name in _WHILE_HEATING and not heating:
        return None
    lo, hi = supply_clamps
    if name == "supply" and not lo + CURVE_CLAMP_MARGIN < value < hi - CURVE_CLAMP_MARGIN:
        return None
    return hours * HOUR_S


def is_blank_state(state: str | None) -> bool:
    """True for HA's unavailable/unknown states (and a missing state)."""
    return state is None or state in BLANK_STATES


def hold_through_blank(last_value: float | None, blank_s: float, rule: HealthRule) -> float | None:
    """Value to use during an unavailable/unknown spell: the last value while the spell is short, else None."""
    return last_value if blank_s < rule.blank_tolerance_s else None


def is_zero_blank(prev_kw: float | None, value_kw: float, held_s: float) -> bool:
    """True if value == 0, prev > 0.3 kW and the zero has lasted < 120 s (MQTT reload artefact)."""
    return (
        value_kw == 0 and prev_kw is not None and prev_kw > ZERO_BLANK_PREV_KW and held_s < BLANK_TOLERANCE_S
    )


def validity_ok(attributes: Mapping[str, Any], attribute: str | None) -> bool:
    """Validity-attribute gate: no attribute configured, or it exists, is truthy and > 0."""
    if not attribute:
        return True
    raw = attributes.get(attribute)
    if raw is None or isinstance(raw, bool):
        return bool(raw)
    try:
        return float(raw) > 0
    except (TypeError, ValueError):
        return str(raw).strip().lower() in _TRUE_STRINGS

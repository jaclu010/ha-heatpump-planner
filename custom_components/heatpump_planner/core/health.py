"""Input health: staleness and plausibility rules, MQTT-blank and zero-blank filters."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .defaults import BLANK_TOLERANCE_S, HEALTH_RULES, ZERO_BLANK_PREV_KW
from .types import Health

BLANK_STATES = frozenset({"unavailable", "unknown"})
_TRUE_STRINGS = frozenset({"on", "true", "yes"})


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

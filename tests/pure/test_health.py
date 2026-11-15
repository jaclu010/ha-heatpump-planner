"""Input health rules: staleness, plausibility, blank tolerance, zero-blank, validity attribute."""

from __future__ import annotations

import math

import pytest

from custom_components.heatpump_planner.core.defaults import HEALTH_RULES
from custom_components.heatpump_planner.core.health import (
    DEFAULT_RULES,
    HealthRule,
    evaluate,
    hold_through_blank,
    is_blank_state,
    is_zero_blank,
    validity_ok,
)
from custom_components.heatpump_planner.core.types import Health

RULE = HealthRule(max_age_s=1800, lo=10.0, hi=80.0)


@pytest.mark.parametrize(
    ("value", "age", "expected"),
    [
        (35.0, 60, Health.OK),
        (35.0, None, Health.OK),
        (35.0, 1800, Health.OK),
        (35.0, 1801, Health.STALE),
        (None, 60, Health.MISSING),
        (math.nan, 60, Health.MISSING),
        (9.9, 60, Health.IMPLAUSIBLE),
        (80.1, 60, Health.IMPLAUSIBLE),
        (10.0, 60, Health.OK),
        (80.0, 60, Health.OK),
        (100.0, 5000, Health.STALE),  # stale wins over implausible
    ],
)
def test_evaluate(value: float | None, age: float | None, expected: Health) -> None:
    assert evaluate(value, age, RULE) is expected


def test_no_max_age_never_stale() -> None:
    assert evaluate(1.0, 1e9, HealthRule(None, 0.0, 2.0)) is Health.OK


def test_default_rules_match_spec_table() -> None:
    assert set(DEFAULT_RULES) == set(HEALTH_RULES)
    assert DEFAULT_RULES["indoor"] == HealthRule(24 * 3600, 5.0, 35.0, 120)
    assert DEFAULT_RULES["outdoor"].max_age_s == 1800
    assert DEFAULT_RULES["meter"].max_age_s == 300
    assert evaluate(-650.0, 60, DEFAULT_RULES["dm"]) is Health.OK
    assert evaluate(-6000.0, 60, DEFAULT_RULES["dm"]) is Health.IMPLAUSIBLE
    assert evaluate(-3.0, 10**6, DEFAULT_RULES["output"]) is Health.OK
    assert evaluate(5.0, 7 * 3600, DEFAULT_RULES["weather_t"]) is Health.STALE
    assert all(r.blank_tolerance_s == 120 for r in DEFAULT_RULES.values())


@pytest.mark.parametrize("state", ["unavailable", "unknown", None])
def test_blank_states(state: str | None) -> None:
    assert is_blank_state(state)


@pytest.mark.parametrize("state", ["0", "21.5", "on", "Unavailable"])
def test_not_blank_states(state: str) -> None:
    assert not is_blank_state(state)


def test_blank_tolerance_holds_last_value() -> None:
    assert hold_through_blank(21.5, 0, RULE) == 21.5
    assert hold_through_blank(21.5, 119.9, RULE) == 21.5
    assert hold_through_blank(21.5, 120, RULE) is None
    assert hold_through_blank(None, 10, RULE) is None
    assert hold_through_blank(21.5, 200, HealthRule(None, 0, 1, blank_tolerance_s=300)) == 21.5


@pytest.mark.parametrize(
    ("prev", "value", "held", "expected"),
    [
        (1.2, 0.0, 30, True),
        (1.2, 0.0, 119, True),
        (1.2, 0.0, 120, False),  # a lasting zero is real
        (0.3, 0.0, 30, False),  # previous at the threshold is not "> 0.3"
        (0.31, 0.0, 30, True),
        (None, 0.0, 30, False),
        (1.2, 0.05, 30, False),  # only exactly zero
        (1.2, 1.1, 30, False),
    ],
)
def test_zero_blank(prev: float | None, value: float, held: float, expected: bool) -> None:
    assert is_zero_blank(prev, value, held) is expected


@pytest.mark.parametrize(
    ("attrs", "expected"),
    [
        ({"valid": 1}, True),
        ({"valid": 2.5}, True),
        ({"valid": "1"}, True),
        ({"valid": "on"}, True),
        ({"valid": "True"}, True),
        ({"valid": True}, True),
        ({"valid": 0}, False),
        ({"valid": "0"}, False),
        ({"valid": -1}, False),
        ({"valid": False}, False),
        ({"valid": "off"}, False),
        ({"valid": ""}, False),
        ({"valid": None}, False),
        ({}, False),
    ],
)
def test_validity_attribute(attrs: dict, expected: bool) -> None:
    assert validity_ok(attrs, "valid") is expected


def test_validity_attribute_not_configured() -> None:
    assert validity_ok({}, None)
    assert validity_ok({"valid": 0}, "")

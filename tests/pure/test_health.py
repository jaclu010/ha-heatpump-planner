"""Input health rules: staleness, source liveness, plausibility, blank tolerance, zero-blank, validity."""

from __future__ import annotations

import math

import pytest

from custom_components.heatpump_planner.core.defaults import (
    CONSTANT_MAX_H,
    CURVE_TS_MAX,
    CURVE_TS_MIN,
    FLATLINE_H,
    HEALTH_RULES,
)
from custom_components.heatpump_planner.core.health import (
    DEFAULT_RULES,
    HealthRule,
    constant_max_s,
    effective_age,
    evaluate,
    hold_through_blank,
    is_blank_state,
    is_zero_blank,
    space_heating,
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


H = 3600.0


@pytest.mark.parametrize(
    ("own", "source", "cap", "expected"),
    [
        (3 * H, 40.0, None, 40.0),  # heater at 0 kW for 3 h, device reported 40 s ago: current
        (3 * H, 40.0, 24 * H, 40.0),
        (3 * H, None, None, 3 * H),  # no known source: own age
        (H, H, None, H),  # the whole device silent for an hour: both ages grow
        (30.0, 600.0, None, 30.0),  # a fresh own report beats an older source
        (25 * H, 40.0, 24 * H, 25 * H),  # unchanged past the cap on a live device: a frozen register
        (24 * H, 40.0, 24 * H, 40.0),  # at the cap still current
        (30 * 24 * H, 40.0, None, 40.0),  # no cap: may hold for weeks (heater off all summer)
    ],
)
def test_effective_age(own: float, source: float | None, cap: float | None, expected: float) -> None:
    assert effective_age(own, source, cap) == expected


CLAMPS = (CURVE_TS_MIN, CURVE_TS_MAX)


def _cap(name: str, value: float | None, heating: bool = True) -> float | None:
    return constant_max_s(name, value, heating=heating, supply_clamps=CLAMPS)


def test_constant_caps_table() -> None:
    """Values that always move get a few hours (real NIBE data held them under about 3 h); counters and power
    a day; a fixed max frequency never. Indoor and output keep their own rules."""
    assert set(CONSTANT_MAX_H) < set(HEALTH_RULES) and {"indoor", "output"}.isdisjoint(CONSTANT_MAX_H)
    for name in ("outdoor", "hw_temp", "adjacent", "dm"):
        assert CONSTANT_MAX_H[name] == 6.0, name
    assert CONSTANT_MAX_H["supply"] == CONSTANT_MAX_H["aux"] == 12.0
    for name in ("power", "compressor", "meter"):
        assert CONSTANT_MAX_H[name] == FLATLINE_H, name
    assert CONSTANT_MAX_H["max_freq"] is None
    # the cap never undercuts a stale threshold: a value is stale by its own age only after both
    for name, hours in CONSTANT_MAX_H.items():
        max_age = HEALTH_RULES[name][0]
        assert hours is None or max_age is None or hours * H >= max_age
    # 3 h of an idle heater on a live source is OK; the same with the source silent 1 h is STALE
    aux = DEFAULT_RULES["aux"]
    assert evaluate(0.0, effective_age(3 * H, 45.0, _cap("aux", 0.0)), aux) is Health.OK
    assert evaluate(0.0, effective_age(3 * H, H, _cap("aux", 0.0)), aux) is Health.STALE
    # a frozen outdoor register on a live device: OK for 6 h (v0.1.1 first draft: 24 h), then STALE
    out = DEFAULT_RULES["outdoor"]
    assert evaluate(2.0, effective_age(5.9 * H, 45.0, _cap("outdoor", 2.0)), out) is Health.OK
    assert evaluate(2.0, effective_age(6.1 * H, 45.0, _cap("outdoor", 2.0)), out) is Health.STALE
    # the learned curve's clamps replace the prior's
    assert constant_max_s("supply", 26.0, heating=True, supply_clamps=(25.9, 45.0)) is None


@pytest.mark.parametrize(
    ("name", "value", "heating", "hours"),
    [
        ("outdoor", 2.0, False, 6.0),  # always moves, heating or not
        ("hw_temp", 50.4, False, 6.0),
        ("max_freq", 97.0, True, None),  # constant by nature
        ("aux", 0.0, True, None),  # heater off all season
        ("aux", 0.1, True, None),  # HEATER_ON_AUX_KW: not running
        ("aux", 3.0, True, 12.0),  # a heater frozen at 3 kW would block every increase
        ("compressor", 0.0, True, None),  # compressor off for days in summer
        ("compressor", 0.38, False, 24.0),
        ("power", 0.05, True, None),
        ("power", 0.59, True, 24.0),
        ("dm", -200.0, True, 6.0),  # DM moves every minute while the pump heats the house
        ("dm", -200.0, False, None),  # heating blocked: DM may sit still for weeks
        ("supply", 30.0, True, 12.0),
        ("supply", 30.0, False, None),  # summer, hot water, cooling
        ("supply", CURVE_TS_MIN + 0.2, True, None),  # clamped at its minimum
        ("supply", CURVE_TS_MAX - 0.2, True, None),  # clamped at its maximum in a cold spell
        ("supply", CURVE_TS_MIN + 0.4, True, 12.0),
        ("outdoor", None, True, None),
    ],
)
def test_constant_max_s(name: str, value: float | None, heating: bool, hours: float | None) -> None:
    assert _cap(name, value, heating) == (None if hours is None else hours * H)


@pytest.mark.parametrize(
    ("compressor", "hw_off", "outdoor", "expected"),
    [
        (0.4, 3600.0, 2.0, True),
        (0.4, 900.0, 15.9, True),
        (0.05, 3600.0, 2.0, False),  # compressor idle
        (None, 3600.0, 2.0, False),  # compressor unknown or stale
        (0.4, None, 2.0, False),  # hot water running or unknown
        (0.4, 600.0, 2.0, False),  # hot water just ended: the compressor may still be on it
        (0.4, 3600.0, 16.0, False),  # summer idle (cooling, a warm day)
        (0.4, 3600.0, None, False),
    ],
)
def test_space_heating(compressor: float | None, hw_off: float | None, outdoor: float | None, expected: bool
                       ) -> None:  # fmt: skip
    assert space_heating(compressor, hw_off, outdoor, 16.0) is expected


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

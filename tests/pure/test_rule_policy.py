"""Rule policy table."""

from __future__ import annotations

import pytest

from custom_components.heatpump_planner.core.rule_policy import prices_known_h, rule_offset
from custom_components.heatpump_planner.core.types import Reason

from .plan_inputs import inputs

N = 160
CHEAP_NOW = [0.2] + [1.0 + (i % 8) * 0.1 for i in range(N - 1)]
DEAR_NOW = [3.0] + [1.0 + (i % 8) * 0.1 for i in range(N - 1)]
MID_NOW = [1.35] + [1.0 + (i % 8) * 0.1 for i in range(N - 1)]


def rule(price_values, t_in: float = 20.0, *, known: bool = True, hours: float = 24.0, base: int = 0,
         quiet: bool = False, **settings):  # fmt: skip
    comfort_kw = {"quiet": [quiet] * N, "lower": 18.5 if quiet else 19.7}
    inp = inputs(price_values=price_values, t_in=t_in, comfort_kw=comfort_kw, settings=settings or None)
    return rule_offset(inp, base, known, hours)


@pytest.mark.parametrize(
    ("case", "kwargs", "expected"),
    [
        ("cheap_preheat", {"price_values": CHEAP_NOW}, (1, Reason.PREHEAT_CHEAP)),
        ("dear_coast", {"price_values": DEAR_NOW}, (-1, Reason.COAST_EXPENSIVE)),
        ("mid_hold", {"price_values": MID_NOW}, (0, Reason.HOLD_TARGET)),
        ("i_term_cold", {"price_values": MID_NOW, "t_in": 19.0}, (1, Reason.RECOVER_BELOW_BAND)),
        ("indoor_unknown_dear", {"price_values": DEAR_NOW, "known": False}, (0, Reason.INDOOR_UNKNOWN)),
        ("indoor_unknown_cheap", {"price_values": CHEAP_NOW, "known": False}, (1, Reason.INDOOR_UNKNOWN)),
        ("short_prices", {"price_values": CHEAP_NOW, "hours": 0.5}, (0, Reason.PRICES_SHORT)),
        ("short_prices_still_priced", {"price_values": DEAR_NOW, "hours": 3.0}, (-1, Reason.PRICES_SHORT)),
        ("cold_never_below_base", {"price_values": DEAR_NOW, "t_in": 19.6}, (0, Reason.RECOVER_BELOW_BAND)),
        ("floor_recovery", {"price_values": DEAR_NOW, "t_in": 18.0}, (2, Reason.FLOOR_PROTECT)),
        (
            "floor_recovery_auth1",
            {"price_values": DEAR_NOW, "t_in": 18.0, "authority": 1},
            (1, Reason.FLOOR_PROTECT),
        ),
        ("quiet_no_boost", {"price_values": CHEAP_NOW, "quiet": True, "t_in": 18.8}, (0, Reason.QUIET_NIGHT)),
        (
            "quiet_below_floor",
            {"price_values": CHEAP_NOW, "quiet": True, "t_in": 18.4},
            (2, Reason.FLOOR_PROTECT),
        ),
        ("quiet_no_coast", {"price_values": DEAR_NOW, "quiet": True, "t_in": 19.0}, (0, Reason.QUIET_NIGHT)),
        # at the limit the cheap step is cancelled: not labelled pre-heat any more (v0.2 honest reasons)
        ("clamped_to_range", {"price_values": CHEAP_NOW, "base": 3, "t_in": 19.8}, (3, Reason.HOLD_TARGET)),
    ],
)
def test_rule_table(case: str, kwargs: dict, expected: tuple[int, Reason]) -> None:
    assert rule(**kwargs) == expected, case


def test_never_below_base_without_indoor() -> None:
    for pv in (CHEAP_NOW, DEAR_NOW, MID_NOW):
        for hours in (0.0, 3.0, 24.0):
            assert rule(pv, t_in=25.0, known=False, hours=hours, base=1)[0] >= 1


def test_prices_known_h() -> None:
    inp = inputs()
    assert prices_known_h(inp) == pytest.approx((inp.prices.known_until - inp.now) / 3600)

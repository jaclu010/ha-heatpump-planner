"""core.price_model: grid fee on totals, source comparison on the coarsest resolution, and the persisted
PriceCheck state machine behind price_source_error."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heatpump_planner.core.price_model import (
    DISAGREE_HOLD_S,
    DISAGREE_TOL,
    PriceCheck,
    PriceModel,
    SourceComparison,
    compare_sources,
    compose_total,
    preset_rules,
    source_disagreement,
    to_total,
)
from custom_components.heatpump_planner.core.types import ProviderStatus, RawPrice
from tests.fixtures import load_json

TZ = "Europe/Stockholm"
STO = ZoneInfo(TZ)
H = 3600
Q = 900
FIX = load_json("price/se3_2026-11-27.json")
T0 = FIX["t0"]  # 2026-11-27 00:00 CET


def model(**changes) -> PriceModel:
    """The fixture's composition: 25 % VAT, 0.0998 markup, tax 0.45, grid 0.18 (06–23) / 0.09, all year."""
    base = {
        "vat_pct": 25.0,
        "markup_pct": 0.0,
        "markup_fixed": 0.0998,
        "energy_tax": 0.45,
        "other_adders": 0.0,
        "grid_fee_default": 0.0,
        "grid_fee_rules": preset_rules(0.18, 0.09, 6 * 60, 23 * 60, frozenset(), 1.0),
        "vat_on_negative_spot": True,
    }
    return PriceModel(**{**base, **changes})


def quarters(start: int, values: list[float]) -> list[RawPrice]:
    return [RawPrice(start + i * Q, start + (i + 1) * Q, v) for i, v in enumerate(values)]


def hourly_means(start: int, values: list[float]) -> list[RawPrice]:
    """What an hourly source (e.g. a Tibber-derived list) shows for the same quarter-hour prices."""
    return [RawPrice(start + h * H, start + (h + 1) * H, sum(values[4 * h : 4 * h + 4]) / 4)
            for h in range(len(values) // 4)]  # fmt: skip


def local(h: int, m: int = 0) -> int:
    return int(datetime(2026, 11, 27, h, m, tzinfo=STO).timestamp())


# --- grid fee on totals ---------------------------------------------------------------------------------------


def test_total_gets_no_grid_fee_beside_a_spot_source() -> None:
    day, night = local(12, 30), local(23, 30)
    spot_setup = model(grid_on_total=False)
    assert to_total(5.4265, "total", day, TZ, spot_setup) == 5.4265
    assert compose_total(3.73747, day, TZ, spot_setup) == pytest.approx(5.4266, abs=1e-4)
    total_only = model()  # grid_on_total defaults to True: the grid fee was entered for the totals
    assert to_total(4.7965, "total", day, TZ, total_only) == pytest.approx(4.9765)
    assert to_total(4.7965, "total", night, TZ, total_only) == pytest.approx(4.8865)


# --- the 2026-11-27 fixture (regression of the recurring repair) -------------------------------------------------


@pytest.mark.parametrize("i", range(96))
def test_fixture_sources_agree_with_the_fix(i: int) -> None:
    primary, fallback = quarters(T0, FIX["spot"]), quarters(T0, FIX["total"])
    now = T0 + i * Q + 20  # every quarter tick of the day
    diff = source_disagreement(primary, fallback, "spot", "total", model(grid_on_total=False), TZ, now, 36)
    assert diff is not None and diff <= 0.0002


def test_fixture_double_fee_regression_guard() -> None:
    """With the grid fee added to the total list as well (the v0.1 bug) it reads 0.18 by day and 0.09 at night."""
    primary, fallback = quarters(T0, FIX["spot"]), quarters(T0, FIX["total"])
    m = model(grid_on_total=True)
    meds = [
        source_disagreement(primary, fallback, "spot", "total", m, TZ, T0 + i * Q + 20, 36) for i in range(96)
    ]
    assert all(d is not None and d > DISAGREE_TOL for d in meds)
    assert meds[50] == pytest.approx(0.18, abs=1e-3)  # 11:30 UTC
    assert meds[93] == pytest.approx(0.09, abs=1e-3)  # only night slots left
    cmp = compare_sources(primary, fallback, "spot", "total", m, TZ, local(12, 30) + 20, 36)
    assert cmp is not None and cmp.signed_median == pytest.approx(0.18, abs=1e-3)
    assert cmp.fee_median == pytest.approx(0.18)
    check = PriceCheck()
    check.observe_diff(local(12, 30), cmp)
    assert check.double_fee()


# --- coarsest common resolution ---------------------------------------------------------------------------------


def test_hourly_fallback_against_quarter_primary_is_not_flagged() -> None:
    totals = FIX["total"]
    primary, fallback = quarters(T0, totals), hourly_means(T0, totals)
    now = local(8, 15) + 20  # mid-hour: the partial first hour is left out
    cmp = compare_sources(primary, fallback, "total", "total", None, TZ, now, 36)
    assert cmp is not None and cmp.step_s == H
    assert cmp.abs_median == pytest.approx(0.0, abs=1e-9)
    assert cmp.n == (T0 + 96 * Q - (local(9))) // H  # whole hours from 09:00 to the end of the day
    # held over its quarters, the same hourly list would differ by far more than the tolerance
    held = sorted(abs(fallback[i // 4].value - v) for i, v in enumerate(totals) if T0 + i * Q >= now - 20)
    assert held[len(held) // 2] > DISAGREE_TOL


def test_hourly_primary_against_quarter_fallback_both_ways() -> None:
    totals = FIX["total"]
    a = compare_sources(hourly_means(T0, totals), quarters(T0, totals), "total", "total", None, TZ, T0, 36)
    b = compare_sources(quarters(T0, totals), quarters(T0, [v + 0.05 for v in totals]), "total", "total", None,
                        TZ, T0, 36)  # fmt: skip
    assert a is not None and a.step_s == H and a.n == 24 and a.abs_median == pytest.approx(0.0, abs=1e-9)
    assert b is not None and b.step_s == Q and b.n == 96 and b.signed_median == pytest.approx(0.05)
    assert b.fee_median is None  # no model


def test_hour_needs_both_sources_complete() -> None:
    primary = quarters(T0, [1.0] * 6)  # 00:00–01:30
    fallback = hourly_means(T0, [1.0] * 8)  # 00:00–02:00
    cmp = compare_sources(primary, fallback, "total", "total", None, TZ, T0, 36)
    assert cmp is not None and cmp.n == 1  # the half-covered second hour is skipped
    assert compare_sources(primary[:3], fallback, "total", "total", None, TZ, T0, 36) is None


# --- PriceCheck: disagreement ------------------------------------------------------------------------------------


def comparison(diff: float, fee: float | None = 0.18) -> SourceComparison:
    return SourceComparison(abs(diff), diff, fee, 96, Q)


NOW = T0 + 13 * H


def test_raises_after_24_h_of_disagreement() -> None:
    check = PriceCheck()
    check.observe_diff(NOW, comparison(0.18))
    assert check.since == NOW and not check.disagreeing(NOW)
    check.observe_diff(NOW + DISAGREE_HOLD_S - Q, comparison(0.18))
    assert not check.disagreeing(NOW + DISAGREE_HOLD_S - Q)
    check.observe_diff(NOW + DISAGREE_HOLD_S, comparison(0.18))
    assert check.disagreeing(NOW + DISAGREE_HOLD_S)
    assert check.diff == 0.18 and check.fee == 0.18 and check.double_fee()


def test_no_overlap_holds_the_state() -> None:
    check = PriceCheck(since=NOW - 25 * H, diff=0.18, fee=0.18)
    check.observe_diff(NOW, None)
    assert check.disagreeing(NOW) and check.diff == 0.18
    quiet = PriceCheck()
    quiet.observe_diff(NOW, None)
    assert quiet.since is None and quiet.diff is None


def test_hysteresis_band_neither_raises_nor_clears() -> None:
    fresh = PriceCheck()
    for k in range(200):
        fresh.observe_diff(NOW + k * Q, comparison(0.015))
    assert fresh.since is None
    raised = PriceCheck(since=NOW - 25 * H)
    for k in range(40):  # 10 h in the band
        raised.observe_diff(NOW + k * Q, comparison(-0.015))
    assert raised.disagreeing(NOW + 39 * Q)


def test_band_before_raising_restarts_the_clock() -> None:
    """One tick above 0.02, then a lasting 0.015: never raised (the repair says "above 0.02 for 24 h")."""
    check = PriceCheck()
    check.observe_diff(NOW, comparison(0.03))
    for k in range(1, 120):
        check.observe_diff(NOW + k * Q, comparison(0.015))
    assert check.since is None and not check.disagreeing(NOW + 119 * Q)


def test_two_hours_in_a_row_at_or_below_001_clear() -> None:
    check = PriceCheck(since=NOW - 25 * H)
    check.observe_diff(NOW, comparison(0.01))
    check.observe_diff(NOW + H, comparison(-0.005))
    assert check.disagreeing(NOW + H)
    check.observe_diff(NOW + H + Q, comparison(0.015))  # back in the band: the agreement clock restarts
    check.observe_diff(NOW + 2 * H, comparison(0.0))
    assert check.disagreeing(NOW + 2 * H)
    check.observe_diff(NOW + 3 * H + Q, comparison(0.0))
    assert check.disagreeing(NOW + 3 * H + Q)
    check.observe_diff(NOW + 4 * H, comparison(0.0))
    assert check.since is None and not check.disagreeing(NOW + 4 * H)


def test_new_disagreement_after_agreement_restarts_the_clock() -> None:
    check = PriceCheck(since=NOW - 20 * H)
    check.observe_diff(NOW, comparison(0.05))
    assert check.since == NOW - 20 * H  # still the same episode
    check.observe_diff(NOW + Q, comparison(0.0))
    check.observe_diff(NOW + 3 * H, comparison(0.0))
    check.observe_diff(NOW + 3 * H + Q, comparison(0.05))
    assert check.since == NOW + 3 * H + Q


def test_double_fee_hint() -> None:
    assert PriceCheck(diff=-0.176, fee=0.18).double_fee()  # missing from one source looks the same
    assert not PriceCheck(diff=0.17, fee=0.18).double_fee()
    assert not PriceCheck(diff=0.003, fee=0.0).double_fee()  # no grid fee: nothing to count twice
    assert not PriceCheck(diff=0.18, fee=None).double_fee()


def test_reset_forgets_everything() -> None:
    check = PriceCheck(cfg="a", since=1, agree_since=2, diff=0.1, fee=0.1, last_ok={"primary": 3},
                       errors={"primary": "x"})  # fmt: skip
    check.reset("b")
    assert check == PriceCheck(cfg="b")


# --- PriceCheck: failing sources ---------------------------------------------------------------------------------


def status(ok: bool, error: str | None = None, attempt: int | None = 1) -> ProviderStatus:
    return ProviderStatus(ok=ok, last_success=None, last_attempt=attempt, last_error=error, next_attempt=None,
                          horizon_end=None)  # fmt: skip


SIX_H = 6 * H


def test_failing_after_six_hours_since_last_success() -> None:
    check, started = PriceCheck(), NOW - DISAGREE_HOLD_S
    check.observe_sources(NOW, {"primary": status(True), "fallback": status(True)}, started)
    for k in range(1, 26):
        check.observe_sources(
            NOW + k * Q, {"primary": status(False, "http_503"), "fallback": status(True)}, started
        )
    assert check.failing(NOW + 24 * Q, SIX_H) is None  # exactly 6 h: not yet
    assert check.failing(NOW + 25 * Q, SIX_H) == "primary"
    assert check.errors == {"primary": "http_503"}
    check.observe_sources(NOW + 26 * Q, {"primary": status(True), "fallback": status(True)}, started)
    assert check.failing(NOW + 26 * Q, SIX_H) is None and not check.errors


def test_failure_clock_survives_a_reload() -> None:
    check = PriceCheck(last_ok={"fallback": NOW - 7 * H}, errors={"fallback": "entity_missing"})
    restored = PriceCheck.from_dict(check.to_dict())
    started = NOW - 60
    # a provider created by the reload reports ok before it has tried: no evidence, the failure holds
    restored.observe_sources(NOW, {"primary": status(True), "fallback": status(True, attempt=None)}, started)
    assert restored.failing(NOW, SIX_H) == "fallback"
    restored.observe_sources(NOW + Q, {"primary": status(True), "fallback": status(False, "entity_missing")},
                             started)  # fmt: skip
    assert restored.failing(NOW + Q, SIX_H) == "fallback"
    restored.observe_sources(NOW + 2 * Q, {"primary": status(True), "fallback": status(True)}, started)
    assert restored.failing(NOW + 2 * Q, SIX_H) is None


def test_downtime_does_not_count_as_failure() -> None:
    check = PriceCheck(last_ok={"primary": NOW - 10 * H})  # last tick before HA was down 10 h
    started = NOW - 60
    check.observe_sources(NOW, {"primary": status(False, "network: timeout")}, started)
    assert check.last_ok["primary"] == started and check.failing(NOW, SIX_H) is None
    check.observe_sources(NOW + SIX_H, {"primary": status(False, "network: timeout")}, started)
    assert check.failing(NOW + SIX_H, SIX_H) == "primary"


def test_healthy_provider_without_attempts_counts_as_working() -> None:
    """A day-ahead provider with nothing due makes no attempt for hours; a later failure starts a fresh clock."""
    check, started = PriceCheck(), NOW - DISAGREE_HOLD_S
    for k in range(40):
        check.observe_sources(NOW + k * Q, {"primary": status(True, attempt=None)}, started)
    check.observe_sources(NOW + 40 * Q, {"primary": status(False, "http_500")}, started)
    assert check.last_ok["primary"] == NOW + 39 * Q and check.failing(NOW + 40 * Q, SIX_H) is None


def test_removed_role_is_forgotten() -> None:
    check = PriceCheck(last_ok={"fallback": NOW - 9 * H}, errors={"fallback": "x"})
    check.observe_sources(NOW, {"primary": status(True)}, NOW - H)
    assert check.failing(NOW, SIX_H) is None and "fallback" not in check.last_ok


# --- persistence -------------------------------------------------------------------------------------------------


def test_round_trip_and_tolerant_load() -> None:
    check = PriceCheck(cfg="abc", since=NOW, agree_since=None, diff=-0.05, fee=0.09, last_ok={"primary": NOW},
                       errors={"fallback": "entity_missing"})  # fmt: skip
    assert PriceCheck.from_dict(check.to_dict()) == check
    assert PriceCheck.from_dict({}) == PriceCheck()  # stores written by v0.1 have no price_check
    junk = {"cfg": None, "since": "yesterday", "agree_since": True, "diff": float("nan"), "fee": None,
            "last_ok": {"primary": "x", "fallback": 5}, "errors": ["primary"]}  # fmt: skip
    assert PriceCheck.from_dict(junk) == PriceCheck(last_ok={"fallback": 5})

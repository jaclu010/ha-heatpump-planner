"""v0.3 WP3: hot-water learning on synthetic histories and pre-charge planning on price days."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pytest

from custom_components.heatpump_planner.core.bins import COLUMNS, TrainingBins
from custom_components.heatpump_planner.core.hwmodel import (
    EXCLUDE_RULES,
    HwPattern,
    HwPlanSettings,
    HwTank,
    big_draw_probability,
    expected_draws,
    learn_pattern,
    peak_extra_kw,
    plan_precharge,
    share_reduction,
    tank_kwh_per_k,
)
from custom_components.heatpump_planner.core.timegrid import local_midnight, local_parts
from custom_components.heatpump_planner.core.types import HwBlock, TariffContext

from .plan_inputs import DM_ON, comfort, prices

TZ = "Europe/Stockholm"
TANK = HwTank(kwh_per_k=tank_kwh_per_k(180), normal_start_c=45.0, normal_stop_c=50.0, lux_stop_c=54.0,
              big_c=20.0)  # fmt: skip
FIRST = date(2026, 11, 2)
NORMAL_HOURS = (6, 7, 12, 20, 22)  # five 20-min cycles a day (apart from the 16:00 big-draw recharge)
BIG_DAYS = {0, 2, 4, 7, 9, 11, 14, 16, 18, 20}  # day indexes with a big draw at 16:00 (every 2–3 days)


def history(days: int = 21, big_days: set[int] = BIG_DAYS, big_hour: int = 16) -> TrainingBins:
    t0 = local_midnight(FIRST, TZ)
    t1 = local_midnight(FIRST + timedelta(days=days), TZ)
    t = np.arange(t0, t1, 900, dtype=np.int64)
    n = len(t)
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    hw = np.zeros(n)
    temp = np.full(n, 48.0)
    p = np.full(n, 0.8)
    for i, ts in enumerate(t):
        minute = local_parts(int(ts), TZ)[0]
        day = (int(ts) - t0) // 86400
        h, q = divmod(minute, 60)
        if h in NORMAL_HOURS and q == 0:
            hw[i] = 1.0  # 15 min ...
            hw[i + 1] = 1 / 3  # ... + 5 min
        temp[i] = 48.0 - 0.25 * (minute % 240) / 60  # slow standing loss between cycles
    if big_days:
        for i, ts in enumerate(t):
            minute = local_parts(int(ts), TZ)[0]
            day = (int(ts) - t0) // 86400
            if day in big_days and minute == big_hour * 60:
                temp[i : i + 2] = 15.0  # the tank sensor falls below 20 °C
                for k in range(0, 10, 4):  # 2.5 h: 30-min hot-water slices alternating with heating
                    hw[i + k : i + k + 2] = 1.0
    p = np.where(hw >= 0.95, 1.6, p)
    cols.update(hw=hw, hw_temp=temp, p_hp_kw=p)
    return TrainingBins(t=t, dt_h=np.full(n, 0.25), cols=cols)


@pytest.fixture(scope="module")
def pattern() -> HwPattern:
    pat = learn_pattern(history(), TZ, TANK, 1.5)
    assert pat is not None
    return pat


def test_learns_normal_cycles(pattern: HwPattern) -> None:
    assert pattern.days == 21
    assert pattern.cycles_per_day == pytest.approx(5.0, abs=0.01)
    assert pattern.cycle_min == pytest.approx(20.0)
    assert pattern.p_hw_kw == pytest.approx(1.6)
    for h in NORMAL_HOURS:
        assert pattern.normal_rate[h] == pytest.approx(1.0)
    assert pattern.normal_rate[16] == 0.0
    # heat per normal cycle 180 L × 5 K = 1.05 kWh for 0.53 kWh electricity
    assert pattern.cop == pytest.approx(TANK.cycle_heat / (1.6 * 20 / 60), rel=0.01)
    assert pattern.loss_k_h == pytest.approx(0.25, rel=0.2)


def test_learns_big_draws_alternate_days(pattern: HwPattern) -> None:
    assert len(pattern.big_dates) == len(BIG_DAYS)
    assert pattern.big_rate == pytest.approx(10 / 21)
    assert max(range(24), key=lambda h: pattern.big_hour[h]) == 16
    # the day after a big draw is unlikely, two days after likely
    assert pattern.big_hazard[0] < 0.3
    assert pattern.big_hazard[1] > 0.6
    assert pattern.big_heat_kwh == pytest.approx(90 / 60 * 1.6 * pattern.cop, rel=0.01)  # three 30-min slices
    assert pattern.share_q[16] > pattern.share_mean[16] > 0


def test_too_little_data() -> None:
    assert learn_pattern(history(days=3), TZ, TANK, 1.5) is None
    bins = history(days=10)
    bins.cols["hw"][:] = math.nan
    assert learn_pattern(bins, TZ, TANK, 1.5) is None


def test_round_trip(pattern: HwPattern) -> None:
    import json

    back = HwPattern.from_dict(json.loads(json.dumps(pattern.as_dict())))
    assert back == pattern
    assert HwPattern.from_dict({"nonsense": 1}) is None


def test_expected_draws_follow_the_hazard(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    assert big_draw_probability(pattern, last, TZ) == 0.0
    assert big_draw_probability(pattern, last + timedelta(days=2), TZ) > big_draw_probability(
        pattern, last + timedelta(days=1), TZ
    )
    day = last + timedelta(days=2)
    now = local_midnight(day, TZ) + 9 * 3600
    starts = [now + i * 900 for i in range(64)]
    heat, p_big = expected_draws(pattern, TANK, starts, TZ, now)
    i16 = 7 * 4  # 16:00
    assert p_big[i16 : i16 + 4].sum() > p_big[:8].sum()
    assert heat[i16 : i16 + 4].sum() > 1.0
    later = local_midnight(day, TZ) + 20 * 3600  # evening: the big draw did not come today
    _, p_late = expected_draws(pattern, TANK, [later + i * 900 for i in range(8)], TZ, later)
    assert p_late.sum() < p_big[i16 : i16 + 4].sum()


def _price_day(day: date) -> tuple[int, list[float]]:
    """Cheap night (0.8) and early afternoon (1.0, 12–14), dear evening (4.0, 16–21), 2.5 otherwise."""
    start = local_midnight(day, TZ) - 2 * 86400
    vals = []
    for i in range(5 * 96):
        h = local_parts(start + i * 900, TZ)[0] // 60
        vals.append(0.8 if h < 5 else 1.0 if 12 <= h < 14 else 4.0 if 16 <= h < 21 else 2.5)
    return start, vals


SETTINGS = HwPlanSettings(duration_min=60, max_per_day=1, min_gap_h=8.0, min_spread_rel=0.25,
                          respect_quiet=True, avoid_tariff_groups=("day",), start_below_c=50.0)  # fmt: skip


def _plan(pattern: HwPattern, day: date, hour: float, **kw):
    start, vals = _price_day(day)
    now = int(local_midnight(day, TZ) + hour * 3600)
    pr = prices(vals, start, known=len(vals))
    cmf = kw.pop("cmf", comfort(now - now % 900, 200))
    args = {"tariff": None, "s": SETTINGS, "last_boost_ts": None, "locked": (), "t_tank": None,
            "dm_now": None, "dm": None, "ts_now": None}  # fmt: skip
    args.update(kw)
    return plan_precharge(pattern, TANK, pr, cmf, args["tariff"], TZ, args["s"], args["last_boost_ts"], args["locked"],
                          2.5, now, args["t_tank"], args["dm_now"], args["dm"], args["ts_now"])  # fmt: skip


def test_plans_afternoon_boost_before_expected_big_draw(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)  # a big draw is likely at 16:00
    plan = _plan(pattern, day, 9.0)
    today = [c for c in plan.chosen if local_parts(c.start, TZ)[3] == day.toordinal()]
    assert len(today) == 1  # max one per day; tomorrow's cheap night may get its own
    cand = today[0]
    h = local_parts(cand.start, TZ)[0] // 60
    assert 12 <= h < 14  # the cheap early afternoon, right before the draw
    assert cand.value > 0 and cand.avoided_cost > cand.boost_cost
    assert cand.covers_until <= local_midnight(day, TZ) + 21 * 3600
    assert plan.blocks[0].start == cand.start and plan.blocks[0].kwh == pytest.approx(cand.boost_kwh)
    red = share_reduction(plan, pattern)
    assert max(red) > 0 and all(0 <= v <= 1 for v in red)


def test_flat_prices_plan_nothing(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    start = local_midnight(day, TZ) - 86400
    pr = prices([2.0] * 400, start)
    now = local_midnight(day, TZ) + 9 * 3600
    plan = plan_precharge(pattern, TANK, pr, comfort(now - now % 900, 200), None, TZ, SETTINGS, None, (), 2.0, now,
                          None, None, None, None)  # fmt: skip
    assert plan.chosen == () and plan.best_rejected is not None and plan.best_rejected.value < 0


def test_quiet_night_and_tariff_window_respected(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    now = int(local_midnight(day, TZ) + 9 * 3600)
    slot0 = now - now % 900
    n = 200
    # tariff day group 06–23 covers the cheap afternoon: with "avoid tariff day" only night slots remain
    groups = tuple(
        "day" if 6 <= local_parts(slot0 + i * 900, TZ)[0] // 60 < 23 else "night" for i in range(n)
    )
    ctx = TariffContext(groups, (1.0,) * n, {"day": 5.0, "night": 5.0}, {"day": 45.0, "night": 12.0},
                        {"day": 1, "night": 1}, {"day": 1.0, "night": 1.0}, 3600)  # fmt: skip
    plan = _plan(pattern, day, 9.0, tariff=ctx)
    for c in plan.chosen:
        h = local_parts(c.start, TZ)[0] // 60
        assert h >= 23 or h < 6
    # v0.4.7: the plan says what ruled the other starts out, and what a boost must net
    excluded = dict(plan.excluded)
    assert excluded["tariff_window"] >= 13 * 4 and set(excluded) <= set(EXCLUDE_RULES)
    assert plan.margin_per_kwh == pytest.approx(SETTINGS.min_spread_rel * 2.5)  # × p_ref
    # ... and a quiet night on top leaves nothing (no boost in quiet hours)
    quiet = tuple(not 6 <= local_parts(slot0 + i * 900, TZ)[0] // 60 < 22 for i in range(n))
    cmf = comfort(slot0, n, quiet=quiet)
    plan2 = _plan(pattern, day, 9.0, tariff=ctx, cmf=cmf)
    for c in plan2.chosen:
        h = local_parts(c.start, TZ)[0] // 60
        assert 22 <= h < 23
    assert dict(plan2.excluded)["quiet"] > 0


def test_max_per_day_gap_and_locked(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    now = int(local_midnight(day, TZ) + 9 * 3600)
    recent = now - 3600  # a boost one hour ago: the 8 h gap blocks the afternoon
    plan = _plan(pattern, day, 9.0, last_boost_ts=recent)
    assert all(c.start - recent >= 8 * 3600 for c in plan.chosen)
    near = HwBlock(start=now + 900, end=now + 4500, kwh=1.0, planned_at=now - 600, locked=False)
    plan2 = _plan(pattern, day, 9.0, locked=(near,))
    assert plan2.blocks[0] == HwBlock(near.start, near.end, near.kwh, near.planned_at, True)


def test_hot_tank_skips_near_boost(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    plan = _plan(pattern, day, 12.0, t_tank=52.0)  # tank above start_below now
    assert all(c.start - (local_midnight(day, TZ) + 12 * 3600) > 3600 for c in plan.chosen)


def test_dm_and_heater_risk_add_value(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    plain = _plan(pattern, day, 9.0)
    risky = _plan(pattern, day, 9.0, dm_now=-900.0, dm=DM_ON, ts_now=32.0)  # heater starts at -700 + ...
    assert risky.chosen and risky.chosen[0].heater_kwh > 0
    assert risky.chosen[0].value > plain.chosen[0].value


def test_peak_extra(pattern: HwPattern) -> None:
    t0 = local_midnight(date(2026, 12, 1), TZ) + 16 * 3600
    extra = peak_extra_kw(pattern, [t0], TZ, [pattern.share_mean[16]])
    assert extra[0] == pytest.approx(1.6 * (pattern.share_q[16] - pattern.share_mean[16]))
    assert peak_extra_kw(None, [t0], TZ, [0.0]) == ()


def test_running_kept_boost_still_covers_its_draws(pattern: HwPattern) -> None:
    last = date.fromisoformat(pattern.big_dates[-1])
    day = last + timedelta(days=2)
    now = int(local_midnight(day, TZ) + 13.5 * 3600)
    running = HwBlock(start=now - 1800, end=now + 1800, kwh=0.8, planned_at=now - 7200, locked=True)
    plan = _plan(pattern, day, 13.5, locked=(running,))
    assert running.start in [b.start for b in plan.blocks]
    assert sum(plan.covered) > 0  # the 16:00 draw is (partly) covered by the boost already running

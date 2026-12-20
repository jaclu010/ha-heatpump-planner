"""v0.4.6: the fixed daytime heater cap (core.heater RULE_FIXED, core.heater_cap's fixed branch).

In shadow the v0.4.3/v0.4.4 allowance flipped the would-be cap ±0.5 kW every 15 minutes. The fixed cap is one
value in the day tariff group (nominal at night with the night option on): two writes a day, independent of the
forecasts and the degree minutes; only the minimum-temperature release lifts it."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from custom_components.heatpump_planner.core import heater
from custom_components.heatpump_planner.core.heater_cap import (
    EMERGENCY_RETURN_K,
    RAISE_HOLD_S,
    RESERVE_WRITES,
    CapGuardInputs,
    CapPolicy,
    decide_cap,
    live_threshold,
)
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.types import ControlTier, Mode, Reason

from .test_heater_policy import NIGHT_SLOTS, _inputs


def _fixed(value: float | None, **kw):
    inp = _inputs(**kw)
    return replace(inp, heater=replace(inp.heater, day_fixed_kw=value))


# --- the plan's caps ----------------------------------------------------------------------------------------


def test_fixed_cap_in_the_day_nominal_at_night() -> None:
    prob = build_problem(_fixed(2.0))
    kinds = heater.rule_kinds(prob)
    assert (kinds[:NIGHT_SLOTS] == heater.RULE_NIGHT).all() and (
        kinds[NIGHT_SLOTS:] == heater.RULE_FIXED
    ).all()
    for p_other in (0.5, 1.2, 3.4):  # whatever the forecast compressor draw: the same cap
        caps = heater.rule_caps(prob, np.full(prob.n, p_other))
        assert np.all(caps[:NIGHT_SLOTS] == 6.5) and np.all(caps[NIGHT_SLOTS:] == 2.0)
    assert np.all(np.isinf(heater.allowances(prob)))  # the allowance is not used (F_min 4 is set)
    assert np.all(np.isinf(heater.slot_thresholds(prob)[NIGHT_SLOTS:]))  # no peak threshold in the day


@pytest.mark.parametrize(("value", "want"), [(0.0, 0.0), (2.3, 2.0), (2.5, 2.5), (6.5, 6.5), (9.0, 6.5)])
def test_fixed_cap_snaps_down_to_the_step_grid(value: float, want: float) -> None:
    h = _fixed(value).heater
    assert heater.fixed_cap(h) == want
    caps = heater.rule_caps(build_problem(_fixed(value)), np.full(152, 1.0))
    assert np.all(caps[NIGHT_SLOTS:] == want)


def test_fixed_cap_with_a_coarse_step_and_a_minimum() -> None:
    """Planner and guard snap to the same grid: step 1.0 from the entity's minimum 1.0."""
    h = replace(_fixed(2.0).heater, step_kw=1.0, min_kw=1.0)
    assert heater.fixed_cap(h) == 2.0
    assert heater.fixed_cap(replace(h, day_fixed_kw=2.9)) == 2.0
    assert heater.fixed_cap(replace(h, day_fixed_kw=0.0)) == 1.0  # nothing below the entity's minimum
    guard = replace(BASE, step_kw=1.0, min_kw=1.0)
    for value, want in ((2.0, 2.0), (2.9, 2.0), (0.0, 1.0)):
        assert decide_cap(replace(guard, policy=CapPolicy(fixed_kw=value))).value == want


def test_effekttak_limits_on_top() -> None:
    """Ceiling 5.0 kW, house 1.0 kW: with 1.2 kW of compressor the room is 2.8 kW (above the fixed 2.0: the fixed
    cap); with 3.4 kW it is 0.6 kW → 0.5 kW."""
    prob = build_problem(_fixed(2.0, ceiling=5.0))
    assert np.all(heater.rule_caps(prob, np.full(prob.n, 1.2))[NIGHT_SLOTS:] == 2.0)
    assert np.all(heater.rule_caps(prob, np.full(prob.n, 3.4))[NIGHT_SLOTS:] == 0.5)
    assert np.all(heater.slot_thresholds(prob)[NIGHT_SLOTS:] == 5.0)
    rooms = heater.rooms(prob, np.full(prob.n, 1.2), np.zeros(prob.n))
    assert rooms[NIGHT_SLOTS] == pytest.approx(2.8) and np.isinf(rooms[0])


def test_night_option_off_falls_back_to_the_threshold_caps() -> None:
    prob = build_problem(_fixed(2.0, night_uncapped=False))
    kinds = heater.rule_kinds(prob)
    assert (kinds[:NIGHT_SLOTS] == heater.RULE_NONE).all() and (
        kinds[NIGHT_SLOTS:] == heater.RULE_FIXED
    ).all()
    assert np.all(heater.slot_thresholds(prob)[:NIGHT_SLOTS] == 5.9)  # the night peak, as v0.4.2
    caps = heater.cap_profile(prob, np.full(prob.n, 1.2), np.full(prob.n, 1.0))
    assert np.all(caps[:NIGHT_SLOTS] == 3.5) and np.all(caps[NIGHT_SLOTS:] == 2.0)  # 5.9 − 2.2 → 3.5


def test_fixed_alone_activates_the_rule() -> None:
    inp = _fixed(2.0, f_min=None, night_uncapped=False)
    assert heater.rule_active(inp.heater)
    assert not heater.rule_active(replace(inp.heater, day_fixed_kw=None))


@pytest.mark.parametrize("dm", [-200.0, -1000.0, -1400.0])
def test_plan_holds_the_fixed_cap_whatever_the_degree_minutes(dm: float) -> None:
    """Live: the planned day caps are the fixed value at any DM (far from, at, or past the heater start), the
    night nominal, and the exact simulation never runs the heater above the day cap."""
    r = plan(_fixed(2.0, dm=dm), ControlTier.MPC)
    hp = r.heater
    assert hp is not None and hp.fixed_kw == 2.0
    for a, b, cap in hp.caps:
        night = a < r.blocks[0].start + NIGHT_SLOTS * 900
        assert cap == (6.5 if night else 2.0), (a, b, cap)
    assert all(b.heater_cap == (2.0 if b.start >= r.blocks[0].start + NIGHT_SLOTS * 900 else 6.5)
               for b in r.blocks if b.end <= r.blocks[0].start + 24 * 3600)  # fmt: skip


def test_plan_reason_and_report() -> None:
    day = plan(_fixed(2.0, night=0), ControlTier.MPC).heater
    assert day.cap_now == 2.0 and day.cap_reason == Reason.HEATER_CAP_FIXED and not day.uncapped
    assert day.threshold_kw is None and day.allowance_kw is None  # no threshold, no allowance in the day
    night = plan(_fixed(2.0), ControlTier.MPC).heater
    assert night.cap_now == 6.5 and night.cap_reason == Reason.HEATER_CAP_RELEASE and night.uncapped
    noop = plan(_fixed(8.0, night=0), ControlTier.MPC).heater  # at or above nominal: nothing to cap
    assert noop.cap_now == 6.5 and noop.cap_reason == Reason.HEATER_CAP_RELEASE


def test_shadow_previews_the_fixed_caps() -> None:
    hp = plan(_fixed(0.0, live=False), ControlTier.MPC).heater
    assert hp is not None and {c for _, _, c in hp.caps} == {0.0, 6.5}


def test_plan_stores_heat_before_a_zero_day() -> None:
    """Heater only at night (fixed 0): the plan runs the heater in the night slots it may use, not in the day."""
    r = plan(_fixed(0.0, night=16, dm=-1100.0), ControlTier.MPC)
    day = [b for b in r.blocks if b.start >= r.blocks[0].start + 16 * 900]
    assert all(b.heater_kwh <= 1e-6 for b in day)


# --- the guard ----------------------------------------------------------------------------------------------

NOW = 1_797_000_000 - 1_797_000_000 % 3600 + 600
BASE = CapGuardInputs(
    now=NOW, mode=Mode.LIVE, planned=2.0, current=6.5, nominal_kw=6.5, step_kw=0.5, min_kw=0.0,
    min_interval_s=900, max_writes_day=12, writes_24h=0, last_write_ts=None, hold_until=None,
    ready_since=NOW - 3600, t_in=20.5, t_in_sigma=0.1, floor=18.8, policy=CapPolicy(fixed_kw=2.0),
)  # fmt: skip


def g(**kw) -> CapGuardInputs:
    return replace(BASE, **kw)


def test_day_start_writes_the_fixed_cap_once() -> None:
    dec = decide_cap(g())
    assert (
        dec.write and dec.value == 2.0 and dec.reason == Reason.HEATER_CAP_FIXED and dec.detail == "fixed_day"
    )
    held = decide_cap(g(current=2.0, last_write_ts=NOW - 60, writes_24h=1))
    assert not held.write and held.reason == Reason.DEADBAND and held.detail == "fixed"


def test_no_reactive_cut_binding_or_raise_under_the_fixed_cap() -> None:
    """The heater pinned at the cap, a house load far above the day peak, a plan that wants more: nothing."""
    s0 = NOW - NOW % 900
    near = tuple((s0 + i * 900, s0 + (i + 1) * 900, math.inf, 6.5) for i in range(4))
    pol = CapPolicy(fixed_kw=2.0, near=near, raise_since=NOW - 7200)
    for kw in (
        {"heater_kw": 2.0},
        {"heater_kw": 2.0, "planned": 6.5},
        {"grid_kw": 12.0, "interval_kwh": 5.0},
    ):
        dec = decide_cap(g(current=2.0, policy=pol, threshold_kw=None, **kw))
        assert not dec.write and dec.detail == "fixed" and not dec.reactive, kw


def test_live_threshold_under_the_fixed_cap() -> None:
    kw = {"allowance_min_kw": 4.0, "day_peak_kw": 5.5, "house_kw": 1.0, "night_uncapped": True}
    assert live_threshold("day", 5.5, day_fixed=True, **kw) is None  # no reactive cut
    assert live_threshold("day", 5.5, day_fixed=True, ceiling_kw=7.0, **kw) == 7.0  # the Effekttak only
    assert live_threshold("night", 5.9, day_fixed=True, **kw) is None
    assert live_threshold("night", 5.9, day_fixed=True, **{**kw, "night_uncapped": False}) == 5.9


def test_effekttak_cut_and_return() -> None:
    """With the ceiling set, a near slot that would exceed it lowers the cap at once; the fixed value comes back
    after RAISE_HOLD_S without that need."""
    s0 = NOW - NOW % 900
    tight = tuple((s0 + i * 900, s0 + (i + 1) * 900, 1.4, 2.0) for i in range(4))
    dec = decide_cap(g(current=2.0, policy=CapPolicy(fixed_kw=2.0, near=tight), last_write_ts=NOW - 60))
    assert dec.write and dec.value == 1.0 and dec.reason == Reason.HEATER_CAP_PEAK
    free = tuple((s0 + i * 900, s0 + (i + 1) * 900, 3.0, 2.0) for i in range(4))
    pending = decide_cap(g(current=1.0, policy=CapPolicy(fixed_kw=2.0, near=free)))
    assert not pending.write and pending.detail == "raise_pending" and pending.raise_since == NOW
    back = decide_cap(
        g(current=1.0, policy=CapPolicy(fixed_kw=2.0, near=free, raise_since=NOW - RAISE_HOLD_S))
    )
    assert back.write and back.value == 2.0 and back.reason == Reason.HEATER_CAP_FIXED


def test_emergency_release_and_return() -> None:
    cold = decide_cap(
        g(current=2.0, t_in=18.7, writes_24h=12)
    )  # below the floor: released, whatever the budget
    assert cold.write and cold.emergency and cold.value == 6.5 and cold.reason == Reason.HEATER_CAP_EMERGENCY
    just = decide_cap(g(current=6.5, t_in=18.8 + 0.1 + EMERGENCY_RETURN_K - 0.05, last_write_ts=NOW - 1800))
    assert not just.write and just.detail == "emergency_hold"  # just above the floor: not back yet
    back = decide_cap(g(current=6.5, t_in=18.8 + 0.1 + EMERGENCY_RETURN_K + 0.05, last_write_ts=NOW - 1800))
    assert back.write and back.value == 2.0 and back.reason == Reason.HEATER_CAP_FIXED
    soon = decide_cap(g(current=6.5, t_in=20.0, last_write_ts=NOW - 300))
    assert not soon.write and soon.reason == Reason.MIN_INTERVAL  # the return keeps the interval


def test_budget_reserve_does_not_block_the_day_start() -> None:
    dec = decide_cap(g(writes_24h=12 - RESERVE_WRITES))
    assert dec.write and dec.value == 2.0
    spent = decide_cap(g(writes_24h=12))
    assert not spent.write and spent.reason == Reason.WRITE_BUDGET


def test_noop_at_or_above_nominal_and_zero() -> None:
    assert not decide_cap(g(policy=CapPolicy(fixed_kw=6.5))).write
    assert not decide_cap(g(policy=CapPolicy(fixed_kw=9.0))).write
    zero = decide_cap(g(policy=CapPolicy(fixed_kw=0.0)))
    assert zero.write and zero.value == 0.0
    assert decide_cap(g(policy=CapPolicy(fixed_kw=2.3))).value == 2.0  # snapped down


def test_shadow_gives_the_same_value() -> None:
    dec = decide_cap(g(mode=Mode.SHADOW))
    assert not dec.write and dec.value == 2.0 and dec.reason == Reason.SHADOW


def test_external_hold_and_startup_grace() -> None:
    assert decide_cap(g(hold_until=NOW + 600)).reason == Reason.EXTERNAL_HOLD
    assert decide_cap(g(ready_since=NOW + 60)).reason == Reason.STARTUP_GRACE


# --- a day of ticks ---------------------------------------------------------------------------------------

TZ = ZoneInfo("Europe/Stockholm")


def _walk(day: tuple[int, int, int], mode: Mode, *, cold: tuple[int, int] | None = None,
          start_cap: float = 6.5) -> tuple[list[tuple[int, float]], list[bool]]:  # fmt: skip
    """Every quarter of a local day (plus the next morning) through the guard as the coordinator calls it: day
    group 06–23 local, fixed 2 kW, night uncapped, the heater pinned at the cap, DM irrelevant. `cold`: local
    hours (from, to) with indoor below the floor."""
    t0 = int(datetime(*day, tzinfo=TZ).timestamp())
    t1 = int((datetime(*day, tzinfo=TZ) + timedelta(days=1, hours=8)).timestamp())
    cur, writes, emergencies = start_cap, [], []
    raise_since = None
    for now in range(t0, t1, 900):
        hour = datetime.fromtimestamp(now, TZ).hour
        day_group = 6 <= hour < 23
        t_in = 18.0 if cold and cold[0] <= hour < cold[1] else 20.5
        soon = [now + k * 900 for k in range(1, 5)]
        ends = next((t for t in soon if not 6 <= datetime.fromtimestamp(t, TZ).hour < 23), None)
        pol = CapPolicy(uncapped_now=not day_group, fixed_kw=2.0 if day_group else None, raise_since=raise_since,
                        day_ends_at=ends if day_group else None)  # fmt: skip
        dec = decide_cap(replace(BASE, now=now, mode=mode, current=cur, policy=pol, t_in=t_in, heater_kw=cur,
                                 ready_since=t0 - 3600, last_write_ts=writes[-1][0] if writes else None,
                                 writes_24h=sum(1 for w, _ in writes if w > now - 86400)))  # fmt: skip
        raise_since = dec.raise_since
        if dec.value is not None and (dec.write or dec.reason == Reason.SHADOW):
            cur = dec.value
            writes.append((now, dec.value))
            emergencies.append(dec.emergency)
    return writes, emergencies


def _local(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M")


@pytest.mark.parametrize(
    "day", [(2026, 12, 15), (2026, 3, 29), (2026, 10, 25)]
)  # plain, spring and autumn DST
def test_two_writes_a_day_at_the_transitions(day: tuple[int, int, int]) -> None:
    writes, _ = _walk(day, Mode.LIVE)
    assert [(_local(t), v) for t, v in writes] == [("06:00", 2.0), ("23:00", 6.5), ("06:00", 2.0)]


def test_shadow_would_write_the_same() -> None:
    live, _ = _walk((2026, 12, 15), Mode.LIVE)
    shadow, _ = _walk((2026, 12, 15), Mode.SHADOW)
    assert live == shadow


def test_restart_mid_day_writes_the_day_value() -> None:
    """HA restarted at noon with the entity at nominal (released on stop): the next tick writes the day value."""
    t0 = int(datetime(2026, 12, 15, 12, tzinfo=TZ).timestamp())
    dec = decide_cap(replace(BASE, now=t0, current=6.5, ready_since=t0, last_write_ts=t0 - 6 * 3600))
    assert dec.write and dec.value == 2.0


def test_emergency_in_the_afternoon_adds_two_writes() -> None:
    writes, emergencies = _walk((2026, 12, 15), Mode.LIVE, cold=(14, 16))
    assert [(_local(t), v) for t, v in writes][:4] == [
        ("06:00", 2.0),
        ("14:00", 6.5),
        ("16:00", 2.0),
        ("23:00", 6.5),
    ]
    assert emergencies[:4] == [False, True, False, False]


def test_no_return_just_before_the_night_release() -> None:
    """Released at 21:00 for the minimum temperature, warm again from 22:00: the cap stays at nominal until the
    night (no write pair 22:15 → 2 kW, 23:00 → 6.5 kW)."""
    writes, emergencies = _walk((2026, 12, 15), Mode.LIVE, cold=(21, 22))
    assert [(_local(t), v) for t, v in writes][:3] == [("06:00", 2.0), ("21:00", 6.5), ("06:00", 2.0)]
    assert emergencies[:3] == [False, True, False]
    dec = decide_cap(g(current=6.5, policy=CapPolicy(fixed_kw=2.0, day_ends_at=NOW + 3000)))
    assert not dec.write and dec.detail == "release_soon"
    assert decide_cap(g(current=6.5, policy=CapPolicy(fixed_kw=2.0, day_ends_at=NOW + 4000))).write

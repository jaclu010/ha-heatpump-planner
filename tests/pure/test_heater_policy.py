"""v0.4.3 heater-cap policy: the day allowance max(F_min, day peak − house), no cap in the night group, the
plan's per-slot caps, the guard's live threshold and the reported threshold (core.heater, core.heater_cap)."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import heater
from custom_components.heatpump_planner.core.heater_cap import CapGuardInputs, decide_cap, live_threshold
from custom_components.heatpump_planner.core.planner import build_problem, peak_risk_kw, plan
from custom_components.heatpump_planner.core.types import (
    ControlTier,
    HeaterInputs,
    Mode,
    Reason,
    TariffContext,
)

from .plan_inputs import DM_ON, ELEC, NOW, inputs, model

N = 36 * 4 + 8
NIGHT_SLOTS = 8  # the first two hours are night, the rest day (the plan only needs the group labels)


def _groups(night: int = NIGHT_SLOTS) -> tuple[str, ...]:
    return ("night",) * night + ("day",) * (N - night)


def _tariff(day_peak: float, night_peak: float, base: float = 1.0, night: int = NIGHT_SLOTS) -> TariffContext:
    g = _groups(night)
    return TariffContext(
        group_of_slot=g, base_kw=(base,) * N, free_cap={"day": day_peak, "night": night_peak},
        rate={"day": 60.0, "night": 20.0}, top_n={"day": 3, "night": 3}, weight={"day": 1.0, "night": 1.0},
        interval_s=3600,
    )  # fmt: skip


def _inputs(*, f_min: float | None = 4.0, night_uncapped: bool = True, day_peak: float = 5.5,
            night_peak: float = 5.9, house: float = 1.0, ceiling: float | None = None, live: bool = True,
            night: int = NIGHT_SLOTS, rule: bool = True, dm: float = -1000.0):  # fmt: skip
    """PlanInputs with a saturated cold house, a night/day tariff and the heater output as the coordinator
    builds it (v0.4.2 thresholds per slot = the slot group's peak; the v0.4.3 fields when `rule`)."""
    fit = model(elec=replace(ELEC, u_cap_ref=14.0), dm=replace(DM_ON, dm_per_step=50.0, heater_steps=13))
    groups = _groups(night)
    peaks = tuple(night_peak if g == "night" else day_peak for g in groups)
    extra = {}
    if rule:
        extra = {"allowance_min_kw": f_min, "night_uncapped": night_uncapped, "ceiling_kw": ceiling,
                 "groups": groups, "group_peaks": peaks, "house_kw": (house,) * N}  # fmt: skip
    h = HeaterInputs(nominal_kw=6.5, step_kw=0.5, min_kw=0.0, current_kw=6.5, threshold_kw=min(peaks),
                     plan_caps=live, thresholds=peaks, **extra)  # fmt: skip
    return inputs(t_out=-15.0, fit=fit, dm_now=dm, heater_kw_now=1.5, settings={"authority": 2},
                  tariff=_tariff(day_peak, night_peak, house, night), heater=h)  # fmt: skip


# --- the allowance ------------------------------------------------------------------------------------------


def test_allowance_examples() -> None:
    """Peak 5.5, house 1.0: the pump may use 4.5. Peak 4.5, house 1.0: 3.5 < 4, so the floor's 4.0."""
    assert heater.day_allowance(4.0, 5.5, 1.0) == pytest.approx(4.5)
    assert heater.day_allowance(4.0, 4.5, 1.0) == pytest.approx(4.0)
    assert heater.day_allowance(4.0, None, 1.0) == 4.0  # no day peak yet: the floor alone
    assert heater.day_allowance(4.0, math.nan, 1.0) == 4.0


def test_rule_caps_are_the_allowance_minus_the_pump_on_the_step_grid() -> None:
    """Compressor + hot water 1.2 kW in every interval: 4.5 − 1.2 = 3.3 → 3.0 kW in the day, nominal at night."""
    prob = build_problem(_inputs())
    caps = heater.rule_caps(prob, np.full(prob.n, 1.2))
    kinds = heater.rule_kinds(prob)
    assert (kinds[:NIGHT_SLOTS] == heater.RULE_NIGHT).all() and (kinds[NIGHT_SLOTS:] == heater.RULE_DAY).all()
    assert np.all(caps[:NIGHT_SLOTS] == 6.5)
    assert np.all(caps[NIGHT_SLOTS:] == 3.0)
    assert np.all(heater.allowances(prob)[NIGHT_SLOTS:] == pytest.approx(4.5))
    assert np.all(np.isinf(heater.allowances(prob)[:NIGHT_SLOTS]))


def test_floor_case_raises_the_allowance_to_f_min() -> None:
    """Day peak 4.5, house 1.0: the allowance is 4.0 (not 3.5); 4.0 − 1.2 = 2.8 → 2.5 kW."""
    prob = build_problem(_inputs(day_peak=4.5))
    assert np.all(heater.allowances(prob)[NIGHT_SLOTS:] == pytest.approx(4.0))
    assert np.all(heater.rule_caps(prob, np.full(prob.n, 1.2))[NIGHT_SLOTS:] == 2.5)
    # a compressor above the allowance leaves the heater nothing (never negative)
    assert np.all(heater.rule_caps(prob, np.full(prob.n, 4.4))[NIGHT_SLOTS:] == 0.0)


def test_house_per_interval_and_the_effekttak_ceiling() -> None:
    """The allowance uses the interval's mean house load; an Effekttak below it caps the property on top."""
    inp = _inputs()
    house = (1.0,) * 12 + (2.0,) * (N - 12)  # 2 kW of house from the third hour
    prob = build_problem(replace(inp, heater=replace(inp.heater, house_kw=house)))
    allow = heater.allowances(prob)
    assert allow[NIGHT_SLOTS] == pytest.approx(4.5) and allow[-1] == pytest.approx(4.0)  # 5.5 − 2.0 < 4.0
    ceil = build_problem(_inputs(ceiling=5.0))  # 5.0 − 1.2 − 1.0 = 2.8 → 2.5 (< 3.0 from the allowance)
    assert np.all(heater.rule_caps(ceil, np.full(ceil.n, 1.2))[NIGHT_SLOTS:] == 2.5)
    assert np.all(heater.slot_thresholds(ceil)[NIGHT_SLOTS:] == 5.0)


def test_night_uncapped_only_with_the_option() -> None:
    on = build_problem(_inputs(f_min=None, night_uncapped=True))
    assert (heater.rule_kinds(on)[:NIGHT_SLOTS] == heater.RULE_NIGHT).all()
    assert (heater.rule_kinds(on)[NIGHT_SLOTS:] == heater.RULE_NONE).all()  # day: v0.4.2 (no F_min)
    assert np.all(np.isinf(heater.slot_thresholds(on)[:NIGHT_SLOTS]))
    assert np.all(heater.slot_thresholds(on)[NIGHT_SLOTS:] == 5.5)
    off = build_problem(_inputs(night_uncapped=False))
    assert (heater.rule_kinds(off)[:NIGHT_SLOTS] == heater.RULE_NONE).all()
    assert np.all(heater.slot_thresholds(off)[:NIGHT_SLOTS] == 5.9)  # the night peak, as v0.4.2


# --- the plan -----------------------------------------------------------------------------------------------


def _same(a, b) -> None:
    assert [(x.offset, x.heater_cap, x.reason) for x in a.blocks] == [(x.offset, x.heater_cap, x.reason)
                                                                     for x in b.blocks]  # fmt: skip
    assert a.heater.caps == b.heater.caps and a.heater.cap_now == b.heater.cap_now
    assert a.heater.kwh_24h == pytest.approx(b.heater.kwh_24h)


@pytest.mark.parametrize("live", [True, False])
def test_unset_options_plan_exactly_as_v042(live: bool) -> None:
    """F_min unset and the night option off: the same plan as without the v0.4.3 fields."""
    v042 = plan(_inputs(rule=False, live=live), ControlTier.MPC)
    unset = plan(_inputs(f_min=None, night_uncapped=False, live=live), ControlTier.MPC)
    _same(v042, unset)
    assert unset.heater.allowance_kw is None and unset.heater.allowances == ()


def test_plan_holds_the_heater_under_the_day_allowance() -> None:
    """Live: every planned day cap is within the allowance minus the pump's own draw, the night is nominal, and
    the exact simulation never runs the heater above the planned cap."""
    inp = _inputs()
    r = plan(inp, ControlTier.MPC)
    hp = r.heater
    assert hp is not None and hp.caps
    night_end = int(r.blocks[0].start - r.blocks[0].start % 900) + NIGHT_SLOTS * 900
    for a, b, c in hp.caps:
        if b <= night_end:
            assert c == 6.5
        else:
            assert c <= 4.5 + 1e-9  # allowance 4.5 minus a pump draw > 0
    for blk in r.blocks:
        if blk.heater_cap is not None and blk.start >= night_end:
            assert blk.heater_kwh <= blk.heater_cap * (blk.end - blk.start) / 3600 + 1e-6
    assert hp.group == "night" and hp.uncapped and hp.allowance_kw is None
    assert hp.day_peak_kw == pytest.approx(5.5) and hp.house_kw == pytest.approx(1.0)
    assert hp.allowances and all(v == pytest.approx(4.5) for _, _, v in hp.allowances)
    assert hp.threshold_kw is None  # night uncapped: no threshold now


def test_plan_reports_the_allowance_in_the_day() -> None:
    r = plan(_inputs(night=0, day_peak=4.5), ControlTier.MPC)
    hp = r.heater
    assert hp.group == "day" and not hp.uncapped
    assert hp.allowance_kw == pytest.approx(4.0)  # the floor
    assert hp.cap_now is not None and hp.cap_now <= 4.0


def test_shadow_previews_the_policy_caps() -> None:
    """Shadow: planned with the cap in force, but the policy's caps are previewed for the sensor."""
    r = plan(_inputs(live=False, night=0), ControlTier.MPC)
    assert r.heater.cap_now is not None and r.heater.cap_now < 6.5
    assert r.heater.allowance_kw == pytest.approx(4.5)


def test_rule_caps_feed_the_exact_simulation_and_the_fixed_point() -> None:
    """The problem the offsets are solved on carries the policy's caps (night nominal, day ≤ allowance)."""
    prob = build_problem(_inputs())
    assert prob.heater_cap is not None
    assert np.all(prob.heater_cap[:NIGHT_SLOTS] == 6.5)
    assert np.all(prob.heater_cap[NIGHT_SLOTS:] <= 4.5)
    v042 = build_problem(_inputs(rule=False))
    assert not np.array_equal(prob.heater_cap, v042.heater_cap)


def test_peak_risk_sees_the_heater_at_most_at_its_cap() -> None:
    inp = _inputs()
    rho = np.ones(N)
    full = peak_risk_kw(inp, rho, N)
    capped = peak_risk_kw(inp, rho, N, np.zeros(N))
    assert np.all(full > 0) and np.all(capped == 0)


def test_threshold_is_the_current_slot_not_the_horizon_minimum() -> None:
    """v0.4.2 reported min(thresholds) = the night peak (5.92) during the day (peak 6.41); now the slot's own."""
    inp = _inputs(rule=False, day_peak=6.41, night_peak=5.92, night=0)
    groups = ("day",) * 12 + ("night",) * 28 + ("day",) * (N - 40)
    peaks = tuple(6.41 if g == "day" else 5.92 for g in groups)
    inp = replace(inp, heater=replace(inp.heater, thresholds=peaks, threshold_kw=5.92))
    r = plan(inp, ControlTier.MPC)
    assert r.heater.threshold_kw == pytest.approx(6.41)


# --- the guard ----------------------------------------------------------------------------------------------


def test_live_threshold() -> None:
    kw = {"allowance_min_kw": 4.0, "day_peak_kw": 5.5, "night_uncapped": True}
    assert live_threshold("day", 5.5, house_kw=1.0, **kw) == pytest.approx(5.5)  # 4.5 + 1.0
    assert live_threshold("day", 5.5, house_kw=2.0, **kw) == pytest.approx(6.0)  # floor: 4.0 + 2.0
    assert live_threshold("day", 4.5, house_kw=1.0, **{**kw, "day_peak_kw": 4.5}) == pytest.approx(5.0)
    assert live_threshold("day", 5.5, house_kw=2.0, ceiling_kw=5.8, **kw) == pytest.approx(5.8)
    assert live_threshold("night", 5.9, house_kw=1.0, **kw) is None  # never a cut in the night group
    assert live_threshold("night", 5.9, house_kw=1.0, **{**kw, "night_uncapped": False}) == 5.9
    assert live_threshold("day", 5.5, house_kw=None, **kw) == 5.5  # no live house: v0.4.2
    assert live_threshold("day", 5.5, house_kw=1.0) == 5.5  # options unset: v0.4.2
    assert live_threshold("day", 5.5, house_kw=1.0, allowance_min_kw=4.0) == pytest.approx(
        5.0
    )  # no peak data


T0 = NOW + 600  # 10 minutes into an hourly interval
GUARD = CapGuardInputs(
    now=T0, mode=Mode.LIVE, planned=6.5, current=6.5, nominal_kw=6.5, step_kw=0.5, min_kw=0.0,
    min_interval_s=900, max_writes_day=12, writes_24h=0, last_write_ts=T0 - 60, hold_until=None,
    ready_since=NOW - 3600, t_in=20.5, t_in_sigma=0.1, floor=18.8, interval_s=3600,
)  # fmt: skip


def test_guard_cuts_to_the_live_allowance_in_the_day() -> None:
    """Day peak 4.5, house 1.0, F_min 4: the property may reach 5.0. At 6.5 kW with the heater at 3 kW the
    reactive guard cuts at once (past the 15-min interval), still within the daily budget."""
    thr = live_threshold("day", 4.5, allowance_min_kw=4.0, day_peak_kw=4.5, house_kw=1.0)
    g = replace(GUARD, threshold_kw=thr, grid_kw=6.5, heater_kw=3.0, interval_kwh=6.5 / 6)
    dec = decide_cap(g)
    assert dec.write and dec.reactive and dec.reason == Reason.HEATER_CAP_REACTIVE
    room = (5.0 - 6.5 / 6) / (50 / 60) - (6.5 - 3.0)
    assert dec.value == pytest.approx(max(0.0, math.floor(room / 0.5 + 1e-6) * 0.5))
    assert decide_cap(replace(g, writes_24h=12)).reason == Reason.WRITE_BUDGET


def test_guard_never_cuts_in_the_night_group_when_uncapped() -> None:
    thr = live_threshold(
        "night", 5.9, allowance_min_kw=4.0, night_uncapped=True, day_peak_kw=5.5, house_kw=1.0
    )
    g = replace(GUARD, threshold_kw=thr, grid_kw=9.0, heater_kw=6.5, interval_kwh=1.5)
    dec = decide_cap(g)
    assert not dec.reactive and not dec.write

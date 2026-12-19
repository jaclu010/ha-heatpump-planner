"""v0.4.2 WP1: the electric heater as a priced resource (planner, local search, guard, heater model)."""

from __future__ import annotations

import math
import time
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import heater
from custom_components.heatpump_planner.core.baseline import simulate_policy
from custom_components.heatpump_planner.core.guard import decide_write, increase_blocked
from custom_components.heatpump_planner.core.heatpump import heater_kw
from custom_components.heatpump_planner.core.local_search import dm_repair, robustness_bump
from custom_components.heatpump_planner.core.optimizer import DpSolution
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.thermal import drivers
from custom_components.heatpump_planner.core.types import ControlTier, Reason

from .guard_inputs import gi
from .plan_inputs import DM_ON, ELEC, NOW, inputs, model

LATER = time.monotonic() + 3600


def _sol(prob, offsets) -> DpSolution:
    offsets = np.asarray(offsets, dtype=np.int64)
    return DpSolution(offsets=offsets, caps={}, sim=simulate_policy(prob, offsets, {}))


# --- heater model --------------------------------------------------------------------------------------------


def test_heater_steps_follow_dm_per_step_and_cap() -> None:
    dm50 = replace(DM_ON, dm_per_step=50.0, heater_steps=13)
    kw, on = heater_kw(np.array([-700.0, -760.0, -810.0, -1300.0]), np.zeros(4, dtype=bool), dm50)
    assert kw.tolist() == [0.5, 1.0, 1.5, 6.5] and on.all()
    capped, _ = heater_kw(np.array([-1300.0]), np.zeros(1, dtype=bool), dm50, np.array([2.0]))
    assert capped.tolist() == [2.0]
    off, _ = heater_kw(np.array([-1300.0]), np.zeros(1, dtype=bool), dm50, np.array([0.0]))
    assert off.tolist() == [0.0]
    # the v0.4.1 default (100 DM per step) is unchanged
    assert heater_kw(-810.0, False, DM_ON)[0] == pytest.approx(1.0)


def test_live_max_frequency_sets_the_first_hour() -> None:
    fit = model(elec=replace(ELEC, u_cap_ref=20.0))
    inp = inputs(fit=fit, max_freq_now=0.5)
    d = drivers(inp, 16)
    assert d.u_cap[0] == pytest.approx(10.0)
    assert d.u_cap[3] == pytest.approx(10.0)  # holds for an hour ...
    assert d.u_cap[-1] == pytest.approx(20.0)  # ... then fades back into the hourly profile
    assert drivers(inputs(fit=fit), 4).u_cap[0] == pytest.approx(20.0)


# --- planning ----------------------------------------------------------------------------------------------


def _saturated(dm_now: float = -560.0, **kw):
    fit = model(elec=replace(ELEC, u_cap_ref=18.0), dm=DM_ON)
    return inputs(t_out=-15.0, fit=fit, dm_now=dm_now, heater_kw_now=0.0, settings={"authority": 2}, **kw)


def test_in_play_only_near_the_heater() -> None:
    prob = build_problem(_saturated())
    assert heater.in_play(prob, _sol(prob, prob.base).sim)
    mild = build_problem(inputs(fit=model(dm=DM_ON), dm_now=-50.0, heater_kw_now=0.0))
    assert not heater.in_play(mild, _sol(mild, mild.base).sim)
    no_dm = build_problem(inputs())
    assert not heater.priced(no_dm.inp)


def test_dm_shadow_prices_the_heater_run_it_feeds() -> None:
    """λ before a heater run is Ke × that run's price; after DM has recovered it is zero."""
    pv = [1.0] * 16 + [4.0] * 16 + [1.0] * 120
    prob = build_problem(_saturated(dm_now=-640.0, price_values=pv))
    raised = prob.base.copy()
    raised[:6] += 2
    sim = _sol(prob, raised).sim
    assert sim.trace.heater_kw.max() > 0
    lam = heater.dm_shadow(prob, sim)
    assert lam[0] > 0 and np.all(lam >= 0)
    refit = heater.refit(prob, sim)
    assert refit.dm_lambda is not None and np.all((refit.rho >= 0) & (refit.rho <= 1))


def test_dm_repair_priced_keeps_the_cheaper_plan() -> None:
    """Priced: the repair is only a candidate; the result is never dearer than the input (exact cost), and the
    v0.4.1 fallback (not priced) still lowers to clear the crossing."""
    fit = model(elec=replace(ELEC, u_cap_ref=26.0), dm=DM_ON)
    prob = build_problem(inputs(t_out=-15.0, fit=fit, dm_now=-560.0, settings={"authority": 2}))
    raised = prob.base.copy()
    raised[:8] += 1
    start = _sol(prob, raised)
    priced, _, _ = dm_repair(prob, start, prob.inp.settings.dm_margin, LATER, priced=True)
    assert priced.cost <= start.cost + 1e-9
    old, _, _ = dm_repair(prob, start, prob.inp.settings.dm_margin, LATER, priced=False)
    assert old.sim.trace.dm.min() >= DM_ON.heater_start + prob.inp.settings.dm_margin


def test_bump_priced_skips_a_saturated_bump() -> None:
    """The field case: the pessimistic 6 h breach the floor, but the compressor is saturated, so raising
    blocks 0–1 adds no compressor heat (the breach shrinks by ~0.01 K) and only drains DM into the heater in
    dear hours. v0.4.1 bumped anyway; v0.4.2 does not."""
    fit = model(elec=replace(ELEC, u_cap_ref=16.0), dm=DM_ON)
    inp = inputs(t_out=-15.0, fit=fit, dm_now=-250.0, heater_kw_now=0.0, settings={"authority": 2},
                 price_values=[4.0] * 8 + [1.0] * 144, t_in=18.7, sigma=0.2)  # fmt: skip
    prob = build_problem(inp)
    start = _sol(prob, prob.base)
    old, bumped_old = robustness_bump(prob, start, priced=False)
    new, bumped_new = robustness_bump(prob, start, priced=True)
    assert bumped_old and old.offsets[0] == prob.base[0] + 1
    assert not bumped_new and np.array_equal(new.offsets, prob.base)
    heat = lambda s: float((s.sim.trace.heater_kw * prob.drv.h)[:8].sum())
    assert heat(new) < heat(old)
    calm = build_problem(inputs(t_in=20.0, fit=model(dm=DM_ON), dm_now=-50.0, heater_kw_now=0.0))
    same, b = robustness_bump(calm, _sol(calm, calm.base), priced=True)
    assert not b and np.array_equal(same.offsets, calm.base)


def test_bump_priced_still_bumps_an_unsaturated_house() -> None:
    prob = build_problem(inputs(t_in=18.75, sigma=0.2, settings={"authority": 2}, fit=model(dm=DM_ON),
                                dm_now=-50.0, heater_kw_now=0.0))  # fmt: skip
    out, bumped = robustness_bump(prob, _sol(prob, prob.base), priced=True)
    assert bumped and out.offsets[:4].sum() > prob.base[:4].sum()


def test_plan_reports_heater_and_saturation() -> None:
    pv = [0.5] * 32 + [3.0] * 32 + [1.5] * 88
    r = plan(_saturated(dm_now=-700.0, price_values=pv), ControlTier.MPC)
    assert r.tier == ControlTier.MPC and r.heater is not None
    assert r.heater.kwh_24h >= 0 and len(r.heater.kwh_by_band) == 3
    assert any(b.saturated for b in r.blocks)
    assert r.heater.cap_now is None  # no heater output configured
    assert "heater" not in r.explanation or r.reason in (
        Reason.HEATER_CHEAP,
        Reason.SATURATED,
        Reason.HEATER_AVOID,
    )


def test_plan_without_dm_has_no_heater_plan() -> None:
    r = plan(inputs(), ControlTier.MPC)
    assert r.heater is None and not any(b.saturated for b in r.blocks)


def test_heater_cheap_reason_only_in_cheap_slots() -> None:
    """A deliberate heater run is reported as `heater_cheap` only at or below the median price."""
    for pv, allowed in (([0.3] * 40 + [3.0] * 112, True), ([5.0] * 40 + [1.0] * 112, False)):
        r = plan(_saturated(dm_now=-760.0, price_values=pv), ControlTier.MPC)
        if not allowed:
            assert r.reason != Reason.HEATER_CHEAP
            assert r.heater is not None and not r.heater.planned_now


# --- guard rule 5 --------------------------------------------------------------------------------------------


def test_guard_lets_a_planned_heater_increase_through() -> None:
    near = {"dm": -660.0, "requested": 1}
    assert decide_write(gi(**near)).reason == Reason.DM_GUARD
    dec = decide_write(gi(**near, heater_planned=True))
    assert dec.write and dec.value == 1
    running = {"heater_on": True, "dm": -760.0, "requested": 1}
    assert decide_write(gi(**running)).reason == Reason.DM_GUARD
    assert decide_write(gi(**running, heater_planned=True)).write
    # hot water still blocks, planned heater or not
    assert decide_write(gi(**near, heater_planned=True, hw_active=True)).reason == Reason.HW_GUARD
    assert increase_blocked(gi(**near)) and not increase_blocked(gi(**near, heater_planned=True))


def test_guard_floor_emergency_unchanged() -> None:
    dec = decide_write(gi(t_in=18.0, requested=0, dm=-690.0, heater_on=True))
    assert dec.write and dec.emergency


def test_dm_terminal_charges_a_deficit_left_at_the_end() -> None:
    prob = build_problem(_saturated(dm_now=-900.0))
    sim = _sol(prob, prob.base).sim
    assert sim.trace.dm is not None
    if sim.trace.dm[-1] < DM_ON.heater_start + DM_ON.heater_hyst:
        assert sim.dm_term > 0
    calm = build_problem(inputs(fit=model(dm=DM_ON), dm_now=-50.0, heater_kw_now=0.0))
    assert _sol(calm, calm.base).sim.dm_term == 0.0


def test_now_is_a_whole_hour() -> None:
    assert NOW % 3600 == 0 and math.isfinite(NOW)


# --- v0.4.5 WP2: a compressor well below its max frequency is not at its capacity -----------------------------


def _field(**kw):
    """Indoor well below target, compressor at 40 % of its max frequency, DM far from the heater start, and a
    capacity fit biased low (the field case)."""
    dm = replace(DM_ON, heater_start=-1040.0, dm_per_step=50.0, heater_steps=13)
    fit = model(elec=replace(ELEC, u_cap_ref=12.0, k_e=0.1106), dm=dm)
    return inputs(t_out=3.0, fit=fit, dm_now=-200.0, heater_kw_now=0.0, t_in=19.5, settings={"authority": 2},
                  comfort_kw={"target": 21.0, "lower": 20.7, "upper": 21.8, "floor": 19.0}, max_freq_now=87 / 102,
                  **kw)  # fmt: skip


def test_live_headroom_lifts_the_near_term_capacity() -> None:
    d0 = drivers(_field(), 16)
    d1 = drivers(_field(freq_share_now=0.4), 16)
    assert d1.u_cap[0] > 2 * d0.u_cap[0]  # 40 % of max: there is room for well over twice the lift
    assert d1.u_cap[-1] == pytest.approx(d0.u_cap[-1])  # fades back into the fit after the first hours
    assert d1.u_cap_load[0] == pytest.approx(d0.u_cap[0])  # more capacity, not a cheaper kWh at high lift
    # no headroom: at (near) its max, idle (no evidence), or making hot water
    for share in (0.9, 0.05, None):
        assert drivers(_field(freq_share_now=share), 4).u_cap[0] == pytest.approx(d0.u_cap[0])
    assert drivers(_field(freq_share_now=0.4, hw_now=True), 4).u_cap[0] == pytest.approx(d0.u_cap[0])


def test_field_case_raises_instead_of_reporting_saturated() -> None:
    before = plan(_field(), ControlTier.MPC)
    assert before.reason == Reason.SATURATED  # the v0.4.4 behaviour on the biased fit
    r = plan(_field(freq_share_now=0.4), ControlTier.MPC)
    assert r.reason != Reason.SATURATED
    assert all(b.offset == b.base_offset for b in before.blocks[:4])  # v0.4.4: stays at base
    assert r.requested_offset >= r.blocks[0].base_offset
    assert max(b.offset - b.base_offset for b in r.blocks[:4]) >= 1  # v0.4.5: raises to recover
    assert not any(b.saturated for b in r.blocks[:4])

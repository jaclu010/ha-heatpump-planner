"""Local search: polish never worsens the exact cost, DM repair, robustness bump."""

from __future__ import annotations

import time
from dataclasses import replace

import numpy as np

from custom_components.heatpump_planner.core.baseline import simulate_policy
from custom_components.heatpump_planner.core.local_search import dm_repair, polish, robustness_bump
from custom_components.heatpump_planner.core.optimizer import DpSolution, solve_dp
from custom_components.heatpump_planner.core.planner import build_problem

from .plan_inputs import DM_ON, ELEC, inputs, model

LATER = time.monotonic() + 3600


def _sol(prob, offsets) -> DpSolution:
    offsets = np.asarray(offsets, dtype=np.int64)
    return DpSolution(offsets=offsets, caps={}, sim=simulate_policy(prob, offsets, {}))


def test_polish_never_increases_cost() -> None:
    rng = np.random.default_rng(11)
    fit = model(elec=replace(ELEC, u_cap_ref=24.0), dm=DM_ON)
    for _ in range(2):
        inp = inputs(
            price_values=rng.lognormal(0, 0.7, 152).tolist(), t_out=-12.0, fit=fit, dm_now=-520.0,
            settings={"authority": 2},
        )  # fmt: skip
        prob = build_problem(inp)
        for start in (solve_dp(prob, None), _sol(prob, prob.base)):
            out = polish(prob, start, 2, LATER)
            assert out.cost <= start.cost + 1e-9
            assert prob.feasible(out.offsets)


def test_polish_respects_deadline() -> None:
    prob = build_problem(inputs(price_values=[0.2, 3.0] * 76))
    start = _sol(prob, prob.base)
    assert polish(prob, start, 2, time.monotonic() - 1).offsets is start.offsets


def test_dm_repair_removes_crossing() -> None:
    fit = model(elec=replace(ELEC, u_cap_ref=26.0), dm=DM_ON)
    prob = build_problem(inputs(t_out=-15.0, fit=fit, dm_now=-560.0, settings={"authority": 2}))
    threshold = DM_ON.heater_start + prob.inp.settings.dm_margin
    raised = prob.base.copy()
    raised[:8] += 1
    start = _sol(prob, raised)
    assert start.sim.trace.dm.min() < threshold
    out, changed0, warnings = dm_repair(prob, start, prob.inp.settings.dm_margin, LATER)
    assert warnings == ()
    assert out.sim.trace.dm.min() >= threshold
    assert np.all(out.offsets <= raised) and out.offsets.sum() < raised.sum()
    assert changed0 == (out.offsets[0] != raised[0])


def test_dm_repair_warns_when_nothing_to_lower() -> None:
    fit = model(elec=replace(ELEC, u_cap_ref=15.0), dm=DM_ON)
    prob = build_problem(inputs(t_out=-15.0, fit=fit, dm_now=-650.0, settings={"authority": 1}))
    start = _sol(prob, prob.base)
    out, changed0, warnings = dm_repair(prob, start, prob.inp.settings.dm_margin, LATER)
    assert warnings == ("heater_expected",) and not changed0
    assert np.array_equal(out.offsets, prob.base)


def test_robustness_bump_on_pessimistic_breach() -> None:
    prob = build_problem(inputs(t_in=18.75, sigma=0.2, settings={"authority": 2}))
    start = _sol(prob, prob.base)
    out, bumped = robustness_bump(prob, start)
    assert bumped
    assert out.offsets[0] == prob.base[0] + 1 and out.offsets[1] >= prob.base[1] + 1
    calm = build_problem(inputs(t_in=20.0))
    same, bumped = robustness_bump(calm, _sol(calm, calm.base))
    assert not bumped and np.array_equal(same.offsets, calm.base)

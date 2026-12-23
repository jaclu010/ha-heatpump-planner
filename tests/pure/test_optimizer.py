"""DP optimizer: brute-force equality and the plan properties."""

from __future__ import annotations

import itertools
import math
import time
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.baseline import BIG, simulate_policy
from custom_components.heatpump_planner.core.optimizer import dp_model_cost, solve, solve_dp
from custom_components.heatpump_planner.core.planner import block_edges, build_problem
from custom_components.heatpump_planner.core.types import TariffContext

from .plan_inputs import NOW, inputs


def _transitions_ok(prob, offsets) -> bool:
    seq = np.concatenate([[prob.start], offsets])
    d = np.diff(seq)
    return bool(
        np.all(d <= prob.inp.settings.up_per_block) and np.all(-d <= prob.inp.settings.down_per_block)
    )


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_dp_equals_brute_force(seed: int) -> None:
    rng = np.random.default_rng(seed)
    inp = inputs(
        horizon_h=2,
        price_values=rng.uniform(0.2, 3.0, 8).round(2).tolist(),
        t_in=float(rng.uniform(19.2, 20.6)),
        settings={"authority": 1, "flex_scale": float(rng.choice([0.25, 1.0, 4.0]))},
    )
    prob = replace(build_problem(inp), grid_step=0.002)
    below = inp.t_in < 19.7  # below the band: upward recovery to base + 2 widens the action set
    assert (prob.N, prob.A) == (4, 4 if below else 3)
    sol = solve_dp(prob, None)
    costs = [
        dp_model_cost(prob, np.array(seq), None) for seq in itertools.product(prob.actions.tolist(), repeat=4)
    ]
    assert dp_model_cost(prob, sol.offsets, None) == pytest.approx(min(costs), abs=1e-6)


def test_dp_model_matches_exact_simulation_without_dm() -> None:
    inp = inputs(horizon_h=3, price_values=[1, 2, 0.5, 3] * 4)
    prob = build_problem(inp)
    plan = np.array([1, 0, -1, 0, 1, 0][: prob.N] + [0] * max(0, prob.N - 6))
    assert simulate_policy(prob, plan, None).total == pytest.approx(dp_model_cost(prob, plan, None), rel=1e-9)


def test_blocks_fine_then_hourly() -> None:
    edges = block_edges(NOW + 15 * 60, 36 * 4, 6.0, 30)
    widths = np.diff(edges + [36 * 4])
    assert widths[0] == 1  # :15 -> :30
    assert set(widths[1:14]) == {2}  # 30-min blocks until the first full hour >= now + 6 h
    assert set(widths[14:-1]) == {4}
    assert 40 <= len(edges) <= 44


def test_flat_price_stays_near_base_and_target() -> None:
    inp = inputs()
    prob = build_problem(inp)
    sol = solve_dp(prob, None)
    assert np.all(np.abs(sol.offsets - prob.base) <= 1)
    T = sol.sim.trace.T
    assert T.min() >= 19.6 and T.max() <= 20.3


def test_cheap_block_ahead_preheats() -> None:
    pv = [1.5] * 16 + [0.3] * 16 + [2.5] * 24 + [1.5] * 100
    prob = build_problem(inputs(price_values=pv))
    sol = solve_dp(prob, None)
    cheap = [k for k in range(prob.N) if 16 <= prob.block_lo[k] < 32]
    dear = [k for k in range(prob.N) if 32 <= prob.block_lo[k] < 56]
    assert np.mean(sol.offsets[cheap]) > np.mean(prob.base[cheap])
    assert np.mean(sol.offsets[dear]) < np.mean(prob.base[dear])
    assert sol.sim.trace.T[31] > 20.0


def test_expensive_block_coasts_within_band() -> None:
    pv = [1.0] * 8 + [4.0] * 16 + [1.0] * 130
    prob = build_problem(inputs(price_values=pv))
    sol = solve_dp(prob, None)
    dear = [k for k in range(prob.N) if 8 <= prob.block_lo[k] < 24]
    assert np.mean(sol.offsets[dear]) < np.mean(prob.base[dear])
    assert sol.sim.trace.T.min() >= prob.lower.min() - 0.05


def test_rate_limits_never_violated() -> None:
    rng = np.random.default_rng(7)
    for _ in range(3):
        pv = rng.lognormal(0, 0.8, 152).tolist()
        prob = build_problem(
            inputs(price_values=pv, settings={"authority": 3}, offset_now=float(rng.integers(-2, 3)))
        )
        sol = solve_dp(prob, None)
        assert _transitions_ok(prob, sol.offsets)
        assert prob.feasible(sol.offsets)


def test_quiet_cap_holds_base() -> None:
    n = 152
    quiet = [8 <= i < 40 for i in range(n)]
    pv = [2.0] * 8 + [0.2] * 32 + [2.5] * (n - 40)
    prob = build_problem(inputs(price_values=pv, comfort_kw={"quiet": quiet}))
    assert not prob.quiet_lifted.any()
    sol = solve_dp(prob, None)
    for k in range(prob.N):
        if prob.quiet[list(prob.slots_of(k))].any():
            assert sol.offsets[k] <= prob.base[k]
    free = build_problem(inputs(price_values=pv))
    assert solve_dp(free, None).offsets[3:8].max() > 0  # without the cap the cheap night preheats


def test_max_supply_excludes_hot_offsets() -> None:
    inp = inputs(price_values=[0.2] * 40 + [3.0] * 120, settings={"max_supply_c": 34.0})
    prob = build_problem(inp)
    sol = solve_dp(prob, None)
    ts = sol.sim.trace.ts
    lowest = prob.actions[0]
    hot = ts > 34.0 + 1e-9
    assert np.all(sol.offsets[prob.slot_block[hot]] == lowest)
    assert (prob.block_cost >= BIG / 2).any()


def test_floor_never_breached_when_feasible() -> None:
    pv = [5.0] * 64 + [0.5] * 100
    prob = build_problem(inputs(price_values=pv, t_in=19.0, settings={"flex_scale": 0.25}))
    sol = solve_dp(prob, None)
    assert sol.sim.trace.T.min() >= prob.floor.min()


def test_terminal_value_prevents_end_dump() -> None:
    warm = build_problem(inputs(price_values=[1.0] * 120 + [3.0] * 40))
    prob = replace(warm, warm=None)  # the terminal value alone (v0.4.6)
    with_term = solve_dp(prob, None)
    without = solve_dp(replace(prob, p_term=0.0), None)
    assert with_term.sim.trace.T[-1] > without.sim.trace.T[-1] + 0.05
    # v0.4.7: the value of warmth also keeps the end up without the terminal value
    assert solve_dp(replace(warm, p_term=0.0), None).sim.trace.T[-1] > without.sim.trace.T[-1] + 0.02
    flat = build_problem(inputs())
    assert solve_dp(flat, None).sim.trace.T[-1] >= flat.lower[-1]


def _tariff(n: int, free: float, base_kw: float = 2.0) -> TariffContext:
    return TariffContext(
        group_of_slot=("day",) * n, base_kw=(base_kw,) * n, free_cap={"day": free},
        rate={"day": 50.0}, top_n={"day": 1}, weight={"day": 1.0}, interval_s=3600,
    )  # fmt: skip


def test_tariff_solve_lowers_peak() -> None:
    n = 152
    pv = [0.3] * 16 + [2.0] * (n - 16)  # cheap first hours invite a preheat peak
    inp = inputs(price_values=pv, t_out=-10.0, t_in=19.6, settings={"authority": 3})
    assert solve_dp(build_problem(inp), None).sim.peaks == {}
    tariff_inp = replace(inp, tariff=_tariff(n, 0.0))
    prob = build_problem(tariff_inp)
    unconstrained = solve_dp(prob, None)
    p_hat = unconstrained.sim.peaks["day"]
    prob = build_problem(replace(tariff_inp, tariff=_tariff(n, p_hat - 0.4)))
    sol, solves, truncated = solve(prob, None, lambda s: s, time.monotonic() + 60)
    assert solves > 1 and not truncated
    assert sol.sim.peaks["day"] < p_hat - 0.1
    assert sol.caps


def test_single_solve_when_not_binding() -> None:
    n = 152
    inp = inputs(price_values=[1.0, 2.0] * 76, tariff=_tariff(n, 50.0))
    sol, solves, truncated = solve(build_problem(inp), None, lambda s: s, time.monotonic() + 60)
    assert solves == 1 and not truncated and sol.caps == {}


def test_deadline_truncation_flagged() -> None:
    n = 152
    inp = inputs(price_values=[0.3] * 16 + [2.0] * (n - 16), t_out=-10.0, t_in=19.6, tariff=_tariff(n, 0.5))
    _, solves, truncated = solve(build_problem(inp), None, lambda s: s, time.monotonic() - 1.0)
    assert truncated and solves == 1


def test_caps_hint_reuses_caps() -> None:
    n = 152
    inp = inputs(price_values=[1.0] * n, tariff=_tariff(n, 0.5), caps_hint={"day": 3.0, "other": 1.0})
    sol, solves, _ = solve(build_problem(inp), inp.caps_hint, lambda s: s, time.monotonic() + 60)
    assert solves == 1 and sol.caps == {"day": 3.0}


def test_solve_time_42_blocks_9_actions() -> None:
    inp = inputs(
        price_values=np.random.default_rng(3).lognormal(0, 0.6, 152).tolist(),
        settings={"offset_min": -4, "offset_max": 4, "authority": 4},
    )
    prob = build_problem(inp)
    assert prob.A == 9 and 40 <= prob.N <= 44
    t0 = time.perf_counter()
    solve_dp(prob, None)
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0  # the 1 s target is for CI x86; small ARM boards are ~5x slower
    assert math.isfinite(elapsed)

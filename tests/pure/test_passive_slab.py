"""v0.4.2 WP3: the slab as passive storage while its setpoint output is in shadow (or has no output).

The offsets are planned with the slab physically modelled: loops gated by the thermostats around the setpoint
in force, heat from the supply into the slab, coupling to upstairs; the setpoint is the entity's current
value and nothing is written. The exact simulation (which prices every candidate plan: polish, repair, bump,
the heater fixed point) sends part of a higher offset into the slab, values the heat stored there at the end
and charges overheating downstairs above its band. The DP holds the slab's heat per slot from a reference
run (a DP that let it follow each offset was tried for v0.4.2: it moved the reference between replans and
tripled the offset writes in the two-zone scenarios, see CHANGELOG)."""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from custom_components.heatpump_planner.core.baseline import simulate_policy
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.thermal import simulate
from custom_components.heatpump_planner.core.types import ControlTier

from .test_lower_plan import two_zone


def _shadow(**kw):
    return two_zone(optimize=False, preview=True, **kw)


def test_shadow_plans_with_the_slab_and_the_setpoint_in_force() -> None:
    inp = _shadow(setpoint_now=21.0)
    r = plan(inp, ControlTier.MPC)
    assert r.lower is not None and r.lower.joint and r.lower.trajectory and r.lower.slab
    assert all(b.setpoint_low == 21.0 for b in r.blocks)  # the offsets are planned with 21.0 held


def test_offset_increase_partly_heats_the_slab() -> None:
    inp = _shadow()
    prob = build_problem(inp)
    n = prob.n
    lo = simulate(inp.t_in, np.zeros(n), inp, prob.hw)
    hi = simulate(inp.t_in, np.full(n, 2.0), inp, prob.hw)
    assert hi.q_low is not None and lo.q_low is not None
    assert hi.q_low[:16].sum() > lo.q_low[:16].sum()  # more supply: more heat into the slab
    assert hi.t_slab[15] > lo.t_slab[15]


def test_stored_slab_heat_is_valued() -> None:
    """A warmer slab at the end is worth its later heat (the lower terminal value), not nothing."""
    inp = _shadow()
    prob = build_problem(inp)
    lo = simulate_policy(prob, prob.base, {})
    hi = simulate_policy(prob, np.minimum(prob.base + 1, prob.actions[-1]), {})
    assert hi.terminal_low < lo.terminal_low  # more stored heat: a larger credit (negative cost)


def test_overheating_downstairs_costs() -> None:
    """Holding a high setpoint (the room above its band) costs comfort in the exact simulation."""
    warm = _shadow(setpoint_now=23.0, t_low=21.5)
    ok = _shadow(setpoint_now=20.0, t_low=20.0)
    cw = simulate_policy(build_problem(warm), build_problem(warm).base, {})
    co = simulate_policy(build_problem(ok), build_problem(ok).base, {})
    assert cw.comfort_low > co.comfort_low


def test_shadow_never_changes_the_offsets_compared_with_off() -> None:
    a = plan(_shadow(), ControlTier.MPC)
    b = plan(replace(_shadow(), lower=replace(_shadow().lower, preview=False)), ControlTier.MPC)
    assert [x.offset for x in a.blocks] == [x.offset for x in b.blocks]

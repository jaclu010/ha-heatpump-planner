"""v0.4.7 WP2: the plan aims at the comfort target, and Flexibilitet scales how far it moves for price.

v0.4.6 only pulled the house towards the target by the weak quadratic tracking term inside the band, while every
kelvin lower saves heat-pump energy every hour: with a perfect model the plan settled ~0.1-0.3 K under the target
(the field: 0.3-1 K under on daily mean). The comfort cost now gives that steady-state saving back (W_WARM).
"""

from __future__ import annotations

import numpy as np
import pytest

from custom_components.heatpump_planner.core import planner as planner_mod
from custom_components.heatpump_planner.core.heatpump import elec_kw
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.thermal import drivers, neutral_u, warm_kw_per_k
from custom_components.heatpump_planner.core.types import ControlTier

from .plan_inputs import ELEC, HOUSE, NOW, inputs

BAND = {"target": 20.0, "lower": 19.2, "upper": 20.8, "floor": 18.5}  # band 0.8 / 0.8 as in the field


def _mean_t(res, hours: float) -> float:
    """Time-mean of the planned temperature over the next `hours`."""
    traj = [(t, v) for t, v in res.trajectory if t <= res.created + hours * 3600]
    return float(np.mean([v for _, v in traj]))


def test_marginal_electricity_per_kelvin() -> None:
    inp = inputs(t_out=0.0)
    d = drivers(inp, 8)
    pk = warm_kw_per_k(np.full(8, 20.0), d, HOUSE, ELEC)
    # by hand: the supply excess per K is a/b, through the electric model at its supply
    u0, u1 = (neutral_u(t, 0.0, 0.0, 0.0, float("nan"), 0.0, HOUSE) for t in (19.75, 20.25))
    p0, p1 = (
        float(elec_kw(np.array(u), np.array(t + u), 0.0, ELEC.u_cap_ref, ELEC))
        for u, t in ((u0, 19.75), (u1, 20.25))
    )
    assert pk == pytest.approx(np.full(8, (p1 - p0) / 0.5))
    assert 0.04 < pk[0] < 0.1  # about k_e·a/b
    # no heat needed (warm outside): no saving to give back
    warm_day = inputs(t_out=24.0)
    assert not warm_kw_per_k(np.full(8, 20.0), drivers(warm_day, 8), HOUSE, ELEC).any()


def test_problem_carries_the_value_of_warmth(monkeypatch: pytest.MonkeyPatch) -> None:
    prob = build_problem(inputs(t_out=0.0, comfort_kw=BAND))
    assert prob.warm is not None and (prob.warm > 0).all()
    # at the horizon's mean price (flat 1.0 here) per K of the marginal electricity
    pk = warm_kw_per_k(prob.target, prob.drv, HOUSE, ELEC)
    assert prob.warm == pytest.approx(1.0 * pk)
    monkeypatch.setattr(planner_mod, "W_WARM", 0.0)
    assert build_problem(inputs(t_out=0.0, comfort_kw=BAND)).warm is None


def test_two_zone_warmth_counts_only_the_outdoor_loss() -> None:
    """Planned jointly, the heat the upper zone loses to the floor-heated zone below is made up by the slab, so
    a colder upper zone saves only its outdoor loss: the value of warmth leaves the coupling out (with it the
    plan overheated the lower zone to warm the upper one, S20: 1.9 K·h above its band in 3 days, v0.4.6 0.4).
    With the lower zone only as an adjacent temperature the coupling stays in, as in the single-zone plan."""
    from dataclasses import replace

    from .test_lower_plan import FIT, two_zone

    coupled = replace(FIT, house=replace(HOUSE, e=0.004))
    joint = build_problem(two_zone(fit=coupled))
    alone = build_problem(two_zone(joint=False, fit=coupled))
    assert joint.warm is not None and alone.warm is not None
    p_mean = float(np.average(joint.price, weights=joint.drv.h))
    outdoor = warm_kw_per_k(joint.target, joint.drv, HOUSE, ELEC)
    assert joint.warm == pytest.approx(p_mean * outdoor)
    assert alone.warm == pytest.approx(p_mean * warm_kw_per_k(alone.target, alone.drv, coupled.house, ELEC))
    assert (alone.warm > joint.warm * 1.2).all()


def test_flat_prices_hold_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """At the target with flat prices the plan holds it; v0.4.6 planned the house down inside the band."""
    res = plan(inputs(t_out=0.0, t_in=20.0, comfort_kw=BAND), ControlTier.MPC)
    assert _mean_t(res, 24) == pytest.approx(20.0, abs=0.05)
    monkeypatch.setattr(planner_mod, "W_WARM", 0.0)
    old = plan(inputs(t_out=0.0, t_in=20.0, comfort_kw=BAND), ControlTier.MPC)
    assert _mean_t(old, 24) < 20.0 - 0.08


def test_below_the_target_inside_the_band_recovers(monkeypatch: pytest.MonkeyPatch) -> None:
    """0.6 K under the target, inside the band, flat prices (the field case): the plan raises the house; v0.4.6
    held its base and left it there (reason hold_target)."""
    res = plan(inputs(t_out=0.0, t_in=19.4, comfort_kw=BAND), ControlTier.MPC)
    assert res.requested_offset > 0 and res.blocks[0].offset > res.blocks[0].base_offset
    end = [v for t, v in res.trajectory if t <= res.created + 24 * 3600][-1]
    monkeypatch.setattr(planner_mod, "W_WARM", 0.0)
    old = plan(inputs(t_out=0.0, t_in=19.4, comfort_kw=BAND), ControlTier.MPC)
    old_end = [v for t, v in old.trajectory if t <= old.created + 24 * 3600][-1]
    assert end > old_end + 0.15 and end > 19.8


def test_flexibility_trades_comfort_for_cost() -> None:
    """Cheaper for 12 h, then dearer for 12 h. Flexibilitet 0 keeps the house close to the target, 50 moves it
    for price around the target (the mean stays there), 100 also lets it run cooler for money."""
    n = 36 * 4 + 8
    vals = [0.8] * 48 + [1.2] * 48 + [1.0] * (n - 96)
    swing, mean = {}, {}
    for flex in (4.0, 1.0, 0.25):  # Flexibilitet 0, 50, 100
        res = plan(
            inputs(t_out=0.0, t_in=20.0, price_values=vals, comfort_kw=BAND, settings={"flex_scale": flex}),
            ControlTier.MPC,
        )
        temps = [v for t, v in res.trajectory if t <= NOW + 24 * 3600]
        swing[flex], mean[flex] = max(temps) - min(temps), float(np.mean(temps)) - 20.0
    assert swing[4.0] < swing[1.0] - 0.1
    assert abs(mean[4.0]) < 0.05 and abs(mean[1.0]) < 0.05
    assert mean[0.25] < mean[1.0] - 0.05


def test_above_the_target_heat_still_costs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The value of warmth counts only below the target: 0.4 K above it the plan lets the house cool (coasts
    under its base). Given back on both sides it coasted less: warmth above the target is no comfort to buy."""
    res = plan(inputs(t_out=0.0, t_in=20.4, comfort_kw=BAND), ControlTier.MPC)
    assert res.blocks[0].offset < res.blocks[0].base_offset
    monkeypatch.setattr(planner_mod, "WARM_BELOW_ONLY", False)
    both = plan(inputs(t_out=0.0, t_in=20.4, comfort_kw=BAND), ControlTier.MPC)
    assert res.blocks[0].offset < both.blocks[0].offset  # it coasted less and held the house warmer
    assert _mean_t(res, 24) < _mean_t(both, 24) - 0.05

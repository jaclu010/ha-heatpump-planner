"""End-to-end plan(): determinism, tiers, reasons, explain vars, fallbacks."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.planner import plan
from custom_components.heatpump_planner.core.types import ControlTier, HwBlock, Reason, TariffContext

from .plan_inputs import DM_ON, ELEC, HOUSE, NOW, inputs, model, prices

VARIED = [2.5] * 8 + [0.6] * 24 + [3.0] * 16 + [1.2] * 120


def same(a, b) -> bool:
    return replace(a, solve_ms=0.0) == replace(b, solve_ms=0.0)


@pytest.fixture(scope="module")
def varied():
    inp = inputs(price_values=VARIED)
    return inp, plan(inp, ControlTier.MPC)


def test_deterministic(varied) -> None:
    inp, first = varied
    assert same(first, plan(inp, ControlTier.MPC))


def test_mpc_result_shape(varied) -> None:
    inp, r = varied
    assert r.tier == ControlTier.MPC and r.created == inp.now
    assert r.blocks[0].start == NOW and r.blocks[-1].end == NOW + 36 * 3600
    assert all(a.end == b.start for a, b in zip(r.blocks, r.blocks[1:], strict=False))
    assert len(r.trajectory) == 144 and r.trajectory[0][0] == NOW + 900
    assert r.requested_offset == r.blocks[0].offset
    assert r.authority == inp.settings.authority
    for v in (r.expected_cost, r.baseline_cost, r.expected_cost_24h, r.baseline_cost_24h, r.comfort_cost):
        assert math.isfinite(v)
    assert r.solves == 1 and not r.truncated and r.caps == {}
    assert r.reason == r.blocks[0].reason and r.explanation and r.explain_vars["reason"] == str(r.reason)
    assert r.min_dm is None and r.heater_kwh >= 0


def test_reasons_follow_prices(varied) -> None:
    _, r = varied
    assert r.requested_offset < r.blocks[0].base_offset
    assert r.reason == Reason.COAST_EXPENSIVE
    cheap = plan(inputs(price_values=[0.4] * 16 + [2.5] * 40 + [1.2] * 120), ControlTier.MPC)
    assert cheap.requested_offset > cheap.blocks[0].base_offset
    assert cheap.reason == Reason.PREHEAT_CHEAP
    assert cheap.expected_cost_24h <= cheap.baseline_cost_24h + 1e-6


def test_rule_tier_hint() -> None:
    r = plan(inputs(price_values=[0.2] + [1.0 + (i % 8) * 0.1 for i in range(170)]), ControlTier.RULE)
    assert r.tier == ControlTier.RULE and len(r.blocks) == 1
    assert (r.requested_offset, r.reason) == (1, Reason.PREHEAT_CHEAP)
    assert r.warnings == () and r.explanation.startswith("Offset +1")


def test_exception_gives_rule_fallback() -> None:
    broken = inputs(fit=model(house=replace(HOUSE, b=0.0)), ts_now=33.0)
    r = plan(broken, ControlTier.MPC)
    assert r.tier == ControlTier.RULE and "solver_fallback" in r.warnings
    assert r.requested_offset >= broken.settings.fallback_offset


def test_never_raises_on_empty_inputs() -> None:
    inp = inputs()
    empty = replace(
        inp, prices=prices([], inp.now), weather=replace(inp.weather, t_out=(), wind=(), ghi=(), cloud=())
    )
    auth = empty.settings.authority
    r = plan(empty, ControlTier.MPC)
    assert r.tier in (ControlTier.MPC, ControlTier.RULE)
    assert -auth <= r.requested_offset <= auth  # base is 0
    r = plan(empty, ControlTier.RULE)
    assert r.tier == ControlTier.RULE and r.requested_offset >= 0
    assert r.reason == Reason.PRICES_SHORT


@pytest.mark.parametrize(("t_in", "sigma"), [(math.nan, 0.1), (20.0, math.inf)])
def test_mpc_with_unknown_indoor_falls_back_to_rule(t_in: float, sigma: float) -> None:
    r = plan(inputs(t_in=t_in, sigma=sigma, offset_now=1.0), ControlTier.MPC)
    assert r.tier == ControlTier.RULE and "solver_fallback" in r.warnings
    assert r.reason == Reason.INDOOR_UNKNOWN
    assert r.requested_offset >= 0  # never below base while blind


def test_quiet_night_holds_base() -> None:
    n = 152
    quiet = [i < 24 for i in range(n)]
    r = plan(inputs(price_values=[0.2] * 24 + [2.5] * 128, comfort_kw={"quiet": quiet}), ControlTier.MPC)
    quiet_blocks = [b for b in r.blocks if b.quiet]
    assert quiet_blocks and all(b.offset <= b.base_offset for b in quiet_blocks)
    assert r.reason == Reason.QUIET_NIGHT


def test_hot_water_boost_now() -> None:
    boost = HwBlock(start=NOW, end=NOW + 3600, kwh=1.5, planned_at=NOW, locked=True)
    r = plan(inputs(hw_blocks=(boost,)), ControlTier.MPC)
    assert r.blocks[0].hw and r.reason == Reason.HW_BOOST
    assert r.blocks[0].e_kwh == pytest.approx(1.5 * 0.5, rel=0.05)


def test_deadline_truncates() -> None:
    r = plan(inputs(price_values=VARIED, deadline_s=0.0), ControlTier.MPC)
    assert r.tier == ControlTier.MPC and r.truncated


def test_tariff_sweep_and_caps_hint() -> None:
    n = 152

    def ctx(free: float) -> TariffContext:
        return TariffContext(
            ("day",) * n, (1.0,) * n, {"day": free}, {"day": 50.0}, {"day": 1}, {"day": 1.0}, 3600
        )

    inp = inputs(price_values=[0.3] * 16 + [2.0] * 136, t_out=-10.0, t_in=19.6, settings={"authority": 3})
    free_run = plan(replace(inp, tariff=ctx(50.0)), ControlTier.MPC)
    assert free_run.solves == 1 and free_run.caps == {}

    def peak(r) -> float:
        return 1.0 + max(b.e_kwh * 3600 / (b.end - b.start) for b in r.blocks)

    tight = replace(inp, tariff=ctx(peak(free_run) - 0.5))
    r = plan(tight, ControlTier.MPC)
    assert r.solves > 1 and r.caps
    assert peak(r) < peak(free_run) - 0.1
    hinted = plan(replace(tight, caps_hint=r.caps), ControlTier.MPC)
    assert hinted.solves == 1 and hinted.caps == r.caps


def test_dm_enabled_plan() -> None:
    fit = model(elec=replace(ELEC, u_cap_ref=24.0), dm=DM_ON)
    inp = inputs(price_values=VARIED, t_out=-12.0, fit=fit, dm_now=-450.0,
                 prev_plan_offsets=tuple((NOW + i * 900, 1) for i in range(8)))  # fmt: skip
    r = plan(inp, ControlTier.MPC)
    assert r.tier == ControlTier.MPC and r.min_dm is not None
    assert all(b.dm_end is not None for b in r.blocks)
    assert np.isfinite(r.expected_cost)


def test_base_clamped_reasons() -> None:
    """The neutral (0) lies outside [offset_min, offset_max]: block 0 is held at the limit and says so."""
    low = plan(inputs(settings={"offset_min": 1, "offset_max": 3, "authority": 1}), ControlTier.MPC)
    assert low.blocks[0].base_offset == 1 and low.requested_offset == 1
    assert low.reason == Reason.BASE_CLAMPED_LOW
    assert "lowest allowed offset +1" in low.explanation
    assert all(b.reason != Reason.HOLD_TARGET for b in low.blocks if b.offset == b.base_offset == 1)
    high = plan(inputs(settings={"offset_min": -3, "offset_max": -1, "authority": 1}), ControlTier.MPC)
    assert high.reason == Reason.BASE_CLAMPED_HIGH and high.requested_offset == -1
    rule = plan(
        inputs(t_in=20.5, settings={"offset_min": 1, "offset_max": 3, "authority": 1}), ControlTier.RULE
    )
    assert rule.reason == Reason.BASE_CLAMPED_LOW
    inside = plan(inputs(), ControlTier.MPC)
    assert inside.reason == Reason.HOLD_TARGET  # the neutral inside the range: no clamp reason


def test_coast_only_below_base() -> None:
    from custom_components.heatpump_planner.core.explain import block_reason

    r = plan(inputs(price_values=VARIED), ControlTier.MPC)
    b = r.blocks[0]
    assert block_reason(
        replace(b, offset=b.base_offset), None, 20.0, 21.0, False, False, False, 0.5, 2.0
    ) in (Reason.HOLD_TARGET,)


def test_recovery_below_band_reaches_base_plus_two_at_low_trust() -> None:
    """Below the comfort band the plan may go to base + 2 at authority 1; above it base + 1 stays the cap."""
    cold = plan(inputs(t_in=19.2, price_values=[0.3] * 200, settings={"authority": 1}), ControlTier.MPC)
    early = [b for b in cold.blocks if b.start < NOW + 3 * 3600]
    assert cold.requested_offset == cold.blocks[0].base_offset + 1  # one step per block from the current 0
    assert max(b.offset - b.base_offset for b in early) == 2
    warm = plan(inputs(t_in=19.8, price_values=[0.3] * 200, settings={"authority": 1}), ControlTier.MPC)
    assert max(b.offset - b.base_offset for b in warm.blocks) <= 1
    late = [b for b in cold.blocks if b.start >= NOW + 3 * 3600]
    assert all(b.offset - b.base_offset <= 1 for b in late)  # only the first hours recover past the cap


def test_base_hysteresis_keeps_the_last_plans_base() -> None:
    from custom_components.heatpump_planner.core.planner import base_with_hysteresis

    starts = np.array([0, 900, 1800])
    neutral = np.array([-1.55, -1.3, -0.6])
    assert list(base_with_hysteresis(neutral, starts, ())) == [-2, -1, -1]
    prev = ((0, -1), (900, -2), (1800, -2))
    # -1.55 is within 0.75 of -1 and -1.3 of -2: kept; -0.6 is 1.4 from -2: re-rounded
    assert list(base_with_hysteresis(neutral, starts, prev)) == [-1, -2, -1]
    r = plan(inputs(prev_plan_bases=((NOW, 1),)), ControlTier.MPC)
    assert r.blocks[0].base_offset == 0  # neutral 0 is 1.0 from 1: beyond the hysteresis

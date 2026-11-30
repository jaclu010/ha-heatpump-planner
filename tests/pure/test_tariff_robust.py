"""v0.3 WP2: meter rows spanning gaps or above the physical limit, dropping peaks, and the peak forecast
(hot-water extra and heater risk) that keeps the optimizer from stacking pump load on likely peaks."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.baseline import simulate_policy
from custom_components.heatpump_planner.core.planner import build_problem, peak_risk_kw, plan
from custom_components.heatpump_planner.core.tariff import clean_meter_rows, drop_peaks
from custom_components.heatpump_planner.core.types import ControlTier, PeakState, TariffContext

from .plan_inputs import DM_ON, ELEC, inputs, model

H = 3600


def test_energy_row_after_missing_rows_is_a_gap() -> None:
    rows = [(0, 1.0), (H, 2.0), (2 * H, 2.5), (50 * H, 153.0), (51 * H, 2.0)]
    kept, rejected = clean_meter_rows(rows, H, 17.3, energy=True)
    assert kept == [(H, 2.0), (2 * H, 2.5), (51 * H, 2.0)]
    assert rejected == [(0, 1.0, "gap"), (50 * H, 153.0, "gap")]  # the first row has no predecessor


def test_zero_filled_hours_then_spike_is_a_gap() -> None:
    """After a database restore the recorder fills the lost hours with 'no change'; the next hour has it all."""
    rows = [(i * H, 2.0) for i in range(10)] + [((10 + i) * H, 0.0) for i in range(8)]
    rows += [(18 * H, 12.0), (19 * H, 2.1)]  # 8 lost hours at ~1.5 kW: 12 kW, below the physical limit
    kept, rejected = clean_meter_rows(rows, H, 17.3, energy=True)
    assert (18 * H, 12.0, "gap") in rejected and (19 * H, 2.1) in kept
    # a solar house: zero import all day, then a real evening peak (4.5 kW) is kept
    rows2 = [(i * H, 2.0) for i in range(10)] + [((10 + i) * H, 0.0) for i in range(7)] + [(17 * H, 4.5)]
    assert (17 * H, 4.5) in clean_meter_rows(rows2, H, 17.3, energy=True)[0]
    # 5-minute rows: 45 minutes of zero import is no gap
    rows3 = (
        [(i * 300, 1.0) for i in range(20)] + [((20 + i) * 300, 0.0) for i in range(9)] + [(29 * 300, 6.0)]
    )
    assert (29 * 300, 6.0) in clean_meter_rows(rows3, 300, 17.3, energy=True)[0]


def test_power_meter_rows_only_limit_checked() -> None:
    rows = [(0, 1.0), (5 * H, 3.0), (6 * H, 40.0)]
    kept, rejected = clean_meter_rows(rows, H, 17.3, energy=False)
    assert kept == [(0, 1.0), (5 * H, 3.0)] and rejected == [(6 * H, 40.0, "limit")]


def test_drop_peaks() -> None:
    st = PeakState("2026-11", {"day": ((1, 153.0), (2, 4.0)), "night": ((3, 2.0),)}, {"day": 3.0})
    out, dropped = drop_peaks(st, lambda g, ts, kw: kw < 20)
    assert dropped == [("day", 1, 153.0)]
    assert out.peaks == {"day": ((2, 4.0),), "night": ((3, 2.0),)} and out.prev_period_nth == {"day": 3.0}
    same, none = drop_peaks(st, lambda *a: True)
    assert same is st and none == []


def test_peak_risk_terms() -> None:
    n = 8
    inp = inputs(peak_extra_kw=(1.0, 0.5, float("nan")))
    assert peak_risk_kw(inp, np.zeros(n), n).tolist() == [1.0, 0.5] + [0.0] * 6
    dm_inp = inputs(fit=model(dm=DM_ON), dm_now=-650.0)
    rho = np.linspace(0.0, 1.0, n)
    # heater risk: ρ × heater_step_kw (0.5) × 1 step
    assert peak_risk_kw(dm_inp, rho, n) == pytest.approx(rho * 0.5)
    assert peak_risk_kw(replace(dm_inp, dm_now=None), rho, n).tolist() == [0.0] * n  # no DM input: no term


def _ctx(n: int, free: float) -> TariffContext:
    return TariffContext(("day",) * n, (1.0,) * n, {"day": free}, {"day": 50.0}, {"day": 1}, {"day": 1.0}, H)


def test_extra_reaches_the_tariff_base() -> None:
    n = 152
    inp = inputs(tariff=_ctx(n, 5.0), peak_extra_kw=(2.0,) * 4)
    prob = build_problem(inp)
    assert prob.tariff is not None
    assert prob.tariff.peak_base[:4] == pytest.approx([3.0] * 4) and prob.tariff.peak_base[
        4
    ] == pytest.approx(1.0)
    assert prob.tariff.base_kw[:4] == pytest.approx([1.0] * 4)  # the expected base load stays as it is


def test_reported_charge_ignores_the_risk() -> None:
    """The risk shapes the plan; the reported tariff cost and the savings use the expected base load."""
    n = 152
    base = inputs(price_values=[0.3] * 16 + [2.0] * 136, t_out=-10.0, t_in=19.6, settings={"authority": 3})
    inp = replace(base, tariff=_ctx(n, 3.0), peak_extra_kw=(1.5,) * 8)
    prob = build_problem(inp)
    sim = simulate_policy(prob, prob.base, None, hold=False)
    assert sim.charge > sim.charge_expected  # the risk raises the charge the candidates are compared with ...
    no_risk = simulate_policy(build_problem(replace(inp, peak_extra_kw=())), prob.base, None, hold=False)
    assert sim.charge_expected == pytest.approx(no_risk.charge)  # ... but not the one that is reported
    r = plan(inp, ControlTier.MPC)
    assert r.baseline_cost_24h == pytest.approx(
        plan(replace(inp, peak_extra_kw=()), ControlTier.MPC).baseline_cost_24h
    )


def test_optimizer_avoids_stacking_on_a_likely_peak() -> None:
    """Cheap first 4 h: the plan preheats there. A likely hot-water peak in the first 2 h (extra kW) makes
    it move that load out of those hours rather than set a new month peak."""
    n = 152
    base = inputs(price_values=[0.3] * 16 + [2.0] * 136, t_out=-10.0, t_in=19.6, settings={"authority": 3},
                  fit=model(elec=ELEC))  # fmt: skip
    free_run = plan(replace(base, tariff=_ctx(n, 50.0)), ControlTier.MPC)
    peak = 1.0 + max(b.e_kwh * H / (b.end - b.start) for b in free_run.blocks)

    def first_2h(r) -> float:
        return sum(b.e_kwh for b in r.blocks if b.start < base.now + 2 * H)

    plain = plan(replace(base, tariff=_ctx(n, peak)), ControlTier.MPC)
    risky = plan(replace(base, tariff=_ctx(n, peak), peak_extra_kw=(1.5,) * 8), ControlTier.MPC)
    assert first_2h(risky) < first_2h(plain) - 0.1

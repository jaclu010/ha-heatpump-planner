"""v0.4 WP1: the lower-zone (slab) model, its identification and the two-zone simulation."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import zones
from custom_components.heatpump_planner.core.bins import TrainingBins, TrainingBuffer
from custom_components.heatpump_planner.core.heatpump import heat_kw_per_k, hp_kw
from custom_components.heatpump_planner.core.identify import default_priors, run_fit
from custom_components.heatpump_planner.core.identify_lower import fit_lower, heat_estimate
from custom_components.heatpump_planner.core.thermal import simulate, two_zone
from custom_components.heatpump_planner.core.types import LowerZoneInputs, TrustLevel

from .plan_inputs import ELEC, inputs, model
from .synth_two_zone import Truth, make

TRUTH = Truth()
COP = 3.85  # the synthetic pump's COP at 35 °C supply
ELEC_T = replace(ELEC, p0=TRUTH.p0, k_e=TRUTH.k_em / COP, gamma=0.07 / COP, cop_ref=COP, p_hw=1.8)
PRIOR = zones.prior(1 / 8)


@pytest.fixture(scope="module")
def run10():
    return make(10)


def lower_inputs(**kw) -> LowerZoneInputs:
    base = {
        "t_low": 20.5, "t_low_sigma": 0.1, "t_slab": None, "g_now": None, "setpoint_now": 20.5, "target": 20.5, "band_below": 0.8,
        "band_above": 0.8, "floor": 19.0, "sp_min": 18.0, "sp_max": 23.0, "sp_step": 0.5, "deltas": (-1.0, 0.0, 1.0, 2.0),
        "block_h": 2.0, "min_interval_s": 3600, "max_writes_day": 12, "switch_cost": 0.05, "joint": True,
    }  # fmt: skip
    base.update(kw)
    return LowerZoneInputs(**base)


# --- model -------------------------------------------------------------------------------------------------


def test_thermostat_band_and_open_share() -> None:
    p = replace(PRIOR, band=0.5)
    assert zones.thermostat(20.0, 20.0, p) == pytest.approx(1 / 8 + 7 / 8 * 0.5)
    assert zones.thermostat(20.0, 21.0, p) == pytest.approx(1 / 8)  # closed: only the open loop
    assert zones.thermostat(20.0, 19.0, p) == pytest.approx(1.0)


def test_step_charges_slab_and_no_flow_during_hot_water() -> None:
    slab, room, q, _ = zones.step(np.array(24.0), np.array(20.0), 30.0, 0.0, 20.0, 0.0, PRIOR, 0.25, sp=22.0)
    slab0, room0, q0, _ = zones.step(
        np.array(24.0), np.array(20.0), 30.0, 0.0, 20.0, 0.0, PRIOR, 0.25, sp=18.0
    )
    assert q > q0 > 0 and slab > slab0 and room > room0  # open loops charge the slab faster
    _, _, q_hw, _ = zones.step(np.array(24.0), np.array(20.0), 30.0, 0.0, 20.0, 1.0, PRIOR, 0.25, sp=22.0)
    assert float(q_hw) == 0.0
    # a cold supply never extracts heat from the slab
    _, _, q_cold, _ = zones.step(np.array(24.0), np.array(20.0), 22.0, 0.0, 20.0, 0.0, PRIOR, 0.25, sp=22.0)
    assert float(q_cold) == 0.0


def test_slab_steady_holds_room() -> None:
    slab = zones.slab_steady(20.0, -5.0, 20.0, PRIOR)
    p = replace(PRIOR, k_w=0.0)  # no water: the steady slab alone holds the room for a while
    _, room, _, _ = zones.step(np.array(slab), np.array(20.0), 0.0, -5.0, 20.0, 0.0, p, 0.25, sp=20.0)
    assert float(room) == pytest.approx(20.0, abs=0.01)


def test_loop_opening_aggregation() -> None:
    assert zones.loop_opening([1.0, 0.0, 1.0, 0.0], 0.0) == pytest.approx(0.5)
    assert zones.loop_opening([0.0] * 7, 1 / 8) == pytest.approx(1 / 8)
    assert zones.loop_opening([], 0.2) is None
    assert zones.zone_mean([(20.0, 0.5, 1.0), (21.0, 0.0, 0.0)]) == pytest.approx(20.5)
    assert zones.zone_mean([(20.0, 0.0, 0.0), (21.0, 0.0, 0.0)]) == pytest.approx(20.5)


# --- identification ------------------------------------------------------------------------------------------


def test_fit_recovers_heat_split(run10) -> None:
    b = run10.bins
    p, rep = fit_lower(b, b.cols["t_in"], b.cols["ts_calc"], PRIOR, TRUTH.sp, ELEC_T)
    assert p.identified and p.trust >= TrustLevel.LOW
    assert rep["kappa"] == pytest.approx(TRUTH.k_em, rel=0.1)  # radiators' heat per K
    q = heat_estimate(b, b.cols["t_in"], b.cols["ts_calc"], p, TRUTH.sp)
    assert np.nanmean(q) == pytest.approx(run10.q_low.mean(), rel=0.1)
    assert abs(rep["heat_err"]) < 0.05


def test_adding_lower_zone_removes_energy_underprediction(run10) -> None:
    """v0.3 heats only the radiators through the COP model and under-predicts the pump's electricity by the
    slab's share; v0.4 adds the slab's heat and matches within a few percent."""
    b = run10.bins
    p, rep = fit_lower(b, b.cols["t_in"], b.cols["ts_calc"], PRIOR, TRUTH.sp, ELEC_T)
    q = heat_estimate(b, b.cols["t_in"], b.cols["ts_calc"], p, TRUTH.sp)
    ts, hw, t_out = b.cols["ts_calc"], b.cols["hw"], b.cols["t_out"]
    u_up = (1 - hw) * np.maximum(ts - b.cols["t_in"], 0)
    sel = np.isfinite(q)

    def predicted(elec, q_kw) -> float:
        ke = heat_kw_per_k(elec)
        return float(sum(hp_kw(u_up[i] + q_kw[i] / ke, ts[i], t_out[i], hw[i], math.inf, elec)
                         for i in np.flatnonzero(sel)))  # fmt: skip

    truth = float(run10.p_true[sel].sum())
    v03 = predicted(ELEC_T, np.zeros(len(q))) / truth
    elec04 = replace(ELEC_T, k_e=rep["kappa"] / ELEC_T.cop_ref)
    v04 = predicted(elec04, q) / truth
    assert v03 < 0.8  # systematic under-prediction without the slab
    assert v04 == pytest.approx(1.0, abs=0.06)


def test_fit_fallbacks(run10) -> None:
    b = run10.bins
    short = TrainingBins(b.t[:150], b.dt_h[:150], {k: v[:150] for k, v in b.cols.items()})
    reasons: list[str] = []
    p, _ = fit_lower(short, short.cols["t_in"], short.cols["ts_calc"], PRIOR, 20.5, ELEC_T, reasons=reasons)
    assert not p.identified and reasons == ["lower_few_rows"]
    no_power = TrainingBins(b.t, b.dt_h, {**b.cols, "p_hp_kw": np.full(len(b.t), np.nan)})
    reasons = []
    p, _ = fit_lower(no_power, b.cols["t_in"], b.cols["ts_calc"], PRIOR, 20.5, ELEC_T, reasons=reasons)
    assert not p.identified and reasons == ["lower_no_power"]
    reasons = []
    p, _ = fit_lower(TrainingBins(b.t[:0], b.dt_h[:0], {}), b.cols["t_in"][:0], b.cols["ts_calc"][:0], PRIOR,
                     20.5, ELEC_T, reasons=reasons)  # fmt: skip
    assert not p.identified and reasons == ["lower_no_data"]


def _buffer(run) -> TrainingBuffer:
    b = run.bins
    buf = TrainingBuffer()
    keys = [k for k in b.cols if k != "t_in"]
    buf.extend([{"t": int(t), **{k: float(b.cols[k][i]) for k in keys}} for i, t in enumerate(b.t)])
    last = None
    for i, t in enumerate(b.t):
        v = float(b.cols["t_in"][i])
        if v != last:
            buf.add_indoor("sensor.up", int(t) + 450, v)
            last = v
    return buf


def test_run_fit_with_and_without_lower_zone(run10) -> None:
    buf = _buffer(run10)
    pri = replace(default_priors("exhaust_air", 5.0, 40.0, True), elec=ELEC_T)
    prev = model()
    now = int(run10.bins.t[-1]) + 900
    fit0, rep0 = run_fit(buf, prev, pri, [], None, "UTC", now)
    assert fit0.lower is None and "lower" not in rep0  # no lower zone: v0.3 path
    fit1, rep1 = run_fit(buf, prev, pri, [], None, "UTC", now, lower_prior=PRIOR, lower_sp=TRUTH.sp)
    assert fit1.lower is not None and fit1.lower.identified, rep1["lower"]
    assert heat_kw_per_k(fit1.elec) == pytest.approx(TRUTH.k_em, rel=0.15)
    assert fit0.curve == fit1.curve
    # v0.4.7: stored with the fit, and the joint electric model has the prior's COP shape (the single-zone
    # fit's p0 and curvature absorb the floor's heat)
    assert fit1.lower.kappa == pytest.approx(heat_kw_per_k(fit1.elec)) and fit1.lower.fitted_at == now
    assert rep1["lower"]["fit"] == "fresh" and rep1["lower"]["fitted_at"] == now
    assert (fit1.elec.p0, fit1.elec.gamma, fit1.elec.eta) == (ELEC_T.p0, ELEC_T.gamma, ELEC_T.eta)
    # a failing night keeps the identified fit; without one the prior (not identified) comes back
    empty = TrainingBuffer()
    kept, _ = run_fit(empty, fit1, pri, [], None, "UTC", now, lower_prior=PRIOR)
    assert kept.lower is not None
    fresh, _ = run_fit(_buffer(make(2)), prev, pri, [], None, "UTC", now, lower_prior=PRIOR)
    assert fresh.lower is not None and not fresh.lower.identified


def test_kept_lower_fit_keeps_kappa_in_the_electric_model(run10) -> None:
    """v0.4.7: a night whose lower fit fails keeps the identified one and its κ (re-estimated alone from the
    heat balance), so the planner does not count the floor's heat twice; also for a fit stored before κ."""
    pri = replace(default_priors("exhaust_air", 5.0, 40.0, True), elec=ELEC_T)
    now = int(run10.bins.t[-1]) + 900
    fit1, _ = run_fit(
        _buffer(run10), model(), pri, [], None, "UTC", now, lower_prior=PRIOR, lower_sp=TRUTH.sp
    )
    short = make(2)  # too few days for a fresh lower fit
    for stored in (fit1, replace(fit1, lower=replace(fit1.lower, kappa=math.nan, fitted_at=0))):
        kept, rep = run_fit(
            _buffer(short), stored, pri, [], None, "UTC", now, lower_prior=PRIOR, lower_sp=TRUTH.sp
        )
        lower = rep["lower"]
        assert "lower_few_rows" in lower["reasons"] and lower["fit"] == "kept", lower
        assert kept.lower.identified and kept.lower.fitted_at == stored.lower.fitted_at
        assert lower["kappa_kept"] == pytest.approx(TRUTH.k_em, rel=0.2)
        assert heat_kw_per_k(kept.elec) == pytest.approx(kept.lower.kappa)


# --- two-zone simulation -------------------------------------------------------------------------------------


def _two_zone_inputs(joint: bool = True, **lz):
    fit = replace(model(), lower=replace(PRIOR, identified=True, trust=TrustLevel.HIGH))
    return inputs(t_out=-5.0, fit=fit, lower=lower_inputs(joint=joint, **lz), t_adj_now=20.5)


def test_simulate_without_joint_lower_is_v03() -> None:
    inp = _two_zone_inputs(joint=False)
    plain = replace(inp, lower=None, model=replace(inp.model, lower=None))
    assert not two_zone(inp)
    n = 40
    a = simulate(20.0, np.zeros(n), inp, np.zeros(n))
    b = simulate(20.0, np.zeros(n), plain, np.zeros(n))
    assert np.array_equal(a.T, b.T) and np.array_equal(a.p_el, b.p_el) and a.t_low is None


def test_simulate_two_zone_energy_and_setpoint() -> None:
    inp = _two_zone_inputs()
    assert two_zone(inp)
    n = 96
    single = simulate(20.0, np.zeros(n), replace(inp, lower=None), np.zeros(n))
    hold = simulate(20.0, np.zeros(n), inp, np.zeros(n))
    assert hold.t_low is not None and hold.q_low is not None
    assert hold.p_el.sum() > single.p_el.sum()  # the slab's heat costs electricity
    up = simulate(20.0, np.zeros(n), inp, np.zeros(n), lower_sp=np.full(n, 22.5))
    assert up.q_low[:16].sum() > hold.q_low[:16].sum()  # a higher setpoint opens the loops
    assert up.t_low[-1] > hold.t_low[-1] and up.t_slab[16] > hold.t_slab[16]
    batch = simulate(np.full(2, 20.0), np.zeros((2, n)), inp, np.zeros(n),
                     lower_sp=np.vstack([np.full(n, 20.5), np.full(n, 22.5)]))  # fmt: skip
    assert np.allclose(batch.t_low[1], up.t_low) and np.allclose(batch.p_el[0], hold.p_el)


def test_step_exact_crossing_with_per_plan_adjacent_and_capacity() -> None:
    """Regression: a regime crossing with a per-plan adjacent temperature and capacity (two-zone batch)."""
    from custom_components.heatpump_planner.core.thermal import step_exact

    house = model().house
    house = replace(house, e=0.01)
    T = np.array([20.0, 25.0, 31.5])  # below, above and at the supply: different regimes and crossings
    ts = np.array([31.0, 24.0, 31.0])
    adj = np.array([20.0, 21.0, 22.0])
    cap = np.array([4.0, 10.0, 0.5])
    t1, _u, _dl = step_exact(T, -5.0, ts, 0.0, 0.0, adj, 0.0, cap, 0.0, house, 0.25)
    for i in range(3):
        one, _, _ = step_exact(T[i : i + 1], -5.0, ts[i : i + 1], 0.0, 0.0, float(adj[i]), 0.0, float(cap[i]),
                               0.0, house, 0.25)  # fmt: skip
        assert t1[i] == pytest.approx(float(one[0]), abs=1e-12)


def test_fit_without_recorded_setpoint_uses_the_room_median(run10) -> None:
    """No setpoint history (shadow, placeholder output): the room's daily median stands in for it."""
    from custom_components.heatpump_planner.core.identify_lower import room_setpoint

    b = run10.bins
    sp = room_setpoint(b.t, b.cols["t_low"])
    assert np.median(sp - TRUTH.sp) == pytest.approx(
        0.35, abs=0.15
    )  # the slab overshoots the on/off thermostat
    p, rep = fit_lower(b, b.cols["t_in"], b.cols["ts_calc"], PRIOR, None, ELEC_T)
    assert p.identified and rep["kappa"] == pytest.approx(TRUTH.k_em, rel=0.1)
    assert rep["sp_shift"] < 0  # the fit finds the setpoint below the median
    q = heat_estimate(b, b.cols["t_in"], b.cols["ts_calc"], p, None)
    assert np.nanmean(q) == pytest.approx(run10.q_low.mean(), rel=0.15)

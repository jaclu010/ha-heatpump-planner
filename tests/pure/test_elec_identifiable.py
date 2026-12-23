"""v0.4.7 WP1: the electricity fit in an identifiable form (core.identify.fit_elec).

Synthetic, field-like data: a near-constant indoor temperature and capacity make the γ and η features both a u²
term, so the v0.4.6 four-parameter fit split the curvature arbitrarily (a negative η or p0) and was rejected
every night, leaving a prior whose energy was ~25 % high. No real data.
"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import identify
from custom_components.heatpump_planner.core.bins import COLUMNS, TrainingBins
from custom_components.heatpump_planner.core.defaults import ELEC_KE_RANGE
from custom_components.heatpump_planner.core.heatpump import elec_kw
from custom_components.heatpump_planner.core.identify import (
    build_masks,
    default_priors,
    fit_elec,
    local_hours,
)

T0 = 1_790_035_200
TZ = "Europe/Stockholm"
PRI = default_priors("exhaust_air", 5.0, 40.0, False)
UCAP = 19.93
PRIOR = replace(PRI.elec, u_cap_ref=UCAP, k_e=0.0931)  # the field's prior (k_e calibrated ~25 % high)


def field_like(seed: int, days: int = 21, p0: float = 0.02, k1: float = 0.062, k2: float = 0.0016,
               noise: float = 0.15) -> tuple[TrainingBins, np.ndarray, np.ndarray]:  # fmt: skip
    """Power quadratic in the lift u = Ts − T_in (0.2-0.3 kW at u 1.5-5 up to ~1.5 kW at u 17-20), indoor
    20.5 ± 0.3 °C, supply from a curve with offset steps, one hot-water cycle a day."""
    rng = np.random.default_rng(seed)
    n = days * 96
    k = np.arange(n)
    hours, day = (k % 96) / 4, k // 96
    t_out = (-3 + 6 * np.sin(2 * np.pi * day / 7.3) + 2.5 * np.sin(2 * np.pi * (hours - 9) / 24)
             + np.cumsum(rng.normal(0, 0.05, n)))  # fmt: skip
    off = (np.where((hours >= 1) & (hours < 5), 2.0, 0.0) - np.where((hours >= 17) & (hours < 20), 3.0, 0.0)
           + np.where((hours >= 10) & (hours < 12), 3.0, 0.0))  # fmt: skip
    ts = np.clip(19.5 + 0.5 * (20 - t_out) + 1.5 * off + rng.normal(0, 0.5, n), 20, 55)
    t_in = 20.5 + 0.3 * np.sin(k / 61.0) + rng.normal(0, 0.05, n)
    u = np.minimum(np.maximum(ts - t_in, 0.0), UCAP)
    power = np.maximum(p0 + k1 * u + k2 * u**2 + rng.normal(0, noise, n), 0.0)
    hw = np.where(k % 96 == 30, 1.0, 0.0)
    power = np.where(hw == 1.0, 1.8, power)
    t = T0 + 900 * k
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(t_out=t_out, offset=np.zeros(n), aux_kw=np.zeros(n), hw=hw, t_in=t_in, ts_calc=ts, comp_kw=power,
                freq=np.full(n, 60.0), hour=local_hours(t, TZ).astype(float))  # fmt: skip
    return TrainingBins(t=t, dt_h=np.full(n, 0.25), cols=cols), power, hw


def _fit(b: TrainingBins, prior=PRIOR):
    reasons: list[str] = []
    info: dict = {}
    out = fit_elec(b, build_masks(b, [], None), PRI.house, prior, reasons, info)
    return out, reasons, info["elec_candidate"]


def _v046_accepts(b: TrainingBins, prior=PRIOR, monkeypatch=None) -> bool:
    """The v0.4.6 fit, frozen: all four coefficients from the same g-prior on the same hourly rows, then
    k_e within the box, p0 in [0, 1], γ in [0, 0.1] and η in [0, 1]."""
    rows: dict = {}

    class Recorder:
        def __init__(self, x, y, wh, prior_, limited):
            rows.update(x=x, y=y, limited=limited)
            self.report, self.rejected = {}, "recorded"

    monkeypatch.setattr(identify, "_ElecFit", Recorder)
    fit_elec(b, build_masks(b, [], None), PRI.house, prior, [], {})
    monkeypatch.undo()
    x, y, limited = rows["x"], rows["y"], rows["limited"]
    theta0 = np.array([prior.p0, prior.k_e, prior.k_e * prior.gamma, prior.k_e * prior.eta])
    theta = identify._gprior(x, y, theta0, np.array([True, True, True, limited]))
    p0, k_e = float(theta[0]), float(theta[1])
    lo, hi = ELEC_KE_RANGE
    if not (lo * prior.k_e <= k_e <= hi * prior.k_e and 0.0 <= p0 <= 1.0):
        return False
    return 0.0 <= theta[2] / k_e <= 0.1 and 0.0 <= theta[3] / k_e <= 1.0


def _energy_error(b: TrainingBins, power: np.ndarray, hw: np.ndarray, e) -> float:
    """The fitted model's heating energy over the non-hot-water rows vs the measured."""
    heat = hw == 0.0
    ts, t_in = b.cols["ts_calc"][heat], b.cols["t_in"][heat]
    u = np.minimum(np.maximum(ts - t_in, 0.0), UCAP)
    pred = elec_kw(u, ts, b.cols["t_out"][heat], e.u_cap_ref, e)
    return float(pred.sum() / power[heat].sum() - 1.0)


def test_field_symptom_v046_rejects(monkeypatch) -> None:
    rejected = [not _v046_accepts(field_like(seed)[0], monkeypatch=monkeypatch) for seed in range(1, 8)]
    assert sum(rejected) >= 5, rejected  # the field: rejected every night since 1 Dec


@pytest.mark.parametrize("seed", range(1, 8))
def test_field_symptom_v047_accepts(seed: int) -> None:
    b, power, hw = field_like(seed)
    out, reasons, cand = _fit(b)
    assert "elec_out_of_range" not in reasons and "elec_energy" not in reasons, cand
    assert cand["model"] == "merged" and cand["rejected"] is None
    assert cand["corr"] > 0.8 and cand["cond"] > 50  # reported: the γ and η features are collinear
    assert abs(cand["split_corr"]) >= 0.95
    assert abs(_energy_error(b, power, hw, out)) < 0.03
    assert abs(cand["energy_err"]) < 0.03
    assert cand["prior_energy_err"] > 0.15  # the prior it replaces is far off
    assert 0.0 <= out.p0 <= 1.0 and 0.0 <= out.gamma <= 0.1 and 0.0 <= out.eta <= 1.0
    # the merged curvature keeps the prior's γ:η ratio and the power's growth with lift
    assert out.eta / out.gamma == pytest.approx(PRIOR.eta / PRIOR.gamma)
    for u in (5.0, 15.0):
        slope = (elec_kw(np.array(u + 1.0), 20.5 + u + 1.0, 0.0, UCAP, out)
                 - elec_kw(np.array(u), 20.5 + u, 0.0, UCAP, out))  # fmt: skip
        assert float(slope) == pytest.approx(0.062 + 0.0016 * (2 * u + 1), rel=0.15)


def test_negative_intercept_clamps_p0_and_refits() -> None:
    b, power, hw = field_like(2, p0=-0.12)
    out, reasons, cand = _fit(b)
    assert not reasons, cand
    assert out.p0 == 0.0 and "p0" in cand["clamped"]
    assert abs(_energy_error(b, power, hw, out)) < 0.03


def test_linear_power_fixes_slightly_negative_curvature_at_zero() -> None:
    b, power, hw = field_like(4, p0=0.05, k1=0.085, k2=-0.0002)  # slightly concave: no curvature
    out, reasons, cand = _fit(b)
    assert not reasons, cand
    assert cand["curvature"] in (0.0, None) or cand["curvature"] >= 0
    assert out.gamma >= 0.0 and out.eta >= 0.0
    assert abs(_energy_error(b, power, hw, out)) < 0.03


def test_nonsense_still_rejected() -> None:
    # k_e far outside the box around the prior: power 12 × the field's
    b, power, _ = field_like(3)
    b.cols["comp_kw"] = np.where(b.cols["hw"] == 1.0, 1.8, power * 12.0)
    out, reasons, cand = _fit(b)
    assert "elec_out_of_range" in reasons and cand["rejected"] == "k_e" and out.k_e == PRIOR.k_e
    # a strongly concave power (curvature far below −ELEC_CURV_NEG × the prior's): rejected
    b, *_ = field_like(3, p0=0.0, k1=0.16, k2=-0.0045, noise=0.05)
    out, reasons, cand = _fit(b)
    assert "elec_out_of_range" in reasons and cand["rejected"] == "curvature"
    assert out.gamma == PRIOR.gamma and out.eta == PRIOR.eta
    # too few rows
    b, *_ = field_like(3, days=1)
    out, reasons, cand = _fit(b)
    assert "elec_few_rows" in reasons and out.k_e == PRIOR.k_e


def test_energy_check_rejects(monkeypatch) -> None:
    monkeypatch.setattr(identify, "ELEC_ENERGY_TOL", 1e-6)
    b, *_ = field_like(2, p0=-0.12)  # the p0 clamp leaves a small energy error
    out, reasons, cand = _fit(b)
    assert "elec_energy" in reasons and cand["rejected"] == "energy" and out.k_e == PRIOR.k_e


def test_identifiable_data_keeps_the_split() -> None:
    """Data that do separate γ and η (indoor 16-24 °C, Ts moving on its own) are fitted apart, as in v0.4.6."""
    n = 14 * 96
    k = np.arange(n)
    rng = np.random.default_rng(2)
    t_in = 20.0 + 4.0 * np.sin(k / 50.0)
    ts = 34.0 + 6.0 * np.sin(k / 23.0) + 2.0 * np.sin(k / 7.0)
    u = np.minimum(np.maximum(ts - t_in, 0.0), 22.0)
    power = 0.1 + 0.09 * u * (1 + 0.04 * (ts - 35.0) + 0.3 * u / 22.0) + rng.normal(0, 0.01, n)
    t = T0 + 900 * k
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(t_out=0.5 + np.sin(k / 37.0), offset=np.zeros(n), aux_kw=np.zeros(n), hw=np.zeros(n), t_in=t_in,
                ts_calc=ts, comp_kw=power, freq=np.full(n, 60.0), hour=local_hours(t, TZ).astype(float))  # fmt: skip
    b = TrainingBins(t=t, dt_h=np.full(n, 0.25), cols=cols)
    out, reasons, cand = _fit(b, prior=replace(PRI.elec, u_cap_ref=22.0))
    assert not reasons and cand["model"] == "split" and abs(cand["split_corr"]) < 0.95
    assert out.gamma == pytest.approx(0.04, abs=0.006) and out.eta == pytest.approx(0.3, abs=0.1)
    assert cand["curvature"] is None and abs(cand["energy_err"]) < 0.01

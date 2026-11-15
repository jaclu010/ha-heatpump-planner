"""Heating curve: low-pass, supply with bias decay, neutral offset and the nightly fit on synthetic data."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.bins import COLUMNS, TrainingBins
from custom_components.heatpump_planner.core.curve import (
    _clamp,
    bias_now,
    fit_curve,
    lowpass,
    neutral_offset,
    segments_from_breaks,
    supply,
)
from custom_components.heatpump_planner.core.types import CurveParams

PRIOR = CurveParams(
    beta0=28.0, s=0.5, g=1.5, tau_f_h=3.0, ts_min=20.0, ts_max=55.0, bias_tau_h=math.inf, prior_only=True
)
FITTED = replace(PRIOR, bias_tau_h=12.0, prior_only=False)
T0 = 1_790_000_000 - 1_790_000_000 % 900


def test_lowpass_step_response() -> None:
    x = np.ones(97)
    y = lowpass(x, 0.25, 6.0, x0=0.0)
    hours = 0.25 * np.arange(1, 98)
    assert np.allclose(y, 1.0 - np.exp(-hours / 6.0))
    assert np.allclose(lowpass(np.array([1.0, 2.0, 5.0]), 0.25, 0.0), [1.0, 2.0, 5.0])


def test_lowpass_nan_hold_and_variable_step() -> None:
    y = lowpass(np.array([math.nan, 2.0, math.nan, 4.0]), np.array([0.25, 0.25, 0.25, 1.0]), 3.0)
    assert math.isnan(y[0])
    assert y[1] == 2.0 and y[2] == 2.0
    assert y[3] == pytest.approx(2.0 + (1 - math.exp(-1 / 3)) * 2.0)


def test_supply_shape_clamp_and_relative_form() -> None:
    tf = np.array([0.0, -5.0, 10.0])
    out = supply(FITTED, tf, np.array([-3.0, 0.0, 3.0, 30.0]), 0.0, np.zeros(3))
    assert out.shape == (3, 4)
    assert out[0, 1] == pytest.approx(28.0 + 0.5 * 20.0)
    assert np.all(out[:, 3] == 55.0)
    low = replace(FITTED, beta0=10.0)
    assert np.all(supply(low, tf, np.array([-3.0]), 0.0, np.zeros(3)) == 20.0)
    # at now the curve reduces to Ts_now + g·(o − o_now)
    b = bias_now(FITTED, 40.0, 0.0, 1.0)
    now = supply(FITTED, np.array([0.0]), np.array([1.0, 2.0]), b, np.array([0.0]))
    assert now[0] == pytest.approx([40.0, 41.5])


def test_bias_decay() -> None:
    b = 2.0
    dt = np.array([0.0, 12.0, 24.0, 240.0])
    fitted = supply(FITTED, np.zeros(4), np.array([0.0]), b, dt)[:, 0]
    assert fitted - 38.0 == pytest.approx([2.0, 2.0 / math.e, 2.0 / math.e**2, 0.0], abs=1e-6)
    prior_only = supply(PRIOR, np.zeros(4), np.array([0.0]), b, dt)[:, 0]
    assert np.allclose(prior_only, 40.0)  # τ = ∞: pure relative form


def test_bias_now_at_clamp() -> None:
    assert bias_now(FITTED, 20.0, 15.0, -3.0) == pytest.approx(-6.0)  # Ts_abs 28 + 2.5 − 4.5 = 26 > 20
    low = replace(FITTED, beta0=12.0)
    assert bias_now(low, 20.0, 15.0, -3.0) == 0.0  # 12 + 2.5 − 4.5 = 10 < 20: the clamp explains it
    assert bias_now(low, 25.0, 15.0, -3.0) == pytest.approx(15.0)


def test_neutral_offset_inverts_supply() -> None:
    for tf, bias, want in ((0.0, 0.0, 33.0), (-8.0, 1.2, 36.5), (5.0, -0.7, 30.0)):
        o = neutral_offset(FITTED, want, tf, bias)
        assert supply(FITTED, np.array([tf]), np.array([o]), bias, np.array([0.0]))[0, 0] == pytest.approx(
            want
        )


def synth(
    days: int = 21,
    beta0: float = 19.0,
    s: float = 0.35,
    g: float = 2.2,
    tau: float = 6.0,
    seed: int = 1,
    outliers: float = 0.02,
    beta0_early: float | None = None,
) -> tuple[TrainingBins, int]:
    """Synthetic curve data with a 20 °C clamp, Gaussian noise and gross outliers."""
    rng = np.random.default_rng(seed)
    n = days * 96
    hours = 0.25 * np.arange(n)
    t_out = (
        3 + 4 * np.sin(2 * np.pi * hours / 24) + 5 * np.sin(2 * np.pi * hours / 103) + rng.normal(0, 0.3, n)
    )
    off = np.repeat(rng.integers(-2, 3, n // 8 + 1), 8)[:n].astype(float)
    b0 = np.full(n, beta0)
    brk = T0 + (n // 2) * 900
    if beta0_early is not None:
        b0[: n // 2] = beta0_early
    ts = np.maximum(b0 + s * (20 - lowpass(t_out, 0.25, tau)) + g * off, 20.0) + rng.normal(0, 0.1, n)
    bad = rng.random(n) < outliers
    ts[bad] += rng.choice([-1.0, 1.0], bad.sum()) * rng.uniform(3, 6, bad.sum())
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(ts_calc=ts, t_out=t_out, offset=off)
    return TrainingBins(t=T0 + 900 * np.arange(n), dt_h=np.full(n, 0.25), cols=cols), brk


def test_fit_recovers_curve_with_clamp_and_outliers() -> None:
    bins, _ = synth()
    clamped = np.mean(np.abs(bins.cols["ts_calc"] - 20.0) < 0.3)
    assert clamped > 0.05  # the data really sits at the clamp
    fit, rmse, shift = fit_curve(bins, np.ones(len(bins.t), dtype=bool), PRIOR)
    assert fit.s == pytest.approx(0.35, rel=0.1)
    assert fit.g == pytest.approx(2.2, rel=0.1)
    assert fit.tau_f_h == pytest.approx(6.0, rel=0.1)
    assert fit.beta0 == pytest.approx(19.0, abs=0.5)
    assert fit.ts_min == pytest.approx(20.0, abs=0.1)
    assert fit.ts_max == 55.0
    assert not fit.prior_only and fit.bias_tau_h == 12.0
    assert 0.1 < rmse < 1.5  # outliers inflate the plain RMSE
    assert shift < 0.3


def test_fit_honours_mask() -> None:
    bins, _ = synth(seed=2)
    ts = bins.cols["ts_calc"].copy()
    ts[::3] += 8.0  # corrupt every third row, then mask those rows out
    bad = TrainingBins(t=bins.t, dt_h=bins.dt_h, cols={**bins.cols, "ts_calc": ts})
    mask = np.ones(len(ts), dtype=bool)
    mask[::3] = False
    fit, _, _ = fit_curve(bad, mask, PRIOR)
    assert fit.g == pytest.approx(2.2, rel=0.1)
    assert fit.s == pytest.approx(0.35, rel=0.1)


def test_fit_per_regime_beta0() -> None:
    bins, brk = synth(beta0_early=16.5, seed=3)
    seg = segments_from_breaks(bins.t, [brk])
    assert seg[0] == 0 and seg[-1] == 1
    mask = np.ones(len(bins.t), dtype=bool)
    fit, _, _ = fit_curve(bins, mask, PRIOR, segments=seg)
    assert fit.beta0 == pytest.approx(19.0, abs=0.3)
    assert fit.s == pytest.approx(0.35, rel=0.1)
    assert fit.g == pytest.approx(2.2, rel=0.1)
    pooled, _, _ = fit_curve(bins, mask, PRIOR)
    assert abs(pooled.beta0 - 19.0) > abs(fit.beta0 - 19.0)


def test_prior_kept_on_too_few_rows() -> None:
    bins, _ = synth(days=1)
    mask = np.zeros(len(bins.t), dtype=bool)
    mask[:50] = True
    reasons: list[str] = []
    fit, rmse, shift = fit_curve(bins, mask, PRIOR, reasons=reasons)
    assert fit is PRIOR
    assert math.isnan(rmse) and math.isnan(shift)
    assert reasons == ["curve_few_rows"]


def test_prior_kept_when_warm() -> None:
    bins, _ = synth(days=3)
    warm = TrainingBins(t=bins.t, dt_h=bins.dt_h, cols={**bins.cols, "t_out": bins.cols["t_out"] + 20.0})
    reasons: list[str] = []
    assert fit_curve(warm, np.ones(len(bins.t), dtype=bool), PRIOR, reasons=reasons)[0] is PRIOR
    assert reasons == ["curve_few_rows"]


def test_prior_kept_on_implausible_gain() -> None:
    bins, _ = synth(g=0.1, beta0=24.0, seed=4)
    reasons: list[str] = []
    fit, _, _ = fit_curve(bins, np.ones(len(bins.t), dtype=bool), PRIOR, reasons=reasons)
    assert fit is PRIOR
    assert reasons == ["curve_out_of_range"]


def test_no_false_clamp_without_pile_up() -> None:
    bins, _ = synth(beta0=30.0, seed=5)  # far above the 20 °C clamp
    fit, _, _ = fit_curve(bins, np.ones(len(bins.t), dtype=bool), PRIOR)
    assert fit.ts_min == 20.0 and fit.ts_max == 55.0
    assert fit.g == pytest.approx(2.2, rel=0.1)


def test_no_false_clamp_when_exceeded() -> None:
    """A chance pile-up near the top (two short days of data) is no clamp when the supply goes clearly above it."""
    rng = np.random.default_rng(3)
    v = np.concatenate([rng.uniform(30.0, 34.5, 180), np.full(12, 35.64), [36.1, 36.7, 36.7]])
    assert _clamp(v, low=False) is None
    assert _clamp(np.concatenate([v[:-3], np.full(3, 35.65)]), low=False) == pytest.approx(35.64, abs=0.02)

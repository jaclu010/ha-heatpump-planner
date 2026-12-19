"""Pump-side fits: electricity, capacity and cap_factor, DM proxy, hot-water profile."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.bins import COLUMNS, TrainingBins
from custom_components.heatpump_planner.core.heatpump import dm_step
from custom_components.heatpump_planner.core.identify import (
    build_masks,
    default_priors,
    fit_capacity,
    fit_dm,
    fit_elec,
    fit_hw_profile,
    heater_start,
    local_hours,
)
from custom_components.heatpump_planner.core.timegrid import local_parts

T0 = 1_790_035_200
TZ = "Europe/Stockholm"
PRI = default_priors("exhaust_air", 5.0, 40.0, False)


def bins(days: int, **cols: np.ndarray) -> TrainingBins:
    n = days * 96
    t = T0 + 900 * np.arange(n)
    c = {k: np.full(n, math.nan) for k in COLUMNS}
    c.update(t_out=0.5 + np.sin(np.arange(n) / 37.0), offset=np.zeros(n), aux_kw=np.zeros(n), hw=np.zeros(n))
    c["hour"] = local_hours(t, TZ).astype(float)
    c.update(cols)
    return TrainingBins(t=t, dt_h=np.full(n, 0.25), cols=c)


def test_fit_elec_recovers_k_e_and_gamma() -> None:
    days, n = 14, 14 * 96
    rng = np.random.default_rng(2)
    k = np.arange(n)
    t_in = 20.0 + 4.0 * np.sin(k / 50.0)  # u and Ts move independently
    ts = 34.0 + 6.0 * np.sin(k / 23.0) + 2.0 * np.sin(k / 7.0)
    prior = replace(PRI.elec, u_cap_ref=22.0)
    k_e, gamma, eta, p0 = 0.09, 0.04, 0.3, 0.1
    u = np.minimum(np.maximum(ts - t_in, 0.0), 22.0)
    power = p0 + k_e * u * (1 + gamma * (ts - 35.0) + eta * u / 22.0) + rng.normal(0, 0.01, n)
    hw = np.where(k % 96 == 30, 1.0, 0.0)
    power = np.where(hw == 1.0, 1.8, power)
    b = bins(days, t_in=t_in, ts_calc=ts, comp_kw=power, freq=np.full(n, 60.0), hw=hw)
    out = fit_elec(b, build_masks(b, [], None), PRI.house, prior)
    assert out.k_e == pytest.approx(k_e, rel=0.1)
    assert out.gamma == pytest.approx(gamma, abs=0.006)
    assert out.eta == pytest.approx(eta, abs=0.1)
    assert out.p0 == pytest.approx(p0, abs=0.05)
    assert out.p_hw == pytest.approx(1.8)
    reasons: list[str] = []
    part = np.where(np.arange(96) < 60, power[:96], math.nan)  # 15 h of power data
    few = bins(1, t_in=t_in[:96], ts_calc=ts[:96], comp_kw=part, freq=np.full(96, 60.0))
    assert fit_elec(few, build_masks(few, [], None), PRI.house, prior, reasons).k_e == prior.k_e
    assert reasons == ["elec_few_rows"]


def test_fit_capacity_from_max_freq_profile() -> None:
    days, n = 14, 14 * 96
    b0 = bins(days)
    hours = b0.cols["hour"].astype(int)
    night = (hours >= 22) | (hours < 6)
    max_freq = np.where(night, 66.0, 98.0)
    cf = max_freq / 98.0
    at_max = np.arange(n) % 3 == 0
    freq = np.where(at_max, max_freq, 0.6 * max_freq)
    t_in = np.full(n, 20.0)
    ts_meas = np.where(at_max, 20.0 + 18.0 * cf, 30.0)
    b = bins(days, max_freq=max_freq, freq=freq, t_in=t_in, ts_meas=ts_meas, ts_calc=np.full(n, 33.0))
    out = fit_capacity(b, build_masks(b, [], None), PRI.elec, TZ)
    assert out.cap_factor[3] == pytest.approx(66 / 98)
    assert out.cap_factor[12] == 1.0
    assert out.u_cap_ref == pytest.approx(18.0)


def test_fit_capacity_scales_each_row_by_its_own_max_freq() -> None:
    """v0.4.5: rows at a max frequency that has since been lifted (an 85 Hz latch, now 102) stood for that
    max only: u_cap_ref is their lift × 102/85, as the planner scales the live max frequency."""
    days, n = 20, 20 * 96
    latched = np.arange(n) < 10 * 96  # the first 10 days at the latch, the last 10 at 102 Hz
    max_freq = np.where(latched, 85.0, 102.0)
    at_max = latched & (np.arange(n) % 3 == 0)  # since the latch lifted, the mild weather never needs the max
    freq = np.where(at_max, max_freq, 0.5 * max_freq)
    lift = 18.0 * max_freq / 102.0  # heat output follows the max frequency
    ts_meas = np.where(at_max, 20.0 + lift, 28.0)
    b = bins(days, max_freq=max_freq, freq=freq, t_in=np.full(n, 20.0), ts_meas=ts_meas)
    out = fit_capacity(b, build_masks(b, [], None), PRI.elec, TZ)
    assert out.max_freq_ref == pytest.approx(102.0)
    assert out.u_cap_ref == pytest.approx(18.0)  # v0.4.4: 15.0 (the latched rows' lift)


def test_fit_capacity_from_frequency_and_too_few_hours() -> None:
    days, n = 14, 14 * 96
    b0 = bins(days)
    hours = b0.cols["hour"].astype(int)
    freq = np.where((hours >= 22) | (hours < 6), 60.0, 100.0) * (0.5 + 0.5 * (np.arange(n) % 2))
    b = bins(days, freq=freq)
    out = fit_capacity(b, build_masks(b, [], None), PRI.elec, TZ)
    assert out.cap_factor[2] == pytest.approx(0.6)
    assert out.cap_factor[14] == pytest.approx(1.0)
    assert out.u_cap_ref == PRI.elec.u_cap_ref  # no supply data: the prior stays
    hourless = TrainingBins(b.t, b.dt_h, {k: v for k, v in b.cols.items() if k != "hour"})
    assert fit_capacity(hourless, build_masks(b, [], None), PRI.elec, TZ).cap_factor == out.cap_factor


def test_fit_dm_rates() -> None:
    days, n = 8, 8 * 96
    k = np.arange(n)
    hours = k // 4
    deficit_h = np.where(hours % 7 < 3, 4.0, 0.0)  # capacity-limited 3 h of every 7
    hw = np.where((hours % 11 == 5) & (deficit_h == 0), 1.0, 0.0)
    ucap = PRI.elec.u_cap_ref
    t_in = np.full(n, 20.0)
    ts = 20.0 + ucap + deficit_h
    ts = np.where(hw > 0, 28.0 + (hours % 5), ts)  # hot water at varied calculated supply
    true = replace(PRI.dm, k_cap=80.0, k_hw_ts=45.0, k_rec=40.0)
    dm = np.empty(n)
    level = -300.0
    for i in range(n):
        dm[i] = level
        level = dm_step(level, deficit_h[i] * (1 - hw[i]), hw[i], 0.25, true, ts[i])
    b = bins(days, dm=dm, t_in=t_in, ts_calc=ts, hw=hw)
    out = fit_dm(b, build_masks(b, [], None), PRI.elec, PRI.dm)
    assert out.enabled
    assert out.k_cap == pytest.approx(80.0, rel=0.25)
    assert out.k_hw_ts == pytest.approx(45.0, rel=0.3)
    assert out.k_rec == pytest.approx(40.0, rel=0.25)


def test_fit_dm_heater_start_and_steps() -> None:
    days, n = 4, 4 * 96
    k = np.arange(n)
    dm = -400.0 - 50 * np.sin(k / 9.0)
    aux = np.zeros(n)
    starts = [40, 120, 200, 280, 330]
    for s, at in zip(starts, (-690.0, -700.0, -705.0, -710.0, -695.0), strict=True):
        dm[s - 1] = at + 5
        dm[s] = at
        aux[s : s + 4] = 0.5
        aux[s + 4 : s + 8] = 1.0
    b = bins(days, dm=dm, aux_kw=aux, t_in=np.full(n, 20.0), ts_calc=np.full(n, 30.0))
    out = fit_dm(b, build_masks(b, [], None), PRI.elec, PRI.dm)
    # weighted median -700, but the heater cannot start later than the threshold: every start is a lower
    # bound, the highest of them (-690) wins
    assert out.heater_start == pytest.approx(-690.0)
    assert out.heater_step_kw == pytest.approx(0.5) and out.heater_steps == 2


DAY = 86400


def _heater_days(days: int, starts: dict[int, float], lows: dict[int, float] | None = None):
    """Bins over `days`; heater starts at (bin index → DM) and heater-off DM lows (bin index → DM)."""
    n = days * 96
    t = 1_794_000_000 + 900 * np.arange(n)
    dm = np.full(n, -300.0)
    aux = np.zeros(n)
    for i, at in starts.items():
        dm[i - 1], dm[i] = at + 5, at
        aux[i : i + 4] = 0.5
    for i, low in (lows or {}).items():
        dm[i : i + 3] = low
    return t, dm, aux


def test_heater_start_follows_a_raised_threshold_within_a_day() -> None:
    """Weeks of starts at -700, then the pump's threshold moves to about -1060: the first start there and
    even DM -1000 without the heater (before any new start) move the estimate at the next fit."""
    old = {96 * d + 60: -700.0 for d in range(0, 40, 3)}
    t, dm, aux = _heater_days(42, old)
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-700.0)
    t, dm, aux = _heater_days(42, old, {96 * 41 + 50: -1000.0})  # no heater at -1000
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-1000.0)
    # DM drifts through -1000 without the heater, then the first start at the new level
    t, dm, aux = _heater_days(42, {**old, 96 * 41 + 50: -1060.0}, {96 * 41 + 45: -1000.0})
    assert -1060.0 <= heater_start(t, dm, aux, -700.0) <= -1000.0


def test_heater_start_ignores_a_late_start_after_hot_water() -> None:
    """Threshold -700, but the heater is held back during hot water and starts at -987 as the cycle ends:
    DM sat at -690 without the heater before, so the estimate stays near -700."""
    starts = {96 * d + 60: -700.0 for d in range(0, 12, 3)}
    t, dm, aux = _heater_days(14, {**starts, 96 * 13 + 50: -987.0}, {96 * 13 + 30: -690.0})
    hw = np.zeros(len(t))
    hw[96 * 13 + 44 : 96 * 13 + 50] = 1.0
    dm[96 * 13 + 44 : 96 * 13 + 49] = np.linspace(-690.0, -980.0, 5)
    assert heater_start(t, dm, aux, -700.0, hw) == pytest.approx(-700.0, abs=10.0)


def test_heater_start_follows_a_lowered_threshold_at_once() -> None:
    """The cold-weather revert (1000 -> 640): a single start at -700 after weeks at -1060 wins at once."""
    new = {96 * d + 60: -1060.0 for d in range(0, 40, 3)}
    t, dm, aux = _heater_days(42, {**new, 96 * 41 + 50: -705.0})
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-705.0)


def test_heater_start_ignores_heater_use_during_hot_water() -> None:
    """Legionella / luxury hot water switch the heater on at winter DM (-450): not a DM threshold."""
    t, dm, aux = _heater_days(16, {96 * 14 + 10: -450.0})
    dm[:] = np.where(aux > 0, dm, -450.0)
    hw = np.zeros(len(t))
    hw[96 * 14 + 8 : 96 * 14 + 16] = 1.0
    assert heater_start(t, dm, aux, -700.0, hw) == pytest.approx(-700.0)
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-450.0)  # without the hot-water column it would


def test_heater_start_ignores_starts_near_zero_and_single_bins() -> None:
    t, dm, aux = _heater_days(10, {96 * 9 + 10: -40.0})  # hot water / legionella use of the heater
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-700.0)
    t, dm, aux = _heater_days(10, {})
    dm[500] = -900.0  # one bin is no evidence
    assert heater_start(t, dm, aux, -700.0) == pytest.approx(-700.0)


def test_fit_dm_needs_three_days() -> None:
    n = 2 * 96
    b = bins(2, dm=-300.0 - np.arange(n) * 0.1)
    reasons: list[str] = []
    out = fit_dm(b, build_masks(b, [], None), PRI.elec, PRI.dm, reasons)
    assert not out.enabled and reasons == ["dm_few_days"]
    frozen = bins(5, dm=np.full(5 * 96, -0.1))  # DM before the register fix: a constant
    assert not fit_dm(frozen, build_masks(frozen, [], None), PRI.elec, PRI.dm).enabled


def test_hot_water_profile() -> None:
    b = bins(21)
    hours = b.cols["hour"].astype(int)
    hw = np.where((hours == 7) & (np.arange(len(hours)) % 2 == 0), 1.0, 0.0)
    b.cols["hw"] = hw
    prof = fit_hw_profile(b, TZ)
    n7 = 21 * 4
    assert prof[7] == pytest.approx((n7 / 2 + 4 * 0.08) / (n7 + 4))
    assert prof[3] == pytest.approx(4 * 0.08 / (n7 + 4))
    b.cols["hw"] = np.full(len(hours), math.nan)
    assert fit_hw_profile(b, TZ) == (0.05,) * 24


def test_local_hours_dst() -> None:
    t = np.array([1_792_890_000, 1_792_893_600])  # around the 2026-10-25 change
    want = [local_parts(int(x), TZ)[0] // 60 for x in t]
    assert local_hours(t, TZ).tolist() == want

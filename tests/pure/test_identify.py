"""House identification on a synthetic house, priors, calibration, masks and quantisation."""

from __future__ import annotations

import math
from dataclasses import replace
from functools import cache

import numpy as np
import pytest

from custom_components.heatpump_planner.core.bins import COLUMNS, IndoorEvents, TrainingBins, TrainingBuffer
from custom_components.heatpump_planner.core.curve import neutral_offset
from custom_components.heatpump_planner.core.heatpump import elec_kw
from custom_components.heatpump_planner.core.identify import (
    build_masks,
    calibrate,
    default_priors,
    fit_house,
    regular,
    run_fit,
    sensor_quantisation,
)
from custom_components.heatpump_planner.core.thermal import neutral_u
from custom_components.heatpump_planner.core.types import HouseParams, ModelFit, TrustLevel, WeatherSeries

from .synth_house import DAY, T0, TRUTH, Synth, make

TZ = "Europe/Stockholm"
PRI = default_priors("other", 5.0, 40.0, False)
PRIOR_FIT = ModelFit(
    PRI.house, PRI.curve, PRI.elec, PRI.dm, (0.05,) * 24, None, 0.0, TrustLevel.NONE, "prior", 0
)


@cache
def synth(**kw: object) -> Synth:
    return make(**kw)


def fit(
    syn: Synth, breaks: tuple[int, ...] = (), since: int | None = None, **kw: object
) -> tuple[ModelFit, dict]:
    now = int(syn.t[-1]) + 900
    return run_fit(syn.buffer(), PRIOR_FIT, PRI, list(breaks), since, TZ, now, **kw)


def tau(h: HouseParams) -> float:
    return 1.0 / (h.a + h.b + h.e)


def test_recovers_synthetic_house() -> None:
    model, report = fit(synth())
    h = model.house
    assert report["house_accepted"], report["rejected"]
    assert model.source == "fit"
    assert h.a == pytest.approx(TRUTH.a, rel=0.25)
    assert h.b == pytest.approx(TRUTH.b, rel=0.25)
    assert tau(h) == pytest.approx(tau(TRUTH), rel=0.30)
    m = model.metrics
    assert m.excited_days >= 3 and m.rmse_dz < 0.2 and m.skill > 0.3
    assert 0 < m.rel_se_b < 0.5
    assert model.confidence > 0.55 and model.trust > TrustLevel.NONE
    assert report["modes"] == {"sensor.sparse": "sparse"}
    assert not model.curve.prior_only and model.curve.g == pytest.approx(1.6, rel=0.1)


def test_without_excitation_confidence_capped() -> None:
    model, _ = fit(synth(excite=False))
    assert model.metrics.excited_days < 3
    assert model.confidence <= 0.55


FAST = {"house": replace(TRUTH, a=0.12, d=0.3), "days": 10, "dense": True, "sparse": False}  # a above the box


def test_out_of_box_fit_rejected_with_reason() -> None:
    model, report = fit(synth(**FAST))
    assert not report["house_accepted"]
    assert "house_out_of_box_a" in report["rejected"]
    assert model.source == "calibrated" and model.trust == TrustLevel.NONE
    assert model.metrics.rejected == tuple(report["rejected"])


def test_validation_failure_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.heatpump_planner.core import identify

    real = identify.fit_house

    def wrong(*args: object, **kw: object):  # an in-box fit that cannot simulate the house
        house, cov = real(*args, **kw)
        return replace(house, a=0.002, b=0.19, d=0.4), cov

    monkeypatch.setattr(identify, "fit_house", wrong)
    model, report = fit(make(days=14))
    assert "house_validation" in report["rejected"]
    assert model.source == "calibrated"


def test_too_fast_house_rejected() -> None:
    """Faster than the box allows: since v0.2 the 1-h spaced pairs see it (out of box) before validation."""
    model, report = fit(make(house=replace(TRUTH, b=0.4), days=14))
    assert {"house_validation", "house_out_of_box_b"} & set(report["rejected"])
    assert model.source == "calibrated"


def test_rejection_keeps_previous_accepted_fit() -> None:
    good, _ = fit(synth())
    syn = synth(**FAST)
    model, report = run_fit(syn.buffer(), good, PRI, [], None, TZ, int(syn.t[-1]) + 900)
    assert not report["house_accepted"]
    assert model.house == good.house and model.source == "fit"


def test_few_hours_rejected() -> None:
    model, report = fit(make(days=1))
    assert "house_few_hours" in report["rejected"]
    assert model.source == "calibrated"


def test_dense_and_sparse_agree() -> None:
    syn = synth(dense=True)
    bins = regular(syn.buffer().arrays())
    masks = build_masks(bins, [], None)
    events = syn.buffer().events()
    fits = {}
    for sid in ("sensor.sparse", "sensor.dense"):
        sel = events.sensor == sid
        ev = IndoorEvents(events.sensor[sel], events.t[sel], events.value[sel], events.extra_var[sel])
        info: dict = {}
        fits[sid], _ = fit_house(bins, ev, masks, PRI.house, PRI.curve, PRI.elec, info=info)
        assert info["modes"] == {sid: sid.split(".")[1]}
    for k in ("a", "b"):
        assert getattr(fits["sensor.dense"], k) == pytest.approx(getattr(fits["sensor.sparse"], k), rel=0.15)
    assert tau(fits["sensor.dense"]) == pytest.approx(tau(TRUTH), rel=0.2)


def test_regime_masks_honoured() -> None:
    syn = synth()
    brk = T0 + 7 * DAY + 3600
    corrupted = make()
    corrupted.events["sensor.sparse"] = [
        (ts, v + (1.5 if (ts // 21600) % 2 else 0.0) if ts < brk else v)
        for ts, v in syn.events["sensor.sparse"]
    ]  # an old regime whose indoor data does not follow this house
    model, report = fit(corrupted, breaks=(brk,))
    assert report["house_accepted"], report["rejected"]
    assert model.house.b == pytest.approx(TRUTH.b, rel=0.25)
    assert tau(model.house) == pytest.approx(tau(TRUTH), rel=0.3)
    bad, _ = fit(corrupted)
    assert abs(tau(bad.house) - tau(TRUTH)) > abs(tau(model.house) - tau(TRUTH))

    bins = regular(syn.buffer().arrays())
    masks = build_masks(bins, [brk], T0 + DAY)
    assert masks["REGIME"][bins.t < T0 + DAY].all()
    assert masks["REGIME"][bins.t == brk].all() and masks["REGIME"].sum() == 96 + 1  # + the bin holding it
    assert masks["REGIME_OLD"][bins.t < brk].all() and not masks["REGIME_OLD"][bins.t >= brk].any()
    late = T0 + 19 * DAY  # the latest regime has < 72 h: the one before it is used
    masks = build_masks(bins, [late], None)
    assert masks["REGIME_OLD"][bins.t >= late].all() and not masks["REGIME_OLD"][bins.t < late].any()


def steady_bins(days: int = 3, t_out: float = 0.0, ts: float = 33.0, offset: float = -1.0) -> TrainingBins:
    n = days * 96
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(
        t_out=np.full(n, t_out), ts_calc=np.full(n, ts), offset=np.full(n, offset), hw=np.full(n, 0.08)
    )
    cols.update(ghi=np.zeros(n), aux_kw=np.zeros(n))
    return TrainingBins(t=T0 + 900 * np.arange(n), dt_h=np.full(n, 0.25), cols=cols)


def test_calibrated_prior_reproduces_operating_point() -> None:
    bins = steady_bins()
    now = int(bins.t[-1]) + 900
    events = IndoorEvents(
        np.array(["s", "s"]), np.array([now - 30 * 3600, now - 4 * 3600]), np.array([19.0, 19.0]), np.zeros(2)
    )
    cal = calibrate(bins, events, PRI, now)
    h = cal.house
    assert tau(h) == pytest.approx(40.0)
    assert h.d == pytest.approx(0.05)
    u = neutral_u(19.0, 0.0, 0.0, 0.0, math.nan, 0.08, h)
    o = neutral_offset(cal.curve, 19.0 + u, 0.0, 0.0)
    assert o == pytest.approx(-1.0, abs=0.3)
    # a reference operating point: Ts 31, T 19, To 0
    bins31 = steady_bins(ts=31.0)
    bins31.cols["hw"][:] = 0.0
    ref = calibrate(bins31, events, PRI, now)
    assert ref.house.a == pytest.approx(0.0113, abs=2e-4)
    assert ref.house.b == pytest.approx(0.0137, abs=2e-4)


def test_calibrate_without_data_uses_defaults() -> None:
    empty = TrainingBins(np.empty(0, dtype=np.int64), np.empty(0), {c: np.empty(0) for c in COLUMNS})
    no_ev = IndoorEvents(np.empty(0, dtype=str), np.empty(0, dtype=np.int64), np.empty(0), np.empty(0))
    cal = calibrate(empty, no_ev, PRI, T0)
    assert tau(cal.house) == pytest.approx(40.0)
    assert cal.house == PRI.house


def test_calibrate_elec_and_dm_enable() -> None:
    bins = steady_bins(days=4)
    bins.cols["hw"][:] = 0.0
    bins.cols["comp_kw"][:] = 0.03 + 0.09 * 14.0  # k_e 0.09 at u = 33 − 19
    bins.cols["dm"][:] = -300 + 50 * np.sin(np.arange(len(bins.t)) / 10)
    now = int(bins.t[-1]) + 900
    events = IndoorEvents(np.array(["s"]), np.array([now - 3600]), np.array([19.0]), np.zeros(1))
    cal = calibrate(bins, events, PRI, now)
    assert cal.elec.k_e == pytest.approx(0.09 / (1 + 0.03 * (33 - 35)), rel=0.01)
    assert cal.dm.enabled
    exhaust = calibrate(bins, events, default_priors("exhaust_air", 5.0, 40.0, False), now)
    assert exhaust.elec.u_cap_ref == pytest.approx(1.3 * 14.0)


def test_calibrate_elec_uses_the_whole_power_model() -> None:
    """v0.4.7: the level k_e reproduces the measured power with the load term η·u/ucap and γ_out (v0.4.6 left
    them out: an exhaust-air prior came out ~20 % high on the same power)."""
    pri = default_priors("exhaust_air", 5.0, 40.0, False)
    bins = steady_bins(days=4)
    bins.cols["hw"][:] = 0.0
    now = int(bins.t[-1]) + 900
    events = IndoorEvents(np.array(["s"]), np.array([now - 3600]), np.array([19.0]), np.zeros(1))
    ucap = calibrate(bins, events, pri, now).elec.u_cap_ref
    truth = replace(pri.elec, k_e=0.08, u_cap_ref=ucap)
    u = np.full(len(bins.t), 33.0 - 19.0)
    bins.cols["comp_kw"][:] = elec_kw(u, bins.cols["ts_calc"], bins.cols["t_out"], ucap, truth)
    cal = calibrate(bins, events, pri, now)
    assert pri.elec.eta > 0 and math.isfinite(ucap)
    assert cal.elec.k_e == pytest.approx(0.08, rel=0.01)
    power = elec_kw(u, bins.cols["ts_calc"], bins.cols["t_out"], ucap, cal.elec)
    assert float(np.mean(power)) == pytest.approx(float(np.mean(bins.cols["comp_kw"])), rel=0.01)


def test_calibrate_capacity_from_frequency_headroom() -> None:
    """v0.4.1: with frequency data an exhaust-air pump's capacity is the operating lift times its
    headroom, max_freq / running frequency, within 1.3–2.5 and the 10–25 K bounds."""
    bins = steady_bins(days=4)
    bins.cols["hw"][:] = 0.0
    now = int(bins.t[-1]) + 900
    events = IndoorEvents(np.array(["s"]), np.array([now - 3600]), np.array([19.0]), np.zeros(1))
    ex = default_priors("exhaust_air", 5.0, 40.0, False)
    bins.cols["freq"][:], bins.cols["max_freq"][:] = 60.0, 90.0  # u_op 14 K, headroom 1.5
    assert calibrate(bins, events, ex, now).elec.u_cap_ref == pytest.approx(1.5 * 14.0)
    bins.cols["max_freq"][:] = 66.0  # headroom 1.1: never below the old factor
    assert calibrate(bins, events, ex, now).elec.u_cap_ref == pytest.approx(1.3 * 14.0)
    bins.cols["freq"][:], bins.cols["max_freq"][:] = 20.0, 120.0  # headroom 6 → 2.5 → 35 K → 25 K
    assert calibrate(bins, events, ex, now).elec.u_cap_ref == pytest.approx(25.0)
    bins.cols["freq"][:] = 0.0  # compressor never running: no headroom, the old factor
    assert calibrate(bins, events, ex, now).elec.u_cap_ref == pytest.approx(1.3 * 14.0)


def test_default_priors_by_pump_type() -> None:
    ex = default_priors("exhaust_air", 5.0, 40.0, False, gain=1.6)
    assert ex.elec.cop_ref == 3.0 and ex.elec.eta == 0.3 and ex.elec.u_cap_ref == pytest.approx(19.5)
    assert ex.dm.heater_start == -700.0 and ex.dm.rho_no_dm == 0.5 and not ex.dm.enabled
    assert ex.curve.g == 1.6 and ex.curve.prior_only and ex.curve.bias_tau_h == math.inf
    assert ex.elec.k_e == pytest.approx(5.0 / (3.0 * 25.0))
    gr = default_priors("ground", 8.0, 30.0, True)
    assert gr.elec.u_cap_ref == math.inf and gr.elec.cop_ref == 4.0
    assert gr.dm.heater_start == -400.0 and gr.dm.rho_no_dm == 0.2
    assert gr.house.e > 0 and tau(gr.house) == pytest.approx(30.0)
    assert default_priors("air_water", 5.0, 40.0, False).elec.gamma_out == 0.02


def test_sensor_quantisation() -> None:
    t = T0 + 3600 * 6 * np.arange(13)
    v = 20.0 + np.cumsum([0, 0.3, -0.3, 0.3, -0.3, 0.4, -0.4, 0.4, -0.5, 0.3, -0.3, 0.4, -0.6])
    ev = IndoorEvents(np.array(["a"] * 13), t, v, np.zeros(13))
    q, q_r, interval = sensor_quantisation(ev)["a"]
    assert q == pytest.approx(0.3) and q_r == pytest.approx(0.4) and interval == pytest.approx(6.0)
    few = IndoorEvents(np.array(["b"] * 3), t[:3], v[:3], np.zeros(3))
    assert sensor_quantisation(few)["b"][:2] == (0.1, 0.3)


def test_masks() -> None:
    bins = steady_bins(days=2)
    c = bins.cols
    c["t_out"] += 0.01 * np.sin(np.arange(len(bins.t)))
    c["hw"][:] = 0.0
    c["hw"][10] = 1.0
    c["aux_kw"][20] = 0.5
    c["offset"][30:] = 0.0  # one offset change
    c["vent_ok"][:] = 1.0
    c["vent_ok"][40] = 0.5
    c["t_out"][50] = 16.0
    c["t_out"][80:] = 2.0  # frozen for > 24 h
    c["ts_calc"][60] = 20.1
    c["dm"][:] = -0.1  # frozen 48 h
    c["offset"][70] = math.nan
    m = build_masks(bins, [], None)
    assert np.flatnonzero(m["HW"]).tolist() == [10, 11]
    assert np.flatnonzero(m["HEATER"]).tolist() == [20]
    assert np.flatnonzero(m["WRITE"]).tolist() == [30, 31]  # an unknown offset is not a change
    assert np.flatnonzero(m["VENT"]).tolist() == [40, 41]
    assert np.flatnonzero(m["WARM"]).tolist() == [50]
    assert np.flatnonzero(m["SUPPLY_CLAMP"]).tolist() == [60]
    assert np.flatnonzero(m["OUTPUT_UNAV"]).tolist() == [70]
    assert m["STALE_dm"].all() and m["STALE_comp_kw"].all()
    assert np.flatnonzero(m["STALE_t_out"]).tolist() == list(range(80, len(bins.t)))
    assert not m["BLANK"].any()


def test_regular_spreads_lts_rows() -> None:
    buf = TrainingBuffer()
    buf.extend([{"t": T0, "t_out": 1.0}, {"t": T0 + 3600, "t_out": 2.0}], step=3600)
    buf.extend([{"t": T0 + 7200 + 900 * k, "t_out": 3.0 + k} for k in range(3)])
    reg = regular(buf.arrays())
    assert len(reg.t) == 11 and np.all(np.diff(reg.t) == 900)
    assert reg.cols["t_out"].tolist() == [1.0] * 4 + [2.0] * 4 + [3.0, 4.0, 5.0]
    assert reg.cols["coarse"].tolist() == [1.0] * 8 + [0.0] * 3


def test_weather_join_and_sun_bias_fix() -> None:
    syn = make(days=14)
    for name in ("ghi", "wind"):
        syn.cols[name] = np.full(len(syn.t), math.nan)
    sunny = make(days=14)
    n_h = 14 * 24
    hours = T0 + 3600 * np.arange(n_h)
    ghi_h = 2 * np.interp(hours, sunny.t, sunny.cols["ghi"])
    t_fc = np.interp(hours, sunny.t, sunny.cols["t_out"])
    syn.cols["t_out"] = syn.cols["t_out"] + np.where(
        np.interp(syn.t, hours, ghi_h) > 300, 5.0, 0.0
    )  # BT1 in sun
    w = WeatherSeries(T0, tuple(t_fc), (3.0,) * n_h, tuple(ghi_h), (math.nan,) * n_h, False, "test", T0)
    model, report = fit(syn, weather=w)
    assert report["sun_bias"] > 3.0
    assert report["house_accepted"], report["rejected"]
    assert model.house.c > 0


def _periodic(
    syn: Synth, every_min: float, res: float, shift: float = 0.0, jitter_min: float = 0.0, seed: int = 3
):
    """Reports every `every_min` (± jitter) of the true temperature rounded to `res`, plus a level shift."""
    rng = np.random.default_rng(seed)
    end = int(syn.t[-1]) + 900
    grid = np.append(syn.t, end)
    out, t = [], float(syn.t[0]) + 600
    while t < end:
        v = float(np.interp(t, grid, syn.temp)) + shift
        out.append((int(t), round(round(v / res) * res, 2)))
        t += 60 * (every_min + rng.uniform(0, jitter_min))
    return out


def _three_sensors(dense_too: bool) -> Synth:
    syn = make(days=21, sparse=False)
    syn.events = {
        "sensor.smoke_a": _periodic(syn, 360, 0.1, -0.7, 20, seed=4),
        "sensor.smoke_b": _periodic(syn, 360, 0.1, -0.6, 20, seed=5),
    }
    if dense_too:
        syn.events["sensor.head"] = _periodic(syn, 21, 0.01, 0.0, 4, seed=6)
    return syn


def test_twenty_minute_sensor_adds_rows_and_cuts_uncertainty() -> None:
    """A sensor just above DENSE_MAX_INTERVAL_MIN used to lose its sub-hour pairs in sparse mode. Spaced
    pairs keep it; per-sensor weight normalisation keeps it from dominating; rel_se_b falls."""
    without, rep0 = fit(_three_sensors(False))
    with_head, rep1 = fit(_three_sensors(True))
    assert rep1["modes"]["sensor.head"] == "sparse"
    rows = rep1["rows_per_sensor"]
    assert rows["sensor.head"] > 4 * rows["sensor.smoke_a"] > 0
    assert rep1["rows"] == sum(rows.values())
    assert rep1["house_accepted"] and rep0["house_accepted"]
    assert with_head.metrics.rel_se_b < 0.9 * without.metrics.rel_se_b
    assert with_head.confidence >= without.confidence  # more rows never cost trust by themselves
    assert with_head.house.b == pytest.approx(TRUTH.b, rel=0.25)


def test_spaced_pairs() -> None:
    from custom_components.heatpump_planner.core.identify import _spaced_pairs

    t = np.array([0, 1200, 2400, 3600, 4800, 7300, 7400, 200_000]) * 1
    i1, i2 = _spaced_pairs(t)
    assert list(zip(i1.tolist(), i2.tolist(), strict=True)) == [(0, 3), (3, 5)]  # 5 → 7 is over 24 h
    hourly = np.arange(10) * 3600
    i1, i2 = _spaced_pairs(hourly)
    assert list(i1) == list(range(9)) and list(i2) == list(range(1, 10))  # ≥ 1 h apart: consecutive


def test_level_offsets_do_not_move_the_fit() -> None:
    """Per-sensor comfort offsets live in the estimator only; a sensor that reads 0.7 K low fits the same
    house as one on the comfort scale (pairs are differences of one sensor)."""
    syn = _three_sensors(False)
    shifted = make(days=21, sparse=False)
    shifted.events = {k: [(t, round(v + 0.7, 2)) for t, v in evs] for k, evs in syn.events.items()}
    a, _ = fit(syn)
    b, _ = fit(shifted)
    for k in ("a", "b"):
        assert getattr(a.house, k) == pytest.approx(getattr(b.house, k), rel=0.05)


def test_house_supply_prefers_the_calculated_supply() -> None:
    """The measured supply after a hot-water cycle (above the curve while DM recovers) would credit the
    repaid heat a second time; the house fit uses the calculated supply where it exists (v0.2)."""
    from custom_components.heatpump_planner.core.identify import _supply

    n = 4
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(ts_calc=np.array([30.0, 30.0, np.nan, np.nan]), ts_meas=np.array([33.0, 22.0, 31.0, 23.0]),
                hw=np.array([0.0, 1.0, 0.0, 1.0]))  # fmt: skip
    bins = TrainingBins(t=T0 + 900 * np.arange(n), dt_h=np.full(n, 0.25), cols=cols)
    assert list(_supply(bins)) == [30.0, 30.0, 31.0, 23.0]

"""Censored indoor estimator: tracking a sparse quantised sensor, censoring, glitches, restart."""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import serialize
from custom_components.heatpump_planner.core.estimator import IndoorEstimator, StepDrivers
from custom_components.heatpump_planner.core.identify import default_priors
from custom_components.heatpump_planner.core.types import EstimatorState, HouseParams, ModelFit, TrustLevel

from .synth_house import T0, TRUTH, make

H = 3600
SID = "sensor.up"


def model(house: HouseParams = TRUTH) -> ModelFit:
    p = default_priors("other", 5.0, 40.0, False)
    return ModelFit(house, p.curve, p.elec, p.dm, (0.05,) * 24, None, 0.0, TrustLevel.NONE, "prior", 0)


def steady(
    t_in: float = 20.0, t_out: float = 0.0, house: HouseParams = TRUTH
) -> Callable[[int], StepDrivers]:
    """Drivers whose equilibrium is exactly `t_in`."""
    ts = t_in + (house.a * (t_in - t_out) - house.d) / house.b
    return lambda ts_: StepDrivers(t_out, ts, 0.0, 0.0, math.nan, 0.0, 12)


def test_tracks_sparse_quantised_sensor() -> None:
    syn = make(days=6, step=0.3)
    c = syn.cols
    n = len(syn.t)

    def drivers(ts: int) -> StepDrivers:
        i = min(n - 1, max(0, (ts - T0) // 900))
        return StepDrivers(c["t_out"][i], c["ts_calc"][i], c["ghi"][i], c["wind"][i], math.nan, c["hw"][i], 0)

    wrong = replace(TRUTH, a=TRUTH.a * 1.2, b=TRUTH.b * 0.85, d=0.04)  # an imperfect model
    est = IndoorEstimator(None, [SID])
    est.set_quantisation(SID, 0.3, 0.3)
    events = syn.events["sensor.sparse"]
    gaps = np.diff([e[0] for e in events]) / H
    assert np.median(gaps) > 4  # a sparse sensor (≈ 6–10 h between reports)
    k, errs = 0, []
    for i in range(n):
        end = int(syn.t[i]) + 900
        while k < len(events) and events[k][0] <= end:
            est.report(SID, events[k][0], events[k][1])
            k += 1
        est.predict(end, drivers, model(wrong))
        t_in, _ = est.zone()
        if t_in is not None:
            errs.append(t_in - syn.temp[i + 1])
    assert len(errs) > 0.9 * n
    assert math.sqrt(np.mean(np.square(errs))) < 0.25


def test_no_sigma_shrinkage_without_reports() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    est.set_stale(SID, 72 * H)
    sigmas = []
    for k in range(1, 4 * 48 + 1):
        est.predict(T0 + 900 * k, steady(), model())
        sigmas.append(est.zone()[1])
    assert all(b >= a for a, b in itertools.pairwise(sigmas))
    p0 = 0.3**2 / 3 + 0.04
    assert sigmas[-1] == pytest.approx(math.sqrt(p0 + 0.005 * 48))
    assert est.state.sensors[0].t == pytest.approx(20.0, abs=1e-6)


def test_censoring_clamp() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    hot = lambda ts: StepDrivers(0.0, 60.0, 0.0, 0.0, math.nan, 0.0, 12)
    for k in range(1, 97):
        est.predict(T0 + 900 * k, hot, model())
    s = est.state.sensors[0]
    assert s.t == pytest.approx(20.3)  # y_last + q_r
    assert s.p <= 0.3**2 / 3 + 1e-12
    est.report(SID, T0 + 24 * H, 20.6)  # the next real report moves it on
    assert est.state.sensors[0].t > 20.3


def test_glitch_filter() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    assert est.report(SID, T0 + H, 25.0) == ["indoor_glitch"]
    assert est.state.sensors[0].y_last == 20.0
    assert est.report(SID, T0 + 2 * H, 20.1) == []  # back to normal: the glitch is dropped
    assert est.state.sensors[0].t == pytest.approx(20.1, abs=0.1)
    assert est.report(SID, T0 + 3 * H, 25.0) == ["indoor_glitch"]
    assert est.report(SID, T0 + 4 * H, 25.1) == ["indoor_jump"]  # confirmed within 2q: accepted
    s = est.state.sensors[0]
    assert s.t == 25.1 and s.y_last == 25.1


def test_indoor_jump_flag() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    assert est.report(SID, T0 + 900, 21.5) == ["indoor_jump"]  # |ν| > 4·sqrt(P + R) but < 3 K


def test_restart_propagation_and_reinit() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    est.predict(T0 + 2 * H, steady(), model())
    stored = serialize.load(EstimatorState, serialize.dump(est.state))

    recent = IndoorEstimator(stored, [SID, "sensor.new"])
    assert not recent.restart(T0 + 5 * H, {SID: (19.0, T0 + 5 * H)})
    recent.predict(T0 + 5 * H, steady(), model())
    s = recent.state.sensors[0]
    assert s.t == pytest.approx(20.0, abs=1e-6) and s.y_last == 20.0
    assert recent.state.sensors[1].y_last is None

    old = IndoorEstimator(stored, [SID])
    assert old.restart(T0 + 9 * H, {SID: (19.0, T0 + 8 * H)})
    s = old.state.sensors[0]
    assert (s.t, s.y_last, s.ts_last) == (19.0, 19.0, T0 + 8 * H)
    assert s.p == pytest.approx(0.3**2 / 3 + 0.04)


def test_freshness_touch_and_unknown_zone() -> None:
    est = IndoorEstimator(None, [SID])
    est.predict(T0, steady(), model())
    est.report(SID, T0, 20.0)
    est.set_stale(SID, 6 * H)
    est.predict(T0 + 5 * H, steady(), model())
    assert est.zone()[0] == pytest.approx(20.0)
    est.predict(T0 + 7 * H, steady(), model())
    t_in, sigma7 = est.zone()
    assert t_in is None
    est.predict(T0 + 17 * H, steady(), model())
    _, sigma17 = est.zone()
    assert sigma17**2 == pytest.approx(sigma7**2 + 0.01 * 10)
    est.touch(SID, T0 + 17 * H)  # re-reported unchanged and valid: fresh again
    assert est.zone()[0] == pytest.approx(20.0)


def test_disturbance_learns_and_is_clipped() -> None:
    est = IndoorEstimator(None, [SID])
    fit = model()
    est.predict(T0, steady(house=TRUTH), fit)
    est.report(SID, T0, 20.0)
    warm = replace(TRUTH, d=TRUTH.d + 0.3)  # the house gains 0.3 K/h more than the model says
    truth = IndoorEstimator(None, ["x"])
    truth.predict(T0, steady(house=TRUTH), model(warm))
    truth.report("x", T0, 20.0)
    for k in range(1, 13):
        ts = T0 + k * 2 * H
        truth.predict(ts, steady(house=TRUTH), model(warm))
        est.report(SID, ts, round(truth.state.sensors[0].t, 1))
    d = est.state.d
    assert d > TRUTH.d
    assert d <= TRUTH.d + 0.1 + 1e-12
    assert serialize.load(EstimatorState, serialize.dump(est.state)) == est.state


def _three(values: tuple[float, float, float]) -> IndoorEstimator:
    ids = ["sensor.head", "sensor.smoke_a", "sensor.smoke_b"]
    est = IndoorEstimator(None, ids)
    est.predict(T0, steady(), model())
    for i, (sid, v) in enumerate(zip(ids, values, strict=True)):
        est.set_quantisation(sid, (0.01, 0.1, 0.1)[i], (0.01, 0.1, 0.1)[i])
        est.report(sid, T0 + 60 * i, v)
    est.predict(T0 + 2 * H, steady(), model())
    return est


def test_default_offsets_and_weights_are_the_plain_mean() -> None:
    est = _three((20.4, 19.7, 19.6))
    t_in, sigma = est.zone()
    sensors = est.state.sensors
    assert t_in == sum(s.t for s in sensors) / 3  # exactly v0.1
    assert sigma == math.sqrt(sum(s.p for s in sensors) / 3)
    for s in sensors:
        est.set_comfort(s.entity_id, 0.0, 1.0)
    assert est.zone() == (t_in, sigma)


def test_offsets_and_weights_put_sensors_on_the_comfort_scale() -> None:
    """Two ceiling sensors reading 0.7 K below head height, with offset +0.7 and weight 0.5 each, and the
    head-height sensor at weight 2: the zone is the head-height temperature."""
    est = _three((20.4, 19.7, 19.7))
    est.set_comfort("sensor.smoke_a", 0.7, 0.5)
    est.set_comfort("sensor.smoke_b", 0.7, 0.5)
    est.set_comfort("sensor.head", 0.0, 2.0)
    by = {s.entity_id: s for s in est.state.sensors}
    t_in, sigma = est.zone()
    expect = (
        2 * by["sensor.head"].t + 0.5 * (by["sensor.smoke_a"].t + 0.7) + 0.5 * (by["sensor.smoke_b"].t + 0.7)
    ) / 3
    assert t_in == pytest.approx(expect)
    assert t_in == pytest.approx(20.4, abs=0.05)
    var = (2 * by["sensor.head"].p + 0.5 * by["sensor.smoke_a"].p + 0.5 * by["sensor.smoke_b"].p) / 3
    assert sigma == pytest.approx(math.sqrt(var))
    # the offset is not a measurement: the stored estimates stay on each sensor's own scale
    assert by["sensor.smoke_a"].t == pytest.approx(19.7, abs=0.05)


def test_zero_weights_fall_back_to_equal_and_stale_sensors_drop_out() -> None:
    est = _three((20.4, 19.7, 19.7))
    for sid in ("sensor.head", "sensor.smoke_a", "sensor.smoke_b"):
        est.set_comfort(sid, 0.0, 0.0)
    plain = sum(s.t for s in est.state.sensors) / 3
    assert est.zone()[0] == pytest.approx(plain)
    est.set_comfort("sensor.head", 0.0, 2.0)
    est.set_stale("sensor.head", 1 * H)  # head sensor silent for 2 h: only the (weight 0) others remain
    assert est.zone()[0] == pytest.approx(19.7, abs=0.05)

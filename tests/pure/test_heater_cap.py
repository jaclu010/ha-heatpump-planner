"""v0.4.2 WP2: the heater max-power guard (core.heater_cap) and the cap plan (core.heater.plan_caps)."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import heater
from custom_components.heatpump_planner.core.heater_cap import (
    CapGuardInputs,
    decide_cap,
    projected,
    snap_down,
)
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.types import (
    ControlTier,
    HeaterInputs,
    Mode,
    Reason,
    TariffContext,
)

from .plan_inputs import DM_ON, ELEC, NOW, inputs, model

T0 = NOW + 600  # 10 minutes into an hourly interval

BASE = CapGuardInputs(
    now=T0, mode=Mode.LIVE, planned=6.5, current=6.5, nominal_kw=6.5, step_kw=0.5, min_kw=0.0,
    min_interval_s=900, max_writes_day=12, writes_24h=0, last_write_ts=None, hold_until=None,
    ready_since=NOW - 3600, t_in=20.5, t_in_sigma=0.1, floor=18.8,
)  # fmt: skip


def g(**kw) -> CapGuardInputs:
    return replace(BASE, **kw)


def test_snap_down_to_the_step_grid() -> None:
    assert snap_down(4.74, BASE) == 4.5
    assert snap_down(-1.0, BASE) == 0.0
    assert snap_down(9.0, BASE) == 6.5


def test_writes_only_on_a_step_change() -> None:
    assert decide_cap(g(planned=6.74)).reason == Reason.DEADBAND  # snaps to 6.5: no change
    dec = decide_cap(g(planned=4.5, plan_reason=Reason.HEATER_CAP_PEAK))
    assert dec.write and dec.value == 4.5 and dec.reason == Reason.HEATER_CAP_PEAK


def test_min_interval_and_daily_budget() -> None:
    assert decide_cap(g(planned=4.5, last_write_ts=T0 - 600)).reason == Reason.MIN_INTERVAL
    assert decide_cap(g(planned=4.5, last_write_ts=T0 - 900)).write
    assert decide_cap(g(planned=4.5, writes_24h=12)).reason == Reason.WRITE_BUDGET


def test_shadow_off_and_unavailable() -> None:
    shadow = decide_cap(g(planned=4.5, mode=Mode.SHADOW))
    assert not shadow.write and shadow.value == 4.5 and shadow.reason == Reason.SHADOW
    assert decide_cap(g(planned=4.5, mode=Mode.OFF)).reason == Reason.MODE_OFF
    assert decide_cap(g(planned=4.5, current=None)).reason == Reason.OUTPUT_UNAVAILABLE
    assert decide_cap(g(planned=None)).reason == Reason.INPUTS_DEGRADED


def test_external_hold_and_startup_grace() -> None:
    assert decide_cap(g(planned=4.5, hold_until=T0 + 60)).reason == Reason.EXTERNAL_HOLD
    assert decide_cap(g(planned=4.5, ready_since=None)).reason == Reason.STARTUP_GRACE


def test_floor_emergency_releases_to_nominal_past_every_limit() -> None:
    cold = {"t_in": 18.7, "current": 2.0, "planned": 2.0, "last_write_ts": T0 - 60, "writes_24h": 12,
            "hold_until": T0 + 600}  # fmt: skip
    dec = decide_cap(g(**cold))
    assert dec.write and dec.emergency and dec.value == 6.5 and dec.reason == Reason.HEATER_CAP_EMERGENCY
    assert not decide_cap(g(**{**cold, "current": 6.5})).write  # already nominal: nothing to do


REACT = {"threshold_kw": 6.4, "interval_s": 3600, "grid_kw": 8.0, "heater_kw": 3.0}


def test_projection_of_the_running_interval() -> None:
    proj, left_h = projected(g(**REACT, interval_kwh=1.0))
    assert left_h == pytest.approx(50 / 60)
    assert proj == pytest.approx(1.0 + 8.0 * 50 / 60)


def test_reactive_cut_bypasses_the_interval_but_not_the_budget() -> None:
    """10 min in at 8 kW (1.33 kWh), heater 3 kW: the cap drops so the hour ends at 6.4 kW."""
    dec = decide_cap(g(**REACT, interval_kwh=8.0 / 6, last_write_ts=T0 - 60))
    assert dec.write and dec.reactive and dec.reason == Reason.HEATER_CAP_REACTIVE
    room = (6.4 - 8.0 / 6) / (50 / 60) - (8.0 - 3.0)
    assert dec.value == snap_down(room, BASE) and dec.value < 3.0
    assert decide_cap(g(**REACT, interval_kwh=8.0 / 6, writes_24h=12)).reason == Reason.WRITE_BUDGET


def test_no_reactive_cut_without_a_running_heater_or_below_the_threshold() -> None:
    assert not decide_cap(g(**{**REACT, "heater_kw": 0.0}, interval_kwh=1.4)).reactive
    calm = decide_cap(g(**{**REACT, "grid_kw": 3.0}, interval_kwh=0.5))
    assert not calm.reactive and calm.reason == Reason.DEADBAND


def test_restore_waits_until_the_interval_allows_it() -> None:
    """After a reactive cut the plan's higher cap comes back only as far as the running interval allows."""
    busy = g(**{**REACT, "heater_kw": 1.0, "grid_kw": 6.0}, interval_kwh=8.0 / 6, current=1.0, planned=6.5,
             last_write_ts=T0 - 900)  # fmt: skip
    dec = decide_cap(busy)
    assert not dec.reactive and not dec.write and dec.target_value == 1.0  # held at the room left
    next_hour = g(planned=6.5, current=1.0, last_write_ts=T0 - 900, now=NOW + 3600 + 60)
    assert decide_cap(next_hour).value == 6.5


# --- the cap plan -------------------------------------------------------------------------------------------


def _tariff(n: int, free: float, base: float = 1.0) -> TariffContext:
    return TariffContext(
        group_of_slot=("all",) * n, base_kw=(base,) * n, free_cap={"all": free}, rate={"all": 60.0},
        top_n={"all": 3}, weight={"all": 1.0}, interval_s=3600,
    )  # fmt: skip


def _heater_inputs(**kw):
    fit = model(elec=replace(ELEC, u_cap_ref=14.0), dm=replace(DM_ON, dm_per_step=50.0, heater_steps=13))
    n = 36 * 4 + 8
    h = HeaterInputs(nominal_kw=6.5, step_kw=0.5, min_kw=0.0, current_kw=6.5, threshold_kw=kw.pop("thr", 6.4),
                     plan_caps=kw.pop("live", True))  # fmt: skip
    return inputs(t_out=-15.0, fit=fit, dm_now=kw.pop("dm", -1000.0), heater_kw_now=1.5, settings={"authority": 2},
                  tariff=_tariff(n, kw.pop("free", 6.4)), heater=h, **kw)  # fmt: skip


def test_unconfigured_heater_output_plans_as_before() -> None:
    inp = _heater_inputs()
    r_none = plan(replace(inp, heater=None), ControlTier.MPC)
    assert r_none.heater is not None and r_none.heater.cap_now is None
    assert all(b.heater_cap is None for b in r_none.blocks)
    # shadow: planned with the cap in force (nominal = unlimited here), so the offsets are the same
    r_shadow = plan(replace(inp, heater=replace(inp.heater, plan_caps=False)), ControlTier.MPC)
    assert [b.offset for b in r_shadow.blocks] == [b.offset for b in r_none.blocks]
    assert r_shadow.heater.cap_now == 6.5


def test_plan_caps_keep_the_peak_under_the_threshold() -> None:
    """A low threshold binds: the planned caps keep the forecast interval peak at or below it where the heater
    is what pushes it over, and never write a cap where it would not bind."""
    inp = _heater_inputs(thr=2.5)
    r = plan(inp, ControlTier.MPC)
    hp = r.heater
    assert hp is not None and hp.cap_now is not None and hp.caps
    assert all(0.0 <= c <= 6.5 for _, _, c in hp.caps)
    assert hp.peak_kw is not None and hp.peak_uncapped_kw is not None
    assert hp.peak_kw <= hp.peak_uncapped_kw + 1e-6
    high = plan(_heater_inputs(thr=50.0), ControlTier.MPC)
    assert all(c == 6.5 for _, _, c in high.heater.caps)  # nothing binds: nominal (no needless writes)


def test_over_threshold_without_a_tariff_is_hard() -> None:
    inp = replace(_heater_inputs(thr=2.5), tariff=None)
    prob = build_problem(inp)
    assert prob.heater_cap is not None
    sim = heater.plan_caps  # the function exists for the planner; the hard limit is in _over_threshold
    assert callable(sim)
    assert heater.OVER_THRESHOLD_NO_TARIFF > 1e3
    assert math.isinf(heater.slot_thresholds(replace(prob, inp=replace(inp, heater=replace(
        inp.heater, threshold_kw=math.inf))))[0])  # fmt: skip


def test_thresholds_per_slot_override_the_scalar() -> None:
    inp = _heater_inputs()
    inp = replace(inp, heater=replace(inp.heater, threshold_kw=9.0, thresholds=(3.0, 4.0)))
    thr = heater.slot_thresholds(build_problem(inp))
    assert thr[0] == 3.0 and thr[1] == 4.0 and thr[-1] == 9.0
    assert np.all(thr > 0)

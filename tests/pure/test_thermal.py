"""House model: exact step vs fine Euler, neutral u, capacity deficit and ρ, plan simulation."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core import thermal
from custom_components.heatpump_planner.core.curve import supply
from custom_components.heatpump_planner.core.heatpump import heat_kw_per_k
from custom_components.heatpump_planner.core.types import (
    ComfortSchedule,
    CurveParams,
    DmParams,
    ElecParams,
    HouseParams,
    ModelFit,
    PlanInputs,
    PlannerSettings,
    PriceSeries,
    TrustLevel,
    WeatherSeries,
)

HOUSE = HouseParams(a=0.0113, b=0.0137, c=3e-4, d=0.05, w=0.0, e=0.0)
NOW = 1_794_000_000 - 1_794_000_000 % 3600  # a whole UTC hour in Nov 2026


def euler(T, t_out, ts, ghi, wind, t_adj, hw, u_cap, rho, p, h, dt_s=1.0):
    """Reference: forward Euler (1 s steps: 10 s is too coarse for the strong-coupling cases)."""
    n = round(h * 3600 / dt_s)
    dt = h / n
    for _ in range(n):
        u = max(ts - T, 0.0)  # hot water costs capacity, not heat (repaid through DM)
        ucap = u_cap * (1 - hw) if math.isfinite(u_cap) else math.inf
        u_eff = min(u, ucap)
        u_del = u_eff + rho * (1 - hw) * (u - u_eff)
        T += dt * ((p.a + p.w * wind) * (t_out - T) + p.e * (t_adj - T) + p.b * u_del + p.c * ghi + p.d)
    return T


STRONG = HouseParams(a=0.08, b=0.2, c=0.003, d=0.05, w=0.004, e=0.05)
CASES = {
    "A_no_heat": (22.0, 0.0, 20.0, 0.0, 0.0, 21.0, 0.0, math.inf, 0.0, HOUSE, 0.25),
    "B_unlimited": (20.0, -5.0, 35.0, 100.0, 3.0, 21.0, 0.1, math.inf, 0.0, HOUSE, 0.25),
    "C_limited": (20.0, -10.0, 45.0, 0.0, 0.0, 21.0, 0.0, 10.0, 0.3, STRONG, 0.25),
    "C_heater_full": (20.0, -10.0, 45.0, 0.0, 5.0, 21.0, 0.2, 10.0, 1.0, STRONG, 0.25),
    "cross_A_to_B": (20.05, -20.0, 20.0, 0.0, 5.0, 18.0, 0.0, math.inf, 0.0, STRONG, 2.0),
    "cross_B_to_A_sun": (19.95, 5.0, 20.0, 900.0, 0.0, 22.0, 0.0, math.inf, 0.0, STRONG, 3.0),
    "cross_B_to_C": (24.9, -20.0, 35.0, 0.0, 0.0, 18.0, 0.0, 10.0, 0.2, STRONG, 3.0),
    "cross_C_to_B": (14.0, 10.0, 25.0, 500.0, 0.0, 22.0, 0.0, 8.0, 0.0, STRONG, 4.0),
    "cross_A_B_C": (20.2, -20.0, 20.1, 0.0, 5.0, 18.0, 0.0, 0.05, 0.1, STRONG, 1.0),
    "hw_full": (20.0, -5.0, 35.0, 0.0, 0.0, 21.0, 1.0, 10.0, 0.5, HOUSE, 0.25),
}


@pytest.mark.parametrize("case", list(CASES))
def test_step_matches_fine_euler(case: str) -> None:
    args = CASES[case]
    t1, _, _ = thermal.step_exact(np.array(args[0]), *args[1:])
    assert float(t1) == pytest.approx(euler(*args), abs=1e-3)


def test_crossing_cases_really_cross() -> None:
    for name, ts_side in (("cross_A_to_B", -1), ("cross_B_to_A_sun", 1)):
        args = CASES[name]
        t1, _, _ = thermal.step_exact(np.array(args[0]), *args[1:])
        assert np.sign(float(t1) - args[2]) == ts_side
    args = CASES["cross_A_B_C"]
    t1, _, deficit = thermal.step_exact(np.array(args[0]), *args[1:])
    assert float(t1) < args[2] - args[7]
    assert float(deficit) > 0


def test_step_broadcasts_grid_against_actions() -> None:
    grid = np.linspace(17.0, 23.0, 61)
    ts = np.array([20.0, 28.0, 36.0])[:, None]
    t1, u_eff, deficit = thermal.step_exact(grid, -5.0, ts, 50.0, 2.0, math.nan, 0.1, 12.0, 0.4, HOUSE, 0.25)
    assert t1.shape == u_eff.shape == deficit.shape == (3, 61)
    for i in (0, 1, 2):
        for g in (0, 30, 60):
            one = thermal.step_exact(
                np.array(grid[g]), -5.0, ts[i, 0], 50.0, 2.0, math.nan, 0.1, 12.0, 0.4, HOUSE, 0.25
            )
            assert t1[i, g] == pytest.approx(float(one[0]), abs=1e-12)
    assert np.all(np.diff(t1, axis=1) > 0)  # warmer start, warmer end
    assert np.all(np.diff(t1, axis=0) >= 0)  # more supply, warmer end


def test_trapezoid_means_and_deficit() -> None:
    T0, ts, hw, cap = 20.0, 45.0, 0.2, 10.0
    t1, u_eff, deficit = thermal.step_exact(
        np.array(T0), -10.0, ts, 0.0, 0.0, math.nan, hw, cap, 0.0, HOUSE, 0.25
    )
    T1 = float(t1)

    def parts(T: float) -> tuple[float, float]:
        u = ts - T
        return (1 - hw) * cap, (1 - hw) * (u - (1 - hw) * cap)

    assert float(u_eff) == pytest.approx((parts(T0)[0] + parts(T1)[0]) / 2)
    assert float(deficit) == pytest.approx((parts(T0)[1] + parts(T1)[1]) / 2)
    assert float(deficit) == pytest.approx(0.8 * ((45 - 20) - 8), abs=0.05)  # T drifts down a little


def test_hot_water_share_is_repaid_within_capacity() -> None:
    """With spare capacity the slot delivers the heating-only demand whatever the hot-water share; only
    when (1 − hw)·u_cap is below the demand does hot water cost heat (the shortfall is the deficit)."""
    args = (np.array(20.0), -5.0, 35.0, 0.0, 0.0, math.nan)
    no_hw = thermal.step_exact(*args, 0.0, 30.0, 0.0, HOUSE, 0.25)
    some = thermal.step_exact(*args, 0.4, 30.0, 0.0, HOUSE, 0.25)
    assert float(some[0]) == pytest.approx(float(no_hw[0]))
    assert float(some[2]) == pytest.approx(0.0)
    tight = thermal.step_exact(*args, 0.6, 30.0, 0.0, HOUSE, 0.25)  # 12 K left for a 15 K demand
    assert float(tight[0]) < float(no_hw[0])
    assert float(tight[1]) == pytest.approx(12.0)
    assert float(tight[2]) == pytest.approx(0.4 * (15.0 - 12.0), abs=0.05)


def test_rho_one_equals_unlimited_capacity() -> None:
    args = {
        "t_out": -10.0,
        "ts": 45.0,
        "ghi": 0.0,
        "wind": 0.0,
        "t_adj": math.nan,
        "hw": 0.0,
        "p": STRONG,
        "h": 0.25,
    }
    full = thermal.step_exact(np.array(20.0), u_cap=10.0, rho=1.0, **args)[0]
    free = thermal.step_exact(np.array(20.0), u_cap=math.inf, rho=0.0, **args)[0]
    none = thermal.step_exact(np.array(20.0), u_cap=10.0, rho=0.0, **args)[0]
    assert float(full) == pytest.approx(float(free), abs=1e-12)
    assert float(none) < float(full)


def test_capacity_limited_steady_state() -> None:
    """With ρ = 0 the house settles where losses equal b·ucap, whatever the supply."""
    p = replace(HOUSE, c=0.0, d=0.0)
    T = np.array(20.0)
    for _ in range(4 * 24 * 40):
        T, _, deficit = thermal.step_exact(T, -10.0, 60.0, 0.0, 0.0, math.nan, 0.0, 15.0, 0.0, p, 0.25)
    assert float(T) == pytest.approx(-10.0 + p.b * 15.0 / p.a, abs=0.05)
    assert float(deficit) > 0


@pytest.mark.parametrize(
    ("t_out", "ghi", "wind", "t_adj", "hw", "p"),
    [
        (0.0, 0.0, 0.0, math.nan, 0.0, HOUSE),
        (-10.0, 200.0, 4.0, 22.0, 0.15, replace(HOUSE, w=0.002, e=0.01)),
    ],
)
def test_neutral_u_holds_target(t_out, ghi, wind, t_adj, hw, p) -> None:
    target = 20.0
    u = thermal.neutral_u(target, t_out, ghi, wind, t_adj, hw, p)
    assert u > 0
    T = np.array(target)
    for _ in range(96):
        T, _, _ = thermal.step_exact(T, t_out, target + u, ghi, wind, t_adj, hw, math.inf, 0.0, p, 0.25)
    assert float(T) == pytest.approx(target, abs=1e-6)


def test_neutral_u_zero_when_gains_cover_losses() -> None:
    assert thermal.neutral_u(20.0, 19.0, 800.0, 0.0, math.nan, 0.0, HOUSE) == 0.0
    assert thermal.neutral_u(20.0, -10.0, 0.0, 0.0, math.nan, 1.0, HOUSE) == 0.0


# --- simulate ---------------------------------------------------------------------------------------------

CURVE = CurveParams(
    beta0=29.0, s=0.5, g=1.5, tau_f_h=3.0, ts_min=20.0, ts_max=55.0, bias_tau_h=math.inf, prior_only=True
)
DM = DmParams(
    enabled=True, heater_start=-700.0, heater_hyst=100.0, k_cap=60.0, k_hw=60.0, k_rec=60.0, dm_max=0.0,
    heater_step_kw=0.5, heater_steps=6,
)  # fmt: skip


def make_inputs(
    *,
    now: int = NOW,
    t_out: float = 0.0,
    ghi: float = 0.0,
    ts_now: float | None = 31.0,
    offset_now: float = 0.0,
    u_cap: float = math.inf,
    dm: DmParams = DM,
    dm_now: float | None = None,
    heater_kw_now: float | None = None,
    house: HouseParams = HOUSE,
) -> PlanInputs:
    n = 36 * 4 + 4
    slot0 = now - now % 900
    hours = 40
    weather = WeatherSeries(
        start=now - now % 3600 - 3600,
        t_out=(t_out,) * hours,
        wind=(0.0,) * hours,
        ghi=(ghi,) * hours,
        cloud=(math.nan,) * hours,
        ghi_estimated=False,
        source="test",
        fetched_at=now,
    )
    prices = PriceSeries(
        start=slot0, total=(1.0,) * n, spot=(math.nan,) * n, estimated=(False,) * n,
        source=("primary",) * n, currency="SEK", fetched_at=now, known_until=slot0 + n * 900,
    )  # fmt: skip
    comfort = ComfortSchedule(
        start=slot0, target=(20.0,) * n, lower=(19.7,) * n, upper=(21.0,) * n, floor=(18.5,) * n,
        quiet=(False,) * n, ramp=(False,) * n,
    )  # fmt: skip
    elec = ElecParams(
        p0=0.03, k_e=0.067, gamma=0.03, gamma_out=0.0, eta=0.3, u_cap_ref=u_cap, cap_factor=(1.0,) * 24,
        p_hw=1.5, cop_ref=3.0,
    )  # fmt: skip
    model = ModelFit(
        house=house, curve=CURVE, elec=elec, dm=dm, hw_profile=(0.0,) * 24, metrics=None, confidence=0.0,
        trust=TrustLevel.NONE, source="prior", fitted_at=now,
    )  # fmt: skip
    settings = PlannerSettings(
        offset_min=-3, offset_max=3, offset_step=1.0, fallback_offset=0, authority=1, max_authority=3,
        up_per_block=1, down_per_block=2, switch_cost=0.03, switch_cost_per_step=0.015, flex_scale=1.0,
        horizon_h=36, fine_zone_h=6.0, fine_block_min=30, max_supply_c=55.0, quiet_no_boost=True,
        robust_check=True, dm_margin=100.0,
    )  # fmt: skip
    return PlanInputs(
        now=now, tz="Europe/Stockholm", deadline_s=8.0, t_in=20.0, t_in_sigma=0.1, t_out_meas=t_out,
        ts_now=ts_now, ts_now_kind="calculated", offset_now=offset_now, t_out_f_now=t_out, dm_now=dm_now,
        heater_kw_now=heater_kw_now, hw_now=False, t_adj_now=None, prices=prices, weather=weather,
        comfort=comfort, model=model, settings=settings, hw_share=(0.0,) * n, hw_blocks=(), tariff=None,
        lead_margin=(0.0,) * n, p_ref=1.0, prev_plan_offsets=(),
    )  # fmt: skip


def test_drivers_partial_first_slot_and_bias() -> None:
    inp = make_inputs(now=NOW + 300, ts_now=33.0)
    d = thermal.drivers(inp, 8)
    assert d.h[0] == pytest.approx(600 / 3600)
    assert np.all(d.h[1:] == 0.25)
    assert d.start[0] == NOW
    assert d.bias == pytest.approx(33.0 - (29.0 + 0.5 * 20.0))
    assert d.dt_from_now_h[0] == 0.0
    assert np.allclose(d.t_out, 0.0) and np.allclose(d.t_out_f, 0.0)
    ts0 = supply(CURVE, d.t_out_f, np.array([0.0, 1.0]), d.bias, d.dt_from_now_h)[0]
    assert ts0 == pytest.approx([33.0, 34.5])  # relative form at now


def test_simulate_matches_manual_steps() -> None:
    inp = make_inputs(ghi=100.0)
    n = 16
    offsets = np.array([0, 0, 1, 1, 1, 1, 0, 0, -1, -1, -1, -1, 0, 0, 0, 0], dtype=float)
    hw = np.where(np.arange(n) == 5, 1.0, 0.1)
    tr = thermal.simulate(20.0, offsets, inp, hw)
    T = 20.0
    for j in range(n):
        ts = 31.0 + 1.5 * offsets[j]
        T, _, _ = thermal.step_exact(
            np.array(T), 0.0, ts, 100.0, 0.0, math.nan, hw[j], math.inf, 0.5, HOUSE, 0.25
        )
        T = float(T)
        assert tr.T[j] == pytest.approx(T, abs=1e-12)
        assert tr.ts[j] == pytest.approx(ts)
    assert tr.dm is None
    assert np.all(tr.heater_kw == 0.0)  # no capacity limit, no deficit
    assert tr.p_el[5] == pytest.approx(1.5)  # full hot-water slot
    assert np.all(tr.p_el[tr.ts > 30] > 0.03)


def test_simulate_batch_equals_single() -> None:
    inp = make_inputs(u_cap=12.0, dm_now=-500.0)
    plans = np.array([[0.0] * 12, [1.0] * 12, [2.0] * 6 + [0.0] * 6])
    hw = np.full(12, 0.05)
    batch = thermal.simulate(np.array([20.0, 19.5, 20.5]), plans, inp, hw)
    for i, t0 in enumerate((20.0, 19.5, 20.5)):
        single = thermal.simulate(t0, plans[i], inp, hw)
        for field in ("T", "ts", "p_el", "heater_kw", "dm", "u_eff", "deficit", "rho"):
            assert np.allclose(getattr(batch, field)[i], getattr(single, field)), field


def test_simulate_pessimistic_is_colder() -> None:
    inp = make_inputs(ghi=150.0, u_cap=12.0)
    offsets = np.zeros(24)
    nominal = thermal.simulate(20.0, offsets, inp, np.zeros(24))
    pess = thermal.simulate(20.0, offsets, inp, np.zeros(24), pessimistic=True)
    assert np.all(pess.T < nominal.T)
    assert np.all(pess.ts >= nominal.ts)  # the pump's curve sees the colder outdoor too


def test_simulate_dm_heater_and_rho() -> None:
    house = replace(HOUSE, a=0.03)
    inp = make_inputs(t_out=-15.0, ts_now=40.0, u_cap=10.0, dm_now=-600.0, house=house)
    n = 4 * 12
    tr = thermal.simulate(19.0, np.full(n, 2.0), inp, np.zeros(n))
    assert tr.dm is not None
    assert np.all(tr.deficit > 0)
    assert tr.dm[0] < -600.0
    on = tr.heater_kw > 0
    assert on.any()
    first = int(np.argmax(on))
    assert first >= 1 and tr.dm[first - 1] <= -700.0  # starts once DM reached heater_start
    assert np.all(tr.dm[: first - 1] > -700.0)
    assert np.all(tr.rho[on] > 0) and np.all(tr.rho[~on] == 0)
    ke = heat_kw_per_k(inp.model.elec)
    assert np.allclose(tr.heater_kw, tr.rho * ke * tr.deficit)
    assert np.all(tr.heater_kw <= 3.0 * 1.01)  # ρ is set from the deficit at slot start
    # without DM data the no-DM fallback share applies everywhere
    no_dm = make_inputs(t_out=-15.0, ts_now=40.0, u_cap=10.0, dm=replace(DM, enabled=False, rho_no_dm=0.2))
    tr2 = thermal.simulate(19.0, np.full(n, 2.0), no_dm, np.zeros(n))
    assert tr2.dm is None
    assert np.allclose(tr2.rho, 0.2)
    assert np.allclose(tr2.heater_kw, 0.2 * ke * tr2.deficit)


def test_simulate_hot_water_drains_dm() -> None:
    inp = make_inputs(dm_now=-100.0, u_cap=30.0)
    n = 8
    base = thermal.simulate(20.0, np.zeros(n), inp, np.zeros(n))
    with_hw = thermal.simulate(20.0, np.zeros(n), inp, np.where(np.arange(n) < 2, 1.0, 0.0))
    assert base.dm[-1] == pytest.approx(0.0)  # recovers to dm_max
    drain = 60.0 * (with_hw.ts[0] - 22.0)  # one DM per K of calculated supply above 22 °C and minute
    assert with_hw.dm[1] == pytest.approx(-100.0 - drain * 0.5)
    hot = thermal.simulate(20.0, np.full(n, 2.0), inp, np.where(np.arange(n) < 2, 1.0, 0.0))
    assert hot.dm[1] < with_hw.dm[1]  # a higher offset drains faster during hot water

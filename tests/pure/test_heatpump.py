"""Electric model, capacity lookups, DM proxy, heater steps and heater risk ρ."""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.heatpump import (
    dm_step,
    elec_kw,
    heat_kw_per_k,
    heater_kw,
    heater_risk,
    hp_kw,
    hw_drain,
    u_cap_at,
)
from custom_components.heatpump_planner.core.types import DmParams, ElecParams

CAP = tuple([0.67] * 6 + [1.0] * 16 + [0.67] * 2)
ELEC = ElecParams(
    p0=0.03,
    k_e=0.067,
    gamma=0.03,
    gamma_out=0.02,
    eta=0.3,
    u_cap_ref=15.0,
    cap_factor=CAP,
    p_hw=1.5,
    cop_ref=3.0,
)
DM = DmParams(
    enabled=True, heater_start=-700.0, heater_hyst=100.0, k_cap=60.0, k_hw=60.0, k_rec=60.0, dm_max=0.0,
    heater_step_kw=0.5, heater_steps=6,
)  # fmt: skip


def test_u_cap_lookup() -> None:
    assert u_cap_at(ELEC, 3) == pytest.approx(15.0 * 0.67)
    assert u_cap_at(ELEC, 12) == pytest.approx(15.0)
    assert u_cap_at(ELEC, 23) == pytest.approx(15.0 * 0.67)
    assert u_cap_at(ELEC, 24) == u_cap_at(ELEC, 0)
    assert math.isinf(u_cap_at(replace(ELEC, u_cap_ref=math.inf), 3))


def test_elec_kw_shape_and_monotonicity() -> None:
    u = np.linspace(0.0, 15.0, 31)
    ts = np.array([30.0, 35.0, 45.0])[:, None]
    p = elec_kw(u[None, :], ts, 0.0, 15.0, ELEC)
    assert p.shape == (3, 31)
    assert np.allclose(p[:, 0], ELEC.p0)
    assert np.all(np.diff(p, axis=1) > 0)  # more heat, more power
    assert np.all(np.diff(p[:, 1:], axis=0) > 0)  # hotter supply, lower COP
    assert np.all(np.diff(p, n=2, axis=1) > 0)  # η: convex in load
    colder = elec_kw(u, 35.0, -10.0, 15.0, ELEC)
    warmer = elec_kw(u, 35.0, 5.0, 15.0, ELEC)
    assert np.all(colder[1:] > warmer[1:])  # γ_out
    linear = elec_kw(u, 35.0, 7.0, math.inf, ELEC)  # no η term without a capacity limit
    assert np.allclose(np.diff(linear, n=2), 0.0)
    assert elec_kw(np.array(10.0), 35.0, 7.0, 20.0, ELEC) == pytest.approx(
        0.03 + 0.067 * 10 * (1 + 0.3 * 0.5)
    )


def test_hp_kw_hot_water_share() -> None:
    u_heat = np.array([4.0, 8.0])
    assert np.allclose(hp_kw(u_heat, 35.0, 0.0, 0.0, 15.0, ELEC), elec_kw(u_heat, 35.0, 0.0, 15.0, ELEC))
    assert np.allclose(hp_kw(u_heat * 0.0, 35.0, 0.0, 1.0, 15.0, ELEC), ELEC.p_hw)
    mixed = hp_kw(u_heat * 0.75, 35.0, 0.0, 0.25, 15.0, ELEC)  # u_eff already carries (1 − hw)
    assert np.allclose(mixed, 0.75 * elec_kw(u_heat, 35.0, 0.0, 15.0, ELEC) + 0.25 * ELEC.p_hw)


def test_heat_kw_per_k() -> None:
    assert heat_kw_per_k(ELEC) == pytest.approx(0.201)


def test_dm_crossing_time() -> None:
    """Constant 2 K deficit drains 120 DM/h: −400 reaches −700 after 2.5 h."""
    dm, t = -400.0, 0.0
    while dm > DM.heater_start:
        dm = dm_step(dm, 2.0, 0.0, 0.25, DM)
        t += 0.25
    assert t == pytest.approx(2.5)
    assert dm == pytest.approx(-700.0)


def test_hw_drain_depends_on_offset() -> None:
    """A 25-min cycle at calculated supply 29-31 °C drops DM by 150-250 (observed 100-270 at -5..-9/min);
    each K of extra supply (a higher offset) costs 25 more DM per cycle."""
    cycle_h = 25 / 60
    drops = [-(dm_step(0.0, 0.0, 1.0, cycle_h, DM, ts) - 0.0) for ts in (29.0, 30.0, 31.0)]
    assert all(150.0 <= x <= 250.0 for x in drops)
    assert drops[2] - drops[0] == pytest.approx(2 * 25.0)
    assert hw_drain(30.0, 0.5, DM) == pytest.approx(240.0)


def test_dm_recovery_and_hot_water() -> None:
    assert dm_step(-100.0, 0.0, 0.0, 1.0, DM) == pytest.approx(-40.0)
    assert dm_step(-10.0, 0.0, 0.0, 1.0, DM) == 0.0  # clipped at dm_max
    # hot water drains (Ts − 22) per minute, no recovery: half an hour at Ts 32 costs 300
    assert dm_step(-100.0, 0.0, 1.0, 0.5, DM, 32.0) == pytest.approx(-400.0)
    assert dm_step(-100.0, 0.0, 0.5, 1.0, DM, 26.0) == pytest.approx(-100.0 - 120.0 + 30.0)
    assert dm_step(-100.0, 0.0, 1.0, 0.5, DM, 20.0) == pytest.approx(-100.0)  # Ts below the return: none
    assert dm_step(-100.0, 0.0, 1.0, 0.5, DM) == pytest.approx(-340.0)  # unknown Ts: 8 K above the return
    assert dm_step(-100.0, 1.0, 0.0, 1.0, DM) == pytest.approx(-160.0)  # deficit: no recovery
    arr = dm_step(np.array([-100.0, -10.0]), np.array([1.0, 0.0]), 0.0, 1.0, DM)
    assert np.allclose(arr, [-160.0, 0.0])


@pytest.mark.parametrize(
    ("dm", "was_on", "kw", "on"),
    [
        (-650.0, False, 0.0, False),
        (-700.0, False, 0.5, True),
        (-799.0, False, 0.5, True),
        (-800.0, False, 1.0, True),
        (-1050.0, False, 2.0, True),
        (-5000.0, False, 3.0, True),  # capped at heater_steps
        (-650.0, True, 0.5, True),  # hysteresis keeps it on, at one step
        (-600.0, True, 0.0, False),
    ],
)
def test_heater_steps(dm: float, was_on: bool, kw: float, on: bool) -> None:
    assert heater_kw(dm, was_on, DM) == (pytest.approx(kw), on)


def test_heater_kw_vectorised() -> None:
    kw, on = heater_kw(np.array([-650.0, -650.0, -900.0]), np.array([False, True, False]), DM)
    assert np.allclose(kw, [0.0, 0.5, 1.5])
    assert on.tolist() == [False, True, True]


def test_rho_mapping() -> None:
    dm = np.array([-300.0, -400.0, -450.0, -500.0, -600.0, -700.0, -900.0, math.nan])
    rho = heater_risk(dm, DM, 300.0)
    assert np.allclose(rho, [0.0, 0.0, 0.25, 0.5, 1.0, 1.0, 1.0, DM.rho_no_dm])
    assert np.allclose(heater_risk(dm, DM), rho)  # RHO_FAR default
    off = replace(DM, enabled=False, rho_no_dm=0.2)
    assert np.allclose(heater_risk(dm, off), 0.2)
    assert heater_risk(np.zeros((2, 3)), off).shape == (2, 3)

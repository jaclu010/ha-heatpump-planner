"""WP2: hot-water aware control - heating-only base, Ts-dependent DM drain, no increase into hot water.

Synthetic parameters only (no house data); the scenario mirrors a cold afternoon with three back-to-back
hot-water cycles before an expensive evening.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from custom_components.heatpump_planner.core.planner import build_problem, no_raise_blocks, plan
from custom_components.heatpump_planner.core.thermal import simulate
from custom_components.heatpump_planner.core.types import ControlTier, HouseParams

from .plan_inputs import CURVE, DM_ON, ELEC, TZ, comfort, inputs, model, prices, weather

ZONE = ZoneInfo(TZ)
# a house whose neutral offset at -5 °C sits near -3 on this curve (calculated supply ≈ 30 °C)
HOUSE5 = HouseParams(a=0.0075, b=0.0137, c=3e-4, d=0.05, w=0.0, e=0.0)
CURVE5 = replace(CURVE, beta0=22.0)
T_OUT = -5.0


def _local(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=ZONE).timestamp())


NOW = _local(2026, 11, 26, 13)
N = 36 * 4 + 8
# three back-to-back cycles 15:11-17:24 local
CYCLES = [(_local(2026, 11, 26, 15, 11), _local(2026, 11, 26, 15, 50)),
          (_local(2026, 11, 26, 16, 0), _local(2026, 11, 26, 16, 38)),
          (_local(2026, 11, 26, 16, 46), _local(2026, 11, 26, 17, 24))]  # fmt: skip


def _hour(ts: int) -> int:
    return datetime.fromtimestamp(ts, ZONE).hour


def _hourly_share() -> tuple[float, ...]:
    """The learned profile the planner sees: the cycles' share of each local hour, by slot."""
    share: dict[int, float] = {}
    for a, b in CYCLES:
        for m in range(a, b, 60):
            key = m - m % 3600
            share[key] = share.get(key, 0.0) + 1 / 60
    return tuple(share.get(NOW + i * 900 - (NOW + i * 900) % 3600, 0.0) for i in range(N))


def _prices() -> list[float]:
    out = []
    for i in range(N):
        h = _hour(NOW + i * 900)
        out.append(5.5 + 0.05 * (h - 16) if 16 <= h < 20 else 1.4 if 6 <= h < 16 else 0.9)
    return out


def scenario(heater_start: float = -1060.0, settings: dict | None = None, **kw):
    dm = replace(DM_ON, heater_start=heater_start, k_rec=80.0)
    fit = model(house=HOUSE5, curve=CURVE5, elec=ELEC, dm=dm)
    return inputs(
        now=NOW, t_out=T_OUT, fit=fit, ts_now=22.0 + 0.5 * 25.0 - 3 * 1.5, offset_now=-3.0, dm_now=-150.0,
        heater_kw_now=0.0, prices=prices(_prices(), NOW), weather=weather(NOW, T_OUT),
        comfort=comfort(NOW, N, target=20.0, lower=19.2, upper=20.8, floor=18.8), hw_share=_hourly_share(),
        settings={"authority": 1, **(settings or {})}, **kw,
    )  # fmt: skip


def _slot_offsets(r, n: int) -> np.ndarray:
    out = np.empty(n)
    for b in r.blocks:
        i0, i1 = (b.start - NOW) // 900, (b.end - NOW) // 900
        out[i0:i1] = b.offset
    return out


def _truth_dm(offsets: np.ndarray, dm0: float, until: int) -> dict[int, float]:
    """Minute replay of a NIBE-like DM integrator: (Ts_calc − 22)/min during a cycle, +80/h otherwise."""
    dm, out = dm0, {}
    for t in range(NOW, until, 60):
        ts = 22.0 + 0.5 * (20.0 - T_OUT) + 1.5 * offsets[(t - NOW) // 900]
        if any(a <= t < b for a, b in CYCLES):
            dm -= ts - 22.0
        else:
            dm = min(0.0, dm + 80.0 / 60.0)
        if (t + 60) % 900 == 0:
            out[t + 60] = dm
    return out


@pytest.fixture(scope="module")
def nov26():
    inp = scenario()
    return inp, plan(inp, ControlTier.MPC)


def test_base_does_not_rise_in_hot_water_hours(nov26) -> None:
    """v0.1 divided the neutral by (1 − hw): about +1 step at a 0.4-0.9 share. Now the base stays put."""
    _inp, r = nov26
    bases = {b.start: b.base_offset for b in r.blocks if b.start < _local(2026, 11, 26, 20)}
    assert len(set(bases.values())) == 1, bases


def test_no_increase_into_the_cycles(nov26) -> None:
    inp, r = nov26
    blocks = [b for b in r.blocks if b.start < _local(2026, 11, 26, 18)]
    for prev, b in itertools.pairwise(blocks):
        if b.end > CYCLES[0][0] - 900 and b.start < CYCLES[-1][1]:
            assert b.offset <= prev.offset, (b.start, prev.offset, b.offset)
    prob = build_problem(inp)
    starts = [int(prob.drv.start[prob.slots_of(k)[0]]) for k in range(prob.N)]
    held = {t for t, h in zip(starts, prob.no_raise, strict=True) if h}
    assert {t for t in starts if _local(2026, 11, 26, 15) <= t < _local(2026, 11, 26, 17, 30)} <= held
    assert _local(2026, 11, 26, 14) not in held  # before the cycles a raise (pre-heat) stays possible


def test_forecast_dm_tracks_the_replayed_truth(nov26) -> None:
    """The smooth per-slot expectation stays within 150 DM of a minute replay of the real cycles, and its
    low is the replayed low within 150 (v0.1 forecast a constant 60 DM/h drain)."""
    inp, r = nov26
    offs = _slot_offsets(r, N)
    tr = simulate(inp.t_in, offs, inp, np.asarray(inp.hw_share))
    until = _local(2026, 11, 26, 20)
    truth = _truth_dm(offs, inp.dm_now, until)
    diffs = [abs(tr.dm[(t - NOW) // 900 - 1] - v) for t, v in truth.items()]
    assert max(diffs) <= 150.0, max(diffs)
    low_pred = min(tr.dm[: (until - NOW) // 900])
    assert abs(low_pred - min(truth.values())) <= 150.0
    assert min(truth.values()) < -450.0  # the cycles really drain: ~200 DM each


def test_dm_near_heater_blocks_increase_too() -> None:
    """With the old learned heater_start (-711) the forecast DM comes within one cycle of it already."""
    inp = scenario(heater_start=-711.0)
    prob = build_problem(inp)
    assert prob.no_raise.sum() > scenario_noraise_count()


def scenario_noraise_count() -> int:
    return int(build_problem(scenario()).no_raise.sum())


def test_no_raise_blocks_rules() -> None:
    inp = scenario(hw_now=True)
    hw = np.zeros(8)
    bounds = [slice(0, 2), slice(2, 4), slice(4, 6), slice(6, 8)]
    assert list(no_raise_blocks(inp, hw, None, bounds)) == [True, False, False, False]  # hot water now
    hw[5] = 0.25
    dm = np.full(8, -300.0)
    dm[7] = -800.0  # within 270 of -1060
    assert list(no_raise_blocks(replace(inp, hw_now=False), hw, dm, bounds)) == [False, False, True, True]


def test_lowering_stays_possible_in_no_raise_blocks() -> None:
    prob = build_problem(scenario(settings={"offset_min": -6}))
    k = int(np.flatnonzero(prob.no_raise)[0])
    trial = prob.base.copy()
    trial[k:] -= 1
    assert prob.feasible(trial)
    up = prob.base.copy()
    up[k:] += 1
    assert not prob.feasible(up)


def test_comfort_over_a_day_with_cycles_stays_in_band() -> None:
    """Holding the base through a day with 5 cycles keeps the planner's own simulation in the band: the
    heat missed during a cycle is repaid within the capacity left (heating-only neutral is consistent)."""
    inp = scenario()
    prob = build_problem(inp)
    day = 96
    hw = np.zeros(prob.n)
    for start_h in (7.0, 12.5, 15.2, 16.0, 19.5):
        i = int((_local(2026, 11, 27, 0) + start_h * 3600 - NOW) // 900)
        hw[i : i + 2] = 0.85
    tr = simulate(20.0, prob.base[prob.slot_block].astype(float), replace(inp, hw_share=tuple(hw)), hw)
    T = tr.T[: day * 2]
    assert T.min() >= 19.2 and T.max() <= 20.8
    assert math.isclose(float(T[-1]), 20.0, abs_tol=0.3)

"""v0.4.2: the electric heater as a priced resource.

The v0.4.1 DP priced a capacity shortfall with a heater share ρ taken from one reference plan and nothing
else, so it never saw that a higher offset on a saturated compressor only drains degree minutes into a later
heater run. Here:

* `refit`: ρ and a degree-minute shadow price λ from the exact simulation of a candidate plan. ρ is the
  heater share that plan really gets (with the v0.4.1 risk ramp as a floor); λ (currency per K·h of shortfall
  the heater does not cover) is the heater-weighted price of the heater runs that the shortfall feeds later
  (the DM deficit persists until DM is back at its maximum), so a shortfall ahead of a dear heater run costs
  what that run costs. The planner re-solves with them (a short fixed point) and keeps whichever candidate
  the exact simulation prices lowest, heater energy and tariff peak included.
* `saturated`: per slot, the compressor is at its capacity (any shortfall in the simulation).
* `plan_caps`: the heater's max power per slot under the power-peak threshold (the v0.4.2 output).

A degree-minute state in the DP (a 2-D grid) would be exact but costs the DP's time × the DM bins; the fixed
point costs one or two more DP solves, and only when the heater is in play (DM within reach of the heater
start), so mild weather plans exactly as before.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING

import numpy as np

from .defaults import RHO_FAR
from .heatpump import heat_kw_per_k, heater_risk
from .types import HOUR_S, HeaterInputs, PlanInputs

if TYPE_CHECKING:
    from .baseline import SimCost
    from .optimizer import DpProblem

HEATER_PASSES = 2  # extra DP solves of the fixed point (each only while the deadline allows)
SATURATION_K = 0.05  # K of mean shortfall in a slot that counts as a saturated compressor
HEATER_ON_KW = 0.05


def priced(inp: PlanInputs) -> bool:
    """The heater can be priced: degree minutes are tracked (else v0.4.1's avoidance stays the fallback)."""
    return inp.model.dm.enabled and inp.dm_now is not None


def in_play(prob: DpProblem, sim: SimCost) -> bool:
    """The heater matters for this plan: it runs, or DM comes within the risk ramp of its start."""
    if not priced(prob.inp):
        return False
    tr = sim.trace
    if float(np.max(tr.heater_kw)) > HEATER_ON_KW:
        return True
    return tr.dm is not None and float(np.min(tr.dm)) < prob.inp.model.dm.heater_start + RHO_FAR


def saturated(prob: DpProblem, sim: SimCost) -> np.ndarray:
    """(n,) bool: the compressor is at its capacity in the slot (a shortfall in the simulation)."""
    return np.asarray(sim.trace.deficit) > SATURATION_K


def dm_shadow(prob: DpProblem, sim: SimCost) -> np.ndarray:
    """λ per slot (currency per K·h of shortfall not covered by the heater).

    A shortfall drains DM, and the deficit stays until DM is back at its maximum, so it feeds every heater
    run before that: λ_j = Ke × (heater-energy-weighted price of the heater after slot j, up to that
    recovery). No heater run ahead: λ = 0 (the shortfall only costs comfort, which the DP sees itself)."""
    tr = sim.trace
    n = prob.n
    lam = np.zeros(n)
    if tr.dm is None:
        return lam
    ke = heat_kw_per_k(prob.inp.model.elec)
    dmp = prob.inp.model.dm
    e = np.asarray(tr.heater_kw) * prob.drv.h
    pe = e * prob.price
    recovered = np.asarray(tr.dm) >= dmp.dm_max - 1.0
    acc_e = acc_pe = 0.0
    for j in range(n - 1, -1, -1):
        lam[j] = ke * acc_pe / acc_e if acc_e > 1e-6 else 0.0
        if recovered[j]:
            acc_e = acc_pe = 0.0
        acc_e += e[j]
        acc_pe += pe[j]
    return lam


def refit(prob: DpProblem, sim: SimCost) -> DpProblem:
    """The problem with ρ and λ taken from the exact simulation of a candidate plan."""
    tr = sim.trace
    dm_start = np.concatenate([[prob.inp.dm_now], np.asarray(tr.dm)[:-1]]) if tr.dm is not None else None
    risk = heater_risk(dm_start, prob.inp.model.dm) if dm_start is not None else prob.rho
    rho = np.clip(np.maximum(np.asarray(tr.rho), np.asarray(risk, dtype=float)), 0.0, 1.0)
    return replace(prob, rho=rho, dm_lambda=dm_shadow(prob, sim))


# --- the heater max-power output -----------------------------------------------------------------------------


def cap_grid(h: HeaterInputs) -> np.ndarray:
    step = h.step_kw if h.step_kw > 0 else 0.5
    lo = max(0.0, h.min_kw)
    return np.round(np.arange(lo, h.nominal_kw + step / 2, step) / step) * step


def snap_cap(value: float, h: HeaterInputs) -> float:
    """Highest grid cap at or below `value` (min_kw..nominal_kw)."""
    grid = cap_grid(h)
    ok = grid[grid <= value + 1e-6]
    return float(ok.max()) if len(ok) else float(grid.min())


def threshold_caps(prob: DpProblem, p_other: np.ndarray, base_kw: np.ndarray, threshold: float) -> np.ndarray:
    """(n,) cap per slot: what keeps each tariff interval's mean power (base + pump without heater + heater at
    the cap) at or below `threshold`; one cap for the whole interval."""
    h = prob.inp.heater
    assert h is not None
    d = prob.drv
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    ids = d.start // interval_s
    out = np.full(prob.n, h.nominal_kw)
    for iv in np.unique(ids):
        sel = ids == iv
        hs = d.h[sel]
        room = threshold - float(((base_kw[sel] + p_other[sel]) * hs).sum() / hs.sum())
        out[sel] = snap_cap(room, h) if room < h.nominal_kw else h.nominal_kw
    return out


def plan_caps(prob: DpProblem, sim: SimCost, simulate) -> tuple[np.ndarray, SimCost, dict[str, float | None]]:
    """The heater's max power per slot for the offset plan `sim`, and the plan re-simulated with it.

    The candidate under the threshold is compared with the heater at its nominal power (and with each
    interval released on its own where the threshold clips the heater): the higher cap is kept only where
    the exact simulation prices it lower, its tariff charge on a new peak included. `simulate(caps)` returns
    the SimCost of the same offsets with those caps."""
    h = prob.inp.heater
    assert h is not None
    tr = sim.trace
    base = prob.tariff.base_kw if prob.tariff is not None else np.zeros(prob.n)
    p_other = np.asarray(tr.p_el) - np.asarray(tr.heater_kw)
    capped = threshold_caps(prob, p_other, base, h.threshold_kw)
    nominal = np.full(prob.n, h.nominal_kw)
    best_caps, best = capped, simulate(capped)
    info: dict[str, float | None] = {}
    if np.allclose(capped, nominal):
        info["peak"] = _peak(prob, best, base)
        info["peak_uncapped"] = info["peak"]
        return best_caps, best, info
    free = simulate(nominal)
    if free.total < best.total:
        best_caps, best = nominal, free
    # release single intervals where the cap clips a planned heater run
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    ids = prob.drv.start // interval_s
    clipped = [
        iv
        for iv in np.unique(ids)
        if (capped[ids == iv] < nominal[ids == iv]).any()
        and float(np.max(np.asarray(free.trace.heater_kw)[ids == iv])) > float(capped[ids == iv][0]) + 1e-6
    ]
    for iv in clipped[:6]:
        trial = best_caps.copy()
        trial[ids == iv] = h.nominal_kw
        if np.array_equal(trial, best_caps):
            continue
        cand = simulate(trial)
        if cand.total < best.total - 1e-9:
            best_caps, best = trial, cand
    info["peak"] = _peak(prob, best, base)
    info["peak_uncapped"] = _peak(prob, free, base)
    return best_caps, best, info


def _peak(prob: DpProblem, sim: SimCost, base: np.ndarray) -> float | None:
    """Highest forecast interval-mean power (base + pump incl. heater) over the next 24 h."""
    d = prob.drv
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    day = d.start < prob.inp.now + 86400
    ids = (d.start // interval_s)[day]
    if not len(ids):
        return None
    p = (np.asarray(base)[day] + np.asarray(sim.trace.p_el)[day]) * d.h[day]
    hs = d.h[day]
    out = -math.inf
    for iv in np.unique(ids):
        sel = ids == iv
        out = max(out, float(p[sel].sum() / hs[sel].sum()))
    return out

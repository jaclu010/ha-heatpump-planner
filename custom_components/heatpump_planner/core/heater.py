"""v0.4.2: the electric heater as a priced resource.

The v0.4.1 DP priced a capacity shortfall with a heater share ρ taken from one reference plan and nothing
else, so it never saw that a higher offset on a saturated compressor only drains degree minutes into a later
heater run. Here:

* `refit`: ρ and a degree-minute shadow price λ from the exact simulation of a candidate plan. ρ is the
  heater share that plan really gets; λ (currency per K·h of shortfall
  the heater does not cover) is the heater-weighted price of the heater runs that the shortfall feeds later
  (the DM deficit persists until DM is back at its maximum), so a shortfall ahead of a dear heater run costs
  what that run costs. The planner re-solves with them (a short fixed point) and keeps whichever candidate
  the exact simulation prices lowest, heater energy and tariff peak included.
* `saturated`: per slot, the compressor is at its capacity (any shortfall in the simulation).
* `plan_caps`: the heater's max power per slot under the power-peak threshold (the v0.4.2 output).
* v0.4.3 policy (`rule_kinds`, `rule_caps`): in the day tariff group the heat pump in total may draw
  max(F_min, day peak − house); the heater's cap is that allowance minus the forecast compressor and hot-water
  draw of the interval. Optionally no cap at all in the night group. Both are fixed by the rule: the plan's
  price comparison never releases them.
* v0.4.6 fixed daytime cap (`day_fixed_kw`, RULE_FIXED): in the day group the heater's cap is a fixed value
  (snapped to the step grid; the "Effekttak" ceiling on top), whatever the forecast load or the degree minutes.
  It replaces the day allowance; the night group is as above. Only the guard's minimum-temperature release lifts
  it.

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
from .heatpump import heat_kw_per_k
from .thermal import headroom_now, live_headroom
from .types import HOUR_S, SLOT_S, HeaterInputs, PlanInputs

if TYPE_CHECKING:
    from .baseline import SimCost
    from .optimizer import DpProblem

HEATER_PASSES = 2  # extra DP solves of the fixed point (each only while the deadline allows)
# a fixed-point candidate replaces the plan only when the exact simulation prices it this much lower (× p_ref):
# below that the two are equal within the model's noise, and switching between them from one replan to the
# next would only cost offset writes
FIXED_POINT_MIN_GAIN = 0.5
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
    """(n,) bool: the compressor is at its capacity in the slot (a shortfall in the simulation).

    v0.4.5: never while the live evidence says otherwise: with the compressor clearly below its current max
    frequency (thermal.headroom_now) the slots the live floor holds (weight ≥ 0.5) are not saturated."""
    out = np.asarray(sim.trace.deficit) > SATURATION_K
    head = live_headroom(prob.inp, prob.drv.start)
    if head is not None:
        out = out & ~(head[0] >= 0.5)
    elif headroom_now(prob.inp) is not None:  # headroom without a usable supply: the next hour at least
        out = out & ~(prob.drv.start < prob.inp.now + HOUR_S)
    return out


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
    # the heater share the exact simulation gives the plan (not v0.4.1's risk ramp, which credits heater heat
    # ahead of the heater start: with λ pricing the shortfall that feeds the heater, the ramp's margin would
    # count it twice and make the DP raise into heat that never comes)
    rho = np.clip(np.asarray(sim.trace.rho, dtype=float), 0.0, 1.0)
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


# --- v0.4.3: the heater-cap policy -------------------------------------------------------------------------

DAY_GROUP, NIGHT_GROUP = "day", "night"
RULE_NONE, RULE_DAY, RULE_NIGHT, RULE_FIXED = 0, 1, 2, 3


def day_allowance(f_min: float, day_peak: float | None, house_kw: float) -> float:
    """The heat pump's total allowance (kW) in the day group: max(F_min, day peak − house). Without a day peak
    (no data yet) the floor alone."""
    if day_peak is None or not math.isfinite(day_peak):
        return float(f_min)
    return max(float(f_min), float(day_peak) - float(house_kw))


def rule_active(h: HeaterInputs | None) -> bool:
    """One of the v0.4.3 / v0.4.6 options is set (else everything is v0.4.2)."""
    return h is not None and (
        h.allowance_min_kw is not None or h.night_uncapped or h.day_fixed_kw is not None
    )


def fixed_cap(h: HeaterInputs) -> float | None:
    """v0.4.6: the fixed daytime cap on the step grid (min_kw..nominal_kw; nominal when set at or above it), None
    when the option is off."""
    if h.day_fixed_kw is None or not math.isfinite(h.day_fixed_kw):
        return None
    v = max(0.0, float(h.day_fixed_kw))
    return float(h.nominal_kw) if v >= h.nominal_kw - 1e-6 else snap_cap(v, h)


def rule_kinds(prob: DpProblem) -> np.ndarray:
    """(n,) per slot: RULE_FIXED (the fixed daytime cap), RULE_DAY (the day allowance), RULE_NIGHT (night,
    uncapped) or RULE_NONE (v0.4.2). The fixed cap replaces the allowance in the day group."""
    h = prob.inp.heater
    out = np.zeros(prob.n, dtype=int)
    if not rule_active(h):
        return out
    assert h is not None
    for i, g in enumerate(h.groups[: prob.n]):
        if g == DAY_GROUP and h.day_fixed_kw is not None:
            out[i] = RULE_FIXED
        elif g == DAY_GROUP and h.allowance_min_kw is not None:
            out[i] = RULE_DAY
        elif g == NIGHT_GROUP and h.night_uncapped:
            out[i] = RULE_NIGHT
    return out


def house_slots(prob: DpProblem) -> np.ndarray:
    """(n,) property minus pump per slot: the heater inputs' values, else the tariff's base load, else 0."""
    h = prob.inp.heater
    out = prob.tariff.base_kw.astype(float).copy() if prob.tariff is not None else np.zeros(prob.n)
    if h is not None and h.house_kw:
        k = min(prob.n, len(h.house_kw))
        v = np.asarray(h.house_kw[:k], dtype=float)
        out[:k] = np.where(np.isfinite(v), v, out[:k])
    return out


def _intervals(prob: DpProblem) -> np.ndarray:
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    return prob.drv.start // interval_s


def allowances(prob: DpProblem) -> np.ndarray:
    """(n,) the heat pump's total allowance per slot (one value per tariff interval: the interval's mean house
    load); inf outside the day rule."""
    h = prob.inp.heater
    kinds = rule_kinds(prob)
    out = np.full(prob.n, math.inf)
    if h is None or h.allowance_min_kw is None or not (kinds == RULE_DAY).any():
        return out
    house, d, ids = house_slots(prob), prob.drv, _intervals(prob)
    peaks = np.full(prob.n, math.nan)
    k = min(prob.n, len(h.group_peaks))
    if k:
        peaks[:k] = np.asarray(h.group_peaks[:k], dtype=float)
    for iv in np.unique(ids[kinds == RULE_DAY]):
        sel = (ids == iv) & (kinds == RULE_DAY)
        hs = d.h[sel]
        mean_house = float((house[sel] * hs).sum() / hs.sum())
        out[sel] = day_allowance(h.allowance_min_kw, float(peaks[sel][0]), mean_house)
    return out


def rule_caps(prob: DpProblem, p_other: np.ndarray) -> np.ndarray:
    """(n,) the heater cap the rule fixes per slot (NaN where it does not apply): in the day group the allowance
    minus the interval's mean compressor + hot-water draw, snapped down to the step grid (with the "Effekttak"
    ceiling on top when set); in the night group with the night cap off, the nominal power. v0.4.6: with the fixed
    daytime cap, that value in the day group (the ceiling on top)."""
    h = prob.inp.heater
    assert h is not None
    kinds = rule_kinds(prob)
    out = np.full(prob.n, math.nan)
    out[kinds == RULE_NIGHT] = h.nominal_kw
    if (kinds == RULE_FIXED).any():
        out = _fixed_caps(prob, kinds, p_other, out)
    if not (kinds == RULE_DAY).any():
        return out
    allow, house, d, ids = allowances(prob), house_slots(prob), prob.drv, _intervals(prob)
    p_other = np.asarray(p_other, dtype=float)
    for iv in np.unique(ids[kinds == RULE_DAY]):
        sel = (ids == iv) & (kinds == RULE_DAY)
        hs = d.h[sel]
        pump = float((p_other[sel] * hs).sum() / hs.sum())
        room = float(allow[sel][0]) - pump
        if h.ceiling_kw is not None and math.isfinite(h.ceiling_kw):
            room = min(room, float(h.ceiling_kw) - pump - float((house[sel] * hs).sum() / hs.sum()))
        out[sel] = snap_cap(room, h) if room < h.nominal_kw else h.nominal_kw
    return out


def _fixed_caps(prob: DpProblem, kinds: np.ndarray, p_other: np.ndarray, out: np.ndarray) -> np.ndarray:
    """v0.4.6: `out` with the fixed daytime cap in the RULE_FIXED slots; with the "Effekttak" ceiling set, the
    lower of the cap and what keeps the interval's mean at the ceiling (snapped down)."""
    h = prob.inp.heater
    assert h is not None
    cap = fixed_cap(h)
    assert cap is not None
    out = out.copy()
    out[kinds == RULE_FIXED] = cap
    if h.ceiling_kw is None or not math.isfinite(h.ceiling_kw):
        return out
    house, d, ids = house_slots(prob), prob.drv, _intervals(prob)
    p_other = np.asarray(p_other, dtype=float)
    for iv in np.unique(ids[kinds == RULE_FIXED]):
        sel = (ids == iv) & (kinds == RULE_FIXED)
        hs = d.h[sel]
        room = float(h.ceiling_kw) - float(((p_other[sel] + house[sel]) * hs).sum() / hs.sum())
        if room < cap:
            out[sel] = snap_cap(room, h)
    return out


def cap_profile(prob: DpProblem, p_other: np.ndarray, base_kw: np.ndarray) -> np.ndarray:
    """(n,) the heater cap per slot: the rule's caps where it applies, else v0.4.2's threshold caps."""
    caps = threshold_caps(prob, p_other, base_kw)
    if not rule_active(prob.inp.heater):
        return caps
    rc = rule_caps(prob, p_other)
    return np.where(np.isnan(rc), caps, rc)


def slot_thresholds(prob: DpProblem) -> np.ndarray:
    """(n,) the power threshold per slot: `thresholds` where given, else `threshold_kw`. v0.4.3: none in the
    night group with the night cap off; in the day rule only the "Effekttak" ceiling (the rule replaces the
    month's peak there)."""
    h = prob.inp.heater
    assert h is not None
    out = np.full(prob.n, float(h.threshold_kw))
    k = min(prob.n, len(h.thresholds))
    if k:
        out[:k] = np.asarray(h.thresholds[:k], dtype=float)
    kinds = rule_kinds(prob)
    out[kinds == RULE_NIGHT] = math.inf
    ceiling = h.ceiling_kw if h.ceiling_kw is not None and math.isfinite(h.ceiling_kw) else math.inf
    out[(kinds == RULE_DAY) | (kinds == RULE_FIXED)] = ceiling
    return np.where(np.isfinite(out), out, math.inf)


def threshold_caps(prob: DpProblem, p_other: np.ndarray, base_kw: np.ndarray, threshold: float | None = None
                   ) -> np.ndarray:  # fmt: skip
    """(n,) cap per slot: what keeps each tariff interval's mean power (base + pump without heater + heater at
    the cap) at or below its threshold (`threshold`, else the per-slot thresholds); one cap per interval."""
    h = prob.inp.heater
    assert h is not None
    thr = np.full(prob.n, threshold) if threshold is not None else slot_thresholds(prob)
    d = prob.drv
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    ids = d.start // interval_s
    out = np.full(prob.n, h.nominal_kw)
    for iv in np.unique(ids):
        sel = ids == iv
        hs = d.h[sel]
        room = float(thr[sel][0]) - float(((base_kw[sel] + p_other[sel]) * hs).sum() / hs.sum())
        out[sel] = snap_cap(room, h) if room < h.nominal_kw else h.nominal_kw
    return out


def rooms(prob: DpProblem, p_other: np.ndarray, base_kw: np.ndarray) -> np.ndarray:
    """v0.4.4: (n,) the heater power (kW, not snapped) that keeps each slot's tariff interval at its threshold
    with the heat pump's other draw `p_other`: the unsnapped `rule_caps` in the day rule, the unsnapped
    `threshold_caps` elsewhere; inf without a threshold (night group uncapped, no peak data). v0.4.6: under the
    fixed daytime cap the room under the "Effekttak" ceiling only (inf without one): the fixed value itself is not
    a threshold, the guard holds it on its own."""
    h = prob.inp.heater
    assert h is not None
    kinds, thr, d, ids = rule_kinds(prob), slot_thresholds(prob), prob.drv, _intervals(prob)
    allow, house = allowances(prob), house_slots(prob)
    p_other = np.asarray(p_other, dtype=float)
    out = np.full(prob.n, math.inf)
    for iv in np.unique(ids):
        sel = ids == iv
        hs = d.h[sel]
        pump = float((p_other[sel] * hs).sum() / hs.sum())
        kind = int(kinds[sel][0])
        if kind == RULE_NIGHT:
            continue
        if kind == RULE_FIXED:
            if h.ceiling_kw is not None and math.isfinite(h.ceiling_kw):
                out[sel] = float(h.ceiling_kw) - pump - float((house[sel] * hs).sum() / hs.sum())
            continue
        if kind == RULE_DAY:
            room = float(allow[sel][0]) - pump
            if h.ceiling_kw is not None and math.isfinite(h.ceiling_kw):
                room = min(room, float(h.ceiling_kw) - pump - float((house[sel] * hs).sum() / hs.sum()))
        else:
            room = float(thr[sel][0]) - float(
                ((np.asarray(base_kw)[sel] + p_other[sel]) * hs).sum() / hs.sum()
            )
        out[sel] = room
    return out


BIND_HORIZON_H = 2.0  # slots reported for the guard's binding check (it looks at the first hour)


def bind_slots(prob: DpProblem, free: SimCost) -> tuple[tuple[int, int, float, float], ...]:
    """v0.4.4: (start, end, room kW, need kW) per slot of the next BIND_HORIZON_H, from the plan simulated with
    the heater at its nominal power (`free`): the room under each slot's threshold and the heater's draw."""
    base = prob.tariff.base_kw if prob.tariff is not None else np.zeros(prob.n)
    heater_kw = np.asarray(free.trace.heater_kw, dtype=float)
    room = rooms(prob, np.asarray(free.trace.p_el) - heater_kw, base)
    out = []
    for j in range(prob.n):
        start = int(prob.drv.start[j])
        if start >= prob.inp.now + BIND_HORIZON_H * HOUR_S:
            break
        end = start + SLOT_S
        out.append(
            (max(start, int(prob.inp.now)), end, round(float(room[j]), 3), round(float(heater_kw[j]), 3))
        )
    return tuple(out)


def plan_caps(prob: DpProblem, sim: SimCost, simulate) -> tuple[np.ndarray, SimCost, dict]:
    """The heater's max power per slot for the offset plan `sim`, and the plan re-simulated with it.

    Only intervals where the heater at its nominal power would push the interval mean over the threshold
    are capped; elsewhere the value in force is kept when the planned heater fits under it (no write for
    nothing: the setting is EEPROM-backed), else nominal. The capped candidate is compared with the heater
    at its nominal power and with each capped interval released on its own: a higher cap is kept only where
    the exact simulation prices it lower, its peak charge included (a hand-set threshold below this month's
    peak is charged at the tariff rate from the threshold up; without a tariff it is a hard limit).
    `simulate(caps)` returns the SimCost of the same offsets with those caps."""
    h = prob.inp.heater
    assert h is not None
    base = prob.tariff.base_kw if prob.tariff is not None else np.zeros(prob.n)
    nominal = np.full(prob.n, h.nominal_kw)
    free = simulate(nominal)
    p_other = np.asarray(free.trace.p_el) - np.asarray(free.trace.heater_kw)
    capped = cap_profile(prob, p_other, base)
    thr = slot_thresholds(prob)
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    ids = prob.drv.start // interval_s
    d = prob.drv
    keep = h.current_kw if h.current_kw is not None and math.isfinite(h.current_kw) else h.nominal_kw
    step = h.step_kw if h.step_kw > 0 else 0.5
    kinds = rule_kinds(prob)
    fixed = kinds != RULE_NONE  # v0.4.3: the rule's caps are never released by the price comparison
    binding = []
    for iv in np.unique(ids):
        sel = ids == iv
        hs = d.h[sel]
        if fixed[sel][0]:
            need = float(np.max(np.asarray(free.trace.heater_kw)[sel]))
            rule = float(capped[sel][0])
            if kinds[sel][0] == RULE_DAY and need + step - 1e-6 <= keep <= rule + 1e-6:
                capped[sel] = keep  # within the rule and the heater fits under it: no write for nothing
            continue
        load = float(((base[sel] + np.asarray(free.trace.p_el)[sel]) * hs).sum() / hs.sum())
        if load > float(thr[sel][0]) + 1e-6 and float(np.max(np.asarray(free.trace.heater_kw)[sel])) > 0:
            binding.append(iv)
            continue
        need = float(np.max(np.asarray(free.trace.heater_kw)[sel]))
        limited = math.isfinite(float(thr[sel][0]))  # no threshold at all: back to nominal
        capped[sel] = keep if limited and keep >= need + step - 1e-6 else h.nominal_kw
    best_caps, best = capped, (free if np.allclose(capped, nominal) else simulate(capped))
    info: dict = {"peak_uncapped": _peak(prob, free, base), "bind": bind_slots(prob, free)}

    def score(s: SimCost) -> float:
        return s.total + _over_threshold(prob, s, base)

    best_score = score(best)
    if binding:
        released = np.where(fixed, capped, nominal)
        rel = free if not fixed.any() else simulate(released)
        if score(rel) < best_score:
            best_caps, best, best_score = released, rel, score(rel)
    for iv in binding[:6]:
        trial = best_caps.copy()
        trial[ids == iv] = h.nominal_kw
        if np.array_equal(trial, best_caps):
            continue
        cand = simulate(trial)
        if score(cand) < best_score - 1e-9:
            best_caps, best, best_score = trial, cand, score(cand)
    info["peak"] = _peak(prob, best, base)
    return best_caps, best, info


OVER_THRESHOLD_NO_TARIFF = 1e6  # without a power tariff a threshold set by hand is a hard limit


def _over_threshold(prob: DpProblem, sim: SimCost, base: np.ndarray) -> float:
    """The charge for a peak above the threshold that the plan's own tariff charge does not price: the part
    between the threshold and this month's free level, at the tariff rate (a threshold at or above the free
    level adds nothing: the tariff prices it). Without a tariff a threshold is a hard limit."""
    thr = slot_thresholds(prob)
    d = prob.drv
    interval_s = prob.inp.tariff.interval_s if prob.inp.tariff is not None else HOUR_S
    ids = d.start // interval_s
    p = (np.asarray(base) + np.asarray(sim.trace.p_el)) * d.h
    t = prob.tariff
    worst = 0.0
    for iv in np.unique(ids):
        sel = ids == iv
        load = float(p[sel].sum() / d.h[sel].sum())
        lim = float(thr[sel][0])
        if not math.isfinite(lim) or load <= lim:
            continue
        if t is None or int(t.group[np.flatnonzero(sel)[0]]) < 0:
            worst = max(worst, OVER_THRESHOLD_NO_TARIFF * prob.p_ref * (load - lim))
            continue
        g = int(t.group[np.flatnonzero(sel)[0]])
        free = float(t.free[g] / t.weight[g]) if t.weight[g] > 0 else lim
        over = max(0.0, min(load, max(free, lim)) - lim)
        worst = max(worst, float(t.rate[g] * t.weight[g] * over / t.top_n[g]))
    return worst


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

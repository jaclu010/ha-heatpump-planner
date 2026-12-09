"""Exact-simulation polish, DM repair and the pessimistic robustness bump."""

from __future__ import annotations

import time

import numpy as np

from .baseline import simulate_batch, simulate_policy
from .optimizer import DpProblem, DpSolution
from .thermal import simulate
from .types import HOUR_S

POLISH_BLOCKS = 12
POLISH_MIN_GAIN = 0.01  # × p_ref
DM_REPAIR_ROUNDS = 20
ROBUST_H = 6.0
ROBUST_ROUNDS = 2


def _with(prob: DpProblem, sol: DpSolution, offsets: np.ndarray) -> DpSolution:
    return DpSolution(offsets=offsets, caps=sol.caps, sim=simulate_policy(prob, offsets, sol.caps))


def polish(prob: DpProblem, sol: DpSolution, max_passes: int, deadline: float) -> DpSolution:
    """Try ±1 on blocks 0..11 under the exact simulation; keep changes that cut the cost by > 0.01·p_ref.

    Each pass simulates every single change in one batch, then also tries the improving changes on
    non-adjacent blocks together, and keeps the better of the best single change and that combination.
    """
    for _ in range(max_passes):
        if time.monotonic() > deadline:
            break
        cands, moves = [], []
        for k in range(min(POLISH_BLOCKS, prob.N)):
            for step in (-1, 1):
                trial = sol.offsets.copy()
                trial[k] += step
                if prob.feasible(trial):
                    cands.append(trial)
                    moves.append((k, step))
        if not cands:
            break
        sims = simulate_batch(prob, np.array(cands), sol.caps)
        gains = [(sol.cost - s.total, i) for i, s in enumerate(sims)]
        good = sorted((g for g in gains if g[0] > POLISH_MIN_GAIN * prob.p_ref), reverse=True)
        if not good:
            break
        best = DpSolution(offsets=cands[good[0][1]], caps=sol.caps, sim=sims[good[0][1]])
        combo, used = sol.offsets.copy(), set()
        for _, i in good:
            k, step = moves[i]
            if used & {k - 1, k, k + 1}:
                continue
            trial = combo.copy()
            trial[k] += step
            if prob.feasible(trial):
                combo, used = trial, used | {k}
        if len(used) > 1:
            merged = _with(prob, sol, combo)
            if merged.cost < best.cost:
                best = merged
        sol = best
    return sol


def dm_repair(prob: DpProblem, sol: DpSolution, margin: float, deadline: float, priced: bool = False
              ) -> tuple[DpSolution, bool, tuple[str, ...]]:  # fmt: skip
    """Lower the latest above-base block before a simulated DM dip below heater_start + margin, repeatedly.

    Each round simulates, in one batch, the cumulative single-step lowerings (latest block first) that the
    one-at-a-time loop would try, and keeps the shortest one that clears the first dip. At most
    DM_REPAIR_ROUNDS steps in total. Returns (solution, block 0 changed, warnings); `heater_expected`
    when the dip remains and nothing more can be lowered.

    v0.4.2 `priced`: the heater is a priced resource, so the lowerings are only candidates: the plan keeps
    whichever of the original and every lowering the exact simulation prices lowest (heater energy at its
    slot price and its tariff peak against the comfort lost by coasting). Without DM pricing (`priced`
    False) the v0.4.1 avoidance applies unchanged.
    """
    dm_p = prob.inp.model.dm
    if not dm_p.enabled or prob.inp.dm_now is None:
        return sol, False, ()
    threshold = dm_p.heater_start + margin
    start, budget = sol.offsets.copy(), DM_REPAIR_ROUNDS
    orig = sol
    tried: list[DpSolution] = []
    warn: tuple[str, ...] = ()
    while budget > 0 and time.monotonic() <= deadline:
        dm = sol.sim.trace.dm
        low = np.flatnonzero(dm < threshold) if dm is not None else []
        if not len(low):
            break
        j = int(low[0])
        steps = _lowerings(prob, sol.offsets, int(prob.slot_block[j]), budget)
        if not steps:
            warn = ("heater_expected",)
            break
        sims = simulate_batch(prob, np.array(steps), sol.caps)
        tried += [DpSolution(offsets=st, caps=sol.caps, sim=sm) for st, sm in zip(steps, sims, strict=True)]
        fixed = next((i for i, c in enumerate(sims) if c.trace.dm[: j + 1].min() >= threshold), None)
        i = len(steps) - 1 if fixed is None else fixed
        sol, budget = DpSolution(offsets=steps[i], caps=sol.caps, sim=sims[i]), budget - (i + 1)
        if fixed is None:
            warn = ("heater_expected",)
            break
    if priced:
        sol = min([orig, *tried], key=lambda c: c.cost)
        dm = sol.sim.trace.dm
        warn = ("heater_expected",) if dm is not None and float(dm.min()) < dm_p.heater_start else ()
    return sol, bool(sol.offsets[0] != start[0]), warn


def _lowerings(prob: DpProblem, offsets: np.ndarray, last_block: int, budget: int) -> list[np.ndarray]:
    """Cumulative plans, each lowering one more step: the latest above-base feasible block up to `last_block`.

    A lowering never creates an increase into a following no-raise block: those blocks are lowered with it
    (a cascade). Lowering is the safe direction, so the rate limits are checked but not the no-raise rule
    itself on transitions the plan already had.
    """
    out, cur = [], offsets.copy()
    hold = prob.no_raise if prob.no_raise is not None else np.zeros(prob.N, dtype=bool)
    while len(out) < budget:
        for k in range(last_block, -1, -1):
            if cur[k] > prob.base[k]:
                trial = cur.copy()
                trial[k] -= 1
                j = k + 1
                while j < prob.N and hold[j] and trial[j] > trial[j - 1]:
                    trial[j] -= 1
                    j += 1
                if prob.feasible(trial, hold=False):
                    cur = trial
                    out.append(cur)
                    break
        else:
            break
    return out


def _pessimistic(prob: DpProblem, plans: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per plan (m, N): the pessimistic first 6 h's worst floor breach (K, 0 = none) and heater kWh."""
    inp = prob.inp
    n6 = int(np.searchsorted(prob.drv.start, inp.now + ROBUST_H * HOUR_S, side="left"))
    n6 = max(1, min(n6, prob.n))
    plans = np.atleast_2d(plans)
    per_slot = plans[:, prob.slot_block[:n6]].astype(float)
    sp = None if prob.lower_sp is None else prob.lower_sp[:n6]
    cap = None if prob.heater_cap is None else prob.heater_cap[:n6]
    tr = simulate(np.full(len(plans), inp.t_in - inp.t_in_sigma), per_slot, inp, prob.hw[:n6], pessimistic=True,
                  lower_sp=sp, heater_cap=cap)  # fmt: skip
    breach = np.maximum(prob.floor[:n6] - np.atleast_2d(tr.T), 0.0).max(axis=1)
    heater = (np.atleast_2d(tr.heater_kw) * prob.drv.h[:n6]).sum(axis=1)
    return breach, heater


def _pessimistic_breach(prob: DpProblem, offsets: np.ndarray) -> bool:
    return bool(_pessimistic(prob, offsets)[0][0] > 0)


ROBUST_BLOCKS = 4  # v0.4.2: blocks the bump may raise (within the pessimistic 6 h)


def robustness_bump(prob: DpProblem, sol: DpSolution, priced: bool = False) -> tuple[DpSolution, bool]:
    """If the pessimistic first 6 h fall below the floor, raise blocks 0–1 by one step (re-checked once).

    v0.4.2 `priced`: the v0.4.1 bump is kept whenever it clears or clearly shrinks the breach without adding
    heater in dear slots. Otherwise (a saturated compressor: the bump adds next to no heat) the bump is chosen
    among candidates (one step on any of the first ROBUST_BLOCKS blocks, or the v0.4.1 bump) by the exact
    simulation's cost, heater energy and tariff peak included, among those that clear the pessimistic breach
    (else those that reduce it). A candidate that adds no
    compressor heat (the compressor is saturated there) only drains degree minutes; it is kept only when its
    heater cost is priced in and it is still the cheapest. A bump whose nominal plan runs more heater in a
    slot dearer than the original plan's dearest heater slot is never taken if a candidate avoids that.
    """
    if not priced:
        return _bump_v041(prob, sol)
    bumped = False
    for _ in range(ROBUST_ROUNDS):
        breach0, _ = _pessimistic(prob, sol.offsets)
        if breach0[0] <= 0:
            break
        cands = []
        for ks in [(k,) for k in range(min(ROBUST_BLOCKS, prob.N))]:
            trial = sol.offsets.copy()
            for k in ks:
                trial[k] += 1
            if prob.feasible(trial) and not any(np.array_equal(trial, c) for c in cands):
                cands.append(trial)
        old_bump = _v041_trial(prob, sol.offsets)
        if np.array_equal(old_bump, sol.offsets):
            if not cands:
                break
            old_bump = cands[0]
        cands.append(old_bump)
        breach, _ = _pessimistic(prob, np.array(cands))
        sims = simulate_batch(prob, np.array(cands), sol.caps)
        dear = _dear_heater(prob, sol.sim)
        v041 = len(cands) - 1  # blocks 0–1 together: the v0.4.1 bump, kept whenever it works and is clean
        if (breach[v041] <= 0 or breach[v041] < breach0[0] - BUMP_EFFECT_K) and _dear_heater(
            prob, sims[v041]
        ) <= dear + 0.05:
            sol, bumped = DpSolution(offsets=cands[v041], caps=sol.caps, sim=sims[v041]), True
            continue
        ok = [i for i in range(len(cands)) if breach[i] <= 0]
        pool = ok or [i for i in range(len(cands)) if breach[i] < breach0[0] - 0.01]
        clean = [i for i in pool if _dear_heater(prob, sims[i]) <= dear + 0.05]
        pool = clean or pool  # dear heater only when every candidate that keeps the floor needs it
        if not pool:
            break
        best = min(pool, key=lambda i: sims[i].total)
        sol, bumped = DpSolution(offsets=cands[best], caps=sol.caps, sim=sims[best]), True
    return sol, bumped


BUMP_EFFECT_K = 0.05  # a bump that shrinks the pessimistic breach by less than this adds next to no heat


def _v041_trial(prob: DpProblem, offsets: np.ndarray) -> np.ndarray:
    """The v0.4.1 bump: one step on blocks 0 and 1 where feasible."""
    trial = offsets.copy()
    for k in range(min(2, prob.N)):
        up = trial.copy()
        up[k] += 1
        if prob.feasible(up):
            trial = up
    return trial


def _dear_heater(prob: DpProblem, sim) -> float:
    """Heater kWh the plan runs in slots dearer than the median of the next 24 h."""
    day = prob.drv.start < prob.inp.now + 86400
    med = float(np.median(prob.price[day])) if day.any() else float(np.median(prob.price))
    dear = prob.price > med + 1e-9
    return float((np.asarray(sim.trace.heater_kw) * prob.drv.h)[dear].sum())


def _bump_v041(prob: DpProblem, sol: DpSolution) -> tuple[DpSolution, bool]:
    """v0.4.1: raise blocks 0–1 by one step while the pessimistic 6 h breach the floor (twice at most)."""
    bumped = False
    for _ in range(ROBUST_ROUNDS):
        if not _pessimistic_breach(prob, sol.offsets):
            break
        trial = _v041_trial(prob, sol.offsets)
        if np.array_equal(trial, sol.offsets):
            break
        sol, bumped = _with(prob, sol, trial), True
    return sol, bumped

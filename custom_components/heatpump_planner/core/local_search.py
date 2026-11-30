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


def dm_repair(prob: DpProblem, sol: DpSolution, margin: float, deadline: float
              ) -> tuple[DpSolution, bool, tuple[str, ...]]:  # fmt: skip
    """Lower the latest above-base block before a simulated DM dip below heater_start + margin, repeatedly.

    Each round simulates, in one batch, the cumulative single-step lowerings (latest block first) that the
    one-at-a-time loop would try, and keeps the shortest one that clears the first dip. At most
    DM_REPAIR_ROUNDS steps in total. Returns (solution, block 0 changed, warnings); `heater_expected`
    when the dip remains and nothing more can be lowered.
    """
    dm_p = prob.inp.model.dm
    if not dm_p.enabled or prob.inp.dm_now is None:
        return sol, False, ()
    threshold = dm_p.heater_start + margin
    start, budget = sol.offsets.copy(), DM_REPAIR_ROUNDS
    while budget > 0 and time.monotonic() <= deadline:
        dm = sol.sim.trace.dm
        low = np.flatnonzero(dm < threshold) if dm is not None else []
        if not len(low):
            break
        j = int(low[0])
        steps = _lowerings(prob, sol.offsets, int(prob.slot_block[j]), budget)
        if not steps:
            return sol, bool(sol.offsets[0] != start[0]), ("heater_expected",)
        sims = simulate_batch(prob, np.array(steps), sol.caps)
        fixed = next((i for i, c in enumerate(sims) if c.trace.dm[: j + 1].min() >= threshold), None)
        i = len(steps) - 1 if fixed is None else fixed
        sol, budget = DpSolution(offsets=steps[i], caps=sol.caps, sim=sims[i]), budget - (i + 1)
        if fixed is None:
            return sol, bool(sol.offsets[0] != start[0]), ("heater_expected",)
    return sol, bool(sol.offsets[0] != start[0]), ()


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


def _pessimistic_breach(prob: DpProblem, offsets: np.ndarray) -> bool:
    inp = prob.inp
    n6 = int(np.searchsorted(prob.drv.start, inp.now + ROBUST_H * HOUR_S, side="left"))
    n6 = max(1, min(n6, prob.n))
    per_slot = offsets[prob.slot_block[:n6]].astype(float)
    sp = None if prob.lower_sp is None else prob.lower_sp[:n6]
    tr = simulate(inp.t_in - inp.t_in_sigma, per_slot, inp, prob.hw[:n6], pessimistic=True, lower_sp=sp)
    return bool(np.any(tr.T < prob.floor[:n6]))


def robustness_bump(prob: DpProblem, sol: DpSolution) -> tuple[DpSolution, bool]:
    """If the pessimistic first 6 h fall below the floor, raise blocks 0–1 by one step (re-checked once)."""
    bumped = False
    for _ in range(ROBUST_ROUNDS):
        if not _pessimistic_breach(prob, sol.offsets):
            break
        trial = sol.offsets.copy()
        for k in range(min(2, prob.N)):
            up = trial.copy()
            up[k] += 1
            if prob.feasible(up):
                trial = up
        if np.array_equal(trial, sol.offsets):
            break
        sol, bumped = _with(prob, sol, trial), True
    return sol, bumped

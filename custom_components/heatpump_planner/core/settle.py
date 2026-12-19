"""v0.4.5: anti-wobble. When the plan wants to step back to a value it wrote shortly before, or plans to step
away and back within a few hours (A → B → A), settle on one of the two for a while instead of writing both.

The two candidates are the plan with the offset held at the current value A for SETTLE_H, then the plan's own
offsets, and the same held at B; both are priced by the exact simulation the planner already uses for its
candidates (energy, heater, tariff peak, comfort, switching, the authority window and the quiet cap, the
DM term). B replaces A only when it is cheaper by more than SETTLE_MIN_GAIN × p_ref (the FIXED_POINT_MIN_GAIN
idea of core/heater.py: below that the two are equal within the model's noise, and switching between them from
one replan to the next would only cost writes), and never when holding A leaves the house further below the
comfort band, and only when holding A saves a write within SETTLE_COUNT_H (a hold that merely delays a
step the plan takes anyway is no settling). Safety reasons are never settled: the caller only settles a plain economic decision (no floor
lift, robustness bump, heater avoidance, deliberate heater run), with the indoor inside the band and above the
floor; the guard's own rules (DM / hot-water guard, overrides, external holds, release) act on the result as
before.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import replace

import numpy as np

from .baseline import BIG, SimCost, simulate_policy
from .optimizer import DpProblem, DpSolution
from .types import HOUR_S, SettleInfo

SETTLE_H = 3.0  # hold the settled value this long, then the plan is free again
SETTLE_LOOKBACK_S = 6 * HOUR_S  # a write this recent ...
SETTLE_LOOKBACK_WRITES = 4  # ... and among the last this many counts for a wobble
SETTLE_MAX_STEP = 2  # a step A → B of at most this many offset steps can be settled
SETTLE_PLAN_H = 3.0  # a plan that steps away and back within this long is a planned wobble
SETTLE_MIN_GAIN = 0.15  # × p_ref: B must beat holding A by this much
SETTLE_BELOW_K_H = 0.01  # K·h below the band holding A may add before it is refused
SETTLE_COUNT_H = (
    2 * SETTLE_H
)  # holding A must save a write within this long (else it only delays the step) ...
SETTLE_SAVE_KINDS: tuple[str, ...] = ("plan", "history")  # ... for these kinds


def detect(prob: DpProblem, sol: DpSolution) -> str | None:
    """ "history" / "plan" when the requested step A → B (at most SETTLE_MAX_STEP) is half of a wobble: B was
    written shortly before A, or the plan itself turns back to A or beyond within SETTLE_PLAN_H; else None."""
    a, b = prob.start, int(sol.offsets[0])
    if b == a or abs(b - a) > SETTLE_MAX_STEP:
        return None
    inp = prob.inp
    recent = [round(v) for t, v in inp.recent_writes if t >= inp.now - SETTLE_LOOKBACK_S]
    recent = recent[-SETTLE_LOOKBACK_WRITES:]
    if recent and recent[-1] == a and b in recent[:-1]:
        return "history"
    seq = [a]
    for k in range(prob.N):
        if prob.drv.start[prob.block_lo[k]] >= inp.now + SETTLE_PLAN_H * HOUR_S:
            break
        v = int(sol.offsets[k])
        if v != seq[-1]:
            seq.append(v)
    if len(seq) >= 3 and seq[1] == b and (seq[2] - a) * (b - a) <= 0:
        return "plan"
    return None


def _window(prob: DpProblem) -> np.ndarray:
    """(N,) bool: the blocks that start within SETTLE_H."""
    return prob.drv.start[prob.block_lo] < prob.inp.now + SETTLE_H * HOUR_S


def _held(prob: DpProblem, value: int, resolve: Callable[[DpProblem], DpSolution], caps) -> DpSolution | None:
    """The plan with `value` held over the window and the DP free after it (re-solved, so the way back obeys
    the step limits), priced on the problem itself; None when `value` is not an action."""
    if not prob.actions[0] <= value <= prob.actions[-1]:
        return None
    win = _window(prob)
    forced = prob.block_cost.copy()
    other = np.arange(prob.A) != value - prob.actions[0]
    forced[np.ix_(win, other)] = BIG
    cand = resolve(replace(prob, block_cost=forced))
    offs = np.asarray(cand.offsets, dtype=np.int64)
    if not np.all(offs[win] == value):
        return None
    return DpSolution(offsets=offs, caps=caps, sim=simulate_policy(prob, offs, caps))


def _changes(prob: DpProblem, offsets: np.ndarray) -> int:
    """Offset changes (writes) from the current value through the blocks that start within SETTLE_COUNT_H."""
    seq = [prob.start]
    for k in range(prob.N):
        if prob.drv.start[prob.block_lo[k]] >= prob.inp.now + SETTLE_COUNT_H * HOUR_S:
            break
        seq.append(int(offsets[k]))
    return int(np.count_nonzero(np.diff(seq)))


def _below(prob: DpProblem, sim: SimCost) -> float:
    """K·h below the comfort band (not the margin-widened one) over the horizon."""
    return float((np.maximum(0.0, prob.lower - sim.trace.T) * prob.drv.h).sum())


def _valid(prob: DpProblem, cand: DpSolution | None, ref: SimCost) -> bool:
    """Exists and adds no penalty the plan itself does not have (the authority window and the quiet cap are in
    `block`; the step and no-raise rules make `switch` BIG)."""
    return cand is not None and cand.sim.total < BIG / 2 and cand.sim.block <= ref.block + 1e-9


def settle(prob: DpProblem, sol: DpSolution, resolve: Callable[[DpProblem], DpSolution]
           ) -> tuple[DpSolution, SettleInfo | None]:  # fmt: skip
    """The plan with a detected wobble settled (see the module doc); (sol, None) when there is none.
    `resolve(problem)` solves a problem like the planner's own DP (two solves, only on a detection)."""
    kind = detect(prob, sol)
    if kind is None:
        return sol, None
    a, b = prob.start, int(sol.offsets[0])
    cand_a = _held(prob, a, resolve, sol.caps)
    if not _valid(prob, cand_a, sol.sim):
        return sol, None
    assert cand_a is not None
    cand_b = _held(prob, b, resolve, sol.caps)
    if not _valid(prob, cand_b, sol.sim) or sol.sim.total < cand_b.sim.total:  # type: ignore[union-attr]
        cand_b = sol  # B's side: the plan as it is (a planned excursion may be cheaper as planned)
    assert cand_b is not None
    gain = float(cand_a.sim.total - cand_b.sim.total)
    keep_a = gain <= SETTLE_MIN_GAIN * prob.p_ref
    if (
        keep_a
        and kind in SETTLE_SAVE_KINDS
        and _changes(prob, cand_a.offsets) >= _changes(prob, cand_b.offsets)
    ):
        return sol, None  # holding A only delays the step, it saves no write: not a wobble to settle
    if keep_a and _below(prob, cand_a.sim) > _below(prob, cand_b.sim) + SETTLE_BELOW_K_H:
        keep_a = False  # holding A would leave the house further below the band: comfort first
    out = cand_a if keep_a else cand_b
    if not math.isfinite(out.sim.total):
        return sol, None
    info = SettleInfo(
        kind=kind, current=a, alternative=b, held=a if keep_a else b, gain=gain, window_h=SETTLE_H
    )
    return out, info


SETTLE_LOG_S = 24 * HOUR_S  # the diagnostics window


class SettleLog:
    """v0.4.5 diagnostics: wobble episodes detected and writes avoided over the last SETTLE_LOG_S. A replan
    that sees the same wobble (the same current value and alternative) as the one before is the same episode;
    an episode counts as a write avoided when it is settled on the current value at least once."""

    def __init__(self) -> None:
        self._episodes: list[list] = []  # [start ts, current, alternative, kept]
        self._last: tuple[int, int] | None = None

    def observe(self, now: int, info: SettleInfo | None) -> None:
        self._episodes = [e for e in self._episodes if e[0] > now - SETTLE_LOG_S]
        if info is None:
            self._last = None
            return
        key = (int(info.current), int(info.alternative))
        if key != self._last or not self._episodes:
            self._episodes.append([now, *key, False])
        self._episodes[-1][3] = self._episodes[-1][3] or info.kept
        self._last = key

    def report(self, now: int) -> dict[str, int]:
        live = [e for e in self._episodes if e[0] > now - SETTLE_LOG_S]
        return {"wobbles_24h": len(live), "writes_avoided_24h": sum(1 for e in live if e[3])}

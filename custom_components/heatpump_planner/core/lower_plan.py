"""v0.4 WP3: the lower zone's setpoint plan and the joint two-zone solve.

The curve offset keeps its DP. The DP holds the slab's heat and the lower room temperature per slot from a
reference joint simulation (so each offset pays the slab's heat at its own supply temperature and loses
that capacity); the setpoint is then chosen per LOWER_BLOCK_H block from a small discrete set around the
lower target by a batched coordinate search on the exact joint simulation (energy at the slot prices incl.
the COP of the supply, the tariff peaks, both zones' comfort and stored heat, and a cost per setpoint
change). The reference is refreshed from the result and the offset re-solved once if time allows.
A slab has hours of time constant and a thermostat closes the loops once the room is warm, so a 2-D DP
(upper temperature × slab) would mostly buy grid resolution: the coordinate search on exact simulations
costs ~10 batched simulations instead and stays within the deadline on a Raspberry-Pi-class host.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace

import numpy as np

from .baseline import BIG, SimCost, simulate_batch
from .defaults import LOWER_DELTAS_BY_TRUST, LOWER_SEARCH_MIN_GAIN, LOWER_SEARCH_PASSES
from .explain import CHEAP_PCT, DEAR_PCT
from .optimizer import DpProblem, DpSolution
from .thermal import lower_hold, simulate
from .types import HOUR_S, SLOT_S, LowerPlan, LowerZoneInputs, PlanInputs, Reason, TrustLevel

DAY_S = 86400
EPS = 1e-6
FLOOR_SOON_S = 2 * HOUR_S


def snap(value: float, lz: LowerZoneInputs) -> float:
    """Round to the setpoint step and clamp to the range; never below the lower floor protection."""
    step = lz.sp_step if lz.sp_step > 0 else 0.5
    v = round(value / step) * step
    lo = max(lz.sp_min, math.ceil((lz.floor - EPS) / step) * step)
    return float(min(max(v, lo), max(lz.sp_max, lo)))


def candidates(lz: LowerZoneInputs, trust: TrustLevel) -> np.ndarray:
    """Setpoints the search may use: the target plus the deltas allowed at this trust, snapped."""
    allowed = LOWER_DELTAS_BY_TRUST.get(int(trust), ())
    deltas = [d for d in lz.deltas if any(abs(d - a) < EPS for a in allowed)] or [0.0]
    return np.unique([snap(lz.target + d, lz) for d in (*deltas, 0.0)])


def block_starts(prob: DpProblem, block_h: float) -> np.ndarray:
    """Slot index where each setpoint block starts: now, then every `block_h` on the epoch grid."""
    step = max(SLOT_S, round(block_h * HOUR_S / SLOT_S) * SLOT_S)
    starts = prob.drv.start
    edges = [0] + [i for i in range(1, prob.n) if starts[i] % step == 0]
    return np.array(edges, dtype=np.int64)


def per_slot(values: np.ndarray, lo: np.ndarray, n: int) -> np.ndarray:
    """(…, L) block values -> (…, n) slot values."""
    idx = np.repeat(np.arange(len(lo)), np.diff(np.append(lo, n)))
    return np.asarray(values)[..., idx]


class LowerSearch:
    """Setpoint blocks, candidates and constraints for one plan."""

    def __init__(self, prob: DpProblem) -> None:
        inp = prob.inp
        lz = inp.lower
        assert lz is not None and inp.model.lower is not None
        self.prob, self.lz = prob, lz
        self.lo = block_starts(prob, lz.block_h)
        self.L = len(self.lo)
        self.cands = candidates(lz, inp.model.lower.trust)
        self.now_sp = snap(lz.setpoint_now, lz) if lz.setpoint_now is not None and math.isfinite(
            lz.setpoint_now) else None  # fmt: skip
        recent = lz.last_write_ts is not None and inp.now - lz.last_write_ts < lz.min_interval_s
        self.locked0 = self.now_sp is not None and recent  # the guard could not write block 0 anyway
        t_lo = prob.drv.start[self.lo]
        self.in_day = t_lo < inp.now + DAY_S
        self.t_lo = np.maximum(t_lo, inp.now)
        self.budget = max(0, lz.max_writes_day - len([t for t in lz.writes_24h if t > inp.now - DAY_S]))
        self.preview_sim: SimCost | None = None  # shadow: the simulation of the previewed setpoint plan

    def initial(self) -> np.ndarray:
        """The last plan's setpoints where it covers a block, else the target (block 0: the value in force
        while it may not change)."""
        prev = dict(self.lz.prev_setpoints)
        starts = self.prob.drv.start[self.lo]
        out = np.array([snap(prev.get(int(t), self.lz.target), self.lz) for t in starts])
        if self.locked0:
            out[0] = self.now_sp
        return out

    def feasible(self, plans: np.ndarray) -> np.ndarray:
        """(m,) bool: block 0 kept while locked, changes in the next 24 h within the write budget, and no
        two changes closer than the minimum interval."""
        plans = np.atleast_2d(plans)
        prev = np.concatenate([np.full((len(plans), 1), self.now_sp if self.now_sp is not None else np.nan),
                               plans[:, :-1]], axis=1)  # fmt: skip
        change = np.abs(plans - prev) > EPS
        if self.now_sp is None:
            change[:, 0] = False  # nothing to compare with: the first write is free
        ok = (change & self.in_day).sum(axis=1) <= self.budget
        if self.locked0:
            ok &= np.abs(plans[:, 0] - self.now_sp) < EPS
        if self.lz.min_interval_s > self.lz.block_h * HOUR_S:
            for i, row in enumerate(change):
                times = self.t_lo[row]
                if len(times) > 1 and np.diff(times).min() < self.lz.min_interval_s:
                    ok[i] = False
        return ok

    def switch_cost(self, plans: np.ndarray) -> np.ndarray:
        plans = np.atleast_2d(plans)
        first = self.now_sp if self.now_sp is not None else plans[:, :1]
        prev = np.concatenate([np.broadcast_to(first, (len(plans), 1)), plans[:, :-1]], axis=1)
        n_change = (np.abs(plans - prev) > EPS).sum(axis=1)
        return self.prob.p_ref * self.lz.switch_cost * n_change

    def evaluate(
        self, offsets: np.ndarray, plans: np.ndarray, caps: dict[str, float]
    ) -> tuple[np.ndarray, list[SimCost]]:
        """Objective (sim total + setpoint changes; BIG if infeasible) for each setpoint plan."""
        plans = np.atleast_2d(plans)
        sims = simulate_batch(self.prob, np.tile(offsets, (len(plans), 1)), caps,
                              sp=per_slot(plans, self.lo, self.prob.n))  # fmt: skip
        cost = np.array([s.total for s in sims]) + self.switch_cost(plans)
        return np.where(self.feasible(plans), cost, BIG), sims


def search(ls: LowerSearch, offsets: np.ndarray, sp0: np.ndarray, caps: dict[str, float], deadline: float,
           passes: int = LOWER_SEARCH_PASSES) -> tuple[np.ndarray, SimCost, float]:  # fmt: skip
    """Batched coordinate search: every single-block change (to each candidate, and the same change on two
    adjacent blocks) in one batch; keep the best, plus a combination of non-overlapping improvements."""
    cost0, sims0 = ls.evaluate(offsets, sp0, caps)
    cur, cur_cost, cur_sim = sp0.copy(), float(cost0[0]), sims0[0]
    tol = LOWER_SEARCH_MIN_GAIN * ls.prob.p_ref
    for _ in range(passes):
        if time.monotonic() > deadline:
            break
        trials, moves = [], []
        for k in range(ls.L):
            if k == 0 and ls.locked0:
                continue
            for v in ls.cands:
                if abs(v - cur[k]) < EPS:
                    continue
                for width in (1, 2):
                    if k + width > ls.L:
                        continue
                    t = cur.copy()
                    t[k : k + width] = v
                    trials.append(t)
                    moves.append((k, width))
        if not trials:
            break
        costs, sims = ls.evaluate(offsets, np.array(trials), caps)
        gains = cur_cost - costs
        order = [i for i in np.argsort(-gains) if gains[i] > tol]
        if not order:
            break
        best = order[0]
        nxt, nxt_cost, nxt_sim = trials[best], float(costs[best]), sims[best]
        combo, used = cur.copy(), set()
        for i in order:
            k, w = moves[i]
            span = set(range(k - 1, k + w + 1))
            if used & span:
                continue
            combo[k : k + w] = trials[i][k : k + w]
            used |= set(range(k, k + w))
        if len(used) > moves[best][1]:
            c, s = ls.evaluate(offsets, combo, caps)
            if float(c[0]) < nxt_cost:
                nxt, nxt_cost, nxt_sim = combo, float(c[0]), s[0]
        cur, cur_cost, cur_sim = nxt, nxt_cost, nxt_sim
    return cur, cur_sim, cur_cost


def reference(prob: DpProblem, offsets: np.ndarray, sp_slots: np.ndarray) -> DpProblem:
    """The problem with the slab heat and lower room temperature of a joint simulation of (offsets, sp)."""
    inp = prob.inp
    tr = simulate(inp.t_in, offsets[prob.slot_block].astype(float), inp, prob.hw, lower_sp=sp_slots)
    assert tr.t_low is not None and tr.q_low is not None and inp.lower is not None
    t_prev = np.concatenate([[inp.lower.t_low], tr.t_low[:-1]])
    return replace(
        prob, lower_sp=np.asarray(sp_slots, dtype=float), low_q=tr.q_low, low_t=0.5 * (t_prev + tr.t_low)
    )


def initial_offsets(prob: DpProblem) -> np.ndarray:
    """Reference offsets: the previous plan where it covers a block (within the action set), else the base."""
    prev = dict(prob.inp.prev_plan_offsets)
    out = prob.base.copy()
    for k, lo in enumerate(prob.block_lo.tolist()):
        v = prev.get(int(prob.drv.start[lo]))
        if v is not None:
            out[k] = int(np.clip(v, prob.actions[0], prob.actions[-1]))
    return out


# --- reporting ---------------------------------------------------------------------------------------------


def lower_reason(lz: LowerZoneInputs, sp: float, t_low_soon_min: float, rank: float) -> Reason:
    """Block-0 reason: floor protection; above the target: charge (in a cheap block) or shift; below:
    coast (in a dear block) or shift; else hold. `rank` is block 0's price percentile over the next 24 h."""
    step = lz.sp_step if lz.sp_step > 0 else 0.5
    target = snap(lz.target, lz)
    if lz.t_low <= lz.floor + 0.3 or t_low_soon_min < lz.floor:
        return Reason.LOW_FLOOR_PROTECT
    if sp > target + step / 2 - EPS:
        return Reason.CHARGE_SLAB_CHEAP if rank <= DEAR_PCT else Reason.LOW_SHIFT
    if sp < target - step / 2 + EPS:
        return Reason.COAST_SLAB_EXPENSIVE if rank >= CHEAP_PCT else Reason.LOW_SHIFT
    return Reason.HOLD_LOW_TARGET


def lower_plan(
    prob: DpProblem, ls: LowerSearch | None, sp_blocks: np.ndarray | None, sim: SimCost
) -> LowerPlan:
    """LowerPlan of a joint solve."""
    inp, lz = prob.inp, prob.inp.lower
    assert (
        lz is not None
        and sim.trace.t_low is not None
        and sim.trace.t_slab is not None
        and sim.trace.q_low is not None
    )
    tr, starts, h = sim.trace, prob.drv.start, prob.drv.h
    sp_slots = sim.sp if sim.sp is not None else lower_hold(inp, prob.n)
    blocks: list[tuple[int, int, float]] = []
    lo = ls.lo if ls is not None else np.array([0])
    vals = sp_blocks if sp_blocks is not None else np.array([sp_slots[0]])
    for k, i0 in enumerate(lo.tolist()):
        i1 = int(lo[k + 1]) if k + 1 < len(lo) else prob.n
        blocks.append((int(max(starts[i0], inp.now)), int(starts[i1 - 1]) + SLOT_S, float(vals[k])))
    day = starts < inp.now + DAY_S
    soon = starts < inp.now + FLOOR_SOON_S
    sp_now = float(vals[0])
    price = prob.price
    i1 = int(lo[1]) if len(lo) > 1 else prob.n
    rank = float((price[day] < price[:i1].mean()).mean() * 100) if day.any() else 50.0
    reason = lower_reason(lz, sp_now, float(tr.t_low[soon].min()) if soon.any() else lz.t_low, rank)
    values = {
        "setpoint": sp_now, "target": lz.target, "t_low": lz.t_low, "t_slab": float(tr.t_slab[0]),
        "price": float(price[:i1].mean()), "rank_pct": rank,
        "floor": lz.floor, "kwh_24h": float((tr.q_low * h)[day].sum()),
    }  # fmt: skip
    return LowerPlan(
        setpoint=sp_now, reason=reason, joint=True, blocks=tuple(blocks),
        trajectory=tuple((int(t) + SLOT_S, float(v)) for t, v in zip(starts, tr.t_low, strict=True)),
        slab=tuple((int(t) + SLOT_S, float(v)) for t, v in zip(starts, tr.t_slab, strict=True)),
        kwh_heat_24h=values["kwh_24h"],
        degree_hours_below=float((np.maximum(0.0, lz.target - lz.band_below - tr.t_low) * h).sum()),
        target=lz.target, t_low=lz.t_low, t_slab=float(tr.t_slab[0]), values=values,
    )  # fmt: skip


def hold_plan(inp: PlanInputs, joint: bool) -> LowerPlan | None:
    """The lower plan outside a joint MPC solve: hold the target (RULE tiers, or the adjacent-zone fallback);
    the floor protection still raises a cold zone to at least the target."""
    lz = inp.lower
    if lz is None:
        return None
    sp = snap(lz.target, lz)
    if math.isfinite(lz.t_low) and lz.t_low <= lz.floor + 0.3:
        reason = Reason.LOW_FLOOR_PROTECT
    else:
        reason = Reason.HOLD_LOW_TARGET if joint else Reason.LOW_ADJACENT
    now = inp.now
    t_slab = lz.t_slab if lz.t_slab is not None else math.nan
    return LowerPlan(
        setpoint=sp, reason=reason, joint=False, blocks=((now, now + SLOT_S, sp),), trajectory=(), slab=(),
        kwh_heat_24h=math.nan, degree_hours_below=0.0, target=lz.target, t_low=lz.t_low, t_slab=t_slab,
        values={"setpoint": sp, "target": lz.target, "t_low": lz.t_low, "floor": lz.floor},
    )  # fmt: skip


def solve_two_zone(
    prob: DpProblem, solve_offsets, deadline: float
) -> tuple[DpProblem, DpSolution, LowerSearch, np.ndarray, int, bool]:
    """Joint solve: reference -> offsets (DP + polish) -> setpoints -> refreshed reference -> offsets ->
    setpoints. `solve_offsets(prob)` returns (solution, solves, truncated). Returns the final problem (its
    `lower_sp` the chosen setpoints), the offset solution simulated with them, the search, the setpoint per
    block, the solve count and whether the deadline cut the work short."""
    ls = LowerSearch(prob)
    lz = prob.inp.lower
    assert lz is not None
    if not lz.optimize:  # shadow / off: the offsets with the setpoint in force; the setpoint plan a preview
        held = np.full(ls.L, ls.now_sp if ls.now_sp is not None else snap(lz.target, lz))
        prob = reference(prob, initial_offsets(prob), per_slot(held, ls.lo, prob.n))
        ls.prob = prob
        sol, solves, truncated = solve_offsets(prob)
        sp = held
        if lz.preview:
            sp, sim, _ = search(ls, sol.offsets, held, sol.caps, deadline)
            ls.preview_sim = sim
        return prob, sol, ls, sp, solves, truncated or time.monotonic() > deadline
    sp = ls.initial()
    prob = reference(prob, initial_offsets(prob), per_slot(sp, ls.lo, prob.n))
    ls.prob = prob
    sol, solves, truncated = solve_offsets(prob)
    t0 = time.monotonic()
    sp, sim, _ = search(ls, sol.offsets, sp, sol.caps, deadline)
    round_s = time.monotonic() - t0
    prob = reference(prob, sol.offsets, per_slot(sp, ls.lo, prob.n))
    ls.prob = prob
    # a second round only when the first fits twice more in the time left (a Pi-class host stops here)
    if time.monotonic() + 3 * round_s + 0.2 < deadline:
        sol2, s2, tr2 = solve_offsets(prob)
        solves += s2
        truncated = truncated or tr2
        sp2, sim2, _ = search(ls, sol2.offsets, sp, sol2.caps, deadline, passes=3)
        if sim2.total + float(ls.switch_cost(sp2)[0]) <= sim.total + float(ls.switch_cost(sp)[0]) + EPS:
            sol, sp, sim = sol2, sp2, sim2
            prob = replace(prob, lower_sp=per_slot(sp, ls.lo, prob.n))
            ls.prob = prob
    else:
        truncated = truncated or time.monotonic() > deadline
    sol = DpSolution(offsets=sol.offsets, caps=sol.caps, sim=sim)
    return prob, sol, ls, sp, solves, truncated

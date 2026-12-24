"""plan(PlanInputs) -> PlanResult: builds the DP problem and orchestrates solve, polish, repair and reporting.

Deterministic: wall-clock time is used only for the deadline (`truncated`) and `solve_ms`.
"""

from __future__ import annotations

import math
import time
from dataclasses import replace

import numpy as np

from . import heater
from .baseline import BIG, SimCost, first_hours, neutral_hold, simulate_policy
from .comfort import schedule_arrays
from .curve import neutral_offset, supply
from .defaults import (
    BASE_HYSTERESIS,
    HEATER_PEAK_STEPS,
    HW_CYCLE_DM,
    HW_NO_RAISE_SHARE,
    LOWER_MARGIN_MAX,
    RECOVER_AUTHORITY,
    RECOVER_H,
    SIGMA_MARGIN_MAX,
    TARIFF_BIND_MARGIN,
    W_QUIET,
    W_WARM,
    W_WINDOW,
    WARM_BELOW_ONLY,
)
from .explain import CHEAP_PCT, DEAR_PCT, block_reason, clamp_reason, explain, explain_vars, render
from .heatpump import heater_risk
from .local_search import ROBUST_H, dm_repair, polish, robustness_bump
from .lower_plan import hold_plan, lower_plan, solve_two_zone
from .optimizer import DpProblem, DpSolution, TariffArrays, solve
from .rule_policy import prices_known_h, rule_offset
from .settle import settle
from .thermal import SlotDrivers, drivers, neutral_u, simulate, two_zone, warm_kw_per_k
from .thermal import heater_cap_now as thermal_cap_now
from .timegrid import align_down
from .types import (
    HOUR_S,
    SLOT_S,
    ControlTier,
    HeaterPlan,
    LowerPlan,
    PlanInputs,
    PlannedBlock,
    PlanResult,
    Reason,
    SettleInfo,
)

POLISH_PASSES = 2
P_TERM_Q = 25
INDOOR_SIGMA_MAX = 1.0  # RULE treats the indoor value as known up to this σ
DAY_H = 24.0


def plan(inp: PlanInputs, tier_hint: ControlTier) -> PlanResult:
    """MPC plan (or a RULE result when `tier_hint` is not MPC). Never raises: failures give a RULE result
    with warning `solver_fallback`."""
    t0 = time.monotonic()
    try:
        if tier_hint != ControlTier.MPC:
            return _rule_result(inp, t0, ())
        return _mpc(inp, t0)
    except Exception:  # noqa: BLE001 - the planner must always answer
        try:
            return _rule_result(inp, t0, ("solver_fallback",))
        except Exception:  # noqa: BLE001
            return _last_resort(inp, t0)


# --- problem construction ---------------------------------------------------------------------------------


def block_edges(now: int, n_slots: int, fine_zone_h: float, fine_block_min: int) -> list[int]:
    """Slot index where each decision block starts: to the next fine boundary, fine blocks until the
    first full hour ≥ now + fine_zone_h, then hourly."""
    slot0 = align_down(now)
    end = slot0 + n_slots * SLOT_S
    fine = max(SLOT_S, fine_block_min * 60)
    coarse_from = -(-(now + int(fine_zone_h * HOUR_S)) // HOUR_S) * HOUR_S
    edges, t = [slot0], align_down(slot0, fine) + fine
    while t < end:
        edges.append(t)
        t = min(t + fine, coarse_from) if t < coarse_from else align_down(t, HOUR_S) + HOUR_S
    return [(e - slot0) // SLOT_S for e in edges]


def _aligned(values: tuple, start: int, slot0: int, n: int, fill: float) -> np.ndarray:
    """Series on the slot grid from `slot0`; gaps and edges hold the nearest earlier value, else `fill`."""
    src = np.asarray(values, dtype=float)
    idx = (slot0 - start) // SLOT_S + np.arange(n)
    out = np.full(n, np.nan)
    ok = (idx >= 0) & (idx < len(src))
    out[ok] = src[idx[ok]]
    last = fill
    for i in range(n):
        if math.isfinite(out[i]):
            last = out[i]
        else:
            out[i] = last
    return out


def _neutral(inp: PlanInputs, d: SlotDrivers, target: np.ndarray, hw: np.ndarray, sl: slice) -> float:
    c = inp.model.curve
    tgt = float(target[sl].mean())
    u = neutral_u(tgt, float(d.t_out[sl].mean()), float(d.ghi[sl].mean()), float(d.wind[sl].mean()), d.t_adj,
                  float(hw[sl].mean()), inp.model.house)  # fmt: skip
    bias = d.bias * math.exp(-float(d.dt_from_now_h[sl].mean()) / c.bias_tau_h)
    return neutral_offset(c, tgt + u, float(d.t_out_f[sl].mean()), bias)


def base_with_hysteresis(
    neutral: np.ndarray, starts: np.ndarray, prev: tuple[tuple[int, int], ...]
) -> np.ndarray:
    """Rounded neutral per block; a block the last plan covered keeps that plan's base while the neutral
    stays within 0.5 + BASE_HYSTERESIS of it. Small replan-to-replan changes of the model inputs (the
    online disturbance d, a forecast update) then no longer flip the base back and forth across a rounding
    edge, which spent the authority on model wiggle instead of price."""
    out = np.round(neutral)
    if not prev:
        return out
    last = dict(prev)
    for k, t in enumerate(starts.tolist()):
        b = last.get(int(t))
        if b is not None and abs(neutral[k] - b) <= 0.5 + BASE_HYSTERESIS:
            out[k] = b
    return out


def _hw(inp: PlanInputs, d: SlotDrivers, n: int) -> tuple[np.ndarray, np.ndarray]:
    """(natural share, share incl. planned boosts) per slot."""
    natural = np.clip(np.nan_to_num(_aligned(inp.hw_share, align_down(inp.now), d.start[0], n, 0.0)), 0, 1)
    full = natural.copy()
    for b in inp.hw_blocks:
        overlap = np.minimum(d.start + SLOT_S, b.end) - np.maximum(d.start, b.start)
        full = np.maximum(full, np.clip(overlap / SLOT_S, 0.0, 1.0))
    if inp.hw_now:
        full[0] = 1.0
    return natural, full


def _ref_plan(inp: PlanInputs, d: SlotDrivers, base_slots: np.ndarray) -> np.ndarray:
    """Reference offsets per slot: the previous plan if < 1 h old, else the base."""
    ref = base_slots.astype(float)
    prev = dict(inp.prev_plan_offsets)
    if prev and min(prev) >= d.start[0] - HOUR_S:
        for i, ts in enumerate(d.start.tolist()):
            if ts in prev:
                ref[i] = prev[ts]
    return ref


def _initial_caps(prob: DpProblem, base_slots: np.ndarray) -> np.ndarray | None:
    """v0.4.2: heater max power per slot to plan the offsets with: the cap in force (shadow / off), or the
    threshold profile of the reference plan (live; refined after the offsets are solved)."""
    inp = prob.inp
    h = inp.heater
    if h is None:
        return None
    if not h.plan_caps:
        return np.full(prob.n, thermal_cap_now(inp))
    tr = simulate(inp.t_in, _ref_plan(inp, prob.drv, base_slots), inp, prob.hw,
                  heater_cap=np.full(prob.n, h.nominal_kw))  # fmt: skip
    base = prob.tariff.base_kw if prob.tariff is not None else np.zeros(prob.n)
    return heater.cap_profile(prob, np.asarray(tr.p_el) - np.asarray(tr.heater_kw), base)


def _dm_ref(inp: PlanInputs, d: SlotDrivers, hw: np.ndarray, base_slots: np.ndarray) -> np.ndarray | None:
    """DM at each slot start under the reference plan (previous plan if < 1 h old, else base); None without DM."""
    dm_p = inp.model.dm
    if not dm_p.enabled or inp.dm_now is None:
        return None
    ref = base_slots.astype(float)
    prev = dict(inp.prev_plan_offsets)
    if prev and min(prev) >= d.start[0] - HOUR_S:
        for i, ts in enumerate(d.start.tolist()):
            if ts in prev:
                ref[i] = prev[ts]
    tr = simulate(inp.t_in, ref, inp, hw)
    return np.concatenate([[inp.dm_now], tr.dm[:-1]])


def _rho(inp: PlanInputs, dm_ref: np.ndarray | None, n: int) -> np.ndarray:
    """Heater risk per slot from the reference DM; the no-DM fallback without it."""
    if dm_ref is None:
        return np.full(n, float(heater_risk(math.nan, inp.model.dm)))
    return np.asarray(heater_risk(dm_ref, inp.model.dm), dtype=float)


def no_raise_blocks(
    inp: PlanInputs, hw: np.ndarray, dm_ref: np.ndarray | None, bounds: list[slice]
) -> np.ndarray:
    """Blocks the plan may not raise the offset into (WP2 hot-water rule), per decision block.

    A block is held when hot water runs now (block 0), when its expected hot-water share reaches
    HW_NO_RAISE_SHARE somewhere (learned profile or a planned boost), or when the reference DM comes within
    one hot-water cycle (HW_CYCLE_DM) of the learned heater_start: a higher offset then mainly drains DM
    faster during the next cycle and starts the electric heater as it ends. Lowering stays allowed; so does
    the guard's floor emergency.
    """
    out = np.array([bool((hw[sl] >= HW_NO_RAISE_SHARE).any()) for sl in bounds])
    if inp.hw_now and len(out):
        out[0] = True
    if dm_ref is not None:
        near = dm_ref < inp.model.dm.heater_start + HW_CYCLE_DM
        out |= np.array([bool(near[sl].any()) for sl in bounds])
    return out


def _sw_hold(sw: np.ndarray, actions: np.ndarray, start: int) -> np.ndarray:
    """`sw` with every increase (over the previous action, or the current value for row A) excluded."""
    prev = np.append(actions, start)
    hold = np.where(actions[None, :] > prev[:, None], BIG, sw)
    if np.all(hold[-1] >= BIG / 2):  # current value below the set: the lowest reachable action (the guard
        # blocks the increase itself, rule 5)
        a = int(np.argmin(np.where(sw[-1] < BIG / 2, actions, np.iinfo(np.int64).max)))
        hold[-1, a] = sw[-1, a]
    return hold


def peak_risk_kw(
    inp: PlanInputs, rho: np.ndarray, n: int, heater_cap: np.ndarray | None = None
) -> np.ndarray:
    """kW the tariff peak forecast adds per slot on top of the base load and the plan's own power.

    `peak_extra_kw` (likely hot-water cycles beyond their expected share) plus, with a DM input, the heater:
    ρ (the reference plan's heater risk) × HEATER_PEAK_STEPS heater steps. Both only shape the peak the
    optimizer avoids stacking pump load onto; energy and money stay the expected values. v0.4.3: with the
    heater-cap policy the heater's part is at most the planned cap (`heater_cap`).
    """
    extra = np.zeros(n)
    if inp.peak_extra_kw:
        k = min(n, len(inp.peak_extra_kw))
        extra[:k] = np.nan_to_num(np.asarray(inp.peak_extra_kw[:k], dtype=float), nan=0.0).clip(min=0.0)
    dm = inp.model.dm
    if dm.enabled and inp.dm_now is not None:
        h_risk = np.clip(rho[:n], 0.0, 1.0) * dm.heater_step_kw * HEATER_PEAK_STEPS
        if heater_cap is not None:
            h_risk = np.minimum(h_risk, np.asarray(heater_cap[:n], dtype=float))
        extra += h_risk
    return extra


def _tariff_arrays(
    inp: PlanInputs,
    d: SlotDrivers,
    n: int,
    rho: np.ndarray | None = None,
    heater_cap: np.ndarray | None = None,
) -> TariffArrays | None:
    ctx = inp.tariff
    if ctx is None or not ctx.free_cap:
        return None
    names = tuple(sorted(ctx.free_cap))
    groups = [ctx.group_of_slot[i] if i < len(ctx.group_of_slot) else None for i in range(n)]
    base = _aligned(ctx.base_kw, d.start[0], d.start[0], n, 0.0)
    risk = peak_risk_kw(inp, rho if rho is not None else np.zeros(n), n, heater_cap)
    return TariffArrays(
        names=names,
        group=np.array([names.index(g) if g in names else -1 for g in groups]),
        interval=d.start // ctx.interval_s,
        base_kw=base,
        free=np.array([ctx.free_cap[k] for k in names]),
        rate=np.array([ctx.rate[k] for k in names]),
        top_n=np.array([ctx.top_n[k] for k in names], dtype=float),
        weight=np.array([ctx.weight[k] for k in names]),
        risk_kw=risk,
    )


def _switch_matrix(actions: np.ndarray, start: int, inp: PlanInputs) -> np.ndarray:
    s = inp.settings

    def cost(delta: np.ndarray) -> np.ndarray:
        c = inp.p_ref * (s.switch_cost + s.switch_cost_per_step * np.abs(delta)) * (delta != 0)
        return np.where((delta > s.up_per_block) | (-delta > s.down_per_block), BIG, c)

    sw = np.vstack([cost(actions[None, :] - actions[:, None]), cost(actions - start)[None, :]])
    if np.all(sw[-1] >= BIG / 2):  # current value far outside the set: allow the nearest action
        a = int(np.argmin(np.abs(actions - start)))
        sw[-1, a] = inp.p_ref * (s.switch_cost + s.switch_cost_per_step * abs(int(actions[a]) - start))
    return sw


def build_problem(inp: PlanInputs) -> DpProblem:
    """Slot drivers, blocks, base offsets, action set and every cost table."""
    s, model = inp.settings, inp.model
    n = max(1, int(s.horizon_h * HOUR_S // SLOT_S))
    d = drivers(inp, n)
    slot0 = int(d.start[0])
    lo = np.array(block_edges(inp.now, n, s.fine_zone_h, s.fine_block_min))
    slot_block = np.repeat(np.arange(len(lo)), np.diff(np.append(lo, n)))
    natural, hw = _hw(inp, d, n)
    c = schedule_arrays(inp.comfort, slot0, n)
    lead = np.nan_to_num(_aligned(inp.lead_margin, slot0, slot0, n, 0.0))
    lower_eff = c["lower"] + np.minimum(LOWER_MARGIN_MAX, min(SIGMA_MARGIN_MAX, inp.t_in_sigma) + lead)
    price = _aligned(inp.prices.total, inp.prices.start, slot0, n, inp.p_ref)
    est_src = np.asarray(inp.prices.estimated, dtype=float) if inp.prices.estimated else np.ones(1)
    price_est = _aligned(tuple(est_src), inp.prices.start, slot0, n, 1.0) > 0.5

    bounds = [slice(int(a), int(b)) for a, b in zip(lo, np.append(lo[1:], n), strict=True)]
    neutral = np.array([_neutral(inp, d, c["target"], natural, sl) for sl in bounds])
    base = np.clip(
        base_with_hysteresis(neutral, d.start[lo], inp.prev_plan_bases), s.offset_min, s.offset_max
    )
    base = base.astype(np.int64)
    auth = max(0, s.authority)
    up_auth = np.full(len(lo), auth)
    if math.isfinite(inp.t_in) and inp.t_in < c["lower"][0]:  # below the band: recovery past the trust cap
        soon = d.start[lo] < inp.now + RECOVER_H * HOUR_S
        up_auth = np.where(soon, max(auth, RECOVER_AUTHORITY), auth)
    actions = np.arange(
        max(s.offset_min, int(base.min()) - auth), min(s.offset_max, int((base + up_auth).max())) + 1
    )
    start = round(inp.offset_now)
    ts = supply(model.curve, d.t_out_f, actions, d.bias, d.dt_from_now_h)
    base_slots = base[slot_block]

    lifted = np.zeros(len(lo), dtype=bool)
    quiet_blocks = np.array([bool(c["quiet"][sl].any()) for sl in bounds])
    n6 = max(1, min(n, int(np.searchsorted(d.start, inp.now + ROBUST_H * HOUR_S))))
    if s.quiet_no_boost and quiet_blocks[slot_block[:n6]].any():
        pess = simulate(
            inp.t_in - inp.t_in_sigma, base_slots[:n6].astype(float), inp, hw[:n6], pessimistic=True
        )
        breach = np.zeros(n, dtype=bool)
        breach[:n6] = pess.T < c["floor"][:n6]
        lifted = quiet_blocks & np.array([bool(breach[sl].any()) for sl in bounds])
    delta = actions[None, :] - base[:, None]
    over = np.maximum(delta - up_auth[:, None], -delta - auth)
    block_cost = W_WINDOW * inp.p_ref * np.maximum(0, over).astype(float)
    if s.quiet_no_boost:
        capped = (quiet_blocks & ~lifted)[:, None]
        block_cost += np.where(
            capped, W_QUIET * inp.p_ref * np.maximum(0, actions[None, :] - base[:, None]), 0.0
        )
    too_hot = np.array([(ts[sl] > s.max_supply_c).any(axis=0) for sl in bounds])
    too_hot[:, 0] = False  # the lowest offset is always allowed
    block_cost = np.where(too_hot, BIG, block_cost)

    known = price[~price_est]
    p_term = float(np.percentile(known if len(known) else price, P_TERM_Q))
    warm = None
    if W_WARM > 0:  # v0.4.7: aim at the target; the steady-state saving per K at the horizon's mean price
        p_mean = max(0.0, float(np.average(price, weights=d.h)))
        # planned jointly, the heat the upper zone loses downstairs is made up by the slab: no saving there
        house = replace(model.house, e=0.0) if two_zone(inp) else model.house
        warm = W_WARM * p_mean * warm_kw_per_k(c["target"], d, house, model.elec)
    dm_ref = _dm_ref(inp, d, hw, base_slots)
    rho = _rho(inp, dm_ref, n)
    sw = _switch_matrix(actions, start, inp)
    prob = DpProblem(
        inp=inp, drv=d, hw=hw, slot_block=slot_block, block_lo=lo, actions=actions, start=start, base=base,
        neutral=neutral, ts=ts, rho=rho, price=price, price_est=price_est,
        target=c["target"], lower=c["lower"], lower_eff=lower_eff, upper=c["upper"], floor=c["floor"],
        quiet=c["quiet"].astype(bool), ramp=c["ramp"].astype(bool), block_cost=block_cost, quiet_lifted=lifted,
        sw=sw, p_ref=inp.p_ref, flex=s.flex_scale, p_term=p_term,
        e_k=model.elec.k_e / model.house.b, tariff=_tariff_arrays(inp, d, n, rho),
        no_raise=no_raise_blocks(inp, hw, dm_ref, bounds), sw_hold=_sw_hold(sw, actions, start), warm=warm,
        warm_below_only=WARM_BELOW_ONLY,
    )  # fmt: skip
    if inp.heater is not None:
        prob = replace(prob, heater_cap=_initial_caps(prob, base_slots))
        if heater.rule_active(inp.heater) and inp.heater.plan_caps and prob.tariff is not None:
            # v0.4.3: the tariff peak forecast sees the heater at most at its planned cap
            prob = replace(prob, tariff=_tariff_arrays(inp, d, n, rho, prob.heater_cap))
    return prob


# --- MPC ----------------------------------------------------------------------------------------------------


def _mpc(inp: PlanInputs, t0: float) -> PlanResult:
    if not (math.isfinite(inp.t_in) and math.isfinite(inp.t_in_sigma)):
        return _rule_result(inp, t0, ("solver_fallback",))  # never plan blind
    deadline = t0 + inp.deadline_s
    prob = build_problem(inp)
    ls, sp_blocks = None, None
    priced = heater.priced(inp)

    def offsets(pr: DpProblem) -> tuple[DpSolution, int, bool]:
        return solve(pr, inp.caps_hint, lambda x: polish(pr, x, POLISH_PASSES, deadline), deadline)

    if two_zone(inp):  # v0.4: offsets and the lower setpoint jointly
        prob, sol, ls, sp_blocks, solves, truncated = solve_two_zone(prob, offsets, deadline)
    else:
        sol, solves, truncated = offsets(prob)
    if priced and heater.in_play(prob, sol.sim):  # v0.4.2: ρ and the DM shadow price from the plan itself
        sol, extra, tr2 = _heater_fixed_point(prob, sol, offsets, deadline)
        solves, truncated = solves + extra, truncated or tr2
    sol, heater0, warnings = dm_repair(prob, sol, inp.settings.dm_margin, deadline, priced)
    bumped = False
    if inp.settings.robust_check:
        sol, bumped = robustness_bump(prob, sol, priced)
    settled: SettleInfo | None = None
    if _may_settle(prob, sol, bumped, heater0, priced):  # v0.4.5: anti-wobble
        sol, settled = settle(prob, sol, lambda pr: offsets(pr)[0])
    caps_info: dict = {}
    caps = None
    if inp.heater is not None and inp.heater.plan_caps:  # v0.4.2: the heater's max power under the threshold
        caps, sim, caps_info = heater.plan_caps(prob, sol.sim, lambda c: _sim_caps(prob, sol, c))
        prob = replace(prob, heater_cap=caps)
        sol = DpSolution(offsets=sol.offsets, caps=sol.caps, sim=sim)
    elif heater.rule_active(inp.heater):  # v0.4.3 shadow / off: preview the caps the policy would plan
        base = prob.tariff.base_kw if prob.tariff is not None else np.zeros(prob.n)
        free = _sim_caps(prob, sol, np.full(prob.n, inp.heater.nominal_kw))  # type: ignore[union-attr]
        tr0 = free.trace
        caps = heater.cap_profile(prob, np.asarray(tr0.p_el) - np.asarray(tr0.heater_kw), base)
        caps_info = {"bind": heater.bind_slots(prob, free)}  # v0.4.4: what the guard checks in shadow too
    truncated = truncated or time.monotonic() > deadline
    base_sim = neutral_hold(prob)
    sat = heater.saturated(prob, sol.sim)
    if prob.quiet_lifted[0] and sol.offsets[0] > prob.base[0]:
        marker = Reason.FLOOR_PROTECT
    elif bumped:
        marker = Reason.ROBUSTNESS_BUMP
    elif heater0:
        marker = Reason.HEATER_AVOID
    elif priced and _heater_cheap_now(prob, sol):
        marker = Reason.HEATER_CHEAP
    elif (
        priced
        and bool(sat[prob.slots_of(0)].any())
        and sol.offsets[0] <= prob.base[0]
        and not (settled is not None and settled.kept)
    ):
        marker = Reason.SATURATED
    elif settled is not None and settled.kept:
        marker = Reason.SETTLED
    elif _tariff_binding(prob, sol):
        marker = Reason.TARIFF_CAP
    else:
        marker = None
    if inp.lower is None:
        lower = None
    elif ls is not None:
        lower = lower_plan(prob, ls, sp_blocks, ls.preview_sim or sol.sim)
    else:
        lower = hold_plan(inp, joint=False)
    hp = _heater_plan(prob, sol, caps, caps_info, marker == Reason.HEATER_CHEAP)
    return _result(prob, sol, base_sim, marker, solves, truncated, warnings, t0, lower, hp, sat, settled)


def _may_settle(prob: DpProblem, sol: DpSolution, bumped: bool, heater0: bool, priced: bool) -> bool:
    """v0.4.5: the plan's step now is a plain economic decision that may be settled: no floor lift, robustness
    bump, heater avoidance or deliberate heater run, and the indoor inside the comfort band and above the floor
    (else recover_below_band / ceiling_protect / floor_protect take precedence)."""
    inp = prob.inp
    if bumped or heater0 or bool(prob.quiet_lifted[0]):
        return False
    if priced and _heater_cheap_now(prob, sol):
        return False
    t, sigma = inp.t_in, max(0.0, inp.t_in_sigma)
    if not math.isfinite(t):
        return False
    return bool(prob.lower[0] <= t <= prob.upper[0] and t - sigma >= prob.floor[0])


def _sim_caps(prob: DpProblem, sol: DpSolution, caps: np.ndarray) -> SimCost:
    return simulate_policy(replace(prob, heater_cap=caps), sol.offsets, sol.caps)


def _heater_fixed_point(prob: DpProblem, sol: DpSolution, offsets, deadline: float
                        ) -> tuple[DpSolution, int, bool]:  # fmt: skip
    """Re-solve with ρ and λ from the last candidate's exact simulation (HEATER_PASSES times at most, while
    the deadline allows); keep the candidate the exact simulation prices lowest."""
    best, cur, solves, truncated = sol, sol, 0, False
    for _ in range(heater.HEATER_PASSES):
        if time.monotonic() > deadline - 0.05 * prob.inp.deadline_s:
            truncated = True
            break
        cand, s, tr = offsets(heater.refit(prob, cur.sim))
        solves += s
        truncated = truncated or tr
        cand = DpSolution(
            offsets=cand.offsets, caps=cand.caps, sim=simulate_policy(prob, cand.offsets, cand.caps)
        )
        if cand.cost < best.cost - heater.FIXED_POINT_MIN_GAIN * prob.p_ref:
            best = cand
        if np.array_equal(cand.offsets, cur.offsets):
            break
        cur = cand
    return best, solves, truncated


def _heater_cheap_now(prob: DpProblem, sol: DpSolution) -> bool:
    """The plan runs the heater in block 0 on purpose: the block is at or below the median price of the
    next 24 h (in a dear block the heater is never 'cheap', it is what is left)."""
    sl = prob.slots_of(0)
    sel = slice(sl.start, sl.stop)
    if float(np.max(sol.sim.trace.heater_kw[sel])) <= heater.HEATER_ON_KW:
        return False
    day = prob.drv.start < prob.inp.now + DAY_H * 3600
    return float(prob.price[sel].mean()) <= float(np.median(prob.price[day])) + 1e-9


def _heater_plan(prob: DpProblem, sol: DpSolution, caps: np.ndarray | None, info: dict,
                 cheap_now: bool) -> HeaterPlan | None:  # fmt: skip
    """The heater's part of the plan (None without DM data and without the heater output)."""
    inp = prob.inp
    if not heater.priced(inp) and inp.heater is None:
        return None
    tr, h = sol.sim.trace, prob.drv.h
    day = prob.drv.start < inp.now + DAY_H * 3600
    e = np.asarray(tr.heater_kw) * h
    p_day = prob.price[day]
    lo, hi = (np.percentile(p_day, 100 / 3), np.percentile(p_day, 200 / 3)) if day.any() else (0.0, 0.0)
    band = np.where(prob.price <= lo, 0, np.where(prob.price <= hi, 1, 2))
    by_band = tuple(float(e[day & (band == b)].sum()) for b in range(3))
    cap_now, cap_reason, runs = None, None, ()
    h_in = inp.heater
    if h_in is not None:
        cur = caps if caps is not None else np.full(prob.n, thermal_cap_now(inp))
        cap_now = float(cur[0])
        if caps is None:
            cap_reason = None
        elif heater.rule_kinds(prob)[0] == heater.RULE_FIXED and cap_now < h_in.nominal_kw - 1e-6:
            cap_reason = Reason.HEATER_CAP_FIXED  # v0.4.6: the fixed daytime cap
        elif cap_now < h_in.nominal_kw - 1e-6:
            cap_reason = Reason.HEATER_CAP_PEAK
        else:
            cap_reason = Reason.HEATER_CAP_RELEASE
        out, start = [], 0
        for j in range(1, prob.n + 1):
            if j == prob.n or abs(cur[j] - cur[start]) > 1e-6:
                out.append((int(max(prob.drv.start[start], inp.now)), int(prob.drv.start[j - 1]) + SLOT_S,
                            float(cur[start])))  # fmt: skip
                start = j
        runs = tuple(out)
    return HeaterPlan(
        kwh_24h=float(e[day].sum()), cost_24h=float((e * prob.price)[day].sum()), kwh_by_band=by_band,
        planned_now=cheap_now, cap_now=cap_now, cap_reason=cap_reason, caps=runs,
        peak_kw=info.get("peak"), peak_uncapped_kw=info.get("peak_uncapped"),
        threshold_kw=_threshold_now(prob) if h_in is not None else None, bind=tuple(info.get("bind") or ()),
        **_rule_report(prob),
    )  # fmt: skip


def _threshold_now(prob: DpProblem) -> float | None:
    """The property power threshold in force for the current slot (v0.4.3: no longer the horizon's minimum; in
    the day rule the allowance plus the house load); None when there is none (no tariff data, the night group
    uncapped, or v0.4.6's fixed daytime cap without an "Effekttak" ceiling)."""
    kinds = heater.rule_kinds(prob)
    if kinds[0] == heater.RULE_DAY:  # the property may reach the allowance plus the house load
        h = prob.inp.heater
        thr = float(heater.allowances(prob)[0] + heater.house_slots(prob)[0])
        if h is not None and h.ceiling_kw is not None and math.isfinite(h.ceiling_kw):
            thr = min(thr, float(h.ceiling_kw))
    else:
        thr = float(heater.slot_thresholds(prob)[0])
    return thr if math.isfinite(thr) else None


def _rule_report(prob: DpProblem) -> dict:
    """v0.4.3: the current slot's group, house load, day peak and allowance, and the allowance per interval."""
    h = prob.inp.heater
    if h is None:
        return {}
    group = h.groups[0] if h.groups else None
    out: dict = {"group": group}
    if not heater.rule_active(h):
        return out
    kinds = heater.rule_kinds(prob)
    allow = heater.allowances(prob)
    house = heater.house_slots(prob)
    out["uncapped"] = bool(kinds[0] == heater.RULE_NIGHT)
    out["fixed_kw"] = heater.fixed_cap(h)  # v0.4.6
    out["house_kw"] = float(house[0])
    day = [i for i, g in enumerate(h.groups[: prob.n]) if g == heater.DAY_GROUP and i < len(h.group_peaks)]
    peak = float(h.group_peaks[day[0]]) if day else math.nan
    out["day_peak_kw"] = peak if math.isfinite(peak) else None
    if kinds[0] == heater.RULE_DAY:
        out["allowance_kw"] = float(allow[0])
    runs, start = [], 0
    ids = heater._intervals(prob)
    for j in range(1, prob.n + 1):
        if j == prob.n or ids[j] != ids[start]:
            if math.isfinite(allow[start]):
                runs.append((int(max(prob.drv.start[start], prob.inp.now)), int(prob.drv.start[j - 1]) + SLOT_S,
                             round(float(allow[start]), 3)))  # fmt: skip
            start = j
    out["allowances"] = tuple(runs)
    return out


def _tariff_binding(prob: DpProblem, sol: DpSolution) -> bool:
    """The cap of block 0's interval is (nearly) reached by the plan."""
    t = prob.tariff
    if t is None or not sol.caps or t.group[0] < 0 or t.names[t.group[0]] not in sol.caps:
        return False
    g = int(t.group[0])
    sel = t.interval == t.interval[0]
    h = prob.drv.h[sel]
    load = t.weight[g] * ((t.peak_base[sel] + sol.sim.trace.p_el[sel]) * h).sum() / h.sum()
    return bool(load >= sol.caps[t.names[g]] - TARIFF_BIND_MARGIN)


def _result(prob: DpProblem, sol: DpSolution, base_sim: SimCost, marker: Reason | None, solves: int,
            truncated: bool, warnings: tuple[str, ...], t0: float, lower: LowerPlan | None = None,
            hp: HeaterPlan | None = None, sat: np.ndarray | None = None, settled: SettleInfo | None = None
            ) -> PlanResult:  # fmt: skip
    inp, sim = prob.inp, sol.sim
    tr, h = sim.trace, prob.drv.h
    starts = prob.drv.start
    blocks = []
    for k in range(prob.N):
        sl = prob.slots_of(k)
        sel = slice(sl.start, sl.stop)
        low: dict = {}
        if tr.t_low is not None and sim.sp is not None:
            low = {"setpoint_low": float(sim.sp[sl.start]), "t_low_end": float(tr.t_low[sl.stop - 1])}
        blocks.append(
            PlannedBlock(
                start=int(starts[sl.start]), end=int(starts[sl.stop - 1]) + SLOT_S, offset=int(sol.offsets[k]),
                base_offset=int(prob.base[k]), ts=float(tr.ts[sel].mean()), t_in_end=float(tr.T[sl.stop - 1]),
                t_in_min=float(tr.T[sel].min()), e_kwh=float((tr.p_el[sel] * h[sel]).sum()),
                heater_kwh=float((tr.heater_kw[sel] * h[sel]).sum()),
                dm_end=None if tr.dm is None else float(tr.dm[sl.stop - 1]), price=float(prob.price[sel].mean()),
                price_estimated=bool(prob.price_est[sel].any()), cost=float(sim.slot_money[sel].sum()),
                target=float(prob.target[sel].mean()), lower=float(prob.lower[sel].mean()),
                quiet=bool(prob.quiet[sel].any()), hw=bool((prob.hw[sel] >= 0.999).any()),
                reason=Reason.HOLD_TARGET, **low, **_heater_block(prob, sol, sel, sat), **_weather_block(prob, sel),
            )
        )  # fmt: skip
    prices = np.array([b.price for b in blocks])
    cheap, dear = np.percentile(prices, CHEAP_PCT), np.percentile(prices, DEAR_PCT)
    for k in range(1, prob.N):
        sl = prob.slots_of(k)
        b = blocks[k]
        lifted = Reason.FLOOR_PROTECT if prob.quiet_lifted[k] and b.offset > b.base_offset else None
        floor_hit = bool((tr.T[sl.start : sl.stop] < prob.floor[sl.start : sl.stop]).any())
        upper = float(prob.upper[sl.stop - 1])
        ramp = bool(prob.ramp[sl.start : sl.stop].any())
        st = inp.settings
        clamp = clamp_reason(b.base_offset, float(prob.neutral[k]), st.offset_min, st.offset_max)
        blocks[k] = replace(
            b, reason=block_reason(b, lifted, None, upper, floor_hit, b.hw, ramp, cheap, dear, clamp)
        )
    blocks[0] = replace(blocks[0], reason=marker or Reason.HOLD_TARGET)

    money24, stored24 = first_hours(sim, prob, DAY_H)
    bmoney24, bstored24 = first_hours(base_sim, prob, DAY_H)
    result = PlanResult(
        created=inp.now, tier=ControlTier.MPC, blocks=tuple(blocks),
        trajectory=tuple((int(t) + SLOT_S, float(v)) for t, v in zip(starts, tr.T, strict=True)),
        requested_offset=int(sol.offsets[0]), neutral_offset=float(prob.neutral[0]),
        authority=inp.settings.authority, reason=Reason.HOLD_TARGET, explanation="", explain_vars={},
        expected_cost=sim.money + sim.charge_expected + sim.terminal,
        baseline_cost=base_sim.money + base_sim.charge_expected + base_sim.terminal, comfort_cost=sim.comfort,
        tariff_cost=sim.charge_expected, expected_cost_24h=money24 + stored24 + sim.charge_expected,
        baseline_cost_24h=bmoney24 + bstored24 + base_sim.charge_expected,
        degree_hours_below=float((np.maximum(0.0, prob.lower - tr.T) * h).sum()),
        heater_kwh=float((tr.heater_kw * h).sum()), min_dm=None if tr.dm is None else float(tr.dm.min()),
        caps=dict(sol.caps), solves=solves, solve_ms=(time.monotonic() - t0) * 1000.0, truncated=truncated,
        warnings=warnings, lower=lower, heater=hp, settle=settled,
    )  # fmt: skip
    reason, text, values = explain(result, inp)
    blocks[0] = replace(blocks[0], reason=reason)
    return replace(result, blocks=tuple(blocks), reason=reason, explanation=text, explain_vars=values)


def _weather_block(prob: DpProblem, sel: slice) -> dict:
    """v0.4.4: the drivers the block was simulated with (time-weighted means over its slots)."""
    d = prob.drv
    h = d.h[sel]
    out = {}
    for name in ("t_out", "ghi", "wind"):
        v = np.asarray(getattr(d, name)[sel], dtype=float)
        ok = np.isfinite(v)
        out[name] = float((v[ok] * h[ok]).sum() / h[ok].sum()) if ok.any() and h[ok].sum() > 0 else None
    return out


def _heater_block(prob: DpProblem, sol: DpSolution, sel: slice, sat: np.ndarray | None) -> dict:
    """v0.4.2 block fields: heater cap, saturation and heater cost (only when they carry information)."""
    out: dict = {}
    tr = sol.sim.trace
    cost = float((np.asarray(tr.heater_kw[sel]) * prob.drv.h[sel] * prob.price[sel]).sum())
    if cost:
        out["heater_cost"] = cost
    if sat is not None and bool(sat[sel].any()):
        out["saturated"] = True
    if prob.inp.heater is not None:
        cap = prob.heater_cap[sel.start] if prob.heater_cap is not None else thermal_cap_now(prob.inp)
        out["heater_cap"] = float(cap)
    return out


# --- degraded results -------------------------------------------------------------------------------------


def _rule_base(inp: PlanInputs) -> tuple[int, float]:
    """(base, neutral) for the current slot from the curve, or the fallback offset if that is not usable."""
    s = inp.settings
    try:
        d = drivers(inp, 1)
        c = schedule_arrays(inp.comfort, int(d.start[0]), 1)
        natural, _ = _hw(inp, d, 1)
        neutral = _neutral(inp, d, c["target"], natural, slice(0, 1))
        if (inp.ts_now is None and inp.model.curve.prior_only) or not math.isfinite(neutral):
            raise ValueError("no usable supply")
    except (ValueError, IndexError, ZeroDivisionError):
        return s.fallback_offset, float(s.fallback_offset)
    return int(np.clip(round(neutral), s.offset_min, s.offset_max)), neutral


def _rule_result(inp: PlanInputs, t0: float, warnings: tuple[str, ...]) -> PlanResult:
    base, neutral = _rule_base(inp)
    indoor_known = math.isfinite(inp.t_in) and inp.t_in_sigma <= INDOOR_SIGMA_MAX
    offset, reason = rule_offset(inp, base, indoor_known, prices_known_h(inp))
    clamp = clamp_reason(base, neutral, inp.settings.offset_min, inp.settings.offset_max)
    if reason == Reason.HOLD_TARGET and clamp is not None and offset == base:
        reason = clamp
    return _single(inp, t0, ControlTier.RULE, offset, base, neutral, reason, warnings)


def _last_resort(inp: PlanInputs, t0: float) -> PlanResult:
    """Never lower the offset when even the rule policy failed."""
    s = inp.settings
    now = round(inp.offset_now) if math.isfinite(inp.offset_now) else s.fallback_offset
    offset = max(now, s.fallback_offset)
    return _single(inp, t0, ControlTier.RULE, offset, s.fallback_offset, float(s.fallback_offset),
                   Reason.SOLVER_FALLBACK, ("solver_fallback",))  # fmt: skip


def _single(inp: PlanInputs, t0: float, tier: ControlTier, offset: int, base: int, neutral: float,
            reason: Reason, warnings: tuple[str, ...]) -> PlanResult:  # fmt: skip
    slot0 = align_down(inp.now)
    i = (slot0 - inp.prices.start) // SLOT_S
    price = inp.prices.total[i] if 0 <= i < len(inp.prices.total) else inp.p_ref
    try:
        c = {k: float(v[0]) for k, v in schedule_arrays(inp.comfort, slot0, 1).items()}
    except (IndexError, ValueError):
        c = {"target": math.nan, "lower": math.nan, "quiet": 0.0}
    block = PlannedBlock(
        start=slot0, end=slot0 + SLOT_S, offset=offset, base_offset=base, ts=math.nan, t_in_end=inp.t_in,
        t_in_min=inp.t_in, e_kwh=0.0, heater_kwh=0.0, dm_end=inp.dm_now, price=float(price),
        price_estimated=False, cost=0.0, target=c["target"], lower=c["lower"], quiet=bool(c["quiet"]),
        hw=False, reason=reason,
    )  # fmt: skip
    result = PlanResult(
        created=inp.now, tier=tier, blocks=(block,), trajectory=(), requested_offset=offset,
        neutral_offset=neutral, authority=inp.settings.authority, reason=reason, explanation="",
        explain_vars={}, expected_cost=0.0, baseline_cost=0.0, comfort_cost=0.0, tariff_cost=0.0,
        expected_cost_24h=0.0, baseline_cost_24h=0.0, degree_hours_below=0.0, heater_kwh=0.0,
        min_dm=inp.dm_now, caps={}, solves=0, solve_ms=(time.monotonic() - t0) * 1000.0, truncated=False,
        warnings=warnings, lower=_safe_hold(inp),
    )  # fmt: skip
    try:
        values = explain_vars(result, inp, reason, np.array([block.price]))
        text = render(reason, values)
    except Exception:  # noqa: BLE001
        values, text = {"reason": str(reason)}, str(reason)
    return replace(result, explanation=text, explain_vars=values)


def _safe_hold(inp: PlanInputs) -> LowerPlan | None:
    """The lower zone's hold plan on a degraded result; never raises."""
    try:
        return hold_plan(inp, joint=two_zone(inp))
    except Exception:  # noqa: BLE001
        return None

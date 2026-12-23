"""Cost accounting shared by the DP, polish and baseline; neutral-hold counterfactual and savings."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .comfort import schedule_arrays
from .defaults import (
    HEATER_EPS,
    SIGMA_MARGIN_MAX,
    TARIFF_M,
    W_ABOVE,
    W_BAND_LIN,
    W_BAND_SQ,
    W_FLOOR,
    W_LOW_MEAN,
    W_TRACK_ABOVE,
    W_TRACK_BELOW,
)
from .heatpump import heat_kw_per_k
from .thermal import SimTrace, simulate
from .types import HOUR_S, SLOT_S, PlanInputs
from .zones import slab_steady

if TYPE_CHECKING:
    from .optimizer import DpProblem

BIG = 1e12  # "infinite" cost that keeps the arithmetic finite
type Arr = np.ndarray | float


def comfort_cost(
    T: Arr, target: Arr, lower_eff: Arr, upper: Arr, floor: Arr, flex: float, p_ref: float, h: Arr
) -> Arr:
    """Comfort cost of the temperature after a slot; the floor term is never scaled by `flex`."""
    x_t = T - target
    x_b = np.maximum(0.0, lower_eff - T)
    x_u = np.maximum(0.0, T - upper)
    x_f = np.maximum(0.0, floor - T)
    track = np.where(x_t < 0, W_TRACK_BELOW, W_TRACK_ABOVE) * x_t * x_t
    soft = track + W_BAND_SQ * x_b * x_b + W_BAND_LIN * x_b + W_ABOVE * x_u * x_u
    return p_ref * h * (flex * soft + W_FLOOR * x_f)


def power_cost(price: Arr, p_hp: Arr, heat_kw: Arr, rho: Arr, h: Arr) -> Arr:
    """Energy at the slot price: compressor + hot water, plus the deficit heat at ρ + ε·(1 − ρ)."""
    return price * h * (p_hp + heat_kw * (rho + HEATER_EPS * (1.0 - rho)))


def terminal_value(prob: DpProblem, T: Arr) -> Arr:
    """V_N(T) = −p_term·E_K·(clip(T, floor_N, upper_N) − target_N)."""
    j = prob.n - 1
    return -prob.p_term * prob.e_k * (np.clip(T, prob.floor[j], prob.upper[j]) - prob.target[j])


@dataclass(frozen=True, slots=True, eq=False)
class SimCost:
    """Exact simulation of one plan with its cost split; `total` is the optimisation objective."""

    offsets: np.ndarray  # (N,) per block
    total: float
    energy: float
    heater: float
    comfort: float
    switch: float
    block: float  # authority window + quiet cap
    wall: float  # tariff soft wall for the caps used
    terminal: float
    charge: float  # expected tariff charge increment Σ rate·max(0, P̂ − F)/N
    peaks: dict[str, float]  # group -> predicted weighted interval peak
    slot_money: np.ndarray  # (n,) price × electric energy per slot (heater included)
    trace: SimTrace
    charge_expected: float = 0.0  # the charge on the expected base load (without the peak-forecast risk)
    comfort_low: float = 0.0  # v0.4: the lower zone's comfort cost (in `total`)
    terminal_low: float = 0.0  # v0.4: value of the heat stored in the lower zone at the end (in `total`)
    sp: np.ndarray | None = None  # v0.4: the lower setpoint per slot this cost was simulated with
    dm_term: float = 0.0  # v0.4.2: heater cost of the DM deficit left at the horizon end (in `total`)
    # v0.4.7: −Σ warm·h·min(T − target, 0), the value of warmth given back (in `total`, not in `comfort`)
    warm: float = 0.0

    @property
    def money(self) -> float:
        return float(self.slot_money.sum())

    @property
    def economic(self) -> float:
        """Objective without the wall but with the expected charge: compares tariff candidates."""
        return self.total - self.wall + self.charge


def simulate_policy(
    prob: DpProblem, offsets_per_block: np.ndarray, caps: Mapping[str, float] | None, hold: bool = True
) -> SimCost:
    """Exact cost of one block plan from the current estimate (thermal.simulate incl. DM and heater).

    `hold=False` prices the switches without the no-raise rule (the neutral baseline follows the base)."""
    return simulate_batch(prob, np.atleast_2d(offsets_per_block), caps, hold)[0]


def simulate_batch(
    prob: DpProblem,
    plans: np.ndarray,
    caps: Mapping[str, float] | None,
    hold: bool = True,
    sp: np.ndarray | None = None,
) -> list[SimCost]:
    """`simulate_policy` for a batch of plans (m, N) in one simulation pass.

    v0.4 two-zone: `sp` gives the lower setpoint per slot ((n,) or (m, n)); default the problem's own."""
    plans = np.asarray(plans, dtype=np.int64)
    m = plans.shape[0]
    inp = prob.inp
    sp_used = prob.lower_sp if sp is None else sp
    if sp_used is not None:
        sp_used = np.broadcast_to(np.asarray(sp_used, dtype=float), (m, prob.n))
    tr = simulate(
        np.full(m, inp.t_in),
        plans[:, prob.slot_block].astype(float),
        inp,
        prob.hw,
        lower_sp=sp_used,
        heater_cap=prob.heater_cap,
    )
    h = prob.drv.h
    ke = heat_kw_per_k(inp.model.elec)
    heat = ke * tr.deficit
    p_hp = tr.p_el - tr.heater_kw
    energy = prob.price * h * p_hp
    heater = power_cost(prob.price, 0.0, heat, tr.rho, h)
    comfort = comfort_cost(
        tr.T, prob.target, prob.lower_eff, prob.upper, prob.floor, prob.flex, prob.p_ref, h
    )
    warm = np.zeros(m)
    if prob.warm is not None:
        x = tr.T - prob.target
        warm = -(prob.warm * h * (np.minimum(x, 0.0) if prob.warm_below_only else x)).sum(axis=-1)
    idx = plans - prob.actions[0]
    prev = np.concatenate([np.full((m, 1), prob.A), idx[:, :-1]], axis=1)
    switch = prob.switch_costs(prev, idx, hold).sum(axis=1)
    block = prob.block_cost[np.arange(prob.N), idx].sum(axis=1)
    term = terminal_value(prob, tr.T[:, -1])
    walls, charges, peaks, expected = _tariff(prob, tr.p_el, caps)
    c_low, t_low = lower_costs(prob, tr)
    dm_t = dm_terminal(prob, tr)
    out = []
    for i in range(m):
        parts = (energy[i].sum(), heater[i].sum(), comfort[i].sum(), switch[i], block[i], walls[i], term[i],
                 c_low[i], t_low[i], dm_t[i], warm[i])  # fmt: skip
        out.append(
            SimCost(
                offsets=plans[i],
                total=float(sum(parts)),
                energy=float(parts[0]),
                heater=float(parts[1]),
                comfort=float(parts[2]),
                switch=float(parts[3]),
                block=float(parts[4]),
                wall=float(parts[5]),
                terminal=float(parts[6]),
                charge=float(charges[i]),
                peaks={k: float(v[i]) for k, v in peaks.items()},
                slot_money=prob.price * h * tr.p_el[i],
                trace=_row(tr, i),
                charge_expected=float(expected[i]),
                comfort_low=float(c_low[i]),
                terminal_low=float(t_low[i]),
                sp=None if sp_used is None else sp_used[i],
                dm_term=float(dm_t[i]),
                warm=float(warm[i]),
            )
        )
    return out


def dm_terminal(prob: DpProblem, tr: SimTrace) -> np.ndarray:
    """v0.4.2: per plan, the heater energy a degree-minute deficit left at the horizon end still costs.

    Below heater_start + hysteresis the heater keeps running until DM has recovered (at k_rec per hour), at
    the power of its DM step; that heat comes at COP 1 instead of the compressor's, so the loss is
    (1 − 1/cop_ref) of it, valued at p_term. Zero without DM data or while the end DM is above that level,
    so a plan cannot push a heater run past the horizon for free."""
    m = tr.T.shape[0] if tr.T.ndim == 2 else 1
    dmp = prob.inp.model.dm
    if tr.dm is None or not dmp.enabled:
        return np.zeros(m)
    end = np.atleast_2d(tr.dm)[:, -1]
    stop = dmp.heater_start + dmp.heater_hyst
    below = np.maximum(stop - end, 0.0)
    if not below.any():
        return np.zeros(m)
    from .heatpump import heater_kw

    kw, _ = heater_kw(np.minimum(end, dmp.heater_start), np.ones(m, dtype=bool), dmp)
    hours = below / max(dmp.k_rec, 1e-6)
    cop = prob.inp.model.elec.cop_ref or 3.0
    return prob.p_term * np.asarray(kw) * hours * max(0.0, 1.0 - 1.0 / cop)


def _row(tr: SimTrace, i: int) -> SimTrace:
    def pick(a: np.ndarray | None) -> np.ndarray | None:
        return None if a is None else a[i]

    return SimTrace(
        T=tr.T[i], ts=tr.ts[i], p_el=tr.p_el[i], heater_kw=tr.heater_kw[i],
        dm=pick(tr.dm), u_eff=tr.u_eff[i], deficit=tr.deficit[i], rho=tr.rho[i],
        t_low=pick(tr.t_low), t_slab=pick(tr.t_slab), q_low=pick(tr.q_low),
    )  # fmt: skip


LOWER_SLAB_TERM_K = 2.0  # the stored-heat value counts at most this slab deviation (K)


def lower_comfort_arrays(prob: DpProblem) -> tuple[float, float, float, float]:
    """(target, lower_eff, upper, floor) of the lower zone; lower_eff carries the estimate's σ margin."""
    lz = prob.inp.lower
    assert lz is not None
    margin = min(SIGMA_MARGIN_MAX, max(lz.t_low_sigma, 0.0)) if math.isfinite(lz.t_low_sigma) else 0.0
    return lz.target, lz.target - lz.band_below + margin, lz.target + lz.band_above, lz.floor


def lower_costs(prob: DpProblem, tr: SimTrace) -> tuple[np.ndarray, np.ndarray]:
    """Per plan: the lower zone's comfort cost and the value of its stored heat at the end (two-zone only).

    Stored heat: −p_term·(c_slab·ΔT_slab + c_room·ΔT_room)/cop_ref against the steady state that holds the
    lower target, the room clipped to [floor, upper] and the slab to ±LOWER_SLAB_TERM_K (as the upper
    zone's terminal value, so the plan neither empties the slab at the horizon nor charges it for nothing)."""
    m = tr.T.shape[0] if tr.T.ndim == 2 else 1
    p = prob.inp.model.lower
    if tr.t_low is None or prob.inp.lower is None or p is None:
        return np.zeros(m), np.zeros(m)
    t_low = np.atleast_2d(tr.t_low)
    slab = np.atleast_2d(tr.t_slab)
    target, lower_eff, upper, floor = lower_comfort_arrays(prob)
    h = prob.drv.h
    c = comfort_cost(t_low, target, lower_eff, upper, floor, prob.flex, prob.p_ref, h).sum(axis=1)
    # one-sided anchor on the 24-h mean: the setpoint may shift heat in time, not cool the zone on average
    day = prob.drv.start < prob.inp.now + 86400
    mean = (t_low[:, day] * h[day]).sum(axis=1) / max(float(h[day].sum()), 1e-9)
    c = c + W_LOW_MEAN * prob.flex * prob.p_ref * float(h[day].sum()) * np.maximum(0.0, target - mean) ** 2
    j = prob.n - 1
    t_up_end = np.atleast_2d(tr.T)[:, j]
    ref = np.array([slab_steady(target, float(prob.drv.t_out[j]), float(u), p) for u in t_up_end])
    stored = p.c_slab * np.clip(slab[:, j] - ref, -LOWER_SLAB_TERM_K, LOWER_SLAB_TERM_K)
    stored = stored + p.c_room * (np.clip(t_low[:, j], floor, upper) - target)
    cop = prob.inp.model.elec.cop_ref or 3.0
    return c, -prob.p_term * stored / cop


def _tariff(prob: DpProblem, p_el: np.ndarray, caps: Mapping[str, float] | None
            ) -> tuple[np.ndarray, np.ndarray, dict[str, np.ndarray], np.ndarray]:  # fmt: skip
    """Per plan: soft-wall cost for `caps`, charge and predicted peak per group (interval means), all with the
    peak-forecast risk, and the charge on the expected base load alone (for reporting)."""
    m = p_el.shape[0]
    t = prob.tariff
    if t is None:
        return np.zeros(m), np.zeros(m), {}, np.zeros(m)
    h = prob.drv.h
    starts = np.flatnonzero(np.diff(t.interval, prepend=t.interval[0] - 1))
    hsum = np.add.reduceat(h, starts)
    p_mean = np.add.reduceat(p_el * h, starts, axis=1) / hsum
    base = np.add.reduceat(t.peak_base * h, starts) / hsum
    base_exp = np.add.reduceat(t.base_kw * h, starts) / hsum
    grp = t.group[starts]
    walls, charges, peaks, expected = np.zeros(m), np.zeros(m), {}, np.zeros(m)
    for gi, name in enumerate(t.names):
        sel = grp == gi
        if not sel.any():
            continue
        load = t.weight[gi] * (base[sel] + p_mean[:, sel])
        peak = load.max(axis=1)
        peaks[name] = peak
        charges += t.rate[gi] * np.maximum(0.0, peak - t.free[gi]) / t.top_n[gi]
        peak_exp = (t.weight[gi] * (base_exp[sel] + p_mean[:, sel])).max(axis=1)
        expected += t.rate[gi] * np.maximum(0.0, peak_exp - t.free[gi]) / t.top_n[gi]
        if caps is not None and name in caps:
            walls += TARIFF_M * prob.p_ref * (np.maximum(0.0, load - caps[name]) * hsum[sel]).sum(axis=1)
    return walls, charges, peaks, expected


def neutral_hold(prob: DpProblem) -> SimCost:
    """Baseline: the base offset per block (and in two-zone the lower target held), no price term."""
    sp = None if prob.lower_sp is None or prob.inp.lower is None else np.full(prob.n, prob.inp.lower.target)
    return simulate_batch(prob, np.atleast_2d(prob.base), None, hold=False, sp=sp)[0]


def first_hours(sim: SimCost, prob: DpProblem, hours: float) -> tuple[float, float]:
    """(money, stored-heat value) over the first `hours`: the stored part is −p_term·E_K·(T − target) at the end."""
    end = prob.inp.now + hours * HOUR_S
    starts = prob.drv.start
    k = int(np.searchsorted(starts + SLOT_S, end, side="left"))
    k = min(max(k, 0), prob.n - 1)
    money = float(sim.slot_money[: k + 1].sum())
    stored = -prob.p_term * prob.e_k * (float(sim.trace.T[k]) - float(prob.target[k]))
    return money, stored


def quarter_savings(inp: PlanInputs, plan_offset: float, base_offset: float, measured_kwh: float | None,
                    tariff_increment: float = 0.0) -> dict[str, float]:  # fmt: skip
    """Savings of one finished quarter from the PlanInputs at its start.

    `plan_vs_baseline` = simulated baseline cost − simulated cost of the offset that was in force;
    `actual_vs_baseline` = simulated baseline cost − measured kWh × price − tariff increment (None → 0);
    `kh_below_baseline` = simulated baseline K·h below the lower band.
    """
    hw = np.asarray(inp.hw_share[:1] or (0.0,), dtype=float)
    tr = simulate(np.full(2, inp.t_in), np.array([[plan_offset], [base_offset]]), inp, hw)
    h = (SLOT_S - inp.now % SLOT_S) / HOUR_S
    slot0 = inp.now - inp.now % SLOT_S
    i = (slot0 - inp.prices.start) // SLOT_S
    price = inp.prices.total[i] if 0 <= i < len(inp.prices.total) else inp.p_ref
    plan_cost, base_cost = (float(price * tr.p_el[r, 0] * h) for r in (0, 1))
    lower = float(schedule_arrays(inp.comfort, slot0, 1)["lower"][0])
    actual = base_cost - (price * measured_kwh if measured_kwh is not None else 0.0) - tariff_increment
    return {
        "plan_vs_baseline": base_cost - plan_cost,
        "actual_vs_baseline": actual if measured_kwh is not None else 0.0,
        "kh_below_baseline": max(0.0, lower - float(tr.T[1, 0])) * h,
    }

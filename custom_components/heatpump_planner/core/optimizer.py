"""Dynamic programme over indoor temperature × previous offset, tariff cap sweep, exact forward pass."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import numpy as np

from .baseline import BIG, SimCost, comfort_cost, power_cost, simulate_policy, terminal_value
from .defaults import TARIFF_BIND_MARGIN, TARIFF_CAP_STEPS, TARIFF_M, TEMP_GRID_K, W_FLOOR
from .heatpump import heat_kw_per_k, hp_kw
from .thermal import SlotDrivers, lower_cap, step_exact
from .types import PlanInputs

GRID_MARGIN_K = 1.5  # grid reaches this far below the lowest floor and above the highest upper band
GRID_T0_K = 2.0  # ... and this far around the start temperature


@dataclass(frozen=True, slots=True, eq=False)
class TariffArrays:
    """Tariff context as arrays over the planning slots; group −1 = outside every billed group."""

    names: tuple[str, ...]
    group: np.ndarray  # (n,) int
    interval: np.ndarray  # (n,) interval id (epoch // interval_s)
    base_kw: np.ndarray  # (n,)
    free: np.ndarray  # (G,) free level F_g (weighted kW)
    rate: np.ndarray
    top_n: np.ndarray
    weight: np.ndarray
    # v0.3: peak-forecast risk per slot (likely hot water, heater). Walls, the cap sweep and the charge that
    # compares candidates see base_kw + risk_kw; the reported charge uses base_kw alone.
    risk_kw: np.ndarray | None = None

    @property
    def peak_base(self) -> np.ndarray:
        return self.base_kw if self.risk_kw is None else self.base_kw + self.risk_kw


@dataclass(frozen=True, slots=True, eq=False)
class DpProblem:
    """Everything the DP, polish and baseline need, per 15-min slot (n) and decision block (N)."""

    inp: PlanInputs
    drv: SlotDrivers
    hw: np.ndarray  # (n,) hot-water share incl. planned boosts
    slot_block: np.ndarray  # (n,) block index of each slot
    block_lo: np.ndarray  # (N,) first slot of each block
    actions: np.ndarray  # (A,) contiguous integer offsets
    start: int  # offset in force now (the DP start row)
    base: np.ndarray  # (N,) base offsets
    neutral: np.ndarray  # (N,) continuous neutral offsets
    ts: np.ndarray  # (n, A) predicted supply per action
    rho: np.ndarray  # (n,) heater share of a deficit (from the DM reference plan)
    price: np.ndarray  # (n,)
    price_est: np.ndarray  # (n,) bool
    target: np.ndarray
    lower: np.ndarray
    lower_eff: np.ndarray  # lower + estimator/lead margin
    upper: np.ndarray
    floor: np.ndarray
    quiet: np.ndarray  # (n,) bool
    ramp: np.ndarray  # (n,) bool
    block_cost: np.ndarray  # (N, A) window + quiet cap; BIG where excluded
    quiet_lifted: np.ndarray  # (N,) bool: quiet cap lifted after a pessimistic floor breach
    sw: np.ndarray  # (A + 1, A) switch cost from previous action (row A = current value); BIG beyond limits
    p_ref: float
    flex: float
    p_term: float
    e_k: float  # kWh_el per K stored
    tariff: TariffArrays | None
    grid_step: float = TEMP_GRID_K
    # (N,) bool: no increase into this block (hot water expected/running, or DM within one hot-water cycle
    # of heater_start); None = no such block. `sw_hold` is `sw` with every increase excluded.
    no_raise: np.ndarray | None = None
    sw_hold: np.ndarray | None = None
    # v0.4 two-zone (None = single zone): the incumbent lower setpoint per slot, and from a reference joint
    # simulation the slab's heat (kW) and the lower room temperature (slot mean) the DP holds per slot
    lower_sp: np.ndarray | None = None
    low_q: np.ndarray | None = None
    low_t: np.ndarray | None = None
    # v0.4.2: the heater's max power per slot (None = the cap in force), and the DP's shadow price of a
    # capacity shortfall the heater does not cover (currency per K·h): the heater energy that degree-minute
    # deficit will cost later, at the price of the heater run it feeds (None = 0, the v0.4.1 DP)
    heater_cap: np.ndarray | None = None
    dm_lambda: np.ndarray | None = None
    # v0.4.7: (n,) the value per K·h of the house below the target (currency; W_WARM): the steady-state
    # saving of a colder house given back, so the plan aims at the target (None = 0, v0.4.6)
    warm: np.ndarray | None = None
    warm_below_only: bool = True  # the value only below the target (WARM_BELOW_ONLY)

    @property
    def n(self) -> int:
        return len(self.price)

    @property
    def N(self) -> int:
        return len(self.block_lo)

    @property
    def A(self) -> int:
        return len(self.actions)

    def slots_of(self, k: int) -> range:
        return range(int(self.block_lo[k]), int(self.block_lo[k + 1]) if k + 1 < self.N else self.n)

    def sw_at(self, k: int) -> np.ndarray:
        """Switch costs into block k: `sw`, or `sw_hold` in a no-raise block."""
        if self.no_raise is not None and self.sw_hold is not None and self.no_raise[k]:
            return self.sw_hold
        return self.sw

    def switch_costs(self, prev: np.ndarray, idx: np.ndarray, hold: bool = True) -> np.ndarray:
        """Switch cost per block for (m, N) previous/next action indices; `hold=False` ignores no-raise."""
        out = self.sw[prev, idx]
        if hold and self.no_raise is not None and self.sw_hold is not None and self.no_raise.any():
            out = np.where(self.no_raise, self.sw_hold[prev, idx], out)
        return out

    def feasible(self, offsets: np.ndarray, hold: bool = True) -> bool:
        """Every offset in the action set, not excluded, and every transition within the rate limits
        (and, with `hold`, no increase into a no-raise block)."""
        idx = np.asarray(offsets, dtype=np.int64) - self.actions[0]
        if idx.min() < 0 or idx.max() >= self.A:
            return False
        prev = np.concatenate([[self.A], idx[:-1]])
        return bool(
            np.all(self.switch_costs(prev, idx, hold) < BIG / 2)
            and np.all(self.block_cost[np.arange(self.N), idx] < BIG / 2)
        )


@dataclass(frozen=True, slots=True, eq=False)
class DpSolution:
    offsets: np.ndarray  # (N,) per block
    caps: dict[str, float]
    sim: SimCost  # exact evaluation with `caps`

    @property
    def cost(self) -> float:
        return self.sim.total


def _block_stage(prob: DpProblem, k: int, T: np.ndarray, caps: Mapping[str, float] | None
                 ) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """Exact cost of block k for every action from start temperatures T (A, m); returns (cost, T_end)."""
    d, inp = prob.drv, prob.inp
    elec, house = inp.model.elec, inp.model.house
    ke = heat_kw_per_k(elec)
    stage = np.zeros(T.shape)
    t = prob.tariff
    walled = t is not None and caps
    acc_p = acc_h = 0.0
    acc_base = 0.0
    slots = prob.slots_of(k)
    two = prob.low_q is not None and prob.low_t is not None
    for j in slots:
        ts = prob.ts[j][:, None]
        t_adj, u_cap = d.t_adj, d.u_cap[j]
        if two:  # v0.4: the slab's reference heat takes capacity and runs through the COP at each action's Ts
            t_adj = float(prob.low_t[j])
            u_cap = float(lower_cap(u_cap, np.array(prob.low_q[j]), ke, prob.hw[j]))
        T1, u_eff, dl = step_exact(
            T,
            d.t_out[j],
            ts,
            d.ghi[j],
            d.wind[j],
            t_adj,
            prob.hw[j],
            u_cap,
            prob.rho[j],
            house,
            d.h[j],
        )
        u_all = u_eff + prob.low_q[j] / ke if two else u_eff
        p_hp = hp_kw(u_all, ts, d.t_out[j], prob.hw[j], d.u_cap_load[j], elec)
        heat = ke * dl
        stage += power_cost(prob.price[j], p_hp, heat, prob.rho[j], d.h[j])
        if prob.dm_lambda is not None and prob.dm_lambda[j] > 0:
            stage += prob.dm_lambda[j] * (1.0 - prob.rho[j]) * dl * d.h[j]
        stage += comfort_cost(
            T1, prob.target[j], prob.lower_eff[j], prob.upper[j], prob.floor[j], prob.flex, prob.p_ref, d.h[j]
        )
        if prob.warm is not None:
            x = T1 - prob.target[j]
            stage -= prob.warm[j] * d.h[j] * (np.minimum(x, 0.0) if prob.warm_below_only else x)
        if walled:
            acc_p = acc_p + (p_hp + prob.rho[j] * heat) * d.h[j]
            acc_h += d.h[j]
            acc_base += t.peak_base[j] * d.h[j]
            if j + 1 == slots.stop or t.interval[j + 1] != t.interval[j]:
                g = int(t.group[j])
                if g >= 0 and t.names[g] in caps:
                    load = t.weight[g] * (acc_base + acc_p) / acc_h
                    stage += TARIFF_M * prob.p_ref * np.maximum(0.0, load - caps[t.names[g]]) * acc_h
                acc_p = acc_h = acc_base = 0.0
        T = T1
    return stage, T


def _grid(prob: DpProblem) -> np.ndarray:
    t0 = prob.inp.t_in
    lo = min(float(prob.floor.min()) - GRID_MARGIN_K, t0 - GRID_T0_K)
    hi = max(float(prob.upper.max()) + GRID_MARGIN_K, t0 + GRID_T0_K)
    n = int(np.ceil((hi - lo) / prob.grid_step)) + 1
    return lo + prob.grid_step * np.arange(n)


def _interp_rows(V: np.ndarray, g0: float, step: float, T: np.ndarray, p_ref: float) -> np.ndarray:
    """V[a](T[a, :]) by linear interpolation on the grid; clamped ends plus a floor-rate penalty outside."""
    n = V.shape[1]
    x = (T - g0) / step
    i0 = np.clip(np.floor(x).astype(np.int64), 0, n - 2)
    f = np.clip(x - i0, 0.0, 1.0)
    v0 = np.take_along_axis(V, i0, axis=1)
    v1 = np.take_along_axis(V, i0 + 1, axis=1)
    outside = np.maximum(0.0, -x) + np.maximum(0.0, x - (n - 1))
    return v0 + f * (v1 - v0) + W_FLOOR * p_ref * outside * step


def solve_dp(prob: DpProblem, caps: Mapping[str, float] | None) -> DpSolution:
    """Backward DP on the temperature grid, then an exact forward pass from the continuous start temperature."""
    G = _grid(prob)
    A, N = prob.A, prob.N
    TG = np.broadcast_to(G, (A, len(G)))
    values: list[np.ndarray | None] = [None] * (N + 1)
    values[N] = np.broadcast_to(terminal_value(prob, G), (A, len(G)))
    for k in range(N - 1, 0, -1):
        stage, T_end = _block_stage(prob, k, TG, caps)
        W = stage + _interp_rows(values[k + 1], G[0], prob.grid_step, T_end, prob.p_ref)
        W = W + prob.block_cost[k][:, None]
        values[k] = np.min(prob.sw_at(k)[:A, :, None] + W[None, :, :], axis=1)
    offsets = _forward(prob, values, G, caps)
    caps_used = dict(caps or {})
    return DpSolution(offsets=offsets, caps=caps_used, sim=simulate_policy(prob, offsets, caps_used))


def _forward(prob: DpProblem, values: list, G: np.ndarray, caps: Mapping[str, float] | None) -> np.ndarray:
    """At each block evaluate every action exactly from the true temperature plus interpolated V_{k+1}."""
    T, row = prob.inp.t_in, prob.A
    out = np.empty(prob.N, dtype=np.int64)
    for k in range(prob.N):
        stage, T_end = _block_stage(prob, k, np.full((prob.A, 1), T), caps)
        cont = _interp_rows(values[k + 1], G[0], prob.grid_step, T_end, prob.p_ref)
        tot = prob.sw_at(k)[row] + prob.block_cost[k] + (stage + cont)[:, 0]
        a = int(np.argmin(tot))
        out[k], T, row = prob.actions[a], float(T_end[a, 0]), a
    return out


def dp_model_cost(prob: DpProblem, offsets: np.ndarray, caps: Mapping[str, float] | None) -> float:
    """Cost of a block plan under the DP's own model (risk ρ, block-part walls): the brute-force reference."""
    T, row, total = prob.inp.t_in, prob.A, 0.0
    for k, o in enumerate(np.asarray(offsets, dtype=np.int64)):
        a = int(o - prob.actions[0])
        stage, T_end = _block_stage(prob, k, np.full((prob.A, 1), T), caps)
        total += prob.sw_at(k)[row, a] + prob.block_cost[k, a] + stage[a, 0]
        T, row = float(T_end[a, 0]), a
    return total + float(terminal_value(prob, T))


def solve(prob: DpProblem, caps_hint: Mapping[str, float] | None, refine: Callable[[DpSolution], DpSolution],
          deadline: float) -> tuple[DpSolution, int, bool]:  # fmt: skip
    """DP + `refine` (polish), with the tariff cap sweep; returns (solution, solves, truncated).

    One solve without walls; if a group's predicted peak comes within TARIFF_BIND_MARGIN of its free level,
    coordinate descent over the binding groups tries caps F + step (one DP + refine each) and keeps the
    candidate with the lowest objective-plus-expected-charge. `caps_hint` skips the sweep (cap reuse).
    """
    t = prob.tariff
    if t is None or caps_hint is not None:
        caps = {k: v for k, v in (caps_hint or {}).items() if t is not None and k in t.names}
        return refine(solve_dp(prob, caps or None)), 1, False
    best = refine(solve_dp(prob, None))
    solves, truncated = 1, False
    caps: dict[str, float] = {}
    for gi, name in enumerate(t.names):
        peak = best.sim.peaks.get(name)
        if peak is None or peak <= t.free[gi] - TARIFF_BIND_MARGIN:
            continue
        for step in TARIFF_CAP_STEPS:
            cap = float(t.free[gi] + step)
            if cap >= peak:
                break
            if time.monotonic() > deadline:
                truncated = True
                break
            cand = refine(solve_dp(prob, {**caps, name: cap}))
            solves += 1
            if cand.sim.economic < best.sim.economic:
                best = cand
        caps = dict(best.caps)
    return best, solves, truncated

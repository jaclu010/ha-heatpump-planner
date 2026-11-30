"""Cost accounting shared by the DP, polish and baseline; neutral-hold counterfactual and savings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .comfort import schedule_arrays
from .defaults import (
    HEATER_EPS,
    TARIFF_M,
    W_ABOVE,
    W_BAND_LIN,
    W_BAND_SQ,
    W_FLOOR,
    W_TRACK_ABOVE,
    W_TRACK_BELOW,
)
from .heatpump import heat_kw_per_k
from .thermal import SimTrace, simulate
from .types import HOUR_S, SLOT_S, PlanInputs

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
    prob: DpProblem, plans: np.ndarray, caps: Mapping[str, float] | None, hold: bool = True
) -> list[SimCost]:
    """`simulate_policy` for a batch of plans (m, N) in one simulation pass."""
    plans = np.asarray(plans, dtype=np.int64)
    m = plans.shape[0]
    inp = prob.inp
    tr = simulate(np.full(m, inp.t_in), plans[:, prob.slot_block].astype(float), inp, prob.hw)
    h = prob.drv.h
    ke = heat_kw_per_k(inp.model.elec)
    heat = ke * tr.deficit
    p_hp = tr.p_el - tr.heater_kw
    energy = prob.price * h * p_hp
    heater = power_cost(prob.price, 0.0, heat, tr.rho, h)
    comfort = comfort_cost(
        tr.T, prob.target, prob.lower_eff, prob.upper, prob.floor, prob.flex, prob.p_ref, h
    )
    idx = plans - prob.actions[0]
    prev = np.concatenate([np.full((m, 1), prob.A), idx[:, :-1]], axis=1)
    switch = prob.switch_costs(prev, idx, hold).sum(axis=1)
    block = prob.block_cost[np.arange(prob.N), idx].sum(axis=1)
    term = terminal_value(prob, tr.T[:, -1])
    walls, charges, peaks, expected = _tariff(prob, tr.p_el, caps)
    out = []
    for i in range(m):
        parts = (energy[i].sum(), heater[i].sum(), comfort[i].sum(), switch[i], block[i], walls[i], term[i])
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
            )
        )
    return out


def _row(tr: SimTrace, i: int) -> SimTrace:
    return SimTrace(
        T=tr.T[i], ts=tr.ts[i], p_el=tr.p_el[i], heater_kw=tr.heater_kw[i],
        dm=None if tr.dm is None else tr.dm[i], u_eff=tr.u_eff[i], deficit=tr.deficit[i], rho=tr.rho[i],
    )  # fmt: skip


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
    """Baseline: the base offset per block, no price term, same model and inputs."""
    return simulate_policy(prob, prob.base, None, hold=False)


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

"""1R1C house model with compressor capacity and heater share: exact step, neutral u, simulation."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

import numpy as np

from . import zones
from .curve import bias_now, lowpass, supply
from .defaults import PESSIMISTIC, UCAP_HEADROOM
from .heatpump import dm_step, elec_kw, heat_kw_per_k, heater_kw, heater_risk, hp_kw, u_cap_at
from .timegrid import align_down, interp_linear, local_parts
from .types import HOUR_S, SLOT_S, ElecParams, HouseParams, LowerZoneParams, PlanInputs

HEATER_ON_KW = 0.05  # a measured heater power above this counts as on


@dataclass(frozen=True, slots=True, eq=False)
class SimTrace:
    """Per-slot simulation results; T is the zone temperature at each slot end."""

    T: np.ndarray
    ts: np.ndarray
    p_el: np.ndarray  # total electric kW: compressor (heating time) + hot water + heater
    heater_kw: np.ndarray  # heater electric kW (= heat, COP 1)
    dm: np.ndarray | None  # degree minutes at slot end; None without DM data
    u_eff: np.ndarray
    deficit: np.ndarray
    rho: np.ndarray  # heater share of the deficit used in each slot
    t_low: np.ndarray | None = None  # v0.4 two-zone: lower room, slab and slab heat (kW) per slot
    t_slab: np.ndarray | None = None
    q_low: np.ndarray | None = None


@dataclass(frozen=True, slots=True, eq=False)
class SlotDrivers:
    """Per 15-min slot drivers derived from PlanInputs; shared by the DP and `simulate`."""

    start: np.ndarray  # slot starts (epoch s)
    h: np.ndarray  # step length in hours; slot 0 only covers the rest of the current quarter
    t_out: np.ndarray
    ghi: np.ndarray
    wind: np.ndarray
    t_adj: float  # NaN when there is no adjacent zone
    u_cap: np.ndarray  # capacity before the hot-water share
    t_out_f: np.ndarray  # curve outdoor filter value at each slot start
    dt_from_now_h: np.ndarray
    bias: float  # curve bias at now
    # v0.4.5: the capacity for the electricity model's load term, without the live headroom (which says the
    # compressor can deliver more now, not that it is more efficient there); None = u_cap
    u_cap_elec: np.ndarray | None = None

    @property
    def u_cap_load(self) -> np.ndarray:
        return self.u_cap if self.u_cap_elec is None else self.u_cap_elec


def step_exact(
    T: np.ndarray,
    t_out: float,
    ts: np.ndarray | float,
    ghi: float,
    wind: float,
    t_adj: float,
    hw: float,
    u_cap: float,
    rho: float | np.ndarray,
    p: HouseParams,
    h: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact step of `h` hours with inputs held; returns (T_next, u_eff mean, deficit mean).

    `T` and `ts` broadcast (e.g. grid (G,) against actions (A, 1)). `u_cap` is the capacity before the
    hot-water share; NaN `t_adj` drops the adjacent term. The trajectory is monotone, so it crosses the
    regime boundaries (T = Ts and T = Ts − u_cap_hw) at most twice; each crossing is solved exactly.

    Hot water takes compressor time, not heat: the radiators get no flow during a cycle, but the degree
    minutes lost meanwhile make the pump repay that heat afterwards (supply above the curve until DM has
    recovered). Per slot (a smooth expected value) the house therefore receives the heating-only demand
    b·(Ts − T), bounded by the capacity left after hot water, `u_cap_hw = (1 − hw)·u_cap`. `deficit` is the
    heating-time part of the demand above that bound, (1 − hw)·(Ts − T − u_cap_hw)⁺: what the heater can
    cover (a share ρ of it), since the heater reaches the radiators only outside hot water. See `dm_deficit`
    for the DM view.
    """
    T0, tsb = np.broadcast_arrays(np.asarray(T, dtype=float), np.asarray(ts, dtype=float))
    a1 = p.a + p.w * wind
    if np.ndim(t_adj):  # v0.4: the lower zone's temperature per plan (always finite)
        e = p.e
        r_a = a1 * t_out + e * np.asarray(t_adj, dtype=float) + p.c * ghi + p.d
    else:
        e = p.e if math.isfinite(t_adj) else 0.0
        r_a = a1 * t_out + (e * t_adj if e else 0.0) + p.c * ghi + p.d
    k_a = a1 + e
    u_cap = hw_capacity(u_cap, hw)
    bh = p.b
    rho_a = np.asarray(rho, dtype=float) * (1.0 - hw)  # the heater only reaches the house in heating time
    if np.ndim(u_cap):  # v0.4: capacity left after the lower zone, per plan
        cap_heat = np.where(
            np.isfinite(u_cap), p.b * (1.0 - rho_a) * np.where(np.isfinite(u_cap), u_cap, 0.0), 0.0
        )
    else:
        cap_heat = p.b * (1.0 - rho_a) * u_cap if math.isfinite(u_cap) else 0.0
    t_lo = tsb - u_cap  # below: capacity limited
    k = (k_a, k_a + bh, k_a + rho_a * bh)  # per regime A, B, C; scalars unless ρ is an array
    E = [np.exp(-kx * h) for kx in k]
    F = [(1.0 - ex) / kx for ex, kx in zip(E, k, strict=True)]

    # Fast path: every element in its start regime (cheap: only the regime picks are arrays).
    in_a = T0 >= tsb
    in_c = T0 < t_lo
    fb = (~(in_a | in_c)).astype(float)
    fc = in_c.astype(float)
    r_heat = bh * tsb * (fb + rho_a * fc) + cap_heat * fc
    T1 = T0 * (E[0] + (E[1] - E[0]) * fb + (E[2] - E[0]) * fc)
    T1 = T1 + (r_a + r_heat) * (F[0] + (F[1] - F[0]) * fb + (F[2] - F[0]) * fc)

    # Elements whose start-regime trajectory left that regime are re-solved piecewise.
    crossed = ((T1 >= tsb) != in_a) | ((T1 < t_lo) != in_c)
    if crossed.any():
        idx = crossed

        def sub(v: float | np.ndarray) -> float | np.ndarray:
            return np.broadcast_to(v, T0.shape)[idx] if np.ndim(v) else v

        ts_s = tsb[idx]
        ra_s = sub(r_a)  # per element when the adjacent term varies per plan (v0.4 two-zone)
        r_s = (ra_s, ra_s + bh * ts_s, ra_s + sub(cap_heat) + sub(rho_a) * bh * ts_s)
        T1 = np.array(T1, dtype=float)
        T1[idx] = _piecewise(T0[idx], ts_s, t_lo[idx], h, tuple(sub(kx) for kx in k), r_s)

    def drive(x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        du = np.maximum(tsb - x, 0.0)
        u_eff = np.minimum(du, u_cap)
        return u_eff, (1.0 - hw) * (du - u_eff)

    u0, d0 = drive(T0)
    u1, d1 = drive(T1)
    return T1, 0.5 * (u0 + u1), 0.5 * (d0 + d1)


def _piecewise(T0: np.ndarray, ts: np.ndarray, t_lo: np.ndarray, h: float, k: tuple, r: tuple) -> np.ndarray:
    """Exact solution through regime crossings (1-D arrays); the motion is monotone, so ≤ 3 phases."""

    def regimes(x: np.ndarray, down: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return (x > ts) | (~down & (x == ts)), (x < t_lo) | (down & (x == t_lo))

    def pick(vals: tuple, reg_a: np.ndarray, reg_c: np.ndarray) -> np.ndarray:
        return np.where(reg_a, vals[0], np.where(reg_c, vals[2], vals[1]))

    reg_a, reg_c = regimes(T0, np.zeros(T0.shape, dtype=bool))
    down = pick(r, reg_a, reg_c) - pick(k, reg_a, reg_c) * T0 < 0
    cur = T0.copy()
    rem = np.full(T0.shape, float(h))
    with np.errstate(divide="ignore", invalid="ignore"):
        for _ in range(3):
            reg_a, reg_c = regimes(cur, down)
            kk = pick(k, reg_a, reg_c)
            eq = pick(r, reg_a, reg_c) / kk
            bound = np.where(
                down,
                np.where(reg_a, ts, np.where(reg_c, np.nan, t_lo)),
                np.where(reg_c, t_lo, np.where(reg_a, np.nan, ts)),
            )
            ratio = (bound - eq) / (cur - eq)
            t_hit = np.where((ratio > 0) & (ratio <= 1), -np.log(ratio) / kk, np.inf)
            hit = t_hit <= rem
            dt = np.where(hit, t_hit, rem)
            cur = np.where(hit, bound, eq + (cur - eq) * np.exp(-kk * dt))
            rem = rem - dt
            if not hit.any():
                break
    return cur


def hw_capacity(u_cap: float | np.ndarray, hw: float) -> float | np.ndarray:
    """Capacity (K of driving difference) left for space heating at hot-water time share `hw`."""
    if np.ndim(u_cap):
        return (
            np.zeros(np.shape(u_cap)) if hw >= 1.0 else (1.0 - max(hw, 0.0)) * np.asarray(u_cap, dtype=float)
        )
    if hw >= 1.0:
        return 0.0
    return (1.0 - max(hw, 0.0)) * u_cap if math.isfinite(u_cap) else u_cap


def dm_deficit(T: np.ndarray, ts: np.ndarray, hw: float, u_cap: float) -> np.ndarray:
    """Heating-time capacity shortfall (K, time-averaged over the slot) that drains degree minutes.

    The hot-water part of the DM balance is `heatpump.dm_step`'s own drain; this is only the shortfall while
    the compressor heats: (1 − hw)·max(Ts − T − u_cap, 0).
    """
    if np.ndim(u_cap):
        cap = np.asarray(u_cap, dtype=float)
        return (1.0 - hw) * np.where(
            np.isfinite(cap), np.maximum(np.asarray(ts) - np.asarray(T) - cap, 0.0), 0.0
        )
    if not math.isfinite(u_cap):
        return np.zeros(np.broadcast(np.asarray(T), np.asarray(ts)).shape)
    return (1.0 - hw) * np.maximum(np.asarray(ts) - np.asarray(T) - u_cap, 0.0)


def neutral_u(
    target: float, t_out: float, ghi: float, wind: float, t_adj: float, hw: float, p: HouseParams
) -> float:
    """Supply excess Ts − target (K) that holds `target` in steady state (capacity ignored); ≥ 0.

    Heating-only: the hot-water share does not raise it, because the heat missed during a cycle is repaid
    through degree minutes afterwards (see `step_exact`). Dividing by (1 − hw), as v0.1 did, lifted the
    base about one step in the hot-water hours and so added heat in exactly the hours the pump is busy.
    `hw` is kept in the signature for callers; it only matters as hw ≥ 1 (no heating at all).
    """
    if hw >= 1.0:
        return 0.0
    e = p.e if math.isfinite(t_adj) else 0.0
    gains = (p.a + p.w * wind) * (t_out - target) + (e * (t_adj - target) if e else 0.0) + p.c * ghi + p.d
    return max(0.0, -gains / p.b)


WARM_STEP_K = 0.5  # the central difference of warm_kw_per_k


def warm_kw_per_k(target: np.ndarray, d: SlotDrivers, house: HouseParams, elec: ElecParams) -> np.ndarray:
    """v0.4.7: per slot, the heat-pump electricity (kW) of holding the house 1 K warmer around `target` in
    steady state: the extra loss through the house model (supply excess `neutral_u`), delivered through the
    electric model at its supply (Ts = T + u). 0 where the house needs no heat or the pump is at capacity."""
    out = np.zeros(len(d.t_out))
    for j, tgt in enumerate(np.asarray(target, dtype=float).tolist()):
        p = []
        for t in (tgt - WARM_STEP_K / 2, tgt + WARM_STEP_K / 2):
            cap = float(d.u_cap_load[j])
            u = min(
                neutral_u(t, float(d.t_out[j]), float(d.ghi[j]), float(d.wind[j]), d.t_adj, 0.0, house), cap
            )
            p.append(float(elec_kw(np.array(u), np.array(t + u), float(d.t_out[j]), cap, elec)))
        out[j] = max(0.0, (p[1] - p[0]) / WARM_STEP_K)
    return out


def drivers(inp: PlanInputs, n_slots: int, t_out_shift: float = 0.0) -> SlotDrivers:
    """Slot drivers: t_out/wind linear (held beyond the series), hourly GHI held, capacity by hour."""
    slot0 = align_down(inp.now)
    start = slot0 + SLOT_S * np.arange(n_slots, dtype=np.int64)
    h = np.full(n_slots, SLOT_S / HOUR_S)
    if n_slots:
        h[0] = (slot0 + SLOT_S - inp.now) / HOUR_S
    w = inp.weather
    wt = [w.start + i * HOUR_S for i in range(len(w.t_out))]
    mid = (start + SLOT_S // 2).tolist()
    t_out = np.asarray(interp_linear(wt, w.t_out, mid) if wt else [math.nan] * n_slots)
    t_out = np.where(np.isnan(t_out), inp.t_out_meas if inp.t_out_meas is not None else 0.0, t_out)
    t_out = t_out + t_out_shift
    wind = np.asarray(interp_linear(wt, w.wind, mid) if wt else [math.nan] * n_slots)
    ghi_h = np.asarray(w.ghi, dtype=float)
    if len(ghi_h):
        ghi = ghi_h[np.clip((start - w.start) // HOUR_S, 0, len(ghi_h) - 1)]
    else:
        ghi = np.zeros(n_slots)
    hours: dict[int, float] = {}
    u_cap = np.empty(n_slots)
    for j, s in enumerate(start.tolist()):
        key = s // HOUR_S
        if key not in hours:
            hours[key] = u_cap_at(inp.model.elec, local_parts(s, inp.tz)[0] // 60)
        u_cap[j] = hours[key]
    live = live_cap_weight(inp, start)
    if live is not None:  # v0.4.2: the pump's live max frequency sets the first hour's capacity
        w, share = live
        u_cap = (1.0 - w) * u_cap + w * inp.model.elec.u_cap_ref * share
    u_cap_elec = None
    head = live_headroom(inp, start)
    if head is not None:  # v0.4.5: a compressor well below its max frequency is not at its capacity now
        w, floor = head
        u_cap_elec = u_cap
        u_cap = u_cap + w * np.maximum(floor - u_cap, 0.0)
    c = inp.model.curve
    tf_now = next((v for v in (inp.t_out_f_now, inp.t_out_meas) if v is not None), None)
    if tf_now is None:
        tf_now = float(t_out[0]) if n_slots else 0.0
    tf = lowpass(t_out, h, c.tau_f_h, x0=tf_now)
    return SlotDrivers(
        start=start,
        h=h,
        t_out=t_out,
        ghi=np.nan_to_num(ghi),
        wind=np.nan_to_num(wind),
        t_adj=math.nan if inp.t_adj_now is None else inp.t_adj_now,
        u_cap=u_cap,
        t_out_f=np.concatenate([[tf_now], tf[:-1]]) if n_slots else tf,
        dt_from_now_h=np.maximum(start - inp.now, 0) / HOUR_S,
        bias=0.0 if inp.ts_now is None else bias_now(c, inp.ts_now, tf_now, inp.offset_now),
        u_cap_elec=u_cap_elec,
    )


LIVE_CAP_H = 1.0  # the live max frequency holds this long, then fades into the hourly profile ...
LIVE_CAP_FADE_H = 1.0  # ... over this long
LIVE_CAP_CLIP = (0.2, 1.2)


def live_cap_weight(inp: PlanInputs, start: np.ndarray) -> tuple[np.ndarray, float] | None:
    """(weight per slot, live share) of the live max frequency; None without it or an uncapped model."""
    share = inp.max_freq_now
    if share is None or not math.isfinite(share) or share <= 0 or not math.isfinite(inp.model.elec.u_cap_ref):
        return None
    dt = np.maximum(start - inp.now, 0) / HOUR_S
    w = np.clip(1.0 - (dt - LIVE_CAP_H) / LIVE_CAP_FADE_H, 0.0, 1.0)
    return w, float(np.clip(share, *LIVE_CAP_CLIP))


LIVE_HEADROOM_SHARE = 0.8  # running frequency / current max frequency below this: clear headroom
LIVE_RUNNING_SHARE = 0.1  # ... above this: the compressor runs (stopped or starting is no evidence)


def headroom_now(inp: PlanInputs) -> float | None:
    """v0.4.5: the compressor's live headroom (current max frequency / running frequency) when it is clearly
    below its max now (running, no hot water); None otherwise."""
    share = inp.freq_share_now
    if share is None or not math.isfinite(share) or inp.hw_now:
        return None
    if not LIVE_RUNNING_SHARE <= share < LIVE_HEADROOM_SHARE:
        return None
    return 1.0 / share


def live_headroom(inp: PlanInputs, start: np.ndarray) -> tuple[np.ndarray, float] | None:
    """(weight per slot, capacity floor K) from the live headroom; None without clear headroom.

    Heat output follows the compressor speed (the same assumption as the live max-frequency scaling and the
    fit's frequency headroom), so a compressor delivering Ts − T at a share f/f_max of its current max
    frequency could deliver (Ts − T)·f_max/f: the capacity is at least that, the factor bounded like the fit's
    headroom (UCAP_HEADROOM). Ts is the pump's supply now, at the current offset. The floor holds like the live
    max frequency (LIVE_CAP_H, then fades over LIVE_CAP_FADE_H)."""
    head = headroom_now(inp)
    if head is None or inp.ts_now is None or not math.isfinite(inp.ts_now) or not math.isfinite(inp.t_in):
        return None
    if not math.isfinite(inp.model.elec.u_cap_ref):
        return None
    u_now = inp.ts_now - inp.t_in
    if u_now <= 0:
        return None
    dt = np.maximum(start - inp.now, 0) / HOUR_S
    w = np.clip(1.0 - (dt - LIVE_CAP_H) / LIVE_CAP_FADE_H, 0.0, 1.0)
    return w, float(u_now * min(head, UCAP_HEADROOM[1]))


def two_zone(inp: PlanInputs) -> bool:
    """Both zones are planned jointly: a lower zone with identified parameters and a known temperature."""
    lz, p = inp.lower, inp.model.lower
    return lz is not None and lz.joint and p is not None and math.isfinite(lz.t_low)


def lower_start(inp: PlanInputs, t_out0: float, t_up0: float) -> tuple[float, float]:
    """(T_low, T_slab) at now; the slab from the floor sensors / tracker, else steady state."""
    lz, p = inp.lower, inp.model.lower
    assert lz is not None and p is not None
    slab = lz.t_slab if lz.t_slab is not None and math.isfinite(lz.t_slab) else zones.slab_steady(
        lz.t_low, t_out0, t_up0, p)  # fmt: skip
    return lz.t_low, slab


def lower_hold(inp: PlanInputs, n: int) -> np.ndarray:
    """Setpoint per slot when no plan is given: the setpoint in force, else the target."""
    lz = inp.lower
    if lz is None:
        return np.zeros(n)
    sp = lz.setpoint_now if lz.setpoint_now is not None and math.isfinite(lz.setpoint_now) else lz.target
    return np.full(n, float(sp))


def g_weight(inp: PlanInputs, d: SlotDrivers) -> np.ndarray:
    """Weight of the measured loop opening per slot (fades into the thermostat model)."""
    from .defaults import LOWER_G_DECAY_H

    if inp.lower is None or inp.lower.g_now is None:
        return np.zeros(len(d.h))
    return np.exp(-d.dt_from_now_h / LOWER_G_DECAY_H)


def heater_cap_now(inp: PlanInputs) -> float:
    """The heater's max power in force (v0.4.2 output); unlimited when not configured or unknown."""
    h = inp.heater
    if h is None:
        return math.inf
    cur = h.current_kw if h.current_kw is not None and math.isfinite(h.current_kw) else h.nominal_kw
    return float(cur)


def lower_cap(u_cap: float, q: np.ndarray, ke: float, hw: float) -> float | np.ndarray:
    """Upper-zone capacity (K, before the hot-water share) left after the slab's heat `q` (kW)."""
    if not math.isfinite(u_cap) or hw >= 1.0 or ke <= 0:
        return u_cap
    return np.maximum(u_cap - np.asarray(q) / (ke * (1.0 - hw)), 0.0)


def simulate(
    t0: float | np.ndarray,
    offsets_per_slot: np.ndarray,
    inp: PlanInputs,
    hw_slot: np.ndarray,
    pessimistic: bool = False,
    lower_sp: np.ndarray | None = None,
    heater_cap: np.ndarray | None = None,
) -> SimTrace:
    """Exact simulation of a plan from `t0`, with DM proxy and heater.

    `offsets_per_slot` is (n,) or a batch (m, n) of plans; `t0` is a scalar or (m,). `pessimistic`
    applies a cold case (a×1.3, b×0.7, c×0.5, d−0.03, To−1 K, ucap×0.85); the caller passes t_in − σ as `t0`.
    With DM data the heater follows its hysteresis and covers the deficit up to its step power, and DM
    drains only by the unserved deficit; without DM data ρ is the no-DM fallback. `heater_cap` (v0.4.2) is the
    heater's max power per slot ((n,) or (m, n)); default: the cap in force, else unlimited.
    """
    offs = np.asarray(offsets_per_slot, dtype=float)
    plans = np.atleast_2d(offs)
    m, n = plans.shape
    hw = np.broadcast_to(np.asarray(hw_slot, dtype=float), (n,))
    model = inp.model
    house, cap_scale, shift = model.house, 1.0, 0.0
    if pessimistic:
        house = replace(
            house,
            a=house.a * PESSIMISTIC["a"],
            b=house.b * PESSIMISTIC["b"],
            c=house.c * PESSIMISTIC["c"],
            d=house.d + PESSIMISTIC["d"],
        )
        cap_scale, shift = PESSIMISTIC["u_cap"], PESSIMISTIC["t_out"]
    d = drivers(inp, n, shift)
    uniq, inv = np.unique(plans, return_inverse=True)
    ts = supply(model.curve, d.t_out_f, uniq, d.bias, d.dt_from_now_h)[np.arange(n), inv.reshape(m, n)]

    ke = heat_kw_per_k(model.elec)
    dmp = model.dm
    track_dm = dmp.enabled and inp.dm_now is not None
    dm = np.full(m, inp.dm_now if track_dm else math.nan)
    if inp.heater_kw_now is not None:
        on = np.full(m, inp.heater_kw_now > HEATER_ON_KW)
    else:
        on = dm <= dmp.heater_start
    rho_fb = float(heater_risk(np.nan, dmp))
    if heater_cap is None:
        heater_cap = np.full(n, heater_cap_now(inp))
    cap_hk = np.broadcast_to(np.asarray(heater_cap, dtype=float), (m, n))
    out = {k: np.empty((m, n)) for k in ("T", "p_el", "heater_kw", "dm", "u_eff", "deficit", "rho")}
    temp = np.broadcast_to(np.asarray(t0, dtype=float), (m,)).copy()
    lz = two_zone(inp)
    lp: LowerZoneParams | None = inp.model.lower if lz else None
    if lz and lp is not None:
        if pessimistic:
            lp = replace(lp, ua=lp.ua * PESSIMISTIC["a"])
        sp = np.broadcast_to(lower_sp if lower_sp is not None else lower_hold(inp, n), (m, n))
        low0, slab0 = lower_start(inp, float(d.t_out[0]), float(np.mean(temp)))
        low, slab = np.full(m, low0), np.full(m, slab0)
        gw = g_weight(inp, d)
        g_now = inp.lower.g_now if inp.lower is not None else None
        for k in ("t_low", "t_slab", "q_low"):
            out[k] = np.empty((m, n))
    for j in range(n):
        u_cap = d.u_cap[j] * cap_scale
        u_cap_full = d.u_cap_load[j] * cap_scale  # the power model's load term (v0.4.5: without the headroom)
        ts_j = ts[:, j]
        t_adj = d.t_adj
        q = None
        if lz and lp is not None:
            gm = None
            if g_now is not None and gw[j] > 0.05:
                gm = gw[j] * g_now + (1.0 - gw[j]) * zones.thermostat(sp[:, j], low, lp)
            slab1, low1, q, _ = zones.step(slab, low, ts_j, d.t_out[j], temp, hw[j], lp, d.h[j], sp[:, j], gm)
            t_adj = 0.5 * (low + low1)
            u_cap = lower_cap(u_cap, q, ke, hw[j])
            low, slab = low1, slab1
            out["t_low"][:, j], out["t_slab"][:, j], out["q_low"][:, j] = low, slab, q
        if track_dm:
            hk, on = heater_kw(dm, on, dmp, cap_hk[:, j])
            dl0 = (1.0 - hw[j]) * np.maximum(ts_j - temp - hw_capacity(u_cap, hw[j]), 0.0)
            rho = np.where(on, np.minimum(1.0, hk / np.maximum(ke * dl0, 1e-9)), 0.0)
        else:
            rho = np.full(m, rho_fb)
        t_prev = temp
        temp, u_eff, dl = step_exact(
            temp, d.t_out[j], ts_j, d.ghi[j], d.wind[j], t_adj, hw[j], u_cap, rho, house, d.h[j]
        )
        heat = rho * ke * dl
        if track_dm:
            dl_dm = 0.5 * (dm_deficit(t_prev, ts_j, hw[j], u_cap) + dm_deficit(temp, ts_j, hw[j], u_cap))
            dm = dm_step(dm, (1.0 - rho) * dl_dm, hw[j], d.h[j], dmp, ts_j)
        out["T"][:, j] = temp
        u_all = u_eff if q is None else u_eff + q / ke  # v0.4: the slab's heat through the same COP model
        out["p_el"][:, j] = hp_kw(u_all, ts_j, d.t_out[j], hw[j], u_cap_full, model.elec) + heat
        out["heater_kw"][:, j] = heat
        out["dm"][:, j] = dm
        out["u_eff"][:, j] = u_eff
        out["deficit"][:, j] = dl
        out["rho"][:, j] = rho

    def shape(a: np.ndarray) -> np.ndarray:
        return a if offs.ndim == 2 else a[0]

    return SimTrace(
        T=shape(out["T"]),
        ts=shape(ts),
        p_el=shape(out["p_el"]),
        heater_kw=shape(out["heater_kw"]),
        dm=shape(out["dm"]) if track_dm else None,
        u_eff=shape(out["u_eff"]),
        deficit=shape(out["deficit"]),
        rho=shape(out["rho"]),
        t_low=shape(out["t_low"]) if lz else None,
        t_slab=shape(out["t_slab"]) if lz else None,
        q_low=shape(out["q_low"]) if lz else None,
    )

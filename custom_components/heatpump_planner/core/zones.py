"""v0.4 lower zone: a concrete-slab floor heating on the same supply as the upper radiators.

Two nodes (slab, room) stepped explicitly in LOWER_SUBSTEPS sub-steps per slot; the loop opening `g` is
either measured or a proportional thermostat model around the setpoint (an aggregate of the loop
thermostats: their on/off duty averages to a proportional band around the setpoint). Every function
broadcasts over numpy arrays (plans × ...).
"""

from __future__ import annotations

import math

import numpy as np

from .defaults import LOWER_PRIOR, LOWER_SUBSTEPS
from .types import LowerZoneParams, TrustLevel


def prior(open_share: float = 0.0) -> LowerZoneParams:
    """Generic ~100 m² slab; not identified (planned as an adjacent zone until a fit validates)."""
    p = LOWER_PRIOR
    return LowerZoneParams(
        k_w=p["k_w"], k_f=p["k_f"], c_slab=p["c_slab"], c_room=p["c_room"], ua=p["ua"], k_c=p["k_c"],
        gain=p["gain"], g_min=min(max(open_share, 0.0), 1.0), band=p["band"], identified=False,
        trust=TrustLevel.NONE,
    )  # fmt: skip


def thermostat(sp: np.ndarray | float, t_low: np.ndarray | float, p: LowerZoneParams) -> np.ndarray:
    """Loop opening 0..1: g_min always open, the rest proportional around the setpoint (half open at it)."""
    x = np.clip(0.5 + (np.asarray(sp, dtype=float) - np.asarray(t_low, dtype=float)) / p.band, 0.0, 1.0)
    return p.g_min + (1.0 - p.g_min) * x


def slab_steady(t_low: float, t_out: float, t_up: float, p: LowerZoneParams) -> float:
    """Slab temperature that holds `t_low` in steady state (≥ t_low: the slab never cools the room here)."""
    need = p.ua * (t_low - t_out) - p.k_c * (t_up - t_low) - p.gain
    return t_low + max(need, 0.0) / p.k_f


def water_heat(
    ts: np.ndarray, t_slab: np.ndarray, g: np.ndarray, hw: float, p: LowerZoneParams
) -> np.ndarray:
    """Heat into the slab (kW, slot mean): no flow while the pump makes hot water."""
    return p.k_w * g * (1.0 - min(max(hw, 0.0), 1.0)) * np.maximum(np.asarray(ts) - t_slab, 0.0)


def step(
    t_slab: np.ndarray,
    t_low: np.ndarray,
    ts: np.ndarray | float,
    t_out: float,
    t_up: np.ndarray | float,
    hw: float,
    p: LowerZoneParams,
    h: float,
    sp: np.ndarray | float | None = None,
    g_meas: np.ndarray | float | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Advance `h` hours; returns (T_slab, T_low, q mean kW into the slab, g mean).

    `g_meas` (0..1) fixes the opening; otherwise the thermostat model follows `sp`. Explicit Euler in
    LOWER_SUBSTEPS sub-steps (stable: the fastest node, the room, has τ ≈ c_room/(k_f + ua + k_c) > 1 h).
    """
    slab = np.asarray(t_slab, dtype=float)
    room = np.asarray(t_low, dtype=float)
    ts_a = np.asarray(ts, dtype=float)
    dt = h / LOWER_SUBSTEPS
    kw = p.k_w * (1.0 - min(max(hw, 0.0), 1.0))
    open_g = 1.0 - p.g_min
    a_slab, a_room = dt / p.c_slab, dt / p.c_room
    loss_c = p.ua * t_out + p.gain + p.k_c * np.asarray(t_up, dtype=float)
    loss_k = p.ua + p.k_c
    sp_a = None if sp is None else np.asarray(sp, dtype=float)
    q_sum = g_sum = 0.0
    for _ in range(LOWER_SUBSTEPS):
        if g_meas is not None:
            g = np.asarray(g_meas, dtype=float)
        else:
            g = p.g_min + open_g * np.clip(0.5 + (sp_a - room) / p.band, 0.0, 1.0)
        q = kw * g * np.maximum(ts_a - slab, 0.0)
        f = p.k_f * (slab - room)
        slab = slab + a_slab * (q - f)
        room = room + a_room * (f + loss_c - loss_k * room)
        q_sum = q_sum + q
        g_sum = g_sum + g
    return slab, room, q_sum / LOWER_SUBSTEPS, g_sum / LOWER_SUBSTEPS


def track_slab(t_slab: float | None, t_low: float, ts: float, g: float, hw: float, p: LowerZoneParams,
               h: float, t_out: float, t_up: float) -> float:  # fmt: skip
    """Slab observer driven by the measured room temperature: steady state to start, then the slab equation."""
    if t_slab is None or not math.isfinite(t_slab):
        return slab_steady(t_low, t_out, t_up, p)
    if not math.isfinite(ts):
        return t_slab
    slab = float(t_slab)
    dt = h / LOWER_SUBSTEPS
    for _ in range(LOWER_SUBSTEPS):
        q = float(water_heat(np.array(ts), np.array(slab), np.array(g), hw, p))
        slab += dt * (q - p.k_f * (slab - t_low)) / p.c_slab
    return slab


def loop_opening(states: list[float], open_share: float) -> float | None:
    """Aggregate loop states (on/off as 1/0, PI outputs as 0..1) to the opening incl. the always-open share."""
    vals = [min(max(v, 0.0), 1.0) for v in states if v is not None and math.isfinite(v)]
    if not vals:
        return None
    share = min(max(open_share, 0.0), 1.0)
    return share + (1.0 - share) * sum(vals) / len(vals)


def zone_mean(values: list[tuple[float, float, float]]) -> float | None:
    """Weighted mean of (value, offset, weight) of the fresh lower-zone sensors; weights all 0 count equally."""
    if not values:
        return None
    w = [max(0.0, wt) for _, _, wt in values]
    if sum(w) <= 0:
        w = [1.0] * len(values)
    return sum(wi * (v + off) for wi, (v, off, _) in zip(w, values, strict=True)) / sum(w)

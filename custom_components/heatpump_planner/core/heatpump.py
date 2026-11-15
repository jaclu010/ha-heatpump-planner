"""Electric model, compressor capacity, degree-minute proxy and heater.

Scalar or numpy inputs are accepted wherever a function works per element; scalars give scalars back.
"""

from __future__ import annotations

import math

import numpy as np

from .defaults import RHO_FAR, RHO_SPAN
from .types import DmParams, ElecParams

DM_PER_HEATER_STEP = 100.0  # one more heater step per 100 DM below heater_start
_EPS = 1e-9


def u_cap_at(e: ElecParams, local_hour: int) -> float:
    """Compressor capacity in K of driving difference at a local hour, before the hot-water share."""
    return e.u_cap_ref * e.cap_factor[local_hour % 24]


def elec_kw(u_eff: np.ndarray, ts: np.ndarray, t_out: float, u_cap: float, e: ElecParams) -> np.ndarray:
    """P_comp (kW) while heating; `u_eff` is the heating-time driving difference (K)."""
    u = np.asarray(u_eff, dtype=float)
    load = e.eta * u / u_cap if math.isfinite(u_cap) and u_cap > 0 else 0.0
    return e.p0 + e.k_e * u * (1.0 + e.gamma * (np.asarray(ts) - 35.0) - e.gamma_out * (t_out - 7.0) + load)


def hp_kw(
    u_eff: np.ndarray, ts: np.ndarray, t_out: float, hw: float, u_cap: float, e: ElecParams
) -> np.ndarray:
    """Time-averaged compressor plus hot-water power `P_comp·(1−hw) + P_hw·hw` (kW), heater excluded.

    `u_eff` is the slot-mean delivered difference from `thermal.step_exact` (it already carries the
    (1 − hw) share), so it is converted back to heating time before `elec_kw`.
    """
    u = np.asarray(u_eff, dtype=float)
    if hw >= 1.0:
        return np.full(np.broadcast(u, np.asarray(ts)).shape, e.p_hw)
    return elec_kw(u / (1.0 - hw), ts, t_out, u_cap, e) * (1.0 - hw) + e.p_hw * hw


def heat_kw_per_k(e: ElecParams) -> float:
    """Ke: heat kW per K of driving difference."""
    return e.cop_ref * e.k_e


def dm_step(
    dm: float | np.ndarray, deficit_k: float | np.ndarray, hw: float, h: float, p: DmParams
) -> float | np.ndarray:
    """Degree minutes after `h` hours: drain by unserved deficit and hot water, recover otherwise.

    Recovery is scaled by (1 − hw) so fractional hot-water shares behave like the binary rule.
    """
    dm_a = np.asarray(dm, dtype=float)
    dl = np.asarray(deficit_k, dtype=float)
    rate = -p.k_cap * dl - p.k_hw * hw
    rate = rate + np.where((dl <= _EPS) & (dm_a < p.dm_max), p.k_rec * (1.0 - hw), 0.0)
    out = np.minimum(dm_a + rate * h, p.dm_max)
    return float(out) if out.ndim == 0 else out


def heater_kw(
    dm: float | np.ndarray, heater_on: bool | np.ndarray, p: DmParams
) -> tuple[float, bool] | tuple[np.ndarray, np.ndarray]:
    """(heater kW, on) after the hysteresis rule; at least one step while on."""
    dm_a = np.asarray(dm, dtype=float)
    on = np.where(heater_on, dm_a < p.heater_start + p.heater_hyst, dm_a <= p.heater_start)
    steps = np.clip(1 + np.floor((p.heater_start - dm_a) / DM_PER_HEATER_STEP), 1, p.heater_steps)
    kw = np.where(on, p.heater_step_kw * steps, 0.0)
    if kw.ndim == 0:
        return float(kw), bool(on)
    return kw, on


def heater_risk(dm_ref: np.ndarray, p: DmParams, margin: float = RHO_FAR) -> np.ndarray:
    """ρ per slot: 0 when DM is `margin` above heater_start, 1 within `margin − RHO_SPAN`; fallback without DM."""
    dm_a = np.asarray(dm_ref, dtype=float)
    if not p.enabled:
        return np.full(dm_a.shape, p.rho_no_dm)
    rho = np.clip((p.heater_start + margin - dm_a) / RHO_SPAN, 0.0, 1.0)
    return np.where(np.isnan(dm_a), p.rho_no_dm, rho)

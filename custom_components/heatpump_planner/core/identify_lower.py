"""v0.4: identification of the lower zone (slab + room) from the nightly training bins; see `fit_lower`.

When the lower zone cannot be identified (too little data, no power input, failed validation) the result
is not `identified` and the planner keeps the lower zone as an adjacent zone (v0.3 behaviour).
"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np

from . import zones
from .bins import TrainingBins
from .defaults import (
    LOWER_FIT_GRID,
    LOWER_HEAT_ERR_MAX,
    LOWER_HOLDOUT_DAYS,
    LOWER_MIN_DAYS,
    LOWER_VALID_RMSE_MAX,
    LOWER_VALID_SKILL_MIN,
)
from .types import HOUR_S, ElecParams, LowerZoneParams, TrustLevel

GAP_S = 1800  # a gap longer than this restarts the slab observer
VALID_WINDOW_ROWS = 96
SP_SHIFTS = (0.0, -0.2, -0.4, -0.6)  # K added to the median-derived setpoint (unknown setpoint only)
HEAT_WINDOW_ROWS = 4  # 1 h: the offset steps separate the radiators' heat from the slab's


def _col(bins: TrainingBins, name: str) -> np.ndarray:
    return bins.cols.get(name, np.full(len(bins.t), math.nan))


def _segments(t: np.ndarray, ok: np.ndarray) -> list[np.ndarray]:
    """Runs of consecutive usable rows (index arrays)."""
    idx = np.flatnonzero(ok)
    if not len(idx):
        return []
    breaks = np.flatnonzero((np.diff(t[idx]) > GAP_S) | (np.diff(idx) > 1)) + 1
    return [s for s in np.split(idx, breaks) if len(s) >= 9]


def _opening(g_meas: np.ndarray, sp: np.ndarray, t_low: np.ndarray, p: LowerZoneParams) -> np.ndarray:
    """Measured opening where known, else the thermostat model at the recorded (or default) setpoint."""
    model = zones.thermostat(sp, t_low, p)
    return np.where(np.isfinite(g_meas), np.clip(g_meas, 0.0, 1.0), model)


def room_setpoint(t: np.ndarray, t_low: np.ndarray) -> np.ndarray:
    """Setpoint estimate where none was recorded: the median room temperature of the same (UTC) day; a
    thermostat holds the room around its setpoint, so the daily median is close to it."""
    out = np.full(len(t), math.nan)
    day = np.asarray(t) // 86400
    for k in np.unique(day):
        sel = (day == k) & np.isfinite(t_low)
        if sel.any():
            out[day == k] = float(np.median(t_low[sel]))
    return np.where(np.isfinite(out), out, np.nanmedian(t_low) if np.isfinite(t_low).any() else 20.0)


def _data(bins: TrainingBins, ok: np.ndarray, t_up: np.ndarray, ts: np.ndarray, sp_default: float | None,
          p: LowerZoneParams) -> dict[str, np.ndarray]:  # fmt: skip
    t_low = _col(bins, "t_low")
    default = room_setpoint(bins.t, t_low) if sp_default is None else np.full(len(t_low), float(sp_default))
    sp = np.where(np.isfinite(_col(bins, "sp_low")), _col(bins, "sp_low"), default)
    return {
        "t_low": t_low, "t_out": _col(bins, "t_out"), "t_up": t_up, "ts": ts,
        "hw": np.clip(np.nan_to_num(_col(bins, "hw")), 0.0, 1.0), "dt_h": np.asarray(bins.dt_h, dtype=float),
        "g": _opening(_col(bins, "g_low"), sp, t_low, p), "t_floor": _col(bins, "t_floor"), "sp": sp,
    }  # fmt: skip


def usable_rows(
    bins: TrainingBins, t_up: np.ndarray, ts: np.ndarray, mask: np.ndarray | None = None
) -> np.ndarray:
    ok = (
        np.isfinite(_col(bins, "t_low"))
        & np.isfinite(_col(bins, "t_out"))
        & np.isfinite(t_up)
        & np.isfinite(ts)
    )
    ok &= np.asarray(bins.dt_h) <= 0.26  # 15-min rows only (LTS hours are too coarse for the slab)
    return ok if mask is None else ok & mask


def pump_heat(bins: TrainingBins, elec: ElecParams) -> np.ndarray:
    """Heat (kW) the pump delivers to the house per bin from its measured power and the COP model:
    (P − p0 − p_hw·hw)·COP(Ts) with COP(Ts) = cop_ref / (1 + γ(Ts − 35) − γ_out(To − 7))."""
    power, hw = _col(bins, "p_hp_kw"), np.clip(np.nan_to_num(_col(bins, "hw")), 0.0, 1.0)
    ts = np.where(np.isfinite(_col(bins, "ts_calc")), _col(bins, "ts_calc"), _col(bins, "ts_meas"))
    cop = elec.cop_ref / np.maximum(
        1.0 + elec.gamma * (ts - 35.0) - elec.gamma_out * (_col(bins, "t_out") - 7.0), 0.3
    )
    return np.maximum(power - elec.p0 - elec.p_hw * hw, 0.0) * cop


def fit_lower(
    bins: TrainingBins,
    t_up: np.ndarray,
    ts: np.ndarray,
    prior: LowerZoneParams,
    sp_default: float | None,
    elec: ElecParams,
    mask: np.ndarray | None = None,
    reasons: list[str] | None = None,
) -> tuple[LowerZoneParams, dict]:
    """Fit and validate; returns (params, report) with report["kappa"] = upper heat kW per K of (Ts − T_up).

    1. Heat split (needs the pump's power): over 1-h windows, the pump's heat ∫H = κ∫(1−hw)(Ts − T_up)⁺ +
       ua∫(T_low − To) − k_c∫(T_up − T_low) − gain∫1 + c_room·ΔT_low, linear in (κ, ua, gain) with k_c from the
       prior. Room temperatures alone cannot give the lower zone's heat: a thermal network with every
       conductance and capacity scaled alike has the same temperatures, and a thermostat holds the room near
       its setpoint whatever the load.
    2. Slab charging rate k_w: closed-loop 24-h free runs (thermostat model or measured opening) on a grid.
    3. Validation on the last LOWER_HOLDOUT_DAYS: room RMSE, skill vs holding, and the heat error.
    c_slab, k_f, c_room, k_c and the band stay at the prior (documented as not identifiable here).
    On rejection `prior` (identified False) comes back.
    """
    reasons = reasons if reasons is not None else []
    report: dict = {"rows": 0, "rmse": None, "skill": None, "kappa": None, "heat_err": None}
    if not len(bins.t):
        reasons.append("lower_no_data")
        return replace(prior, identified=False, trust=TrustLevel.NONE), report
    heat = pump_heat(bins, elec)
    ok = usable_rows(bins, t_up, ts, mask)
    report["rows"] = int(ok.sum())
    if ok.sum() * 0.25 / 24.0 < LOWER_MIN_DAYS:
        reasons.append("lower_few_rows")
        return replace(prior, identified=False, trust=TrustLevel.NONE), report
    if not np.isfinite(heat[ok]).mean() > 0.8:
        reasons.append("lower_no_power")
        return replace(prior, identified=False, trust=TrustLevel.NONE), report
    d = _data(bins, ok, t_up, ts, sp_default, prior)
    ok &= np.isfinite(heat)
    holdout = bins.t >= bins.t[ok][-1] - LOWER_HOLDOUT_DAYS * 86400
    train = ok & ~holdout if (ok & ~holdout).sum() * 0.25 / 24 >= LOWER_MIN_DAYS - LOWER_HOLDOUT_DAYS else ok
    split = _heat_split(bins, d, heat, train, prior, report)
    if split is None:
        reasons.append("lower_heat_split")
        return replace(prior, identified=False, trust=TrustLevel.NONE), report
    kappa, ua, gain = split
    report["kappa"] = kappa
    base = replace(prior, ua=ua, gain=gain)
    best = None
    # without a recorded setpoint the room's daily median stands in for it; an on/off thermostat on a slab
    # overshoots, so the median sits a few tenths above the setpoint: search that shift with k_w
    shifts = SP_SHIFTS if sp_default is None and not np.isfinite(_col(bins, "sp_low")).any() else (0.0,)
    for shift in shifts:
        d_s = {**d, "sp": d["sp"] + shift} if shift else d
        if shift:
            d_s["g"] = _opening(_col(bins, "g_low"), d_s["sp"], d["t_low"], prior)
        for f in LOWER_FIT_GRID:
            cand = replace(base, k_w=prior.k_w * f)
            rmse, _ = _free_run(bins, d_s, train, cand)
            if math.isfinite(rmse) and (best is None or rmse < best[0]):
                best = (rmse, cand, d_s, shift)
    if best is None:
        reasons.append("lower_few_rows")
        return replace(prior, identified=False, trust=TrustLevel.NONE), report
    _, fit, d, shift = best
    report["sp_shift"] = shift
    rmse, skill = _free_run(bins, d, ok & holdout, fit)
    heat_err = _heat_error(bins, d, heat, ok & holdout, fit, kappa)
    report.update({"rmse": rmse, "skill": skill, "heat_err": heat_err,
                   "params": {k: getattr(fit, k) for k in ("k_w", "k_f", "ua", "k_c", "gain")}})  # fmt: skip
    valid = (
        math.isfinite(rmse) and rmse <= LOWER_VALID_RMSE_MAX and skill >= LOWER_VALID_SKILL_MIN
        and math.isfinite(heat_err) and abs(heat_err) <= LOWER_HEAT_ERR_MAX
    )  # fmt: skip
    if not valid:
        reasons.append("lower_validation")
        return replace(prior, identified=False, trust=TrustLevel.NONE, rmse=rmse, skill=skill), report
    level = TrustLevel.HIGH if rmse <= 0.2 and abs(heat_err) <= 0.05 else (
        TrustLevel.MEDIUM if rmse <= 0.35 and abs(heat_err) <= 0.1 else TrustLevel.LOW)  # fmt: skip
    return replace(fit, identified=True, trust=level, rmse=rmse, skill=skill), report


def _windows(bins: TrainingBins, rows: np.ndarray) -> list[np.ndarray]:
    """1-h windows of consecutive usable rows."""
    out = []
    for seg in _segments(bins.t, rows):
        for w0 in range(0, len(seg) - HEAT_WINDOW_ROWS + 1, HEAT_WINDOW_ROWS):
            out.append(seg[w0 : w0 + HEAT_WINDOW_ROWS + (1 if w0 + HEAT_WINDOW_ROWS < len(seg) else 0)])
    return out


def _balance_rows(bins: TrainingBins, d: dict[str, np.ndarray], heat: np.ndarray, rows: np.ndarray,
                  p: LowerZoneParams) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """The windowed heat balance: per 1-h window [∫u_up, ∫(T_low − To), −∫1] and the pump's heat with the
    known k_c and c_room terms moved over (see `fit_lower`)."""
    xs, ys = [], []
    for w in _windows(bins, rows):
        body = w[:HEAT_WINDOW_ROWS]
        h = d["dt_h"][body]
        u_up = (1.0 - d["hw"][body]) * np.maximum(d["ts"][body] - d["t_up"][body], 0.0)
        d_low = d["t_low"][w[-1]] - d["t_low"][w[0]] if len(w) > HEAT_WINDOW_ROWS else 0.0
        xs.append([(u_up * h).sum(), ((d["t_low"][body] - d["t_out"][body]) * h).sum(), -h.sum()])
        ys.append((heat[body] * h).sum() + p.k_c * ((d["t_up"][body] - d["t_low"][body]) * h).sum()
                  - p.c_room * d_low)  # fmt: skip
    return np.array(xs).reshape(-1, 3), np.array(ys)


def _heat_split(bins: TrainingBins, d: dict[str, np.ndarray], heat: np.ndarray, rows: np.ndarray,
                p: LowerZoneParams, report: dict | None = None) -> tuple[float, float, float] | None:  # fmt: skip
    """(κ, ua, gain) from the windowed heat balance; None when too few windows or implausible.

    v0.4.7: `report["split"]` says why: the number of windows and the raw (κ, ua). The usual failure is ua ≤
    0.005 or κ ≤ 0: the radiators' lift (Ts − T_up) and the lower room's loss (T_low − To) both follow the
    outdoor temperature through the heating curve, and without offset steps that move the supply alone the
    balance cannot tell the radiators' heat from the slab's.
    """
    x, y = _balance_rows(bins, d, heat, rows, p)
    diag: dict = {"windows": len(y), "kappa": None, "ua": None}
    if report is not None:
        report["split"] = diag
    if len(y) < 8:
        return None
    theta = _nonneg_lstsq(x, y)
    kappa, ua, gain = (float(v) for v in theta)
    diag.update({"kappa": round(kappa, 4), "ua": round(ua, 4)})
    if kappa <= 0 or ua <= 0.005:
        return None
    return kappa, ua, gain


def kappa_balance(bins: TrainingBins, t_up: np.ndarray, ts: np.ndarray, p: LowerZoneParams, sp_default: float | None,
                  elec: ElecParams, mask: np.ndarray | None = None) -> float | None:  # fmt: skip
    """v0.4.7: the radiators' heat per K (κ) alone from the windowed heat balance, with the lower zone's loss
    (ua), gains and coupling taken from `p` (a kept identified fit): one parameter, identifiable on nights
    whose full split is not. None with fewer than 8 windows or a κ ≤ 0."""
    if not len(bins.t):
        return None
    heat = pump_heat(bins, elec)
    ok = usable_rows(bins, t_up, ts, mask) & np.isfinite(heat)
    d = _data(bins, ok, t_up, ts, sp_default, p)
    x, y = _balance_rows(bins, d, heat, ok, p)
    if len(y) < 8 or not (x[:, 0] ** 2).sum() > 0:
        return None
    rhs = y - p.ua * x[:, 1] - p.gain * x[:, 2]
    kappa = float((x[:, 0] * rhs).sum() / (x[:, 0] ** 2).sum())
    return kappa if kappa > 0 else None


def _heat_error(bins: TrainingBins, d: dict[str, np.ndarray], heat: np.ndarray, rows: np.ndarray,
                p: LowerZoneParams, kappa: float) -> float:  # fmt: skip
    """Relative error of the predicted pump heat (upper κ·u + simulated slab heat) on `rows`."""
    q = _simulated_heat(bins, d, rows, p)
    sel = rows & np.isfinite(q) & np.isfinite(heat)
    if sel.sum() < 16:
        return math.nan
    u_up = (1.0 - d["hw"]) * np.maximum(d["ts"] - d["t_up"], 0.0)
    pred = (kappa * u_up + q)[sel].sum()
    meas = heat[sel].sum()
    return float(pred / meas - 1.0) if meas > 0 else math.nan


def _nonneg_lstsq(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Least squares for (ua, k_c, gain) with ua, k_c ≥ 0 (a negative one is fixed at 0 and the rest refit)."""
    theta = np.linalg.lstsq(x, y, rcond=None)[0]
    for _ in range(2):
        bad = (theta[:2] < 0).nonzero()[0]
        if not len(bad):
            break
        keep = [j for j in range(3) if j not in set(bad.tolist())]
        theta = np.zeros(3)
        theta[keep] = np.linalg.lstsq(x[:, keep], y, rcond=None)[0]
    return theta


def _runs(bins: TrainingBins, d: dict[str, np.ndarray], rows: np.ndarray, p: LowerZoneParams):
    """24-h closed-loop free runs from the measured start: yields (row index, simulated room, slab heat)."""
    g_meas = np.isfinite(_col(bins, "g_low"))
    for seg in _segments(bins.t, rows):
        for w0 in range(0, len(seg) - 1, VALID_WINDOW_ROWS):
            idx = seg[w0 : w0 + VALID_WINDOW_ROWS + 1]
            if len(idx) < 9:
                continue
            i0 = idx[0]
            room = d["t_low"][i0]
            floor0 = d["t_floor"][i0]
            slab = (
                floor0 if math.isfinite(floor0) else zones.slab_steady(room, d["t_out"][i0], d["t_up"][i0], p)
            )
            for k in range(len(idx) - 1):
                i = idx[k]
                gm = float(d["g"][i]) if g_meas[i] else None
                slab, room, q, _ = zones.step(np.array(slab), np.array(room), d["ts"][i], d["t_out"][i],
                                              d["t_up"][i], d["hw"][i], p, d["dt_h"][i], d["sp"][i], gm)  # fmt: skip
                yield idx[0], i, idx[k + 1], float(room), float(q)


def _free_run(bins: TrainingBins, d: dict[str, np.ndarray], rows: np.ndarray, p: LowerZoneParams
              ) -> tuple[float, float]:  # fmt: skip
    """(RMSE K, skill vs holding the start value) of the room over 24-h closed-loop free runs."""
    err, err_hold = [], []
    for i0, _, nxt, room, _ in _runs(bins, d, rows, p):
        err.append(room - d["t_low"][nxt])
        err_hold.append(d["t_low"][i0] - d["t_low"][nxt])
    if not err:
        return math.nan, math.nan
    rmse = float(np.sqrt(np.mean(np.square(err))))
    rmse_hold = float(np.sqrt(np.mean(np.square(err_hold))))
    return rmse, (1.0 - rmse / rmse_hold if rmse_hold > 1e-6 else 0.0)


def _simulated_heat(bins: TrainingBins, d: dict[str, np.ndarray], rows: np.ndarray, p: LowerZoneParams
                    ) -> np.ndarray:  # fmt: skip
    q = np.full(len(bins.t), math.nan)
    for _, i, _, _, qi in _runs(bins, d, rows, p):
        q[i] = qi
    return q


def heat_estimate(bins: TrainingBins, t_up: np.ndarray, ts: np.ndarray, p: LowerZoneParams,
                  sp_default: float | None) -> np.ndarray:  # fmt: skip
    """Simulated slab heat (kW) per bin (24-h closed-loop runs from the measured room); NaN where unknown."""
    ok = usable_rows(bins, t_up, ts)
    if not ok.any():
        return np.full(len(bins.t), math.nan)
    return _simulated_heat(bins, _data(bins, ok, t_up, ts, sp_default, p), ok, p)


def hours_of(bins: TrainingBins) -> float:
    return float(np.isfinite(_col(bins, "t_low")).sum() * 900 / HOUR_S)

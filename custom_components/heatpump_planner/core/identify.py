"""Identification: priors, equilibrium calibration, masks, fits, validation and the nightly run.

The fits work on bins on the regular 15-min grid (`regular`), where hourly LTS rows are spread over four
quarters and flagged in the extra column `coarse`. `run_fit` adds the derived columns `hour` (local hour)
and `t_in` (indoor track interpolated from the reports) that the pump fits use.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace

import numpy as np

from . import trust
from .bins import IndoorEvents, TrainingBins, TrainingBuffer
from .curve import T_REF, absolute, fit_curve, lowpass, segments_from_breaks
from .defaults import (
    BOX_A,
    BOX_B,
    BOX_C,
    BOX_D,
    BOX_E,
    BOX_TAU_H,
    BOX_W,
    CAP_FACTOR_CLIP,
    CAP_FACTOR_DAYS,
    CAP_FREQ_SHARE,
    CAP_MIN_H,
    CAP_MIN_HOUR_SAMPLES,
    CAP_PERCENTILE,
    CURVE_CLAMP_MARGIN,
    CURVE_G,
    CURVE_MAX_T_OUT,
    CURVE_S,
    CURVE_TAU_F_H,
    CURVE_TS_MAX,
    CURVE_TS_MIN,
    DENSE_MAX_INTERVAL_MIN,
    DM_HYST,
    DM_K_RANGE,
    DM_MIN_DAYS,
    DM_PRIOR,
    DM_PRIOR_EVENTS,
    ELEC,
    ELEC_CURV_NEG,
    ELEC_ENERGY_TOL,
    ELEC_ETA_RANGE,
    ELEC_GAMMA_RANGE,
    ELEC_HW_MAX,
    ELEC_KE_RANGE,
    ELEC_MIN_ROWS,
    ELEC_PSEUDO_ROWS,
    ELEC_SPLIT_CORR,
    EST_Q_MIN,
    EST_Q_MIN_EVENTS,
    EST_Q_PRIOR,
    EST_QR_PRIOR,
    EXCITE_RANGE,
    EXCITE_STD,
    FLATLINE_H,
    GHI_CLEAR_RATIO,
    GHI_CONTRAST_DAYS,
    GHI_DAY_CORR_MAX,
    GHI_DAYTIME_MIN,
    GHI_OVERCAST_RATIO,
    HEATER_EVIDENCE_BINS,
    HEATER_EVIDENCE_DAYS,
    HEATER_HALF_LIFE_D,
    HEATER_ON_AUX_KW,
    HEATER_START_PLAUSIBLE,
    HEATER_STEP_KW,
    HEATER_STEPS,
    HOUSE_KAPPA,
    HOUSE_MIN_HOURS,
    HOUSE_MIN_ROWS,
    HOUSE_PASSES,
    HOUSE_ROW_VAR_PER_H,
    HW_PRIOR,
    HW_PRIOR_SAMPLES,
    HW_PROFILE_DAYS,
    HW_RETURN_C,
    K_CAP,
    K_HW,
    K_HW_TS,
    K_REC,
    LIVE_ROW_WEIGHT,
    P0_KW,
    P_HW_KW,
    PRIOR_C,
    PRIOR_D0,
    PRIOR_E_FRAC,
    PRIOR_TAU_H,
    REGIME_MIN_H,
    RHO_NO_DM,
    SPARSE_DT_H,
    SPARSE_VALID_SHARE,
    SUN_BIAS_DAYS,
    SUN_BIAS_K,
    SUN_FIX_GHI,
    U_DESIGN_K,
    UCAP_EXHAUST,
    UCAP_HEADROOM,
    UCAP_HEADROOM_MIN_ROWS,
    VALID_HOLDOUT,
    VALID_HOLDOUT_DAYS,
    VALID_RESTART_H,
    VALID_RMSE_MAX,
    VALID_SKILL_MIN,
)
from .heatpump import elec_kw
from .identify_lower import fit_lower, kappa_balance
from .nowcast import sun_bias
from .timegrid import local_parts
from .types import (
    HOUR_S,
    SLOT_S,
    CurveParams,
    DmParams,
    ElecParams,
    FitMetrics,
    HouseParams,
    LowerZoneParams,
    ModelFit,
    TrustLevel,
    WeatherSeries,
)

_DAY_S = 86400
_Q_H = SLOT_S / HOUR_S  # hours per bin
_PARAMS = ("a", "b", "c", "d", "w", "e")
_NONNEG = (2, 4, 5)  # c, w, e: physically ≥ 0, fixed at 0 instead of rejecting a slightly negative fit
_BOX = {"a": BOX_A, "b": BOX_B, "c": BOX_C, "d": BOX_D, "w": BOX_W, "e": BOX_E}
_FLATLINE_COLS = ("t_out", "dm", "comp_kw", "p_hp_kw", "freq")
_STALE_COLS = ("t_out", "ts_calc", "ts_meas", "comp_kw", "p_hp_kw", "dm", "freq", "max_freq", "t_adj")
# masks each fit excludes; OUTPUT_UNAV only matters where the offset is used
_EXCLUDE = {
    "curve": ("HW", "HEATER", "VENT", "BLANK", "REGIME", "WARM", "SUPPLY_CLAMP", "WRITE", "OUTPUT_UNAV",
              "STALE_t_out"),
    "house": ("VENT", "BLANK", "REGIME", "REGIME_OLD", "WARM", "STALE_t_out"),
    "elec": ("HW", "HEATER", "VENT", "BLANK", "REGIME", "REGIME_OLD"),
    "capacity": ("HW", "HEATER", "VENT", "BLANK", "REGIME"),
    "dm": ("HEATER", "VENT", "BLANK", "REGIME", "STALE_dm"),
}  # fmt: skip


@dataclass(frozen=True)
class Priors:
    house: HouseParams
    curve: CurveParams
    elec: ElecParams
    dm: DmParams
    pump_type: str = "other"
    tau_h: float = PRIOR_TAU_H


# --- helpers ----------------------------------------------------------------------------------------------


def _nanmean(x: np.ndarray) -> float | None:
    x = x[np.isfinite(x)]
    return float(x.mean()) if len(x) else None


def _col(bins: TrainingBins, name: str) -> np.ndarray:
    return bins.cols.get(name, np.full(len(bins.t), math.nan))


def _ffill(x: np.ndarray) -> np.ndarray:
    """Forward then backward fill of NaN."""
    x = np.asarray(x, dtype=float)
    ok = np.isfinite(x)
    if not ok.any():
        return x.copy()
    idx = np.where(ok, np.arange(len(x)), 0)
    np.maximum.accumulate(idx, out=idx)
    out = x[idx]
    first = int(np.argmax(ok))
    out[:first] = x[first]
    return out


def _clip(v: float, box: tuple[float, float]) -> float:
    return min(box[1], max(box[0], v))


def regular(bins: TrainingBins) -> TrainingBins:
    """The bins on a contiguous 15-min grid; hourly rows fill their four quarters (`coarse` = 1)."""
    n_old = len(bins.t)
    if n_old == 0:
        return TrainingBins(bins.t.copy(), bins.dt_h.copy(), {**bins.cols, "coarse": np.empty(0)})
    t0 = int(bins.t[0])
    steps = np.maximum(np.rint(bins.dt_h / _Q_H).astype(np.int64), 1)
    end = int(bins.t[-1]) + int(steps[-1]) * SLOT_S
    n = (end - t0) // SLOT_S
    first = (bins.t - t0) // SLOT_S
    within = np.arange(steps.sum()) - np.repeat(np.cumsum(steps) - steps, steps)
    target = np.repeat(first, steps) + within
    cols = {}
    for name, v in {**bins.cols, "coarse": (steps > 1).astype(float)}.items():
        out = np.full(n, math.nan)
        out[target] = np.repeat(v, steps)
        cols[name] = out
    return TrainingBins(t=t0 + SLOT_S * np.arange(n, dtype=np.int64), dt_h=np.full(n, _Q_H), cols=cols)


def local_hours(t: np.ndarray, tz: str) -> np.ndarray:
    """Local hour of day per timestamp."""
    hours = np.asarray(t, dtype=np.int64) // HOUR_S
    uniq, inv = np.unique(hours, return_inverse=True)
    lut = np.array([local_parts(int(h) * HOUR_S, tz)[0] // 60 for h in uniq], dtype=np.int64)
    return lut[inv].reshape(np.shape(t))


def _supply(bins: TrainingBins, curve: CurveParams | None = None) -> np.ndarray:
    """Supply for the house: calculated, else heating-only measured supply, else the fitted curve.

    Since v0.2 the calculated supply comes first: the house model credits a hot-water slot with the heating
    demand on the calculated supply (the heat is repaid through degree minutes), so the measured supply
    after a cycle - above the curve while DM recovers - would count that repayment a second time. It is
    also the supply the planner plans with."""
    ts_meas, ts_calc, hw = _col(bins, "ts_meas"), _col(bins, "ts_calc"), np.nan_to_num(_col(bins, "hw"))
    heating_meas = np.where(hw < ELEC_HW_MAX, ts_meas, np.nan)
    ts = np.where(np.isfinite(ts_calc), ts_calc, heating_meas)
    ts = np.where(np.isfinite(ts), ts, ts_meas)
    if curve is not None and not curve.prior_only:
        tf = lowpass(_col(bins, "t_out"), _Q_H, curve.tau_f_h)
        est = np.clip(absolute(curve, tf, _col(bins, "offset")), curve.ts_min, curve.ts_max)
        ts = np.where(np.isfinite(ts), ts, est)
    return ts


def _hours_col(bins: TrainingBins) -> np.ndarray:
    h = bins.cols.get("hour")
    return (bins.t // HOUR_S % 24) if h is None else np.nan_to_num(h).astype(np.int64)


def _indoor(bins: TrainingBins) -> np.ndarray:
    return np.where(np.isfinite(t := _col(bins, "t_in")), t, T_REF)


def indoor_track(bins: TrainingBins, events: IndoorEvents) -> np.ndarray:
    """Per-bin indoor temperature: mean over sensors of their reports interpolated at the bin middle."""
    mid = bins.t + SLOT_S / 2
    tracks = []
    for sid in np.unique(events.sensor):
        sel = events.sensor == sid
        tracks.append(np.interp(mid, events.t[sel], events.value[sel]))
    if not tracks:
        return np.full(len(bins.t), math.nan)
    return np.mean(tracks, axis=0)


# --- priors and calibration -------------------------------------------------------------------------------


def _equilibrium(
    k: float, t: float, t_o: float, t_s: float, s: float, t_adj: float, hw: float
) -> HouseParams:
    """House prior whose steady state matches the operating point."""
    d_o = t - t_o
    u = max(t_s - t, 0.0) if hw < 1.0 else 0.0  # hot-water heat is repaid via DM (thermal.step_exact)
    has_adj = math.isfinite(t_adj)
    e = PRIOR_E_FRAC * k * d_o / (d_o + u) if has_adj and d_o + u > 0 else 0.0
    t_adj = t_adj if has_adj else t
    if d_o + u > 0:
        a = ((k - e) * u + e * (t_adj - t) + PRIOR_C * s + PRIOR_D0) / (d_o + u)
        b = k - e - a
        if b < BOX_B[0]:  # gains explain the balance: drop them and the adjacent term
            e = 0.0
            a = k * u / (d_o + u)
            b = k - a
    else:
        a = b = k / 2
    a, b, e = _clip(a, BOX_A), _clip(b, BOX_B), _clip(e, BOX_E)
    d = _clip(a * d_o - e * (t_adj - t) - b * u - PRIOR_C * s, BOX_D)  # restores the balance exactly
    return HouseParams(a=a, b=b, c=PRIOR_C, d=d, w=0.0, e=e)


def default_priors(
    pump_type: str, design_heat_kw: float, tau_h: float, has_adjacent: bool, gain: float = CURVE_G
) -> Priors:
    """Generic priors at a default operating point (T 20, To 0, Ts 35, no sun); `gain` = offset_gain_hint."""
    t, t_o, t_s = T_REF, 0.0, 35.0
    house = _equilibrium(1.0 / tau_h, t, t_o, t_s, 0.0, t if has_adjacent else math.nan, 0.0)
    cop, gamma, gamma_out, eta = ELEC.get(pump_type, ELEC["other"])
    return Priors(
        house=house,
        curve=CurveParams(
            beta0=t_s - CURVE_S * (T_REF - t_o),
            s=CURVE_S,
            g=gain,
            tau_f_h=CURVE_TAU_F_H,
            ts_min=CURVE_TS_MIN,
            ts_max=CURVE_TS_MAX,
            bias_tau_h=math.inf,
            prior_only=True,
        ),
        elec=ElecParams(
            p0=P0_KW,
            k_e=design_heat_kw / (cop * U_DESIGN_K),
            gamma=gamma,
            gamma_out=gamma_out,
            eta=eta,
            u_cap_ref=_ucap_prior(pump_type, t_s - t),
            cap_factor=(1.0,) * 24,
            p_hw=P_HW_KW,
            cop_ref=cop,
        ),
        dm=DmParams(
            enabled=False,
            heater_start=DM_PRIOR.get(pump_type, DM_PRIOR["default"]),
            heater_hyst=DM_HYST,
            k_cap=K_CAP,
            k_hw=K_HW,
            k_hw_ts=K_HW_TS,
            hw_return_c=HW_RETURN_C,
            k_rec=K_REC,
            dm_max=0.0,
            heater_step_kw=HEATER_STEP_KW,
            heater_steps=HEATER_STEPS,
            rho_no_dm=RHO_NO_DM.get(pump_type, RHO_NO_DM["default"]),
        ),
        pump_type=pump_type,
        tau_h=tau_h,
    )


def _ucap_prior(pump_type: str, u_op: float, headroom: float | None = None) -> float:
    """Capacity as lift (K) for an exhaust-air pump: the operating lift times a factor, within bounds.

    The factor is the pump's frequency headroom when it is known (see `_freq_headroom`), else 1.3.
    """
    if pump_type != "exhaust_air":
        return math.inf
    factor, lo, hi = UCAP_EXHAUST
    if headroom is not None:
        factor = min(UCAP_HEADROOM[1], max(UCAP_HEADROOM[0], headroom))
    return min(hi, max(lo, factor * u_op))


def _freq_headroom(bins: TrainingBins, sel: np.ndarray) -> float | None:
    """max_freq / median running frequency over the heating rows in `sel`, or None without the data."""
    freq, max_freq = _col(bins, "freq"), _col(bins, "max_freq")
    run = sel & (np.nan_to_num(freq) > 5.0)
    f_max = _median(max_freq[sel])
    if run.sum() < UCAP_HEADROOM_MIN_ROWS or not math.isfinite(f_max):
        return None
    f_run = float(np.median(freq[run]))
    return f_max / f_run if f_run > 0 else None


def _window(bins: TrainingBins, now: int) -> np.ndarray:
    """Heating-only rows of the last 48 h, else the last 24 h of whatever data exists (LTS)."""
    hw, aux = np.nan_to_num(_col(bins, "hw")), np.nan_to_num(_col(bins, "aux_kw"))
    heating = (hw < 0.5) & (aux <= HEATER_ON_AUX_KW) & np.isfinite(_col(bins, "t_out"))
    sel = heating & (bins.t >= now - 2 * _DAY_S) & (bins.t < now)
    if sel.any() or not len(bins.t):
        return sel
    return np.isfinite(_col(bins, "t_out")) & (bins.t >= bins.t[-1] - _DAY_S)


def calibrate(bins: TrainingBins, events: IndoorEvents, pri: Priors, now: int) -> Priors:
    """Day-1 prior calibrated to the current operating point."""
    sel = _window(bins, now)
    recent = (events.t >= now - 2 * _DAY_S) & (events.t <= now)
    if not recent.any() and len(events.t):
        recent = events.t >= events.t[-1] - _DAY_S
    t = (_nanmean(events.value[recent]) if len(events.t) else None) or T_REF
    t_o = _nanmean(_col(bins, "t_out")[sel])
    t_s = _nanmean(_supply(bins)[sel])  # the supply the house fit uses
    t_o = 0.0 if t_o is None else t_o
    t_s = 35.0 if t_s is None else t_s
    ghi = _nanmean(_col(bins, "ghi")[sel]) or 0.0
    hw = _nanmean(_col(bins, "hw")[sel]) or 0.0
    t_adj = _nanmean(_col(bins, "t_adj")[sel])
    house = _equilibrium(1.0 / pri.tau_h, t, t_o, t_s, ghi, math.nan if t_adj is None else t_adj, hw)

    curve = pri.curve
    ts_c, t_out, off = _col(bins, "ts_calc"), _col(bins, "t_out"), _col(bins, "offset")
    last = np.flatnonzero(np.isfinite(ts_c) & np.isfinite(t_out) & np.isfinite(off))
    if len(last):
        step_h = np.diff(bins.t.astype(float), prepend=bins.t[0] - SLOT_S) / HOUR_S
        tf = lowpass(t_out, step_h, curve.tau_f_h)[last[-1]]
        curve = replace(curve, beta0=float(ts_c[last[-1]] - curve.s * (T_REF - tf) - curve.g * off[last[-1]]))

    elec = replace(pri.elec, u_cap_ref=_ucap_prior(pri.pump_type, t_s - t, _freq_headroom(bins, sel)))
    power = _power(bins)
    use = sel & (np.nan_to_num(_col(bins, "hw")) < ELEC_HW_MAX) & np.isfinite(power)
    ts_rows = np.where(np.isfinite(ts_c), ts_c, _col(bins, "ts_meas"))[use]
    u_eff = np.minimum(np.maximum(ts_rows - t, 0.0), elec.u_cap_ref)
    # v0.4.7: the whole power model per unit k_e (v0.4.6 left out the load term η·u/ucap and γ_out, which set
    # k_e ~15-25 % high: the prior's energy over the fit hours +26 % in the field)
    unit = replace(elec, p0=0.0, k_e=1.0)
    t_out_rows = np.nan_to_num(_col(bins, "t_out")[use], nan=7.0)
    denom = float(np.mean(elec_kw(u_eff, ts_rows, t_out_rows, elec.u_cap_ref, unit))) if use.any() else 0.0
    if denom > 0.5:
        k_e = (float(np.mean(power[use])) - elec.p0) / denom
        lo, hi = ELEC_KE_RANGE
        elec = replace(elec, k_e=min(hi * pri.elec.k_e, max(lo * pri.elec.k_e, k_e)))
    dm = replace(pri.dm, enabled=_dm_days(bins, np.ones(len(bins.t), dtype=bool)) >= DM_MIN_DAYS)
    return replace(pri, house=house, curve=curve, elec=elec, dm=dm)


def _power(bins: TrainingBins) -> np.ndarray:
    comp = _col(bins, "comp_kw")
    return comp if np.isfinite(comp).any() else _col(bins, "p_hp_kw")


def _dm_days(bins: TrainingBins, ok: np.ndarray) -> float:
    dm = _col(bins, "dm")
    good = ok & np.isfinite(dm) & ~_flatline(bins.t, dm)
    return float(bins.dt_h[good].sum() / 24.0)


# --- masks ------------------------------------------------------------------------------------------------


def _flatline(t: np.ndarray, x: np.ndarray) -> np.ndarray:
    """Rows inside a run of exactly equal values lasting ≥ FLATLINE_H (a frozen input)."""
    out = np.zeros(len(x), dtype=bool)
    if len(x) < 2:
        return out
    change = np.concatenate([[True], (x[1:] != x[:-1]) | ~np.isfinite(x[1:])])
    run = np.cumsum(change)
    starts = np.flatnonzero(change)
    ends = np.concatenate([starts[1:], [len(x)]]) - 1
    span = t[ends] - t[starts] + SLOT_S
    long = (span >= FLATLINE_H * HOUR_S) & np.isfinite(x[starts])
    return long[run - 1]


def _shift(m: np.ndarray) -> np.ndarray:
    return np.concatenate([[False], m[:-1]])


def build_masks(
    bins: TrainingBins,
    regime_breaks: Sequence[int],
    training_since: int | None,
    curve: CurveParams | None = None,
) -> dict[str, np.ndarray]:
    """Boolean masks per bin, True = the condition applies; each fit picks what it excludes.

    The DEFROST condition is folded into VENT: the sampler sets `vent_ok` to 0 during a defrost, and
    VENT is extended by one bin (≥ 10 min) after any not-OK time.
    """
    t = bins.t
    hw = np.nan_to_num(_col(bins, "hw"))
    vent = _col(bins, "vent_ok")
    vent_bad = np.isfinite(vent) & (vent < 0.999)
    t_out, off = _col(bins, "t_out"), _col(bins, "offset")
    ts_calc = _col(bins, "ts_calc")
    finite_any = np.isfinite(t_out) | np.isfinite(ts_calc) | np.isfinite(_col(bins, "ts_meas"))
    lo = curve.ts_min if curve else CURVE_TS_MIN
    hi = curve.ts_max if curve else CURVE_TS_MAX
    d_off = np.abs(np.diff(off, prepend=math.nan))
    change = (np.nan_to_num(_col(bins, "wrote")) > 0) | (d_off > 1e-6)
    masks = {
        "HW": (hw > 0.5) | _shift(hw > 0),
        "HEATER": np.nan_to_num(_col(bins, "aux_kw")) > HEATER_ON_AUX_KW,
        "VENT": vent_bad | _shift(vent_bad),
        "WARM": np.nan_to_num(t_out, nan=-math.inf) > CURVE_MAX_T_OUT,
        "BLANK": ~finite_any & ~np.isfinite(off),
        "OUTPUT_UNAV": ~np.isfinite(off),
        "SUPPLY_CLAMP": (ts_calc <= lo + CURVE_CLAMP_MARGIN) | (ts_calc >= hi - CURVE_CLAMP_MARGIN),
        "WRITE": change | _shift(change),
    }
    for name in _STALE_COLS:
        x = _col(bins, name)
        stale = ~np.isfinite(x)
        if name in _FLATLINE_COLS:
            stale |= _flatline(t, x)
        masks[f"STALE_{name}"] = stale
    breaks = np.sort(np.asarray(list(regime_breaks), dtype=np.int64))
    in_bin = np.searchsorted(breaks, t) < np.searchsorted(breaks, t + SLOT_S)  # a break in [t, t + 15 min)
    old = t < training_since if training_since is not None else np.zeros(len(t), dtype=bool)
    masks["REGIME"] = old | in_bin
    seg = segments_from_breaks(t, breaks)
    present = ~old & np.isfinite(t_out)
    chosen = int(seg[present].max()) if present.any() else 0
    for sid in sorted(set(seg[present].tolist()), reverse=True):
        if bins.dt_h[present & (seg == sid)].sum() >= REGIME_MIN_H:
            chosen = sid
            break
    masks["REGIME_OLD"] = seg != chosen
    return masks


def usable(masks: dict[str, np.ndarray], fit: str) -> np.ndarray:
    """Rows a fit may use: none of its excluded masks applies."""
    names = _EXCLUDE[fit]
    out = np.ones(len(next(iter(masks.values()))), dtype=bool)
    for name in names:
        out &= ~masks[name]
    return out


# --- indoor sensors ---------------------------------------------------------------------------------------


def sensor_quantisation(events: IndoorEvents) -> dict[str, tuple[float, float, float]]:
    """id -> (q, q_r, median report interval h) from real reports; priors until 10 changes exist."""
    out = {}
    for sid in np.unique(events.sensor).tolist():
        sel = (events.sensor == sid) & (events.extra_var == 0)
        t, v = events.t[sel], events.value[sel]
        interval = float(np.median(np.diff(t))) / HOUR_S if len(t) >= 2 else math.nan
        dv = np.abs(np.diff(v))
        dv = dv[dv > 1e-9]
        if len(dv) >= EST_Q_MIN_EVENTS:
            q = max(float(np.percentile(dv, 25)), EST_Q_MIN)
            q_r = max(float(np.percentile(dv, 75)), q)
        else:
            q, q_r = EST_Q_PRIOR, EST_QR_PRIOR
        out[sid] = (q, q_r, interval)
    return out


# --- house ------------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Drv:
    """House drivers per bin, gaps filled; `fin` marks bins with measured outdoor and supply."""

    t_out: np.ndarray
    ts: np.ndarray
    ghi: np.ndarray
    wind: np.ndarray
    t_adj: np.ndarray
    hw: np.ndarray
    ucap: np.ndarray
    rho: np.ndarray
    fin: np.ndarray
    ghi_reg: np.ndarray | None = (
        None  # v0.4.4: the radiation regressor (GHI minus its daily profile); None = ghi
    )


def _house_drivers(bins: TrainingBins, curve: CurveParams | None, elec: ElecParams) -> _Drv:
    t_out, ts = _col(bins, "t_out"), _supply(bins, curve)
    cf = np.asarray(elec.cap_factor)
    return _Drv(
        t_out=_ffill(t_out),
        ts=_ffill(ts),
        ghi=np.nan_to_num(_col(bins, "ghi")),
        wind=np.nan_to_num(_col(bins, "wind")),
        t_adj=_ffill(_col(bins, "t_adj")),
        hw=np.clip(np.nan_to_num(_col(bins, "hw")), 0.0, 1.0),
        ucap=elec.u_cap_ref * cf[_hours_col(bins) % 24],
        rho=(np.nan_to_num(_col(bins, "aux_kw")) > HEATER_ON_AUX_KW).astype(float),
        fin=np.isfinite(t_out) & np.isfinite(ts),
    )


def _integrands(drv: _Drv, t_hat: np.ndarray) -> np.ndarray:
    """Per-bin regressors (rates per hour) for θ = (a, b, c, d, w, e), shape (bins, 6)."""
    d_o = drv.t_out - t_hat
    du = np.maximum(drv.ts - t_hat, 0.0)
    ucap = np.where(drv.hw >= 1.0, 0.0, (1.0 - drv.hw) * np.where(drv.hw >= 1.0, 0.0, drv.ucap))
    u_eff = np.minimum(du, ucap)  # thermal.step_exact: capacity left after hot water
    u_del = u_eff + drv.rho * (1.0 - drv.hw) * (du - u_eff)
    adj = np.nan_to_num(drv.t_adj - t_hat)
    ghi = drv.ghi if drv.ghi_reg is None else drv.ghi_reg
    return np.column_stack([d_o, u_del, ghi, np.ones(len(d_o)), drv.wind * d_o, adj])


def _step1(T: float, i: int, drv: _Drv, p: HouseParams, h: float) -> float:
    """Exact 1R1C step from T for h hours with bin i's drivers; regime chosen at the start."""
    wind, t_out, ts, hw = drv.wind[i], drv.t_out[i], drv.ts[i], drv.hw[i]
    a1 = p.a + p.w * wind
    k = a1
    r = a1 * t_out + p.c * drv.ghi[i] + p.d
    t_adj = drv.t_adj[i]
    if p.e and math.isfinite(t_adj):
        k += p.e
        r += p.e * t_adj
    if ts > T:
        bh = p.b
        ucap = 0.0 if hw >= 1.0 else (1.0 - hw) * drv.ucap[i]  # thermal.step_exact: capacity after hot water
        if ts - T > ucap:
            rho = drv.rho[i] * (1.0 - hw)
            k += rho * bh
            r += bh * (1.0 - rho) * ucap + rho * bh * ts
        else:
            k += bh
            r += bh * ts
    eq = r / k
    return eq + (T - eq) * math.exp(-k * h)


def _run(
    t0: int, n: int, drv: _Drv, p: HouseParams, resets: list[tuple[int, float]], queries: np.ndarray
) -> np.ndarray:
    """Simulate over the grid, resetting T at `resets` (time, value); T just before each query time.

    T is unknown (NaN) before the first reset; queries past the grid get the final value.
    """
    out = np.full(len(queries), math.nan)
    order = np.argsort(queries, kind="stable")
    q_t = np.asarray(queries, dtype=float)[order].tolist()
    resets = sorted(resets)
    lists = _Drv(*(None if (v := getattr(drv, f.name)) is None else v.tolist() for f in fields(_Drv)))
    end = t0 + n * SLOT_S
    qi = ri = 0
    temp = math.nan
    cur = float(t0)
    while True:
        i = min(n - 1, int((cur - t0) // SLOT_S))
        nxt = min(
            q_t[qi] if qi < len(q_t) else end,
            resets[ri][0] if ri < len(resets) else end,
            t0 + (i + 1) * SLOT_S,
            end,
        )
        if nxt > cur:
            if math.isfinite(temp):
                temp = _step1(temp, i, lists, p, (nxt - cur) / HOUR_S)
            cur = nxt
        while qi < len(q_t) and q_t[qi] <= cur:
            out[order[qi]] = temp
            qi += 1
        while ri < len(resets) and resets[ri][0] <= cur:
            temp = resets[ri][1]
            ri += 1
        if cur >= end:
            out[order[qi:]] = temp
            return out


def _bin_means(t_ev: np.ndarray, v_ev: np.ndarray, t0: int, n: int) -> tuple[np.ndarray, np.ndarray]:
    """15-min means of a step-held, densely reporting sensor and whether each bin is covered."""
    edges = t0 + SLOT_S * np.arange(n + 1)
    g_ev = np.concatenate([[0.0], np.cumsum(v_ev[:-1] * np.diff(t_ev))])
    k = np.searchsorted(t_ev, edges, side="right") - 1
    kc = np.maximum(k, 0)
    g = g_ev[kc] + v_ev[kc] * (edges - t_ev[kc])
    means = np.diff(g) / SLOT_S
    ok = (k[:-1] >= 0) & (edges[1:] - t_ev[np.maximum(k[1:], 0)] <= 2 * DENSE_MAX_INTERVAL_MIN * 60)
    return np.where(ok, means, math.nan), ok


def _cum_at(cum: np.ndarray, x: np.ndarray, t0: int, tau: np.ndarray) -> np.ndarray:
    """∫ of the per-bin rate x (per hour) from t0 to tau, with partial bins; `cum` = cumsum with leading 0."""
    n = len(x)
    rel = np.asarray(tau, dtype=float) - t0
    j = np.clip((rel // SLOT_S).astype(np.int64), 0, n - 1)
    frac = np.clip(rel / SLOT_S - j, 0.0, 1.0)
    if x.ndim == 2:
        return cum[j] + frac[:, None] * x[j] * _Q_H
    return cum[j] + frac * x[j] * _Q_H


@dataclass(frozen=True, slots=True)
class _Pairs:
    """One sensor's rows: report pairs (t1, v1) → (t2, v2) with extra variance, and all its reports."""

    t1: np.ndarray
    v1: np.ndarray
    t2: np.ndarray
    v2: np.ndarray
    extra: np.ndarray
    q: float
    t_all: np.ndarray
    v_all: np.ndarray


def _sensor_pairs(
    bins: TrainingBins, events: IndoorEvents, quant: dict[str, tuple[float, float, float]]
) -> tuple[list[_Pairs], dict[str, str]]:
    """Sparse event pairs (1–24 h) per sensor, or 1-h pairs of 15-min means for dense sensors."""
    t0, n = int(bins.t[0]), len(bins.t)
    pairs, modes = [], {}
    for sid, (q, _, interval_h) in quant.items():
        sel = events.sensor == sid
        t_ev, v_ev, extra = events.t[sel], events.value[sel], events.extra_var[sel]
        if len(t_ev) < 2:
            continue
        if math.isfinite(interval_h) and interval_h * 60 <= DENSE_MAX_INTERVAL_MIN:
            modes[sid] = "dense"
            means, ok = _bin_means(t_ev, v_ev, t0, n)
            mid = bins.t + SLOT_S // 2
            lag = HOUR_S // SLOT_S
            idx = np.flatnonzero(ok[:-lag] & ok[lag:])
            pairs.append(
                _Pairs(
                    mid[idx],
                    means[idx],
                    mid[idx + lag],
                    means[idx + lag],
                    np.zeros(len(idx)),
                    q,
                    mid[ok],
                    means[ok],
                )
            )
        else:
            modes[sid] = "sparse"
            i1, i2 = _spaced_pairs(t_ev)
            pairs.append(_Pairs(t_ev[i1], v_ev[i1], t_ev[i2], v_ev[i2], extra[i1] + extra[i2], q, t_ev, v_ev))
    return pairs, modes


def _spaced_pairs(t_ev: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Consecutive, non-overlapping report pairs 1-24 h apart (SPARSE_DT_H), skipping reports in between.

    A sensor reporting every 20-40 min (too slow for the dense 15-min means) used to lose almost every pair
    to the 1-h minimum; pairing each report with the first one at least 1 h later keeps its information.
    For reports already ≥ 1 h apart this is the plain consecutive pairing.
    """
    lo, hi = SPARSE_DT_H[0] * HOUR_S, SPARSE_DT_H[1] * HOUR_S
    i1, i2 = [], []
    i, n = 0, len(t_ev)
    while i < n - 1:
        j = int(np.searchsorted(t_ev, t_ev[i] + lo, side="left"))
        if j >= n:
            break
        if t_ev[j] - t_ev[i] <= hi:
            i1.append(i)
            i2.append(j)
        i = j
    return np.asarray(i1, dtype=np.int64), np.asarray(i2, dtype=np.int64)


def _normalise_weights(parts: list[tuple[np.ndarray, np.ndarray, np.ndarray]]) -> list[np.ndarray]:
    """Per-sensor row weights scaled down so no sensor's total weight exceeds the median sensor's total.

    A frequent sensor yields many more rows (and overlapping, correlated ones in dense mode) than a 6-h
    one; uncapped it would decide the fit alone. With one sensor, or sensors of similar weight, nothing
    changes.
    """
    totals = np.array([float(w.sum()) for _, _, w in parts])
    if len(parts) < 2 or not (totals > 0).any():
        return [w for _, _, w in parts]
    ref = float(np.median(totals[totals > 0]))
    return [
        w * (min(1.0, ref / tot) if tot > 0 else 1.0) for (_, _, w), tot in zip(parts, totals, strict=True)
    ]


def _track(bins: TrainingBins, drv: _Drv, p: HouseParams | None, pr: _Pairs) -> np.ndarray:
    """T̂ at bin middles: linear between reports (first pass), or simulated with θ from each report and
    linearly corrected to end at the next one (later passes)."""
    mid = bins.t + SLOT_S / 2
    times, values = pr.t_all, pr.v_all
    lin = np.interp(mid, times, values)
    if p is None:
        return lin
    resets = list(zip(times.astype(np.int64).tolist(), values.tolist(), strict=True))
    sim = _run(int(bins.t[0]), len(bins.t), drv, p, resets, np.concatenate([mid, times]))
    sim_mid, pre = sim[: len(mid)], sim[len(mid) :]  # pre: value reached just before each report
    mis = np.nan_to_num(values - pre)
    k = np.clip(np.searchsorted(times, mid, side="right") - 1, 0, len(times) - 1)
    k1 = np.minimum(k + 1, len(times) - 1)
    span = np.maximum(times[k1] - times[k], 1)
    corr = np.where(k1 > k, mis[k1] * (mid - times[k]) / span, 0.0)
    inside = (mid >= times[0]) & (mid <= times[-1])
    return np.where(inside & np.isfinite(sim_mid), sim_mid + corr, lin)


def _rows(
    bins: TrainingBins, drv: _Drv, ok: np.ndarray, pr: _Pairs, p: HouseParams | None, span: tuple[int, int]
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(X, y, weights) of one sensor's pairs with ≥ 75 % valid bins inside the fitted regime."""
    t0 = int(bins.t[0])

    def integral(x: np.ndarray, t1: np.ndarray, t2: np.ndarray) -> np.ndarray:
        cum = np.concatenate([np.zeros((1, *x.shape[1:])), np.cumsum(x * _Q_H, axis=0)])
        return _cum_at(cum, x, t0, t2) - _cum_at(cum, x, t0, t1)

    dt_h = (pr.t2 - pr.t1) / HOUR_S
    fin = drv.fin.astype(float)
    covered = integral(fin, pr.t1, pr.t2)
    keep = (integral(ok.astype(float), pr.t1, pr.t2) >= SPARSE_VALID_SHARE * dt_h) & (covered > 0)
    keep &= (pr.t1 >= span[0]) & (pr.t2 <= span[1])
    t1, t2, dt_h, covered = pr.t1[keep], pr.t2[keep], dt_h[keep], covered[keep]
    x = np.nan_to_num(_integrands(drv, _track(bins, drv, p, pr))) * fin[:, None]
    xi = integral(x, t1, t2) * (dt_h / covered)[:, None]
    xi[:, 3] = dt_h
    live = integral(np.nan_to_num(_col(bins, "mode_live")), t1, t2) / dt_h
    w = 1.0 / (pr.q**2 / 6 + pr.extra[keep] + HOUSE_ROW_VAR_PER_H * dt_h)
    return xi, pr.v2[keep] - pr.v1[keep], w * np.where(live >= 0.5, LIVE_ROW_WEIGHT, 1.0)


def ghi_split(bins: TrainingBins, ghi: np.ndarray, ok: np.ndarray) -> tuple[np.ndarray, float, dict]:
    """v0.4.4: (GHI minus its mean hour-of-day profile, the profile's mean over the usable bins, report).

    Daytime internal gains (cooking, occupancy, hot water) follow the clock as the sun does; regressed on GHI
    itself, c absorbs them (field: c 3.5 × the prior, worth ~11 K of outdoor temperature at a December noon).
    On the anomaly only the day-to-day variation of the sun can load on c; the mean daily pattern goes to d
    (the caller moves c × the profile's mean back out of it). The report says whether that variation is
    there: enough clear and overcast days, GHI not just its own daily profile (`ghi_identifiable`)."""
    hours = _hours_col(bins) % 24
    sel = ok & np.isfinite(ghi)
    prof = np.zeros(24)
    for h in range(24):
        m = sel & (hours == h)
        prof[h] = float(ghi[m].mean()) if m.any() else 0.0
    expected = prof[hours]
    anom = np.where(np.isfinite(ghi), ghi - expected, 0.0)
    report: dict = {
        "ghi_identifiable": False,
        "ghi_day_corr": None,
        "ghi_clear_days": 0,
        "ghi_overcast_days": 0,
    }
    if not sel.any() or float(np.var(ghi[sel])) <= 0:
        return anom, 0.0, report
    a, b = ghi[sel], expected[sel]
    corr = float(np.corrcoef(a, b)[0, 1]) if float(np.var(b)) > 0 else 1.0
    day = bins.t // 86400
    per_h = max(1, round(1.0 / float(np.median(bins.dt_h)))) if len(bins.dt_h) else 4
    clear = overcast = 0
    daylight = sel & (expected > GHI_DAYTIME_MIN)
    for dd in np.unique(day[daylight]):
        m = daylight & (day == dd)
        if m.sum() < 0.5 * float((prof > GHI_DAYTIME_MIN).sum()) * per_h:  # half the day's daylight bins
            continue
        ratio = float(ghi[m].sum() / max(expected[m].sum(), 1e-9))
        clear += ratio >= GHI_CLEAR_RATIO
        overcast += ratio <= GHI_OVERCAST_RATIO
    report.update(
        ghi_day_corr=round(corr, 3), ghi_clear_days=int(clear), ghi_overcast_days=int(overcast),
        ghi_identifiable=bool(clear >= GHI_CONTRAST_DAYS and overcast >= GHI_CONTRAST_DAYS
                              and corr <= GHI_DAY_CORR_MAX),
    )  # fmt: skip
    w = bins.dt_h[sel]
    return anom, float((expected[sel] * w).sum() / w.sum()), report


def fit_house(
    bins: TrainingBins,
    events: IndoorEvents,
    masks: dict[str, np.ndarray],
    prior: HouseParams,
    curve: CurveParams,
    elec: ElecParams,
    reasons: list[str] | None = None,
    info: dict | None = None,
) -> tuple[HouseParams, np.ndarray]:
    """Ridge fit of θ = (a, b, c, d, w, e) on report pairs in 2 passes.

    Returns (params, posterior covariance in θ order); on rejection the prior and an empty array, with
    the reason appended to `reasons`. `info` receives rows, valid hours and sensor modes.
    """
    reasons = reasons if reasons is not None else []
    info = info if info is not None else {}
    info.update(rows=0, valid_hours=0.0, modes={}, rows_per_sensor={})

    def reject(reason: str) -> tuple[HouseParams, np.ndarray]:
        reasons.append(reason)
        return prior, np.empty((0, 0))

    if not len(bins.t) or not len(events.t):
        return reject("house_few_hours")
    drv = _house_drivers(bins, curve, elec)
    ok = usable(masks, "house") & drv.fin
    info["valid_hours"] = float(bins.dt_h[ok].sum())
    quant = sensor_quantisation(events)
    pairs, info["modes"] = _sensor_pairs(bins, events, quant)
    pair_ids = [sid for sid in quant if sid in info["modes"]]  # the order of `pairs`
    if info["valid_hours"] < HOUSE_MIN_HOURS:
        return reject("house_few_hours")
    seg_t = bins.t[~masks["REGIME_OLD"]]
    span = (int(seg_t.min()), int(seg_t.max()) + SLOT_S) if len(seg_t) else (0, 0)
    theta0 = np.array([getattr(prior, k) for k in _PARAMS])
    active = np.array(
        [True, True, bool(drv.ghi.any()), True, bool(drv.wind.any()), bool(np.isfinite(drv.t_adj).any())]
    )
    theta0[~active & np.isin(np.arange(6), (2, 5))] = 0.0  # no radiation / no adjacent zone: c, e = 0
    ghi_mean = 0.0
    if active[2]:  # v0.4.4: c from the day-to-day variation of the sun only; held at the prior without it
        anom, ghi_mean, ghi_rep = ghi_split(bins, drv.ghi, ok)
        info.update(ghi_rep)
        drv = replace(drv, ghi_reg=anom)
        if not ghi_rep["ghi_identifiable"]:
            active[2], theta0[2] = False, PRIOR_C
    p_track: HouseParams | None = None
    for _ in range(HOUSE_PASSES):
        parts = [_rows(bins, drv, ok, pr, p_track, span) for pr in pairs]
        x = np.vstack([pt[0] for pt in parts]) if parts else np.empty((0, 6))
        y = np.concatenate([pt[1] for pt in parts]) if parts else np.empty(0)
        w = np.concatenate(_normalise_weights(parts)) if parts else np.empty(0)
        info["rows"] = len(y)
        info["rows_per_sensor"] = {sid: len(pt[1]) for sid, pt in zip(pair_ids, parts, strict=True)}
        if len(y) < HOUSE_MIN_ROWS:
            return reject("house_few_rows")
        theta_fit = _ridge(x, y, w, theta0, active)
        theta = theta_fit.copy()
        theta[3] -= theta[2] * ghi_mean  # v0.4.4: d back to the model's form c·GHI + d (see ghi_split)
        p_track = HouseParams(*(_clip(float(v), _BOX[k]) for k, v in zip(_PARAMS, theta, strict=True)))
    for name, v in zip(_PARAMS, theta, strict=True):
        lo, hi = _BOX[name]
        if not lo <= v <= hi:
            return reject(f"house_out_of_box_{name}")
    tau = 1.0 / (theta[0] + theta[1] + theta[5])
    if not BOX_TAU_H[0] <= tau <= BOX_TAU_H[1]:
        return reject("house_out_of_box_tau")
    return HouseParams(*(float(v) for v in theta)), _posterior(x, y, w, theta_fit, theta0, active)


def _lambda(x: np.ndarray, w: np.ndarray, active: np.ndarray, hours: float) -> np.ndarray:
    kappa = np.array([HOUSE_KAPPA[k] for k in _PARAMS])
    return np.where(active, kappa * (24.0 / max(hours, 1.0)) * (w[:, None] * x**2).sum(axis=0), 0.0)


def _ridge(x: np.ndarray, y: np.ndarray, w: np.ndarray, theta0: np.ndarray, active: np.ndarray) -> np.ndarray:
    """Ridge with c, w, e ≥ 0: a column whose estimate goes negative is fixed at 0 and the rest refitted.

    Updates `theta0` and `active` in place for the fixed columns.
    """
    while True:
        theta = _ridge_solve(x, y, w, theta0, active)
        neg = active & (theta < 0) & np.isin(np.arange(6), _NONNEG)
        if not neg.any():
            return theta
        active &= ~neg
        theta0[neg] = 0.0


def _ridge_solve(
    x: np.ndarray, y: np.ndarray, w: np.ndarray, theta0: np.ndarray, active: np.ndarray
) -> np.ndarray:
    """θ = (XᵀWX + Λ)⁻¹(XᵀWy + Λθ₀) over the active columns, solved on RMS-scaled columns."""
    theta = theta0.copy()
    xa = x[:, active]
    y_res = y - x[:, ~active] @ theta0[~active]
    scale = np.sqrt((w[:, None] * xa**2).sum(axis=0) / w.sum())
    scale = np.where(scale > 0, scale, 1.0)
    xs = xa / scale
    lam = _lambda(x, w, active, float(x[:, 3].sum()))[active] / scale**2
    a = xs.T @ (xs * w[:, None]) + np.diag(lam)
    b = xs.T @ (w * y_res) + lam * theta0[active] * scale
    theta[active] = np.linalg.solve(a, b) / scale
    return theta


def _posterior(
    x: np.ndarray, y: np.ndarray, w: np.ndarray, theta: np.ndarray, theta0: np.ndarray, active: np.ndarray
) -> np.ndarray:
    """Posterior covariance of θ (zeros for fixed columns), scaled by the reduced chi-square."""
    xa = x[:, active]
    lam = _lambda(x, w, active, float(x[:, 3].sum()))[active]
    resid = y - x @ theta
    s2 = float((w * resid**2).sum() / max(len(y) - int(active.sum()), 1))
    cov = np.zeros((6, 6))
    inv = np.linalg.inv(xa.T @ (xa * w[:, None]) + np.diag(lam))
    cov[np.ix_(active, active)] = s2 * inv
    return cov


# --- electricity, capacity, DM, hot water -----------------------------------------------------------------


def fit_elec(
    bins: TrainingBins,
    masks: dict[str, np.ndarray],
    house: HouseParams,
    prior: ElecParams,
    reasons: list[str] | None = None,
    info: dict | None = None,
) -> ElecParams:
    """Hourly regression of P_comp on [1, u_eff·(1−γ_out(To−7)), u_eff·(Ts−35), u_eff²/ucap], pulled toward
    the prior by ELEC_PSEUDO_ROWS pseudo-rows that the prior model predicts at the observed inputs (a g-prior).

    v0.4.7, an identifiable form. With Ts = T_in + u, a near-constant indoor temperature and capacity, the γ
    and η features are both a u² term (field: feature correlation 0.86, condition number ~370; γ +0.028 took
    the curvature and η went to −0.24): the data fix p0, k_e and one curvature, not its split. So γ and η are
    fitted apart only when the data separate them (|corr| of their estimates < ELEC_SPLIT_CORR, `split`), else
    one curvature scale s on the prior's shape, γ = s·γ_prior and η = s·η_prior (`merged`). p0 is clamped into
    [0, 1] and a slightly negative curvature (≥ −ELEC_CURV_NEG) to 0, each with the rest refitted. The
    pseudo-rows come from the prior rescaled to the measured energy: they pull the shape, not the level.
    Accepted with k_e within ELEC_KE_RANGE × the prior, the curvature within the γ/η box and the predicted
    energy over the fit hours within ELEC_ENERGY_TOL of the measured; else the prior (`elec_out_of_range`,
    `elec_energy`). `info["elec_candidate"]` explains it: the candidate before the checks, the collinearity
    (`corr`, `cond`, `split_corr`), the free 4-parameter fit (`free`), both models' energy error, and (v0.4.5)
    the share of fitted hours whose u_eff the capacity clips.

    The indoor temperature comes from `bins.cols["t_in"]` (20 °C without it); `house` is not needed and is
    kept for the contract.
    """
    del house
    reasons = reasons if reasons is not None else []
    power = _power(bins)
    hw = _col(bins, "hw")
    p_hw = prior.p_hw
    full_hw = (hw >= 0.99) & np.isfinite(power)
    if full_hw.sum() >= 4:
        p_hw = float(np.median(power[full_hw]))
    ts = np.where(np.isfinite(_col(bins, "ts_calc")), _col(bins, "ts_calc"), _col(bins, "ts_meas"))
    ucap = prior.u_cap_ref * np.asarray(prior.cap_factor)[_hours_col(bins) % 24]
    u = np.minimum(np.maximum(ts - _indoor(bins), 0.0), ucap)
    g_out = 1.0 - prior.gamma_out * (_col(bins, "t_out") - 7.0)
    limited = bool(np.isfinite(ucap).any())
    load = u**2 / ucap if limited else np.zeros(len(u))
    feats = np.column_stack([np.ones(len(u)), u * g_out, u * (ts - 35.0), load])
    comp, freq = _col(bins, "comp_kw"), _col(bins, "freq")
    running = (np.nan_to_num(comp) > 0.1) | (np.nan_to_num(freq) > 5.0)
    if not (np.isfinite(comp).any() or np.isfinite(freq).any()):
        running = np.nan_to_num(power) > prior.p0 + 0.05
    ok = (
        usable(masks, "elec")
        & np.isfinite(power)
        & np.isfinite(feats).all(axis=1)
        & (np.nan_to_num(hw) < ELEC_HW_MAX)
    )
    hours, inv = np.unique(bins.t // HOUR_S, return_inverse=True)
    n_ok = np.bincount(inv, weights=ok.astype(float), minlength=len(hours))
    n_run = np.bincount(inv, weights=(ok & running).astype(float), minlength=len(hours))
    good = (n_ok >= 3) & (n_run > 0.5 * n_ok)
    p_new = replace(prior, p_hw=p_hw)
    if good.sum() < ELEC_MIN_ROWS:
        reasons.append("elec_few_rows")
        if info is not None:
            info["elec_candidate"] = {"hours": int(good.sum())}
        return p_new
    x = (
        np.column_stack(
            [np.bincount(inv, weights=np.where(ok, feats[:, j], 0.0), minlength=len(hours)) for j in range(4)]
        )[good]
        / n_ok[good, None]
    )
    y = np.bincount(inv, weights=np.where(ok, power, 0.0), minlength=len(hours))[good] / n_ok[good]
    fit = _ElecFit(x, y, n_ok[good] * _Q_H, prior, limited)
    if info is not None:
        clipped = ok & np.isfinite(ucap) & (np.maximum(ts - _indoor(bins), 0.0) >= ucap)
        info["elec_candidate"] = {
            **fit.report, "hours": int(good.sum()),
            "clipped_share": round(float(clipped.sum() / max(1, ok.sum())), 3),
        }  # fmt: skip
    if fit.rejected is not None:
        reasons.append("elec_energy" if fit.rejected == "energy" else "elec_out_of_range")
        return p_new
    return replace(p_new, p0=fit.p0, k_e=fit.k_e, gamma=fit.gamma, eta=fit.eta)


def _gprior(x: np.ndarray, y: np.ndarray, theta0: np.ndarray, act: np.ndarray) -> np.ndarray:
    """θ over the active columns, pulled toward θ0 by ELEC_PSEUDO_ROWS rows of the θ0 model at the observed
    inputs (a g-prior); the inactive columns stay at θ0."""
    theta = theta0.copy()
    xa = x[:, act]
    y_res = y - x[:, ~act] @ theta0[~act]
    gram = xa.T @ xa
    lam = ELEC_PSEUDO_ROWS / len(y)
    theta[act] = np.linalg.solve(
        (1.0 + lam) * gram + 1e-9 * np.diag(np.diag(gram)), xa.T @ y_res + lam * gram @ theta0[act]
    )
    return theta


def _clamped(x: np.ndarray, y: np.ndarray, theta0: np.ndarray, act: np.ndarray, curv: int | None,
             clamps: list[str]) -> np.ndarray:  # fmt: skip
    """`_gprior` with p0 (column 0) clamped into [0, 1] and, with `curv`, that column's coefficient ≥ 0 when
    it is only slightly negative (≥ −ELEC_CURV_NEG × k_e): each fixed at the bound with the rest refitted."""
    theta0, act = theta0.copy(), act.copy()
    theta = _gprior(x, y, theta0, act)
    for _ in range(2):
        if act[0] and not 0.0 <= theta[0] <= 1.0:
            theta0[0], act[0] = min(1.0, max(0.0, float(theta[0]))), False
            clamps.append("p0")
            theta = _gprior(x, y, theta0, act)
        if curv is not None and act[curv] and theta[1] > 0 and -ELEC_CURV_NEG * theta[1] <= theta[curv] < 0:
            theta0[curv], act[curv] = 0.0, False
            clamps.append("curvature")
            theta = _gprior(x, y, theta0, act)
    return theta


class _ElecFit:
    """The v0.4.7 electricity regression on hourly rows `x` (4 features), `y` (kW), `wh` (hours of data per
    row): the split or merged model, its clamps, checks and report (see `fit_elec`)."""

    def __init__(
        self, x: np.ndarray, y: np.ndarray, wh: np.ndarray, prior: ElecParams, limited: bool
    ) -> None:
        self.prior, self.rejected = prior, None
        cols = 4 if limited else 3
        e_meas = float((wh * y).sum())
        th_prior = np.array([prior.p0, prior.k_e, prior.k_e * prior.gamma, prior.k_e * prior.eta])[:cols]
        x = x[:, :cols]
        e_prior = float((wh * (x @ th_prior)).sum())
        # the pseudo-rows' model: the prior's shape at the measured level (p0 kept)
        base = prior.p0 * float(wh.sum())
        scale = (e_meas - base) / (e_prior - base) if e_prior - base > 1e-9 and e_meas > base else 1.0
        scale = min(ELEC_KE_RANGE[1], max(ELEC_KE_RANGE[0], scale))
        th0 = np.concatenate([[prior.p0], scale * th_prior[1:]])
        diag = _collinearity(x, limited)
        free_clamps: list[str] = []
        free = _clamped(x, y, th0, np.ones(cols, dtype=bool), None, free_clamps)
        self.report: dict = {"model": "merged", **diag, "free": _elec_values(free, limited, prior)}
        clamps: list[str] = []
        if limited and diag["split_corr"] is not None and abs(diag["split_corr"]) < ELEC_SPLIT_CORR and (
            _in_box(free, prior, limited)
        ):  # fmt: skip
            self.report["model"] = "split"
            theta, xm, clamps = free, x, free_clamps
            self.p0, self.k_e = float(theta[0]), float(theta[1])
            self.gamma, self.eta = float(theta[2] / theta[1]), float(theta[3] / theta[1])
            self.curvature = None
        else:
            shape = prior.gamma * x[:, 2] + (prior.eta * x[:, 3] if limited else 0.0)
            xm = np.column_stack([x[:, 0], x[:, 1], shape])
            act = np.array([True, True, bool(np.ptp(shape) > 1e-9)])
            theta = _clamped(xm, y, th0[[0, 1, 1]], act, 2 if act[2] else None, clamps)
            self.p0, self.k_e = float(theta[0]), float(theta[1])
            s = float(theta[2] / theta[1]) if theta[1] != 0 and act[2] else 1.0
            self.curvature = s
            self.gamma = s * prior.gamma
            self.eta = s * prior.eta if limited else prior.eta
        pred = float((wh * (xm @ theta)).sum())
        energy_err = pred / e_meas - 1.0 if e_meas > 0 else math.inf
        self.report.update({
            "p0": round(self.p0, 4), "k_e": round(self.k_e, 4), "gamma": round(self.gamma, 4),
            "eta": round(self.eta, 4) if limited else None,
            "curvature": round(self.curvature, 3) if self.curvature is not None else None,
            "clamped": sorted(set(clamps)), "kwh": round(e_meas, 1), "energy_err": round(energy_err, 4),
            "prior_energy_err": round(e_prior / e_meas - 1.0, 4) if e_meas > 0 else None,
        })  # fmt: skip
        lo, hi = ELEC_KE_RANGE
        if not lo * prior.k_e <= self.k_e <= hi * prior.k_e:
            self.rejected = "k_e"
        elif not (
            ELEC_GAMMA_RANGE[0] <= self.gamma <= ELEC_GAMMA_RANGE[1]
            and (not limited or ELEC_ETA_RANGE[0] <= self.eta <= ELEC_ETA_RANGE[1])
        ):
            self.rejected = "curvature"
        elif not abs(energy_err) <= ELEC_ENERGY_TOL:
            self.rejected = "energy"
        self.report["rejected"] = self.rejected


def _in_box(theta: np.ndarray, prior: ElecParams, limited: bool) -> bool:
    """The free fit's k_e within its range and γ, η within the box."""
    lo, hi = ELEC_KE_RANGE
    if not lo * prior.k_e <= theta[1] <= hi * prior.k_e:
        return False
    gamma, eta = theta[2] / theta[1], (theta[3] / theta[1] if limited else prior.eta)
    return bool(
        ELEC_GAMMA_RANGE[0] <= gamma <= ELEC_GAMMA_RANGE[1] and ELEC_ETA_RANGE[0] <= eta <= ELEC_ETA_RANGE[1]
    )


def _elec_values(theta: np.ndarray, limited: bool, prior: ElecParams) -> dict:
    k_e = float(theta[1])
    return {
        "p0": round(float(theta[0]), 4), "k_e": round(k_e, 4),
        "gamma": round(float(theta[2]) / k_e, 4) if k_e else None,
        "eta": round(float(theta[3]) / k_e, 4) if k_e and limited else None,
    }  # fmt: skip


def _collinearity(x: np.ndarray, limited: bool) -> dict:
    """How well the rows separate the γ and η terms: their features' correlation (`corr`), the condition
    number of the column-scaled design (`cond`) and the correlation of their estimates (`split_corr`)."""
    rms = np.sqrt((x**2).mean(axis=0))
    xs = x / np.where(rms > 0, rms, 1.0)
    cond = float(np.linalg.cond(xs))
    out: dict = {"cond": round(cond, 1) if math.isfinite(cond) else None, "corr": None, "split_corr": None}
    if not limited or x.shape[1] < 4 or np.ptp(x[:, 2]) <= 0 or np.ptp(x[:, 3]) <= 0:
        return out
    out["corr"] = round(float(np.corrcoef(x[:, 2], x[:, 3])[0, 1]), 3)
    cov = np.linalg.pinv(xs.T @ xs)
    sd = np.sqrt(np.clip(np.diag(cov), 0.0, None))
    if sd[2] > 0 and sd[3] > 0:
        out["split_corr"] = round(float(cov[2, 3] / (sd[2] * sd[3])), 3)
    return out


def fit_capacity(bins: TrainingBins, masks: dict[str, np.ndarray], prior: ElecParams, tz: str) -> ElecParams:
    """cap_factor by local hour from max_freq (else compressor freq) and u_cap_ref at max frequency."""
    if not len(bins.t):
        return prior
    hours = local_hours(bins.t, tz) if "hour" not in bins.cols else _hours_col(bins)
    freq, max_freq = _col(bins, "freq"), _col(bins, "max_freq")
    recent = bins.t >= bins.t[-1] - CAP_FACTOR_DAYS * _DAY_S
    cf = np.ones(24)
    if np.isfinite(max_freq[recent]).any():
        med = np.array([_median(max_freq[recent & (hours == h)]) for h in range(24)])
        if np.isfinite(med).any() and np.nanmax(med) > 0:
            cf = np.where(np.isfinite(med), med / np.nanmax(med), 1.0)
            prior = replace(prior, max_freq_ref=float(np.nanmax(med)))  # v0.4.2: the live max_freq scale
    elif np.isfinite(freq[recent]).any():
        run = recent & (np.nan_to_num(freq) > 0)
        if run.any():
            top = float(np.percentile(freq[run], CAP_PERCENTILE))
            for h in range(24):
                sel = run & (hours == h)
                if sel.sum() >= CAP_MIN_HOUR_SAMPLES and top > 0:
                    cf[h] = np.percentile(freq[sel], CAP_PERCENTILE) / top
    cf = np.clip(cf, *CAP_FACTOR_CLIP)
    out = replace(prior, cap_factor=tuple(float(v) for v in cf))

    ts_m = np.where(np.isfinite(_col(bins, "ts_meas")), _col(bins, "ts_meas"), _col(bins, "ts_calc"))
    u = ts_m - _indoor(bins)
    if np.isfinite(max_freq).any():
        at_max = freq >= CAP_FREQ_SHARE * max_freq
    elif (np.nan_to_num(freq) > 0).any():
        at_max = freq >= CAP_FREQ_SHARE * np.percentile(freq[np.nan_to_num(freq) > 0], CAP_PERCENTILE)
    else:
        return out
    ok = usable(masks, "capacity") & at_max & np.isfinite(u)
    if bins.dt_h[ok].sum() < CAP_MIN_H:
        return out
    u_ref = u[ok] / cf[hours[ok] % 24]
    if out.max_freq_ref > 0:  # v0.4.5: each row by its own max frequency (as the planner scales it live), not
        # by the hour's recent median: rows at a since-lifted max (a stuck 85 Hz latch) stood for that max only
        u_ref = u[ok] * out.max_freq_ref / max_freq[ok]
    return replace(out, u_cap_ref=float(np.percentile(u_ref, CAP_PERCENTILE)))


def _median(x: np.ndarray) -> float:
    x = x[np.isfinite(x)]
    return float(np.median(x)) if len(x) else math.nan


def fit_dm(
    bins: TrainingBins,
    masks: dict[str, np.ndarray],
    elec: ElecParams,
    prior: DmParams,
    reasons: list[str] | None = None,
) -> DmParams:
    """DM proxy rates by ridge on ΔDM per bin, heater_start from on-transitions (`heater_start`), steps.

    Rates: k_cap per K of heating shortfall, k_hw_ts per K of calculated supply above hw_return_c during
    hot water, k_rec for the recovery.
    """
    reasons = reasons if reasons is not None else []
    if not len(bins.t):
        return replace(prior, enabled=False)
    dm = _col(bins, "dm")
    ok = usable(masks, "dm") & np.isfinite(dm) & (np.nan_to_num(_col(bins, "coarse")) == 0)
    if _dm_days(bins, ok) < DM_MIN_DAYS:
        reasons.append("dm_few_days")
        return replace(prior, enabled=False)
    out = replace(prior, enabled=True)

    hw = np.clip(np.nan_to_num(_col(bins, "hw")), 0.0, 1.0)
    ts = np.where(np.isfinite(_col(bins, "ts_calc")), _col(bins, "ts_calc"), _col(bins, "ts_meas"))
    ucap = elec.u_cap_ref * np.asarray(elec.cap_factor)[_hours_col(bins) % 24]
    du = np.maximum(ts - _indoor(bins), 0.0)
    deficit = np.nan_to_num((1.0 - hw) * (du - np.minimum(du, ucap)))
    pair = ok[:-1] & ok[1:] & (np.diff(bins.t) == SLOT_S)
    i = np.flatnonzero(pair)
    if len(i) >= 24:
        d_mid = 0.5 * (deficit[i] + deficit[i + 1])
        hw_mid = 0.5 * (hw[i] + hw[i + 1])
        # the drain counts against the calculated supply (the measured one sits near the return during hot
        # water); without it the calibration point 8 K
        ts_c = _col(bins, "ts_calc")
        ts_hw = np.nan_to_num(np.maximum(0.5 * (ts_c[i] + ts_c[i + 1]) - prior.hw_return_c, 0.0), nan=8.0)
        rec = ((d_mid <= 1e-6) & (hw_mid <= 1e-6) & (dm[i] < prior.dm_max - 1.0)).astype(float)
        x = np.column_stack([-d_mid, -hw_mid * ts_hw, rec])
        y = (dm[i + 1] - dm[i]) / _Q_H
        theta0 = np.array([prior.k_cap, prior.k_hw_ts, prior.k_rec])
        lam = (24.0 / (len(i) * _Q_H)) * (x**2).sum(axis=0)
        lam = np.where(lam > 0, lam, 1.0)
        theta = np.linalg.solve(x.T @ x + np.diag(lam), x.T @ y + lam * theta0)
        theta = np.clip(theta, DM_K_RANGE[0] * theta0, DM_K_RANGE[1] * theta0)
        out = replace(out, k_cap=float(theta[0]), k_hw_ts=float(theta[1]), k_rec=float(theta[2]))
    else:
        reasons.append("dm_few_rows")

    aux = _col(bins, "aux_kw")
    out = replace(out, heater_start=heater_start(bins.t, dm, aux, prior.heater_start, hw))
    step = _heater_step(aux)
    if step is not None:
        steps = max(1, round(float(np.nanmax(aux)) / step))
        out = replace(out, heater_step_kw=step, heater_steps=steps)
    return out


def heater_start(
    t: np.ndarray, dm: np.ndarray, aux: np.ndarray, prior: float, hw: np.ndarray | None = None
) -> float:
    """DM at which the electric heater starts, from 15-min bins; follows a moved pump threshold quickly.

    Each heater start (off→on, the lower DM of the two bins) says threshold ≥ that DM: the heater can
    start late (it is held back during hot water, so starts as a cycle ends overshoot by up to ~300) but
    not early. Each sustained heater-off stretch outside hot water (HEATER_EVIDENCE_BINS bins in a row,
    the higher DM of them) says threshold < that DM. The recent evidence (HEATER_EVIDENCE_DAYS) is read
    newest first into an interval [lo, hi); an older piece that contradicts the newer ones means the
    threshold was moved (the owner changed the pump's "DM start addition", or the pump's own cold-weather
    revert did) and it and everything older are dropped. The central estimate - a recency-weighted median
    of all plausible starts (half-life HEATER_HALF_LIFE_D) with the prior as DM_PRIOR_EVENTS pseudo-starts
    weighted like 14-day-old ones - is then clamped into that interval.

    So a raised threshold is learned at the next nightly fit after DM has sat below the old value without
    the heater (even before a start at the new level), and a lowered one after the first start at the new
    level; a late start after hot water does not move the estimate. Starts above HEATER_START_PLAUSIBLE ×
    prior (near DM 0) and starts in a bin with hot water (legionella or luxury hot water use the heater at any
    DM) are ignored. `hw` (share per bin) also marks the bins excluded from the heater-off evidence; without
    it every bin counts.
    """
    t = np.asarray(t)
    if not len(t):
        return prior
    dm = np.asarray(dm, dtype=float)
    aux = np.asarray(aux, dtype=float)
    fin = np.isfinite(dm) & np.isfinite(aux)
    off = aux <= HEATER_ON_AUX_KW
    on_idx = np.flatnonzero(fin[1:] & fin[:-1] & ~off[1:] & off[:-1])
    at = np.minimum(dm[on_idx], dm[on_idx + 1])
    plausible = at <= HEATER_START_PLAUSIBLE * prior
    if hw is not None:  # a start in a hot-water bin (legionella, luxury hot water) says nothing about DM
        hw_a = np.nan_to_num(np.asarray(hw, dtype=float), nan=0.0)
        plausible &= (hw_a[on_idx] <= 0.0) & (hw_a[on_idx + 1] <= 0.0)
    on_idx, at = on_idx[plausible] + 1, at[plausible]  # index of the first heater-on bin
    now = float(t[-1])

    vals = np.append(at, prior)
    wts = np.append(0.5 ** ((now - t[on_idx]) / _DAY_S / HEATER_HALF_LIFE_D), DM_PRIOR_EVENTS * 0.25)
    order = np.argsort(vals)
    cum = np.cumsum(wts[order])
    est = float(vals[order][np.searchsorted(cum, 0.5 * cum[-1])])

    # heater-off evidence: rolling max over HEATER_EVIDENCE_BINS consecutive clean bins
    clean = fin & off
    if hw is not None:
        clean &= np.nan_to_num(np.asarray(hw, dtype=float), nan=1.0) <= 0.0
    nb = HEATER_EVIDENCE_BINS
    y = np.full(len(t), math.inf)
    for k in range(nb - 1, len(t)):
        if clean[k - nb + 1 : k + 1].all():
            y[k] = float(dm[k - nb + 1 : k + 1].max())
    recent = t >= now - HEATER_EVIDENCE_DAYS * _DAY_S
    events = sorted(
        [(float(t[k]), "lo", float(x)) for k, x in zip(on_idx, at, strict=True) if recent[k]]
        + [(float(t[k]), "hi", float(y[k])) for k in np.flatnonzero(recent & np.isfinite(y))],
        reverse=True,
    )
    lo, hi = -math.inf, math.inf
    for _, kind, v in events:
        new_lo, new_hi = (max(lo, v), hi) if kind == "lo" else (lo, min(hi, v))
        if new_lo > new_hi:
            break  # contradicts newer evidence: the threshold moved; older evidence no longer applies
        lo, hi = new_lo, new_hi
    return float(min(max(est, lo), hi))


def _heater_step(aux: np.ndarray) -> float | None:
    """Most common positive step between stable heater power levels (bin means smear single steps)."""
    a = aux[np.isfinite(aux)]
    if len(a) < 3:
        return None
    stable = np.concatenate([[False], np.abs(np.diff(a)) < 0.01])
    levels = a[stable]
    if len(levels) < 2:
        return None
    diffs = np.diff(levels)
    diffs = np.round(diffs[diffs > 0.05] / 0.05) * 0.05
    if len(diffs) < 2:
        return None
    vals, counts = np.unique(diffs, return_counts=True)
    return float(vals[np.argmax(counts)])


def fit_hw_profile(bins: TrainingBins, tz: str) -> tuple[float, ...]:
    """Natural hot-water share per local hour over 21 days, shrunk toward the prior."""
    hw = _col(bins, "hw")
    known = np.isfinite(hw)
    prior = HW_PRIOR[0] if known.any() else HW_PRIOR[1]
    if not known.any():
        return (prior,) * 24
    sel = known & (bins.t >= bins.t[-1] - HW_PROFILE_DAYS * _DAY_S)
    hours = local_hours(bins.t[sel], tz)
    n = np.bincount(hours, weights=bins.dt_h[sel] / _Q_H, minlength=24)
    s = np.bincount(hours, weights=hw[sel] * bins.dt_h[sel] / _Q_H, minlength=24)
    return tuple(float(v) for v in (s + HW_PRIOR_SAMPLES * prior) / (n + HW_PRIOR_SAMPLES))


# --- validation and the nightly run -----------------------------------------------------------------------


def _excited_days(bins: TrainingBins, ok: np.ndarray) -> int:
    off, price, t_out = _col(bins, "offset"), _col(bins, "price"), _col(bins, "t_out")
    days = bins.t // _DAY_S
    count = 0
    for day in np.unique(days[ok]):
        sel = ok & (days == day) & np.isfinite(off)
        if sel.sum() < 8 or (_nanmean(t_out[sel]) or 0.0) > CURVE_MAX_T_OUT:
            continue
        o = off[sel]
        if o.std() >= EXCITE_STD:
            count += 1
        elif o.max() - o.min() >= EXCITE_RANGE:
            p = price[sel]
            fin = np.isfinite(p)
            if fin.sum() >= 8 and p[fin].std() > 0 and np.corrcoef(o[fin], p[fin])[0, 1] <= -0.3:
                count += 1
    return count


def validate(
    bins: TrainingBins,
    events: IndoorEvents,
    masks: dict[str, np.ndarray],
    fit: ModelFit,
    cov: np.ndarray | None = None,
) -> FitMetrics:
    """Open-loop simulation restarted from the reports every 24 h, scored at report times.

    Uses the last 25 % of the window when ≥ 7 days exist, else the whole window. `cov` is the house
    posterior covariance for rel_se_b (inf without it). Curve metrics and `rows` are filled by `run_fit`.
    """
    quant = sensor_quantisation(events)
    nan = math.nan
    intervals = [v[2] for v in quant.values() if math.isfinite(v[2])]
    q_med = float(np.median([v[0] for v in quant.values()])) if quant else EST_Q_PRIOR
    drv = _house_drivers(bins, fit.curve, fit.elec) if len(bins.t) else None
    ok = usable(masks, "house") & drv.fin if drv is not None else np.zeros(0, dtype=bool)
    valid_hours = float(bins.dt_h[ok].sum()) if len(bins.t) else 0.0
    b = fit.house.b
    rel_se_b = math.sqrt(max(cov[1, 1], 0.0)) / b if cov is not None and cov.size else math.inf
    base = FitMetrics(
        rows=0,
        valid_hours=valid_hours,
        rmse_dz=nan,
        bias=nan,
        skill=nan,
        rel_se_b=rel_se_b,
        excited_days=_excited_days(bins, ok) if len(bins.t) else 0,
        q_indoor=q_med,
        report_interval_h=float(np.median(intervals)) if intervals else nan,
        curve_rmse=nan,
        curve_residual_shift=nan,
        rejected=(),
    )
    if drv is None or not ok.any() or not len(events.t):
        return base
    t_lo, t_hi = int(bins.t[ok].min()), int(bins.t[ok].max()) + SLOT_S
    if t_hi - t_lo >= VALID_HOLDOUT_DAYS * _DAY_S:
        t_lo = t_hi - int(VALID_HOLDOUT * (t_hi - t_lo))
    t0, n = int(bins.t[0]), len(bins.t)
    errs, perrs, signed = [], [], []
    for sid, (q, _, _) in quant.items():
        sel = (events.sensor == sid) & (events.extra_var == 0)
        t_ev, v_ev = events.t[sel], events.value[sel]
        win = (t_ev >= t_lo) & (t_ev <= t_hi)
        if win.sum() < 2:
            continue
        starts = np.arange(t_lo, t_hi, VALID_RESTART_H * HOUR_S)
        init = np.interp(starts, t_ev, v_ev)
        sim = _run(t0, n, drv, fit.house, list(zip(starts.tolist(), init.tolist(), strict=True)), t_ev[win])
        persist = init[np.searchsorted(starts, t_ev[win], side="right") - 1]
        y = v_ev[win]
        good = np.isfinite(sim) & ok[np.clip((t_ev[win] - t0) // SLOT_S, 0, n - 1)]
        errs.append(np.maximum(0.0, np.abs(sim - y) - q / 2)[good])
        perrs.append(np.maximum(0.0, np.abs(persist - y) - q / 2)[good])
        signed.append((sim - y)[good])
    if not errs or not sum(len(e) for e in errs):
        return base
    e, pe, sg = np.concatenate(errs), np.concatenate(perrs), np.concatenate(signed)
    rmse = float(np.sqrt(np.mean(e**2)))
    p_rmse = float(np.sqrt(np.mean(pe**2)))
    skill = 1.0 - rmse / p_rmse if p_rmse > 0 else 0.0
    return replace(base, rmse_dz=rmse, bias=float(sg.mean()), skill=skill)


def _join_weather(bins: TrainingBins, w: WeatherSeries | None) -> tuple[TrainingBins, float | None]:
    """Fill NaN ghi/wind from the hourly backfill; with a sun bias > 3 K, replace measured outdoor
    by the backfill where GHI > 100 W/m². Returns (bins, sun bias)."""
    if w is None or not w.t_out or not len(bins.t):
        return bins, None
    idx = (bins.t - w.start) // HOUR_S
    inside = (idx >= 0) & (idx < len(w.t_out))
    j = np.clip(idx, 0, len(w.t_out) - 1)

    def series(v: tuple[float, ...]) -> np.ndarray:
        return np.where(inside, np.asarray(v, dtype=float)[j], math.nan)

    ghi_w, wind_w, t_fc = series(w.ghi), series(w.wind), series(w.t_out)
    cols = dict(bins.cols)
    ghi = np.where(np.isfinite(cols["ghi"]), cols["ghi"], ghi_w)
    cols["ghi"], cols["wind"] = ghi, np.where(np.isfinite(cols["wind"]), cols["wind"], wind_w)
    recent = bins.t >= bins.t[-1] - SUN_BIAS_DAYS * _DAY_S
    bias = sun_bias(cols["t_out"][recent], t_fc[recent], ghi[recent])
    if bias is not None and bias > SUN_BIAS_K:
        sunny = (np.nan_to_num(ghi) > SUN_FIX_GHI) & np.isfinite(t_fc)
        cols["t_out_measured"] = cols["t_out"]
        cols["t_out"] = np.where(sunny, t_fc, cols["t_out"])
    return TrainingBins(bins.t, bins.dt_h, cols), bias


def run_fit(
    buf: TrainingBuffer,
    prev: ModelFit,
    priors: Priors,
    regime_breaks: Sequence[int],
    training_since: int | None,
    tz: str,
    now: int,
    weather: WeatherSeries | None = None,
    lower_prior: LowerZoneParams | None = None,
    lower_sp: float | None = None,
) -> tuple[ModelFit, dict]:
    """Nightly identification: quantisation, curve, capacity, electricity, DM, hot water, house, validation.

    A rejected house fit keeps the previous accepted one, else the calibrated prior. `weather` is the
    hourly backfill joined for GHI/wind and the sun-bias check. The returned trust is the candidate
    level; hysteresis is the learner's job.
    """
    raw = buf.arrays()
    events = buf.events()
    bins = regular(raw)
    bins, sun = _join_weather(bins, weather)
    if len(bins.t):
        bins = TrainingBins(bins.t, bins.dt_h, {**bins.cols, "hour": local_hours(bins.t, tz).astype(float)})
    quant = sensor_quantisation(events)
    cal = calibrate(bins, events, priors, now)
    masks = build_masks(bins, regime_breaks, training_since) if len(bins.t) else {}
    reasons: list[str] = []
    prev_fitted = prev.source == "fit"

    curve, c_rmse, c_shift = cal.curve, math.nan, math.nan
    if len(bins.t):
        curve_bins = bins
        if "t_out_measured" in bins.cols:  # the pump uses the measured value
            curve_bins = TrainingBins(bins.t, bins.dt_h, {**bins.cols, "t_out": bins.cols["t_out_measured"]})
        segments = segments_from_breaks(bins.t, regime_breaks)
        curve, c_rmse, c_shift = fit_curve(curve_bins, usable(masks, "curve"), cal.curve, segments, reasons)
        bins = TrainingBins(bins.t, bins.dt_h, {**bins.cols, "t_in": indoor_track(bins, events)})
    if curve is cal.curve and not prev.curve.prior_only:
        curve = prev.curve

    house_prior = prev.house if prev_fitted else cal.house
    elec, dm = cal.elec, cal.dm
    house_reasons: list[str] = []
    info: dict = {}
    cov = np.empty((0, 0))
    house = house_prior
    if len(bins.t):
        cap = fit_capacity(bins, masks, cal.elec, tz)
        elec = fit_elec(bins, masks, cal.house, cap, reasons, info)
        dm = fit_dm(bins, masks, elec, cal.dm, reasons)
        lower, elec, lower_report = _fit_lower(
            bins, masks, curve, elec, cap, prev, lower_prior, lower_sp, now
        )
        if lower_prior is not None and "t_low" in bins.cols:  # the lower zone is the upper zone's neighbour
            t_adj = np.where(np.isfinite(_col(bins, "t_adj")), _col(bins, "t_adj"), _col(bins, "t_low"))
            bins = TrainingBins(bins.t, bins.dt_h, {**bins.cols, "t_adj": t_adj})
        house, cov = fit_house(bins, events, masks, cal.house, curve, elec, house_reasons, info)
    else:
        lower, lower_report = (replace(lower_prior, identified=False) if lower_prior else None), {}
    hw_profile = fit_hw_profile(bins, tz) if len(bins.t) else (HW_PRIOR[1],) * 24
    accepted = not house_reasons

    def model(h: HouseParams, source: str) -> ModelFit:
        return ModelFit(
            house=h,
            curve=curve,
            elec=elec,
            dm=dm,
            hw_profile=hw_profile,
            metrics=None,
            confidence=0.0,
            trust=TrustLevel.NONE,
            source=source,
            fitted_at=now,
            lower=lower,
        )

    fit = model(house, "fit") if accepted else model(house_prior, "fit" if prev_fitted else "calibrated")
    metrics = validate(bins, events, masks, fit, cov if accepted else None) if len(bins.t) else None
    if (
        accepted
        and metrics is not None
        and not (metrics.rmse_dz <= VALID_RMSE_MAX and metrics.skill >= VALID_SKILL_MIN)
    ):
        house_reasons.append("house_validation")
        accepted = False
        fit = model(house_prior, "fit" if prev_fitted else "calibrated")
        metrics = validate(bins, events, masks, fit)
    if not accepted and prev_fitted and prev.metrics is not None and metrics is not None:
        metrics = replace(metrics, rel_se_b=prev.metrics.rel_se_b)
    reasons += house_reasons
    if metrics is not None:
        metrics = replace(
            metrics,
            rows=int(info.get("rows", 0)),
            ghi_identifiable=info.get("ghi_identifiable"),
            ghi_day_corr=info.get("ghi_day_corr"),
            curve_rmse=c_rmse,
            curve_residual_shift=c_shift,
            rejected=tuple(reasons),
        )
    has_supply = _has_supply(bins)
    conf = trust.confidence(metrics, has_supply) if metrics is not None else 0.0
    fit = replace(fit, metrics=metrics, confidence=conf, trust=trust.level_for(conf, fit.source))
    report = {
        "fitted_at": now,
        "house_accepted": accepted,
        "rejected": list(reasons),
        "rows": int(info.get("rows", 0)),
        # v0.4.4: the solar gain c (fitted on GHI's day-to-day variation, else held at the prior)
        "ghi": {
            k: info[k]
            for k in ("ghi_identifiable", "ghi_day_corr", "ghi_clear_days", "ghi_overcast_days")
            if k in info
        },
        "rows_per_sensor": dict(info.get("rows_per_sensor", {})),
        # v0.4.5: the electric fit's values before its range check (why `elec_out_of_range`), and the capacity
        "elec_candidate": info.get("elec_candidate"),
        "capacity": {
            "u_cap_ref": round(elec.u_cap_ref, 2) if math.isfinite(elec.u_cap_ref) else None,
            "max_freq_ref": elec.max_freq_ref,
        },
        "valid_hours": float(info.get("valid_hours", 0.0)),
        "modes": info.get("modes", {}),
        "quantisation": {k: list(v) for k, v in quant.items()},
        "mask_counts": {k: int(v.sum()) for k, v in masks.items()},
        "sun_bias": sun,
        "has_supply": has_supply,
        "bins": len(bins.t),
        "events": len(events.t),
    }
    if lower_prior is not None:
        report["lower"] = lower_report
    return fit, report


def _fit_lower(bins: TrainingBins, masks: dict[str, np.ndarray], curve: CurveParams, elec: ElecParams,
               shape: ElecParams, prev: ModelFit, prior: LowerZoneParams | None, sp: float | None, now: int
               ) -> tuple[LowerZoneParams | None, ElecParams, dict]:  # fmt: skip
    """v0.4 lower zone (core.identify_lower). Identified: the electric model's heat per K becomes the fitted
    radiator heat κ (k_e = κ / cop_ref, within the box), so the slab's heat is no longer folded into the
    radiators. Rejected: the previous identified fit is kept, else the prior (adjacent-zone planning).

    v0.4.7: the pump's power becomes heat with the prior COP shape (`shape`: p0, γ, γ_out, η of the prior,
    with the fitted capacity): the single-zone electricity fit regresses the power on the radiators' lift
    alone, so in a two-zone house its p0 and curvature absorb the floor's heat (synthetic two-zone house: p0
    0.33 kW, curvature ×3, κ −40 %). While the zone is planned jointly the electric model is that shape with
    k_e = κ / cop_ref, also on the nights that keep an older fit: κ is stored with the fit and re-estimated
    alone from the heat balance (`kappa_balance`). v0.4.6 kept the single-zone k_e on those nights, which
    already holds the floor's electricity, and the planner added the slab's heat on top. The report says
    which fit is in use (`fit`: fresh / kept / prior), since when (`fitted_at`) and with which κ."""
    if prior is None:
        return None, elec, {}
    heat_elec = replace(shape, p_hw=elec.p_hw)
    fresh = False
    if "t_in" not in bins.cols or not np.isfinite(_col(bins, "t_low")).any():
        lower, rep = _keep_lower(prev, prior), {"reasons": ["lower_no_data"]}
    else:
        own: list[str] = []
        mask = usable(masks, "house") if masks else None
        t_up, ts = _col(bins, "t_in"), _supply(bins, curve)
        lower, rep = fit_lower(bins, t_up, ts, prior, sp, heat_elec, mask, own)
        rep["reasons"] = own  # reported under "lower", not among the house's rejection reasons
        fresh = lower.identified
        if fresh:
            lower = replace(lower, kappa=float(rep["kappa"]), fitted_at=now)
        else:
            lower = _keep_lower(prev, prior)
            if lower.identified:
                kappa = kappa_balance(bins, t_up, ts, lower, sp, heat_elec, mask)
                rep["kappa_kept"] = round(kappa, 4) if kappa is not None else None
                if kappa is not None:
                    lower = replace(lower, kappa=kappa)
    rep["fit"] = "fresh" if fresh else ("kept" if lower.identified else "prior")
    rep["fitted_at"] = lower.fitted_at or None
    rep["kappa_used"] = round(lower.kappa, 4) if lower.identified and math.isfinite(lower.kappa) else None
    if rep["kappa_used"] is not None and shape.cop_ref > 0:
        lo, hi = ELEC_KE_RANGE
        k_e = min(hi * elec.k_e, max(lo * elec.k_e, lower.kappa / shape.cop_ref))
        elec = replace(heat_elec, k_e=k_e)
    return lower, elec, rep


def _keep_lower(prev: ModelFit, prior: LowerZoneParams) -> LowerZoneParams:
    """A rejected lower fit keeps the previous identified one (same open share), else the prior."""
    old = prev.lower
    if old is not None and old.identified and abs(old.g_min - prior.g_min) < 1e-9:
        return old
    return replace(prior, identified=False, trust=TrustLevel.NONE)


def _has_supply(bins: TrainingBins) -> bool:
    if not len(bins.t):
        return False
    recent = bins.t >= bins.t[-1] - _DAY_S
    return bool(
        np.isfinite(_col(bins, "ts_calc")[recent]).any() or np.isfinite(_col(bins, "ts_meas")[recent]).any()
    )

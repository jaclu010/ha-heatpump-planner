"""Heating curve: offset and filtered outdoor -> calculated supply, low-pass filter, nightly fit."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from .bins import TrainingBins
from .defaults import (
    CURVE_BIAS_TAU_H,
    CURVE_CLAMP_MARGIN,
    CURVE_CLAMP_SHARE,
    CURVE_CLAMP_TOL,
    CURVE_G_RANGE,
    CURVE_HUBER,
    CURVE_HUBER_ITERS,
    CURVE_MAX_T_OUT,
    CURVE_MIN_ROWS,
    CURVE_PRIOR_DAYS,
    CURVE_S_RANGE,
    CURVE_TAU_GRID,
)
from .types import HOUR_S, CurveParams

T_REF = 20.0  # curve pivot: Ts_abs = β0 + s·(T_REF − Tf) + g·o
_MIN_SEGMENT_ROWS = 8
_VAR_FLOOR = (1.0, 0.25)  # K², step²: minimum spread for the ridge pseudo-data of s and g


def lowpass(x: np.ndarray, dt_h: float | np.ndarray, tau_h: float, x0: float | None = None) -> np.ndarray:
    """First-order low-pass; `dt_h` is the step into each sample (scalar or per sample). NaN holds."""
    xs = np.asarray(x, dtype=float)
    dt = np.broadcast_to(np.asarray(dt_h, dtype=float), xs.shape)
    alpha = np.ones(xs.shape) if tau_h <= 0 else -np.expm1(-dt / tau_h)
    out = np.empty(xs.shape)
    prev = math.nan if x0 is None else float(x0)
    for i, (xi, ai) in enumerate(zip(xs.tolist(), alpha.tolist(), strict=True)):
        if not math.isnan(xi):
            prev = xi if math.isnan(prev) else prev + ai * (xi - prev)
        out[i] = prev
    return out


def absolute(c: CurveParams, t_out_f: float | np.ndarray, offset: float | np.ndarray) -> float | np.ndarray:
    """Unclamped absolute curve Ts_abs(o, Tf)."""
    return c.beta0 + c.s * (T_REF - t_out_f) + c.g * offset


def supply(
    c: CurveParams, t_out_f: np.ndarray, offsets: np.ndarray, bias_now: float, dt_from_now_h: np.ndarray
) -> np.ndarray:
    """Calculated supply (slots, A) per slot and offset, with the bias decaying from now; clamped."""
    tf = np.asarray(t_out_f, dtype=float)[:, None]
    o = np.asarray(offsets, dtype=float)[None, :]
    decay = np.exp(-np.asarray(dt_from_now_h, dtype=float) / c.bias_tau_h)[:, None]
    return np.clip(absolute(c, tf, o) + bias_now * decay, c.ts_min, c.ts_max)


def bias_now(c: CurveParams, ts_now: float, t_out_f_now: float, offset_now: float) -> float:
    """Ts_now − Ts_abs(o_now, Tf_now); 0 when the pump sits at a clamp the absolute curve already explains."""
    ts_abs = float(absolute(c, t_out_f_now, offset_now))
    if ts_now <= c.ts_min + CURVE_CLAMP_MARGIN and ts_abs < ts_now:
        return 0.0
    if ts_now >= c.ts_max - CURVE_CLAMP_MARGIN and ts_abs > ts_now:
        return 0.0
    return ts_now - ts_abs


def neutral_offset(c: CurveParams, ts_needed: float, t_out_f: float, bias: float) -> float:
    """Continuous offset whose supply equals `ts_needed` (unclamped)."""
    return (ts_needed - bias - c.beta0 - c.s * (T_REF - t_out_f)) / c.g


def segments_from_breaks(t: np.ndarray, breaks: Sequence[int]) -> np.ndarray:
    """Regime segment id per row: the number of breaks at or before the row's time."""
    return np.searchsorted(np.sort(np.asarray(breaks, dtype=np.int64)), np.asarray(t), side="right")


_CLAMP_PAST_MAX = 0.01  # share of samples allowed more than CURVE_CLAMP_MARGIN past a clamp (outliers)


def fit_curve(
    bins: TrainingBins,
    mask: np.ndarray,
    prior: CurveParams,
    segments: np.ndarray | None = None,
    reasons: list[str] | None = None,
) -> tuple[CurveParams, float, float]:
    """Fit β0 (per regime segment), s, g and τf; returns (params, rmse, residual shift).

    `mask` is True for rows the curve may use. `segments` gives a regime id per row (one β0
    each; the latest segment's β0 is returned). On rejection the prior comes back with NaN metrics and a
    reason is appended to `reasons`.
    """

    def reject(reason: str) -> tuple[CurveParams, float, float]:
        if reasons is not None:
            reasons.append(reason)
        return prior, math.nan, math.nan

    ts, t_out, off = (bins.cols[k] for k in ("ts_calc", "t_out", "offset"))
    ok = np.asarray(mask, dtype=bool) & np.isfinite(ts) & np.isfinite(t_out) & np.isfinite(off)
    ok &= t_out <= CURVE_MAX_T_OUT
    if ok.sum() < CURVE_MIN_ROWS:
        return reject("curve_few_rows")
    ts_min = _clamp(ts[ok], low=True) or prior.ts_min
    ts_max = _clamp(ts[ok], low=False) or prior.ts_max
    ok &= (ts > ts_min + CURVE_CLAMP_MARGIN) & (ts < ts_max - CURVE_CLAMP_MARGIN)
    seg = np.zeros(len(ts), dtype=np.int64) if segments is None else np.asarray(segments, dtype=np.int64)
    ids, counts = np.unique(seg[ok], return_counts=True)
    ok &= np.isin(seg, ids[counts >= _MIN_SEGMENT_ROWS])
    if ok.sum() < CURVE_MIN_ROWS:
        return reject("curve_few_rows")

    step_h = np.diff(bins.t.astype(float), prepend=bins.t[0] - bins.dt_h[0] * HOUR_S) / HOUR_S
    ids = np.unique(seg[ok])
    seg_x = (seg[ok][:, None] == ids[None, :]).astype(float)
    w = bins.dt_h[ok]
    y = ts[ok]
    best = None
    for tau in CURVE_TAU_GRID:
        tf = lowpass(t_out, step_h, tau)[ok]
        x = np.column_stack([seg_x, T_REF - tf, off[ok]])
        theta, loss, resid = _huber_ridge(x, y, w, prior.s, prior.g)
        if best is None or loss < best[1]:
            best = (tau, loss, theta, resid)
    tau, _, theta, resid = best
    s, g = float(theta[-2]), float(theta[-1])
    if not (CURVE_S_RANGE[0] <= s <= CURVE_S_RANGE[1] and CURVE_G_RANGE[0] <= g <= CURVE_G_RANGE[1]):
        return reject("curve_out_of_range")
    latest = int(np.searchsorted(ids, seg[ok][np.argmax(bins.t[ok])]))
    fit = CurveParams(
        beta0=float(theta[latest]),
        s=s,
        g=g,
        tau_f_h=float(tau),
        ts_min=float(ts_min),
        ts_max=float(ts_max),
        bias_tau_h=CURVE_BIAS_TAU_H,
        prior_only=False,
    )
    rmse = float(np.sqrt(np.sum(w * resid**2) / np.sum(w)))
    return fit, rmse, _residual_shift(bins.t[ok], resid)


def _clamp(v: np.ndarray, *, low: bool) -> float | None:
    """A supply clamp: a pile-up of ≥ CURVE_CLAMP_SHARE of the samples within ±tol at one end, with
    (almost) nothing past it."""
    p = float(np.percentile(v, 100 * CURVE_CLAMP_SHARE / 2 if low else 100 - 100 * CURVE_CLAMP_SHARE / 2))
    near = np.abs(v - p) <= CURVE_CLAMP_TOL
    side = v - p if low else p - v
    beyond = (side > CURVE_CLAMP_TOL) & (side <= 5 * CURVE_CLAMP_TOL)  # the next window, twice as wide
    past = (-side > CURVE_CLAMP_MARGIN).mean()  # a real clamp is not exceeded
    if near.mean() >= CURVE_CLAMP_SHARE and near.sum() > beyond.sum() and past < _CLAMP_PAST_MAX:
        return float(np.median(v[near]))
    return None


def _huber_ridge(
    x: np.ndarray, y: np.ndarray, w: np.ndarray, s0: float, g0: float
) -> tuple[np.ndarray, float, np.ndarray]:
    """Huber-IRLS ridge; the last two columns (s, g) are pulled toward the prior with CURVE_PRIOR_DAYS of data."""
    theta0 = np.zeros(x.shape[1])
    theta0[-2:] = (s0, g0)
    lam = np.zeros(x.shape[1])
    for j, floor in zip((-2, -1), _VAR_FLOOR, strict=True):
        mean = np.average(x[:, j], weights=w)
        lam[j] = CURVE_PRIOR_DAYS * 24.0 * max(float(np.average((x[:, j] - mean) ** 2, weights=w)), floor)
    hub = np.ones(len(y))
    for _ in range(CURVE_HUBER_ITERS):
        wx = x * (w * hub)[:, None]
        theta = np.linalg.solve(x.T @ wx + np.diag(lam), wx.T @ y + lam * theta0)
        resid = y - x @ theta
        a = np.abs(resid)
        hub = np.where(a <= CURVE_HUBER, 1.0, CURVE_HUBER / np.maximum(a, 1e-12))
    a = np.abs(resid)
    loss = float(np.sum(w * np.where(a <= CURVE_HUBER, 0.5 * a**2, CURVE_HUBER * (a - 0.5 * CURVE_HUBER))))
    return theta, loss, resid


def _residual_shift(t: np.ndarray, resid: np.ndarray) -> float:
    """|median residual of the last 6 h − median of the last 7 days| (offline residual monitor)."""
    last = t.max()
    r6 = resid[t > last - 6 * HOUR_S]
    r7 = resid[t > last - 7 * 24 * HOUR_S]
    return float(abs(np.median(r6) - np.median(r7))) if len(r6) and len(r7) else 0.0

"""Outdoor nowcast bias correction, forecast-error statistics and lead margins."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

import numpy as np

from .defaults import (
    FC_ERR_DAYS,
    FC_ERR_MIN_PAIRS,
    FC_MATCH_S,
    LEAD_MARGIN_MAX,
    LEAD_MARGIN_PER_H,
    NOWCAST_CLIP,
    NOWCAST_GHI_MAX,
    NOWCAST_TAU_H,
    SUN_GHI_HIGH,
    SUN_GHI_LOW,
)
from .timegrid import interp_linear
from .types import HOUR_S, SLOT_S, WeatherSeries

_DAY_S = 86400
_MIN_SUN_SAMPLES = 6


@dataclass(frozen=True)
class NowcastState:
    night_bias: float | None
    night_bias_ts: int | None


def correct(
    w: WeatherSeries, now: int, t_meas: float | None, ghi_now: float, st: NowcastState
) -> tuple[WeatherSeries, NowcastState, float]:
    """(corrected series, new state, applied bias). `t_meas` is None unless the measurement is fresh.

    At night (GHI < 50 W/m²) Δ = T_meas − T_fc(now), clipped to ±5 K, is applied and remembered; in
    daylight the last night Δ is reused, decayed by its age. The bias fades with τ = 6 h into the future.
    """
    if t_meas is None or not w.t_out:
        return w, st, 0.0
    times = [w.start + i * HOUR_S for i in range(len(w.t_out))]
    t_fc = interp_linear(times, w.t_out, [now])[0]
    if math.isnan(t_fc):
        return w, st, 0.0
    if ghi_now < NOWCAST_GHI_MAX:
        bias = max(-NOWCAST_CLIP, min(NOWCAST_CLIP, t_meas - t_fc))
        st = NowcastState(bias, now)
    elif st.night_bias is not None and st.night_bias_ts is not None:
        bias = st.night_bias * math.exp(-(now - st.night_bias_ts) / (NOWCAST_TAU_H * HOUR_S))
    else:
        bias = 0.0
    lead_h = np.maximum(np.asarray(times, dtype=float) - now, 0.0) / HOUR_S
    t_out = np.asarray(w.t_out, dtype=float) + bias * np.exp(-lead_h / NOWCAST_TAU_H)
    return replace(w, t_out=tuple(t_out.tolist())), st, bias


def sun_bias(t_meas: np.ndarray, t_fc: np.ndarray, ghi: np.ndarray) -> float | None:
    """mean(t_meas − t_fc | GHI > 300) − mean(t_meas − t_fc | GHI < 20); None with too few samples."""
    diff = np.asarray(t_meas, dtype=float) - np.asarray(t_fc, dtype=float)
    ghi = np.asarray(ghi, dtype=float)
    ok = np.isfinite(diff) & np.isfinite(ghi)
    sunny, dark = ok & (ghi > SUN_GHI_HIGH), ok & (ghi < SUN_GHI_LOW)
    if sunny.sum() < _MIN_SUN_SAMPLES or dark.sum() < _MIN_SUN_SAMPLES:
        return None
    return float(diff[sunny].mean() - diff[dark].mean())


class ForecastErrorStats:
    """RMS outdoor-forecast error by lead over 60 days, kept as daily sums per lead (compact to persist)."""

    def __init__(self) -> None:
        self._pending: list[tuple[int, int, float]] = []  # (issued, valid, forecast)
        self._days: dict[int, dict[int, list[float]]] = {}  # day -> lead_h -> [Σ err², n]

    def record(self, issued: int, valid: int, forecast: float) -> None:
        """Remember a forecast issued at `issued` for time `valid`."""
        if valid > issued and math.isfinite(forecast):
            self._pending.append((issued, valid, forecast))

    def observe(self, ts: int, measured: float) -> None:
        """Match pending forecasts valid within the last 30 min against a fresh night-time measurement."""
        keep = []
        for issued, valid, forecast in self._pending:
            if valid > ts:
                keep.append((issued, valid, forecast))
            elif ts - valid <= FC_MATCH_S:
                lead = round((valid - issued) / HOUR_S)
                acc = self._days.setdefault(ts // _DAY_S, {}).setdefault(lead, [0.0, 0.0])
                acc[0] += (forecast - measured) ** 2
                acc[1] += 1
        self._pending = keep
        cutoff = ts // _DAY_S - FC_ERR_DAYS
        for day in [d for d in self._days if d < cutoff]:
            del self._days[day]

    def sigma(self, lead_h: float) -> float | None:
        """RMS error at `lead_h`, interpolated between recorded leads with ≥ 48 pairs; None if none."""
        tot: dict[int, list[float]] = {}
        for per_lead in self._days.values():
            for lead, (sq, n) in per_lead.items():
                acc = tot.setdefault(lead, [0.0, 0.0])
                acc[0] += sq
                acc[1] += n
        known = sorted((lead, math.sqrt(sq / n)) for lead, (sq, n) in tot.items() if n >= FC_ERR_MIN_PAIRS)
        if not known:
            return None
        return float(np.interp(lead_h, [k[0] for k in known], [k[1] for k in known]))

    def to_dict(self) -> dict:
        return {
            "pending": [list(p) for p in self._pending],
            "days": {str(d): {str(lead): v for lead, v in per.items()} for d, per in self._days.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> ForecastErrorStats:
        stats = cls()
        stats._pending = [(int(i), int(v), float(f)) for i, v, f in d.get("pending", [])]
        stats._days = {
            int(day): {int(lead): [float(v[0]), float(v[1])] for lead, v in per.items()}
            for day, per in d.get("days", {}).items()
        }
        return stats


def lead_margins(
    n_slots: int, sigma_at: Callable[[float], float | None], sim_rmse: float
) -> tuple[float, ...]:
    """Per-slot margin m_j = min(0.25, 0.01·lead_h)·κ·(1 + sim_rmse), κ = clip(σ(lead)/1.5, 0.5, 2) or 1."""
    rmse = sim_rmse if math.isfinite(sim_rmse) else 0.0
    out = []
    for j in range(n_slots):
        lead_h = (j + 1) * SLOT_S / HOUR_S
        sigma = sigma_at(lead_h)
        kappa = 1.0 if sigma is None else min(2.0, max(0.5, sigma / 1.5))
        out.append(min(LEAD_MARGIN_MAX, LEAD_MARGIN_PER_H * lead_h) * kappa * (1.0 + rmse))
    return tuple(out)

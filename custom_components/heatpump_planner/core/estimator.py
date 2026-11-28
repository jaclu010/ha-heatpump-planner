"""Censored per-sensor indoor estimator with a random-walk disturbance d.

Each sensor's estimate is stepped with the house model on measured drivers. Only real reports update it;
between reports it is clamped to the sensor's report band [y − q_r, y + q_r], so an unchanged value is
never re-fed as a measurement.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

import numpy as np

from .defaults import (
    EST_D_CLIP,
    EST_GLITCH_ACCEPT_Q,
    EST_GLITCH_K,
    EST_JUMP_SIGMA,
    EST_P_D0,
    EST_P_INIT,
    EST_Q_PRIOR,
    EST_QD,
    EST_QR_PRIOR,
    EST_RESTART_H,
    EST_SIGMA_W2,
    EST_ZONE_VAR_PER_H,
    INDOOR_STALE_H,
)
from .heatpump import u_cap_at
from .thermal import step_exact
from .timegrid import align_down
from .types import HOUR_S, SLOT_S, EstimatorState, ModelFit, SensorEstimate


@dataclass(frozen=True, slots=True)
class StepDrivers:
    """Measured drivers held from a time on; `ts` is calculated (or heating-only measured) supply."""

    t_out: float
    ts: float
    ghi: float
    wind: float
    t_adj: float  # NaN without an adjacent zone
    hw: float
    local_hour: int
    heater_on: bool = False  # ρ = 1 while the heater runs, else 0


@dataclass(slots=True)
class _Sensor:
    t: float = math.nan
    p: float = math.nan
    y_last: float | None = None
    ts_last: int | None = None
    q: float = EST_Q_PRIOR
    q_r: float = EST_QR_PRIOR
    stale_s: float = INDOOR_STALE_H * HOUR_S
    alive: int | None = None  # last HA report of an unchanged, valid value
    offset: float = 0.0  # added to put this sensor on the comfort scale (zone only)
    weight: float = 1.0  # share in the zone mean

    def init(self, value: float, ts: int) -> None:
        self.t, self.p = value, self.q_r**2 / 3 + EST_P_INIT
        self.y_last, self.ts_last = value, ts

    @property
    def ready(self) -> bool:
        return self.y_last is not None and math.isfinite(self.t)


class IndoorEstimator:
    """Zone temperature from 1–4 quantised, event-driven sensors."""

    def __init__(self, state: EstimatorState | None, sensor_ids: Sequence[str]) -> None:
        prev = {s.entity_id: s for s in state.sensors} if state else {}
        self._sensors: dict[str, _Sensor] = {}
        for eid in sensor_ids:
            s = prev.get(eid)
            self._sensors[eid] = (
                _Sensor(s.t, s.p, s.y_last, s.ts_last, s.q, s.q_r) if s is not None else _Sensor()
            )
        self._ts = state.ts if state else 0
        self._d = state.d if state else math.nan
        self._p_d = state.p_d if state and math.isfinite(state.p_d) else EST_P_D0
        self._d_ref: float | None = None
        self._drivers: Callable[[int], StepDrivers] | None = None
        self._fit: ModelFit | None = None
        self._glitch: dict[str, float] = {}
        self._last_zone: tuple[int, float] | None = None  # (ts, variance) of the last known zone output
        self.last_innovation: tuple[int, float] | None = None

    def restart(self, now: int, current: Mapping[str, tuple[float, int] | None]) -> bool:
        """Re-initialise from current values (value, last_changed) if the stored state is ≥ 6 h old.

        Returns False when the state is recent: the caller then propagates it with `predict`.
        """
        if self._ts and now - self._ts < EST_RESTART_H * HOUR_S:
            return False
        for eid, s in self._sensors.items():
            cur = current.get(eid)
            if cur is not None:
                s.init(cur[0], cur[1])
        self._ts = now
        return True

    def set_quantisation(self, entity_id: str, q: float, q_r: float) -> None:
        if (s := self._sensors.get(entity_id)) is not None:
            s.q, s.q_r = q, q_r

    def set_stale(self, entity_id: str, stale_s: float) -> None:
        """Freshness window: max(indoor_stale_h, 3 × median report interval)."""
        if (s := self._sensors.get(entity_id)) is not None:
            s.stale_s = stale_s

    def set_comfort(self, entity_id: str, offset: float, weight: float) -> None:
        """Per-sensor comfort offset (K, added to its estimate in the zone) and zone weight (≥ 0).

        The house model, the reports, the innovation and the disturbance d stay on the sensor's own scale:
        the offset only moves where this sensor sits in the zone mean.
        """
        if (s := self._sensors.get(entity_id)) is not None:
            s.offset = float(offset) if math.isfinite(offset) else 0.0
            s.weight = max(0.0, float(weight)) if math.isfinite(weight) else 1.0

    def touch(self, entity_id: str, ts: int) -> None:
        """HA re-reported an unchanged value that passes the validity attribute: still fresh."""
        if (s := self._sensors.get(entity_id)) is not None:
            s.alive = ts

    def predict(self, until: int, drivers: Callable[[int], StepDrivers], fit: ModelFit) -> None:
        """Step every sensor estimate to `until` in quarter-aligned sub-steps, then censor it."""
        self._drivers, self._fit = drivers, fit
        self._d_ref = fit.house.d
        if not math.isfinite(self._d):
            self._d = fit.house.d
        self._d = min(self._d_ref + EST_D_CLIP, max(self._d_ref - EST_D_CLIP, self._d))
        if not self._ts:
            self._ts = until
            return
        house = replace(fit.house, d=self._d)
        ready = [s for s in self._sensors.values() if s.ready]
        t = self._ts
        while t < until:
            nxt = min(until, align_down(t) + SLOT_S)
            h = (nxt - t) / HOUR_S
            drv = drivers(t)
            if ready and math.isfinite(drv.t_out) and math.isfinite(drv.ts):
                temps, _, _ = step_exact(
                    np.array([s.t for s in ready]),
                    drv.t_out,
                    drv.ts,
                    0.0 if math.isnan(drv.ghi) else drv.ghi,
                    0.0 if math.isnan(drv.wind) else drv.wind,
                    drv.t_adj,
                    drv.hw,
                    u_cap_at(fit.elec, drv.local_hour),
                    1.0 if drv.heater_on else 0.0,
                    house,
                    h,
                )
                for s, temp in zip(ready, temps.tolist(), strict=True):
                    s.t = temp
            for s in ready:
                s.p += EST_SIGMA_W2 * h
                lo, hi = s.y_last - s.q_r, s.y_last + s.q_r
                if not lo <= s.t <= hi:
                    s.t = min(hi, max(lo, s.t))
                    s.p = min(s.p, s.q_r**2 / 3)
            self._p_d += EST_QD * h
            t = nxt
        self._ts = max(self._ts, until)

    def report(self, entity_id: str, ts: int, value: float) -> list[str]:
        """A real report (state change, or a value after an unavailable spell); returns flags."""
        s = self._sensors.get(entity_id)
        if s is None:
            return []
        if ts > self._ts and self._drivers is not None and self._fit is not None:
            self.predict(ts, self._drivers, self._fit)
        self._ts = max(self._ts, ts)
        if not s.ready:
            s.init(value, ts)
            return []
        r = s.q**2 / 12 + 0.01
        nu = value - s.t
        if abs(nu) > EST_GLITCH_K:
            held = self._glitch.get(entity_id)
            if held is None or abs(value - held) > EST_GLITCH_ACCEPT_Q * s.q:
                self._glitch[entity_id] = value
                return ["indoor_glitch"]
            del self._glitch[entity_id]
            s.init(value, ts)
            return ["indoor_jump"]
        self._glitch.pop(entity_id, None)
        flags = []
        p_prior = s.p
        k = p_prior / (p_prior + r)
        s.t += k * nu
        s.p = (1.0 - k) * p_prior
        if abs(nu) > EST_JUMP_SIGMA * math.sqrt(p_prior + r):
            flags.append("indoor_jump")
        dt_h = (ts - s.ts_last) / HOUR_S if s.ts_last is not None else 0.0
        if dt_h >= 1.0 and math.isfinite(self._d):
            k_d = self._p_d / (self._p_d + (r + p_prior) / dt_h**2)
            self._d += k_d * nu / dt_h
            self._p_d *= 1.0 - k_d
            if self._d_ref is not None:
                self._d = min(self._d_ref + EST_D_CLIP, max(self._d_ref - EST_D_CLIP, self._d))
        s.y_last, s.ts_last = value, ts
        self.last_innovation = (ts, nu)
        return flags

    def zone(self) -> tuple[float | None, float]:
        """(t_in, σ): weighted mean of (estimate + offset) over fresh sensors; σ² the same weighted mean of
        the sensor variances (the sensors share the model error, so they are not treated as independent).
        Fresh sensors all of weight 0 count equally. Without a fresh sensor: None and σ² growing 0.01 K²/h.
        With the default offset 0 and weight 1 this is the plain mean of v0.1."""
        now = self._ts
        fresh = [
            s
            for s in self._sensors.values()
            if s.ready and now - max(s.ts_last or 0, s.alive or 0) <= s.stale_s
        ]
        if fresh:
            w = [s.weight for s in fresh]
            if sum(w) <= 0.0:
                w = [1.0] * len(fresh)
            total = sum(w)
            var = sum(wi * s.p for wi, s in zip(w, fresh, strict=True)) / total
            self._last_zone = (now, var)
            mean = sum(wi * (s.t + s.offset) for wi, s in zip(w, fresh, strict=True)) / total
            return mean, math.sqrt(var)
        if self._last_zone is None:
            return None, math.inf
        ts0, var0 = self._last_zone
        return None, math.sqrt(var0 + EST_ZONE_VAR_PER_H * (now - ts0) / HOUR_S)

    @property
    def state(self) -> EstimatorState:
        return EstimatorState(
            sensors=tuple(
                SensorEstimate(eid, s.t, s.p, s.y_last, s.ts_last, s.q, s.q_r)
                for eid, s in self._sensors.items()
            ),
            d=self._d,
            p_d=self._p_d,
            ts=self._ts,
        )

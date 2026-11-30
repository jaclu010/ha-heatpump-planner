"""Synthetic two-zone house for the v0.4 tests: upper radiators + lower concrete slab behind one aggregate
on/off thermostat (7 loops + 1 always open), shared supply from a heating curve, hot-water cycles. Minute
stepped with its own equations (no planner code), recorded as 15-min bins; no real data."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from custom_components.heatpump_planner.core.bins import TrainingBins

T0 = 1_790_035_200  # 2026-09-21 00:00 UTC
DAY = 86400


@dataclass(frozen=True)
class Truth:
    c_up: float = 10.0  # kWh/K
    ua_up: float = 0.12
    k_em: float = 0.16  # radiators kW/K of (Ts − T_up)
    gain_up: float = 0.3
    c_slab: float = 4.5
    k_f: float = 1.0
    c_room: float = 1.5
    ua_low: float = 0.08
    k_c: float = 0.15
    gain_low: float = 0.3
    k_loop: float = 0.0625  # per loop, 8 loops
    loops: int = 7  # thermostat loops (+1 always open)
    hyst: float = 0.3
    sp: float = 20.5
    beta0: float = 27.0
    s: float = 0.5
    g: float = 1.5
    p0: float = 0.03

    def cop(self, ts: np.ndarray | float) -> np.ndarray | float:
        return 4.2 - 0.07 * (np.asarray(ts) - 30.0)


@dataclass
class Run:
    bins: TrainingBins
    p_true: np.ndarray  # kW per bin
    q_low: np.ndarray  # kW per bin
    q_up: np.ndarray
    t_up: np.ndarray  # per bin mean


def make(days: int = 10, truth: Truth | None = None, seed: int = 3, excite: bool = True) -> Run:
    truth = truth or Truth()
    rng = np.random.default_rng(seed)
    n_min = days * 1440
    t = T0 + 60 * np.arange(n_min)
    h = (t % DAY) / 3600
    dayf = (t - T0) / DAY
    t_out = -3 + 3 * np.sin(2 * np.pi * (h - 9) / 24) + 3 * np.sin(2 * np.pi * dayf / 5.3)
    offset = np.where(((h >= 1) & (h < 5)) | ((h >= 13) & (h < 15)), 2.0, 0.0) if excite else np.zeros(n_min)
    hw = (((h >= 7) & (h < 7 + 25 / 60)) | ((h >= 19) & (h < 19 + 25 / 60))).astype(float)
    tf = t_out.copy()
    for i in range(1, n_min):
        tf[i] = tf[i - 1] + (t_out[i] - tf[i - 1]) * (1 - np.exp(-1 / 180))
    ts = truth.beta0 + truth.s * (20 - tf) + truth.g * offset
    up, room, slab, on = 20.0, 20.5, 24.0, True
    rec = {k: np.empty(n_min) for k in ("t_up", "t_low", "q_up", "q_low", "p", "g")}
    dt = 1 / 60
    for i in range(n_min):
        if on and room > truth.sp + truth.hyst / 2:
            on = False
        elif not on and room < truth.sp - truth.hyst / 2:
            on = True
        flow = 1.0 - hw[i]
        g = (1 + (truth.loops if on else 0)) / (truth.loops + 1)
        q_low = truth.k_loop * (truth.loops + 1) * g * flow * max(ts[i] - slab, 0.0)
        q_up = truth.k_em * flow * max(ts[i] - up, 0.0)
        p = truth.p0 + (q_up + q_low) / truth.cop(ts[i]) + 1.8 * hw[i]
        f = truth.k_f * (slab - room)
        up += (
            dt * (q_up - truth.ua_up * (up - t_out[i]) + truth.k_c * (room - up) + truth.gain_up) / truth.c_up
        )
        slab += dt * (q_low - f) / truth.c_slab
        room += (
            dt
            * (f - truth.ua_low * (room - t_out[i]) + truth.k_c * (up - room) + truth.gain_low)
            / truth.c_room
        )
        for k, v in (("t_up", up), ("t_low", room), ("q_up", q_up), ("q_low", q_low), ("p", p), ("g", g)):
            rec[k][i] = v

    def bin15(x: np.ndarray) -> np.ndarray:
        return x.reshape(-1, 15).mean(axis=1)

    nb = n_min // 15
    t_low_q = np.round(bin15(rec["t_low"]) / 0.1) * 0.1 + rng.normal(0, 0.0, nb)
    cols = {
        "t_out": bin15(t_out), "ts_calc": bin15(ts), "offset": bin15(offset), "hw": bin15(hw),
        "p_hp_kw": bin15(rec["p"]), "t_low": t_low_q, "t_in": np.round(bin15(rec["t_up"]) / 0.1) * 0.1,
    }  # fmt: skip
    bins = TrainingBins(t=t[::15].astype(np.int64), dt_h=np.full(nb, 0.25), cols=cols)
    return Run(bins, bin15(rec["p"]), bin15(rec["q_low"]), bin15(rec["q_up"]), bin15(rec["t_up"]))

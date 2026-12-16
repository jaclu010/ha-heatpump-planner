"""Small synthetic house for the learning tests: truth simulated with core.thermal.step_exact."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from custom_components.heatpump_planner.core.bins import COLUMNS, TrainingBuffer
from custom_components.heatpump_planner.core.curve import lowpass
from custom_components.heatpump_planner.core.thermal import step_exact
from custom_components.heatpump_planner.core.types import HouseParams

DAY = 86400
T0 = 1_790_035_200  # 2026-09-21 00:00 UTC, a whole day
TRUTH = HouseParams(a=0.012, b=0.016, c=4e-4, d=0.06, w=0.0, e=0.0)


@dataclass
class Synth:
    t: np.ndarray  # bin starts
    cols: dict[str, np.ndarray]
    temp: np.ndarray  # true indoor at bin starts (len n + 1, last = end)
    events: dict[str, list[tuple[int, float]]] = field(default_factory=dict)

    def buffer(self) -> TrainingBuffer:
        buf = TrainingBuffer()
        rows = [{"t": int(t), **{c: float(self.cols[c][i]) for c in self.cols}} for i, t in enumerate(self.t)]
        buf.extend(rows)
        for sid, evs in self.events.items():
            for ts, v in evs:
                buf.add_indoor(sid, ts, v)
        return buf


def make(
    days: int = 21,
    house: HouseParams = TRUTH,
    excite: bool = True,
    sparse: bool = True,
    dense: bool = False,
    seed: int = 1,
    t_adj: float | None = None,
    u_cap: float = math.inf,
    step: float = 0.2,
    day_gain: float = 0.0,
    sun_days: str = "varied",
) -> Synth:
    """Winter-ish weather, price-driven offsets (or constant), a NIBE-like curve and quantised sensors."""
    rng = np.random.default_rng(seed)
    n = days * 96
    t = T0 + 900 * np.arange(n)
    h = (t % DAY) / 3600 + 0.125
    day = (t - T0) / DAY
    t_out = -2 + 3.5 * np.sin(2 * np.pi * (h - 9) / 24) + 4 * np.sin(2 * np.pi * day / 6.3)
    t_out = t_out + np.cumsum(rng.normal(0, 0.05, n))
    shape = np.clip(np.sin(np.pi * (h - 8) / 8), 0, None)
    if sun_days == "same":  # every day the same sun: GHI is only a daily pattern
        ghi = 130 * shape
    elif sun_days == "contrast":  # clear and overcast days in turn (v0.4.4)
        ghi = 220 * shape * np.where(rng.random(days)[day.astype(int)] < 0.5, 1.0, 0.25)
    else:
        ghi = 220 * shape * (0.6 + 0.4 * np.sin(day))
    # v0.4.4: internal gains by the clock (cooking, occupancy), K/h on top of d from 10 to 18
    gain = np.where((h >= 10) & (h < 18), day_gain, 0.0)
    wind = 3 + 2 * np.sin(2 * np.pi * day / 4.1)
    if excite:
        hour = h.astype(int)
        offset = np.where((hour >= 1) & (hour < 5), 2.0, 0.0)
        offset = np.where(((hour >= 7) & (hour < 9)) | ((hour >= 17) & (hour < 20)), -2.0, offset)
        offset = offset + np.where(day.astype(int) % 3 == 0, 1.0, 0.0) * (offset == 0)
    else:
        offset = np.zeros(n)
    tf = lowpass(t_out, 0.25, 3.0)
    ts = np.clip(24.0 + 0.5 * (20.0 - tf) + 1.6 * offset, 20.0, 55.0)
    hw = np.zeros(n)
    hw[(t % DAY) // 900 == 26] = 1.0
    hw[(t % DAY) // 900 == 73] = 0.6
    adj = np.full(n, math.nan if t_adj is None else t_adj)
    temp = np.empty(n + 1)
    temp[0] = 21.0
    for i in range(n):
        hp = (
            house
            if not gain[i]
            else HouseParams(house.a, house.b, house.c, house.d + gain[i], house.w, house.e)
        )
        temp[i + 1] = step_exact(
            np.array([temp[i]]), t_out[i], ts[i], ghi[i], wind[i], adj[i], hw[i], u_cap, 0.0, hp, 0.25
        )[0][0]
    cols = {c: np.full(n, math.nan) for c in COLUMNS}
    cols.update(t_out=t_out, ts_calc=ts, offset=offset, hw=hw, ghi=ghi, wind=wind, aux_kw=np.zeros(n))
    cols.update(t_adj=adj, wrote=np.zeros(n), mode_live=np.zeros(n), vent_ok=np.ones(n))
    syn = Synth(t=t, cols=cols, temp=temp)
    minute_t = T0 + 120 * np.arange(n * 15 // 2 + 1)
    minute_temp = np.interp(minute_t, np.append(t, t[-1] + 900), temp)
    if sparse:
        syn.events["sensor.sparse"] = _quantised(minute_t, minute_temp, res=0.1, step=step)
    if dense:
        syn.events["sensor.dense"] = [
            (int(ts_), round(float(v), 2)) for ts_, v in zip(minute_t[::5], minute_temp[::5], strict=True)
        ]
    return syn


def _quantised(times: np.ndarray, temp: np.ndarray, res: float, step: float) -> list[tuple[int, float]]:
    """Report the value rounded to `res` whenever it differs from the last report by ≥ `step`."""
    out = []
    last = None
    for ts, v in zip(times.tolist(), temp.tolist(), strict=True):
        r = round(round(v / res) * res, 2)
        if last is None or abs(r - last) >= step - 1e-9:
            out.append((int(ts), r))
            last = r
    return out

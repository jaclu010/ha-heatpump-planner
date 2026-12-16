"""v0.4.4: a day of the heater-cap guard on the field pattern of the December shadow week.

Minute series (deterministic): house 0.6–2.5 kW (noise plus short cooking spikes), compressor 1–3.4 kW, the
heater's draw without a cap 0–2.5 kW (an evening run) or, on the binding day, up to 5 kW. Day group 06–22 with
this month's day peak 6.41 kW and F_min 4 kW (the property may reach max(6.41, 4 + house)); night uncapped.

The plan is idealised: per quarter of the next two hours the room is the day allowance (from the last hour's
house mean, as the coordinator computes it) minus the interval's compressor draw, and the need is the heater's
draw. `run(policy=False)` drives v0.4.3 (the planned cap is the rule's allowance − compressor, with plan_caps'
"keep the value in force when the heater fits under it"); `run(policy=True)` the v0.4.4 guard. Both run live
with the reactive guard every minute, 12 writes a day, 15 minutes apart."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from custom_components.heatpump_planner.core.heater_cap import (
    CapGuardInputs,
    CapPolicy,
    decide_cap,
    live_threshold,
    snap_down,
)
from custom_components.heatpump_planner.core.types import Mode

DAY0 = 1_797_120_000 - 1_797_120_000 % 86400  # a UTC midnight
NOMINAL, STEP, PEAK, F_MIN = 6.5, 0.5, 6.41, 4.0
DAY_HOURS = (6, 22)


@dataclass
class DayResult:
    writes: int
    shadow_changes: int  # v0.4.3 in shadow: how often `would_write` changed (the field symptom)
    worst_over_kw: float  # worst day hour: property mean − max(PEAK, F_MIN + house mean)
    hours_over: int  # day hours above it by more than 0.05 kW
    heater_kwh: float
    caps: list[tuple[int, float]]


def _levels(rng: np.random.Generator, n: int, lo: float, hi: float, every: tuple[int, int]) -> np.ndarray:
    """Piecewise-constant levels in [lo, hi], each held for a random number of minutes."""
    out, t = np.empty(n), 0
    while t < n:
        k = int(rng.integers(*every))
        out[t : t + k] = rng.uniform(lo, hi)
        t += k
    return out


def series(binding: bool, seed: int = 7) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    m = np.arange(24 * 60)
    hour = m / 60.0
    house = _levels(rng, len(m), 0.6, 2.0, (3, 15))  # fridge, lights, electronics, oven
    for start in (7 * 60 + 10, 11 * 60 + 40, 12 * 60 + 15, 17 * 60 + 5, 18 * 60 + 30):  # cooking, kettle
        house[start : start + int(rng.integers(8, 25))] += rng.uniform(0.6, 0.9)
    house = np.clip(house, 0.6, 2.5)
    comp = _levels(rng, len(m), 1.0, 3.4, (10, 35))  # the compressor's frequency steps
    heater = np.zeros(len(m))
    evening = (hour >= 16.5) & (hour < 22.0)
    if not binding:  # the field week: with the heater on, the property stayed far below the threshold
        comp[evening] = np.minimum(comp[evening], 1.8)
    heater[evening] = np.clip(1.0 + 1.5 * np.sin(np.pi * (hour[evening] - 16.5) / 5.5), 0.0, 2.5)
    heater[(hour >= 9.0) & (hour < 9.5)] = 0.5
    if binding:  # a colder day: the heater needs up to 5 kW in the evening
        heater[evening] = np.clip(2.0 + 3.0 * np.sin(np.pi * (hour[evening] - 16.5) / 5.5), 0.0, 5.0)
    return {"house": house, "comp": comp, "heater": np.round(heater / STEP) * STEP}


def _day(minute: int) -> bool:
    return DAY_HOURS[0] * 60 <= minute % 1440 < DAY_HOURS[1] * 60


def run(policy: bool, binding: bool = False) -> DayResult:
    s = series(binding)
    house, comp, need = s["house"], s["comp"], s["heater"]
    n = len(house)
    cap, writes, raise_since = NOMINAL, [], None
    drawn = np.zeros(n)
    caps: list[tuple[int, float]] = []
    shadow_last, shadow_changes = None, 0
    for t in range(n):
        now = DAY0 + 60 * t
        last_hour = float(house[max(0, t - 60) : t].mean()) if t else float(house[0])
        allowance = max(F_MIN, PEAK - last_hour)
        if t % 15 == 0:  # the tick: plan and guard
            near = []
            for k in range(8):
                a, b = t + 15 * k, min(n, t + 15 * (k + 1))
                if a >= n:
                    break
                iv = slice(a - a % 60, min(n, a - a % 60 + 60))
                room = allowance - float(comp[iv].mean()) if _day(a) else math.inf
                near.append((now + 900 * k, now + 900 * (k + 1), room, float(need[a:b].max())))
            iv = slice(t - t % 60, min(n, t - t % 60 + 60))
            rule = snap_down(allowance - float(comp[iv].mean()), _g(now, cap, writes))
            planned = NOMINAL if not _day(t) else (min(NOMINAL, rule))
            if _day(t) and float(need[iv].max()) + STEP - 1e-6 <= cap <= rule + 1e-6:
                planned = cap  # v0.4.3 plan_caps: keep the value in force when the heater fits under it
            shadow = rule if _day(t) else NOMINAL  # v0.4.3 shadow: the entity stays at nominal, so no "keep"
            if shadow != shadow_last and shadow < NOMINAL:
                shadow_changes += 1
            shadow_last = shadow
            pol = (
                CapPolicy(near=tuple(near), uncapped_now=not _day(t), raise_since=raise_since)
                if policy
                else None
            )
            dec = decide_cap(_g(now, cap, writes, planned=planned, policy=pol, t=t, s=s, drawn=drawn))
            raise_since = dec.raise_since
        else:  # between ticks: the reactive guard only (at most once a minute)
            dec = decide_cap(_g(now, cap, writes, planned=None, policy=None if not policy else CapPolicy(
                near=(), uncapped_now=not _day(t), raise_since=raise_since), t=t, s=s, drawn=drawn))  # fmt: skip
            if not (dec.reactive or dec.emergency):
                dec = None
        if dec is not None and dec.write and dec.value is not None:
            cap = dec.value
            writes.append(now)
            caps.append((t, cap))
        drawn[t] = min(need[t], cap)
    prop = house + comp + drawn
    worst, over = -math.inf, 0
    for h in range(DAY_HOURS[0], DAY_HOURS[1]):
        sl = slice(60 * h, 60 * h + 60)
        excess = float(prop[sl].mean()) - max(PEAK, F_MIN + float(house[sl].mean()))
        worst = max(worst, excess)
        over += excess > 0.05
    return DayResult(len(writes), shadow_changes, worst, over, float(drawn.sum() / 60), caps)


def _g(now: int, cap: float, writes: list[int], planned: float | None = NOMINAL, policy: CapPolicy | None = None,
       t: int | None = None, s: dict | None = None, drawn: np.ndarray | None = None) -> CapGuardInputs:  # fmt: skip
    kw: dict = {}
    if t is not None and s is not None and drawn is not None:
        start = t - t % 60
        so_far = s["house"][start:t] + s["comp"][start:t] + drawn[start:t]
        heater_now = min(float(s["heater"][t]), cap)
        house_now = float(s["house"][t])
        thr = live_threshold("day" if _day(t) else "night", PEAK, allowance_min_kw=F_MIN, night_uncapped=True,
                             day_peak_kw=PEAK, house_kw=house_now)  # fmt: skip
        kw = {
            "threshold_kw": thr, "interval_s": 3600, "interval_kwh": float(so_far.sum() / 60) if t > start else 0.0,
            "grid_kw": house_now + float(s["comp"][t]) + heater_now, "heater_kw": heater_now,
        }  # fmt: skip
    return CapGuardInputs(
        now=now, mode=Mode.LIVE, planned=planned, current=cap, nominal_kw=NOMINAL, step_kw=STEP, min_kw=0.0,
        min_interval_s=900, max_writes_day=12, writes_24h=sum(1 for w in writes if w > now - 86400),
        last_write_ts=writes[-1] if writes else None, hold_until=None, ready_since=DAY0 - 3600, t_in=20.5,
        t_in_sigma=0.1, floor=18.5, policy=policy, **kw,
    )  # fmt: skip

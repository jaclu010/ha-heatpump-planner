"""Power tariff: groups, monthly peaks, free caps, base-load profile and the planner context."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import datetime

import numpy as np

from .defaults import TARIFF_HEADROOM_PREV
from .timegrid import align_down, local_parts, zone
from .types import PeakState, TariffContext, TariffGroup, TariffSpec

NEXT_SUFFIX = "@next"  # context group name for slots after a period rollover inside the horizon


def interval_kw(kwh: float, interval_min: int) -> float:
    """Mean kW of an interval from its energy."""
    return kwh * 60.0 / interval_min


def period_of(ts: int, tz: str) -> str:
    """Billing period ("YYYY-MM", local) containing `ts`."""
    t = datetime.fromtimestamp(ts, zone(tz))
    return f"{t.year:04d}-{t.month:02d}"


def group_for(ts: int, tz: str, spec: TariffSpec) -> TariffGroup | None:
    """First group with a window matching the local minute, weekday and month of `ts`."""
    minute, weekday, month, _ = local_parts(ts, tz)
    for g in spec.groups:
        for start, end, wd_mask, month_mask in g.windows:
            if not (wd_mask >> weekday) & 1 or not (month_mask >> (month - 1)) & 1:
                continue
            if start == end or (start <= minute < end if start < end else minute >= start or minute < end):
                return g
    return None


def base_group(name: str) -> str:
    """Group name without the rollover suffix."""
    return name.removesuffix(NEXT_SUFFIX)


def _nth(peaks: Sequence[tuple[int, float]], n: int) -> float:
    return peaks[n - 1][1] if len(peaks) >= n else 0.0


def update_peaks(st: PeakState, interval_start: int, kw: float, tz: str, spec: TariffSpec) -> PeakState:
    """Add one closed interval's mean kW; rolls the period over when the interval is in a new month."""
    period = period_of(interval_start, tz)
    if period != st.period:
        if period < st.period:
            return st
        nth = {g.name: _nth(st.peaks.get(g.name, ()), g.top_n) for g in spec.groups}
        st = PeakState(period=period, peaks={}, prev_period_nth=nth)
    g = group_for(interval_start, tz, spec)
    if g is None or not math.isfinite(kw):
        return st
    value = kw * g.weight
    entries = [p for p in st.peaks.get(g.name, ()) if p[0] != interval_start]
    if g.distinct_days:
        day = local_parts(interval_start, tz)[3]
        same = [p for p in entries if local_parts(p[0], tz)[3] == day]
        if any(v >= value for _, v in same):
            return _with(st, g, entries)
        entries = [p for p in entries if p not in same]
    entries.append((interval_start, value))
    return _with(st, g, entries)


def _with(st: PeakState, g: TariffGroup, entries: list[tuple[int, float]]) -> PeakState:
    top = tuple(sorted(entries, key=lambda p: (-p[1], p[0]))[: g.top_n])
    return PeakState(period=st.period, peaks={**st.peaks, g.name: top}, prev_period_nth=st.prev_period_nth)


def seed_peaks(series: Sequence[tuple[int, float]], prev_series: Sequence[tuple[int, float]], tz: str,
               spec: TariffSpec, now: int) -> PeakState:  # fmt: skip
    """Peaks of the period containing `now` from (interval_start, kW) rows of this and the previous period."""
    period = period_of(now, tz)
    prev = PeakState(period="0000-00", peaks={}, prev_period_nth={})
    for ts, kw in sorted(prev_series):
        if period_of(ts, tz) < period:
            prev = update_peaks(prev, ts, kw, tz, spec)
    nth = {g.name: _nth(prev.peaks.get(g.name, ()), g.top_n) for g in spec.groups}
    st = PeakState(period=period, peaks={}, prev_period_nth=nth)
    for ts, kw in sorted(series):
        if period_of(ts, tz) == period:
            st = update_peaks(st, ts, kw, tz, spec)
    return st


def free_cap(st: PeakState, g: TariffGroup, headroom_prev: float = TARIFF_HEADROOM_PREV) -> float:
    """F_g = max(top_n-th peak (0 if fewer), headroom × last period's N-th peak), weighted kW."""
    return max(_nth(st.peaks.get(g.name, ()), g.top_n), headroom_prev * st.prev_period_nth.get(g.name, 0.0))


def has_data(st: PeakState, g: TariffGroup) -> bool:
    """False until the group has any peak this period or last; the charge then counts as 0."""
    return bool(st.peaks.get(g.name)) or st.prev_period_nth.get(g.name, 0.0) > 0


def base_profile(
    hours: Sequence[tuple[int, float]], tz: str, quantile: float
) -> dict[tuple[int, int], float]:
    """Base load quantile per (weekday, local hour); thin keys fall back to the hour, then to all data."""
    by_key: dict[tuple[int, int], list[float]] = defaultdict(list)
    by_hour: dict[int, list[float]] = defaultdict(list)
    for ts, kw in hours:
        if not math.isfinite(kw):
            continue
        minute, weekday, _, _ = local_parts(ts, tz)
        by_key[weekday, minute // 60].append(kw)
        by_hour[minute // 60].append(kw)
    every = [v for vals in by_hour.values() for v in vals]
    if not every:
        return {}
    q_all = float(np.quantile(every, quantile))
    out = {}
    for wd in range(7):
        for hour in range(24):
            vals = by_key.get((wd, hour), [])
            if len(vals) < 2:
                vals = by_hour.get(hour, [])
            out[wd, hour] = float(np.quantile(vals, quantile)) if len(vals) >= 2 else q_all
    return out


def context(st: PeakState, spec: TariffSpec, profile: Mapping[tuple[int, int], float], slot_starts: Sequence[int],
            tz: str, live_base_kw: float | None, period_rollover: int | None,
            live_until: int | None = None) -> TariffContext:  # fmt: skip
    """Planner view of the tariff per 15-min slot.

    Groups without any data are left out (free). Slots at or after `period_rollover` belong to the
    group "<name>@next" with F = headroom × this period's N-th peak. The live base raises the profile
    for slots before `live_until` (default: the end of the current interval).
    """
    interval_s = spec.interval_min * 60
    if live_until is None and slot_starts:
        live_until = align_down(slot_starts[0], interval_s) + interval_s
    groups, base = [], []
    for ts in slot_starts:
        g = group_for(ts, tz, spec)
        name = None
        if g is not None and has_data(st, g):
            name = g.name + (NEXT_SUFFIX if period_rollover is not None and ts >= period_rollover else "")
        groups.append(name)
        _, weekday, _, _ = local_parts(ts, tz)
        b = profile.get((weekday, local_parts(ts, tz)[0] // 60), 0.0)
        if live_base_kw is not None and live_until is not None and ts < live_until:
            b = max(b, live_base_kw)
        base.append(float(b))
    caps, rate, top_n, weight = {}, {}, {}, {}
    for g in spec.groups:
        if not has_data(st, g):
            continue
        nxt = g.name + NEXT_SUFFIX
        caps[g.name] = free_cap(st, g)
        caps[nxt] = TARIFF_HEADROOM_PREV * _nth(st.peaks.get(g.name, ()), g.top_n)
        for name in (g.name, nxt):
            rate[name], top_n[name], weight[name] = g.rate, g.top_n, g.weight
    used = set(groups)
    keep = [k for k in caps if k in used]
    return TariffContext(
        group_of_slot=tuple(groups),
        base_kw=tuple(base),
        free_cap={k: caps[k] for k in keep},
        rate={k: rate[k] for k in keep},
        top_n={k: top_n[k] for k in keep},
        weight={k: weight[k] for k in keep},
        interval_s=interval_s,
    )


def charge(peak_kw: float, free_kw: float, rate: float, top_n: int) -> float:
    """Marginal charge of a weighted interval peak above the free level."""
    return rate * max(0.0, peak_kw - free_kw) / top_n

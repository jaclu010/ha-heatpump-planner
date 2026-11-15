"""UTC-epoch time helpers: quarter alignment, DST-safe local parts and windows, resampling."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import numpy as np

from .types import HOUR_S, SLOT_S, RawPrice

NORDPOOL_TZ = "Europe/Oslo"  # CET/CEST: Nord Pool delivery days


@lru_cache(maxsize=16)
def zone(tz: str) -> ZoneInfo:
    """Cached ZoneInfo for an IANA name."""
    return ZoneInfo(tz)


def align_down(ts: int, step: int = SLOT_S) -> int:
    """Floor `ts` to a multiple of `step` (UTC epoch grid)."""
    return ts - ts % step


def slots(start: int, n: int, step: int = SLOT_S) -> list[int]:
    """`n` grid starts from `start`."""
    return [start + i * step for i in range(n)]


def local_parts(ts: int, tz: str) -> tuple[int, int, int, int]:
    """(minute_of_day, weekday 0=Mon, month 1..12, ordinal date) in local time."""
    t = datetime.fromtimestamp(ts, zone(tz))
    return t.hour * 60 + t.minute, t.weekday(), t.month, t.date().toordinal()


def in_window(minute: int, start_min: int, end_min: int) -> bool:
    """True if `minute` is in [start, end); crossing midnight allowed; start == end means all day."""
    if start_min == end_min:
        return True
    if start_min < end_min:
        return start_min <= minute < end_min
    return minute >= start_min or minute < end_min


def local_midnight(d: date, tz: str) -> int:
    """Epoch of local midnight starting day `d`."""
    return int(datetime.combine(d, time(), zone(tz)).timestamp())


def day_bounds(d: date, tz: str) -> tuple[int, int]:
    """(start, end) epochs of local day `d`; 23 h or 25 h long on DST days."""
    return local_midnight(d, tz), local_midnight(d + timedelta(days=1), tz)


def cet_date(ts: int) -> date:
    """Nord Pool delivery date (Europe/Oslo) containing `ts`."""
    return datetime.fromtimestamp(ts, zone(NORDPOOL_TZ)).date()


def next_local_hour(ts: int, tz: str) -> int:
    """Epoch of the first local full hour strictly after `ts`."""
    t = datetime.fromtimestamp(ts, zone(tz)).replace(minute=0, second=0, microsecond=0)
    return int(t.timestamp()) + HOUR_S


def resample(points: Sequence[RawPrice], start: int, n: int, step: int) -> list[float]:
    """Time-weighted mean of `points` over each grid slot; a coarser point is held over the slots it covers.

    Slots no point covers are NaN. NaN point values are ignored.
    """
    acc = [0.0] * n
    wsum = [0.0] * n
    end = start + n * step
    for p in points:
        if p.end <= p.start or p.end <= start or p.start >= end or math.isnan(p.value):
            continue
        i0 = max(0, (p.start - start) // step)
        i1 = min(n, -((start - p.end) // step))  # ceil
        for i in range(i0, i1):
            s = start + i * step
            w = min(p.end, s + step) - max(p.start, s)
            if w > 0:
                acc[i] += w * p.value
                wsum[i] += w
    return [a / w if w > 0 else math.nan for a, w in zip(acc, wsum, strict=True)]


def interp_linear(times: Sequence[int], values: Sequence[float], at: Sequence[int]) -> list[float]:
    """Linear interpolation, holding the end values; NaN inputs are skipped; all NaN if nothing is known."""
    t = np.asarray(times, dtype=float)
    v = np.asarray(values, dtype=float)
    ok = ~np.isnan(v)
    if not ok.any():
        return [math.nan] * len(at)
    order = np.argsort(t[ok], kind="stable")
    return np.interp(np.asarray(at, dtype=float), t[ok][order], v[ok][order]).tolist()

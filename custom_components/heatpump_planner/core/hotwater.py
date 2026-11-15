"""Hot-water boost window selection."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace

from .defaults import HW_LOCK_S
from .tariff import base_group
from .timegrid import align_down, local_parts
from .types import HOUR_S, SLOT_S, ComfortSchedule, HwBlock, PriceSeries, TariffContext

LOOKAHEAD_S = 24 * HOUR_S


@dataclass(frozen=True)
class HwSettings:
    enabled: bool
    duration_min: int
    kwh: float
    max_per_day: int
    min_gap_h: float
    min_spread_rel: float
    respect_quiet: bool
    avoid_tariff_groups: tuple[str, ...]
    start_below_c: float | None


def plan_boosts(prices: PriceSeries, comfort: ComfortSchedule, tariff: TariffContext | None, tz: str,
                s: HwSettings, last_boost_ts: int | None, locked: Sequence[HwBlock], p_ref: float, now: int
                ) -> tuple[HwBlock, ...]:  # fmt: skip
    """Cheapest qualifying boost windows in the next 24 h of known prices.

    Blocks from `locked` that start within HW_LOCK_S (or are already running) are carried over unchanged.
    `last_boost_ts` is the start of the last executed boost. The tariff context is indexed from the
    current slot.
    """
    if not s.enabled:
        return ()
    kept = tuple(
        replace(b, locked=True) for b in locked if b.end > now and (b.locked or b.start - now <= HW_LOCK_S)
    )
    width = max(1, math.ceil(s.duration_min * 60 / SLOT_S))
    first = -(-now // SLOT_S) * SLOT_S  # next slot boundary at or after now
    slot0 = align_down(now)
    known: list[tuple[int, float]] = []
    for i, (v, est) in enumerate(zip(prices.total, prices.estimated, strict=True)):
        ts = prices.start + i * SLOT_S
        if first <= ts < now + LOOKAHEAD_S and not est and math.isfinite(v):
            known.append((ts, v))
    if not known:
        return kept
    mean_24h = sum(v for _, v in known) / len(known)
    price_at = dict(known)

    def usable(ts: int) -> bool:
        if ts not in price_at:
            return False
        if s.respect_quiet:
            i = (ts - comfort.start) // SLOT_S
            if 0 <= i < len(comfort.quiet) and comfort.quiet[i]:
                return False
        if tariff is not None and s.avoid_tariff_groups:
            j = (ts - slot0) // SLOT_S
            g = tariff.group_of_slot[j] if 0 <= j < len(tariff.group_of_slot) else None
            if g is not None and base_group(g) in s.avoid_tariff_groups:
                return False
        return True

    candidates = []
    for ts, _ in known:
        window = [ts + k * SLOT_S for k in range(width)]
        if all(usable(t) for t in window):
            mean = sum(price_at[t] for t in window) / width
            if mean_24h - mean >= s.min_spread_rel * p_ref:
                candidates.append((mean, ts))

    gap = s.min_gap_h * HOUR_S
    taken = [b.start for b in kept] + ([last_boost_ts] if last_boost_ts is not None else [])
    per_day: dict[int, int] = {}
    for t in taken:
        day = local_parts(t, tz)[3]
        per_day[day] = per_day.get(day, 0) + 1
    chosen = list(kept)
    for _, ts in sorted(candidates):
        day = local_parts(ts, tz)[3]
        if per_day.get(day, 0) >= s.max_per_day or any(abs(ts - t) < gap for t in taken):
            continue
        end = ts + width * SLOT_S
        chosen.append(HwBlock(start=ts, end=end, kwh=s.kwh, planned_at=now, locked=ts - now <= HW_LOCK_S))
        taken.append(ts)
        per_day[day] = per_day.get(day, 0) + 1
    return tuple(sorted(chosen, key=lambda b: b.start))

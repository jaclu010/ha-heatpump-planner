"""Per-slot comfort schedule: target, band, floor, night settings, quiet night and morning ramp.

v0.4.5: the night settings (night target = day target − setback, bounded by the night floor; a negative
setback is a warmer night) and the quiet night (no boosting) are separate switches over the same night times.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time

import numpy as np

from .defaults import (
    QUIET_END_ALLOWED,
    QUIET_END_WEEKDAY_MIN,
    QUIET_START_ALLOWED,
    QUIET_START_MIN,
)
from .timegrid import local_parts, zone
from .types import HOUR_S, SLOT_S, ComfortSchedule

QUIET_TARGET_ABOVE_FLOOR = 0.3  # quiet target ≥ quiet_floor + this
QUIET_FLOOR_MARGIN = 0.5  # quiet hard floor ≤ quiet_floor − this
_DAY_S = 24 * HOUR_S


@dataclass(frozen=True)
class ComfortSettings:
    day_target: float
    band_below: float
    band_above: float
    comfort_min: float
    quiet_enabled: bool  # quiet night: the night times are quiet (no boosting)
    quiet_start_min: int
    quiet_end_weekday_min: int
    quiet_end_weekend_min: int
    quiet_setback: float
    quiet_floor: float
    morning_ramp_h: float
    early_start_earliest_min: int
    # v0.4.5: the night settings (target, band, floor) apply in the night times; None = as quiet_enabled
    # (v0.4.4: one switch did both)
    night_enabled: bool | None = None

    @property
    def night_on(self) -> bool:
        return self.quiet_enabled if self.night_enabled is None else self.night_enabled


def sanitize(s: ComfortSettings) -> tuple[ComfortSettings, tuple[str, ...]]:
    """Apply the quiet-time fallbacks (start → 22:00, ends → 06:00); returns the notes for `status`."""
    notes: list[str] = []
    changes: dict[str, int] = {}
    if not QUIET_START_ALLOWED[0] <= s.quiet_start_min <= QUIET_START_ALLOWED[1]:
        changes["quiet_start_min"] = QUIET_START_MIN
        notes.append("quiet_start_fallback")
    for key in ("quiet_end_weekday_min", "quiet_end_weekend_min"):
        if not QUIET_END_ALLOWED[0] <= getattr(s, key) <= QUIET_END_ALLOWED[1]:
            changes[key] = QUIET_END_WEEKDAY_MIN
            notes.append(key.removesuffix("_min") + "_fallback")
    return (replace(s, **changes) if changes else s), tuple(notes)


def _night_end(ts: int, from_min: int, tz: str, s: ComfortSettings, workday_of: Callable[[int], bool]
               ) -> int | None:  # fmt: skip
    """End of the night `ts` lies in, counting the night from local minute `from_min`; None outside it.

    The end is the weekday end if the morning's date is a workday, else the weekend end.
    """

    def end_minute(morning_ts: int) -> int:
        return s.quiet_end_weekday_min if workday_of(morning_ts) else s.quiet_end_weekend_min

    minute = local_parts(ts, tz)[0]
    if minute >= from_min:
        morning = ts + _DAY_S // 2
        return _at_minute(morning, tz, end_minute(morning))
    end = end_minute(ts)
    return _at_minute(ts, tz, end) if minute < end else None


def _at_minute(ts: int, tz: str, minute: int) -> int:
    """Epoch of local `minute` on the local date containing `ts`."""
    day = datetime.fromtimestamp(ts, zone(tz)).date()
    return int(datetime.combine(day, time(minute // 60, minute % 60), zone(tz)).timestamp())


def _quiet_flags(starts: list[int], tz: str, s: ComfortSettings, early_start_active: bool,
                 workday_of: Callable[[int], bool], now: int, enabled: bool | None = None
                 ) -> list[bool]:  # fmt: skip
    """Per slot: in the night times with the switch `enabled` (default: the quiet night), or in an early start
    (which starts the night now whatever the switches say, as before)."""
    on = s.quiet_enabled if enabled is None else enabled
    early_until = (
        _night_end(now, s.early_start_earliest_min, tz, s, workday_of) if early_start_active else None
    )
    out = []
    for ts in starts:
        quiet = on and _night_end(ts, s.quiet_start_min, tz, s, workday_of) is not None
        out.append(quiet or (early_until is not None and now - SLOT_S < ts < early_until))
    return out


def night_values(s: ComfortSettings) -> tuple[float, float, float, float]:
    """(target, lower, upper, floor) in the night settings. The target is day − setback, never below the night
    floor + QUIET_TARGET_ABOVE_FLOOR; with a setback ≥ 0 the band reaches down to the night floor, with a
    negative one (a warmer night) the band moves up with the target and the upper limit too."""
    target = max(s.quiet_floor + QUIET_TARGET_ABOVE_FLOOR, s.day_target - s.quiet_setback)
    lower = s.quiet_floor if s.quiet_setback >= 0 else max(s.quiet_floor, target - s.band_below)
    upper = max(s.day_target, target) + s.band_above
    floor = min(s.comfort_min, s.quiet_floor - QUIET_FLOOR_MARGIN)
    return target, lower, upper, floor


def build_schedule(
    start: int,
    n_slots: int,
    tz: str,
    s: ComfortSettings,
    early_start_active: bool,
    workday_of: Callable[[int], bool],
) -> ComfortSchedule:
    """Comfort values per 15-min slot from `start`. `workday_of(ts)` says if ts's local date is a workday."""
    s, _ = sanitize(s)
    ramp_slots = max(0, round(s.morning_ramp_h * HOUR_S / SLOT_S))
    starts = [start + (i - ramp_slots) * SLOT_S for i in range(n_slots + ramp_slots)]
    quiet_all = _quiet_flags(starts, tz, s, early_start_active, workday_of, start)
    night_all = _quiet_flags(starts, tz, s, early_start_active, workday_of, start, s.night_on)

    night_target, night_lower, night_upper, night_floor = night_values(s)
    day_lower, day_upper = s.day_target - s.band_below, s.day_target + s.band_above
    target, lower, upper, floor, ramp = [], [], [], [], []
    last_night_end: int | None = None
    for ts, night in zip(starts, night_all, strict=True):
        if night:
            last_night_end = ts + SLOT_S
            vals = (night_target, night_lower, night_upper, night_floor, False)
        elif last_night_end is not None and ramp_slots and ts < last_night_end + ramp_slots * SLOT_S:
            f = (ts + SLOT_S - last_night_end) / ((ramp_slots + 1) * SLOT_S)
            vals = (
                night_target + f * (s.day_target - night_target),
                night_lower + f * (day_lower - night_lower),
                night_upper + f * (day_upper - night_upper),
                s.comfort_min,
                True,
            )
        else:
            vals = (s.day_target, day_lower, day_upper, s.comfort_min, False)
        for col, v in zip((target, lower, upper, floor, ramp), vals, strict=True):
            col.append(v)
    keep = slice(ramp_slots, None)
    return ComfortSchedule(
        start=start,
        target=tuple(float(v) for v in target[keep]),
        lower=tuple(float(v) for v in lower[keep]),
        upper=tuple(float(v) for v in upper[keep]),
        floor=tuple(float(v) for v in floor[keep]),
        quiet=tuple(quiet_all[keep]),
        ramp=tuple(ramp[keep]),
        night=tuple(night_all[keep]),
    )


def quiet_now(
    now: int, tz: str, s: ComfortSettings, early_start_active: bool, workday_of: Callable[[int], bool]
) -> bool:
    """True if the slot containing `now` is quiet."""
    s, _ = sanitize(s)
    return _quiet_flags([now - now % SLOT_S], tz, s, early_start_active, workday_of, now)[0]


def night_flags(c: ComfortSchedule) -> tuple[bool, ...]:
    """Per slot: the night settings apply (v0.4.4 schedules without the column: the quiet flags)."""
    return c.night if len(c.night) == len(c.quiet) else c.quiet


def schedule_arrays(c: ComfortSchedule, slot0: int, n: int) -> dict[str, np.ndarray]:
    """Schedule columns aligned to `n` slots from `slot0`; the edges are held."""
    idx = np.clip((slot0 - c.start) // SLOT_S + np.arange(n), 0, max(len(c.target) - 1, 0))
    out = {k: np.asarray(getattr(c, k))[idx] for k in ("target", "lower", "upper", "floor", "quiet", "ramp")}
    out["night"] = np.asarray(night_flags(c))[idx] if len(c.quiet) else out["quiet"]
    return out

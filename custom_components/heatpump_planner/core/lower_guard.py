"""v0.4: the lower-zone setpoint guard: whether (and what) to write to the floor-heating setpoint now.

The local thermostats keep regulating the loops; this only decides when a planned setpoint reaches them.
Order: mode off -> no output -> no request -> startup grace -> external hold -> deadband -> minimum interval
(skipped by the floor emergency) -> daily budget -> shadow (would write) -> write.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .types import Mode, Reason

EPS = 1e-6


@dataclass(frozen=True, slots=True)
class LowerGuardInputs:
    now: int
    mode: Mode  # effective: live only while both the lower select and the planner are live
    requested: float | None  # planned setpoint now; None = no plan (keep what is there)
    currents: tuple[float | None, ...]  # each setpoint entity's value (None = unavailable)
    sp_min: float
    sp_max: float
    sp_step: float
    floor: float  # lower floor protection: the setpoint never goes below it
    min_interval_s: int
    max_writes_day: int
    writes_24h: int
    last_write_ts: int | None
    hold_until: int | None
    ready_since: int | None
    t_low: float | None
    plan_reason: Reason = Reason.HOLD_LOW_TARGET  # the plan's reason, reported with a write


@dataclass(frozen=True, slots=True)
class LowerDecision:
    write: bool
    value: float | None  # the value written (live) or that would be written (shadow)
    target_value: float | None
    reason: Reason
    emergency: bool


def snap_setpoint(value: float, g: LowerGuardInputs) -> float:
    step = g.sp_step if g.sp_step > 0 else 0.5
    lo = max(g.sp_min, math.ceil((g.floor - EPS) / step) * step)
    return float(min(max(round(value / step) * step, lo), max(g.sp_max, lo)))


def decide_lower(g: LowerGuardInputs) -> LowerDecision:
    def no(reason: Reason, value: float | None = None) -> LowerDecision:
        return LowerDecision(False, None, value, reason, False)

    if g.mode == Mode.OFF:
        return no(Reason.MODE_OFF)
    known = [c for c in g.currents if c is not None and math.isfinite(c)]
    if not known:
        return no(Reason.OUTPUT_UNAVAILABLE)
    if g.requested is None or not math.isfinite(g.requested):
        return no(Reason.INPUTS_DEGRADED)
    value = snap_setpoint(g.requested, g)
    if g.ready_since is None or g.now < g.ready_since:
        return no(Reason.STARTUP_GRACE, value)
    if g.hold_until is not None and g.hold_until > g.now:
        return no(Reason.EXTERNAL_HOLD, value)
    half = (g.sp_step if g.sp_step > 0 else 0.5) / 2
    if all(abs(c - value) < half - EPS for c in known) and len(known) == len(g.currents):
        return no(Reason.DEADBAND, value)
    cold = g.t_low is not None and math.isfinite(g.t_low) and g.t_low < g.floor
    emergency = cold and value > min(known) + EPS
    recent = g.last_write_ts is not None and g.now - g.last_write_ts < g.min_interval_s
    if recent and not emergency:
        return no(Reason.MIN_INTERVAL, value)
    if g.writes_24h >= g.max_writes_day:
        return no(Reason.WRITE_BUDGET, value)
    if g.mode == Mode.SHADOW:
        return LowerDecision(False, value, value, Reason.SHADOW, emergency)
    return LowerDecision(
        True, value, value, Reason.LOW_FLOOR_PROTECT if emergency else g.plan_reason, emergency
    )

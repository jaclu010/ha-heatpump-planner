"""v0.4.2: the heater max-power guard: whether (and what) to write to the heater's max-power setting now.

The setting lives in the pump's EEPROM on many models, so writes are rationed: only on a change of at least
one step, at most every `min_interval_s` and `max_writes_day` times a day. Two paths skip the interval:

* floor emergency: indoor (minus its σ) below the minimum temperature: the heater goes back to its nominal
  power whatever the plan or the peak (the warmth comes first; the write is logged);
* reactive peak guard: the running tariff interval's projected mean power (energy so far + the property's
  power now for the rest of the interval) would exceed the threshold while the heater runs: the cap drops at
  once to what keeps the interval at the threshold. It still counts against the daily budget.

Order: off -> no output -> emergency -> reactive -> plan -> deadband -> hold -> startup grace -> interval ->
budget -> shadow (would write) -> write.

v0.4.3 (`live_threshold`): the threshold the reactive guard holds follows the heater-cap policy. In the day
group with a minimum allowance F_min set, the heat pump may draw max(F_min, day peak − house), i.e. the
property may reach max(day peak, F_min + house) with the house load measured now; in the night group with
the night cap off there is no threshold (never a reactive cut).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .types import HOUR_S, Mode, Reason

EPS = 1e-6
HEATER_RUNNING_KW = 0.05
REACTIVE_MARGIN_KW = 0.05  # the projection must exceed the threshold by this before the guard cuts
REACTIVE_MIN_LEFT_S = 60  # no reactive cut in the interval's last minute (it cannot move the mean)


@dataclass(frozen=True, slots=True)
class CapGuardInputs:
    now: int
    mode: Mode  # effective: live only while the heater select and the planner are live
    planned: float | None  # planned cap now (kW); None = no plan (keep what is there)
    current: float | None  # the entity's value (kW); None = unavailable
    nominal_kw: float
    step_kw: float
    min_kw: float
    min_interval_s: int
    max_writes_day: int
    writes_24h: int
    last_write_ts: int | None
    hold_until: int | None
    ready_since: int | None
    t_in: float | None
    t_in_sigma: float
    floor: float
    threshold_kw: float | None = None
    interval_s: int = HOUR_S
    interval_kwh: float | None = None  # property energy in the current tariff interval so far
    grid_kw: float | None = None  # property power now
    heater_kw: float | None = None  # heater power now
    plan_reason: Reason | None = None


@dataclass(frozen=True, slots=True)
class CapDecision:
    write: bool
    value: float | None  # the value written (live) or that would be written (shadow)
    target_value: float | None
    reason: Reason
    emergency: bool
    reactive: bool
    projected_kw: float | None = None  # the reactive guard's projection of the interval mean


def live_threshold(group: str | None, fallback: float | None, *, allowance_min_kw: float | None = None,
                   night_uncapped: bool = False, day_peak_kw: float | None = None, house_kw: float | None = None,
                   ceiling_kw: float | None = None) -> float | None:  # fmt: skip
    """v0.4.3: the property power threshold for the running interval under the heater-cap policy.

    `fallback` is v0.4.2's threshold (the "Effekttak", else the group's peak; None = none). Night with the night
    cap off: None. Day with F_min: max(day peak, F_min + house) (the floor alone without a peak), the
    "Effekttak" ceiling on top when set. Without a live house load the day rule falls back to v0.4.2."""
    if group == "night" and night_uncapped:
        return None
    if group == "day" and allowance_min_kw is not None and house_kw is not None and math.isfinite(house_kw):
        floor = float(allowance_min_kw) + max(0.0, float(house_kw))
        peak = day_peak_kw if day_peak_kw is not None and math.isfinite(day_peak_kw) else -math.inf
        thr = max(floor, float(peak))
        if ceiling_kw is not None and math.isfinite(ceiling_kw) and ceiling_kw > 0:
            thr = min(thr, float(ceiling_kw))
        return thr
    return fallback


def snap_down(value: float, g: CapGuardInputs) -> float:
    """Highest cap on the step grid at or below `value`, within min_kw..nominal_kw."""
    step = g.step_kw if g.step_kw > 0 else 0.5
    lo = max(0.0, g.min_kw)
    v = lo + math.floor((value - lo) / step + EPS) * step
    return float(min(max(v, lo), max(g.nominal_kw, lo)))


def projected(g: CapGuardInputs) -> tuple[float, float] | None:
    """(projected interval mean kW, interval hours left) from the energy so far and the power now."""
    if g.threshold_kw is None or g.interval_kwh is None or g.grid_kw is None or g.interval_s <= 0:
        return None
    start = g.now - g.now % g.interval_s
    left_s = start + g.interval_s - g.now
    if left_s < REACTIVE_MIN_LEFT_S:
        return None
    left_h, total_h = left_s / HOUR_S, g.interval_s / HOUR_S
    return (g.interval_kwh + g.grid_kw * left_h) / total_h, left_h


def interval_room(g: CapGuardInputs) -> tuple[float | None, float | None, bool]:
    """(cap that keeps the running interval at the threshold with the heater at that cap, projection, over).

    The room is None without interval data or while the heater is not running (a lower cap would change
    nothing now); `over` is the projection above the threshold (+ margin) with the heater running."""
    p = projected(g)
    if p is None:
        return None, None, False
    proj, left_h = p
    heater = g.heater_kw or 0.0
    if heater <= HEATER_RUNNING_KW:
        return None, proj, False
    total_h = g.interval_s / HOUR_S
    room = ((g.threshold_kw or 0.0) * total_h - (g.interval_kwh or 0.0)) / left_h - (
        (g.grid_kw or 0.0) - heater
    )
    return snap_down(room, g), proj, proj > (g.threshold_kw or math.inf) + REACTIVE_MARGIN_KW


def decide_cap(g: CapGuardInputs) -> CapDecision:
    def no(reason: Reason, value: float | None = None, emergency: bool = False, reactive: bool = False,
           proj: float | None = None) -> CapDecision:  # fmt: skip
        return CapDecision(False, None, value, reason, emergency, reactive, proj)

    if g.mode == Mode.OFF:
        return no(Reason.MODE_OFF)
    if g.current is None or not math.isfinite(g.current):
        return no(Reason.OUTPUT_UNAVAILABLE)
    sigma = min(max(g.t_in_sigma, 0.0), 0.3) if math.isfinite(g.t_in_sigma) else 0.3
    emergency = g.t_in is not None and math.isfinite(g.t_in) and g.t_in - sigma < g.floor
    limit, proj, over = (None, None, False) if emergency else interval_room(g)
    reactive = over and limit is not None and limit < g.current - EPS
    if emergency:
        target, reason = snap_down(g.nominal_kw, g), Reason.HEATER_CAP_EMERGENCY
    elif reactive:
        assert limit is not None
        target, reason = limit, Reason.HEATER_CAP_REACTIVE
    elif g.planned is not None and math.isfinite(g.planned):
        target = snap_down(g.planned, g)
        if limit is not None and target > g.current + EPS:  # restore only as far as the interval allows
            target = min(target, max(limit, g.current))
        reason = g.plan_reason or (
            Reason.HEATER_CAP_PEAK if target < g.nominal_kw - EPS else Reason.HEATER_CAP_RELEASE
        )
    else:
        return no(Reason.INPUTS_DEGRADED, proj=proj)
    step = g.step_kw if g.step_kw > 0 else 0.5
    if abs(target - g.current) < step / 2 - EPS:
        return no(Reason.DEADBAND, target, emergency, reactive, proj)
    if emergency and target <= g.current + EPS:
        return no(Reason.DEADBAND, target, emergency, reactive, proj)  # an emergency never lowers
    if not emergency and g.hold_until is not None and g.hold_until > g.now:
        return no(Reason.EXTERNAL_HOLD, target, emergency, reactive, proj)
    if g.ready_since is None or g.now < g.ready_since:
        return no(Reason.STARTUP_GRACE, target, emergency, reactive, proj)
    recent = g.last_write_ts is not None and g.now - g.last_write_ts < g.min_interval_s
    if recent and not (emergency or reactive):
        return no(Reason.MIN_INTERVAL, target, emergency, reactive, proj)
    if not emergency and g.writes_24h >= g.max_writes_day:
        return no(Reason.WRITE_BUDGET, target, emergency, reactive, proj)
    if g.mode == Mode.SHADOW:
        return CapDecision(False, target, target, Reason.SHADOW, emergency, reactive, proj)
    return CapDecision(True, target, target, reason, emergency, reactive, proj)

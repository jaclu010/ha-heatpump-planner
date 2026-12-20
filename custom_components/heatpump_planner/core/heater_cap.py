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

v0.4.4 (`policy`, only with the heater-cap policy configured): the cap is a guard against a new peak, not a
continuous setpoint. A week in shadow showed the v0.4.3 rule re-targeting the allowance every quarter (±0.5 kW,
20–40 writes a day) while the heater never came near it. Now:

* binding: a cap is needed only when, in the next BIND_HORIZON_S, the heater's draw (the plan's, or the live
  draw if higher) would take the property above the slot's threshold minus BIND_MARGIN_KW. Otherwise the value
  in force is kept, or released to nominal (an increase, see below);
* a needed cap gets headroom: the lowest room of the near horizon minus BIND_MARGIN_KW + CAP_HEADROOM_KW,
  snapped down, so the house load's quarter-to-quarter noise does not call for a new value;
* a decrease is written at once, but only when the value in force would let the property exceed the threshold
  (minus the margin); an increase only when it is ≥ RAISE_MIN_KW and has been wanted for RAISE_HOLD_S;
* budget: RESERVE_WRITES of the daily writes are kept for releases; leaving the day group (night uncapped) and
  the floor emergency are never refused for the budget. The last normal write never lowers the cap (with the
  budget spent while capped, the higher value stays: towards comfort).

v0.4.6 (`CapPolicy.fixed_kw`, the fixed daytime cap): in the day group the cap is that value, written once when
the group starts (and again only after something moved it: the minimum-temperature release, an "Effekttak" cut,
an outside change; not within FIXED_RELEASE_SOON_S of the day group's end); leaving the day group releases to
nominal as above. No binding check against the day peak, no
reactive cut (the live threshold there is only the "Effekttak" ceiling, when set), no raise above the value for
degree minutes or a pinned heater. After the minimum-temperature release the cap returns to the fixed value once
indoor (minus its σ) is EMERGENCY_RETURN_K above the minimum, so a house hovering at the minimum does not flip
it every interval. The day-start write and the return keep only the daily budget (not the reserve).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

from .types import HOUR_S, Mode, Reason

EPS = 1e-6
HEATER_RUNNING_KW = 0.05
REACTIVE_MARGIN_KW = 0.05  # the projection must exceed the threshold by this before the guard cuts
REACTIVE_MIN_LEFT_S = 60  # no reactive cut in the interval's last minute (it cannot move the mean)
# v0.4.4 policy guard
BIND_HORIZON_S = 3600  # the near horizon the binding check looks at
BIND_MARGIN_KW = 0.2  # binding: the property within this of the threshold
CAP_HEADROOM_KW = (
    0.0  # extra headroom below the room beyond the margin (S34: more starves the heater all day)
)
RAISE_MIN_KW = 1.0  # an increase is written only when at least this much higher ...
RAISE_HOLD_S = 1800  # ... and wanted for this long
RESERVE_WRITES = 2  # of the daily budget, kept for releases (leaving the day group, emergency)
EMERGENCY_RETURN_K = 0.2  # v0.4.6: back to the fixed cap only this far above the minimum temperature
FIXED_RELEASE_SOON_S = 3600  # v0.4.6: no step back down to the fixed cap this close to the day group's end


@dataclass(frozen=True, slots=True)
class CapPolicy:
    """v0.4.4: what the policy guard needs beyond v0.4.3's inputs (see the module docstring)."""

    near: tuple[
        tuple[int, int, float, float], ...
    ] = ()  # (start, end, room kW, heater need kW) from the plan
    uncapped_now: bool = False  # the current slot is in the night group with the night cap off
    raise_since: int | None = None  # since when an increase of ≥ RAISE_MIN_KW has been wanted
    # v0.4.6: the fixed daytime cap (kW, snapped) when the current slot is in the day group with it set, else None
    fixed_kw: float | None = None
    day_ends_at: int | None = (
        None  # v0.4.6: when the day group ends, if within the next hour or so (else None)
    )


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
    policy: CapPolicy | None = None  # v0.4.4: set with the heater-cap policy (F_min or night uncapped)


@dataclass(frozen=True, slots=True)
class CapDecision:
    write: bool
    value: float | None  # the value written (live) or that would be written (shadow)
    target_value: float | None
    reason: Reason
    emergency: bool
    reactive: bool
    projected_kw: float | None = None  # the reactive guard's projection of the interval mean
    # v0.4.4 policy guard: why it holds or writes, and the increase timer to carry to the next call
    detail: str | None = None
    raise_since: int | None = None


def live_threshold(group: str | None, fallback: float | None, *, allowance_min_kw: float | None = None,
                   night_uncapped: bool = False, day_peak_kw: float | None = None, house_kw: float | None = None,
                   ceiling_kw: float | None = None, day_fixed: bool = False) -> float | None:  # fmt: skip
    """v0.4.3: the property power threshold for the running interval under the heater-cap policy.

    `fallback` is v0.4.2's threshold (the "Effekttak", else the group's peak; None = none). Night with the night
    cap off: None. Day with F_min: max(day peak, F_min + house) (the floor alone without a peak), the
    "Effekttak" ceiling on top when set. Without a live house load the day rule falls back to v0.4.2.
    v0.4.6: day with the fixed daytime cap: the "Effekttak" ceiling when set, else None (no reactive cut)."""
    if group == "night" and night_uncapped:
        return None
    if group == "day" and day_fixed:
        return (
            float(ceiling_kw)
            if ceiling_kw is not None and math.isfinite(ceiling_kw) and ceiling_kw > 0
            else None
        )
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
    elif g.policy is not None:
        return _decide_policy(g, g.policy, limit, proj)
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
    if g.policy is not None and not emergency and not _budget_allows(g, target, release=False):
        return no(Reason.WRITE_BUDGET, target, emergency, reactive, proj)  # the reserve is kept for releases
    if g.mode == Mode.SHADOW:
        return CapDecision(False, target, target, Reason.SHADOW, emergency, reactive, proj)
    return CapDecision(True, target, target, reason, emergency, reactive, proj)


# --- v0.4.4: the policy guard -------------------------------------------------------------------------------


def _budget_allows(g: CapGuardInputs, target: float, *, release: bool) -> bool:
    """Releases (leaving the day group) always pass; other writes keep RESERVE_WRITES spare, and the last of
    them may only raise the cap (with the budget spent while capped the higher value stays)."""
    if release:
        return True
    normal = max(1, g.max_writes_day - RESERVE_WRITES)
    if g.writes_24h >= normal:
        return False
    lowers = g.current is not None and target < g.current - EPS
    return not (lowers and normal >= 2 and g.writes_24h >= normal - 1)


def _near(g: CapGuardInputs, p: CapPolicy) -> list[tuple[float, float]]:
    """(room, need) per plan slot in the next BIND_HORIZON_S with a threshold; the live heater draw is a floor
    under the need (the plan may not see a heater that already runs)."""
    live = max(0.0, g.heater_kw or 0.0) if g.heater_kw is not None and math.isfinite(g.heater_kw) else 0.0
    out = []
    for start, end, room, need in p.near:
        if end <= g.now or start >= g.now + BIND_HORIZON_S or room is None or not math.isfinite(room):
            continue
        out.append((float(room), max(float(need) if need is not None and math.isfinite(need) else 0.0, live)))
    return out


def violates(value: float, near: list[tuple[float, float]], margin: float = BIND_MARGIN_KW) -> bool:
    """With the cap at `value` the heater's draw would take some near slot above its threshold − `margin`."""
    return any(min(need, value) > room - margin + EPS for room, need in near)


def needed_cap(g: CapGuardInputs, near: list[tuple[float, float]]) -> float:
    """The cap to write when one is needed: the lowest near room minus margin and headroom, snapped down."""
    room = min(r for r, _ in near)
    return snap_down(room - BIND_MARGIN_KW - CAP_HEADROOM_KW, g)


def _decide_policy(g: CapGuardInputs, p: CapPolicy, limit: float | None, proj: float | None) -> CapDecision:
    """v0.4.4: hold unless binding; decrease at once when the value in force would exceed the threshold, increase
    only by ≥ RAISE_MIN_KW wanted for RAISE_HOLD_S; leaving the day group releases to nominal at once."""
    cur = float(g.current)  # type: ignore[arg-type]  # checked by decide_cap
    nominal = snap_down(g.nominal_kw, g)
    step = g.step_kw if g.step_kw > 0 else 0.5

    def out(write: bool, value: float | None, target: float | None, reason: Reason, detail: str,
            raise_since: int | None = None) -> CapDecision:  # fmt: skip
        return CapDecision(write, value, target, reason, False, False, proj, detail, raise_since)

    def go(target: float, reason: Reason, detail: str, *, release: bool, urgent: bool) -> CapDecision:
        """The common limits (hold, grace, interval, budget, shadow) for a write the policy wants."""
        if g.hold_until is not None and g.hold_until > g.now:
            return out(False, None, target, Reason.EXTERNAL_HOLD, detail, p.raise_since)
        if g.ready_since is None or g.now < g.ready_since:
            return out(False, None, target, Reason.STARTUP_GRACE, detail, p.raise_since)
        recent = g.last_write_ts is not None and g.now - g.last_write_ts < g.min_interval_s
        if recent and not urgent:
            return out(False, None, target, Reason.MIN_INTERVAL, detail, p.raise_since)
        if not release and g.writes_24h >= g.max_writes_day or not _budget_allows(g, target, release=release):
            return out(False, None, target, Reason.WRITE_BUDGET, detail, p.raise_since)
        if g.mode == Mode.SHADOW:
            return out(False, target, target, Reason.SHADOW, detail)
        return out(True, target, target, reason, detail)

    if p.uncapped_now:  # night group, no cap: back to nominal at once, whatever the budget
        if cur >= nominal - EPS:
            return out(False, None, nominal, Reason.DEADBAND, "uncapped")
        return go(nominal, Reason.HEATER_CAP_RELEASE, "leave_day", release=True, urgent=False)
    if p.fixed_kw is not None:
        return _decide_fixed(g, p, p.fixed_kw, limit, out, go)
    near = _near(g, p)
    # a cap is started when the property would come within the margin of the threshold; a cap in force is only
    # lowered when it would let the property exceed the threshold itself (safety)
    capped = cur < nominal - EPS
    if violates(cur, near, 0.0 if capped else BIND_MARGIN_KW):
        target = needed_cap(g, near)
        if target >= cur - step / 2 + EPS:  # nothing lower on the grid
            return out(False, None, target, Reason.DEADBAND, "binding_at_min")
        return go(target, Reason.HEATER_CAP_PEAK, "binding", release=False, urgent=True)
    # no decrease needed: the value in force stays unless a clearly higher one has been wanted for a while
    if any(not math.isfinite(room) and start <= g.now + RAISE_HOLD_S for start, _, room, _ in p.near):
        return out(False, None, cur, Reason.DEADBAND, "release_soon")  # leaving the day group releases anyway
    # a heater drawing the full cap in force hides its real need: treat it as binding (a raise only to a cap the
    # rooms allow), else capping and raising would alternate every 30 minutes
    pinned = (
        cur < nominal - EPS and g.heater_kw is not None and g.heater_kw >= cur - step / 2 + EPS and cur > 0
    )
    binding = pinned or violates(nominal, near)
    if binding and not near:  # pinned without a plan to size a cap from: keep what is there
        return out(False, None, cur, Reason.DEADBAND, "binding_hold")
    want = needed_cap(g, near) if binding else nominal
    if limit is not None:  # the running interval's room (heater running): raise only as far as it allows
        want = max(min(want, limit), cur)
    if want < cur + RAISE_MIN_KW - EPS:
        detail = "binding_hold" if binding else "not_binding"
        return out(False, None, cur, Reason.DEADBAND, detail)
    since = p.raise_since if p.raise_since is not None and p.raise_since <= g.now else g.now
    if g.now - since < RAISE_HOLD_S:
        return out(False, None, want, Reason.DEADBAND, "raise_pending", since)
    reason = Reason.HEATER_CAP_RELEASE if want >= nominal - EPS else Reason.HEATER_CAP_PEAK
    dec = go(want, reason, "raise", release=False, urgent=False)
    return dec if dec.write or dec.reason == Reason.SHADOW else replace(dec, raise_since=since)


def _decide_fixed(
    g: CapGuardInputs, p: CapPolicy, fixed_kw: float, limit: float | None, out, go
) -> CapDecision:
    """v0.4.6: the fixed daytime cap. Hold the fixed value; write it when the value in force differs (the day
    group starts, after the minimum-temperature release once indoor is back above the minimum + margin, after an
    outside change). With the "Effekttak" ceiling set, a near slot that would exceed it lowers the cap (as v0.4.4)
    and the fixed value comes back after RAISE_HOLD_S without that need. Degree minutes and the heater's draw never
    raise it."""
    cur = float(g.current)  # type: ignore[arg-type]  # checked by decide_cap
    step = g.step_kw if g.step_kw > 0 else 0.5
    target = min(snap_down(fixed_kw, g), snap_down(g.nominal_kw, g))
    near = _near(g, p)
    if near and violates(min(cur, target), near, 0.0 if cur < target - EPS else BIND_MARGIN_KW):
        target = min(target, needed_cap(g, near))  # the "Effekttak" ceiling on top
    if abs(target - cur) < step / 2 - EPS:
        return out(False, None, target, Reason.DEADBAND, "fixed")
    reason = Reason.HEATER_CAP_FIXED if target >= snap_down(fixed_kw, g) - EPS else Reason.HEATER_CAP_PEAK
    if target < cur:
        sigma = min(max(g.t_in_sigma, 0.0), 0.3) if math.isfinite(g.t_in_sigma) else 0.3
        cold = g.t_in is not None and math.isfinite(g.t_in) and g.t_in - sigma < g.floor + EMERGENCY_RETURN_K
        if cold and reason == Reason.HEATER_CAP_FIXED:  # just out of the minimum-temperature release: wait
            return out(False, None, target, Reason.DEADBAND, "emergency_hold")
        ends = p.day_ends_at
        if reason == Reason.HEATER_CAP_FIXED and ends is not None and ends - g.now <= FIXED_RELEASE_SOON_S:
            return out(False, None, target, Reason.DEADBAND, "release_soon")  # the night releases it anyway
        urgent = reason == Reason.HEATER_CAP_PEAK  # the ceiling: at once
        return _fixed_go(g, go, target, reason, "fixed_day" if not urgent else "binding", urgent)
    # an increase (after a ceiling cut or an outside change): only within the running interval's room, and only
    # after it has been wanted for RAISE_HOLD_S
    if limit is not None and limit < target - EPS:
        return out(False, None, target, Reason.DEADBAND, "binding_hold")
    since = p.raise_since if p.raise_since is not None and p.raise_since <= g.now else g.now
    if g.now - since < RAISE_HOLD_S:
        return out(False, None, target, Reason.DEADBAND, "raise_pending", since)
    dec = _fixed_go(g, go, target, reason, "fixed_day", False)
    return dec if dec.write or dec.reason == Reason.SHADOW else replace(dec, raise_since=since)


def _fixed_go(g: CapGuardInputs, go, target: float, reason: Reason, detail: str, urgent: bool) -> CapDecision:
    """A fixed-cap write: the daily budget applies, not the reserve kept for releases (one write a day)."""
    if g.writes_24h >= g.max_writes_day:
        return CapDecision(False, None, target, Reason.WRITE_BUDGET, False, False, None, detail)
    return go(target, reason, detail, release=True, urgent=urgent)

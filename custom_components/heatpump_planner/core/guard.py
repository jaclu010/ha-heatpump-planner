"""Write guard: the safety envelope between a requested offset and a service call.

Rules run in a fixed order; the first blocking rule sets the reason. Clamps (supply limit, DM guard) that make
the write pointless report their own reason instead of DEADBAND. In shadow and off mode the live decision
is still computed, so `value` shows what live mode would write (shadow) and `notes` carry the live reason.
"""

from __future__ import annotations

import math

from .defaults import LOCKOUT_S, RECOVER_AUTHORITY, SIGMA_MARGIN_MAX
from .types import ControlTier, GuardInputs, Mode, Reason, WriteDecision

# Reason of an unconstrained write: the tier's own reason.
_TIER_REASON = {
    ControlTier.MPC: Reason.HOLD_TARGET,
    ControlTier.RULE: Reason.HOLD_TARGET,
    ControlTier.HOLD: Reason.INPUTS_DEGRADED,
    ControlTier.IDLE: Reason.SUMMER_IDLE,
    ControlTier.OVERRIDE: Reason.USER_OVERRIDE,
    ControlTier.RELEASE: Reason.RELEASE_FALLBACK,
}


def decide_write(g: GuardInputs) -> WriteDecision:
    """Apply every guard rule to `g` and return the decision."""
    live = _decide_live(g)
    if g.mode == Mode.LIVE:
        return live
    shadow = g.mode == Mode.SHADOW
    return WriteDecision(
        write=False,
        value=live.value if shadow else None,
        target_value=live.target_value,
        reason=Reason.SHADOW if shadow else Reason.MODE_OFF,
        emergency=live.emergency,
        notes=(*live.notes, f"live:{live.reason}"),
    )


def _decide_live(g: GuardInputs) -> WriteDecision:
    s, lim, now, cur = g.settings, g.limits, g.now, g.current
    override = g.tier == ControlTier.OVERRIDE
    requested = g.override_value if override and g.override_value is not None else g.requested
    grid = _grid(g.entity_min, g.entity_max, g.entity_step)
    lo, hi = (g.entity_min, g.entity_max) if override else _bounds(g)
    notes: list[str] = []

    # 3. Bounds and authority window (bounds always win). Below the comfort band the window reaches up to
    # base + max(auth, 2) (recovery past the trust cap) unless the hot-water/DM rule forbids increases;
    # downward moves stay trust-limited.
    target = min(max(requested, lo), hi)
    if not override:
        up = s.authority
        if (
            g.lower_now is not None
            and g.t_in is not None
            and g.t_in < g.lower_now
            and not increase_blocked(g)
        ):
            up = max(s.authority, RECOVER_AUTHORITY)
        wlo, whi = g.base_now - s.authority, g.base_now + up
        if cur is not None:  # outside the window: any value that moves toward it
            wlo, whi = min(wlo, cur), max(whi, cur)
        windowed = min(max(min(max(target, wlo), whi), lo), hi)
        if windowed != target:
            notes.append("authority_clamp")
            target = windowed

    # 4. Emergency: at least current + 1, window lifted up to base + max(auth, RECOVER_AUTHORITY). When unsure, assume
    # colder: σ, capped like the planner's own margin, counts against the estimate.
    sigma = max(0.0, g.t_in_sigma) if g.t_in_sigma <= SIGMA_MARGIN_MAX else SIGMA_MARGIN_MAX
    emergency = not override and cur is not None and g.t_in is not None and g.t_in - sigma < g.floor_now
    if emergency:
        up_cap = min(hi, g.base_now + max(s.authority, RECOVER_AUTHORITY))
        target = max(target, min(cur + 1, max(up_cap, cur)))
    target_i = _snap(target, grid, lo, max(hi, min(cur, g.entity_max)) if emergency else hi)  # never lowers

    clamp_reason: Reason | None = None
    if not override:
        # An emergency or HOLD never lowers: the supply limit can only cancel their increase.
        keep = cur is not None and (emergency or g.tier == ControlTier.HOLD)
        floor = max(lo, math.floor(cur + 0.5)) if keep else lo
        limited = _supply_limit(target_i, grid, floor, g.ts_pred_for, s.max_supply_c)
        if limited != target_i:
            notes.append("supply_limit")
            clamp_reason, target_i = Reason.SUPPLY_LIMIT, limited

    def blocked(reason: Reason) -> WriteDecision:
        return WriteDecision(False, None, target_i, reason, emergency, tuple(notes))

    # 2. Output unavailable.
    if not g.output_available or cur is None or not grid:
        return blocked(Reason.OUTPUT_UNAVAILABLE)

    # 5. DM guard: no increase while the heater runs or DM is near its start, and none while hot water runs
    # or the current/forecast DM is within one hot-water cycle of the heater start (a higher offset drains DM
    # faster during hot water and the heater starts as the cycle ends); this includes coming back up to the
    # base after coasting (the floor emergency still raises). Never a forced decrease.
    # v0.4.2: when the active plan runs the heater on purpose in this slot (it is the cheapest heat now and
    # within the power cap), the DM part does not block: the increase is what the plan prices. Hot water
    # still blocks.
    if not (emergency or override) and target_i > cur:
        if g.hw_active is True:
            return blocked(Reason.HW_GUARD)
        if _dm_blocks(g):
            return blocked(Reason.DM_GUARD)

    # 6. Lockouts; an emergency writes once per lockout and is noted (issue severity).
    if not override:
        if g.lockout_until is not None and g.lockout_until > now:
            wrote_in_lockout = g.last_write_ts is not None and g.last_write_ts > g.lockout_until - LOCKOUT_S
            if not emergency or wrote_in_lockout:
                return blocked(Reason.CONFLICT_LOCKOUT)
            notes.append("emergency_in_lockout")
        if g.external_hold_until is not None and g.external_hold_until > now:
            if not emergency:
                return blocked(Reason.EXTERNAL_HOLD)
            notes.append("emergency_in_hold")

    # 7. Startup grace.
    if g.ready_since is None or now - g.ready_since < lim.startup_grace_s:
        return blocked(Reason.STARTUP_GRACE)

    # 8. Deadband.
    if abs(target_i - cur) < g.entity_step / 2:
        return blocked(clamp_reason or Reason.DEADBAND)

    # 9. Minimum interval (emergency and override use the emergency interval).
    interval = lim.emergency_interval_s if emergency or override else lim.min_interval_s
    if g.last_write_ts is not None and now - g.last_write_ts < interval:
        return blocked(Reason.MIN_INTERVAL)

    # 10. Step limit (not for overrides).
    value = target_i
    if not override:
        base = round(cur)
        value = _step_value(base, target_i, lim.up_per_write, lim.down_per_write, grid)
        if value != target_i:
            notes.append("rate_limited")
        if value is None or abs(value - cur) < g.entity_step / 2:
            return blocked(Reason.RATE_LIMITED)

    # 11. Daily budget.
    if not (emergency or override) and g.writes_last_24h >= lim.daily_budget:
        return blocked(Reason.WRITE_BUDGET)

    # 12. Write.
    reason = clamp_reason or (Reason.FLOOR_PROTECT if emergency else None)
    if reason is None:
        reason = Reason.RATE_LIMITED if value != target_i else _TIER_REASON[ControlTier(g.tier)]
    return WriteDecision(True, value, target_i, reason, emergency, tuple(notes))


def _near_heater(g: GuardInputs, margin: float, cycle: float) -> bool:
    """DM (now) within `margin`, or DM now or forecast within `cycle`, of the learned heater start."""
    if g.heater_start is None:
        return False
    if g.dm is not None and g.dm < g.heater_start + max(margin, cycle):
        return True
    return g.dm_forecast is not None and g.dm_forecast < g.heater_start + cycle


def _dm_blocks(g: GuardInputs) -> bool:
    """The DM part of rule 5: the heater runs or DM is near its start, unless the plan runs it on purpose."""
    if g.heater_planned:
        return False
    return g.heater_on is True or _near_heater(g, g.dm_guard_margin, g.hw_cycle_dm)


def increase_blocked(g: GuardInputs) -> bool:
    """The hot-water/DM rule forbids any increase now (rule 5 without the emergency exemption)."""
    return g.hw_active is True or _dm_blocks(g)


def _bounds(g: GuardInputs) -> tuple[float, float]:
    """Offset range ∩ entity range; the entity range alone if they do not overlap."""
    lo = max(g.settings.offset_min, g.entity_min)
    hi = min(g.settings.offset_max, g.entity_max)
    return (lo, hi) if lo <= hi else (g.entity_min, g.entity_max)


def _grid(entity_min: float, entity_max: float, step: float) -> list[int]:
    """Integer offsets inside the entity range that lie on its step grid."""
    step = step if step > 0 else 1.0
    out = []
    for v in range(math.ceil(entity_min), math.floor(entity_max) + 1):
        k = (v - entity_min) / step
        if abs(k - round(k)) < 1e-6:
            out.append(v)
    return out


def _snap(x: float, grid: list[int], lo: float, hi: float) -> int:
    """Nearest grid value within [lo, hi] (ties upward); the nearest grid value if none is inside."""
    cands = [v for v in grid if lo - 1e-9 <= v <= hi + 1e-9] or grid
    if not cands:
        return round(x)
    return min(cands, key=lambda v: (abs(v - x), -v))


def _supply_limit(target: int, grid: list[int], lo: float, ts_pred: dict[int, float], max_c: float) -> int:
    """Lower `target` to the highest offset whose predicted supply is within `max_c` (lowest always allowed)."""
    if ts_pred.get(target, -math.inf) <= max_c:
        return target
    below = [v for v in grid if lo - 1e-9 <= v <= target]
    ok = [v for v in below if ts_pred.get(v, -math.inf) <= max_c]
    if ok:
        return max(ok)
    return min(below) if below else target


def _step_value(cur: int, target: int, up: int, down: int, grid: list[int]) -> int | None:
    """Grid value closest to `target` within +up/−down of `cur`; None if no move is possible."""
    reach = [v for v in grid if -down <= v - cur <= up and (v - cur) * (target - cur) > 0]
    if not reach:
        return None
    return min(reach, key=lambda v: abs(target - v))

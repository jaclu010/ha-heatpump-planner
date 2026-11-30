"""v0.4 lower zone, HA side: room/floor/loop readings -> LowerZoneInputs, the slab tracker, the setpoint
guard and the dashboard report (with a Swedish or English explanation)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from .const import (
    CONF_LOWER_ADJUST,
    CONF_LOWER_BAND_ABOVE,
    CONF_LOWER_BAND_BELOW,
    CONF_LOWER_MAX_WRITES_DAY,
    CONF_LOWER_MIN_INTERVAL_MIN,
    CONF_LOWER_OPEN_SHARE_PCT,
    CONF_LOWER_SP_MAX,
    CONF_LOWER_SP_MIN,
    CONF_LOWER_SP_STEP,
    OPTION_DEFAULTS,
)
from .core import defaults as d
from .core import zones
from .core.lower_guard import LowerDecision, LowerGuardInputs, decide_lower
from .core.types import (
    HOUR_S,
    SLOT_S,
    ControlTier,
    Health,
    LowerPlan,
    LowerZoneInputs,
    LowerZoneParams,
    Mode,
    PlanResult,
    Reading,
    Reason,
)
from .inputs import InputSnapshot, indoor_adjust_for

SIGMA_MIN = 0.1  # K: a single quantised room sensor


@dataclass
class SlabTracker:
    """Slab temperature observer driven by the measured lower room (persisted)."""

    t_slab: float | None = None
    ts: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def update(self, now: int, t_low: float | None, floor: float | None, ts_supply: float | None,
               g: float, hw: float, p: LowerZoneParams, t_out: float | None, t_up: float | None) -> None:  # fmt: skip
        if floor is not None and math.isfinite(floor):
            self.t_slab, self.ts = floor, now
            return
        if t_low is None or t_out is None or t_up is None or not math.isfinite(t_low):
            return
        if self.ts is None or now - self.ts > 6 * HOUR_S:
            self.t_slab = None
        h = 0.0 if self.ts is None else max(0.0, (now - self.ts) / HOUR_S)
        self.t_slab = zones.track_slab(self.t_slab, t_low, ts_supply if ts_supply is not None else math.nan, g,
                                       hw, p, h, t_out, t_up)  # fmt: skip
        self.ts = now

    def as_dict(self) -> dict[str, Any]:
        return {"t_slab": self.t_slab, "ts": self.ts}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> SlabTracker:
        data = data or {}
        t, ts = data.get("t_slab"), data.get("ts")
        return cls(float(t) if t is not None else None, int(ts) if ts is not None else None)


def opt(options: dict[str, Any], key: str) -> Any:
    v = options.get(key)
    return OPTION_DEFAULTS.get(key) if v is None else v


def lower_room(options: dict[str, Any], readings: tuple[Reading, ...]) -> tuple[float | None, float]:
    """(T_low, σ) from the fresh lower-zone sensors with their offsets and weights."""
    vals = []
    for r in readings:
        if r.health == Health.OK and r.value is not None and r.entity_id:
            off, w, _ = indoor_adjust_for(options, r.entity_id, CONF_LOWER_ADJUST)
            vals.append((float(r.value), off, w))
    t = zones.zone_mean(vals)
    if t is None:
        return None, math.inf
    spread = max(v + o for v, o, _ in vals) - min(v + o for v, o, _ in vals) if len(vals) > 1 else 0.0
    return t, max(SIGMA_MIN, spread / 2)


def floor_mean(readings: tuple[Reading, ...]) -> float | None:
    vals = [r.value for r in readings if r.health == Health.OK and r.value is not None]
    return sum(vals) / len(vals) if vals else None


def open_share(options: dict[str, Any]) -> float:
    return min(max(float(opt(options, CONF_LOWER_OPEN_SHARE_PCT) or 0.0) / 100.0, 0.0), 1.0)


def loop_g(options: dict[str, Any], snap: InputSnapshot) -> float | None:
    return zones.loop_opening([v for v in snap.loops if v is not None], open_share(options))


def build_inputs(options: dict[str, Any], snap: InputSnapshot, target: float, model_lower: LowerZoneParams | None,
                 tracker: SlabTracker, setpoint_now: float | None, last_write_ts: int | None,
                 writes: tuple[int, ...], prev: tuple[tuple[int, float], ...], mode: Mode = Mode.SHADOW
                 ) -> LowerZoneInputs:  # fmt: skip
    """`mode` is the effective floor-heating mode: live optimises the setpoint into the offset plan; shadow
    plans the offsets with the setpoint in force and previews the setpoint plan; off only holds."""
    t_low, sigma = lower_room(options, snap.lower)
    floor = floor_mean(snap.floor)
    trust = model_lower.trust if model_lower is not None else 0
    deltas = d.LOWER_DELTAS_BY_TRUST.get(int(trust), (0.0,))
    return LowerZoneInputs(
        t_low=math.nan if t_low is None else t_low, t_low_sigma=sigma,
        t_slab=floor if floor is not None else tracker.t_slab, g_now=loop_g(options, snap),
        setpoint_now=setpoint_now, target=target, band_below=float(opt(options, CONF_LOWER_BAND_BELOW)),
        band_above=float(opt(options, CONF_LOWER_BAND_ABOVE)), floor=target - d.LOWER_FLOOR_BELOW,
        sp_min=float(opt(options, CONF_LOWER_SP_MIN)), sp_max=float(opt(options, CONF_LOWER_SP_MAX)),
        sp_step=float(opt(options, CONF_LOWER_SP_STEP)), deltas=tuple(deltas), block_h=d.LOWER_BLOCK_H,
        min_interval_s=int(float(opt(options, CONF_LOWER_MIN_INTERVAL_MIN)) * 60),
        max_writes_day=int(opt(options, CONF_LOWER_MAX_WRITES_DAY)), switch_cost=d.LOWER_SWITCH_KWH,
        joint=bool(model_lower is not None and model_lower.identified and t_low is not None),
        last_write_ts=last_write_ts, writes_24h=writes, prev_setpoints=prev,
        optimize=mode == Mode.LIVE, preview=mode == Mode.SHADOW,
    )  # fmt: skip


def prev_setpoints(plan: PlanResult | None) -> tuple[tuple[int, float], ...]:
    if plan is None or plan.lower is None or not plan.lower.joint:
        return ()
    return tuple(
        (s, sp) for start, end, sp in plan.lower.blocks for s in range(start - start % SLOT_S, end, SLOT_S)
    )


def effective_mode(lower_mode: Mode, mode: Mode) -> Mode:
    """Live only while both the floor-heating select and the planner are live; off when either is off."""
    if lower_mode == Mode.OFF or mode == Mode.OFF:
        return Mode.OFF
    return Mode.LIVE if lower_mode == Mode.LIVE and mode == Mode.LIVE else Mode.SHADOW


def decide(now: int, mode: Mode, tier: ControlTier, plan: LowerPlan | None, lz: LowerZoneInputs | None,
           currents: tuple[float | None, ...], writes_24h: int, last_write_ts: int | None,
           hold_until: int | None, ready_since: int | None) -> LowerDecision:  # fmt: skip
    requested = plan.setpoint if plan is not None and tier in (ControlTier.MPC, ControlTier.RULE) else None
    if lz is None:
        return LowerDecision(False, None, None, Reason.INPUTS_DEGRADED, False)
    g = LowerGuardInputs(
        now=now, mode=mode, requested=requested, currents=currents, sp_min=lz.sp_min, sp_max=lz.sp_max,
        sp_step=lz.sp_step, floor=lz.floor, min_interval_s=lz.min_interval_s, max_writes_day=lz.max_writes_day,
        writes_24h=writes_24h, last_write_ts=last_write_ts, hold_until=hold_until, ready_since=ready_since,
        t_low=lz.t_low if math.isfinite(lz.t_low) else None,
        plan_reason=plan.reason if plan is not None else Reason.HOLD_LOW_TARGET,
    )  # fmt: skip
    return decide_lower(g)


_TEXT = {
    "en": {
        Reason.CHARGE_SLAB_CHEAP: "Setpoint {setpoint:.1f} °C (target {target:.1f}): charging the slab while "
        "electricity is cheap (price rank {rank_pct:.0f} %).",
        Reason.COAST_SLAB_EXPENSIVE: "Setpoint {setpoint:.1f} °C (target {target:.1f}): the slab coasts through "
        "expensive hours (price rank {rank_pct:.0f} %).",
        Reason.LOW_SHIFT: "Setpoint {setpoint:.1f} °C (target {target:.1f}): shifting the floor heating in time "
        "(cheaper later or a lower supply temperature).",
        Reason.HOLD_LOW_TARGET: "Setpoint {setpoint:.1f} °C: holding the downstairs target.",
        Reason.LOW_FLOOR_PROTECT: "Setpoint {setpoint:.1f} °C: downstairs is near its minimum {floor:.1f} °C.",
        Reason.LOW_ADJACENT: "Setpoint {setpoint:.1f} °C: downstairs is not learned yet, so it is planned as a "
        "neighbouring zone and the target is held.",
    },
    "sv": {
        Reason.CHARGE_SLAB_CHEAP: "Börvärde {setpoint:.1f} °C (mål {target:.1f}): laddar plattan medan elen är "
        "billig (prisrang {rank_pct:.0f} %).",
        Reason.COAST_SLAB_EXPENSIVE: "Börvärde {setpoint:.1f} °C (mål {target:.1f}): plattan vilar genom dyra "
        "timmar (prisrang {rank_pct:.0f} %).",
        Reason.LOW_SHIFT: "Börvärde {setpoint:.1f} °C (mål {target:.1f}): flyttar golvvärmen i tiden "
        "(billigare senare eller lägre framledning).",
        Reason.HOLD_LOW_TARGET: "Börvärde {setpoint:.1f} °C: håller målet på nedervåningen.",
        Reason.LOW_FLOOR_PROTECT: "Börvärde {setpoint:.1f} °C: nedervåningen närmar sig lägsta {floor:.1f} °C.",
        Reason.LOW_ADJACENT: "Börvärde {setpoint:.1f} °C: nedervåningen är ännu inte inlärd, så den planeras som "
        "en grannzon och målet hålls.",
    },
}


def explanation(language: str | None, plan: LowerPlan | None) -> str:
    if plan is None:
        return ""
    text = _TEXT["sv" if (language or "").lower().startswith("sv") else "en"]
    values = {"rank_pct": 50.0, **(plan.values or {})}
    try:
        return text.get(plan.reason, "{setpoint:.1f}").format(**values)
    except (KeyError, ValueError):
        return str(plan.reason)

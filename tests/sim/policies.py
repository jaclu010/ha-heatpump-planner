"""Policies compared in the simulation: constant, nibepi_levels, planner, planner_oracle."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

from custom_components.heatpump_planner.core import defaults as d
from custom_components.heatpump_planner.core import zones
from custom_components.heatpump_planner.core.curve import bias_now, supply
from custom_components.heatpump_planner.core.guard import decide_write
from custom_components.heatpump_planner.core.lower_guard import LowerGuardInputs, decide_lower
from custom_components.heatpump_planner.core.planner import plan
from custom_components.heatpump_planner.core.types import (
    ControlTier,
    GuardInputs,
    LowerZoneInputs,
    Mode,
    ModelFit,
    PlanInputs,
    PlannerSettings,
    PlanResult,
    TariffContext,
    WriteLimits,
)

from .world import SLOT_S, TZ, World, matched_fit, with_heater_start

_PLAN_FIELDS = {f.name for f in fields(PlanInputs)}
_GUARD_FIELDS = {f.name for f in fields(GuardInputs)}  # the harness also drives v0.4.1 code (comparison runs)

P_GAIN = 1.0  # baseline P-term: steps per K below target
OFFSETS = range(-10, 11)  # the pump's entity range (the planner's own range is narrower)
LIMITS = WriteLimits(
    min_interval_s=d.MIN_WRITE_INTERVAL_S, emergency_interval_s=d.EMERGENCY_INTERVAL_S,
    up_per_write=d.UP_PER_WRITE, down_per_write=d.DOWN_PER_WRITE, daily_budget=d.DAILY_WRITE_BUDGET,
    startup_grace_s=d.STARTUP_GRACE_S, external_hold_s=d.EXTERNAL_HOLD_S, user_hold_s=d.USER_HOLD_S,
)  # fmt: skip

try:  # the production estimator and nowcast when present
    from custom_components.heatpump_planner.core.estimator import IndoorEstimator, StepDrivers
except ImportError:  # pragma: no cover - optional
    IndoorEstimator = StepDrivers = None
try:  # v0.4.2 (absent when the harness drives v0.4.1 code)
    from custom_components.heatpump_planner.core.heater_cap import CapGuardInputs, decide_cap
    from custom_components.heatpump_planner.core.types import HeaterInputs
except ImportError:  # pragma: no cover - comparison runs only
    CapGuardInputs = decide_cap = HeaterInputs = None
try:  # v0.4.3 heater-cap policy (absent when the harness drives older code)
    from custom_components.heatpump_planner.core.heater_cap import live_threshold
except ImportError:  # pragma: no cover - comparison runs only
    live_threshold = None
try:  # v0.4.4 policy guard (absent when the harness drives older code)
    from custom_components.heatpump_planner.core.heater_cap import CapPolicy
except ImportError:  # pragma: no cover - comparison runs only
    CapPolicy = None
try:
    from custom_components.heatpump_planner.core.nowcast import NowcastState, correct, lead_margins
except ImportError:  # pragma: no cover - optional
    NowcastState = correct = lead_margins = None


@dataclass
class Snapshot:
    now: int
    t_rep: float  # last reported (quantised) indoor value
    t_true: float  # air temperature (oracle only)
    bt1: float  # measured outdoor incl. sun bias
    t_out: float  # true outdoor (oracle only)
    ghi: float
    ts_calc: float
    offset: int
    dm: float
    heater_kw: float
    hw: bool
    tf_pump: float  # the pump's own outdoor filter (oracle only)
    t_low_rep: float | None = None  # v0.4: last reported downstairs value (two-zone truth)
    max_freq_share: float = 1.0  # v0.4.2: the pump's current max frequency / its daytime max
    grid_kwh_interval: float = 0.0  # v0.4.2: grid energy so far in the current (hourly) tariff interval
    interval_start: int | None = None
    grid_kw: float = 0.0  # the property's power now
    # v0.4.5: running frequency / current max frequency (compressor heat / its capacity)
    freq_share: float | None = None


@dataclass
class TickRecord:
    ts: int
    requested: int
    base: int
    quiet: bool
    reason: str
    solve_ms: float
    tier: str


def _p_term(target: float, t: float) -> int:
    return int(np.clip(round(P_GAIN * (target - t)), -2, 2))


class Constant:
    """Well-tuned curve: the true neutral offset for the current weather plus a P-term on the reported indoor."""

    name = "constant"

    def __init__(self, world: World, neutral: Callable[[float, float, float, int], float]) -> None:
        self.world, self.neutral = world, neutral
        self.records: list[TickRecord] = []

    def base(self, s: Snapshot) -> float:
        _, wind, _ = self.world.wx.at(s.now)
        hour = datetime.fromtimestamp(s.now, ZoneInfo(TZ)).hour
        return self.neutral(s.t_out, self.world.sc.target, wind, hour)

    def decide(self, s: Snapshot) -> int:
        return int(np.clip(round(self.base(s) + _p_term(self.world.sc.target, s.t_rep)), -3, 3))


class NibepiLevels(Constant):
    """nibepi-style price levels by daily tertiles (+2 / 0 / −3, −4 in the top sixth) plus the P-term."""

    name = "nibepi_levels"

    def decide(self, s: Snapshot) -> int:
        day0 = s.now - (s.now - self.world.start) % 86400
        day = [self.world.price_at(day0 + i * SLOT_S) for i in range(96)]
        rank = float(np.mean(np.array(day) < self.world.price_at(s.now)))
        level = 2 if rank < 1 / 3 else 0 if rank < 2 / 3 else -3 if rank < 5 / 6 else -4
        return int(np.clip(round(self.base(s) + level + _p_term(self.world.sc.target, s.t_rep)), -4, 3))


class Planner:
    """Production plan() on what the integration would see: estimator, forecasts, known prices."""

    def __init__(self, world: World, oracle: bool, t_start: float, drivers: Callable[[int], object],
                 fit: ModelFit | None = None, lower: str | None = None) -> None:  # fmt: skip
        """`lower` (two-zone truth): "adjacent" = v0.3 (downstairs only as the neighbour temperature, slab
        unknown); "off" / "shadow" / "live" = v0.4 with the lower zone identified and its setpoint output in
        that mode."""
        self.world, self.oracle = world, oracle
        self.name = "planner_oracle" if oracle else "planner"
        sc = world.sc
        self.lower = lower if sc.truth.lower is not None else None
        joint = self.lower in ("off", "shadow", "live")
        self.fit: ModelFit = with_heater_start(
            fit if fit is not None and not oracle else matched_fit(sc.truth, world.start, lower=joint),
            sc.model_heater_start,
        )
        self.low_sp: float | None = sc.lower_target if self.lower is not None else None
        self.heater_cap_kw: float | None = None  # v0.4.2 heater max power in force (None: not controlled)
        self.cap_writes: list[int] = []
        self.cap_raise_since: int | None = None  # v0.4.4 policy guard's increase timer
        self.cap_emergencies = 0  # v0.4.6: minimum-temperature releases written
        self.sp_writes: list[tuple[int, float]] = []
        self.slab: float | None = None
        self.slab_ts: int | None = None
        self.authority = 3 if oracle else sc.authority
        self.settings = PlannerSettings(
            offset_min=-3, offset_max=3, offset_step=1.0, fallback_offset=0, authority=self.authority,
            max_authority=3, up_per_block=1, down_per_block=2, switch_cost=0.03, switch_cost_per_step=0.015,
            flex_scale=sc.flex, horizon_h=36, fine_zone_h=6.0, fine_block_min=30, max_supply_c=55.0,
            quiet_no_boost=True, robust_check=True, dm_margin=100.0,
        )  # fmt: skip
        self.records: list[TickRecord] = []
        self.writes: list[tuple[int, int]] = []  # (ts, value) of every write
        self.tf: float | None = None
        self.last: PlanResult | None = None
        self.drivers = drivers
        self.est = IndoorEstimator(None, ["indoor"]) if IndoorEstimator is not None and not oracle else None
        self.nowcast = NowcastState(None, None) if NowcastState is not None else None
        self.t_last = t_start

    def report(self, ts: int, value: float) -> None:
        self.t_last = value
        if self.est is not None:
            self.est.report("indoor", ts, value)

    def _indoor(self, s: Snapshot) -> tuple[float, float]:
        if self.oracle:
            return s.t_true, 0.05
        if self.est is not None:
            self.est.predict(s.now, self.drivers, self.fit)
            t, sigma = self.est.zone()
            if t is not None and math.isfinite(sigma):
                return t, sigma
        return self.t_last, 0.15

    def _inputs(self, s: Snapshot) -> PlanInputs:
        w = self.world
        slot0 = s.now - s.now % SLOT_S
        t_meas = s.t_out if self.oracle else s.bt1
        self.tf = t_meas if self.tf is None else self.tf + (t_meas - self.tf) * (1 - math.exp(-0.25 / 3.0))
        weather = w.weather_series(s.now, self.oracle)
        if correct is not None and not self.oracle:
            weather, self.nowcast, _ = correct(weather, s.now, s.bt1, s.ghi, self.nowcast)
        n = 36 * 4 + 8
        lead = (
            lead_margins(n, lambda _h: None, 0.0)
            if lead_margins is not None and not self.oracle
            else (0.0,) * n
        )
        hours = [datetime.fromtimestamp(slot0 + i * SLOT_S, ZoneInfo(TZ)).hour for i in range(n)]
        t_in, sigma = self._indoor(s)
        prev, prev_bases = (), ()
        if self.last is not None:
            prev = tuple((b.start + k * SLOT_S, b.offset) for b in self.last.blocks
                         for k in range((b.end - b.start) // SLOT_S))  # fmt: skip
            prev_bases = tuple((b.start + k * SLOT_S, b.base_offset) for b in self.last.blocks
                               for k in range((b.end - b.start) // SLOT_S))  # fmt: skip
        lower, t_adj = self._lower_inputs(s, t_in)
        extra = {
            "max_freq_now": s.max_freq_share,
            "heater": self._heater_inputs(s),
            "freq_share_now": s.freq_share,
        }
        kw = dict(  # noqa: C408 - keyword form, filtered for the v0.4.1 comparison runs
            now=s.now, tz=TZ, deadline_s=8.0, t_in=t_in, t_in_sigma=sigma, t_out_meas=t_meas, ts_now=s.ts_calc,
            ts_now_kind="calculated", offset_now=float(s.offset), t_out_f_now=s.tf_pump if self.oracle else self.tf,
            dm_now=s.dm, heater_kw_now=s.heater_kw, hw_now=s.hw, t_adj_now=t_adj, lower=lower,
            prices=w.price_series(s.now, self.oracle), weather=weather, comfort=w.comfort(slot0), model=self._model(),
            settings=self.settings, hw_share=tuple(self.fit.hw_profile[h] for h in hours), hw_blocks=(),
            tariff=self._tariff(slot0, n), lead_margin=lead, p_ref=w.p_ref(s.now), prev_plan_offsets=prev,
            prev_plan_bases=prev_bases,
        )  # fmt: skip
        extra["recent_writes"] = tuple((t, float(v)) for t, v in self.writes if t > s.now - 6 * 3600)
        kw.update({k: v for k, v in extra.items() if k in _PLAN_FIELDS and v is not None})
        return PlanInputs(**kw)

    def _group(self, ts: int) -> str:
        """Tariff group of `ts`: "day" / "night" with a day/night tariff (v0.4.3 scenarios), else "all"."""
        hours = self.world.sc.tariff_day_hours
        if hours is None:
            return "all"
        h = datetime.fromtimestamp(ts, ZoneInfo(TZ)).hour
        return "day" if hours[0] <= h < hours[1] else "night"

    def _peak(self, group: str) -> float | None:
        sc = self.world.sc
        if group == "night" and sc.peak_night_kw is not None:
            return sc.peak_night_kw
        return sc.peak_free_kw

    def _fixed_fields(self, now: int) -> dict:
        """v0.4.6: the fixed daytime cap for the guard, as the coordinator builds it."""
        if self._group(now) != "day":
            return {"fixed_kw": None}
        soon = [now - now % SLOT_S + k * SLOT_S for k in range(1, 5)]
        return {"fixed_kw": self.world.sc.heater_day_fixed_kw,
                "day_ends_at": next((t for t in soon if self._group(t) != "day"), None)}  # fmt: skip

    def _rate(self, group: str) -> float:
        sc = self.world.sc
        return sc.peak_rate_night if group == "night" and sc.peak_rate_night is not None else sc.peak_rate

    def _tariff(self, slot0: int, n: int) -> TariffContext | None:
        """Power tariff on one hourly group with this month's peak so far as its free level (v0.4.3: or a day and a
        night group with their own peaks)."""
        sc, w = self.world.sc, self.world
        if sc.peak_free_kw is None:
            return None
        starts = [slot0 + i * SLOT_S for i in range(n)]
        groups = tuple(self._group(t) for t in starts)
        names = sorted(set(groups))
        return TariffContext(
            group_of_slot=groups, base_kw=tuple(w.base_at(t) for t in starts),
            free_cap={g: self._peak(g) for g in names}, rate={g: self._rate(g) for g in names},
            top_n={g: sc.peak_top_n for g in names}, weight={g: 1.0 for g in names}, interval_s=3600,
        )  # fmt: skip

    def _policy_fields(self, now: int) -> dict:
        """v0.4.3: the heater-cap policy fields as the coordinator builds them (house: the last hour's mean for the
        running and the next hour, the base-load profile after that)."""
        sc, w = self.world.sc, self.world
        if (
            sc.heater_allowance_min_kw is None
            and not sc.heater_night_uncapped
            and sc.heater_day_fixed_kw is None
        ):
            return {}
        slot0, n = now - now % SLOT_S, 36 * 4 + 8
        starts = [slot0 + i * SLOT_S for i in range(n)]
        last = float(np.mean([w.base_at(now - k * 60) for k in range(1, 61)]))
        live_until = now - now % 3600 + 2 * 3600
        groups = tuple(self._group(t) for t in starts)
        return {
            "allowance_min_kw": sc.heater_allowance_min_kw, "night_uncapped": sc.heater_night_uncapped,
            "ceiling_kw": sc.heater_cap_threshold_kw, "groups": groups,
            **({"day_fixed_kw": sc.heater_day_fixed_kw} if sc.heater_day_fixed_kw is not None else {}),
            "group_peaks": tuple(self._peak(g) or math.nan for g in groups),
            "house_kw": tuple(last if t < live_until else w.base_at(t) for t in starts),
        }  # fmt: skip

    def _heater_inputs(self, s: Snapshot) -> object | None:
        """v0.4.2 heater max-power output (None: not configured, or v0.4.1 code)."""
        sc = self.world.sc
        if not sc.heater_cap or HeaterInputs is None:
            return None
        if self.heater_cap_kw is None:
            self.heater_cap_kw = sc.heater_nominal_kw
        thr = sc.heater_cap_threshold_kw if sc.heater_cap_threshold_kw is not None else sc.peak_free_kw
        extra: dict = {}
        if (
            sc.tariff_day_hours is not None and sc.heater_cap_threshold_kw is None
        ):  # per slot: the group's peak
            slot0 = s.now - s.now % SLOT_S
            per = tuple(self._peak(self._group(slot0 + i * SLOT_S)) or math.inf for i in range(36 * 4 + 8))
            extra["thresholds"] = per
            thr = min(per)
        extra.update(self._policy_fields(s.now))
        return HeaterInputs(nominal_kw=sc.heater_nominal_kw, step_kw=0.5, min_kw=0.0, current_kw=self.heater_cap_kw,
                            threshold_kw=thr if thr is not None else 1e9, plan_caps=True, **extra)  # fmt: skip

    def _heater_write(self, s: Snapshot, inp: PlanInputs | None) -> None:
        """The heater-cap guard on the plan's cap (live; budget 12/day, 15 min apart, reactive in-interval)."""
        r, sc = self.last, self.world.sc
        if not sc.heater_cap or decide_cap is None or self.heater_cap_kw is None or r is None:
            return
        hp = getattr(r, "heater", None)
        planned = None
        if hp is not None and hp.caps:
            planned = next((c for a, b, c in hp.caps if a <= s.now < b), hp.cap_now)
        c = self.world.comfort(s.now - s.now % SLOT_S)
        thr = (
            sc.heater_cap_threshold_kw
            if sc.heater_cap_threshold_kw is not None
            else self._peak(self._group(s.now))
        )
        fixed = sc.heater_day_fixed_kw  # v0.4.6 (as the coordinator: the fixed cap replaces F_min)
        f_min = sc.heater_allowance_min_kw if fixed is None else None
        rule = sc.heater_allowance_min_kw is not None or sc.heater_night_uncapped or fixed is not None
        if live_threshold is not None and rule:
            thr = live_threshold(self._group(s.now), thr, allowance_min_kw=f_min,
                                 night_uncapped=sc.heater_night_uncapped, day_peak_kw=self._peak("day"),
                                 house_kw=self.world.base_at(s.now), ceiling_kw=sc.heater_cap_threshold_kw,
                                 **({"day_fixed": True} if fixed is not None else {}))  # fmt: skip
        policy = None
        if CapPolicy is not None and rule:
            policy = CapPolicy(  # v0.4.4: as the coordinator builds it
                near=tuple(getattr(hp, "bind", ()) or ()) if hp is not None else (),
                uncapped_now=self._group(s.now) == "night" and sc.heater_night_uncapped,
                raise_since=self.cap_raise_since,
                **(self._fixed_fields(s.now) if fixed is not None else {}),
            )
        extra = {"policy": policy} if policy is not None else {}
        g = CapGuardInputs(
            now=s.now, mode=Mode.LIVE, planned=planned, current=self.heater_cap_kw, nominal_kw=sc.heater_nominal_kw,
            step_kw=0.5, min_kw=0.0, min_interval_s=900, max_writes_day=12,
            writes_24h=sum(1 for t in self.cap_writes if t > s.now - 86400),
            last_write_ts=self.cap_writes[-1] if self.cap_writes else None, hold_until=None,
            ready_since=self.world.start, t_in=inp.t_in if inp is not None else self.t_last,
            t_in_sigma=inp.t_in_sigma if inp is not None else 0.1, floor=c.floor[0], threshold_kw=thr,
            interval_s=3600, interval_kwh=s.grid_kwh_interval, grid_kw=s.grid_kw, heater_kw=s.heater_kw, **extra,
        )  # fmt: skip
        dec = decide_cap(g)
        self.cap_raise_since = getattr(dec, "raise_since", None)
        if dec.write and dec.value is not None:
            self.heater_cap_kw = dec.value
            self.cap_writes.append(s.now)
            self.cap_emergencies += int(bool(getattr(dec, "emergency", False)))

    def _lower_inputs(self, s: Snapshot, t_up: float) -> tuple[LowerZoneInputs | None, float | None]:
        """As the coordinator builds them: the reported downstairs value, the slab tracker, the setpoint."""
        if self.lower is None or s.t_low_rep is None:
            return None, None
        sc, p = self.world.sc, self.fit.lower or zones.prior(1 / 8)
        g = float(zones.thermostat(self.low_sp, s.t_low_rep, p))
        h = 0.0 if self.slab_ts is None else (s.now - self.slab_ts) / 3600
        self.slab = zones.track_slab(
            self.slab, s.t_low_rep, s.ts_calc, g, 1.0 if s.hw else 0.0, p, h, s.bt1, t_up
        )
        self.slab_ts = s.now
        last = self.sp_writes[-1][0] if self.sp_writes else None
        prev = ()
        if self.last is not None and self.last.lower is not None and self.last.lower.joint:
            prev = tuple(
                (t, sp) for a, b, sp in self.last.lower.blocks for t in range(a - a % SLOT_S, b, SLOT_S)
            )
        t = sc.lower_target
        lz = LowerZoneInputs(
            t_low=s.t_low_rep, t_low_sigma=0.1, t_slab=self.slab, g_now=None, setpoint_now=self.low_sp, target=t,
            band_below=0.8, band_above=0.8, floor=t - d.LOWER_FLOOR_BELOW, sp_min=18.0, sp_max=23.0, sp_step=0.5,
            deltas=d.LOWER_DELTAS, block_h=d.LOWER_BLOCK_H, min_interval_s=3600, max_writes_day=12,
            switch_cost=d.LOWER_SWITCH_KWH, joint=self.lower != "adjacent", last_write_ts=last,
            writes_24h=tuple(w for w, _ in self.sp_writes if w > s.now - 86400), prev_setpoints=prev,
            optimize=self.lower == "live", preview=self.lower == "shadow",
        )  # fmt: skip
        return lz, s.t_low_rep

    def _lower_write(self, s: Snapshot, inp: PlanInputs | None) -> None:
        """The floor-heating guard on the plan's setpoint; only live writes."""
        r = self.last
        if self.lower != "live" or r is None or r.lower is None:
            return
        lz = inp.lower if inp is not None else None
        g = LowerGuardInputs(
            now=s.now, mode=Mode.LIVE, requested=r.lower.setpoint, currents=(self.low_sp,), sp_min=18.0,
            sp_max=23.0, sp_step=0.5, floor=self.world.sc.lower_target - d.LOWER_FLOOR_BELOW,
            min_interval_s=3600, max_writes_day=12,
            writes_24h=sum(1 for w, _ in self.sp_writes if w > s.now - 86400),
            last_write_ts=self.sp_writes[-1][0] if self.sp_writes else None, hold_until=None,
            ready_since=self.world.start, t_low=lz.t_low if lz is not None else s.t_low_rep,
        )  # fmt: skip
        dec = decide_lower(g)
        if dec.write and dec.value is not None:
            self.low_sp = dec.value
            self.sp_writes.append((s.now, dec.value))

    def _model(self) -> ModelFit:
        """As the coordinator plans: the estimator's online d (clipped to the fit's d ± EST_D_CLIP)."""
        if self.est is None or not math.isfinite(self.est.state.d):
            return self.fit
        h = self.fit.house
        dd = min(h.d + d.EST_D_CLIP, max(h.d - d.EST_D_CLIP, self.est.state.d))
        return replace(self.fit, house=replace(h, d=dd))

    def decide(self, s: Snapshot) -> int:
        w = self.world
        if self.last is None or s.now - self.last.created >= w.sc.replan_min * 60:
            inp = self._inputs(s)
            self.last = plan(inp, ControlTier.MPC)
            solve_ms = self.last.solve_ms
        else:
            inp, solve_ms = None, math.nan
        r = self.last
        self._lower_write(s, inp)
        self._heater_write(s, inp)
        block = next((b for b in r.blocks if b.start <= s.now < b.end), r.blocks[0])
        c = w.comfort(s.now - s.now % SLOT_S)
        t_in = inp.t_in if inp is not None else self.t_last
        floor = c.floor[0]
        self.records.append(
            TickRecord(
                s.now, block.offset, block.base_offset, c.quiet[0], str(block.reason), solve_ms, str(r.tier)
            )
        )
        hp = getattr(r, "heater", None)
        planned = bool(hp is not None and hp.planned_now and block is r.blocks[0]
                       and (self.heater_cap_kw is None or self.heater_cap_kw >= 0.5))  # fmt: skip
        extra = {"heater_planned": planned} if "heater_planned" in _GUARD_FIELDS else {}
        g = GuardInputs(
            **extra, now=s.now, mode=Mode.LIVE, tier=r.tier, requested=block.offset, current=float(s.offset),
            output_available=True, entity_min=OFFSETS[0], entity_max=OFFSETS[-1], entity_step=1.0,
            settings=self.settings, limits=LIMITS, last_write_ts=self.writes[-1][0] if self.writes else None,
            last_write_value=self.writes[-1][1] if self.writes else None,
            writes_last_24h=sum(1 for t, _ in self.writes if t > s.now - 86400),
            ready_since=w.start - LIMITS.startup_grace_s, lockout_until=None, external_hold_until=None,
            override_value=None, base_now=block.base_offset, t_in=t_in,
            t_in_sigma=inp.t_in_sigma if inp is not None else 0.0, floor_now=floor, dm=s.dm,
            heater_start=self.fit.dm.heater_start, dm_guard_margin=d.DM_GUARD_MARGIN,
            heater_on=s.heater_kw > d.HEATER_ON_AUX_KW, ts_pred_for=self._ts_pred(s), hw_active=s.hw,
            dm_forecast=block.dm_end, hw_cycle_dm=d.HW_CYCLE_DM, lower_now=c.lower[0],
        )  # fmt: skip
        dec = decide_write(g)
        if not dec.write or dec.value is None:
            return s.offset
        self.writes.append((s.now, dec.value))
        return dec.value

    def _ts_pred(self, s: Snapshot) -> dict[int, float]:
        """Predicted supply per candidate offset now, as the coordinator builds it for the guard."""
        if self.tf is None:
            return {}
        c = self.fit.curve
        bias = bias_now(c, s.ts_calc, self.tf, float(s.offset))
        row = supply(c, np.array([self.tf]), np.array(OFFSETS, dtype=float), bias, np.array([0.0]))[0]
        return {o: float(v) for o, v in zip(OFFSETS, row, strict=True)}

"""Shared dataclasses and enums. Frozen contract: only additive changes.

Conventions: time is UTC epoch seconds (int); °C, kW, kWh; prices are currency/kWh total marginal
price unless named `spot`; unknown values are NaN in series and None for scalars; series are tuples.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import IntEnum, StrEnum
from typing import Literal

SLOT_S = 900
HOUR_S = 3600


class Mode(StrEnum):
    OFF = "off"
    SHADOW = "shadow"
    LIVE = "live"


class ControlTier(StrEnum):
    MPC = "mpc"
    RULE = "rule"
    HOLD = "hold"
    RELEASE = "release"
    IDLE = "idle"
    OVERRIDE = "override"


class Health(StrEnum):
    OK = "ok"
    STALE = "stale"
    MISSING = "missing"
    IMPLAUSIBLE = "implausible"
    NOT_CONFIGURED = "not_configured"


class TrustLevel(IntEnum):
    NONE = 0
    LOW = 1
    MEDIUM = 2
    HIGH = 3


class Reason(StrEnum):
    """Exhaustive; translated under entity.sensor.reason.state."""

    HOLD_TARGET = "hold_target"
    PREHEAT_CHEAP = "preheat_cheap"
    COAST_EXPENSIVE = "coast_expensive"
    RECOVER_BELOW_BAND = "recover_below_band"
    FLOOR_PROTECT = "floor_protect"
    CEILING_PROTECT = "ceiling_protect"
    QUIET_NIGHT = "quiet_night"
    MORNING_RAMP = "morning_ramp"
    TARIFF_CAP = "tariff_cap"
    HW_BOOST = "hw_boost"
    DM_GUARD = "dm_guard"
    HW_GUARD = "hw_guard"
    BASE_CLAMPED_LOW = "base_clamped_low"
    BASE_CLAMPED_HIGH = "base_clamped_high"
    HEATER_AVOID = "heater_avoid"
    SUPPLY_LIMIT = "supply_limit"
    RATE_LIMITED = "rate_limited"
    MIN_INTERVAL = "min_interval"
    DEADBAND = "deadband"
    SHADOW = "shadow"
    MODE_OFF = "mode_off"
    STARTUP_GRACE = "startup_grace"
    CONFLICT_LOCKOUT = "conflict_lockout"
    EXTERNAL_HOLD = "external_hold"
    OUTPUT_UNAVAILABLE = "output_unavailable"
    WRITE_BUDGET = "write_budget"
    PRICES_SHORT = "prices_short"
    INDOOR_UNKNOWN = "indoor_unknown"
    INPUTS_DEGRADED = "inputs_degraded"
    SUMMER_IDLE = "summer_idle"
    USER_OVERRIDE = "user_override"
    RELEASE_FALLBACK = "release_fallback"
    ROBUSTNESS_BUMP = "robustness_bump"
    SOLVER_FALLBACK = "solver_fallback"
    # v0.4: the lower zone's (floor heating) setpoint output
    CHARGE_SLAB_CHEAP = "charge_slab_cheap"
    COAST_SLAB_EXPENSIVE = "coast_slab_expensive"
    HOLD_LOW_TARGET = "hold_low_target"
    LOW_FLOOR_PROTECT = "low_floor_protect"
    LOW_SHIFT = "low_shift"  # setpoint moved for timing/COP, not at an extreme price
    LOW_ADJACENT = "low_adjacent"  # lower zone not identified: planned as an adjacent zone (v0.3)
    # v0.4.2: the electric heater as a priced resource, compressor saturation, and the heater max-power output
    HEATER_CHEAP = (
        "heater_cheap"  # the plan runs the heater on purpose now: it is the cheapest heat available
    )
    SATURATED = "saturated"  # the compressor is at its capacity: a higher offset would only start the heater
    HEATER_CAP_PEAK = "heater_cap_peak"  # heater power limited to keep the interval peak under the threshold
    HEATER_CAP_RELEASE = "heater_cap_release"  # heater power back at its nominal value (no limit needed)
    HEATER_CAP_EMERGENCY = "heater_cap_emergency"  # below the minimum temperature: heater released to nominal
    HEATER_CAP_REACTIVE = "heater_cap_reactive"  # the running interval would exceed the threshold: cut now
    HEATER_CAP_FIXED = "heater_cap_fixed"  # v0.4.6: the fixed daytime heater cap (day tariff group)
    # v0.4.5: the plan wobbled between two adjacent values; the value in force is kept (cost within a margin)
    SETTLED = "settled"


@dataclass(frozen=True, slots=True)
class Reading:
    value: float | None
    health: Health
    age_s: float | None  # since last_reported, or the source's newest report (health.effective_age)
    entity_id: str | None


@dataclass(frozen=True, slots=True)
class RawPrice:
    start: int
    end: int
    value: float  # already currency/kWh after unit normalisation


@dataclass(frozen=True, slots=True)
class PriceSeries:
    """15-min grid, contiguous."""

    start: int
    total: tuple[float, ...]  # full marginal currency/kWh
    spot: tuple[float, ...]  # NaN when the source gives totals only
    estimated: tuple[bool, ...]  # True = horizon fill
    source: tuple[str, ...]  # per slot: "primary" | "fallback" | "estimate"
    currency: str
    fetched_at: int
    known_until: int  # end of last non-estimated slot


@dataclass(frozen=True, slots=True)
class WeatherSeries:
    """Hourly grid."""

    start: int
    t_out: tuple[float, ...]  # °C instantaneous at start+i*3600
    wind: tuple[float, ...]  # m/s instantaneous
    ghi: tuple[float, ...]  # W/m² mean over [t, t+1h) AFTER alignment
    cloud: tuple[float, ...]  # %, NaN unknown
    ghi_estimated: bool
    source: str
    fetched_at: int


@dataclass(frozen=True, slots=True)
class ProviderStatus:
    ok: bool
    last_success: int | None
    last_attempt: int | None
    last_error: str | None
    next_attempt: int | None
    horizon_end: int | None


@dataclass(frozen=True, slots=True)
class ComfortSchedule:
    """One entry per 15-min slot."""

    start: int
    target: tuple[float, ...]
    lower: tuple[float, ...]
    upper: tuple[float, ...]
    floor: tuple[float, ...]
    quiet: tuple[bool, ...]  # quiet night: no boosting (with quiet_no_boost), hot-water boosts respect it
    ramp: tuple[bool, ...]
    # v0.4.5: the night settings' target, band and floor apply (empty: as `quiet`, the v0.4.4 single switch)
    night: tuple[bool, ...] = ()


@dataclass(frozen=True, slots=True)
class HouseParams:
    """1R1C house model; rates per hour. `e` = adjacent-zone coupling (0 if unused)."""

    a: float
    b: float
    c: float
    d: float
    w: float
    e: float


@dataclass(frozen=True, slots=True)
class CurveParams:
    """Heating curve: calculated supply from offset and filtered outdoor temperature."""

    beta0: float
    s: float
    g: float
    tau_f_h: float
    ts_min: float
    ts_max: float
    bias_tau_h: float  # inf while prior-only
    prior_only: bool


@dataclass(frozen=True, slots=True)
class ElecParams:
    """Electric model and compressor capacity."""

    p0: float
    k_e: float
    gamma: float
    gamma_out: float
    eta: float
    u_cap_ref: float  # K; math.inf = not capacity limited
    cap_factor: tuple[float, ...]  # 24 values by local hour (1.0 = reference capacity)
    p_hw: float  # kW while producing hot water
    cop_ref: float  # used for Ke = cop_ref*k_e (heat kW per K of u)
    # v0.4.2: the max frequency (Hz) that cap_factor 1.0 stands for (the highest hourly median); 0 = unknown.
    # The live max frequency / this scales the capacity of the first hour (PlanInputs.max_freq_now).
    max_freq_ref: float = 0.0


@dataclass(frozen=True, slots=True)
class DmParams:
    """Degree-minute proxy."""

    enabled: bool
    heater_start: float
    heater_hyst: float
    k_cap: float
    k_hw: float
    k_rec: float
    dm_max: float
    heater_step_kw: float
    heater_steps: int
    rho_no_dm: float = 0.5  # heater share of a deficit without DM data (0.2 unless exhaust_air)
    # Hot-water drain (v0.2): while the pump makes hot water the radiators get no flow, the supply sensor
    # falls to about `hw_return_c` and DM falls by (Ts_calc − hw_return_c) per minute. `k_hw_ts` is that
    # drain in DM per hour per K at hw = 1 (60 = one DM per K and minute). `k_hw` is no longer used.
    k_hw_ts: float = 60.0
    hw_return_c: float = 22.0
    # v0.4.2: DM between heater steps (NIBE 47209 "DM diff between additional steps"; 100 by default, 50 on
    # some installations)
    dm_per_step: float = 100.0


@dataclass(frozen=True, slots=True)
class LowerZoneParams:
    """v0.4 lower zone: a concrete-slab floor heating fed from the same supply, in physical units.

    Slab node: c_slab·dTs/dt = k_w·g·(1 − hw)·(Ts − T_slab)⁺ − k_f·(T_slab − T_low)
    Room node: c_room·dT_low/dt = k_f·(T_slab − T_low) − ua·(T_low − T_out) + k_c·(T_up − T_low) + gain
    `g` is the loop opening 0..1 (measured, or the thermostat model around the setpoint with `band` K),
    of which `g_min` is always open. kW, kWh/K, kW/K.
    """

    k_w: float
    k_f: float
    c_slab: float
    c_room: float
    ua: float
    k_c: float
    gain: float
    g_min: float
    band: float
    identified: bool  # fitted and validated from data; False = prior (planned as an adjacent zone)
    trust: TrustLevel = TrustLevel.NONE
    rmse: float = math.nan  # free-run validation RMSE of T_low (K)
    skill: float = math.nan  # vs holding the last value
    # v0.4.7: the radiators' heat per K of (Ts − T_up) from the heat split (kW/K): the electric model's scale
    # while this zone is planned, also on the nights that keep it; and when it was identified (epoch s, 0 =
    # unknown: a fit stored before v0.4.7)
    kappa: float = math.nan
    fitted_at: int = 0


@dataclass(frozen=True, slots=True)
class FitMetrics:
    rows: int
    valid_hours: float
    rmse_dz: float
    bias: float
    skill: float
    rel_se_b: float
    excited_days: int
    q_indoor: float
    report_interval_h: float
    curve_rmse: float
    curve_residual_shift: float
    rejected: tuple[str, ...]
    # v0.4.4: can the solar gain c be told apart from a daily pattern (internal gains by time of day)?
    ghi_identifiable: bool | None = None  # None: no radiation data in the fit
    ghi_day_corr: float | None = None  # correlation of GHI with its own mean hour-of-day profile


@dataclass(frozen=True, slots=True)
class ModelFit:
    house: HouseParams
    curve: CurveParams
    elec: ElecParams
    dm: DmParams
    hw_profile: tuple[float, ...]  # 24 local-hour natural hot-water time share
    metrics: FitMetrics | None
    confidence: float
    trust: TrustLevel
    source: Literal["prior", "calibrated", "fit"]
    fitted_at: int
    lower: LowerZoneParams | None = None  # v0.4: None = no lower zone configured or never fitted


@dataclass(frozen=True, slots=True)
class SensorEstimate:
    entity_id: str
    t: float
    p: float
    y_last: float | None
    ts_last: int | None
    q: float  # quantisation step (learned)
    q_r: float  # report threshold (learned)


@dataclass(frozen=True, slots=True)
class EstimatorState:
    sensors: tuple[SensorEstimate, ...]
    d: float
    p_d: float
    ts: int


@dataclass(frozen=True, slots=True)
class HwBlock:
    start: int
    end: int
    kwh: float
    planned_at: int
    locked: bool


@dataclass(frozen=True, slots=True)
class TariffGroup:
    name: str
    rate: float
    # (start_min, end_min, weekday_mask bit0=Mon, month_mask bit0=Jan)
    windows: tuple[tuple[int, int, int, int], ...]
    top_n: int
    distinct_days: bool
    weight: float


@dataclass(frozen=True, slots=True)
class TariffSpec:
    interval_min: Literal[15, 60]
    groups: tuple[TariffGroup, ...]


@dataclass(frozen=True, slots=True)
class PeakState:
    period: str  # "2026-11" local
    peaks: dict[str, tuple[tuple[int, float], ...]]  # group -> top_n (interval_start, weighted kW), desc
    prev_period_nth: dict[str, float]  # last period's N-th largest per group


@dataclass(frozen=True, slots=True)
class TariffContext:
    group_of_slot: tuple[str | None, ...]  # per 15-min planning slot
    base_kw: tuple[float, ...]  # forecast non-heat-pump load per slot (quantile)
    free_cap: dict[str, float]
    rate: dict[str, float]
    top_n: dict[str, int]
    weight: dict[str, float]
    interval_s: int


@dataclass(frozen=True, slots=True)
class PlannerSettings:
    offset_min: int
    offset_max: int
    offset_step: float
    fallback_offset: int
    authority: int
    max_authority: int
    up_per_block: int
    down_per_block: int
    switch_cost: float  # reference kWh (× p_ref)
    switch_cost_per_step: float  # reference kWh (× p_ref)
    flex_scale: float  # 2 ** ((50 - flexibility)/25)
    horizon_h: int
    fine_zone_h: float
    fine_block_min: int
    max_supply_c: float
    quiet_no_boost: bool
    robust_check: bool
    dm_margin: float  # DM units above heater_start the plan keeps


@dataclass(frozen=True, slots=True)
class LowerZoneInputs:
    """v0.4: the lower zone's state and its setpoint output settings for one plan.

    `joint` plans both zones (needs identified LowerZoneParams); otherwise the lower zone only feeds the
    upper zone as an adjacent temperature (`PlanInputs.t_adj_now`) and the setpoint holds the target.
    """

    t_low: float  # °C, NaN unknown
    t_low_sigma: float
    t_slab: float | None  # floor sensors, else the tracker; None = steady state
    g_now: float | None  # measured loop opening 0..1 (incl. the always-open share)
    setpoint_now: float | None
    target: float
    band_below: float
    band_above: float
    floor: float
    sp_min: float
    sp_max: float
    sp_step: float
    deltas: tuple[float, ...]  # candidate setpoints relative to the target
    block_h: float
    min_interval_s: int
    max_writes_day: int
    switch_cost: float  # reference kWh (× p_ref) per setpoint change
    joint: bool
    last_write_ts: int | None = None
    writes_24h: tuple[int, ...] = ()  # times of the setpoint writes in the last 24 h
    prev_setpoints: tuple[tuple[int, float], ...] = ()  # (slot_start, setpoint) of the last plan
    # live: the setpoint plan is part of the offset plan; otherwise the offsets are planned with the setpoint
    # in force held, and `preview` (shadow) adds the setpoint plan it would follow, without changing them
    optimize: bool = True
    preview: bool = True


@dataclass(frozen=True, slots=True)
class PlanInputs:
    """Immutable snapshot handed to the executor."""

    now: int
    tz: str
    deadline_s: float
    t_in: float
    t_in_sigma: float
    t_out_meas: float | None
    ts_now: float | None
    ts_now_kind: Literal["calculated", "measured", "none"]
    offset_now: float
    t_out_f_now: float | None
    dm_now: float | None
    heater_kw_now: float | None
    hw_now: bool
    t_adj_now: float | None
    prices: PriceSeries
    weather: WeatherSeries
    comfort: ComfortSchedule
    model: ModelFit
    settings: PlannerSettings
    hw_share: tuple[float, ...]  # per slot 0..1 (natural profile; boosts added by planner)
    hw_blocks: tuple[HwBlock, ...]
    tariff: TariffContext | None
    lead_margin: tuple[float, ...]  # per slot K
    p_ref: float
    prev_plan_offsets: tuple[tuple[int, int], ...]  # (slot_start, offset) of last plan, for DM reference
    caps_hint: dict[str, float] | None = (
        None  # tariff caps to reuse (skip the sweep); None = sweep if binding
    )
    prev_plan_bases: tuple[
        tuple[int, int], ...
    ] = ()  # (slot_start, base offset) of the last plan (hysteresis)
    # v0.3: extra kW per slot (from the current one) that only the tariff peak forecast adds, e.g. the
    # hot-water cycles likely in that slot beyond their expected share
    peak_extra_kw: tuple[float, ...] = ()
    lower: LowerZoneInputs | None = None  # v0.4: None = single zone (v0.3)
    # v0.4.2: the pump's live max frequency as a share of `ElecParams.max_freq_ref` (None = unknown); it sets
    # the capacity of the first hour, and fades into the learned hourly profile over the next hour
    max_freq_now: float | None = None
    heater: HeaterInputs | None = None  # v0.4.2: the heater max-power output; None = not configured
    # v0.4.5: the compressor's running frequency / its current max frequency (None = unknown); clearly below 1
    # it is live evidence that the compressor is not at its capacity now (thermal.live_headroom)
    freq_share_now: float | None = None
    # v0.4.5: (ts, value) of the offset writes of the last hours, oldest first (core.settle: wobble detection)
    recent_writes: tuple[tuple[int, float], ...] = ()


@dataclass(frozen=True, slots=True)
class HeaterInputs:
    """v0.4.2: the heater's max-power output (e.g. NIBE 47212 "max int add. power") for one plan.

    The planner picks per slot the highest cap (on the `step_kw` grid, `min_kw`..`nominal_kw`) that keeps the
    forecast interval-average power of the property (base load + compressor + hot water + heater) at or
    below `threshold_kw`, unless the plan prices a higher peak as worth it. `plan_caps` False (shadow / off)
    plans with the cap in force (`current_kw`) and only previews the cap plan.
    """

    nominal_kw: float
    step_kw: float
    min_kw: float
    current_kw: float | None  # the cap in force now (the entity's value); None = unknown (nominal)
    threshold_kw: float  # interval-average property power the heater must not push above
    plan_caps: bool = False
    # per slot (from the current one): the threshold there, e.g. this month's peak of the slot's tariff group
    # when no threshold is set; slots beyond use `threshold_kw`
    thresholds: tuple[float, ...] = ()
    # v0.4.3 heater-cap policy (all optional; unset = v0.4.2):
    # in the day tariff group the heat pump in total (compressor + hot water + heater) may draw
    # max(allowance_min_kw, the day group's peak this month - house_kw); the heater gets what is left of it
    allowance_min_kw: float | None = None
    night_uncapped: bool = False  # no heater cap at all in the night tariff group
    ceiling_kw: float | None = None  # the "Effekttak" number when > 0: a hard property ceiling on top
    groups: tuple[str | None, ...] = ()  # per slot: the tariff group ("day" / "night"; None = none)
    group_peaks: tuple[float, ...] = ()  # per slot: this month's peak (free level, kW) of the slot's group
    house_kw: tuple[float, ...] = ()  # per slot: property power minus the heat pump's own power (kW)
    # v0.4.6: a fixed heater cap (kW) in the day tariff group, replacing the day allowance (None = off)
    day_fixed_kw: float | None = None


@dataclass(frozen=True, slots=True)
class PlannedBlock:
    start: int
    end: int
    offset: int
    base_offset: int
    ts: float
    t_in_end: float
    t_in_min: float
    e_kwh: float
    heater_kwh: float
    dm_end: float | None
    price: float
    price_estimated: bool
    cost: float
    target: float
    lower: float
    quiet: bool
    hw: bool
    reason: Reason
    setpoint_low: float | None = None  # v0.4: lower-zone setpoint in force during the block
    t_low_end: float | None = None
    heater_cap: float | None = None  # v0.4.2: planned heater max power (kW) during the block
    saturated: bool = False  # v0.4.2: the compressor is at its capacity during the block
    heater_cost: float = 0.0  # v0.4.2: heater energy × price in the block
    # v0.4.4: the weather the block was simulated with (means over its slots; None in a rule plan)
    t_out: float | None = None  # °C, after the nowcast correction
    ghi: float | None = None  # W/m²
    wind: float | None = None  # m/s


@dataclass(frozen=True, slots=True)
class LowerPlan:
    """v0.4: the lower zone's part of a plan."""

    setpoint: float  # requested setpoint now
    reason: Reason
    joint: bool  # False: adjacent-zone fallback (holds the target)
    blocks: tuple[tuple[int, int, float], ...]  # (start, end, setpoint)
    trajectory: tuple[tuple[int, float], ...]  # (slot_end, T_low)
    slab: tuple[tuple[int, float], ...]  # (slot_end, T_slab)
    kwh_heat_24h: float  # heat into the slab over the first 24 h
    degree_hours_below: float
    target: float
    t_low: float
    t_slab: float
    values: dict[str, float] | None = None  # explanation placeholders


@dataclass(frozen=True, slots=True)
class PlanResult:
    created: int
    tier: ControlTier
    blocks: tuple[PlannedBlock, ...]
    trajectory: tuple[tuple[int, float], ...]  # (slot_end, T) 15-min
    requested_offset: int
    neutral_offset: float
    authority: int
    reason: Reason
    explanation: str
    explain_vars: dict[str, str | float]
    expected_cost: float
    baseline_cost: float
    comfort_cost: float
    tariff_cost: float
    expected_cost_24h: float
    baseline_cost_24h: float
    degree_hours_below: float
    heater_kwh: float
    min_dm: float | None
    caps: dict[str, float]
    solves: int
    solve_ms: float
    truncated: bool
    warnings: tuple[str, ...]
    lower: LowerPlan | None = None  # v0.4
    heater: HeaterPlan | None = None  # v0.4.2: the heater's planned use and max-power plan
    settle: SettleInfo | None = None  # v0.4.5: the anti-wobble step's finding (None: no wobble)


@dataclass(frozen=True, slots=True)
class SettleInfo:
    """What the settle step found (PlanResult.settle)."""

    kind: str  # "history" (B was written recently) or "plan" (the plan steps A → B → A)
    current: int  # A: the value in force
    alternative: int  # B: the value the plan asked for
    held: int  # the value the plan now holds for `window_h`
    gain: float  # money (incl. comfort) B saves over holding A; < 0: B is dearer
    window_h: float

    @property
    def kept(self) -> bool:
        """The value in force was kept: a write avoided."""
        return self.held == self.current


@dataclass(frozen=True, slots=True)
class HeaterPlan:
    """v0.4.2: what the heater is planned to do, and (with the output configured) its max-power plan."""

    kwh_24h: float  # planned heater energy over the next 24 h
    cost_24h: float  # ... × slot price
    kwh_by_band: tuple[float, float, float]  # ... in the cheapest / middle / dearest third of the next 24 h
    planned_now: bool  # the plan runs the heater on purpose in the current slot (cheapest available heat)
    cap_now: float | None  # planned max power now (kW); None = no heater output configured
    cap_reason: Reason | None
    caps: tuple[tuple[int, int, float], ...] = ()  # (start, end, cap kW) per run of equal caps
    peak_kw: float | None = None  # forecast peak interval power with the planned caps
    peak_uncapped_kw: float | None = None  # ... with the heater at its nominal power
    threshold_kw: float | None = None
    # v0.4.3: the day allowance now and per slot (None / () without the rule)
    group: str | None = None  # tariff group of the current slot
    allowance_kw: float | None = None  # the heat pump's total allowance now (kW)
    house_kw: float | None = None  # property minus pump used for it (kW)
    day_peak_kw: float | None = None  # the day group's peak this month (kW)
    allowances: tuple[tuple[int, int, float], ...] = ()  # (start, end, allowance kW) per tariff interval
    uncapped: bool = False  # the current slot is in the night group with the night cap off
    fixed_kw: float | None = None  # v0.4.6: the fixed daytime cap (snapped; None = off)
    # v0.4.4: per slot of the next BIND_HORIZON_H (start, end, room kW, need kW): `room` is the heater power that
    # keeps the slot's tariff interval at its threshold (inf: no threshold), `need` what the heater draws there
    # with no cap; the guard writes a cap only where need would exceed room (see core.heater_cap)
    bind: tuple[tuple[int, int, float, float], ...] = ()


@dataclass(frozen=True, slots=True)
class WriteLimits:
    min_interval_s: int
    emergency_interval_s: int
    up_per_write: int
    down_per_write: int
    daily_budget: int
    startup_grace_s: int
    external_hold_s: int
    user_hold_s: int


@dataclass(frozen=True, slots=True)
class GuardInputs:
    now: int
    mode: Mode
    tier: ControlTier
    requested: int
    current: float | None
    output_available: bool
    entity_min: float
    entity_max: float
    entity_step: float
    settings: PlannerSettings
    limits: WriteLimits
    last_write_ts: int | None
    last_write_value: float | None
    writes_last_24h: int
    ready_since: int | None
    lockout_until: int | None
    external_hold_until: int | None
    override_value: int | None
    base_now: int
    t_in: float | None
    t_in_sigma: float
    floor_now: float
    dm: float | None
    heater_start: float | None
    dm_guard_margin: float
    heater_on: bool | None
    ts_pred_for: dict[int, float]  # predicted supply °C per candidate offset
    hw_active: bool | None = None  # the pump makes hot water now (hot-water priority)
    dm_forecast: float | None = None  # lowest DM the plan expects at the ends of the current and next block
    hw_cycle_dm: float = 270.0  # DM one hot-water cycle can take (defaults.HW_CYCLE_DM)
    lower_now: float | None = None  # lower edge of the comfort band now (upward recovery below it)
    # v0.4.2: the active plan runs the heater on purpose in the current slot (cheap, within the power cap):
    # the DM part of rule 5 then lets an increase through (hot water still blocks)
    heater_planned: bool = False


@dataclass(frozen=True, slots=True)
class WriteDecision:
    write: bool
    value: int | None
    target_value: int
    reason: Reason
    emergency: bool
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """Ring buffer entry, 192 entries (48 h)."""

    ts: int
    mode: Mode
    tier: ControlTier
    requested: int
    written: int | None
    current: float | None
    reason: Reason
    guard_reason: Reason
    t_in: float | None
    sigma: float
    target: float
    price: float | None
    health: dict[str, str]
    explanation: str

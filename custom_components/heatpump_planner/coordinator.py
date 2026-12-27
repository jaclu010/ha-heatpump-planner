"""PlannerCoordinator: the quarter tick, event replans, executor solves, the guard and writer, hot water,
the lease, decision records, savings, issues and the watchdog.

Entities read only `coordinator.data: PlannerState`; runtime entities call `async_set_mode` / `async_set_setting`.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.const import (
    ATTR_DOMAIN,
    ATTR_SERVICE,
    EVENT_CALL_SERVICE,
    EVENT_HOMEASSISTANT_STOP,
    RESTART_EXIT_CODE,
)
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from . import issues
from .const import (
    CONF_AUX_POWER_ENTITY,
    CONF_BAND_ABOVE,
    CONF_BAND_BELOW,
    CONF_DAILY_WRITE_BUDGET,
    CONF_DM_GUARD_MARGIN,
    CONF_DOWN_PER_WRITE,
    CONF_EARLY_START_EARLIEST,
    CONF_EXTERNAL_HOLD_MIN,
    CONF_FALLBACK_OFFSET,
    CONF_FINE_BLOCK_MIN,
    CONF_FINE_ZONE_H,
    CONF_GRID_FEE_ENTITY_INCLUDES_TAX,
    CONF_HEATER_ALLOWANCE_MIN_KW,
    CONF_HEATER_DAY_FIXED_KW,
    CONF_HEATER_DM_PER_STEP,
    CONF_HEATER_MAX_WRITES_DAY,
    CONF_HEATER_MIN_INTERVAL_MIN,
    CONF_HEATER_NIGHT_UNCAPPED,
    CONF_HEATER_STEP_KW,
    CONF_HORIZON_H,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_AVOID_TARIFF_DAY,
    CONF_HW_BIG_DRAW_C,
    CONF_HW_DURATION_MIN,
    CONF_HW_KWH,
    CONF_HW_LUX_STOP_C,
    CONF_HW_MAX_PER_DAY,
    CONF_HW_MIN_GAP_H,
    CONF_HW_MIN_SPREAD_PCT,
    CONF_HW_NORMAL_START_C,
    CONF_HW_NORMAL_STOP_C,
    CONF_HW_OUTPUT_ENTITY,
    CONF_HW_RESPECT_QUIET,
    CONF_HW_START_BELOW_C,
    CONF_HW_TANK_L,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_STALE_H,
    CONF_LOWER_SETPOINT_ENTITIES,
    CONF_MAX_SUPPLY_C,
    CONF_METER_ENTITY,
    CONF_MIN_WRITE_INTERVAL_MIN,
    CONF_MORNING_RAMP_H,
    CONF_NORDPOOL_CURRENCY,
    CONF_OFFSET_MAX,
    CONF_OFFSET_MIN,
    CONF_POWER_ENTITY,
    CONF_ROBUST_CHECK,
    CONF_SUMMER_IDLE_TEMP,
    CONF_SUPPLY_KIND,
    CONF_SWITCH_COST_KWH,
    CONF_SWITCH_COST_PER_STEP_KWH,
    CONF_UP_PER_WRITE,
    CONF_USER_HOLD_MIN,
    DEFAULT_HEATER_MODE,
    DEFAULT_HW_MODE,
    DEFAULT_LOWER_MODE,
    DOMAIN,
    OPTION_DEFAULTS,
    SETTING_COMFORT_MIN,
    SETTING_COMFORT_TARGET,
    SETTING_FLEXIBILITY,
    SETTING_HEATER_THRESHOLD,
    SETTING_HW_BOOST_ENABLED,
    SETTING_LOWER_TARGET,
    SETTING_MAX_AUTHORITY,
    SETTING_NIGHT_QUIET,
    SETTING_QUIET_END_WEEKDAY,
    SETTING_QUIET_END_WEEKEND,
    SETTING_QUIET_FLOOR,
    SETTING_QUIET_NIGHT,
    SETTING_QUIET_NO_BOOST,
    SETTING_QUIET_SETBACK,
    SETTING_QUIET_START,
    SETTING_TARIFF_ACTIVE,
    lower_configured,
)
from .core import defaults as d
from .core import serialize, zones
from .core.baseline import quarter_savings
from .core.comfort import ComfortSettings, build_schedule, night_flags, sanitize
from .core.curve import absolute, bias_now, supply
from .core.economics import EconomicsLedger, shares
from .core.estimator import StepDrivers
from .core.guard import decide_write
from .core.heater_cap import CapDecision, CapGuardInputs, CapPolicy, decide_cap, live_threshold
from .core.hotwater import HwSettings, plan_boosts
from .core.hwmodel import (
    HwPattern,
    HwPlan,
    HwPlanSettings,
    HwTank,
    big_draw_probability,
    learn_pattern,
    peak_extra_kw,
    plan_precharge,
    share_reduction,
    tank_kwh_per_k,
)
from .core.nowcast import ForecastErrorStats, ForecastVerification, NowcastState, correct, lead_margins
from .core.planner import plan
from .core.price_model import (
    GridFeeCheck,
    PriceCheck,
    PriceHistory,
    SourceComparison,
    build_series,
    compare_sources,
    grid_entity_expected,
    p_ref,
)
from .core.settle import SETTLE_LOOKBACK_S, SettleLog
from .core.tariff import base_group, free_cap, group_for, has_data
from .core.timegrid import NORDPOOL_TZ, align_down, day_bounds, interp_linear, local_parts, zone
from .core.trust import authority
from .core.types import (
    HOUR_S,
    SLOT_S,
    ComfortSchedule,
    ControlTier,
    DecisionRecord,
    EstimatorState,
    GuardInputs,
    Health,
    HeaterInputs,
    HwBlock,
    LowerZoneParams,
    Mode,
    ModelFit,
    PeakState,
    PlanInputs,
    PlannedBlock,
    PlannerSettings,
    PlanResult,
    PriceSeries,
    ProviderStatus,
    Reason,
    TariffContext,
    WeatherSeries,
    WriteDecision,
    WriteLimits,
)
from .core.weather_parse import extend_persistence
from .heater_text import explanation as heater_explanation
from .hotwater_ha import hw_plan_report
from .inputs import InputSnapshot, indoor_adjust_for
from .lower_ha import SlabTracker, build_inputs, effective_mode, floor_mean, loop_g, lower_room, open_share
from .lower_ha import decide as lower_decide
from .lower_ha import explanation as lower_explanation
from .lower_ha import prev_setpoints as lower_prev
from .lower_writer import LowerSetpointWriter
from .providers.price_chain import price_model_from_options, price_options_digest
from .storage import SAVE_DELAY_S
from .writer import ExternalState, now_ts

if TYPE_CHECKING:
    from .runtime import PlannerRuntime

_LOGGER = logging.getLogger(__name__)

INDOOR_MPC_SIGMA = 0.6
INDOOR_RULE_SIGMA = 1.0
PLAN_REUSE_S = 2 * HOUR_S
SOLVE_ABANDON_S = 60
WEATHER_STALE_S = 6 * HOUR_S
FIRST_TICK_S = 60
BOOTSTRAP_DELAY_S = 600  # recorder replay, backfill and the learner start 10 min after HA started
LOG_EVERY_S = HOUR_S
IDLE_SUPPLY_H = 6.0
IDLE_CLAMP_K = 0.3
PRICES_SHORT_ISSUE_S = 2 * HOUR_S
PRICE_ERROR_ISSUE_S = 6 * HOUR_S
CONFIG_MISSING_S = 600
TOMORROW_CHECK_CET = (15, 30)
REPLAN_INNOVATION_K = 0.3
OFF_REFRESH_S = HOUR_S
FC_LEADS_S = tuple(h * HOUR_S for h in d.FC_LEADS_H)
_SAVINGS_KEYS = ("plan_vs_baseline", "actual_vs_baseline", "kh_below_actual", "kh_below_baseline")


@dataclass(frozen=True)
class PlannerState:
    """Everything the entities show; the core fields first, then additive ones."""

    now: int
    mode: Mode
    tier: ControlTier
    plan: PlanResult | None
    decision: WriteDecision | None
    record: DecisionRecord
    health: dict[str, Health]
    t_in: float | None
    t_in_sigma: float
    # target, lower, upper, floor, quiet, night (v0.4.5: the night settings apply)
    comfort_now: tuple[float, float, float, float, bool, bool]
    price_now: float | None
    price_status: dict[str, ProviderStatus]
    weather_status: ProviderStatus | None
    model: ModelFit
    peaks: PeakState | None
    hw_next: HwBlock | None
    override: tuple[int, int] | None  # (offset, until)
    external: ExternalState
    last_write: tuple[int, float] | None
    heartbeat: int
    savings: dict[str, float]
    prices_tomorrow: bool
    status: str = "off"
    would_write: int | None = None
    warnings: tuple[str, ...] = ()
    prices: PriceSeries | None = None
    p_ref: float | None = None
    comfort: ComfortSchedule | None = None  # schedule of the horizon
    estimator: EstimatorState | None = None
    inputs: InputSnapshot | None = None
    hw_blocks: tuple[HwBlock, ...] = ()
    hw: dict[str, Any] = field(default_factory=dict)
    writes_24h: int = 0
    tariff_rates: dict[str, float] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    regime_breaks: tuple[tuple[int, str, str], ...] = ()
    economics: dict[str, Any] = field(default_factory=dict)  # today / month / days / peaks (v0.3)
    hw_report: dict[str, Any] = field(default_factory=dict)  # hot-water pattern and pre-charge plan (v0.3)
    lower: dict[str, Any] = field(default_factory=dict)  # v0.4 lower zone report; empty without a lower zone
    heater: dict[str, Any] = field(default_factory=dict)  # v0.4.2 heater plan / max-power report


REACTIVE_EVERY_S = 60  # v0.4.2: the reactive heater guard runs at most this often on meter changes
RESTART_CALL_WINDOW_S = 600  # a homeassistant.restart call this recent makes the stop a restart


@callback
def _is_restart_call(event_data: Mapping[str, Any]) -> bool:
    return event_data.get(ATTR_DOMAIN) == "homeassistant" and event_data.get(ATTR_SERVICE) == "restart"


def _bound(value: float, rounding: Callable[[float], int]) -> int:
    """Entity bound as an integer offset; ±inf (unknown range) passes as a very wide bound."""
    return rounding(value) if math.isfinite(value) else (10**6 if value > 0 else -(10**6))


def _minutes(value: Any, fallback: int) -> int:
    parsed = dt_util.parse_time(str(value)) if value not in (None, "") else None
    return fallback if parsed is None else parsed.hour * 60 + parsed.minute


class PlannerCoordinator(DataUpdateCoordinator[PlannerState]):
    """One planner (heating circuit). Ticks at :00/:15/:30/:45 + 20 s and on debounced events."""

    def __init__(self, hass: HomeAssistant, rt: PlannerRuntime, stored: dict[str, Any]) -> None:
        super().__init__(hass, _LOGGER, config_entry=rt.entry, name=f"{DOMAIN} {rt.entry.title}")
        self.rt = rt
        self.options: dict[str, Any] = {
            **OPTION_DEFAULTS,
            **{k: v for k, v in rt.options.items() if v is not None},
        }
        reports = rt.learner.reports
        self.apply_indoor_options(reports[-1].get("quantisation") if reports else None)
        self._restart_called: int | None = None
        self._price_detail: str | None = None  # text of the price_source_error repair last written
        self.mode = Mode(stored.get("mode") or Mode.SHADOW)
        self.settings: dict[str, Any] = dict(stored["settings"])
        ov = stored.get("override")
        self.override: tuple[int, int] | None = (int(ov[0]), int(ov[1])) if ov else None
        self.records: deque[DecisionRecord] = deque(maxlen=d.DECISION_RECORDS)
        self.last_plan: PlanResult | None = None
        self._restore_plans(stored)
        self.hw_blocks: tuple[HwBlock, ...] = tuple(
            serialize.load(HwBlock, b) for b in (stored.get("hw") or {}).get("blocks") or []
        )
        self.price_history = PriceHistory.from_dict(stored.get("price_history") or {})
        nc = stored.get("nowcast") or {}
        self.nowcast = NowcastState(nc.get("night_bias"), nc.get("night_bias_ts"))
        self.fc_err = ForecastErrorStats.from_dict(stored.get("forecast_err") or {})
        self.fc_verify = ForecastVerification.from_dict(stored.get("forecast_verify"))  # v0.4.4
        self.grid_check = GridFeeCheck(**(stored.get("grid_check") or {}))
        pc = stored.get("price_check")
        self.price_check = PriceCheck.from_dict(pc if isinstance(pc, dict) else {})
        cf = stored.get("curve_filter") or {}
        self._tf: float | None = cf.get("tf")
        self._tf_ts: int | None = cf.get("tf_ts")
        self._ts_last: tuple[float, int, float] | None = tuple(cf["ts_last"]) if cf.get("ts_last") else None
        self.savings: dict[str, Any] = stored.get("savings") or {}
        self.econ = EconomicsLedger.from_dict(stored.get("economics"))
        self._lock = asyncio.Lock()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._replan_unsub: CALLBACK_TYPE | None = None
        self._stopped = False
        self._replan_triggers: set[str] = set()
        self._solve: tuple[asyncio.Future, int, int] | None = None  # (future, started, generation)
        self._gen = 0
        self.solve_timeout_s = d.SOLVE_TIMEOUT_S
        self._created = now_ts()
        self._ha_started: int | None = None
        self._live_since: int | None = None if self.mode != Mode.LIVE else self._created
        self._last_done: int | None = None  # last completed tick
        self._last_tick_start: int | None = None
        self.stalled = False
        self._log_ts: dict[str, int] = {}
        self._snap: InputSnapshot | None = None
        self._recent_rows: deque[dict[str, float]] = deque(maxlen=2)
        self._q_prev: tuple[PlanInputs, float, float] | None = None  # quarter start inputs, offset, base
        self._idle_written = False
        self._ts_min_since: int | None = None
        self._hw_planned: tuple[int, int] | None = None  # (hour, known_until) of the last boost selection
        hw_stored = stored.get("hw") or {}
        self.hw_pattern: HwPattern | None = HwPattern.from_dict(hw_stored["pattern"]) if hw_stored.get(
            "pattern") else None  # fmt: skip
        self._hw_learned: int | None = None  # hour of the last pattern learning
        self.hw_plan: HwPlan | None = None  # last pre-charge plan (also computed in shadow / disabled)
        self._hw_plan_slot0: int | None = None
        self.hw_report: dict[str, Any] = {}
        # v0.4.8 hot-water control select (off / shadow / live); live needs the boost output, else shadow
        self.hw_mode = Mode(hw_stored.get("mode") or DEFAULT_HW_MODE)
        if self.hw_mode == Mode.LIVE and not self.options.get(CONF_HW_OUTPUT_ENTITY):
            self.hw_mode = Mode.SHADOW
        # shadow: the boosts the plan would make (logged as would-boosts); the planner's inputs see only the
        # boosts of a live control (`hw_blocks`)
        self.hw_would_blocks: tuple[HwBlock, ...] = ()
        self._fc_hour: int | None = None
        self._grid_hour: int | None = None
        self._short_since: int | None = None
        self._backfill_day: int | None = None
        self._refresh_task: asyncio.Task | None = None
        self._last_refresh: int | None = None
        self.timing: deque[float] = deque(maxlen=96)
        self.settle_log = SettleLog()  # v0.4.5 anti-wobble diagnostics (in memory)
        heater_stored = stored.get("heater") or {}
        self.heater_mode = Mode(heater_stored.get("mode") or DEFAULT_HEATER_MODE)  # v0.4.2 heater select
        self.heater_report: dict[str, Any] = {}
        self._heater_live: dict[str, Any] = {}  # v0.4.3: the reactive guard's allowance from live data
        self._heater_lock = asyncio.Lock()
        self._reactive_last: int | None = None
        low = stored.get("lower") or {}
        self.lower_mode = Mode(low.get("mode") or DEFAULT_LOWER_MODE)  # v0.4 floor-heating select
        self.slab = SlabTracker.from_dict(low.get("slab"))
        self.lower_report: dict[str, Any] = {}
        self._lower_inp = None
        # setpoint entities written while live that are no longer configured: released once (v0.4)
        lw_stored = low.get("writer") or {}
        configured = (
            set(self.options.get(CONF_LOWER_SETPOINT_ENTITIES) or [])
            if lower_configured(self.options)
            else set()
        )
        self._lower_orphans: dict[str, float] = {
            str(e): float(v)
            for e, v in {**(lw_stored.get("orphans") or {}), **(lw_stored.get("values") or {})}.items()
            if e not in configured
        }

    def _restore_plans(self, stored: dict[str, Any]) -> None:
        try:
            self.last_plan = (
                serialize.load(PlanResult, stored["last_plan"]) if stored.get("last_plan") else None
            )
            self.records.extend(serialize.load(DecisionRecord, r) for r in stored.get("records") or [])
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("Ignoring unreadable stored plan/records: %r", err)

    # --- lifecycle ----------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Register timers and listeners (no I/O); the first tick runs 60 s after HA has started."""
        rt = self.rt
        self._stopped = False
        self._unsubs += [
            async_track_time_change(self.hass, self._on_quarter, minute=[0, 15, 30, 45], second=20),
            async_track_time_interval(self.hass, self._on_watchdog, timedelta(seconds=d.WATCHDOG_S)),
            self.hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, self._on_stop),
            self.hass.bus.async_listen(
                EVENT_CALL_SERVICE, self._on_service_call, event_filter=_is_restart_call
            ),
            async_at_started(self.hass, self._on_started),
        ]
        for provider in rt.providers:
            self._unsubs.append(provider.add_listener(partial(self.request_replan, "provider")))
        meter = self.options.get(CONF_METER_ENTITY)
        if rt.heater_writer is not None and meter:  # v0.4.2 reactive in-interval peak guard
            self._unsubs.append(async_track_state_change_event(self.hass, [meter], self._on_meter))

    @callback
    def async_stop(self) -> None:
        """Cancel timers, listeners and a pending replan (unload)."""
        self._stopped = True  # a tick still running must not schedule a new replan
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._cancel_replan()
        self._gen += 1
        self._solve = None

    async def async_drain(self) -> None:
        """Wait for a running tick; once stopped it finishes without writes, bookkeeping or saves."""
        async with self._lock:
            pass

    @callback
    def _on_started(self, _hass: HomeAssistant) -> None:
        self._ha_started = now_ts()
        self._unsubs.append(async_call_later(self.hass, FIRST_TICK_S, self._on_first_tick))
        self._unsubs.append(async_call_later(self.hass, BOOTSTRAP_DELAY_S, self._on_bootstrap))

    @callback
    def _on_bootstrap(self, _now: datetime) -> None:
        self.rt.entry.async_create_background_task(
            self.hass, self.rt.async_bootstrap(), f"{DOMAIN} bootstrap {self.rt.entry.entry_id}"
        )

    async def _on_first_tick(self, _now: datetime) -> None:
        await self.async_tick(trigger="startup")

    async def _on_quarter(self, _now: datetime) -> None:
        await self.async_tick(trigger="schedule")

    @callback
    def _on_service_call(self, _event: Event) -> None:
        self._restart_called = now_ts()

    def _restarting(self) -> bool:
        """A restart, not a stop: the exit code (Core/Container installs, SIGHUP), or a homeassistant.restart
        call shortly before (HA OS/Supervised, where the Supervisor restarts the container with SIGTERM and
        the exit code stays 0). A Supervisor-driven restart without that call (e.g. a core update) counts as
        a stop and releases, the safe side."""
        if self.hass.exit_code == RESTART_EXIT_CODE:
            return True
        return self._restart_called is not None and now_ts() - self._restart_called <= RESTART_CALL_WINDOW_S

    async def _on_stop(self, _event: Event) -> None:
        """HA stop: best-effort release when live and below the fallback (not on a restart with the
        heartbeat lease enabled), then save."""
        await self.rt.writer.async_stop_release(restart=self._restarting())
        if self.rt.lower_writer is not None:
            await self.rt.lower_writer.async_stop_release(self._lower_target(), self._restarting())
        if self.rt.heater_writer is not None:
            await self.rt.heater_writer.async_stop_release(self._restarting())
        await self.async_save_now()

    # --- public API -------------------------------------------------------------------------------------------

    async def async_tick(self, now: datetime | None = None, *, trigger: str = "schedule") -> None:
        """Run one tick and publish the new PlannerState."""
        self.async_set_updated_data(await self._async_run_tick(trigger))

    async def _async_update_data(self) -> PlannerState:
        return await self._async_run_tick("refresh")

    async def async_request_replan(self, trigger: str) -> None:
        """Debounced replan (60 s, ≥ 120 s after the last tick)."""
        self.request_replan(trigger)

    @callback
    def request_replan(self, trigger: str) -> None:
        if self._stopped:
            return
        self._replan_triggers.add(trigger)
        if self._replan_unsub is not None:
            return
        delay = float(d.REPLAN_DEBOUNCE_S)
        if self._last_tick_start is not None:
            delay = max(delay, self._last_tick_start + d.REPLAN_MIN_GAP_S - now_ts())
        self._replan_unsub = async_call_later(self.hass, delay, self._on_replan)

    async def _on_replan(self, _now: datetime) -> None:
        self._replan_unsub = None
        triggers = ",".join(sorted(self._replan_triggers)) or "event"
        await self.async_tick(trigger=triggers)

    @callback
    def _cancel_replan(self) -> None:
        if self._replan_unsub is not None:
            self._replan_unsub()
            self._replan_unsub = None
        self._replan_triggers.clear()

    async def async_set_mode(self, mode: Mode) -> None:
        """Mode select: leaving live releases and ends hot water; entering live starts the grace.

        Waits for a running tick, so its write cannot land after the switch and skip the release.
        """
        async with self._lock:
            now = now_ts()
            old, self.mode = self.mode, mode
            if old == mode:
                return
            if mode == Mode.LIVE:
                self._live_since = now
            await self.rt.writer.async_set_mode(mode, now)
            await self._lower_set_effective()
            await self._heater_set_effective()
            if effective_mode(self.hw_mode, old) == Mode.LIVE and self.hw_effective() != Mode.LIVE:
                await self.rt.hw.async_end_boost()
            self._hw_planned = None  # the hot-water report follows the planner mode
            self.rt.sampler.note("mode_live", now, 1.0 if mode == Mode.LIVE else 0.0)
            _LOGGER.info("Mode %s -> %s", old, mode)
            await self.async_save_now()
        self.async_update_listeners()
        self.request_replan("mode")

    async def async_set_lower_mode(self, mode: Mode) -> None:
        """v0.4 floor-heating select: leaving live releases the setpoint to its fallback (if still ours)."""
        async with self._lock:
            if mode == self.lower_mode:
                return
            _LOGGER.info("Floor-heating control %s -> %s", self.lower_mode, mode)
            self.lower_mode = mode
            await self._lower_set_effective()
            await self.async_save_now()
        self.async_update_listeners()
        self.request_replan("lower_mode")

    async def async_set_heater_mode(self, mode: Mode) -> None:
        """v0.4.2 heater select: leaving live releases the max power to nominal (if still ours)."""
        async with self._lock:
            if mode == self.heater_mode:
                return
            _LOGGER.info("Heater control %s -> %s", self.heater_mode, mode)
            self.heater_mode = mode
            await self._heater_set_effective()
            await self.async_save_now()
        self.async_update_listeners()
        self.request_replan("heater_mode")

    def hw_effective(self) -> Mode:
        """v0.4.8: the mode hot-water boosts run in: live only while the select and the planner are live."""
        return effective_mode(self.hw_mode, self.mode)

    async def async_set_hw_mode(self, mode: Mode) -> None:
        """v0.4.8 hot-water control select. Live needs the boost output (refused otherwise); leaving live ends a
        running boost at once (the normal option, or the switch off)."""
        if mode == Mode.LIVE and not self.options.get(CONF_HW_OUTPUT_ENTITY):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="hw_live_needs_output")
        async with self._lock:
            if mode == self.hw_mode:
                return
            was_live = self.hw_effective() == Mode.LIVE
            _LOGGER.info("Hot-water control %s -> %s", self.hw_mode, mode)
            self.hw_mode = mode
            if was_live and self.hw_effective() != Mode.LIVE:
                await self.rt.hw.async_end_boost()
            self._hw_planned = None  # replan the boosts for the new mode
            await self.async_save_now()
        self.async_update_listeners()
        self.request_replan("hw_mode")

    async def _heater_set_effective(self) -> None:
        hw = self.rt.heater_writer
        if hw is not None:
            async with self._heater_lock:
                await hw.async_set_mode(effective_mode(self.heater_mode, self.mode))

    def _lower_target(self) -> float:
        value = self.settings.get(SETTING_LOWER_TARGET)
        return float(value if value is not None else self.settings[SETTING_COMFORT_TARGET])

    async def _lower_set_effective(self) -> None:
        lw = self.rt.lower_writer
        if lw is not None:
            await lw.async_set_mode(effective_mode(self.lower_mode, self.mode), self._lower_target())

    async def async_set_setting(self, key: str, value: Any) -> None:
        """Runtime entity change: persist and replan (no reload)."""
        self.settings[key] = value
        if key == SETTING_HW_BOOST_ENABLED:
            self._hw_planned = None  # the hot-water report says whether the switch lets boosts through
        self.async_schedule_save()
        self.async_update_listeners()
        self.request_replan(f"setting:{key}")

    def set_override(self, offset: int, until: int) -> None:
        self.override = (offset, until)
        self.async_schedule_save()

    def clear_override(self) -> None:
        self.override = None
        self.async_schedule_save()

    # --- persistence ------------------------------------------------------------------------------------------

    def store_data(self) -> dict[str, Any]:
        rt = self.rt
        return {
            "mode": str(self.mode),
            "settings": dict(self.settings),
            "writer": rt.writer.as_dict(),
            "override": list(self.override) if self.override else None,
            "ready": {"output_available_since": rt.writer.available_since},
            "estimator": serialize.dump(rt.estimator.state),
            "curve_filter": {
                "tf": self._tf,
                "tf_ts": self._tf_ts,
                "ts_last": list(self._ts_last or []) or None,
            },
            "learner": rt.learner.as_dict(),
            "tariff": rt.tariff.as_dict(),
            "hw": {
                **rt.hw.as_dict(),
                "blocks": serialize.dump(list(self.hw_blocks)),
                "pattern": self.hw_pattern.as_dict() if self.hw_pattern else None,
                "mode": str(self.hw_mode),
            },
            "price_history": self.price_history.to_dict(),
            "nowcast": {"night_bias": self.nowcast.night_bias, "night_bias_ts": self.nowcast.night_bias_ts},
            "forecast_err": self.fc_err.to_dict(),
            "forecast_verify": self.fc_verify.to_dict(),
            "grid_check": asdict(self.grid_check),
            "price_check": self.price_check.to_dict(),
            "savings": self.savings,
            "economics": self.econ.to_dict(),
            "last_plan": serialize.dump(self.last_plan) if self.last_plan else None,
            "records": serialize.dump(list(self.records)),
            "heater": {
                "mode": str(self.heater_mode),
                "writer": rt.heater_writer.as_dict() if rt.heater_writer is not None else {},
            },
            "lower": {
                "mode": str(self.lower_mode),
                "slab": self.slab.as_dict(),
                "writer": {
                    **(rt.lower_writer.as_dict() if rt.lower_writer is not None else {}),
                    "orphans": dict(self._lower_orphans),
                },
            },
        }

    @callback
    def async_schedule_save(self) -> None:
        self.rt.store.async_delay_save(self.store_data, SAVE_DELAY_S)

    async def async_save_now(self) -> None:
        await self.rt.store.async_save(self.store_data())

    # --- the tick ---------------------------------------------------------------------------------------------

    async def _async_run_tick(self, trigger: str) -> PlannerState:
        async with self._lock:
            now = now_ts()
            self._last_tick_start = now
            self._cancel_replan()
            rt = self.rt
            snap = self._snap = rt.inputs.read(now)
            rt.writer.tick(now)
            self._lower_inp = None
            if rt.lower_writer is not None:
                rt.lower_writer.tick(now)
            if rt.heater_writer is not None:
                rt.heater_writer.tick(now)
            if self._lower_orphans:
                await self._release_orphans()
            rt.hw.enabled = bool(self.settings.get(SETTING_HW_BOOST_ENABLED))
            rt.tariff.set_rates(snap.rate_entities, now)
            rt.tariff.set_large_load(now, snap.large_load)
            warnings: list[str] = []
            if self.mode == Mode.OFF:
                state = self._off_tick(now, snap)
            else:
                state = await self._plan_tick(now, snap, warnings, trigger)
            self._last_done = now
            if self._stopped:
                return state  # the unload saves the store itself
            if self.stalled:
                self.stalled = False
                issues.delete_planner_stalled(self.hass, rt.entry.entry_id)
            self.async_schedule_save()
            rt.async_schedule_history_save()
            return state

    def _off_tick(self, now: int, snap: InputSnapshot) -> PlannerState:
        """Mode off: no planning; providers refresh hourly for diagnostics."""
        if self._last_refresh is None or now - self._last_refresh >= OFF_REFRESH_S:
            self._refresh_sources(now)
        self._econ_rows(self.rt.sampler.close(now))
        try:
            prices = self._prices(now)
            self.econ.note_prices(prices.start, prices.total, prices.estimated)
        except Exception as err:  # noqa: BLE001 - prices are only for the economics ledger here
            self._log_once("off_prices", f"Prices for the economics ledger failed: {err!r}")
        t_in, sigma = self.rt.estimator.zone()
        record = DecisionRecord(
            ts=now, mode=Mode.OFF, tier=ControlTier.IDLE, requested=0, written=None,
            current=self.rt.writer.current(), reason=Reason.MODE_OFF, guard_reason=Reason.MODE_OFF,
            t_in=t_in, sigma=sigma, target=float(self.settings.get(SETTING_COMFORT_TARGET) or math.nan),
            price=None, health={k: str(v) for k, v in snap.health().items()}, explanation="",
        )  # fmt: skip
        self.records.append(record)
        self._hw_planned = None  # planned again once the planner runs
        self.hw_report = self._hw_report(now)  # v0.4.8: says that nothing is planned
        if lower_configured(self.options):  # the lower zone shows its temperature and that nothing is planned
            t_low, sigma = lower_room(self.options, snap.lower)
            self.lower_report = {**self.lower_report, "effective_mode": str(Mode.OFF), "mode": str(self.lower_mode),
                                 "t_low": t_low, "sigma": sigma if t_low is not None else None, "setpoint": None,
                                 "guard_reason": str(Reason.MODE_OFF), "would_write": None, "plan": [],
                                 "trajectory": [], "health": str(snap.health().get("lower"))}  # fmt: skip
        return self._state(now, snap, ControlTier.IDLE, None, None, record, (), None, None, None)

    async def _plan_tick(
        self, now: int, snap: InputSnapshot, warnings: list[str], trigger: str
    ) -> PlannerState:
        rt = self.rt
        tier, inp, result, prices, comfort = ControlTier.HOLD, None, None, None, None
        price_now = None
        try:
            self._refresh_sources(now)
            self._daily(now)
            weather = self._weather(now, snap)
            t_in, sigma, ts_now, ts_kind = self._learning_step(now, snap, weather, warnings)
            prices = self._prices(now)
            self.econ.note_prices(prices.start, prices.total, prices.estimated)
            comfort = self._comfort(now, snap)
            price_now = self._price_at(prices, now)
            rt.sampler.note("price", now, price_now)
            inp = self._inputs(now, snap, weather, prices, comfort, t_in, sigma, ts_now, ts_kind)
            self._monitor(now, inp, ts_kind, snap)
            tier = self._tier(now, snap, inp, weather)
            result, tier = await self._result(now, tier, inp, warnings)
        except Exception as err:  # noqa: BLE001 - one failing step never fails the tick
            self._log_once("tick", f"Tick failed ({trigger}): {err!r}", exc=err)
            warnings.append("tick_error")
            if inp is not None and tier in (ControlTier.MPC, ControlTier.RULE):
                tier, result = ControlTier.RULE, plan(inp, ControlTier.RULE)
            elif tier != ControlTier.OVERRIDE:
                tier, result = ControlTier.HOLD, None
        decision, requested = self._guard(now, snap, tier, inp, result)
        written = None
        if self._stopped:  # unloaded during the solve: no write, no hot water, no lease
            record = self._record(now, tier, requested, None, decision, result, inp, snap, price_now)
            return self._state(
                now, snap, tier, result, decision, record, tuple(warnings), prices, comfort, inp
            )
        if self.mode == Mode.LIVE and decision.write and await rt.writer.async_apply(decision):
            written = decision.value
            rt.sampler.note("wrote", now, 1.0)
            if tier == ControlTier.IDLE:
                self._idle_written = True
        if tier != ControlTier.IDLE:
            self._idle_written = False
        if lower_configured(self.options) and not self._stopped:
            try:
                await self._lower_step(now, tier, inp, result)
            except Exception as err:  # noqa: BLE001 - the lower zone never stops the tick
                self._log_once("lower", f"Lower-zone step failed ({trigger}): {err!r}", exc=err)
                warnings.append("lower_error")
        if self.rt.heater_writer is not None and not self._stopped:
            try:
                await self._heater_step(now, snap, tier, inp, result)
            except Exception as err:  # noqa: BLE001 - the heater output never stops the tick
                self._log_once("heater", f"Heater max-power step failed ({trigger}): {err!r}", exc=err)
                warnings.append("heater_error")
        try:
            await self._bookkeeping(now, snap, decision, inp, result, prices)
        except Exception as err:  # noqa: BLE001 - bookkeeping never stops the tick (or trips the watchdog)
            self._log_once("bookkeeping", f"Tick bookkeeping failed ({trigger}): {err!r}", exc=err)
            warnings.append("bookkeeping_error")
        record = self._record(now, tier, requested, written, decision, result, inp, snap, price_now)
        self.records.append(record)
        if result is not None and tier == ControlTier.MPC:
            self._econ_planned(now, result)
        if result is not None:
            self.settle_log.observe(now, result.settle if tier == ControlTier.MPC else None)
        if (
            result is not None
            and result is not self.last_plan
            and tier in (ControlTier.MPC, ControlTier.RULE)
        ):
            self.last_plan = result
        return self._state(now, snap, tier, result, decision, record, tuple(warnings), prices, comfort, inp)

    async def _bookkeeping(self, now: int, snap: InputSnapshot, decision: WriteDecision, inp: PlanInputs | None,
                           result: PlanResult | None, prices: PriceSeries | None) -> None:  # fmt: skip
        """After the write: hot water, lease, peaks, savings and repair issues."""
        rt = self.rt
        hw_event = await rt.hw.async_tick(now, self.hw_exec_blocks(), self.hw_effective(), snap)
        if hw_event in ("started", "ended"):
            self.request_replan(f"hw_{hw_event}")
        await rt.writer.async_lease_beat(now, self._lease_extra())
        if rt.tariff.process(now):
            self.request_replan("peak")
        self._savings(now, inp, result, snap)
        self._sync_issues(now, snap, decision, prices, inp)

    # --- step 2: sources --------------------------------------------------------------------------------------

    @callback
    def _refresh_sources(self, now: int) -> None:
        """Refresh prices and weather in a background task (the Nord Pool tomorrow jitter must not block)."""
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._last_refresh = now
        self._refresh_task = self.rt.entry.async_create_background_task(
            self.hass, self.rt.async_refresh_sources(now), f"{DOMAIN} refresh {self.rt.entry.entry_id}"
        )

    @callback
    def _daily(self, now: int) -> None:
        """After HA started: tariff seed and base profile once per local day, nightly 2-day weather backfill."""
        rt, entry = self.rt, self.rt.entry
        if self._ha_started is None:
            return
        if rt.tariff.seed_due(now):
            entry.async_create_background_task(self.hass, rt.tariff.async_seed(now), f"{DOMAIN} tariff seed")
        day = local_parts(now, self.hass.config.time_zone)[3]
        if self._backfill_day is not None and day != self._backfill_day:
            entry.async_create_background_task(
                self.hass, rt.async_backfill(now, days=2), f"{DOMAIN} backfill"
            )
        self._backfill_day = day

    def _weather(self, now: int, snap: InputSnapshot) -> WeatherSeries | None:
        series = self.rt.weather.series()
        if series is None or not series.t_out:
            return None
        t_meas = snap.outdoor.value if snap.outdoor.health == Health.OK else None
        corrected, self.nowcast, _ = correct(series, now, t_meas, self._ghi_at(series, now), self.nowcast)
        return corrected

    @staticmethod
    def _ghi_at(w: WeatherSeries | None, ts: int) -> float:
        if w is None or not w.ghi:
            return 0.0
        i = (ts - w.start) // HOUR_S
        v = w.ghi[i] if 0 <= i < len(w.ghi) else math.nan
        return v if math.isfinite(v) else 0.0

    @staticmethod
    def _series_at(w: WeatherSeries | None, name: str, ts: int) -> float | None:
        if w is None or not w.t_out:
            return None
        v = interp_linear([w.start + i * HOUR_S for i in range(len(w.t_out))], getattr(w, name), [ts])[0]
        return v if math.isfinite(v) else None

    def _prices(self, now: int) -> PriceSeries:
        chain, tz = self.rt.chain, self.hass.config.time_zone
        primary, kind, fallback, fb_kind = chain.raw()
        forecast, fc_kind = chain.forecast()
        currency = self.options.get(CONF_NORDPOOL_CURRENCY) or self.hass.config.currency
        return build_series(primary, fallback, kind, fb_kind, price_model_from_options(self.options), tz, now,
                            self.price_history, int(self.options[CONF_HORIZON_H]), currency, self._workday_of,
                            forecast, fc_kind)  # fmt: skip

    @staticmethod
    def _price_at(prices: PriceSeries, ts: int) -> float | None:
        i = (ts - prices.start) // SLOT_S
        if 0 <= i < len(prices.total) and math.isfinite(prices.total[i]):
            return float(prices.total[i])
        return None

    def _workday_of(self, ts: int) -> bool:
        """Workday entity for today's date, else Mon–Fri."""
        tz = self.hass.config.time_zone
        _, weekday, _, ordinal = local_parts(ts, tz)
        snap = self._snap
        if snap is not None and snap.workday_today is not None and ordinal == local_parts(now_ts(), tz)[3]:
            return snap.workday_today
        return weekday < 5

    # --- step 3: learning -------------------------------------------------------------------------------------

    def _learning_step(self, now: int, snap: InputSnapshot, weather: WeatherSeries | None, warnings: list[str]
                       ) -> tuple[float | None, float, float | None, str]:  # fmt: skip
        """Close bins, filter outdoor, Ts_now, estimator predict; returns (t_in, σ, ts_now, kind)."""
        rt, model = self.rt, self.rt.learner.model
        rows = rt.sampler.close(now)
        rt.tariff.feed(rows)
        self._econ_rows(rows)
        self._recent_rows.extend(rows)
        rt.sampler.note("mode_live", now, 1.0 if self.mode == Mode.LIVE else 0.0)
        t_out = (
            snap.outdoor.value if snap.outdoor.health == Health.OK else self._series_at(weather, "t_out", now)
        )
        if t_out is not None:
            if self._tf is None or self._tf_ts is None:
                self._tf = t_out
            else:
                dt_h = max(0.0, (now - self._tf_ts) / HOUR_S)
                tau = model.curve.tau_f_h
                self._tf += (1.0 - math.exp(-dt_h / tau) if tau > 0 else 1.0) * (t_out - self._tf)
            self._tf_ts = now
        ts_now, kind = self._supply_now(now, snap, model, warnings)
        for reading in snap.indoor:
            if reading.health == Health.OK and reading.entity_id and reading.age_s is not None:
                rt.estimator.touch(reading.entity_id, int(now - reading.age_s))
        hw = 1.0 if snap.hw_active else 0.0
        if snap.hw_active is None:
            hw = model.hw_profile[local_parts(now, self.hass.config.time_zone)[0] // 60]
        t_low = self._lower_learning(now, snap, model, ts_now, hw, t_out)
        drv = StepDrivers(
            t_out=math.nan if t_out is None else t_out,
            ts=math.nan if ts_now is None else ts_now,
            ghi=self._ghi_at(weather, now),
            wind=self._series_at(weather, "wind", now) or 0.0,
            t_adj=snap.adjacent.value
            if snap.adjacent.health == Health.OK
            else (t_low if t_low is not None else math.nan),
            hw=hw,
            local_hour=local_parts(now, self.hass.config.time_zone)[0] // 60,
            heater_on=snap.aux.health == Health.OK and (snap.aux.value or 0.0) > d.HEATER_ON_AUX_KW,
        )
        rt.estimator.predict(now, lambda _t: drv, model)
        self._forecast_errors(now, snap, weather)
        if snap.supply.value is not None and abs(snap.supply.value - model.curve.ts_min) <= IDLE_CLAMP_K:
            self._ts_min_since = self._ts_min_since or now
        else:
            self._ts_min_since = None
        t_in, sigma = rt.estimator.zone()
        return t_in, sigma, ts_now, kind

    def _lower_learning(self, now: int, snap: InputSnapshot, model: ModelFit, ts_now: float | None, hw: float,
                        t_out: float | None) -> float | None:  # fmt: skip
        """v0.4: lower-zone columns for the fits and the slab tracker; returns T_low (None without one)."""
        if not lower_configured(self.options):
            return None
        rt, o = self.rt, self.options
        t_low, _ = lower_room(o, snap.lower)
        floor = floor_mean(snap.floor)
        g = loop_g(o, snap)
        sp = None
        lw = rt.lower_writer
        if lw is not None and lw.mode == Mode.LIVE:  # only a setpoint the thermostats really follow
            sp = lw.current()
        for col, value in (("t_low", t_low), ("t_floor", floor), ("g_low", g), ("sp_low", sp)):
            rt.sampler.note(col, now, value)
        p = model.lower or zones.prior(open_share(o))
        t_up, _ = rt.estimator.zone()
        g_track = g if g is not None else float(zones.thermostat(sp if sp is not None else self._lower_target(),
                                                                 t_low if t_low is not None else 0.0, p))  # fmt: skip
        self.slab.update(now, t_low, floor, ts_now, g_track, hw, p, t_out, t_up)
        return t_low

    def _supply_now(self, now: int, snap: InputSnapshot, model: ModelFit, warnings: list[str]
                    ) -> tuple[float | None, str]:  # fmt: skip
        """Ts_now by supply_kind, extrapolated ≤ 6 h when stale, else None (`supply_unknown`)."""
        kind = self.options.get(CONF_SUPPLY_KIND) or "calculated"
        value = None
        if snap.supply.health == Health.OK:
            if kind == "calculated":
                value = snap.supply.value
            else:
                heating = [r["ts_meas"] for r in self._recent_rows
                           if math.isfinite(r.get("ts_meas", math.nan)) and not r.get("hw", 0.0) >= 0.5]  # fmt: skip
                value = sum(heating) / len(heating) if heating else None
        if value is not None:
            self._ts_last = (value, now, self._tf if self._tf is not None else math.nan)
            return value, kind
        if self._ts_last is not None and now - self._ts_last[1] <= d.SUPPLY_EXTRAPOLATE_H * HOUR_S:
            last, _, tf_then = self._ts_last
            shift = (
                model.curve.s * (tf_then - self._tf) if self._tf is not None and math.isfinite(tf_then) else 0
            )
            return last + shift, kind
        if snap.supply.health != Health.NOT_CONFIGURED:
            warnings.append("supply_unknown")
        return None, "none"

    def _forecast_errors(self, now: int, snap: InputSnapshot, weather: WeatherSeries | None) -> None:
        """Hourly: record the forecast for leads 1/6/12/24 h; observe against fresh night-time measurements."""
        if weather is None:
            return
        hour = now // HOUR_S
        if hour != self._fc_hour:
            self._fc_hour = hour
            for lead in FC_LEADS_S:
                if (v := self._series_at(weather, "t_out", now + lead)) is not None:
                    self.fc_err.record(now, now + lead, v)
        fresh = snap.outdoor.health == Health.OK and (snap.outdoor.age_s or 0) < d.NOWCAST_FRESH_S
        if fresh and snap.outdoor.value is not None and self._ghi_at(weather, now) < d.NOWCAST_GHI_MAX:
            self.fc_err.observe(now, snap.outdoor.value)
        # v0.4.4: verify the provider's own forecast (not the nowcast-corrected one) at all hours
        raw = self.rt.weather.series()
        if raw is not None and raw.t_out:
            self.fc_verify.issue(now, lambda ts: self._series_at(raw, "t_out", ts))
        self.fc_verify.measure(now, snap.outdoor.value if fresh else None)

    def forecast_report(self) -> dict[str, Any]:
        """v0.4.4: the weather source, its last fetch and the outdoor forecast's MAE / bias per lead (7 days)."""
        series = self.rt.weather.series()
        return {
            "source": series.source if series is not None else None,
            "fetched_at": series.fetched_at if series is not None else None,
            "leads": self.fc_verify.stats(),
        }

    def _monitor(self, now: int, inp: PlanInputs, ts_kind: str, snap: InputSnapshot) -> None:
        """Learner monitors: supply residual, estimator divergence, comfort brake."""
        lrn, model = self.rt.learner, inp.model
        ts_meas = inp.ts_now if ts_kind == "calculated" and snap.supply.health == Health.OK else None
        ts_pred = None
        if inp.t_out_f_now is not None and math.isfinite(inp.offset_now):
            ts_pred = float(absolute(model.curve, inp.t_out_f_now, inp.offset_now))
        innovation = None
        last = self.rt.estimator.last_innovation
        if last is not None and self._last_done is not None and last[0] > self._last_done:
            innovation = last[1]
        lower = inp.comfort.lower[0] if inp.comfort.lower else None
        predicted_below = False
        if self.last_plan is not None and lower is not None:
            ahead = [t for end, t in self.last_plan.trajectory if end >= now]
            predicted_below = bool(ahead) and ahead[0] < lower
        t_in = inp.t_in if math.isfinite(inp.t_in) else None
        lrn.monitor_tick(
            now, ts_meas, ts_pred, innovation, t_in=t_in, lower=lower, predicted_below=predicted_below
        )

    # --- step 4: plan inputs ----------------------------------------------------------------------------------

    def _comfort_settings(self) -> ComfortSettings:
        s, o = self.settings, self.options
        return ComfortSettings(
            day_target=float(s[SETTING_COMFORT_TARGET]),
            band_below=float(o[CONF_BAND_BELOW]),
            band_above=float(o[CONF_BAND_ABOVE]),
            comfort_min=float(s[SETTING_COMFORT_MIN]),
            quiet_enabled=bool(s[SETTING_NIGHT_QUIET]),
            night_enabled=bool(s[SETTING_QUIET_NIGHT]),
            quiet_start_min=_minutes(s[SETTING_QUIET_START], d.QUIET_START_MIN),
            quiet_end_weekday_min=_minutes(s[SETTING_QUIET_END_WEEKDAY], d.QUIET_END_WEEKDAY_MIN),
            quiet_end_weekend_min=_minutes(s[SETTING_QUIET_END_WEEKEND], d.QUIET_END_WEEKEND_MIN),
            quiet_setback=float(s[SETTING_QUIET_SETBACK]),
            quiet_floor=float(s[SETTING_QUIET_FLOOR]),
            morning_ramp_h=float(o[CONF_MORNING_RAMP_H]),
            early_start_earliest_min=_minutes(o[CONF_EARLY_START_EARLIEST], d.EARLY_START_EARLIEST_MIN),
        )

    def _n_slots(self) -> int:
        return int(self.options[CONF_HORIZON_H]) * HOUR_S // SLOT_S

    def _comfort(self, now: int, snap: InputSnapshot) -> ComfortSchedule:
        return build_schedule(align_down(now), self._n_slots(), self.hass.config.time_zone,
                              self._comfort_settings(), snap.early_start, self._workday_of)  # fmt: skip

    def _settings(self, snap: InputSnapshot, model: ModelFit) -> PlannerSettings:
        o, s = self.options, self.settings
        max_auth = int(s[SETTING_MAX_AUTHORITY])
        return PlannerSettings(
            offset_min=max(int(o[CONF_OFFSET_MIN]), _bound(snap.output_min, math.ceil)),
            offset_max=min(int(o[CONF_OFFSET_MAX]), _bound(snap.output_max, math.floor)),
            offset_step=snap.output_step,
            fallback_offset=int(o[CONF_FALLBACK_OFFSET]),
            authority=authority(model.trust, max_auth),
            max_authority=max_auth,
            up_per_block=d.UP_PER_BLOCK,
            down_per_block=d.DOWN_PER_BLOCK,
            switch_cost=float(o[CONF_SWITCH_COST_KWH]),
            switch_cost_per_step=float(o[CONF_SWITCH_COST_PER_STEP_KWH]),
            flex_scale=2.0 ** ((50.0 - float(s[SETTING_FLEXIBILITY])) / 25.0),
            horizon_h=int(o[CONF_HORIZON_H]),
            fine_zone_h=float(o[CONF_FINE_ZONE_H]),
            fine_block_min=int(o[CONF_FINE_BLOCK_MIN]),
            max_supply_c=float(o[CONF_MAX_SUPPLY_C]),
            quiet_no_boost=bool(s[SETTING_QUIET_NO_BOOST]),
            robust_check=bool(o[CONF_ROBUST_CHECK]),
            dm_margin=d.DM_PLAN_MARGIN,
        )

    def _limits(self) -> WriteLimits:
        o = self.options
        return WriteLimits(
            min_interval_s=int(float(o[CONF_MIN_WRITE_INTERVAL_MIN]) * 60),
            emergency_interval_s=d.EMERGENCY_INTERVAL_S,
            up_per_write=int(o[CONF_UP_PER_WRITE]),
            down_per_write=int(o[CONF_DOWN_PER_WRITE]),
            daily_budget=int(o[CONF_DAILY_WRITE_BUDGET]),
            startup_grace_s=d.STARTUP_GRACE_S,
            external_hold_s=int(float(o[CONF_EXTERNAL_HOLD_MIN]) * 60),
            user_hold_s=int(float(o[CONF_USER_HOLD_MIN]) * 60),
        )

    def _inputs(self, now: int, snap: InputSnapshot, weather: WeatherSeries | None, prices: PriceSeries,
                comfort: ComfortSchedule, t_in: float | None, sigma: float, ts_now: float | None, ts_kind: str
                ) -> PlanInputs:  # fmt: skip
        rt, tz = self.rt, self.hass.config.time_zone
        model = self._planning_model()
        settings = self._settings(snap, model)
        n = self._n_slots()
        slot0 = align_down(now)
        horizon_end = slot0 + n * SLOT_S + HOUR_S
        t_meas = snap.outdoor.value if snap.outdoor.health == Health.OK else None
        if weather is None:
            weather = WeatherSeries(align_down(now, HOUR_S), (), (), (), (), True, "none", 0)
        weather = extend_persistence(weather, horizon_end, t_meas if not weather.t_out else None)
        slot_starts = [slot0 + i * SLOT_S for i in range(n)]
        tariff = None
        if rt.tariff.enabled and self.settings.get(SETTING_TARIFF_ACTIVE, True):
            tariff = rt.tariff.context(slot_starts, now)
        known = [v for v, est in zip(prices.total, prices.estimated, strict=True) if not est]
        ref = p_ref(self.price_history, now, known)
        self._learn_hw(now)
        self._plan_hw(now, prices, comfort, tariff, ref, snap, ts_now)
        natural = tuple(model.hw_profile[local_parts(s, tz)[0] // 60] for s in slot_starts)
        hw_share = self._hw_share(slot_starts, natural)
        sim_rmse = model.metrics.rmse_dz if model.metrics is not None else 0.0
        prev, prev_bases = (), ()
        if self.last_plan is not None and self.last_plan.tier == ControlTier.MPC:
            prev = tuple((s, b.offset) for b in self.last_plan.blocks for s in range(b.start, b.end, SLOT_S))
            prev_bases = tuple(
                (s, b.base_offset) for b in self.last_plan.blocks for s in range(b.start, b.end, SLOT_S)
            )
        current = snap.output.value
        minute = local_parts(now, tz)[0] % 60
        lower = None
        if lower_configured(self.options):
            lw = rt.lower_writer
            lower = build_inputs(
                self.options, snap, self._lower_target(), model.lower, self.slab,
                lw.current() if lw is not None else None,
                lw.last_write[0] if lw is not None and lw.last_write else None,
                lw.write_times(now) if lw is not None else (), lower_prev(self.last_plan),
                effective_mode(self.lower_mode, self.mode),
            )  # fmt: skip
        t_adj = snap.adjacent.value if snap.adjacent.health == Health.OK else None
        if t_adj is None and lower is not None and math.isfinite(lower.t_low):
            t_adj = lower.t_low  # the lower zone is the upper zone's neighbour (adjacent-zone fallback too)
        self._lower_inp = lower
        caps_hint = self.last_plan.caps if self.last_plan is not None and minute >= 15 else None
        return PlanInputs(
            now=now, tz=tz, deadline_s=d.SOLVE_DEADLINE_S,
            t_in=math.nan if t_in is None else t_in, t_in_sigma=sigma,
            t_out_meas=t_meas, ts_now=ts_now, ts_now_kind=ts_kind,  # type: ignore[arg-type]
            offset_now=float(current) if current is not None else float(settings.fallback_offset),
            t_out_f_now=self._tf,
            dm_now=snap.dm.value if snap.dm.health == Health.OK else None,
            heater_kw_now=snap.aux.value if snap.aux.health == Health.OK else None,
            hw_now=snap.hw_active is True,
            t_adj_now=t_adj,
            prices=prices, weather=weather, comfort=comfort, model=model, settings=settings,
            hw_share=hw_share, hw_blocks=self.hw_blocks, tariff=tariff,
            # likely hot water beyond its natural expectation; a planned boost lowers `hw_share` and so the peak
            peak_extra_kw=peak_extra_kw(self.hw_pattern, slot_starts, tz, natural) if tariff else (),
            lead_margin=lead_margins(n, self.fc_err.sigma, sim_rmse if math.isfinite(sim_rmse) else 0.0),
            p_ref=ref, prev_plan_offsets=prev, caps_hint=caps_hint or None, prev_plan_bases=prev_bases,
            lower=lower, max_freq_now=self._max_freq_share(snap, model),
            heater=self._heater_inputs(snap, tariff, slot_starts, now), freq_share_now=self._freq_share(snap),
            recent_writes=rt.writer.recent_writes(now, SETTLE_LOOKBACK_S),
        )  # fmt: skip

    def _planning_model(self) -> ModelFit:
        """The learned model with the estimator's online disturbance d in place of the nightly fit's d.

        The estimator corrects d from every indoor report (clipped to the fit's d ± EST_D_CLIP), so planning
        with it adds integral action: a persistent model error that leaves the house too warm or too cold
        moves the base until the estimate matches the reports, instead of waiting for the next fit.
        """
        model = self.rt.learner.model
        per_step = float(self.options.get(CONF_HEATER_DM_PER_STEP) or d.HEATER_DM_PER_STEP)
        if per_step != model.dm.dm_per_step:  # v0.4.2: the pump's DM per heater step (an option)
            model = replace(model, dm=replace(model.dm, dm_per_step=per_step))
        d_est = self.rt.estimator.state.d
        if not math.isfinite(d_est):
            return model
        d_fit = model.house.d
        d_used = min(d_fit + d.EST_D_CLIP, max(d_fit - d.EST_D_CLIP, d_est))
        return replace(model, house=replace(model.house, d=d_used))

    def _hw_tank(self) -> HwTank:
        o = self.options
        return HwTank(
            kwh_per_k=tank_kwh_per_k(float(o[CONF_HW_TANK_L])),
            normal_start_c=float(o[CONF_HW_NORMAL_START_C]),
            normal_stop_c=float(o[CONF_HW_NORMAL_STOP_C]),
            lux_stop_c=float(o[CONF_HW_LUX_STOP_C]),
            big_c=float(o[CONF_HW_BIG_DRAW_C]),
        )

    def _learn_hw(self, now: int) -> None:
        """Hourly: the hot-water draw pattern from the training bins (needs the hot-water priority input)."""
        if not self.options.get(CONF_HW_ACTIVE_ENTITY):
            self.hw_pattern = None
            return
        hour = now // HOUR_S
        if self._hw_learned == hour:
            return
        self._hw_learned = hour
        bins = self.rt.buf.arrays(since=now - 22 * 86400)
        try:
            pattern = learn_pattern(bins, self.hass.config.time_zone, self._hw_tank(),
                                    self.rt.learner.model.elec.p_hw)  # fmt: skip
        except (ValueError, IndexError, KeyError) as err:
            self._log_once("hw_learn", f"Hot-water learning failed: {err!r}")
            return
        if len(bins.t):  # too little recent data expires a stored pattern; an empty buffer (startup) keeps it
            self.hw_pattern = pattern

    def _hw_share(self, slot_starts: list[int], natural: tuple[float, ...]) -> tuple[float, ...]:
        """Natural hot-water share per slot, less what planned (executed) boosts cover."""
        share = list(natural)
        plan_, slot0 = self.hw_plan, self._hw_plan_slot0
        if plan_ is not None and slot0 is not None and self.hw_pattern is not None and self.hw_blocks:
            red = share_reduction(plan_, self.hw_pattern)
            for i, s in enumerate(slot_starts):
                j = (s - slot0) // SLOT_S
                if 0 <= j < len(red):
                    share[i] = max(0.0, share[i] - red[j])
        return tuple(share)

    def _plan_hw(self, now: int, prices: PriceSeries, comfort: ComfortSchedule, tariff: TariffContext | None,
                 ref: float, snap: InputSnapshot, ts_now: float | None) -> None:  # fmt: skip
        """Select hot-water boosts at most once per hour and whenever the known prices change.

        v0.4.8, by the hot-water control select: off plans nothing (the pattern is still learned); shadow
        computes and reports the plan, its boosts are only logged as would-boosts (`hw_would_blocks`); live
        runs them (`hw_blocks`, also what the heating plan sees). With a learned draw pattern the plan is the
        pre-charge plan (core.hwmodel); without one (too little data) the v0.2 cheapest-window selection.
        """
        o = self.options
        enabled = self.hw_mode == Mode.LIVE and bool(o.get(CONF_HW_OUTPUT_ENTITY))
        key = (now // HOUR_S, prices.known_until)
        if self._hw_planned == key:
            return
        self._hw_planned = key
        if self.hw_mode == Mode.OFF:
            self.hw_plan, self.hw_blocks, self.hw_would_blocks = None, (), ()
            self.hw_report = self._hw_report(now)
            return
        current = self.hw_blocks if enabled else self.hw_would_blocks
        tz = self.hass.config.time_zone
        temp = snap.hw_temp.value if snap.hw_temp.health == Health.OK else None
        avoid = ("day",) if o.get(CONF_HW_AVOID_TARIFF_DAY) else ()
        start_below = float(o[CONF_HW_START_BELOW_C]) if o.get(CONF_HW_TEMP_ENTITY) else None
        if self.hw_pattern is not None:
            settings = HwPlanSettings(
                duration_min=int(o[CONF_HW_DURATION_MIN]),
                max_per_day=int(o[CONF_HW_MAX_PER_DAY]),
                min_gap_h=float(o[CONF_HW_MIN_GAP_H]),
                min_spread_rel=float(o[CONF_HW_MIN_SPREAD_PCT]) / 100.0,
                respect_quiet=bool(o[CONF_HW_RESPECT_QUIET]),
                avoid_tariff_groups=avoid,
                start_below_c=start_below,
            )
            model = self.rt.learner.model
            dm_now = snap.dm.value if snap.dm.health == Health.OK else None
            try:
                self.hw_plan = plan_precharge(
                    self.hw_pattern, self._hw_tank(), prices, comfort, tariff, tz, settings,
                    self.rt.hw.last_boost_ts, current, ref, now, temp, dm_now,
                    model.dm, ts_now,
                )  # fmt: skip
                self._hw_plan_slot0 = align_down(now)
            except (ValueError, IndexError, KeyError, ZeroDivisionError) as err:
                self._log_once("hw_plan", f"Hot-water planning failed: {err!r}")
                self.hw_plan = None
        else:
            self.hw_plan = None
        self.hw_report = self._hw_report(now)
        if self.hw_plan is not None:
            self._set_hw_blocks(enabled, self.hw_plan.blocks)
            return
        if not o.get(CONF_HW_OUTPUT_ENTITY):  # v0.2 selection: only with an output to boost on
            self._set_hw_blocks(enabled, ())
            return
        settings_v2 = HwSettings(
            enabled=True,
            duration_min=int(o[CONF_HW_DURATION_MIN]),
            kwh=float(o[CONF_HW_KWH]),
            max_per_day=int(o[CONF_HW_MAX_PER_DAY]),
            min_gap_h=float(o[CONF_HW_MIN_GAP_H]),
            min_spread_rel=float(o[CONF_HW_MIN_SPREAD_PCT]) / 100.0,
            respect_quiet=bool(o[CONF_HW_RESPECT_QUIET]),
            avoid_tariff_groups=avoid,
            start_below_c=start_below,
        )
        self._set_hw_blocks(enabled, plan_boosts(prices, comfort, tariff, tz, settings_v2,
                                                 self.rt.hw.last_boost_ts, current, ref, now))  # fmt: skip

    def _set_hw_blocks(self, live: bool, blocks: tuple[HwBlock, ...]) -> None:
        self.hw_blocks, self.hw_would_blocks = (tuple(blocks), ()) if live else ((), tuple(blocks))

    def hw_exec_blocks(self) -> tuple[HwBlock, ...]:
        """The boosts the executor runs (live) or logs as would-boosts (shadow)."""
        return self.hw_blocks if self.hw_mode == Mode.LIVE else self.hw_would_blocks

    def _hw_report(self, now: int) -> dict[str, Any]:
        """What the hot-water plan would do (shadow) and what it learned, for the hot-water plan sensor."""
        pat = self.hw_pattern
        if not self.options.get(CONF_HW_ACTIVE_ENTITY):
            return {}
        tz = self.hass.config.time_zone
        today = datetime.fromtimestamp(now, zone(tz)).date()
        p_big = (
            (big_draw_probability(pat, today, tz), big_draw_probability(pat, today + timedelta(days=1), tz))
            if pat is not None
            else (None, None)
        )
        report = hw_plan_report(self.hass.config.language, pat, self.hw_plan, self.hw_mode, self.hw_effective(),
                                p_big, bool(self.settings.get(SETTING_HW_BOOST_ENABLED)))  # fmt: skip
        hw = self.rt.hw
        last = hw.would_boosts[-1] if hw.would_boosts else None
        # v0.4.8, as the heater's would_writes_24h: what shadow would have switched
        report["would_boosts_24h"] = hw.would_boosts_24h(now)
        report["last_would_boost"] = dt_util.utc_from_timestamp(last).isoformat() if last else None
        return report

    # --- step 5: tier and plan --------------------------------------------------------------------------------

    def _tier(
        self, now: int, snap: InputSnapshot, inp: PlanInputs, weather: WeatherSeries | None
    ) -> ControlTier:
        """Degradation ladder."""
        if self.override is not None:
            if self.override[1] > now:
                return ControlTier.OVERRIDE
            self.override = None
        if self._idle(now, inp):
            return ControlTier.IDLE
        indoor_known = math.isfinite(inp.t_in)
        weather_ok = (
            weather is not None and now - weather.fetched_at <= WEATHER_STALE_S + d.WX_PERSIST_MAX_H * HOUR_S
        )
        mpc = (
            indoor_known
            and inp.t_in_sigma <= INDOOR_MPC_SIGMA
            and inp.prices.known_until - now >= d.PRICE_MIN_KNOWN_H * HOUR_S
            and weather_ok
            and snap.output.health == Health.OK
            and math.isfinite(snap.output_min)
            and math.isfinite(snap.output_max)
            and not self.rt.writer.not_confirming
        )
        if mpc:
            return ControlTier.MPC
        outdoor_known = inp.t_out_meas is not None or weather_ok  # a days-old cached forecast is not known
        if (indoor_known and inp.t_in_sigma <= INDOOR_RULE_SIGMA) or outdoor_known:
            return ControlTier.RULE
        return ControlTier.HOLD

    def _idle(self, now: int, inp: PlanInputs) -> bool:
        """24 h mean forecast above summer_idle_temp and the supply at ts_min for 6 h."""
        if self._ts_min_since is None or now - self._ts_min_since < IDLE_SUPPLY_H * HOUR_S:
            return False
        w = inp.weather
        temps = [v for i, v in enumerate(w.t_out) if now <= w.start + i * HOUR_S < now + 24 * HOUR_S]
        temps = [v for v in temps if math.isfinite(v)]
        return bool(temps) and sum(temps) / len(temps) > float(self.options[CONF_SUMMER_IDLE_TEMP])

    async def _result(self, now: int, tier: ControlTier, inp: PlanInputs, warnings: list[str]
                      ) -> tuple[PlanResult | None, ControlTier]:  # fmt: skip
        if tier == ControlTier.RULE:
            return plan(inp, ControlTier.RULE), tier
        if tier != ControlTier.MPC:
            return None, tier
        result = await self._async_solve(now, inp, warnings)
        if result is not None:
            self.timing.append(result.solve_ms)
            return result, tier
        last = self.last_plan
        reusable = last is not None and last.tier == ControlTier.MPC and now - last.created < PLAN_REUSE_S
        if reusable and any(b.start <= now < b.end for b in last.blocks):
            warnings.append("plan_reused")
            return last, tier
        return plan(inp, ControlTier.RULE), ControlTier.RULE

    async def _async_solve(self, now: int, inp: PlanInputs, warnings: list[str]) -> PlanResult | None:
        """MPC solve in the executor; never two at once. None when busy, timed out or abandoned."""
        if self._solve is not None:
            warnings.append("solve_busy")
            return None
        self._gen += 1
        gen = self._gen
        fut = self.hass.async_add_executor_job(plan, inp, ControlTier.MPC)
        self._solve = (fut, now, gen)
        try:
            result = await asyncio.wait_for(asyncio.shield(fut), self.solve_timeout_s)
        except TimeoutError:
            warnings.append("solve_timeout")
            fut.add_done_callback(partial(self._late_result, gen))
            return None
        if self._solve is not None and self._solve[2] == gen:
            self._solve = None
        return result if gen == self._gen else None

    @callback
    def _late_result(self, gen: int, fut: asyncio.Future) -> None:
        """A timed-out solve finished: adopt it as the last plan unless it was abandoned (generation)."""
        if self._solve is not None and self._solve[2] == gen:
            self._solve = None
        if gen != self._gen or fut.cancelled() or fut.exception() is not None:
            return
        self.last_plan = fut.result()

    async def _release_orphans(self) -> None:
        """Setpoint entities the planner wrote but that are no longer configured (lower zone or output removed):
        back to the fallback once, if they still hold the planner's value."""
        orphans, self._lower_orphans = self._lower_orphans, {}
        tmp = LowerSetpointWriter(self.hass, list(orphans), self.options, self.async_save_now)
        tmp.restore({"values": orphans})
        if await tmp.async_release(self._lower_target()):
            _LOGGER.info("Released no longer configured floor-heating setpoints %s", list(orphans))
        self.async_schedule_save()

    async def _lower_step(self, now: int, tier: ControlTier, inp: PlanInputs | None,
                          result: PlanResult | None) -> None:  # fmt: skip
        """v0.4: the floor-heating setpoint: guard, write (live) and the report for the entities."""
        lw = self.rt.lower_writer
        mode = effective_mode(self.lower_mode, self.mode)
        if lw is not None:
            lw.mode = mode
        lz = inp.lower if inp is not None else self._lower_inp
        plan_ = result.lower if result is not None else None
        currents = lw.currents() if lw is not None else ()
        dec = lower_decide(
            now, mode, tier, plan_, lz, currents, len(lw.write_times(now)) if lw is not None else 0,
            lw.last_write[0] if lw is not None and lw.last_write else None,
            lw.hold_until if lw is not None else None, self._ready_since(),
        )  # fmt: skip
        written = None
        live = lw is not None and mode == Mode.LIVE and dec.write and dec.value is not None
        if live and lw is not None and dec.value is not None and await lw.async_write(dec.value, dec.reason):
            written = dec.value
        model = self.rt.learner.model.lower
        t_low = lz.t_low if lz is not None and math.isfinite(lz.t_low) else None
        self.lower_report = {
            "mode": str(self.lower_mode), "effective_mode": str(mode),
            "setpoint": plan_.setpoint if plan_ is not None else None,
            "reason": str(plan_.reason) if plan_ is not None else None,
            "explanation": lower_explanation(self.hass.config.language, plan_),
            "guard_reason": str(dec.reason), "would_write": dec.value if mode == Mode.SHADOW else None,
            "written": written, "current": lw.current() if lw is not None else None,
            "last_write": list(lw.last_write) if lw is not None and lw.last_write else None,
            "hold_until": lw.hold_until if lw is not None else None,
            "writes_24h": len(lw.write_times(now)) if lw is not None else 0,
            "t_low": t_low, "sigma": lz.t_low_sigma if lz is not None and t_low is not None else None,
            "t_slab": lz.t_slab if lz is not None else None, "g": lz.g_now if lz is not None else None,
            "target": self._lower_target(), "joint": bool(plan_.joint) if plan_ is not None else False,
            "identified": bool(model.identified) if model is not None else False,
            "trust": model.trust.name.lower() if model is not None else "none",
            **self._lower_fit_status(model),
            "plan": [[s, e, sp] for s, e, sp in plan_.blocks] if plan_ is not None else [],
            "trajectory": list(plan_.trajectory) if plan_ is not None else [],
            "kwh_heat_24h": plan_.kwh_heat_24h if plan_ is not None else None,
            "health": str(self._snap.health().get("lower")) if self._snap is not None else None,
        }  # fmt: skip

    def _lower_fit_status(self, model: LowerZoneParams | None) -> dict[str, Any]:
        """v0.4.7: which lower-zone fit is in use, honestly: `fit` fresh (identified last night), kept (an
        older identified fit: last night's failed, `fit_reasons` says why) or prior; `fitted_at` when the fit
        in use was identified (None for one stored before v0.4.7) and its radiator heat per K `kappa`."""
        reports = self.rt.learner.reports
        last = (reports[-1].get("lower") or {}) if reports else {}
        identified = model is not None and model.identified
        fit = last.get("fit") or ("identified" if identified else "prior")
        if fit != "prior" and not identified:
            fit = "prior"  # the trust hysteresis or a reset dropped it
        at = model.fitted_at if model is not None and model.fitted_at else None
        kappa = model.kappa if identified and model is not None and math.isfinite(model.kappa) else None
        return {
            "fit": fit, "fitted_at": dt_util.utc_from_timestamp(at).isoformat() if at else None,
            "kappa": round(kappa, 4) if kappa is not None else None,
            "fit_reasons": list(last.get("reasons") or []),
        }  # fmt: skip

    # --- v0.4.2: the heater max-power output ---------------------------------------------------------------

    @staticmethod
    def _max_freq_share(snap: InputSnapshot, model: ModelFit) -> float | None:
        """The live max frequency as a share of the learned reference (None without either)."""
        ref = model.elec.max_freq_ref
        value = snap.max_freq.value if snap.max_freq.health == Health.OK else None
        if value is None or not math.isfinite(ref) or ref <= 0:
            return None
        return float(value) / ref

    @staticmethod
    def _freq_share(snap: InputSnapshot) -> float | None:
        """v0.4.5: the compressor's running frequency / its current max frequency (None without either)."""
        if snap.freq.health != Health.OK or snap.max_freq.health != Health.OK:
            return None
        f, f_max = snap.freq.value, snap.max_freq.value
        if f is None or f_max is None or f_max <= 0:
            return None
        return float(f) / float(f_max)

    def _heater_threshold(self, tariff: TariffContext | None, slot_starts: list[int]) -> tuple[float, tuple]:
        """(threshold kW, per-slot thresholds): the "Effekttak" setting, else this month's peak of each slot's
        tariff group (its free level / weight); unlimited without either."""
        value = self.settings.get(SETTING_HEATER_THRESHOLD)
        if value is not None and float(value) > 0:  # 0 / unset: this month's peak
            return float(value), ()
        if tariff is None:
            return math.inf, ()
        per = []
        for i in range(len(slot_starts)):
            g = tariff.group_of_slot[i] if i < len(tariff.group_of_slot) else None
            w = tariff.weight.get(g, 1.0) if g is not None else 1.0
            per.append(tariff.free_cap[g] / w if g in tariff.free_cap and w > 0 else math.inf)
        finite = [v for v in per if math.isfinite(v)]
        return (min(finite) if finite else math.inf), tuple(per)

    def _heater_inputs(self, snap: InputSnapshot, tariff: TariffContext | None, slot_starts: list[int],
                       now: int) -> HeaterInputs | None:  # fmt: skip
        hw = self.rt.heater_writer
        if hw is None:
            return None
        nominal = hw.nominal()
        if nominal is None:
            return None
        lo, _, step_attr = hw.entity_range()
        step = float(self.options.get(CONF_HEATER_STEP_KW) or step_attr or d.HEATER_CAP_STEP_KW)
        thr, per = self._heater_threshold(tariff, slot_starts)
        mode = effective_mode(self.heater_mode, self.mode)
        f_min, night, fixed = self._heater_policy()
        rule: dict[str, Any] = {}
        if (
            f_min is not None or night or fixed is not None
        ) and self.rt.tariff.spec is not None:  # v0.4.3 policy
            groups, peaks = self._slot_groups(tariff, slot_starts)
            rule = {
                "allowance_min_kw": f_min, "night_uncapped": night, "ceiling_kw": self._heater_ceiling(),
                "day_fixed_kw": fixed,  # v0.4.6: replaces the allowance in the day group
                "groups": groups, "group_peaks": peaks,
                "house_kw": self.rt.tariff.house_slots(slot_starts, now),
            }  # fmt: skip
        return HeaterInputs(
            nominal_kw=nominal, step_kw=step, min_kw=max(0.0, lo or 0.0), current_kw=hw.current(),
            threshold_kw=thr, plan_caps=mode == Mode.LIVE, thresholds=per, **rule,
        )  # fmt: skip

    def _heater_policy(self) -> tuple[float | None, bool, float | None]:
        """v0.4.3: (F_min kW or None, no cap in the night group); v0.4.6: the fixed daytime cap (kW or None)."""
        raw = self.options.get(CONF_HEATER_ALLOWANCE_MIN_KW)
        f_min = float(raw) if raw not in (None, "") else None
        raw = self.options.get(CONF_HEATER_DAY_FIXED_KW)
        fixed = max(0.0, float(raw)) if raw not in (None, "") else None
        return f_min, bool(self.options.get(CONF_HEATER_NIGHT_UNCAPPED)), fixed

    def heater_fixed_inactive(self) -> str | None:
        """v0.4.6: why the fixed daytime cap is set but not applied ("no_tariff": no power tariff to take the day
        group from), else None."""
        if self.rt.heater_writer is None or self._heater_policy()[2] is None:
            return None
        return "no_tariff" if self.rt.tariff.spec is None else None

    def _heater_ceiling(self) -> float | None:
        """The "Effekttak" number when > 0 (a hard property ceiling), else None."""
        value = self.settings.get(SETTING_HEATER_THRESHOLD)
        return float(value) if value is not None and float(value) > 0 else None

    def _slot_groups(self, tariff: TariffContext | None, slot_starts: list[int]
                     ) -> tuple[tuple[str | None, ...], tuple[float, ...]]:  # fmt: skip
        """v0.4.3: per slot the tariff group ("day" / "night") and this month's peak of it (kW; NaN while the
        group has no data). The peak is the group's free level, as core.tariff.free_cap."""
        spec, tz = self.rt.tariff.spec, self.hass.config.time_zone
        groups: list[str | None] = []
        peaks: list[float] = []
        for i, ts in enumerate(slot_starts):
            g = group_for(ts, tz, spec) if spec is not None else None
            groups.append(g.name if g is not None else None)
            name = tariff.group_of_slot[i] if tariff is not None and i < len(tariff.group_of_slot) else None
            w = tariff.weight.get(name, 1.0) if tariff is not None and name is not None else 1.0
            ok = tariff is not None and name in tariff.free_cap and w > 0 and base_group(name) == groups[-1]
            peaks.append(tariff.free_cap[name] / w if ok else math.nan)  # type: ignore[index,union-attr]
        return tuple(groups), tuple(peaks)

    def _tariff_now(self, now: int) -> TariffContext | None:
        """The tariff context for the current slot (the reactive guard runs without plan inputs)."""
        if not self.rt.tariff.enabled or not self.settings.get(SETTING_TARIFF_ACTIVE, True):
            return None
        return self.rt.tariff.context([align_down(now)], now)

    @staticmethod
    def _planned_cap(result: PlanResult | None, now: int) -> tuple[float | None, Reason | None]:
        hp = result.heater if result is not None else None
        if hp is None or hp.cap_now is None:
            return None, None
        cap = next((c for a, b, c in hp.caps if a <= now < b), hp.cap_now)
        return cap, hp.cap_reason

    def _heater_planned(
        self, tier: ControlTier, result: PlanResult | None, block: PlannedBlock | None
    ) -> bool:
        """The active plan runs the heater on purpose now (MPC, block 0) and the max power allows it."""
        if tier != ControlTier.MPC or result is None or result.heater is None or block is None:
            return False
        if not result.heater.planned_now or block is not result.blocks[0]:
            return False
        hw = self.rt.heater_writer
        cur = hw.current() if hw is not None else None
        return (
            cur is None or cur >= float(self.options.get(CONF_HEATER_STEP_KW) or d.HEATER_CAP_STEP_KW) - 1e-6
        )

    def _cap_guard(self, now: int, snap: InputSnapshot, planned: float | None, reason: Reason | None,
                   inp: PlanInputs | None, result: PlanResult | None = None) -> CapDecision | None:  # fmt: skip
        hw = self.rt.heater_writer
        if hw is None:
            return None
        nominal = hw.nominal()
        if nominal is None:
            return CapDecision(False, None, None, Reason.OUTPUT_UNAVAILABLE, False, False)
        lo, _, step_attr = hw.entity_range()
        mode = effective_mode(self.heater_mode, self.mode)
        if hw.mode != mode:
            hw.shadow_reset()
        hw.mode = mode
        t_in, sigma = (inp.t_in, inp.t_in_sigma) if inp is not None else self.rt.estimator.zone()
        # the reactive guard runs between ticks without plan inputs: the tariff for now from the tracker (v0.4.2
        # had none there, so with "Effekttak" 0 the reactive cut never ran between ticks)
        tariff = inp.tariff if inp is not None else self._tariff_now(now)
        thr, per = self._heater_threshold(tariff, [align_down(now)])
        if per:
            thr = per[0]
        meter = snap.meter.value if snap.meter.health == Health.OK else None
        aux = snap.aux.value if snap.aux.health == Health.OK else None
        self._heater_live = {}
        f_min, night, fixed = self._heater_policy()
        policy: CapPolicy | None = None
        if (
            f_min is not None or night or fixed is not None
        ) and self.rt.tariff.spec is not None:  # v0.4.3 policy
            groups, _ = self._slot_groups(tariff, [align_down(now)])
            plan = result if result is not None else self.last_plan  # between ticks: the last plan's
            hp = plan.heater if plan is not None and plan.tier == ControlTier.MPC else None
            day_fixed = fixed is not None and groups[0] == "day"
            day_ends = None
            if (
                day_fixed
            ):  # v0.4.6: the day group's end within the next hour (no step back down just before it)
                soon = [align_down(now) + k * SLOT_S for k in range(1, 5)]
                ahead, _ = self._slot_groups(None, soon)
                day_ends = next((t for t, grp in zip(soon, ahead, strict=True) if grp != "day"), None)
            policy = CapPolicy(  # v0.4.4: write only where the cap binds, with hysteresis
                near=hp.bind if hp is not None else (),
                uncapped_now=groups[0] == "night" and night,
                raise_since=hw.raise_since,
                fixed_kw=fixed if day_fixed else None,  # v0.4.6: the fixed daytime cap
                day_ends_at=day_ends,
            )
            if fixed is not None:
                f_min = None  # v0.4.6: the fixed cap replaces the day allowance
            day_peak = self._day_peak(tariff)
            pump = snap.power.value if snap.power.health == Health.OK else None
            house = None
            if meter is not None and not self.rt.tariff.meter_is_energy():
                house = max(0.0, meter - (pump or 0.0))
            fallback = thr if math.isfinite(thr) else None
            live = live_threshold(groups[0], fallback, allowance_min_kw=f_min, night_uncapped=night,
                                  day_peak_kw=day_peak, house_kw=house, ceiling_kw=self._heater_ceiling(),
                                  day_fixed=fixed is not None)  # fmt: skip
            thr = live if live is not None else math.inf
            self._heater_live = {
                "group": groups[0], "house_kw": house, "day_peak_kw": day_peak,
                "allowance_kw": thr - house if groups[0] == "day" and f_min is not None and house is not None
                and math.isfinite(thr) else None,
                "threshold": thr if math.isfinite(thr) else None,
                "fixed_kw": fixed if day_fixed else None,
            }  # fmt: skip
        iv = self.rt.tariff.interval_energy(now, meter) if math.isfinite(thr) else None
        shadow = mode == Mode.SHADOW  # v0.4.4: shadow runs the live logic on what live would have written
        last = hw.shadow_last_write if shadow else hw.last_write
        g = CapGuardInputs(
            now=now, mode=mode, planned=planned, current=hw.shadow_value() if shadow else hw.current(),
            nominal_kw=nominal,
            step_kw=float(self.options.get(CONF_HEATER_STEP_KW) or step_attr or d.HEATER_CAP_STEP_KW),
            min_kw=max(0.0, lo or 0.0),
            min_interval_s=int(float(self.options.get(CONF_HEATER_MIN_INTERVAL_MIN)) * 60),
            max_writes_day=int(self.options.get(CONF_HEATER_MAX_WRITES_DAY)),
            writes_24h=len(hw.shadow_write_times(now) if shadow else hw.write_times(now)),
            last_write_ts=last[0] if last else None,
            hold_until=hw.hold_until, ready_since=self._ready_since(),
            t_in=t_in if t_in is not None and math.isfinite(t_in) else None, t_in_sigma=sigma,
            floor=self._comfort_now(inp, now)[3], threshold_kw=thr if math.isfinite(thr) else None,
            interval_s=iv[0] if iv else HOUR_S, interval_kwh=iv[1] if iv else None,
            grid_kw=meter if iv else None, heater_kw=aux, plan_reason=reason, policy=policy,
        )  # fmt: skip
        dec = decide_cap(g)
        hw.raise_since = dec.raise_since if policy is not None else None
        return dec

    def _day_peak(self, tariff: TariffContext | None) -> float | None:
        """This month's peak of the day group (its free level, kW); None without data."""
        if tariff is None or "day" not in tariff.free_cap:
            state, spec = self.rt.tariff.state, self.rt.tariff.spec
            g = next((x for x in spec.groups if x.name == "day"), None) if spec is not None else None
            if state is None or g is None or not has_data(state, g):
                return None
            return free_cap(state, g) / g.weight if g.weight > 0 else None
        w = tariff.weight.get("day", 1.0)
        return tariff.free_cap["day"] / w if w > 0 else None

    async def _heater_step(self, now: int, snap: InputSnapshot, tier: ControlTier, inp: PlanInputs | None,
                           result: PlanResult | None) -> None:  # fmt: skip
        """Guard and write the heater's max power (live), and the report for the entities."""
        planned, reason = self._planned_cap(result, now) if tier == ControlTier.MPC else (None, None)
        if tier != ControlTier.MPC and self.rt.heater_writer is not None:
            planned = self.rt.heater_writer.nominal()  # no plan: the pump's own nominal power
            reason = Reason.HEATER_CAP_RELEASE
        async with self._heater_lock:
            dec = self._cap_guard(now, snap, planned, reason, inp, result)
            written = await self._apply_cap(dec, now)
        self._heater_report(now, result, planned, reason, dec, written)

    async def _apply_cap(self, dec: CapDecision | None, now: int | None = None) -> float | None:
        hw = self.rt.heater_writer
        if hw is not None and dec is not None and dec.reason == Reason.SHADOW and dec.value is not None:
            why = "emergency" if dec.emergency else "reactive" if dec.reactive else dec.detail or "plan"
            # what live would have written
            hw.shadow_note(now if now is not None else now_ts(), dec.value, why)
            return None
        if hw is None or dec is None or not dec.write or dec.value is None or hw.mode != Mode.LIVE:
            return None
        return dec.value if await hw.async_write(dec.value, dec.reason) else None

    def _heater_report(self, now: int, result: PlanResult | None, planned: float | None,
                       reason: Reason | None, dec: CapDecision | None, written: float | None) -> None:  # fmt: skip
        hw = self.rt.heater_writer
        hp = result.heater if result is not None else None
        self.heater_report = {
            **self.heater_report,
            "mode": str(self.heater_mode), "effective_mode": str(hw.mode) if hw is not None else None,
            "planned_cap": planned, "reason": str(dec.reason if dec is not None and dec.reactive or (
                dec is not None and dec.emergency) else reason) if (reason or dec) else None,
            "guard_reason": str(dec.reason) if dec is not None else None,
            "would_write": dec.value if dec is not None and hw is not None and hw.mode == Mode.SHADOW else None,
            "written": written, "current": hw.current() if hw is not None else None,
            "nominal": hw.nominal() if hw is not None else None,
            "last_write": list(hw.last_write) if hw is not None and hw.last_write else None,
            "writes_24h": len(hw.write_times(now)) if hw is not None else 0,
            # v0.4.4: shadow runs the live logic; the value live would have now and its writes in the last 24 h
            "would_writes_24h": len(hw.shadow_write_times(now)) if hw is not None else 0,
            "shadow_cap": hw.shadow_value() if hw is not None and hw.mode == Mode.SHADOW else None,
            "guard_detail": dec.detail if dec is not None else None,
            "hold_until": hw.hold_until if hw is not None else None,
            "projected_kw": dec.projected_kw if dec is not None else None,
            # v0.4.3: the threshold of the current slot's group (v0.4.2 showed the horizon's minimum, i.e. the
            # night peak during the day); per group below
            "threshold": hp.threshold_kw if hp is not None else None,
            "thresholds_by_group": self._thresholds_by_group(result),
            "group": hp.group if hp is not None else None,
            "allowance_kw": hp.allowance_kw if hp is not None else None,
            "house_kw": hp.house_kw if hp is not None else None,
            "day_peak_kw": hp.day_peak_kw if hp is not None else None,
            "uncapped": hp.uncapped if hp is not None else False,
            # v0.4.6: the fixed daytime cap (option and the snapped value the plan uses), and why it is not applied
            "day_fixed_option_kw": self._heater_policy()[2],
            "fixed_kw": hp.fixed_kw if hp is not None else None,
            "fixed_inactive": self.heater_fixed_inactive(),
            "allowance_plan": [[a, b, c] for a, b, c in hp.allowances] if hp is not None else [],
            "live": dict(self._heater_live) if self._heater_live else None,
            "plan": [[a, b, c] for a, b, c in hp.caps] if hp is not None else [],
            "peak_kw": hp.peak_kw if hp is not None else None,
            "peak_uncapped_kw": hp.peak_uncapped_kw if hp is not None else None,
            "heater_kwh_24h": hp.kwh_24h if hp is not None else None,
            "heater_cost_24h": hp.cost_24h if hp is not None else None,
            "heater_kwh_by_band": list(hp.kwh_by_band) if hp is not None else None,
            "planned_now": hp.planned_now if hp is not None else False,
        }  # fmt: skip
        rep = self.heater_report
        shown = (
            dec.value
            if dec is not None and (dec.emergency or dec.reactive) and dec.value is not None
            else planned
        )
        rep["explanation"] = heater_explanation(self.hass.config.language, rep.get("reason"), shown,
                                                bool(rep.get("uncapped")))  # fmt: skip

    def _thresholds_by_group(self, result: PlanResult | None) -> dict[str, float] | None:
        """The "Effekttak" for every group when set, else this month's peak of each group (kW)."""
        ceiling = self._heater_ceiling()
        spec, state = self.rt.tariff.spec, self.rt.tariff.state
        if spec is None:
            return {"all": ceiling} if ceiling is not None else None
        out: dict[str, float] = {}
        for g in spec.groups:
            if ceiling is not None:
                out[g.name] = ceiling
            elif state is not None and has_data(state, g) and g.weight > 0:
                out[g.name] = round(free_cap(state, g) / g.weight, 3)
        return out or None

    def _lease_extra(self) -> dict[str, Any] | None:
        """The heater's max power now and its nominal value, for the gateway's revert (v0.4.2)."""
        hw = self.rt.heater_writer
        if hw is None or hw.mode != Mode.LIVE:
            return None
        return {"heater_cap": hw.current(), "heater_fallback": hw.nominal()}

    @callback
    def _on_meter(self, _event: Event) -> None:
        """Property meter changed: run the reactive in-interval guard (at most once a minute)."""
        now = now_ts()
        if self._stopped or (
            self._reactive_last is not None and now - self._reactive_last < REACTIVE_EVERY_S
        ):
            return
        self._reactive_last = now
        self.rt.entry.async_create_background_task(
            self.hass, self.async_heater_reactive(), f"{DOMAIN} heater reactive {self.rt.entry.entry_id}"
        )

    async def async_heater_reactive(self) -> None:
        """Between ticks: only a reactive cut (or the floor emergency) may write; the plan waits for the tick."""
        hw = self.rt.heater_writer
        if hw is None or self._stopped:
            return
        now = now_ts()
        snap = self.rt.inputs.read(now)
        async with self._heater_lock:
            planned, reason = self._planned_cap(self.last_plan, now)
            raise_since = hw.raise_since
            dec = self._cap_guard(now, snap, planned, reason, None)
            if dec is None or not (dec.reactive or dec.emergency):
                # v0.4.4: only the tick acts on the plan, its raise timer included
                hw.raise_since = raise_since
                return
            written = await self._apply_cap(dec, now)
        if written is not None:
            _LOGGER.info("Heater max power %s kW (%s, interval projected %.2f kW)", written, dec.reason,
                         dec.projected_kw or math.nan)  # fmt: skip
        self._heater_report(now, self.last_plan, planned, reason, dec, written)
        if self.data is not None:
            self.async_set_updated_data(replace(self.data, heater=dict(self.heater_report)))

    # --- step 6: guard ----------------------------------------------------------------------------------------

    def _guard(self, now: int, snap: InputSnapshot, tier: ControlTier, inp: PlanInputs | None,
               result: PlanResult | None) -> tuple[WriteDecision, int]:  # fmt: skip
        rt, o = self.rt, self.options
        fallback = int(o[CONF_FALLBACK_OFFSET])
        current = rt.writer.current()
        if inp is not None:
            settings = inp.settings
        else:
            settings = self._settings(snap, rt.learner.model)
        block = next((b for b in (result.blocks if result else ()) if b.start <= now < b.end), None)
        if block is None and result is not None and result.blocks:
            block = result.blocks[0]
        base = (
            block.base_offset if block is not None else (round(current) if current is not None else fallback)
        )
        if tier == ControlTier.OVERRIDE and self.override is not None:
            requested = self.override[0]
        elif tier == ControlTier.IDLE:
            requested = round(current) if self._idle_written and current is not None else fallback
            base = requested
        elif tier in (ControlTier.MPC, ControlTier.RULE) and block is not None:
            requested = block.offset
        else:  # HOLD: never lower
            requested = max(round(current), fallback) if current is not None else fallback
            base = requested
        model = rt.learner.model
        cmf = self._comfort_now(inp, now)
        t_in, sigma = (inp.t_in, inp.t_in_sigma) if inp is not None else rt.estimator.zone()
        offsets = list(range(math.floor(snap.output_min), math.ceil(snap.output_max) + 1)) if (
            math.isfinite(snap.output_min) and math.isfinite(snap.output_max)) else []  # fmt: skip
        ts_pred: dict[int, float] = {}
        if offsets and inp is not None and inp.t_out_f_now is not None:
            bias = 0.0
            if inp.ts_now is not None:
                bias = bias_now(model.curve, inp.ts_now, inp.t_out_f_now, inp.offset_now)
            row = supply(model.curve, [inp.t_out_f_now], offsets, bias, [0.0])[0]
            ts_pred = {o_: float(v) for o_, v in zip(offsets, row, strict=True)}
        last = rt.writer.last_write
        ext = rt.writer.external
        dm_ok = snap.dm.health == Health.OK
        aux_ok = snap.aux.health == Health.OK
        limits = rt.writer.limits(self._limits())
        if not dm_ok:  # no DM guard: one step up per write
            limits = replace(limits, up_per_write=1)
        g = GuardInputs(
            now=now, mode=self.mode, tier=tier, requested=int(requested), current=current,
            output_available=snap.output.health == Health.OK, entity_min=snap.output_min,
            entity_max=snap.output_max, entity_step=snap.output_step, settings=settings,
            limits=limits, last_write_ts=last[0] if last else None,
            last_write_value=last[1] if last else None, writes_last_24h=rt.writer.writes_last_24h(now),
            ready_since=self._ready_since(), lockout_until=ext.lockout_until, external_hold_until=ext.hold_until,
            override_value=self.override[0] if self.override else None, base_now=int(base),
            t_in=t_in if t_in is not None and math.isfinite(t_in) else None,
            t_in_sigma=sigma, floor_now=cmf[3],
            dm=snap.dm.value if dm_ok else None, heater_start=model.dm.heater_start if dm_ok else None,
            dm_guard_margin=float(o[CONF_DM_GUARD_MARGIN]),
            heater_on=(snap.aux.value or 0.0) > d.HEATER_ON_AUX_KW if aux_ok else None, ts_pred_for=ts_pred,
            hw_active=snap.hw_active, dm_forecast=self._dm_forecast(result, block) if dm_ok else None,
            hw_cycle_dm=d.HW_CYCLE_DM, lower_now=cmf[1],
            heater_planned=self._heater_planned(tier, result, block),
        )  # fmt: skip
        return decide_write(g), int(requested)

    @staticmethod
    def _dm_forecast(result: PlanResult | None, block: PlannedBlock | None) -> float | None:
        """Lowest DM the plan expects at the ends of the current and the next block (about the next hour)."""
        if result is None or block is None:
            return None
        blocks = list(result.blocks)
        i = next((k for k, b in enumerate(blocks) if b is block), 0)
        ends = [b.dm_end for b in blocks[i : i + 2] if b.dm_end is not None and math.isfinite(b.dm_end)]
        return min(ends) if ends else None

    def _ready_since(self) -> int | None:
        """Output available 120 s, HA running 300 s and (live) the live start."""
        avail = self.rt.writer.available_since
        if avail is None or self._ha_started is None:
            return None
        ready = max(avail + d.OUTPUT_STABLE_S, self._ha_started + d.STARTUP_GRACE_S)
        return max(ready, self._live_since) if self._live_since is not None else ready

    def _comfort_now(self, inp: PlanInputs | None, now: int) -> tuple[float, float, float, float, bool, bool]:
        if inp is not None and inp.comfort.target:
            c = inp.comfort
            i = min(max((align_down(now) - c.start) // SLOT_S, 0), len(c.target) - 1)
            return c.target[i], c.lower[i], c.upper[i], c.floor[i], bool(c.quiet[i]), bool(night_flags(c)[i])
        s = self._comfort_settings()
        return (s.day_target, s.day_target - s.band_below, s.day_target + s.band_above, s.comfort_min, False,
                False)  # fmt: skip

    # --- step 10: bookkeeping ---------------------------------------------------------------------------------

    def _record(self, now: int, tier: ControlTier, requested: int, written: int | None, dec: WriteDecision,
                result: PlanResult | None, inp: PlanInputs | None, snap: InputSnapshot, price: float | None
                ) -> DecisionRecord:  # fmt: skip
        tier_reason = {
            ControlTier.OVERRIDE: Reason.USER_OVERRIDE,
            ControlTier.IDLE: Reason.SUMMER_IDLE,
            ControlTier.HOLD: Reason.INPUTS_DEGRADED,
        }
        reason = result.reason if result is not None and tier in (ControlTier.MPC, ControlTier.RULE) else (
            tier_reason.get(tier, Reason.HOLD_TARGET))  # fmt: skip
        t_in, sigma = (inp.t_in, inp.t_in_sigma) if inp is not None else (None, math.inf)
        return DecisionRecord(
            ts=now, mode=self.mode, tier=tier, requested=requested, written=written,
            current=self.rt.writer.current(), reason=reason, guard_reason=dec.reason,
            t_in=t_in if t_in is not None and math.isfinite(t_in) else None, sigma=sigma,
            target=self._comfort_now(inp, now)[0], price=price,
            health={k: str(v) for k, v in snap.health().items()},
            explanation=result.explanation if result is not None else "",
        )  # fmt: skip

    def _savings(
        self, now: int, inp: PlanInputs | None, result: PlanResult | None, snap: InputSnapshot
    ) -> None:
        """Per finished quarter: plan vs baseline, actual vs baseline, K·h below the band."""
        tz = self.hass.config.time_zone
        t = datetime.fromtimestamp(now, zone(tz))
        day, month = t.date().isoformat(), f"{t.year:04d}-{t.month:02d}"
        acc = self.savings.setdefault("acc", {})
        if self.savings.get("day") != day:
            acc["day"] = dict.fromkeys(_SAVINGS_KEYS, 0.0)
            self.savings["day"] = day
        if self.savings.get("month") != month:
            acc["month"] = dict.fromkeys(_SAVINGS_KEYS, 0.0)
            self.savings["month"] = month
        prev = self._q_prev
        if prev is not None and align_down(prev[0].now) < align_down(now):
            q_inp, offset, base = prev
            row = next((r for r in self._recent_rows if r["t"] == align_down(q_inp.now)), None)
            kw = row.get("p_hp_kw", math.nan) if row else math.nan
            frac = (SLOT_S - q_inp.now % SLOT_S) / HOUR_S
            try:
                sv = quarter_savings(q_inp, offset, base, kw * frac if math.isfinite(kw) else None)
            except (ValueError, IndexError, ZeroDivisionError) as err:
                self._log_once("savings", f"Savings step failed: {err!r}")
                sv = None
            if sv is not None:
                lower = q_inp.comfort.lower[0] if q_inp.comfort.lower else math.nan
                below = max(0.0, lower - q_inp.t_in) * frac if math.isfinite(q_inp.t_in) else 0.0
                for key, value in (*sv.items(), ("kh_below_actual", below)):
                    if value is None or not math.isfinite(value):
                        continue  # NaN would persist as null and poison the month (RULE with unknown indoor)
                    for scope in ("day", "month"):
                        acc[scope][key] = (acc[scope].get(key) or 0.0) + float(value)
            self._q_prev = None
        if self._q_prev is None and inp is not None and result is not None and result.blocks:
            current = self.rt.writer.current()
            self._q_prev = (inp, float(current) if current is not None else inp.offset_now,
                            float(result.blocks[0].base_offset))  # fmt: skip

    def _savings_view(self) -> dict[str, float]:
        acc = self.savings.get("acc", {})
        day, month = acc.get("day", {}), acc.get("month", {})
        return {
            "today": day.get("actual_vs_baseline") or 0.0,
            "month": month.get("actual_vs_baseline") or 0.0,
            "predicted_today": day.get("plan_vs_baseline") or 0.0,
            "predicted_month": month.get("plan_vs_baseline") or 0.0,
            "kh_below_actual_today": day.get("kh_below_actual") or 0.0,
            "kh_below_baseline_today": day.get("kh_below_baseline") or 0.0,
            "kh_below_actual_month": month.get("kh_below_actual") or 0.0,
            "kh_below_baseline_month": month.get("kh_below_baseline") or 0.0,
        }

    def _econ_rows(self, rows: list[dict[str, float]]) -> None:
        """Closed bins to the economics ledger (needs the heat-pump power input)."""
        if rows and self.options.get(CONF_POWER_ENTITY):
            self.econ.add_rows(
                rows, self.hass.config.time_zone, bool(self.options.get(CONF_AUX_POWER_ENTITY))
            )

    def _econ_planned(self, now: int, result: PlanResult) -> None:
        """The plan's kWh for the current slot (planned vs realized)."""
        slot = align_down(now)
        block = next((b for b in result.blocks if b.start <= slot < b.end), None)
        start = max(block.start, now) if block is not None else 0
        if block is not None and block.end > start:  # block 0 may start at `now`, inside the slot
            self.econ.note_planned(slot, block.e_kwh * SLOT_S / (block.end - start))

    def _economics_view(self, now: int) -> dict[str, Any]:
        """Today, this month, the last 30 days and the pump's share of this month's tariff peaks."""
        if not self.options.get(CONF_POWER_ENTITY):
            return {}
        tz, tariff = self.hass.config.time_zone, self.rt.tariff
        today, month = self.econ.today(tz, now), self.econ.this_month(tz, now)
        peaks = []
        if tariff.spec is not None and tariff.state is not None:
            weights = {g.name: g.weight for g in tariff.spec.groups}
            for name, entries in tariff.state.peaks.items():
                for start, kw in entries:
                    pump = self.econ.pump_kw(start, tariff.interval_s)
                    w = weights.get(name, 1.0)
                    peaks.append({
                        "group": name, "start": start, "peak_kw": kw / w if w else kw, "pump_kw": pump,
                        "share": pump * w / kw if pump is not None and kw > 0 else None,
                    })  # fmt: skip
        return {
            "today": today,
            "month": month,
            "shares_today": shares(today) if today else None,
            "shares_month": shares(month) if month else None,
            "days": self.econ.history(),
            "peaks": peaks,
        }

    def _sync_issues(self, now: int, snap: InputSnapshot, dec: WriteDecision, prices: PriceSeries | None,
                     inp: PlanInputs | None) -> None:  # fmt: skip
        """Create or clear the repair issues owned by the tick."""
        hass, eid, rt = self.hass, self.rt.entry.entry_id, self.rt

        def toggle(on: bool, create: Callable[[], None], delete: Callable[..., None]) -> None:
            create() if on else delete(hass, eid)

        toggle(
            self.mode == Mode.LIVE and dec.reason == Reason.WRITE_BUDGET,
            lambda: issues.create_write_budget_exhausted(hass, eid),
            issues.delete_write_budget_exhausted,
        )
        if prices is not None:
            self._short_since = (
                (self._short_since or now)
                if prices.known_until - now < d.PRICE_MIN_KNOWN_H * HOUR_S
                else None
            )
            cet = datetime.fromtimestamp(now, zone(NORDPOOL_TZ))
            after = (cet.hour, cet.minute) >= TOMORROW_CHECK_CET
            tomorrow_missing = (
                after and not self._prices_tomorrow(now) and prices.known_until - now < 12 * HOUR_S
            )
            short = self._short_since is not None and now - self._short_since > PRICES_SHORT_ISSUE_S
            toggle(
                short or tomorrow_missing,
                lambda: issues.create_prices_unavailable(hass, eid),
                issues.delete_prices_unavailable,
            )
        self._price_source_check(now)
        guess = any(
            "assumed_mwh" in p.warnings for p in (rt.chain.primary, rt.chain.fallback) if p is not None
        )
        toggle(guess, lambda: issues.create_price_unit_guess(hass, eid), issues.delete_price_unit_guess)
        self._grid_fee(now, snap)
        wst = rt.weather.status
        series = rt.weather.series()
        age = now - series.fetched_at if series is not None else now - self._created
        bad = (
            wst.last_error.split(":", 1)[1].strip()
            if (wst.last_error or "").startswith("bad_request:")
            else None
        )
        if bad is not None or age > WEATHER_STALE_S + d.WX_PERSIST_MAX_H * HOUR_S:
            issues.create_weather_unavailable(hass, eid, bad or "persistence")
        else:
            issues.delete_weather_unavailable(hass, eid)
        indoor_cfg = bool(self.options.get(CONF_INDOOR_ENTITIES))
        toggle(indoor_cfg and inp is not None and not math.isfinite(inp.t_in) and now - self._created > d.INDOOR_STALE_H * HOUR_S,
               lambda: issues.create_indoor_stale(hass, eid), issues.delete_indoor_stale)  # fmt: skip
        lrn = rt.learner.issues
        toggle(
            "model_rejected" in lrn,
            lambda: issues.create_model_rejected(hass, eid, lrn["model_rejected"].get("reasons", "")),
            issues.delete_model_rejected,
        )
        toggle(
            "unexplained_supply_shift" in lrn,
            lambda: issues.create_unexplained_supply_shift(hass, eid),
            issues.delete_unexplained_supply_shift,
        )
        toggle(
            "outdoor_sun_bias" in lrn,
            lambda: issues.create_outdoor_sun_bias(hass, eid),
            issues.delete_outdoor_sun_bias,
        )
        hw_live = self.hw_mode == Mode.LIVE and bool(self.options.get(CONF_HW_OUTPUT_ENTITY))
        hw_stale = hw_live and snap.hw_temp.health not in (
            Health.OK,
            Health.NOT_CONFIGURED,
        )
        toggle(
            hw_stale,
            lambda: issues.create_hot_water_temp_stale(hass, eid),
            issues.delete_hot_water_temp_stale,
        )
        missing = snap.missing and now - self._created > CONFIG_MISSING_S
        toggle(bool(missing), lambda: issues.create_config_entity_missing(hass, eid, snap.missing[0]),
               issues.delete_config_entity_missing)  # fmt: skip
        toggle(self.heater_fixed_inactive() == "no_tariff",  # v0.4.6
               lambda: issues.create_heater_fixed_no_tariff(hass, eid), issues.delete_heater_fixed_no_tariff)  # fmt: skip

    def _price_source_check(self, now: int) -> None:
        """price_source_error from the persisted PriceCheck: a role failing with its last success more than 6 h
        ago, or primary and fallback disagreeing by > 0.02/kWh (median) for 24 h. Price option changes reset it."""
        hass, eid, check = self.hass, self.rt.entry.entry_id, self.price_check
        if (cfg := price_options_digest(self.options)) != check.cfg:
            check.reset(cfg)
        check.observe_sources(now, self.rt.chain.status, self._created)
        check.observe_diff(now, self._compare_sources(now))
        role = check.failing(now, PRICE_ERROR_ISSUE_S)
        disagreeing = check.disagreeing(now)
        if role is None and not disagreeing:
            issues.delete_price_source_error(hass, eid)
            self._price_detail = None
            return
        detail = issues.price_source_detail(
            hass.config.language,
            failing=(role, check.errors.get(role, "")) if role is not None else None,
            diff=round(check.diff, 2) if disagreeing and check.diff is not None else None,
            double_fee=disagreeing and check.double_fee(),
            currency=self.options.get(CONF_NORDPOOL_CURRENCY) or hass.config.currency,
        )
        if detail != self._price_detail:  # rewrite the repair only when its text changes, not every tick
            issues.create_price_source_error(hass, eid, detail)
            self._price_detail = detail

    def _compare_sources(self, now: int) -> SourceComparison | None:
        """Primary vs fallback totals on their coarsest common resolution; None without fallback or overlap."""
        chain = self.rt.chain
        if chain.fallback is None:
            return None
        primary, kind, fallback, fb_kind = chain.raw()
        return compare_sources(primary, fallback, kind, fb_kind, price_model_from_options(self.options),
                               self.hass.config.time_zone, now, int(self.options[CONF_HORIZON_H]))  # fmt: skip

    def _grid_fee(self, now: int, snap: InputSnapshot) -> None:
        """Hourly grid_fee_entity validation."""
        if snap.grid_fee is None or now // HOUR_S == self._grid_hour:
            return
        self._grid_hour = now // HOUR_S
        expected = grid_entity_expected(now, self.hass.config.time_zone, price_model_from_options(self.options),
                                        bool(self.options.get(CONF_GRID_FEE_ENTITY_INCLUDES_TAX)))  # fmt: skip
        if self.grid_check.observe(now, snap.grid_fee, expected):
            issues.create_grid_fee_mismatch(self.hass, self.rt.entry.entry_id)
        else:
            issues.delete_grid_fee_mismatch(self.hass, self.rt.entry.entry_id)

    def _prices_tomorrow(self, now: int) -> bool:
        """Real (not estimated) prices reach the end of tomorrow, whatever the planning horizon."""
        primary, _, fallback, _ = self.rt.chain.raw()
        if not primary and not fallback:
            return False
        tz = self.hass.config.time_zone
        tomorrow = (datetime.fromtimestamp(now, zone(tz)) + timedelta(days=1)).date()
        return max(p.end for p in (*primary, *fallback)) >= day_bounds(tomorrow, tz)[1]

    def _status(self, now: int, tier: ControlTier) -> str:
        if self.stalled:
            return "stalled"
        if self.mode == Mode.OFF:
            return "off"
        lockout = self.rt.writer.external.lockout_until
        if self.mode == Mode.LIVE and lockout is not None and lockout > now:
            return "lockout"
        if tier in (ControlTier.OVERRIDE, ControlTier.IDLE, ControlTier.HOLD):
            return str(tier)
        return f"{self.mode}_{tier}"

    def _state(self, now: int, snap: InputSnapshot, tier: ControlTier, result: PlanResult | None,
               decision: WriteDecision | None, record: DecisionRecord, warnings: tuple[str, ...],
               prices: PriceSeries | None, comfort: ComfortSchedule | None, inp: PlanInputs | None = None) -> PlannerState:  # fmt: skip
        rt = self.rt
        t_in, sigma = rt.estimator.zone()
        hw_next = next((b for b in self.hw_exec_blocks() if b.end > now), None)
        quiet_notes = sanitize(self._comfort_settings())[1]  # quiet-time fallbacks
        return PlannerState(
            now=now, mode=self.mode, tier=tier, plan=result, decision=decision, record=record,
            health=snap.health(), t_in=t_in, t_in_sigma=sigma, comfort_now=self._comfort_now(inp, now),
            price_now=self._price_at(prices, now) if prices is not None else None,
            price_status=rt.chain.status, weather_status=rt.weather.status, model=rt.learner.model,
            peaks=rt.tariff.state, hw_next=hw_next, override=self.override, external=rt.writer.external,
            last_write=rt.writer.last_write, heartbeat=now, savings=self._savings_view(),
            prices_tomorrow=self._prices_tomorrow(now), status=self._status(now, tier),
            would_write=decision.value if decision is not None and self.mode == Mode.SHADOW else None,
            warnings=tuple(dict.fromkeys((*warnings, *(result.warnings if result else ()), *quiet_notes))),
            prices=prices, p_ref=inp.p_ref if inp is not None else None, comfort=comfort,
            estimator=rt.estimator.state, inputs=snap, hw_blocks=self.hw_exec_blocks(), hw=rt.hw.as_dict(),
            writes_24h=rt.writer.writes_last_24h(now),
            tariff_rates={g.name: g.rate for g in rt.tariff.spec.groups} if rt.tariff.spec else {},
            settings=dict(self.settings), regime_breaks=tuple(rt.learner.regime_breaks),
            economics=self._economics_view(now), hw_report=self.hw_report, lower=dict(self.lower_report),
            heater=dict(self.heater_report),
        )  # fmt: skip

    def initial_state(self) -> PlannerState:
        """State shown before the first tick (entities exist from setup on)."""
        now = now_ts()
        snap = self.rt.inputs.read(now)
        record = DecisionRecord(
            ts=now, mode=self.mode, tier=ControlTier.IDLE, requested=0, written=None,
            current=self.rt.writer.current(), reason=Reason.STARTUP_GRACE, guard_reason=Reason.STARTUP_GRACE,
            t_in=None, sigma=math.inf, target=float(self.settings[SETTING_COMFORT_TARGET]), price=None,
            health={k: str(v) for k, v in snap.health().items()}, explanation="",
        )  # fmt: skip
        state = self._state(now, snap, ControlTier.IDLE, self.last_plan, None, record, (), None, None)
        return replace(
            state, heartbeat=self._last_done or 0, status="off" if self.mode == Mode.OFF else "hold"
        )

    # --- watchdog ---------------------------------------------------------------------------------------------

    async def _on_watchdog(self, _now: datetime) -> None:
        await self.async_watchdog()

    async def async_watchdog(self) -> None:
        """Every 5 min: abandon a solve older than 60 s; a tick older than 40 min means stalled."""
        now = now_ts()
        if self._solve is not None and now - self._solve[1] > SOLVE_ABANDON_S:
            _LOGGER.warning("Abandoning a solve running for %d s", now - self._solve[1])
            self._gen += 1
            self._solve = None
        last = self._last_done or self._created
        if now - last <= d.STALL_S or self.mode == Mode.OFF:
            return
        rt = self.rt
        if not self.stalled:
            _LOGGER.error("Planner stalled: no completed tick for %d min", (now - last) // 60)
        self.stalled = True
        issues.create_planner_stalled(self.hass, rt.entry.entry_id)
        fallback = int(self.options[CONF_FALLBACK_OFFSET])
        current = rt.writer.current()
        if self.mode == Mode.LIVE and current is not None and current < fallback:
            await rt.writer.async_release(fallback, Reason.RELEASE_FALLBACK, d.WRITE_TIMEOUT_S)
        if rt.lower_writer is not None and rt.lower_writer.mode == Mode.LIVE:
            await rt.lower_writer.async_release(self._lower_target())  # stalled: the setpoint back too
        if self.data is not None:
            self.async_set_updated_data(replace(self.data, tier=ControlTier.HOLD, status="stalled"))

    # --- misc -------------------------------------------------------------------------------------------------

    def _log_once(self, key: str, message: str, exc: BaseException | None = None) -> None:
        """Log at most once per hour per key."""
        now = now_ts()
        if now - self._log_ts.get(key, -LOG_EVERY_S) >= LOG_EVERY_S:
            self._log_ts[key] = now
            _LOGGER.warning(message, exc_info=exc)

    @callback
    def on_indoor_report(self, entity_id: str, ts: int, value: float) -> None:
        """A real indoor report: update the estimator, replan on a large innovation."""
        est = self.rt.estimator
        est.report(entity_id, ts, value)
        q = next((s.q for s in est.state.sensors if s.entity_id == entity_id), d.EST_Q_PRIOR)
        last = est.last_innovation
        if last is not None and last[0] == ts and abs(last[1]) > max(REPLAN_INNOVATION_K, q):
            self.request_replan("indoor")

    def apply_indoor_options(self, quant: Mapping[str, Any] | None = None) -> None:
        """Per-sensor comfort offset, zone weight and staleness to the estimator.

        Staleness is the per-sensor override when set, else max(indoor_stale_h, 3 × median report interval)
        with the interval from the last fit's quantisation (`quant`; without it only overrides apply).
        """
        est = self.rt.estimator
        stale_h = float(self.options.get(CONF_INDOOR_STALE_H) or d.INDOOR_STALE_H)
        intervals = {eid: float(v[2]) for eid, v in (quant or {}).items()}
        for eid in self.options.get(CONF_INDOOR_ENTITIES) or []:
            offset, weight, stale_override = indoor_adjust_for(self.options, eid)
            est.set_comfort(eid, offset, weight)
            if stale_override is not None:
                est.set_stale(eid, stale_override)
            elif eid in intervals:
                interval = intervals[eid] if math.isfinite(intervals[eid]) else 0.0
                est.set_stale(eid, max(stale_h, 3 * interval) * HOUR_S)

    @callback
    def on_model_update(self) -> None:
        """After a fit or reset: quantisation to the estimator, persist, replan."""
        rt = self.rt
        reports = rt.learner.reports
        quant = reports[-1].get("quantisation") if reports else None
        for eid, values in (quant or {}).items():
            q, q_r = (float(v) for v in values[:2])
            rt.estimator.set_quantisation(eid, q, q_r)
        self.apply_indoor_options(quant)
        self.async_schedule_save()
        rt.async_schedule_history_save(soon=True)
        self.request_replan("model")

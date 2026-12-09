"""PlannerRuntime (entry.runtime_data): builds and wires every HA-side object of one config entry."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback

from .const import (
    CONF_FALLBACK_SOURCE,
    CONF_HEATER_CAP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_LOWER_SETPOINT_ENTITIES,
    CONF_OUTPUT_ENTITY,
    SETTING_HW_BOOST_ENABLED,
    heater_configured,
    lower_configured,
)
from .coordinator import PlannerCoordinator
from .core import serialize
from .core.bins import BinAccumulator, TrainingBuffer
from .core.defaults import BUFFER_DAYS
from .core.estimator import IndoorEstimator
from .core.timegrid import zone
from .core.types import HOUR_S, CurveParams, EstimatorState, Health, WeatherSeries
from .core.weather_parse import merge
from .heater_writer import HeaterCapWriter
from .history import HistoryLoader
from .hotwater_ha import HotWaterExecutor
from .inputs import InputReader
from .learner import Learner
from .lower_ha import effective_mode
from .lower_writer import LowerSetpointWriter
from .providers import PriceProvider, WeatherProvider, registry
from .providers.price_chain import PriceChain
from .sampler import InputSampler
from .storage import HISTORY_SAVE_S, HistoryStore, PlannerStore, async_load_planner
from .tariff_ha import TariffTracker
from .writer import OutputWriter, now_ts

_LOGGER = logging.getLogger(__name__)

type HeatpumpPlannerConfigEntry = ConfigEntry[PlannerRuntime]

_DAY_S = 86400
BOOTSTRAP_RECENT_S = 2 * HOUR_S  # a buffer with rows this recent needs no recorder replay
HISTORY_SOON_S = 5


@dataclass
class PlannerRuntime:
    """Every object of one planner; the coordinator drives them."""

    hass: HomeAssistant
    entry: ConfigEntry
    options: dict[str, Any]
    store: PlannerStore
    history_store: HistoryStore
    loader: HistoryLoader
    acc: BinAccumulator
    buf: TrainingBuffer
    inputs: InputReader
    estimator: IndoorEstimator
    chain: PriceChain
    weather: WeatherProvider
    tariff: TariffTracker
    weather_backfill: WeatherSeries | None = None
    writer: OutputWriter = field(init=False)
    lower_writer: LowerSetpointWriter | None = None  # v0.4: floor-heating setpoint output
    heater_writer: HeaterCapWriter | None = None  # v0.4.2: the heater's max-power output
    hw: HotWaterExecutor = field(init=False)
    sampler: InputSampler = field(init=False)
    learner: Learner = field(init=False)
    coordinator: PlannerCoordinator = field(init=False)
    _unsubs: list[CALLBACK_TYPE] = field(default_factory=list)

    @property
    def providers(self) -> list[PriceProvider | WeatherProvider]:
        return [p for p in (self.chain.primary, self.chain.fallback, self.weather) if p is not None]

    # --- lifecycle ----------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Start listeners and timers; no network or recorder access."""
        if self.lower_writer is not None:
            self._unsubs.append(self.lower_writer.async_start())
        if self.heater_writer is not None:
            self._unsubs.append(self.heater_writer.async_start())
        self._unsubs += [
            self.writer.async_start(),
            self.hw.async_start(),
            self.sampler.async_start(),
            self.inputs.async_start(),
        ]
        self.coordinator.async_start()

    async def async_shutdown(self) -> None:
        """Unload: stop everything, save both stores, release the shared providers. No output writes."""
        self.coordinator.async_stop()
        await self.coordinator.async_drain()  # a tick still running ends without writes or saves
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        await self.store.async_save(self.coordinator.store_data())
        await self.history_store.async_save(self.history_data())
        for provider in self.providers:
            registry.release(self.hass, provider.key)

    async def async_bootstrap(self) -> None:
        """After HA started: recorder replay when the buffer is empty or old, weather backfill, then the learner
        (its post-start fit must see the replayed data)."""
        now = now_ts()
        try:
            if not len(self.buf.arrays(since=now - BOOTSTRAP_RECENT_S).t):
                since = max(self.learner.training_since or 0, now - BUFFER_DAYS * _DAY_S)
                await self.sampler.async_bootstrap(self.loader, since)
            await self.async_backfill(now)
        except Exception:
            _LOGGER.exception("Bootstrap failed; learning continues from live data")
        self._unsubs.append(self.learner.async_start())
        self.async_schedule_history_save(soon=True)

    async def async_refresh_sources(self, now: int) -> None:
        """Price chain and weather refresh (providers never raise)."""
        await self.chain.async_refresh(now)
        await self.weather.async_refresh(now)

    async def async_backfill(self, now: int, days: int | None = None) -> None:
        """Historical-forecast weather back to training_since (≤ 60 d) at bootstrap, the last `days` nightly."""
        tz = zone(self.hass.config.time_zone)
        oldest = max(self.learner.training_since or 0, now - BUFFER_DAYS * _DAY_S)
        start_ts = now - days * _DAY_S if days else oldest
        w = self.weather_backfill
        if days is None and w is not None and w.t_out:
            start_ts = max(start_ts, w.start + len(w.t_out) * HOUR_S - 2 * _DAY_S)
        start = datetime.fromtimestamp(start_ts, tz).date()
        end = datetime.fromtimestamp(now, tz).date()
        if start > end:
            return
        series = await self.weather.async_backfill(start, end)
        if series is None:
            return
        merged = merge(w, series) if w is not None else series
        self.weather_backfill = _trim(merged, oldest)
        self.async_schedule_history_save(soon=True)

    # --- persistence --------------------------------------------------------------------------------------

    def history_data(self) -> dict[str, Any]:
        return {
            "buffer": self.buf.to_dict(),
            "acc": self.acc.state(saved_at=now_ts()),
            "weather": serialize.dump(self.weather_backfill) if self.weather_backfill else None,
        }

    @callback
    def async_schedule_history_save(self, soon: bool = False) -> None:
        """Hourly (the earliest pending save wins), or within seconds after a fit or backfill."""
        self.history_store.async_delay_save(self.history_data, HISTORY_SOON_S if soon else HISTORY_SAVE_S)


def _trim(w: WeatherSeries, since: int) -> WeatherSeries:
    skip = max(0, (since - w.start) // HOUR_S)
    if not skip:
        return w
    cols = {k: getattr(w, k)[skip:] for k in ("t_out", "wind", "ghi", "cloud")}
    return replace(w, start=w.start + skip * HOUR_S, **cols)


def _load[T](cls: type[T], data: Any) -> T | None:
    if not data:
        return None
    try:
        return serialize.load(cls, data)
    except (KeyError, TypeError, ValueError) as err:
        _LOGGER.warning("Ignoring unreadable stored %s: %r", cls.__name__, err)
        return None


async def async_build_runtime(hass: HomeAssistant, entry: ConfigEntry) -> PlannerRuntime:
    """Load both stores, acquire the shared providers and build every object (no network, no recorder)."""
    options = {**entry.options, CONF_OUTPUT_ENTITY: entry.data[CONF_OUTPUT_ENTITY]}
    store = PlannerStore(hass, entry.entry_id)
    stored = await async_load_planner(store, options)
    history_store = HistoryStore(hass, entry.entry_id)
    hist = await history_store.async_load() or {}
    try:
        buf = TrainingBuffer.from_dict(hist["buffer"]) if hist.get("buffer") else TrainingBuffer()
        acc = BinAccumulator.restore(hist["acc"]) if hist.get("acc") else BinAccumulator()
    except (KeyError, TypeError, ValueError) as err:
        _LOGGER.warning("Ignoring unreadable training history: %r", err)
        buf, acc = TrainingBuffer(), BinAccumulator()

    await registry.async_load(hass)
    primary = registry.acquire_price(hass, options, "primary")
    acquired: list[str] = [primary.key]
    try:
        fallback = None
        if options.get(CONF_FALLBACK_SOURCE, "none") not in (None, "", "none"):
            fallback = registry.acquire_price(hass, options, "fallback")
            acquired.append(fallback.key)
        weather = registry.acquire_weather(hass, options)
    except Exception:
        for key in acquired:
            registry.release(hass, key)
        raise

    indoor = list(options.get(CONF_INDOOR_ENTITIES) or [])
    inputs = InputReader(hass, options)
    rt = PlannerRuntime(
        hass=hass,
        entry=entry,
        options=options,
        store=store,
        history_store=history_store,
        loader=HistoryLoader(hass),
        acc=acc,
        buf=buf,
        inputs=inputs,
        estimator=IndoorEstimator(_load(EstimatorState, stored.get("estimator")), indoor),
        chain=PriceChain(primary, fallback),
        weather=weather,
        tariff=TariffTracker(hass, options, HistoryLoader(hass)),
        weather_backfill=_load(WeatherSeries, hist.get("weather")),
    )

    async def save() -> None:
        await rt.coordinator.async_save_now()

    rt.writer = OutputWriter(hass, entry.entry_id, options[CONF_OUTPUT_ENTITY], options, save,
                             on_external=lambda: rt.coordinator.request_replan("external"))  # fmt: skip
    rt.writer.restore(stored.get("writer") or {})
    if lower_configured(options) and options.get(CONF_LOWER_SETPOINT_ENTITIES):
        rt.lower_writer = LowerSetpointWriter(
            hass, list(options[CONF_LOWER_SETPOINT_ENTITIES]), options, save,
            on_external=lambda: rt.coordinator.request_replan("lower_external"),
        )  # fmt: skip
        rt.lower_writer.restore((stored.get("lower") or {}).get("writer") or {})
    if heater_configured(options):
        rt.heater_writer = HeaterCapWriter(
            hass, str(options[CONF_HEATER_CAP_ENTITY]), options, save,
            on_external=lambda: rt.coordinator.request_replan("heater_external"),
        )  # fmt: skip
        rt.heater_writer.restore((stored.get("heater") or {}).get("writer") or {})
    rt.hw = HotWaterExecutor(hass, entry.entry_id, options, save)
    rt.hw.restore(stored.get("hw") or {})
    rt.sampler = InputSampler(
        hass, options, acc, buf, lambda e, t, v: rt.coordinator.on_indoor_report(e, t, v)
    )
    rt.learner = Learner(hass, entry, options, buf, weather=lambda: rt.weather_backfill,
                         on_update=lambda: rt.coordinator.on_model_update())  # fmt: skip
    rt.learner.restore(stored.get("learner") or {})
    inputs.supply_clamps = lambda: _supply_clamps(rt.learner.model.curve)
    rt.tariff.restore(stored.get("tariff") or {})
    rt.coordinator = PlannerCoordinator(hass, rt, stored)
    rt.writer.mode = rt.coordinator.mode
    if rt.lower_writer is not None:
        rt.lower_writer.mode = effective_mode(rt.coordinator.lower_mode, rt.coordinator.mode)
    if rt.heater_writer is not None:
        rt.heater_writer.mode = effective_mode(rt.coordinator.heater_mode, rt.coordinator.mode)
    rt.hw.enabled = bool(rt.coordinator.settings.get(SETTING_HW_BOOST_ENABLED))

    now = now_ts()
    snap = inputs.read(now)
    current = {
        r.entity_id: (r.value, int(now - (r.age_s or 0)))
        for r in snap.indoor
        if r.entity_id and r.value is not None and r.health == Health.OK
    }
    rt.estimator.restart(now, current)
    return rt


def _supply_clamps(curve: CurveParams) -> tuple[float, float]:
    """The learned heating curve's supply clamps (ts_min, ts_max)."""
    return curve.ts_min, curve.ts_max

"""TariffTracker: month peaks seeded from LTS and updated live, base-load profile, planner context."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import (
    CONF_BASE_QUANTILE,
    CONF_DAY_DISTINCT_DAYS,
    CONF_DAY_END,
    CONF_DAY_MONTHS,
    CONF_DAY_RATE_SUMMER,
    CONF_DAY_START,
    CONF_DAY_TOP_N,
    CONF_DAY_WEEKDAYS,
    CONF_DAY_WEIGHT,
    CONF_HP_POWER_FOR_BASE,
    CONF_INTERVAL_MIN,
    CONF_METER_ENTITY,
    CONF_METER_MAX_KW,
    CONF_NIGHT_DISTINCT_DAYS,
    CONF_NIGHT_ENABLED,
    CONF_NIGHT_END,
    CONF_NIGHT_MONTHS,
    CONF_NIGHT_RATE_SUMMER,
    CONF_NIGHT_START,
    CONF_NIGHT_TOP_N,
    CONF_NIGHT_WEEKDAYS,
    CONF_NIGHT_WEIGHT,
    CONF_POWER_ENTITY,
    CONF_TARIFF_ENABLED,
    CONF_TARIFF_PRESET,
    CONF_TARIFF_SUMMER_MONTHS,
    OPTION_DEFAULTS,
)
from .core import serialize
from .core.defaults import BASE_QUANTILE, METER_MAX_KW
from .core.tariff import (
    base_profile,
    clean_meter_rows,
    context,
    drop_peaks,
    period_of,
    seed_peaks,
    update_peaks,
)
from .core.timegrid import align_down, local_parts, zone
from .core.types import HOUR_S, SLOT_S, PeakState, TariffContext, TariffGroup, TariffSpec
from .history import HistoryLoader

_LOGGER = logging.getLogger(__name__)

CLOSE_DELAY_S = 300  # an interval is evaluated 5 min after its end
BLANK_MAX = 0.2  # intervals with more unknown bins than this are ignored
LARGE_LOAD_HOLD_S = 2 * HOUR_S
PROFILE_DAYS = 28
FINE_DAYS = 10  # 5-minute statistics are kept this long
_DAY_S = 86400
REJECTED_KEPT = 20  # rejected intervals kept for the attribute / diagnostics


def _minutes(value: Any) -> int:
    hours, minutes, *_ = str(value).split(":")
    return int(hours) * 60 + int(minutes)


def _mask(values: Sequence[Any], offset: int) -> int:
    return sum(1 << (int(v) - offset) for v in values)


def spec_from_options(options: Mapping[str, Any]) -> TariffSpec | None:
    """TariffSpec of the power_tariff options; None when the tariff is off or has no meter."""
    opt = {**OPTION_DEFAULTS, **{k: v for k, v in options.items() if v not in (None, "")}}
    if not opt.get(CONF_TARIFF_ENABLED) or not opt.get(CONF_METER_ENTITY):
        return None
    single = opt[CONF_TARIFF_PRESET] == "single"

    def group(name: str, keys: tuple[str, ...]) -> TariffGroup:
        start, end, weekdays, months, top_n, distinct, weight = (opt[k] for k in keys)
        window = (0, 0) if single else (_minutes(start), _minutes(end))
        return TariffGroup(
            name=name,
            rate=0.0,
            windows=((*window, _mask(weekdays, 0), _mask(months, 1)),),
            top_n=max(1, int(top_n)),
            distinct_days=bool(distinct),
            weight=float(weight),
        )

    groups = [group("day", (CONF_DAY_START, CONF_DAY_END, CONF_DAY_WEEKDAYS, CONF_DAY_MONTHS, CONF_DAY_TOP_N,
                            CONF_DAY_DISTINCT_DAYS, CONF_DAY_WEIGHT))]  # fmt: skip
    if not single and opt[CONF_NIGHT_ENABLED]:
        groups.append(group("night", (CONF_NIGHT_START, CONF_NIGHT_END, CONF_NIGHT_WEEKDAYS, CONF_NIGHT_MONTHS,
                                      CONF_NIGHT_TOP_N, CONF_NIGHT_DISTINCT_DAYS, CONF_NIGHT_WEIGHT)))  # fmt: skip
    return TariffSpec(interval_min=int(opt[CONF_INTERVAL_MIN]), groups=tuple(groups))


class TariffTracker:
    """Peaks per billing period, the base-load profile and the live base for one meter."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any], loader: HistoryLoader) -> None:
        self.hass = hass
        self.loader = loader
        self.spec = spec_from_options(options)
        self.meter: str | None = options.get(CONF_METER_ENTITY) or None
        self.hp_entity: str | None = (
            options.get(CONF_HP_POWER_FOR_BASE) or options.get(CONF_POWER_ENTITY) or None
        )
        self.quantile = float(options.get(CONF_BASE_QUANTILE) or BASE_QUANTILE)
        self.max_kw = float(options.get(CONF_METER_MAX_KW) or METER_MAX_KW)
        self.summer_months = {int(m) for m in options.get(CONF_TARIFF_SUMMER_MONTHS) or []}
        self.summer_rates = {
            name: float(v)
            for name, key in (("day", CONF_DAY_RATE_SUMMER), ("night", CONF_NIGHT_RATE_SUMMER))
            if (v := options.get(key)) not in (None, "")
        }
        self.ignored: set[int] = set()  # interval starts cleared by the user (never a peak again)
        self.rejected: deque[tuple[int, float, str]] = deque(maxlen=REJECTED_KEPT)  # (start, kW, why)
        self.state: PeakState | None = None
        self.profile: dict[tuple[int, int], float] = {}
        self.live_base: float | None = None
        self.large_load_until: int | None = None
        self.seeded_day: int | None = None  # local ordinal date of the last seed / profile build
        self._bins: dict[int, tuple[float, float]] = {}  # bin start -> (meter kW, heat-pump kW)
        self._house: dict[int, float] = {}  # v0.4.3: bin start -> property minus pump (kW), the last 2 h
        self._done: int | None = None  # start of the last evaluated interval

    @property
    def enabled(self) -> bool:
        return self.spec is not None

    @property
    def interval_s(self) -> int:
        return self.spec.interval_min * 60 if self.spec else HOUR_S

    @property
    def tz(self) -> str:
        return self.hass.config.time_zone

    def set_rates(self, rates: Mapping[str, float | None], now: int | None = None) -> None:
        """Group rates from the rate numbers or entities (read every tick); unknown keeps the last rate.

        In the summer months (`tariff_summer_months`) a group's summer rate replaces it when one is set.
        """
        if self.spec is None:
            return
        if now is not None and self.summer_rates and local_parts(now, self.tz)[2] in self.summer_months:
            rates = {**rates, **self.summer_rates}
        groups = tuple(
            replace(g, rate=float(r)) if (r := rates.get(g.name)) is not None else g for g in self.spec.groups
        )
        self.spec = replace(self.spec, groups=groups)

    def set_large_load(self, now: int, on: bool) -> None:
        """`large_load_entity` on: hold the live base for the next 2 h."""
        if on:
            self.large_load_until = now + LARGE_LOAD_HOLD_S

    def seed_due(self, now: int) -> bool:
        """A new local day: reseed the peaks and rebuild the base profile."""
        return self.enabled and self.seeded_day != local_parts(now, self.tz)[3]

    # --- seeding from LTS -------------------------------------------------------------------------------------

    def meter_is_energy(self) -> bool:
        """The property meter reports energy (kWh): it has no power "now"."""
        return self._meter_is_energy()

    def _meter_is_energy(self) -> bool:
        st = self.hass.states.get(self.meter) if self.meter else None
        return st is not None and st.attributes.get(ATTR_UNIT_OF_MEASUREMENT) in EnergyConverter.VALID_UNITS

    async def _async_series(
        self, eid: str, start: int, end: int, period: str, energy: bool
    ) -> list[tuple[int, float]]:
        """(start, mean kW) rows from LTS; energy sensors use the per-period change."""
        if energy:
            step = 300 if period == "5minute" else HOUR_S
            stats = await self.loader.async_stats([eid], start, end, period, {"change"},  # type: ignore[arg-type]
                                                  {"energy": UnitOfEnergy.KILO_WATT_HOUR})  # fmt: skip
            return [
                (r["start"], float(r["change"]) * HOUR_S / step)
                for r in stats.get(eid, [])
                if r["change"] is not None
            ]
        stats = await self.loader.async_stats([eid], start, end, period, {"mean"},  # type: ignore[arg-type]
                                              {"power": UnitOfPower.KILO_WATT})  # fmt: skip
        return [(r["start"], float(r["mean"])) for r in stats.get(eid, []) if r["mean"] is not None]

    async def async_seed(self, now: int) -> None:
        """Peaks of this and last month from LTS, and the base-load profile of the last 28 days."""
        if self.spec is None or self.meter is None:
            return
        self.seeded_day = local_parts(now, self.tz)[3]
        energy = self._meter_is_energy()
        t = datetime.fromtimestamp(now, zone(self.tz))
        this_start = int(t.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())
        prev_start = int((datetime.fromtimestamp(this_start, zone(self.tz)) - timedelta(days=1))
                         .replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())  # fmt: skip
        hourly = self._clean(
            await self._async_series(self.meter, prev_start - HOUR_S, now, "hour", energy), HOUR_S, energy
        )
        rows = hourly
        if self.spec.interval_min == 15:
            since = now - FINE_DAYS * _DAY_S
            fine = self._clean(
                await self._async_series(self.meter, since - 300, now, "5minute", energy), 300, energy
            )
            quarters: dict[int, list[float]] = {}
            for ts, kw in fine:
                quarters.setdefault(align_down(ts, SLOT_S), []).append(kw)
            q_rows = [(ts, sum(v) / len(v)) for ts, v in quarters.items() if len(v) == 3]
            first = min((ts for ts, _ in q_rows), default=now)
            rows = [
                (ts + k * SLOT_S, kw) for ts, kw in hourly if ts + HOUR_S <= first for k in range(4)
            ] + q_rows
        rows = [(ts, kw) for ts, kw in rows if align_down(ts, self.interval_s) not in self.ignored]
        this = [(ts, kw) for ts, kw in rows if ts >= this_start]
        prev = [(ts, kw) for ts, kw in rows if prev_start <= ts < this_start]
        self.ignored = {t for t in self.ignored if t >= prev_start}
        self.state = seed_peaks(this, prev, self.tz, self.spec, now)
        await self._async_profile(now, hourly, energy)
        _LOGGER.debug("Tariff seeded: %s", self.state)

    def _clean(self, rows: list[tuple[int, float]], step: int, energy: bool) -> list[tuple[int, float]]:
        """Meter rows without gap-spanning or physically impossible ones (logged, kept as `rejected`)."""
        kept, rejected = clean_meter_rows(rows, step, self.max_kw, energy)
        first = min((ts for ts, _ in rows), default=None)
        for ts, kw, why in rejected:
            if ts == first and why == "gap":
                continue  # the row before the window: no predecessor to compare with, never a peak here
            self._reject(ts, kw, why)
        return kept

    def _reject(self, ts: int, kw: float, why: str) -> None:
        entry = (int(ts), float(kw), why)
        if entry in self.rejected:
            return
        self.rejected.append(entry)
        if why == "limit" or kw > self.max_kw:
            _LOGGER.warning(
                "Meter interval %s: %.1f kW %s; not used as a tariff peak",
                dt_util.utc_from_timestamp(ts).isoformat(), kw,
                "exceeds the physical limit" if why == "limit" else "spans missing data",
            )  # fmt: skip
        else:
            _LOGGER.info("Meter interval %s spans missing data (%.1f kW); ignored",
                         dt_util.utc_from_timestamp(ts).isoformat(), kw)  # fmt: skip

    async def _async_profile(self, now: int, meter_rows: list[tuple[int, float]], energy: bool) -> None:
        since = now - PROFILE_DAYS * _DAY_S
        hp: dict[int, float] = {}
        if self.hp_entity:
            hp = dict(await self._async_series(self.hp_entity, since, now, "hour", False))
        hours = [(ts, max(0.0, kw - hp.get(ts, 0.0))) for ts, kw in meter_rows if ts >= since]
        if hours:
            self.profile = base_profile(hours, self.tz, self.quantile)

    # --- live -------------------------------------------------------------------------------------------------

    def feed(self, rows: Sequence[Mapping[str, float]]) -> None:
        """Closed 15-min bins from the sampler (meter_kw, p_hp_kw); updates the live base."""
        if not self.enabled:
            return
        for row in rows:
            meter, hp = float(row.get("meter_kw", math.nan)), float(row.get("p_hp_kw", math.nan))
            self._bins[int(row["t"])] = (meter, hp)
            if math.isfinite(meter):
                self.live_base = max(0.0, meter - (hp if math.isfinite(hp) else 0.0))
                self._house[int(row["t"])] = self.live_base
        if self._house:
            newest = max(self._house)
            self._house = {t: v for t, v in self._house.items() if t > newest - 2 * HOUR_S}

    def house_last_hour(self, now: int) -> float | None:
        """v0.4.3: the mean of property minus pump over the last hour's closed quarter hours (None without)."""
        vals = [v for t, v in self._house.items() if t + SLOT_S > now - HOUR_S and t + SLOT_S <= now]
        return sum(vals) / len(vals) if vals else self.live_base

    def house_slots(self, slot_starts: Sequence[int], now: int) -> tuple[float, ...]:
        """v0.4.3: property minus pump per slot for the heater-cap policy: the last hour's mean for the running
        and the next tariff interval, the learned base-load profile (property minus pump) after that."""
        last = self.house_last_hour(now)
        step = self.interval_s
        live_until = align_down(now, step) + 2 * step
        out = []
        for ts in slot_starts:
            if last is not None and ts < live_until:
                out.append(float(last))
                continue
            minute, weekday, _, _ = local_parts(ts, self.tz)
            v = self.profile.get((weekday, minute // 60))
            out.append(float(v) if v is not None else float(last) if last is not None else math.nan)
        return tuple(out)

    def interval_energy(self, now: int, meter_kw: float | None) -> tuple[int, float] | None:
        """v0.4.2: (interval length s, property kWh so far) of the running tariff interval: the closed
        quarter hours from the sampler's bins, the rest at the meter's power now. None without a power meter
        (an energy meter has no "now")."""
        if self.spec is None or meter_kw is None or not math.isfinite(meter_kw) or self._meter_is_energy():
            return None
        step = self.interval_s
        start = align_down(now, step)
        kwh = 0.0
        for q in range(start, align_down(now, SLOT_S), SLOT_S):
            v = self._bins.get(q, (math.nan, math.nan))[0]
            kwh += (v if math.isfinite(v) else meter_kw) * SLOT_S / HOUR_S
        kwh += meter_kw * (now - align_down(now, SLOT_S)) / HOUR_S
        return step, kwh

    def process(self, now: int) -> bool:
        """Evaluate every interval that ended at least 5 min ago; True if a peak changed."""
        if self.spec is None or not self._bins:
            return False
        step = self.interval_s
        first = align_down(min(self._bins), step)
        if self._done is not None:
            first = max(first, self._done + step)
        changed = False
        start = first
        while start + step + CLOSE_DELAY_S <= now:
            values = [
                self._bins.get(start + k * SLOT_S, (math.nan, math.nan))[0] for k in range(step // SLOT_S)
            ]
            known = [v for v in values if math.isfinite(v)]
            if known:
                before = self.state
                self.on_interval_closed(start, sum(known) / len(known), 1.0 - len(known) / len(values))
                changed |= self.state != before
            self._done = start
            start += step
        self._bins = {t: v for t, v in self._bins.items() if self._done is None or t > self._done}
        return changed

    def on_interval_closed(self, interval_start: int, kw: float, blank_ratio: float) -> None:
        """One finished interval's mean kW; ignored when more than 20 % of it was blank, when the user cleared
        it, or above the physical limit (logged)."""
        if self.spec is None or blank_ratio > BLANK_MAX or not math.isfinite(kw):
            return
        if interval_start in self.ignored:
            return
        if kw > self.max_kw:
            self._reject(interval_start, kw, "limit")
            return
        if self.state is None:
            self.state = PeakState(period=period_of(interval_start, self.tz), peaks={}, prev_period_nth={})
        self.state = update_peaks(self.state, interval_start, kw, self.tz, self.spec)

    def context(self, slot_starts: Sequence[int], now: int) -> TariffContext | None:
        """Planner context for the slots from the current one; None when the tariff is off or unseeded."""
        if self.spec is None or self.state is None or not slot_starts:
            return None
        t = datetime.fromtimestamp(now, zone(self.tz))
        nxt = (t.replace(day=1, hour=0, minute=0, second=0, microsecond=0) + timedelta(days=32)).replace(
            day=1
        )
        rollover = int(nxt.timestamp())
        live_until = self.large_load_until if self.large_load_until and self.large_load_until > now else None
        return context(
            self.state,
            self.spec,
            self.profile,
            slot_starts,
            self.tz,
            self.live_base,
            rollover if rollover < slot_starts[-1] + SLOT_S else None,
            live_until,
        )

    def clear_peaks(self, at: int | None) -> list[tuple[str, int, float]]:
        """Drop this month's peak containing `at` (all groups), or the highest peak of each group when `at` is
        None. Cleared intervals are never counted again this month (also not by the next seed); the next tick
        reseeds from LTS so the following peak takes the cleared one's place. Returns what was dropped."""
        if self.state is None:
            return []
        step = self.interval_s
        if at is not None:
            target = {align_down(at, step)}
        else:
            target = {entries[0][0] for entries in self.state.peaks.values() if entries}
        self.state, dropped = drop_peaks(self.state, lambda _g, ts, _kw: align_down(ts, step) not in target)
        if dropped:
            for _, ts, _ in dropped:
                self._ignore(ts)
            self.seeded_day = None  # reseed on the next tick
            _LOGGER.info("Cleared month peaks: %s", [(g, dt_util.utc_from_timestamp(ts).isoformat(), kw)
                                                     for g, ts, kw in dropped])  # fmt: skip
        return dropped

    def _ignore(self, ts: int) -> None:
        """Never count the interval of `ts` again this month. With a 15-min tariff, peaks older than the 5-minute
        statistics come from hourly rows spread over the hour's four quarters: ignore the whole hour then."""
        step = self.interval_s
        self.ignored.add(align_down(ts, step))
        fine_from = int(dt_util.utcnow().timestamp()) - FINE_DAYS * _DAY_S - HOUR_S
        if step < HOUR_S and ts < fine_from:
            hour = align_down(ts, HOUR_S)
            self.ignored |= set(range(hour, hour + HOUR_S, step))

    def _drop_outliers(self) -> None:
        """Stored peaks above the physical limit (e.g. from before v0.3) are dropped on load."""
        if self.state is None or self.spec is None:
            return
        weights = {g.name: g.weight for g in self.spec.groups}

        def plausible(g: str, _ts: int, kw: float) -> bool:
            w = weights.get(g, 1.0)
            return (kw / w if w > 0 else kw) <= self.max_kw

        self.state, dropped = drop_peaks(self.state, plausible)
        for g, ts, kw in dropped:
            w = weights.get(g, 1.0)
            self._reject(ts, kw / w if w > 0 else kw, "limit")
            self._ignore(ts)
        if dropped:
            self.seeded_day = None

    # --- persistence ------------------------------------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        return {
            "peaks": serialize.dump(self.state) if self.state else None,
            "profile": [[wd, h, v] for (wd, h), v in self.profile.items()],
            "bins": [[t, serialize.dump(m), serialize.dump(h)] for t, (m, h) in self._bins.items()],
            "done": self._done,
            "seeded_day": self.seeded_day,
            "ignored": sorted(self.ignored),
            "rejected": [list(r) for r in self.rejected],
        }

    def restore(self, d: Mapping[str, Any]) -> None:
        if d.get("peaks"):
            self.state = serialize.load(PeakState, d["peaks"])
        self.profile = {(int(wd), int(h)): float(v) for wd, h, v in d.get("profile") or []}
        self._bins = {
            int(t): (serialize.load(float, m), serialize.load(float, h)) for t, m, h in d.get("bins") or []
        }
        self._done = d.get("done")
        self.seeded_day = d.get("seeded_day")
        self.ignored = {int(t) for t in d.get("ignored") or []}
        self.rejected = deque(
            (tuple(r) for r in d.get("rejected") or [] if isinstance(r, list) and len(r) == 3),  # type: ignore[misc]
            maxlen=REJECTED_KEPT,
        )
        self._drop_outliers()

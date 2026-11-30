"""InputSampler: live state changes and recorder replay feed the same BinAccumulator path.

Each mapped entity becomes a bin column after unit conversion, the hot-water and ventilation mappings and
the blank filters. Indoor reports go to the TrainingBuffer and, live only, to the estimator.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter, TemperatureConverter

from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_COMPRESSOR_FREQ_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DEFROST_ENTITY,
    CONF_DEFROST_STATES,
    CONF_DM_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_ACTIVE_STATES,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_INTERVAL_MIN,
    CONF_MAX_FREQ_ENTITY,
    CONF_METER_ENTITY,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_SUPPLY_MEASURED_ENTITY,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MAX,
    CONF_VENTILATION_OK_MIN,
    CONF_VENTILATION_OK_STATES,
    OPTION_DEFAULTS,
)
from .core.bins import BinAccumulator, TrainingBuffer
from .core.defaults import BLANK_TOLERANCE_S, EST_Q_PRIOR, METER_GAP_MARGIN_S, REPLAY_DAYS, ZERO_BLANK_PREV_KW
from .core.health import DEFAULT_RULES, is_blank_state, validity_ok
from .core.identify import sensor_quantisation
from .core.types import HOUR_S
from .history import HistoryLoader

_LOGGER = logging.getLogger(__name__)

POWER_COLS = frozenset({"aux_kw", "p_hp_kw", "comp_kw", "meter_kw"})
_LTS_COLS = frozenset(
    {
        "t_out",
        "ts_calc",
        "ts_meas",
        "aux_kw",
        "p_hp_kw",
        "comp_kw",
        "freq",
        "max_freq",
        "dm",
        "meter_kw",
        "t_adj",
    }
)
_TEMP_COLS = frozenset({"t_out", "ts_calc", "ts_meas", "t_adj", "hw_temp"})
_INDOOR_RULE = DEFAULT_RULES["indoor"]
_DEFAULT_DEFROST_STATES = ("on", "defrost", "defrosting")


def _sources(options: Mapping[str, Any]) -> dict[str, list[tuple[str, str]]]:
    """entity_id -> [(column, kind)] for every mapped input."""
    supply_col = "ts_calc" if options.get(CONF_SUPPLY_KIND, "calculated") == "calculated" else "ts_meas"
    mapping = (
        (CONF_OUTDOOR_ENTITY, "t_out", "temp"),
        (CONF_SUPPLY_ENTITY, supply_col, "temp"),
        (CONF_SUPPLY_MEASURED_ENTITY, "ts_meas", "temp"),
        (CONF_ADJACENT_ENTITY, "t_adj", "temp"),
        (CONF_OUTPUT_ENTITY, "offset", "plain"),
        (CONF_AUX_POWER_ENTITY, "aux_kw", "power"),
        (CONF_POWER_ENTITY, "p_hp_kw", "power"),
        (CONF_COMPRESSOR_POWER_ENTITY, "comp_kw", "power"),
        (CONF_METER_ENTITY, "meter_kw", "meter"),
        (CONF_COMPRESSOR_FREQ_ENTITY, "freq", "plain"),
        (CONF_MAX_FREQ_ENTITY, "max_freq", "plain"),
        (CONF_DM_ENTITY, "dm", "plain"),
        (CONF_HW_ACTIVE_ENTITY, "hw", "hw"),
        (CONF_HW_TEMP_ENTITY, "hw_temp", "temp"),
        (CONF_VENTILATION_ENTITY, "vent_ok", "vent"),
        (CONF_DEFROST_ENTITY, "vent_ok", "defrost"),
    )
    out: dict[str, list[tuple[str, str]]] = {}
    for key, col, kind in mapping:
        if eid := options.get(key):
            out.setdefault(eid, []).append((col, kind))
    return out


def _float(state: Any) -> float | None:
    try:
        v = float(state)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class _BlankFilter:
    """One column: an unavailable spell, or a zero after > 0.3 kW on a power column, shorter than 120 s
    keeps the last value; a longer one takes effect from its start."""

    def __init__(self, power: bool) -> None:
        self.power = power
        self.last: float | None = None
        self.pending: tuple[int, float | None] | None = None  # (spell start, value if it lasts)

    def feed(self, ts: int, value: float | None) -> list[tuple[int, float | None]]:
        out = self.flush(ts)
        zero = self.power and value == 0 and self.last is not None and self.last > ZERO_BLANK_PREV_KW
        if value is None or zero:
            self.pending = (self.pending[0] if self.pending else ts, value)
            return out
        self.pending = None
        self.last = value
        out.append((ts, value))
        return out

    def flush(self, now: int) -> list[tuple[int, float | None]]:
        if self.pending is None or now - self.pending[0] < BLANK_TOLERANCE_S:
            return []
        start, value = self.pending
        self.pending = None
        if value is not None:
            self.last = value
        return [(start, value)]


class _Pipeline:
    """State events -> BinAccumulator columns and indoor reports; one instance live, one per replay."""

    def __init__(
        self,
        options: Mapping[str, Any],
        acc: BinAccumulator,
        buf: TrainingBuffer,
        units: Mapping[str, str | None],
        on_report: Callable[[str, int, float], None] | None,
    ) -> None:
        self.sources = _sources(options)
        self.indoor = list(options.get(CONF_INDOOR_ENTITIES) or [])
        self.validity = options.get(CONF_INDOOR_VALIDITY_ATTRIBUTE) or None
        hw_states = options.get(CONF_HW_ACTIVE_STATES) or OPTION_DEFAULTS[CONF_HW_ACTIVE_STATES]
        self.hw_states = {str(s).casefold() for s in hw_states}
        self.vent_states = {str(s).casefold() for s in options.get(CONF_VENTILATION_OK_STATES) or []}
        self.vent_range = (
            _float(options.get(CONF_VENTILATION_OK_MIN)),
            _float(options.get(CONF_VENTILATION_OK_MAX)),
        )
        defrost = options.get(CONF_DEFROST_STATES) or _DEFAULT_DEFROST_STATES
        self.defrost_states = {str(s).casefold() for s in defrost}
        self.acc, self.buf, self.units, self.on_report = acc, buf, units, on_report
        cols = {col for pairs in self.sources.values() for col, _ in pairs}
        self.filters = {col: _BlankFilter(col in POWER_COLS) for col in cols}
        self.indoor_state: dict[str, tuple[float | None, int | None]] = {e: (None, None) for e in self.indoor}
        self.vent: dict[str, bool | None] = {"vent": None, "defrost": None}
        self.meter_prev: tuple[int, float] | None = None
        interval_min = _float(options.get(CONF_INTERVAL_MIN)) or OPTION_DEFAULTS[CONF_INTERVAL_MIN]
        self.meter_gap_s = int(interval_min * 60) + METER_GAP_MARGIN_S

    @property
    def entity_ids(self) -> list[str]:
        return [*self.sources, *self.indoor]

    def pending(self) -> bool:
        return any(f.pending is not None for f in self.filters.values())

    def handle(self, eid: str, ts: int, state: Any, attrs: Mapping[str, Any] | None, floor: int = 0) -> None:
        """One state of `eid` at `ts` (None/unavailable/unknown = blank); columns start no earlier than
        `floor`, so a state set long before a replay or a restart holds from there."""
        blank = state is None or is_blank_state(str(state))
        if eid in self.indoor_state:
            self._indoor(eid, ts, None if blank else _float(state), attrs or {})
        ts = max(ts, floor)
        for col, kind in self.sources.get(eid, ()):
            value = None if blank else self._convert(eid, kind, ts, str(state))
            if kind in ("vent", "defrost"):
                self.vent[kind] = None if value is None else bool(value)
                value = self._vent_ok()
            self._emit(col, self.filters[col].feed(ts, value))

    def flush(self, now: int) -> None:
        for col, f in self.filters.items():
            self._emit(col, f.flush(now))

    def _emit(self, col: str, adds: list[tuple[int, float | None]]) -> None:
        for ts, value in adds:
            self.acc.add(col, ts, value)

    def _convert(self, eid: str, kind: str, ts: int, state: str) -> float | None:
        unit = self.units.get(eid)
        if kind == "hw":
            return 1.0 if state.casefold() in self.hw_states else 0.0
        if kind == "defrost":
            return 1.0 if state.casefold() in self.defrost_states else 0.0
        if kind == "vent" and self.vent_states:
            return 1.0 if state.casefold() in self.vent_states else 0.0
        value = _float(state)
        if value is None:
            return None
        if kind == "vent":
            lo, hi = self.vent_range
            return float((lo is None or value >= lo) and (hi is None or value <= hi))
        if kind == "temp" and unit in TemperatureConverter.VALID_UNITS and unit != UnitOfTemperature.CELSIUS:
            return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
        if kind == "meter" and unit in EnergyConverter.VALID_UNITS:
            return self._meter_power(ts, EnergyConverter.convert(value, unit, UnitOfEnergy.KILO_WATT_HOUR))
        if kind in ("power", "meter") and unit in PowerConverter.VALID_UNITS:
            return PowerConverter.convert(value, unit, UnitOfPower.KILO_WATT)
        return value

    def _meter_power(self, ts: int, kwh: float) -> float | None:
        """Mean kW since the previous reading of an energy meter.

        None on the first reading, a reset, or readings further apart than the tariff interval (+ 5 min): that
        energy belongs to a gap (HA down, data lost), not to the interval the next reading lands in.
        """
        prev, self.meter_prev = self.meter_prev, (ts, kwh)
        if prev is None or ts <= prev[0] or kwh < prev[1] or ts - prev[0] > self.meter_gap_s:
            return None
        return (kwh - prev[1]) / ((ts - prev[0]) / HOUR_S)

    def _vent_ok(self) -> float | None:
        vent, defrost = self.vent["vent"], self.vent["defrost"]
        if vent is False or defrost is True:
            return 0.0
        if vent is None and defrost is None:
            return None
        return 1.0

    def _indoor(self, eid: str, ts: int, value: float | None, attrs: Mapping[str, Any]) -> None:
        """A report: a changed valid value, or a valid value after an invalid spell ≥ 120 s."""
        last, invalid_since = self.indoor_state[eid]
        valid = (
            value is not None
            and _INDOOR_RULE.lo <= value <= _INDOOR_RULE.hi
            and validity_ok(attrs, self.validity)
        )
        if not valid:
            self.indoor_state[eid] = (last, invalid_since if invalid_since is not None else ts)
            return
        gap = invalid_since is not None and ts - invalid_since >= BLANK_TOLERANCE_S
        self.indoor_state[eid] = (value, None)
        if value != last or gap:
            self.buf.add_indoor(eid, ts, value)
            if self.on_report is not None:
                self.on_report(eid, ts, value)


def _replay(pipe: _Pipeline, states: Mapping[str, list[tuple[int, Any, Mapping | None]]], start: int,
            now: int) -> list[dict[str, float]]:  # fmt: skip
    """All recorded states through `pipe` in time order (executor); returns the completed bins."""
    events = sorted((ts, i, eid, st, a) for eid, rows in states.items() for i, (ts, st, a) in enumerate(rows))
    for ts, _, eid, state, attrs in events:
        pipe.handle(eid, ts, state, attrs, floor=start)
    pipe.flush(now)
    _LOGGER.debug("Replayed %d state events from %d entities", len(events), len(states))
    return pipe.acc.close_until(now)


class InputSampler:
    """Feeds the live BinAccumulator from state changes; `close` (quarter tick) moves bins to the buffer."""

    def __init__(
        self,
        hass: HomeAssistant,
        options: Mapping[str, Any],
        acc: BinAccumulator,
        buf: TrainingBuffer,
        on_indoor_report: Callable[[str, int, float], None],
    ) -> None:
        self.hass = hass
        self.options = options
        self.acc = acc
        self.buf = buf
        self._live = _Pipeline(options, acc, buf, self._units(), on_indoor_report)
        self._timer: CALLBACK_TYPE | None = None

    def _units(self) -> dict[str, str | None]:
        ids = [*_sources(self.options), *(self.options.get(CONF_INDOOR_ENTITIES) or [])]
        return {
            eid: (st.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if (st := self.hass.states.get(eid)) else None)
            for eid in ids
        }

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Seed the current states and listen for changes; returns the unsubscribe callback."""
        now = int(dt_util.utcnow().timestamp())
        saved = self.acc.saved_at
        if saved is not None and now - saved > BLANK_TOLERANCE_S:
            self.acc.blank_from(saved)  # unobserved while HA was down: unknown, not the old values held
        self.acc.saved_at = None
        self._live.units = self._units()
        on_report, self._live.on_report = self._live.on_report, None  # the seed is not a new report
        for eid in self._live.entity_ids:
            st = self.hass.states.get(eid)
            ts = int(st.last_updated_timestamp) if st else now
            self._live.handle(eid, ts, st.state if st else None, st.attributes if st else None, floor=now)
        self._live.on_report = on_report
        unsub = async_track_state_change_event(self.hass, self._live.entity_ids, self._on_state)

        @callback
        def stop() -> None:
            unsub()
            if self._timer is not None:
                self._timer()
                self._timer = None

        return stop

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        eid = event.data["entity_id"]
        if new is None:
            self._live.handle(eid, int(dt_util.utcnow().timestamp()), None, None)
        else:
            if (unit := new.attributes.get(ATTR_UNIT_OF_MEASUREMENT)) is not None:
                self._live.units[eid] = unit
            self._live.handle(eid, int(new.last_updated_timestamp), new.state, new.attributes)
        if self._live.pending() and self._timer is None:
            self._timer = async_call_later(self.hass, BLANK_TOLERANCE_S + 1, self._on_timer)

    @callback
    def _on_timer(self, now: Any) -> None:
        self._timer = None
        self._live.flush(int(dt_util.utcnow().timestamp()))
        if self._live.pending():
            self._timer = async_call_later(self.hass, BLANK_TOLERANCE_S + 1, self._on_timer)

    def note(self, col: str, ts: int, value: float | None) -> None:
        """Columns the coordinator owns: `wrote`, `mode_live`, `price`."""
        self.acc.add(col, ts, value)

    def close(self, now: int) -> list[dict[str, float]]:
        """Close completed bins (quarter tick) and append them to the training buffer."""
        self._live.flush(now)
        rows = self.acc.close_until(now)
        self.buf.extend(rows)
        return rows

    async def async_bootstrap(self, loader: HistoryLoader, since: int) -> None:
        """Replay the last min(10 d, since) of states through a fresh pipeline, then hourly LTS before it.

        The replay runs in the executor on its own buffer (it may hold a few hundred thousand states) and is
        merged into the shared buffer back in the event loop.
        """
        now = int(dt_util.utcnow().timestamp())
        start = max(since, now - REPLAY_DAYS * 86400)
        scratch = TrainingBuffer(self.buf.retain_days)
        replay = _Pipeline(self.options, BinAccumulator(self.acc.step), scratch, self._units(), None)
        with_attrs = list(replay.indoor) if replay.validity else []
        plain = [e for e in replay.entity_ids if e not in with_attrs]
        states = await loader.async_states(plain, start, now, attributes=False)
        states.update(await loader.async_states(with_attrs, start, now, attributes=True))
        rows = await self.hass.async_add_executor_job(_replay, replay, states, start, now)
        self.buf.extend(rows)
        ev = scratch.events()
        for eid, ts, value in zip(ev.sensor.tolist(), ev.t.tolist(), ev.value.tolist(), strict=True):
            self.buf.add_indoor(eid, ts, value)
        if since < start:
            await self._async_lts(loader, replay, since, start)

    async def _async_lts(self, loader: HistoryLoader, pipe: _Pipeline, since: int, until: int) -> None:
        """Hourly LTS means as 60-min rows; indoor hourly means become events when they move ≥ q/2."""
        cols = {eid: [c for c, _ in pairs if c in _LTS_COLS] for eid, pairs in pipe.sources.items()}
        ids = [eid for eid, c in cols.items() if c] + pipe.indoor
        units = {"temperature": UnitOfTemperature.CELSIUS, "power": UnitOfPower.KILO_WATT}
        stats = await loader.async_stats(ids, since, until, "hour", {"mean"}, units)
        rows: dict[int, dict[str, float]] = {}
        for eid, entries in stats.items():
            for col in cols.get(eid, []):
                for r in entries:
                    if r["mean"] is not None:
                        rows.setdefault(r["start"], {"t": r["start"]})[col] = float(r["mean"])
        self.buf.extend([rows[t] for t in sorted(rows)], step=HOUR_S)
        snapshot = self.buf.copy()
        quant = await self.hass.async_add_executor_job(lambda: sensor_quantisation(snapshot.events()))
        for eid in pipe.indoor:
            q = quant.get(eid, (EST_Q_PRIOR,))[0]
            last = None
            for r in stats.get(eid, []):
                mean = r["mean"]
                if mean is None:
                    continue
                if last is None or abs(mean - last) >= q / 2:
                    self.buf.add_indoor(eid, r["start"] + HOUR_S // 2, float(mean), extra_var=q**2 / 4)
                    last = mean

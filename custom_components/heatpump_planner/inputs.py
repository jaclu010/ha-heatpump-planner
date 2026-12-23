"""InputReader: entity states -> InputSnapshot with per-input health.

Every mapped input becomes a `Reading`. Short unavailable/unknown spells and short zero blanks on power
inputs hold the last value (the same rules the sampler applies to the bins); units are converted to °C/kW.
Staleness of the heat-pump inputs follows their source: a value that holds steady while its device keeps
reporting is current (liveness.SourceLiveness, core.health.effective_age) until it has been unchanged longer
than its kind allows (core.health.constant_max_s); indoor sensors keep their own age.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, STATE_ON, UnitOfPower, UnitOfTemperature
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, State, callback
from homeassistant.util.unit_conversion import EnergyConverter, PowerConverter, TemperatureConverter

from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_COMPRESSOR_FREQ_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DAY_RATE,
    CONF_DAY_RATE_ENTITY,
    CONF_DEFROST_ENTITY,
    CONF_DEFROST_STATES,
    CONF_DM_ENTITY,
    CONF_EARLY_START_ENTITY,
    CONF_FLOOR_ENTITIES,
    CONF_GRID_FEE_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_ACTIVE_STATES,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ADJUST,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_STALE_H,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_LARGE_LOAD_ENTITY,
    CONF_LOOP_ENTITIES,
    CONF_LOWER_ADJUST,
    CONF_LOWER_ENTITIES,
    CONF_LOWER_SETPOINT_ENTITIES,
    CONF_MAX_FREQ_ENTITY,
    CONF_METER_ENTITY,
    CONF_NIGHT_RATE,
    CONF_NIGHT_RATE_ENTITY,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_SUMMER_IDLE_TEMP,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_SUPPLY_MEASURED_ENTITY,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MAX,
    CONF_VENTILATION_OK_MIN,
    CONF_VENTILATION_OK_STATES,
    CONF_WORKDAY_ENTITY,
    OPTION_DEFAULTS,
    STALE_OPTION_KEYS,
)
from .core.defaults import CURVE_TS_MAX, CURVE_TS_MIN, INDOOR_STALE_H
from .core.health import (
    DEFAULT_RULES,
    HealthRule,
    constant_max_s,
    effective_age,
    evaluate,
    hold_through_blank,
    is_blank_state,
    is_zero_blank,
    space_heating,
    validity_ok,
)
from .core.types import HOUR_S, Health, Reading
from .liveness import SourceLiveness

_DEFROST_STATES = ("on", "defrost", "defrosting")
_ANY = HealthRule(None, -math.inf, math.inf)
NOT_CONFIGURED = Reading(None, Health.NOT_CONFIGURED, None, None)
# inputs whose staleness follows their source (`_sourced`); indoor and output keep their own age
_SOURCED_KEYS = (CONF_OUTDOOR_ENTITY, CONF_SUPPLY_ENTITY, CONF_SUPPLY_MEASURED_ENTITY, CONF_POWER_ENTITY,
                 CONF_COMPRESSOR_POWER_ENTITY, CONF_AUX_POWER_ENTITY, CONF_DM_ENTITY, CONF_MAX_FREQ_ENTITY,
                 CONF_COMPRESSOR_FREQ_ENTITY,
                 CONF_HW_TEMP_ENTITY, CONF_METER_ENTITY, CONF_ADJACENT_ENTITY)  # fmt: skip


@dataclass(frozen=True, slots=True)
class InputSnapshot:
    """All live inputs at one tick; `Reading.value` is in °C / kW (meter: kW, or kWh for energy meters)."""

    indoor: tuple[Reading, ...]
    outdoor: Reading
    supply: Reading
    output: Reading
    output_min: float
    output_max: float
    output_step: float
    power: Reading
    compressor: Reading
    aux: Reading
    dm: Reading
    max_freq: Reading
    hw_active: bool | None
    hw_temp: Reading
    meter: Reading
    adjacent: Reading
    vent_ok: bool | None
    early_start: bool
    workday_today: bool | None
    workday_tomorrow: bool | None
    rate_entities: dict[str, float | None]
    supply_measured: Reading = NOT_CONFIGURED
    freq: Reading = NOT_CONFIGURED  # v0.4.5: the compressor's running frequency (Hz)
    grid_fee: float | None = None
    large_load: bool = False
    missing: tuple[str, ...] = field(default=())  # configured entity ids without a state
    # v0.4 lower zone (empty when not configured): room sensors, floor sensors, loop opening 0..1 per loop
    lower: tuple[Reading, ...] = ()
    floor: tuple[Reading, ...] = ()
    loops: tuple[float | None, ...] = ()
    supply_is_measured: bool = False  # v0.4.7: the main supply entity is the measured supply

    def health(self) -> dict[str, Health]:
        """Health per input name (indoor as the best of its sensors). v0.4.7: also the optional inputs the fits
        use (OPTIONAL_INPUTS): the measured supply (the main supply when that one is measured), the compressor
        frequency and, with a lower zone, its loop states."""
        out = {
            name: getattr(self, name).health
            for name in ("outdoor", "supply", "output", "power", "compressor", "aux", "dm", "max_freq",
                         "hw_temp", "meter", "adjacent", "freq")
        }  # fmt: skip
        out["supply_measured"] = (
            self.supply.health if self.supply_is_measured else self.supply_measured.health
        )
        if self.indoor:
            out["indoor"] = (
                Health.OK if any(r.health == Health.OK for r in self.indoor) else self.indoor[0].health
            )
        else:
            out["indoor"] = Health.NOT_CONFIGURED
        if self.lower:  # v0.4: only when a lower zone is configured
            out["lower"] = (
                Health.OK if any(r.health == Health.OK for r in self.lower) else self.lower[0].health
            )
            if not self.loops:
                out["loops"] = Health.NOT_CONFIGURED
            else:
                out["loops"] = Health.OK if any(v is not None for v in self.loops) else Health.MISSING
        return out


# v0.4.7: optional inputs that sharpen the nightly fits -> the options step that sets them. Measured supply: the
# capacity fit (ts_meas; the calculated supply does not show where the pump stops reaching it); compressor
# frequency: the capacity fit and the live headroom; loop states: the lower zone's measured opening (g_low; else
# the thermostat model with the always-open share).
OPTIONAL_INPUTS: dict[str, str] = {"supply_measured": "heat_pump", "freq": "heat_pump", "loops": "lower_zone"}


def input_hints(health: Mapping[str, Any]) -> list[dict[str, str]]:
    """The optional inputs that are not configured, each with the options step that sets it."""
    return [
        {"input": key, "step": step}
        for key, step in OPTIONAL_INPUTS.items()
        if str(health.get(key, "")) == str(Health.NOT_CONFIGURED)
    ]


def _float(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class InputReader:
    """Reads the mapped entities synchronously (event loop, no I/O) and remembers last values for blanks."""

    def __init__(self, hass: HomeAssistant, options: Mapping[str, Any]) -> None:
        self.hass = hass
        self.options = options
        self._last: dict[str, tuple[float, float]] = {}  # entity -> (last good value, its last_reported)
        self.rules = {name: self._rule(name) for name in DEFAULT_RULES}
        sourced = [self._opt(key) for key in _SOURCED_KEYS]
        self.liveness = SourceLiveness(hass, sourced, anchor=self._opt(CONF_OUTPUT_ENTITY))
        self._memo: dict[str, float | None] = {}  # source -> newest report, per read
        # (ts_min, ts_max) of the heating curve; the runtime points this at the learned curve
        self.supply_clamps: Callable[[], tuple[float, float]] = lambda: (CURVE_TS_MIN, CURVE_TS_MAX)
        self._clamps = (CURVE_TS_MIN, CURVE_TS_MAX)
        self._heating = False  # space_heating() of the current read

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Follow entity-registry changes (device membership); returns the unsubscribe callback."""
        return self.liveness.async_start()

    def _rule(self, name: str) -> HealthRule:
        rule = DEFAULT_RULES[name]
        if name == "indoor":
            stale_h = float(self.options.get(CONF_INDOOR_STALE_H) or INDOOR_STALE_H)
            return dataclasses.replace(rule, max_age_s=stale_h * HOUR_S)
        key = STALE_OPTION_KEYS.get(name)
        if key and self.options.get(key) not in (None, ""):
            return dataclasses.replace(rule, max_age_s=float(self.options[key]) * 60)
        return rule

    def _opt(self, key: str) -> Any:
        value = self.options.get(key)
        return None if value in (None, "") else value

    def read(self, now: int) -> InputSnapshot:
        """Snapshot of every input at `now`."""
        opt = self._opt
        self._memo, self._clamps, self._heating = {}, self.supply_clamps(), False
        outdoor = self._sourced("outdoor", CONF_OUTDOOR_ENTITY, "temp", now)
        compressor = self._sourced("compressor", CONF_COMPRESSOR_POWER_ENTITY, "power", now)
        self._heating = space_heating(
            compressor.value if compressor.health == Health.OK else None,
            self._hw_off_s(now),
            outdoor.value if outdoor.health == Health.OK else None,
            float(opt(CONF_SUMMER_IDLE_TEMP) or OPTION_DEFAULTS[CONF_SUMMER_IDLE_TEMP]),
        )
        output = self._state(opt(CONF_OUTPUT_ENTITY))
        attrs = output.attributes if output else {}
        out_min = _float(attrs.get("min"))
        out_max = _float(attrs.get("max"))
        out_rule = HealthRule(
            None, out_min if out_min is not None else -math.inf, out_max if out_max is not None else math.inf
        )
        rates = {
            "day": self._rate(CONF_DAY_RATE_ENTITY, CONF_DAY_RATE),
            "night": self._rate(CONF_NIGHT_RATE_ENTITY, CONF_NIGHT_RATE),
        }
        indoor_ids = list(self.options.get(CONF_INDOOR_ENTITIES) or [])
        configured = [
            *indoor_ids,
            *(self.options.get(CONF_LOWER_ENTITIES) or []),
            *(self.options.get(CONF_LOWER_SETPOINT_ENTITIES) or []),
            *(self.options.get(CONF_FLOOR_ENTITIES) or []),
            *(self.options.get(CONF_LOOP_ENTITIES) or []),
            *(
                opt(k)
                for k in (CONF_OUTPUT_ENTITY, CONF_OUTDOOR_ENTITY, CONF_SUPPLY_ENTITY, CONF_POWER_ENTITY,
                          CONF_DM_ENTITY, CONF_AUX_POWER_ENTITY, CONF_COMPRESSOR_POWER_ENTITY, CONF_METER_ENTITY)
                if opt(k)
            ),
        ]  # fmt: skip
        return InputSnapshot(
            indoor=tuple(self._indoor(eid, now) for eid in indoor_ids),
            outdoor=outdoor,
            supply=self._sourced("supply", CONF_SUPPLY_ENTITY, "temp", now),
            output=self._reading(opt(CONF_OUTPUT_ENTITY), now, out_rule, "plain"),
            output_min=out_min if out_min is not None else -math.inf,
            output_max=out_max if out_max is not None else math.inf,
            output_step=_float(attrs.get("step")) or 1.0,
            power=self._sourced("power", CONF_POWER_ENTITY, "power", now),
            compressor=compressor,
            aux=self._sourced("aux", CONF_AUX_POWER_ENTITY, "power", now),
            dm=self._sourced("dm", CONF_DM_ENTITY, "plain", now),
            max_freq=self._sourced("max_freq", CONF_MAX_FREQ_ENTITY, "plain", now),
            hw_active=self._hw_active(),
            hw_temp=self._sourced("hw_temp", CONF_HW_TEMP_ENTITY, "temp", now),
            meter=self._sourced("meter", CONF_METER_ENTITY, "meter", now),
            adjacent=self._sourced("adjacent", CONF_ADJACENT_ENTITY, "temp", now),
            vent_ok=self._vent_ok(),
            early_start=self._is_on(opt(CONF_EARLY_START_ENTITY)) is True,
            workday_today=self._is_on(opt(CONF_WORKDAY_ENTITY)),
            workday_tomorrow=None,
            rate_entities=rates,
            supply_measured=self._sourced("supply", CONF_SUPPLY_MEASURED_ENTITY, "temp", now),
            freq=self._sourced("freq", CONF_COMPRESSOR_FREQ_ENTITY, "plain", now),
            grid_fee=self._number(opt(CONF_GRID_FEE_ENTITY)),
            large_load=self._is_on(opt(CONF_LARGE_LOAD_ENTITY)) is True,
            missing=tuple(eid for eid in configured if self.hass.states.get(eid) is None),
            lower=tuple(
                self._indoor(eid, now, CONF_LOWER_ADJUST)
                for eid in self.options.get(CONF_LOWER_ENTITIES) or []
            ),
            floor=tuple(self._indoor(eid, now) for eid in self.options.get(CONF_FLOOR_ENTITIES) or []),
            loops=tuple(self._loop(eid) for eid in self.options.get(CONF_LOOP_ENTITIES) or []),
            supply_is_measured=self.options.get(CONF_SUPPLY_KIND, "calculated") == "measured",
        )

    # --- helpers --------------------------------------------------------------------------------------------

    def _state(self, eid: str | None) -> State | None:
        return self.hass.states.get(eid) if eid else None

    def _number(self, eid: str | None) -> float | None:
        st = self._state(eid)
        return None if st is None else _float(st.state)

    def _rate(self, entity_key: str, value_key: str) -> float | None:
        if eid := self._opt(entity_key):
            return self._number(eid)
        return _float(self._opt(value_key))

    def _is_on(self, eid: str | None) -> bool | None:
        st = self._state(eid)
        if st is None or is_blank_state(st.state):
            return None
        return st.state == STATE_ON

    def _convert(self, st: State, kind: str) -> tuple[float | None, HealthRule | None]:
        """(value in °C/kW, rule override) of a numeric state."""
        value = _float(st.state)
        if value is None:
            return None, None
        unit = st.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
        if kind == "temp" and unit in TemperatureConverter.VALID_UNITS and unit != UnitOfTemperature.CELSIUS:
            return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS), None
        if kind in ("power", "meter") and unit in PowerConverter.VALID_UNITS:
            return PowerConverter.convert(value, unit, UnitOfPower.KILO_WATT), None
        if kind == "meter" and unit in EnergyConverter.VALID_UNITS:
            return value, _ANY  # energy meter: cumulative kWh, only staleness applies
        return value, None

    def _sourced(self, name: str, key: str, kind: str, now: int) -> Reading:
        """A heat-pump input whose staleness follows its source (see `_age`)."""
        return self._reading(self._opt(key), now, self.rules[name], kind, name)

    def _reading(self, eid: str | None, now: int, rule: HealthRule, kind: str, source: str | None = None
                 ) -> Reading:  # fmt: skip
        if not eid:
            return NOT_CONFIGURED
        st = self._state(eid)
        if st is None:
            return Reading(None, Health.MISSING, None, eid)
        value, override = self._convert(st, kind)
        rule = override or rule
        held_s = now - st.last_changed_timestamp
        last = self._last.get(eid)
        blank = value is None or (
            kind in ("power", "meter") and is_zero_blank(last[0] if last else None, value, held_s)
        )
        if blank:
            held = hold_through_blank(last[0] if last else None, held_s, rule) if last else None
            if held is None or last is None:
                return Reading(None, Health.MISSING, now - st.last_reported_timestamp, eid)
            age = self._age(eid, source, held, last[1], now)
            return Reading(held, evaluate(held, age, rule), age, eid)
        self._last[eid] = (value, st.last_reported_timestamp)
        age = self._age(eid, source, value, st.last_reported_timestamp, now)
        return Reading(value, evaluate(value, age, rule), age, eid)

    def _age(self, eid: str, source: str | None, value: float, reported: float, now: int) -> float:
        """Seconds since `reported`; for a sourced input the younger of that and its source's newest report,
        until `value` has been unchanged longer than its kind allows (core.health.constant_max_s)."""
        own = now - reported
        if source is None:
            return own
        newest = self.liveness.newest(eid, self._memo)
        source_age = None if newest is None else max(0.0, now - newest)
        cap = constant_max_s(source, value, heating=self._heating, supply_clamps=self._clamps)
        return effective_age(own, source_age, cap)

    def _loop(self, eid: str) -> float | None:
        """v0.4: one floor-heating loop's opening 0..1: on/off (binary or a heat-status state) or a PI output
        in % (0..100; a value ≤ 1 without a % unit counts as a fraction)."""
        st = self._state(eid)
        if st is None or is_blank_state(st.state):
            return None
        if st.state in (STATE_ON, "off", "true", "false", "heat", "heating", "idle"):
            return 1.0 if st.state in (STATE_ON, "true", "heat", "heating") else 0.0
        value = _float(st.state)
        if value is None:
            return None
        if st.attributes.get(ATTR_UNIT_OF_MEASUREMENT) == "%" or value > 1.0:
            value /= 100.0
        return min(max(value, 0.0), 1.0)

    def _indoor(self, eid: str, now: int, adjust_key: str = CONF_INDOOR_ADJUST) -> Reading:
        """Indoor reading; a state failing the validity attribute counts as MISSING."""
        st = self._state(eid)
        validity = self._opt(CONF_INDOOR_VALIDITY_ATTRIBUTE)
        if st is not None and not is_blank_state(st.state) and not validity_ok(st.attributes, validity):
            return Reading(None, Health.MISSING, now - st.last_reported_timestamp, eid)
        rule = self.rules["indoor"]
        stale_s = indoor_adjust_for(self.options, eid, adjust_key)[2]
        if stale_s is not None:
            rule = dataclasses.replace(rule, max_age_s=stale_s)
        return self._reading(eid, now, rule, "temp")

    def _hw_active(self) -> bool | None:
        st = self._state(self._opt(CONF_HW_ACTIVE_ENTITY))
        if st is None or is_blank_state(st.state):
            return None
        states = self.options.get(CONF_HW_ACTIVE_STATES) or OPTION_DEFAULTS[CONF_HW_ACTIVE_STATES]
        return st.state.casefold() in {str(s).casefold() for s in states}

    def _hw_off_s(self, now: int) -> float | None:
        """Seconds since the hot-water entity last changed while it shows no hot water; None while hot water
        runs or is unknown."""
        st = self._state(self._opt(CONF_HW_ACTIVE_ENTITY))
        if st is None or self._hw_active() is not False:
            return None
        return now - st.last_changed_timestamp

    def _vent_ok(self) -> bool | None:
        """Ventilation within its normal range and no defrost; None when neither is mapped or known."""
        vent: bool | None = None
        if (st := self._state(self._opt(CONF_VENTILATION_ENTITY))) is not None and not is_blank_state(
            st.state
        ):
            ok_states = {str(s).casefold() for s in self.options.get(CONF_VENTILATION_OK_STATES) or []}
            if ok_states:
                vent = st.state.casefold() in ok_states
            elif (value := _float(st.state)) is not None:
                lo, hi = (
                    _float(self._opt(CONF_VENTILATION_OK_MIN)),
                    _float(self._opt(CONF_VENTILATION_OK_MAX)),
                )
                vent = (lo is None or value >= lo) and (hi is None or value <= hi)
        defrost: bool | None = None
        if (st := self._state(self._opt(CONF_DEFROST_ENTITY))) is not None and not is_blank_state(st.state):
            states = self.options.get(CONF_DEFROST_STATES) or _DEFROST_STATES
            defrost = st.state.casefold() in {str(s).casefold() for s in states}
        if vent is False or defrost is True:
            return False
        return None if vent is None and defrost is None else True


def indoor_adjust_for(options: Mapping[str, Any], entity_id: str, key: str = CONF_INDOOR_ADJUST
                      ) -> tuple[float, float, float | None]:  # fmt: skip
    """(comfort offset K, zone weight, stale override s or None) of one indoor sensor (option
    `indoor_adjust`, or `lower_adjust` for the lower zone); the defaults 0, 1 and None without settings."""
    cfg = (options.get(key) or {}).get(entity_id) or {}
    stale = cfg.get("stale_min")
    offset, weight = cfg.get("offset"), cfg.get("weight")
    return (
        float(offset) if offset is not None else 0.0,
        float(weight) if weight is not None else 1.0,
        float(stale) * 60 if stale else None,
    )

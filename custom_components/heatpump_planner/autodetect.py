"""Input suggestions from the output entity's device. Suggestions only; never blocks setup.

Candidates are the output device's entities, then entities without a device that share the device's object-id
prefix (template sensors such as a summed el-power). Each candidate is assigned to the first rule whose
keywords, exclusions, domain and unit/device class fit. Per key the best candidate wins: one whose state is a
usable value, then a device entity, then the earlier keyword group, then the entity id.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_conversion import PowerConverter, TemperatureConverter

from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_COMPRESSOR_FREQ_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DM_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_TEMP_ENTITY,
    CONF_MAX_FREQ_ENTITY,
    CONF_OFFSET_GAIN_HINT,
    CONF_OUTDOOR_ENTITY,
    CONF_POWER_ENTITY,
    CONF_SUPPLY_ENTITY,
    CONF_SUPPLY_KIND,
    CONF_SUPPLY_MEASURED_ENTITY,
)
from .core.health import is_blank_state
from .liveness import device_prefixes, prefix_match

NIBE_GAIN_HINT = 1.6
EXHAUST_AIR_MODELS = ("f750", "f730", "f470", "s735")
_CALCULATED = "supply_calculated"
_MEASURED = "supply_measured"
_TOKEN_MAX = 5  # keywords this short (e.g. "bt1") must match a whole token, not a substring
_DOMAINS = ("sensor", "binary_sensor", "select")
_COUNTER_STATE_CLASSES = frozenset({"total", "total_increasing"})
_FREQ_UNITS = frozenset({"Hz", "hz", "kHz", "rpm"})
# settings, counters and statistics are never a live measurement
_NOT_LIVE = ("setting", "inställning", "operating_time", "drifttid", "energy", "energi", "starts", "total",
             "average", "mean", "medel")  # fmt: skip
_LIMITS = ("max", "min", "limit", "fuse")


@dataclass(frozen=True)
class _Rule:
    key: str
    groups: tuple[tuple[str, ...], ...]  # in preference order; all words of one group must match
    kind: str  # temp | power | freq | number | state
    excluded: tuple[str, ...] = ()
    domains: tuple[str, ...] = ("sensor",)


# First fitting rule wins per entity: calculated supply before measured, max frequency before compressor frequency.
RULES: tuple[_Rule, ...] = (
    _Rule(_CALCULATED, (("calculated",), ("beräknad",)), "temp", (*_NOT_LIVE, *_LIMITS, "cooling", "kyla")),
    _Rule(_MEASURED, (("supply",), ("framledning",), ("bt2",), ("bt61",)), "temp",
          (*_NOT_LIVE, *_LIMITS, "cooling", "kyla", "return", "retur", "setpoint", "air")),
    _Rule(CONF_OUTDOOR_ENTITY, (("outdoor",), ("utomhus",), ("bt1",)), "temp", _NOT_LIVE),
    _Rule(CONF_COMPRESSOR_POWER_ENTITY, (("compressor", "power"),), "power", (*_NOT_LIVE, *_LIMITS)),
    _Rule(CONF_POWER_ENTITY, (("eleffekt",), ("electrical_power",)), "power", (*_NOT_LIVE, *_LIMITS)),
    _Rule(CONF_AUX_POWER_ENTITY, (("int_el_add",), ("tillsats",), ("elpatron",), ("add_power",)), "power",
          (*_NOT_LIVE, *_LIMITS)),
    _Rule(CONF_DM_ENTITY, (("degree_minutes",), ("gradminuter",)), "number",
          (*_NOT_LIVE, "start", "stop", "diff", "addition")),
    _Rule(CONF_MAX_FREQ_ENTITY, (("current_max_freq",), ("43123",), ("max_freq",), ("max_compressor_freq",)),
          "freq", (*_NOT_LIVE, "min")),
    _Rule(CONF_COMPRESSOR_FREQ_ENTITY, (("compressor_frequency",),), "freq", (*_NOT_LIVE, *_LIMITS)),
    _Rule(CONF_HW_ACTIVE_ENTITY, (("priority",), ("prio",)), "state", ("setting", "time"), _DOMAINS),
    _Rule(CONF_HW_TEMP_ENTITY, (("bt7",), ("hot_water_top",), ("bt6",), ("hot_water_load",)), "temp",
          (*_NOT_LIVE, "start", "stop", "target")),
    _Rule(CONF_ADJACENT_ENTITY, (("bt50",), ("room_temperature",)), "temp",
          (*_NOT_LIVE, "target", "desired", "setpoint")),
)  # fmt: skip


@dataclass(frozen=True)
class _Candidate:
    entity_id: str
    name: str | None
    on_device: bool
    state: str | None  # None: no state (registry only)
    unit: str | None
    device_class: str | None
    state_class: str | None


def _text(entity_id: str, name: str | None) -> str:
    """Lower-cased entity id plus name, words joined by underscores."""
    return re.sub(r"[\s.\-]+", "_", f"{entity_id} {name or ''}".lower())


def _has(text: str, word: str) -> bool:
    if len(word) <= _TOKEN_MAX and word.isalnum():
        return word in re.split(r"[^a-z0-9åäö]+", text)
    return word in text


def _group(text: str, rule: _Rule) -> int | None:
    """Index of the first keyword group of `rule` matching `text`; None when excluded or unmatched."""
    if any(_has(text, w) for w in rule.excluded):
        return None
    return next((i for i, group in enumerate(rule.groups) if all(_has(text, w) for w in group)), None)


def _number(state: Any) -> float | None:
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _fits(kind: str, c: _Candidate) -> bool:
    """Unit, device class and state class suit the input kind (temperature, power, frequency, plain number)."""
    if kind == "state":
        return True
    if c.state_class in _COUNTER_STATE_CLASSES:
        return False
    if kind == "temp":
        return (c.unit in TemperatureConverter.VALID_UNITS) if c.unit else c.device_class == "temperature"
    if kind == "power":
        return (c.unit in PowerConverter.VALID_UNITS) if c.unit else c.device_class == "power"
    if kind == "freq":
        return (c.unit is None or c.unit in _FREQ_UNITS) and c.device_class in (None, "frequency")
    return c.device_class not in ("duration", "energy", "power", "temperature", "timestamp")  # number


def _valid(kind: str, c: _Candidate) -> bool:
    """The current state is usable: a number for numeric kinds, any known state for `state`."""
    if c.state is None or is_blank_state(c.state):
        return False
    return kind == "state" or _number(c.state) is not None


def _from_state(hass: HomeAssistant, entity_id: str, on_device: bool, entry: er.RegistryEntry | None
                ) -> _Candidate:  # fmt: skip
    st = hass.states.get(entity_id)
    if st is not None:
        attrs: dict[str, Any] = dict(st.attributes)
        return _Candidate(
            entity_id,
            (entry.original_name or entry.name) if entry else attrs.get("friendly_name"),
            on_device,
            st.state,
            attrs.get(ATTR_UNIT_OF_MEASUREMENT),
            attrs.get(ATTR_DEVICE_CLASS),
            attrs.get("state_class"),
        )
    caps = (entry.capabilities or {}) if entry else {}
    return _Candidate(
        entity_id,
        (entry.original_name or entry.name) if entry else None,
        on_device,
        None,
        entry.unit_of_measurement if entry else None,
        (entry.device_class or entry.original_device_class) if entry else None,
        caps.get("state_class"),
    )


def _candidates(hass: HomeAssistant, output_entity_id: str) -> list[_Candidate]:
    """The output device's entities and device-less entities sharing its object-id prefix; without a device,
    the entities sharing the output's own object-id prefix."""
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(output_entity_id)
    out: list[_Candidate] = []
    if entry is not None and entry.device_id:
        for e in er.async_entries_for_device(ent_reg, entry.device_id):
            if e.entity_id != output_entity_id and e.domain in _DOMAINS:
                out.append(_from_state(hass, e.entity_id, True, e))
        prefixes = device_prefixes(hass, entry.device_id)
        on_device = {c.entity_id for c in out}
    else:
        prefixes = (output_entity_id.partition(".")[2].rpartition("_")[0],)
        on_device = set()
    if not any(prefixes):
        return out
    for st in hass.states.async_all(_DOMAINS):
        eid = st.entity_id
        if eid == output_entity_id or eid in on_device or not prefix_match(eid, prefixes):
            continue
        other = ent_reg.async_get(eid)
        if entry is not None and entry.device_id and other is not None and other.device_id:
            continue  # another device's entity
        out.append(_from_state(hass, eid, False, other))
    return out


def suggest_inputs(hass: HomeAssistant, output_entity_id: str) -> dict[str, str]:
    """Suggested option values (entity ids, plus `supply_kind`) found next to the output entity."""
    best: dict[str, tuple[tuple[bool, bool, int, str], str]] = {}
    for c in _candidates(hass, output_entity_id):
        domain = c.entity_id.partition(".")[0]
        text = _text(c.entity_id, c.name)
        for rule in RULES:
            if domain not in rule.domains or (group := _group(text, rule)) is None or not _fits(rule.kind, c):
                continue
            rank = (not _valid(rule.kind, c), not c.on_device, group, c.entity_id)
            if rule.key not in best or rank < best[rule.key][0]:
                best[rule.key] = (rank, c.entity_id)
            break
    found = {key: eid for key, (_, eid) in best.items()}
    out = {k: v for k, v in found.items() if k not in (_CALCULATED, _MEASURED)}
    if calculated := found.get(_CALCULATED):
        out[CONF_SUPPLY_ENTITY], out[CONF_SUPPLY_KIND] = calculated, "calculated"
        if measured := found.get(_MEASURED):
            out[CONF_SUPPLY_MEASURED_ENTITY] = measured
    elif measured := found.get(_MEASURED):
        out[CONF_SUPPLY_ENTITY], out[CONF_SUPPLY_KIND] = measured, "measured"
    return out


def is_exhaust_air(hass: HomeAssistant, output_entity_id: str) -> bool:
    """True when the output's device model (or, without a device, its entity id) names a NIBE exhaust-air pump."""
    text = output_entity_id.lower()
    entry = er.async_get(hass).async_get(output_entity_id)
    if entry is not None and entry.device_id and (device := dr.async_get(hass).async_get(entry.device_id)):
        text = f"{device.model or ''} {device.name or ''}".lower()
    return any(m in text for m in EXHAUST_AIR_MODELS)


def suggest_gain_hint(hass: HomeAssistant, output_entity_id: str) -> dict[str, float]:
    """NIBE curves move the supply about 1.6 °C per offset step."""
    entry = er.async_get(hass).async_get(output_entity_id)
    device = dr.async_get(hass).async_get(entry.device_id) if entry is not None and entry.device_id else None
    manufacturer = (device.manufacturer or "") if device else ""
    return (
        {CONF_OFFSET_GAIN_HINT: NIBE_GAIN_HINT}
        if "nibe" in f"{output_entity_id} {manufacturer}".lower()
        else {}
    )


def suggest_pump_type(hass: HomeAssistant) -> str:
    """`exhaust_air` when a number entity belongs to a NIBE exhaust-air pump (the output is picked in the same
    form, so every candidate output is checked), else `other`."""
    numbers = hass.states.async_entity_ids(["number", "input_number"])
    return "exhaust_air" if any(is_exhaust_air(hass, eid) for eid in numbers) else "other"

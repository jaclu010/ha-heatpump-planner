"""Input suggestions from the output entity's device. Suggestions only; never blocks setup."""

from __future__ import annotations

import re

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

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

NIBE_GAIN_HINT = 1.6
EXHAUST_AIR_MODELS = ("f750", "f730", "f470", "s735")
_CALCULATED = "supply_calculated"
_MEASURED = "supply_measured"
_TOKEN_MAX = 5  # keywords this short (e.g. "bt1") must match a whole token, not a substring

# (key, keyword groups (any group may match; all words in a group must match), excluded words); first match
# wins per entity. Max frequency comes before compressor frequency: "max_compressor_frequency" holds both.
RULES: tuple[tuple[str, tuple[tuple[str, ...], ...], tuple[str, ...]], ...] = (
    (_CALCULATED, (("calculated",), ("beräknad",)), ()),
    (_MEASURED, (("supply",), ("framledning",), ("bt2",), ("bt61",)), ()),
    (CONF_OUTDOOR_ENTITY, (("outdoor",), ("utomhus",), ("bt1",)), ("average",)),
    (CONF_COMPRESSOR_POWER_ENTITY, (("compressor", "power"),), ()),
    (CONF_POWER_ENTITY, (("eleffekt",), ("electrical_power",)), ("total",)),
    (CONF_AUX_POWER_ENTITY, (("int_el_add",), ("tillsats",), ("elpatron",), ("add_power",)), ()),
    (CONF_DM_ENTITY, (("degree_minutes",), ("gradminuter",)), ()),
    (CONF_MAX_FREQ_ENTITY, (("max_freq",), ("max_compressor_freq",), ("43123",)), ()),
    (CONF_COMPRESSOR_FREQ_ENTITY, (("compressor_frequency",),), ()),
    (CONF_HW_ACTIVE_ENTITY, (("priority",), ("prio",)), ()),
    (CONF_HW_TEMP_ENTITY, (("bt7",), ("hot_water_top",)), ()),
    (CONF_ADJACENT_ENTITY, (("bt50",), ("room_temperature",)), ()),
)
_DOMAINS = {CONF_HW_ACTIVE_ENTITY: ("sensor", "binary_sensor", "select")}


def _text(entity_id: str, name: str | None) -> str:
    """Lower-cased entity id plus name, words joined by underscores."""
    return re.sub(r"[\s.\-]+", "_", f"{entity_id} {name or ''}".lower())


def _has(text: str, word: str) -> bool:
    if len(word) <= _TOKEN_MAX and word.isalnum():
        return word in re.split(r"[^a-z0-9åäö]+", text)
    return word in text


def _match(text: str, groups: tuple[tuple[str, ...], ...], excluded: tuple[str, ...]) -> bool:
    if any(_has(text, w) for w in excluded):
        return False
    return any(all(_has(text, w) for w in group) for group in groups)


def _candidates(hass: HomeAssistant, output_entity_id: str) -> list[tuple[str, str | None]]:
    """(entity_id, name) of the output's device; without a device, entities sharing its object-id prefix."""
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get(output_entity_id)
    if entry is not None and entry.device_id:
        return sorted(
            (e.entity_id, e.original_name or e.name)
            for e in er.async_entries_for_device(ent_reg, entry.device_id)
            if e.entity_id != output_entity_id
        )
    object_id = output_entity_id.partition(".")[2]
    prefix = object_id.rpartition("_")[0]
    if not prefix:
        return []
    return sorted(
        (s.entity_id, s.attributes.get("friendly_name"))
        for s in hass.states.async_all()
        if s.entity_id != output_entity_id and s.object_id.startswith(f"{prefix}_")
    )


def suggest_inputs(hass: HomeAssistant, output_entity_id: str) -> dict[str, str]:
    """Suggested option values (entity ids, plus `supply_kind`) found next to the output entity."""
    found: dict[str, str] = {}
    for entity_id, name in _candidates(hass, output_entity_id):
        domain = entity_id.partition(".")[0]
        text = _text(entity_id, name)
        for key, groups, excluded in RULES:
            if domain not in _DOMAINS.get(key, ("sensor",)) or not _match(text, groups, excluded):
                continue
            found.setdefault(key, entity_id)
            break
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

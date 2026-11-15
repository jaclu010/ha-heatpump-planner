"""Source liveness: is the device behind an input still reporting?

MQTT sensors (and other push sources) do not write a state when value and attributes are unchanged, so an
entity's `last_reported` stops moving while its value holds steady. The newest report among the sensors of the
same device and integration shows whether the source itself is alive (core.health.effective_age).

Sources: an entity with a device uses the sensor and binary_sensor entities of that device from the same config
entry (helpers attached to the device do not count, nor do number/select entities that HA may set itself). An
entity without a device (a template sensor such as a summed el-power) uses the device whose object-id prefix it
shares (`device_prefixes`), among the devices of the output and the inputs; otherwise only its own reports count.
Only sensors that hold a value count: a sibling turning unavailable is no sign of life. When the whole source is
blank (an MQTT reload) it was alive until it went blank, so values held through the reload (the blank tolerance)
stay current instead of falling back to their own, possibly hours old, report.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from .core.health import is_blank_state

LIVENESS_DOMAINS = frozenset({"sensor", "binary_sensor"})


def common_prefix(object_ids: Iterable[str]) -> str:
    """Longest prefix of whole `_` tokens shared by all object ids ('' if none); one id gives all but its last
    token, e.g. ["hp1_bt1_outdoor", "hp1_offset"] -> "hp1"."""
    tokens = [o.split("_") for o in object_ids]
    if not tokens:
        return ""
    first = tokens[0]
    n = len(first) - 1 if len(tokens) == 1 else len(first)
    for other in tokens[1:]:
        k = 0
        while k < min(n, len(other)) and other[k] == first[k]:
            k += 1
        n = k
    return "_".join(first[:n])


def majority_prefix(object_ids: Iterable[str]) -> str:
    """`common_prefix` of the object ids that share the most common first token, when they are more than half:
    one renamed entity does not erase the device's prefix ('' without such a majority)."""
    ids = list(object_ids)
    firsts = Counter(o.split("_", 1)[0] for o in ids)
    if not firsts:
        return ""
    token, count = firsts.most_common(1)[0]
    if 2 * count <= len(ids):
        return ""
    return common_prefix(o for o in ids if o.split("_", 1)[0] == token)


def device_prefixes(hass: HomeAssistant, device_id: str) -> tuple[str, ...]:
    """Object-id prefixes of a device's entities, e.g. ("hp1",) for sensor.hp1_* and number.hp1_*: the majority
    prefix of its entity ids and the slugs of its names, which HA uses for new entity ids."""
    ent_reg, device = er.async_get(hass), dr.async_get(hass).async_get(device_id)
    entries = er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=True)
    found = [majority_prefix(e.entity_id.partition(".")[2] for e in entries)]
    if device is not None:
        found += [slugify(name) for name in (device.name_by_user, device.name) if name]
    return tuple(dict.fromkeys(p for p in found if p))


def prefix_match(entity_id: str, prefixes: Iterable[str]) -> int:
    """Length of the longest of `prefixes` that `entity_id`'s object id starts with (plus `_`); 0 for none."""
    object_id = entity_id.partition(".")[2]
    return max((len(p) for p in prefixes if p and object_id.startswith(f"{p}_")), default=0)


class SourceLiveness:
    """Newest report of each input's source. Groups are built lazily from the entity registry and rebuilt
    after a registry change; a lookup is a few state reads per device and tick (event loop, no I/O)."""

    def __init__(self, hass: HomeAssistant, entity_ids: Iterable[str | None], anchor: str | None) -> None:
        self.hass = hass
        self._anchor = anchor
        self._tracked = tuple(dict.fromkeys(e for e in (anchor, *entity_ids) if e))
        self._keys: dict[str, str] | None = None  # tracked entity -> group key
        self._members: dict[str, tuple[str, ...]] = {}  # group key -> source entities

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Rebuild the groups after entity-registry changes; returns the unsubscribe callback."""
        return self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._invalidate)

    @callback
    def _invalidate(self, _event: Event | None = None) -> None:
        self._keys = None

    def newest(self, entity_id: str, memo: dict[str, float | None]) -> float | None:
        """Newest `last_reported` timestamp of `entity_id`'s source among sensors holding a value, or when none
        does, the moment the source went blank; None when the entity has no known source. `memo` caches one
        value per source for the current tick."""
        if self._keys is None:
            self._build()
        key = (self._keys or {}).get(entity_id)
        if key is None:
            return None
        if key not in memo:
            states = [st for eid in self._members[key] if (st := self.hass.states.get(eid)) is not None]
            live = [st.last_reported_timestamp for st in states if not is_blank_state(st.state)]
            memo[key] = max(live or [st.last_changed_timestamp for st in states], default=None)
        return memo[key]

    def _build(self) -> None:
        ent_reg = er.async_get(self.hass)
        keys: dict[str, str] = {}
        members: dict[str, tuple[str, ...]] = {}
        prefixes: dict[str, tuple[str, ...]] = {}
        loose: list[str] = []
        anchor_key = None
        for eid in self._tracked:
            entry = ent_reg.async_get(eid)
            if entry is None or not entry.device_id:
                loose.append(eid)
                continue
            source = entry.config_entry_id or entry.platform
            key = f"{entry.device_id}/{source}"
            if key not in members:
                members[key] = tuple(
                    e.entity_id
                    for e in er.async_entries_for_device(ent_reg, entry.device_id)
                    if e.domain in LIVENESS_DOMAINS and (e.config_entry_id or e.platform) == source
                )
                prefixes[key] = device_prefixes(self.hass, entry.device_id)
            keys[eid] = key
            if eid == self._anchor:
                anchor_key = key
        for eid in loose:
            # longest prefix; on a tie the output's source, then the larger group (helpers on the same device)
            matching = [
                (n, k == anchor_key, len(members[k]), k)
                for k, p in prefixes.items()
                if (n := prefix_match(eid, p))
            ]
            if matching:
                keys[eid] = max(matching)[3]
        self._keys, self._members = keys, members

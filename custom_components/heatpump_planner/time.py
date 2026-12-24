"""Quiet-night times; stored as "HH:MM:SS", out-of-range values fall back in the planner."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import time
from typing import Any

from homeassistant.components.time import TimeEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import SETTING_QUIET_END_WEEKDAY, SETTING_QUIET_END_WEEKEND, SETTING_QUIET_START
from .core import defaults as d
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry

_LOGGER = logging.getLogger(__name__)

# key -> (allowed minutes after midnight, the planner's fallback)
ALLOWED = {
    SETTING_QUIET_START: (d.QUIET_START_ALLOWED, d.QUIET_START_MIN),
    SETTING_QUIET_END_WEEKDAY: (d.QUIET_END_ALLOWED, d.QUIET_END_WEEKDAY_MIN),
    SETTING_QUIET_END_WEEKEND: (d.QUIET_END_ALLOWED, d.QUIET_END_WEEKDAY_MIN),
}


def fallback_notes(settings: Mapping[str, Any]) -> list[str]:
    """Status notes for quiet times the planner replaces (start -> 22:00, ends -> 06:00)."""
    notes = []
    for key, ((lo, hi), _) in ALLOWED.items():
        t = dt_util.parse_time(str(settings.get(key) or ""))
        if t is not None and not lo <= t.hour * 60 + t.minute <= hi:
            notes.append(f"{key}_fallback")
    return notes


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(SettingTime(coordinator, key) for key in ALLOWED)


class SettingTime(PlannerEntity, TimeEntity):
    """A local time of day."""

    _attr_entity_category = EntityCategory.CONFIG  # v0.4.7

    @property
    def native_value(self) -> time | None:
        value = self.coordinator.settings.get(self._attr_translation_key or "")
        return dt_util.parse_time(str(value)) if value else None

    async def async_set_value(self, value: time) -> None:
        key = self._attr_translation_key or ""
        if fallback_notes({key: value.isoformat()}):
            fallback = ALLOWED[key][1]
            _LOGGER.warning("%s %s is outside the allowed range; the planner uses %02d:%02d instead",
                            key, value.strftime("%H:%M"), fallback // 60, fallback % 60)  # fmt: skip
        await self.coordinator.async_set_setting(key, value.strftime("%H:%M:%S"))

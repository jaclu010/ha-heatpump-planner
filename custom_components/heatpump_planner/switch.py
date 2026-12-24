"""Runtime switches: night settings, quiet night, no boosting at night, hot-water boosting, power tariff.

v0.4.5: "quiet_night" (unique id kept) applies the night target only; "night_quiet" is the quiet night (no
boosting in the same night times, together with "quiet_no_boost").
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    CONF_HW_OUTPUT_ENTITY,
    SETTING_HW_BOOST_ENABLED,
    SETTING_NIGHT_QUIET,
    SETTING_QUIET_NIGHT,
    SETTING_QUIET_NO_BOOST,
    SETTING_TARIFF_ACTIVE,
)
from .coordinator import PlannerCoordinator
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry

# v0.4.7: all settings are configuration entities (the device page groups them; ids unchanged)
QUIET_NIGHT = SwitchEntityDescription(key=SETTING_QUIET_NIGHT, entity_category=EntityCategory.CONFIG)
NIGHT_QUIET = SwitchEntityDescription(key=SETTING_NIGHT_QUIET, entity_category=EntityCategory.CONFIG)
QUIET_NO_BOOST = SwitchEntityDescription(key=SETTING_QUIET_NO_BOOST, entity_category=EntityCategory.CONFIG)
HW_BOOST = SwitchEntityDescription(key=SETTING_HW_BOOST_ENABLED, entity_category=EntityCategory.CONFIG)
TARIFF_ACTIVE = SwitchEntityDescription(key=SETTING_TARIFF_ACTIVE, entity_category=EntityCategory.CONFIG)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    rt = entry.runtime_data
    descriptions = [QUIET_NIGHT, NIGHT_QUIET, QUIET_NO_BOOST]
    if rt.options.get(CONF_HW_OUTPUT_ENTITY):
        descriptions.append(HW_BOOST)
    if rt.tariff.spec is not None:
        descriptions.append(TARIFF_ACTIVE)
    async_add_entities(SettingSwitch(rt.coordinator, desc) for desc in descriptions)


class SettingSwitch(PlannerEntity, SwitchEntity):
    """An on/off planner setting."""

    def __init__(self, coordinator: PlannerCoordinator, description: SwitchEntityDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.settings.get(self.entity_description.key))

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_setting(self.entity_description.key, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_setting(self.entity_description.key, False)

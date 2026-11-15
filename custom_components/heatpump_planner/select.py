"""Mode select: off / shadow / live."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import PlannerCoordinator
from .core.types import Mode
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([ModeSelect(entry.runtime_data.coordinator, "mode")])


class ModeSelect(PlannerEntity, SelectEntity):
    """Planner mode; persisted in PlannerStore, a change replans (leaving live releases)."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlannerCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_options = [str(m) for m in Mode]

    @property
    def current_option(self) -> str:
        return str(self.coordinator.mode)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_mode(Mode(option))

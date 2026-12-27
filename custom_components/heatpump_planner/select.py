"""Mode selects: off / shadow / live (the planner, the floor heating, the heater and hot water)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import heater_configured, hw_control_configured, lower_configured
from .coordinator import PlannerCoordinator
from .core.types import Mode
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities: list[SelectEntity] = [ModeSelect(coordinator, "mode")]
    if lower_configured(coordinator.options):
        entities.append(LowerControlSelect(coordinator, "lower_control"))
    if heater_configured(coordinator.options):
        entities.append(HeaterControlSelect(coordinator, "heater_control"))
    if hw_control_configured(coordinator.options):
        entities.append(HotWaterControlSelect(coordinator, "hw_control"))
    async_add_entities(entities)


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


class LowerControlSelect(PlannerEntity, SelectEntity):
    """v0.4 floor-heating setpoint control: off / shadow / live (default shadow). Independent of the planner
    mode, but live writes only while the planner is live too; leaving live releases to the fallback."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlannerCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_options = [str(m) for m in Mode]

    @property
    def current_option(self) -> str:
        return str(self.coordinator.lower_mode)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_lower_mode(Mode(option))


class HeaterControlSelect(PlannerEntity, SelectEntity):
    """v0.4.2 heater max-power control: off / shadow / live (default shadow). Live writes only while the
    planner is live too; leaving live releases the heater to its nominal power."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlannerCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_options = [str(m) for m in Mode]

    @property
    def current_option(self) -> str:
        return str(self.coordinator.heater_mode)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_heater_mode(Mode(option))


class HotWaterControlSelect(PlannerEntity, SelectEntity):
    """v0.4.8 hot-water boost control: off / shadow / live (default shadow; replaces the hw_enabled option).
    Live needs the boost output and boosts only while the planner is live too; leaving live ends a running
    boost at once."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PlannerCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        self._attr_options = [str(m) for m in Mode]

    @property
    def current_option(self) -> str:
        return str(self.coordinator.hw_mode)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_set_hw_mode(Mode(option))

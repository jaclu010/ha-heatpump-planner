"""Runtime numbers: stored in PlannerStore settings; a change replans, it never reloads."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    SETTING_COMFORT_MIN,
    SETTING_COMFORT_TARGET,
    SETTING_FLEXIBILITY,
    SETTING_HEATER_THRESHOLD,
    SETTING_LOWER_TARGET,
    SETTING_MAX_AUTHORITY,
    SETTING_QUIET_FLOOR,
    SETTING_QUIET_SETBACK,
    heater_configured,
    lower_configured,
)
from .coordinator import PlannerCoordinator
from .core import defaults as d
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry

# v0.4.7: every setting is a configuration entity (the device page groups them; ids unchanged)
CONFIG = EntityCategory.CONFIG


def _temp(key: str, lo_hi: tuple[float, float], step: float = 0.1) -> NumberEntityDescription:
    return NumberEntityDescription(
        key=key, native_min_value=lo_hi[0], native_max_value=lo_hi[1], native_step=step,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS, mode=NumberMode.BOX, entity_category=CONFIG,
    )  # fmt: skip


NUMBERS: tuple[NumberEntityDescription, ...] = (
    _temp(SETTING_COMFORT_TARGET, d.COMFORT_TARGET_RANGE),
    _temp(SETTING_COMFORT_MIN, d.COMFORT_MIN_RANGE),
    NumberEntityDescription(
        key=SETTING_FLEXIBILITY, native_min_value=d.FLEXIBILITY_RANGE[0], native_max_value=d.FLEXIBILITY_RANGE[1],
        native_step=5, native_unit_of_measurement=PERCENTAGE, mode=NumberMode.SLIDER, entity_category=CONFIG,
    ),
    NumberEntityDescription(
        key=SETTING_MAX_AUTHORITY, native_min_value=d.MAX_AUTHORITY_RANGE[0],
        native_max_value=d.MAX_AUTHORITY_RANGE[1], native_step=1, mode=NumberMode.BOX, entity_category=CONFIG,
    ),
    _temp(SETTING_QUIET_SETBACK, d.QUIET_SETBACK_RANGE),
    _temp(SETTING_QUIET_FLOOR, d.QUIET_FLOOR_RANGE),
)  # fmt: skip
INTEGER_KEYS = (SETTING_FLEXIBILITY, SETTING_MAX_AUTHORITY)
LOWER_TARGET = _temp(SETTING_LOWER_TARGET, d.COMFORT_TARGET_RANGE)  # v0.4 "Komfortmål nere"
# v0.4.2 "Effekttak": the interval-average power the heater must not push above; 0 = this month's peak
HEATER_THRESHOLD = NumberEntityDescription(
    key=SETTING_HEATER_THRESHOLD, native_min_value=0.0, native_max_value=d.HEATER_THRESHOLD_RANGE[1],
    native_step=0.1, native_unit_of_measurement=UnitOfPower.KILO_WATT, mode=NumberMode.BOX,
    entity_category=CONFIG,
)  # fmt: skip


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    entities = [SettingNumber(coordinator, desc) for desc in NUMBERS]
    if lower_configured(coordinator.options):
        entities.append(SettingNumber(coordinator, LOWER_TARGET))
    if heater_configured(coordinator.options):
        entities.append(SettingNumber(coordinator, HEATER_THRESHOLD))
    async_add_entities(entities)


class SettingNumber(PlannerEntity, NumberEntity):
    """A comfort or planning setting."""

    def __init__(self, coordinator: PlannerCoordinator, description: NumberEntityDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> float | None:
        value = self.coordinator.settings.get(self.entity_description.key)
        if value is None and self.entity_description.key == SETTING_HEATER_THRESHOLD:
            return 0.0  # unset: this month's peak
        return None if value is None else float(value)

    async def async_set_native_value(self, value: float) -> None:
        key = self.entity_description.key
        await self.coordinator.async_set_setting(
            key, round(value) if key in INTEGER_KEYS else round(value, 2)
        )

"""Buttons: replan now, refit the model, resume after a conflict lockout."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities([ReplanButton(coordinator, "replan"), RefitButton(coordinator, "refit_model"),
                        ResumeButton(coordinator, "resume")])  # fmt: skip


class ReplanButton(PlannerEntity, ButtonEntity):
    """Plan now (bypasses the debounce, not the guard)."""

    async def async_press(self) -> None:
        await self.coordinator.async_tick(trigger="button")


class RefitButton(PlannerEntity, ButtonEntity):
    """Start a background model fit."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    async def async_press(self) -> None:
        self.coordinator.rt.learner.request_fit("button")


class ResumeButton(PlannerEntity, ButtonEntity):
    """Clear external holds and the conflict lockout, then replan."""

    async def async_press(self) -> None:
        self.coordinator.rt.writer.resume()
        self.coordinator.request_replan("resume")

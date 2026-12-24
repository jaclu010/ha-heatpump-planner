"""Binary sensors: night settings active, external override, input problem, tomorrow's prices."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import PlannerCoordinator, PlannerState
from .core.comfort import night_flags
from .core.types import SLOT_S, Health
from .entity import PlannerEntity
from .runtime import HeatpumpPlannerConfigEntry

type Getter[T] = Callable[[PlannerState], T]


def _iso(ts: int | None) -> str | None:
    return dt_util.utc_from_timestamp(ts).isoformat() if ts else None


def _night_attrs(s: PlannerState) -> dict[str, Any]:
    """`ends`: end of the current night-settings stretch in the comfort schedule; `early`: early start active;
    `quiet`: the quiet night (no boosting) is in force now (v0.4.5: a switch of its own)."""
    end = None
    c = s.comfort
    if c is not None and s.comfort_now[5]:
        night = night_flags(c)
        i0 = max(0, (s.now - s.now % SLOT_S - c.start) // SLOT_S)
        i = next((k for k in range(i0, len(night)) if not night[k]), None)
        end = c.start + i * SLOT_S if i is not None else None
    return {
        "ends": _iso(end),
        "early": s.inputs.early_start if s.inputs else None,
        "quiet": bool(s.comfort_now[4]),
    }


def _problems(s: PlannerState) -> dict[str, str]:
    """Configured inputs that are not OK."""
    return {k: str(v) for k, v in s.health.items() if v not in (Health.OK, Health.NOT_CONFIGURED)}


def _external_attrs(s: PlannerState) -> dict[str, Any]:
    e = s.external
    return {
        "hold_until": _iso(e.hold_until),
        "lockout_until": _iso(e.lockout_until),
        "hold_reason": str(e.hold_reason) if e.hold_reason else None,
        "events": [
            {"ts": _iso(ts), "old": old, "new": new, "user_id": user} for ts, old, new, user in e.events
        ],
    }


@dataclass(frozen=True, kw_only=True)
class PlannerBinaryDescription(BinarySensorEntityDescription):
    value: Getter[bool]
    attrs: Getter[dict[str, Any]] = lambda s: {}


BINARY_SENSORS: tuple[PlannerBinaryDescription, ...] = (
    # v0.4.5: the night settings (target, band, floor) apply now; the key (entity id) is kept
    PlannerBinaryDescription(key="quiet_night_active", value=lambda s: bool(s.comfort_now[5]), attrs=_night_attrs),
    PlannerBinaryDescription(
        key="external_override", device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,  # v0.4.7
        value=lambda s: s.external.active(s.now), attrs=_external_attrs,
    ),
    PlannerBinaryDescription(
        key="input_problem", device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC, value=lambda s: bool(_problems(s)),
        attrs=lambda s: {"problems": _problems(s)},
    ),
    PlannerBinaryDescription(
        key="prices_tomorrow", entity_category=EntityCategory.DIAGNOSTIC, value=lambda s: s.prices_tomorrow
    ),  # v0.4.7: diagnostic
)  # fmt: skip


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data.coordinator
    async_add_entities(PlannerBinarySensor(coordinator, desc) for desc in BINARY_SENSORS)


class PlannerBinarySensor(PlannerEntity, BinarySensorEntity):
    """A boolean read from PlannerState."""

    entity_description: PlannerBinaryDescription
    _unrecorded_attributes = frozenset({"events"})

    def __init__(self, coordinator: PlannerCoordinator, description: PlannerBinaryDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.entity_description.attrs(self.coordinator.data)

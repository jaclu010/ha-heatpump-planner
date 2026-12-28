"""Persistence: PlannerStore (runtime state) and HistoryStore (training data), one pair per entry."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    CONF_COMFORT_MIN,
    CONF_DAY_TARGET,
    CONF_QUIET_ENABLED,
    CONF_QUIET_END_WEEKDAY,
    CONF_QUIET_END_WEEKEND,
    CONF_QUIET_FLOOR,
    CONF_QUIET_SETBACK,
    CONF_QUIET_START,
    DEFAULT_MODE,
    DOMAIN,
    OPTION_DEFAULTS,
    SETTING_COMFORT_MIN,
    SETTING_COMFORT_TARGET,
    SETTING_DEFAULTS,
    SETTING_HW_BOOST_ENABLED,
    SETTING_LOWER_TARGET,
    SETTING_NIGHT_QUIET,
    SETTING_QUIET_END_WEEKDAY,
    SETTING_QUIET_END_WEEKEND,
    SETTING_QUIET_FLOOR,
    SETTING_QUIET_NIGHT,
    SETTING_QUIET_SETBACK,
    SETTING_QUIET_START,
)

STORE_VERSION = 1
STORE_MINOR_VERSION = 1
SAVE_DELAY_S = 30
HISTORY_SAVE_S = 3600

# runtime setting -> option that seeds it; the rest come from SETTING_DEFAULTS
_SEEDS = {
    SETTING_COMFORT_TARGET: CONF_DAY_TARGET,
    SETTING_COMFORT_MIN: CONF_COMFORT_MIN,
    SETTING_QUIET_NIGHT: CONF_QUIET_ENABLED,
    SETTING_QUIET_SETBACK: CONF_QUIET_SETBACK,
    SETTING_QUIET_FLOOR: CONF_QUIET_FLOOR,
    SETTING_QUIET_START: CONF_QUIET_START,
    SETTING_QUIET_END_WEEKDAY: CONF_QUIET_END_WEEKDAY,
    SETTING_QUIET_END_WEEKEND: CONF_QUIET_END_WEEKEND,
}


def seed_settings(options: Mapping[str, Any]) -> dict[str, Any]:
    """Runtime settings for a new entry: seeded from the options, else their defaults."""
    seeded = {key: options.get(opt, OPTION_DEFAULTS.get(opt)) for key, opt in _SEEDS.items()}
    return {**SETTING_DEFAULTS, **seeded, SETTING_LOWER_TARGET: seeded[SETTING_COMFORT_TARGET]}


def default_data(options: Mapping[str, Any]) -> dict[str, Any]:
    """PlannerStore content of a new entry."""
    return {
        "mode": str(DEFAULT_MODE),
        "settings": seed_settings(options),
        "writer": {},
        "override": None,
        "ready": {"output_available_since": None},
        "estimator": None,
        "curve_filter": {"tf": None, "tf_ts": None, "ts": None, "ts_ts": None},
        "learner": {},
        "peaks": None,
        "tariff": {},
        "hw": {"blocks": []},
        "price_history": {},
        "nowcast": {},
        "forecast_err": {},
        "forecast_verify": {},
        "grid_check": {},
        "price_check": {},
        "savings": {},
        "economics": {},
        "last_plan": None,
        "records": [],
        "lower": {},  # v0.4: floor-heating mode, slab tracker and setpoint writer
    }


class _Store(Store[dict[str, Any]]):
    """Atomic Store with a migration hook; v1 has nothing to migrate."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        super().__init__(hass, STORE_VERSION, key, atomic_writes=True, minor_version=STORE_MINOR_VERSION)

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        return old_data


class PlannerStore(_Store):
    """Mode, settings, writer, model, estimator, peaks, caches, savings, last plan and records."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        super().__init__(hass, f"{DOMAIN}.{entry_id}")


class HistoryStore(_Store):
    """TrainingBuffer, weather backfill, base-load profile and the partial BinAccumulator."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        super().__init__(hass, f"{DOMAIN}.{entry_id}.history")


async def async_load_planner(store: PlannerStore, options: Mapping[str, Any]) -> dict[str, Any]:
    """Stored PlannerStore data merged over the defaults (new keys get their defaults)."""
    data = default_data(options)
    stored = await store.async_load() or {}
    data.update(stored)
    data["settings"] = {**seed_settings(options), **(stored.get("settings") or {})}
    # v0.4: the lower comfort target starts at the (upper) comfort target in force
    if SETTING_LOWER_TARGET not in (stored.get("settings") or {}):
        data["settings"][SETTING_LOWER_TARGET] = data["settings"].get(SETTING_COMFORT_TARGET)
    # v0.4.5: the old "quiet night" switch did both the night target and the no-boosting rule; on an upgrade the
    # new quiet-night switch starts at its state, so the installation behaves exactly as before
    if stored.get("settings") and SETTING_NIGHT_QUIET not in stored["settings"]:
        data["settings"][SETTING_NIGHT_QUIET] = bool(data["settings"].get(SETTING_QUIET_NIGHT))
    data["settings"].pop(
        SETTING_HW_BOOST_ENABLED, None
    )  # v0.4.8: the switch is retired (the hw_control select)
    return data

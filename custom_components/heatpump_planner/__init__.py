"""The Heat Pump Planner integration: plans and writes a heat pump's heating-curve offset."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType

from . import issues
from .const import (
    CONF_HW_ENABLED,
    CONF_HW_OUTPUT_ENTITY,
    CONF_OUTPUT_ENTITY,
    DOMAIN,
    HEATER_ENTITY_KEYS,
    HW_ENTITY_KEYS,
    LOWER_ENTITY_KEYS,
    PLATFORMS,
    RETIRED_ENTITY_KEYS,
    SETTING_HW_BOOST_ENABLED,
    heater_configured,
    hw_control_configured,
    lower_configured,
)
from .core.types import Mode
from .runtime import HeatpumpPlannerConfigEntry, async_build_runtime
from .services import async_setup_services
from .storage import HistoryStore, PlannerStore
from .writer import OutputWriter

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's services once."""
    async_setup_services(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Config-entry migrations (the options only; data and unique ids unchanged).

    1.2 (v0.4.8): the options checkbox `hw_enabled` and the runtime switch `hw_boost_enabled` are retired for
    the hot-water control select. Their states seed the select once, so an upgrade behaves as before: live
    only if the box was ticked, a boost output is set and the switch was on; otherwise shadow.
    """
    if entry.version > 1:
        return False  # a downgrade from a future major version
    if entry.minor_version < 2:
        options = dict(entry.options)
        ticked = bool(options.pop(CONF_HW_ENABLED, False) and options.get(CONF_HW_OUTPUT_ENTITY))
        store = PlannerStore(hass, entry.entry_id)
        data = await store.async_load() or {}
        live = ticked and bool((data.get("settings") or {}).get(SETTING_HW_BOOST_ENABLED))
        hw = dict(data.get("hw") or {})
        if "mode" not in hw and (data or live):  # a store not yet written starts at the default (shadow)
            hw["mode"] = str(Mode.LIVE if live else Mode.SHADOW)
            await store.async_save({**data, "hw": hw})
        hass.config_entries.async_update_entry(entry, options=options, minor_version=2)
        _LOGGER.info(
            "Migrated %s to 1.2: hot-water control starts %s", entry.title, hw.get("mode", str(Mode.SHADOW))
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HeatpumpPlannerConfigEntry) -> bool:
    """Load the stores, build the runtime, start listeners and forward the platforms (no network/recorder)."""
    try:
        rt = await async_build_runtime(hass, entry)
    except (KeyError, ValueError) as err:
        raise ConfigEntryError(f"Invalid planner configuration: {err}") from err
    entry.runtime_data = rt
    gone = set(RETIRED_ENTITY_KEYS)  # v0.4.8: no orphaned hot-water boosting switch
    if not lower_configured(rt.options):
        gone |= LOWER_ENTITY_KEYS  # v0.4: lower zone removed
    if not heater_configured(rt.options):  # v0.4.2: the heater output removed
        gone |= HEATER_ENTITY_KEYS
    if not hw_control_configured(rt.options):  # v0.4.8: hot water removed
        gone |= HW_ENTITY_KEYS
    if gone:
        reg = er.async_get(hass)
        for ent in er.async_entries_for_config_entry(reg, entry.entry_id):
            if ent.unique_id.removeprefix(f"{entry.entry_id}_") in gone:
                reg.async_remove(ent.entity_id)
    rt.async_start()
    rt.coordinator.async_set_updated_data(rt.coordinator.initial_state())
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HeatpumpPlannerConfigEntry) -> bool:
    """Unload: no writes, except a release when the entry is being disabled while live."""
    rt = entry.runtime_data
    if entry.disabled_by is not None and rt.coordinator.mode == Mode.LIVE:
        await rt.writer.async_release_if_ours(only_if_ours=False)
    if rt.hw.boost_running:  # v0.4.8: a running boost ends with the entry (the normal option / switch off)
        await rt.coordinator.async_drain()
        await rt.hw.async_end_boost()
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await rt.async_shutdown()
    return unloaded


async def _no_save() -> None:
    """The store is deleted right after a removal release, so nothing needs persisting."""


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove: release if the last mode was live and the output still holds our write; delete the stores."""
    store = PlannerStore(hass, entry.entry_id)
    data = await store.async_load() or {}
    if data.get("mode") == Mode.LIVE:
        writer = OutputWriter(hass, entry.entry_id, entry.data[CONF_OUTPUT_ENTITY], entry.options, _no_save)
        writer.restore(data.get("writer") or {})
        writer.mode = Mode.LIVE
        stop = writer.async_start()
        try:
            await writer.async_release_if_ours()
        finally:
            stop()
    await store.async_remove()
    await HistoryStore(hass, entry.entry_id).async_remove()
    issues.delete_all(hass, entry.entry_id)

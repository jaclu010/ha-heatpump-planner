"""Shared, reference-counted provider instances in hass.data[DOMAIN]["providers"] with one cache Store."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ..const import (
    CONF_FALLBACK_ATTRIBUTE,
    CONF_FALLBACK_END_KEY,
    CONF_FALLBACK_ENTITY,
    CONF_FALLBACK_KIND,
    CONF_FALLBACK_NORDPOOL_AREA,
    CONF_FALLBACK_NORDPOOL_ENTRY,
    CONF_FALLBACK_SOURCE,
    CONF_FALLBACK_START_KEY,
    CONF_FALLBACK_UNIT,
    CONF_FALLBACK_VALUE_KEY,
    CONF_LAT_OVERRIDE,
    CONF_LON_OVERRIDE,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_NORDPOOL_ENTRY,
    CONF_OM_API_KEY,
    CONF_OM_MODEL,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_END_KEY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_KIND,
    CONF_PRICE_SOURCE,
    CONF_PRICE_START_KEY,
    CONF_PRICE_UNIT,
    CONF_PRICE_VALUE_KEY,
    CONF_RADIATION_SOURCE,
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_SOURCE,
    DOMAIN,
    OPTION_DEFAULTS,
)
from ..core.price_parse import PriceListSpec
from . import PriceProvider, ProviderBase, WeatherProvider
from .price_entity import EntityPriceProvider
from .price_ha_nordpool import HaNordpoolProvider
from .price_nordpool import NordPoolProvider
from .weather_entity import WeatherEntityProvider
from .weather_openmeteo import OpenMeteoProvider

_LOGGER = logging.getLogger(__name__)

STORE_KEY = f"{DOMAIN}.providers"
STORE_VERSION = 1
SAVE_DELAY_S = 60

# option keys per role: (source, entity, kind, attribute, start_key, end_key, value_key, unit, np_entry, np_area)
_ROLE_KEYS = {
    "primary": (CONF_PRICE_SOURCE, CONF_PRICE_ENTITY, CONF_PRICE_KIND, CONF_PRICE_ATTRIBUTE, CONF_PRICE_START_KEY,
                CONF_PRICE_END_KEY, CONF_PRICE_VALUE_KEY, CONF_PRICE_UNIT, CONF_NORDPOOL_ENTRY, CONF_NORDPOOL_AREA),
    "fallback": (CONF_FALLBACK_SOURCE, CONF_FALLBACK_ENTITY, CONF_FALLBACK_KIND, CONF_FALLBACK_ATTRIBUTE,
                 CONF_FALLBACK_START_KEY, CONF_FALLBACK_END_KEY, CONF_FALLBACK_VALUE_KEY, CONF_FALLBACK_UNIT,
                 CONF_FALLBACK_NORDPOOL_ENTRY, CONF_FALLBACK_NORDPOOL_AREA),
}  # fmt: skip


@dataclass
class _Registry:
    store: Store[dict[str, Any]]
    cache: dict[str, dict] = field(default_factory=dict)  # persisted state of every known key
    providers: dict[str, ProviderBase] = field(default_factory=dict)
    refs: dict[str, int] = field(default_factory=dict)
    children: dict[str, str] = field(default_factory=dict)  # wxentity key -> its Open-Meteo radiation key
    loaded: bool = False


def _registry(hass: HomeAssistant) -> _Registry:
    data = hass.data.setdefault(DOMAIN, {})
    if (reg := data.get("providers")) is None:
        reg = data["providers"] = _Registry(Store(hass, STORE_VERSION, STORE_KEY))
    return reg


async def async_load(hass: HomeAssistant) -> None:
    """Load the shared cache Store once; call before the first acquire so caches are restored."""
    reg = _registry(hass)
    if reg.loaded:
        return
    reg.loaded = True
    stored = await reg.store.async_load() or {}
    for key, value in stored.items():
        reg.cache.setdefault(key, value)
        if key in reg.providers and isinstance(value, dict):
            _restore(reg.providers[key], value)


def _restore(provider: ProviderBase, data: dict) -> None:
    try:
        provider.restore(data)
    except (KeyError, TypeError, ValueError) as err:
        _LOGGER.warning("%s: ignoring unreadable cache: %r", provider.key, err)


def _schedule_save(reg: _Registry) -> None:
    def data() -> dict[str, Any]:
        return {**reg.cache, **{key: p.as_dict() for key, p in reg.providers.items()}}

    reg.store.async_delay_save(data, SAVE_DELAY_S)


def _acquire(hass: HomeAssistant, key: str, factory: Callable[[], ProviderBase]) -> ProviderBase:
    reg = _registry(hass)
    if key not in reg.providers:
        provider = factory()
        if isinstance(cached := reg.cache.get(key), dict):
            _restore(provider, cached)
        provider.add_listener(lambda: _schedule_save(reg))
        reg.providers[key] = provider
        reg.refs[key] = 0
    reg.refs[key] += 1
    return reg.providers[key]


def release(hass: HomeAssistant, provider_key: str) -> None:
    """Refcount −1; on 0 the provider is closed, its state kept in the Store, and its children released."""
    reg = _registry(hass)
    if provider_key not in reg.refs:
        return
    reg.refs[provider_key] -= 1
    if reg.refs[provider_key] > 0:
        return
    provider = reg.providers.pop(provider_key)
    del reg.refs[provider_key]
    reg.cache[provider_key] = provider.as_dict()
    provider.close()
    _schedule_save(reg)
    if (child := reg.children.pop(provider_key, None)) is not None:
        release(hass, child)


def _opt(options: Mapping[str, Any], key: str) -> Any:
    value = options.get(key, OPTION_DEFAULTS.get(key))
    return None if value == "" else value


def price_list_spec(options: Mapping[str, Any], role: Literal["primary", "fallback"]) -> PriceListSpec:
    """PriceListSpec of an entity price source from the role's option keys."""
    _, _, kind, attribute, start_key, end_key, value_key, unit, _, _ = _ROLE_KEYS[role]
    return PriceListSpec(
        attribute=_opt(options, attribute),
        start_key=_opt(options, start_key),
        end_key=_opt(options, end_key),
        value_key=_opt(options, value_key),
        unit=_opt(options, unit) or "auto",
        kind=_opt(options, kind) or "total",
    )


def acquire_price(hass: HomeAssistant, options: Mapping[str, Any], role: Literal["primary", "fallback"]
                  ) -> PriceProvider:  # fmt: skip
    """Shared provider for the role's configured source. Raises ValueError if the role has no source."""
    source_key, entity_key, *_, entry_key, area_key = _ROLE_KEYS[role]
    source = _opt(options, source_key)
    currency = _opt(options, CONF_NORDPOOL_CURRENCY)
    if source == "nordpool" and role == "primary":
        area = options[CONF_NORDPOOL_AREA]
        key = f"nordpool:{area}:{currency}"
        provider = _acquire(hass, key, lambda: NordPoolProvider(hass, key, area, currency))
    elif source == "ha_nordpool":
        entry_id, area = options[entry_key], options[area_key]
        key = f"ha_nordpool:{entry_id}:{area}:{currency or ''}"
        provider = _acquire(hass, key, lambda: HaNordpoolProvider(hass, key, entry_id, area, currency))
    elif source == "entity":
        entity_id = options[entity_key]
        spec = price_list_spec(options, role)
        digest = hashlib.sha1(json.dumps(asdict(spec), sort_keys=True).encode()).hexdigest()[:8]
        key = f"entity:{entity_id}:{digest}"
        provider = _acquire(hass, key, lambda: EntityPriceProvider(hass, key, entity_id, spec))
    else:
        raise ValueError(f"no {role} price source configured ({source!r})")
    return provider  # type: ignore[return-value]


def _location(hass: HomeAssistant, options: Mapping[str, Any]) -> tuple[float, float]:
    lat, lon = options.get(CONF_LAT_OVERRIDE), options.get(CONF_LON_OVERRIDE)
    return (
        float(lat if lat not in (None, "") else hass.config.latitude),
        float(lon if lon not in (None, "") else hass.config.longitude),
    )


def _acquire_openmeteo(
    hass: HomeAssistant, lat: float, lon: float, model: str, apikey: str | None
) -> OpenMeteoProvider:
    key = f"openmeteo:{lat:.2f}:{lon:.2f}:{model}"
    return _acquire(hass, key, lambda: OpenMeteoProvider(hass, key, lat, lon, model, apikey))  # type: ignore[return-value]


def acquire_weather(hass: HomeAssistant, options: Mapping[str, Any]) -> WeatherProvider:
    """Shared weather provider; a weather entity with Open-Meteo radiation also holds the Open-Meteo provider."""
    lat, lon = _location(hass, options)
    model = _opt(options, CONF_OM_MODEL) or "best_match"
    apikey = _opt(options, CONF_OM_API_KEY)
    if _opt(options, CONF_WEATHER_SOURCE) != "entity":
        return _acquire_openmeteo(hass, lat, lon, model, apikey)  # type: ignore[return-value]
    entity_id = options[CONF_WEATHER_ENTITY]
    radiation_source = _opt(options, CONF_RADIATION_SOURCE) or "open_meteo"
    key = f"wxentity:{entity_id}:{radiation_source}"

    def factory() -> WeatherEntityProvider:
        radiation = None
        if radiation_source == "open_meteo":
            radiation = _acquire_openmeteo(hass, lat, lon, model, apikey)
            _registry(hass).children[key] = radiation.key
        return WeatherEntityProvider(hass, key, entity_id, radiation_source, lat, lon, radiation, apikey)

    return _acquire(hass, key, factory)  # type: ignore[return-value]

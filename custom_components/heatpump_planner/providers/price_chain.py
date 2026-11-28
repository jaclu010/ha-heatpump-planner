"""PriceChain: primary plus optional fallback provider, and the PriceModel built from options."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from ..const import (
    CONF_ENERGY_TAX,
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
    CONF_GRID_DAY_END,
    CONF_GRID_DAY_START,
    CONF_GRID_FEE_DAY,
    CONF_GRID_FEE_NIGHT,
    CONF_GRID_WINTER_FACTOR,
    CONF_GRID_WINTER_MONTHS,
    CONF_MARKUP_FIXED,
    CONF_MARKUP_PCT,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_NORDPOOL_ENTRY,
    CONF_OTHER_ADDERS,
    CONF_PRICE_ATTRIBUTE,
    CONF_PRICE_END_KEY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_KIND,
    CONF_PRICE_SOURCE,
    CONF_PRICE_START_KEY,
    CONF_PRICE_UNIT,
    CONF_PRICE_VALUE_KEY,
    CONF_VAT_ON_NEGATIVE_SPOT,
    CONF_VAT_PCT,
    OPTION_DEFAULTS,
)
from ..core.price_model import PriceModel, preset_rules
from ..core.types import ProviderStatus, RawPrice
from . import PriceProvider

FALLBACK_BELOW_S = 12 * 3600  # refresh the fallback while the primary knows less than this ahead
PRIMARY_FAILING_S = 1800  # ... or while the primary has been failing this long

# every option that changes which prices are read or how they are composed (the price_source_error state)
PRICE_OPTION_KEYS = (
    CONF_PRICE_SOURCE, CONF_NORDPOOL_AREA, CONF_NORDPOOL_CURRENCY, CONF_NORDPOOL_ENTRY, CONF_PRICE_ENTITY,
    CONF_PRICE_KIND, CONF_PRICE_ATTRIBUTE, CONF_PRICE_START_KEY, CONF_PRICE_END_KEY, CONF_PRICE_VALUE_KEY,
    CONF_PRICE_UNIT, CONF_FALLBACK_SOURCE, CONF_FALLBACK_NORDPOOL_AREA, CONF_FALLBACK_NORDPOOL_ENTRY,
    CONF_FALLBACK_ENTITY, CONF_FALLBACK_KIND, CONF_FALLBACK_ATTRIBUTE, CONF_FALLBACK_START_KEY,
    CONF_FALLBACK_END_KEY, CONF_FALLBACK_VALUE_KEY, CONF_FALLBACK_UNIT, CONF_VAT_PCT, CONF_MARKUP_FIXED,
    CONF_MARKUP_PCT, CONF_ENERGY_TAX, CONF_OTHER_ADDERS, CONF_GRID_FEE_DAY, CONF_GRID_FEE_NIGHT,
    CONF_GRID_DAY_START, CONF_GRID_DAY_END, CONF_GRID_WINTER_MONTHS, CONF_GRID_WINTER_FACTOR,
    CONF_VAT_ON_NEGATIVE_SPOT,
)  # fmt: skip


class PriceChain:
    """Refreshes the primary every call and the fallback only when it may be needed."""

    def __init__(self, primary: PriceProvider, fallback: PriceProvider | None) -> None:
        self.primary = primary
        self.fallback = fallback
        self._failing_since: int | None = None

    async def async_refresh(self, now: int) -> None:
        st = await self.primary.async_refresh(now)
        if st.ok:
            self._failing_since = None
        elif self._failing_since is None:
            self._failing_since = now
        if self.fallback is None:
            return
        short = st.horizon_end is None or st.horizon_end - now < FALLBACK_BELOW_S
        failing = self._failing_since is not None and now - self._failing_since >= PRIMARY_FAILING_S
        if short or failing:
            await self.fallback.async_refresh(now)

    def raw(self) -> tuple[list[RawPrice], str, list[RawPrice], str]:
        """(primary points, kind, fallback points, kind)."""
        primary, kind = self.primary.points()
        fallback, fb_kind = self.fallback.points() if self.fallback else ([], "total")
        return primary, kind, fallback, fb_kind

    def forecast(self) -> tuple[list[RawPrice], str]:
        """A source's own price forecast (entity `forecast` attribute) for the horizon fill, with its kind."""
        for provider in (self.primary, self.fallback):
            if provider is not None and (points := provider.forecast_points()):
                return points, provider.points()[1]
        return [], "total"

    @property
    def status(self) -> dict[str, ProviderStatus]:
        out = {"primary": self.primary.status}
        if self.fallback is not None:
            out["fallback"] = self.fallback.status
        return out


def _minutes(value: str) -> int:
    hours, minutes, *_ = str(value).split(":")
    return int(hours) * 60 + int(minutes)


def has_spot_source(options: Mapping[str, Any]) -> bool:
    """A spot source is configured: the primary or fallback is Nord Pool (always spot) or an entity of kind spot.

    Then the price-model step holds the full composition and its grid fee belongs to the spot prices; a `total`
    source is everything paid per kWh and gets no grid fee. Without a spot source the grid fee is entered for
    the totals and is added to them.
    """
    primary = options.get(CONF_PRICE_SOURCE) != "entity" or options.get(CONF_PRICE_KIND) == "spot"
    source = options.get(CONF_FALLBACK_SOURCE) or "none"
    fallback = source == "ha_nordpool" or (source == "entity" and options.get(CONF_FALLBACK_KIND) == "spot")
    return primary or fallback


def price_options_digest(options: Mapping[str, Any]) -> str:
    """Digest of the price options; a change resets the price_source_error state."""
    values = {key: options.get(key) for key in PRICE_OPTION_KEYS}
    return hashlib.sha1(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()[:12]


def price_model_from_options(options: Mapping[str, Any]) -> PriceModel:
    """PriceModel from the `price_model` options; the day/night/winter preset compiles into grid-fee rules.

    The grid fee is added to `total` sources only when no spot source exists (`has_spot_source`).
    """

    def opt(key: str) -> Any:
        value = options.get(key)
        return OPTION_DEFAULTS[key] if value is None else value

    rules = preset_rules(
        float(opt(CONF_GRID_FEE_DAY)),
        float(opt(CONF_GRID_FEE_NIGHT)),
        _minutes(opt(CONF_GRID_DAY_START)),
        _minutes(opt(CONF_GRID_DAY_END)),
        frozenset(int(m) for m in opt(CONF_GRID_WINTER_MONTHS)),
        float(opt(CONF_GRID_WINTER_FACTOR)),
    )
    return PriceModel(
        vat_pct=float(opt(CONF_VAT_PCT)),
        markup_pct=float(opt(CONF_MARKUP_PCT)),
        markup_fixed=float(opt(CONF_MARKUP_FIXED)),
        energy_tax=float(opt(CONF_ENERGY_TAX)),
        other_adders=float(opt(CONF_OTHER_ADDERS)),
        grid_fee_default=0.0,
        grid_fee_rules=rules,
        vat_on_negative_spot=bool(opt(CONF_VAT_ON_NEGATIVE_SPOT)),
        grid_on_total=not has_spot_source(options),
    )

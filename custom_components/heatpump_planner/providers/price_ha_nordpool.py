"""Core `nordpool.get_prices_for_date` service adapter."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ..core.nordpool_parse import DayResult
from ..core.price_parse import to_epoch
from ..core.types import RawPrice
from . import ProviderError
from .price_nordpool import DayAheadProvider

SERVICE_TIMEOUT_S = 10


class HaNordpoolProvider(DayAheadProvider):
    """Same day cache and timing as the built-in client, without the preliminary refetch (core refreshes)."""

    refetch_preliminary = False

    def __init__(self, hass: HomeAssistant, key: str, entry_id: str, area: str, currency: str | None) -> None:
        super().__init__(hass, key)
        self.entry_id = entry_id
        self.area = area
        self.currency = currency

    async def _fetch_day(self, day: date) -> DayResult | None:
        data: dict[str, Any] = {"config_entry": self.entry_id, "date": day.isoformat(), "areas": [self.area]}
        if self.currency:
            data["currency"] = self.currency
        try:
            async with asyncio.timeout(SERVICE_TIMEOUT_S):
                resp = await self.hass.services.async_call(
                    "nordpool", "get_prices_for_date", data, blocking=True, return_response=True
                )
        except (HomeAssistantError, TimeoutError) as err:
            raise ProviderError(f"service: {err!r}") from err
        rows = (resp or {}).get(self.area)
        if not isinstance(rows, list):
            raise ProviderError("service: unexpected response")
        if not rows:
            return None
        entries: list[RawPrice] = []
        try:
            for row in rows:
                if row.get("price") is None:
                    continue
                start, end = to_epoch(row["start"], "UTC"), to_epoch(row["end"], "UTC")
                if start is None or end is None:
                    raise ValueError(f"bad timestamps {row['start']!r}..{row['end']!r}")
                entries.append(RawPrice(start, end, float(row["price"]) / 1000))  # per MWh -> per kWh
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise ProviderError(f"schema: {err!r}") from err
        entries.sort(key=lambda p: p.start)
        resolution = Counter(p.end - p.start for p in entries).most_common(1)[0][0] if entries else 0
        return DayResult(entries, True, resolution, [])

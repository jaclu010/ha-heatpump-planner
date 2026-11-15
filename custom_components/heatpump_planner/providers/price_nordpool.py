"""Built-in Nord Pool data-portal client with a per-day cache, publish timing and preliminary refetch."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from homeassistant.core import HomeAssistant

from ..core.defaults import NP_FAST_UNTIL_CET, NP_REFETCH_AFTER_H, NP_TOMORROW_FROM_CET
from ..core.nordpool_parse import DayResult, dayahead_url, parse_dayahead
from ..core.timegrid import NORDPOOL_TZ, zone
from ..core.types import RawPrice
from . import ProviderBase, ProviderError

_LOGGER = logging.getLogger(__name__)

TOMORROW_FROM = time.fromisoformat(NP_TOMORROW_FROM_CET)
FAST_UNTIL = time.fromisoformat(NP_FAST_UNTIL_CET)
SLOW_POLL_S = 1800
TOMORROW_JITTER_S = 90.0
REFETCH_AFTER_S = tuple(h * 3600 for h in NP_REFETCH_AFTER_H)
HTTP_TIMEOUT_S = 20
FETCH_REASONS = Literal["missing", "tomorrow", "refetch"]


class DayAheadProvider(ProviderBase):
    """Cache of CET delivery days with the publish-time fetch logic; subclasses implement `_fetch_day`.

    Cache: {cet_date_iso: {"fetched", "first_fetched", "entries": [[start, end, value]], "final", "refetches"}}.
    """

    refetch_preliminary = True

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        super().__init__(hass, key)
        self._days: dict[str, dict[str, Any]] = {}
        self._last_tomorrow_try: int | None = None
        self._warnings: tuple[str, ...] = ()

    async def _fetch_day(self, day: date) -> DayResult | None:
        """One delivery day; None = not published (or no longer available). Errors raise ProviderError."""
        raise NotImplementedError

    def _due(self, now: int) -> list[tuple[date, FETCH_REASONS]]:
        cet = datetime.fromtimestamp(now, zone(NORDPOOL_TZ))
        today = cet.date()
        tomorrow = today + timedelta(days=1)
        due: list[tuple[date, FETCH_REASONS]] = []
        if today.isoformat() not in self._days:
            due.append((today, "missing"))
        if tomorrow.isoformat() not in self._days and cet.time() >= TOMORROW_FROM:
            slow = cet.time() >= FAST_UNTIL
            if not slow or self._last_tomorrow_try is None or now - self._last_tomorrow_try >= SLOW_POLL_S:
                due.append((tomorrow, "tomorrow"))
        if self.refetch_preliminary:
            for iso, day in sorted(self._days.items()):
                n = day["refetches"]
                if (
                    not day["final"]
                    and n < len(REFETCH_AFTER_S)
                    and now >= day["first_fetched"] + REFETCH_AFTER_S[n]
                ):
                    due.append((date.fromisoformat(iso), "refetch"))
        return due

    async def _async_update(self, now: int, force: bool) -> None:
        self._prune(now)
        if self._backing_off(now) and not force:
            return
        due = self._due(now)
        if not due:
            return
        if all(reason == "tomorrow" for _, reason in due) and TOMORROW_JITTER_S > 0:
            await asyncio.sleep(self._rng.uniform(0, TOMORROW_JITTER_S))
        changed = False
        try:
            for day, reason in due:
                self._last_attempt = now
                if reason == "tomorrow":
                    self._last_tomorrow_try = now
                changed |= self._store(day, await self._fetch_day(day), now, reason)
        finally:
            if changed:
                self._notify()
        self._success(now)

    def _store(self, day: date, result: DayResult | None, now: int, reason: str) -> bool:
        """Cache a fetch result; True if the cached prices changed."""
        iso = day.isoformat()
        cached = self._days.get(iso)
        if reason == "refetch" and cached is not None:
            cached["refetches"] += 1
        if result is None or not result.entries:
            return False
        if result.warnings:
            self._warnings = tuple(result.warnings)
            _LOGGER.warning("%s: %s: %s", self.key, iso, ", ".join(result.warnings))
        entries = [[p.start, p.end, p.value] for p in result.entries]
        if cached is None:
            self._days[iso] = {
                "fetched": now,
                "first_fetched": now,
                "entries": entries,
                "final": result.final,
                "refetches": 0,
            }
            return True
        n_changed = sum(a != b for a, b in zip(cached["entries"], entries, strict=False))
        n_changed += abs(len(cached["entries"]) - len(entries))
        cached.update(fetched=now, final=result.final)
        if n_changed:
            _LOGGER.info("%s: %s prices changed in %d slots", self.key, iso, n_changed)
            cached["entries"] = entries
        return n_changed > 0

    def _prune(self, now: int) -> None:
        keep_from = (datetime.fromtimestamp(now, zone(NORDPOOL_TZ)).date() - timedelta(days=1)).isoformat()
        self._days = {iso: day for iso, day in self._days.items() if iso >= keep_from}

    def points(self) -> tuple[list[RawPrice], Literal["spot", "total"]]:
        """Yesterday, today and tomorrow merged and sorted, spot per kWh excl. VAT."""
        pts = [
            RawPrice(int(s), int(e), float(v)) for day in self._days.values() for s, e, v in day["entries"]
        ]
        return sorted(pts, key=lambda p: p.start), "spot"

    def forecast_points(self) -> list[RawPrice]:
        return []

    @property
    def warnings(self) -> tuple[str, ...]:
        return self._warnings

    def _horizon_end(self) -> int | None:
        ends = [int(day["entries"][-1][1]) for day in self._days.values() if day["entries"]]
        return max(ends, default=None)

    def _planned(self) -> int | None:
        if self._last_eval is None:
            return None
        cet = datetime.fromtimestamp(self._last_eval, zone(NORDPOOL_TZ))
        if (cet.date() + timedelta(days=1)).isoformat() in self._days:
            return None
        if cet.time() < TOMORROW_FROM:
            return int(datetime.combine(cet.date(), TOMORROW_FROM, zone(NORDPOOL_TZ)).timestamp())
        if cet.time() >= FAST_UNTIL and self._last_tomorrow_try is not None:
            return self._last_tomorrow_try + SLOW_POLL_S
        return None

    def as_dict(self) -> dict:
        return {"days": self._days}

    def restore(self, d: dict) -> None:
        days = d.get("days") or {}
        self._days = {
            iso: {
                "fetched": int(day["fetched"]),
                "first_fetched": int(day["first_fetched"]),
                "entries": [list(e) for e in day["entries"]],
                "final": bool(day["final"]),
                "refetches": int(day["refetches"]),
            }
            for iso, day in days.items()
        }


class NordPoolProvider(DayAheadProvider):
    """DayAheadPrices for one area and currency from the public data portal."""

    def __init__(self, hass: HomeAssistant, key: str, area: str, currency: str) -> None:
        super().__init__(hass, key)
        self.area = area
        self.currency = currency

    async def _fetch_day(self, day: date) -> DayResult | None:
        status, payload = await self.get_json(dayahead_url(day, self.area, self.currency), HTTP_TIMEOUT_S)
        if status in (204, 401):  # not published yet / too old
            return None
        if status != 200:
            raise ProviderError(f"http_{status}")
        try:
            return parse_dayahead(payload, self.area)
        except ValueError as err:
            raise ProviderError(f"schema: {err}") from err

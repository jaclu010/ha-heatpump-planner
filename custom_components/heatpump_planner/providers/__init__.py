"""Price and weather provider protocols and the shared provider base."""

from __future__ import annotations

import asyncio
import logging
import random
import zlib
from collections.abc import Callable
from datetime import date
from typing import Any, Literal, Protocol

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.loader import async_get_integration

from ..const import DOMAIN
from ..core.types import ProviderStatus, RawPrice, WeatherSeries

_LOGGER = logging.getLogger(__name__)

SAME_TICK_S = 60  # refreshes requested this close together run once
BACKOFF_BASE_S = 120
BACKOFF_MAX_S = 3600
BACKOFF_JITTER_S = 60


class PriceProvider(Protocol):
    key: str  # registry key, e.g. "nordpool:SE3:SEK"

    async def async_refresh(self, now: int, force: bool = False) -> ProviderStatus: ...  # never raises
    def points(self) -> tuple[list[RawPrice], Literal["spot", "total"]]: ...
    def forecast_points(self) -> list[RawPrice]: ...  # the source's own forecast beyond its real prices
    @property
    def status(self) -> ProviderStatus: ...
    @property
    def warnings(self) -> tuple[str, ...]: ...  # e.g. "assumed_mwh" -> price_unit_guess
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]: ...  # called when data changed
    def close(self) -> None: ...
    def as_dict(self) -> dict: ...
    def restore(self, d: dict) -> None: ...


class WeatherProvider(Protocol):
    key: str

    async def async_refresh(self, now: int, force: bool = False) -> ProviderStatus: ...
    def series(self) -> WeatherSeries | None: ...
    async def async_backfill(self, start: date, end: date) -> WeatherSeries | None: ...
    @property
    def status(self) -> ProviderStatus: ...
    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]: ...
    def close(self) -> None: ...
    def as_dict(self) -> dict: ...
    def restore(self, d: dict) -> None: ...


class ProviderError(Exception):
    """A failed fetch: network, HTTP status, service error or unexpected payload."""

    def __init__(self, message: str, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ProviderBase:
    """Status bookkeeping, back-off, same-tick de-duplication, change listeners and HTTP."""

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        self.hass = hass
        self.key = key
        self._lock = asyncio.Lock()
        self._rng = random.Random(zlib.crc32(key.encode()))
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[Callable[[], None]] = []
        self._failures = 0
        self._last_eval: int | None = None
        self._last_attempt: int | None = None
        self._last_success: int | None = None
        self._last_error: str | None = None
        self._next_attempt: int | None = None
        self._user_agent: str | None = None

    async def async_refresh(self, now: int, force: bool = False) -> ProviderStatus:
        """Update if due; never raises. Calls within 60 s of the last one return the current status."""
        async with self._lock:
            if force or self._last_eval is None or abs(now - self._last_eval) >= SAME_TICK_S:
                self._last_eval = now
                try:
                    await self._async_update(now, force)
                except ProviderError as err:
                    self._failure(now, str(err), err.retry_after_s)
                except Exception as err:
                    _LOGGER.exception("%s: unexpected refresh error", self.key)
                    self._failure(now, f"internal: {err!r}")
        return self.status

    async def _async_update(self, now: int, force: bool) -> None:
        raise NotImplementedError

    def _backing_off(self, now: int) -> bool:
        return self._failures > 0 and self._next_attempt is not None and now < self._next_attempt

    def _success(self, now: int) -> None:
        self._failures = 0
        self._last_success = now
        self._last_error = None
        self._next_attempt = None

    def _failure(self, now: int, error: str, delay_s: int | None = None, backoff: bool = True) -> None:
        """Record an error; back off min(60 min, 2^n × 2 min) + 0..60 s jitter unless `delay_s` is given."""
        self._last_error = error
        if not backoff:
            return
        self._failures += 1
        if delay_s is None:
            delay_s = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (self._failures - 1))
        self._next_attempt = now + delay_s + int(self._rng.uniform(0, BACKOFF_JITTER_S))
        _LOGGER.debug("%s: %s; next attempt in %d s", self.key, error, self._next_attempt - now)

    def _horizon_end(self) -> int | None:
        return None

    def _planned(self) -> int | None:
        return None

    @property
    def status(self) -> ProviderStatus:
        return ProviderStatus(
            ok=self._last_error is None,
            last_success=self._last_success,
            last_attempt=self._last_attempt,
            last_error=self._last_error,
            next_attempt=self._next_attempt if self._failures else self._planned(),
            horizon_end=self._horizon_end(),
        )

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call `cb` whenever the provider's data changes; returns the remover."""
        self._listeners.append(cb)

        def remove() -> None:
            if cb in self._listeners:
                self._listeners.remove(cb)

        return remove

    def _notify(self) -> None:
        for cb in list(self._listeners):
            cb()

    def close(self) -> None:
        """Stop state listeners; called by the registry when the last user releases the provider."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._listeners.clear()

    async def get_json(self, url: str, timeout_s: float) -> tuple[int, Any]:
        """(HTTP status, parsed JSON body or None). Network errors raise ProviderError."""
        if self._user_agent is None:
            integration = await async_get_integration(self.hass, DOMAIN)
            self._user_agent = f"HomeAssistant-{DOMAIN}/{integration.version}"
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                url, headers={"User-Agent": self._user_agent}, timeout=aiohttp.ClientTimeout(total=timeout_s)
            ) as resp:
                if resp.status == 204:
                    return resp.status, None
                try:
                    return resp.status, await resp.json(content_type=None)
                except ValueError:
                    return resp.status, None
        except (aiohttp.ClientError, TimeoutError) as err:
            raise ProviderError(f"network: {err!r}") from err

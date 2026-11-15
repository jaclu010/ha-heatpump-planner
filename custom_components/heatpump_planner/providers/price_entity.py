"""Any sensor/event entity with a price-list attribute, parsed by core.price_parse. No network."""

from __future__ import annotations

from typing import Literal

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..core.price_parse import PriceListSpec, parse
from ..core.types import RawPrice
from . import ProviderBase


def _encode(points: list[RawPrice]) -> list[list[float]]:
    return [[p.start, p.end, p.value] for p in points]


def _decode(rows: list) -> list[RawPrice]:
    return [RawPrice(int(s), int(e), float(v)) for s, e, v in rows]


class EntityPriceProvider(ProviderBase):
    """Re-parses on every state/attribute change and on each refresh; keeps the last good list."""

    def __init__(self, hass: HomeAssistant, key: str, entity_id: str, spec: PriceListSpec) -> None:
        super().__init__(hass, key)
        self.entity_id = entity_id
        self.spec = spec
        self._points: list[RawPrice] = []
        self._forecast: list[RawPrice] = []
        self._warnings: tuple[str, ...] = ()
        self._unsubs.append(async_track_state_change_event(hass, [entity_id], self._on_state_change))

    @callback
    def _on_state_change(self, event: Event[EventStateChangedData]) -> None:
        self._parse(int(dt_util.utcnow().timestamp()))

    async def _async_update(self, now: int, force: bool) -> None:
        self._parse(now)

    def _parse(self, now: int) -> None:
        self._last_attempt = now
        state = self.hass.states.get(self.entity_id)
        if state is None:
            self._failure(now, "entity_missing", backoff=False)
            return
        parsed = parse(
            state.attributes,
            self.spec,
            state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            self.hass.config.time_zone,
            now,
        )
        self._warnings = tuple(w for w in parsed.warnings if w != "no_current_prices")
        if not parsed.points:
            self._failure(now, "no_prices: " + ", ".join(parsed.warnings), backoff=False)
            return
        changed = parsed.points != self._points or parsed.forecast != self._forecast
        self._points, self._forecast = parsed.points, parsed.forecast
        self._success(now)
        if changed:
            self._notify()

    def points(self) -> tuple[list[RawPrice], Literal["spot", "total"]]:
        return list(self._points), self.spec.kind

    def forecast_points(self) -> list[RawPrice]:
        return list(self._forecast)

    @property
    def warnings(self) -> tuple[str, ...]:
        return self._warnings

    def _horizon_end(self) -> int | None:
        return self._points[-1].end if self._points else None

    def as_dict(self) -> dict:
        return {"points": _encode(self._points), "forecast": _encode(self._forecast)}

    def restore(self, d: dict) -> None:
        self._points = _decode(d.get("points") or [])
        self._forecast = _decode(d.get("forecast") or [])

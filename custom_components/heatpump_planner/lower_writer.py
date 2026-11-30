"""v0.4 LowerSetpointWriter: writes the floor-heating setpoint to one or more entities and watches them.

number / input_number: `set_value`; climate: `climate.set_temperature` (its `temperature` attribute is the
setpoint). The same value goes to every entity. Like the offset writer it remembers its own call contexts,
classifies other changes as external and, in live mode, holds for the external/user hold time; it releases
to the fallback setpoint when leaving live and (unless restarting) when Home Assistant stops, but only while
the entities still hold its own last value. The local floor-heating controller keeps regulating the loops in
every case.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import probatio as vol
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    CONF_EXTERNAL_HOLD_MIN,
    CONF_LOWER_FALLBACK_SP,
    CONF_LOWER_SP_MAX,
    CONF_LOWER_SP_MIN,
    CONF_RESTORE_ON_STOP,
    CONF_USER_HOLD_MIN,
    OPTION_DEFAULTS,
)
from .core import defaults as d
from .core.types import Mode, Reason
from .writer import now_ts

_LOGGER = logging.getLogger(__name__)
_CONTEXTS = 32
_EVENTS = 50
_EQ = 0.01


def entity_step(state: State | None) -> float:
    """The setpoint resolution an entity reports (climate `target_temp_step`, number `step`), default 0.5."""
    if state is None:
        return 0.5
    key = "target_temp_step" if split_entity_id(state.entity_id)[0] == "climate" else "step"
    try:
        step = float(state.attributes.get(key) or 0.5)
    except (TypeError, ValueError):
        return 0.5
    return step if step > 0 else 0.5


def setpoint_of(state: State | None) -> float | None:
    """The setpoint an entity shows: a climate's `temperature` attribute, else the numeric state."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    raw = (
        state.attributes.get("temperature")
        if split_entity_id(state.entity_id)[0] == "climate"
        else state.state
    )
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


class LowerSetpointWriter:
    """Writes and watches the lower-zone setpoint entities."""

    def __init__(self, hass: HomeAssistant, entity_ids: list[str], options: Mapping[str, Any],
                 save: Callable[[], Awaitable[None]], on_external: Callable[[], None] | None = None) -> None:  # fmt: skip
        self.hass = hass
        self.entity_ids = list(entity_ids)
        self._opt = {**OPTION_DEFAULTS, **{k: v for k, v in options.items() if v is not None}}
        self._save = save
        self._on_external = on_external
        self.mode = (
            Mode.SHADOW
        )  # effective: live only while the floor-heating select and the planner are live
        self._contexts: deque[str] = deque(maxlen=_CONTEXTS)
        self._last_write: tuple[int, float] | None = None
        self._values: dict[str, float] = {}  # entity -> the last value written to it successfully
        self._writes: list[list[Any]] = []  # [ts, value, reason]
        self._events: deque[dict[str, Any]] = deque(maxlen=_EVENTS)
        self._hold_until: int | None = None
        self._hold_reason: Reason | None = None
        self._unsub: CALLBACK_TYPE | None = None
        self._stopped = False

    # --- lifecycle ------------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        self._stopped = False
        if self.entity_ids:
            self._unsub = async_track_state_change_event(self.hass, self.entity_ids, self._on_state)
        return self._stop

    @callback
    def _stop(self) -> None:
        self._stopped = True
        if self._unsub:
            self._unsub()
            self._unsub = None

    def tick(self, now: int) -> None:
        if self._hold_until is not None and self._hold_until <= now:
            self._hold_until = self._hold_reason = None

    def resume(self) -> None:
        self._hold_until = self._hold_reason = None

    # --- views ----------------------------------------------------------------------------------------------

    def currents(self) -> tuple[float | None, ...]:
        return tuple(setpoint_of(self.hass.states.get(e)) for e in self.entity_ids)

    def current(self) -> float | None:
        """The setpoint in force: the first available entity's value."""
        return next((v for v in self.currents() if v is not None), None)

    @property
    def last_write(self) -> tuple[int, float] | None:
        return self._last_write

    @property
    def hold_until(self) -> int | None:
        return self._hold_until

    @property
    def hold_reason(self) -> Reason | None:
        return self._hold_reason

    def write_times(self, now: int) -> tuple[int, ...]:
        return tuple(int(w[0]) for w in self._writes if w[0] > now - 86400)

    def _ours(self, eid: str) -> bool:
        """The entity still shows the value we last wrote to it (within half its own step: devices round)."""
        value = self._values.get(eid)
        state = self.hass.states.get(eid)
        cur = setpoint_of(state)
        return value is not None and cur is not None and abs(cur - value) <= max(_EQ, entity_step(state) / 2)

    def holds_our_value(self) -> bool:
        """At least one entity still holds our last value (each is released on its own)."""
        return any(self._ours(e) for e in self.entity_ids)

    def fallback(self, target: float) -> float:
        fb = self._opt.get(CONF_LOWER_FALLBACK_SP)
        value = float(fb) if fb is not None else float(target)
        lo, hi = float(self._opt[CONF_LOWER_SP_MIN]), float(self._opt[CONF_LOWER_SP_MAX])
        return min(max(value, lo), max(hi, lo))

    # --- writes ---------------------------------------------------------------------------------------------

    async def async_write(self, value: float, reason: Reason, *, live_only: bool = True,
                          only: list[str] | None = None, timeout_s: float = d.WRITE_TIMEOUT_S) -> bool:  # fmt: skip
        """Write `value` to every entity (or `only` these); True when at least one call succeeded. The write is
        logged before the calls (persisted) and taken back when every call failed."""
        targets = self.entity_ids if only is None else only
        if (live_only and self.mode != Mode.LIVE) or self._stopped or not targets:
            return False
        now = now_ts()
        prev = self._last_write
        self._last_write = (now, float(value))
        logged = [now, float(value), str(reason)]
        self._writes = [w for w in self._writes if w[0] > now - d.WRITE_LOG_S] + [logged]
        await self._save()
        ok_ids: list[str] = []
        if not (live_only and (self.mode != Mode.LIVE or self._stopped)):
            results = await asyncio.gather(*(self._call(eid, value, timeout_s) for eid in targets))
            ok_ids = [eid for eid, ok in zip(targets, results, strict=True) if ok]
        if not ok_ids:
            self._writes = [w for w in self._writes if w is not logged]
            self._last_write = prev
            return False
        for eid in ok_ids:
            self._values[eid] = float(value)
        return True

    async def _call(self, eid: str, value: float, timeout_s: float) -> bool:
        ctx = Context()
        self._contexts.append(ctx.id)
        domain = split_entity_id(eid)[0]
        if domain == "climate":
            service, data = "set_temperature", {"entity_id": eid, "temperature": value}
        else:
            service, data = "set_value", {"entity_id": eid, "value": value}
        try:
            async with asyncio.timeout(timeout_s):
                await self.hass.services.async_call(domain, service, data, blocking=True, context=ctx)
        except (HomeAssistantError, TimeoutError, vol.Invalid) as err:
            _LOGGER.warning("Writing the floor-heating setpoint %s = %s failed: %r", eid, value, err)
            return False
        return True

    async def async_release(self, target: float, timeout_s: float = d.WRITE_TIMEOUT_S) -> bool:
        """Write the fallback setpoint to each entity that still holds our last value for it."""
        ours = [e for e in self.entity_ids if self._ours(e)]
        if not ours:
            return False
        return await self.async_write(self.fallback(target), Reason.RELEASE_FALLBACK, live_only=False, only=ours,
                                      timeout_s=timeout_s)  # fmt: skip

    async def async_set_mode(self, mode: Mode, target: float) -> bool:
        old, self.mode = self.mode, mode
        if old == Mode.LIVE and mode != Mode.LIVE:
            return await self.async_release(target)
        return False

    async def async_stop_release(self, target: float, restart: bool) -> bool:
        """HA stop (not a restart): back to the fallback while live and still ours (short timeout)."""
        if self.mode != Mode.LIVE or restart or not self._opt.get(CONF_RESTORE_ON_STOP, True):
            return False
        return await self.async_release(target, d.STOP_RELEASE_TIMEOUT_S)

    # --- external changes -----------------------------------------------------------------------------------

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        now = now_ts()
        new, old = setpoint_of(event.data["new_state"]), setpoint_of(event.data["old_state"])
        if new is None or old is None or abs(new - old) <= _EQ:
            return
        ctx, last = event.context, self._last_write
        tol = max(_EQ, entity_step(event.data["new_state"]) / 2)  # devices round our value to their step
        echo = last is not None and abs(new - last[1]) <= tol and now - last[0] <= d.OUR_ECHO_S
        if echo or ctx.id in self._contexts or ctx.parent_id in self._contexts:
            return
        self._events.append({"ts": now, "entity_id": event.data["entity_id"], "old": old, "new": new,
                             "user_id": ctx.user_id})  # fmt: skip
        if self.mode == Mode.LIVE:
            user = ctx.user_id is not None
            hold_s = 60 * float(self._opt[CONF_USER_HOLD_MIN] if user else self._opt[CONF_EXTERNAL_HOLD_MIN])
            self._hold_until = max(self._hold_until or 0, now + int(hold_s))
            self._hold_reason = Reason.USER_OVERRIDE if user else Reason.EXTERNAL_HOLD
        if self._on_external:
            self._on_external()

    # --- persistence ----------------------------------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        last = self._last_write
        return {
            "last_write_ts": last[0] if last else None,
            "last_write_value": last[1] if last else None,
            "writes": [list(w) for w in self._writes],
            "external_events": list(self._events),
            "hold_until": self._hold_until,
            "hold_reason": self._hold_reason,
            "values": dict(self._values),
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        ts, value = data.get("last_write_ts"), data.get("last_write_value")
        self._last_write = (int(ts), float(value)) if ts is not None and value is not None else None
        self._writes = [list(w) for w in data.get("writes") or []]
        self._events = deque((dict(e) for e in data.get("external_events") or []), maxlen=_EVENTS)
        self._hold_until = data.get("hold_until")
        reason = data.get("hold_reason")
        self._hold_reason = Reason(reason) if reason else None
        self._values = {str(k): float(v) for k, v in (data.get("values") or {}).items()}

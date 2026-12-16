"""v0.4.2 HeaterCapWriter: writes the electric heater's max-power setting (a `number`, kW) and watches it.

The setting is EEPROM-backed on many pumps (e.g. NIBE 47212), so the guard (core.heater_cap) rations the
writes; this class executes them. Like the offset writer it remembers its own call contexts, persists the
write log before each call, confirms a write by read-back (READBACK_S), classifies every other change as
external and, in live mode, holds for the external/user hold time. It releases to the nominal power when
leaving live and when Home Assistant stops (also on a restart without the heartbeat lease), but only while
the entity still holds its own last value.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import probatio as vol
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .const import (
    CONF_EXTERNAL_HOLD_MIN,
    CONF_HEATER_NOMINAL_KW,
    CONF_LEASE_ENABLED,
    CONF_RESTORE_ON_STOP,
    CONF_USER_HOLD_MIN,
    OPTION_DEFAULTS,
)
from .core import defaults as d
from .core.types import Mode, Reason
from .writer import now_ts, state_value

_LOGGER = logging.getLogger(__name__)
_CONTEXTS = 32
_EVENTS = 50
_EQ = 0.01


class HeaterCapWriter:
    """Writes and watches the heater max-power entity."""

    def __init__(self, hass: HomeAssistant, entity_id: str, options: Mapping[str, Any],
                 save: Callable[[], Awaitable[None]], on_external: Callable[[], None] | None = None) -> None:  # fmt: skip
        self.hass = hass
        self.entity_id = entity_id
        self._opt = {**OPTION_DEFAULTS, **{k: v for k, v in options.items() if v is not None}}
        self._save = save
        self._on_external = on_external
        self.mode = Mode.SHADOW  # effective: live only while the heater select and the planner are live
        self._contexts: deque[str] = deque(maxlen=_CONTEXTS)
        self._last_write: tuple[int, float] | None = None
        self._writes: list[list[Any]] = []  # [ts, value, reason]
        self._events: deque[dict[str, Any]] = deque(maxlen=_EVENTS)
        self._hold_until: int | None = None
        self._hold_reason: Reason | None = None
        self._pending: float | None = None
        self._cancel_readback: CALLBACK_TYPE | None = None
        self.unconfirmed = 0
        self._unsub: CALLBACK_TYPE | None = None
        self._stopped = False
        # v0.4.4: shadow runs the live logic on a virtual value (what live would have written) with its own log,
        # so `would_write` and `would_writes_24h` show what live would do; `raise_since` is the policy guard's
        # increase timer (per mode, reset on a mode change)
        self._shadow_value: float | None = None
        self._shadow_writes: list[list[Any]] = []  # [ts, value, reason]
        self.raise_since: int | None = None

    # --- lifecycle ------------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        self._stopped = False
        self._unsub = async_track_state_change_event(self.hass, [self.entity_id], self._on_state)
        return self._stop

    @callback
    def _stop(self) -> None:
        self._stopped = True
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._end_readback()

    def tick(self, now: int) -> None:
        if self._hold_until is not None and self._hold_until <= now:
            self._hold_until = self._hold_reason = None

    def resume(self) -> None:
        self._hold_until = self._hold_reason = None

    # --- views ----------------------------------------------------------------------------------------------

    def current(self) -> float | None:
        return state_value(self.hass.states.get(self.entity_id))

    def entity_range(self) -> tuple[float | None, float | None, float | None]:
        """(min, max, step) attributes of the entity; None where missing."""
        state = self.hass.states.get(self.entity_id)
        out: list[float | None] = []
        for key in ("min", "max", "step"):
            try:
                v = state.attributes.get(key) if state is not None else None
                out.append(float(v) if v is not None else None)
            except (TypeError, ValueError):
                out.append(None)
        return out[0], out[1], out[2]

    def nominal(self) -> float | None:
        """The restore value: the option, else the entity's max (None while neither is known)."""
        value = self._opt.get(CONF_HEATER_NOMINAL_KW)
        if value is not None:
            return float(value)
        return self.entity_range()[1]

    @property
    def last_write(self) -> tuple[int, float] | None:
        return self._last_write

    @property
    def hold_until(self) -> int | None:
        return self._hold_until

    def write_times(self, now: int) -> tuple[int, ...]:
        return tuple(int(w[0]) for w in self._writes if w[0] > now - 86400)

    def writes_log(self) -> list[list[Any]]:
        return [list(w) for w in self._writes]

    # --- v0.4.4: shadow bookkeeping -----------------------------------------------------------------------

    def shadow_value(self) -> float | None:
        """The value live would have in the entity now (the entity's value until shadow would have written)."""
        return self._shadow_value if self._shadow_value is not None else self.current()

    def shadow_write_times(self, now: int) -> tuple[int, ...]:
        return tuple(int(w[0]) for w in self._shadow_writes if w[0] > now - 86400)

    @property
    def shadow_last_write(self) -> tuple[int, float] | None:
        w = self._shadow_writes[-1] if self._shadow_writes else None
        return (int(w[0]), float(w[1])) if w else None

    def shadow_note(self, now: int, value: float, reason: str) -> None:
        """A write live would have made now (shadow)."""
        self._shadow_value = float(value)
        self._shadow_writes = [w for w in self._shadow_writes if w[0] > now - d.WRITE_LOG_S]
        self._shadow_writes.append([int(now), float(value), str(reason)])

    def shadow_reset(self) -> None:
        self._shadow_value = None
        self.raise_since = None

    def holds_our_value(self) -> bool:
        if self._last_write is None:
            return False
        if self._pending is not None and abs(self._pending - self._last_write[1]) <= _EQ:
            return True
        cur = self.current()
        return cur is not None and abs(cur - self._last_write[1]) <= _EQ

    # --- writes ---------------------------------------------------------------------------------------------

    async def async_write(self, value: float, reason: Reason, *, live_only: bool = True,
                          timeout_s: float = d.WRITE_TIMEOUT_S) -> bool:  # fmt: skip
        """Write `value` (kW); logged (persisted) before the call and taken back if it fails."""
        if (live_only and self.mode != Mode.LIVE) or self._stopped:
            return False
        now = now_ts()
        prev = self._last_write
        self._last_write = (now, float(value))
        logged = [now, float(value), str(reason)]
        self._writes = [w for w in self._writes if w[0] > now - d.WRITE_LOG_S] + [logged]
        await self._save()
        if live_only and (self.mode != Mode.LIVE or self._stopped):
            self._writes = [w for w in self._writes if w is not logged]
            self._last_write = prev
            return False
        ctx = Context()
        self._contexts.append(ctx.id)
        domain = split_entity_id(self.entity_id)[0]
        try:
            async with asyncio.timeout(timeout_s):
                await self.hass.services.async_call(
                    domain,
                    "set_value",
                    {"entity_id": self.entity_id, "value": value},
                    blocking=True,
                    context=ctx,
                )
        except (HomeAssistantError, TimeoutError, vol.Invalid) as err:
            _LOGGER.warning("Writing the heater max power %s = %s failed: %r", self.entity_id, value, err)
            self._writes = [w for w in self._writes if w is not logged]
            self._last_write = prev
            return False
        if reason == Reason.HEATER_CAP_EMERGENCY:
            _LOGGER.warning("Indoor below the minimum temperature: heater max power released to %s kW", value)
        self._end_readback()
        cur = self.current()
        if cur is not None and abs(cur - value) <= _EQ:
            self.unconfirmed = 0
        else:
            self._pending = float(value)
            self._cancel_readback = async_call_later(self.hass, d.READBACK_S, self._readback_missed)
        return True

    @callback
    def _end_readback(self) -> None:
        self._pending = None
        if self._cancel_readback:
            self._cancel_readback()
            self._cancel_readback = None

    @callback
    def _readback_missed(self, _now: Any) -> None:
        self._cancel_readback = None
        if self._pending is None:
            return
        self._pending = None
        self.unconfirmed += 1
        _LOGGER.warning("%s did not confirm the heater max power within %s s", self.entity_id, d.READBACK_S)

    async def async_release(self, timeout_s: float = d.WRITE_TIMEOUT_S) -> bool:
        """Back to the nominal power if the entity still holds our last value (and it is not nominal)."""
        nominal = self.nominal()
        if nominal is None or not self.holds_our_value():
            return False
        cur = self.current()
        if cur is not None and abs(cur - nominal) <= _EQ:
            return False
        return await self.async_write(nominal, Reason.RELEASE_FALLBACK, live_only=False, timeout_s=timeout_s)

    async def async_set_mode(self, mode: Mode) -> bool:
        old, self.mode = self.mode, mode
        if old != mode:
            self.shadow_reset()  # shadow starts again from the entity's value; the increase timer restarts
        if old == Mode.LIVE and mode != Mode.LIVE:
            return await self.async_release()
        return False

    async def async_stop_release(self, restart: bool) -> bool:
        """HA stop: back to nominal while live and still ours; a restart with the lease keeps the value (the
        lease's revert covers a restart that never comes back)."""
        if self.mode != Mode.LIVE or not self._opt.get(CONF_RESTORE_ON_STOP, True):
            return False
        if restart and self._opt.get(CONF_LEASE_ENABLED):
            return False
        return await self.async_release(d.STOP_RELEASE_TIMEOUT_S)

    # --- external changes -----------------------------------------------------------------------------------

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        now = now_ts()
        new, old = state_value(event.data["new_state"]), state_value(event.data["old_state"])
        if new is not None and self._pending is not None and abs(new - self._pending) <= _EQ:
            self._end_readback()
            self.unconfirmed = 0
        if new is None or old is None or abs(new - old) <= _EQ:
            return
        ctx, last = event.context, self._last_write
        echo = last is not None and abs(new - last[1]) <= _EQ and now - last[0] <= d.OUR_ECHO_S
        if echo or ctx.id in self._contexts or ctx.parent_id in self._contexts:
            return
        self._events.append({"ts": now, "old": old, "new": new, "user_id": ctx.user_id})
        self._shadow_value = None  # shadow follows a value set from outside, as live would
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
            "shadow_value": self._shadow_value,
            "shadow_writes": [list(w) for w in self._shadow_writes],
            "raise_since": self.raise_since,
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        ts, value = data.get("last_write_ts"), data.get("last_write_value")
        self._last_write = (int(ts), float(value)) if ts is not None and value is not None else None
        self._writes = [list(w) for w in data.get("writes") or []]
        self._events = deque((dict(e) for e in data.get("external_events") or []), maxlen=_EVENTS)
        self._hold_until = data.get("hold_until")
        reason = data.get("hold_reason")
        self._hold_reason = Reason(reason) if reason else None
        sv = data.get("shadow_value")
        self._shadow_value = float(sv) if sv is not None else None
        self._shadow_writes = [list(w) for w in data.get("shadow_writes") or []]
        rs = data.get("raise_since")
        self.raise_since = int(rs) if rs is not None else None

"""OutputWriter: executes guard decisions on the output entity and watches it.

Tracks the contexts of its own calls, persists the write log before each call, confirms writes by read-back,
classifies every other change of the output (ours / ignored / external), holds and locks out on external
writers in live mode, beats the heartbeat lease and performs release writes.

The coordinator owns the instance: it sets `mode`, calls `tick(now)` every tick, adapts the guard's limits
with `limits()`, and stores `as_dict()` in PlannerStore["writer"]. `save` must persist the store at once.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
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
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import issues
from .const import (
    CONF_EXTERNAL_HOLD_MIN,
    CONF_FALLBACK_OFFSET,
    CONF_LEASE_ENABLED,
    CONF_LEASE_ENTITY,
    CONF_LEASE_KIND,
    CONF_LEASE_TOPIC,
    CONF_RELEASE_ON_LEAVE_LIVE,
    CONF_RESTORE_ON_STOP,
    CONF_USER_HOLD_MIN,
    LEASE_TOPIC_TEMPLATE,
    OPTION_DEFAULTS,
)
from .core import defaults as d
from .core.types import Mode, Reason, WriteDecision, WriteLimits

_LOGGER = logging.getLogger(__name__)

_CONTEXTS = 32  # own call contexts remembered
_EVENTS = 100  # external events kept
_EQ = 0.01  # value equality tolerance


def now_ts() -> int:
    """Current UTC epoch seconds (follows HA's time, so tests can freeze it)."""
    return int(dt_util.utcnow().timestamp())


def state_value(state: State | None) -> float | None:
    """Numeric value of a state; None when missing, blank or not numeric."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        return float(state.state)
    except ValueError:
        return None


@dataclass(frozen=True)
class ExternalState:
    hold_until: int | None
    lockout_until: int | None
    events: tuple[tuple[int, float | None, float | None, str | None], ...]  # (ts, old, new, user_id)
    observed_offset: float | None
    hold_reason: Reason | None = None  # USER_OVERRIDE or EXTERNAL_HOLD while a hold is set

    def active(self, now: int) -> bool:
        """A hold or lockout is in force (binary_sensor.external_override)."""
        return any(t is not None and t > now for t in (self.hold_until, self.lockout_until))


class OutputWriter:
    """Writes the offset entity (number/input_number) and detects other writers."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        entity_id: str,
        options: Mapping[str, Any],
        save: Callable[[], Awaitable[None]],
        on_external: Callable[[], None] | None = None,
    ) -> None:
        """`save` persists the store immediately; `on_external` is called after each external change."""
        self.hass = hass
        self.entry_id = entry_id
        self.entity_id = entity_id
        self._opt = {**OPTION_DEFAULTS, **options}
        self._save = save
        self._on_external = on_external
        self.mode = Mode.SHADOW
        self.not_confirming = False  # 3 read-back misses: force RULE, double min_interval
        self.available_since: int | None = None
        self._unavailable_since: int | None = None
        self._observed: float | None = None
        self._contexts: deque[str] = deque(maxlen=_CONTEXTS)
        self._last_write: tuple[int, float] | None = None
        self._writes: list[list[Any]] = []  # [ts, value, reason]
        self._events: deque[dict[str, Any]] = deque(maxlen=_EVENTS)
        self._lockout_events: list[int] = []  # external changes seen in live mode (lockout counting)
        self._hold_until: int | None = None
        self._hold_reason: Reason | None = None
        self._lockout_until: int | None = None
        self._fail = 0
        self._unconfirmed = 0
        self._release_attempted: dict[str, Any] | None = None
        self._pending: float | None = None  # value awaiting read-back
        self._cancel_readback: CALLBACK_TYPE | None = None
        self._unsub: CALLBACK_TYPE | None = None
        self._stopped = False

    # --- lifecycle --------------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start watching the output; returns the stop callback."""
        self._stopped = False
        self._track_availability(state_value(self.hass.states.get(self.entity_id)), now_ts())
        self._unsub = async_track_state_change_event(self.hass, [self.entity_id], self._on_state)
        return self._stop

    @callback
    def _stop(self) -> None:
        self._stopped = True  # a tick still running after unload must not write
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._end_readback()

    @callback
    def tick(self, now: int) -> None:
        """Expire holds and lockouts; keep the output_unavailable issue in sync (every tick)."""
        if self._hold_until is not None and self._hold_until <= now:
            self._hold_until = self._hold_reason = None
        if self._lockout_until is not None and self._lockout_until <= now:
            self._lockout_until = None
            issues.delete_external_writer(self.hass, self.entry_id)
        gone = self._unavailable_since
        if self.mode == Mode.LIVE and gone is not None and now - gone > d.OUTPUT_ISSUE_S:
            issues.create_output_unavailable(self.hass, self.entry_id, self.entity_id)
        elif gone is None or self.mode != Mode.LIVE:
            issues.delete_output_unavailable(self.hass, self.entry_id)

    def resume(self) -> None:
        """Clear holds and the conflict lockout (button/service `resume`)."""
        self._hold_until = self._hold_reason = self._lockout_until = None
        self._lockout_events.clear()
        issues.delete_external_writer(self.hass, self.entry_id)

    # --- views ------------------------------------------------------------------------------------------------

    @property
    def external(self) -> ExternalState:
        return ExternalState(
            hold_until=self._hold_until,
            lockout_until=self._lockout_until,
            events=tuple((e["ts"], e["old"], e["new"], e["user_id"]) for e in self._events),
            observed_offset=self._observed,
            hold_reason=self._hold_reason,
        )

    @property
    def last_write(self) -> tuple[int, float] | None:
        return self._last_write

    def writes_last_24h(self, now: int) -> int:
        return sum(1 for w in self._writes if w[0] > now - 86400)

    def recent_writes(self, now: int, window_s: float) -> tuple[tuple[int, float], ...]:
        """v0.4.5: (ts, value) of this writer's writes in the last `window_s`, oldest first."""
        return tuple((int(w[0]), float(w[1])) for w in self._writes if w[0] > now - window_s)

    def current(self) -> float | None:
        """The output's current numeric value."""
        return state_value(self.hass.states.get(self.entity_id))

    def holds_our_value(self) -> bool:
        """The output still shows our last written value, or that write still awaits its echo."""
        if self._last_write is None:
            return False
        if self._pending is not None and abs(self._pending - self._last_write[1]) <= _EQ:
            return True
        cur = self.current()
        return cur is not None and abs(cur - self._last_write[1]) <= _EQ

    def limits(self, base: WriteLimits) -> WriteLimits:
        """`base` with min_interval doubled while writes are not confirming."""
        return replace(base, min_interval_s=2 * base.min_interval_s) if self.not_confirming else base

    @property
    def _fallback(self) -> int:
        return int(self._opt[CONF_FALLBACK_OFFSET])

    # --- writes -----------------------------------------------------------------------------------------------

    async def async_apply(self, dec: WriteDecision) -> bool:
        """Execute a WriteDecision; True when the service call succeeded."""
        if not dec.write or dec.value is None:
            return False
        if "emergency_in_lockout" in dec.notes:
            issues.create_external_writer(self.hass, self.entry_id, self.entity_id, severe=True)
        return await self._async_write(dec.value, dec.reason, d.WRITE_TIMEOUT_S, live_only=True)

    async def async_release(self, value: int, reason: Reason, timeout_s: float) -> bool:
        """Write `value` without the guard (release paths); recorded as `release_attempted`."""
        self._release_attempted = {"ts": now_ts(), "value": value, "reason": str(reason), "ok": None}
        ok = await self._async_write(value, reason, timeout_s)
        self._release_attempted["ok"] = ok
        return ok

    async def _async_write(
        self, value: int, reason: Reason, timeout_s: float, *, live_only: bool = False
    ) -> bool:
        """`live_only`: a planner write, dropped if live mode ended (or the writer stopped) during the save."""
        if live_only and (self.mode != Mode.LIVE or self._stopped):
            return False
        now = now_ts()
        ctx = Context()
        prev = self._last_write
        self._contexts.append(ctx.id)
        self._last_write = (now, float(value))
        self._writes = [w for w in self._writes if w[0] > now - d.WRITE_LOG_S]
        logged = [now, value, str(reason)]
        self._writes.append(logged)
        await self._save()  # counting a failed write is the safe direction
        if live_only and (self.mode != Mode.LIVE or self._stopped):
            self._writes = [w for w in self._writes if w is not logged]
            if self._last_write == (now, float(value)):
                self._last_write = prev
            return False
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
        except (HomeAssistantError, TimeoutError, vol.Invalid) as err:  # incl. ServiceNotFound/Validation
            self._fail += 1
            _LOGGER.warning(
                "Writing %s = %s failed (%s in a row): %r", self.entity_id, value, self._fail, err
            )
            if self._fail >= d.WRITE_FAIL_LIMIT:
                issues.create_output_write_failed(self.hass, self.entry_id, "service_failed")
            return False
        self._fail = 0
        if not self._unconfirmed:
            issues.delete_output_write_failed(self.hass, self.entry_id)
        self._end_readback()
        cur = self.current()
        if cur is not None and abs(cur - value) <= _EQ:
            self._confirmed()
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
    def _confirmed(self) -> None:
        self._end_readback()
        self._unconfirmed = 0
        self.not_confirming = False
        if not self._fail:
            issues.delete_output_write_failed(self.hass, self.entry_id)

    @callback
    def _readback_missed(self, _now: Any) -> None:
        self._cancel_readback = None
        if self._pending is None:
            return
        self._pending = None
        self._unconfirmed += 1
        _LOGGER.warning("%s did not confirm our write within %s s", self.entity_id, d.READBACK_S)
        if self._unconfirmed >= d.READBACK_MISS_LIMIT:
            self.not_confirming = True
            issues.create_output_write_failed(self.hass, self.entry_id, "not_confirming")

    # --- external changes -------------------------------------------------------------------------------------

    @callback
    def _track_availability(self, value: float | None, now: int) -> None:
        if value is None:
            self.available_since = None
            self._unavailable_since = self._unavailable_since or now
        else:
            self._observed = value
            self._unavailable_since = None
            self.available_since = self.available_since or now

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        now = now_ts()
        new, old = state_value(event.data["new_state"]), state_value(event.data["old_state"])
        self._track_availability(new, now)
        if new is not None and self._pending is not None and abs(new - self._pending) <= _EQ:
            self._confirmed()
        if new is None or old is None or abs(new - old) <= _EQ:
            return  # ignored: blank or unchanged
        ctx, last = event.context, self._last_write
        # ours: our context, or our value echoed within OUR_ECHO_S (the MQTT round trip outlives the context)
        echo = last is not None and abs(new - last[1]) <= _EQ and now - last[0] <= d.OUR_ECHO_S
        if echo or ctx.id in self._contexts or ctx.parent_id in self._contexts:
            return
        self._events.append(
            {"ts": now, "old": old, "new": new, "user_id": ctx.user_id, "parent_id": ctx.parent_id}
        )
        if self.mode == Mode.LIVE:
            self._react(now, user=ctx.user_id is not None)
        if self._on_external:
            self._on_external()

    @callback
    def _react(self, now: int, *, user: bool) -> None:
        """Live mode: hold (user or external), lockout after LOCKOUT_EVENTS changes within LOCKOUT_S."""
        hold_s = 60 * (self._opt[CONF_USER_HOLD_MIN] if user else self._opt[CONF_EXTERNAL_HOLD_MIN])
        self._hold_until = max(self._hold_until or 0, now + int(hold_s))
        self._hold_reason = Reason.USER_OVERRIDE if user else Reason.EXTERNAL_HOLD
        self._lockout_events = [t for t in self._lockout_events if t > now - d.LOCKOUT_S] + [now]
        locked = self._lockout_until is not None and self._lockout_until > now
        if locked or len(self._lockout_events) >= d.LOCKOUT_EVENTS:
            self._lockout_until = now + d.LOCKOUT_S
            issues.create_external_writer(self.hass, self.entry_id, self.entity_id)
            _LOGGER.warning("Another controller is writing %s; planner writes locked out", self.entity_id)

    # --- mode transitions and release -------------------------------------------------------------------------

    async def async_set_mode(self, mode: Mode, now: int) -> bool:
        """Switch mode; leaving live ends the lease and releases if we still own the output."""
        old, self.mode = self.mode, mode
        if old != Mode.LIVE or mode == Mode.LIVE:
            return False
        await self._async_lease_end(now)
        if self._opt[CONF_RELEASE_ON_LEAVE_LIVE] and self.holds_our_value():
            return await self.async_release(self._fallback, Reason.RELEASE_FALLBACK, d.WRITE_TIMEOUT_S)
        return False

    async def async_stop_release(self, restart: bool = False) -> bool:
        """HA stop: best-effort release when live and below the fallback (delivery not guaranteed).

        On a restart with the heartbeat lease enabled nothing is written: the planner is back within
        minutes and the lease's own revert (an automation or the pump) covers a restart that never comes
        back. Releasing there only gave a burst of fallback heat for the 30-40 min until the next write.
        """
        cur = self.current()
        if (
            self.mode != Mode.LIVE
            or not self._opt[CONF_RESTORE_ON_STOP]
            or cur is None
            or cur >= self._fallback
        ):
            return False
        if restart and self._opt.get(CONF_LEASE_ENABLED):
            _LOGGER.info(
                "Home Assistant restart: offset %s kept, the heartbeat lease covers a lasting stop", cur
            )
            return False
        return await self.async_release(self._fallback, Reason.RELEASE_FALLBACK, d.STOP_RELEASE_TIMEOUT_S)

    async def async_release_if_ours(self, *, only_if_ours: bool = True) -> bool:
        """Remove (only if the output still holds our write) or disable (`only_if_ours=False`) while live."""
        if self.mode != Mode.LIVE or (only_if_ours and not self.holds_our_value()):
            return False
        return await self.async_release(self._fallback, Reason.RELEASE_FALLBACK, d.WRITE_TIMEOUT_S)

    # --- heartbeat lease --------------------------------------------------------------------------------------

    async def async_lease_beat(self, now: int, extra: Mapping[str, Any] | None = None) -> None:
        """Publish the heartbeat lease; live mode with the lease enabled only. `extra` (v0.4.2) adds fields,
        e.g. the heater's max power now and its nominal value to restore."""
        if self.mode != Mode.LIVE or not self._opt.get(CONF_LEASE_ENABLED):
            return
        if self._opt[CONF_LEASE_KIND] == "mqtt":
            payload = {
                "ts": now,
                "offset": self.current(),
                "fallback": self._fallback,
                "expires": now + d.LEASE_EXPIRES_S,
                **(extra or {}),
            }
            await self._async_publish(payload)
            return
        entity = self._opt.get(CONF_LEASE_ENTITY)
        if not entity:
            return
        domain = split_entity_id(entity)[0]
        if domain == "input_datetime":
            await self._async_call(domain, "set_datetime", {"entity_id": entity, "timestamp": now})
        elif domain == "counter":
            await self._async_call(domain, "increment", {"entity_id": entity})
        else:
            await self._async_call(domain, "set_value", {"entity_id": entity, "value": now})

    async def _async_lease_end(self, now: int) -> None:
        if self._opt.get(CONF_LEASE_ENABLED) and self._opt[CONF_LEASE_KIND] == "mqtt":
            await self._async_publish({"ts": now, "expires": 0})

    async def _async_publish(self, payload: dict[str, Any]) -> None:
        topic = self._opt.get(CONF_LEASE_TOPIC) or LEASE_TOPIC_TEMPLATE.format(entry_id=self.entry_id)
        await self._async_call(
            "mqtt", "publish", {"topic": topic, "payload": json.dumps(payload), "retain": True}
        )

    async def _async_call(self, domain: str, service: str, data: dict[str, Any]) -> None:
        try:
            async with asyncio.timeout(d.WRITE_TIMEOUT_S):
                await self.hass.services.async_call(domain, service, data, blocking=True)
        except (HomeAssistantError, TimeoutError, vol.Invalid) as err:
            _LOGGER.warning("Lease %s.%s failed: %r", domain, service, err)

    # --- persistence ------------------------------------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        last = self._last_write
        return {
            "last_write_ts": last[0] if last else None,
            "last_write_value": last[1] if last else None,
            "writes": [list(w) for w in self._writes],
            "external_events": list(self._events),
            "external_hold_until": self._hold_until,
            "hold_reason": self._hold_reason,
            "lockout_until": self._lockout_until,
            "lockout_events": list(self._lockout_events),
            "consecutive_fail": self._fail,
            "consecutive_unconfirmed": self._unconfirmed,
            "not_confirming": self.not_confirming,
            "release_attempted": self._release_attempted,
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        ts, value = data.get("last_write_ts"), data.get("last_write_value")
        self._last_write = (int(ts), float(value)) if ts is not None and value is not None else None
        self._writes = [list(w) for w in data.get("writes") or []]
        self._events = deque((dict(e) for e in data.get("external_events") or []), maxlen=_EVENTS)
        self._hold_until = data.get("external_hold_until")
        reason = data.get("hold_reason")
        self._hold_reason = Reason(reason) if reason else None
        self._lockout_until = data.get("lockout_until")
        self._lockout_events = list(data.get("lockout_events") or [])
        self._fail = int(data.get("consecutive_fail") or 0)
        self._unconfirmed = int(data.get("consecutive_unconfirmed") or 0)
        self.not_confirming = bool(data.get("not_confirming", False))
        self._release_attempted = data.get("release_attempted")

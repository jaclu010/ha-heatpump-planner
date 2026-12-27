"""HotWaterExecutor: runs planned hot-water boosts on a select or switch.

select / input_select: select the boost option, revert to the normal option after duration + 30 min if the
entity still shows the boost option. switch / input_boolean: turn on and persist `pending_off_ts`; turn off
at that time (at once after a restart that passed it). Shadow mode only writes a logbook entry and keeps the
would-boost log (`would_boosts`, the times it would have boosted).

The coordinator sets `enabled` from the `hw_boost_enabled` setting, calls `async_tick` every tick with the
effective mode of the hot-water control (v0.4.8: the `hw_control` select and the planner mode), calls
`async_start()` after `restore()` and `async_end_boost()` when the effective mode leaves live.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any

import probatio as vol
from homeassistant.const import EVENT_LOGBOOK_ENTRY, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    CONF_HW_BOOST_OPTION,
    CONF_HW_DURATION_MIN,
    CONF_HW_NORMAL_OPTION,
    CONF_HW_OUTPUT_ENTITY,
    CONF_HW_START_BELOW_C,
    CONF_NAME,
    DOMAIN,
    OPTION_DEFAULTS,
)
from .core import defaults as d
from .core.hwmodel import MIN_DAYS
from .core.types import Health, HwBlock, Mode
from .writer import now_ts

if TYPE_CHECKING:
    from .inputs import InputSnapshot

_LOGGER = logging.getLogger(__name__)
_LOG = 20  # boost log entries kept for diagnostics
_WOULD = 24  # v0.4.8: shadow would-boost times kept (at most a few a day)
_DAY_S = 86400
HW_RETRY_S = 60  # retry of a boost end while the entity is unavailable


class HotWaterExecutor:
    """Executes HwBlocks on `hw_output_entity`."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        options: Mapping[str, Any],
        save: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """`save` persists the store at once (after a boost starts); optional."""
        self.hass = hass
        self.entry_id = entry_id
        self._opt = {**OPTION_DEFAULTS, **options}
        self.entity_id: str | None = self._opt.get(CONF_HW_OUTPUT_ENTITY)
        self._save = save
        self.enabled = False  # runtime switch hw_boost_enabled
        self.last_boost_ts: int | None = None
        self.pending_off_ts: int | None = None  # switch kinds
        self.revert_ts: int | None = None  # select kinds
        self.done_block: int | None = None  # start of the last block handled (no retry within it)
        self.skipped_reason: str | None = None
        self.log: deque[list[Any]] = deque(maxlen=_LOG)
        self.would_boosts: deque[int] = deque(maxlen=_WOULD)  # v0.4.8: block starts shadow would have boosted
        self._snapshot: InputSnapshot | None = None
        self._timer: CALLBACK_TYPE | None = None

    @property
    def _domain(self) -> str:
        return split_entity_id(self.entity_id)[0] if self.entity_id else ""

    @property
    def _is_select(self) -> bool:
        return self._domain in ("select", "input_select")

    # --- lifecycle --------------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Schedule a pending turn-off or revert (restored state); returns the cancel callback."""
        self._schedule(now_ts())
        return self._cancel

    @callback
    def _cancel(self) -> None:
        if self._timer:
            self._timer()
            self._timer = None

    @callback
    def _schedule(self, now: int) -> None:
        self._cancel()
        due = self.pending_off_ts if self.pending_off_ts is not None else self.revert_ts
        if due is not None and due <= now:  # passed while HA was down: at once
            self.hass.async_create_task(self._async_due(now))
        elif due is not None:
            self._timer = async_call_later(self.hass, due - now, self._on_timer)

    async def _on_timer(self, _now: Any) -> None:
        self._timer = None
        await self._async_due(now_ts())

    # --- ticks ------------------------------------------------------------------------------------------------

    async def async_tick(
        self, now: int, blocks: tuple[HwBlock, ...], mode: Mode, snapshot: InputSnapshot
    ) -> str | None:
        """Run due ends and the current block; returns "started", "ended", "would_boost", "skipped:<why>"."""
        self._snapshot = snapshot
        if not self.entity_id:
            return None
        event = await self._async_due(now)
        block = next((b for b in blocks if b.start <= now < b.end), None)
        if block is None or block.start == self.done_block:
            return event
        self.done_block = block.start
        if mode == Mode.SHADOW:
            when = dt_util.as_local(dt_util.utc_from_timestamp(block.start)).strftime("%H:%M")
            self._logbook(f"would boost hot water at {when}")
            self._log(now, "would_boost")
            self.would_boosts.append(block.start)
            _LOGGER.info("Hot-water control in shadow: would boost at %s", when)
            return "would_boost"
        if mode != Mode.LIVE or not self.enabled:
            return event
        return await self._async_boost(now)

    def would_boosts_24h(self, now: int) -> int:
        """v0.4.8: how many boosts shadow would have started in the last 24 h."""
        return sum(1 for ts in self.would_boosts if now - _DAY_S < ts <= now)

    @property
    def boost_running(self) -> bool:
        """A boost we started has not been ended yet."""
        return self.pending_off_ts is not None or self.revert_ts is not None

    async def async_boost_now(self) -> bool:
        """Immediate boost (service); start conditions except price. Live checks are the caller's."""
        return self.entity_id is not None and await self._async_boost(now_ts()) == "started"

    async def async_end_boost(self) -> bool:
        """End an active boost now (leaving live)."""
        if self.pending_off_ts is None and self.revert_ts is None:
            return False
        await self._async_due(max(self.pending_off_ts or 0, self.revert_ts or 0, now_ts()))
        return True

    async def _async_due(self, now: int) -> str | None:
        """End a due boost. The due time is kept (retried) until the end is delivered."""
        event, retry = None, False
        if self.pending_off_ts is not None and now >= self.pending_off_ts:
            if await self._async_end("turn_off", {}, lambda _state: False):  # off is idempotent: always sent
                self.pending_off_ts, event = None, "ended"
            else:
                retry = True
        if self.revert_ts is not None and now >= self.revert_ts:
            boost = self._opt.get(CONF_HW_BOOST_OPTION)
            option = {"option": self._opt.get(CONF_HW_NORMAL_OPTION)}
            if await self._async_end("select_option", option, lambda state: state != boost):  # ended itself
                self.revert_ts, event = None, "ended"
            else:
                retry = True
        if retry:
            self._cancel()
            self._timer = async_call_later(self.hass, HW_RETRY_S, self._on_timer)
        elif event:
            self._schedule(now)
        if event:
            self._log(now, event)
            await self._async_save()
        return event

    async def _async_end(self, service: str, data: dict[str, Any], done: Callable[[str], bool]) -> bool:
        """True once the boost is over; False (retry) while the entity is unavailable or the call fails.

        HA entity services skip unavailable entities silently, so a call is only made on an available one.
        """
        if not self.entity_id:
            return True
        state = self.hass.states.get(self.entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        return done(state.state) or await self._async_call(service, data)

    async def _async_boost(self, now: int) -> str:
        reason = self._skip_reason()
        if reason:
            self.skipped_reason = reason
            self._log(now, f"skipped:{reason}")
            _LOGGER.info("Hot-water boost skipped: %s", reason)
            return f"skipped:{reason}"
        duration_s = 60 * int(self._opt[CONF_HW_DURATION_MIN])
        if self._is_select:
            ok = await self._async_call("select_option", {"option": self._opt.get(CONF_HW_BOOST_OPTION)})
            if ok:
                self.revert_ts = now + duration_s + 60 * d.HW_REVERT_EXTRA_MIN
        else:
            ok = await self._async_call("turn_on", {})
            if ok:
                self.pending_off_ts = now + duration_s
        if not ok:
            self._log(now, "failed")
            return "failed"
        self.last_boost_ts, self.skipped_reason = now, None
        self._log(now, "started")
        self._schedule(now)
        await self._async_save()
        return "started"

    def _skip_reason(self) -> str | None:
        """First failing start condition, or None."""
        state = self.hass.states.get(self.entity_id) if self.entity_id else None
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return "output_unavailable"
        snap = self._snapshot
        if snap is None:
            return None
        if snap.hw_active:
            return "hw_priority"
        temp = snap.hw_temp
        if temp.health == Health.NOT_CONFIGURED:
            return None
        if temp.health != Health.OK or temp.value is None:
            return "hw_temp_stale"
        if temp.value >= float(self._opt[CONF_HW_START_BELOW_C]):
            return "hw_temp_high"
        return None

    # --- helpers ----------------------------------------------------------------------------------------------

    async def _async_call(self, service: str, data: dict[str, Any]) -> bool:
        try:
            async with asyncio.timeout(d.WRITE_TIMEOUT_S):
                await self.hass.services.async_call(
                    self._domain, service, {"entity_id": self.entity_id, **data}, blocking=True
                )
        except (HomeAssistantError, TimeoutError, vol.Invalid) as err:
            _LOGGER.warning("Hot water %s on %s failed: %r", service, self.entity_id, err)
            return False
        return True

    async def _async_save(self) -> None:
        if self._save:
            await self._save()

    def _log(self, now: int, event: str) -> None:
        self.log.append([now, event])

    @callback
    def _logbook(self, message: str) -> None:
        name = self._opt.get(CONF_NAME) or "Heat Pump Planner"
        data = {"name": name, "message": message, "domain": DOMAIN, "entity_id": self.entity_id}
        self.hass.bus.async_fire(EVENT_LOGBOOK_ENTRY, data)

    # --- persistence ------------------------------------------------------------------------------------------

    def as_dict(self) -> dict[str, Any]:
        return {
            "last_boost_ts": self.last_boost_ts,
            "pending_off_ts": self.pending_off_ts,
            "revert_ts": self.revert_ts,
            "done_block": self.done_block,
            "skipped_reason": self.skipped_reason,
            "log": list(self.log),
            "would_boosts": list(self.would_boosts),
        }

    def restore(self, data: Mapping[str, Any]) -> None:
        self.last_boost_ts = data.get("last_boost_ts")
        self.pending_off_ts = data.get("pending_off_ts")
        self.revert_ts = data.get("revert_ts")
        self.done_block = data.get("done_block")
        self.skipped_reason = data.get("skipped_reason")
        self.log = deque((list(e) for e in data.get("log") or []), maxlen=_LOG)
        self.would_boosts = deque((int(t) for t in data.get("would_boosts") or []), maxlen=_WOULD)


# --- v0.3 hot-water plan report ---------------------------------------------------------------------------------

_TEXT = {
    "en": {
        "learning": "Learning the hot-water pattern (needs {days} days with the hot-water input).",
        "boost": "Pre-charge at {at}: {kwh:.2f} kWh for {cost:.2f}, saves {avoided:.2f} later; net {value:+.2f}.",
        "none": "No pre-charge pays off in the next 24 h (best: {at}, net {value:+.2f}).",
        "margin": "No pre-charge beats the minimum gain in the next 24 h (best: {at}, net {value:+.2f}, needs "
        "{required:+.2f}).",
        "nothing": "No pre-charge candidate in the next 24 h.",
        "excluded": "No possible pre-charge time in the next 24 h: {rules}.",
        "off": "Hot-water control is off: no boosts are planned or made (the draw pattern is still learned).",
        "planner_off": "The planner is off: no hot-water boosts are planned or made.",
        "shadow": "Hot-water control in shadow: this is what it would do; nothing is switched.",
        "planner_shadow": "Hot-water control is live, but the planner is in shadow: this is what it would do; nothing "
        "is switched.",
        "switch_off": 'Hot-water control is live, but the "Hot-water boosting" switch is off: nothing is switched.',
        "live": "Hot-water control is live: planned boosts are switched.",
    },
    "sv": {
        "learning": "Lär sig varmvattenmönstret (behöver {days} dagar med varmvattengivaren).",
        "boost": "Förladdning {at}: {kwh:.2f} kWh för {cost:.2f}, sparar {avoided:.2f} senare; netto {value:+.2f}.",
        "none": "Ingen förladdning lönar sig de närmaste 24 h (bästa: {at}, netto {value:+.2f}).",
        "margin": "Ingen förladdning når minsta vinst de närmaste 24 h (bästa: {at}, netto {value:+.2f}, kräver "
        "{required:+.2f}).",
        "nothing": "Ingen möjlig förladdning de närmaste 24 h.",
        "excluded": "Ingen möjlig tid för förladdning de närmaste 24 h: {rules}.",
        "off": "Varmvattenstyrningen är av: inga höjningar planeras eller görs (tappmönstret lärs fortfarande).",
        "planner_off": "Planeraren är av: inga varmvattenhöjningar planeras eller görs.",
        "shadow": "Varmvattenstyrningen är i skugga: så här skulle den göra; inget kopplas om.",
        "planner_shadow": "Varmvattenstyrningen är live, men planeraren är i skugga: så här skulle den göra; inget "
        "kopplas om.",
        "switch_off": 'Varmvattenstyrningen är live, men brytaren "Varmvattenhöjning" är av: inget kopplas om.',
        "live": "Varmvattenstyrningen är live: planerade höjningar kopplas in.",
    },
}
# v0.4.7: what ruled the candidate starts out (core.hwmodel.EXCLUDE_RULES), for the "no possible time" text
_RULE_TEXT = {
    "en": {
        "price_unknown": "prices not known yet",
        "quiet": "quiet hours",
        "tariff_window": "the day tariff window",
        "per_day": "the daily limit",
        "gap": "the minimum gap",
        "tank_hot": "the tank is already hot",
    },
    "sv": {
        "price_unknown": "priserna är inte kända än",
        "quiet": "tysta timmar",
        "tariff_window": "dagtariffens fönster",
        "per_day": "gränsen per dygn",
        "gap": "minsta mellanrum",
        "tank_hot": "tanken är redan varm",
    },
}
# v0.4.7: the hot-water plan sensor's state (an enum; the time of the next boost is an attribute)
# v0.4.8: "off" while the hot-water control (or the planner) is off: no plan is made or reported
HW_PLAN_STATES = ("boost", "not_worth_it", "no_slot", "learning", "off")


def _mode_line(text: Mapping[str, str], hw_mode: Mode, effective: Mode, switch_on: bool) -> str:
    """v0.4.8: the explanation's first sentence, from the hot-water control and the planner mode."""
    if hw_mode == Mode.OFF:
        return text["off"]
    if effective == Mode.OFF:
        return text["planner_off"]
    if hw_mode == Mode.SHADOW:
        return text["shadow"]
    if effective == Mode.SHADOW:
        return text["planner_shadow"]
    return text["live"] if switch_on else text["switch_off"]


def hw_plan_report(language: str | None, pattern: Any, plan: Any, hw_mode: Mode, effective: Mode,
                   p_big: tuple[float | None, float | None], switch_on: bool = True) -> dict[str, Any]:  # fmt: skip
    """JSON-safe report of the hot-water pattern and pre-charge plan; text in Swedish or English.

    v0.4.8: `hw_mode` is the hot-water control select, `effective` the mode boosts run in (the select and the
    planner mode). Off reports no plan, only what was learned; shadow and live report the plan.
    """
    lang = "sv" if (language or "").lower().startswith("sv") else "en"
    text, rule_text = _TEXT[lang], _RULE_TEXT[lang]
    head = {"mode": str(hw_mode), "effective_mode": str(effective), "enabled": hw_mode == Mode.LIVE}
    mode_line = _mode_line(text, hw_mode, effective, switch_on)

    def at(ts: int) -> str:
        return dt_util.as_local(dt_util.utc_from_timestamp(ts)).strftime("%d/%m %H:%M")

    def iso(ts: int | None) -> str | None:
        return dt_util.utc_from_timestamp(ts).isoformat() if ts else None

    def cand(c: Any) -> dict[str, Any]:
        out = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in c.as_dict().items()}
        for k in ("start", "end", "covers_until"):
            out[k] = iso(out[k])
        return out

    if effective == Mode.OFF:
        out = {"status": "off", "plan_state": "off", **head, "next_boost": None, "would_boost": []}
        lines = [mode_line]
        if pattern is None:
            lines.append(text["learning"].format(days=MIN_DAYS))
        else:
            out["pattern"] = _pattern(pattern, p_big)
        return {**out, "explanation": " ".join(lines)}
    if pattern is None:
        return {
            "status": "learning",
            "plan_state": "learning",
            **head,
            "next_boost": None,
            "explanation": " ".join((mode_line, text["learning"].format(days=MIN_DAYS))),
        }
    lines = [mode_line]
    chosen = list(plan.chosen) if plan is not None else []
    for c in chosen:
        lines.append(text["boost"].format(at=at(c.start), kwh=c.boost_kwh, cost=c.boost_cost,
                                          avoided=c.avoided_cost + c.heater_cost + c.tariff_value, value=c.value))  # fmt: skip
    rejected = plan.best_rejected if plan is not None else None
    margin = getattr(plan, "margin_per_kwh", math.nan) if plan is not None else math.nan
    excluded = dict(getattr(plan, "excluded", ()) or ()) if plan is not None else {}
    required = margin * rejected.boost_kwh if rejected is not None and math.isfinite(margin) else None
    if chosen:
        state = "boost"
    elif rejected is not None:
        state = "not_worth_it"
        if rejected.value > 0 and required is not None:
            lines.append(
                text["margin"].format(at=at(rejected.start), value=rejected.value, required=required)
            )
        else:
            lines.append(text["none"].format(at=at(rejected.start), value=rejected.value))
    else:
        state = "no_slot"
        rules = [rule_text[k] for k, v in sorted(excluded.items(), key=lambda kv: -kv[1]) if v]
        lines.append(text["excluded"].format(rules=", ".join(rules)) if rules else text["nothing"])
    return {
        "status": "ready",
        "plan_state": state,
        **head,
        "next_boost": iso(chosen[0].start) if chosen else None,
        "gain": round(chosen[0].value, 2) if chosen else None,
        "required_gain": round(required, 2) if required is not None else None,
        "excluded": excluded,
        "would_boost": [cand(c) for c in chosen],
        "best_rejected": cand(rejected) if rejected else None,
        "value_24h": round(sum(c.value for c in chosen), 2),
        "pattern": _pattern(pattern, p_big),
        "explanation": " ".join(lines),
    }


def _pattern(pattern: Any, p_big: tuple[float | None, float | None]) -> dict[str, Any]:
    """The learned draw pattern, for the hot-water plan sensor (also while the control is off)."""

    def iso(ts: int | None) -> str | None:
        return dt_util.utc_from_timestamp(ts).isoformat() if ts else None

    big_hour = max(range(24), key=lambda h: pattern.big_hour[h])
    return {
        "days": pattern.days,
        "cycles_per_day": round(pattern.cycles_per_day, 2),
        "cycle_min": round(pattern.cycle_min, 1),
        "p_hw_kw": round(pattern.p_hw_kw, 2),
        "cop": round(pattern.cop, 2),
        "big_draw_days": list(pattern.big_dates[-10:]),
        "big_draw_share": round(pattern.big_rate, 2),
        "big_draw_hour": big_hour,
        "big_draw_heat_kwh": round(pattern.big_heat_kwh, 2),
        "p_big_today": round(p_big[0], 2) if p_big[0] is not None else None,
        "p_big_tomorrow": round(p_big[1], 2) if p_big[1] is not None else None,
        "standing_loss_k_h": round(pattern.loss_k_h, 3),
        "last_big_draw": iso(pattern.last_big),
    }

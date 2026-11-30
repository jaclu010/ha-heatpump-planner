"""Learner: nightly and post-start fits, trust bookkeeping with hysteresis, and live monitors.

Issues are not raised here: `issues` holds the active keys with their placeholders for the caller.
"""

from __future__ import annotations

import asyncio
import logging
import statistics
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_DESIGN_HEAT_KW,
    CONF_FIT_HOUR,
    CONF_OFFSET_GAIN_HINT,
    CONF_PRIOR_TAU_H,
    CONF_PUMP_TYPE,
    CONF_TRAINING_SINCE,
    OPTION_DEFAULTS,
    lower_configured,
)
from .core import serialize, zones
from .core.bins import TrainingBuffer
from .core.defaults import (
    BRAKE_H,
    BRAKE_KH,
    DESIGN_HEAT_KW,
    DIVERGENCE_BIG_K,
    DIVERGENCE_BIG_N,
    DIVERGENCE_MEAN_K,
    FIT_BUDGET_S,
    FIT_HISTORY,
    FIT_STALE_H,
    MODEL_REJECTED_NIGHTS,
    POST_START_FIT_S,
    PRIOR_TAU_H,
    REJECT_DEMOTE_NIGHTS,
    SHIFT_ALARM_K,
    SHIFT_MIN_HISTORY_H,
    SHIFT_PERSIST_H,
    SUN_BIAS_K,
)
from .core.identify import Priors, calibrate, default_priors, regular, run_fit
from .core.trust import apply_hysteresis
from .core.types import HOUR_S, SLOT_S, ModelFit, TrustLevel, WeatherSeries
from .lower_ha import open_share

_LOGGER = logging.getLogger(__name__)
_DAY_S = 86400
_SHIFT_RECENT_S = 6 * HOUR_S


def _epoch(value: Any) -> int | None:
    """Option datetime (ISO string or epoch) -> epoch seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, int | float):
        return int(value)
    parsed = dt_util.parse_datetime(str(value))
    return None if parsed is None else int(dt_util.as_utc(parsed).timestamp())


class Learner:
    """Owns the model, the trust level and the monitors; the numeric fit runs in the executor."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        options: Mapping[str, Any],
        buf: TrainingBuffer,
        weather: Callable[[], WeatherSeries | None] = lambda: None,
        on_update: Callable[[], None] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.options = options
        self.buf = buf
        self._weather = weather
        self._on_update = on_update
        self.priors: Priors = default_priors(
            options.get(CONF_PUMP_TYPE, "other"),
            float(options.get(CONF_DESIGN_HEAT_KW, DESIGN_HEAT_KW)),
            float(options.get(CONF_PRIOR_TAU_H, PRIOR_TAU_H)),
            bool(options.get(CONF_ADJACENT_ENTITY)) or lower_configured(options),
            float(options.get(CONF_OFFSET_GAIN_HINT, OPTION_DEFAULTS[CONF_OFFSET_GAIN_HINT])),
        )
        # v0.4: the lower zone's prior (None without a lower zone: the v0.3 fit)
        self.lower_prior = zones.prior(open_share(options)) if lower_configured(options) else None
        p = self.priors
        self._model = ModelFit(
            p.house, p.curve, p.elec, p.dm, (0.05,) * 24, None, 0.0, TrustLevel.NONE, "prior", 0
        )
        self.level = TrustLevel.NONE
        self.consecutive_ok = 0
        self._since_option: int | None = _epoch(options.get(CONF_TRAINING_SINCE))
        self.training_since: int | None = self._since_option
        self.regime_breaks: list[tuple[int, str, str]] = []  # (ts, note, "user" | "auto")
        self.reports: deque[dict] = deque(maxlen=FIT_HISTORY)
        self.issues: dict[str, dict[str, str]] = {}
        self._rejected_nights = 0
        self._rejected_streak = 0
        self._bias: deque[tuple[int, float]] = deque()
        self._shift_since: int | None = None
        self._shift_demoted = False
        self._innov: deque[tuple[int, float]] = deque()
        self._below: deque[tuple[int, float]] = deque()
        self._last_tick: int | None = None
        self._brake_until: int | None = None
        self._lock = asyncio.Lock()

    # --- state --------------------------------------------------------------------------------------------

    @property
    def model(self) -> ModelFit:
        """The model with the effective trust (one level lower while the comfort brake is on)."""
        level = self.level
        if self._brake_until is not None and self._now() < self._brake_until:
            level = TrustLevel(max(TrustLevel.NONE, level - 1))
        return replace(self._model, trust=level)

    def as_dict(self) -> dict:
        return {
            "model": serialize.dump(self._model),
            "trust": {"level": int(self.level), "consecutive_ok": self.consecutive_ok},
            "training_since": self.training_since,
            "training_since_option": self._since_option,
            "regime_breaks": [list(b) for b in self.regime_breaks],
            "fit_history": serialize.dump(list(self.reports)),
            "rejected": [self._rejected_nights, self._rejected_streak],
            "brake_until": self._brake_until,
        }

    def restore(self, d: Mapping[str, Any]) -> None:
        if d.get("model"):
            self._model = serialize.load(ModelFit, d["model"])
        trust = d.get("trust") or {}
        self.level = TrustLevel(int(trust.get("level", 0)))
        self.consecutive_ok = int(trust.get("consecutive_ok", 0))
        if (
            d.get("training_since_option") == self._since_option
        ):  # a changed option wins over the stored value
            self.training_since = d.get("training_since", self.training_since)
        self.regime_breaks = [(int(b[0]), str(b[1]), str(b[2])) for b in d.get("regime_breaks", [])]
        self.reports.extend(d.get("fit_history", []))
        self._rejected_nights, self._rejected_streak = d.get("rejected", [0, 0])
        self._brake_until = d.get("brake_until")

    @staticmethod
    def _now() -> int:
        return int(dt_util.utcnow().timestamp())

    def _changed(self) -> None:
        if self._on_update is not None:
            self._on_update()

    # --- scheduling ---------------------------------------------------------------------------------------

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Nightly fit at `fit_hour`, and a post-start fit when the model is a prior or older than 24 h."""
        fit_at = dt_util.parse_time(str(self.options.get(CONF_FIT_HOUR, OPTION_DEFAULTS[CONF_FIT_HOUR])))
        if fit_at is None:
            fit_at = dt_util.parse_time(OPTION_DEFAULTS[CONF_FIT_HOUR])
        unsubs = [
            async_track_time_change(
                self.hass, self._on_nightly, hour=fit_at.hour, minute=fit_at.minute, second=fit_at.second
            )
        ]

        @callback
        def started(_hass: HomeAssistant) -> None:
            if self._model.source == "prior":
                self.request_fit("post_start")
            elif self._now() - self._model.fitted_at > FIT_STALE_H * HOUR_S:
                unsubs.append(async_call_later(self.hass, POST_START_FIT_S, self._on_post_start))

        unsubs.append(async_at_started(self.hass, started))

        @callback
        def stop() -> None:
            for unsub in unsubs:
                unsub()

        return stop

    @callback
    def _on_nightly(self, _now: datetime) -> None:
        self.request_fit("nightly")

    @callback
    def _on_post_start(self, _now: datetime) -> None:
        self.request_fit("post_start")

    @callback
    def request_fit(self, reason: str) -> None:
        """Start a background fit unless one is already running."""
        if not self._lock.locked():
            self.entry.async_create_background_task(
                self.hass, self.async_fit(reason=reason), f"heatpump_planner fit ({reason})"
            )

    async def async_fit(self, *, reason: str) -> ModelFit:
        """Fit on a snapshot of the buffer in the executor and apply the trust rules."""
        async with self._lock:
            now = self._now()
            snapshot = self.buf.copy()
            breaks = [b[0] for b in self.regime_breaks]
            started = time.monotonic()
            fit, report = await self.hass.async_add_executor_job(
                run_fit,
                snapshot,
                self._model,
                self.priors,
                breaks,
                self.training_since,
                self.hass.config.time_zone,
                now,
                self._weather(),
                self.lower_prior,
                None,  # setpoint history where recorded, else the room's daily median (core.identify_lower)
            )
            report["reason"] = reason
            report["duration_s"] = round(time.monotonic() - started, 2)
            if report["duration_s"] > FIT_BUDGET_S:
                _LOGGER.warning("Model fit took %.1f s (budget %.0f s)", report["duration_s"], FIT_BUDGET_S)
            self._apply(fit, report, reason)
            return self.model

    def _apply(self, fit: ModelFit, report: dict, reason: str) -> None:
        nightly = reason == "nightly"
        rejected = not report["house_accepted"]
        demote = False
        if nightly:
            self._rejected_streak = self._rejected_streak + 1 if rejected else 0
            self._rejected_nights = self._rejected_nights + 1 if rejected else 0
            if self._rejected_nights >= REJECT_DEMOTE_NIGHTS:
                demote, self._rejected_nights = True, 0
            self.level, self.consecutive_ok = apply_hysteresis(
                self.level, fit.trust, self.consecutive_ok, demote
            )
        else:
            self.level = TrustLevel(min(self.level, fit.trust))
        self._model = fit
        self.reports.append(report)
        if self._rejected_streak >= MODEL_REJECTED_NIGHTS:
            self.issues["model_rejected"] = {"reasons": ", ".join(report["rejected"])}
        else:
            self.issues.pop("model_rejected", None)
        sun = report.get("sun_bias")
        if sun is not None and sun > SUN_BIAS_K:
            self.issues["outdoor_sun_bias"] = {"bias": f"{sun:.1f}"}
        elif sun is not None:
            self.issues.pop("outdoor_sun_bias", None)
        _LOGGER.debug(
            "Fit (%s): source %s, trust %s, rejected %s", reason, fit.source, self.level, report["rejected"]
        )
        self._changed()

    async def async_reset(self, since: int | None) -> ModelFit:
        """reset_model: trust NONE, the calibrated prior, training from `since` (default now)."""
        async with self._lock:  # a running fit finishes first, so it cannot overwrite the reset
            now = self._now()
            self.training_since = since if since is not None else now
            snapshot = self.buf.copy()
            cal = await self.hass.async_add_executor_job(
                lambda: calibrate(regular(snapshot.arrays()), snapshot.events(), self.priors, now)
            )
            self._model = replace(
                self._model,
                house=cal.house,
                curve=cal.curve,
                elec=cal.elec,
                dm=cal.dm,
                metrics=None,
                confidence=0.0,
                trust=TrustLevel.NONE,
                source="calibrated",
                fitted_at=now,
            )
            self.level, self.consecutive_ok = TrustLevel.NONE, 0
            self._changed()
            return self.model

    def _demote(self, why: str) -> None:
        self.level, self.consecutive_ok = apply_hysteresis(self.level, self.level, 0, True)
        _LOGGER.info("Trust demoted to %s: %s", self.level.name, why)
        self._changed()

    # --- monitors -----------------------------------------------------------------------------------------

    def monitor_tick(
        self,
        now: int,
        ts_meas: float | None,
        ts_pred: float | None,
        innovation: float | None,
        *,
        t_in: float | None = None,
        lower: float | None = None,
        predicted_below: bool = False,
    ) -> list[str]:
        """Supply residual shift, estimator divergence and the comfort brake; returns flags.

        `ts_pred` is the absolute curve at the current offset and filtered outdoor; `innovation` an indoor
        report innovation since the last tick; `predicted_below` whether the plan in force expected the
        zone below `lower` in this slot.
        """
        flags = self._supply_monitor(now, ts_meas, ts_pred)
        if innovation is not None:
            flags += self._divergence(now, innovation)
        flags += self._comfort_brake(now, t_in, lower, predicted_below)
        self._last_tick = now
        return flags

    def _supply_monitor(self, now: int, ts_meas: float | None, ts_pred: float | None) -> list[str]:
        if ts_meas is not None and ts_pred is not None:
            self._bias.append((now, ts_meas - ts_pred))
        while self._bias and self._bias[0][0] < now - 7 * _DAY_S:
            self._bias.popleft()
        recent = [(t, b) for t, b in self._bias if t >= now - _SHIFT_RECENT_S]
        if not self._bias or now - self._bias[0][0] < SHIFT_MIN_HISTORY_H * HOUR_S or len(recent) < 4:
            return []
        med7 = statistics.median(b for _, b in self._bias)
        shift = abs(statistics.median(b for _, b in recent) - med7)
        if shift <= SHIFT_ALARM_K:
            self._shift_since, self._shift_demoted = None, False
            self.issues.pop("unexplained_supply_shift", None)
            return []
        flags = ["unexplained_supply_shift"]
        if self._shift_since is None:
            self._shift_since = now
            change = next((t for t, b in recent if abs(b - med7) > shift / 2), recent[0][0])
            self.regime_breaks.append((change - change % SLOT_S, "supply shift", "auto"))
            self.issues["unexplained_supply_shift"] = {"shift": f"{shift:.1f}"}
            self.request_fit("supply_shift")
            self._changed()
        elif not self._shift_demoted and now - self._shift_since >= SHIFT_PERSIST_H * HOUR_S:
            self._shift_demoted = True
            self._demote("supply shift persisted 24 h")
            flags.append("trust_demoted")
        return flags

    def _divergence(self, now: int, nu: float) -> list[str]:
        self._innov.append((now, nu))
        while self._innov and self._innov[0][0] < now - _DAY_S:
            self._innov.popleft()
        values = [v for _, v in self._innov]
        big = sum(abs(v) > DIVERGENCE_BIG_K for v in values)
        if len(values) < 2 or (
            abs(sum(values) / len(values)) <= DIVERGENCE_MEAN_K and big <= DIVERGENCE_BIG_N
        ):
            return []
        self._innov.clear()
        self._demote("indoor estimator diverged")
        self.request_fit("divergence")
        return ["divergence", "trust_demoted"]

    def _comfort_brake(self, now: int, t_in: float | None, lower: float | None, predicted: bool) -> list[str]:
        dt_h = min(now - self._last_tick, SLOT_S) / HOUR_S if self._last_tick is not None else 0.0
        if t_in is not None and lower is not None and not predicted and t_in < lower:
            self._below.append((now, (lower - t_in) * dt_h))
        while self._below and self._below[0][0] < now - _DAY_S:
            self._below.popleft()
        if sum(kh for _, kh in self._below) <= BRAKE_KH:
            return []
        self._below.clear()
        self._brake_until = now + int(BRAKE_H * HOUR_S)
        _LOGGER.warning(
            "model_mismatch: the zone was below the band for > %.0f K·h the plan did not predict", BRAKE_KH
        )
        self._changed()
        return ["model_mismatch"]

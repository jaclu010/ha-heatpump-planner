"""Learner: trust bookkeeping over fits, monitors, scheduling, persistence and reset."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.heatpump_planner import learner as learner_mod
from custom_components.heatpump_planner.const import (
    CONF_FIT_HOUR,
    CONF_OUTPUT_ENTITY,
    CONF_PUMP_TYPE,
    CONF_TRAINING_SINCE,
    DOMAIN,
)
from custom_components.heatpump_planner.core.bins import TrainingBuffer
from custom_components.heatpump_planner.core.types import ModelFit, TrustLevel
from custom_components.heatpump_planner.learner import Learner

OPTS = {
    CONF_PUMP_TYPE: "exhaust_air",
    CONF_FIT_HOUR: "03:17:00",
    CONF_TRAINING_SINCE: "2026-11-08T12:00:00+00:00",
}
NOW = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    e = MockConfigEntry(domain=DOMAIN, data={CONF_OUTPUT_ENTITY: "number.offset"}, options=OPTS)
    e.add_to_hass(hass)
    return e


@pytest.fixture
def learner(hass: HomeAssistant, entry: MockConfigEntry, freezer: Any) -> Learner:
    freezer.move_to(NOW)
    lrn = Learner(hass, entry, OPTS, TrainingBuffer())
    lrn.fits = []  # type: ignore[attr-defined]
    lrn.request_fit = lrn.fits.append  # type: ignore[method-assign]
    return lrn


def result(lrn: Learner, trust: TrustLevel, accepted: bool = True, sun: float | None = None) -> tuple:
    fit = replace(lrn.model, trust=trust, source="fit", confidence=0.5)
    report = {
        "house_accepted": accepted,
        "rejected": [] if accepted else ["house_validation"],
        "sun_bias": sun,
    }
    return fit, report


def test_training_since_option_parsed(learner: Learner) -> None:
    assert learner.training_since == int(datetime(2026, 11, 8, 12, 0, tzinfo=UTC).timestamp())
    assert learner.model.source == "prior" and learner.model.dm.heater_start == -700.0


async def test_trust_over_fits(learner: Learner, monkeypatch: pytest.MonkeyPatch) -> None:
    queue: list[tuple] = []
    monkeypatch.setattr(learner_mod, "run_fit", lambda *a: queue.pop(0))

    async def fit(trust: TrustLevel, reason: str = "nightly", **kw: Any) -> TrustLevel:
        queue.append(result(learner, trust, **kw))
        return (await learner.async_fit(reason=reason)).trust

    assert await fit(TrustLevel.HIGH) == TrustLevel.NONE
    assert await fit(TrustLevel.HIGH) == TrustLevel.LOW
    assert await fit(TrustLevel.HIGH, reason="post_start") == TrustLevel.LOW  # no promotion off-night
    assert await fit(TrustLevel.HIGH) == TrustLevel.MEDIUM
    assert await fit(TrustLevel.MEDIUM, accepted=False) == TrustLevel.MEDIUM
    assert await fit(TrustLevel.MEDIUM, accepted=False) == TrustLevel.LOW  # 2 rejected nights: demote
    assert "model_rejected" not in learner.issues
    assert await fit(TrustLevel.LOW, accepted=False) == TrustLevel.LOW
    assert learner.issues["model_rejected"] == {"reasons": "house_validation"}
    assert await fit(TrustLevel.LOW, sun=4.2) == TrustLevel.LOW
    assert "model_rejected" not in learner.issues and learner.issues["outdoor_sun_bias"]["bias"] == "4.2"
    assert await fit(TrustLevel.NONE, reason="refit") == TrustLevel.NONE  # demotion is immediate
    assert len(learner.reports) == 9 and learner.reports[-1]["reason"] == "refit"


def test_supply_shift_monitor(learner: Learner) -> None:
    learner.level = TrustLevel.HIGH
    t0 = int(NOW.timestamp())
    t = t0
    for _ in range(3 * 96):
        assert learner.monitor_tick(t, 30.0, 30.0, None) == []
        t += 900
    flags: list[str] = []
    shift_at = None
    for k in range(30 * 4):
        out = learner.monitor_tick(t, 31.5, 30.0, None)
        if out and shift_at is None:
            shift_at = k
        flags += out
        t += 900
    assert shift_at is not None and shift_at < 24  # within the 6-h median window
    assert learner.fits == ["supply_shift"]
    assert [b[2] for b in learner.regime_breaks] == ["auto"]
    assert abs(learner.regime_breaks[0][0] - (t0 + 3 * 86400)) <= 3600
    assert "unexplained_supply_shift" in learner.issues
    assert flags.count("trust_demoted") == 1 and learner.level == TrustLevel.MEDIUM
    for _ in range(8 * 96):  # the new level becomes the 7-day median: the alarm clears
        learner.monitor_tick(t, 31.5, 30.0, None)
        t += 900
    assert "unexplained_supply_shift" not in learner.issues


def test_divergence_monitor(learner: Learner) -> None:
    learner.level = TrustLevel.MEDIUM
    t = int(NOW.timestamp())
    assert learner.monitor_tick(t, None, None, 0.5) == []
    assert learner.monitor_tick(t + 3600, None, None, 0.6) == ["divergence", "trust_demoted"]
    assert learner.level == TrustLevel.LOW and learner.fits == ["divergence"]
    for k, nu in enumerate((1.2, -1.2, 1.1, -1.1)):  # 4 large innovations, mean ≈ 0
        flags = learner.monitor_tick(t + 7200 * (k + 2), None, None, nu)
    assert flags == ["divergence", "trust_demoted"] and learner.level == TrustLevel.NONE


async def test_comfort_brake(learner: Learner, freezer: Any) -> None:
    learner.level = TrustLevel.HIGH
    t = int(NOW.timestamp())
    flags: list[str] = []
    for k in range(20):
        flags += learner.monitor_tick(t + 900 * k, None, None, None, t_in=18.4, lower=19.0)
    assert flags == ["model_mismatch"]
    assert learner.model.trust == TrustLevel.MEDIUM and learner.level == TrustLevel.HIGH
    freezer.move_to(NOW + timedelta(hours=30))
    assert learner.model.trust == TrustLevel.HIGH
    t2 = t + 30 * 3600
    for k in range(20):  # predicted by the plan: no brake
        assert (
            learner.monitor_tick(t2 + 900 * k, None, None, None, t_in=18.4, lower=19.0, predicted_below=True)
            == []
        )


async def test_scheduling(hass: HomeAssistant, learner: Learner, freezer: Any) -> None:
    await hass.config.async_set_time_zone("Europe/Stockholm")
    unsub = learner.async_start()
    await hass.async_block_till_done()
    assert learner.fits == ["post_start"]  # a prior model is fitted at once
    local = dt_util.as_local(dt_util.utcnow())
    nxt = (local + timedelta(days=1)).replace(hour=3, minute=17, second=0, microsecond=0)
    freezer.move_to(nxt)
    async_fire_time_changed(hass, nxt)
    await hass.async_block_till_done()
    assert learner.fits == ["post_start", "nightly"]
    unsub()


async def test_stale_model_refits_after_ten_minutes(
    hass: HomeAssistant, learner: Learner, freezer: Any
) -> None:
    learner._model = replace(learner.model, source="fit", fitted_at=int(NOW.timestamp()) - 2 * 86400)
    unsub = learner.async_start()
    await hass.async_block_till_done()
    assert learner.fits == []
    freezer.tick(timedelta(seconds=601))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert learner.fits == ["post_start"]
    unsub()


async def test_persistence_round_trip(hass: HomeAssistant, entry: MockConfigEntry, learner: Learner) -> None:
    learner.level, learner.consecutive_ok = TrustLevel.MEDIUM, 1
    learner.regime_breaks.append((1_794_000_000, "nibepi off", "user"))
    learner.reports.append({"reason": "nightly", "rows": 3})
    data = learner.as_dict()
    again = Learner(hass, entry, OPTS, TrainingBuffer())
    again.restore(data)
    assert again.model == learner.model
    assert (again.level, again.consecutive_ok) == (TrustLevel.MEDIUM, 1)
    assert again.regime_breaks == learner.regime_breaks and list(again.reports) == list(learner.reports)
    assert again.training_since == learner.training_since


async def test_reset(learner: Learner) -> None:
    learner.level = TrustLevel.HIGH
    model: ModelFit = await learner.async_reset(None)
    assert model.source == "calibrated" and model.trust == TrustLevel.NONE
    assert learner.training_since == int(NOW.timestamp())
    since = int(NOW.timestamp()) - 3600
    await learner.async_reset(since)
    assert learner.training_since == since


async def test_changed_training_since_option_wins_over_store(
    hass: HomeAssistant, entry: MockConfigEntry, learner: Learner
) -> None:
    """Options > Learning > training_since takes effect after the first save (the reload restores the store)."""
    no_option = {k: v for k, v in OPTS.items() if k != CONF_TRAINING_SINCE}
    first = Learner(hass, entry, no_option, TrainingBuffer())
    stored = first.as_dict()
    assert stored["training_since"] is None
    changed = Learner(
        hass, entry, {**no_option, CONF_TRAINING_SINCE: "2026-11-13T12:00:00+00:00"}, TrainingBuffer()
    )
    changed.restore(stored)
    assert changed.training_since == int(datetime(2026, 11, 13, 12, 0, tzinfo=UTC).timestamp())
    # Unchanged option: the stored value (e.g. set by reset_model) is kept.
    since = int(NOW.timestamp()) - 600
    await changed.async_reset(since)
    again = Learner(
        hass, entry, {**no_option, CONF_TRAINING_SINCE: "2026-11-13T12:00:00+00:00"}, TrainingBuffer()
    )
    again.restore(changed.as_dict())
    assert again.training_since == since


async def test_reset_waits_for_running_fit(learner: Learner, monkeypatch: pytest.MonkeyPatch) -> None:
    """reset_model during a fit: the fit lands first and the reset is not undone."""
    gate = asyncio.Event()
    fit = result(learner, TrustLevel.LOW)

    async def slow_executor(func: Any, *args: Any) -> Any:
        if func is learner_mod.run_fit:
            await gate.wait()
            return fit
        return func(*args)

    monkeypatch.setattr(learner.hass, "async_add_executor_job", slow_executor)
    running = asyncio.ensure_future(learner.async_fit(reason="nightly"))
    await asyncio.sleep(0)
    reset = asyncio.ensure_future(learner.async_reset(None))
    await asyncio.sleep(0)
    gate.set()
    await running
    assert (await reset).source == "calibrated"
    assert learner.model.source == "calibrated"


def test_buffer_copy_is_independent() -> None:
    buf = TrainingBuffer()
    buf.extend([{"t": 1_794_000_000, "t_out": 1.0}])
    buf.add_indoor("sensor.a", 1_794_000_000, 20.0)
    snap = buf.copy()
    buf.extend([{"t": 1_794_000_900, "t_out": 2.0}])
    buf.add_indoor("sensor.a", 1_794_000_900, 20.5)
    assert len(snap) == 1 and len(snap.events().t) == 1
    assert snap.to_dict()["x"] != buf.to_dict()["x"]

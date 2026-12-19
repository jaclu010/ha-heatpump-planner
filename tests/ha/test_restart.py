"""Restart from a preloaded PlannerStore: state restored; no write before the first plan or within
min_interval."""

from __future__ import annotations

import math
from typing import Any

import aiohttp
import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_mock_service
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import DOMAIN, OPTION_DEFAULTS
from custom_components.heatpump_planner.core import serialize
from custom_components.heatpump_planner.core.types import (
    ControlTier,
    EstimatorState,
    Mode,
    Reason,
    SensorEstimate,
    WeatherSeries,
)
from custom_components.heatpump_planner.storage import seed_settings

from .runtime_helpers import (  # noqa: F401
    INDOOR,
    OPTIONS,
    OUTDOOR,
    START,
    advance,
    mock_open_meteo,
    prepare,
    runtime_env,
    setup_entry,
    ts,
)

pytestmark = pytest.mark.usefixtures("runtime_env")

T0 = ts(START)
KEY = f"{DOMAIN}.planner1"


def stored(**overrides: Any) -> dict[str, Any]:
    est = EstimatorState(
        sensors=(SensorEstimate(INDOOR, 20.3, 0.02, 20.3, T0 - 1800, 0.1, 0.3),),
        d=0.05,
        p_d=1e-3,
        ts=T0 - 1800,
    )
    data = {
        "mode": "live",
        "settings": seed_settings({**OPTION_DEFAULTS, **OPTIONS}),
        "writer": {
            "last_write_ts": T0 - 600,
            "last_write_value": -1.0,
            "writes": [[T0 - 600, -1, "hold_target"]],
            "lockout_until": None,
        },
        "override": None,
        "estimator": serialize.dump(est),
    }
    data.update(overrides)
    return {"version": 1, "minor_version": 1, "key": KEY, "data": data}


async def test_state_restored(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, indoor=20.0, output=-3)
    day = T0 // 86400
    hass_storage[KEY] = stored(
        override=[2, T0 + 7200],
        writer={"last_write_ts": T0 - 600, "last_write_value": -1.0, "lockout_until": T0 + 3600,
                "external_hold_until": T0 + 1800},
        forecast_verify={"days": {str(day): {"6": [12.0, -6.0, 8.0]}}},  # v0.4.4
    )  # fmt: skip
    entry = await setup_entry(hass)
    rt = entry.runtime_data
    assert rt.coordinator.fc_verify.stats()["6h"] == {"mae": 1.5, "bias": -0.75, "n": 8}
    assert rt.coordinator.mode == Mode.LIVE and rt.writer.mode == Mode.LIVE
    assert rt.writer.last_write == (T0 - 600, -1.0)
    assert rt.writer.external.lockout_until == T0 + 3600
    assert rt.coordinator.override == (2, T0 + 7200)
    sensor = rt.estimator.state.sensors[0]
    assert sensor.y_last == 20.3 and sensor.ts_last == T0 - 1800  # < 6 h old: propagated, not re-initialised
    await advance(hass, freezer, 61)
    assert rt.coordinator.data.tier == ControlTier.OVERRIDE
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_no_write_before_plan_or_within_min_interval(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-3)
    hass_storage[KEY] = stored()
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    await advance(hass, freezer, 59)
    assert not calls and not coordinator.records  # no tick, no plan yet
    reasons = []
    for _ in range(2):  # until T0 + 1100 s: startup grace, then min_interval (last write at T0 − 600)
        await advance(hass, freezer, 520)
        reasons.append(coordinator.data.decision.reason)
    assert not calls
    assert Reason.STARTUP_GRACE in reasons or Reason.MIN_INTERVAL in reasons
    await advance(hass, freezer, 900)  # T0 + 2000 s: past both
    # Whether the background bootstrap fit lands before a tick is a race (since v0.1): with it the plan may
    # already ask for the current -3. Either way nothing was written early, and a write is one step up.
    values = [c.data["value"] for c in calls]
    last = coordinator.records[-1]
    if values:
        assert values == [-2]  # +1 per write from -3
        assert any(r.requested == -2 and r.guard_reason == Reason.HOLD_TARGET for r in coordinator.records)
    else:
        assert last.requested == -3 and last.guard_reason == Reason.DEADBAND
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_restored_lockout_blocks_writes(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=-3)
    hass_storage[KEY] = stored(
        writer={"last_write_ts": T0 - 7200, "last_write_value": -3.0, "lockout_until": T0 + 4 * 3600}
    )
    calls = async_mock_service(hass, "number", "set_value")
    entry = await setup_entry(hass)
    for _ in range(4):
        await advance(hass, freezer, 900)
    assert not calls
    assert entry.runtime_data.coordinator.data.decision.reason == Reason.CONFLICT_LOCKOUT
    assert entry.runtime_data.coordinator.data.status == "lockout"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_savings_survive_null_and_unknown_indoor(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """A stored null accumulator and RULE ticks with unknown indoor never crash the tick (NaN → null)."""
    await prepare(hass, freezer, aioclient_mock, output=0)
    hass.states.async_set(INDOOR, "unavailable")
    keys = ("plan_vs_baseline", "actual_vs_baseline", "kh_below_actual", "kh_below_baseline")
    acc = dict.fromkeys(keys)
    hass_storage[KEY] = stored(
        mode="shadow", estimator=None,
        savings={"acc": {"day": dict(acc), "month": dict(acc)}, "day": "2026-11-16", "month": "2026-11"},
    )  # fmt: skip
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator
    for _ in range(3):
        await advance(hass, freezer, 900)
    assert coordinator.data.tier == ControlTier.RULE
    assert "bookkeeping_error" not in coordinator.data.warnings
    for scope in ("day", "month"):
        values = coordinator.savings["acc"][scope].values()
        assert all(v is None or (isinstance(v, float) and not math.isnan(v)) for v in values)
    assert coordinator.savings["acc"]["day"]["kh_below_actual"] == 0.0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_bookkeeping_failure_does_not_stall_the_tick(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    await prepare(hass, freezer, aioclient_mock, output=0)
    hass_storage[KEY] = stored(mode="shadow")
    entry = await setup_entry(hass)
    coordinator = entry.runtime_data.coordinator

    def boom(*_args: Any) -> None:
        raise TypeError("bookkeeping bug")

    coordinator._savings = boom
    await advance(hass, freezer, 61)
    done = coordinator._last_done
    await advance(hass, freezer, 900)
    assert coordinator._last_done is not None and coordinator._last_done > (done or 0)
    assert "bookkeeping_error" in coordinator.data.warnings and not coordinator.stalled
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_hold_with_only_a_days_old_cached_forecast(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """Indoor and outdoor sensors dead, internet down for days: HOLD (never lowers), not RULE."""
    await prepare(hass, freezer, aioclient_mock, output=2)
    aioclient_mock.clear_requests()
    mock_open_meteo(aioclient_mock, T0, exc=aiohttp.ClientError("down"))
    hass.states.async_set(INDOOR, "unavailable")
    hass.states.async_set(OUTDOOR, "unavailable")
    hass_storage[KEY] = stored(mode="shadow", estimator=None)
    entry = await setup_entry(hass)
    old = T0 - 3 * 86400
    n = 7 * 24
    entry.runtime_data.weather._series = WeatherSeries(
        old - old % 3600, (0.0,) * n, (2.0,) * n, (0.0,) * n, (80.0,) * n, True, "open_meteo", old
    )
    await advance(hass, freezer, 61)
    state = entry.runtime_data.coordinator.data
    assert state.tier == ControlTier.HOLD
    assert state.decision.value is None or state.decision.value >= 2
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("exit_code", "lease", "released", "called"),
    [(100, True, False, False), (0, True, True, False), (100, False, True, False), (0, True, False, True)],
)
async def test_stop_release_skipped_on_restart_with_lease(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    exit_code: int, lease: bool, released: bool, called: bool,
) -> None:  # fmt: skip
    """HA restart (exit code RESTART_EXIT_CODE) with the heartbeat lease: the offset stays; a real stop or
    a restart without the lease releases to the fallback as before."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    await prepare(hass, freezer, aioclient_mock, output=-3)
    hass_storage[KEY] = stored()
    calls = async_mock_service(hass, "number", "set_value")
    opts = (
        {"lease_enabled": True, "lease_kind": "entity", "lease_entity": "input_datetime.lease"}
        if lease
        else {}
    )
    entry = await setup_entry(hass, opts)
    if called:  # HA OS / Supervised: homeassistant.restart, then SIGTERM from the Supervisor (exit code 0)
        hass.bus.async_fire(
            "call_service", {"domain": "homeassistant", "service": "restart", "service_data": {}}
        )
        await hass.async_block_till_done()
    hass.exit_code = exit_code
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    values = [c.data["value"] for c in calls]
    assert values == ([0] if released else [])
    hass.exit_code = 0
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_planning_uses_the_estimator_disturbance(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any]
) -> None:
    """Integral action: PlanInputs carry the estimator's online d (clipped to the fit's d ± 0.1)."""
    from unittest.mock import patch

    from custom_components.heatpump_planner.core import planner as core_planner

    await prepare(hass, freezer, aioclient_mock, output=-3)
    hass_storage[KEY] = stored()
    entry = await setup_entry(hass)
    rt = entry.runtime_data
    d_fit = rt.learner.model.house.d
    seen = []

    def spy(inp, tier):
        seen.append(inp)
        return core_planner.plan(inp, tier)

    with patch("custom_components.heatpump_planner.coordinator.plan", spy):
        await advance(hass, freezer, 61)
    assert seen, "no plan was made"
    d_est = rt.estimator.state.d
    assert math.isfinite(d_est)
    expect = min(d_fit + 0.1, max(d_fit - 0.1, d_est))
    assert seen[-1].model.house.d == pytest.approx(expect)
    assert rt.learner.model.house.d == d_fit  # the learned model itself is unchanged
    rt.estimator._d = d_fit + 0.5
    assert rt.coordinator._planning_model().house.d == pytest.approx(d_fit + 0.1)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("old", [True, False])
async def test_v044_quiet_night_migrates_to_both_switches(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    old: bool,
) -> None:  # fmt: skip
    """v0.4.5: the old switch did the night target and the no-boosting rule; the new quiet-night switch starts
    at its state (a fresh install starts with it off)."""
    await prepare(hass, freezer, aioclient_mock)
    data = stored()
    settings = data["data"]["settings"]
    settings.pop("night_quiet", None)
    settings["quiet_night"] = old
    hass_storage[KEY] = data
    entry = await setup_entry(hass)
    s = entry.runtime_data.coordinator.settings
    assert s["quiet_night"] is old and s["night_quiet"] is old
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_fresh_install_quiet_night_off(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    s = entry.runtime_data.coordinator.settings
    assert s["night_quiet"] is False
    assert await hass.config_entries.async_unload(entry.entry_id)

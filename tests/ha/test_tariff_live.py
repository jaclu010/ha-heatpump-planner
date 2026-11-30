"""TariffTracker: seeding from LTS (power and energy meters), live interval peaks, blank filter, month rollover,
and the coordinator wiring."""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_DAY_RATE,
    CONF_HP_POWER_FOR_BASE,
    CONF_METER_ENTITY,
    CONF_NIGHT_RATE,
    CONF_TARIFF_ENABLED,
)
from custom_components.heatpump_planner.history import HistoryLoader
from custom_components.heatpump_planner.tariff_ha import TariffTracker, spec_from_options

from .runtime_helpers import TZ, advance, prepare, runtime_env, setup_entry  # noqa: F401

LOCAL = ZoneInfo(TZ)
METER, HP = "sensor.meter", "sensor.hp_power"
OPTS = {CONF_TARIFF_ENABLED: True, CONF_METER_ENTITY: METER, CONF_HP_POWER_FOR_BASE: HP,
        CONF_DAY_RATE: 50.0, CONF_NIGHT_RATE: 10.0}  # fmt: skip
NOW = datetime(2026, 11, 16, 12, 1, tzinfo=LOCAL)


@pytest.fixture(autouse=True)
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Resolve recorder fixtures before hass."""


def local(month: int, day: int, hour: int) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=LOCAL)


def epoch(dt: datetime) -> int:
    return int(dt.timestamp())


def _meta(eid: str, unit: str, unit_class: str, has_sum: bool = False) -> dict[str, Any]:
    return {
        "mean_type": StatisticMeanType.NONE if has_sum else StatisticMeanType.ARITHMETIC,
        "has_sum": has_sum,
        "name": None,
        "source": "recorder",
        "statistic_id": eid,
        "unit_class": unit_class,
        "unit_of_measurement": unit,
    }


def _rows(points: dict[datetime, float]) -> list[dict[str, Any]]:
    return [{"start": t, "mean": v, "min": v, "max": v} for t, v in sorted(points.items())]


async def _tracker(hass: HomeAssistant, freezer: Any, unit: str = "kW") -> TariffTracker:
    await hass.config.async_set_time_zone(TZ)
    freezer.move_to(NOW)
    hass.states.async_set(METER, "1.0", {"unit_of_measurement": unit})
    tracker = TariffTracker(hass, OPTS, HistoryLoader(hass))
    tracker.set_rates({"day": 50.0, "night": 10.0})
    return tracker


async def test_seed_from_lts_power_meter(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    tracker = await _tracker(hass, freezer)
    meter = {local(10, 20, 10): 5.0, local(10, 21, 2): 6.0, local(10, 22, 12): 2.0,  # October
             local(11, 10, 8): 4.0, local(11, 12, 1): 7.0, local(11, 6, 9): 2.5, local(11, 13, 9): 1.5}  # fmt: skip
    async_import_statistics(hass, _meta(METER, "kW", "power"), _rows(meter))
    async_import_statistics(
        hass, _meta(HP, "W", "power"), _rows({local(11, 6, 9): 500.0, local(11, 13, 9): 500.0})
    )
    await async_wait_recording_done(hass)

    await tracker.async_seed(epoch(NOW))
    st = tracker.state
    assert st is not None and st.period == "2026-11"
    assert st.peaks["day"] == ((epoch(local(11, 10, 8)), 4.0),)
    assert st.peaks["night"] == ((epoch(local(11, 12, 1)), 7.0),)
    assert st.prev_period_nth == {"day": 5.0, "night": 6.0}
    # base = meter − heat pump over the last 28 days, 75 % quantile by (weekday, hour): Fridays 09:00 -> 1.0, 2.0
    assert tracker.profile[4, 9] == pytest.approx(1.75)
    assert not tracker.seed_due(epoch(NOW))


async def test_seed_from_lts_energy_meter(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    tracker = await _tracker(hass, freezer, unit="kWh")
    start = local(11, 10, 7)
    sums = [0.0, 1.0, 4.5, 5.0]  # hourly kWh: 1.0, 3.5, 0.5 from 08:00
    rows = [{"start": start + timedelta(hours=i), "state": s, "sum": s} for i, s in enumerate(sums)]
    async_import_statistics(hass, _meta(METER, "kWh", "energy", has_sum=True), rows)
    await async_wait_recording_done(hass)
    await tracker.async_seed(epoch(NOW))
    assert tracker.state is not None
    ((ts, kw),) = tracker.state.peaks["day"]
    assert kw == pytest.approx(3.5) and ts == epoch(local(11, 10, 9))


def _bins(start: int, values: list[float]) -> list[dict[str, float]]:
    return [{"t": start + i * 900, "meter_kw": v, "p_hp_kw": 0.5} for i, v in enumerate(values)]


async def test_live_peaks_and_blank_filter(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    tracker = await _tracker(hass, freezer)
    h0 = epoch(local(11, 16, 9))
    tracker.feed(_bins(h0, [2.0, 3.0, 4.0, 3.0]))  # 09–10: mean 3.0
    tracker.feed(_bins(h0 + 3600, [9.0, math.nan, 9.0, 9.0]))  # 10–11: 25 % blank -> ignored
    tracker.feed(_bins(h0 + 7200, [2.0, 2.0, 2.0, 2.0]))  # 11–12: not closed + 5 min yet
    assert tracker.live_base == pytest.approx(1.5)
    assert not tracker.process(h0 + 3600 + 299)  # 5 min after the end not reached
    assert tracker.process(h0 + 3 * 3600 + 120)
    assert tracker.state.peaks["day"] == ((h0, 3.0),)
    tracker.feed(_bins(h0 + 3 * 3600, [5.0] * 4))
    assert tracker.process(h0 + 4 * 3600 + 300)
    assert tracker.state.peaks["day"] == ((h0 + 3 * 3600, 5.0),)
    restored = TariffTracker(hass, OPTS, HistoryLoader(hass))
    restored.restore(tracker.as_dict())
    assert restored.state == tracker.state and restored.profile == tracker.profile
    ctx = tracker.context([epoch(local(11, 16, 14)) + i * 900 for i in range(8)], epoch(local(11, 16, 14)))
    assert ctx is not None and ctx.free_cap["day"] == 5.0 and ctx.rate["day"] == 50.0


async def test_month_rollover(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    tracker = await _tracker(hass, freezer)
    last = epoch(local(11, 30, 22))
    tracker.feed(_bins(last, [6.0] * 4))
    tracker.feed(_bins(last + 3600, [1.0] * 4))  # 23:00 night
    tracker.feed(_bins(last + 7200, [2.0] * 4))  # 1 Dec 00:00 night
    tracker.process(last + 3 * 3600 + 300)
    st = tracker.state
    assert st.period == "2026-12"
    assert st.prev_period_nth["day"] == 6.0 and st.peaks["night"] == ((last + 7200, 2.0),)
    # inside the horizon the planner sees the next period's groups after the rollover
    ctx = tracker.context([last + i * 900 for i in range(16)], last)
    assert ctx is not None


async def test_spec_from_options() -> None:
    assert spec_from_options({}) is None
    spec = spec_from_options(OPTS)
    assert spec is not None and [g.name for g in spec.groups] == ["day", "night"]
    day = spec.groups[0]
    assert day.windows == ((360, 1380, 0b1111111, 0b111111111111),)
    single = spec_from_options({**OPTS, "tariff_preset": "single"})
    assert single is not None and [g.windows[0][:2] for g in single.groups] == [(0, 0)]


@pytest.mark.usefixtures("runtime_env")
async def test_coordinator_live_peaks(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(METER, "3.0", {"unit_of_measurement": "kW"})
    hass.states.async_set(HP, "1000", {"unit_of_measurement": "W"})
    entry = await setup_entry(hass, OPTS)
    coordinator = entry.runtime_data.coordinator
    for _ in range(9):  # 2 h 15 min of ticks
        await advance(hass, freezer, 900)
    state = coordinator.data
    assert state.peaks is not None and state.peaks.peaks["day"][0][1] == pytest.approx(3.0)
    assert state.tariff_rates == {"day": 50.0, "night": 10.0}
    assert entry.runtime_data.tariff.live_base == pytest.approx(3.0)  # no heat-pump power entity mapped
    assert await hass.config_entries.async_unload(entry.entry_id)


# --- v0.3 WP2: robustness ------------------------------------------------------------------------------------


async def test_seed_skips_energy_that_spans_lost_data(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    """A database restore left 46 h without statistics; the next hour's change holds all of it (153 kWh)."""
    tracker = await _tracker(hass, freezer, unit="kWh")
    start = local(11, 10, 7)
    rows, total = [], 0.0
    for i in range(6):  # 07:00–12:00 at 2.0 kWh/h
        rows.append({"start": start + timedelta(hours=i), "state": total, "sum": total})
        total += 2.0
    gap_end = start + timedelta(hours=6 + 46)
    total += 151.0  # what the 46 lost hours used, reported in one hour
    rows.append({"start": gap_end, "state": total, "sum": total})
    total += 2.5
    rows.append({"start": gap_end + timedelta(hours=1), "state": total, "sum": total})
    async_import_statistics(hass, _meta(METER, "kWh", "energy", has_sum=True), rows)
    await async_wait_recording_done(hass)
    await tracker.async_seed(epoch(NOW))
    peaks = tracker.state.peaks["day"]
    assert max(kw for _, kw in peaks) < 10.0
    assert any(why == "gap" for _, _, why in tracker.rejected)


async def test_live_interval_above_limit_rejected_and_logged(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any, caplog: Any
) -> None:
    tracker = await _tracker(hass, freezer)
    h0 = epoch(local(11, 16, 9))
    tracker.feed(_bins(h0, [3.0] * 4))
    tracker.feed(_bins(h0 + 3600, [153.0] * 4))
    tracker.process(h0 + 2 * 3600 + 300)
    assert tracker.state.peaks["day"] == ((h0, 3.0),)
    assert tracker.rejected[-1][2] == "limit"
    assert "physical limit" in caplog.text


async def test_stored_outlier_peak_dropped_on_load(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    tracker = await _tracker(hass, freezer)
    bad = epoch(local(11, 16, 8))
    stored = {
        "peaks": {"period": "2026-11", "peaks": {"day": [[bad, 153.013]], "night": [[bad - 9 * 3600, 4.0]]},
                  "prev_period_nth": {"day": 5.0, "night": 3.0}},
        "seeded_day": 99,
    }  # fmt: skip
    tracker.restore(stored)
    assert tracker.state.peaks["day"] == ()
    assert tracker.state.peaks["night"] == ((bad - 9 * 3600, 4.0),)
    assert bad in tracker.ignored and tracker.seeded_day is None  # reseeded on the next tick
    tracker.on_interval_closed(bad, 6.0, 0.0)  # the cleared interval never comes back this month
    assert tracker.state.peaks["day"] == ()


async def test_clear_peaks(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    tracker = await _tracker(hass, freezer)
    h0 = epoch(local(11, 16, 9))
    tracker.feed(_bins(h0, [6.0] * 4))
    tracker.process(h0 + 3600 + 300)
    assert tracker.clear_peaks(h0 + 1800) == [("day", h0, 6.0)]
    assert tracker.state.peaks["day"] == () and h0 in tracker.ignored
    assert tracker.clear_peaks(h0) == []
    restored = TariffTracker(hass, OPTS, HistoryLoader(hass))
    restored.restore(tracker.as_dict())
    assert restored.ignored == {h0}


async def test_summer_rates(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    await hass.config.async_set_time_zone(TZ)
    freezer.move_to(NOW)
    opts = {**OPTS, "tariff_summer_months": [4, 5, 6, 7, 8, 9, 10], "day_rate_summer": 23.0,
            "night_rate_summer": 8.0}  # fmt: skip
    tracker = TariffTracker(hass, opts, HistoryLoader(hass))
    tracker.set_rates({"day": 45.0, "night": 12.0}, epoch(NOW))
    assert [g.rate for g in tracker.spec.groups] == [45.0, 12.0]
    tracker.set_rates({"day": 45.0, "night": 12.0}, epoch(local(6, 1, 12)))
    assert [g.rate for g in tracker.spec.groups] == [23.0, 8.0]


@pytest.mark.usefixtures("runtime_env")
async def test_clear_month_peak_service(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    from homeassistant.exceptions import ServiceValidationError

    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(METER, "3.0", {"unit_of_measurement": "kW"})
    entry = await setup_entry(hass, OPTS)
    tracker = entry.runtime_data.tariff
    h0 = epoch(local(11, 16, 9))
    tracker.on_interval_closed(h0, 9.0, 0.0)
    await hass.services.async_call("heatpump_planner", "clear_month_peak", {}, blocking=True)
    assert tracker.state.peaks["day"] == () and h0 in tracker.ignored
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "heatpump_planner", "clear_month_peak", {"start": local(11, 16, 3).isoformat()}, blocking=True
        )
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_clear_hourly_seeded_peak_with_15_min_interval(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    """Older 15-min peaks come from hourly statistics spread over four quarters: clearing ignores the hour."""
    await hass.config.async_set_time_zone(TZ)
    freezer.move_to(NOW)
    tracker = TariffTracker(hass, {**OPTS, "interval_min": 15}, HistoryLoader(hass))
    old = epoch(local(11, 2, 9))  # older than the 10 days of 5-minute statistics
    tracker.on_interval_closed(old, 9.0, 0.0)
    assert tracker.clear_peaks(old)
    assert {old, old + 900, old + 1800, old + 2700} <= tracker.ignored
    recent = epoch(local(11, 15, 9))
    tracker.on_interval_closed(recent, 8.0, 0.0)
    tracker.clear_peaks(recent)
    assert recent in tracker.ignored and recent + 900 not in tracker.ignored

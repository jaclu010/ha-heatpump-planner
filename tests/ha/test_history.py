"""Recorder replay and LTS bootstrap: replayed bins equal live bins; hourly rows; indoor events."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import async_import_statistics
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.heatpump_planner import learner as learner_mod
from custom_components.heatpump_planner.const import (
    CONF_HW_ACTIVE_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_PUMP_TYPE,
    CONF_SUPPLY_ENTITY,
    DOMAIN,
)
from custom_components.heatpump_planner.core.bins import BinAccumulator, TrainingBuffer
from custom_components.heatpump_planner.history import HistoryLoader
from custom_components.heatpump_planner.learner import Learner
from custom_components.heatpump_planner.sampler import InputSampler

OUT, SUP, OFF, PWR, HW, IN = (
    "sensor.outdoor",
    "sensor.supply_calc",
    "number.offset",
    "sensor.hp_power",
    "sensor.priority",
    "sensor.living_room",
)
OPTS = {
    CONF_OUTDOOR_ENTITY: OUT,
    CONF_SUPPLY_ENTITY: SUP,
    CONF_OUTPUT_ENTITY: OFF,
    CONF_POWER_ENTITY: PWR,
    CONF_HW_ACTIVE_ENTITY: HW,
    CONF_INDOOR_ENTITIES: [IN],
    CONF_INDOOR_VALIDITY_ATTRIBUTE: "valid",
    CONF_PUMP_TYPE: "exhaust_air",
}
START = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
TEMP = {"unit_of_measurement": "°C", "state_class": "measurement"}


@pytest.fixture(autouse=True)
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Resolve recorder fixtures before hass."""


def _set(hass: HomeAssistant, minute: int) -> None:
    """The synthetic inputs at `minute` after START (blanks and hot water included)."""
    hass.states.async_set(OUT, f"{-2 + 0.05 * minute:.2f}", TEMP)
    hass.states.async_set(SUP, f"{33 + (minute // 30) % 3:.1f}", TEMP)
    hass.states.async_set(OFF, "-1.0" if minute < 70 else "1", {"min": -10, "max": 10, "step": 1})
    if minute == 40:
        hass.states.async_set(PWR, "unavailable", {"unit_of_measurement": "W"})  # 5-min blank: NaN
    elif minute in (41, 42, 43, 44):
        pass
    elif minute == 100:
        hass.states.async_set(PWR, "0", {"unit_of_measurement": "W"})  # zero-blank (< 120 s)
    else:
        hass.states.async_set(PWR, str(900 + 10 * (minute % 7)), {"unit_of_measurement": "W"})
    hass.states.async_set(HW, "Varmvatten" if 50 <= minute < 75 else "Värme")
    valid = 0 if 120 <= minute < 125 else 1
    hass.states.async_set(IN, f"{19.0 + 0.3 * (minute // 45):.1f}", {**TEMP, "valid": valid})


async def _run_live(hass: HomeAssistant, freezer: Any, buf: TrainingBuffer, minutes: int) -> list:
    reports: list = []
    sampler = InputSampler(hass, OPTS, BinAccumulator(), buf, lambda *a: reports.append(a))
    unsub = sampler.async_start()
    for minute in range(1, minutes + 1):
        freezer.tick(timedelta(seconds=30))
        if minute in (20, 60):  # short MQTT blank: 30 s unavailable, then the same value
            hass.states.async_set(OUT, "unavailable")
        freezer.tick(timedelta(seconds=30))
        _set(hass, minute)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    sampler.close(int(dt_util.utcnow().timestamp()))
    unsub()
    return reports


async def test_replayed_bins_equal_live_bins(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    await hass.config.async_set_time_zone("Europe/Stockholm")
    freezer.move_to(START)
    _set(hass, 0)
    await hass.async_block_till_done()
    live = TrainingBuffer()
    reports = await _run_live(hass, freezer, live, 180)
    await async_wait_recording_done(hass)

    replayed = TrainingBuffer()
    sampler = InputSampler(hass, OPTS, BinAccumulator(), replayed, lambda *a: pytest.fail("replay reported"))
    await sampler.async_bootstrap(HistoryLoader(hass), int(START.timestamp()))

    a, b = live.arrays(), replayed.arrays()
    assert len(a.t) == 12 and a.t.tolist() == b.t.tolist()
    for col in ("t_out", "ts_calc", "offset", "p_hp_kw", "hw"):
        assert np.allclose(a.cols[col], b.cols[col], equal_nan=True), col
    pwr = a.cols["p_hp_kw"]
    assert 0.9 <= np.nanmin(pwr) and np.nanmax(pwr) <= 0.97  # W -> kW; the 40-s zero never shows
    hw = a.cols["hw"]
    assert hw[3] == pytest.approx(10 / 15) and hw[4] == 1.0 and hw[5] == 0.0

    ev_live, ev_rep = live.events(), replayed.events()
    assert ev_live.t.tolist() == ev_rep.t.tolist() and ev_live.value.tolist() == ev_rep.value.tolist()
    assert ev_live.value.tolist() == [
        19.0,
        19.3,
        19.6,
        19.6,
        19.9,
        20.2,
    ]  # 19.6 again after the invalid spell
    assert ev_live.t[0] == int(START.timestamp())
    assert [r[2] for r in reports] == [19.3, 19.6, 19.6, 19.9, 20.2]  # the seed is not a report


async def test_long_blank_gives_unknown(recorder_mock: Recorder, hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    _set(hass, 0)
    await hass.async_block_till_done()
    live = TrainingBuffer()
    await _run_live(hass, freezer, live, 60)
    p = live.arrays().cols["p_hp_kw"]
    # unavailable from minute 40 to 45 (5 min): bin 2 (30–45) averages only its 10 known minutes
    assert p[2] == pytest.approx(np.mean([0.9 + 0.01 * (m % 7) for m in range(30, 40)]))
    await async_wait_recording_done(hass)
    replayed = TrainingBuffer()
    await InputSampler(hass, OPTS, BinAccumulator(), replayed, lambda *a: None).async_bootstrap(
        HistoryLoader(hass), int(START.timestamp())
    )
    assert np.allclose(p, replayed.arrays().cols["p_hp_kw"], equal_nan=True)


def _stat_rows(start: datetime, values: list[float]) -> list[dict]:
    return [
        {"start": start + timedelta(hours=i), "mean": v, "min": v, "max": v} for i, v in enumerate(values)
    ]


def _meta(eid: str, unit: str, unit_class: str) -> dict:
    return {
        "mean_type": StatisticMeanType.ARITHMETIC,
        "has_sum": False,
        "name": None,
        "source": "recorder",
        "statistic_id": eid,
        "unit_class": unit_class,
        "unit_of_measurement": unit,
    }


async def test_lts_hourly_rows_and_indoor_events(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any
) -> None:
    now = START
    freezer.move_to(now)
    old = now - timedelta(days=12)
    async_import_statistics(hass, _meta(OUT, "°C", "temperature"), _stat_rows(old, [-3.0, -2.0, -1.0, 0.0]))
    async_import_statistics(hass, _meta(PWR, "W", "power"), _stat_rows(old, [800.0, 1200.0, 1000.0, 600.0]))
    indoor = [19.0, 19.02, 19.3, 19.31, 19.6, 19.6]
    async_import_statistics(hass, _meta(IN, "°C", "temperature"), _stat_rows(old, indoor))
    await async_wait_recording_done(hass)

    buf = TrainingBuffer()
    sampler = InputSampler(hass, OPTS, BinAccumulator(), buf, lambda *a: None)
    await sampler.async_bootstrap(HistoryLoader(hass), int(old.timestamp()))
    bins = buf.arrays()
    hourly = bins.dt_h == 1.0
    assert hourly.sum() == 4
    t0 = int(old.timestamp())
    assert bins.t[hourly].tolist() == [t0 + 3600 * i for i in range(4)]
    assert bins.cols["t_out"][hourly].tolist() == [-3.0, -2.0, -1.0, 0.0]
    assert np.allclose(bins.cols["p_hp_kw"][hourly], [0.8, 1.2, 1.0, 0.6])  # converted to kW
    ev = buf.events()
    assert ev.value.tolist() == [19.0, 19.3, 19.6]  # changes ≥ q/2 (prior q 0.1)
    assert ev.t.tolist() == [t0 + 1800, t0 + 2 * 3600 + 1800, t0 + 4 * 3600 + 1800]
    assert np.allclose(ev.extra_var, 0.1**2 / 4)


async def test_loader_without_recorder(hass: HomeAssistant) -> None:
    loader = HistoryLoader(hass)
    assert not loader.available
    assert await loader.async_states([OUT], 0, 10, False) == {}
    assert await loader.async_stats([OUT], 0, 10, "hour", {"mean"}) == {}


async def test_fit_runs_in_executor(
    recorder_mock: Recorder, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_OUTPUT_ENTITY: OFF}, options=OPTS)
    entry.add_to_hass(hass)
    threads: list[str] = []
    real = learner_mod.run_fit

    def spy(*args: Any) -> Any:
        threads.append(threading.current_thread().name)
        return real(*args)

    monkeypatch.setattr(learner_mod, "run_fit", spy)
    buf = TrainingBuffer()
    t0 = int(dt_util.utcnow().timestamp()) // 900 * 900 - 3 * 86400
    buf.extend([{"t": t0 + 900 * i, "t_out": 0.0, "ts_calc": 33.0, "offset": -1.0} for i in range(288)])
    buf.add_indoor(IN, t0 + 3600, 19.0)
    learner = Learner(hass, entry, OPTS, buf)
    model = await learner.async_fit(reason="post_start")
    assert threads and threads[0] != threading.main_thread().name
    assert model.source == "calibrated" and learner.reports[-1]["reason"] == "post_start"

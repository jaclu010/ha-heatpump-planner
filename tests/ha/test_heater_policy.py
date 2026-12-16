"""v0.4.3 heater-cap policy in Home Assistant: the house load (property minus pump) for the plan, the options,
and the planned max-power sensor's attributes (group, allowance, house, day peak, per-group thresholds)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.recorder import Recorder
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_DAY_RATE,
    CONF_HEATER_ALLOWANCE_MIN_KW,
    CONF_HEATER_CAP_ENTITY,
    CONF_HEATER_NIGHT_UNCAPPED,
    CONF_HP_POWER_FOR_BASE,
    CONF_METER_ENTITY,
    CONF_NIGHT_RATE,
    CONF_POWER_ENTITY,
    CONF_TARIFF_ENABLED,
)
from custom_components.heatpump_planner.core.timegrid import local_parts
from custom_components.heatpump_planner.core.types import PeakState
from custom_components.heatpump_planner.history import HistoryLoader
from custom_components.heatpump_planner.tariff_ha import TariffTracker

from .runtime_helpers import TZ, advance, prepare, runtime_env, setup_entry  # noqa: F401

LOCAL = ZoneInfo(TZ)
METER, HP = "sensor.meter", "sensor.hp_power"
CAP = "number.heater_max_power"
CAP_ATTRS = {"min": 0.0, "max": 6.5, "step": 0.5, "unit_of_measurement": "kW"}
TARIFF = {CONF_TARIFF_ENABLED: True, CONF_METER_ENTITY: METER, CONF_HP_POWER_FOR_BASE: HP, CONF_POWER_ENTITY: HP,
          CONF_DAY_RATE: 50.0, CONF_NIGHT_RATE: 10.0}  # fmt: skip


@pytest.fixture(autouse=True)
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Resolve recorder fixtures before hass."""


def epoch(*args: int) -> int:
    return int(datetime(*args, tzinfo=LOCAL).timestamp())


async def test_house_load_last_hour_then_profile(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """Running and next interval: the last hour's mean of meter − pump; after that, the learned profile."""
    await hass.config.async_set_time_zone(TZ)
    tracker = TariffTracker(hass, TARIFF, HistoryLoader(hass))
    t0 = epoch(2026, 12, 9, 20, 0)
    rows = [{"t": t0 + k * 900, "meter_kw": m, "p_hp_kw": p} for k, (m, p) in
            enumerate([(9.0, 8.0), (4.0, 2.0), (5.0, 2.0), (6.0, 3.0), (4.5, 3.0)])]  # fmt: skip
    tracker.feed(rows)
    now = t0 + 5 * 900 + 120  # 21:17: the closed quarters that overlap the last hour, 20:15..21:00
    assert tracker.house_last_hour(now) == pytest.approx((2.0 + 3.0 + 3.0 + 1.5) / 4)
    tracker.profile = {(wd, h): 0.7 for wd in range(7) for h in range(24)}
    slots = [now - now % 900 + k * 900 for k in range(12)]
    house = tracker.house_slots(slots, now)
    live_until = epoch(2026, 12, 9, 23, 0)  # the running (21–22) and the next (22–23) hourly interval
    for ts, v in zip(slots, house, strict=True):
        assert v == pytest.approx(2.375 if ts < live_until else 0.7)
    assert local_parts(slots[-1], TZ)[0] // 60 == 0  # the horizon crosses into the profile


@pytest.mark.usefixtures("runtime_env")
async def test_sensor_attributes_and_threshold_per_group(
    recorder_mock: Recorder, hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    """Day group at noon, F_min 4, day peak 6.41, night peak 5.92, house 3.0 − 1.0 = 2.0: the allowance is
    max(4, 6.41 − 2.0) = 4.41; the threshold is the day group's (not the night's minimum)."""
    await prepare(hass, freezer, aioclient_mock)
    hass.states.async_set(METER, "3.0", {"unit_of_measurement": "kW"})
    hass.states.async_set(HP, "1000", {"unit_of_measurement": "W"})
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    opts = {**TARIFF, CONF_HEATER_CAP_ENTITY: CAP, CONF_HEATER_ALLOWANCE_MIN_KW: 4.0,
            CONF_HEATER_NIGHT_UNCAPPED: True}  # fmt: skip
    entry = await setup_entry(hass, opts)
    c, tracker = entry.runtime_data.coordinator, entry.runtime_data.tariff
    now = int(freezer.time_to_freeze.timestamp()) if hasattr(freezer, "time_to_freeze") else None
    await advance(hass, freezer, 61)
    now = int(datetime.now(LOCAL).timestamp()) if now is None else now
    period = f"{datetime.now(LOCAL).year:04d}-{datetime.now(LOCAL).month:02d}"
    tracker.state = PeakState(period=period, peaks={"day": ((now - 86400, 6.41),), "night": ((now - 50000, 5.92),)},
                              prev_period_nth={})  # fmt: skip
    tracker.seeded_day = local_parts(now, TZ)[3] + 100  # keep the injected peaks (no reseed in the test)
    tracker.seed_due = lambda _now: False  # type: ignore[method-assign]
    for _ in range(15):  # a live meter reports every few seconds; here every 5 minutes
        hass.states.async_set(METER, "3.0", {"unit_of_measurement": "kW"}, force_update=True)
        hass.states.async_set(HP, "1000", {"unit_of_measurement": "W"}, force_update=True)
        await advance(hass, freezer, 300)
    h = c.data.heater
    assert h["group"] == "day" and not h["uncapped"]
    assert h["day_peak_kw"] == pytest.approx(6.41)
    assert h["house_kw"] == pytest.approx(2.0)
    assert h["allowance_kw"] == pytest.approx(4.41)
    # the property threshold now: the allowance plus the house = the day peak here (v0.4.2 showed the horizon's
    # minimum, the night peak 5.92, during the day)
    assert h["threshold"] == pytest.approx(6.41)
    assert h["thresholds_by_group"] == {"day": pytest.approx(6.41), "night": pytest.approx(5.92)}
    assert h["allowance_plan"] and all(v >= 4.0 for _, _, v in h["allowance_plan"])
    assert h["live"]["group"] == "day" and h["live"]["house_kw"] == pytest.approx(2.0)
    assert h["live"]["allowance_kw"] == pytest.approx(4.41)
    assert all(cap <= 6.5 for _, _, cap in h["plan"])
    # v0.4.4: the guard ran in shadow on what live would have (nothing binds here: no writes) ...
    assert h["would_writes_24h"] == 0 and h["shadow_cap"] == 6.5 and h["guard_detail"] == "not_binding"
    assert c.last_plan is not None and c.last_plan.heater is not None and c.last_plan.heater.bind
    # ... and the reactive guard between ticks leaves the tick's raise timer alone
    hw = entry.runtime_data.heater_writer
    hw.raise_since = 12345
    await c.async_heater_reactive()
    assert hw.raise_since == 12345
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_heater_policy_fields(recorder_mock: Recorder, hass: HomeAssistant) -> None:
    """The heater step takes the two new options; both default to v0.4.2 (unset / off)."""
    from unittest.mock import patch

    from homeassistant.data_entry_flow import FlowResultType
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.heatpump_planner.const import DOMAIN, OPTION_DEFAULTS

    from .flow_helpers import configure, set_inputs
    from .runtime_helpers import OUTPUT
    from .test_options_flow import OPTIONS

    assert OPTION_DEFAULTS[CONF_HEATER_ALLOWANCE_MIN_KW] is None
    assert OPTION_DEFAULTS[CONF_HEATER_NIGHT_UNCAPPED] is False
    set_inputs(hass)
    hass.states.async_set(CAP, "6.5", CAP_ATTRS)
    with (
        patch("custom_components.heatpump_planner.async_setup_entry", return_value=True),
        patch("custom_components.heatpump_planner.async_unload_entry", return_value=True),
    ):
        e = MockConfigEntry(domain=DOMAIN, unique_id=OUTPUT, data={"output_entity": OUTPUT}, options=OPTIONS)
        e.add_to_hass(hass)
        assert await hass.config_entries.async_setup(e.entry_id)
        result = await hass.config_entries.options.async_init(e.entry_id)
        result = await configure(hass, result["flow_id"], {"next_step_id": "heater"}, "options")
        result = await configure(hass, result["flow_id"], {CONF_HEATER_CAP_ENTITY: CAP,
                                 CONF_HEATER_ALLOWANCE_MIN_KW: 4.0, CONF_HEATER_NIGHT_UNCAPPED: True}, "options")  # fmt: skip
        assert result["type"] == FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        assert (
            e.options[CONF_HEATER_ALLOWANCE_MIN_KW] == 4.0 and e.options[CONF_HEATER_NIGHT_UNCAPPED] is True
        )
        await hass.config_entries.async_unload(e.entry_id)

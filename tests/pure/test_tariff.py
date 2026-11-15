"""Power tariff: groups, monthly peaks, distinct days, weights, free caps, rollover, base profile."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from custom_components.heatpump_planner.core import tariff
from custom_components.heatpump_planner.core.types import PeakState, TariffGroup, TariffSpec

TZ = "Europe/Stockholm"
ALL_WD, ALL_MONTHS = 0b1111111, 0xFFF
SAMPLE = TariffSpec(
    interval_min=60,
    groups=(
        TariffGroup("day", 40.0, ((7 * 60, 22 * 60, ALL_WD, ALL_MONTHS),), 1, False, 1.0),
        TariffGroup("night", 15.0, ((22 * 60, 7 * 60, ALL_WD, ALL_MONTHS),), 1, False, 1.0),
    ),
)
GOTEBORG = TariffSpec(60, (TariffGroup("all", 49.0, ((0, 0, ALL_WD, ALL_MONTHS),), 3, True, 1.0),))


def local(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(TZ)).timestamp())


def empty(period: str = "2026-11") -> PeakState:
    return PeakState(period=period, peaks={}, prev_period_nth={})


def test_interval_kw_energy_and_power() -> None:
    assert tariff.interval_kw(4.5, 60) == pytest.approx(4.5)
    assert tariff.interval_kw(1.0, 15) == pytest.approx(4.0)


def test_group_windows() -> None:
    assert tariff.group_for(local(2026, 11, 14, 7), TZ, SAMPLE).name == "day"
    assert tariff.group_for(local(2026, 11, 14, 21, 30), TZ, SAMPLE).name == "day"
    assert tariff.group_for(local(2026, 11, 14, 22), TZ, SAMPLE).name == "night"
    assert tariff.group_for(local(2026, 11, 15, 6, 45), TZ, SAMPLE).name == "night"
    winter_weekdays = TariffSpec(
        60, (TariffGroup("w", 1.0, ((7 * 60, 21 * 60, 0b11111, 0b111000000111),), 5, True, 1.0),)
    )
    assert tariff.group_for(local(2026, 11, 16, 8), TZ, winter_weekdays) is not None  # Monday in Nov
    assert tariff.group_for(local(2026, 11, 14, 8), TZ, winter_weekdays) is None  # Saturday
    assert tariff.group_for(local(2026, 6, 15, 8), TZ, winter_weekdays) is None  # June


def test_month_peaks() -> None:
    st = empty()
    rows = [(local(2026, 11, 3, 18), 4.5), (local(2026, 11, 4, 18), 3.5), (local(2026, 11, 5, 2), 6.5),
            (local(2026, 11, 6, 1), 6.0), (local(2026, 11, 7, 12), 2.0)]  # fmt: skip
    for ts, kw in rows:
        st = tariff.update_peaks(st, ts, kw, TZ, SAMPLE)
    assert st.peaks["day"] == ((local(2026, 11, 3, 18), 4.5),)
    assert st.peaks["night"] == ((local(2026, 11, 5, 2), 6.5),)
    day, night = SAMPLE.groups
    assert tariff.free_cap(st, day) == pytest.approx(4.5)
    assert tariff.free_cap(st, night) == pytest.approx(6.5)
    st = tariff.update_peaks(st, local(2026, 11, 3, 18), 5.0, TZ, SAMPLE)  # the same interval re-reported
    assert st.peaks["day"] == ((local(2026, 11, 3, 18), 5.0),)


def test_top_n_distinct_days() -> None:
    g = GOTEBORG.groups[0]
    st = empty()
    for ts, kw in [(local(2026, 11, 2, 8), 5.0), (local(2026, 11, 2, 9), 6.0), (local(2026, 11, 2, 10), 5.5),
                   (local(2026, 11, 3, 8), 4.0), (local(2026, 11, 4, 8), 3.0), (local(2026, 11, 5, 8), 2.0)]:  # fmt: skip
        st = tariff.update_peaks(st, ts, kw, TZ, GOTEBORG)
    values = [v for _, v in st.peaks["all"]]
    assert values == [6.0, 4.0, 3.0]  # one per day
    assert tariff.free_cap(st, g) == pytest.approx(3.0)
    plain = TariffSpec(60, (TariffGroup("all", 49.0, g.windows, 3, False, 1.0),))
    st2 = empty()
    for ts, kw in [(local(2026, 11, 2, 8), 5.0), (local(2026, 11, 2, 9), 6.0), (local(2026, 11, 2, 10), 5.5)]:
        st2 = tariff.update_peaks(st2, ts, kw, TZ, plain)
    assert [v for _, v in st2.peaks["all"]] == [6.0, 5.5, 5.0]
    assert tariff.charge(4.0, 3.0, 49.0, 3) == pytest.approx(49.0 / 3)


def test_weights() -> None:
    spec = TariffSpec(
        60, (SAMPLE.groups[0], TariffGroup("night", 15.0, SAMPLE.groups[1].windows, 1, False, 0.5))
    )
    st = tariff.update_peaks(empty(), local(2026, 11, 5, 2), 8.0, TZ, spec)
    assert st.peaks["night"][0][1] == pytest.approx(4.0)


def test_month_rollover_and_80_percent_rule() -> None:
    st = tariff.update_peaks(empty(), local(2026, 11, 20, 18), 5.0, TZ, SAMPLE)
    st = tariff.update_peaks(st, local(2026, 12, 1, 8), 1.0, TZ, SAMPLE)
    assert st.period == "2026-12"
    assert st.prev_period_nth == {"day": 5.0, "night": 0.0}
    day = SAMPLE.groups[0]
    assert tariff.free_cap(st, day) == pytest.approx(4.0)  # max(1.0, 0.8 × 5.0)
    # an interval from the old period after the rollover is ignored
    assert tariff.update_peaks(st, local(2026, 11, 30, 18), 9.0, TZ, SAMPLE) is st


def test_seed_peaks() -> None:
    now = local(2026, 11, 14, 12)
    prev = [(local(2026, 10, 10, 18), 6.0), (local(2026, 10, 11, 2), 3.0)]
    cur = [(local(2026, 11, 2, 18), 2.0), (local(2026, 11, 3, 1), 4.0), (local(2026, 10, 31, 18), 9.0)]
    st = tariff.seed_peaks(cur, prev, TZ, SAMPLE, now)
    assert st.period == "2026-11"
    assert st.peaks["day"][0][1] == 2.0 and st.peaks["night"][0][1] == 4.0
    assert st.prev_period_nth == {"day": 6.0, "night": 3.0}
    assert tariff.free_cap(st, SAMPLE.groups[0]) == pytest.approx(4.8)


def test_context_rollover_inside_horizon() -> None:
    st = PeakState("2026-11", {"day": ((local(2026, 11, 20, 18), 5.0),)}, {"day": 4.0})
    slots = [local(2026, 11, 30, 20) + i * 900 for i in range(16 * 4)]
    rollover = local(2026, 12, 1, 0)
    profile = {(wd, h): 1.5 for wd in range(7) for h in range(24)}
    ctx = tariff.context(st, SAMPLE, profile, slots, TZ, live_base_kw=3.0, period_rollover=rollover)
    assert ctx.group_of_slot[0] == "day"
    assert ctx.group_of_slot[4 * 3] is None  # night has no peaks in either period: free
    i_dec = slots.index(local(2026, 12, 1, 8))
    assert ctx.group_of_slot[i_dec] == "day@next"
    assert ctx.free_cap["day"] == pytest.approx(5.0)
    assert ctx.free_cap["day@next"] == pytest.approx(4.0)
    assert "night" not in ctx.free_cap
    assert ctx.base_kw[0] == 3.0 and ctx.base_kw[4] == 1.5  # live base only in the current interval
    assert ctx.interval_s == 3600


def test_context_without_data_is_free() -> None:
    slots = [local(2026, 11, 14, 12) + i * 900 for i in range(8)]
    ctx = tariff.context(empty(), SAMPLE, {}, slots, TZ, live_base_kw=None, period_rollover=None)
    assert ctx.free_cap == {} and set(ctx.group_of_slot) == {None}
    assert ctx.base_kw == (0.0,) * 8


def test_base_profile_quantile_and_fallbacks() -> None:
    mon = local(2026, 11, 16, 0)
    hours = []
    for week in range(4):
        for h in range(24):
            hours.append((mon + week * 7 * 86400 + h * 3600, 1.0 + h / 10 + week * 0.1))
    hours.append((local(2026, 11, 17, 7), 9.0))  # one Tuesday sample only
    prof = tariff.base_profile(hours, TZ, 0.75)
    assert len(prof) == 7 * 24
    vals = [1.0 + 5 / 10 + w * 0.1 for w in range(4)]
    assert prof[0, 5] == pytest.approx(float(np.quantile(vals, 0.75)))
    assert prof[1, 5] == pytest.approx(prof[0, 5])  # Tuesday has no data -> hour-of-day quantile
    assert prof[1, 7] != pytest.approx(9.0)  # a single sample is not enough for its key
    assert tariff.base_profile([], TZ, 0.75) == {}

"""Time grid helpers: DST days, windows, CET dates, resampling."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime

import pytest

from custom_components.heatpump_planner.core import defaults
from custom_components.heatpump_planner.core.timegrid import (
    align_down,
    cet_date,
    day_bounds,
    in_window,
    interp_linear,
    local_midnight,
    local_parts,
    next_local_hour,
    resample,
    slots,
)
from custom_components.heatpump_planner.core.types import SLOT_S, RawPrice

STHLM = "Europe/Stockholm"


def utc(*args: int) -> int:
    return int(datetime(*args, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("day", "quarters"),
    [(date(2026, 3, 29), 92), (date(2027, 3, 28), 92), (date(2026, 10, 25), 100), (date(2026, 11, 14), 96)],
)
def test_dst_day_quarters(day: date, quarters: int) -> None:
    start, end = day_bounds(day, STHLM)
    assert (end - start) % SLOT_S == 0
    grid = slots(start, (end - start) // SLOT_S)
    assert len(grid) == quarters
    assert all(align_down(t) == t for t in grid)
    assert {date.fromordinal(local_parts(t, STHLM)[3]) for t in grid} == {day}


def test_local_parts_across_dst() -> None:
    # 2026-03-29 00:59 UTC = 01:59 CET; 01:00 UTC = 03:00 CEST
    assert local_parts(utc(2026, 3, 29, 0, 59), STHLM)[0] == 1 * 60 + 59
    assert local_parts(utc(2026, 3, 29, 1, 0), STHLM)[0] == 3 * 60
    # 2026-10-25: 02:30 local occurs twice
    assert local_parts(utc(2026, 10, 25, 0, 30), STHLM)[0] == 2 * 60 + 30
    assert local_parts(utc(2026, 10, 25, 1, 30), STHLM)[0] == 2 * 60 + 30
    minute, weekday, month, ordinal = local_parts(utc(2026, 11, 14, 23, 30), STHLM)
    assert (minute, weekday, month) == (30, 6, 11)  # Sunday 00:30 local
    assert date.fromordinal(ordinal) == date(2026, 11, 15)


def test_local_midnight() -> None:
    assert local_midnight(date(2026, 11, 14), STHLM) == utc(2026, 11, 13, 23)
    assert local_midnight(date(2026, 7, 1), STHLM) == utc(2026, 6, 30, 22)


@pytest.mark.parametrize(
    ("minute", "start", "end", "expected"),
    [
        (21 * 60 + 59, 22 * 60, 6 * 60, False),
        (22 * 60, 22 * 60, 6 * 60, True),
        (0, 22 * 60, 6 * 60, True),
        (5 * 60 + 59, 22 * 60, 6 * 60, True),
        (6 * 60, 22 * 60, 6 * 60, False),
        (7 * 60, 7 * 60, 22 * 60, True),
        (22 * 60, 7 * 60, 22 * 60, False),
        (6 * 60, 7 * 60, 22 * 60, False),
        (0, 0, 0, True),
        (17 * 60, 7 * 60, 7 * 60, True),
    ],
)
def test_in_window(minute: int, start: int, end: int, expected: bool) -> None:
    assert in_window(minute, start, end) is expected


def test_cet_date() -> None:
    assert cet_date(utc(2026, 11, 14, 22, 59)) == date(2026, 11, 14)
    assert cet_date(utc(2026, 11, 14, 23, 0)) == date(2026, 11, 15)  # CET = UTC+1
    assert cet_date(utc(2026, 7, 14, 21, 59)) == date(2026, 7, 14)
    assert cet_date(utc(2026, 7, 14, 22, 0)) == date(2026, 7, 15)  # CEST = UTC+2


def test_next_local_hour() -> None:
    assert next_local_hour(utc(2026, 11, 14, 10, 20), STHLM) == utc(2026, 11, 14, 11)
    assert next_local_hour(utc(2026, 11, 14, 10), STHLM) == utc(2026, 11, 14, 11)
    assert next_local_hour(utc(2026, 3, 29, 0, 30), STHLM) == utc(2026, 3, 29, 1)  # 01:30 -> 03:00 local
    assert next_local_hour(utc(2026, 10, 25, 0, 30), STHLM) == utc(2026, 10, 25, 1)  # 02:30 -> 2nd 02:00
    assert next_local_hour(utc(2026, 1, 1, 10, 10), "Asia/Kolkata") == utc(2026, 1, 1, 10, 30)


def test_slot_constant_shared() -> None:
    assert defaults.SLOT_S == SLOT_S == 900


def test_align_down_and_slots() -> None:
    t = utc(2026, 11, 14, 10, 7, 30)
    assert align_down(t) == utc(2026, 11, 14, 10)
    assert align_down(t, 3600) == utc(2026, 11, 14, 10)
    assert slots(100, 3, 10) == [100, 110, 120]


def test_resample_hourly_to_quarters_holds() -> None:
    t0 = utc(2026, 11, 14)
    pts = [RawPrice(t0, t0 + 3600, 1.0), RawPrice(t0 + 3600, t0 + 7200, 2.0)]
    assert resample(pts, t0, 8, SLOT_S) == [1.0] * 4 + [2.0] * 4


def test_resample_5min_to_quarters_time_weighted() -> None:
    t0 = utc(2026, 11, 14)
    pts = [RawPrice(t0 + i * 300, t0 + (i + 1) * 300, float(i)) for i in range(6)]
    assert resample(pts, t0, 2, SLOT_S) == pytest.approx([1.0, 4.0])


def test_resample_partial_gap_nan_and_offsets() -> None:
    t0 = utc(2026, 11, 14)
    pts = [
        RawPrice(t0 - 600, t0 + 300, 3.0),  # starts before the grid; covers 5 min of slot 0
        RawPrice(t0 + 300, t0 + 900, 6.0),
        RawPrice(t0 + 1800, t0 + 2700, math.nan),  # unknown value is ignored
        RawPrice(t0 + 2700, t0 + 2700, 9.0),  # empty interval is ignored
    ]
    out = resample(pts, t0, 4, SLOT_S)
    assert out[0] == pytest.approx((3.0 * 300 + 6.0 * 600) / 900)
    assert all(math.isnan(v) for v in out[1:])


def test_resample_on_dst_day() -> None:
    start, end = day_bounds(date(2026, 10, 25), STHLM)
    pts = [RawPrice(t, t + 3600, float(i)) for i, t in enumerate(range(start, end, 3600))]
    assert len(pts) == 25
    out = resample(pts, start, (end - start) // SLOT_S, SLOT_S)
    assert len(out) == 100
    assert out[::4] == [float(i) for i in range(25)]


def test_interp_linear() -> None:
    assert interp_linear([0, 10], [0.0, 10.0], [-5, 0, 5, 10, 20]) == [0.0, 0.0, 5.0, 10.0, 10.0]
    assert interp_linear([10, 0, 5], [10.0, 0.0, math.nan], [5]) == [5.0]  # unsorted, NaN skipped
    assert all(math.isnan(v) for v in interp_linear([0, 1], [math.nan, math.nan], [0, 1]))

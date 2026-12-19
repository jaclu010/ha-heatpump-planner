"""Comfort schedule: quiet night windows, workday/weekend ends, early start, fallbacks, ramp, setback."""

from __future__ import annotations

import itertools
from dataclasses import replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heatpump_planner.core.comfort import (
    ComfortSettings,
    build_schedule,
    quiet_now,
    sanitize,
)

TZ = "Europe/Stockholm"
SAMPLE = ComfortSettings(
    day_target=20.0, band_below=0.3, band_above=1.0, comfort_min=18.5, quiet_enabled=True,
    quiet_start_min=22 * 60, quiet_end_weekday_min=6 * 60 + 30, quiet_end_weekend_min=8 * 60,
    quiet_setback=1.5, quiet_floor=19.0, morning_ramp_h=1.0, early_start_earliest_min=18 * 60,
)  # fmt: skip


def local(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(TZ)).timestamp())


def mon_fri(ts: int) -> bool:
    return datetime.fromtimestamp(ts, ZoneInfo(TZ)).weekday() < 5


def quiet_map(start: int, hours: float, s: ComfortSettings = SAMPLE, workday=mon_fri, early: bool = False):
    n = int(hours * 4)
    sch = build_schedule(start, n, TZ, s, early, workday)
    return {start + i * 900: sch.quiet[i] for i in range(n)}, sch


def test_weekday_night_22_to_0630() -> None:
    assert date(2026, 11, 17).weekday() == 1  # Tuesday
    q, _ = quiet_map(local(2026, 11, 17, 21), 10)
    assert not q[local(2026, 11, 17, 21, 45)]
    assert q[local(2026, 11, 17, 22)]
    assert q[local(2026, 11, 18, 6, 15)]
    assert not q[local(2026, 11, 18, 6, 30)]


def test_weekend_end_08_and_friday_night() -> None:
    q, _ = quiet_map(local(2026, 11, 20, 22), 11)  # Friday night -> Saturday morning
    assert q[local(2026, 11, 21, 7, 45)]
    assert not q[local(2026, 11, 21, 8)]
    q, _ = quiet_map(local(2026, 11, 22, 22), 10)  # Sunday night -> Monday (workday) morning
    assert q[local(2026, 11, 23, 6, 15)]
    assert not q[local(2026, 11, 23, 6, 30)]


def test_workday_entity_overrides_weekday() -> None:
    holiday = date(2026, 11, 18)

    def workday(ts: int) -> bool:
        return mon_fri(ts) and datetime.fromtimestamp(ts, ZoneInfo(TZ)).date() != holiday

    q, _ = quiet_map(local(2026, 11, 17, 22), 11, workday=workday)
    assert q[local(2026, 11, 18, 7, 45)]
    assert not q[local(2026, 11, 18, 8)]


def test_early_start_after_earliest() -> None:
    off = replace(SAMPLE, quiet_enabled=False)
    q, _ = quiet_map(local(2026, 11, 17, 20), 11, s=off, early=True)
    assert q[local(2026, 11, 17, 20)] and q[local(2026, 11, 18, 6, 15)]
    assert not q[local(2026, 11, 18, 6, 30)]
    q, _ = quiet_map(local(2026, 11, 17, 17), 3, s=off, early=True)  # before 18:00: not yet
    assert not any(q.values())
    assert quiet_now(local(2026, 11, 17, 20, 5), TZ, off, True, mon_fri)
    assert not quiet_now(local(2026, 11, 17, 20, 5), TZ, off, False, mon_fri)


def test_time_fallbacks() -> None:
    bad = replace(
        SAMPLE, quiet_start_min=15 * 60, quiet_end_weekday_min=13 * 60, quiet_end_weekend_min=12 * 60 + 30
    )
    fixed, notes = sanitize(bad)
    assert fixed.quiet_start_min == 22 * 60
    assert fixed.quiet_end_weekday_min == 6 * 60 and fixed.quiet_end_weekend_min == 6 * 60
    assert set(notes) == {"quiet_start_fallback", "quiet_end_weekday_fallback", "quiet_end_weekend_fallback"}
    assert sanitize(SAMPLE) == (SAMPLE, ())
    q, _ = quiet_map(local(2026, 11, 17, 21), 10, s=bad)
    assert not q[local(2026, 11, 17, 21, 45)] and q[local(2026, 11, 17, 22)] and not q[local(2026, 11, 18, 6)]


def test_values_setback_limited_by_floor_and_ramp() -> None:
    start = local(2026, 11, 18, 5, 30)
    _, sch = quiet_map(start, 4)
    night = 0
    assert sch.quiet[night]
    assert sch.target[night] == pytest.approx(19.3)  # max(19.0 + 0.3, 20 − 1.5)
    assert sch.lower[night] == pytest.approx(19.0)
    assert sch.floor[night] == pytest.approx(18.5)  # min(18.5, 19.0 − 0.5)
    assert sch.upper[night] == pytest.approx(21.0)
    ramp = [i for i, r in enumerate(sch.ramp) if r]
    assert ramp == [4, 5, 6, 7]  # 06:30–07:30
    targets = [sch.target[i] for i in range(3, 9)]
    lowers = [sch.lower[i] for i in range(3, 9)]
    assert all(b > a for a, b in itertools.pairwise(targets))
    assert all(b > a for a, b in itertools.pairwise(lowers))
    assert sch.target[8] == pytest.approx(20.0) and sch.lower[8] == pytest.approx(19.7)
    assert sch.floor[4] == pytest.approx(18.5)


def test_ramp_seen_from_inside_the_ramp() -> None:
    _, sch = quiet_map(local(2026, 11, 18, 7), 2)
    assert sch.ramp[0] and sch.ramp[1] and not sch.ramp[2]
    assert 19.3 < sch.target[0] < 20.0


def test_quiet_disabled_day_values() -> None:
    _, sch = quiet_map(local(2026, 11, 17, 22), 9, s=replace(SAMPLE, quiet_enabled=False))
    assert not any(sch.quiet) and not any(sch.ramp)
    assert set(sch.target) == {20.0} and sch.lower == pytest.approx((19.7,) * len(sch.lower))


def test_dst_day_slot_count() -> None:
    start = local(2026, 10, 25, 0)
    n = (local(2026, 10, 26, 0) - start) // 900
    assert n == 100
    _, sch = quiet_map(start, n / 4)
    assert len(sch.quiet) == 100
    assert sch.quiet[0] and not sch.quiet[n - 1 - 8]  # 21:45 local on the 25-h day


# --- v0.4.5: night settings and quiet night are separate switches -------------------------------------------


def test_warmer_night_with_a_negative_setback() -> None:
    warm = replace(SAMPLE, quiet_setback=-1.0)
    _, sch = quiet_map(local(2026, 11, 18, 3), 6, s=warm)
    assert sch.target[0] == pytest.approx(21.0)  # 20 − (−1)
    assert sch.lower[0] == pytest.approx(20.7)  # the band moves up with the target ...
    assert sch.upper[0] == pytest.approx(22.0)  # ... and so does the upper limit
    assert sch.floor[0] == pytest.approx(18.5)
    day = [i for i, (q, r) in enumerate(zip(sch.night, sch.ramp, strict=True)) if not q and not r]
    assert sch.target[day[0]] == pytest.approx(20.0) and sch.upper[day[0]] == pytest.approx(21.0)
    ramp = [i for i, r in enumerate(sch.ramp) if r]
    assert ramp and all(20.0 < sch.target[i] < 21.0 for i in ramp)  # down to the day target


def test_night_settings_without_the_quiet_night() -> None:
    s = replace(SAMPLE, quiet_enabled=False, night_enabled=True)
    _, sch = quiet_map(local(2026, 11, 17, 21), 12, s=s)
    assert any(sch.night) and not any(sch.quiet)  # setback, but boosting allowed
    i = sch.night.index(True)
    assert sch.target[i] == pytest.approx(19.3)


def test_quiet_night_without_the_night_settings() -> None:
    s = replace(SAMPLE, quiet_enabled=True, night_enabled=False)
    _, sch = quiet_map(local(2026, 11, 17, 21), 12, s=s)
    assert any(sch.quiet) and not any(sch.night) and not any(sch.ramp)
    assert set(sch.target) == {20.0}  # the day target all night, without boosting


def test_early_start_starts_both() -> None:
    s = replace(SAMPLE, quiet_enabled=False, night_enabled=False)
    _, sch = quiet_map(local(2026, 11, 17, 19), 1, s=s, early=True)
    assert sch.quiet[0] and sch.night[0]


def test_v044_settings_keep_one_switch_for_both() -> None:
    _, sch = quiet_map(local(2026, 11, 17, 21), 12)  # night_enabled None: as quiet_enabled
    assert sch.night == sch.quiet and any(sch.night)

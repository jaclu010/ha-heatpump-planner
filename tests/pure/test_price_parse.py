"""core.price_parse: every supported price-list format on synthetic fixtures."""

from __future__ import annotations

import itertools
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heatpump_planner.core.price_parse import (
    PriceListSpec,
    describe,
    detect,
    parse,
    to_epoch,
)
from tests.fixtures import load_json

TZ = "Europe/Stockholm"
STO = ZoneInfo(TZ)
MIDNIGHT = int(datetime(2026, 11, 14, tzinfo=STO).timestamp())
NOW = MIDNIGHT + 12 * 3600  # 12:00 local
AUTO = PriceListSpec(None, None, None, None, "auto", "total")


def _contiguous(points) -> bool:
    return all(a.end == b.start and b.end - b.start == 900 for a, b in itertools.pairwise(points))


def test_template_price_list() -> None:
    attrs = load_json("price/template_price_list.json")
    assert detect(attrs) == ("prices", "start", "total")
    res = parse(attrs, AUTO, attrs["unit_of_measurement"], TZ, NOW)
    assert res.warnings == []
    assert (res.resolution_s, res.scale) == (900, 1.0)
    assert res.points[0].start == NOW - 3600  # slots ended more than 1 h ago are dropped
    assert res.points[-1].end == MIDNIGHT + 2 * 86400
    assert _contiguous(res.points)
    by_start = {p.start: p.value for p in res.points}
    assert by_start[NOW] == attrs["prices"][48]["total"]


def test_core_nordpool_service_response_per_mwh() -> None:
    resp = load_json("price/core_nordpool_service.json")
    assert detect(resp) == ("SE3", "start", "price")
    spec = PriceListSpec("SE3", None, None, None, "per_mwh", "spot")
    res = parse(resp, spec, None, TZ, NOW)
    assert res.scale == 0.001
    assert res.points[-1].end == MIDNIGHT + 86400
    assert res.points[0].value == pytest.approx(resp["SE3"][44]["price"] / 1000)


def test_core_nordpool_response_auto_guesses_mwh() -> None:
    res = parse(load_json("price/core_nordpool_service.json"), AUTO, None, TZ, NOW)
    assert res.warnings == ["assumed_mwh"]
    assert res.scale == 0.001


def test_hacs_nordpool_datetimes_cents_and_hourly() -> None:
    attrs = load_json("price/hacs_nordpool.json")
    for name in ("raw_today", "raw_tomorrow"):
        for row in attrs[name]:
            row["start"] = datetime.fromisoformat(row["start"])
            row["end"] = datetime.fromisoformat(row["end"])
    assert detect(attrs) == ("raw_today", "start", "value")
    res = parse(attrs, AUTO, attrs["unit_of_measurement"], TZ, NOW)
    assert res.scale == 0.01
    assert res.resolution_s == 3600
    assert res.points[-1].end == MIDNIGHT + 2 * 86400  # raw_tomorrow joined
    hour12 = [p.value for p in res.points if NOW <= p.start < NOW + 3600]
    assert hour12 == [pytest.approx(attrs["raw_today"][12]["value"] / 100)] * 4  # hourly held over 4 quarters


def test_hacs_nordpool_none_value_dropped_without_gap_cut() -> None:
    attrs = load_json("price/hacs_nordpool.json")
    res = parse(attrs, AUTO, None, TZ, MIDNIGHT)  # the 05:00 value is None
    assert res.points[-1].end == MIDNIGHT + 5 * 3600  # stops at the first gap


def test_tibber_start_time_milliseconds() -> None:
    attrs = load_json("price/tibber.json")
    assert detect(attrs) == ("prices", "start_time", "price")
    res = parse(attrs, AUTO, "SEK/kWh", TZ, NOW)
    assert res.resolution_s == 900
    assert res.points[-1].end == MIDNIGHT + 86400


def test_energidataservice_hour_key_and_forecast() -> None:
    attrs = load_json("price/energidataservice.json")
    assert detect(attrs) == ("raw_today", "hour", "price")
    res = parse(attrs, AUTO, attrs["unit_of_measurement"], TZ, NOW)
    assert res.points[-1].end == MIDNIGHT + 2 * 86400
    assert res.forecast[0].start == MIDNIGHT + 2 * 86400
    assert res.forecast[-1].end == MIDNIGHT + 3 * 86400
    assert res.forecast[0].value == pytest.approx(2.5)


def test_entsoe_space_separated_times() -> None:
    attrs = load_json("price/entsoe.json")
    assert detect(attrs) == ("prices_today", "time", "price")
    res = parse(attrs, AUTO, attrs["unit_of_measurement"], TZ, NOW)
    assert res.points[-1].end == MIDNIGHT + 2 * 86400
    assert [p.value for p in res.points if NOW <= p.start < NOW + 3600] == [pytest.approx(0.22)] * 4


def test_octopus_rates_half_hourly() -> None:
    attrs = load_json("price/octopus.json")
    assert detect(attrs) == ("rates", "start", "value_inc_vat")
    res = parse(attrs, PriceListSpec(None, None, None, None, "per_kwh", "total"), None, TZ, MIDNIGHT)
    assert res.resolution_s == 1800
    assert len(res.points) == 96
    assert res.points[0].value == res.points[1].value == pytest.approx(0.25)


@pytest.mark.parametrize(("name", "step", "n_points"), [("plain_24", 3600, 96), ("plain_96", 900, 96)])
def test_plain_number_lists(name: str, step: int, n_points: int) -> None:
    """24 hourly values become 96 quarters."""
    attrs = load_json(f"price/{name}.json")
    assert detect(attrs) == ("today", None, None)
    res = parse(attrs, AUTO, attrs["unit_of_measurement"], TZ, MIDNIGHT)
    assert res.resolution_s == step
    assert res.points[0].start == MIDNIGHT
    assert len(res.points) == n_points


def test_configured_keys_win() -> None:
    attrs = load_json("price/template_price_list.json")
    spec = PriceListSpec("prices", "start", "end", "supplier", "auto", "spot")
    res = parse(attrs, spec, None, TZ, NOW)
    assert res.points[4].value == pytest.approx(attrs["prices"][48]["supplier"])


@pytest.mark.parametrize(
    ("unit", "attrs_extra", "scale"),
    [
        ("SEK/MWh", {}, 0.001),
        ("EUR/Wh", {}, 1000.0),
        ("öre/kWh", {}, 0.01),
        ("c/kWh", {}, 0.01),
        ("ct/kWh", {}, 0.01),
        ("p/kWh", {}, 0.01),
        ("GBP/kWh", {}, 1.0),
        (None, {"unit": "MWh"}, 0.001),
        (None, {"use_cent": True}, 0.01),
        (None, {}, 1.0),
    ],
)
def test_unit_detection(unit, attrs_extra, scale) -> None:
    attrs = {"prices": [{"start": MIDNIGHT + 900 * i, "value": 1.5} for i in range(8)], **attrs_extra}
    res = parse(attrs, AUTO, unit, TZ, MIDNIGHT)
    assert res.scale == scale
    assert res.points[0].value == pytest.approx(1.5 * scale)


def test_duplicates_and_unsorted_and_epoch_ms() -> None:
    rows = [{"start": (MIDNIGHT + 3600 * i) * 1000, "price": float(i)} for i in (2, 0, 1, 1, 3)]
    res = parse({"data": rows}, AUTO, "SEK/kWh", TZ, MIDNIGHT)
    assert [p.value for p in res.points[::4]] == [0.0, 1.0, 2.0, 3.0]
    assert res.points[-1].end == MIDNIGHT + 4 * 3600


def test_gap_stops_the_list() -> None:
    rows = [{"start": MIDNIGHT + 3600 * i, "price": 1.0} for i in (0, 1, 2, 5, 6)]
    res = parse({"prices": rows}, AUTO, "SEK/kWh", TZ, MIDNIGHT)
    assert res.points[-1].end == MIDNIGHT + 3 * 3600


def test_naive_times_are_local_and_bad_values_dropped() -> None:
    rows = [
        {"start": "2026-11-14T00:00:00", "total": 1.0},
        {"start": "2026-11-14 01:00:00", "total": "2.0"},
        {"start": "2026-11-14T02:00:00", "total": float("nan")},
        {"start": "not a time", "total": 3.0},
    ]
    res = parse({"prices": rows}, AUTO, "SEK/kWh", TZ, MIDNIGHT)
    assert res.points[0].start == MIDNIGHT
    assert res.points[-1].end == MIDNIGHT + 2 * 3600
    assert res.points[-1].value == 2.0


def test_naive_times_on_fall_back_day_take_the_repeated_hour() -> None:
    hours = [0, 1, 2, 2, *range(3, 24)]  # 25 local hours on 2026-10-25
    rows = [{"start": f"2026-10-25T{h:02d}:00:00", "price": float(i)} for i, h in enumerate(hours)]
    day = int(datetime(2026, 10, 25, tzinfo=STO).timestamp())
    res = parse({"prices": rows}, AUTO, "SEK/kWh", TZ, day)
    assert len(res.points) == 100 and _contiguous(res.points)
    assert res.points[-1].end == day + 25 * 3600
    assert [p.value for p in res.points[8:16:4]] == [2.0, 3.0]  # 02:00 CEST, then 02:00 CET


def test_finer_data_time_weighted() -> None:
    rows = [{"start": MIDNIGHT + 300 * i, "price": float(i % 3)} for i in range(6)]  # 5-min data
    res = parse({"prices": rows}, AUTO, "SEK/kWh", TZ, MIDNIGHT)
    assert [p.value for p in res.points] == [pytest.approx(1.0), pytest.approx(1.0)]


def test_nothing_found() -> None:
    attrs = {"friendly_name": "x", "today": [{"a": 1}]}
    assert detect(attrs) == (None, None, None)
    res = parse(attrs, AUTO, None, TZ, NOW)
    assert (res.points, res.warnings) == ([], ["no_list"])
    assert describe(attrs) == "no price list found; attributes: friendly_name, today"


def test_all_in_the_past() -> None:
    res = parse(load_json("price/template_price_list.json"), AUTO, None, TZ, MIDNIGHT + 3 * 86400)
    assert res.points == []
    assert "no_current_prices" in res.warnings


def test_describe_found() -> None:
    text = describe(load_json("price/tibber.json"))
    assert text.startswith("'prices': 96 items; start key 'start_time', value key 'price'")
    assert describe(load_json("price/plain_24.json")) == "'today': 24 plain numbers"


def test_to_epoch_forms() -> None:
    ref = int(datetime(2026, 11, 14, 1, tzinfo=STO).timestamp())
    assert to_epoch("2026-11-14T00:00:00Z", TZ) == ref
    assert to_epoch("2026-11-14 01:00:00.000+01:00", TZ) == ref
    assert to_epoch(ref * 1000, TZ) == ref
    assert to_epoch(float(ref), TZ) == ref
    assert to_epoch(datetime(2026, 11, 14, 1), TZ) == ref  # noqa: DTZ001 -- a naive time is read as local
    assert to_epoch(True, TZ) is None

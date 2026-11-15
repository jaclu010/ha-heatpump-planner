"""core.nordpool_parse: DayAheadPrices payloads (synthetic fixtures)."""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.heatpump_planner.core.nordpool_parse import dayahead_url, parse_dayahead
from tests.fixtures import load_json


def test_url() -> None:
    assert dayahead_url(date(2026, 11, 15), "SE3", "SEK") == (
        "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
        "?date=2026-11-15&market=DayAhead&deliveryArea=SE3&currency=SEK"
    )


def test_15min_day() -> None:
    res = parse_dayahead(load_json("nordpool/dayahead_se3_15min.json"), "SE3")
    assert len(res.entries) == 96
    assert res.resolution_s == 900
    assert res.warnings == []
    assert res.final is False  # Preliminary
    first = res.entries[0]
    assert first.start == 1794697200  # 2026-11-14T23:00Z
    assert first.end - first.start == 900
    assert first.value == pytest.approx(0.4)  # 400 /MWh -> 0.4 /kWh
    assert all(a.end == b.start for a, b in zip(res.entries, res.entries[1:], strict=False))


def test_negative_price() -> None:
    res = parse_dayahead(load_json("nordpool/dayahead_se3_15min.json"), "SE3")
    assert res.entries[3].value == pytest.approx(-0.0125)


def test_60min_day_final() -> None:
    res = parse_dayahead(load_json("nordpool/dayahead_se3_60min.json"), "SE3")
    assert (len(res.entries), res.resolution_s, res.final, res.warnings) == (24, 3600, True, [])


def test_dst_day_100_entries() -> None:
    res = parse_dayahead(load_json("nordpool/dayahead_se3_dst.json"), "SE3")
    assert len(res.entries) == 100
    assert res.warnings == []
    assert res.entries[-1].end - res.entries[0].start == 25 * 3600


def test_count_mismatch_warns() -> None:
    payload = load_json("nordpool/dayahead_se3_15min.json")
    del payload["multiAreaEntries"][10:20]
    res = parse_dayahead(payload, "SE3")
    assert res.warnings == ["count_mismatch:86"]


def test_other_area_null_values_skipped() -> None:
    res = parse_dayahead(load_json("nordpool/dayahead_se3_15min.json"), "SE4")
    assert res.entries == []
    assert res.resolution_s == 0
    assert res.final is False  # SE4 has no Final state in the payload


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("multiAreaEntries"),
        lambda p: p["multiAreaEntries"][0].pop("deliveryEnd"),
        lambda p: p["multiAreaEntries"][0].update(deliveryStart="yesterday"),
        lambda p: p["multiAreaEntries"][0].update(deliveryEnd="2026-11-14T23:05:00Z"),  # mixed resolution
        lambda p: p.update(areaStates=[{"state": "Final"}]),
    ],
)
def test_schema_drift_raises(mutate) -> None:
    payload = load_json("nordpool/dayahead_se3_15min.json")
    mutate(payload)
    with pytest.raises(ValueError):
        parse_dayahead(payload, "SE3")


def test_unsupported_resolution() -> None:
    payload = load_json("nordpool/dayahead_se3_60min.json")
    for item in payload["multiAreaEntries"]:
        item["deliveryEnd"] = item["deliveryStart"].replace(":00:00Z", ":30:00Z")
    with pytest.raises(ValueError, match="resolution"):
        parse_dayahead(payload, "SE3")

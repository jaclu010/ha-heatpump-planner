"""core.price_model: composition, grid rules, history, horizon fill, merge, p_ref, grid-fee check."""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.heatpump_planner.core.price_model import (
    ALL_MONTHS,
    ALL_WEEKDAYS,
    GridFeeCheck,
    GridFeeRule,
    PriceHistory,
    PriceModel,
    build_series,
    compose_total,
    grid_entity_expected,
    grid_fee,
    p_ref,
    preset_rules,
    source_disagreement,
    to_total,
)
from custom_components.heatpump_planner.core.types import RawPrice

TZ = "Europe/Stockholm"
STO = ZoneInfo(TZ)
DAY = 86400
MIDNIGHT = int(datetime(2026, 11, 16, tzinfo=STO).timestamp())  # a Monday
WINTER = frozenset({11, 12, 1, 2, 3})


def sample_model(**changes) -> PriceModel:
    base = {
        "vat_pct": 25.0,
        "markup_pct": 0.0,
        "markup_fixed": 0.05,
        "energy_tax": 0.45,
        "other_adders": 0.0,
        "grid_fee_default": 0.0,
        "grid_fee_rules": preset_rules(0.20, 0.10, 7 * 60, 22 * 60, WINTER, 1.5),
        "vat_on_negative_spot": True,
    }
    return PriceModel(**{**base, **changes})


def local(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=STO).timestamp())


def test_reference_composition() -> None:
    # (1.0 spot + 0.05 markup) × 1.25 VAT + 0.45 energy tax + 0.15 winter-night grid fee
    assert compose_total(1.0, local(2026, 11, 14, 0), TZ, sample_model()) == pytest.approx(1.9125)


@pytest.mark.parametrize(
    ("ts", "fee"),
    [
        (local(2026, 11, 14, 6, 59), 0.15),  # winter night
        (local(2026, 11, 14, 7, 0), 0.30),  # winter day
        (local(2026, 11, 14, 21, 59), 0.30),
        (local(2026, 11, 14, 22, 0), 0.15),  # window crosses midnight
        (local(2026, 7, 1, 12, 0), 0.20),  # summer day
        (local(2026, 7, 1, 2, 0), 0.10),  # summer night
    ],
)
def test_preset_grid_fee(ts: int, fee: float) -> None:
    assert grid_fee(ts, TZ, sample_model()) == pytest.approx(fee)


def test_preset_rule_count_and_empty_winter() -> None:
    assert len(preset_rules(0.2, 0.1, 420, 1320, WINTER, 2.0)) == 4
    rules = preset_rules(0.2, 0.1, 420, 1320, frozenset(), 2.0)
    assert len(rules) == 2
    assert rules[0].months == ALL_MONTHS


def test_first_matching_rule_wins_and_default() -> None:
    weekday_peak = GridFeeRule(frozenset({11}), frozenset(range(5)), 17 * 60, 21 * 60, 1.0)
    any_evening = GridFeeRule(ALL_MONTHS, ALL_WEEKDAYS, 17 * 60, 21 * 60, 0.5)
    m = sample_model(grid_fee_rules=(weekday_peak, any_evening), grid_fee_default=0.1)
    assert grid_fee(local(2026, 11, 16, 18), TZ, m) == 1.0  # Monday
    assert grid_fee(local(2026, 11, 15, 18), TZ, m) == 0.5  # Sunday
    assert grid_fee(local(2026, 11, 16, 12), TZ, m) == 0.1


def test_negative_spot_vat() -> None:
    ts = local(2026, 11, 14, 0)
    with_vat = compose_total(-0.5, ts, TZ, sample_model())
    without = compose_total(-0.5, ts, TZ, sample_model(vat_on_negative_spot=False))
    assert with_vat == pytest.approx((-0.5 + 0.05) * 1.25 + 0.60)
    assert without == pytest.approx((-0.5 + 0.05) + 0.60)
    assert compose_total(0.0, ts, TZ, sample_model(markup_pct=10.0, markup_fixed=0.0)) == pytest.approx(0.60)


def test_total_kind_adds_only_grid_fee() -> None:
    ts = local(2026, 11, 14, 0)
    assert to_total(1.0, "total", ts, TZ, sample_model()) == pytest.approx(1.15)
    assert to_total(1.0, "total", ts, TZ, sample_model(grid_fee_rules=())) == 1.0
    assert to_total(1.0, "spot", ts, TZ, None) == 1.0


@pytest.mark.parametrize(("includes_tax", "mismatch"), [(True, False), (False, True)])
def test_grid_fee_entity_check(includes_tax: bool, mismatch: bool) -> None:
    """A grid sensor that includes the energy tax reads 0.60 at night / 0.75 by day in winter."""
    m, check, raised = sample_model(), GridFeeCheck(), []
    for h in range(4 * 24):
        ts = MIDNIGHT + h * 3600
        entity = 0.75 if 7 <= (h % 24) < 22 else 0.60
        raised.append(check.observe(ts, entity, grid_entity_expected(ts, TZ, m, includes_tax)))
    assert any(raised) is mismatch
    if mismatch:
        assert raised.index(True) == 72  # 3 days after the first mismatch
        assert check.checks >= 48


def _series_points(start: int, hours: float, value_of) -> list[RawPrice]:
    return [RawPrice(start + i * 900, start + (i + 1) * 900, value_of(i)) for i in range(int(hours * 4))]


def test_merge_primary_fallback_estimate() -> None:
    primary = _series_points(MIDNIGHT, 8, lambda i: 1.0)
    fallback = _series_points(MIDNIGHT, 24, lambda i: 2.0)
    s = build_series(primary, fallback, "total", "total", None, TZ, MIDNIGHT, PriceHistory(), 36, "SEK",
                     lambda ts: True)  # fmt: skip
    assert len(s.total) == 144
    assert s.source[:32] == ("primary",) * 32
    assert s.source[32:96] == ("fallback",) * 64
    assert s.source[96:] == ("estimate",) * 48
    assert s.estimated == tuple(src == "estimate" for src in s.source)
    assert s.total[0] == 1.0 and s.total[40] == 2.0
    assert s.known_until == MIDNIGHT + DAY
    assert all(math.isnan(v) for v in s.spot)


def test_spot_parts_compose_and_keep_spot() -> None:
    ts = MIDNIGHT + 15 * 60  # 00:15 local, winter night
    s = build_series(_series_points(MIDNIGHT, 1, lambda i: 1.0), [], "spot", "total", sample_model(), TZ,
                     ts, PriceHistory(), 12, "SEK", lambda t: True)  # fmt: skip
    assert s.start == ts
    assert s.total[0] == pytest.approx(1.9125)
    assert s.spot[0] == pytest.approx(1.0)


def test_fill_repeats_last_day_without_history() -> None:
    primary = _series_points(MIDNIGHT, 24, lambda i: 1.0 + i / 100)
    s = build_series(
        primary, [], "total", "total", None, TZ, MIDNIGHT, PriceHistory(), 36, "SEK", lambda t: True
    )
    assert s.total[:96] == pytest.approx([1.0 + i / 100 for i in range(96)])  # known values untouched
    assert s.total[96:] == pytest.approx(s.total[:48])


def test_fill_profile_with_shrinkage() -> None:
    history = PriceHistory()
    for d in range(14, 0, -1):
        history.add(MIDNIGHT - d * DAY, [1.0 + q / 100 for q in range(96)])
    primary = _series_points(MIDNIGHT, 24, lambda i: 1.0 + i / 100 + 0.4)
    s = build_series(primary, [], "total", "total", None, TZ, MIDNIGHT, history, 36, "SEK", lambda t: True)
    assert s.total[:96] == pytest.approx([1.4 + i / 100 for i in range(96)])
    assert s.total[96:] == pytest.approx([1.0 + q / 100 + 0.2 for q in range(48)])
    assert all(s.estimated[96:]) and not any(s.estimated[:96])


def test_forecast_beats_profile_in_estimate_slots() -> None:
    primary = _series_points(MIDNIGHT, 24, lambda i: 1.0)
    forecast = _series_points(MIDNIGHT + DAY, 6, lambda i: 3.0)
    s = build_series(primary, [], "total", "total", None, TZ, MIDNIGHT, PriceHistory(), 36, "SEK",
                     lambda t: True, forecast, "total")  # fmt: skip
    assert s.total[96:120] == (3.0,) * 24
    assert s.total[120:] == (1.0,) * 24
    assert s.source[96] == "estimate"


def test_no_prices_gives_empty_series() -> None:
    s = build_series(
        [], [], "spot", "total", None, TZ, MIDNIGHT + 100, PriceHistory(), 36, "SEK", lambda t: True
    )
    assert (s.total, s.known_until, s.start) == ((), MIDNIGHT, MIDNIGHT)


def test_build_series_records_history() -> None:
    history = PriceHistory()
    build_series(_series_points(MIDNIGHT, 2, lambda i: 1.5), [], "total", "total", None, TZ, MIDNIGHT, history,
                 12, "SEK", lambda t: True)  # fmt: skip
    assert history.value_at(MIDNIGHT + 3600) == 1.5
    assert history.value_at(MIDNIGHT + 3 * 3600) is None


def test_history_profile_by_day_type_and_retention() -> None:
    history = PriceHistory()
    for d in range(40):
        day = MIDNIGHT - (40 - d) * DAY  # ends with Sunday 15 Nov
        weekday = datetime.fromtimestamp(day, STO).weekday()
        history.add(day, [{5: 2.0, 6: 3.0}.get(weekday, 1.0)] * 96)
    assert history.days() == pytest.approx(35, abs=0.1)  # 35 days kept relative to the newest slot
    assert history.profile_value(MIDNIGHT + 3600, TZ, True) == 1.0
    assert history.profile_value(MIDNIGHT + 5 * DAY + 3600, TZ, False) == 2.0  # Saturday
    assert history.profile_value(MIDNIGHT + 3600, TZ, False) == 3.0  # Monday holiday -> Sunday type
    restored = PriceHistory.from_dict(history.to_dict())
    assert restored.to_dict() == history.to_dict()


def test_p_ref() -> None:
    history = PriceHistory()
    history.add(MIDNIGHT - 7 * DAY, [1.0] * 96 * 7)
    assert p_ref(history, MIDNIGHT, []) == 1.0
    negative = PriceHistory()
    negative.add(MIDNIGHT - 7 * DAY, [-0.5] * 96 * 7)
    assert p_ref(negative, MIDNIGHT, []) == pytest.approx(0.05)  # floored
    skewed = PriceHistory()
    skewed.add(MIDNIGHT - 7 * DAY, [0.1] * 96 * 6 + [10.0] * 96)
    assert p_ref(skewed, MIDNIGHT, []) == pytest.approx(0.5 * (0.6 + 10.0) / 7)
    assert p_ref(PriceHistory(), MIDNIGHT, [1.0, 3.0, float("nan"), 2.0]) == 2.0
    assert p_ref(PriceHistory(), MIDNIGHT, []) == 1.0


def test_source_disagreement() -> None:
    p = _series_points(MIDNIGHT, 4, lambda i: 1.0)
    f = _series_points(MIDNIGHT + 3600, 4, lambda i: 1.05)
    assert source_disagreement(p, f, "total", "total", None, TZ, MIDNIGHT, 12) == pytest.approx(0.05)
    assert source_disagreement(p, [], "total", "total", None, TZ, MIDNIGHT, 12) is None

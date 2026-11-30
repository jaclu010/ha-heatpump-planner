"""Economics ledger: slot pricing, flat cost and shifting gain, thirds, gaps, day/month rolls, DST, restore."""

from __future__ import annotations

import json
from datetime import date

import pytest

from custom_components.heatpump_planner.core.economics import (
    EconomicsLedger,
    aggregate,
    day_slots,
    shares,
    third_of,
)
from custom_components.heatpump_planner.core.timegrid import local_midnight
from custom_components.heatpump_planner.core.types import SLOT_S

TZ = "Europe/Stockholm"
DAY = date(2026, 11, 30)
D0 = local_midnight(DAY, TZ)


def _prices(start: int, n: int, fn) -> tuple[list[float], list[bool]]:
    return [fn(i) for i in range(n)], [False] * n


def _rows(start: int, n: int, kw, aux=0.0) -> list[dict[str, float]]:
    return [
        {"t": start + i * SLOT_S, "p_hp_kw": kw(i) if callable(kw) else kw,
         "aux_kw": aux(i) if callable(aux) else aux}
        for i in range(n)
    ]  # fmt: skip


def test_flat_load_has_zero_gain_and_exact_cost() -> None:
    totals, est = _prices(D0, 96, lambda i: 1.0 + (i % 4))  # 1,2,3,4 -> mean 2.5
    led2 = EconomicsLedger()
    led2.note_prices(D0, totals, est)
    led2.add_rows(_rows(D0, 96, 2.0), TZ, True)
    led2.add_rows(_rows(D0 + 96 * SLOT_S, 1, 2.0), TZ, True)  # first bin of the next day closes the day
    day = led2.days[-1]
    assert day["date"] == DAY.isoformat()
    assert day["kwh"] == pytest.approx(48.0)
    assert day["cost"] == pytest.approx(48.0 * 2.5)
    assert day["flat_cost"] == pytest.approx(day["cost"])
    assert day["gain"] == pytest.approx(0.0, abs=1e-9)
    assert day["missing_h"] == 0.0 and day["hours"] == 24.0


def test_shifting_to_cheap_slots_earns_gain_and_thirds() -> None:
    led = EconomicsLedger()
    # cheap night (first 32 slots 1.0), mid day 2.0, dear evening 4.0
    totals, est = _prices(D0, 96, lambda i: 1.0 if i < 32 else (2.0 if i < 64 else 4.0))
    led.note_prices(D0, totals, est)
    led.add_rows(
        _rows(D0, 96, lambda i: 3.0 if i < 32 else 0.0, aux=lambda i: 1.0 if i < 4 else 0.0), TZ, True
    )
    led.add_rows(_rows(D0 + 96 * SLOT_S, 1, 0.0), TZ, True)  # closes the day
    s = led.days[-1]
    # all energy in the first 32 slots
    assert s["kwh"] == pytest.approx(24.0)
    assert s["cost"] == pytest.approx(24.0)
    mean = (32 * 1.0 + 32 * 2.0 + 32 * 4.0) / 96
    assert s["mean_price"] == pytest.approx(mean)
    assert s["flat_cost"] == pytest.approx(24.0 * mean)
    assert s["gain"] == pytest.approx(24.0 * (mean - 1.0))
    assert s["gain_pct"] == pytest.approx(100 * (mean - 1.0) / mean)
    assert s["heater_kwh"] == pytest.approx(1.0) and s["heater_cost"] == pytest.approx(1.0)
    sh = shares(s)
    assert sh["cheap"] == pytest.approx(100.0) and sh["dear"] == pytest.approx(0.0)


def test_gaps_are_not_zero_energy() -> None:
    led = EconomicsLedger()
    totals, est = _prices(D0, 96, lambda i: 1.0 if i < 48 else 3.0)
    led.note_prices(D0, totals, est)
    rows = _rows(D0, 96, 2.0)
    for r in rows[48:]:
        r["p_hp_kw"] = float("nan")  # pump power unknown all afternoon (e.g. HA was down)
    led.add_rows(rows, TZ, True)
    led.add_rows(_rows(D0 + 96 * SLOT_S, 1, 2.0), TZ, True)
    day = led.days[-1]
    assert day["missing_h"] == pytest.approx(12.0)
    assert day["kwh"] == pytest.approx(24.0)
    # a flat load with the dear afternoon unmeasured: the flat price is the mean of the measured slots, so
    # the gap does not look like price shifting
    assert day["flat_cost"] == pytest.approx(24.0) and day["cost"] == pytest.approx(24.0)
    assert day["gain"] == pytest.approx(0.0, abs=1e-9)


def test_today_flat_price_uses_elapsed_slots_only() -> None:
    """At noon after a cheap morning, a flat load has no gain (the dear evening is still to come)."""
    led = EconomicsLedger()
    led.note_prices(D0, [1.0 if i < 48 else 4.0 for i in range(96)], [False] * 96)
    led.add_rows(_rows(D0, 48, 1.0), TZ, True)
    s = led.today(TZ, D0 + 48 * SLOT_S)
    assert s["gain"] == pytest.approx(0.0, abs=1e-9) and s["mean_price"] == pytest.approx(1.0)


def test_heater_missing_hours() -> None:
    led = EconomicsLedger()
    led.add_rows(_rows(D0, 4, 2.0, aux=float("nan")), TZ, True)
    assert led.today(TZ, D0 + 4 * SLOT_S)["heater_missing_h"] == pytest.approx(1.0)


def test_unknown_heater_input_counts_as_missing_heater_not_zero() -> None:
    led = EconomicsLedger()
    led.note_prices(D0, [1.0] * 4, [False] * 4)
    led.add_rows(_rows(D0, 4, 2.0, aux=float("nan")), TZ, heater_configured=True)
    s = led.today(TZ, D0 + 4 * SLOT_S)
    assert s["kwh"] == pytest.approx(2.0) and s["heater_kwh"] == 0.0
    assert led.records[D0] == (0.5, None)
    led2 = EconomicsLedger()
    led2.add_rows(_rows(D0, 1, 2.0, aux=float("nan")), TZ, heater_configured=False)
    assert led2.records[D0] == (0.5, 0.0)


def test_unpriced_energy_kept_out_of_priced_sums() -> None:
    led = EconomicsLedger()
    led.note_prices(D0, [1.0, 1.0], [False, True])  # the second slot is only an estimate
    led.add_rows(_rows(D0, 2, 4.0), TZ, True)
    s = led.today(TZ, D0 + 2 * SLOT_S)
    assert s["kwh"] == pytest.approx(2.0) and s["unpriced_kwh"] == pytest.approx(1.0)
    assert s["cost"] == pytest.approx(1.0) and s["flat_cost"] == pytest.approx(1.0)


def test_repeated_and_old_rows_ignored() -> None:
    led = EconomicsLedger()
    led.add_rows(_rows(D0, 4, 1.0), TZ, True)
    led.add_rows(_rows(D0, 4, 100.0), TZ, True)
    assert sum(e for e, _ in led.records.values()) == pytest.approx(1.0)


def test_month_rolls_and_aggregates() -> None:
    led = EconomicsLedger()
    d1 = local_midnight(date(2026, 11, 29), TZ)
    for start in (d1, D0):
        totals, est = _prices(start, 96, lambda i: 2.0)
        led.note_prices(start, totals, est)
        led.add_rows(_rows(start, 96, 1.0), TZ, True)
    dec1 = local_midnight(date(2026, 12, 1), TZ)
    led.note_prices(dec1, [3.0] * 8, [False] * 8)
    m = led.this_month(TZ, D0 + 50 * SLOT_S)
    assert m["month"] == "2026-11"
    led.add_rows(_rows(dec1, 8, 1.0), TZ, True)
    assert [d["date"] for d in led.days] == ["2026-11-29", "2026-11-30"]
    nov = aggregate("2026-11", led.days)
    assert nov["kwh"] == pytest.approx(48.0) and nov["cost"] == pytest.approx(96.0) and nov["days"] == 2
    dec = led.this_month(TZ, dec1 + 8 * SLOT_S)
    assert (
        dec["month"] == "2026-12" and dec["kwh"] == pytest.approx(2.0) and dec["cost"] == pytest.approx(6.0)
    )
    assert min(led.month_kw) >= dec1  # pump kW per slot only for the current month


@pytest.mark.parametrize(("day", "n"), [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100), (DAY, 96)])
def test_dst_days(day: date, n: int) -> None:
    slots = day_slots(day, TZ)
    assert len(slots) == n
    led = EconomicsLedger()
    led.note_prices(slots[0], [1.0] * n, [False] * n)
    led.add_rows(_rows(slots[0], n + 1, 4.0), TZ, True)  # + the first bin of the next day
    d = led.days[-1]
    assert d["date"] == day.isoformat() and d["hours"] == n / 4 and d["kwh"] == pytest.approx(n)


def test_third_of_ranks() -> None:
    prices = {i: float(p) for i, p in enumerate([5, 1, 3, 2, 4, 6])}
    th = third_of(prices, list(range(6)))
    assert th == {1: 0, 3: 0, 2: 1, 4: 1, 0: 2, 5: 2}


def test_planned_vs_realized() -> None:
    led = EconomicsLedger()
    led.note_prices(D0, [2.0] * 4, [False] * 4)
    led.note_planned(D0, 0.6)
    led.note_planned(D0, 9.9)  # recorded once: the plan at the slot start
    led.note_planned(D0 + SLOT_S, 0.4)
    led.add_rows(_rows(D0, 4, 2.0), TZ, True)
    s = led.today(TZ, D0 + 4 * SLOT_S)
    assert s["planned_kwh"] == pytest.approx(1.0) and s["realized_kwh"] == pytest.approx(1.0)
    assert s["planned_cost"] == pytest.approx(2.0) and s["realized_cost"] == pytest.approx(2.0)


def test_pump_kw_for_peak_interval() -> None:
    led = EconomicsLedger()
    led.add_rows(_rows(D0, 4, lambda i: float(i)), TZ, True)
    assert led.pump_kw(D0, 3600) == pytest.approx(1.5)
    assert led.pump_kw(D0 + 3600, 3600) is None  # not observed


def test_round_trip_and_bad_data() -> None:
    led = EconomicsLedger()
    led.note_prices(D0, [1.0] * 8, [False] * 8)
    led.note_planned(D0, 0.3)
    led.add_rows(_rows(D0, 8, 2.0, aux=float("nan")), TZ, True)
    back = EconomicsLedger.from_dict(json.loads(json.dumps(led.to_dict())))
    assert back.today(TZ, D0 + 8 * SLOT_S) == led.today(TZ, D0 + 8 * SLOT_S)
    assert EconomicsLedger.from_dict({"records": "garbage"}).records == {}
    assert EconomicsLedger.from_dict(None).day is None


def test_new_day_before_its_first_bin_is_empty_not_unknown() -> None:
    led = EconomicsLedger()
    led.note_prices(D0, [2.0] * 96, [False] * 96)
    led.add_rows(_rows(D0, 96, 1.0), TZ, True)  # all of the day, the next day's first bin not closed yet
    just_after = D0 + 96 * SLOT_S + 300  # 00:05 next day
    today = led.today(TZ, just_after)
    assert today is not None and today["kwh"] == 0.0 and today["date"] != DAY.isoformat()
    month = led.this_month(TZ, just_after)  # 1 Dec: a new month, November is not in it
    assert month["month"] == "2026-12" and month["kwh"] == 0.0
    mid = local_midnight(date(2026, 11, 15), TZ)
    led2 = EconomicsLedger()
    led2.add_rows(_rows(mid, 96, 1.0), TZ, True)
    m = led2.this_month(TZ, mid + 96 * SLOT_S + 300)  # 16 Nov 00:05: yesterday still counts
    assert m["kwh"] == pytest.approx(24.0) and m["days"] == 2


def test_from_dict_never_raises() -> None:
    assert EconomicsLedger.from_dict("x").day is None  # type: ignore[arg-type]
    assert EconomicsLedger.from_dict({"days": 5}).days == []

"""Economics ledger: what the heat pump's electricity actually cost, per local day and month.

Per closed 15-min bin the ledger takes the pump's electric energy (the power input, which includes the
immersion heater) and the heater's own energy (the aux input), and prices both with the planner's total
price of that slot. A day's "flat cost" prices the same energy at the day's time-weighted mean price, so
`gain = flat − actual` is what moving energy between the day's hours earned (or cost).

Missing data is not zero energy: a bin without a pump reading counts as missing (`missing_h`) and is left
out of every sum, priced or flat alike, and the flat price is the mean over the measured slots only, so the
gain compares like with like (a gap in the dear hours does not look like shifting). A slot without a known price
keeps its energy in `kwh` but not in the priced sums (`unpriced_kwh`).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from .timegrid import day_bounds, zone
from .types import HOUR_S, SLOT_S

DAYS_KEPT = 62  # finished-day summaries kept (this and last month)
HISTORY_DAYS = 30  # summaries shown in the attribute
_THIRDS = ("cheap", "mid", "dear")


def _fin(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def local_date(ts: int, tz: str) -> date:
    return datetime.fromtimestamp(ts, zone(tz)).date()


def day_slots(d: date, tz: str) -> list[int]:
    """Slot starts of local day `d` (92 or 100 on DST days)."""
    start, end = day_bounds(d, tz)
    return list(range(start, end, SLOT_S))


def third_of(prices: Mapping[int, float], slots: Sequence[int]) -> dict[int, int]:
    """Slot -> 0 (cheapest third), 1 (middle) or 2 (dearest third) by the day's price rank (ties by time)."""
    ranked = sorted((prices[s], s) for s in slots if s in prices)
    n = len(ranked)
    return {s: min(2, 3 * r // n) for r, (_, s) in enumerate(ranked)} if n else {}


def summarize(d: date, records: Mapping[int, tuple[float | None, float | None]], prices: Mapping[int, float],
              planned: Mapping[int, float], tz: str, until: int | None = None) -> dict[str, Any]:  # fmt: skip
    """Summary of local day `d` from its slot records; `until` ends the elapsed part (today), else whole day."""
    slots = day_slots(d, tz)
    elapsed = [s for s in slots if until is None or s + SLOT_S <= until]
    # the flat price: the time-weighted mean over the slots that were both measured and priced (all of a
    # complete day; only the elapsed, measured part of today or of a day with gaps: like with like)
    used = [prices[s] for s in elapsed if s in prices and (records.get(s) or (None,))[0] is not None]
    mean_price = sum(used) / len(used) if used else None
    thirds = third_of(prices, slots)
    kwh = heater = cost = heater_cost = priced = unpriced = 0.0
    third_kwh = [0.0, 0.0, 0.0]
    third_heater = [0.0, 0.0, 0.0]  # v0.4.2: heater kWh by the same price thirds
    plan_kwh = plan_cost = real_kwh = real_cost = 0.0
    known = heater_missing = 0
    for s in elapsed:
        e, h = records.get(s, (None, None))
        if e is None:
            continue
        known += 1
        kwh += e
        if h is None:
            heater_missing += 1
            h = 0.0
        heater += h
        p = prices.get(s)
        if p is None:
            unpriced += e
            continue
        priced += e
        cost += e * p
        heater_cost += h * p
        third_kwh[thirds[s]] += e
        third_heater[thirds[s]] += h
        if (pl := planned.get(s)) is not None:
            plan_kwh += pl
            plan_cost += pl * p
            real_kwh += e
            real_cost += e * p
    flat = priced * mean_price if mean_price is not None else 0.0
    out: dict[str, Any] = {
        "date": d.isoformat(),
        "kwh": kwh,
        "cost": cost,
        "flat_cost": flat,
        "gain": flat - cost,
        "gain_pct": 100.0 * (flat - cost) / flat if flat > 0 else None,
        "mean_price": mean_price,
        "heater_kwh": heater,
        "heater_cost": heater_cost,
        "priced_kwh": priced,
        "unpriced_kwh": unpriced,
        "missing_h": (len(elapsed) - known) * SLOT_S / HOUR_S,
        "heater_missing_h": heater_missing * SLOT_S / HOUR_S,
        "hours": len(elapsed) * SLOT_S / HOUR_S,
        **{f"kwh_{name}": v for name, v in zip(_THIRDS, third_kwh, strict=True)},
        **{f"heater_kwh_{name}": v for name, v in zip(_THIRDS, third_heater, strict=True)},
        "planned_kwh": plan_kwh,
        "planned_cost": plan_cost,
        "realized_kwh": real_kwh,
        "realized_cost": real_cost,
    }
    return out


_SUM_KEYS = ("kwh", "cost", "flat_cost", "heater_kwh", "heater_cost", "priced_kwh", "unpriced_kwh", "missing_h",
             "heater_missing_h", "hours", "kwh_cheap", "kwh_mid", "kwh_dear", "planned_kwh", "planned_cost", "realized_kwh",
             "realized_cost", "heater_kwh_cheap", "heater_kwh_mid", "heater_kwh_dear")  # fmt: skip


def aggregate(label: str, days: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Sum of day summaries (each day's flat cost at its own mean price)."""
    out: dict[str, Any] = {"month": label, **dict.fromkeys(_SUM_KEYS, 0.0), "days": 0}
    for day in days:
        out["days"] += 1
        for k in _SUM_KEYS:
            out[k] += float(day.get(k) or 0.0)
    flat = out["flat_cost"]
    out["gain"] = flat - out["cost"]
    out["gain_pct"] = 100.0 * out["gain"] / flat if flat > 0 else None
    return out


def shares(summary: Mapping[str, Any]) -> dict[str, float | None]:
    """Share (%) of the priced pump energy in the cheapest / middle / dearest third of the day's slots."""
    total = sum(float(summary.get(f"kwh_{n}") or 0.0) for n in _THIRDS)
    return {
        n: (100.0 * float(summary.get(f"kwh_{n}") or 0.0) / total if total > 0 else None) for n in _THIRDS
    }


@dataclass
class EconomicsLedger:
    """Mutable ledger; feed it closed bins (`add_rows`), slot prices (`note_prices`) and plans (`note_planned`)."""

    day: str | None = None  # local date (ISO) of `records`
    records: dict[int, tuple[float | None, float | None]] = field(
        default_factory=dict
    )  # slot -> (kWh, heater)
    prices: dict[int, float] = field(default_factory=dict)  # slot -> known total price
    planned: dict[int, float] = field(default_factory=dict)  # slot -> planned kWh (plan at the slot start)
    days: list[dict[str, Any]] = field(default_factory=list)  # finished-day summaries, oldest first
    month: str | None = None  # "YYYY-MM" of `month_kw`
    month_kw: dict[int, float] = field(default_factory=dict)  # slot -> mean pump kW, this month
    last_slot: int | None = None

    # --- feeding ----------------------------------------------------------------------------------------------

    def add_rows(self, rows: Sequence[Mapping[str, float]], tz: str, heater_configured: bool) -> None:
        """Closed 15-min bins (`t`, `p_hp_kw`, `aux_kw`); older or repeated slots are ignored."""
        for row in rows:
            t = int(row["t"])
            if self.last_slot is not None and t <= self.last_slot:
                continue
            self._roll(t, tz)
            self.last_slot = t
            kw = _fin(row.get("p_hp_kw"))
            aux = _fin(row.get("aux_kw"))
            h = SLOT_S / HOUR_S
            if kw is None:
                self.records[t] = (None, None)
                continue
            kw = max(0.0, kw)
            heater = min(kw, max(0.0, aux)) * h if aux is not None else (None if heater_configured else 0.0)
            self.records[t] = (kw * h, heater)
            self.month_kw[t] = kw

    def _roll(self, t: int, tz: str) -> None:
        d = local_date(t, tz)
        iso = d.isoformat()
        if self.day is not None and iso != self.day:
            if iso > self.day:
                self.days.append(summarize(date.fromisoformat(self.day), self.records, self.prices,
                                           self.planned, tz))  # fmt: skip
                del self.days[:-DAYS_KEPT]
            start = day_bounds(d, tz)[0]
            self.records = {}
            self.prices = {s: p for s, p in self.prices.items() if s >= start}
            self.planned = {s: p for s, p in self.planned.items() if s >= start}
        self.day = iso
        month = iso[:7]
        if self.month != month:
            self.month, self.month_kw = month, {}

    def note_prices(self, start: int, totals: Sequence[float], estimated: Sequence[bool]) -> None:
        """Known (not estimated) slot prices of a price series."""
        for i, (v, est) in enumerate(zip(totals, estimated, strict=False)):
            if not est and (f := _fin(v)) is not None:
                self.prices[start + i * SLOT_S] = f
        if self.prices:  # bounded without day rolls too (no bins arriving)
            floor = max(self.prices) - 3 * 86400
            self.prices = {s: p for s, p in self.prices.items() if s >= floor}

    def note_planned(self, slot: int, kwh: float | None) -> None:
        """The plan's kWh for `slot`, recorded once (the plan in force when the slot started)."""
        if kwh is not None and math.isfinite(kwh) and slot not in self.planned:
            self.planned[slot] = max(0.0, float(kwh))

    # --- views ------------------------------------------------------------------------------------------------

    def today(self, tz: str, now: int) -> dict[str, Any] | None:
        """Summary of the current local day so far; None before the ledger saw any bin.

        Between midnight and the first closed bin of the new day this is the new, empty day (not unknown).
        """
        if self.day is None:
            return None
        d = local_date(now, tz)
        records = self.records if self.day == d.isoformat() else {}
        return summarize(d, records, self.prices, self.planned, tz, until=now)

    def this_month(self, tz: str, now: int) -> dict[str, Any] | None:
        if self.day is None:
            return None
        today = local_date(now, tz).isoformat()
        month = today[:7]
        days = [d for d in self.days if d["date"][:7] == month]
        if self.day < today and self.day[:7] == month and all(d["date"] != self.day for d in days):
            # yesterday is finalised only when the first bin of today closes
            days.append(summarize(date.fromisoformat(self.day), self.records, self.prices, self.planned, tz))
        days.append(self.today(tz, now))  # type: ignore[arg-type]
        return aggregate(month, days)

    def history(self, n: int = HISTORY_DAYS) -> list[dict[str, Any]]:
        return self.days[-n:]

    def pump_kw(self, start: int, interval_s: int) -> float | None:
        """Mean pump kW over [start, start + interval_s); None unless every bin of it is known."""
        vals = [self.month_kw.get(s) for s in range(start, start + interval_s, SLOT_S)]
        if not vals or any(v is None for v in vals):
            return None
        return sum(vals) / len(vals)  # type: ignore[arg-type]

    # --- persistence ------------------------------------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "day": self.day,
            "records": [[s, e, h] for s, (e, h) in self.records.items()],
            "prices": [[s, p] for s, p in self.prices.items()],
            "planned": [[s, p] for s, p in self.planned.items()],
            "days": self.days,
            "month": self.month,
            "month_kw": [[s, round(v, 4)] for s, v in self.month_kw.items()],
            "last_slot": self.last_slot,
        }

    @classmethod
    def from_dict(cls, d: Mapping[str, Any] | None) -> EconomicsLedger:
        """Inverse of `to_dict`; unreadable parts start empty (never fails the setup)."""
        led = cls()
        if not d or not isinstance(d, Mapping):
            return led
        try:
            led.day = d.get("day")
            led.records = {int(s): (_fin(e), _fin(h)) for s, e, h in d.get("records") or []}
            led.prices = {int(s): float(p) for s, p in d.get("prices") or [] if _fin(p) is not None}
            led.planned = {int(s): float(p) for s, p in d.get("planned") or [] if _fin(p) is not None}
            led.days = [dict(x) for x in d.get("days") or [] if isinstance(x, Mapping) and "date" in x]
            led.month = d.get("month")
            led.month_kw = {int(s): float(v) for s, v in d.get("month_kw") or [] if _fin(v) is not None}
            led.last_slot = int(d["last_slot"]) if d.get("last_slot") is not None else None
        except (TypeError, ValueError, KeyError, AttributeError):
            return cls()
        return led

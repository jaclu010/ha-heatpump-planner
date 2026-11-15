"""Spot -> total price composition, price history, horizon fill and the reference price."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from statistics import fmean, median

from .defaults import PRICE_HISTORY_DAYS
from .timegrid import align_down, in_window, local_parts, resample
from .types import SLOT_S, PriceSeries, RawPrice

DAY_S = 86400
ALL_MONTHS = frozenset(range(1, 13))
ALL_WEEKDAYS = frozenset(range(7))
PROFILE_DAYS = 28
PROFILE_MIN_DAYS = 3.0
SHRINK = 0.5
GRID_CHECK_TOL = 0.01  # |entity − expected| per kWh
GRID_CHECK_DAYS = 3
GRID_CHECK_MIN = 48
DISAGREE_TOL = 0.02  # median |primary − fallback| per kWh; sustained 24 h -> price_source_error
DISAGREE_HOLD_S = DAY_S


@dataclass(frozen=True)
class GridFeeRule:
    months: frozenset[int]  # 1..12
    weekdays: frozenset[int]  # 0 = Monday
    start_min: int
    end_min: int  # window [start, end) local; may cross midnight; start == end = all day
    fee: float


@dataclass(frozen=True)
class PriceModel:
    vat_pct: float
    markup_pct: float
    markup_fixed: float  # excl. VAT
    energy_tax: float  # incl. VAT
    other_adders: float  # incl. VAT
    grid_fee_default: float  # incl. VAT
    grid_fee_rules: tuple[GridFeeRule, ...]
    vat_on_negative_spot: bool


def grid_fee(ts: int, tz: str, m: PriceModel) -> float:
    """Fee of the first rule matching the local month, weekday and minute at `ts`, else the default."""
    minute, weekday, month, _ = local_parts(ts, tz)
    for rule in m.grid_fee_rules:
        if (
            month in rule.months
            and weekday in rule.weekdays
            and in_window(minute, rule.start_min, rule.end_min)
        ):
            return rule.fee
    return m.grid_fee_default


def compose_total(spot: float, ts: int, tz: str, m: PriceModel) -> float:
    """Full marginal price from a spot price (excl. VAT)."""
    spot_part = spot * (1 + m.markup_pct / 100) + m.markup_fixed
    supplier = (
        spot_part if spot_part < 0 and not m.vat_on_negative_spot else spot_part * (1 + m.vat_pct / 100)
    )
    return supplier + m.energy_tax + m.other_adders + grid_fee(ts, tz, m)


def to_total(value: float, kind: str, ts: int, tz: str, m: PriceModel | None) -> float:
    """`spot` goes through the model; `total` is used as is, plus the grid fee only if grid rules were entered."""
    if m is None:
        return value
    if kind == "spot":
        return compose_total(value, ts, tz, m)
    if m.grid_fee_rules or m.grid_fee_default:
        return value + grid_fee(ts, tz, m)
    return value


def preset_rules(day: float, night: float, day_start: int, day_end: int, winter_months: frozenset[int],
                 winter_factor: float) -> tuple[GridFeeRule, ...]:  # fmt: skip
    """Day/night fees with a winter factor: winter day, winter night, summer day, summer night."""
    rules: list[GridFeeRule] = []
    for months, factor in ((frozenset(winter_months), winter_factor), (ALL_MONTHS - winter_months, 1.0)):
        if months:
            rules.append(GridFeeRule(months, ALL_WEEKDAYS, day_start, day_end, day * factor))
            rules.append(GridFeeRule(months, ALL_WEEKDAYS, day_end, day_start, night * factor))
    return tuple(rules)


def grid_entity_expected(ts: int, tz: str, m: PriceModel, includes_tax: bool) -> float:
    """What a `grid_fee_entity` should read at `ts`."""
    return grid_fee(ts, tz, m) + (m.energy_tax + m.other_adders if includes_tax else 0.0)


@dataclass
class GridFeeCheck:
    """Hourly `grid_fee_entity` validation: mismatch > 0.01 for 3 days and ≥ 48 checks -> grid_fee_mismatch."""

    mismatch_since: int | None = None
    checks: int = 0

    def observe(self, ts: int, value: float, expected: float) -> bool:
        """Record one hourly comparison; True while the mismatch issue should be raised."""
        if abs(value - expected) <= GRID_CHECK_TOL:
            self.mismatch_since, self.checks = None, 0
            return False
        if self.mismatch_since is None:
            self.mismatch_since = ts
        self.checks += 1
        return ts - self.mismatch_since >= GRID_CHECK_DAYS * DAY_S and self.checks >= GRID_CHECK_MIN


def _day_type(weekday: int, workday: bool) -> str:
    if workday:
        return "workday"
    return "saturday" if weekday == 5 else "sunday"


class PriceHistory:
    """15-min totals for the last 35 days; the source of the horizon-fill profile and `p_ref`."""

    def __init__(self, days: int = PRICE_HISTORY_DAYS) -> None:
        self._days = days
        self._v: dict[int, float] = {}
        self._profile: tuple[str, dict[tuple[str, int], float]] | None = None

    def add(self, start: int, totals: Sequence[float]) -> None:
        """Store consecutive 15-min totals from `start`; NaN is skipped, existing slots are overwritten."""
        start = align_down(start)
        for i, v in enumerate(totals):
            if math.isfinite(v):
                self._v[start + i * SLOT_S] = float(v)
        if self._v:
            cutoff = max(self._v) - self._days * DAY_S
            self._v = {t: v for t, v in self._v.items() if t >= cutoff}
        self._profile = None

    def value_at(self, ts: int) -> float | None:
        """Stored total of the slot containing `ts`."""
        return self._v.get(align_down(ts))

    def days(self) -> float:
        """Amount of stored data in days."""
        return len(self._v) * SLOT_S / DAY_S

    def _profile_map(self, tz: str) -> dict[tuple[str, int], float]:
        if self._profile is None or self._profile[0] != tz:
            groups: defaultdict[tuple[str, int], list[float]] = defaultdict(list)
            since = max(self._v, default=0) - PROFILE_DAYS * DAY_S
            for ts, v in self._v.items():
                if ts >= since:
                    minute, weekday, _, _ = local_parts(ts, tz)
                    groups[_day_type(weekday, weekday < 5), minute // 15].append(v)
            self._profile = (tz, {k: median(vs) for k, vs in groups.items()})
        return self._profile[1]

    def profile_value(self, ts: int, tz: str, workday: bool) -> float | None:
        """Median over the last 28 days by (day type, local quarter of day).

        Stored days are typed by weekday (Mon–Fri workday); `workday` types the queried day.
        """
        minute, weekday, _, _ = local_parts(ts, tz)
        return self._profile_map(tz).get((_day_type(weekday, workday), minute // 15))

    def _last_7d(self, now: int) -> list[float]:
        return [v for t, v in self._v.items() if now - 7 * DAY_S <= t < now]

    def median_7d(self, now: int) -> float | None:
        values = self._last_7d(now)
        return median(values) if values else None

    def mean_7d(self, now: int) -> float | None:
        values = self._last_7d(now)
        return fmean(values) if values else None

    def mean_abs_7d(self, now: int) -> float | None:
        values = self._last_7d(now)
        return fmean(abs(v) for v in values) if values else None

    def to_dict(self) -> dict:
        times = sorted(self._v)
        return {"t": times, "v": [self._v[t] for t in times]}

    @classmethod
    def from_dict(cls, d: dict) -> PriceHistory:
        history = cls()
        history._v = {int(t): float(v) for t, v in zip(d.get("t", ()), d.get("v", ()), strict=False)}
        return history


def _totals(points: Sequence[RawPrice], kind: str, m: PriceModel | None, tz: str, start: int, n: int
            ) -> tuple[list[float], list[float]]:  # fmt: skip
    """(totals, spot) on the 15-min grid; spot is NaN for total sources."""
    raw = resample(points, start, n, SLOT_S)
    totals = [v if math.isnan(v) else to_total(v, kind, start + i * SLOT_S, tz, m) for i, v in enumerate(raw)]
    return totals, raw if kind == "spot" else [math.nan] * n


def build_series(primary: Sequence[RawPrice], fallback: Sequence[RawPrice], kind_primary: str, kind_fallback: str,
                 model: PriceModel | None, tz: str, now: int, history: PriceHistory, horizon_h: int,
                 currency: str, workday_of: Callable[[int], bool],
                 forecast: Sequence[RawPrice] = (), kind_forecast: str = "total") -> PriceSeries:  # fmt: skip
    """Merge per slot (primary > fallback > estimate) over the horizon; add known totals to `history`.

    Estimates come from `forecast` (a source's own price forecast) where it covers the slot, else from the
    history profile shifted halfway to the last known 24 h level, else from repeating the last known 24 h.
    """
    start = align_down(now)
    n = horizon_h * 3600 // SLOT_S
    p_tot, p_spot = _totals(primary, kind_primary, model, tz, start, n)
    f_tot, f_spot = _totals(fallback, kind_fallback, model, tz, start, n)
    total, spot, source = [math.nan] * n, [math.nan] * n, ["estimate"] * n
    for i in range(n):
        if math.isfinite(p_tot[i]):
            total[i], spot[i], source[i] = p_tot[i], p_spot[i], "primary"
        elif math.isfinite(f_tot[i]):
            total[i], spot[i], source[i] = f_tot[i], f_spot[i], "fallback"
    known = [i for i in range(n) if source[i] != "estimate"]
    if not known:
        return PriceSeries(start, (), (), (), (), currency, now, start)
    history.add(start, total)
    known_until = start + (known[-1] + 1) * SLOT_S
    missing = [i for i in range(n) if source[i] == "estimate"]
    if missing:
        fc_tot, _ = _totals(forecast, kind_forecast, model, tz, start, n)

        def lookup(ts: int) -> float | None:
            i = (ts - start) // SLOT_S
            if 0 <= i < n and source[i] != "estimate":
                return total[i]
            return history.value_at(ts)

        fill = _fill(start, missing, known_until, lookup, history, tz, workday_of)
        for i in missing:
            total[i] = fc_tot[i] if math.isfinite(fc_tot[i]) else fill[i]
    return PriceSeries(
        start=start,
        total=tuple(total),
        spot=tuple(spot),
        estimated=tuple(s == "estimate" for s in source),
        source=tuple(source),
        currency=currency,
        fetched_at=now,
        known_until=known_until,
    )


def _fill(start: int, missing: list[int], known_until: int, lookup: Callable[[int], float | None],
          history: PriceHistory, tz: str, workday_of: Callable[[int], bool]) -> dict[int, float]:  # fmt: skip
    last_times = range(known_until - DAY_S, known_until, SLOT_S)
    last = [v for t in last_times if (v := lookup(t)) is not None]
    fallback_level = fmean(last) if last else math.nan
    shift = None
    if history.days() >= PROFILE_MIN_DAYS:
        pairs = [(v, p) for t in last_times
                 if (v := lookup(t)) is not None and (p := history.profile_value(t, tz, workday_of(t))) is not None]  # fmt: skip
        if pairs:
            shift = SHRINK * (fmean(v for v, _ in pairs) - fmean(p for _, p in pairs))
    out: dict[int, float] = {}
    for i in missing:
        ts = start + i * SLOT_S
        if shift is not None and (p := history.profile_value(ts, tz, workday_of(ts))) is not None:
            out[i] = p + shift
            continue
        k = max(1, math.ceil((ts - known_until + SLOT_S) / DAY_S))  # first whole day back that is known
        value = None
        for back in range(k, k + 3):
            if (value := lookup(ts - back * DAY_S)) is not None:
                break
        out[i] = value if value is not None else fallback_level
    return out


def p_ref(history: PriceHistory, now: int, known: Sequence[float]) -> float:
    """Reference price for the weights: max(median_7d, 0.5·mean_7d), else median of known prices, else 1.0;
    floored at 0.05·max(1, mean_7d|total|)."""
    med, mean = history.median_7d(now), history.mean_7d(now)
    if med is not None and mean is not None:
        ref = max(med, 0.5 * mean)
    elif finite := [v for v in known if math.isfinite(v)]:
        ref = median(finite)
    else:
        ref = 1.0
    return max(ref, 0.05 * max(1.0, history.mean_abs_7d(now) or 0.0))


def source_disagreement(primary: Sequence[RawPrice], fallback: Sequence[RawPrice], kind_primary: str,
                        kind_fallback: str, model: PriceModel | None, tz: str, now: int, horizon_h: int
                        ) -> float | None:  # fmt: skip
    """Median |primary − fallback| total over the slots both cover, or None without overlap."""
    start, n = align_down(now), horizon_h * 3600 // SLOT_S
    p_tot, _ = _totals(primary, kind_primary, model, tz, start, n)
    f_tot, _ = _totals(fallback, kind_fallback, model, tz, start, n)
    diffs = [abs(p - f) for p, f in zip(p_tot, f_tot, strict=True) if math.isfinite(p) and math.isfinite(f)]
    return median(diffs) if diffs else None

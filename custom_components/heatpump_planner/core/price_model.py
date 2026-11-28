"""Spot -> total price composition, price history, horizon fill and the reference price."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import fmean, median

from .defaults import PRICE_HISTORY_DAYS
from .timegrid import align_down, in_window, local_parts, resample
from .types import SLOT_S, PriceSeries, ProviderStatus, RawPrice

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
DISAGREE_CLEAR_TOL = 0.01  # ... cleared only after 2 h at or below this (0.01–0.02 holds the state)
DISAGREE_CLEAR_S = 2 * 3600
DOUBLE_FEE_TOL = 0.005  # |difference| this close to the grid fee: the fee is probably counted twice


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
    grid_on_total: bool = True  # add the grid fee to `total` sources; False when a spot source exists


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
    """`spot` goes through the model; `total` is everything paid per kWh and used as is, plus the grid fee only
    in a total-only setup (`grid_on_total`: no spot source, so the grid fee was entered for the totals)."""
    if m is None:
        return value
    if kind == "spot":
        return compose_total(value, ts, tz, m)
    if m.grid_on_total and (m.grid_fee_rules or m.grid_fee_default):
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


@dataclass(frozen=True)
class SourceComparison:
    """Primary vs fallback totals over the slots (or blocks) both cover."""

    abs_median: float  # median |fallback − primary|
    signed_median: float  # median (fallback − primary)
    fee_median: float | None  # median grid fee over the same slots; None without a model
    n: int  # compared slots or blocks
    step_s: int  # comparison resolution


def _step(points: Sequence[RawPrice], start: int, end: int) -> int:
    """Most common duration of the points overlapping [start, end); SLOT_S when there are none."""
    durations = Counter(
        p.end - p.start for p in points if p.end > start and p.start < end and p.end > p.start
    )
    return durations.most_common(1)[0][0] if durations else SLOT_S


def compare_sources(primary: Sequence[RawPrice], fallback: Sequence[RawPrice], kind_primary: str,
                    kind_fallback: str, model: PriceModel | None, tz: str, now: int, horizon_h: int
                    ) -> SourceComparison | None:  # fmt: skip
    """Compare the totals on the coarsest common resolution, or None without overlap.

    Both are composed per 15-min slot. When either source is coarser (e.g. hourly), both are averaged over
    whole blocks of that length (aligned to the epoch, i.e. UTC hours) that both cover completely, so an hourly
    value held over its quarters is not compared with the quarters themselves.
    """
    start, n = align_down(now), horizon_h * 3600 // SLOT_S
    end = start + n * SLOT_S
    p_tot, _ = _totals(primary, kind_primary, model, tz, start, n)
    f_tot, _ = _totals(fallback, kind_fallback, model, tz, start, n)
    fees = [grid_fee(start + i * SLOT_S, tz, model) if model is not None else math.nan for i in range(n)]
    k = -(-max(_step(primary, start, end), _step(fallback, start, end), SLOT_S) // SLOT_S)  # slots per block
    first = -(-start // (k * SLOT_S)) * k * SLOT_S  # first whole block in the window
    pairs: list[tuple[float, float, float]] = []
    for b in range((first - start) // SLOT_S, n - k + 1, k):
        block = range(b, b + k)
        if all(math.isfinite(p_tot[i]) and math.isfinite(f_tot[i]) for i in block):
            pairs.append((fmean(p_tot[i] for i in block), fmean(f_tot[i] for i in block),
                          fmean(fees[i] for i in block)))  # fmt: skip
    if not pairs:
        return None
    diffs = [f - p for p, f, _ in pairs]
    fee = median(fe for _, _, fe in pairs)
    return SourceComparison(
        abs_median=median(abs(x) for x in diffs),
        signed_median=median(diffs),
        fee_median=fee if math.isfinite(fee) else None,
        n=len(pairs),
        step_s=k * SLOT_S,
    )


def source_disagreement(primary: Sequence[RawPrice], fallback: Sequence[RawPrice], kind_primary: str,
                        kind_fallback: str, model: PriceModel | None, tz: str, now: int, horizon_h: int
                        ) -> float | None:  # fmt: skip
    """Median |primary − fallback| total over what both cover (see `compare_sources`), or None without overlap."""
    cmp = compare_sources(primary, fallback, kind_primary, kind_fallback, model, tz, now, horizon_h)
    return cmp.abs_median if cmp is not None else None


def _opt_float(value: object) -> float | None:
    """A finite number from a stored value, else None."""
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _opt_int(value: object) -> int | None:
    v = _opt_float(value)
    return int(v) if v is not None else None


@dataclass
class PriceCheck:
    """Persisted state behind the `price_source_error` repair; survives reloads and restarts.

    Disagreement: a median |fallback − primary| above 0.02/kWh starts the clock and the repair is raised 24 h
    later if it stays above 0.02 throughout. Once raised, only 2 h in a row at or below 0.01 clears it;
    0.01–0.02 holds the raised state, and a tick without overlap (no evidence) holds any state. Failure: a role that is failing while it was last seen working more than `hold_s`
    ago. `cfg` is a digest of the price options; a change starts everything over.
    """

    cfg: str | None = None
    since: int | None = None  # disagreement since
    agree_since: int | None = None  # at or below DISAGREE_CLEAR_TOL since
    diff: float | None = None  # last signed median, fallback − primary
    fee: float | None = None  # median grid fee over the same slots
    last_ok: dict[str, int] = field(default_factory=dict)  # role -> last time seen working
    errors: dict[str, str] = field(default_factory=dict)  # role -> last error while failing

    def reset(self, cfg: str | None) -> None:
        """New price options: forget everything."""
        self.cfg, self.since, self.agree_since, self.diff, self.fee = cfg, None, None, None, None
        self.last_ok, self.errors = {}, {}

    def observe_diff(self, now: int, cmp: SourceComparison | None) -> None:
        """One comparison of the sources; None (no overlap) holds the state."""
        if cmp is None:
            return
        self.diff, self.fee = cmp.signed_median, cmp.fee_median
        if cmp.abs_median > DISAGREE_TOL:
            self.agree_since = None
            if self.since is None:
                self.since = now
        else:
            if not self.disagreeing(now):
                self.since = None  # not raised yet: the 24 h above 0.02 must be in a row
            if cmp.abs_median <= DISAGREE_CLEAR_TOL:
                if self.agree_since is None:
                    self.agree_since = now
                if now - self.agree_since >= DISAGREE_CLEAR_S:
                    self.since = None
            else:
                self.agree_since = None  # agreement must last 2 h in a row

    def disagreeing(self, now: int) -> bool:
        return self.since is not None and now - self.since >= DISAGREE_HOLD_S

    def double_fee(self) -> bool:
        """The difference equals the grid fee (to 0.005): the fee is probably counted twice."""
        return (
            self.diff is not None
            and self.fee is not None
            and self.fee > DISAGREE_TOL
            and abs(abs(self.diff) - self.fee) <= DOUBLE_FEE_TOL
        )

    def observe_sources(self, now: int, statuses: Mapping[str, ProviderStatus], started: int) -> None:
        """Provider status per role.

        - ok: seen working now. A provider created by a reload reports ok before it has tried, so a role that
          was failing stays failing until its provider has made an attempt (`last_attempt`).
        - failing: a newly failing role counts from the last time it was seen working, but not from before this
          run's start (`started`: HA downtime is no failure); a role already failing keeps its clock.
        """
        for role in [r for r in (*self.last_ok, *self.errors) if r not in statuses]:
            self.last_ok.pop(role, None)
            self.errors.pop(role, None)
        for role, st in statuses.items():
            if st.ok:
                if st.last_attempt is not None or role not in self.errors:
                    self.last_ok[role] = now
                    self.errors.pop(role, None)
                continue
            if role not in self.errors:
                self.last_ok[role] = max(self.last_ok.get(role, now), started)
            self.errors[role] = st.last_error or "unknown"

    def failing(self, now: int, hold_s: int) -> str | None:
        """The first role (primary before fallback) failing with its last success more than `hold_s` ago."""
        for role in sorted(self.errors, key=lambda r: (r != "primary", r)):
            if now - self.last_ok.get(role, now) > hold_s:
                return role
        return None

    def to_dict(self) -> dict:
        return {"cfg": self.cfg, "since": self.since, "agree_since": self.agree_since, "diff": self.diff,
                "fee": self.fee, "last_ok": dict(self.last_ok), "errors": dict(self.errors)}  # fmt: skip

    @classmethod
    def from_dict(cls, d: Mapping) -> PriceCheck:
        """Tolerant load: missing or malformed fields fall back to their defaults."""
        last_ok = d.get("last_ok") if isinstance(d.get("last_ok"), dict) else {}
        errors = d.get("errors") if isinstance(d.get("errors"), dict) else {}
        return cls(
            cfg=str(d["cfg"]) if d.get("cfg") is not None else None,
            since=_opt_int(d.get("since")),
            agree_since=_opt_int(d.get("agree_since")),
            diff=_opt_float(d.get("diff")),
            fee=_opt_float(d.get("fee")),
            last_ok={str(k): t for k, v in last_ok.items() if (t := _opt_int(v)) is not None},
            errors={str(k): str(v) for k, v in errors.items()},
        )

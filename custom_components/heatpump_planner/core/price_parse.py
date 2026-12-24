"""Generic price-list extraction from entity attributes or service responses.

Finds the list, its keys, time format and unit, cleans it and resamples it to the 15-min grid.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import pairwise
from statistics import median
from typing import Any, Literal

from .timegrid import align_down, local_midnight, resample, zone
from .types import HOUR_S, SLOT_S, RawPrice

LIST_ATTRS = ("prices", "raw_today", "prices_today", "rates", "data", "today")
PAIRS = {"raw_today": "raw_tomorrow", "prices_today": "prices_tomorrow", "today": "tomorrow"}
FORECAST_ATTR = "forecast"
START_KEYS = ("start", "start_time", "startsat", "hour", "time", "timestamp", "from", "valid_from")
END_KEYS = ("end", "end_time", "endsat", "to", "valid_to")
VALUE_KEYS = ("total", "value", "price", "value_inc_vat")
UNIT_SCALES = {"per_kwh": 1.0, "per_mwh": 0.001, "cents_per_kwh": 0.01}
MWH_GUESS_ABOVE = 50.0
KEEP_ENDED_S = HOUR_S
_CENTS = re.compile(r"(^|[^a-zåäö])(c|p|ct|cent|cents|öre|ore)(/|\s|$)")


@dataclass(frozen=True)
class PriceListSpec:
    attribute: str | None
    start_key: str | None
    end_key: str | None
    value_key: str | None
    unit: Literal["auto", "per_kwh", "per_mwh", "cents_per_kwh"]
    kind: Literal["spot", "total"]


@dataclass(frozen=True)
class ParsedPrices:
    points: list[RawPrice]  # 15-min, contiguous, currency/kWh
    resolution_s: int  # source resolution; 0 when nothing was found
    scale: float  # factor applied to the source values
    warnings: list[str]
    forecast: list[RawPrice] = field(default_factory=list)  # `forecast` attribute beyond the last real slot


def to_epoch(value: Any, tz: str, fold: int = 0) -> int | None:
    """datetime, date, ISO string (T or space, Z, fractions) or epoch s/ms -> UTC epoch; naive = local,
    with `fold` picking the occurrence of a repeated local time (DST fall-back)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        if not math.isfinite(value):
            return None
        return int(value / 1000 if abs(value) > 1e11 else value)
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime(value.year, value.month, value.day, tzinfo=zone(tz), fold=fold)  # local midnight
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=zone(tz), fold=fold)
    return int(dt.timestamp())


def _after(value: Any, tz: str, prev: int | None) -> int | None:
    """Epoch of `value`; a naive local time that repeats (DST fall-back) takes its second occurrence."""
    ts = to_epoch(value, tz)
    if ts is not None and prev is not None and ts <= prev:
        later = to_epoch(value, tz, fold=1)
        if later is not None and later > prev:
            return later
    return ts


def _items(attrs: Mapping[str, Any], attribute: str) -> list[Any]:
    items: list[Any] = []
    for name in (attribute, PAIRS.get(attribute)):
        value = attrs.get(name) if name else None
        if isinstance(value, list | tuple):
            items.extend(value)
    return items


def _key(item: Mapping[str, Any], configured: str | None, candidates: Sequence[str]) -> str | None:
    lower = {str(k).lower(): k for k in item}
    if configured:
        return lower.get(configured.lower())
    return next((lower[c] for c in candidates if c in lower), None)


def _dict_keys(items: list[Any]) -> tuple[str | None, str | None]:
    if not items or not isinstance(items[0], Mapping):
        return None, None
    return _key(items[0], None, START_KEYS), _key(items[0], None, VALUE_KEYS)


def _is_number_list(items: list[Any]) -> bool:
    return bool(items) and all(
        v is None or (isinstance(v, int | float) and not isinstance(v, bool)) for v in items
    )


def detect(attrs: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(attribute, start_key, value_key) of the first recognisable price list, else Nones."""
    for attr in LIST_ATTRS:
        start_key, value_key = _dict_keys(_items(attrs, attr))
        if start_key and value_key:
            return attr, start_key, value_key
    if _is_number_list(_items(attrs, "today")):
        return "today", None, None
    for attr in attrs:  # any other list of dicts, e.g. a service response keyed by area
        if attr in LIST_ATTRS or attr in PAIRS.values() or attr == FORECAST_ATTR:
            continue
        start_key, value_key = _dict_keys(_items(attrs, attr))
        if start_key and value_key:
            return attr, start_key, value_key
    return None, None, None


def describe(attrs: Mapping[str, Any]) -> str:
    """Human summary of what `detect` sees, for the flow's {detected} placeholder."""
    attr, start_key, value_key = detect(attrs)
    if attr is None:
        names = ", ".join(sorted(str(a) for a in attrs)[:15]) or "none"
        return f"no price list found; attributes: {names}"
    items = _items(attrs, attr)
    if start_key is None:
        return f"'{attr}': {len(items)} plain numbers"
    keys = ", ".join(str(k) for k in items[0])
    return f"'{attr}': {len(items)} items; start key '{start_key}', value key '{value_key}' (keys: {keys})"


def _per_kwh(unit: str) -> float | None:
    s = unit.lower()
    if "mwh" in s:
        return 0.001
    if "kwh" in s:
        return 1.0
    if "wh" in s:
        return 1000.0
    return None


def _scale(
    spec_unit: str, uom: str | None, attrs: Mapping[str, Any], values: list[float]
) -> tuple[float, list[str]]:
    if spec_unit in UNIT_SCALES:
        return UNIT_SCALES[spec_unit], []
    cents = bool(attrs.get("price_in_cents")) or bool(attrs.get("use_cent"))
    for unit in (uom, attrs.get("unit")):
        if isinstance(unit, str) and (per := _per_kwh(unit)) is not None:
            return per * (0.01 if cents or _CENTS.search(unit.lower()) else 1.0), []
    if cents:
        return 0.01, []
    if values and median(abs(v) for v in values) > MWH_GUESS_ABOVE:
        return 0.001, ["assumed_mwh"]
    return 1.0, []


def _rows(items: list[Any], attr: str, start_key: str | None, end_key: str | None, value_key: str | None,
          attrs: Mapping[str, Any], tz: str, now: int) -> list[tuple[int, int | None, float]]:  # fmt: skip
    """(start, end or None, raw value) for every usable item."""
    if start_key is None:  # plain number lists: local midnight + i·step
        today = datetime.fromtimestamp(now, zone(tz)).date()
        rows: list[tuple[int, int | None, float]] = []
        for offset, name in ((0, attr), (1, PAIRS.get(attr))):
            values = attrs.get(name) if name else None
            if not isinstance(values, list | tuple) or not _is_number_list(list(values)):
                continue
            t0 = local_midnight(today + timedelta(days=offset), tz)
            step = SLOT_S if len(values) >= 92 else HOUR_S
            rows += [
                (t0 + i * step, t0 + (i + 1) * step, float(v)) for i, v in enumerate(values) if v is not None
            ]
        return rows
    rows = []
    prev: int | None = None
    for item in items:
        if not isinstance(item, Mapping):
            continue
        start = _after(item.get(start_key), tz, prev)
        end = _after(item.get(end_key), tz, start) if end_key else None
        try:
            value = float(item.get(value_key))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if start is not None and math.isfinite(value):
            rows.append((start, end, value))
            prev = start
    return rows


def _clean(rows: list[tuple[int, int | None, float]], scale: float, now: int) -> tuple[list[RawPrice], int]:
    """Dedupe, sort, fill ends, scale, drop old slots, cut at the first gap, resample to 15 min."""
    by_start: dict[int, tuple[int | None, float]] = {}
    for start, end, value in rows:
        by_start.setdefault(start, (end, value))
    starts = sorted(by_start)
    if not starts:
        return [], 0
    diffs = Counter(b - a for a, b in pairwise(starts))
    explicit = [(e - s) for s in starts if (e := by_start[s][0]) is not None and e > s]
    step = diffs.most_common(1)[0][0] if diffs else (explicit[0] if explicit else HOUR_S)
    points: list[RawPrice] = []
    for i, start in enumerate(starts):
        end, value = by_start[start]
        if end is None or end <= start:
            end = min(starts[i + 1], start + step) if i + 1 < len(starts) else start + step
        if end <= now - KEEP_ENDED_S:
            continue
        if points and start > points[-1].end:
            break
        points.append(RawPrice(start, end, value * scale))
    if not points:
        return [], step
    t0 = align_down(points[0].start)
    n = -(-(points[-1].end - t0) // SLOT_S)
    values = resample(points, t0, n, SLOT_S)
    return [
        RawPrice(t0 + i * SLOT_S, t0 + (i + 1) * SLOT_S, v) for i, v in enumerate(values) if not math.isnan(v)
    ], step


def parse(attrs: Mapping[str, Any], spec: PriceListSpec, unit_of_measurement: str | None,
          tz: str, now: int) -> ParsedPrices:  # fmt: skip
    """Extract, normalise to currency/kWh and resample the price list described by `spec` (or detected)."""
    attribute, start_key, value_key = spec.attribute, spec.start_key, spec.value_key
    if attribute:
        auto_start, auto_value = _dict_keys(_items(attrs, attribute))
    else:
        attribute, auto_start, auto_value = detect(attrs)
    if not attribute or not (items := _items(attrs, attribute)):
        return ParsedPrices([], 0, 1.0, ["no_list"])
    start_key = start_key or auto_start
    value_key = value_key or auto_value
    end_key = spec.end_key
    if start_key and not end_key and isinstance(items[0], Mapping):
        end_key = _key(items[0], None, END_KEYS)
    if start_key and not value_key:
        return ParsedPrices([], 0, 1.0, ["no_value_key"])
    rows = _rows(items, attribute, start_key, end_key, value_key, attrs, tz, now)
    scale, warnings = _scale(spec.unit, unit_of_measurement, attrs, [v for _, _, v in rows])
    points, step = _clean(rows, scale, now)
    if not points:
        warnings.append("no_current_prices")
    forecast: list[RawPrice] = []
    fc_items = _items(attrs, FORECAST_ATTR) if attribute != FORECAST_ATTR else []
    fc_start, fc_value = _dict_keys(fc_items)
    if fc_start and fc_value:
        fc_end = _key(fc_items[0], None, END_KEYS)
        fc_points, _ = _clean(
            _rows(fc_items, FORECAST_ATTR, fc_start, fc_end, fc_value, attrs, tz, now), scale, now
        )
        last = points[-1].end if points else now
        forecast = [p for p in fc_points if p.start >= last]
    return ParsedPrices(points, step, scale, warnings, forecast)

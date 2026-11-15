"""Nord Pool data-portal DayAheadPrices: URL builder and JSON -> per-kWh RawPrice list."""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime

from .types import RawPrice

API_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
EXPECTED_COUNTS = {900: (92, 96, 100), 3600: (23, 24, 25)}


@dataclass(frozen=True)
class DayResult:
    entries: list[RawPrice]
    final: bool
    resolution_s: int  # 0 when the day has no values for the area
    warnings: list[str]


def dayahead_url(delivery: date, area: str, currency: str) -> str:
    """Request URL for one CET delivery day."""
    return f"{API_URL}?date={delivery.isoformat()}&market=DayAhead&deliveryArea={area}&currency={currency}"


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def parse_dayahead(payload: dict, area: str) -> DayResult:
    """Entries for `area` in currency/kWh (excl. VAT). Raises ValueError on schema drift."""
    try:
        entries: list[RawPrice] = []
        for item in payload["multiAreaEntries"]:
            value = item["entryPerArea"].get(area)
            if value is None or not math.isfinite(value := float(value)):
                continue
            entries.append(RawPrice(_epoch(item["deliveryStart"]), _epoch(item["deliveryEnd"]), value / 1000))
        states = [s["state"] for s in payload.get("areaStates") or () if area in s["areas"]]
    except (KeyError, TypeError, AttributeError) as err:
        raise ValueError(f"unexpected DayAheadPrices payload: {err!r}") from err
    entries.sort(key=lambda p: p.start)
    final = bool(states) and all(s == "Final" for s in states)
    if not entries:
        return DayResult([], final, 0, ["no_values"])
    steps = Counter(p.end - p.start for p in entries)
    if len(steps) > 1:
        raise ValueError(f"mixed resolutions {sorted(steps)}")
    resolution = next(iter(steps))
    if resolution not in EXPECTED_COUNTS:
        raise ValueError(f"unsupported resolution {resolution} s")
    warnings = [] if len(entries) in EXPECTED_COUNTS[resolution] else [f"count_mismatch:{len(entries)}"]
    return DayResult(entries, final, resolution, warnings)

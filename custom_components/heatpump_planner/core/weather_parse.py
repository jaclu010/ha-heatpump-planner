"""HA weather forecast rows -> hourly WeatherSeries, plus series merge and persistence helpers."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any, Literal

import numpy as np

from .price_parse import to_epoch
from .solar import ghi_from_cloud
from .timegrid import interp_linear
from .types import HOUR_S, WeatherSeries

MAX_GAP_S = 3 * HOUR_S
ENTITY_SOURCE = "weather_entity"


def _num(value: Any, conv: Callable[[float], float] | None = None) -> float:
    if value is None or isinstance(value, bool):
        return math.nan
    try:
        x = float(value)
    except (TypeError, ValueError):
        return math.nan
    return conv(x) if conv and math.isfinite(x) else x


def parse_forecast_rows(rows: Sequence[Mapping], to_c: Callable[[float], float], to_ms: Callable[[float], float],
                        lat: float, lon: float, fetched_at: int, ghi: Literal["cloud", "none"]) -> WeatherSeries:  # fmt: skip
    """Rows with a temperature, interpolated linearly to whole hours; a gap > 3 h ends the series.

    GHI is estimated from cloud cover (`cloud`, flagged estimated) or zero (`none`). Raises ValueError.
    """
    points: dict[int, tuple[float, float, float]] = {}
    for row in rows:
        ts = to_epoch(row.get("datetime"), "UTC")
        temp = _num(row.get("temperature"), to_c)
        if ts is not None and math.isfinite(temp):
            points.setdefault(ts, (temp, _num(row.get("wind_speed"), to_ms), _num(row.get("cloud_coverage"))))
    times = sorted(points)
    for i in range(1, len(times)):
        if times[i] - times[i - 1] > MAX_GAP_S:
            times = times[:i]
            break
    if not times:
        raise ValueError("no forecast rows with a temperature")
    start = -(-times[0] // HOUR_S) * HOUR_S
    hours = list(range(start, times[-1] + 1, HOUR_S))
    if not hours:
        raise ValueError("forecast covers no whole hour")
    cols = list(zip(*(points[t] for t in times), strict=True))
    t_out, wind, cloud = (interp_linear(times, list(c), hours) for c in cols)
    if ghi == "cloud":
        ghi_vals = ghi_from_cloud(np.asarray(hours), np.asarray(cloud), lat, lon).tolist()
    else:
        ghi_vals = [0.0] * len(hours)
    return WeatherSeries(
        start=start,
        t_out=tuple(t_out),
        wind=tuple(wind),
        ghi=tuple(ghi_vals),
        cloud=tuple(cloud),
        ghi_estimated=ghi == "cloud",
        source=ENTITY_SOURCE,
        fetched_at=fetched_at,
    )


def _end(w: WeatherSeries) -> int:
    return w.start + len(w.t_out) * HOUR_S


def merge(base: WeatherSeries, newer: WeatherSeries) -> WeatherSeries:
    """Union of both hourly series; `newer` wins where its value is finite. Metadata comes from `newer`."""
    start, end = min(base.start, newer.start), max(_end(base), _end(newer))
    n = (end - start) // HOUR_S
    cols = {}
    for name in ("t_out", "wind", "ghi", "cloud"):
        out = [math.nan] * n
        for w in (base, newer):
            off = (w.start - start) // HOUR_S
            for i, v in enumerate(getattr(w, name)):
                if math.isfinite(v):
                    out[off + i] = v
        cols[name] = tuple(out)
    return replace(newer, start=start, **cols)


def overlay_ghi(w: WeatherSeries, radiation: WeatherSeries | None) -> WeatherSeries:
    """Take GHI from `radiation` where it has a value for the same hour; keep `w`'s GHI elsewhere."""
    if radiation is None:
        return w
    ghi, fallback_used = list(w.ghi), False
    for i in range(len(ghi)):
        j = (w.start - radiation.start) // HOUR_S + i
        if 0 <= j < len(radiation.ghi) and math.isfinite(radiation.ghi[j]):
            ghi[i] = radiation.ghi[j]
        else:
            fallback_used = True
    return replace(w, ghi=tuple(ghi), ghi_estimated=w.ghi_estimated and fallback_used)


def _last_finite(values: Sequence[float]) -> float:
    return next((v for v in reversed(values) if math.isfinite(v)), math.nan)


def extend_persistence(w: WeatherSeries, until: int, t_out_last: float | None = None) -> WeatherSeries:
    """Extend to `until` by persistence: t_out = `t_out_last` (else the last forecast value), wind and cloud =
    last value, GHI = same hour the day before."""
    n_new = max(0, -(-(until - _end(w)) // HOUR_S))
    if n_new == 0:
        return w
    t_hold = t_out_last if t_out_last is not None else _last_finite(w.t_out)
    ghi = list(w.ghi)
    for _ in range(n_new):
        ghi.append(ghi[-24] if len(ghi) >= 24 and math.isfinite(ghi[-24]) else 0.0)
    return replace(
        w,
        t_out=(*w.t_out, *[t_hold] * n_new),
        wind=(*w.wind, *[_last_finite(w.wind)] * n_new),
        ghi=tuple(ghi),
        cloud=(*w.cloud, *[_last_finite(w.cloud)] * n_new),
    )

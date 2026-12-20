"""Per-run metrics of the simulation."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import asdict, dataclass, field

import numpy as np

COP_NOMINAL = 3.85  # converts stored heat to electricity for the end-state correction


@dataclass
class Accumulator:
    """Fed once per simulated minute."""

    energy_cost: float = 0.0
    kwh: float = 0.0
    heater_kwh: float = 0.0
    kh_below_lower: float = 0.0
    kh_below_floor: float = 0.0
    kh_below_quiet_floor: float = 0.0
    t_sum: float = 0.0
    minutes: int = 0
    min_t: float = math.inf
    min_t_quiet: float = math.inf
    writes: int = 0
    hourly_kw: dict[int, list[float]] = field(default_factory=lambda: defaultdict(list))
    hourly_moves: dict[int, int] = field(default_factory=lambda: defaultdict(int))
    prices: list[float] = field(default_factory=list)
    # v0.4 lower zone
    low_minutes: int = 0
    t_low_sum: float = 0.0
    min_t_low: float = math.inf
    kh_below_lower_low: float = 0.0
    kh_above_upper_low: float = 0.0
    sp_writes: int = 0
    q_low_kwh: float = 0.0
    # v0.4.2: heater by price band (the day's cheapest / middle / dearest third) and its money
    heater_band_kwh: list[float] = field(default_factory=lambda: [0.0, 0.0, 0.0])
    heater_cost: float = 0.0
    heater_writes: int = 0
    # v0.4.3: per hour the house (non-heat-pump) load and the heater energy, next to hourly_kw (the property)
    hourly_house: dict[int, list[float]] = field(default_factory=lambda: defaultdict(list))
    hourly_heater_kwh: dict[int, float] = field(default_factory=lambda: defaultdict(float))
    trace: list[tuple] = field(
        default_factory=list
    )  # per quarter: ts, offset, T, DM, heater kW, cap, price, kW

    def heater(self, kw: float, price: float, band: int) -> None:
        h = 1.0 / 60.0
        self.heater_band_kwh[band] += kw * h
        self.heater_cost += price * kw * h

    def lower(self, t_low: float, lower: float, upper: float, q_low: float) -> None:
        h = 1.0 / 60.0
        self.low_minutes += 1
        self.t_low_sum += t_low
        self.min_t_low = min(self.min_t_low, t_low)
        self.kh_below_lower_low += max(0.0, lower - t_low) * h
        self.kh_above_upper_low += max(0.0, t_low - upper) * h
        self.q_low_kwh += q_low * h

    def minute(self, ts: int, price: float, p_el: float, heater_kw: float, house_kw: float, t_air: float,
               lower: float, floor: float, quiet: bool, quiet_floor: float) -> None:  # fmt: skip
        h = 1.0 / 60.0
        self.energy_cost += price * p_el * h
        self.kwh += p_el * h
        self.heater_kwh += heater_kw * h
        self.kh_below_lower += max(0.0, lower - t_air) * h
        self.kh_below_floor += max(0.0, floor - t_air) * h
        self.min_t = min(self.min_t, t_air)
        self.t_sum += t_air
        self.minutes += 1
        if quiet:
            self.min_t_quiet = min(self.min_t_quiet, t_air)
            self.kh_below_quiet_floor += max(0.0, quiet_floor - t_air) * h
        self.hourly_kw[ts // 3600].append(house_kw)
        self.hourly_heater_kwh[ts // 3600] += heater_kw * h
        self.prices.append(price)

    def wrote(self, ts: int, delta: int) -> None:
        self.writes += 1
        self.hourly_moves[ts // 3600] += abs(delta)


@dataclass
class Metrics:
    policy: str
    days: float
    energy_cost: float
    tariff_cost: float
    total: float
    total_adj: float  # total minus the value of heat stored above the target at the end
    kwh: float
    heater_kwh: float
    kh_below_lower: float
    kh_below_floor: float
    mean_t: float
    min_t: float
    min_t_quiet: float
    max_day_peak_kw: float
    writes_per_day: float
    max_doffset_per_hour: int
    p95_solve_ms: float
    end_t: float
    mean_t_low: float = math.nan
    min_t_low: float = math.nan
    kh_below_lower_low: float = 0.0
    kh_above_upper_low: float = 0.0
    sp_writes_per_day: float = 0.0
    slab_heat_kwh: float = 0.0
    heater_cheap_kwh: float = 0.0
    heater_mid_kwh: float = 0.0
    heater_dear_kwh: float = 0.0
    heater_cost: float = 0.0
    heater_cap_writes: int = 0
    trace: list = field(default_factory=list, repr=False)
    # v0.4.3: (hour start, property mean kW, house mean kW, heater kWh) per simulated hour
    hours: list = field(default_factory=list, repr=False)
    # v0.4.6: per tariff group (day/night scenarios): the highest hourly property mean and the heater energy, and
    # the minimum-temperature releases the heater-cap guard wrote
    day_peak_kw: float = math.nan
    night_peak_kw: float = math.nan
    heater_day_kwh: float = 0.0
    heater_night_kwh: float = 0.0
    cap_emergencies: int = 0

    def row(self) -> dict:
        return {
            k: (round(float(v), 3) if isinstance(v, float) else v)
            for k, v in asdict(self).items()
            if k not in ("trace", "hours")
        }


def finish(acc: Accumulator, policy: str, days: float, tariff_cost: float, end_t: float, target: float,
           c_total: float, solve_ms: list[float], stored_low_kwh: float = 0.0,
           peak_free_kw: float | None = None, peak_rate: float = 0.0, peak_top_n: int = 1) -> Metrics:  # fmt: skip
    """`stored_low_kwh`: heat stored downstairs (slab + room) above its target state at the end (two-zone).
    With `peak_free_kw` the tariff cost is the marginal monthly charge of an hourly peak above it."""
    if peak_free_kw is not None and acc.hourly_kw:
        top = max(float(np.mean(v)) for v in acc.hourly_kw.values())
        tariff_cost += peak_rate * max(0.0, top - peak_free_kw) / peak_top_n
    total = acc.energy_cost + tariff_cost
    stored_kwh_el = ((end_t - target) * c_total + stored_low_kwh) / COP_NOMINAL
    peaks = [float(np.mean(v)) for v in acc.hourly_kw.values()]
    finite = [v for v in solve_ms if math.isfinite(v)]
    return Metrics(
        policy=policy, days=days, energy_cost=acc.energy_cost, tariff_cost=tariff_cost, total=total,
        total_adj=total - stored_kwh_el * float(np.mean(acc.prices)), kwh=acc.kwh, heater_kwh=acc.heater_kwh,
        kh_below_lower=acc.kh_below_lower, kh_below_floor=acc.kh_below_floor, mean_t=acc.t_sum / max(acc.minutes, 1),
        min_t=acc.min_t,
        min_t_quiet=acc.min_t_quiet, max_day_peak_kw=max(peaks) if peaks else 0.0,
        writes_per_day=acc.writes / days, max_doffset_per_hour=max(acc.hourly_moves.values(), default=0),
        p95_solve_ms=float(np.percentile(finite, 95)) if finite else math.nan, end_t=end_t,
        mean_t_low=acc.t_low_sum / acc.low_minutes if acc.low_minutes else math.nan,
        min_t_low=acc.min_t_low if acc.low_minutes else math.nan, kh_below_lower_low=acc.kh_below_lower_low,
        kh_above_upper_low=acc.kh_above_upper_low, sp_writes_per_day=acc.sp_writes / days, slab_heat_kwh=acc.q_low_kwh,
        heater_cheap_kwh=acc.heater_band_kwh[0], heater_mid_kwh=acc.heater_band_kwh[1],
        heater_dear_kwh=acc.heater_band_kwh[2], heater_cost=acc.heater_cost, heater_cap_writes=acc.heater_writes,
        trace=acc.trace,
        hours=[(hr * 3600, float(np.mean(v)), float(np.mean(acc.hourly_house.get(hr) or [math.nan])),
                acc.hourly_heater_kwh.get(hr, 0.0)) for hr, v in sorted(acc.hourly_kw.items())],
    )  # fmt: skip


def table(rows: list[Metrics]) -> str:
    """Markdown table of the key metrics."""
    cols = ["policy", "total_adj", "total", "kwh", "heater_kwh", "kh_below_lower", "kh_below_floor", "mean_t", "min_t",
            "max_day_peak_kw", "writes_per_day", "max_doffset_per_hour", "p95_solve_ms", "end_t"]  # fmt: skip
    lines = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for m in rows:
        r = m.row()
        lines.append("| " + " | ".join(str(r[c]) for c in cols) + " |")
    return "\n".join(lines)


TWO_ZONE_COLS = ["policy", "total_adj", "total", "kwh", "slab_heat_kwh", "heater_kwh", "mean_t", "kh_below_lower",
                 "mean_t_low", "min_t_low", "kh_below_lower_low", "kh_above_upper_low", "writes_per_day",
                 "sp_writes_per_day", "p95_solve_ms"]  # fmt: skip


def table_two_zone(rows: list[Metrics]) -> str:
    lines = ["| " + " | ".join(TWO_ZONE_COLS) + " |", "|" + "---|" * len(TWO_ZONE_COLS)]
    for m in rows:
        r = m.row()
        lines.append("| " + " | ".join(str(r[c]) for c in TWO_ZONE_COLS) + " |")
    return "\n".join(lines)


HEATER_COLS = ["policy", "total_adj", "total", "tariff_cost", "kwh", "heater_kwh", "heater_cheap_kwh", "heater_mid_kwh",
               "heater_dear_kwh", "heater_cost", "min_t", "kh_below_lower", "kh_below_floor", "max_day_peak_kw",
               "writes_per_day", "heater_cap_writes", "p95_solve_ms"]  # fmt: skip


FIXED_COLS = ["policy", "total", "energy_cost", "tariff_cost", "day_peak_kw", "night_peak_kw", "heater_kwh",
              "heater_day_kwh", "heater_night_kwh", "kh_below_lower", "kh_below_floor", "min_t", "cap_emergencies",
              "cap_writes_per_day", "writes_per_day"]  # fmt: skip


def table_fixed(rows: list[Metrics]) -> str:
    """v0.4.6: the fixed daytime cap comparison."""
    lines = ["| " + " | ".join(FIXED_COLS) + " |", "|" + "---|" * len(FIXED_COLS)]
    for m in rows:
        r = {**m.row(), "cap_writes_per_day": round(m.heater_cap_writes / m.days, 2)}
        lines.append("| " + " | ".join(str(r[c]) for c in FIXED_COLS) + " |")
    return "\n".join(lines)


def table_heater(rows: list[Metrics]) -> str:
    lines = ["| " + " | ".join(HEATER_COLS) + " |", "|" + "---|" * len(HEATER_COLS)]
    for m in rows:
        r = m.row()
        lines.append("| " + " | ".join(str(r[c]) for c in HEATER_COLS) + " |")
    return "\n".join(lines)

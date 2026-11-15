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

    def row(self) -> dict:
        return {k: (round(float(v), 3) if isinstance(v, float) else v) for k, v in asdict(self).items()}


def finish(acc: Accumulator, policy: str, days: float, tariff_cost: float, end_t: float, target: float,
           c_total: float, solve_ms: list[float]) -> Metrics:  # fmt: skip
    total = acc.energy_cost + tariff_cost
    stored_kwh_el = (end_t - target) * c_total / COP_NOMINAL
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

"""Scenario catalogue; `days` is the full length, tests pass a shorter one for CI."""

from __future__ import annotations

from dataclasses import replace

from . import generators as gen
from .truth import LowerTruth, TruthParams
from .world import Scenario

SCENARIOS: dict[str, Scenario] = {
    "S1": Scenario(
        "S1_cold_volatile", days=14, weather=gen.COLD, price=gen.VOLATILE, model="matched", authority=3
    ),
    "S2": Scenario("S2_day1_prior", days=3, weather=gen.COLD, price=gen.VOLATILE, model="prior", authority=1),
    "S10": Scenario("S10_quiet_night", days=3, weather=gen.COLD, price=gen.VOLATILE, quiet=True, authority=3),
    "S12": Scenario("S12_dst", days=1, start=(2026, 10, 25), weather=gen.MILD, replan_min=60, authority=3),
    "S14": Scenario(
        "S14_hot_water",
        days=3,
        weather=gen.COLD,
        price=gen.VOLATILE,
        model="matched",
        authority=3,
        truth=TruthParams(
            hw_realistic=True,
            hw_rate=tuple(
                0.3 if h in (6, 7) else 0.6 if 15 <= h <= 18 else 0.25 if 19 <= h <= 21 else 0.04
                for h in range(24)
            ),
        ),
    ),
    # v0.4: upstairs radiators + a concrete-slab floor heating downstairs on the same supply; cheap night,
    # expensive evening
    "S20": Scenario(
        "S20_two_zone",
        days=3,
        weather=gen.COLD,
        price=gen.EVENING,
        model="matched",
        authority=3,
        truth=TruthParams(lower=LowerTruth(), cap_kw=8.0),
    ),
    "S13": Scenario("S13_mild_flat", days=3, weather=gen.MILD, price=gen.FLAT, model="matched", authority=3),
}


def get(name: str, days: float | None = None, **changes: object) -> Scenario:
    sc = SCENARIOS[name]
    return replace(sc, **({"days": days} if days is not None else {}), **changes)

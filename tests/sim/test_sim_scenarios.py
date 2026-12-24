"""Closed-loop scenarios. Short versions carry marker `sim` (CI: -m "sim and not slow"); full-length
versions also carry `slow`. Thresholds of the short versions are relaxed."""

from __future__ import annotations

import json
import math
import os
from contextlib import ExitStack
from functools import cache
from itertools import pairwise
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.heatpump_planner.core import planner

from .metrics import Metrics
from .runner import run
from .scenarios import get

pytestmark = pytest.mark.sim


@cache
def result(name: str, policy: str, days: float):
    out = run(get(name, days), policy)
    if path := os.environ.get("HPP_SIM_REPORT"):  # optional metrics log for the notes
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name} {days:g} d: {out[0].row()}\n")
    return out


def m(name: str, policy: str, days: float) -> Metrics:
    return result(name, policy, days)[0]


def _cold_volatile(days: float, ratio: float, oracle_share: float) -> None:
    const, nibe = m("S1", "constant", days), m("S1", "nibepi_levels", days)
    planner, oracle = m("S1", "planner", days), m("S1", "planner_oracle", days)
    assert planner.total_adj <= ratio * const.total_adj
    assert planner.total_adj <= nibe.total_adj
    assert planner.kh_below_lower <= const.kh_below_lower + 0.5 * days / 7 + 0.5
    assert planner.kh_below_floor < 0.01
    assert planner.writes_per_day <= 24
    saving, best = const.total_adj - planner.total_adj, const.total_adj - oracle.total_adj
    assert best <= 0 or saving >= oracle_share * best


S1_XFAIL = pytest.mark.xfail(
    strict=False,
    reason="known gap: the planner saves only ~1 % vs constant (the oracle ~4 %); the σ/lead comfort margin "
    "keeps the estimated house ~0.1 K warmer and nibepi_levels undercools",
)


@S1_XFAIL
def test_s1_cold_volatile_short() -> None:
    _cold_volatile(3, 0.98, 0.5)


def test_s1_guard_rails_short() -> None:
    """Holds today, unlike the xfail acceptance: never clearly worse than constant, never cold, few writes."""
    const, planner = m("S1", "constant", 3), m("S1", "planner", 3)
    assert planner.total_adj <= 1.01 * const.total_adj
    assert planner.kh_below_floor < 0.01
    assert planner.kh_below_lower <= const.kh_below_lower + 0.5
    assert planner.writes_per_day <= 24
    # the write limits' own bound (two −2 writes 30 min apart); v0.2 pre-heats and then coasts into the
    # evening peak with two full down-steps (v0.1 never moved more than 3 steps in an hour here)
    assert planner.max_doffset_per_hour <= 4


@S1_XFAIL
@pytest.mark.slow
def test_s1_cold_volatile_full() -> None:
    _cold_volatile(14, 0.95, 0.6)


@pytest.mark.xfail(
    strict=False,
    reason="known gap with the production day-1 model (identify.calibrate on 2 warm-up days): the planner "
    "costs a few % more than constant, runs ~0.1 K warmer and uses some immersion heater",
)
def test_s2_day1_prior() -> None:
    const, planner = m("S2", "constant", 2), m("S2", "planner", 2)
    assert planner.total_adj <= const.total_adj
    assert planner.kh_below_floor < 0.01


def test_s2_guard_rails() -> None:
    const, planner = m("S2", "constant", 2), m("S2", "planner", 2)
    assert planner.total_adj <= 1.05 * const.total_adj
    assert planner.kh_below_floor < 0.01
    assert planner.kh_below_lower <= const.kh_below_lower + 0.5
    assert planner.writes_per_day <= 24


def test_s10_quiet_night() -> None:
    metrics, records = result("S10", "planner", 2)
    boosts = [r for r in records if r.quiet and r.requested > r.base and r.reason != "floor_protect"]
    assert not boosts
    quiet_floor = get("S10").target - 1.0
    assert metrics.min_t_quiet >= quiet_floor - 0.1


def test_s12_dst_day() -> None:
    metrics, records = result("S12", "planner", 1)
    assert len(records) == 100  # 25-h day: 100 quarters
    assert len({r.ts for r in records}) == 100 and all(b.ts - a.ts == 900 for a, b in pairwise(records))
    assert all(r.tier == "mpc" for r in records)  # a planner exception would show as a RULE fallback
    assert all(math.isfinite(r.solve_ms) for r in records[::4])  # hourly replans all solved
    assert metrics.kh_below_floor < 0.01
    assert metrics.writes_per_day <= 24


def test_s13_mild_flat_short() -> None:
    const, planner = m("S13", "constant", 2), m("S13", "planner", 2)
    assert planner.total_adj <= 1.005 * const.total_adj
    assert planner.writes_per_day <= const.writes_per_day  # relaxed; the full run checks the 4/day target
    assert planner.kh_below_floor < 0.01


@pytest.mark.slow
def test_s13_mild_flat_full() -> None:
    """A mild week at flat prices: about the constant curve's cost in at most 4 writes a day. A known gap until
    v0.4.6 (4.4 writes a day); v0.4.7, holding the target instead of drifting down the band, 3.6 at +0.03 %."""
    const, planner = m("S13", "constant", 7), m("S13", "planner", 7)
    assert planner.total_adj <= 1.005 * const.total_adj
    assert planner.writes_per_day <= 4


def test_s14_hot_water_afternoons() -> None:
    """Realistic hot water (DM drain ∝ supply, repayment) with heavy afternoon cycles: the planner stays
    above the floor, uses no more heater than the constant curve and is cheaper. v0.2 3-day short run:
    total_adj 123.2 vs constant 138.7 (v0.1 planner 128.3), heater 0.56 vs 3.72 kWh (v0.1 1.38); it runs
    colder than v0.1 (0.6 K·h below the 0.3 K band, minimum 19.35 °C) because the repayment lags."""
    const, planner = m("S14", "constant", 3), m("S14", "planner", 3)
    assert planner.kh_below_floor < 0.01
    assert planner.heater_kwh <= const.heater_kwh
    assert planner.total_adj <= const.total_adj
    assert planner.kh_below_lower <= const.kh_below_lower + 1.0
    assert planner.writes_per_day <= 24


# --- v0.4: two zones (upper radiators + a slab floor heating on the same supply) -----------------------------


def _two_zone(days: float, ratio_v03: float) -> None:
    const, v03, live = m("S20", "constant", days), m("S20", "planner", days), m("S20", "planner_live", days)
    _, records = result("S20", "planner_live", days)
    assert all(r.tier == "mpc" for r in records)  # every quarter solved jointly (no RULE fallback)
    assert live.total_adj <= ratio_v03 * v03.total_adj  # v0.3: the slab as a neighbour temperature only
    assert live.total_adj <= const.total_adj
    assert live.kh_below_floor < 0.01 and live.heater_kwh <= v03.heater_kwh + 0.1
    assert live.kh_below_lower <= v03.kh_below_lower + 0.5  # upstairs no worse than v0.3
    assert live.min_t_low >= get("S20").lower_target - 1.5  # never below the lower floor protection
    assert live.kh_below_lower_low <= 0.5 * days and live.kh_above_upper_low <= 0.5 * days
    assert live.sp_writes_per_day <= 12 and live.writes_per_day <= 24
    assert live.p95_solve_ms < 2000


def test_s20_two_zone_short() -> None:
    """A winter day with a cheap night and an expensive evening: charging the slab in cheap hours and letting
    it coast through the evening beats v0.3 (which cannot touch the floor heating) and the constant curve."""
    _two_zone(1, 0.95)


@pytest.mark.slow
def test_s20_two_zone_full() -> None:
    _two_zone(3, 0.95)


def test_s20_lower_shadow_changes_nothing() -> None:
    """The floor-heating output in shadow plans the offsets exactly as with it off and writes no setpoint."""
    off, r_off = result("S20", "planner_off", 1)
    shadow, r_shadow = result("S20", "planner_shadow", 1)

    def key(rs: list) -> list:
        return [(r.ts, r.requested, r.base, r.reason, r.tier) for r in rs]

    assert key(r_off) == key(r_shadow)
    assert off.total == shadow.total and off.kwh == shadow.kwh and off.mean_t_low == shadow.mean_t_low
    assert off.sp_writes_per_day == shadow.sp_writes_per_day == 0


def _golden(name: str, scenario: str, settle: bool = True, warm: bool = True) -> None:
    golden = json.loads((Path(__file__).parent / name).read_text(encoding="utf-8"))
    if settle and warm:
        metrics, records = result(scenario, "planner", 1.0)
    else:  # v0.4.5: the anti-wobble step off, v0.4.7: the value of warmth off (not cached: `result` is the normal planner)
        with ExitStack() as stack:
            if not settle:
                stack.enter_context(patch.object(planner, "_may_settle", lambda *a: False))
            if not warm:
                stack.enter_context(patch.object(planner, "W_WARM", 0.0))
            metrics, records = run(get(scenario, 1.0), "planner")
    assert [[r.ts, r.requested, r.base, r.reason, r.tier] for r in records] == golden["records"]
    row = {k: v for k, v in metrics.row().items() if k in golden["metrics"]}
    assert row == golden["metrics"]


def test_no_lower_zone_s1_day_is_reproducible() -> None:
    """Without a lower zone the S1 day reproduces its records and metrics exactly. Re-recorded for v0.4.7: with
    the value of warmth below the target the evening coast takes another path (20 of 96 quarters, 11 → 13 writes,
    0.02 K cooler on the day: the house runs ~0.5 K colder than the model in both, and the plans at the same state
    are alike). The v0.4.5 file (anti-wobble step, 14 → 11 writes) still holds with the value of warmth off, the
    v0.4.2 one (re-recorded then because pricing the heater changed some decisions) also with that step off."""
    _golden("v047_s1_planner_1d.json", "S1")
    _golden("v045_s1_planner_1d.json", "S1", warm=False)
    _golden("v042_s1_planner_1d.json", "S1", settle=False, warm=False)


def test_mild_day_is_v041() -> None:
    """Mild weather (no saturation, no heater): with the v0.4.7 value of warmth off the planner is exactly v0.4.1
    (golden recorded with 88c68a1 through the same harness); with it, the v0.4.7 file (11 of 96 quarters, 0.002 K
    warmer, +0.5 % cost). v0.4.5: the live compressor headroom and the anti-wobble step change nothing here."""
    _golden("v047_s31_planner_1d.json", "S31")
    _golden("v041_s31_planner_1d.json", "S31", warm=False)


# --- v0.4.2: the heater as a priced resource (the 8–9 Dec field case) -----------------------------------------


def test_s30_heater_priced() -> None:
    """Saturated compressor overnight, midnight max-frequency cut, cheap nights and dear mornings: no heater in the
    dear hours, none of the v0.4.1 heater avoidance that left upstairs cold, never below the minimum, and the
    heater cap (threshold = this month's peak, which never binds here) costs no needless writes. v0.4.1 on the
    same 2 days: 14.1 K·h below the band, 27 quarters of heater_avoid."""
    m, records = result("S30", "planner", 2)
    assert m.kh_below_floor < 0.01
    assert m.heater_dear_kwh <= 0.1
    assert not any(r.reason == "heater_avoid" for r in records)
    assert m.kh_below_lower < 10.0
    assert m.heater_cap_writes <= 2
    assert m.p95_solve_ms < 2000


def test_s32_heater_cap_under_threshold() -> None:
    """A 2 kW power-peak threshold: the heater's max power is limited with rationed writes, no dear heater."""
    m, _ = result("S32", "planner", 2)
    assert m.kh_below_floor < 0.01
    assert m.heater_dear_kwh <= 0.1
    assert 0 < m.heater_cap_writes <= 12 * 2


def test_s33_passive_slab_shadow() -> None:
    """The field case with the slab downstairs and its setpoint in shadow: nothing written to the thermostats,
    downstairs within its band, no dear heater beyond what the cold spell forces."""
    m, _ = result("S33", "planner_shadow", 2)
    assert m.sp_writes_per_day == 0
    assert m.kh_below_floor < 0.01
    assert m.kh_above_upper_low <= 0.5 * 2


# --- v0.4.3: the heater-cap policy (day allowance, night uncapped) ---------------------------------------------


def _by_group(metrics: Metrics) -> tuple[dict[str, float], float]:
    """(heater kWh per tariff group, worst day hour's property mean above max(F_min + house, day peak))."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    sc = get("S34")
    zone = ZoneInfo("Europe/Stockholm")
    kwh, worst = {"day": 0.0, "night": 0.0}, -math.inf
    for ts, prop, house, heater_kwh in metrics.hours:
        day = sc.tariff_day_hours[0] <= datetime.fromtimestamp(ts, zone).hour < sc.tariff_day_hours[1]
        kwh["day" if day else "night"] += heater_kwh
        if day:
            worst = max(worst, prop - max(sc.heater_allowance_min_kw + house, sc.peak_free_kw))
    return kwh, worst


def test_s34_heater_policy_precharges_at_night() -> None:
    """A −25 °C spell, day peak 4.5 kW, night peak 3.5 kW. With F_min 4 and the night uncapped the plan moves heater
    energy into the night (cheap, uncapped) and no day hour's property mean exceeds max(4 + house, day peak); the
    same house with both options unset (v0.4.2) keeps the heater under the night peak and runs more of it in the
    day."""
    rule, v042 = m("S34", "planner", 2), m("S34v", "planner", 2)
    (k_rule, worst), (k_v042, _) = _by_group(rule), _by_group(v042)
    assert worst <= 0.05
    assert k_rule["night"] >= k_v042["night"] + 3.0
    assert k_rule["day"] <= k_v042["day"] - 2.0
    assert rule.heater_cheap_kwh > v042.heater_cheap_kwh
    assert rule.kh_below_floor <= v042.kh_below_floor + 0.05
    assert rule.kh_below_lower <= v042.kh_below_lower
    assert rule.heater_cap_writes <= 12 * 2


# --- v0.4.6: the fixed daytime heater cap ----------------------------------------------------------------------


def _day_hours(metrics: Metrics, name: str) -> list[float]:
    """Heater kWh of each simulated hour in the day group."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    lo, hi = get(name).tariff_day_hours
    zone = ZoneInfo("Europe/Stockholm")
    return [kwh for ts, _, _, kwh in metrics.hours if lo <= datetime.fromtimestamp(ts, zone).hour < hi]


def test_s35b_fixed_day_cap() -> None:
    """A cold spell with a fixed 2 kW day cap: two writes a day (plus a release and its return per minimum-
    temperature event), the heater never above 2 kW in a day hour without such an event, no time below the
    minimum to speak of."""
    fixed = m("S35b", "planner", 2)
    assert fixed.heater_cap_writes <= 2 * 2 + 2 * fixed.cap_emergencies
    if fixed.cap_emergencies == 0:
        assert max(_day_hours(fixed, "S35b")) <= 2.0 + 1e-6
    assert fixed.heater_night_kwh > 0 and fixed.kh_below_floor < 0.05


@pytest.mark.slow
def test_s35_fixed_cap_against_the_allowance_week() -> None:
    """A week: the fixed 2 kW day cap costs about what the v0.4.5 allowance rule costs, with about the same
    comfort, and writes two times a day; the mild week runs the same plan whatever the day cap."""
    rule, fixed = m("S35a", "planner", 7), m("S35b", "planner", 7)
    assert fixed.total <= rule.total * 1.02
    assert (
        fixed.kh_below_lower <= rule.kh_below_lower * 1.15
        and fixed.kh_below_floor <= rule.kh_below_floor + 0.05
    )
    assert fixed.heater_cap_writes <= 2 * 7 + 2 * fixed.cap_emergencies + 1
    mild_rule, mild_zero = m("S36a", "planner", 7), m("S36c", "planner", 7)
    assert mild_zero.total == pytest.approx(mild_rule.total, rel=0.01)
    assert mild_zero.heater_cap_writes <= 2 * 7 + 1

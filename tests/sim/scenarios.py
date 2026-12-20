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
    # v0.4.2 field case (8–9 Dec): an exhaust-air pump saturated overnight at −5…−7 °C, its max frequency cut
    # around midnight, the heater starting at −1060 DM (learned −850) in 0.5 kW steps per 50 DM, cheap 23–06,
    # dear 07–10 and 16–19, this month's peak 6.4 kW. Starts at 18:00 with DM already at −390.
    "S30": Scenario(
        "S30_saturated_heater",
        days=2,
        start=(2026, 12, 7),
        weather=gen.FIELD_COLD,
        price=gen.FIELD_DEC,
        model="matched",
        authority=3,
        target=20.5,
        comfort_min_below=1.7,
        model_heater_start=-850.0,
        peak_free_kw=6.4,
        heater_cap=True,
        start_dm=-390.0,
        truth=TruthParams(
            cap_kw=2.9,
            night_factor=0.78,
            night_hours=(22, 6),
            dip_hours=(0, 2),
            dip_factor=0.55,
            heater_start=-1060.0,
            heater_dm_per_step=50.0,
            heater_steps=13,
            heater_step_kw=0.5,
            internal=0.35,
        ),
    ),
    # v0.4.2: as S30 with an "Effekttak" (power-peak threshold) of 2.0 kW set below this month's peak, so the
    # heater's max power is what keeps the night's hourly means under it
    "S32": Scenario(
        "S32_heater_cap",
        days=2,
        start=(2026, 12, 7),
        weather=gen.FIELD_COLD,
        price=gen.FIELD_DEC,
        model="matched",
        authority=3,
        target=20.5,
        comfort_min_below=1.7,
        model_heater_start=-850.0,
        peak_free_kw=6.4,
        heater_cap=True,
        heater_cap_threshold_kw=2.0,
        start_dm=-390.0,
        truth=TruthParams(
            cap_kw=2.9,
            night_factor=0.78,
            night_hours=(22, 6),
            dip_hours=(0, 2),
            dip_factor=0.55,
            heater_start=-1060.0,
            heater_dm_per_step=50.0,
            heater_steps=13,
            heater_step_kw=0.5,
            internal=0.35,
        ),
    ),
    # v0.4.2 WP3: the field case with the concrete-slab floor heating downstairs on the same supply, its
    # setpoint output in shadow (passive storage: thermostats at a fixed setpoint)
    "S33": Scenario(
        "S33_saturated_slab_shadow",
        days=2,
        start=(2026, 12, 7),
        weather=gen.FIELD_COLD,
        price=gen.FIELD_DEC,
        model="matched",
        authority=3,
        target=20.5,
        lower_target=20.8,
        comfort_min_below=1.7,
        model_heater_start=-850.0,
        peak_free_kw=6.4,
        start_dm=-390.0,
        truth=TruthParams(
            lower=LowerTruth(),
            cap_kw=7.6,
            night_factor=0.78,
            night_hours=(22, 6),
            dip_hours=(0, 2),
            dip_factor=0.55,
            heater_start=-1060.0,
            heater_dm_per_step=50.0,
            heater_steps=13,
            heater_step_kw=0.5,
            internal=0.35,
        ),
    ),
    # v0.4.3: the field house in a harder cold snap (−25 °C), so the heater runs day and night, with a day/night
    # power tariff (day 06–23, this month's day peak 4.5 kW, night peak 3.5 kW) and the heater-cap policy: the heat
    # pump may draw max(4 kW, day peak − house) in the day, the heater is free at night. S34v: the same with both
    # options unset (v0.4.2: the heater kept under each group's peak).
    "S34": Scenario(
        "S34_heater_policy",
        days=2,
        start=(2026, 12, 7),
        weather=gen.SPELL_25,
        price=gen.FIELD_DEC,
        model="matched",
        authority=3,
        target=20.5,
        comfort_min_below=1.7,
        model_heater_start=-850.0,
        peak_free_kw=4.5,
        peak_night_kw=3.5,
        tariff_day_hours=(6, 23),
        heater_cap=True,
        heater_allowance_min_kw=4.0,
        heater_night_uncapped=True,
        start_dm=-390.0,
        truth=TruthParams(
            cap_kw=2.9,
            night_factor=0.78,
            night_hours=(22, 6),
            dip_hours=(0, 2),
            dip_factor=0.55,
            heater_start=-1060.0,
            heater_dm_per_step=50.0,
            heater_steps=13,
            heater_step_kw=0.5,
            internal=0.35,
        ),
    ),
    # v0.4.2 regression: mild, no saturation, no heater
    "S31": Scenario(
        "S31_mild_volatile", days=2, weather=gen.MILD, price=gen.VOLATILE, model="matched", authority=3
    ),
    "S13": Scenario("S13_mild_flat", days=3, weather=gen.MILD, price=gen.FLAT, model="matched", authority=3),
}
SCENARIOS["S34v"] = replace(
    SCENARIOS["S34"], name="S34v_heater_v042", heater_allowance_min_kw=None, heater_night_uncapped=False
)
# v0.4.6: the fixed daytime heater cap. The S34 house for a week, the day group 06–23 charged 45 per kW and the
# night 12 per kW (this month's peaks 4.5 / 3.5 kW so far). S35a: the v0.4.5 rule (F_min 4, night uncapped);
# S35b: a fixed 2 kW day cap; S35c: fixed 0 kW (heater only at night). S36a–c: the same in a mild winter week.
SCENARIOS["S35a"] = replace(
    SCENARIOS["S34"], name="S35a_cold_week_allowance", days=7, weather=gen.COLD_WEEK, peak_rate=45.0,
    peak_rate_night=12.0, start_dm=-200.0,
)  # fmt: skip
SCENARIOS["S35b"] = replace(SCENARIOS["S35a"], name="S35b_cold_week_fixed_2", heater_day_fixed_kw=2.0)
SCENARIOS["S35c"] = replace(SCENARIOS["S35a"], name="S35c_cold_week_fixed_0", heater_day_fixed_kw=0.0)
SCENARIOS["S36a"] = replace(
    SCENARIOS["S35a"], name="S36a_mild_week_allowance", weather=gen.MILD_WEEK, start_dm=0.0
)
SCENARIOS["S36b"] = replace(SCENARIOS["S36a"], name="S36b_mild_week_fixed_2", heater_day_fixed_kw=2.0)
SCENARIOS["S36c"] = replace(SCENARIOS["S36a"], name="S36c_mild_week_fixed_0", heater_day_fixed_kw=0.0)


def get(name: str, days: float | None = None, **changes: object) -> Scenario:
    sc = SCENARIOS[name]
    return replace(sc, **({"days": days} if days is not None else {}), **changes)

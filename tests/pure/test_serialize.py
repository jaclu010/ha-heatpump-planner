"""Round trip of every dataclass in core/types.py through JSON; numpy arrays as base64 float32."""

from __future__ import annotations

import dataclasses
import inspect
import json
import math
from dataclasses import dataclass
from typing import Any

import numpy as np
import pytest

from custom_components.heatpump_planner.core import types as t
from custom_components.heatpump_planner.core.serialize import decode_array, dump, encode_array, load

NAN = math.nan
INF = math.inf

HOUSE = t.HouseParams(a=0.0113, b=0.0137, c=3e-4, d=0.05, w=0.001, e=0.0)
CURVE = t.CurveParams(
    beta0=28.0, s=0.5, g=1.6, tau_f_h=3.0, ts_min=20.0, ts_max=55.0, bias_tau_h=INF, prior_only=True
)
ELEC = t.ElecParams(
    p0=0.03, k_e=0.05, gamma=0.03, gamma_out=0.0, eta=0.3, u_cap_ref=INF,
    cap_factor=(1.0,) * 6 + (0.67,) * 18, p_hw=1.5, cop_ref=3.0,
)  # fmt: skip
DM = t.DmParams(
    enabled=True, heater_start=-700.0, heater_hyst=100.0, k_cap=60.0, k_hw=60.0, k_rec=60.0,
    dm_max=100.0, heater_step_kw=0.5, heater_steps=6,
)  # fmt: skip
METRICS = t.FitMetrics(
    rows=1344, valid_hours=300.5, rmse_dz=0.08, bias=-0.01, skill=0.4, rel_se_b=0.2, excited_days=5,
    q_indoor=0.3, report_interval_h=6.5, curve_rmse=0.4, curve_residual_shift=NAN, rejected=("elec: box",),
)  # fmt: skip
FIT = t.ModelFit(
    house=HOUSE, curve=CURVE, elec=ELEC, dm=DM, hw_profile=(0.05,) * 24, metrics=METRICS,
    confidence=0.45, trust=t.TrustLevel.MEDIUM, source="fit", fitted_at=1_763_100_000,
)  # fmt: skip
PRICES = t.PriceSeries(
    start=1_763_078_400, total=(1.2, 2.5, -0.1, 3.0), spot=(NAN, NAN, -0.2, 2.0),
    estimated=(False, False, False, True), source=("primary", "fallback", "primary", "estimate"),
    currency="SEK", fetched_at=1_763_078_000, known_until=1_763_081_100,
)  # fmt: skip
WEATHER = t.WeatherSeries(
    start=1_763_078_400, t_out=(-2.0, -3.5), wind=(3.0, 4.5), ghi=(0.0, 12.5), cloud=(NAN, 80.0),
    ghi_estimated=False, source="open_meteo", fetched_at=1_763_078_000,
)  # fmt: skip
COMFORT = t.ComfortSchedule(
    start=1_763_078_400, target=(20.0, 19.0), lower=(19.7, 18.7), upper=(21.0, 20.0), floor=(18.5, 18.5),
    quiet=(False, True), ramp=(False, False),
)  # fmt: skip
SETTINGS = t.PlannerSettings(
    offset_min=-3, offset_max=3, offset_step=1.0, fallback_offset=0, authority=1, max_authority=3,
    up_per_block=1, down_per_block=2, switch_cost=0.03, switch_cost_per_step=0.015, flex_scale=1.0,
    horizon_h=36, fine_zone_h=6.0, fine_block_min=30, max_supply_c=55.0, quiet_no_boost=True,
    robust_check=True, dm_margin=100.0,
)  # fmt: skip
HW = t.HwBlock(start=1_763_100_000, end=1_763_103_600, kwh=1.5, planned_at=1_763_090_000, locked=False)
TARIFF_GROUP = t.TariffGroup(
    name="day", rate=50.0, windows=((420, 1320, 0b0011111, 0xFFF),), top_n=3, distinct_days=True, weight=1.0
)
TARIFF_CTX = t.TariffContext(
    group_of_slot=("day", None), base_kw=(0.8, 0.6), free_cap={"day": 4.2}, rate={"day": 50.0},
    top_n={"day": 1}, weight={"day": 1.0}, interval_s=3600,
)  # fmt: skip
PLAN_INPUTS = t.PlanInputs(
    now=1_763_078_400, tz="Europe/Stockholm", deadline_s=8.0, t_in=20.1, t_in_sigma=0.15,
    t_out_meas=None, ts_now=31.5, ts_now_kind="calculated", offset_now=-1.0, t_out_f_now=-2.0,
    dm_now=-450.0, heater_kw_now=0.0, hw_now=False, t_adj_now=None, prices=PRICES, weather=WEATHER,
    comfort=COMFORT, model=FIT, settings=SETTINGS, hw_share=(0.05, 0.05), hw_blocks=(HW,),
    tariff=TARIFF_CTX, lead_margin=(0.0, 0.01), p_ref=1.2, prev_plan_offsets=((1_763_078_400, -1),),
)  # fmt: skip
BLOCK = t.PlannedBlock(
    start=1_763_078_400, end=1_763_080_200, offset=1, base_offset=0, ts=33.0, t_in_end=20.2, t_in_min=20.0,
    e_kwh=0.6, heater_kwh=0.0, dm_end=None, price=1.2, price_estimated=False, cost=0.72, target=20.0,
    lower=19.7, quiet=False, hw=False, reason=t.Reason.PREHEAT_CHEAP,
)  # fmt: skip
PLAN = t.PlanResult(
    created=1_763_078_400, tier=t.ControlTier.MPC, blocks=(BLOCK,), trajectory=((1_763_079_300, 20.1),),
    requested_offset=1, neutral_offset=-0.4, authority=1, reason=t.Reason.PREHEAT_CHEAP,
    explanation="Preheating", explain_vars={"price": 1.2, "until": "06:00", "odd": "nan"},
    expected_cost=10.0, baseline_cost=11.0, comfort_cost=0.1, tariff_cost=0.0, expected_cost_24h=7.0,
    baseline_cost_24h=7.5, degree_hours_below=0.0, heater_kwh=0.0, min_dm=None, caps={"day": 4.2},
    solves=1, solve_ms=120.5, truncated=False, warnings=(),
)  # fmt: skip
LOWER_P = t.LowerZoneParams(
    k_w=0.5, k_f=1.0, c_slab=4.5, c_room=1.5, ua=0.08, k_c=0.15, gain=0.3, g_min=0.125, band=0.5,
    identified=True, trust=t.TrustLevel.LOW, rmse=0.2, skill=0.3, kappa=0.16, fitted_at=1_790_000_000,
)  # fmt: skip
LOWER_IN = t.LowerZoneInputs(
    t_low=20.8, t_low_sigma=0.1, t_slab=None, g_now=0.4, setpoint_now=20.0, target=20.0, band_below=0.8,
    band_above=0.8, floor=18.5, sp_min=18.0, sp_max=23.0, sp_step=0.5, deltas=(-0.5, 0.0, 0.5), block_h=2.0,
    min_interval_s=3600, max_writes_day=12, switch_cost=0.05, joint=True, last_write_ts=None,
    writes_24h=(1_763_000_000,), prev_setpoints=((1_763_078_400, 20.5),),
)  # fmt: skip
LOWER_PLAN = t.LowerPlan(
    setpoint=20.5, reason=t.Reason.CHARGE_SLAB_CHEAP, joint=True, blocks=((1_763_078_400, 1_763_085_600, 20.5),),
    trajectory=((1_763_079_300, 20.8),), slab=((1_763_079_300, 24.1),), kwh_heat_24h=30.2,
    degree_hours_below=0.0, target=20.0, t_low=20.8, t_slab=24.0, values={"price": 1.2},
)  # fmt: skip
LIMITS = t.WriteLimits(
    min_interval_s=1800, emergency_interval_s=600, up_per_write=1, down_per_write=2, daily_budget=24,
    startup_grace_s=300, external_hold_s=3600, user_hold_s=10800,
)  # fmt: skip

SAMPLES: dict[type, Any] = {
    t.Reading: t.Reading(value=None, health=t.Health.MISSING, age_s=None, entity_id="sensor.x"),
    t.RawPrice: t.RawPrice(start=0, end=900, value=-0.05),
    t.PriceSeries: PRICES,
    t.WeatherSeries: WEATHER,
    t.ProviderStatus: t.ProviderStatus(
        ok=False, last_success=None, last_attempt=5, last_error="timeout", next_attempt=65, horizon_end=None
    ),
    t.ComfortSchedule: COMFORT,
    t.HouseParams: HOUSE,
    t.CurveParams: CURVE,
    t.ElecParams: ELEC,
    t.DmParams: DM,
    t.FitMetrics: METRICS,
    t.ModelFit: FIT,
    t.SensorEstimate: t.SensorEstimate(
        entity_id="sensor.a", t=20.3, p=0.04, y_last=20.4, ts_last=None, q=0.1, q_r=0.3
    ),
    t.EstimatorState: t.EstimatorState(
        sensors=(t.SensorEstimate("sensor.a", 20.3, 0.04, None, None, 0.1, 0.3),), d=0.0, p_d=1e-5, ts=9
    ),
    t.HwBlock: HW,
    t.TariffGroup: TARIFF_GROUP,
    t.TariffSpec: t.TariffSpec(interval_min=60, groups=(TARIFF_GROUP,)),
    t.PeakState: t.PeakState(
        period="2026-11",
        peaks={"day": ((1_763_078_400, 5.2), (1_763_000_000, 4.9)), "night": ()},
        prev_period_nth={"day": 4.0},
    ),
    t.TariffContext: TARIFF_CTX,
    t.PlannerSettings: SETTINGS,
    t.PlanInputs: PLAN_INPUTS,
    t.PlannedBlock: BLOCK,
    t.PlanResult: PLAN,
    t.WriteLimits: LIMITS,
    t.LowerZoneParams: LOWER_P,
    t.LowerZoneInputs: LOWER_IN,
    t.LowerPlan: LOWER_PLAN,
    t.HeaterInputs: t.HeaterInputs(
        nominal_kw=6.5, step_kw=0.5, min_kw=0.0, current_kw=None, threshold_kw=6.4
    ),
    t.HeaterPlan: t.HeaterPlan(
        kwh_24h=2.5,
        cost_24h=2.25,
        kwh_by_band=(2.0, 0.5, 0.0),
        planned_now=True,
        cap_now=4.5,
        cap_reason=t.Reason.HEATER_CAP_PEAK,
        caps=((0, 900, 4.5), (900, 3600, 6.5)),
        peak_kw=6.3,
        peak_uncapped_kw=None,
        threshold_kw=6.4,
    ),
    t.SettleInfo: t.SettleInfo(kind="history", current=-1, alternative=0, held=-1, gain=0.03, window_h=3.0),
    t.GuardInputs: t.GuardInputs(
        now=1,
        mode=t.Mode.LIVE,
        tier=t.ControlTier.RULE,
        requested=1,
        current=None,
        output_available=True,
        entity_min=-10.0,
        entity_max=10.0,
        entity_step=1.0,
        settings=SETTINGS,
        limits=LIMITS,
        last_write_ts=None,
        last_write_value=-1.0,
        writes_last_24h=3,
        ready_since=0,
        lockout_until=None,
        external_hold_until=None,
        override_value=None,
        base_now=0,
        t_in=None,
        t_in_sigma=0.2,
        floor_now=18.5,
        dm=-300.0,
        heater_start=None,
        dm_guard_margin=50.0,
        heater_on=None,
        ts_pred_for={-1: 30.5, 0: 32.0, 1: 33.6},
    ),
    t.WriteDecision: t.WriteDecision(
        write=False, value=None, target_value=1, reason=t.Reason.MIN_INTERVAL, emergency=False, notes=("a",)
    ),
    t.DecisionRecord: t.DecisionRecord(
        ts=1,
        mode=t.Mode.SHADOW,
        tier=t.ControlTier.HOLD,
        requested=0,
        written=None,
        current=-1.0,
        reason=t.Reason.INDOOR_UNKNOWN,
        guard_reason=t.Reason.SHADOW,
        t_in=None,
        sigma=INF,
        target=20.0,
        price=None,
        health={"indoor": "stale"},
        explanation="",
    ),
}


def assert_same(a: Any, b: Any, path: str = "") -> None:
    """Deep equality that also checks exact types (tuple vs list, enum vs str) and treats NaN == NaN."""
    assert type(a) is type(b), f"{path}: {type(a).__name__} != {type(b).__name__}"
    if dataclasses.is_dataclass(a):
        for f in dataclasses.fields(a):
            assert_same(getattr(a, f.name), getattr(b, f.name), f"{path}.{f.name}")
    elif isinstance(a, dict):
        assert list(a) == list(b), path
        for k in a:
            assert type(k) is type(next(x for x in b if x == k)), f"{path}[{k!r}] key type"
            assert_same(a[k], b[k], f"{path}[{k!r}]")
    elif isinstance(a, (tuple, list)):
        assert len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b, strict=True)):
            assert_same(x, y, f"{path}[{i}]")
    elif isinstance(a, float) and math.isnan(a):
        assert math.isnan(b), path
    else:
        assert a == b, f"{path}: {a!r} != {b!r}"


def roundtrip(cls: type, obj: Any) -> Any:
    text = json.dumps(dump(obj), allow_nan=False)  # strictly JSON-safe
    return load(cls, json.loads(text))


def test_every_types_dataclass_has_a_sample() -> None:
    classes = {
        obj for _, obj in inspect.getmembers(t, inspect.isclass)
        if dataclasses.is_dataclass(obj) and obj.__module__ == t.__name__
    }  # fmt: skip
    assert classes == set(SAMPLES)


@pytest.mark.parametrize("cls", list(SAMPLES), ids=lambda c: c.__name__)
def test_roundtrip(cls: type) -> None:
    obj = SAMPLES[cls]
    back = roundtrip(cls, obj)
    assert_same(obj, back)


def test_enum_and_special_float_encoding() -> None:
    data = dump(SAMPLES[t.DecisionRecord])
    assert data["mode"] == "shadow" and data["reason"] == "indoor_unknown" and data["sigma"] == "inf"
    assert dump(FIT)["trust"] == 2
    assert dump(PRICES)["spot"][:2] == ["nan", "nan"]
    assert dump(-INF) == "-inf"
    assert dump({1: 2.0}) == {"1": 2.0}


def test_union_str_float_prefers_declared_order() -> None:
    back = roundtrip(t.PlanResult, PLAN)
    assert back.explain_vars == {"price": 1.2, "until": "06:00", "odd": "nan"}


def test_missing_field_uses_default_and_unknown_keys_ignored() -> None:
    @dataclass(frozen=True)
    class Extended:
        a: int
        added: float = 1.5

    assert load(Extended, {"a": 1, "legacy": "x"}) == Extended(1, 1.5)
    with pytest.raises(KeyError):
        load(t.RawPrice, {"start": 0, "end": 900})


@pytest.mark.parametrize(
    ("cls", "data"),
    [
        (t.RawPrice, {"start": "0", "end": 900, "value": 1.0}),
        (t.RawPrice, {"start": 0.5, "end": 900, "value": 1.0}),
        (t.RawPrice, {"start": True, "end": 900, "value": 1.0}),
        (t.RawPrice, {"start": 0, "end": 900, "value": "abc"}),
        (t.Reading, {"value": 1.0, "health": "bogus", "age_s": None, "entity_id": None}),
        (t.TariffSpec, {"interval_min": 30, "groups": []}),
        (t.HwBlock, [1, 2, 3]),
    ],
)
def test_load_rejects_bad_data(cls: type, data: Any) -> None:
    with pytest.raises((ValueError, TypeError, KeyError)):
        load(cls, data)


def test_numpy_base64_float32() -> None:
    a = np.array([[1.5, -2.25, np.nan], [0.1, 1e6, np.inf]])
    enc = dump(a)
    assert set(enc) == {"b64", "shape"} and enc["shape"] == [2, 3]
    assert len(enc["b64"]) == 32  # 6 × 4 bytes, base64
    back = load(np.ndarray, json.loads(json.dumps(enc)))
    assert back.shape == (2, 3) and back.dtype == np.float64
    np.testing.assert_array_equal(back, a.astype(np.float32).astype(float))
    np.testing.assert_array_equal(decode_array(encode_array(np.arange(4))), [0.0, 1.0, 2.0, 3.0])


def test_numpy_inside_dataclass_and_scalars() -> None:
    @dataclass(frozen=True)
    class Trace:
        T: np.ndarray
        dm: np.ndarray | None

    tr = Trace(T=np.linspace(19.0, 21.0, 5), dm=None)
    back = load(Trace, json.loads(json.dumps(dump(tr))))
    np.testing.assert_allclose(back.T, tr.T, rtol=1e-6)
    assert back.dm is None
    assert dump(np.float32(1.5)) == 1.5 and dump(np.int64(3)) == 3 and dump(np.bool_(True)) is True


def test_unsupported_type_raises() -> None:
    with pytest.raises(TypeError):
        dump(object())


def test_v03_data_loads_with_v04_defaults() -> None:
    """Stored v0.3 model and plan (no lower-zone fields) load; the new fields take their defaults."""
    model = dump(FIT)
    plan = dump(PLAN)
    assert "lower" in model and "lower" in plan
    del model["lower"], plan["lower"]
    for b in plan["blocks"]:
        del b["setpoint_low"], b["t_low_end"]
    assert load(t.ModelFit, model).lower is None
    loaded = load(t.PlanResult, plan)
    assert loaded.lower is None and loaded.blocks[0].setpoint_low is None


def test_v04_model_and_plan_round_trip() -> None:
    fit = dataclasses.replace(FIT, lower=LOWER_P)
    assert load(t.ModelFit, json.loads(json.dumps(dump(fit)))).lower == LOWER_P
    plan = dataclasses.replace(PLAN, lower=LOWER_PLAN)
    back = load(t.PlanResult, json.loads(json.dumps(dump(plan))))
    assert back.lower == LOWER_PLAN
    # v0.4.7: a lower fit stored by v0.4.6 has no κ and no fit time
    old = json.loads(json.dumps(dump(fit)))
    del old["lower"]["kappa"], old["lower"]["fitted_at"]
    lower = load(t.ModelFit, old).lower
    assert math.isnan(lower.kappa) and lower.fitted_at == 0 and lower.identified

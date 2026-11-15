"""Synthetic PlanInputs / ModelFit builders for the planner tests; prior-like parameters, no real data."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import replace
from typing import Any

from custom_components.heatpump_planner.core.thermal import neutral_u
from custom_components.heatpump_planner.core.types import (
    ComfortSchedule,
    CurveParams,
    DmParams,
    ElecParams,
    HouseParams,
    ModelFit,
    PlanInputs,
    PlannerSettings,
    PriceSeries,
    TrustLevel,
    WeatherSeries,
)

TZ = "Europe/Stockholm"
NOW = 1_794_000_000 - 1_794_000_000 % 3600  # a whole UTC hour in Nov 2026 (local 21:00 + ...)
HOUSE = HouseParams(a=0.0113, b=0.0137, c=3e-4, d=0.05, w=0.0, e=0.0)
CURVE = CurveParams(
    beta0=29.0, s=0.5, g=1.5, tau_f_h=3.0, ts_min=20.0, ts_max=55.0, bias_tau_h=math.inf, prior_only=True
)
ELEC = ElecParams(
    p0=0.03, k_e=0.067, gamma=0.03, gamma_out=0.0, eta=0.3, u_cap_ref=math.inf, cap_factor=(1.0,) * 24,
    p_hw=1.5, cop_ref=3.0,
)  # fmt: skip
DM_OFF = DmParams(
    enabled=False, heater_start=-700.0, heater_hyst=100.0, k_cap=60.0, k_hw=60.0, k_rec=60.0, dm_max=0.0,
    heater_step_kw=0.5, heater_steps=6, rho_no_dm=0.5,
)  # fmt: skip
DM_ON = replace(DM_OFF, enabled=True)
SETTINGS = PlannerSettings(
    offset_min=-3, offset_max=3, offset_step=1.0, fallback_offset=0, authority=2, max_authority=3,
    up_per_block=1, down_per_block=2, switch_cost=0.03, switch_cost_per_step=0.015, flex_scale=1.0,
    horizon_h=36, fine_zone_h=6.0, fine_block_min=30, max_supply_c=55.0, quiet_no_boost=True,
    robust_check=True, dm_margin=100.0,
)  # fmt: skip


def model(
    house: HouseParams = HOUSE, elec: ElecParams = ELEC, dm: DmParams = DM_OFF, curve: CurveParams = CURVE
) -> ModelFit:
    return ModelFit(
        house=house, curve=curve, elec=elec, dm=dm, hw_profile=(0.0,) * 24, metrics=None, confidence=0.0,
        trust=TrustLevel.NONE, source="prior", fitted_at=NOW,
    )  # fmt: skip


def prices(
    values: Sequence[float], start: int, *, known: int | None = None, currency: str = "SEK"
) -> PriceSeries:
    n = len(values)
    k = n if known is None else known
    return PriceSeries(
        start=start, total=tuple(float(v) for v in values), spot=(math.nan,) * n,
        estimated=tuple(i >= k for i in range(n)), source=tuple("primary" if i < k else "estimate" for i in range(n)),
        currency=currency, fetched_at=start, known_until=start + k * 900,
    )  # fmt: skip


def weather(
    start: int, t_out: float | Sequence[float] = 0.0, ghi: float = 0.0, hours: int = 48
) -> WeatherSeries:
    temps = [float(t_out)] * hours if isinstance(t_out, int | float) else [float(v) for v in t_out]
    return WeatherSeries(
        start=start, t_out=tuple(temps), wind=(0.0,) * len(temps), ghi=(float(ghi),) * len(temps),
        cloud=(math.nan,) * len(temps), ghi_estimated=False, source="test", fetched_at=start,
    )  # fmt: skip


def comfort(start: int, n: int, *, target: float = 20.0, lower: float = 19.7, upper: float = 21.0,
            floor: float = 18.5, quiet: Sequence[bool] | None = None) -> ComfortSchedule:  # fmt: skip
    q = tuple(quiet) if quiet is not None else (False,) * n
    return ComfortSchedule(
        start=start, target=(target,) * n, lower=(lower,) * n, upper=(upper,) * n, floor=(floor,) * n,
        quiet=q, ramp=(False,) * n,
    )  # fmt: skip


def inputs(*, now: int = NOW, price_values: Sequence[float] | None = None, t_out: float = 0.0, ghi: float = 0.0,
           t_in: float = 20.0, sigma: float = 0.1, horizon_h: int = 36, settings: dict[str, Any] | None = None,
           fit: ModelFit | None = None, comfort_kw: dict[str, Any] | None = None, **kw: Any) -> PlanInputs:  # fmt: skip
    """PlanInputs at `now` with flat or given prices; supply now is the neutral one, so the base offset is 0."""
    slot0 = now - now % 900
    n = horizon_h * 4 + 8
    pv = list(price_values) if price_values is not None else [1.0] * n
    pv += [pv[-1]] * max(0, n - len(pv))
    st = replace(SETTINGS, horizon_h=horizon_h, **(settings or {}))
    base = {
        "now": now, "tz": TZ, "deadline_s": 8.0, "t_in": t_in, "t_in_sigma": sigma, "t_out_meas": t_out,
        "ts_now": None if "ts_now" in kw else 20.0 + neutral_u(20.0, t_out, ghi, 0.0, math.nan, 0.0, HOUSE),
        "ts_now_kind": "calculated", "offset_now": 0.0,
        "t_out_f_now": t_out, "dm_now": None, "heater_kw_now": None, "hw_now": False, "t_adj_now": None,
        "prices": prices(pv, slot0), "weather": weather(now - now % 3600, t_out, ghi),
        "comfort": comfort(slot0, n, **(comfort_kw or {})), "model": fit or model(), "settings": st,
        "hw_share": (0.0,) * n, "hw_blocks": (), "tariff": None, "lead_margin": (0.0,) * n, "p_ref": 1.0,
        "prev_plan_offsets": (),
    }  # fmt: skip
    base.update(kw)
    return PlanInputs(**base)

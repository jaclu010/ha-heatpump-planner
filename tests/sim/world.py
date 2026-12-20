"""Scenario definition and the world the policies see: prices, forecasts, comfort, model fits."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np

from custom_components.heatpump_planner.core.comfort import ComfortSettings, build_schedule
from custom_components.heatpump_planner.core.types import (
    ComfortSchedule,
    CurveParams,
    DmParams,
    ElecParams,
    HouseParams,
    LowerZoneParams,
    ModelFit,
    PriceSeries,
    TariffSpec,
    TrustLevel,
    WeatherSeries,
)

from . import generators as gen
from .truth import TruthParams

TZ = "Europe/Stockholm"
SLOT_S, HOUR_S, DAY_S = 900, 3600, 86400
HORIZON_H = 36
CET = ZoneInfo("Europe/Oslo")
PUBLISH_CET_H = 13  # tomorrow's day-ahead prices are known from 13:00 CET


@dataclass(frozen=True)
class Scenario:
    name: str
    days: float = 3.0
    seed: int = 1
    start: tuple[int, int, int] = (2026, 11, 16)  # local midnight
    weather: gen.WeatherStyle = gen.COLD
    price: gen.PriceStyle = gen.VOLATILE
    truth: TruthParams = field(default_factory=TruthParams)
    quiet: bool = False
    model: str = "matched"  # "matched" (≈ a well learned fit) | "prior" (day-1 calibrated prior)
    authority: int = 3
    tariff: TariffSpec | None = None
    base_spikes_per_day: float = 0.0
    learn: bool = False
    replan_min: int = 15
    target: float = 20.0
    flex: float = 1.0  # PlannerSettings.flex_scale
    lower_target: float = 20.0  # v0.4 two-zone: the downstairs comfort target (and the constant setpoint)
    # v0.4.2 heater / power-tariff case
    comfort_min_below: float = 1.5  # minimum temperature = target − this
    model_heater_start: float | None = None  # the planner's learned heater start (None = the truth's)
    peak_free_kw: float | None = None  # power tariff: this month's peak so far (kW, hourly mean); None = off
    peak_rate: float = 60.0  # currency per kW of the monthly peak (mean of top 3)
    peak_top_n: int = 3
    heater_cap: bool = False  # the planner controls the heater's max power (v0.4.2 output)
    heater_cap_threshold_kw: float | None = None  # its power-peak threshold (None = this month's peak)
    heater_nominal_kw: float = 6.5
    # v0.4.3 heater-cap policy: a day/night tariff (local hours of the day group; None = one group "all"), the
    # night group's peak, and the two options
    tariff_day_hours: tuple[int, int] | None = None
    peak_night_kw: float | None = None
    heater_allowance_min_kw: float | None = None
    heater_night_uncapped: bool = False
    heater_day_fixed_kw: float | None = None  # v0.4.6: the fixed daytime heater cap (None = off)
    peak_rate_night: float | None = None  # v0.4.6: the night group's rate per kW (None = peak_rate)
    start_t_in: float | None = None  # indoor at the start (None = target)
    start_dm: float = 0.0


def comfort_settings(sc: Scenario) -> ComfortSettings:
    t = sc.target
    return ComfortSettings(
        day_target=t, band_below=0.3, band_above=1.0, comfort_min=t - sc.comfort_min_below, quiet_enabled=sc.quiet,
        quiet_start_min=22 * 60, quiet_end_weekday_min=6 * 60, quiet_end_weekend_min=8 * 60,
        quiet_setback=1.0, quiet_floor=t - 1.0, morning_ramp_h=1.0, early_start_earliest_min=18 * 60,
    )  # fmt: skip


def mon_fri(ts: int) -> bool:
    return datetime.fromtimestamp(ts, ZoneInfo(TZ)).weekday() < 5


class World:
    """Generated prices/weather around the run, plus what a planner may know at a given time."""

    def __init__(self, sc: Scenario) -> None:
        self.sc = sc
        local0 = datetime(*sc.start, tzinfo=ZoneInfo(TZ))
        self.start = int(local0.timestamp())
        self.end = int((local0 + timedelta(days=sc.days)).timestamp())  # wall clock: 23/25-h DST days
        self.t0 = self.start - 8 * DAY_S
        n_slots = (self.end + 3 * DAY_S - self.t0) // SLOT_S
        self.prices = gen.prices(self.t0, n_slots, TZ, sc.seed, sc.price)
        hours = n_slots // 4
        self.wx = gen.weather(self.t0, hours, TZ, sc.seed, sc.weather)
        self.base = gen.base_load(self.t0, hours, TZ, sc.seed, sc.base_spikes_per_day)
        self.comfort_s = comfort_settings(sc)
        self._comfort: dict[int, ComfortSchedule] = {}
        self._band: dict[int, int] = {}

    def price_at(self, ts: int) -> float:
        return float(self.prices[(ts - self.t0) // SLOT_S])

    def band_at(self, ts: int) -> int:
        """0/1/2: the slot's price in the cheapest / middle / dearest third of its local day."""
        slot = ts - ts % SLOT_S
        if slot not in self._band:
            t = datetime.fromtimestamp(slot, ZoneInfo(TZ))
            d0 = int(datetime(t.year, t.month, t.day, tzinfo=ZoneInfo(TZ)).timestamp())
            d1 = int((datetime(t.year, t.month, t.day, tzinfo=ZoneInfo(TZ)) + timedelta(days=1)).timestamp())
            slots = list(range(d0, d1, SLOT_S))
            ranked = sorted((self.price_at(s), s) for s in slots)
            for r, (_, s) in enumerate(ranked):
                self._band[s] = min(2, 3 * r // len(ranked))
        return self._band[slot]

    def base_at(self, ts: int) -> float:
        return float(self.base[(ts - self.t0) // HOUR_S])

    def known_until(self, now: int) -> int:
        """End of today's (CET) prices, or of tomorrow's after 13:00 CET."""
        t = datetime.fromtimestamp(now, CET)
        days = 2 if t.hour >= PUBLISH_CET_H else 1
        return int((datetime(t.year, t.month, t.day, tzinfo=CET) + timedelta(days=days)).timestamp())

    def price_series(self, now: int, oracle: bool) -> PriceSeries:
        slot0 = now - now % SLOT_S
        n = HORIZON_H * 4 + 8
        known = slot0 + n * SLOT_S if oracle else self.known_until(now)
        vals, est = [], []
        for i in range(n):
            ts = slot0 + i * SLOT_S
            src = ts
            while src >= known:
                src -= DAY_S  # horizon fill: repeat the last known day
            vals.append(self.price_at(src))
            est.append(ts >= known)
        return PriceSeries(
            start=slot0, total=tuple(vals), spot=(math.nan,) * n, estimated=tuple(est),
            source=tuple("estimate" if e else "primary" for e in est), currency="SEK", fetched_at=now,
            known_until=min(known, slot0 + n * SLOT_S),
        )  # fmt: skip

    def p_ref(self, now: int) -> float:
        past = self.prices[max(0, (now - 7 * DAY_S - self.t0) // SLOT_S) : (now - self.t0) // SLOT_S]
        return float(max(np.median(past), 0.5 * np.mean(past)))

    def weather_series(self, now: int, oracle: bool) -> WeatherSeries:
        issue = now - now % HOUR_S
        start, hours = issue - HOUR_S, HORIZON_H + 6
        i0 = (start - self.wx.start) // HOUR_S
        t_out = self.wx.t_out[i0 : i0 + hours].copy()
        if not oracle:
            err = gen.forecast_error(issue, hours, self.sc.seed)
            t_out[1:] += err[: hours - 1]
        return WeatherSeries(
            start=start, t_out=tuple(t_out.tolist()), wind=tuple(self.wx.wind[i0 : i0 + hours].tolist()),
            ghi=tuple(self.wx.ghi[i0 : i0 + hours].tolist()), cloud=(math.nan,) * hours, ghi_estimated=False,
            source="sim", fetched_at=issue,
        )  # fmt: skip

    def comfort(self, slot0: int) -> ComfortSchedule:
        if slot0 not in self._comfort:
            self._comfort[slot0] = build_schedule(
                slot0, HORIZON_H * 4 + 8, TZ, self.comfort_s, False, mon_fri
            )
        return self._comfort[slot0]


def matched_fit(p: TruthParams, now: int, lower: bool = True) -> ModelFit:
    """The 1R1C fit closest to the truth: what a well-learned model would hold (S1, oracle).

    Two-zone truth: the upper zone couples to downstairs (e, with the lower room as t_adj); with `lower`
    the lower zone is identified (slab model matched; band 0.5 K approximates the 0.3 K hysteresis duty),
    else (v0.3) the slab is unknown and only the radiators' heat is in the energy model."""
    c = p.c_air + p.c_mass
    lt = p.lower
    if lt is None:
        house = HouseParams(
            a=(p.h_ao + p.h_mo + p.h_adj) / c, b=p.k_em / c, c=p.solar / c,
            d=(p.internal + p.h_adj * p.t_adj) / c, w=p.wind_loss / c, e=0.0,
        )  # fmt: skip
    else:
        house = HouseParams(a=(p.h_ao + p.h_mo) / c, b=p.k_em / c, c=p.solar / c, d=p.internal / c,
                            w=p.wind_loss / c, e=lt.k_c / c)  # fmt: skip
    cop = 4.2 - 0.07 * 5.0  # at Ts 35
    elec = ElecParams(
        p0=p.standby_kw, k_e=p.k_em / cop, gamma=0.07 / cop, gamma_out=0.0, eta=0.6 / cop,
        u_cap_ref=p.cap_kw / p.k_em, cap_factor=_cap_factor(p), p_hw=p.p_hw, cop_ref=cop,
    )  # fmt: skip
    curve = CurveParams(
        beta0=p.beta0, s=p.s, g=p.g, tau_f_h=p.tf_tau_h, ts_min=p.ts_min, ts_max=p.ts_max, bias_tau_h=12.0,
        prior_only=False,
    )  # fmt: skip
    low = None
    if lt is not None and lower:
        n = lt.loops + lt.open_loops
        low = LowerZoneParams(
            k_w=lt.k_loop * n, k_f=lt.k_f, c_slab=lt.c_slab, c_room=lt.c_room, ua=lt.ua, k_c=lt.k_c,
            gain=lt.gain, g_min=lt.open_loops / n, band=0.5, identified=True, trust=TrustLevel.HIGH,
        )  # fmt: skip
    return ModelFit(
        house=house, curve=curve, elec=elec, dm=_dm(p), hw_profile=tuple(r * p.hw_minutes / 60 for r in p.hw_rate),
        metrics=None, confidence=0.9, trust=TrustLevel.HIGH, source="fit", fitted_at=now, lower=low,
    )  # fmt: skip


def with_heater_start(fit: ModelFit, heater_start: float | None) -> ModelFit:
    """The fit with a learned heater start that differs from the truth (as in the field)."""
    if heater_start is None:
        return fit
    from dataclasses import replace

    return replace(fit, dm=replace(fit.dm, heater_start=heater_start))


def _cap_factor(p: TruthParams) -> tuple[float, ...]:
    lo, hi = p.night_hours
    # the dip (the pump's own, recent max-frequency cut) is not in the learned profile: only the live max
    # frequency shows it
    return tuple(p.night_factor if (h >= lo or h < hi) else 1.0 for h in range(24))


def _dm(p: TruthParams) -> DmParams:
    extra = {}
    if "dm_per_step" in {f.name for f in fields(DmParams)}:  # v0.4.2 (the harness also runs v0.4.1 code)
        extra["dm_per_step"] = p.heater_dm_per_step
    return DmParams(
        enabled=True, heater_start=p.heater_start, heater_hyst=p.heater_hyst, k_cap=60.0, k_hw=60.0, k_rec=60.0,
        dm_max=0.0, heater_step_kw=p.heater_step_kw, heater_steps=p.heater_steps, rho_no_dm=0.5, **extra,
    )  # fmt: skip

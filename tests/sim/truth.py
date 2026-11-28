"""Simulated house and heat pump, deliberately richer than the planner's model and sharing no code with it.

2R2C house (air ~1 h, mass ~tens of hours), solar on the air node, adjacent warm zone, wind loss; NIBE-like
curve with an outdoor low-pass, a 3-min supply ramp and a 20 °C clamp; capacity limit with a night
max-frequency drop; COP(Ts, load); degree-minute integrator with a stepped electric heater; Poisson hot-water
runs; random unexplained supply steps. Sensors: quantised indoor that reports on change, sun-biased BT1.
Stepped once per minute.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field, replace
from datetime import datetime
from zoneinfo import ZoneInfo

MIN_H = 1.0 / 60.0


@dataclass(frozen=True)
class TruthParams:
    c_air: float = 2.0  # kWh/K (air plus fast surfaces)
    c_mass: float = 14.0
    h_am: float = 2.0  # kW/K air <-> mass (air τ ≈ 0.9 h)
    h_ao: float = 0.09  # air -> outdoor
    h_mo: float = 0.015  # mass -> outdoor
    h_adj: float = 0.02  # air -> adjacent zone
    t_adj: float = 22.0
    wind_loss: float = 0.004  # kW/K per m/s on the air node
    solar: float = 0.003  # kW per W/m² (facade factor)
    internal: float = 0.5  # kW
    k_em: float = 0.16  # emitter kW per K of (supply − air)
    beta0: float = 17.0  # curve: Ts = beta0 + s·(20 − Tf) + g·offset
    s: float = 0.65
    g: float = 1.6
    tf_tau_h: float = 3.0
    ramp_tau_min: float = 3.0
    ts_min: float = 20.0
    ts_max: float = 55.0
    cap_kw: float = 3.0  # Q_cap = cap_kw·(1 + 0.01·To) × night factor
    night_factor: float = 0.67
    night_hours: tuple[int, int] = (22, 6)
    heater_start: float = -700.0
    heater_hyst: float = 100.0
    heater_step_kw: float = 0.5
    heater_steps: int = 6
    p_hw: float = 1.8
    hw_minutes: int = 25
    hw_rate: tuple[float, ...] = tuple(
        0.3 if h in (6, 7) else 0.25 if 18 <= h <= 21 else 0.04 for h in range(24)
    )
    step_rate_per_day: float = 0.2  # unexplained +1.5 K supply events
    step_k: float = 1.5
    step_hours: float = 6.0
    standby_kw: float = 0.03
    q_indoor: float = 0.3
    sun_bias: float = 0.01  # K per W/m² on BT1
    # NIBE-like hot water (S14): DM falls (Ts_cmd − 22) per minute during a cycle and the compressor repays
    # it afterwards (supply up to 1.5 K above the curve while DM < 0); off: 1 DM/min, no repayment (v0.1)
    hw_realistic: bool = False

    def scaled(self, a: float = 1.0, b: float = 1.0, g: float = 1.0) -> TruthParams:
        """Model-mismatch variant (S3): losses × a, emitter × b, curve gain × g."""
        return replace(self, h_ao=self.h_ao * a, h_mo=self.h_mo * a, k_em=self.k_em * b, g=self.g * g)


@dataclass
class TruthState:
    t_air: float
    t_mass: float
    tf: float
    ts_cmd: float
    dm: float = 0.0
    heater_on: bool = False
    hw_left: int = 0
    step_left_min: int = 0
    reported: float | None = None


@dataclass
class StepOut:
    p_el: float  # kW total
    heater_kw: float
    ts_target: float  # calculated supply (the curve target)
    ts_act: float
    hw: bool


@dataclass
class House:
    p: TruthParams
    tz: str
    seed: int
    st: TruthState = field(init=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)
        self.st = TruthState(t_air=20.0, t_mass=20.0, tf=0.0, ts_cmd=30.0)

    def init(self, t_out: float, t_in: float = 20.0) -> None:
        """Start at a steady state for `t_out` with mass and air at `t_in`."""
        self.st = TruthState(t_air=t_in, t_mass=t_in, tf=t_out, ts_cmd=self.curve(t_out, 0.0))
        self.st.reported = self.quantised()

    def curve(self, tf: float, offset: float) -> float:
        p = self.p
        extra = p.step_k if self.st.step_left_min > 0 else 0.0
        return min(p.ts_max, max(p.ts_min, p.beta0 + p.s * (20.0 - tf) + p.g * offset + extra))

    def capacity(self, ts: int, t_out: float) -> float:
        p = self.p
        hour = datetime.fromtimestamp(ts, ZoneInfo(self.tz)).hour
        lo, hi = p.night_hours
        night = hour >= lo or hour < hi
        return p.cap_kw * (1.0 + 0.01 * t_out) * (p.night_factor if night else 1.0)

    def cop(self, ts: float, load: float) -> float:
        return min(5.0, max(1.8, 4.2 - 0.07 * (ts - 30.0) - 0.6 * load))

    def quantised(self) -> float:
        q = self.p.q_indoor
        return round(self.st.t_air / q) * q

    def bt1(self, t_out: float, ghi: float) -> float:
        return t_out + self.p.sun_bias * ghi

    def step(self, ts: int, offset: float, t_out: float, wind: float, ghi: float, cap: float) -> StepOut:
        """Advance one minute; `cap` comes from `capacity` (cached per hour by the caller)."""
        p, st, rng = self.p, self.st, self.rng
        hour = datetime.fromtimestamp(ts, ZoneInfo(self.tz)).hour if ts % 3600 < 60 else None
        if hour is not None and st.hw_left == 0 and rng.random() < p.hw_rate[hour]:
            st.hw_left = p.hw_minutes
        if ts % 3600 < 60 and st.step_left_min == 0 and rng.random() < p.step_rate_per_day / 24.0:
            st.step_left_min = int(p.step_hours * 60)
        # outdoor filter and supply ramp (the pump reads its own sun-biased BT1)
        st.tf += (self.bt1(t_out, ghi) - st.tf) * (1.0 - math.exp(-MIN_H / p.tf_tau_h))
        target = self.curve(st.tf, offset)
        st.ts_cmd += (target - st.ts_cmd) * (1.0 - math.exp(-1.0 / p.ramp_tau_min))
        hw = st.hw_left > 0
        q_heat, heater, p_comp, ts_act = 0.0, 0.0, p.standby_kw, st.t_air
        if hw:
            st.hw_left -= 1
            p_comp = p.p_hw
            drain = max(st.ts_cmd - 22.0, 0.0) if p.hw_realistic else 1.0
            st.dm = max(st.dm - drain, -3000.0)
        else:
            boost = min(1.5, -st.dm / 100.0) if p.hw_realistic and st.dm < 0 else 0.0
            demand = p.k_em * max(st.ts_cmd + boost - st.t_air, 0.0)
            q_comp = min(demand, cap)
            if st.heater_on:
                st.heater_on = st.dm < p.heater_start + p.heater_hyst
            else:
                st.heater_on = st.dm <= p.heater_start
            if st.heater_on:
                steps = min(p.heater_steps, 1 + int((p.heater_start - st.dm) // 100))
                heater = min(max(1, steps) * p.heater_step_kw, max(demand - q_comp, 0.0))
            q_heat = q_comp + heater
            ts_act = st.t_air + q_heat / p.k_em
            if p.hw_realistic:
                st.dm = min(0.0, st.dm + ts_act - st.ts_cmd)  # DM integrates actual − calculated supply
            elif q_heat < demand - 1e-9:
                st.dm += ts_act - st.ts_cmd  # degree minutes: one minute of supply deficit
            elif st.dm < 0:
                st.dm = min(0.0, st.dm + 1.0)
            if q_comp > 0:
                p_comp += q_comp / self.cop(ts_act, q_comp / cap if cap > 0 else 1.0)
        if st.step_left_min > 0:
            st.step_left_min -= 1
        # 2R2C, explicit Euler at 1 min (air τ ≈ 0.75 h)
        a_loss = (p.h_ao + p.wind_loss * wind) * (t_out - st.t_air)
        q_air = a_loss + p.h_adj * (p.t_adj - st.t_air) + p.h_am * (st.t_mass - st.t_air)
        q_air += p.solar * ghi + p.internal + q_heat
        q_mass = p.h_am * (st.t_air - st.t_mass) + p.h_mo * (t_out - st.t_mass)
        st.t_air += MIN_H * q_air / p.c_air
        st.t_mass += MIN_H * q_mass / p.c_mass
        return StepOut(p_el=p_comp + heater, heater_kw=heater, ts_target=target, ts_act=ts_act, hw=hw)

    def report(self) -> float | None:
        """New quantised indoor value if it changed since the last report (reports only on change)."""
        v = self.quantised()
        if self.st.reported is None or abs(v - self.st.reported) > 1e-9:
            self.st.reported = v
            return v
        return None

    def mean_temp(self) -> float:
        p = self.p
        return (p.c_air * self.st.t_air + p.c_mass * self.st.t_mass) / (p.c_air + p.c_mass)

    def neutral_offset(self, t_out: float, target: float, wind: float = 0.0, hour: int = 12) -> float:
        """Offset that holds `target` on average (for the well-tuned constant policy), incl. hot-water time."""
        p = self.p
        loss = (p.h_ao + p.h_mo + p.wind_loss * wind) * (target - t_out) + p.h_adj * (target - p.t_adj)
        share = min(0.9, p.hw_rate[hour] * p.hw_minutes / 60.0)
        ts_needed = target + max(loss - p.internal, 0.0) / (p.k_em * (1.0 - share))
        return (ts_needed - (p.beta0 + p.s * (20.0 - t_out))) / p.g

"""Minute-stepped closed loop: truth model ← policy every 15 min; metrics per policy."""

from __future__ import annotations

import math
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.heatpump_planner.core import defaults as d
from custom_components.heatpump_planner.core.bins import BinAccumulator, TrainingBuffer
from custom_components.heatpump_planner.core.identify import calibrate, default_priors, regular
from custom_components.heatpump_planner.core.types import ModelFit, TrustLevel

from .metrics import Accumulator, Metrics, finish
from .policies import Constant, NibepiLevels, Planner, Snapshot, StepDrivers, TickRecord
from .truth import House
from .world import SLOT_S, TZ, Scenario, World

POLICIES = (
    "constant",
    "nibepi_levels",
    "planner",
    "planner_oracle",
    "planner_off",
    "planner_shadow",
    "planner_live",
)
LOWER_MODES = {
    "planner": "adjacent",
    "planner_off": "off",
    "planner_shadow": "shadow",
    "planner_live": "live",
}
WARMUP_DAYS = 2


class _Measured:
    """Per-minute measured drivers, as the estimator would get them from HA states."""

    def __init__(self, start: int) -> None:
        self.start = start
        self.rows: list[tuple] = []

    def add(self, *row: object) -> None:
        self.rows.append(row)

    def __call__(self, ts: int) -> object:
        i = min(max((ts - self.start) // 60, 0), len(self.rows) - 1)
        bt1, ts_calc, ghi, wind, hw, heater_on, hour, *rest = self.rows[i]
        t_adj = rest[0] if rest and rest[0] is not None else float("nan")  # two-zone: the downstairs value
        return StepDrivers(bt1, ts_calc, ghi, wind, t_adj, float(hw), hour, heater_on)


class _Recorder:
    """What the sampler would have binned during the warm-up: 15-min bins and indoor reports."""

    def __init__(self) -> None:
        self.acc, self.buf = BinAccumulator(), TrainingBuffer()

    def minute(self, ts: int, values: dict[str, float]) -> None:
        for col, v in values.items():
            self.acc.add(col, ts, v)

    def calibrated(self, now: int) -> ModelFit:
        """Day-1 model as the learner builds it: pump-type priors calibrated to the operating point."""
        self.buf.extend(self.acc.close_until(now))
        pri = default_priors("exhaust_air", d.DESIGN_HEAT_KW, d.PRIOR_TAU_H, False, gain=1.6)
        cal = calibrate(regular(self.buf.arrays()), self.buf.events(), pri, now)
        return ModelFit(
            cal.house,
            cal.curve,
            cal.elec,
            cal.dm,
            (0.05,) * 24,
            None,
            0.0,
            TrustLevel.NONE,
            "calibrated",
            now,
        )


def run(sc: Scenario, policy: str) -> tuple[Metrics, list[TickRecord]]:
    world = World(sc)
    house = House(sc.truth, TZ, sc.seed)
    house.low_sp = sc.lower_target
    warm = world.start - WARMUP_DAYS * 86400
    house.init(
        world.wx.at(warm)[0], sc.start_t_in if sc.start_t_in is not None else sc.target, sc.lower_target
    )
    rec = _Recorder() if sc.model == "prior" and policy == "planner" else None
    warm_up = Constant(world, house.neutral_offset)
    offset = _loop(world, house, warm_up, warm, world.start, 0, None, None, rec)
    if sc.start_dm:
        house.st.dm = sc.start_dm
    fit = rec.calibrated(world.start) if rec is not None else None
    measured = _Measured(world.start)
    pol = {
        "constant": lambda: Constant(world, house.neutral_offset),
        "nibepi_levels": lambda: NibepiLevels(world, house.neutral_offset),
        "planner_oracle": lambda: Planner(world, True, house.st.reported, measured),
        **{
            name: (
                lambda mode=mode, name=name: _named(
                    Planner(world, False, house.st.reported, measured, fit, lower=mode), name
                )
            )
            for name, mode in LOWER_MODES.items()
        },
    }[policy]()
    if isinstance(pol, Planner):
        pol.report(world.start, house.st.reported)
    acc = Accumulator()
    _loop(world, house, pol, world.start, world.end, offset, acc, measured)
    solve = [r.solve_ms for r in pol.records]
    c_total = sc.truth.c_air + sc.truth.c_mass
    stored_low = 0.0
    lt = sc.truth.lower
    if lt is not None:  # heat stored downstairs above the state that holds the lower target
        need = lt.ua * (sc.lower_target - world.wx.at(world.end)[0]) - lt.k_c * (sc.target - sc.lower_target)
        ref_slab = sc.lower_target + max(need - lt.gain, 0.0) / lt.k_f
        stored_low = lt.c_slab * (house.st.t_slab - ref_slab) + lt.c_room * (house.st.t_low - sc.lower_target)
    m = finish(
        acc,
        policy,
        sc.days,
        0.0,
        house.mean_temp(),
        sc.target,
        c_total,
        solve,
        stored_low,
        sc.peak_free_kw,
        sc.peak_rate,
        sc.peak_top_n,
    )
    _by_group(m, sc)
    m.cap_emergencies = getattr(pol, "cap_emergencies", 0)
    return m, pol.records


def _by_group(m: Metrics, sc: Scenario) -> None:
    """v0.4.6: per tariff group the highest hourly property mean and the heater energy; with a night rate of its
    own (`peak_rate_night`) the tariff cost is charged per group: rate × (group's top hour − its peak so far)⁺."""
    if sc.tariff_day_hours is None or not m.hours:
        return
    zone = ZoneInfo(TZ)
    peaks = {"day": -math.inf, "night": -math.inf}
    for ts, prop, _house, heater_kwh in m.hours:
        hour = datetime.fromtimestamp(ts, zone).hour
        g = "day" if sc.tariff_day_hours[0] <= hour < sc.tariff_day_hours[1] else "night"
        peaks[g] = max(peaks[g], prop)
        if g == "day":
            m.heater_day_kwh += heater_kwh
        else:
            m.heater_night_kwh += heater_kwh
    m.day_peak_kw, m.night_peak_kw = peaks["day"], peaks["night"]
    if sc.peak_rate_night is None or sc.peak_free_kw is None:
        return
    night_free = sc.peak_night_kw if sc.peak_night_kw is not None else sc.peak_free_kw
    cost = (sc.peak_rate * max(0.0, peaks["day"] - sc.peak_free_kw)
            + sc.peak_rate_night * max(0.0, peaks["night"] - night_free)) / sc.peak_top_n  # fmt: skip
    delta = cost - m.tariff_cost
    m.tariff_cost, m.total, m.total_adj = cost, m.total + delta, m.total_adj + delta


def _named(pol: Planner, name: str) -> Planner:
    pol.name = name
    return pol


def _loop(world: World, house: House, pol: object, start: int, end: int, offset: int, acc: Accumulator | None,
          measured: _Measured | None, rec: _Recorder | None = None) -> int:  # fmt: skip
    zone = ZoneInfo(TZ)
    cap = 0.0
    out = None
    hour_kwh, hour_start = 0.0, None
    for ts in range(start, end, 60):
        if hour_start is None or ts - hour_start >= 3600:
            hour_start, hour_kwh = ts - ts % 3600, 0.0
        t_out, wind, ghi = world.wx.at(ts)
        if ts % 3600 == 0 or out is None:
            cap = house.capacity(ts, t_out)
            hour = datetime.fromtimestamp(ts, zone).hour
        st = house.st
        if ts % SLOT_S == 0:
            snap = Snapshot(
                now=ts, t_rep=st.reported, t_true=st.t_air, bt1=house.bt1(t_out, ghi), t_out=t_out, ghi=ghi,
                ts_calc=house.curve(st.tf, offset), offset=offset, dm=st.dm,
                heater_kw=out.heater_kw if out is not None else 0.0, hw=st.hw_left > 0, tf_pump=st.tf,
                t_low_rep=st.reported_low, max_freq_share=house.max_freq_share(ts),
                grid_kwh_interval=hour_kwh, interval_start=hour_start,
                grid_kw=world.base_at(ts) + (out.p_el if out is not None else 0.0),
                freq_share=out.comp_share if out is not None else None,
            )  # fmt: skip
            new = pol.decide(snap)
            if new != offset:
                if acc is not None:
                    acc.wrote(ts, new - offset)
                offset = new
            sp = getattr(pol, "low_sp", None)
            if sp is not None and abs(sp - house.low_sp) > 1e-9:
                house.low_sp = sp
                if acc is not None:
                    acc.sp_writes += 1
        hc = getattr(pol, "heater_cap_kw", None)
        if hc is not None and abs(hc - house.heater_cap_kw) > 1e-9:
            # the policy taking over the nominal power is not a write
            first = not math.isfinite(house.heater_cap_kw)
            house.heater_cap_kw = hc
            if acc is not None and not first:
                acc.heater_writes += 1
        out = house.step(ts, offset, t_out, wind, ghi, cap)
        hour_kwh += (world.base_at(ts) + out.p_el) / 60.0
        if measured is not None:
            measured.add(house.bt1(t_out, ghi), out.ts_target, ghi, wind, out.hw, out.heater_kw > 0.05, hour,
                         house.st.reported_low)  # fmt: skip
        house.report_low()
        rep = house.report()
        if rep is not None and isinstance(pol, Planner):
            pol.report(ts + 60, rep)
        if rec is not None:
            rec.minute(ts, {
                "t_out": house.bt1(t_out, ghi), "ts_calc": out.ts_target, "offset": float(offset),
                "hw": float(out.hw), "aux_kw": out.heater_kw, "comp_kw": out.p_el - out.heater_kw,
                "p_hp_kw": out.p_el, "dm": house.st.dm, "ghi": ghi, "wind": wind,
            })  # fmt: skip
            if rep is not None:
                rec.buf.add_indoor("sensor.indoor", ts + 60, rep)
        if acc is not None and ts % SLOT_S == 0:
            acc.trace.append(
                (
                    ts,
                    offset,
                    round(house.st.t_air, 2),
                    round(house.st.dm),
                    round(out.heater_kw, 2),
                    round(cap, 2),
                    round(world.price_at(ts), 2),
                    round(out.p_el, 2),
                )
            )
        if acc is not None:
            c = world.comfort(ts - ts % SLOT_S)
            quiet_floor = world.comfort_s.quiet_floor
            acc.heater(out.heater_kw, world.price_at(ts), world.band_at(ts))
            acc.minute(ts, world.price_at(ts), out.p_el, out.heater_kw, world.base_at(ts) + out.p_el,
                       house.st.t_air, c.lower[0], c.floor[0], c.quiet[0], quiet_floor)  # fmt: skip
            acc.hourly_house[ts // 3600].append(world.base_at(ts))
            if house.p.lower is not None:
                lt = world.sc.lower_target
                acc.lower(house.st.t_low, lt - 0.8, lt + 0.8, out.q_low)
    return offset

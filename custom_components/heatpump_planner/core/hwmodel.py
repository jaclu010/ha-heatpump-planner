"""Hot-water model (v0.3): learn the draw pattern, forecast draws, and plan pre-charges by their economics.

Learning works on the 15-min training bins: `hw` (time share of hot-water priority), `hw_temp` (tank load
sensor, bin mean) and `p_hp_kw`. A *cycle* is a run of bins with hot-water time; cycles less than
`EPISODE_GAP_S` apart form a *recharge episode*. An episode is a *big draw* when the tank sensor fell below
`big_c` around it, or when its hot-water time reaches `BIG_EPISODE_MIN` (the pump recharging in slices
for hours). Everything else is a normal cycle: one start-to-stop reheat of the tank.

Planning compares, for every candidate start of a boost (heat once to the high "lux" stop temperature):

    value = avoided hot-water electricity at the prices it would have run at
          + the heater energy those avoided cycles would likely have caused (degree minutes)
          + the tariff-peak charge they would have added
          − the boost electricity at its own price (lower COP at the higher tank temperature)

The boost heat covers the expected draws after it in time order, less the extra standing loss of holding
the tank hotter. A boost is planned only when the value beats `min_spread_rel × p_ref × boost kWh`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any

import numpy as np

from .bins import TrainingBins
from .defaults import HEATER_PEAK_STEPS, HW_LOCK_S
from .tariff import base_group
from .timegrid import align_down, local_parts, zone
from .types import HOUR_S, SLOT_S, ComfortSchedule, DmParams, HwBlock, PriceSeries, TariffContext

LEARN_DAYS = 21
MIN_DAYS = 5  # days with hot-water data before the model plans
DAY_KNOWN_BINS = 80  # a day counts when this many of its bins have the hot-water input
CYCLE_MIN_SHARE = 0.02
EPISODE_GAP_S = 45 * 60
BIG_EPISODE_MIN = 75.0  # minutes of hot water in one episode that make it a big draw
HAZARD_PRIOR = 2.0  # pseudo-days shrinking the big-draw hazard toward the overall rate
SHARE_Q = 80.0  # percentile of the hourly hot-water share used for the tariff peak
AMBIENT_C = 20.0  # tank surroundings for the standing loss
LOSS_K_H_DEFAULT = 0.25
COP_DEFAULT = 2.5
COP_RANGE = (1.2, 4.5)
COP_PER_K = 0.025  # relative COP loss per K above the normal stop temperature
LOOKAHEAD_S = 24 * HOUR_S
_Q_H = SLOT_S / HOUR_S


def tank_kwh_per_k(litres: float) -> float:
    """Heat capacity of the tank, kWh per K (water: 4.186 kJ/(kg·K))."""
    return max(0.0, litres) * 4.186 / 3600.0


@dataclass(frozen=True)
class HwPattern:
    """Learned hot-water use. Hour arrays are 24 local hours."""

    days: int
    cycles_per_day: float
    cycle_min: float  # median normal cycle, minutes
    p_hw_kw: float  # electric power while making hot water
    cop: float  # heat per electricity of a normal cycle
    normal_rate: tuple[float, ...]  # expected normal cycles starting per local hour
    big_dates: tuple[str, ...]  # local dates with a big draw
    big_hazard: tuple[float, ...]  # P(big draw on a day) by days since the last one: 1, 2, 3, ≥ 4
    big_rate: float  # big-draw days / days
    big_hour: tuple[float, ...]  # distribution of the big draw's start hour (sums to 1)
    big_heat_kwh: float  # heat one big draw takes
    share_mean: tuple[float, ...]  # mean hot-water time share per local hour
    share_q: tuple[float, ...]  # SHARE_Q percentile of it
    loss_k_h: float  # standing loss at normal tank temperatures, K/h
    last_big: int | None  # start of the last big draw

    def as_dict(self) -> dict[str, Any]:
        out = {k: (list(v) if isinstance(v, tuple) else v) for k, v in self.__dict__.items()}
        return out

    @classmethod
    def from_dict(cls, d: Any) -> HwPattern | None:
        try:
            kw = {k: (tuple(v) if isinstance(v, list) else v) for k, v in dict(d).items()}
            return cls(**kw)
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class HwTank:
    """Tank and temperature settings (the pump's own start/stop temperatures)."""

    kwh_per_k: float
    normal_start_c: float
    normal_stop_c: float
    lux_stop_c: float
    big_c: float

    @property
    def cycle_heat(self) -> float:
        return self.kwh_per_k * max(0.5, self.normal_stop_c - self.normal_start_c)


def _local_hours(t: np.ndarray, tz: str) -> np.ndarray:
    return np.array([local_parts(int(x), tz)[0] // 60 for x in t], dtype=int)


def _local_dates(t: np.ndarray, tz: str) -> list[date]:
    z = zone(tz)
    return [datetime.fromtimestamp(int(x), z).date() for x in t]


def _smooth24(v: np.ndarray) -> np.ndarray:
    return 0.5 * v + 0.25 * np.roll(v, 1) + 0.25 * np.roll(v, -1)


def learn_pattern(bins: TrainingBins, tz: str, tank: HwTank, p_hw_prior: float) -> HwPattern | None:
    """The draw pattern of the last LEARN_DAYS days; None with fewer than MIN_DAYS days of hot-water data."""
    if not len(bins.t):
        return None
    sel = (bins.dt_h == _Q_H) & (bins.t >= bins.t[-1] - LEARN_DAYS * 86400)
    t = bins.t[sel]
    hw = bins.cols["hw"][sel]
    temp = bins.cols.get("hw_temp", np.full(len(bins.t), math.nan))[sel]
    p_hp = bins.cols["p_hp_kw"][sel]
    if not np.isfinite(hw).any():
        return None
    dates = _local_dates(t, tz)
    hours = _local_hours(t, tz)
    known_by_day: dict[date, int] = {}
    for dd, v in zip(dates, hw, strict=True):
        if math.isfinite(v):
            known_by_day[dd] = known_by_day.get(dd, 0) + 1
    days = sorted(dd for dd, n in known_by_day.items() if n >= DAY_KNOWN_BINS)
    if len(days) < MIN_DAYS:
        return None
    day_set = set(days)

    full = np.isfinite(hw) & (hw >= 0.95) & np.isfinite(p_hp)
    p_hw = float(np.median(p_hp[full])) if full.sum() >= 4 else p_hw_prior
    p_hw = p_hw if p_hw > 0.2 else p_hw_prior

    # cycles: runs of consecutive bins with hot-water time
    cycles: list[tuple[int, int, float]] = []  # (start, end, minutes)
    run: list[int] = []

    def close(run: list[int]) -> None:
        first, last = run[0], run[-1]
        minutes = float(np.nansum(hw[run])) * SLOT_S / 60
        lead = (1.0 - min(1.0, float(hw[first]))) * SLOT_S if len(run) > 1 else 0.0  # starts late in its bin
        cycles.append((int(t[first] + lead), int(t[last]) + SLOT_S, minutes))

    for i in range(len(t)):
        on = math.isfinite(hw[i]) and hw[i] > CYCLE_MIN_SHARE
        if run and (not on or t[i] - t[run[-1]] != SLOT_S):
            close(run)
            run = []
        if on:
            run.append(i)
    if run:
        close(run)

    episodes: list[list[tuple[int, int, float]]] = []
    for c in cycles:
        if episodes and c[0] - episodes[-1][-1][1] <= EPISODE_GAP_S:
            episodes[-1].append(c)
        else:
            episodes.append([c])

    def cold(start: int, end: int) -> bool:
        win = (t >= start - HOUR_S) & (t < end)
        vals = temp[win]
        vals = vals[np.isfinite(vals)]
        return bool(len(vals)) and float(vals.min()) < tank.big_c

    big_eps, normal = [], []
    for ep in episodes:
        minutes = sum(c[2] for c in ep)
        if minutes >= BIG_EPISODE_MIN or cold(ep[0][0], ep[-1][1]):
            big_eps.append(ep)
        else:
            normal += ep
    zz = zone(tz)
    normal = [c for c in normal if datetime.fromtimestamp(c[0], zz).date() in day_set]
    n_days = len(days)
    rate = np.zeros(24)
    for c in normal:
        rate[local_parts(c[0], tz)[0] // 60] += 1
    rate /= n_days
    cycle_min = float(np.median([c[2] for c in normal])) if normal else 20.0
    cycle_el = p_hw * cycle_min / 60
    cop = tank.cycle_heat / cycle_el if cycle_el > 0 and normal else COP_DEFAULT
    cop = float(min(COP_RANGE[1], max(COP_RANGE[0], cop)))

    big_starts = [ep[0][0] for ep in big_eps]
    big_dates = sorted({datetime.fromtimestamp(s, zz).date() for s in big_starts} & day_set)
    big_rate = len(big_dates) / n_days
    hit, risk = np.zeros(4), np.zeros(4)
    last: date | None = None
    for dd in days:
        if last is not None:
            g = min(4, (dd - last).days) - 1
            risk[g] += 1
            hit[g] += dd in big_dates
        if dd in big_dates:
            last = dd
    hazard = (hit + HAZARD_PRIOR * big_rate) / (risk + HAZARD_PRIOR)
    hour_hist = np.zeros(24)
    for s in big_starts:
        hour_hist[local_parts(s, tz)[0] // 60] += 1
    hour_dist = _smooth24(hour_hist) + 0.02
    hour_dist /= hour_dist.sum()
    big_heat = [sum(c[2] for c in ep) / 60 * p_hw * cop for ep in big_eps]
    big_heat_kwh = (
        float(np.median(big_heat)) if big_heat else tank.kwh_per_k * (tank.normal_stop_c - tank.big_c)
    )

    share = np.full((n_days, 24), math.nan)
    index = {dd: k for k, dd in enumerate(days)}
    acc: dict[tuple[int, int], list[float]] = {}
    for dd, h, v in zip(dates, hours, hw, strict=True):
        if dd in index and math.isfinite(v):
            acc.setdefault((index[dd], int(h)), []).append(float(v))
    for (k, h), vals in acc.items():
        share[k, h] = sum(vals) / len(vals)
    with np.errstate(all="ignore"):
        share_mean = np.nan_to_num(np.nanmean(share, axis=0))
        share_q = np.nan_to_num(np.nanpercentile(share, SHARE_Q, axis=0))

    # standing loss: tank-sensor slope between bins without hot water and without big drops (draws)
    ok = np.isfinite(temp) & np.isfinite(hw)
    slopes = []
    for i in range(1, len(t)):
        if t[i] - t[i - 1] == SLOT_S and ok[i] and ok[i - 1] and hw[i] <= 0 and hw[i - 1] <= 0:
            dk = temp[i] - temp[i - 1]
            if -1.0 < dk <= 0.05 and hours[i] < 6:
                slopes.append(dk / _Q_H)
    loss = -float(np.median(slopes)) if len(slopes) >= 8 else LOSS_K_H_DEFAULT
    loss = float(min(1.0, max(0.02, loss)))

    return HwPattern(
        days=n_days, cycles_per_day=len(normal) / n_days, cycle_min=cycle_min, p_hw_kw=p_hw, cop=cop,
        normal_rate=tuple(float(v) for v in rate), big_dates=tuple(dd.isoformat() for dd in big_dates),
        big_hazard=tuple(float(v) for v in hazard), big_rate=big_rate,
        big_hour=tuple(float(v) for v in hour_dist), big_heat_kwh=big_heat_kwh,
        share_mean=tuple(float(v) for v in share_mean), share_q=tuple(float(v) for v in share_q),
        loss_k_h=loss, last_big=max(big_starts) if big_starts else None,
    )  # fmt: skip


# --- forecast -------------------------------------------------------------------------------------------------


def big_draw_probability(pat: HwPattern, day: date, tz: str) -> float:
    """P(a big draw on local `day`) from the hazard by days since the last big draw."""
    if pat.last_big is None:
        return pat.big_rate
    last = datetime.fromtimestamp(pat.last_big, zone(tz)).date()
    gap = (day - last).days
    if gap <= 0:
        return 0.0
    return float(pat.big_hazard[min(4, gap) - 1])


def expected_draws(pat: HwPattern, tank: HwTank, slot_starts: Sequence[int], tz: str, now: int
                   ) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """(expected heat drawn, P(big draw starts)) per slot. Today's big-draw chance is conditioned on none so
    far (the hours already passed carry no probability)."""
    n = len(slot_starts)
    heat, p_big = np.zeros(n), np.zeros(n)
    today = datetime.fromtimestamp(now, zone(tz)).date()
    hour_now = local_parts(now, tz)[0] // 60
    passed = sum(pat.big_hour[:hour_now])
    for i, s in enumerate(slot_starts):
        minute, _, _, _ = local_parts(s, tz)
        h = minute // 60
        day = datetime.fromtimestamp(s, zone(tz)).date()
        p_day = big_draw_probability(pat, day, tz)
        mass = pat.big_hour[h] / 4.0
        if day == today and p_day < 1.0:
            mass = mass / max(1e-6, 1.0 - passed) if passed < 1.0 else 0.0
            p_day = p_day * (1.0 - passed) / max(1e-6, 1.0 - p_day * passed)
        p_big[i] = min(1.0, p_day * mass)
        heat[i] = pat.normal_rate[h] / 4.0 * tank.cycle_heat + p_big[i] * pat.big_heat_kwh
    return heat, p_big


def peak_extra_kw(pat: HwPattern | None, slot_starts: Sequence[int], tz: str, hw_share: Sequence[float]
                  ) -> tuple[float, ...]:  # fmt: skip
    """kW the tariff peak forecast adds per slot: hot water at its SHARE_Q share instead of the expected one."""
    if pat is None:
        return ()
    out = []
    for i, s in enumerate(slot_starts):
        h = local_parts(s, tz)[0] // 60
        expected = hw_share[i] if i < len(hw_share) and math.isfinite(hw_share[i]) else pat.share_mean[h]
        out.append(pat.p_hw_kw * max(0.0, pat.share_q[h] - expected))
    return tuple(out)


# --- planning -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class HwPlanSettings:
    duration_min: int
    max_per_day: int
    min_gap_h: float
    min_spread_rel: float
    respect_quiet: bool
    avoid_tariff_groups: tuple[str, ...]
    start_below_c: float | None


@dataclass(frozen=True)
class HwCandidate:
    start: int
    end: int
    boost_kwh: float  # electricity of the boost
    boost_cost: float
    avoided_kwh: float  # hot-water electricity it saves later
    avoided_cost: float
    heater_kwh: float  # heater energy avoided (DM)
    heater_cost: float
    tariff_value: float
    loss_kwh: float  # extra standing loss (heat)
    covers_until: int
    value: float  # net, currency

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class HwPlan:
    blocks: tuple[HwBlock, ...]
    chosen: tuple[HwCandidate, ...]
    best_rejected: HwCandidate | None
    covered: tuple[float, ...] = ()  # heat per slot (from slot0) the planned boosts cover
    notes: tuple[str, ...] = field(default=())
    # v0.4.7: what a boost must net to be planned, per kWh of boost (min_spread_rel × p_ref), and per rule the
    # candidate starts in the next 24 h it ruled out (EXCLUDE_RULES order) on the first pick
    margin_per_kwh: float = math.nan
    excluded: tuple[tuple[str, int], ...] = ()


# v0.4.7: the rules that rule a candidate start out, in the order they are checked (HwPlan.excluded)
EXCLUDE_RULES = ("price_unknown", "quiet", "tariff_window", "per_day", "gap", "tank_hot")


def _group_at(tariff: TariffContext | None, j: int) -> str | None:
    if tariff is None or not 0 <= j < len(tariff.group_of_slot):
        return None
    return tariff.group_of_slot[j]


def _charge(tariff: TariffContext, j: int, kw: float) -> float:
    """Charge increase of `kw` extra in slot j over its group's free level (one interval peak)."""
    g = _group_at(tariff, j)
    if g is None or g not in tariff.free_cap:
        return 0.0
    base = tariff.base_kw[j] if j < len(tariff.base_kw) else 0.0
    w, free, rate, n = tariff.weight[g], tariff.free_cap[g], tariff.rate[g], max(1, tariff.top_n[g])
    return rate * (max(0.0, w * (base + kw) - free) - max(0.0, w * base - free)) / n


def plan_precharge(pat: HwPattern, tank: HwTank, prices: PriceSeries, comfort: ComfortSchedule,
                   tariff: TariffContext | None, tz: str, s: HwPlanSettings, last_boost_ts: int | None,
                   locked: Sequence[HwBlock], p_ref: float, now: int, t_tank: float | None,
                   dm_now: float | None, dm: DmParams | None, ts_now: float | None) -> HwPlan:  # fmt: skip
    """Boosts in the next 24 h of known prices whose value beats their cost (module doc)."""
    kept = tuple(
        replace(b, locked=True) for b in locked if b.end > now and (b.locked or b.start - now <= HW_LOCK_S)
    )
    slot0 = align_down(now)
    n = LOOKAHEAD_S // SLOT_S + 8 * 4
    starts = [slot0 + i * SLOT_S for i in range(n)]
    heat, _ = expected_draws(pat, tank, starts, tz, now)
    remaining = heat.copy()
    price = np.full(n, math.nan)
    known = np.zeros(n, dtype=bool)
    for i, (v, est) in enumerate(zip(prices.total, prices.estimated, strict=True)):
        j = (prices.start + i * SLOT_S - slot0) // SLOT_S
        if 0 <= j < n and math.isfinite(v):
            price[j] = v
            known[j] = not est
    price = np.where(np.isfinite(price), price, p_ref)
    width = max(1, math.ceil(s.duration_min * 60 / SLOT_S))
    first = -(-now // SLOT_S) * SLOT_S
    cop_n = pat.cop
    cop_b = cop_n * max(0.5, 1.0 - COP_PER_K * max(0.0, tank.lux_stop_c - tank.normal_stop_c))
    normal_mid = 0.5 * (tank.normal_start_c + tank.normal_stop_c)
    loss_per_k = pat.loss_k_h / max(1.0, normal_mid - AMBIENT_C)  # K/h per K above the surroundings
    headroom = (dm_now - dm.heater_start) if dm is not None and dm.enabled and dm_now is not None else None
    ts_hw = (ts_now if ts_now is not None else dm.hw_return_c + 8.0) if dm is not None else 0.0

    def blocked(j: int) -> str | None:
        """Why slot j cannot hold a boost: "window" (outside the next 24 h), an EXCLUDE_RULES name, or None."""
        ts = slot0 + j * SLOT_S
        if not 0 <= j < n or ts < first or ts >= now + LOOKAHEAD_S:
            return "window"
        if not known[j]:
            return "price_unknown"
        if s.respect_quiet:
            k = (ts - comfort.start) // SLOT_S
            if 0 <= k < len(comfort.quiet) and comfort.quiet[k]:
                return "quiet"
        g = _group_at(tariff, j)
        return "tariff_window" if g is not None and base_group(g) in s.avoid_tariff_groups else None

    def usable(j: int) -> bool:
        return blocked(j) is None

    def evaluate(j0: int, rem: np.ndarray) -> tuple[HwCandidate, np.ndarray] | None:
        rem_l = rem.tolist()
        t0 = t_tank if t_tank is not None and math.isfinite(t_tank) and j0 * SLOT_S <= HOUR_S else normal_mid
        if s.start_below_c is not None and t0 >= s.start_below_c:
            return None
        q = tank.kwh_per_k * max(0.0, tank.lux_stop_c - t0)
        if q <= 0:
            return None
        boost_kwh = q / cop_b
        win = slice(j0, j0 + width)
        boost_cost = boost_kwh * float(price[win].mean())
        cover = np.zeros(n)
        left, loss, j = q, 0.0, j0 + width
        while left > 1e-6 and j < n:
            # heat not yet used keeps the tank above its normal level: extra standing loss ∝ that excess
            step_loss = loss_per_k * left * _Q_H
            loss += step_loss
            left = max(0.0, left - step_loss)
            take = min(left, rem_l[j])
            cover[j] = take
            left -= take
            j += 1
        avoided_kwh = float(cover.sum()) / cop_n
        avoided_cost = float((cover * price).sum()) / cop_n
        hw_hours = cover / cop_n / max(0.1, pat.p_hw_kw)
        heater_kwh = heater_cost = 0.0
        if headroom is not None and dm is not None:
            drop = hw_hours * dm.k_hw_ts * max(0.0, ts_hw - dm.hw_return_c)
            risk = np.clip(np.cumsum(drop) / max(50.0, headroom), 0.0, 1.0)
            h_kwh = hw_hours * risk * dm.heater_step_kw * HEATER_PEAK_STEPS
            heater_kwh, heater_cost = float(h_kwh.sum()), float((h_kwh * price).sum())
        tariff_value = 0.0
        if tariff is not None:
            avoided_kw = cover / cop_n / _Q_H
            gain = max((_charge(tariff, k, avoided_kw[k]) for k in np.flatnonzero(cover)), default=0.0)
            cost = max((_charge(tariff, k, pat.p_hw_kw) for k in range(j0, min(n, j0 + width))), default=0.0)
            tariff_value = gain - cost
        value = avoided_cost + heater_cost + tariff_value - boost_cost
        cand = HwCandidate(
            start=slot0 + j0 * SLOT_S, end=slot0 + (j0 + width) * SLOT_S, boost_kwh=boost_kwh,
            boost_cost=boost_cost, avoided_kwh=avoided_kwh, avoided_cost=avoided_cost, heater_kwh=heater_kwh,
            heater_cost=heater_cost, tariff_value=tariff_value, loss_kwh=loss,
            covers_until=slot0 + j * SLOT_S, value=value,
        )  # fmt: skip
        return cand, cover

    gap = s.min_gap_h * HOUR_S
    taken = [b.start for b in kept] + ([last_boost_ts] if last_boost_ts is not None else [])
    per_day: dict[int, int] = {}
    for t in taken:
        per_day[local_parts(t, tz)[3]] = per_day.get(local_parts(t, tz)[3], 0) + 1
    covered = np.zeros(n)
    for b in kept:  # a kept boost (also one already running) covers its draws first
        j0 = max(0, (b.start - slot0) // SLOT_S)
        if j0 < n and (ev := evaluate(j0, remaining)) is not None:
            remaining -= ev[1]
            covered += ev[1]
    chosen: list[HwCandidate] = []
    blocks = list(kept)
    best_rejected: HwCandidate | None = None
    excluded: dict[str, int] | None = None  # counted on the first pick only
    while True:
        best: tuple[HwCandidate, np.ndarray] | None = None
        count = excluded is None
        excluded = excluded if excluded is not None else dict.fromkeys(EXCLUDE_RULES, 0)
        for j0 in range(n):
            why = next((w for w in map(blocked, range(j0, j0 + width)) if w is not None), None)
            if why is not None:
                if count and why != "window" and blocked(j0) != "window":
                    excluded[why] += 1
                continue
            ts = slot0 + j0 * SLOT_S
            day = local_parts(ts, tz)[3]
            if per_day.get(day, 0) >= s.max_per_day or any(abs(ts - t) < gap for t in taken):
                if count:
                    excluded["per_day" if per_day.get(day, 0) >= s.max_per_day else "gap"] += 1
                continue
            ev = evaluate(j0, remaining)
            if ev is None and count:
                excluded["tank_hot"] += 1
            if ev is not None and (best is None or ev[0].value > best[0].value):
                best = ev
        if best is None:
            break
        cand, cover = best
        if cand.value < s.min_spread_rel * p_ref * cand.boost_kwh:
            best_rejected = cand
            break
        chosen.append(cand)
        remaining = np.maximum(0.0, remaining - cover)
        covered += cover
        taken.append(cand.start)
        day = local_parts(cand.start, tz)[3]
        per_day[day] = per_day.get(day, 0) + 1
        blocks.append(HwBlock(start=cand.start, end=cand.end, kwh=cand.boost_kwh, planned_at=now,
                              locked=cand.start - now <= HW_LOCK_S))  # fmt: skip
    return HwPlan(
        blocks=tuple(sorted(blocks, key=lambda b: b.start)), chosen=tuple(chosen), best_rejected=best_rejected,
        covered=tuple(float(v) for v in covered), margin_per_kwh=s.min_spread_rel * p_ref,
        excluded=tuple((k, v) for k, v in (excluded or {}).items() if v),
    )  # fmt: skip


def share_reduction(plan: HwPlan, pat: HwPattern) -> tuple[float, ...]:
    """Hot-water time share per slot (from slot0) the planned boosts take away from the natural profile."""
    denom = max(0.1, pat.cop * pat.p_hw_kw * _Q_H)
    return tuple(min(1.0, c / denom) for c in plan.covered)

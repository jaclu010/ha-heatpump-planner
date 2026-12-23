"""Reason selection and the English explanation template; the translations cover other languages."""

from __future__ import annotations

import math
from datetime import datetime

import numpy as np

from .timegrid import zone
from .types import HOUR_S, SLOT_S, PlanInputs, PlannedBlock, PlanResult, Reason

FLOOR_LOOKAHEAD_S = 2 * HOUR_S
CHEAP_PCT, DEAR_PCT = 35, 65
RECOVER_WINDOW_H = 3
# Reasons the planner records on block 0 from the solve itself (rows 1, 3, 4, 6 of the table)
SOLVE_MARKERS = (Reason.FLOOR_PROTECT, Reason.ROBUSTNESS_BUMP, Reason.HEATER_AVOID, Reason.TARIFF_CAP,
                 Reason.HEATER_CHEAP, Reason.SATURATED, Reason.SETTLED)  # fmt: skip

HEAD = "Offset {offset:+d} (base {base:+d}): "
TAIL = " Indoor {t_in:.1f} °C (±{sigma:.2f}). Expected 24 h saving {saving_24h:.2f} {currency}."
TEMPLATES: dict[str, str] = {
    Reason.FLOOR_PROTECT: "protecting the minimum temperature {floor:.1f} °C.",
    Reason.CEILING_PROTECT: "indoor is above the upper limit {upper:.1f} °C.",
    Reason.ROBUSTNESS_BUMP: "a colder-than-expected case would fall below {floor:.1f} °C, so heating a little more.",
    Reason.HEATER_AVOID: "kept low so the degree minutes stay clear of the electric heater: coasting is cheaper here than heater heat ({heater_kwh_24h:.1f} kWh, {heater_cost_24h:.2f} {currency} planned in 24 h).",
    Reason.HEATER_CHEAP: "the compressor is at its capacity and electricity is cheap ({price:.2f} {currency}/kWh), so the electric heater runs on purpose now: {heater_kwh_24h:.1f} kWh for {heater_cost_24h:.2f} {currency} in 24 h, {heater_dear_kwh:.1f} kWh of it in dear hours.",
    Reason.SATURATED: "the compressor is at its capacity; a higher offset would only drain the degree minutes into the electric heater. Heater planned: {heater_kwh_24h:.1f} kWh, {heater_cost_24h:.2f} {currency} in 24 h.",
    Reason.SETTLED: "holding {offset:+d}; switching to {settle_alt:+d} would gain only {settle_gain:.2f} {currency} in the next {settle_h:.0f} h.",
    Reason.HW_BOOST: "the pump is making hot water now (its own cycle or a planned boost).",
    Reason.TARIFF_CAP: "keeping power under the {cap:.1f} kW peak level.",
    Reason.PREHEAT_CHEAP: "price {price:.2f} {currency}/kWh is in the cheapest {rank_pct:.0f} % of the next {horizon_h:.0f} h; storing heat.",
    Reason.COAST_EXPENSIVE: "price {price:.2f} {currency}/kWh is in the top {rank_top_pct:.0f} % of the next {horizon_h:.0f} h; cheaper hours {cheap_from}–{cheap_to} will recover.",
    Reason.RECOVER_BELOW_BAND: "recovering towards {target:.1f} °C from below the comfort band.",
    Reason.QUIET_NIGHT: "quiet night, no boosting.",
    Reason.MORNING_RAMP: "morning ramp towards {target:.1f} °C.",
    Reason.HOLD_TARGET: "holding {target:.1f} °C.",
    Reason.BASE_CLAMPED_LOW: "held at the lowest allowed offset {offset_min:+d}; the model's neutral is {neutral:+.1f}.",
    Reason.BASE_CLAMPED_HIGH: "held at the highest allowed offset {offset_max:+d}; the model's neutral is {neutral:+.1f}.",
}
DEFAULT_TEMPLATE = "{reason}."


def render(
    reason: Reason | str, values: dict[str, str | float], templates: dict[str, str] | None = None
) -> str:
    """Fill HEAD + reason template + TAIL; a missing placeholder falls back to the bare template name."""
    t = templates or TEMPLATES
    body = t.get(str(reason), DEFAULT_TEMPLATE)
    try:
        return (HEAD + body + TAIL).format(**values)
    except (KeyError, ValueError, IndexError):
        return f"{reason}"


def clamp_reason(base: int, neutral: float, offset_min: int, offset_max: int) -> Reason | None:
    """BASE_CLAMPED_LOW/HIGH when the base offset is the offset limit because the neutral lies beyond it."""
    if not math.isfinite(neutral):
        return None
    if base <= offset_min and round(neutral) < offset_min:
        return Reason.BASE_CLAMPED_LOW
    if base >= offset_max and round(neutral) > offset_max:
        return Reason.BASE_CLAMPED_HIGH
    return None


def block_reason(blk: PlannedBlock, marker: Reason | None, t_now: float | None, upper: float,
                 floor_soon: bool, hw_now: bool, ramp: bool, cheap: float, dear: float,
                 clamp: Reason | None = None) -> Reason:  # fmt: skip
    """First matching row of the reason table for one block; `marker` carries the solve's own findings.

    `clamp` (from `clamp_reason`) replaces HOLD_TARGET when the block holds a base that is only the offset
    limit: the plan is not holding the target there, it is held at the limit. Pre-heat and coast need the
    offset really above / below the base."""
    t = blk.t_in_end if t_now is None else t_now
    rows = (
        (floor_soon or marker == Reason.FLOOR_PROTECT, Reason.FLOOR_PROTECT),
        (t > upper, Reason.CEILING_PROTECT),
        (marker == Reason.ROBUSTNESS_BUMP, Reason.ROBUSTNESS_BUMP),
        (marker == Reason.HEATER_AVOID, Reason.HEATER_AVOID),
        (hw_now, Reason.HW_BOOST),
        (marker == Reason.HEATER_CHEAP, Reason.HEATER_CHEAP),
        (marker == Reason.SATURATED, Reason.SATURATED),
        (marker == Reason.TARIFF_CAP, Reason.TARIFF_CAP),
        (marker == Reason.SETTLED, Reason.SETTLED),
        (blk.offset > blk.base_offset and blk.price <= cheap and blk.price < dear, Reason.PREHEAT_CHEAP),
        (blk.offset < blk.base_offset and blk.price >= dear and blk.price > cheap, Reason.COAST_EXPENSIVE),
        (t < blk.lower, Reason.RECOVER_BELOW_BAND),
        (blk.quiet, Reason.QUIET_NIGHT),
        (ramp, Reason.MORNING_RAMP),
        (clamp is not None and blk.offset == blk.base_offset, clamp),
    )
    return next((r for cond, r in rows if cond), Reason.HOLD_TARGET)


def explain(result: PlanResult, inp: PlanInputs) -> tuple[Reason, str, dict[str, str | float]]:
    """Reason for block 0, the English text and the template variables.

    Block 0's `reason` may carry a solve marker (FLOOR_PROTECT from a lifted quiet cap, ROBUSTNESS_BUMP,
    HEATER_AVOID, TARIFF_CAP); everything else is derived from the plan and the inputs.
    """
    b0 = result.blocks[0]
    prices = np.array([b.price for b in result.blocks])
    cheap, dear = np.percentile(prices, CHEAP_PCT), np.percentile(prices, DEAR_PCT)
    floor_soon = _floor_soon(result, inp)
    marker = b0.reason if b0.reason in SOLVE_MARKERS else None
    upper = _comfort_now(inp, "upper")
    hw_now = any(h.start <= inp.now < h.end for h in inp.hw_blocks) or b0.hw
    ramp = bool(_comfort_now(inp, "ramp"))
    s = inp.settings
    clamp = clamp_reason(b0.base_offset, result.neutral_offset, s.offset_min, s.offset_max)
    reason = block_reason(b0, marker, inp.t_in, upper, floor_soon, hw_now, ramp, cheap, dear, clamp)
    values = explain_vars(result, inp, reason, prices)
    return reason, render(reason, values), values


def explain_vars(result: PlanResult, inp: PlanInputs, reason: Reason, prices: np.ndarray
                 ) -> dict[str, str | float]:  # fmt: skip
    b0 = result.blocks[0]
    cheap_from, cheap_to = _cheapest_window(result, inp.tz)
    cap = next((v for v in result.caps.values() if math.isfinite(v)), math.nan)
    return {
        "reason": str(reason),
        "offset": int(result.requested_offset),
        "base": int(b0.base_offset),
        "price": round(b0.price, 3),
        "currency": inp.prices.currency,
        "rank_pct": round(float((prices <= b0.price).mean() * 100), 0),
        "rank_top_pct": round(float((prices >= b0.price).mean() * 100), 0),
        "horizon_h": round((result.blocks[-1].end - result.blocks[0].start) / HOUR_S, 0),
        "t_in": round(inp.t_in, 2),
        "sigma": round(inp.t_in_sigma, 2),
        "target": round(b0.target, 2),
        "lower": round(b0.lower, 2),
        "upper": round(_comfort_now(inp, "upper"), 2),
        "floor": round(_comfort_now(inp, "floor"), 2),
        "cap": round(cap, 2) if math.isfinite(cap) else 0.0,
        "cheap_from": cheap_from,
        "cheap_to": cheap_to,
        "saving_24h": round(result.baseline_cost_24h - result.expected_cost_24h, 2),
        "neutral": round(result.neutral_offset, 2) if math.isfinite(result.neutral_offset) else 0.0,
        "offset_min": int(inp.settings.offset_min),
        "offset_max": int(inp.settings.offset_max),
        **_heater_vars(result),
        **_settle_vars(result),
    }


def _settle_vars(result: PlanResult) -> dict[str, float]:
    """v0.4.5: the settled pair (0 without a wobble)."""
    st = result.settle
    if st is None:
        return {"settle_alt": 0, "settle_gain": 0.0, "settle_h": 0.0}
    return {"settle_alt": int(st.alternative), "settle_gain": round(max(0.0, st.gain), 2),
            "settle_h": float(st.window_h)}  # fmt: skip


def _heater_vars(result: PlanResult) -> dict[str, float]:
    """v0.4.2: the heater's planned energy and money over 24 h (0 without a heater plan)."""
    hp = result.heater
    if hp is None:
        return {"heater_kwh_24h": 0.0, "heater_cost_24h": 0.0, "heater_dear_kwh": 0.0}
    return {
        "heater_kwh_24h": round(hp.kwh_24h, 2),
        "heater_cost_24h": round(hp.cost_24h, 2),
        "heater_dear_kwh": round(hp.kwh_by_band[2], 2),
    }


def _comfort_now(inp: PlanInputs, key: str) -> float:
    c = inp.comfort
    vals = getattr(c, key)
    i = min(max((inp.now - inp.now % SLOT_S - c.start) // SLOT_S, 0), len(vals) - 1)
    return float(vals[i])


def _floor_soon(result: PlanResult, inp: PlanInputs) -> bool:
    """The plan's own trajectory dips below the floor within 2 h (floor term > 0)."""
    c = inp.comfort
    for end, T in result.trajectory:
        if end > inp.now + FLOOR_LOOKAHEAD_S:
            break
        i = (end - SLOT_S - c.start) // SLOT_S
        if 0 <= i < len(c.floor) and T < c.floor[i]:
            return True
    return False


def _cheapest_window(result: PlanResult, tz: str) -> tuple[str, str]:
    """Local HH:MM bounds of the cheapest 3-h stretch of blocks within the next 24 h."""
    blocks = [b for b in result.blocks if b.start < result.blocks[0].start + 24 * HOUR_S]
    best, best_i, best_j = math.inf, 0, 0
    for i in range(len(blocks)):
        j, energy_h, cost = i, 0.0, 0.0
        while j < len(blocks) and energy_h < RECOVER_WINDOW_H:
            dur = (blocks[j].end - blocks[j].start) / HOUR_S
            energy_h, cost, j = energy_h + dur, cost + blocks[j].price * dur, j + 1
        if energy_h >= RECOVER_WINDOW_H and cost / energy_h < best:
            best, best_i, best_j = cost / energy_h, i, j - 1
    if not blocks:
        return "", ""
    fmt = "%H:%M"
    return (datetime.fromtimestamp(blocks[best_i].start, zone(tz)).strftime(fmt),
            datetime.fromtimestamp(blocks[best_j].end, zone(tz)).strftime(fmt))  # fmt: skip

"""Degraded-mode rule policy: base + indoor P-term + price term, never below base when cold."""

from __future__ import annotations

import math

import numpy as np

from .comfort import schedule_arrays
from .defaults import PRICE_MIN_KNOWN_H
from .types import HOUR_S, SLOT_S, PlanInputs, Reason

P_GAIN = 1.2  # steps per K below target (≈ 1 step per 0.8 K)
I_TERM_MAX = 2
CHEAP_Q, DEAR_Q = 25, 75
PREHEAT_MAX_ABOVE = 0.3  # K above target where a cheap price still adds a step
COAST_MIN_ABOVE_LOWER = 0.2  # K above lower needed before an expensive price takes a step off
PRICE_TERM_MIN_H = 1.0


def _price_term(inp: PlanInputs, t: float | None, quiet: bool, lower: float, target: float,
                prices_known_h: float) -> int:  # fmt: skip
    """+1 cheap / −1 expensive against the next 24 h of known prices; 0 with under 1 h known."""
    if prices_known_h < PRICE_TERM_MIN_H:
        return 0
    p = inp.prices
    i0 = (inp.now - inp.now % SLOT_S - p.start) // SLOT_S
    known = [v for i, (v, est) in enumerate(zip(p.total, p.estimated, strict=True))
             if i0 <= i < i0 + 96 and not est and math.isfinite(v)]  # fmt: skip
    if not known or not 0 <= i0 < len(p.total):
        return 0
    now_price = p.total[i0]
    if now_price <= np.percentile(known, CHEAP_Q) and (t is None or t <= target + PREHEAT_MAX_ABOVE):
        return 1
    if t is not None and not quiet and now_price >= np.percentile(known, DEAR_Q):
        return -1 if t >= lower + COAST_MIN_ABOVE_LOWER else 0
    return 0


def rule_offset(inp: PlanInputs, base: int, indoor_known: bool, prices_known_h: float) -> tuple[int, Reason]:
    """Requested offset and reason. Without an indoor value the policy never goes below `base`."""
    s = inp.settings
    c = {k: v[0] for k, v in schedule_arrays(inp.comfort, inp.now - inp.now % SLOT_S, 1).items()}
    target, lower, floor, quiet = float(c["target"]), float(c["lower"]), float(c["floor"]), bool(c["quiet"])
    t = inp.t_in if indoor_known else None
    auth = max(1, s.authority)
    p_term = _price_term(inp, t, quiet, lower, target, prices_known_h)
    i_term = int(np.clip(round(P_GAIN * (target - t)), -I_TERM_MAX, I_TERM_MAX)) if t is not None else 0
    o = int(np.clip(base + i_term + p_term, base - auth, base + auth))
    reason = Reason.HOLD_TARGET
    if p_term > 0:
        reason = Reason.PREHEAT_CHEAP
    elif p_term < 0:
        reason = Reason.COAST_EXPENSIVE
    if quiet and s.quiet_no_boost and o > base and (t is None or t >= lower):
        o, reason = base, Reason.QUIET_NIGHT  # in quiet slots `lower` is the quiet floor
    if t is None:
        o = max(o, base)
    elif t < floor:
        o, reason = base + auth, Reason.FLOOR_PROTECT
    elif t < lower:
        o, reason = max(o, base), Reason.RECOVER_BELOW_BAND
    o = int(np.clip(o, s.offset_min, s.offset_max))
    # pre-heat / coast only when the offset really is above / below the base (the limits can cancel it)
    if (reason == Reason.COAST_EXPENSIVE and o >= base) or (reason == Reason.PREHEAT_CHEAP and o <= base):
        reason = Reason.HOLD_TARGET
    if reason in (Reason.HOLD_TARGET, Reason.PREHEAT_CHEAP, Reason.COAST_EXPENSIVE):
        if not indoor_known:
            reason = Reason.INDOOR_UNKNOWN
        elif prices_known_h < PRICE_MIN_KNOWN_H:
            reason = Reason.PRICES_SHORT
    return o, reason


def prices_known_h(inp: PlanInputs) -> float:
    """Hours of known (not estimated) prices ahead of now."""
    return max(0.0, (inp.prices.known_until - inp.now) / HOUR_S)

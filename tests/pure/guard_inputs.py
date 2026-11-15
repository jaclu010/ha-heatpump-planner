"""Synthetic GuardInputs builder for the guard and writer tests."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from custom_components.heatpump_planner.core import defaults as d
from custom_components.heatpump_planner.core.types import (
    ControlTier,
    GuardInputs,
    Mode,
    PlannerSettings,
    WriteLimits,
)

NOW = 1_794_000_000

SETTINGS = PlannerSettings(
    offset_min=d.OFFSET_MIN,
    offset_max=d.OFFSET_MAX,
    offset_step=1.0,
    fallback_offset=d.FALLBACK_OFFSET,
    authority=1,
    max_authority=d.MAX_AUTHORITY,
    up_per_block=d.UP_PER_BLOCK,
    down_per_block=d.DOWN_PER_BLOCK,
    switch_cost=d.SWITCH_KWH,
    switch_cost_per_step=d.SWITCH_STEP_KWH,
    flex_scale=1.0,
    horizon_h=d.HORIZON_H,
    fine_zone_h=d.FINE_ZONE_H,
    fine_block_min=d.FINE_BLOCK_MIN,
    max_supply_c=d.MAX_SUPPLY_C,
    quiet_no_boost=True,
    robust_check=True,
    dm_margin=d.DM_PLAN_MARGIN,
)

LIMITS = WriteLimits(
    min_interval_s=d.MIN_WRITE_INTERVAL_S,
    emergency_interval_s=d.EMERGENCY_INTERVAL_S,
    up_per_write=d.UP_PER_WRITE,
    down_per_write=d.DOWN_PER_WRITE,
    daily_budget=d.DAILY_WRITE_BUDGET,
    startup_grace_s=d.STARTUP_GRACE_S,
    external_hold_s=d.EXTERNAL_HOLD_S,
    user_hold_s=d.USER_HOLD_S,
)

BASE = GuardInputs(
    now=NOW,
    mode=Mode.LIVE,
    tier=ControlTier.MPC,
    requested=1,
    current=0.0,
    output_available=True,
    entity_min=-10.0,
    entity_max=10.0,
    entity_step=1.0,
    settings=SETTINGS,
    limits=LIMITS,
    last_write_ts=None,
    last_write_value=None,
    writes_last_24h=0,
    ready_since=NOW - 3600,
    lockout_until=None,
    external_hold_until=None,
    override_value=None,
    base_now=0,
    t_in=20.0,
    t_in_sigma=0.2,
    floor_now=18.5,
    dm=-300.0,
    heater_start=-700.0,
    dm_guard_margin=d.DM_GUARD_MARGIN,
    heater_on=False,
    ts_pred_for={},
)


def gi(*, authority: int | None = None, **kw: Any) -> GuardInputs:
    """BASE with fields replaced; `authority` replaces settings.authority."""
    g = replace(BASE, **kw)
    if authority is not None:
        g = replace(g, settings=replace(g.settings, authority=authority))
    return g

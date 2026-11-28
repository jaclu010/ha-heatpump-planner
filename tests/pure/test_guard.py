"""Write guard: one test per rule, precedence, shadow, emergency, authority, DM guard, budget, property."""

from __future__ import annotations

import random

import pytest

from custom_components.heatpump_planner.core.guard import decide_write
from custom_components.heatpump_planner.core.types import ControlTier, Mode, Reason

from .guard_inputs import NOW, gi


def _ok(dec, value: int, reason: Reason = Reason.HOLD_TARGET) -> None:
    assert (dec.write, dec.value, dec.reason) == (True, value, reason)


def _blocked(dec, reason: Reason) -> None:
    assert dec.write is False and dec.value is None and dec.reason == reason


# --- 1. Mode -------------------------------------------------------------------------------------------------


def test_mode_off_never_writes() -> None:
    dec = decide_write(gi(mode=Mode.OFF))
    _blocked(dec, Reason.MODE_OFF)
    assert dec.target_value == 1


def test_shadow_reports_would_write() -> None:
    dec = decide_write(gi(mode=Mode.SHADOW, requested=3, authority=3))
    assert (dec.write, dec.value, dec.target_value, dec.reason) == (False, 1, 3, Reason.SHADOW)
    assert "live:rate_limited" in dec.notes


def test_shadow_value_none_when_live_would_not_write() -> None:
    dec = decide_write(gi(mode=Mode.SHADOW, last_write_ts=NOW - 60))
    _blocked(dec, Reason.SHADOW)
    assert "live:min_interval" in dec.notes


# --- 2. Output unavailable -----------------------------------------------------------------------------------


@pytest.mark.parametrize("kw", [{"output_available": False}, {"current": None}])
def test_output_unavailable(kw: dict) -> None:
    dec = decide_write(gi(**kw))
    _blocked(dec, Reason.OUTPUT_UNAVAILABLE)
    assert dec.target_value == 1


# --- 3. Bounds, authority, supply limit ----------------------------------------------------------------------


def test_bounds_offset_and_entity_range() -> None:
    assert decide_write(gi(requested=7, authority=10)).target_value == 3  # offset_max
    assert decide_write(gi(requested=7, authority=10, entity_max=2.0)).target_value == 2
    assert decide_write(gi(requested=-9, authority=10)).target_value == -3


def test_bounds_snap_to_entity_step() -> None:
    dec = decide_write(gi(requested=1, entity_min=-10.0, entity_step=2.0, current=0.0))
    assert dec.target_value in (0, 2) and dec.target_value % 2 == 0


def test_authority_clamp() -> None:
    dec = decide_write(gi(requested=3, current=1.0, authority=1))
    assert dec.target_value == 1
    _blocked(dec, Reason.DEADBAND)
    assert "authority_clamp" in dec.notes
    assert decide_write(gi(requested=-3, current=0.0, authority=1, base_now=0)).value == -1


def test_authority_zero_pins_base() -> None:
    assert decide_write(gi(requested=2, current=-1.0, authority=0, base_now=0)).value == 0


def test_authority_move_toward_window_from_below() -> None:
    # current −3 is outside [base−1, base+1] = [−1, 1]: anything between −3 and 1 is allowed
    assert decide_write(gi(current=-3.0, requested=-3)).reason == Reason.DEADBAND  # may stay
    _ok(decide_write(gi(current=-3.0, requested=-2)), -2)
    dec = decide_write(gi(current=-3.0, requested=3))
    assert dec.target_value == 1 and dec.value == -2 and dec.reason == Reason.RATE_LIMITED


def test_authority_move_toward_window_from_above() -> None:
    assert decide_write(gi(current=3.0, requested=3)).reason == Reason.DEADBAND
    _ok(decide_write(gi(current=3.0, requested=2)), 2)
    assert decide_write(gi(current=3.0, requested=-3)).target_value == -1


def test_authority_never_moves_away_from_window() -> None:
    dec = decide_write(gi(current=-1.0, requested=-3, base_now=1, authority=1))
    assert dec.target_value == -1 and not dec.write  # window [0, 2]: never further down than −1


def test_supply_limit_lowers_target() -> None:
    dec = decide_write(gi(requested=1, current=-1.0, ts_pred_for={-1: 40.0, 0: 50.0, 1: 56.0}))
    _ok(dec, 0, Reason.SUPPLY_LIMIT)
    assert dec.target_value == 0


def test_supply_limit_blocks_instead_of_deadband() -> None:
    _blocked(decide_write(gi(requested=1, ts_pred_for={0: 50.0, 1: 56.0})), Reason.SUPPLY_LIMIT)


def test_supply_limit_lowest_offset_always_allowed() -> None:
    dec = decide_write(gi(requested=0, current=-3.0, ts_pred_for={v: 60.0 for v in range(-3, 4)}))
    assert dec.target_value == -3


def test_supply_limit_never_lowers_in_emergency() -> None:
    # Below the floor and every offset above max_supply_c: hold, never a decrease marked emergency.
    hot = {v: 60.0 for v in range(-10, 11)}
    dec = decide_write(gi(t_in=18.0, requested=0, current=0.0, authority=2, ts_pred_for=hot))
    _blocked(dec, Reason.SUPPLY_LIMIT)
    assert dec.emergency and dec.target_value == 0
    # A limit that still allows the step up leaves the emergency raise alone.
    ok = {v: 50.0 + 5.0 * v for v in range(-10, 11)}  # +1 → 55 allowed, +2 → 60 not
    dec = decide_write(gi(t_in=18.0, requested=0, current=0.0, authority=2, ts_pred_for=ok))
    _ok(dec, 1, Reason.FLOOR_PROTECT)


def test_supply_limit_never_lowers_in_hold() -> None:
    hot = {v: 60.0 for v in range(-10, 11)}
    dec = decide_write(gi(tier=ControlTier.HOLD, requested=1, current=0.0, base_now=1, ts_pred_for=hot))
    _blocked(dec, Reason.SUPPLY_LIMIT)
    assert dec.target_value == 0
    # MPC/RULE may still be lowered by it, through the normal (non-emergency) path.
    dec = decide_write(gi(requested=0, current=0.0, authority=2, ts_pred_for=hot))
    assert dec.write and dec.value == -2 and not dec.emergency


# --- 4. Emergency --------------------------------------------------------------------------------------------


def test_emergency_raises_at_least_one_step() -> None:
    dec = decide_write(gi(t_in=18.0, requested=0, current=0.0))
    _ok(dec, 1, Reason.FLOOR_PROTECT)
    assert dec.emergency


def test_emergency_sigma_clause() -> None:
    assert decide_write(gi(t_in=18.4, t_in_sigma=0.05, requested=0)).emergency
    # Never colder: an uncertain estimate just above the floor counts as below it; σ is capped at 0.3.
    assert decide_write(gi(t_in=18.6, t_in_sigma=0.5, requested=0)).emergency
    assert not decide_write(gi(t_in=18.85, t_in_sigma=5.0, requested=0)).emergency
    assert not decide_write(gi(t_in=18.6, t_in_sigma=0.05, requested=0)).emergency


def test_emergency_lifts_authority_to_two() -> None:
    _ok(decide_write(gi(t_in=18.0, current=1.0, requested=1, authority=1)), 2, Reason.FLOOR_PROTECT)
    dec = decide_write(gi(t_in=18.0, current=2.0, requested=2, authority=1))
    _blocked(dec, Reason.DEADBAND)  # already at base + 2: hold, never lower
    assert dec.target_value == 2
    _ok(decide_write(gi(t_in=18.0, current=2.0, requested=3, authority=3)), 3, Reason.FLOOR_PROTECT)


def test_emergency_never_lowers_from_above_bounds() -> None:
    dec = decide_write(gi(t_in=18.0, current=5.0, requested=-3, authority=1))
    assert dec.target_value >= 5 and not dec.write


def test_emergency_entity_bounds_still_apply() -> None:
    _blocked(
        decide_write(gi(t_in=18.0, current=10.0, requested=10, authority=20, base_now=9)), Reason.DEADBAND
    )


def test_emergency_bypasses_min_interval_not_emergency_interval() -> None:
    _ok(decide_write(gi(t_in=18.0, requested=0, last_write_ts=NOW - 900)), 1, Reason.FLOOR_PROTECT)
    _blocked(decide_write(gi(t_in=18.0, requested=0, last_write_ts=NOW - 300)), Reason.MIN_INTERVAL)


def test_emergency_bypasses_dm_guard_and_budget() -> None:
    dec = decide_write(gi(t_in=18.0, requested=0, dm=-690.0, heater_on=True, writes_last_24h=99))
    _ok(dec, 1, Reason.FLOOR_PROTECT)


def test_emergency_in_lockout_writes_once() -> None:
    lock = NOW + 3600
    dec = decide_write(gi(t_in=18.0, requested=0, lockout_until=lock, last_write_ts=NOW - 30000))
    _ok(dec, 1, Reason.FLOOR_PROTECT)
    assert "emergency_in_lockout" in dec.notes
    _blocked(
        decide_write(gi(t_in=18.0, lockout_until=lock, last_write_ts=NOW - 1200)), Reason.CONFLICT_LOCKOUT
    )


def test_emergency_in_hold() -> None:
    dec = decide_write(gi(t_in=18.0, requested=0, external_hold_until=NOW + 600))
    assert dec.write and "emergency_in_hold" in dec.notes


def test_emergency_respects_grace() -> None:
    _blocked(decide_write(gi(t_in=18.0, ready_since=None)), Reason.STARTUP_GRACE)


# --- 5. DM guard ---------------------------------------------------------------------------------------------


def test_dm_guard_blocks_increase_near_heater_start() -> None:
    # heater_start -700: within one hot-water cycle (270) no increase; above it the increase goes ahead
    _blocked(decide_write(gi(dm=-660.0, requested=1)), Reason.DM_GUARD)
    _blocked(decide_write(gi(dm=-440.0, requested=1)), Reason.DM_GUARD)
    _ok(decide_write(gi(dm=-420.0, requested=1)), 1)
    # within one cycle also coming back up to the base after coasting waits (the heater is the costlier risk)
    _blocked(decide_write(gi(dm=-450.0, requested=0, current=-2.0, base_now=0)), Reason.DM_GUARD)
    # v0.1 behaviour with the hot-water margin switched off: only dm_guard_margin (50) counts
    _ok(decide_write(gi(dm=-640.0, requested=1, hw_cycle_dm=0.0)), 1)


def test_hw_guard_no_increase_during_hot_water() -> None:
    _blocked(decide_write(gi(dm=-100.0, requested=1, hw_active=True)), Reason.HW_GUARD)
    _ok(decide_write(gi(dm=-100.0, requested=-1, hw_active=True)), -1)  # lowering still goes ahead
    _ok(decide_write(gi(dm=-100.0, requested=1, hw_active=False)), 1)


def test_dm_guard_uses_forecast_dm() -> None:
    _blocked(decide_write(gi(dm=-100.0, dm_forecast=-500.0, requested=1)), Reason.DM_GUARD)
    _ok(decide_write(gi(dm=-100.0, dm_forecast=-400.0, requested=1)), 1)
    _ok(decide_write(gi(dm=None, dm_forecast=-500.0, heater_start=None, requested=1)), 1)


def test_emergency_overrides_hw_guard() -> None:
    dec = decide_write(gi(dm=-100.0, requested=0, hw_active=True, t_in=17.0, floor_now=18.0))
    assert dec.write and dec.emergency and dec.value == 1


def test_dm_guard_blocks_increase_while_heater_on() -> None:
    _blocked(decide_write(gi(heater_on=True, dm=None, requested=1)), Reason.DM_GUARD)


def test_dm_guard_never_forces_a_decrease() -> None:
    _blocked(decide_write(gi(dm=-900.0, heater_on=True, requested=0)), Reason.DEADBAND)
    dec = decide_write(gi(dm=-900.0, heater_on=True, requested=1, current=1.0, base_now=1))
    assert dec.reason == Reason.DEADBAND
    _ok(decide_write(gi(dm=-900.0, requested=-1)), -1)  # a planned decrease still goes ahead


def test_dm_guard_off_without_healthy_inputs() -> None:
    _ok(decide_write(gi(dm=None, heater_on=None, requested=1)), 1)
    _ok(decide_write(gi(dm=-690.0, heater_start=None, requested=1)), 1)


# --- 6. Lockouts ---------------------------------------------------------------------------------------------


def test_conflict_lockout() -> None:
    _blocked(decide_write(gi(lockout_until=NOW + 1)), Reason.CONFLICT_LOCKOUT)
    _ok(decide_write(gi(lockout_until=NOW)), 1)


def test_external_hold() -> None:
    _blocked(decide_write(gi(external_hold_until=NOW + 1)), Reason.EXTERNAL_HOLD)
    _ok(decide_write(gi(external_hold_until=NOW - 1)), 1)


# --- 7–11 ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ready", "ok"), [(None, False), (NOW - 100, False), (NOW - 299, False), (NOW - 300, True)]
)
def test_startup_grace(ready: int | None, ok: bool) -> None:
    dec = decide_write(gi(ready_since=ready))
    assert dec.write is ok and (ok or dec.reason == Reason.STARTUP_GRACE)


def test_deadband() -> None:
    _blocked(decide_write(gi(requested=0, current=0.3)), Reason.DEADBAND)
    _ok(decide_write(gi(requested=0, current=-0.6)), 0)


def test_min_interval() -> None:
    _blocked(decide_write(gi(last_write_ts=NOW - 1799)), Reason.MIN_INTERVAL)
    _ok(decide_write(gi(last_write_ts=NOW - 1800)), 1)


def test_step_limits() -> None:
    dec = decide_write(gi(requested=3, authority=3))
    _ok(dec, 1, Reason.RATE_LIMITED)
    assert dec.target_value == 3 and "rate_limited" in dec.notes
    _ok(decide_write(gi(requested=-3, authority=3)), -2, Reason.RATE_LIMITED)
    _ok(decide_write(gi(requested=-2, authority=3)), -2)


def test_budget() -> None:
    _blocked(decide_write(gi(writes_last_24h=24)), Reason.WRITE_BUDGET)
    _ok(decide_write(gi(writes_last_24h=23)), 1)


# --- Tiers -----------------------------------------------------------------------------------------------------


def test_override_only_entity_bounds_and_emergency_interval() -> None:
    kw = {"tier": ControlTier.OVERRIDE, "override_value": 5, "requested": 0}
    hostile = {
        "lockout_until": NOW + 99,
        "writes_last_24h": 99,
        "heater_on": True,
        "last_write_ts": NOW - 700,
    }
    dec = decide_write(gi(**kw, **hostile))
    _ok(dec, 5, Reason.USER_OVERRIDE)
    _blocked(decide_write(gi(**kw, last_write_ts=NOW - 300)), Reason.MIN_INTERVAL)
    assert decide_write(gi(**{**kw, "override_value": 20})).value == 10


def test_tier_reasons() -> None:
    _ok(decide_write(gi(tier=ControlTier.HOLD)), 1, Reason.INPUTS_DEGRADED)
    _ok(decide_write(gi(tier=ControlTier.RULE)), 1, Reason.HOLD_TARGET)


# --- Precedence ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"mode": Mode.OFF, "output_available": False}, Reason.MODE_OFF),
        ({"mode": Mode.SHADOW, "lockout_until": NOW + 9}, Reason.SHADOW),
        (
            {"output_available": False, "lockout_until": NOW + 9, "ready_since": None},
            Reason.OUTPUT_UNAVAILABLE,
        ),
        ({"heater_on": True, "lockout_until": NOW + 9}, Reason.DM_GUARD),
        ({"lockout_until": NOW + 9, "external_hold_until": NOW + 9}, Reason.CONFLICT_LOCKOUT),
        ({"external_hold_until": NOW + 9, "ready_since": None}, Reason.EXTERNAL_HOLD),
        ({"ready_since": None, "requested": 0}, Reason.STARTUP_GRACE),
        ({"requested": 0, "last_write_ts": NOW - 60}, Reason.DEADBAND),
        ({"last_write_ts": NOW - 60, "writes_last_24h": 99}, Reason.MIN_INTERVAL),
    ],
)
def test_precedence(kw: dict, reason: Reason) -> None:
    assert decide_write(gi(**kw)).reason == reason


# --- Property test ---------------------------------------------------------------------------------------------


def _random_inputs(rng: random.Random):
    emin = float(rng.choice([-10, -5, -3, -1]))
    emax = float(rng.choice([1, 3, 5, 10]))
    cur = rng.choice([None, *range(int(emin), int(emax) + 1)])
    auth = rng.randint(0, 4)
    ts = {v: 30.0 + 5.0 * v for v in range(-10, 11)} if rng.random() < 0.3 else {}
    return gi(
        mode=rng.choice([Mode.LIVE, Mode.LIVE, Mode.SHADOW, Mode.OFF]),
        tier=rng.choice([ControlTier.MPC, ControlTier.RULE, ControlTier.HOLD, ControlTier.OVERRIDE]),
        requested=rng.randint(-12, 12),
        override_value=rng.choice([None, rng.randint(-12, 12)]),
        current=None if cur is None else float(cur),
        output_available=rng.random() < 0.95,
        entity_min=emin,
        entity_max=emax,
        authority=auth,
        base_now=rng.randint(-4, 4),
        t_in=rng.choice([None, rng.uniform(17.0, 22.0)]),
        t_in_sigma=rng.uniform(0.0, 0.6),
        dm=rng.choice([None, rng.uniform(-900.0, 0.0)]),
        heater_on=rng.choice([None, False, True]),
        last_write_ts=rng.choice([None, NOW - rng.randint(0, 4000)]),
        writes_last_24h=rng.randint(0, 30),
        ready_since=rng.choice([None, NOW - rng.randint(0, 600)]),
        lockout_until=rng.choice([None, NOW + rng.randint(-100, 100)]),
        external_hold_until=rng.choice([None, NOW + rng.randint(-100, 100)]),
        ts_pred_for=ts,
    )


def test_property_written_value_respects_bounds_and_limits() -> None:
    rng = random.Random(7)
    writes = 0
    for _ in range(4000):
        g = _random_inputs(rng)
        dec = decide_write(g)
        if g.mode != Mode.LIVE:
            assert not dec.write
            continue
        if not dec.write:
            assert dec.value is None
            continue
        writes += 1
        v, cur, lim = dec.value, g.current, g.limits
        assert isinstance(v, int) and g.entity_min <= v <= g.entity_max
        assert cur is not None and g.output_available and abs(v - cur) >= 0.5
        assert g.ready_since is not None and g.now - g.ready_since >= lim.startup_grace_s
        since = None if g.last_write_ts is None else g.now - g.last_write_ts
        assert since is None or since >= lim.emergency_interval_s
        if g.tier == ControlTier.OVERRIDE:
            continue
        lo = max(g.settings.offset_min, g.entity_min)
        hi = min(g.settings.offset_max, g.entity_max)
        assert -lim.down_per_write <= v - cur <= lim.up_per_write
        assert min(lo, cur) <= v <= max(hi, cur)
        if dec.emergency:
            assert v > cur  # the supply limit never turns an emergency into a decrease
            assert v <= max(cur, g.base_now + max(g.settings.authority, 2))
            continue
        assert g.tier != ControlTier.HOLD or v > cur or "supply_limit" not in dec.notes
        auth = g.settings.authority
        if "supply_limit" not in dec.notes and lo <= g.base_now + auth and g.base_now - auth <= hi:
            assert min(g.base_now - auth, cur) <= v <= max(g.base_now + auth, cur)
        assert since is None or since >= lim.min_interval_s
        assert g.writes_last_24h < lim.daily_budget
        assert g.lockout_until is None or g.lockout_until <= g.now
        assert g.external_hold_until is None or g.external_hold_until <= g.now
        dm_risk = g.heater_on is True or (g.dm is not None and g.dm < g.heater_start + g.dm_guard_margin)
        assert not dm_risk or v < cur
        if g.ts_pred_for and "supply_limit" not in dec.notes:
            assert g.ts_pred_for[v] <= g.settings.max_supply_c or v < cur  # stepping down toward it
    assert writes > 100


def test_recovery_below_band_lifts_the_upward_window() -> None:
    """t_in below the band's lower edge: up to base + 2 at authority 1; downward stays base - 1."""
    cold = {"t_in": 19.4, "lower_now": 19.7, "authority": 1, "current": 1.0}
    _ok(decide_write(gi(requested=2, **cold)), 2)
    assert decide_write(gi(requested=3, **cold)).target_value == 2
    assert (
        decide_write(gi(requested=2, t_in=19.8, lower_now=19.7, authority=1, current=1.0)).target_value == 1
    )
    assert decide_write(gi(requested=-3, t_in=19.4, lower_now=19.7, authority=1, current=0.0)).value == -1
    # never while the hot-water/DM rule forbids increases
    blocked = decide_write(gi(requested=2, hw_active=True, **cold))
    assert blocked.target_value == 1 and not blocked.write
    assert decide_write(gi(requested=2, dm=-600.0, **cold)).target_value == 1
    # authority above 2 is not reduced
    assert decide_write(gi(requested=3, t_in=19.4, lower_now=19.7, authority=3, current=2.0)).value == 3

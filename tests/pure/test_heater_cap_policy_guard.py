"""v0.4.4: the heater-cap policy guard writes only where the cap binds, with hysteresis and a release reserve.

Field week in shadow (December): the v0.4.3 rule re-targeted the allowance every quarter (±0.5 kW, 20–40 writes a
day) while the heater (≤ 2.5 kW) never came near it. These tests pin the new rules in core.heater_cap."""

from __future__ import annotations

from dataclasses import replace

from custom_components.heatpump_planner.core.heater_cap import (
    BIND_MARGIN_KW,
    CAP_HEADROOM_KW,
    RAISE_HOLD_S,
    RESERVE_WRITES,
    CapGuardInputs,
    CapPolicy,
    decide_cap,
    violates,
)
from custom_components.heatpump_planner.core.types import Mode, Reason

NOW = 1_797_000_000 - 1_797_000_000 % 3600 + 600  # 10 min into an hour
Q = 900


def near(room: float, need: float, n: int = 4) -> tuple[tuple[int, int, float, float], ...]:
    """The plan's next n quarters, each with the same room and heater need."""
    s0 = NOW - NOW % Q
    return tuple((s0 + i * Q, s0 + (i + 1) * Q, room, need) for i in range(n))


BASE = CapGuardInputs(
    now=NOW, mode=Mode.LIVE, planned=6.5, current=6.5, nominal_kw=6.5, step_kw=0.5, min_kw=0.0,
    min_interval_s=900, max_writes_day=12, writes_24h=0, last_write_ts=None, hold_until=None,
    ready_since=NOW - 3600, t_in=20.5, t_in_sigma=0.1, floor=18.8, policy=CapPolicy(),
)  # fmt: skip


def g(policy: CapPolicy | None = None, **kw) -> CapGuardInputs:
    return replace(BASE, policy=policy if policy is not None else BASE.policy, **kw)


def test_no_write_while_the_cap_does_not_bind() -> None:
    """The field pattern: room 2–5.5 kW, heater ≤ 2.5 kW below it -> nothing written, whatever the plan's cap."""
    for room in (2.9, 3.5, 4.0, 5.5):
        dec = decide_cap(g(CapPolicy(near=near(room, 2.5)), planned=room - 0.3))
        assert not dec.write and dec.reason == Reason.DEADBAND and dec.detail == "not_binding"


def test_binding_writes_a_cap_with_headroom() -> None:
    """Heater 4 kW against a room of 3.2 kW: a cap at once, below the room by the margin and headroom."""
    dec = decide_cap(g(CapPolicy(near=near(3.2, 4.0))))
    assert dec.write and dec.reason == Reason.HEATER_CAP_PEAK and dec.detail == "binding"
    assert dec.value == 3.0  # snap_down(3.2 − 0.2 − headroom)
    assert dec.value <= 3.2 - BIND_MARGIN_KW - CAP_HEADROOM_KW + 1e-9


def test_binding_uses_the_lowest_room_of_the_next_hour_only() -> None:
    s0 = NOW - NOW % Q
    rows = ((s0, s0 + Q, 5.0, 4.6), (s0 + Q, s0 + 2 * Q, 4.0, 4.6), (s0 + 5 * Q, s0 + 6 * Q, 1.0, 4.6))
    dec = decide_cap(g(CapPolicy(near=rows)))
    assert dec.write and dec.value == 3.5  # the 1.0 kW room is beyond the hour: ignored


def test_live_heater_draw_is_a_floor_under_the_plan() -> None:
    """The plan sees no heater, but it runs at 3 kW now against a 3 kW room: binding."""
    assert not decide_cap(g(CapPolicy(near=near(3.0, 0.0)))).write
    dec = decide_cap(g(CapPolicy(near=near(3.0, 0.0)), heater_kw=3.0))
    assert dec.write and dec.value == 2.5


def test_small_changes_keep_the_written_value() -> None:
    """Capped at 2.5: rooms that move by ±0.5 kW write nothing."""
    for room in (3.2, 3.5, 3.7, 4.0):
        dec = decide_cap(g(CapPolicy(near=near(room, 4.0)), current=2.5))
        assert not dec.write, room


def test_decrease_only_when_the_value_in_force_would_exceed() -> None:
    """A cap is started within the margin of the threshold, but a cap in force is lowered only when it would let
    the property exceed the threshold itself."""
    assert violates(2.5, [(2.6, 4.0)]) and not violates(2.5, [(2.6, 4.0)], 0.0)
    assert not decide_cap(g(CapPolicy(near=near(2.6, 4.0)), current=2.5)).write
    dec = decide_cap(g(CapPolicy(near=near(2.4, 4.0)), current=2.5, last_write_ts=NOW - 300))
    assert dec.write and dec.value == 2.0  # at once: past the minimum interval
    # the heater needs less than the cap in force: no decrease even with a lower room
    assert not decide_cap(g(CapPolicy(near=near(2.0, 1.5)), current=2.5)).write


def test_increase_needs_one_kw_held_for_thirty_minutes() -> None:
    pol = CapPolicy(near=near(5.0, 6.0))  # wants snap_down(5.0 − 0.2) = 4.5 over 2.5 in force
    first = decide_cap(g(pol, current=2.5))
    assert not first.write and first.detail == "raise_pending" and first.raise_since == NOW
    later = replace(pol, raise_since=NOW - RAISE_HOLD_S + 60)
    assert not decide_cap(g(later, current=2.5)).write
    done = decide_cap(g(replace(pol, raise_since=NOW - RAISE_HOLD_S), current=2.5))
    assert done.write and done.value == 4.5 and done.raise_since is None
    # only 0.5 kW higher: never (the timer is not even started)
    small = decide_cap(g(CapPolicy(near=near(3.2, 6.0), raise_since=NOW - 7200), current=2.5))
    assert not small.write and small.raise_since is None


def test_release_to_nominal_when_no_longer_binding() -> None:
    pol = CapPolicy(near=near(5.0, 1.0), raise_since=NOW - RAISE_HOLD_S)
    dec = decide_cap(g(pol, current=2.5))
    assert dec.write and dec.value == 6.5 and dec.reason == Reason.HEATER_CAP_RELEASE


def test_leaving_the_day_group_releases_past_the_budget() -> None:
    pol = CapPolicy(uncapped_now=True)
    for used in (0, 10, 11, 12, 20):
        dec = decide_cap(g(pol, current=2.5, writes_24h=used))
        assert dec.write and dec.value == 6.5 and dec.reason == Reason.HEATER_CAP_RELEASE, used
    assert decide_cap(g(pol, current=6.5)).detail == "uncapped"


def test_emergency_release_past_the_budget() -> None:
    dec = decide_cap(g(CapPolicy(near=near(2.0, 4.0)), current=2.0, writes_24h=12, t_in=18.0))
    assert dec.write and dec.emergency and dec.value == 6.5


def test_reserve_kept_and_the_last_normal_write_never_lowers() -> None:
    normal = 12 - RESERVE_WRITES
    down = CapPolicy(near=near(2.6, 4.0))
    assert decide_cap(g(down, current=3.0, writes_24h=normal - 2)).write
    blocked = decide_cap(g(down, current=3.0, writes_24h=normal - 1))  # the last normal write: not lower
    assert not blocked.write and blocked.reason == Reason.WRITE_BUDGET
    up = CapPolicy(near=near(5.0, 1.0), raise_since=NOW - RAISE_HOLD_S)
    assert decide_cap(g(up, current=2.5, writes_24h=normal - 1)).write  # the last one may raise
    spent = decide_cap(g(up, current=2.5, writes_24h=normal))
    assert not spent.write and spent.reason == Reason.WRITE_BUDGET and spent.raise_since is not None


def test_reactive_cut_keeps_the_reserve() -> None:
    """The live interval guard still cuts at once, but not into the release reserve."""
    kw = {
        "threshold_kw": 6.41,
        "interval_kwh": 4.0,
        "grid_kw": 8.0,
        "heater_kw": 4.0,
        "now": NOW - NOW % 3600 + 2400,
    }
    dec = decide_cap(g(CapPolicy(), **kw))
    assert dec.write and dec.reactive
    assert decide_cap(g(CapPolicy(), writes_24h=12 - RESERVE_WRITES, **kw)).reason == Reason.WRITE_BUDGET


def test_shadow_evaluates_the_live_logic() -> None:
    for pol, cur in ((CapPolicy(near=near(3.2, 4.0)), 6.5), (CapPolicy(uncapped_now=True), 2.0)):
        live, shadow = decide_cap(g(pol, current=cur)), decide_cap(g(pol, current=cur, mode=Mode.SHADOW))
        assert live.write and not shadow.write and shadow.reason == Reason.SHADOW
        assert shadow.value == live.value
    held = decide_cap(g(CapPolicy(near=near(3.5, 2.0)), mode=Mode.SHADOW))
    assert held.value is None  # nothing live would write


def test_without_the_policy_v043_is_unchanged() -> None:
    """policy None: the planned cap is followed step by step as in v0.4.3."""
    dec = decide_cap(replace(BASE, policy=None, planned=4.5, plan_reason=Reason.HEATER_CAP_PEAK))
    assert dec.write and dec.value == 4.5
    assert decide_cap(replace(BASE, policy=None, planned=6.0, current=5.5)).write  # +0.5 at once


def test_a_heater_pinned_at_the_cap_keeps_it() -> None:
    """Capped at 2.0 and the heater draws 2.0: the plan's lower need does not release the cap (else capping and
    releasing would alternate every 30 minutes, as in the first S34 run)."""
    pol = CapPolicy(near=near(2.9, 1.9), raise_since=NOW - RAISE_HOLD_S)
    assert decide_cap(g(pol, current=2.0, heater_kw=1.0)).write  # not pinned: released
    held = decide_cap(g(pol, current=2.0, heater_kw=2.0))
    assert not held.write and held.detail == "binding_hold"
    assert not decide_cap(g(CapPolicy(raise_since=NOW - RAISE_HOLD_S), current=2.0, heater_kw=2.0)).write


def test_no_raise_just_before_leaving_the_day_group() -> None:
    s0 = NOW - NOW % Q
    rows = ((s0, s0 + Q, 5.0, 1.0), (s0 + Q, s0 + 2 * Q, float("inf"), 1.0))
    dec = decide_cap(g(CapPolicy(near=rows, raise_since=NOW - RAISE_HOLD_S), current=2.0))
    assert not dec.write and dec.detail == "release_soon"


def test_a_small_budget_still_allows_a_cap() -> None:
    """With 3 writes a day (1 normal + the reserve) the one normal write may cap."""
    dec = decide_cap(g(CapPolicy(near=near(3.2, 4.0)), max_writes_day=3))
    assert dec.write
    after_one = g(CapPolicy(near=near(2.4, 4.0)), current=3.0, max_writes_day=3, writes_24h=1)
    assert decide_cap(after_one).reason == Reason.WRITE_BUDGET

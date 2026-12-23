"""v0.4 WP3: joint optimisation of the curve offset and the lower-zone setpoint, and the setpoint guard."""

from __future__ import annotations

import time
from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.lower_guard import LowerGuardInputs, decide_lower
from custom_components.heatpump_planner.core.lower_plan import (
    LowerSearch,
    candidates,
    per_slot,
    reference,
    snap,
)
from custom_components.heatpump_planner.core.planner import build_problem, plan
from custom_components.heatpump_planner.core.types import ControlTier, Mode, Reason, TrustLevel

from .plan_inputs import DM_ON, NOW, inputs, model
from .test_lower_zone import PRIOR, lower_inputs

FIT = replace(model(dm=DM_ON), lower=replace(PRIOR, identified=True, trust=TrustLevel.HIGH))
# cheap for 6 h, dear from hour 16 to 20, otherwise mid
PRICES = [1.0 if (i // 4) % 24 < 6 else 3.0 if 16 <= (i // 4) % 24 < 20 else 1.8 for i in range(160)]
DELTAS = (-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0)


def two_zone(joint: bool = True, prices=PRICES, fit=FIT, **lz):
    kw = {
        "target": 20.0,
        "setpoint_now": 20.0,
        "t_low": 20.0,
        "floor": 18.5,
        "deltas": DELTAS,
        "joint": joint,
    }
    kw.update(lz)
    return inputs(
        price_values=prices, t_out=-5, fit=fit, dm_now=-100.0, lower=lower_inputs(**kw), t_adj_now=20.0
    )


@pytest.fixture(scope="module")
def joint_plan():
    inp = two_zone()
    t0 = time.monotonic()
    r = plan(inp, ControlTier.MPC)
    return inp, r, time.monotonic() - t0


def test_without_joint_lower_zone_offsets_are_v03() -> None:
    """A lower zone that is not identified (adjacent fallback) leaves the offset plan exactly as v0.3."""
    inp = two_zone(joint=False)
    plain = replace(inp, lower=None, model=replace(inp.model, lower=None))
    a, b = plan(inp, ControlTier.MPC), plan(plain, ControlTier.MPC)
    assert [x.offset for x in a.blocks] == [x.offset for x in b.blocks]
    assert a.expected_cost == b.expected_cost and a.trajectory == b.trajectory
    assert b.lower is None
    assert a.lower is not None and a.lower.reason == Reason.LOW_ADJACENT and a.lower.setpoint == 20.0
    assert not a.lower.joint


def test_joint_plan_is_valid_and_saves(joint_plan) -> None:
    inp, r, _ = joint_plan
    low = r.lower
    assert r.tier == ControlTier.MPC and low is not None and low.joint
    allowed = set(candidates(inp.lower, TrustLevel.HIGH).tolist())
    assert {sp for _, _, sp in low.blocks} <= allowed
    assert all(sp >= inp.lower.floor for _, _, sp in low.blocks)
    assert low.blocks[0][0] == inp.now and all(
        b[1] == c[0] for b, c in zip(low.blocks, low.blocks[1:], strict=False)
    )
    assert r.blocks[0].setpoint_low == low.setpoint and r.blocks[0].t_low_end is not None
    assert len(low.trajectory) == len(r.trajectory)
    # not worse than holding the target under the planner's own model
    prob = build_problem(inp)
    ls = LowerSearch(prob)
    offs = np.array([b.offset for b in r.blocks])
    hold = np.full(ls.L, 20.0)
    chosen = np.array([sp for _, _, sp in low.blocks])
    ls.prob = reference(prob, offs, per_slot(chosen, ls.lo, prob.n))
    c_hold, _ = ls.evaluate(offs, hold, {})
    c_plan, _ = ls.evaluate(offs, chosen, {})
    assert c_plan[0] <= c_hold[0] + 1e-6
    # it shifts heat, it does not just cool downstairs: the 24-h mean stays near the target
    day = np.array([t for t, _ in low.trajectory]) <= inp.now + 86400
    assert np.mean(np.array([v for _, v in low.trajectory])[day]) > inp.lower.target - 0.3


def test_joint_solve_time(joint_plan) -> None:
    """Two zones within the deadline with room to spare (a Raspberry-Pi-class host is ~8× slower; the second
    refinement round only runs when the first fits three more times before the deadline)."""
    _, r, elapsed = joint_plan
    assert elapsed < 1.5 and not r.truncated
    short = plan(replace(two_zone(), deadline_s=0.3), ControlTier.MPC)
    assert short.tier == ControlTier.MPC and short.lower is not None and short.lower.joint


def test_shadow_preview_does_not_change_the_offsets() -> None:
    """Shadow: the offsets are planned with the setpoint in force (as with the output off); the setpoint plan
    is only a preview. Live: the setpoint plan is part of the offset plan."""
    off = plan(two_zone(optimize=False, preview=False), ControlTier.MPC)
    shadow = plan(two_zone(optimize=False, preview=True), ControlTier.MPC)
    assert [b.offset for b in shadow.blocks] == [b.offset for b in off.blocks]
    assert shadow.trajectory == off.trajectory and shadow.expected_cost == off.expected_cost
    assert all(b.setpoint_low == 20.0 for b in shadow.blocks)  # the setpoint in force, held
    assert {sp for _, _, sp in off.lower.blocks} == {20.0}
    assert len({sp for _, _, sp in shadow.lower.blocks}) > 1  # the preview moves the setpoint
    live = plan(two_zone(), ControlTier.MPC)
    assert live.blocks[0].setpoint_low == live.lower.setpoint  # live: the plan simulates its own setpoints


def test_write_limits_shape_the_setpoint_plan() -> None:
    now_written = two_zone(last_write_ts=NOW - 600, setpoint_now=21.0)
    r = plan(now_written, ControlTier.MPC)
    assert r.lower.blocks[0][2] == 21.0  # written 10 min ago: block 0 keeps the value in force
    budget = plan(two_zone(writes_24h=tuple(NOW - 60 * i for i in range(12))), ControlTier.MPC)
    sps = [sp for _, _, sp in budget.lower.blocks]
    starts = [s for s, _, _ in budget.lower.blocks]
    changes = [
        i for i in range(len(sps)) if (sps[i - 1] if i else 20.0) != sps[i] and starts[i] < NOW + 86400
    ]
    assert not changes  # no write left today: no change in the next 24 h


def test_floor_protection() -> None:
    r = plan(two_zone(t_low=18.6), ControlTier.MPC)
    assert r.lower.reason == Reason.LOW_FLOOR_PROTECT
    # the zone at 18.6 heats from the first block on and its next blocks stay up. v0.4.7's search picks 19.5,
    # 19.5 over v0.4.6's 20.0, 19.0 (cheaper under either objective, a near-tie the search path decides)
    assert min(b[2] for b in r.lower.blocks[:2]) >= 19.5
    ruled = plan(two_zone(t_low=18.6), ControlTier.RULE)
    assert ruled.lower is not None and ruled.lower.reason == Reason.LOW_FLOOR_PROTECT


def test_trust_limits_candidates_and_snap() -> None:
    lz = lower_inputs(deltas=DELTAS, target=20.0, floor=18.5)
    assert candidates(lz, TrustLevel.LOW).tolist() == [19.5, 20.0, 20.5, 21.0]
    assert candidates(lz, TrustLevel.HIGH).tolist() == [19.0, 19.5, 20.0, 20.5, 21.0, 21.5, 22.0]
    assert snap(18.2, replace(lz, floor=19.2)) == 19.5  # never below the floor protection
    assert snap(25.0, lz) == 23.0


# --- guard ---------------------------------------------------------------------------------------------------


def guard(**kw) -> LowerGuardInputs:
    base = {
        "now": NOW, "mode": Mode.LIVE, "requested": 21.0, "currents": (20.0,), "sp_min": 18.0, "sp_max": 23.0,
        "sp_step": 0.5, "floor": 18.5, "min_interval_s": 3600, "max_writes_day": 12, "writes_24h": 0,
        "last_write_ts": None, "hold_until": None, "ready_since": NOW - 1, "t_low": 20.0,
        "plan_reason": Reason.CHARGE_SLAB_CHEAP,
    }  # fmt: skip
    base.update(kw)
    return LowerGuardInputs(**base)


@pytest.mark.parametrize(
    ("kw", "write", "reason"),
    [
        ({}, True, Reason.CHARGE_SLAB_CHEAP),
        ({"mode": Mode.OFF}, False, Reason.MODE_OFF),
        ({"mode": Mode.SHADOW}, False, Reason.SHADOW),
        ({"currents": (None,)}, False, Reason.OUTPUT_UNAVAILABLE),
        ({"requested": None}, False, Reason.INPUTS_DEGRADED),
        ({"ready_since": NOW + 10}, False, Reason.STARTUP_GRACE),
        ({"hold_until": NOW + 10}, False, Reason.EXTERNAL_HOLD),
        ({"requested": 20.1}, False, Reason.DEADBAND),
        ({"last_write_ts": NOW - 600}, False, Reason.MIN_INTERVAL),
        ({"writes_24h": 12}, False, Reason.WRITE_BUDGET),
        ({"last_write_ts": NOW - 600, "t_low": 18.0}, True, Reason.LOW_FLOOR_PROTECT),  # floor emergency
        ({"currents": (20.0, None)}, True, Reason.CHARGE_SLAB_CHEAP),  # one entity is enough to write
        ({"requested": 20.0, "currents": (20.0, 19.0)}, True, Reason.CHARGE_SLAB_CHEAP),  # entities disagree
    ],
)
def test_guard(kw, write, reason) -> None:
    d = decide_lower(guard(**kw))
    assert (d.write, d.reason) == (write, reason)
    if write:
        assert d.value is not None


def test_guard_snaps_and_never_below_floor() -> None:
    assert decide_lower(guard(requested=21.26)).value == 21.5
    assert decide_lower(guard(requested=17.0, floor=19.0)).value == 19.0
    assert decide_lower(guard(mode=Mode.SHADOW)).value == 21.0  # shadow reports what it would write

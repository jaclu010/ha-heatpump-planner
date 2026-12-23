"""v0.4.5 WP1: anti-wobble ("settle") of the offset the plan writes."""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from custom_components.heatpump_planner.core import settle as st
from custom_components.heatpump_planner.core.baseline import simulate_policy
from custom_components.heatpump_planner.core.explain import explain
from custom_components.heatpump_planner.core.optimizer import DpSolution, solve_dp
from custom_components.heatpump_planner.core.planner import _may_settle, build_problem, plan
from custom_components.heatpump_planner.core.types import HOUR_S, ControlTier, Reason, SettleInfo

from .plan_inputs import NOW, inputs


def _sol(prob, head: list[int], rest: int) -> DpSolution:
    offsets = np.array(head + [rest] * (prob.N - len(head)), dtype=np.int64)
    return DpSolution(offsets=offsets, caps={}, sim=simulate_policy(prob, offsets, {}))


def _resolve(pr):
    return solve_dp(pr, {})


def _prob(offset_now: float = 0.0, writes=(), **kw):
    return build_problem(inputs(offset_now=offset_now, recent_writes=tuple(writes), **kw))


# --- detection -------------------------------------------------------------------------------------------------


def test_history_wobble_is_a_step_back_to_a_recent_value() -> None:
    writes = ((NOW - 2 * HOUR_S, 0.0), (NOW - HOUR_S, -1.0))
    prob = _prob(-1.0, writes)
    assert st.detect(prob, _sol(prob, [], 0)) == "history"  # -1 → 0, and 0 was written two hours ago
    assert st.detect(prob, _sol(prob, [], -1)) is None  # no step
    assert st.detect(_prob(-1.0), _sol(prob, [], 0)) is None  # no recent write of 0
    old = ((NOW - 8 * HOUR_S, 0.0), (NOW - HOUR_S, -1.0))
    assert st.detect(_prob(-1.0, old), _sol(prob, [], 0)) is None  # 0 was written too long ago
    many = (
        (NOW - 4 * HOUR_S, 0.0),
        *((NOW - h * 600, v) for h, v in ((5, -2.0), (4, -1.0), (3, -2.0), (2, -1.0))),
    )
    assert st.detect(_prob(-1.0, many), _sol(prob, [], 0)) is None  # 0 is not among the last four writes


def test_planned_wobble_steps_away_and_back_within_hours() -> None:
    prob = _prob(0.0)
    assert st.detect(prob, _sol(prob, [-1] * 4, 0)) == "plan"  # 0 → -1 → 0 within 2 h
    assert st.detect(prob, _sol(prob, [-1] * 4, 1)) == "plan"  # ... or beyond
    assert st.detect(prob, _sol(prob, [-1] * 4, -2)) is None  # a monotone ramp
    assert st.detect(prob, _sol(prob, [-1] * 10, 0)) is None  # back only after 5 h: a real change


# --- settling --------------------------------------------------------------------------------------------------

DEAR = {"comfort_kw": {"lower": 19.9}}  # a band the DP keeps close to the target


def _excursion(hours: float = 1.5, writes=()):
    """A short price spike now: the DP coasts through it (0 → -1 → 0 … ), a planned wobble."""
    prob = _prob(0.0, writes, price_values=[3.0] * int(hours * 4) + [1.0] * 200, **DEAR)
    return prob, _resolve(prob)


def test_a_marginal_excursion_is_settled_on_the_current_value() -> None:
    prob, sol = _excursion()
    assert st.detect(prob, sol) == "plan" and sol.offsets[0] == -1
    out, info = st.settle(prob, sol, _resolve)
    assert info is not None and info.kind == "plan" and info.kept
    assert (info.current, info.alternative, info.held, info.window_h) == (0, -1, 0, st.SETTLE_H)
    assert info.gain <= st.SETTLE_MIN_GAIN * prob.p_ref
    assert np.all(out.offsets[st._window(prob)] == 0)
    assert st._changes(prob, out.offsets) < st._changes(prob, sol.offsets)  # a write saved
    # the same step back to a value written an hour ago is a history wobble
    hist, sol2 = _excursion(writes=((NOW - 2 * HOUR_S, -1.0), (NOW - HOUR_S, 0.0)))
    assert st.detect(hist, sol2) == "history"


def test_a_worthwhile_excursion_is_not_settled(monkeypatch) -> None:
    monkeypatch.setattr(st, "SETTLE_MIN_GAIN", -1.0)  # any gain is worth the writes
    prob, sol = _excursion()
    out, info = st.settle(prob, sol, _resolve)
    assert info is not None and not info.kept and info.held == -1
    assert out.offsets[0] == -1


def test_comfort_beats_settling(monkeypatch) -> None:
    prob, sol = _excursion()
    monkeypatch.setattr(st, "_below", lambda pr, sim: 1.0 if sim.total == held_a.sim.total else 0.0)
    held_a = st._held(prob, 0, _resolve, sol.caps)
    out, info = st.settle(prob, sol, _resolve)
    assert info is not None and not info.kept and out.offsets[0] == -1


def test_a_hold_that_only_delays_the_step_is_no_settle() -> None:
    writes = ((NOW - 2 * HOUR_S, 0.0), (NOW - HOUR_S, 1.0))
    # flat prices, the house 0.2 K above the target: the plan steps 1 → 0 and stays there (v0.4.7: at the target
    # it now holds 1, the base; v0.4.6 stepped down even there, the house settling under the target)
    prob = _prob(1.0, writes, t_in=20.2)
    sol = _resolve(prob)
    assert int(sol.offsets[0]) == 0 and st.detect(prob, sol) == "history"
    out, info = st.settle(prob, sol, _resolve)
    assert info is None and out is sol  # holding 1 would only write 0 three hours later


def test_safety_paths_are_never_settled() -> None:
    ok = build_problem(inputs())
    sol = _sol(ok, [], 0)
    assert _may_settle(ok, sol, False, False, False)
    assert not _may_settle(ok, sol, True, False, False)  # robustness bump
    assert not _may_settle(ok, sol, False, True, False)  # heater avoidance (dm_repair)
    below = build_problem(inputs(t_in=19.5))  # below the band: recover_below_band
    assert not _may_settle(below, _sol(below, [], 0), False, False, False)
    above = build_problem(inputs(t_in=21.5))  # above the band: ceiling_protect
    assert not _may_settle(above, _sol(above, [], 0), False, False, False)
    near_floor = build_problem(inputs(t_in=19.8, sigma=1.0, comfort_kw={"floor": 19.5}))
    assert not _may_settle(near_floor, _sol(near_floor, [], 0), False, False, False)
    lifted = replace(ok, quiet_lifted=np.ones_like(ok.quiet_lifted))  # quiet cap lifted for the floor
    assert not _may_settle(lifted, sol, False, False, False)


def test_plan_reports_the_settle_and_explains_it() -> None:
    r = plan(inputs(), ControlTier.MPC)
    info = SettleInfo(kind="history", current=-1, alternative=0, held=-1, gain=0.034, window_h=3.0)
    b0 = replace(r.blocks[0], offset=-1, base_offset=-2, reason=Reason.SETTLED)
    settled = replace(r, blocks=(b0, *r.blocks[1:]), settle=info, requested_offset=-1)
    reason, text, variables = explain(settled, inputs())
    assert reason == Reason.SETTLED
    assert text.startswith(
        "Offset -1 (base -2): holding -1; switching to +0 would gain only 0.03 SEK in the next 3 h."
    )
    assert variables["settle_alt"] == 0 and variables["settle_gain"] == 0.03
    # a plain plan carries no settle
    assert r.settle is None or r.settle.kind in ("history", "plan")


def test_settle_log_counts_episodes_not_replans() -> None:
    log = st.SettleLog()
    kept = SettleInfo(kind="history", current=-1, alternative=0, held=-1, gain=0.03, window_h=3.0)
    moved = replace(kept, held=0, gain=0.5)
    for k in range(4):  # one wobble seen by four replans, settled
        log.observe(NOW + k * 900, kept)
    log.observe(NOW + 3600, None)
    log.observe(NOW + 4500, moved)  # a second one, switched
    log.observe(NOW + 5400, replace(kept, current=0, alternative=1, held=0))  # a third, settled
    assert log.report(NOW + 6000) == {"wobbles_24h": 3, "writes_avoided_24h": 2}
    assert log.report(NOW + 4500 + st.SETTLE_LOG_S) == {"wobbles_24h": 1, "writes_avoided_24h": 1}

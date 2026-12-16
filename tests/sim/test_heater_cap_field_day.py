"""v0.4.4: the heater-cap guard on a day of the December shadow week's pattern (tests/sim/field_cap_day.py).

v0.4.3 re-targeted the day allowance every quarter: in shadow `would_write` changed 15–30 times a day here (the
field: 20–40) and live spent its 12 writes, then kept whatever low value came last. v0.4.4 writes only where the
cap binds: none on a day where it never does, a few on a day where it does, and no day hour above the
threshold either way."""

from __future__ import annotations

import pytest

from .field_cap_day import run

pytestmark = pytest.mark.sim


def test_quiet_day_writes_nothing() -> None:
    before, after = run(policy=False), run(policy=True)
    assert before.shadow_changes >= 15  # the field symptom, reproduced
    assert before.writes >= 3
    assert after.writes == 0
    assert after.hours_over == 0 and before.hours_over == 0


def test_binding_day_few_writes_and_under_the_threshold() -> None:
    before, after = run(policy=False, binding=True), run(policy=True, binding=True)
    assert before.writes == 12  # v0.4.3: the whole budget, the last value a low one
    # the cap, two reactive cuts at cooking spikes, one decrease, one raise, the release
    assert 1 <= after.writes <= 6
    assert after.hours_over == 0 and after.worst_over_kw <= 0.05
    assert after.caps[-1][1] == 6.5  # released when the day group ends


@pytest.mark.parametrize("seed", range(1, 11))
def test_other_days_stay_within_budget_and_threshold(seed: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from . import field_cap_day as f

    orig = f.series
    monkeypatch.setattr(f, "series", lambda binding, seed=seed: orig(binding, seed))
    quiet, bind = f.run(policy=True), f.run(policy=True, binding=True)
    assert quiet.writes == 0
    assert bind.writes <= 8 and bind.hours_over == 0

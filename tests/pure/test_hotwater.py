"""Hot-water boost selection: cheapest window, spread, gap, quiet, tariff, lock, estimated prices."""

from __future__ import annotations

from dataclasses import replace

from custom_components.heatpump_planner.core.hotwater import HwSettings, plan_boosts
from custom_components.heatpump_planner.core.types import HwBlock, TariffContext

from .plan_inputs import NOW, TZ, comfort, prices

S = HwSettings(
    enabled=True, duration_min=60, kwh=1.5, max_per_day=1, min_gap_h=8.0, min_spread_rel=0.25,
    respect_quiet=False, avoid_tariff_groups=(), start_below_c=50.0,
)  # fmt: skip
N = 96


def series(cheap_at: int = 40, cheap: float = 0.4, level: float = 1.0, known: int | None = None):
    values = [level] * N
    for i in range(cheap_at, cheap_at + 4):
        values[i] = cheap
    return prices(values, NOW, known=known)


def boost(ps, s: HwSettings = S, **kw):
    args = {"comfort": comfort(NOW, N), "tariff": None, "last_boost_ts": None, "locked": (), "p_ref": 1.0}
    args.update(kw)
    return plan_boosts(ps, args["comfort"], args["tariff"], TZ, s, args["last_boost_ts"], args["locked"],
                       args["p_ref"], NOW)  # fmt: skip


def test_cheapest_window() -> None:
    out = boost(series())
    assert len(out) == 1
    b = out[0]
    assert (b.start, b.end) == (NOW + 40 * 900, NOW + 44 * 900)
    assert b.kwh == 1.5 and b.planned_at == NOW and not b.locked


def test_disabled_and_spread_threshold() -> None:
    assert boost(series(), s=replace(S, enabled=False)) == ()
    assert boost(series(cheap=0.9)) == ()  # 0.1 below the mean < 0.25 × p_ref
    assert boost(series(cheap=0.9), p_ref=0.2) != ()


def test_gap_from_last_boost() -> None:
    out = boost(series(), last_boost_ts=NOW + 40 * 900 - 4 * 3600)
    assert all(abs(b.start - (NOW + 40 * 900 - 4 * 3600)) >= 8 * 3600 for b in out)
    assert all(b.start != NOW + 40 * 900 for b in out)


def test_quiet_slots_excluded() -> None:
    quiet = [38 <= i < 46 for i in range(N)]
    out = boost(series(), s=replace(S, respect_quiet=True), comfort=comfort(NOW, N, quiet=quiet))
    assert all(not (NOW + 38 * 900 <= b.start < NOW + 46 * 900) for b in out)


def test_avoided_tariff_group() -> None:
    groups = tuple("day" if 36 <= i < 48 else None for i in range(N))
    ctx = TariffContext(groups, (0.0,) * N, {"day": 1.0}, {"day": 50.0}, {"day": 1}, {"day": 1.0}, 3600)
    out = boost(series(), s=replace(S, avoid_tariff_groups=("day",)), tariff=ctx)
    assert all(not (NOW + 33 * 900 <= b.start < NOW + 48 * 900) for b in out)
    ctx_next = replace(ctx, group_of_slot=tuple(g and "day@next" for g in groups))
    assert boost(series(), s=replace(S, avoid_tariff_groups=("day",)), tariff=ctx_next) == out


def test_lock_within_30_min() -> None:
    soon = HwBlock(start=NOW + 1200, end=NOW + 1200 + 3600, kwh=1.5, planned_at=NOW - 3600, locked=False)
    later = HwBlock(start=NOW + 7200, end=NOW + 10800, kwh=1.5, planned_at=NOW - 3600, locked=False)
    out = boost(series(cheap_at=60), locked=(soon, later), s=replace(S, max_per_day=2, min_gap_h=4.0))
    assert out[0].start == soon.start and out[0].locked and out[0].planned_at == soon.planned_at
    assert later not in out
    assert any(b.start == NOW + 60 * 900 for b in out)
    near = boost(series(cheap_at=1))
    assert near[0].locked  # starts within 30 min of now


def test_no_boost_on_estimated_prices() -> None:
    assert boost(series(cheap_at=40, known=32)) == ()
    assert len(boost(series(cheap_at=20, known=32))) == 1

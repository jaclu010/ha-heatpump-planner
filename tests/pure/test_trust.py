"""Trust gate: confidence formula, levels, hysteresis and the authority table."""

from __future__ import annotations

import math
from dataclasses import replace

import pytest

from custom_components.heatpump_planner.core.trust import apply_hysteresis, authority, confidence, level_for
from custom_components.heatpump_planner.core.types import FitMetrics, TrustLevel

GOOD = FitMetrics(
    rows=200,
    valid_hours=336.0,
    rmse_dz=0.2,
    bias=0.0,
    skill=0.5,
    rel_se_b=0.0,
    excited_days=10,
    q_indoor=0.3,
    report_interval_h=6.0,
    curve_rmse=0.2,
    curve_residual_shift=0.1,
    rejected=(),
)


def test_confidence_formula() -> None:
    assert confidence(GOOD, True) == pytest.approx(1.0)
    m = replace(GOOD, valid_hours=168.0, rmse_dz=0.5, rel_se_b=0.1)
    assert confidence(m, True) == pytest.approx(0.5 * 0.5 * 0.8)
    assert confidence(replace(GOOD, rmse_dz=0.9), True) == 0.0
    assert confidence(replace(GOOD, rel_se_b=0.6), True) == 0.0
    assert confidence(replace(GOOD, valid_hours=1000.0), True) == pytest.approx(1.0)


def test_confidence_caps_and_nan() -> None:
    assert confidence(replace(GOOD, excited_days=2), True) == pytest.approx(0.55)
    assert confidence(GOOD, False) == pytest.approx(0.55)
    assert confidence(replace(GOOD, rmse_dz=math.nan), True) == 0.0
    assert confidence(replace(GOOD, rel_se_b=math.inf), True) == 0.0


@pytest.mark.parametrize(
    ("conf", "source", "level"),
    [
        (0.9, "prior", TrustLevel.NONE),
        (0.9, "calibrated", TrustLevel.NONE),
        (0.19, "fit", TrustLevel.NONE),
        (0.2, "fit", TrustLevel.LOW),
        (0.39, "fit", TrustLevel.LOW),
        (0.4, "fit", TrustLevel.MEDIUM),
        (0.69, "fit", TrustLevel.MEDIUM),
        (0.7, "fit", TrustLevel.HIGH),
    ],
)
def test_level_for(conf: float, source: str, level: TrustLevel) -> None:
    assert level_for(conf, source) == level


def test_promotion_needs_two_nights() -> None:
    level, ok = apply_hysteresis(TrustLevel.NONE, TrustLevel.HIGH, 0, False)
    assert (level, ok) == (TrustLevel.NONE, 1)
    level, ok = apply_hysteresis(level, TrustLevel.HIGH, ok, False)
    assert level == TrustLevel.LOW  # one level per night
    level, ok = apply_hysteresis(level, TrustLevel.HIGH, ok, False)
    assert level == TrustLevel.MEDIUM
    level, ok = apply_hysteresis(level, TrustLevel.MEDIUM, ok, False)
    assert (level, ok) == (TrustLevel.MEDIUM, 0)  # the run ends when the candidate stops being higher
    level, ok = apply_hysteresis(level, TrustLevel.HIGH, ok, False)
    assert (level, ok) == (TrustLevel.MEDIUM, 1)


def test_interrupted_run_restarts() -> None:
    level, ok = apply_hysteresis(TrustLevel.LOW, TrustLevel.MEDIUM, 0, False)
    level, ok = apply_hysteresis(level, TrustLevel.LOW, ok, False)
    level, ok = apply_hysteresis(level, TrustLevel.MEDIUM, ok, False)
    assert (level, ok) == (TrustLevel.LOW, 1)


def test_immediate_demotion() -> None:
    assert apply_hysteresis(TrustLevel.HIGH, TrustLevel.LOW, 1, False) == (TrustLevel.LOW, 0)
    assert apply_hysteresis(TrustLevel.HIGH, TrustLevel.HIGH, 1, True) == (TrustLevel.MEDIUM, 0)
    assert apply_hysteresis(TrustLevel.MEDIUM, TrustLevel.LOW, 0, True) == (TrustLevel.NONE, 0)
    assert apply_hysteresis(TrustLevel.NONE, TrustLevel.NONE, 0, True) == (TrustLevel.NONE, 0)


@pytest.mark.parametrize(
    ("level", "max_auth", "want"),
    [
        (TrustLevel.NONE, 3, 1),
        (TrustLevel.LOW, 3, 1),
        (TrustLevel.MEDIUM, 3, 2),
        (TrustLevel.HIGH, 3, 3),
        (TrustLevel.HIGH, 5, 5),
        (TrustLevel.HIGH, 2, 2),
        (TrustLevel.MEDIUM, 1, 1),
        (TrustLevel.NONE, 0, 0),
        (TrustLevel.HIGH, 0, 0),
    ],
)
def test_authority_table(level: TrustLevel, max_auth: int, want: int) -> None:
    assert authority(level, max_auth) == want

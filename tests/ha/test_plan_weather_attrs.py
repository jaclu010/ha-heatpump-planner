"""v0.4.4: each step of the requested-offset sensor's `plan` carries the weather it was simulated with, and the
attribute stays well under Home Assistant's 16 KB recorder limit (it is not recorded either)."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.heatpump_planner.core.planner import plan
from custom_components.heatpump_planner.core.types import ControlTier
from custom_components.heatpump_planner.sensor import PlannerSensor, _offset_attrs
from tests.pure.plan_inputs import NOW, inputs, weather


def test_plan_steps_carry_their_weather() -> None:
    temps = [-2.0 + 0.5 * k for k in range(48)]  # warming 0.5 K per hour
    inp = inputs(t_out=-2.0, ghi=120.0)
    inp = replace(inp, weather=replace(weather(NOW, temps, 120.0), wind=(4.0,) * 48))
    result = plan(inp, ControlTier.MPC)
    assert result.tier == ControlTier.MPC
    blocks = result.blocks
    assert len(blocks) >= 30
    for b in blocks:
        mid_h = ((b.start + b.end) / 2 - NOW) / 3600
        assert b.t_out == pytest.approx(-2.0 + 0.5 * mid_h, abs=0.3)
        assert b.ghi == pytest.approx(120.0) and b.wind == pytest.approx(4.0)
    state = SimpleNamespace(plan=result, external=SimpleNamespace(observed_offset=None))
    attrs = _offset_attrs(state, None)  # type: ignore[arg-type]
    step = attrs["plan"][3]
    assert {"t_out", "ghi", "wind"} <= set(step) and step["ghi"] == 120 and step["wind"] == 4.0
    size = len(json.dumps(attrs["plan"]))
    assert size < 16384, size  # a full 36 h plan (42 steps here, about 12.6 KB) under the recorder limit
    assert "plan" in PlannerSensor._unrecorded_attributes

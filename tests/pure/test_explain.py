"""Reason table precedence and explanation placeholders."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.heatpump_planner.core.explain import TEMPLATES, block_reason, explain, render
from custom_components.heatpump_planner.core.planner import plan
from custom_components.heatpump_planner.core.types import ControlTier, PlannedBlock, Reason

from .plan_inputs import NOW, inputs

BLK = PlannedBlock(
    start=NOW, end=NOW + 1800, offset=0, base_offset=0, ts=33.0, t_in_end=20.0, t_in_min=20.0, e_kwh=0.3,
    heater_kwh=0.0, dm_end=None, price=1.0, price_estimated=False, cost=0.3, target=20.0, lower=19.7,
    quiet=False, hw=False, reason=Reason.HOLD_TARGET,
)  # fmt: skip
ALL = {"marker": None, "t_now": 20.0, "upper": 21.0, "floor_soon": False, "hw_now": False, "ramp": False,
       "cheap": 0.8, "dear": 1.2}  # fmt: skip


def reason(blk: PlannedBlock = BLK, **kw) -> Reason:
    args = {**ALL, **kw}
    return block_reason(blk, args["marker"], args["t_now"], args["upper"], args["floor_soon"], args["hw_now"],
                        args["ramp"], args["cheap"], args["dear"])  # fmt: skip


def test_precedence_chain() -> None:
    up = replace(BLK, offset=1, price=0.5, quiet=True)
    everything = {
        "floor_soon": True,
        "t_now": 22.0,
        "marker": Reason.ROBUSTNESS_BUMP,
        "hw_now": True,
        "ramp": True,
    }
    assert reason(up, **everything) == Reason.FLOOR_PROTECT
    everything.pop("floor_soon")
    assert reason(up, **everything) == Reason.CEILING_PROTECT
    everything["t_now"] = 20.0
    assert reason(up, **everything) == Reason.ROBUSTNESS_BUMP
    assert reason(up, **{**everything, "marker": Reason.HEATER_AVOID}) == Reason.HEATER_AVOID
    assert reason(up, **{**everything, "marker": None}) == Reason.HW_BOOST
    assert reason(up, **{**everything, "marker": Reason.TARIFF_CAP, "hw_now": False}) == Reason.TARIFF_CAP
    assert reason(up, ramp=True) == Reason.PREHEAT_CHEAP
    assert reason(replace(up, offset=-1, price=1.5)) == Reason.COAST_EXPENSIVE
    assert reason(replace(up, price=1.0), t_now=19.5) == Reason.RECOVER_BELOW_BAND
    assert reason(replace(up, price=1.0)) == Reason.QUIET_NIGHT
    assert reason(BLK, ramp=True) == Reason.MORNING_RAMP
    assert reason(BLK) == Reason.HOLD_TARGET
    assert reason(BLK, marker=Reason.FLOOR_PROTECT) == Reason.FLOOR_PROTECT


def test_flat_prices_are_neither_cheap_nor_dear() -> None:
    assert reason(replace(BLK, offset=1), cheap=1.0, dear=1.0) == Reason.HOLD_TARGET
    assert reason(replace(BLK, offset=-1), cheap=1.0, dear=1.0) == Reason.HOLD_TARGET


def test_block_end_temperature_used_without_now() -> None:
    assert reason(replace(BLK, t_in_end=19.5), t_now=None) == Reason.RECOVER_BELOW_BAND


@pytest.fixture(scope="module")
def result_and_inputs():
    inp = inputs(price_values=[3.0] * 8 + [0.5] * 24 + [2.0] * 140)
    return plan(inp, ControlTier.MPC), inp


def test_explain_vars_and_text(result_and_inputs) -> None:
    result, inp = result_and_inputs
    r, text, values = explain(result, inp)
    assert r == result.reason
    assert text == result.explanation
    for key in ("offset", "base", "price", "currency", "t_in", "sigma", "target", "saving_24h", "cheap_from"):
        assert key in values
    assert values["currency"] == "SEK"
    assert text.startswith(f"Offset {values['offset']:+d} (base {values['base']:+d}): ")
    assert "SEK" in text


def test_every_template_renders(result_and_inputs) -> None:
    result, inp = result_and_inputs
    values = explain(result, inp)[2]
    for key in TEMPLATES:
        text = render(key, values)
        assert text.startswith("Offset ") and "{" not in text, key


def test_render_fallbacks() -> None:
    assert render(Reason.HOLD_TARGET, {}) == "hold_target"
    sv = {str(Reason.HOLD_TARGET): "håller {target:.1f} °C."}
    values = {
        "offset": 0,
        "base": 0,
        "t_in": 20.0,
        "sigma": 0.1,
        "saving_24h": 1.0,
        "currency": "SEK",
        "target": 20,
    }
    assert "håller 20.0 °C." in render(Reason.HOLD_TARGET, values, sv)
    assert render(Reason.SHADOW, {**values, "reason": "shadow"}).startswith("Offset +0 (base +0): shadow.")

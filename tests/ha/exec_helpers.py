"""Shared setup for the execution tests: a fake offset number and an OutputWriter on it."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant

from custom_components.heatpump_planner.core.types import Mode, Reason, WriteDecision
from custom_components.heatpump_planner.writer import OutputWriter

START = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)
T0 = int(START.timestamp())
ENTRY = "entry1"
OUTPUT = "number.offset"
ATTRS = {"min": -10, "max": 10, "step": 1}


def set_output(hass: HomeAssistant, value: Any, **kw: Any) -> None:
    hass.states.async_set(OUTPUT, str(value), ATTRS, **kw)


def make_writer(hass: HomeAssistant, mode: Mode = Mode.LIVE, **options: Any) -> OutputWriter:
    writer = OutputWriter(hass, ENTRY, OUTPUT, options, save=AsyncMock())
    writer.mode = mode
    return writer


def decision(value: int, reason: Reason = Reason.HOLD_TARGET, notes: tuple[str, ...] = ()) -> WriteDecision:
    return WriteDecision(True, value, value, reason, False, notes)

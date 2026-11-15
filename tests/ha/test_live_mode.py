"""Live mode through guard + writer: grace, interval, step and authority limits, read-back, failures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.heatpump_planner.const import DOMAIN
from custom_components.heatpump_planner.core.guard import decide_write
from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.writer import OutputWriter
from tests.pure.guard_inputs import LIMITS, gi

from .exec_helpers import ENTRY, START, T0, decision, make_writer, set_output

ISSUE = f"{ENTRY}_output_write_failed"


@pytest.fixture
def calls(hass: HomeAssistant) -> list:
    return async_mock_service(hass, "number", "set_value")


@pytest.fixture
async def writer(hass: HomeAssistant, freezer: Any) -> AsyncIterator[OutputWriter]:
    freezer.move_to(START)
    set_output(hass, 0)
    w = make_writer(hass)
    stop = w.async_start()
    yield w
    stop()


async def _tick(hass: HomeAssistant, freezer: Any, w: OutputWriter, at: int, **kw: Any):
    """Advance to T0 + `at`, run the guard on the writer's state and apply the decision."""
    freezer.move_to(START + timedelta(seconds=at))
    now = T0 + at
    last = w.last_write
    g = gi(
        now=now,
        current=w.current(),
        last_write_ts=last[0] if last else None,
        writes_last_24h=w.writes_last_24h(now),
        ready_since=T0,
        lockout_until=w.external.lockout_until,
        external_hold_until=w.external.hold_until,
        limits=w.limits(LIMITS),
        **kw,
    )
    dec = decide_write(g)
    await w.async_apply(dec)
    await hass.async_block_till_done()
    return dec


def _confirm(hass: HomeAssistant, call: Any) -> None:
    set_output(hass, call.data["value"], context=call.context)


async def test_grace_then_write(hass: HomeAssistant, freezer: Any, writer: OutputWriter, calls: list) -> None:
    dec = await _tick(hass, freezer, writer, 100)
    assert dec.reason == Reason.STARTUP_GRACE and not calls
    dec = await _tick(hass, freezer, writer, 300)
    assert dec.write and [c.data["value"] for c in calls] == [1]
    assert writer.last_write == (T0 + 300, 1.0)


async def test_min_interval_and_step_limits(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, calls: list
) -> None:
    await _tick(hass, freezer, writer, 400, requested=3, authority=3)
    assert calls[-1].data["value"] == 1
    _confirm(hass, calls[-1])
    dec = await _tick(hass, freezer, writer, 400 + 600, requested=3, authority=3)
    assert dec.reason == Reason.MIN_INTERVAL and len(calls) == 1
    dec = await _tick(hass, freezer, writer, 400 + 1800, requested=3, authority=3)
    assert dec.reason == Reason.RATE_LIMITED and calls[-1].data["value"] == 2
    _confirm(hass, calls[-1])
    await _tick(hass, freezer, writer, 400 + 3600, requested=-3, authority=3)
    assert calls[-1].data["value"] == 0  # −2 per write
    assert writer.writes_last_24h(T0 + 4000) == 3


async def test_authority_clamp(hass: HomeAssistant, freezer: Any, writer: OutputWriter, calls: list) -> None:
    await _tick(hass, freezer, writer, 400, requested=3, authority=1)
    _confirm(hass, calls[-1])
    dec = await _tick(hass, freezer, writer, 400 + 1800, requested=3, authority=1)
    assert dec.reason == Reason.DEADBAND and [c.data["value"] for c in calls] == [1]


async def test_readback_confirm_with_context(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, calls: list
) -> None:
    assert await writer.async_apply(decision(1))
    _confirm(hass, calls[0])
    freezer.tick(timedelta(seconds=130))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert writer.as_dict()["consecutive_unconfirmed"] == 0
    assert writer.external.events == () and writer.external.hold_until is None


async def test_readback_misses_raise_issue(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, calls: list, issue_registry: ir.IssueRegistry
) -> None:
    for n in range(3):
        assert await writer.async_apply(decision(n + 1))
        freezer.tick(timedelta(seconds=121))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE)
    assert issue is not None and issue.translation_placeholders == {"variant": "not_confirming"}
    assert writer.not_confirming
    assert writer.limits(LIMITS).min_interval_s == 2 * LIMITS.min_interval_s
    assert await writer.async_apply(decision(-1))
    _confirm(hass, calls[-1])
    await hass.async_block_till_done()
    assert not writer.not_confirming and writer.limits(LIMITS) == LIMITS
    assert issue_registry.async_get_issue(DOMAIN, ISSUE) is None


async def test_immediate_state_confirms(hass: HomeAssistant, writer: OutputWriter) -> None:
    async def handler(call: Any) -> None:
        set_output(hass, f"{float(call.data['value']):.1f}", context=call.context)  # "-3.0" vs -3

    hass.services.async_register("number", "set_value", handler)
    assert await writer.async_apply(decision(-3))
    assert writer.as_dict()["consecutive_unconfirmed"] == 0 and writer.external.events == ()


async def test_service_failures_raise_issue(
    hass: HomeAssistant, writer: OutputWriter, issue_registry: ir.IssueRegistry
) -> None:
    calls = async_mock_service(hass, "number", "set_value", raise_exception=HomeAssistantError("boom"))
    for _ in range(2):
        assert not await writer.async_apply(decision(1))
    assert issue_registry.async_get_issue(DOMAIN, ISSUE) is None
    assert not await writer.async_apply(decision(1))
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE)
    assert issue is not None and issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders == {"variant": "service_failed"}
    assert len(calls) == 3 and writer.writes_last_24h(T0 + 1) == 3  # failed writes still count


async def test_missing_service_counts_as_failure(hass: HomeAssistant, writer: OutputWriter) -> None:
    assert not await writer.async_apply(decision(1))
    assert writer.as_dict()["consecutive_fail"] == 1


async def test_write_persisted_before_call(hass: HomeAssistant, writer: OutputWriter, calls: list) -> None:
    seen: list = []

    async def save() -> None:
        seen.append((len(calls), writer.as_dict()["last_write_value"]))

    writer._save = save
    await writer.async_apply(decision(2))
    assert seen == [(0, 2.0)] and len(calls) == 1


async def test_no_write_without_decision(hass: HomeAssistant, writer: OutputWriter, calls: list) -> None:
    dec = replace(decision(1), write=False)
    assert not await writer.async_apply(dec)
    assert not calls and writer.last_write is None


async def test_input_number_output(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    calls = async_mock_service(hass, "input_number", "set_value")
    hass.states.async_set("input_number.offset", "0")
    w = OutputWriter(hass, ENTRY, "input_number.offset", {}, save=AsyncMock())
    w.mode = Mode.LIVE  # planner writes only happen in live mode
    stop = w.async_start()
    assert await w.async_apply(decision(-1))
    stop()
    assert calls[0].data == {"entity_id": "input_number.offset", "value": -1}


async def test_state_round_trip(hass: HomeAssistant, writer: OutputWriter, calls: list) -> None:
    await writer.async_apply(decision(1, Reason.RATE_LIMITED))
    data = writer.as_dict()
    other = make_writer(hass)
    other.restore(data)
    assert other.as_dict() == data and other.last_write == writer.last_write


async def test_output_unavailable_issue_while_live(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, issue_registry: ir.IssueRegistry
) -> None:
    issue = f"{ENTRY}_output_unavailable"
    freezer.move_to(START + timedelta(seconds=10))
    set_output(hass, "unavailable")
    assert writer.available_since is None
    writer.tick(T0 + 10 + 1800)
    assert issue_registry.async_get_issue(DOMAIN, issue) is None
    writer.tick(T0 + 10 + 1801)
    assert issue_registry.async_get_issue(DOMAIN, issue) is not None
    writer.mode = Mode.SHADOW
    writer.tick(T0 + 4000)
    assert issue_registry.async_get_issue(DOMAIN, issue) is None
    writer.mode = Mode.LIVE
    writer.tick(T0 + 4000)
    set_output(hass, 0)
    writer.tick(T0 + 4001)
    assert issue_registry.async_get_issue(DOMAIN, issue) is None

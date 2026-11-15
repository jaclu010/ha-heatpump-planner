"""External-change classification and reaction: holds, lockout, resume, blanks, echoes, shadow."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.heatpump_planner.const import DOMAIN
from custom_components.heatpump_planner.core.types import Mode, Reason
from custom_components.heatpump_planner.writer import OutputWriter

from .exec_helpers import ENTRY, OUTPUT, START, T0, decision, make_writer, set_output

ISSUE = f"{ENTRY}_external_writer"


@pytest.fixture
async def writer(hass: HomeAssistant, freezer: Any) -> AsyncIterator[OutputWriter]:
    freezer.move_to(START)
    set_output(hass, 0)
    w = make_writer(hass)
    w.calls = async_mock_service(hass, "number", "set_value")
    w.externals = 0

    def on_external() -> None:
        w.externals += 1

    w._on_external = on_external
    stop = w.async_start()
    yield w
    stop()


def _at(freezer: Any, seconds: int) -> int:
    freezer.move_to(START + timedelta(seconds=seconds))
    return T0 + seconds


async def test_external_change_holds_60_min(hass: HomeAssistant, freezer: Any, writer: OutputWriter) -> None:
    now = _at(freezer, 10)
    set_output(hass, -2)  # e.g. nibepi, no user
    ext = writer.external
    assert ext.hold_until == now + 3600 and ext.hold_reason == Reason.EXTERNAL_HOLD
    assert ext.events == ((now, 0.0, -2.0, None),) and ext.observed_offset == -2.0
    assert ext.active(now) and not ext.active(now + 3600)
    assert writer.externals == 1


async def test_ui_change_holds_180_min(hass: HomeAssistant, freezer: Any, writer: OutputWriter) -> None:
    now = _at(freezer, 10)
    set_output(hass, 2, context=Context(user_id="user-1"))
    assert writer.external.hold_until == now + 3 * 3600
    assert writer.external.hold_reason == Reason.USER_OVERRIDE
    assert writer.external.events[0][3] == "user-1"


async def test_hold_minutes_from_options(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    set_output(hass, 0)
    w = make_writer(hass, external_hold_min=15)
    stop = w.async_start()
    set_output(hass, 1)
    stop()
    assert w.external.hold_until == T0 + 900


async def test_three_changes_lock_out(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, issue_registry: ir.IssueRegistry
) -> None:
    for i, value in enumerate((-1, -2, -3)):
        now = _at(freezer, 3600 * i)
        set_output(hass, value)
    assert writer.external.lockout_until == now + 6 * 3600
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE)
    assert issue is not None and issue.severity == ir.IssueSeverity.WARNING
    assert issue.translation_placeholders == {"entity_id": OUTPUT}
    now = _at(freezer, 3 * 3600)
    set_output(hass, 0)  # a further change extends the lockout
    assert writer.external.lockout_until == now + 6 * 3600
    writer.resume()
    assert writer.external.lockout_until is None and writer.external.hold_until is None
    assert issue_registry.async_get_issue(DOMAIN, ISSUE) is None
    set_output(hass, 1)  # counting restarts after resume
    assert writer.external.lockout_until is None


async def test_spread_changes_do_not_lock_out(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter
) -> None:
    for i, value in enumerate((-1, -2, -3)):
        _at(freezer, 4 * 3600 * i)
        set_output(hass, value)
    assert writer.external.lockout_until is None


async def test_lockout_expires_on_tick(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter, issue_registry: ir.IssueRegistry
) -> None:
    for i in range(3):
        _at(freezer, 60 * i)
        set_output(hass, -1 - i)
    assert issue_registry.async_get_issue(DOMAIN, ISSUE) is not None
    writer.tick(T0 + 120 + 6 * 3600 - 1)
    assert writer.external.lockout_until is not None
    writer.tick(T0 + 120 + 6 * 3600)
    assert writer.external.lockout_until is None and writer.external.hold_until is None
    assert issue_registry.async_get_issue(DOMAIN, ISSUE) is None


async def test_emergency_in_lockout_raises_severity(
    hass: HomeAssistant, writer: OutputWriter, issue_registry: ir.IssueRegistry
) -> None:
    await writer.async_apply(decision(1, Reason.FLOOR_PROTECT, ("emergency_in_lockout",)))
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE)
    assert issue is not None and issue.severity == ir.IssueSeverity.ERROR


async def test_mqtt_blank_is_not_external(hass: HomeAssistant, freezer: Any, writer: OutputWriter) -> None:
    _at(freezer, 10)
    set_output(hass, "unavailable")
    _at(freezer, 40)
    set_output(hass, 0)
    set_output(hass, "unknown")
    set_output(hass, 0)
    hass.states.async_set(OUTPUT, "0", {"min": -10, "max": 10, "step": 1, "friendly_name": "x"})  # unchanged
    assert writer.external.events == () and writer.external.hold_until is None
    assert writer.available_since == T0 + 40


async def test_own_context_is_ours(hass: HomeAssistant, writer: OutputWriter) -> None:
    await writer.async_apply(decision(-1))
    set_output(hass, -1, context=writer.calls[0].context)
    assert writer.external.events == ()


async def test_echo_after_60s_without_context_is_ours(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter
) -> None:
    await writer.async_apply(decision(-1))
    _at(freezer, 60)
    set_output(hass, -1, context=Context())  # MQTT round trip: new context
    assert writer.external.events == () and writer.as_dict()["consecutive_unconfirmed"] == 0


async def test_late_echo_or_other_value_is_external(
    hass: HomeAssistant, freezer: Any, writer: OutputWriter
) -> None:
    await writer.async_apply(decision(-1))
    _at(freezer, 30)
    set_output(hass, 2)  # not our value
    assert len(writer.external.events) == 1
    _at(freezer, 300)
    set_output(hass, -1)  # our value, but long after our write
    assert len(writer.external.events) == 2


async def test_shadow_records_without_hold(hass: HomeAssistant, freezer: Any, writer: OutputWriter) -> None:
    writer.mode = Mode.SHADOW
    for i in range(4):
        _at(freezer, 60 * i)
        set_output(hass, -1 - i)
    ext = writer.external
    assert len(ext.events) == 4 and ext.observed_offset == -4.0
    assert ext.hold_until is None and ext.lockout_until is None
    writer.mode = Mode.LIVE  # shadow events do not count toward a lockout
    _at(freezer, 300)
    set_output(hass, 0)
    assert writer.external.lockout_until is None and writer.external.hold_until is not None

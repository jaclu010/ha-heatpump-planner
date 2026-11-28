"""Repair issues: create and clear a sample of keys; id, severity, placeholders, translation key."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.heatpump_planner import issues
from custom_components.heatpump_planner.const import DOMAIN

ENTRY = "entry1"


def _get(reg: ir.IssueRegistry, key: str) -> ir.IssueEntry | None:
    return reg.async_get_issue(DOMAIN, f"{ENTRY}_{key}")


async def test_create_and_clear(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    issues.create_output_write_failed(hass, ENTRY, "not_confirming")
    issues.create_prices_unavailable(hass, ENTRY)
    issues.create_config_entity_missing(hass, ENTRY, "sensor.gone")
    issues.create_planner_stalled(hass, ENTRY)

    failed = _get(issue_registry, "output_write_failed")
    assert failed is not None
    assert failed.translation_key == "output_write_failed" and not failed.is_fixable
    assert failed.severity == ir.IssueSeverity.ERROR and failed.translation_placeholders == {
        "variant": "not_confirming"
    }
    prices = _get(issue_registry, "prices_unavailable")
    assert prices.severity == ir.IssueSeverity.WARNING and prices.translation_placeholders is None
    assert _get(issue_registry, "config_entity_missing").translation_placeholders == {
        "entity_id": "sensor.gone"
    }

    issues.delete_output_write_failed(hass, ENTRY)
    issues.delete_prices_unavailable(hass, ENTRY)
    assert (
        _get(issue_registry, "output_write_failed") is None
        and _get(issue_registry, "prices_unavailable") is None
    )
    assert _get(issue_registry, "planner_stalled") is not None
    issues.delete_indoor_stale(hass, ENTRY)  # absent: no-op


async def test_external_writer_severity(hass: HomeAssistant, issue_registry: ir.IssueRegistry) -> None:
    issues.create_external_writer(hass, ENTRY, "number.offset")
    assert _get(issue_registry, "external_writer").severity == ir.IssueSeverity.WARNING
    issues.create_external_writer(hass, ENTRY, "number.offset", severe=True)
    assert _get(issue_registry, "external_writer").severity == ir.IssueSeverity.ERROR


async def test_every_key_has_a_pair_and_delete_all(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    args = {
        "output_unavailable": ("number.offset",),
        "output_write_failed": ("service_failed",),
        "external_writer": ("number.offset",),
        "weather_unavailable": ("bad_request",),
        "price_source_error": ("The fallback price minus the main price is +0.180 SEK/kWh (median).",),
        "model_rejected": ("rmse",),
        "config_entity_missing": ("sensor.x",),
    }
    for key in issues.KEYS:
        getattr(issues, f"create_{key}")(hass, ENTRY, *args.get(key, ()))
        assert callable(getattr(issues, f"delete_{key}"))
    issues.create_indoor_stale(hass, "other_entry")
    assert all(_get(issue_registry, key) for key in issues.KEYS)
    issues.delete_all(hass, ENTRY)
    assert not any(_get(issue_registry, key) for key in issues.KEYS)
    assert issue_registry.async_get_issue(DOMAIN, "other_entry_indoor_stale") is not None

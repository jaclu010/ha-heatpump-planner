"""Diagnostics: location, API key and lease topic redacted; content JSON-safe and complete."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_LAT_OVERRIDE,
    CONF_LEASE_TOPIC,
    CONF_LON_OVERRIDE,
    CONF_OM_API_KEY,
)
from custom_components.heatpump_planner.diagnostics import async_get_config_entry_diagnostics
from custom_components.heatpump_planner.sensor import _status_attrs

from .runtime_helpers import advance, openmeteo_payload, prepare, runtime_env, setup_entry  # noqa: F401

pytestmark = pytest.mark.usefixtures("runtime_env")

SECRETS = {
    CONF_LAT_OVERRIDE: 57.7123,
    CONF_LON_OVERRIDE: 11.9456,
    CONF_OM_API_KEY: "secret-key-123",
    CONF_LEASE_TOPIC: "private/topic/heartbeat",
}


async def test_redaction_and_content(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker
) -> None:
    now = await prepare(hass, freezer, aioclient_mock)
    aioclient_mock.clear_requests()
    customer = "https://customer-api.open-meteo.com/v1/forecast"
    aioclient_mock.get(customer, json=openmeteo_payload(now - 86400))
    aioclient_mock.get("https://customer-historical-forecast-api.open-meteo.com/v1/forecast", status=500)

    entry = await setup_entry(hass, SECRETS)
    await advance(hass, freezer, 61)
    await advance(hass, freezer, 900)

    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag)
    for secret in ("57.71", "11.95", "secret-key-123", "private/topic", f"{hass.config.latitude:.2f}"):
        assert secret not in text
    options = diag["entry"]["options"]
    assert all(options[k] == "**REDACTED**" for k in SECRETS)
    assert diag["mode"] == "shadow" and diag["tier"] == "mpc"
    assert diag["plan"]["blocks"] and len(diag["records"]) >= 2
    assert {p["key"] for p in diag["providers"]} == {"entity", "openmeteo"}
    assert diag["model"]["source"] in ("prior", "calibrated") and diag["estimator"]["sensors"]
    assert diag["timing"]["p50_ms"] is not None
    assert set(diag["settle"]) == {"wobbles_24h", "writes_avoided_24h"}  # v0.4.5
    assert 0 <= diag["settle"]["writes_avoided_24h"] <= diag["settle"]["wobbles_24h"]
    assert {"writer", "external", "peaks", "hot_water", "savings", "forecast_err", "regime_breaks"} <= set(
        diag
    )
    # v0.4.4: forecast verification (the source by name only, never the provider key with the location)
    fv = diag["forecast_verify"]
    assert fv["source"] == "open_meteo" and fv["fetched_at"] and set(fv["leads"]) == {"1h", "6h", "24h"}
    assert fv["state"]["pending"]  # forecasts for the next 1, 6 and 24 h are remembered
    status = _status_attrs(entry.runtime_data.coordinator.data, entry.runtime_data.coordinator)
    assert status["forecast_error"]["source"] == "open_meteo" and status["forecast_error"]["24h"]["n"] == 0
    assert await hass.config_entries.async_unload(entry.entry_id)

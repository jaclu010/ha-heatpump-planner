"""Shared test setup."""

import pytest

pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(request: pytest.FixtureRequest) -> None:
    """Enable custom integrations in every test that uses `hass`; pure tests stay HA-free and fast."""
    if "hass" in request.fixturenames:
        request.getfixturevalue("enable_custom_integrations")

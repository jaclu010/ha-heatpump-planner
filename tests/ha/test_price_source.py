"""Price source fix: the grid fee only composes spot prices when a spot source exists, and the persisted
price_source_error state (raise after 24 h, hysteresis, reset on option changes, detail placeholder)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner import flow_schemas, issues
from custom_components.heatpump_planner.const import (
    CONF_ENERGY_TAX,
    CONF_FALLBACK_ENTITY,
    CONF_FALLBACK_KIND,
    CONF_FALLBACK_SOURCE,
    CONF_GRID_FEE_DAY,
    CONF_GRID_FEE_NIGHT,
    CONF_HORIZON_H,
    CONF_MARKUP_FIXED,
    CONF_NORDPOOL_AREA,
    CONF_PRICE_KIND,
    CONF_PRICE_SOURCE,
    CONF_VAT_PCT,
    DOMAIN,
    OPTION_DEFAULTS,
)
from custom_components.heatpump_planner.core.price_model import compose_total, source_disagreement, to_total
from custom_components.heatpump_planner.core.types import RawPrice
from custom_components.heatpump_planner.providers.price_chain import (
    has_spot_source,
    price_model_from_options,
    price_options_digest,
)
from tests.fixtures import load_json

from .runtime_helpers import (  # noqa: F401
    OPTIONS,
    START,
    advance,
    prepare,
    price_attrs,
    runtime_env,
    setup_entry,
    ts,
)

TZ = "Europe/Stockholm"
SE3 = {CONF_VAT_PCT: 25.0, CONF_MARKUP_FIXED: 0.0998, CONF_ENERGY_TAX: 0.45, CONF_GRID_FEE_DAY: 0.18,
       CONF_GRID_FEE_NIGHT: 0.09}  # fmt: skip
DAY_TS = int(datetime(2026, 11, 27, 12, 30, tzinfo=ZoneInfo(TZ)).timestamp())
NIGHT_TS = int(datetime(2026, 11, 27, 23, 30, tzinfo=ZoneInfo(TZ)).timestamp())


# --- which setups add the grid fee to totals ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "spot"),
    [
        ({CONF_PRICE_SOURCE: "nordpool"}, True),
        ({}, True),  # the default source is the built-in Nord Pool
        ({CONF_PRICE_SOURCE: "ha_nordpool"}, True),
        ({CONF_PRICE_SOURCE: "entity", CONF_PRICE_KIND: "spot"}, True),
        ({CONF_PRICE_SOURCE: "entity", CONF_PRICE_KIND: "total"}, False),
        ({CONF_PRICE_SOURCE: "entity", CONF_PRICE_KIND: "total", CONF_FALLBACK_SOURCE: "none"}, False),
        ({CONF_PRICE_SOURCE: "entity", CONF_PRICE_KIND: "total", CONF_FALLBACK_SOURCE: "ha_nordpool"}, True),
        (
            {
                CONF_PRICE_SOURCE: "entity",
                CONF_PRICE_KIND: "total",
                CONF_FALLBACK_SOURCE: "entity",
                CONF_FALLBACK_KIND: "spot",
            },
            True,
        ),
        (
            {
                CONF_PRICE_SOURCE: "entity",
                CONF_PRICE_KIND: "total",
                CONF_FALLBACK_SOURCE: "entity",
                CONF_FALLBACK_KIND: "total",
            },
            False,
        ),
    ],
)
def test_has_spot_source(options: dict[str, Any], spot: bool) -> None:
    assert has_spot_source(options) is spot
    assert flow_schemas.any_spot(options) is spot  # one definition for the flow and the price model
    assert price_model_from_options(options).grid_on_total is not spot


def test_spot_primary_with_total_fallback() -> None:
    """(a) Nord Pool + a total list: the list is everything paid per kWh and gets no grid fee."""
    m = price_model_from_options({CONF_PRICE_SOURCE: "nordpool", CONF_NORDPOOL_AREA: "SE3",
                                  CONF_FALLBACK_SOURCE: "entity", CONF_FALLBACK_KIND: "total", **SE3})  # fmt: skip
    assert to_total(5.4265, "total", DAY_TS, TZ, m) == 5.4265
    assert compose_total(3.73747, DAY_TS, TZ, m) == pytest.approx(5.4266, abs=1e-4)


def test_total_only_setup_still_adds_the_grid_fee() -> None:
    """(b) A total-only setup (e.g. a supplier's total without the grid fee) keeps adding the entered fee."""
    m = price_model_from_options({CONF_PRICE_SOURCE: "entity", CONF_PRICE_KIND: "total",
                                  CONF_FALLBACK_SOURCE: "none", **SE3})  # fmt: skip
    assert to_total(4.7965, "total", DAY_TS, TZ, m) == pytest.approx(4.9765)
    assert to_total(4.7965, "total", NIGHT_TS, TZ, m) == pytest.approx(4.8865)


def test_fixture_through_the_options() -> None:
    """(c) The 2026-11-27 sources agree at every tick once the options build the model."""
    fix = load_json("price/se3_2026-11-27.json")
    t0 = fix["t0"]
    primary = [RawPrice(t0 + i * 900, t0 + (i + 1) * 900, v) for i, v in enumerate(fix["spot"])]
    fallback = [RawPrice(t0 + i * 900, t0 + (i + 1) * 900, v) for i, v in enumerate(fix["total"])]
    m = price_model_from_options({CONF_PRICE_SOURCE: "nordpool", CONF_FALLBACK_SOURCE: "entity",
                                  CONF_FALLBACK_KIND: "total", **SE3})  # fmt: skip
    diffs = [source_disagreement(primary, fallback, "spot", "total", m, TZ, t0 + i * 900 + 20, 36)
             for i in range(96)]  # fmt: skip
    assert max(d for d in diffs if d is not None) <= 0.0002 and None not in diffs


def test_price_options_digest() -> None:
    base = {**OPTION_DEFAULTS, **OPTIONS}
    digest = price_options_digest(base)
    assert digest == price_options_digest(dict(base))
    assert digest == price_options_digest({**base, CONF_HORIZON_H: 36})  # not a price option
    assert digest != price_options_digest({**base, CONF_GRID_FEE_DAY: 0.2})
    assert digest != price_options_digest({**base, CONF_FALLBACK_SOURCE: "entity"})


def test_detail_texts() -> None:
    sv = issues.price_source_detail("sv", diff=0.18, double_fee=True, currency="SEK")
    assert sv == ("Reservkällans pris minus huvudkällans är i median +0,180 SEK/kWh. Det motsvarar nätavgiften, "
                  "så nätavgiften räknas troligen två gånger eller saknas i den ena källan.")  # fmt: skip
    assert "−0,050" in issues.price_source_detail("sv-SE", diff=-0.05, currency="SEK")
    en = issues.price_source_detail("en", failing=("fallback", "entity_missing"), diff=0.03, currency="EUR")
    assert en == ("The fallback source has not worked for more than 6 hours. Last error: entity_missing. "
                  "The fallback price minus the main price is +0.030 EUR/kWh (median).")  # fmt: skip
    assert issues.price_source_detail("sv", failing=("primary", "x" * 500)).count("x") < 200
    assert issues.price_source_detail(None) == "The price sources have a problem."


# --- the repair on a running planner -----------------------------------------------------------------------------

FALLBACK = "sensor.price_list"
KEY = f"{DOMAIN}.planner1"
TOTAL_ONLY = {CONF_FALLBACK_SOURCE: "entity", CONF_FALLBACK_ENTITY: FALLBACK, CONF_FALLBACK_KIND: "total",
              CONF_GRID_FEE_DAY: 0.18, CONF_GRID_FEE_NIGHT: 0.18}  # fmt: skip
CFG = price_options_digest({**OPTION_DEFAULTS, **OPTIONS, **TOTAL_ONLY})
T0 = ts(START)


def _store(price_check: dict[str, Any]) -> dict[str, Any]:
    return {"version": 1, "minor_version": 1, "key": KEY, "data": {"price_check": price_check}}


def _issue(reg: ir.IssueRegistry) -> ir.IssueEntry | None:
    return reg.async_get_issue(DOMAIN, "planner1_price_source_error")


async def _set_fallback(hass: HomeAssistant, base: float) -> None:
    day0 = ts(START.replace(hour=0, minute=0, second=0)) - 86400
    hass.states.async_set(FALLBACK, str(base), price_attrs(day0, base=base))
    await hass.async_block_till_done()


@pytest.mark.usefixtures("runtime_env")
async def test_persisted_disagreement_raises_on_the_first_tick(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
) -> None:  # fmt: skip
    """(e) Since 25 h ago with +0.18 (= the grid fee): raised on the first tick after the restart, also while
    the fallback has no prices yet (no overlap holds the state)."""
    await prepare(hass, freezer, aioclient_mock)
    hass_storage[KEY] = _store({"cfg": CFG, "since": T0 - 25 * 3600, "diff": 0.18, "fee": 0.18})
    entry = await setup_entry(hass, TOTAL_ONLY)
    check = entry.runtime_data.coordinator.price_check
    await advance(hass, freezer, 61)  # first tick; the fallback has not parsed anything yet
    issue = _issue(issue_registry)
    assert issue is not None and issue.translation_key == "price_source_error"
    assert "+0.180" in issue.translation_placeholders["detail"]
    assert "grid fee" in issue.translation_placeholders["detail"]
    assert check.since == T0 - 25 * 3600

    await _set_fallback(hass, 1.18)  # now with overlap: still 0.18 above the primary
    await advance(hass, freezer, 900)
    assert _issue(issue_registry) is not None
    assert check.diff == pytest.approx(0.18) and check.fee == pytest.approx(0.18) and check.double_fee()

    await entry.runtime_data.coordinator.async_save_now()
    saved = hass_storage[KEY]["data"]["price_check"]
    assert saved["cfg"] == CFG and saved["since"] == T0 - 25 * 3600


@pytest.mark.usefixtures("runtime_env")
async def test_agreement_for_two_hours_clears(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
) -> None:  # fmt: skip
    await prepare(hass, freezer, aioclient_mock)
    hass_storage[KEY] = _store(
        {"cfg": CFG, "since": T0 - 30 * 3600, "agree_since": T0 - 2 * 3600, "diff": 0.0}
    )
    issues.create_price_source_error(hass, "planner1", "old")
    entry = await setup_entry(hass, TOTAL_ONLY)
    await _set_fallback(hass, 1.0)  # same prices as the primary
    await advance(hass, freezer, 61)
    assert _issue(issue_registry) is None
    assert entry.runtime_data.coordinator.price_check.since is None


@pytest.mark.usefixtures("runtime_env")
async def test_price_option_change_resets_and_clears(
    hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker, hass_storage: dict[str, Any],
    issue_registry: ir.IssueRegistry,
) -> None:  # fmt: skip
    await prepare(hass, freezer, aioclient_mock)
    hass_storage[KEY] = _store({"cfg": "before-the-change", "since": T0 - 25 * 3600, "diff": 0.18,
                                "last_ok": {"primary": T0 - 9 * 3600}, "errors": {"primary": "http_503"}})  # fmt: skip
    issues.create_price_source_error(hass, "planner1", "old")
    entry = await setup_entry(hass, TOTAL_ONLY)
    await _set_fallback(hass, 1.18)
    await advance(hass, freezer, 61)
    check = entry.runtime_data.coordinator.price_check
    assert _issue(issue_registry) is None
    assert check.cfg == CFG and not check.errors
    assert check.since is not None and check.since >= T0  # a new episode, 24 h from now

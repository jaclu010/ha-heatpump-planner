"""Providers on a real hass: Nord Pool timing and cache, shared registry, Open-Meteo, weather entity, chain."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_FALLBACK_ENTITY,
    CONF_FALLBACK_KIND,
    CONF_FALLBACK_SOURCE,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_NORDPOOL_ENTRY,
    CONF_OM_MODEL,
    CONF_PRICE_ENTITY,
    CONF_PRICE_KIND,
    CONF_PRICE_SOURCE,
    CONF_RADIATION_SOURCE,
    CONF_WEATHER_ENTITY,
    CONF_WEATHER_SOURCE,
    DOMAIN,
)
from custom_components.heatpump_planner.core.price_model import PriceHistory, build_series
from custom_components.heatpump_planner.providers import price_nordpool, registry
from custom_components.heatpump_planner.providers.price_chain import PriceChain, price_model_from_options
from tests.fixtures import load_json

# The User-Agent carries the manifest version; read it so a version bump needs no test edit.
MANIFEST_VERSION = json.loads(
    (Path(__file__).parents[2] / "custom_components/heatpump_planner/manifest.json").read_text()
)["version"]


CET = ZoneInfo("Europe/Oslo")
NP_URL = "https://dataportal-api.nordpoolgroup.com/api/DayAheadPrices"
OM_URL = "https://api.open-meteo.com/v1/forecast"
NP_OPTS = {CONF_PRICE_SOURCE: "nordpool", CONF_NORDPOOL_AREA: "SE3", CONF_NORDPOOL_CURRENCY: "SEK"}
OM_OPTS = {CONF_WEATHER_SOURCE: "open_meteo", CONF_OM_MODEL: "best_match"}


@pytest.fixture(autouse=True)
def no_tomorrow_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(price_nordpool, "TOMORROW_JITTER_S", 0)


def now() -> int:
    return int(dt_util.utcnow().timestamp())


def cet(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=CET)


def dayahead(day: date, value: float = 500.0, state: str = "Preliminary") -> dict[str, Any]:
    """Synthetic 96-slot DayAheadPrices payload for one CET day."""
    start = cet(day, 0)
    entries = []
    for i in range(96):
        s = start + timedelta(minutes=15 * i)
        entries.append(
            {
                "deliveryStart": s.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z"),
                "deliveryEnd": (s + timedelta(minutes=15))
                .astimezone(ZoneInfo("UTC"))
                .isoformat()
                .replace("+00:00", "Z"),
                "entryPerArea": {"SE3": value},
            }
        )
    return {"multiAreaEntries": entries, "areaStates": [{"state": state, "areas": ["SE3"]}]}


def mock_day(aioclient_mock: AiohttpClientMocker, day: date, **kwargs: Any) -> None:
    aioclient_mock.get(f"{NP_URL}?date={day.isoformat()}", **kwargs)


def urls(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [str(call[1]) for call in aioclient_mock.mock_calls]


TODAY = date(2026, 11, 14)
TOMORROW = date(2026, 11, 15)


async def test_nordpool_publish_timing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 10))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY, state="Final"))
    mock_day(aioclient_mock, TOMORROW, status=204)
    provider = registry.acquire_price(hass, NP_OPTS, "primary")
    changes: list[int] = []
    provider.add_listener(lambda: changes.append(now()))

    status = await provider.async_refresh(now())
    assert status.ok and status.last_error is None
    assert urls(aioclient_mock) == [f"{NP_URL}?date=2026-11-14&market=DayAhead&deliveryArea=SE3&currency=SEK"]
    assert (
        aioclient_mock.mock_calls[0][3]["User-Agent"] == f"HomeAssistant-heatpump_planner/{MANIFEST_VERSION}"
    )
    assert status.horizon_end == int(cet(TOMORROW, 0).timestamp())
    assert status.next_attempt == int(cet(TODAY, 12, 50).timestamp())
    assert len(changes) == 1

    freezer.move_to(cet(TODAY, 12, 45))
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 1  # nothing due before 12:50 CET

    for minute in (50, 65):  # 12:50 and 13:05: tomorrow polled on every tick, 204 = not published
        freezer.move_to(cet(TODAY, 12) + timedelta(minutes=minute))
        status = await provider.async_refresh(now())
        assert status.ok
    assert aioclient_mock.call_count == 3
    assert len(changes) == 1

    aioclient_mock.clear_requests()
    mock_day(aioclient_mock, TOMORROW, json=dayahead(TOMORROW, 300.0))
    freezer.move_to(cet(TODAY, 13, 20))
    status = await provider.async_refresh(now())
    assert aioclient_mock.call_count == 1
    assert status.horizon_end == int(cet(date(2026, 11, 16), 0).timestamp())
    assert len(changes) == 2
    points, kind = provider.points()
    assert kind == "spot" and len(points) == 192
    assert points[-1].value == pytest.approx(0.3)

    freezer.move_to(cet(TODAY, 13, 35))
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 1  # both days cached


async def test_nordpool_slow_poll_after_1600(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 16, 10))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY))
    mock_day(aioclient_mock, TOMORROW, status=204)
    provider = registry.acquire_price(hass, NP_OPTS, "primary")
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 2  # today + tomorrow
    for minute, calls in ((25, 2), (40, 3), (55, 3), (65, 3), (70, 4)):  # every 30 min
        freezer.move_to(cet(TODAY, 16) + timedelta(minutes=minute))
        await provider.async_refresh(now())
        assert aioclient_mock.call_count == calls, minute


async def test_nordpool_backoff_and_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 10))
    mock_day(aioclient_mock, TODAY, status=500)
    provider = registry.acquire_price(hass, NP_OPTS, "primary")
    t0 = now()
    status = await provider.async_refresh(t0)
    assert not status.ok and status.last_error == "http_500"
    assert t0 + 120 <= status.next_attempt <= t0 + 180

    freezer.tick(90)
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 1  # backing off
    freezer.move_to(datetime.fromtimestamp(status.next_attempt + 60, CET))
    status = await provider.async_refresh(now())
    assert aioclient_mock.call_count == 2
    assert now() + 240 <= status.next_attempt <= now() + 300  # 2^n × 2 min

    aioclient_mock.clear_requests()
    mock_day(aioclient_mock, TODAY, json={"unexpected": True})
    freezer.move_to(datetime.fromtimestamp(status.next_attempt, CET))
    status = await provider.async_refresh(now())
    assert status.last_error.startswith("schema:")

    aioclient_mock.clear_requests()
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY))
    status = await provider.async_refresh(now(), force=True)  # force ignores back-off
    assert status.ok and status.last_success == now() and status.next_attempt is not None


async def test_nordpool_preliminary_refetch_twice(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 13))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY, state="Final"))
    mock_day(aioclient_mock, TOMORROW, json=dayahead(TOMORROW, 400.0))
    provider = registry.acquire_price(hass, NP_OPTS, "primary")
    changes: list[int] = []
    provider.add_listener(lambda: changes.append(now()))
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 2
    assert len(changes) == 1

    def calls_for_tomorrow() -> int:
        return sum("date=2026-11-15" in u for u in urls(aioclient_mock))

    freezer.move_to(cet(TODAY, 15, 45))
    await provider.async_refresh(now())
    assert calls_for_tomorrow() == 1  # < 3 h after first fetch

    aioclient_mock.clear_requests()
    mock_day(aioclient_mock, TOMORROW, json=dayahead(TOMORROW, 410.0))
    freezer.move_to(cet(TODAY, 16))
    await provider.async_refresh(now())
    assert calls_for_tomorrow() == 1  # first refetch (today is Final: never refetched)
    assert aioclient_mock.call_count == 1
    assert len(changes) == 2  # values changed -> listeners (replan)
    assert provider.points()[0][-1].value == pytest.approx(0.41)

    freezer.move_to(cet(TODAY, 20, 45))
    await provider.async_refresh(now())
    assert calls_for_tomorrow() == 1
    freezer.move_to(cet(TODAY, 21))
    await provider.async_refresh(now())
    assert calls_for_tomorrow() == 2  # second refetch, unchanged
    assert len(changes) == 2
    freezer.move_to(cet(TOMORROW, 9))
    await provider.async_refresh(now())
    assert calls_for_tomorrow() == 2  # at most twice


async def test_cache_persists_and_restores(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any, hass_storage: dict[str, Any]
) -> None:
    freezer.move_to(cet(TODAY, 10))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY))
    await registry.async_load(hass)
    provider = registry.acquire_price(hass, NP_OPTS, "primary")
    await provider.async_refresh(now())
    registry.release(hass, provider.key)
    assert not hass.data[DOMAIN]["providers"].providers

    freezer.tick(61)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    stored = hass_storage[registry.STORE_KEY]
    assert stored["version"] == registry.STORE_VERSION
    assert "2026-11-14" in stored["data"]["nordpool:SE3:SEK"]["days"]

    hass.data.pop(DOMAIN)  # simulate a restart: the Store is all that is left
    await registry.async_load(hass)
    restored = registry.acquire_price(hass, NP_OPTS, "primary")
    assert restored is not provider
    await restored.async_refresh(now())
    assert aioclient_mock.call_count == 1  # today served from the restored cache
    assert len(restored.points()[0]) == 96


async def test_shared_registry_one_request(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 10))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY))
    first = registry.acquire_price(hass, NP_OPTS, "primary")
    second = registry.acquire_price(hass, dict(NP_OPTS, name="zone 2"), "primary")
    assert first is second
    await first.async_refresh(now())
    freezer.tick(5)
    await second.async_refresh(now())
    assert aioclient_mock.call_count == 1

    reg = hass.data[DOMAIN]["providers"]
    registry.release(hass, first.key)
    assert reg.refs[first.key] == 1
    registry.release(hass, first.key)
    assert first.key not in reg.providers
    registry.release(hass, first.key)  # unknown key: no-op

    with pytest.raises(ValueError):
        registry.acquire_price(hass, {CONF_FALLBACK_SOURCE: "none"}, "fallback")


async def test_open_meteo_ok_then_400(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to("2026-11-14T12:00:00+00:00")
    aioclient_mock.get(OM_URL, json=load_json("openmeteo/forecast.json"))
    provider = registry.acquire_weather(hass, OM_OPTS)
    assert provider.key == "openmeteo:32.87:-117.23:best_match"
    status = await provider.async_refresh(now())
    assert status.ok
    url = urls(aioclient_mock)[0]
    assert "latitude=32.87&longitude=-117.23" in url and "past_days=1&forecast_days=3" in url
    series = provider.series()
    assert series is not None and len(series.t_out) == 48
    assert now() + 3600 <= status.next_attempt <= now() + 3900

    freezer.tick(1800)
    await provider.async_refresh(now())
    assert aioclient_mock.call_count == 1  # hourly cadence

    aioclient_mock.clear_requests()
    aioclient_mock.get(OM_URL, status=400, json={"error": True, "reason": "Latitude must be in range"})
    freezer.tick(2200)
    status = await provider.async_refresh(now())
    assert not status.ok
    assert status.last_error == "bad_request: Latitude must be in range"
    assert status.next_attempt >= now() + 3600
    assert provider.series() is series  # last good series kept


async def test_open_meteo_backfill_chunks(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to("2026-11-14T12:00:00+00:00")
    aioclient_mock.get(
        "https://historical-forecast-api.open-meteo.com/v1/forecast",
        json=load_json("openmeteo/forecast.json"),
    )
    provider = registry.acquire_weather(hass, OM_OPTS)
    series = await provider.async_backfill(date(2026, 8, 1), date(2026, 11, 12))
    assert series is not None
    assert aioclient_mock.call_count == 2  # 104 days -> two ≤ 90-day chunks
    assert "start_date=2026-08-01&end_date=2026-10-29" in urls(aioclient_mock)[0]
    assert "start_date=2026-10-29&end_date=2026-11-13" in urls(aioclient_mock)[1]


def _weather_state(hass: HomeAssistant, **attrs: Any) -> None:
    base = {"temperature_unit": "°F", "wind_speed_unit": "km/h", "supported_features": 3}
    hass.states.async_set("weather.home", "cloudy", {**base, **attrs})


def _mock_forecast_service(hass: HomeAssistant, calls: list[ServiceCall], rows: list[dict] | None) -> None:
    async def handler(call: ServiceCall) -> dict[str, Any]:
        calls.append(call)
        return {} if rows is None else {"weather.home": {"forecast": rows}}

    hass.services.async_register("weather", "get_forecasts", handler, supports_response=SupportsResponse.ONLY)


async def test_weather_entity_units_and_cloud_ghi(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to("2026-11-14T12:30:00+00:00")
    _weather_state(hass)
    calls: list[ServiceCall] = []
    _mock_forecast_service(hass, calls, load_json("weather/forecast_rows.json")["forecast"])
    opts = {
        CONF_WEATHER_SOURCE: "entity",
        CONF_WEATHER_ENTITY: "weather.home",
        CONF_RADIATION_SOURCE: "cloud_estimate",
    }
    provider = registry.acquire_weather(hass, opts)
    status = await provider.async_refresh(now())
    assert status.ok, status.last_error
    assert calls[0].data["type"] == "hourly"
    series = provider.series()
    assert series.t_out[0] == pytest.approx(0.0)  # 32 °F
    assert series.wind[0] == pytest.approx(5.0)  # 18 km/h
    assert series.ghi_estimated and series.source == "weather_entity"
    assert aioclient_mock.call_count == 0

    freezer.tick(600)
    await provider.async_refresh(now())
    assert len(calls) == 1  # every 30 min ...
    _weather_state(hass, friendly_name="changed")
    await hass.async_block_till_done()
    freezer.tick(120)
    await provider.async_refresh(now())
    assert len(calls) == 2  # ... and after a state change


async def test_weather_entity_unavailable_and_open_meteo_radiation(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to("2026-11-14T12:30:00+00:00")
    aioclient_mock.get(OM_URL, json=load_json("openmeteo/forecast.json"))
    _weather_state(hass)
    calls: list[ServiceCall] = []
    _mock_forecast_service(hass, calls, None)  # unavailable entities are missing from the response
    opts = {CONF_WEATHER_SOURCE: "entity", CONF_WEATHER_ENTITY: "weather.home"}
    provider = registry.acquire_weather(hass, opts)
    status = await provider.async_refresh(now())
    assert not status.ok and status.last_error == "unavailable"
    assert provider.series() is None

    hass.services.async_remove("weather", "get_forecasts")
    _mock_forecast_service(hass, calls, load_json("weather/forecast_rows.json")["forecast"])
    status = await provider.async_refresh(now(), force=True)
    assert status.ok
    series = provider.series()
    om = load_json("openmeteo/forecast.json")["hourly"]
    i_om = om["time"].index(series.start)
    assert series.ghi[0] == om["shortwave_radiation"][i_om + 1]  # Open-Meteo GHI replaces the estimate
    assert not series.ghi_estimated  # Open-Meteo covers every hour of the entity forecast

    reg = hass.data[DOMAIN]["providers"]
    om_key = reg.children[provider.key]
    registry.release(hass, provider.key)
    assert om_key not in reg.providers  # the radiation provider is released with it


async def test_entity_price_provider_reparses_on_change(hass: HomeAssistant, freezer: Any) -> None:
    await hass.config.async_set_time_zone("Europe/Stockholm")
    freezer.move_to("2026-11-14T12:00:00+01:00")
    attrs = load_json("price/template_price_list.json")
    hass.states.async_set("sensor.price_list", "192", attrs)
    opts = {CONF_PRICE_SOURCE: "entity", CONF_PRICE_ENTITY: "sensor.price_list", CONF_PRICE_KIND: "total"}
    provider = registry.acquire_price(hass, opts, "primary")
    assert provider.key.startswith("entity:sensor.price_list:")
    status = await provider.async_refresh(now())
    assert status.ok
    points, kind = provider.points()
    assert kind == "total" and points[0].value == attrs["prices"][44]["total"]

    changes: list[int] = []
    provider.add_listener(lambda: changes.append(1))
    attrs = load_json("price/template_price_list.json")
    attrs["prices"][50]["total"] = 9.0
    hass.states.async_set("sensor.price_list", "192", attrs)
    await hass.async_block_till_done()
    assert changes == [1]
    assert 9.0 in [p.value for p in provider.points()[0]]

    hass.states.async_set("sensor.price_list", "unavailable", {})
    await hass.async_block_till_done()
    assert not provider.status.ok
    assert len(provider.points()[0]) == len(points)  # last good list kept

    state = provider.as_dict()
    registry.release(hass, provider.key)
    again = registry.acquire_price(hass, opts, "primary")
    assert again.as_dict() == state


async def test_ha_nordpool_service_adapter(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(cet(TODAY, 10))
    opts = {CONF_PRICE_SOURCE: "ha_nordpool", CONF_NORDPOOL_ENTRY: "abc", CONF_NORDPOOL_AREA: "SE3"}
    provider = registry.acquire_price(hass, opts, "primary")
    status = await provider.async_refresh(now())
    assert not status.ok and status.last_error.startswith("service:")  # core nordpool not set up

    calls: list[ServiceCall] = []

    async def handler(call: ServiceCall) -> dict[str, Any]:
        calls.append(call)
        return load_json("price/core_nordpool_service.json")

    hass.services.async_register(
        "nordpool", "get_prices_for_date", handler, supports_response=SupportsResponse.ONLY
    )
    status = await provider.async_refresh(now(), force=True)
    assert status.ok
    assert calls[0].data == {"config_entry": "abc", "date": "2026-11-14", "areas": ["SE3"]}
    points, kind = provider.points()
    assert kind == "spot" and len(points) == 96
    assert points[0].value == pytest.approx(
        load_json("price/core_nordpool_service.json")["SE3"][0]["price"] / 1000
    )


async def test_chain_uses_fallback_when_primary_fails(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    await hass.config.async_set_time_zone("Europe/Stockholm")
    freezer.move_to("2026-11-14T12:00:00+01:00")
    mock_day(aioclient_mock, TODAY, status=503)
    hass.states.async_set("sensor.price_list", "192", load_json("price/template_price_list.json"))
    opts = {
        **NP_OPTS,
        CONF_FALLBACK_SOURCE: "entity",
        CONF_FALLBACK_ENTITY: "sensor.price_list",
        CONF_FALLBACK_KIND: "total",
    }
    chain = PriceChain(
        registry.acquire_price(hass, opts, "primary"), registry.acquire_price(hass, opts, "fallback")
    )
    await chain.async_refresh(now())
    status = chain.status
    assert not status["primary"].ok and status["fallback"].ok
    primary, kind, fallback, fb_kind = chain.raw()
    assert (primary, kind, fb_kind) == ([], "spot", "total")
    assert fallback

    series = build_series(primary, fallback, kind, fb_kind, price_model_from_options(opts), "Europe/Stockholm",
                          now(), PriceHistory(), 36, "SEK", lambda ts: True)  # fmt: skip
    assert series.source[0] == "fallback"
    assert series.known_until == int(datetime(2026, 11, 16, tzinfo=ZoneInfo("Europe/Stockholm")).timestamp())
    assert chain.forecast() == ([], "total")


async def test_chain_skips_fallback_while_primary_is_healthy(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer: Any
) -> None:
    freezer.move_to(cet(TODAY, 13))
    mock_day(aioclient_mock, TODAY, json=dayahead(TODAY))
    mock_day(aioclient_mock, TOMORROW, json=dayahead(TOMORROW))
    hass.states.async_set("sensor.price_list", "0", {})
    opts = {**NP_OPTS, CONF_FALLBACK_SOURCE: "entity", CONF_FALLBACK_ENTITY: "sensor.price_list"}
    fallback = registry.acquire_price(hass, opts, "fallback")
    chain = PriceChain(registry.acquire_price(hass, opts, "primary"), fallback)
    await chain.async_refresh(now())
    assert fallback.status.last_attempt is None  # 35 h known: no fallback refresh

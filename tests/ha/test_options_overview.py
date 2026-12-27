"""v0.4.7 options overview: the status line on the top menu, the overview of what is live, shadow and missing
(en, sv), its links to the steps that fix each item, and the plain-words texts for each part."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.heatpump_planner.const import (
    CONF_HEATER_CAP_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_OUTPUT_ENTITY,
    CONF_LOWER_ENTITIES,
    CONF_TARIFF_ENABLED,
)
from custom_components.heatpump_planner.core.types import Health, Mode
from custom_components.heatpump_planner.options_overview import OPTIONS_MENU, overview

from .flow_helpers import configure
from .runtime_helpers import advance, prepare, setup_entry

PATHS = {"sensors": "Pump › Temperatures", "heat_pump": "Pump › Signals", "lower_zone": "Floor",
         "power_tariff": "Price › Tariff"}  # fmt: skip


def _facts(**kw: Any) -> dict[str, Any]:
    base = {"options": {}, "mode": Mode.SHADOW, "trust": "medium", "authority": 2, "max_authority": 5,
            "heater": None, "lower": None, "hw": None, "hw_switch": True, "health": {}}  # fmt: skip
    return {**base, **kw}


@pytest.fixture
async def running(hass: HomeAssistant, freezer: Any, aioclient_mock: AiohttpClientMocker) -> Any:
    await prepare(hass, freezer, aioclient_mock)
    entry = await setup_entry(hass)
    await advance(hass, freezer, 61)  # first tick
    yield entry
    await hass.config_entries.async_unload(entry.entry_id)


async def test_top_menu_status_and_overview_links(hass: HomeAssistant, running: Any) -> None:
    result = await hass.config_entries.options.async_init(running.entry_id)
    assert result["type"] == FlowResultType.MENU and list(result["menu_options"]) == list(OPTIONS_MENU)
    summary = result["description_placeholders"]["summary"]
    assert summary.startswith("shadow; ") and "to look at in the overview" in summary
    result = await configure(hass, result["flow_id"], {"next_step_id": "overview"}, "options")
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "overview"
    text = result["description_placeholders"]["overview"]
    assert "**Planner:** shadow, it plans and shows what it would write, but writes nothing." in text
    path = "Heat pump, sensors and outputs › Heat pump signals"
    assert "- Measured supply temperature: the capacity fit sees" in text and f"→ *{path}*" in text
    assert "- Compressor frequency: sharpens the capacity fit and the live headroom" in text
    assert "- Electric heater output: not set up" in text and "Floor loop states" not in text  # no lower zone
    assert list(result["menu_options"]) == ["heat_pump", "init"]
    result = await configure(hass, result["flow_id"], {"next_step_id": "heat_pump"}, "options")
    assert result["type"] == FlowResultType.FORM and result["step_id"] == "heat_pump"


async def test_overview_in_swedish(hass: HomeAssistant, running: Any) -> None:
    hass.config.language = "sv"
    result = await hass.config_entries.options.async_init(running.entry_id)
    assert result["description_placeholders"]["summary"].startswith("skugga; ")
    result = await configure(hass, result["flow_id"], {"next_step_id": "overview"}, "options")
    text = result["description_placeholders"]["overview"]
    assert "**Planeraren:** skugga" in text and "Kompressorfrekvens" in text
    assert "→ *Värmepump, givare och utgångar › Värmepumpens signaler*" in text


async def test_group_menus_lead_back(hass: HomeAssistant, running: Any) -> None:
    result = await hass.config_entries.options.async_init(running.entry_id)
    result = await configure(hass, result["flow_id"], {"next_step_id": "group_advanced"}, "options")
    assert list(result["menu_options"]) == ["learning", "safety", "advanced", "init"]
    result = await configure(hass, result["flow_id"], {"next_step_id": "init"}, "options")
    assert result["type"] == FlowResultType.MENU and result["step_id"] == "init"


def test_not_running() -> None:
    text, summary, steps = overview("en", _facts(mode=None, trust=None), PATHS)
    assert text.startswith("**Planner:** not running") and "**Model:**" not in text
    assert summary.startswith("not running") and steps == []


def test_parts_in_plain_words() -> None:
    opts = {CONF_HEATER_CAP_ENTITY: "number.heater_max", CONF_LOWER_ENTITIES: ["sensor.floor"],
            CONF_HW_OUTPUT_ENTITY: "switch.hw", CONF_TARIFF_ENABLED: True}  # fmt: skip
    text, _, _ = overview("en", _facts(options=opts, mode=Mode.LIVE, heater=Mode.SHADOW, hw=Mode.LIVE), PATHS)
    assert "**Planner:** live, it writes the heat-curve offset." in text
    assert "**Model:** trust medium, 2 of at most 5 offset steps around the curve." in text
    assert "- Electric heater output: shadow (shows, does not write)" in text
    assert "- Floor heating / lower zone: sensors only, no setpoint output" in text
    assert "- Hot-water pre-charge: live" in text and "- Power tariff: on" in text
    assert "- Heartbeat lease: off" in text
    off, _, _ = overview("en", _facts(options=opts, mode=Mode.LIVE, hw=Mode.LIVE, hw_switch=False), PATHS)
    assert "- Hot-water pre-charge: set up, its switch is off" in off


def test_hot_water_control_states() -> None:
    """v0.4.8: the hot-water part follows the hot-water control select (and the planner mode for live); without
    a boost output it says that live needs one and where to set it."""
    out = {CONF_HW_ACTIVE_ENTITY: "binary_sensor.hw", CONF_HW_OUTPUT_ENTITY: "switch.hw"}
    paths = {**PATHS, "hot_water": "Hot water"}

    def part(lang: str = "en", **kw: Any) -> str:
        text, _, _ = overview(lang, _facts(**kw), paths)
        return next(
            line for line in text.splitlines() if line.startswith("- Hot-water") or "Varmvatten" in line
        )

    assert part(options={}) == "- Hot-water pre-charge: not set up"
    assert part(options=out, hw=Mode.OFF) == "- Hot-water pre-charge: off"
    assert (
        part(options=out, hw=Mode.SHADOW, mode=Mode.LIVE)
        == "- Hot-water pre-charge: shadow (shows, does not write)"
    )
    assert part(options=out, hw=Mode.LIVE, mode=Mode.LIVE) == "- Hot-water pre-charge: live"
    assert part(options=out, hw=Mode.LIVE, mode=Mode.SHADOW).endswith("shadow (shows, does not write)")
    learn_only = {CONF_HW_ACTIVE_ENTITY: "binary_sensor.hw"}
    text, summary, steps = overview("en", _facts(options=learn_only, hw=Mode.SHADOW), paths)
    assert 'live needs a boost output: set "Boost control" in *Hot water*' in text
    assert steps == [] and "nothing to look at" in summary  # shadow without an output is a valid setup
    assert part(options=learn_only, hw=Mode.OFF) == "- Hot-water pre-charge: off"
    sv = part("sv", options=learn_only, hw=Mode.SHADOW)
    assert sv.startswith("- Varmvattenförladdning: skugga") and '"Styrning av höjning" i *Hot water*' in sv


def test_missing_and_problem_inputs_link_to_their_steps() -> None:
    health = {"supply_measured": str(Health.NOT_CONFIGURED), "freq": str(Health.OK), "loops": "not_configured",
              "outdoor": "stale", "output": "missing", "meter": "implausible", "power": "not_configured"}  # fmt: skip
    text, summary, steps = overview("en", _facts(health=health), PATHS)
    assert "- Measured supply temperature: the capacity fit" in text and "→ *Pump › Signals*" in text
    assert "- Floor loop states: the floor fit then measures when the loops are open → *Floor*" in text
    assert "- Outdoor temperature: no recent value → *Pump › Temperatures*" in text
    assert "- Offset output: unavailable → *reconfigure the integration*" in text
    assert "- Power meter: implausible value → *Price › Tariff*" in text
    assert "Heat-pump power" not in text  # an optional input that is not set is no problem
    assert summary == "shadow; 5 item(s) to look at in the overview"
    assert steps == ["sensors", "heat_pump", "power_tariff", "lower_zone"]
    clean, summary, steps = overview("en", _facts(health={"outdoor": "ok", "freq": "ok"}), PATHS)
    assert "Every input the planner can use is set and reporting." in clean
    assert summary == "shadow; nothing to look at" and steps == []

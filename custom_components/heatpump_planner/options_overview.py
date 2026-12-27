"""v0.4.7 options overview: what the planner does now and what its setup lacks, in plain words (en, sv), each
open item with the options step that sets it. Built from the entry's options and, while the entry runs, its
coordinator (the input health of its last tick); no I/O beyond HA's cached translations."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import (
    CONF_HW_OUTPUT_ENTITY,
    CONF_LEASE_ENABLED,
    CONF_LOWER_SETPOINT_ENTITIES,
    CONF_TARIFF_ENABLED,
    DOMAIN,
    SETTING_HW_BOOST_ENABLED,
    SETTING_MAX_AUTHORITY,
    heater_configured,
    hw_control_configured,
    lower_configured,
)
from .core.trust import authority
from .core.types import Health, Mode
from .inputs import input_hints
from .lower_ha import effective_mode

# the options menu: groups of steps (no step renamed); a step without a group sits in the top menu
OPTIONS_GROUPS: dict[str, tuple[str, ...]] = {
    "group_comfort": ("comfort_advanced", "indoor_sensors"),
    "group_price": ("price", "price_model", "price_fallback", "power_tariff"),
    "group_pump": ("outputs", "sensors", "heat_pump", "weather"),
    "group_advanced": ("learning", "safety", "advanced"),
}
OPTIONS_MENU = ("overview", "group_comfort", "group_price", "group_pump", "heater", "lower_zone", "hot_water",
                "group_advanced")  # fmt: skip
# an input -> the options step that sets it (the output itself is set by reconfiguring the entry)
INPUT_STEP: dict[str, str] = {
    "indoor": "sensors", "outdoor": "sensors", "supply": "sensors", "power": "heat_pump",
    "compressor": "heat_pump", "aux": "heat_pump", "dm": "heat_pump", "max_freq": "heat_pump", "freq": "heat_pump",
    "hw_temp": "heat_pump", "supply_measured": "heat_pump", "adjacent": "heat_pump", "meter": "power_tariff",
    "lower": "lower_zone", "loops": "lower_zone",
}  # fmt: skip
FIX_STEPS = ("sensors", "heat_pump", "power_tariff", "lower_zone")  # the overview menu's links, in this order

_TEXT: dict[str, dict[str, Any]] = {
    "en": {
        "planner": "**Planner:** {state}.",
        "mode": {
            Mode.LIVE: "live, it writes the heat-curve offset",
            Mode.SHADOW: "shadow, it plans and shows what it would write, but writes nothing",
            Mode.OFF: "off, it neither plans nor writes",
            None: "not running (the entry is starting or failed to start)",
        },
        "model": "**Model:** trust {trust}, {authority} of at most {max_authority} offset steps around the curve.",
        "trust": {"none": "none (learning)", "low": "low", "medium": "medium", "high": "high"},
        "parts": "**Parts:**",
        "part": "- {name}: {state}",
        "names": {
            "heater": "Electric heater output",
            "lower": "Floor heating / lower zone",
            "hw": "Hot-water pre-charge",
            "tariff": "Power tariff",
            "lease": "Heartbeat lease",
        },
        "states": {
            Mode.LIVE: "live",
            Mode.SHADOW: "shadow (shows, does not write)",
            Mode.OFF: "off",
            "unset": "not set up",
            "on": "on",
            "off": "off",
            "no_output": "sensors only, no setpoint output",
            "switch_off": "set up, its switch is off",
            "hw_no_output": 'shadow (shows, does not switch); live needs a boost output: set "Boost control" in '
            "*{path}*",
        },
        "missing": "**Optional inputs not set** (the planner works without them; each sharpens a nightly fit):",
        "problems": "**Inputs with problems:**",
        "item": "- {name}: {why} → *{path}*",
        "inputs": {
            "supply_measured": (
                "Measured supply temperature",
                "the capacity fit sees where the pump stops reaching the curve only in a measured supply",
            ),
            "freq": ("Compressor frequency", "sharpens the capacity fit and the live headroom"),
            "loops": ("Floor loop states", "the floor fit then measures when the loops are open"),
            "indoor": ("Indoor temperature", ""),
            "outdoor": ("Outdoor temperature", ""),
            "supply": ("Supply temperature", ""),
            "output": ("Offset output", ""),
            "power": ("Heat-pump power", ""),
            "compressor": ("Compressor power", ""),
            "aux": ("Heater power", ""),
            "dm": ("Degree minutes", ""),
            "max_freq": ("Max compressor frequency", ""),
            "hw_temp": ("Hot-water temperature", ""),
            "meter": ("Power meter", ""),
            "adjacent": ("Adjacent zone temperature", ""),
            "lower": ("Lower-zone room temperature", ""),
        },
        "health": {
            Health.STALE: "no recent value",
            Health.MISSING: "unavailable",
            Health.IMPLAUSIBLE: "implausible value",
        },
        "reconfigure": "reconfigure the integration",
        "none_missing": "Every input the planner can use is set and reporting.",
        "summary": {"ok": "nothing to look at", "items": "{n} item(s) to look at in the overview"},
    },
    "sv": {
        "planner": "**Planeraren:** {state}.",
        "mode": {
            Mode.LIVE: "live, den skriver värmekurvans förskjutning",
            Mode.SHADOW: "skugga, den planerar och visar vad den skulle skriva, men skriver inget",
            Mode.OFF: "av, den varken planerar eller skriver",
            None: "körs inte (posten startar eller kunde inte starta)",
        },
        "model": "**Modell:** förtroende {trust}, {authority} av högst {max_authority} förskjutningssteg runt "
        "kurvan.",
        "trust": {"none": "inget (lär sig)", "low": "lågt", "medium": "medel", "high": "högt"},
        "parts": "**Delar:**",
        "part": "- {name}: {state}",
        "names": {
            "heater": "Elpatronens utgång",
            "lower": "Golvvärme / undre zon",
            "hw": "Varmvattenförladdning",
            "tariff": "Effektavgift",
            "lease": "Hjärtslagslån",
        },
        "states": {
            Mode.LIVE: "live",
            Mode.SHADOW: "skugga (visar, skriver inte)",
            Mode.OFF: "av",
            "unset": "inte inställd",
            "on": "på",
            "off": "av",
            "no_output": "bara givare, ingen börvärdesutgång",
            "switch_off": "inställd, dess brytare är av",
            "hw_no_output": 'skugga (visar, kopplar inte); live kräver en utgång för höjningen: välj "Styrning av '
            'höjning" i *{path}*',
        },
        "missing": "**Valfria ingångar som saknas** (planeraren klarar sig utan dem; var och en skärper en "
        "nattlig anpassning):",
        "problems": "**Ingångar med problem:**",
        "item": "- {name}: {why} → *{path}*",
        "inputs": {
            "supply_measured": (
                "Uppmätt framledningstemperatur",
                "kapacitetsanpassningen ser var pumpen slutar nå kurvan bara i en uppmätt framledning",
            ),
            "freq": ("Kompressorfrekvens", "skärper kapacitetsanpassningen och den aktuella marginalen"),
            "loops": ("Golvslingornas lägen", "golvmodellen mäter då när slingorna är öppna"),
            "indoor": ("Innetemperatur", ""),
            "outdoor": ("Utetemperatur", ""),
            "supply": ("Framledningstemperatur", ""),
            "output": ("Förskjutningens utgång", ""),
            "power": ("Värmepumpens effekt", ""),
            "compressor": ("Kompressorns effekt", ""),
            "aux": ("Elpatronens effekt", ""),
            "dm": ("Gradminuter", ""),
            "max_freq": ("Högsta kompressorfrekvens", ""),
            "hw_temp": ("Varmvattentemperatur", ""),
            "meter": ("Effektmätare", ""),
            "adjacent": ("Intilliggande zons temperatur", ""),
            "lower": ("Undre zonens rumstemperatur", ""),
        },
        "health": {
            Health.STALE: "inget färskt värde",
            Health.MISSING: "otillgänglig",
            Health.IMPLAUSIBLE: "orimligt värde",
        },
        "reconfigure": "konfigurera om integrationen",
        "none_missing": "Alla ingångar som planeraren kan använda är inställda och rapporterar.",
        "summary": {"ok": "inget att titta på", "items": "{n} sak(er) att titta på i översikten"},
    },
}


def _lang(language: str | None) -> str:
    return "sv" if (language or "").lower().startswith("sv") else "en"


async def async_step_labels(hass: HomeAssistant) -> dict[str, str]:
    """The menu path of each options step in the user's language: "Group › Step", or "Step" in the top menu."""
    tr = await async_get_translations(hass, hass.config.language, "options", {DOMAIN})
    prefix = f"component.{DOMAIN}.options.step"

    def label(menu: str, step: str) -> str:
        return tr.get(f"{prefix}.{menu}.menu_options.{step}") or step

    out = {step: label("init", step) for step in OPTIONS_MENU}
    for group, steps in OPTIONS_GROUPS.items():
        for step in steps:
            out[step] = f"{label('init', group)} › {label(group, step)}"
    return out


def facts(entry: ConfigEntry, options: Mapping[str, Any]) -> dict[str, Any]:
    """The overview's inputs from the running entry (empty parts while it is not running)."""
    rt = getattr(entry, "runtime_data", None)
    c = getattr(rt, "coordinator", None)
    out: dict[str, Any] = {"options": options, "mode": None, "trust": None, "authority": None,
                           "max_authority": None, "heater": None, "lower": None, "hw": None, "hw_switch": True,
                           "health": {}}  # fmt: skip
    if c is None:
        return out
    out["mode"] = c.mode
    settings = c.settings
    out["max_authority"] = int(settings.get(SETTING_MAX_AUTHORITY) or 0)
    model = getattr(c.data, "model", None) if c.data is not None else None
    if model is not None:
        out["trust"] = model.trust.name.lower()
        out["authority"] = authority(model.trust, out["max_authority"])
    out["heater"] = effective_mode(c.heater_mode, c.mode)
    out["lower"] = effective_mode(c.lower_mode, c.mode)
    out["hw"] = c.hw_mode  # v0.4.8 hot-water control select
    out["hw_switch"] = bool(settings.get(SETTING_HW_BOOST_ENABLED, True))
    health = getattr(c.data, "health", None) if c.data is not None else None  # as of the last tick
    out["health"] = {k: str(v) for k, v in (health or {}).items()}
    return out


def overview(
    language: str | None, f: Mapping[str, Any], paths: Mapping[str, str]
) -> tuple[str, str, list[str]]:
    """(the overview in markdown, a one-line summary for the top menu, the steps that fix its open items)."""
    t = _TEXT[_lang(language)]
    o = f["options"]
    lines = [t["planner"].format(state=t["mode"][f["mode"]])]
    if f["trust"] is not None:  # paragraphs apart: markdown joins adjacent lines
        lines += ["", t["model"].format(trust=t["trust"].get(f["trust"], f["trust"]), authority=f["authority"],
                                        max_authority=f["max_authority"])]  # fmt: skip
    states = t["states"]

    def mode_state(mode: Mode | None) -> str:
        return states[mode] if mode is not None else states["on"]

    def hw_state() -> str:
        """v0.4.8: the hot-water control select; live also needs the planner live and the boost switch on."""
        hw: Mode | None = f.get("hw")
        if not hw_control_configured(o):
            return states["unset"]
        if not o.get(CONF_HW_OUTPUT_ENTITY) and hw != Mode.OFF:
            return states["hw_no_output"].format(path=paths.get("hot_water", "hot_water"))
        if hw is None or hw == Mode.OFF:
            return mode_state(hw)
        if hw == Mode.LIVE and not f["hw_switch"]:
            return states["switch_off"]
        return mode_state(effective_mode(hw, f["mode"]) if f["mode"] is not None else hw)

    parts = {
        "heater": mode_state(f["heater"]) if heater_configured(o) else states["unset"],
        "lower": (
            states["unset"] if not lower_configured(o)
            else states["no_output"] if not o.get(CONF_LOWER_SETPOINT_ENTITIES)
            else mode_state(f["lower"])
        ),
        "hw": hw_state(),
        "tariff": states["on"] if o.get(CONF_TARIFF_ENABLED) else states["off"],
        "lease": states["on"] if o.get(CONF_LEASE_ENABLED) else states["off"],
    }  # fmt: skip
    lines += ["", t["parts"], *(t["part"].format(name=t["names"][k], state=v) for k, v in parts.items())]
    health: Mapping[str, str] = f["health"]
    steps: list[str] = []
    items = 0

    def item(key: str, why: str) -> str:
        step = INPUT_STEP.get(key)
        if step is not None and step not in steps:
            steps.append(step)
        name = t["inputs"].get(key, (key, ""))[0]
        return t["item"].format(name=name, why=why, path=paths.get(step, step) if step else t["reconfigure"])

    missing = [h["input"] for h in input_hints(health)]
    if missing:
        lines += ["", t["missing"], *(item(k, t["inputs"][k][1]) for k in missing)]
        items += len(missing)
    bad = [(k, v) for k, v in health.items() if v in (Health.STALE, Health.MISSING, Health.IMPLAUSIBLE)]
    if bad:
        lines += ["", t["problems"], *(item(k, t["health"][Health(v)]) for k, v in bad)]
        items += len(bad)
    if health and not items:
        lines += ["", t["none_missing"]]
    summary = t["mode"][f["mode"]].split(",")[0]
    summary += "; " + (t["summary"]["items"].format(n=items) if items else t["summary"]["ok"])
    return "\n".join(lines), summary, [s for s in FIX_STEPS if s in steps]

"""Translations: en and sv have the same keys and placeholders and cover every reason, status,
issue, exception, selector and service the code uses. Parsed from source, so no Home Assistant import."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from custom_components.heatpump_planner.core.types import Reason

PKG = Path(__file__).parents[2] / "custom_components" / "heatpump_planner"
EN = json.loads((PKG / "translations" / "en.json").read_text(encoding="utf-8"))
SV = json.loads((PKG / "translations" / "sv.json").read_text(encoding="utf-8"))
STATUS = ["off", "shadow_mpc", "shadow_rule", "live_mpc", "live_rule", "hold", "idle", "override", "lockout",
          "stalled"]  # fmt: skip
ISSUE_PLACEHOLDERS = {"output_unavailable": {"entity_id"}, "output_write_failed": {"variant"},
                      "external_writer": {"entity_id"}, "weather_unavailable": {"detail"},
                      "price_source_error": {"detail"},
                      "model_rejected": {"reasons"}, "config_entity_missing": {"entity_id"}}  # fmt: skip


def _leaves(tree: Any, prefix: str = "") -> dict[str, str]:
    if isinstance(tree, dict):
        out: dict[str, str] = {}
        for key, value in tree.items():
            out.update(_leaves(value, f"{prefix}.{key}" if prefix else key))
        return out
    return {prefix: tree}


def _placeholders(text: str) -> set[str]:
    return set(re.findall(r"\{(\w+)\}", text))


def _module_constant(name: str, module: str) -> Any:
    tree = ast.parse((PKG / module).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", None) == name and node.value:
            return ast.literal_eval(node.value)
    raise KeyError(name)


def test_same_keys_and_placeholders() -> None:
    en, sv = _leaves(EN), _leaves(SV)
    assert set(en) == set(sv)
    for key, text in en.items():
        assert isinstance(text, str) and text.strip() == text and text, key
        assert _placeholders(text) == _placeholders(sv[key]), key


@pytest.mark.parametrize("tr", [EN, SV], ids=["en", "sv"])
def test_states_issues_and_exceptions(tr: dict[str, Any]) -> None:
    sensor = tr["entity"]["sensor"]
    assert set(sensor["reason"]["state"]) == {str(r) for r in Reason}
    assert set(sensor["status"]["state"]) == set(STATUS)
    assert set(tr["entity"]["select"]["mode"]["state"]) == {"off", "shadow", "live"}
    assert set(tr["entity"]["select"]["lower_control"]["state"]) == {"off", "shadow", "live"}
    assert set(tr["issues"]) == set(_module_constant("KEYS", "issues.py"))
    for key, issue in tr["issues"].items():
        assert issue["title"] and issue["description"]
        assert _placeholders(issue["description"]) == ISSUE_PLACEHOLDERS.get(key, set()), key
    raised = set(re.findall(r'_error\("(\w+)"', (PKG / "services.py").read_text(encoding="utf-8")))
    assert raised and raised <= set(tr["exceptions"])
    assert _placeholders(tr["exceptions"]["offset_out_of_range"]["message"]) == {"min", "max"}


@pytest.mark.parametrize("tr", [EN, SV], ids=["en", "sv"])
def test_selectors_and_services(tr: dict[str, Any]) -> None:
    source = (PKG / "flow_schemas.py").read_text(encoding="utf-8")
    used = set(re.findall(r'_select\([^()]*\),\s*"(\w+)"', source)) | set(
        re.findall(r'_select\(\w+, "(\w+)"', source)
    )
    assert used and used <= set(tr["selector"])
    assert {"pump_type", "supply_kind", "price_kind", "price_unit", "om_model", "radiation_source", "tariff_preset",
            "lease_kind", "fallback_source"} <= set(tr["selector"])  # fmt: skip
    services = yaml.safe_load((PKG / "services.yaml").read_text(encoding="utf-8"))
    assert set(tr["services"]) == set(services)
    for name, spec in services.items():
        assert set(tr["services"][name]["fields"]) == set(spec.get("fields") or {}), name


V046_STEPS = ("outputs", "sensors", "indoor_sensors", "heat_pump", "price", "price_model", "price_fallback",
              "weather", "comfort_advanced", "power_tariff", "hot_water", "lower_zone", "heater", "learning", "safety",
              "advanced")  # fmt: skip


def test_config_steps_have_titles_and_menus() -> None:
    for scope in ("config", "options"):
        for step_id, step in EN[scope]["step"].items():
            assert step["title"], (scope, step_id)
            for section in step.get("sections", {}).values():
                assert section["name"] and section["data"]
    assert set(EN["config"]["step"]["price_source"]["menu_options"]) == {
        "price_nordpool", "price_ha_nordpool", "price_entity"}  # fmt: skip
    # v0.4.7: the options menu in groups; every step keeps its id and is reachable from one group
    menu = _module_constant("OPTIONS_MENU", "options_overview.py")
    groups = _module_constant("OPTIONS_GROUPS", "options_overview.py")
    steps = EN["options"]["step"]
    assert list(steps["init"]["menu_options"]) == list(menu)
    for group, members in groups.items():
        assert group in menu and list(steps[group]["menu_options"]) == [*members, "init"], group
    reachable = [s for s in menu if s not in groups and s != "overview"] + [
        s for m in groups.values() for s in m
    ]
    assert sorted(reachable) == sorted(V046_STEPS)  # the steps of v0.4.6, each once, ids unchanged
    assert set(steps["overview"]["menu_options"]) == {
        *_module_constant("FIX_STEPS", "options_overview.py"), "init"}  # fmt: skip

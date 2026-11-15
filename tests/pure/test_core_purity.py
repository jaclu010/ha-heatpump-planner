"""core/ must import only the stdlib, numpy and itself."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

CORE = Path(__file__).parents[2] / "custom_components" / "heatpump_planner" / "core"
ALLOWED_THIRD_PARTY = {"numpy"}


def _imports(path: Path) -> list[tuple[int, str]]:
    found = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"), filename=str(path))):
        if isinstance(node, ast.Import):
            found += [(node.lineno, alias.name) for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.append((node.lineno, node.module))
        elif isinstance(node, ast.ImportFrom) and node.level > 1:  # escapes core/, e.g. `from ..const`
            found.append((node.lineno, "." * node.level + (node.module or "")))
    return found


CORE_FILES = sorted(CORE.glob("*.py"))


def test_core_has_modules() -> None:
    assert {p.name for p in CORE_FILES} >= {"__init__.py", "types.py", "defaults.py", "timegrid.py"}


@pytest.mark.parametrize("path", CORE_FILES, ids=lambda p: p.name)
def test_no_homeassistant_or_outside_imports(path: Path) -> None:
    bad = []
    for lineno, module in _imports(path):
        top = module.split(".")[0]
        if top not in sys.stdlib_module_names and top not in ALLOWED_THIRD_PARTY:
            bad.append(f"{path.name}:{lineno} imports {module}")
    assert not bad, bad


def test_detects_violation(tmp_path: Path) -> None:
    bad = tmp_path / "bad.py"
    bad.write_text(
        "import numpy as np\nfrom homeassistant.core import HomeAssistant\nfrom ..const import DOMAIN\n"
    )
    assert [m for _, m in _imports(bad)] == ["numpy", "homeassistant.core", "..const"]

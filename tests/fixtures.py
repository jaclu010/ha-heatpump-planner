"""Helpers for the synthetic JSON fixtures in tests/fixtures/ (never real user data)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def fixture_path(name: str) -> Path:
    """Path of a fixture file, e.g. "nordpool/dayahead_se3.json"."""
    return FIXTURES_DIR / name


def load_text(name: str) -> str:
    """Raw fixture text."""
    return fixture_path(name).read_text(encoding="utf-8")


def load_json(name: str) -> Any:
    """Parsed JSON fixture; a fresh object on every call, so tests may mutate it."""
    return json.loads(load_text(name))

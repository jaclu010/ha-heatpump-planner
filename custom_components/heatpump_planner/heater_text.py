"""v0.4.6: a one-line explanation of the heater's max power (Swedish or English), for the heater-cap sensor."""

from __future__ import annotations

import math

from .core.types import Reason

_TEXT: dict[str, dict[str, str]] = {
    "en": {
        Reason.HEATER_CAP_FIXED: "Heater max {cap:.1f} kW (fixed daytime cap).",
        Reason.HEATER_CAP_PEAK: "Heater max {cap:.1f} kW (kept under the power peak).",
        Reason.HEATER_CAP_RELEASE: "Heater max {cap:.1f} kW (nominal power).",
        "uncapped": "Heater max {cap:.1f} kW (night, uncapped).",
        Reason.HEATER_CAP_EMERGENCY: "Heater max {cap:.1f} kW: released, indoor below the minimum temperature.",
        Reason.HEATER_CAP_REACTIVE: "Heater max {cap:.1f} kW: cut, the running interval would exceed the peak.",
    },
    "sv": {
        Reason.HEATER_CAP_FIXED: "Elpatron max {cap:.1f} kW (fast tak dagtid).",
        Reason.HEATER_CAP_PEAK: "Elpatron max {cap:.1f} kW (hålls under effekttoppen).",
        Reason.HEATER_CAP_RELEASE: "Elpatron max {cap:.1f} kW (nominell effekt).",
        "uncapped": "Elpatron max {cap:.1f} kW (natt, obegränsad).",
        Reason.HEATER_CAP_EMERGENCY: "Elpatron max {cap:.1f} kW: släppt, inomhus under lägsta temperatur.",
        Reason.HEATER_CAP_REACTIVE: "Elpatron max {cap:.1f} kW: sänkt, pågående intervall skulle överskrida toppen.",
    },
}


def explanation(language: str | None, reason: str | None, cap: float | None, uncapped: bool = False) -> str:
    """The text for the heater cap's `reason` at `cap` kW ("" without either)."""
    if reason is None or cap is None or not math.isfinite(cap):
        return ""
    text = _TEXT["sv" if (language or "").lower().startswith("sv") else "en"]
    key: str = "uncapped" if uncapped and reason == Reason.HEATER_CAP_RELEASE else reason
    template = text.get(key)
    return template.format(cap=float(cap)) if template else ""

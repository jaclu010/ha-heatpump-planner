"""Repair issues: one create/delete pair per key.

Every issue is not fixable, has id f"{entry_id}_{key}" and translation_key = key. Callers delete an issue as
soon as its condition clears; deleting an absent issue is a no-op.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

ERROR = ir.IssueSeverity.ERROR
WARNING = ir.IssueSeverity.WARNING

KEYS = (
    "output_unavailable",
    "output_write_failed",
    "external_writer",
    "write_budget_exhausted",
    "prices_unavailable",
    "price_source_error",
    "price_unit_guess",
    "grid_fee_mismatch",
    "weather_unavailable",
    "indoor_stale",
    "model_rejected",
    "unexplained_supply_shift",
    "outdoor_sun_bias",
    "hot_water_temp_stale",
    "planner_stalled",
    "config_entity_missing",
    "heater_fixed_no_tariff",
)


def issue_id(entry_id: str, key: str) -> str:
    """Issue id of `key` for one entry."""
    return f"{entry_id}_{key}"


@callback
def _create(
    hass: HomeAssistant, entry_id: str, key: str, severity: ir.IssueSeverity, **placeholders: str
) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id(entry_id, key),
        is_fixable=False,
        severity=severity,
        translation_key=key,
        translation_placeholders=placeholders or None,
    )


@callback
def _delete(hass: HomeAssistant, entry_id: str, key: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, issue_id(entry_id, key))


@callback
def delete_all(hass: HomeAssistant, entry_id: str) -> None:
    """Delete every issue of the entry (entry removal)."""
    for key in KEYS:
        _delete(hass, entry_id, key)


@callback
def create_output_unavailable(hass: HomeAssistant, entry_id: str, entity_id: str) -> None:
    """Output unavailable for more than 30 min while live."""
    _create(hass, entry_id, "output_unavailable", ERROR, entity_id=entity_id)


@callback
def delete_output_unavailable(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "output_unavailable")


@callback
def create_output_write_failed(hass: HomeAssistant, entry_id: str, variant: str) -> None:
    """3 consecutive service failures (`service_failed`) or read-back misses (`not_confirming`)."""
    _create(hass, entry_id, "output_write_failed", ERROR, variant=variant)


@callback
def delete_output_write_failed(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "output_write_failed")


@callback
def create_external_writer(
    hass: HomeAssistant, entry_id: str, entity_id: str, *, severe: bool = False
) -> None:
    """Conflict lockout active; `severe` (error) after an emergency write during the lockout."""
    _create(hass, entry_id, "external_writer", ERROR if severe else WARNING, entity_id=entity_id)


@callback
def delete_external_writer(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "external_writer")


@callback
def create_write_budget_exhausted(hass: HomeAssistant, entry_id: str) -> None:
    """Daily write budget reached."""
    _create(hass, entry_id, "write_budget_exhausted", WARNING)


@callback
def delete_write_budget_exhausted(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "write_budget_exhausted")


@callback
def create_prices_unavailable(hass: HomeAssistant, entry_id: str) -> None:
    """Known price horizon too short."""
    _create(hass, entry_id, "prices_unavailable", WARNING)


@callback
def delete_prices_unavailable(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "prices_unavailable")


# {detail} of price_source_error, composed in the HA language (Swedish, else English)
_PRICE_DETAIL = {
    "sv": {
        "primary": "Huvudkällan",
        "fallback": "Reservkällan",
        "failing": "{role} har inte fungerat på mer än 6 timmar. Senaste fel: {error}.",
        "diff": "Reservkällans pris minus huvudkällans är i median {diff} {unit}.",
        "double": "Det motsvarar nätavgiften, så nätavgiften räknas troligen två gånger eller saknas i den ena källan.",
        "unknown": "Priskällorna har problem.",
    },
    "en": {
        "primary": "The main source",
        "fallback": "The fallback source",
        "failing": "{role} has not worked for more than 6 hours. Last error: {error}.",
        "diff": "The fallback price minus the main price is {diff} {unit} (median).",
        "double": "That equals the grid fee, so the grid fee is probably counted twice or missing from one source.",
        "unknown": "The price sources have a problem.",
    },
}
_ERROR_MAX = 200


def price_source_detail(language: str | None, *, failing: tuple[str, str] | None = None,
                        diff: float | None = None, double_fee: bool = False, currency: str = "") -> str:  # fmt: skip
    """{detail} for price_source_error: the failing role and its last error, and/or the signed median difference
    (fallback − primary) with a hint when it equals the grid fee."""
    sv = (language or "").lower().startswith("sv")
    text = _PRICE_DETAIL["sv" if sv else "en"]
    parts: list[str] = []
    if failing is not None:
        role, error = failing
        error = error if len(error) <= _ERROR_MAX else error[: _ERROR_MAX - 1] + "…"
        parts.append(text["failing"].format(role=text.get(role, role), error=error.rstrip(".")))
    if diff is not None:
        number = f"{diff:+.3f}"
        if sv:
            number = number.replace(".", ",").replace("-", "−")
        parts.append(text["diff"].format(diff=number, unit=f"{currency}/kWh" if currency else "per kWh"))
        if double_fee:
            parts.append(text["double"])
    return " ".join(parts) or text["unknown"]


@callback
def create_price_source_error(hass: HomeAssistant, entry_id: str, detail: str) -> None:
    """Provider error for more than 6 h, or primary/fallback disagreement for 24 h; `detail` says which."""
    _create(hass, entry_id, "price_source_error", WARNING, detail=detail)


@callback
def delete_price_source_error(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "price_source_error")


@callback
def create_price_unit_guess(hass: HomeAssistant, entry_id: str) -> None:
    """/MWh assumed for the price entity."""
    _create(hass, entry_id, "price_unit_guess", WARNING)


@callback
def delete_price_unit_guess(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "price_unit_guess")


@callback
def create_grid_fee_mismatch(hass: HomeAssistant, entry_id: str) -> None:
    """Composed grid fee disagrees with grid_fee_entity."""
    _create(hass, entry_id, "grid_fee_mismatch", WARNING)


@callback
def delete_grid_fee_mismatch(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "grid_fee_mismatch")


@callback
def create_weather_unavailable(hass: HomeAssistant, entry_id: str, detail: str) -> None:
    """Weather persistence for more than 12 h, or Open-Meteo 400."""
    _create(hass, entry_id, "weather_unavailable", WARNING, detail=detail)


@callback
def delete_weather_unavailable(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "weather_unavailable")


@callback
def create_indoor_stale(hass: HomeAssistant, entry_id: str) -> None:
    """No fresh indoor sensor for 24 h."""
    _create(hass, entry_id, "indoor_stale", WARNING)


@callback
def delete_indoor_stale(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "indoor_stale")


@callback
def create_model_rejected(hass: HomeAssistant, entry_id: str, reasons: str) -> None:
    """3 consecutive nightly fits rejected."""
    _create(hass, entry_id, "model_rejected", WARNING, reasons=reasons)


@callback
def delete_model_rejected(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "model_rejected")


@callback
def create_unexplained_supply_shift(hass: HomeAssistant, entry_id: str) -> None:
    """Supply residual monitor."""
    _create(hass, entry_id, "unexplained_supply_shift", WARNING)


@callback
def delete_unexplained_supply_shift(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "unexplained_supply_shift")


@callback
def create_outdoor_sun_bias(hass: HomeAssistant, entry_id: str) -> None:
    """Outdoor sensor sun bias; a warning since HA has no info severity."""
    _create(hass, entry_id, "outdoor_sun_bias", WARNING)


@callback
def delete_outdoor_sun_bias(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "outdoor_sun_bias")


@callback
def create_hot_water_temp_stale(hass: HomeAssistant, entry_id: str) -> None:
    """Hot water enabled and its temperature stale."""
    _create(hass, entry_id, "hot_water_temp_stale", WARNING)


@callback
def delete_hot_water_temp_stale(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "hot_water_temp_stale")


@callback
def create_planner_stalled(hass: HomeAssistant, entry_id: str) -> None:
    """Watchdog: no completed tick for 40 min."""
    _create(hass, entry_id, "planner_stalled", ERROR)


@callback
def delete_planner_stalled(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "planner_stalled")


@callback
def create_config_entity_missing(hass: HomeAssistant, entry_id: str, entity_id: str) -> None:
    """A configured entity still missing 10 min after start."""
    _create(hass, entry_id, "config_entity_missing", ERROR, entity_id=entity_id)


@callback
def delete_config_entity_missing(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "config_entity_missing")


@callback
def create_heater_fixed_no_tariff(hass: HomeAssistant, entry_id: str) -> None:
    """v0.4.6: the fixed daytime heater cap is set, but without a power tariff there is no day group to apply it."""
    _create(hass, entry_id, "heater_fixed_no_tariff", WARNING)


@callback
def delete_heater_fixed_no_tariff(hass: HomeAssistant, entry_id: str) -> None:
    _delete(hass, entry_id, "heater_fixed_no_tariff")

"""Config-entry diagnostics; location, API key and lease topic redacted."""

from __future__ import annotations

import statistics
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_LAT_OVERRIDE, CONF_LEASE_TOPIC, CONF_LON_OVERRIDE, CONF_OM_API_KEY
from .core import serialize
from .runtime import HeatpumpPlannerConfigEntry
from .writer import now_ts

TO_REDACT = {"latitude", "longitude", CONF_LAT_OVERRIDE, CONF_LON_OVERRIDE, CONF_OM_API_KEY, CONF_LEASE_TOPIC}
_WRITES_S = 48 * 3600


def _provider(p: Any) -> dict[str, Any]:
    """Status plus a cache summary (counts, horizon, final flags, refetch counts); no raw caches."""
    cache = p.as_dict()
    summary: dict[str, Any] = {"key": p.key.split(":", 1)[0], "status": serialize.dump(p.status)}
    if days := cache.get("days"):
        summary["days"] = {
            day: {k: v.get(k) for k in ("final", "refetches", "fetched")}
            | {"entries": len(v.get("entries", []))}
            for day, v in days.items()
        }
    if "points" in cache:
        summary["points"] = len(cache["points"])
    if (series := cache.get("series")) is not None:
        summary["series"] = {"start": series.get("start"), "hours": len(series.get("t_out", []))}
    return summary


def _timing(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"p50_ms": None, "p95_ms": None}
    ordered = sorted(values)
    return {
        "p50_ms": statistics.median(ordered),
        "p95_ms": ordered[min(len(ordered) - 1, int(0.95 * len(ordered)))],
    }


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HeatpumpPlannerConfigEntry
) -> dict[str, Any]:
    """Everything needed to replay or debug a planner, without location or secrets."""
    rt = entry.runtime_data
    coord = rt.coordinator
    state = coord.data
    now = now_ts()
    writer = rt.writer.as_dict()
    writer["writes"] = [w for w in writer.get("writes", []) if w[0] > now - _WRITES_S]
    last_plan = coord.last_plan
    inp_summary = None
    if state is not None and state.plan is not None:
        inp_summary = {
            "t_in": state.t_in,
            "t_in_sigma": state.t_in_sigma,
            "comfort_now": list(state.comfort_now),
            "p_ref": state.p_ref,
            "price_now": state.price_now,
            "known_until": state.prices.known_until if state.prices else None,
            "warnings": list(state.warnings),
        }
    return serialize.dump(
        {
            "entry": {"data": dict(entry.data), "options": async_redact_data(dict(entry.options), TO_REDACT)},
            "mode": str(coord.mode),
            "tier": str(state.tier) if state else None,
            "status": state.status if state else None,
            "settings": dict(coord.settings),
            "override": coord.override,
            "plan": serialize.dump(last_plan) if last_plan else None,
            "plan_inputs": inp_summary,
            "records": serialize.dump(list(coord.records)),
            "providers": [_provider(p) for p in rt.providers],
            "model": serialize.dump(rt.learner.model),
            "fit_reports": list(rt.learner.reports),
            "regime_breaks": [list(b) for b in rt.learner.regime_breaks],
            "learner_issues": rt.learner.issues,
            "estimator": serialize.dump(rt.estimator.state),
            "writer": writer,
            "external": serialize.dump(rt.writer.external),
            "peaks": serialize.dump(rt.tariff.state) if rt.tariff.state else None,
            "base_profile": {
                "keys": len(rt.tariff.profile),
                "max_kw": max(rt.tariff.profile.values(), default=None),
            },
            "hot_water": {
                **rt.hw.as_dict(),
                "mode": str(coord.hw_mode),  # v0.4.8 hot-water control select
                "effective_mode": str(coord.hw_effective()),
                "blocks": serialize.dump(list(coord.hw_blocks)),
                "would_blocks": serialize.dump(list(coord.hw_would_blocks)),
                "would_boosts_24h": rt.hw.would_boosts_24h(now),
            },
            "savings": coord.savings,
            "forecast_err": coord.fc_err.to_dict(),
            "forecast_verify": {**coord.forecast_report(), "state": coord.fc_verify.to_dict()},  # v0.4.4
            "buffer": {"rows": len(rt.buf), "events": len(rt.buf.events().t)},
            "timing": _timing(list(coord.timing)),
            "settle": coord.settle_log.report(now),  # v0.4.5 anti-wobble
            "lower": {  # v0.4 lower zone; empty report without one
                "mode": str(coord.lower_mode),
                "report": {k: v for k, v in coord.lower_report.items() if k != "trajectory"},
                "slab": coord.slab.as_dict(),
                "writer": rt.lower_writer.as_dict() if rt.lower_writer is not None else None,
                "model": serialize.dump(rt.learner.model.lower) if rt.learner.model.lower else None,
            },
            "heater": {  # v0.4.2 heater max-power output; empty report without one
                "mode": str(coord.heater_mode),
                "report": dict(coord.heater_report),
                "writer": rt.heater_writer.as_dict() if rt.heater_writer is not None else None,
            },
        }
    )

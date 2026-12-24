"""Sensors: status, plan, comfort, prices, savings, model, tariff peaks, hot water, heartbeat."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    CONF_AUX_POWER_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_OUTPUT_ENTITY,
    CONF_NORDPOOL_CURRENCY,
    CONF_POWER_ENTITY,
    CONF_RADIATION_SOURCE,
    CONF_WEATHER_SOURCE,
    SETTING_MAX_AUTHORITY,
    heater_configured,
    lower_configured,
)
from .coordinator import PlannerCoordinator, PlannerState
from .core.tariff import free_cap, group_for
from .core.timegrid import zone
from .core.trust import authority
from .core.types import HOUR_S, SLOT_S, Mode, Reason, TariffGroup
from .entity import PlannerEntity
from .hotwater_ha import HW_PLAN_STATES
from .inputs import input_hints
from .runtime import HeatpumpPlannerConfigEntry

ATTRIBUTION = "Weather data by Open-Meteo.com"
STATUS_STATES = [
    "off",
    "shadow_mpc",
    "shadow_rule",
    "live_mpc",
    "live_rule",
    "hold",
    "idle",
    "override",
    "lockout",
    "stalled",
]
LAST_RECORDS = 8
LOWER_STATUS_KEYS = (
    "health", "identified", "trust", "fit", "fitted_at", "fit_reasons", "joint", "effective_mode", "reason", "guard_reason",
)  # fmt: skip

type Getter = Callable[[PlannerState, PlannerCoordinator], Any]


def _num(value: float | None, nd: int = 3) -> float | None:
    return None if value is None or not math.isfinite(value) else round(float(value), nd)


def _iso(ts: int | None) -> str | None:
    return dt_util.utc_from_timestamp(ts).isoformat() if ts else None


def _dt(ts: int | None) -> datetime | None:
    return dt_util.utc_from_timestamp(ts) if ts else None


def _slot(start: int, n: int, now: int) -> int | None:
    i = (now - now % SLOT_S - start) // SLOT_S
    return i if 0 <= i < n else None


# --- attribute builders ---------------------------------------------------------------------------------------


def _status_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    auth = s.plan.authority if s.plan else authority(s.model.trust, int(c.settings[SETTING_MAX_AUTHORITY]))
    records = list(c.records)[-LAST_RECORDS:]
    return {
        "tier": str(s.tier),
        "trust": s.model.trust.name.lower(),
        "authority": auth,
        "guard_reason": str(s.decision.reason) if s.decision else None,
        "would_write": s.would_write,
        "health": {k: str(v) for k, v in s.health.items()},
        # v0.4.7: the optional inputs not set, each with the options step that sets it
        "hints": input_hints(s.health),
        "last_records": [
            {
                "ts": _iso(r.ts),
                "mode": str(r.mode),
                "tier": str(r.tier),
                "requested": r.requested,
                "written": r.written,
                "current": r.current,
                "reason": str(r.reason),
                "guard_reason": str(r.guard_reason),
                "t_in": _num(r.t_in, 2),
                "price": _num(r.price, 4),
            }
            for r in reversed(records)
        ],
        "warnings": list(s.warnings),
        **({"lower": {k: s.lower.get(k) for k in LOWER_STATUS_KEYS}} if s.lower else {}),
        "forecast_error": _forecast_error(c),
    }


def _forecast_error(c: PlannerCoordinator) -> dict[str, Any]:
    """v0.4.4: outdoor forecast MAE / bias (forecast − measured, K) per lead over 7 days, the weather source and
    its last fetch."""
    rep = c.forecast_report()
    return {"source": rep["source"], "fetched_at": _iso(rep["fetched_at"]), **rep["leads"]}


def _lower_setpoint_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    lo = s.lower
    last = lo.get("last_write")
    return {
        "reason": lo.get("reason"),
        "explanation": lo.get("explanation"),
        "mode": lo.get("mode"),
        "effective_mode": lo.get("effective_mode"),
        "guard_reason": lo.get("guard_reason"),
        "would_write": lo.get("would_write"),
        "current": lo.get("current"),
        "target": _num(lo.get("target"), 2),
        "last_write": [_iso(last[0]), last[1]] if last else None,
        "hold_until": _iso(lo.get("hold_until")),
        "writes_24h": lo.get("writes_24h"),
        "joint": lo.get("joint"),
        "identified": lo.get("identified"),
        "trust": lo.get("trust"),
        "heat_kwh_24h": _num(lo.get("kwh_heat_24h"), 1),
        "plan": [{"start": _iso(a), "end": _iso(b), "setpoint": sp} for a, b, sp in lo.get("plan") or []],
    }


def _lower_temp_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    lo = s.lower
    sensors = {
        r.entity_id: {"value": r.value, "age": _num(r.age_s, 0), "health": str(r.health)}
        for r in (s.inputs.lower if s.inputs else ())
    }
    return {
        "sigma": _num(lo.get("sigma")),
        "slab": _num(lo.get("t_slab"), 2),
        "loop_opening": _num(lo.get("g"), 2),
        "sensors": sensors,
        "trajectory": [[_iso(t), _num(v, 2)] for t, v in lo.get("trajectory") or []],
    }


def _offset_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    p = s.plan
    blocks = p.blocks if p else ()
    change = next((b.start for b in blocks if b.offset != blocks[0].offset), None) if blocks else None
    return {
        "base_offset": blocks[0].base_offset if blocks else None,
        "neutral": _num(p.neutral_offset, 2) if p else None,
        "observed_offset": s.external.observed_offset,
        "next_change": _iso(change),
        "plan": [
            {
                "start": _iso(b.start),
                "offset": b.offset,
                "base": b.base_offset,
                "ts": _num(b.ts, 1),
                "t_in_end": _num(b.t_in_end, 2),
                "kwh": _num(b.e_kwh),
                "heater_kwh": _num(b.heater_kwh),
                "dm_end": _num(b.dm_end, 0),
                "price": _num(b.price, 4),
                "est": b.price_estimated,
                "target": _num(b.target, 2),
                "lower": _num(b.lower, 2),
                "quiet": b.quiet,
                "hw": b.hw,
                "reason": str(b.reason),
                # v0.4.4: the weather the step was simulated with (outdoor °C, GHI W/m², wind m/s)
                "t_out": _num(b.t_out, 1),
                "ghi": _num(b.ghi, 0),
                "wind": _num(b.wind, 1),
            }
            for b in blocks
        ],
        "trajectory": [[_iso(t), _num(v, 2)] for t, v in p.trajectory] if p else [],
        **_settle_attrs(s, c),
    }


def _settle_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    """v0.4.5 anti-wobble: the plan's settled pair and the episodes over 24 h."""
    st = s.plan.settle if s.plan else None
    return {
        "settle": {"held": st.held, "alternative": st.alternative if st.kept else st.current,
                   "gain": _num(st.gain, 3), "kind": st.kind} if st else None,
        **(c.settle_log.report(s.now) if c is not None else {}),
    }  # fmt: skip


def _indoor_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    est = {e.entity_id: e for e in s.estimator.sensors} if s.estimator else {}
    sensors = {}
    for r in s.inputs.indoor if s.inputs else ():
        e = est.get(r.entity_id or "")
        sensors[r.entity_id] = {
            "value": r.value,
            "age": _num(r.age_s, 0),
            "health": str(r.health),
            "q": _num(e.q) if e else None,
            "q_r": _num(e.q_r) if e else None,
        }
    return {
        "sigma": _num(s.t_in_sigma),
        "d": _num(s.estimator.d, 4) if s.estimator else None,
        "sensors": sensors,
    }


def _target_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    _, lower, upper, floor, quiet, night = s.comfort_now
    return {"lower": _num(lower, 2), "upper": _num(upper, 2), "floor": _num(floor, 2), "quiet": quiet,
            "night": night}  # fmt: skip


def _price_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    pr = s.prices
    i = _slot(pr.start, len(pr.total), s.now) if pr else None
    return {
        "spot": _num(pr.spot[i], 4) if pr and i is not None else None,
        "known_until": _iso(pr.known_until) if pr else None,
        "source": pr.source[i] if pr and i is not None else None,
        "p_ref": _num(s.p_ref, 4),
        "prices": [
            {
                "start": _iso(pr.start + k * SLOT_S),
                "total": _num(t, 4),
                "spot": _num(pr.spot[k], 4),
                "est": pr.estimated[k],
                "src": pr.source[k],
            }
            for k, t in enumerate(pr.total)
        ]
        if pr
        else [],
    }


def _expected_savings(s: PlannerState, c: PlannerCoordinator) -> float | None:
    return _num(s.plan.baseline_cost_24h - s.plan.expected_cost_24h, 2) if s.plan else None


def _expected_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    p = s.plan
    return {
        "expected_cost_24h": _num(p.expected_cost_24h, 2) if p else None,
        "baseline_cost_24h": _num(p.baseline_cost_24h, 2) if p else None,
        "comfort_cost": _num(p.comfort_cost, 2) if p else None,
        "heater_kwh": _num(p.heater_kwh, 2) if p else None,
    }


def _savings_attrs(scope: str) -> Getter:
    def attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
        sv = s.savings
        return {
            f"predicted_{scope}": _num(sv.get(f"predicted_{scope}"), 2),
            "kh_below_actual": _num(sv.get(f"kh_below_actual_{scope}"), 2),
            "kh_below_baseline": _num(sv.get(f"kh_below_baseline_{scope}"), 2),
            "estimate": True,
        }

    return attrs


def _econ(scope: str, key: str, nd: int = 2) -> Getter:
    def value(s: PlannerState, c: PlannerCoordinator) -> float | None:
        summary = s.economics.get(scope)
        return _num(summary.get(key), nd) if summary else None

    return value


def _econ_attrs(scope: str, history: bool = False) -> Getter:
    """Details of the economics summary `scope` ("today" / "month"); the cost sensors add the history."""

    def attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
        e = s.economics
        sm = e.get(scope) or {}
        sh = e.get(f"shares_{scope}") or {}
        out: dict[str, Any] = {
            "kwh": _num(sm.get("kwh"), 3),
            "cost": _num(sm.get("cost"), 2),
            "flat_cost": _num(sm.get("flat_cost"), 2),
            "gain": _num(sm.get("gain"), 2),
            "gain_pct": _num(sm.get("gain_pct"), 1),
            "heater_kwh": _num(sm.get("heater_kwh"), 3),
            "heater_cost": _num(sm.get("heater_cost"), 2),
            "heater_kwh_cheap": _num(sm.get("heater_kwh_cheap"), 3),
            "heater_kwh_mid": _num(sm.get("heater_kwh_mid"), 3),
            "heater_kwh_dear": _num(sm.get("heater_kwh_dear"), 3),
            "share_cheap_pct": _num(sh.get("cheap"), 1),
            "share_mid_pct": _num(sh.get("mid"), 1),
            "share_dear_pct": _num(sh.get("dear"), 1),
            "missing_h": _num(sm.get("missing_h"), 2),
            "heater_missing_h": _num(sm.get("heater_missing_h"), 2),
            "unpriced_kwh": _num(sm.get("unpriced_kwh"), 3),
            "planned_kwh": _num(sm.get("planned_kwh"), 3),
            "realized_kwh": _num(sm.get("realized_kwh"), 3),
            "planned_cost": _num(sm.get("planned_cost"), 2),
            "realized_cost": _num(sm.get("realized_cost"), 2),
        }
        if scope == "today":
            out["mean_price"] = _num(sm.get("mean_price"), 4)
        else:
            out["days"] = sm.get("days")
            out["peaks"] = [
                {
                    "group": p["group"], "start": _iso(p["start"]), "peak_kw": _num(p["peak_kw"]),
                    "pump_kw": _num(p["pump_kw"]), "pump_share_pct": _num(
                        p["share"] * 100 if p["share"] is not None else None, 1),
                }
                for p in e.get("peaks") or []
            ]  # fmt: skip
        if history:
            out["history"] = [
                {
                    "date": d.get("date"), "kwh": _num(d.get("kwh"), 2), "cost": _num(d.get("cost"), 2),
                    "flat_cost": _num(d.get("flat_cost"), 2), "gain": _num(d.get("gain"), 2),
                    "gain_pct": _num(d.get("gain_pct"), 1), "heater_kwh": _num(d.get("heater_kwh"), 2),
                    "heater_cost": _num(d.get("heater_cost"), 2), "mean_price": _num(d.get("mean_price"), 4),
                    "missing_h": _num(d.get("missing_h"), 2), "kwh_cheap": _num(d.get("kwh_cheap"), 2),
                    "kwh_mid": _num(d.get("kwh_mid"), 2), "kwh_dear": _num(d.get("kwh_dear"), 2),
                    "planned_kwh": _num(d.get("planned_kwh"), 2), "realized_kwh": _num(d.get("realized_kwh"), 2),
                }
                for d in e.get("days") or []
            ]  # fmt: skip
        return out

    return attrs


def _elec_fit(c: PlannerCoordinator) -> str | None:
    """v0.4.7: where the electric model comes from: `split` / `merged` (last night's fit, γ and η apart or one
    curvature), `joint` (the lower zone's radiator heat per K on the prior COP shape) or `prior`."""
    reports = c.rt.learner.reports
    if not reports:
        return None
    last = reports[-1]
    if (last.get("lower") or {}).get("kappa_used") is not None:
        return "joint"
    cand = last.get("elec_candidate") or {}
    return str(cand["model"]) if cand.get("model") and cand.get("rejected") is None else "prior"


def _model_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    m = s.model
    h, cu, el = m.house, m.curve, m.elec
    return {
        "trust": m.trust.name.lower(),
        "source": m.source,
        **{k: _num(getattr(h, k), 5) for k in ("a", "b", "c", "d", "w", "e")},
        "tau_h": _num(1.0 / (h.a + h.b), 1) if h.a + h.b > 0 else None,
        "curve": {
            "beta0": _num(cu.beta0, 2),
            "s": _num(cu.s),
            "g": _num(cu.g),
            "tau_f": _num(cu.tau_f_h, 1),
            "ts_min": _num(cu.ts_min, 1),
            "bias_tau_h": _num(cu.bias_tau_h, 1),
            "prior_only": cu.prior_only,
        },
        "elec": {
            "k_e": _num(el.k_e, 4),
            "u_cap_ref": _num(el.u_cap_ref, 2),
            "cap_factor": [_num(f, 2) for f in el.cap_factor],
            "eta": _num(el.eta),
            "p0": _num(el.p0),
            "gamma": _num(el.gamma, 4),
            "fit": _elec_fit(c),
        },
        "dm": {
            "enabled": m.dm.enabled,
            "heater_start": _num(m.dm.heater_start, 0),
            "heater_hyst": _num(m.dm.heater_hyst, 0),
        },
        "metrics": {
            k: (_num(v, 4) if isinstance(v, float) else v)
            for k, v in asdict(m.metrics).items()
            if k != "rejected"
        }
        if m.metrics
        else None,
        "fitted_at": _iso(m.fitted_at),
        "rejections": list(m.metrics.rejected) if m.metrics else [],
        "regime_breaks": [[_iso(ts), note, src] for ts, note, src in s.regime_breaks],
    }


def _hw_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    return {
        "blocks": [
            {"start": _iso(b.start), "end": _iso(b.end), "kwh": _num(b.kwh, 2), "locked": b.locked}
            for b in s.hw_blocks
        ],
        "last_boost": _iso(s.hw.get("last_boost_ts")),
        "skipped_reason": s.hw.get("skipped_reason"),
    }


def _last_write_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    reason = next((r.guard_reason for r in reversed(c.records) if r.written is not None), None)
    return {
        "value": s.last_write[1] if s.last_write else None,
        "reason": str(reason) if reason else None,
        "writes_24h": s.writes_24h,
    }


# --- descriptions ---------------------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PlannerSensorDescription(SensorEntityDescription):
    value: Getter
    attrs: Getter = lambda s, c: {}
    weather: bool = False  # derived from the weather forecast (carries the Open-Meteo attribution)
    currency: str | None = None  # "unit" (currency) or "per_kwh" (currency/kWh)


TEMP = {
    "native_unit_of_measurement": UnitOfTemperature.CELSIUS,
    "device_class": SensorDeviceClass.TEMPERATURE,
    "state_class": SensorStateClass.MEASUREMENT,
}
MONEY_TOTAL = {
    "currency": "unit",
    "device_class": SensorDeviceClass.MONETARY,
    "state_class": SensorStateClass.TOTAL,
}

SENSORS: tuple[PlannerSensorDescription, ...] = (
    PlannerSensorDescription(
        key="status",
        device_class=SensorDeviceClass.ENUM,
        options=STATUS_STATES,
        entity_category=EntityCategory.DIAGNOSTIC,  # v0.4.7: mode × tier and the input health (the reason says what)
        value=lambda s, c: s.status,
        attrs=_status_attrs,
    ),
    PlannerSensorDescription(
        key="requested_offset",
        state_class=SensorStateClass.MEASUREMENT,
        weather=True,
        value=lambda s, c: None if s.mode == Mode.OFF else s.record.requested,
        attrs=_offset_attrs,
    ),
    PlannerSensorDescription(
        key="reason",
        device_class=SensorDeviceClass.ENUM,
        options=[str(r) for r in Reason],
        weather=True,
        value=lambda s, c: str(s.record.reason),
        attrs=lambda s, c: {"explanation": s.record.explanation},
    ),
    PlannerSensorDescription(
        key="indoor_estimate",
        suggested_display_precision=1,
        **TEMP,
        value=lambda s, c: _num(s.t_in, 2),
        attrs=_indoor_attrs,
    ),
    PlannerSensorDescription(
        key="effective_target",
        suggested_display_precision=1,
        **TEMP,
        value=lambda s, c: _num(s.comfort_now[0], 2),
        attrs=_target_attrs,
    ),
    PlannerSensorDescription(
        key="price_now",
        currency="per_kwh",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        value=lambda s, c: _num(s.price_now, 4),
        attrs=_price_attrs,
    ),
    PlannerSensorDescription(
        key="expected_savings_24h",
        currency="unit",
        device_class=SensorDeviceClass.MONETARY,
        weather=True,
        suggested_display_precision=2,
        value=_expected_savings,
        attrs=_expected_attrs,
    ),
    PlannerSensorDescription(
        key="savings_today",
        suggested_display_precision=2,
        **MONEY_TOTAL,
        value=lambda s, c: _num(s.savings.get("today"), 2),
        attrs=_savings_attrs("today"),
    ),
    PlannerSensorDescription(
        key="savings_month",
        suggested_display_precision=2,
        **MONEY_TOTAL,
        value=lambda s, c: _num(s.savings.get("month"), 2),
        attrs=_savings_attrs("month"),
    ),
    PlannerSensorDescription(
        key="model_confidence",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s, c: _num(s.model.confidence * 100, 1),
        attrs=_model_attrs,
    ),
    PlannerSensorDescription(
        key="last_write",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s, c: _dt(s.last_write[0]) if s.last_write else None,
        attrs=_last_write_attrs,
    ),
    PlannerSensorDescription(
        key="heartbeat",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda s, c: _dt(s.heartbeat),
    ),
)

ENERGY_TOTAL = {
    "native_unit_of_measurement": UnitOfEnergy.KILO_WATT_HOUR,
    "device_class": SensorDeviceClass.ENERGY,
    "state_class": SensorStateClass.TOTAL,
}

# Economics (v0.3): created when the heat-pump power input is mapped. key -> (scope, value key, kind)
ECONOMICS_SENSORS: tuple[PlannerSensorDescription, ...] = tuple(
    PlannerSensorDescription(
        key=key,
        suggested_display_precision=2,
        **(MONEY_TOTAL if kind == "money" else ENERGY_TOTAL),
        value=_econ(scope, field),
        attrs=_econ_attrs(scope, history=key == "cost_today"),
    )
    for key, scope, field, kind in (
        ("cost_today", "today", "cost", "money"),
        ("cost_month", "month", "cost", "money"),
        ("shift_gain_today", "today", "gain", "money"),
        ("shift_gain_month", "month", "gain", "money"),
        ("pump_energy_today", "today", "kwh", "energy"),
        ("pump_energy_month", "month", "kwh", "energy"),
        ("heater_energy_today", "today", "heater_kwh", "energy"),
        ("heater_energy_month", "month", "heater_kwh", "energy"),
    )
)
DAILY_KEYS = frozenset({"savings_today"} | {d.key for d in ECONOMICS_SENSORS if d.key.endswith("_today")})
MONTHLY_KEYS = frozenset({"savings_month"} | {d.key for d in ECONOMICS_SENSORS if d.key.endswith("_month")})

# v0.4 lower zone: created when a lower zone is configured
LOWER_SENSORS: tuple[PlannerSensorDescription, ...] = (
    PlannerSensorDescription(
        key="lower_setpoint",
        suggested_display_precision=1,
        **TEMP,
        weather=True,
        value=lambda s, c: _num(s.lower.get("setpoint"), 2),
        attrs=_lower_setpoint_attrs,
    ),
    PlannerSensorDescription(
        key="lower_temperature",
        suggested_display_precision=1,
        **TEMP,
        value=lambda s, c: _num(s.lower.get("t_low"), 2),
        attrs=_lower_temp_attrs,
    ),
)


def _heater_cap_attrs(s: PlannerState, c: PlannerCoordinator) -> dict[str, Any]:
    h = s.heater
    last = h.get("last_write")
    band = h.get("heater_kwh_by_band") or [None, None, None]
    peak, free = h.get("peak_kw"), h.get("peak_uncapped_kw")
    live = h.get("live") or {}
    return {
        "reason": h.get("reason"),
        "mode": h.get("mode"),
        "effective_mode": h.get("effective_mode"),
        "guard_reason": h.get("guard_reason"),
        "would_write": h.get("would_write"),
        "current": h.get("current"),
        "nominal": h.get("nominal"),
        "threshold": _num(h.get("threshold"), 2),  # the current slot's group (v0.4.3; was the horizon's min)
        "thresholds_by_group": h.get("thresholds_by_group"),
        # v0.4.3 heater-cap policy: the tariff group now, the day allowance and what it is made of
        "group": h.get("group"),
        "uncapped": h.get("uncapped"),
        # v0.4.6: the fixed daytime cap (the snapped value; None = off) and why it is not applied, if so
        "fixed_kw": _num(h.get("fixed_kw"), 2),
        "fixed_inactive": h.get("fixed_inactive"),
        "explanation": h.get("explanation"),
        "allowance_kw": _num(h.get("allowance_kw"), 2),
        "house_kw": _num(h.get("house_kw"), 2),
        "day_peak_kw": _num(h.get("day_peak_kw"), 2),
        "live_allowance_kw": _num(live.get("allowance_kw"), 2),
        "live_house_kw": _num(live.get("house_kw"), 2),
        "allowance_plan": [
            {"start": _iso(a), "end": _iso(b), "allowance_kw": v} for a, b, v in h.get("allowance_plan") or []
        ],
        "projected_kw": _num(h.get("projected_kw"), 2),
        "last_write": [_iso(last[0]), last[1]] if last else None,
        "hold_until": _iso(h.get("hold_until")),
        "writes_24h": h.get("writes_24h"),
        # v0.4.4: the policy guard's state, and what live would have done (shadow)
        "guard_detail": h.get("guard_detail"),
        "would_writes_24h": h.get("would_writes_24h"),
        "shadow_cap": h.get("shadow_cap"),
        "peak_kw": _num(peak, 2),
        "peak_uncapped_kw": _num(free, 2),
        "peak_avoided_kw": _num(max(0.0, free - peak), 2) if peak is not None and free is not None else None,
        # v0.4.4: the heater energy the plan expects over the next 24 h (planned, not measured); the old keys
        # below carry the same values and are deprecated (removed in v0.4.5)
        "heater_kwh_planned_24h": _num(h.get("heater_kwh_24h"), 2),
        "heater_cost_planned_24h": _num(h.get("heater_cost_24h"), 2),
        "heater_kwh_planned_cheap": _num(band[0], 2),
        "heater_kwh_planned_mid": _num(band[1], 2),
        "heater_kwh_planned_dear": _num(band[2], 2),
        "heater_kwh_24h": _num(h.get("heater_kwh_24h"), 2),
        "heater_cost_24h": _num(h.get("heater_cost_24h"), 2),
        "heater_kwh_cheap": _num(band[0], 2),
        "heater_kwh_mid": _num(band[1], 2),
        "heater_kwh_dear": _num(band[2], 2),
        "planned_now": h.get("planned_now"),
        "plan": [{"start": _iso(a), "end": _iso(b), "cap_kw": cap} for a, b, cap in h.get("plan") or []],
    }


CAP_REASONS = [
    "heater_cap_peak",
    "heater_cap_release",
    "heater_cap_emergency",
    "heater_cap_reactive",
    "heater_cap_fixed",
]
HEATER_SENSORS: tuple[PlannerSensorDescription, ...] = (
    PlannerSensorDescription(
        key="heater_cap",
        native_unit_of_measurement=UnitOfPower.KILO_WATT,
        device_class=SensorDeviceClass.POWER,
        suggested_display_precision=1,
        value=lambda s, c: _num(s.heater.get("planned_cap"), 2),
        attrs=_heater_cap_attrs,
    ),
    PlannerSensorDescription(
        key="heater_cap_reason",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,  # v0.4.7
        options=CAP_REASONS,
        value=lambda s, c: s.heater.get("reason") if s.heater.get("reason") in CAP_REASONS else None,
        attrs=lambda s, c: {"guard_reason": s.heater.get("guard_reason")},
    ),
)

HOT_WATER_SENSOR = PlannerSensorDescription(
    key="next_hot_water_boost",
    device_class=SensorDeviceClass.TIMESTAMP,
    value=lambda s, c: _dt(s.hw_next.start) if s.hw_next else None,
    attrs=_hw_attrs,
)


def _hw_plan_state(s: PlannerState, c: PlannerCoordinator) -> str | None:
    """v0.4.7: what the shadow plan says (HW_PLAN_STATES), never unknown once reported: a boost is suggested
    (its time is `next_boost`), none beats the minimum gain, no time is possible (`excluded` says which rule),
    or the draw pattern is still being learned. v0.4.6 showed only the next boost's time, so unknown otherwise."""
    state = s.hw_report.get("plan_state")
    return str(state) if state in HW_PLAN_STATES else None


HOT_WATER_PLAN_SENSOR = PlannerSensorDescription(
    key="hot_water_plan",
    device_class=SensorDeviceClass.ENUM,
    options=list(HW_PLAN_STATES),
    value=_hw_plan_state,
    attrs=lambda s, c: dict(s.hw_report),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HeatpumpPlannerConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    rt = entry.runtime_data
    coordinator = rt.coordinator
    entities: list[SensorEntity] = [PlannerSensor(coordinator, desc) for desc in SENSORS]
    if rt.options.get(CONF_POWER_ENTITY):
        heater = bool(rt.options.get(CONF_AUX_POWER_ENTITY))  # without it the heater share is unknown, not 0
        entities += [
            PlannerSensor(coordinator, desc)
            for desc in ECONOMICS_SENSORS
            if heater or not desc.key.startswith("heater_energy")
        ]
    if rt.tariff.spec is not None:
        entities += [MonthPeakSensor(coordinator, g) for g in rt.tariff.spec.groups]
    if rt.options.get(CONF_HW_OUTPUT_ENTITY):
        entities.append(PlannerSensor(coordinator, HOT_WATER_SENSOR))
    if rt.options.get(CONF_HW_ACTIVE_ENTITY):
        entities.append(PlannerSensor(coordinator, HOT_WATER_PLAN_SENSOR))
    if lower_configured(rt.options):
        entities += [PlannerSensor(coordinator, desc) for desc in LOWER_SENSORS]
    if heater_configured(rt.options):
        entities += [PlannerSensor(coordinator, desc) for desc in HEATER_SENSORS]
    async_add_entities(entities)


def _uses_open_meteo(options: dict[str, Any]) -> bool:
    return options.get(CONF_WEATHER_SOURCE) != "entity" or options.get(CONF_RADIATION_SOURCE) == "open_meteo"


class PlannerSensor(PlannerEntity, SensorEntity):
    """A sensor reading one value (and its attributes) from PlannerState."""

    entity_description: PlannerSensorDescription
    _unrecorded_attributes = frozenset(
        {
            "health",
            "hints",
            "last_records",
            "plan",
            "trajectory",
            "prices",
            "blocks",
            "history",
            "peaks",
            "would_boost",
            "best_rejected",
            "pattern",
            "allowance_plan",
        }
    )

    def __init__(self, coordinator: PlannerCoordinator, description: PlannerSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        currency = coordinator.options.get(CONF_NORDPOOL_CURRENCY) or coordinator.hass.config.currency
        if description.currency == "unit":
            self._attr_native_unit_of_measurement = currency
        elif description.currency == "per_kwh":
            self._attr_native_unit_of_measurement = f"{currency}/kWh"
        if description.weather and _uses_open_meteo(coordinator.options):
            self._attr_attribution = ATTRIBUTION

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.coordinator.data, self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.entity_description.attrs(self.coordinator.data, self.coordinator)

    @property
    def last_reset(self) -> datetime | None:
        """Daily totals restart at local midnight, monthly ones on the 1st of the month."""
        key = self.entity_description.key
        if key not in DAILY_KEYS and key not in MONTHLY_KEYS:
            return None
        local = datetime.fromtimestamp(self.coordinator.data.now, zone(self.hass.config.time_zone))
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.replace(day=1) if key in MONTHLY_KEYS else start


class MonthPeakSensor(PlannerEntity, SensorEntity):
    """Free level of one tariff group this billing period (weighted kW)."""

    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"rejected"})

    def __init__(self, coordinator: PlannerCoordinator, group: TariffGroup) -> None:
        super().__init__(coordinator, f"month_peak_{group.name}")
        self._tariff_group = group

    @property
    def native_value(self) -> float | None:
        peaks = self.coordinator.data.peaks
        return _num(free_cap(peaks, self._tariff_group), 3) if peaks else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        s, name = self.coordinator.data, self._tariff_group.name
        spec, tz = self.coordinator.rt.tariff.spec, self.hass.config.time_zone
        planned = [
            self._tariff_group.weight * (b.e_kwh + b.heater_kwh) * HOUR_S / (b.end - b.start)
            for b in (s.plan.blocks if s.plan else ())
            if spec is not None and b.end > b.start and (g := group_for(b.start, tz, spec)) and g.name == name
        ]
        return {
            "peaks": [[_iso(ts), _num(kw)] for ts, kw in (s.peaks.peaks.get(name, ()) if s.peaks else ())],
            "rate": s.tariff_rates.get(name),
            "planned_peak": _num(max(planned), 3) if planned else None,
            "cap_used": _num(s.plan.caps.get(name), 3) if s.plan else None,
            "rejected": [[_iso(ts), _num(kw), why] for ts, kw, why in self.coordinator.rt.tariff.rejected],
        }

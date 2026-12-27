"""Config flow, options flow and reconfigure for Heat Pump Planner."""

from __future__ import annotations

import inspect
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

import probatio as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import HomeAssistant, callback

from . import flow_schemas as fs
from .autodetect import suggest_gain_hint, suggest_inputs, suggest_pump_type
from .const import (
    CONF_ADJACENT_ENTITY,
    CONF_BAND_BELOW,
    CONF_DESIGN_HEAT_KW,
    CONF_FALLBACK_SOURCE,
    CONF_HW_OUTPUT_ENTITY,
    CONF_INDOOR_ADJUST,
    CONF_INDOOR_ENTITIES,
    CONF_LOWER_ADJUST,
    CONF_LOWER_ENTITIES,
    CONF_NAME,
    CONF_NORDPOOL_AREA,
    CONF_NORDPOOL_CURRENCY,
    CONF_OFFSET_GAIN_HINT,
    CONF_OUTPUT_ENTITY,
    CONF_PRICE_SOURCE,
    CONF_PRIOR_TAU_H,
    CONF_PUMP_TYPE,
    CONF_VAT_PCT,
    CONF_WEATHER_SOURCE,
    DOMAIN,
    OPTION_DEFAULTS,
)
from .core import serialize
from .core.identify import default_priors
from .core.timegrid import zone
from .core.types import Mode
from .options_overview import OPTIONS_GROUPS, OPTIONS_MENU, async_step_labels, facts, overview
from .storage import PlannerStore

PRICE_STEPS = ("price_nordpool", "price_ha_nordpool", "price_entity")
WEATHER_STEPS = ("weather_open_meteo", "weather_entity")


class _SourceSteps:
    """Price and weather steps shared by the config and options flows; results go to `self._options`."""

    hass: HomeAssistant
    _options: dict[str, Any]
    _options_flow = False
    add_suggested_values_to_schema: Callable[..., vol.Schema]
    async_show_form: Callable[..., ConfigFlowResult]
    async_show_menu: Callable[..., ConfigFlowResult]

    def _init_sources(self) -> None:
        self._skip_shown: set[str] = set()

    async def _next(self, step_id: str) -> ConfigFlowResult:
        raise NotImplementedError

    def _form(self, step_id: str, schema: vol.Schema, suggested: Mapping[str, Any],
              errors: dict[str, str] | None = None, placeholders: Mapping[str, str] | None = None
              ) -> ConfigFlowResult:  # fmt: skip
        schema = fs.with_skip(schema, step_id in self._skip_shown)
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(schema, fs.nest(schema, suggested)),
            errors=errors or None,
            description_placeholders=placeholders,
        )

    async def _validated(self, step_id: str, schema: vol.Schema, user_input: dict[str, Any] | None,
                         check: Callable[[dict[str, Any]], Any], updates: Mapping[str, Any] | None = None,
                         placeholders: Mapping[str, str] | None = None, skippable: bool = True,
                         suggested: Mapping[str, Any] | None = None) -> ConfigFlowResult:  # fmt: skip
        """Show `schema` (pre-filled with `suggested`, then the options); on submit merge, run `check` (dict of
        errors, or an error key for `base`) unless the user ticked `skip_validation`, then continue with `_next`."""
        suggested = {**(suggested or {}), **self._options}
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**fs.merge(self._options, schema, user_input), **(updates or {})}
            result = None if user_input.get(fs.CONF_SKIP_VALIDATION) else check(data)
            if inspect.isawaitable(result):
                result = await result
            errors = {"base": result} if isinstance(result, str) else dict(result or {})
            if not errors:
                self._options = data
                return await self._next(step_id)
            if skippable and errors.get("base") in ("cannot_connect", "no_data"):
                self._skip_shown.add(step_id)
            suggested = data
        return self._form(step_id, schema, suggested, errors, placeholders)

    # --- prices -----------------------------------------------------------------------------------------------

    def _price_menu(self, step_id: str) -> ConfigFlowResult:
        steps = [s for s in PRICE_STEPS if s != "price_ha_nordpool" or fs.nordpool_entries(self.hass)]
        return self.async_show_menu(step_id=step_id, menu_options=steps)

    async def async_step_price_nordpool(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Built-in Nord Pool day-ahead prices for one area."""
        if user_input is not None and not user_input.get(CONF_NORDPOOL_CURRENCY):
            user_input = {
                **user_input,
                CONF_NORDPOOL_CURRENCY: fs.area_currency(user_input[CONF_NORDPOOL_AREA]),
            }
        return await self._validated(
            "price_nordpool", fs.nordpool_schema(), user_input,
            lambda o: fs.validate_nordpool(self.hass, o[CONF_NORDPOOL_AREA], o[CONF_NORDPOOL_CURRENCY]),
            updates={CONF_PRICE_SOURCE: "nordpool"}, suggested=fs.nordpool_suggestions(self.hass),
        )  # fmt: skip

    async def async_step_price_ha_nordpool(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Core Nord Pool integration as the primary source."""
        return await self._ha_nordpool("price_ha_nordpool", "primary", user_input)

    async def async_step_fallback_ha_nordpool(self, user_input: dict[str, Any] | None = None
                                              ) -> ConfigFlowResult:  # fmt: skip
        """Core Nord Pool integration as the fallback source."""
        return await self._ha_nordpool("fallback_ha_nordpool", "fallback", user_input)

    async def _ha_nordpool(
        self, step_id: str, role: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        *_, entry_key, area_key = fs.ROLE_KEYS[role]
        updates: dict[str, Any] = {CONF_PRICE_SOURCE: "ha_nordpool"} if role == "primary" else {}
        if user_input is not None:
            entry = self.hass.config_entries.async_get_entry(user_input[entry_key])
            currency = entry.data.get("currency") if entry else None
            if currency and (role == "primary" or not self._options.get(CONF_NORDPOOL_CURRENCY)):
                updates[CONF_NORDPOOL_CURRENCY] = currency
        return await self._validated(
            step_id, fs.ha_nordpool_schema(self.hass, role), user_input,
            lambda o: fs.validate_ha_nordpool(self.hass, o[entry_key], o[area_key]), updates=updates,
        )  # fmt: skip

    async def async_step_price_entity(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A sensor or event entity with a price list attribute (primary)."""
        return await self._validated("price_entity", fs.price_entity_schema("primary"), user_input,
                                     lambda o: fs.validate_price_entity_domain(o, "primary"),
                                     updates={CONF_PRICE_SOURCE: "entity"})  # fmt: skip

    async def async_step_fallback_entity(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A sensor or event entity with a price list attribute (fallback)."""
        return await self._validated("fallback_entity", fs.price_entity_schema("fallback"), user_input,
                                     lambda o: fs.validate_price_entity_domain(o, "fallback"))  # fmt: skip

    async def async_step_price_entity_details(self, user_input: dict[str, Any] | None = None
                                              ) -> ConfigFlowResult:  # fmt: skip
        """Where the list is and how to read it (pre-filled by detection); must give ≥ 4 h of prices."""
        return await self._details("price_entity_details", "primary", user_input)

    async def async_step_fallback_entity_details(self, user_input: dict[str, Any] | None = None
                                                 ) -> ConfigFlowResult:  # fmt: skip
        """Fallback entity details."""
        return await self._details("fallback_entity_details", "fallback", user_input)

    async def _details(self, step_id: str, role: str, user_input: dict[str, Any] | None) -> ConfigFlowResult:
        entity_id = self._options[fs.ROLE_KEYS[role][0]]
        state = self.hass.states.get(entity_id)
        detected = {"detected": fs.describe(state.attributes) if state else "-"}
        if user_input is None:
            suggested = {**fs.price_details_suggestions(self.hass, entity_id, role), **self._options}
            return self._form(
                step_id, fs.price_details_schema(entity_id, role), suggested, placeholders=detected
            )

        def check(options: dict[str, Any]) -> str | None:
            error, detected["detected"] = fs.validate_price_entity(self.hass, options, role)
            return error

        return await self._validated(step_id, fs.price_details_schema(entity_id, role), user_input, check,
                                     placeholders=detected, skippable=False)  # fmt: skip

    async def async_step_price_fallback(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Optional fallback price source."""
        return await self._validated("price_fallback", fs.fallback_schema(), user_input, lambda o: None)

    async def async_step_price_model(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Spot -> total composition (VAT, markup, tax, grid fee); only the grid fee for total sources."""
        schema = fs.price_model_schema(
            fs.any_spot(self._options), fs.price_model_defaults(self.hass, self._options)
        )
        return await self._validated("price_model", schema, user_input, lambda o: None)

    # --- weather ----------------------------------------------------------------------------------------------

    async def async_step_weather_open_meteo(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Open-Meteo forecast (no key needed)."""
        return await self._validated(
            "weather_open_meteo", fs.open_meteo_schema(self._options_flow), user_input,
            lambda o: fs.validate_open_meteo(self.hass, o), updates={CONF_WEATHER_SOURCE: "open_meteo"},
        )  # fmt: skip

    async def async_step_weather_entity(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A Home Assistant weather entity with hourly forecasts."""
        return await self._validated(
            "weather_entity", fs.weather_entity_schema(self._options_flow), user_input,
            lambda o: fs.validate_weather_entity(self.hass, o["weather_entity"]),
            updates={CONF_WEATHER_SOURCE: "entity"}, skippable=False,
        )  # fmt: skip


class HeatpumpPlannerConfigFlow(_SourceSteps, ConfigFlow, domain=DOMAIN):
    """One planner per heating circuit (unique id = the output entity)."""

    VERSION = 1
    MINOR_VERSION = 2  # v0.4.8: the hw_enabled option retired (async_migrate_entry)

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._output = ""
        self._warned: tuple[str, ...] | None = None
        self._init_sources()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> HeatpumpPlannerOptionsFlow:
        return HeatpumpPlannerOptionsFlow()

    async def _next(self, step_id: str) -> ConfigFlowResult:
        if step_id == "price_entity":
            return await self.async_step_price_entity_details()
        if step_id == "fallback_entity":
            return await self.async_step_fallback_entity_details()
        if step_id in ("price_nordpool", "price_ha_nordpool", "price_entity_details"):
            return await self.async_step_price_fallback()
        if step_id == "price_fallback":
            source = self._options.get(CONF_FALLBACK_SOURCE)
            if source == "ha_nordpool":
                return await self.async_step_fallback_ha_nordpool()
            if source == "entity":
                return await self.async_step_fallback_entity()
            return await self.async_step_price_model()
        if step_id in ("fallback_ha_nordpool", "fallback_entity_details"):
            return await self.async_step_price_model()
        if step_id == "price_model":
            return await self.async_step_weather_source()
        if step_id == "comfort":
            return await self.async_step_heat_pump()
        return await self.async_step_comfort()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Name, the heating-curve offset entity and the pump type."""
        schema = fs.user_schema(suggest_pump_type(self.hass))
        errors: dict[str, str] = {}
        if user_input is not None:
            output = user_input[CONF_OUTPUT_ENTITY]
            await self.async_set_unique_id(output)
            self._abort_if_unique_id_configured()
            if (error := fs.validate_output(self.hass, output)) is None:
                self._output = output
                self._options = fs.normalize({k: v for k, v in user_input.items() if k != CONF_OUTPUT_ENTITY})
                return await self.async_step_sensors()
            errors[CONF_OUTPUT_ENTITY] = error
        return self.async_show_form(
            step_id="user", data_schema=self.add_suggested_values_to_schema(schema, user_input), errors=errors
        )

    async def async_step_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Indoor, outdoor and supply temperatures (suggested from the output's device)."""
        schema = fs.sensors_schema()
        suggested: Mapping[str, Any] = {**suggest_inputs(self.hass, self._output), **self._options}
        errors: dict[str, str] = {}
        if user_input is not None:
            data = fs.merge(self._options, schema, user_input)
            indoor = tuple(data.get(CONF_INDOOR_ENTITIES) or ())
            errors = fs.validate_sensors(self.hass, data, warned=indoor == self._warned)
            if not errors:
                self._options = data
                return await self.async_step_price_source()
            if errors.get("base") == "indoor_not_recent":
                self._warned = indoor
            suggested = data
        return self._form("sensors", schema, suggested, errors)

    async def async_step_price_source(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Where prices come from."""
        return self._price_menu("price_source")

    async def async_step_weather_source(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Where the weather forecast comes from."""
        return self.async_show_menu(step_id="weather_source", menu_options=list(WEATHER_STEPS))

    async def async_step_comfort(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Seeds for the comfort entities (target, minimum, quiet night)."""
        band = float(self._options.get(CONF_BAND_BELOW, OPTION_DEFAULTS[CONF_BAND_BELOW]))
        return await self._validated("comfort", fs.comfort_schema(), user_input,
                                     lambda o: fs.validate_comfort(o, band))  # fmt: skip

    async def async_step_heat_pump(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Optional heat-pump signals (suggested from the output's device)."""
        schema = fs.heat_pump_schema()
        if user_input is not None:
            self._options = fs.merge(self._options, schema, user_input)
            return await self.async_step_pump_checklist()
        hints = {**suggest_inputs(self.hass, self._output), **suggest_gain_hint(self.hass, self._output)}
        return self._form("heat_pump", schema, {**hints, **self._options})

    async def async_step_pump_checklist(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Pump-side functions to turn off before going live; then create the entry (mode starts in shadow)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(fs.CONF_ACKNOWLEDGED):
                return self.async_create_entry(
                    title=self._options.get(CONF_NAME) or OPTION_DEFAULTS[CONF_NAME],
                    data={CONF_OUTPUT_ENTITY: self._output},
                    options=self._options,
                )
            errors["base"] = "not_acknowledged"
        return self.async_show_form(
            step_id="pump_checklist", data_schema=fs.checklist_schema(), errors=errors
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change the output entity: new unique id, curve back to the prior, writer state cleared."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            output = user_input[CONF_OUTPUT_ENTITY]
            if any(
                e.unique_id == output and e.entry_id != entry.entry_id for e in self._async_current_entries()
            ):
                return self.async_abort(reason="already_configured")
            if (error := fs.validate_output(self.hass, output)) is None:
                if output != entry.data[CONF_OUTPUT_ENTITY]:
                    if entry.state is ConfigEntryState.LOADED:  # leave live: release the old output
                        await entry.runtime_data.coordinator.async_set_mode(Mode.SHADOW)
                    await self.hass.config_entries.async_unload(entry.entry_id)
                    await reset_for_new_output(self.hass, entry)
                return self.async_update_reload_and_abort(
                    entry, unique_id=output, data_updates={CONF_OUTPUT_ENTITY: output}
                )
            errors[CONF_OUTPUT_ENTITY] = error
        schema = fs.reconfigure_schema()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or entry.data),
            errors=errors,
        )


async def reset_for_new_output(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """In the (unloaded) entry's store: curve parameters back to the prior, writer and curve filter cleared,
    mode back to shadow (live on the new output is an explicit step); the house model stays."""
    store = PlannerStore(hass, entry.entry_id)
    data = await store.async_load()
    if not data:
        return
    data["writer"] = {}
    data["mode"] = str(Mode.SHADOW)
    data["curve_filter"] = {"tf": None, "tf_ts": None, "ts_last": None}
    model = (data.get("learner") or {}).get("model")
    if model:
        o = {**OPTION_DEFAULTS, **entry.options}
        priors = default_priors(
            o.get(CONF_PUMP_TYPE) or "other",
            float(o.get(CONF_DESIGN_HEAT_KW)),
            float(o.get(CONF_PRIOR_TAU_H)),
            bool(o.get(CONF_ADJACENT_ENTITY)),
            float(o.get(CONF_OFFSET_GAIN_HINT)),
        )
        model["curve"] = serialize.dump(priors.curve)
    await store.async_save(data)


_PRICE_SOURCE_STEPS = frozenset(
    {"price_nordpool", "price_ha_nordpool", "price_entity_details", "price_fallback",
     "fallback_ha_nordpool", "fallback_entity_details"}
)  # fmt: skip


class HeatpumpPlannerOptionsFlow(_SourceSteps, OptionsFlowWithReload):
    """Menu of option groups; each save merges into the options and reloads the entry once."""

    _options_flow = True

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}
        self._init_sources()

    async def _next(self, step_id: str) -> ConfigFlowResult:
        if step_id == "price_entity":
            return await self.async_step_price_entity_details()
        if step_id == "fallback_entity":
            return await self.async_step_fallback_entity_details()
        if step_id == "price_fallback":
            source = self._options.get(CONF_FALLBACK_SOURCE)
            if source == "ha_nordpool":
                return await self.async_step_fallback_ha_nordpool()
            if source == "entity":
                return await self.async_step_fallback_entity()
        if step_id == "lower_zone" and self._options.get(CONF_LOWER_ENTITIES):
            return await self.async_step_lower_sensors()
        hw_domain = str(self._options.get(CONF_HW_OUTPUT_ENTITY, "")).partition(".")[0]
        if step_id == "hot_water" and hw_domain in fs.HW_SELECT_DOMAINS:
            return await self.async_step_hw_boost_option()
        if (
            step_id in _PRICE_SOURCE_STEPS
            and fs.any_spot(self._options)
            and CONF_VAT_PCT not in self._options
        ):
            return await self.async_step_price_model()  # first spot source: VAT, tax and markup are needed
        return self.async_create_entry(data=self._options)

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """v0.4.7: the overview, then the option groups; a one-line status on top."""
        self._options = dict(self.config_entry.options)
        _, summary, _ = await self._overview()
        return self.async_show_menu(step_id="init", menu_options=list(OPTIONS_MENU),
                                    description_placeholders={"summary": summary})  # fmt: skip

    async def _overview(self) -> tuple[str, str, list[str]]:
        paths = await async_step_labels(self.hass)
        return overview(self.hass.config.language, facts(self.config_entry, self._options), paths)

    async def async_step_overview(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """v0.4.7: what is live, what is shadow and what is missing; the menu leads to the steps that fix it."""
        text, _, steps = await self._overview()
        return self.async_show_menu(step_id="overview", menu_options=[*steps, "init"],
                                    description_placeholders={"overview": text})  # fmt: skip

    def _group(self, step_id: str) -> ConfigFlowResult:
        return self.async_show_menu(step_id=step_id, menu_options=[*OPTIONS_GROUPS[step_id], "init"])

    async def async_step_group_comfort(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Comfort band, morning and night details; the indoor sensors' offsets and weights."""
        return self._group("group_comfort")

    async def async_step_group_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Price source, composition, fallback and the power tariff."""
        return self._group("group_price")

    async def async_step_group_pump(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The offset output and its limits, the temperatures, the heat-pump signals and the weather."""
        return self._group("group_pump")

    async def async_step_group_advanced(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Learning, the safety lease and the planner's internals."""
        return self._group("group_advanced")

    async def _simple(self, step_id: str, schema: vol.Schema, user_input: dict[str, Any] | None,
                      check: Callable[[dict[str, Any]], Any] = lambda o: None,
                      placeholders: Mapping[str, str] | None = None) -> ConfigFlowResult:  # fmt: skip
        return await self._validated(step_id, schema, user_input, check, placeholders=placeholders,
                                     skippable=False)  # fmt: skip

    async def async_step_outputs(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Offset limits, fallback, release and write limits."""
        return await self._simple("outputs", fs.outputs_schema(), user_input, fs.validate_outputs)

    async def async_step_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Indoor, outdoor and supply temperatures."""
        return await self._simple("sensors", fs.sensors_schema(options_flow=True), user_input,
                                  lambda o: fs.validate_sensors(self.hass, o, warned=True))  # fmt: skip

    async def async_step_indoor_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Per indoor sensor: comfort offset, zone weight and an optional stale override."""
        indoor = list(self._options.get(CONF_INDOOR_ENTITIES) or [])
        schema = fs.indoor_adjust_schema(len(indoor))
        placeholders = {"sensors": fs.indoor_list(self.hass, indoor)}
        errors: dict[str, str] = {}
        if user_input is not None:
            adjust, errors = fs.indoor_adjust_from_form(indoor, user_input)
            if not errors:
                self._options = {**self._options, CONF_INDOOR_ADJUST: adjust}
                return self.async_create_entry(data=self._options)
            suggested: Mapping[str, Any] = user_input
        else:
            suggested = fs.indoor_adjust_form(indoor, self._options.get(CONF_INDOOR_ADJUST) or {})
        return self._form("indoor_sensors", schema, suggested, errors, placeholders)

    async def async_step_lower_zone(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """v0.4 floor heating / lower zone: sensors, loop states and the setpoint output."""
        return await self._simple("lower_zone", fs.lower_zone_schema(), user_input,
                                  lambda o: fs.validate_lower_zone(self.hass, o))  # fmt: skip

    async def async_step_heater(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """v0.4.2 electric heater: DM per step and the optional max-power output."""
        return await self._simple("heater", fs.heater_schema(), user_input,
                                  lambda o: fs.validate_heater(self.hass, o))  # fmt: skip

    async def async_step_lower_sensors(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Per lower-zone sensor: comfort offset, zone weight and an optional stale override."""
        lower = list(self._options.get(CONF_LOWER_ENTITIES) or [])
        schema = fs.indoor_adjust_schema(len(lower))
        placeholders = {"sensors": fs.indoor_list(self.hass, lower)}
        errors: dict[str, str] = {}
        if user_input is not None:
            adjust, errors = fs.indoor_adjust_from_form(lower, user_input)
            if not errors:
                self._options = {**self._options, CONF_LOWER_ADJUST: adjust}
                return self.async_create_entry(data=self._options)
            suggested: Mapping[str, Any] = user_input
        else:
            suggested = fs.indoor_adjust_form(lower, self._options.get(CONF_LOWER_ADJUST) or {})
        return self._form("lower_sensors", schema, suggested, errors, placeholders)

    async def async_step_heat_pump(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Optional heat-pump signals and priors."""
        return await self._simple("heat_pump", fs.heat_pump_schema(), user_input)

    async def async_step_price(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Primary price source."""
        return self._price_menu("price")

    async def async_step_weather(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Weather source."""
        return self.async_show_menu(step_id="weather", menu_options=list(WEATHER_STEPS))

    async def async_step_comfort_advanced(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Comfort band, morning ramp, early start, workday and summer idle."""
        return await self._simple("comfort_advanced", fs.comfort_advanced_schema(), user_input)

    async def async_step_power_tariff(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Power (peak) tariff groups."""
        return await self._simple(
            "power_tariff", fs.power_tariff_schema(), user_input, fs.validate_power_tariff
        )

    async def async_step_hot_water(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Hot-water boosts at cheap hours."""
        return await self._simple("hot_water", fs.hot_water_schema(), user_input, fs.validate_hot_water)

    async def async_step_hw_boost_option(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Boost and normal options of the hot-water select."""
        schema = fs.hw_option_schema(self.hass, self._options[CONF_HW_OUTPUT_ENTITY])
        return await self._simple("hw_boost_option", schema, user_input)

    async def async_step_learning(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Training start, nightly fit time and the prior time constant."""
        return await self._simple("learning", fs.learning_schema(), user_input,
                                  placeholders={"breaks": self._regime_breaks()})  # fmt: skip

    async def async_step_safety(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Heartbeat lease and the degree-minute guard."""
        return await self._simple("safety", fs.safety_schema(self.config_entry.entry_id), user_input)

    async def async_step_advanced(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Horizon, decision blocks, switching cost and input staleness."""
        return await self._simple("advanced", fs.advanced_schema(), user_input)

    def _regime_breaks(self) -> str:
        rt = getattr(self.config_entry, "runtime_data", None)
        breaks = rt.learner.regime_breaks if rt is not None else []
        tz = self.hass.config.time_zone
        lines = [
            f"{datetime.fromtimestamp(ts, zone(tz)):%Y-%m-%d %H:%M} {note} ({source})"
            for ts, note, source in breaks
        ]
        return "; ".join(lines) or "-"

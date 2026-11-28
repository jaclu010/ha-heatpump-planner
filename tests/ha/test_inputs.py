"""InputReader: health, source liveness, unit conversion, MQTT and zero blanks, validity attribute."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.heatpump_planner.const import (
    CONF_ADJACENT_ENTITY,
    CONF_AUX_POWER_ENTITY,
    CONF_COMPRESSOR_POWER_ENTITY,
    CONF_DM_ENTITY,
    CONF_HW_ACTIVE_ENTITY,
    CONF_HW_TEMP_ENTITY,
    CONF_INDOOR_ENTITIES,
    CONF_INDOOR_VALIDITY_ATTRIBUTE,
    CONF_MAX_FREQ_ENTITY,
    CONF_OUTDOOR_ENTITY,
    CONF_OUTPUT_ENTITY,
    CONF_POWER_ENTITY,
    CONF_STALE_OUTDOOR_MIN,
    CONF_SUPPLY_ENTITY,
    CONF_VENTILATION_ENTITY,
    CONF_VENTILATION_OK_MIN,
)
from custom_components.heatpump_planner.core.types import Health
from custom_components.heatpump_planner.inputs import InputReader
from custom_components.heatpump_planner.liveness import common_prefix, device_prefixes, majority_prefix

START = datetime(2026, 11, 16, 11, 1, tzinfo=UTC)
OPTS = {
    CONF_OUTPUT_ENTITY: "number.offset",
    CONF_INDOOR_ENTITIES: ["sensor.in"],
    CONF_INDOOR_VALIDITY_ATTRIBUTE: "valid",
    CONF_OUTDOOR_ENTITY: "sensor.out",
    CONF_POWER_ENTITY: "sensor.power",
    CONF_HW_ACTIVE_ENTITY: "sensor.priority",
    CONF_VENTILATION_ENTITY: "sensor.fan",
    CONF_VENTILATION_OK_MIN: 40,
    CONF_STALE_OUTDOOR_MIN: 10,
}


def _now() -> int:
    return int(dt_util.utcnow().timestamp())


async def test_readings(hass: HomeAssistant, freezer: Any) -> None:
    freezer.move_to(START)
    hass.states.async_set("number.offset", "-1.0", {"min": -3, "max": 3, "step": 1})
    hass.states.async_set("sensor.in", "20.4", {"unit_of_measurement": "°C", "valid": 1})
    hass.states.async_set("sensor.out", "32.0", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.power", "1200", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.priority", "Varmvatten")
    hass.states.async_set("sensor.fan", "30")
    reader = InputReader(hass, OPTS)
    snap = reader.read(_now())
    assert snap.output.value == -1.0 and (snap.output_min, snap.output_max, snap.output_step) == (-3, 3, 1)
    assert snap.indoor[0].value == 20.4 and snap.indoor[0].health == Health.OK
    assert snap.outdoor.value == 0.0 and snap.power.value == 1.2
    assert snap.hw_active is True and snap.vent_ok is False
    assert snap.dm.health == Health.NOT_CONFIGURED and snap.missing == ()

    # MQTT blank < 120 s holds the last value; a zero after > 0.3 kW is a blank too
    hass.states.async_set("sensor.power", "0", {"unit_of_measurement": "W"})
    hass.states.async_set("sensor.out", "unavailable")
    freezer.tick(timedelta(seconds=60))
    snap = reader.read(_now())
    assert snap.power.value == 1.2 and snap.power.health == Health.OK
    assert snap.outdoor.value == 0.0 and snap.outdoor.health == Health.OK
    freezer.tick(timedelta(seconds=120))
    snap = reader.read(_now())
    assert snap.power.value == 0.0  # a real zero after 120 s
    assert snap.outdoor.health == Health.MISSING

    # stale override (10 min) and the validity attribute
    hass.states.async_set("sensor.out", "1.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.in", "19.0", {"unit_of_measurement": "°C", "valid": 0})
    freezer.tick(timedelta(minutes=11))
    snap = reader.read(_now())
    assert snap.outdoor.health == Health.STALE
    assert snap.indoor[0].health == Health.MISSING and snap.indoor[0].value is None


async def test_missing_entity(hass: HomeAssistant) -> None:
    snap = InputReader(hass, OPTS).read(_now())
    assert snap.output.health == Health.MISSING and "number.offset" in snap.missing
    assert snap.indoor[0].health == Health.MISSING
    assert snap.health()["indoor"] == Health.MISSING


# --- source liveness: an unchanged value is not a stale one ------------------------------------------------

_C = {"unit_of_measurement": "°C", "device_class": "temperature"}
_KW = {"unit_of_measurement": "kW", "device_class": "power"}
_W = {"unit_of_measurement": "W", "device_class": "power"}
_HZ = {"unit_of_measurement": "Hz"}
# MQTT sensors of one pump: (object id, initial state, attributes); `moving` ones change every publish
_HP1 = {
    "hp1_int_el_add_power": ("0", _KW),
    "hp1_compressor_current_max_frequency": ("97", _HZ),
    "hp1_degree_minutes": ("-200", {}),
    "hp1_bt1_outdoor_temperature": ("2.0", _C),
    "hp1_compressor_input_power": ("380", _W),
    "hp1_bt6_hot_water_load": ("50.4", _C),
    "hp1_bt50_room_temperature": ("21.0", _C),
    "hp1_calculated_supply_temperature_s1": ("30.0", _C),
    "hp1_priority": ("Heating", {}),
}
HP1_OPTS = {
    CONF_OUTPUT_ENTITY: "number.hp1_heating_curve_offset",
    CONF_AUX_POWER_ENTITY: "sensor.hp1_int_el_add_power",
    CONF_MAX_FREQ_ENTITY: "sensor.hp1_compressor_current_max_frequency",
    CONF_DM_ENTITY: "sensor.hp1_degree_minutes",
    CONF_OUTDOOR_ENTITY: "sensor.hp1_bt1_outdoor_temperature",
    CONF_COMPRESSOR_POWER_ENTITY: "sensor.hp1_compressor_input_power",
    CONF_HW_TEMP_ENTITY: "sensor.hp1_bt6_hot_water_load",
    CONF_POWER_ENTITY: "sensor.hp1_eleffekt",  # template without a device, sharing the device's prefix
    CONF_ADJACENT_ENTITY: "sensor.attic_temperature",  # without a device or a matching prefix: own age
    CONF_INDOOR_ENTITIES: ["sensor.hp1_bt50_room_temperature"],  # indoor keeps its own 24 h rule
}


def _hp1(hass: HomeAssistant, name: str | None = None) -> str:
    """Register the pump's device and entities, set every state; returns the device id."""
    host = MockConfigEntry(domain="mqtt")
    host.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=host.entry_id,
        identifiers={("mqtt", "hp1")},
        manufacturer="NIBE",
        model="F730",
        name=name,
    )
    ent_reg = er.async_get(hass)
    ent_reg.async_get_or_create("number", "mqtt", "hp1_offset", suggested_object_id="hp1_heating_curve_offset",
                                device_id=device.id, config_entry=host)  # fmt: skip
    hass.states.async_set("number.hp1_heating_curve_offset", "0", {"min": -10, "max": 10, "step": 1})
    for object_id, (state, attrs) in _HP1.items():
        ent_reg.async_get_or_create("sensor", "mqtt", object_id, suggested_object_id=object_id,
                                    device_id=device.id, config_entry=host)  # fmt: skip
        hass.states.async_set(f"sensor.{object_id}", state, attrs)
    ent_reg.async_get_or_create("sensor", "template", "hp1_eleffekt", suggested_object_id="hp1_eleffekt")
    hass.states.async_set("sensor.hp1_eleffekt", "380", _W)
    hass.states.async_set("sensor.attic_temperature", "12.0", _C)
    return device.id


def _publish(hass: HomeAssistant, step: int, *, outdoor: bool = True, compressor: bool = True, dm: bool = True
             ) -> None:  # fmt: skip
    """What nibepi + MQTT write: only values that changed (DM moves; heater, max frequency, hot water, the
    calculated supply, the template and the room sensor hold)."""
    if dm:
        hass.states.async_set("sensor.hp1_degree_minutes", str(-200 - step % 50), {})
    if outdoor:
        hass.states.async_set("sensor.hp1_bt1_outdoor_temperature", f"{2.0 + step % 7 / 10:.1f}", _C)
    if compressor:
        hass.states.async_set("sensor.hp1_compressor_input_power", str(380 + step % 11), _W)


def _problems(snap: Any) -> dict[str, Health]:
    """What the input-problem binary sensor lists."""
    return {k: v for k, v in snap.health().items() if v not in (Health.OK, Health.NOT_CONFIGURED)}


async def test_unchanged_values_on_a_live_device_stay_ok(hass: HomeAssistant, freezer: Any) -> None:
    """The v0.1.0 symptom: heater at 0 kW and a constant max frequency for hours were reported stale."""
    freezer.move_to(START)
    _hp1(hass)
    reader = InputReader(hass, HP1_OPTS)
    for step in range(180):  # three hours, a publish a minute
        freezer.tick(timedelta(seconds=60))
        _publish(hass, step)
    snap = reader.read(_now())
    assert _problems(snap) == {"adjacent": Health.STALE}  # the device-less attic sensor uses its own age
    assert snap.aux.value == 0.0 and snap.aux.age_s == 0
    assert snap.max_freq.value == 97.0 and snap.power.value == pytest.approx(0.38)
    assert snap.hw_temp.health == Health.OK
    assert snap.indoor[0].health == Health.OK and snap.indoor[0].age_s == 3 * 3600  # own age, < 24 h

    # nibepi or the broker stops: every entity of the device goes quiet
    freezer.tick(timedelta(hours=1))
    snap = reader.read(_now())
    for name in ("aux", "dm", "outdoor", "compressor", "power"):  # 15/15/30/15/15 min limits
        assert snap.health()[name] == Health.STALE, name
    assert snap.max_freq.health == Health.OK and snap.hw_temp.health == Health.OK  # 2 h limits
    freezer.tick(timedelta(hours=1, seconds=1))
    snap = reader.read(_now())
    assert snap.max_freq.health == Health.STALE and snap.hw_temp.health == Health.STALE

    # it comes back: everything is current again, unchanged values included
    _publish(hass, 1)
    snap = reader.read(_now())
    assert set(_problems(snap)) == {"adjacent"} and snap.aux.age_s == 0


async def test_frozen_register_on_a_live_device(hass: HomeAssistant, freezer: Any) -> None:
    """A register that stops while the rest of the device reports: temperatures that always move go stale
    after 6 h without a change, running power readings after 24 h; inputs that may hold for weeks (heater off,
    max frequency) stay OK. Real NIBE data held outdoor and hot water under 1 h."""
    freezer.move_to(START)
    _hp1(hass)
    reader = InputReader(hass, HP1_OPTS)
    for step in range(35):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step, outdoor=False, compressor=False)
    snap = reader.read(_now())  # 5 h 50 min
    assert snap.outdoor.health == Health.OK and snap.hw_temp.health == Health.OK
    for step in range(2):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step, outdoor=False, compressor=False)
    snap = reader.read(_now())  # 6 h 10 min
    assert snap.outdoor.health == Health.STALE and snap.outdoor.age_s == 6 * 3600 + 600
    assert snap.hw_temp.health == Health.STALE  # hot water never holds 6 h to the tenth
    assert snap.compressor.health == Health.OK and snap.power.health == Health.OK  # running: 24 h
    for step in range(19 * 6):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step, outdoor=False, compressor=False)
    snap = reader.read(_now())  # 25 h 10 min
    assert snap.compressor.health == Health.STALE
    assert snap.power.health == Health.STALE  # the template held 25 h at 380 W too
    assert snap.aux.health == Health.OK and snap.max_freq.health == Health.OK and snap.dm.health == Health.OK
    assert snap.indoor[0].health == Health.STALE  # indoor: its own 24 h rule, siblings do not count


HEAT_OPTS = {
    **HP1_OPTS,
    CONF_HW_ACTIVE_ENTITY: "sensor.hp1_priority",
    CONF_SUPPLY_ENTITY: "sensor.hp1_calculated_supply_temperature_s1",
}


async def test_dm_and_supply_frozen_while_heating(hass: HomeAssistant, freezer: Any) -> None:
    """DM and the calculated supply move all the time while the pump heats the house, so a register dropped
    from the poll list then goes stale (DM 6 h, supply 12 h). Outside space heating, and the supply at a clamp,
    they may hold for weeks."""
    freezer.move_to(START)
    _hp1(hass)
    reader = InputReader(hass, HEAT_OPTS)

    def run(minutes: int, **publish: bool) -> Any:
        for step in range(minutes // 10):
            freezer.tick(timedelta(minutes=10))
            _publish(hass, step, dm=False, **publish)
        return reader.read(_now())

    snap = run(350)  # compressor running for heating, hot water off, 2 °C; DM and supply unchanged
    assert snap.dm.health == Health.OK and snap.supply.health == Health.OK
    snap = run(20)
    assert snap.dm.health == Health.STALE and snap.dm.age_s == 6 * 3600 + 600  # v0.1.1 draft: never
    assert snap.supply.health == Health.OK
    snap = run(6 * 60)
    assert snap.supply.health == Health.STALE and snap.supply.value == 30.0  # v0.1.1 draft: never

    # a hot-water run: the compressor is not heating the house, DM and supply may hold
    hass.states.async_set("sensor.hp1_priority", "Hot water", {})
    snap = run(10)
    assert snap.dm.health == Health.OK and snap.supply.health == Health.OK
    hass.states.async_set("sensor.hp1_priority", "Heating", {})  # back to heating: settle 15 min first
    snap = run(10)
    assert snap.dm.health == Health.OK
    snap = run(10)
    assert snap.dm.health == Health.STALE and snap.supply.health == Health.STALE

    # compressor idle (summer: heating blocked for days)
    hass.states.async_set("sensor.hp1_compressor_input_power", "0", _W)
    snap = run(3 * 24 * 60, compressor=False)
    assert snap.dm.health == Health.OK and snap.supply.health == Health.OK
    assert snap.compressor.health == Health.OK and snap.compressor.age_s == 0  # idle 0 W holds for days

    # warm: above summer_idle_temp the compressor may run for cooling
    hass.states.async_set("sensor.hp1_bt1_outdoor_temperature", "18.0", _C)
    snap = run(60, outdoor=False)
    assert snap.dm.health == Health.OK and snap.supply.health == Health.OK

    # heating again, but the supply clamped at the curve's minimum (prior 20 °C, then the learned 25 °C)
    hass.states.async_set("sensor.hp1_calculated_supply_temperature_s1", "20.1", _C)
    snap = run(13 * 60)
    assert snap.supply.health == Health.OK and snap.dm.health == Health.STALE
    hass.states.async_set("sensor.hp1_calculated_supply_temperature_s1", "25.0", _C)
    snap = run(13 * 60)
    assert snap.supply.health == Health.STALE
    reader.supply_clamps = lambda: (25.0, 45.0)
    assert reader.read(_now()).supply.health == Health.OK


async def test_idle_and_running_heater(hass: HomeAssistant, freezer: Any) -> None:
    """A heater at 0 kW holds for weeks; one that reads 3 kW unchanged for more than 12 h is a frozen register
    (it would block every increase)."""
    freezer.move_to(START)
    _hp1(hass)
    reader = InputReader(hass, HP1_OPTS)
    for step in range(7 * 24 * 6):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step)
    assert reader.read(_now()).aux.health == Health.OK
    hass.states.async_set("sensor.hp1_int_el_add_power", "3", _KW)
    for step in range(71):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step)
    snap = reader.read(_now())
    assert snap.aux.health == Health.OK and snap.aux.value == 3.0
    for step in range(2):
        freezer.tick(timedelta(minutes=10))
        _publish(hass, step)
    assert reader.read(_now()).aux.health == Health.STALE


async def test_mqtt_reload_keeps_the_source_alive(hass: HomeAssistant, freezer: Any) -> None:
    """An MQTT reload blanks every entity of the device for about 40 s; values held through it count the moment
    the source went blank as its last sign of life instead of their own (hours old) report."""
    freezer.move_to(START)
    _hp1(hass)
    reader = InputReader(hass, HP1_OPTS)
    for step in range(180):
        freezer.tick(timedelta(seconds=60))
        _publish(hass, step)
    assert _problems(reader.read(_now())) == {"adjacent": Health.STALE}
    for step in range(20):  # no read in the 20 min before the reload
        freezer.tick(timedelta(seconds=60))
        _publish(hass, step)
    for object_id, (_, attrs) in _HP1.items():
        hass.states.async_set(f"sensor.{object_id}", "unavailable", attrs)
    freezer.tick(timedelta(seconds=1))
    for object_id, (_, attrs) in _HP1.items():
        hass.states.async_set(f"sensor.{object_id}", "unknown", attrs)
    freezer.tick(timedelta(seconds=40))
    snap = reader.read(_now())
    assert _problems(snap) == {"adjacent": Health.STALE}  # v0.1.1 draft: aux and max_freq stale too
    assert snap.aux.value == 0.0 and snap.max_freq.value == 97.0 and snap.aux.age_s == 40
    freezer.tick(timedelta(seconds=90))  # blank past the 120 s tolerance: missing, as before
    snap = reader.read(_now())
    assert snap.aux.health == Health.MISSING and snap.max_freq.health == Health.MISSING


async def test_device_less_input_after_a_rename(hass: HomeAssistant, freezer: Any) -> None:
    """One renamed entity on the device does not cut a device-less template off from the device's liveness;
    the device's name works as a prefix too."""
    freezer.move_to(START)
    device_id = _hp1(hass, name="HP1")
    ent_reg = er.async_get(hass)
    ent_reg.async_update_entity("sensor.hp1_bt50_room_temperature", new_entity_id="sensor.room_temperature")
    ent_reg.async_get_or_create("sensor", "mqtt", "hp1_bt20", suggested_object_id="exhaust_air",
                                device_id=device_id, config_entry=hass.config_entries.async_entries("mqtt")[0])  # fmt: skip
    hass.states.async_set("sensor.room_temperature", "21.0", _C)
    reader = InputReader(hass, HP1_OPTS)
    for step in range(60):
        freezer.tick(timedelta(minutes=1))
        _publish(hass, step)
    snap = reader.read(_now())
    assert snap.power.health == Health.OK and snap.power.age_s == 0  # v0.1.1 draft: stale (own age 1 h)
    ids = [e.entity_id.partition(".")[2] for e in er.async_entries_for_device(ent_reg, device_id)]
    assert common_prefix(ids) == "" and majority_prefix(ids) == "hp1"  # v0.1.1 draft: the common prefix
    assert device_prefixes(hass, device_id) == ("hp1",)  # the majority and the device name agree
    dr.async_get(hass).async_update_device(device_id, name_by_user="Värmepump")
    assert device_prefixes(hass, device_id) == ("hp1", "varmepump")


async def test_helper_on_the_device_does_not_steal_the_template(hass: HomeAssistant, freezer: Any) -> None:
    """A helper of another integration attached to the pump's device and mapped as an input forms its own
    source; a device-less template sharing the prefix stays with the output's source."""
    freezer.move_to(START)
    device_id = _hp1(hass)
    helper = MockConfigEntry(domain="template", entry_id="zz_helper")  # sorts after the MQTT entry
    helper.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("sensor", "template", "hp1_adj", suggested_object_id="hp1_zz_adjacent",
                                           device_id=device_id, config_entry=helper)  # fmt: skip
    hass.states.async_set("sensor.hp1_zz_adjacent", "18.0", _C)
    reader = InputReader(hass, {**HP1_OPTS, CONF_ADJACENT_ENTITY: "sensor.hp1_zz_adjacent"})
    for step in range(60):
        freezer.tick(timedelta(minutes=1))
        _publish(hass, step)
    snap = reader.read(_now())
    assert snap.power.health == Health.OK and snap.power.age_s == 0
    assert snap.adjacent.health == Health.OK and snap.adjacent.age_s == 3600  # its own source: itself, < 2 h


async def test_blank_or_foreign_siblings_are_no_sign_of_life(hass: HomeAssistant, freezer: Any) -> None:
    """Siblings that turn unavailable, and helpers of another integration attached to the device, do not keep
    the source alive."""
    freezer.move_to(START)
    device_id = _hp1(hass)
    helper = MockConfigEntry(domain="template")
    helper.add_to_hass(hass)
    er.async_get(hass).async_get_or_create("sensor", "template", "hp1_helper", suggested_object_id="hp1_helper",
                                           device_id=device_id, config_entry=helper)  # fmt: skip
    reader = InputReader(hass, HP1_OPTS)
    for step in range(20):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set("sensor.hp1_degree_minutes", "unavailable", {})
        hass.states.async_set("sensor.hp1_compressor_input_power", "unknown", _W)
        hass.states.async_set("sensor.hp1_helper", str(step), {})
    snap = reader.read(_now())
    assert snap.aux.health == Health.STALE and snap.aux.age_s == 20 * 60
    assert snap.dm.health == Health.MISSING and snap.compressor.health == Health.MISSING


async def test_registry_changes_rebuild_the_sources(hass: HomeAssistant, freezer: Any) -> None:
    """A sensor added to the device after the first read counts once the registry reports the change."""
    freezer.move_to(START)
    device_id = _hp1(hass)
    opts = {
        CONF_OUTPUT_ENTITY: "number.hp1_heating_curve_offset",
        CONF_AUX_POWER_ENTITY: "sensor.hp1_int_el_add_power",
    }
    ent_reg = er.async_get(hass)
    for object_id in _HP1:  # only the heater's own sensor and the output stay on the device
        if object_id != "hp1_int_el_add_power":
            ent_reg.async_remove(f"sensor.{object_id}")
    reader = InputReader(hass, opts)
    stop = reader.async_start()
    assert reader.read(_now()).aux.health == Health.OK
    host = hass.config_entries.async_entries("mqtt")[0]
    ent_reg.async_get_or_create("sensor", "mqtt", "hp1_bt20", suggested_object_id="hp1_bt20_exhaust_air",
                                device_id=device_id, config_entry=host)  # fmt: skip
    await hass.async_block_till_done()
    for step in range(20):
        freezer.tick(timedelta(minutes=1))
        hass.states.async_set("sensor.hp1_bt20_exhaust_air", str(20 + step / 10), _C)
    assert reader.read(_now()).aux.health == Health.OK
    stop()


@pytest.mark.parametrize(
    ("ids", "prefix"),
    [
        (["hp1_bt1_outdoor", "hp1_heating_curve_offset", "hp1_priority"], "hp1"),
        (["nibe_hp_bt1_outdoor", "nibe_hp_offset"], "nibe_hp"),
        (["hp1_offset"], "hp1"),
        (["pump_offset", "boiler_temp"], ""),
        ([], ""),
    ],
)
def test_common_prefix(ids: list[str], prefix: str) -> None:
    assert common_prefix(ids) == prefix


@pytest.mark.parametrize(
    ("ids", "prefix"),
    [
        (["hp1_bt1_outdoor", "hp1_heating_curve_offset", "hp1_priority"], "hp1"),
        (["hp1_bt1_a", "hp1_bt1_b", "hp1_bt1_c", "hp1_offset"], "hp1"),  # a large sub-group does not win
        (["hp1_bt1_outdoor", "hp1_offset", "outdoor_temperature"], "hp1"),  # one renamed entity
        (["hp1_offset", "outdoor_temperature"], ""),  # no majority
        (["hp1_offset"], "hp1"),
        ([], ""),
    ],
)
def test_majority_prefix(ids: list[str], prefix: str) -> None:
    assert majority_prefix(ids) == prefix


async def test_indoor_stale_override_per_sensor(hass: HomeAssistant, freezer: Any) -> None:
    """A per-sensor stale override (indoor_adjust.stale_min) replaces indoor_stale_h for that sensor only."""
    freezer.move_to(START)
    opts = {CONF_OUTPUT_ENTITY: "number.offset", CONF_INDOOR_ENTITIES: ["sensor.head", "sensor.smoke"],
            "indoor_adjust": {"sensor.head": {"offset": 0.0, "weight": 2.0, "stale_min": 90}}}  # fmt: skip
    for eid in ("sensor.head", "sensor.smoke"):
        hass.states.async_set(eid, "20.0", {"unit_of_measurement": "°C"})
    reader = InputReader(hass, opts)
    freezer.tick(timedelta(minutes=100))
    snap = reader.read(_now())
    assert [r.health for r in snap.indoor] == [Health.STALE, Health.OK]  # smoke: default 24 h

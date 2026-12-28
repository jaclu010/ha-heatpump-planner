# Heat Pump Planner

A Home Assistant custom integration that plans a heat pump's **heating-curve offset** ahead of time. It uses
electricity prices, the weather forecast and a model of your house that it learns as it runs.

It heats a little more before cheap hours and coasts through expensive ones. It always keeps the indoor
temperature above the minimum you set. Cold is worse than cost: the planner never lowers your minimum to save
money, and when it has no information it never lowers the offset.

- **One output:** a `number` or `input_number` entity that shifts the heating curve, e.g. NIBE register 47011
  "heating curve offset", exposed through nibepi, MyUplink or Modbus.
- **Plans from day 1:** it starts with a cautious starting model calibrated to your current operating point, and
  takes larger steps only as the learned model proves it predicts well.
- **Shadow first:** a new planner starts in *shadow* mode. It plans and shows what it *would* write, but makes no
  state-changing calls at all. Going live is your decision.
- **Explains itself:** every decision has a reason and a sentence of explanation.
- **Two zones (optional, v0.4):** a floor heating in a concrete slab on the same supply (e.g. downstairs) is
  modelled too, and its room-thermostat setpoint can become a second, slow output: charge the slab when
  electricity is cheap, let it coast through expensive hours. Shadow by default.
- **Electric heater as a priced resource (v0.4.2):** the immersion heater is planned like any other heat source,
  at its slot price (COP 1) and its power-tariff peak, instead of being avoided at all costs. Optionally its
  **max-power setting** becomes a third output, so a heater run never pushes the monthly power peak above a
  threshold you choose. Shadow by default.
- **Heater-cap policy (v0.4.3, optional):** give the heat pump a total power allowance in the day tariff group
  (at least a minimum you set, otherwise what this month's day peak leaves after the rest of the property) and
  let the heater run free in the night group; the plan knows both and stores heat at night before a capped day.
- **Fixed daytime heater cap (v0.4.6, optional):** a simpler, predictable alternative to the allowance: one
  heater max power for the whole day tariff group (e.g. 2 kW 06–23, 0 = heater only at night), nominal at night.
  Two writes a day; the plan knows the cap and stores heat before the day where the house has headroom.

Requires Home Assistant **2026.10** or newer.

## Contents

- [How it works](#how-it-works)
- [Installation](#installation)
- [Setup walkthrough](#setup-walkthrough)
- [Price sources and the price model](#price-sources-and-the-price-model)
- [Weather](#weather)
- [From shadow to live](#from-shadow-to-live)
- [Two zones: floor heating downstairs](#two-zones-floor-heating-downstairs)
- [The electric heater](#the-electric-heater)
- [Migrating from nibepi price or indoor control](#migrating-from-nibepi-price-or-indoor-control)
- [Heartbeat lease and the Node-RED revert flow](#heartbeat-lease-and-the-node-red-revert-flow)
- [Entities](#entities)
- [Actions (services)](#actions-services)
- [Options](#options)
- [FAQ](#faq)
- [Data sources and attribution](#data-sources-and-attribution)
- [Credits and license](#credits-and-license)

## How it works

Every 15 minutes the planner:

1. reads your sensors (indoor, outdoor, supply temperature, optionally power, degree minutes and hot water);
2. builds the price curve for the next 36 hours (known prices, then an estimate) and the weather forecast;
3. estimates the indoor temperature (it handles sparse sensors that only report on change). With several sensors
   it uses a weighted mean; each sensor can have an offset that puts it on the comfort scale (see FAQ);
4. solves for the cheapest sequence of offsets that holds your comfort target on average, using the comfort band
   around it to move heat to cheaper hours (see *Comfort target and band* below). Decisions
   are 30-minute blocks for the first 6 hours, then hourly;
5. passes the first block through a **write guard** that holds every safety limit: offset range, at most +1 / −2
   steps per write, at least 30 minutes between writes, 24 writes per day, a 5-minute startup grace, and a
   degree-minute guard that stops increases near the immersion-heater threshold, while the pump makes hot water,
   and while the degree minutes (now or as planned) are within one hot-water cycle (270) of that threshold
   (so the safety margin option only matters above 270). The one exception: when the plan runs the heater *on
   purpose* in the current quarter (it is the cheapest heat there and within the heater's power cap), the
   degree-minute part lets the increase through; hot water still blocks it;
6. writes the value (live mode only) and records a decision.

**No back-and-forth writes (v0.4.5).** When the plan wants to step back to a value it wrote in the last few hours
(… 0 → −1 → 0), or plans to step away and back within three hours, the planner compares holding the current value
for three hours with holding the new one, both priced by the same simulation it plans with. If switching would gain
less than 0.15 × the reference price (a few öre) and holding the current value actually saves a write, it keeps the
current value. Reason **Settled** (`settled`) says so: *Offset −1 (base −2): holding −1; switching to +0 would gain
only 0.03 SEK in the next 3 h.* It never settles when the house is below or above the comfort band, near the floor,
in a robustness bump, a heater decision or a lifted quiet night, and the guard's own rules (degree minutes, hot
water, override, external change, release) act on the result as before. The *Requested offset* sensor shows
`settle` (the pair and the gain) and `wobbles_24h` / `writes_avoided_24h`; diagnostics carry the same counts.

When inputs are missing it degrades step by step instead of stopping: **planning → simple rules → hold →
release to the fallback offset**.

**Hot water.** A hot-water cycle stops the flow to the radiators, and the pump repays that heat afterwards
through its degree minutes. The planner therefore does not raise its base in the hours with much hot water, and
it never raises the offset into a cycle: during hot water the degree minutes fall by about (calculated supply −
22 °C) per minute, so a higher offset only drains them faster and starts the immersion heater as the cycle ends.
A 25-minute cycle at 30 °C costs about 200 degree minutes. The planner plans with that drain and learns its rate.

**Comfort target and band (v0.4.7).** The planner aims at the comfort target; the band below and above it is the
room it may use when prices make it worth it: pre-heat before dear hours, coast through them. Since v0.4.7 every
kelvin below the target costs, in the plan, the heat-pump energy it saves at the mean price of the coming hours, so
a colder house is no saving in itself and the house stays at the target on average. Before, the target was only a
weak pull inside the band and the plan settled 0.1–0.3 K under it with a perfect model (more with a cold or
capacity-limited house). Above the target heat still costs what it costs: a house that is too warm is let to cool.
With the floor heating planned jointly only the upper zone's loss to outdoors counts, as the heat it loses
downstairs comes back through the slab.

**Flexibility** sets how far the plan moves for price: at 0 it keeps the house close to the target, at 50 it moves
inside the band and holds the target on average, at 100 it also lets the house run cooler for money. In a simulated
mild winter week (perfect model, target 20 °C, band 0.8/0.8 °C) the daily mean was +0.07, +0.01 and −0.23 K from
the target at 0, 50 and 100, against −0.10 K at 50 before v0.4.7.

**Below the comfort band** the planner may go up to 2 steps above the base even while trust allows only 1
(never during hot water or near the heater threshold). Moves down for price stay within the trusted authority.
The planner also uses the indoor estimator's running correction of the model (the disturbance `d`), so a model
that leaves the house too warm or too cold is corrected between the nightly fits.

Each night it refits the house model (heat loss, thermal mass, sun, curve response, compressor capacity, degree
minutes) on up to 60 days of data. It also checks the fit against data it was not trained on. Trust rises only
when the model predicts well, and with it the *authority*: how far from the plain curve the planner may move.

The immersion-heater threshold (degree minutes at which the heater starts) is relearned every night. If you move
the pump's "DM start addition" (or the pump moves it itself, e.g. in very cold weather), the planner follows at the
next nightly fit: a lower (later) threshold as soon as the degree minutes sat below the old value without the
heater starting, a higher (earlier) one after the first heater start at the new level. A late start right after
hot water does not move it.

## Installation

### HACS (custom repository)

1. In HACS, open the menu → **Custom repositories**.
2. Add `https://github.com/jaclu010/ha-heatpump-planner` with type **Integration**.
3. Install **Heat Pump Planner** and restart Home Assistant.

The integration is not yet in the HACS default list or the Home Assistant Marketplace. Until it is, use the
custom repository above.

Each version is published as a GitHub release, so HACS shows the installed version and offers new ones as
updates. What changed is in [CHANGELOG.md](CHANGELOG.md).

### Manual

Copy `custom_components/heatpump_planner` into your `config/custom_components/` folder and restart Home
Assistant.

The only dependency is `numpy`, which Home Assistant already ships.

## Setup walkthrough

**Settings → Devices & services → Add integration → Heat Pump Planner.**

1. **Name, output and pump type.** Pick the offset entity. It needs `min`, `max` and `step` attributes and a range
   of at least 4 steps. Exhaust-air pumps (NIBE F750/F730/F470/S735) are detected and suggested.
2. **Temperatures.**
   - 1–4 indoor sensors in the zone this circuit heats.
   - The pump's outdoor sensor.
   - The **calculated** supply temperature (the curve target). This gives the best model; without any supply
     sensor, trust is capped at MEDIUM.
   - Suggestions are taken from the output entity's device and from entities without a device that share its
     name prefix (e.g. a template power sensor). Only sensors with a fitting unit count, and one with a current
     value wins over one that is `unknown`. Check them; they are only suggestions.
   - A validity attribute (e.g. `valid`) makes readings count only while that attribute is truthy.
3. **Price source.** Built-in Nord Pool, Home Assistant's Nord Pool integration, or any price entity. See
   [below](#price-sources-and-the-price-model).
4. **Fallback prices** (optional): a second source that fills hours the first one lacks.
5. **Price composition.** For spot prices: VAT, markup, energy tax and grid fees. For total prices: only an
   optional grid fee, added only when no source is spot.
6. **Weather.** Open-Meteo (recommended, no account) or a weather entity with hourly forecasts.
7. **Comfort.** These are starting values; afterwards they are entities you change day to day.
   - Comfort target.
   - Minimum temperature: a hard floor, day and night.
   - Night settings: a different target at night, with its start, workday end and weekend end times, a setback
     (−2 to +4 °C; negative is a warmer night) and a night floor. The quiet night (no boosting) is a separate
     switch afterwards, see [Night settings and the quiet night](#night-settings-and-the-quiet-night).
8. **Heat-pump signals** (all optional):
   - total, compressor and immersion-heater power;
   - degree minutes, compressor frequency and max frequency;
   - hot-water state and hot-water temperature;
   - a neighbouring zone, ventilation and defrost;
   - the measured supply temperature, and a few starting-model hints.
9. **Pump-side functions checklist.** Before you go live, turn off everything else that acts on the curve:
   - the pump's own price control (NIBE Smart Price Adaption, MyUplink price control);
   - heating schedules and holiday setbacks;
   - room-sensor compensation (NIBE 47394);
   - any other controller writing the offset (e.g. nibepi indoor or price control).

The planner starts in **shadow** mode. Power tariff, hot water and the heartbeat lease are configured later under
**Configure** (options); the power tariff and the lease are off by default, and hot water starts in shadow (its
*Hot-water control* select, see below).

To point an existing planner at a different output entity, use **Reconfigure**. The curve model is reset to its
starting values and the write history is cleared; the house model is kept.

## Price sources and the price model

| Source | Notes |
|---|---|
| **Nord Pool (built in)** | Day-ahead prices for one bidding area from Nord Pool's public data portal. Tomorrow's prices are fetched from 12:50 CET until they appear. Preliminary days are re-fetched up to twice. Several planners share one set of requests. |
| **Nord Pool integration** | Reads Home Assistant's core `nordpool` integration through its `get_prices_for_date` action. Shown only when that integration is set up. |
| **Price entity** | Any `sensor` or `event` entity with a price list in an attribute. Detected formats: `prices`, `raw_today`/`raw_tomorrow` (Nord Pool HACS), `prices_today`/`prices_tomorrow`, `rates` (Octopus), `data`, `today`/`tomorrow` (dicts or plain lists of 24/96 numbers), Tibber, Energi Data Service and ENTSO-e style lists. Units per kWh, MWh or cents are recognised. The setup step shows what it found. |

**Spot → total.** For spot prices the planner computes what you pay per kWh:

```
spot_part = spot × (1 + markup %) + fixed markup             (excl. VAT)
supplier  = spot_part × (1 + VAT %)                          (optionally no VAT on negative prices)
total     = supplier + energy tax + other fees + grid fee(t) (tax, fees and grid fee incl. VAT)
```

The grid fee has a day and a night rate with a day window (default 06:00–23:00). In the winter months the fees are
multiplied by a winter factor. Swedish areas get Swedish defaults (25 % VAT, energy tax 0.45 SEK/kWh, winter
months November–March). Other countries' defaults are not verified, so check them.

An optional **grid fee sensor** is used only as a check. If it disagrees with the configured fee for 3 days, a
repair issue appears. Tick "sensor includes energy tax" if your grid company's sensor shows tax + fee.

**Total prices** are everything you pay per kWh and are used as they are. The grid fee is added to them only when
no source is spot (neither the main nor the fallback source); with a spot source the grid fee belongs to the spot
composition.

**Consistency check.** With a fallback source, its totals are compared with the main source's wherever both have
prices (per hour when either source is hourly). If the median difference stays above 0.02 per kWh for 24 hours, the
repair "Price source problem" appears with the signed difference, and a hint when it equals the grid fee. It clears
after 2 hours at or below 0.01. A source that has not worked for more than 6 hours raises the same repair, naming
the source and its last error. Both clocks survive restarts; changing the price options starts them over.

Beyond the known prices, the planner estimates the rest of the 36-hour horizon from the last weeks' price profile.
Estimated hours are marked, and hot-water boosts are never planned on them.

> **Nord Pool note.** The built-in client uses Nord Pool's public data portal API. It is unauthenticated, and its
> terms of use are not documented. The planner keeps its use small: about 3–8 requests per day per area, shared
> by all planners, with a descriptive User-Agent. If you prefer, use Home Assistant's Nord Pool integration or
> any other price entity instead.

## Weather

- **Open-Meteo** (default): hourly temperature, wind, cloud cover and solar radiation. Your location is rounded to
  0.01° before it is sent. One request per hour. An optional API key uses Open-Meteo's commercial service.
- **Weather entity:** any weather entity with hourly forecasts. Solar radiation then comes from Open-Meteo
  (default), from an estimate based on cloud cover, or is left out.

The outdoor forecast is corrected toward your own outdoor sensor, but only at night, because pump sensors read
high in sunshine. If the forecast is unavailable, the planner holds the last values for up to 12 hours before it
falls back to simple rules.

**What the plan used, and how good the forecast is (v0.4.4).** Each step of the *Requested offset* sensor's
`plan` attribute carries the weather it was simulated with: `t_out` (°C, after the night correction), `ghi`
(W/m²) and `wind` (m/s). The status sensor's `forecast_error` attribute verifies the provider's outdoor forecast
against your outdoor sensor: every hour the forecast for 1, 6 and 24 hours ahead is remembered, and once that hour
has passed it is compared with the measured value (the mean of the readings within 30 minutes of the hour). It
shows the mean absolute error (`mae`, K), the `bias` (forecast − measured; positive = forecast too warm) and the
number of hours `n` per lead over the last 7 days, plus the weather `source` and its last fetch (`fetched_at`).
All hours count, so a sensor that reads high in sunshine shows up as a negative daytime bias. Radiation is not
verified (it is not measured). Hours are UTC hours, so the change to and from summer time loses or doubles none.

**Sun in the house model (v0.4.4).** The solar gain is fitted on the day-to-day variation of the radiation (each
hour's GHI minus its mean at that time of day over the fit window), not on the radiation itself. Daytime internal
gains (cooking, people at home, hot-water charging) follow the clock like the sun; fitted on GHI itself they were
taken for sun (one house: 3.5 × the default gain, worth about 11 K of outdoor temperature at a December noon).
With too few clear and overcast days in the window the gain stays at its default. The nightly fit report shows
`ghi_identifiable`, `ghi_day_corr` (how closely GHI follows its own daily profile) and the counted clear and
overcast days.

## From shadow to live

**Shadow** (the default) plans every quarter hour and shows the result in `sensor.<name>_requested_offset`
(attributes `plan`, `trajectory`) and in the status sensor's `would_write`. It never writes, publishes or switches
anything. Run it for at least a week:

- compare `requested_offset` with the offset your current controller sets (`observed_offset` attribute);
- check that `price_now` matches what you actually pay;
- read the `reason` sensor's explanations;
- look at `expected_savings_24h`, and at `model_confidence` as trust grows.

**Going live:**

1. Turn off every other controller that writes the offset (see the checklist and the nibepi section below).
2. Optionally set up the [heartbeat lease](#heartbeat-lease-and-the-node-red-revert-flow).
3. Set **Mode** to **Live**. The first write comes after a 5-minute grace period.
4. Watch **External override** for a day. If something else still writes the offset, the planner pauses for an hour.
   After three such changes in six hours it locks itself out and raises a repair issue. Press **Resume** once the
   other controller is off.

**Rolling back:** set Mode to **Off** or **Shadow**. When leaving live, the planner writes the fallback offset
(default 0) if the output still holds its last value.

Further protection:

- **Off:** stops planning.
- **Disabling or removing the entry while live:** writes the fallback offset.
- **Home Assistant stopping:** the planner tries to write the fallback if the offset is negative. This is best effort
  only, because MQTT may already be gone; the lease below is the real protection.
- **Home Assistant restarting with the lease enabled:** nothing is written. The planner is back within minutes, and
  the lease revert covers a restart that does not come back. A restart is recognised by its exit code (Core and
  Container installs) or by a `homeassistant.restart` call in the last 10 minutes (HA OS and Supervised, e.g.
  Settings → Restart). A restart the Supervisor makes on its own, such as during an update, counts as a stop.
  Without the lease a restart releases like a stop.

## Two zones: floor heating downstairs

Many houses feed two zones from the heat pump's single supply: radiators upstairs and a floor heating cast in a
concrete slab downstairs, whose room thermostats open and close the loops locally. Without a lower zone the
planner models one zone and sees the other floor only as a neighbouring temperature, so it under-estimates the
pump's electricity, does not know that a higher offset also heats the slab, and cannot use the slab, the best
heat store in the house.

With a lower zone (options → **Golvvärme / undre zon** / *Floor heating / lower zone*) the planner:

- **models both zones** on the shared supply: the radiator zone as before, and the slab (a slab node heated by the
  water while the loops are open, a room node it heats, losses to outdoor and coupling to upstairs). The slab's
  heat runs through the same COP model, so higher supply temperatures cost what they cost. The loop opening is
  either measured (loop heat status or the controller's PI output) or the thermostats are modelled around their
  setpoint;
- **learns the lower zone** in the nightly fit once there are about three days of lower-zone data. It needs the
  heat pump's power input: the room temperatures alone cannot tell how much heat goes into the slab (a thermostat
  holds the room at its setpoint whatever the load), the power splits it between radiators and slab. Until the
  lower zone is identified and validated it is planned as a neighbouring zone, exactly as before, and the
  setpoint holds the target (reason *Undervåningen ännu ej inlärd*);
- **plans the setpoint** (when the floor-heating control is live): per two-hour block it picks a setpoint around
  the lower comfort target (−1 … +2 °C once the lower model is trusted, narrower before) together with the curve
  offset, accounting for prices, the COP at the supply temperature, power-tariff peaks, comfort in both zones,
  and the upstairs side effect of a higher offset. On average downstairs stays at its target: the planner moves
  heat in time, it does not cool the floor to save money.

The local thermostat controller keeps regulating the loops in every mode; the planner only shifts setpoints.
The setpoint is never below the lower floor protection (lower comfort target − 1.5 °C), changes at most every
*minimum time between setpoint changes* (60 min) and at most *setpoint changes per day* (12) times, waits after a
change by someone else (the same pause times as the offset), and on leaving live, or when Home Assistant stops
(not on a restart), goes back to the fallback setpoint (default: the lower comfort target) if it still holds the
planner's value.

**Setting it up**

1. *Lower-zone room sensors*: one to four temperature sensors downstairs, e.g. the heat pump's own wired room
   sensor. A second page sets per-sensor offset, weight and stale time, as for the indoor sensors.
2. Optional *floor temperature sensors* and *loop states* (per loop a heat-status binary sensor or switch, or the
   controller's PI output in %). Without loop states the thermostats are modelled. *Always-open loops* is the share
   of loops without a thermostat (e.g. 12.5 % for one of eight loops).
3. *Setpoint outputs*: `number`, `input_number` or `climate` entities; the same setpoint goes to all of them
   (`climate.set_temperature` for climate entities). **Start with a placeholder `input_number`** (e.g. 15–25 °C,
   step 0.5) so nothing reaches the real thermostats while you watch the plan.
4. Set **Komfortmål nere** (*Comfort target downstairs*, starts at the upper comfort target) to the temperature the
   thermostats hold today; the learning uses it (or the room's daily median) as the setpoint where none was
   written.

**Mapping a floor-heating controller.** Controllers with a Modbus interface (for example an LK ICS.2) expose per
room the room temperature, the floor temperature, a writable setpoint, the heat status and the PI output. Read them
with Home Assistant's Modbus integration (or the vendor's integration): the room temperatures are lower-zone room
sensors, the floor temperatures floor sensors, the heat status (binary) or PI output (%) the loop states, and the
writable setpoints become `number` entities (Modbus `number`/template number) or `climate` entities (Modbus climate)
listed as setpoint outputs. All rooms get the same setpoint; per-room offsets belong in the controller.

**Passive slab (v0.4.2).** While the floor-heating control is *shadow* (or off), or there is no setpoint output at
all, the slab is still planned physically once the lower zone is identified: the loops open and close around the
setpoint in force (the setpoint entity's current value, else the lower comfort target), heat flows from the supply
into the slab and from the slab into the rooms and upstairs. Every candidate offset plan is priced with that
simulation: a higher offset partly goes into the slab (and through the same COP), heat stored in the slab at the end
of the horizon counts as heat the thermostats will not buy later, and overheating downstairs above its comfort band
costs comfort. Nothing is written to the thermostats. Until the lower zone is identified it is planned as a
neighbouring zone, as before.

**Shadow first.** The **Golvvärmestyrning** select (*Floor-heating control*) is *shadow* by default and is
independent of the main mode: in shadow the offsets are planned with the setpoint that is in force, and the
setpoint plan is only a preview (sensor **Golvvärme: önskat börvärde**, attributes `plan`, `reason`,
`explanation`, `would_write`). *Live* writes only while the planner itself is live. Watch a few days of shadow
plans and the **Uppskattad temperatur nere** sensor before switching to live, and switch the setpoint outputs from
the placeholder to the real entities only then.

## The electric heater

On an exhaust-air pump in a cold spell the compressor can run at its current maximum frequency for hours, and the
pump may lower that maximum itself for a while (e.g. around midnight). A higher offset then adds no compressor
heat: it only drains the degree minutes until the electric heater starts, at whatever hour that happens to be.

**Priced, not avoided (v0.4.2).** The planner treats the heater as a heat source with a price: its energy at the
slot price (COP 1) plus any power-tariff peak it causes, against the comfort cost of coasting, a later heater run
in dearer hours, or compressor heat stored earlier. In practice:

- when the compressor is saturated (or will be: the learned hourly capacity, and for the first hour the live max
  frequency if you map it), the plan does not raise the offset just to drain degree minutes. Reason
  **Compressor at capacity** (`saturated`) says so and what the heater is planned to use;
- before a saturated cold night it stores heat earlier in cheaper hours (compressor first) and lets the house coast
  through expensive ones;
- if the heater is still needed, it runs in the cheapest hours: running it on purpose in a cheap night quarter is
  fine (it is silent, so it also suits a quiet night). Reason **Heater on purpose (cheap)** (`heater_cheap`);
- a heater run in an expensive hour happens only when it is still the cheapest option; the old hard avoidance
  (reason `heater_avoid`) is now one candidate the plan compares by cost, and the fallback when degree minutes are
  not mapped;
- the cold-case safety bump no longer raises the offset into a saturated compressor when that barely helps and
  only moves the heater into a dear hour; it picks the cheapest early block that keeps the minimum temperature.

**Not saturated while the compressor has headroom (v0.4.5).** With the compressor frequency mapped, a compressor
running clearly below its current maximum (10–80 % of it, not making hot water) is not treated as at its capacity
in the next hour or two: the near-term capacity is raised to what the measured lift would be at the max frequency
(at most 2.5 × now), and the `saturated` reason is not given for those blocks. In the field a cold house with the
compressor at 30 Hz was reported as *Compressor at capacity* and the plan stayed at the base: the learned capacity
was biased low because hours at the max frequency during a lowered maximum (e.g. 85 of 102 Hz) were scaled by the
hourly profile instead of their own maximum. The nightly fit now scales each hour by its own max frequency, and its
report shows `capacity` and the electricity-fit candidate (`elec_candidate`, with the share of capacity-clipped
hours) even when that fit is rejected.

**An electricity model the data can identify (v0.4.7).** The electric model (standby p0, level k_e, the supply-
temperature term γ and the load term η) is fitted each night from the pump's power. With the supply tied to the
indoor temperature the γ and η terms look the same in the data, and the free fit split them arbitrarily and was
rejected every night, keeping a starting model about a quarter too high in energy. Now γ and η are fitted apart
only when the data separate them, else as one curvature on the starting model's shape, and a fit is accepted only
when its energy over the fit hours matches the measured. `elec_candidate` shows the form (`split` / `merged`), the
collinearity (`corr`, `cond`) and both energy errors. A measured supply temperature and the compressor frequency
sharpen the capacity fit: the status sensor's `hints` and the options overview name the ones not set.

Map the degree minutes, the heater power and (for the live capacity) the compressor frequency and the max
frequency. Under **Configure →
Electric heater** set the pump's *degree minutes per heater step* (NIBE: the DM difference between additional
steps; 100 by default, some installations use 50).

**Heater max-power output (optional).** Pick a `number` entity for the heater's max power in kW (e.g. NIBE's
*max internal additional power*). The planner then plans, per tariff interval, the highest power (in 0.5 kW
steps by default) that keeps the forecast interval average of the whole property (base load + compressor + hot
water + heater) at or below the **Effekttak** (*Power-peak threshold*) number; at 0 it uses this month's peak so
far, so the heater never raises the monthly peak. Only intervals where the heater would push the average over the
threshold are limited. A higher power is allowed only where the plan prices the extra peak as worth it, or when the
indoor temperature falls below your minimum: then the heater goes back to its nominal power at once (logged).

- **Reactive guard:** with a property power meter, the running interval is projected from its energy so far and
  the power now; if it would end above the threshold while the heater runs, the power is cut at once (outside the
  minimum interval, but within the daily budget) and restored once the interval allows it.
- **Rationed writes:** the setting is stored in the pump's EEPROM on many models, so the planner writes it only on
  a change of at least one step, at most every 15 minutes and 12 times a day (options), verifies each write by
  read-back and pauses after a change by someone else.
- **Release:** leaving live, the *Heater control* select leaving live, and Home Assistant stopping (not a restart
  with the heartbeat lease) put the heater back to its nominal power (the option, default the entity's maximum),
  if it still holds the planner's value. The heartbeat lease carries both values for the gateway.
- **Shadow first:** the **Heater control** (*Elpatronstyrning*) select is *shadow* by default and live writes only
  while the planner is live too. In shadow the plan uses the power in force and the sensor **Heater: planned max
  power** shows what it would write (`would_write`).

Without the output nothing changes; without degree minutes the heater stays the v0.4.1 avoidance.

**Heater-cap policy (v0.4.3, optional).** Two options under **Configure → Electric heater** change how the
heater's max power is chosen when a power tariff with a day and a night group is set up:

- **Heat pump day allowance, minimum** (F_min, kW). In the day group the heat pump *in total* (compressor, hot
  water and heater) may draw `allowance = max(F_min, day peak − house)`, where *day peak* is this month's peak of
  the day group (the same free level the tariff uses) and *house* is the property meter minus the heat pump's own
  power. The heater gets what is left: `allowance − forecast compressor and hot-water draw` of the interval,
  rounded down to the power step, never below 0. Example: day peak 5.5 kW, house 1.0 kW → the pump may use
  4.5 kW. With a day peak of 4.5 kW, 3.5 kW is below a minimum of 4.0, so the pump may use 4.0 kW: the minimum
  can raise the month's day peak a little, on purpose. For the running and the next tariff interval *house* is
  the last hour's average; later intervals use the learned base-load profile (also property minus heat pump, from
  the *Heat pump power for base load* entity, else the heat-pump power entity; without either, the whole
  meter counts as house and the allowance is lower). A property meter that also measures other buildings or an
  EV charger is fine: the tariff bills the property.
- **Do not cap the heater in the night group.** The heater may use its nominal power at night (no threshold,
  no reactive cut there).

The plan uses these caps per slot: the exact simulation and the heater-share / degree-minute pricing see the
heater limited in the day and free at night, so the optimizer can store heat in the (usually cheaper) night
before a capped day. The plan's price comparison never lifts the policy's caps; only the minimum temperature
does (the heater back to nominal at once). The reactive guard applies the same rule to live data (the allowance
from the house load measured now), still within the daily write budget. In shadow the sensor previews the caps.

How it combines with the **Effekttak** number: at 0 the policy alone decides in the day group, and the night
group keeps v0.4.2's behaviour (this month's night peak) unless the night option is on. Above 0 it is a hard
ceiling on the property's interval average on top of the day allowance (the lower of the two wins); with the
night option on it does not apply in the night group. With both options unset everything is as in v0.4.2.

The sensor **Heater: planned max power** shows `group` (the tariff group now), `allowance_kw`, `house_kw`,
`day_peak_kw`, `uncapped` (night, no cap), `allowance_plan` (the allowance per interval), `plan` (the planned
cap per interval), the guard's `live_allowance_kw` / `live_house_kw`, `threshold` (the property threshold of
the current slot: in the day rule the allowance plus the house load) and `thresholds_by_group`.

**Write only when the cap binds (v0.4.4).** With either policy option set, the max power is a guard against a new
peak, not a setpoint that follows the allowance. (A week in shadow showed v0.4.3 re-targeting the allowance about
every 15 minutes by ±0.5 kW, 20–40 times a day, while the heater never came near it; live it would have spent
its 12 writes a day for nothing and then kept whatever low value came last.) Now:

- **Binding only.** A cap is written only when, within the next hour, the heater's draw (as planned, or what it
  draws now if that is more) would take the property within 0.2 kW of the threshold. Otherwise the value in force
  stays, or goes back to nominal (see increases).
- **Then with hysteresis.** The cap written is the lowest room of that hour minus the 0.2 kW margin, rounded down
  to the power step. A cap in force is lowered at once only when it would let the property exceed the threshold
  itself (safety; the reactive guard on the meter still cuts within the interval). It is raised only when the new
  value is at least 1.0 kW higher and has been wanted for 30 minutes; a heater that draws the full cap in force
  counts as still needing it.
- **Budget.** Two of the daily writes are kept for releases. Leaving the day group with the night uncapped, and
  the minimum-temperature release, always pass, whatever the budget. The last normal write may only raise the
  cap: with the budget spent while capped, the higher value stays (towards comfort).
- **Shadow runs the same logic** on the value live would have written: `would_write` is what live would write
  now (empty when it would hold), `shadow_cap` the value live would have in force, `would_writes_24h` the writes
  live would have made in the last 24 hours (`writes_24h` counts the real ones), `guard_detail` why it holds or
  writes (`not_binding`, `binding`, `binding_hold`, `raise_pending`, `raise`, `release_soon`, `leave_day`,
  `uncapped`). A week of shadow with `would_writes_24h` well under the budget is the sign to go live.

Without either policy option the heater output behaves exactly as in v0.4.3.

**Fixed daytime cap (v0.4.6, optional).** The option **Fixed daytime heater cap** (*Fast elpatrontak dagtid*,
kW) under **Configure → Electric heater** gives the heater one max power for the whole day tariff group, whatever
the forecast house and compressor load or the degree minutes. Example: 2 kW from 06 to 23 and the nominal 6.5 kW
from 23 to 06 (with **Do not cap the heater in the night group** on). 0 means *heater only at night*. Empty = off
(v0.4.5's behaviour).

- **It replaces the day allowance.** While it is set, *Heat pump day allowance, minimum* is ignored. The value is
  rounded down to the power step (within the entity's min and the nominal power); at or above the nominal power it
  changes nothing.
- **The plan knows it.** The exact simulation and the heater pricing see the heater at the fixed cap in every
  day slot, so where the compressor has headroom the plan stores heat before 06:00 and uses cheap day hours
  instead of letting the house sag into the evening. The plan's price comparison never lifts it. A house whose
  compressor is at its capacity day and night (the heater already running on its degree minutes) has nothing
  left to store with: there a low cap means a colder day and minimum-temperature releases (see the 0.4.6
  simulation in the changelog). Start in shadow and compare.
- **Writes.** The guard writes the fixed value when the day group starts and nominal when it ends (night
  uncapped): two writes a day. No binding check, no hysteresis, no raise for degree minutes or a heater drawing
  the full cap, no reactive cut. Shadow logs the same two `would_write` values.
- **Only the minimum temperature lifts it.** Below the *Minimum temperature* (indoor minus its uncertainty) the
  heater goes back to nominal at once, as before (`heater_cap_emergency`). The fixed value comes back once indoor
  is 0.2 °C above the minimum (at most one write per *Minimum time between writes*); the same applies to the
  06:00 step down after a cold night.
- **With the Effekttak.** Above 0 the *Effekttak* (*Power-peak threshold*) number still limits on top: the lower
  of the fixed cap and what keeps the interval at the Effekttak wins, and the meter-driven cut can lower the cap
  within the running interval. Those are the only other writes; the fixed value comes back 30 minutes after the
  need is gone.
- **The night group.** With *Do not cap the heater in the night group* on, the night is uncapped. With it off,
  the night keeps the v0.4.2 / v0.4.4 behaviour (the heater kept under this month's night peak, written only
  where that binds), so a fixed day cap with the night option off can still write at night.
- **Needs the power tariff.** The day group is the power tariff's day group (its hours, weekdays and months;
  DST follows the local clock). With the tariff off there is no day group: the fixed cap is not applied, a repair
  issue says so, and the heater output follows the other options. With the *single* preset (one group all day)
  the fixed cap applies around the clock.
- **Option changes** reload the entry; the next tick (after the usual start-up checks) writes the new value once.
  After a Home Assistant restart in the day the cap written is the day value, not nominal.

The sensors: *Heater: max-power reason* shows `heater_cap_fixed`; *Heater: planned max power* adds `fixed_kw`
(the rounded value in use), `fixed_inactive` (`no_tariff` when set but not applied) and `explanation`, e.g.
*Heater max 2.0 kW (fixed daytime cap).* / *Elpatron max 2.0 kW (fast tak dagtid).* `guard_detail` reads
`fixed` (holding), `fixed_day` (writing the fixed value) or `emergency_hold` (waiting to return after the
minimum-temperature release). The diagnostics carry the option (`day_fixed_option_kw`) in the heater report.

**Planned heater energy.** `heater_kwh_planned_24h`, `heater_cost_planned_24h` and
`heater_kwh_planned_cheap` / `_mid` / `_dear` are the heater energy (and its cost) the *plan* expects over the
next 24 hours, by price third; they are not measured values (the measured heater energy is in the *Heater energy
today / this month* sensors). The old names `heater_kwh_24h`, `heater_cost_24h` and `heater_kwh_cheap` / `_mid`
/ `_dear` carry the same values in v0.4.4 and will be removed in v0.4.5.

## Migrating from nibepi price or indoor control

If nibepi (Node-RED for NIBE pumps) controls your curve offset today:

1. **Shadow first.** Leave nibepi running and add the planner in shadow mode. Its `observed_offset` shows what
   nibepi writes, so you can compare the two.
2. **Mark known regime changes.** Learning treats data before and after a change separately. If you changed pump
   settings recently (curve, room setpoint, room-sensor factor), call `heatpump_planner.add_regime_break` with
   that time.
3. **Before going live, in nibepi:** turn off price control, weather control and indoor regulation, so nothing
   but the planner writes register 47011. nibepi stays as the Modbus/MQTT gateway that the planner writes
   through.
4. **In Home Assistant:** disable automations that write the room setpoint (47398) or feed nibepi's indoor
   control. Leave 47398 at a constant value.
5. **Install the lease revert flow** (next section) in nibepi's Node-RED.
6. Switch to live in the evening and watch it.
7. **After two weeks**, remove the helpers and automations the planner replaced (quiet-night helpers, the desired
   room-temperature sensor and similar).

Useful extra NIBE registers to poll, if you can:

- 43123 (allowed max compressor frequency): improves night-capacity modelling;
- 43136 (compressor frequency, actual): tells the planner when the compressor has headroom (v0.4.5);
- BT7 (40013): needed for hot-water boosts;
- 48072 (diff start addition, read once): tells you the immersion-heater threshold;
- 47209 (DM difference between additional steps, read once): the *degree minutes per heater step* option;
- 47212 (max internal additional power): the optional heater max-power output (v0.4.2). Polled and written
  through the same gateway as 47011.

## Heartbeat lease and the Node-RED revert flow

Nothing inside Home Assistant can protect the house while Home Assistant is down. If it stops while the offset
is negative, the house keeps heating less than the plain curve.

The **lease** lets the pump gateway undo that. Enable it under **Configure → Advanced → Safety**. In live mode the planner then
publishes a retained MQTT message every 15 minutes:

```json
{"ts": 1763300000, "offset": -2, "fallback": 0, "expires": 1763301800}
```

- The topic is `heatpump_planner/<entry_id>/heartbeat` by default.
- When the planner leaves live mode it publishes `{"ts": ..., "expires": 0}`, which tells the gateway to stop
  enforcing.
- With the heater max-power output live (v0.4.2) the payload also carries `"heater_cap"` (the power in force, kW)
  and `"heater_fallback"` (its nominal value). On an expired lease the gateway should set the heater's max-power
  register back to `heater_fallback` when it is below it, the same way it reverts the offset. In the flow below,
  the check node's second output does this for the max-power register (47212 in the example), once per expired
  lease. Without the heater output the payload has no `heater_fallback` and that output stays silent.
- Alternatively, the lease can update an `input_datetime`, `input_number` or `counter` helper.

The flow below is for nibepi's Node-RED. It remembers the last heartbeat and the current 47011 (and, for the
heater output, 47212) value. Once a minute it checks the lease. If the lease has expired (no heartbeat for 30
minutes) and 47011 is below the fallback, it sets 47011 to the fallback; if the heater's max power is below its
`heater_fallback`, it sets that back too; once per expired lease.

**Adjust before deploying:**

- the broker settings;
- the nibepi topics. They are shown as `homeassistant/nibe/modbus/47011` (state) and `.../47011/set`
  (command), and the same for 47212; use your nibepi MQTT prefix (drop the 47212 nodes if you do not use the
  heater output).

The payload handling accepts a plain number or a JSON object with `data` or `value`. Test the flow once: stop Home
Assistant on a mild day while live at a negative offset, and check that 47011 reverts after about 30 minutes.

```json
[
  {"id": "hpp_lease_in", "type": "mqtt in", "name": "planner heartbeat", "topic": "heatpump_planner/+/heartbeat",
   "qos": "1", "datatype": "json", "broker": "hpp_broker", "wires": [["hpp_lease_store"]]},
  {"id": "hpp_lease_store", "type": "function", "name": "remember lease",
   "func": "flow.set('lease', msg.payload);\nreturn null;", "outputs": 1, "wires": [[]]},
  {"id": "hpp_offset_in", "type": "mqtt in", "name": "47011 state", "topic": "homeassistant/nibe/modbus/47011",
   "qos": "0", "datatype": "auto-detect", "broker": "hpp_broker", "wires": [["hpp_offset_store"]]},
  {"id": "hpp_offset_store", "type": "function", "name": "remember 47011",
   "func": "const p = msg.payload;\nconst v = Number(typeof p === 'object' && p !== null ? (p.data ?? p.value) : p);\nif (Number.isFinite(v)) flow.set('offset', v);\nreturn null;",
   "outputs": 1, "wires": [[]]},
  {"id": "hpp_heater_in", "type": "mqtt in", "name": "47212 state", "topic": "homeassistant/nibe/modbus/47212",
   "qos": "0", "datatype": "auto-detect", "broker": "hpp_broker", "wires": [["hpp_heater_store"]]},
  {"id": "hpp_heater_store", "type": "function", "name": "remember 47212",
   "func": "const p = msg.payload;\nconst v = Number(typeof p === 'object' && p !== null ? (p.data ?? p.value) : p);\nif (Number.isFinite(v)) flow.set('heater', v);\nreturn null;",
   "outputs": 1, "wires": [[]]},
  {"id": "hpp_tick", "type": "inject", "name": "every minute", "repeat": "60", "once": true, "onceDelay": "30",
   "topic": "", "payload": "", "payloadType": "date", "wires": [["hpp_check"]]},
  {"id": "hpp_check", "type": "function", "name": "revert when the lease expired",
   "func": "const lease = flow.get('lease');\nconst now = Date.now() / 1000;\nif (!lease || !lease.expires || now < lease.expires) return null;\nif (flow.get('reverted') === lease.ts) return null;\nflow.set('reverted', lease.ts);\nconst out = [null, null];\nconst offset = flow.get('offset');\nif (offset !== undefined && offset < lease.fallback) {\n  node.warn('Heat Pump Planner lease expired: setting 47011 to ' + lease.fallback);\n  out[0] = {topic: 'homeassistant/nibe/modbus/47011/set', payload: String(lease.fallback)};\n}\nconst heater = flow.get('heater');\nif (lease.heater_fallback !== undefined && lease.heater_fallback !== null && heater !== undefined && heater < lease.heater_fallback) {\n  node.warn('Heat Pump Planner lease expired: setting 47212 to ' + lease.heater_fallback);\n  out[1] = {topic: 'homeassistant/nibe/modbus/47212/set', payload: String(lease.heater_fallback)};\n}\nreturn out;",
   "outputs": 2, "wires": [["hpp_set"], ["hpp_set"]]},
  {"id": "hpp_set", "type": "mqtt out", "name": "set register", "topic": "", "qos": "1", "retain": "false",
   "broker": "hpp_broker", "wires": []},
  {"id": "hpp_broker", "type": "mqtt-broker", "name": "broker", "broker": "localhost", "port": "1883",
   "clientid": "", "usetls": false, "keepalive": "60", "cleansession": true}
]
```

**Economics (v0.3).** With a heat-pump power input mapped, the planner keeps its own ledger of what the pump's
electricity cost. Every quarter hour it prices the measured energy (the power input includes the immersion
heater; the heater input is counted separately) with the same total price the planner plans with. Per day and
month you get the cost, the *flat cost* (the same energy at that day's time-weighted mean price) and the
**price-shift gain** = flat cost − cost: what moving energy between the day's hours earned. A quarter hour without
a power reading is *missing*, not zero, and is left out of every sum (see `missing_h`); energy without a known
price stays in the kWh but not in the money sums (`unpriced_kwh`). The ledger is stored and survives restarts.

**Power tariff peaks (v0.3).** A peak caused by bad data, e.g. after lost recorder data where one hour carries
the energy of many, no longer disables the peak logic for the rest of the month: meter readings or statistics that
span a gap are not counted, and any interval above the meter's physical limit (option, default 17.3 kW =
3 × 25 A) is rejected and logged. Stored peaks above the limit are dropped on load, and the action
`clear_month_peak` removes a wrong peak by hand. When planning, the peak forecast adds the house's learned base
load (meter minus heat pump, by weekday and hour), the immersion-heater risk near the degree-minute threshold and
the hot-water cycles likely in that hour, so the planner avoids stacking pump load on the house's own peaks.

**Hot-water plan (v0.3).** With the hot-water priority input (and ideally the tank temperature) mapped, the planner
learns when hot water is used: normal cycles by hour, and *big draws* (the tank sensor falls below 20 °C, or the
pump recharges for more than 75 minutes), how often they come and at what time. It then values a pre-charge
(heating the tank once to the boost stop temperature, e.g. through a one-time-increase select option) in each
cheap slot: the hot-water electricity it avoids later at the prices it would have run at, plus the immersion
heater those cycles would likely have started and their power-tariff charge, against the boost electricity (at a
lower COP for the hotter tank) and the extra standing loss. It plans a boost only when the net gain beats the
minimum spread.

**Hot-water control (v0.4.8).** The *Hot-water control* select (*Varmvattenstyrning*; off / shadow / live, default
shadow) decides what happens with the plan, like the heater and floor-heating selects: *off* plans no boosts (the
draw pattern is still learned, and the sensor says it is off), *shadow* plans and reports but switches nothing (the
logbook and `would_boosts_24h` show the boosts it would have made), *live* switches the boost output, but only
while the planner is live too; it is the one control for the boosts (v0.4.8 retired the *Hot-water boosting*
switch). Live needs a boost output (*Boost
control* under Configure → Hot water) and is refused without one. Leaving live (the select, the planner mode or
unloading the integration) during a boost ends it at once: the normal option is selected again, or the switch is
turned off. The select exists once hot-water learning or a boost output is configured.

The "Hot-water plan" sensor shows what it would do in shadow and live, so you can judge it before going live:
*Pre-charge suggested* (the time is in `next_boost`), *No pre-charge
pays off* (the best time and its net against the minimum gain it must beat, `required_gain`), *No possible time*
(`excluded` counts the times each rule ruled out: unknown prices, quiet hours, the day tariff window, the daily
limit, the minimum gap, a tank already hot), *Learning the draw pattern* or *Off*. Until it has five days of data,
hot-water boosting uses the v0.2 cheapest-window rule.

If you prefer a Home Assistant-side watchdog, the diagnostic `heartbeat` sensor holds the time of the last
completed planning round.

## Entities

All entities belong to one device per planner. "(diag)" marks diagnostic entities. Since v0.4.7 the device page
groups them: the controls below are configuration entities, the planner's own state (status, the heater's
max-power reason, the external-override, input-problem and prices-tomorrow flags, the refit button, last write,
heartbeat, model confidence) diagnostics. Entity ids are unchanged; entities with a category are left out of
auto-generated dashboards, cards that name them keep working.

**Sensors**

| Entity | State | Notable attributes |
|---|---|---|
| Status (diag) | `off`, `shadow_mpc`, `shadow_rule`, `live_mpc`, `live_rule`, `hold`, `idle`, `override`, `lockout`, `stalled` | `tier`, `trust`, `authority`, `guard_reason`, `would_write`, `health` (v0.4.7 also the optional `supply_measured`, `freq` and, with a lower zone, `loops`), `hints` (v0.4.7: each optional input not set, with the options page that sets it), `last_records`, `warnings`, `lower` (with a lower zone: health, identified, trust, joint, mode, reason; v0.4.7 `fit` fresh / kept / prior, `fitted_at`, `fit_reasons`; the diagnostics download also `kappa`), `forecast_error` (outdoor forecast `mae` / `bias` / `n` for `1h`, `6h`, `24h` over 7 days, `source`, `fetched_at`) |
| Requested offset | the offset the planner wants now | `base_offset`, `neutral`, `observed_offset`, `next_change`, `plan` (per step also `t_out`, `ghi`, `wind`: the weather it was simulated with), `trajectory`, `settle`, `wobbles_24h`, `writes_avoided_24h` (v0.4.5) |
| Reason | why (e.g. `preheat_cheap`, `coast_expensive`, `quiet_night`, `floor_protect`; `base_clamped_low` / `base_clamped_high` when the plain curve would need an offset outside your offset range, so the planner holds the limit; v0.4.2 `saturated` and `heater_cheap`, see [The electric heater](#the-electric-heater); v0.4.5 `settled`, see [How it works](#how-it-works)) | `explanation` (with the heater's planned kWh and cost when it matters) |
| Indoor estimate | estimated indoor °C | `sigma`, `d`, `sensors` |
| Effective target | target °C now | `lower`, `upper`, `floor`, `quiet`, `night` |
| Price now | total price per kWh | `spot`, `known_until`, `source`, `p_ref`, `prices` |
| Expected savings 24 h | planned saving against holding the plain curve | costs, comfort cost, heater kWh |
| Savings today / this month | realised saving (a model estimate) | predicted saving, degree-hours below the band |
| Cost today / this month | measured pump electricity × slot price (only with a power input) | `kwh`, `flat_cost`, `gain`, `gain_pct`, `heater_kwh`, `heater_cost`, `heater_kwh_cheap` / `heater_kwh_mid` / `heater_kwh_dear` (v0.4.2), `share_cheap_pct` / `share_mid_pct` / `share_dear_pct` (energy in the day's cheapest / middle / dearest third of quarter hours), `missing_h`, `unpriced_kwh`, `planned_kwh` / `realized_kwh` and `planned_cost` / `realized_cost` (same quarter hours); today also `mean_price` and `history` (the last 30 days); the month also `days` and `peaks` (the heat pump's kW and share in each of the month's tariff peaks) |
| Price-shift gain today / this month | flat cost − cost | as above |
| Heat pump electricity today / this month, Immersion heater today / this month | kWh | as above |
| Hot-water plan | the plan's verdict: `boost` (a pre-charge is suggested), `not_worth_it`, `no_slot`, `learning` or `off` (the hot-water control or the planner is off; v0.4.8) | `status` (`learning` / `ready` / `off`), `plan_state`, `mode` / `effective_mode` (the hot-water control and the mode boosts run in, v0.4.8), `next_boost`, `gain`, `required_gain`, `excluded`, `enabled` (the hot-water control is live), `would_boosts_24h`, `last_would_boost`, `would_boost` (start, end, boost kWh and cost, avoided kWh and cost, heater kWh and cost, tariff value, net value), `best_rejected`, `value_24h`, `pattern` (cycles per day, cycle minutes, hot-water power and COP, big-draw days, share and hour, today's / tomorrow's big-draw probability, standing loss), `explanation` |
| Model confidence (diag) | % | the learned parameters, fit metrics, regime breaks; v0.4.7 under `elec` the electric model's `fit` (split / merged / joint / prior), `p0` and `gamma` |
| Month peak, day / night | the month's peak level per tariff group, kW (only with the power tariff) | `peaks`, `rate`, `planned_peak`, `cap_used`, `rejected` (intervals not counted: `gap` or `limit`) |
| Next hot-water boost | time (only with hot water) | `blocks`, `last_boost`, `skipped_reason` |
| Last write (diag), Heartbeat (diag) | times | `value`, `reason`, `writes_24h` |
| Floor heating: desired setpoint (only with a lower zone) | the planned lower-zone setpoint now | `reason` (`charge_slab_cheap`, `coast_slab_expensive`, `low_shift`, `hold_low_target`, `low_floor_protect`, `low_adjacent`), `explanation`, `mode`, `effective_mode`, `guard_reason`, `would_write`, `current`, `target`, `last_write`, `hold_until`, `writes_24h`, `joint`, `identified`, `trust`, `heat_kwh_24h`, `plan` |
| Heater: planned max power (only with the heater output) | the planned heater max power now, kW | `reason`, `mode`, `effective_mode`, `guard_reason`, `would_write`, `current`, `nominal`, `threshold`, `projected_kw` (the running interval's projection), `last_write`, `writes_24h`, `would_writes_24h`, `shadow_cap`, `guard_detail`, `peak_kw` / `peak_uncapped_kw` / `peak_avoided_kw` (forecast peak with / without the caps), `heater_kwh_planned_24h`, `heater_cost_planned_24h`, `heater_kwh_planned_cheap` / `_mid` / `_dear` (planned, not measured; the old names `heater_kwh_24h`, `heater_cost_24h`, `heater_kwh_cheap` / `_mid` / `_dear` are deprecated, removed in v0.4.5), `planned_now`, `plan`; with the policy also `group`, `allowance_kw`, `house_kw`, `day_peak_kw`, `uncapped`, `allowance_plan`, `live_allowance_kw`, `live_house_kw`, `thresholds_by_group`; with the fixed daytime cap (v0.4.6) `fixed_kw`, `fixed_inactive`, `explanation` |
| Heater: max-power reason (diag, only with the heater output) | `heater_cap_peak`, `heater_cap_release`, `heater_cap_emergency`, `heater_cap_reactive`, `heater_cap_fixed` | `guard_reason` |
| Estimated temperature downstairs (only with a lower zone) | lower-zone room °C | `sigma`, `slab`, `loop_opening`, `sensors`, `trajectory` |

Large attributes (`plan`, `trajectory`, `prices`, `health`, `last_records`, `blocks`, `events`, `history`, `peaks`,
`would_boost`, `best_rejected`, `pattern`) are not stored in the recorder.

For a chart, the `plan` attribute holds one entry per decision block: start, offset, base, supply temperature,
indoor temperature at the end, kWh, price and reason. The `trajectory` attribute holds the predicted indoor
temperature per quarter hour. Both work with apexcharts-card, or use the `get_plan` action.

**Binary sensors:**
- Night settings active (`ends`, `early`, `quiet`: the quiet night is on too);
- External override (problem, diag): another writer changed the offset (`events`);
- Input problem (problem, diag): lists inputs that are stale, missing or implausible. A heat-pump input is
  stale when its device has stopped reporting, or when a value that should move has not changed for hours on
  a device that still reports (a register no longer read): outdoor, hot-water and neighbouring-zone
  temperatures after 6 h; degree minutes after 6 h and the calculated supply after 12 h, both only while the
  compressor heats the house; a running heater after 12 h; compressor and pump power while running after 24 h.
  A value at rest may hold for weeks: the immersion heater or compressor at 0 kW, a fixed max frequency, the
  supply at its minimum. A short MQTT reload does not count;
- Prices for tomorrow (diag).

**Controls.** These are stored by the planner; changing them replans within about a minute, without a reload. All are
configuration entities (v0.4.7; before, only those marked config).

| Entity | Range |
|---|---|
| Mode (select) | off / shadow / live |
| Comfort target | 15–25 °C |
| Minimum temperature | 10–24 °C |
| Flexibility | 0–100 % (50 = balanced: the target on average, the band for price; lower = comfort first, higher = money first, see [How it works](#how-it-works)) |
| Max authority (config) | 0–5 offset steps from the plain curve once the model is trusted |
| Night settings (switch); Quiet night (switch); No boosting at night (switch, config) | see below |
| Night setback, Night floor | −2–4 °C (negative: a warmer night), 10–24 °C |
| Night starts / Night ends, workdays / Night ends, weekends (time) | start 18:00–23:59, end 00:00–12:00 |
| Hot-water control (select) | off / shadow / live, with hot-water learning or a boost output (default shadow; live needs the boost output and the planner live; v0.4.8, replaces the *Hot-water boosts* option) |
| Floor-heating control (select) | off / shadow / live, only with a lower zone (default shadow; live needs the planner live) |
| Comfort target downstairs | 15–25 °C, only with a lower zone |
| Heater control (select) | off / shadow / live, only with the heater output (default shadow; live needs the planner live) |
| Power-peak threshold (*Effekttak*) | 0–30 kW, only with the heater output; 0 = this month's peak so far |
| Power tariff (switch, config) | only when the power tariff is configured |

The night setback never takes the target below the night floor. Flexibility never touches the minimum temperature.

### Night settings and the quiet night

v0.4.5 splits the old *Quiet night* switch in two; both use the same night times (and both start with an early
night):

- **Night settings** (*Nattkonfiguration*; the old switch, same entity): the night target (day target − setback),
  the band down to the night floor and the morning ramp back to the day target. With a negative setback the night
  is warmer: the whole band moves up with the target. Off: the day values all night.
- **Quiet night** (*Tyst natt*, new): no boosting at night. Together with **No boosting at night** (*Ingen
  förvärmning på natten*) the plan does not raise the offset above the base in the night (except to protect the
  floor), the simple rules do the same, and hot-water boosts stay out of the night. With *No boosting at night* off
  the quiet night only keeps hot-water boosts out and reports the night as `quiet_night`.

| Night settings | Quiet night | Night behaviour |
|---|---|---|
| on | on | v0.4.4's quiet night: night target and no boosting |
| on | off | night target, the plan may boost (e.g. a warmer night for a cold morning) |
| off | on | the day target, without boosting |
| off | off | the day all night |

On an upgrade *Quiet night* starts with the old switch's state, so nothing changes until you change it; on a fresh
install it starts off. Because the old entity keeps its id, the new switch gets the next free one (e.g.
`switch.<name>_quiet_night_2` on an English install).

**Buttons:**
- Plan now;
- Refit model;
- Resume: clears an external-change pause or lockout.

## Actions (services)

All actions take an optional `config_entry_id`, which is needed only when you have several planners.

| Action | What it does |
|---|---|
| `heatpump_planner.replan` | Plan now (write limits still apply). |
| `heatpump_planner.refit_model` | Fit the model now. |
| `heatpump_planner.reset_model` | Start learning over from the starting model, using data from `since` (default now). |
| `heatpump_planner.add_regime_break` | Mark a change in the house or pump at `at` (with an optional `note`). |
| `heatpump_planner.remove_regime_break` | Remove the regime break within 10 minutes of `at`. |
| `heatpump_planner.set_override` | Hold `offset` for `duration` (10 min – 24 h); written in live mode. |
| `heatpump_planner.clear_override` | End the override. |
| `heatpump_planner.boost_hot_water` | Start a hot-water boost now. Needs the planner live, a boost output and the *Hot-water control* not off; in shadow and live it runs, since you ask for it yourself (v0.4.8). |
| `heatpump_planner.clear_month_peak` | Remove a wrong power-tariff peak of this month: the one containing `start`, or without `start` the highest peak of each group. That interval is never counted again this month and the next peak takes its place. |
| `heatpump_planner.get_plan` | Returns the plan, trajectory, explanation, input health, model and prices. |

## Options

**Configure** on the integration opens a menu in groups (v0.4.7; every page and option kept its name in the stored
options, so nothing needs migrating). Its top line says what the planner does now and how many items need a look.
**Overview** spells that out: the planner's mode (live, shadow or off), the model's trust and authority, which
parts are live, shadow, off or not set up (electric heater output, floor heating, hot-water pre-charge, power
tariff, heartbeat lease), the optional inputs that are not set (measured supply temperature, compressor frequency,
floor loop states: the planner works without them, each sharpens a nightly fit) and the inputs with problems. Each
item names the page that fixes it, and the overview's own menu opens that page. Rarely changed fields are folded
into collapsed sections (the write limits, the hot-water tank, the floor's setpoint range and write limits).

| Group | Page | What it sets |
|---|---|---|
| Comfort | Comfort band, morning and night | Comfort band, morning ramp, early night (e.g. a night-mode boolean, from a time on), a workday sensor (holidays count as weekends) and the summer-idle temperature. |
| Comfort | Indoor sensors: offset and weight | Per indoor sensor an offset (°C added to put it on the comfort scale, default 0; the comfort target refers to sensors with offset 0), a weight in the mean (default 1) and an optional stale time in minutes. |
| Price and tariff | Price source, Price composition, Fallback prices | As in setup. |
| Price and tariff | Power tariff | A monthly charge per kW of peak power: a property meter (power or energy), a 60 or 15 min interval, and day/night groups. Each group has a rate (or rate sensor), a window, weekdays, months, the number of peaks averaged, one peak per day, and a weight. Optional summer months with their own day/night rates, and the meter's physical limit (default 17.3 kW; intervals above it are data errors). The planner avoids new peaks when that is cheaper than the extra energy. |
| Heat pump, sensors and outputs | Output and write limits | Offset range, fallback offset, release behaviour; folded: minimum write interval, step limits, daily write budget, pause times, max supply temperature (use about 40 °C for floor heating). |
| Heat pump, sensors and outputs | Temperatures, Heat pump signals | As in setup, plus indoor staleness. |
| Heat pump, sensors and outputs | Weather source | As in setup, plus an Open-Meteo API key and a location override. |
| (top menu) | Electric heater | Degree minutes per heater step (100), the heater max-power output (`number`, kW), its nominal power (default the entity's maximum), power step (0.5 kW), minimum time between writes (15 min) and writes per day (12). See [The electric heater](#the-electric-heater). |
| (top menu) | Floor heating / lower zone | Lower-zone room sensors (then a page with their offset, weight and stale time), floor sensors, loop states, always-open loops, setpoint outputs, fallback setpoint, comfort band below/above the lower target (0.8/0.8 °C); folded: setpoint range (18–23 °C) and step (0.5 °C), minimum time between changes (60 min), changes per day (12). See [Two zones](#two-zones-floor-heating-downstairs). |
| (top menu) | Hot water | Pre-charge hot water in cheap hours before the expected draws through a select (e.g. a one-time increase) or a switch, with limits (per day, gap, minimum net gain, not at night, not in the day tariff window); folded: the tank (volume, the pump's normal start/stop temperatures, the boost stop temperature, the big-draw threshold). Whether it boosts is the *Hot-water control* select (default shadow): see the Hot-water plan sensor first. |
| Advanced | Learning | Learn-from date, nightly fit time, starting time constant. Shows the regime breaks. |
| Advanced | Safety | Heartbeat lease (MQTT topic or helper) and the degree-minute margin. |
| Advanced | Planner internals | Horizon, decision block length, switching cost, cold-case check, stale thresholds per input. |

Saving a menu reloads the planner once. Its state (model, history, limits, mode) is stored, so a reload only costs
one planning round.

## FAQ

**Will it make my house cold?**
The minimum temperature is a hard constraint with a large penalty, and the planner never trades it for money. A
check against a colder-than-forecast case adds margin. If the indoor temperature drops below the minimum, the
write guard raises the offset, bypassing the normal write interval.

**Why does it not move the offset much in the first days?**
Trust starts at NONE, so the authority is 1 step around the plain curve. Larger moves come when the nightly fit
predicts well on data it has not seen: authority 2 at MEDIUM and up to *max authority* at HIGH. This usually takes
one to two weeks, and it is faster if the planner varies the offset (live) and you have a precise indoor sensor.

**My indoor sensor only reports when the value changes. Is that a problem?**
No. The estimator treats "no new report" as "still within the sensor's resolution". It learns each sensor's
resolution and report interval. A 0.1 K sensor that reports at least every 10 minutes improves the model the
most; sensors that report every 20–60 minutes are used too.

**I have sensors at different heights. Which one does the target refer to?**
To the sensors with offset 0. Give the sensor at the height you care about offset 0, and the others the offset that
brings them to it: a ceiling sensor that reads 0.7 °C below head height gets +0.7. Give a precise, frequently
reporting sensor a higher weight (e.g. 2) and slow sensors a lower one (e.g. 0.5). Offsets do not affect the
model fit; they only decide what "20 °C" means. A sensor that reports every 20 minutes can get a short stale time
(e.g. 120 min), so the others take over sooner when it stops.

**Does it control hot water?**
Only with a boost output set under Configure → Hot water and the *Hot-water control* select on live (with the
planner live). Then it pre-charges at most once a day by default, before the draws it expects, and only when the
avoided later hot water (and heater and tariff effects) pays for the boost. In shadow (the default) the
"Hot-water plan" sensor shows what it would do. If the power tariff is on, consider
turning off "Avoid the day tariff window": the plan already prices a boost's effect on the peak, and the
window otherwise rules out the cheap afternoon hours before an evening draw.

**What does "price-shift gain" mean?**
The pump's electricity priced at each quarter hour's price, compared with the same energy at the day's average
price. It measures how well the energy was placed in time, not how much was used (that is "Savings").

**Why is there a "Locked out" status?**
Something else changed the offset three times within six hours, usually another price or indoor controller still
running. Turn it off and press **Resume**.

**What does "savings" compare against?**
A plain curve held at the neutral offset that keeps the target, i.e. a well-tuned curve without price control.
All savings figures are model estimates.

**Can I run several planners?**
Yes, one per heating output. Price and weather requests are shared between them.

**Where are the diagnostics?**
On the integration page, use **Download diagnostics**. Coordinates, the API key and the lease topic are redacted.

## Data sources and attribution

- **Weather data by [Open-Meteo.com](https://open-meteo.com/)**, licensed under CC BY 4.0. The free API is for
  non-commercial use; with an API key the planner uses Open-Meteo's commercial service instead.
- **Electricity prices** from the [Nord Pool](https://www.nordpoolgroup.com/) data portal (day-ahead market), from
  Home Assistant's Nord Pool integration, or from any price entity you choose. Nord Pool data remains Nord
  Pool's; see the note above.
- Solar position and clear-sky radiation are computed locally (Haurwitz clear-sky model, Kasten–Czeplak cloud
  correction).

## Credits and license

MIT, see [LICENSE](LICENSE).

Ideas are adapted, not copied, from these MIT-licensed projects, with thanks:

- [greberg/nibepi-ha](https://github.com/greberg/nibepi-ha): NIBE offset planning and the lease idea for gateway
  writes;
- [TAW-V/heat-planner](https://github.com/TAW-V/heat-planner): price-driven heat planning;
- [Bankaifan/heatpump_optimizer](https://github.com/Bankaifan/heatpump_optimizer): MPC for heat pumps and the
  treatment of Swedish power tariffs.

No code from AGPL-licensed projects is included.

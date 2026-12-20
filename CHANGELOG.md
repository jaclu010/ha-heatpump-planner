# Changelog

Each version's section is also its GitHub release text: the release workflow
(`.github/workflows/release.yaml`) copies the section whose heading starts
with `## <version>` when the tag `v<version>` is pushed.

## 0.4.6 – 2026-12-20

A fixed daytime heater cap: one predictable heater max power for the day
tariff group, nominal at night, two writes a day.

- **Fixed daytime heater cap.** New option *Fixed daytime heater cap*
  (*Fast elpatrontak dagtid*, kW) under *Electric heater*. In the power
  tariff's day group the heater's max power is that value, rounded down to
  the power step, whatever the forecast house and compressor load or the
  degree minutes; with *Do not cap the heater in the night group* on the
  night is nominal. Example: 2 kW 06–23, 6.5 kW 23–06; 0 = heater only at
  night. Empty = off (v0.4.5). It replaces the day allowance (*Heat pump
  day allowance, minimum* is ignored while it is set); the *Effekttak*,
  when above 0, still limits on top. With the night option off the night
  keeps the v0.4.4 threshold logic. At or above the nominal power it
  changes nothing.
- **In the plan.** The per-slot caps go into the exact simulation, the
  heater pricing and the tariff peak risk, as for the allowance; the price
  comparison never lifts them.
- **Two writes a day.** In the day group the guard holds the fixed value:
  no binding check, hysteresis or reactive cut (without an *Effekttak*), no
  raise for degree minutes or a heater drawing the full cap. It writes the
  fixed value when the day group starts and nominal when it ends. The only
  other writes: the minimum-temperature release (*Lägsta temperatur*,
  `heater_cap_emergency`, as before) and its return, once indoor (minus its
  σ) is 0.2 °C above the minimum, never within the last hour of the day
  group (the night releases it anyway); an *Effekttak* cut and its return
  30 minutes later. The day-start write and the return keep the daily
  budget, not the release reserve. Shadow logs the same `would_write`
  values. DST follows the local clock.
- **Reason and explanation.** New reason `heater_cap_fixed` on *Heater:
  max-power reason*; *Heater: planned max power* adds `fixed_kw`,
  `fixed_inactive` and `explanation`, e.g. *Elpatron max 2.0 kW (fast tak
  dagtid).* `guard_detail`: `fixed`, `fixed_day`, `emergency_hold`,
  `release_soon`. The diagnostics' heater report carries the option.
- **Without a power tariff** there is no day group: the fixed cap is not
  applied (`fixed_inactive: no_tariff`) and a repair issue says so.
- **Simulation.** New S35 (the S34 house for a week at about −10 … −20 °C,
  day 45 / night 12 per kW, peaks so far 4.5 / 3.5 kW) and S36 (the same in
  a mild winter week, about −5 … +3 °C), each with (a) the v0.4.5 rule
  (F_min 4, night uncapped), (b) a fixed 2 kW and (c) a fixed 0 kW day cap:

  | | cost | day / night peak kW | heater day / night kWh | K·h below band / min | min °C | releases | cap writes/day |
  |---|---|---|---|---|---|---|---|
  | S35a | 705.2 | 3.69 / 3.62 | 156.0 / 86.0 | 85.4 / 0.01 | 18.69 | 0 | 0 |
  | S35b | 692.5 | 3.69 / 3.62 | 151.5 / 84.4 | 91.8 / 0.01 | 18.69 | 1 | 2.29 |
  | S35c | 630.3 | 3.89 / 3.94 | 127.0 / 86.3 | 181.3 / 2.66 | 18.29 | 18 | 5.14 |
  | S36a–c | 229.7 | 2.13 / 1.61 | 0.0 / 0.2 | 1.68 / 0 | 19.83 | 0 | 0 / 2.0 / 2.0 |

  In S35 this house's compressor is at its capacity day and night and the
  heater follows the pump's degree minutes (≤ 2 kW in the day): a 2 kW cap
  binds once in the week (one release and return) and the plan is the same
  as with the allowance; the writes are 06:00 and 23:00. With 0 kW the
  house sags in the day (18 releases, 2.66 K·h below the minimum): the
  plan has no lever to store more at night (the compressor is saturated
  and the heater already runs), so 0 kW suits milder weather or a house
  with headroom. The cost is lower only because the house is colder. In
  the mild week (S36) the heater is not in play: the same plan with any
  day cap, only the two writes a day. The sim no longer counts the policy taking over the nominal
  power as a heater-cap write (one too many in every heater scenario).

## 0.4.5 – 2026-12-19

Fewer back-and-forth offset writes, no false "compressor at capacity" while
the compressor has headroom, and the night settings split from the quiet
night.

- **No back-and-forth writes.** When the plan wants to step back to a value
  it wrote in the last few hours, or plans to step away and back within
  three hours, the planner compares holding the current value for three
  hours with holding the new one, both re-solved and priced by the same
  simulation it plans with. It keeps the current value when switching gains
  at most 0.15 × the reference price and holding actually saves a write.
  New reason **Settled** (`settled`), e.g. *Offset −1 (base −2): holding
  −1; switching to +0 would gain only 0.03 SEK in the next 3 h.* Never below
  or above the comfort band, near the floor, in a robustness bump, a heater
  decision or a lifted quiet night; the guard's own rules (degree minutes,
  hot water, override, external change, release) act on the result as
  before. The *Requested offset* sensor carries `settle`, `wobbles_24h` and
  `writes_avoided_24h`; the diagnostics carry the counts.
- **Not saturated while the compressor has headroom.** In the field a cold
  house (indoor 1.5 °C below target, degree minutes far from the heater)
  was reported as *Compressor at capacity* with the compressor at 30 Hz,
  and the plan stayed at the base. The learned capacity was biased low:
  hours at the max frequency while the pump had lowered its maximum (85 of
  102 Hz) were scaled by the hourly max-frequency profile instead of their
  own maximum. A rejected electricity fit never changed the capacity; it
  comes from the capacity fit alone. Now:
  - the capacity fit scales each hour by its own max frequency;
  - with the compressor frequency mapped (NIBE 43136), a compressor at
    10–80 % of its current max (not making hot water) is not at its
    capacity for the next hour or two: the near-term capacity is raised to
    the measured lift at the max frequency (at most 2.5 ×), and `saturated`
    is not given there. The power model keeps the learned capacity;
  - the nightly fit report shows `capacity` and the electricity-fit
    candidate (`elec_candidate`, with the share of capacity-clipped hours)
    even when that fit is rejected, to tell a real misfit from a bound.
- **Night settings and quiet night are separate switches.** The old *Quiet
  night* switch (same entity) is now **Night settings** (*Nattkonfiguration*):
  the night target, band, floor and morning ramp. New **Quiet night** (*Tyst
  natt*): no boosting at night together with *No boosting at night*, and
  hot-water boosts stay out of the night. On an upgrade it starts with the
  old switch's state, so nothing changes; fresh installs start with it off.
  The night setback takes −2 to +4 °C: a negative setback is a warmer night
  (the band and the upper limit move up with the target). The binary sensor
  reads *Night settings active* (`quiet` attribute added), the time entities
  *Night starts* / *Night ends, workdays* / *Night ends, weekends*. See the
  README for how the three switches combine.
- Sims (12 scenarios, 29 days, against v0.4.4): writes 256 → 243 (−5 %) at
  −0.1 % cost, degree-hours below the band 53.57 → 53.53. Most of the gain
  is in S2 (12.3 → 8.7 writes a day) and S14 / S1; S13 (7 days) gives
  4.1 → 4.4 writes a day at −0.2 % cost: v0.4.4 already wobbles little
  there, and the swings left are the plan changing its mind every 3–4 hours,
  which no hold of three hours saves. With the anti-wobble step off v0.4.5
  is v0.4.4 in every scenario.
  The S1 golden is re-recorded for the settled step; the v0.4.2 file still
  holds with that step off, and the mild-day golden (v0.4.1) is unchanged.

## 0.4.4 – 2026-12-16

After a week in shadow (10–16 Dec, −6.6 to +8 °C): the heater cap writes only
where it binds, the weather the plan used is visible and the forecast is
measured, and the solar gain no longer absorbs daytime internal gains.

- **Heater cap: write only where it binds.** In shadow the v0.4.3 rule
  re-targeted the day allowance about every 15 minutes (±0.5 kW, 20–40
  `would_write` changes a day) while the heater (≤ 2.5 kW) never came near
  the cap (2.0–5.5 kW) and no day hour came near the 6.41 kW threshold. Live
  it would have spent its 12 writes a day on EEPROM wear for nothing, then
  kept whatever low value came last. With either policy option set the cap
  is now a guard against a new peak: written only when, within the next
  hour, the heater's draw (planned, or the live draw if higher) would take
  the property within 0.2 kW of the threshold, at the hour's lowest room
  minus that margin. A cap in force is lowered at once only when it would
  let the property exceed the threshold; it is raised only by ≥ 1.0 kW
  wanted for 30 minutes (a heater drawing the full cap counts as still
  needing it), and not just before the night release. Two of the daily
  writes are kept for releases; leaving the day group (night uncapped) and
  the minimum-temperature release always pass, and the last normal write
  never lowers the cap (towards comfort). Without the policy options the
  output behaves exactly as in v0.4.3.
- **Shadow runs the live logic.** In shadow the guard runs on the value live
  would have written, with its own write log: `would_write` is what live
  would write now, new `shadow_cap` (the value live would have in force),
  `would_writes_24h` (its writes in the last 24 h) and `guard_detail` (why it
  holds or writes) on *Heater: planned max power*.
- **Planned heater energy, clearly named.** New `heater_kwh_planned_24h`,
  `heater_cost_planned_24h` and `heater_kwh_planned_cheap` / `_mid` /
  `_dear`: the plan's expected heater energy, not a measured counter. The
  old `heater_kwh_24h`, `heater_cost_24h`, `heater_kwh_cheap` / `_mid` /
  `_dear` carry the same values and will be removed in 0.4.5.
- **The weather the plan used.** Each step of the *Requested offset*
  sensor's `plan` gets `t_out` (after the night correction), `ghi` and
  `wind`, the drivers it was simulated with (the attribute is not recorded;
  about 12.6 KB for a 42-step plan).
- **Forecast verification.** Every hour the provider's outdoor forecast for
  1, 6 and 24 h ahead is remembered and, once that hour has passed, compared
  with the outdoor sensor (readings within 30 min of the hour). The status
  sensor's new `forecast_error` attribute (and diagnostics) shows `mae`,
  `bias` (forecast − measured) and `n` per lead over 7 days, plus the
  weather `source` and `fetched_at`. UTC hours, so DST loses or doubles
  none; stored with the planner state. Radiation is not verified.
- **Solar gain from the sun's day-to-day variation.** The field fit gave
  c = 0.00105 (3.5 × the prior; at a December noon c·GHI was worth ~11 K of
  outdoor temperature): daytime internal gains follow the clock like the
  sun and were taken for sun. c is now fitted on GHI minus its mean
  hour-of-day profile (d gets c × the profile mean back, so the model's form
  is unchanged), and held at the prior without at least two clear and two
  overcast days in the window. The fit report and metrics show
  `ghi_identifiable`, `ghi_day_corr` and the counted days. Synthetic test:
  no sun but +0.15 K/h of gains 10–18 → c 0 (the old fit: 6.3e-4); a real
  sun with clear and overcast days is still recovered.
- **Simulation.** A minute-by-minute day of the field pattern (house
  0.6–2.5 kW, compressor 1–3.4 kW, threshold 6.41 kW, F_min 4, night
  uncapped), live: a day where the cap never binds 5 → 0 writes (v0.4.3 in
  shadow: 25 `would_write` changes); a day where the heater needs up to
  5 kW in the evening 12 (budget spent at 19:15, the cap left at 2.5 kW
  through the night) → 6 writes (cap, two reactive cuts at cooking spikes,
  one decrease, one raise, the release at 22:00). Over ten such day pairs:
  quiet days 3–7 → 0 writes, binding days 12 → 2–7, hours above the
  threshold 1 → 0. S34
  (−25 °C, 2 days): heater-cap writes 10 → 11, worst day hour vs.
  max(F_min + house, day peak) −0.11 → −0.47 kW, degree hours below the
  band 33.9 → 34.3 K·h, below the minimum 0.17 → 0.14, total cost −0.3 %.
  S30–S33 and the goldens are unchanged.

## 0.4.3 – 2026-12-09

A heater-cap policy the plan knows about: a total power allowance for the
heat pump in the day tariff group, and optionally no heater cap at night.

- **Day allowance.** New option *Heat pump day allowance, minimum*
  (F_min, kW). In the day tariff group the heat pump in total (compressor,
  hot water and heater) may draw max(F_min, this month's day peak − house),
  where *house* is the property meter minus the heat pump's own power. The
  heater's max power is that allowance minus the interval's forecast
  compressor and hot-water draw, rounded down to the power step. Example:
  day peak 5.5 kW, house 1.0 kW → the pump may use 4.5 kW; with a day peak
  of 4.5 kW the minimum of 4.0 kW applies (it may raise the month's day peak
  a little, on purpose). *House* is the last hour's average for the running
  and the next interval, the learned base-load profile after that.
- **Night uncapped.** New option *Do not cap the heater in the night group*:
  the heater may use its nominal power there (no threshold, no reactive
  cut).
- **In the plan, not only in the guard.** The per-slot caps go into the
  exact simulation, the heater-share / degree-minute fixed point and the
  tariff peak risk, so the optimizer sees the heater limited in the day and
  free at night and can store heat at night before a capped day. The plan's
  price comparison never lifts the policy's caps; the minimum temperature
  still does. The reactive guard applies the same rule to live data (the
  allowance from the house load measured now), within the daily write
  budget. In shadow the sensor previews the caps.
- **Effekttak.** Still an optional hard property ceiling when above 0 (the
  lower of it and the day allowance wins; not applied in the night group
  with the night option on). At 0 the policy decides alone.
- **Sensor.** *Heater: planned max power* adds `group`, `allowance_kw`,
  `house_kw`, `day_peak_kw`, `uncapped`, `allowance_plan` (per interval),
  `live_allowance_kw`, `live_house_kw` and `thresholds_by_group`.
- **Fix: `threshold`.** It showed the lowest threshold over the whole
  horizon, i.e. the night group's peak while in the day group. It is now the
  property threshold of the current slot (in the day rule: the allowance
  plus the house load); the per-group values are in `thresholds_by_group`.
- **Fix: reactive guard between ticks.** With *Effekttak* 0 the guard that
  runs on meter changes between the 15-minute ticks had no tariff and never
  cut; it now uses the current group's peak (or the policy).
- **Unchanged without the options.** With both options unset the plan is
  identical to v0.4.2 (tested).
- **Simulation.** New S34: the S30 house in a −25 °C spell (the heater
  runs day and night), day 06–23 with this month's peak 4.5 kW, night
  peak 3.5 kW, F_min 4 and the night uncapped, against the same house with
  both options unset (v0.4.2), 2 days: heater at night 34.3 → 42.1 kWh,
  in the day 84.3 → 79.1 kWh, in the cheapest third 38.9 → 46.7 kWh;
  indoor at 06:00 19.49/19.13 → 19.81/19.70 °C (stored at night); degree
  hours below the band 40.3 → 33.9 K·h, below the minimum 0.38 → 0.17;
  heater-cap writes 27 → 10; total cost −1.5 %. No day hour above
  max(4 + house, day peak) (worst −0.11 kW; v0.4.2 +0.20 kW, which
  released its caps where it priced that worth it). The night peak rises
  (4.9 → 5.1 kW), as the night option allows. S30–S33 and the goldens are
  unchanged.

## 0.4.2 – 2026-12-09

The electric heater as a priced resource, an optional heater max-power
output, the floor-heating slab as passive storage, and (from the unreleased
0.4.1) a better capacity model for exhaust-air pumps.

- **Heater priced, not avoided.** In a cold spell an exhaust-air pump can run
  at its current max frequency for hours. A higher offset then adds no
  compressor heat; it only drains the degree minutes until the heater
  starts, at whatever hour that is. The plan now prices the heater like any
  heat source (energy at the slot price, COP 1, plus its tariff peak) and
  re-solves with the heater share and a degree-minute shadow price taken
  from its own exact simulation, keeping whichever candidate that
  simulation prices lowest. The old hard avoidance is now one candidate
  among others (and the fallback without degree minutes); the cold-case
  bump no longer raises into a saturated compressor when that barely helps
  and only moves the heater into a dear hour. A deficit left at the end of
  the horizon is charged. Running the heater on purpose in a cheap quarter
  is allowed: the write guard lets that increase through (hot water still
  blocks). New reasons *Compressor at capacity* and *Heater on purpose
  (cheap)*, with the heater's planned kWh and cost in the explanation.
- **Live capacity.** With the pump's max frequency mapped, its live value
  sets the first hour's capacity (pumps cut it themselves, e.g. around
  midnight), fading into the learned hourly profile.
- **Heater steps.** New option *Degree minutes per heater step* (NIBE:
  DM difference between additional steps; 100 by default).
- **Heater max-power output (optional, shadow by default).** A `number`
  for the heater's max power (e.g. NIBE 47212). Per tariff interval the
  plan picks the highest power that keeps the property's forecast
  interval average under the new *Effekttak* (power-peak threshold) number,
  or this month's peak when it is 0; a higher power only where the plan
  prices the extra peak as worth it, or below the minimum temperature
  (back to nominal at once). A reactive guard on the property meter cuts it
  at once when the running interval would end above the threshold. Writes
  are rationed for EEPROM-backed settings (one step, 15 min, 12 a day),
  verified by read-back, paused after outside changes, and released to
  nominal on leaving live and on stop; the heartbeat lease carries
  `heater_cap` and `heater_fallback` (the Node-RED flow in the README
  reverts both). New select *Heater control*, number *Power-peak
  threshold*, sensors for the planned max power and its reason; heater kWh
  per price band in the economics. Without the output nothing changes.
- **Passive slab.** With the floor-heating control in shadow the offsets
  are planned with the slab simulated at the setpoint in force (verified
  and tested). A DP that let the slab's heat follow each offset was tried
  and dropped: it moved its reference between replans and tripled the
  offset writes in the two-zone scenarios.
- **Simulation (v0.4.1 → v0.4.2, same harness).** A replay of a saturated
  cold spell (S30, 2 days: heater start −1060 DM, 0.5 kW per 50 DM,
  midnight max-frequency cut, cheap 23–06, dear 07–10 and 16–19): degree
  hours below the comfort band 14.1 → 7.8, minimum 19.37 → 19.59 °C, no
  heater in dear hours (both), heater_avoid quarters 27 → 0, offset writes
  11.5 → 3 a day, total cost +4 % (the warmth costs energy). With the slab
  in shadow (S33): cost −4.4 %, heater 3.1 → 0 kWh (1.0 kWh of it dear),
  but upstairs further below the band (5.5 → 10.2 K·h, above the minimum).
  Mild weather (S13, S31) is identical to v0.4.1.

Also in this release (0.4.1, never released on its own):

Better house model for exhaust-air pumps in mild weather.

- **Capacity from frequency headroom.** An exhaust-air pump's capacity (the
  highest supply-minus-indoor lift it can reach) was assumed to be 1.3 × the
  current lift, i.e. that the pump runs at 77 % of what it can do. In mild
  weather it runs at 40–50 Hz of 85–120, so the house model saw much of its
  data clipped at a ceiling that wasn't there. The factor is now the pump's
  frequency headroom (max frequency / running frequency, 1.3–2.5) when the
  pump reports frequencies, and the capacity is fitted from 10 hours at max
  frequency instead of 20.
- **Effect on one house's 12 days of data:** prediction error of the indoor
  temperature 0.42 → 0.33 K, skill 0.18 → 0.36, model confidence about a
  quarter higher.
- **Known:** on the same data the electricity model is still rejected
  (`elec_out_of_range`): its two curvature terms split unphysically, and part
  of the pump's power heats a floor slab the single-zone model doesn't know
  about. It keeps its defaults until a two-zone electricity fit exists.

## 0.4.0 – 2026-11-30

Two zones: a floor heating in a concrete slab on the same supply can be
modelled and, optionally, steered through its room-thermostat setpoint.

- **Two-zone model.** The slab and the room above it are learned as their own
  nodes. The slab only takes heat while its loops are open. Loop opening is
  measured when you have a sensor for it, otherwise modelled as a thermostat
  around the setpoint. The fit needs the pump-power input and about 3 days of
  data. If it fails, the planner falls back to the v0.3 behaviour.
- **Joint planning.** The curve offset and the lower setpoint are planned
  together. The setpoint is chosen per 2-hour block, from −1 to +2 K around
  the downstairs comfort target, narrower while trust is low. The slab is
  charged when electricity is cheap and coasts through expensive hours, and
  stays at its target on average.
- **New output.** The lower setpoint is written to `number`, `input_number`
  or `climate` entities, with its own guards: grace period, hold on external
  changes, deadband, minimum interval and a daily write budget. On leaving
  live mode it is released to your fallback setpoint, and only on outputs
  that still hold the planner's value.
- **New entities.** *Komfortmål nere*, *Golvvärmestyrning* (shadow by
  default; live only while the planner itself is live), *Golvvärme: önskat
  börvärde* and *Uppskattad temperatur nere*.
- **Setup.** Options → *Golvvärme / undre zon*. Without it, nothing changes
  from v0.3.
- **Simulation.** Over a 3-day two-zone scenario, live mode cost about 11 %
  less than v0.3 and 13 % less than a constant curve. Shadow mode behaves
  exactly like v0.3.

## 0.3.0 – 2026-11-30

Economics, power-tariff robustness and hot-water planning.

- **Economics sensors.** *Kostnad*, *Prisflyttsvinst*, *Värmepumpens el* and
  *Elpatron*, each for today and this month. Every 15-minute bin of pump
  power is priced at its slot price and compared with the same energy at the
  day's mean price. The attributes add the cheap/mid/dear shares, planned vs
  realized and the pump's share of the month's tariff peaks. The today
  sensor also keeps a 30-day history attribute.
- **Power tariff.** Peaks seeded from statistics ignore gaps and spikes. New
  option *Mätarens fysiska gräns* (default 17.3 kW) rejects impossible
  readings. New action *Rensa månadstopp*. The peak forecast adds the
  house's base load, a heater-risk margin and the hot-water share.
- **Hot water.** Learns the draw pattern (cycles per hour, big draws and how
  likely they are) and plans boosts only when the avoided later electricity
  is worth more than the boost costs. Opt-in. The *Varmvattenplan* sensor
  always shows what it would do.

## 0.2.0 – 2026-11-28

Price source fix, hot-water aware control, per-sensor indoor weighting.

- **Price check.** A "total" price source no longer gets the grid fee added
  twice. Hourly and 15-minute sources are compared at the same resolution.
  The mismatch repair needs 24 hours of disagreement in a row, and its text
  shows the size of the difference.
- **Hot water.** Hot water now costs compressor time in the model. The
  planner does not raise the offset into expected hot-water cycles or close
  to the auxiliary heater's start threshold. That threshold is relearned
  when the pump's own setting changes.
- **Indoor sensors.** Each sensor gets a comfort offset, a weight and an
  optional stale limit (their own options menu). Sensors that report rarely
  now contribute to the house fit.
- **Control.** Integral action from the online estimator, less flipping of
  the base offset, faster recovery below the comfort band, and clearer
  reasons when the offset is at its limit.
- **Restarts.** A Home Assistant restart no longer releases the output; a
  real stop still does.

## 0.1.1 – 2026-11-15

- Setup suggestions check units, device class and state class, skip counters
  and settings, and prefer sensors that currently have a value.
- An input that simply did not change (MQTT does not re-send unchanged
  states) is no longer reported as stale.

## 0.1.0 – 2026-11-15

First release: plans the heating-curve offset from prices, the weather
forecast and a learned house model, in shadow mode until you switch it live.

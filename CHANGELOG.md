# Changelog

Each version's section is also its GitHub release text: the release workflow
(`.github/workflows/release.yaml`) copies the section whose heading starts
with `## <version>` when the tag `v<version>` is pushed.

## 0.4.1 – 2026-12-01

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

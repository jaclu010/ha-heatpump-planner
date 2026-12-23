# v0.4.7 build brief: an electricity model that fits, below-target hold, hot-water plan sensor, settings UX

Repository: ha-heatpump-planner (Home Assistant custom integration `heatpump_planner`, an MPC planner for a
Nibe exhaust-air heat pump; it writes the heating-curve offset and optionally the electric heater's max power).
Work on branch `v0.4.7`, starting from tag `v0.4.6` (= main). Push the branch only: do NOT merge, tag, open a PR
or create a release. The owner reviews and releases. Save this brief as `docs/notes/v047-cloud-brief.md` in your
first commit.

Conventions (follow what the repo already does):
- Pure core logic in `custom_components/heatpump_planner/core/` (no HA imports), HA glue outside it.
- Tests: pure, ha, sim (and slow where relevant); ruff check + ruff format clean.
- A `## 0.4.7` section in CHANGELOG.md (the release workflow takes its notes from there), bump `manifest.json`,
  README for user-facing behaviour, en.json + sv.json translations.
- Commits: small and focused, same author identity and Co-Authored-By trailer style as the existing commits.
- No private data in code, tests, docs or commit messages (no personal names, addresses or the owner's entity ids).
- Finish with a short report (what changed, test counts, sim/replay results, open questions) as your last message.
- Work packages are in priority order. If you run short, finish WP1 properly before starting the others.

## Field data (owner's installation, nightly fit of 2026-12-23, replayed offline with the v0.4.6 code)

The owner replayed the stored training buffer through `run_fit` and reproduced the live result exactly:
trust medium, house fit accepted (rmse_dz 0.305, bias +0.10, skill 0.22, 810 valid hours, 21 excited days),
but the electricity fit is rejected every night since 1 Dec with `elec_out_of_range`:

```
elec_candidate  p0 -0.053  k_e 0.1182  gamma 0.0278  eta -0.235   hours 462  clipped_share 0.008
prior (kept)    p0  0.03   k_e 0.0931  gamma 0.03    eta  0.3     u_cap_ref 19.93 (max_freq_ref 107)
```

k_e is inside ELEC_KE_RANGE; the rejection comes from p0 < 0 and eta < 0. Further offline experiments on the
same 462 hourly rows (plain least squares, same features as `fit_elec`):

- corr(gamma feature u·(ts−35), eta feature u²/ucap) = **0.857**, condition number ~370. With ts = t_in + u, the
  gamma feature is ≈ u² + u·(t_in − 35), and ucap is nearly constant, so gamma and eta are not separately
  identifiable. gamma takes the curvature (+0.028) and eta goes negative to compensate.
- Holding eta at the prior (0.3) and fitting p0, k_e, gamma: p0 −0.017, k_e 0.0720, gamma +0.0115, rmse 0.179
  (same as the free fit, 0.178). Holding gamma at the prior instead: eta −0.32, still out of range.
- Excluding compressor-saturated rows (freq ≥ 95 % of max_freq) does not fix it (eta −0.48).
- Adding a naive lower-zone feature (ts − t_low)·g_low makes k_e negative (collinear with u); a "two-zone-aware
  electricity fit" of that form is NOT the fix.
- **Energy:** over the fit hours the real pump used 337.5 kWh; the prior electricity model (which the planner
  uses today) predicts 424.5 kWh (+26 %). Every plan therefore over-prices heating, which distorts the cost
  trade-off. Month-to-date price-shift gain is about 0 SEK.
- Binned data looks physical: mean power rises smoothly with lift u (0.28 kW at u 1.5–5 K … 1.43 kW at u 13–21 K)
  and almost linearly with compressor frequency (0.26 kW at 5–20 Hz … 1.63 kW at 83–120 Hz).
- Data gaps seen in the buffer: `ts_meas` is NaN in all 3604 bins (only `ts_calc` exists), and `g_low` is NaN
  in all bins (t_low has 1271 finite bins). The lower-zone fit report says `lower_heat_split` with rmse/skill
  None, yet the status shows the lower zone as identified with trust high (kept from an earlier fit?).

## WP1: an electricity fit that is accepted (main item)

1. Make the electricity model identifiable: e.g. fit one curvature parameter (hold gamma or eta at the prior,
   or merge them into one quadratic term with a physically motivated split). Clamp p0 into [0, 1] (refit
   the rest with p0 at the bound) instead of rejecting the whole fit for a slightly negative p0. Keep the
   g-prior idea (ELEC_PSEUDO_ROWS) and the bounds, but make the bounds apply to identifiable quantities.
   Report the collinearity (corr or condition number) in `elec_candidate` so future rejections explain
   themselves.
2. Acceptance must still reject real nonsense (k_e out of range, negative curvature beyond a sane bound,
   too few rows). Add a check that the accepted model's predicted energy over the fit hours is within a few
   percent of the measured energy.
3. Build a synthetic test that reproduces the field symptom (gamma/eta collinear, the truth with a small
   p0 and a quadratic term) and shows that v0.4.6 rejects it and v0.4.7 accepts it with energy error < 3 %.
   Keep the existing elec tests green, including `test_run_fit_with_and_without_lower_zone`.
4. Check the downstream effects: the planner's cost of heating, `heater`/DM logic that uses the electricity
   model, the economics sensors (planned vs real kWh) and the saturation logic (`heater.saturated()` and the
   live frequency headroom from v0.4.5). Run the sim scenarios and report the cost difference against v0.4.6,
   plus price-shift metrics (kWh share in cheap/mid/dear hours).
5. Investigate the data gaps: why is `ts_meas` never stored (is the measured supply option just unset, or does
   the sampler drop it?) and why is `g_low` never stored when the lower zone is configured with "always-open
   loops 12.5 %" and no loop-state entities (should g_low then be the fixed open share, or is the column only
   for measured loop states?). Fix what is a bug; for what is a missing option, surface it in the status
   sensor's `health` / a repair hint. Make the lower-zone status honest: if the latest fit failed with
   `lower_heat_split`, the status must not claim a freshly identified, high-trust zone without saying it is
   the kept older fit. Explain in the report what `lower_heat_split` means with this data.

## WP2: the planner holds below its target

Field: Komfortmål 21.0, band 0.8/0.8 (so the band floor is 20.2), Flexibilitet 50, Max befogenhet 5, trust
medium, authority 2. Upstairs estimate 20.4 °C for hours, reason `hold_target`, offset −1/−2, guard `deadband`.
Upstairs has been 0.3–1 K under target on daily mean every week since early December, whatever the target was
(20.5, 20.2, 21.0). Find out why `hold_target` is chosen 0.6 K below target: the comfort cost shape inside the
band (is the target only a soft preference inside the band, so "anywhere above the floor" is free?), the bias
term (+0.10), the authority cap, or the over-priced electricity model from WP1. Decide with a sim whether the
planner should aim at the target (with the band as the allowed deviation for price shifting) and how strongly
Flexibilitet trades comfort for cost. Make "Flexibilitet" behave as documented. Report daily mean indoor vs
target before/after in the sims, and the cost of the change.

## WP3: `Varmvattenplan` sensor is always `unknown`

The hot-water plan sensor (shadow report for the hot-water boost, v0.4.1) has read `unknown` since it was added,
while the status records show reasons like `hw_boost`. The owner runs with the hot-water boost option off
(`select.*extra*` never set) and the power-tariff "avoid the day window" setting. Fix it so the sensor always
shows the shadow plan (next suggested boost time, expected gain, the draw pattern it is based on) or a clear
reason why no plan exists. Add an ha test.

## WP4: settings UX (owner's request: "a settings UI could also help improve usability")

The options flow is a long flat menu (`OPTIONS_MENU`) with many steps, and the runtime knobs are spread over
number/switch/select/time entities. Improve it with native HA means (no custom frontend panel in this release):
- Group the options menu into a few clear sections (e.g. Comfort, Price and tariff, Heat pump and outputs,
  Electric heater, Floor / lower zone, Hot water, Advanced), with short descriptions in en + sv. Use HA's
  form `section()` (collapsible) for advanced fields where it helps.
- An overview step at the top of the options menu that shows the current configuration and status in plain
  words (what is live, what is shadow, which optional inputs are missing, e.g. measured supply, compressor
  frequency, loop states) with a link-like hint to the step that fixes each item.
- Set `entity_category=EntityCategory.CONFIG` on the runtime settings entities (numbers, switches, selects,
  times) and DIAGNOSTIC on the diagnostic sensors where that is not already so, so the device page groups
  them. Do NOT change any entity_id or unique_id (the owner's dashboards depend on them); only categories,
  translations and ordering.
- Keep options backwards compatible: no option key renames; migrations only if strictly needed, with tests.
- Describe in the report what a later custom sidebar panel could add, but do not build it.

## Out of scope

No changes to the offset writer's limits, the heater-cap policies (v0.4.3–v0.4.6), or the hardware write paths.

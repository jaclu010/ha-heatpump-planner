"""Every numeric default of the planner in one place. Frozen contract: only additive changes."""

from __future__ import annotations

import math

# --- Planning, write-guard and model defaults -------------------------------------------------------------
SLOT_S = 900  # == types.SLOT_S
HORIZON_H = 36
FINE_ZONE_H = 6.0
FINE_BLOCK_MIN = 30
TEMP_GRID_K = 0.05
OFFSET_MIN = -3
OFFSET_MAX = 3
FALLBACK_OFFSET = 0
MAX_AUTHORITY = 3
UP_PER_BLOCK = 1
DOWN_PER_BLOCK = 2
UP_PER_WRITE = 1
DOWN_PER_WRITE = 2
MIN_WRITE_INTERVAL_S = 1800
EMERGENCY_INTERVAL_S = 600
DAILY_WRITE_BUDGET = 24
STARTUP_GRACE_S = 300
OUTPUT_STABLE_S = 120
EXTERNAL_HOLD_S = 3600
USER_HOLD_S = 10800
LOCKOUT_S = 21600
LOCKOUT_EVENTS = 3
READBACK_S = 120
OUR_ECHO_S = 120
BLANK_TOLERANCE_S = 120
ZERO_BLANK_PREV_KW = 0.3
W_TRACK_BELOW = 0.15
W_TRACK_ABOVE = 0.075
W_BAND_SQ = 7.0
W_BAND_LIN = 2.0
W_FLOOR = 130.0
# v0.4.7: the comfort cost gives back what a colder house saves in steady state: per K below the target the
# heat-pump electricity of its smaller loss at the horizon's mean price, × this share. The plan then aims at
# the target on average and the band is the room for price shifting. With 0 (v0.4.6) the target was only the
# weak W_TRACK_BELOW pull inside the band and the plan settled 0.1–0.3 K under it with a perfect model.
W_WARM = 1.0
# only below the target: heat above it still costs what it costs. Given back on both sides too, a house
# above the target was worth keeping warm and Flexibilitet 0 ran it ~0.1 K over (the sims of v0.4.7).
WARM_BELOW_ONLY = True
W_ABOVE = 1.5
W_WINDOW = 50.0
W_QUIET = 50.0
TARIFF_M = 20.0
SWITCH_KWH = 0.03
SWITCH_STEP_KWH = 0.015
HEATER_EPS = 0.1
LOWER_MARGIN_MAX = 0.4
SIGMA_MARGIN_MAX = 0.3
LEAD_MARGIN_MAX = 0.25
LEAD_MARGIN_PER_H = 0.01
DM_GUARD_MARGIN = 50.0
DM_PLAN_MARGIN = 100.0
RHO_FAR = 300.0
RHO_SPAN = 200.0
PRIOR_TAU_H = 40.0
PRIOR_D0 = 0.05
PRIOR_C = 3e-4
# v0.4.4 solar gain identifiability: c is fitted on GHI minus its mean hour-of-day profile (the day-to-day
# variation of the sun), and held at PRIOR_C unless the window has enough clear and overcast days
GHI_DAYTIME_MIN = 20.0  # W/m²: a bin of the mean profile counts as daytime above this
GHI_CLEAR_RATIO = 1.25  # a day's GHI / its mean profile at or above this: clear
GHI_OVERCAST_RATIO = 0.75  # ... at or below this: overcast
GHI_CONTRAST_DAYS = 2  # at least this many clear and this many overcast days
GHI_DAY_CORR_MAX = 0.95  # GHI that follows its daily profile closer than this carries no information on c
PRIOR_E_FRAC = 0.25
BOX_A = (0.002, 0.08)
BOX_B = (0.002, 0.2)
BOX_C = (0.0, 0.003)
BOX_D = (-0.2, 0.4)
BOX_W = (0.0, 0.004)
BOX_E = (0.0, 0.05)
BOX_TAU_H = (4.0, 400.0)
CURVE_S = 0.5
CURVE_G = 1.5
CURVE_TAU_F_H = 3.0
CURVE_TS_MIN = 20.0
CURVE_TS_MAX = 55.0
CURVE_BIAS_TAU_H = 12.0
CURVE_TAU_GRID = (0, 1, 3, 6, 12, 24)
CURVE_HUBER = 0.5
SHIFT_ALARM_K = 1.0
ELEC = {  # pump_type -> (cop_ref, gamma, gamma_out, eta)
    "exhaust_air": (3.0, 0.03, 0.0, 0.3),
    "air_water": (3.0, 0.03, 0.02, 0.1),
    "ground": (4.0, 0.03, 0.0, 0.1),
    "other": (3.0, 0.03, 0.0, 0.1),
}
P0_KW = 0.03
P_HW_KW = 1.5
U_DESIGN_K = 25.0
DESIGN_HEAT_KW = 5.0
UCAP_EXHAUST = (1.3, 10.0, 25.0)  # (factor on the operating lift without frequency data, min K, max K)
# v0.4.1: with frequency data the factor is the pump's headroom, max_freq / running frequency (heat
# output ~ compressor speed), within these bounds. 1.3 assumed the pump runs at 77 % of capacity,
# which an exhaust-air pump at 40–50 Hz of 85–120 in mild weather is far from: the fit then saw 41 %
# of the rows clipped at capacity.
UCAP_HEADROOM = (1.3, 2.5)
UCAP_HEADROOM_MIN_ROWS = 8  # running heating bins (2 h) in the window before the headroom is used
DM_PRIOR = {"exhaust_air": -700.0, "default": -400.0}
DM_HYST = 100.0
K_CAP = 60.0
K_HW = 60.0
K_REC = 60.0
HEATER_STEP_KW = 0.5
K_HW_TS = 60.0  # DM/h per K of calculated supply above HW_RETURN_C while hot water runs (1 DM/K/min)
HW_RETURN_C = 22.0  # supply sensor during a hot-water cycle (no radiator flow)
HW_CYCLE_DM = 270.0  # DM one hot-water cycle can take; no offset increase within this of heater_start
HW_NO_RAISE_SHARE = 0.2  # expected hot-water share of a block from which the plan does not raise into it
HEATER_HALF_LIFE_D = 7.0  # heater_start: weight half-life of an observed heater start
HEATER_EVIDENCE_DAYS = 14.0  # heater_start: window for the "DM this low without heater" evidence
HEATER_EVIDENCE_BINS = 2  # ... consecutive heater-off bins below the estimate that count as evidence
RECOVER_AUTHORITY = 2  # upward steps above base allowed below the comfort band, whatever the trust
RECOVER_H = 3.0
BASE_HYSTERESIS = 0.25  # a block keeps the last plan's base while |neutral − base| ≤ 0.5 + this  # ... for the planner's blocks starting within this many hours
HEATER_START_PLAUSIBLE = 0.4  # heater starts above this × the prior heater_start are not DM-driven
HEATER_STEPS = 6
EST_SIGMA_W2 = 0.005
EST_Q_PRIOR = 0.1
EST_QR_PRIOR = 0.3
EST_GLITCH_K = 3.0
EST_QD = 1e-5
EST_D_CLIP = 0.1
INDOOR_STALE_H = 24.0
CONF_DATA_H = 336.0
TRUST_CUTS = (0.2, 0.4, 0.7)
EXCITE_CAP = 0.55
NOWCAST_TAU_H = 6.0
NOWCAST_GHI_MAX = 50.0
NOWCAST_CLIP = 5.0
TARIFF_HEADROOM_PREV = 0.8
TARIFF_BIND_MARGIN = 0.1
TARIFF_CAP_STEPS = (0.0, 0.25, 0.5, 1.0, 2.0)
BASE_QUANTILE = 0.75
METER_MAX_KW = 17.3  # physical limit of an interval mean: 3 × 25 A at 230 V
METER_GAP_MARGIN_S = 300  # meter readings further apart than the interval + this span a gap
METER_ZERO_RUN = 6  # an energy-meter row after this many hours of zero-change rows is suspect ...
METER_ZERO_SPIKE = 2.0  # ... and dropped when above this × the median non-zero hour
HEATER_PEAK_STEPS = 1  # heater steps the tariff peak forecast adds at full heater risk (ρ = 1), a margin
HW_MAX_PER_DAY = 1
HW_DURATION_MIN = 60
HW_MIN_GAP_H = 8.0
HW_SPREAD_REL = 0.25
HW_KWH = 1.5
HW_LOCK_S = 1800
HW_TANK_L = 180.0  # v0.3 hot-water model: tank volume and the pump's start/stop temperatures
HW_NORMAL_START_C = 45.0
HW_NORMAL_STOP_C = 50.0
HW_LUX_STOP_C = 54.0  # stop temperature of a one-time boost
HW_BIG_DRAW_C = 20.0  # tank load sensor below this: a big draw
NP_TOMORROW_FROM_CET = "12:50"
NP_FAST_UNTIL_CET = "16:00"
NP_REFETCH_AFTER_H = (3, 8)
PRICE_MIN_KNOWN_H = 6
OM_INTERVAL_S = 3600
OM_JITTER_S = 300
WX_PERSIST_MAX_H = 12
WX_ENTITY_INTERVAL_S = 1800
SOLVE_DEADLINE_S = 8.0
SOLVE_TIMEOUT_S = 20.0
REPLAN_DEBOUNCE_S = 60
REPLAN_MIN_GAP_S = 120
WATCHDOG_S = 300
STALL_S = 2400
FIT_BUDGET_S = 10.0
BUFFER_DAYS = 60
PRICE_HISTORY_DAYS = 35

# --- Input health: name -> (stale after s | None, plausible lo, plausible hi) -----------------------------
# Indoor staleness is max(indoor_stale_h, 3 × median report interval); the entry below is the floor.
HEALTH_RULES: dict[str, tuple[float | None, float, float]] = {
    "indoor": (INDOOR_STALE_H * 3600, 5.0, 35.0),
    "outdoor": (1800, -45.0, 45.0),
    "supply": (1800, 10.0, 80.0),
    "output": (None, -math.inf, math.inf),  # event-driven; range comes from the entity
    "prices": (None, -5.0, 50.0),  # staleness is the known horizon
    "weather_t": (6 * 3600, -60.0, 60.0),  # age = now - fetched_at
    "weather_wind": (6 * 3600, 0.0, 60.0),
    "weather_ghi": (6 * 3600, 0.0, 1400.0),
    "power": (900, 0.0, 30.0),
    "compressor": (900, 0.0, 30.0),
    "aux": (900, 0.0, 20.0),
    "dm": (900, -5000.0, 500.0),
    "max_freq": (7200, 10.0, 150.0),
    "freq": (900, 0.0, 200.0),  # v0.4.5: the compressor's running frequency (live headroom)
    "hw_temp": (7200, 10.0, 90.0),
    "meter": (300, 0.0, 100.0),
    "adjacent": (7200, 5.0, 35.0),
    "ventilation": (1800, -math.inf, math.inf),
}
# An unchanged value is not a stale one: MQTT sensors do not re-write an unchanged state, so `last_reported`
# stops while the source is alive. Staleness therefore uses the newest report of any sensor on the input's
# device (core.health.effective_age); the whole device going silent still turns its inputs stale. An input whose
# value always moves counts on its own report again after this many hours without a change: a register that
# stopped updating on a live device. Real NIBE data held outdoor, hot water and room temperatures under 1 h, the
# calculated supply under 3.1 h and DM under 0.4 h. Values at rest may hold for weeks and have no limit then
# (core.health.constant_max_s): power, compressor and heater at or below CONSTANT_IDLE_KW, the supply within
# CURVE_CLAMP_MARGIN of a clamp, and supply and degree minutes unless the pump visibly heats the house
# (core.health.space_heating). None = never (a fixed max frequency). Indoor and output keep their own rules.
CONSTANT_MAX_H: dict[str, float | None] = {
    "outdoor": 6.0,
    "supply": 12.0,
    "power": 24.0,
    "compressor": 24.0,
    "aux": 12.0,
    "dm": 6.0,
    "max_freq": None,
    "freq": 24.0,
    "hw_temp": 6.0,
    "meter": 24.0,
    "adjacent": 6.0,
}
CONSTANT_IDLE_KW = 0.1  # a power input at or below this is idle (HEATER_ON_AUX_KW)
HEATING_SETTLE_S = 900  # hot water off this long before a running compressor counts as space heating
SUPPLY_EXTRAPOLATE_H = 6.0  # last valid + s·ΔTf, then the absolute curve
SUPPLY_TRUST_CAP_H = 24.0  # supply missing this long caps trust at MEDIUM
OUTPUT_ISSUE_S = 1800  # output unavailable this long while live raises an issue
ADJACENT_HOLD_H = 12.0  # hold the last adjacent value, then use the profile/mean

# --- Option and runtime-setting defaults -------------------------------------------------------------------
DAY_TARGET = 20.0
COMFORT_MIN_BELOW = 1.5  # comfort_min = day_target - this
QUIET_FLOOR_BELOW = 1.0  # quiet_floor = day_target - this
QUIET_SETBACK = 1.0
BAND_BELOW = 0.3
BAND_ABOVE = 1.0
MORNING_RAMP_H = 1.0
SUMMER_IDLE_TEMP = 16.0
FLEXIBILITY = 50
MAX_SUPPLY_C = 55.0
HW_START_BELOW_C = 50.0
QUIET_START_MIN = 22 * 60
QUIET_END_WEEKDAY_MIN = 6 * 60
QUIET_END_WEEKEND_MIN = 8 * 60
QUIET_START_ALLOWED = (18 * 60, 23 * 60 + 59)  # inclusive minutes; outside -> QUIET_START_MIN
QUIET_END_ALLOWED = (0, 12 * 60)  # inclusive minutes; outside -> QUIET_END_WEEKDAY_MIN (06:00)
EARLY_START_EARLIEST_MIN = 18 * 60
GRID_DAY_START_MIN = 6 * 60
GRID_DAY_END_MIN = 23 * 60
FIT_TIME_MIN = 3 * 60 + 17
DECISION_RECORDS = 192

# Runtime entity ranges and option ranges: (min, max)
COMFORT_TARGET_RANGE = (15.0, 25.0)
COMFORT_MIN_RANGE = (10.0, 24.0)
QUIET_SETBACK_RANGE = (-2.0, 4.0)  # v0.4.5: a negative setback is a warmer night
QUIET_FLOOR_RANGE = (10.0, 24.0)
FLEXIBILITY_RANGE = (0, 100)
MAX_AUTHORITY_RANGE = (0, 5)
MIN_WRITE_INTERVAL_RANGE_MIN = (15, 180)
HORIZON_RANGE_H = (12, 48)
FINE_ZONE_RANGE_H = (0.0, 12.0)
DESIGN_HEAT_KW_RANGE = (0.5, 30.0)
OFFSET_GAIN_RANGE = (0.5, 5.0)

# --- Model internals --------------------------------------------------------------------------------------
RHO_NO_DM = {"exhaust_air": 0.5, "default": 0.2}  # ρ without DM data, by pump_type
CURVE_HUBER_ITERS = 5
CURVE_PRIOR_DAYS = 2.0  # ridge pseudo-weight toward the prior curve
CURVE_CLAMP_SHARE = 0.05  # a clamp holds at least this share of samples ...
CURVE_CLAMP_TOL = 0.1  # ... within ± this many K
CURVE_CLAMP_MARGIN = 0.3  # SUPPLY_CLAMP rows: within this many K of a clamp
CURVE_MAX_T_OUT = 15.0
CURVE_S_RANGE = (0.1, 2.0)
CURVE_G_RANGE = (0.5, 4.0)
CURVE_MIN_ROWS = 96
PESSIMISTIC = {"a": 1.3, "b": 0.7, "c": 0.5, "d": -0.03, "t_out": -1.0, "u_cap": 0.85}  # robustness check

# --- Learning internals ------------------------------------------------------------------------------------
EST_P_D0 = 1e-3  # initial variance of the disturbance d, (K/h)²
EST_RESTART_H = 6.0  # stored estimator state younger than this is propagated, else re-initialised
EST_P_INIT = 0.04  # P = q_r²/3 + this on (re)initialisation
EST_GLITCH_ACCEPT_Q = 2.0  # a held glitch is accepted when the next report is within this many q
EST_JUMP_SIGMA = 4.0  # flag indoor_jump when |ν| > this · sqrt(P + R)
EST_ZONE_VAR_PER_H = 0.01  # σ² growth per hour without any fresh sensor
EST_Q_MIN = 0.05
EST_Q_MIN_EVENTS = 10
DENSE_MAX_INTERVAL_MIN = 20.0  # median report interval at or below this → dense house rows
SPARSE_DT_H = (1.0, 24.0)
SPARSE_VALID_SHARE = 0.75
HOUSE_MIN_HOURS = 48.0
HOUSE_MIN_ROWS = 20
HOUSE_KAPPA = {"a": 1.0, "b": 1.0, "c": 2.0, "d": 1.0, "w": 5.0, "e": 3.0}  # ridge prior days per column
HOUSE_ROW_VAR_PER_H = 0.005  # row variance growth per hour between reports
HOUSE_PASSES = 2
LIVE_ROW_WEIGHT = 2.0
VALID_RMSE_MAX = 1.0
VALID_SKILL_MIN = -0.2
VALID_RESTART_H = 24
VALID_HOLDOUT = 0.25  # share of the window kept for validation when ≥ VALID_HOLDOUT_DAYS exist
VALID_HOLDOUT_DAYS = 7
EXCITE_STD = 1.0
EXCITE_RANGE = 2.0
REGIME_MIN_H = 72.0
FLATLINE_H = 24.0  # an input exactly constant this long counts as stale
WRITE_MASK_S = 600
HW_PROFILE_DAYS = 21
HW_PRIOR = (0.08, 0.05)  # natural hot-water share: entity mapped, not mapped
HW_PRIOR_SAMPLES = 4.0
ELEC_PSEUDO_ROWS = 48.0
ELEC_KE_RANGE = (0.2, 5.0)  # × prior
ELEC_MIN_ROWS = 24
ELEC_HW_MAX = 0.1
# v0.4.7: the electricity fit in an identifiable form (core.identify.fit_elec)
ELEC_GAMMA_RANGE = (0.0, 0.1)  # γ, also the box of the merged curvature (s·γ_prior)
ELEC_ETA_RANGE = (0.0, 1.0)  # η, also the box of the merged curvature (s·η_prior)
ELEC_SPLIT_CORR = (
    0.95  # |correlation| of the γ and η estimates above which the data cannot split the curvature
)
ELEC_CURV_NEG = (
    0.5  # a merged curvature down to −this × the prior's is fixed at 0 (linear power); below: rejected
)
ELEC_ENERGY_TOL = 0.05  # the accepted model's energy over the fit hours within this share of the measured
HEATER_ON_AUX_KW = 0.1
CAP_FREQ_SHARE = 0.9
CAP_MIN_H = 10.0  # hours at max frequency before u_cap_ref is fitted (v0.4.1: was 20)
CAP_PERCENTILE = 95.0
CAP_FACTOR_CLIP = (0.3, 1.0)
CAP_FACTOR_DAYS = 14
CAP_MIN_HOUR_SAMPLES = 30
DM_MIN_DAYS = 3.0
DM_PRIOR_EVENTS = 3.0
DM_K_RANGE = (0.1, 10.0)  # × prior
NOWCAST_FRESH_S = 1800
FC_LEADS_H = (1, 6, 12, 24)
FC_ERR_DAYS = 60
FC_ERR_MIN_PAIRS = 48
FC_MATCH_S = 1800
# v0.4.4 forecast verification (all hours, the raw provider forecast against the configured outdoor sensor)
FC_VERIFY_LEADS_H = (1, 6, 24)
FC_VERIFY_DAYS = 7
SUN_BIAS_K = 3.0
SUN_BIAS_DAYS = 14
SUN_GHI_HIGH = 300.0
SUN_GHI_LOW = 20.0
SUN_FIX_GHI = 100.0
DIVERGENCE_MEAN_K = 0.4
DIVERGENCE_BIG_K = 1.0
DIVERGENCE_BIG_N = 3
BRAKE_KH = 2.0
BRAKE_H = 24.0
SHIFT_PERSIST_H = 24.0
SHIFT_MIN_HISTORY_H = 24.0
TRUST_PROMOTE_FITS = 2
REJECT_DEMOTE_NIGHTS = 2
MODEL_REJECTED_NIGHTS = 3
POST_START_FIT_S = 600
FIT_STALE_H = 24.0
REPLAY_DAYS = 10
FIT_HISTORY = 14

# --- Execution internals -----------------------------------------------------------------------------------
WRITE_TIMEOUT_S = 10.0  # set_value call timeout
STOP_RELEASE_TIMEOUT_S = 3.0  # release attempt on HA stop (best effort)
WRITE_FAIL_LIMIT = 3  # consecutive service failures -> output_write_failed
READBACK_MISS_LIMIT = 3  # consecutive read-back misses -> not_confirming
WRITE_LOG_S = 48 * 3600  # write log retention (diagnostics)
LEASE_EXPIRES_S = 1800  # heartbeat lease validity
HW_REVERT_EXTRA_MIN = 30  # select boosts revert after duration + this

# --- v0.4: lower zone (floor heating in a concrete slab) ------------------------------------------------------
# Prior for a ~100 m² slab: 4.5 kWh/K slab, 1 kW/K slab -> room, 7 loops ~0.5 kW/K water -> slab when open.
LOWER_PRIOR = {"k_w": 0.5, "k_f": 1.0, "c_slab": 4.5, "c_room": 1.5, "ua": 0.08, "k_c": 0.15, "gain": 0.3,
               "band": 0.5}  # fmt: skip
LOWER_SP_MIN = 18.0
LOWER_SP_MAX = 23.0
LOWER_SP_STEP = 0.5
LOWER_MIN_INTERVAL_MIN = 60
LOWER_MAX_WRITES_DAY = 12
LOWER_BAND_BELOW = 0.8
LOWER_BAND_ABOVE = 0.8
LOWER_FLOOR_BELOW = 1.5  # lower floor protection = lower target − this
LOWER_BLOCK_H = 2.0  # setpoint decision blocks
LOWER_DELTAS = (-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0)  # candidate setpoints around the target (K)
LOWER_DELTAS_BY_TRUST = {1: (-0.5, 0.0, 0.5, 1.0), 2: (-0.5, 0.0, 0.5, 1.0, 1.5), 3: LOWER_DELTAS}
LOWER_SWITCH_KWH = 0.05  # reference kWh per setpoint change
LOWER_SEARCH_PASSES = 5
LOWER_SEARCH_MIN_GAIN = 0.01  # × p_ref
W_LOW_MEAN = 0.5  # lower zone: per hour × (target − 24-h mean)², one-sided
LOWER_SUBSTEPS = 2  # explicit sub-steps per 15-min slot
LOWER_G_DECAY_H = 1.0  # a measured loop opening fades into the thermostat model over this time
LOWER_STALE_H = 3.0
# identification
LOWER_MIN_DAYS = 3.0  # lower-zone room data with supply and outdoor
LOWER_FIT_GRID = (0.4, 0.6, 0.8, 1.0, 1.3, 1.7, 2.2)  # × prior for k_w and k_f
LOWER_VALID_RMSE_MAX = 0.5
LOWER_VALID_SKILL_MIN = 0.05
LOWER_HOLDOUT_DAYS = 2.0
LOWER_HEAT_ERR_MAX = 0.15  # relative pump-heat error on the holdout

# --- v0.4.2: the electric heater as a priced resource and its max-power output ------------------------------
HEATER_DM_PER_STEP = 100.0  # DM between heater steps (NIBE 47209 default)
HEATER_CAP_STEP_KW = 0.5  # heater max-power setting resolution (e.g. NIBE 47212)
HEATER_CAP_MIN_INTERVAL_MIN = 15  # the setting is EEPROM-backed on many pumps: writes are rationed
HEATER_CAP_MAX_WRITES_DAY = 12
HEATER_THRESHOLD_RANGE = (1.0, 30.0)  # kW, the power-peak threshold entity

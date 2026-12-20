"""Synthetic SE3-like prices, winter weather and forecast errors (no real market or weather data)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np

SLOT_S = 900
HOUR_S = 3600


@dataclass(frozen=True)
class PriceStyle:
    level: float = 0.9  # median spot SEK/kWh
    level_sigma: float = 0.6  # log-normal day-to-day level
    shape: float = 1.5  # double-peak amplitude (relative)
    noise: float = 0.08  # 15-min relative noise
    spike_rate: float = 0.03  # per hour
    negative_rate: float = 0.01  # per hour (midday, windy)
    vat: float = 1.25
    adders: float = 0.45 + 0.05 * 1.25  # energy tax + a typical markup incl. VAT
    grid_day: float = 0.30
    grid_night: float = 0.15
    # v0.4.2: a fixed total price per local hour (24 values, small noise added); None = the generated market
    scripted: tuple[float, ...] | None = None


VOLATILE = PriceStyle()
# v0.4 two-zone scenario: a typical winter day, cheap night and an expensive evening, ~1-3 SEK/kWh
EVENING = PriceStyle(level=1.0, level_sigma=0.15, shape=1.8, noise=0.05, spike_rate=0.0, negative_rate=0.0)
# v0.4.2 field case (8–9 Dec): cheap 23–06, dear 07–10 and 16–19 (total SEK/kWh)
FIELD_DEC = PriceStyle(
    noise=0.03,
    scripted=tuple(
        0.9 if (h >= 23 or h < 6) else 3.6 if 7 <= h < 10 else 3.0 if 16 <= h < 19 else 1.6 for h in range(24)
    ),
)
FLAT = PriceStyle(level=0.6, level_sigma=0.05, shape=0.03, noise=0.01, spike_rate=0.0, negative_rate=0.0,
                  grid_day=0.27, grid_night=0.27)  # fmt: skip


def _profile(hour: float) -> float:
    """Double peak: morning ~08, evening ~18, trough at night."""
    return math.exp(-((hour - 8.0) ** 2) / 4.0) + 1.2 * math.exp(-((hour - 18.0) ** 2) / 5.0) - 0.4


def prices(start: int, n_slots: int, tz: str, seed: int, style: PriceStyle = VOLATILE) -> np.ndarray:
    """Total price per 15-min slot (currency/kWh), spot composed with VAT, tax and a day/night grid fee."""
    rng = np.random.default_rng(seed)
    zone = ZoneInfo(tz)
    out = np.empty(n_slots)
    day_level: dict[int, float] = {}
    spike = 0.0
    for i in range(n_slots):
        t = datetime.fromtimestamp(start + i * SLOT_S, zone)
        day = t.toordinal()
        if day not in day_level:
            day_level[day] = style.level * math.exp(rng.normal(0.0, style.level_sigma))
        hour = t.hour + t.minute / 60
        if style.scripted is not None:
            out[i] = style.scripted[t.hour] * (1.0 + rng.normal(0.0, style.noise))
            continue
        if t.minute == 0:
            spike = 0.0
            if rng.random() < style.spike_rate:
                spike = rng.uniform(1.0, 3.0)
            elif 10 <= t.hour <= 15 and rng.random() < style.negative_rate * 4:
                spike = -1.0
        spot = (
            day_level[day]
            * max(0.05, 1.0 + style.shape * _profile(hour))
            * (1.0 + rng.normal(0.0, style.noise))
        )
        if spike > 0:
            spot += spike * day_level[day]
        elif spike < 0:
            spot = -0.05  # a negative-price hour
        vat = style.vat if spot > 0 else 1.0
        grid = style.grid_day if 7 <= t.hour < 22 else style.grid_night
        out[i] = spot * vat + style.adders + grid
    return out


@dataclass(frozen=True)
class WeatherStyle:
    mean: float = -3.0
    diurnal: float = 2.5
    synoptic_sigma: float = 4.0
    synoptic_phi: float = 0.97  # hourly AR(1)
    wind_mean: float = 3.5
    clear_prob: float = 0.3  # share of clear-sky regimes
    peak_ghi: float = 220.0  # clear-sky noon GHI (W/m², November in southern Scandinavia)


COLD = WeatherStyle()
MILD = WeatherStyle(mean=6.0, diurnal=2.0, synoptic_sigma=1.0, wind_mean=3.0)
# v0.4.2 field case: a calm, cloudy cold spell, −5…−7 °C at night
FIELD_COLD = WeatherStyle(mean=-4.5, diurnal=1.5, synoptic_sigma=0.5, wind_mean=2.0, clear_prob=0.0)
# v0.4.3: the field case's calm, cloudy spell at −25 °C (the heater runs day and night)
SPELL_25 = WeatherStyle(mean=-25.0, diurnal=1.5, synoptic_sigma=0.5, wind_mean=2.0, clear_prob=0.0)
SNAP = WeatherStyle(mean=-20.0, diurnal=2.0, synoptic_sigma=1.5, wind_mean=2.0, clear_prob=0.6)
# v0.4.6: a cold week (about −10 … −20 °C) and a mild winter week (about −5 … +3 °C), calm and mostly cloudy
COLD_WEEK = WeatherStyle(mean=-15.0, diurnal=2.5, synoptic_sigma=2.0, wind_mean=2.5, clear_prob=0.2)
MILD_WEEK = WeatherStyle(mean=-1.0, diurnal=2.5, synoptic_sigma=2.0, wind_mean=3.0, clear_prob=0.2)


@dataclass(frozen=True)
class Weather:
    start: int  # hourly grid
    t_out: np.ndarray
    wind: np.ndarray
    ghi: np.ndarray

    def at(self, ts: float) -> tuple[float, float, float]:
        """Linear t_out/wind, hourly-held GHI at `ts`."""
        x = (ts - self.start) / HOUR_S
        i = min(max(int(x), 0), len(self.t_out) - 2)
        f = min(max(x - i, 0.0), 1.0)
        lin = (1 - f) * self.t_out[i] + f * self.t_out[i + 1], (1 - f) * self.wind[i] + f * self.wind[i + 1]
        return lin[0], lin[1], float(self.ghi[min(int(x), len(self.ghi) - 1)])


def weather(start: int, hours: int, tz: str, seed: int, style: WeatherStyle = COLD) -> Weather:
    """Hourly winter weather: diurnal cycle + AR(1) synoptic anomaly, wind, cloud regimes → GHI."""
    rng = np.random.default_rng(seed + 1000)
    zone = ZoneInfo(tz)
    sd = style.synoptic_sigma * math.sqrt(1 - style.synoptic_phi**2)
    anomaly, clear, cloudy_left = 0.0, False, 0
    t_out, wind, ghi = np.empty(hours), np.empty(hours), np.empty(hours)
    for i in range(hours):
        t = datetime.fromtimestamp(start + i * HOUR_S, zone)
        anomaly = style.synoptic_phi * anomaly + rng.normal(0.0, sd)
        if cloudy_left <= 0:
            clear, cloudy_left = rng.random() < style.clear_prob, int(rng.integers(6, 36))
        cloudy_left -= 1
        hour = t.hour + 0.5
        t_out[i] = style.mean + anomaly - style.diurnal * math.cos(2 * math.pi * (hour - 15.0) / 24.0)
        wind[i] = max(0.0, style.wind_mean + 0.5 * anomaly + rng.normal(0.0, 1.0))
        sun = max(0.0, math.cos(math.pi * (hour - 12.0) / 8.0)) if 8 <= hour <= 16 else 0.0
        ghi[i] = style.peak_ghi * sun * (1.0 if clear else 0.25)
    return Weather(start=start, t_out=t_out, wind=wind, ghi=ghi)


def forecast_error(issue: int, hours: int, seed: int) -> np.ndarray:
    """AR(1) error by lead hour: σ 0.5 K at 1 h growing to 2 K at 36 h; deterministic per issue time."""
    rng = np.random.default_rng((seed * 1_000_003 + issue // HOUR_S) % 2**32)
    z, out = 0.0, np.empty(hours)
    for lead in range(hours):
        z = 0.95 * z + math.sqrt(1 - 0.95**2) * rng.normal()
        sigma = 0.5 + 1.5 * min(lead, 36) / 36.0
        out[lead] = sigma * z
    return out


def base_load(start: int, hours: int, tz: str, seed: int, spikes_per_day: float = 0.0) -> np.ndarray:
    """Hourly non-heat-pump household load (kW) with optional large-load spikes (e.g. cooking, EV)."""
    rng = np.random.default_rng(seed + 2000)
    zone = ZoneInfo(tz)
    out = np.empty(hours)
    for i in range(hours):
        h = datetime.fromtimestamp(start + i * HOUR_S, zone).hour
        out[i] = 0.4 + 0.5 * math.exp(-((h - 18) ** 2) / 6.0) + 0.3 * math.exp(-((h - 7) ** 2) / 2.0)
        out[i] += abs(rng.normal(0.0, 0.1))
        if rng.random() < spikes_per_day / 24.0:
            out[i] += rng.uniform(1.5, 3.0)
    return out

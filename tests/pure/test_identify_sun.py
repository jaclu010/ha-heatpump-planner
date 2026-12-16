"""v0.4.4 WP3: the solar gain c is fitted on the sun's day-to-day variation, not on a daily pattern.

Field fit: c = 0.00105 (3.5 × the prior), likely daytime internal gains loading on GHI. Synthetic houses with
dense sensors (so the fit is limited by the drivers, not by quantisation)."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from custom_components.heatpump_planner.core.defaults import PRIOR_C
from custom_components.heatpump_planner.core.identify import ghi_split, regular, run_fit
from custom_components.heatpump_planner.core.types import HouseParams

from .synth_house import TRUTH, make
from .test_identify import PRI, PRIOR_FIT, TZ

SUNNY = replace(TRUTH, c=1.0e-3)


def fit(**kw: object):
    syn = make(days=21, sparse=False, dense=True, **kw)
    now = int(syn.t[-1]) + 900
    return run_fit(syn.buffer(), PRIOR_FIT, PRI, [], None, TZ, now)


def test_real_sun_is_recovered() -> None:
    """Clear and overcast days in turn and a real solar gain: c is identified and recovered."""
    model, report = fit(house=SUNNY, sun_days="contrast")
    assert report["house_accepted"], report["rejected"]
    assert report["ghi"]["ghi_identifiable"] and report["ghi"]["ghi_clear_days"] >= 2
    assert model.metrics.ghi_identifiable is True
    assert model.house.c == pytest.approx(SUNNY.c, rel=0.35)


def test_daytime_internal_gains_do_not_load_on_c() -> None:
    """No solar gain at all, but +0.15 K/h of internal gains 10–18 every day: c stays near the prior (the old
    regression on GHI itself took the gains for sun)."""
    model, report = fit(house=replace(TRUTH, c=0.0), sun_days="contrast", day_gain=0.15)
    assert report["house_accepted"], report["rejected"]
    assert report["ghi"]["ghi_identifiable"]
    assert model.house.c <= PRIOR_C + 1e-4


def test_sun_without_day_to_day_variation_is_held_at_the_prior() -> None:
    """The same sun every day (GHI is only a daily pattern) plus daytime gains: not identifiable, c = prior."""
    model, report = fit(house=replace(TRUTH, c=0.0), sun_days="same", day_gain=0.15)
    assert report["ghi"]["ghi_identifiable"] is False
    assert report["ghi"]["ghi_day_corr"] > 0.95
    assert model.house.c == pytest.approx(PRIOR_C)
    assert model.metrics.ghi_identifiable is False


def test_ghi_split_profile_and_contrast_counts() -> None:
    syn = make(days=10, sun_days="contrast")
    bins = regular(syn.buffer().arrays())
    ghi = bins.cols["ghi"]
    anom, mean, rep = ghi_split(bins, ghi, np.ones(len(bins.t), dtype=bool))
    assert abs(float(anom.mean())) < 1e-6 and mean == pytest.approx(float(ghi.mean()), rel=1e-6)
    assert rep["ghi_clear_days"] + rep["ghi_overcast_days"] >= 8
    same = make(days=10, sun_days="same")
    bins = regular(same.buffer().arrays())
    _, _, rep = ghi_split(bins, bins.cols["ghi"], np.ones(len(bins.t), dtype=bool))
    assert rep == {**rep, "ghi_identifiable": False, "ghi_clear_days": 0, "ghi_overcast_days": 0}
    assert isinstance(HouseParams, type)

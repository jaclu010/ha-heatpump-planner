"""Trust gate: confidence from measured skill, levels, hysteresis and authority."""

from __future__ import annotations

import math

from .defaults import CONF_DATA_H, EXCITE_CAP, TRUST_CUTS, TRUST_PROMOTE_FITS
from .types import FitMetrics, TrustLevel


def _clip01(x: float) -> float:
    return min(1.0, max(0.0, x))


def confidence(m: FitMetrics, has_supply: bool) -> float:
    """conf = data · sim · se, capped at EXCITE_CAP without excitation or without a supply sensor."""
    conf = (
        min(1.0, m.valid_hours / CONF_DATA_H)
        * _clip01(1.0 - (m.rmse_dz - 0.2) / 0.6)
        * _clip01(1.0 - m.rel_se_b / 0.5)
    )
    if math.isnan(conf):
        return 0.0
    if m.excited_days < 3 or not has_supply:
        conf = min(conf, EXCITE_CAP)
    return max(0.0, conf)


def level_for(conf: float, source: str) -> TrustLevel:
    """Candidate level; a prior or calibrated model is always NONE."""
    if source in ("prior", "calibrated") or conf < TRUST_CUTS[0]:
        return TrustLevel.NONE
    if conf < TRUST_CUTS[1]:
        return TrustLevel.LOW
    if conf < TRUST_CUTS[2]:
        return TrustLevel.MEDIUM
    return TrustLevel.HIGH


def apply_hysteresis(
    prev: TrustLevel, cand: TrustLevel, consecutive_ok: int, demote: bool
) -> tuple[TrustLevel, int]:
    """(level, consecutive_ok) after one nightly fit: demote at once; promote by 1 level once 2
    consecutive fits qualify (a candidate above the level), then by 1 per further qualifying fit.

    `demote` is an external trigger (rejected nights, monitors): one level down from the lower of
    `prev` and `cand`.
    """
    if demote:
        return TrustLevel(max(TrustLevel.NONE, min(prev, cand) - 1)), 0
    if cand < prev:
        return cand, 0
    if cand == prev:
        return prev, 0
    consecutive_ok += 1
    if consecutive_ok >= TRUST_PROMOTE_FITS:
        return TrustLevel(prev + 1), consecutive_ok
    return prev, consecutive_ok


def authority(level: TrustLevel, max_authority: int) -> int:
    """Steps around the base offset: NONE/LOW 1, MEDIUM 2, HIGH max_authority; capped by max_authority."""
    table = {TrustLevel.NONE: 1, TrustLevel.LOW: 1, TrustLevel.MEDIUM: 2, TrustLevel.HIGH: max_authority}
    return max(0, min(table[level], max_authority))

"""One data path: time-weighted 15-min bins and the columnar training buffer."""

from __future__ import annotations

import math
from bisect import bisect_left, insort
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from .defaults import BUFFER_DAYS
from .serialize import decode_array, encode_array
from .timegrid import align_down
from .types import HOUR_S, SLOT_S

COLUMNS: tuple[str, ...] = (
    "t_out", "ts_calc", "ts_meas", "offset", "hw", "aux_kw", "p_hp_kw", "comp_kw",
    "freq", "max_freq", "dm", "meter_kw", "t_adj", "vent_ok", "ghi", "wind", "price", "wrote", "mode_live",
    "hw_temp", "t_low", "t_floor", "g_low", "sp_low",
)  # fmt: skip
# v0.4 lower zone: room (weighted sensor mean), floor sensors, loop opening 0..1, setpoint in force
EVENT_COLUMNS = frozenset({"wrote"})  # bin value = max of the values added in the bin, 0 if none
_LTS_EVENT_WINDOW_S = HOUR_S // 2  # an LTS-derived indoor event yields to a real one this close


@dataclass(frozen=True, slots=True, eq=False)
class TrainingBins:
    """Columnar bins, NaN for missing; `dt_h` per row (0.25 or 1.0)."""

    t: np.ndarray
    dt_h: np.ndarray
    cols: dict[str, np.ndarray]


@dataclass(frozen=True, slots=True, eq=False)
class IndoorEvents:
    """Indoor reports sorted by time; `sensor` holds entity ids."""

    sensor: np.ndarray
    t: np.ndarray
    value: np.ndarray
    extra_var: np.ndarray


def _f(v: Any) -> float:
    return math.nan if v is None else float(v)


class BinAccumulator:
    """Step-hold, time-weighted means per bin; live events and recorder replay go through `add` alike.

    Events of one column must arrive in time order; an older one is applied at the column's current time.
    """

    def __init__(self, step: int = SLOT_S) -> None:
        self.step = step
        self._cur: int | None = None  # start of the oldest open bin
        self._val: dict[str, float] = {}  # held value, NaN = unknown
        self._pos: dict[str, int] = {}  # integrated up to
        self._acc: dict[int, dict[str, list[float]]] = {}  # bin -> col -> [∫v dt, known s]
        self._evt: dict[int, dict[str, float]] = {}  # bin -> event col -> max
        self.saved_at: int | None = None  # when `state` was taken: held values are known up to here

    def add(self, col: str, ts: int, value: float | None) -> None:
        """Hold `value` for `col` from `ts` on; None means unknown from `ts`."""
        if col not in COLUMNS:
            raise KeyError(col)
        if self._cur is None:
            self._cur = align_down(ts, self.step)
        ts = max(ts, self._cur, self._pos.get(col, self._cur))
        if col in EVENT_COLUMNS:
            if value is not None:
                bin_evt = self._evt.setdefault(align_down(ts, self.step), {})
                bin_evt[col] = max(bin_evt.get(col, -math.inf), float(value))
            return
        self._integrate(col, ts)
        self._val[col] = _f(value)

    def blank_from(self, ts: int) -> None:
        """Every held column becomes unknown from `ts` (nothing was observed after it, e.g. HA was down)."""
        for col in list(self._val):
            self.add(col, ts, None)

    def _integrate(self, col: str, until: int) -> None:
        pos = self._pos.get(col, until)
        if until <= pos:
            self._pos.setdefault(col, pos)
            return
        val = self._val.get(col, math.nan)
        while pos < until:
            start = align_down(pos, self.step)
            end = min(until, start + self.step)
            if not math.isnan(val):
                acc = self._acc.setdefault(start, {}).setdefault(col, [0.0, 0.0])
                acc[0] += val * (end - pos)
                acc[1] += end - pos
            pos = end
        self._pos[col] = until

    def close_until(self, ts: int) -> list[dict[str, float]]:
        """Completed bins ending at or before `ts`: {"t": start, col: mean | NaN}."""
        end = align_down(ts, self.step)
        if self._cur is None or end <= self._cur:
            return []
        for col in self._val:
            self._integrate(col, end)
        rows = []
        for start in range(self._cur, end, self.step):
            acc = self._acc.pop(start, {})
            evt = self._evt.pop(start, {})
            row: dict[str, float] = {"t": start}
            for col in COLUMNS:
                if col in EVENT_COLUMNS:
                    row[col] = evt.get(col, 0.0)
                else:
                    total, known = acc.get(col, (0.0, 0.0))
                    row[col] = total / known if known > 0 else math.nan
            rows.append(row)
        self._cur = end
        return rows

    def state(self, saved_at: int | None = None) -> dict:
        """JSON-safe partial state (HistoryStore); `saved_at` is the time the inputs were last observed."""
        return {
            "saved_at": saved_at,
            "step": self.step,
            "cur": self._cur,
            "val": {k: None if math.isnan(v) else v for k, v in self._val.items()},
            "pos": dict(self._pos),
            "acc": {str(b): cols for b, cols in self._acc.items()},
            "evt": {str(b): cols for b, cols in self._evt.items()},
        }

    @classmethod
    def restore(cls, d: dict) -> BinAccumulator:
        """Inverse of `state`."""
        acc = cls(int(d["step"]))
        acc._cur = d["cur"]
        acc._val = {k: _f(v) for k, v in d["val"].items()}
        acc._pos = {k: int(v) for k, v in d["pos"].items()}
        acc._acc = {int(b): {c: list(v) for c, v in cols.items()} for b, cols in d["acc"].items()}
        acc._evt = {int(b): dict(cols) for b, cols in d["evt"].items()}
        acc.saved_at = d.get("saved_at")
        return acc


class TrainingBuffer:
    """Bins and indoor events for the fits, kept for `retain_days` behind the newest data.

    Merge priority: rows already held (own buffer, then replayed states) win over new rows of the same
    resolution, whose values only fill NaN cells; finer rows replace overlapping coarser (LTS) rows.
    """

    def __init__(self, retain_days: int = BUFFER_DAYS) -> None:
        self.retain_days = retain_days
        self._t = np.empty(0, dtype=np.int64)
        self._dt = np.empty(0, dtype=np.int64)
        self._x = np.empty((0, len(COLUMNS)))
        self._ev: dict[str, dict[int, tuple[float, float]]] = {}  # sensor -> ts -> (value, extra_var)
        self._ev_t: dict[str, list[int]] = {}  # sensor -> sorted event times

    def __len__(self) -> int:
        return len(self._t)

    def copy(self) -> TrainingBuffer:
        """Independent copy, cheap enough for the event loop (the event tuples are immutable)."""
        buf = TrainingBuffer(self.retain_days)
        buf._t, buf._dt, buf._x = self._t.copy(), self._dt.copy(), self._x.copy()
        buf._ev = {s: dict(ev) for s, ev in self._ev.items()}
        buf._ev_t = {s: list(times) for s, times in self._ev_t.items()}
        return buf

    def extend(self, rows: Sequence[Mapping[str, float]], step: int = SLOT_S) -> None:
        """Merge bin rows of length `step` (dedup by t)."""
        if not rows:
            return
        t_new, first = np.unique(np.array([int(r["t"]) for r in rows], dtype=np.int64), return_index=True)
        x_new = np.array([[_f(rows[i].get(c)) for c in COLUMNS] for i in first], dtype=float).reshape(
            -1, len(COLUMNS)
        )
        keep_new = np.ones(len(t_new), dtype=bool)
        keep_old = np.ones(len(self._t), dtype=bool)

        same = self._dt == step
        _, i_old, i_new = np.intersect1d(self._t[same], t_new, return_indices=True)
        i_old = np.flatnonzero(same)[i_old]
        old_rows = self._x[i_old]
        self._x[i_old] = np.where(np.isnan(old_rows), x_new[i_new], old_rows)
        keep_new[i_new] = False

        coarse = np.flatnonzero(self._dt > step)  # old coarser rows overlapped by a new row go
        lo = np.searchsorted(t_new, self._t[coarse])
        hi = np.searchsorted(t_new, self._t[coarse] + self._dt[coarse])
        keep_old[coarse[hi > lo]] = False
        fine_t = self._t[self._dt < step]  # new rows overlapping an old finer row go
        keep_new &= np.searchsorted(fine_t, t_new + step) <= np.searchsorted(fine_t, t_new)

        t = np.concatenate([self._t[keep_old], t_new[keep_new]])
        order = np.argsort(t, kind="stable")
        self._t = t[order]
        self._dt = np.concatenate([self._dt[keep_old], np.full(keep_new.sum(), step, dtype=np.int64)])[order]
        self._x = np.concatenate([self._x[keep_old], x_new[keep_new]])[order]
        self._trim()

    def add_indoor(self, entity_id: str, ts: int, value: float, extra_var: float = 0.0) -> None:
        """Add one indoor report; `extra_var` > 0 marks an LTS-derived event, which yields to real ones."""
        ts = int(ts)
        ev = self._ev.setdefault(entity_id, {})
        if ts in ev:
            return
        times = self._ev_t.setdefault(entity_id, [])
        lo = bisect_left(times, ts - _LTS_EVENT_WINDOW_S + 1)
        hi = bisect_left(times, ts + _LTS_EVENT_WINDOW_S)
        near = times[lo:hi]
        if extra_var > 0:
            if any(ev[k][1] == 0 for k in near):
                return
        else:
            lts = [k for k in near if ev[k][1] > 0]
            for k in lts:
                del ev[k]
            if lts:
                times[lo:hi] = [k for k in near if k in ev]
        ev[ts] = (float(value), float(extra_var))
        insort(times, ts)

    def _trim(self) -> None:
        newest = [t[-1] for t in self._ev_t.values() if t] + ([int(self._t[-1])] if len(self._t) else [])
        if not newest:
            return
        cutoff = max(newest) - self.retain_days * 86400
        if len(self._t) and self._t[0] < cutoff:
            keep = self._t >= cutoff
            self._t, self._dt, self._x = self._t[keep], self._dt[keep], self._x[keep]
        for sensor, times in self._ev_t.items():
            n = bisect_left(times, cutoff)
            for k in times[:n]:
                del self._ev[sensor][k]
            del times[:n]

    def arrays(self, since: int | None = None) -> TrainingBins:
        """Columnar copy of the rows starting at or after `since`."""
        sel = slice(None) if since is None else self._t >= since
        x = self._x[sel]
        return TrainingBins(
            t=self._t[sel].copy(),
            dt_h=self._dt[sel] / HOUR_S,
            cols={c: x[:, i].copy() for i, c in enumerate(COLUMNS)},
        )

    def events(self, since: int | None = None) -> IndoorEvents:
        """Indoor events at or after `since`, sorted by time."""
        items = sorted(
            (t, s, v) for s, ev in self._ev.items() for t, v in ev.items() if since is None or t >= since
        )
        return IndoorEvents(
            sensor=np.array([i[1] for i in items], dtype=str),
            t=np.array([i[0] for i in items], dtype=np.int64),
            value=np.array([i[2][0] for i in items], dtype=float),
            extra_var=np.array([i[2][1] for i in items], dtype=float),
        )

    def to_dict(self) -> dict:
        """JSON-safe form: base64 float32 arrays, times in minutes from `t0`."""
        t0 = int(self._t[0]) if len(self._t) else 0
        sensors = sorted(s for s, ev in self._ev.items() if ev)
        index = {s: i for i, s in enumerate(sensors)}
        return {
            "retain_days": self.retain_days,
            "columns": list(COLUMNS),
            "t0": t0,
            "t_min": encode_array((self._t - t0) / 60),
            "dt_min": encode_array(self._dt / 60),
            "x": encode_array(self._x),
            "sensors": sensors,
            "events": [[index[s], t, v[0], v[1]] for s, ev in self._ev.items() for t, v in ev.items()],
        }

    @classmethod
    def from_dict(cls, d: dict) -> TrainingBuffer:
        """Inverse of `to_dict`; columns are matched by name (unknown dropped, missing NaN)."""
        buf = cls(int(d.get("retain_days", BUFFER_DAYS)))
        buf._t = np.rint(decode_array(d["t_min"]) * 60).astype(np.int64) + int(d["t0"])
        buf._dt = np.rint(decode_array(d["dt_min"]) * 60).astype(np.int64)
        stored = decode_array(d["x"]).reshape(len(buf._t), len(d["columns"]))
        buf._x = np.full((len(buf._t), len(COLUMNS)), math.nan)
        for j, name in enumerate(d["columns"]):
            if name in COLUMNS:
                buf._x[:, COLUMNS.index(name)] = stored[:, j]
        sensors = d["sensors"]
        for s, t, v, ev in d["events"]:
            buf._ev.setdefault(sensors[s], {})[int(t)] = (float(v), float(ev))
        buf._ev_t = {s: sorted(ev) for s, ev in buf._ev.items()}
        return buf

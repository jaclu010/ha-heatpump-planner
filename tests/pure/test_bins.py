"""BinAccumulator time weighting and TrainingBuffer merging, retention and persistence."""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from custom_components.heatpump_planner.core.bins import COLUMNS, BinAccumulator, TrainingBuffer
from custom_components.heatpump_planner.core.serialize import decode_array, encode_array

T0 = 1_790_000_000 - 1_790_000_000 % 900
DAY = 86400


def rows_equal(a: list[dict], b: list[dict]) -> bool:
    if len(a) != len(b):
        return False
    for ra, rb in zip(a, b, strict=True):
        for k in ("t", *COLUMNS):
            va, vb = ra[k], rb[k]
            if not (va == pytest.approx(vb, abs=1e-9) or (math.isnan(va) and math.isnan(vb))):
                return False
    return True


def test_columns_contract() -> None:
    assert len(COLUMNS) == 24 and len(set(COLUMNS)) == 24
    assert COLUMNS[0] == "t_out" and COLUMNS[19] == "hw_temp"  # v0.3 appended hw_temp
    assert COLUMNS[20:] == ("t_low", "t_floor", "g_low", "sp_low")  # v0.4 lower zone, appended


def test_v03_buffer_loads_with_v04_columns() -> None:
    """A v0.3 buffer (20 columns) loads; the lower-zone columns come back NaN."""
    buf = TrainingBuffer()
    buf.extend([{"t": T0, "t_out": 1.0, "hw_temp": 50.0}])
    d = buf.to_dict()
    old = decode_array(d["x"]).reshape(1, len(COLUMNS))[:, :20]
    d = {**d, "columns": list(COLUMNS[:20]), "x": encode_array(old)}
    back = TrainingBuffer.from_dict(d).arrays()
    assert back.cols["t_out"][0] == pytest.approx(1.0) and back.cols["hw_temp"][0] == pytest.approx(50.0)
    assert all(np.isnan(back.cols[c][0]) for c in COLUMNS[20:])


def test_step_hold_time_weighting() -> None:
    acc = BinAccumulator()
    acc.add("t_out", T0, 10.0)
    acc.add("t_out", T0 + 300, 20.0)
    rows = acc.close_until(T0 + 1800)
    assert [r["t"] for r in rows] == [T0, T0 + 900]
    assert rows[0]["t_out"] == pytest.approx((10 * 300 + 20 * 600) / 900)
    assert rows[1]["t_out"] == pytest.approx(20.0)  # held into the next bin
    assert math.isnan(rows[0]["ts_calc"])  # never reported
    assert acc.close_until(T0 + 1799) == []  # nothing new completed


def test_unknown_gaps() -> None:
    acc = BinAccumulator()
    acc.add("dm", T0, -100.0)
    acc.add("dm", T0 + 450, None)  # unavailable from here
    acc.add("dm", T0 + 900 + 600, -200.0)
    r0, r1, r2 = acc.close_until(T0 + 2700)
    assert r0["dm"] == pytest.approx(-100.0)  # mean of the known part only
    assert r1["dm"] == pytest.approx(-200.0)
    assert r2["dm"] == pytest.approx(-200.0)
    acc.add("dm", T0 + 2700, None)
    (r3,) = acc.close_until(T0 + 3600)
    assert math.isnan(r3["dm"])


def test_hot_water_fraction_and_event_column() -> None:
    acc = BinAccumulator()
    acc.add("hw", T0, 0.0)
    acc.add("hw", T0 + 300, 1.0)
    acc.add("hw", T0 + 600, 0.0)
    acc.add("wrote", T0 + 100, 1.0)
    acc.add("wrote", T0 + 100, 0.0)
    r0, r1 = acc.close_until(T0 + 1800)
    assert r0["hw"] == pytest.approx(1 / 3)
    assert r1["hw"] == 0.0
    assert r0["wrote"] == 1.0 and r1["wrote"] == 0.0


def test_out_of_order_event_applies_at_current_time() -> None:
    acc = BinAccumulator()
    acc.add("offset", T0, 1.0)
    acc.add("offset", T0 + 600, 2.0)
    acc.add("offset", T0 + 300, 5.0)  # late: applied at T0 + 600
    (r0,) = acc.close_until(T0 + 900)
    assert r0["offset"] == pytest.approx((1 * 600 + 5 * 300) / 900)
    with pytest.raises(KeyError):
        acc.add("bogus", T0, 1.0)


def _events(seed: int, hours: int = 6) -> list[tuple[str, int, float | None]]:
    rng = np.random.default_rng(seed)
    cols = ["t_out", "ts_calc", "offset", "hw", "dm", "p_hp_kw", "wrote"]
    ev = []
    for col in cols:
        t = T0 + int(rng.integers(0, 120))
        while t < T0 + hours * 3600:
            val = None if rng.random() < 0.05 else float(rng.normal(0, 5))
            ev.append((col, t, val))
            t += int(rng.integers(20, 1200))
    return sorted(ev, key=lambda e: e[1])


def test_replay_equals_live() -> None:
    ev = _events(7)
    end = T0 + 6 * 3600
    live = BinAccumulator()
    live_rows: list[dict] = []
    i = 0
    for q in range(T0 + 900, end + 1, 900):
        while i < len(ev) and ev[i][1] < q:
            live.add(*ev[i])
            i += 1
        live_rows += live.close_until(q + 20)  # quarter tick, 20 s late
    replay = BinAccumulator()
    for col in sorted({e[0] for e in ev}):  # per entity, not globally sorted
        for e in ev:
            if e[0] == col:
                replay.add(*e)
    assert rows_equal(live_rows, replay.close_until(end))


def test_state_round_trip_mid_stream() -> None:
    ev = _events(11, hours=3)
    end = T0 + 3 * 3600
    whole = BinAccumulator()
    for e in ev:
        whole.add(*e)
    expected = whole.close_until(end)
    first = BinAccumulator()
    half = [e for e in ev if e[1] < T0 + 5000]
    for e in half:
        first.add(*e)
    rows = first.close_until(T0 + 3600)
    restored = BinAccumulator.restore(json.loads(json.dumps(first.state())))
    for e in ev[len(half) :]:
        restored.add(*e)
    rows += restored.close_until(end)
    assert rows_equal(rows, expected)


def test_blank_from_after_restore_leaves_the_gap_unknown() -> None:
    acc = BinAccumulator()
    acc.add("t_out", T0, -5.0)
    acc.add("comp_kw", T0 + 60, 1.5)
    acc.add("wrote", T0, 1.0)
    restored = BinAccumulator.restore(json.loads(json.dumps(acc.state(saved_at=T0 + 1800))))
    assert restored.saved_at == T0 + 1800
    restored.blank_from(restored.saved_at)
    restored.add("t_out", T0 + 6 * 3600, -2.0)  # the live seed after a 6 h outage
    rows = restored.close_until(T0 + 6 * 3600 + 900)
    assert len(rows) == 25
    assert rows[0]["t_out"] == -5.0 and rows[1]["t_out"] == -5.0 and rows[0]["wrote"] == 1.0
    assert all(math.isnan(r["t_out"]) and math.isnan(r["comp_kw"]) for r in rows[2:24])
    assert rows[24]["t_out"] == -2.0 and math.isnan(rows[24]["comp_kw"])


def _row(t: int, **vals: float) -> dict:
    return {"t": t, **vals}


def test_buffer_merge_priority() -> None:
    buf = TrainingBuffer()
    buf.extend([_row(T0, t_out=1.0), _row(T0 + 900, t_out=2.0)])
    buf.extend([_row(T0 + 900, t_out=9.0, dm=-50.0), _row(T0 + 1800, t_out=3.0)])  # replay overlaps own
    a = buf.arrays()
    assert a.t.tolist() == [T0, T0 + 900, T0 + 1800]
    assert a.cols["t_out"].tolist() == [1.0, 2.0, 3.0]  # existing row wins ...
    assert a.cols["dm"][1] == -50.0  # ... and only NaN cells are filled
    assert np.allclose(a.dt_h, 0.25)


def test_buffer_lts_rows_yield_to_bins() -> None:
    buf = TrainingBuffer()
    h0 = T0 - T0 % 3600 - 3 * 3600
    buf.extend([_row(h0 + i * 3600, t_out=float(i)) for i in range(3)], step=3600)
    buf.extend([_row(h0 + 3600 + 900, t_out=7.0)])  # a fine row inside the second hour
    buf.extend([_row(h0 + 2 * 3600, t_out=99.0), _row(h0 + 3 * 3600, t_out=3.0)], step=3600)
    a = buf.arrays()
    assert a.t.tolist() == [h0, h0 + 3600 + 900, h0 + 2 * 3600, h0 + 3 * 3600]
    assert a.dt_h.tolist() == [1.0, 0.25, 1.0, 1.0]
    assert a.cols["t_out"].tolist() == [0.0, 7.0, 2.0, 3.0]  # LTS dedup: existing hour kept
    buf.extend([_row(h0 + 3 * 3600 + 900, t_out=3.5)], step=3600)  # misaligned coarse over coarse: kept
    assert len(buf) == 5


def test_buffer_since_filter() -> None:
    buf = TrainingBuffer()
    buf.extend([_row(T0 + i * 900, offset=float(i)) for i in range(8)])
    a = buf.arrays(since=T0 + 4 * 900)
    assert a.t.tolist() == [T0 + i * 900 for i in range(4, 8)]
    assert a.cols["offset"].tolist() == [4.0, 5.0, 6.0, 7.0]
    a.cols["offset"][0] = 99.0  # a copy
    assert buf.arrays().cols["offset"][4] == 4.0


def test_buffer_retention() -> None:
    buf = TrainingBuffer(retain_days=2)
    buf.extend([_row(T0, t_out=1.0)])
    buf.add_indoor("sensor.a", T0 + 10, 20.0)
    buf.extend([_row(T0 + DAY, t_out=2.0)])
    assert len(buf) == 2
    buf.extend([_row(T0 + 2 * DAY + 900, t_out=3.0)])
    assert buf.arrays().t.tolist() == [T0 + DAY, T0 + 2 * DAY + 900]
    assert len(buf.events().t) == 0


def test_indoor_events_dedup_and_lts_priority() -> None:
    buf = TrainingBuffer()
    buf.add_indoor("sensor.b", T0 + 500, 19.5)
    buf.add_indoor("sensor.a", T0 + 100, 20.0)
    buf.add_indoor("sensor.a", T0 + 100, 20.3)  # duplicate report: first kept
    buf.add_indoor("sensor.a", T0 + 1800, 20.4, extra_var=0.0225)  # LTS-derived, near a real one
    buf.add_indoor("sensor.a", T0 + 9000, 21.0, extra_var=0.0225)  # LTS-derived, alone
    buf.add_indoor("sensor.a", T0 + 9500, 21.2)  # real report replaces the nearby LTS event
    buf.add_indoor("sensor.a", T0 + 20000, 21.0, extra_var=0.0225)
    ev = buf.events()
    assert ev.t.tolist() == [T0 + 100, T0 + 500, T0 + 9500, T0 + 20000]
    assert ev.sensor.tolist() == ["sensor.a", "sensor.b", "sensor.a", "sensor.a"]
    assert ev.value.tolist() == [20.0, 19.5, 21.2, 21.0]
    assert ev.extra_var.tolist() == [0.0, 0.0, 0.0, 0.0225]
    assert buf.events(since=T0 + 1000).t.tolist() == [T0 + 9500, T0 + 20000]


def test_buffer_round_trip() -> None:
    rng = np.random.default_rng(3)
    buf = TrainingBuffer(retain_days=30)
    buf.extend([_row(T0 - 7200, t_out=-1.0, dm=-300.0)], step=3600)
    buf.extend([{"t": T0 + i * 900, **{c: float(rng.normal()) for c in COLUMNS[:12]}} for i in range(200)])
    buf.add_indoor("sensor.a", T0 + 123, 20.1)
    buf.add_indoor("sensor.b", T0 + 4567, 19.7, extra_var=0.01)
    data = json.loads(json.dumps(buf.to_dict()))
    back = TrainingBuffer.from_dict(data)
    a, b = buf.arrays(), back.arrays()
    assert back.retain_days == 30
    assert b.t.tolist() == a.t.tolist()
    assert b.dt_h.tolist() == a.dt_h.tolist()
    for c in COLUMNS:
        assert np.allclose(a.cols[c], b.cols[c], rtol=1e-6, equal_nan=True), c
    ea, eb = buf.events(), back.events()
    assert eb.t.tolist() == ea.t.tolist() and eb.sensor.tolist() == ea.sensor.tolist()
    assert np.allclose(eb.value, ea.value) and np.allclose(eb.extra_var, ea.extra_var)


def test_buffer_from_dict_column_drift() -> None:
    buf = TrainingBuffer()
    buf.extend([_row(T0, t_out=1.5, dm=-10.0)])
    data = buf.to_dict()
    data["columns"] = [("old_col" if c == "dm" else c) for c in data["columns"]]
    back = TrainingBuffer.from_dict(data).arrays()
    assert back.cols["t_out"][0] == 1.5
    assert math.isnan(back.cols["dm"][0])


def test_empty_buffer() -> None:
    buf = TrainingBuffer()
    buf.extend([])
    back = TrainingBuffer.from_dict(json.loads(json.dumps(buf.to_dict())))
    assert len(back) == 0 and len(back.events().t) == 0
    assert back.arrays().cols["t_out"].shape == (0,)

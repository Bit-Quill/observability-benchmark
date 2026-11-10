# SPDX-License-Identifier: Apache-2.0
"""Driver pauses in a step's request records (D-91).

A driver pause is an interval in which the driver process neither sent a request nor received an answer although
requests fell due: its timers and its socket reads stopped together, so the requests due in the interval go out
late in one burst when it ends, and the answers of the requests in flight are read late too. The client host was
not short of capacity (its in-flight cap was not full and its CPU was low); the process itself was busy. Such a
pause makes the step's scheduling lag p99 exceed the lateness limit when the late requests are more than 1% of the
step, which reads as "client limit" although the client could drive the rate the rest of the step.

`pauses(rows, step)` finds the pauses of one step from requests.parquet rows: gaps of at least MIN_GAP_S between
consecutive driver events (a send or a receive of any request of the step, warm-up included) that contain the due
time of a measured request sent at or after the gap's end. `judge(attempt_dir, step, lateness_ms)` adds the lag of
the measured requests due outside every pause.
"""
from __future__ import annotations

import os

MIN_GAP_S = 1.0


def _p99(v):
    if not v:
        return None
    v = sorted(v)
    k = (len(v) - 1) * 0.99
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def pauses(rows: list, step: str, min_gap_s: float = MIN_GAP_S) -> dict:
    """rows: dicts with step, purpose, t_sched_ns, t_start_ns, t_end_ns. Returns {windows: [{start_s, end_s,
    late}], measured, late_in_pauses, lag_p99_outside_ms, lag_p99_ms} (times relative to the step's first due
    time)."""
    rs = [r for r in rows if r.get("step") == step and r.get("t_sched_ns") is not None and
          r.get("t_start_ns") is not None]
    if not rs:
        return {"windows": [], "measured": 0}
    t0 = min(r["t_sched_ns"] for r in rs)
    ev = sorted({r["t_start_ns"] for r in rs} | {r["t_end_ns"] for r in rs if r.get("t_end_ns") is not None})
    gaps = [(a, b) for a, b in zip(ev, ev[1:]) if b - a >= min_gap_s * 1e9]
    meas = [r for r in rs if r.get("purpose") != "warmup"]
    windows, inside = [], set()
    for a, b in gaps:
        late = [i for i, r in enumerate(meas) if a < r["t_sched_ns"] < b and r["t_start_ns"] >= b]
        if late:
            windows.append({"start_s": round((a - t0) / 1e9, 3), "end_s": round((b - t0) / 1e9, 3),
                            "late": len(late)})
            inside.update(late)
    lag = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in meas]
    out_lag = [x for i, x in enumerate(lag) if i not in inside]
    return {"windows": windows, "measured": len(meas), "late_in_pauses": len(inside),
            "lag_p99_ms": _p99(lag), "lag_p99_outside_ms": _p99(out_lag)}


def judge(attempt_dir: str, step_rec: dict, lateness_ms: float, client_cpu_limit: float) -> dict | None:
    """D-91 for one step that read as a client limit: a record of the pauses when the step's lag exceeded the limit
    only inside driver pauses (its in-flight cap not full, client CPU under the limit), else None."""
    rp = os.path.join(attempt_dir or "", "requests.parquet")
    if not os.path.exists(rp) or not step_rec:
        return None
    if step_rec.get("inflight_cap_full") or (step_rec.get("client_cpu_pct") or 0) >= client_cpu_limit:
        return None
    import pyarrow.parquet as pq
    t = pq.read_table(rp, columns=["step", "purpose", "t_sched_ns", "t_start_ns", "t_end_ns"]).to_pylist()
    p = pauses(t, step_rec.get("step"))
    if not p["windows"] or p.get("lag_p99_outside_ms") is None or p["lag_p99_outside_ms"] >= lateness_ms:
        return None
    return dict(p, step=step_rec.get("step"), lateness_ms=lateness_ms,
                pause_s=[round(w["end_s"] - w["start_s"], 2) for w in p["windows"]])

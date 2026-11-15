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

D-108: a step runs in several driver processes (obench.drivers.olproc), and one of them can stall while the others
keep sending, so a gap in the events of the whole step never shows it. Every request record names the process that
sent it (`proc`, with `client`), and `process_stalls(rows, step)` looks at each process on its own: a stall is a gap
of at least STALL_MIN_S between consecutive sends of one process (or from its first due time to its first send)
that contains the due time of a measured request of that process at least STALL_MIN_S before the gap's end, so
that request went out at least STALL_MIN_S late, while the process had a free in-flight slot (its requests in flight
at the gap's start under its own cap; with every slot taken the wait is the system's backpressure, D-76). Only sends
count: a worker thread that reads an answer does not show that the process's timers ran. Records without `proc`
(written before D-108) give no per-process result, and their steps are judged as before. `judge` uses the
per-process stalls when the records have them.
"""
from __future__ import annotations

import bisect
import os

MIN_GAP_S = 1.0
STALL_MIN_S = 0.5               # D-108: 100x the 5 ms lateness limit, far above a timer's jitter or a GC pause
STALL_RULE = "D-108"
STALL_LABEL = "not measured: driver stall"
MAX_WINDOWS = 20                # stall windows kept in a step record (the count is always kept)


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
    only inside driver pauses (its in-flight cap not full, client CPU under the limit), else None. D-108: with
    per-process records the pauses are the stalls of each driver process (`process_stalls`)."""
    rp = os.path.join(attempt_dir or "", "requests.parquet")
    if not os.path.exists(rp) or not step_rec:
        return None
    if step_rec.get("inflight_cap_full") or (step_rec.get("client_cpu_pct") or 0) >= client_cpu_limit:
        return None
    t = read_rows(rp)
    ps = process_stalls(t, step_rec.get("step"), proc_cap=proc_cap(step_rec))
    if ps["per_process"]:
        p = {"windows": ps["windows"], "measured": ps["measured"], "late_in_pauses": ps["late_in_stalls"],
             "lag_p99_ms": ps.get("lag_p99_ms"), "lag_p99_outside_ms": ps.get("lag_p99_outside_ms"),
             "per_process": True, "rule": STALL_RULE}
    else:
        p = pauses(t, step_rec.get("step"))
    if not p["windows"] or p.get("lag_p99_outside_ms") is None or p["lag_p99_outside_ms"] >= lateness_ms:
        return None
    return dict(p, step=step_rec.get("step"), lateness_ms=lateness_ms,
                pause_s=[round(w["end_s"] - w["start_s"], 2) for w in p["windows"]])


# ------------------------------------------------------------------------------------------------ D-108
COLUMNS = ["step", "purpose", "t_sched_ns", "t_start_ns", "t_end_ns", "client", "proc"]


def read_rows(path: str, steps: set | None = None) -> list:
    """The request records the pause and stall checks read (the columns the file has; `proc` only after D-108)."""
    import pyarrow.parquet as pq
    pf = pq.ParquetFile(path)
    cols = [c for c in COLUMNS if c in pf.schema_arrow.names]
    rows = pf.read(columns=cols).to_pylist()
    return [r for r in rows if r.get("step") in steps] if steps is not None else rows


def has_procs(path: str) -> bool:
    """Whether a requests.parquet names the driver process of each request (written from D-108 on)."""
    if not os.path.exists(path or ""):
        return False
    import pyarrow.parquet as pq
    return "proc" in pq.ParquetFile(path).schema_arrow.names


def proc_cap(step_rec: dict) -> float | None:
    """One driver process's in-flight cap: the step's cap is the sum over its processes, which share it evenly."""
    cap, n = (step_rec or {}).get("inflight_cap"), (step_rec or {}).get("procs")
    return float(cap) / int(n) if cap and n else None


def _median(v):
    v = sorted(v)
    return v[len(v) // 2] if v else None


def process_stalls(rows: list, step: str, min_s: float = STALL_MIN_S, proc_cap: float | None = None) -> dict:
    """D-108 stalls of one step, per driver process. rows: dicts with step, purpose, t_sched_ns, t_start_ns,
    t_end_ns, client, proc. Returns {per_process, windows: [{client, proc, start_s, end_s, late, lag_max_ms,
    lag_p50_ms, inflight}], processes, measured, late_in_stalls, lag_p99_ms, lag_p99_outside_ms}; times in seconds
    from the first due time of the step's measured requests (negative: in the warm-up). per_process is False (and
    nothing is judged) when the records do not name their process."""
    rs = [r for r in rows if r.get("step") == step and r.get("t_sched_ns") is not None and
          r.get("t_start_ns") is not None]
    meas_all = [r for r in rs if r.get("purpose") != "warmup"]
    if not rs or all(r.get("proc") is None for r in rs):
        return {"per_process": False, "windows": [], "measured": len(meas_all)}
    t0 = min(r["t_sched_ns"] for r in (meas_all or rs))
    groups = {}
    for r in rs:
        groups.setdefault((r.get("client"), r.get("proc")), []).append(r)
    gap = int(min_s * 1e9)
    windows, inside = [], set()
    for key in sorted(groups, key=lambda k: (str(k[0]), -1 if k[1] is None else int(k[1]))):
        g = groups[key]
        sends = sorted(r["t_start_ns"] for r in g)
        ev = [min(sends[0], min(r["t_sched_ns"] for r in g)) - 1] + sends
        meas = sorted((r for r in g if r.get("purpose") != "warmup"), key=lambda r: r["t_sched_ns"])
        due = [r["t_sched_ns"] for r in meas]
        for a, b in zip(ev, ev[1:]):
            if b - a < gap:
                continue
            late = [r for r in meas[bisect.bisect_right(due, a):bisect.bisect_right(due, b - gap)]
                    if r["t_start_ns"] >= b]
            if not late:
                continue
            infl = sum(1 for r in g if r["t_start_ns"] <= a and (r.get("t_end_ns") is None or r["t_end_ns"] > a))
            if proc_cap and infl >= proc_cap:
                continue                     # every slot of the process taken: the system's backpressure
            lags = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in late]
            windows.append({"client": key[0], "proc": key[1], "start_s": round((a - t0) / 1e9, 3),
                            "end_s": round((b - t0) / 1e9, 3), "late": len(late), "lag_max_ms": round(max(lags), 1),
                            "lag_p50_ms": round(_median(lags), 1), "inflight": infl})
            inside.update(id(r) for r in late)
    lag = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in meas_all]
    out_lag = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in meas_all if id(r) not in inside]
    windows.sort(key=lambda w: w["start_s"])
    return {"per_process": True, "windows": windows, "processes": len(groups), "measured": len(meas_all),
            "late_in_stalls": len(inside), "lag_p99_ms": _p99(lag), "lag_p99_outside_ms": _p99(out_lag),
            "min_s": min_s}


def step_stall(rows: list, step_rec: dict, min_s: float = STALL_MIN_S) -> tuple:
    """(check, record) for one step record: check "per process (D-108)" with the stall record (None when no process
    stalled), or "no per-process records" (records before D-108; the step is judged as before) with None."""
    ps = process_stalls(rows, step_rec.get("step"), min_s, proc_cap(step_rec))
    if not ps["per_process"]:
        return "no per-process records", None
    if not ps["windows"]:
        return "per process (D-108)", None
    w = ps["windows"]
    rec = {"rule": STALL_RULE, "min_s": min_s, "stalls": len(w), "windows": w[:MAX_WINDOWS],
           "processes": sorted({"%s/p%s" % (x["client"], x["proc"]) for x in w}),
           "late_in_stalls": ps["late_in_stalls"], "measured": ps["measured"],
           "lag_max_ms": max(x["lag_max_ms"] for x in w), "lag_p99_ms": ps["lag_p99_ms"],
           "lag_p99_outside_ms": ps["lag_p99_outside_ms"]}
    return "per process (D-108)", rec


def describe(rec: dict) -> str:
    """One line for a stall record: where and how long the first stall was, and how many there were."""
    w = (rec.get("windows") or [{}])[0]
    return "%d stall(s) in %s; first: %s process %s at %s-%s s, requests up to %.0f ms late with %s in flight" % (
        rec.get("stalls", 0), ", ".join(rec.get("processes") or []), w.get("client"), w.get("proc"),
        w.get("start_s"), w.get("end_s"), w.get("lag_max_ms") or 0, w.get("inflight"))

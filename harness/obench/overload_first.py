# SPDX-License-Identifier: Apache-2.0
"""Client lag caused by an overloaded system (D-107).

An open-loop step above the knee keeps sending at its rate while the system answers more and more slowly, so the
requests in flight grow into the thousands. Each driver process then serves that many open requests, and its
scheduling lag can pass the lateness limit although the client host is mostly idle and its in-flight cap is not
full. Judged over the whole step, that lag reads as a client limit (D-77), although the system had broken the SLO
before the client fell behind: the lag is a consequence of the overload, not its cause.

`judge` looks at the order of events in the step above the knee, from its request records: the step is split into
fixed windows by due time, and the first window that broke a limit the step itself broke is found. Only the limits
named in the step's stop reason count: the SLO when it names `slo` (a window breaks it when the p99 of its latency
from the due time is over the target), the error limit when it names `errors` (the break is the first window by
whose end the sample's failed requests add up to the error limit of the whole sample, max_err times its measured
requests, so a few isolated errors cannot place it). A step whose stop reason names neither (only cpu, thread_pool,
disk, throughput or backpressure) has no break the request records can place in time and is left as it is. When
the client was on schedule in the break window and in the window before it (lag p99 under the lateness limit, the
lag measured from the due time to the send, so the wait for an in-flight slot is included), the system broke the
limit first and the step counts as saturated by the system. A client whose CPU reached the client limit stays a client limit, as does a step
whose lag came first. A step run several times (knee repeats) is judged per sample; most samples must show it.
D-108: a step above that is not measured because a driver process stalled is judged the same way, with one more
condition: every stall began after the end of the window in which the system broke the limit (a stall that follows
the overload, like the lag, does not explain it). It applies to a step with one sample only.
"""
from __future__ import annotations

import os

WINDOW_S = 10.0
SAMPLE_GAP_S = 30.0          # due times this far apart belong to different samples of the step
RULE = "D-107"
LIMITS = ("slo", "errors")   # the stop reasons (saturation.verdict) a window of request records can show
CLIENT_LIMIT_LABEL = "not saturated: client limit"
COLUMNS = ["step", "purpose", "stream", "status", "t_sched_ns", "t_start_ns", "latency_ms", "latency_corr_ms"]


def _p99(v):
    if not v:
        return None
    v = sorted(v)
    k = (len(v) - 1) * 0.99
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def samples(rows: list, step: str, gap_s: float = SAMPLE_GAP_S) -> list:
    """The measured requests of `step` (warm-up and heavy streams excluded), split into samples by due-time gaps."""
    rs = sorted((r for r in rows if r.get("step") == step and r.get("purpose") != "warmup" and
                 not str(r.get("stream") or "").startswith("heavy") and r.get("t_sched_ns") is not None and
                 r.get("t_start_ns") is not None), key=lambda r: r["t_sched_ns"])
    out = []
    for r in rs:
        if out and r["t_sched_ns"] - out[-1][-1]["t_sched_ns"] < gap_s * 1e9:
            out[-1].append(r)
        else:
            out.append([r])
    return out


def limits_broken(stop_reason) -> tuple:
    """The limits of LIMITS that the step's stop reason (comma-joined, saturation.verdict) names."""
    names = {x.strip() for x in str(stop_reason or "").split(",")}
    return tuple(x for x in LIMITS if x in names)


def first_break(rows: list, slo_ms: float, max_err: float, lateness_ms: float, window_s: float = WINDOW_S,
                limits=LIMITS) -> dict:
    """One sample: the first window that broke one of `limits` -- `slo`: the window's p99 of the latency from the due
    time (as the step reading measures it) is over the target; `errors`: by the window's end the sample's failed
    requests reach max_err times the sample's measured requests -- and whether the client was on schedule in it and
    in the window before."""
    t0 = rows[0]["t_sched_ns"]
    win = {}
    for r in rows:
        win.setdefault(int((r["t_sched_ns"] - t0) / 1e9 // window_s), []).append(r)
    err_limit = max_err * len(rows)
    failed = 0
    prev_lag = None
    for k in range(max(win) + 1):
        w = win.get(k) or []
        if not w:
            continue
        lag = _p99([(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in w])
        ok = [r for r in w if r.get("status") == "ok"]
        lat = [r["latency_corr_ms"] if r.get("latency_corr_ms") is not None else r.get("latency_ms") for r in ok]
        p99 = _p99([x for x in lat if x is not None])
        failed += len(w) - len(ok)
        slo = "slo" in limits and (p99 is None or p99 > slo_ms)
        errs = "errors" in limits and failed > 0 and failed >= err_limit
        if slo or errs:
            on = lag < lateness_ms and (prev_lag is None or prev_lag < lateness_ms)
            return {"window_s": [round(k * window_s, 1), round((k + 1) * window_s, 1)], "requests": len(w),
                    "p99_ms": None if p99 is None else round(p99, 1),
                    "error_rate": round((len(w) - len(ok)) / len(w), 5), "failed_by_end": failed,
                    "error_limit_requests": round(err_limit, 2),
                    "lag_p99_ms": round(lag, 3), "lag_p99_before_ms": None if prev_lag is None else round(prev_lag, 3),
                    "on_schedule": on, "broke": "slo" if slo else "errors"}
        prev_lag = lag
    return {"window_s": None, "on_schedule": False, "broke": None}


def judge(attempt_dir: str, sat: dict, steps: list, slo_ms: float, max_err: float, lateness_ms: float,
          client_cpu_limit: float, rows: list | None = None) -> dict | None:
    """D-107 record for a sweep whose verdict is a client limit at a step above the knee that broke the SLO or the
    error limit (its stop reason), when the system broke that limit first in most samples of that step; else None."""
    stall = sat.get("driver_stall")
    if not (sat.get("label") == CLIENT_LIMIT_LABEL or stall) or not sat.get("step_above") or \
            sat.get("stop_reason") in (None, "", "none"):
        return None
    lim = limits_broken(sat["stop_reason"])       # only a limit the step itself broke can break in a window
    if not lim:
        return None
    recs = [s for s in steps if s.get("step") == sat["step_above"] and not s.get("superseded")]
    if not recs or any((s.get("client_cpu_pct") or 0) >= client_cpu_limit for s in recs):
        return None
    if rows is None:
        rp = os.path.join(attempt_dir or "", "requests.parquet")
        if not os.path.exists(rp):
            return None
        import pyarrow.parquet as pq
        pf = pq.ParquetFile(rp)
        cols = [c for c in COLUMNS if c in pf.schema_arrow.names]
        rows = pf.read(columns=cols).to_pylist()
    ss = samples(rows, sat["step_above"])
    if len(ss) != len(recs):
        return None
    judged = [first_break(s, slo_ms, max_err, lateness_ms, limits=lim) for s in ss]
    if stall:
        # D-108: the system broke the limit, with the client on schedule, before any driver process stalled
        if len(judged) != 1 or not judged[0]["on_schedule"] or any(
                (w.get("start_s") or 0) < judged[0]["window_s"][1] for w in stall.get("windows") or [{}]):
            return None
        return {"rule": RULE, "step": sat["step_above"], "window_s": WINDOW_S, "lateness_ms": lateness_ms,
                "samples": judged, "stall_after_break": True}
    if sum(1 for j in judged if j["on_schedule"]) * 2 <= len(judged):
        return None
    return {"rule": RULE, "step": sat["step_above"], "window_s": WINDOW_S, "lateness_ms": lateness_ms,
            "samples": judged}


def apply(attempt_dir: str, sw: dict, sat: dict, slo_ms: float, max_err: float, lateness_ms: float,
          client_cpu_limit: float, rows: list | None = None) -> dict:
    """The sweep's saturation record with D-107 applied: unchanged unless `judge` finds the system broke first."""
    rec = judge(attempt_dir, sat, sw.get("steps") or [], slo_ms, max_err, lateness_ms, client_cpu_limit, rows)
    if rec is None:
        return sat
    first = next(j for j in rec["samples"] if j["on_schedule"])
    later = "a driver stall that began later (D-108)" if rec.get("stall_after_break") else "the step's later " \
        "client lag"
    return dict(sat, saturated=True, rule=RULE, engine_label=sat["label"], overload_first=rec,
                label="saturated: %s (the system broke the %s at %s-%s s of the step above with the client on "
                      "schedule, lag p99 %.2f ms; %s came from the overload, D-107)" % (
                          sat["stop_reason"], "SLO" if first["broke"] == "slo" else "error limit",
                          first["window_s"][0], first["window_s"][1], first["lag_p99_ms"], later))

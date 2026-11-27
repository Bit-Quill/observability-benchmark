# SPDX-License-Identifier: Apache-2.0
"""Throughput post-plan executors (D-71) and the saturation probe (D-75).

  saturation_probe  SAT-PROBE: one light query per engine, open-loop, the rate doubled every short step until the
                    system (not the client) stops it; reports the limit and the processes each rate needed
  sweep_ingest      TC-CON-05: an M-MIX read sweep under steady ingest at 25/50/75% of the lower TC-ING-01 rate,
                    writing into scratch targets dropped after each level; a step counts only with ingest within 5%
                    and no failed or rejected write
  hold              TC-HOLD-01: the knee of each source sweep held for 20 min in 5-min windows, 10% lower at most
                    twice
  peak              TC-PEAK-01: each source sweep continued above 150% of its capacity estimate in +25% steps until
                    the achieved rate falls under 90% of the offered rate twice in a row, errors pass 1%, p99 passes
                    10x the target, or 4 steps have run

Every step goes through obench.drivers.load._one_step (several driver processes when the rate needs them), and the
conductor adds the saturation evidence afterwards (obench.saturation)."""
from __future__ import annotations

import math

import numpy as np

from .. import backends, saturation, stats
from .load import NeedInput, _knee, _lower_of, _mix, _one_step, _stream, knee_reading, ramp, sweep_core


def _slo(ctx, p, mix):
    m = _mix(ctx, mix)
    return (float((m.get("slo") or {}).get("p99_ms", p.get("slo_p99_ms", 1000))),
            float((m.get("slo") or {}).get("max_error_rate", p.get("max_error_rate", 0.001))), m["weights"])


def _order(steps):
    return [s["step"] for s in sorted((x for x in steps if not x.get("repeat")), key=lambda x: x["offered_rps"])]


def _flat(parts: dict, first_only: bool = False) -> tuple:
    """Top-level step_order and reading for the gates (G-06 judges every step up to each part's reading; for the
    SLO-free peak only the first extended step: the steps after it overload the system by design, and requests
    waiting for a free in-flight slot there are the system's backpressure, part of the reading)."""
    order = []
    for v in parts.values():
        o = v.get("step_order") or _order(v.get("steps") or [])
        best = ((v.get("reading") or {}).get("best") or {}).get("step")
        if first_only:
            order += o[:1]
            continue
        order += o[: o.index(best) + 1] if best in o else o[:1]
    return order, {"best": {"step": order[-1]} if order else None}


# ------------------------------------------------------------------------------------------------ probe
def run_probe(ctx) -> dict:
    p = ctx.params
    qid = (p.get("query") or {}).get(ctx.system) if isinstance(p.get("query"), dict) else p.get("query", "Q7")
    slo, max_err = float(p.get("slo_p99_ms", 1000)), float(p.get("max_error_rate", 0.01))
    be, rc = ctx.backend(), ctx.rctx()
    rate, steps = float(p.get("start_rps", 25)), []
    for k in range(int(p.get("steps", 7))):
        s = _one_step(ctx, be, {qid: 1.0}, rate, p, rc, "probe-%d" % k)
        steps.append(s)
        if s["p99_ms"] > 10 * slo or s["error_rate"] > 0.05 or s["lag_p99_ms"] >= float(p.get("lateness_ms", 5)) * 4:
            break
        rate *= float(p.get("factor", 2.0))
    order = [s["step"] for s in steps]
    rp = ramp(ctx, p, steps, order, lambda r_, name: _one_step(ctx, be, {qid: 1.0}, r_, p, rc, name), slo, max_err,
              prefix="probe-")
    reading = knee_reading(steps, slo, max_err, float(p.get("lateness_ms", 5)))
    return {"status": "ok", "query": qid, "slo_p99_ms": slo, "max_error_rate": max_err, "steps": steps,
            "step_order": order, "reading": reading, "ramp": rp,
            "lateness_limit_ms": float(p.get("lateness_ms", 5)),
            "procs_per_step": {s["step"]: s.get("procs", 1) for s in steps}}


# ------------------------------------------------------------------------------------------------ TC-CON-05
def _scratch_env(env, level):
    from ..env import names
    from ..oslayout import name_of
    nm = names(env)
    e = dict(env)
    tg = dict(env.get("targets") or {})
    scratch = "%s-tp%d" % (nm["os_logs"], level)
    tg.update(os_logs=scratch, os_spans=nm["os_spans"],
              clickhouse_database="%s_tp%d" % (nm["ch_database"], level))
    e["targets"] = tg
    # D-381: a logs layout with its own name (daily, ch-exact, ch-exact-np) gives that name over `targets`, so the
    # scratch name goes into the layout too: the scratch logs keep the layout but never the measured index's name
    if name_of(env):
        e["os_logs_layout"] = dict(env["os_logs_layout"], name=scratch)
    e["stream_load_settings"] = True        # its stream writes the TC-ING-01 request forms (loaders.stream)
    measured, written = nm["os_logs"], names(e)["os_logs"]
    if written == measured:
        raise RuntimeError("D-381: the scratch logs index resolves to the measured index %s" % measured)
    return e


def _drop_scratch(env_scratch, env_measured, system):
    """D-381: drop the scratch logs of a throughput unit, never the measured logs index (refused when the names
    resolve to the same index)."""
    from ..env import names
    measured, scratch = names(env_measured)["os_logs"], names(env_scratch)["os_logs"]
    if scratch == measured:
        raise RuntimeError("D-381: refusing to drop %s, the measured logs index" % measured)
    return backends.make_loader(env_scratch, system).drop(env_scratch, "logs")


def _ingest_in(log, t0, t1):
    w = [x for x in log or [] if t0 <= x[0] <= t1]
    return {"rows": sum(x[1] for x in w), "errors": sum(x[2] for x in w), "rejected": sum(x[3] for x in w),
            "rows_per_s": sum(x[1] for x in w) / max(1e-9, t1 - t0) if w else 0.0}


SENDER_CPU_LIMIT = 70.0
SLOT_WAIT_SHARE = 0.01          # D-111: slot waits are the server's limit when at least this share of batches waited
STALLED = "client: stream sender stalled"


def _sender_down(ist: dict, t0: float, t1: float) -> bool:
    """D-111: whether a stream sender was down (stalled, restarting, or never sending) in [t0, t1]."""
    return any(a <= t1 and b >= t0 for a, b, *_ in (ist or {}).get("senders_down") or [])


def ingest_check(ist: dict, t0: float, t1: float, target: float, tol: float) -> tuple:
    """D-111: the ingest stream's evidence for a measurement made in [t0, t1] under `target` rows/s -> (the window's
    ingest, why the measurement is invalid or None): a sender was down in the window (STALLED), the window's rate is
    off the target by more than `tol`, or writes failed or were rejected in it."""
    w = dict(_ingest_in(ist.get("log"), t0, t1), target_rows_s=target)
    if _sender_down(ist, t0, t1):
        return w, STALLED
    if abs(w["rows_per_s"] - target) > tol * target:
        return w, "ingest %.0f rows/s, target %.0f" % (w["rows_per_s"], target)
    if w["errors"] or w["rejected"]:
        return w, "%d failed and %d rejected writes" % (w["errors"], w["rejected"])
    return w, None


def _stalled(ist: dict) -> bool:
    return bool(ist.get("senders_down") or ist.get("stalls") or
                "stream process ended without stats" in str(ist.get("error") or ""))


def shortfall_cause(ist: dict, invalid: list) -> dict | None:
    """Why a level's ingest missed its target, from the senders' own evidence (D-75): a sender that had to wait for a
    free in-flight slot sent on time but the server answered slower than the target rate (the system's limit, failure
    mode F30, a result); a sender over the CPU limit, or late without waiting for a slot, is the harness's limit.
    D-111: a sender that stalled or ended without stats is the client's limit, and so is a level short of its rate
    while the senders had free slots: a few waits of a few ms in thousands of batches are not the server's limit."""
    if not invalid or not ist or ist.get("synthetic"):
        return None
    ev = {k: ist.get(k) for k in ("procs", "inflight_per_sender", "slot_waits", "slot_wait_ms_max", "late_batches",
                                  "sender_cpu_pct_mean", "batch_ms_p50", "batch_ms_p99", "took_ms_p50", "took_ms_p99",
                                  "build_ms_p99", "errors", "rejected", "batches", "restarts")}
    ev["senders_down"] = len(ist.get("senders_down") or [])
    cpu = ist.get("sender_cpu_pct_mean") or 0.0
    waits = ist.get("slot_waits") or 0
    busy = waits > 0 and waits >= SLOT_WAIT_SHARE * max(1, int(ist.get("batches") or 0))
    sent = ist.get("rows") or 0
    short = bool(ist.get("rows_per_s") and ist.get("seconds") and sent < 0.95 * ist["rows_per_s"] * ist["seconds"])
    if _stalled(ist):
        cause = STALLED
    elif ist.get("errors") or ist.get("rejected"):
        cause = "system: failed or rejected writes"
    elif cpu >= SENDER_CPU_LIMIT:
        cause = "harness: sender CPU %.0f%% >= %.0f%%" % (cpu, SENDER_CPU_LIMIT)
    elif busy:
        cause = "system: every in-flight bulk slot was busy (the server answered slower than the target rate)"
    elif ist.get("late_batches"):
        cause = "harness: senders late without waiting for the server"
    elif short:
        cause = "client: senders under their share with free in-flight slots"
    else:
        cause = "unclassified"
    return {"cause": cause, "by_rule": cause.startswith("system"), "evidence": ev}


def _headroom(ctx, env, rows_s, seconds) -> dict:
    """Free disk of the system vs the bytes a level writes (bytes per row from TC-STO-01, else 500)."""
    sto = ctx.result_of("TC-STO-01", ctx.system) or {}
    bpr = [v.get("bytes_per_row") for v in (sto.get("targets") or {}).values() if v.get("bytes_per_row")]
    need = rows_s * seconds * (max(bpr) if bpr else 500.0)
    free = None
    try:
        if env.get("kind") == "fake":
            free = None
        elif ctx.system == "os":
            from ..backends.ppl import os_http
            code, a = os_http(env).json("GET", "/_cat/allocation?format=json&bytes=b")
            if code == 200:
                free = min(float(x.get("disk.avail") or 0) for x in a if x.get("node") != "UNASSIGNED")
        else:
            from ..backends.chhttp import ChHttp
            h = ChHttp(env)
            vals = []
            for host in h.hosts:
                st, c, *_ = h.post("SELECT min(free_space) FROM system.disks FORMAT TSV", host=host)
                if st == 200:
                    vals.append(float(c.decode().strip() or 0))
            free = min(vals) if vals else None
    except Exception as e:  # noqa: BLE001
        return {"need_bytes": need, "free_bytes": None, "error": str(e)[:200]}
    return {"need_bytes": need, "free_bytes": free, "ok": free is None or free >= 2 * need}


def run_sweep_ingest(ctx) -> dict:
    p = ctx.params
    slo, max_err, weights = _slo(ctx, p, p.get("mix", "M-MIX"))
    ing_low, ing_vals = _lower_of(ctx, p.get("ingest_from", "TC-ING-01"), lambda r: r.get("rows_per_s"),
                                  "the ingest rate of both systems")
    src = ctx.result_of(p.get("capacity_from", "TC-CON-03"), ctx.system)
    knee = _knee(src) if src else None
    if not knee:
        raise NeedInput("TC-CON-05 needs the knee of %s on %s" % (p.get("capacity_from", "TC-CON-03"), ctx.system))
    be, rc = ctx.backend(), ctx.rctx()
    levels, warn = {}, []
    tol = float(p.get("ingest_tolerance", 0.05))
    for lvl in p.get("levels") or [25, 50, 75]:
        rate = ing_low * float(lvl) / 100.0
        env2 = _scratch_env(ctx.env, int(lvl))
        steps_pct = list(p.get("steps_pct") or [10, 25, 40, 55, 70, 85, 100, 120, 150])
        per_step = ctx.scale(p.get("warmup_s", 60)) + ctx.scale(p.get("measure_s", 180))
        dur = ctx.scale(p.get("lead_s", 120)) + per_step * (len(steps_pct) + int(p.get("knee_repeats", 3)) - 1)
        hr = _headroom(ctx, env2, rate, dur)
        while hr.get("ok") is False and len(steps_pct) > 3:
            steps_pct = steps_pct[:-1]
            dur -= per_step
            hr = dict(_headroom(ctx, env2, rate, dur), shortened_to=list(steps_pct))
        loader = backends.make_loader(env2, ctx.system)
        if env2.get("kind") != "fake":
            from ..loaders.ch_insert import ChLoader
            from ..loaders.os_bulk import OsLoader
            (OsLoader().ensure_index(env2, "logs") if ctx.system == "os" else ChLoader(ctx.system).ensure_schema(env2, "logs"))
        stream = _stream(ctx)
        stream.env = env2                   # writes go to the level's scratch targets
        stream.start("logs", rate, ctx.ad)
        ctx.stream_check = getattr(stream, "check", None)    # D-111: a sender stalled twice ends the level
        try:
            ctx.clock.sleep(ctx.scale(p.get("lead_s", 120)))
            q = dict(p, capacity_rps=knee, steps_pct=steps_pct, mix=p.get("mix", "M-MIX"), max_lower_steps=0)
            sw = sweep_core(ctx, be, q, rc, prefix="L%d-" % int(lvl))
        finally:
            ctx.stream_check = None
            ist = stream.stop()
            drop = getattr(loader, "drop", None)
            dropped = None
            if drop and env2.get("kind") != "fake":
                try:
                    dropped = _drop_scratch(env2, ctx.env, ctx.system)
                except Exception as e:  # noqa: BLE001
                    dropped = {"error": str(e)[:200]}
        log = ist.get("log")
        for s in sw["steps"]:
            if log is None or ist.get("synthetic"):
                s["ingest"] = {"synthetic": True}
                continue
            if not (s.get("t0_wall") and s.get("t1_wall")):
                s["invalid"] = "no step window"
                continue
            s["ingest"], why = ingest_check(ist, s["t0_wall"], s["t1_wall"], rate, tol)
            if why:
                s["invalid"] = why
        valid = [s for s in sw["steps"] if not s.get("invalid")]
        sw["reading"] = knee_reading(sw["steps"], slo, max_err, float(p.get("lateness_ms", 5))) if valid else \
            {"max_rate_at_slo": 0.0, "best": None}
        inv = [s["step"] for s in sw["steps"] if s.get("invalid")]
        sw["ingest_shortfall"] = shortfall_cause(ist, inv)
        sw.update(level_pct=lvl, ingest_rows_s=rate, ingest=({k: v for k, v in ist.items() if k != "log"}),
                  scratch=env2["targets"], dropped=dropped, headroom=hr, max_error_rate=max_err,
                  invalid_steps=[s["step"] for s in sw["steps"] if s.get("invalid")])
        if ist.get("error"):
            warn.append("level %s: %s" % (lvl, ist["error"]))
        levels[str(lvl)] = sw
    order, reading = _flat(levels)
    return {"status": "error" if warn else "ok", "error": "; ".join(warn) or None, "mix": p.get("mix", "M-MIX"),
            "slo_p99_ms": slo, "max_error_rate": max_err, "ingest_low_rows_s": ing_low, "ingest_inputs": ing_vals,
            "capacity_rps": knee, "capacity_from": p.get("capacity_from", "TC-CON-03"), "levels": levels,
            "frontier": {lv: v["reading"].get("max_rate_at_slo") for lv, v in levels.items()},
            "step_order": order, "reading": reading, "lateness_limit_ms": float(p.get("lateness_ms", 5))}


# ------------------------------------------------------------------------------------------------ TC-HOLD-01
def _hold_rate(r):
    b = (r.get("reading") or {}).get("best") or {}
    reps = [s["offered_rps"] for s in r.get("steps", []) if s["step"] == b.get("step")]
    return float(np.median(reps)) if reps else None


def _windows(rows, step, t0_ns, win_s, nwin):
    acc = [{"n": 0, "lat": [], "err": 0} for _ in range(nwin)]
    for r in rows:
        if r["step"] != step or r["purpose"] == "warmup" or r["t_sched_ns"] is None:
            continue
        k = int((r["t_sched_ns"] - t0_ns) // int(win_s * 1e9))
        if 0 <= k < nwin:
            acc[k]["n"] += 1
            if r["status"] == "ok":
                acc[k]["lat"].append(r["latency_corr_ms"] if r["latency_corr_ms"] is not None else r["latency_ms"])
            else:
                acc[k]["err"] += 1
    out = []
    for k, a in enumerate(acc):
        s = stats.summary(a["lat"])
        out.append({"window": k, "requests": a["n"], "p99_ms": s.get("p99"), "error_rate": a["err"] / a["n"] if a["n"]
                    else 0.0})
    return out


def run_hold(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    holds, warn = {}, []
    hold_s, win_s = ctx.scale(p.get("hold_s", 1200)), ctx.scale(p.get("window_s", 300))
    nwin = max(1, int(math.ceil(hold_s / win_s)))
    for spec in p.get("of") or ["TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04"]:
        tid, lvl = (spec.split("@") + [None])[:2]
        r = ctx.result_of(tid, ctx.system)
        if r and lvl:
            r = (r.get("levels") or {}).get(lvl.rstrip("%"))
        if not r:
            holds[spec] = {"skipped": "no %s result on %s" % (spec, ctx.system)}
            continue
        mix = r.get("mix") or p.get("mix")
        slo, max_err, weights = _slo(ctx, p, mix)
        kt = r.get("knee_target") or None
        if kt and kt.get("knee_p99_ms"):
            slo = float(kt["knee_p99_ms"])          # D-80: judged against the target its knee was found at
        knee = _hold_rate(r)
        if not knee:
            holds[spec] = {"skipped": "%s has no knee" % spec, "mix": mix, "na": True,   # D-90: nothing to hold
                           "label": "%s: %s has no knee" % (saturation.HOLD_NA, spec)}
            continue
        attempts, sustained = [], None
        rate = knee
        stream = None
        if lvl and r.get("ingest_rows_s"):
            env2 = _scratch_env(ctx.env, int(lvl.rstrip("%")) + 100)
            if env2.get("kind") != "fake":
                from ..loaders.ch_insert import ChLoader
                from ..loaders.os_bulk import OsLoader
                (OsLoader().ensure_index(env2, "logs") if ctx.system == "os" else ChLoader(ctx.system).ensure_schema(env2, "logs"))
            stream = _stream(ctx)
            stream.env = env2
            stream.start("logs", r["ingest_rows_s"], ctx.ad)
            ctx.stream_check = getattr(stream, "check", None)    # D-111
            ctx.clock.sleep(ctx.scale(p.get("lead_s", 120)))
        try:
            for k in range(int(p.get("step_downs", 2)) + 1):
                name = "%s-hold%d" % (spec.replace("@", "-"), k)
                q = dict(p, warmup_s=p.get("warmup_s", 60), measure_s=p.get("hold_s", 1200), _target_ms=slo)
                shift = len(ctx.rq.rows)
                s = _one_step(ctx, be, weights, rate, q, rc, name)
                rows = ctx.rq.rows[shift:]
                t0 = min((x["t_sched_ns"] for x in rows if x["step"] == name and x["purpose"] != "warmup"
                          and x["t_sched_ns"] is not None), default=0)
                s["windows"] = _windows(rows, name, t0, win_s, nwin)
                del rows                  # Not kept alive while the next hold level runs
                s["sustained"] = all(w["requests"] and w["p99_ms"] is not None and w["p99_ms"] <= slo and
                                     w["error_rate"] < max_err for w in s["windows"])
                attempts.append(s)
                if s["sustained"]:
                    sustained = rate
                    break
                rate *= 0.9
        finally:
            ctx.stream_check = None
            ist = stream.stop() if stream else None
            if stream and ctx.env.get("kind") != "fake":
                try:
                    _drop_scratch(stream.env, ctx.env, ctx.system)
                except Exception:  # noqa: BLE001
                    pass
        if ist and ist.get("log"):
            tol = float(p.get("ingest_tolerance", 0.05))
            for s in attempts:
                if s.get("t0_wall"):
                    s["ingest"], why = ingest_check(ist, s["t0_wall"], s["t1_wall"], r["ingest_rows_s"], tol)  # D-111
                    if why:
                        s["sustained"] = False
                        s["invalid"] = why
            ok = [s["offered_rps"] for s in attempts if s.get("sustained")]
            sustained = max(ok) if ok else None
        label = ("max sustained rate %.1f req/s (%.0f%% of the knee)" % (sustained, 100 * sustained / knee)
                 if sustained else "not sustained at >= %.0f%% of the knee" % (100 * 0.9 ** int(p.get("step_downs", 2))))
        if ist and ist.get("error"):
            # D-111: stream_check runs before each level only, so a second stall in the last level is caught here
            warn.append("%s: %s" % (spec, ist["error"]))
        held = next((s["step"] for s in attempts if s.get("sustained")), None)
        holds[spec] = {"mix": mix, "slo_p99_ms": slo, "max_error_rate": max_err, "knee_rps": knee, "steps": attempts,
                       "knee_target": kt,
                       "step_order": [s["step"] for s in attempts], "sustained_rps": sustained, "label": label,
                       "reading": {"best": {"step": held} if held else None, "max_rate_at_slo": sustained or 0.0},
                       "saturation_reading_step": held, "saturation_inherit": r.get("saturation"),
                       "ingest": {k: v for k, v in (ist or {}).items() if k != "log"} or None}
    # A hold steps DOWN in rate, so in time order its first level is its highest. The gates judge each
    # hold's read level and the levels below it by rate, as a sweep's steps are judged up to its knee: a level
    # above the sustained one overloads the system by design, and its errors and queueing are part of the reading
    order, reading = _flat({k: dict(v, step_order=_order(v["steps"])) for k, v in holds.items() if v.get("steps")})
    return {"status": "error" if warn else "ok", "error": "; ".join(warn) or None, "holds": holds,
            "step_order": order, "reading": reading, "lateness_limit_ms": float(p.get("lateness_ms", 5))}


# ------------------------------------------------------------------------------------------------ TC-PEAK-01
def _peak_start(r: dict, p: dict) -> tuple:
    """D-79: the peak starts at the source sweep's first saturated step (the lowest-rate step with a system
    saturation reason), not at a share of the capacity estimate, which can lie far above the system's limit.
    -> (rate, how). Without a saturated step: `from_pct` of the estimate (plan setting; default the highest step)."""
    sr = r.get("search") or {}
    if sr.get("first_saturated_rps"):
        return float(sr["first_saturated_rps"]), "first saturated step %s of the source sweep" % (
            sr.get("first_saturated_step"))
    slo = float(r.get("slo_p99_ms") or p.get("slo_p99_ms", 1000))
    me = float(r.get("max_error_rate") or p.get("max_error_rate", 0.001))
    base = sorted((s for s in r.get("steps") or [] if not s.get("repeat") and not s.get("superseded")),
                  key=lambda s: s.get("offered_rps") or 0)
    from .load import step_saturation
    sat = next((s for s in base if step_saturation(s, slo, me, float(p.get("lateness_ms", 5)))[0]), None)
    if sat is not None:
        return float(sat["offered_rps"]), "first saturated step %s of the source sweep" % sat["step"]
    if p.get("from_pct") and r.get("capacity_rps"):
        return float(r["capacity_rps"]) * float(p["from_pct"]) / 100.0, "%g%% of the capacity estimate" % float(
            p["from_pct"])
    top = base[-1] if base else None
    return float(top["offered_rps"]) if top else float(r["capacity_rps"]), "the highest step (no saturated step)"


def run_peak(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    peaks = {}
    for tid in p.get("of") or ["TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04"]:
        r = ctx.result_of(tid, ctx.system)
        if not r or not r.get("capacity_rps"):
            peaks[tid] = {"skipped": "no %s result with a capacity estimate on %s" % (tid, ctx.system)}
            continue
        slo, max_err, weights = _slo(ctx, p, r.get("mix"))
        start, start_from = _peak_start(r, p)
        est = start                         # the steps below are percent of the start rate
        steps, behind = [], 0
        pct = 100.0 - float(p.get("step_pct", 25))     # the first step runs at the start rate itself
        stop = "4 extra steps"
        from .load import RAMP_FACTOR, RAMP_MAX_S, RAMP_MAX_STEPS
        from .olproc import MAX_PROCS, PER_PROC_RPS
        planned, extra = int(p.get("max_steps", 4)), 0
        rate_cap = float(p.get("ramp_max_rps") or float(p.get("max_procs", MAX_PROCS)) *
                         float(p.get("per_proc_rps", PER_PROC_RPS)))
        t_start = ctx.clock.now_ns()
        rate = est * pct / 100.0
        saturated = False
        lat = float(p.get("lateness_ms", 5))
        k = 0
        while True:
            # D-77: the planned +25% steps, then x1.5 steps until a stop criterion (the system saturated)
            if k < planned:
                pct += float(p.get("step_pct", 25))
                rate, name = est * pct / 100.0, "%s-%g%%" % (tid, pct)
            else:
                if p.get("ramp") is False:
                    stop = "%d steps (ramp off)" % planned
                    break
                if extra >= int(p.get("ramp_max_steps", RAMP_MAX_STEPS)):
                    stop = "step cap (%d extra steps)" % extra
                    break
                if (ctx.clock.now_ns() - t_start) / 1e9 >= float(p.get("ramp_max_s", RAMP_MAX_S)):
                    stop = "time cap"
                    break
                rate = rate * float(p.get("ramp_factor", RAMP_FACTOR))
                if rate > rate_cap:
                    stop = "rate cap (%.0f req/s)" % rate_cap
                    break
                extra += 1
                name = "%s-x%d" % (tid, extra)
            s = _one_step(ctx, be, weights, rate, p, rc, name)
            if k >= planned:
                s["ramp"] = extra
            steps.append(s)
            k += 1
            behind = behind + 1 if s["achieved_rps"] < 0.9 * s["offered_rps"] else 0
            if behind >= 2:
                stop, saturated = "achieved < 90% of offered for 2 steps", True
                break
            if s["error_rate"] > 0.01:
                stop, saturated = "errors > 1%", True
                break
            if s["p99_ms"] > 10 * slo:
                stop, saturated = "p99 > 10x the target", True
                break
            if s.get("inflight_cap_full"):
                stop, saturated = "every in-flight slot taken (backpressure)", True
                break
            if (s.get("lag_p99_ms") or 0) >= lat:
                stop = "client limit (scheduling lag p99 %.1f ms)" % s["lag_p99_ms"]
                break
        pk = max(steps, key=lambda s: s["achieved_rps"])
        src_best = max((s["achieved_rps"] for s in r.get("steps") or []), default=0.0)
        peaks[tid] = {"mix": r.get("mix"), "slo_p99_ms": 10 * slo, "max_error_rate": 0.01,
                      "capacity_rps": float(r["capacity_rps"]), "start_rps": start, "start_from": start_from,
                      "knee_target": r.get("knee_target"),
                      "counts": "OK responses only (achieved_rps = OK responses / measure window)",
                      "steps": steps, "step_order": [s["step"] for s in steps], "stop": stop,
                      "ramp": {"extra_steps": [{"step": x["step"], "offered_rps": x["offered_rps"]} for x in steps
                                               if x.get("ramp")], "stop": "saturated" if saturated else stop,
                               "reasons": [stop] if saturated else []},
                      "peak": {"step": pk["step"], "achieved_rps": pk["achieved_rps"], "p99_ms": pk["p99_ms"],
                               "error_rate": pk["error_rate"]},
                      "peak_incl_sweep_rps": max(src_best, pk["achieved_rps"]),
                      "reading": {"best": {"step": pk["step"]}, "max_rate_at_slo": pk["achieved_rps"]},
                      "saturation_reading_step": pk["step"]}
    # G-06 judges a peak's first extended step only while it still meets the mix's own SLO: past that the system
    # is overloaded and requests wait for an in-flight slot, which is the reading itself (test-plan section 9)
    order, reading = _flat({k: v for k, v in peaks.items() if v.get("steps") and v["steps"][0]["p99_ms"] <=
                            v["slo_p99_ms"] / 10}, first_only=True)
    return {"status": "ok", "peaks": peaks, "step_order": order, "reading": reading,
            "lateness_limit_ms": float(p.get("lateness_ms", 5))}



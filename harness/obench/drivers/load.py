# SPDX-License-Identifier: Apache-2.0
"""Open-loop executors: TC-CON-01..04 rate sweeps, TC-MIX-01 queries under ingest, TC-FRS-01 freshness, TC-DSH-01
dashboards, TC-ALR-01 alert rules, TC-ISO-01 heavy-query isolation, TC-SOAK-01 soak."""
from __future__ import annotations

import math
import random

import numpy as np

from .. import backends, render, stats
from ..render import parse_duration
from .common import ClosedStream, Item, open_loop_lit, poisson_items, run_open_loop, step_stats, ublock, weighted_hot_median_s


class NeedInput(RuntimeError):
    pass


def _mix(ctx, name):
    try:
        return ctx.cat.mixes[name]
    except KeyError:
        raise NeedInput("mix %s is not in mixes.yaml" % name) from None


def _rows(ctx):
    return ctx.rq.rows


def _capacity(ctx, p, weights):
    if p.get("capacity_rps"):
        return float(p["capacity_rps"]), "plan capacity_rps"
    cap = p.get("capacity") or {}
    src = cap.get("from", "TC-SER-01")
    ser = p.get("_serial_result") or ctx.result_of(src, ctx.system)
    if p.get("_serial_result"):
        src = "the serial pass of this unit"
    m = weighted_hot_median_s(ser, weights)
    if not m:
        raise NeedInput("no capacity estimate: %s of round %d on %s has no medians for the mix (run it first or set "
                        "capacity_rps)" % (src, ctx.round, ctx.system))
    w = float(cap.get("workers", 64))
    return w / m, "%s: %g workers / weighted hot median %.1f ms" % (src, w, m * 1000)


def slot_stats(info: dict) -> dict:
    """In-flight cap evidence of one step (D-76): whether the cap was full (in any driver process), and the wait
    for a free slot after each request's own timer woke (p50/p95/p99 over all requests, and the share that waited).
    A full cap with slot waits is the system pushing back: answers are slow, so every slot is taken."""
    cap, mx = info.get("inflight_cap"), info.get("max_inflight") or 0
    full = bool(info["procs_at_cap"]) if "procs_at_cap" in info else bool(cap) and mx >= cap
    out = {"inflight_cap_full": full}
    w = info.get("slot_wait_ms")
    if w:
        out.update(slot_wait_p50_ms=float(np.percentile(w, 50)), slot_wait_p95_ms=float(np.percentile(w, 95)),
                   slot_wait_p99_ms=float(np.percentile(w, 99)),
                   slot_waited_pct=100.0 * sum(1 for x in w if x > 0) / len(w))
    return out


def inflight_cap(rate: float, p: dict) -> dict:
    """D-96: the in-flight cap of one open-loop step: at least ceil(rate x the highest p99 target the step brackets)
    (`inflight_target_ms`, else the step's own target), never below the plan's `workers`. The ceiling is what the
    driver processes can carry within G-06: `per_proc_inflight` (measured, obench.experiments.inflight) x the most
    processes the stack runs (`max_procs`). A step that needs more is run at the ceiling and marked tool-limited
    (the D-93 rule then reads a knee or saturation it would set as a lower bound)."""
    from .olproc import MAX_PROCS
    floor = int(p.get("workers", 256))
    tgt = p.get("inflight_target_ms") or p.get("_cap_target_ms") or p.get("_target_ms")
    need = int(math.ceil(float(rate) * float(tgt) / 1000.0)) if tgt else floor
    cap = max(floor, need)
    ppi = p.get("per_proc_inflight")
    ceiling = int(float(ppi) * int(p.get("max_procs", MAX_PROCS))) if ppi else None
    limited = bool(ceiling) and need > ceiling
    if limited:
        cap = max(floor, ceiling)
    return {"inflight_cap_planned": cap, "inflight_cap_required": need, "inflight_target_ms": tgt,
            "inflight_ceiling": ceiling, "tool_limited": limited}


DRAIN_MAX_S = 300.0
DRAIN_POLL_S = 2.0


def drain_wait(ctx, be, p, prev_prefix: str | None) -> dict:
    """D-97: before an open-loop step, wait until the system runs no query of the previous step, at most
    `drain_max_s` (300 s). The backend reports what still runs (`running(prefix)`: ClickHouse `system.processes`
    on every node, filtered to the unit's own query ids; OS-OPT `_tasks` filtered by the requests' `X-Opaque-Id`,
    falling back to the search and SQL/PPL thread pools' active counts against their idle baseline). -> record
    {drain_s, drain_capped, drain_signal}; nothing when the backend has no such signal or the step is the first."""
    if not prev_prefix or p.get("drain") is False:
        return {}
    fn = getattr(be, "running", None)
    if fn is None:
        return {"drain_s": 0.0, "drain_capped": False, "drain_signal": "none (backend has no running-query signal)"}
    cap = float(p.get("drain_max_s", DRAIN_MAX_S))
    t0 = ctx.clock.now_ns()
    signal = None
    while True:
        try:
            n, signal = fn(prev_prefix)
        except Exception as e:  # noqa: BLE001  a failed probe never blocks the run; it is recorded
            return {"drain_s": round((ctx.clock.now_ns() - t0) / 1e9, 2), "drain_capped": False,
                    "drain_signal": "probe failed: %s" % str(e)[:200]}
        waited = (ctx.clock.now_ns() - t0) / 1e9
        if not n:
            return {"drain_s": round(waited, 2), "drain_capped": False, "drain_signal": signal}
        if waited >= cap:
            return {"drain_s": round(waited, 2), "drain_capped": True, "drain_signal": signal, "drain_left": n}
        ctx.clock.sleep(min(DRAIN_POLL_S, cap - waited))


def _one_step(ctx, be, weights, rate, p, rc, step, seed_salt=""):
    from .. import memtrim
    from .olproc import procs_for, run_open_loop_mp
    memtrim.release()             # The previous step's records are gone before this one is merged
    chk = getattr(ctx, "stream_check", None)
    if chk is not None:
        chk()                     # D-111: a level whose ingest sender stalled twice ends here, not hours later
    warm, meas = ctx.scale(p.get("warmup_s", 60)), ctx.scale(p.get("measure_s", 180))
    # D-97: no query of an earlier step of this round may still run on the system (the harness's query ids start
    # with the unit name, r<round>-<test>-<system>)
    drain = drain_wait(ctx, be, p, "r%d-" % int(getattr(ctx, "round", 0) or 0))
    items = poisson_items(ctx, weights, rate, meas, warm, rc, step, ctx.seed("arrivals", step, seed_salt))
    shift = len(ctx.rq.rows)
    cap = inflight_cap(rate, p)
    n = procs_for(rate, p, cap["inflight_cap_planned"])
    live = getattr(ctx, "live", None)
    if live is not None and hasattr(live, "step_begin"):
        live.step_begin(step, rate, p.get("_target_ms"))
    info = run_open_loop_mp(ctx, be, items, float(p.get("timeout_s", 30)), cap["inflight_cap_planned"], warm + meas, n)
    rows = ctx.rq.rows[shift:]
    s = step_stats(rows, step, meas)
    meas_rows = [r for r in rows if r["step"] == step and r["purpose"] != "warmup" and r["t_sched_ns"] is not None]
    lag = [(r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in meas_rows]
    off = ctx.clock.now_ns() / 1e9 - ctx.clock.wall_s()           # monotonic -> wall seconds
    # lag_p99_ms: the client's own scheduling lag (timer wake-up minus send time); queue_lag_p99_ms adds the wait
    # for a free in-flight slot, which grows when the system answers slowly (backpressure, not a client limit)
    sl = info.get("sched_lag_ms")
    s.update(offered_rps=rate, max_inflight=info["max_inflight"], inflight_cap=info.get("inflight_cap"),
             procs=info.get("procs", 1), clients=info.get("clients"),
             lag_p99_ms=float(np.percentile(sl, 99)) if sl else (float(np.percentile(lag, 99)) if lag else 0.0),
             warmup_lag_p99_ms=(float(np.percentile(info["sched_lag_warmup_ms"], 99))
                                if info.get("sched_lag_warmup_ms") else None),
             queue_lag_p99_ms=float(np.percentile(lag, 99)) if lag else 0.0,
             **slot_stats(info),
             t0_wall=(min(r["t_sched_ns"] for r in meas_rows) / 1e9 - off) if meas_rows else None,
             t1_wall=(max(r["t_end_ns"] for r in meas_rows) / 1e9 - off) if meas_rows else None,
             **cap, **drain)
    # D-108: a stall of one driver process (its timers stopped while the others kept sending), from the step's own
    # records; such a step is not measured and is never read as a client limit or as saturated (obench.saturation)
    from .. import driver_pause
    chk, stall = driver_pause.step_stall(rows, s)
    s["stall_check"] = chk
    if stall:
        s["driver_stall"] = stall
    if live is not None and hasattr(live, "step_end"):
        live.step_end(s)
    return s


# ------------------------------------------------------------------------------------------------ D-77 ramp
RAMP_FACTOR = 1.5
RAMP_MAX_STEPS = 12
RAMP_MAX_S = 5400.0


def step_saturation(s: dict, slo_ms: float, max_err: float, lateness_ms: float) -> tuple:
    """(system reasons, client limit) of one step, from what the step itself measured: the SLO broken, the error
    limit reached, under 90% of the offered rate achieved, or every in-flight slot taken (backpressure, D-76). The
    client is the limit when its own scheduling lag p99 reaches the lateness limit while slots were free. Node CPU,
    thread pool and disk come from the unit's telemetry afterwards (obench.saturation)."""
    why = []
    p99 = s.get("p99_ms")
    if p99 is None or (isinstance(p99, float) and p99 != p99) or p99 > slo_ms:
        why.append("slo")
    if (s.get("error_rate") or 0) >= max_err:
        why.append("errors")
    if s.get("offered_rps") and (s.get("achieved_rps") or 0) < 0.9 * s["offered_rps"]:
        why.append("throughput")
    cap = bool(s.get("inflight_cap_full"))
    if cap:
        why.append("backpressure")
    client = (s.get("lag_p99_ms") or 0) >= lateness_ms and not cap
    return why, client


def ramp(ctx, p, steps: list, order: list, run_step, slo_ms: float, max_err: float, prefix: str = "",
         rec: dict | None = None) -> dict:
    """D-77 open-ended ramp: while the highest step is not saturated, add a step at RAMP_FACTOR x its rate (same
    warm-up and measure window) until the system saturates. Stops without saturation when the client is the limit,
    after `ramp_max_steps` extra steps or `ramp_max_s` seconds, or at the rate the stack's driver processes can
    offer (`max_procs` x `per_proc_rps`). `run_step(rate, name)` runs one step and returns its record. `rec`
    continues the sweep's earlier ramp record in place, its steps and time counted against the same caps."""
    from .olproc import MAX_PROCS, PER_PROC_RPS
    lat = float(p.get("lateness_ms", 5))
    factor = float(p.get("ramp_factor", RAMP_FACTOR))
    max_steps = int(p.get("ramp_max_steps", RAMP_MAX_STEPS))
    max_s = float(p.get("ramp_max_s", RAMP_MAX_S))
    rate_cap = float(p.get("ramp_max_rps") or (float(p.get("max_procs", MAX_PROCS)) *
                                                float(p.get("per_proc_rps", PER_PROC_RPS))))
    if rec is None:
        rec = {"extra_steps": [], "factor": factor, "max_steps": max_steps, "max_s": max_s, "max_rps": rate_cap}
    for k in ("stop", "at", "lag_p99_ms", "saturated_at", "reasons"):
        rec.pop(k, None)
    rec.setdefault("extra_steps", [])
    if p.get("ramp") is False:
        rec["stop"] = "ramp off"
        return rec
    done_s = float(rec.get("extra_s") or 0.0)
    t0 = ctx.clock.now_ns()
    while True:
        top = max((x for x in steps if not x.get("repeat") and not x.get("invalid") and not x.get("superseded")),
                  key=lambda x: x.get("offered_rps") or 0, default=None)
        if top is None:
            rec["stop"] = "no step"
            break
        why, client = step_saturation(top, slo_ms, max_err, lat)
        if why:
            rec.update(stop="saturated", saturated_at=top["step"], reasons=why)
            break
        if client:
            rec.update(stop="client limit", at=top["step"], lag_p99_ms=top.get("lag_p99_ms"))
            break
        if len(rec["extra_steps"]) >= max_steps:
            rec["stop"] = "step cap (%d extra steps)" % max_steps
            break
        if done_s + (ctx.clock.now_ns() - t0) / 1e9 >= max_s:
            rec["stop"] = "time cap (%.0f s)" % max_s
            break
        rate = float(top["offered_rps"]) * factor
        if rate > rate_cap:
            rec["stop"] = "rate cap (%.0f req/s from %s driver processes)" % (rate_cap, p.get("max_procs", MAX_PROCS))
            break
        name = "%sx%d" % (prefix, len(rec["extra_steps"]) + 1)
        s = run_step(rate, name)
        s["ramp"] = len(rec["extra_steps"]) + 1
        steps.append(s)
        order.append(name)
        rec["extra_steps"].append({"step": name, "offered_rps": rate})
    rec["extra_s"] = round(done_s + (ctx.clock.now_ns() - t0) / 1e9, 1)
    return rec


def knee_reading(steps: list, slo_ms: float, max_err: float, lateness_ms: float = 5.0) -> dict:
    """D-77 knee: the best step meeting the SLO below the lowest step at which the system saturated (that step
    included when it is the SLO or error limit itself, which sweep_reading excludes anyway). Steps marked invalid
    (TC-CON-05 ingest off target) and first attempts replaced by their rerun (D-108, `superseded`) are left out."""
    ok = [x for x in steps if not x.get("invalid") and not x.get("superseded")]
    base = sorted((x for x in ok if not x.get("repeat")), key=lambda x: x.get("offered_rps") or 0)
    limit = next((x for x in base if step_saturation(x, slo_ms, max_err, lateness_ms)[0]), None)
    if limit is not None:
        names = {x["step"] for x in base if (x.get("offered_rps") or 0) < (limit.get("offered_rps") or 0)}
        r = stats.sweep_reading([x for x in ok if x["step"] in names] or [], slo_ms, max_err) if names else \
            {"max_rate_at_slo": 0.0, "best": None, "first_failing_step": limit["step"]}
        r["saturating_step"] = limit["step"]
        return r
    return stats.sweep_reading(ok, slo_ms, max_err)


# ------------------------------------------------------------------------------------------------ D-79 knee search
DEFAULT_STEPS_PCT = [10, 25, 40, 55, 70, 85, 100, 120, 150]
DOWN_FACTOR = 0.5            # a step down halves the rate
DOWN_MAX_STEPS = 6           # FAIL after this many steps down without a step that meets every limit
DOWN_MIN_RPS = 1.0           # ... or when the next step down would offer less than this
CLIMB_STOP_SATURATED = 2     # the climb stops after this many saturated steps in a row
BISECT_WITHIN = 0.10         # bisection ends when the last good and first bad rates are within 10%
BISECT_MAX_STEPS = 3


def _fmt_pct(pct: float) -> str:
    return ("%d" % pct) if float(pct).is_integer() else ("%.3g" % pct)


def knee_search(ctx, p, run_step, est: float, slo_ms: float, max_err: float, prefix: str = "") -> tuple:
    """D-79 two-sided knee search over a sweep's planned steps (percent of the capacity estimate `est`).
    A step is good when it shows no system saturation reason (step_saturation: SLO, errors, throughput,
    backpressure); otherwise it is saturated.
    1. Climb the planned steps in rate order. When the lowest planned step is saturated, stop at once (it is the
       first saturated step); else stop after `stop_after_saturated` saturated steps in a row.
    2. Down: when no step is good, halve the rate until a step is good. FAIL after `max_lower_steps` steps down, or
       when the next step would offer under `min_rate_rps` (0 steps down: no step down and no FAIL; plans that are not
       scored, quick and smoke, set `fail_without_knee: false` and keep the unit without a knee).
    3. No saturated step after the climb: the D-77 ramp (x1.5 steps) continues until the system saturates.
    4. Bisect (geometric) between the last good step and the first saturated step above it, until the two rates are
       within `bisect_within` or after `refine_steps` bisection steps.
    -> (steps, order, ramp record, search record). search["fail"] is set when no knee was found."""
    lat = float(p.get("lateness_ms", 5))
    pcts = sorted(float(x) for x in (p.get("steps_pct") or DEFAULT_STEPS_PCT))
    max_down = int(p.get("max_lower_steps", DOWN_MAX_STEPS))
    min_rps = float(p.get("min_rate_rps", DOWN_MIN_RPS))
    n_stop = int(p.get("stop_after_saturated", CLIMB_STOP_SATURATED))
    within = float(p.get("bisect_within", BISECT_WITHIN))
    max_bis = int(p.get("refine_steps", BISECT_MAX_STEPS))
    steps, order = [], []
    rec = {"capacity_rps": est, "climb": [], "down": [], "bisect": [], "climb_stop": None, "down_stop": None,
           "bisect_stop": None, "fail": None}

    def bad(s):
        return step_saturation(s, slo_ms, max_err, lat)[0]

    def run(pct, kind):
        name = "%s%s%%" % (prefix, _fmt_pct(pct))
        s = run_step(est * pct / 100.0, name)
        s.update(search=kind, pct_of_estimate=pct)
        steps.append(s)
        order.append(name)
        rec[kind].append(name)
        return s

    def base():
        return sorted((x for x in steps if not x.get("repeat")), key=lambda x: x.get("offered_rps") or 0)

    # 1. climb
    run_of_bad = 0
    for i, pct in enumerate(pcts):
        why = bad(run(pct, "climb"))
        run_of_bad = run_of_bad + 1 if why else 0
        if why and i == 0:
            rec["climb_stop"] = "the lowest planned step is saturated (%s)" % ",".join(why)
            break
        if run_of_bad >= n_stop:
            rec["climb_stop"] = "%d saturated steps in a row" % run_of_bad
            break
    else:
        rec["climb_stop"] = "every planned step ran"

    # 2. down
    if not any(not bad(x) for x in steps):
        pct = pcts[0]
        while True:
            if max_down <= 0:
                rec["down_stop"] = "steps down off"
                break
            if len(rec["down"]) >= max_down:
                rec["down_stop"] = "no step met every limit after %d steps down (lowest %.2f req/s)" % (
                    len(rec["down"]), est * pct / 100.0)
                break
            if est * pct * DOWN_FACTOR / 100.0 < min_rps:
                rec["down_stop"] = ("no step met every limit down to %.2f req/s (the next step down would offer "
                                    "under %g req/s)" % (est * pct / 100.0, min_rps))
                break
            pct *= DOWN_FACTOR
            if not bad(run(pct, "down")):
                rec["down_stop"] = "good step found"
                break
        if rec["down_stop"].startswith("no step met") and p.get("fail_without_knee", True):
            rec["fail"] = rec["down_stop"]

    # 3. ramp up while nothing saturated (D-77)
    first_bad = next((x for x in base() if bad(x)), None)
    if first_bad is None:
        rp = ramp(ctx, p, steps, order, run_step, slo_ms, max_err, prefix=prefix)
        first_bad = next((x for x in base() if bad(x)), None)
    else:
        rp = {"extra_steps": [], "stop": "saturated", "saturated_at": first_bad["step"], "reasons": bad(first_bad),
              "by": "knee search (D-79)"}

    # 4. bisect between the last good step and the first saturated step above it
    if first_bad is not None and not rec["fail"]:
        good = [x for x in base() if not bad(x) and (x.get("offered_rps") or 0) < first_bad["offered_rps"]]
        if good:
            lo, hi = float(good[-1]["offered_rps"]), float(first_bad["offered_rps"])
            while True:
                if hi <= lo * (1.0 + within):
                    rec["bisect_stop"] = "within %g%%" % (100 * within)
                    break
                if len(rec["bisect"]) >= max_bis:
                    rec["bisect_stop"] = "%d bisection steps" % len(rec["bisect"])
                    break
                mid = (lo * hi) ** 0.5
                if bad(run(100.0 * mid / est, "bisect")):
                    hi = mid
                else:
                    lo = mid
            rec.update(last_good_rps=lo, first_bad_rps=hi)
    first_sat = next((x for x in base() if bad(x)), None)
    rec["first_saturated_step"] = first_sat["step"] if first_sat else None
    rec["first_saturated_rps"] = first_sat["offered_rps"] if first_sat else None
    if first_sat is not None and rp.get("stop") == "saturated":
        rp.update(saturated_at=first_sat["step"], reasons=bad(first_sat))
    order.sort(key=lambda n: next((x["offered_rps"] for x in steps if x["step"] == n), 0))
    return steps, order, rp, rec


# ------------------------------------------------------------------------------------------------ D-95 brackets
BRACKET_MAX_CLIMB = 8        # extra x1.5 steps above the scored knee while no step has failed the highest target
BRACKET_MAX_DOWN = 3         # steps down (halving) for a target below the scored one that no step met


def bracket_search(ctx, p, run_step, est: float, steps: list, order: list, targets: list, max_err: float,
                   prefix: str = "") -> dict:
    """D-95: after the scored search, resolve the knee at every other p99 target in `bracket_targets_ms` to the same
    step resolution as the scored one. 1. Climb x1.5 above the highest step until a step fails the highest target
    (or the caps: `bracket_max_steps`, the D-77 ramp time and rate caps). 2. Per target: when no step met it, halve
    the rate down to `bracket_max_lower_steps` times; then bisect between its last good step and its first failing
    step above, until within `bisect_within` or after `refine_steps` steps. A step is good at a target when it shows
    no saturation reason judged against that target (step_saturation). Steps run here carry search "bracket" and the
    target they were run for; the report reads every target's knee from all the steps (obench.stats).
    -> {"targets": {ms: {last_good_rps, first_bad_rps, stop, steps}}, "climb": [...], "climb_stop": ...}"""
    from .olproc import MAX_PROCS, PER_PROC_RPS
    lat = float(p.get("lateness_ms", 5))
    factor = float(p.get("ramp_factor", RAMP_FACTOR))
    max_climb = int(p.get("bracket_max_steps", BRACKET_MAX_CLIMB))
    max_down = int(p.get("bracket_max_lower_steps", BRACKET_MAX_DOWN))
    within = float(p.get("bisect_within", BISECT_WITHIN))
    max_bis = int(p.get("refine_steps", BISECT_MAX_STEPS))
    min_rps = float(p.get("min_rate_rps", DOWN_MIN_RPS))
    max_s = float(p.get("ramp_max_s", RAMP_MAX_S))
    rate_cap = float(p.get("ramp_max_rps") or (float(p.get("max_procs", MAX_PROCS)) *
                                                float(p.get("per_proc_rps", PER_PROC_RPS))))
    rec = {"targets": {}, "climb": [], "climb_stop": None}
    n = [0]

    def run(rate, kind, tgt):
        n[0] += 1
        name = "%sb%d" % (prefix, n[0])
        s = run_step(rate, name)
        s.update(search="bracket", bracket_kind=kind, bracket_target_ms=tgt, pct_of_estimate=100.0 * rate / est)
        steps.append(s)
        order.append(name)
        return s

    def base():
        return sorted((x for x in steps if not x.get("repeat") and not x.get("invalid")),
                      key=lambda x: x.get("offered_rps") or 0)

    def bad(s, t):
        return step_saturation(s, t, max_err, lat)[0]

    top_t = max(targets)
    t0 = ctx.clock.now_ns()
    while True:
        b = base()
        if not b:
            rec["climb_stop"] = "no step"
            break
        if any(bad(x, top_t) for x in b):
            rec["climb_stop"] = "a step fails %.0f ms" % top_t
            break
        if len(rec["climb"]) >= max_climb:
            rec["climb_stop"] = "step cap (%d extra steps)" % max_climb
            break
        if (ctx.clock.now_ns() - t0) / 1e9 >= max_s:
            rec["climb_stop"] = "time cap (%.0f s)" % max_s
            break
        rate = float(b[-1]["offered_rps"]) * factor
        if rate > rate_cap:
            rec["climb_stop"] = "rate cap (%.0f req/s)" % rate_cap
            break
        rec["climb"].append(run(rate, "climb", top_t)["step"])
    for t in sorted(targets):
        tr = {"steps": [], "stop": None}
        if not any(not bad(x, t) for x in base()):          # nothing met this target: step down
            lo = float(base()[0]["offered_rps"]) if base() else 0.0
            k = 0
            while k < max_down and lo * DOWN_FACTOR >= min_rps:
                lo *= DOWN_FACTOR
                k += 1
                s = run(lo, "down", t)
                tr["steps"].append(s["step"])
                if not bad(s, t):
                    break
        b = base()
        first_bad = next((x for x in b if bad(x, t)), None)
        good = [x for x in b if not bad(x, t) and (first_bad is None or x["offered_rps"] < first_bad["offered_rps"])]
        if not good:
            tr["stop"] = "no step met the target"
        elif first_bad is None:
            tr["stop"] = "every step met the target (lower bound)"
        else:
            lo, hi = float(good[-1]["offered_rps"]), float(first_bad["offered_rps"])
            k = 0
            while hi > lo * (1.0 + within) and k < max_bis:
                mid = (lo * hi) ** 0.5
                s = run(mid, "bisect", t)
                tr["steps"].append(s["step"])
                k += 1
                if bad(s, t):
                    hi = mid
                else:
                    lo = mid
            tr["stop"] = "within %g%%" % (100 * within) if hi <= lo * (1.0 + within) else "%d bisection steps" % k
        b = base()
        first_bad = next((x for x in b if bad(x, t)), None)
        good = [x for x in b if not bad(x, t) and (first_bad is None or x["offered_rps"] < first_bad["offered_rps"])]
        tr.update(last_good_rps=good[-1]["offered_rps"] if good else None,
                  first_bad_rps=first_bad["offered_rps"] if first_bad else None)
        rec["targets"][str(int(t))] = tr
    order.sort(key=lambda nm: next((x["offered_rps"] for x in steps if x["step"] == nm), 0))
    rec["extra_s"] = round((ctx.clock.now_ns() - t0) / 1e9, 1)
    return rec


# ------------------------------------------------------------------------------------------------ D-108 rerun
RERUN_SUFFIX = "-rerun"


def rerun_reason(steps: list, reading_step: str | None, slo_ms: float, max_err: float, lateness_ms: float,
                 rows_for=None) -> tuple:
    """D-108: why the step above the reading needs its one rerun, from what the steps measured -> (reason or None,
    the saturation verdict judged now). A rerun is due when that step reads as a client limit (D-77, the lag p99 over
    the lateness limit with a free in-flight slot) that D-107 does not explain as the system breaking a limit first,
    or as not measured because a driver process stalled. Client CPU comes from the unit's telemetry after the unit,
    so a client that is the limit by its CPU alone is not rerun. rows_for(step) gives the step's request records
    (None: D-107 is not judged)."""
    from .. import driver_pause, overload_first, saturation
    sat = saturation.verdict(steps, reading_step, slo_ms, max_err, lateness_ms)
    above = sat.get("step_above")
    label = str(sat.get("label") or "")
    stall = label.startswith(driver_pause.STALL_LABEL)
    if not above or sat.get("saturated") or not (stall or label == saturation.CLIENT_LIMIT_LABEL):
        return None, sat
    rows = rows_for(above) if rows_for else None
    if rows:
        sat2 = overload_first.apply(None, {"steps": steps}, sat, slo_ms, max_err, lateness_ms,
                                    saturation.CLIENT_CPU_LIMIT, rows)
        if sat2.get("saturated"):
            return None, sat2
    if stall:
        return "driver stall (%s)" % driver_pause.describe(sat.get("driver_stall") or {}), sat
    return "client limit (scheduling lag p99 %.1f ms over the %.0f ms limit)" % (
        sat.get("step_above_lag_p99_ms") or 0.0, lateness_ms), sat


def rerun_above(ctx, p, steps: list, order: list, run_step, slo_ms: float, max_err: float, rows_for=None,
                repeat_step=None, ramp_rec: dict | None = None, prefix: str = "") -> list:
    """D-108: the step above the reading decides whether the system saturated (D-77). When it reads as a client limit
    or as not measured because of a driver stall (rerun_reason), it runs once more, at once, at the same offered rate
    and with the same warm-up and measure window, as `<step>-rerun`; the verdict comes from the rerun. The first
    attempt stays in the steps (attempt 1, `superseded`, `rerun_by`, the reason), the rerun carries attempt 2,
    `rerun_of` and the reason; every reading and verdict skips the superseded attempt. At most one rerun per step: a
    rerun that again reads as a client limit or a stall fails the unit as before, with both attempts kept. When the
    rerun meets the target and becomes the knee, it gets the knee repeats (D-77) and the new step above is judged
    the same way; with no step above it, the sweep's ramp `ramp_rec` goes on above it within the same caps, and a
    knee the ramp then reaches gets the repeats too (D-77). `p["step_rerun"] = False` turns the rule off. -> the
    rerun records (also the time each took)."""
    lat = float(p.get("lateness_ms", 5))
    out = []
    if p.get("step_rerun") is False:
        return out
    reps = int(p.get("knee_repeats", 3))
    rounds, resumed = 0, set()
    while rounds < 2 * len(steps) + 2:           # a resumed ramp adds steps, so the bound is read every round
        rounds += 1
        reading = knee_reading(steps, slo_ms, max_err, lat)
        best = (reading.get("best") or {}).get("step")
        if best and (best.endswith(RERUN_SUFFIX) or best in resumed) and repeat_step is not None and reps > 1:
            have = sum(1 for s in steps if s["step"] == best)
            if have < reps:
                rate = next(s["offered_rps"] for s in steps if s["step"] == best)
                t0 = ctx.clock.now_ns()
                for k in range(have, reps):
                    s = repeat_step(rate, best, k)
                    s["repeat"] = k
                    steps.append(s)
                rec = next((r for r in out if r["rerun_step"] == best), None)
                if rec is not None:
                    rec.update(repeats_added=reps - have,
                               repeats_extra_s=round((ctx.clock.now_ns() - t0) / 1e9, 1))
                elif ramp_rec is not None:
                    ramp_rec["repeats_extra_s"] = round((ramp_rec.get("repeats_extra_s") or 0.0) +
                                                        (ctx.clock.now_ns() - t0) / 1e9, 1)
                continue
        why, sat = rerun_reason(steps, best, slo_ms, max_err, lat, rows_for)
        above = sat.get("step_above")
        if above is None and best and best.endswith(RERUN_SUFFIX) and not sat.get("saturated") and \
                ramp_rec is not None:
            # D-77 ramps while the highest step is not saturated; the rerun is now that step
            n = len(ramp_rec.get("extra_steps") or [])
            ramp_rec.setdefault("resumed_after", []).append(best)
            ramp(ctx, p, steps, order, run_step, slo_ms, max_err, prefix=prefix, rec=ramp_rec)
            if len(ramp_rec["extra_steps"]) == n:
                break
            resumed.update(x["step"] for x in ramp_rec["extra_steps"][n:])
            continue
        if not why or above.endswith(RERUN_SUFFIX) or any(s.get("rerun_by") for s in steps if s["step"] == above):
            break
        first = [s for s in steps if s["step"] == above and not s.get("superseded")]
        rate = float(first[0]["offered_rps"])
        name = above + RERUN_SUFFIX
        t0 = ctx.clock.now_ns()
        s2 = run_step(rate, name)
        extra = round((ctx.clock.now_ns() - t0) / 1e9, 1)
        for k in ("search", "pct_of_estimate", "bracket_kind", "bracket_target_ms", "ramp"):
            if first[0].get(k) is not None and k not in s2:
                s2[k] = first[0][k]
        s2.update(attempt=2, rerun_of=above, rerun_reason=why, rerun_extra_s=extra)
        for s in first:
            s.update(attempt=1, superseded=True, rerun_by=name, rerun_reason=why)
        steps.append(s2)
        order.insert(order.index(above) + 1 if above in order else len(order), name)
        out.append({"rule": "D-108", "step": above, "rerun_step": name, "offered_rps": rate, "reason": why,
                    "attempt1_label": sat.get("label"), "extra_s": extra})
    return out


def knee_target(p: dict, mix: str, mix_slo_ms: float) -> tuple:
    """D-80: the p99 target the knee is searched against. `knee_p99_ms` (a test parameter, set only on TC-CON-04 of
    the M-core plan; D-84: TC-CON-03S, the secondary M-MIX sweep) replaces the mix's own target for the knee, the
    saturation verdict and the tests that take the knee (TC-HOLD-01, TC-PEAK-01's start); it applies only to the mixes
    in `knee_target_mixes` (default M-Q). The mix's own target stays as a secondary reading. `knee_rule` names the
    decision (default D-80), `knee_role` and `secondary_of` mark a secondary target. -> (target_ms, record or None)."""
    v = p.get("knee_p99_ms")
    if not v or mix not in (p.get("knee_target_mixes") or ["M-Q"]):
        return mix_slo_ms, None
    rec = {"knee_p99_ms": float(v), "mix_p99_ms": mix_slo_ms, "rule": p.get("knee_rule") or "D-80"}
    # D-84: a secondary knee target (`knee_role: secondary`) is a second sweep of a test whose own (primary) target
    # stays the scored one; `secondary_of` names that test, whose attempts feed the reading at the mix's target
    if p.get("knee_role"):
        rec["role"] = str(p["knee_role"])
    if p.get("secondary_of"):
        rec["secondary_of"] = str(p["secondary_of"])
    return float(v), rec


def secondary_reading(steps: list, prior: list, target_ms: float, max_err: float) -> dict:
    """D-80 secondary reading at the mix's own p99 target: the highest step (by achieved rate) that met it, over this
    sweep's own steps and the steps of the earlier (superseded) attempts of the same unit. Not a knee: no saturation
    rule applies. prior: [(label, result)]."""
    pool = [dict(s, step="this:" + s["step"]) for s in steps if not s.get("invalid")]
    for label, r in prior:
        pool += [dict(s, step="%s:%s" % (label, s["step"])) for s in r.get("steps") or [] if not s.get("invalid")
                 and s.get("p99_ms") is not None]
    rd = stats.sweep_reading(pool, target_ms, max_err) if pool else {"best": None, "max_rate_at_slo": 0.0}
    best = rd.get("best")
    src, _, step = (best["step"].partition(":") if best else ("", "", ""))
    return {"target_p99_ms": target_ms, "scored": False, "steps_considered": len(pool),
            "sources": ["this"] + [lb for lb, _ in prior], "max_rate_at_target": rd.get("max_rate_at_slo") or 0.0,
            "best_step": step or None, "best_source": src or None,
            "label": ("highest step meeting p99 <= %.0f ms: %s (%s), %.1f req/s" % (target_ms, step, src,
                                                                                best["rate"]) if best else
                      "no step met p99 <= %.0f ms" % target_ms)}


def sweep_core(ctx, be, p, rc, prefix=""):
    m = _mix(ctx, p["mix"])
    weights = m["weights"]
    mix_slo = float((m.get("slo") or {}).get("p99_ms", p.get("slo_p99_ms", 1000)))
    slo, d80 = knee_target(p, p["mix"], mix_slo)
    max_err = float((m.get("slo") or {}).get("max_error_rate", p.get("max_error_rate", 0.001)))
    est, how = _capacity(ctx, p, weights)
    # D-95: the targets bracketed besides the scored one; the in-flight cap of every step covers the highest (D-96)
    brk = sorted({float(x) for x in (p.get("bracket_targets_ms") or [])} - {float(slo)})
    p = dict(p, _target_ms=slo, _cap_target_ms=max([slo] + brk))   # _target_ms: Mission Control's running line
    steps, order, rp, search = knee_search(
        ctx, p, lambda rate, name: _one_step(ctx, be, weights, rate, p, rc, name), est, slo, max_err, prefix=prefix)
    reading = knee_reading(steps, slo, max_err, float(p.get("lateness_ms", 5)))
    best = (reading.get("best") or {}).get("step")
    reps = int(p.get("knee_repeats", 3))
    if best and reps > 1 and not search["fail"]:
        rate = next(s["offered_rps"] for s in steps if s["step"] == best)
        for k in range(reps - 1):
            s = _one_step(ctx, be, weights, rate, p, rc, best, seed_salt="repeat%d" % (k + 1))
            s["repeat"] = k + 1
            steps.append(s)
        reading = knee_reading(steps, slo, max_err, float(p.get("lateness_ms", 5)))
    brackets = None
    if brk and not search["fail"]:
        brackets = bracket_search(ctx, p, lambda rate, name: _one_step(ctx, be, weights, rate, p, rc, name), est,
                                  steps, order, brk, max_err, prefix=prefix)
        brackets["scored_target_ms"] = slo
        reading = knee_reading(steps, slo, max_err, float(p.get("lateness_ms", 5)))
    reruns = []
    if not search["fail"]:
        # D-108: the step above the knee runs once more when it read as a client limit or a driver stall
        rq = getattr(ctx, "rq", None)
        reruns = rerun_above(
            ctx, p, steps, order, lambda rate, name: _one_step(ctx, be, weights, rate, p, rc, name), slo, max_err,
            rows_for=(lambda name: [r for r in rq.rows if r.get("step") == name]) if rq is not None else None,
            repeat_step=lambda rate, name, k: _one_step(ctx, be, weights, rate, p, rc, name,
                                                        seed_salt="repeat%d" % k), ramp_rec=rp, prefix=prefix)
        if reruns:
            reading = knee_reading(steps, slo, max_err, float(p.get("lateness_ms", 5)))
    out = {"mix": p["mix"], "slo_p99_ms": slo, "capacity_rps": est, "capacity_from": how, "steps": steps,
           "step_order": order, "reading": reading, "lateness_limit_ms": float(p.get("lateness_ms", 5)),
           "max_error_rate": max_err, "ramp": rp, "search": search}
    if reruns:
        out["reruns"] = reruns
        out["rerun_extra_s"] = round(sum(r["extra_s"] + (r.get("repeats_extra_s") or 0.0) for r in reruns), 1)
    if brackets is not None:
        out["brackets"] = brackets
        out["bracket_targets_ms"] = brk
    if d80:
        prior = []
        if hasattr(ctx, "prior_results") and getattr(ctx, "test_id", None):
            try:
                prior = ctx.prior_results(ctx.test_id, ctx.system)
                if d80.get("secondary_of"):          # D-84: the primary test's attempts at the mix's own target
                    prior = prior + ctx.prior_results(d80["secondary_of"], ctx.system)
            except Exception:  # noqa: BLE001  the secondary reading uses this sweep's steps alone then
                prior = []
        out.update(knee_target=d80, secondary=secondary_reading(steps, prior, mix_slo, max_err))
    if search["fail"]:
        out["fail"] = "D-79 knee search: " + search["fail"]
    return out


def run_sweep(ctx) -> dict:
    r = sweep_core(ctx, ctx.backend(), ctx.params, ctx.rctx())
    r["status"] = "fail" if r.get("fail") else "ok"
    if r.get("fail"):
        r["error"] = r["fail"]
    return r


def _lower_of(ctx, test_id, key_fn, what):
    vals = {}
    for s in ("os", "ch", "cs"):
        r = ctx.result_of(test_id, s)
        v = key_fn(r) if r else None
        if v:
            vals[s] = v
    if not vals:
        raise NeedInput("%s needs %s of round %d (%s)" % (ctx.test_id, test_id, ctx.round, what))
    return min(vals.values()), vals


def _knee(r):
    """Max rate at SLO; when no step met the SLO, the achieved rate of the lowest step (stated in the result)."""
    v = (r.get("reading") or {}).get("max_rate_at_slo")
    if v:
        return v
    steps = sorted((s for s in r.get("steps", []) if not s.get("repeat") and not s.get("superseded")),
                   key=lambda s: s.get("offered_rps") or 0)
    return steps[0]["achieved_rps"] if steps and steps[0].get("achieved_rps") else None


def _ingest_rate(r):
    return r.get("rows_per_s") or None


def _target_rate(ctx, p):
    if p.get("rate_rps"):
        return float(p["rate_rps"]), {"plan": p["rate_rps"]}
    low, vals = _lower_of(ctx, p.get("rate_from", "TC-CON-01"), _knee, "the knee of both systems")
    return float(p.get("rate_fraction", 0.5)) * low, vals


def _ingest_target(ctx, p):
    if p.get("ingest_rows_s"):
        return float(p["ingest_rows_s"]), {"plan": p["ingest_rows_s"]}
    low, vals = _lower_of(ctx, p.get("ingest_from", "TC-ING-01"), _ingest_rate, "the ingest rate of both systems")
    return float(p.get("ingest_fraction", 0.5)) * low, vals


def _stream(ctx):
    """Stream for TC-MIX-01 / TC-FRS-01, replaying the round's own canonical log files (the plan tier's dataset)."""
    from ..context import dataset, files_for
    if not ctx.env.get("stream_source_files") and ctx.env.get("kind") != "fake":
        ctx.env["stream_source_files"] = files_for(dataset(ctx.env, ctx.plan.tier), "logs")[:4]
    return backends.make_stream(ctx.env, ctx.system)


def _stream_failure(ist: dict, rate: float) -> str | None:
    if ist.get("error"):
        return "ingest stream failed: " + ist["error"]
    if ist.get("visible_error"):                # D-149: the server count failed, so nothing was verified
        return "ingest stream: rows on the server not counted: " + ist["visible_error"]
    if ist.get("visible_match") is False:       # D-143: the server holds other rows than the stream wrote
        return "ingest stream: %s rows written, %s counted on the server under its trace ids" % (
            ist.get("written_rows"), ist.get("visible_rows"))
    if rate > 0 and ist.get("seconds", 0) > 5 and not ist.get("rows") and not ist.get("simulated"):
        return "ingest stream wrote no rows (%s batches, %s errors)" % (ist.get("batches"), ist.get("errors"))
    return None


def _measured_under_ingest(ist: dict, t0, t1, target: float, tol: float) -> tuple:
    """D-111: (the ingest in the measured window [t0, t1], why the measurement is invalid or None), with the rule
    TC-CON-05 applies to its steps (throughput.ingest_check): a sender down in the window, the window's ingest rate
    off the target by more than the tolerance, or failed or rejected writes. A synthetic stream has no evidence."""
    if not ist or ist.get("synthetic") or ist.get("log") is None:
        return {"synthetic": True}, None
    if not (t0 and t1):
        return None, "no measured window"
    from .throughput import ingest_check
    return ingest_check(ist, t0, t1, target, tol)


def run_under_ingest(ctx) -> dict:
    """TC-MIX-01: one open-loop step under a steady ingest stream. The step is the unit's only measurement: when a
    stream sender was down in its measured window, or the window's ingest missed the target (D-111), the step is
    invalid with the reason TC-CON-05 gives its steps, and the unit has no reading (status error, an invalid unit)."""
    p = ctx.params
    rate, rate_src = _target_rate(ctx, p)
    ing, ing_src = _ingest_target(ctx, p)
    stream = _stream(ctx)
    stream.start("logs", ing, ctx.ad)
    try:
        s = _one_step(ctx, ctx.backend(), _mix(ctx, p["mix"])["weights"], rate, p, ctx.rctx(), "under-ingest")
    finally:
        ist = stream.stop()
    base = ctx.result_of(p.get("rate_from", "TC-CON-01"), ctx.system)
    ref = None
    if base:
        cand = [x for x in base.get("steps", []) if x.get("offered_rps")]
        if cand:
            ref = min(cand, key=lambda x: abs(x["offered_rps"] - rate))
    bad = None if ctx.env.get("kind") == "fake" else _stream_failure(ist, ing)
    w, why = _measured_under_ingest(ist, s.get("t0_wall"), s.get("t1_wall"), ing,
                                    float(p.get("ingest_tolerance", 0.05)))
    if w is not None:
        s["ingest"] = w
    if why:
        s["invalid"] = why
        bad = bad or "measurement invalid: " + why
    return {"status": "error" if bad else "ok", "error": bad, "rate_rps": rate, "rate_inputs": rate_src,
            "ingest_rows_s": ing, "ingest_inputs": ing_src,
            "step": s, "ingest": ist, "reference_step": ref, "step_order": ["under-ingest"],
            "invalid_steps": ["under-ingest"] if why else [],
            "reading": {"best": None if why else {"step": "under-ingest"}}}


def run_freshness(ctx) -> dict:
    """TC-FRS-01: freshness markers written under a steady ingest stream. The marker window (first marker written to
    the last poll) is the unit's only measurement: a stream sender down in it, or its ingest off the target (D-111),
    makes it invalid (`invalid`, the reason TC-CON-05 gives its steps) and the unit has no reading (status error)."""
    p = ctx.params
    ing, ing_src = _ingest_target(ctx, p)
    be = ctx.backend()
    q = ctx.cat.get(ctx.step.queries[0] if ctx.step.queries else "FRS-MARKER")
    rc = ctx.rctx()
    stream = _stream(ctx)
    stream.start("logs", ing, ctx.ad)
    dur, per_s = ctx.scale(p.get("duration_s", 600)), float(p.get("markers_per_s", 1))
    poll, give_up = float(p.get("poll_s", 0.25)), float(p.get("give_up_s", 120))
    clock = ctx.clock
    t0 = clock.now_ns()
    w0 = clock.wall_s()
    pending, lags, lost = {}, {}, []
    k = 0
    tag = "obm%s%d" % (ctx.run.id.lower().replace("-", "")[-6:], ctx.round)
    try:
        while True:
            now = clock.now_ns()
            due = int((now - t0) / 1e9 * per_s) + 1
            if (now - t0) / 1e9 < dur:
                while k < due:
                    label = "%s%s%05d" % (tag, ctx.system, k)
                    mid = stream.marker("logs", label, None) or label      # D-143: the marker row's trace id
                    pending[mid] = clock.wall_s()
                    k += 1
            elif not pending:
                break
            for mid, ts in list(pending.items()):
                lit = render.literals(q, ctx.round, 0, "probe", rc, extra={"marker": mid})
                r = be.execute(render.render(q, be.system, be.lang, lit), timeout_s=float(p.get("timeout_s", 10)),
                               query_id=ctx.qid_for(q.id, "marker", mid), capture=True)
                ctx.rq.add(r, qid=q.id, query_id="marker:" + mid, purpose="marker", literal_key=mid)
                if r.ok and r.rows and int(r.rows[0][0] or 0) > 0:
                    lags[mid] = clock.wall_s() - ts
                    del pending[mid]
                elif clock.wall_s() - ts > give_up:
                    lost.append(mid)
                    del pending[mid]
            clock.sleep(poll)
    finally:
        w1 = clock.wall_s()
        ist = stream.stop()
    v = list(lags.values())
    bad = None if ctx.env.get("kind") == "fake" else (_stream_failure(ist, ing) or
                                                     (None if v else "no marker became visible"))
    w, why = _measured_under_ingest(ist, w0, w1, ing, float(p.get("ingest_tolerance", 0.05)))
    if why:
        bad = bad or "measurement invalid: " + why
    return {"status": "error" if bad else "ok", "error": bad, "markers": k, "visible": len(v), "lost": len(lost),
            "lag_s": stats.summary(v), "marker_window": [round(w0, 3), round(w1, 3)], "window_ingest": w,
            "invalid": why, "ingest_rows_s": ing, "ingest_inputs": ing_src, "ingest": ist, "poll_s": poll}


def _dash_items(ctx, users, p, rc):
    dash = ctx.cat.dashboards
    names = p.get("dashboards") or [k for k in dash if isinstance(dash[k], list)]
    refresh = float(p.get("refresh_s", dash.get("refresh_s", 30)))   # a rate, never time-scaled
    warm, meas = max(ctx.scale(p.get("warmup_s", 60)), refresh), max(ctx.scale(p.get("measure_s", 180)), refresh)
    rng = random.Random(ctx.seed("dash", users))
    items, counters = [], {}
    for u in range(users):
        d = names[u % len(names)]
        t = rng.uniform(0, refresh)
        k = 0
        while t < warm + meas:
            for qid in dash[d]:
                n = counters.get(qid, 0)
                counters[qid] = n + 1
                q = ctx.cat.get(qid)
                lit, sh = open_loop_lit(ctx, q, n, rc)
                items.append(Item(t=t, qid=qid, lit=lit, purpose="warmup" if t < warm else "dash", i=n,
                                  step="u%d" % users, stream="%s.u%d.r%d" % (d, u, k), shift_s=sh))
            t += refresh
            k += 1
    return items, warm + meas


def _group_completion(rows, step):
    by = {}
    for r in rows:
        if r["step"] != step or r["purpose"] != "dash":
            continue
        g = by.setdefault(r["stream"], {"t": r["t_sched_ns"], "end": 0, "ok": True})
        g["end"] = max(g["end"], r["t_end_ns"])
        g["ok"] &= r["status"] == "ok"
    done = [(g["end"] - g["t"]) / 1e6 for g in by.values() if g["ok"]]
    return done, sum(1 for g in by.values() if not g["ok"]), len(by)


def run_dashboard(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    target = float(p.get("target_p99_ms", (ctx.cat.dashboards.get("target") or {}).get("dashboard_p99_ms", 2000)))
    users_list = list(p.get("users") or ctx.cat.dashboards.get("users") or [10])
    steps, order = [], []
    k = 0
    while k < len(users_list):
        u = int(users_list[k])
        items, dur = _dash_items(ctx, u, p, rc)
        shift = len(ctx.rq.rows)
        info = run_open_loop(ctx, be, items, float(p.get("timeout_s", 30)), int(p.get("workers", 1024)), dur)
        done, failed, total = _group_completion(ctx.rq.rows[shift:], "u%d" % u)
        s = stats.summary(done)
        ok = bool(done) and s["p99"] <= target and failed == 0
        steps.append({"step": "u%d" % u, "users": u, "refreshes": total, "failed": failed,
                      "p50_ms": s.get("p50"), "p99_ms": s.get("p99"), "meets_target": ok,
                      "max_inflight": info["max_inflight"]})
        order.append("u%d" % u)
        if k == len(users_list) - 1 and ok and p.get("extend_until_fail") and u * 2 <= int(p.get("max_users", 3200)):
            users_list.append(u * 2)
        k += 1
    passing = [x["users"] for x in steps if x["meets_target"]]
    best = max(passing) if passing else 0
    return {"status": "ok", "target_p99_ms": target, "steps": steps, "step_order": order,
            "max_users_at_target": best, "reading": {"best": {"step": "u%d" % best} if best else None}}


def _alert_rules(ctx, n, p):
    al = ctx.cat.alerts
    tmpl = al.get("templates") or {}
    wo = [q for q in (tmpl.get("window_only") or []) if q in ctx.step.queries or not ctx.step.queries]
    ps = [q for q in (tmpl.get("per_service") or []) if q in ctx.step.queries or not ctx.step.queries]
    services = ctx.rctx().pools.lists("service")["hot"]
    base = [(q, None) for q in wo] + [(q, s) for q in ps for s in services]
    period = float(p.get("period_s", al.get("period_s", 60)))   # a rate, never time-scaled
    rng = random.Random(ctx.seed("rules", n))
    return [(base[k % len(base)][0], base[k % len(base)][1], rng.uniform(0, period)) for k in range(n)], period


def run_alerts(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    target = float(p.get("target_p99_ms", (ctx.cat.alerts.get("target") or {}).get("p99_ms", 2000)))
    win = p.get("window", "15m")
    end = rc.dataset_end
    steps, order = [], []
    for n in p.get("rules") or ctx.cat.alerts.get("rules") or [250]:
        rules_, period = _alert_rules(ctx, int(n), p)
        warm = max(ctx.scale(p.get("warmup_s", 60)), period)       # every rule evaluates at least once in each
        meas = max(ctx.scale(p.get("measure_s", 180)), period)
        items = []
        for k, (qid, svc, phase) in enumerate(rules_):
            q = ctx.cat.get(qid)
            j, t = 0, phase
            while t < warm + meas:
                t1 = end - 3600 + int(t)        # each evaluation reads the 15 minutes ending at its own time
                lit = render.literals(q, ctx.round, j, "sweep", rc, window=win, t1_epoch=min(t1, end),
                                      extra={"service": svc} if svc else None)
                items.append(Item(t=t, qid=qid, lit=lit, purpose="warmup" if t < warm else "alert", i=j,
                                  step="n%d" % n, stream="rule%d" % k, shift_s=0))
                t += period
                j += 1
        shift = len(ctx.rq.rows)
        info = run_open_loop(ctx, be, items, float(p.get("timeout_s", 30)), int(p.get("workers", 512)), warm + meas)
        rows = [r for r in ctx.rq.rows[shift:] if r["purpose"] == "alert"]
        lat = [r["latency_corr_ms"] for r in rows if r["status"] == "ok"]
        missed = sum(1 for r in rows if r["status"] != "ok" or r["latency_corr_ms"] > period * 1000)
        errs = sum(1 for r in rows if r["status"] != "ok")
        s = stats.summary(lat)
        er = errs / len(rows) if rows else 0.0
        ok = bool(lat) and s["p99"] <= target and missed == 0
        steps.append({"step": "n%d" % n, "rules": int(n), "evaluations": len(rows), "eval_per_s": len(rows) / meas,
                      "p50_ms": s.get("p50"), "p99_ms": s.get("p99"), "missed": missed, "error_rate": er,
                      "meets_target": ok, "max_inflight": info["max_inflight"]})
        order.append("n%d" % n)
        if (s.get("p99") or 0) > float(p.get("stop_p99_ms", 10000)) or er > float(p.get("stop_error_rate", 0.01)):
            break
    passing = [x["rules"] for x in steps if x["meets_target"]]
    best = max(passing) if passing else 0
    return {"status": "ok", "target_p99_ms": target, "steps": steps, "step_order": order, "max_rules_at_target": best,
            "reading": {"best": {"step": "n%d" % best} if best else None}}


def run_isolation(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    rate, src = _target_rate(ctx, p)
    weights = _mix(ctx, p["mix"])["weights"]
    heavy_ids = ctx.cat.resolve(p.get("heavy") or ["Q30", "Q31", "Q35"], ctx.plan.query_sets, timed=True)
    hw = p.get("heavy_window", "24h")
    cases, order = [], []
    ub = ublock(ctx)
    # D-94: every heavy execution of the unit gets a window of its own; each stream of each case owns a share of the
    # block's slots and stops when it has used them (it never repeats a text)
    n_streams = sum(int(n) for n in (p.get("streams") or [0, 1, 4]))
    share = (render.block_layout(ctx.cat.params)[0][ub][1] // max(1, n_streams)) if ub else 0
    used = 0
    for n in p.get("streams") or [0, 1, 4]:
        name = "heavy%d" % n
        warm, meas = ctx.scale(p.get("warmup_s", 30)), ctx.scale(p.get("measure_s", 180))
        items = poisson_items(ctx, weights, rate, meas, warm, rc, name, ctx.seed("iso-arrivals"))
        streams = []
        for j in range(int(n)):
            if ub:
                cyc = [(qid, render.literals(ctx.cat.get(qid), ctx.round, used * share + k, "hot", rc, window=hw,
                                             block=ub))
                       for k in range(share) for qid in heavy_ids]
                used += 1
            else:
                cyc = [(qid, render.literals(ctx.cat.get(qid), ctx.round, j * 100 + k, "hot", rc, window=hw))
                       for k, qid in enumerate(heavy_ids * 4)]
            streams.append(ClosedStream(name="heavy-%d" % j, items=cyc,
                                        timeout_s=float(p.get("heavy_timeout_s", 300)), wrap=not ub))
        shift = len(ctx.rq.rows)
        run_open_loop(ctx, be, items, float(p.get("timeout_s", 30)), int(p.get("workers", 256)), warm + meas, streams)
        rows = ctx.rq.rows[shift:]
        s = step_stats(rows, name, meas)
        hv = [r for r in rows if r["stream"].startswith("heavy")]
        s.update(streams=int(n), heavy_completed=sum(1 for r in hv if r["status"] == "ok"),
                 heavy_errors=sum(1 for r in hv if r["status"] != "ok"))
        cases.append(s)
        order.append(name)
    base = cases[0]["p99_ms"] if cases and cases[0]["streams"] == 0 else None
    for c in cases:
        c["p99_vs_alone"] = (c["p99_ms"] / base) if base and c["p99_ms"] == c["p99_ms"] else None
    return {"status": "ok", "rate_rps": rate, "rate_inputs": src, "cases": cases, "step_order": order,
            "reading": {"best": {"step": order[0]} if order else None}}


def run_soak(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    rate, src = _target_rate(ctx, p)
    dur, win = ctx.scale(p.get("duration_s", 7200)), ctx.scale(p.get("window_s", 600))
    items = poisson_items(ctx, _mix(ctx, p["mix"])["weights"], rate, dur, 0.0, rc, "soak", ctx.seed("soak"))
    t0 = ctx.clock.now_ns()
    shift = len(ctx.rq.rows)
    run_open_loop(ctx, be, items, float(p.get("timeout_s", 30)), int(p.get("workers", 256)), dur)
    nwin = max(1, int(math.ceil(dur / win)))
    acc = [{"n": 0, "lat": [], "err": 0} for _ in range(nwin)]
    for r in ctx.rq.iter_from(shift):          # streamed: a long soak's records may be spilled to disk
        k = int((r["t_sched_ns"] - t0) // int(win * 1e9)) if r["t_sched_ns"] is not None else -1
        if not 0 <= k < nwin:
            continue
        acc[k]["n"] += 1
        if r["status"] == "ok":
            acc[k]["lat"].append(r["latency_corr_ms"])
        else:
            acc[k]["err"] += 1
    wins = []
    for k, a in enumerate(acc):
        s = stats.summary(a["lat"])
        wins.append({"window": k, "requests": a["n"], "p99_ms": s.get("p99"), "p50_ms": s.get("p50"),
                     "errors": a["err"]})
    ys = [w["p99_ms"] for w in wins if w["p99_ms"] is not None]
    slope = float(np.polyfit(range(len(ys)), ys, 1)[0]) if len(ys) > 1 else 0.0
    return {"status": "ok", "rate_rps": rate, "rate_inputs": src, "windows": wins, "p99_trend_ms_per_window": slope,
            "errors": sum(w["errors"] for w in wins), "step_order": ["soak"], "reading": {"best": {"step": "soak"}}}

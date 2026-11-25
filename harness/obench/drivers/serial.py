# SPDX-License-Identifier: Apache-2.0
"""Serial executors: TC-SER-01 hot, TC-AA-01 A/A, TC-SER-02 first-run, TC-SER-03 cold, TC-WIN-01 time ranges,
TC-LIM-01 limits, TC-SCL-01/02 volume scaling."""
from __future__ import annotations

import json
import os
import re

from .. import backends, render, stats
from ..rundir import write_json
from .common import execute_one, ordered, serial_pass, ublock
from .ingest import DEFAULT_TARGETS, load_targets

MEM = re.compile(r"memory|breaker|circuit|heap|OOM|MEMORY_LIMIT", re.I)


def run_serial(ctx) -> dict:
    """TC-SER-01, and TC-SER-04 (D-94): a serial pass with its own unique texts; `ch_settings` are sent with every
    ClickHouse query of the unit (both ClickHouse schemas; TC-SER-04: use_query_condition_cache = 0)."""
    p = ctx.params
    env = ctx.env
    if p.get("ch_settings"):
        env = dict(env, ch_query_settings={**(env.get("ch_query_settings") or {}), **p["ch_settings"]})
    be = ctx.backend(env=env) if env is not ctx.env else ctx.backend()
    rc = ctx.rctx()
    from .. import caches
    qs, cst = caches.around(be, lambda: serial_pass(ctx, be, ctx.step.queries, p, rc=rc, block=ublock(ctx)))
    out = {"status": "ok", "queries": qs}
    if cst is not None:
        out[caches.STATS_KEY] = cst       # D-321: the cache counters before and after the scored pass
    if p.get("ch_settings"):
        out["ch_settings"] = dict(p["ch_settings"])
    from .. import oslayout
    if (be.system == "os" and ctx.test_id == "TC-SER-01" and p.get("catalog_form") is not False
            and oslayout.of(ctx.env) == "daily"):
        out[CATALOG_FORM] = catalog_form_pass(ctx, be, ctx.step.queries, p, rc, ublock(ctx, ":catalog-form"))
    return out


CATALOG_FORM = "catalog_form"


def catalog_form_pass(ctx, be, qids: list, p: dict, rc, block) -> dict:
    """D-315, unscored: on the daily layout, the queries whose layout text differs from the catalog text (the D-303
    newest-N sort, the D-314 attribute filter, D-347's helper fields) run again in their catalog text after the scored pass, with TC-SER-01's
    procedure (`warmup` executions, then hot ones up to `max_iter` or `max_s`) and literals of their own D-94 block:
    first on the daily alias, then on the single logs index of the run's load when the domain has it (the index
    the daily job loads beside), so the layout's effect is measured in one unit. Requests carry the purposes
    `catalog_form_warmup` / `catalog_form`, which no gate or score reads. A text the engine refuses with HTTP 400 on its
    first execution is recorded with the error and not repeated.
    -> {qid: {text, warmup, hot, errors, summary | refused, single: {index, the same} | {absent}}}."""
    from ..env import names
    warm, mn, mx = int(p.get("warmup", 10)), int(p.get("min_iter", 5)), int(p.get("max_iter", 20))
    max_ns = int(ctx.scale(p.get("max_s", 120)) * 1e9)
    tmo = float(p.get("timeout_s", 60))
    nm = names(ctx.env)
    single = names(ctx.env, load=nm.get("load"))["os_logs"]
    code = None
    if single and single != nm.get("os_logs") and hasattr(be, "http"):
        try:
            code = be.http.json("HEAD", "/" + single)[0]
        except Exception:  # noqa: BLE001  not readable: the single reading is not taken
            code = None
    elif single and single != nm.get("os_logs"):
        code = 200                                      # the fake backend: no domain to ask
    out = {}

    def lit_of(q, i, index=None):
        lit = dict(render.literals(q, ctx.round, i, "hot", rc, block=block), os_logs_layout="catalog")
        if index:
            lit["os_logs"] = index
        return lit

    def reading(q, index=None):
        rec = {"text": render.render(q, be.system, be.lang, lit_of(q, 0, index))}
        if index:
            rec["index"] = index
        w, hot, errs = [], [], 0
        for i in range(warm):
            r = execute_one(ctx, be, q, lit_of(q, i, index), "catalog_form_warmup", i, tmo, step="catalog-form")
            if not r.ok and i == 0 and r.http_status == 400:
                rec.update(refused=str(r.error or "")[:600], http=400)
                return rec
            w.append(r.latency_ms if r.ok else None)
        t0, i = ctx.clock.now_ns(), 0
        while i < mx and (i < mn or ctx.clock.now_ns() - t0 < max_ns):
            r = execute_one(ctx, be, q, lit_of(q, warm + i, index), "catalog_form", warm + i, tmo, step="catalog-form")
            if r.ok:
                hot.append(r.latency_ms)
            else:
                errs += 1
                rec.setdefault("error", str(r.error or r.status)[:600])
            i += 1
        rec.update(warmup=w, hot=hot, errors=errs, summary=stats.summary(hot))
        return rec
    for qid in ordered(ctx, qids, bool(p.get("shuffle", True)), "catalog-form"):
        q = ctx.cat.get(qid)
        if q.text(be.system, be.lang) is None:
            continue
        l0 = render.literals(q, ctx.round, 0, "hot", rc, block=block)
        if render.render(q, be.system, be.lang, l0) == render.render(q, be.system, be.lang, lit_of(q, 0)):
            continue
        rec = reading(q)
        rec["single"] = reading(q, single) if code == 200 else {
            "index": single, "absent": "the single logs index %s is not on the domain (HTTP %s)" % (single, code)}
        out[qid] = rec
    return out


def run_aa(ctx) -> dict:
    be = ctx.backend()
    passes = [serial_pass(ctx, be, ctx.step.queries, ctx.params, step="pass%d" % (k + 1),
                          block=ublock(ctx, ":pass%d" % (k + 1)))
              for k in range(int(ctx.params.get("passes", 2)))]
    d = stats.aa_drift({q: v.get("hot", []) for q, v in passes[0].items()},
                       {q: v.get("hot", []) for q, v in passes[1].items()})
    return {"status": "ok", "passes": passes, "drift": d["per_query"], "drift_p90": d["p90"]}


def run_first(ctx) -> dict:
    be, rc, tmo = ctx.backend(), ctx.rctx(), float(ctx.params.get("timeout_s", 60))
    out = {}
    for qid in ordered(ctx, ctx.step.queries, True, "first"):
        q = ctx.cat.get(qid)
        r = execute_one(ctx, be, q, render.literals(q, ctx.round, 0, "first_run", rc, block=ublock(ctx)),
                        "first_run", 0, tmo)
        out[qid] = {"ms": r.latency_ms if r.ok else None, "status": r.status, "error": r.error}
    return {"status": "ok", "queries": out}


def run_overlimit(ctx) -> dict:
    """TC-SER-06 (D-185), unscored: every query that timed out on either system in this round's serial latency units
    (`from`, default TC-SER-01 and TC-SER-02; their scored executions) runs `warmup` (1) + `iters` (3) executions on
    this system, serially, with the limit `timeout_s` (300 s) and literals of the unit's own D-94 block. A query whose
    execution passes the limit is recorded as over it. Errors and refusals are not probed: a longer limit does not
    change them. No timed-out query: the unit records none and ends."""
    from .. import serialfail
    p = ctx.params
    tmo, warm, n = float(p.get("timeout_s", 300)), int(p.get("warmup", 1)), int(p.get("iters", 3))
    srcs = list(p.get("from") or ["TC-SER-01", "TC-SER-02"])
    found, read = {}, []
    for tid in srcs:
        for s in ctx.step.systems:
            ad = ctx.attempt_dir_of(tid, s)
            if not ad:
                continue
            read.append("r%d-%s-%s/%s" % (ctx.round, tid, s, os.path.basename(ad)))
            for q in sorted(serialfail.timed_out(ad)):
                found.setdefault(q, []).append("%s %s" % (tid, s))
    qids = [q for q in ctx.step.queries if q in found] + sorted(q for q in found if q not in ctx.step.queries)
    out = {"status": "ok", "scored": False, "timeout_s": tmo, "warmup": warm, "iters": n, "read": read,
           "queries": {}}
    if not qids:
        out["none"] = True
        return out
    be, rc = ctx.backend(), ctx.rctx()
    for qid in qids:
        q = ctx.cat.get(qid)
        if q.text(be.system, be.lang) is None:
            out["queries"][qid] = {"skipped": "no %s text" % be.lang, "timed_out_in": found[qid]}
            continue
        vals, ws = [], []
        for i in range(warm + n):
            lit = render.literals(q, ctx.round, i, "hot", rc, block=ublock(ctx))
            r = execute_one(ctx, be, q, lit, "overlimit_warmup" if i < warm else "overlimit", i, tmo)
            v = r.latency_ms if r.ok else (None if r.status == "timeout" else "error")
            (ws if i < warm else vals).append(v)
        rd = serialfail.probe_reading(vals, tmo)
        out["queries"][qid] = dict(rd, timed_out_in=found[qid], ms=vals, warmup_ms=ws)
    return out


def _gate_passed(ctx, gate: str) -> tuple:
    rnd = int(next((t.params.get("cold_gate_round", 1) for t in ctx.plan.tests if t.type == "compat"), 1))
    for r in sorted({rnd, ctx.round}):
        unit = "r%d-COMPAT-%s" % (r, ctx.system)
        for a in reversed(ctx.run.attempts(unit)):
            p = ctx.run.p(unit, "a%d" % a["attempt"], "compat", "g16-cold.json")
            if os.path.exists(p):
                with open(p) as f:
                    ev = json.load(f)
                st = ev.get("status")
                why = "%s in %s: %s" % (gate, unit, st)
                if st != "pass" and ev.get("detail"):
                    # a gate recorded before the run (pre_recorded) carries its reason; say it, so a skipped cold
                    # unit does not read as a check that ran on this stack and failed
                    why += " (%s%s)" % ("recorded before the run: " if ev.get("pre_recorded") else "", ev["detail"])
                return st == "pass", why
    if (ctx.env.get("gates_passed") or {}).get(gate):
        return True, "%s recorded as passed in env.json" % gate
    return False, "%s has no passing evidence in this run" % gate


def run_cold(ctx) -> dict:
    p = ctx.params
    gate = p.get("requires_gate")
    if gate:
        ok, why = _gate_passed(ctx, gate)
        if not ok:
            return {"status": "skipped", "reason": why}
    env = ctx.env
    prof = (env.get("profiles") or {}).get(p.get("env_profile") or "")
    if prof:
        env = dict(env, **prof)
    be = ctx.backend(env=env)
    cyc = backends.make_cold_cycler(env)
    rc = ctx.rctx()
    tmo = float(p.get("timeout_s", 120))
    out, cycles = {}, []
    for k, qid in enumerate(ordered(ctx, ctx.step.queries, bool(p.get("shuffle", True)), "cold")):
        q = ctx.cat.get(qid)
        c = cyc.cycle(env, ctx.system, ctx.ad)
        c["query"] = qid
        cycles.append(c)
        if not c.get("uptime_reset", False):
            out[qid] = {"ms": None, "status": "invalid", "reason": "node uptimes did not restart (G-16)"}
            continue
        nop = be.noop()
        ub = ublock(ctx)
        vals = []
        for j in range(1 + int(p.get("post_cold", 2))):
            # D-94: the post-cold executions get windows of their own as well (no text repeats on the load)
            lit = render.literals(q, ctx.round, j if ub else k, "cold", rc, block=ub)
            r = execute_one(ctx, be, q, lit, "cold" if j == 0 else "post_cold", j, tmo, n=j)
            vals.append(r.latency_ms if r.ok else None)
        out[qid] = {"ms": vals[0], "post_cold": vals[1:], "status": "ok" if vals[0] is not None else "error",
                    "noop_ok": nop.ok}
    write_json(os.path.join(ctx.ad, "cold", "cycles.json"), cycles)
    ok = all(c.get("uptime_reset") for c in cycles)
    return {"status": "ok" if ok else "invalid", "queries": out, "cycles": len(cycles),
            "cycle_s": stats.summary([c.get("cycle_s", 0) for c in cycles])}


def run_window(ctx) -> dict:
    """TC-WIN-01: each query at each window, `warmup` + `iters` executions per cell, each on a window of its own
    (D-94). A cell is skipped when a warm-up answer reaches the result cap, the OS-OPT size limit on both systems
    (the cap of the answers OS-OPT can return; a lower cap on one system would skip a cell there only). Every failed
    execution (time-out, refusal, engine error) is recorded in its cell (`failed`); a cell with a failed timed
    execution is incomplete (`complete` false): its median covers only the executions that succeeded, and no ratio
    is formed from it."""
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    cap = int(ctx.env.get("os_size_limit", 10000))
    tmo = float(p.get("timeout_s", 60))
    wins = list(p.get("windows") or ["15m", "1h", "6h", "24h", "7d"])
    nw, ni = int(p.get("warmup", 3)), int(p.get("iters", 10))
    out = {}
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        out[qid] = {}
        for w in wins:
            cell = {"warmup": [], "hot": [], "failed": []}
            skip = None
            ub = ublock(ctx)
            for i in range(nw):
                r = execute_one(ctx, be, q, render.literals(q, ctx.round, i, "hot", rc, window=w, block=ub), "warmup",
                                i, tmo, step=w)
                cell["warmup"].append(r.latency_ms if r.ok else None)
                if not r.ok:
                    cell["failed"].append({"phase": "warmup", "i": i, "status": r.status,
                                           "error": str(r.error or "")[:300]})
                if r.ok and r.n_rows >= cap:
                    skip = "answer reaches the result cap (%d rows)" % r.n_rows
                    break
            if not skip:
                for i in range(ni):
                    r = execute_one(ctx, be, q, render.literals(q, ctx.round, (nw + i) if ub else 100 + i, "hot", rc,
                                                                window=w, block=ub), "hot", 100 + i, tmo, step=w)
                    if r.ok:
                        cell["hot"].append(r.latency_ms)
                    else:
                        cell["failed"].append({"phase": "hot", "i": i, "status": r.status,
                                               "error": str(r.error or "")[:300]})
            cell["skipped"] = skip
            cell["timeouts"] = sum(1 for f in cell["failed"] if f["status"] == "timeout")
            cell["complete"] = not skip and len(cell["hot"]) == ni
            cell["summary"] = stats.summary(cell["hot"])
            out[qid][w] = cell
        base = out[qid].get(wins[0]) or {}
        bm = base.get("summary", {}).get("median") if base.get("complete") else None
        for w, cell in out[qid].items():
            m = cell["summary"].get("median")
            cell["ratio_to_first"] = (m / bm) if (m and bm and cell["complete"]) else None
    return {"status": "ok", "queries": out, "windows": wins, "warmup": nw, "iters": ni, "timeout_s": tmo,
            "result_cap": cap}


def run_limits(ctx) -> dict:
    p = ctx.params
    be, rc = ctx.backend(), ctx.rctx()
    cap = int(ctx.env.get("os_size_limit", 10000))
    tmo = float(p.get("timeout_s", 60))
    out = []
    for qid in ctx.step.queries:
        q = ctx.cat.get(qid)
        for w in p.get("windows") or ["1h", "24h", "7d"]:
            before = backends.run_qualify(ctx.env, "G-04", ctx.system, {"phase": "probe-before"}, ctx.ad)
            lit = render.literals(q, ctx.round, 0, "probe", rc, window=w, block=ublock(ctx))
            r = execute_one(ctx, be, q, lit, "limit", 0, tmo, capture=True, step=w)
            after = backends.run_qualify(ctx.env, "G-04", ctx.system, {"phase": "probe-after"}, ctx.ad)
            if r.status == "timeout":
                outcome = "timeout"
            elif r.status == "rejected" or (r.error and MEM.search(r.error)):
                outcome = "memory or breaker error"
            elif r.status != "ok":
                outcome = "error"
            elif ctx.system == "os" and r.n_rows >= cap:
                outcome = "result cap"
            else:
                outcome = "completed"
            if before.get("status") != after.get("status"):
                outcome += "; node health change"
            out.append({"qid": qid, "window": w, "outcome": outcome, "n_rows": r.n_rows, "error": r.error,
                        "literal_key": render.literal_key(lit)})
            with open(os.path.join(ctx.ad, "answers-limits.jsonl"), "a") as f:
                f.write(json.dumps({"qid": qid, "window": w, "columns": r.columns, "rows": r.rows or []},
                                   default=str) + "\n")
    return {"status": "ok", "probes": out}


def run_scaling(ctx) -> dict:
    """Load another tier under its own names, run the serial test on it (5 hot iterations by default), optionally a
    sweep, then drop it if the loader supports dropping."""
    p = ctx.params
    tier, suffix = p.get("load_tier", "S"), p.get("targets_suffix", "scl")
    env = dict(ctx.env)
    from ..context import targets_for
    env["targets"] = targets_for(env, ctx.round, suffix, ctx.run.id)
    env["_targets_key"] = suffix
    ld = load_targets(ctx, tier, DEFAULT_TARGETS[ctx.system], env=env)
    loader = ld.pop("loader")
    if ctx.system in ("ch", "cs"):      # G-19 (D-88) on this unit's own targets, now that they exist
        from .. import textidx
        textidx.require(env, ctx.plan, ctx.cat, ctx.step, ctx.round, ctx.ad, suffix=suffix, tier=tier,
                        system=ctx.system)
    be = ctx.backend(env=env)
    rc = ctx.rctx(suffix=suffix, tier=tier)
    q = serial_pass(ctx, be, ctx.step.queries, p, rc=rc, step="tier-" + tier, block=ublock(ctx))
    res = {"status": "ok" if all(ld["identity"].values()) else "fail", "tier": tier, "targets": env["targets"],
           "load": ld, "queries": q}
    if p.get("then_sweep"):
        from .load import sweep_core
        sp = dict(ctx.plan.test(p["then_sweep"]).params)
        sp["_serial_result"] = {"queries": q}   # capacity from this tier's own serial medians
        res["sweep"] = sweep_core(ctx, be, sp, rc, prefix="tier-%s-" % tier)
    if p.get("drop_after"):
        drop = getattr(loader, "drop", None)
        res["dropped"] = [drop(env, t) for t in DEFAULT_TARGETS[ctx.system]] if drop else "loader has no drop()"
    return res

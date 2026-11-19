# SPDX-License-Identifier: Apache-2.0
"""TC-ING-01 loader sweep on the full topology (test-plan TC-ING-01 rule: the setting with the highest rows/s that
has zero errors and client CPU < 70%; extend the grid while the best point is at its edge).

Each step loads every target of one system at once from both clients (obench.loaders.multi) into scratch targets
of its own (new index / database names), runs `ramp_s` + `steady_s` and is measured over the steady window only;
the scratch targets are dropped afterwards and the cluster settles before the next step. Per step: aggregate and
per-target rows/s and MB/s, request latency distribution, 429s and item errors, client CPU per client, and engine
samples every 10 s (OS-OPT `_nodes/stats`: CPU, thread pools, indexing, merges; ClickHouse: CPU, merges, parts).
An OS-OPT step at 5 MB bulks at the best concurrency shows whether the request size matters; 5 MB is chosen only
when it is at least `bulk_gain` faster and also passes the rule.

    obench ingest-sweep --env ENV --system os|ch --grid 24,48,72,96 --out DIR [--tier M] [--ramp-s 120]
                        [--steady-s 600] [--settle-s 180] [--max-extend 5] [--no-bulk-step]

Steps already measured in DIR (step.json present) are not run again, so a restarted sweep continues.
"""
from __future__ import annotations

import argparse
import json
import os
import threading
import time
from pathlib import Path

from .context import dataset, files_for, targets_for
from .loaders import multi

TARGETS = {"os": ["logs", "spans"], "ch": ["logs", "spans"]}
# the schema each engine's sweep loads: ClickHouse sweeps load the ClickStack tables (system cs, D-158)
LOADS = {"os": "os", "ch": "cs"}
SIGNAL = {"logs": "logs", "spans": "spans"}
CPU_LIMIT = 70.0
POOL_KEYS = ("write", "s3", "transfer", "remote", "refresh", "merge", "flush", "translog", "upload", "download")


# ---------------------------------------------------------------------------------------------- engine samples
def _os_sample(env) -> dict:
    from .backends.ppl import os_http
    code, j = os_http(env).json("GET", "/_nodes/stats/os,thread_pool,indices", timeout_s=20)
    out = {}
    for nid, n in ((j or {}).get("nodes") or {}).items():
        pools = {k: v for k, v in (n.get("thread_pool") or {}).items()
                 if any(x in k for x in POOL_KEYS) or (v or {}).get("active")}
        idx = n.get("indices") or {}
        out[n.get("name", nid)] = {"cpu_pct": ((n.get("os") or {}).get("cpu") or {}).get("percent"),
                                   "pools": pools, "indexing": idx.get("indexing"), "merges": idx.get("merges"),
                                   "refresh": idx.get("refresh")}
    return {"code": code, "nodes": out}


def _ch_sample(env, db) -> dict:
    from .backends.chhttp import ChHttp
    h = ChHttp(env)
    cl = env["ch"].get("cluster", "obench")
    q = {"cpu": f"""SELECT hostName(), metric, value FROM clusterAllReplicas({cl}, system.asynchronous_metrics)
                   WHERE metric IN ('OSUserTimeNormalized', 'OSSystemTimeNormalized', 'OSIOWaitTimeNormalized',
                                    'LoadAverage1')""",
         "merges": f"SELECT hostName(), count() FROM clusterAllReplicas({cl}, system.merges) GROUP BY 1",
         "parts": f"""SELECT hostName(), table, count() FROM clusterAllReplicas({cl}, system.parts)
                     WHERE database = '{db}' AND active GROUP BY 1, 2"""}
    out = {}
    for k, sql in q.items():
        try:
            out[k] = h.query(sql)["rows"]
        except Exception as e:  # noqa: BLE001  a missed sample is recorded, never fatal to the step
            out[k] = {"error": str(e)[:300]}
    return out


def sampler(env, system, db, path, stop, every_s=10.0):
    def run():
        with open(path, "a", buffering=1) as f:
            while not stop.is_set():
                t = time.time()
                try:
                    s = _os_sample(env) if system == "os" else _ch_sample(env, db)
                except Exception as e:  # noqa: BLE001
                    s = {"error": str(e)[:300]}
                f.write(json.dumps({"t": round(t, 3), **s}, default=str) + "\n")
                stop.wait(max(0.5, every_s - (time.time() - t)))
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


def engine_summary(path, system, t_from, t_to) -> dict:
    rows = [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()] if Path(path).exists() else []
    rows = [r for r in rows if t_from <= r["t"] < t_to and "error" not in r]
    if system == "os":
        cpu, merges, pools = {}, {}, {}
        for r in rows:
            for n, v in (r.get("nodes") or {}).items():
                if v.get("cpu_pct") is not None:
                    cpu.setdefault(n, []).append(v["cpu_pct"])
                merges.setdefault(n, []).append(((v.get("merges") or {}).get("current")) or 0)
                for pn, pv in (v.get("pools") or {}).items():
                    p = pools.setdefault(pn, {"active": [], "queue": [], "threads": [], "rejected_max": 0})
                    p["active"].append(pv.get("active", 0))
                    p["queue"].append(pv.get("queue", 0))
                    p["threads"].append(pv.get("threads", 0))
                    p["rejected_max"] = max(p["rejected_max"], pv.get("rejected", 0))
        avg = lambda v: (sum(v) / len(v)) if v else None   # noqa: E731
        return {"samples": len(rows), "domain_cpu_avg_pct": {n: avg(v) for n, v in cpu.items()},
                "merges_current_avg": {n: avg(v) for n, v in merges.items()},
                "pools": {k: {"active_avg": avg(v["active"]), "queue_max": max(v["queue"] or [0]),
                              "threads_max": max(v["threads"] or [0]), "rejected_total_max": v["rejected_max"]}
                          for k, v in sorted(pools.items())}}
    cpu = {}
    for r in rows:
        for host, metric, value in (r.get("cpu") if isinstance(r.get("cpu"), list) else []):
            cpu.setdefault(host, {}).setdefault(metric, []).append(float(value))
    return {"samples": len(rows), "engine_cpu": {h: {m: sum(v) / len(v) for m, v in ms.items()}
                                                 for h, ms in cpu.items()},
            "merges_last": rows[-1].get("merges") if rows else None,
            "parts_last": rows[-1].get("parts") if rows else None}


# ---------------------------------------------------------------------------------------------- one step
def _drop(env, system, targets):
    from .loaders import ChLoader, OsLoader
    if system == "os":
        return [OsLoader().drop(env, t) for t in targets]
    return [ChLoader().drop(env)]


def _ensure(env, system, targets):
    from .loaders import ChLoader, OsLoader
    for t in targets:
        if system == "os":
            OsLoader().ensure_index(env, t, recreate=True)
        else:
            ChLoader().ensure_schema(env, t)


def prebuilt_for(env, system, ds):
    """(pre-built set or None, fallback note or None) of a sweep step, by the load path rule of the scored load
    (D-70, loaders.multi.load_path): with loader.prebuilt, the tier's pre-built set when it has one, else the
    Parquet path when the loader setting names one (os_parquet), else an error."""
    ls = env.get("loader") or {}
    if system != "os" or not ls.get("prebuilt"):
        return None, None
    pbs = multi.prebuilt_set(env, ds)
    if pbs:
        return pbs, None
    if not ls.get("os_parquet"):
        raise multi.no_prebuilt_error(ds)
    return None, "no pre-built set for tier %s: Parquet path" % ds["tier"]


def run_step(env, system, conc, bulk_mb, out_dir, tier="M", ramp_s=120, steady_s=600, settle_s=180,
             log=print) -> dict:
    # the load path needs the tier and its root only, so a finished step is found without reading the manifest
    info = (env.get("datasets") or {}).get(tier) or {}
    pbs, fallback = prebuilt_for(env, system, {"tier": tier, "root": info.get("root", "")})
    pb = pbs is not None
    name = "%s-c%d-b%g%s" % (system, conc, bulk_mb, "-pb" if pb else "")
    sd = os.path.join(out_dir, name)
    done = Path(sd, "step.json")
    if done.exists():
        return json.loads(done.read_text())
    ds = dataset(env, tier)
    os.makedirs(sd, exist_ok=True)
    tg = targets_for(env, 1, "sw%s%d%s%s" % (system, conc, "" if bulk_mb == 10 else "b%g" % bulk_mb,
                                            "pb" if pb else ""), env.get("run_id"))
    env = dict(env, targets=tg)
    targets = TARGETS[system]
    files = {t: files_for(ds, SIGNAL[t]) for t in targets}
    _drop(env, system, targets)
    _ensure(env, system, targets)
    stop = threading.Event()
    sampler(env, system, tg["clickstack_database"] if system == "ch" else tg["clickhouse_database"],
            os.path.join(sd, "engine.jsonl"), stop)
    t0 = time.time()
    deadline = t0 + ramp_s + steady_s
    log("step %s: start, deadline in %d s" % (name, ramp_s + steady_s))
    res = multi.run(env, LOADS.get(system, system), files, conc, sd, deadline=deadline, bulk_mb=bulk_mb, targets=tg,
                    rows_of=multi.rows_by_file(ds), prebuilt=pbs)
    t_end = time.time()
    stop.set()
    a, z = t0 + ramp_s, t0 + ramp_s + steady_s
    summ = multi.summarize(sd, system, a, z)
    eng = engine_summary(os.path.join(sd, "engine.jsonl"), system, a, z)
    dropped = _drop(env, system, targets)
    time.sleep(settle_s)
    # a client whose loader failed (a process died, e.g. killed for memory) fails the step whatever its numbers
    clients_ok = all(rc == 0 for rc in res["rc"].values()) and all(
        not w.get("error") and not w.get("failed") for w in res["workers"])
    rule_ok = (summ["errors"] == 0 and summ["client_cpu_max_avg_pct"] < CPU_LIMIT and summ["rows_per_s"] > 0
               and clients_ok)
    rec = {"step": name, "system": system, "conc": conc, "bulk_mb": bulk_mb, "prebuilt": pb, "targets": tg, "t0": t0,
           "steady": [a, z], "ended": t_end, "ramp_s": ramp_s, "steady_s": steady_s, "summary": summ,
           "engine": eng, "worker_rc": res["rc"], "clients": res["clients"], "dropped": dropped,
           "rule_ok": rule_ok, "clients_ok": clients_ok, "drain_s": round(t_end - deadline, 1),
           "worker_failures": [w.get("error") or w.get("failed") for w in res["workers"]
                               if w.get("error") or w.get("failed")]}
    if fallback:
        rec["prebuilt_fallback"] = fallback
    done.write_text(json.dumps(rec, indent=1, default=str))
    log("step %s: %.0f rows/s, errors %d, 429 %d, client cpu %.1f%%" % (
        name, summ["rows_per_s"], summ["errors"], summ["throttled_429"], summ["client_cpu_max_avg_pct"]))
    return rec


# ---------------------------------------------------------------------------------------------- the rule
def best_of(steps: list) -> dict | None:
    ok = [s for s in steps if s["rule_ok"] and s["bulk_mb"] == 10]
    return max(ok, key=lambda s: s["summary"]["rows_per_s"]) if ok else None


def next_point(steps: list, grid_step: int, n_clients: int) -> int | None:
    """Extend while the best point is the highest (or lowest) concurrency measured and nothing above it failed."""
    base = [s for s in steps if s["bulk_mb"] == 10]
    best = best_of(base)
    if not best:
        lo = min(s["conc"] for s in base)
        return max(n_clients, lo // 2) if lo > n_clients else None
    concs = sorted(s["conc"] for s in base)
    if best["conc"] == concs[-1]:
        nxt = best["conc"] + max(grid_step, best["conc"] // 2)
        return int(-(-nxt // n_clients) * n_clients)
    if best["conc"] == concs[0] and concs[0] > n_clients:
        return max(n_clients, int(concs[0] // 2 // n_clients * n_clients) or n_clients)
    return None


def sweep(env, system, grid, out_dir, tier="M", ramp_s=120, steady_s=600, settle_s=180, max_extend=5,
          bulk_step=True, bulk_gain=0.05, log=print) -> dict:
    os.makedirs(out_dir, exist_ok=True)
    n_clients = max(1, len(multi.client_names(env)))
    steps = [run_step(env, system, c, 10, out_dir, tier, ramp_s, steady_s, settle_s, log) for c in grid]
    gs = (grid[1] - grid[0]) if len(grid) > 1 else grid[0]
    for _ in range(max_extend):
        nxt = next_point(steps, gs, n_clients)
        if nxt is None or any(s["conc"] == nxt and s["bulk_mb"] == 10 for s in steps):
            break
        log("extend: best at the edge, next %d" % nxt)
        steps.append(run_step(env, system, nxt, 10, out_dir, tier, ramp_s, steady_s, settle_s, log))
    best = best_of(steps)
    setting = None
    if best:
        setting = {"conc": best["conc"], "bulk_mb": 10, "step": best["step"], "prebuilt": bool(best.get("prebuilt"))}
        if system == "os" and bulk_step:
            s5 = run_step(env, system, best["conc"], 5, out_dir, tier, ramp_s, steady_s, settle_s, log)
            steps.append(s5)
            if s5["rule_ok"] and s5["summary"]["rows_per_s"] >= (1 + bulk_gain) * best["summary"]["rows_per_s"]:
                setting = {"conc": best["conc"], "bulk_mb": 5, "step": s5["step"],
                           "prebuilt": bool(s5.get("prebuilt"))}
    edge = bool(best) and next_point(steps, gs, n_clients) is not None
    out = {"system": system, "grid": grid, "rule": {"errors": 0, "client_cpu_lt_pct": CPU_LIMIT,
                                                   "objective": "max rows/s over the steady window"},
           "ramp_s": ramp_s, "steady_s": steady_s, "settle_s": settle_s,
           "steps": [{k: s[k] for k in ("step", "conc", "bulk_mb", "rule_ok")} | {
               "rows_per_s": s["summary"]["rows_per_s"], "mb_per_s": s["summary"]["mb_per_s"],
               "errors": s["summary"]["errors"], "throttled_429": s["summary"]["throttled_429"],
               "client_cpu_max_avg_pct": s["summary"]["client_cpu_max_avg_pct"],
               "latency_p50_s": s["summary"]["latency_s"]["p50"], "latency_p99_s": s["summary"]["latency_s"]["p99"]}
               for s in steps],
           "best": best["step"] if best else None, "setting": setting, "best_at_edge_after_extend": edge,
           "client_cpu_bound": bool(best) and best["summary"]["client_cpu_max_avg_pct"] >= CPU_LIMIT - 10}
    # the path the steps took (a tier without a pre-built set falls back to Parquet, D-70); the file keeps the name of
    # the loader setting that was asked for, which campaign.engine.finish_sweep reads
    out["prebuilt"] = system == "os" and bool(steps) and all(s.get("prebuilt") for s in steps)
    fb = sorted({s["prebuilt_fallback"] for s in steps if s.get("prebuilt_fallback")})
    if fb:
        out["prebuilt_fallback"] = fb[0]
    asked = system == "os" and bool((env.get("loader") or {}).get("prebuilt"))
    Path(out_dir, "sweep-%s%s.json" % (system, "-pb" if asked else "")).write_text(
        json.dumps(out, indent=1, default=str))
    return out


def main(argv=None) -> int:
    from .cli import load_env
    ap = argparse.ArgumentParser(prog="obench ingest-sweep")
    ap.add_argument("--env", required=True)
    ap.add_argument("--system", choices=("os", "ch"), required=True)
    ap.add_argument("--grid", required=True, help="comma-separated concurrencies, e.g. 24,48,72,96")
    ap.add_argument("--out", required=True)
    ap.add_argument("--tier", default="M")
    ap.add_argument("--ramp-s", type=float, default=120)
    ap.add_argument("--steady-s", type=float, default=600)
    ap.add_argument("--settle-s", type=float, default=180)
    ap.add_argument("--max-extend", type=int, default=5)
    ap.add_argument("--no-bulk-step", action="store_true")
    ap.add_argument("--prebuilt", action="store_true", help="OS-OPT: load the pre-built bulk set of the tier")
    a = ap.parse_args(argv)
    env = load_env(a.env)
    if a.prebuilt:
        env["loader"] = dict(env.get("loader") or {}, prebuilt=True)
    grid = [int(x) for x in a.grid.split(",") if x.strip()]

    def log(m):
        print("%s %s" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), m), flush=True)
    r = sweep(env, a.system, grid, a.out, a.tier, a.ramp_s, a.steady_s, a.settle_s, a.max_extend,
              not a.no_bulk_step, log=log)
    print(json.dumps({"system": r["system"], "best": r["best"], "setting": r["setting"]}))
    return 0 if r["setting"] else 3


if __name__ == "__main__":
    raise SystemExit(main())

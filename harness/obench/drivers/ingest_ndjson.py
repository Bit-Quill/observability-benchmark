# SPDX-License-Identifier: Apache-2.0
"""TC-ING-02 (D-119, D-143): bulk ingest with JSON documents on every system. P2, optional, not scored.

TC-ING-01 measures each system on its own bulk path: OS-OPT `_bulk` NDJSON, ClickHouse `FORMAT Parquet`. This test
loads a ClickHouse schema (`ch` or `cs`) from JSON documents cut as OS-OPT's `_bulk` bodies (loaders.ch_ndjson: the
rows of each body as canonical documents, one `FORMAT JSONEachRow` insert per body), at OS-OPT's frozen loader
setting (the same bulks in flight and body size, from both clients), into a scratch database
(`<schema db>_ndjson`, the same tables), so the loaded data the latency tests read is never touched. G-03 checks the
scratch tables with the row check (obench.rowcheck) against the dataset; the scratch database is dropped afterwards
(also when the load fails). The bodies are built from the Parquet files on the client at every tier.

Reading: ClickHouse NDJSON rows/s and MB/s (document bytes, and `_bulk` bytes with the action lines), insert
latency, client CPU, cost per billion rows, beside the same round's TC-ING-01 OS-OPT (NDJSON) and ClickHouse
(Parquet) rates: CH NDJSON / CH Parquet is the effect of the input format on ClickHouse, OS-OPT / CH NDJSON the
engines at the same format. Optional second reading (`extra_conc`): time-boxed steps at other inserts-in-flight
values, each on a fresh scratch database, measured over the steady window (`ramp_s` .. `ramp_s + step_s`).

Runs on the ClickHouse schemas (`systems: [ch, cs]`); the OS-OPT row is the round's TC-ING-01 result. Plans: plans/ing02-M.yaml
and plans/ing02-S.yaml, run as a post-plan on a round's stack and load (operations.md, TC-ING-02).
"""
from __future__ import annotations

import os
import time

from ..context import dataset, files_for
from ..rundir import write_json
from .ingest import SIGNAL

DEFAULT_TARGETS = ["logs", "spans"]


def _per_target(recs: list, targets: list, t0: float) -> dict:
    per = {}
    for t in targets:
        mine = [r for r in recs if r.get("target") == t]
        end = max([r["t"] for r in mine] or [t0])
        ok = [r for r in mine if r.get("status") == 200 and not r.get("error")]
        rows = sum(r.get("rows", 0) for r in ok)
        secs = round(end - t0, 3)
        per[t] = {"target": t, "rows": rows, "seconds": secs, "rows_per_s": rows / secs if secs else 0.0,
                  "requests": len(mine), "errors": len(mine) - len(ok),
                  "doc_bytes": sum(r.get("bytes", 0) for r in ok),
                  "bulk_bytes": sum(r.get("raw_bytes", 0) for r in ok)}
    return per


def comparison(os_ing: dict | None, ch_parquet: dict | None, ch_ndjson_rps: float | None, prices: dict,
               system: str = "ch") -> dict:
    """The three rows of the reading and the two ratios. Rates are the scored targets' rows/s; system: the
    ClickHouse schema (its rows are labelled ch, its prices are the ClickHouse nodes')."""
    def usd(sys_, rps):
        p = prices.get(sys_)
        return (p / 3600 * 1e9 / rps) if p and rps else None
    os_rps = (os_ing or {}).get("rows_per_s") or None
    pq_rps = (ch_parquet or {}).get("rows_per_s") or None
    rows = [{"row": "os_ndjson", "system": "os", "format": "NDJSON _bulk", "test": "TC-ING-01", "rows_per_s": os_rps,
             "usd_per_1b_rows": usd("os", os_rps), "load_path": ((os_ing or {}).get("targets") or {}).get(
                 "logs", {}).get("load_path", {}).get("path") if os_ing else None},
            {"row": "ch_ndjson", "system": "ch", "format": "NDJSON JSONEachRow", "test": "TC-ING-02",
             "rows_per_s": ch_ndjson_rps, "usd_per_1b_rows": usd("ch", ch_ndjson_rps)},
            {"row": "ch_parquet", "system": "ch", "format": "Parquet", "test": "TC-ING-01", "rows_per_s": pq_rps,
             "usd_per_1b_rows": usd("ch", pq_rps)}]
    return {"rows": rows,
            "ch_ndjson_over_ch_parquet": (ch_ndjson_rps / pq_rps) if ch_ndjson_rps and pq_rps else None,
            "os_over_ch_ndjson": (os_rps / ch_ndjson_rps) if os_rps and ch_ndjson_rps else None,
            "missing": [r["row"] for r in rows if not r["rows_per_s"]]}


def _load(env, ds, targets, db, conc, bulk_mb, pb, out_dir, deadline=None, system="ch"):
    from ..loaders import multi
    files = {t: files_for(ds, SIGNAL[t]) for t in targets}
    t0 = time.time()
    res = multi.run(env, system, files, conc, out_dir, bulk_mb=bulk_mb, rows_of=multi.rows_by_file(ds), prebuilt=None,
                    deadline=deadline, extra={"ch_format": "ndjson", "database": db})
    bad = [w for w in res["workers"] if w.get("error") or w.get("failed")] + \
        [c for c, rc in res["rc"].items() if rc != 0]
    return t0, time.time(), res, bad


def run_ingest_ndjson(ctx) -> dict:
    from .. import rowcheck
    from ..loaders import ch_ndjson as N
    from ..loaders import multi
    from ..loaders.ch_insert import database
    if ctx.system not in ("ch", "cs"):
        return {"status": "skipped", "note": "TC-ING-02 runs on ClickHouse; the OS-OPT row is TC-ING-01"}
    system = ctx.system
    p, env = ctx.params, ctx.env
    tier = p.get("tier") or ctx.plan.tier
    targets = list(p.get("targets") or DEFAULT_TARGETS)
    ds = dataset(env, tier)
    env["_dataset_manifest"] = ds["manifest"]
    ls = env.get("loader") or {}
    lp = multi.load_path(env, ds, "os", ls)            # OS-OPT's frozen setting and body source (D-70)
    conc = int(p.get("conc") or lp["conc"])
    bulk_mb = float(lp["bulk_mb"])
    pb = None                       # always built from the Parquet files (the pre-built bodies hold OS-OPT documents)
    db = N.scratch_db(database(env, system))
    out = {"tier": tier, "targets": {}, "database": db, "conc": conc, "bulk_mb": bulk_mb, "system": system,
           "body_source": "parquet", "setting_from": "OS-OPT TC-ING-01 loader setting",
           "insert_settings": N.json_settings(env), "steps": []}
    root = os.path.join(ctx.ad, "load")
    try:
        N.drop_scratch(env, db)
        N.ensure_scratch(env, db, targets, system)
        t0, t1, res, bad = _load(env, ds, targets, db, conc, bulk_mb, pb, root, system=system)
        if bad:
            raise RuntimeError("TC-ING-02 load: a client loader failed: %s" % str(bad)[:800])
        recs = multi._records(root, "ch")
        out["targets"] = _per_target(recs, targets, t0)
        out["wall_s"] = round(t1 - t0, 3)
        out["window"] = multi.summarize(root, "ch", t0, t1)
        checks = {}
        exp = rowcheck.expected(ds, sorted({SIGNAL[t] for t in targets}))
        for t in targets:
            got = rowcheck.read_ch(env, system, t, db=db)
            ok, diff = rowcheck.compare(exp[SIGNAL[t]], got)
            checks[t] = {"equal": ok, "engine": got, "expected": exp[SIGNAL[t]], "diff": diff}
        write_json(os.path.join(ctx.ad, "load-check.json"), {"tier": tier, "manifest": ds.get("manifest_path"),
                                                              "check": "row check (obench.rowcheck)",
                                                              "database": db, "targets": checks})
        out["identity"] = {t: c["equal"] for t, c in checks.items()}
        rows = sum(out["targets"][t]["rows"] for t in targets)
        secs = max(out["targets"][t]["seconds"] for t in targets) if targets else 0.0
        out.update(rows=rows, seconds=secs, rows_per_s=rows / secs if secs else 0.0,
                   doc_mb_per_s=sum(v["doc_bytes"] for v in out["targets"].values()) / secs / 1e6 if secs else 0.0,
                   bulk_mb_per_s=sum(v["bulk_bytes"] for v in out["targets"].values()) / secs / 1e6 if secs else 0.0)
        # the optional second reading: other inserts-in-flight values, time-boxed, each on a fresh scratch database
        ramp, step = float(p.get("ramp_s", 120)), float(p.get("step_s", 600))
        for c in p.get("extra_conc") or []:
            sd = os.path.join(root, "conc-%d" % int(c))
            N.drop_scratch(env, db)
            N.ensure_scratch(env, db, targets, system)
            start = time.time()
            s0, s1, _, sbad = _load(env, ds, targets, db, int(c), bulk_mb, pb, sd, deadline=start + ramp + step,
                                    system=system)
            w = multi.summarize(sd, "ch", start + ramp, start + ramp + step)
            out["steps"].append({"conc": int(c), "rows_per_s": w["rows_per_s"], "mb_per_s": w["mb_per_s"],
                                 "client_cpu_max_avg_pct": w["client_cpu_max_avg_pct"], "errors": w["errors"],
                                 "latency_s": w["latency_s"], "failed": bool(sbad)})
    finally:
        if not p.get("keep_scratch"):
            try:
                N.drop_scratch(env, db)
                out["scratch_dropped"] = True
            except Exception as e:  # noqa: BLE001  recorded; the next run drops it before loading
                out["scratch_dropped"] = False
                out["scratch_drop_error"] = str(e)[:300]
    try:
        from ..prepare import sut_prices
        prices = sut_prices(env)
    except Exception:  # noqa: BLE001  no price list: the cost cells stay empty
        prices = {}
    out["comparison"] = comparison(ctx.result_of("TC-ING-01", "os"), ctx.result_of("TC-ING-01", system),
                                   out.get("rows_per_s"), prices, system)
    out["status"] = "ok" if out.get("identity") and all(out["identity"].values()) else "fail"
    return out

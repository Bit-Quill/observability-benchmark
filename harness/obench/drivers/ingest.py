# SPDX-License-Identifier: Apache-2.0
"""TC-ING-01 bulk ingest (and load prerequisites) with the G-03 identity check; TC-STO-01 storage."""
from __future__ import annotations

import os

from .. import backends
from ..context import dataset, files_for
from ..rundir import write_json

SIGNAL = {"logs": "logs", "qlogs": "logs", "spans": "spans"}
DEFAULT_TARGETS = {"os": ["logs", "spans", "qlogs"], "ch": ["logs", "spans"]}


def identity_equal(manifest_checksums: dict, got: dict) -> tuple:
    """Every checksum of the manifest equals the engine's value (count plus content sums, test-plan section 4)."""
    diff = {k: {"manifest": v, "engine": got.get(k)} for k, v in (manifest_checksums or {}).items()
            if got.get(k) is None or int(got.get(k)) != int(v)}
    return (not diff and bool(manifest_checksums)), diff


def _normalize_load_stats(st: dict, ident: dict) -> None:
    """Fill the contract keys (rows, seconds, errors, rejected) from the engine loaders' own statistics."""
    tot = st.get("totals") or {}
    st.setdefault("rows", int(tot.get("docs") or ident.get("count") or 0))
    st.setdefault("seconds", float(st.get("wall_s") or 0.0))
    if not isinstance(st.get("errors"), (int, float)):
        st["errors"] = int(tot.get("item_errors") or 0) + (len(st["errors"]) if isinstance(st.get("errors"), list) else 0)
    st.setdefault("rejected", int(tot.get("retries_429") or 0) + int(tot.get("item_retries_429") or 0))
    if st["seconds"]:
        st.setdefault("rows_per_s", st["rows"] / st["seconds"])


def _load_concurrent(env: dict, system: str, ds: dict, targets: list, out_dir: str, ls: dict) -> dict:
    """All targets at once from every client at the frozen loader setting (env `loader`: os_procs / ch_procs =
    requests in flight in total, bulk_mb); per target: rows, seconds from the load start to its last request,
    errors and 429s, from the per-request records."""
    import json
    import time

    from ..loaders import multi
    from ..loaders.ch_insert import ChLoader
    from ..loaders.os_bulk import OsLoader
    if system == "os":
        for t in targets:
            OsLoader().ensure_index(env, t)
    else:
        for t in targets:
            ChLoader().ensure_schema(env, t)
    lp = multi.load_path(env, ds, system, ls)        # pre-built or Parquet path and its setting (D-70)
    conc = lp["conc"]
    files = {t: files_for(ds, SIGNAL[t]) for t in targets}
    t0 = time.time()
    res = multi.run(env, system, files, conc, out_dir, bulk_mb=lp["bulk_mb"],
                    rows_of=multi.rows_by_file(ds), prebuilt=lp["prebuilt"])
    wall = time.time() - t0
    bad = [w for w in res["workers"] if w.get("error") or w.get("failed")] + \
        [c for c, rc in res["rc"].items() if rc != 0]
    if bad:
        raise RuntimeError("concurrent load: a client loader failed: %s" % json.dumps(bad, default=str)[:800])
    recs = multi._records(out_dir, system)
    from ..env import names
    nm = names(env)
    key = {"logs": "os_logs", "spans": "os_spans", "qlogs": "os_qlogs"}
    per = {}
    for t in targets:
        mine = [r for r in recs if (r.get("index") == nm[key[t]] if system == "os" else r.get("target") == t)]
        end = max([r["t"] for r in mine] or [t0])
        if system == "os":
            rows = sum(r["docs"] - r.get("items_429", 0) - r.get("items_err", 0) for r in mine if r.get("code") == 200)
            errs = sum(r.get("items_err", 0) + (0 if r.get("code") in (200, 429) else 1) for r in mine)
            rej = sum((1 if r.get("code") == 429 else 0) + r.get("items_429", 0) for r in mine)
        else:
            rows = sum(r.get("rows", 0) for r in mine if r.get("status") == 200 and not r.get("error"))
            errs = sum(1 for r in mine if r.get("status") != 200 or r.get("error"))
            rej = 0
        per[t] = {"system": system, "target": t, "rows": rows, "seconds": round(end - t0, 3), "errors": errs,
                  "rejected": rej, "requests": len(mine), "concurrent": True, "conc": conc,
                  "bulk_mb": lp["bulk_mb"], "clients": res["clients"], "worker_rc": res["rc"],
                  "prebuilt": lp["path"] == "prebuilt",
                  "load_path": {k: v for k, v in lp.items() if k != "prebuilt"}}
    # every ambiguous request (no response, 5xx) and how it was resolved (D-69)
    for w in res["workers"]:
        for pf in w.get("per_file") or []:
            if not isinstance(pf, dict) or not pf.get("ambiguous"):
                continue
            t = pf.get("target") or next((x for x in targets if nm[key[x]] == pf.get("index")), None)
            if t in per:
                per[t].setdefault("ambiguous", []).extend(dict(a, file=pf.get("file")) for a in pf["ambiguous"])
    for t in targets:
        per[t]["ambiguous_requests"] = len(per[t].get("ambiguous") or [])
    if system == "os":
        from ..backends.ppl import os_http
        from ..tuning import os_after_load
        for t in targets:
            os_after_load(env, nm[key[t]])          # T1 load candidates: e.g. refresh_interval back to its default
            os_http(env).json("POST", "/%s/_refresh" % nm[key[t]], timeout_s=600)
    with open(os.path.join(out_dir, "concurrent-load.json"), "w") as f:
        json.dump({"wall_s": wall, "targets": per, "setting": ls,
                   "load_path": {k: v for k, v in lp.items() if k != "prebuilt"}}, f, indent=1, default=str)
    per["_wall_s"] = wall
    return per


def load_targets(ctx, tier: str, targets: list, env: dict | None = None) -> dict:
    env = env or ctx.env
    ds = dataset(env, tier)
    env["_dataset_manifest"] = ds["manifest"]
    loader = backends.make_loader(env, ctx.system)
    per, checks = {}, {}
    dropped = []
    drop = getattr(loader, "drop", None)
    if drop and env.get("kind") != "fake":
        # the targets of a round have fixed names; drop leftovers of an earlier run so the load starts empty
        dropped = [drop(env, t) for t in targets]
    else:
        dropped = []
    ls = env.get("loader") or {}
    if getattr(ctx, "live", None) is not None:
        from ..context import files_for as _ff
        from ..loaders.multi import rows_by_file
        rb = rows_by_file(ds)
        ctx.live.load(sum(rb.get(f, 0) for t in targets for f in _ff(ds, SIGNAL[t])), os.path.join(ctx.ad, "load"))
    if ls.get("concurrent_targets") and env.get("kind") != "fake":
        per = _load_concurrent(env, ctx.system, ds, targets, os.path.join(ctx.ad, "load"), ls)
    wall = per.pop("_wall_s", None)
    for t in targets:
        if t in per:
            st = per[t]
        else:
            files = files_for(ds, SIGNAL[t])
            tdir = os.path.join(ctx.ad, "load", t)
            os.makedirs(tdir, exist_ok=True)
            st = loader.load(env, ds["manifest"], t, files, tdir)
            per[t] = st
        ident = loader.identity(env, t)
        _normalize_load_stats(st, ident)
        ok, diff = identity_equal((ds["manifest"].get("checksums") or {}).get(SIGNAL[t]), ident)
        checks[t] = {"equal": ok, "engine": ident, "diff": diff}
    write_json(os.path.join(ctx.ad, "load-check.json"), {"tier": tier, "manifest": ds.get("manifest_path"),
                                                          "targets": checks})
    return {"tier": tier, "targets": per, "identity": {t: c["equal"] for t, c in checks.items()},
            "loader": loader, "dropped_before_load": dropped, "concurrent_wall_s": wall}


def run_ingest(ctx) -> dict:
    p = ctx.params
    targets = (p.get("targets") or DEFAULT_TARGETS).get(ctx.system, DEFAULT_TARGETS[ctx.system])
    ctx.env["load_params"] = dict(p.get("load_params") or {})
    r = load_targets(ctx, p.get("tier") or ctx.plan.tier, targets)
    r.pop("loader")
    scored = [t for t in (p.get("scored_targets") or ["logs", "spans"]) if t in r["targets"]]
    rows = sum(r["targets"][t]["rows"] for t in scored)
    if r.get("concurrent_wall_s") is not None:
        # all targets load at once: the scored rate is the scored rows over the time until the last scored
        # target finished; the rate over every target (OS-OPT also loads qlogs) is reported beside it
        secs = max(r["targets"][t]["seconds"] for t in scored) if scored else 0.0
        all_rows = sum(v["rows"] for v in r["targets"].values())
        r["all_targets_rows_per_s"] = all_rows / r["concurrent_wall_s"] if r["concurrent_wall_s"] else 0.0
        r["loader_setting"] = dict(ctx.env.get("loader") or {})
    else:
        secs = sum(r["targets"][t]["seconds"] for t in scored)
    r.update(scored_targets=scored, rows=rows, seconds=secs, rows_per_s=rows / secs if secs else 0.0,
             prereq=ctx.step.prereq, status="ok" if all(r["identity"].values()) else "fail")
    return r


def run_storage(ctx) -> dict:
    p = ctx.params
    targets = (p.get("targets") or DEFAULT_TARGETS).get(ctx.system, DEFAULT_TARGETS[ctx.system])
    ds = dataset(ctx.env, p.get("tier") or ctx.plan.tier)
    ctx.env["_dataset_manifest"] = ds["manifest"]
    out = {}
    for t in targets:
        s = backends.storage(ctx.env, ctx.system, t)
        sig = SIGNAL[t]
        parquet = sum(f.get("bytes", 0) for f in ds["manifest"].get("files", []) if f.get("signal") == sig)
        rows = s.get("rows") or 0
        s["bytes_per_row"] = s["bytes"] / rows if rows else None
        s["ratio_vs_parquet"] = s["bytes"] / parquet if parquet else None
        raw = (ds["manifest"].get("raw_bytes") or {}).get(sig)
        s["ratio_vs_raw_json"] = s["bytes"] / raw if raw else None
        out[t] = s
    return {"targets": out, "status": "ok"}

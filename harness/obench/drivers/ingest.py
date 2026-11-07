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
    for t in targets:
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
            "loader": loader, "dropped_before_load": dropped}


def run_ingest(ctx) -> dict:
    p = ctx.params
    targets = (p.get("targets") or DEFAULT_TARGETS).get(ctx.system, DEFAULT_TARGETS[ctx.system])
    ctx.env["load_params"] = dict(p.get("load_params") or {})
    r = load_targets(ctx, p.get("tier") or ctx.plan.tier, targets)
    r.pop("loader")
    scored = [t for t in (p.get("scored_targets") or ["logs", "spans"]) if t in r["targets"]]
    rows = sum(r["targets"][t]["rows"] for t in scored)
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

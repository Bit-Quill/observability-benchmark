# SPDX-License-Identifier: Apache-2.0
"""Per-round context derived from env.json and the plan: target names, dataset manifest, literal pools."""
from __future__ import annotations

import json
import os
import re

from . import render
from .backends import fake


def _short(run_id: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (run_id or "dry").lower())[-8:] or "dry"


def targets_for(env: dict, round_no: int, suffix: str | None = None, run_id: str | None = None) -> dict:
    """Index/table names of one load. env["round_targets"]["<round>"] (or ["<suffix>"]) wins; otherwise names are
    built from the run id and round, so every load gets new names and no load can read another load's data."""
    rt = env.get("round_targets") or {}
    key = suffix or str(round_no)
    if key in rt:
        out = {k: v for k, v in rt[key].items() if k not in ("os_qlogs", "os_qlogs_tpl")}
    else:
        tag = "%s-r%d%s" % (_short(run_id or env.get("run_id")), round_no, ("-" + suffix) if suffix else "")
        out = {"os_logs": "obench-logs-" + tag, "os_spans": "obench-spans-" + tag,
               "clickhouse_database": "obench_" + tag.replace("-", "_")}
    out["clickstack_database"] = out["clickhouse_database"] + "_cs"
    from . import oslayout
    lg = oslayout.name_of(env)
    if lg:                       # D-299, D-367: the daily alias over the day indices, or the ch-exact index
        out["os_logs"] = lg
        out["os_logs_layout"] = oslayout.of(env)   # D-303, D-367: render gives the logs texts the layout's form
    from .osspans import spans_name
    sp = spans_name(env)
    if sp:                       # D-320: the Improved spans index's own name (loaded beside the current spans index)
        out["os_spans"] = sp
    if env.get("workload") == "w2":      # D-308: the W2 index and database (round_targets may name them)
        from . import w2schema
        base = {"os_logs": out["os_logs"], "ch_database": out["clickhouse_database"]}
        out["os_w2"] = out.get("os_w2") or w2schema.os_index(base)
        out["w2_database"] = out.get("w2_database") or w2schema.database(base)
    return out


def dataset(env: dict, tier: str) -> dict:
    # D-308: a W2 run reads env `datasets_w2` (the W2 datasets per tier), never the W1 datasets
    ds = (env.get("datasets_w2" if env.get("workload") == "w2" else "datasets") or {}).get(tier)
    if not ds:
        raise KeyError("env.json has no dataset for tier %s" % tier)
    man = ds.get("manifest_doc")
    if man is None:
        with open(ds["manifest"], encoding="utf-8") as f:
            man = json.load(f)
    return {"tier": tier, "manifest": man, "root": ds.get("root", ""), "pools": ds.get("pools"),
            "manifest_path": ds.get("manifest")}


def pools(env: dict, params: dict, tier: str) -> render.Pools:
    spec = params.get("pools") or {}
    ds = (env.get("datasets_w2" if env.get("workload") == "w2" else "datasets") or {}).get(tier) or {}   # D-308
    p = ds.get("pools")
    if p and os.path.exists(p):
        pl = render.Pools.from_file(spec, p)
        # D-98: windowed pools of a dataset generated before they existed, in a separate document (the dataset's own
        # pools.json stays unchanged); its keys are added, never replace a key of pools.json
        ov = ds.get("pools_overlay")
        if ov:
            with open(ov, encoding="utf-8") as f:
                extra = json.load(f)
            for k, v in extra.items():
                if k != "_meta":
                    pl.doc.setdefault(k, v)
        return pl
    if env.get("kind") == "fake" or not p:
        return render.Pools(spec, fake.make_pools(params))
    raise FileNotFoundError("pools file %s for tier %s not found" % (p, tier))


def render_context(env: dict, plan, cat, round_no: int, suffix: str | None = None, tier: str | None = None,
                   run_id: str | None = None) -> render.RenderContext:
    tier = tier or plan.tier
    return render.RenderContext(params=cat.params, pools=pools(env, cat.params, tier),
                                targets=targets_for(env, round_no, suffix, run_id),
                                os_size_limit=int(env.get("os_size_limit", 10000)), ranks=query_ranks(cat))


def query_ranks(cat) -> dict:
    """D-94: rank of every query for the unique-text layout: the scored catalog ids sorted, then plan-local extra
    queries sorted (so a plan's extra queries never move a catalog query's executions), then the unscored catalog ids
    sorted (catalog `scored: false`, after every other rank, so adding one moves no other query's executions)."""
    ids = list(cat.queries)
    own = [q for q in ids if not str(getattr(cat.queries[q], "source_file", "")).startswith("plan:")]
    late = sorted(q for q in own if getattr(cat.queries[q], "scored", True) is False)
    own = sorted(q for q in own if q not in set(late))
    extra = sorted(q for q in ids if q not in set(own) and q not in set(late))
    return {q: n for n, q in enumerate(own + extra + late)}


def files_for(ds: dict, signal: str) -> list:
    root = ds.get("root", "").rstrip("/")
    return [(root + "/" + f["path"]) if root else f["path"] for f in ds["manifest"].get("files", [])
            if f.get("signal") == signal]

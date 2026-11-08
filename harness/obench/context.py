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
        return dict(rt[key])
    tag = "%s-r%d%s" % (_short(run_id or env.get("run_id")), round_no, ("-" + suffix) if suffix else "")
    return {"os_logs": "obench-logs-" + tag, "os_spans": "obench-spans-" + tag, "os_qlogs": "obench-qlogs-" + tag,
            "clickhouse_database": "obench_" + tag.replace("-", "_")}


def dataset(env: dict, tier: str) -> dict:
    ds = (env.get("datasets") or {}).get(tier)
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
    ds = (env.get("datasets") or {}).get(tier) or {}
    p = ds.get("pools")
    if p and os.path.exists(p):
        return render.Pools.from_file(spec, p)
    if env.get("kind") == "fake" or not p:
        return render.Pools(spec, fake.make_pools(params))
    raise FileNotFoundError("pools file %s for tier %s not found" % (p, tier))


def render_context(env: dict, plan, cat, round_no: int, suffix: str | None = None, tier: str | None = None,
                   run_id: str | None = None) -> render.RenderContext:
    tier = tier or plan.tier
    return render.RenderContext(params=cat.params, pools=pools(env, cat.params, tier),
                                targets=targets_for(env, round_no, suffix, run_id),
                                os_size_limit=int(env.get("os_size_limit", 10000)))


def files_for(ds: dict, signal: str) -> list:
    root = ds.get("root", "").rstrip("/")
    return [(root + "/" + f["path"]) if root else f["path"] for f in ds["manifest"].get("files", [])
            if f.get("signal") == signal]

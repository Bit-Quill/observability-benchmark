# SPDX-License-Identifier: Apache-2.0
"""G-15 template re-test: create indices from the unmodified AWS OpenTelemetry logs/traces templates on the build
under test, load the repro data set into them, flush, and record shard states, cluster health and the PPL row
count against the manifest. Reported, not blocking. The indices are deleted afterwards.

The load names the index layout of the dataset it loads (D-164, `dataset_layout`): `typed` for a manifest with
`attribute_types`, `legacy` for one without (the committed v3 sample). The run's own layout does not bind it: G-15
creates its own indices, from the AWS templates, and loads its own dataset. The templates have one body for both
layouts and the AWS template documents (`otel-logs`, `otel-spans`) write every attribute value as its captured string
in both, so the layout changes no byte that is sent; it is resolved from the manifest, given to every bulk file
(a bulk file without one raises) and recorded as `layout`.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..backends.ppl import PplBackend, os_http
from ..env import REPO, env_accounts

TEMPLATES = {"logs": ("otel-logs-optimized", "otel-logs-template.json", "otel-logs"),
             "spans": ("otel-traces-optimized", "otel-traces-template.json", "otel-spans")}


def dataset_layout(manifest, dataset: str) -> str:
    """The index layout of the dataset G-15 loads (osmapping.layout_of of its manifest, D-164); a dataset without a
    readable manifest raises instead of taking a default."""
    from .. import osmapping
    if not isinstance(manifest, dict):
        raise RuntimeError("G-15: %s has no readable manifest, so its index layout is unknown (D-164)" % dataset)
    return osmapping.layout_of(manifest)


def retest(env: dict, out_dir: str, dataset: str, data_dir: str | None = None) -> dict:
    from ..loaders.dataset import fetch_dataset, files_for
    from ..loaders.os_bulk import _bulk_file
    http = os_http(env)
    sd = REPO / "schemas" / "opensearch"
    data_dir = data_dir or f"/opt/obench/data/{dataset.rstrip('/').split('/')[-1]}"
    man = fetch_dataset(env, dataset, data_dir)["manifest"]
    lay = dataset_layout(man, dataset)
    out = {"gate": "G-15", "dataset": dataset, "layout": lay, "indices": {}}
    suffix = f"g15-{int(time.time())}"
    external = bool(env["os"].get("external"))
    if external:
        out["note"] = ("external domain (D-171): no index template is created or deleted on a domain that is not ours "
                       "(a template would also apply to its owner's indices); each G-15 index is created with the "
                       "template's own settings and mappings in its create request instead")
    for sig, (tname, tfile, shape) in TEMPLATES.items():
        tpl = json.loads((sd / tfile).read_text())
        settings = {"index.number_of_shards": int(env["os"]["count"]), "index.number_of_replicas": 0}
        if external:
            rec = {"template_put": "not created (external domain)"}
            body = {"settings": dict((tpl.get("template") or {}).get("settings") or {}, **settings),
                    "mappings": (tpl.get("template") or {}).get("mappings") or {}}
        else:
            code, j = http.json("PUT", f"/_index_template/{tname}", tpl)
            rec = {"template_put": code}
            body = {"settings": settings}
        pattern = tpl["index_patterns"][0]
        idx = pattern.replace("*", suffix)
        code, j = http.json("PUT", f"/{idx}", body)
        rec["create"] = {"status": code, "error": j.get("error") if isinstance(j, dict) else None}
        if 200 <= code < 300:       # OsHttp.json returns 0 on a transport error
            loads = [_bulk_file((f, shape, idx, http.endpoint, env["region"],
                                 {"layout": lay, **getattr(http, "auth_opts", dict)()}))
                     for f in files_for(data_dir, man, sig)]
            rec["load"] = {k: sum(x[k] for x in loads) for k in ("docs", "item_errors", "retries_429")}
            rec["flush"] = http.json("POST", f"/{idx}/_flush", timeout_s=300)[0]
            time.sleep(15)
            rec["shards"] = http.json("GET", f"/_cat/shards/{idx}?format=json&h=shard,prirep,state,docs,"
                                             "unassigned.reason")[1]
            rec["health"] = http.json("GET", f"/_cluster/health/{idx}")[1]
            r = PplBackend(env, http).execute(f"source={idx} | stats count() as n", timeout_s=120, query_id="g15")
            rec["ppl_count"] = r.rows[0][0] if r.status == "ok" and r.rows else r.error
            rec["manifest_rows"] = man["checksums"][sig]["count"]
            rec["all_started"] = isinstance(rec["shards"], list) and all(s.get("state") == "STARTED"
                                                                          for s in rec["shards"])
        http.json("DELETE", f"/{idx}")
        if not external:
            http.json("DELETE", f"/_index_template/{tname}")
        out["indices"][idx] = rec
    out["templates_ok"] = all(r.get("all_started") and r.get("ppl_count") == r.get("manifest_rows")
                              for r in out["indices"].values())
    d = Path(out_dir) / "compat"
    d.mkdir(parents=True, exist_ok=True)
    from ..redact import scrub
    (d / "template-retest.json").write_text(json.dumps(scrub(out, env_accounts(env)), indent=1, default=str))
    out["pass"] = True
    return out

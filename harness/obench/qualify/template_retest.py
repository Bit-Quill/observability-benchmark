# SPDX-License-Identifier: Apache-2.0
"""G-15 template re-test: create indices from the unmodified AWS OpenTelemetry logs/traces templates on the build
under test, load the repro data set into them, flush, and record shard states, cluster health and the PPL row
count against the manifest. Reported, not blocking. The indices are deleted afterwards.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..backends.ppl import PplBackend, os_http
from ..env import REPO, env_accounts

TEMPLATES = {"logs": ("otel-logs-optimized", "otel-logs-template.json", "otel-logs"),
             "spans": ("otel-traces-optimized", "otel-traces-template.json", "otel-spans")}


def retest(env: dict, out_dir: str, dataset: str, data_dir: str | None = None) -> dict:
    from ..loaders.dataset import fetch_dataset, files_for
    from ..loaders.os_bulk import _bulk_file
    http = os_http(env)
    sd = REPO / "schemas" / "opensearch"
    data_dir = data_dir or f"/opt/obench/data/{dataset.rstrip('/').split('/')[-1]}"
    man = fetch_dataset(env, dataset, data_dir)["manifest"]
    out = {"gate": "G-15", "dataset": dataset, "indices": {}}
    suffix = f"g15-{int(time.time())}"
    for sig, (tname, tfile, shape) in TEMPLATES.items():
        code, j = http.json("PUT", f"/_index_template/{tname}", json.loads((sd / tfile).read_text()))
        pattern = json.loads((sd / tfile).read_text())["index_patterns"][0]
        idx = pattern.replace("*", suffix)
        rec = {"template_put": code}
        code, j = http.json("PUT", f"/{idx}", {"settings": {"index.number_of_shards": int(env["os"]["count"]),
                                                             "index.number_of_replicas": 0}})
        rec["create"] = {"status": code, "error": j.get("error") if isinstance(j, dict) else None}
        if 200 <= code < 300:       # OsHttp.json returns 0 on a transport error
            loads = [_bulk_file((f, shape, idx, http.endpoint, env["region"])) for f in files_for(data_dir, man, sig)]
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

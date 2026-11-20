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
import re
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
    from ..loaders.dataset import fetch_dataset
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
        _one(env, http, out, sd, sig, tname, tfile, shape, suffix, external, data_dir, man, lay)
    out["templates_ok"] = all(r.get("all_started") and r.get("ppl_count") == r.get("manifest_rows")
                              for r in out["indices"].values())
    d = Path(out_dir) / "compat"
    d.mkdir(parents=True, exist_ok=True)
    from ..redact import scrub
    (d / "template-retest.json").write_text(json.dumps(scrub(out, env_accounts(env)), indent=1, default=str))
    out["pass"] = True
    return out


def _one(env, http, out, sd, sig, tname, tfile, shape, suffix, external, data_dir, man, lay):
    """One template: create its index, load, flush and read it, and (D-175) always delete the index and, on a domain
    of the stack, the template in `finally`: a load or read that raises no longer leaves them behind. The record is
    stored before the error is raised again, so a failed G-15 still shows what it did."""
    from ..loaders.dataset import files_for
    from ..loaders.os_bulk import _bulk_file
    tpl = json.loads((sd / tfile).read_text())
    idx = tpl["index_patterns"][0].replace("*", suffix)
    rec = {}
    out["indices"][idx] = rec
    try:
        settings = {"index.number_of_shards": int(env["os"]["count"]), "index.number_of_replicas": 0}
        if external:
            rec["template_put"] = "not created (external domain)"
            body = {"settings": dict((tpl.get("template") or {}).get("settings") or {}, **settings),
                    "mappings": (tpl.get("template") or {}).get("mappings") or {}}
        else:
            code, j = http.json("PUT", f"/_index_template/{tname}", tpl)
            rec["template_put"] = code
            body = {"settings": settings}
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
    except Exception as e:
        rec["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])
        raise
    finally:
        rec["deleted"] = http.json("DELETE", f"/{idx}")[0]
        if not external:
            http.json("DELETE", f"/_index_template/{tname}")


G15_INDEX = re.compile(r"^otel-(?:logs|traces)-g15-[0-9]+$")


def leftovers(env: dict, drop: bool = False) -> dict:
    """D-175: the G-15 indexes (`otel-logs-g15-<t>`, `otel-traces-g15-<t>`) left on the run's domain by a G-15 that
    stopped before its cleanup; with `drop`, each is deleted (only names of exactly that form). Nothing else is read
    or changed."""
    http = os_http(env)
    code, rows = http.json("GET", "/_cat/indices/otel-*-g15-*?format=json&h=index,docs.count&expand_wildcards=all")
    found = sorted(r["index"] for r in (rows if isinstance(rows, list) else []) if G15_INDEX.match(r.get("index", "")))
    out = {"status": code, "found": found, "deleted": {}}
    if drop:
        for ix in found:
            out["deleted"][ix] = http.json("DELETE", "/" + ix)[0]
    return out


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="obench.qualify.template_retest",
                                 description="list (default) or drop the G-15 indexes left on the run's domain")
    ap.add_argument("leftovers", choices=["leftovers"])
    ap.add_argument("--env", required=True, help="the run env (e.g. ~/run/env-run.json on a client)")
    ap.add_argument("--drop", action="store_true", help="delete them (otel-logs-g15-<t>, otel-traces-g15-<t> only)")
    a = ap.parse_args(argv)
    env = json.loads(Path(a.env).expanduser().read_text())
    r = leftovers(env, a.drop)
    print(json.dumps(r, indent=1))
    return 0 if r["status"] == 200 and all(200 <= c < 300 or c == 404 for c in r["deleted"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())

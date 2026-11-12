# SPDX-License-Identifier: Apache-2.0
"""Scan the data loaded on a stack for capture-host identity (D-72): every OpenSearch index and ClickHouse table of
the benchmark, on client A of the stack.

    python -m obench.campaign.datascan --env ~/run/env-run.json [--known-file FILE] [--sample 200]

Per OpenSearch index (not dot-prefixed): docs, creation time, and the number of documents whose resource
`cloud.account.id` is one of the known account ids (term query on `resource_attributes.cloud.account.id` and
`resource.attributes.cloud.account.id`), plus a sample of `--sample` documents whose resource `cloud.account.id`
is anything but the generator placeholder. Per ClickHouse table with a `ResourceAttributes` column (on every replica):
rows and the rows whose `cloud.account.id` is neither empty nor the placeholder. A target with any such row is listed
in `old`. Known ids are read from a file (one per line) so they never appear on a command line; they are never
printed. Read-only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

PLACEHOLDER = "000000000000"
OS_FIELDS = ("resource_attributes.cloud.account.id", "resource.attributes.cloud.account.id")


def _acct_of(src: dict):
    for k in ("resource_attributes", "resource.attributes"):
        ra = src.get(k)
        if isinstance(ra, dict):
            v = ra.get("cloud.account.id")
            if v is None and isinstance(ra.get("cloud"), dict):
                v = (ra["cloud"].get("account") or {}).get("id")
            if v is not None:
                return str(v)
    return None


def scan_os(o, known, sample=200) -> dict:
    code, idx = o.json("GET", "/_cat/indices?format=json")
    out = {}
    if code != 200 or not isinstance(idx, list):
        return {"_error": "cat indices http %s" % code}
    for i in sorted(x["index"] for x in idx if not x["index"].startswith(".")):
        rec = {"docs": None, "created": None, "known_hits": 0, "sample": 0, "sample_bad": 0}
        c, st = o.json("GET", "/%s/_settings" % i)
        try:
            cd = int(st[i]["settings"]["index"]["creation_date"]) / 1000
            rec["created"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(cd))
        except (KeyError, TypeError, ValueError):
            pass
        c, n = o.json("GET", "/%s/_count" % i)
        rec["docs"] = (n or {}).get("count") if c == 200 else None
        if known:
            q = {"query": {"bool": {"should": [{"terms": {f: list(known)}} for f in OS_FIELDS],
                                    "minimum_should_match": 1}}}
            c, n = o.json("POST", "/%s/_count" % i, json.dumps(q).encode())
            rec["known_hits"] = (n or {}).get("count") if c == 200 else "http %s" % c
        c, r = o.json("POST", "/%s/_search" % i, json.dumps({"size": sample, "_source": ["resource_attributes",
                                                                                         "resource.attributes"]}).encode())
        for h in ((r or {}).get("hits") or {}).get("hits") or [] if c == 200 else []:
            v = _acct_of(h.get("_source") or {})
            rec["sample"] += 1
            if v is not None and v != PLACEHOLDER:
                rec["sample_bad"] += 1
        out[i] = rec
    return out


def scan_ch(h, cluster) -> dict:
    q = ("SELECT database, table FROM clusterAllReplicas('%s', system.columns) WHERE name = 'ResourceAttributes' "
         "AND database NOT IN ('system') GROUP BY database, table ORDER BY database, table FORMAT TSV" % cluster)
    st, c, *_ = h.post(q)
    if st != 200:
        return {"_error": "columns http %s" % st}
    out = {}
    for line in c.decode().splitlines():
        if not line.strip():
            continue
        db, t = line.split("\t")
        if t.endswith("_local"):
            src = "clusterAllReplicas('%s', `%s`.`%s`)" % (cluster, db, t)
        else:
            continue                      # Distributed tables read the local ones
        st, c, *_ = h.post("SELECT count(), countIf(ResourceAttributes['cloud.account.id'] NOT IN ('', '%s')) FROM %s "
                           "FORMAT TSV" % (PLACEHOLDER, src))
        if st != 200:
            out["%s.%s" % (db, t)] = {"error": "http %s" % st}
            continue
        n, bad = (int(x) for x in c.decode().split())
        out["%s.%s" % (db, t)] = {"rows": n, "bad": bad}
    return out


def scan(env, known) -> dict:
    from ..backends.chhttp import ChHttp
    from ..backends.ppl import os_http
    res = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    try:
        res["os"] = scan_os(os_http(env), known)
    except Exception as e:  # noqa: BLE001
        res["os"] = {"_error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    try:
        res["ch"] = scan_ch(ChHttp(env), (env.get("ch") or {}).get("cluster") or "obench")
    except Exception as e:  # noqa: BLE001
        res["ch"] = {"_error": "%s: %s" % (type(e).__name__, str(e)[:200])}
    old = [i for i, r in res["os"].items() if isinstance(r, dict) and (
        (isinstance(r.get("known_hits"), int) and r["known_hits"] > 0) or r.get("sample_bad"))]
    old += [t for t, r in res["ch"].items() if isinstance(r, dict) and r.get("bad")]
    res["old"] = old
    res["errors"] = [k for k in ("os", "ch") if "_error" in res[k]] + \
        [t for t, r in res["ch"].items() if isinstance(r, dict) and r.get("error")]
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench.campaign.datascan")
    ap.add_argument("--env", required=True)
    ap.add_argument("--known-file")
    a = ap.parse_args(argv)
    from ..cli import load_env
    known = []
    if a.known_file and os.path.exists(a.known_file):
        known = [x.strip() for x in open(a.known_file) if x.strip()]
    print(json.dumps(scan(load_env(os.path.expanduser(a.env)), known), default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

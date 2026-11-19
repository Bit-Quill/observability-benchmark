# SPDX-License-Identifier: Apache-2.0
"""Literal pools for the query catalog, derived deterministically from one load with exact ClickHouse queries.

Output keys follow queries/catalog/params.yaml (`source: pools.json#<key>`). Full-text terms and phrases are kept only
if every row ClickHouse matches also has the term bounded by characters both tokenizers split on (no letters, digits,
`_ . : '` next to it), so OpenSearch `match`/`match_phrase` and the catalog's ClickHouse predicates (`hasToken` /
`hasPhrase` on `lower(Body)`, D-88) select the same rows. Each element is listed with its row count. Ties are broken by value, so the same load gives the same pools.
"""
from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path

import yaml

from ..backends.chhttp import ChHttp
from ..env import REPO, names

BOUND = "[^a-z0-9_.:'']"   # inside a ClickHouse string literal: '' is one quote


def _q(s: str) -> str:
    return s.replace("\\", "\\\\").replace("'", "''")


def dataset_end() -> dt.datetime:
    p = yaml.safe_load((REPO / "queries" / "catalog" / "params.yaml").read_text())
    return dt.datetime.fromisoformat(p["dataset_end"].replace("Z", "+00:00"))


def _clean_counts(run, cands, kind):
    """-> {cand: (ch_rows, bounded_rows)} in one scan."""
    exprs = []
    for i, c in enumerate(cands):
        # the catalog's own predicates (D-88): a term or phrase on lower(Body), the text index expression
        m = (f"hasToken(lower(Body), lower('{_q(c)}'))" if kind == "term"
             else f"hasPhrase(lower(Body), lower('{_q(c)}'))")
        exprs.append(f"countIf({m}) AS a{i}")
        exprs.append(f"countIf(match(lower(Body), '(^|{BOUND}){_q(c)}({BOUND}|$)')) AS b{i}")
    row = run(f"SELECT {', '.join(exprs)} FROM otel_logs")[0]
    return {c: (row[2 * i], row[2 * i + 1]) for i, c in enumerate(cands)}


def derive_pools(env: dict, out_path: str | None = None) -> dict:
    h = ChHttp(env)
    db = names(env)["cs_database"]          # the ClickStack schema (D-158)

    def run(sql):
        return h.query(sql, database=db, timeout_s=1200)["rows"]
    end = dataset_end()
    fmt = "%Y-%m-%d %H:%M:%S"
    t24 = (end - dt.timedelta(hours=24)).strftime(fmt)
    t_end = end.strftime(fmt)
    n_logs = run("SELECT count() FROM otel_logs")[0][0]
    n_spans = run("SELECT count() FROM otel_traces")[0][0]
    out = {"_meta": {"database": db, "n_logs": n_logs, "n_spans": n_spans, "derived_from": "clickhouse exact queries"}}

    svc = run(f"""SELECT l.s, l.c FROM
        (SELECT ServiceName s, count() c FROM otel_logs GROUP BY s HAVING c >= {max(1, n_logs // 100)}) l
        INNER JOIN (SELECT ServiceName s FROM otel_traces GROUP BY s HAVING count() >= {max(1, n_spans // 100)}) p
        ON l.s = p.s ORDER BY l.c DESC, l.s LIMIT 12""")
    out["services_top"] = [r[0] for r in svc]
    out["_counts"] = {"services_top": {r[0]: r[1] for r in svc}}

    toks = run("""SELECT t, count() c FROM (SELECT arrayJoin(arrayDistinct(splitByNonAlpha(lower(Body)))) t
                  FROM otel_logs) WHERE match(t, '^[a-z]{5,20}$') GROUP BY t ORDER BY t""")
    picks = []
    for share in (0.0001, 0.001, 0.01):
        target = max(1.0, n_logs * share)
        cands = sorted(toks, key=lambda r: (abs(math.log(r[1] / target)), r[0]))[:16]
        cc = _clean_counts(run, [c[0] for c in cands], "term")
        good = [(t, cc[t][0]) for t, _ in cands if cc[t][0] > 0 and cc[t][0] == cc[t][1]]
        picks += good[:8]
    out["fulltext_terms"] = [t for t, _ in picks]
    out["_counts"]["fulltext_terms"] = dict(picks)

    ph = run(f"""SELECT p, count() c FROM (SELECT arrayJoin(arrayDistinct(extractAll(lower(Body),
                 '[a-z]{{4,}} [a-z]{{4,}}'))) p FROM otel_logs) GROUP BY p
                 HAVING c BETWEEN {max(1, n_logs // 10000)} AND {max(2, n_logs // 1000)} ORDER BY c DESC, p LIMIT 40""")
    cc = _clean_counts(run, [p for p, _ in ph], "phrase") if ph else {}
    good = [(p, cc[p][0]) for p, _ in ph if cc[p][0] > 0 and cc[p][0] == cc[p][1]][:12]
    out["phrases"] = [p for p, _ in good]
    out["_counts"]["phrases"] = dict(good)

    tr = run(f"""SELECT l.TraceId, l.c, s.c FROM
        (SELECT TraceId, count() c FROM otel_logs WHERE TraceId != '' AND Timestamp >= '{t24}' AND Timestamp < '{t_end}'
         GROUP BY TraceId HAVING c BETWEEN 5 AND 50) l
        INNER JOIN (SELECT TraceId, count() c FROM otel_traces WHERE Timestamp >= '{t24}' AND Timestamp < '{t_end}'
         GROUP BY TraceId HAVING c BETWEEN 5 AND 200) s ON l.TraceId = s.TraceId
        ORDER BY cityHash64(l.TraceId), l.TraceId LIMIT 64""")
    out["trace_ids"] = [r[0] for r in tr]
    out["_counts"]["trace_ids"] = {r[0]: [r[1], r[2]] for r in tr}

    pods = run("SELECT `__hdx_materialized_k8s.pod.name` p, count() c FROM otel_logs GROUP BY p ORDER BY c DESC, p "
               "LIMIT 24")
    out["pods"] = [r[0] for r in pods]
    routes = run("""SELECT SpanAttributes['http.route'] r, count() c FROM otel_traces
                    WHERE ParentSpanId = '' AND SpanAttributes['http.route'] != ''
                    GROUP BY r ORDER BY c DESC, r LIMIT 10""")
    out["routes"] = [r[0] for r in routes]
    out["versions"] = [r[0] for r in run("SELECT DISTINCT ResourceAttributes['service.version'] v FROM otel_traces "
                                         "ORDER BY v")]

    frag = [(t, c) for t, c in sorted(toks, key=lambda r: (-r[1], r[0]))
            if 6 <= len(t) <= 12 and n_logs * 0.001 <= c <= n_logs * 0.01][:8]
    out["like_fragments"] = [t for t, _ in frag]
    f = out["like_fragments"] + [""] * 8
    out["regexes"] = [x for x in (f[0], f"{f[1]}|{f[2]}", f[3], f"{f[4]}|{f[5]}", f[6], f[7]) if x and x != "|"]
    if out_path:
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_text(json.dumps(out, indent=1, sort_keys=True))
    return out

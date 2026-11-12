# SPDX-License-Identifier: Apache-2.0
"""E4b: PPL/SQL feature and limit probes on OS-OPT (supported?, error text, row caps, response metadata).
Usage: python os_features.py <logs idx> <spans idx> [OUT]"""
import json
import os
import sys

from osclient import OS

L, S = sys.argv[1], sys.argv[2]
OUT = sys.argv[3] if len(sys.argv) > 3 else os.path.expanduser("~/work/evidence/e4")
os.makedirs(OUT, exist_ok=True)
o = OS()
W = "timestamp >= '2026-01-07 23:00:00' and timestamp < '2026-01-08 00:00:00'"
PPL = {
    "no_head_rows": f"source={L} | fields row_id",
    "head_20000": f"source={L} | fields row_id | head 20000",
    "head_10000_from_10": f"source={L} | fields row_id | head 100 from 10",
    "sort_then_head_15000": f"source={L} | sort row_id | fields row_id | head 15000",
    "stats_groups_gt_10000": f"source={L} | stats count() as n by row_id | head 5",
    "stats_groups_body": f"source={L} | stats count() as n by body | stats count() as groups",
    "distinct_count_exact_check": f"source={S} | stats distinct_count(trace_id) as dc, count() as n",
    "dc_approx_fn": f"source={S} | stats distinct_count_approx(trace_id) as dc",
    "percentile_approx": f"source={S} | where {W} | stats percentile_approx(duration_ns, 99) as p99",
    "perc99_shorthand": f"source={S} | where {W} | stats p99(duration_ns) as p99",
    "median": f"source={S} | where {W} | stats median(duration_ns) as p50",
    "top": f"source={L} | where {W} | top 5 service_name",
    "rare": f"source={L} | where {W} | rare service_name",
    "timechart": f"source={L} | where {W} | timechart span=5m count() by service_name",
    "bin": f"source={S} | where {W} | bin duration_ns span=1000000 | stats count() by duration_ns | head 5",
    "patterns": f"source={L} | where {W} | patterns body | stats count() by patterns_field | head 5",
    "dedup": f"source={L} | where {W} | dedup service_name | fields service_name",
    "eventstats": f"source={S} | where {W} | eventstats avg(duration_ns) as a by service_name | head 3 | fields service_name, a",
    "search_cmd_term": f"search source={L} timeout | stats count()",
    "search_cmd_field": f"search source={L} service_name='payment' | stats count()",
    "match_query_string": f"source={L} | where query_string(['body'], 'card AND timeout') | stats count()",
    "like_case": f"source={L} | where like(body, '%TIMEOUT%') | stats count()",
    "like_lower": f"source={L} | where like(body, '%timeout%') | stats count()",
    "regex_cmd": f"source={L} | regex body='time.?out' | stats count()",
    "regexp_where": f"source={L} | where regexp_match(body, 'time.?out') | stats count()",
    "rex": f"source={L} | where {W} | rex field=body '(?<word>[A-Za-z]+)' | stats count() by word | head 3",
    "flat_object_key": f"source={L} | where {W} | stats count() by resource_attributes.k8s.pod.name | head 3",
    "flat_object_key_backtick": f"source={L} | where {W} | stats count() by `resource_attributes.k8s.pod.name` | head 3",
    "nested_events": f"source={S} | where {W} and events.name = 'exception' | stats count()",
    "lookup": f"source={L} | where {W} | lookup {S} span_id | head 1",
    "subquery_in": f"source={L} | where {W} and trace_id in [ source={S} | where status_code = 'Error' and {W} | fields trace_id ] | stats count()",
    "describe": f"describe {L}",
    "explain_api": None,
    "fillnull": f"source={S} | where {W} | fillnull with 0 in http_status_code | stats count() by http_status_code",
    "mod_fn": f"source={L} | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = length(body) | stats count() as n, sum(a) as s1, sum(b) as s2, sum(c) as s3",
    "mod_fn_spans": f"source={S} | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = duration_ns % 1000003 | stats count() as n, sum(a) as s1, sum(b) as s2, sum(c) as s3",
}
SQL = {
    "sql_minus": f"SELECT service_name FROM `{L}` MINUS SELECT service_name FROM `{S}`",
    "sql_filter_where": f"SELECT COUNT(*) FILTER (WHERE severity_number >= 17) FROM `{L}`",
    "sql_join": f"SELECT COUNT(*) FROM `{L}` l JOIN `{S}` s ON l.trace_id = s.trace_id WHERE l.severity_number >= 17",
    "sql_no_limit_rows": f"SELECT row_id FROM `{L}`",
    "sql_limit_20000": f"SELECT row_id FROM `{L}` LIMIT 20000",
    "sql_count_distinct": f"SELECT COUNT(DISTINCT trace_id) FROM `{S}`",
    "sql_date_trunc": f"SELECT DATE_FORMAT(timestamp, '%Y-%m-%d %H') AS h, COUNT(*) FROM `{L}` GROUP BY h ORDER BY h LIMIT 3",
    "sql_match": f"SELECT COUNT(*) FROM `{L}` WHERE MATCH(body, 'timeout')",
}
res = {}
for name, q in PPL.items():
    if q is None:
        code, j = o.req("POST", "/_plugins/_ppl/_explain", {"query": f"source={L} | where {W} | stats count() by service_name"})
        el = 0
    else:
        code, j, el = o.ppl(q)
    res[name] = {"lang": "ppl", "query": q, "status": code, "elapsed_s": round(el, 3),
                 "rows": len(j.get("datarows", [])) if isinstance(j, dict) else None,
                 "meta": {k: v for k, v in j.items() if k not in ("datarows", "schema")} if isinstance(j, dict) else None,
                 "head": (j.get("datarows") or [])[:3] if isinstance(j, dict) else None,
                 "error": json.dumps(j.get("error"))[:600] if isinstance(j, dict) and j.get("error") else None}
for name, q in SQL.items():
    code, j, el = o.sql(q)
    res[name] = {"lang": "sql", "query": q, "status": code, "elapsed_s": round(el, 3),
                 "rows": len(j.get("datarows", [])) if isinstance(j, dict) else None,
                 "meta": {k: v for k, v in j.items() if k not in ("datarows", "schema")} if isinstance(j, dict) else None,
                 "head": (j.get("datarows") or [])[:3] if isinstance(j, dict) else None,
                 "error": json.dumps(j.get("error"))[:600] if isinstance(j, dict) and j.get("error") else None}
json.dump(res, open(os.path.join(OUT, f"e4-features-{L}.json"), "w"), indent=1, default=str)
for k, v in res.items():
    print(k, v["status"], "rows", v["rows"], "meta", json.dumps(v["meta"])[:120] if v["meta"] else "",
          "head", json.dumps(v["head"])[:120], "ERR " + v["error"][:260] if v["error"] else "")

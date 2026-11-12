# SPDX-License-Identifier: Apache-2.0
"""E4/E7: run the probe set on OS-OPT (PPL + optional SQL) and ClickHouse, normalise answers, apply each query's
equivalence rule, and write a JSON report. Latencies are recorded in the local evidence
directory only. Usage: python run_probes.py <queries/probe dir> <os logs index> <os spans index> [OUT]"""
import glob
import json
import math
import os
import re
import sys
import time

import requests
import yaml

from osclient import OS

QD, OS_LOGS, OS_SPANS = sys.argv[1], sys.argv[2], sys.argv[3]
OUT = sys.argv[4] if len(sys.argv) > 4 else os.path.expanduser("~/work/evidence/e4")
os.makedirs(OUT, exist_ok=True)
CH_URL = os.environ.get("CH_URL", "http://127.0.0.1:8123/")

E = "2026-01-08 00:00:00"
TIMES = {"E": E, "E_1h": "2026-01-07 23:00:00", "E_1h_m5": "2026-01-07 22:55:00", "E_6h": "2026-01-07 18:00:00",
         "E_24h": "2026-01-07 00:00:00", "E_48h": "2026-01-06 00:00:00", "E_7d": "2026-01-01 00:00:00"}


def ch(sql, fmt="JSONCompact", settings=None):
    t = time.time()
    p = {"default_format": fmt, "output_format_json_quote_64bit_integers": 0, **(settings or {})}
    r = requests.post(CH_URL, params=p, data=sql.encode(), timeout=600)
    el = time.time() - t
    if r.status_code != 200:
        return {"ok": False, "error": r.text[:1000], "elapsed_s": el}
    j = r.json()
    return {"ok": True, "columns": [m["name"] for m in j["meta"]], "types": [m["type"] for m in j["meta"]],
            "rows": j["data"], "elapsed_s": el, "statistics": j.get("statistics")}


def resolve():
    p = dict(TIMES)
    r = ch("SELECT TraceId FROM obench.otel_logs WHERE TraceId != '' AND TraceId IN (SELECT TraceId FROM "
           "obench.otel_spans WHERE StatusCode = 'Error' AND Timestamp >= '2026-01-07 00:00:00') "
           "GROUP BY TraceId ORDER BY count() DESC, TraceId LIMIT 1")
    p["TRACE_ID"] = r["rows"][0][0] if r.get("rows") else "none"
    r = ch("SELECT ServiceName, SpanName FROM obench.otel_spans WHERE ParentSpanId = '' GROUP BY ServiceName, SpanName "
           "ORDER BY count() DESC, ServiceName, SpanName LIMIT 1")
    p["ROOT_SVC"], p["ROOT_SPAN"] = r["rows"][0]
    return p


TS_RX = re.compile(r"^(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.(\d+))?Z?$")


def norm(v):
    if isinstance(v, str):
        m = TS_RX.match(v)
        if m:
            frac = (m.group(3) or "").ljust(9, "0")[:9].rstrip("0")
            return f"{m.group(1)} {m.group(2)}" + (f".{frac}" if frac else "")
        return v
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float) and v.is_integer() and abs(v) < 2**53:
        return int(v)
    return v


def rows_norm(rows):
    return [[norm(x) for x in r] for r in rows]


def close(a, b, tol):
    if a is None or b is None:
        return a is None and b is None
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return a == b
    return abs(a - b) <= tol * max(abs(b), 1.0)


def compare(eq, cols, osr, chr_, os_cols=None):
    """Columns are matched by name (PPL stats puts aggregates before group-by keys), then compared."""
    if os_cols and sorted(os_cols) == sorted(cols) and os_cols != cols:
        idx = [os_cols.index(c) for c in cols]
        osr = [[r[i] for i in idx] for r in osr]
    elif os_cols and len(os_cols) != len(cols):
        return False, f"column count differs: os={os_cols} ch={cols}"
    a, b = rows_norm(osr), rows_norm(chr_)
    if len(a) != len(b):
        return False, f"row count differs: os={len(a)} ch={len(b)}"
    rule = eq.get("rule", "exact")
    if rule == "exact":
        if eq.get("ordered"):
            for i, (x, y) in enumerate(zip(a, b)):
                if x != y:
                    return False, f"first diff at row {i}: os={x} ch={y}"
            return True, "equal (ordered)"
        sa, sb = sorted(map(json.dumps, a)), sorted(map(json.dumps, b))
        return (sa == sb), ("equal (multiset)" if sa == sb else "multisets differ")
    keys = [cols.index(k) for k in eq["key_columns"]]
    exact = [cols.index(k) for k in eq.get("exact_columns", [])]
    tols = {cols.index(k): v for k, v in eq.get("tolerance", {}).items()}
    ia = {tuple(r[k] for k in keys): r for r in a}
    ib = {tuple(r[k] for k in keys): r for r in b}
    if set(ia) != set(ib):
        return False, f"key sets differ: only_os={list(set(ia)-set(ib))[:3]} only_ch={list(set(ib)-set(ia))[:3]}"
    worst = {cols[c]: 0.0 for c in tols}
    bad = []
    nidx = cols.index("n") if "n" in cols else None
    for k in ia:
        x, y = ia[k], ib[k]
        if eq.get("min_n") and nidx is not None and (y[nidx] or 0) < eq["min_n"]:
            if x[nidx] != y[nidx]:
                bad.append(f"{k}:n os={x[nidx]} ch={y[nidx]}")
            continue
        for c in exact:
            if x[c] != y[c]:
                bad.append(f"{k}:{cols[c]} os={x[c]} ch={y[c]}")
        for c, t in tols.items():
            try:
                err = abs(float(x[c]) - float(y[c])) / max(abs(float(y[c])), 1.0)
            except (TypeError, ValueError):
                err = math.inf
            worst[cols[c]] = max(worst[cols[c]], err)
            if err > t:
                bad.append(f"{k}:{cols[c]} os={x[c]} ch={y[c]} rel={err:.4f}")
    return (not bad), (f"within tolerance; worst rel error {worst}" if not bad else f"{len(bad)} cells out: {bad[:3]}; worst {worst}")


def os_run(o, lang, q):
    code, j, el = o.ppl(q) if lang == "ppl" else o.sql(q)
    if code != 200 or "datarows" not in j:
        err = j.get("error", j) if isinstance(j, dict) else j
        return {"ok": False, "http": code, "error": json.dumps(err)[:1500], "elapsed_s": el}
    meta = {k: v for k, v in j.items() if k not in ("datarows", "schema")}
    return {"ok": True, "columns": [s.get("alias") or s["name"] for s in j["schema"]],
            "types": [s["type"] for s in j["schema"]], "rows": j["datarows"], "meta": meta, "elapsed_s": el}


def fill(s, p):
    for k, v in p.items():
        s = s.replace("{" + k + "}", str(v))
    return s


def main():
    o = OS()
    params = resolve()
    params.update({"OS_LOGS": OS_LOGS, "OS_SPANS": OS_SPANS})
    report = {"params": params, "queries": []}
    for path in sorted(glob.glob(os.path.join(QD, "*.yaml"))):
        q = yaml.safe_load(open(path))
        p = dict(params)
        for k, v in (q.get("params") or {}).items():
            if not str(v).startswith("resolved"):
                p[k] = v
        rec = {"id": q["id"], "params": {k: p[k] for k in re.findall(r"\{(\w+)\}", q["ppl"] + q["clickhouse_sql"]) if k in p}}
        rec["clickhouse"] = ch(fill(q["clickhouse_sql"], p))
        rec["ppl"] = os_run(o, "ppl", fill(q["ppl"], p))
        if q.get("opensearch_sql"):
            rec["sql"] = os_run(o, "sql", fill(q["opensearch_sql"], p))
        for lang in ("ppl", "sql"):
            r = rec.get(lang)
            if r and r["ok"] and rec["clickhouse"]["ok"]:
                ok, why = compare(q["equivalence"], rec["clickhouse"]["columns"], r["rows"], rec["clickhouse"]["rows"],
                                  r["columns"])
                r["equal"], r["compare"] = ok, why
        report["queries"].append(rec)
        line = [q["id"], "CH:" + ("ok" if rec["clickhouse"]["ok"] else "FAIL"), f"rows={len(rec['clickhouse'].get('rows', []))}"]
        for lang in ("ppl", "sql"):
            r = rec.get(lang)
            if r:
                line.append(f"{lang}:" + (("EQUAL" if r.get("equal") else "DIFF " + r.get("compare", "")[:160]) if r["ok"]
                                         else "FAIL " + r["error"][:220]))
        print(" | ".join(line), flush=True)
    with open(os.path.join(OUT, f"e4-probes-{OS_LOGS}.json"), "w") as f:
        json.dump(report, f, indent=1, default=str)


if __name__ == "__main__":
    main()

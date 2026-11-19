#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Generate the workloads appendix: what exactly runs for each query and each test.

Appendix A (data) is written into docs/workloads.md between the markers below; Appendices B (queries) and C (tests)
are written to docs/workloads-appendix.md, because together they are longer than the rest of the workloads document.

Inputs, all in this repository:
  queries/catalog/*.yaml          query templates, literal pools spec, mixes, dashboards, alert templates
  plans/*.yaml, campaigns/*.yaml  which tests run which queries, with which parameters
  schemas/                        index mappings and table DDL
  samples/M.pools.json            tier M literal pools (the headline tier) used for the rendered texts
  samples/appendix/rows-XS.json   canonical rows of tier XS, seed 42 (OS-OPT documents and ClickHouse rows)
  samples/appendix/answers-S.json answers captured once per query on real engines (tier S, seed 42), answers only

Usage:
  python3 tools/workloads_appendix.py           write both files
  python3 tools/workloads_appendix.py --check   exit 1 if either file differs from what would be written
  python3 tools/workloads_appendix.py --json OUT   one record per test and per query (Mission Control explanations)

Needs Python 3.9+ and PyYAML. The renderer below applies the rotation rule of queries/catalog/params.yaml exactly as
the harness does, so the rendered texts are the texts sent in round 1.
"""
from __future__ import annotations

import argparse
import calendar
import glob
import hashlib
import json
import os
import re
import sys
import time

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
WORKLOADS = os.path.join(ROOT, "docs", "workloads.md")
APPENDIX = os.path.join(ROOT, "docs", "workloads-appendix.md")
BEGIN = "<!-- BEGIN GENERATED APPENDIX -->"
END = "<!-- END GENERATED APPENDIX -->"
LOAD = "r1"                                   # load name of round 1 (every load has its own names)
TARGETS = {"os_logs": "obench-logs-" + LOAD, "os_spans": "obench-spans-" + LOAD, "os_qlogs": "obench-qlogs-" + LOAD,
           "clickhouse_database": "obench_" + LOAD}
CH_DB = TARGETS["clickhouse_database"]
SPECIAL = ("params.yaml", "mixes.yaml")
DATA = {"logs": "logs (obench-logs / otel_logs)", "spans": "spans (obench-spans / otel_spans)",
        "logs+spans": "logs and spans (a join)", "qlogs": "logs, OTel v1.2 layout (obench-qlogs / otel_logs)"}
MAX_STR = 400                                 # longer strings in shown rows are cut and marked
PREVIEW_LABEL = "illustrative, tier S, seed 42, answers only"


CAPTURE = None          # set by --json: one structured record per test and per query, the same content as the files


def capture(section, key, rec):
    if CAPTURE is not None:
        CAPTURE.setdefault(section, {})[key] = rec


# ------------------------------------------------------------------------------------------------- inputs
def rel(p):
    return os.path.relpath(p, ROOT)


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def load_yaml(p):
    return yaml.safe_load(read(p))


def load_json(p):
    return json.loads(read(p))


LEVELS, USE_CASES = {}, {}   # filled by catalog(): level number -> name, use-case key -> name (D-104)


def catalog():
    d = os.path.join(ROOT, "queries", "catalog")
    qs = {}
    for f in sorted(x for x in os.listdir(d) if x.endswith(".yaml") and x not in SPECIAL):
        doc = load_yaml(os.path.join(d, f))
        if doc.get("schema") == "obench-catalog-overlay/1":
            continue                  # D-124: the ClickStack text overlay, not catalog queries
        LEVELS.update({int(k): v for k, v in (doc.get("levels") or {}).items()})
        USE_CASES.update(doc.get("use_cases") or {})
        for q in doc["queries"]:
            q = dict(q)
            q["_file"], q["_macros"] = f, doc.get("macros") or {}
            qs[q["id"]] = q
    return qs, load_yaml(os.path.join(d, "params.yaml")), load_yaml(os.path.join(d, "mixes.yaml"))


def level_name(q):
    return "level %d: %s" % (q["level"], LEVELS.get(q["level"], ""))


def use_case_names(q):
    return ", ".join(USE_CASES.get(u, u) for u in q.get("use_cases") or [])


def plan(name):
    p = load_yaml(os.path.join(ROOT, "plans", name))
    if p.get("extends"):
        base = plan(p["extends"])
        tests = base["tests"]
        if p.get("keep_tests"):
            keep = list(p["keep_tests"])
            tests = [t for t in tests if t["id"] in keep]
        if p.get("drop_tests"):
            tests = [t for t in tests if t["id"] not in p["drop_tests"]]
        merged = dict(base)
        merged.update({k: v for k, v in p.items() if k not in ("tests", "extends")})
        merged["defaults"] = dict(base.get("defaults") or {}, **(p.get("defaults") or {}))
        merged["tests"] = tests
        merged["_extends"] = p["extends"]
        return merged
    return p


# ------------------------------------------------------------------------------------------------- renderer
# The rotation rule of params.yaml: iteration i of query q in round r uses pool element (h(q, r) + i) mod size for
# each parameter and window offset i mod len(offsets); first-run and cold use reserved elements.
PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
RESERVED = ("first_run", "cold")


def parse_duration(s):
    m = re.fullmatch(r"\s*(\d+)\s*([smhd])\s*", str(s))
    return int(m.group(1)) * UNITS[m.group(2)]


def fmt_ts(epoch_s):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch_s))


def h(qid, round_no):
    return int(hashlib.sha256(("%s|%d" % (qid, round_no)).encode()).hexdigest()[:15], 16)


def _value(x):
    return x["value"] if isinstance(x, dict) and "value" in x else x


def windowed(sp, doc, label, t0, t1):
    """D-98 windowed pool: the elements valid for one window (see obench/render.py Pools.windowed)."""
    key = sp["source"].split("#", 1)[1]
    if sp["by"] == "offset":
        seq = [_value(v) for v in (doc[key].get(label) or [])]
        return seq[: int(sp["size"])] if "size" in sp else seq
    ts = lambda s: calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M:%S"))  # noqa: E731
    ok = [(lambda a, b: (a <= t0 and t1 <= b) if sp["by"] == "within" else (a < t1 and t0 < b))(ts(e["from"]),
                                                                                              ts(e["to"]))
          for e in doc[key]]
    return [_value(e) for e, y in zip(doc[key], ok) if y]


def load_pools(tier="M"):
    """pools.json of the tier plus its windowed pools (samples/<tier>.pools-windowed.json, D-98)."""
    doc = load_json(os.path.join(ROOT, "samples", "%s.pools.json" % tier))
    ov = os.path.join(ROOT, "samples", "%s.pools-windowed.json" % tier)
    if os.path.exists(ov):
        for k, v in load_json(ov).items():
            if k != "_meta":
                doc.setdefault(k, v)
    return doc


def pool_lists(spec, doc, name):
    sp = spec[name]
    if sp.get("by"):
        key = sp["source"].split("#", 1)[1]
        allv = ([_value(v) for v in doc[key].get("0d", [])] if sp["by"] == "offset"
                else [_value(e) for e in doc[key]])
        return {"hot": allv, "first_run": allv[:1], "cold": allv[:1]}
    if "values" in sp:
        full, key = [_value(v) for v in sp["values"]], None
    else:
        key = sp["source"].split("#", 1)[1]
        full = [_value(v) for v in doc[key]]
        if "size" in sp:
            full = full[: int(sp["size"]) + 2] if "reserved" not in doc else full[: int(sp["size"])]
    res = doc.get("reserved") or {}
    if key is not None and res:
        out = {"hot": full}
        for r in RESERVED:
            out[r] = [_value(v) for v in (res.get(r) or {}).get(key, [])] or full[-1:]
    elif len(full) >= 3:
        out = {"hot": full[:-2], "first_run": [full[-1]], "cold": [full[-2]]}
    else:
        out = {"hot": full, "first_run": full[-1:], "cold": full[:1]}
    return out


def literals(q, params, pools_doc, round_no, i, purpose, extra=None):
    w = params["windows"][str(q["window"])]
    length = parse_duration(w["length"])
    offsets = [parse_duration(o) for o in w["offsets"]]
    k = (len(offsets) - 1 - (i % len(offsets))) if purpose in RESERVED else (i % len(offsets))
    end = calendar.timegm(time.strptime(params["dataset_end"].replace("T", " ").rstrip("Z"), "%Y-%m-%d %H:%M:%S"))
    t1 = end - offsets[k]
    t0 = t1 - length
    lit = {"t0": fmt_ts(t0), "t1": fmt_ts(t1), "t0_m5": fmt_ts(t0 - 300), "window": str(q["window"]),
           "os_size_limit": "10000"}
    lit.update(TARGETS)
    for p in q.get("params") or []:
        if p in ("window", "os_size_limit"):
            continue
        sp = params["pools"][p]
        if sp.get("by"):
            off = offsets[k]
            label = ("%dd" % (off // 86400)) if off % 86400 == 0 else ("%dh" % (off // 3600) if off % 3600 == 0
                                                                      else "%dm" % (off // 60))
            seq = windowed(sp, pools_doc, label, t0, t1)
        else:
            ls = pool_lists(params["pools"], pools_doc, p)
            seq = ls[purpose if purpose in RESERVED else "hot"]
        v = seq[(h(q["id"] + ":" + p, round_no) + i) % len(seq)]
        lit[p] = str(v)
        if p == "phrase":
            parts = str(v).split(" ")
            lit["phrase_t1"], lit["phrase_t2"] = parts[0], parts[-1]
    lit.update({k2: str(v) for k2, v in (q.get("literals") or {}).items()})
    lit.update({k2: str(v) for k2, v in (extra or {}).items()})
    return lit


def expand(text, values, macros=None):
    macros = macros or {}
    for _ in range(5):
        new = PLACEHOLDER.sub(lambda m: macros[m.group(1)] if m.group(1) in macros else m.group(0), text)
        if new == text:
            break
        text = new
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], text).strip()


def exact_reference(ch_text):
    t = re.sub(r"\bquantile\(", "quantileExact(", ch_text)
    t = re.sub(r"\bquantiles\(", "quantilesExact(", t)
    return re.sub(r"\buniq\(", "uniqExact(", t)


def text_hash(q):
    hh = hashlib.sha256()
    for k in ("ppl", "clickhouse_sql"):
        hh.update(" ".join((q.get(k) or "").split()).encode() + b"\0")
    return hh.hexdigest()[:16]


# ------------------------------------------------------------------------------------------------- selection
def resolve(spec, qs, plan_doc, mixes):
    """Expand a plan `queries` selector to catalog ids (same rules as the harness)."""
    if spec is None:
        return []
    out = []
    for it in spec if isinstance(spec, list) else [spec]:
        it = str(it)
        if it == "all":   # catalog order: files sorted by name, queries in file order
            ids = [k for f in sorted({v["_file"] for v in qs.values()}) for k, v in qs.items() if v["_file"] == f]
        elif it.startswith("data:"):
            ids = [k for k, v in qs.items() if v.get("data") == it.split(":", 1)[1]]
        elif it.startswith("cat:"):
            c = it.split(":", 1)[1]
            ids = [k for k, v in qs.items() if c == "lvl%s" % v.get("level") or c in (v.get("use_cases") or [])]
        elif it.startswith("set:"):
            ids = resolve(plan_doc["query_sets"][it.split(":", 1)[1]], qs, plan_doc, mixes)
        elif it.startswith("mix:"):
            ids = list(mixes["mixes"][it.split(":", 1)[1]]["weights"])
        else:
            ids = [it]
        for i in ids:
            if i not in out:
                out.append(i)
    return out


def test_queries(t, qs, plan_doc, mixes):
    ids = resolve(t.get("queries"), qs, plan_doc, mixes)
    if t.get("type") not in ("validate", "capability"):        # timed tests drop queries one engine cannot run
        ids = [i for i in ids if not (qs.get(i) or {}).get("unsupported")]
    return ids


# ------------------------------------------------------------------------------------------------- markdown helpers
def fence(text, lang=""):
    return "```%s\n%s\n```" % (lang, text.rstrip("\n"))


def code(s):
    s = str(s)
    return "`` %s ``" % s if "`" in s else "`%s`" % s


def cell(s):
    return str(s).replace("|", "\\|").replace("\n", " ")


def cut(v):
    if isinstance(v, str) and len(v) > MAX_STR:
        return v[:MAX_STR] + "...[truncated: %d more characters]" % (len(v) - MAX_STR)
    if isinstance(v, dict):
        return {k: cut(x) for k, x in v.items()}
    if isinstance(v, list):
        return [cut(x) for x in v]
    return v


def jline(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def details(summary, body):
    return "<details>\n<summary>%s</summary>\n\n%s\n\n</details>\n" % (summary, body.strip("\n"))


def table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    out += ["| " + " | ".join(cell(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------- Appendix A
CH_TO_PARQUET_EXCEPTIONS = {"Duration": "duration_ns", "LogType": "logtype", "Events": "events"}
MEANINGS = {   # short meanings, taken from docs/data-generation.md section 4 and generator/README.md
    "row_id": "global row position per signal; rows are in timestamp order (identity checks, tie-breaks)",
    "timestamp": "event time (log) or span start, UTC, inside the fixed 7-day window ending 2026-01-08T00:00:00Z",
    "observed_timestamp": "collector observation time of the log record",
    "trace_id": "keyed-hash trace id; empty for logs without trace context",
    "span_id": "keyed-hash span id",
    "parent_span_id": "parent span id; empty for the root span",
    "trace_state": "W3C trace state as captured",
    "trace_flags": "W3C trace flags",
    "severity_text": "severity text as the service writes it",
    "severity_number": "OTel severity number: WARN 13-16, ERROR 17-20, 0 unset",
    "service_name": "service.name resource attribute (promoted)",
    "service_version": "service.version (promoted; includes the bad-release version)",
    "host_name": "host.name (promoted)",
    "k8s_namespace_name": "k8s.namespace.name (promoted)",
    "k8s_pod_name": "k8s.pod.name (promoted; pods churn)",
    "session_id": "session id (4 traces per session)",
    "user_id": "user id (log-uniform draw from the tier's user population)",
    "cluster_region": "cluster region (OTel v1.2 layout attribute)",
    "logtype": "log type (OTel v1.2 layout attribute)",
    "http_status": "HTTP status of access-log lines (OTel v1.2 layout attribute)",
    "body": "log body: access line, two JSON styles or plain text, with planted terms",
    "scope_name": "instrumentation scope name",
    "scope_version": "instrumentation scope version",
    "resource_attributes": "all resource attributes",
    "log_attributes": "all log record attributes",
    "span_attributes": "all span attributes",
    "span_name": "span name",
    "span_kind": "Server, Client, Internal, Producer or Consumer",
    "duration_ns": "span duration in nanoseconds",
    "status_code": "Ok, Error or Unset",
    "status_message": "span status message",
    "http_route": "http.route of the span; null when the span has no route",
    "http_status_code": "HTTP response status code; null when not an HTTP span",
    "events": "span events (time, name, attributes)",
}


def camel_to_snake(name):
    if name in CH_TO_PARQUET_EXCEPTIONS:
        return CH_TO_PARQUET_EXCEPTIONS[name]
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", name).lower()
    return s.replace("k8s_", "k8s_")


def parse_ddl(path):
    sql = read(path)
    body = sql[sql.index("(", sql.index("CREATE TABLE")) + 1: sql.rindex(")\nENGINE")]
    cols, idx = [], []
    for line in body.splitlines():
        line = line.strip().rstrip(",")
        if not line or line.startswith("--"):
            continue
        if line.startswith("INDEX "):
            idx.append(line[len("INDEX "):])
            continue
        m = re.match(r"(\w+)\s+(.+?)(?:\s+CODEC\((.*)\))?$", line)
        cols.append((m.group(1), m.group(2), m.group(3) or ""))
    tail = sql[sql.rindex(")\nENGINE") + 2:]
    eng = {k: (re.search(r"%s\s+(.+)" % k, tail).group(1).strip().rstrip(";")
               if re.search(r"%s\s+(.+)" % k, tail) else "") for k in ("ENGINE =", "PARTITION BY", "ORDER BY",
                                                                       "SETTINGS")}
    return cols, idx, eng


def os_fields(mapping, prefix=""):
    out = []
    for k, v in (mapping.get("properties") or {}).items():
        if "properties" in v and "type" in v:          # nested: one field, its sub-fields listed
            subs = ", ".join("%s %s" % (a, b) for a, b in os_fields(v))
            out.append((prefix + k, "%s {%s}" % (v["type"], subs)))
        elif "properties" in v:
            out += os_fields(v, prefix + k + ".")
        else:
            extra = ", ".join("%s: %s" % (a, json.dumps(b)) for a, b in v.items() if a != "type")
            out.append((prefix + k, v["type"] + ((" (" + extra + ")") if extra else "")))
    return out


QLOGS_SOURCE = {   # qlogs field -> canonical Parquet column (docs/data-generation.md section 4.4)
    "@timestamp": "timestamp", "severityText": "severity_text", "severityNumber": "severity_number", "body": "body",
    "resource.attributes.service.name": "service_name", "resource.attributes.k8s.namespace.name": "k8s_namespace_name",
    "resource.attributes.k8s.pod.name": "k8s_pod_name", "attributes.cluster.region": "cluster_region",
    "attributes.logtype": "logtype", "attributes.http_status": "http_status", "row_id": "row_id"}


def appendix_a(rows, params):
    S = os.path.join(ROOT, "schemas")
    out = ["## Appendix A. Data: schemas, one canonical row, preview, literal pools", "",
           "Generated by `tools/workloads_appendix.py` from `schemas/`, `queries/catalog/params.yaml`,",
           "`samples/M.pools.json` and `samples/appendix/rows-XS.json` (tier XS, seed 42, files checked against",
           "`samples/xs/manifest.json`). Do not edit by hand: run the tool. The exact query texts and what each test",
           "sends are in [workloads-appendix.md](workloads-appendix.md) (Appendices B and C), kept in their own file",
           "because they are longer than the rest of this document.", ""]
    meta = rows["_meta"]
    pq_types = {sig: dict(rows[sig]["parquet_schema"]) for sig in ("logs", "spans")}
    # ---- A.1 schemas
    out += ["### A.1 Schemas", "",
            "One logical row, three physical layouts. The canonical Parquet column (generator output) is the source of",
            "every value; the OS-OPT documents and the ClickHouse rows are built from it without transformation other",
            "than names and the timestamp text form (section 4 of [data-generation.md](data-generation.md)).", ""]
    for sig, os_file, ch_file in (("logs", "obench-logs-index.json", "otel_logs.sql"),
                                  ("spans", "obench-spans-index.json", "otel_spans.sql")):
        mp = load_json(os.path.join(S, "opensearch", os_file))
        osf = dict(os_fields(mp["mappings"]))
        cols, idx, eng = parse_ddl(os.path.join(S, "clickhouse", ch_file))
        by_src = {camel_to_snake(c): (c, t) for c, t, _ in cols}
        trows = []
        for col, typ in rows[sig]["parquet_schema"]:
            chc = by_src.get(col)
            trows.append([code(col), code(typ if len(typ) <= 60 else typ[:57] + "..."), code(osf[col]) if col in osf else "(not mapped)",
                          code("%s %s" % chc) if chc else "(no column)", MEANINGS.get(col, "")])
        missing_os = [f for f in osf if f not in pq_types[sig]]
        missing_ch = [c for c, _, _ in cols if camel_to_snake(c) not in pq_types[sig]]
        if missing_os or missing_ch:
            raise SystemExit("schema fields without a Parquet column: %s %s" % (missing_os, missing_ch))
        st = mp.get("settings") or {}
        out += ["#### %s: `%s` (OS-OPT) and `%s` (ClickHouse)" % (sig.capitalize(), os_file, ch_file), "",
                table(["Parquet column", "Parquet type", "OS-OPT field type", "ClickHouse column", "Meaning"], trows),
                "",
                "- OS-OPT index settings: " + "; ".join("%s = %s" % (code(k), code(json.dumps(v))) for k, v in st.items())
                + ". At creation the loader adds `index.number_of_shards` = the number of data nodes and"
                  " `index.number_of_replicas` = the topology's replica count (0 in the headline topology);"
                  " `dynamic` is `%s`." % mp["mappings"].get("dynamic", "true"),
                "- ClickHouse: `ENGINE = %s`, `PARTITION BY %s`, `ORDER BY %s`, `SETTINGS %s`; skip indexes: %s. "
                "Created as `<db>.%s_local` on every node plus a `Distributed` table over it, sharded by "
                "`if(TraceId = '', cityHash64(RowId), cityHash64(TraceId))`." % (eng["ENGINE ="], eng["PARTITION BY"], eng["ORDER BY"], eng["SETTINGS"],
                                             "; ".join(code(i) for i in idx), ch_file[:-4]), ""]
    mq = load_json(os.path.join(S, "opensearch", "obench-qlogs-index.json"))
    qrows = [[code(f), code(t), code(QLOGS_SOURCE[f])] for f, t in os_fields(mq["mappings"])]
    out += ["#### qlogs: `obench-qlogs-index.json` (OS-OPT only)", "",
            "The same log rows a second time, with the field names of the OTel logs query set v1.2 mapping (the "
            "queries with `data: qlogs`). ClickHouse serves them from `otel_logs`. Settings: %s; no index sort." % "; ".join(
                "%s = %s" % (code(k), code(json.dumps(v))) for k, v in (mq.get("settings") or {}).items()), "",
            table(["Field", "Type", "Parquet column"], qrows), ""]
    # ---- A.2 canonical row
    out += ["### A.2 One canonical row per dataset", "",
            "From `%s` (sha256 `%s`) and `%s` (sha256 `%s`) of tier XS, seed 42, generator %s %s. The OS-OPT lines are "
            "the bulk lines the loader sends for that row (document built by the loader's own document function); the "
            "ClickHouse row is the Parquet row that `INSERT ... FORMAT Parquet` reads, shown as JSON keyed by "
            "ClickHouse column. Strings longer than %d characters would be cut and marked; none is in these rows." % (
                meta["files"]["logs"]["path"], meta["files"]["logs"]["sha256"][:16], meta["files"]["spans"]["path"],
                meta["files"]["spans"]["sha256"][:16], meta["generator"], meta["version"], MAX_STR), ""]
    for sig, targets in (("logs", ("logs", "qlogs")), ("spans", ("spans",))):
        r = rows[sig]
        parts = ["Row `row_id = %d`." % r["canonical_row_id"], ""]
        for t in targets:
            doc = cut(r["os_documents"][t])
            idx = TARGETS["os_" + t]
            parts += ["OS-OPT `%s`, Parquet path (`POST /_bulk`): action line, then source line" % idx, "",
                      fence(json.dumps({"index": {"_index": idx}}) + "\n" + jline(doc), "json"), "",
                      "Pre-built path (`POST /%s/_bulk`): the action line is `{\"index\":{}}`, the source line is the "
                      "same." % idx, ""]
        parts += ["ClickHouse `%s.otel_%s` (the INSERT reads this row from the Parquet file):" % (CH_DB, sig), "",
                  fence(json.dumps(cut(r["ch_row"]), indent=1, ensure_ascii=False), "json"), ""]
        out.append(details("<b>%s</b>: canonical row (OS-OPT bulk lines, ClickHouse row)" % sig, "\n".join(parts)))
    # ---- A.3 preview
    out += ["### A.3 Preview (5 rows per dataset, columns the queries use)", "",
            "Logs: the first row of each body format and the first ERROR row of the XS file. Spans: the first spans of "
            "the trace of the canonical span. Columns trimmed to those the catalog filters, groups or returns; the "
            "maps and the long attributes are left out here (see A.2). Bodies are cut at 120 characters.", ""]
    lcols = ["RowId", "Timestamp", "ServiceName", "SeverityText", "SeverityNumber", "K8sPodName", "LogType",
             "HttpStatus", "TraceId", "Body"]
    scols = ["RowId", "Timestamp", "TraceId", "SpanId", "ParentSpanId", "SpanName", "SpanKind", "ServiceName",
             "Duration", "StatusCode", "HttpRoute", "HttpStatusCode"]
    for sig, cols in (("logs", lcols), ("spans", scols)):
        prow = []
        for x in rows[sig]["preview"]:
            prow.append([(str(x.get(c))[:120] + ("..." if len(str(x.get(c))) > 120 else "")) if c == "Body"
                         else ("null" if x.get(c) is None else x.get(c)) for c in cols])
        out += ["%s (ClickHouse column names; the OS-OPT field of each is in A.1):" % sig.capitalize(), "",
                table(cols, prow), ""]
    # ---- A.4 pools
    pools_doc = load_pools("M")
    rot = params["rotation"]
    prow = []
    for name, sp in params["pools"].items():
        src = "values in params.yaml" if "values" in sp else code(sp["source"])
        ls = pool_lists(params["pools"], pools_doc, name)
        vals = ls["hot"]
        prow.append([code(name), src, len(ls["hot"]), ", ".join(code(v) for v in vals[:3]) + (" ..." if len(vals) > 3
                                                                                           else ""),
                     len(ls["first_run"]), len(ls["cold"]), sp.get("note", "")])
    wrow = [[code(w), code(s["length"]), ", ".join(map(str, s["offsets"]))] for w, s in params["windows"].items()]
    out += ["### A.4 Literal pools and how a literal set is chosen", "",
            "`queries/catalog/params.yaml` names each parameter's pool; `obgen check` materialises the pools per "
            "dataset into `pools.json` (tier M: `samples/M.pools.json`), with separate reserved elements for first-run "
            "and cold executions. Rule (`rotation.rule`): \"%s\". `h(q, round)` is the first 15 hex digits of "
            "SHA-256 of `\"<query id>:<parameter>|<round>\"` read as an integer, so each parameter of each query "
            "starts at its own element and every round starts elsewhere. Window: offset `i mod len(offsets)` from the "
            "list below (reserved purposes count from the end of the list); `t1` = dataset end (%s) minus the offset, "
            "`t0` = `t1` minus the window length, `t0_m5` = `t0` minus 5 minutes. The same sequence is used on both "
            "engines. %s" % (rot["rule"], params["dataset_end"], rot.get("first_run", "")), "",
            table(["Window", "Length", "Offsets of the window end before the dataset end"], wrow), "",
            "Tier M pools (`hot` = elements used by validation, warm-up, hot and sweep executions):", "",
            table(["Parameter", "Source", "hot size", "First hot elements", "first_run", "cold", "Note"], prow), "",
            "Query placeholders also include the load's names: `${os_logs}`, `${os_spans}`, `${os_qlogs}` "
            "(OS-OPT index names, `obench-logs-<load>` and so on) and the ClickHouse database of the load, sent as the "
            "`database` URL parameter. The rendered texts of Appendix B use the load name `%s`." % LOAD, ""]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------- Appendix B
OS_ENVELOPE = """\
POST https://<domain endpoint>/_plugins/_ppl          (OpenSearch SQL variants: POST /_plugins/_sql)
Content-Type: application/json
Accept-Encoding: identity
X-Opaque-Id: <query id>
X-Amz-Date, X-Amz-Security-Token, Authorization: AWS Signature Version 4, service "es", region of the domain;
    the request is signed before the clock starts (signing is the same for every request)

{"query": "<rendered PPL or SQL text>"}"""

OS_RESPONSE = """\
HTTP/1.1 200 OK
{"schema": [{"name": "<column>", "type": "<type>"}, ...],
 "datarows": [[<value>, ...], ...],
 "total": <rows>, "size": <rows>}"""

CH_ENVELOPE = """\
POST https://<node>:8443/?database=%s&default_format=JSONCompact&output_format_json_quote_64bit_integers=0
     &query_id=<query id>&max_execution_time=<ceil(timeout in s)>
X-ClickHouse-User: <user>
X-ClickHouse-Key: <password, read from the secret store at start>
Accept-Encoding: identity

<rendered ClickHouse SQL text>""" % CH_DB

CH_RESPONSE = """\
HTTP/1.1 200 OK
X-ClickHouse-Query-Id: <query id>
{"meta": [{"name": "<column>", "type": "<type>"}, ...],
 "data": [[<value>, ...], ...],
 "rows": <rows>, ...}"""


def envelope_section(qs, params, pools_doc):
    q = qs["Q7"]
    lit = literals(q, params, pools_doc, 1, 0, "val")
    return "\n".join([
        "### B.0 Request and response envelope (shown once per engine)", "",
        "Every query execution is one HTTPS request on a pooled connection (one per in-flight request and host in each "
        "driver process), and every request record says whether it opened a connection and its connect time (D-92); "
        "the latency is the client round trip "
        "from sending the request to reading the last response byte (monotonic clock); responses are requested "
        "uncompressed. The query id has the form `<unit>:<query>:<purpose>:<literal key>:<iteration>-<sequence>`, "
        "for example `r1-TC-SER-01-os:Q7:hot:<12 hex>:10-11`; the literal key is the first 12 hex digits of the "
        "SHA-256 of the sorted literal set without the target names.", "",
        "**OS-OPT** (PPL; the OpenSearch SQL variant uses `/_plugins/_sql` with the same body and response):", "",
        fence(OS_ENVELOPE), "",
        "Response: `schema` (aggregates first, then group-by keys, in PPL), `datarows`, `total`, `size`. There is no "
        "server timing and no truncation flag: a response with `plugins.query.size_limit` rows (10,000) is treated as "
        "truncated (gate G-13). Object fields come back as nested objects; the checker flattens them to dotted "
        "names. An error is HTTP 4xx/5xx with `{\"error\": {\"type\", \"reason\", \"details\"}, \"status\"}`; 429 or "
        "a circuit-breaker or rejected-execution error counts as `rejected`.", "",
        fence(OS_RESPONSE), "",
        "**ClickHouse** (HTTP interface, one of the three nodes in turn):", "",
        fence(CH_ENVELOPE), "",
        "Response: JSONCompact with unquoted 64-bit integers; `meta` and `data` are read, the rest (`rows`, "
        "`statistics`) is not used. An error is a non-200 status or an `X-ClickHouse-Exception-Code` header; codes "
        "159, 160, 209, 210 count as timeout and 202 as rejected. `max_execution_time` equals the client timeout so "
        "the server stops a query the client gave up on.", "",
        fence(CH_RESPONSE), "",
        "Example, Q7 with the literal set of B.1: OS-OPT body", "",
        fence(jline({"query": expand(q["ppl"], lit, q["_macros"])}), "json"), "",
        "and the ClickHouse body is the SQL text itself:", "",
        fence(expand(q["clickhouse_sql"], lit, q["_macros"]), "sql"), ""])


def membership(qs, mixes, plan_t0, plan_t1):
    m = {k: {"tests": [], "mixes": [], "dash": [], "alerts": [], "sets": [], "t1": []} for k in qs}
    for t in plan_t0["tests"]:
        for qid in test_queries(t, qs, plan_t0, mixes):
            if qid in m:
                m[qid]["tests"].append(t["id"])
    for t in plan_t1["tests"]:
        for qid in test_queries(t, qs, plan_t1, mixes):
            if qid in m and t["id"] not in m[qid]["t1"]:
                m[qid]["t1"].append(t["id"])
    def dropped(qid):   # mixes, dashboards and alert templates drop queries one engine cannot run
        return " (listed, dropped: unsupported)" if qs[qid].get("unsupported") else ""
    for name, mx in mixes["mixes"].items():
        for qid, w in mx["weights"].items():
            m[qid]["mixes"].append("%s %s%%%s" % (name, w, dropped(qid)))
    for name, v in mixes["dashboards"].items():
        if isinstance(v, list) and all(x in qs for x in v):
            for qid in v:
                m[qid]["dash"].append(name + dropped(qid))
    for kind, v in (mixes["alerts"].get("templates") or {}).items():
        for qid in v:
            m[qid]["alerts"].append(kind + dropped(qid))
    for name, v in (plan_t0.get("query_sets") or {}).items():
        for qid in resolve(v, qs, plan_t0, mixes):
            if qid in m:
                m[qid]["sets"].append(name)
    return m


def limits_of(q):
    out = []
    eq = q.get("equivalence") or {}
    if "os_size_limit" in str(eq.get("n", "")) or "${os_size_limit}" in (q.get("ppl") or ""):
        out.append("cap query: must return exactly `plugins.query.size_limit` rows (10,000 by default) on both "
                   "engines (G-13)")
    else:
        out.append("OS-OPT 10,000-row result cap: an answer at the cap is treated as truncated and the query is "
                   "excluded from scoring (G-13); ClickHouse answers must stay below 1,000 rows")
    if eq.get("join_right_count"):
        out.append("PPL join right side read up to `plugins.ppl.join.subsearch_maxout` (service default 50,000) "
                   "without an error: the right-side rows are counted on ClickHouse per literal set with "
                   "%s, and a count at or above the limit fails G-13" % code(" ".join(eq["join_right_count"].split())))
    ppl = q.get("ppl") or ""
    if re.search(r"\bstats\b", ppl) and re.search(r"\|\s*(head|top)\b|\btop\b", ppl):
        out.append("distributed top-N on OS-OPT runs at the service default `analytics.shard_bucket_oversampling_factor` "
                   "(recorded per unit by G-14); the answer rule compares the top-N with ClickHouse")
    return out


def render_answer(qid, q, ans):
    # captured before D-104 under the source id; the text hash below shows whether the text is still the same
    a = (ans.get("queries") or {}).get(qid) or (ans.get("queries") or {}).get(q.get("source") or "")
    lab = "*Response preview (%s).*" % PREVIEW_LABEL
    if not a or not a.get("captured"):
        return lab + " No answer was captured for this query."
    if a.get("text_hash") != text_hash(q):
        return lab + " The captured answer was produced by an earlier text of this query, so it is not shown."
    lits = ", ".join("%s=%s" % (k, code(v)) for k, v in sorted(a["literals"].items()))
    parts = [lab + " Captured with " + lits + "."]
    same = a.get("texts_equal_catalog") or {}
    ppl, ch = a.get("ppl") or {}, a.get("ch") or {}

    def rows_block(side, label):
        cols = side.get("columns") or []
        kinds = side.get("kinds") or [""] * len(cols)
        body = [label + ": %d row%s; columns %s" % (side.get("n_rows", 0), "" if side.get("n_rows") == 1 else "s",
                                                     ", ".join("%s (%s)" % (code(c), k) for c, k in zip(cols, kinds)))]
        if side.get("rows"):
            body += ["", table([cell(c) for c in cols], [[json.dumps(v, ensure_ascii=False) if not isinstance(v, str)
                                                          else v for v in r] for r in side["rows"]])]
        elif side.get("n_rows") == 0:
            body[0] += " (empty on the captured data)"
        return "\n".join(body)

    if ppl.get("status") not in (None, "ok"):
        err = ppl.get("error") or {}
        parts.append("OS-OPT PPL: %s, `%s`: %s" % (ppl["status"], err.get("type"), code(err.get("reason"))))
    if ch.get("status") not in (None, "ok"):
        if same.get("ch") is False:
            parts.append("ClickHouse: the captured text differs from the current catalog text (fixed after the "
                         "capture); its answer is not shown.")
        else:
            parts.append("ClickHouse: error `%s`." % (ch.get("error") or {}).get("code_name"))
    verdict = ppl.get("verdict")
    if verdict:
        parts.append("Answer check: **%s** under rule `%s`%s." % (
            verdict, a.get("rule"), " (both answers empty or zero, so not informative)" if ppl.get("degenerate") else ""))
    if ch.get("status") == "ok" and same.get("ch"):
        if verdict == "approx" and a.get("ref"):
            parts.append(rows_block(dict(a["ref"], kinds=ch.get("kinds")), "ClickHouse exact reference (rule `%s`; "
                                    "both engines' approximate values were within its tolerance)" % a.get("rule")))
        else:
            parts.append(rows_block(ch, "ClickHouse answer"))
    if ppl.get("status") == "ok" and same.get("ppl"):
        if verdict == "match":
            parts.append(rows_block(ppl, "OS-OPT answer (matched exactly)"))
        else:
            cols = ppl.get("columns") or []
            parts.append("OS-OPT columns, in response order: " + ", ".join(code(c) for c in cols) +
                         ("; rows not shown because the check was `%s`, not an exact match." % verdict if verdict
                          else "; rows not shown because no answer check ran."))
    return "\n\n".join(parts)


def query_block(q, params, pools_doc, mem, ans):
    qid = q["id"]
    lit = literals(q, params, pools_doc, 1, 0, "val")
    eq = q.get("equivalence") or {}
    mm = mem[qid]
    facts = [["What it measures", q.get("intent") or q.get("title", "")],
             ["Level", level_name(q)],
             ["Use cases", use_case_names(q)],
             ["Source", q.get("source", "") + ((" (also covers %s)" % ", ".join(q["covers"])) if q.get("covers") else "")
              + (("; " + " ".join(q["source_notes"])) if q.get("source_notes") else "")],
             ["File", "`queries/catalog/%s`; reads %s" % (q["_file"], DATA.get(q.get("data"), q.get("data", "")))],
             ["Window", "%s (offsets %s)" % (q["window"], ", ".join(map(str, params["windows"][str(q["window"])]
                                                                         ["offsets"])))],
             ["Selectivity", q.get("selectivity", "")],
             ["Parameters", ", ".join(code(p) for p in q.get("params") or [])],
             ["Answer rule", code(json.dumps(eq, ensure_ascii=False))],
             ["Translation", q.get("translation", "") + ((" (probe %s)" % q["probe"]) if q.get("probe") else "")],
             ["T0 tests", ", ".join(mm["tests"]) or "none"],
             ["T1 tests", ", ".join(mm["t1"]) or "none"],
             ["Mixes", ", ".join(mm["mixes"]) or "none"],
             ["Dashboards / alerts", ", ".join(mm["dash"] + ["alert template (%s)" % a for a in mm["alerts"]]) or "none"],
             ["Query sets", ", ".join(mm["sets"]) or "none"]]
    if q.get("risk"):
        facts.append(["PPL feature at risk", q["risk"]])
    if q.get("unsupported"):
        facts.append(["Known exclusion", "; ".join("%s: %s" % (k, v) for k, v in q["unsupported"].items())])
    body = [table(["Item", "Value"], facts), "", "Limits that apply:", ""]
    body += ["- " + x for x in limits_of(q)]
    body += ["", "**Templates** (as stored in the catalog):", ""]
    body += ["PPL:", "", fence(q["ppl"], "")]
    if q.get("opensearch_sql"):
        body += ["", "OpenSearch SQL variant (TC-VAL-01 and TC-CAP-01 only):", "", fence(q["opensearch_sql"], "sql")]
    body += ["", "ClickHouse SQL:", "", fence(q["clickhouse_sql"], "sql")]
    if q["_macros"] and any("${%s}" % k in (q.get("ppl", "") + q.get("clickhouse_sql", "")) for k in q["_macros"]):
        used = [k for k in q["_macros"] if "${%s}" % k in q.get("ppl", "") + q.get("clickhouse_sql", "")]
        body += ["", "Macros of the file used here: " + "; ".join("%s = %s" % (code("${%s}" % k),
                                                                              code(" ".join(q["_macros"][k].split())))
                                                                for k in used)]
    shown = {k: v for k, v in lit.items() if k in ("t0", "t1") or k in (q.get("params") or []) or
             ("${%s}" % k in q.get("ppl", "") + q.get("clickhouse_sql", "") and k not in TARGETS)}
    body += ["", "**Rendered**, round 1, literal set 0 on the unshifted window (the pool elements of the TC-VAL-01 "
             "set 0 of round 1; serial and validation executions move the window by their own seconds, open-loop "
             "requests by their sequence number in the step, D-94): "
             + ", ".join("%s=%s" % (k, code(v)) for k, v in sorted(shown.items())),
             "", "PPL sent to OS-OPT:", "", fence(expand(q["ppl"], lit, q["_macros"]), "")]
    if q.get("opensearch_sql"):
        body += ["", "OpenSearch SQL sent:", "", fence(expand(q["opensearch_sql"], lit, q["_macros"]), "sql")]
    chx = expand(q["clickhouse_sql"], lit, q["_macros"])
    body += ["", "ClickHouse SQL sent (database `%s`):" % CH_DB, "", fence(chx, "sql")]
    rules_used = [eq.get("rule")] + list((eq.get("metrics") or {}).values())
    if any(r in ("percentile", "distinct", "topn_by_approx_metric") for r in rules_used):
        body += ["", "Exact reference, ClickHouse only, never timed (D-25):", "", fence(exact_reference(chx), "sql")]
    if eq.get("rule") in ("any_n", "sorted_prefix"):
        body += ["", "Row checks of the rule, ClickHouse only: `SELECT count() AS n FROM (<text without its final "
                 "LIMIT>)`, then `SELECT * FROM (<text without LIMIT and LIMIT BY>) WHERE row_id IN (<ids returned>)` "
                 "(or `WHERE toUnixTimestamp64Milli(`@timestamp`) IN (...)` when `row_id` is not returned)."]
    body += ["", render_answer(qid, q, ans)]
    capture("queries", qid, {
        "id": qid, "title": q["title"], "level": q.get("level"), "use_cases": q.get("use_cases") or [],
        "data": q.get("data"), "source": q.get("source"), "file": "queries/catalog/" + q["_file"],
        "facts": facts, "limits": limits_of(q),
        "template": {"ppl": q["ppl"], "opensearch_sql": q.get("opensearch_sql"), "clickhouse_sql": q["clickhouse_sql"]},
        "rendered": {"round": 1, "literal_set": 0, "literals": shown, "ppl": expand(q["ppl"], lit, q["_macros"]),
                     "opensearch_sql": expand(q["opensearch_sql"], lit, q["_macros"]) if q.get("opensearch_sql") else None,
                     "clickhouse_sql": chx, "clickhouse_database": CH_DB},
        "answer_markdown": render_answer(qid, q, ans), "markdown": "\n".join(body)})
    return details("<b>%s</b> %s" % (qid, q["title"].replace("<", "&lt;")), "\n".join(body))


def appendix_b(qs, params, pools_doc, mem, ans):
    out = ["## Appendix B. Exact queries (%d, the unified query set, by level)" % len(qs), ""]
    out += [envelope_section(qs, params, pools_doc)]
    out += ["### B.1 Queries", "",
            "Each block: the facts of the catalog entry, which tests and mixes run it (resolved from "
            "`plans/headline-T0.yaml`, `plans/T1.yaml` and `queries/catalog/mixes.yaml`; timed tests drop queries "
            "marked `unsupported`), the limits that apply, the templates, the same texts rendered with the round-1 "
            "literal set 0 of the tier M pools, and a short answer preview. Previews come from answers captured once "
            "per query on real engines on tier S (seed 42) on a dataset build that predates the v0.2.0 body formats "
            "and qlogs columns, so most qlogs answers there are empty or zero; they show the shape of the answer, "
            "not tier M values, and carry no timings. OS-OPT rows are shown only where the answer check matched "
            "exactly. Previews were captured under the source ids; one is shown only when the text is unchanged.", "",
            "Each query has one level (its complexity) and one or more use cases (who would run it); reports score "
            "both, and use cases overlap.", ""]
    for n in sorted(LEVELS):
        out += ["#### Level %d: %s" % (n, LEVELS[n]), ""]
        out += [query_block(qs[k], params, pools_doc, mem, ans) for k in qs if qs[k].get("level") == n]
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------- Appendix C
CHECKS = {
    "identity_os": "source={index} | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = {c} "
                   "| stats count() as n, sum(a) as s1, sum(b) as s2, sum(c) as s3",
    "identity_ch": "SELECT count() AS n, sum(RowId % 1000003) AS s1, sum((RowId * 7919) % 1000003) AS s2, {c} AS s3 "
                   "FROM {db}.{t}",
    "storage_os": "GET /_cat/indices/{index}?format=json&bytes=b",
    "storage_ch": "SELECT sum(rows), sum(bytes_on_disk), sum(data_compressed_bytes),\n"
                  "        sum(data_uncompressed_bytes), count() FROM clusterAllReplicas(obench, system.parts)\n"
                  "        WHERE database = '{db}' AND table = '{t}_local' AND active",
    "health_os": "GET /_cluster/health?timeout=5s",
    "health_ch": "SELECT (SELECT count() FROM system.merges), (SELECT count() FROM system.mutations WHERE NOT is_done), "
                 "uptime()",
    "start_os": "GET /_nodes/stats/jvm",
    "start_ch": "SELECT toUnixTimestamp(now()) - uptime()",
    "version_os": "GET /",
    "version_ch": "SELECT version(), (SELECT value FROM system.build_options WHERE name = 'GIT_HASH')",
    "settings_os": "GET /_cluster/settings?flat_settings=true&include_defaults=true",
    "g11_1": "SELECT name, value, toString(tier) FROM system.settings WHERE changed",
    "g11_2": "SELECT name, value, toString(tier) FROM system.merge_tree_settings WHERE changed",
    "g11_3": "SELECT name, value, toString(tier) FROM system.settings WHERE name IN ('async_insert', "
             "'distributed_foreground_insert', 'max_execution_time', 'output_format_json_quote_64bit_integers', "
             "'default_format')",
    "rowid_os": "source={index} | where row_id >= {a} and row_id <= {b} | fields row_id | head 10000",
    "rowid_ch": "SELECT count(), uniqExact(RowId) FROM {db}.{t} WHERE RowId >= {lo} AND RowId <= {hi}",
    "facts_os": "GET /; GET /_nodes/os,jvm,process; GET /_cluster/settings?include_defaults=true&flat_settings=true; "
                "GET /_cat/nodes?format=json&h=id,name,node.role,heap.max,ram.max,cpu,uptime",
    "telemetry_os": "GET /_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker",
    "bulk_query": "?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type",
}
INVARIANTS = {   # G-17 on the loaded ClickHouse logs table; {t} = <db>.otel_logs
    "I-1": "SELECT countIf(NOT match(Body, 'logtype=ws:access[^\\\\n]*?http_status=[0-9]+[^\\\\n]*?uri=\"[^\\\\n]*?"
           "user_agent=\"[^\\\\n]*?true_client_ip=')) + countIf(countSubstrings(Body, 'http_status=') != 1) + "
           "countIf(extract(Body, 'http_status=([0-9]+)') != HttpStatus) FROM {t} WHERE LogType = 'ws:access' AND "
           "RowId < 1000000000000",
    "I-2": "SELECT countIf(match(lower(Body), '(^|[^a-z0-9_])logtype[^a-z0-9_]+ws[^a-z0-9_]+access([^a-z0-9_]|$)') AND "
           "position(Body, 'logtype=ws:access') = 0) FROM {t} WHERE RowId < 1000000000000",
    "I-3": "SELECT countIf(match(lower(Body), '(^|[^a-z0-9_])level[^a-z0-9_]+error([^a-z0-9_]|$)') AND "
           "position(Body, '\"level\":\"ERROR\"') = 0) FROM {t} WHERE RowId < 1000000000000",
    "I-4": "SELECT countIf(NOT match(Body, '[A-Za-z0-9_]')) + countIf(isValidJSON(Body) AND JSONHas(Body, 'LOG_LEVEL') "
           "AND JSONExtractString(Body, 'LOG_LEVEL') = '') FROM {t} WHERE RowId < 1000000000000",
    "I-5": "SELECT countIf(match(Body, '[^\\\\x00-\\\\x7F]')) FROM {t} WHERE RowId < 1000000000000",
    "I-6": "SELECT ServiceName, count(), countIf(positionCaseInsensitive(Body, 'error') > 0) FROM {t} "
           "WHERE RowId < 1000000000000 GROUP BY ServiceName",
}
REQUEST_RECORD = ("query_id, qid, purpose, iter, literal_key, step, stream, t_sched_ns, t_start_ns, t_end_ns, "
                  "latency_ms, latency_corr_ms, status, http_status, n_rows, n_bytes, error, server_query_id, client")


def insert_sql(rows, sig):
    cols = rows[sig]["ch_columns"]
    struct = ", ".join("%s %s" % (s, t) for _, s, t in cols).replace("'", "''")
    return ("INSERT INTO %s.otel_%s (%s) SELECT %s FROM input('%s') FORMAT Parquet" % (
        CH_DB, sig, ", ".join(c for c, _, _ in cols), ", ".join(s for _, s, _ in cols), struct))


def common_checks(rows):
    lt, st = "otel_logs", "otel_spans"
    g = {}
    g["identity"] = "\n".join([
        "Row identity (G-03), after every load, compared with the manifest's `checksums` (count, sum of row_id mod "
        "1,000,003, sum of row_id x 7919 mod 1,000,003, and the sum of body characters for logs or of duration mod "
        "1,000,003 for spans). OS-OPT runs it in PPL because the Optimized engine has no `_count` API:", "",
        fence("\n".join([CHECKS["identity_os"].format(index=TARGETS["os_logs"], c="length(body)"),
                         CHECKS["identity_os"].format(index=TARGETS["os_spans"], c="duration_ns % 1000003"),
                         CHECKS["identity_os"].format(index=TARGETS["os_qlogs"], c="length(body)")])), "",
        fence("\n".join([CHECKS["identity_ch"].format(c="sum(lengthUTF8(Body))", db=CH_DB, t=lt),
                         CHECKS["identity_ch"].format(c="sum(Duration % 1000003)", db=CH_DB, t=st)]), "sql")])
    g["health"] = "\n".join([
        "Cluster health (G-04), before and after every phase. OS-OPT: " + code(CHECKS["health_os"]) + "; pass when "
        "`status` is `green`, `number_of_data_nodes` equals the topology, and `relocating_shards`, "
        "`initializing_shards`, `unassigned_shards` are 0. ClickHouse, on every node:", "",
        fence(CHECKS["health_ch"], "sql"), "",
        "pass when every node answers and, at phase start, merges and unfinished mutations are 0 (the check repeats "
        "every 5 s for up to 600 s before a unit); after a phase, running merges and mutations are recorded, not "
        "failed (D-68)."])
    g["restart"] = ("No restart (G-08), before and after every phase that restarts nothing: OS-OPT %s, start = "
                    "`jvm.timestamp - jvm.uptime_in_millis` per data node; ClickHouse %s per node; equal within 5 s."
                    % (code(CHECKS["start_os"]), code(CHECKS["start_ch"])))
    return g


TYPE_TEXT = {
    "qualify": lambda t, p, rows: [
        "Runs on the ClickHouse hosts and the clients over SSH (OS-OPT is a managed service with no host access).",
        {"TC-ENV-01": "Host audit of every CH node and client: instance type, CPU model, vendor, nproc, threads per "
                      "core, kernel, AMI, AZ, OS, clocksource; all equal (microcode and memory-derived kernel values "
                      "are not compared). The audit is repeated before each unit (G-05).",
         "TC-ENV-02": "On every CH node, four fio jobs on the data volume, each `fio --name <job> --filename "
                      "/var/lib/clickhouse/obench-fio.dat --size 4G --rw <rw> --bs <bs> --direct 1 --ioengine libaio "
                      "--iodepth 32 --numjobs 1 --time_based --runtime %s --ramp_time 2 --group_reporting "
                      "--output-format json` with (seqread, read, 1M), (seqwrite, write, 1M), (randread, randread, 4k), "
                      "(randwrite, randwrite, 4k); pass when IOPS and MiB/s are within %s across nodes."
                      % (p.get("seconds"), p.get("max_spread")),
         "TC-ENV-03": "`iperf3 -s -D -1 -p 5201` on each CH node, then from each client `iperf3 -c <node> -P 8 -t %s "
                      "-J`; pass when Gbps is within %s across paths." % (p.get("seconds"), p.get("max_spread")),
         "TC-ENV-04": "`sysbench cpu --threads=<n> --time=<s> run` with n = %s on every CH node; a node more than %s "
                      "slower than the fastest is stopped and started (a new physical host), at most %s times."
                      % (p.get("threads"), p.get("max_slowdown"), p.get("max_moves"))}.get(t["id"], "")],
    "calibrate": lambda t, p, rows: [
        "No-op round trips, %s per system from the client that drives that system on the pooled connections, then %d "
        "that each open a new connection (TCP connect and TLS handshake; `fresh_noops`, at least 20; D-92): OS-OPT "
        "signed `GET /`; ClickHouse `SELECT 1` with the query parameters of B.0." % (
            p.get("noops"), max(20, int(p.get("fresh_noops", 50)))),
        "Cross-check A/B/A on queries %s: %s requests by `curl -K <config>` (one process, connection reused, "
        "`time_total` per request), then %s by the driver, then curl again, on the same endpoint (one ClickHouse node "
        "for all three passes), each pass on texts of its own (D-94). Pass when the driver median lies between the "
        "two curl "
        "medians or within max(%s%%, %s ms) of the nearer one." % (
            ", ".join(t["_qids"]), p.get("cross_iters"), p.get("cross_iters"), p.get("agree_pct"), p.get("agree_ms"))],
    "compat": lambda t, p, rows: [
        "Before the units of each round, per system:",
        "- G-01 versions: `DescribeDomain` (`EngineVersion`, `ServiceSoftwareOptions`: `CurrentVersion`, "
        "`UpdateStatus`, `Processing`), OS-OPT %s (`version.number`), ClickHouse on every node `%s`; pass when equal "
        "to `versions.lock.json` and no update is pending or in progress." % (code(CHECKS["version_os"]),
                                                                             CHECKS["version_ch"]),
        "- G-11 GA only, on every ClickHouse node: `%s`; `%s`; `%s`; pass when every row has tier `Production` and no "
        "name starts with `allow_experimental_` or `allow_beta_`." % (CHECKS["g11_1"], CHECKS["g11_2"], CHECKS["g11_3"]),
        "- G-14 OS-OPT settings: %s; records `analytics.shard_bucket_oversampling_factor`, "
        "`plugins.ppl.join.subsearch_maxout` and `plugins.query.size_limit` from `transient`, `persistent` or "
        "`defaults`; fails if the first cannot be read or any value changes within the round." % code(
            CHECKS["settings_os"]),
        "- G-15 template re-test (OS-OPT, reported, not blocking): indices from the unmodified AWS OTel templates "
        "(`schemas/opensearch/otel-*-template.json`) are created, loaded with the repro data set, flushed, and their "
        "shard states, health and PPL row count recorded; then deleted.",
        "- G-18 qlogs source: each PPL text of a query on the OTel v1.2 layout (`data: qlogs`), "
        "whitespace-normalised, equals its SHA-256 in `queries/catalog/qlogs.sha256` (the unified set's text).",
        "- Explain of every catalog text (`POST /_plugins/_ppl/_explain` and `/_plugins/_sql/_explain` with "
        "`{\"query\": ...}`; ClickHouse `EXPLAIN <text>`); a text whose target does not exist yet is marked "
        "deferred and explained again in TC-CAP-01.",
        "- Facts recorded per run: " + code(CHECKS["facts_os"]) + "."],
    "ingest": lambda t, p, rows: [
        "Loads %s on OS-OPT and %s on ClickHouse from the tier's canonical Parquet files, one system at a time "
        "(`exclusive`), all targets of the system at once from both clients, at the loader setting frozen by the "
        "sweep (D-50, D-70). Leftover targets of the same name are dropped first." % (
            ", ".join(p["targets"]["os"]), ", ".join(p["targets"]["ch"])),
        "OS-OPT: `PUT /<index>` with the mapping file of A.1 plus `index.number_of_shards` (data nodes) and "
        "`index.number_of_replicas` (0); then bulk requests of up to 10 MB, `Content-Type: application/x-ndjson`, "
        "signed as in B.0. Parquet path: `POST /_bulk%s`, action line `{\"index\": {\"_index\": \"<index>\"}}`; "
        "pre-built path (tier M): `POST /<index>/_bulk%s`, action line `{\"index\":{}}`, bodies streamed from the "
        "pre-built set. The number of bulks in flight is the frozen setting, split over the two clients. A 429 is "
        "retried with backoff from 1 s doubling to 30 s; items answered 429 are re-sent; no response, 502, 503 or "
        "504 is resolved by the row-id check below, never re-sent blindly (D-69). After the load: "
        "`POST /<index>/_refresh`." % (CHECKS["bulk_query"], CHECKS["bulk_query"]),
        "ClickHouse, on every node: `CREATE DATABASE IF NOT EXISTS %s`, the DDL of A.1 with `obench.otel_<t>` "
        "renamed to `%s.otel_<t>_local`, then `CREATE TABLE IF NOT EXISTS %s.otel_<t> AS %s.otel_<t>_local ENGINE = "
        "Distributed(obench, %s, otel_<t>_local, if(TraceId = '', cityHash64(RowId), cityHash64(TraceId)))`. One insert per Parquet file, the file as the "
        "request body, the statement in the `query` URL parameter with `async_insert=0` and "
        "`distributed_foreground_insert=1`; inserts are spread over the nodes, the number in flight is the frozen "
        "setting. Logs statement:" % (CH_DB, CH_DB, CH_DB, CH_DB, CH_DB),
        fence(insert_sql(rows, "logs"), "sql"),
        "Spans statement:",
        fence(insert_sql(rows, "spans"), "sql"),
        "Ambiguous outcome (D-69). OS-OPT: `POST /<index>/_refresh`, then, 5,000 ids per request,",
        fence(CHECKS["rowid_os"].format(index="<index>", a="<a>", b="<b>")),
        "repeated every 30 s until two readings agree and 90 s have passed (at most 900 s); missing documents are "
        "sent again, a document present twice fails the load. ClickHouse, the file's RowId range from the Parquet "
        "statistics:",
        fence(CHECKS["rowid_ch"].format(db=CH_DB, t="otel_<t>", lo="<first>", hi="<last>"), "sql"),
        "0 rows: the file is sent again; all rows once: done; anything else fails the load.",
        "Recorded per request: end time, latency, documents or rows, bytes, HTTP status, items answered 429 and "
        "item errors; per client a 5 s CPU sample. Scored rate: logs + spans rows over the time until both "
        "finished. Gate: G-03 (identity below) on every target."],
    "storage": lambda t, p, rows: [
        "After the load has settled, per target: OS-OPT %s (`store.size`, `pri.store.size`; one number per index) "
        "and the identity PPL for the row count; ClickHouse:" % code(CHECKS["storage_os"].format(index="<index>")),
        fence(CHECKS["storage_ch"].format(db=CH_DB, t="otel_<t>"), "sql"),
        "plus the change of the CloudWatch `RemoteStorageUsedSpace` domain metric over the load (OS-OPT)."],
    "validate": lambda t, p, rows: [
        "Joint unit, both engines. For every query (all 63) and literal sets 0..%d of the round (`val` purpose): the "
        "rendered PPL to OS-OPT and the ClickHouse text, then, by rule, the exact reference, the row-count and "
        "row-fetch checks and the join right-side count (Appendix B, each query); queries with an OpenSearch SQL "
        "variant also send it and compare it with the ClickHouse answer. Timeout %s s. Every answer is saved "
        "(`answers-os.jsonl`, `answers-ch.jsonl`, `answers-ref.jsonl`)%s." % (
            int(p.get("literal_sets", 3)) - 1, p.get("timeout_s"),
            ", and each OS-OPT and ClickHouse response body as received (`raw-os.jsonl.gz`, `raw-ch.jsonl.gz`; the "
            "SQL variant's in `raw-os-sql.jsonl.gz`%s; D-130)" % "".join(
                ", the %s index's in `raw-%s-os.jsonl.gz` and `raw-%s-ch.jsonl.gz`" % (v, v, v)
                for v in p.get("os_variants") or []) if p.get("raw_responses", True) else ""),
        "Then G-17 on the loaded ClickHouse logs table (`{t}` = `%s.otel_logs`); I-6 is compared with "
        "`error_share` of the dataset's `pools.json`:" % CH_DB,
        fence("\n".join("%s: %s" % (k, v) for k, v in INVARIANTS.items()), "sql"),
        "Gates: G-02 (outcome `match` or `approx`), G-13 (result size, join right side), G-17."],
    "first_run": lambda t, p, rows: [
        "One execution per query (all 63 except the unsupported ones), in an order shuffled with a seed derived from "
        "the test id and round, with the reserved `first_run` literal set (never used on that load before). No "
        "cache-clear command. Timeout %s s." % p.get("timeout_s")],
    "serial": lambda t, p, rows: [
        "Per query, one at a time, in an order shuffled with a seed derived from the test id and round: %s warm-up "
        "executions (recorded, not scored), then hot iterations until %s iterations or %s s, at least %s; iteration "
        "i uses literal set i of the rotation (warm-up 0..%d, hot from %d), and every execution moves its window end "
        "by its own seconds, so no text repeats on the load (D-94). Timeout %s s; a timeout counts as an error." % (p.get("warmup"), p.get("max_iter"), p.get("max_s"), p.get("min_iter"), int(p.get("warmup", 0)) - 1,
                    int(p.get("warmup", 0)), p.get("timeout_s"))],
    "aa": lambda t, p, rows: [
        "The TC-SER-01 procedure (%s warm-up, %s..%s hot iterations, %s s) run %s times back to back on the same load "
        "over the query set; drift per query between the passes, its p90 enters the tie rule." % (
            p.get("warmup"), p.get("min_iter"), p.get("max_iter"), p.get("max_s"), p.get("passes"))],
    "cold": lambda t, p, rows: [
        "Runs only when %s passed (not met on the tested build, D-43). Per query, in a shuffled order: reboot every "
        "data node (OS-OPT `StartDomainMaintenance REBOOT_NODE` one node at a time; ClickHouse EC2 reboot), check "
        "uptimes and a no-op round trip, then one execution with the reserved `cold` literal set and %s post-cold "
        "executions. Timeout %s s." % (p.get("requires_gate"), p.get("post_cold"), p.get("timeout_s"))],
    "sweep": lambda t, p, rows: [
        "Open-loop Poisson arrivals over mix %s (weights in Appendix B and `mixes.yaml`): each request draws its query "
        "by weight and its literals by the rotation rule (`sweep` purpose), from a seed derived from the test id, "
        "round and step, so both engines get the same sequence; request n of a query in a step also moves its window "
        "end by its sequence number, so a text rarely repeats within a step (D-94). Capacity estimate = %s workers / "
        "weighted TC-SER-01 hot median; planned steps %s%% of it, each %s s warm-up + %s s measured; timeout %s s. "
        "Knee search (D-79): the climb stops after 2 saturated steps in a row; when the lowest step is already "
        "saturated the rate is halved, up to 6 times; while no step saturates, steps at 1.5x the rate are added "
        "(D-77); then at most 3 bisection steps, until the last good and first bad rates are within 10%%; the knee "
        "step is repeated %s times in total. The knee is read at the mix's planned p99 target (D-95), and the knees "
        "at %s are then bracketed to the same resolution. A step's in-flight cap is at least ceil(rate x %s s) and "
        "never under %s, with at most %s in flight per driver process (D-96); before each step the driver waits until "
        "the system runs no query of the previous step, at most %s s, and records the wait (D-97). Each request is "
        "prepared (rendered, encoded, signed) before its "
        "scheduled time and sent by its own worker; the scheduler never waits longer than 50 ms at once. Latency for "
        "the SLO is measured from the scheduled send time." % (
            p.get("mix"), (p.get("capacity") or {}).get("workers"), p.get("steps_pct"), p.get("warmup_s"),
            p.get("measure_s"), p.get("timeout_s"), p.get("knee_repeats"),
            ", ".join("%g s" % (float(ms) / 1000) for ms in p.get("bracket_targets_ms") or []),
            "%g" % (float(p.get("inflight_target_ms") or 0) / 1000), p.get("workers"), p.get("per_proc_inflight"),
            p.get("drain_max_s")),
        "Gates: G-06 (scheduler lag p99 < %s ms, client CPU p95 < 70%%), G-07 (errors < 0.1%% per step up to the "
        "knee). A full in-flight cap is system backpressure only when the step missed its target with a cap of at "
        "least rate x target; otherwise the step is a tool limit, and a knee or saturation it sets is read as a "
        "lower bound (D-93)." % p.get("lateness_ms")],
    "under_ingest": lambda t, p, rows: [
        "A steady log stream at %s of the lower of the two TC-ING-01 rates (the same absolute rate on both engines) "
        "replays rows of the round's canonical log files with new row ids above 10^12 and the current time: OS-OPT "
        "`_bulk` NDJSON, ClickHouse `INSERT ... FORMAT JSONEachRow` with `async_insert=0`, one batch every interval "
        "at absolute deadlines. At the same time, mix %s open-loop at %s of the lower of the two TC-CON-01 knees, "
        "%s s warm-up + %s s measured, up to %s concurrent requests, timeout %s s." % (
            p.get("ingest_fraction"), p.get("mix"), p.get("rate_fraction"), p.get("warmup_s"), p.get("measure_s"),
            p.get("workers"), p.get("timeout_s"))],
    "freshness": lambda t, p, rows: [
        "While a log stream runs at %s of the lower TC-ING-01 rate: %s marker row(s) per second for %s s, each a single "
        "row in its own request whose body carries the marker id; every %s s each pending marker is looked up with "
        "FRS-MARKER until it is visible or %s s have passed. Timeout %s s per lookup." % (
            p.get("ingest_fraction"), p.get("markers_per_s"), p.get("duration_s"), p.get("poll_s"), p.get("give_up_s"),
            p.get("timeout_s"))],
    "dashboard": lambda t, p, rows: [
        "Virtual users, half on each of %s; each refreshes its dashboard every 30 s from a seeded random start offset, "
        "and a refresh sends all panels at once. Steps %s users (doubling while the last step passes, up to %s), "
        "each 60 s warm-up + 180 s measured; the reading is the time from the scheduled refresh to the last panel's "
        "response. Target p99 <= %s ms with no failed refresh." % (
            ", ".join(p.get("dashboards") or []), p.get("users"), p.get("max_users"), p.get("target_p99_ms"))],
    "alerts": lambda t, p, rows: [
        "Rules built from the templates (window-only templates once each, per-service templates once per service of "
        "the `service` pool); rule k gets a seeded phase inside the 60 s period and evaluates every period over the "
        "15-minute window ending at its evaluation time. Steps %s rules, each 60 s warm-up + 180 s measured, up to %s "
        "concurrent requests; stop at p99 > %s ms or errors > %s. Target p99 <= %s ms and no evaluation later than "
        "its period." % (p.get("rules"), p.get("workers"), p.get("stop_p99_ms"), p.get("stop_error_rate"),
                         p.get("target_p99_ms"))],
    "window": lambda t, p, rows: [
        "Per query and window %s: %s warm-up and %s hot executions with rotated offsets of that window, each on a "
        "window of its own (D-94; qlogs texts change only in their time literals); a cell whose warm-up answer "
        "reaches the result cap is skipped. Timeout "
        "%s s." % (p.get("windows"), p.get("warmup"), p.get("iters"), p.get("timeout_s"))],
    "isolation": lambda t, p, rows: [
        "Mix %s open-loop at %s of the lower TC-CON-01 knee, %s s warm-up + %s s measured, with %s closed-loop heavy "
        "streams; a heavy stream runs %s on %s windows back to back (timeout %s s), each execution on a window of its "
        "own, and stops when it has used its share of texts (D-94). Reading: mix p99 relative to the "
        "case without heavy streams." % (p.get("mix"), p.get("rate_fraction"), p.get("warmup_s"), p.get("measure_s"),
                                         p.get("streams"), p.get("heavy"), p.get("heavy_window"),
                                         p.get("heavy_timeout_s"))],
    "soak": lambda t, p, rows: [
        "Mix %s open-loop at %s of the lower TC-CON-03 knee for %s s, read in %s s windows (p99 and errors per window), "
        "timeout %s s." % (p.get("mix"), p.get("rate_fraction"), p.get("duration_s"), p.get("window_s"),
                           p.get("timeout_s"))],
    "limits": lambda t, p, rows: [
        "Each probe once per window %s with the reserved `probe` literal set, G-04 before and after each; outcome "
        "completed, timeout, memory or breaker error, result cap (OS-OPT answer at 10,000 rows), error, plus a node "
        "health change. Answers saved; listed, not timed. Timeout %s s." % (p.get("windows"), p.get("timeout_s"))],
    "scaling": lambda t, p, rows: [
        "Loads tier %s into its own names (suffix `%s`) with the TC-ING-01 requests, checks identity, runs the "
        "TC-SER-01 procedure with %s warm-up and %s..%s hot iterations (%s s) over the query list, then drops the "
        "targets." % (p.get("load_tier"), p.get("targets_suffix"), p.get("warmup"), p.get("min_iter"),
                      p.get("max_iter"), p.get("max_s"))],
    "capability": lambda t, p, rows: [
        "Explains every catalog text on its engine (B.0 explain endpoints, `EXPLAIN` on ClickHouse); executes the "
        "capability probes %s once each; lists catalog entries marked `unsupported` with their reason, queries that "
        "failed to execute in TC-VAL-01 with the error, and queries not scored by TC-VAL-01 or G-13." % (
            ", ".join(p.get("probes") or []))],
}


def extra_query_block(name, eq, params):
    q = dict(eq, id=name, _macros={})
    lines = []
    lit = literals(q, params, {}, 1, 0, "probe") if not q.get("params") or q["params"] == ["window"] else None
    for key, lang in (("ppl", ""), ("opensearch_sql", "sql"), ("clickhouse_sql", "sql")):
        if q.get(key):
            lines += ["%s template:" % {"ppl": "PPL", "opensearch_sql": "OpenSearch SQL",
                                        "clickhouse_sql": "ClickHouse SQL"}[key], "", fence(q[key], lang), ""]
            if lit:
                lines += ["Rendered (round 1, `probe` set 0):", "", fence(expand(q[key], lit), lang), ""]
    return details("<b>%s</b> %s (plan-local query)" % (name, eq.get("title", "")), "\n".join(lines))


def appendix_c(qs, params, mixes, plan_t0, plan_t1, plan_trial, rows):
    g = common_checks(rows)
    out = ["## Appendix C. What each test sends", "",
           "From `plans/headline-T0.yaml` (T0, %d rounds, tier %s), `plans/T1.yaml` (T1, %d rounds) and "
           "`plans/T1-trial.yaml` (one T1 tuning trial). Every query request uses the envelope of B.0. Every unit "
           "writes one request record per request (`requests.parquet`) with the columns `%s`. The latency is "
           "`t_end_ns - t_start_ns` from the client's monotonic clock; for open-loop tests `latency_corr_ms` is "
           "measured from the scheduled send time `t_sched_ns`." % (
               plan_t0["rounds"], plan_t0["tier"], plan_t1["rounds"], REQUEST_RECORD), "",
           "### C.0 Checks around every unit", "",
           g["health"], "", g["restart"], "",
           "Telemetry during every phase: OS-OPT " + code(CHECKS["telemetry_os"]) + " every 1 s from the client; "
           "ClickHouse `system.metric_log`, `system.asynchronous_metric_log`, `system.query_log` of the phase window "
           "and `system.parts` / `system.merges` snapshots per node; a 1 s host sampler on every EC2 host; CloudWatch "
           "`AWS/ES` metrics of the domain after the round (G-10).", "",
           g["identity"], "",
           "### C.1 Tests", ""]
    defaults = plan_t0.get("defaults") or {}
    for t in plan_t0["tests"]:
        p = dict(defaults.get(t["type"]) or {})          # plan defaults apply by test type
        p.update(t.get("params") or {})
        qids = test_queries(t, qs, plan_t0, mixes)
        rounds = t.get("rounds", "all")
        facts = [["Type / phase", "%s / %s" % (t["type"], t.get("phase", "run"))],
                 ["Rounds", ", ".join(map(str, rounds)) if isinstance(rounds, list) else "every round"],
                 ["Systems", ", ".join(t.get("systems") or plan_t0["systems"])],
                 ["In T1", "yes" if any(x["id"] == t["id"] for x in plan_t1["tests"]) else "no"],
                 ["In a T1 trial", "yes" if any(x["id"] == t["id"] for x in plan_trial["tests"]) else "no"],
                 ["Parameters (plan defaults merged)", code(json.dumps(p, ensure_ascii=False))]]
        if t.get("queries") is not None:
            facts.append(["Queries", "%s: %s" % (code(json.dumps(t["queries"])), ", ".join(qids) or "none")])
        if t.get("optional"):
            facts.append(["Optional", "yes"])
        body = [table(["Item", "Value"], facts), ""]
        fn = TYPE_TEXT.get(t["type"])
        if fn:
            for x in fn(dict(t, _qids=qids), p, rows):
                if x:
                    body += [x, ""]
        if t["type"] in ("ingest", "scaling"):
            body += [g["identity"], ""]
        for qn in (t.get("queries") or []) if isinstance(t.get("queries"), list) else []:
            if qn in (plan_t0.get("extra_queries") or {}):
                body.append(extra_query_block(qn, plan_t0["extra_queries"][qn], params))
        for pn in (t.get("params") or {}).get("probes") or []:
            body.append(extra_query_block(pn, plan_t0["extra_queries"][pn], params))
        if "set:limits" in str(t.get("queries")):
            body.append(extra_query_block("LIM-TOPTRACE", plan_t0["extra_queries"]["LIM-TOPTRACE"], params))
        t1 = next((x for x in plan_t1["tests"] if x["id"] == t["id"]), None)
        p1 = dict((plan_t1.get("defaults") or {}).get(t["type"]) or {}, **((t1 or {}).get("params") or {})) if t1 else None
        capture("tests", t["id"], {
            "id": t["id"], "title": t.get("title", ""), "type": t["type"], "phase": t.get("phase", "run"),
            "queries": qids, "facts": facts, "markdown": "\n".join(body),
            "conditions": [c for c in (
                {"plan": "T0", "file": "plans/headline-T0.yaml", "tier": plan_t0.get("tier"),
                 "rounds": rounds if isinstance(rounds, list) else "every round",
                 "systems": t.get("systems") or plan_t0["systems"], "params": p},
                {"plan": "T1", "file": "plans/T1.yaml", "tier": plan_t1.get("tier") or plan_t0.get("tier"),
                 "rounds": (t1 or {}).get("rounds", "every round"), "systems": (t1 or {}).get("systems") or
                 plan_t1.get("systems") or plan_t0["systems"], "params": p1} if t1 else None,
                {"plan": "T1 trial", "file": "plans/T1-trial.yaml", "params": None}
                if any(x["id"] == t["id"] for x in plan_trial["tests"]) else None) if c]})
        out.append(details("<b>%s</b> %s" % (t["id"], t.get("title", "")), "\n".join(body)))
    capture("common", "C.0", {"title": "Checks around every unit", "markdown": "\n\n".join(
        [g["health"], g["restart"], g["identity"]])})
    # T1 trials
    cand = load_yaml(os.path.join(ROOT, "plans", "T1-candidates.yaml"))
    crow = []
    for sysname, cs in cand["systems"].items():
        for c in cs:
            crow.append([sysname, code(c["id"]), c["kind"], code(json.dumps(c.get("settings") or {}))])
    trial_md = "\n".join([
        "One trial per candidate slot on one stack: slot k loads OS-OPT candidate k and ClickHouse candidate k "
        "(slot 0 the baselines), then runs %s with the T0 requests above." % ", ".join(x["id"] for x in plan_trial["tests"]),
        "", table(["System", "Candidate", "Kind", "Settings"], crow), "", "Rule: " + code(json.dumps(cand["rule"]))])
    capture("common", "T1-trials", {"title": "T1 trials (campaign job tune, plans/T1-trial.yaml)", "markdown": trial_md,
                                    "slots": {sysname: [c["id"] for c in cs] for sysname, cs in cand["systems"].items()}})
    out.append(details("<b>T1 trials</b> (campaign job `tune`, `plans/T1-trial.yaml`)", "\n".join([
        "One trial per candidate slot on one stack: slot k loads OS-OPT candidate k and ClickHouse candidate k "
        "(slot 0 the baselines), then runs %s with the T0 requests above; the candidate's settings change only the "
        "index creation body, the table DDL, the insert settings or the load (refresh), never the query texts. "
        "Before the trials every candidate's indexes and tables are created empty and dropped; a refused setting "
        "excludes the candidate. The rule of `plans/T1-candidates.yaml` then selects per system (D-62, D-63)." %
        ", ".join(x["id"] for x in plan_trial["tests"]), "",
        table(["System", "Candidate", "Kind", "Settings"], crow), "",
        "Rule: " + code(json.dumps(cand["rule"]))])))
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------- C.2 post-plan
# The throughput post-plan (D-71, docs/test-plan.md section 7). Until plans/throughput.yaml is committed, the conditions
# below are the ones the test plan states; when the file exists its tests and parameters are shown as well, and the
# text marking it pending disappears (so --check fails until the appendix is regenerated).
TPUT_PLAN = os.path.join(ROOT, "plans", "throughput.yaml")
TPUT = [
    ("TC-CON-05", "Read sweep under ingest, M-MIX", [
        ["Write levels", "25%, 50%, 75% of the lower of the two systems' TC-ING-01 scored rows/s in the same round; the "
                         "same absolute rows/s on both systems; one sweep per level"],
        ["Ingest", "steady and rate-limited (the TC-MIX-01 mechanism), started 120 s before the first step and running "
                   "through the sweep; into scratch targets with the layout of the scored ones (A.1), never into the "
                   "scored targets; rows cycled through the tier M files with a row_id offset (OS-OPT pre-built bodies, "
                   "ClickHouse Parquet); the scratch targets are dropped when the level ends"],
        ["Reads", "mix M-MIX, open-loop Poisson, the TC-CON-03 step rules: at least 7 steps from 10% to 150% of the "
                  "capacity estimate, 60 s warm-up + 180 s per step, the knee step repeated 3 times"],
        ["Capacity estimate", "this round's TC-CON-03 knee"],
        ["Step validity", "achieved ingest within 5% of its target over the step; 0 rejected or failed writes; query "
                          "errors < 0.1%; G-06 (scheduler lag p99 < 5 ms, client CPU p95 < 70%)"],
        ["Disk", "before each level, the disk headroom of both systems from the round's storage telemetry; a level whose "
                 "writes would leave less than 2x headroom runs fewer steps, and the reason is recorded"],
        ["Result", "max read rate at p99 <= 2 s per write level (TC-CON-03 is the 0% point); ingest lag; rejections; "
                   "bottleneck class"]], ["M-MIX"]),
    ("TC-HOLD-01", "Hold at the knee", [
        ["Applies to", "TC-CON-01, TC-CON-02, TC-CON-03, TC-CON-04, and TC-CON-05 at the 50% level"],
        ["Rate", "the round's knee of that test (median of the knee repeats), open-loop, same mix (and write level)"],
        ["Duration", "20 min, read in four 5-min windows"],
        ["Sustained if", "every window meets the p99 target of the mix with errors < 0.1%; for TC-CON-05 also ingest "
                         "within 5% of its target"],
        ["Otherwise", "step down 10% and hold again, at most twice (90%, then 81% of the knee)"],
        ["Result", "max sustained rate, or \"not sustained at >= 81% of the knee\""]],
        ["M-SRE", "M-APM", "M-MIX", "M-Q"]),
    ("TC-PEAK-01", "SLO-free peak", [
        ["Applies to", "TC-CON-01, TC-CON-02, TC-CON-03, TC-CON-04"],
        ["Steps", "after the 150% step, +25% steps of the capacity estimate (175%, 200%, 225%, 250%), with the sweep's "
                  "warm-up and step length"],
        ["Stop", "achieved rate < 90% of the offered rate for 2 steps in a row, errors > 1%, p99 > 10x the target, or "
                 "4 extra steps run"],
        ["Result", "peak achieved rate with its p99 and error rate (informational)"]],
        ["M-SRE", "M-APM", "M-MIX", "M-Q"]),
]


def appendix_c_tput(qs, mixes):
    have = os.path.exists(TPUT_PLAN)
    tp = load_yaml(TPUT_PLAN) if have else None
    out = ["### C.2 Throughput post-plan (D-71)", "",
           "Run after the round's own plan, as a second conductor run on the same stack and load (`--reuse-load`, no "
           "reload), before archive and teardown, in every scored job: the three T0 rounds, the reproduction round and "
           "both T1 rounds (not the T1 trials). The order is the same for both systems. Rates come from the same "
           "round: knees from its TC-CON-01..04, write levels from its TC-ING-01. Every read request is a B.0 request "
           "with literals rendered by the rotation rule (`sweep` purpose) and the same seeded arrival sequence on both "
           "systems; the C.0 checks run around every unit and the request record has the C.1 columns.", ""]
    if have:
        out += ["Plan file: `plans/throughput.yaml` (name `%s`, schema `%s`)." % (tp.get("name"), tp.get("schema")), ""]
    else:
        out += ["**`plans/throughput.yaml` is pending** (not yet in this branch). The conditions below are those of "
                "the test plan (section 7, D-71); the plan's parameter values and the exact form of the ingest, "
                "scratch-target and disk-headroom requests are added here when the plan file is committed.", ""]
    plan_tests = {t["id"]: t for t in (tp or {}).get("tests") or []}
    for tid, title, rows_, mix_names in TPUT:
        body = [table(["Condition", "Value"], rows_), ""]
        mq = []
        for m in mix_names:
            w = mixes["mixes"][m]["weights"]
            mq.append([code(m), "%s ms" % mixes["mixes"][m]["slo"]["p99_ms"],
                       ", ".join("%s %s%%" % (k, v) for k, v in w.items()
                                 if not (qs.get(k) or {}).get("unsupported"))])
        body += ["Queries (from `queries/catalog/mixes.yaml`; queries one engine cannot run are dropped):", "",
                 table(["Mix", "p99 target", "Queries and weights"], mq), ""]
        if tid == "TC-CON-05":
            body += ["Write requests: the TC-ING-01 request forms of C.1 (OS-OPT `_bulk`, ClickHouse "
                     "`INSERT ... FORMAT Parquet` with `async_insert=0` and `distributed_foreground_insert=1`), sent to "
                     "the level's scratch targets at the level's rows/s. Scratch targets are created like the scored "
                     "ones (`PUT /<index>` with the A.1 mapping; the A.1 DDL plus the `Distributed` table) and dropped "
                     "with the loaders' drop requests (`DELETE /<index>`; `DROP DATABASE IF EXISTS <database> SYNC` "
                     "with `max_table_size_to_drop=0`). Recorded per write request: end time, latency, rows, bytes, "
                     "HTTP status, rejected and failed items; per step: achieved ingest against its target.", ""]
        if tid in plan_tests:
            t = plan_tests[tid]
            body += ["From `plans/throughput.yaml`:", "",
                     table(["Item", "Value"], [["Type", t.get("type", "")],
                                               ["Parameters", code(json.dumps(t.get("params") or {}))],
                                               ["Queries", code(json.dumps(t.get("queries")))]]), ""]
        capture("tests", tid, {"id": tid, "title": title, "type": "post_plan", "phase": "post-plan",
                               "queries": [], "facts": rows_, "markdown": "\n".join(body),
                               "conditions": [{"plan": "throughput post-plan", "file": "plans/throughput.yaml",
                                               "pending": not have, "params": (plan_tests.get(tid) or {}).get("params")}]})
        out.append(details("<b>%s</b> %s" % (tid, title), "\n".join(body)))
    extra = [t for t in plan_tests.values() if t["id"] not in [x[0] for x in TPUT]]
    for t in extra:
        out.append(details("<b>%s</b> %s (plans/throughput.yaml)" % (t["id"], t.get("title", "")),
                           table(["Item", "Value"], [["Type", t.get("type", "")],
                                                     ["Parameters", code(json.dumps(t.get("params") or {}))]])))
    return "\n".join(out)


# ------------------------------------------------------------------------------------------------- main
def build():
    qs, params, mixes = catalog()
    pools_doc = load_pools("M")
    rows = load_json(os.path.join(ROOT, "samples", "appendix", "rows-XS.json"))
    ans = load_json(os.path.join(ROOT, "samples", "appendix", "answers-S.json"))
    t0, t1, trial = plan("headline-T0.yaml"), plan("T1.yaml"), plan("T1-trial.yaml")
    mem = membership(qs, mixes, t0, t1)
    head = ("<!-- Generated by tools/workloads_appendix.py; do not edit. Check: python3 tools/workloads_appendix.py "
            "--check -->")
    a = appendix_a(rows, params)
    full = "\n".join([
        "# Workloads appendix: exact queries and what each test sends", "", head, "",
        "Appendices B and C of [workloads.md](workloads.md) (Appendix A, the data, is at the end of that document). "
        "Generated from the catalog, the plans, the schemas and the sample files; every block is collapsed.", "",
        appendix_b(qs, params, pools_doc, mem, ans), "",
        appendix_c(qs, params, mixes, t0, t1, trial, rows), "",
        appendix_c_tput(qs, mixes), ""])
    full = re.sub(r"\n{3,}", "\n\n", full)
    wl = read(WORKLOADS)
    if BEGIN in wl:
        pre, rest = wl.split(BEGIN, 1)
        post = rest.split(END, 1)[1]
    else:
        pre, post = wl.rstrip("\n") + "\n\n", "\n"
    section = re.sub(r"\n{3,}", "\n\n", "\n%s\n\n%s\n" % (head, a))
    wl_new = pre + BEGIN + section + END + post
    return {WORKLOADS: wl_new, APPENDIX: full}


DENY = [re.compile(r"cloud\.account\.id"), re.compile(r"\barn:aws"), re.compile(r"\bip-\d+-\d+-\d+-\d+\b"),
        re.compile(r"\.compute\.internal\b")]


def hygiene(texts):
    """The generated documents are published with the repository: refuse identifiers of real environments."""
    bad = [(rel(p), rx.pattern) for p, txt in texts.items() for rx in DENY if rx.search(txt)]
    if bad:
        raise SystemExit("refusing to write: environment identifiers in the output: %s" % bad)


def test_plan_rows():
    """Section 7 of docs/test-plan.md: ID | Test | Procedure (summary) | Primary metrics | Tier."""
    out, on = {}, False
    for ln in read(os.path.join(ROOT, "docs", "test-plan.md")).splitlines():
        if ln.startswith("## "):
            on = ln.startswith("## 7.")
            continue
        if on and ln.startswith("| ") and not ln.startswith("| ID"):
            c = [x.strip() for x in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
            if len(c) >= 5 and re.match(r"^[A-Z]", c[0]):
                out[c[0]] = {"test": c[1], "procedure": c[2], "metrics": c[3], "tier": c[4]}
    return out


GATE_ID = re.compile(r"\bG-\d{2}\b")


def test_purpose_rows():
    """docs/test-purpose.md: section 1 (ID | What it does | Why it's needed | Pass) and section 2 (Gate | Meaning)."""
    tests, gates, sec = {}, {}, None
    for ln in read(os.path.join(ROOT, "docs", "test-purpose.md")).splitlines():
        if ln.startswith("## "):
            sec = ln[3:5]
            continue
        if not ln.startswith("| ") or ln.startswith("| ID") or ln.startswith("| Gate") or ln.startswith("|---"):
            continue
        c = [x.strip() for x in re.split(r"(?<!\\)\|", ln.strip().strip("|"))]
        if sec == "1." and len(c) >= 4:
            tests[c[0]] = {"what": c[1], "why": c[2], "pass": c[3], "pass_gates": sorted(set(GATE_ID.findall(c[3])))}
        elif sec == "2." and len(c) >= 2:
            gates[c[0]] = c[1]
    return tests, gates


def main(argv=None):
    global CAPTURE
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="fail if the generated files are out of date")
    ap.add_argument("--json", metavar="OUT", help="write one record per test and per query (same content) to OUT "
                                                   "instead of the markdown files")
    a = ap.parse_args(argv)
    if a.json:
        CAPTURE = {}
    out = build()
    hygiene(out)
    if a.json:
        purpose, gate_meaning = test_purpose_rows()
        doc = dict(CAPTURE, test_plan=test_plan_rows(), test_purpose=purpose, gate_meaning=gate_meaning,
                   generator="tools/workloads_appendix.py",
                   request_record=REQUEST_RECORD.split(", "), preview_label=PREVIEW_LABEL,
                   envelope=envelope_section(*catalog()[:2], load_pools("M")))
        txt = json.dumps(doc, ensure_ascii=False, sort_keys=True, default=str)
        hygiene({a.json: txt})
        with open(a.json, "w", encoding="utf-8") as f:
            f.write(txt)
        print("wrote %s (%d tests, %d queries)" % (a.json, len(doc.get("tests", {})), len(doc.get("queries", {}))))
        return 0
    stale = [p for p, txt in out.items() if not os.path.exists(p) or read(p) != txt]
    if a.check:
        for p in stale:
            print("out of date: %s (run python3 tools/workloads_appendix.py)" % rel(p), file=sys.stderr)
        return 1 if stale else 0
    for p, txt in out.items():
        with open(p, "w", encoding="utf-8") as f:
            f.write(txt)
        print("wrote %s (%d lines)" % (rel(p), txt.count("\n")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

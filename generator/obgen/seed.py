# SPDX-License-Identifier: Apache-2.0
"""Seed capture -> normalised seed tables.

Input: a directory written by the collector `file` exporter (OTLP JSON, one ExportRequest per line; rotated files
traces*.jsonl, logs*.jsonl). Output (seed dir):
  seed_spans.parquet   one row per span of every complete trace, grouped by unit (= trace)
  seed_logs.parquet    one row per log record; unit >= 0 when linked to a kept trace, -1 when standalone
  seed_resources.json  representative resource attributes per service
  seed_meta.json       capture window, counts, high-cardinality attribute keys, input SHA-256s, the mixed keys
  seed_stats.json      descriptive statistics of the capture (E6 evidence)
  seed_types.json      the OpenTelemetry type of every attribute key, per map (D-164)

Attribute values are stored as strings (ints as decimal digits, doubles as Python's repr, booleans true/false,
arrays and kvlists as JSON); the type each key had in the capture is kept in seed_types.json: `int`, `double`,
`bool` or `string` (strings, arrays, kvlists, bytes). A key whose type varies across the captured records is a
*mixed* key: it is typed `string`, and seed_meta lists it with its counts per OTLP value kind.
"""
import glob
import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from .scrub import Scrubber, scan

SPAN_KIND = {0: "Unspecified", 1: "Internal", 2: "Server", 3: "Client", 4: "Producer", 5: "Consumer"}
STATUS = {0: "Unset", 1: "Ok", 2: "Error"}
MAPT = pa.map_(pa.string(), pa.string())
EVENT_T = pa.struct([("offset_ns", pa.int64()), ("name", pa.string()), ("attributes", MAPT)])


def _anyvalue(v):
    if v is None:
        return ""
    if "stringValue" in v:
        return v["stringValue"]
    if "intValue" in v:
        return str(v["intValue"])
    if "doubleValue" in v:
        return repr(float(v["doubleValue"]))
    if "boolValue" in v:
        return "true" if v["boolValue"] else "false"
    if "arrayValue" in v:
        return json.dumps([_anyvalue(x) for x in v["arrayValue"].get("values", [])], separators=(",", ":"))
    if "kvlistValue" in v:
        return json.dumps({kv["key"]: _anyvalue(kv.get("value")) for kv in v["kvlistValue"].get("values", [])},
                          separators=(",", ":"), sort_keys=True)
    if "bytesValue" in v:
        return v["bytesValue"]
    return ""


KIND_TYPE = {"intValue": "int", "doubleValue": "double", "boolValue": "bool", "stringValue": "string",
             "arrayValue": "string", "kvlistValue": "string", "bytesValue": "string",
             # D-164: a value with no JSON number of its type (a NaN or infinite double, an integer outside signed 64
             # bits) counts as a string kind, so its key is typed string: no value is dropped
             "doubleValue_nonfinite": "string", "intValue_out_of_range": "string"}
LONG_MIN, LONG_MAX = -(1 << 63), (1 << 63) - 1
TYPE_MAPS = ("resource_attributes", "log_attributes", "span_attributes", "event_attributes")


def _kind(v) -> str:
    """The OTLP value kind of an AnyValue (`intValue`, ...; `empty` for a missing value)."""
    v = v or {}
    if "doubleValue" in v:
        try:
            return "doubleValue" if math.isfinite(float(v["doubleValue"])) else "doubleValue_nonfinite"
        except (TypeError, ValueError):
            return "doubleValue_nonfinite"
    if "intValue" in v:
        try:
            return "intValue" if LONG_MIN <= int(v["intValue"]) <= LONG_MAX else "intValue_out_of_range"
        except (TypeError, ValueError):
            return "intValue_out_of_range"
    for k in KIND_TYPE:
        if k in v:
            return k
    return "empty"


class Types:
    """Counts of the OTLP value kinds of every key, per map, and the type table they give."""

    def __init__(self):
        self.kinds = {m: defaultdict(Counter) for m in TYPE_MAPS}

    def add(self, m, lst):
        for kv in lst or []:
            self.kinds[m][kv["key"]][_kind(kv.get("value"))] += 1

    def table(self) -> dict:
        types, mixed = {}, {}
        for m in TYPE_MAPS:
            types[m] = {}
            for k, c in sorted(self.kinds[m].items()):
                ts = {KIND_TYPE[x] for x in c if x in KIND_TYPE}
                if len(ts) == 1:
                    types[m][k] = ts.pop()
                else:
                    types[m][k] = "string"
                    if len(ts) > 1:
                        mixed.setdefault(m, {})[k] = dict(sorted(c.items()))
        return {"version": 1, "types": types, "mixed": mixed}


def _attrs(lst, types=None, m=None):
    if types is not None:
        types.add(m, lst)
    return [(kv["key"], _anyvalue(kv.get("value"))) for kv in (lst or [])]


def _files(cap, signal):
    return sorted(glob.glob(os.path.join(cap, f"{signal}*.jsonl")))


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


_TPL = [(re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I), "<uuid>"),
        (re.compile(r"\b[0-9a-f]{16,}\b", re.I), "<hex>"),
        (re.compile(r"\d+(\.\d+)?"), "<n>")]


def template(body: str) -> str:
    for rx, rep in _TPL:
        body = rx.sub(rep, body)
    return body[:200]


def build_seed(cap_dir, out_dir, trim_start_s=120, trim_end_s=30):
    os.makedirs(out_dir, exist_ok=True)
    scr = Scrubber()              # every capture string passes the scrubber before it is kept (D-72)
    types = Types()
    spans, logs = [], []
    res_by_service = defaultdict(Counter)
    stats = {"bytes": {}, "records": {}}
    for signal in ("traces", "logs", "metrics"):
        stats["bytes"][signal] = sum(os.path.getsize(p) for p in _files(cap_dir, signal))
    n_metric_points = 0
    for p in _files(cap_dir, "traces"):
        with open(p) as f:
            for line in f:
                req = json.loads(line)
                for rs in req.get("resourceSpans", []):
                    ra = scr.attrs(_attrs(rs.get("resource", {}).get("attributes"), types, "resource_attributes"))
                    rad = dict(ra)
                    svc = rad.get("service.name", "unknown")
                    res_by_service[svc][json.dumps(sorted(ra))] += 1
                    for ss in rs.get("scopeSpans", []):
                        sc = ss.get("scope", {})
                        for s in ss.get("spans", []):
                            st = s.get("status") or {}
                            spans.append({
                                "trace_id": s.get("traceId", ""), "span_id": s.get("spanId", ""),
                                "parent_span_id": s.get("parentSpanId", "") or "",
                                "trace_state": s.get("traceState", "") or "",
                                "span_name": s.get("name", ""), "span_kind": SPAN_KIND.get(int(s.get("kind", 0)), "Unspecified"),
                                "service_name": svc,
                                "start": int(s["startTimeUnixNano"]), "end": int(s["endTimeUnixNano"]),
                                "status_code": STATUS.get(int(st.get("code", 0)), "Unset"),
                                "status_message": scr.value(st.get("message", "") or ""),
                                "scope_name": sc.get("name", ""), "scope_version": sc.get("version", ""),
                                "attrs": scr.attrs(_attrs(s.get("attributes"), types, "span_attributes")),
                                "events": [(int(e.get("timeUnixNano", 0)), e.get("name", ""),
                                            scr.attrs(_attrs(e.get("attributes"), types, "event_attributes")))
                                           for e in s.get("events", []) or []],
                            })
    for p in _files(cap_dir, "logs"):
        with open(p) as f:
            for line in f:
                req = json.loads(line)
                for rl in req.get("resourceLogs", []):
                    ra = scr.attrs(_attrs(rl.get("resource", {}).get("attributes"), types, "resource_attributes"))
                    rad = dict(ra)
                    svc = rad.get("service.name", "unknown")
                    res_by_service[svc][json.dumps(sorted(ra))] += 1
                    for sl in rl.get("scopeLogs", []):
                        sc = sl.get("scope", {})
                        for r in sl.get("logRecords", []):
                            t = int(r.get("timeUnixNano", 0) or 0)
                            ot = int(r.get("observedTimeUnixNano", 0) or 0)
                            if t == 0:
                                t = ot
                            logs.append({
                                "time": t, "observed": ot or t,
                                "trace_id": r.get("traceId", "") or "", "span_id": r.get("spanId", "") or "",
                                "trace_flags": int(r.get("flags", 0) or 0) & 0xFF,
                                "severity_text": r.get("severityText", "") or "",
                                "severity_number": int(r.get("severityNumber", 0) or 0),
                                "service_name": svc, "body": scr.value(_anyvalue(r.get("body"))),
                                "scope_name": sc.get("name", ""), "scope_version": sc.get("version", ""),
                                "attrs": scr.attrs(_attrs(r.get("attributes"), types, "log_attributes")),
                            })
    for p in _files(cap_dir, "metrics"):
        with open(p) as f:
            for line in f:
                n_metric_points += line.count('"timeUnixNano"')
    stats["records"] = {"spans": len(spans), "logs": len(logs), "metric_points_approx": n_metric_points}

    # capture window and trimming of start-up / shutdown edges
    t_all = [s["start"] for s in spans] + [l["time"] for l in logs]
    t0, t1 = min(t_all), max(t_all)
    lo, hi = t0 + trim_start_s * 10**9, t1 - trim_end_s * 10**9

    by_trace = defaultdict(list)
    for s in spans:
        by_trace[s["trace_id"]].append(s)
    units = []
    for tid, ss in by_trace.items():
        ids = {s["span_id"] for s in ss}
        roots = [s for s in ss if not s["parent_span_id"] or s["parent_span_id"] not in ids]
        tstart = min(s["start"] for s in ss)
        tend = max(s["end"] for s in ss)
        complete = len([s for s in ss if not s["parent_span_id"]]) == 1
        if tstart < lo or tend > hi or not complete:
            continue
        units.append((tstart, tid, ss, roots))
    units.sort(key=lambda u: (u[0], u[1]))
    unit_of_trace = {u[1]: i for i, u in enumerate(units)}

    # spans table
    rows = defaultdict(list)
    depth_hist, size_hist = Counter(), Counter()
    for ui, (tstart, tid, ss, roots) in enumerate(units):
        ss = sorted(ss, key=lambda s: (s["start"], s["span_id"]))
        local = {s["span_id"]: i for i, s in enumerate(ss)}
        size_hist[len(ss)] += 1
        par = {s["span_id"]: s["parent_span_id"] for s in ss}
        def depth(sid):
            d = 0
            while par.get(sid) in local and d < 64:
                sid, d = par[sid], d + 1
            return d
        depth_hist[max(depth(s["span_id"]) for s in ss) + 1] += 1
        for s in ss:
            rows["unit"].append(ui)
            rows["local_idx"].append(local[s["span_id"]])
            rows["parent_local"].append(local.get(s["parent_span_id"], -1))
            rows["offset_ns"].append(s["start"] - tstart)
            rows["duration_ns"].append(max(0, s["end"] - s["start"]))
            for k in ("span_name", "span_kind", "service_name", "status_code", "status_message", "trace_state",
                      "scope_name", "scope_version"):
                rows[k].append(s[k])
            rows["span_attributes"].append(s["attrs"])
            rows["events"].append([{"offset_ns": et - s["start"], "name": en, "attributes": ea}
                                   for et, en, ea in s["events"]])
    span_schema = pa.schema([("unit", pa.int32()), ("local_idx", pa.int32()), ("parent_local", pa.int32()),
                             ("offset_ns", pa.int64()), ("duration_ns", pa.int64()), ("span_name", pa.string()),
                             ("span_kind", pa.string()), ("service_name", pa.string()), ("status_code", pa.string()),
                             ("status_message", pa.string()), ("trace_state", pa.string()), ("scope_name", pa.string()),
                             ("scope_version", pa.string()), ("span_attributes", MAPT), ("events", pa.list_(EVENT_T))])
    pq.write_table(pa.Table.from_pydict(dict(rows), schema=span_schema), os.path.join(out_dir, "seed_spans.parquet"),
                   compression="zstd")

    # logs table: linked (unit >= 0, offset from trace start) then standalone (offset from lo)
    span_local = {}
    for ui, (tstart, tid, ss, roots) in enumerate(units):
        for i, s in enumerate(sorted(ss, key=lambda s: (s["start"], s["span_id"]))):
            span_local[(tid, s["span_id"])] = i
    lrows = defaultdict(list)
    kept_logs = [l for l in logs if lo <= l["time"] <= hi]
    linked = sorted([l for l in kept_logs if l["trace_id"] in unit_of_trace],
                    key=lambda l: (unit_of_trace[l["trace_id"]], l["time"], l["body"]))
    standalone = sorted([l for l in kept_logs if l["trace_id"] not in unit_of_trace], key=lambda l: (l["time"], l["body"]))
    for l in linked + standalone:
        ui = unit_of_trace.get(l["trace_id"], -1)
        base = units[ui][0] if ui >= 0 else lo
        lrows["unit"].append(ui)
        lrows["span_local"].append(span_local.get((l["trace_id"], l["span_id"]), -1) if ui >= 0 else -1)
        lrows["offset_ns"].append(l["time"] - base)
        lrows["observed_delta_ns"].append(max(0, l["observed"] - l["time"]))
        for k in ("trace_flags", "severity_text", "severity_number", "service_name", "body", "scope_name", "scope_version"):
            lrows[k].append(l[k])
        lrows["log_attributes"].append(l["attrs"])
    log_schema = pa.schema([("unit", pa.int32()), ("span_local", pa.int32()), ("offset_ns", pa.int64()),
                            ("observed_delta_ns", pa.int64()), ("trace_flags", pa.uint8()), ("severity_text", pa.string()),
                            ("severity_number", pa.uint8()), ("service_name", pa.string()), ("body", pa.string()),
                            ("scope_name", pa.string()), ("scope_version", pa.string()), ("log_attributes", MAPT)])
    pq.write_table(pa.Table.from_pydict(dict(lrows), schema=log_schema), os.path.join(out_dir, "seed_logs.parquet"),
                   compression="zstd")

    # representative resource per service (most frequent attribute set)
    resources = {svc: dict(json.loads(c.most_common(1)[0][0])) for svc, c in sorted(res_by_service.items())}
    found = identity_findings(resources, spans, logs)
    if found:
        raise SystemExit("seed: capture identity left after scrubbing: %s" % found)
    with open(os.path.join(out_dir, "seed_resources.json"), "w") as f:
        json.dump(resources, f, indent=1, sort_keys=True)

    # attribute key cardinalities -> keys to remap per instance (identifiers)
    def card(rows_attrs):
        occ, vals = Counter(), defaultdict(set)
        for attrs in rows_attrs:
            for k, v in attrs:
                occ[k] += 1
                if len(vals[k]) < 200000:
                    vals[k].add(v)
        return {k: {"occurrences": occ[k], "distinct": len(vals[k])} for k in sorted(occ)}
    span_card = card(s["attrs"] for s in spans)
    log_card = card(l["attrs"] for l in logs)
    res_card = card(json.loads(k) for c in res_by_service.values() for k in c)
    def high(cd):
        return sorted(k for k, v in cd.items() if v["occurrences"] >= 50 and v["distinct"] / v["occurrences"] > 0.3)
    window_s = (hi - lo) / 1e9
    sev = Counter((l["severity_text"] or str(l["severity_number"])) for l in kept_logs)
    stats.update({
        "capture_window_s": (t1 - t0) / 1e9, "steady_window_s": window_s,
        "rates_per_s_steady": {"spans": sum(1 for s in spans if lo <= s["start"] <= hi) / window_s,
                               "logs": len(kept_logs) / window_s},
        "bytes_per_record_otlp_json": {"spans": stats["bytes"]["traces"] / max(1, len(spans)),
                                       "logs": stats["bytes"]["logs"] / max(1, len(logs))},
        "services": {"spans": Counter(s["service_name"] for s in spans).most_common(),
                     "logs": Counter(l["service_name"] for l in logs).most_common()},
        "severity": sev.most_common(),
        "body_templates": len({template(l["body"]) for l in kept_logs}),
        "top_body_templates": Counter(template(l["body"]) for l in kept_logs).most_common(25),
        "span_names": len({(s["service_name"], s["span_name"]) for s in spans}),
        "top_span_names": Counter(f'{s["service_name"]}:{s["span_name"]}' for s in spans).most_common(40),
        "span_kinds": Counter(s["span_kind"] for s in spans).most_common(),
        "status": Counter(s["status_code"] for s in spans).most_common(),
        "traces_total": len(by_trace), "traces_kept": len(units),
        "spans_per_trace_hist": sorted(size_hist.items()), "trace_depth_hist": sorted(depth_hist.items()),
        "logs_linked": len(linked), "logs_standalone": len(standalone),
        "span_attr_keys": span_card, "log_attr_keys": log_card, "resource_attr_keys": res_card,
    })
    meta = {"window_ns": [lo, hi], "units": len(units), "seed_spans": len(rows["unit"]), "seed_logs_linked": len(linked),
            "seed_logs_standalone": len(standalone), "services": sorted(resources),
            "remap_span_keys": high(span_card), "remap_log_keys": high(log_card),
            "inputs": {os.path.basename(p): _sha256(p) for s in ("traces", "logs") for p in _files(cap_dir, s)},
            "scrub": {"replaced": dict(sorted(scr.counts.items())), "ipv4_addresses": len(scr.ips),
                      "identity_findings": 0}}
    tt = types.table()
    meta["mixed_keys"] = tt["mixed"]
    with open(os.path.join(out_dir, "seed_types.json"), "w") as f:
        json.dump(tt, f, indent=1, sort_keys=True)
    with open(os.path.join(out_dir, "seed_meta.json"), "w") as f:
        json.dump(meta, f, indent=1, sort_keys=True)
    with open(os.path.join(out_dir, "seed_stats.json"), "w") as f:
        json.dump(stats, f, indent=1, default=list)
    return meta


def identity_findings(resources: dict, spans: list, logs: list) -> dict:
    """Rule -> count over every string the seed tables keep (`scrub.scan`)."""
    out = {}

    def add(hits):
        for h in hits:
            out[h] = out.get(h, 0) + 1
    for a in resources.values():
        for k, v in a.items():
            add(scan(str(v), resource=True, key=k))
    for s in spans:
        add(scan(s["status_message"]))
        for k, v in s["attrs"]:
            add(scan(v, key=k))
        for _t, _n, ea in s["events"]:
            for k, v in ea:
                add(scan(v, key=k))
    for lg in logs:
        add(scan(lg["body"]))
        for k, v in lg["attrs"]:
            add(scan(v, key=k))
    return out

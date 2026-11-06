# SPDX-License-Identifier: Apache-2.0
"""E3: load canonical Parquet into OS-OPT with _bulk (NDJSON, ~10 MB bodies), one process per file.

Usage: python os_load.py <parquet root> <shape: obench|otel> <logs index> <spans index> [procs] [OUT]
shape=obench: documents mirror the canonical columns 1:1 (obench-* strict mappings).
shape=otel:   documents follow the AWS OpenTelemetry templates (dotted names, @timestamp, start_time, ...).
Records per-bulk status, 429/backpressure retries and item errors. Timing stays in the local evidence directory."""
import glob
import json
import os
import sys
import time
from multiprocessing import get_context

import pyarrow.compute as pc
import pyarrow.parquet as pq

BULK_BYTES = 10 * 1024 * 1024


import datetime as _dt

import pyarrow as pa


def iso(col):
    """ns timestamps -> 'YYYY-MM-DDTHH:MM:SS.fffffffffZ' (date_nanos strict_date_optional_time_nanos)."""
    return [x + "Z" for x in pc.strftime(col, format="%Y-%m-%dT%H:%M:%S").to_pylist()]


def ns_iso(ns):
    return _dt.datetime.fromtimestamp(ns // 10**9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{ns % 10**9:09d}Z"


def _plain(batch):
    """Batch -> pydict without ns timestamps (python datetime cannot hold ns); event times become int64 ns."""
    cols, names = [], []
    for name, col in zip(batch.schema.names, batch.columns):
        if pa.types.is_timestamp(col.type):
            continue
        if name == "events":
            st = col.type.value_type
            fields = [pa.field(f.name, pa.int64() if pa.types.is_timestamp(f.type) else f.type) for f in st]
            col = col.cast(pa.list_(pa.struct(fields)))
        cols.append(col)
        names.append(name)
    return pa.RecordBatch.from_arrays(cols, names=names).to_pydict()


def docs(batch, signal, shape):
    d = _plain(batch)
    n = batch.num_rows
    ts = iso(batch.column("timestamp"))
    if signal == "logs":
        ots = iso(batch.column("observed_timestamp"))
        for i in range(n):
            ra, la = dict(d["resource_attributes"][i]), dict(d["log_attributes"][i])
            if shape == "obench":
                yield {"row_id": d["row_id"][i], "timestamp": ts[i], "observed_timestamp": ots[i],
                       "trace_id": d["trace_id"][i], "span_id": d["span_id"][i], "trace_flags": d["trace_flags"][i],
                       "severity_text": d["severity_text"][i], "severity_number": d["severity_number"][i],
                       "service_name": d["service_name"][i], "service_version": d["service_version"][i],
                       "host_name": d["host_name"][i], "k8s_namespace_name": d["k8s_namespace_name"][i],
                       "k8s_pod_name": d["k8s_pod_name"][i], "session_id": d["session_id"][i],
                       "user_id": d["user_id"][i], "body": d["body"][i], "scope_name": d["scope_name"][i],
                       "scope_version": d["scope_version"][i], "resource_attributes": ra, "log_attributes": la}
            else:
                yield {"row_id": d["row_id"][i], "@timestamp": ts[i], "observed_timestamp": ots[i],
                       "body": d["body"][i], "severity.text": d["severity_text"][i],
                       "severity.number": d["severity_number"][i], "trace_id": d["trace_id"][i],
                       "span_id": d["span_id"][i], "service.name": d["service_name"][i],
                       "service.version": d["service_version"][i], "host.name": d["host_name"][i],
                       "k8s.namespace.name": d["k8s_namespace_name"][i], "k8s.pod.name": d["k8s_pod_name"][i],
                       "resource.attributes": ra, "attributes": la, "scope.name": d["scope_name"][i],
                       "scope.version": d["scope_version"][i]}
    else:
        dur = d["duration_ns"]
        end = None
        if shape == "otel":
            end = iso(pc.cast(pc.add(pc.cast(batch.column("timestamp"), "int64"), batch.column("duration_ns")),
                              batch.column("timestamp").type))
        for i in range(n):
            ra, sa = dict(d["resource_attributes"][i]), dict(d["span_attributes"][i])
            evs = d["events"][i] or []
            if shape == "obench":
                doc = {"row_id": d["row_id"][i], "timestamp": ts[i], "trace_id": d["trace_id"][i],
                       "span_id": d["span_id"][i], "parent_span_id": d["parent_span_id"][i],
                       "trace_state": d["trace_state"][i], "span_name": d["span_name"][i],
                       "span_kind": d["span_kind"][i], "service_name": d["service_name"][i],
                       "service_version": d["service_version"][i], "host_name": d["host_name"][i],
                       "k8s_pod_name": d["k8s_pod_name"][i], "session_id": d["session_id"][i],
                       "user_id": d["user_id"][i], "duration_ns": dur[i], "status_code": d["status_code"][i],
                       "status_message": d["status_message"][i], "scope_name": d["scope_name"][i],
                       "scope_version": d["scope_version"][i], "resource_attributes": ra, "span_attributes": sa}
                if d["http_route"][i] is not None:
                    doc["http_route"] = d["http_route"][i]
                if d["http_status_code"][i] is not None:
                    doc["http_status_code"] = d["http_status_code"][i]
            else:
                doc = {"row_id": d["row_id"][i], "trace_id": d["trace_id"][i], "span_id": d["span_id"][i],
                       "parent_span_id": d["parent_span_id"][i], "trace_state": d["trace_state"][i],
                       "name": d["span_name"][i], "kind": d["span_kind"][i], "start_time": ts[i], "end_time": end[i],
                       "duration_nanos": dur[i], "status.code": d["status_code"][i],
                       "status.message": d["status_message"][i], "service.name": d["service_name"][i],
                       "service.version": d["service_version"][i], "host.name": d["host_name"][i],
                       "resource.attributes": ra, "attributes": sa}
            if evs:
                doc["events"] = [{"time": ns_iso(e["time"]), "name": e["name"],
                                  "attributes": dict(e["attributes"] or [])} for e in evs]
            yield doc


def load_file(job):
    path, signal, shape, index = job
    from osclient import OS
    o = OS()
    action = json.dumps({"index": {"_index": index}}).encode() + b"\n"
    stats = {"file": os.path.basename(path), "signal": signal, "docs": 0, "bulks": 0, "retries_429": 0,
             "other_retries": 0, "item_errors": 0, "error_samples": [], "bulk_bytes_max": 0, "t_s": 0.0}
    t0 = time.time()
    buf, nbuf, nbytes = [], 0, 0

    def flush():
        nonlocal buf, nbuf, nbytes
        if not buf:
            return
        body = b"".join(buf)
        stats["bulk_bytes_max"] = max(stats["bulk_bytes_max"], len(body))
        delay = 1.0
        for attempt in range(30):
            try:
                code, j = o.req("POST", "/_bulk", body, ndjson=True, timeout=300)
            except Exception as e:  # network / timeout
                code, j = 599, {"error": str(e)}
            if code == 429 or code in (502, 503, 504, 599):
                stats["retries_429" if code == 429 else "other_retries"] += 1
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            break
        stats["bulks"] += 1
        if code >= 300:
            stats["item_errors"] += nbuf
            stats["error_samples"].append(str(j)[:500])
        elif j.get("errors"):
            # per-item 429s are retried once by re-sending the failed items
            failed = []
            for k, it in enumerate(j["items"]):
                r = it.get("index", {})
                if r.get("status", 200) >= 300:
                    if r.get("status") == 429:
                        failed.append(k)
                    else:
                        stats["item_errors"] += 1
                        if len(stats["error_samples"]) < 5:
                            stats["error_samples"].append(json.dumps(r.get("error"))[:500])
            if failed:
                stats["retries_429"] += 1
                time.sleep(2)
                retry = b"".join(buf[2 * k] + buf[2 * k + 1] for k in failed)
                code2, j2 = o.req("POST", "/_bulk", retry, ndjson=True, timeout=300)
                if code2 >= 300 or j2.get("errors"):
                    stats["item_errors"] += len(failed)
                    stats["error_samples"].append("retry failed: " + str(j2)[:300])
        buf, nbuf, nbytes = [], 0, 0

    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=20000):
        for doc in docs(batch, signal, shape):
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()
            if nbuf and nbytes + len(line) + len(action) + 1 > BULK_BYTES:
                flush()
            buf += [action, line + b"\n"]
            nbuf += 1
            nbytes += len(action) + len(line) + 1
            stats["docs"] += 1
    flush()
    stats["t_s"] = time.time() - t0
    return stats


if __name__ == "__main__":
    root, shape, li, si = sys.argv[1:5]
    procs = int(sys.argv[5]) if len(sys.argv) > 5 else 8
    out = sys.argv[6] if len(sys.argv) > 6 else os.path.expanduser("~/work/evidence/e3")
    os.makedirs(out, exist_ok=True)
    jobs = [(p, "logs", shape, li) for p in sorted(glob.glob(os.path.join(root, "logs", "*.parquet")))]
    jobs += [(p, "spans", shape, si) for p in sorted(glob.glob(os.path.join(root, "spans", "*.parquet")))]
    t0 = time.time()
    with get_context("spawn").Pool(procs) as pool:
        res = pool.map(load_file, jobs, chunksize=1)
    wall = time.time() - t0
    tot = {k: sum(r[k] for r in res) for k in ("docs", "bulks", "retries_429", "other_retries", "item_errors")}
    summary = {"shape": shape, "indices": [li, si], "procs": procs, "totals": tot,
               "bulk_bytes_max": max(r["bulk_bytes_max"] for r in res),
               "local_evidence_wall_s": wall, "files": res}
    with open(os.path.join(out, f"e3-load-{shape}-{li}.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print(json.dumps({"totals": tot, "wall_s": round(wall, 1)}))

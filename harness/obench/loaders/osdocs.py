# SPDX-License-Identifier: Apache-2.0
"""Canonical Parquet rows -> OpenSearch documents for each index layout.

  logs   obench-logs   (canonical column names, underscore fields, date_nanos timestamps)
  spans  obench-spans  (same rules; span events as nested objects)
  qlogs  obench-qlogs  (suite Q layout: `@timestamp` in milliseconds, dotted resource/attribute names, `row_id`)
  otel-logs, otel-spans  the AWS OpenTelemetry template layouts (template re-test, G-15)
Columns missing from the canonical files (older generator versions) are written as empty strings, the same value the
ClickHouse columns default to, so both engines hold the same values.
"""
from __future__ import annotations

import datetime as _dt

import pyarrow as pa
import pyarrow.compute as pc

SUITE_Q_ATTRS = ("cluster_region", "logtype", "http_status")


def iso_ns(col) -> list:
    """timestamp[ns] -> 'YYYY-MM-DDTHH:MM:SS.fffffffffZ' (Arrow %S carries the sub-second digits)."""
    return [None if x is None else x + "Z" for x in pc.strftime(col, format="%Y-%m-%dT%H:%M:%S").to_pylist()]


def iso_ms(col) -> list:
    ms = pc.cast(col, pa.timestamp("ms", tz="UTC"), safe=False)
    return [None if x is None else x + "Z" for x in pc.strftime(ms, format="%Y-%m-%dT%H:%M:%S").to_pylist()]


def ns_iso(ns: int) -> str:
    return _dt.datetime.fromtimestamp(ns // 10**9, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + \
        f".{ns % 10**9:09d}Z"


def plain(batch: pa.RecordBatch) -> dict:
    """Batch -> pydict without timestamp columns (Python datetime cannot hold ns); event times become int64 ns."""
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


def _col(d, name, n, default=""):
    v = d.get(name)
    return v if v is not None else [default] * n


def docs(batch: pa.RecordBatch, shape: str):
    d = plain(batch)
    n = batch.num_rows
    names = set(batch.schema.names)
    if shape in ("logs", "qlogs", "otel-logs"):
        ts = iso_ms(batch.column("timestamp")) if shape == "qlogs" else iso_ns(batch.column("timestamp"))
        ots = iso_ns(batch.column("observed_timestamp")) if shape != "qlogs" else None
        extra = {k: _col(d, k, n) for k in SUITE_Q_ATTRS}
        for i in range(n):
            if shape == "qlogs":
                yield {"row_id": d["row_id"][i], "@timestamp": ts[i], "severityText": d["severity_text"][i],
                       "severityNumber": d["severity_number"][i], "body": d["body"][i],
                       "resource.attributes.service.name": d["service_name"][i],
                       "resource.attributes.k8s.namespace.name": d["k8s_namespace_name"][i],
                       "resource.attributes.k8s.pod.name": d["k8s_pod_name"][i],
                       "attributes.cluster.region": extra["cluster_region"][i],
                       "attributes.logtype": extra["logtype"][i], "attributes.http_status": extra["http_status"][i]}
                continue
            ra, la = dict(d["resource_attributes"][i] or []), dict(d["log_attributes"][i] or [])
            if shape == "logs":
                yield {"row_id": d["row_id"][i], "timestamp": ts[i], "observed_timestamp": ots[i],
                       "trace_id": d["trace_id"][i], "span_id": d["span_id"][i], "trace_flags": d["trace_flags"][i],
                       "severity_text": d["severity_text"][i], "severity_number": d["severity_number"][i],
                       "service_name": d["service_name"][i], "service_version": d["service_version"][i],
                       "host_name": d["host_name"][i], "k8s_namespace_name": d["k8s_namespace_name"][i],
                       "k8s_pod_name": d["k8s_pod_name"][i], "session_id": d["session_id"][i],
                       "user_id": d["user_id"][i], "cluster_region": extra["cluster_region"][i],
                       "logtype": extra["logtype"][i], "http_status": extra["http_status"][i],
                       "body": d["body"][i], "scope_name": d["scope_name"][i],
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
        return
    if shape not in ("spans", "otel-spans"):
        raise ValueError(f"unknown document shape {shape}")
    ts = iso_ns(batch.column("timestamp"))
    dur = d["duration_ns"]
    end = None
    if shape == "otel-spans":
        tcol = batch.column("timestamp")
        end = iso_ns(pc.cast(pc.add(pc.cast(tcol, pa.int64()), batch.column("duration_ns")), tcol.type))
    has_events = "events" in names
    for i in range(n):
        ra, sa = dict(d["resource_attributes"][i] or []), dict(d["span_attributes"][i] or [])
        if shape == "spans":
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
        evs = d["events"][i] if has_events else None
        if evs:
            doc["events"] = [{"time": ns_iso(e["time"]), "name": e["name"],
                              "attributes": dict(e["attributes"] or [])} for e in evs]
        yield doc

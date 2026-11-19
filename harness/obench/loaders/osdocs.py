# SPDX-License-Identifier: Apache-2.0
"""Canonical Parquet rows -> OpenSearch documents for each index layout.

  logs   the target logs index (schemas/opensearch/obench-logs-index.json): dotted field names, one typed field per
         attribute key (`resource.attributes.<key>`, `attributes.<key>`), `@timestamp` in nanoseconds. The generator's
         own fields go where the mapping has them: logtype, http_status, session id and user id ->
         attributes.logtype / attributes.http_status / attributes.session.id / attributes.user.id, each only when
         not empty (as in the ClickHouse maps). `observedTime` and `time` are mapped but not written.
  spans  the target spans index (schemas/opensearch/obench-spans-index.json): the span fields, `end_timestamp` =
         start + duration, `service_version` from the resource attribute service.version, `session_id` (the
         generator's, when not empty), `http_route` (when the row has one), the attribute maps as flat_object and
         the span events as nested objects
  otel-logs, otel-spans  the AWS OpenTelemetry template layouts (template re-test, G-15)

The logs mapping is strict: an attribute key the mapping lacks, or a value that does not convert to the mapped type,
is not written and is counted per key (`unmapped`); the load fails when any count is above 0 (every system must hold
the same data, D-142). The log attribute `context` is dropped on every system at placement (DROP_LOG_KEYS): its
value is a JSON string whose one key is kept as `context.total`, and in OpenSearch a leaf `attributes.context`
cannot sit beside the object `attributes.context.total`. No row id is written: the target mappings have none.
"""
from __future__ import annotations

import datetime as _dt
import json
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc

LOGS_INDEX = Path(__file__).resolve().parents[3] / "schemas" / "opensearch" / "obench-logs-index.json"
from .placement import DROP_LOG_KEYS, LOG_PLACED  # noqa: F401  (the same placement as loaders/ch_insert)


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


_TYPES = {}


def log_field_types() -> dict:
    """{dotted field: mapping type} of the target logs index."""
    if not _TYPES:
        with open(LOGS_INDEX, encoding="utf-8") as f:
            _TYPES.update({k: v["type"] for k, v in json.load(f)["mappings"]["properties"].items()})
    return _TYPES


def _typed(v, typ):
    """A map value (always a string in the data) as the mapping's type; raises ValueError when it does not convert."""
    if typ in ("keyword", "text"):
        return v
    if typ in ("long", "integer"):
        return int(v)
    if typ == "double":
        return float(v)
    if typ == "boolean":
        if v in ("true", "false"):
            return v == "true"
        raise ValueError(v)
    raise ValueError("type %s" % typ)


def _put_attrs(doc: dict, prefix: str, m: dict, types: dict, unmapped: Counter) -> None:
    for k, v in m.items():
        f = prefix + k
        t = types.get(f)
        if t is None:
            unmapped[f] += 1
            continue
        try:
            doc[f] = _typed(v, t)
        except (TypeError, ValueError):
            unmapped[f + " (value not " + t + ")"] += 1


def docs(batch: pa.RecordBatch, shape: str, unmapped: Counter | None = None):
    """Documents of one batch. `unmapped` (optional) counts the attribute keys and values the strict logs mapping
    cannot take."""
    d = plain(batch)
    n = batch.num_rows
    names = set(batch.schema.names)
    unmapped = Counter() if unmapped is None else unmapped
    if shape == "logs":
        types = log_field_types()
        ts = iso_ns(batch.column("timestamp"))
        placed = [(key, _col(d, col, n)) for col, key in LOG_PLACED]
        for i in range(n):
            doc = {"@timestamp": ts[i], "traceId": d["trace_id"][i], "spanId": d["span_id"][i],
                   "flags": d["trace_flags"][i], "severity.text": d["severity_text"][i],
                   "severity.number": d["severity_number"][i], "body": d["body"][i],
                   "instrumentationScope.name": d["scope_name"][i],
                   "instrumentationScope.version": d["scope_version"][i]}
            ra = dict(d["resource_attributes"][i] or [])
            # Top-level copy of the service name for the index sort: on the composite (Parquet) index a sort key
            # that names a leaf of an object (`resource.attributes.service.name`) makes every segment merge fail
            # ("Sort column ... not found in file"), so segments never merge. The spans index sorts on its
            # top-level `service_name` the same way.
            if ra.get("service.name"):
                doc["service_name"] = ra["service.name"]
            _put_attrs(doc, "resource.attributes.", ra, types, unmapped)
            la = {k: v for k, v in (d["log_attributes"][i] or []) if k not in DROP_LOG_KEYS}
            for key, vals in placed:
                if vals[i]:
                    la[key] = vals[i]
            _put_attrs(doc, "attributes.", la, types, unmapped)
            yield doc
        return
    if shape == "otel-logs":
        ts = iso_ns(batch.column("timestamp"))
        ots = iso_ns(batch.column("observed_timestamp"))
        for i in range(n):
            ra, la = dict(d["resource_attributes"][i] or []), dict(d["log_attributes"][i] or [])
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
    tcol = batch.column("timestamp")
    ts = iso_ns(tcol)
    dur = d["duration_ns"]
    end = iso_ns(pc.cast(pc.add(pc.cast(tcol, pa.int64()), batch.column("duration_ns")), tcol.type))
    has_events = "events" in names
    for i in range(n):
        ra, sa = dict(d["resource_attributes"][i] or []), dict(d["span_attributes"][i] or [])
        if shape == "spans":
            doc = {"timestamp": ts[i], "end_timestamp": end[i], "duration_ns": dur[i], "trace_id": d["trace_id"][i],
                   "span_id": d["span_id"][i], "parent_span_id": d["parent_span_id"][i],
                   "trace_state": d["trace_state"][i], "span_name": d["span_name"][i],
                   "span_kind": d["span_kind"][i], "service_name": d["service_name"][i],
                   "status_code": d["status_code"][i], "status_message": d["status_message"][i],
                   "scope_name": d["scope_name"][i], "scope_version": d["scope_version"][i],
                   "resource_attributes": ra, "span_attributes": sa}
            if ra.get("service.version"):
                doc["service_version"] = ra["service.version"]
            if d["session_id"][i]:
                doc["session_id"] = d["session_id"][i]
            if d["http_route"][i]:
                doc["http_route"] = d["http_route"][i]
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

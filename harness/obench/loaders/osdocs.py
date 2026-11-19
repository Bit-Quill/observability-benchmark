# SPDX-License-Identifier: Apache-2.0
"""Canonical Parquet rows -> OpenSearch documents for each index layout (obench.osmapping).

  logs   the target logs index (schemas/opensearch/obench-logs-index.json): dotted field names
         (`resource.attributes.<key>`, `attributes.<key>`), `@timestamp` in nanoseconds, a top-level `service_name`
         copy for the index sort. A key the file lists with a type (21 numeric or boolean keys) is written as that
         type; every other key as its string value, which a keyword dynamic template maps. No generator field is
         added to the maps (D-161). `observedTime` and `time` are mapped but not written.
  spans  the target spans index (schemas/opensearch/obench-spans-index.json): the span fields (start `timestamp` and
         `duration_ns`; no end time, as on ClickHouse, D-159), the attribute maps and the span events (nested). Every `.` in a key of
         `resource_attributes`, `span_attributes` and each event's `attributes` becomes `@` (the default of
         OpenSearch's own trace ingestion): under object mapping a key that is also the dotted prefix of another key
         (`upstream_cluster` and `upstream_cluster.name`) cannot be held. No field is copied to top level but
         `service_name` (the index sort): the service version is the resource attribute `service.version`, the HTTP
         route the captured span attribute `http.route`.
  otel-logs, otel-spans  the AWS OpenTelemetry template layouts (template re-test, G-15)

Not loaded on any system (placement.NOT_LOADED): the generator's session id (a captured `session.id` attribute stays
as captured), its separate span HTTP route column, its log `logtype` and `http_status` (D-160) and its log user
id (D-161).

Every system must hold the same data (D-142): a value that does not convert to its listed type, two keys of one map
that become the same key after the `@` rewrite, and (logs) a key that is both a value and the dotted prefix of
another key of its map are not written as such and are counted per key (`unmapped`); the load fails when any count
is above 0. The pre-load check (obench.loaders.layoutcheck) finds the last two in the dataset before anything is
sent. The log attribute `context` is dropped on every system at placement (DROP_LOG_KEYS). No row id is written: the
target mappings have none.
"""
from __future__ import annotations

import datetime as _dt
from bisect import bisect_left
from collections import Counter

import pyarrow as pa
import pyarrow.compute as pc

from .. import osmapping
from .placement import DROP_LOG_KEYS, LOG_PLACED  # noqa: F401  (the same placement as loaders/ch_insert)

LOGS_INDEX = osmapping.SCHEMA_DIR / osmapping.FILES["logs"]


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
    """{dotted field: mapping type} of the fields the logs index lists (record fields and the typed attribute keys);
    every other attribute key is a keyword through the body's templates."""
    if not _TYPES:
        _TYPES.update(osmapping.listed_types("logs"))
    return _TYPES


def at_keys(m: dict, label: str, unmapped: Counter) -> dict:
    """A map with every `.` of its keys replaced by `@` (the spans index). Two keys that become one key are
    counted (`<label><key> (two keys become one)`), and the first is kept."""
    out = {}
    for k, v in m.items():
        k2 = k.replace(".", "@")
        if k2 in out:
            unmapped["%s%s (two keys become one)" % (label, k2)] += 1
            continue
        out[k2] = v
    return out


def prefix_conflicts(keys) -> list:
    """[(key, longer key)] of one map: keys that are also the dotted prefix of another key of the map. Object
    mapping cannot hold both (`a` a value and `a.b` below the object `a`)."""
    ks = sorted(keys)
    out = []
    for k in ks:
        j = bisect_left(ks, k + ".")
        if j < len(ks) and ks[j].startswith(k + "."):
            out.append((k, ks[j]))
    return out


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
    """Logs: a listed key as its type (a value that does not convert is counted, not written), any
    other key as its string value; a key that is the dotted prefix of another key of the map is counted."""
    for k, longer in prefix_conflicts(m):
        unmapped["%s%s (also the prefix of %s)" % (prefix, k, longer)] += 1
    for k, v in m.items():
        f = prefix + k
        t = types.get(f)
        if t is None:
            doc[f] = v
            continue
        try:
            doc[f] = _typed(v, t)
        except (TypeError, ValueError):
            unmapped[f + " (value not " + t + ")"] += 1


def docs(batch: pa.RecordBatch, shape: str, unmapped: Counter | None = None):
    """Documents of one batch. `unmapped` (optional) counts the attribute values the index cannot take as they are
    (module docstring)."""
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
            la = {k: v for k, v in (d["log_attributes"][i] or []) if k not in DROP_LOG_KEYS}
            for key, vals in placed:
                if vals[i]:
                    la[key] = vals[i]
            _put_attrs(doc, "resource.attributes.", ra, types, unmapped)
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
    dyn = shape == "spans"
    tcol = batch.column("timestamp")
    ts = iso_ns(tcol)
    dur = d["duration_ns"]
    # the end time only for the AWS template layout (`end_time`); the target spans index stores none (D-159)
    end = iso_ns(pc.cast(pc.add(pc.cast(tcol, pa.int64()), batch.column("duration_ns")), tcol.type)) \
        if shape == "otel-spans" else None
    has_events = "events" in names
    for i in range(n):
        ra, sa = dict(d["resource_attributes"][i] or []), dict(d["span_attributes"][i] or [])
        if dyn:
            ra = at_keys(ra, "resource_attributes.", unmapped)
            sa = at_keys(sa, "span_attributes.", unmapped)
            doc = {"timestamp": ts[i], "duration_ns": dur[i], "trace_id": d["trace_id"][i],
                   "span_id": d["span_id"][i], "parent_span_id": d["parent_span_id"][i],
                   "trace_state": d["trace_state"][i], "span_name": d["span_name"][i],
                   "span_kind": d["span_kind"][i], "service_name": d["service_name"][i],
                   "status_code": d["status_code"][i], "status_message": d["status_message"][i],
                   "scope_name": d["scope_name"][i], "scope_version": d["scope_version"][i],
                   "resource_attributes": ra, "span_attributes": sa}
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
                              "attributes": at_keys(dict(e["attributes"] or []), "events.attributes.", unmapped)
                              if dyn else dict(e["attributes"] or [])} for e in evs]
        yield doc

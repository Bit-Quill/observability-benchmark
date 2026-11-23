# SPDX-License-Identifier: Apache-2.0
"""Canonical Parquet rows -> OpenSearch documents for each index layout (obench.osmapping).

  logs   the target logs index (schemas/opensearch/obench-logs-index.json): the record fields under their dotted
         names, `@timestamp` in nanoseconds, a top-level `service_name` copy for the index sort, and the two attribute
         maps as JSON objects, `resource: {attributes: {...}}` and `attributes: {...}`, every captured key as it is
         (the maps are `disable_objects` objects, so a dotted key is one flat field, D-163). A key the file lists with
         a type (every int, double or bool key of the seed's type table, D-164) is written as that type; every other
         key as its string value, which a keyword dynamic template maps. No generator field is added to the maps (D-161). `observedTime` and `time`
         are mapped but not written.
  spans  the target spans index (schemas/opensearch/obench-spans-index.json): the span fields (start `timestamp` and
         `duration_ns`; no end time, as on ClickHouse, D-159), the attribute maps with every captured key as it is
         and the span events (nested, each with its attribute map); a key the file lists with a type is written as
         that type, as on the logs (D-164). No field is copied to top level but
         `service_name` (the index sort): the service version is the resource attribute `service.version`, the HTTP
         route the captured span attribute `http.route`.
  otel-logs, otel-spans  the AWS OpenTelemetry template layouts (template re-test, G-15)

Not loaded on any system (placement.NOT_LOADED): the generator's session id (a captured `session.id` attribute stays
as captured), its separate span HTTP route column, its log `logtype` and `http_status` (D-160) and its log user
id (D-161). Every captured attribute key is loaded, `context` beside `context.total` included (D-163).

Every system must hold the same data (D-142): a value that does not convert to its listed type is not written and
is counted per key (`unmapped`); the load fails when any count is above 0. No row id is written: the target
mappings have none.
"""
from __future__ import annotations

import datetime as _dt
import math
from collections import Counter

import pyarrow as pa
import pyarrow.compute as pc

from .. import osmapping
from .placement import LOG_PLACED  # noqa: F401  (the same placement as loaders/ch_insert)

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
LONG_MIN, LONG_MAX = -(1 << 63), (1 << 63) - 1


def span_field_types(layout: str) -> dict:
    """{dotted field: mapping type} of the fields the spans index of `layout` lists (record fields and the typed
    attribute keys of `resource_attributes`, `span_attributes` and `events.attributes`, D-164; none in `legacy`)."""
    if ("spans", layout) not in _TYPES:
        _TYPES[("spans", layout)] = osmapping.listed_types("spans", layout)
    return _TYPES[("spans", layout)]


def log_field_types(layout: str) -> dict:
    """{dotted field: mapping type} of the fields the logs index of `layout` lists (record fields and the typed
    attribute keys); every other attribute key is a keyword through the body's templates."""
    if ("logs", layout) not in _TYPES:
        _TYPES[("logs", layout)] = osmapping.listed_types("logs", layout)
    return _TYPES[("logs", layout)]


def _typed(v, typ):
    """A map value (always a string in the data) as the mapping's type; raises ValueError when it does not convert or
    has no JSON value of that type: a long outside signed 64 bits, a double that is NaN or infinite (D-164)."""
    if typ in ("keyword", "text"):
        return v
    if typ in ("long", "integer"):
        x = int(v)
        if not LONG_MIN <= x <= LONG_MAX:
            raise ValueError("out of the long range: %s" % v)
        return x
    if typ == "double":
        x = float(v)
        if not math.isfinite(x):
            raise ValueError("not finite: %s" % v)
        return x
    if typ == "boolean":
        if v in ("true", "false"):
            return v == "true"
        raise ValueError(v)
    raise ValueError("type %s" % typ)


def _attrs(prefix: str, m: dict, types: dict, unmapped: Counter) -> dict:
    """One attribute map as written, a listed key as its type (a value that does not convert is counted, not written),
    any other key as its string value."""
    out = {}
    for k, v in m.items():
        f = prefix + k
        t = types.get(f)
        if t is None:
            out[k] = v
            continue
        try:
            out[k] = _typed(v, t)
        except (TypeError, ValueError):
            unmapped[f + " (value not " + t + ")"] += 1
    return out


def docs(batch: pa.RecordBatch, shape: str, unmapped: Counter | None = None, layout: str | None = None):
    """Documents of one batch for the index bodies of `layout` (obench.osmapping, D-164). `unmapped` (optional)
    counts the attribute values the index cannot take as they are (module docstring). The target shapes (`logs`,
    `spans`) need the run's layout: a missing or unknown one raises ValueError, since the two layouts write other
    documents for the same rows."""
    if shape in ("logs", "spans") and layout not in osmapping.LAYOUTS:
        raise ValueError("documents of shape %s need the run's index layout (one of %s), got %r"
                         % (shape, sorted(osmapping.LAYOUTS), layout))
    d = plain(batch)
    n = batch.num_rows
    names = set(batch.schema.names)
    unmapped = Counter() if unmapped is None else unmapped
    if shape == "logs":
        types = log_field_types(layout)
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
            # top-level `service_name` the same way (logs in the published template's order, D-248; spans D-266).
            if ra.get("service.name"):
                doc["service_name"] = ra["service.name"]
            la = dict(d["log_attributes"][i] or [])
            for key, vals in placed:
                if vals[i]:
                    la[key] = vals[i]
            doc["resource"] = {"attributes": _attrs("resource.attributes.", ra, types, unmapped)}
            doc["attributes"] = _attrs("attributes.", la, types, unmapped)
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
    stypes = span_field_types(layout) if dyn else {}
    for i in range(n):
        ra, sa = dict(d["resource_attributes"][i] or []), dict(d["span_attributes"][i] or [])
        if dyn:          # D-164: a key the index lists with a type is written as that type
            ra = _attrs("resource_attributes.", ra, stypes, unmapped)
            sa = _attrs("span_attributes.", sa, stypes, unmapped)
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
                              "attributes": _attrs("events.attributes.", dict(e["attributes"] or []), stypes, unmapped)
                              if dyn else dict(e["attributes"] or [])} for e in evs]
        yield doc

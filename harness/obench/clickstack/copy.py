# SPDX-License-Identifier: Apache-2.0
"""The copy of a load's obench tables into the ClickStack tables (D-124), and its identity check G-03c.

The copy runs on every node, one `INSERT INTO <cs>.<t>_local SELECT ... FROM <db>.<t>_local` per day partition, so
every row stays on the shard the round's load put it on (Q42 and Q43 join `*_local` tables and rely on TraceId
sharding). It is server-side copy time, not an ingest measurement.

Field placement (canonical record -> ClickStack columns), PLACEMENT below:
  * the OTel columns of the same name are copied as is; Duration Int64 -> UInt64 (never negative in the data);
    Events Array(Tuple(time, name, attributes)) -> Events.Timestamp / Events.Name / Events.Attributes; Links,
    ScopeAttributes, ResourceSchemaUrl, ScopeSchemaUrl and EventName stay empty (the generator has none);
  * promoted columns that are copies of a resource attribute (pod, namespace, service version, host, region =
    cloud.region) are not placed anywhere: the queries read the map or ClickStack's materialized column;
  * suite Q's log attributes go to LogAttributes['logtype'] and LogAttributes['http_status'] (when not empty);
  * HttpRoute goes to SpanAttributes['http.route'] where the map lacks that key (they never conflict);
  * the generator's own session and user ids go to LogAttributes / SpanAttributes ['obench.session_id' |
    'obench.user_id'] when not empty: the captured span maps already hold other `session.id` / `user.id` values;
  * not stored (ClickStack has no column): RowId, ObservedTimestamp; HttpStatusCode is in the span map already.

G-03c, per signal: (1) the row count; (2) a full-row checksum sum(cityHash64(row)) (UInt64 wrap-around) of every
stored canonical field, computed on the obench table from its columns and on the ClickStack table from the
ClickStack columns the field was placed in; (3) one checksum per placed field (e.g. LogType against
LogAttributes['logtype']) and the count of rows that carry it. Every value is cast to one canonical type on both
sides (String, epoch nanoseconds, sorted key/value arrays), so a type change alone cannot alter a hash. The attribute
maps are hashed without the keys the copy added; SpanAttributes is hashed with http.route merged in on both sides,
because the copy cannot tell an added http.route from a captured one (HttpRoute's own checksum covers it).
"""
from __future__ import annotations

MAPT = "Array(Tuple(String, String))"
ATTR_MAP = "Map(LowCardinality(String), String)"          # the attribute map type of both schemas
# HttpRoute into the span map where it lacks http.route (the same expression in the copy and in G-03c)
ROUTE_MERGE = ("if(HttpRoute IS NOT NULL AND NOT mapContains(SpanAttributes, 'http.route'), "
               "mapUpdate(SpanAttributes, CAST(map('http.route', CAST(assumeNotNull(HttpRoute), 'String')), "
               "'%s')), SpanAttributes)" % ATTR_MAP)


def _m(expr: str) -> str:
    """A map as a sorted key/value array: order-independent and of one type on both sides."""
    return "arraySort(CAST(%s, '%s'))" % (expr, MAPT)


def _s(expr: str) -> str:
    return "toString(%s)" % expr


def _ns(expr: str) -> str:
    return "toUnixTimestamp64Nano(%s)" % expr


LOG_ADDED = ("logtype", "http_status", "obench.session_id", "obench.user_id")
SPAN_ADDED = ("obench.session_id", "obench.user_id")

# canonical field -> (obench expression, ClickStack expression, placement in words); same order on both sides
PLACEMENT = {
    "logs": [
        ("Timestamp", _ns("Timestamp"), _ns("Timestamp"), "Timestamp"),
        ("TraceId", "TraceId", "TraceId", "TraceId"),
        ("SpanId", "SpanId", "SpanId", "SpanId"),
        ("TraceFlags", "toUInt8(TraceFlags)", "toUInt8(TraceFlags)", "TraceFlags"),
        ("SeverityText", _s("SeverityText"), _s("SeverityText"), "SeverityText"),
        ("SeverityNumber", "toUInt8(SeverityNumber)", "toUInt8(SeverityNumber)", "SeverityNumber"),
        ("ServiceName", _s("ServiceName"), _s("ServiceName"), "ServiceName"),
        ("ServiceVersion", _s("ServiceVersion"), "ResourceAttributes['service.version']",
         "not stored: ResourceAttributes['service.version'] holds it"),
        ("HostName", _s("HostName"), "ResourceAttributes['host.name']",
         "not stored: ResourceAttributes['host.name'] holds it"),
        ("K8sNamespaceName", _s("K8sNamespaceName"), "ResourceAttributes['k8s.namespace.name']",
         "not stored: ResourceAttributes['k8s.namespace.name'] (and __hdx_materialized_k8s.namespace.name)"),
        ("K8sPodName", _s("K8sPodName"), "ResourceAttributes['k8s.pod.name']",
         "not stored: ResourceAttributes['k8s.pod.name'] (and __hdx_materialized_k8s.pod.name)"),
        ("SessionId", "SessionId", "LogAttributes['obench.session_id']", "LogAttributes['obench.session_id'] when not empty"),
        ("UserId", "UserId", "LogAttributes['obench.user_id']", "LogAttributes['obench.user_id'] when not empty"),
        ("ClusterRegion", _s("ClusterRegion"), "ResourceAttributes['cloud.region']",
         "not stored: ResourceAttributes['cloud.region'] holds it"),
        ("LogType", _s("LogType"), "LogAttributes['logtype']", "LogAttributes['logtype'] when not empty"),
        ("HttpStatus", _s("HttpStatus"), "LogAttributes['http_status']", "LogAttributes['http_status'] when not empty"),
        ("Body", "Body", "Body", "Body"),
        ("ScopeName", "ScopeName", "ScopeName", "ScopeName"),
        ("ScopeVersion", _s("ScopeVersion"), _s("ScopeVersion"), "ScopeVersion"),
        ("ResourceAttributes", _m("ResourceAttributes"), _m("ResourceAttributes"), "ResourceAttributes"),
        ("LogAttributes", _m("LogAttributes"),
         _m("mapFilter((k, v) -> k NOT IN (%s), LogAttributes)" % ", ".join("'%s'" % k for k in LOG_ADDED)),
         "LogAttributes (the keys above added)"),
    ],
    "spans": [
        ("Timestamp", _ns("Timestamp"), _ns("Timestamp"), "Timestamp"),
        ("TraceId", "TraceId", "TraceId", "TraceId"),
        ("SpanId", "SpanId", "SpanId", "SpanId"),
        ("ParentSpanId", "ParentSpanId", "ParentSpanId", "ParentSpanId"),
        ("TraceState", "TraceState", "TraceState", "TraceState"),
        ("SpanName", _s("SpanName"), _s("SpanName"), "SpanName"),
        ("SpanKind", _s("SpanKind"), _s("SpanKind"), "SpanKind"),
        ("ServiceName", _s("ServiceName"), _s("ServiceName"), "ServiceName"),
        ("ServiceVersion", _s("ServiceVersion"), "ResourceAttributes['service.version']",
         "not stored: ResourceAttributes['service.version'] holds it"),
        ("HostName", _s("HostName"), "ResourceAttributes['host.name']",
         "not stored: ResourceAttributes['host.name'] holds it"),
        ("K8sPodName", _s("K8sPodName"), "ResourceAttributes['k8s.pod.name']",
         "not stored: ResourceAttributes['k8s.pod.name'] holds it"),
        ("SessionId", "SessionId", "SpanAttributes['obench.session_id']", "SpanAttributes['obench.session_id'] when not empty"),
        ("UserId", "UserId", "SpanAttributes['obench.user_id']", "SpanAttributes['obench.user_id'] when not empty"),
        ("Duration", "toInt64(Duration)", "toInt64(Duration)", "Duration (UInt64)"),
        ("StatusCode", _s("StatusCode"), _s("StatusCode"), "StatusCode"),
        ("StatusMessage", "StatusMessage", "StatusMessage", "StatusMessage"),
        ("HttpRoute", "ifNull(toString(HttpRoute), '<null>')",
         "if(mapContains(SpanAttributes, 'http.route'), SpanAttributes['http.route'], '<null>')",
         "SpanAttributes['http.route'] where the map lacks that key"),
        ("ScopeName", "ScopeName", "ScopeName", "ScopeName"),
        ("ScopeVersion", "ScopeVersion", "ScopeVersion", "ScopeVersion"),
        ("ResourceAttributes", _m("ResourceAttributes"), _m("ResourceAttributes"), "ResourceAttributes"),
        ("SpanAttributes",
         _m(ROUTE_MERGE),
         _m("mapFilter((k, v) -> k NOT IN (%s), SpanAttributes)" % ", ".join("'%s'" % k for k in SPAN_ADDED)),
         "SpanAttributes (the keys above added)"),
        ("Events", "arrayMap(e -> (%s, toString(e.name), %s), Events)" % (_ns("e.time"), _m("e.attributes")),
         "arrayMap((t, n, a) -> (%s, toString(n), %s), `Events.Timestamp`, `Events.Name`, `Events.Attributes`)" % (
             _ns("t"), _m("a")), "Events.Timestamp / Events.Name / Events.Attributes"),
    ],
}
# canonical fields with no ClickStack column (not part of G-03c), and why
NOT_STORED = {
    "logs": [("RowId", "the obench row number; ClickStack has no row id"),
             ("ObservedTimestamp", "ClickStack's logs table has no ObservedTimestamp column (differs from Timestamp "
                                   "on some rows of the generated data)")],
    "spans": [("RowId", "the obench row number; ClickStack has no row id"),
              ("HttpStatusCode", "the span map already holds it (http.response.status_code or http.status_code)")],
}
# the checks per placed field: canonical field -> the rows that carry it on each side (count where non-empty)
PLACED = {"logs": ["SessionId", "UserId", "LogType", "HttpStatus", "K8sPodName", "K8sNamespaceName",
                   "ServiceVersion", "HostName", "ClusterRegion"],
          "spans": ["SessionId", "UserId", "HttpRoute", "K8sPodName", "ServiceVersion", "HostName", "Duration",
                    "Events"]}


def _added(pairs) -> str:
    return "CAST(mapFilter((k, v) -> v != '', map(%s)), '%s')" % (", ".join("'%s', %s" % kv for kv in pairs), ATTR_MAP)


def copy_sql(db: str, cs: str, signal: str, day: str) -> str:
    """One day partition of one node's obench table into the same node's ClickStack table."""
    if signal == "logs":
        add = _added([("logtype", "toString(LogType)"), ("http_status", "toString(HttpStatus)"),
                      ("obench.session_id", "SessionId"), ("obench.user_id", "UserId")])
        return ("INSERT INTO %s.otel_logs_local (Timestamp, TraceId, SpanId, TraceFlags, SeverityText, SeverityNumber, "
                "ServiceName, Body, ResourceSchemaUrl, ResourceAttributes, ScopeSchemaUrl, ScopeName, ScopeVersion, "
                "ScopeAttributes, LogAttributes, EventName) "
                "SELECT Timestamp, TraceId, SpanId, TraceFlags, SeverityText, SeverityNumber, ServiceName, Body, '', "
                "ResourceAttributes, '', ScopeName, ScopeVersion, map(), mapUpdate(LogAttributes, %s), '' "
                "FROM %s.otel_logs_local WHERE toDate(Timestamp) = '%s'" % (cs, add, db, day))
    add = _added([("obench.session_id", "SessionId"), ("obench.user_id", "UserId")])
    route = ROUTE_MERGE
    return ("INSERT INTO %s.otel_traces_local (Timestamp, TraceId, SpanId, ParentSpanId, TraceState, SpanName, SpanKind, "
            "ServiceName, ResourceAttributes, ScopeName, ScopeVersion, SpanAttributes, Duration, StatusCode, "
            "StatusMessage, `Events.Timestamp`, `Events.Name`, `Events.Attributes`, `Links.TraceId`, `Links.SpanId`, "
            "`Links.TraceState`, `Links.Attributes`) "
            "SELECT Timestamp, TraceId, SpanId, ParentSpanId, TraceState, SpanName, SpanKind, ServiceName, "
            "ResourceAttributes, ScopeName, ScopeVersion, mapUpdate(%s, %s), toUInt64(Duration), StatusCode, "
            "StatusMessage, arrayMap(e -> e.time, Events), arrayMap(e -> e.name, Events), "
            "arrayMap(e -> e.attributes, Events), [], [], [], [] "
            "FROM %s.otel_spans_local WHERE toDate(Timestamp) = '%s'" % (cs, route, add, db, day))


def partitions_sql(db: str, table: str) -> str:
    return ("SELECT DISTINCT partition FROM system.parts WHERE database = '%s' AND table = '%s' AND active "
            "ORDER BY partition" % (db, table))


def drop_partition_sql(cs: str, table: str, day: str) -> str:
    return "ALTER TABLE %s.%s_local DROP PARTITION '%s'" % (cs, table, day)


def day_count_sql(db: str, table: str, day: str) -> str:
    return "SELECT count() FROM %s.%s_local WHERE toDate(Timestamp) = '%s'" % (db, table, day)


def _row_hash(exprs) -> str:
    return "cityHash64(%s)" % ", ".join(exprs)


def g03c_sql(db: str, signal: str, side: str) -> str:
    """One query per side and node (`*_local`) or over the cluster (the Distributed table): count, the full-row
    checksum, and per placed field its checksum and the count of rows where it is not empty. side: obench | cs."""
    rows = PLACEMENT[signal]
    i = 1 if side == "obench" else 2
    table = ("otel_logs" if signal == "logs" else "otel_spans") if side == "obench" else \
        ("otel_logs" if signal == "logs" else "otel_traces")
    cols = ["count() AS n", "sum(%s) AS row_sum" % _row_hash([r[i] for r in rows])]
    by = {r[0]: r for r in rows}
    for f in PLACED[signal]:
        e = by[f][i]
        cols.append("sum(cityHash64(%s)) AS `sum.%s`" % (e, f))
        empty = "'<null>'" if f == "HttpRoute" else ("[]" if f == "Events" else ("0" if f == "Duration" else "''"))
        cols.append("countIf(%s != %s) AS `set.%s`" % (e, empty, f))
    return "SELECT %s FROM %s.%s" % (", ".join(cols), db, table)


def g03c_compare(signal: str, a: dict, b: dict) -> dict:
    """a, b: {column: value} of the obench and ClickStack sides. -> {status, rows: [{check, obench, cs, ok}]}."""
    out = []
    for k in a:
        out.append({"check": k, "obench": a[k], "cs": b.get(k), "ok": str(a[k]) == str(b.get(k))})
    ok = all(r["ok"] for r in out) and set(a) == set(b) and out
    return {"signal": signal, "status": "pass" if ok else "fail", "rows": out}

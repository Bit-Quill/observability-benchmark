# SPDX-License-Identifier: Apache-2.0
"""Where each schema keeps each value: the OS-OPT target indices beside the two ClickHouse schemas (obench.chschema),
generated from the schema files and the loaders' placement, for the reports' schema sections.

pairs(signal, system) -> [(OS-OPT field, OS-OPT type, ClickHouse column or map key, ClickHouse type, note)], one row
per OS-OPT field, then one row per ClickHouse column that no OS-OPT field corresponds to.
"""
from __future__ import annotations

import json
import os
import re

from ..catalog import REPO_ROOT

# OS-OPT field -> ClickHouse column (both schemas); a field not listed here is an attribute key read from a map
LOG_FIELDS = {"@timestamp": "Timestamp", "traceId": "TraceId", "spanId": "SpanId", "flags": "TraceFlags",
              "severity.text": "SeverityText", "severity.number": "SeverityNumber", "body": "Body",
              "instrumentationScope.name": "ScopeName", "instrumentationScope.version": "ScopeVersion",
              "instrumentationScope.schemaUrl": "ScopeSchemaUrl", "resource.schemaUrl": "ResourceSchemaUrl",
              "resource.attributes.service.name": "ServiceName", "service_name": "ServiceName"}
LOG_NOTES = {"service_name": "a copy of resource.attributes.service.name, the index sort key (D-145)"}
LOG_NOT_LOADED = {"observedTime": "not loaded: neither ClickHouse schema has a column for the observed time",
                  "time": "not loaded: it would only repeat @timestamp",
                  "droppedAttributesCount": "not loaded: the exporter stores no dropped-attribute counts",
                  "instrumentationScope.droppedAttributesCount": "not loaded: no dropped-attribute counts",
                  "resource.droppedAttributesCount": "not loaded: no dropped-attribute counts"}
SPAN_FIELDS = {"timestamp": "Timestamp", "duration_ns": "Duration", "trace_id": "TraceId", "span_id": "SpanId",
               "parent_span_id": "ParentSpanId", "trace_state": "TraceState", "span_name": "SpanName",
               "span_kind": "SpanKind", "service_name": "ServiceName", "status_code": "StatusCode",
               "status_message": "StatusMessage", "scope_name": "ScopeName", "scope_version": "ScopeVersion",
               "resource_attributes": "ResourceAttributes", "span_attributes": "SpanAttributes",
               "events": "Events.Timestamp, Events.Name, Events.Attributes",
               "service_version": "ResourceAttributes['service.version']",
               "http_route": "SpanAttributes['http.route']", "session_id": "SpanAttributes['obench.session_id']",
               "end_timestamp": "(none): ClickHouse stores the start and Duration"}
MAT = {"ch": "__otel_materialized_", "cs": "__hdx_materialized_"}


def _mapping(signal: str) -> dict:
    f = os.path.join(REPO_ROOT, "schemas", "opensearch", "obench-%s-index.json" % signal)
    with open(f, encoding="utf-8") as fh:
        return json.load(fh)


def ch_columns(system: str, signal: str) -> list:
    """[(column, type)] of a schema's table, from the statement the loader sends."""
    from .. import chschema
    from .envinfo import _ch_table
    return _ch_table(chschema.local_ddl(system, "db", signal))[0]


def pairs(signal: str, system: str = "ch") -> list:
    props = _mapping(signal)["mappings"]["properties"]
    chc = dict(ch_columns(system, signal))
    used, rows = set(), []
    for f, v in props.items():
        typ = v.get("type", "object")
        note = ""
        if signal == "logs":
            if f in LOG_FIELDS:
                ch = LOG_FIELDS[f]
            elif f.startswith("resource.attributes."):
                k = f[len("resource.attributes."):]
                mat = "%s%s" % (MAT[system], k)
                ch = mat if mat in chc else "ResourceAttributes['%s']" % k
                if mat in chc:
                    note = "also in ResourceAttributes['%s']" % k
            elif f.startswith("attributes."):
                k = f[len("attributes."):]
                ch = "LogAttributes['%s']" % k
                if system == "cs" and k == "session.id":
                    note = "also in __hdx_materialized_session.id"
            else:
                ch = "(none)"
            if f in LOG_NOT_LOADED:
                note = LOG_NOT_LOADED[f]
            note = LOG_NOTES.get(f, note)
        else:
            ch = SPAN_FIELDS.get(f, "(none)")
            if f == "events":
                typ = "nested (time, name, attributes)"
        base = re.sub(r"\[.*$", "", ch)
        used.update(x.strip() for x in base.split(","))
        rows.append((f, typ, ch, chc.get(base, ""), note))
    for c, t in chc.items():
        if c not in used and not any(c.startswith(u + ".") or u.startswith(c + ".") for u in used):
            why = "the data has none" if c.startswith(("Links", "ScopeAttributes", "EventName")) else \
                "computed by ClickHouse" if "MATERIALIZED" in t or "ALIAS" in t else "no OS-OPT field"
            rows.append(("(none)", "", c, t, why))
    return rows


DIFFERENCES = (
    '<ul class="note">'
    '<li><b>Attributes.</b> The OS-OPT logs index has one typed field per attribute key '
    '(<code>resource.attributes.&lt;key&gt;</code>, <code>attributes.&lt;key&gt;</code>), while both ClickHouse '
    'schemas keep the attributes in <code>Map</code> columns and the queries read <code>Map[\'key\']</code>; '
    'pod and namespace are read from each schema\'s materialized columns. A key the strict mapping does not have '
    'is not written to OS-OPT and is counted in the load record.</li>'
    '<li><b>Span fields.</b> The OS-OPT spans index has fields of its own for the HTTP route, the service version '
    'and the session id; ClickHouse reads them from <code>SpanAttributes</code> and <code>ResourceAttributes</code>. '
    'The span events are a <code>nested</code> field on OS-OPT and the <code>Events.*</code> arrays on ClickHouse.'
    '</li>'
    '<li><b>OpenSearch 3.7.</b> The index bodies leave out four settings of the reference definitions, which were '
    'written for 3.9: <code>index.composite.sorted_set_doc_values.enabled</code>, '
    '<code>index.composite.flat_object_array_values</code> and <code>index.parquet.sparse_leaf</code> (unknown on '
    '3.7) and <code>index.replication.type: DOCUMENT</code> (accepted but ignored on 3.7; the index stays '
    '<code>SEGMENT</code>).</li>'
    '<li><b>ClickStack queries.</b> The ClickStack texts are written as ClickStack\'s UI renders them: its '
    'materialized columns, and a string equality on a map key as a lookup in the key=value items column, which has '
    'a text index.</li>'
    '<li><b>No row id.</b> No schema has a row id: the row check after each load (G-03) compares counts per group '
    'and totals with the dataset instead.</li></ul>')

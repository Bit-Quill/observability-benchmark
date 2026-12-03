# SPDX-License-Identifier: Apache-2.0
"""Where each schema keeps each value: the OS-OPT target indices beside the two ClickHouse schemas (obench.chschema),
generated from the schema files and the loaders' placement, for the reports' schema sections.

pairs(signal, system, fields) -> [(OS-OPT field, OS-OPT type, ClickHouse column or map key, ClickHouse type, note)],
one row per OS-OPT field, then one row per ClickHouse column that no OS-OPT field corresponds to. The OS-OPT fields
are the schema file's listed fields plus its dynamic templates (obench.osmapping): without `fields`, one row per
template (`resource.attributes.*`: every key the data sends becomes one keyword field); with `fields`, the field list
the post-load mapping check (G-22) recorded, one row per field. A spans map key is stored with `@` for each `.`
(obench.loaders.osdocs); its ClickHouse map key has the dots back.
"""
from __future__ import annotations

import json
import os
import re

from .. import osmapping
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
               "events.time": "Events.Timestamp", "events.name": "Events.Name"}
# fields of the reference mapping the target index leaves out, with the reason (shown as rows of their own)
SPAN_LEFT_OUT = {"end_timestamp": "left out (D-159): both systems store the start and the duration; the end time is "
                                  "timestamp + duration_ns and no query reads it"}
SPAN_MAPS = {"resource_attributes.": "ResourceAttributes", "span_attributes.": "SpanAttributes",
             "events.attributes.": "Events.Attributes"}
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


def os_fields(signal: str, fields: dict | None = None) -> list:
    """[(field, type, note)] of the OS-OPT index: the recorded post-load fields when given, else the schema file's
    listed fields and one row per dynamic template."""
    from .. import osmapping
    b = _mapping(signal)
    listed = osmapping.leaves(b["mappings"]["properties"])
    if fields:
        return [(f, t, "" if f in listed else "dynamic template") for f, t in sorted(fields.items())]
    out = [(f, t, "") for f, t in listed.items()]
    for name, pm, _mt, typ in osmapping.templates(b):
        out.append((pm, "%s (dynamic template %s)" % (typ, name), "one %s field per key the data sends" % typ))
    return out


def recorded_fields(run_path: str) -> dict:
    """{signal: {field: type}} from the mapping check (G-22) of a run's OS-OPT load unit; {} when it has none."""
    import glob
    out = {}
    for d in sorted(glob.glob(os.path.join(run_path, "*-TC-ING-01-os"))):
        atts = sorted(glob.glob(os.path.join(d, "a*")), key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0))
        for a in reversed(atts):
            try:
                with open(os.path.join(a, "mapping-check.json"), encoding="utf-8") as fh:
                    mc = json.load(fh)
            except (OSError, ValueError):
                continue
            for rec in (mc.get("indices") or {}).values():
                if rec.get("target") and rec.get("fields"):
                    out.setdefault(rec["target"], rec["fields"])
            break
        if out:
            break
    return out


def _ch_of_attr(f: str, signal: str, system: str, chc: dict) -> tuple:
    """(ClickHouse column or map key, note) of an attribute field or template path of the OS-OPT index."""
    if signal == "logs":
        if f.startswith("resource.attributes."):
            k = f[len("resource.attributes."):]
            mat = "%s%s" % (MAT[system], k)
            if mat in chc:
                return mat, "also in ResourceAttributes['%s']" % k
            return "ResourceAttributes['%s']" % k, ""
        if f.startswith("attributes."):
            k = f[len("attributes."):]
            note = "also in __hdx_materialized_session.id" if system == "cs" and k == "session.id" else ""
            return "LogAttributes['%s']" % k, note
        return None, ""
    for pre, col in SPAN_MAPS.items():
        if f.startswith(pre):
            k = f[len(pre):]
            return "%s['%s']" % (col, k), ""
    return None, ""


def pairs(signal: str, system: str = "ch", fields: dict | None = None) -> list:
    chc = dict(ch_columns(system, signal))
    used, rows = set(), []
    for f, typ, tnote in os_fields(signal, fields):
        note = tnote
        if signal == "logs" and f in LOG_FIELDS:
            ch = LOG_FIELDS[f]
        elif signal == "spans" and f in SPAN_FIELDS:
            ch = SPAN_FIELDS[f]
        else:
            ch, n2 = _ch_of_attr(f, signal, system, chc)
            ch = ch or "(none)"
            note = "; ".join(x for x in (note, n2) if x)
        if signal == "logs":
            if f in LOG_NOT_LOADED:
                note = LOG_NOT_LOADED[f]
            note = LOG_NOTES.get(f, note)
        base = re.sub(r"\[.*$", "", ch)
        used.update(x.strip() for x in base.split(","))
        rows.append((f, typ, ch, chc.get(base, ""), note))
    if signal == "spans":
        rows += [(f, "(not stored)", "(none)", "", why) for f, why in SPAN_LEFT_OUT.items()]
    for c, t in chc.items():
        if c not in used and not any(c.startswith(u + ".") or u.startswith(c + ".") for u in used):
            why = "the data has none" if c.startswith(("Links", "ScopeAttributes", "EventName")) else \
                "computed by ClickHouse" if "MATERIALIZED" in t or "ALIAS" in t else "no OS-OPT field"
            rows.append(("(none)", "", c, t, why))
    return rows


DIFFERENCES = (
    '<ul class="note">'
    '<li><b>Attributes.</b> On OS-OPT each attribute map is a <code>disable_objects</code> object whose dynamic '
    'templates map every key the data sends, as captured, to one flat <code>keyword</code> field '
    '(<code>resource.attributes.&lt;key&gt;</code>, <code>attributes.&lt;key&gt;</code>, '
    '<code>span_attributes.&lt;key&gt;</code>; a dotted key stays one field, so <code>upstream_cluster</code> and '
    '<code>upstream_cluster.name</code>, or <code>context</code> and <code>context.total</code>, are both held); '
    'the keys of another type are declared before ingest: the int, double and bool keys of the seed\'s type table '
    '(D-164; logs %s, spans %s), listed with their types in the index body; every string key is discovered at load '
    'and mapped by the keyword template. A dataset without attribute types (seed v3) loads into the legacy bodies '
    '(logs %s, spans %s). PPL reads a key as '
    '<code>map.`key`</code>. Both ClickHouse schemas keep the attributes in '
    '<code>Map</code> columns and the queries read <code>Map[\'key\']</code>; pod and namespace are read from each '
    'schema\'s materialized columns. A value that does not convert to its listed type is not written to OS-OPT and '
    'is counted in the load record.</li>'
    '<li><b>Span fields.</b> The service version and the HTTP route are read from the maps on every system; only <code>service_name</code> is a top-level copy '
    '(the index sort). The span events are a <code>nested</code> field on OS-OPT and the <code>Events.*</code> '
    'arrays on ClickHouse.</li>'
    '<li><b>OpenSearch 3.7.</b> The index bodies leave out four settings of the reference definitions, which were '
    'written for 3.9: <code>index.composite.sorted_set_doc_values.enabled</code>, '
    '<code>index.composite.flat_object_array_values</code> and <code>index.parquet.sparse_leaf</code> (unknown on '
    '3.7) and <code>index.replication.type: DOCUMENT</code> (accepted but ignored on 3.7; the index stays '
    '<code>SEGMENT</code>).</li>'
    '<li><b>ClickStack queries.</b> The ClickStack texts are written as ClickStack\'s UI renders them: its '
    'materialized columns, and a string equality on a map key as a lookup in the key=value items column, which has '
    'a text index.</li>'
    '<li><b>No row id.</b> No schema has a row id: the row check after each load (G-03) compares counts per group '
    'and totals with the dataset instead.</li></ul>' % (osmapping.typed_summary("logs"), osmapping.typed_summary("spans"),
                                       osmapping.typed_summary("logs", "legacy"),
                                       osmapping.typed_summary("spans", "legacy")))


def differences() -> str:
    """DIFFERENCES for the job being rendered: a general-engine job's leaves out the item on the Optimized engine's
    index bodies on OpenSearch 3.7 (composite and Parquet settings, D-417)."""
    from ..systems import is_general
    if not is_general():
        return DIFFERENCES
    return re.sub(r"<li><b>OpenSearch 3\.7\.</b>.*?</li>", "", DIFFERENCES, flags=re.S)

# SPDX-License-Identifier: Apache-2.0
"""D-313: field by field, what ClickHouse indexes in the ClickStack logs table (schemas/clickhouse/clickstack/
otel_logs.sql: its ORDER BY, PARTITION BY and skip/text indexes; the same as SHOW CREATE TABLE otel_logs_local on the
stacks) against what the daily (ch-exact) OpenSearch layout indexes (schemas/opensearch/daily/
obench-logs-ch-exact-template.json), for both report views. `differs` names where the two do not index the same
thing; test_d313 checks every row against both files."""
from __future__ import annotations

from html import escape

from .html import table

# (ClickHouse column or expression, how ClickHouse indexes it, ch-exact field(s), how the ch-exact layout indexes it,
#  same / differs: what differs)
ROWS = (
    ("Timestamp", "PARTITION BY toDate(Timestamp); ORDER BY key 1 toStartOfFiveMinutes(Timestamp), key 3 Timestamp",
     "@timestamp, ts_bucket_5m", "one index per UTC day (date_index_name); index sort ts_bucket_5m, then @timestamp "
     "(keys 1 and 3); date fields columnar", "same"),
    ("ServiceName", "ORDER BY key 2; no skip index", "service_name", "index sort key 2; keyword, index: false",
     "same"),
    ("TraceId", "idx_trace_id: text(tokenizer = 'array')", "traceId", "keyword, indexed", "same"),
    ("SpanId", "no index", "spanId", "keyword, index: false", "same"),
    ("SeverityText, SeverityNumber", "no index", "severity.text, severity.number",
     "keyword, index: false; integer (columnar)", "same"),
    ("Body", "idx_lower_body: text(tokenizer = 'splitByNonAlpha') on lower(Body)", "body",
     "text, analyzer ch_split_non_alpha (pattern tokenizer on the ASCII non-alphanumerics, lowercase token filter), "
     "no norms", "differs: the lowercase token filter lowers every letter; ClickHouse lower() changes ASCII letters "
     "only, so a token with a non-ASCII capital letter differs"),
    ("mapKeys(ResourceAttributes)", "idx_res_attr_key: text(tokenizer = 'array')", "resource_attr_keys",
     "keyword, multi_value, indexed (filled by the pipeline)", "same"),
    ("ResourceAttributeItems (key=value)", "idx_res_attr_items: text(tokenizer = 'array')", "resource_attr_items",
     "keyword, multi_value, indexed (filled by the pipeline)",
     "same keys; a value is the text ClickHouse's Map holds there and the JSON value's text (Painless toString) here"),
    ("mapKeys(ScopeAttributes)", "idx_scope_attr_key: text(tokenizer = 'array')", "scope_attr_keys",
     "keyword, multi_value, indexed", "same"),
    ("ScopeAttributeItems (key=value)", "idx_scope_attr_items: text(tokenizer = 'array')", "scope_attr_items",
     "keyword, multi_value, indexed", "same"),
    ("mapKeys(LogAttributes)", "idx_log_attr_key: text(tokenizer = 'array')", "log_attr_keys",
     "keyword, multi_value, indexed", "same"),
    ("LogAttributeItems (key=value)", "idx_log_attr_items: text(tokenizer = 'array')", "log_attr_items",
     "keyword, multi_value, indexed",
     "same keys; a value is the text ClickHouse's Map holds there and the JSON value's text (Painless toString) here"),
    ("LogAttributes['session.id']", "idx_session_id: text(tokenizer = 'array') on the materialized column",
     "attributes.session.id", "keyword, indexed", "same"),
    ("ResourceAttributes[k], LogAttributes[k], ScopeAttributes[k] (other keys; k8s.* materialized columns)",
     "no index", "resource.attributes.*, attributes.*, instrumentationScope.attributes.*",
     "keyword, index: false (string templates); long, double, boolean columnar", "same"),
    ("ScopeName, ScopeVersion, ScopeSchemaUrl, ResourceSchemaUrl", "no index",
     "instrumentationScope.name, .version, .schemaUrl, resource.schemaUrl", "keyword, index: false", "same"),
    ("TraceFlags", "no index", "flags", "long (columnar)", "same"),
)

# D-367: the rows that differ on the ch-exact layout in one index (schemas/opensearch/chexact/
# obench-logs-chexact-index.json); every other row is the same as ROWS
SINGLE_ROWS = {
    "Timestamp": ("Timestamp", "PARTITION BY toDate(Timestamp); ORDER BY key 1 toStartOfFiveMinutes(Timestamp), key 3 "
                  "Timestamp", "@timestamp", "one index, no per-day split; index sort key 1 @timestamp; date fields "
                  "columnar", "differs: one index sorted by the time itself, where ClickHouse has one partition per day "
                  "ordered by the 5-minute bucket first"),
    "ServiceName": ("ServiceName", "ORDER BY key 2; no skip index", "service_name",
                    "index sort key 2 (after the nanosecond time, so it orders only rows of the same time); keyword, "
                    "index: false", "differs: rows are not grouped by service inside a time bucket"),
    "SeverityText, SeverityNumber": ("SeverityText, SeverityNumber", "no index", "severity.text, severity.number",
                                     "keyword, indexed (OpenSearch's default for a keyword); integer (columnar)",
                                     "differs: severity.text is indexed on OpenSearch only"),
}


# D-375: on ch-exact-np the six attribute arrays are mapped but no pipeline fills them and the session id is not
# indexed; D-404: the service name attribute is not indexed either
# (schemas/opensearch/chexact/obench-logs-chexact-np-index.json)
NP_ATTR = "keyword, multi_value, indexed, but empty: the layout runs no ingest pipeline (D-375)"
NP_DIFFERS = "differs: ClickHouse keeps this index; OpenSearch stores and indexes nothing here"
NP_ROWS = {
    "LogAttributes['session.id']": ("LogAttributes['session.id']", "idx_session_id: text(tokenizer = 'array') on the "
                                    "materialized column", "attributes.session.id", "keyword, index: false",
                                    "differs: ClickHouse keeps this index; no query reads it"),
}
# D-404: no service name row: the field is index: false as on ch-exact, and the ch-exact table says the same


def rows(layout: str = "daily") -> tuple:
    if layout not in ("ch-exact", "ch-exact-np"):
        return ROWS
    out = tuple(SINGLE_ROWS.get(r[0], r) for r in ROWS)
    if layout == "ch-exact-np":
        out = tuple((a, b, c, NP_ATTR, NP_DIFFERS) if c.endswith(("_attr_keys", "_attr_items")) else (a, b, c, d, e)
                    for a, b, c, d, e in out)
        out = tuple(NP_ROWS.get(r[0], r) for r in out)
    return out


GEN_NOTE = ('<p class="note"><b>What each system indexes (D-313, D-416).</b> ClickHouse: the ClickStack %s table '
            '(%s: ORDER BY, PARTITION BY, skip and text indexes). OS-GEN: every field of the mapping is indexed '
            '(schemas/opensearch/%s, the %s mapping with <code>index: false</code> removed), so it indexes every field '
            'ClickHouse indexes and fields ClickHouse does not. The field-by-field table is in the OS-OPT job\'s report '
            '(the same mapping, where its rows that read <code>index: false</code> are indexed here).</p>')


def html(concise: bool = False, layout: str = "daily") -> str:
    if layout == "ch-exact-gen":                     # D-416
        return GEN_NOTE % ("logs", "otel_logs_local", "gen/obench-logs-gen-index.json", "ch-exact-np")
    rows_ = [[escape(a), escape(b), "<code>%s</code>" % escape(c), escape(d),
              escape(e) if e == "same" else "<b>%s</b>" % escape(e)] for a, b, c, d, e in rows(layout)]
    what = {"ch-exact": "the ch-exact mapping in one logs index (D-367)",
            "ch-exact-np": "the ch-exact mapping in one logs index with no ingest pipeline (D-375)"}.get(
        layout, "the daily layout's ch-exact mapping")
    note = ('<p class="note"><b>What each system indexes (D-313).</b> ClickHouse: the ClickStack logs table '
            '(otel_logs_local: ORDER BY, PARTITION BY, skip and text indexes). OpenSearch: %s. Rows marked differs '
            'are where the two do not index the same thing.</p>' % what)
    return note + '<div style="overflow-x:auto">%s</div>' % table(
        ["ClickHouse column", "ClickHouse indexing", "OpenSearch field", "OpenSearch (ch-exact) indexing", "same?"],
        rows_)


# D-320: ClickHouse's otel_traces table (SHOW CREATE TABLE otel_traces_local, the same as
# schemas/clickhouse/clickstack/otel_traces.sql) against the Improved spans index
# (schemas/opensearch/improved/obench-spans-improved-index.json)
SPANS_ROWS = (
    ("Timestamp", "PARTITION BY toDate(Timestamp); ORDER BY key 3 toDateTime(Timestamp)", "timestamp",
     "index sort key 3; date_nanos (columnar); one index, no per-day split", "differs: one spans index, where "
     "ClickHouse has one partition per day"),
    ("ServiceName", "ORDER BY key 1; no skip index", "service_name", "index sort key 1; keyword, index: false", "same"),
    ("SpanName", "ORDER BY key 2; idx_lower_span_name: text(tokenizer = 'splitByNonAlpha') on lower(SpanName)",
     "span_name, span_name.text", "index sort key 2; keyword, index: false; sub-field text with the "
     "ch_split_non_alpha analyzer", "differs: span_name.text is not addressable from PPL (\"Field [span_name.text] "
     "not found\"), so no query can use it; the lowercase filter also lowers non-ASCII letters"),
    ("TraceId", "idx_trace_id: text(tokenizer = 'array')", "trace_id", "keyword, indexed", "same"),
    ("ResourceAttributes['rum.sessionId']", "idx_rum_session_id: text(tokenizer = 'array') on the materialized column",
     "resource_attributes.rum.sessionId", "keyword, indexed", "same"),
    ("mapKeys(ResourceAttributes)", "idx_res_attr_key: text(tokenizer = 'array')", "resource_attr_keys",
     "keyword, multi_value, indexed (filled by the pipeline)", "same"),
    ("ResourceAttributeItems (key=value)", "idx_res_attr_items: text(tokenizer = 'array')", "resource_attr_items",
     "keyword, multi_value, indexed (filled by the pipeline)",
     "same keys; a value is the text ClickHouse's Map holds there and the JSON value's text (Painless toString) here"),
    ("mapKeys(SpanAttributes)", "idx_span_attr_key: text(tokenizer = 'array')", "span_attr_keys",
     "keyword, multi_value, indexed (filled by the pipeline)", "same"),
    ("SpanAttributeItems (key=value)", "idx_span_attr_items: text(tokenizer = 'array')", "span_attr_items",
     "keyword, multi_value, indexed (filled by the pipeline)",
     "same keys; a value is the text ClickHouse's Map holds there and the JSON value's text (Painless toString) here"),
    ("Duration", "idx_duration: minmax, GRANULARITY 1", "duration_ns", "long (columnar)",
     "differs: no min/max skip structure is declared; the Parquet column statistics are the engine's own"),
    ("SpanId, ParentSpanId, TraceState, SpanKind, StatusCode, StatusMessage, ScopeName, ScopeVersion", "no index",
     "span_id, parent_span_id, trace_state, span_kind, status_code, status_message, scope_name, scope_version",
     "keyword, index: false", "same"),
    ("ResourceAttributes[k], SpanAttributes[k] (other keys)", "no index", "resource_attributes.*, span_attributes.*",
     "keyword, index: false (string templates); long, double, boolean columnar", "same"),
    ("Events.Name, Events.Attributes", "no index", "events.name, events.attributes.*",
     "nested; keyword, index: false", "same"),
    ("Links.*", "no index", "(none)", "not in the spans documents", "same: no query reads links"),
)


# D-377: on improved-np the four attribute arrays are mapped but no pipeline fills them, and span_name.text and the
# rum.sessionId index are gone; D-404: http.route is index: false
# (schemas/opensearch/improved/obench-spans-improved-np-index.json)
SPANS_NP_ATTR = "keyword, multi_value, indexed, but empty: the layout runs no ingest pipeline (D-377)"
SPANS_NP_ROWS = {
    "SpanName": ("SpanName", "ORDER BY key 2; idx_lower_span_name: text(tokenizer = 'splitByNonAlpha') on lower(SpanName)",
                 "span_name", "index sort key 2; keyword, index: false; no text sub-field",
                 "differs: ClickHouse keeps idx_lower_span_name; no query reads it"),
    "ResourceAttributes['rum.sessionId']": (
        "ResourceAttributes['rum.sessionId']", "idx_rum_session_id: text(tokenizer = 'array') on the materialized column",
        "resource_attributes.rum.sessionId", "keyword, index: false",
        "differs: ClickHouse keeps this index; no query reads it"),
}
# D-404: no http.route row: it is index: false as the Improved template maps every other key (the "other keys" row)


def spans_rows(layout: str = "improved") -> tuple:
    if layout != "improved-np":
        return SPANS_ROWS
    out = tuple((a, b, c, SPANS_NP_ATTR, NP_DIFFERS) if c.endswith(("_attr_keys", "_attr_items")) else (a, b, c, d, e)
                for a, b, c, d, e in SPANS_ROWS)
    return tuple(SPANS_NP_ROWS.get(r[0], r) for r in out)


def spans_html(concise: bool = False, layout: str = "improved") -> str:
    """The spans field table of the Improved layout or of improved-np (D-377); improved-gen states it in a note."""
    if layout == "improved-gen":                     # D-416
        return GEN_NOTE % ("traces", "otel_traces_local", "gen/obench-spans-gen-index.json", "improved-np")
    rows = [[escape(a), escape(b), "<code>%s</code>" % escape(c), escape(d),
             escape(e) if e == "same" else "<b>%s</b>" % escape(e)] for a, b, c, d, e in spans_rows(layout)]
    what = ("the Improved spans index with no ingest pipeline (D-377)" if layout == "improved-np"
            else "the Improved spans index")
    note = ('<p class="note"><b>Spans: what each system indexes (D-320).</b> ClickHouse: the ClickStack traces table '
            '(otel_traces_local: ORDER BY, PARTITION BY, skip and text indexes). OpenSearch: %s. '
            'Rows marked differs are where the two do not index the same thing.</p>' % what)
    return note + '<div style="overflow-x:auto">%s</div>' % table(
        ["ClickHouse column", "ClickHouse indexing", "OpenSearch field", "OpenSearch (Improved) indexing", "same?"],
        rows)

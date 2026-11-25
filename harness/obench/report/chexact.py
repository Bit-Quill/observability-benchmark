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


def html(concise: bool = False) -> str:
    rows = [[escape(a), escape(b), "<code>%s</code>" % escape(c), escape(d),
             escape(e) if e == "same" else "<b>%s</b>" % escape(e)] for a, b, c, d, e in ROWS]
    note = ('<p class="note"><b>What each system indexes (D-313).</b> ClickHouse: the ClickStack logs table '
            '(otel_logs_local: ORDER BY, PARTITION BY, skip and text indexes). OpenSearch: the daily layout\'s '
            'ch-exact mapping. Rows marked differs are where the two do not index the same thing.</p>')
    return note + '<div style="overflow-x:auto">%s</div>' % table(
        ["ClickHouse column", "ClickHouse indexing", "OpenSearch field", "OpenSearch (ch-exact) indexing", "same?"],
        rows)

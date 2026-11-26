-- SPDX-License-Identifier: Apache-2.0
-- W2 (the second workload, generator/obgen/w2.py): one table of container log lines, per node, under a Distributed
-- table of the plain name (obench.w2schema). {db} and {table} are filled by the harness. Default codecs;
-- LowCardinality(String) on the 12 low-cardinality string columns (level, host, stream, namespace, container, node,
-- app, app_version, http_method, region, zone, cluster: at most a few thousand values at any tier, D-354), plain
-- String on the others; ORDER BY the timestamp alone, so no column but time gets a sort-key advantage; a text
-- (inverted) index with the array tokenizer on trace_id, span_id and pod (each whole value is one token, D-364: the
-- form ClickStack's logs and traces tables use for TraceId), a text index on the lower-cased message with the
-- splitByNonAlpha tokenizer, no index on the container column (34 values). No partitioning: every W2 query reads the
-- whole range.
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    timestamp DateTime64(9),
    level LowCardinality(String),
    message String,
    host LowCardinality(String),
    stream LowCardinality(String),
    namespace LowCardinality(String),
    pod String,
    container LowCardinality(String),
    node LowCardinality(String),
    app LowCardinality(String),
    app_version LowCardinality(String),
    pod_ip IPv4,
    trace_id String,
    span_id String,
    request_id String,
    http_method LowCardinality(String),
    http_path String,
    http_status UInt16,
    latency_ms Float64,
    bytes UInt64,
    client_ip IPv4,
    tls_fingerprint String,
    user_id String,
    session_id String,
    region LowCardinality(String),
    zone LowCardinality(String),
    cluster LowCardinality(String),
    INDEX idx_trace_id trace_id TYPE text(tokenizer = 'array'),
    INDEX idx_span_id span_id TYPE text(tokenizer = 'array'),
    INDEX idx_pod pod TYPE text(tokenizer = 'array'),
    INDEX idx_lower_message lower(message) TYPE text(tokenizer = 'splitByNonAlpha')
)
ENGINE = MergeTree
ORDER BY (timestamp)
SETTINGS index_granularity = 8192;

-- SPDX-License-Identifier: Apache-2.0
-- W2 (the second workload, generator/obgen/w2.py): one table of container log lines, per node, under a Distributed
-- table of the plain name (obench.w2schema). {db} and {table} are filled by the harness. Plain column types and
-- default codecs; ORDER BY the timestamp alone, so no column but time gets a sort-key advantage; bloom filters
-- (false-positive rate 0.01, one per granule) on the three identifier columns, a text index on the lower-cased
-- message with the splitByNonAlpha tokenizer, no index on the container column (34 values). No partitioning: every
-- W2 query reads the whole range.
CREATE TABLE IF NOT EXISTS {db}.{table}
(
    timestamp DateTime64(9),
    level String,
    message String,
    host String,
    stream String,
    namespace String,
    pod String,
    container String,
    node String,
    app String,
    app_version String,
    pod_ip IPv4,
    trace_id String,
    span_id String,
    request_id String,
    http_method String,
    http_path String,
    http_status UInt16,
    latency_ms Float64,
    bytes UInt64,
    client_ip IPv4,
    tls_fingerprint String,
    user_id String,
    session_id String,
    region String,
    zone String,
    cluster String,
    INDEX idx_trace_id trace_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_span_id span_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_pod pod TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_lower_message lower(message) TYPE text(tokenizer = 'splitByNonAlpha')
)
ENGINE = MergeTree
ORDER BY (timestamp)
SETTINGS index_granularity = 8192;

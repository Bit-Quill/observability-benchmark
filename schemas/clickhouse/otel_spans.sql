-- SPDX-License-Identifier: Apache-2.0
-- obench spans table for ClickHouse (single node, pilot). Column set follows the OpenTelemetry Collector
-- ClickHouse exporter's traces table in opentelemetry-collector-contrib v0.159.0 (internal/sqltemplates/traces_table.sql,
-- the same on every ClickHouse version; its skip indexes verbatim, D-88) (Timestamp, TraceId, SpanId, ParentSpanId, TraceState,
-- SpanName, SpanKind, ServiceName, attributes as Map, Duration in ns, StatusCode/StatusMessage, events), typed for the
-- obgen canonical Parquet, plus promoted columns shared with the OS-OPT obench-* variant. Links are not generated.
-- Events are Array(Tuple(...)) instead of the exporter's Nested(...) so the Parquet list<struct> loads 1:1.
CREATE TABLE IF NOT EXISTS obench.otel_spans
(
    RowId               UInt64 CODEC(Delta(8), ZSTD(1)),
    Timestamp           DateTime64(9, 'UTC') CODEC(Delta(8), ZSTD(1)),
    TraceId             String CODEC(ZSTD(1)),
    SpanId              String CODEC(ZSTD(1)),
    ParentSpanId        String CODEC(ZSTD(1)),
    TraceState          String CODEC(ZSTD(1)),
    SpanName            LowCardinality(String) CODEC(ZSTD(1)),
    SpanKind            LowCardinality(String) CODEC(ZSTD(1)),
    ServiceName         LowCardinality(String) CODEC(ZSTD(1)),
    ServiceVersion      LowCardinality(String) CODEC(ZSTD(1)),
    HostName            LowCardinality(String) CODEC(ZSTD(1)),
    K8sPodName          LowCardinality(String) CODEC(ZSTD(1)),
    SessionId           String CODEC(ZSTD(1)),
    UserId              String CODEC(ZSTD(1)),
    Duration            Int64 CODEC(ZSTD(1)),
    StatusCode          LowCardinality(String) CODEC(ZSTD(1)),
    StatusMessage       String CODEC(ZSTD(1)),
    HttpRoute           LowCardinality(Nullable(String)) CODEC(ZSTD(1)),
    HttpStatusCode      Nullable(Int32) CODEC(ZSTD(1)),
    ScopeName           String CODEC(ZSTD(1)),
    ScopeVersion        String CODEC(ZSTD(1)),
    ResourceAttributes  Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    SpanAttributes      Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    Events              Array(Tuple(time DateTime64(9, 'UTC'), name String, attributes Map(String, String))) CODEC(ZSTD(1)),
    INDEX idx_trace_id TraceId TYPE bloom_filter(0.001) GRANULARITY 1,
    INDEX idx_res_attr_key mapKeys(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_res_attr_value mapValues(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_span_attr_key mapKeys(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_span_attr_value mapValues(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_duration Duration TYPE minmax GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY toDate(Timestamp)
ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))
SETTINGS index_granularity = 8192;

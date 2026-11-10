-- SPDX-License-Identifier: Apache-2.0
-- obench logs table for ClickHouse. Derived from the OpenTelemetry Collector ClickHouse exporter's logs table in
-- opentelemetry-collector-contrib v0.159.0 (exporter/clickhouseexporter/internal/sqltemplates/logs_table.sql), in the
-- form the exporter creates on ClickHouse >= 26.2 (text indexes; the release under test is 26.10, D-88): the six text
-- indexes below are the exporter's verbatim, on the columns obench has. Typed for the obgen canonical Parquet, plus
-- promoted columns shared with the OS-OPT obench-* variant (RowId, ServiceVersion, HostName, K8sNamespaceName,
-- K8sPodName, SessionId, UserId, and ClusterRegion, LogType, HttpStatus, which suite Q filters and groups on).
-- Deliberate differences from the exporter template, each with its reason, are listed in docs/decisions.md D-88
-- (sort key service then time, no Scope*/SchemaUrl/EventName/materialized k8s columns, explicit UTC).
-- Only Production-tier features; no settings changed.
-- For the 3-shard topology this is created as otel_logs_local on each node plus a Distributed table (see plan).
CREATE TABLE IF NOT EXISTS obench.otel_logs
(
    RowId               UInt64 CODEC(Delta(8), ZSTD(1)),
    Timestamp           DateTime64(9, 'UTC') CODEC(Delta(8), ZSTD(1)),
    ObservedTimestamp   DateTime64(9, 'UTC') CODEC(Delta(8), ZSTD(1)),
    TraceId             String CODEC(ZSTD(1)),
    SpanId              String CODEC(ZSTD(1)),
    TraceFlags          UInt8,
    SeverityText        LowCardinality(String) CODEC(ZSTD(1)),
    SeverityNumber      UInt8,
    ServiceName         LowCardinality(String) CODEC(ZSTD(1)),
    ServiceVersion      LowCardinality(String) CODEC(ZSTD(1)),
    HostName            LowCardinality(String) CODEC(ZSTD(1)),
    K8sNamespaceName    LowCardinality(String) CODEC(ZSTD(1)),
    K8sPodName          LowCardinality(String) CODEC(ZSTD(1)),
    SessionId           String CODEC(ZSTD(1)),
    UserId              String CODEC(ZSTD(1)),
    ClusterRegion       LowCardinality(String) CODEC(ZSTD(1)),
    LogType             LowCardinality(String) CODEC(ZSTD(1)),
    HttpStatus          LowCardinality(String) CODEC(ZSTD(1)),
    Body                String CODEC(ZSTD(1)),
    ScopeName           String CODEC(ZSTD(1)),
    ScopeVersion        LowCardinality(String) CODEC(ZSTD(1)),
    ResourceAttributes  Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    LogAttributes       Map(LowCardinality(String), String) CODEC(ZSTD(1)),
    INDEX idx_trace_id TraceId TYPE text(tokenizer = 'array'),
    INDEX idx_res_attr_key mapKeys(ResourceAttributes) TYPE text(tokenizer = 'array'),
    INDEX idx_res_attr_value mapValues(ResourceAttributes) TYPE text(tokenizer = 'array'),
    INDEX idx_log_attr_key mapKeys(LogAttributes) TYPE text(tokenizer = 'array'),
    INDEX idx_log_attr_value mapValues(LogAttributes) TYPE text(tokenizer = 'array'),
    INDEX idx_lower_body lower(Body) TYPE text(tokenizer = 'splitByNonAlpha')
)
ENGINE = MergeTree
PARTITION BY toDate(Timestamp)
ORDER BY (ServiceName, toDateTime(Timestamp), Timestamp)
SETTINGS index_granularity = 8192;

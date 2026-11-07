-- SPDX-License-Identifier: Apache-2.0
-- obench logs table for ClickHouse (single node, pilot). Column set follows the OpenTelemetry Collector
-- ClickHouse exporter's otel_logs table as commonly published (Timestamp, TraceId, SpanId, TraceFlags, SeverityText,
-- SeverityNumber, ServiceName, Body, Resource/Scope/Log attributes as Map, bloom/tokenbf skip indexes), typed for the
-- obgen canonical Parquet, plus promoted columns shared with the OS-OPT obench-* variant (RowId, ServiceVersion,
-- HostName, K8sNamespaceName, K8sPodName, SessionId, UserId, and ClusterRegion, LogType, HttpStatus, which suite Q
-- filters and groups on). Only GA features; no settings changed.
-- For the 3-shard topology, create this as otel_logs_local on each node plus a Distributed table (see plan).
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
    INDEX idx_trace_id TraceId TYPE bloom_filter(0.001) GRANULARITY 1,
    INDEX idx_res_attr_key mapKeys(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_log_attr_key mapKeys(LogAttributes) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX idx_body Body TYPE tokenbf_v1(32768, 3, 0) GRANULARITY 8
)
ENGINE = MergeTree
PARTITION BY toDate(Timestamp)
ORDER BY (ServiceName, toDateTime(Timestamp), Timestamp)
SETTINGS index_granularity = 8192;

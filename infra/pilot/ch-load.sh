#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# E7: start the installed (unmodified) ClickHouse server, create obench tables, load canonical Parquet, record
# counts/checksums, parts sizes and the tier of every setting/MergeTree setting that differs from default.
# Usage: bash ch-load.sh <schemas/clickhouse dir> <parquet root with logs/ spans/> <out dir>
set -euo pipefail
SD="$1"; DATA="$2"; OUT="$3"; mkdir -p "$OUT"
sudo systemctl start clickhouse-server
for _ in $(seq 1 30); do clickhouse-client -q "SELECT 1" >/dev/null 2>&1 && break; sleep 2; done
CH=(clickhouse-client "--format_csv_delimiter=,")
"${CH[@]}" -q "SELECT version()" | tee "$OUT/ch-version.txt"
"${CH[@]}" -q "CREATE DATABASE IF NOT EXISTS obench"
"${CH[@]}" -q "DROP TABLE IF EXISTS obench.otel_logs SYNC"
"${CH[@]}" -q "DROP TABLE IF EXISTS obench.otel_spans SYNC"
"${CH[@]}" --multiquery < "$SD/otel_logs.sql"
"${CH[@]}" --multiquery < "$SD/otel_spans.sql"
t0=$(date +%s.%N)
for f in "$DATA"/logs/*.parquet; do
  "${CH[@]}" -q "INSERT INTO obench.otel_logs SELECT row_id, timestamp, observed_timestamp, trace_id, span_id, trace_flags,
    severity_text, severity_number, service_name, service_version, host_name, k8s_namespace_name, k8s_pod_name,
    session_id, user_id, body, scope_name, scope_version, resource_attributes, log_attributes
    FROM input('row_id UInt64, timestamp DateTime64(9,''UTC''), observed_timestamp DateTime64(9,''UTC''), trace_id String,
    span_id String, trace_flags UInt8, severity_text String, severity_number UInt8, service_name String,
    service_version String, host_name String, k8s_namespace_name String, k8s_pod_name String, session_id String,
    user_id String, body String, scope_name String, scope_version String, resource_attributes Map(String,String),
    log_attributes Map(String,String)') FORMAT Parquet" < "$f"
done
t1=$(date +%s.%N)
for f in "$DATA"/spans/*.parquet; do
  "${CH[@]}" -q "INSERT INTO obench.otel_spans SELECT row_id, timestamp, trace_id, span_id, parent_span_id, trace_state,
    span_name, span_kind, service_name, service_version, host_name, k8s_pod_name, session_id, user_id, duration_ns,
    status_code, status_message, http_route, http_status_code, scope_name, scope_version, resource_attributes,
    span_attributes, events
    FROM input('row_id UInt64, timestamp DateTime64(9,''UTC''), trace_id String, span_id String, parent_span_id String,
    trace_state String, span_name String, span_kind String, service_name String, service_version String,
    host_name String, k8s_pod_name String, session_id String, user_id String, duration_ns Int64, status_code String,
    status_message String, http_route Nullable(String), http_status_code Nullable(Int32), scope_name String,
    scope_version String, resource_attributes Map(String,String), span_attributes Map(String,String),
    events Array(Tuple(time DateTime64(9,''UTC''), name String, attributes Map(String,String)))') FORMAT Parquet" < "$f"
done
t2=$(date +%s.%N)
awk -v a="$t0" -v b="$t1" -v c="$t2" 'BEGIN{printf "local evidence: load_logs_s=%.1f load_spans_s=%.1f\n", b-a, c-b}' > "$OUT/ch-load-timing.txt"
"${CH[@]}" -q "OPTIMIZE TABLE obench.otel_logs FINAL" || true
"${CH[@]}" -q "OPTIMIZE TABLE obench.otel_spans FINAL" || true
{
"${CH[@]}" -q "SELECT 'logs', count(), sum(RowId % 1000003), sum((RowId*7919) % 1000003), sum(lengthUTF8(Body)) FROM obench.otel_logs FORMAT TSV"
"${CH[@]}" -q "SELECT 'spans', count(), sum(RowId % 1000003), sum((RowId*7919) % 1000003), sum(Duration % 1000003) FROM obench.otel_spans FORMAT TSV"
} | tee "$OUT/ch-checksums.tsv"
"${CH[@]}" -q "SELECT table, sum(rows), sum(data_compressed_bytes), sum(data_uncompressed_bytes), sum(bytes_on_disk), count() AS parts
  FROM system.parts WHERE database='obench' AND active GROUP BY table FORMAT TSVWithNames" | tee "$OUT/ch-parts.tsv"
"${CH[@]}" -q "SELECT table, column, sum(column_data_compressed_bytes) c, sum(column_data_uncompressed_bytes) u FROM system.parts_columns
  WHERE database='obench' AND active GROUP BY table, column ORDER BY table, c DESC FORMAT TSVWithNames" > "$OUT/ch-columns.tsv"
# Every changed setting and its tier: only Production-tier settings are used, so results describe supported configurations
"${CH[@]}" -q "SELECT name, value, tier FROM system.settings WHERE changed FORMAT TSVWithNames" | tee "$OUT/ch-settings-changed.tsv"
"${CH[@]}" -q "SELECT name, value, tier FROM system.merge_tree_settings WHERE changed FORMAT TSVWithNames" | tee "$OUT/ch-mt-settings-changed.tsv"
"${CH[@]}" -q "SELECT name, value, tier FROM system.settings WHERE name IN ('use_query_cache','max_threads','max_memory_usage',
  'use_skip_indexes','optimize_read_in_order','query_plan_enable_optimizations','use_uncompressed_cache',
  'max_result_rows','result_overflow_mode') FORMAT TSVWithNames" > "$OUT/ch-settings-relevant.tsv"
"${CH[@]}" -q "SELECT tier, count() FROM system.settings GROUP BY tier FORMAT TSVWithNames" > "$OUT/ch-settings-tiers.tsv"
echo EXIT=0

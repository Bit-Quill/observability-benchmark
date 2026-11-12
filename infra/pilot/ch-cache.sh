#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# E5 (ClickHouse side): which caches exist and can be dropped in this release, query-cache defaults and tiers,
# repeated-execution pattern, and an OS page-cache drop + server restart. Timings stay in local evidence.
set -uo pipefail
OUT="${1:-$HOME/work/evidence/e5}"; mkdir -p "$OUT"
CH=(clickhouse-client)
Q="SELECT toStartOfFiveMinutes(Timestamp) b, ServiceName, count(), countIf(StatusCode='Error'), avg(Duration) FROM obench.otel_spans WHERE SpanKind='Server' AND Timestamp >= '2026-01-07 00:00:00' AND Timestamp < '2026-01-08 00:00:00' GROUP BY b, ServiceName FORMAT Null"
"${CH[@]}" -q "SELECT name, value, default, changed, tier FROM system.settings WHERE name ILIKE '%cache%' ORDER BY name FORMAT TSVWithNames" > "$OUT/ch-cache-settings.tsv"
"${CH[@]}" -q "SELECT metric, value FROM system.asynchronous_metrics WHERE metric ILIKE '%cache%' ORDER BY metric FORMAT TSV" > "$OUT/ch-cache-metrics-before.tsv"
: > "$OUT/ch-system-drop.tsv"
for c in "MARK CACHE" "UNCOMPRESSED CACHE" "QUERY CACHE" "QUERY CONDITION CACHE" "FILESYSTEM CACHE" "PAGE CACHE" \
         "MMAP CACHE" "COMPILED EXPRESSION CACHE" "INDEX MARK CACHE" "INDEX UNCOMPRESSED CACHE" "PRIMARY INDEX CACHE" \
         "SKIPPING INDEX CACHE" "VECTOR SIMILARITY INDEX CACHE" "TEXT INDEX DICTIONARY CACHE" "TEXT INDEX HEADER CACHE" \
         "TEXT INDEX POSTINGS CACHE" "PARQUET METADATA CACHE" "ICEBERG METADATA CACHE" "FORMAT SCHEMA CACHE" "DNS CACHE" \
         "CONNECTIONS CACHE" "S3 CLIENT CACHE"; do
  err=$("${CH[@]}" -q "SYSTEM DROP $c" 2>&1 | head -1)
  printf '%s\t%s\n' "$c" "${err:-OK}" >> "$OUT/ch-system-drop.tsv"
done
cat "$OUT/ch-system-drop.tsv"
run() {  # label n
  for i in $(seq 1 "$2"); do
    s=$(date +%s.%N); "${CH[@]}" -q "$Q" >/dev/null; e=$(date +%s.%N)
    awk -v l="$1" -v i="$i" -v a="$s" -v b="$e" 'BEGIN{printf "%s\t%d\t%.4f\n", l, i, b-a}'
  done
}
{
  run warm 6
  for c in "MARK CACHE" "UNCOMPRESSED CACHE" "QUERY CACHE" "QUERY CONDITION CACHE" "MMAP CACHE" "PRIMARY INDEX CACHE" "SKIPPING INDEX CACHE"; do "${CH[@]}" -q "SYSTEM DROP $c" >/dev/null 2>&1; done
  run after-system-drop 3
  sync; echo 3 | sudo tee /proc/sys/vm/drop_caches >/dev/null; sudo systemctl restart clickhouse-server
  for i in $(seq 1 30); do "${CH[@]}" -q "SELECT 1" >/dev/null 2>&1 && break; sleep 1; done
  run after-dropcaches-restart 3
} > "$OUT/ch-repeat.tsv"
"${CH[@]}" -q "SELECT event_time, query_duration_ms, read_rows, read_bytes, ProfileEvents['OSReadBytes'] os_read, ProfileEvents['OSReadChars'] os_chars, ProfileEvents['QueryConditionCacheHits'] qcc_hits, ProfileEvents['MarkCacheHits'] mark_hits, ProfileEvents['MarkCacheMisses'] mark_miss FROM system.query_log WHERE type='QueryFinish' AND query LIKE 'SELECT toStartOfFiveMinutes(Timestamp) b%' ORDER BY event_time FORMAT TSVWithNames" > "$OUT/ch-repeat-querylog.tsv" 2>&1
echo EXIT=0

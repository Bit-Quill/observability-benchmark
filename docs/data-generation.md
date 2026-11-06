# Data generation

All benchmark data is generated, so both engines load identical, reproducible bytes with known selectivity at every
tier. Generator: `obgen` (prototype on branch `pilot/v1`, `generator/`). This document is the specification the
generator and both loaders implement.

## 1. Pipeline

```mermaid
flowchart LR
  demo["OpenTelemetry Demo 3.1.0<br/>+ Locust, fixed users"] --> col["Collector file exporter<br/>OTLP JSON (logs, traces)"]
  col --> seed[("seed/ (kept as captured)")]
  seed --> model["obgen model<br/>body templates, trace shapes,<br/>rates, attribute value sets"]
  model --> gen["obgen generate<br/>seed + tier + incidents"]
  gen --> pq[("Parquet zstd, fixed rows/file<br/>manifest.json SHA-256, pools.json")]
  pq --> los["OS loader: Parquet to NDJSON _bulk"]
  pq --> lch["CH loader: INSERT FORMAT Parquet"]
```

## 2. Seed capture `[PILOT E6]`

| Item | Proposal |
|---|---|
| Source | OpenTelemetry Demo (Astronomy Shop) release 3.1.0, Apache-2.0, `docker compose`, unmodified except the collector config overlay below |
| Host | 1 x `r7g.4xlarge` arm64, Ubuntu 24.04 (x86 `r7i.4xlarge` only if a demo image has no arm64 build) |
| Load | the demo's Locust load generator, headless, 2 runs: 50 users and 200 users, spawn rate 10/s, 10 min each after a 2 min warm-up |
| Capture | collector overlay adds a `file` exporter (`format: json`, rotation by size, gzip) to the `logs` and `traces` pipelines; metrics not captured |
| Recorded | events/s per signal, services, severity mix, distinct body templates, attribute keys and cardinalities, span names, trace shapes (depth, fan-out, spans/trace), bytes per event, host CPU/memory |
| Kept | `seed/<capture-id>/` in S3 with its own manifest (file SHA-256, demo version, image digests, Locust parameters, collector config) |

The seed is used only to learn shapes and value sets. Its own IDs, timestamps and hostnames never reach the benchmark
dataset (they are remapped).

## 3. Amplifier `obgen`

| Step | Rule |
|---|---|
| Model | body templates (numbers, UUIDs, hex ids replaced by typed placeholders), per-service severity mix, trace shapes (tree of service/span name/kind with per-node duration distribution), logs per span, background logs without trace context, attribute value sets |
| Time | fixed synthetic window ending `2026-01-08T00:00:00Z` (7 days for M/L); diurnal curve (night = 1/3 of peak), weekend days at 70%; timestamps at **millisecond** precision on both signals, durations in nanoseconds |
| Topology | services from the seed (about 20); pods per service 3-30 and hosts 60-200 by tier; namespaces 4; one region; `service.version` per service with one scripted rollout |
| IDs | trace/span ids = keyed hash (HMAC-SHA256 with the dataset seed) of (signal, tier, sequence) truncated to 16/8 bytes hex; root spans have `parent_span_id = ''` |
| row_id | canonical sequence number in time order; logs from 0, spans from 2^62 (unique across signals) |
| Planted text | term, phrase, LIKE-fragment and regex pools inserted into body templates at fixed rates (selectivity classes 0.01%, 0.1%, 1%); planted tokens are lowercase `[a-z0-9]+` and never appear in other case |
| Incidents | scripted and listed in `incidents.json` (below), so persona queries have meaningful selectivity and "something to find" |
| Pools | `pools.json`: the literal pools of `queries/catalog/params.yaml` with each element's measured row count, derived deterministically from the generated data |

### 3.1 Scripted incidents (tier M; times relative to the window end)

| ID | What | When | Visible in |
|---|---|---|---|
| I1 | error burst: `payment` ERROR logs x20, error spans | day -1, 13:05-13:30 | S1, S2, S7, A2 |
| I2 | latency spike: `checkout` server spans p99 x8 | day -2, 10:00-10:40 | A1, A4, A9, L10 |
| I3 | bad release: `cart` version `2.3.1-bad`, 5% error spans, rolled back after 6 h | day -3, 09:00-15:00 | A6, S8 |
| I4 | crash loop: one `recommendation` pod silent 10 min, then 5x log rate | day -1, 03:00-03:30 | S10, S11, L9 |
| I5 | noisy debug logging from `ad` | day -4, 2 h | L1, L4 |

## 4. Schema and field mapping

One logical schema, two physical layouts with the same values. The OS-OPT field names in the catalog follow a naming
profile; the harness renders names from `schemas/naming/<profile>.yaml`, so switching profiles is a mechanical
substitution, checked by TC-VAL-01.

| Profile | Use | Logs index | Spans index | Example names |
|---|---|---|---|---|
| `aws-template` | **headline T0**: the AWS OTel logs/traces templates for the Optimized engine | `logs-otel-v1-*` | `otel-v1-apm-span-*` | filled from the templates `[PILOT E2]` |
| `dp-dotted` | as written in the catalog today (OpenSearch playground style) | `logs-otel-v1-*` | `otel-v1-apm-span-*` | `resource.attributes.service.name`, `severityNumber`, `serviceName`, `durationInNanos` |
| `dp-strict` | Data Prepper `@`-escaped attribute keys | `logs-otel-v1-*` | `otel-v1-apm-span-*` | `resource.attributes.service@name`, `span.attributes.http@route` |

If a template maps attributes as `flat_object` and grouping on a sub-field is not supported `[PILOT E2]`, the five
attributes the catalog groups on (`service.name`, `service.version`, `k8s.pod.name`, `http.route`, `session.id`) are
added as explicit `keyword` fields, and the change is logged as a T0 deviation.

### 4.1 Logs

| Logical | Parquet | OS-OPT (`dp-dotted`) | ClickHouse (`otel_logs`, OTel exporter layout) |
|---|---|---|---|
| row_id | uint64 | `row_id` long | `row_id UInt64` (added column) |
| timestamp | timestamp(ms, UTC) | `@timestamp` date | `Timestamp DateTime64(9)`, `TimestampTime DateTime DEFAULT toDateTime(Timestamp)` |
| trace_id / span_id | string hex | `traceId`, `spanId` keyword | `TraceId String`, `SpanId String` |
| trace_flags | uint8 | `flags` integer | `TraceFlags UInt8` |
| severity_text / number | string / uint8 | `severityText` keyword, `severityNumber` integer | `SeverityText LowCardinality(String)`, `SeverityNumber UInt8` |
| service name | string | `resource.attributes.service.name` keyword | `ServiceName LowCardinality(String)` |
| body | string | `body` text (template type) | `Body String`, `tokenbf_v1` skip index (exporter default) |
| resource attributes | map<string,string> | `resource.attributes.*` | `ResourceAttributes Map(LowCardinality(String), String)` |
| log attributes | map<string,string> | `attributes.*` | `LogAttributes Map(LowCardinality(String), String)` |
| scope | string | `instrumentationScope.name`, `.version` | `ScopeName`, `ScopeVersion` |

### 4.2 Spans

| Logical | Parquet | OS-OPT (`dp-dotted`) | ClickHouse (`otel_traces`) |
|---|---|---|---|
| row_id | uint64 | `row_id` | `row_id UInt64` |
| start / end | timestamp(ms) | `startTime`, `endTime` date | `Timestamp DateTime64(9)` (start) |
| duration | uint64 ns | `durationInNanos` long | `Duration UInt64` |
| ids | hex strings | `traceId`, `spanId`, `parentSpanId` keyword | `TraceId`, `SpanId`, `ParentSpanId` (bloom filter on `TraceId`) |
| name / kind | string | `name`, `kind` keyword | `SpanName`, `SpanKind` LowCardinality |
| service | string | `serviceName` keyword | `ServiceName` LowCardinality |
| status | string / string | `status.code`, `status.message` | `StatusCode`, `StatusMessage` |
| resource / span attributes | maps | `resource.attributes.*`, `attributes.*` | `ResourceAttributes`, `SpanAttributes` maps |
| events, links | not generated in v1 | | (exporter `Events.*`, `Links.*` columns left empty) |

### 4.3 Value conventions (identical on both engines)

`SpanKind` values `Server`, `Client`, `Internal`, `Producer`, `Consumer`; status `Ok`, `Error`, `Unset`; root span
`parent_span_id = ''`; logs without trace context have `trace_id = ''`; severity numbers per the OTel log data model
(ERROR = 17-20, WARN = 13-16). Using one value set avoids a translation table in the answer check.

## 5. Tiers and volumes

| Tier | Logs | Spans | Window | Pods / hosts | Parquet size (estimate) | Use |
|---|---|---|---|---|---|---|
| XS | 100k | 100k | 1 h | 3-5 / 10 | < 10 MB | tests, `samples/xs/` |
| S | ~10M | ~10M | 24 h | 3-10 / 30 | ~1.5 GB | pilot, smoke, T1 tuning |
| **M** | **1.0B** | **1.0B** | 7 d | 3-30 / 120 | ~150 GB `[PILOT E6]` | headline |
| L | 10B | 5B | 7 d | 3-30 / 200 | ~1.2 TB | optional scale step |

Bytes-per-row figures are estimates (80 bytes/row compressed Parquet, a typical zstd size for OTel log rows of
this width) until E6 measures them.

## 6. Determinism and verification

| Property | How |
|---|---|
| Same bytes for the same seed, any worker count | the work unit is (signal, minute); each unit's RNG is seeded by HMAC(seed, signal, minute); units are written in canonical order with a fixed rows-per-file split; pinned `pyarrow` version, fixed writer options (zstd level 3, row group 1M rows, fixed `created_by`) |
| Test | `generator/tests/`: tier XS generated with 1 and 4 workers gives identical SHA-256 per file `[PILOT E6]` |
| Manifest | `manifest.json`: generator version and git commit, seed, tier, parameters, incidents, per file: name, rows, row_id range, SHA-256, size; per signal totals and checksums |
| Engine identity check (G-03) | per index/table: `count`, `min(row_id)`, `max(row_id)`, `sum(row_id % 1000003)`, `sum(row_id % 999983)`, `sum(row_id % 65537)`; content: `sum(severityNumber)` (logs), `sum(durationInNanos % 1000003)` (spans), per-service counts. Each sum stays below 2^53, so a double-precision aggregator cannot round it `[PILOT E3]` |

## 7. Ingest paths (both from the same Parquet files)

| | OS-OPT | CH |
|---|---|---|
| Format | NDJSON `_bulk` built on the client from Parquet (conversion time counted against the client saturation gate) | `INSERT INTO otel_logs FORMAT Parquet` over HTTPS, one file slice per request |
| Request size | ~10 MB per bulk (AWS guidance for OR instances) `[PILOT E3]` | ~100k-1M rows per insert `[PILOT E7]` |
| Document ids | auto-generated (append-only); `row_id` is a field | n/a |
| Concurrency | per-system pilot sweep (rule in test plan TC-ING-01) | same rule |
| Backpressure | 429 and breaker responses retried with exponential backoff, counted and reported | retried inserts use a new `query_id` (a retry that reuses the `query_id` of a still-running insert is refused) and are counted |
| Done when | count equals manifest after refresh | count equals manifest; `system.merges` empty for "settled" |

## 8. Storage of dumps

```
s3://<bucket>/datasets/obgen-<version>/
  seed/<capture-id>/{logs,traces}/*.json.gz + seed-manifest.json
  <tier>/<seed>/logs/part-000000.parquet ...
  <tier>/<seed>/spans/part-000000.parquet ...
  <tier>/<seed>/{manifest.json, pools.json, incidents.json}
```

The bucket is private, SSE-S3 or SSE-KMS, versioning on, tagged `Project=obench`. The generator and seed manifests make
the dataset reproducible without the bucket: `obgen generate --tier M --seed 20261106` rebuilds identical files.

## 9. Time and cost to generate (estimates)

| Tier | Rows | Estimate | Host | $ | Method |
|---|---|---|---|---|---|
| S | 20M | < 5 min | client host | < $0.2 | assumed 50-150k rows/s/core, Python + pyarrow |
| M | 2B | 30-60 min | 1 x `c7g.8xlarge` | ~$1-2 | same, 32 cores |
| L | 15B | 4-8 h | 1 x `c7g.16xlarge` | ~$10-20 | same |

`[PILOT E6]` replaces these with measured rows/s/core.

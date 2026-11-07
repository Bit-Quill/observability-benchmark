# Data generation

All benchmark data is generated, so both engines load identical, reproducible bytes with known selectivity at every
tier. Generator: `obgen` ([generator/README.md](../generator/README.md), prototype v0.1.0 used in the pilot). This
document is the specification the generator and both loaders implement; section 3.1 describes what is built and
validated, section 3.2 what is added before tier M.

## 1. Pipeline

```mermaid
flowchart LR
  demo["OpenTelemetry Demo 3.1.0<br/>+ Locust, fixed users"] --> col["Collector file exporter<br/>OTLP JSON (logs, traces)"]
  col --> seed[("capture (kept as captured)")]
  seed --> norm["obgen seed<br/>normalised seed tables"]
  norm --> gen["obgen generate<br/>seed tables + tier + seed integer"]
  gen --> pq[("Parquet zstd, fixed rows/file<br/>manifest.json SHA-256 + checksums")]
  pq --> los["OS loader: Parquet to NDJSON _bulk"]
  pq --> lch["CH loader: INSERT FORMAT Parquet"]
```

## 2. Seed capture (pilot E6)

| Item | As run in the pilot |
|---|---|
| Source | OpenTelemetry Demo (Astronomy Shop) release 3.1.0, Apache-2.0, `docker compose -f compose.yaml -f compose.full.yaml` plus `infra/pilot/demo/compose.capture.yaml`; arm64 images exist for all 22 containers |
| Host | 1 x `r7g.4xlarge` arm64, Ubuntu 24.04 |
| Changes to upstream | collector memory limit 4 GiB and load generator 6 GiB (upstream 400 MB / 1500 MB) so the capture is not throttled; the collector overlay adds `file` exporters (OTLP JSON) for traces, logs and metrics (metrics unused) |
| Load | the demo's Locust load generator, headless, HTTP:browser user weight 9:1; captures at 50 and 200 users, 10 min each (`infra/pilot/demo-capture.sh`) |
| Seed used | the 200-user capture (`u200`); its seed tables are in `s3://<bucket>/seed/u200/`, and their SHA-256s are in every manifest (`seed_sha256`) |

What the captures contain:

| Property | 50 users | 200 users |
|---|---|---|
| spans / logs captured | 394,197 / 121,018 | 591,522 / 196,855 |
| services emitting spans / logs | 19 / 17 | 19 / 17 |
| distinct (service, span name) | 133 | 135 |
| log body templates (numbers and ids masked) | 2,583 | 3,131 |
| span status Unset / Ok / Error | 390,264 / 3,516 / 417 | 584,646 / 5,329 / 1,547 |
| traces / complete traces kept | 71,102 / 61,609 | 91,479 / 77,094 |
| spans per trace median / p99 / max | 3 / 27 / 169 | 3 / 73 / 169 |
| max trace depth | 16 | 16 |
| attribute keys span / log / resource | 150 / 87 / 50 | 152 / 87 / 50 |
| OTLP JSON bytes per span / log | 1,021 / 1,027 | 948 / 874 |

Two properties of the seed shape the plan:

- **Severity** is inconsistent across the demo's SDKs: `severity_text` is `INFO`, `info`, `Information`, `ERROR`,
  `error` or empty (severity number 0) for about 27-38% of logs. Queries filter and group on `severity_number`.
- **Errors are rare** (0.1-0.3% of spans), so the scripted incidents provide the error and latency signal for S1, S2,
  S7, A1, A6 and S8.

The seed is used only to learn shapes and value sets. Its own IDs, timestamps and hostnames never reach the benchmark
dataset (they are remapped).

## 3. Amplifier `obgen`

### 3.1 As built and validated in the pilot

Full description: [generator/README.md](../generator/README.md).

| Step | Rule |
|---|---|
| Seed normalisation (`obgen seed`) | parse the capture, drop the first 120 s and last 30 s, keep complete traces only (exactly one root span); write `seed_spans.parquet` (one row per span, grouped by trace = unit, offsets relative to the trace start), `seed_logs.parquet` (linked to a unit and span, or standalone), `seed_resources.json`, `seed_meta.json`, `seed_stats.json` |
| Trace instances | instance `i` picks seed unit `khash(k_unit, i) mod units` and a start time from the inverse CDF of a diurnal curve (peak 15:00 UTC, trough 03:00 UTC, +-50%) over the fixed 7-day window ending `2026-01-08T00:00:00Z`; it emits every span of the unit and every log linked to it |
| IDs | keyed hashes: `trace_id = hex(khash(k_hi, i) ‖ khash(k_lo, i))`, `span_id = hex(khash(k_span, i, local))`; parent links resolve inside the instance; keys BLAKE2b-derived from the seed integer, SplitMix64 mixer; root spans have `parent_span_id = ''` |
| Resources | per service, `replicas` pods over `nodes` hosts (`k8s.pod.name`, `host.name`, `service.version`); seed attribute keys that look like identifiers (distinct/occurrences > 0.3) get per-instance values; `session_id` (4 traces per session) and `user_id` (log-uniform draw from `users`) are promoted columns |
| Logs | three streams: logs of kept traces; logs of sampled-out traces (same per-trace structure, fresh trace ids, no span rows); standalone seed logs at their seed share |
| Incidents | INC1 `payment` error burst (E-50 min to E-35 min, 40% of payment spans fail, logs become `ERROR` with a fixed message); INC2 `product-catalog` latency x6 (E-3 h to E-2.5 h); INC3 bad `cart` release `3.1.0-r2` (E-30 h to E-26 h, 8% errors); listed in each manifest |
| Row identity | `row_id` is the global row position per signal; files hold `rows_per_file` rows and are built from the fixed-size instance chunks that overlap them, each chunk a pure function of its index, so the bytes do not depend on the worker count |
| Output | Parquet, zstd level 3, `manifest.json` with per-file rows, `row_id` range, size and SHA-256, the generator and `pyarrow` versions, the seed SHA-256s, the incidents and per-signal checksums (section 6) |

### 3.2 To build before tier M

| Item | Why | Rule |
|---|---|---|
| Planted text pools | the prototype reuses seed bodies verbatim, so full-text selectivity follows the demo's vocabulary (about 3,100 templates); S3, S4, S12, L6 and L7 need terms with known selectivity | term, phrase, LIKE-fragment and regex pools inserted into body templates at fixed rates (selectivity classes 0.01%, 0.1%, 1%); planted tokens are `[a-z0-9]+`, absent from the seed vocabulary, delimited by spaces or punctuation both tokenizers split on |
| `pools.json` | the catalog's literal pools (`queries/catalog/params.yaml`) | derived deterministically from the generated data, each element with its measured row count; trace ids with 5-50 logs and 5-200 spans in the window; reserved first-run elements |
| Incident set for M | queries need something to find in the 1 h-24 h windows the rotation visits | the three pilot incidents plus a crash-looping pod (one `recommendation` pod silent 10 min, then 5x log rate) and a noisy debug logger, placed at offsets the window rotation reaches |
| Ancestor latency | INC2 stretches the affected spans only | parents of a stretched span are stretched by the same absolute amount, so trace durations stay consistent |
| Log body formats | the seed's bodies are the demo SDKs' plain messages; suite Q parses key=value access lines and two JSON styles at query time (QA2, QA10, QA11, QB3, QB7-QB11) | each log gets one format by its service and stream: **access** (the proxy and frontend request logs, about 35%): `logtype=ws:access http_status=<code> method=<m> uri="<path?query>" bytes=<n> duration_ms=<n> user_agent="<ua>" true_client_ip=<ip> request_id=<hex>`, rendered from the seed's request spans (method, route, status, duration) with the Locust user agents; **json-level** (about 20%, Go and Node services): `{"level":"<LEVEL>","ts":"<iso>","msg":"<seed message>","trace_id":"<id>"}`; **json-LOG_LEVEL** (about 10%, one Java and one Python service): `{"LOG_LEVEL":"<LEVEL>","message":"<seed message>","logger":"<name>"}`; **plain** (the rest): the seed message with planted tokens. Shares are per tier parameters, recorded in the manifest |
| Suite Q attributes | the suite Q mapping has `attributes.cluster.region`, `attributes.logtype`, `attributes.http_status` and `resource.attributes.k8s.namespace.name` | each pod belongs to one k8s cluster in one region (5 regions: `us-east-1` 30%, `us-east-2` 20%, `us-west-2` 25%, `eu-west-1` 15%, `ap-southeast-2` 10%); `logtype` is `access` for access lines and `app`, `audit` or `system` otherwise; `http_status` is set only on access logs and equals the code in the body (about 15 values, including `0` for aborted requests at 0.2%); 8 namespaces |
| Pod churn | the suite's pod name is high-cardinality: distinct pods grow with the window and the volume | pods live for a drawn lifetime (median 8 h, log-normal) and are replaced by a pod with a new name suffix; a crash-looping pod gets a new name on each restart; replicas per service scale with the tier (section 5). Pod log rates are skewed so that some pods pass 1,000 logs per 15 minutes (QB14) |
| Log timestamps | the suite Q mapping stores `@timestamp` as `date` (milliseconds); an inclusive window end must select the same rows on every store | log `timestamp` and `observed_timestamp` are whole milliseconds; spans keep nanoseconds (D-29) |
| Row order | unsorted layouts prune time filters only if rows arrive in time order | rows within a file and files within a signal are in ascending time order (D-42) |

Each addition keeps the determinism property of section 6 and is covered by the tests in `generator/tests/`.

### 3.3 Invariants checked on the generated data (gate G-17)

| Id | Invariant | Why |
|---|---|---|
| I-1 | every access body contains exactly one `logtype=ws:access`, `http_status=`, `uri="`, `user_agent="` and `true_client_ip=` field, in that order, and its status equals `http_status` | QB9 and QB10 parse them with `rex`; QA10 reads the attribute |
| I-2 | the tokens `logtype` and `ws:access` are adjacent only in the literal `logtype=ws:access` | QA2, QB3, QB10: phrase match and substring agree |
| I-3 | the tokens `level` and `error` are adjacent only in the literal `"level":"ERROR"` | QA11: phrase match and substring agree |
| I-4 | every body contains at least one `[A-Za-z0-9_]` character; JSON bodies never carry an empty `LOG_LEVEL` | QB7, QB8, QB11: no null or empty extraction outside the documented null group |
| I-5 | bodies are ASCII | QB6 and QB13 compare bodies byte by byte |
| I-6 | the substring `error` (any case) appears in a known share of bodies per service, recorded in `pools.json` | QB15 selectivity |

The generator tests assert I-1 to I-6 on tier XS; G-17 re-checks them on every load with exact ClickHouse queries and
the matching OS-OPT counts.

## 4. Schema and field mapping

One logical schema, two physical layouts with the same values. The canonical Parquet column names are the OS-OPT field
names (`obench` naming, D-15); ClickHouse uses the OTel collector exporter column names. The AWS OTel templates
(dotted names, `@timestamp`, `start_time`) are kept in `schemas/opensearch/otel-*-template.json` for the per-run
template re-test (G-15) and are not used for the measured indices. The attributes the catalog groups or filters on are
promoted columns, so no query groups on a `flat_object` sub-field.

### 4.1 Logs (`schemas/opensearch/obench-logs-index.json`, `schemas/clickhouse/otel_logs.sql`)

| Parquet / OS-OPT field | Parquet type | OS-OPT mapping | ClickHouse column |
|---|---|---|---|
| `row_id` | uint64 | `long` | `RowId UInt64` |
| `timestamp`, `observed_timestamp` | timestamp(ns, UTC) | `date_nanos` | `Timestamp`, `ObservedTimestamp DateTime64(9, 'UTC')` |
| `trace_id`, `span_id` | string (hex) | `keyword` (bloom filter on `trace_id`) | `TraceId`, `SpanId String` (bloom filter on `TraceId`) |
| `trace_flags` | uint8 | `integer` | `TraceFlags UInt8` |
| `severity_text`, `severity_number` | string, uint8 | `keyword` (`low_cardinality`), `integer` | `SeverityText LowCardinality(String)`, `SeverityNumber UInt8` |
| `service_name`, `service_version`, `host_name`, `k8s_namespace_name` | string | `keyword` (`low_cardinality`) | `LowCardinality(String)` columns |
| `k8s_pod_name`, `session_id`, `user_id` | string | `keyword` | `K8sPodName LowCardinality(String)`, `SessionId`, `UserId String` |
| `cluster_region`, `logtype`, `http_status` | string | `keyword` (`low_cardinality`) | `ClusterRegion`, `LogType`, `HttpStatus LowCardinality(String)` |
| `body` | string | `text` (stored) | `Body String`, `tokenbf_v1` skip index |
| `scope_name`, `scope_version` | string | `keyword` | `ScopeName String`, `ScopeVersion LowCardinality(String)` |
| `resource_attributes`, `log_attributes` | map<string,string> | `flat_object` | `Map(LowCardinality(String), String)` |

### 4.2 Spans (`schemas/opensearch/obench-spans-index.json`, `schemas/clickhouse/otel_spans.sql`)

| Parquet / OS-OPT field | Parquet type | OS-OPT mapping | ClickHouse column |
|---|---|---|---|
| `row_id` | uint64 | `long` | `RowId UInt64` |
| `timestamp` (span start) | timestamp(ns, UTC) | `date_nanos` | `Timestamp DateTime64(9, 'UTC')` |
| `duration_ns` | int64 | `long` | `Duration Int64` (minmax skip index) |
| `trace_id`, `span_id`, `parent_span_id`, `trace_state` | string | `keyword` (bloom filter on `trace_id`) | `String` columns (bloom filter on `TraceId`) |
| `span_name`, `span_kind` | string | `keyword`, `keyword` (`low_cardinality`) | `SpanName`, `SpanKind LowCardinality(String)` |
| `service_name`, `service_version`, `host_name` | string | `keyword` (`low_cardinality`) | `LowCardinality(String)` columns |
| `k8s_pod_name`, `session_id`, `user_id`, `http_route` | string | `keyword` | `K8sPodName`, `HttpRoute` LowCardinality, `SessionId`, `UserId String` |
| `http_status_code` | int32 | `integer` | `HttpStatusCode Nullable(Int32)` |
| `status_code`, `status_message` | string | `keyword` (`low_cardinality`), `keyword` | `StatusCode LowCardinality(String)`, `StatusMessage String` |
| `resource_attributes`, `span_attributes` | map<string,string> | `flat_object` | `Map(LowCardinality(String), String)` |
| `events` | list<struct<time, name, attributes>> | `nested` | `Events Array(Tuple(time DateTime64(9), name String, attributes Map(String, String)))` |
| links | not generated | | |

Mapping facts from the pilot (E2) that the schema follows: numeric, date and boolean fields stay `index: false`
(`index: true` on `long` is refused on the columnar path); `keyword` fields keep doc values (`doc_values: false` is
refused); sort fields must have doc values (a `text` sort field is refused); `geo_point` is refused; compression and
encoding settings may only name fields present in the mapping. `low_cardinality` keywords are stored as `index: false`
and therefore cannot be filtered by the PPL `search` command; queries use `where`.

### 4.3 Value conventions (identical on both engines)

`span_kind` values `Server`, `Client`, `Internal`, `Producer`, `Consumer`; status `Ok`, `Error`, `Unset`; root span
`parent_span_id = ''`; logs without trace context have `trace_id = ''`; severity numbers per the OTel log data model
(WARN = 13-16, ERROR = 17-20, 0 = unset); `http_route` is null on spans without a route. Using one value set avoids a
translation table in the answer check.

### 4.4 Suite Q projection of the logs (`schemas/opensearch/obench-qlogs-index.json`)

The OS-OPT loader writes every log row a second time into the suite Q index, with the field names of that suite's
mapping. Values are the same; nothing is derived or dropped beyond the columns the mapping does not have. ClickHouse
serves suite Q from `otel_logs`, which already holds every column below.

| Suite Q field | Type | Canonical Parquet column | ClickHouse column |
|---|---|---|---|
| `@timestamp` | `date` | `timestamp` (whole milliseconds) | `Timestamp` |
| `severityText`, `severityNumber` | `keyword`, `integer` | `severity_text`, `severity_number` | `SeverityText`, `SeverityNumber` |
| `body` | `text` | `body` | `Body` |
| `resource.attributes.service.name` | `keyword` | `service_name` | `ServiceName` |
| `resource.attributes.k8s.namespace.name` | `keyword` | `k8s_namespace_name` | `K8sNamespaceName` |
| `resource.attributes.k8s.pod.name` | `keyword` | `k8s_pod_name` | `K8sPodName` |
| `attributes.cluster.region`, `attributes.logtype`, `attributes.http_status` | `keyword` | `cluster_region`, `logtype`, `http_status` | `ClusterRegion`, `LogType`, `HttpStatus` |
| `row_id` (added for the identity check) | `long` | `row_id` | `RowId` |

Cardinality targets of the suite's mapped fields, as its source states them, and how the generator meets them:

| Field | Source class | Tier M target |
|---|---|---|
| `severityText`, `severityNumber`, service, namespace, region, logtype, http_status | low | fixed sets: about 12 severity texts, 17 services, 8 namespaces, 5 regions, 4 log types, about 15 status codes |
| `resource.attributes.k8s.pod.name` | high | about 2,000-3,000 pods in a 15-minute window, about 15,000 over 7 days (pod churn, section 3.2) |
| `body`, `@timestamp` | high | bodies carry ids, paths, IPs and numbers; whole-millisecond timestamps |
| body `uri`, `user_agent`, `true_client_ip` | high | uri with product and session ids; about 3,000 user agents; client IPs from a pool that grows with the tier's users |
| body `level`, `LOG_LEVEL`, first word | low | 5 levels each; first words from the format prefixes and the seed vocabulary |

## 5. Tiers and volumes

| Tier | Logs | Spans | Window | Pods per service / hosts / users | Rows per file | Parquet size | Status |
|---|---|---|---|---|---|---|---|
| XS | 101,041 | 97,223 | 7 d | 4 / 8 / 5k | 100k | 11.9 MB | built (pilot); `samples/xs/manifest.json`, data in `s3://<bucket>/samples/XS/` |
| S | 9,998,395 | 9,981,445 | 7 d | 8 / 24 / 200k | 1M | 1.12 GB, 20 files | built (pilot); `samples/S.manifest.json`, data in `s3://<bucket>/samples/S/` |
| **M** | **~1.0B** | **~1.0B** | 7 d | 32 / 96 / 5M | 10M | ~110 GB (S scaled 100x) | headline; built once in P1 |
| L | 10B | 5B | 7 d | proposed: 32 / 200 / 20M | 10M | ~0.8 TB | optional scale step |

All tiers share the window end `2026-01-08T00:00:00Z`. Row counts differ slightly from the targets because traces are
emitted whole. The pods column gives replicas per service at any moment; with pod churn (section 3.2) the number of
distinct pod names over the window is several times larger. XS and S were built by the prototype and are rebuilt with
the section 3.2 additions in P1. Tier S has 1,530,652 trace instances; 3.2M of its logs are linked to kept spans, 6.1M belong to
sampled-out traces and 0.7M are standalone. The repro data set for the template sort failure (XS generated from the
50-user seed) is kept in `s3://<bucket>/samples/XS-sortbug-repro/` for G-15.

## 6. Determinism and verification

| Property | How |
|---|---|
| Same bytes for the same seed, any worker count | files are pure functions of their index (section 3.1); fixed writer options (zstd level 3, row groups of 262,144 rows, dictionary encoding, statistics); the manifest records the `obgen` and `pyarrow` versions, which byte identity also requires |
| Proven on the real seed (pilot E6) | identical SHA-256 for every file: tier XS with 1 vs 8 workers, a 2M-row slice with 4 vs 12 workers, tier S with 14 vs 3 workers |
| Tests | `generator/tests/test_determinism.py` (synthetic capture): 1 vs 4 workers give identical file hashes and checksums, a different seed gives different files, `row_id` ranges are contiguous and logs link to existing spans |
| Manifest | `manifest.json`: generator version, `pyarrow` version, seed integer, seed SHA-256s, tier parameters, window, incidents, per file: path, rows, `row_id` range, size, SHA-256; per signal row counts and checksums |
| Engine identity check (G-03) | per index/table: `count`, `sum(row_id % 1000003)`, `sum((row_id * 7919) % 1000003)`, and `sum(char_length(body))` (logs) or `sum(duration_ns % 1000003)` (spans). Each sum stays below 2^53, so a double-precision aggregator cannot round it. OS-OPT has no `_count` API; the check runs as PPL `eval` + `stats`. On tier S all four values matched the manifest on both engines (pilot E3) |

## 7. Ingest paths (both from the same Parquet files)

| | OS-OPT | CH |
|---|---|---|
| Format | NDJSON `_bulk` built on the client from Parquet (conversion time counted against the client saturation gate); logs are written twice, to `obench-logs` and in the suite Q projection to `obench-qlogs` (section 4.4), as two separate timed loads | `INSERT INTO otel_logs FORMAT Parquet` (pilot: `INSERT ... SELECT ... FROM input('<schema>') FORMAT Parquet` per file through `clickhouse-client`, then `OPTIMIZE TABLE ... FINAL`; the harness sends the same per-file insert over HTTPS and does not force a merge) |
| Request size | bulks up to 10 MB (AWS guidance for OR instances; pilot maximum 10,485,760 bytes) | one Parquet file (1M rows on S, 10M on M) per insert; the TC-ING-01 sweep may split files into row-group slices |
| Document ids | auto-generated (append-only); `row_id` is a field | n/a |
| Concurrency | per-system sweep in P1 (rule in test plan TC-ING-01); the pilot used one process per file | same rule |
| Backpressure | retried with exponential backoff on HTTP 429/5xx and on per-item 429, counted and reported (pilot: 0 retries and 0 item errors on tier S) | retried inserts use a new `query_id` (a retry that reuses the `query_id` of a still-running insert is refused) and are counted |
| Done when | identity check (section 6) equals the manifest after a refresh | identity check equals the manifest; `system.merges` empty for "settled" |

## 8. Storage of dumps

```
s3://<bucket>/
  seed/<capture-id>/  seed tables + capture manifest (demo version, image digests, Locust parameters, collector config)
  samples/XS/ samples/S/ samples/XS-sortbug-repro/   pilot tiers (Parquet + manifest.json)
  datasets/obgen-<version>/<tier>/<seed>/{logs,spans}/part-000000.parquet ...
  datasets/obgen-<version>/<tier>/<seed>/{manifest.json, pools.json}
```

The bucket is private, SSE-S3 or SSE-KMS, versioning on, tagged `Project=obench`. The generator and seed manifests make
the dataset reproducible without the bucket: `obgen generate --seed-dir <seed> --tier M --seed <n>` rebuilds identical
files.

## 9. Time and cost to generate

| Tier | Rows | Estimate | Host | $ | Basis |
|---|---|---|---|---|---|
| S | 20M | < 1 min | 16-vCPU host | < $0.1 | measured in the pilot: about 0.1M rows/s per worker (E6) |
| M | 2B | < 1 h incl. upload and checks | 1 x `c7g.8xlarge` | ~$1-2 | pilot rate per worker x 32 workers; file writing scales with workers |
| L | 15B | 2-4 h incl. upload | 1 x `c7g.16xlarge` | ~$10 | same |

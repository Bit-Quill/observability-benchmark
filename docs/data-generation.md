# Data generation

All benchmark data is generated, so both systems load the same reproducible bytes, with known selectivity, at every
tier. This document specifies how the data is built and checked; the generator `obgen` and both loaders implement it.
Labels such as tier, OS-OPT and G-xx are defined in the [glossary](glossary.md). The tier volumes and the row check
rule are summarised in the [test plan](test-plan.md#4-datasets-and-volumes); W2 data is described in
[workloads.md](workloads.md) section 6.

## 1. Pipeline

```mermaid
flowchart LR
  demo["OpenTelemetry Demo 3.1.0<br/>+ Locust, fixed users"] --> col["Collector file exporter<br/>OTLP JSON (logs, traces)"]
  col --> raw[("capture")]
  raw --> scr["obgen scrub-capture<br/>no capture-host identity"]
  scr --> seed[("scrubbed capture")]
  seed --> norm["obgen seed<br/>normalised seed tables"]
  norm --> gen["obgen generate<br/>seed tables + tier + seed integer"]
  gen --> pq[("Parquet zstd, fixed rows/file<br/>manifest.json SHA-256 + checksums")]
  pq --> chk["obgen check<br/>invariants, pools.json"]
  pq --> los["OS-OPT loader: Parquet to NDJSON _bulk"]
  pq --> lch["CH loader: INSERT FORMAT Parquet"]
```

The seed tables are committed in `generator/seed/`, so the capture is needed only to build a new seed.

## 2. Seed capture

| Item | Value |
|---|---|
| Source | OpenTelemetry Demo (Astronomy Shop) release 3.1.0, Apache-2.0: `docker compose -f compose.yaml -f compose.full.yaml` plus `infra/pilot/demo/compose.capture.yaml` |
| Host | one `r7g.4xlarge` (arm64, Ubuntu 24.04) |
| Changes to upstream | collector memory limit 4 GiB and load generator 6 GiB, so the capture is not throttled; the collector writes traces and logs with `file` exporters (OTLP JSON) |
| Load | the demo's Locust load generator, headless, 200 users, HTTP to browser user weight 9:1, 10 minutes (`infra/pilot/demo-capture.sh`) |
| Seed | `generator/seed/v4/u200/`: the published tiers' seed, with `seed_types.json`, the OpenTelemetry type of every attribute key. `generator/seed/v3/` holds the earlier seed of the same demo and load, and its 50-user capture `u50` builds the G-15 sample. Every manifest records the SHA-256 of its seed files (`seed_sha256`) |

The seed v4 tables (`seed_stats.json`):

| Property | Value |
|---|---|
| spans / log records | 584,892 / 194,688 |
| services emitting spans / logs | 19 / 17 |
| distinct span names | 135 |
| log body templates (numbers and ids masked) | 3,018 |
| span status Unset / Ok / Error | 573,539 / 5,178 / 6,175 |
| traces / complete traces kept | 90,980 / 77,743 |
| spans per trace: median / p99 / max | 3 / 73 / 169 |
| maximum trace depth | 16 |
| attribute keys: span / log / resource | 153 / 88 / 50 |

Two properties of the seed shape the queries:

- Severity text is inconsistent across the demo's SDKs (`INFO`, `info`, `Information`, `ERROR`, `error`), and about
  28% of log records have no severity (number 0). Queries filter and group on `severity_number`.
- Errors are rare (about 1% of spans), so the scripted incidents (section 3.2) give the error and latency signal.

The seed is used only to learn shapes and value sets. Its own ids, timestamps and host names never reach a dataset.

## 3. Amplifier `obgen`

`obgen` (`generator/`, version 0.3.0; [generator README](../generator/README.md)) turns the seed tables into a tier.

### 3.1 Base generation

| Step | Rule |
|---|---|
| Seed normalisation (`obgen seed`) | parse the capture, drop the first 120 s and the last 30 s, keep complete traces only (exactly one root span); write `seed_spans.parquet` (one row per span, grouped by trace, offsets relative to the trace start), `seed_logs.parquet` (each linked to a trace and span, or standalone), `seed_resources.json`, `seed_meta.json`, `seed_stats.json` |
| Trace instances | instance `i` picks seed trace `khash(k_unit, i) mod traces` and a start time from the inverse CDF of a diurnal curve (peak 15:00 UTC, trough 03:00 UTC, +-50%) over the 7 days ending `2026-01-08T00:00:00Z`; it emits every span of the trace and every log linked to it |
| Ids | keyed hashes: `trace_id = hex(khash(k_hi, i) ‖ khash(k_lo, i))`, `span_id = hex(khash(k_span, i, local))`; parent links resolve inside the instance; keys are derived with BLAKE2b from the seed integer, with a SplitMix64 mixer; a root span has `parent_span_id = ''` |
| Resources | per service, `replicas` pods over `nodes` hosts (`k8s.pod.name`, `host.name`, `service.version`); seed attribute keys that look like identifiers (distinct values / occurrences > 0.3) get a value per instance |
| Logs | three streams: logs of kept traces; logs of sampled-out traces (the same per-trace structure, new trace ids, no span rows); standalone seed logs at their seed share |
| Row order | rows are in ascending timestamp order within each file and across the files of a signal. The time axis is cut into fixed slices; a slice is a pure function of its bounds: it regenerates every trace instance whose rows can fall inside it, keeps those rows and sorts them by (timestamp, stream, instance, seed row, copy). A counting pass gives each row its global position `row_id`; file `f` holds rows `[f*R, (f+1)*R)`. The bytes do not depend on the worker count |
| Output | Parquet, zstd level 3, row groups of 262,144 rows, dictionary encoding, statistics; `manifest.json` (section 6) |

### 3.2 What the generator adds for the queries

| Item | Why | Rule |
|---|---|---|
| Planted text pools | seed bodies alone give the demo's vocabulary, with no term of known selectivity | term, phrase, LIKE-fragment and regex pools inserted into body templates at fixed rates (terms and phrases 0.01%, 0.1% and 1% of logs; fragments 0.1% and 1%). Planted tokens are `[a-z0-9]+` from non-hex consonants and digits, so they cannot occur inside ids, UUIDs or words; each is checked against the seed corpus |
| `pools.json` | the literal pools of `queries/catalog/params.yaml` | written by `obgen check` from the generated data, each element with its measured row count: trace ids with 5-50 logs and 5-200 spans in the window, reserved first-run elements, and pools valid for a time interval (pods with their life, services with errors in an interval, frontend routes), from the generator model (`obgen.windowed`); `severity_error_share` and `error_share` per service |
| Incidents | the queries need something to find in the 1-24 h windows the rotation visits | INC1 `payment` error burst (E-50 to E-35 min, 40% of payment spans fail, logs become `ERROR` with a fixed message); INC2 `product-catalog` latency x6 (E-3 h to E-2.5 h); INC3 bad `cart` release `3.1.0-r2` (E-30 h to E-26 h, 8% errors); INC4 a crash-looping `recommendation` pod (silent E-100 to E-90 min, then 5x its log rate with `ERROR` crash records and a new pod name every 2 minutes until E-70 min); INC5 a noisy debug logger (`currency`, E-8 h to E-6 h, 4 extra `DEBUG` records per record). E is the dataset end; each manifest lists the incidents |
| Ancestor latency | INC2 stretches the affected spans only | a parent of a stretched span is stretched by the largest delta among its descendants, so a parent never ends before its child |
| Log body formats | the OTel query set parses key=value access lines and two JSON styles | each log gets one format by its service: **access** (all `frontend-proxy` records and 30% of `frontend` records): `logtype=ws:access http_status=<code> method=<m> uri="<path?query>" bytes=<n> duration_ms=<n> user_agent="<ua>" true_client_ip=<ip> request_id=<hex>`, from the seed's request spans and the Locust user agents, 12.2% with a status from a fixed mix (2xx to 5xx and `0`); **json-level** (`product-catalog`, `checkout`, `payment`): `{"level":"<LEVEL>","ts":"<iso>","msg":"<message>","trace_id":"<id>"}`; **json-LOG_LEVEL** (`ad`, `recommendation`): `{"LOG_LEVEL":"<LEVEL>","message":"<message>","logger":"<name>"}`; **plain**: the seed message. Messages are made ASCII, control characters become spaces, and the token pairs reserved by I-2 and I-3 are rewritten |
| Kubernetes attributes | the OTel query set reads region, namespace, log type and status | each pod belongs to one cluster in one region (`us-east-1` 30%, `us-east-2` 20%, `us-west-2` 25%, `eu-west-1` 15%, `ap-southeast-2` 10% of pod slots); 8 namespaces, one per service group (`shop-edge`, `shop-catalog`, `shop-orders`, `shop-fulfillment`, `shop-payments`, `shop-messaging`, `shop-platform`, `shop-loadgen`); `logtype` is `access` for access lines and `app`, `audit` or `system` otherwise; `http_status` only on access lines, equal to the code in the body |
| Pod churn | pod names are high-cardinality in real fleets | a pod lives for a drawn lifetime (log-normal, median 8 h) and is replaced by a pod with a new name; a record goes to replica `floor(R*u^2)`, so replica 0 takes `1/sqrt(R)` of its service's records and some pods pass 1,000 logs in 15 minutes |
| Log timestamps | a date field in milliseconds must select the same rows as a nanosecond column at an inclusive window end | log `timestamp` and `observed_timestamp` are whole milliseconds; spans keep nanoseconds |

`generator/tests/` covers each rule on a synthetic capture.

### 3.3 Invariants checked on the generated data (gate G-17)

`obgen check --dir <dataset> --seed-dir <seed>` reads every file again and checks the manifest (SHA-256, sizes, row
counts, contiguous `row_id`, the checksums of section 6), time order across all files, whole-millisecond log
timestamps, the invariants below, and that each planted term, phrase and fragment matches exactly as many rows as it
was planted in. It then writes `pools.json` (with `reserved.first_run` and `reserved.cold` elements kept apart from
the rotation lists) and `check.json`. The exit status is 0 only if every check passes.

| Id | Invariant | Why |
|---|---|---|
| I-1 | every access body holds exactly one `logtype=ws:access`, `http_status=`, `uri="`, `user_agent="` and `true_client_ip=` field, in that order, and its status equals `http_status` | `Q35` parses them with `rex` |
| I-2 | the tokens `logtype` and `ws:access` are adjacent only in the literal `logtype=ws:access` | phrase match and substring agree |
| I-3 | the tokens `level` and `error` are adjacent only in the literal `"level":"ERROR"` | `Q25`: the PPL `LIKE` on `LOWER(body)` and the ClickHouse substring test count the same rows |
| I-4 | every body holds at least one `[A-Za-z0-9_]` character; JSON bodies never carry an empty `LOG_LEVEL` | `Q33`, `Q34`, `Q36`: no empty extraction outside the documented null group |
| I-5 | bodies are ASCII | byte comparison of bodies |
| I-6 | the substring `error` (any case) appears in a known share of bodies per service, recorded in `pools.json` | known selectivity of `Q30` |
| I-7 | no capture identity (section 3.5) in resource, log and span attributes, span events, bodies or status messages | test data describes the generated fleet only |

The generator tests assert I-1 to I-6 on tier XS. G-17 checks them again on every load, with exact ClickHouse queries
and the matching OS-OPT counts, and I-7 with the RE2 form of the section 3.5 rules on the ClickHouse tables.

### 3.4 Measured on the published tiers (seed 42)

From `samples/v5/<tier>.manifest.json` and `check.json`:

| Property | XS | S | M |
|---|---|---|---|
| log records / spans | 10,006,642 / 9,975,987 | 100,116,080 / 99,969,540 | 1,001,747,257 / 999,936,151 |
| trace instances with spans / sampled-out | 1,539,545 / 2,901,238 | 15,395,447 / 29,012,377 | 153,954,462 / 290,123,772 |
| format share access / json-level / json-LOG_LEVEL / plain | 34.9 / 19.2 / 4.5 / 41.4% | 34.9 / 19.2 / 4.5 / 41.4% | 34.8 / 19.2 / 4.5 / 41.4% |
| distinct pod names / pods per 15 min (median) | 2,489 / 138 | 5,027 / 279 | 10,142 / 558 |
| pod-windows with more than 1,000 logs in 15 min | 1,164 | 29,312 | 152,857 |
| invariant violations, out-of-order rows, non-millisecond timestamps | 0 | 0 | 0 |
| planted pattern counts equal to planted rows | all | all | all |

### 3.5 Capture-host identity

The capture runs the demo on one cloud host, so some attributes and bodies describe that host: its account,
instance, host name, containers, kernel build and container network. None of it may reach the seed tables or anything
built from them. `obgen scrub-capture` writes a copy of the capture with every OTLP key-value pair, body, array item
and status message passed through one deterministic scrubber (`generator/obgen/scrub.py`). `obgen seed` passes every
string through the same scrubber again (it is idempotent). Host-side files of the capture (process lists, container
statistics, collector logs) are not copied.

| Key (any attribute map) | Replacement |
|---|---|
| `cloud.account.id` | `000000000000` |
| `host.id` | `i-00000000000000000` |
| `host.name` | `capture-host` |
| `host.image.id` | `ami-00000000000000000` |
| `os.description` | `Linux` |
| `container.id` | 64 zeros |
| `k8s.node.name` | `capture-node` |
| `k8s.node.uid` | `00000000-0000-0000-0000-000000000000` |

An integer value of one of these keys becomes the string placeholder. The values of the id-shaped keys
(`cloud.account.id`, `host.id`, `host.image.id`, `container.id`, `k8s.node.uid`) are collected from every file before
any string is scrubbed, and are replaced by their key's placeholder wherever they appear. Only a value of the key's
shape is collected. Every other string keeps its shape:

| Value | Rule |
|---|---|
| private IPv4 address (10/8, 172.16/12, 192.168/16), also with a port or inside a longer string | `192.0.2.<last octet>` (TEST-NET-1); when another address already took that octet, `192.0.2.<1 + BLAKE2b(address) mod 254>`; the same address always maps to the same value |
| cloud host name `ip-a-b-c-d` | `capture-host-<last octet of the mapped address>` |
| version 1 UUID | the node field (the MAC address of the generating host) becomes `0e5c` + 8 hex digits of BLAKE2b(node) |

The generator then sets its own fleet: a seed service's resource attributes lose every `host.*`, `container.*`,
`process.pid`, `process.creation.*`, `os.*` and `service.instance.*` key except `host.arch` and `os.type`, and get
generated `host.name`, `k8s.pod.name`, `service.instance.id` and `service.version` values.

One rule set (`scrub.scan`, with the RE2 form `scrub.RE2`) finds an ARN, a cloud host name, a `compute.internal` or
`ec2.internal` name, an instance id other than the zero id, a private IPv4 address (except the synthetic
`true_client_ip=` field), a `cloud.account.id` other than the placeholder, a 12-digit number in an account key, and any
12-digit number in a resource attribute. It runs at every stage:

| Stage | What is checked | On a finding |
|---|---|---|
| `obgen scrub-capture` | every string of the scrubbed copy, read back after it is written | fails |
| `obgen seed` | every string the seed tables keep; the result is in `seed_meta.json` | fails |
| `obgen check` | every generated file: attribute maps, bodies, status messages | the file is listed in `problems`; exit status 1 |
| load (G-17, I-7) | the loaded ClickHouse tables | the invariant fails |

## 4. Schema and field mapping

The Parquet files have one column per generated value. They are the input of every loader, not a stored layout. The
loaded data uses two target schemas:

| System | Logs | Spans |
|---|---|---|
| OS-OPT | the index body of the job's logs layout; the published `ch-exact-np` body is `schemas/opensearch/chexact/obench-logs-chexact-np-index.json`, sorted by `@timestamp`, then `service_name`, ascending (D-273) | the published `improved-np` body `schemas/opensearch/improved/obench-spans-improved-np-index.json`, sorted by `service_name`, `span_name`, `timestamp` (D-266) |
| ClickHouse | ClickStack's `otel_logs` (`schemas/clickhouse/clickstack/`) | ClickStack's `otel_traces` |

The [test plan](test-plan.md#32-topology) describes each layout and its indexed fields. Every OS-OPT body is
`dynamic: strict` for the record fields. Each attribute map is a `disable_objects` object, so every captured key,
dotted or not, is one flat keyword field (`resource.attributes.<key>`, `attributes.<key>`). The int, double and bool
keys of the seed's type table are listed with their types; every string key is created at load by a dynamic template.
A key that is also the dotted prefix of another (`context` and `context.total`) is held beside it. A value that does
not convert to a listed type fails the load. Span `events` are `nested`.

The loaders write:

| Canonical column | OS-OPT logs | OS-OPT spans | ClickHouse |
|---|---|---|---|
| `timestamp` | `@timestamp` | `timestamp` (start; no end time) | `Timestamp` |
| `trace_id`, `span_id`, `trace_flags` | `traceId`, `spanId`, `flags` | `trace_id`, `span_id` | `TraceId`, `SpanId`, `TraceFlags` |
| `severity_text`, `severity_number`, `body` | `severity.text`, `severity.number`, `body` | | `SeverityText`, `SeverityNumber`, `Body` |
| `service_name` | `resource.attributes.service.name`, copied to `service_name` (the sort key) | `service_name` | `ServiceName` |
| `resource_attributes` | one field per key, `resource.attributes.<key>` | one field per key, `resource_attributes.<key>` | `ResourceAttributes` map |
| `log_attributes`, `span_attributes` | one field per key, `attributes.<key>` | one field per key, `span_attributes.<key>` | `LogAttributes`, `SpanAttributes` maps |
| span columns: `parent_span_id`, `trace_state`, `span_name`, `span_kind`, `duration_ns`, `status_code`, `status_message`, `scope_*`, `events` | | the same names | `ParentSpanId`, `TraceState`, `SpanName`, `SpanKind`, `Duration`, `StatusCode`, `StatusMessage`, `Scope*`, `Events.*` |
| `service_version`, `host_name`, `k8s_*`, `cluster_region` | in the resource attributes already; not written again | the same | in `ResourceAttributes` already; the materialized columns copy some of them |
| `logtype`, `http_status`, `user_id` (logs), `session_id`, `http_route` (spans), `observed_timestamp`, `row_id` | not stored | not stored | not stored |

Access lines hold `logtype` and `http_status` in the body. The captured logs carry their own `userId` and `user_id`
keys, and the route is the captured span attribute `http.route`. The generator's session id is loaded as a field on no
system, but it appears in the `uri` of the access lines, so their body text carries it on both. `row_id` stays in the
Parquet files for the generator's checks (section 6).

Pilot mapping facts that hold on the Optimized engine: `keyword` fields keep doc values (`doc_values: false` is
refused); sort fields need doc values; compression and encoding settings may name only fields in the mapping.

### 4.1 Value conventions

The same values on every system, so the answer check needs no translation table: `span_kind` is `Server`, `Client`,
`Internal`, `Producer` or `Consumer`; status is `Ok`, `Error` or `Unset`; a root span has `parent_span_id = ''`; a log
without trace context has `trace_id = ''`; severity numbers follow the OpenTelemetry log data model (WARN 13-16,
ERROR 17-20, 0 unset).

### 4.2 Field cardinality

Low cardinality is a fixed set of values that does not grow with the data; high cardinality grows with it. The class
of a field is the same at every tier. Values are tier M (`samples/v5/M.check.json`).

| Field (OS-OPT logs name) | Signal | Cardinality | Tier M |
|---|---|---|---|
| `timestamp` (`@timestamp`) | logs, spans | high | 7 days ending 2026-01-08 |
| `service_name` | logs, spans | low | 17 log and 19 span services |
| `severity_number`, `severity_text` | logs | low | 8 texts, the empty text included |
| `k8s_pod_name` (`resource.attributes.k8s.pod.name`) | logs, spans | high | 10,142 pods over 7 days, median 558 per 15 minutes |
| `k8s_namespace_name`, `cluster_region`, `logtype`, `http_status` | logs | low | 8 namespaces, 5 regions, 4 log types, 18 statuses |
| `trace_id` | logs, spans | high | 153,954,462 traces with spans |
| `span_id`, `parent_span_id` | spans (`span_id` also logs) | high | one per span |
| `service_version` | logs, spans | low | 2 (`3.1.0`, and `3.1.0-r2` of INC3) |
| `span_name`, `span_kind`, `status_code` | spans | low | fixed sets from the seed |
| `duration_ns` | spans | high | grows with spans |
| `body` | logs | high | grows with logs |
| attribute maps | logs, spans | high for the identifier keys the generator remaps per trace instance, low for every other key | |

## 5. Tiers and volumes

The published campaigns pin dataset version v5 (from seed v4) of every tier by the SHA-256 of its manifest. The
reference manifests, pools and check results are in `samples/v5/`.

| Tier | Logs | Spans | Pods per service / hosts / users | Rows per file | Parquet size |
|---|---|---|---|---|---|
| XS | 10,006,642 | 9,975,987 | 8 / 24 / 200,000 | 1 M | 1.16 GB, 21 files |
| S | 100,116,080 | 99,969,540 | 16 / 48 / 1,000,000 | 1 M | 12.05 GB, 201 files |
| M | 1,001,747,257 | 999,936,151 | 32 / 96 / 5,000,000 | 10 M | 125.7 GB, 201 files |
| L (optional) | 10 B | 5 B | | 10 M | about 0.8 TB |

All tiers cover the 7 days ending `2026-01-08T00:00:00Z`. Row counts differ slightly from the targets because traces
are emitted whole. The pods column gives replicas per service at any moment; with pod churn the number of distinct pod
names is larger (section 3.4). Tier M also has OS-OPT bulk bodies built once from its files (the pre-built bodies,
[operations.md](operations.md) section 7).

Other files in `samples/`: the root files and `samples/xs/` describe the earlier v3 datasets, which the workloads
appendix uses for its example rows and tier M literal pools; `samples/v4/` holds the v4 tiers; `samples/w2/` the W2
tier XS. The G-15 sample is tier XS generated from the 50-user v3 seed (`--tier XS-sortbug-repro`).

## 6. Determinism and verification

| Property | How |
|---|---|
| The same bytes for the same seed, with any worker count | files are pure functions of their index (section 3.1) and the writer options are fixed; the manifest records the `obgen`, `pyarrow` and `numpy` versions, which byte identity also needs |
| Proven | identical SHA-256 for every file across worker counts: in the pilot (tier XS 1 against 8 workers, tier S 14 against 3) and in `generator/tests/test_determinism.py` (1 against 4 workers on a synthetic capture, a different seed gives different files, contiguous `row_id`, every log linked to an existing span) |
| Manifest | `manifest.json`: generator version, `pyarrow` and `numpy` versions, seed integer, seed SHA-256s, tier parameters, window, incidents, formats, planted pools; per file: path, rows, `row_id` range, bytes, SHA-256, first and last timestamp; per signal: row counts and checksums |
| Row check on the systems (G-03) | the target schemas store no row id, so `obgen check` checks the manifest's `row_id` checksums on the files only. After a load, each system is read for values computed once from the Parquet files (`rowcheck-v2.json` beside the dataset, `obench.rowcheck`): the row count per (service, day, severity number) of the logs and per (service, day, status code) of the spans; rows; distinct trace ids; first and last timestamp; the access lines (logs); the rows with an `http.route` and the sum of durations modulo 1,000,003 (spans). OS-OPT runs it as PPL `stats`, because the Optimized engine has no `_count` API |

## 7. Ingest paths

Both systems load the same Parquet files from the clients' local copy.

| | OS-OPT | ClickHouse |
|---|---|---|
| Format | NDJSON `_bulk` of the target documents, built on the client from Parquet, or the tier M pre-built bodies streamed from S3 | per file `INSERT INTO <table> SELECT <placement> FROM input('<canonical columns>') FORMAT Parquet` over HTTPS into the `Distributed` table |
| Request size | bodies up to the frozen `bulk_mb` (10 MB) | one Parquet file (1 M rows on XS and S, 10 M on M) per insert |
| Document ids | generated by OS-OPT (append-only) | none |
| Concurrency | the loader setting frozen from the TC-ING-01 sweep in the campaign spec | the same rule |
| Retries | request-level 429 with exponential backoff; per item by error type: an item that was not stored is sent again, an item that may have been stored stops the load; every request and item is recorded | a failed insert may have written rows on some shards, so the load stops |
| Done when | the row check (section 6) equals the dataset's values after a refresh | the row check equals the dataset's values |

Files are sent in time order on both systems, so time filters can prune on both.

## 8. Storage of dumps

```
s3://<bucket>/
  capture/v3/capture-<capture-id>.tar.zst        scrubbed captures (section 3.5)
  seed/v3/<capture-id>/                          seed tables (the same files as generator/seed/v3/<capture-id>/)
  samples/v3/XS-sortbug-repro/                   the G-15 sample
  datasets/v5/<tier>/42/{logs,spans}/part-000000.parquet ...
  datasets/v5/<tier>/42/{manifest.json, pools.json, check.json, gen-report.json, _VERIFIED, _READY}
  datasets/v5/M/42/os-bulk-d273/                 tier M pre-built OS-OPT bodies (manifest.json, _VERIFIED)
  datasets/w2/v3/<tier>/42/                      W2 tiers
```

`_VERIFIED` is written after an upload check (every file present with the manifest's size) and holds the SHA-256 of
`manifest.json`. `_READY` is written when a campaign spec pins that manifest hash; a stack loads only a dataset with
`_READY` and the pinned hash. `gen-report.json` holds build facts (wall time, workers) that are not part of the dataset
identity. The bucket is private, encrypted (SSE-S3 or SSE-KMS), versioned and tagged `Project=obench`. The committed
seed tables make every dataset reproducible without the bucket (section 10).

## 9. Time to generate

Tier M on an `r8g.48xlarge` (192 vCPU, 1.5 TiB, 192 generator workers), the host `tools/regen/build-datasets.sh`
starts for M:

| Step | Time |
|---|---|
| `obgen generate` | 3 min 21 s |
| `obgen check` (one worker per 20 GiB of memory) | 10 min 9 s |
| upload and verify | 10 min 34 s |
| pre-built OS-OPT bodies (201 files, 145.5 GB) | 12 min 2 s |

About 70 minutes of builder time in all, with the checks. Tiers XS and S build on the default `r8g.8xlarge` in
minutes. Tier L (15 billion rows) is estimated at 2-4 hours on the same host.

## 10. Regenerating in a fresh account

The scrubbed seed tables are committed with their `SHA256SUMS`: `generator/seed/v4/u200/` for tiers XS, S and M, and
`generator/seed/v3/` for the G-15 sample. No bucket of ours is needed:

```bash
# Python 3.10+; tier M needs a 64+ vCPU host and about 140 GB of disk.
python3 -m venv venv && venv/bin/pip install 'pyarrow==18.1.0' 'numpy==2.1.3'
cd generator && (cd seed/v4/u200 && sha256sum -c SHA256SUMS)
../venv/bin/python -m obgen.cli generate --seed-dir seed/v4/u200 --out ../out/S --tier S --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v4/u200 --dir ../out/S --workers 12
sha256sum ../out/S/manifest.json      # equals the hash of samples/v5/S.manifest.json
```

Byte identity needs the `pyarrow` and `numpy` versions the manifest records (18.1.0 and 2.1.3 for v5). With other
versions the files differ in bytes while the row counts and per-signal checksums stay equal, so such a dataset loads
and checks the same, but its manifest hash does not equal a campaign's pin.

To build tiers into a bucket of a new account on a temporary builder host, run
`tools/regen/build-datasets.sh --bucket <data bucket> --profile <profile> --tiers "<tiers>"`. It creates the builder
(`tools/regen/builder.py up`: a key pair, a security group with SSH from this host's address only, a role limited to
the named bucket, one instance, all tagged), copies the tracked tree to it, runs `tools/regen/boot.sh` and
`tools/regen/regen.sh` from the committed seed tables, and on every exit runs `builder.py down`, which fails unless
every resource is gone. It ends with `DATASETS=ok` when each built manifest equals the one in `samples/v5/`. The
default `--tiers "XS S"` also builds the G-15 sample; with M, the builder is an `r8g.48xlarge` with 800 GB and M's
pre-built bodies are built too (`--no-prebuilt` skips them). [operations.md](operations.md) section 7 gives the
operating steps.

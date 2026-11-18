# Data generation

All benchmark data is generated, so both engines load identical, reproducible bytes with known selectivity at every
tier. Generator: `obgen` v0.3.0 ([generator/README.md](../generator/README.md); v0.1.0 was the pilot prototype). This
document is the specification the generator and both loaders implement; section 3.1 describes the base amplifier,
section 3.2 the additions of v0.2.0, section 3.4 what was measured, and section 3.5 how v0.3.0 removes every value
that describes the capture host (all built and checked on tiers XS, S and M).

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
| Seed used | the 200-user capture (`u200`), scrubbed (section 3.5); its seed tables are committed in `generator/seed/v3/u200/` (also `s3://<bucket>/seed/v3/u200/`), and their SHA-256s are in every manifest (`seed_sha256`) |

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
| Incidents | INC1 `payment` error burst (E-50 min to E-35 min, 40% of payment spans fail, logs become `ERROR` with a fixed message); INC2 `product-catalog` latency x6 (E-3 h to E-2.5 h); INC3 bad `cart` release `3.1.0-r2` (E-30 h to E-26 h, 8% errors); INC4 and INC5 in section 3.2; listed in each manifest |
| Row identity and order | rows are in ascending timestamp order within each file and across the files of a signal. The time axis is cut into fixed slices (from the diurnal CDF, `slices_per_file` slices per file worth of rows); a slice is a pure function of its bounds: it regenerates every trace instance whose rows can fall inside it, keeps those rows and sorts them by (timestamp, stream, instance, seed row, copy). A counting pass gives the rows per slice, hence each row's global position `row_id`; file `f` holds rows `[f*R, (f+1)*R)`. The bytes do not depend on the worker count |
| Output | Parquet, zstd level 3, `manifest.json` with per-file rows, `row_id` range, size and SHA-256, the generator and `pyarrow` versions, the seed SHA-256s, the incidents and per-signal checksums (section 6) |

### 3.2 Additions in v0.2.0

Status: built; `generator/tests/` covers every row (synthetic capture), and `obgen check` (section 3.3) verifies them on
every generated tier. Implementation notes are in the last column where the rule needed a concrete choice.

| Item | Why | Rule |
|---|---|---|
| Planted text pools | the prototype reuses seed bodies verbatim, so full-text selectivity follows the demo's vocabulary (about 3,100 templates); S3, S4, S12, L6 and L7 need terms with known selectivity | term, phrase, LIKE-fragment and regex pools inserted into body templates at fixed rates (selectivity classes 0.01%, 0.1%, 1%); planted tokens are `[a-z0-9]+`, absent from the seed vocabulary, delimited by spaces or punctuation both tokenizers split on |
| `pools.json` | the catalog's literal pools (`queries/catalog/params.yaml`) | derived deterministically from the generated data, each element with its measured row count; trace ids with 5-50 logs and 5-200 spans in the window; reserved first-run elements; windowed pools valid for a time interval (D-98: pods with their life, services with severity >= ERROR records or Error spans with the interval they have them, frontend request routes), from the generator model (`obgen.windowed`); `severity_error_share` per service (severity >= ERROR, incident records included) beside `error_share` (I-6). Tiers generated before D-98 get the windowed pools from `samples/<tier>.pools-windowed.json` |
| Incident set for M | queries need something to find in the 1 h-24 h windows the rotation visits | the three pilot incidents plus INC4, a crash-looping pod (one `recommendation` pod silent E-100 to E-90 min, then 5x its log rate with `ERROR` crash records and a new pod name every 2 minutes until E-70 min) and INC5, a noisy debug logger (`currency`, E-8 h to E-6 h, 4 extra `DEBUG` records with a varying cache key per record). The extra records are copies of the pod's own records at +7 ms (INC4) or +3 ms (INC5) steps |
| Ancestor latency | INC2 stretches the affected spans only | parents of a stretched span are stretched by the largest absolute delta among their descendants, so a parent never ends before its child |
| Log body formats | the seed's bodies are the demo SDKs' plain messages; suite Q parses key=value access lines and two JSON styles at query time (QA2, QA10, QA11, QB3, QB7-QB11) | each log gets one format by its service and stream: **access** (the proxy and frontend request logs, about 35%): `logtype=ws:access http_status=<code> method=<m> uri="<path?query>" bytes=<n> duration_ms=<n> user_agent="<ua>" true_client_ip=<ip> request_id=<hex>`, rendered from the seed's request spans (method, route, status, duration) with the Locust user agents; **json-level** (about 20%, Go and Node services): `{"level":"<LEVEL>","ts":"<iso>","msg":"<seed message>","trace_id":"<id>"}`; **json-LOG_LEVEL** (about 10%, one Java and one Python service): `{"LOG_LEVEL":"<LEVEL>","message":"<seed message>","logger":"<name>"}`; **plain** (the rest): the seed message with planted tokens. Shares are per tier parameters, recorded in the manifest. Built: access = all `frontend-proxy` records plus 30% of `frontend` records (`frontend_access_share`); json-level = `product-catalog`, `checkout`, `payment`; json-LOG_LEVEL = `ad` (Java) and `recommendation` (Python). Seed messages are made ASCII, control characters become spaces, and the token pairs reserved by I-2 and I-3 are rewritten (`logtype` to `log type`, `level ... error` to `lvl ... error`). Method, path, status, bytes and duration come from the seed's envoy line when there is one, else from the root span of the record's trace; 12.2% of access lines get a status drawn from a fixed mix (2xx to 5xx and `0`) |
| Suite Q attributes | the suite Q mapping has `attributes.cluster.region`, `attributes.logtype`, `attributes.http_status` and `resource.attributes.k8s.namespace.name` | each pod belongs to one k8s cluster in one region (5 regions: `us-east-1` 30%, `us-east-2` 20%, `us-west-2` 25%, `eu-west-1` 15%, `ap-southeast-2` 10%); `logtype` is `access` for access lines and `app`, `audit` or `system` otherwise; `http_status` is set only on access logs and equals the code in the body (about 15 values, including `0` for aborted requests at 0.2%); 8 namespaces, one per service group (`shop-edge`, `shop-catalog`, `shop-orders`, `shop-fulfillment`, `shop-payments`, `shop-messaging`, `shop-platform`, `shop-loadgen`). Region is drawn per pod slot, so record shares differ from the pod shares (they follow the slots' traffic) |
| Pod churn | the suite's pod name is high-cardinality: distinct pods grow with the window and the volume | pods live for a drawn lifetime (median 8 h, log-normal) and are replaced by a pod with a new name suffix; a crash-looping pod gets a new name on each restart; replicas per service scale with the tier (section 5). Pod log rates are skewed so that some pods pass 1,000 logs per 15 minutes (QB14): a record goes to replica `floor(R*u^2)`, so replica 0 takes `1/sqrt(R)` of its service's records |
| Log timestamps | the suite Q mapping stores `@timestamp` as `date` (milliseconds); an inclusive window end must select the same rows on every store | log `timestamp` and `observed_timestamp` are whole milliseconds; spans keep nanoseconds (D-29) |
| Row order | unsorted layouts prune time filters only if rows arrive in time order | rows within a file and files within a signal are in ascending time order (D-42) |

Each addition keeps the determinism property of section 6 and is covered by the tests in `generator/tests/`.

### 3.3 Invariants checked on the generated data (gate G-17)

`obgen check --dir <dataset> --seed-dir <seed>` re-reads every file and checks the manifest (SHA-256, sizes, row
counts, contiguous `row_id`, the section 6 checksums), time order across all files, whole-millisecond log timestamps,
I-1 to I-6 below, and that each planted term, phrase and fragment matches exactly as many rows as the generator planted
it in. It then writes `pools.json` (every element with its measured row count, `reserved.first_run` and
`reserved.cold` elements disjoint from the rotation lists) and `check.json`; the exit status is 0 only if every check
passes. Planted tokens use only non-hex consonants and digits, so they cannot occur inside ids, UUIDs or words, and each
is checked against the seed corpus before use.

| Id | Invariant | Why |
|---|---|---|
| I-1 | every access body contains exactly one `logtype=ws:access`, `http_status=`, `uri="`, `user_agent="` and `true_client_ip=` field, in that order, and its status equals `http_status` | QB9 and QB10 parse them with `rex`; QA10 reads the attribute |
| I-2 | the tokens `logtype` and `ws:access` are adjacent only in the literal `logtype=ws:access` | QA2, QB3, QB10: phrase match and substring agree |
| I-3 | the tokens `level` and `error` are adjacent only in the literal `"level":"ERROR"` | QA11: phrase match and substring agree |
| I-4 | every body contains at least one `[A-Za-z0-9_]` character; JSON bodies never carry an empty `LOG_LEVEL` | QB7, QB8, QB11: no null or empty extraction outside the documented null group |
| I-5 | bodies are ASCII | QB6 and QB13 compare bodies byte by byte |
| I-6 | the substring `error` (any case) appears in a known share of bodies per service, recorded in `pools.json` | QB15 selectivity |
| I-7 | no capture identity (section 3.5) in resource, log and span attributes, span events, bodies or status messages | test data describes the generated fleet only |

The generator tests assert I-1 to I-6 on tier XS; G-17 re-checks them on every load with exact ClickHouse queries and
the matching OS-OPT counts, and I-7 with the RE2 form of the section 3.5 rules on the ClickHouse tables.

### 3.4 Measured on the built tiers (seed 42)

| Property | XS | S | M |
|---|---|---|---|
| logs / spans | 99,911 / 97,223 | 10,009,439 / 9,981,445 | 1,001,805,104 / 1,000,042,527 |
| format share access / json-level / json-LOG_LEVEL / plain | 34.1% / 19.8% / 4.4% / 41.7% | 33.8% / 20.0% / 4.5% / 41.6% | 33.8% / 20.0% / 4.5% / 41.6% |
| distinct pod names (window) / per 15 min (median) | 1,195 / 30 | 2,491 / 138 | 10,142 / 558 |
| pod-windows with > 1,000 logs in 15 min | 0 | 1,125 | 154,120 |
| invariants I-1 to I-5, out-of-order rows, non-millisecond timestamps | 0 | 0 | 0 |
| planted pattern counts equal to planted rows | all | all | all |
| byte identity across worker counts | 1/2/4 workers (tests) | 60 vs 23 workers: all 21 files and the manifest identical | not repeated (same code path) |

Two targets are not met as stated: the json-LOG_LEVEL share is about 4.5% (the two
services it is assigned to emit that share of the seed's records; about 10% was the estimate), and pods per 15-minute
window follow the replica count (`services x replicas`; 558 at M, median) rather than the 2,000-3,000 of the
cardinality table in section 4.4, and the 7-day distinct count at M is 10,142 against about 15,000. Raising `replicas`
(or shortening `pod_life_median_h`) moves both; neither changes the other properties above.

v0.3.0 (section 3.5) changes only scrubbed values. Its tiers have the same row counts, file count, format shares, pod
counts and invariant results as v0.2.0; for the same row ids the rows are equal except for the scrubbed values
(checked on the rows of `samples/appendix/rows-XS.json`).

### 3.5 Capture-host identity (v0.3.0)

The capture runs the demo on one cloud host, so its resource attributes, some log and span attributes and some log
bodies describe that host: its account, instance, host name, containers, kernel build and the container network. None
of it may reach the seed tables or anything built from them. `obgen scrub-capture` writes a copy of the capture with
every OTLP key-value pair, body, array item and status message passed through one deterministic scrubber
(`generator/obgen/scrub.py`); `obgen seed` passes every string through the same scrubber again (it is idempotent), so
a capture scrubbed or not gives seed tables without these values. Host-side files of the capture (process lists,
container statistics, collector logs) are not copied.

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

An integer value of one of these keys becomes the string placeholder. Every other string value keeps its shape:

| Value | Rule |
|---|---|
| private IPv4 address (10/8, 172.16/12, 192.168/16), also with a port or inside a longer string | `192.0.2.<last octet>` (the TEST-NET-1 documentation range); when another address already took that last octet, `192.0.2.<1 + BLAKE2b(address) mod 254>`. The same address always maps to the same value within a capture |
| cloud host name `ip-a-b-c-d` | `capture-host-<last octet of the mapped address>` |
| version 1 UUID | the node field (the MAC address of the generating host) becomes `0e5c` + 8 hex digits of BLAKE2b(node); a UUID that already has the `0e5c` prefix is left alone; other UUID versions are unchanged |

The generator then sets its own fleet: a seed service's resource attributes lose every `host.*`, `container.*`,
`process.pid`, `process.creation.*`, `os.*` and `service.instance.*` key except `host.arch` and `os.type`, and get
generated `host.name`, `k8s.pod.name`, `service.instance.id` and `service.version` values (section 3.1).

**Identity checks.** One rule set (`scrub.scan`; RE2 form `scrub.RE2` for vectorised checks) finds an ARN, a cloud
host name, a `compute.internal` / `ec2.internal` name, an instance id other than the zero id, a private IPv4 address
(the synthetic `true_client_ip=` field of access lines excepted), a `cloud.account.id` other than the placeholder and
any 12-digit number in a resource attribute value. It runs at every stage:

| Stage | What is checked | On a finding |
|---|---|---|
| `obgen scrub-capture` | every string of the scrubbed capture | fails; nothing is written as done |
| `obgen seed` | every string the seed tables keep (resources, span, log and event attributes, bodies, status messages); the result is recorded in `seed_meta.json` (`scrub.identity_findings`) | fails |
| `obgen check` | every generated file: the attribute maps (unique values per 65,536-row batch), every body and status message, and `cloud.account.id` | the file is listed in `problems`; exit status 1 |
| load (G-17 I-7) | the loaded ClickHouse tables, with the RE2 rules in `match` | the invariant fails |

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
| `trace_id`, `span_id` | string (hex) | `keyword` | `TraceId`, `SpanId String` |
| `trace_flags` | uint8 | `integer` | `TraceFlags UInt8` |
| `severity_text`, `severity_number` | string, uint8 | `keyword` (`low_cardinality`), `integer` | `SeverityText LowCardinality(String)`, `SeverityNumber UInt8` |
| `service_name`, `service_version`, `host_name`, `k8s_namespace_name` | string | `keyword` (`low_cardinality`) | `LowCardinality(String)` columns |
| `k8s_pod_name`, `session_id`, `user_id` | string | `keyword` | `K8sPodName LowCardinality(String)`, `SessionId`, `UserId String` |
| `cluster_region`, `logtype`, `http_status` | string | `keyword` (`low_cardinality`) | `ClusterRegion`, `LogType`, `HttpStatus LowCardinality(String)` |
| `body` | string | `text` (stored) | `Body String`, text index on `lower(Body)` (D-88) |
| `scope_name`, `scope_version` | string | `keyword` | `ScopeName String`, `ScopeVersion LowCardinality(String)` |
| `resource_attributes`, `log_attributes` | map<string,string> | `flat_object` | `Map(LowCardinality(String), String)` |

### 4.2 Spans (`schemas/opensearch/obench-spans-index.json`, `schemas/clickhouse/otel_spans.sql`)

| Parquet / OS-OPT field | Parquet type | OS-OPT mapping | ClickHouse column |
|---|---|---|---|
| `row_id` | uint64 | `long` | `RowId UInt64` |
| `timestamp` (span start) | timestamp(ns, UTC) | `date_nanos` | `Timestamp DateTime64(9, 'UTC')` |
| `duration_ns` | int64 | `long` | `Duration Int64` (minmax skip index) |
| `trace_id`, `span_id`, `parent_span_id`, `trace_state` | string | `keyword` | `String` columns |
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

### 4.5 Field cardinality

Every column above is loaded into both systems. Low cardinality is a fixed set of values that does not grow with the
data; high cardinality is a set whose distinct values grow with it (the classes of the suite Q source, section 4.4).
The class of a field is the same at every tier, because every tier is a function of the seed tables, the tier and the
seed integer (section 6); numbers are tier M (section 3.4).

| Field (suite Q name) | Signal | Cardinality | Tier M | Read by |
|---|---|---|---|---|
| `timestamp` (`@timestamp`) | logs, spans | high | 7-day window ending 2026-01-08 | every query |
| `service_name` (`resource.attributes.service.name`) | logs, spans | low | 17 log, 19 span services | all except Q8, Q15, Q16, Q21, Q23, Q24, Q29, Q32 to Q34 |
| `severity_number`, `severity_text` (`severityNumber`, `severityText`) | logs | low | 4 numbers, 7 texts | Q2 to Q4, Q6 to Q8, Q10, Q13, Q15, Q20, Q25, Q26, Q30 to Q32, Q37, Q38, Q41 |
| `k8s_pod_name` (`resource.attributes.k8s.pod.name`) | logs, spans | high | 10,142 pods over 7 days, about 558 per 15 min | Q3, Q6, Q8, Q9, Q16, Q20, Q25, Q31, Q37, Q38 |
| `k8s_namespace_name`, `cluster_region`, `logtype`, `http_status` (`attributes.*`) | logs | low | 8 namespaces, 5 regions, 4 log types, 19 statuses | Q3, Q6, Q23, Q25, Q31, Q33, Q37, Q38 |
| `trace_id` | logs, spans | high | 153,065,115 traces | Q2, Q4 to Q6, Q18, Q25, Q40, Q41 |
| `span_id`, `parent_span_id` | spans (`span_id` also logs) | high | one per span | Q4, Q6, Q25 (`span_id`); Q21 (`parent_span_id`); Q40 (both) |
| `session_id` | logs, spans | high | one per 4 traces | Q6, Q21, Q25 |
| `service_version` | logs, spans | low | 2 | Q6, Q12, Q25 |
| `span_name`, `span_kind`, `status_code`, `http_route` | spans | low | fixed sets from the seed | Q5, Q12, Q14, Q17, Q19, Q22, Q39, Q41 |
| `duration_ns` | spans | high | grows with spans | Q5, Q14, Q17, Q19, Q22, Q39 |
| `body` | logs | high | grows with logs | Q2 to Q4, Q6, Q23 to Q38 |
| `row_id` | logs, spans | high | unique per row | Q3, Q6, Q25, Q31, Q37, Q38 (returned, not sorted on), G-03 |
| from `body` at query time: `logtype=ws:access`, `http_status`, `level`, `LOG_LEVEL`, first word | logs | low | 1, about 19, 5, 5, about 40 | Q33 (`logtype`, `http_status`), Q23 (`level`), Q34 (`LOG_LEVEL`), Q31, Q32 (first word) |
| from `body` at query time: `uri`, `true_client_ip` | logs | high | grow with logs and users | Q33 (`uri`, extracted, not used); `true_client_ip`: none |
| from `body` at query time: `user_agent` | logs | low (bounded, about 3,000) | fixed agent pool | Q33 (extracted, not used) |

Query ids are those of the unified set (`queries/catalog/queries.yaml`, D-104); Q23 and Q34 are unsupported on
OS-OPT and not timed, and Q40 and Q41 are not timed while their join right side exceeds the limit (D-35). Q6 and Q25
return every field of the logs layout, so on logs `observed_timestamp` and `user_id` (high), `trace_flags`, `host_name`,
`scope_name` and `scope_version` (low) and the resource and log attribute maps are fetched but filtered, grouped and
sorted by no query (D-103). Read by no query (storage and ingest only): on spans, `user_id` (high), `host_name`,
`k8s_pod_name`, `scope_name`, `scope_version`, `trace_state`, `status_message` and `http_status_code` (low), the
resource and span attribute maps, in which the identifier keys the generator remaps per trace instance are high and
every other key is low (section 3.1), and span events (low).

## 5. Tiers and volumes

| Tier | Logs | Spans | Window | Pods per service / hosts / users | Rows per file | Parquet size | Status |
|---|---|---|---|---|---|---|---|
| XS | 10M target | 10M target | 7 d | 8 / 24 / 200k | 1M | about 1.2 GB, about 21 files | defined (D-123), not built yet; data in `s3://<bucket>/datasets/v4/XS/42/`, `samples/v4/XS.*.json` after the first build |
| S | 100M target | 100M target | 7 d | 16 / 48 / 1M | 1M | about 12 GB, about 200 files | defined (D-123), not built yet; data in `s3://<bucket>/datasets/v4/S/42/`, `samples/v4/S.*.json` after the first build |
| XS (v3) | 99,911 | 97,223 | 7 d | 4 / 8 / 5k | 100k | 12.5 MB, 2 files | built (v0.3.0), used before D-123; `samples/xs/{manifest,pools,check}.json`, data in `s3://<bucket>/datasets/v3/XS/42/`; the G-15 sample keeps this definition (`--tier XS-sortbug-repro`) |
| S (v3) | 10,009,439 | 9,981,445 | 7 d | 8 / 24 / 200k | 1M | 1.17 GB, 21 files | built (v0.3.0), used before D-123; `samples/S.{manifest,pools,check}.json`, data in `s3://<bucket>/datasets/v3/S/42/` |
| **M** | **1,001,805,104** | **1,000,042,527** | 7 d | 32 / 96 / 5M | 10M | 126.6 GB, 202 files | built (v0.3.0); `samples/M.{manifest,pools,check}.json`, data in `s3://<bucket>/datasets/v3/M/42/` |
| L | 10B | 5B | 7 d | proposed: 32 / 200 / 20M | 10M | ~0.8 TB | optional scale step |

All tiers share the window end `2026-01-08T00:00:00Z`. Row counts differ slightly from the targets because traces are
emitted whole. Earlier builds (the pilot's v0.1.0 tiers and the v0.2.0 tiers) still carried capture-host values and
were deleted, every object version included, when v0.3.0 replaced them. The pods column gives replicas per service at any moment; with pod churn (section 3.2) the number of
distinct pod names over the window is several times larger. Tier S has 1,530,652 trace instances; 3.2M of its logs are linked to kept spans, 6.1M belong to
sampled-out traces and 0.7M are standalone. The repro data set for the template sort failure (XS generated from the
50-user seed, `generator/seed/v3/u50/`) is kept in `s3://<bucket>/samples/v3/XS-sortbug-repro/` for G-15.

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
  capture/v3/capture-<capture-id>.tar.zst   scrubbed capture (section 3.5)
  seed/v3/<capture-id>/  seed tables (the same files as generator/seed/v3/<capture-id>/)
  samples/v3/XS-sortbug-repro/   the G-15 sample (tier XS from the 50-user seed)
  datasets/v3/<tier>/<seed>/{logs,spans}/part-000000.parquet ...
  datasets/v3/<tier>/<seed>/{manifest.json, pools.json, check.json, gen-report.json, _VERIFIED, _READY}
```

The generator version is in `manifest.json`. `_VERIFIED` is written after an upload check (every file present with
the manifest's size) and holds the SHA-256 of `manifest.json`; `_READY` is written when a campaign spec pins that
manifest hash. Consumers wait for `_READY` and compare the manifest hash before loading. `gen-report.json` holds run facts (wall time, workers) that are
not part of the dataset identity.

The bucket is private, SSE-S3 or SSE-KMS, versioning on, tagged `Project=obench`. The generator and seed manifests make
the dataset reproducible without the bucket: `obgen generate --seed-dir generator/seed/v3/u200 --tier M --seed 42`
rebuilds identical files (section 10).

## 9. Time and cost to generate

Measured with v0.3.0 on one `r8g.24xlarge` (96 vCPU, 768 GiB, gp3 root volume), 90 generator workers; the check runs
at most as many workers as fit in 90% of the available memory at 20 GiB each (33 on this host).

| Step | XS | S | M |
|---|---|---|---|
| scrub both captures and build both seeds (incl. their upload) | 3 min 25 s, once for all tiers | | |
| `obgen generate` | 10 s | 16 s | 4 min 5 s |
| `obgen check` | 7 s | 31 s | 17 min 26 s |
| upload and verify | under 10 s | under 10 s | 10 min 30 s |

At the on-demand price of the host ($5.66/h in us-west-2) the whole regeneration (both seeds, XS, S, M and the G-15
sample, without the pre-built OS-OPT bodies) takes about 40 minutes and costs about $4. The figures above are for the
v3 tiers XS (100k) and S (10M); the D-123 tiers XS (10M) and S (100M) are about 100 and 10 times larger. Scaled by
rows, S takes about 3 minutes to generate and 5 to check on this host, and XS and S together about 20 to 30 minutes on
the `r8g.8xlarge` that `tools/regen/build-datasets.sh` starts for them (estimates until the first build). Tier L (15B rows) is estimated at 2-4 h on the same host.

## 10. Regenerating in a fresh account

The scrubbed seed tables are committed (`generator/seed/v3/u200/` for tiers XS, S and M, `generator/seed/v3/u50/`
for the G-15 sample, with `SHA256SUMS`), so no bucket of ours is needed:

```bash
# from a checkout, on any host with Python 3.10+ (tier M needs about 140 GB of disk and a 64+ vCPU host)
python3 -m venv venv && venv/bin/pip install 'pyarrow==26.0.1' 'numpy==2.5.4'
cd generator && (cd seed/v3/u200 && sha256sum -c SHA256SUMS)
../venv/bin/python -m obgen.cli generate --seed-dir seed/v3/u200 --out ../out/S --tier S --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v3/u200 --dir ../out/S --workers 16
sha256sum ../out/S/manifest.json      # equals the hash of samples/S.manifest.json
```

Byte identity needs the `pyarrow` and `numpy` versions recorded in the manifest (`pyarrow` 26.0.1, `numpy` 2.5.4). With other versions the Parquet files differ in bytes and SHA-256 while the row counts and per-signal checksums in the manifest stay equal; the identity check (section 6) compares those, so a dataset built with other versions loads and checks the same, but its manifest hash does not equal the pin of a campaign spec. To build
tiers into a bucket of the new account on a temporary builder host, run
`tools/regen/build-datasets.sh --bucket <data bucket> --profile P --tiers "<tiers>"`. It runs
`tools/regen/builder.py up` (a key pair, a security group, a role limited to the named bucket and one instance, all
tagged; SSH only from this host's address), copies the tracked tree to the host, runs `tools/regen/boot.sh` and then
`SEED=repo bash tools/regen/regen.sh <data bucket> - <workers>`, and on every exit `tools/regen/builder.py down`, which
fails unless every resource is verified gone; it ends with `DATASETS=ok` when each built manifest equals the one in
`samples/`. With `SEED=repo`
the script starts from the committed seed tables instead of a stored capture, and the second argument (the bucket of
the stored captures) is unused: pass `-`. `--tiers "XS S"` (the script's default) builds only those tiers (enough for smoke-v1 and quick
campaigns; on a `c7g.2xlarge` builder both generate in under a minute) plus the G-15 sample; with M the builder is an
`r8g.48xlarge` with 800 GB (tier M needs a 64+ vCPU host and about 140 GB of disk) and M's pre-built bulk bodies are
built too (`--no-prebuilt` skips them).

# Pilot report

This is a functional pilot that records no performance numbers. It checked that both systems under test can be
provisioned, loaded with the same generated data, and queried with the probe set, and it recorded what each side
supports. Placeholders: `<account-id>`, `<bucket>` (`obench-pilot-<account-id>` by default in the pilot's
`provision.sh`), `<domain>` (`obench-pilot`).

## Environment

| Item | Value |
|---|---|
| Region / AZ | us-west-2, one AZ, default VPC, one subnet for both sides |
| OS-OPT | Amazon OpenSearch Service, `OpenSearch_3.7`, `--engine-mode OPTIMIZED --use-case OBSERVABILITY`, 3x `or2.xlarge.search`, no dedicated masters, gp3 100 GB per node (3000 IOPS, 125 MiB/s), encryption at rest, node-to-node encryption, HTTPS enforced (TLS 1.2 PFS policy), VPC access, IAM access policy for one EC2 instance-profile role, SigV4 from the host |
| ClickHouse | `v26.10.2.103-stable`, official GitHub release tgz assets for arm64 (`clickhouse-common-static`, `-server`, `-client`), sha512 verified, installed with the shipped `install/doinst.sh`, single node |
| Host | 1x `r7g.4xlarge` (Neoverse-V1, 16 vCPU, 123 GiB), Ubuntu 24.04 arm64, gp3 300 GB, IMDSv2; ran the demo capture, `obgen`, ClickHouse and the OS-OPT client |
| Data | tier XS (~100 k logs + ~100 k spans) and tier S (~10 M + ~10 M), seed 42, from the 200-user demo capture |

Scripts: the seed capture is `generator/capture/demo-capture.sh` + `demo/`; the other pilot scripts (`provision.sh`,
`bootstrap-host.sh`, `gen-tiers.sh`, `ch-load.sh`, `ch-cache.sh`, `osclient.py`, `os_inventory.py`, `os_schema.py`,
`os_load.py`, `os_features.py`, `os_cache.py`, `os_sortbug.py`, `run_probes.py`, `teardown.sh`) were in `infra/pilot/`
and are kept in the repository history (`git show 11d5356:infra/pilot/<file>`); the harness replaced them. Evidence paths below are relative to the local
evidence directory of the run (`<evidence>/host/...` is the host's `~/work/evidence`).

## Summary

| Exp | Status | Functional result | Implication for the plan |
|---|---|---|---|
| E1 | done | Domain created and green with 3 data nodes; service software `OpenSearch_3_7_R20261023-P2`; `AutoSoftwareUpdateEnabled=false` accepted at create; CPU model and architecture not exposed | Pin and record the service software version per run; processor generation stays an open question |
| E2 | done | Both AWS OTel templates and our variant indices are accepted; template sort on `service.name` breaks shards (see "Index sort bug") | Use the `obench-*` mappings (underscore names, strict) for the benchmark until the sort bug is fixed |
| E3 | done | Tier S loaded into OS-OPT and ClickHouse; counts and all four checksums equal on both sides and to the manifest; no 429s | The count + checksum gate works with PPL `eval`/`stats`; `_count` is not available on OS-OPT |
| E4 | done | 21 probe queries run on both engines; on tier S 18 equal, 3 differ for understood reasons (A1 approximate percentiles, L5 ties at the cut-off, L6 case-insensitive `like`, now matched with ClickHouse `ILIKE`) | Equivalence rules: exact for counts/top-N/joins, tolerance for percentiles, see "Answer equivalence" |
| E5 | partial | ClickHouse: full cold protocol possible. OS-OPT: `_cache/clear` refused (401), `RESTART_SEARCH_PROCESS` rejected, `REBOOT_NODE` failed pre-validation; no cache counters move between repeats | No symmetric cold protocol through public APIs; plan reports warm results and states the OS-OPT cold limitation |
| E6 | done | Demo 3.1.0 runs on arm64; captures at 50 and 200 users; `obgen` prototype with deterministic output proven on real seed | Seed is realistic but small in vocabulary; amplifier needs body-template variation for full-text selectivity |
| E7 | done | ClickHouse installed unmodified; tier S loaded from Parquet; every setting and MergeTree setting used is `Production` tier | Same load path scales to the 3-shard topology with a Distributed table |
| E8 | done | Per-node `_nodes/stats` samples at 1 Hz work; CloudWatch has per-node metrics (dimension `NodeId`) | Harness samples `_nodes/stats` at 1 Hz and pulls CloudWatch per minute |
| E9 | done | Domain deletion and host termination started together; SGs and IAM removed afterwards; bucket kept | Teardown script order: domain and host first, SGs after the domain ENIs are released |

## E1 OS-OPT domain

- Created with the parameters in the environment table (the pilot's `provision.sh`). The access policy must be passed
  as a single-line JSON string; a file with a trailing newline fails `accessPolicies` validation.
- `or2.xlarge.search` was accepted for 3 data nodes without dedicated masters; OR2 and OM2 sizes from `medium` to
  `16xlarge` are offered for `OpenSearch_3.7` in us-west-2 (`list-instance-type-details`).
- `ServiceSoftwareOptions.CurrentVersion = OpenSearch_3_7_R20261023-P2`; `GET /` reports `3.7.0`, Lucene `10.4.0`,
  `build_hash: unknown`.
- Nodes (`_nodes/os,jvm,process`, `_cat/nodes`): 4 allocated processors, 30.7 GB RAM, 8 GB heap, roles
  `data,ingest,master,remote_cluster_client`, ~98 GB data disk. `os.arch`, `os.name`, JVM version and IPs are
  masked or absent, so the CPU generation of OR2 cannot be read from the cluster.
- Notable defaults (`_cluster/settings?include_defaults`): `analytics.shard_bucket_oversampling_factor = 1.5`,
  `plugins.query.size_limit = 10000`, `plugins.query.buckets = 10000`, `plugins.ppl.join.subsearch_maxout = 50000`,
  `plugins.ppl.subsearch.maxout = 10000`, `plugins.ppl.query.timeout = 300s`, `plugins.calcite.enabled = true`,
  `plugins.calcite.fallback.allowed = false`, `analytics.mpp.enabled = false`, `block_cache.foyer.size = 50%`,
  `indices.requests.cache.size = 1%`, `datafusion.*` cache settings present.
- Evidence: `<evidence>/e1-create-domain.json`, `<evidence>/host/e1/*.json`.

## E2 Schema

- The AWS-documented `otel-logs-optimized` and `otel-traces-optimized` templates (Developer Guide,
  optimized-log-analytics-mappings) are accepted and `_simulate_index` works. Our variants `obench-logs-*` /
  `obench-spans-*` (`schemas/opensearch/obench-*-index.json`) use the canonical Parquet column names, `dynamic:
  strict`, sort on `service_name` asc + `timestamp` desc, bloom filter on `trace_id`; accepted.
- Created indices report `index.pluggable.dataformat = composite`, `index.composite.primary_data_format = parquet`,
  `secondary_data_formats = [lucene]`, `index.remote_store.enabled = true`, `index.replication.type = SEGMENT`,
  default `index.parquet.compression_type = LZ4_RAW`.
- Accepted: `refresh_interval` 5s, 10s and -1 (no >= 10 s check at create or update); replicas 1 at create and
  replicas 0<->1 update; `index.codec: best_compression`; `text` with a `keyword` sub-field; `match_only_text`;
  `unsigned_long`; `date`; `byte`; `keyword` with `index: false`; `object`.
- Rejected, with the error text:
  - `index.parquet.compression.field/value` or `encoding.field/value` naming a field not in the mappings:
    `Field 'body' in compression configuration does not exist in mappings`.
  - `long` with `index: true`: `requires capabilities [COLUMNAR_STORAGE, POINT_RANGE] but configured data formats cannot collectively cover: [POINT_RANGE]`.
  - `keyword` with `doc_values: false`: `Unable to derive source for [k] with stored and docValues disabled`.
  - `geo_point`: `searchCapability is not supported`.
  - index sort on a `text` field: `docvalues not found for index sort field`.
- Mapping as stored: `low_cardinality` keywords become `index: false`; `body` becomes `text` with `store: true`.
- Size reporting: `_cat/indices` gives one `store.size` per index (tier S: logs 1.4 GB, spans 1.2 GB with 0
  replicas); no split into Parquet and Lucene, and S3-backed remote storage is not visible in index stats.
  CloudWatch has a domain-level `RemoteStorageUsedSpace` metric. `GET /<index>/_count` returns 404
  `This API is not supported with Optimized Engine.`
- ClickHouse tables: `schemas/clickhouse/otel_logs.sql`, `otel_spans.sql` (column set of the OpenTelemetry
  Collector ClickHouse exporter, typed for the Parquet; events as `Array(Tuple(...))`). Compressed size from
  `system.parts`: logs 726 MB, spans 716 MB for tier S.
- Evidence: `<evidence>/host/e2/e2-s.json`, `<evidence>/host/e2bug/`.

## Index sort bug (AWS OTel templates)

**Symptom.** Indices created from the AWS-documented OpenTelemetry templates go red during bulk load. One or more
primaries fail on refresh/flush and stay `UNASSIGNED` (`ALLOCATION_FAILED`, 5 retries) with:

```
shard failure, reason [refresh failed source[flush]], failure IOException[Streaming merge failed:
Sort column 'service.name' not found in file '/usr/share/opensearch/var/os/data/nodes/0/indices/<uuid>/0/parquet/
temp-_parquet_file_generation_2.parquet.arrow_ipc_staging.sorted_chunk_0.parquet' (cursor 0)]
```

Bulk items routed to the failed shard return `unavailable_shards_exception ... primary shard is not active`.
`POST /_cluster/reroute?retry_failed=true` does not recover the shard. PPL `stats count()` on the red index
returns the rows of the surviving shards without an error or a partial-result flag.

**Reproduction** (domain as in E1, 3 data nodes; the pilot scripts named above, from the repository history):

1. `PUT _index_template/otel-logs-optimized` and `otel-traces-optimized` with `schemas/opensearch/otel-*-template.json`
   (verbatim AWS templates).
2. `PUT /otel-logs-x` and `PUT /otel-traces-x` with `{"settings": {"index.number_of_shards": 3, "index.number_of_replicas": 0}}`.
3. Load XS in the AWS OTel document shape (dotted field names, `@timestamp`, `start_time`):
   `python os_load.py <XS parquet root> otel otel-logs-x otel-traces-x 3`
   (10 MB bulks, 3 processes; documents carry `service.name` as a top-level dotted key).
4. Wait ~20 s, `POST /otel-logs-x,otel-traces-x/_flush`, then `GET _cat/shards/otel-*-x?v` and
   `GET _cluster/allocation/explain`.

The repro data set is `s3://<bucket>/samples/XS-sortbug-repro/` (manifest inside).

**Isolation** (`os_sortbug.py`, same mappings and data; each variant loaded once into fresh indices):

| Variant | `index.sort.field` | Data set | Result |
|---|---|---|---|
| AWS template via `_index_template`, run `otel-*-xs` | `service.name` asc + `@timestamp`/`start_time` desc | repro set | red: logs 1 of 3 primaries failed, traces 0 of 3 |
| AWS template via `_index_template`, run `otel-*-xs2` | same | repro set | red: logs 1 of 3, traces 2 of 3 |
| d-template (template settings in the create body) | same | repro set | red: logs 1 of 3, traces 3 of 3 |
| d-template | same | tier XS | green, counts complete |
| a-nosort | none | tier XS | green, counts complete |
| b-timesort | `@timestamp` (logs) / `start_time` (traces) desc | tier XS | green, counts complete |
| c-svcsort | `service.name` asc only | tier XS | green, counts complete |

The repro set is XS generated from the 50-user seed; tier XS is generated from the 200-user seed. The two-field sort
failed on the repro set in 3 of 3 runs and passed once on tier XS, so the failure is data dependent. Variants a, b and
c ran only on tier XS, where the template sort also passed, so they do not yet isolate the cause; the next step is to
run a, b and c on the repro set. The same two-field sort on the underscore name `service_name` (`obench-*` indices)
loaded the repro set twice and tier S (20 M docs) without a failure.

## E3 Ingest

- Path: canonical Parquet -> NDJSON `_bulk` bodies up to 10 MB (largest sent 10,485,760 bytes), one process per
  file, retry with backoff on 429/5xx and per-item 429 (`os_load.py`).
- Tier S into `obench-logs-s` / `obench-spans-s`: 19,979,840 documents, 3,363 bulks, 0 retries, 0 item errors.
  Refresh interval left at the default 10 s.
- Post-load gate, identical on OS-OPT (PPL), ClickHouse (SQL) and the manifest:

| Signal | count | sum(row_id % 1000003) | sum((row_id*7919) % 1000003) | 4th |
|---|---|---|---|---|
| logs | 9,998,395 | 4,998,391,332,555 | 4,999,205,073,967 | sum(char_length(body)) 1,295,968,134 |
| spans | 9,981,445 | 4,981,612,654,680 | 4,990,723,566,252 | sum(duration_ns % 1000003) 4,097,681,598,647 |

  PPL form: `source=<idx> | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = length(body) | stats count(), sum(a), sum(b), sum(c)`.
- Not done: forcing backpressure (no 429 seen at this client concurrency), bulk sizes other than 10 MB.

## E4 Queries

Probe definitions: `queries/probe/<id>.yaml` (PPL, optional OpenSearch SQL, ClickHouse SQL, equivalence rule,
status). Runner: `run_probes.py` (time windows are literals relative to the dataset end 2026-01-08T00:00:00Z).

**Tier S results** (PPL vs ClickHouse; SQL subset in brackets):

- Equal: S1 [SQL equal], S2, S3, S4, S5, S6 [SQL equal], S7 [SQL equal], S8 [SQL equal], A2, A3 [SQL equal], A4,
  A5, A6 [SQL equal], A7, L1, L2, L3, L4.
- A1 (p50/p95/p99 by service and span): counts equal; percentiles approximate on OS-OPT (`percentile`,
  `percentile_approx`, `p99` and SQL `PERCENTILE` return the same values). For groups with n >= 1000, worst
  relative error vs exact quantiles: p50 0.8 %, p95 1.6 %, p99 4.9 %; for small groups up to 78 %.
- L5 (20 least frequent bodies): both sides return count-1/2 bodies, but ties at the cut-off make the top 20 differ;
  needs a deterministic tie-break that both sides can evaluate on text (or compare as "all returned rows have
  n <= max n of the other side").
- L6 (`like(body, '%timeout%')`): PPL `like` is case-insensitive; equal after switching ClickHouse to `ILIKE`.

**Feature probes** (`os_features.py`, results identical on XS and S):

- Works: `head N from M`, `top`, `rare`, `bin`, `patterns`, `dedup`, `eventstats`, `rex`, `regex` command,
  `regexp_match`, `match`, `match_phrase`, `query_string`, `like`, `fillnull`, `distinct_count`,
  `distinct_count_approx`, `median`, PPL `join` (with `left=`/`right=` aliases), subquery `in [ ... ]`,
  nested-field predicate `events.name = '...'`, `flat_object` key access `resource_attributes.k8s.pod.name`
  (without backticks), `describe`, `_plugins/_ppl/_explain` (Calcite plan), SQL `JOIN`, `COUNT(DISTINCT)`,
  `DATE_FORMAT`, `MATCH`.
- Fails:
  - `timechart` without `@timestamp`: `requested_field: @timestamp` (needs a field named `@timestamp` or a
    `timefield=` argument, not tested);
  - `search source=<idx> service_name='payment'`: `No backend can evaluate filter predicate [OTHER_FUNCTION] on literal-named fields [service_name]` (fields mapped `low_cardinality`/`index: false` cannot be filtered in `search`; use `where`);
  - `lookup` against an index with `flat_object` fields: `Function [joining flat_object field [log_attributes]] is not currently supported`;
  - flat_object key with backticks: field not found;
  - SQL `MINUS`: syntax error; SQL `COUNT(*) FILTER (WHERE ...)`: HTTP 500 `Internal error`.
- Row limits: any PPL or SQL result is capped at 10,000 rows (`plugins.query.size_limit`), including `head 20000`
  and SQL `LIMIT 20000`, with no truncation flag (`total` and `size` both 10000). Group-by with more than 10,000
  groups returns fine when followed by `head`/`stats`.
- `distinct_count(trace_id)` on spans S = 1,514,201 vs ClickHouse `uniqExact` = 1,530,652 (approximate,
  -1.07 %); L3 daily users/sessions stayed within the 2 % tolerance. XS: exact (17,919 both).
- Response metadata: `schema`, `datarows`, `total`, `size` only; no server-side `took` or timing field. PPL `stats`
  puts aggregate columns before group-by columns; the runner matches columns by name.

## Answer equivalence (proposed rules)

- Exact, ordered: counts, sums, top-N with a total order (ties broken by a key that both sides return), trace
  lookups, joins.
- Percentiles: OS-OPT is approximate. Compare only groups with n >= 1000, relative error <= 5 % for p50..p99, and
  compare `n` exactly for all groups; or rank-based: the OS-OPT value must lie between the exact quantiles at
  q ± 0.01.
- Distinct counts: OS-OPT `distinct_count` is approximate at high cardinality; relative error <= 2 % against
  ClickHouse `uniqExact`.
- Averages: relative 1e-9.
- Full text: `match` uses the standard analyzer, ClickHouse `hasTokenCaseInsensitive` splits on non-alphanumerics;
  pick probe terms whose occurrences are delimited by both (S3 was equal on S).

## E5 Cache and cold protocol

- OS-OPT:
  - Repeating two aggregation queries 6 times showed no step change, and no cache counter in `_nodes/stats`
    changed between runs (request cache and query cache stay at 0 hits).
  - `POST /_cache/clear` (also `?request`, `?query`, `?fielddata`): HTTP 401 `Your request: '/_cache/clear' is not allowed.`
  - `start-domain-maintenance --action RESTART_SEARCH_PROCESS --node-id <id>`: `ValidationException: Validation failed for node operation`.
  - `start-domain-maintenance --action REBOOT_NODE --node-id <id>`: accepted, then `FAILED` with
    `Pre-validation Failed : Domain action pre-step failed`. Cluster stayed green with 3 nodes during the attempt and
    node uptimes kept growing, so no node restarted.
  - Caches that exist per the cluster defaults (`block_cache.foyer.*` at 50 % of disk, `datafusion.*` metadata and
    statistics caches, `indices.requests.cache`) have no user-facing clear operation.
- ClickHouse 26.10:
  - `SYSTEM DROP` accepted for: MARK, UNCOMPRESSED, QUERY, QUERY CONDITION, FILESYSTEM, PAGE, MMAP, COMPILED
    EXPRESSION, INDEX MARK, INDEX UNCOMPRESSED, PRIMARY INDEX, VECTOR SIMILARITY INDEX, TEXT INDEX HEADER, TEXT INDEX
    POSTINGS, PARQUET METADATA, ICEBERG METADATA, FORMAT SCHEMA, DNS, CONNECTIONS, S3 CLIENT. The parser also lists
    STATISTICS, TEXT INDEX TOKENS, COLUMNS and others. `SKIPPING INDEX CACHE` does not exist.
  - Defaults: `use_query_cache = 0`, `use_query_condition_cache = 1` (Production tier, on by default),
    `use_uncompressed_cache = 0`, page cache settings off.
  - `sync; echo 3 > /proc/sys/vm/drop_caches; systemctl restart clickhouse-server` works and the first query after
    it reads from disk (cold behaviour observed); `SYSTEM DROP` of in-process caches alone leaves the OS page cache warm.
- Implication: a symmetric cold protocol is not available. The plan uses warm, steady-state measurements on both
  sides as the headline; ClickHouse cold runs are optional and reported separately. `use_query_condition_cache` is
  kept at its default and dropped before each round so repeated identical filters do not reuse marks across rounds.

## E6 Data

- OpenTelemetry Demo 3.1.0 (`docker compose -f compose.yaml -f compose.full.yaml` + `generator/capture/demo/compose.capture.yaml`),
  arm64 images available for all 22 containers. Deviations from upstream: collector memory limit 4 GiB and
  load-generator 6 GiB (upstream 400 MB / 1500 MB) so the capture is not throttled; the collector extras file adds
  `file` exporters (OTLP JSON) for traces, logs and metrics.
- Captures: 50 users and 200 users, 10 min each (Locust, HTTP:browser user weight 9:1).

| Property | 50 users | 200 users |
|---|---|---|
| spans / logs captured | 394,197 / 121,018 | 591,522 / 196,855 |
| steady-state rate spans/s, logs/s | 651 / 198 | 990 / 331 |
| OTLP JSON bytes per span / log | 1,021 / 1,027 | 948 / 874 |
| services emitting spans / logs | 19 / 17 | 19 / 17 |
| distinct (service, span name) | 133 | 135 |
| log body templates (numbers/ids masked) | 2,583 | 3,131 |
| span status Unset / Ok / Error | 390,264 / 3,516 / 417 | 584,646 / 5,329 / 1,547 |
| traces / complete traces kept | 71,102 / 61,609 | 91,479 / 77,094 |
| spans per trace median / p99 / max | 3 / 27 / 169 | 3 / 73 / 169 |
| max trace depth | 16 | 16 |
| attribute keys span / log / resource | 150 / 87 / 50 | 152 / 87 / 50 |

- Severity is inconsistent across SDKs: `severity_text` values `INFO`, `info`, `Information`, `ERROR`, `error`
  and empty (severity number 0) for ~27-38 % of logs. Persona queries filter on `severity_number`.
- Demo errors are rare (0.1-0.3 % of spans), so the scripted incidents in `obgen` (README) provide the error and
  latency signal for S1, S2, S7 and A1.
- `obgen` (`generator/`): seed normalisation, deterministic amplification, manifest with SHA-256 per file and
  engine-portable checksums. Determinism on the real seed: XS with 1 vs 8 workers, a 2 M-row slice with 4 vs 12
  workers, and tier S with 14 vs 3 workers produced identical SHA-256 for every file. Unit tests:
  `generator/tests/test_determinism.py`.
- Tier XS: 101,041 logs + 97,223 spans, 11.9 MB (above the 5 MB limit), so only `samples/xs/manifest.json` is in
  git. Tier S: 9,998,395 logs + 9,981,445 spans, 20 files, 1.12 GB, `samples/S.manifest.json`.
- Throughput of the generator was measured and extrapolated to 1 B and 10 B rows in the local evidence; it is a
  single-host task at those sizes.

## E7 ClickHouse

- Install: `bootstrap-host.sh` (downloads the three tgz assets, checks `.sha512`, runs `install/doinst.sh`; the
  server package needs the `configure` argument on Debian/Ubuntu to create the `clickhouse` user and systemd unit).
- Load: `INSERT ... SELECT ... FROM input('<schema>') FORMAT Parquet` per file (`ch-load.sh`), then
  `OPTIMIZE TABLE ... FINAL`. Counts and checksums equal to the manifest (table in E3).
- Settings: `system.settings WHERE changed` and `system.merge_tree_settings WHERE changed` are empty for the load
  sessions; settings the probe client passes (`default_format`, `output_format_json_quote_64bit_integers`) and the
  table setting `index_granularity` are `Production` tier. In 26.10 `system.settings` has 1,631 Production, 154
  Obsolete, 108 Experimental, 48 Beta and 15 PrivatePreview entries; the plan needs a tier check per run.
- Parts (tier S): logs 8 parts, 726 MB compressed / 9.5 GB uncompressed; spans 7 parts, 716 MB / 9.8 GB.

## E8 Telemetry

- `GET /_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker` at 1 Hz: all 30 samples succeeded. Fields:
  `os.cpu.percent`, load averages, memory; JVM heap, pools, GC (young, `G1 Concurrent GC`, old); 75 thread pools
  including `analytics_reduce`, `parquet_native_write`, `sql-worker`, `search`, `write`; `fs.io_stats` per device
  (read/write ops and KB, io_time); breakers including `analytics_backend_datafusion`.
- CloudWatch `AWS/ES`: 116 metrics with dimensions (`DomainName`, `ClientId`, `NodeId`), so per node, including
  `CPUUtilization`, `JVMMemoryPressure`, `NativeMemoryPressure`, `NativeRuntimeResidentMemory`,
  `ThreadpoolNativeSearchCPU*`, `DataFusionPlugin.IoRuntime.*`, `ReadIOPS`, `ReadThroughput`, `ReadLatency`,
  `IopsThrottle`, `ThroughputThrottle`; 196 at domain level, including `PPLRequestCount`,
  `PPLFailedRequestCountBy{Cus,Sys}Err`, `RemoteStorageUsedSpace`, `Shards.*`.
- Implication: the harness samples `_nodes/stats` per second (CPU, heap, GC, thread-pool queues and rejections,
  disk IO) and pulls CloudWatch per-node metrics per minute after each round; the ClickHouse side uses
  `system.asynchronous_metrics`, `system.metric_log` and host `/proc` sampling.

## E9 Teardown

- Order: delete the domain and terminate the host, wait for both, then delete the security groups (the domain's VPC
  ENIs are released asynchronously), the key pair, the IAM instance profile and role. The S3 bucket with samples,
  seeds, captures and the sort-bug repro set is kept.
- Results and duration of the domain deletion are recorded in the run's status file.

## Surprises

1. Template index sort on dotted `service.name` fails shards during load (see "Index sort bug"), and PPL counts on the
   red index return partial results without an error.
2. Every PPL/SQL result is capped at 10,000 rows without a truncation indicator.
3. `percentile` and `distinct_count` are approximate on OS-OPT; no exact variant was found.
4. `analytics.shard_bucket_oversampling_factor` defaults to 1.5 on this build.
5. No user-accessible way to clear caches or restart a node on OS-OPT.
6. `refresh_interval` below 10 s and `-1` are accepted.
7. PPL `like` is case-insensitive.
8. `_count` API is not supported.

## Blockers

1. AWS OTel template sort setting breaks shards (workaround: `obench-*` mappings with underscore field names).
2. No cold-start mechanism on OS-OPT (cold runs cannot be symmetric).

## Open questions (technical)

1. Which processor generation backs OR2 (and OM2) data nodes, and which EC2 type is the hardware match for ClickHouse?
2. Is there an exact percentile and an exact distinct count in PPL/SQL on OS-OPT, or a setting that makes them exact?
3. Can the 10,000-row result cap be raised (`plugins.query.size_limit`) on OS-OPT, and is there a truncation flag?
4. Is there a supported way to clear OS-OPT caches (block cache, DataFusion caches) or restart the search process
   between rounds?
5. Why do `RESTART_SEARCH_PROCESS` and `REBOOT_NODE` fail on an Optimized domain, and are they meant to be supported?
6. Is the index sort failure on dotted `service.name` a known defect, and is a fixed service software version planned?
7. What does `analytics.shard_bucket_oversampling_factor = 1.5` change for top-N exactness, and should official runs
   set it to 0?
8. Is the 10 s minimum refresh interval enforced anywhere, given that 5 s and -1 are accepted?
9. Does `store.size` include the Parquet files, the Lucene secondary index, both, or only the local copy of remote
   storage? How is storage per index measured for the size comparison?
10. Is `timechart` usable with a time field other than `@timestamp`, and which mapping is preferred for the
    benchmark (`@timestamp` vs `timestamp`)?

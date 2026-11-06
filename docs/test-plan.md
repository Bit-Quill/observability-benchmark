# Test Plan: OpenSearch Optimized engine vs open-source ClickHouse (observability)

Status: **DRAFT v0.2**. Decisions are numbered `D-xx` ([decisions.md](decisions.md)); open questions are `Q-xx`
([open-questions.md](open-questions.md)); `[PILOT Ex]` marks a proposal the pilot (`docs/pilot/`) confirms or changes.

## 0. Summary

| Item | Plan |
|---|---|
| Question | On the same hardware, how do the two systems compare on ingest, storage and query latency/throughput for observability logs and traces, and what does each cost per hour and per unit of work? |
| Systems | **OS-OPT**: Amazon OpenSearch Service, `OpenSearch_3.7`, engine mode `OPTIMIZED`, use case `OBSERVABILITY` (D-01). **CH**: ClickHouse `v26.10.2.103-stable`, official arm64 release, unmodified (D-03) |
| Hardware | 3 data nodes each: `or2.4xlarge.search` vs EC2 `r7g.4xlarge` (16 vCPU, 128 GiB), same gp3 per node, one AZ in us-west-2 (D-04, D-05, D-08; Q-01) |
| Data | Generated only: OpenTelemetry Demo 3.1.0 seed captured under Locust load, amplified by our deterministic generator `obgen`. Headline tier M = 1B log records + 1B spans over a fixed 7-day window (D-13, D-14) |
| Workload | 36 queries for 3 personas (SRE, APM, analyst), PPL on OS-OPT, ClickHouse SQL on CH, every answer checked before timing ([workloads.md](workloads.md)) |
| Tests | ingest, storage, serial latency (hot, first-run, cold), open-loop rate sweeps with p99 SLOs, queries under ingest, freshness lag (section 7) |
| Tuning | T0 documented baseline (headline, 3 rounds); T1 equal, time-boxed tuning within GA features (2 rounds) (D-18) |
| Statistics | 3 independent loads, client round-trip time, hierarchical bootstrap CIs on geomean ratios, explicit tie rule (section 10) |
| Cost | us-west-2 on-demand list prices (dated); price-performance per mix and per ingest (section 12) |
| Estimate | about 52 deployed hours, about **$720** AWS incl. 30% contingency, plus about $110 for the final reproduction run (section 13) |

## 1. Scope and non-goals

**In scope:** bulk ingest of logs and spans; storage footprint; single-query latency per persona query; sustained
query throughput at a latency SLO; query latency under concurrent ingest; time from ingest to visibility; cost and
price-performance; functional differences found while translating queries (reported as a capability table, not timed).

**Non-goals (and why):**

| Non-goal | Reason |
|---|---|
| ClickHouse Cloud or any ClickHouse-operated system | the comparison is open-source ClickHouse on the same EC2 hardware as the managed OpenSearch nodes; a different service would change hardware and software at once |
| Experimental/beta ClickHouse features, any non-GA setting | results must describe supported configurations (checked by gate G-11) |
| Relevance ranking, highlighting, pagination, PIT, vector, geo, DSL queries | not supported by OS-OPT (AWS docs, 2026-11-06); out of the persona workloads |
| Metrics signal (OTel metrics) | personas are covered by logs and traces; keeps the matrix small. Optional later |
| Multi-AZ availability, failover, upgrades | different durability models; not a performance question (Q-04) |
| Public datasets (ClickBench `hits`, TextBench, big5) | generated data gives both engines identical, reproducible bytes with known selectivity at every tier; public datasets fix scale and schema and are not OTel-shaped (D-13, Q-10) |
| Warm tier (OI2), UltraWarm, cold storage | hot tier only; CH has no equal managed tier |
| Generalisations about either product | results hold for this workload, hardware and configuration only |

## 2. Systems under test and version freeze

| | OS-OPT | CH |
|---|---|---|
| Product | Amazon OpenSearch Service, managed domain | open-source ClickHouse on EC2 |
| Version | `OpenSearch_3.7`, `--engine-mode OPTIMIZED --use-case OBSERVABILITY` (latest offered in us-west-2 on 2026-11-06) | `v26.10.2.103-stable`, commit `c6428ebcc39fdff48bb0f50e128b2078701901d5`, published 2026-10-24 |
| Install | `CreateDomain` via CDK | official arm64 `.tgz` assets from the GitHub release, SHA-512 verified against the release's `.sha512` files, installed unmodified |
| Recorded | `ServiceSoftwareOptions.CurrentVersion`, `GET /` (version, build hash), `_nodes/os,jvm` | `SELECT version()`, `system.build_options` (commit), asset SHA-512 |
| Freeze | `AutoSoftwareUpdateEnabled=false` (accepted at domain creation in the pilot, E1); off-peak window outside run hours; before every unit the gate G-01 checks `CurrentVersion` and `UpdateStatus`; a forced service update splits the runs: before and after are never pooled (D-02) `[PILOT E1]` | the lock file names tag, commit and SHA-512; G-01 checks `version()` |
| Alternative | another OS-OPT build supplied as an endpoint: the harness addresses OS-OPT only as an HTTPS endpoint + SigV4 identity, so either build works (Q-02) | `v26.8.34.13-lts` if a longer support horizon is preferred (D-03) |

Every run writes `versions.lock.json` (both versions, service software version, ClickHouse commit, asset hashes,
dataset manifest hash, catalog hash, plan hash). The report prints it.

## 3. Hardware parity and topology

### 3.1 Mapping

| | OS-OPT | CH | Equal? | How verified |
|---|---|---|---|---|
| Data nodes | 3 x `or2.4xlarge.search` | 3 x `r7g.4xlarge` | count, vCPU 16, memory 128 GiB | OS `_nodes/os` (`available_processors`, `mem.total`), `_cat/nodes`; CH `lscpu`, `/proc/meminfo`, `DescribeInstanceTypes` `[PILOT E1]` |
| Processor | OR2: assumed Graviton3 (r7g class), not documented | Graviton3 | **assumed** | Q-01 (blocking). The pilot domain does not expose the CPU model or architecture (E1); the service documentation does not state it. If OR2 is not Graviton3-class, the CH side moves to the matching EC2 family |
| Block storage per node | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s | yes | domain config / `DescribeVolumes`; CH `fio` (TC-ENV-02) |
| Durable copy | Parquet + Lucene files persisted to S3 by OR instances; local EBS holds the working copy | single copy on gp3, no replication | **no** | stated in every report; ablation not planned (D-06) |
| Cluster managers | 3 x `m7g.large.search` dedicated masters (Q-03) | none (no replication, no Keeper) | **no**, counted in cost only | domain config |
| Network placement | AWS-managed, inside our VPC subnet | same AZ, **no** cluster placement group (D-09) | as close as we can control | TC-ENV-03 `iperf3` client to CH; OS no-op round trip (TC-CAL-01) |
| Encryption | at rest (required for OR), node-to-node, HTTPS enforced | EBS encryption, HTTPS (port 8443) | yes | domain config; CH config dump |
| Client auth | SigV4 (IAM role) | password user over HTTPS | similar cost, measured | TC-CAL-01 no-op round trip on both (D-11) |
| Clients | 2 x `c7g.8xlarge` (one per SUT, swapped each round), same AZ, never on an SUT | same | yes | client host audit, saturation gate G-06 (D-10) |

**Not equal and stated in the report:** durable storage model (S3-backed vs single EBS copy), dedicated masters,
managed-service software and OS settings we cannot see or change, network placement we cannot control on the managed
side, and price (section 12).

### 3.2 Topology

| | OS-OPT | CH |
|---|---|---|
| Layout | 1 domain, single AZ, VPC access, 3 data nodes | 3 nodes, 3 shards, 0 replicas; `Distributed` tables over `*_local` MergeTree tables; DDL run on every node (no `ON CLUSTER`, no Keeper) |
| Indices / tables | `logs-otel-v1-<load>` and `otel-v1-apm-span-<load>`: primary shards = 3 (= data nodes, AWS guidance), replicas 0 (D-06) `[PILOT E2]` | `otel_logs`, `otel_traces` per load database `obench_<load>`; sharding key `cityHash64(TraceId)` (D-16) |
| Entry point | domain VPC endpoint (AWS balances across nodes) | driver round-robins the 3 nodes |
| Sort / layout | AWS OTel templates: `index.sort` by service name asc, timestamp desc; bloom filter on trace id | OTel exporter layout: `PARTITION BY toDate(...)`, `ORDER BY (ServiceName, TimestampTime, Timestamp)` (logs), `ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))` (spans), `tokenbf_v1` on `Body`, bloom filter on `TraceId` |

Both sides sort by service then time, so data locality for service- and time-filtered queries is comparable.

## 4. Datasets and volumes

Details: [data-generation.md](data-generation.md).

| Tier | Logs | Spans | Window | Use |
|---|---|---|---|---|
| XS | 100k | 100k | 1 h | unit tests, CI, committed sample |
| S | ~10M | ~10M | 24 h | pilot, smoke, compat checks, T1 tuning |
| **M** | **1.0B** | **1.0B** | **7 days, fixed end `2026-01-08T00:00:00Z`** | **headline** |
| L (optional) | 10B | 5B | 7 days | scale step TC-SCL-01, only if time and budget allow |

| Property | Rule |
|---|---|
| Source | OpenTelemetry Demo 3.1.0 (Astronomy Shop) under Locust at a fixed user count, captured with the collector `file` exporter (OTLP JSON) `[PILOT E6]` |
| Amplifier | `obgen`: seeded, keyed-hash ID remap, more pods/hosts/tenants, scripted incidents, fixed synthetic window |
| Canonical form | Parquet (zstd), fixed rows per file, `row_id` per row, manifest with SHA-256 per file; same bytes for the same seed regardless of worker count |
| Ingest | both engines load the **same Parquet files** from the clients: OS-OPT `_bulk` NDJSON in ~10 MB requests (AWS guidance for OR instances); CH `INSERT ... FORMAT Parquet` over HTTPS into the `Distributed` table (D-17) `[PILOT E3, E7]` |
| Identity check | after load: row count per index/table and `sum(xxHash64(row_id))`-style content checksum equal on both engines and equal to the manifest (gate G-03) |
| Dumps | generated files and manifests kept in `s3://<bucket>/datasets/<tier>/<seed>/`; seed capture kept as captured |

## 5. Personas and workloads

[workloads.md](workloads.md) and [queries/catalog/](../queries/catalog/): 36 queries (S1-S12 SRE/on-call logs,
A1-A12 developer/APM spans and cross-signal, L1-L12 analyst long-range). Each query has a fixed time window relative
to the dataset end time, a selectivity class, PPL text, ClickHouse SQL text and an answer-equivalence rule. A subset
(10 queries) is also written in OpenSearch SQL to detect PPL-vs-SQL artefacts (reported, not scored). Hot iterations
rotate literal values from seeded pools (D-20). Concurrency mixes: M-SRE, M-APM, M-MIX (section 7, workloads section 4).

## 6. Tuning tiers (same standard on both sides)

| Tier | OS-OPT | CH | Rounds | Published |
|---|---|---|---|---|
| **T0 documented baseline** (headline) | AWS OTel logs/traces templates as documented; refresh 10 s (default); 3 primaries, 0 replicas; service defaults | OTel collector ClickHouse exporter DDL (with its skip indexes); server defaults of the release; only settings needed to run (paths, listen address, TLS, users, memory limits as documented defaults) | 3 | yes |
| **T1 equal-effort tuning** | GA index settings at creation (`index.sort.*`, `index.parquet.*` encoding/compression/bloom filters), field types (`low_cardinality`, keyword vs text), shard count, bulk size, client concurrency, `analytics.shard_bucket_oversampling_factor` exact (0.0, D-32) | GA table and query settings (`ORDER BY`, codecs, skip indexes, `LowCardinality`, insert block size, parallelism settings) with `tier = 'Production'` only | 2 | yes, next to T0 |

T1 rules: one developer per system, same time box (1 working day each, on tier S, confirmed on M), changes only through
the documented settings above, every change logged with reason and evidence in `tuning/T1-<system>.md`, both logs
reviewed by the other developer before T1 runs. Query texts stay semantically identical; a query rewrite
is allowed only if it applies the same idea on both sides (e.g. a time filter added to both) and is logged.
`[PILOT E2, E7]` list which settings each side accepts.

## 7. Test cases

| ID | Test | Procedure (summary) | Primary metrics | Tier |
|---|---|---|---|---|
| TC-ENV-01 | CH host parity | compare host audits of the 3 CH nodes and the 2 clients (instance type, CPU, kernel, AMI, AZ) | pass/fail | all |
| TC-ENV-02 | CH storage baseline | `fio` 60 s seq/rand read/write on each CH data volume before load | IOPS, MiB/s within 10% across nodes | M |
| TC-ENV-03 | Network baseline | `iperf3 -P 8 -t 30` each client to each CH node | Gbps within 10% | M |
| TC-ENV-04 | CPU baseline | `sysbench cpu` 1 and 16 threads per CH node; move a node (stop/start) if > 3% slower, at most 3 times, because identical instance types can differ by several percent in CPU throughput | events/s | M |
| TC-CAL-01 | Driver floor | no-op round trip: OS-OPT signed `GET /`, CH `SELECT 1`; 1,000 requests each from both clients | p50, p99; difference reported | all |
| TC-VAL-01 | Answer equivalence | every catalog query with 3 literal sets on both engines, compare by its rule | match / approx / mismatch | S, M |
| TC-ING-01 | Bulk ingest | load tier M from the same Parquet; loader concurrency and batch size per system from the pilot sweep (rule: max rows/s with zero errors and client CPU < 70%; extend the grid when the best point is at its edge) `[PILOT E3]` | rows/s, MB/s, time to queryable (count equals manifest), time to settled (OS: no merges/refresh backlog; CH: `system.merges` empty), errors and 429s | M |
| TC-STO-01 | Storage | after settle: OS `_cat/indices` store size, `_stats`, managed storage (CloudWatch) `[PILOT E2]`; CH `system.parts` compressed/uncompressed bytes | bytes per row, compression ratio vs canonical Parquet and vs raw OTLP JSON | M |
| TC-SER-01 | Serial hot latency | per query: 3 warm-up (discarded), then hot iterations with rotating literals until 20 iterations or 120 s, minimum 5 | median, p90, p99 per query; geomean | M |
| TC-SER-02 | First-run latency | per query, new literal values never used on that load, after clearing documented caches on both sides | one value per query per round | M |
| TC-SER-03 | Cold latency | restart protocol of section 8, if symmetric `[PILOT E5]` | one value per query per round | M |
| TC-CON-01 | Rate sweep, M-SRE | open-loop Poisson arrivals, >= 7 steps from 10% to 150% of the capacity estimate, 60 s warm-up + 180 s per step, knee step repeated 3x | achieved rate, p50/p99, errors; **max rate at p99 <= 1 s** | M |
| TC-CON-02 | Rate sweep, M-APM | same | **max rate at p99 <= 2 s** | M |
| TC-CON-03 | Rate sweep, M-MIX (60% SRE, 30% APM, 10% light analyst) | same | **max rate at p99 <= 2 s** | M |
| TC-MIX-01 | Queries under ingest | steady ingest at 50% of the lower of the two TC-ING-01 rates, same absolute rate both sides, plus M-SRE at 50% of the lower of the two TC-CON-01 knees | query p99 vs TC-CON-01 at that rate; ingest lag; rejected writes | M |
| TC-FRS-01 | Freshness lag | 1 marker row/s for 10 min while TC-MIX-01 ingest runs; poll each marker until visible | lag p50/p99 (OS refresh is >= 10 s on OR instances by design; reported as documented behaviour) | M |
| TC-SCL-01 | Scale step (optional) | tier L, TC-SER-01 + TC-CON-03 only | ratio vs tier M | L |
| TC-CAP-01 | Capability table | queries or forms one side cannot express (e.g. PPL commands unsupported on OS-OPT; CH features that are not GA) | listed, not timed | all |

## 8. Cache, warm-up and cold protocol (symmetric)

| Temperature | OS-OPT | CH | Notes |
|---|---|---|---|
| Hot | repeated execution, literals rotated from the query's pool (D-20) | same | headline latency |
| First-run | `POST /<index>/_cache/clear` if accepted `[PILOT E5]`, then one execution with an unused literal set | `SYSTEM DROP QUERY CACHE`, `SYSTEM DROP MARK CACHE`, `SYSTEM DROP UNCOMPRESSED CACHE`, `SYSTEM DROP QUERY CONDITION CACHE` (whichever exist and are GA in 26.10 `[PILOT E5]`), then one execution with an unused literal set | page cache not dropped on either side |
| Cold | `StartDomainMaintenance RESTART_SEARCH_PROCESS` on every node, wait for green, one execution `[PILOT E5]` | restart `clickhouse-server` on every node, `sync; echo 3 > /proc/sys/vm/drop_caches`, wait healthy, one execution | runs only if E5 shows the OS-OPT restart is allowed, keeps the cluster green and leaves no data cached locally; otherwise TC-SER-03 is dropped and the report says why |

Result caches: CH query cache stays at its default (off unless requested per query); the query condition cache stays at
its default (on by default since 25.4) in T0 and is part of what rotation defeats. On OS-OPT any result or request cache stays
at the service default `[PILOT E5]`. A cache that makes a rotated literal answer from memory is detected by E5 and
reported.

## 9. Measurement

| Item | Rule |
|---|---|
| Primary latency | client-measured round trip: request start to last response byte, monotonic clock, keep-alive connections, uncompressed responses (so response decompression cost does not differ between clients) |
| Secondary | OS-OPT server time if the response has one `[PILOT E4]`; CH `system.query_log.query_duration_ms`, `read_rows`, `read_bytes`, `memory_usage` |
| Clocks | chrony on all EC2 hosts; client timestamps for all latencies; server times are never mixed with client times (server `took` is millisecond-granular and excludes client-side time) |
| Timeouts | 60 s per query in serial tests, 30 s in sweeps; a timeout counts as an error and is reported, never as a latency value |
| Errors | HTTP status, `_shards.failed > 0` or partial-result flags (an HTTP 200 can carry partial results after a timeout or breaker), PPL/SQL errors and 429 are counted per phase |
| Driver | open-loop scheduler that never sleeps longer than 50 ms in one wait, because a single long sleep overshoots by more than the 5 ms lateness limit at low rates; self-checks: scheduler lag p99 < 5 ms, client CPU p95 < 70% |
| Telemetry | CH nodes and clients: host metrics at 1 s; OS-OPT: `_nodes/stats` at 5 s and CloudWatch per-minute metrics `[PILOT E8]`; telemetry overhead < 1% CPU |
| Row limits | queries return at most 1,000 rows; OS `plugins.query.size_limit` checked so no answer is truncated `[PILOT E4]` |

## 10. Statistics

| Item | Rule |
|---|---|
| Rounds | T0: 3 rounds, T1: 2. Each round loads the dataset afresh into a new index/table name (a unique name per load means no load can read or drop another's data), so ingest gets 3 samples and query results include layout variance |
| Client swap | client A serves OS-OPT in odd rounds and CH in even rounds (crossover: client differences cancel across rounds) |
| Per query | median of hot iterations per round; reported median, p90, p99, min, max |
| Suite score | geometric mean of per-query OS/CH ratios of hot medians over queries that pass the answer gate on both sides; the per-query table is always shown next to it |
| Confidence | hierarchical bootstrap (resample rounds, then iterations), 10,000 resamples, 95% CI, for per-query and suite ratios |
| Tie rule | a difference is called only if the 95% CI excludes 1.0 and \|ratio - 1\| > max(5%, 2 x the round-to-round spread of that query); otherwise "no measurable difference" |
| Rate sweeps | max achieved rate whose p99 meets the SLO with errors < 0.1%; knee repeated 3x, median reported with min/max |
| Outliers | kept; explained from telemetry (GC, merges, throttling); never dropped silently |
| Re-runs | a unit is re-run only if a validity gate fails; the failed unit stays in the archive and the report lists it with the gate id |
| Extra round | if the round-to-round CV of per-query medians exceeds 10% for more than 20% of queries, a 4th round is added (time permitting) and reported |

## 11. Validity gates

| Gate | Threshold | Evidence |
|---|---|---|
| G-01 Versions as pinned | engine and service software versions equal `versions.lock.json`; no OS service update pending or in progress (`UpdateStatus`, `Processing=false`) | `compat/g01.json` per unit |
| G-02 Answers | every scored query `match`/`approx` in TC-VAL-01 of the same load | `validation.json` |
| G-03 Row identity | counts and content checksum per index/table equal the manifest on both engines | `load-check.json` |
| G-04 Cluster health | OS green, 3 data nodes, no relocating shards; CH all 3 nodes respond, no readonly replicas, `system.merges` empty at phase start | `health-*.json` |
| G-05 Host parity (CH) | TC-ENV-01..04 pass; host audit before each unit equals the qualified audit outside volatile fields (microcode and memory-derived kernel values can differ legitimately) | `env/qualified/` |
| G-06 Client not saturated | client CPU p95 < 70%, scheduler lag p99 < 5 ms, no client network allowance exceeded | client telemetry |
| G-07 Errors | serial: 0 errors on scored queries; sweeps: < 0.1% per step; any 429 or circuit-breaker response is counted and reported, never retried silently | `requests.parquet` |
| G-08 No restart | CH process start time and OS node ids unchanged during a phase that restarts nothing | `matrix-step.json` |
| G-09 Raw data archived | run directory copied to S3 with sizes and SHA-256 checked before the next unit | `ARCHIVE-CHECK.json` |
| G-10 Telemetry present | telemetry files cover the phase with < 1% gaps | telemetry |
| G-11 GA only (CH) | every non-default setting in use has `tier = 'Production'` in `system.settings` / `system.merge_tree_settings`; no `allow_experimental_*` / `allow_beta_*` set | `compat/g11.json` |
| G-12 Raw data outside git | results and raw run data live in the results archive (S3), never in git: raw data is large and must stay immutable once archived; CI rejects result files in the repository | CI, `ARCHIVE-CHECK.json` |

A unit that fails a gate is kept and marked `invalid` with the gate id; it is excluded from scoring and listed.

## 12. Cost model

List prices, us-west-2, on-demand, recorded with their date in every report. Source: AWS Price List API
(`AmazonES` and `AmazonEC2` offer files); OpenSearch prices below read on 2026-11-06; EC2 prices are
**estimates to be re-read when the plan is frozen**.

| Item | OS-OPT $/h | CH $/h | In price-performance? |
|---|---|---|---|
| Data nodes | 3 x $1.602 = $4.806 | 3 x $0.8568 = $2.570 (estimate) | yes |
| Dedicated masters | 3 x m7g.large.search, about $0.14 = $0.42 (estimate) | none | yes (Q-03) |
| gp3 1,000 GB / 6,000 IOPS / 500 MiB/s per node | 3 x $0.233 = $0.70 ($0.122/GB-mo, $0.008/IOPS-mo, $0.064/MiBps-mo above the baseline) | 3 x $0.152 = $0.46 ($0.08, $0.005, $0.04, estimate) | yes |
| Managed storage (S3-backed) | $0.024/GB-mo x stored GB (about $0.01/h at 300 GB, estimate) | n/a | yes |
| **SUT total** | **about $5.94** | **about $3.03** | |
| Clients 2 x c7g.8xlarge | about $2.32 total (estimate) | shared | no (same for both) |
| S3 datasets, data transfer in-AZ, CloudWatch | small | small | no |

Metrics: `$/h` per SUT; **queries per dollar at SLO** = max SLO rate (TC-CON) x 3,600 / SUT $/h; **ingest $ per
billion rows** = SUT $/h x load hours / billions of rows; **storage $/month** for the M tier at list prices; serial
cost per query = hot median x SUT $/s (informational). The report states that the hardware is the same and the hourly
price is not (managed-service price vs EC2 price). Reserved/Savings Plan prices are out of scope
(Q-07).

## 13. Run matrix and estimates

Durations are estimates scaled from single-node runs of both engines on similar hardware, to be replaced by pilot measurements
`[PILOT E3, E6]`. OS-OPT and CH run in parallel on their own clients.

| Step | OS-OPT h | CH h | Notes |
|---|---|---|---|
| Deploy, qualify (ENV, CAL), compat, S smoke | 3 | 2 | pilot domain (3 x or2.xlarge) was Active about 13 min after create (E1); larger sizes not yet measured |
| Data generation tier M (once) | 2 (shared) | | 2B rows on 1 c7g.8xlarge, estimate `[PILOT E6]` |
| T0 round x 3: load M (OS ~3.7 h at an assumed 150k docs/s; CH ~0.6 h at an assumed 1M rows/s), settle, validate, serial (~1.2 h), sweeps (~1.5 h), under-ingest + freshness (~0.7 h) | 3 x 7.1 = 21.3 | 3 x 4.0 = 12 | CH hosts stopped while idle |
| T1 tuning time box (tier S, then one M check) | 8 | 8 | |
| T1 round x 2 | 2 x 7.1 = 14.2 | 2 x 4.0 = 8 | |
| Report, archive, teardown | 1 | 1 | |
| **Total deployed hours** | **about 52** | **about 33** | |

| Cost item | $ (estimate) |
|---|---|
| OS-OPT SUT 52 h x $5.94 | 309 |
| CH SUT 33 h x $3.03 | 100 |
| Clients 2 x 52 h x $1.16 | 121 |
| Data generation, S3, CloudWatch | 25 |
| Subtotal | 555 |
| **With 30% contingency** | **about 720** |

Final reproduction run (execution plan P4): fresh deploy from the reproducibility package, one T0 round,
about 9 h and $110; its results must fall inside the T0 CIs or the difference is reported.
Optional TC-SCL-01 (tier L): about +30 h OS-OPT and +$250.

## 14. Reporting rules

1. Every number traces to a raw file in the archive; the report embeds paths and the query used.
2. All queries are shown per query; no aggregate without the per-query table. Failed or excluded queries are listed with reasons.
3. Language is factual and neutral; every claim of a difference passes the tie rule (section 10); results are stated as
   specific to this benchmark and these conditions.
4. Conditions are stated: versions, instance types, region, AZ, storage, tier, dataset seed, what is not equal (section 3.1).
5. Anomalies, invalid units and re-runs are reported with their gate ids.
6. The report links public benchmarks that include both systems, e.g. ClickBench (https://benchmark.clickhouse.com/),
   and the AWS blog benchmark of the Optimized engine.
7. Results and raw run data live in the results archive, never in the repository (G-12).

## 15. Acceptance criteria ("benchmark complete")

| # | Criterion |
|---|---|
| 1 | Test plan frozen: its hash is recorded in `versions.lock.json` of every run |
| 2 | T0: 3 valid rounds per system for TC-ING-01, TC-STO-01, TC-SER-01/02, TC-CON-01..03, TC-MIX-01, TC-FRS-01 (TC-SER-03 if feasible) |
| 3 | T1: 2 valid rounds per system for the same tests |
| 4 | Every scored query passes G-02 in every round it is scored; exclusions listed |
| 5 | All gates evaluated and published per unit; no unexplained invalid unit |
| 6 | Archive complete in S3 with checksums; environment torn down; spend reported against the estimate |
| 7 | Report, reproducibility package (configs, versions incl. CH tag + commit, generator, seed, queries, harness, instructions) and blog abstract delivered |

## Appendix A. T0 configuration baseline

| Side | Item | T0 value | Source |
|---|---|---|---|
| OS-OPT | logs index template | AWS OTel logs template (Developer Guide, optimized-log-analytics-mappings, read 2026-11-06), index pattern `logs-otel-v1-*` | `schemas/opensearch/` `[PILOT E2]` |
| OS-OPT | traces index template | AWS OTel traces template, index pattern `otel-v1-apm-span-*` | `[PILOT E2]` |
| OS-OPT | shards / replicas / refresh | 3 / 0 / 10 s | D-06, AWS OR guidance |
| OS-OPT | `analytics.shard_bucket_oversampling_factor` | 0.0 (documented exact mode). The pilot domain reports a default of 1.5 on service software `OpenSearch_3_7_R20261023-P2` while the docs say 0.0 (pilot E1, 2026-11-06); T0 sets 0.0 explicitly so top-N answers are exact, logged as a T0 deviation (D-32) `[PILOT E4]` | AWS docs; pilot E1 |
| CH | tables | OTel collector exporter DDL as `*_local` + `Distributed` | `schemas/clickhouse/` `[PILOT E7]` |
| CH | server config | release defaults; `listen_host` private IP; HTTPS 8443; users with password; `max_server_memory_usage_to_ram_ratio` default | `infra/` |
| CH | insert | `async_insert=0` per load session (default on since 26.2; set off so loads are synchronous on both sides), Distributed foreground insert `[PILOT E7]` | ClickHouse 26.2 release notes |
| Both | percentile / distinct functions | per workloads.md section 3 equivalence classes | D-25 |

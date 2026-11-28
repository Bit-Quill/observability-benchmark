# Test plan: OpenSearch Optimized engine and open-source ClickHouse for observability

This plan gives the procedures, gates and numbers of the benchmark. The [test strategy](test-strategy.md) explains
why each test exists and how fairness is protected, the [workloads](workloads.md) hold the queries, the
[glossary](glossary.md) defines the labels, and the [decision log](decisions.md) gives the reason behind a rule
(`D-xxx`). `Ex` names an experiment of the functional [pilot](pilot/pilot-report.md).

## 0. Summary

The plan does not depend on one version or region: a campaign spec pins them. The pins below are those of the
published campaigns `p1-os39-np2` (W1) and `p1-os39-np2-w2` (W2), with results in `results/p1-os39-np2/`.

| Item | Plan, with the published pins |
|---|---|
| Question | On the same hardware, how do the two systems compare on query latency for observability logs and traces, and on storage, ingest, throughput and cost? Priorities: serial query latency P0, storage P1, ingest and throughput P2, scenarios P3 ([test strategy section 7](test-strategy.md#7-priorities)). |
| Systems | OS-OPT: Amazon OpenSearch Service with the Optimized engine (engine mode `OPTIMIZED`, use case `OBSERVABILITY`). Published: `OpenSearch_3.9`, service software `OpenSearch_3_9_R20261119-P2`. CH: open-source ClickHouse, official arm64 release, unmodified. Published: `v26.10.5.57-stable`. |
| Hardware | 3 data nodes per system: `or2.4xlarge.search` and EC2 `r8g.4xlarge` (16 vCPU, 128 GiB), the same gp3 volume per node, one AZ. Published: topology `headline-v2-euw1`, eu-west-1, AZ ID `euw1-az2`. |
| Data | Generated OpenTelemetry data: a captured OpenTelemetry Demo seed, amplified by the deterministic generator `obgen`. W1 tier M: 1 B log records and 1 B spans over 7 days. W2 tier M: 1 B container log rows. |
| Queries | W1: 44 scored queries (`Q1`-`Q44`) and the unscored request-path reference `Q0`, PPL on OS-OPT and ClickHouse SQL on CH. W2: 19 scored queries (`W01`-`W19`). Every answer is checked before timing. |
| Configuration | T0, the documented baseline of each system. Published: both OpenSearch index caches off; ClickHouse `use_query_condition_cache = 0` and `enable_filesystem_cache = 0` on every timed query; `search.concurrent.max_slice_count` equal to the data nodes' processor count (16). |
| Tests | Setup checks, ingest, storage, answer checks, serial latency (hot, first-run), the A/A noise floor, time-range scaling; throughput, scenario and soak tests are defined and supported (section 7). |
| Statistics | Client round-trip time, hierarchical bootstrap intervals on the ratios, an A/A noise floor and a tie rule (section 10). |
| Cost | On-demand list prices of the stack's region, from the topology (section 12). |

## 1. Scope and non-goals

In scope: single-query latency of every query (hot and first-run), the answer checks and the capability table;
storage; bulk ingest; throughput at a latency target, with and without concurrent writes; dashboards and alert rules;
fields parsed from log bodies at query time; latency growth with time range and data volume; latency under ingest and
next to heavy queries; time from ingest to visibility; stability over hours; behaviour at limits; cost.

| Non-goal | Reason |
|---|---|
| ClickHouse Cloud or any other managed ClickHouse | The comparison is open-source ClickHouse on the same EC2 hardware as the managed OpenSearch nodes. Another service would change hardware and software at once. |
| Experimental or beta ClickHouse features | Results must describe supported configurations (gate G-11). |
| Relevance ranking, highlighting, pagination, point in time, vector, geo, DSL queries | Not supported by OS-OPT; not part of the observability workloads. |
| OpenTelemetry metrics | Logs and traces cover the use cases and keep the matrix small. |
| Multi-AZ availability, failover, upgrades | Different durability models; not a performance question. |
| Public datasets (ClickBench `hits`, big5) | Generated data gives both systems identical, reproducible bytes with known selectivity at every tier. Public datasets fix scale and schema and are not OpenTelemetry-shaped. |
| Warm or cold storage tiers | Hot tier only; ClickHouse has no equal managed tier. |
| Out-of-order and late data | Both loaders send files in time order. Late data needs its own generator model. |
| Statements about either product in general | Results hold for this workload, hardware and configuration only. |

## 2. Systems under test and version pinning

| | OS-OPT | CH |
|---|---|---|
| Product | Amazon OpenSearch Service, managed domain | open-source ClickHouse on EC2 |
| Version | the managed engine version named by the campaign (`pins.os_engine_version`), created with `--engine-mode OPTIMIZED --use-case OBSERVABILITY`; the service software build named by `pins.os_service_software` | the release tag named by `pins.ch_tag` |
| Install | the deploy creates the domain | official arm64 `.tgz` assets of the release, SHA-512 verified, installed unmodified |
| Recorded | `ServiceSoftwareOptions.CurrentVersion`, `GET /`, `_nodes/os,jvm,process`, `_cluster/settings?include_defaults` | `SELECT version()`, `system.build_options`, asset SHA-512 |
| Freeze | `AutoSoftwareUpdateEnabled=false` at creation; before every unit G-01 checks the service software and that no update is pending. Runs before and after a forced update are never pooled. | G-01 checks `version()` |
| Other builds | the harness addresses OS-OPT only as an HTTPS endpoint with a SigV4 identity, so another build or an external domain can be measured | another release tag |

Every run writes `versions.lock.json`: both versions, the service software, the ClickHouse release, asset hashes,
and the hashes of the dataset manifest, the query catalog and the plan. The report prints it.

## 3. Hardware parity and topology

### 3.1 Mapping

| | OS-OPT | CH | Equal? | How verified |
|---|---|---|---|---|
| Data nodes | 3 x `or2.4xlarge.search` | 3 x `r8g.4xlarge` | count, 16 vCPU, 128 GiB | OS-OPT `_nodes/os,jvm`, `_cat/nodes`; CH `lscpu`, `/proc/meminfo`, `DescribeInstanceTypes`. OS-OPT masks the CPU model and architecture (E1). |
| Processor | assumed Graviton4 (r8g class); not documented | Graviton4 (Neoverse-V2) | assumed | The report says "assumed". If OR2 is another class, CH moves to the matching EC2 family. |
| Block storage per node | gp3 1,000 GiB, 9,000 IOPS, 1,000 MiB/s | the same | yes | domain configuration, `DescribeVolumes`; CH `fio` (TC-ENV-02) |
| Durable copy | Parquet and Lucene files persisted to S3; local EBS holds the working copy | a single copy on gp3, no replication | no | stated in every report |
| Cluster managers | 3 x `m7g.large.search` dedicated cluster manager nodes | none (no replication, no Keeper) | no; counted in cost only | domain configuration |
| Network placement | managed, inside the stack's VPC subnet | same AZ, no cluster placement group | as close as can be controlled | TC-ENV-03; TC-CAL-01 |
| Encryption | at rest, node-to-node, HTTPS enforced | EBS encryption, HTTPS | yes | domain configuration; CH configuration |
| Client authentication | SigV4 | password over HTTPS | similar cost, measured | TC-CAL-01 |
| Clients | 2 x `c7g.8xlarge`, same AZ, never on a system under test | the same | yes | host audit (TC-ENV-01), gate G-06 |

Not equal, and stated in the report: the durable storage model, the dedicated cluster manager nodes, how each schema
keeps attributes (section 3.2), managed software and OS settings that cannot be seen or changed, network placement on
the managed side, and price (section 12).

### 3.2 Topology

A stack is one copy of a topology of `infra/deploy/topologies.yaml`: the OS-OPT domain, three ClickHouse hosts and
two clients. `headline-v2-euw1`, the published topology, is the one of section 3.1; `headline` has the same instance
types with gp3 at 6,000 IOPS and 500 MiB/s; `smoke` and `dev` are smaller.

| | OS-OPT | CH |
|---|---|---|
| Layout | 1 domain, single AZ, VPC access, 3 data nodes, 0 replicas | 3 nodes, 3 shards, 0 replicas; `Distributed` tables over `*_local` MergeTree tables; DDL run on every node (no `ON CLUSTER`, no Keeper) |
| Entry point | the domain's VPC endpoint | the driver sends to the 3 nodes in turn |
| W1 logs | index `obench-logs-<load>`, 6 primary shards, composite format (Parquet primary, Lucene secondary), sorted by `@timestamp`, then `service_name`, both ascending (D-273) | ClickStack's `otel_logs` in `obench_<load>_cs`: `PARTITION BY toDate(Timestamp)`, `ORDER BY (toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)`, text index `idx_lower_body` on `lower(Body)` |
| W1 spans | index `obench-spans-<load>`, 6 primary shards, sorted by `service_name`, `span_name`, then `timestamp`, ascending (D-266), the order of ClickStack's key | ClickStack's `otel_traces`: `ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))`; sharding key `if(TraceId = '', rand(), cityHash64(TraceId))` |
| W2 | index `obench-w2-<load>` (`schemas/opensearch/w2/`): sorted by `timestamp`, the message indexed for documents only, Parquet ZSTD level 3 | table `obench_<load>_w2` (`schemas/clickhouse/w2/`), `ORDER BY (timestamp)` |

OS-OPT layouts. A job selects the OS-OPT index layout with `params.os_logs_layout` and `params.os_spans_layout`
(`harness/obench/oslayout.py`, `harness/obench/osspans.py`). The published W1 campaign uses:

- `ch-exact-np` for the logs (`schemas/opensearch/chexact/obench-logs-chexact-np-index.json`): one index with the
  ch-exact mapping. It indexes the fields ClickStack's `otel_logs` indexes and keeps every other field as a Parquet
  column only. The body uses a tokenizer that splits on ASCII non-alphanumerics and lower-cases, as ClickHouse's text
  index on `lower(Body)` does. `severity.text` is indexed, as OpenSearch indexes a keyword by default.
  `attributes.session.id` and `resource.attributes.service.name` are not indexed: an indexed filter field makes the
  scan take a path that loses the time-range pruning. No ingest pipeline runs.
- `improved-np` for the spans (`schemas/opensearch/improved/obench-spans-improved-np-index.json`): the index set of
  ClickStack's `otel_traces`, sorted as above, with no ingest pipeline, no `span_name.text`, and
  `resource_attributes.rum.sessionId` and `span_attributes.http.route` not indexed.

The other layouts are `single` (the default, `schemas/opensearch/obench-logs-index.json` and
`obench-spans-index.json`), `daily` (one index per UTC day behind an alias), `ch-exact` (with an ingest pipeline that
fills six attribute arrays) and `improved` (spans with a pipeline). Both report views compare, field by field, what
each system indexes.

Index caches. The OS-OPT cache policy is the job's `params.os_index_caches`. With `off` (the published runs), every
OS-OPT index the run creates has `index.requests.cache.enable` and `index.queries.cache.enabled` false. The
ClickHouse policy is the job's `params.ch_query_settings`: in the published runs, every timed query is sent with
`use_query_condition_cache = 0` and `enable_filesystem_cache = 0`. The data and index block caches of both systems stay on. Both views list both systems'
caches as read live.

Cluster settings. The benchmark sets no OS-OPT cluster setting. G-14 records the tracked settings with their source
before every OS-OPT unit. Every run expects `search.concurrent.max_slice_count` equal to the data nodes' processor
count (16 on `or2.4xlarge.search`) and halts before its first unit otherwise; the domain's owner sets it. The shard
pre-filter `analytics.query.pre_filter_shard_size` is the domain's own value, read before the run and before every
OS-OPT unit.

Schema differences. The OS-OPT indexes have one typed field per attribute key, where ClickHouse reads `Map` columns.
OS-OPT is compared with ClickHouse on the ClickStack tables. Files arrive in time order on both systems, so time
filters can prune on both. The verbatim AWS OpenTelemetry index templates, which sort on the dotted `service.name`,
failed primaries during bulk load on the pilot's build; every W1 run re-tests them on the build under test (G-15)
and the report states the result.

## 4. Datasets and volumes

Details: [data generation](data-generation.md).

| Tier | W1 logs | W1 spans | W2 rows | Window | Use |
|---|---|---|---|---|---|
| XS | 10,006,642 | 9,975,987 | 1,000,000 | 7 days, same end | quick mode, published run |
| S | 100,116,080 | 99,969,540 | 100,000,000 | 7 days, same end | quick mode, smoke, published run |
| M | 1,001,747,257 | 999,936,151 | 1,000,000,000 | 7 days ending `2026-01-08T00:00:00Z` | headline, published run |
| L (optional) | 10 B | 5 B | | 7 days | scale step TC-SCL-02 |

Each campaign pins every tier by the SHA-256 of its manifest (`dataset.pins`).

| Property | Rule |
|---|---|
| Source | OpenTelemetry Demo 3.1.0 under Locust load, captured with the collector `file` exporter (OTLP JSON) (E6). |
| Amplifier | `obgen` ([generator README](../generator/README.md)): seeded, keyed-hash ID remapping, more pods and hosts, scripted incidents, a fixed synthetic window, planted text pools, several log body formats (key=value access lines, JSON, plain text) and pod churn. |
| Canonical form | Parquet (ZSTD), a fixed number of rows per file, a manifest with the SHA-256 of every file. The same seed gives the same bytes on any host and worker count. Files in time order. |
| Ingest | Both systems load the same Parquet files from the clients. OS-OPT: `_bulk` NDJSON in requests up to 10 MB, or the pre-built bodies of tier M ([operations](operations.md) section 7). ClickHouse: `INSERT ... SELECT ... FROM input(...) FORMAT Parquet` into each `Distributed` table. |
| Row check | After each load (G-03): per signal, the row count per group (service, day and severity for logs; service, day and status for spans), distinct trace ids, first and last timestamp, and value totals, equal on both systems to the values computed from the Parquet files. OS-OPT has no `_count` API, so the check runs in PPL `stats`. |
| Storage | Generated files and manifests are kept in `s3://<bucket>/datasets/`. |

## 5. Workloads

The queries, their levels, use cases, windows, parameter pools and equivalence rules are in
[workloads](workloads.md) and [`queries/catalog/queries.yaml`](../queries/catalog/queries.yaml).

- W1 merges the persona suites S, A and L, the OTel logs PPL query set v1.2 and the engine test queries into 44 scored
  queries, from level 1 (filter and fetch) to level 9 (join), and `Q0`, which runs and is reported but is in no score.
  Results are scored per level and per use case (section 10).
- W2 has 19 queries over one table. Its headline is the geometric mean of `W01`-`W19`; it never pools with W1.
- Every query has a fixed time window relative to the dataset end, PPL and ClickHouse SQL texts and an answer
  equivalence rule. Some queries also have an OpenSearch SQL text, reported and not scored.
- Every W1 serial and validation execution of a load has a time window of its own, so no text repeats on the load.
  Parameters whose rows exist only at some times (trace ids, pods) come from pools valid for the execution's window.
  W2 texts have no time window and repeat; both result caches are off for W2 (section 3.2).
- Every W1 query returns fewer than 1,000 rows on tier M, except `Q6`, which returns exactly 1,000.
- Throughput tests use the mixes M-SRE, M-APM, M-MIX and M-Q; TC-DSH-01 and TC-ALR-01 use dashboard and alert sets
  ([workloads](workloads.md) section 4).

### 5.1 Quick mode

`plans/quick.yaml` runs every test of the headline plan once on tier XS or S (`obench run --tier`), about a minute
per test: serial passes of 1 warm-up and 2 hot iterations, sweeps of 3 steps of 15 s, a 60 s soak, 2 dashboard and
alert steps, 2 windows. Each test has a time budget; a unit that runs past 3 times its budget fails and the run goes
on. Quick mode checks the whole framework end to end. Its report says "QUICK MODE: functional check, not for
comparison", no number from it is compared or published, and gates that need full-size data are not applicable.

## 6. Tuning tiers

| Tier | OS-OPT | CH | Published |
|---|---|---|---|
| T0 documented baseline (headline) | the index bodies of section 3.2 and Appendix A; refresh interval at the default; 0 replicas; service defaults, including settings the service does not let customers change, recorded by G-14 | ClickStack's table DDL as published; the release's server defaults; only the settings needed to run (paths, listen address, TLS, users) | yes |
| T1 equal-effort tuning | GA index settings at creation (`index.sort.*`, `index.parquet.*`), field types, shard count, time-based indices, refresh interval, bulk size, client concurrency | GA table and query settings (`ORDER BY`, codecs, skip indexes, `LowCardinality`, `MATERIALIZED` columns, insert block size, parallelism) with `tier = 'Production'` only | defined, not run |

T1 rules. No person or model picks the tuned settings. `plans/T1-candidates.yaml` lists, per system, the T0 baseline
and the same number of candidates, each a documented setting from the table above with its reason, and the selection
rule. The file is committed before any candidate runs. Layout candidates change the stored layout; load candidates
change only how the load runs. The campaign `tune` job first creates every candidate's indexes and tables empty and
drops them; a refused setting is recorded and excludes its candidate. It then runs one trial per slot on one stack
(`plans/T1-trial.yaml`: TC-ING-01 at the frozen loader setting, TC-STO-01, TC-VAL-01 and TC-SER-01 on tier M; slot
k loads candidate k of both systems, slot 0 the baselines) and applies the rule:

| Rule part | Value |
|---|---|
| Objective, layout candidate | geometric mean of the TC-SER-01 hot p50 over the queries that passed TC-VAL-01 in the baseline trial |
| Objective, load candidate | TC-ING-01 scored rows/s |
| Hard constraints | every unit of the trial valid; every baseline-scored query still passes TC-VAL-01 with at least 5 hot samples without errors; stored bytes at most 10% above the baseline; a layout candidate's ingest at most 10% below the baseline; a load candidate's query objective at most 5% above the baseline |
| Minimum gain | 5% better than the baseline objective |
| Tie-break | gains within 1 point of the best: lower stored bytes, then the order of the file |
| Result | per system the best layout candidate and the best load candidate, applied together; if none qualifies, the T0 settings stay and the record says so |

A failed trial is recorded and excludes its candidates (one automatic resume after an infrastructure stop, never a
rerun). The frozen selection record is archived with the run, and both T1 rounds load with it. Query texts stay
semantically identical; a rewrite is allowed only if it applies the same idea on both systems and is logged.

## 7. Test cases

| ID | Test | Procedure (summary) | Primary metrics | Tier |
|---|---|---|---|---|
| TC-ENV-01 | CH host parity | Compare the host audits of the 3 ClickHouse nodes and the 2 clients: instance type, CPU, kernel, image, AZ. | pass/fail | all |
| TC-ENV-02 | CH storage baseline | `fio` 60 s sequential and random read and write on each ClickHouse data volume before the load. | IOPS and MiB/s within 10% across nodes | M |
| TC-ENV-03 | Network baseline | `iperf3 -P 8 -t 30` from each client to each ClickHouse node. | Gbps within 10% | M |
| TC-ENV-04 | CPU baseline | `sysbench cpu` with 1 and 16 threads on each ClickHouse node; replace a node (stop and start) that is more than 3% slower, at most 3 times. | events/s | M |
| COMPAT | Version and settings check | Before any measurement on a stack: both systems report the pinned versions and settings (G-01), ClickHouse runs Production-tier settings only (G-11), the OpenSearch query settings are readable and unchanged (G-14), and no service update is pending. A mismatch stops the round. W1 runs also re-test the AWS index templates (G-15). | pass/fail | all |
| TC-CAL-01 | Driver floor | After the load. A no-op round trip (OS-OPT signed `GET /`, ClickHouse `SELECT 1`): 1,000 requests on a pooled connection and at least 20 on a new connection, from the client that drives that system. Cross-check: three light queries timed 100 times by `curl`, then by the driver, then by `curl` again, each pass on texts of its own. | p50, p99; driver minus `curl` median; the driver agrees unless its median is above the slower `curl` median by more than max(5%, 1 ms); a failed cross-check request ends the unit with an error | all |
| TC-CAL-02 | Query-path floor (unscored) | After the load, sequential on a kept connection: (1) the no-op of TC-CAL-01, 1,000 times; (2) a query-engine no-op (OS-OPT `POST /_plugins/_sql` with `SELECT 1`, ClickHouse `SELECT 1`), 1,000 times; (3) `Q0`, 100 timestamps of a 10-hour window: the same text 100 times, then 1,000 executions with a window of their own. Every answer of `Q0` is checked. | per system and kind p50, p90, p99, n and errors; the p50 differences kind 2 - kind 1 and kind 3 - kind 2; never in a score, the tie rule or a halt | all |
| TC-VAL-01 | Answer equivalence | Every query with 3 literal sets, each on a window of its own, on both systems, compared by the query's rule; percentiles and distinct counts against the exact ClickHouse reference of the load; row counts and join right-side sizes recorded (G-13); the generator invariants checked on the loaded data (G-17); every response body kept. | match / approx / mismatch | all |
| TC-VAL-02 | Answer check over every parameter set | The TC-VAL-01 comparison for every query over the 12 literal sets the timed tests use, right after TC-VAL-01 and before any timed test, read-only. A query empty on both systems in more than 25% of its literal sets is not scored (G-20). An archived unit can be compared again offline (`obench.revalidate`) when a rule changes. | match / approx / mismatch per query and literal set | all |
| TC-ING-01 | Bulk ingest | Load the tier from the same Parquet files, one system at a time, from both clients, at the loader setting frozen in the campaign. The loader setting comes from a full-size sweep per system (`obench ingest-sweep`): each step loads scratch targets for 2 min ramp + 10 min steady; the rule takes the highest rows/s with zero item errors and client CPU under 70%, and extends the grid while the best point is at its edge. OS-OPT bulks stay at 10 MB: every `_bulk` waits a fixed time for the translog upload to the remote store, so throughput is about bulks in flight x documents per bulk / per-bulk wait until the data nodes saturate; the wait is measured and reported. Every OS-OPT load is a full bulk load (the Optimized engine refuses manual snapshot repositories). The run drops indexes and tables an earlier run left under the round's names, and records every live schema after the load. | rows/s, MB/s (aggregate and per target), bulk latency and the OS-OPT per-bulk wait, time to queryable, time to settled (no merge running and a stable segment or part count over two polls), errors and 429s, client and engine CPU | all |
| TC-ING-02 | Bulk ingest, JSON documents on every system (optional, not scored) | Load ClickHouse from the same JSON documents OS-OPT receives: the rows of each OS-OPT `_bulk` body as one `INSERT ... FORMAT JSONEachRow`, at OS-OPT's frozen loader setting, into a scratch database that G-03 checks and that is then dropped. A post-plan on a round's stack and load (`plans/ing02-*.yaml`). | rows/s and $ per billion rows of OS-OPT NDJSON, ClickHouse JSON and ClickHouse Parquet; JSON / Parquet and OS-OPT / ClickHouse JSON | M, S |
| TC-STO-01 | Storage | After merges settle (or the G-04 settle limit; the wait is recorded), read-only, exact bytes. OS-OPT: `_cat/indices` and `_stats` store and document counts, segment counts and sizes, `_cat/allocation` per data node, the PPL row count, and the CloudWatch `RemoteStorageUsedSpace` (best effort, in no ratio). ClickHouse, per node: active `system.parts` bytes on disk, compressed and uncompressed data, secondary index and mark bytes, `system.tables` totals, `count()`. The dataset's Parquet bytes and rows. | bytes per row on each system and in Parquet; OS-OPT / CH on disk; cross-checks that the values agree; the unit fails when a size cannot be read or rows differ from the dataset | all |
| TC-SER-01 | Serial hot latency | Per query: 10 warm-up executions, recorded as the warm-up curve and not scored, then hot iterations with rotating literals until 20 iterations or 120 s, at least 5. Every execution, warm-up included, has a window of its own. The query order is a seeded permutation per round. | median, p90, p99 per query; geometric mean per level, per use case and overall; warm-up curve | all |
| TC-SER-06 | Over-limit queries (unscored) | After TC-SER-01: each query that timed out at 60 s on either system in TC-SER-01 or TC-SER-02 runs 1 warm-up and 3 timed executions on both systems with a 300 s limit, on literals of its own. An execution still over 300 s is recorded as ">300 s". Errors and refusals are not probed. | per query and system the median of the 3, shown beside the excluded query; used by the sensitivity reading only, never in a score | all |
| TC-SER-04 | Serial hot latency, ClickHouse query condition cache off | After TC-SER-01, the TC-SER-01 procedure on ClickHouse only, with `use_query_condition_cache = 0` on every query and texts of its own. A check, not scored. | as TC-SER-01, per query; ratio to TC-SER-01 | all |
| TC-AA-01 | A/A noise floor | Round 1 only: a fixed set of queries (20 in W1, all 19 in W2) runs the TC-SER-01 procedure twice back to back on the same system and load. | per-query drift between the passes; its p90 enters the tie rule (section 10) | all |
| TC-SER-02 | First-run latency | After each fresh load and TC-VAL-01: the first execution of each query with a literal set never used on that load. No cache-clear command on either system. | one value per query per round | all |
| TC-SER-03 | Cold latency | Not run on the tested build: G-16 failed. Defined for a build where G-16 passes: 12 queries; per query, reboot every data node (OS-OPT on a separate domain with 1 replica, one node at a time; ClickHouse EC2 reboot), check the uptimes, then 1 execution on literals reserved for cold and 2 more (informational). 2 rounds. | one cold value per query per round | M |
| TC-CON-01 | Rate sweep, M-SRE | Open-loop Poisson arrivals over at least 7 planned steps from 10% to 150% of a capacity estimate, 60 s warm-up + 180 s per step, the knee step repeated 3 times. Two-sided knee search: stop after 2 saturated steps; halve the rate when the lowest step is saturated; step up by 1.5 times until the system saturates (no saturation is a failure); bisect to within 10%. The knees at 1, 5 and 10 s are read from the same steps. Each step waits until no query of the earlier step runs (at most 300 s). | achieved rate, p50 and p99, errors; highest rate at p99 <= 1 s; readings at 2, 5 and 10 s | M |
| TC-CON-02 | Rate sweep, M-APM | as TC-CON-01 | highest rate at p99 <= 2 s | M |
| TC-CON-03 | Rate sweep, M-MIX (60% SRE, 30% APM, 10% light analyst) | as TC-CON-01 | highest rate at p99 <= 2 s; when no rate meets it, the query that sets the floor | M |
| TC-CON-04 | Rate sweep, M-Q (the queries that run or cover the OTel set, 70% dashboard, 30% investigation) | as TC-CON-01 | highest rate at p99 <= 2 s; readings at 1, 5 and 10 s | M |
| TC-CON-05 | Read sweep under ingest, M-MIX | Three sweeps, one per write level: steady ingest at 25%, 50% and 75% of the lower of the two systems' TC-ING-01 rates (the same rows/s on both) into scratch targets, with the M-MIX steps of TC-CON-03 around the round's TC-CON-03 knee. A step counts only if ingest is within 5% of its target, no write fails and query errors are under 0.1%. A level whose writes would leave less than 2 times the disk headroom runs fewer steps. Each level drops its scratch targets. | highest read rate at p99 <= 2 s per write level, with TC-CON-03 as the 0% point; ingest lag; rejections | M |
| TC-HOLD-01 | Hold at the knee | For TC-CON-01..04 and TC-CON-05 at 50%: the round's knee rate held for 20 min, judged against the mix's target in 5-min windows. If a window fails, the rate steps down 10% and is held again, at most twice. A sweep without a knee leaves its hold not applicable. | highest sustained rate, or "not sustained at >= 81% of the knee", or "not applicable" | M |
| TC-PEAK-01 | SLO-free peak | For TC-CON-01..04: start at the sweep's first saturated step and continue in +25% steps, then 1.5 times steps, counting answered requests only, until the achieved rate is under 90% of the offered rate for 2 steps, errors pass 1%, p99 passes 10 times the target, or 4 extra steps have run. | peak achieved rate with its p99 and error rate | M |
| TC-CON-03S | Rate sweep, M-MIX, secondary knee target (retired) | The TC-CON-03 sweep with the knee searched at p99 <= 10 s (`plans/mmix-secondary.yaml`). TC-CON-03 reads the 10 s knee itself. | highest rate at p99 <= 10 s (not scored) | M |
| TC-HOLD-01S | Hold at the secondary M-MIX knee (retired) | The TC-HOLD-01 rules at the TC-CON-03S knee, judged against 10 s. | highest sustained rate at p99 <= 10 s | M |
| TC-PEAK-01S | SLO-free peak from the secondary M-MIX sweep (retired) | The TC-PEAK-01 rules from TC-CON-03S's first saturated step. | peak achieved rate with its p99 and error rate | M |
| SAT-PROBE | Saturation probe | Before the sweeps: one light query (`Q7`) per system, open-loop from 50 req/s, doubled every step (5 s warm-up + 10 s), up to 7 steps, in as many driver processes on both clients as the rate needs; stops early at p99 over 10 times the target or errors over 5%. | the rate at which the system, not the client, stopped the probe; system and client CPU per step | M |
| TC-MIX-01 | Queries under ingest | Steady ingest at 50% of the lower TC-ING-01 rate, the same rows/s on both systems, rows stamped with the current time and outside every scored window, plus M-SRE at 50% of the lower of the two TC-CON-01 knees. | query p99 against TC-CON-01 at that rate; ingest lag; rejected writes | M |
| TC-FRS-01 | Freshness lag | 1 marker row per second for 10 min while the TC-MIX-01 ingest runs, each with a trace id of its own; poll each marker until visible. OS-OPT at the default refresh interval. | lag p50 and p99 | M |
| TC-DSH-01 | Dashboard refresh | Virtual users open a dashboard and refresh it every 30 s on a seeded schedule; a refresh sends all panels at once. Dashboards D-OPS and D-APM, half the users each. Steps of 10, 25, 50, 100, 200, 400 users (more until the target fails), 60 s warm-up + 180 s per step. | dashboard completion time p50 and p99; most users with dashboard p99 <= 2 s | M |
| TC-ALR-01 | Alert-rule evaluation | Rules built from 6 query templates, each evaluated every 60 s at its own phase over the 15-minute window ending then. Steps of 250, 1,000, 4,000 and 16,000 rules, 60 s warm-up + 180 s per step; stop at p99 over 10 s or errors over 1%. | evaluation latency p50 and p99; evaluations not finished in their period; most rules with p99 <= 2 s and none missed | M |
| TC-WIN-01 | Time-range scaling | 8 queries (`Q7`, `Q18`, `Q34`, `Q30`, `Q26`, `Q19`, `Q2`, `Q11`) at windows of 15m, 1h, 6h, 24h and 7d; per cell 3 warm-up and 10 hot iterations, each on a window of its own. A cell whose answer would reach the result cap is skipped; a cell with a failed timed execution forms no ratio. | latency per window; ratio to 15m per system | all (W1) |
| TC-ISO-01 | Heavy-query isolation | M-SRE open-loop at 50% of the lower TC-CON-01 knee, 180 s each: alone, with 1 closed-loop heavy stream, with 4. A heavy stream runs heavy queries on 24h windows back to back. | M-SRE p99 with heavy streams relative to alone; heavy completions; errors | M |
| TC-SOAK-01 | Soak | Last round only: M-MIX at 70% of the lower TC-CON-03 knee for 2 h. | p99 per 10-min window and its trend; errors; OS-OPT heap, GC and breaker counts; ClickHouse memory | M |
| TC-LIM-01 | Limits | Last round only: heavy probes at windows of 1h, 24h and 7d with a 60 s timeout. | outcome per probe: completed and checked, timeout, memory or breaker error, result cap, partial result, node health change; listed, not timed | M |
| TC-SCL-01 | Volume scaling S to M | Round 1, before the M load: load tier S into the full topology under its own names, run TC-SER-01 with 5 hot iterations, drop it. | per-query M / S latency ratio per system | S, M |
| TC-SCL-02 | Scale step (optional) | Tier L, TC-SER-01 and TC-CON-03 only. | ratio to tier M | L |
| TC-CAP-01 | Capability table | The queries or forms one system cannot express as written: the E4 feature probes, queries that fail on OS-OPT after one fix, queries excluded by G-13, ClickHouse features that are not GA. | listed, not timed | all |

### Tests in the published campaigns

Every published job runs one round of its plan on its own stack and loads both systems fresh. The W1 jobs run
`plans/p1-np2-full-<tier>.yaml`, which extends `plans/headline-T0.yaml` through `plans/p1-nr1-*.yaml`. The W2 jobs
run `plans/w2-<tier>.yaml`.

| Workload | Tests |
|---|---|
| W1 (XS, S-A, S-B, M-A, M-B) | TC-ENV-01..04, COMPAT (G-01, G-11, G-14, G-15), TC-CAL-01, TC-CAL-02, TC-ING-01, TC-STO-01, TC-VAL-01, TC-VAL-02, TC-SER-02, TC-SER-01, TC-SER-04, TC-SER-06, TC-AA-01, TC-WIN-01 |
| W2 (XS, S, M) | TC-ENV-01..04, COMPAT (G-01, G-11, G-14), TC-CAL-01, TC-ING-01, TC-STO-01, TC-VAL-01, TC-VAL-02, TC-SER-02, TC-SER-01, TC-SER-04, TC-AA-01 |

The other tests of the table are defined, supported by the harness and covered by its tests, but are not in the
published results.

### Rounds, stacks and post-plans

Each scored round runs on its own stack of one topology (`obench run --round-index N`): the stack's own
qualification and COMPAT, then the round's tests with the round's seeded permutations. In a multi-round plan,
TC-AA-01 and TC-SCL-01 run in round 1, and TC-SOAK-01, TC-LIM-01 and TC-CAP-01 in the last round. Every stack must have
the same service software (G-01) and AZ ID. The report states the per-stack results and the spread between stacks.

The throughput tests TC-CON-05, TC-HOLD-01 and TC-PEAK-01 are in `plans/throughput.yaml`, a post-plan: a second
conductor run on the same stack after the round's own plan, on the same load (`--reuse-load`). Each unit takes its
rates from its own round. The order is the same for both systems. The report states that these tests ran after the
round's other tests, on the same load.

## 8. Cache, warm-up and temperature protocol

| Temperature | Procedure (both systems) | Notes |
|---|---|---|
| Hot | repeated execution with rotated literals and windows, after 10 recorded warm-up executions | the headline latency |
| First-run | after each fresh load (new index and table names) and TC-VAL-01: one execution per query with a literal set never used on that load | no cache-clear command; the page cache and the engines' block caches hold what the load and TC-VAL-01 left |
| Cold | the first execution after a reboot of every data node (TC-SER-03) | only if G-16 passes |

Result caches. Every W1 serial and validation execution has a text of its own on its load, and every (start, end)
window pair is distinct across queries, so a result cache (the OpenSearch shard request cache, the ClickHouse query
cache) cannot answer a timed query. Open-loop requests move their window with their sequence number, so a text rarely
recurs within a step. The ClickHouse query cache is off by default. In the published runs both OS-OPT index caches
are off and ClickHouse runs with its query condition cache off (section 3.2), so no filter result is reused either.
With the caches at their defaults, the OS-OPT node query cache can reuse a repeated filter clause and the ClickHouse
query condition cache can reuse the granules a repeated condition excluded; TC-SER-04 shows the size of the latter.
Each load creates new indexes and tables, so no cache entry survives into the next round.

Cold protocol. A node reboot is the only restart OS-OPT offers: `POST /_cache/clear` returns 401 and
`RESTART_SEARCH_PROCESS` fails validation (E5). `REBOOT_NODE` needs a replica, so the cold test runs on a separate
domain with 1 replica; ClickHouse gets an EC2 reboot of every node. Gate G-16 checks that the reboots really happen.
On the tested build the service refused every node reboot after the first, so G-16 failed and neither system has a
cold test; first-run is the only non-hot measure.

## 9. Measurement

| Item | Rule |
|---|---|
| Latency | Client-measured round trip, from request start to the last response byte, on a monotonic clock, with uncompressed responses. Connections are pooled, one per in-flight request and host; a request that opens a connection records its connect time, which stays in its latency. It is the only latency source for both systems. |
| Diagnostics | OS-OPT PPL responses carry no server-side timing (E4); `_plugins/_ppl/_explain` plans are archived per query. ClickHouse `system.query_log` is archived for diagnosis and never used as a latency. |
| Clocks | chrony on every EC2 host; client timestamps for every latency. |
| Host packages | The image's packages plus those the bootstrap installs; automatic upgrades are off, because an automatic library upgrade restarts `clickhouse-server` mid-phase (G-08). |
| Timeouts | 60 s per query in serial tests, 30 s in sweeps. A timeout is an error, never a latency value. ClickHouse stops a query at the client timeout (`max_execution_time`); OS-OPT has no per-request stop, so an abandoned request can run on the domain up to `plugins.ppl.query.timeout` (300 s). Before each open-loop step the driver waits until neither system runs a query of an earlier step, at most 300 s, and records the wait. |
| Errors | HTTP status, PPL and SQL errors, 429 and breaker responses are counted per phase. PPL on a red index returned the surviving shards' rows without an error (pilot), so cluster health is checked before and after every phase (G-04). |
| Driver | An open-loop scheduler that never sleeps longer than 50 ms in one wait, with self-checks: scheduler lag p99 under 5 ms, client CPU p95 under 70%. The in-flight cap of a step is at least rate x 10 s; one driver process carries at most 2,048 requests in flight, and a step that needs more than its processes can carry is marked tool-limited. Requests are signed right before the send. |
| Telemetry | ClickHouse nodes and clients: host metrics at 1 s, `system.asynchronous_metrics`, `system.metric_log`. OS-OPT: `_nodes/stats` at 1 s (CPU, heap, GC, thread pools, disk IO, breakers) and CloudWatch `AWS/ES` per-node and domain metrics per minute (E8). Telemetry overhead under 1% CPU. |
| Row limits | OS-OPT caps every PPL and SQL result at 10,000 rows (`plugins.query.size_limit`) without a flag, so a response with 10,000 rows is treated as truncated (G-13). |
| Bottleneck class | Every measured phase gets one class from its telemetry, with the evidence: CPU-bound (node CPU over 85% for most of the phase), single-thread-bound, IO-bound (volume at its limit or a throttle metric above 0), memory or GC-bound, network-bound, client-bound (G-06 fails), engine limit (queues or rejections grow while CPU has headroom), or unclear. OS-OPT is classified from `_nodes/stats` and CloudWatch only. |

## 10. Statistics

| Item | Rule |
|---|---|
| Rounds | Each round loads the dataset afresh under new index and table names, so ingest has one sample per round and query results include layout variance. The headline plan has 3 T0 rounds and T1 has 2; the published campaigns ran one round per stack, with two stacks of tiers S and M. |
| Client swap | Client A drives OS-OPT in odd rounds and ClickHouse in even rounds, so client differences cancel across rounds. |
| Per query | The median of the hot iterations per round, with p90, p99, min and max. First-run: one value per query per round, reported per query, in no category score. |
| Category scores | The geometric mean of the per-query OS-OPT / CH ratios of the hot medians over the queries that pass the answer check on both systems: per level, per use case (use cases overlap) and over all scored queries. Queries with approximate aggregates count when both systems are within tolerance of the exact reference. The per-query table is always beside it. |
| Confidence | Hierarchical bootstrap (resample rounds, then iterations within each drawn round), 10,000 resamples, 95% interval, for per-query and category ratios. |
| Tie rule | A difference is called only if the 95% interval excludes 1.0 and \|ratio - 1\| > max(5%, 2 x the round-to-round spread of that query, the p90 A/A drift of TC-AA-01). Otherwise the result is "no measurable difference". |
| Rate sweeps | The highest achieved rate whose p99 meets the target with errors under 0.1%; the knee is repeated 3 times and its median reported with min and max. |
| Throughput under ingest | Per write level, the sweep reading over valid steps only, plotted as read rate at the target against write rate, with TC-CON-03 as the 0% point. |
| Sustained rate | The highest held rate whose every 5-min window meets the target, beside the short-step knee as a share of it. |
| Peak | The highest achieved rate over the extended steps, with its p99 and errors; informational. |
| Outliers | Kept and explained from telemetry; never dropped silently. |
| Reruns | A unit is rerun only if a validity gate fails; the failed attempt stays in the archive and the report lists it with the gate id. |
| Extra round | If the round-to-round CV of per-query medians exceeds 10% for more than 20% of the queries, the report asks for a 4th round. |

## 11. Validity gates

| Gate | Threshold | Evidence |
|---|---|---|
| G-01 Versions as pinned | engine version and service software equal `versions.lock.json` and the campaign pins; no OS-OPT service update pending or in progress | `compat/g01.json` per unit |
| G-02 Answers | every scored query `match` or `approx` in the answer check of the same load; `approx` means both systems within the tolerance of the exact reference | `validation.json` |
| G-03 Row check | group counts and totals per index and table equal the values computed from the dataset on both systems; a load request with an ambiguous outcome stops the load | `load-check.json`, `concurrent-load.json` |
| G-04 Cluster health | before and after every phase: OS-OPT green, every primary started, 3 data nodes, no relocating, initializing or unassigned shards; ClickHouse all 3 nodes answer, with no merge or mutation running at phase start (waits up to 600 s); after a phase, running merges are recorded, not failed | `health-*.json` |
| G-05 Host parity (CH) | TC-ENV-01..04 pass; the host audit before each unit equals the qualified audit outside volatile fields | `env/qualified/` |
| G-06 Client not saturated | client CPU p95 under 70%, scheduler lag p99 under 5 ms, no client network allowance exceeded, judged over the merged records of all driver processes and over the measured requests only (not the warm-up). On a step with every in-flight slot taken, the lag judged is the driver's own timer lag, because the wait for a slot is system backpressure; the slot wait is recorded. With a concurrent ingest stream, the client CPU judged is the host's CPU minus the ingest senders' CPU; a host at 95% or more fails. | client telemetry, `requests.parquet`, step records |
| G-07 Errors | serial tests: 0 errors on scored queries. A failed execution not caused by the engine (no HTTP status, an HTTP status under 500 other than 429) fails the unit. An engine-side failure (timeout, 429, breaker, 5xx) warns: the query leaves every score of the run, is listed with what the client recorded, and returns in a sensitivity reading. Sweeps: under 0.1% per step. Every 429 or breaker response is counted, never retried silently. | `requests.parquet` |
| G-08 No restart | ClickHouse process start time per host and OS-OPT JVM start time per data node unchanged (5 s tolerance) during a phase that restarts nothing | `g08-before.json`, `g08-after.json` |
| G-09 Raw data archived | the run directory copied to S3 with sizes and SHA-256 checked before the next unit | `ARCHIVE-CHECK.json` |
| G-10 Telemetry present | the 1 s time series cover the collectors' window with under 1% missing samples per host | telemetry |
| G-11 GA only (CH) | every non-default setting in use has `tier = 'Production'` in `system.settings` or `system.merge_tree_settings`; no `allow_experimental_*` or `allow_beta_*` set | `compat/g11.json` |
| G-12 Raw data outside git | results and raw run data live in the results archive (S3), never in git; CI rejects result files in the repository | CI, `ARCHIVE-CHECK.json` |
| G-13 Result size | OS-OPT row count under 10,000 for every answer; catalog answers under 1,000 rows, except a query with `max_rows` (`Q6`); for the joins `Q42` and `Q43`, the right-side row count under `plugins.ppl.join.subsearch_maxout` when the OS-OPT plan caps the join (the Optimized engine's plan does not) | `validation.json` |
| G-14 OS-OPT settings | record gate: the effective value and source of every tracked cluster setting, read from `_cluster/settings?include_defaults` before each OS-OPT unit; the benchmark sets none of them; fails if the settings cannot be read, a value, source or key changes within a round, or an expected value (`os_expect_cluster_settings`) differs | `compat/g14.json` |
| G-15 Template re-test | per W1 run, on the build under test: indexes from the unmodified AWS OpenTelemetry templates loaded with the repro data set, flushed, shard states recorded; reported, not blocking | `compat/template-retest.json` |
| G-16 Cold state | on a tier S topology with 1 replica: `REBOOT_NODE` accepted for each data node, every node's JVM uptime restarts, the cluster green before the first cold query; ClickHouse `uptime()` restarts and the page cache drops; checked again before every TC-SER-03 query. Failed on the tested build; not blocking. | `compat/g16-cold.json`, `cold/cycles.json` |
| G-17 Data invariants | the generator invariants I-1..I-6 ([data generation](data-generation.md) section 3.3) hold on the loaded ClickHouse tables, checked with exact queries; a failed invariant blocks the queries that rely on it; I-7 (no capture-host identity) fails the load | `validation.json` |
| G-19 Text index used (CH) | before a unit times ClickHouse full-text queries (a predicate on `lower(Body)`), `EXPLAIN indexes = 1` of each, for every pool value the unit can draw, shows the plan reading the text index `idx_lower_body`; otherwise the unit fails, naming the query and value | `compat/g19-text-index.json` |
| G-20 Empty answers | in TC-VAL-02, a query whose answers are empty on both systems in more than 25% of its literal sets is left out of the round's scored set; the unit stays valid | `validation.json` (`g20`) |
| G-21 Segment merges (OS-OPT) | after every OS-OPT load, the merge and segment stats of each loaded index; `warn` when a merge failed (`merges.unreferenced_file_cleanups_performed` above 0: no document is lost, but the index can keep extra segments), `fail` when the stats cannot be read; reported, never blocking; both report views mark that round's OS-OPT figures | `merge-check.json`, `merge-final.json` |
| G-22 Attribute mapping (OS-OPT) | after every OS-OPT load, the live `_mapping` of each loaded index matches its schema file: every field of the type its rule gives, no unexpected field, every listed field present, the field count within the limit; the field list is recorded | `mapping-check.json` |
| G-23 Shard placement (OS-OPT) | after TC-ING-01 creates each index and before its first bulk, no data node holds more than ceil(shards / data nodes) of its shards (the loader sets `index.routing.allocation.total_shards_per_node` where the first reading is uneven); checked again at the start of the timed pass | `shard-placement.json`, `timed-placement-start.json` |

A unit that fails a blocking gate is kept and marked `invalid` with the gate id; it is excluded from scoring and
listed.

Halt rule. A run halts after the number of failed units its plan sets (`halt: failed_units`, 2 in the plans here).
A throughput test that ends without saturation or without a knee is a result, not a fault. A halted run keeps its
loaded data: its failed units can be rerun on the same load (`obench rerun --reason`, earlier attempts kept) and the
run resumed (`--resume`).

Saturation evidence for throughput tests. A knee, held rate or peak counts only if the step above it broke the p99
target or the error limit, fell under 90% of the offered rate, or reached a system limit (busiest node CPU at 90% or
more, search thread pool rejections, disk utilisation at 90% or more, a search queue of 100 or more, or every
in-flight slot taken) while the client stayed healthy. After the planned steps, while the highest step is not
saturated, a step at 1.5 times its rate is added (at most 12 steps or 90 minutes). A unit whose client became the
limit first, or that never saturated, fails with the reason recorded. A step whose in-flight cap was full while it met
the target is a tool limit: a knee it would set is shown as "at least X". A step in which a driver process stalled is
run once more at the same rate, and the verdict comes from the rerun.

## 12. Cost model

| Item | Rule |
|---|---|
| Prices | On-demand list prices of the stack's region, per instance type, from `infra/deploy/topologies.yaml` (`prices`), copied into each stack's environment file at deploy. They are list-price estimates, not a bill. |
| $/h | OS-OPT data nodes and dedicated cluster manager nodes; ClickHouse nodes; clients. Storage (gp3), data transfer, S3 and CloudWatch are not included. A run on an external domain shows the domain's list price apart. |
| Hours | From the first unit start to the last unit end of the round, its post-plans included. |
| Ingest $ per billion rows | system $/h / 3,600 x 10^9 / ingest rows/s |
| Queries per $ | the TC-CON-04 knee (req/s) x 3,600 / system $/h |

The hardware is the same and the hourly price is not: the report says so. Reserved and Savings Plan prices are out of
scope.

## 13. Run matrix and estimates

The published run matrix:

| Campaign | Job (report group) | Stack | Tier | Plan |
|---|---|---|---|---|
| `p1-os39-np2` (W1) | XS | XA | XS | `plans/p1-np2-full-XS.yaml` |
| | S-A, S-B | SA, SB | S | `plans/p1-np2-full-S.yaml` |
| | M-A, M-B | MA, MB | M | `plans/p1-np2-full-M.yaml` |
| `p1-os39-np2-w2` (W2) | XS | WX | XS | `plans/w2-XS.yaml` |
| | S | WS | S | `plans/w2-S.yaml` |
| | M | WM | M | `plans/w2-M.yaml` |

All eight stacks use topology `headline-v2-euw1` in one AZ ID. The two jobs of tier S (and of tier M) run the same plan
on two stacks of the same spec, so their per-query ratio is the stack-to-stack spread. The W2 jobs of tiers S and M
start after the XS job and an operator signal.

Durations are estimates. Each job has `estimate_h` in its campaign spec, and the campaign status projects each job's
end from it and from measured progress. The shares of a round's time after the load are assumptions
(`harness/obench/campaign/status.py`).

## 14. Reporting rules

1. Every number traces to a raw file in the archive; the report embeds paths and the query used.
2. Every query is shown on its own. No aggregate without the per-query table. Failed or excluded queries are listed
   with the reason.
3. Language is factual and neutral. Every claimed difference passes the tie rule (section 10). Results are stated as
   specific to this benchmark and these conditions.
4. Conditions are stated: versions, instance types, region, AZ, storage, tier, dataset hash, what is not equal
   (section 3.1).
5. Anomalies, invalid units and reruns are reported with their gate ids.
6. The report links public benchmarks that include both systems, for example ClickBench
   (https://benchmark.clickhouse.com/).
7. Results and raw run data live in the results archive, never in the repository (G-12).
8. Every measured phase states its bottleneck class with the evidence (section 9).
9. Results are shown per query, per level and per use case.
10. Throughput results state that they ran after the round's other tests, on the same load.
11. Every schema is shown in full: each file under `schemas/` with its SHA-256 and the hash the run recorded, the
    statements the loaders sent, the live ClickHouse tables of every node (with a diff against the repository DDL)
    and the live OS-OPT indexes, the canonical Parquet schema, and a field map generated from the loader code.

## 15. Acceptance criteria

| # | Criterion |
|---|---|
| 1 | Every run records the hashes of the plan and the query catalog in `versions.lock.json`. |
| 2 | Every test of the job's plan has a valid unit per system, or the report lists the invalid unit with its gate. |
| 3 | Every scored query passes G-02 in every round it is scored in; exclusions are listed. |
| 4 | All gates are evaluated and published per unit; no invalid unit is left unexplained. |
| 5 | The archive is complete in S3 with checksums. |
| 6 | The report and the reproducibility package (configurations, versions, generator and seed, queries, harness, instructions) are published. |

## Appendix A. T0 configuration baseline

| Side | Item | T0 value | Source |
|---|---|---|---|
| OS-OPT | logs index | `schemas/opensearch/obench-logs-index.json` (layout `single`); published: `ch-exact-np` (section 3.2) | reference index definitions |
| OS-OPT | spans index | `schemas/opensearch/obench-spans-index.json` (layout `current`); published: `improved-np` | reference index definitions |
| OS-OPT | template re-test | `schemas/opensearch/otel-*-template.json` (verbatim AWS templates), loaded with the repro data set per W1 run (G-15) | pilot, "Index sort bug" |
| OS-OPT | shards, replicas, refresh | 6, 0, service default; no cluster setting is set; `search.concurrent.max_slice_count` expected equal to the data nodes' processor count | index bodies; G-14 |
| OS-OPT | `analytics.shard_bucket_oversampling_factor` | service default; the service refuses to change it, so top-N answers are compared with the exact ClickHouse answer and a difference is reported as approximate with its error; recorded by G-14 | E1 |
| OS-OPT | `plugins.ppl.join.subsearch_maxout` | service default (50,000), cannot be changed; not applied by the Optimized engine's plan, where a join reads its whole right side | E1 |
| OS-OPT | other defaults recorded | `plugins.query.size_limit` 10,000, `plugins.query.buckets` 10,000, `plugins.ppl.query.timeout` 300 s | `_cluster/settings?include_defaults` |
| CH | tables | `schemas/clickhouse/clickstack/` as `*_local` on every node plus `Distributed`; W2: `schemas/clickhouse/w2/` | ClickStack DDL |
| CH | server configuration | release defaults; listen on the private IP; HTTPS; users with passwords | `infra/` |
| CH | insert | `INSERT ... FORMAT Parquet` per file; `async_insert = 0` per load session, so loads are synchronous on both systems; every setting used is `Production` tier (E7) | ClickHouse release notes; E7 |
| Both | percentile and distinct functions | the default documented functions: ClickHouse `quantile`, `uniq`; OS-OPT `percentile`, `distinct_count_approx`; exact reference ClickHouse `quantileExact`, `uniqExact`, untimed | [workloads](workloads.md) section 3 |

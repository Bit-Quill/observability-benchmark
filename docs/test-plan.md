# Test Plan: OpenSearch Optimized engine vs open-source ClickHouse (observability)

Status: **DRAFT v0.5** (pilot, smoke and first full-size results applied: no cold test, service defaults for top-N
and joins, full-size loader sweep, scored rounds in parallel on separate stacks through one campaign engine). Decisions are
numbered `D-xx` ([decisions.md](decisions.md)); `Ex` refers to experiment Ex of the functional pilot
([pilot report](pilot/pilot-report.md)). Why each test exists and how fairness is protected: [test-strategy.md](test-strategy.md).

## 0. Summary

| Item | Plan |
|---|---|
| Question | On the same hardware, how do the two systems compare on query latency for observability logs and traces and, if time permits, on storage, ingest and throughput, and what does each cost per hour and per unit of work? (questions Q1-Q10, test strategy section 1). Serial query latency is P0; storage P1; ingest and throughput P2; scenarios P3 (test strategy section 7, D-101) |
| Systems | **OS-OPT**: Amazon OpenSearch Service, `OpenSearch_3.7`, engine mode `OPTIMIZED`, use case `OBSERVABILITY` (D-01). **CH**: ClickHouse `v26.10.2.103-stable`, official arm64 release, unmodified (D-03) |
| Hardware | 3 data nodes each: `or2.4xlarge.search` vs EC2 `r8g.4xlarge` (16 vCPU, 128 GiB), same gp3 per node, one AZ in us-west-2 (D-04, D-05, D-08); OR2 processor class assumed (section 3.1) |
| Data | Generated only: OpenTelemetry Demo 3.1.0 seed captured under Locust load, amplified by our deterministic generator `obgen` with key=value access-log, JSON and plain-text bodies and pod churn. Headline tier M = 1B log records + 1B spans over a fixed 7-day window (D-13, D-14, D-40) |
| Workload | the unified query set: 44 scored queries, Q1 to Q43 from simplest (level 1) to most complex (level 9) and Q44 (level 6, D-127), and Q0, an unscored request-path reference that runs and is reported but is in no score (D-180); each with one or more use cases (SRE / on-call, developer / APM, search / investigation, dashboard / alerting, analyst / capacity); results are scored per level and per use case (D-104). Nine queries read the OTel logs query set v1.2 layout it specifies (D-38). PPL on OS-OPT, ClickHouse SQL on CH; every answer checked before timing ([workloads.md](workloads.md)) |
| Tests | ingest, storage, serial latency (hot with a recorded warm-up curve, first-run, cold after node reboots on a separate cold-test domain, D-19), open-loop rate sweeps with p99 targets, dashboards, alert rules, time-range and volume scaling, heavy-query isolation, queries under ingest, freshness, soak, limits; after each round's plan, on the same load: maximum read rate under ingest at three write levels, the knee held for 20 min, and the peak without a latency target (section 7, D-71) |
| Tuning | T0 documented baseline (headline, 3 rounds); T1 equal-effort tuning within GA features, selected by a fixed rule (2 rounds) (D-18, D-62) |
| Statistics | 3 independent loads, client round-trip time, hierarchical bootstrap CIs on geomean ratios, an A/A noise floor, explicit tie rule (section 10) |
| Cost | us-west-2 on-demand list prices (dated); price-performance per mix and per ingest (section 12) |
| Estimate | about 174 stack-hours for P2-P4 (rehearsal, loader sweep, 3 T0 rounds, reproduction round, 2 T1 rounds and the throughput post-plan, D-71), about **$2,680** AWS incl. 30% contingency (section 13); no cold-test domain (D-43); durations are estimates until the loader sweep and the first full-size rounds measure them (D-36) |

## 1. Scope and non-goals

**In scope:** in priority order (test strategy section 7, D-101): P0, single-query latency per query of the unified set
(44 queries, D-104, D-105, D-127; hot, first-run, A/A), the answer checks and the capability table; P1, storage footprint; P2, bulk
ingest of logs and spans, sustained query throughput at a latency SLO; maximum read throughput while writes run, whether
that rate holds for 20 min, and the peak rate without a latency target; dashboard refresh and alert-rule evaluation;
fields parsed from log bodies at query time; latency growth with time range and data volume; query latency under
concurrent ingest and next to heavy queries; time from ingest to visibility; stability over hours; behaviour at limits;
cost and price-performance; functional differences found while translating queries (reported as a capability table, not
timed).

**Non-goals (and why):**

| Non-goal | Reason |
|---|---|
| ClickHouse Cloud or any ClickHouse-operated system | the comparison is open-source ClickHouse on the same EC2 hardware as the managed OpenSearch nodes; a different service would change hardware and software at once |
| Experimental/beta ClickHouse features, any non-GA setting | results must describe supported configurations (checked by gate G-11) |
| Relevance ranking, highlighting, pagination, PIT, vector, geo, DSL queries | not supported by OS-OPT (AWS docs, 2026-11-06); out of the persona workloads |
| Metrics signal (OTel metrics) | personas are covered by logs and traces; keeps the matrix small. Optional later |
| Multi-AZ availability, failover, upgrades | different durability models; not a performance question |
| Public datasets (ClickBench `hits`, TextBench, big5) | generated data gives both engines identical, reproducible bytes with known selectivity at every tier; public datasets fix scale and schema and are not OTel-shaped (D-13) |
| Warm tier (OI2), UltraWarm, cold storage | hot tier only; CH has no equal managed tier |
| Out-of-order and late-arriving data | both loaders send files in time order (D-42); late data changes merge work on both engines and needs its own generator model; a possible later suite |
| Generalisations about either product | results hold for this workload, hardware and configuration only |

## 2. Systems under test and version freeze

| | OS-OPT | CH |
|---|---|---|
| Product | Amazon OpenSearch Service, managed domain | open-source ClickHouse on EC2 |
| Version | `OpenSearch_3.7`, `--engine-mode OPTIMIZED --use-case OBSERVABILITY`: the newest managed version offered in us-west-2, us-east-1, us-east-2, eu-west-1 and ap-southeast-2 on 2026-11-06 (open-source 3.9.0 is not offered with the Optimized engine); the deploy step reads `ListVersions` and moves to a newer managed version, then freezes it, if one appears before the runs (D-01) | `v26.10.2.103-stable`, commit `c6428ebcc39fdff48bb0f50e128b2078701901d5`, published 2026-10-24 |
| Install | `CreateDomain` via CDK | official arm64 `.tgz` assets from the GitHub release, SHA-512 verified against the release's `.sha512` files, installed unmodified |
| Recorded | `ServiceSoftwareOptions.CurrentVersion` (pilot: `OpenSearch_3_7_R20261023-P2`), `GET /` (pilot: `3.7.0`, Lucene `10.4.0`, `build_hash: unknown`), `_nodes/os,jvm,process`, `_cluster/settings?include_defaults` | `SELECT version()`, `system.build_options` (commit), asset SHA-512 |
| Freeze | `AutoSoftwareUpdateEnabled=false` at domain creation (accepted in the pilot, E1); off-peak window outside run hours; before every unit the gate G-01 checks `CurrentVersion` and `UpdateStatus`; a forced service update splits the runs: before and after are never pooled (D-02) | the lock file names tag, commit and SHA-512; G-01 checks `version()` |
| Alternative | another OS-OPT build supplied as an endpoint: the harness addresses OS-OPT only as an HTTPS endpoint + SigV4 identity, so either build works | `v26.8.34.13-lts` if a longer support horizon is preferred (D-03) |

Every run writes `versions.lock.json` (both versions, service software version, ClickHouse commit, asset hashes,
dataset manifest hash, catalog hash, plan hash). The report prints it.

## 3. Hardware parity and topology

### 3.1 Mapping

| | OS-OPT | CH | Equal? | How verified |
|---|---|---|---|---|
| Data nodes | 3 x `or2.4xlarge.search` | 3 x `r8g.4xlarge` | count, vCPU 16, memory 128 GiB | OS `_nodes/os,jvm` (`allocated_processors`, `mem.total`, heap; the pilot's `or2.xlarge.search` nodes reported 4 processors, 30.7 GB, 8 GB heap) and `_cat/nodes`; CH `lscpu`, `/proc/meminfo`, `DescribeInstanceTypes`. `os.arch`, `os.name` and the JVM version are masked on OS-OPT (E1) |
| Processor | OR2: assumed Graviton4 (r8g class), not documented | Graviton4 (`r8g` reports Neoverse-V2) | **assumed** | The domain masks the CPU model and architecture (E1) and the service documentation does not state it; the report says "assumed" until the node type is confirmed. If OR2 is a different class, the CH side moves to the matching EC2 family (D-04) |
| Block storage per node | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s | yes | domain config / `DescribeVolumes`; CH `fio` (TC-ENV-02) |
| Durable copy | Parquet + Lucene files persisted to S3 by OR instances; local EBS holds the working copy | single copy on gp3, no replication | **no** | stated in every report; ablation not planned (D-06) |
| Cluster managers | 3 x `m7g.large.search` dedicated masters | none (no replication, no Keeper) | **no**, counted in cost only | domain config |
| Network placement | AWS-managed, inside our VPC subnet | same AZ, **no** cluster placement group (D-09) | as close as we can control | TC-ENV-03 `iperf3` client to CH; OS no-op round trip (TC-CAL-01) |
| Encryption | at rest (required for OR), node-to-node, HTTPS enforced | EBS encryption, HTTPS (port 8443) | yes | domain config; CH config dump |
| Client auth | SigV4 (IAM role) | password user over HTTPS | similar cost, measured | TC-CAL-01 no-op round trip on both (D-11) |
| Clients | 2 x `c7g.8xlarge` (one per SUT, swapped each round), same AZ, never on an SUT | same | yes | client host audit, saturation gate G-06 (D-10) |

**Not equal and stated in the report:** durable storage model (S3-backed vs single EBS copy), dedicated masters, how each schema keeps attributes (section 3.2, D-141), the replica on the cold-test domain (section 8),
managed-service software and OS settings we cannot see or change, network placement we cannot control on the managed
side, and price (section 12).

### 3.2 Topology

| | OS-OPT | CH |
|---|---|---|
| Layout | 1 domain, single AZ, VPC access, 3 data nodes | 3 nodes, 3 shards, 0 replicas; `Distributed` tables over `*_local` MergeTree tables; DDL run on every node (no `ON CLUSTER`, no Keeper) |
| Indices / tables | `obench-logs-<load>` and `obench-spans-<load>` (every logs and spans query): the reference definitions' index bodies, 6 primary shards, 0 replicas, composite index (D-131, D-132, D-133) | ClickStack's `otel_logs`, `otel_traces` in `obench_<load>_cs` (system cs, D-135, D-158); sharding key `if(TraceId = '', rand(), cityHash64(TraceId))` (D-136) |
| Entry point | domain VPC endpoint (AWS balances across nodes) | driver round-robins the 3 nodes |
| Sort / layout | both indexes: `dynamic: strict` record fields, attribute maps as `disable_objects` objects whose keyword dynamic templates map every captured key to one flat field, keys of another type listed (D-151, D-163); logs sort `@timestamp`, then `service_name` (a top-level copy of `resource.attributes.service.name`), both ascending (D-145, D-273); the shards of each index balanced over the data nodes, checked before the first bulk (D-274); spans `events` as `nested`, sort `service_name`, `span_name`, `timestamp` ascending (D-132, D-266), the order of ClickStack's spans key; `search.concurrent.max_slice_count` 8 (D-133) | both schemas as published: attributes in `Map` columns read as `Map['key']`, pod and namespace from each schema's materialized columns, `PARTITION BY toDate(Timestamp)`, `ORDER BY (toStartOfFiveMinutes(Timestamp), ServiceName, Timestamp)` (logs), `ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))` (spans), text index `idx_lower_body` on `lower(Body)`; full-text queries filter on `lower(Body)` so the index answers them, checked by G-19 on each schema |
| Cold-test domain (TC-SER-03 only) | not deployed on the tested build, because G-16 failed (D-43). Kept for a build where G-16 passes: a second domain with the same data nodes, masters, storage, settings and schemas, replicas 1, loaded with all three indices from the same tier M dump; deleted after TC-SER-03 (D-19) | the headline cluster (no change) |

Both logs sorts put time first (D-273): the OS-OPT logs index sorts by time, then service, both ascending,
and ClickStack's `otel_logs` sorts by 5-minute bucket, then service, then time. A job can load the OS-OPT logs in a
second layout instead (D-299, `params.os_logs_layout`): one index per UTC day behind an alias of the run's logs name,
each sorted by `ts_bucket_5m` (the time rounded down to 5 minutes), service and time, ascending, as ClickStack's
`otel_logs` is partitioned by day and ordered; an ingest pipeline sets the bucket and the day during the load
(schemas/opensearch/daily/). The day indices carry the index set of ClickStack's logs table, the "ch-exact" mapping
(D-313): the body with a tokenizer on the ASCII non-alphanumerics and lower-case tokens (ClickHouse's text index on
`lower(Body)` with `splitByNonAlpha`), no stored copy and no `keyword` sub-field; `index: false` on every keyword
ClickHouse does not index; the attribute keys and `key=value` items in six arrays (the `mapKeys` and `*AttributeItems`
text indexes), filled by the pipeline; the trace id and the session id indexed. The single layout keeps its mapping
(with `body.keyword`), the baseline of every earlier round. A third layout, `ch-exact` (D-367), keeps the ch-exact mapping in one index
sorted by time, then service, with `severity.text` also indexed and no bucket field; its pipeline fills only the six attribute
arrays. Both report views compare, field by field, what each
system indexes. The shard pre-filter `analytics.query.pre_filter_shard_size` is the domain's own value,
never set by the benchmark (D-345), read before the run and before every OS-OPT unit (D-316); both report views give
the value in effect and its source. On the daily layout the
texts that keep the newest or oldest N logs rows sort by `ts_bucket_5m` and then the time (D-303), the day indices' key
order, as the ClickHouse texts follow ClickStack's key (D-293, D-346), and Q35 filters its `index: false` attribute with the
LIKE of the ClickHouse text (D-314), and the texts that return whole rows (Q3, Q6, Q27, Q33, Q39) leave out the
layout's helper fields, `ts_bucket_5m` and the six attribute arrays, so they return the same record as on the single
layout and as the ClickHouse texts (D-347); these texts are scored (D-315), and the same unit reads them once more in their
catalog text, unscored, so both views can show the layout's effect and the rewrite's effect. The day indices carry
the Parquet compression of the document's files: ZSTD level 3 for the whole index and a per-field ZSTD list (D-319).
The Improved layout adds the Improved spans index (D-320): the index set of ClickStack's `otel_traces` (`index: false`
where ClickHouse has no index, the trace id and session id indexed, the attribute keys and items in four arrays filled
by an ingest pipeline), ZSTD with a per-field list; both views compare it field by field with `otel_traces`. From the
next round both OpenSearch index caches are off on every OpenSearch index (D-321, which reverses D-317 and D-251): the
request cache keeps whole shard results, so a repeated query could be answered from it, and with both caches off a
test can be run again on loaded data. An existing index is converted in place (close, set, open, every check before and
after, D-322). ClickHouse runs with the matching policy (D-323): `use_query_condition_cache = 0` (its counterpart of the
node query cache) and `enable_filesystem_cache = 0` (for parity; no disk has a filesystem cache), on every query of the
timed units; the data and index block caches of both systems stay on. Both views list both systems' caches as read
live (D-317, D-321); earlier rounds ran with the caches on, and both views say so where numbers are compared. The next
round runs the two layouts on four stacks of one spec in parallel (D-325), so every Improved-vs-original ratio is shown
beside the stack-to-stack spread (ClickHouse B/A on both tiers, the OpenSearch A/A reading at S). Earlier rounds used
one spans index for both layouts. The spans sorts are the same order
on both systems (D-266): the OS-OPT spans index sorts by service, span name, then time, as ClickStack's
`otel_traces` does. The schemas differ in how they keep attributes (D-141): the OS-OPT logs index has one typed field
per attribute key while ClickHouse reads maps; the OS-OPT spans index has fields of its own for the HTTP route, the
service version and the session id while ClickHouse reads them from its maps; OpenSearch 3.7 leaves out four settings
of the reference definitions (D-133); the ClickStack texts use ClickStack's UI form (D-135). OS-OPT is compared with
each ClickHouse schema on its own (D-139). Files arrive in time order on every system
(D-42), so time filters can prune on both. The verbatim AWS templates (sort on the dotted `service.name`) failed primaries during bulk
load on the tested build (pilot "Index sort bug"); every run re-tests them on the build under test (gate G-15) and the
report states the result.

## 4. Datasets and volumes

Details: [data-generation.md](data-generation.md).

| Tier | Logs | Spans | Window | Use |
|---|---|---|---|---|
| XS | ~10M | ~10M | 7 days, same end | quick mode, smoke volume scaling (TC-SCL-01); pinned to `samples/v5/XS.manifest.json` (seed v4, D-164) |
| S | ~100M | ~100M | 7 days, same end | smoke, quick mode, P0 tier S, T1 tuning; pinned to `samples/v5/S.manifest.json` (seed v4, D-164) |
| **M** | **1.0B** | **1.0B** | **7 days, fixed end `2026-01-08T00:00:00Z`** | **headline** |
| L (optional) | 10B | 5B | 7 days | scale step TC-SCL-01, only if time and budget allow |

W2, the second workload ([workloads.md](workloads.md) section 6, D-305..D-311): one table of container log lines, XS
1M, S 100M, M 1B rows over the same 7 days, run by `plans/w2-<tier>.yaml` and scored on its own headline.

Volumes of D-123 (2026-11-18). Campaigns before it ran XS with 100k and S with 10M rows per signal (`datasets/v3/`);
their specs keep those pins. Unit tests use the generator's own small overrides, not a tier.

| Property | Rule |
|---|---|
| Source | OpenTelemetry Demo 3.1.0 (Astronomy Shop) under Locust, 200 users for 10 min, captured with the collector `file` exporter (OTLP JSON); all 22 containers run on arm64 (E6) |
| Amplifier | `obgen` ([generator/README.md](../generator/README.md)): seeded, keyed-hash ID remap, more pods and hosts, scripted incidents, fixed synthetic window; before tier M is built it adds planted text pools, log body formats (key=value access lines, two JSON styles, plain text), pod churn and the suite Q attributes (data-generation.md section 3.2) |
| Canonical form | Parquet (zstd), fixed rows per file, `row_id` per row (in the files only; no target schema stores it), manifest with SHA-256 per file; same bytes for the same seed regardless of worker count; files in time order (D-42) |
| Ingest | every system loads the **same Parquet files** from the clients: OS-OPT `_bulk` NDJSON in requests up to 10 MB (AWS guidance for OR instances; tier S loaded with 0 retries and 0 item errors, E3), one document per row in the target index; each ClickHouse schema `INSERT ... SELECT ... FROM input(...) FORMAT Parquet` into its `Distributed` table, the values placed in its columns and map keys (D-137). TC-ING-01 scores each system's own load |
| Row check | after each load (gate G-03, D-138): per signal, the row count per (service, day, severity number) of the logs and per (service, day, status code) of the spans, distinct trace ids, first and last timestamp, the rows carrying each placed value and for spans the sum of durations mod 1,000,003, equal on every system to the values computed from the Parquet files. OS-OPT has no `_count` API, so the check runs in PPL `stats` |
| Dumps | generated files and manifests kept in `s3://<bucket>/datasets/<tier>/<seed>/`; seed capture kept as captured |

## 5. Personas and workloads

[workloads.md](workloads.md) and [queries/catalog/queries.yaml](../queries/catalog/queries.yaml): the unified query set,
44 queries (D-104, D-105, D-127). It merges the persona suites S (SRE / on-call logs), A (developer / APM spans and cross-signal) and
L (analyst long-range), the OTel logs PPL query set v1.2 (QA dashboard / alerting, QB search / investigation) and the
engine test queries T1. Where source queries ask for the same work, one query runs and covers the others; S7, L5, QB5,
QB6 and QB13 are left out (workloads.md section 5). Each query has a level (1-9, its complexity: filter and fetch,
group-by, time buckets, several aggregations, percentiles and distinct counts, text search, parsing, dedup and
eventstats, join) and one or more use cases; results are scored per level and per use case (section 10). Each query
has a fixed time window relative to the dataset end time, a selectivity class, PPL text, ClickHouse SQL text and an
answer-equivalence rule; every query runs in experiment E10 on tier S before TC-VAL-01, and the texts the unified set
adds or changes are provisional until then. A subset (7 queries) is also written in OpenSearch SQL to detect
PPL-vs-SQL artefacts (reported, not scored). Every query returns fewer than 1,000 rows on tier M except Q6, whose
`head 1000` returns exactly 1,000 (D-33, D-104). Hot iterations rotate literal
values and window offsets from seeded pools (D-20); every serial and validation execution of a load has a time window
of its own, so none repeats a text already run on the load (D-94); parameters whose rows exist only at some times
(trace ids, pods, services with errors) come from windowed pools valid for the execution's window (D-98). The seven
timed queries from the OTel logs set use 15-minute windows ending 0 to 165 min before the dataset end; wider windows are
measured by TC-WIN-01 (Q7, Q18, Q34, Q30, Q26, Q19, Q2, Q11 up to 7 days). Concurrency mixes: M-SRE, M-APM, M-MIX, M-Q; dashboard and alert
sets for TC-DSH-01 and TC-ALR-01 (section 7, workloads section 4).

### 5.1 Quick mode (D-73)
`plans/quick.yaml` runs every test case of the headline plan once on tier XS or S (`obench run --tier`), about a
minute per test: serial passes of 1 warm-up and 2 hot iterations, sweeps of 3 steps of 15 s, 60 s soak, 2 dashboard
and alert steps, 2 windows. Each test has a time budget; a unit that runs past 3 x its budget fails and the run goes
on. It is a functional check of the whole framework: the report and every page say "QUICK MODE: functional check,
not for comparison", no number from it is compared or published, and gates that need full-size data (the cold test
G-16, the template re-test sample) are listed as not applicable. `campaigns/quick-v1.yaml` runs XS and S at the same
time over the stacks it leases, with tests split into budget-packed groups.

## 6. Tuning tiers (same standard on both sides)

| Tier | OS-OPT | CH | Rounds | Published |
|---|---|---|---|---|
| **T0 documented baseline** (headline) | settings of the AWS OTel logs/traces templates with underscore field names (D-15); refresh 10 s (default, D-34); 3 primaries, 0 replicas; service defaults, including `analytics.shard_bucket_oversampling_factor` and `plugins.ppl.join.subsearch_maxout`, which the service does not let customers change (D-32, D-35); their effective values are recorded by G-14 | ClickStack's table DDL as published (`schemas/clickhouse/clickstack/`, D-135, D-158; runs recorded with system ch used the OTel collector ClickHouse exporter DDL of contrib v0.159.0, D-88, D-102); server defaults of the release; only settings needed to run (paths, listen address, TLS, users, memory limits as documented defaults) | 3 | yes |
| **T1 equal-effort tuning** | GA index settings at creation (`index.sort.*`, `index.parquet.*` encoding/compression), field types (`low_cardinality`, keyword vs text, `match_only_text`), shard count, time-based indices behind an index pattern, refresh interval (5 s was accepted in E2), bulk size, client concurrency, fields extracted at ingest into mapped fields (only if the suite Q text still runs unchanged) | GA table and query settings (`ORDER BY`, codecs, skip indexes, `LowCardinality`, `MATERIALIZED` columns for body fields, insert block size, parallelism settings) with `tier = 'Production'` only | 2 | yes, next to T0 |

T1 rules (D-62, D-63): no person or model picks the tuned settings. `plans/T1-candidates.yaml` lists, per system, the
T0 baseline and the same number of candidates (layout candidates change the stored layout; load candidates change only
how the load runs and end with it), each a documented setting from the table above with its reason, and the selection
rule; the file is committed before any candidate runs. The campaign `tune` job first creates every candidate's indexes
and tables empty and drops them (a refused setting is recorded verbatim and that candidate is excluded), then runs one
trial per slot on one stack (`plans/T1-trial.yaml`: TC-ING-01 at the frozen loader setting, TC-STO-01, TC-VAL-01,
TC-SER-01, tier M; slot k loads OS-OPT candidate k and CH candidate k, slot 0 the baselines), and applies the rule:

| Rule part | Value |
|---|---|
| Objective, layout candidate | geometric mean of the TC-SER-01 hot p50 over the queries whose answers passed TC-VAL-01 in the baseline trial |
| Objective, load candidate | TC-ING-01 scored rows/s |
| Hard constraints | every unit of the trial valid (no gate failure); every baseline-scored query still passes TC-VAL-01 and has at least 5 hot samples without errors; stored bytes at most 10% above the baseline; layout: ingest at most 10% below the baseline; load: query objective at most 5% above the baseline |
| Minimum gain | 5% better than the baseline objective, else the candidate is not selected |
| Tie-break | gains within 1 point of the best: lower stored bytes, then the order of the file |
| Result | per system the best layout candidate and the best load candidate, applied together (a load candidate leaves the stored layout and every query-time setting as T0); if none qualifies, the T0 settings are kept and the record says so |

A failed trial is recorded and its candidates are excluded (one automatic resume for an infrastructure stop, never a
rerun). The frozen selection record (candidate ids, settings, measured objectives and constraints, candidates file
hash, engine tree hash) is archived with the run, and both T1 rounds load with it. Query texts stay semantically
identical; a query rewrite
is allowed only if it applies the same idea on both sides (e.g. a time filter added to both) and is logged.
T1 changes only the layout and settings beneath the texts.
The pilot lists what each side accepts: OS-OPT index settings and mapping types accepted and rejected with their error
texts (E2; e.g. numeric fields cannot be `index: true`, `doc_values: false` on keyword is refused, sort fields must have
doc values), and the `Production` tier of every ClickHouse setting used (E7).

## 7. Test cases

| ID | Test | Procedure (summary) | Primary metrics | Tier |
|---|---|---|---|---|
| TC-ENV-01 | CH host parity | compare host audits of the 3 CH nodes and the 2 clients (instance type, CPU, kernel, AMI, AZ) | pass/fail | all |
| TC-ENV-02 | CH storage baseline | `fio` 60 s seq/rand read/write on each CH data volume before load | IOPS, MiB/s within 10% across nodes | M |
| TC-ENV-03 | Network baseline | `iperf3 -P 8 -t 30` each client to each CH node | Gbps within 10% | M |
| TC-ENV-04 | CPU baseline | `sysbench cpu` 1 and 16 threads per CH node; move a node (stop/start) if > 3% slower, at most 3 times, because identical instance types can differ by several percent in CPU throughput | events/s | M |
| COMPAT | Version and settings check | before any measurement on a stack: both engines report the pinned versions and settings (G-01), ClickHouse runs production-grade settings only (G-11), OpenSearch query settings are readable and unchanged (G-14), and no service software update is pending; a mismatch stops the round, because a silent update would make its results incomparable with the other rounds | pass/fail | all |
| TC-CAL-01 | Driver floor | runs after the load (D-46). No-op round trip: OS-OPT signed `GET /`, CH `SELECT 1`; 1,000 requests each from the client that drives that system on a pooled connection, and at least 20 on a new connection each (TCP + TLS handshake, D-92); cross-check A/B/A: QA1, S6 and A3 timed 100 times by an independent HTTP client (`curl -w time_total`), then by the driver, then by curl again, on the same endpoint and connection settings; each of the three passes runs 100 texts of its own (D-94) | p50, p99; difference reported (`side`, `driver_minus_curl_ms`); one-sided: the driver agrees unless its median is above the slower curl median by more than max(5%, 1 ms) (`agree_pct`, `agree_ms`), a faster driver agrees; a failed request of the cross-check (driver error, curl non-2xx) ends the unit `error` | all |
| TC-CAL-02 | Query-path floor (unscored) | P0 plans (XS, S, M) only; runs after the load in every round (D-181), on the round's own index and table, from the client that drives each system, sequential on the kept connection: (1) the front-end no-op of TC-CAL-01 (OS-OPT `GET /`, CH `SELECT 1`), 1,000 requests; (2) the query-engine no-op (OS-OPT `POST /_plugins/_sql` with `SELECT 1`, CH `SELECT 1`), 1,000 requests, a refusal recorded with its status and error text; (3) Q0, 100 timestamps of a 10-hour window with no sort (D-180): (a) the window 2026-01-07 14:00:00 to 2026-01-08 00:00:00, the identical text 100 times, skipped on a tier whose data does not hold it; (b) 1,000 executions, each with a 10-hour window of its own inside the tier's data range (none ends where a D-94 window of another test ends), so no answer can come from a cache; every answer checked: exactly min(100, rows in the window) rows, every `@timestamp` inside the window; quick plans run fewer | per system and kind p50, p90, p99, n and errors, and the p50 differences kind 2 - kind 1 (entering the query engine) and kind 3 - kind 2 (reading 100 rows); never in a geomean, a score, the tie rule or a halt; a failed answer check is listed as a result | all |
| TC-VAL-01 | Answer equivalence | every catalog query with 3 literal sets (on windows of their own, D-94) on OS-OPT and on each ClickHouse schema, OS-OPT compared with each schema by its rule and the two schemas with each other (D-139); percentiles and distinct counts against the exact reference of the load (D-25); row count and join right-side size recorded (G-13); generator invariants I-1..I-6 checked on the loaded data (G-17); each OS-OPT and ClickHouse response body kept as received (D-130) | match / approx / mismatch | S, M |
| TC-VAL-02 | Answer check over every parameter set | the TC-VAL-01 comparison for every query over 12 literal sets: the pool elements and window offsets that the serial passes and the mixes rotate through (TC-VAL-01 uses 3), each on a window of its own (D-94), read-only; gate G-20: a query whose answers are empty on both systems in more than 25% of its literal sets fails validation and is left out of the round's scored set (D-98); on the loaded data right after TC-VAL-01, before any timed test (D-83, D-98; the archived M-core rounds ran it after their throughput tests, before the teardown, `plans/m-core-q-val12.yaml`, D-81); not scored for latency. An archived validation unit can be compared again offline as a new attempt (`obench.revalidate`) when a rule changes; rules that need the predicate rows keep their verdict | match / approx / mismatch per query and literal set | M |
| TC-ING-01 | Bulk ingest | load tier M from the same Parquet. OS-OPT ingest is bounded by the bulk requests in flight: every `_bulk` waits a fixed time for the translog upload to the remote store (the same at every size from 8 KB to 10 MB on the tested service software, matching the default remote-store translog buffer interval of 650 ms, D-56), so throughput is about bulks in flight x documents per bulk / per-bulk wait until the data nodes saturate. The per-bulk wait is measured and reported with the result. The loader setting per system comes from a full-size sweep on its own stack before the scored rounds (`obench ingest-sweep`, D-50): OS-OPT 24, 48, 72, 96 bulk requests in flight, CH 6, 12, 24, 48 inserts in flight, spread over both clients, every target of the system loading at once; each step loads scratch targets for 2 min ramp + 10 min steady and is measured over the steady window, then dropped and the cluster settles. Rule: max rows/s with zero item errors and client CPU < 70% on every client; extend the grid while the best point is at its edge (up to 5 more steps). Bulks stay at 10 MB: the per-bulk wait is per request, not per byte, so smaller bulks only lower throughput. The setting is frozen in the campaign record. Scored loads use it: the scored targets of one system at once from both clients, then its unscored targets at once, one system at a time (D-51: an unscored load beside the scored one would share its requests in flight); the scored rate is logs + spans rows over the time until both finished, with the rate over every target (every row over both groups' wall times) beside it. The tier M pre-built bodies (D-61) must be rebuilt for the target schemas before a tier M round loads with them; the loader refuses bodies built by other document code (operations.md section 7 gives the commands and the new pin). Every OS-OPT load is a full bulk load, reruns included: the Optimized engine refuses manual snapshot repositories (D-57). When the Parquet path is bounded by client CPU, OS-OPT is swept again and loads from pre-built bulk bodies (D-61) | rows/s, MB/s (aggregate and per target), bulk/insert latency distribution and the OS-OPT per-bulk wait, time to queryable (from the last acknowledged write until the count equals the manifest; OS-OPT polled before the forced refresh), time to settled (no merge running and a stable segment (OS-OPT index stats) or active part (CH `system.parts`) count over two polls, read in the background while the next unit waits for merges, so no unit starts later; "not settled after N s" at the G-04 settle limit), errors and 429s, client and engine CPU, thread pools | M |
| TC-ING-02 | Bulk ingest, JSON documents on every system (P2, optional, not scored, D-119, D-143) | TC-ING-01 loads each system on its own bulk path, so its rates also differ by input format (ClickHouse parses compact Parquet, OS-OPT JSON). TC-ING-02 loads each ClickHouse schema from JSON documents cut as OS-OPT's `_bulk` bodies: the rows of each body, built on the client from the same Parquet files at every tier, as canonical JSON rows, one `INSERT INTO <scratch db>.<table> SELECT <placement> FROM input('<canonical columns>') FORMAT JSONEachRow` per body (the placement of TC-ING-01, D-137), into the Distributed tables of a scratch database `<schema db>_ndjson`, at OS-OPT's frozen loader setting (the same bodies in flight and body size, from both clients). G-03 checks the scratch tables with the row check (D-138); the scratch database is dropped afterwards, so the loaded data is unchanged. Runs on `ch` and `cs`, as a post-plan on a round's stack and load (`plans/ing02-M.yaml`, `plans/ing02-S.yaml`); the OS-OPT row is that round's TC-ING-01. Optional second reading (`extra_conc`): time-boxed steps at other inserts-in-flight values, measured over the steady window | a table of three rows per round and schema, OS-OPT NDJSON (TC-ING-01), ClickHouse JSON (TC-ING-02), ClickHouse Parquet (TC-ING-01): rows/s, $ per billion rows; JSON MB/s, insert latency, client CPU; JSON / Parquet (the input format's effect on ClickHouse) and OS-OPT / ClickHouse JSON (the engines at the same format) | M, S |
| TC-STO-01 | Storage | after settle (each target is polled with the TC-ING-01 settle reading until it is settled or the G-04 settle limit is reached; the wait is recorded per target, and "not settled after N s" at the limit, the bytes read anyway), read-only, every size in exact bytes (D-295): OS per index `_cat/indices` (`bytes=b`) store.size, pri.store.size, docs.count, docs.deleted, pri, rep, health, creation.date.string, `_stats` primaries and total store size and doc count, merges.current and the segment count at the reading, the segment count and summed size of `_cat/segments`, and the PPL row count; OS per domain `_cat/allocation` disk.indices per data node and their sum against the store of every index on the domain (hidden ones listed) and the latest CloudWatch `RemoteStorageUsedSpace` (domain-level, best effort, in no ratio); CH per local table, read on every node by host, active `system.parts` rows, bytes_on_disk, data_compressed_bytes, data_uncompressed_bytes, secondary_indices_compressed_bytes, secondary_indices_uncompressed_bytes, marks_bytes, primary_key_bytes_in_memory and part count, `system.tables` total_bytes and total_rows, count() through the Distributed table, shards and replicas from `system.clusters`; the dataset's Parquet bytes and rows per signal (manifest) and the summed size of the local files the loader reads | bytes per row on each system and in Parquet; OS / CH on disk; each system / Parquet; CH uncompressed / compressed column data; CH secondary-index share of its disk bytes; cross-checks with both values (rows equal the manifest, `_cat/indices` store equals `_stats` store, allocation sum equals the store of every index within 16 MiB, per CH node `system.parts` bytes equal `system.tables` total_bytes, local Parquet equals the manifest); the unit fails when a size cannot be read or rows differ from the manifest; raw JSON size not measured (no exact source) | M |
| TC-SER-01 | Serial hot latency | per query (all 45: Q1 to Q44 and the unscored Q0, D-180; Q25 and Q36 since D-292, which rewrote the texts OS-OPT refused): 10 warm-up executions, recorded and reported as the warm-up curve but not scored, then hot iterations with rotating literals and window offsets until 20 iterations or 120 s, minimum 5; every execution, warm-up included, has a window of its own (D-94). The order of queries is shuffled per round with a seeded permutation | median, p90, p99 per query; geomean per level, per use case and overall; warm-up curve | M |
| TC-SER-06 | Over-limit queries (unscored, D-185) | P0 plans (XS, S, M) only, after TC-SER-01 in every round: each query that timed out on either system in the round's TC-SER-01 or TC-SER-02 runs 1 warm-up and 3 timed executions serially on both systems with a 300 s limit, on literals of its own (D-94); an execution still over 300 s is recorded as ">300 s"; errors and refusals are not probed; no timed-out query: the unit records none and ends. The scored limit stays 60 s | per query and system the median of the 3 (">300 s" when it is over the limit), shown beside the excluded query in both reports; used by the D-184 sensitivity reading only, never in a score | M |
| TC-SER-04 | Serial hot latency, ClickHouse query condition cache off (D-94) | after TC-SER-01, the TC-SER-01 procedure on ClickHouse only, with `use_query_condition_cache = 0` sent with every query (a `Production`-tier setting of the pinned release, G-11) and texts of its own; a check, not scored | as TC-SER-01, per query; ratio to TC-SER-01 | M |
| TC-AA-01 | A/A noise floor | T0 round 1 only: 20 queries (levels 1 to 8; set aa20, fixed in plan v1.0, mapped to the unified set by D-104) run the TC-SER-01 procedure twice back to back on the same load, on each system | per-query drift between the passes; its p90 enters the tie rule (section 10) | M |
| TC-SER-02 | First-run latency | after each fresh load and TC-VAL-01, the first execution of each query with a literal set never used on that load; no cache-clear command on either side (D-19) | one value per query per round | M |
| TC-SER-03 | Cold latency | **not run on the tested build: G-16 failed on both test topologies (D-43).** Kept for a build where G-16 passes; it runs only if gate G-16 passes in P1. OS-OPT on the cold-test domain (section 3.2), CH on the headline cluster. 12 queries (set cold12: full scans, selective filters, aggregations, body parsing and a join; fixed in plan v1.0, mapped to the unified set by D-104), in an order shuffled per round. Per query: reboot every data node (OS-OPT `StartDomainMaintenance REBOOT_NODE` one node at a time, each until the cluster is green with all shards started; CH EC2 reboot of the 3 nodes, `clickhouse-server` started by systemd), check G-16 uptimes and a no-op round trip, then 1 execution with a literal set reserved for cold, followed by 2 executions (post-cold, informational). 2 rounds | one cold value per query per round; post-cold values | M |
| TC-CON-01 | Rate sweep, M-SRE | open-loop Poisson arrivals, two-sided knee search (D-79) over >= 7 planned steps from 10% to 150% of the capacity estimate: the climb stops after 2 saturated steps in a row; when the lowest planned step is saturated, the rate halves per step until a step meets every limit (FAIL after 6 steps down or below 1 req/s); with no saturated step, x1.5 steps until the system saturates (D-77; not saturated = FAIL); then bisection between the last good and the first saturated step to within 10% (at most 3 steps); 60 s warm-up + 180 s per step, knee step repeated 3x; then the knees at 1, 5 and 10 s are bracketed to the same resolution (D-95: x1.5 steps until a step fails 10 s, at most 8; at most 3 halvings for a target no step met; bisection per target). Each step's in-flight cap is at least ceil(rate x 10 s) (D-96), and it starts once no query of an earlier step still runs, at most 300 s (D-97). Each open-loop request moves its window with its per-query sequence number (D-94), so the same filter values rarely recur within a step | achieved rate, p50/p99, errors; **max rate at p99 <= 1 s**; readings at 2, 5 and 10 s | M |
| TC-CON-02 | Rate sweep, M-APM | same | **max rate at p99 <= 2 s** | M |
| TC-CON-03 | Rate sweep, M-MIX (60% SRE, 30% APM, 10% light analyst) | same | **max rate at p99 <= 2 s** (primary, scored); when no rate meets it, the result names the query that sets the floor (D-84) | M |
| TC-CON-04 | Rate sweep, M-Q (the unified queries that run or cover the OTel set, weighted 70% dashboard, 30% investigation, D-104) | same; scored at the mix's planned 2 s target (D-95; D-80 had searched it at 5 s) | **max rate at p99 <= 2 s**; readings at 1, 5 and 10 s | M |
| TC-CON-05 | Read sweep under ingest, M-MIX | three sweeps, one per write level: steady rate-limited ingest at 25%, 50% and 75% of the lower of the two systems' TC-ING-01 scored rows/s of the same round (the same absolute rows/s on both), into scratch targets of the same layout (never the scored ones), from the tier M files (each batch under a trace id of its own and the current time, D-143; OS-OPT documents built on the client, ClickHouse JSON rows), started 120 s before the first step and running through the sweep; reads: M-MIX open-loop with the TC-CON-03 step rules (>= 7 steps from 10% to 150% of the round's TC-CON-03 knee, 60 s warm-up + 180 s per step, knee step repeated 3x). A step is valid only if achieved ingest is within 5% of its target over the step, 0 writes are rejected or failed, and query errors are < 0.1%. Before each level the disk headroom of both systems is read from the round's storage telemetry; a level whose writes would leave less than 2x headroom runs fewer steps, and the reason is recorded. Each level drops its scratch targets when it ends | **max read rate at p99 <= 2 s per write level** (the frontier, with TC-CON-03 as the 0% point); ingest lag; rejections; bottleneck class | M |
| TC-HOLD-01 | Hold at the knee | for TC-CON-01, 02, 03, 04 and TC-CON-05 at the 50% level: the round's knee rate from the D-79 knee search (median of the knee repeats) held for 20 min, judged against the mix's scored target (D-95; the D-80 rounds judged TC-CON-04 at 5 s), open-loop, same mix and write level; sustained if every 5-min window meets the p99 target with errors < 0.1% (and, for TC-CON-05, ingest within 5% of its target); otherwise the rate steps down 10% and is held again, at most twice ; a source sweep without a knee leaves its hold not applicable (D-90) | **max sustained rate**, or "not sustained at >= 81% of the knee", or "not applicable (no knee in the source sweep)" | M |
| TC-PEAK-01 | SLO-free peak | for TC-CON-01..04: starts at the sweep's first saturated step at the scored target (D-79, D-95; not at a share of the capacity estimate) and continues in +25% steps of that rate, then x1.5 steps (D-77), counting OK answers only, same warm-up and step length, until the achieved rate is < 90% of the offered rate for 2 steps in a row, errors pass 1%, p99 passes 10x the target, or 4 extra steps have run; a ramp that stopped as a client limit only because of driver pauses (D-91) is not measured and does not fail the unit | peak achieved rate with its p99 and error rate | M |
| TC-CON-03S | Rate sweep, M-MIX, secondary knee target (D-84; **retired by D-95**: TC-CON-03 brackets 10 s) | the TC-CON-03 sweep with the knee searched at p99 <= 10 s for both systems, in the secondary post-plan (`plans/mmix-secondary.yaml`); its reading at 2 s over its own steps and TC-CON-03's attempts is recorded, not scored | max rate at p99 <= 10 s (secondary, not scored); reading at 2 s | M |
| TC-HOLD-01S | Hold at the secondary M-MIX knee (D-84; retired by D-95) | the TC-HOLD-01 rules at the TC-CON-03S knee, judged against 10 s | max sustained rate at p99 <= 10 s (secondary) | M |
| TC-PEAK-01S | SLO-free peak from the secondary M-MIX sweep (D-84; retired by D-95) | the TC-PEAK-01 rules, starting at TC-CON-03S's first saturated step | peak achieved rate with its p99 and error rate | M |
| SAT-PROBE | Saturation probe (D-75) | before the sweeps of every full run (and in quick mode on tier S): one light query per engine (Q7, also in the M-core plan, D-78, D-104), ramping until the system saturates (D-77), open-loop, from 50 req/s doubled every step (5 s warm-up + 10 s), up to 7 steps, in as many driver processes on both clients as the rate needs; stops early at p99 > 10x the target or errors > 5% | the rate at which the system, not the client, stopped the probe, with system and client CPU per step | M |
| TC-MIX-01 | Queries under ingest | steady ingest at 50% of the lowest TC-ING-01 rate, same absolute rate on every system, rows written at the current time with one trace id per batch (D-143; outside every scored window, counted on the server after the stop), plus M-SRE at 50% of the lower of the two TC-CON-01 knees | query p99 vs TC-CON-01 at that rate; ingest lag; rejected writes | M |
| TC-FRS-01 | Freshness lag | 1 marker row/s for 10 min while TC-MIX-01 ingest runs, each with a trace id of its own (D-143); poll each marker by its trace id (`traceId` / `TraceId`) until visible; OS-OPT at the default refresh interval of 10 s (D-34) | lag p50/p99 (the documented OR refresh interval is >= 10 s; values below were accepted in E2) | M |
| TC-DSH-01 | Dashboard refresh | virtual users each open a dashboard and refresh it every 30 s on a fixed schedule (seeded start offsets, so arrivals stay open-loop); a refresh sends all panels of the dashboard at once. Dashboards: D-OPS (Q17, Q7, Q11, Q12, Q15) and D-APM (Q19, Q21, Q14, Q7, Q20), half the users each (D-104). Steps 10, 25, 50, 100, 200, 400 users (more until the target fails), 60 s warm-up + 180 s per step | dashboard completion time (last panel) p50/p99; **max users with dashboard p99 <= 2 s** | M |
| TC-ALR-01 | Alert-rule evaluation | rules are built from templates Q17, Q26, Q25, Q15 (window only; Q25 since D-292, before which OS-OPT refused it as written, D-47) and Q7, Q14 (one per service; D-104), each evaluated every 60 s at its own fixed phase over the 15-minute window ending at that time; identical texts at different phases are allowed, as in real alert configurations. Steps 250, 1,000, 4,000, 16,000 rules (4-267 evaluations/s), 60 s warm-up + 180 s per step, stop at p99 > 10 s or errors > 1% | evaluation latency p50/p99; evaluations not finished inside their 60 s period; **max rules with p99 <= 2 s and none missed** | M |
| TC-WIN-01 | Time-range scaling | 8 queries (Q7, Q18, Q34, Q30, Q26, Q19, Q2, Q11) at windows 15m, 1h, 6h, 24h, 7d; per cell 3 warm-up + 10 hot iterations with rotated offsets, each on a window of its own (D-94); the texts of the OTel logs set queries change only in their time literals; this is the only test that times them beyond the last 3 h; a cell whose answer would reach the result cap (the OS-OPT size limit, on both systems) is skipped; every failed execution is recorded in its cell and a cell with a failed timed execution forms no ratio (D-297) | latency per window; ratio to 15m per system | M |
| TC-ISO-01 | Heavy-query isolation | M-SRE open-loop at 50% of the lower of the two TC-CON-01 knees (same absolute rate on both), 180 s each: (a) alone, (b) plus 1 closed-loop heavy stream, (c) plus 4 heavy streams; a heavy stream runs L6, L7 and QB10 on 24h windows back to back, every execution on a window of its own; a stream that has used its share of texts stops (D-94) | M-SRE p99 in (b) and (c) relative to (a); heavy-query completions; errors | M |
| TC-SOAK-01 | Soak | T0 round 3 only: M-MIX at 70% of the lower of the two TC-CON-03 knees, same absolute rate, 2 h | p99 per 10-min window and its trend; errors; OS-OPT heap, GC and breaker counts; CH memory | M |
| TC-LIM-01 | Limits | T0 round 3 only: heavy probes at growing windows (1h, 24h, 7d), 60 s timeout: top 10 trace ids by count, any 50 distinct bodies (the left-out QB13, kept as a probe), Q8, Q42, Q35 | outcome per probe: completed (answer checked), timeout, memory or breaker error, result cap, partial result found by the checks, node health change; listed, not timed | M |
| TC-SCL-01 | Volume scaling S to M | T0 round 1, before the M load: load tier S into the full topology (new names), run TC-SER-01 with 5 hot iterations for all 44 queries, drop it | per-query M/S latency ratio per system (100x the rows) | S, M |
| TC-SCL-02 | Scale step (optional) | tier L, TC-SER-01 + TC-CON-03 only | ratio vs tier M | L |
| TC-CAP-01 | Capability table | queries or forms one side cannot express: the E4 feature probes (e.g. `lookup` on `flat_object` indices, and every other `flat_object` operation OS-OPT does not support, D-103; `timechart` without `@timestamp`, SQL `MINUS`, `FILTER (WHERE ...)`, exact percentile/distinct on OS-OPT), suite Q queries that fail on OS-OPT in E10 after one fix, queries excluded by G-13 or D-35, CH features that are not GA | listed, not timed | all |

Rounds and stacks (D-52): each scored T0 round runs on its own freshly deployed stack of the headline topology
(`obench run --round-index N`): the stack's own qualification (TC-ENV-01..04, TC-CAL-01) and COMPAT, then the round's
tests with the round's seeded permutations; TC-AA-01 and TC-SCL-01 run with round index 1, TC-SOAK-01, TC-LIM-01 and
TC-CAP-01 with round index 3. Every stack must have the same OS-OPT service software version (G-01) and AZ ID; a stack
that differs is not used for a scored round. The report states the per-stack results and the spread between stacks.

Reduced M scope (D-78): the tier M rounds of this campaign run `plans/m-core-q.yaml` (the 20 unified queries that run or cover the OTel set, D-104, and, on mix M-Q, SAT-PROBE, TC-CON-04, TC-HOLD-01 and TC-PEAK-01, plus TC-SER-04 and TC-SER-05); the rows above define the full plan, which is unchanged. From D-99, TC-ING-01 and TC-STO-01 there load and score `logs` on every system (D-140 retired the `qlogs` and `qlogs_tpl` loads); the rounds before D-99 scored OS-OPT `qlogs` (11 fields) against CH `logs` (51 fields), which are not the same records. From D-95, TC-CON-04 there is scored at 2 s; the D-80 rounds below searched it at 5 s. The plan has no TC-WIN-01. The archived M-core rounds ran the 27 OTel-set queries before D-104. Each round then runs, on the same stack and load, `plans/m-core-q-d80.yaml` as its post-plan: TC-CON-04 with the two-sided knee search (D-79) at the 5 s target (D-80), TC-HOLD-01 at that knee and TC-PEAK-01 from its first saturated step, with the round's first attempts kept and labelled superseded; `plans/m-core-q-d79.yaml` is the same post-plan at the mix's 2 s target and is itself superseded by the 5 s one. TC-PEAK-01 is rerun from the D-80 knee with `plans/m-core-q-peak.yaml` after D-82 (the earlier attempt kept, superseded). The archived rounds ran TC-VAL-02 (`plans/m-core-q-val12.yaml`) last on each round's stack, before its teardown (D-81); from D-98 the plan runs it right after TC-VAL-01, so G-20 applies to its scores.

Throughput post-plan (D-71): TC-CON-05, TC-HOLD-01 and TC-PEAK-01 are in `plans/throughput.yaml`, run as a second conductor run on the same stack after the round's own plan has finished and before archive and teardown, on the same load (`--reuse-load`, no reload). Every scored job runs it: the three T0 rounds, the reproduction round and both T1 rounds; the T1 trials do not. The order is the same for both systems. Each unit takes its rates from its own round: knees from that round's TC-CON-01..04, write levels from that round's TC-ING-01 (the tuned rounds use their own results). Both clients are used where the load needs them; G-06 stays a gate, and a step that fails it is invalid, not a measurement. If both systems cannot run TC-CON-05 at the same time without failing G-06, they run one after the other. The report states that these tests ran after the round's other tests, on the same load.

Secondary post-plan (D-84, retired by D-95): TC-CON-03S, TC-HOLD-01S and TC-PEAK-01S are in `plans/mmix-secondary.yaml`; the rounds before D-95 ran it after the throughput post-plan on the same stack and load, for every scored round and the reproduction round, both systems, on one code tree. From D-95 no campaign runs it: TC-CON-03 brackets the M-MIX knee at 10 s itself. They give M-MIX a knee at p99 <= 10 s beside TC-CON-03's primary 2 s result; the 2 s target stays the scored one. The secondary target was added after the second round had been observed; the report says so.

## 8. Cache, warm-up and temperature protocol (symmetric)

| Temperature | OS-OPT | CH | Notes |
|---|---|---|---|
| Hot | repeated execution, literals and window offsets rotated from the query's pools (D-20); 10 warm-up executions recorded first | same | headline latency |
| First-run | after each fresh load (new index names) and TC-VAL-01: one execution per query with a literal set reserved for first-run and never used on that load | same, on the new tables of the load | no cache-clear command on either side; the OS page cache, the OS-OPT block and DataFusion caches and the ClickHouse mark and condition caches hold whatever the load and TC-VAL-01 left |
| Cold | first execution after a reboot of every data node of the cold-test domain (TC-SER-03) | first execution after an EC2 reboot of every node | only if G-16 passes; see below |

Cold protocol: a node reboot is the only restart OS-OPT offers. In the pilot (E5) `StartDomainMaintenance
RESTART_SEARCH_PROCESS` failed validation and `POST /_cache/clear` returned 401. `REBOOT_NODE` failed pre-validation
on the 0-replica pilot domain, where every node holds the only copy of its shards. The cold test therefore runs on a
separate domain with 1 replica, so each node can be rebooted in turn while the index stays available; the headline
domain keeps 0 replicas for every other test. ClickHouse gets the same treatment: an EC2 reboot of every node. On both
sides a reboot empties process memory and the OS page cache and keeps the data on disk. Whether the OS-OPT on-disk
block cache (`block_cache.foyer.size`, 50% of disk) survives a reboot cannot be observed on the domain; the report
states this. Gate G-16 checks the mechanism in P1 on the tier S topology. If G-16 fails, TC-SER-03 is not run, the
report says why, and first-run stays the only non-hot measure (D-19). On the tested build G-16 failed (D-43):
after the first data node's `REBOOT_NODE` the service refused every further node reboot, so neither system gets a
cold test.

Result caches: CH query cache stays at its default (off); the query condition cache stays at its default (on,
`Production` tier) in T0. OS-OPT keeps its index caches at the engine defaults as well (D-251; runs before it loaded
with both off, as the reference definitions have them, D-131): the index bodies set neither `index.queries.cache.enabled`
nor `index.requests.cache.enable`, so the shard request cache and the node query cache are on. D-94 makes every timed
text unique, so neither result cache (the OpenSearch shard request cache, the ClickHouse query cache) can answer a timed
query. The node query cache stores filter clauses separately and can reuse a repeated filter (for example one service)
across texts with different time windows, while the ClickHouse condition cache keys on the condition as written; that is
each engine's default behaviour. The condition cache stores, per data part, the granules a filter excluded, keyed by the
filter, and answers a later query with the same filter from that record. Each load creates new tables, so no entry
survives into the next round. Within a round, 12 window offsets for 30 serial executions per query (and TC-VAL-02 on the same 12 windows before
them) made most timed executions repeat a text already run on the load, and queries with the same time filter share
condition-cache entries. From D-94 no serial or validation execution repeats a text on its load and every
(t0, t1) pair is distinct across queries; open-loop requests move their window with their sequence number, so a text
can recur across steps (about 10,800 windows per query) but rarely within one; TC-SER-04 times ClickHouse once per round with the cache off, as a check beside
TC-SER-01. On OS-OPT the request and query caches stayed at 0 hits across 6 repeats of the same aggregation in the
pilot, and no cache counter in `_nodes/stats` changed (E5); OS-OPT keeps no per-query server record, so the cache
effect can only be removed by not repeating texts; the harness records the same counters per phase.

## 9. Measurement

| Item | Rule |
|---|---|
| Latency | client-measured round trip: request start to last response byte, monotonic clock, uncompressed responses (so response decompression cost does not differ between clients). Connections are pooled: each driver process keeps one connection per in-flight request and host, so a request opens a new connection (TCP + TLS) only while the pool warms up or after the server closed an idle one; every request record says whether it opened a connection and its connect time, and that time stays inside its latency (D-92). It is the only latency source for both engines (D-21) |
| Diagnostics | OS-OPT PPL/SQL responses carry no server-side timing (`schema`, `datarows`, `total`, `size` only, E4); `_plugins/_ppl/_explain` plans are archived per query. CH `system.query_log` (`query_duration_ms`, `read_rows`, `read_bytes`, `memory_usage`) is archived for diagnosis and never used as a latency value |
| Clocks | chrony on all EC2 hosts; client timestamps for all latencies |
| Host packages | the EC2 hosts keep the image's packages plus those bootstrap installs; the distribution's daily automatic upgrade is off and `needrestart` only lists services, because an automatic libc upgrade restarts `clickhouse-server` mid-phase (G-08) |
| Timeouts | 60 s per query in serial tests, 30 s in sweeps; a timeout counts as an error and is reported, never as a latency value. ClickHouse stops a query at the client timeout (`max_execution_time`); OS-OPT offers no per-request stop the harness can set, so a request the client abandoned can keep running on the domain up to the service's own limit (`plugins.ppl.query.timeout`, 300 s). Before each open-loop step the driver therefore waits until neither system runs a query of an earlier step (ClickHouse `system.processes` by query id; OS-OPT `_tasks` by `X-Opaque-Id`, else the search, SQL and analytics thread pools back at idle), at most 300 s, and records `drain_s`, `drain_capped` and the signal (D-97) |
| Errors | HTTP status, PPL/SQL errors, 429 and breaker responses are counted per phase. PPL on a red index returned the rows of the surviving shards without an error or flag (pilot "Index sort bug"), so cluster health is checked before and after every phase (G-04, D-37) |
| Driver | open-loop scheduler that never sleeps longer than 50 ms in one wait, because a single long sleep overshoots by more than the 5 ms lateness limit at low rates; self-checks: scheduler lag p99 < 5 ms, client CPU p95 < 70%. In-flight cap per step: at least ceil(rate x 10 s), never under the plan's `workers`; one driver process carries at most 2,048 requests in flight (measured on a loopback server within G-06, `obench.experiments.inflight`), and a step that needs more than its processes can carry is marked tool-limited (D-96) |
| Telemetry | CH nodes and clients: host metrics at 1 s, `system.asynchronous_metrics`, `system.metric_log`. OS-OPT: `_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker,http` at 1 s (CPU, heap, GC, thread-pool queues and rejections incl. `analytics_reduce` and `sql-worker`, disk IO, breakers incl. `analytics_backend_datafusion`) and CloudWatch `AWS/ES` per minute after each round: 116 per-node metrics (dimension `NodeId`, e.g. `CPUUtilization`, `JVMMemoryPressure`, `NativeMemoryPressure`, `ReadIOPS`, `IopsThrottle`, `ThroughputThrottle`) and domain metrics (`PPLRequestCount`, `PPLFailedRequestCountBy*`, `RemoteStorageUsedSpace`) (E8); telemetry overhead < 1% CPU |
| Row limits | catalog queries return fewer than 1,000 rows by design (Q6 returns exactly 1,000, D-104); OS-OPT caps every PPL/SQL result at 10,000 rows (`plugins.query.size_limit`) without a truncation flag, so a response with 10,000 rows is treated as truncated (G-13, D-33) |
| Bottleneck class | every measured phase gets one class from its telemetry, with the evidence: CPU-bound (node CPU > 85% for most of the phase), single-thread-bound (one core near 100% while the node is below 30%), IO-bound (volume at its IOPS or throughput limit, or `IopsThrottle`/`ThroughputThrottle` > 0), memory/GC-bound (heap pressure > 75% with GC time > 10%, or breaker trips), network-bound (link at its baseline), client-bound (G-06 fails), engine limit (thread-pool queue or rejections growing while CPU has headroom), or unclear. OS-OPT is classified from `_nodes/stats` and CloudWatch only; the report says so |

## 10. Statistics

| Item | Rule |
|---|---|
| Rounds | T0: 3 rounds, T1: 2. Each round loads the dataset afresh into a new index/table name (a unique name per load means no load can read or drop another's data), so ingest gets 3 samples and query results include layout variance |
| Client swap | client A serves OS-OPT in odd rounds and CH in even rounds (crossover: client differences cancel across rounds) |
| Per query | median of hot iterations per round; reported median, p90, p99, min, max. First-run: one value per query per round, reported per query, not in the category scores |
| Category scores | geometric mean of per-query OS/CH ratios of hot medians over queries that pass the answer gate on both sides, per level (levels partition the queries), per use case (a query counts in every use case it serves, so use-case scores overlap and do not add up) and over all scored queries (D-104); queries with approximate aggregates count when both engines are within tolerance of the exact reference; the per-query table is always shown next to it |
| Confidence | hierarchical bootstrap (resample rounds, then iterations), 10,000 resamples, 95% CI, for per-query and category ratios |
| Tie rule | a difference is called only if the 95% CI excludes 1.0 and \|ratio - 1\| > max(5%, 2 x the round-to-round spread of that query, the p90 A/A drift of TC-AA-01); otherwise "no measurable difference" |
| Rate sweeps | max achieved rate whose p99 meets the SLO with errors < 0.1%; knee repeated 3x, median reported with min/max |
| Throughput under ingest (TC-CON-05) | per write level, the rate sweep reading over valid steps only (ingest within 5%, 0 failed writes, query errors < 0.1%, G-06); plotted as read rate at the SLO against write rate, with TC-CON-03 as the 0% point; a level without a valid step at the SLO is reported as such |
| Sustained rate (TC-HOLD-01) | per 5-min window p99 and error rate; the sustained rate is the highest held rate whose every window meets the target; reported beside the short-step knee as a share of it |
| Peak (TC-PEAK-01) | the highest achieved rate over the extended steps, with its p99 and errors; informational, not used for scoring or price-performance |
| Outliers | kept; explained from telemetry (GC, merges, throttling); never dropped silently |
| Re-runs | a unit is re-run only if a validity gate fails; the failed unit stays in the archive and the report lists it with the gate id |
| Extra round | if the round-to-round CV of per-query medians exceeds 10% for more than 20% of queries, a 4th round is added (time permitting) and reported |

## 11. Validity gates

| Gate | Threshold | Evidence |
|---|---|---|
| G-01 Versions as pinned | engine and service software versions equal `versions.lock.json`; no OS service update pending or in progress (`UpdateStatus`, `Processing=false`) | `compat/g01.json` per unit |
| G-02 Answers | every scored query `match`/`approx` in TC-VAL-01 of the same load; `approx` means both engines within the tolerance of the exact reference (D-25) | `validation.json` |
| G-03 Row check | group counts and totals per index/table equal the values computed from the dataset on every system (D-138); a load request with an ambiguous outcome stops the load | `load-check.json`, `concurrent-load.json` (`ambiguous`) |
| G-04 Cluster health | before **and after** every phase (D-37): OS green, every primary `STARTED`, 3 data nodes, no relocating, initializing or unassigned shards; CH all 3 nodes respond, `system.merges` and unfinished mutations empty at phase start (the check waits up to 600 s for them to settle, D-49); after a phase CH must only have every node answering, and running merges or mutations are recorded, not failed (D-68) | `health-*.json` |
| G-05 Host parity (CH) | TC-ENV-01..04 pass; host audit before each unit equals the qualified audit outside volatile fields (microcode and memory-derived kernel values can differ legitimately) | `env/qualified/` |
| G-06 Client not saturated | client CPU p95 < 70%, scheduler lag p99 < 5 ms, no client network allowance exceeded; a step at a higher rate runs in several driver processes on both clients (D-75), and the gate judges their merged records. The lag is the requests' send time minus their scheduled time; on a step whose in-flight cap was full it is the driver's own scheduling lag (timer wake-up minus scheduled time), because the wait for a free slot there is system backpressure (D-76). Only the measured requests are judged: warm-up requests are excluded from G-06 and from the D-77 client-limit check, and their lag is recorded apart (D-82). The slot wait (p50/p95/p99, share of requests that waited, the cap) is recorded as saturation evidence; a request that waited in the driver's thread pool behind requests waiting for a slot counts as slot wait too (D-85). The client CPU is that of the clients the unit used (D-85). On a dashboard step each refresh burst is judged by its first send; the spread of the later sends is recorded (D-87). On a unit with a concurrent ingest stream the client CPU judged is the query driver's: the host's CPU minus the ingest senders' measured CPU on the same client; a host at 95% CPU or more fails (D-89). Steps above the reading only warn | client telemetry, `requests.parquet`, the step records |
| G-07 Errors | serial: 0 errors on scored queries; in the serial latency units (TC-SER-01, TC-SER-02, TC-SER-04) only a failed scored execution not attributable to the engine fails the unit (no HTTP status: a client exception, connection refused, reset or closed; an HTTP status under 500 other than 429; any other status); an engine-side failure (no answer within the time limit, HTTP 429 or a circuit breaker, HTTP 5xx) warns, and the query is left out of every score of the run, listed with what the client recorded, and added back in a sensitivity reading (D-184); sweeps: < 0.1% per step; any 429 or circuit-breaker response is counted and reported, never retried silently | `requests.parquet` |
| G-08 No restart | CH process start time per host and OS-OPT JVM start time per data node unchanged (5 s tolerance, D-49) during a phase that restarts nothing | `g08-before.json`, `g08-after.json` |
| G-09 Raw data archived | run directory copied to S3 with sizes and SHA-256 checked before the next unit | `ARCHIVE-CHECK.json` |
| G-10 Telemetry present | the 1 s time series (host sampler on every host, OS-OPT `_nodes/stats` poller, CH `metric_log`) cover the collectors' window with < 1% missing samples per host, the last seconds still in flight excepted (D-49); restart tests report gaps as a warning | telemetry |
| G-11 GA only (CH) | every non-default setting in use has `tier = 'Production'` in `system.settings` / `system.merge_tree_settings`; no `allow_experimental_*` / `allow_beta_*` set | `compat/g11.json` |
| G-12 Raw data outside git | results and raw run data live in the results archive (S3), never in git: raw data is large and must stay immutable once archived; CI rejects result files in the repository | CI, `ARCHIVE-CHECK.json` |
| G-13 Result size | OS-OPT row count < 10,000 for every answer (a response at 10,000 rows is truncated), catalog answers < 1,000 rows on CH, except a query with `max_rows` (Q6), which may return that many on both engines (D-104); for Q42 and Q43 the right-side row count < `plugins.ppl.join.subsearch_maxout` when the OS-OPT `_explain` plan caps the join's right side (`JOIN_SUBSEARCH_MAXOUT`; an unread plan counts as capped), which the OPTIMIZED engine's plan does not (D-33, D-35, D-182) | `validation.json` |
| G-14 OS-OPT settings | record gate: the effective value and source (`default`, `persistent`, `transient`) of every tracked cluster setting (`search.concurrent.*`, `analytics.*`, `plugins.query.*`, `plugins.ppl.*` and the other entries of `G14_TRACKED`, D-271), read from `_cluster/settings?include_defaults` before each OS-OPT unit; the benchmark sets none of them (D-270); fails if the settings cannot be read or a value, a source or a key's presence changes within a round (D-32) | `compat/g14.json` |
| G-15 Template re-test | per run, on the build under test: indices from the unmodified AWS OTel templates loaded with the repro data set, flushed, shard states recorded (pilot "Index sort bug"). Reported, not blocking | `compat/template-retest.json` |
| G-16 Cold state | in P1 on the tier S topology with 1 replica: `REBOOT_NODE` accepted for each data node; every node's JVM uptime (`_nodes/stats/jvm`) restarts; cluster green with all primaries and replicas started before the first cold query; CH `uptime()` restarts and `Cached` in `/proc/meminfo` drops after the reboot; time per reboot cycle recorded. The uptime checks repeat before every TC-SER-03 query. Result on the tested build: failed with and without dedicated cluster manager nodes (D-43); not blocking (D-49) | `compat/g16-cold.json`, `cold/cycles.json` |
| G-17 Data invariants | the generator invariants I-1..I-6 (data-generation.md section 3.3) hold on the loaded data: checked on the ClickStack tables with exact queries (D-158; the answer checks of TC-VAL-01 compare OS-OPT with them); a failed invariant blocks the queries that rely on it, and a validation unit that ran the invariants and recorded none fails (D-149). I-7 (no capture-host identity, section 3.5) is checked on the CH tables on every load and fails the load | `validation.json` |
| G-19 Text index used (CH) | before a unit times ClickHouse full-text queries (a predicate on `lower(Body)`; the substring searches Q30 and Q32 filter with `Body ILIKE`, which reads no index, and are not checked, D-293), `EXPLAIN indexes = 1` of each, for every pool value the unit can draw, shows the plan reading the text index `idx_lower_body` (its `__text_index_idx_lower_body_*` column); otherwise the unit fails with the query and value named (D-88) | `compat/g19-text-index.json` |
| G-20 Empty answers | in TC-VAL-02, a query whose answers are empty on both systems in more than 25% of its literal sets fails validation and is left out of the round's scored set: its latency would measure an empty answer, not the question; the unit stays valid and the round goes on (D-98) | `validation.json` (`g20`), gate record of the TC-VAL-02 unit |
| G-21 Segment merges (OS-OPT) | after every OS-OPT load, the primaries' merge and segment stats of each loaded index and the segment count of each primary shard; read again by the settle watch once no merge runs. Reported, never blocking (D-179): `warn` when `merges.unreferenced_file_cleanups_performed` is above 0 (each failed merge leaves its segments as they were, so no document is lost and answers do not change, but the index can keep extra segments), `fail` when the counter is missing or the stats response is not HTTP 200 with every shard successful (`_shards`, D-149). Both report views explain failed merges per index and mark the OS-OPT latency, throughput and storage figures of that round | `merge-check.json` (and `merge-final.json`) of the TC-ING-01 (or scaling) unit |
| G-22 Attribute mapping (OS-OPT) | after every OS-OPT load, the live `_mapping` of each loaded index against its schema file: every field of the type its rule gives (listed type, or the dynamic template's), no field no rule gives, every listed field present, each object node of the file of the same kind and `dynamic`, listed multi-fields and the parameters the file or a template sets unchanged, the templates as in the file, the field count within `index.mapping.total_fields.limit`; the field list is recorded (D-156, D-162) | `mapping-check.json` of the TC-ING-01 (or scaling) unit |
| G-23 Shard placement (OS-OPT) | after TC-ING-01 creates each round index and before its first bulk: no data node holds more than ceil(shards / data nodes) of the index's shards, after `index.routing.allocation.total_shards_per_node` was set to that ceiling where the first reading was uneven (an index still uneven fails the load before any bulk); and again at the start of the timed pass; data nodes numbered, no node names (D-274) | `shard-placement.json` of the TC-ING-01 unit; `timed-placement-start.json` of the TC-SER-02 unit |

A unit that fails a gate is kept and marked `invalid` with the gate id; it is excluded from scoring and listed.

Halt rule: a run halts after the number of failed units its plan sets (`halt: failed_units`, 2 in the full plan), counting faults of the run only; a D-77 failure and a D-79 knee search with no rate meeting the target are results of the test and do not count, unless a blocking gate of the unit also failed (D-85). A halted run keeps its loaded data: its failed units can be rerun on the same load (`obench rerun --reason`, earlier attempts labelled superseded) and the run resumed (`--resume`).

Throughput post-plan (D-71): G-01, G-04, G-06, G-07, G-08, G-09 and G-10 apply to every unit as above. In TC-CON-05 a step also needs achieved ingest within 5% of its target and 0 rejected or failed writes, or it is invalid (the ingest runs in as many sender processes as its rate needs, D-75); the scratch targets are not row-checked (G-03); the stream's rows are counted there by their trace ids after each level (D-143), and the targets are dropped at the end of their level. In TC-HOLD-01 and TC-PEAK-01 an error or p99 above the stated limit ends the test, as its procedure says; it is a result, not a gate failure.

Saturation evidence (D-75): every knee (TC-CON-01..05), held rate (TC-HOLD-01) and peak (TC-PEAK-01) is scored only if the step above it broke the p99 target or the error limit, fell under 90% of the offered rate, or reached a system resource limit (busiest node CPU >= 90%, OS-OPT search thread pool rejections, disk utilisation >= 90%, an OS-OPT search queue of 100 or more, or backpressure: every in-flight slot taken, D-76) while the client stayed healthy at that step (judged over all samples of the step: the median of each number, the cap full on most samples, D-85; client CPU < 70%, and the timer's own scheduling lag p99 < 5 ms unless every in-flight slot was taken: then requests waited because the system answered slowly, which is backpressure, not a client limit). A reading step that is the last step of its sweep, with every in-flight slot taken and a healthy client, is `saturated: backpressure`. Each step with the cap full records the slot wait p50/p95/p99, the share of requests that waited and the cap. Ramp until saturation (D-77): after the planned steps, while the highest step is not saturated, a step at 1.5 x its rate is added (same warm-up and measure window; at most 12 extra steps or 90 minutes; driver processes about one per 150 req/s, up to 48 over both clients); the knee is the best step meeting the target below the step that saturated. The steps before the ramp come from the two-sided knee search (D-79): climb, step down when the lowest planned step is saturated, bisect to within 10%. **Not saturated = FAIL**: a unit whose client became the limit first, whose ramp reached a cap, or whose verdict is not `saturated` fails with the reason recorded (it keeps its measurements, is listed, and is not scored); TC-HOLD-01 fails when its knee failed; a hold whose source sweep has no knee is not applicable and does not fail the unit (D-90). Saturation counts node CPU from 90% (D-77; 85% in D-75). A hold sustained at the knee itself takes the knee's evidence from its sweep. A hold held below its knee takes the step above it as evidence when a fixed window of that step broke the target or the error limit, the hold's own rule (D-90). Each sweep records its stop reason and the system CPU, client CPU, scheduler lag and driver processes of every step. Tool limit (D-93): a step whose in-flight cap was full while its p99 and error rate met the target is not a saturation step; a knee or saturation verdict that such a step would set becomes a lower bound, shown as "at least X (tool limit)", and a hold at it is labelled "cap full while within target: tool limit", never "backpressure". A step whose required cap (rate x 10 s, D-96) exceeded what its driver processes carry is marked `tool_limited` and read the same way. Driver stalls and one rerun (D-108): a step above the knee in which one driver process stalled (a gap of at least 0.5 s between its sends with its requests overdue and a free in-flight slot) is `not measured: driver stall`, never a client limit or saturated; when that step reads as a client limit or a driver stall, the sweep runs it once more at the same rate and duration (`<step>-rerun`) and the verdict comes from the rerun, with both attempts kept; a rerun that again reads so fails the unit. Knees at several targets (D-95): the scored knee is at the mix's planned target; the report reads the knees at 1, 2, 5 and 10 s from the same steps, a target that no step met or that every step met shown as such.

## 12. Cost model

List prices, us-west-2, on-demand, recorded with their date in every report. Source: AWS Price List API
(`AmazonES` and `AmazonEC2` offer files); OpenSearch prices below read on 2026-11-06; EC2 prices are
**estimates to be re-read when the plan is frozen**.

| Item | OS-OPT $/h | CH $/h | In price-performance? |
|---|---|---|---|
| Data nodes | 3 x $1.602 = $4.806 | 3 x $0.9425 = $2.828 (estimate) | yes |
| Dedicated masters | 3 x m7g.large.search, about $0.14 = $0.42 (estimate) | none | yes |
| gp3 1,000 GB / 6,000 IOPS / 500 MiB/s per node | 3 x $0.233 = $0.70 ($0.122/GB-mo, $0.008/IOPS-mo, $0.064/MiBps-mo above the baseline) | 3 x $0.152 = $0.46 ($0.08, $0.005, $0.04, estimate) | yes |
| Managed storage (S3-backed) | $0.024/GB-mo x stored GB (about $0.01/h at 300 GB, estimate) | n/a | yes |
| **SUT total** | **about $5.94** | **about $3.29** | |
| Clients 2 x c7g.8xlarge | about $2.32 total (estimate) | shared | no (same for both) |
| S3 datasets, data transfer in-AZ, CloudWatch | small | small | no |

Metrics: `$/h` per SUT; **queries per dollar at SLO** = max SLO rate (TC-CON) x 3,600 / SUT $/h; **ingest $ per
billion rows** = SUT $/h x load hours / billions of rows; **storage $/month** for the M tier at list prices; serial
cost per query = hot median x SUT $/s (informational). The report states that the hardware is the same and the hourly
price is not (managed-service price vs EC2 price). Reserved/Savings Plan prices are out of scope
(D-24).

## 13. Run matrix and estimates

Durations are **assumptions** (the load rates below are assumed, not measured) and are re-estimated after the first
M-tier load in P2 (D-36). The pilot ran a smaller topology on tier S and is not used to derive engine durations. Only
the data-generation row uses a pilot measurement, of our generator. OS-OPT and CH run in parallel on their own clients.

| Step | OS-OPT h | CH h | Notes |
|---|---|---|---|
| Deploy, qualify (ENV, CAL), compat incl. G-15 template re-test, S smoke | 3 | 2 | assumption |
| Data generation tier M (once) | 2 (shared) | | 2B rows on 1 `r8g.48xlarge` (192 vCPU, 1,536 GiB, 800 GB gp3; the builder of `tools/regen/build-datasets.sh`): `obgen check` takes about 20 GiB per worker, so a 64 GiB host such as a `c7g.8xlarge` runs 2 check workers; measured on an `r8g.24xlarge` with 90 workers ([data-generation.md](data-generation.md) section 9): generate 4 min, check 17 min, upload and verify 11 min; the pre-built OS-OPT bodies come on top. The files are the same bytes on any host and worker count |
| T0 round x 3: load M (OS ~3.7 h for `obench-*` at an assumed 150k docs/s plus ~1.9 h for `obench-qlogs`; CH ~0.6 h at an assumed 1M rows/s), settle, validate incl. exact references, first-run, serial for 43 queries with warm-up (~2.2 h; 63 queries were assumed, so this is an upper bound), 4 sweeps (~3.2 h: 9 steps of 4 min plus 3 knee repeats each), under-ingest + freshness (~0.7 h), dashboards, alerts, time-range scaling, isolation (~1.5 h) | 3 x 13.2 = 39.6 | 3 x 8.2 = 24.6 | assumption; CH hosts stopped while idle |
| T0 once-only: TC-AA-01 and TC-SCL-01 in round 1 (~1.1 h), TC-SOAK-01 and TC-LIM-01 in round 3 (~2.5 h) | 3.6 | 3.6 | |
| T1 tuning trials: 4 slots on the rehearsal stack, each a tier M load at the frozen setting, TC-STO-01, TC-VAL-01 and TC-SER-01 (assumption: ~5.5 h per slot, D-63) | 22 | 22 (same stack) | |
| T1 round x 2 (the Must tests of the test strategy plus TC-CON-04 and TC-DSH-01) | 2 x 12.2 = 24.4 | 2 x 7.2 = 14.4 | |
| TC-SER-03 cold test (not run on the tested build, D-43; hours kept for a build where G-16 passes): deploy the cold-test domain, load the three indices of M with 1 replica (~7 h), 2 rounds x 12 queries x one reboot cycle (OS-OPT ~30 min, CH ~5 min per cycle), delete | 20 (cold-test domain) | 2 | assumption; G-16 measures the cycle time in P1; runs beside T0 round 3 |
| Report, archive, teardown | 1 | 1 | |
| **Total deployed hours** | **about 80 + 20 (cold-test domain)** | **about 56** | |

| Cost item | $ (estimate) |
|---|---|
| OS-OPT SUT 80 h x $5.94 | 475 |
| OS-OPT cold-test domain 20 h x $5.96 (replica storage included) | 119 |
| CH SUT 56 h x $3.29 | 184 |
| Clients (2 x 80 h + 1 x 20 h) x $1.16 | 209 |
| Data generation, S3, CloudWatch | 30 |
| Subtotal | 1,017 |
| **With 30% contingency** | **about 1,320** |

What drives the increase over plan v0.3: the second OS-OPT logs layout for suite Q (~1.9 h per round), 27 more
queries in the serial test, a fourth sweep, the scenario tests, and the sweep time recomputed from its step schedule.
The test strategy (section 7) lists what is cut first if the budget is tight.

Final reproduction run (execution plan P4): fresh deploy from the reproducibility package, one T0 round,
about 15 h and $155; its results must fall inside the T0 CIs or the difference is reported.

**Re-estimate after the first M-tier load (D-36, v0.5).** The table above is the v0.4 estimate for one stack running
the rounds in sequence. The first M-tier load, at the pre-sweep loader setting with one index after another, took
longer than assumed, and the campaign now runs each job on its own stack (D-50 to D-55). Per-job stack-hours of the
headline topology (all hosts of a stack run for the whole job), costed at the section 12 rates (OS-OPT $5.94 + CH
$3.29 + 2 clients x $1.16 = about $11.55 per stack-hour). Durations stay estimates until the loader sweep fixes the
load time.

| Job (stack) | Stack-hours | $ (estimate) |
|---|---|---|
| Rehearsal round, not scored (D-55), then the T1 time box on the same stack | ~23 + ~8 | ~360 |
| Full-size loader sweep (D-50), own stack | ~7 | ~80 |
| T0 rounds 1-3, one stack each, in parallel (D-52) | 3 x ~20 | ~690 |
| Reproduction round, fresh stack (P4) | ~20 | ~230 |
| T1 rounds 1-2, one stack each, in parallel | 2 x ~16 | ~370 |
| Campaign controller (1 small host, about 4 days) | | ~15 |
| Data generation, S3 in both accounts, CloudWatch | | ~40 |
| Throughput post-plan (D-71): about 4 h on each of 6 stacks (3 T0 rounds, reproduction, 2 T1 rounds), systems in parallel; if the computed time exceeds 7 h per round, the 25% level of TC-CON-05 is dropped and the reason recorded | 6 x ~4 | ~280 |
| Subtotal | ~174 | ~2,065 |
| **With 30% contingency** | | **about 2,680** |

The cold-test domain (about $119) drops out (D-43). What raises the total: the rehearsal round, a deploy and
qualification per stack instead of one for all rounds, and CH and client hosts running for a whole job. The rounds
finish about 4 days earlier than in sequence.
Optional TC-SCL-02 (tier L): about +40 h OS-OPT and +$300.


**Re-estimate for the method changes D-94 to D-100.** Per round, wall time on one stack (estimates; both systems in
parallel, TC-ING-01 one system at a time):

| Round | Before (archived) | Added | After (estimate) |
|---|---|---|---|
| Full plan (`headline-T0.yaml` + `throughput.yaml`) | about 12 h + 4.5 h post-plan + 1.4 h D-84 secondary = about 17.6 h | OS-OPT `qlogs_tpl` load +0.5 h; TC-VAL-01 qlogs queries on `qlogs_tpl` +0.1 h; TC-SER-04 (CH alone) +0.1 h; TC-SER-05 (OS-OPT alone) +0.3 h; D-95 brackets on TC-CON-01..04, about 5 extra 4-minute steps each on the slower system, +1.3 h; D-97 drain waits, mostly seconds, up to 300 s after steps with OS-OPT timeouts, +0.2 h; the D-84 secondary post-plan no longer runs, -1.4 h | about 18.7 h (18 to 19.5 h) |
| M-core (`m-core-q.yaml`) | about 4.3 h | OS-OPT `logs` load +1.4 h (D-99); `qlogs_tpl` load +0.5 h; TC-SER-04 and TC-SER-05 +0.1 h; brackets on TC-CON-04 +0.4 h; drain waits +0.1 h; TC-VAL-02 moved into the round from its own run, about 4 min (D-98) | about 6.8 h |

The serial and validation tests take the same time as before: unique texts change windows, not the number of
executions. The in-flight cap (D-96) changes no step's length.

**Re-estimate for the ClickStack schema in every test (D-144).** Every test runs on OS-OPT and on both ClickHouse
schemas; the two schemas share the ClickHouse nodes and run one after the other on the ClickHouse lane, beside
OS-OPT's lane. A test whose ClickHouse unit was shorter than OS-OPT's (the loads of OS-OPT aside, the serial tests)
adds little; a test with a fixed step schedule (the open-loop sweeps, the stream tests, dashboards, alerts,
isolation) takes about twice its former wall time, because the ClickHouse lane now holds two units of OS-OPT's
length. TC-ING-01 loads one system at a time, so the ClickStack load adds in full.

| Round | Before | Added | After (estimate) |
|---|---|---|---|
| Full plan (`headline-T0.yaml` + `throughput.yaml`) | about 18.7 h | ClickStack load +0.6 h; TC-VAL-01/02 +0.2 h; TC-SER-04 +0.1 h; sweeps TC-CON-01..04 +3.2 h; TC-MIX-01 and TC-FRS-01 +0.7 h; dashboards, alerts, isolation +1.5 h; throughput post-plan (TC-CON-05, hold, peaks) +4.5 h | about 29.5 h |
| M-core (`m-core-q.yaml`) | about 6.8 h | ClickStack load +0.6 h; validation and TC-SER-04 +0.3 h; SAT-PROBE, TC-CON-04, its hold and peak on M-Q +1.5 h | about 9.2 h |
| P0 rounds (`p0-M.yaml`, `p0-S.yaml`, `p0-XS.yaml`) | campaign figures | ClickStack load (XS about 1 min, S 0.1 h, M 0.6 h), validation and TC-SER-04 (XS 3 min, S 0.2 h, M 0.4 h) | the `estimate_h` of `campaigns/p0-*-v2.yaml` |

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
8. Every measured phase states its bottleneck class with the evidence (section 9).
9. Results are shown per query, per level and per use case (D-104), for OS-OPT against each ClickHouse schema on its own (D-139).
10. Throughput results (TC-CON-05, TC-HOLD-01, TC-PEAK-01) state that they ran after the round's other tests, on the same load; the short-step knee, the sustained rate and the peak are shown side by side per mix.
11. Every schema definition is shown in full (D-125): each file under `schemas/` verbatim with its sha256 and the hash the run recorded, the statements the loaders sent, the live ClickHouse tables of every node (with a diff against the repository DDL and a per-node identity check) and the live OS-OPT indices (D-120), the canonical Parquet schema, and a field map generated from the loader code with a check that every column and field of every live schema is in it.

## 15. Acceptance criteria ("benchmark complete")

| # | Criterion |
|---|---|
| 1 | Test plan frozen: its hash is recorded in `versions.lock.json` of every run |
| 2 | T0: 3 valid rounds per system for TC-ING-01, TC-STO-01, TC-SER-01/02 (all 41 queries), TC-CON-01..04, TC-DSH-01, TC-ALR-01, TC-WIN-01, TC-ISO-01, TC-MIX-01, TC-FRS-01, and the throughput post-plan TC-CON-05, TC-HOLD-01, TC-PEAK-01 (D-71); TC-AA-01 and TC-SCL-01 valid in round 1, TC-SOAK-01 and TC-LIM-01 run in round 3; TC-SER-03 2 valid rounds if G-16 passed in P1 (D-19) |
| 3 | T1: 2 valid rounds per system for the Must tests of the test strategy, TC-CON-04 and TC-DSH-01, plus the throughput post-plan (D-71); the reproduction round runs the post-plan too |
| 4 | Every scored query passes G-02 in every round it is scored; exclusions listed |
| 5 | All gates evaluated and published per unit; no unexplained invalid unit |
| 6 | Archive complete in S3 with checksums; environment torn down; spend reported against the estimate |
| 7 | Report, reproducibility package (configs, versions incl. CH tag + commit, generator, seed, queries, harness, instructions) and blog abstract delivered |

## Appendix A. T0 configuration baseline

| Side | Item | T0 value | Source |
|---|---|---|---|
| OS-OPT | logs index | `schemas/opensearch/obench-logs-index.json`: the reference definitions' logs body without the four settings 3.7 lacks (D-131, D-133) | reference definitions |
| OS-OPT | spans index | `schemas/opensearch/obench-spans-index.json`: the reference definitions' spans body plus `events` as `nested` (D-132) | reference definitions |
| OS-OPT | template re-test | `schemas/opensearch/otel-*-template.json` (verbatim AWS templates), loaded with the repro data set per run (G-15) | pilot "Index sort bug" |
| OS-OPT | shards / replicas / refresh | 6 / 0 / service default, as the index bodies give them (D-131); no cluster setting is set (D-270): the domain's own settings, `search.concurrent.max_slice_count` among them, are recorded with their source by G-14 before every unit and shown in every report (D-271); every run expects `search.concurrent.max_slice_count` equal to a data node's processor count (16 on or2.4xlarge.search), which the domain's owner sets, unless its plan or job names another value (D-378, D-403) | reference definitions |
| OS-OPT | `analytics.shard_bucket_oversampling_factor` | service default (1.5 on the tested build `OpenSearch_3_7_R20261023-P2`; the docs give 0.0). The service refuses to change it (HTTP 401), so top-N answers are compared with the exact CH answer and a difference is reported as approximate with its measured error (D-32); recorded by G-14 | AWS docs; pilot E1; smoke |
| OS-OPT | `plugins.ppl.join.subsearch_maxout` | service default (50,000), cannot be changed (HTTP 401); not applied on the OPTIMIZED engine's analytics route, where a join reads its whole right side; a join whose right side reaches it fails G-13 only when the plan caps it (D-35, D-182) | pilot E1; smoke |
| OS-OPT | other defaults recorded | `plugins.query.size_limit` 10,000, `plugins.query.buckets` 10,000, `plugins.ppl.query.timeout` 300 s, `plugins.calcite.enabled` true, `analytics.mpp.enabled` false (as reported by the tested build, E1) | `_cluster/settings?include_defaults` |
| CH | tables | `schemas/clickhouse/clickstack/` (D-135, D-158), as `*_local` on every node + `Distributed`; `schemas/clickhouse/exporter/` is kept only for runs recorded with system ch | ClickStack seed DDL |
| CH | server config | release defaults; `listen_host` private IP; HTTPS 8443; users with password; `max_server_memory_usage_to_ram_ratio` default | `infra/` |
| CH | insert | `INSERT ... FORMAT Parquet` per file; `async_insert=0` set per load session (default on since 26.2; set off so loads are synchronous on both sides), Distributed foreground insert; every setting used has `tier = 'Production'` (E7) | ClickHouse 26.2 release notes; pilot E7 |
| Both | percentile / distinct functions | default documented functions (CH `quantile`, `uniq`; OS-OPT `percentile`, and `distinct_count_approx` for distinct counts, `dc` / `distinct_count` before D-250); exact reference CH `quantileExact`, `uniqExact`, untimed (D-25, D-250) | workloads.md section 3 |

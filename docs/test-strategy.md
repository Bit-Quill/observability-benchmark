# Test strategy

This document explains why the benchmark exists, which questions it answers, and how it keeps the comparison fair.
The [test plan](test-plan.md) holds the procedures, gates and numbers, the [workloads](workloads.md) hold the queries,
and the [glossary](glossary.md) defines the labels.

## 1. Questions the benchmark answers

The benchmark compares OS-OPT (Amazon OpenSearch Service with the Optimized engine) with open-source ClickHouse (CH)
on matched hardware, for observability logs and traces. The last column says whether the published campaigns
`p1-os39-np2` and `p1-os39-np2-w2` answer the question; the other tests are defined and supported
([test plan section 7](test-plan.md#7-test-cases)).

| # | Question | Tests | Headline metric | Published |
|---|---|---|---|---|
| Q1 | How fast does each system load the same logs and spans? | TC-ING-01 | rows/s; time to queryable; time to settled | yes |
| Q2 | How much storage does the same data take? | TC-STO-01 | bytes per row | yes |
| Q3 | How fast are single queries, hot, first-run and cold? | TC-SER-01, TC-SER-02, TC-SER-03 | hot median per query; geometric mean of the ratios per level and per use case | hot and first-run |
| Q4 | How much query traffic does each system serve inside a latency target? | TC-CON-01..04, TC-DSH-01, TC-ALR-01 | highest rate at the p99 target; dashboards and alert rules served | no |
| Q5 | How do queries behave while data streams in, and how fresh are the results? | TC-MIX-01, TC-FRS-01 | p99 under ingest; ingest-to-visible lag | no |
| Q6 | Do interactive queries stay fast next to heavy ones, and over hours? | TC-ISO-01, TC-SOAK-01 | p99 inflation; p99 drift per hour | no |
| Q7 | How does latency grow with the time range and with the data volume? | TC-WIN-01, TC-SCL-01, TC-SCL-02 | latency ratio per step | time range (W1); volume through tiers XS, S, M |
| Q8 | What happens when a query exceeds a limit, and what can each system not express? | TC-LIM-01, TC-CAP-01, TC-SER-06 | outcome per query; capability table | over-limit queries (TC-SER-06) |
| Q9 | What does each system cost for the same work? | [test plan section 12](test-plan.md#12-cost-model) | $/h; queries per $ at the target; ingest $ per billion rows | $/h and ingest $ per billion rows |
| Q10 | What is each system's highest sustained throughput, with and without concurrent writes? | TC-CON-05, TC-HOLD-01, TC-PEAK-01 | read rate at the target per write level; rate held for 20 min; peak rate | no |

## 2. Fairness principles

| # | Principle | Rule |
|---|---|---|
| P1 | Same hardware where it can be controlled | Equal node count, vCPU, memory and volumes. Every difference that cannot be removed is listed in the report ([test plan section 3.1](test-plan.md#31-mapping)). |
| P2 | Same bytes | Both systems load the same Parquet files in the same order. After every load, row counts by group and value totals are compared with the files (G-03). |
| P3 | Same question | Every query's answers are compared before it is timed. Approximate aggregates are compared with an exact reference, never with each other (G-02). |
| P4 | Stated baseline first | The headline (T0) uses ClickStack's published tables at ClickHouse's server defaults, and the published OS-OPT index layouts at the service defaults except the cluster settings the report lists (`search.concurrent.max_slice_count` is 16, where AWS documents 2). Tuning (T1) runs the same number of committed candidates per system and picks by a rule fixed in advance. |
| P5 | Same measurement | One driver, one client clock, pooled connections, uncompressed responses, the same seeded arrivals and parameter values on both systems. |
| P6 | Same cache treatment | Hot, first-run and cold are defined once and applied to both systems. Every timed text is unique on its load, and the result caches of both systems are off ([test plan section 8](test-plan.md#8-cache-warm-up-and-temperature-protocol)). |
| P7 | Nothing silent | Errors, partial results, truncation and retries are counted. A unit that fails a gate is kept, marked and listed. |
| P8 | Fixed before timing | Query texts, rules, tolerances, latency targets and the tie rule are fixed before each campaign's timed runs. Every run records the hashes of the plan and the query catalog. Between campaigns, layouts and query texts were revised with the earlier results known; the decision log records each revision (D-412). |
| P9 | Not only our own queries | The query set merges our own suites with two sets written by others: the OTel logs PPL query set v1.2 and the engine test queries. |
| P10 | Scoped results | Every result holds for this workload, data, hardware and configuration only. |

## 3. Workload sources

The W1 query set merges the suites below ([workloads](workloads.md)). Where two source queries ask the same question,
one query runs and records the other as covered. W2 has its own 19 queries over one container-log table
([workloads](workloads.md) section 6).

| Suite | Signal | Origin | What it adds |
|---|---|---|---|
| S | logs | SRE and on-call workflows | error triage, newest rows, trace lookup, term and phrase search |
| A | spans, logs | developer and APM workflows | percentiles, rate, error and duration metrics, waterfalls, joins |
| L | logs, spans | analyst and capacity workflows | 7-day ranges, high-cardinality distinct counts, regex and LIKE scans |
| Q | logs | OTel logs PPL query set v1.2, written independently (QA dashboard and alerting, QB search and investigation) | fields parsed from the body at query time (`rex`, `spath`), unsorted `head`, `dedup`, `eventstats`, `timechart`, conditional `eval`, high-cardinality groups |
| engine tests | logs, spans | the engine test queries, written for the benchmark schema | engine commands the other suites do not exercise (for example `patterns`, `parse`) |

## 4. Scenarios

| Situation | Tests |
|---|---|
| An engineer runs one query, for example a trace lookup, an error search or a weekly capacity question | TC-SER-01, TC-SER-02 |
| The time picker widens from 15 minutes to 7 days | TC-WIN-01 |
| A dashboard refreshes every 30 s; alert rules evaluate every minute | TC-DSH-01, TC-ALR-01 |
| Many users query at once | TC-CON-01..04 |
| Data arrives while people query it | TC-MIX-01, TC-FRS-01, TC-CON-05 |
| A heavy ad-hoc query shares the cluster with dashboards | TC-ISO-01 |
| A cluster serves for hours | TC-SOAK-01 |
| A backfill or bulk load | TC-ING-01 |
| The data volume grows | tiers XS, S and M; TC-SCL-01, TC-SCL-02 |
| A runaway query | TC-SER-06, TC-LIM-01 |

## 5. Known failure modes and their controls

Each row is a way a benchmark of these two systems can give a wrong or misleading result, and the control that
prevents it here.

| # | Failure mode | Control |
|---|---|---|
| F1 | The managed nodes' processor is not documented, so "same hardware" can be false. | The report labels the processor class "assumed" ([test plan section 3.1](test-plan.md#31-mapping)). |
| F2 | Instances of one type differ by several percent in CPU speed. | ClickHouse hosts are measured and a slow host is replaced (TC-ENV-04). OS-OPT nodes cannot be replaced, which the report states. |
| F3 | Approximate percentiles and distinct counts differ between engines. | Each is compared with an exact reference within a tolerance fixed in advance. |
| F4 | Top-N over shards drops long-tail terms without an error. | OS-OPT top-N answers are compared with the exact ClickHouse answer, and the error is reported. |
| F5 | Ties at a `LIMIT` make two correct answers look different. | Tie-aware equivalence rules ([workloads](workloads.md) section 3). |
| F6 | Tokenizers and case rules differ in text search. | Planted tokens, an OS-OPT tokenizer that splits as ClickHouse's text index does, and generator invariants checked on the loaded data (G-17). |
| F7 | A failed shard or tripped breaker returns partial results with a success status. | Cluster health before and after every unit (G-04); errors counted (G-07). |
| F8 | Result caps truncate answers without a flag. | Row-count checks against the caps (G-13). |
| F9 | A result cache answers a repeated query. | Every timed text is unique on its load; the result caches of both systems are off. |
| F10 | Warm-up effects continue past the first executions. | 10 recorded warm-up executions per query; the warm-up curve is reported. |
| F11 | Two identical passes on one system differ by several percent. | The A/A test (TC-AA-01) feeds the tie rule. |
| F12 | Closed-loop load hides queueing delay. | Open-loop arrivals in every throughput test. |
| F13 | The client, not the system, is the limit. | Client CPU and scheduler-lag gates (G-06); several driver processes over both clients; a throughput test fails when the client is the limit first. |
| F14 | Small latencies include a fixed request cost. | The driver floor and the query-path floor are measured (TC-CAL-01, TC-CAL-02). |
| F15 | Server-reported time leaves out client-visible time. | Client round-trip time is the only latency source. |
| F16 | Response decompression costs differ by client. | Uncompressed responses on both systems. |
| F17 | A service update changes the system during a run. | Pinned versions and service software, checked before every unit (G-01). |
| F18 | One load lays data out differently from another. | Every round loads fresh; S and M ran on two stacks each, and both results are shown. |
| F19 | Background merges after a load change query speed. | Time to queryable and time to settled are both reported; timed tests wait for merges to settle. |
| F20 | A forced full merge, not a production practice, favours one engine. | No forced merge on either system. |
| F21 | Volume IOPS or throughput limits cap a load. | Throttle metrics recorded; each phase names its bottleneck ([test plan section 9](test-plan.md#9-measurement)). |
| F22 | Non-GA features enter a configuration. | ClickHouse settings must be `Production` tier (G-11); only GA managed features on OS-OPT. |
| F23 | The authors pick queries that favour one engine. | Two independently written query sets in the W1 set (P9). |
| F24 | One layout favours one engine's queries. | The published OS-OPT layouts index the trace id and the log body (with ClickHouse's tokenizer) as ClickStack's tables do; they do not build ClickStack's attribute-map, session id and span-name text indexes, and OS-OPT indexes `severity.text`, which ClickHouse does not ([test plan 3.2](test-plan.md#32-topology)). Both logs sorts put time first, and both spans sorts are service, span name, time. The report compares both systems' index sets field by field. |
| F25 | Unequal tuning effort. | The same candidate count per system and a selection rule committed before any trial ([test plan section 6](test-plan.md#6-tuning-tiers)). T1 did not run. The T0 OS-OPT layouts were revised over several campaigns with AWS's OpenSearch team, while ClickHouse kept ClickStack's published tables from D-158 on: T0's effort was not equal, and the larger share went to OS-OPT (D-412). |
| F26 | Hidden managed defaults differ from the documentation. | The tracked OS-OPT cluster settings are read before every unit and reported with their source (G-14). |
| F27 | Harness defects. | Unit tests, rules tested on known answers, quick mode on tiers XS and S before full-size work, and a driver cross-check against an independent HTTP client (TC-CAL-01). |
| F28 | The loader, not the engine, limits ingest. | A full-size loader sweep per system picks the loader setting by a fixed rule; the OS-OPT per-bulk wait is reported (TC-ING-01). |
| F29 | Stacks differ by placement, host CPU or service software. | One AZ ID and one service software build for every stack; ClickHouse hosts qualified per stack; the spread between stacks is reported. |
| F30 | A load request with an unknown outcome is sent again and its rows are indexed twice. | An ambiguous outcome stops the load; the row check fails on any duplicate (G-03). |
| F31 | Requests signed while queued expire before they are sent. | Requests are signed right before the send. |
| F32 | A rate sweep starts above the system's limit and finds no knee. | A two-sided knee search: step down from a saturated first step, step up past the planned steps, bisect. |
| F33 | Answers are checked on fewer parameter sets than the timed tests use. | TC-VAL-02 checks every query on all 12 literal sets before any timed test. |
| F34 | A query answers nothing for most parameter values, so its latency measures an empty answer. | Such a query is not scored (G-20). |
| F35 | The live view shows a unit as running, or a run as complete, when it is not. | One status rule for every display, with liveness and freshness checks; a run is complete only when its report loads. |

## 6. Test levels

| Level | Where | Exit |
|---|---|---|
| L0 Unit | CI | generator determinism, equivalence rules on known answers, renderer, gates and report builder pass |
| L1 Functional probes (E10) | tier S | every catalog query ran on both engines; each is verified, fixed or listed in TC-CAP-01 with the reason |
| L2 Quick mode | tiers XS and S, every test shortened | every test runs end to end; no number is compared |
| L3 Qualification | the stack of the run | TC-ENV-01..04, TC-CAL-01 and COMPAT pass |
| L4 Headline (T0) | tiers XS, S and M | valid units for the plan's tests ([test plan section 15](test-plan.md#15-acceptance-criteria)) |
| L5 Tuned (T1) | tier M | the selection record is frozen before the T1 rounds |
| L6 Reproduction (P4) | a fresh deploy | one T0 round inside the earlier rounds' intervals, or the difference reported |

## 7. Priorities

| Priority | Tests |
|---|---|
| P0 | TC-ENV-01..04, TC-CAL-01, TC-CAL-02, COMPAT, TC-VAL-01, TC-VAL-02, TC-SER-01, TC-SER-02, TC-SER-04, TC-SER-06, TC-AA-01, TC-CAP-01, and a load that passes G-03 on both systems |
| P1 | TC-STO-01 |
| P2 | TC-ING-01, TC-ING-02 (optional), SAT-PROBE, TC-CON-01..05, TC-HOLD-01, TC-PEAK-01 |
| P3 | TC-MIX-01, TC-FRS-01, TC-DSH-01, TC-ALR-01, TC-WIN-01, TC-ISO-01, TC-SOAK-01, TC-LIM-01, TC-SCL-01, TC-SCL-02 (optional), T1 rounds |
| Not run | TC-SER-03 (cold): gate G-16 failed on the tested build |

A round that completes the P0 tests is a complete result. P3 is cut first, then P2, then P1. The P0 tests and the
answer gate are never cut. Every round loads its tier and passes the row check (G-03), because every test reads
loaded data.

## 8. Scoring

| Item | Rule |
|---|---|
| Category scores | Geometric mean of the per-query OS-OPT / CH ratios of the hot medians: per level, per use case (use cases overlap) and over all scored queries. The per-query table is always beside them. |
| Excluded | Queries that fail the answer check, are listed in TC-CAP-01, or fail on the engine side in a serial test; each is listed with the reason. |
| Verdicts | Per query: "OS-OPT faster", "CH faster" or "no measurable difference", by the tie rule ([test plan section 10](test-plan.md#10-statistics)). Counts of verdicts cover the scored set only. |
| Concurrency | The highest rate at the p99 target per mix; dashboards and alert rules served; the read rate per write level and the sustained rate beside the short-step knee. |
| Informational | `Q0`, first-run latency per query, TC-SER-04, TC-SER-06, the SLO-free peak, warm-up curves, TC-SOAK-01, TC-LIM-01, TC-CAP-01, OpenSearch SQL variants, explain plans, bottleneck classes. |

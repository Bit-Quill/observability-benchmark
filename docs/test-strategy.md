# Test strategy

This document says what the benchmark must answer, which situations it covers, and how fairness is protected. The
[test plan](test-plan.md) holds the procedures, gates and numbers; the [workloads](workloads.md) hold the queries.

## 1. Questions the benchmark answers

| # | Question | Tests (test plan section 7) | Headline metric |
|---|---|---|---|
| Q1 | How fast does each system load the same logs and spans, and when are they queryable and settled? | TC-ING-01 | rows/s; time to queryable; time to settled |
| Q2 | How much storage does the same data take? | TC-STO-01 | bytes per row |
| Q3 | How fast are interactive queries of each persona, hot, first-run and cold? | TC-SER-01, TC-SER-02, TC-SER-03 | hot median per query; geomean ratio per level and per use case (D-104) |
| Q4 | How much query traffic does each system serve inside a latency target? | TC-CON-01..04, TC-DSH-01, TC-ALR-01 | max rate at the p99 target; dashboards and alert rules served |
| Q5 | How do queries behave while data streams in, and how fresh are the results? | TC-MIX-01, TC-FRS-01 | p99 under ingest; ingest-to-visible lag |
| Q6 | Do interactive queries stay fast next to heavy ones, and over hours? | TC-ISO-01, TC-SOAK-01 | p99 inflation; p99 drift per hour |
| Q7 | How does latency grow with the time range and with data volume? | TC-WIN-01, TC-SCL-01, TC-SCL-02 | latency ratio per step |
| Q8 | What happens when a query exceeds a limit, and what can each system not express? | TC-LIM-01, TC-CAP-01 | outcome class per query; capability table |
| Q9 | What does each system cost for the same work? | section 12 | $/h; queries per dollar at the target; ingest $ per billion rows |
| Q10 | What is each system's maximum sustained throughput, reads only and reads while writes run, and where does it saturate? | TC-CON-05, TC-HOLD-01, TC-PEAK-01 (after the round's plan, D-71) | max read rate at the p99 target per write level; max sustained rate over 20 min; peak achieved rate |

## 2. Fairness principles

| # | Principle | Rule |
|---|---|---|
| P1 | Same hardware where it can be controlled | equal node count, vCPU, memory and volumes; every difference that cannot be removed is listed in the report (test plan 3.1) |
| P2 | Same bytes | every system loads the same Parquet files in the same order; row counts by group and value totals are compared with the files after every load (G-03, D-138) |
| P3 | Same question | every query's answers are compared before it is timed; approximate aggregates are compared with an exact reference, never with each other (G-02) |
| P4 | Documented baseline first | the headline (T0) uses each system's documented configuration; tuning (T1) runs the same number of committed candidates per system and picks by one rule fixed in advance (D-62) |
| P5 | Same measurement | one driver, one client clock, keep-alive connections, uncompressed responses, the same seeded arrival and literal sequence on both systems |
| P6 | Same cache treatment | hot, first-run and cold are defined once and applied to both (test plan section 8) |
| P7 | Nothing silent | errors, partial results, truncation and retries are counted; a unit that fails a gate is kept, marked and listed |
| P8 | Fixed before timing | query texts, rules, tolerances, latency targets and the tie rule are frozen in plan v1.0 (its hash is in every run's lock file); a later change is a logged deviation |
| P9 | Not only our own queries | the unified query set merges our persona suites with two sets written independently of them (the OTel logs query set v1.2, run on the layout it specifies, and the engine test queries), so the result does not rest only on queries chosen for this benchmark |
| P10 | Scoped results | every result holds for this workload, data, hardware and configuration only |

## 3. Workload sources

| Suite | Queries | Signal | Origin | Index on OS-OPT | What it adds |
|---|---|---|---|---|---|
| S | 12 | logs | SRE / on-call workflows | `obench-logs` (the reference definitions' logs body, D-131) | error triage, tails, trace lookup, term and phrase search |
| A | 12 | spans, logs | developer / APM workflows | `obench-spans`, `obench-logs` | percentiles, RED metrics, waterfalls, joins |
| L | 12 | logs, spans | analyst / capacity workflows | same | 7-day ranges, high-cardinality distinct counts, regex and LIKE scans |
| Q | 27 | logs | OTel logs query set v1.2, written independently (QA dashboard/alerting 12, QB search/investigation 15) | `obench-logs` (one index for every logs query since D-140) | fields parsed from the body at query time (`rex`, `spath`, phrases over key=value and JSON bodies), unsorted `head` (early termination), `dedup`, `eventstats`, `timechart`, conditional `eval`, high-cardinality pod groups, a 10,000-row fetch |

Where source queries asked the same question, the unified set runs one and records the others as covered (D-104): for example Q7 (S1) covers QA3.
Suite Q may still grow. It is re-synced from its source before the plan is frozen; queries added after the freeze run
as an addendum, reported separately.

## 4. Scenarios

| Situation | Tests | Suites | Scored |
|---|---|---|---|
| An on-call engineer opens a dashboard; panels refresh every 30 s | TC-DSH-01, TC-SER-01 | QA, S | yes |
| Alert rules evaluate every minute | TC-ALR-01 | QA, S | yes |
| An incident is investigated: recent errors, raw lines, fields parsed on the fly | TC-SER-01, TC-CON-04 | QB, S | yes |
| A trace is followed across logs and spans | TC-SER-01 | S6, A3, A7 | yes |
| A service owner looks for slow operations | TC-SER-01, TC-CON-02 | A | yes |
| A capacity review over a week of data | TC-SER-01, TC-WIN-01 | L | yes |
| The time picker widens from 15 minutes to 7 days | TC-WIN-01 | QA, QB, S, A | yes |
| Dashboards and a heavy ad-hoc query share the cluster | TC-ISO-01 | S, L, QB | yes |
| Data arrives continuously while people query it | TC-MIX-01, TC-FRS-01 | S | yes |
| Dashboards and searches at full load while the pipeline keeps writing | TC-CON-05 | mix M-MIX | yes |
| A busy hour at the rate a short test called safe | TC-HOLD-01 | mixes M-SRE, M-APM, M-MIX, M-Q | yes |
| Traffic beyond any latency target | TC-PEAK-01 | mixes M-SRE, M-APM, M-MIX, M-Q | informational |
| A backfill or bulk load | TC-ING-01 | logs, spans | yes |
| The first queries after a restart or a fresh load | TC-SER-03, TC-SER-02 | 12 cold queries; all | yes |
| A cluster that has been serving for hours | TC-SOAK-01 | mix M-MIX | informational |
| The data volume grows | TC-SCL-01, TC-SCL-02 | all | yes |
| A runaway query | TC-LIM-01 | selected heavy queries | informational |

Query shapes covered (ids are examples, not the full list):

| Shape | Queries |
|---|---|
| count over a window | QA1, L12 |
| top-N on a low-cardinality key | S1, QA3, A8 |
| top-N on a high-cardinality key (grows with volume) | QA4, QA5, QB14, L9 |
| distinct count (approximate on both) | QA8, QA9, QB10, S8, A12, L3, L11 |
| percentiles (approximate on both) | A1, A2, A10, L2, L10 |
| time buckets | QA6, QA7, S2, S11, A2, L1 |
| conditional aggregation | QA10, QA11, QA12, A6 |
| full-text term, phrase, LIKE, regex | S3, S4, QA2, QB15, L6, L7 |
| fields parsed from the body at query time | QB7-QB11, QA11 |
| point lookup | S6, A3 |
| newest-N rows, sorted | QB1, S5, S10 |
| any N rows, unsorted (early termination) | QB2, QB3, QB4, QB7, QB12, QB13 |
| wide fetch at the result cap | QB5 |
| dedup and per-row window aggregates | QB12, QB13, QB14 |
| joins (self and cross-signal) | A5, A7 |

## 5. Known failure modes and their controls

Each row is a way a benchmark of these two systems can give a wrong or misleading result, and the control that
prevents it here.

| # | Failure mode | Control |
|---|---|---|
| F1 | The managed nodes' processor is not documented, so "same hardware" may be false | the report labels it "assumed" until confirmed (test plan 3.1, D-04) |
| F2 | Instances of one type differ by several percent in CPU throughput | CH hosts are qualified and moved (TC-ENV-04); OS-OPT nodes cannot be, which the report states |
| F3 | Approximate percentiles and distinct counts differ between engines | each compared with an exact reference within a pre-set tolerance (D-25) |
| F4 | Top-N over shards drops long-tail terms, sometimes without an error | OS-OPT top-N compared with the exact CH answer and its error measured and reported (D-32); answers checked on every load (G-02) |
| F5 | Ties at a `LIMIT` make two correct answers look different | tie-aware rules (`topn_ties`, `sorted_prefix`, `any_n`, workloads section 3); a query that returns one sample row per group is compared on its key columns, with the sample row checked against the window (D-81) |
| F6 | Tokenizers and case rules differ in text search | planted tokens, case-insensitive ClickHouse functions, generator invariants checked on both engines |
| F7 | A failed shard or tripped breaker returns partial results with success status | cluster health before and after every phase; error counting (G-04, G-07, D-37) |
| F8 | Result caps truncate answers without a flag | row-count checks (G-13) |
| F9 | Result caches answer repeated queries | rotated literals and windows; cache counters recorded (D-20) |
| F10 | JIT and cache warm-up continue past the first few executions | 10 recorded warm-up executions per query; the warm-up curve is reported (TC-SER-01) |
| F11 | Two identical back-to-back passes differ by several percent | A/A check (TC-AA-01); its drift feeds the tie rule; extra round on high variance |
| F12 | Closed-loop load hides queueing delay | open-loop arrivals (D-23) |
| F13 | The client, not the system, is the limit | client CPU and scheduler-lag gates; clients sized for their sustained network baseline (G-06, D-10); a step with every in-flight slot taken is judged on the driver's own lag, and its slot wait is reported as system backpressure (D-76); every throughput test ramps until the system saturates and fails when the client is the limit first (D-77), judged over the measured requests only, not the warm-up (D-82); open-loop steps run in several driver processes over both clients, because one process schedules only a few hundred requests per second within the lateness limit (D-75) |
| F14 | Latency at very low request rates is higher than at moderate rates | driver floor measured (TC-CAL-01); every sweep step published |
| F15 | Server-reported time leaves out client-visible time | client round trip only (D-21) |
| F16 | Response compression costs differ by client | uncompressed responses on both |
| F17 | A service update changes the system mid-run | version pinning and per-unit checks (G-01) |
| F18 | Each load lays data out differently | 3 fresh loads; confidence intervals over rounds (D-22) |
| F19 | Background merges after a load change query speed | queryable and settled times both reported; timed tests start after settle; TC-MIX-01 measures unsettled data |
| F20 | A forced full merge, not a production practice, favours one engine | no forced merge on either side in T0 |
| F21 | Volume IOPS or throughput limits cap a load | throttle metrics recorded; the bound resource is named per test (test plan section 9) |
| F22 | Non-GA features enter a configuration | `Production`-tier check (G-11); only GA managed features on OS-OPT |
| F23 | The benchmark authors pick queries that favour one engine | the OTel-set and engine test queries in the unified set (P9) |
| F24 | One layout favours one engine's queries | each query runs on the layout written for it (`data`); T1 lets each side change its layout |
| F25 | Unequal tuning effort | same candidate count and trial plan per system, selection rule committed before any trial, no manual choice (test plan section 6) |
| F26 | Hidden managed defaults differ from the documentation | defaults read from the domain every unit; deviations listed (G-14) |
| F27 | Harness defects | unit tests, a checker run on known answers, a dry run, and a driver cross-check against an independent HTTP client (TC-CAL-01) |
| F28 | The loader, not the engine, limits ingest, so one system's ingest result is understated | full-size loader sweep per system on its own stack, plan rule, grid extended at its edge; the OS-OPT per-bulk wait is measured and reported (TC-ING-01, D-50, D-56) |
| F29 | Rounds on separate stacks differ by placement, host CPU or service software | same AZ ID and pinned service software checked on every campaign poll; CH hosts qualified per stack; the spread between stacks is reported (D-52, D-54) |
| F30 | The ingest falls behind during a read sweep, so a system is measured at a lower write rate than the other | ingest is rate-limited to the same absolute rows/s on both; a TC-CON-05 step counts only if achieved ingest is within 5% of its target with no failed or rejected writes; ingest lag reported (D-71) |
| F31 | Writes during the throughput tests fill a disk and the system fails for a reason outside the test | scratch targets dropped at the end of each level; disk headroom checked before each level and the level shortened below 2x headroom, with the reason recorded (D-71) |
| F32 | A 3-minute step overstates the rate a system can hold | the knee is held for 20 min in 5-min windows with up to two 10% step-downs (TC-HOLD-01) |
| F33 | Tests that run after the round's plan see a different state (aged caches, merged parts) | same order on both systems; the report states that the post-plan ran after the other tests on the same load; scored tests are unaffected because the post-plan writes only scratch targets (D-71) |
| F34 | A harness fault found only in a full-size round | quick mode: every test case on tiers XS and S, about a minute each, with per-test budgets, before full-size work (D-73) |
| F35 | The live view shows a unit as running, or a run as complete, when it is not (a step record left `running` after a halt, a stale status file, a report that never published) | one status rule for every display: final status from `unit_end` events, running only with a live and fresh conductor heartbeat, stopped after a halt, unknown when liveness is stale; data older than 2 poll intervals is greyed; a run is complete only when its report loads through the gate; a timer compares the dashboard with the engine's files every 2 minutes (D-74) |
| F36 | A load request whose outcome is unknown (no response, timeout, 502/503/504) is re-sent and its rows are indexed twice | ambiguous outcomes are resolved by checking, never re-sent blindly; the row check after every load fails the run on any duplicate (D-69, D-138, G-03) |
| F37 | Requests signed when they are queued expire while they wait for an in-flight slot (SigV4 signatures are valid for 5 minutes), so the step measures failed signatures, not the system | requests are signed right before the send, after they hold their slot; latency still counts from the scheduled send time (D-79) |
| F38 | A sweep planned from a capacity estimate starts above the system's limit and finds no knee, so hold and peak have nothing to start from | two-sided knee search: step down from a saturated first step, step up past the planned steps, bisect to within 10% (D-79) |
| F39 | A p99 target at or below the single-query latency of a mix's slowest queries cannot be met at any rate, so the sweep measures query latency instead of throughput | the knee target of a mix lies above its single-query latency with margin, the same for both systems; the mix's own target is reported as a secondary reading (D-80) |
| F40 | Answers are checked on fewer parameter sets than the timing tests use, or a rule is stricter than the query's meaning, so a mismatch hides or a correct answer is rejected | TC-VAL-02 over all 12 literal sets before teardown; rules compare only what the query defines; archived answers re-scored offline when a rule is corrected (D-81) |

## 6. Test levels

| Level | Where | Entry | Exit |
|---|---|---|---|
| L0 Unit | CI | every change | generator determinism, equivalence rules on known answers, renderer, gates and cost calculator green |
| L1 Functional probes (E10) | tier S, small topology | generator with body formats and pod churn (data-generation 3.2) | every catalog query ran on both engines; each is verified, fixed once or moved to TC-CAP-01 with the reason |
| L2 Smoke | tier S topology, the whole plan once | harness complete | all gates pass; plan v1.0 frozen |
| L3 Qualification | full topology | stacks deployed | TC-ENV and TC-CAL pass |
| L4 Headline (T0) | tier M | L3 passed, G-01..G-16 in place | 3 valid rounds (test plan section 15) |
| L5 Tuned (T1) | tier M | T1 candidates and rule committed; selection record frozen | 2 valid rounds |
| L6 Reproduction | fresh deploy from the reproducibility package | L4 done | one T0 round inside the round CIs, or the difference reported |

## 7. Priorities

Serial query latency is the P0 target; storage is P1, ingest and query throughput are P2 and the scenarios P3, run
in that order if time permits (D-101). A round that completes the P0 tests is a complete result.

| Priority | Tests |
|---|---|
| P0 | TC-ENV-01..04, TC-CAL-01, TC-VAL-01, TC-VAL-02, TC-SER-01, TC-SER-02 (all 44 queries), TC-AA-01, TC-SER-04, TC-SER-05, TC-CAP-01, a tier M load that passes G-03 on both systems, 3 T0 rounds, hourly cost |
| P1 | TC-STO-01 |
| P2 | TC-ING-01, TC-ING-02 (optional, D-119), SAT-PROBE, TC-CON-01..05, TC-HOLD-01, TC-PEAK-01, queries per dollar, ingest $ per billion rows |
| P3 | TC-MIX-01, TC-FRS-01, TC-DSH-01, TC-ALR-01, TC-WIN-01, TC-ISO-01, TC-SOAK-01, TC-LIM-01, TC-SCL-01; TC-SCL-02 (tier L, optional); 2 T1 rounds, the reproduction run, the OpenSearch SQL variants |
| Not run | TC-SER-03 (cold; not run on the tested build, D-43) |

If time or budget runs short, P3 goes first, then P2, then P1. The P0 tests and the answer gate are never cut; every
round still loads tier M and passes the row check (G-03), since every test reads loaded data, and only the ingest
measurement (TC-ING-01) is a stretch goal.

## 8. Scoring

| Item | Rule |
|---|---|
| Category scores | geometric mean of per-query OS/CH hot-median ratios, per level, per use case (overlapping) and over all scored queries (D-104); per-query tables always beside them |
| Excluded | queries that fail the answer gate or are listed in TC-CAP-01; listed with the reason |
| Concurrency | max rate at the p99 target per mix; dashboards and alert rules served per system; max read rate at the target per write level (TC-CON-05) and the max sustained rate (TC-HOLD-01) beside the short-step knee |
| Informational | the SLO-free peak (TC-PEAK-01), warm-up curves, TC-SOAK-01, TC-LIM-01, TC-CAP-01, SQL variants, explain plans, bottleneck classes |

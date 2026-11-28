# Glossary

The labels the benchmark documents, plans, campaign specs and reports use. Each term has one meaning everywhere.

| Term | Meaning | Defined in |
|---|---|---|
| OS-OPT | Amazon OpenSearch Service, managed domain, with the Optimized engine for log analytics (engine mode `OPTIMIZED`, use case `OBSERVABILITY`): Parquet files as the primary data format, Lucene as the secondary format. System id `os` in plans and reports. | [test plan section 2](test-plan.md#2-systems-under-test-and-version-pinning) |
| CH | Open-source ClickHouse on EC2, the official arm64 release, unmodified. | [test plan section 2](test-plan.md#2-systems-under-test-and-version-pinning) |
| ClickStack schema | The ClickHouse tables of ClickStack's published DDL (`otel_logs`, `otel_traces`, `schemas/clickhouse/clickstack/`). System id `cs`: ClickHouse on these tables. System id `ch` is ClickHouse on the OpenTelemetry Collector exporter's DDL, which no published campaign uses. | [test plan section 3.2](test-plan.md#32-topology) |
| W1 | Workload 1: generated OpenTelemetry logs and spans in two tables, queries `Q0`-`Q44`. | [workloads](workloads.md) |
| W2 | Workload 2: one table of generated container log lines, queries `W01`-`W19`. | [workloads](workloads.md) section 6 |
| Tier | A dataset size. W1: XS about 10 M log records and 10 M spans, S about 100 M of each, M about 1 B of each, L (optional) 10 B logs and 5 B spans; every tier covers the same 7 days. W2: XS 1 M, S 100 M, M 1 B rows. | [test plan section 4](test-plan.md#4-datasets-and-volumes) |
| T0, T1 | Tuning tiers. T0: each system's documented configuration (the headline). T1: equal-effort tuning within GA features, chosen by a fixed rule. | [test plan section 6](test-plan.md#6-tuning-tiers) |
| P0-P3 | Test priorities: P0 serial query latency, P1 storage, P2 ingest and throughput, P3 scenarios. A "P0 plan" runs the P0 tests. | [test strategy section 7](test-strategy.md#7-priorities) |
| P1-P6 (phase) | Execution phases, from setup to teardown. P4 is the fresh-deploy reproduction of one round. The context says whether a P-label is a priority or a phase. | [execution plan](execution-plan.md) |
| TC-xxx | A test case id, for example `TC-SER-01`. `COMPAT` and `SAT-PROBE` are test ids too. | [test plan section 7](test-plan.md#7-test-cases), [test purposes](test-purpose.md) |
| G-xx | A validity gate: a check a unit must pass, or that is recorded beside it. | [test plan section 11](test-plan.md#11-validity-gates) |
| D-xxx | A decision of the decision log, with its alternatives and reason. | [decisions](decisions.md) |
| E1-E10 | Experiments of the functional pilot. E10 is the run of every catalog query on tier S. | [pilot report](pilot/pilot-report.md) |
| Topology | One entry of `infra/deploy/topologies.yaml`: instance types, counts and volumes of both systems and the clients. | [test plan section 3.2](test-plan.md#32-topology) |
| Stack | One deployed copy of a topology: an OS-OPT domain, three ClickHouse hosts and two load clients (A and B). | [design](design.md) |
| Plan | A file in `plans/` that lists the tests of a run, their parameters, rounds and systems. A plan can extend another (`extends`, `keep_tests`, `drop_tests`). | [test plan section 7](test-plan.md#7-test-cases) |
| Run | One execution of a plan by the conductor on one stack, kept under `runs/<id>/`. | [design](design.md) |
| Conductor | The run state machine on client A. It runs the steps of a plan, the gates before and after every unit, and the archive step. | [design](design.md) section 3 |
| Round | One fresh load of a tier and the tests of the plan on that load. `--round-index` selects which round's tests and seeds a run uses. | [test plan section 10](test-plan.md#10-statistics) |
| Unit | One test on one system in one round, for example `r1-TC-SER-01-os`. A rerun adds an attempt and keeps the earlier ones. | [design](design.md) |
| Post-plan | A second conductor run on the same stack and load after the round's own plan, for example `plans/throughput.yaml`. | [test plan section 7](test-plan.md#7-test-cases) |
| Campaign | A spec in `campaigns/` that binds jobs to stacks, with the pins (versions, region, dataset hashes) every job must meet. The campaign engine on a controller host runs it. | [operations](operations.md) |
| Job | One entry of a campaign: usually one round of a plan on one stack (`kind: round`). | [operations](operations.md) |
| Report group | The label a job reports under, for example `XS`, `S-A`, `S-B`, `M-A`, `M-B`. Two jobs of one tier on two stacks give the stack-to-stack spread. | [test plan section 13](test-plan.md#13-run-matrix-and-estimates) |
| Quick mode | Every test of the headline plan once, shortened, on tier XS or S: a functional check, never compared or published. | [test plan section 5.1](test-plan.md#51-quick-mode) |
| Hot | Repeated execution after 10 warm-up executions, each on a text of its own. The headline latency. | [test plan section 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| First-run | The first execution of a query on a load, with parameter values never used before on that load. | [test plan section 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| Cold | The first execution after every data node is rebooted. Not run on the tested build (G-16 failed). | [test plan section 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| Literal set | One set of parameter values (service, trace id, time window offset and so on) for a query's text, drawn from seeded pools. | [workloads](workloads.md) |
| Answer check | The comparison of both systems' answers to the same text by the query's equivalence rule, with the result `match`, `approx` or `mismatch` (TC-VAL-01, TC-VAL-02, gate G-02). | [workloads](workloads.md) section 3 |
| Scored | A query or unit whose numbers enter the scores. A query is scored when it passes the answer check and no gate excludes it; `Q0` is never scored. | [test plan section 10](test-plan.md#10-statistics) |
| Level, use case | Each W1 query has one level (1-9, its complexity) and one or more use cases (SRE / on-call, developer / APM, search / investigation, dashboard / alerting, analyst / capacity). Scores are given per level and per use case. | [workloads](workloads.md) |
| Tie rule | A difference is called only when its 95% interval excludes equal and it is larger than the noise limit. | [test plan section 10](test-plan.md#10-statistics) |
| Noise limit | The threshold of the tie rule: max(5%, twice the round-to-round spread, the p90 A/A drift of TC-AA-01). | [test plan section 10](test-plan.md#10-statistics) |
| Mix | A weighted set of queries sent open-loop in a throughput test: `M-SRE`, `M-APM`, `M-MIX`, `M-Q`. | [workloads](workloads.md) section 4 |
| Knee | The highest request rate of a rate sweep whose p99 meets the target with errors under 0.1%. | [test plan section 10](test-plan.md#10-statistics) |
| Loader setting | The bulk requests or inserts in flight per system, chosen by a full-size loader sweep and frozen in the campaign spec (`frozen`). | [test plan section 7](test-plan.md#7-test-cases) (TC-ING-01) |
| Pre-built bodies | OS-OPT `_bulk` bodies built once from the tier M Parquet files, so the clients do not convert files during the load. | [operations](operations.md) section 7 |
| Layout | How the OS-OPT logs or spans are indexed. Logs: `single`, `daily`, `ch-exact`, `ch-exact-np`. Spans: `current`, `improved`, `improved-np`. A job selects them with `params.os_logs_layout` and `params.os_spans_layout`. | [test plan section 3.2](test-plan.md#32-topology) |
| `ch-exact-np` | The published W1 logs layout: one index sorted by time, then service, that indexes the fields ClickStack's `otel_logs` indexes, with no ingest pipeline; `attributes.session.id` and `resource.attributes.service.name` are not indexed. | [test plan section 3.2](test-plan.md#32-topology) |
| `improved-np` | The published W1 spans layout: one index sorted by service, span name, then time, that indexes the fields ClickStack's `otel_traces` indexes, with no ingest pipeline; `span_name.text` is absent, `rum.sessionId` and `http.route` are not indexed. | [test plan section 3.2](test-plan.md#32-topology) |
| Mission Control | The dashboard that shows campaigns, runs, units and reports. | [architecture](architecture.md) |

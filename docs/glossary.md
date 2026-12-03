# Glossary

The labels of the documents, plans, specs and reports. Each term has one meaning everywhere.

| Term | Meaning | Defined in |
|---|---|---|
| OS-OPT | Amazon OpenSearch Service with the Optimized engine (`OPTIMIZED`, use case `OBSERVABILITY`): Parquet primary, Lucene secondary format. System id `os`. | [test plan 2](test-plan.md#2-systems-under-test-and-version-pinning) |
| OS-GEN | Amazon OpenSearch Service with the general engine (engine mode `GENERAL`): Lucene indexes, no Parquet or composite format. System id `os`, like OS-OPT; the reports tell the two apart by the engine mode the run recorded. | [D-417](decisions.md) |
| CH | Open-source ClickHouse on EC2, official arm64 release, unmodified. | [test plan 2](test-plan.md#2-systems-under-test-and-version-pinning) |
| ClickStack schema | ClickStack's published tables `otel_logs` and `otel_traces` (`schemas/clickhouse/clickstack/`). System id `cs`; `ch` is the older exporter schema, not in the published runs. | [test plan 3.2](test-plan.md#32-topology) |
| W1 | Generated OpenTelemetry logs and spans, queries `Q0`-`Q44`. | [workloads](workloads.md) |
| W2 | One table of generated container log lines, queries `W01`-`W19`. | [workloads](workloads.md) section 6 |
| Tier (XS, S, M, L) | A dataset size over the same 7 days. W1 (logs and spans each): XS 10 M, S 100 M, M 1 B (20 M, 200 M and 2 B rows in total); L (optional) 10 B logs, 5 B spans. W2: XS 1 M, S 100 M, M 1 B rows. | [test plan 4](test-plan.md#4-datasets-and-volumes) |
| T0, T1 | T0: the headline configuration: ClickStack's published tables at ClickHouse's server defaults, and the published OS-OPT index layouts at the service defaults except the cluster settings the report lists. T1: equal-effort tuning by a fixed rule. | [test plan 6](test-plan.md#6-tuning-tiers) |
| P0-P3 | Test priorities: P0 serial latency, P1 storage, P2 ingest and throughput, P3 scenarios. | [test strategy 7](test-strategy.md#7-priorities) |
| P1-P6 (phase) | Execution phases; P4 is the fresh-deploy reproduction of one round. | [execution plan](execution-plan.md) |
| TC-xxx | A test id; `COMPAT` and `SAT-PROBE` are test ids too. | [test plan 7](test-plan.md#7-test-cases), [test purposes](test-purpose.md) |
| G-xx | A validity gate: a check a unit must pass, or one recorded beside it. | [test plan 11](test-plan.md#11-validity-gates) |
| D-xxx | A row of the decision log. | [decisions](decisions.md) |
| E1-E10 | Pilot experiments; E10 runs every catalog query on tier S. | [pilot report](pilot/pilot-report.md) |
| Topology | An entry of `infra/deploy/topologies.yaml`: instance types, counts, volumes. | [test plan 3.2](test-plan.md#32-topology) |
| Stack | One deployed topology: an OS-OPT domain, 3 ClickHouse hosts, clients A and B. | [design](design.md) |
| Plan | A file in `plans/`: the tests, parameters, rounds and systems of a run; it can extend another. | [test plan 7](test-plan.md#7-test-cases) |
| Run | One execution of a plan on one stack (`runs/<id>/`). | [design](design.md) |
| Conductor | The run state machine on a client: steps, gates, archive. | [design](design.md) section 3 |
| Round | One fresh load of a tier and the plan's tests on it. | [test plan 10](test-plan.md#10-statistics) |
| Unit | One test on one system in one round (`r1-TC-SER-01-os`); a rerun adds an attempt. | [design](design.md) |
| Post-plan | A second run on the same stack and load after the round's plan (`plans/throughput.yaml`). | [test plan 7](test-plan.md#7-test-cases) |
| Controller | The long-lived EC2 host that runs the campaign engine and publishes to Mission Control; it deploys and tears down the stacks of its campaigns. | [design](design.md) section 9 |
| Campaign | A spec in `campaigns/`: jobs, stacks and pins (versions, region, dataset hashes), run by the campaign engine on a controller. | [operations](operations.md) |
| Job | One entry of a campaign, usually one round of a plan on one stack. | [operations](operations.md) |
| Report group | The label a job reports under (`XS`, `S-A`, `S-B`, `M-A`, `M-B`): the tier, then the stack (A or B) when a tier runs on two stacks. | [test plan 13](test-plan.md#13-run-matrix-and-estimates) |
| Quick mode | Every test once, shortened, on tier XS or S; never compared. | [test plan 5.1](test-plan.md#51-quick-mode) |
| Hot | Repeated execution after 10 warm-ups; the headline latency. | [test plan 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| First-run | A query's first execution on a load, with new parameter values. | [test plan 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| Cold | The first execution after a reboot of every data node; not run (G-16 failed). | [test plan 8](test-plan.md#8-cache-warm-up-and-temperature-protocol) |
| Literal set | One set of parameter values for a query text, from seeded pools. | [workloads](workloads.md) |
| Answer check | Both systems' answers compared by the query's rule: `match`, `approx` or `mismatch` (G-02). | [workloads](workloads.md) section 3 |
| Scored | In the scores: passed the answer check, excluded by no gate; `Q0` never. | [test plan 10](test-plan.md#10-statistics) |
| Level, use case | A W1 query's complexity (1-9) and its use cases (SRE, APM, search, dashboard, analyst). | [workloads](workloads.md) |
| Tie rule | A difference is called only when its 95% interval excludes equal and it exceeds the noise limit. | [test plan 10](test-plan.md#10-statistics) |
| Noise limit | max(5%, 2 x round-to-round spread, p90 A/A drift). | [test plan 10](test-plan.md#10-statistics) |
| Mix | A weighted query set for throughput tests: `M-SRE`, `M-APM`, `M-MIX`, `M-Q`. | [workloads](workloads.md) section 4 |
| Knee | A sweep's highest rate whose p99 meets the target with errors under 0.1%. | [test plan 10](test-plan.md#10-statistics) |
| Loader setting | Bulks or inserts in flight per system, from a loader sweep, frozen in the spec. | [test plan 7](test-plan.md#7-test-cases) (TC-ING-01) |
| Pre-built bodies | OS-OPT `_bulk` bodies built once from the tier M files. | [operations](operations.md) section 7 |
| Layout | How OS-OPT indexes logs (`single`, `daily`, `ch-exact`, `ch-exact-np`) or spans (`current`, `improved`, `improved-np`). | [test plan 3.2](test-plan.md#32-topology) |
| `ch-exact-np` | The published logs layout: modelled on ClickStack's `otel_logs` index set (the differences are in test plan 3.2), sorted by time, then service, no pipeline. | [test plan 3.2](test-plan.md#32-topology) |
| `improved-np` | The published spans layout: modelled on ClickStack's `otel_traces` index set (the differences are in test plan 3.2), sorted by service, span name, time, no pipeline. | [test plan 3.2](test-plan.md#32-topology) |
| Mission Control | The dashboard of campaigns, runs and reports. | [architecture](architecture.md) |

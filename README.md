# observability-benchmark

This repository benchmarks Amazon OpenSearch Service with the Optimized engine for log analytics (OS-OPT) against
open-source ClickHouse (CH) for observability logs and traces. Both systems run on matched hardware: 3 data nodes of
16 vCPU and 128 GiB each, with the same gp3 volumes, in one availability zone. Both load the same generated
OpenTelemetry data, and every query's answers are checked on both systems before it is timed. The labels are defined
in the [glossary](docs/glossary.md).

## Result

The published run is OpenSearch 3.9 against ClickHouse 26.10.5.57 in eu-west-1, in two campaigns on 28 November
2026. W1 is OpenTelemetry logs and spans (up to 44 scored queries); W2 is one container-log table (19 scored queries).
S and M of W1 ran on two separate stacks each (A and B). The
[combined summary page](results/p1-os39-np2/rr-p1-os39-np2-np2-w2-combined-summary.html) has every query, interval
and check; [its README](results/p1-os39-np2/README.md) says how it was made.

| Workload | Run | Rows | Scored queries | Typical query, OS-OPT | Typical query, CH | OS-OPT time against CH | Disk, OS-OPT / CH |
|---|---|---|---|---|---|---|---|
| W1 | XS | 20 M | 43 | 48.7 ms | 25.4 ms | +91% | 1.23 |
| W1 | S-A | 200 M | 44 | 87.0 ms | 41.9 ms | +108% | 1.29 |
| W1 | S-B | 200 M | 44 | 84.6 ms | 42.4 ms | +100% | 1.28 |
| W1 | M-A | 2 B | 42 | 178.1 ms | 77.0 ms | +131% | 1.41 |
| W1 | M-B | 2 B | 42 | 176.7 ms | 73.7 ms | +140% | 1.47 |
| W2 | XS | 1 M | 19 | 20.1 ms | 12.7 ms | +58% | 0.72 |
| W2 | S | 100 M | 19 | 32.2 ms | 20.4 ms | +58% | 0.99 |
| W2 | M | 1 B | 19 | 51.1 ms | 34.1 ms | +50% | 0.99 |

The typical query time is the geometric mean of the scored queries' hot medians. "OS-OPT time against CH" is the
geometric mean of the per-query OS-OPT / CH ratios: +100% means that OS-OPT takes twice as long. "Disk" is OS-OPT's
stored bytes as a multiple of ClickHouse's. ClickHouse's W1 bytes include ClickStack's attribute and session id
indexes, which the OS-OPT layouts do not build (at tier M, 18.4 GB of the 116.7 GB logs table, D-375). W2 compression
differs: Parquet ZSTD level 3 on OS-OPT, ClickHouse's default LZ4 (D-376). These results hold for this workload, data,
hardware and configuration only.

## How the tests were run

- Same hardware where it can be controlled. Every difference that cannot be removed is listed in each report
  ([test plan 3.1](docs/test-plan.md#31-mapping)).
- Same bytes. Both systems load the same Parquet files, and a row check compares counts and totals with the files
  after every load ([data generation](docs/data-generation.md)).
- Same question. Every query's answers are compared by a fixed rule before it is timed. Approximate aggregates are
  compared with an exact reference ([workloads section 3](docs/workloads.md#3-answer-equivalence-rules)).
- Stated configuration. ClickHouse runs ClickStack's published tables for W1, and a table written for this
  benchmark for W2, at the release's server defaults. OS-OPT runs index layouts written for this benchmark with AWS's
  OpenSearch team ([test plan 3.2](docs/test-plan.md#32-topology)), and every domain holds
  `search.concurrent.max_slice_count` 16, where AWS documents 2 as the service default. The result and filter caches
  of both systems are off. The results page lists every setting with its source
  ([test plan 6](docs/test-plan.md#6-tuning-tiers),
  [Appendix A](docs/test-plan.md#appendix-a-t0-configuration-baseline)).
- Same measurement. One driver measures the client round trip, after 10 warm-ups. Bootstrap intervals and an A/A
  noise floor decide each verdict ([test plan 8-10](docs/test-plan.md#8-cache-warm-up-and-temperature-protocol)).
- Nothing silent. Errors, timeouts and truncation are counted. A unit that fails a gate is kept and listed
  ([validity gates](docs/test-plan.md#11-validity-gates)).
- Revised between campaigns. Queries, rules and settings are fixed before each campaign's timed runs. Between
  campaigns, the OS-OPT index layouts, the expected slice count and some query texts of both systems were revised
  with the earlier campaigns' results known. ClickHouse moved from the OpenTelemetry exporter's tables to
  ClickStack's published tables (D-158) and kept them, so the OS-OPT layouts got more tuning effort than the
  ClickHouse tables. The [decision log](docs/decisions.md) records each revision and its reason (for example D-367,
  D-375, D-378 and D-404 for OS-OPT, D-293 and D-346 for query texts).

## Documentation

| Goal | Document | What it holds |
|---|---|---|
| Understand the method | [test strategy](docs/test-strategy.md) | questions, fairness principles, failure modes, scoring |
| | [test plan](docs/test-plan.md) | systems, hardware, data, tests, protocol, statistics, gates, cost |
| | [workloads](docs/workloads.md) | the W1 and W2 queries and their answer rules |
| | [data generation](docs/data-generation.md) | seed capture, the generator, schemas, tiers |
| | [glossary](docs/glossary.md) | the project's labels |
| Trust the results | [results/p1-os39-np2/](results/p1-os39-np2/) | the published page and how it was checked |
| | [test purposes](docs/test-purpose.md) | each test and gate in plain words |
| | [decision log](docs/decisions.md) | each decision with its alternatives and reason |
| | [pilot report](docs/pilot/pilot-report.md) | the functional pilot that shaped the plan |
| Reproduce a run | [operations](docs/operations.md) | deploy, run, rerun, read results, tear down |
| | [execution plan](docs/execution-plan.md) | phases, dependencies, operational risks |
| Change the code | [design](docs/design.md) | components, run lifecycle, campaign engine, Mission Control |
| | [architecture](docs/architecture.md) | where each part runs, network rules, data path |
| | [AGENTS.md](AGENTS.md) | the entry point for coding agents and `skills/` |
| | [third-party software](docs/third-party.md) | versions and licences |

## Repository layout

| Path | Content |
|---|---|
| `harness/` | the `obench` package: CLI, conductor, drivers, loaders, answer checker, gates, report, campaign engine |
| `generator/` | the `obgen` data generator and its seed tables ([README](generator/README.md)) |
| `queries/`, `schemas/` | the query catalog, and the ClickHouse DDL and OpenSearch index bodies |
| `plans/`, `campaigns/` | test plans, and the specs of the two published campaigns |
| `deploy/`, `infra/` | deploy scripts, topologies, host bootstrap, CloudFormation templates |
| `mission-control/` | the dashboard app |
| `samples/`, `results/` | reference manifests and pools of the datasets; published results pages |
| `tools/` | `check_all.sh`, `run_status.py`, generators of derived files, data regeneration |

## Reproduce

You need:

- An AWS account with an administrator profile, the AWS CLI v2, python3 3.9 or later, git, ssh and curl.
- On-demand vCPU quota (`L-1216C47A`): 112 vCPU per stack, plus 8 for the controller and a build host. The W1
  campaign runs five stacks at once (568 vCPU); both campaigns at once need 902. The engine queues a job whose stack
  does not fit.
- The spec's datasets in an S3 bucket, built from the committed seed tables
  ([data generation section 10](docs/data-generation.md#10-regenerating-in-a-fresh-account)).
- Your SSH source address (`<your-ip>/32`).

`up` deploys a controller, copies and checks the data, starts Mission Control and runs the W1 campaign: its engine
deploys the five stacks. `campaign-add` adds the W2 campaign on three new stacks of the same controller; its S and M
jobs start after the XS job, when the operator sends the signal `np2-w2-go`. `down` removes everything and checks
that nothing is left:

```
./deploy/up.sh --profile <profile> --region eu-west-1 --az-id euw1-az2 --campaign-id <id> \
    --spec campaigns/p1-os39-np2.yaml --ssh-cidr <your-ip>/32 --dataset-root s3://<bucket>/
./deploy/campaign-add.sh --profile <profile> --region eu-west-1 --campaign-id <id> \
    --spec campaigns/p1-os39-np2-w2.yaml --new-stack WX --new-stack WS --new-stack WM --tree <commit>
./deploy/down.sh --profile <profile> --region eu-west-1 --campaign-id <id>
```

Each domain must hold `search.concurrent.max_slice_count` equal to its data nodes' processor count (16). The
benchmark sets no cluster setting, so a run on a new domain halts before its first unit until the operator sets it
and restarts the job ([operations section 4.1](docs/operations.md#41-reproduce-the-published-run)).

A new domain can get a later OpenSearch service software build than the pinned one; the run then stops at gate
G-01 ([reproduce the published run](docs/operations.md#41-reproduce-the-published-run) says what to do).

A stack costs money every hour it is up. [operations.md](docs/operations.md) gives every step:
[prerequisites](docs/operations.md#2-prerequisites), [deploy and tear down](docs/operations.md#3-deploy-and-tear-down),
[campaigns](docs/operations.md#4-campaigns), [running tests by hand](docs/operations.md#5-running-tests-by-hand) and
[reading the results](docs/operations.md#6-reading-the-results).

## Limitations

- The results hold for this workload, data, hardware and configuration only, not for either product in general.
- ClickHouse runs self-managed on EC2; managed ClickHouse services are not tested. The OS-OPT processor class is
  assumed, because it is not documented.
- One availability zone and no replicas. OS-OPT persists its files to S3; ClickHouse keeps one copy on gp3. The
  hourly list prices differ for the same hardware ([cost model](docs/test-plan.md#12-cost-model)).
- The published runs measure ingest, storage and serial latency (hot and first-run). Throughput, scenario and soak
  tests are defined but not published. No cold test ran: node reboots failed on the tested build (gate G-16).
- The data is generated and arrives in time order. Public datasets, late data, metrics and warm or cold storage
  tiers are out of scope ([test plan section 1](docs/test-plan.md#1-scope-and-non-goals)).

## Contributing and licence

[CONTRIBUTING.md](CONTRIBUTING.md) describes the development setup, the checks and the rules for changes.
The code is licensed under the Apache License 2.0: see [LICENSE](LICENSE) and [NOTICE](NOTICE).

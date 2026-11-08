# observability-benchmark

A repeatable, reproducible benchmark of **Amazon OpenSearch Service with the Optimized engine for log analytics**
("OS-OPT") against **open-source ClickHouse** ("CH", latest stable GA release from GitHub) on the same hardware,
for observability personas (SRE/on-call, developer/APM, analyst/capacity), with data we generate ourselves.

**Status: DRAFT.** Nothing in this repository is a benchmark result. The mock report and mock whitepaper under
`mockups/` use synthetic numbers only.

## Document map

| Document | What it holds |
|---|---|
| [docs/test-strategy.md](docs/test-strategy.md) | Questions answered, fairness principles, workload sources, scenarios, known failure modes and controls, test levels, priorities, scoring |
| [docs/test-plan.md](docs/test-plan.md) | Scope, systems under test, hardware parity, data, test cases, protocol, statistics, gates, cost model, run matrix, reporting rules |
| [docs/workloads.md](docs/workloads.md) + [queries/catalog/](queries/catalog/) | Personas, 63 queries in 4 suites (S, A, L per persona; Q, an OTel logs dashboard and investigation set run as written) in PPL and ClickHouse SQL, equivalence rules, concurrency mixes, dashboards and alert rules; [queries/probe/](queries/probe/) holds the 21 pilot probes with per-engine status |
| [docs/data-generation.md](docs/data-generation.md) | Seed capture (OpenTelemetry Demo + Locust), `obgen` amplifier, schemas, tiers, determinism, dumps |
| [docs/architecture.md](docs/architecture.md) | Where everything runs: accounts, region and AZ, the test stack's hosts and nodes (types, vCPU, memory, storage, versions), network rules, data path and run control, drawn as diagrams |
| [docs/design.md](docs/design.md) | The deployable benchmark system: CLI, CDK stacks, conductor, driver, telemetry, live page, report |
| [docs/execution-plan.md](docs/execution-plan.md) | Phases, steps and dependencies in relative days, budget, technical risks |
| [docs/decisions.md](docs/decisions.md) | Numbered decisions (D-xx) with alternatives and reasons |
| [docs/third-party.md](docs/third-party.md), [NOTICE](NOTICE) | Third-party software, versions and licences |
| [mockups/report/index.html](mockups/report/index.html) | Mock final report (synthetic numbers, per-query drill-in) |
| [mockups/whitepaper.md](mockups/whitepaper.md) | Mock whitepaper / blog-style paper (synthetic numbers) |

[docs/pilot/pilot-report.md](docs/pilot/pilot-report.md) holds the functional pilot (experiments E1-E9: provisioning,
schemas, load, probe queries, cache behaviour, data, telemetry, teardown). Its results are applied to the plan
(test plan v0.3; v0.4 adds suite Q and the scenario tests, which the pilot did not run); references such as "E4" point to
it. The pilot recorded no performance numbers.

## Repository layout (target)

| Path | Content |
|---|---|
| `docs/` | strategy, plan, design, decisions; `docs/pilot/` pilot report |
| `queries/catalog/` | query catalog (YAML, one file per persona plus `logs-q.yaml` for suite Q, `params.yaml`, `mixes.yaml`) |
| `queries/probe/` | pilot probe set with per-engine status |
| `generator/` | `obgen` data amplifier and tests |
| `schemas/` | ClickHouse DDL and OpenSearch index templates as validated |
| `samples/` | XS sample data and S/M manifests |
| `infra/` | `infra/pilot/` pilot scripts (provision, capture, load, probes, teardown); CDK app and host bootstrap to follow |
| `harness/` | `obench` CLI, conductor, driver, loaders, telemetry (to be built, design.md) |
| `report/` | report builder (to be built; same HTML pattern as the mock report) |
| `tools/mockup/` | generator of the mock report |
| `tools/workloads_appendix.py` | generator of the workloads appendix (Appendix A in [docs/workloads.md](docs/workloads.md), Appendices B and C in [docs/workloads-appendix.md](docs/workloads-appendix.md)) from the catalog, plans, schemas and `samples/appendix/`; `--check` fails when they are out of date |

## How to reproduce (outline; commands are fixed when the harness lands)

1. `obench preflight --account <id> --region us-west-2` checks quotas, instance offerings, prices and the plan hash.
2. `obench targets` lists ClickHouse release tags from GitHub and OpenSearch engine versions from `ListVersions`;
   `obench lock --ch v26.10.2.103-stable --os OpenSearch_3.7` writes `versions.lock.json`.
3. `obench data --tier M --seed 20261106` generates (or verifies) the dataset in S3 against its SHA-256 manifest.
4. `obench deploy` creates the run stack (VPC, ClickHouse hosts, OpenSearch domain, clients).
5. `obench run --plan plans/headline-T0.yaml` runs qualification, answer gate, the test matrix; `obench watch` shows the live page.
6. `obench report` builds the report from the archived raw results; `obench teardown` deletes the run stack after the archive check.

## Licence

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).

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
| [docs/design.md](docs/design.md) | The deployable benchmark system: CLI, provisioning, conductor, driver, telemetry, live page, report, campaign engine, Mission Control |
| [docs/execution-plan.md](docs/execution-plan.md) | Phases, steps and dependencies in relative days, budget, technical risks |
| [docs/decisions.md](docs/decisions.md) | Numbered decisions (D-xx) with alternatives and reasons |
| [docs/third-party.md](docs/third-party.md), [NOTICE](NOTICE) | Third-party software, versions and licences |
| [mockups/report/index.html](mockups/report/index.html) | Mock final report (synthetic numbers, per-query drill-in) |
| [mockups/whitepaper.md](mockups/whitepaper.md) | Mock whitepaper / blog-style paper (synthetic numbers) |

[docs/pilot/pilot-report.md](docs/pilot/pilot-report.md) holds the functional pilot (experiments E1-E9: provisioning,
schemas, load, probe queries, cache behaviour, data, telemetry, teardown). Its results are applied to the plan
(test plan v0.3; v0.4 adds suite Q and the scenario tests, which the pilot did not run); references such as "E4" point to
it. The pilot recorded no performance numbers.

## Repository layout

| Path | Content |
|---|---|
| `docs/` | strategy, plan, design, architecture, decisions, workloads and appendix, data generation, third-party; `docs/pilot/` pilot report |
| `queries/catalog/` | query catalog (YAML, one file per persona plus `logs-q.yaml` for suite Q, `params.yaml`, `mixes.yaml`) |
| `queries/probe/` | pilot probe set with per-engine status |
| `plans/` | test plans: `headline-T0.yaml` (full T0 round), `throughput.yaml` (its post-plan), `T1.yaml`, `T1-candidates.yaml`, `T1-trial.yaml` (tuning), `m-core-q.yaml` and its post-plans `m-core-q-d79.yaml`, `m-core-q-d80.yaml`, `m-core-q-peak.yaml`, `m-core-q-val12.yaml` (reduced tier M scope), `quick.yaml` (quick mode), `smoke-S.yaml` |
| `campaigns/` | the campaign spec `headline-v1.yaml` |
| `generator/` | `obgen` data amplifier, its tests and the committed scrubbed seed tables (`generator/seed/v3/`) |
| `schemas/` | ClickHouse DDL and OpenSearch index templates as validated |
| `samples/` | XS sample data, S and M manifests, pools and checks; `samples/appendix/` inputs of the workloads appendix |
| `infra/pilot/` | pilot scripts (provision, capture, load, probes, teardown) |
| `mockups/` | mock final report and mock whitepaper (synthetic numbers) |
| `tools/` | `workloads_appendix.py` (generates Appendix A in [docs/workloads.md](docs/workloads.md) and Appendices B and C in [docs/workloads-appendix.md](docs/workloads-appendix.md) from the catalog, plans, schemas and `samples/appendix/`; `--check` fails when they are out of date), `mockup/` (mock report generator), `regen/` (data regeneration on a temporary builder host, [docs/data-generation.md](docs/data-generation.md) section 10) |

The harness PR adds the `obench` package (`harness/`), the deployment scripts (`deploy/`, `infra/deploy/`,
`infra/campaign/`, `infra/mission-control/`), the Mission Control app (`mission-control/`), the quick-mode and
smoke campaign specs named in the plan, the full check (`tools/check_all.sh`) and the
operator guide `docs/operations.md`: deploy and tear down, quick and full campaigns, running a single test by hand,
reading results and troubleshooting.

## How to reproduce

Datasets: rebuild them from the committed seed tables ([docs/data-generation.md](docs/data-generation.md) section 10);
the manifests in `samples/` give the expected hashes. Runs: the harness PR's `docs/operations.md` gives every
command; in outline, `deploy/up.sh` creates the controller, copies the data and starts the campaign engine on a
spec, the engine deploys one stack per round (`obench deploy`), runs `obench run --plan plans/headline-T0.yaml
--round-index N` on it, archives every step and tears the stack down, and `obench report --campaign` merges the
rounds ([docs/design.md](docs/design.md) sections 3 and 9).

## Licence

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).

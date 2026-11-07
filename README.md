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

## Quick start (one command)

From a clean checkout, with one AWS profile for the target account (us-west-2), the AWS CLI v2, python3, ssh and
curl:

```
./deploy/up.sh --profile P --campaign-id <id> --spec campaigns/smoke-v1.yaml --ssh-cidr <your /32> \
    --dataset-from s3://<bucket>/datasets/S/<seed>/ [--allow-cidr <browser /32>]
./deploy/down.sh --profile P --campaign-id <id>
```

`up` checks the account, AZ ID and vCPU quota, creates the data bucket and the controller, copies the dataset
(every file checked against its manifest), deploys Mission Control (below) and starts the campaign engine on the
spec. It prints the dashboard URL and the command that reads the dashboard password; scripts never print the
password. Bindings and keys stay in the operator's state directory (`~/.obench/<id>` by default), never in the
repository. `down` stops the engine, tears down and verifies every stack the engine deployed, removes everything
`up` created and fails unless every campaign resource answers not-found. Both commands can be rerun.

### Mission Control

A read-only dashboard of the campaign: jobs on a timeline, per-job phases, guards and hashes, loading, resources,
interim results, sweeps, tuning records, events and each job's reproducibility record. Access needs both an
allowlisted source address (`AllowedCidrs`, IPv4 /24 to /32, no default) and HTTP Basic credentials. A publisher
on the controller writes precomputed JSON to a private bucket; it never contacts the engine, a system under test
or a load client. `deploy/mc-up.sh` proves the gate denies before it uploads anything (`mission-control/verify.sh`);
`deploy/mc-allow.sh --cidrs-file F` changes the allowlist and runs the checks again. Template:
`infra/mission-control/template.yaml`; app: `mission-control/`; decisions D-64 to D-67.

## How to reproduce

Requirements: AWS credentials for the target account (us-west-2), Python 3.12, the AWS CLI, and on-demand vCPU
quota for one headline stack (112 vCPU plus an OpenSearch domain of 3 x `or2.4xlarge.search` and 3 dedicated masters).
Datasets are generated by `generator/` and stored with a SHA-256 manifest (docs/data-generation.md).

1. Deploy one stack: `obench deploy --topology headline --run-id <id> --env <dir>/env.json --bucket <bucket>
   --data-bucket <data bucket> --subnet <subnet in the pinned AZ ID> --ssh-cidr <your /32> --ttl <UTC time>
   --key-dir <dir>`, then `obench wait --env <dir>/env.json`.
2. On client A: install the code tree, then `python -m obench.prepare --env env.json --out ~/run/env-run.json
   --dest /opt/obench/data --tier M=datasets/M/<seed> --tier S=datasets/S/<seed>` (every file checked against the
   manifest); copy the code, `~/run` and the data to client B at the same paths; check both with
   `tools/treehash.py`.
3. Set the frozen loader setting in `~/run/env-run.json` (`loader`: `os_procs`, `ch_procs`, `bulk_mb`,
   `concurrent_targets: true`); it comes from `obench ingest-sweep` on a stack of the same topology.
4. Run one round: `obench run --plan plans/headline-T0.yaml --round-index <1|2|3> --env ~/run/env-run.json
   --run-id <run> --runs ~/runs`; `obench watch <run>` serves the live page; the conductor archives every step.
5. `obench report <run>` builds the report; `obench report --campaign <run dirs>` merges rounds from several stacks;
   `obench teardown --env env.json --force --confirm <id>` then `obench verify` removes the stack.

The campaign engine runs exactly these steps for every job: `obench campaign run --spec campaigns/headline-v1.yaml
--bindings <file>` (docs/design.md section 9); the reproduction job uses a fresh stack and no other input.

## Licence

Apache License 2.0, see [LICENSE](LICENSE) and [NOTICE](NOTICE).

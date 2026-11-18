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
| [docs/workloads.md](docs/workloads.md) + [queries/catalog/](queries/catalog/) | The unified query set: 43 queries in 9 complexity levels, each with its use cases (D-104, D-105) in PPL and ClickHouse SQL, equivalence rules, concurrency mixes, dashboards and alert rules; [queries/probe/](queries/probe/) holds the 21 pilot probes with per-engine status |
| [docs/data-generation.md](docs/data-generation.md) | Seed capture (OpenTelemetry Demo + Locust), `obgen` amplifier, schemas, tiers, determinism, dumps |
| [docs/architecture.md](docs/architecture.md) | Where everything runs: accounts, region and AZ, the test stack's hosts and nodes (types, vCPU, memory, storage, versions), network rules, data path and run control, drawn as diagrams |
| [docs/design.md](docs/design.md) | The deployable benchmark system: CLI, provisioning, conductor, driver, telemetry, live page, report, campaign engine, Mission Control |
| [docs/operations.md](docs/operations.md) | Deploy and tear down, quick and full campaigns, running and rerunning tests by hand, reading results and failures, Mission Control, regenerating the data, the checks, troubleshooting |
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
| `docs/` | strategy, plan, design, architecture, operations, decisions, workloads and appendix, data generation, third-party; `docs/pilot/` pilot report |
| `queries/catalog/` | query catalog (YAML: `queries.yaml`, the 43 queries with their levels and use cases; `params.yaml`; `mixes.yaml`; `qlogs.sha256`, the G-18 pins) |
| `queries/probe/` | pilot probe set with per-engine status |
| `plans/` | test plans: `headline-T0.yaml` (full T0 round), `throughput.yaml` (its post-plan), `T1.yaml`, `T1-candidates.yaml`, `T1-trial.yaml` (tuning), `m-core-q.yaml` and its post-plans `m-core-q-d79.yaml`, `m-core-q-d80.yaml`, `m-core-q-peak.yaml`, `m-core-q-val12.yaml` (reduced tier M scope), `quick.yaml` (quick mode), `smoke-S.yaml` |
| `campaigns/` | campaign specs: `full-m-v1.yaml`, `full-s-v1.yaml`, `headline-v1.yaml`, `quick-fresh.yaml`, `quick-v1.yaml`, `smoke-v1.yaml` |
| `generator/` | `obgen` data amplifier, its tests and the committed scrubbed seed tables (`generator/seed/v3/`) |
| `schemas/` | ClickHouse DDL and OpenSearch index templates as validated |
| `samples/` | XS sample data, S and M manifests, pools and checks; `samples/appendix/` inputs of the workloads appendix |
| `harness/` | the `obench` package: CLI, conductor, drivers, loaders, answer checker, gates, telemetry, live page, report, campaign engine, Mission Control publisher (`harness/obench/mc/`); tests in `harness/tests/` |
| `deploy/` | `up.sh`, `account-add.sh`, `down.sh` (one-command environment, `oneclick.py`), `mc-hub.sh`, `mc-up.sh`, `mc-allow.sh`, `mc.sh` (Mission Control) |
| `infra/` | `infra/deploy/` stack topologies and host bootstrap, `infra/campaign/` controller stack and engine service, `infra/mission-control/` dashboard stack, build and publisher install, `infra/pilot/` pilot scripts |
| `mission-control/` | the dashboard app (React, Vite) and its gate checks `verify.sh`, `verify-controls.sh` |
| `mockups/` | mock final report and mock whitepaper (synthetic numbers) |
| `skills/`, `AGENTS.md` | skills for coding agents (deploy, operate, results, develop) and the agent guide |
| `tools/` | `check_all.sh` (every check), `run_status.py` (one-line status of a campaign or of a run's units), `workloads_appendix.py` (generates Appendix A in [docs/workloads.md](docs/workloads.md) and Appendices B and C in [docs/workloads-appendix.md](docs/workloads-appendix.md); `--check` fails when they are out of date), `mockup/` (mock report generator), `regen/` (data regeneration on a temporary builder host), `treehash.py`, `rotate_keys.py`, `purge_keys.py`, `tpproof.sh` |

## Quick start (three commands)

Prerequisites, checked by `up` before it creates anything:

- An administrator AWS profile for the home account in us-west-2 (and one for each extra account), the AWS CLI v2,
  python3 3.9+, git, ssh and curl. `up` installs its Python packages into a venv in the state directory.
- On-demand standard vCPU quota (`L-1216C47A`). `up` needs, free in the account and region, 28 vCPU per smoke stack
  or 112 per headline stack (the ClickHouse nodes and load clients; OpenSearch domains do not count against it) for
  every stack the spec names, plus 8 for the controller (2), the temporary dashboard build host (4, also when `--app`
  gives a pre-built dashboard) and 2 spare: 36 for smoke-v1. Every pending or running instance in the account counts
  against the quota, unrelated ones included, and the preflight prints that breakdown. A new account's default quota
  is often 32 or less, so request an increase first and check that it is applied. `--keep-free-vcpu N` refuses to
  start when less than N would be left for other work.
- A default subnet in the AZ ID of the spec (`usw2-az2`), a dataset bucket that holds the spec's tiers under their
  spec paths, and your SSH source address (/32).
- The OpenSearch service-linked role `AWSServiceRoleForAmazonOpenSearchService`, which a VPC domain needs. The
  stack deploy creates it when it is missing (`iam create-service-linked-role`, idempotent; the controller's role may
  create only this one), so a fresh account needs no step; with an account policy that denies that call, create it
  once by hand: `aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com`.
- When new public addresses are not reachable from your network, set `OBENCH_SSH_PROXY` to an SSH ProxyCommand
  through a host that can reach them, and add that host's address with `--ssh-cidr`. `up` then uses it for the
  controller and for the temporary build host. Most networks do not need it: it is for operator networks whose
  egress allowlists only known addresses, where a freshly allocated Elastic IP is unreachable until allowlisted.

```
./deploy/up.sh --profile P --campaign-id <id> --spec campaigns/<spec>.yaml --ssh-cidr <your /32> \
    --dataset-root s3://<bucket>/ [--allow-cidr <browser /32>] [--controls true] [--no-start]
./deploy/account-add.sh --profile P --campaign-id <id> --account-profile b=<profile of the extra account>
./deploy/down.sh --profile P --campaign-id <id> [--account-profile b=<profile>]
```

`up` checks the prerequisites, creates the data bucket and the controller, copies the dataset (every file checked
against its manifest), deploys Mission Control (below) and starts the campaign engine on the spec. It prints the
dashboard URL and the command that reads the dashboard password; scripts never print the password. Bindings and
keys stay in the operator's state directory (`~/.obench/<id>` by default), never in the repository.
`account-add` adds an extra account: a private data bucket there and a role that only the controller's role may
assume. `down` stops the engine, tears down and verifies every stack the engine deployed, removes everything `up`
and `account-add` created, and fails unless every campaign resource in every account answers not-found. All three
can be rerun; every script prints its options with `--help`. After `up`, runs are started, held, stopped and rerun from
Mission Control. [docs/operations.md](docs/operations.md) covers each step, running a single test by hand, reading
the results and troubleshooting.

### Mission Control

One dashboard for every run of the account, past and current: the hub, a long-lived stack `obench-mc-hub` per
account that every deployment feeds (D-109; `up` in another region than the hub's is refused). `up` creates it with
the first deployment and attaches each later one; a picker lists current runs first, then past runs newest first,
each with its deployment, status and dates (the choice is kept in the URL, `#c=<deployment>-<campaign>`). When `down`
removes a deployment, its campaigns are marked ended and their documents and reports stay in the hub, frozen. `down`
never deletes the hub;
`deploy/mc-hub.sh` attaches, backfills or detaches a controller, changes the operator entries of the allowlist
(`allow --add/--remove`), shows the hub (`status`) and deletes it only on its own (`down --confirm obench-mc-hub`).
`up --mc own` keeps a dashboard stack for one deployment instead.

For each campaign: a header with progress, the campaign ETA and its basis, the
report step and data freshness; a timeline per job and per stack partition; a test x run matrix with a drill-down
panel per unit and per test (what it measures, its conditions, the exact requests and queries, schemas and answer
previews); the full run reports in a sandboxed frame; events and the command audit log. Access needs both an
allowlisted source address (`AllowedCidrs`, IPv4 /24 to /32, no default) and HTTP Basic credentials. A publisher on
each controller writes precomputed JSON to a private bucket, under its own deployment's keys and index file only; it never contacts the engine, a system under test or a
load client, and a timer checks every 2 minutes that what the dashboard shows matches the engine's files.
`deploy/mc-up.sh` proves the gate denies before it uploads anything (`mission-control/verify.sh`);
`deploy/mc-allow.sh --cidrs-file F` changes the allowlist and runs the checks again. The denial is probed from the
host that runs the script, so your own browser address can be on the list (`up --allow-cidr <browser /32>`) even when
your shell shares it, or shares a NAT pool with it: the scripts prove the denial on the controller's entries alone,
then add the other entries, and check that this host is allowlisted when its address is on the list. In the hub the
other controllers' entries stay during that check, and a removed controller proves that it is now denied. Run
controls are on only with `--controls true`: the hub's `ControlsEnabled` and the engine's `commands_s3`, which `up`
writes; a campaign whose engine does not read the hub's commands, or that ended, has none.
`mission-control/verify-controls.sh` checks the commands endpoint.
`deploy/mc.sh` opens the same dashboard through an SSH tunnel to the controller's loopback, where its controls write
to the engine's local inbox. Template: `infra/mission-control/template.yaml`; app: `mission-control/`; decisions
D-64 to D-67, D-74 and D-109.

## Using with coding agents

[AGENTS.md](AGENTS.md) is the entry point for LLM-based coding agents: what the repository is, the skills under
`skills/` (`obench-run`, `obench-operate`, `obench-results`, `obench-develop`, in the Agent Skills layout) and when to
load each, and the rules every agent follows (no stack left running, credentials only from the operator's profile,
heavy work off the operator machine, no environment identifiers in the repository). An agent watches a campaign with
`tools/run_status.py` instead of polling: one call prints the state, and `--wait` returns when something needs a look.

## How to reproduce

Requirements: AWS credentials for the target account (us-west-2), Python 3.12, the AWS CLI, and on-demand vCPU
quota for one headline stack (120 vCPU free: 112 for the stack, 8 for the controller and the build host; plus an
OpenSearch domain of 3 x `or2.4xlarge.search` and 3 dedicated masters).
Datasets are generated by `generator/` and stored with a SHA-256 manifest (docs/data-generation.md).

1. Deploy one stack: `obench deploy --topology headline --run-id <id> --env <dir>/env.json --bucket <bucket>
   --data-bucket <data bucket> --subnet <subnet in the pinned AZ ID> --ssh-cidr <your /32> --ttl <UTC time>
   --key-dir <dir>`, then `obench wait --env <dir>/env.json`.
2. On client A: install the code tree, then `python -m obench.prepare --env env.json --out ~/run/env-run.json
   --dest /opt/obench/data --tier M=datasets/v3/M/<seed> --tier S=datasets/v4/S/<seed>` (every file checked against the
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

# Design: the deployable benchmark system

This document explains the parts of the benchmark system and how a run moves through them: deploy a stack, run a
plan on it, check and measure both systems, archive the raw data, and build the report. [architecture.md](architecture.md)
shows where each part runs; [operations.md](operations.md) gives the operating steps. Labels are defined in the
[glossary](glossary.md).

## 1. Components

| Component | What it does | Runs on |
|---|---|---|
| `obench` CLI (`harness/obench/cli.py`) | one entry point: `deploy`, `wait`, `status`, `extend`, `start`, `teardown`, `verify` (the stack, `obench.env`); `run`, `rerun`, `stop`, `plan`, `watch`, `live`, `report` (runs and reports); `ingest-sweep`; `campaign`; `targets`; `experiment` | operator machine, controller, client A |
| Provisioning (`obench.env`) | creates a stack with the AWS CLI: key pair, a CA and a ClickHouse password for the run (Secrets Manager), host and scheduler roles, security groups, the OS-OPT domain, the ClickHouse hosts and the clients, and the TTL schedules. `teardown` deletes in dependency order; `verify` checks that nothing tagged with the run is left | operator machine or controller |
| ClickHouse hosts | the bootstrap installs the pinned release from S3, verifies its SHA-512, writes the configuration and starts `clickhouse-server` under systemd, so it survives a reboot | CH hosts |
| OS-OPT domain | `EngineMode=OPTIMIZED`, `UseCase=OBSERVABILITY`, VPC access, encryption at rest and node-to-node, HTTPS enforced, an access policy for the client role only, `AutoSoftwareUpdateEnabled=false`, the service's default cluster settings. A topology can name an external domain instead, which the run never creates or changes | AWS |
| Conductor (`obench.conductor`) | the run state machine (section 3): steps, gates, attempts, resume, STOP file; it runs the other system's units on the other client over SSH (`obench.remote`) | client A |
| Drivers (`obench.drivers`) | serial runs with recorded warm-ups; open-loop sweeps; dashboard users; an alert-rule scheduler; closed-loop streams. Backends: PPL and OpenSearch SQL (SigV4) and ClickHouse HTTPS (password). Every request is recorded. Open-loop steps above about 150 requests/s run in several processes on both clients with one shared schedule. An OS-OPT request is signed just before it is sent, after it holds its in-flight slot, because a SigV4 signature is valid for 5 minutes. The scheduler's lag and the slot wait are recorded per step | both clients |
| Loaders (`obench.loaders`) | Parquet to `_bulk` NDJSON, or the pre-built bodies, for OS-OPT; one `INSERT ... FORMAT Parquet` per file for ClickHouse; files in time order; retries by error class; the row check after the load (G-03); a memory guard that refuses settings that would exhaust client memory ([data-generation.md](data-generation.md) section 7) | both clients |
| Answer checker | renders literals, runs TC-VAL-01, matches columns by name, applies the rules of [workloads.md](workloads.md) section 3, computes the exact references once per load on ClickHouse, checks the data invariants (G-17), the result-size cap and the join right sides (G-13). `python -m obench.revalidate` compares an archived validation unit again as a new attempt | client A |
| Telemetry (`obench.telemetry`) | `hostmon` every second on the CH hosts and clients; ClickHouse `system.query_log`, `system.parts`, `system.metric_log`, `system.asynchronous_metrics`; an OS-OPT `_nodes/stats` poller every second; CloudWatch `AWS/ES` per-node and domain metrics, read after each round | clients |
| Results archive | each run directory is synced to S3 after every step; `ARCHIVE-CHECK.json` (sizes, SHA-256) before a stack is torn down (G-09) | clients |
| Report builder (`obench.report`) | the report from the archived raw data only: self-contained HTML, a full and a concise view; the gates are evaluated again with the current rules; `report --campaign` merges the rounds of a campaign | operator machine or controller |
| Live page (`obench watch`) | syncs `runs/<id>/` with the operator's credentials and rebuilds a static page (run state, current step, gates per unit, live medians, the running sweep step), opened from `file://` or 127.0.0.1 only | operator machine |
| Campaign engine (`obench.campaign`) | runs every job of a campaign spec on a controller (section 9) | controller |
| Mission Control | a web dashboard of every campaign, with optional run controls (section 9.1) | controller and AWS |

## 2. Stacks, plans, runs and units

A **stack** is one deployed topology (`infra/deploy/topologies.yaml`): an OS-OPT domain, 3 ClickHouse hosts and
clients A and B, described by its `env.json`. A **plan** (`plans/*.yaml`) lists the rounds, tests and parameters of a
run; it can extend another (`extends`, `keep_tests`, `drop_tests`, `test_overrides`), and its hash is in
`versions.lock.json`. A **run** is one execution of a plan on one stack (`runs/<id>/`). A **unit** is one test on one
system in one round (`r<round>-<test>-<system>`, system `os`, `cs`, `ch` or `both`); a load added only as a
prerequisite is `r<round>-LOAD-<system>`. Each execution of a unit is an **attempt** (`a<k>`); a rerun adds an attempt
and keeps the earlier ones. A **post-plan** (`plans/throughput.yaml`) is a second run on the same stack and load
(`--reuse-load --results-from <round run>`): it reads the round's results, such as knees and ingest rates, and loads
nothing.

## 3. Run lifecycle

```mermaid
stateDiagram-v2
  [*] --> preflight
  preflight --> qualifying
  qualifying --> qual_failed
  qualifying --> compat
  compat --> compat_blocked: G-01, G-11 or a query text fails
  compat --> loading
  loading --> validating
  validating --> blocked_answers: G-02 or G-03 fails
  validating --> measuring
  measuring --> loading: next round (fresh load)
  measuring --> halted: 2 failed units, STOP, G-01
  halted --> measuring: obench run --resume
  measuring --> reporting: all rounds done
  reporting --> archived
```

| State | Done when |
|---|---|
| preflight | the plan, catalog and environment are read and the steps are built; nothing is created |
| qualifying | the host checks TC-ENV-01 to TC-ENV-04 pass |
| compat | G-01 versions, G-11 GA-only settings, G-14 OS-OPT settings recorded, G-15 template re-test, every catalog text explained on its system (OS-OPT `_plugins/_ppl/_explain`, ClickHouse `EXPLAIN`); a text whose index or table does not exist yet is explained again in TC-CAP-01 |
| loading | the dataset is loaded into new index and table names for the round, and the row check passes |
| validating | TC-VAL-01, the row check (G-03) and TC-CAL-01 |
| measuring | the round's tests in plan order; every step uploads the run directory |
| reporting, archived | the report is built and `ARCHIVE-CHECK.json` is good (`reported` when no archive is configured) |

Every unit gets a new attempt directory; the gates before it (G-01, G-14, G-04, G-08, G-05 as configured), telemetry,
the executor, the gates after it (G-04, G-08), and its `requests.parquet`, `result.json` and `gates.json`. A run halts
on a STOP file, on the second failed unit, or when G-01 finds another version or a service update. `--resume`
continues from the first unfinished step; units whose latest attempt ended `done` are kept.

## 4. Target selection

The default targets are set in one file, `infra/deploy/targets.yaml` (`ch_version`, `ch_channel`,
`os_engine_version`, `os_service_software`): `obench deploy` takes its version defaults from it. A campaign spec pins
its own targets (`pins.ch_tag`, `pins.os_engine_version`, `pins.os_service_software`). The campaign engine deploys
the pinned ClickHouse release and guards every stack against the pins; G-01 rejects a stack on another build.

| Target | Source |
|---|---|
| ClickHouse release | the GitHub `releases/latest` of `ClickHouse/ClickHouse`; the bootstrap fetches the release assets and their `.sha512` files |
| OS-OPT engine version | `aws opensearch list-versions` in the region |
| OS-OPT service software | `ServiceSoftwareOptions` of each domain in the account; a new domain gets the newest build of its engine version |

`obench targets [--profile P] [--region R] [--offline]` is read-only. It prints the defaults and every spec's pins,
then the newest ClickHouse release, the offered OpenSearch versions and each domain's build. The conductor records
what a run used in `versions.lock.json`. A run on another version is labelled with that version and never pooled with
others, because results from different builds are not comparable.

To move a pin before a campaign starts:

1. Run `obench targets` to see a newer ClickHouse release, OpenSearch version or service-software build.
2. For ClickHouse, set `pins.ch_tag` in the spec (and `ch_version` in `targets.yaml` to move the default).
3. For the service software, create a one-node probe domain of the pinned engine version, read its build with
   `obench targets`, delete the domain, and set `pins.os_service_software`.
4. For a kept stack, whose domain stays on its build because automatic updates are off, run
   `deploy/os-update.sh --stacks <runs> --to <build> --tree <commit>`. It updates the domain, compares every index,
   mapping and setting before and after, and records the update; the reports show it. Rounds before and after an
   update are not pooled.

A changed pin starts a new comparison.

## 5. Security

| Control | Rule |
|---|---|
| Exposure | nothing is reachable from the internet except SSH on the hosts from the operator's and the controller's /32 addresses; the OS-OPT domain is in the VPC only; security groups allow only client-to-system ports (443, 8443), SSH between clients, and ClickHouse inter-node traffic (9000) ([architecture.md](architecture.md) section 3.3) |
| Auth | OS-OPT: IAM (SigV4), with an access policy that names only the client role. ClickHouse: a random password per run in Secrets Manager, and TLS with a CA made for the run |
| Encryption | OS-OPT at rest, node-to-node and HTTPS (TLS 1.2 or later); EBS encrypted; S3 server-side encryption; TLS on ClickHouse |
| IAM | one role per purpose (hosts, scheduler, controller), scoped to the run's resources and bucket prefixes. The controller and campaign roles cannot change a controller, campaign or Mission Control role, write a Mission Control bucket's `app/`, `admin/` or `commands/`, change a bucket policy, ACL or public access block, or read a dashboard secret except its password |
| Data | generated data only ([data-generation.md](data-generation.md)) |
| Live page | built locally from S3; nothing listens beyond 127.0.0.1 |
| Mission Control | reachable only from listed addresses (an API Gateway resource policy, IPv4 /24 to /32, no default) and only with HTTP Basic credentials checked against a generated secret (fail closed); a private bucket, strict CSP, HSTS; run controls only when the stack sets `ControlsEnabled=true`, with a CSRF token per session, same-origin requests, no CORS, a fixed action list and 10 commands a minute; the engine validates every command again and keeps an append-only audit log; reports render in a sandboxed frame; tunnel mode serves the same app on the controller's loopback address |

## 6. Cost guards

| Guard | Rule |
|---|---|
| Tags | every resource carries `Project=obench`, `Owner`, `Run=<id>` and `TTL=<UTC time>` |
| TTL | EventBridge Scheduler stops the EC2 hosts at the TTL; a second schedule deletes the OS-OPT domain 12 hours later (a domain cannot be stopped). `obench extend --ttl <UTC time>` moves both |
| Kept stacks | a job with `teardown: false` ends with its stack up; while the engine runs, it reports each kept stack with its TTL, so a kept stack is never forgotten |
| Archive before teardown | `obench teardown` refuses unless the run state is `archived`, or `--force --confirm <run id>` is given |
| Teardown order | the domain and the hosts together, then the security groups (the domain's network interfaces are released asynchronously), then the IAM roles and instance profiles; the bucket is kept |
| Spend | the campaign status shows the spend of each job at list price |

## 7. Run data files

| File | Content |
|---|---|
| `runs/<id>/run.json`, `versions.lock.json` | run id, plan, selection and environment summary; versions and hashes (plan, catalog, dataset manifest) |
| `runs/<id>/state.json`, `events.jsonl`, `STOP` | conductor state and step list; one line per state change, unit start and unit end; a stop request |
| `runs/<id>/<unit>/manifest.json` | the unit, its attempts and the current attempt |
| `runs/<id>/<unit>/a<k>/` | one attempt: `manifest.json` (round, system, client, targets, timings), `requests.parquet`, `result.json`, `gates.json`, `health-*.json`, `g08-*.json`, `compat/`, `env/`, `telemetry/` |
| `requests.parquet` | one row per request: query id, literal set, scheduled, start and end time (monotonic clock of the sending client), latency, status, rows, bytes, error, the ClickHouse `query_id` for `system.query_log`, the sending process |
| `answers-*.json`, `validation.json` | answers and their comparison per rule |
| `raw-os.jsonl.gz`, `raw-ch.jsonl.gz`, `raw-os-sql.jsonl.gz` | answer units only: each response body as received, with its HTTP status, size and SHA-256, up to 1 MiB per body |
| `telemetry/*.parquet`, `coverage.json` | host and engine telemetry |
| `runs/<id>/live/`, `report/`, `ARCHIVE-CHECK.json` | live page, the report and `summary.md`, archive check (G-09) |

## 8. Testing the system

| Level | What |
|---|---|
| Unit tests | `harness/tests/`, `generator/tests/` and the Mission Control app's tests: catalog rendering, each answer rule against answers that must pass and must fail, literal rotation, generator determinism and invariants, cost calculation, gates, reports built from fixture runs and compared with reference reports |
| Fake backend | `obench run --env fake` runs a plan end to end against simulated systems, without AWS |
| Dry run | `obench run --dry-run` renders the whole plan and every query text without AWS |
| Smoke | `plans/smoke-S.yaml`: every test of the headline plan, on tier S, one round, with short durations, on the `smoke` topology |
| Quick mode | `plans/quick.yaml`: every test once, shortened, on tier XS or S; never compared ([test plan](test-plan.md#51-quick-mode) section 5.1) |

## 9. Campaign engine

`obench campaign run --spec campaigns/<spec>.yaml --bindings <file>` runs on one small controller host (an instance
role, SSH only from the operator's addresses, systemd with restart on failure; anything that listens binds
127.0.0.1). The spec, in the repository, lists the jobs, their dependencies, topology, plan, round, pins and the
frozen loader settings each job loads with. Job kinds: `round`, `sweep`, `tune`, `tuned_round`, `repro`,
`experiment`, `quick`, `addendum`, `adopt` (a stack already running a plan), `historical` (a round kept for diagnosis
only) and `provision` (deploy, check and prepare a stack, then keep it). The bindings file, not in the repository,
maps logical stacks and accounts to run ids, AWS profiles, buckets, subnets and SSH ranges, and can bind existing
stacks (`existing: true`). A second account is used through a role that trusts only the controller role.

| Job phase | What the engine does |
|---|---|
| pending, queued | waits for its dependencies, then for free on-demand vCPU quota; a capacity error at deploy tears down and queues the job again |
| deploying | `obench deploy` and `obench wait` as detached processes, so an engine restart does not stop them |
| checking | the dataset's `_READY` in the account's bucket; the guards (AZ ID, instance types, ClickHouse tag, OS-OPT service software); a G-01 mismatch rejects the stack for scored use |
| preparing | the code tree and the dataset on both clients, the SHA-256 of every file against the manifest, the manifest hash against the pin, the tree hash on both clients |
| ready, running | writes the frozen loader setting and the job record into the run's environment, starts the conductor (`obench run --round-index N`) and polls it; one automatic `--resume` after a halt that is not a gate decision or the failed-units rule |
| rerunning | `rerun-<job>@<tag>`: for a halted job with idle clients, runs `obench rerun` for the named units on the loaded data, then resumes the conductor when every unit ends `done` |
| restart | `restart-<job>@<tag>`: stops the conductor and its loaders, archives the attempt under `aborted-<n>/`, drops its load targets, and runs the job again as a new conductor run |
| hold, release | `hold-<job>@<tag>` or `hold-all@<tag>` and `release-...`; the newest signal decides; a held job is not stepped unless a process of it is in flight |
| tune | one trial run per candidate slot (`plans/T1-trial.yaml`), the rule of `plans/T1-candidates.yaml` applied, the selection frozen; the tuned rounds load with it |
| archiving, tearing_down | mirrors the stack's archive to the campaign prefix; then, unless the job keeps its stack, `teardown` and `verify` |
| commands | a local inbox and an S3 prefix written by Mission Control; schema, action list, target and state checks; reused nonces and stale commands refused; every command in the audit log |

The engine's state is one JSON file, mirrored to S3, so a restarted engine continues where it stopped. Every poll it
writes `campaign-status.json` (job phase, current unit, units done, failures, halts, ETA, spend at list price), and
it copies the status to S3 every 5 minutes. Engine events (job started or finished, setting frozen, halts, guard
violations) feed an external notifier that reads the status file. `obench report --campaign` builds one report from
the scored run folders: ratios per stack, their geometric mean and the spread between stacks.

### 9.1 Mission Control

A read-only web dashboard of every campaign a controller runs, with optional run controls.

- **Data path.** A publisher on the controller (lowest CPU and IO priority, CPU and memory caps) reads each
  campaign's engine state and status files, the S3 run archives, the host sampler and the domain's CloudWatch metrics,
  and writes small JSON documents to a private bucket. It never contacts the engine process, a system under test or a
  load client, so it cannot change what a run measures.
- **Status rule.** One function decides every unit status shown: the final status comes from the unit's `unit_end`
  event; a unit is `running` only while its conductor is alive and its heartbeat is newer than 2 poll intervals;
  units not finished when a run halts or ends are `stopped`, with the reason; a started unit with stale liveness is
  `unknown`. Every panel shows the time of its data and greys out when the data is older than 2 poll intervals.
- **ETA rule.** A running job ends at the later of its start plus its estimate and a projection from measured
  progress, plus the post-plan estimate. Jobs not yet running follow their dependencies; the campaign ETA is the end
  of the critical path. Every ETA states its basis.
- **Reports.** The full report of every finished run is copied with secrets, host names, addresses and instance ids
  removed (account ids and ARNs are kept) and shown in a sandboxed frame; the newest 5 runs per campaign are kept.
- **Hub.** One Mission Control per account. Each deployment's publisher writes its campaigns under
  `data/<deployment>-<campaign>/` and its own index file; an index function merges the index files.
- **Failures.** `failures.json` per campaign has one record per unit attempt that did not end `done`: what (test,
  system, unit, attempt, status, error class), how (the error text, every gate not passed with its value and limit,
  a log tail), where, when, and whether it counts (`superseded_by`). Every text is redacted and checked against the
  denylist.
- **Truth check.** Every 2 minutes, the dashboard is read through the gate and compared with a direct read of the
  engine's files. A difference that persists past one poll interval, missing unit data, or a report that does not
  load raises an alert.
- **Controls.** Start a campaign run, hold or release, stop, restart, run one test, lease or unlease a stack, and tear
  down (the job id typed again). The dashboard writes one command object per action; the engine validates it again,
  applies it by its own signals and records the result in the audit log, which the dashboard shows.
- **Explanations.** Per test and query, generated by `tools/workloads_appendix.py --json`. Each test's panel says
  what the test does, why it is needed and what counts as a pass (from [test-purpose.md](test-purpose.md) and the
  test plan), how it runs in the selected campaign, and its progress and results per round and system. A contract
  test fails when a test of any plan lacks one of the three texts.
- **Writes.** Each document is written to a temporary file, flushed and renamed over the old one, so a failed write
  leaves the previous document whole; a document is recorded as published only after its file and upload succeed.

### 9.2 Repeating the whole setup

`deploy/up.sh` creates the environment from a clean checkout with one administrator profile: preflight (tools,
region, AZ ID, vCPU quota), a data bucket and the controller address, the controller, the dataset copy checked against
its manifest, Mission Control (deny checks before any upload), and the engine. `deploy/account-add.sh` adds a second
account (a data bucket and a role only the controller role may assume). `deploy/down.sh` removes everything and fails
unless every campaign resource in every account answers not-found.

## 10. Managed OS-OPT against a fully self-managed design

| Area | Both systems self-managed | Here |
|---|---|---|
| Systems | both on identical EC2 hosts | ClickHouse self-managed on EC2; OS-OPT a managed domain, addressed as an endpoint |
| Host qualification | both systems | ClickHouse hosts only; OS-OPT nodes are visible only through `_nodes` facts |
| Cold protocol | restart and page-cache drop on both | a reboot of every data node on both sides, after gate G-16; not run, because G-16 failed on the tested build |
| Latency source | client round trip, with server time as a cross-check | client round trip only: OS-OPT responses carry no server timing |
| Telemetry | host agents on every system | host agents on ClickHouse only; OS-OPT through `_nodes/stats` (1 s) and CloudWatch per-node metrics |
| Auth | often none | SigV4 (mandatory on OS-OPT), and a password and TLS on ClickHouse for symmetry |

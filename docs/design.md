# Design: the deployable benchmark system

Goal: deploy the benchmark system, select targets (ClickHouse release, available managed OpenSearch engine
versions), start a run, and watch progress live. Section 9 lists how the managed OS-OPT side changes a design in which
both engines would be self-managed on identical hosts.

## 1. Components

| Component | What it does | Runs on |
|---|---|---|
| `obench` CLI (Python) | `deploy`, `status`, `extend`, `teardown`, `verify` (environment, `obench.env`), `run` (with `--only`, `--query`, `--system`, `--round`, `--round-index`, `--tier`, `--reuse-load`, `--results-from`, `--resume`, `--dry-run`), `rerun <run> <unit> [--reason]`, `stop`, `watch`, `live`, `report` (one run, or `--campaign` to merge rounds), `plan`, `ingest-sweep`, `campaign`; `python -m obench.revalidate` re-scores an archived validation unit (D-81); usage in [operations.md](operations.md) | operator machine (environment), client A (run) |
| Provisioning (v1) | AWS CLI calls from `obench.env` (D-44): key pair, per-run CA and CH password in Secrets Manager, host and scheduler roles, security groups, the OS-OPT domain, CH hosts and clients, EventBridge Scheduler TTL guards (stop hosts at TTL, delete the domain 12 h later); `teardown` deletes in dependency order and `verify` checks that nothing tagged with the run is left. A CDK app is the planned successor | operator machine |
| SUT provisioner: CH | EC2 launch template, gp3 volume, bootstrap installs the pinned release assets from S3, verifies SHA-512, writes config, starts `clickhouse-server` under systemd; the unit is ordered after cloud-init without a dependency cycle so it survives reboots | CH hosts |
| SUT provisioner: OS-OPT | `CfnDomain` with `EngineMode=OPTIMIZED`, `UseCase=OBSERVABILITY` (the pilot created the domain with the same parameters through `aws opensearch create-domain`, `infra/pilot/provision.sh`; the access policy must be a single-line JSON string), VPC options, encryption at rest, node-to-node encryption, HTTPS enforced, access policy for the client role, `AutoSoftwareUpdateEnabled=false`; service-default cluster settings, recorded by G-14 (D-32, D-35); or an external endpoint (another OS-OPT build) | AWS API |
| Conductor | run state machine (section 3), step guards, gates, resume after reboot, STOP file; executes the other system's units on the other client (`obench.remote`, D-45) | client A or B |
| Driver | serial (with recorded warm-up executions), open-loop sweeps, dashboard users (all panels of a dashboard at once on a fixed 30 s schedule), an alert-rule scheduler (one evaluation per rule per period at a fixed phase), closed-loop heavy streams for TC-ISO-01; backends `ppl`, `opensearch-sql` (SigV4) and `clickhouse-http` (HTTPS, password); answer capture; per-request records; the open-loop scheduler never sleeps longer than 50 ms in one wait; open-loop steps above about 150 req/s run in several driver processes on both clients with one shared schedule (D-75); OS-OPT requests are signed right before the send, after the request holds its in-flight slot, because a SigV4 signature is valid for 5 minutes and a queued request can wait longer under backpressure (D-79); per step the driver's own scheduling lag and the slot wait are recorded separately (D-76); every obench process raises its soft open-file limit to 65,536, and the clients' login sessions have the same limit (D-85) | both clients |
| Loaders | Parquet to `_bulk` NDJSON in bulks up to 10 MB, retry with backoff on 429/5xx and per-item 429 (pilot `os_load.py`); logs go to `obench-logs` and spans to `obench-spans`, on the target index bodies (D-131, D-132); one Parquet file per `INSERT ... SELECT ... FROM input(...) FORMAT Parquet` into the ClickStack tables (system `cs`, D-135, D-158), values placed in columns and map keys (D-137); files sent in time order (D-42); post-load row check in PPL `stats` and ClickHouse SQL against values computed from the Parquet files (D-138; no `_count` on OS-OPT); memory guard refuses batch and concurrency settings that would exhaust client memory | both clients |
| Answer checker | renders literals, runs TC-VAL-01, matches columns by name (PPL `stats` puts aggregates before group keys; nested PPL objects are flattened to dotted names), applies equivalence rules including the tie-aware `topn_ties` (optionally on named `compare` columns after a sample-row check, D-81), `sorted_prefix` and `any_n` (predicate checks by `row_id` against ClickHouse); a validation unit can be compared again offline from its archived answers as a new attempt (`obench.revalidate`, D-81); computes the exact references once per load on CH (`quantileExact`, `uniqExact`), checks the generator invariants (G-17), row counts against the 10,000-row cap and join right sides against `subsearch_maxout` when the OS-OPT plan applies it (G-13, D-182) | client A |
| Telemetry | CH and clients: `hostmon` 1 s; CH `system.query_log`, `system.parts`, `system.metric_log`, `system.asynchronous_metrics`. OS-OPT: `_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker,http` poller at 1 s (30 of 30 samples succeeded in the pilot), CloudWatch `AWS/ES` pull per minute after each round: 116 per-node metrics (dimension `NodeId`) and the domain-level metrics (E8) | clients, CH hosts |
| Results archive | run directories synced to S3 after every step, `ARCHIVE-CHECK.json` before teardown | clients |
| Report builder | final report from archived raw data (HTML, self-contained, `:target` drill-in); the gates are evaluated again with the current rules; "How this was measured" and the validity section explain G-06 and the backpressure rule (D-76), and each test's drill-in lists the steps whose in-flight cap was full with their slot wait and the client lag G-06 judged; the D-77 ramp (extra steps, the step that saturated, pass or FAIL) is in each throughput test's drill-in; a reduced M plan (D-78) is stated in a banner with the tests run and not run at tier M | operator machine |
| Live page | `obench watch` syncs `runs/<id>/` with the operator's credentials and rebuilds a static page served from `file://` or 127.0.0.1 only; CloudWatch dashboard + alarms for at-a-glance status. Panels: run state and current step (section 3), gates passed/failed per unit, per-query progress of the serial test with live medians, the running sweep step (offered vs achieved rate, p99 against the target), node CPU/heap/IO of both systems, spend against the budget | operator machine |

## 2. Architecture

The diagram below is the CDK target layout. The v1 deployment that runs today (AWS CLI provisioning, public IPs with
SSH from listed /32 addresses only, D-44) is drawn in detail in [architecture.md](architecture.md).

```mermaid
flowchart LR
  subgraph op["Operator machine"]
    cli["obench CLI"]
    live["live page (file:// or 127.0.0.1)"]
  end
  subgraph acct["AWS account, us-west-2"]
    subgraph astack["ObenchAccount stack"]
      s3[("S3 obench-&lt;acct&gt;<br/>artifacts/ datasets/ runs/")]
      bud["AWS Budget + alarm"]
    end
    subgraph rstack["ObenchRun-&lt;id&gt; stack"]
      subgraph vpc["VPC, one private subnet per AZ ID in use, no IGW, no NAT during runs"]
        clia["cli-a c7g.8xlarge<br/>conductor, driver, loader"]
        clib["cli-b c7g.8xlarge<br/>driver, loader"]
        ch1["ch-1 r8g.4xlarge"]
        ch2["ch-2 r8g.4xlarge"]
        ch3["ch-3 r8g.4xlarge"]
        dom["OS-OPT domain (VPC endpoint)<br/>3 x or2.4xlarge.search + 3 masters"]
        gw["S3 gateway endpoint"]
        ep["interface endpoints: ssm, ssmmessages,<br/>ec2messages, monitoring, logs, es (control plane)"]
      end
      cw["CloudWatch dashboard + alarms"]
      ttl["EventBridge Scheduler: TTL stop/delete"]
    end
  end
  clia & clib -- "HTTPS 8443, password" --> ch1 & ch2 & ch3
  clia & clib -- "HTTPS 443, SigV4" --> dom
  clia & clib & ch1 & ch2 & ch3 --> gw --> s3
  cli -- "CloudFormation, SSM, S3 read" --> acct
  cli --> live
```

Engine artifacts (ClickHouse release assets, Python wheels, OTel Demo images for seed capture) are staged into S3 once
per account by a short-lived staging stack with a NAT gateway; run hosts have no internet route, so a run cannot depend on anything outside the staged artifacts.

## 3. Run lifecycle

```mermaid
stateDiagram-v2
  [*] --> preflight
  preflight --> staging: artifacts or dataset missing
  preflight --> deploying
  staging --> deploying
  deploying --> bootstrapping
  bootstrapping --> qualifying
  qualifying --> compat
  qualifying --> qual_failed
  compat --> compat_blocked: G-01, G-11 or a query text fails
  compat --> loading
  loading --> validating
  validating --> blocked_answers: G-02 or G-03 fails
  validating --> measuring
  measuring --> loading: next round (fresh load)
  measuring --> halted: 2 failed units, gate, OS service update
  halted --> measuring: obench run --resume
  measuring --> reporting: all rounds done
  reporting --> archived
  archived --> torn_down: obench teardown
  qual_failed --> torn_down
  compat_blocked --> torn_down
  blocked_answers --> torn_down
```

| State | Done when |
|---|---|
| preflight | quotas (vCPU, OR instances), instance offerings in the AZ ID, prices, plan hash, harness tests green; nothing created |
| deploying | stack complete; OS domain `Processing=false`, green; CH and clients online in SSM |
| bootstrapping | every host `bootstrap.json` ok; CH version and SHA-512 checked |
| qualifying | TC-ENV-01..04 (CH) pass |
| compat | G-01 versions, G-11 GA-only settings, G-14 OS-OPT settings recorded, G-15 template re-test, every catalog text explained on its engine (OS `_plugins/_ppl/_explain`, which returns the Calcite plan; CH `EXPLAIN`); texts whose index or table does not exist yet are recorded as deferred and explained again in TC-CAP-01 |
| loading | dataset loaded into new index/table names for this round; counts equal manifest |
| validating | TC-VAL-01, G-03 row check, TC-CAL-01 (OS-OPT and ClickHouse on the ClickStack tables, D-46, D-158) |
| measuring | the round's test cases in plan order; every step uploads its run directory |
| reporting / archived | report built; `ARCHIVE-CHECK.json` ok (sizes, SHA-256) |

Plans are YAML files (`plans/headline-T0.yaml`, `plans/T1.yaml`, `plans/smoke-S.yaml`) listing rounds, test cases and
parameters; the plan hash is part of `versions.lock.json`. A plan can extend another (`extends`, `keep_tests`,
`test_overrides`): `plans/m-core-q.yaml` keeps the queries that run or cover the OTel set (D-104) and their throughput tests of `headline-T0.yaml` (D-78), and
`plans/quick.yaml` shortens every test of `plans/smoke-S.yaml`, which extends the headline plan (D-73). A post-plan (`plans/throughput.yaml`, `plans/m-core-q-d79.yaml`,
`plans/m-core-q-d80.yaml`, `plans/m-core-q-peak.yaml`, `plans/m-core-q-val12.yaml`) is a second conductor run on the same stack and load
(`--reuse-load --results-from <round run>`): it reads the round's results (knees, ingest rates) from that run and
starts no load (D-71, D-79, D-80, D-81, D-82).

## 4. Target selection

The default targets are set in one file, `infra/deploy/targets.yaml` (`ch_version`, `ch_channel`, `os_engine_version`,
`os_service_software`). `obench.env deploy` takes its `--ch-version`, `--ch-channel` and `--os-version` defaults from
it, and so do the pilot scripts (`infra/pilot/bootstrap-host.sh`, `provision.sh`) and the fake backend. A campaign spec
pins its own targets (`pins.ch_tag`, `pins.os_service_software`): the campaign engine deploys the pinned ClickHouse
release and guards every stack against both pins (G-01 rejects a stack whose service software differs).

| Target | Source | Command |
|---|---|---|
| ClickHouse release | GitHub `releases/latest` of `ClickHouse/ClickHouse` (GitHub is allowed; no access to ClickHouse websites); the release assets and their `.sha512` files are fetched by the host bootstrap | `obench targets` |
| OS-OPT engine version | `aws opensearch list-versions` in the region; a version newer than the default is reported, and a campaign moves to it only before its runs start (D-01) | `obench targets` |
| OS-OPT service software | `ServiceSoftwareOptions` of each OpenSearch domain in the account (`describe-domains`); a new domain's build is known only once a domain of that version exists | `obench targets` |

`obench targets [--profile P] [--region R] [--offline]` is read-only: it prints the defaults and every spec's pins,
then the newest ClickHouse release, the offered OpenSearch versions and each domain's service-software build. The
conductor records what a run used in `versions.lock.json` (section 2 of the test plan). A run with a version other
than the pinned one is labelled with that version and never pooled with others, because results from different
builds are not comparable.

Moving a pin, before a campaign starts:

1. `obench targets` shows a newer ClickHouse release or OpenSearch version, or a domain reports a newer
   service-software build (`update available`).
2. ClickHouse: set `pins.ch_tag` in the campaign spec (and `ch_version` in `targets.yaml` to move the default).
3. Service software: AWS gives a new domain the newest build of its engine version, so once AWS ships a build every
   new stack of a spec that pins the old one is rejected by G-01. Create a one-node probe domain of the pinned engine
   version (for example `aws opensearch create-domain --domain-name obench-probe --engine-version OpenSearch_3.7
   --engine-mode OPTIMIZED --cluster-config InstanceType=or2.large.search,InstanceCount=1 ...`), read its build with
   `obench targets`, delete the domain, and set `pins.os_service_software` (and `os_service_software` in
   `targets.yaml`) to that build. A changed pin starts a new comparison: results of the old and new build are not
   pooled.
4. Kept stacks (D-343): a domain created earlier stays on its build (automatic updates are off), so a spec that pins
   the newer build rejects it. `deploy/os-update.sh --stacks <runs> --to <build> --tree <commit>` updates such a domain
   with `start-service-software-update`, compares every index, mapping, setting and object before and after, runs
   the data and settings checks and records the update in env.json; the reports show "updated from <build> on
   <date>" (D-344). Rounds before and after it are not pooled.

## 5. Security

| Control | Rule |
|---|---|
| Exposure | nothing reachable from the internet except SSH on the hosts from the operator's /32 addresses (v1, D-44); OS-OPT domain in VPC only; CH listens on its private IP; security groups allow only client to SUT ports (443, 8443), client to client SSH (remote units, D-45) and CH inter-node (9000 for Distributed) |
| Auth | OS-OPT: IAM (SigV4) with a resource policy naming only the client role; CH: per-run random password in Secrets Manager, TLS with a per-run CA |
| Encryption | OS at rest + node-to-node + HTTPS enforced (TLS 1.2+); EBS encrypted; S3 SSE; TLS on CH |
| IAM | one role per job (clients, CH hosts, conductor, staging), least privilege, scoped to the run's resources and bucket prefixes |
| Operator access | SSH with the run's key pair from the operator's /32 addresses (v1); hosts reach each other with a per-run intra key; SSM Session Manager is the planned replacement |
| Data | generated data only (data-generation.md); no other data source is staged into a run account |
| Live view | built locally from S3 with the operator's credentials; nothing listens beyond 127.0.0.1 |
| Mission Control (D-74) | reachable only from allowlisted addresses (an API Gateway resource policy, IPv4 /24 to /32, no default) and only with HTTP Basic credentials checked against a generated secret (fail closed); private bucket, strict CSP, HSTS; run controls only when the stack sets `ControlsEnabled=true`, with a per-session CSRF token, same-origin requests, no CORS, a fixed action allowlist and 10 commands a minute; the engine validates every command again and keeps an append-only audit log; reports render in an opaque-origin sandbox; tunnel mode serves the same app on the controller's loopback |

## 6. Cost guards

| Guard | Rule |
|---|---|
| Tags | every resource `Project=obench`, `Owner`, `Run=<id>`, `TTL=<UTC time>` |
| TTL | EventBridge Scheduler stops EC2 at TTL; a second schedule deletes the OS-OPT domain at TTL + 12 h unless extended (the domain cannot be stopped); `obench extend` moves both |
| Budget | AWS Budget per run with alarm at 50/80/100% of the estimate; at 100% the conductor halts after the current unit |
| Idle | CH hosts stopped while only OS-OPT is loading (and the reverse is not possible); conductor logs idle time |
| Archive before teardown | `obench teardown` refuses unless state is `archived` or `--force` with typed confirmation |
| Unattended watch | the conductor writes its state to S3 after every step; a scheduled script on the operator machine reads it and notifies only on a halt, a failed gate, a budget alarm or completion, so a multi-day run needs no one watching it |
| Teardown order | delete the domain and terminate the hosts together, wait for both, then delete the security groups (the domain's VPC ENIs are released asynchronously), then IAM roles and instance profiles; the bucket is kept (pilot E9) |

## 7. Run data files

| File | Content |
|---|---|
| `runs/<id>/versions.lock.json` | versions, hashes, plan, catalog, dataset manifest |
| `runs/<id>/run.json`, `state.json`, `events.jsonl`, `STOP` | run header and selection, conductor state and step list, one event per change, stop request |
| `runs/<id>/<unit>/manifest.json` | unit, its attempts and the current attempt (units are `r<round>-<test>-<os, ch, cs or both>`, cs being ClickHouse with the ClickStack schema; a load added only as a prerequisite is `r<round>-LOAD-<system>`) |
| `runs/<id>/<unit>/a<k>/` | one attempt (D-48; a rerun adds `a<k+1>` and keeps the earlier ones): `manifest.json` (round, system, client, executing host, targets, timings), `requests.parquet`, `result.json`, `gates.json`, `health-*.json`, `g08-*.json`, `compat/`, `env/`, `telemetry/` |
| `runs/<id>/<unit>/a<k>/requests.parquet` | one row per request: query id, literal set, scheduled/start/end ns (monotonic clock of the executing client), status, bytes, rows, errors; CH `query_id` for joining `system.query_log` diagnostics |
| `runs/<id>/<unit>/a<k>/answers-*.jsonl`, `validation.json` | answers and comparison per rule |
| `runs/<id>/<unit>/a<k>/raw-os.jsonl.gz`, `raw-ch.jsonl.gz`, `raw-os-sql.jsonl.gz`, `raw-<variant>-os.jsonl.gz`, `raw-<variant>-ch.jsonl.gz` | answer units only: each OS-OPT and CH response body as received (the OpenSearch SQL variant's and each `os_variants` index's in their own files), with its HTTP status, size and SHA-256, up to 1 MiB per body (D-130) |
| `runs/<id>/<unit>/a<k>/telemetry/*.parquet` | host and engine telemetry, `coverage.json` |
| `runs/<id>/live/`, `runs/<id>/report/`, `ARCHIVE-CHECK.json` | live page, built report and `summary.md`, archive check (G-09) |

## 8. Testing the system

| Level | What |
|---|---|
| Unit | catalog rendering, equivalence rules (each rule against hand-made answers that must pass and must fail, including ties and `any_n` predicate failures), determinism of literal rotation, generator invariants I-1..I-6 on tier XS, cost calculator, gate evaluation, report build on synthetic data (the mockup generator doubles as a fixture) |
| Dry run | `obench run --dry-run` renders the full plan and every query text without AWS |
| Smoke | tier S on the smallest topology (3 x `or2.xlarge.search` and 3 x `r8g.xlarge`), all steps, 1 round |
| Full | the headline plan |

## 9. Campaign engine (D-53)

`obench campaign run --spec campaigns/headline-v1.yaml --bindings <operator file>` runs on one small controller host
(instance role, SSH only from the operator ranges, systemd with restart on failure; anything that listens binds
127.0.0.1). The spec in the repository lists the jobs (`adopt`, `sweep`, `round`, `tune`, `tuned_round`, `repro`,
`experiment`, `historical` for a round that ran earlier and is kept for diagnosis only, D-150, and `provision`,
which deploys, checks and prepares a stack and keeps it without a run, D-342), their dependencies, topology, plan, round index and the sweep whose frozen loader setting each job
loads with; the bindings file (not in the repository) maps logical stacks and accounts to run ids, AWS profiles,
buckets, subnets and SSH ranges. A second account is used through a role that trusts only the controller role.
The controller and campaign roles may not change a controller, campaign or Mission Control role (their own
included), write a Mission Control bucket's `app/`, `admin/` or `commands/`, change a bucket's policy, ACL or public
access block, or use a dashboard secret except to read the password (D-65, D-109).

| Job phase | What the engine does |
|---|---|
| pending / queued | waits for its dependencies, then for a free slot: on-demand vCPU quota minus running instances minus stacks it is deploying (a stack needs 112 vCPU plus the domain); a capacity error at deploy tears down and re-queues |
| deploying | `obench deploy` + `obench wait` as detached processes (an engine restart does not stop them) |
| checking | dataset `_READY` in the account's data bucket; guards (AZ ID, instance types, CH tag, OS-OPT service software); a G-01 mismatch rejects the stack for scored use |
| preparing | code tree (tarball of the engine's checkout) and the dataset on both clients, SHA-256 per file against the manifest, manifest hash against the pinned value, tree hash on both clients |
| ready / running | waits for the frozen loader setting, writes it and the job record into the run env, starts the conductor (`obench run --round-index N`) or the sweep under nohup; polls state; guards every poll; one automatic `--resume` on a halt that is not a gate decision or the failed-units rule (a resume does not rerun failed units, so that rule would fire again after the next step; the job halts at once, naming the units and `rerun-<job>@<tag>`); a halted job keeps the engine running, waiting for a restart, rerun or dashboard command |
| rerunning (D-86) | `rerun-<job>@<tag>` (`obench campaign rerun <job> <unit,...> --reason`): for a job that is halted or between steps, with both clients idle and no obench run on them, the engine runs `obench rerun` for the named units on the loaded data (one script on client A, each unit on its own client; when the engine's code tree differs from the clients', the script first installs it on both, as before a post-plan), follows their attempts, and when every unit ends done resumes the conductor with `--resume` and the job runs on; a unit that does not pass sends the job back to halted with the reason. A request that does not meet the conditions is refused and recorded. The units' attempts are kept in the job record; Mission Control shows the job `recovering` |
| archiving / tearing_down | mirrors the stack's archive prefix to the central campaign prefix, then `teardown` and `verify` empty |
| hold / release (D-73) | operator signals `hold-<job>@<tag>` or `hold-all@<tag>` (the signal text is the reason) and `release-...`; the newest decides; a held job shows phase `held` and is not stepped unless a process of it is in flight |
| quick (D-73) | leases stacks through the registry `/opt/obench-campaign/campaigns.json` (`{campaigns, leases}`; the owner skips a leased stack), installs the code tree and the tiers' data, runs budget-packed test groups (one per stack at a time, own target names, dropped after each run), polls each stack with one ssh call, merges one report per tier |
| commands (D-73) | local inbox and an S3 prefix written by the dashboard; schema, allowlist (start-campaign, hold, release, stop, restart, run-test, lease, unlease, teardown), target and state checks, nonce reuse and stale commands refused; every command appended to the audit log |
| restart (D-68) | operator signal `restart-<job>@<tag>` on a halted or running round: aborting (STOP, stop the conductor and loaders, archive the attempt under `aborted-<n>/`, drop its load targets on both engines), then checking -> preparing -> ready -> running as conductor run `-a<n+1>` |
| tune (T1, D-63) | on the rehearsal stack: prepare, preflight of every candidate's settings, one trial run per candidate slot (`plans/T1-trial.yaml`), the rule of `plans/T1-candidates.yaml` applied to the trial measurements, the selection record frozen in the state and archived; tuned rounds load with it (env `tuning`) |

State is one JSON file (local, copied to S3), so a restarted engine continues where it was. The engine writes
`campaign-status.json` and a live page every poll (job phase, current unit, units done, failures, halts, ETA in UTC
and Vancouver time, spend at list price) and copies both to S3 every 5 minutes. Engine events (job started or
finished, setting frozen, halts, queued for capacity, guard violations) feed an external notifier that reads the
status file; no part of the campaign needs an operator unless a job halts. `obench report --campaign` builds one
report from the scored run folders: ratios per stack, the geometric mean across stacks and the between-stack spread;
a rehearsal is shown separately.

### 9.1 Mission Control (D-74)

A read-only web dashboard of every campaign the controller runs, with optional run controls.

- **Data path.** A publisher on the controller (lowest CPU and IO priority, CPU and memory caps) reads each
  registered campaign's engine state and status files, the S3 run archives, the host sampler chunks and the domain's
  CloudWatch metrics, and writes small JSON documents to a private bucket. It never contacts the engine process, a
  system under test or a load client, so it cannot change what a run measures; stopping it changes nothing.
- **Status rule.** One function decides every displayed unit status: a unit's final status comes from its
  `unit_end` event; it is `running` only while its conductor is alive and its heartbeat is newer than 2 poll
  intervals; units not finished when a run halts or ends are `stopped` with the reason; a started unit with stale
  liveness is `unknown`. Every panel shows the time its data is from and greys out when it is older than 2 poll
  intervals. A job that runs units, is running or done, and has no unit data is shown as "NO UNIT DATA", never as
  an empty matrix.
- **ETA rule.** A running job ends at max(run start + its estimate, a measured projection) plus the post-plan
  estimate; a measured projection needs measured progress (a load's rows left at its measured rate); jobs not yet
  running chain after their dependencies; the campaign ETA is the end of the critical path. Every ETA carries its
  basis.
- **Reports.** The full report of every finished run (the merged report per tier, and each test group's report) is
  copied with account identifiers removed and shown in a sandboxed frame; the newest 5 runs per campaign are kept.
- **Hub (D-109).** One Mission Control per account. Each deployment's publisher writes its campaigns under
  `data/<deployment>-<campaign>/` and its own index file `data/index/<deployment>.json`; the index function merges
  the files (collisions refused, stale files marked) and the picker shows current runs, then past runs. A
  deployment's teardown publishes once more with its campaigns ended and leaves their documents in the hub.
  A run counts as complete only when its report is published and readable through the gate.
- **Failures.** `failures.json` per campaign holds one record per unit attempt that did not end `done` (failed,
  invalid, error, stopped, unknown), in the current conductor runs and in the runs they superseded (aborted
  attempts, superseded post-plans, the main plan's units a post-plan reruns): what (test, side, unit, attempt,
  status, error class), how (the error text up to 4 KB, every gate not passed with its measured value and limit,
  for sweeps, holds and peaks the last step reached and the saturation verdict, a log tail of at most 40
  WARNING/ERROR or traceback lines), where (job, stack, conductor run, step, evidence folder), when, and whether it
  counts (`superseded_by` names the run and the decision that replaced it). Every text is redacted and the document
  passes the denylist; it is capped at 1.5 MB. The unit panel lists the attempts newest first (superseded ones
  collapsed), the matrix tooltip gives the one-line cause, and a cell whose only failures are superseded shows the
  current attempt with an "earlier attempt failed" dot. Units of a round's main plan that its post-plan reruns are
  shown `superseded`, and a post-plan whose conductor has not archived its state yet shows its plan's steps with the
  engine's current step running.
- **Truth check.** Every 2 minutes, without an operator, the dashboard is read through the gate and compared with a
  direct read of the engine's files; a difference that persists past one poll interval, missing unit data, or a
  ready report that does not load raises an alert.
- **Controls.** start a campaign run, hold or release, stop, restart, run one test (quick mode), lease or unlease a
  stack, and teardown (the job id typed again). The dashboard writes one command object per action; the engine
  validates it again (schema, allowlist, target and state, nonce, age), applies it by its own signals and records
  the result in an append-only audit log, which the dashboard shows. Exposure: see section 5.
- **Explanations.** Per test and query, generated by `tools/workloads_appendix.py --json` from the same sources as
  the workloads appendix. Each test's panel answers four questions in this order: what it does (`purpose.what`, then
  the procedure of `docs/test-plan.md` section 7), why it is needed (`purpose.why`) and what counts as a pass
  (`purpose.pass`, with each gate id and its plain meaning), all three from `docs/test-purpose.md`; how it runs in
  the selected campaign (every plan the campaign runs, its main plans and post-plans with the jobs that run them,
  the decisions each plan names, the merged parameters, whether it is scored); and its progress and results per
  round and system (pending, running with the live step line, done with its headline result, failed with the cause,
  superseded, not in plan; each opens the unit), interim until the round's gates pass. A test of a campaign's plan
  without what, why or pass is listed in `explain.missing` and in the campaign document's `explain_missing`, and the
  truth check reports it; a contract test fails when any test of any plan in `plans/` lacks one.
- **Writes.** The publisher writes every document to a temporary file in the same directory, flushes it to disk and
  renames it over the old one, so a failed write (a full disk) leaves the previous document whole. A document whose
  file is missing, empty or not the body last written is written and uploaded again; the caches record a document
  only after its file and its upload succeeded, so a failed write or upload is retried on the next cycle. The
  explanations are rebuilt hourly, and on the next cycle when their file is not good or their build failed; the
  campaign document's `explain_state` says whether they are published, and the truth check reports when not.

### 9.2 Repeating the whole setup

`deploy/up.sh` creates the environment from a clean checkout with one administrator profile: preflight (tools,
region, AZ ID, vCPU quota), a data bucket and controller address, the controller, the dataset copy checked against
its manifest, Mission Control (deny checks before any upload), and the engine on the spec. `deploy/account-add.sh`
adds a second account (data bucket, a role only the controller role may assume). `deploy/down.sh` removes everything
and fails unless every campaign resource in every account answers not-found. Runs are then started and stopped from
Mission Control.

## 10. Managed OS-OPT vs a fully self-managed design

| Area | Both engines self-managed | Here |
|---|---|---|
| SUTs | both engines self-managed on identical EC2 hosts | CH self-managed on EC2; OS-OPT managed domain, addressed as an endpoint |
| Host pairs | 2 identical pairs, crossover | one SUT per system; clients swap between rounds |
| Host qualification and moves | both SUTs | CH hosts only; OS-OPT nodes are not visible (verified via `_nodes` facts only) |
| Cold protocol | `sutctl` restart + page-cache drop on both | reboot of every data node on both sides: OS-OPT `REBOOT_NODE` node by node on a separate cold-test domain with 1 replica (a second instance of the domain stack), CH EC2 reboot; gate G-16 first (D-19). Not run on the tested build: G-16 failed (D-43) |
| Latency source | client round trip, server time as a cross-check | client round trip only: OS-OPT responses carry no server timing (D-21) |
| Telemetry | host agents on every SUT | host agents on CH only; OS-OPT through `_nodes/stats` (1 s) and CloudWatch per-node metrics |
| Auth | engines unauthenticated | SigV4 (mandatory on OS-OPT) and password + TLS on CH, for symmetry (D-11) |
| Datasets | public suites + web-analytics | generated OTel logs and spans only |
| Report | final report pattern | same pattern, new sections for cost and price-performance |

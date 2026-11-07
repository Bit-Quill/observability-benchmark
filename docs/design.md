# Design: the deployable benchmark system

Goal: deploy the benchmark system, select targets (ClickHouse release, available managed OpenSearch engine
versions), start a run, and watch progress live. Section 9 lists how the managed OS-OPT side changes a design in which
both engines would be self-managed on identical hosts.

## 1. Components

| Component | What it does | Runs on |
|---|---|---|
| `obench` CLI (Python) | `preflight`, `targets`, `lock`, `data`, `deploy`, `run`, `watch`, `stop`, `report`, `teardown` | operator machine |
| CDK app (Python) | `ObenchAccount` stack (bucket, budget, AMI pipeline) and `ObenchRun-<id>` stack (VPC, CH hosts, OS-OPT domain, clients, alarms, TTL schedule) | operator machine to CloudFormation |
| SUT provisioner: CH | EC2 launch template, gp3 volume, bootstrap installs the pinned release assets from S3, verifies SHA-512, writes config, starts `clickhouse-server` under systemd; the unit is ordered after cloud-init without a dependency cycle so it survives reboots | CH hosts |
| SUT provisioner: OS-OPT | `CfnDomain` with `EngineMode=OPTIMIZED`, `UseCase=OBSERVABILITY` (the pilot created the domain with the same parameters through `aws opensearch create-domain`, `infra/pilot/provision.sh`; the access policy must be a single-line JSON string), VPC options, encryption at rest, node-to-node encryption, HTTPS enforced, access policy for the client role, `AutoSoftwareUpdateEnabled=false`; then the T0 cluster settings (D-32, D-35), read back by G-14; or an external endpoint (another OS-OPT build) | CloudFormation |
| Conductor | run state machine (section 3), step guards, gates, resume after reboot, STOP file | client A |
| Driver | serial (with recorded warm-up executions), open-loop sweeps, dashboard users (all panels of a dashboard at once on a fixed 30 s schedule), an alert-rule scheduler (one evaluation per rule per period at a fixed phase), closed-loop heavy streams for TC-ISO-01; backends `ppl`, `opensearch-sql` (SigV4) and `clickhouse-http` (HTTPS, password); answer capture; per-request records; the open-loop scheduler never sleeps longer than 50 ms in one wait | both clients |
| Loaders | Parquet to `_bulk` NDJSON in bulks up to 10 MB, retry with backoff on 429/5xx and per-item 429 (pilot `os_load.py`); logs go to `obench-logs` and, as a second load with the suite Q field names, to `obench-qlogs`; Parquet file to `INSERT FORMAT Parquet` (pilot `ch-load.sh`); files sent in time order (D-42); post-load identity check in PPL `eval` + `stats` and ClickHouse SQL (no `_count` on OS-OPT); memory guard refuses batch and concurrency settings that would exhaust client memory | both clients |
| Answer checker | renders literals, runs TC-VAL-01, matches columns by name (PPL `stats` puts aggregates before group keys; nested PPL objects are flattened to dotted names), applies equivalence rules including the tie-aware `topn_ties`, `sorted_prefix` and `any_n` (predicate checks by `row_id` against ClickHouse), computes the exact references once per load on CH (`quantileExact`, `uniqExact`), checks the generator invariants (G-17), row counts against the 10,000-row cap and join right sides against `subsearch_maxout` (G-13) | client A |
| Telemetry | CH and clients: `hostmon` 1 s; CH `system.query_log`, `system.parts`, `system.metric_log`, `system.asynchronous_metrics`. OS-OPT: `_nodes/stats/os,jvm,thread_pool,fs,process,indices,breaker` poller at 1 s (30 of 30 samples succeeded in the pilot), CloudWatch `AWS/ES` pull per minute after each round: 116 per-node metrics (dimension `NodeId`) and the domain-level metrics (E8) | clients, CH hosts |
| Results archive | run directories synced to S3 after every step, `ARCHIVE-CHECK.json` before teardown | clients |
| Report builder | final report from archived raw data (HTML, self-contained, `:target` drill-in) | operator machine |
| Live page | `obench watch` syncs `runs/<id>/` with the operator's credentials and rebuilds a static page served from `file://` or 127.0.0.1 only; CloudWatch dashboard + alarms for at-a-glance status. Panels: run state and current step (section 3), gates passed/failed per unit, per-query progress of the serial test with live medians, the running sweep step (offered vs achieved rate, p99 against the target), node CPU/heap/IO of both systems, spend against the budget | operator machine |

## 2. Architecture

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
| qualifying | TC-ENV-01..04 (CH), TC-CAL-01 (both) pass |
| compat | G-01 versions, G-11 GA-only settings, G-14 OS-OPT T0 settings, G-15 template re-test, G-18 suite Q source, every catalog text parses on its engine (OS `_plugins/_ppl/_explain`, which returns the Calcite plan; CH `EXPLAIN`) |
| loading | dataset loaded into new index/table names for this round; counts equal manifest |
| validating | TC-VAL-01, G-03 identity check |
| measuring | the round's test cases in plan order; every step uploads its run directory |
| reporting / archived | report built; `ARCHIVE-CHECK.json` ok (sizes, SHA-256) |

Plans are YAML files (`plans/headline-T0.yaml`, `plans/T1.yaml`, `plans/smoke-S.yaml`) listing rounds, test cases and
parameters; the plan hash is part of `versions.lock.json`.

## 4. Target selection

| Target | Source | Command |
|---|---|---|
| ClickHouse release | GitHub Releases API for `ClickHouse/ClickHouse` (GitHub is allowed; no access to ClickHouse websites), filtered to `-stable` and `-lts` tags, newest first, with asset names and `.sha512` files | `obench targets ch` |
| OS-OPT engine version | `aws opensearch list-versions` and `list-instance-type-details` per version (the pilot found OR2 and OM2 from `medium` to `16xlarge` offered for `OpenSearch_3.7` in us-west-2), plus a dry-run `CreateDomain` validation for `OPTIMIZED` support in the region; a version newer than the lock is reported, and the plan moves to it only before the runs start (D-01) | `obench targets os` |
| External OS endpoint | operator supplies endpoint URL and IAM role (another OS-OPT build); the harness records `GET /` | `obench lock --os-endpoint ...` |

`obench lock` writes `versions.lock.json` (section 2 of the test plan). A run with a version other than the pinned
one is labelled with that version and never pooled with others, because results from different builds are not comparable.

## 5. Security

| Control | Rule |
|---|---|
| Exposure | nothing public: private subnets, no public IPs, no IGW/NAT during runs; OS-OPT domain in VPC only; CH listens on its private IP; security groups allow only client to SUT ports (443, 8443) and CH inter-node (9000/9440 for Distributed) |
| Auth | OS-OPT: IAM (SigV4) with a resource policy naming only the client role; CH: per-run random password in Secrets Manager, TLS with a per-run CA |
| Encryption | OS at rest + node-to-node + HTTPS enforced (TLS 1.2+); EBS encrypted; S3 SSE; TLS on CH |
| IAM | one role per job (clients, CH hosts, conductor, staging), least privilege, scoped to the run's resources and bucket prefixes |
| Operator access | SSM Session Manager only; no SSH keys on hosts |
| Data | generated data only (data-generation.md); no other data source is staged into a run account |
| Live view | built locally from S3 with the operator's credentials; nothing listens beyond 127.0.0.1 |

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
| `runs/<id>/<unit>/manifest.json` | unit, round, system, tier, test case, gates, host ids, timings of steps |
| `runs/<id>/<unit>/requests.parquet` | one row per request: query id, literal set, start/end ns, status, bytes, rows, errors; CH `query_id` for joining `system.query_log` diagnostics |
| `runs/<id>/<unit>/answers-*.json`, `validation.json` | answers and comparison per rule |
| `runs/<id>/<unit>/telemetry/*.parquet` | host and engine telemetry |
| `runs/<id>/report/` | built report and `summary.md` |

## 8. Testing the system

| Level | What |
|---|---|
| Unit | catalog rendering, equivalence rules (each rule against hand-made answers that must pass and must fail, including ties and `any_n` predicate failures), determinism of literal rotation, generator invariants I-1..I-6 on tier XS, cost calculator, gate evaluation, report build on synthetic data (the mockup generator doubles as a fixture) |
| Dry run | `obench run --dry-run` renders the full plan and every query text without AWS |
| Smoke | tier S on the smallest topology (3 x `or2.xlarge.search` and 3 x `r8g.xlarge`), all steps, 1 round |
| Full | the headline plan |

## 9. Managed OS-OPT vs a fully self-managed design

| Area | Both engines self-managed | Here |
|---|---|---|
| SUTs | both engines self-managed on identical EC2 hosts | CH self-managed on EC2; OS-OPT managed domain, addressed as an endpoint |
| Host pairs | 2 identical pairs, crossover | one SUT per system; clients swap between rounds |
| Host qualification and moves | both SUTs | CH hosts only; OS-OPT nodes are not visible (verified via `_nodes` facts only) |
| Cold protocol | `sutctl` restart + page-cache drop on both | reboot of every data node on both sides: OS-OPT `REBOOT_NODE` node by node on a separate cold-test domain with 1 replica (a second instance of the domain stack), CH EC2 reboot; gate G-16 first (D-19) |
| Latency source | client round trip, server time as a cross-check | client round trip only: OS-OPT responses carry no server timing (D-21) |
| Telemetry | host agents on every SUT | host agents on CH only; OS-OPT through `_nodes/stats` (1 s) and CloudWatch per-node metrics |
| Auth | engines unauthenticated | SigV4 (mandatory on OS-OPT) and password + TLS on CH, for symmetry (D-11) |
| Datasets | public suites + web-analytics | generated OTel logs and spans only |
| Report | final report pattern | same pattern, new sections for cost and price-performance |

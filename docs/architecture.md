# Architecture

Where everything runs, on what hardware, and how the parts talk to each other. The diagrams show the v1 deployment
(AWS CLI provisioning, D-44) that the campaign engine (D-53) builds. [design.md](design.md) describes the components,
and [test-plan.md](test-plan.md) section 3 gives the parity rules behind the hardware choices.

**Colour key**, used in every diagram:

| Colour | Meaning |
|---|---|
| Blue | Amazon OpenSearch Service with the Optimized engine (OS-OPT), a system under test |
| Yellow | ClickHouse (CH), a system under test |
| Green | Load clients: test runner, drivers, loaders and telemetry |
| Purple | Campaign controller: engine, publisher, truth check |
| Teal | Mission Control: the dashboard and run controls |
| Orange | S3 storage |
| Red | Credentials and keys |
| Grey | Operator and supporting AWS services |

Solid arrows carry requests or data. Dotted arrows are control, lookups and scheduled actions.

## 1. At a glance

| Item | Value |
|---|---|
| Region | `us-west-2` |
| Availability zone | One AZ for every host and domain of a stack, pinned by **AZ ID `usw2-az2`**. An AZ ID names the same physical zone in every account; AZ names (`us-west-2a` and so on) can map to different zones per account |
| Accounts | **Account A (home):** controller, Mission Control, data bucket A, test stacks. **Account B (capacity):** data bucket B, test stacks. The controller reaches B through a role that trusts only the controller role |
| One test stack | 1 OS-OPT domain (3 data nodes + 3 dedicated cluster managers), 3 CH nodes, 2 load clients, its own security groups, key pair, IAM roles and TTL schedules |
| OS-OPT | `OpenSearch_3.7`, engine mode `OPTIMIZED`, use case `OBSERVABILITY`. Service software pinned to `OpenSearch_3_7_R20261023-P2`, automatic software update off |
| CH | `v26.10.2.103-stable`, commit `c6428ebcc39fdff48bb0f50e128b2078701901d5`. Release assets staged in S3 and verified by SHA-512 |
| Host OS | Ubuntu Server 24.04 LTS, arm64 (Canonical's public AMI parameter) on CH nodes, clients and the controller |
| Processors | Graviton everywhere: Graviton4 on CH (`r8g`), Graviton3 on clients and controller (`c7g`). The OR2 processor class is assumed Graviton4, not documented (test-plan section 3.1) |
| Network | The account's default VPC subnet in the pinned AZ. Hosts have public IPs, but SSH (22) is open only to the operator's and the controller's /32 addresses. Every system port admits only the client security group |
| Pricing basis | On-demand list prices, single AZ (test-plan section 12) |

## 2. System overview

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 45, "rankSpacing": 70, "padding": 12}}}%%
flowchart TB
  subgraph OP["Operator workstation"]
    direction LR
    BR["<b>Web browser</b><br/>Mission Control dashboard"]
    CLI["<b>deploy/up.sh · down.sh</b><br/>AWS CLI v2 · python3 · ssh · git"]
  end

  subgraph REG["AWS region us-west-2 · every stack in AZ ID usw2-az2"]
    direction LR
    subgraph ACA["Account A · home"]
      direction TB
      subgraph CTLG["Campaign controller"]
        direction TB
        CTL["<b>obench controller</b><br/>c7g.large · 2 vCPU · 4 GiB<br/>Ubuntu 24.04 arm64 · Elastic IP"]
        ENG["<b>Campaign engine</b><br/>obench-campaign.service · systemd<br/>job state machines · ETAs · audit log"]
        PUB["<b>Publisher + truth check</b><br/>status JSON · engine vs dashboard"]
      end
      subgraph MCG["Mission Control hub · one CloudFormation stack per account (D-109)"]
        direction TB
        API["<b>API Gateway REST · regional</b><br/>resource policy: allowed source IPs<br/>throttled per stage"]
        AUTH["<b>Lambda authorizer</b><br/>HTTP Basic"]
        READ["<b>Lambda · read API</b><br/>serves app + published JSON"]
        IDX["<b>Lambda · campaign index</b><br/>merges every deployment's index file"]
        CMD["<b>Lambda · commands</b><br/>CSRF token · allowlisted actions<br/>off unless enabled"]
        MCB[("<b>S3 · Mission Control bucket</b><br/>app · data/ per campaign key · data/index/ · commands/")]
        SECM["<b>Secrets Manager</b><br/>dashboard password · CSRF key"]
      end
      DBA[("<b>S3 · data bucket A</b><br/>datasets/ · samples/ · artifacts/ · runs/")]
      STA["<b>Test stacks in account A</b><br/>one per job · section 3"]
    end
    subgraph ACB["Account B · capacity"]
      direction TB
      XR["<b>IAM role obench-&lt;campaign&gt;-xacct</b><br/>trusts only the controller role"]
      DBB[("<b>S3 · data bucket B</b><br/>datasets/ · samples/ · runs/")]
      STB["<b>Test stacks in account B</b><br/>one per job · section 3"]
    end
  end

  BR -- "HTTPS · Basic auth" --> API
  API --> AUTH
  AUTH -.-> SECM
  API --> READ
  API --> IDX
  API --> CMD
  READ --> MCB
  IDX --> MCB
  CMD -- "queue command" --> MCB
  CMD -.-> SECM
  CLI -- "SSH 22 · operator /32" --> CTL
  CLI -. "up.sh / down.sh create and remove" .-> CTLG
  CTL --- ENG
  ENG --- PUB
  PUB -- "publish every poll" --> MCB
  MCB -. "commands/ read by the engine" .-> ENG
  ENG -- "SSH 22 · deploy · poll · control" --> STA
  ENG -. "sts:AssumeRole" .-> XR
  XR -. "provision and tear down" .-> STB
  ENG -- "SSH 22 · deploy · poll · control" --> STB
  STA <-- "datasets in · results out" --> DBA
  STB <-- "datasets in · results out" --> DBB
  DBA -- "server-side copy · SHA-256 checked" --> DBB

  classDef op fill:#eef1f5,stroke:#5b6b7f,stroke-width:1.5px,color:#1b1f24
  classDef ctl fill:#ede7f6,stroke:#5e35b1,stroke-width:1.5px,color:#1b1f24
  classDef mc fill:#e0f2f1,stroke:#00796b,stroke-width:1.5px,color:#1b1f24
  classDef s3 fill:#fff3e0,stroke:#ef6c00,stroke-width:1.5px,color:#1b1f24
  classDef sec fill:#fdecea,stroke:#c62828,stroke-width:1.5px,color:#1b1f24
  classDef stack fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px,color:#1b1f24
  class BR,CLI op
  class CTL,ENG,PUB ctl
  class API,AUTH,READ,IDX,CMD mc
  class MCB,DBA,DBB s3
  class SECM,XR sec
  class STA,STB stack
  style OP fill:#f6f8fa,stroke:#5b6b7f
  style REG fill:#fbfcfd,stroke:#9aa5b1,stroke-dasharray:6 4
  style ACA fill:#ffffff,stroke:#7b8794,stroke-width:2px
  style ACB fill:#ffffff,stroke:#7b8794,stroke-width:2px
  style CTLG fill:#f7f4fc,stroke:#5e35b1
  style MCG fill:#f2faf9,stroke:#00796b
```

- **Operator:** one workstation with admin access to both accounts runs `deploy/up.sh`. It creates the controller,
  Mission Control and the data buckets, then starts the campaign. `deploy/down.sh` removes everything and verifies
  each account is empty.
- **Campaign engine:** runs every job from a campaign spec in the repository: deploy, dataset check, conductor, guards,
  archive, teardown (D-53). Its state is one JSON file, copied to S3, so a restarted engine continues where it left off.
- **Mission Control:** shows the published status and never reads the stacks itself. A dashboard action is queued as
  a command file in S3. The engine runs only actions from a fixed list, after checking each one against the job's
  current state, and logs every action.
- **Stack placement:** stacks go to whichever account has the free vCPU quota (D-52). Each account keeps its own copy
  of the datasets, so no stack reads data across accounts during a run.

## 3. One test stack

Every job that measures (a round, a tuning trial, a reproduction run) gets a stack of this shape, the `headline`
topology in `infra/deploy/topologies.yaml`. The two systems sit side by side in one AZ, with the same node count,
vCPU, memory and per-node gp3 volume.

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 35, "rankSpacing": 70, "padding": 12}}}%%
flowchart TB
  subgraph TOP["Around the stack"]
    direction LR
    CTLX["<b>Campaign controller</b><br/>account A · Elastic IP"]
    DB[("<b>S3 · data bucket</b><br/>datasets/v3/&lt;tier&gt;/42<br/>runs/&lt;stack&gt;/ · CH release assets")]
    SM["<b>Secrets Manager</b><br/>CH password · per-run CA"]
    SCH["<b>EventBridge Scheduler</b><br/>stop hosts at TTL<br/>delete domain at TTL + 12 h"]
    CW["<b>CloudWatch</b><br/>AWS/ES per-node metrics<br/>pulled after each round"]
  end

  subgraph AZ["AZ ID usw2-az2 · default VPC subnet · one stack"]
    direction TB

    subgraph CLIENTS["Load clients · SG cli"]
      direction LR
      CA["<b>cli-a · c7g.8xlarge</b><br/>32 vCPU · 64 GiB · Graviton3<br/>conductor · drivers · loaders<br/>host telemetry every 1 s<br/>gp3 root 400 GB · local dataset copy"]
      CB["<b>cli-b · c7g.8xlarge</b><br/>32 vCPU · 64 GiB · Graviton3<br/>drivers · loaders<br/>host telemetry every 1 s<br/>gp3 root 400 GB · local dataset copy"]
    end

    subgraph CHC["ClickHouse v26.10.2.103-stable · self-managed on EC2 · SG ch"]
      direction TB
      CHE["<b>HTTPS 8443 on every node</b><br/>TLS with the per-run CA · password<br/>the driver round-robins the 3 nodes<br/>nodes exchange data on native TCP 9000"]
      CH1["<b>ch-1 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 1 of 3 · 0 replicas<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
      CH2["<b>ch-2 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 2 of 3 · 0 replicas<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
      CH3["<b>ch-3 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 3 of 3 · 0 replicas<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
    end

    subgraph OSD["OpenSearch_3.7 · Optimized engine · managed domain · SG os"]
      direction TB
      VPCE["<b>Domain VPC endpoint · HTTPS 443</b><br/>TLS 1.2+ · SigV4 with the client IAM role<br/>the service balances across data nodes"]
      OD1["<b>data node 1</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
      OD2["<b>data node 2</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
      OD3["<b>data node 3</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 6,000 IOPS · 500 MiB/s"]
      MST["<b>3 × m7g.large.search</b><br/>dedicated cluster managers<br/>2 vCPU · 8 GiB each"]
      OSS[("<b>Service-managed S3</b><br/>durable copy of the<br/>Parquet + Lucene files")]
    end
  end

  CTLX -- "SSH 22 · controller /32" --> CA
  DB <-- "datasets in · run folders out" --> CA
  DB <--> CB
  SM -. "CH password" .-> CA
  CA == "queries · INSERT … FORMAT Parquet" ==> CHE
  CB ==> CHE
  CA == "PPL · _bulk · _nodes/stats" ==> VPCE
  CB ==> VPCE
  CHE --> CH1
  CHE --> CH2
  CHE --> CH3
  VPCE --> OD1
  VPCE --> OD2
  VPCE --> OD3
  OD2 -. "cluster state" .- MST
  OD3 -. "persisted" .- OSS

  classDef os fill:#e3f2fd,stroke:#1565c0,stroke-width:1.5px,color:#0d2a4a
  classDef ch fill:#fff8e1,stroke:#f9a825,stroke-width:2px,color:#3e2c00
  classDef cli fill:#e8f5e9,stroke:#2e7d32,stroke-width:1.5px,color:#123d17
  classDef ctl fill:#ede7f6,stroke:#5e35b1,stroke-width:1.5px,color:#1b1f24
  classDef s3 fill:#fff3e0,stroke:#ef6c00,stroke-width:1.5px,color:#1b1f24
  classDef sec fill:#fdecea,stroke:#c62828,stroke-width:1.5px,color:#1b1f24
  classDef aws fill:#eceff1,stroke:#546e7a,stroke-width:1.5px,color:#1b1f24
  classDef entry fill:#ffffff,stroke-width:2px,stroke-dasharray:4 3
  class VPCE,OD1,OD2,OD3,MST os
  class OSS,DB s3
  class CHE,CH1,CH2,CH3 ch
  class CHE,VPCE entry
  class CA,CB cli
  class CTLX ctl
  class SM sec
  class SCH,CW aws
  style TOP fill:#f6f8fa,stroke:#9aa5b1
  style AZ fill:#fbfcfd,stroke:#7b8794,stroke-width:2px,stroke-dasharray:6 4
  style CLIENTS fill:#f3faf3,stroke:#2e7d32
  style CHC fill:#fffcf0,stroke:#f9a825,stroke-width:2px
  style OSD fill:#f2f8fd,stroke:#1565c0,stroke-width:2px
```

### 3.1 Hosts and nodes

| Role | Count | Type | vCPU · memory | Storage | Software |
|---|---|---|---|---|---|
| OS-OPT data node | 3 | `or2.4xlarge.search` | 16 · 128 GiB | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s each; durable copy in service-managed S3 | `OpenSearch_3.7`, Optimized engine, use case Observability |
| OS-OPT cluster manager | 3 | `m7g.large.search` | 2 · 8 GiB | none | managed |
| CH node | 3 | `r8g.4xlarge` (Graviton4) | 16 · 128 GiB | data gp3 1,000 GB, 6,000 IOPS, 500 MiB/s; root gp3 30 GB | Ubuntu 24.04 arm64; `clickhouse-server` v26.10.2.103-stable under systemd |
| Load client | 2 | `c7g.8xlarge` (Graviton3) | 32 · 64 GiB | root gp3 400 GB, holding the local dataset copy | Ubuntu 24.04 arm64; Python 3 harness (`obench`) |
| Campaign controller | 1 per campaign | `c7g.large` (Graviton3) | 2 · 4 GiB | root gp3 | Ubuntu 24.04 arm64; engine, publisher, truth check under systemd |

vCPU and memory are the AWS-published values for each type. Each run records the values the hosts actually report
(TC-ENV-01, `_nodes/os`).

### 3.2 System layout

| | OS-OPT | CH |
|---|---|---|
| Cluster | 1 domain, zone awareness off, VPC access, 3 data nodes + 3 dedicated cluster managers | 3 nodes, no Keeper, no replication; DDL run on every node (no `ON CLUSTER`) |
| Data layout | `obench-logs-<load>` and `obench-spans-<load>` on the reference definitions' index bodies (D-130, D-131); 6 primary shards, 0 replicas | two schemas: the exporter's `otel_logs`, `otel_spans` in `obench_<load>` and ClickStack's `otel_logs`, `otel_traces` in `obench_<load>_cs` (D-133, D-134): `Distributed` tables over `*_local` MergeTree tables, sharding key `if(TraceId = '', rand(), cityHash64(TraceId))` (D-135) |
| Entry point | domain VPC endpoint; the service balances across data nodes | the driver round-robins the 3 nodes |
| Durability | Parquet and Lucene files persisted to service-managed S3; local EBS holds the working copy | single copy on the node's gp3 volume (D-06) |
| Auth | IAM (SigV4); the access policy names only the clients' role | per-run random password from Secrets Manager |
| Encryption | at rest, node-to-node, HTTPS enforced with `Policy-Min-TLS-1-2-PFS-2023-10` | EBS encryption; TLS on 8443 with a per-run CA |
| Version freeze | automatic software update off; gate G-01 checks the service software version and update status before every unit (D-02) | pinned release tag and commit; G-01 checks `version()` |

### 3.3 Network rules

| Security group | Port | From | Purpose |
|---|---|---|---|
| `cli` (load clients) | 22 | operator and controller /32 addresses | SSH: deploy, run control, status reads |
| `cli` | 5201 | `cli` | iperf3 between clients |
| `ch` (CH nodes) | 22 | operator and controller /32 addresses | SSH: bootstrap checks, host audit |
| `ch` | 8443 | `cli` | HTTPS queries and inserts |
| `ch` | 5201 | `cli` | iperf3 network baseline (TC-ENV-03) |
| `ch` | 9000 | `ch` | native protocol between CH nodes for `Distributed` queries and inserts |
| `os` (domain ENIs) | 443 | `cli` | HTTPS PPL, `_bulk`, `_nodes/stats` |

Nothing else is reachable. The domain has no public endpoint. No cluster placement group is used, because the managed
domain's placement cannot be controlled either (D-09).

### 3.4 Who drives what

- **cli-a** runs the **conductor**, the process that executes a plan unit by unit, with gates before and after each
  phase (test-plan section 9).
- **One client per system:** each system is driven from its own client, and the two swap every round (D-10, D-45).
  The conductor runs the other client's units on that host over SSH.
- **Loads (TC-ING-01)** use both clients for one system at a time, so the two systems never share load capacity.
- **Telemetry:**
  - host metrics every second on the CH nodes and clients;
  - `system.*` tables on CH;
  - an `_nodes/stats` poller every second on OS-OPT;
  - CloudWatch `AWS/ES` per-node metrics, pulled after each round.
- **TTL guards:** EventBridge Scheduler stops the hosts at the stack's TTL and deletes the domain 12 h later, so a
  stack nobody tears down still stops costing money.

## 4. Data path

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 35, "rankSpacing": 55, "padding": 12}}}%%
flowchart TB
  subgraph GENG["1 · Generate, once per tier"]
    direction LR
    SEED["<b>Scrubbed seed tables</b><br/>generator/seed/v3, in the repository<br/>from the OpenTelemetry Demo capture"]
    GEN["<b>obgen 0.3.0</b><br/>temporary builder host<br/>deterministic, seed 42"]
    CHK["<b>obgen check</b><br/>invariants · identity checks<br/>row counts"]
  end

  subgraph STORE["2 · Store, in both accounts"]
    direction LR
    PQA[("<b>Data bucket A</b><br/>datasets/v3/&lt;tier&gt;/42<br/>Parquet · manifest · _VERIFIED · _READY")]
    PQB[("<b>Data bucket B</b><br/>the same objects")]
    PBB[("<b>Pre-built OS-OPT bodies</b><br/>datasets/v3/M/42/os-bulk<br/>tier M only · D-61")]
  end

  subgraph LOADG["3 · Load, every round"]
    direction LR
    LOC["<b>Client local disk</b><br/>SHA-256 of every file checked"]
    OSI["<b>OS-OPT indices</b><br/>obench-logs · obench-spans"]
    CHT["<b>CH tables</b><br/>exporter: otel_logs · otel_spans<br/>ClickStack: otel_logs · otel_traces"]
  end

  subgraph MEAS["4 · Measure and keep"]
    direction LR
    UNITS["<b>Test units</b><br/>gates before and after each phase"]
    ARC[("<b>runs/&lt;stack&gt;/</b><br/>raw results · telemetry · versions.lock.json<br/>synced after every step")]
    REP["<b>Report</b><br/>built from the archive only"]
  end

  SEED --> GEN --> CHK --> PQA
  PQA -- "server-side copy" --> PQB
  PQA -- "built once" --> PBB
  PQA -- "fetch" --> LOC
  PQB -- "fetch" --> LOC
  LOC == "_bulk NDJSON ≤ 10 MB · HTTPS 443" ==> OSI
  PBB == "pre-built path · streamed from S3" ==> OSI
  LOC == "INSERT … FORMAT Parquet · HTTPS 8443" ==> CHT
  OSI --> UNITS
  CHT --> UNITS
  UNITS --> ARC --> REP

  classDef gen fill:#eef1f5,stroke:#5b6b7f,stroke-width:1.5px,color:#1b1f24
  classDef s3 fill:#fff3e0,stroke:#ef6c00,stroke-width:1.5px,color:#1b1f24
  classDef cli fill:#e8f5e9,stroke:#2e7d32,stroke-width:1.5px,color:#123d17
  classDef os fill:#e3f2fd,stroke:#1565c0,stroke-width:1.5px,color:#0d2a4a
  classDef ch fill:#fff8e1,stroke:#f9a825,stroke-width:2px,color:#3e2c00
  class SEED,GEN,CHK gen
  class PQA,PBB,PQB,ARC s3
  class LOC,UNITS,REP cli
  class OSI os
  class CHT ch
  style GENG fill:#f6f8fa,stroke:#9aa5b1
  style STORE fill:#fffaf3,stroke:#ef6c00
  style LOADG fill:#f6f8fa,stroke:#9aa5b1
  style MEAS fill:#f3faf3,stroke:#2e7d32
```

- **Same input on both systems:** both load the same Parquet files. OS-OPT receives them as `_bulk` NDJSON, CH reads
  Parquet natively (D-17). For tier M, OS-OPT can load bodies encoded once in advance, so JSON encoding on the clients
  is not part of the measured load (D-61, D-70).
- **No data from outside:** every row is generated (data-generation.md). The scrubbed seed tables in the repository
  rebuild every tier byte for byte, and the checksums in `samples/` confirm the result.
- **When a stack may load:** only after the tier's manifest matches its pin and `_READY` is present in that
  account's bucket.

## 5. Run control and status

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "actorBkg": "#ede7f6", "actorBorder": "#5e35b1", "actorTextColor": "#1b1f24", "signalColor": "#5b6b7f", "signalTextColor": "#1b1f24", "noteBkgColor": "#fff8e1", "noteBorderColor": "#f9a825", "activationBkgColor": "#e8f5e9", "activationBorderColor": "#2e7d32", "loopTextColor": "#1b1f24", "labelBoxBkgColor": "#eef1f5", "labelBoxBorderColor": "#5b6b7f"}, "sequence": {"mirrorActors": false, "showSequenceNumbers": true, "actorMargin": 40}}}%%
sequenceDiagram
  autonumber
  actor U as Operator
  participant MC as Mission Control<br/>API Gateway + Lambda
  participant MB as S3 Mission<br/>Control bucket
  participant E as Campaign engine<br/>controller
  participant A as cli-a<br/>conductor
  participant SUT as OS-OPT and CH
  participant DB as S3 data bucket

  U->>MC: open dashboard (allowed IP, Basic auth)
  MC->>MB: read published JSON
  MC-->>U: campaign, jobs, units, ETAs, reports

  opt run control, when enabled
    U->>MC: action with CSRF token, after confirming
    MC->>MB: queue commands/<key>/<command> (key = <deployment>-<campaign>)
    E->>MB: read new commands
    Note right of E: allowlist and state check,<br/>then apply and write the audit log
  end

  E->>A: SSH: install code tree, check dataset, start conductor
  activate A
  A->>DB: fetch tier files, SHA-256 checked
  A->>SUT: load, then run units with gates
  A->>DB: sync the run folder after every step
  deactivate A

  loop every poll
    E->>A: SSH: read run state and live progress
    Note right of E: job phase, ETA, campaign status
    E->>MB: publisher writes status JSON
    Note right of E: truth check: published status<br/>against the engine state
  end
  Note over E,MB: A mismatch, a failed report, a stale status or<br/>a job with no unit data raises an alert
```

- **One dashboard for every deployment.** Each controller's publisher writes its campaigns under their keys
  `<deployment>-<campaign>` and its own index file; the index function merges the files, so past runs (their
  deployment torn down, documents frozen) and current runs are picked in the same app.
- **The dashboard never talks to a stack.** It reads only what the publisher wrote to its bucket. Each panel shows the
  time its data is from, and anything older than two polls is marked stale.
- **Access:**
  - the API's resource policy admits only listed source addresses;
  - every request needs the dashboard password;
  - run controls are off unless the stack is deployed with them turned on, and refused for a campaign whose engine
    does not read its `commands/<key>/` prefix or that ended;
  - the commands function can write only under `commands/`, and the engine accepts only actions from its fixed
    list.
- **Without the dashboard:** the same page opens over an SSH tunnel to the controller.

## 6. Smaller topologies

`infra/deploy/topologies.yaml` also defines smaller stacks of the same shape for checks before a scored run.

| Topology | OS-OPT data nodes | Cluster managers | CH nodes | Clients | gp3 per node | Used for |
|---|---|---|---|---|---|---|
| `headline` | 3 × `or2.4xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.4xlarge` | 2 × `c7g.8xlarge` | 1,000 GB · 6,000 IOPS · 500 MiB/s | scored rounds, tuning, reproduction |
| `smoke` | 3 × `or2.xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.xlarge` | 2 × `c7g.2xlarge` | 100 GB · 3,000 IOPS · 125 MiB/s | quick mode on fresh stacks, tier S smoke |
| `exp` | 3 × `or2.xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.large` | 1 × `c7g.4xlarge` | 100 GB · 3,000 IOPS · 125 MiB/s | load experiments on tier S |
| `dev` | 3 × `or2.large.search`, 1 replica | none | 3 × `r8g.large` | 1 × `c7g.2xlarge` | 60 GB · 3,000 IOPS · 125 MiB/s | end-to-end and reboot-cycle checks |

Results from the smaller topologies are functional checks only. They are never compared with the `headline` results.

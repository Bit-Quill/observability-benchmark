# Architecture

Where everything runs, on what hardware, and how the parts talk to each other. The facts below are those of the
published campaigns (`campaigns/p1-os39-np2.yaml`, `campaigns/p1-os39-np2-w2.yaml`, topology `headline-v2-euw1`).
[design.md](design.md) describes the components; the [test plan](test-plan.md#3-hardware-parity-and-topology) gives
the parity rules behind the hardware. Labels are defined in the [glossary](glossary.md).

Colours in every diagram: blue OS-OPT, yellow ClickHouse (CH), green load clients, purple campaign controller, teal
Mission Control, orange S3, red credentials, grey operator and other AWS services. Solid arrows carry requests or
data; dotted arrows are control, lookups and scheduled actions.

## 1. At a glance

| Item | Value |
|---|---|
| Region | `eu-west-1` |
| Availability zone | one AZ for every host and domain of a stack, pinned by AZ ID (`euw1-az2`). An AZ ID names the same physical zone in every account; AZ names can map to different zones per account |
| Accounts | the home account holds the controller, Mission Control, a data bucket and test stacks. A second account can add capacity (`deploy/account-add.sh`): its own data bucket and stacks, reached through a role that trusts only the controller role |
| One test stack | 1 OS-OPT domain (3 data nodes, 3 dedicated cluster manager nodes), 3 CH nodes, 2 load clients, and its own security groups, key pair, IAM roles and TTL schedules |
| OS-OPT | `OpenSearch_3.9`, engine mode `OPTIMIZED`, use case `OBSERVABILITY`, service software `OpenSearch_3_9_R20261119-P2`, automatic software update off |
| CH | `v26.10.5.57-stable`, the official arm64 release assets, checked by SHA-512 |
| Host OS | Ubuntu Server 24.04 LTS, arm64, on CH nodes, clients and the controller |
| Processors | Graviton: Graviton4 on CH (`r8g`), Graviton3 on clients and controller (`c7g`) |
| Network | the account's default VPC subnet in the pinned AZ. Hosts have public IP addresses, but SSH (22) is open only to the operator's and the controller's /32 addresses. Every system port admits only the client security group |
| Pricing basis | on-demand list prices, single AZ ([test plan](test-plan.md#12-cost-model) section 12) |

## 2. System overview

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 45, "rankSpacing": 70, "padding": 12}}}%%
flowchart TB
  subgraph OP["Operator workstation"]
    direction LR
    BR["<b>Web browser</b><br/>Mission Control dashboard"]
    CLI["<b>deploy/up.sh · down.sh</b><br/>AWS CLI v2 · python3 · ssh · git"]
  end

  subgraph REG["AWS region eu-west-1 · every stack in AZ ID euw1-az2"]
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
    subgraph ACB["Account B · optional capacity"]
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

- **Operator:** a workstation with administrator access runs `deploy/up.sh`, which creates the controller, Mission
  Control and the data bucket, and then starts the campaign engine. `deploy/down.sh` removes everything and verifies
  that each account is empty.
- **Campaign engine:** runs every job of a campaign spec: deploy, dataset check, conductor, guards, archive. Its state
  is one JSON file, copied to S3, so a restarted engine continues where it stopped.
- **Mission Control:** shows the published status and never reads the stacks itself. A dashboard action is queued as
  a command file in S3. The engine runs only actions from a fixed list, after checking each one against the job's
  state, and logs every action.
- **Stack placement:** a stack goes to an account with free vCPU quota. Each account keeps its own copy of the
  datasets, so no stack reads data across accounts.

## 3. One test stack

Every job that measures gets a stack of this shape. The two systems sit side by side in one AZ, with the same node
count, vCPU, memory and per-node gp3 volume.

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 35, "rankSpacing": 70, "padding": 12}}}%%
flowchart TB
  subgraph TOP["Around the stack"]
    direction LR
    CTLX["<b>Campaign controller</b><br/>account A · Elastic IP"]
    DB[("<b>S3 · data bucket</b><br/>datasets/v5/&lt;tier&gt;/42<br/>runs/&lt;stack&gt;/ · CH release assets")]
    SM["<b>Secrets Manager</b><br/>CH password · per-run CA"]
    SCH["<b>EventBridge Scheduler</b><br/>stop hosts at TTL<br/>delete domain at TTL + 12 h"]
    CW["<b>CloudWatch</b><br/>AWS/ES per-node metrics<br/>pulled after each round"]
  end

  subgraph AZ["AZ ID euw1-az2 · default VPC subnet · one stack"]
    direction TB

    subgraph CLIENTS["Load clients · SG client"]
      direction LR
      CA["<b>cli-a · c7g.8xlarge</b><br/>32 vCPU · 64 GiB · Graviton3<br/>conductor · drivers · loaders<br/>host telemetry every 1 s<br/>gp3 root 400 GB · local dataset copy"]
      CB["<b>cli-b · c7g.8xlarge</b><br/>32 vCPU · 64 GiB · Graviton3<br/>drivers · loaders<br/>host telemetry every 1 s<br/>gp3 root 400 GB · local dataset copy"]
    end

    subgraph CHC["ClickHouse v26.10.5.57-stable · self-managed on EC2 · SG ch"]
      direction TB
      CHE["<b>HTTPS 8443 on every node</b><br/>TLS with the per-run CA · password<br/>the driver round-robins the 3 nodes<br/>nodes exchange data on native TCP 9000"]
      CH1["<b>ch-1 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 1 of 3 · 0 replicas<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
      CH2["<b>ch-2 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 2 of 3 · 0 replicas<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
      CH3["<b>ch-3 · r8g.4xlarge</b><br/>16 vCPU · 128 GiB · Graviton4<br/>shard 3 of 3 · 0 replicas<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
    end

    subgraph OSD["OpenSearch_3.9 · Optimized engine · managed domain · SG domain"]
      direction TB
      VPCE["<b>Domain VPC endpoint · HTTPS 443</b><br/>TLS 1.2+ · SigV4 with the client IAM role<br/>the service balances across data nodes"]
      OD1["<b>data node 1</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
      OD2["<b>data node 2</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
      OD3["<b>data node 3</b><br/>or2.4xlarge.search<br/>16 vCPU · 128 GiB<br/>gp3 1,000 GB · 9,000 IOPS · 1,000 MiB/s"]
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

| Role | Count | Type | vCPU, memory | Storage | Software |
|---|---|---|---|---|---|
| OS-OPT data node | 3 | `or2.4xlarge.search` | 16, 128 GiB | gp3 1,000 GB, 9,000 IOPS, 1,000 MiB/s each; a durable copy in service-managed S3 | `OpenSearch_3.9`, Optimized engine |
| OS-OPT cluster manager | 3 | `m7g.large.search` | 2, 8 GiB | none | managed |
| CH node | 3 | `r8g.4xlarge` | 16, 128 GiB | data gp3 1,000 GB, 9,000 IOPS, 1,000 MiB/s; root gp3 30 GB | `clickhouse-server` under systemd |
| Load client | 2 | `c7g.8xlarge` | 32, 64 GiB | root gp3 400 GB, holding the local dataset copy | the `obench` harness (Python 3) |
| Campaign controller | 1 | `c7g.large` (default of `deploy/up.sh`) | 2, 4 GiB | root gp3 | engine, publisher and truth check under systemd |

vCPU and memory are the AWS-published values. Each run records what the hosts report (TC-ENV-01, `_nodes/os`).

### 3.2 System layout

| | OS-OPT | CH |
|---|---|---|
| Cluster | 1 domain, zone awareness off, VPC access | 3 nodes, no Keeper, no replication; DDL run on every node (no `ON CLUSTER`) |
| W1 data | `obench-logs-r1` and `obench-spans-i1`, 6 primary shards, 0 replicas ([test plan](test-plan.md#32-topology) section 3.2) | ClickStack's `otel_logs` and `otel_traces` in `obench_<load>_cs`: `Distributed` tables over `*_local` MergeTree tables |
| Entry point | the domain's VPC endpoint; the service balances across data nodes | the driver sends to the 3 nodes in turn |
| Durability | Parquet and Lucene files persisted to service-managed S3; EBS holds the working copy | one copy on each node's gp3 volume |
| Auth | IAM (SigV4); the access policy names only the clients' role | a random password per run, in Secrets Manager |
| Encryption | at rest, node-to-node, HTTPS enforced with `Policy-Min-TLS-1-2-PFS-2023-10` | EBS encryption; TLS on 8443 with a CA made for the run |
| Version freeze | automatic software update off; G-01 checks the service software and update status before every unit | pinned release tag; G-01 checks `version()` |

### 3.3 Network rules

| Security group | Port | From | Purpose |
|---|---|---|---|
| `client` | 22 | operator and controller /32 addresses, `client` | SSH: deploy, run control, units on the other client |
| `client` | 5201 | `client` | iperf3 between clients |
| `ch` | 22 | operator and controller /32 addresses, `client` | SSH: bootstrap checks, host audit |
| `ch` | 8443 | `client` | HTTPS queries and inserts |
| `ch` | 5201 | `client` | iperf3 network baseline (TC-ENV-03) |
| `ch` | 9000 | `ch` | native protocol between CH nodes for `Distributed` queries and inserts |
| `domain` | 443 | `client` | HTTPS PPL, `_bulk`, `_nodes/stats` |

Nothing else is reachable. The domain has no public endpoint. No cluster placement group is used, because the managed
domain's placement cannot be controlled either.

### 3.4 Who drives what

- **cli-a** runs the conductor, which executes a plan unit by unit, with gates before and after each unit.
- **One client per system:** each system is driven from its own client, and the two swap every round. The conductor
  runs the other client's units on that host over SSH.
- **Loads (TC-ING-01)** use both clients for one system at a time, so the two systems never share load capacity.
- **Telemetry:** host metrics every second on the CH nodes and clients; `system.*` tables on CH; an `_nodes/stats`
  poller every second on OS-OPT; CloudWatch `AWS/ES` per-node metrics, read after each round.
- **TTL guards:** EventBridge Scheduler stops the hosts at the stack's TTL and deletes the domain 12 hours later, so a
  stack nobody tears down stops costing money. Kept stacks have their TTL moved forward (`obench extend`).

## 4. Data path

```mermaid
%%{init: {"theme": "base", "themeVariables": {"fontSize": "15px", "fontFamily": "Inter, Segoe UI, Helvetica, Arial, sans-serif", "lineColor": "#5b6b7f", "primaryTextColor": "#1b1f24", "clusterBkg": "#fbfcfd", "clusterBorder": "#9aa5b1", "edgeLabelBackground": "#ffffff"}, "flowchart": {"curve": "basis", "nodeSpacing": 35, "rankSpacing": 55, "padding": 12}}}%%
flowchart TB
  subgraph GENG["1 · Generate, once per tier"]
    direction LR
    SEED["<b>Scrubbed seed tables</b><br/>generator/seed/v4, in the repository<br/>from the OpenTelemetry Demo capture"]
    GEN["<b>obgen 0.3.0</b><br/>temporary builder host<br/>deterministic, seed 42"]
    CHK["<b>obgen check</b><br/>invariants · identity checks<br/>row counts"]
  end

  subgraph STORE["2 · Store, in both accounts"]
    direction LR
    PQA[("<b>Data bucket A</b><br/>datasets/v5/&lt;tier&gt;/42<br/>Parquet · manifest · _VERIFIED · _READY")]
    PQB[("<b>Data bucket B</b><br/>the same objects")]
    PBB[("<b>Pre-built OS-OPT bodies</b><br/>datasets/v5/M/42/os-bulk-d273<br/>tier M only")]
  end

  subgraph LOADG["3 · Load, every round"]
    direction LR
    LOC["<b>Client local disk</b><br/>SHA-256 of every file checked"]
    OSI["<b>OS-OPT indices</b><br/>obench-logs-r1 · obench-spans-i1"]
    CHT["<b>CH tables</b><br/>ClickStack: otel_logs · otel_traces"]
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

- **Same input on both systems:** both load the same Parquet files. OS-OPT receives them as `_bulk` NDJSON; CH reads
  Parquet natively. For tier M, OS-OPT can load bodies encoded once in advance, so JSON encoding on the clients is not
  part of the measured load.
- **No outside data:** every row is generated ([data-generation.md](data-generation.md)). The seed tables in the
  repository rebuild every tier byte for byte, and the manifests in `samples/` confirm the result.
- **When a stack may load:** only after the tier's manifest matches its pin and `_READY` is present in that account's
  bucket.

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

- **One dashboard for every deployment.** Each controller's publisher writes its campaigns under the key
  `<deployment>-<campaign>` and its own index file. The index function merges the index files, so past runs and
  current runs are picked in the same app.
- **The dashboard never talks to a stack.** It reads only what the publisher wrote to its bucket. Each panel shows the
  time of its data, and data older than two polls is marked stale.
- **Access:** the API's resource policy admits only listed source addresses; every request needs the dashboard
  password; run controls are off unless the stack is deployed with them on; the commands function can write only
  under `commands/`, and the engine accepts only actions from its fixed list.
- **Without the dashboard:** the same app opens over an SSH tunnel to the controller.

## 6. Other topologies

`infra/deploy/topologies.yaml` defines every deployable topology:

| Topology | OS-OPT data nodes | Cluster managers | CH nodes | Clients | gp3 per node | Used for |
|---|---|---|---|---|---|---|
| `headline-v2-euw1` | 3 × `or2.4xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.4xlarge` | 2 × `c7g.8xlarge` | 1,000 GB, 9,000 IOPS, 1,000 MiB/s | the published runs (eu-west-1 prices) |
| `headline-v2` | the same | the same | the same | the same | the same | the same shape at us-west-2 prices |
| `headline-v2-extos` | an external domain the run does not create or change | declared | 3 × `r8g.4xlarge` | 2 × `c7g.8xlarge` | 1,000 GB, 9,000 IOPS, 1,000 MiB/s | runs against an OS-OPT domain someone else owns |
| `headline` | 3 × `or2.4xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.4xlarge` | 2 × `c7g.8xlarge` | 1,000 GB, 6,000 IOPS, 500 MiB/s | the same types with less gp3 throughput |
| `smoke` | 3 × `or2.xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.xlarge` | 2 × `c7g.2xlarge` | 100 GB, 3,000 IOPS, 125 MiB/s | quick mode and smoke checks |
| `exp` | 3 × `or2.xlarge.search` | 3 × `m7g.large.search` | 3 × `r8g.large` | 1 × `c7g.4xlarge` | 100 GB, 3,000 IOPS, 125 MiB/s | load experiments on tier S |
| `dev` | 3 × `or2.large.search`, 1 replica | none | 3 × `r8g.large` | 1 × `c7g.2xlarge` | 60 GB, 3,000 IOPS, 125 MiB/s | end-to-end and reboot checks |

Results from the smaller topologies are functional checks only and are never compared with published results.

# Operations: deploy, run, rerun, read results

How to set up an environment, run campaigns and single tests, rerun what failed, read the results and tear
everything down. It assumes a clean clone of this repository and an AWS account; [design.md](design.md) describes how
the system is built and [architecture.md](architecture.md) where each part runs. Every command below that needs no
AWS write can be tried first: `--help` on every script, `obench plan`, `obench run --dry-run` and `obench run --env
fake` (section 8).

## 1. Where things run

| Place | What lives there | How you reach it |
|---|---|---|
| Operator workstation | the clone, `deploy/*.sh`, the state directory `~/.obench/<campaign-id>/` (`bindings.yaml`, `keys/obench-<campaign-id>-ctl.pem`, `known_hosts`, the venv, `verify-empty*.json`) | - |
| Controller (one small EC2 host, `c7g.large`, 60 GB root) | the campaign engine (`obench-campaign.service`), the Mission Control publisher, truth timer and tunnel server; `/opt/obench-campaign/` = code `src/`, venv `venv/`, `bindings.yaml`, engine state `state/campaign-state.json`, status `www/campaign-status.json`, operator signals `signals/`, command inbox `inbox/`, audit log `state/audit.jsonl`, per stack `stacks/<stack-run>/{env.json,known_hosts,run-<job>.sh,record-*.json}`, stack keys `keys/obench-<stack-run>.pem`, logs `logs/` | `ssh -i ~/.obench/<id>/keys/obench-<id>-ctl.pem -o UserKnownHostsFile=~/.obench/<id>/known_hosts ubuntu@<controller address>` (`up` prints the address) |
| Client A of a stack (drives OS-OPT, runs the conductor) | code `~/obench/` (venv `/opt/obench/venv`), run env `~/run/env-run.json`, dataset `/opt/obench/data/<tier>/`, run folders `~/runs/<conductor-run>/`, conductor log `~/runs/<conductor-run>.log`, exit marker `~/runs/<conductor-run>.done`, engine scripts `~/camp/` | from the controller: `ssh -F /dev/null -i /opt/obench-campaign/keys/obench-<stack-run>.pem -o UserKnownHostsFile=/opt/obench-campaign/stacks/<stack-run>/known_hosts ubuntu@<clients[0].public_ip of stacks/<stack-run>/env.json>` |
| Client B, ClickHouse hosts, OS-OPT domain | the other client (same paths), the 3 ClickHouse nodes, the managed domain | from client A (the intra-run key `/opt/obench/keys/intra`); the domain only by signed HTTPS from the clients |
| Data bucket (one per account) | `datasets/v3/<tier>/<seed>/` copied by `up`, run archives `runs/<stack-run>/conductor/<conductor-run>/`, the central campaign mirror `runs/<campaign-id>/<stack-run>/` (home account) | `aws s3 ls --profile P s3://<data bucket>/runs/` |

The engine's preparation of a stack runs `obench.prepare` on client A: it fetches each dataset into
`/opt/obench/data/<tier>/` (every file SHA-256 checked against its manifest, every file the manifest does not list
removed), downloads the dataset's `pools.json` from the dataset's own prefix over any local copy and fails when its
`_meta` tier, seed or row counts differ from the manifest's, and then copies `/opt/obench/data/` to client B with
`rsync --delete` (D-165).

A stack is one deployed test environment (`obench deploy`, [architecture.md](architecture.md) section 3); its id is
the stack run id. A conductor run (`obench run`) is one execution of a plan on a stack; the campaign engine names
it `<stack-run>-<job>-a<attempt>`, and a post-plan of that run `<run>-tp`, `<run>-tp2`, ... .

## 2. Prerequisites

- AWS CLI v2, python3 3.9+ (3.11+ for the test suites), git, ssh and curl on the workstation. `up` installs its own
  Python packages (boto3, PyYAML) into a venv in the state directory.
- An administrator profile for the home account in us-west-2, and one for each extra account.
- On-demand standard vCPU quota (`L-1216C47A`). The preflight needs `per stack x stacks + 8` vCPU free: per stack the
  ClickHouse nodes and the load clients of the spec's topology (smoke 28: 3 x `r8g.xlarge` + 2 x `c7g.2xlarge`;
  headline 112: 3 x `r8g.4xlarge` + 2 x `c7g.8xlarge`; OpenSearch domains do not count against this quota), the stacks
  that can be up at the same time, and 8 for the controller (2), the temporary dashboard build host (4) and 2 spare. A
  job deploys its stack only after the jobs in its `needs` are done, so stacks is the largest set of jobs none of which
  needs another (full-s-v1: 3 of its 4 stacks, since the reproduction round needs round 1); the engine queues a job
  that does not fit the free capacity. Free is the quota minus the vCPU of every pending or running instance in the
  account and region, unrelated instances included. smoke-v1 therefore needs 36 free and full-s-v1 92. The preflight
  logs this breakdown and refuses to start when it does not fit;
  `--keep-free-vcpu N` also keeps N vCPU free for other work. In a new account, check the quota first
  (`aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A`) and request an increase
  (`aws service-quotas request-service-quota-increase ... --desired-value <n>`) before `up`: the default is often 32
  or less, and a request can close before the new value is in effect.
- EC2-VPC Elastic IP quota (`L-0263D0A3`, per region). `up` allocates the controller's address and, when it builds
  the dashboard (`--mc own`, or a hub that does not exist yet, without `--app`), one for the temporary build host at
  the same time. The preflight counts these against the quota minus every address allocated in the region (an address
  of this deployment from an earlier `up` is reused) and refuses to start when they do not fit. The default quota is 5.
- A default subnet in the spec's AZ ID (`usw2-az2`; the AZ ID, not the AZ name, fixes the physical zone across
  accounts).
- The datasets the spec names, under their spec paths (`datasets/v3/<tier>/<seed>/` with `manifest.json`) in a
  bucket you can read: either copied from an existing data bucket or built from the committed seed (section 7).
- Your SSH source address as a /32 (`--ssh-cidr`) and the browser address(es) for the dashboard (`--allow-cidr`,
  IPv4 /24 to /32).
- The OpenSearch service-linked role (`AWSServiceRoleForAmazonOpenSearchService`). A fresh account has none, and its
  first `create-domain` with VPC options fails until it exists. `obench.env deploy` creates it before the domain
  (idempotent; the controller's role may create only this service-linked role). Where an account policy denies that,
  create it once: `aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com`.

## 3. Deploy and tear down

```bash
./deploy/up.sh --profile P --campaign-id <id> --spec campaigns/<spec>.yaml --ssh-cidr <your /32> \
    --dataset-root s3://<bucket>/ [--allow-cidr <browser /32>] [--controls true] [--no-start] [--ttl <UTC time>]
./deploy/account-add.sh --profile P --campaign-id <id> --account-profile b=<profile of the extra account>
./deploy/down.sh --profile P --campaign-id <id> [--account-profile b=<profile>]
./deploy/start.sh --profile P --campaign-id <id> [--stacks <run id>,<run id> | --stacks all]
./deploy/campaign-add.sh --profile P --campaign-id <id> --spec campaigns/<spec>.yaml --stack <name>=<run id> ... \
    [--new-stack <name> ...]
```

`deploy/up.sh --help` lists every option with its default. `up` runs 7 steps and logs each as `[n/7]`: preflight
(identity, region, AZ ID, subnet, quota), the base stack (data bucket and the controller's Elastic IP), the
controller (role, security group, key, instance), code, bindings and bootstrap, the dataset copy (every file checked
against its manifest, then against the pin in the spec), Mission Control (section 6.4) and the engine. It ends with
`UP=ok`, the dashboard URL and user, the command that reads the password (scripts never print it), and the command
that reads the engine status without the dashboard. With `--no-start` it stops after Mission Control.

`account-add` creates, in the extra account, a private data bucket and a role that only the controller's role may
assume, and adds the account to the bindings; the spec's jobs can then place stacks there. `down` stops the engine,
tears down and verifies every stack with an env.json in the controller's `stacks/` (those the engine deployed and
those an added campaign deployed with `--new-stack`), detaches the controller from the Mission Control hub (a
final publish marks its campaigns ended and keeps their documents in the hub; the publisher stops; the controller's
allowlist entry is removed and the denial proven from it; only when the hub exists and lists this deployment, by its
controller's allowlist entry or a live index file, else `down` logs that there is nothing to detach and goes on) or
deletes a per-deployment Mission Control stack, removes the controller and the base stack, then checks that every
resource named for the campaign answers not-found in every account (`DOWN=ok verified empty`; the report is `verify-empty.json` in the state directory). All three scripts can be run
again: they continue from what exists. Pass every `--account-profile` again to `down`.

**Start a stopped deployment** (D-168). A stopped controller and stopped kept stacks come back with
`deploy/start.sh`. It finds the controller by its Name tag (`obench-<id>-ctl`), starts it and waits until it runs
with both status checks ok, on its Elastic IP (the address does not change), and answers on SSH. Then, on the
controller, it runs `obench env start --env /opt/obench-campaign/stacks/<run id>/env.json` for each stack in
`--stacks`, and for no other; `--stacks all` lists every stack with an env.json in `/opt/obench-campaign/stacks/` that
is not torn down, the stacks an added campaign deployed included (D-341), and starts each. `obench env start` starts the stack's EC2 hosts (`resources.instances`), waits until
they run with both status checks ok, writes their new public addresses into every host record of env.json and its
S3 copy (`runs/<run id>/env.json`), and refreshes the stack's `known_hosts` next to env.json: the entries of the old
and new addresses are removed and the clients' host keys recorded, as the first connection after a deploy does. The
OS-OPT domain is not stopped by the TTL schedule (it is deleted 12 hours after the TTL), so nothing starts it. Both
commands can be run again; a stack whose env.json says torn down, or whose instances are terminated or gone, is
refused. Starting the controller also starts whatever engine units were enabled on it: stop them first if their jobs
must not run. A stack stopped at its TTL needs `obench extend` before or right after the start, or the schedules
stop it again (and delete the domain) at the old TTL.

**TTL.** `--ttl` (default: now + 60 days, so that stacks kept loaded between rounds and campaigns are not stopped
mid-work) is the `TTL` tag of everything `up` creates, the dashboard stack's `Ttl`, and
the TTL of the stacks the engine deploys. On each stack an EventBridge schedule stops the EC2 hosts at the TTL and a
second one deletes the OS-OPT domain 12 hours later (the domain cannot be stopped); `obench extend --env <env.json>
--ttl <UTC time>` moves both ([design.md](design.md) section 6). Nothing deletes the controller at its TTL: run
`down`.

**Cost.** List prices are in [test-plan.md](test-plan.md) section 12. A headline stack (3 OS-OPT data nodes, 3
dedicated masters, 3 ClickHouse hosts, 2 clients, storage) is about $11.55 per hour; a smoke stack uses the same dedicated
masters and data nodes, ClickHouse hosts and clients a quarter of that size (`infra/deploy/topologies.yaml`). The controller and the dashboard are small next to a stack. A stack that is kept after its
run (`teardown: false`, a held job) costs the same per hour as one that runs tests.

## 4. Campaigns

A campaign spec (`campaigns/*.yaml`) lists the jobs, their stacks, plans, dependencies and dataset pins; `obench
campaign plan --spec campaigns/<spec>.yaml` (from `harness/`) prints them without AWS. The engine on the controller
steps every job through its phases ([design.md](design.md) section 9) and writes `www/campaign-status.json`.

**Target versions.** A spec pins the ClickHouse release (`pins.ch_tag`, deployed by the engine) and the OpenSearch
service-software build (`pins.os_service_software`, checked by G-01); `pins.os_engine_version` (D-276) sets the engine
version of the stack's own domain (the deploy's `--os-version`; the engine's guard checks the domain's
`EngineVersion`); defaults for everything else are in `infra/deploy/targets.yaml`. `$PY -m obench.cli targets --profile P` (read-only) prints the defaults and pins next to
the newest ClickHouse release, the OpenSearch versions offered and each domain's build; [design.md](design.md)
section 4 gives the procedure for moving a pin.

| Spec | What it runs | Stacks | About |
|---|---|---|---|
| `campaigns/quick-fresh.yaml` | quick mode (D-73): every test case of `plans/quick.yaml` once on tiers XS and S, about a minute each, one merged report per tier, then teardown | 2 smoke stacks it deploys itself (`stacks: [Q1]` uses one, about twice as long) | 1.5 h |
| `campaigns/smoke-v1.yaml` | one round of `plans/smoke-S.yaml` on tier S | 1 smoke stack | 2 h |
| `campaigns/full-s-v1.yaml` | the job structure of `full-m-v1.yaml` on tier S: three rounds of `plans/full-S.yaml` (the headline plan's tests and parameters), each followed by `plans/throughput-S.yaml`, then the reproduction round | 4 smoke stacks (120 free vCPU for all at once; fewer queue) | 30 h |
| `campaigns/quick-v1.yaml` | quick mode on stacks leased from another campaign of the same controller | none of its own | 20 min |
| `campaigns/headline-v1.yaml` | the scored tier M campaign: loader sweeps, three T0 rounds, reproduction, T1 tuning and rounds | headline stacks | days |

**Quick campaign from a clean clone.** `./deploy/up.sh --profile P --campaign-id <id> --spec campaigns/quick-fresh.yaml
--ssh-cidr <your /32> --dataset-root s3://<bucket>/ --allow-cidr <browser /32>` with tiers XS and S under
`datasets/v3/` in that bucket. The engine starts as soon as the data is copied; the merged reports appear in Mission
Control under the campaign. Every report says "QUICK MODE: functional check, not for comparison": its numbers are not
results. When the job shows `done` (its stacks are torn down and verified), run `./deploy/down.sh --profile P
--campaign-id <id>`.

**P0 campaign in two placements (D-115, D-126, D-129).** `campaigns/p0-xs-v2.yaml` (tier XS, 10M rows per signal),
`campaigns/p0-s-v2.yaml` (tier S, 100M) and `campaigns/p0-m-v2.yaml` (tier M, 1B) each run the P0 tests three rounds on `headline-v2` stacks in two AZ IDs,
then the ClickStack addendum (D-124) on each round's kept stack. They share nothing: launch either alone, each under
its own campaign id, and each builds its own merged report. All three pin built data: tiers XS (10M), S (100M)
and M (1B) are datasets/v5, generated from seed v4 with its attribute type table (D-164, D-167), and their reference
files are in `samples/v5/`; the M spec also pins M's typed pre-built OS-OPT bodies (`datasets/v5/M/42/os-bulk`).
The finished campaigns' specs (`p0-sm-v1`, `headline-v1`, `full-m-v1`) keep tier M v3. Before `up`, the read-only dataset preflight confirms the spec's data is complete in the bucket
(`up` runs the same check before it creates anything):

```
python3 deploy/oneclick.py dataset-check --profile P --spec campaigns/p0-s-v2.yaml --dataset-root s3://<bucket>/
```

It prints, per tier, pre-built set and sample, the manifest SHA-256, the ready markers, the file count and any problem,
and exits 0 only when every one matches the spec's pin and every manifest file is there with its size. Create one
network per placement, then pass both subnets to `up`; `campaigns/p0-quick.yaml` checks both placements first:

```
./deploy/placement-net.sh up --profile P --name <id>a --az-id usw2-az2 --cidr 10.81.0.0/16   # PLACEMENT_SUBNET=usw2-az2=<subnet>
./deploy/placement-net.sh up --profile P --name <id>b --az-id usw2-az1 --cidr 10.82.0.0/16
./deploy/up.sh --profile P --campaign-id <id> --spec campaigns/p0-s-v2.yaml --ssh-cidr <your /32> \
    --dataset-root s3://<bucket>/ --subnet <usw2-az2 subnet> \
    --placement-subnet usw2-az2=<subnet> --placement-subnet usw2-az1=<subnet>
```

After `down`, `./deploy/placement-net.sh down --profile P --name <id>a` (and `b`) removes the networks; it refuses
while an instance or a domain still uses the VPC. A long-lived dataset bucket for `--dataset-root` comes from
`./deploy/datasets-bucket.sh --profile P` (kept when its stack is deleted), filled with `tools/regen/build-datasets.sh`.

**Full campaign.** `--spec campaigns/headline-v1.yaml`. The sweep jobs freeze the loader setting (TC-ING-01) first;
the round jobs deploy, check and prepare their stacks meanwhile and start once the setting is frozen. The full
scope (`plans/headline-T0.yaml` with the throughput post-plan `plans/throughput.yaml`) takes about 20 h per round.

**Reduced M scope (D-78 to D-81).** The round jobs of `headline-v1.yaml` run `plans/m-core-q.yaml`: the OTel-set queries (D-104) and their
throughput tests in three rounds in parallel, about 6 h. The keys that control it are in the job entries:

| Key | Effect |
|---|---|
| `plan: plans/m-core-q.yaml`, `round: N` | the conductor runs `obench run --plan plans/m-core-q.yaml --round-index N` on the job's own stack |
| `post_plan: plans/m-core-q-d80.yaml` | after the plan, a second conductor run on the same stack and load (`--reuse-load --results-from <round run>`): TC-CON-04 with the knee at p99 5 s, TC-HOLD-01 and TC-PEAK-01 (D-80) |
| `params.post_plan_signal: <name>` | the post-plan waits until the operator signal `<name>` exists |
| `params.post_plan_code: true` | before the post-plan, the engine installs its current code tree on both clients (code only; the data stays) |
| `teardown: false` | the stack stays after the archive (for reruns and TC-VAL-02); remove it with `down` or a teardown command |

Send a signal on the controller:

```bash
cd /opt/obench-campaign/src/harness
/opt/obench-campaign/venv/bin/python -m obench.cli campaign signal --bindings /opt/obench-campaign/bindings.yaml \
    <name> --reason "<why>"
```

`plans/m-core-q-peak.yaml` reruns TC-PEAK-01 alone from the D-80 knee (D-82), by hand like TC-VAL-02:
`obench run --plan ../plans/m-core-q-peak.yaml --round-index N [--system os|ch] --reuse-load --results-from <D-80
post-plan run>` (section 5.2).

Signal names: `hold-<job>@<tag>`, `hold-all@<tag>`, `release-<job>@<tag>`, `release-all@<tag>` (the newest of a
job's hold and release signals decides), `restart-<job>@<tag>` (abort the running attempt and start the round again
as attempt n+1, D-68), `repost-<job>@<tag>` (stop a running earlier post-plan after its unit, label it superseded and
run the spec's post-plan, D-80) and the job's `post_plan_signal`. `<tag>` is any short text that makes the name new.
On the archived M-core rounds TC-VAL-02 (D-81) ran by hand on each kept stack after its post-plan (section 5.3);
`plans/m-core-q.yaml` now runs it right after TC-VAL-01 (D-98).

**Addenda (D-124).** A job of kind `addendum` runs a second plan on the kept, loaded stack of a finished job: no
deploy, no load, no teardown. `campaigns/p0-s-v2.yaml` and `p0-m-v2.yaml` have one per round (`s-r1-cs` after `s-r1` ...,
`m-r1-cs` after `m-r1` ...) that starts as soon as its round is done; `campaigns/p0-sm-v1.yaml` has one per kept
stack (`s2-r1-cs` ... after `s2-r1` ..., plan `plans/clickstack-S.yaml`; `m-r1-cs` ... with
`params.run_signal: cs-m-go`).

| Key | Effect |
|---|---|
| `after: <job>` | the job whose stack and load it uses; it must be a stack job of the same `stack` with `teardown: false` |
| `plan`, `round` | `obench run --plan <plan> --round-index N --reuse-load --results-from <after's main run> --run-id <after's main run>-<job>` |
| `params.run_signal: <name>` | the addendum waits for the operator signal `<name>` (or `<name>@<tag>`) |
| `params.report_group` | the merged report it joins (default: its `after` job's) |

It starts when its `after` job is done and its stack is up, not leased and not used by another unfinished job of
that stack; otherwise it stays `pending` and says why in its note (one `addendum_refused` event per reason). It then
installs the engine's code tree on both clients (`installing`), runs (`running`; resumed once like a round),
archives (`archiving`) and ends `done` with the stack still up. Stop one with `hold-<job>@<tag>` before it starts, or
with `restart-<job>@<tag>` while it runs or after it halted: the attempt is stopped and archived under `aborted-<n>/`
and the addendum runs again with the current code tree; nothing of the round's load is dropped (the ClickStack
addendum rebuilds its own `<db>_cs` tables). The ClickStack tables stay after the addendum; `deploy/down.sh` removes
them with the stack. A merged report waits for a running addendum and is built again when it ends; an addendum that
has not started does not hold the report back.

**Historical jobs (D-150).** A job of kind `historical` is a round that ran earlier on a fault since fixed, kept so
its runs stay findable: the engine never deploys, prepares, runs, reruns or tears it down, reads no signal for it,
gives it no ETA and builds no report of its group, and `deploy/oneclick.py` binds no stack for it. A state in which
it already ran keeps its recorded phase and runs; a new one starts as `historical`. The status page and Mission
Control list it as historical with its `record`, under History, never as pending or running; Mission Control lists a
report of a historical group (one built before the job became historical) apart from the campaign's own and never
links it as the Full report. `campaigns/p0-xs-s-v3.yaml` has four (`xs-r1`, `xs-r2`, `xs-r3`, `s-r2`).

| Key | Effect |
|---|---|
| `record.stack_run` | the stack run the job ran on |
| `record.conductor_runs` | its conductor runs, aborted attempts included |
| `record.archive` | where those runs are archived, relative to the campaign account's data bucket (`runs/<stack run>/...`) |
| `record.why` | why it is historical (shown with it) |
| `params.report_group` | the group its runs reported under before (its reports are listed apart) |

### Run another campaign on a running controller

A controller can run more campaigns next to its own, each as its own engine instance (D-73) on stacks that are
already deployed and kept loaded (D-118). `deploy/campaign-add.sh` adds one (D-170):

```bash
./deploy/campaign-add.sh --profile P --campaign-id <id> --spec campaigns/<spec>.yaml \
    --stack SA=<run id> --stack SB=<run id> [--hold] [--ttl <UTC time>] [--replace] [--wait-s 600]
```

`--campaign-id` is the controller's deployment id (the state directory `~/.obench/<id>` holds its key, address and
known_hosts). The spec must be the same file in the checkout and in the controller's code tree
(`/opt/obench-campaign/src`; the command compares their SHA-256 and refuses otherwise): install the code tree that
holds the spec first. Each `--stack` maps a stack name of the spec to a stack run id of the controller's bindings;
every stack the spec's jobs use must be given. On the controller the command runs `obench campaign add` from that
code tree (logic in `harness/obench/campaign/instance.py`). Before it writes anything it refuses:

- a spec outside `campaigns/` of the code tree, a name that is not a campaign id or Mission Control key, or the
  controller's own campaign;
- an instance `instances/<spec name>/` that exists, or a campaign of that name in the registry (`campaigns.json`),
  unless `--replace`, which stops `obench-campaign@<name>` and moves the old directory aside to
  `instances/<name>.replaced-<UTC time>/` (nothing is deleted);
- a run id that is not a stack of the controller's bindings, or whose `stacks/<run id>/env.json` is missing, names
  another run id or says the stack is torn down;
- a stack leased to another campaign, or used by a job that has not ended in another registered campaign whose engine
  unit is active.

It then creates `/opt/obench-campaign/instances/<name>/`:

- `bindings.yaml`: the controller's bindings with `home: instances/<name>/home`, `engine_unit:
  obench-campaign@<name>.service`, `status_s3` under `<controller status_s3><name>/`, `ttl` (`--ttl`, else the
  controller's) and only the given stacks, each `existing: true` with its `account` and `env_from:
  /opt/obench-campaign/stacks/<run id>/env.json`; with `--hold`, `run_signals` puts every job behind the signal
  `<job>-go`;
- `instance.env` (SPEC, BINDINGS, POLL_S).

It installs `infra/campaign/obench-campaign@.service` from the code tree when `/etc/systemd/system` holds another
copy, enables and starts `obench-campaign@<name>`, and waits for the engine's first poll (its registry entry). On
the first poll the engine copies each stack's env.json and known_hosts from `env_from` into the instance home (a file
naming another run id is not copied) and moves every job to `checking` its existing stack; an existing stack is never
deployed, torn down for a retry or deployed again, and one with no env.json halts with the reason (D-170). The
command prints each job's phase and ends with `ADD=ok <name>`; any job that is not `checking` its existing stack
ends it with `ADD=fail` (rc 3), and a job in a deploy phase also stops the unit. Release a held job with `obench
campaign signal --bindings /opt/obench-campaign/instances/<name>/bindings.yaml <job>-go`. The engine log is
`instances/<name>/engine.log`.

Mission Control needs no step: the publisher reads the registry on every cycle and publishes each registered
campaign under its own key `<deployment>-<name>` from the campaign's own home and bindings (`obench.mc.publish`,
`MultiPublisher` and `Publisher.own_bindings`), so the new campaign's tab appears after the engine's first poll
without a restart (it is published first, in the order of the newest change to each campaign's files, D-405). A
campaign whose files have not changed is not rebuilt, so a cycle covers mainly the running campaigns. The command
prints whether `obench-mc-publisher` is active. The merged report is built in the instance home (section 6.2). Stop
the campaign with `sudo systemctl disable --now obench-campaign@<name>`; its stacks stay up.

**Own code tree (`--tree <commit>`, D-173).** By default an instance runs from the shared tree
`/opt/obench-campaign/src`, so installing a newer commit there changes the code of every campaign that runs from it,
mid-run. With `--tree <commit>` the instance gets its own tree and the shared one is not touched:

```bash
./deploy/campaign-add.sh --profile P --campaign-id <id> --spec campaigns/<spec>.yaml \
    --stack SA=<run id> --stack SB=<run id> --tree <commit> [--ttl <UTC time>]
```

The checkout runs `git archive <commit>` (any commit of the checkout; the working copy is not read) and unpacks it on
the controller in a staging directory `/opt/obench-campaign/src-<name>.new-<commit>`; the spec's SHA-256 there must
equal the commit's. `obench campaign add` then runs from that tree with `--tree-from <staging> --tree-commit
<commit>`, makes every check above on the staging tree's spec, and only then moves it to
`/opt/obench-campaign/src-<name>` (it refuses one that exists unless `--replace`, which moves it aside to
`src-<name>.replaced-<UTC time>`). It writes the commit to `src-<name>/.obench-tree`, names the tree as `src` in the
instance bindings, and installs the drop-in `/etc/systemd/system/obench-campaign@<name>.service.d/src.conf`:

```
[Service]
WorkingDirectory=/opt/obench-campaign/src-<name>/harness
```

so the engine imports that tree's code; instance.env's SPEC is in that tree. Everything that reads the bindings'
`src` then uses it: the code tree the engine installs on the clients (and its tree hash), and the merged report's
build. The publisher reads the instance's bindings, so the campaign's spec, plans and explanations in Mission
Control come from the same tree; the publisher's own code is the controller-wide copy in `/opt/obench-mc/`, updated
by `deploy/mc-up.sh` (section 6.4). A refused add removes the staging directory. Without `--tree` nothing changes:
the instance runs from the shared tree, and a drop-in left by an earlier instance of the same name is removed.

**New stacks (`--new-stack <name>`, D-340, D-341).** A stack of the spec that is not deployed yet is named with
`--new-stack` instead of `--stack`; the instance's engine deploys, checks and prepares it exactly as the controller's
own campaign deploys its stacks: the spec's topology, the controller's account, the AZ ID of the spec's `placements`
(else `pins.az_id`) and the account's subnet for it, the instance's TTL (`--ttl`, else the controller's), the
controller's key directory, data bucket and datasets. The run id is `<deployment><name>` in lower case
(`p1eu1` + `SB` gives `p1eu1sb`). Before anything is created, `campaign-add` runs a preflight from the checkout and
prints its arithmetic: on-demand vCPU (`per stack x stacks up at once + the account's reserve_vcpu`, against the
quota minus every pending or running instance in the region; `--keep-free-vcpu N` keeps more free; stopped hosts of
the deployment are listed, not counted), Elastic IPs (a benchmark stack allocates none) and the spec's datasets in the
controller's data bucket (the copy `up` made, read-only). On the controller, `obench campaign add` refuses a new stack
whose `stacks/<run id>/env.json` exists (bind it with `--stack`, or tear it down first), a run id or stack name that
the controller's bindings give another entry, an AZ ID with no subnet in the bindings, and a spec whose region or
external OpenSearch target differs from the controller's. Then, before the unit starts, each new stack becomes a kept
stack of the controller: `/opt/obench-campaign/stacks/<run id>/` holds its files (the instance home's
`stacks/<run id>` is a symbolic link to it, so the engine writes env.json, known_hosts and its scripts there), and the
controller's `bindings.yaml` gets its entry (`run_id`, `prefer`, `az_id`), written atomically after the previous file
is copied to `bindings.yaml.bak-<UTC time>`; the state directory's bindings get the same entry after the add. The
first poll must show each job on a new stack `deploying` (or `queued` for capacity); every job on an existing stack
must be `checking` it as before. From then on the stack is like SA and MA: a later `campaign-add --stack SB=p1eu1sb`
binds it, `deploy/down.sh` tears it down with the others, `deploy/start.sh --stacks p1eu1sb` (or `--stacks all`)
starts it, and its cost and TTL are reported in the campaign that deployed it and in each campaign that uses it.

**Pre-create stacks without a run (`kind: provision`, D-342).** A `provision` job deploys (or takes an existing
stack), checks and prepares its stack and then ends `done` with it kept (`teardown: false` is required): nothing is
loaded and no plan runs, so it names no plan, round, loader setting, post-plan or run signal. Its engine exits when
every job is done; the stacks stay up. `campaigns/p1-os39-pool2.yaml` pre-creates SB (tier S) and MB (tier M) next to
SA and MA on the p1eu1 controller:

```bash
./deploy/campaign-add.sh --profile P --campaign-id p1eu1 --region eu-west-1 --spec campaigns/p1-os39-pool2.yaml \
    --new-stack SB --new-stack MB --tree <merged main commit> --wait-s 900
```

A later campaign runs on all four with `--stack SA=p1eu1sa --stack MA=p1eu1ma --stack SB=p1eu1sb --stack
MB=p1eu1mb`; its jobs with no `needs` between them run side by side, and another campaign that needs any of the four
is refused while one of its jobs has not ended.

### The daily OpenSearch logs layout (D-299, D-300, D-313, D-316, D-345)

A round job loads the OS-OPT logs as one index per UTC day when its spec sets `params.os_logs_layout: {layout: daily,
name: <logs name>}` (`campaigns/p1-os39-nr1.yaml`; the engine refuses any other key); a job without it uses the single logs
index (the engine writes the layout into every round job's run env, so a later job never inherits it). The name must
not be the name of an index on the domain (an alias cannot share it). TC-ING-01 creates the pipeline
`<name>-daily`, the template `<name>-daily` (the ch-exact mapping, D-313, with ZSTD, D-319) and the empty write index
`<name>-write` (the template's 6 shards since D-319; layouts created before D-319 used the names `<name>-ch-exact` and
a 1-shard write index), and loads through the alias. A daily layout of the earlier files under the same name is refused by
D-249's settings check (its template and day indices differ); drop it first.
To read what a daily run left on the domain:

```
GET _cat/indices/<name>-*?v&h=index,docs.count,pri,store.size&s=index&expand_wildcards=all
GET _cat/aliases/<name>?v
GET <name>-2026.01.07/_settings/index.sort*
```

The shard pre-filter threshold `analytics.query.pre_filter_shard_size` is part of the domain's configuration: a domain
owner cannot change it on Amazon OpenSearch Service, so the benchmark never sets it and runs with the domain's value
(D-345). `os-query-settings.json` in the run folder records the value in effect and its source before the first unit;
each OS-OPT unit's `manifest.json` (`os_query_settings`) records the value it read back before it ran (D-316). `caches.json` holds both systems' caches as read once after the load (D-317). Removing
a daily layout by hand (a scratch load, never a campaign's): delete `<name>-*` indices, then
`DELETE _index_template/<name>-daily` and `DELETE _ingest/pipeline/<name>-daily`.

### The ch-exact logs index (D-367)

`params.os_logs_layout: {layout: ch-exact, name: <logs name>}` (`campaigns/p1-os39-chx1.yaml`) loads the OS-OPT logs
into one index of that name, created from `schemas/opensearch/chexact/obench-logs-chexact-index.json` (the ch-exact
mapping with `severity.text` indexed, sort `@timestamp`, `service_name` ascending, both caches false), with the ingest
pipeline `<name>-attrs` (the attribute arrays only) as its default pipeline; TC-ING-01 creates the pipeline before the
index. There is no alias, template or write index. To read what such a run left on the domain:

```
GET _cat/indices/<name>?v&h=index,docs.count,pri,store.size
GET <name>/_settings/index.sort*,index.default_pipeline
GET _ingest/pipeline/<name>-attrs
```

Removing it by hand (a scratch load, never a campaign's): `DELETE <name>`, then `DELETE _ingest/pipeline/<name>-attrs`.

`params.os_logs_layout: {layout: ch-exact-np, name: <logs name>}` (D-375) is the same index created from
`schemas/opensearch/chexact/obench-logs-chexact-np-index.json`, which has no `index.default_pipeline`: TC-ING-01
creates no pipeline, and the six attribute key and item arrays stay empty; neither `attributes.session.id` nor (D-404)
`resource.attributes.service.name` is indexed. Removing it by hand: `DELETE <name>`.

### The Improved spans index and the cache policy (D-320..D-323)

`params.os_spans_layout: {layout: improved, name: <spans name>}` loads the spans into the Improved spans index
(`schemas/opensearch/improved/`) under its own name, through the ingest pipeline `<spans name>-improved`, which
TC-ING-01 creates before the index. `{layout: improved-np, name: <spans name>}` (D-377) creates it from
`obench-spans-improved-np-index.json` instead: no pipeline, the four attribute arrays empty, `span_attributes.http.route`
`index: false` (D-404), no `span_name.text`, `resource_attributes.rum.sessionId` not indexed. `params.os_index_caches: "off"` (quote it: YAML reads a bare `off` as false) sets
both OpenSearch index caches false on every index the job creates; `params.os_cache_convert: true` converts every
OpenSearch index the job reuses before D-249 checks it: `POST <index>/_close`, `PUT <index>/_settings` with both caches
false, `POST <index>/_open`, wait for green, then the documents, store size, segment count, sort, every other setting
and the mapping are compared with the values read before. `caches-convert.json` in the run folder holds every request
with its answer and time; a refused close or update, or any change, halts the job before its first unit, and the index
must be loaded again (`plans/p1-nr1-single-reload-<tier>.yaml`). `params.ch_query_settings` is sent with every
ClickHouse query of the timed units. To read an index's caches: `GET <index>/_settings/index.queries.cache.enabled,
index.requests.cache.enable?include_defaults=true&flat_settings=true`.

### External OpenSearch target

A campaign can measure an OpenSearch domain that is not part of its stack and not in the account (D-171): the stack
deploys only the ClickHouse nodes and the load clients, and both systems are driven from the same clients. Its
topology has an `os` block with `external: true` (`headline-v2-extos`: ClickHouse and clients as `headline-v2`; the
`os` block is only the shape the domain's owner declared). Nothing on the existing path changes: a topology without
`external` deploys and checks its own domain as before.

1. **The target file**, on the operator machine only, mode 600: `{"endpoint": "https://...", "region": ..., "auth":
   "basic", "user": ..., "password": ..., "declared": {"version": ..., "data_nodes": "3 x <type>", "masters":
   "3 x <type>", "storage": "gp3 <GiB> GiB / <IOPS> IOPS / <MiB/s> MiB/s per node", ...}}`. It never goes into the
   repository, a spec, a log or a report.
2. **Pick the AZ.** The domain's AZ is not known, so measure from every AZ ID of the region and place the stack in
   the closest one:

   ```
   python3 -c 'import json,os,sys; d=json.load(open(sys.argv[1])); fd=os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600); os.write(fd, json.dumps({"user": d["user"], "password": d["password"]}).encode())' <target file> F
   deploy/az-probe.sh --profile <profile> --region <region> --url https://<endpoint> --auth-file F \
       --ssh-cidr <your-ip>/32 [--ssh-cidr ...] --out <private>/azp.json
   ```

   One CloudFormation stack (`infra/network/az-probe.yaml`, TTL tag, no IAM role, no user data) starts one small
   instance per AZ ID, reachable over SSH only from the `--ssh-cidr` ranges (every range the operator's network
   leaves from, up to four; default: the address `checkip.amazonaws.com` sees; with `OBENCH_SSH_PROXY` set, the
   proxy's address); the probe program and F go over SSH,
   and each host measures TCP connect, TLS handshake,
   `GET /` and `GET /_cluster/health`, n=300 each (p50, p90, p99). The result also says whether the topology's
   instance types (and the controller's) are offered in each AZ ID, and recommends the AZ ID with the lowest
   `GET /_cluster/health` p50 that offers them all. The stack is deleted and checked gone (`verify.empty`); the exit
   code is 0 only when both the measurement and the cleanup worked.
3. **The spec** names the topology and region, and in `pins`: `az_id` and `placements` (the AZ ID from step 2),
   `os_version` (G-01: `GET /` `version.number` must equal it or start with it and a dot) and `os_label` (the
   OpenSearch system's name in the reports, for example `OS 3.9 (external)`), and optionally `az_choice` (how the AZ
   ID was chosen, printed in the reports' identity block, D-188); no `os_service_software` and no `types.os`. The
   engine writes `os_label` into every round's env, so a spec added to a kept stack with `deploy/campaign-add.sh` names
   the domain by its own label, not by the one of the spec that deployed the stack; on a domain of the stack's own a
   pinned `os_label` replaces only the name OS-OPT in the reports (D-190).
   Examples: `campaigns/eu-xs-dry-run-01.yaml`, `campaigns/eu-s-dry-run-03.yaml`.
4. **Deploy** with `deploy/up.sh ... --region <region> --az-id <AZ ID> --os-external <target file>`. `up` refuses a
   spec whose topology and option disagree. The bindings get `os` (`external: true`, the endpoint, `auth: basic`,
   `basic_auth_file` on the controller, the declared hardware, and `domain_arn` when the target file gives one; never
   the password). Without `domain_arn` the reports derive the domain's ARN from the `cluster_name` G-01 records
   (D-188); the user and password go to the
   controller only as `/opt/obench-campaign/keys/os-basic-auth.json`, mode 600. When the account's Mission Control
   hub is in another region, `up` attaches to it there (`mc_hub_region` in the bindings; the controller role may read
   the hub's password in that region for the truth check).

What the engine and the harness do differently for an external domain:

| step | external domain |
|---|---|
| deploy (`obench.env deploy --os-external`) | no domain, no domain security group, no service-linked role, no OpenSearch permission in the host role; env `os` has `external`, `endpoint`, `auth: basic`, `basic_auth_file` (`/home/ubuntu/.obench/os-basic-auth.json` on the clients), `declared`, `version_pin`, `label` |
| wait, status, extend, start, teardown, verify, TTL schedules | the domain is never described, tagged or deleted; only the host stop schedule exists |
| prepare | the engine copies the credentials file to both clients (mode 600, outside `~/run`, so no archive holds it); no cluster setting is set (D-270); `GET /` must answer over HTTP, else prepare fails naming the endpoint's host (D-178) |
| requests | HTTP Basic; a changing request is refused before it is sent unless it is a PPL or SQL query (D-175), a bulk, `PUT _cluster/settings` or on the run's own indexes (`obench-*`, the G-15 `otel-*-g15-*`); index templates, snapshots, aliases, security, another index and wildcard targets are refused |
| G-01 | `GET /` version and build hash against `pins.os_version` (no service software, no update state) |
| TC-CAL-01 | the curl cross-check uses HTTP Basic from the same file, written only into a temporary mode-600 curl config (D-175) |
| G-04, G-08 | `_cluster/health` and the JVM uptime of `_nodes/stats`, as for every domain |
| G-14 | the domain's own cluster settings recorded (value and source of every tracked key, D-271); nothing is set (D-270); a reading that changes within a round fails the unit, and so does a setting the job names in `params.os_expect_cluster_settings` (for example `{search.concurrent.max_slice_count: "16"}`, or `"CPU/2"`: half the processors of a data node, read from `GET _nodes/os`, D-386) with another value (D-378); the same check before the first unit halts the run (`preflight_failed`) before any unit runs: the domain's owner sets the value, then `restart-<job>@<tag>` starts the job again. Every run expects `search.concurrent.max_slice_count: "CPU"` by default (D-403); a plan's top-level `os_expect_cluster_settings` and then the job's override it (a number, `CPU` or `CPU/<n>`), and `null` drops the check for that key |
| G-15 | no index template is created or deleted: each G-15 index is created with the template's settings and mappings; the index is deleted in a `finally` (D-175, every target), and `python -m obench.qualify.template_retest leftovers --env ~/run/env-run.json [--drop]` on a client lists or drops G-15 indexes an older run left |
| engine guards | the EC2 hosts only |
| CloudWatch domain metrics, cold restart (G-16) | n/a, with the reason |
| reports | the system is named by `os_label`; the hardware is shown as declared by the domain owner, not verified; the EC2 hosts table lists only the stack's hosts; the spend estimates leave the domain out |

Before a run, list the indexes that already exist on the domain (`GET _cat/indices`) and keep the list with the
run's notes: the harness never touches them.

### Update the service software of kept stacks (D-343, D-344)

A new service-software build of the domain's engine version shows on `describe-domain` as `NewVersion` with
`UpdateAvailable` true (`obench targets` lists it). Automatic software updates are off on every stack (D-02), so a kept
stack stays on its build until the operator updates it, and a stack deployed later gets the newest build. To bring
kept stacks to the build of the newer ones, run the committed command, never the console or a one-off CLI call:

```bash
deploy/os-update.sh --campaign-id <id> --profile <profile> --region <region> \
    --stacks <run>,<run> --to <build> --tree <merged commit> --dry-run      # every check, read-only
deploy/os-update.sh --campaign-id <id> --profile <profile> --region <region> \
    --stacks <run>,<run> --to <build> --tree <merged commit>                # dry runs again, then the updates
deploy/os-update.sh --campaign-id <id> --stacks <run>,<run> --status        # watch: read-only
```

`--tree` names the commit whose code runs the update (unpacked in `/opt/obench-campaign/tools/os-update-<commit>`;
nothing else of the controller's code changes). Every listed stack gets a dry run first; the updates start only when
all of them pass, detached on the controller, one stack after the other in the order given and stopping at the first
failure (`--parallel`: all at once). Each stack writes `stacks/<run>/software-update-<UTC>.log` and `.json`.

| Step | What `obench env software-update` does |
|---|---|
| refusals | an external domain; the stack leased in the registry; an active campaign with a job on the stack that has not ended; the domain Processing or an update pending or in progress; a target that is not `NewVersion` with `UpdateAvailable` true; a failed check before. Already on the target: "already on <build>", rc 0 |
| before | on client A: indices (all, hidden included), aliases, index templates, ingest pipelines, cluster settings with defaults, every index's settings and mapping (SHA-256), shards per data node and documents per shard copy, health; the D-294 data check and the D-249 settings check; on the controller `describe-domain` |
| update | the stack leased to `os-software-update`; `start-service-software-update --schedule-at NOW`; `describe-domain` every 60 s until COMPLETED on the target and not Processing; `--timeout-h` 6 by default (rc 5, nothing cancelled) |
| after | green with nothing relocating, the capture and both checks again, compared (rc 4 on a difference outside the allowed list) |
| record | env.json `os.service_software`, `os.domain_config`, `os.service_software_updates` (backup `env.json.bak-<UTC>`) and its S3 copy; the JSON record with every step, the state changes with their times and the diff |

Allowed to differ, and recorded: store bytes and segment counts, which data node holds which shard (the update is a
blue/green deployment to new nodes), cluster-setting defaults (a new build may ship new ones), and service-owned
indexes (names starting with `.`). Everything the benchmark reads must be equal. The reports of a later run on the
stack show "service software <build> (updated from <earlier build> on <date>)" in both views (D-344).

Rounds before and after an update are not pooled (D-02). Pin the new build in the next spec
(`pins.os_service_software`, as `campaigns/p1-os39-nr1.yaml` and `campaigns/p1-os39-nr2.yaml` do): adding such a spec
before its stacks are updated is accepted, but the guard on the first check of each job on a stack with the old build
rejects it (G-01, `g01_mismatch`), while the jobs on the other stacks run. So update first, then add the spec.

The service keeps a rollback of an explicitly started software update for 15 days (`RollbackServiceSoftwareUpdate`,
see the AWS guide "Service software updates"); this repository has no command for it.

## 5. Running tests by hand

The engine starts every conductor itself; a test can also be run by hand on a stack that is up, for example to
repeat one test after a fix. The same `obench` commands run on client A as the engine runs.

### 5.1 Before you start

1. Hold the job that owns the stack, so the engine does not start a post-plan, archive or tear down while you work:
   signal `hold-<job>@<tag>` (section 4) or the Hold control in Mission Control. A held job is not stepped once
   nothing of it is in flight. Check `www/campaign-status.json` (or the dashboard) until the job shows `held` and no
   conductor of it is running.
2. Log in to client A (section 1) and change to the code: `cd ~/obench/harness`; use `PY=/opt/obench/venv/bin/python`.
3. Check which round's data is loaded on the stack: the job's `round` in the spec. The deploy step names each
   round's targets once (`round_targets` in `env.json`: `obench-logs-r<N>`, `obench-spans-r<N>` on OS-OPT, database
   `obench_r<N>_cs` for the ClickStack schema on ClickHouse; runs recorded with the exporter schema also used
   `obench_r<N>`), so a run with `--round-index N` reads the data that round loaded,
   whatever its run id.

### 5.2 One test, one round

```bash
$PY -m obench.cli plan ../plans/headline-T0.yaml --only TC-SER-01 --round-index 1 --reuse-load   # what would run
$PY -m obench.cli run --plan ../plans/headline-T0.yaml --only TC-SER-01 --round-index 1 --reuse-load \
    --env ~/run/env-run.json --run-id <new run id> --runs ~/runs > ~/runs/<new run id>.log 2>&1
```

- `--only` takes test ids (comma-separated), `--query` query ids, `--system os|ch` one side, `--tier` overrides the
  plan's tier. Every option is in `obench run --help`.
- `--reuse-load` runs against the loaded data and adds no load step. Without it the run first loads the round
  (`r<N>-LOAD-os`, `r<N>-LOAD-ch`), which on tier M takes hours and needs the frozen loader setting in the env.
- `--round-index N` selects round N's literal sets and permutation. On a fresh stack it also runs the stack
  qualification (TC-ENV-01..04, TC-CAL-01, COMPAT) unless `--only` names the tests.
- A post-plan test reads results of the round run: add `--results-from <round run id>` (for example TC-HOLD-01 needs
  the round's TC-CON-04 knee).
- Use a new run id that says what it is (for example `<stack-run>-manual-ser01`). The conductor archives the run
  folder to `s3://<data bucket>/runs/<stack-run>/conductor/<run id>/` after every step and builds the report at the
  end (`--no-report` skips it). Mission Control shows only the engine's runs, so watch a manual run in its log, in
  `~/runs/<run id>/progress.json` or with `$PY -m obench.cli watch <run id> --runs ~/runs` (live page).
- Long runs: start them detached (`nohup ... &`) so an SSH disconnect does not stop them.

TC-VAL-02 again on a kept stack of an archived M-core round (D-81; `plans/m-core-q.yaml` runs it itself since D-98): `$PY -m obench.cli run --plan ../plans/m-core-q-val12.yaml
--round-index N --reuse-load --results-from <round run id> --env ~/run/env-run.json --run-id <round run id>-val
--runs ~/runs`. It is read-only and scores no latency.

### 5.3 Rerun one unit

```bash
$PY -m obench.cli rerun <run id> <unit> --env ~/run/env-run.json --runs ~/runs --reason "<why the earlier attempt does not count>"
$PY -m obench.cli report <run id> --runs ~/runs
```

`<unit>` is `r<round>-<test>-<os|ch|cs|both>`, for example `r1-TC-SER-01-os` or `r1-TC-SER-01-cs` (ClickHouse,
ClickStack schema; it runs on the client the round assigns to ClickHouse). The rerun adds attempt `a<k+1>` beside
the earlier ones (nothing is deleted), runs on the loaded data, updates the run state, archives the run folder again
and labels every earlier attempt superseded with the reason. Rebuild the report afterwards. Validation units whose
answers are archived can be compared again without running a query: `$PY -m obench.revalidate ~/runs/<run id>
<unit> --reason "<why>"` (add `--dry-run` to see the verdicts first; D-81). A whole round is repeated with the
`restart-<job>@<tag>` signal, not by hand.

### 5.3b Same-format ingest on a kept stack (TC-ING-02, D-119)

TC-ING-02 is optional, P2 and not scored. It loads ClickHouse from the NDJSON documents OS-OPT receives in TC-ING-01
and reads the round's TC-ING-01 results for the OS-OPT NDJSON and ClickHouse Parquet rates. Run it on client A of a
round's stack after the round's plan has ended (a kept stack, `teardown: false`, or before teardown), as a post-plan
on the same load:

```bash
$PY -m obench.cli run --plan ../plans/ing02-M.yaml --round-index N --env ~/run/env-run.json --runs ~/runs \
    --reuse-load --results-from ~/runs/<round run>      # tier S: ../plans/ing02-S.yaml
$PY -m obench.cli report <post-plan run id> --runs ~/runs
```

It writes only into `<round load database>_ndjson` and drops that database when it ends, also after a failure; the
round's loaded data and OS-OPT are not touched. Duration: about the round's ClickHouse TC-ING-01 time times the
CH NDJSON / CH Parquet ratio (expect it to be slower), plus `(ramp_s + step_s)` per `extra_conc` value. In a
campaign, give the job `post_plan: plans/ing02-M.yaml` with a `post_plan_signal`; the merged report then shows the
section "Same-format bulk ingest (TC-ING-02, not scored)".

### 5.3a Recover a halted round on its loaded data (engine rerun support, D-86)

```bash
$PY -m obench.cli campaign rerun --bindings <bindings.yaml> <job> r2-TC-DSH-01-os,r2-TC-DSH-01-cs --reason "<why>"
```

The units are unit ids as in section 5.3, `r<round>-<test>-<os|ch|cs|both>`; any other suffix is refused (exit code 2)
and no signal is written. A ClickStack unit (`-cs`) is rerun like a `-ch` unit, on the client the round assigns to
ClickHouse (client A in even rounds, client B in odd rounds).

The command writes the signal `rerun-<job>@<UTC time>` with the units and the reason. On its next poll the engine
checks that the job is halted (or between steps), that no obench run or rerun process runs on client A and that both
clients are idle (CPU under 10%); otherwise it refuses the request with the reason (event `rerun_refused`, the job is
unchanged). It then runs the reruns, shows the job as `rerunning` (Mission Control: `recovering`, with each unit's
attempt, start and estimated end), and resumes the conductor with `--resume` when every unit ended `done`; the halt
counter is recounted there from the current attempts. A rerun that does not pass leaves the job halted with the reason
(event `rerun_failed`). An engine without this support needs the manual path in section 9 (a run halts a second time).

**Rerunning with a code fix.** The reruns use the engine's code tree. When it differs from the tree on the clients
(the job's `code_hash`), for example after a harness fix was installed in the engine's code directory (the bindings'
`src`, steps 2 to 4 below), the rerun first installs the engine's tree on both clients: the same code-only install as
before a post-plan (tree hash checked on both clients; the loaded data, datasets and run env stay). The `rerun_started`
event names the installed tree, the reruns and the resumed conductor run on it, and the job's `code_hash` is updated
once the install has passed. A failed install leaves the job halted with `CODE=fail` and the reason, and no unit runs.
So a fix can be tested on a loaded stack without a new attempt (`restart-<job>@<tag>`), which archives the attempt and
loads the data again. Set `rerun_refresh_code: false` in the bindings to keep the clients' code for a rerun.

**Deploying engine rerun support to a controller (only when no campaign of that engine is running, for example after
its stacks are torn down and verified empty):**

1. `tools/check_all.sh` on a fresh clone of the commit to deploy passes (output to a file, check the exit code).
2. Stop the engine between two polls: wait until `<home>/www/campaign-status.json` changes, then
   `sudo systemctl stop obench-campaign.service`; copy `<home>/state/campaign-state.json` to a timestamped backup.
3. Install the new tree as the engine's code directory (the `src` of the bindings), keeping the old one beside it.
4. `sudo systemctl start obench-campaign.service`; the event log shows `engine started` with the new tree hash.
5. Verify: `$PY -m obench.cli campaign rerun --help` lists the command; every job keeps its phase (compare with the
   backup); on a quick or smoke campaign on fresh stacks, halt a run on purpose (a unit with a failing gate), request a
   rerun while a unit runs (it is refused: client busy), then on idle clients (the job goes `rerunning`, then `running`
   and on to archive and teardown); Mission Control shows `recovering` and the truth check stays ok.
6. Rollback: stop the engine, restore the old code directory and the state backup, start the engine.

### 5.4 Where the outputs land

```
~/runs/<run id>/run.json, versions.lock.json   selection, plan, versions and hashes
~/runs/<run id>/state.json, events.jsonl        conductor state and step list; one event per change
~/runs/<run id>/progress.json                   the running unit, its step, offered rate, interim p99
~/runs/<run id>/<unit>/manifest.json            the unit's attempts: status, gates_failed, error, superseded
~/runs/<run id>/<unit>/a<k>/                    one attempt: result.json, gates.json, requests.parquet,
                                                answers-*.json, raw-*.jsonl.gz (response bodies, answer
                                                units), validation.json, health-*.json, g08-*.json,
                                                compat/, env/, telemetry/
~/runs/<run id>/report/index.html, summary.md   the run's report
```

[design.md](design.md) section 7 describes each file.

### 5.5 Reading a failure

1. `<unit>/manifest.json`: the current attempt's `status` (`done`, `failed`, `invalid`, `error`, `stopped`),
   `result_status`, `gates_failed` and `error`.
2. `<unit>/a<k>/gates.json`: one record per gate with `gate`, `status` (`pass`, `fail`, `n/a`), `blocking`,
   `detail`, `values` (measured value and limit) and `evidence` (the files in the attempt folder that hold the
   measurement). A failed blocking gate makes the unit invalid: its numbers are kept but not scored
   ([test-plan.md](test-plan.md) section 11).
3. Throughput units (sweeps, hold, peak, probe) record the saturation verdict in `result.json` (`saturation`:
   reading step, step above, `stop_reason`; per step the system and client CPU, the driver's own scheduling lag and
   the slot wait, D-75 to D-77). A unit failed by the D-77 rule has `d77.reasons` there and an error starting "D-77
   not saturated:"; "client limit" means the client, not the system, stopped the test.
4. An `error` attempt has its `traceback` in `result.json`; the conductor log `~/runs/<run id>.log` has the rest.
5. In Mission Control, `failures.json` and the unit panel's Attempts table give the same facts for every attempt that
   did not end `done`, current and superseded, with a one-line cause ([design.md](design.md) section 9.1).

### 5.6 Stopping safely

| Need | Do | Effect |
|---|---|---|
| stop after the running unit | `$PY -m obench.cli stop <run id> --runs ~/runs`, or Stop in Mission Control | a `STOP` file; the conductor halts before the next unit; `obench run ... --resume` (same options and run id) continues from the first unfinished step |
| keep the engine away from a stack | `hold-<job>@<tag>` | the job is not stepped once nothing of it runs |
| abort the running round now | `restart-<job>@<tag>` | the engine stops the conductor and loaders, archives the attempt under `aborted-<n>/`, drops the attempt's load targets and starts the round again |
| end the environment | `deploy/down.sh` | everything removed and verified |

Do not kill conductor or loader processes by hand: the step record stays `running` until a `--resume`, and a load
stopped mid-way leaves a partial target behind (`restart` drops it). After a hand-run, release the job (`release-<job>@<tag>`).

## 6. Reading the results

### 6.1 Archive layout

Each stack archives its conductor runs to `s3://<data bucket of its account>/runs/<stack-run>/conductor/<run id>/`
(the run folder of section 5.4, key material excluded). When a job is archived, the engine mirrors the stack prefix to
the central campaign prefix `s3://<home data bucket>/runs/<campaign-id>/<stack-run>/` and adds the engine's job
records (`records/record-*.json`, the loader sweep and `env.json`). A stack in an extra account is mirrored through a
local copy on the controller (`/opt/obench-campaign/mirror/<stack-run>/`).

### 6.2 Reports

- Per run: `report/index.html` and `summary.md` in the run folder, built by the conductor at the end or by `obench
  report <run id> --runs <dir>` (per query drill-in, gates, answers, saturation evidence).
- Across rounds: the engine builds the merged report itself once every job of the campaign has ended (done, halted,
  failed_deploy or rejected; D-113). A background job on the controller syncs the rounds' main and post-plan runs,
  the reproduction round's two runs and any answer-check runs (jobs with `params.report: val`) from the data bucket
  into `<home>/campaign-report/<dir>/runs/`, runs `obench report --campaign ... --post ... [--val ...] [--repro RUN
  --repro-post RUN] --name <campaign>` from the engine's code tree and installs the result as
  `<home>/www/reports/<dir>/`, `<home>` being the campaign's own home (the controller's home, or
  `instances/<id>/home` for a campaign run by its own engine instance, D-73); Mission Control and the hub read it
  from there and list it as the campaign's merged report. `<dir>` is
  `<campaign>` or, when a job did not end done or a run has failed units, `<campaign>-partial`. The synced folders are
  deleted afterwards (they stay in S3); when the free disk is short of their size plus 10 GB it syncs only the files
  the report reads (a few GB per tier S campaign instead of tens).
  Progress and the outcome are in `campaign_report` of `<home>/state/campaign-state.json` (state, step, error, dir,
  sync mode, the job set it was built from) and in the events `report_started`, `report_ready`, `report_failed` (an
  alert). The budget is `report.budget_s` in the spec or `report_budget_s` in the bindings (default 3600 s; a tier S
  campaign of three rounds builds in about 6 min at 1.5 GB). A failed report changes nothing else; a later change of
  the job set (a rerun that finishes) builds once more.

  To build it again (after a failure, or with newer report code installed in the engine's tree):

  ```bash
  cd /opt/obench-campaign/src/harness
  /opt/obench-campaign/venv/bin/python -m obench.cli campaign report --bindings /opt/obench-campaign/bindings.yaml [--force]
  ```

  With the engine running this writes the signal `report@<tag>` and the engine builds on its next poll; with no
  engine running it runs the same job in the foreground. `--force` builds while some job has not ended (a partial
  report of what has). By hand, for another set of runs: copy the run folders from the archive to a local directory
  (`aws s3 sync s3://<home data bucket>/runs/<campaign-id>/<stack-run>/conductor/<run id>/ runs/<run id>/`), then
  from `harness/` with the harness requirements (`harness/pyproject.toml`):

  ```bash
  python -m obench.cli report --campaign runs/<round 1 run> runs/<round 2 run> runs/<round 3 run> \
      --post runs/<round 1 post-plan> ... [--val runs/<val run> ...] [--repro runs/<repro run> \
      --repro-post runs/<repro post-plan>] --out merged/ [--rehearsal runs/<run>]
  ```

  The merged report gives the ratio per stack, the geometric mean across stacks and the between-stack spread, over
  the queries every round kept (D-114, each round's own-set figure beside it), with a rehearsal shown apart (D-52)
  and the reproduction round (P4) shown apart against the rounds' CIs. Superseded attempts stay in the run folders and are labelled; only current attempts
  are scored.
- Comparison of campaigns (D-189), for instance OpenSearch versions or flavours on their own stacks: from their
  merged reports' `campaign-report.json` (the files or the report directories), on the controller or a build host:

  ```bash
  python -m obench.cli report --compare www/reports/<campaign A>/ www/reports/<campaign B>/ ... --out compare/
  ```

  It writes `compare.html` (self-contained: the comparison view of D-197, its renderer
  `mission-control/src/compare-view.js` and stylesheet inline, no external file) and `compare.json`, per dataset
  tier with the first campaign as the reference, the result first, then the patterns, every query (Compact or All
  numbers, a click opens the query's numbers and its timed executions) and the context: each campaign's flavour, code tree and plan, its OS/CH headline over the queries
  every compared campaign of the tier scored (with a 95% CI) and over its own set, OpenSearch X / OpenSearch Y and
  the same normalised by each campaign's own ClickHouse, overall, per level and use case and per query (with
  ClickHouse's spread across the campaigns as the stack noise), first run, load rates, the driver floors, the queries
  each campaign left out and why, each round's identity block, and a warning when the campaigns ran different code
  trees, plans, tests or dataset manifests. A report built before D-189 has no per-query bootstrap spread, catalog
  categories or plan: it is compared without its CI and categories, with a warning; rebuild its merged report for
  the full comparison. Mission Control has the same comparison under **Compare** (tick the campaigns; the selection is
  kept in the URL; **Download** saves the page).
- One-page summary of one or more campaigns (D-366): from merged report directories (or their
  `campaign-report.json`), any mix of W1 and W2 and of tiers:

  ```bash
  python -m obench.cli report --summary www/reports/<campaign>-XS/ www/reports/<campaign>-M/ ... --out summary/ \
      [--notes notes.md] [--publish <name> --home <campaign home>]
  ```

  It writes `summary.html` (self-contained: the answer, every run at a glance, every query in every run, where each
  system is faster, the category scores, repeat runs when the inputs hold any, load, storage and answer checks,
  setup, all numbers, and one panel per query with the texts sent, the literal values and the raw responses of one
  example request) and `summary.json` (the inputs with their SHA-256 and the check result). The build runs an
  independent check of every number on the page against the inputs (`obench.report.summarycheck`) and writes
  nothing, exit status 2, on any difference. Repeat runs are inputs of the same workload and tier whose rounds ran
  the same plan (name and hash) on the same code tree. `--notes` adds a curated paragraph (keep the file outside the
  repository); it is shown as curated. The engine builds the summary of a campaign by itself once its merged reports
  are built (`www/reports/<campaign>-summary/`, state `campaign_summary`; a failure is logged and never stops the
  campaign), and Mission Control links it as **Summary** beside the campaign's reports. With `--publish <name>` on
  the controller (`--home` the controller's campaign home, or `--bindings` its bindings file) the page is installed
  as `www/summaries/<name>/`; the publisher publishes it under every campaign it covers and Mission Control lists it
  under **Summaries**. To check a page again by hand: `python -m obench.report.summarycheck summary.html <inputs>...`.
- Quick mode: the engine merges one report per tier itself.
- Schemas (D-125): each report has a section "Schemas" built from the repository's `schemas/` files and two
  captures the load units take after G-03: `ch-tables.json` in the CH load unit's attempt folder (every node's
  version, timezone, `SHOW CREATE TABLE`, columns, indexes, cluster and changed settings for every non-system
  database, the distinct pod names of the loaded tables, the dataset's Parquet schema) and `os-indices.json` in the
  OS-OPT one (D-120). A failed capture is written as an error and never fails the load. To take the same captures on
  a kept stack (read-only), from `harness/` on client A with the round's env:

  ```bash
  /opt/obench/venv/bin/python -m obench.qualify.chinfo --env ~/run/env-run.json --tier S \
      --note 'taken after the round from its kept stack (backfill)' --out /tmp/ch-tables.json
  /opt/obench/venv/bin/python -m obench.qualify.osinfo --env ~/run/env-run.json --out /tmp/os-indices.json
  ```

  then copy the file into the unit's attempt folder of the archived run (`<run>/<round>-TC-ING-01-ch/a<N>/`) and
  rebuild the report. Host names, addresses and account ids are replaced before the file is written.

**Failed executions (D-173).** For every unit that is invalid or failed and whose client recorded failed executions
(the requests that G-07 counts), the full report lists them under "Validity gates per unit", in the table "Failed
executions" (the gates cell of the unit links to it), and the concise view lists the same rows under "Test summary":
the query, phase and iteration (and the step of an open-loop unit), the client, the start in UTC, the elapsed ms,
the status, the HTTP status, the error class and the error text as the client recorded it, and whether the request
reused an open connection. They come from the unit's requests.parquet alone, never from the target's logs or
metrics, so they read the same for a target the benchmark does not manage. requests.parquet carries the clock pair
of the host that wrote it (`obench.clock` in its schema metadata: monotonic and wall ns read together), which puts
each start on UTC; a file written before D-173 has none, and its rows give the time after the unit's first request
instead. G-07 keeps the first 20 in gates.json (`values.failed`, `values.failed_total`); Mission Control's unit
reason names the first in one line. A report whose units recorded no failed execution is unchanged.

**OS-OPT retries and load errors (D-176).** What the OS-OPT loader re-sends is one table in
`harness/obench/loaders/os_bulk.py` (`ITEM_RULES`, `ITEM_STATUS_RULES`), with the reason for each entry: items
answered 429, `es_rejected_execution_exception`, `circuit_breaking_exception`, `too_many_requests` or
`out_of_memory_exception` are re-sent alone (nothing of them was stored); an `engine_exception` or any other 5xx item
may or may not have been stored, so the load stops there and the item counts as unresolved; a 4xx item is never
re-sent. A whole bulk answered 502 is sent again up to 3 times, after 2, 4 and 8 s, while the client's re-sends stay
under min(50, max(10, its bulks sent / 100)): a load runs on two clients, so at most 100 bulks per load and, past the
first 1,000 bulks of a client, at most 1% of them. A bulk without a response is re-sent the same way, within the same
cap (D-278), when the exception the client got says the domain closed the connection before any response
(RemoteDisconnected, a reset, an abort or a broken pipe) or that the connection was never opened (nothing was sent);
the reports show it as "no response (connection closed)" or "not sent (connection failed)". Past the tries or the
cap, on 503 or 504, on a read timeout (the domain may still be applying the bulk) or on any other bulk without a
response, the load stops (D-174). G-03 is unchanged and decides: a re-sent item or bulk that had been stored already
makes the round invalid, and its detail then names the re-sent bulks that got no response. The
clients record every request and attempt (`load/client-*/bulks-*.jsonl`: `file`, `bulk`, `attempt`, `resend`,
`wait_s`, `outcome`) and every failed item and every item accepted after a re-send (`items-*.jsonl`). From those
records only, a load that re-sent anything carries the flag "with retries" (items re-sent per error type, bulks
re-sent, the client time in retries) next to its ingest figure in the full and concise reports, the comparisons and
Mission Control, and both views list "Load errors" per round, system and target: every item and request error by
kind, status and type, with the count, the first and last UTC time, re-sent, accepted after a re-send, unresolved
and not stored, one example, every failed request and attempt as its own row, the G-03 difference, and a link to the
full per-item list (`evidence-loaderr-r<N>-<system>-<run>.json` in the report directory, published beside the
report). Mission Control's unit reason names the counts in one line (`load-errors.json` in the unit's attempt
folder). Records written before D-176 are read from each response line's counts. A report with no load error is
unchanged.

**A load stopped on an unresolved outcome (D-195, D-196).** When a client's load stops on an outcome no client can
resolve (D-176 items answered 5xx, a bulk without a usable answer under D-174, a ClickHouse insert that failed), its
loaders write `ABORT` in their client folder (`load/client-<name>/`). The coordinator on client A looks for that file
every 2 s (client B's arrives with the live copy, every 20 s) and writes `ABORT` into every other client's folder (over
SSH for client B), so their loaders stop before their next request; requests in flight finish and are recorded. The
unit fails with the reason first, the conductor runs no further unit of that load step and halts at once
(`blocked_answers`): the other units are recorded `not_run` in the step's `units_result` with a `unit_not_run` event,
have no attempt, do not count as failed, and Mission Control shows them as not started. The halt reason, G-03's detail,
the unit's error and Mission Control's unit line name what happened from the load's own records
(`load-errors.json` `load_stop`), e.g. "OS-OPT load stopped at 22:29:26Z: 36,330 items 500
translog_upload_failed_exception / i_o_exception, unresolved (D-176); the row check did not run". A G-03 mismatch after
a load that completed keeps its text ("row identity (G-03) failed after the load", "row check differs: logs").

When the stop came from the OS-OPT domain, the campaign engine restarts the round itself, once per job: the same
restart as `restart-<job>@<tag>` (the attempt is archived under `aborted-<n>/`, its targets dropped, attempt n+1 starts
on the current code tree), with an `auto_restart` alert naming the reason and the attempts before. The job's record
and the merged report's stack table name the new attempt ("attempt 2 after an automatic restart: <reason>"). A second
such stop halts the job with the reason and the recovery (`restart-<job>@<tag>`). It never restarts on a ClickHouse
insert, a G-03 mismatch after a completed load, G-22, G-01, a qualify or a compat failure, nor while the job is held
(it halts and says so).

| Key | Where | Effect |
|---|---|---|
| `auto_restart_load_stops: N` | job `params`, else the campaign spec, else the bindings | automatic restarts per job after an OS-OPT load stop; default 1, 0 turns them off (the halt is then the gate decision as before) |

### 6.3 Engine status without the dashboard

`ssh ... ubuntu@<controller> cat /opt/obench-campaign/www/campaign-status.json` (job phase, current unit, units done,
failures, halts, ETA, spend at list price); `/opt/obench-campaign/logs/engine.log` for the engine log; on the controller,
`obench campaign status --bindings /opt/obench-campaign/bindings.yaml` prints the same file.

### 6.4 Mission Control

- **The hub (D-109).** One stack per account, `obench-mc-hub`, that every deployment feeds, so one URL shows every run,
  past and current. Its bucket and role names carry the account and not the region, so it stays in the region of its
  first deployment; `up` in another region refuses before it creates anything (use the hub's region, or `--mc own`).
  `up` creates it when it is missing (building the app) and otherwise attaches
  the new controller with `deploy/mc-hub.sh attach`; the hub keeps its app, TTL (180 days when created) and controls
  setting. Each campaign is published under `<deployment>-<campaign>`; the picker lists current runs, then past runs
  newest first. A deployment id used with the hub (`--campaign-id`) is 2 to 21 lowercase letters and digits with no
  `-`: campaign ids contain `-` (`full-s-v1`), so the key is split at its first `-`, and with a `-` in both,
  `prod` + `full-s-v1` and `prod-full` + `s-v1` would give the same key. `up` refuses another id in hub mode before it
  creates anything; `--mc own` keeps the base stack's pattern (`-` allowed). `mc-hub.sh` refuses such an id for every
  command, `detach` and `forget` included: detach a deployment attached with a `-` before the rule with the `mc-hub.sh`
  it was attached with. `down` detaches the controller (`mc-hub.sh detach`): a last publish marks its campaigns ended
  and leaves their documents and reports frozen in the hub. Other commands, each with `--profile P`:
  `mc-hub.sh status` (URL, allowlist, every deployment's index), `mc-hub.sh backfill --deployment <id> --ssh-key K
  --ssh-host ubuntu@<controller> --known-hosts F --bindings-remote /opt/obench-campaign/bindings.yaml
  --python-remote /opt/obench-campaign/venv/bin/python [--final]` (one publish from an existing controller, nothing
  installed or changed there), `mc-hub.sh attach` with the same options (switch an existing controller's publisher
  to the hub; the engine is not touched), `mc-hub.sh forget --deployment <id> --confirm <id>` (delete an ended
  deployment's documents, needed to reuse its id) and `mc-hub.sh down --confirm obench-mc-hub` (delete the hub and
  every past run in it; refused while a deployment that has not ended feeds it). `up --mc own` deploys a stack for
  one deployment instead (`obench-mc-<id>`, deleted by `down`).
- **Access.** The URL from `up` (with `#c=<deployment>-<campaign>`). Two checks apply: the source address must be in the allowlist (`AllowedCidrs`, IPv4
  /24 to /32, no default; other addresses get 403) and HTTP Basic credentials (user from `up`, password from the
  printed `aws secretsmanager get-secret-value ...` command, run by you). The allowlist is enforced twice (D-198):
  by the API's resource policy (403 "explicit deny in a resource-based policy") and by the authorizer function,
  which gets the same list and answers 403 ("source address not allowed") for any other source address before it
  reads credentials; it reads only the address API Gateway saw, never `X-Forwarded-For`. The function takes a new
  list when the stack update completes; the resource policy when the stage is deployed and API Gateway serves it.
  The authorizer caches a result for 60 s per credentials and source address, so after an entry is added that
  address can get 403 for up to a minute.
- **Hub allowlist.** `deploy/mc-hub.sh allow --add <cidr> [--remove <cidr>] --ssh-key K --ssh-host ubuntu@<any
  attached controller> --known-hosts F` changes the operator entries; controllers are added and removed by
  `attach` and `detach`. The kept list, with each entry's kind, is `admin/allowlist.txt` in the hub bucket (read by
  no Lambda), written after the checks passed. An addition is proven like `mc-allow.sh` below, keeping the other
  controllers' entries during the deny check; a removal is proven from the removed controller
  (`mission-control/verify.sh revoked`: 403 with and without credentials). When `detach` removes the last entry
  (a hub whose deployments were made without `--allow-cidr`, or its last controller), the hub is closed instead:
  the allowlist is mandatory, so it then holds only `192.0.2.1/32`, from TEST-NET-1 (RFC 5737), which is never
  routed, and nobody can reach the hub. `detach` logs this and the command that reopens it: `allow --add <your
  /32> [--add <H>/32] ... --ssh-host USER@<H>`, where H is a host you reach over SSH whose address is on the new
  list and is not the host the command runs on (the allowed checks run from H, the deny check from here); an
  `attach` reopens it too. Either drops the placeholder. `up` without `--allow-cidr` logs that the dashboard is
  then reachable only from the attached controllers unless the hub already lists your address.
- **Concurrent allowlist changes.** `attach`, `allow` and `detach` hold `admin/allowlist.lock` in the hub bucket
  while they change the list, waiting up to `MC_HUB_LOCK_WAIT_S` (default 1,800 s) for another holder, and write
  `admin/allowlist.txt` only over the version they read; a change made meanwhile without the lock fails the command
  (compare with `mc-hub.sh status` and run `allow` again). The AWS CLI needs S3 conditional writes (`s3api
  put-object --if-match`). A killed command can leave the lock: the error names its holder, and once that command no
  longer runs, `aws s3 rm s3://obench-mc-hub-<account>/admin/allowlist.lock` releases it.
- **Allowlist (a per-deployment stack).** `deploy/mc-allow.sh --campaign-id <id> --cidrs-file <file> --ssh-key <state>/keys/obench-<id>-ctl.pem
  --ssh-host ubuntu@<controller> --known-hosts <state>/known_hosts --profile P` (one CIDR per line, `#` comments)
  replaces the list, redeploys the API stage and proves the denial again (below); it fails loudly when a denial does
  not hold.
- **The deny proof runs once (D-198).** After a stack or allowlist change that drops the address of the host running
  the command (on every `attach` and every `allow` with operator entries, see below), API Gateway keeps serving the
  old resource policy for a while after the stage deployment, and the old list still admits that host. So
  `mc-up.sh` and `mc-allow.sh` first send anonymous requests only (`mission-control/verify.sh outside`), every
  `MC_GATE_POLL_S` (10) s, until `MC_GATE_SETTLE_PASSES` (3) in a row get the resource policy's 403 (at most
  `MC_GATE_POLL_N` = 18); the log shows `the new allowlist is not served yet: anonymous probe N of 18 got HTTP 401`
  while the old policy is served and `the new allowlist is served: 3 anonymous probes in a row got its 403`. Then
  `verify.sh deny` runs once. A failed proof, a list not served after the probes, or content to an anonymous request
  stops the command (`MC-UP=refused`, `MC-ALLOW=refused`) before anything is uploaded or the next list applied, and
  is not retried: look at the checks it printed before running it again. After such a refusal the stack keeps the
  narrower list it was given (the controllers' entries) and `admin/allowlist.txt` is unchanged; the next `attach` or
  `allow` applies the kept list again.
- **Your own address on the allowlist.** The deny check ("an address outside the allowlist gets 403") runs from the
  host that runs `up`, `mc-up.sh` or `mc-allow.sh`; the allowed checks run from the controller. When the list holds
  entries other than the controller's, for example your browser address, which your shell may share, or every address
  of a NAT pool your shell leaves through, the scripts deploy or apply the controller's entries alone first, prove the
  denial and the allowlisted host's checks on them, then add the other entries. When this host's address
  (`https://checkip.amazonaws.com`, or `OBENCH_PROBE_IP`) is on the final list, `mc-allow.sh` also checks that it now
  gets the authorizer's 401 (`verify.sh listed`). A list without the controller's address is refused (`up` always
  adds it). The deny check can be repeated
  later from any address outside the list. Every other stack parameter keeps its value (`UsePreviousValue`), `ControlsEnabled` included; a test
  checks that the update names every template parameter.
- **Run controls.** Off by default; `up --controls true` writes the engine's `commands_s3` (the hub's
  `commands/<deployment>-<campaign>/`) and, when it creates the hub, sets `ControlsEnabled=true` (an existing hub
  keeps its setting: `mc-hub.sh attach ... --controls true` changes it). The publisher keeps
  `data/<key>/controls.json` while the engine reads that prefix; the commands function refuses (409) a campaign
  without it, so an ended campaign, or one whose engine does not read the hub, shows "controls off". The controls are start, hold, release, stop, restart, run one test (quick jobs only),
  lease, unlease and teardown (the job id typed again). The engine validates every command again and records it in
  the audit log, which the dashboard shows. `mission-control/verify-controls.sh` checks the commands endpoint.
- **What it shows.** Progress and ETA with its basis, a timeline per job, a test x run matrix with a panel per unit
  (what the test measures, its exact requests, answers, gates, attempts and failures), each finished run's full
  report in a sandboxed frame, events and the audit log. Every panel shows the time its data is from and greys out
  when that is older than 2 poll intervals ([design.md](design.md) section 9.1).
- **Tunnel mode.** `deploy/mc.sh --ssh-key <state>/keys/obench-<id>-ctl.pem --ssh-host ubuntu@<controller>
  --known-hosts <state>/known_hosts` and open `http://127.0.0.1:8766/`. The same dashboard served on the controller's
  loopback; its controls write to the engine's local inbox. Nothing is exposed beyond the SSH connection, so it works
  without an allowlist entry.
- **Publisher code.** The publisher does not run from the engine's code tree. `deploy/mc-up.sh` (step 3) copies
  `harness/obench/mc/{publish,explain,truthcheck,tunnel_server}.py` and `harness/obench/campaign/status.py` from the
  checkout it runs in to `/opt/obench-mc/` on the controller (`infra/mission-control/publisher-install.sh`), with the
  obench modules publish.py imports as the package `obench_mc_lib` (`tools/mc_publisher_lib.py`, D-192), and the
  `obench-mc-publisher`, `obench-mc-tunnel` and `obench-mc-truth` units run that copy. Installing new code in
  `/opt/obench-campaign/src` changes the engine only. To update the publisher, run `deploy/mc-up.sh` again from a
  checkout of the new code with the arguments `up` used and `--app <state>/build/app-dist.tgz` (the app `up` built;
  rebuild it with `infra/mission-control/build.sh` when `mission-control/` changed). It runs the deny checks again,
  replaces the files, restarts the units and runs the allow check. The dashboard's data is rebuilt from the engine's
  files on the first cycle.
- **Reports.** A quick job lists one report per tier and test group; a round job lists its run's archived report once
  the conductor has archived, with the tier of the job's dataset in the campaign spec.

## 7. Regenerating and verifying the data

The scrubbed seed tables are committed (`generator/seed/v4/u200/` for tiers XS, S and M, D-164, D-167;
`generator/seed/v3/u200/` for the v3 datasets; `generator/seed/v3/u50/` for the G-15 sample). [data-generation.md](data-generation.md) section 10 gives the commands; in short, from a clone:

```bash
python3 -m venv venv && venv/bin/pip install 'pyarrow==18.1.0' 'numpy==2.1.3'   # the versions samples/v5 records
cd generator && (cd seed/v4/u200 && sha256sum -c SHA256SUMS)
../venv/bin/python -m obgen.cli generate --seed-dir seed/v4/u200 --out ../out/XS --tier XS --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v4/u200 --dir ../out/XS --workers 4
cmp ../out/XS/manifest.json ../samples/v5/XS.manifest.json && echo identical   # the pin of the XS specs (D-164)
```

- Byte identity of the Parquet files needs the `pyarrow` and `numpy` versions recorded in the manifest
  (`manifest.json` keys `pyarrow`, `numpy`). With other versions the files differ in bytes and SHA-256 while the
  per-signal row counts and checksums in the manifest stay equal; then compare those with `obgen check` and the
  row check values (`rowcheck-v1.json`), not the file hashes.
- `obgen check` verifies invariants I-1..I-6 and writes `pools.json`; it fails on any problem.
- On the engines, gate G-03 runs the row check after every load (D-138): per index or table, the row count per
  (service, day, severity number) of the logs and per (service, day, status code) of the spans, distinct trace ids
  and the body-length and duration totals must equal the values computed from the Parquet files, and no attribute
  key may be left without an OS-OPT field ([data-generation.md](data-generation.md) section 6). A mismatch blocks the
  run before any timing.
- Building the datasets into a bucket of a fresh account uses a temporary host, in one command:
  `tools/regen/build-datasets.sh --bucket <data bucket> --profile P [--tiers "XS S"] [--first-build TIERS]
  [--legacy-v3]`. It starts the builder
  (`tools/regen/builder.py up`), copies the tracked tree, runs `tools/regen/boot.sh` and `SEED=repo regen.sh`, and removes
  the builder on every exit (data-generation.md section 10). `--dataset-root` of `up` then points at that bucket.
  - **Only the tiers a smoke or quick campaign needs (XS and S, the default):** an `r8g.8xlarge` builder with 150 GB,
    about 20 to 30 minutes (XS 10M and S 100M rows per signal, D-123), and nothing needs a seed or pilot bucket. Every
    tier goes from seed v4 to `datasets/v5/<tier>/42/` (D-164, D-167). It also writes the G-15 sample (100k rows) to
    `samples/v3/XS-sortbug-repro/`, which the smoke, quick and P0 specs copy. `regen.sh` uploads a tier only when
    its manifest equals the repository's reference (`samples/v5/<tier>.manifest.json`) and the prefix holds no other
    manifest, so a pinned prefix never gets other bytes. Each such tier is generated in a venv with the numpy and
    pyarrow versions its reference records (one venv per version pair; the Parquet bytes match only with the same
    versions), and a reference without them is refused.
  - **First build of a tier** (no `samples/v5/<tier>.manifest.json` yet): name it with `--first-build <tier>`; without
    it the script refuses the tier, and it refuses `--first-build` for a tier that has a reference. The tier is
    generated with the numpy and pyarrow pair both `samples/v5/XS` and `samples/v5/S` record (2.1.3 and 18.1.0), so
    every v5 tier shares one pair, and goes only to a prefix with no other manifest. The script then copies its
    manifest, pools and check to `samples/v5/` and ends with `DATASETS=new`: commit them and paste the printed pins
    (`STATE/logs/spec-pins.yaml`) into the specs (`up` refuses a spec with an `unbuilt` pin). Tier M v5 was built this
    way (`--tiers M --first-build M`, D-167).
  - **Tier M** (`--tiers M`) uses an `r8g.48xlarge` with 800 GB (64+ vCPU and about 140 GB of disk are needed) and
    also builds M's pre-built bulk bodies into `datasets/v5/M/42/os-bulk/` (`--no-prebuilt` skips them): with
    192 workers about 40 minutes (generate 3.5 min, check 10 min, upload 10.5 min, bodies 12 min, D-167).
  - **Legacy v3 builds** (`--legacy-v3 --tiers "M S"`): seed v3 to `datasets/v3/<tier>/42/`, compared with
    `samples/M.manifest.json` and `samples/S.manifest.json` (numpy 2.5.4, pyarrow 26.0.1), tier S with the v3 volumes
    (10M rows per signal); M's bodies go to `datasets/v3/M/42/os-bulk/`. Both reproduce their v3 manifests byte for
    byte (D-167).
- **Tier M pre-built bodies must match the tree's document code.** The loader refuses any bodies whose `code` hash
  (osdocs.py, placement.py, prebuilt.py, osmapping.py and both layouts' index bodies) differs from the tree's.
  `campaigns/p0-m-v2.yaml` pins the typed bodies `build-datasets.sh` built with tier M v5 (`datasets/v5/M/42/os-bulk`,
  D-167), which D-266 and D-273 made stale; `campaigns/p1-os39.yaml` pins the bodies built for them
  (`datasets/v5/M/42/os-bulk-d273`); `campaigns/full-m-v1.yaml` still pins v3 bodies of retired layouts. After a
  change to the document code,
  rebuild them before a tier M round loads with them (the `sweep-pb` loader setting). On a host with the tier M Parquet files (the builder, or a
  client with `datasets.M` in its env). A client's host role may write only `runs/<run>/` of the data bucket, so on a
  client build without `--s3` and upload `pb/` with credentials that may write the bucket's `datasets/` prefix (the
  controller's role, or the operator's); `--s3` works where the host may write the prefix (the builder):

  ```bash
  cd ~/obench/harness
  printf '{"kind":"aws","region":"us-west-2","datasets":{"M":{"manifest":"%s","root":"%s"}}}\n' \
    "$M/manifest.json" "$M" > env-pb.json                       # M = the local tier M dataset directory
  for k in 0 1 2 3; do                                          # parts may run on several hosts at once
    $PY -m obench.loaders.prebuilt build --env env-pb.json --tier M --targets logs,spans --part $k/4 \
      --out pb --procs 30 --bulk-mb 10 --s3 s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/
  done
  $PY -m obench.loaders.prebuilt merge --parts pb --out pb/manifest.json --expect-parts 4
  aws s3 cp --sse AES256 pb/manifest.json s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/manifest.json
  sha256sum pb/manifest.json
  python -m obench.campaign.dsmark --src s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/ --pinned <the sha256 above> \
    --region <the bucket's region>
  ```

  `dsmark` (D-277) writes the ready marker `_VERIFIED` only when the manifest equals the pin, every manifest file is
  there with its size and the bodies' `code` is the tree's (the check tools/regen makes before its own marker); the
  dataset preflight of `up` and the engine refuse a set without a marker. Then pin the new set in the spec:
  `dataset.prebuilt.M: {prefix: datasets/v5/M/42/os-bulk-v2, manifest_sha256: <the sha256 above>}`. Building needs about 30 processes for some hours; until the pin is replaced, run tier M
  with the Parquet loader setting only (`loader_from: [sweep]`).

## 8. Checks

`tools/check_all.sh [--skip-app]` runs every check and exits 0 only when all pass. It needs Python 3.11+ with the
harness and generator requirements, cfn-lint, shellcheck, npm (Node 20+), git, the AWS CLI (some tests run it with
fake credentials and no network) and ssh-keygen; the tools can be set with `PY`, `CFN_LINT`, `SHELLCHECK` and `NPM`.
Run it on a build host, not on a small workstation, and keep its output in a file: `tools/check_all.sh > check.log
2>&1; echo rc=$?`.

| Check | Covers |
|---|---|
| harness | `harness/tests`: catalog rendering, equivalence rules on hand-made answers, plan selection, conductor states, gates, saturation and knee search, drivers on fake backends, campaign engine and commands, Mission Control publisher, replay and Lambda, report build, redaction, key material, deploy script help |
| generator | `generator/tests`: determinism over worker counts, invariants, scrub of capture-host values |
| regen | `tools/regen/test_purge_v2.py` |
| appendix | `tools/workloads_appendix.py --check`: the workloads appendix equals what the catalog, plans and schemas generate |
| app | the Mission Control app: `npm ci`, typecheck, build (in a scratch copy) |
| cfn-lint | `infra/campaign/base.yaml`, `infra/mission-control/template.yaml` |
| shellcheck | every `*.sh` under `deploy/`, `infra/`, `tools/` and `mission-control/` at warning level |

Without AWS: `obench plan <plan>` lists the steps of any plan and selection, `obench run --plan <plan> --dry-run
--env fake --out <dir>` renders every query text, and `obench run --plan plans/quick.yaml --tier XS --round-index 1
--env fake --runs <dir>` runs the conductor against fake backends and writes a complete run folder and report.

## 9. Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| OS-OPT requests fail with HTTP 403 `Signature expired` under load | a SigV4 signature is valid for 5 minutes; a request signed when it was queued can wait longer than that for an in-flight slot when the domain pushes back | the driver signs right before the send, after the request holds its slot (D-79); a client of your own must do the same |
| a load ends with more rows than the manifest; G-03 fails | a `_bulk` with auto-generated ids was re-sent after an ambiguous outcome (no response, timeout, 502/503/504) that had in fact been applied | ambiguous requests are resolved by checking, never re-sent blindly (D-69); a failed row check blocks the run: drop the targets and load again (`restart-<job>@<tag>`) |
| G-04 fails on ClickHouse after a load or a phase | background merges and mutations are normal after inserts | after a phase, G-04 on ClickHouse only checks that every node answers and records running merges as evidence (D-68); a fail means a node did not answer: check the host and `clickhouse-server` |
| a sweep, hold or peak unit fails "not saturated: client limit" | the driver's own scheduling lag over the measured requests (warm-up excluded, D-82) or the client CPU passed its limit before the system saturated | the test needs more driver processes or clients (D-75, D-77); the slot wait with every slot taken is the system's backpressure and is not counted as client lag (D-76); a unit failed this way keeps its measurements |
| a sweep step above the knee reads "not measured: driver stall", or a step `<step>-rerun` appears | one driver process stopped sending for 0.5 s or more with its requests overdue (D-108); the sweep ran that step once more and judged the rerun | nothing when the rerun saturated; when the rerun met the target at the top of the sweep, the D-77 ramp went on above it (`ramp.resumed_after`); when the rerun read the same, the unit failed with both attempts in `result.json` (`superseded`, `rerun_of`, `driver_stall` with the process, client and window) |
| a sweep finds no knee | the planned steps start above the system's limit, or the p99 target lies below the single-query latency of the mix's slowest queries | the two-sided search steps down from a saturated first step (D-79); a target must lie above single-query latency (D-80) |
| a hold or peak unit fails right after a failed sweep | the hold and the peak start from the sweep's knee and first saturated step | the cause is "no knee to hold"; fix the sweep and rerun all three |
| an answer check marks equal answers as a mismatch | the rule compares columns that may legitimately differ (a sample row of a group) | compare the named key columns only (`topn_ties` with `compare`, D-81) and re-score from the archive with `obench.revalidate` |
| the controller stops writing status; engine restarts in a loop; the dashboard shows empty explanations | the controller's root disk is full (results copied through the controller, the cross-account archive mirror, large logs) | `df -h /` on the controller; remove local copies under `/opt/obench-campaign/mirror/` that are already in the central prefix; grow the root volume before large archives cross accounts; then `sudo systemctl restart obench-mc-publisher` so the dashboard files truncated while the disk was full are written again |
| a merged report fails with `unrecognized arguments` at the end of a campaign | the report ran from an older code tree than the one that wrote the runs; report options arrive with the tests that need them (`--val` with TC-VAL-02) | run `obench report --campaign ... --post ... --val ...` from the same tree as the runs (the engine's `src`). An end-of-run script should check its report command with `--help` when it starts, and should not keep a stack for the report: once the archive is checked and copied, tear the stack down and build the report from the archive later |
| the campaign's merged report is missing after every job ended | `campaign_report` in the campaign state says why: `failed` with the step (sizing: a run folder has no objects in S3 or the disk is short even of the files the report reads; building: the tail of `obench report`'s output; over its budget) or no record (the spec has no round jobs) | read `<home>/campaign-report/<dir>/build.log` and `progress.json`, fix the cause, then `obench campaign report --bindings <home>/bindings.yaml` (section 6.2); raise `report_budget_s` in the bindings for a larger campaign |
| the merged report is named `<campaign>-partial` | a job ended halted, failed_deploy or rejected, or one of its runs has failed units that are not test results | rerun or restart the job; when it ends the engine builds `<campaign>` (the job set changed) and Mission Control shows it first |
| ClickHouse install fails at bootstrap with HTTP 504 | GitHub release downloads can fail from a region while the rest of GitHub works | the bootstrap falls back to ClickHouse's own package repository for the same release files and `.sha512` files and records the source in `ch-source.txt` |
| `down` or a teardown reports `teardown_unverified` | a describe call failed (for example expired credentials) instead of answering not-found | renew the credentials and run `down` again; only not-found counts as gone |
| the dashboard answers 403 | your address is not in the allowlist | add it with `deploy/mc-allow.sh` (IPv4 /24 to /32), or use tunnel mode |
| the dashboard's controls disappeared after a stack change | a CloudFormation update that does not name a parameter resets it to its default (`ControlsEnabled` = `false`) | `deploy/mc-allow.sh` names every parameter; after any other update check the stack parameters and set the controls again with `deploy/mc-up.sh ... --controls true` |
| a command from the dashboard shows "rejected" in the audit log | the engine checks every command again (allowlist, target, job state, nonce, age under 1 h) | read the reason in the audit log; run-test applies to quick jobs only |
| SSH to a new controller or client times out | new public addresses are not reachable from networks that allow only known destinations | set `OBENCH_SSH_PROXY` to an SSH ProxyCommand through a host that can reach them and add its address with `--ssh-cidr` |
| a unit is shown `unknown` | its conductor's heartbeat is older than 2 poll intervals | check the conductor process and `~/runs/<run id>.log` on client A; the engine resumes a halted run once automatically |
| units fail with `OSError: [Errno 24] Too many open files` or many requests fail with `EMFILE` | the process's soft open-file limit (often 1,024) is lower than the sockets a large dashboard or open-loop step needs, plus the conductor's pipes | obench raises its own limit to 65,536 (D-85); for processes started over ssh also set it for the login sessions of both clients (`/etc/security/limits.d/`), then rerun the failed units with `obench rerun --reason` |
| a run halts a second time and the engine does not resume it | after one automatic resume a second halt is final for the engine; a halt on the failed-units rule is not resumed at all (a resume does not rerun failed units) | rerun the failed units on the same load (`obench rerun <run id> <unit> --reason ...`, the earlier attempts are labelled superseded), then resume the conductor with the job's own run script (`RESUME=--resume`); the engine follows the job again only after its job record is set back to running, with the engine stopped between two polls and the state file backed up |
| an alert `memory` names a conductor "OVER the 80% guard", or progress.json shows `memory.over` | the conductor process on client A holds more than the guard's share of the host's memory (D-110); the kernel kills it when the host runs out | read the trend in `run_status.py campaign` (line `memory`, with the peak) or `~/runs/<run>/progress.json`; a reading that keeps growing across steps is a leak of request records: let the running unit end if it can, and plan a code fix and `campaign rerun`; the guard itself changes nothing |
| an alert `oom`, the job shows `ooms`, or `~/runs/<run>.done` holds `EXIT=137` | the kernel's OOM killer stopped the conductor (D-110); `ooms` records the units that ran and the last memory reading | the first kill is resumed once automatically; check the memory reading before it. A second kill of the same unit halts the job with "out of memory" and is not resumed: install a code fix in the engine and use `campaign rerun`, which installs the engine's tree on both clients before it reruns the units |
| `run_status.py campaign` lists `run <conductor run> (post) unit ... failed` for a job whose current run shows no failure | a unit of a post-plan (or of the main plan) failed while its step still ran, or before its conductor was killed; the status reads every unit end from the conductor's events | treat it as a failed unit of the job: read it with `run_status.py units <stack-run>` and recover with `campaign rerun` |
| a job shows `recovering` in Mission Control and its rerun units show `running` with their own counters | the job reruns failed units on its loaded data (engine phase `rerunning`, `campaign rerun`); the publisher shows the engine's live rerun record over the previous attempt, and each rerun unit writes `<attempt>/live.json` | nothing; the job resumes its conductor when every rerun unit ends `done`, or goes back to `halted` with the reason |
| a TC-CON-05 or TC-HOLD-01 unit fails `stream sender <k> stalled again after its restart`, steps are invalid with `client: stream sender stalled`, a TC-MIX-01 or TC-FRS-01 unit is invalid with `measurement invalid: client: stream sender stalled`, a TC-HOLD-01 level is invalid with the same reason, or the ingest shows `stalls` / `senders_down` | an ingest sender process answered no bulk for the stall time (D-111, default 70 s); the conductor dumped its stacks, terminated it and restarted it once; a second stall fails the level | read `stream-<system>-child<k>[-r1].traceback.txt` in the unit's attempt directory: the innermost frames name the call that blocked (also in `child_errors` of `stream-<system>.json`). A single recovered stall costs TC-CON-05 only the steps it overlapped; a TC-HOLD-01 level it overlapped is not sustained, the levels below a level that met its target never ran, and the hold is not scored, so read the hold's steps before its label. Rerun the unit (`campaign rerun`) when it failed or is invalid, and file the traceback with the finding |
| after `campaign rerun` or `--resume`, a step runs again whose units had already ended `done` (new attempts of units that passed, including the unit the rerun just passed) | the conductor was killed inside the step (`EXIT=137`), so the step record stayed `running`; code without D-112 reruns every unit of such a step | the resume keeps the units whose latest attempt ended done and runs only the others, or closes the step when all are done (event `step_closed`, `resumed_from_attempts` in the step record; D-112). With older code on the clients, install the fix in the engine before the rerun (section 5.3a): the rerun installs the engine's tree on both clients first |
| after a conductor was killed, client A stays busy and the engine refuses a rerun with `clients not idle`; `ps` shows `multiprocessing.spawn` processes whose parent is 1 | stream sender processes of an ingest stream (TC-CON-05, TC-HOLD-01) outlived their SIGKILLed parent and keep posting bulks to the system | a sender ends within 0.5 s of its parent's death (exit code 3) and stops posting at its next batch. Senders of older code must be stopped by hand on the client (only the orphaned `multiprocessing.spawn` processes with parent 1, never a live conductor's); then request the rerun again |
| after a conductor was killed, `ps` on either client shows `obench.drivers.olproc worker` or `obench.remote` processes of its run | driver workers of code without the stdin guard, or a unit run on client B (no guard of its own), outlived the conductor and keep sending their step's schedule beside the resumed step (D-97) | a driver worker exits (code 75) when its conductor dies: the conductor's pipe on its stdin reaches EOF, which ssh forwards to a worker on client B. Before an automatic resume the engine ends every process whose arguments name the killed run (`/runs/<run>/` or `--run-id <run>`) on both clients, and raises an alert `leftovers` when one survives SIGKILL or the cleanup fails; before a manual `--resume`, stop such processes by hand |
| a TC-ING-01 target shows time to settled "not measured: the conductor was killed before the settle watch ended" | the settle watch is a thread of the conductor and died with it after the unit ended done; the resume or `obench rerun` kept the unit (D-112) and set result.json `settle_watch` to `lost` | nothing: a watch started later would overstate the time; time to settled is reported, not scored (TC-ING-01) |
| a long hold or ingest unit is killed (`EXIT=137`) after its last level, while its saturation record is built | the saturation telemetry built a Python row for every row of `os_nodes_stats.parquet` (one per node, metric and second: about 40M rows, about 16 GB, for a 5 h hold) | the telemetry reads only the node metrics it uses (`os.cpu.percent`, `thread_pool.search.*`, about 1.5% of the file), filtered in Arrow batch by batch; with older code, install the fix in the engine and `campaign rerun` the unit (D-110) |

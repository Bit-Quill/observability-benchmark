# Operations: deploy, run, rerun, read results

This guide gives the steps to reproduce the published run, run or rerun a test by hand, read the results and
recover from a failure. It assumes a clone of this repository and an AWS account. [design.md](design.md) describes
how the system is built, [architecture.md](architecture.md) where each part runs, and [glossary.md](glossary.md)
defines the labels (stack, job, campaign, round, unit, conductor, OS-OPT, CH).

Try a command without AWS first where you can: every script has `--help`, and `obench plan`, `obench run --dry-run`
and `obench run --env fake` need no account (section 8). In this guide, `obench` means `python -m obench.cli`, run
from `harness/`.

## 1. Where things run

| Place | What is there | How to reach it |
|---|---|---|
| Operator workstation | the clone, `deploy/*.sh`, the state directory `~/.obench/<campaign-id>/` (`bindings.yaml`, `keys/obench-<campaign-id>-ctl.pem`, `known_hosts`, a venv, `verify-empty*.json`) | - |
| Controller (one `c7g.large` EC2 host) | the campaign engine and the Mission Control publisher; `/opt/obench-campaign/`: code `src/`, venv `venv/`, `bindings.yaml`, `state/campaign-state.json`, `www/campaign-status.json`, `www/reports/`, `logs/engine.log`, `stacks/<stack-run>/` (`env.json`, `known_hosts`), `keys/`, added campaigns `instances/<name>/` | `ssh -i ~/.obench/<id>/keys/obench-<id>-ctl.pem -o UserKnownHostsFile=~/.obench/<id>/known_hosts ubuntu@<controller address>` (`up` prints the address) |
| Client A of a stack | the conductor; code `~/obench/`, venv `/opt/obench/venv`, run env `~/run/env-run.json`, datasets `/opt/obench/data/`, run folders `~/runs/<run>/`, conductor log `~/runs/<run>.log`, exit marker `~/runs/<run>.done` | from the controller: `ssh -F /dev/null -i /opt/obench-campaign/keys/obench-<stack-run>.pem -o UserKnownHostsFile=/opt/obench-campaign/stacks/<stack-run>/known_hosts ubuntu@<clients[0].public_ip in env.json>` |
| Client B, ClickHouse hosts, OS-OPT domain | the second client (same paths), 3 ClickHouse nodes, the managed domain | from client A with the key `/opt/obench/keys/intra` and the `private_ip` values in `~/run/env-run.json`; the domain only by signed HTTPS from the clients |
| Data bucket (one per account) | the datasets `up` copied, run archives `runs/<stack-run>/conductor/<run>/`, the campaign mirror `runs/<campaign-id>/<stack-run>/` | `aws s3 ls --profile <profile> s3://<data bucket>/runs/` |

Names:

- A stack run id is `<campaign-id>` followed by the spec's stack name in lower case (`demo1` and `XA` give
  `demo1xa`). It has at most 12 characters, so keep the campaign id short.
- The engine names a conductor run `<stack-run>-<job>` for the first attempt and `<stack-run>-<job>-a<n>` for
  attempt n.

## 2. Prerequisites

| Need | Detail |
|---|---|
| Tools on the workstation | AWS CLI v2 (with S3 conditional writes, `s3api put-object --if-match`), Python 3.9+, git, ssh, scp, tar and curl. `deploy/*.sh` install their own boto3 and PyYAML into a venv in the state directory |
| AWS profile | an administrator profile for the account (`<profile>`), and one for each extra account |
| Region and AZ ID | the published specs run in `eu-west-1`, AZ ID `euw1-az2`, with a default subnet in it (or pass `--subnet`). The AZ ID, not the AZ name, fixes the physical zone across accounts |
| On-demand vCPU quota `L-1216C47A` | see below |
| Elastic IP quota `L-0263D0A3` | `up` allocates one address for the controller and one for the temporary dashboard build host when it creates the Mission Control hub. The default quota of 5 is enough unless the region uses others |
| Datasets | the tiers, the pre-built bodies and the samples the spec names, in a bucket you can read (section 4.1, section 7) |
| Your addresses | your SSH source address as a /32 (`--ssh-cidr`) and your browser address for the dashboard (`--allow-cidr`, IPv4 /24 to /32) |
| Outbound SSH | the workstation must reach new public addresses on port 22. If your network allows only known destinations, set `OBENCH_SSH_PROXY` to an ssh ProxyCommand through a host that can reach them and add that host's address with `--ssh-cidr` |
| OpenSearch service-linked role | `obench.env deploy` creates `AWSServiceRoleForAmazonOpenSearchService` when it is missing. If an account policy denies that, create it once: `aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com` |

**vCPU quota.** The preflight of `up` and `campaign-add` needs `vCPU per stack x stacks up at once + reserve` free.
Free vCPU is the quota minus the vCPU of every pending or running instance in the region, other work included.
OpenSearch domains do not count against this quota.

| Item | vCPU |
|---|---|
| One stack of topology `headline-v2-euw1`: 3 x `r8g.4xlarge` + 2 x `c7g.8xlarge` | 112 |
| W1 campaign `p1-os39-np2` with `up`: 5 stacks at once + 8 (controller 2, dashboard build host 4, spare 2) | 568 |
| W2 campaign `p1-os39-np2-w2` with `campaign-add --new-stack`: 3 stacks at once + the account's `reserve_vcpu` (4) | 340 |
| Both campaigns at once: W1's stacks and the controller in use (562) + W2's need | 902 |

Check the quota and request an increase before `up`. The default is often 32 or less. A request can show as closed
before the new value is in effect, so read the value again:

```bash
aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A --region eu-west-1 --profile <profile>
aws service-quotas request-service-quota-increase --service-code ec2 --quota-code L-1216C47A \
    --desired-value 902 --region eu-west-1 --profile <profile>
```

`--keep-free-vcpu N` makes the preflight keep N more vCPU free for other work. A job that does not fit waits in
`queued`.

## 3. Deploy and tear down

### 3.1 Deploy a controller and start its campaign

```bash
./deploy/up.sh --profile <profile> --campaign-id <id> --spec campaigns/<spec>.yaml \
    --region eu-west-1 --az-id euw1-az2 --ssh-cidr <your-ip>/32 --dataset-root s3://<dataset bucket>/ \
    [--allow-cidr <browser-ip>/32] [--controls true] [--no-start] > up-<id>.log 2>&1; echo rc=$?
```

- `--spec` is required. `deploy/up.sh --help` and `skills/obench-run/references/up-options.md` list every option.
- `up` does not read the region from the spec. Pass `--region` and `--az-id` with the spec's `region` and
  `pins.az_id`; the defaults are `us-west-2` and `usw2-az2`.
- With the Mission Control hub (the default), `<id>` has 2 to 21 lowercase letters and digits and no `-`.

`up` runs a preflight (identity, AZ ID, subnet, vCPU and Elastic IP arithmetic, the dataset check), then logs 7
steps:

| Step | What | About |
|---|---|---|
| `[1/7]` | base stack: data bucket and the controller's Elastic IP | 1 min |
| `[2/7]` | controller: role, security group, key, instance | 1 min |
| `[3/7]` | code, bindings and bootstrap | 1 min |
| `[4/7]` | dataset copy into the data bucket, every file checked against its manifest and the manifest against the spec's pin | minutes; tier M and its bodies take longest |
| `[5/7]` | Mission Control (section 6.4) | 3 to 6 min |
| `[6/7]` | engine started (skipped with `--no-start`) | 20 s |
| `[7/7]` | `UP=ok`, the dashboard URL and user, the command that reads the password, the command that reads the engine status | |

`up` never prints the password; run the printed command yourself. If `up` fails, fix the cause and run the same
command again: it continues from what exists.

### 3.2 Add an account

```bash
./deploy/account-add.sh --profile <profile> --campaign-id <id> --account-profile b=<profile of the extra account>
```

It creates a private data bucket and a role in the extra account that only the controller's role may assume, and
adds the account to the bindings. A spec's jobs can then place stacks there. Pass every `--account-profile` to
`down` again.

### 3.3 Stop and start a deployment

The stack hosts stop at the TTL (section 3.4). To bring a stopped deployment back:

```bash
./deploy/start.sh --profile <profile> --campaign-id <id> [--stacks <run>,<run> | --stacks all]
```

It starts the controller on its Elastic IP and, for each listed stack, runs `obench env start` on the controller:
the stack's hosts start, their new public addresses go into `env.json` and its S3 copy, and the stack's
`known_hosts` is refreshed. `--stacks all` takes every stack of the controller that is not torn down. Without
`--stacks` only the controller starts. Engine units that were enabled start with the controller, so stop them first
if their jobs must not run. A stack stopped at its TTL needs `obench extend` (section 3.4) right after the start, or
the schedules stop it again.

### 3.4 TTL and cost

`--ttl` (default: now + 60 days) is the `TTL` tag of everything `up` creates and the TTL of the stacks the engine
deploys. On each stack one schedule stops the EC2 hosts at the TTL and a second one deletes the OS-OPT domain 12
hours later, because a domain cannot be stopped ([design.md](design.md) section 6). Move both on the controller:

```bash
cd /opt/obench-campaign/src/harness
/opt/obench-campaign/venv/bin/python -m obench.cli extend --env /opt/obench-campaign/stacks/<run>/env.json \
    --ttl 2027-02-01T00:00:00Z
```

Nothing deletes the controller at its TTL. A stack kept after its round (`teardown: false`, as in the published
specs) costs the same per hour as one that runs tests. List prices are in [test-plan.md](test-plan.md) section 12;
the campaign status shows each job's spend at list price.

### 3.5 Tear down

```bash
./deploy/down.sh --profile <profile> --campaign-id <id> [--account-profile b=<profile>] > down-<id>.log 2>&1; echo rc=$?
```

`down` stops the engine, tears down and verifies every stack with an `env.json` in the controller's `stacks/`
(those of added campaigns included), detaches the controller from the Mission Control hub (a last publish marks its
campaigns ended and keeps their documents in the hub), removes the controller and the base stack with the data
bucket, then checks that every resource named for the deployment answers not-found in every account. Success is
`DOWN=ok verified empty` and `verify-empty.json` in the state directory. Copy what you want to keep from the data
bucket first (section 6.1). `down` never deletes the hub. Renew your credentials before you run it: a describe call
that fails counts as unknown, not gone. Run it again after any other result.

## 4. Campaigns

A campaign spec (`campaigns/<spec>.yaml`) lists the jobs, their stacks, plans and dependencies, the version pins and
the dataset pins. To print the jobs without AWS, run from `harness/`:

```bash
python -m obench.cli campaign plan --spec ../campaigns/p1-os39-np2.yaml
```

The engine on the controller steps every job through its phases ([design.md](design.md) section 9) and writes
`www/campaign-status.json`.

### 4.1 Reproduce the published run

The published run is two campaigns in `eu-west-1`, all stacks in AZ ID `euw1-az2`, topology `headline-v2-euw1`:

| Spec | Workload | Jobs (stack, tier, plan) | Estimate |
|---|---|---|---|
| `campaigns/p1-os39-np2.yaml` | W1 | `p1-np2-xs` (XA, XS), `p1-np2-s-a` (SA, S), `p1-np2-s-b` (SB, S), `p1-np2-m-a` (MA, M), `p1-np2-m-b` (MB, M); plans `plans/p1-np2-full-<tier>.yaml`; all five at once | 9 h |
| `campaigns/p1-os39-np2-w2.yaml` | W2 | `p1-np2-w2-xs` (WX), `p1-np2-w2-s` (WS), `p1-np2-w2-m` (WM); plans `plans/w2-<tier>.yaml`; S and M wait for XS and the signal `np2-w2-go` | 7 h |

Every job loads both systems fresh and keeps its stack after the round (`teardown: false`).

**1. Check the pins against what you can get.**

The engine installs ClickHouse `pins.ch_tag` (`v26.10.5.57-stable`) and creates each domain with
`pins.os_engine_version` (`OpenSearch_3.9`). The dataset pins are the SHA-256 of each manifest; `up` refuses a
dataset that differs. The service software is the pin to check first:

- `pins.os_service_software` is `OpenSearch_3_9_R20261119-P2`. A new domain gets the newest build of its engine
  version, which can differ. Gate G-01 then sets the job to `rejected` (alert `g01_mismatch`) and keeps the stack.
- If the pinned build is offered to the domain as an update, update it (section 4.4). If the domain is on a later
  build, the pin cannot be met: a run on that build is a different measurement, so pin the build the alert names in a
  spec of your own.

`python -m obench.cli targets --profile <profile> --region eu-west-1` (read-only) prints the defaults, every spec's
pins, the newest ClickHouse release, the offered OpenSearch versions and each domain's build;
[design.md](design.md) section 4 gives the procedure to move a pin.

**2. Put the datasets in a bucket.** The W1 spec needs, under `--dataset-root`:

| Prefix | What |
|---|---|
| `datasets/v5/XS/42/`, `datasets/v5/S/42/`, `datasets/v5/M/42/` | the W1 tiers, each with `manifest.json` and a ready marker |
| `datasets/v5/M/42/os-bulk-d273/` | the tier M pre-built bodies |
| `samples/v3/XS-sortbug-repro/` | the G-15 sample |

The W2 spec also reads `datasets/w2/v3/<tier>/42/` from the controller's data bucket, and `up` does not copy it.
Section 7 gives the build and copy steps. Check a bucket before `up` (read-only):

```bash
python3 deploy/oneclick.py dataset-check --profile <profile> --spec campaigns/p1-os39-np2.yaml \
    --dataset-root s3://<dataset bucket>/
```

It prints each dataset's manifest SHA-256, ready markers, file count and problems, and exits 0 only when all match.

**3. Deploy the controller and run W1.** Run `up` (section 3.1) with `--spec campaigns/p1-os39-np2.yaml --region
eu-west-1 --az-id euw1-az2`. The spec's stacks are not bound to existing stacks, so the engine deploys all five
itself, checks and prepares them, and starts the five jobs. Then:

- The loader settings are frozen in the spec (`frozen:`, from TC-ING-01 loader sweeps on the same instance types and
  client count; `evidence` names the sweep). Every job's TC-ING-01 loads at them (`loader_from`); tier M also loads
  the pre-built bodies at the `sweep-pb` setting. To measure them again, run a loader sweep (`obench ingest-sweep
  --help`) on a stack of the same topology.
- Every run expects the cluster setting `search.concurrent.max_slice_count` equal to the data nodes' processor count
  (`CPU`: 16 on `or2.4xlarge.search`; AWS documents 2 as the service default, and a new domain holds 2). The
  benchmark sets no cluster setting ([test-plan.md](test-plan.md) section 3.2). If the value differs, the run halts
  before its first unit: set it on the domain (`PUT _cluster/settings` with
  `{"persistent": {"search.concurrent.max_slice_count": 16}}`), then send `restart-<job>@<tag>` (section 4.3).

**4. Copy the W2 data and add the W2 campaign.** Upload the W2 tiers to the controller's data bucket (section 7.3),
then add the campaign on three new stacks:

```bash
./deploy/campaign-add.sh --profile <profile> --campaign-id <id> --region eu-west-1 \
    --spec campaigns/p1-os39-np2-w2.yaml --new-stack WX --new-stack WS --new-stack WM --tree <commit> --wait-s 900
```

`<commit>` is the commit of your checkout that holds the spec. Job `p1-np2-w2-xs` starts on WX. Read its report
(section 6.2), then release S and M on the controller:

```bash
cd /opt/obench-campaign/src/harness
/opt/obench-campaign/venv/bin/python -m obench.cli campaign signal \
    --bindings /opt/obench-campaign/instances/p1-os39-np2-w2/bindings.yaml np2-w2-go --reason "XS report checked"
```

The spec's comments name what to read in the XS report before the release.

**5. Collect the reports.** Each job reports under its own group, and the engine builds one merged report per group
when the group's jobs end: `www/reports/<campaign>-<group>/` in the campaign's home (`/opt/obench-campaign/` for the
controller's campaign, `/opt/obench-campaign/instances/<name>/home/` for an added one), for example
`p1-os39-np2-M-A`. Section 6.2 describes these and the combined page in `results/p1-os39-np2/`.

**Stacks that are already up.** To run either spec on kept stacks of a controller instead, bind them with
`campaign-add --stack` (section 4.2); the spec's comments give the command.

### 4.2 Add a campaign to a running controller

`deploy/campaign-add.sh` adds a campaign as its own engine instance (`obench-campaign@<name>`, `<name>` = the
spec's `name`):

```bash
./deploy/campaign-add.sh --profile <profile> --campaign-id <id> --region <region> --spec campaigns/<spec>.yaml \
    [--stack <name>=<run> ...] [--new-stack <name> ...] [--tree <commit>] [--hold] [--ttl <UTC time>] \
    [--replace] [--keep-free-vcpu N] [--wait-s 600]
```

| Option | Effect |
|---|---|
| `--stack SA=<run>` | binds a stack of the spec to a kept stack of the controller. The engine checks it and never deploys or tears it down |
| `--new-stack SB` | the instance's engine deploys the stack (run id `<id>sb`). A preflight first prints the vCPU, Elastic IP and dataset arithmetic. The stack becomes a kept stack of the controller: a later `--stack` binds it, and `down.sh` and `start.sh` include it |
| `--tree <commit>` | runs the instance from its own code tree, `git archive` of that commit in `/opt/obench-campaign/src-<name>`. Without it the instance runs from the shared tree `/opt/obench-campaign/src`, and installing code there changes every campaign that runs from it |
| `--hold` | every job waits for the signal `<job>-go` |
| `--replace` | stops an instance of the same name and moves its directory aside (nothing is deleted) |

The spec must be the same file in your checkout and in the controller's code tree, and every stack its jobs use
must be given. Before it writes anything, the command refuses a stack another active campaign holds, an unknown or
torn-down run id, the controller's own campaign and a spec of another region (`deploy/oneclick.py` and
`harness/obench/campaign/instance.py` list every check). It ends with `ADD=ok <name>`, or `ADD=fail` (rc 3).

The instance's files are in `/opt/obench-campaign/instances/<name>/` (`bindings.yaml`, `engine.log`, `home/`). Its
signals and commands take `--bindings /opt/obench-campaign/instances/<name>/bindings.yaml`. Mission Control shows
the campaign after the engine's first poll. To stop it, run `sudo systemctl disable --now obench-campaign@<name>`;
its stacks stay up.

### 4.3 Operator signals

Send a signal on the controller (use the instance's bindings for an added campaign):

```bash
cd /opt/obench-campaign/src/harness
/opt/obench-campaign/venv/bin/python -m obench.cli campaign signal --bindings /opt/obench-campaign/bindings.yaml \
    <signal> --reason "<why>"
```

| Signal | Effect |
|---|---|
| `hold-<job>@<tag>`, `hold-all@<tag>` | the engine starts nothing new for the job once nothing of it runs |
| `release-<job>@<tag>`, `release-all@<tag>` | ends a hold; the newest hold or release decides |
| `restart-<job>@<tag>` | for a `running` or `halted` round: stops the conductor and loaders, archives the attempt under `aborted-<n>/`, drops its load targets and starts the round again as attempt n+1 on the current code tree |
| a job's `params.run_signal` (`np2-w2-go`) | releases a job that waits for it |

`<tag>` is any short text that makes the name new, for example the UTC time. A signal name is used once.

### 4.4 Update the service software of kept stacks

Automatic software updates are off on every domain, so a kept stack stays on its build. A newer build shows as
`NewVersion` with `UpdateAvailable` true (`obench targets` lists it). Update with the committed command:

```bash
deploy/os-update.sh --profile <profile> --region <region> --campaign-id <id> \
    --stacks <run>,<run> --to <build> --tree <commit> [--dry-run]
deploy/os-update.sh --profile <profile> --region <region> --campaign-id <id> --stacks <run>,<run> --status
```

Every stack gets a read-only dry run first; the updates start only when all pass, one stack after the other
(`--parallel`: all at once). Each update compares the indices, mappings, settings and data checks before and after,
and fails with rc 4 on a difference outside the allowed list (store bytes, segments, shard placement, setting
defaults, service-owned indices). The log and record are `/opt/obench-campaign/stacks/<run>/software-update-<UTC>.*`;
success is `SOFTWARE_UPDATE=ok rc=0`. Rounds on different builds are not pooled. The repository has no rollback
command (the service keeps one for 15 days: `RollbackServiceSoftwareUpdate`).

### 4.5 External OpenSearch target

A topology with `os.external: true` (`headline-v2-extos`) measures a domain someone else owns: the stack has only the
ClickHouse nodes and the clients, and the run never creates or changes the domain.

1. Write the target file on the workstation only, mode 600: `endpoint`, `region`, `auth: basic`, `user`,
   `password` and `declared` (the hardware the owner states). Never put it in the repository, a spec or a log.
2. Find the closest AZ ID with `deploy/az-probe.sh --profile <profile> --region <region> --url https://<endpoint>
   --auth-file <file with user and password> --ssh-cidr <your-ip>/32 --out azp.json` (one small host per AZ ID; the
   stack is deleted at the end).
3. In the spec, pin `az_id`, `placements`, `os_version` and `os_label`, and no `os_service_software`.
4. Deploy with `deploy/up.sh ... --os-external <target file>`.

The harness refuses every changing request except queries, bulks, `PUT _cluster/settings` and requests on its own
indices. List the domain's indices (`GET _cat/indices`) before the run and keep the list with the run's notes.

## 5. Running tests by hand

The engine starts every conductor itself. You can also run a test by hand on a stack that is up, for example to
repeat one test after a fix.

### 5.1 Before you start

1. Hold the job that owns the stack (`hold-<job>@<tag>`, section 4.3). Wait until `www/campaign-status.json` shows
   the job `held` and no conductor of it runs.
2. Log in to client A (section 1), then `cd ~/obench/harness` and set `PY=/opt/obench/venv/bin/python`.
3. Find the round whose data is loaded: the job's `round` in the spec. `--round-index N` reads the targets round N
   loaded (`round_targets` in `env.json`).

### 5.2 Run one test

```bash
$PY -m obench.cli plan ../plans/p1-np2-full-S.yaml --only TC-SER-01 --round-index 1 --reuse-load    # what would run
nohup $PY -m obench.cli run --plan ../plans/p1-np2-full-S.yaml --only TC-SER-01 --round-index 1 --reuse-load \
    --env ~/run/env-run.json --run-id <stack-run>-manual-ser01 --runs ~/runs > ~/runs/<stack-run>-manual-ser01.log 2>&1 &
```

| Option | Effect |
|---|---|
| `--only` | test ids, comma-separated; `--query` query ids; `--system os\|ch\|cs` one side; `--tier` overrides the plan's tier |
| `--reuse-load` | runs against the loaded data, with no load step. Without it the run loads the round first, which takes hours on tier M |
| `--round-index N` | round N's literal sets and order |
| `--results-from <run>` | a test that reads another run's results (a post-plan) |
| `--no-report` | skips the report at the end |

Use a new run id that says what it is. The conductor archives the run folder to
`s3://<data bucket>/runs/<stack-run>/conductor/<run>/` after every step. Mission Control shows only the engine's
runs: watch a manual run in its log, in `~/runs/<run>/progress.json` or with `$PY -m obench.cli watch <run> --runs
~/runs`. Release the job afterwards (`release-<job>@<tag>`).

### 5.3 Rerun one unit

```bash
$PY -m obench.cli rerun <run> <unit> --env ~/run/env-run.json --runs ~/runs --reason "<why the earlier attempt does not count>"
$PY -m obench.cli report <run> --runs ~/runs
```

`<unit>` is `r<round>-<test>-<os|ch|cs|both>`, for example `r1-TC-SER-01-cs`. The rerun adds attempt `a<k+1>` on the
loaded data, labels every earlier attempt superseded with the reason (nothing is deleted) and archives the run
folder again. Rebuild the report afterwards. To score archived answers again without a query, run `$PY -m
obench.revalidate ~/runs/<run> <unit> --reason "<why>"` (`--dry-run` shows the verdicts first). Repeat a whole round
with `restart-<job>@<tag>`, not by hand.

### 5.4 Recover a halted job on its loaded data

On the controller, from `/opt/obench-campaign/src/harness` (an added campaign: its instance's bindings):

```bash
/opt/obench-campaign/venv/bin/python -m obench.cli campaign rerun --bindings /opt/obench-campaign/bindings.yaml \
    <job> r1-TC-SER-01-os,r1-TC-SER-01-cs --reason "<why>"
```

On its next poll the engine checks that the job is halted or between steps, that no obench process runs on client A
and that both clients are under 10% CPU. Otherwise it refuses with the reason (event `rerun_refused`). It then reruns
the units (the job shows `rerunning`, Mission Control `recovering`) and resumes the conductor when every unit ends
`done`. A unit that does not pass sends the job back to `halted` (event `rerun_failed`).

The reruns use the engine's code tree. When it differs from the clients' tree (the job's `code_hash`), the rerun
first installs it on both clients and keeps the data. To test a fix on a loaded stack:

1. Run the checks on the fix (section 8).
2. Wait until `www/campaign-status.json` changes, stop the engine unit (`obench-campaign.service`, or
   `obench-campaign@<name>` for an added campaign) and back up `state/campaign-state.json`.
3. Install the new tree as the bindings' `src`, keep the old one beside it, and start the unit. `logs/engine.log`
   shows `engine started` with the new tree hash.
4. Send the rerun. Its `rerun_started` event names the installed tree.

To roll back, restore the old tree and the state backup the same way. `rerun_refresh_code: false` in the bindings
keeps the clients' code for a rerun.

### 5.5 Where the outputs land

```
~/runs/<run>/run.json, versions.lock.json   selection, plan, versions and hashes
~/runs/<run>/state.json, events.jsonl        conductor state and steps; one event per change
~/runs/<run>/progress.json                   the running unit, its step, offered rate, interim p99
~/runs/<run>/<unit>/manifest.json            the unit's attempts: status, gates_failed, error, superseded
~/runs/<run>/<unit>/a<k>/                    one attempt: result.json, gates.json, requests.parquet,
                                             answers-*.json, raw-*.jsonl.gz, validation.json, health-*.json,
                                             g08-*.json, compat/, env/, telemetry/
~/runs/<run>/report/index.html, summary.md   the run's report
```

[design.md](design.md) section 7 describes each file.

### 5.6 Read a failure

1. `<unit>/manifest.json`: the current attempt's `status` (`done`, `failed`, `invalid`, `error`, `stopped`),
   `result_status`, `gates_failed` and `error`.
2. `<unit>/a<k>/gates.json`: per gate `gate`, `status` (`pass`, `fail`, `warn`, `n/a`), `blocking`, `detail`,
   `values` and `evidence`. A failed blocking gate makes the unit invalid: its numbers are kept, not scored
   ([test-plan.md](test-plan.md) section 11).
3. An `error` attempt has its `traceback` in `result.json`; `~/runs/<run>.log` has the rest.
4. `tools/run_status.py units <stack-run>` on the controller prints one line per unit with its status, the gates that
   did not pass and the error. Mission Control's unit panel shows every attempt that did not end `done`.

### 5.7 Stop safely

| Need | Do | Effect |
|---|---|---|
| stop after the running unit | `$PY -m obench.cli stop <run> --runs ~/runs`, or Stop in Mission Control | a `STOP` file; the conductor halts before the next unit; `obench run ... --resume` with the same options and run id continues |
| keep the engine away from a stack | `hold-<job>@<tag>` | nothing new starts for the job |
| abort the round now | `restart-<job>@<tag>` | the attempt is archived, its targets dropped, the round starts again |
| end the environment | `deploy/down.sh` | everything removed and verified |

Do not kill conductor or loader processes by hand: the step stays `running` until a `--resume`, and a load stopped
half-way leaves a partial target behind (`restart` drops it).

## 6. Reading the results

### 6.1 Archive layout

Each stack archives its conductor runs to `s3://<data bucket of its account>/runs/<stack-run>/conductor/<run>/`
(the run folder of section 5.5, key material excluded; aborted attempts under `runs/<stack-run>/aborted-<n>/`). When
a job is archived, the engine mirrors the stack prefix to `s3://<home data bucket>/runs/<campaign-id>/<stack-run>/`
and adds its job records (`records/record-*.json`, `env.json`). `down` deletes the data bucket; copy what you keep
to a bucket that stays:

```bash
aws s3 sync s3://<data bucket>/runs/<campaign-id>/ s3://<archive bucket>/<campaign-id>/ --profile <profile>
```

### 6.2 Reports

Run the `obench` commands of this section on the controller from `/opt/obench-campaign/src/harness` with
`/opt/obench-campaign/venv/bin/python -m obench.cli`.

| Report | Built by | Where |
|---|---|---|
| per run | the conductor at the end, or `obench report <run> --runs <dir>` | `report/index.html` and `summary.md` in the run folder |
| merged, per report group | the engine, once every job of the group has ended | `<home>/www/reports/<campaign>-<group>/`; `-partial` is added when a job did not end `done` or a run has failed units |
| one-page summary of a campaign | the engine, after its merged reports | `<home>/www/reports/<campaign>-summary/` |
| combined summary of W1 and W2 | `obench report --combined` on the controller | `--out`; with `--publish <name>`, `<home>/www/summaries/<name>/` |
| comparison of campaigns | `obench report --compare` | `--out` (`compare.html`, `compare.json`) |

`<home>` is `/opt/obench-campaign/` for the controller's campaign and `/opt/obench-campaign/instances/<name>/home/`
for an added one. A merged report gives the ratio per stack, the geometric mean across stacks and the spread
between stacks, over the queries every round kept. Superseded attempts stay labelled; only current attempts are
scored. The rules are in [test-plan.md](test-plan.md) section 14.

**Merged report.** Its progress and outcome are in `campaign_report` of `<home>/state/campaign-state.json` and in
the events `report_started`, `report_ready` and `report_failed`. On a failure, read
`<home>/campaign-report/<dir>/build.log`, fix the cause and build it again:

```bash
obench campaign report --bindings /opt/obench-campaign/bindings.yaml [--force]
```

With the engine running this writes a signal and the engine builds on its next poll; with no engine it builds in the
foreground. `--force` builds while a job has not ended. The budget is `report.budget_s` in the spec or
`report_budget_s` in the bindings (default 3,600 s). Build a report from the same code tree that wrote the runs.

**Combined summary.** The page in `results/p1-os39-np2/` is built from the raw unit records of both campaigns:

```bash
obench report --combined p1-os39-np2 p1-os39-np2-w2 --bindings /opt/obench-campaign/bindings.yaml --out <dir> [--live]
obench report --public-copy <dir>/summary.html <public copy>.html
```

The build checks every number with a second implementation and writes nothing (exit 2) on a difference. `--live`
adds a read-only re-read of every stack. `--public-copy` masks bucket names, ARNs and endpoints and refuses to write
while an identifier is left; `results/p1-os39-np2/README.md` lists what it changed.

**Three-system page (D-418).** For campaigns whose stacks ran a second job on a general-engine domain (groups G and
G-GEN, for example XS and XS-GEN), add `--three-way`:

```bash
obench report --combined p1-os39-gen1 p1-os39-gen1-w2 --three-way --bindings /opt/obench-campaign/bindings.yaml --out <dir>
```

It pairs every group G with G-GEN of the same stack and shows ClickHouse, OS-OPT and OS-GEN per query, the three
pairwise ratios with their verdicts, the query sets per system with the reason for each query left out, ClickHouse's
two measurements as the run-to-run spread, storage, load, answer checks, errors and both domains' engine modes,
versions, service software and settings. A group without its G-GEN counterpart, a job 1 domain not recorded as
OPTIMIZED (or unrecorded), or a job 2 domain not recorded as GENERAL stops the build. The page is checked by
`obench.report.combined3check` (exit 2, nothing written, on a difference). `--live` is not available with
`--three-way`; `--publish` and `--public-copy` work as for the two-system page. Without `--three-way` the
two-system page is built as before, from the same inputs.

**Three-system round report of one stack (D-423 to D-425).** From the two merged reports of one stack, job 1 (group
G, OS-OPT and ClickHouse) and job 2 (group G-GEN, OS-GEN and ClickHouse again), build the round report the reader
compares all three systems in, G-3SYS, as a concise view and a full view:

```bash
obench report --three-system <home>/www/reports/p1-os39-gen1-XS <home>/www/reports/p1-os39-gen1-XS-GEN --out <dir>
```

It reads the two `campaign-report.json` files only (no run folders, no network) and writes `concise.html`,
`index.html`, `report-3sys.json` (every figure, the number list and the check result) and `check.json`. The pair is
refused unless job 1 is OPTIMIZED and job 2 GENERAL on the same stack, tier, workload, campaign and dataset manifest.
OS-OPT vs ClickHouse and OS-GEN vs ClickHouse are each job's own scoring, so they equal the two-system reports; OS-GEN
vs OS-OPT uses the compare_query rule with the seeds of the three-system combined page; job 2's ClickHouse is shown as
the stability control. `obench.report.threesyscheck` recomputes every number of both views from the two files and
the build writes nothing (exit 2) on a difference. The pages have no script: the view selector at the top of each
comparison section (All three, OS-OPT vs CH, OS-GEN vs CH, OS-GEN vs OS-OPT) is radio inputs and CSS. Each system keeps
one Okabe-Ito colour and one marker shape everywhere (ClickHouse vermillion square, OS-OPT blue circle as in the
two-system reports, OS-GEN reddish purple triangle), so no reading depends on colour alone; latency per query is a dot
plot on one shared log axis inside each table row, because positions on a common scale are compared more accurately
than bar lengths and a log axis keeps millisecond and multi-second queries readable together. The two-system reports
stay as they are and remain each job's record.

The campaign engine builds it by itself (D-429): once a group G and its group G-GEN of the same campaign both have a
ready merged report, it writes `<home>/www/reports/<campaign>-<G>-3SYS/` and builds it again when either merged report
is rebuilt. The engine log (`threesys:` lines), the events threesys_ready / threesys_failed and the state key
`campaign_threesys` say what happened; a failure never affects the campaign or its other reports. Mission Control
lists it with the campaign's merged reports (merged-<campaign>-<G>-3SYS.html and its concise view).

Both views have, since D-431 to D-434: a row chart per query (one lane per system: p50 marker, p10-p90 bar, p99
tick, a tooltip with the exact values on every lane); a detail view per query, opened by clicking the query anywhere
on the page (a CSS `:target` overlay, no script), with every timed execution, the statistics, the failed executions,
the pairs, the first run, the time-range points, the exact texts sent and every answer-check literal set with the
differing rows, and links to each job's raw response pages (`../<merged report>/raw-<query>.html`, which the
publisher points at their published names); and an appendix with each system's versions, hardware, index settings and
mappings, ClickHouse tables and settings, loader and client settings, and the schema files (shown only when the code
tree holds the file with the sha256 the run recorded). The build reads the answer evidence beside the two merged
reports. report-3sys.json records the builder's code (`builder`, the sha256 of the four builder files), and the engine
builds the report again when the running code differs.

**Comparison.** `obench report --compare <home>/www/reports/<A>/ <home>/www/reports/<B>/ ... --out compare/`
compares campaigns per tier, the first one as the reference. Mission Control has the same view under **Compare**.

**Schemas.** Each report has a section "Schemas" built from `schemas/` and from the captures the load units take
(`ch-tables.json`, `os-indices.json`). `python -m obench.qualify.chinfo` and `python -m obench.qualify.osinfo`
(`--env ~/run/env-run.json`, on client A) take them again on a kept stack, read-only.

### 6.3 Engine status without the dashboard

On the controller:

```bash
python3 /opt/obench-campaign/src/tools/run_status.py campaign             # one line per job, alerts, STATE=...
python3 /opt/obench-campaign/src/tools/run_status.py campaign --wait 1500 # returns when something needs a look
python3 /opt/obench-campaign/src/tools/run_status.py units <stack-run>    # one line per unit of the newest run
```

The last line is `STATE=running|attention|done` (exit codes 0, 1 and 3; 2 when the file cannot be read). For an
added campaign, pass its status file: `run_status.py campaign
/opt/obench-campaign/instances/<name>/home/www/campaign-status.json`. The full status is
`www/campaign-status.json` (phase, current unit, units done, failures, halts, ETA, spend); the engine log is
`logs/engine.log`.

### 6.4 Mission Control

| Topic | What to know |
|---|---|
| The hub | one stack per account, `obench-mc-hub`, fed by every deployment, so one URL shows every run. It stays in the region of the deployment that created it. `up` creates it or attaches the new controller (`deploy/mc-hub.sh attach`); each campaign is published as `<deployment>-<campaign>`. `up --mc own` deploys a stack for one deployment instead (`obench-mc-<id>`, deleted by `down`) |
| Access | the URL `up` printed (`#c=<deployment>-<campaign>`). Your address must be on the allowlist (IPv4 /24 to /32; others get 403, for up to a minute after an address is added), and you sign in with the user from `up` and the password from the printed `aws secretsmanager get-secret-value ...` command |
| Allowlist | `deploy/mc-hub.sh allow --add <cidr> [--remove <cidr>] --ssh-key <state>/keys/obench-<id>-ctl.pem --ssh-host ubuntu@<an attached controller> --known-hosts <state>/known_hosts --profile <profile> --region <the hub's region>`; a per-deployment stack: `deploy/mc-allow.sh --campaign-id <id> --cidrs-file <file> ...`. Both prove the denial from outside the list before they apply it |
| Tunnel mode | `deploy/mc.sh --ssh-key <state>/keys/obench-<id>-ctl.pem --ssh-host ubuntu@<controller> --known-hosts <state>/known_hosts`, then open `http://127.0.0.1:8766/`; no allowlist entry needed |
| Run controls | off by default; `up --controls true` turns them on (start, hold, release, stop, restart, lease, unlease, teardown). An existing hub keeps its setting: `deploy/mc-hub.sh attach ... --controls true` changes it. The engine checks every command again and records it in the audit log |
| What it shows | progress and ETA, a timeline per job, a test x run matrix with a panel per unit (requests, answers, gates, attempts), the reports, events and the audit log; a panel greys out when its data is older than 2 poll intervals ([design.md](design.md) section 9.1) |
| Other hub commands | each takes `--profile <profile>` and `--region <the hub's region>` (default `us-west-2`). `mc-hub.sh status`; `mc-hub.sh forget --deployment <id> --confirm <id>` (delete an ended deployment's documents, to reuse its id); `mc-hub.sh down --confirm obench-mc-hub` (delete the hub and every past run) |
| Update the publisher | it runs its own copy of `harness/obench/mc/` in `/opt/obench-mc/`. Run `deploy/mc-hub.sh attach` again from a checkout of the new code with the arguments the `up` log shows at `[5/7]`; add `--app <archive>` to replace the app (`infra/mission-control/build.sh` builds it) |

## 7. Regenerating and verifying the data

Every dataset is generated from the committed, scrubbed seed tables; no bucket of ours is needed.
[data-generation.md](data-generation.md) explains the generator and its checks; this section gives the operating
steps.

### 7.1 Generate and check one tier

```bash
python3 -m venv venv && venv/bin/pip install 'pyarrow==18.1.0' 'numpy==2.1.3'   # the versions samples/v5 records
cd generator && (cd seed/v4/u200 && sha256sum -c SHA256SUMS)
../venv/bin/python -m obgen.cli generate --seed-dir seed/v4/u200 --out ../out/XS --tier XS --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v4/u200 --dir ../out/XS --workers 4
cmp ../out/XS/manifest.json ../samples/v5/XS.manifest.json && echo identical
```

- Byte identity needs the `pyarrow` and `numpy` versions the manifest records. With other versions the files differ
  in bytes while the row counts and checksums stay equal, and the manifest does not equal the spec's pin.
- `obgen check` verifies the invariants, writes `pools.json` and fails on any problem.
- On the systems, gate G-03 compares each load with values computed from the Parquet files and blocks the run before
  any timing on a mismatch ([data-generation.md](data-generation.md) section 6).

### 7.2 Build the W1 tiers into a bucket

```bash
./deploy/datasets-bucket.sh --profile <profile> --region <region>        # a bucket that outlives every campaign
tools/regen/build-datasets.sh --bucket <dataset bucket> --profile <profile> --tiers "XS S M" \
    [--region <region> --az-id <AZ ID>] > build.log 2>&1; echo rc=$?
```

It starts a temporary builder host (`tools/regen/builder.py up`), copies the tracked tree to it, runs
`tools/regen/boot.sh` and `regen.sh`, and removes the builder on every exit. Each tier goes to `datasets/v5/<tier>/42/`
with `_VERIFIED`, and the G-15 sample to `samples/v3/XS-sortbug-repro/`. `regen.sh` uploads a tier only when its
manifest equals `samples/v5/<tier>.manifest.json`. With M the builder is an `r8g.48xlarge` with 800 GB, and M's
pre-built bodies go to `datasets/v5/M/42/os-bulk/` (`--no-prebuilt` skips them); about 70 minutes in all. The run
ends with `DATASETS=ok`. `--help` lists the other options.

The W1 spec reads the bodies from `datasets/v5/M/42/os-bulk-d273/`. When the manifest SHA-256 the build prints equals
the spec's `dataset.prebuilt.M` pin, copy the set to that prefix (every file is checked against the manifest):

```bash
cd harness && python -m obench.campaign.dscopy --src s3://<dataset bucket>/datasets/v5/M/42/os-bulk/ \
    --dst s3://<dataset bucket>/datasets/v5/M/42/os-bulk-d273/ --pinned <the spec's pin> --profile <profile>
```

When it differs, the spec cannot use the set: pin your set in a spec of your own (section 7.4).

### 7.3 Build and upload the W2 tiers

`up` does not copy the W2 data, so put it in the controller's data bucket (`obench-data-<id>-<account>`) at the
spec's `dataset.w2_tiers` prefixes. On a host with enough disk (tier M is about 204 GB of Parquet):

```bash
cd generator
../venv/bin/python -m obgen.cli w2-generate --out ../out/w2-M --tier M --seed 42 --workers 30
../venv/bin/python -m obgen.cli w2-check --dir ../out/w2-M --workers 6
sha256sum ../out/w2-M/manifest.json            # must equal the spec's dataset.w2_pins.M
aws s3 sync --sse AES256 ../out/w2-M/ s3://<data bucket>/datasets/w2/v3/M/42/ --profile <profile>
```

The job's preparation fetches the files, checks each one against the manifest and the manifest against the pin, and
needs `pools.json` beside the manifest. Use the venv of section 7.1: `samples/w2/XS.manifest.json` records the same
`pyarrow` and `numpy` versions.

### 7.4 Rebuild the tier M pre-built bodies

The loader refuses bodies whose `code` hash (the document code in `osdocs.py`, `placement.py`, `prebuilt.py`,
`osmapping.py` and the index bodies) differs from its own tree's. After a change to that code, rebuild them before a
tier M round loads with the `sweep-pb` setting. Run this on a host with the tier M Parquet files (the builder, or a
client with `datasets.M` in its env). A client's host role may write only `runs/<run>/` of the data bucket, so on a
client build without `--s3` and upload `pb/` with credentials that may write the bucket's `datasets/` prefix (the
controller's role, or yours):

```bash
cd ~/obench/harness
printf '{"kind":"aws","region":"<region>","datasets":{"M":{"manifest":"%s","root":"%s"}}}\n' \
    "$M/manifest.json" "$M" > env-pb.json                       # M = the local tier M dataset directory
for k in 0 1 2 3; do                                          # parts can run on several hosts at once
  $PY -m obench.loaders.prebuilt build --env env-pb.json --tier M --targets logs,spans --part $k/4 \
    --out pb --procs 30 --bulk-mb 10 --s3 s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/
done
$PY -m obench.loaders.prebuilt merge --parts pb --out pb/manifest.json --expect-parts 4
aws s3 cp --sse AES256 pb/manifest.json s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/manifest.json
sha256sum pb/manifest.json
python -m obench.campaign.dsmark --src s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/ --pinned <the sha256 above> \
    --region <the bucket's region>
```

`dsmark` writes the ready marker `_VERIFIED` only when the manifest equals the pin, every manifest file is there with
its size and the bodies' `code` is the tree's. `up` and the engine refuse a set without a marker. Then pin the set in
your spec: `dataset.prebuilt.M: {prefix: datasets/v5/M/42/os-bulk-v2, manifest_sha256: <the sha256 above>}`. The build
takes about 30 processes for some hours.

## 8. Checks

`tools/check_all.sh [--skip-app]` runs every check and exits 0 only when all pass; `--only <check>[,...]` runs the
named checks only, and `--list` prints their names. It needs Python 3.12 with the
harness and generator requirements, cfn-lint, shellcheck, npm (Node 20+), git, the AWS CLI (some tests run it with
fake credentials and no network) and ssh-keygen; `PY`, `CFN_LINT`, `SHELLCHECK` and `NPM` select the tools. Run it on
a build host, not on a small workstation, and keep its output: `tools/check_all.sh > check.log 2>&1; echo rc=$?`.
The same checks run on every pull request in `.github/workflows/checks.yml`; `.github/workflows/scan.yml` also scans
for secrets with gitleaks.

| Check | Covers |
|---|---|
| harness | `harness/tests`, in parallel with pytest-xdist (`-n auto`, one worker per CPU): catalog, answer rules, plans, conductor, gates, drivers on fake backends, campaign engine, Mission Control publisher, reports, deploy script help |
| generator | `generator/tests`: determinism over worker counts, invariants, scrub of capture-host values |
| regen | `tools/regen` tests |
| appendix | `tools/workloads_appendix.py --check`: the workloads appendix equals what the catalog, plans and schemas generate |
| overlay | `tools/clickstack_overlay.py --check`: the ClickStack query texts equal what the catalog generates |
| identifiers | `tools/check_identifiers.py`: no account ids, bucket names, ARNs, resource ids, addresses or internal hosts in the tracked files |
| app | the Mission Control app: `npm ci`, typecheck, build and tests (in a scratch copy) |
| cfn-lint | `infra/campaign/base.yaml`, `infra/mission-control/template.yaml` |
| shellcheck | every `*.sh` under `deploy/`, `infra/`, `tools/` and `mission-control/` at warning level |

Without AWS, from `harness/`:

```bash
python -m obench.cli plan ../plans/p1-np2-full-S.yaml                                   # the steps of a plan
python -m obench.cli run --plan ../plans/p1-np2-full-S.yaml --dry-run --env fake --out <dir>   # every query text
python -m obench.cli run --plan ../plans/quick.yaml --tier XS --round-index 1 --env fake --runs <dir>
```

The last command runs the conductor against fake backends and writes a complete run folder and report.

## 9. Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| `up` stops in the preflight with `not enough on-demand vCPU` or `not enough Elastic IPs` | the quota minus what runs in the region is short; the message gives the arithmetic | request the increase it names, wait until it is applied, run `up` again |
| SSH to a new controller or client times out | your network allows only known destinations | set `OBENCH_SSH_PROXY` and add the proxy's address with `--ssh-cidr` |
| a job is `rejected` with the alert `g01_mismatch` | the domain's service-software build is not `pins.os_service_software` | the stack stays up and costs money: update the domain to the pin if it is offered (section 4.4), or pin the domain's build in a spec of your own |
| a job waits with the note `waiting for dataset ...` (alert `data_wait`) | a tier, pre-built set or sample is missing in the job's data bucket, or has no ready marker | copy it (section 7); the job goes on by itself |
| a W2 job fails in `preparing` with `dataset fetch/verify` | the W2 tier is missing, has no `pools.json`, or its manifest differs from `dataset.w2_pins` | upload it (section 7.3) |
| a run halts before its first unit (`preflight_failed`) | a cluster setting the job expects (`search.concurrent.max_slice_count`) has another value | set it on the domain (`PUT _cluster/settings`, section 4.1); then `restart-<job>@<tag>` |
| a load stops on an unresolved outcome | OS-OPT answered items with 5xx, a bulk got no usable answer, or a ClickHouse insert failed; such a request may have been stored, so it is never sent again | after an OS-OPT stop the engine restarts the round once (alert `auto_restart`); after a second stop read "Load errors" in the report, then `restart-<job>@<tag>` |
| G-03 fails after a load | a group count or total differs from the dataset | `restart-<job>@<tag>` drops the targets and loads again |
| G-04 fails on ClickHouse | a node did not answer | check the host and `journalctl -u clickhouse-server` |
| G-08 fails a unit | a ClickHouse process or an OS-OPT JVM restarted during the phase | find the cause, then rerun the unit (section 5.4); never restart `clickhouse-server` or reboot a host while a unit runs |
| `rerun_refused` | the job is not halted or between steps, an obench process runs on client A, or a client is over 10% CPU | wait for the condition the event names, then request again |
| a job halts again and the engine does not resume it | the engine resumes a halt once; a second halt and a halt on the failed-units rule wait for the operator | `campaign rerun` of the failed units (section 5.4) |
| an alert `oom`, or `~/runs/<run>.done` holds `EXIT=137` | the kernel stopped the conductor out of memory (an alert `memory` warns above 80% of the host's memory) | the engine resumes a first kill once; a second kill of the same unit halts the job: install a fix and `campaign rerun` the unit (section 5.4) |
| a unit is shown `unknown` | its conductor's heartbeat is older than 2 poll intervals | check the conductor process and `~/runs/<run>.log` on client A |
| the merged report is missing after every job ended | `campaign_report` in the campaign state says why | read `<home>/campaign-report/<dir>/build.log`, fix the cause, then `campaign report` (section 6.2) |
| the merged report's name ends in `-partial` | a job ended halted or rejected, or a run has failed units | rerun or restart the job; the engine then builds the report again |
| a report fails with `unrecognized arguments` | it ran from another code tree than the one that wrote the runs | build it from the runs' tree |
| the controller stops writing status and the engine restarts in a loop | the controller's root disk is full | `df -h /`; remove copies under `/opt/obench-campaign/mirror/` that are already in the central prefix, then `sudo systemctl restart obench-mc-publisher` |
| the dashboard answers 403 | your address is not on the allowlist | `deploy/mc-hub.sh allow --add <your-ip>/32 ...`, or tunnel mode |
| the dashboard shows "controls off" | controls are off, or a stack update reset `ControlsEnabled` | `deploy/mc-hub.sh attach ... --controls true` |
| `down` reports `teardown_unverified` | a describe call failed (for example expired credentials) | renew the credentials and run `down` again; only not-found counts as gone |

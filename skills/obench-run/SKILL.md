---
name: obench-run
description: Deploy and start an observability-benchmark campaign (OpenSearch Optimized vs ClickHouse) in an AWS account with deploy/up.sh. Use when asked to run, deploy or start a smoke, quick or headline campaign, to check prerequisites (profile, vCPU quota, AZ, datasets), to choose or confirm target versions, or to get Mission Control access.
---

# Deploy and start a campaign

Commands run from the repository root unless a step says otherwise. Placeholders: `<profile>` (the operator's
named AWS profile for the home account), `<campaign-id>` (short, lowercase letters and digits, new for every
environment), `<dataset-bucket>`, `<your-ip>/32`. When this skill is done the engine runs on its own; continue with
`skills/obench-operate/SKILL.md`.

## 1. What `up` builds

| Part | Where | Notes |
|---|---|---|
| Operator workstation | your machine | runs `deploy/*.sh` only; state directory `~/.obench/<campaign-id>/` (bindings, controller key, `known_hosts`, a venv, `verify-empty*.json`) |
| Controller | one `c7g.large` EC2 host, `/opt/obench-campaign/` | campaign engine `obench-campaign.service`, Mission Control publisher, truth timer, tunnel server |
| Stack | deployed by the engine per job | OS-OPT domain, 3 ClickHouse hosts, 2 load clients; smoke topology: 3 x `or2.xlarge.search` + 3 x `m7g.large.search` masters, 3 x `r8g.xlarge`, 2 x `c7g.2xlarge` (`infra/deploy/topologies.yaml`) |
| Data bucket | `obench-data-<campaign-id>-<account>` | dataset copy, run archives; deleted by `down` |
| Mission Control | the account's hub: API Gateway + private S3 bucket (stack `obench-mc-hub`, D-109), fed by every deployment; kept by `down` | allowlist + HTTP Basic auth; `--mc own` makes `obench-mc-<campaign-id>` instead |

The engine deploys each job's stack, checks and prepares it, runs the conductor, archives, tears the stack down and
verifies it is gone. [docs/architecture.md](../../docs/architecture.md) has the diagrams.

## 2. Choose the campaign spec

| Spec | Runs | Wall time (about) |
|---|---|---|
| `campaigns/smoke-v1.yaml` | one round of `plans/smoke-S.yaml` on tier S, 53 units, 1 smoke stack | 7 min `up`, 15 min stack deploy, 1 h 30 min round, 16 min archive and teardown |
| `campaigns/full-s-v1.yaml` | the tier M campaign's jobs on tier S: three full rounds of `plans/full-S.yaml`, each with the throughput post-plan, then the reproduction round; 4 smoke stacks (needs 4 x 28 + 8 = 120 free vCPU to run them at once) | about 15 h per job; 30 h with the reproduction round after round 1 |
| `campaigns/quick-fresh.yaml` | quick mode (D-73) on tiers XS and S, 2 smoke stacks; reports are functional checks only | 1.5 h |
| `campaigns/quick-v1.yaml` | quick mode on stacks leased from another campaign on the same controller | 20 min |
| `campaigns/headline-v1.yaml` | the scored tier M campaign (sweeps, rounds, tuning) on headline stacks | days |

`<venv>/bin/python -m obench.campaign.cli plan --spec ../campaigns/<spec>.yaml` (from `harness/`) lists a spec's
jobs without AWS. A venv with `boto3==1.35.99` and `PyYAML==6.0.2` is enough for it and for `obench.targets`;
`deploy/up.sh` creates one in the state directory on its first run.

## 3. Prerequisites (check all before `up`)

`up` checks them too and stops before creating anything, but each failed check costs a round trip.

```bash
aws sts get-caller-identity --profile <profile>                      # the account you expect
aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A --region us-west-2 --profile <profile>
aws ec2 describe-availability-zones --region us-west-2 --profile <profile> \
    --query "AvailabilityZones[?ZoneId=='usw2-az2'].ZoneName" --output text
aws ec2 describe-subnets --region us-west-2 --profile <profile> \
    --filters Name=default-for-az,Values=true Name=availability-zone-id,Values=usw2-az2 --query 'Subnets[].SubnetId'
curl -s https://checkip.amazonaws.com                               # your SSH source address for --ssh-cidr
```

- **Tools:** AWS CLI v2, python3 3.9+, git, ssh, curl.
- **vCPU quota `L-1216C47A`:** free vCPU = quota minus every pending or running instance in the region (unrelated
  ones included). Need: 28 per smoke stack or 112 per headline stack, for every stack the spec names, plus 8
  (controller 2, dashboard build host 4, spare 2): 36 for `smoke-v1`. A new account's default is often 32 or less;
  request an increase (`aws service-quotas request-service-quota-increase ... --desired-value <n>`) and check that
  the new value is applied before `up` (a request can show closed before the value changes). OS-OPT domains do not
  count against this quota.
- **AZ ID `usw2-az2`** and a default subnet in it (or pass `--subnet`). The AZ ID, not the name, fixes the zone.
- **OpenSearch service-linked role:** the stack deploy creates it when missing; only if an account policy denies
  that, create it once: `aws iam create-service-linked-role --aws-service-name opensearchservice.amazonaws.com`.
- **Network:** outbound SSH to new public addresses. If your network allows only known destinations, set
  `OBENCH_SSH_PROXY` to an ssh ProxyCommand through a host that can reach them and add that host with `--ssh-cidr`.
- **Datasets:** the spec's tiers under `s3://<dataset-bucket>/` at their spec paths (`smoke-v1`: `datasets/v4/S/42/`
  and `datasets/v4/XS/42/`, each with `manifest.json`; build them first, D-123). Use a bucket that outlives the campaign: `down` deletes the
  campaign's own data bucket, not the dataset bucket. To build them, see
  [references/datasets.md](references/datasets.md).
- **Target versions:** see section 4.

## 4. Target versions

The spec pins ClickHouse (`pins.ch_tag`, deployed by the engine) and the OS-OPT service-software build
(`pins.os_service_software`, checked by gate G-01; a stack with another build is rejected). Defaults for everything
else are in `infra/deploy/targets.yaml`. From `harness/`:

```bash
<venv>/bin/python -m obench.targets --profile <profile>     # read-only; --offline prints defaults and pins only
```

It prints the defaults, every spec's pins, the newest ClickHouse release (GitHub `releases/latest`), the OpenSearch
versions the region offers and the service-software build of each domain in the account. A new domain gets the newest
build of its engine version, and that build is known only once a domain exists. To confirm the pin before a campaign,
create a one-node probe domain of the pinned engine version, read its build with `obench.targets`, then delete it
(about 15 minutes; command in [docs/design.md](../../docs/design.md) section 4). If the build differs from
`pins.os_service_software`, every stack would be rejected: move the pin (design.md section 4) before `up`. A moved pin
starts a new comparison; results of different builds are never pooled. Use only GitHub for ClickHouse release
information.

## 5. Deploy

```bash
./deploy/up.sh --profile <profile> --campaign-id <campaign-id> --spec campaigns/smoke-v1.yaml \
    --ssh-cidr <your-ip>/32 --dataset-root s3://<dataset-bucket>/ \
    [--allow-cidr <browser-ip>/32] [--controls true] > up-<campaign-id>.log 2>&1; echo rc=$?
```

Every option, its default and when to use it: [references/up-options.md](references/up-options.md). Keep the log in
a file and read its tail; `up` logs `preflight: ...` lines, then `[1/7]` to `[7/7]`:

| Step | What | About |
|---|---|---|
| preflight | identity, region, AZ ID, subnet, vCPU breakdown | seconds |
| [1/7] | base stack: data bucket, controller Elastic IP | 1 min |
| [2/7] | controller role, security group, key, instance | 1 min |
| [3/7] | code, bindings, bootstrap (`BOOTSTRAP=ok`) | 1 min |
| [4/7] | dataset copy, every file checked against its manifest and the spec pin | seconds for tier S |
| [5/7] | Mission Control: the controller attached to the hub (`deploy/mc-hub.sh attach`: deny checks, allowlist entry, hub publisher); creating the hub adds the temporary build host, app build and tests | 3 to 6 min |
| [6/7] | engine started (skipped with `--no-start`) | 20 s |
| [7/7] | `UP=ok`, dashboard URL and user, the password command, the engine status command | |

All of `up` is idempotent: after a failure, fix the cause and run the same command again; it continues from what
exists. If it failed in [5/7] on a deny check, read [references/up-options.md](references/up-options.md) section
"Allowlist".

## 6. Mission Control access

- URL and user: printed by `up`. Password: `up` prints `Password: run aws secretsmanager get-secret-value ...`. Hand
  that command to the operator; do not run it yourself or copy the password anywhere.
- One URL for every run of the account (the hub). `up` prints it with this deployment's campaign selected
  (`#c=<campaign-id>-<campaign>`); the picker lists current runs, then past runs newest first. A past run (its
  deployment torn down) shows "ended ..., data frozen" and has no controls.
- The source address must be on the allowlist (`--allow-cidr` on `up`, or later `deploy/mc-hub.sh allow --add`, see
  [references/up-options.md](references/up-options.md)). Other addresses get 403.
- A campaign id the hub keeps as an ended run is refused by `up`: choose another id, or delete the old run with
  `deploy/mc-hub.sh forget --deployment <id> --confirm <id>` (operator decision).
- Tunnel mode needs no allowlist entry: `deploy/mc.sh --ssh-key ~/.obench/<campaign-id>/keys/obench-<campaign-id>-ctl.pem
  --ssh-host ubuntu@<controller-ip> --known-hosts ~/.obench/<campaign-id>/known_hosts`, then open
  `http://127.0.0.1:8766/`.
- Run controls (start, hold, release, stop, restart, teardown, ...) exist only with `--controls true` (the engine's
  `commands_s3` and the hub's `ControlsEnabled`). Without them the operator signals in `skills/obench-operate` do the
  same.

An agent does not need the dashboard: `tools/run_status.py` reads the same engine files.

## 7. Confirm the run started

The controller address is printed by `up` and stored as `eip:` in `~/.obench/<campaign-id>/bindings.yaml`.

```bash
S=~/.obench/<campaign-id>
CTL="ssh -F /dev/null -i $S/keys/obench-<campaign-id>-ctl.pem -o UserKnownHostsFile=$S/known_hosts ubuntu@<controller-ip>"
$CTL 'python3 /opt/obench-campaign/src/tools/run_status.py campaign'
```

A round job moves `pending` -> `deploying` -> `checking` -> `preparing` -> `ready` -> `running` -> `archiving` ->
`tearing_down` -> `done` (`queued` while it waits for vCPU capacity). On a smoke stack `deploying` takes about 15
minutes (the OS-OPT domain); the first units run a few minutes after `running`. The run has started when the job is
`running` with `units 1/53` or more. From here, wait with `run_status.py campaign --wait` (see `skills/obench-operate`)
instead of checking by hand.

## 8. Cost

List prices are in [docs/test-plan.md](../../docs/test-plan.md) section 12. A smoke stack is about $2.90 per hour
(the `prices` of the smoke topology in `infra/deploy/topologies.yaml`, storage extra); a clean smoke round costs about
$6 in total at list price (the engine's `spend_usd`, controller included). A headline stack is about $11.55 per hour.
A stack kept after its run (`teardown: false`, a held or halted job) costs the same per hour as one that runs tests.

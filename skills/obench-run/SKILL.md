---
name: obench-run
description: Deploy and start an observability-benchmark campaign (OpenSearch Optimized engine against ClickHouse) in an AWS account with deploy/up.sh and deploy/campaign-add.sh. Use when asked to reproduce the published run, deploy or start a campaign, check prerequisites (profile, vCPU quota, region, AZ ID, datasets), confirm target versions, or get Mission Control access.
---

# Deploy and start a campaign

Load this skill before any deploy. When it is done the engine runs on its own; continue with
`skills/obench-operate/SKILL.md`. The full procedure, with every option, is
[docs/operations.md](../../docs/operations.md) sections 2 to 4.

Commands run from the repository root. Placeholders: `<profile>` (the operator's AWS profile), `<id>` (the
deployment id: 2 to 21 lowercase letters and digits, no `-`, short enough that `<id>` plus a stack name fits 12
characters), `<dataset-bucket>`, `<your-ip>/32`.

## Rules

- Run only the committed scripts. Do not create or change AWS resources by hand.
- Never read, print or copy a password or key. `up` prints the command that reads the dashboard password: hand that
  command to the operator.
- Every stack costs money while it is up, also when it is idle or kept (`teardown: false`). Tell the operator what
  a step will deploy before you run it, and report the stacks that stay up.
- Ask the operator before you start a campaign or deploy a stack. A deploy starts the published tests on real
  systems.

## 1. Choose the spec

| Spec | Runs | Stacks | Wall time (about) |
|---|---|---|---|
| `campaigns/p1-os39-np2.yaml` | W1: tiers XS, S (two stacks) and M (two stacks), `plans/p1-np2-full-<tier>.yaml` | XA, SA, SB, MA, MB, all at once | 9 h after the deploy |
| `campaigns/p1-os39-np2-w2.yaml` | W2: tiers XS, S and M, `plans/w2-<tier>.yaml`; S and M wait for XS and the signal `np2-w2-go` | WX, WS, WM | 7 h after the deploy |

From `harness/`, `python -m obench.cli campaign plan --spec ../campaigns/<spec>.yaml` lists the jobs without AWS.

## 2. Check the prerequisites

`up` checks them too and stops before it creates anything, but each failed check costs a round trip.

```bash
aws sts get-caller-identity --profile <profile>
aws service-quotas get-service-quota --service-code ec2 --quota-code L-1216C47A --region eu-west-1 --profile <profile>
aws ec2 describe-subnets --region eu-west-1 --profile <profile> \
    --filters Name=default-for-az,Values=true Name=availability-zone-id,Values=euw1-az2 --query 'Subnets[].SubnetId'
curl -s https://checkip.amazonaws.com
```

- vCPU quota `L-1216C47A` in `eu-west-1`: 568 for the W1 spec alone, 902 for both specs at once (112 per stack;
  [operations.md](../../docs/operations.md) section 2 has the arithmetic). OpenSearch domains do not count.
- Datasets: run `python3 deploy/oneclick.py dataset-check --profile <profile> --spec campaigns/p1-os39-np2.yaml
  --dataset-root s3://<dataset-bucket>/`. It must exit 0. To build the data, read
  [references/datasets.md](references/datasets.md).
- Versions: `python -m obench.cli targets --profile <profile> --region eu-west-1` (from `harness/`, read-only)
  prints each spec's pins and the builds the region offers. A new domain gets the newest build of its engine
  version. If that is not `pins.os_service_software`, every job is `rejected` by gate G-01 and its stack stays up.
  Tell the operator before you deploy.

## 3. Deploy the controller and run W1

```bash
./deploy/up.sh --profile <profile> --campaign-id <id> --spec campaigns/p1-os39-np2.yaml \
    --region eu-west-1 --az-id euw1-az2 --ssh-cidr <your-ip>/32 --dataset-root s3://<dataset-bucket>/ \
    --allow-cidr <browser-ip>/32 > up-<id>.log 2>&1; echo rc=$?
tail -n 5 up-<id>.log
```

`up` does not read the region from the spec: always pass `--region` and `--az-id`. Every option is in
[references/up-options.md](references/up-options.md). Expect `preflight: ...` lines, then `[1/7]` to `[7/7]` and
`UP=ok`:

| Step | About |
|---|---|
| preflight, `[1/7]` base stack, `[2/7]` controller, `[3/7]` code and bootstrap | 5 min |
| `[4/7]` dataset copy, every file checked | the longest step with tier M and its bodies |
| `[5/7]` Mission Control (creating the hub adds a temporary build host) | 3 to 6 min |
| `[6/7]` engine started, `[7/7]` URL, user, password command | 1 min |

`up` is idempotent: after a failure, fix the cause and run the same command again.

## 4. Add the W2 campaign

Upload the W2 tiers to the controller's data bucket first ([references/datasets.md](references/datasets.md)), then:

```bash
./deploy/campaign-add.sh --profile <profile> --campaign-id <id> --region eu-west-1 \
    --spec campaigns/p1-os39-np2-w2.yaml --new-stack WX --new-stack WS --new-stack WM --tree <commit> \
    --wait-s 900 > add-<id>.log 2>&1; echo rc=$?
```

Success is `ADD=ok p1-os39-np2-w2`. When the XS report is ready, the operator reads it and decides; send
`np2-w2-go` only on their word ([operations.md](../../docs/operations.md) section 4.1, step 4).

## 5. Mission Control access

- URL and user: printed by `up`. The source address must be on the allowlist (`--allow-cidr`, later
  `deploy/mc-hub.sh allow --add`); others get 403.
- Tunnel mode needs no allowlist entry: `deploy/mc.sh --ssh-key ~/.obench/<id>/keys/obench-<id>-ctl.pem --ssh-host
  ubuntu@<controller-ip> --known-hosts ~/.obench/<id>/known_hosts`, then `http://127.0.0.1:8766/`.
- Run controls exist only with `--controls true`. Without them, the operator signals of `skills/obench-operate` do
  the same.

An agent does not need the dashboard: `tools/run_status.py` reads the same engine files.

## 6. Confirm the run started

```bash
S=~/.obench/<id>
CTL="ssh -F /dev/null -i $S/keys/obench-<id>-ctl.pem -o UserKnownHostsFile=$S/known_hosts ubuntu@<controller-ip>"
$CTL 'python3 /opt/obench-campaign/src/tools/run_status.py campaign'
```

A job moves `pending` -> `deploying` -> `checking` -> `preparing` -> `ready` -> `running` -> `archiving` -> `done`
(`queued` while it waits for vCPU). With `teardown: false` the stack stays up after `done`. Deploy, check and
prepare take up to about an hour per stack (the W2 spec allows 1 h). The run has started when a job is `running`
with at least one unit done. Then wait with `run_status.py campaign --wait` (`skills/obench-operate`).

## 7. Cost

List prices are in [docs/test-plan.md](../../docs/test-plan.md) section 12; the campaign status shows each job's
spend. A stack of `headline-v2-euw1` costs the same per hour whether it runs tests or waits. Report the kept stacks to
the operator when the run ends; never tear down or let a stack expire without the operator's decision.

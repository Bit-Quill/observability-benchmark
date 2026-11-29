# `deploy/up.sh`, `account-add.sh`, `down.sh`, `start.sh` and the Mission Control scripts: every option

Source of truth: the argument parser in `deploy/oneclick.py` (`main`) and the header comment of each script
(`--help` prints it). All three of `up`, `account-add` and `down` are idempotent.

## `deploy/up.sh`

| Option | Default | Use |
|---|---|---|
| `--campaign-id ID` | required | the deployment id: names every resource (`obench-<ID>-base`, `obench-data-<ID>-<account>`) and prefixes the dashboard keys of its campaigns in the hub (`<ID>-<campaign>`). With the hub: 2 to 21 of a-z and 0-9, no `-`; `hub` and `mc-hub*` are reserved. The stack run ids are `<ID>` + the spec's stack name in lower case (`<ID>xa`), at most 12 characters. Use a new id for every environment |
| `--profile P` | default credential chain | the named AWS profile of the home account; passed on to every AWS call and to the build host and Mission Control scripts |
| `--spec FILE` | required | campaign spec, relative to the repository (`campaigns/p1-os39-np2.yaml`); no default |
| `--ssh-cidr CIDR` | required, repeatable | SSH source ranges for the controller (IPv4, /24 or narrower). Add every address your shell may leave from (a NAT pool), and the proxy host's address when `OBENCH_SSH_PROXY` is set |
| `--dataset-root s3://BUCKET/` | required | holds the spec's tiers, pre-built bodies and samples at their spec paths (`datasets/v5/<tier>/42/`); a prefix (`s3://BUCKET/PREFIX/`) also works. The W2 tiers are not copied |
| `--allow-cidr CIDR` | none, repeatable | dashboard allowlist entries besides the controller's own address (IPv4 /24 to /32) |
| `--controls true\|false` | `false` | Mission Control run controls: writes the engine's `commands_s3` for the dashboard and, when `up` creates the hub (or with `--mc own`), sets `ControlsEnabled`; an existing hub keeps its setting (`deploy/mc-hub.sh attach ... --controls true` changes it) |
| `--mc hub\|own` | `hub` | `hub`: the account's Mission Control `obench-mc-hub` (created when missing, kept by `down`); `own`: a stack `obench-mc-<ID>` for this deployment, deleted by `down` |
| `--no-start` | off | stop after Mission Control; start the engine later with `sudo systemctl enable --now obench-campaign.service` on the controller |
| `--app APP.tgz` | build on a temporary host when a dashboard stack is created | a pre-built dashboard app (for example `~/.obench/<ID>/build/app-dist.tgz` from an earlier `up`); skips the build host. An existing hub reuses its own app unless this is given |
| `--state DIR` | `~/.obench/<ID>` | operator state directory. Use one per campaign id |
| `--ttl ISO` | now + 60 days | `TTL` tag of everything `up` creates (the hub excepted: 180 days when created), a `--mc own` dashboard stack's `Ttl` and the TTL of the stacks the engine deploys. `obench extend --env <env.json> --ttl <UTC time>` (on the controller) moves a stack's TTL |
| `--keep-free-vcpu N` | 0 | refuse to start when fewer than N vCPU would stay free for other work |
| `--subnet ID` | the default subnet of `--az-id` | a subnet in the pinned AZ ID |
| `--az-id ID` | `usw2-az2` | the AZ ID of the controller's subnet; pass the spec's `pins.az_id` (`euw1-az2` for the published specs), which the engine's stack guards check |
| `--placement-subnet AZID=SUBNET` | the default subnet of each AZ ID | the subnet of an AZ ID of the spec's `placements`, repeatable; `deploy/placement-net.sh up` creates a network and prints the value |
| `--region R` | `us-west-2` | the deployment's region. `up` does not read it from the spec: pass the spec's `region` (`eu-west-1` for the published specs). When the account's hub is in another region, `up` attaches to it there |
| `--os-external FILE` | none | a spec whose topology has an external OpenSearch domain (`headline-v2-extos`) needs it, any other spec refuses it. FILE is the operator's private target file, mode 600; the password reaches the controller only as a mode-600 file ([operations.md](../../../docs/operations.md) section 4.5) |
| `--controller-type T` | `c7g.large` | |
| `--owner NAME` | `$USER` | recorded in the bindings |

Environment: `OBENCH_SSH_PROXY` (an ssh ProxyCommand used for the controller and the build host);
`OBENCH_PROBE_IP` (the address the Mission Control scripts treat as this host's, instead of
`https://checkip.amazonaws.com`).

## `deploy/account-add.sh` and `deploy/down.sh`

```bash
./deploy/account-add.sh --profile <profile> --campaign-id <campaign-id> --account-profile b=<profile-of-account-b>
./deploy/down.sh --profile <profile> --campaign-id <campaign-id> [--account-profile b=<profile-of-account-b>]
```

`account-add` creates, in the extra account, a private data bucket and a role that only the controller's role may
assume. `down` needs every added account's `--account-profile` again and refuses to run without it. `down` steps:
`[1/5]` stop the engine (and a `--mc own` publisher), tear down and verify every stack the engine deployed (it keeps
the controller and stops if a stack is not verified gone), `[2/5]` Mission Control: `deploy/mc-hub.sh detach` (final
publish with every campaign ended, hub publisher stopped, the controller's allowlist entry removed and the denial
proven from it; on failure `down` stops and keeps the controller), or the `--mc own` stack and its secret; the hub is
never deleted, `[3/5]` the controller,
`[4/5]` the base stack and the data bucket (emptied first), `[5/5]` verify empty. Success is `DOWN=ok verified empty`,
with the report in `<state>/verify-empty.json` (`verify-empty-<key>.json` per added account).

## `deploy/start.sh`

```bash
./deploy/start.sh --profile <profile> --campaign-id <campaign-id> [--state <dir>] [--stacks <run-id>,<run-id> | all]
```

Starts a stopped deployment: `[1/3]` the controller (found by its Name tag `obench-<campaign-id>-ctl`; started only
when stopped), waited for until it runs with both status checks ok on its Elastic IP, `[2/3]` SSH, `[3/3]` `obench env
start` on the controller for each `--stacks` run id only (the stack's hosts started, the new public addresses in
env.json and its S3 copy, the stack's known_hosts refreshed); `--stacks all` takes every stack with an env.json
in the controller's `stacks/` that is not torn down, those an added campaign deployed included. Success is
`START=ok`. Rerunning continues from what runs. The controller's enabled engine units start with it: stop them first when their jobs must not run.

## `deploy/campaign-add.sh`

```bash
./deploy/campaign-add.sh --profile <profile> --campaign-id <campaign-id> --region <region> \
    --spec campaigns/<spec>.yaml [--stack <name>=<run-id> ...] [--new-stack <name> ...] [--keep-free-vcpu N] [--tree <commit>] [--hold] \
    [--ttl <UTC time>] [--replace] [--wait-s 600] [--state <dir>]
```

Adds a campaign to a running controller as its own engine instance: `[1/2]` the spec's SHA-256 here
and in the controller's code tree must match, `[2/2]` `obench campaign add` on the controller (instance directory,
bindings with only the given stacks as existing stacks, the `obench-campaign@<name>` unit started, its first poll
checked). Success is `ADD=ok <name>` and `CAMPAIGN_ADD=ok`. `--tree <commit>` runs the instance from its own
code tree, `git archive` of that commit in `/opt/obench-campaign/src-<name>`, so a newer commit never changes the
shared tree another campaign runs from. Without `--new-stack` nothing is deployed and nothing is created in AWS.
`--new-stack <name>` names a stack of the spec the instance's engine deploys (run id
`<campaign-id><name>` in lower case), after a preflight that prints the vCPU, Elastic IP and dataset arithmetic; it
becomes a kept stack of the controller that a later `--stack` binds and `down.sh` tears down. Pass the
controller's `--region` (the default is `us-west-2`). See [operations.md](../../../docs/operations.md) section 4.2.

## `deploy/os-update.sh`

```bash
./deploy/os-update.sh --profile <profile> --campaign-id <campaign-id> --stacks <run-id>,<run-id> --to <build> \
    --tree <commit> [--dry-run] [--parallel] [--timeout-h 6] [--poll-s 60] [--state <dir>]
./deploy/os-update.sh --profile <profile> --campaign-id <campaign-id> --stacks <run-id>,<run-id> --status
```

Updates the OpenSearch domains of kept stacks to a service-software build: `[1/3]` `git archive` of `--tree` unpacked
on the controller, `[2/3]` a dry run of every stack (refusals, capture, data and settings checks; read-only), `[3/3]`
the updates started detached, one after the other (stopping at the first failure) or with `--parallel` at once.
`--dry-run` stops after step 2 (`OS_UPDATE=dry-run ok`); success of the start is `OS_UPDATE=started`, of each update
`SOFTWARE_UPDATE=ok rc=0` in `stacks/<run>/software-update-<UTC>.log`. `--status` prints each stack's latest record.
See [operations.md](../../../docs/operations.md) section 4.4.

## `deploy/mc-hub.sh` (the hub)

```bash
S=~/.obench/<campaign-id>
C="--ssh-key $S/keys/obench-<campaign-id>-ctl.pem --ssh-host ubuntu@<controller-ip> --known-hosts $S/known_hosts"
B="--bindings-remote /opt/obench-campaign/bindings.yaml --python-remote /opt/obench-campaign/venv/bin/python"
./deploy/mc-hub.sh status --profile <profile>
./deploy/mc-hub.sh allow --add <your-ip>/32 [--remove <cidr>] $C --profile <profile>
./deploy/mc-hub.sh attach --deployment <campaign-id> $C $B --profile <profile>     # what up runs at [5/7]
./deploy/mc-hub.sh backfill --deployment <campaign-id> $C $B --profile <profile> [--final]
./deploy/mc-hub.sh detach --deployment <campaign-id> $C $B --profile <profile>     # what down runs at [2/5]
./deploy/mc-hub.sh forget --deployment <campaign-id> --confirm <campaign-id> --profile <profile>
./deploy/mc-hub.sh down --confirm obench-mc-hub --profile <profile>
```

Every command takes `--region <the hub's region>` (default `AWS_REGION`, else `us-west-2`).
`attach` creates the hub when it is missing (`--app` required, `--ttl`, `--controls`), adds the controller's address
and every `--allow-cidr`, installs the hub publisher and truth check on the controller in place of its own publisher
(the engine is not touched) and checks the gate. `allow` changes operator entries; `--ssh-host` is any attached
controller. `backfill` publishes once from a temporary directory on the controller, changes nothing there and does
not allowlist it; `--final` marks its campaigns ended. `forget` deletes an ended deployment's documents (to reuse the
id). `down` deletes the hub and every past run in it: an operator decision, refused while a deployment that has not
ended feeds it unless `--force`. The kept allowlist, with each entry's kind, is `admin/allowlist.txt` in the hub
bucket.

## Allowlist

The deny check ("an address outside the allowlist gets 403") runs from the host that runs `up`, `mc-up.sh` or
`mc-allow.sh`; the allowed checks run from the controller. When the list holds entries besides the controller's, the
scripts first deploy the controller's entry alone, prove the denial and the allowed checks on it, then add the other
entries, and check that this host gets 401 when its own address is on the final list. So any browser address can be
listed, including your shell's own or a whole NAT pool. In the hub the other controllers' entries stay during the deny
check (only operator entries are held back), and a removed controller proves from itself that it gets 403
(`mission-control/verify.sh revoked`).

Change the list of a `--mc own` stack after `up` (the file has one IPv4 CIDR per line, `#` comments; it replaces the
list; for the hub use `mc-hub.sh allow`):

```bash
S=~/.obench/<campaign-id>
./deploy/mc-allow.sh --campaign-id <campaign-id> --cidrs-file <file> --ssh-key $S/keys/obench-<campaign-id>-ctl.pem \
    --ssh-host ubuntu@<controller-ip> --known-hosts $S/known_hosts --profile <profile>
```

It redeploys the API stage and repeats the deny check every 15 s for up to about 3 minutes while the policy change
takes effect, and fails loudly if a denial does not hold. A list without the controller's address is refused.

## `deploy/mc-up.sh`

Run by `mc-hub.sh attach` for the hub (`--campaign-id hub --deployment <campaign-id>`) and by `up --mc own`.
Deploys or updates the dashboard in a fixed order: stack, deny checks (nothing is uploaded before they pass), app
upload and publisher install on the controller, allow check. Rerun it with the arguments `up` used (the `up` log shows
the full command at `[5/7]`) to update the publisher or the app; it restarts only the publisher, tunnel and truth-check
units, never the engine. `--controls true` there turns the run controls on; the default is `false`, so pass it again
when rerunning for a campaign that had controls.

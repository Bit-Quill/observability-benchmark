# `deploy/up.sh`, `account-add.sh`, `down.sh` and the Mission Control scripts: every option

Source of truth: the argument parser in `deploy/oneclick.py` (`main`) and the header comment of each script
(`--help` prints it). All three of `up`, `account-add` and `down` are idempotent.

## `deploy/up.sh`

| Option | Default | Use |
|---|---|---|
| `--campaign-id ID` | required | names every resource (`obench-<ID>-base`, `obench-mc-<ID>`, `obench-data-<ID>-<account>`); the stack run ids are `<ID>` + the spec's stack name in lower case (for example `<ID>s1`). Use a new id for every environment |
| `--profile P` | default credential chain | the named AWS profile of the home account; passed on to every AWS call and to the build host and Mission Control scripts |
| `--spec FILE` | `campaigns/smoke-v1.yaml` | campaign spec, relative to the repository |
| `--ssh-cidr CIDR` | required, repeatable | SSH source ranges for the controller (IPv4, /24 or narrower). Add every address your shell may leave from (a NAT pool), and the proxy host's address when `OBENCH_SSH_PROXY` is set |
| `--dataset-root s3://BUCKET/` | required | holds the spec's tiers at their spec paths (`datasets/v3/<tier>/<seed>/`); a prefix (`s3://BUCKET/PREFIX/`) also works |
| `--allow-cidr CIDR` | none, repeatable | dashboard allowlist entries besides the controller's own address (IPv4 /24 to /32) |
| `--controls true\|false` | `false` | Mission Control run controls (`ControlsEnabled`) |
| `--no-start` | off | stop after Mission Control; start the engine later with `sudo systemctl enable --now obench-campaign.service` on the controller |
| `--app APP.tgz` | build on a temporary host | a pre-built dashboard app (for example `~/.obench/<ID>/build/app-dist.tgz` from an earlier `up`); skips the build host |
| `--state DIR` | `~/.obench/<ID>` | operator state directory. Use one per campaign id |
| `--ttl ISO` | now + 2 days | `TTL` tag of everything `up` creates, the dashboard stack's `Ttl` and the TTL of the stacks the engine deploys. `obench extend --env <env.json> --ttl <UTC time>` (on the controller) moves a stack's TTL |
| `--keep-free-vcpu N` | 0 | refuse to start when fewer than N vCPU would stay free for other work |
| `--subnet ID` | the default subnet of `--az-id` | a subnet in the pinned AZ ID |
| `--az-id ID` | `usw2-az2` | the AZ ID of the controller's subnet; keep it equal to the spec's `pins.az_id`, which the engine's stack guards check |
| `--region R` | `us-west-2` | |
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
`[1/5]` stop the engine and the publisher, tear down and verify every stack the engine deployed (it keeps the
controller and stops if a stack is not verified gone), `[2/5]` Mission Control and its secret, `[3/5]` the controller,
`[4/5]` the base stack and the data bucket (emptied first), `[5/5]` verify empty. Success is `DOWN=ok verified empty`,
with the report in `<state>/verify-empty.json` (`verify-empty-<key>.json` per added account).

## Allowlist

The deny check ("an address outside the allowlist gets 403") runs from the host that runs `up`, `mc-up.sh` or
`mc-allow.sh`; the allowed checks run from the controller. When the list holds entries besides the controller's, the
scripts first deploy the controller's entry alone, prove the denial and the allowed checks on it, then add the other
entries, and check that this host gets 401 when its own address is on the final list. So any browser address can be
listed, including your shell's own or a whole NAT pool.

Change the list after `up` (the file has one IPv4 CIDR per line, `#` comments; it replaces the list):

```bash
S=~/.obench/<campaign-id>
./deploy/mc-allow.sh --campaign-id <campaign-id> --cidrs-file <file> --ssh-key $S/keys/obench-<campaign-id>-ctl.pem \
    --ssh-host ubuntu@<controller-ip> --known-hosts $S/known_hosts --profile <profile>
```

It redeploys the API stage and repeats the deny check every 15 s for up to about 3 minutes while the policy change
takes effect, and fails loudly if a denial does not hold. A list without the controller's address is refused.

## `deploy/mc-up.sh`

Deploys or updates the dashboard in a fixed order: stack, deny checks (nothing is uploaded before they pass), app
upload and publisher install on the controller, allow check. Rerun it with the arguments `up` used (the `up` log shows
the full command at `[5/7]`) to update the publisher or the app; it restarts only the publisher, tunnel and truth-check
units, never the engine. `--controls true` there turns the run controls on; the default is `false`, so pass it again
when rerunning for a campaign that had controls.

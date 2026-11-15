---
name: obench-develop
description: Change observability-benchmark code safely (harness, campaign engine, Mission Control, deploy scripts, query catalog, generator). Use when fixing a bug found in a run, adding a test or a check, running the test suite or tools/check_all.sh, shipping a fix to a live stack, or preparing a commit for this repository.
---

# Change the code

## 1. Which copy of the code runs where

| Copy | Runs | Updated by |
|---|---|---|
| your checkout | `deploy/*.sh` | git |
| controller `/opt/obench-campaign/src` | the campaign engine (`obench-campaign.service`); it ships this tree to the clients | `up` [3/7], or by hand (`skills/obench-operate` section 5) |
| client A and B `~/obench` | conductor, drivers, loaders, report | the engine: `preparing`, a rerun when the engine's tree differs (`rerun_refresh_code`, default on), a post-plan with `params.post_plan_code: true`; the tree hash is checked on both clients |
| controller `/opt/obench-mc/` | Mission Control publisher, truth check, tunnel server (copies of `harness/obench/mc/{publish,explain,truthcheck,tunnel_server}.py` and `harness/obench/campaign/status.py`) | `deploy/mc-hub.sh attach` (it runs `deploy/mc-up.sh`) |
| dashboard bucket | the app built from `mission-control/` | `up` [5/7] (when it creates the hub) or `deploy/mc-hub.sh attach --app <archive>` |

Before changing behaviour, read the section of [docs/design.md](../../docs/design.md) and the decisions in
[docs/decisions.md](../../docs/decisions.md) that cover it; a change of method gets a new `D-xx` entry there.

## 2. Run the checks on a remote host

Never on the operator workstation. `CTL` is the controller ssh command of `skills/obench-operate` section 1. The
suite reads files across the repository (docs, plans, queries, schemas, samples, tools), so copy the whole tracked
tree, with your uncommitted changes, not only `harness/`.

**Harness suite on a campaign controller** (its venv has the harness and pytest; about 6 minutes, about 650 tests).
Prefer a time when no unit is in a heavy phase, since the controller has 2 vCPU:

```bash
git ls-files -z | tar --null -czf - -T - | $CTL 'D=$(mktemp -d) && tar -xzf - -C $D && cd $D/harness && \
  nice -n 19 /opt/obench-campaign/venv/bin/python -m pytest -q -p no:cacheprovider tests > $D/pytest.log 2>&1; \
  echo rc=$?; tail -n 3 $D/pytest.log; echo D=$D'
$CTL 'rm -r <D>'                                   # when done
```

Check the real exit code (`rc=`), not the tail. A single file: `... pytest -q -p no:cacheprovider
tests/test_<name>.py`. Without a controller, any Linux host with Python 3.12 works after
`python3 -m venv v && v/bin/pip install -e "harness[test]"`.

**Every check:** `tools/check_all.sh [--skip-app]` on a build host with Python 3.12, cfn-lint, shellcheck, npm (Node
20+), git, the AWS CLI and ssh-keygen (`PY`, `CFN_LINT`, `SHELLCHECK`, `NPM` select them): harness, generator,
`tools/regen` tests, `tools/workloads_appendix.py --check`, the app build, cfn-lint, shellcheck. Run it as
`tools/check_all.sh > check.log 2>&1; echo rc=$?`.

**Without AWS** (from `harness/`, with the harness requirements): `python -m obench.cli plan <plan>` lists the steps,
`python -m obench.cli run --plan <plan> --dry-run --env fake --out <dir>` renders every query text, and `python -m
obench.cli run --plan ../plans/quick.yaml --tier XS --round-index 1 --env fake --runs <dir>` runs the conductor on fake
backends and writes a full run folder and report.

## 3. Rules for changes

- Change only what the fix needs, with a test in `harness/tests/` (or `generator/tests/`) that fails without it.
- After a change to `queries/catalog/`, `plans/`, `campaigns/` or `schemas/`, regenerate the workloads appendix with
  `python3 tools/workloads_appendix.py` and commit both files; `--check` fails when they are out of date.
- Shell scripts pass `shellcheck -S warning`; CloudFormation templates pass cfn-lint.
- Provision cloud resources only through the repository's templates and scripts, so a fresh account deploys with
  `deploy/up.sh`.

## 4. Data and repository hygiene

- Datasets come only from `generator/` (seeded, deterministic, scrubbed seed tables in `generator/seed/v3/`). The
  generator tests check that capture-host values are scrubbed; keep them passing.
- No identifiers of a real environment anywhere in the repository: account ids, host names, IP addresses, instance,
  volume or domain ids, bucket names, ARNs with account ids, key material. Use placeholders (`<account>`,
  `<profile>`, `<campaign-id>`, `<your-ip>/32`) and documentation addresses (`192.0.2.0/24`) in tests.
- Results and raw run data live in the S3 archives, never in git (G-12).
- Commit messages and docs state what changed and why in technical terms.

## 5. Ship a fix to a live stack

1. Tests pass remotely (section 2).
2. Harness or engine code: install the tree as the engine's code directory (`skills/obench-operate` section 5,
   "Install a code fix in the engine"), then `campaign rerun` for the affected units (installs the tree on both
   clients first, data kept) or `restart-<job>@<tag>` when the data must be loaded again.
3. Publisher (`harness/obench/mc/`, `harness/obench/campaign/status.py`): rerun `deploy/mc-hub.sh attach` from a
   checkout of the new code with the arguments `up` used (shown in the `up` log at `[5/7]`); the hub's own app is
   reused. It cleans and republishes only that deployment's documents.
4. Dashboard app (`mission-control/`): rebuild it on a temporary build host (`infra/mission-control/builder.sh up`,
   `infra/mission-control/build.sh`, `infra/mission-control/builder.sh down`, with the arguments `up` logs at `[5/7]`),
   then `deploy/mc-hub.sh attach ... --app <new archive>` (one controller is enough: the app is shared). Its tests:
   `npm test` in `mission-control/`.
5. Check the result: the `ready` or `rerun_started` event names the new code hash; `run_status.py units` shows the
   new attempts; the truth check stays ok.

---
name: obench-develop
description: Change observability-benchmark code safely (harness, campaign engine, Mission Control, deploy scripts, query catalog, generator). Use when fixing a bug found in a run, adding a test or a check, running the test suites or tools/check_all.sh, shipping a fix to a live stack, or preparing a commit for this repository.
---

# Change the code

## 1. Which copy of the code runs where

| Copy | Runs | Updated by |
|---|---|---|
| your checkout | `deploy/*.sh` | git |
| controller `/opt/obench-campaign/src` | the campaign engine; it ships this tree to the clients | `up` `[3/7]`, or by hand ([operations.md](../../docs/operations.md) section 5.4) |
| controller `/opt/obench-campaign/src-<name>` | an added campaign run with `--tree <commit>` | `deploy/campaign-add.sh --tree <commit> --replace` |
| client A and B `~/obench` | conductor, drivers, loaders, report | the engine: `preparing`, and a rerun when the engine's tree differs; the tree hash is checked on both clients |
| controller `/opt/obench-mc/` | Mission Control publisher, truth check, tunnel server | `deploy/mc-hub.sh attach` from a checkout of the new code |
| the hub's bucket | the app built from `mission-control/` | `deploy/mc-hub.sh attach ... --app <archive>` |

Before you change behaviour, read the section of [docs/design.md](../../docs/design.md) and the rows of
[docs/decisions.md](../../docs/decisions.md) that cover it. A change of method gets a new `D-xxx` row. Avoid
editing an existing row, and never remove, reorder or renumber one.

## 2. Run the checks on a build host

Never run the full suites on the operator workstation. The suites read files across the repository (docs, plans,
queries, schemas, samples, tools), so copy the whole tracked tree with your changes, not only `harness/`.

| Check | Command | About |
|---|---|---|
| one test file | `python -m pytest -q -p no:cacheprovider tests/test_<name>.py` (in `harness/`) | seconds |
| harness suite | `python -m pytest -q -p no:cacheprovider tests` (in `harness/`) | minutes |
| everything | `tools/check_all.sh > check.log 2>&1; echo rc=$?` | 20 to 25 min |

`tools/check_all.sh` needs Python 3.11+, cfn-lint, shellcheck, npm (Node 20+), git, the AWS CLI and ssh-keygen
([operations.md](../../docs/operations.md) section 8). Start a long run detached (`nohup ... > log 2>&1 &`) and read
the log later. Check the real exit code (`rc=`), not the tail of the output. A pipe returns the exit code of its last
command, so never gate a commit on `pytest ... | tail`.

Without AWS, from `harness/`: `python -m obench.cli plan <plan>`, `python -m obench.cli run --plan <plan> --dry-run
--env fake --out <dir>`, and `python -m obench.cli run --plan ../plans/quick.yaml --tier XS --round-index 1 --env fake
--runs <dir>` (a full run folder and report on fake backends).

## 3. Rules for changes

- Change only what the fix needs, with a test in `harness/tests/` (or `generator/tests/`) that fails without it.
- Keep the existing path working: gate a new capability behind a setting and pin the current behaviour in a test.
- After a change to `queries/catalog/`, `plans/`, `campaigns/` or `schemas/`, regenerate the workloads appendix with
  `python3 tools/workloads_appendix.py` and commit both files; `--check` fails when they are out of date.
- Documents that code reads keep their format: the rows of `docs/decisions.md`, `docs/test-plan.md` sections 7 and
  11, and `docs/test-purpose.md` sections 1 and 2.
- Shell scripts pass `shellcheck -S warning`; CloudFormation templates pass cfn-lint.
- Provision cloud resources only through the repository's templates and scripts.
- The harness never sets an OpenSearch cluster setting; it reads and records the domain's own values.

## 4. Data and repository hygiene

- Datasets come only from `generator/` (seeded, deterministic, from the scrubbed seed tables in `generator/seed/`).
  The generator tests check that capture-host values are scrubbed; keep them passing.
- No identifiers of a real environment in the repository, test data or commit messages: account ids, host names, IP
  addresses, instance or domain ids, bucket names, ARNs, key material. Use placeholders (`<account>`, `<profile>`,
  `<bucket>`, `<your-ip>/32`) and documentation addresses (`192.0.2.0/24`) in tests.
- Results and raw run data live in the S3 archives, never in git (gate G-12). A results page enters the repository
  only as the masked copy `obench report --public-copy` writes.
- Commit messages state what changed and why in technical terms.

## 5. Ship a fix to a live stack

Ask the operator first.

1. The checks pass on a build host (section 2).
2. Harness or engine code: install the tree in the engine ([operations.md](../../docs/operations.md) section 5.4),
   then `campaign rerun` of the affected units (data kept) or `restart-<job>@<tag>` when the data must be loaded again.
3. Publisher (`harness/obench/mc/`): run `deploy/mc-hub.sh attach` again from a checkout of the new code, with the
   arguments the `up` log shows at `[5/7]`.
4. Dashboard app (`mission-control/`): build it (`infra/mission-control/build.sh`), run `npm test` in
   `mission-control/`, then `deploy/mc-hub.sh attach ... --app <archive>`.
5. Check the result: the `rerun_started` or `ready` event names the new code hash, `run_status.py units` shows the new
   attempts, and the dashboard's truth check stays ok.

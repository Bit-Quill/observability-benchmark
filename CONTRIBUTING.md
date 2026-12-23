# Contributing

How to set up for development, which checks to run, and the rules every change follows. [README.md](README.md) explains
the project; [docs/design.md](docs/design.md) describes the components.

## How contributions are handled

We accept contributions on a best-effort basis: we cannot promise to review or merge a change by a given date. With
each pull request, share:

- the test artifacts that show the difference the change makes: the output of the checks below and, for a change
  that can affect results, the reports of a run before and after the change, with the figures that differ;
- the exact environment you tested in: the commit, the campaign spec and plan, the region and Availability Zone ID,
  the instance types and storage, the OpenSearch version and service software version, the ClickHouse version, and
  the data tier and seed.

Leave out environment identifiers, as [No environment identifiers](#no-environment-identifiers) describes.

## Set up

Use a Linux build host with Python 3.12, Node 20 or later, git, the AWS CLI v2, OpenSSH, cfn-lint and shellcheck. The
checks need no AWS account: some tests run the AWS CLI with fake credentials and no network.

```
python3.12 -m venv venv
venv/bin/pip install -e "harness[test]"
```

These packages also cover the generator tests. To run the conductor on fake backends, without AWS, run this from
`harness/`:

```
python -m obench.cli run --plan ../plans/quick.yaml --tier XS --round-index 1 --env fake --runs <dir>
```

### Secret scanning

Install the hooks once per clone, before your first commit. They need gitleaks (`brew install gitleaks`, or the
[release binary](https://github.com/gitleaks/gitleaks/releases)), [pre-commit](https://pre-commit.com/) and Python 3.12
as `python3`:

```
tools/install_hooks.sh
```

`tools/check_all.sh`, and `npm ci` or `npm install` in `mission-control/`, run the same script, so a forgotten step is
caught there. To get the hooks in every new clone of any repository, set them up once per machine instead:

```
git config --global init.templateDir ~/.git-template
pre-commit init-templatedir -t pre-commit -t pre-push ~/.git-template
```

Each commit is then scanned for secrets with gitleaks, and each push for environment identifiers. GitHub push
protection and the `scan` workflow repeat the checks. If a finding is a verified fake value, add a narrow entry to
`.gitleaks.toml` with the reason. If it is real, revoke or rotate it first, then remove it; do not bypass the check.

## Checks

`tools/check_all.sh [--skip-app]` runs the checks below and exits 0 only when all pass. `--only <check>[,<check>...]`
runs the named checks only; `--list` prints their names. `PY`, `CFN_LINT`, `SHELLCHECK` and `NPM` select the tools.
Check the real exit code:

```
PY=venv/bin/python tools/check_all.sh > check.log 2>&1; echo rc=$?
```

| Check | Command |
|---|---|
| harness | `cd harness && python -m pytest -q -p no:cacheprovider -n auto tests` (in parallel, one worker per CPU) |
| generator | `cd generator && python -m pytest -q -p no:cacheprovider tests` |
| data regeneration tools | `cd tools/regen && python -m pytest -q -p no:cacheprovider .` |
| figures | `cd tools/figures && python -m pytest -q -p no:cacheprovider .` (needs `tools/figures/requirements.txt`) |
| workloads appendix | `python3 tools/workloads_appendix.py --check` |
| ClickStack texts | `python tools/clickstack_overlay.py --check` (the harness suite checks it too) |
| environment identifiers | `python3 tools/check_identifiers.py` ([No environment identifiers](#no-environment-identifiers)) |
| dashboard app | in `mission-control/`: `npm ci`, `npm run typecheck`, `npm run build`, `npm test` |
| templates and scripts | cfn-lint on `infra/campaign/base.yaml` and `infra/mission-control/template.yaml`; `shellcheck -S warning` on the scripts |

The same checks run on every pull request and on every push to main, in the GitHub Actions workflow
`.github/workflows/checks.yml`; it also runs actionlint on the workflows.

A change of behaviour comes with a test that fails without the change. Extend the topic test file that covers the
behaviour (for example `harness/tests/test_campaign.py`), or add a test to it; add a new topic file only for a new
topic. Every test must pass alone and in a parallel run (`-n auto`), so a test does not depend on another test or on
the order of the tests.

## Rules for changes

### Decision log

[docs/decisions.md](docs/decisions.md) has one row per decision, with the columns ID, Date, Decision, Alternatives and
Reason. A change of method gets a new row at the end that names the rows it supersedes. Avoid editing existing rows:
keep edits to corrections and clearer wording that do not change what a row decided. Never remove, reorder or
renumber a row, because code, plans and reports cite rows by id.

### Generated files

Never edit them by hand. Regenerate them and commit them with the change that caused them.

| File | Regenerate with | After a change to |
|---|---|---|
| `docs/workloads-appendix.md`, the generated part of `docs/workloads.md` | `python3 tools/workloads_appendix.py` | `queries/catalog/`, `plans/`, `campaigns/`, `schemas/`, `samples/`, section 7 of `docs/test-plan.md` |
| `queries/catalog/clickstack.yaml` | `python tools/clickstack_overlay.py` | `queries/catalog/queries.yaml` |
| `harness/tests/fixtures/report-ref/` | `OBENCH_WRITE_REPORT_REF=1 python -m pytest -q -p no:cacheprovider tests/test_report_reference.py` in `harness/` | the report builder, or a document text the reports show |

After you rewrite the report references, decompress the old and new files and confirm that only the intended text
differs.

### Machine-read documents

The code parses the decision log, `docs/test-plan.md` sections 7 (test cases) and 11 (gates), and `docs/test-purpose.md`
sections 1 and 2. Keep their table format and every id. Code comments cite document sections by number (for example
`docs/operations.md section 7`): keep each number on its topic, or update every comment that cites it.

### Pre-built bodies

The tier M OS-OPT bulk bodies are built once, and their manifest records `obench.loaders.prebuilt.code_hash()`. The
loader refuses bodies with another hash. The hash covers `harness/obench/loaders/{osdocs,placement,prebuilt}.py`,
`harness/obench/osmapping.py` and the logs and spans index bodies in `schemas/opensearch/` and
`schemas/opensearch/legacy/`: a change to them means building the bodies again. Print the hash from `harness/` with
`python -c "from obench.loaders import prebuilt; print(prebuilt.code_hash())"`. For the published bodies it is
`04e1918f07b93d51...`.

### No environment identifiers

Code, docs, data, tests and commit messages contain no real account ids, host names, endpoints, IP addresses, instance
ids, bucket names or ARNs. Use placeholders (`<account>`, `<profile>`, `<bucket>`, `<your-ip>/32`) and documentation
addresses (`192.0.2.0/24`). Datasets come only from `generator/`. Raw run data stays in the run archives; a published
page goes under `results/` as a public copy ([results/p1-os39-np2/README.md](results/p1-os39-np2/README.md)).
The `scan` workflow rejects a pull request that adds such a value or a secret, in its files, its commits or their
messages. Run the same check locally with `python3 tools/check_identifiers.py --commits origin/main..HEAD`; a fake
value that the check reports goes in `tools/check_identifiers.allow`, with the reason.

### Cloud resources

Provision cloud resources only through the repository's templates and scripts, so that a fresh account deploys with
`deploy/up.sh`.

### Licence headers

The code is licensed under the Apache License 2.0. A new source file (Python, shell, YAML, SQL, TypeScript) starts with
the comment `SPDX-License-Identifier: Apache-2.0`, after the shebang line if there is one. A file copied from a third
party keeps its own licence header and is listed in [docs/third-party.md](docs/third-party.md) and [NOTICE](NOTICE).

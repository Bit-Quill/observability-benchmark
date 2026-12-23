# Working in this repository with a coding agent

This repository benchmarks Amazon OpenSearch Service with the Optimized engine (OS-OPT) against open-source
ClickHouse (CH) on matched hardware. It holds the method (`docs/`), the data generator (`generator/`), the queries
(`queries/`), the `obench` harness (`harness/`), the deploy scripts (`deploy/`, `infra/`) and the dashboard app
(`mission-control/`). [README.md](README.md) has the document map; [docs/operations.md](docs/operations.md) is the
operator manual; [docs/glossary.md](docs/glossary.md) defines the labels.

## Skills

The skills use the Agent Skills layout: `skills/<name>/SKILL.md` with `name` and `description` in its front matter,
and longer material in `skills/<name>/references/`. Load the skill that matches the task. Each skill names the next
one.

| Skill | Load it when |
|---|---|
| [skills/obench-run/SKILL.md](skills/obench-run/SKILL.md) | you deploy a campaign: prerequisites, versions, datasets, `deploy/up.sh`, Mission Control access |
| [skills/obench-operate/SKILL.md](skills/obench-operate/SKILL.md) | a campaign is running: watch it, read its phases, triage, rerun, hold or stop |
| [skills/obench-results/SKILL.md](skills/obench-results/SKILL.md) | a job is finished or halted: find, check and rebuild reports, pull evidence, tear down |
| [skills/obench-develop/SKILL.md](skills/obench-develop/SKILL.md) | you change code: run the checks remotely, ship a fix to a live stack, keep the data clean |

## Rules

1. **Stacks cost money every hour they are up**, whether or not they run tests. A stack of the published topology
   costs about $11.5 per hour at list prices, before storage ([cost model](docs/test-plan.md#12-cost-model)). Deploy
   and tear down only when the operator asks. Everything `deploy/up.sh` creates has a `TTL` tag (default: 60 days
   after `up`, set by `--ttl`). At the TTL a schedule stops the EC2 hosts of a stack, and 12 hours later a second
   schedule deletes its OS-OPT domain. Nothing deletes the controller: `deploy/down.sh` removes it and checks that
   nothing is left (`DOWN=ok verified empty`). A job with `teardown: false` keeps its stack after the round. Tell the
   operator which stacks are up and until when.
2. **Credentials come only from the operator's named AWS profile.** Pass `--profile <profile>` to every script and
   AWS CLI command. Do not read, copy or print credential files, private keys or the dashboard password. The scripts
   print the command that reads the password: give it to the operator.
3. **Run heavy work off the workstation.** The test suites, `tools/check_all.sh`, report builds and data generation
   run on a controller, a client or a temporary build host, never on the machine that runs `deploy/*.sh`.
4. **Watch with scripts, not with model turns.** `tools/run_status.py` gives the state in one call, and `--wait`
   returns when something needs a look.
5. **No environment identifiers in the repository.** Datasets come only from `generator/`. Code, docs, data, tests
   and commit messages contain no real account ids, host names, endpoints, IP addresses, instance ids, bucket names
   or ARNs. Use placeholders such as `<account>`, `<profile>`, `<bucket>`, `<campaign-id>` and `<your-ip>/32`.
6. **Stop runs through the engine.** Use the signals and commands of the `obench-operate` skill. Do not kill
   conductor or loader processes by hand: the step record stays `running`, and a half-done load leaves a partial
   index or table.
7. **A quick-mode report is a functional check.** Its numbers are not results, and its report says "QUICK MODE:
   functional check, not for comparison".
8. **Install the secret hooks before your first commit in a clone:** run `tools/install_hooks.sh` and act on any
   warning it prints. Never bypass them with `--no-verify`, and never allowlist a value that you have not verified as
   fake ([Secret scanning](CONTRIBUTING.md#secret-scanning)).

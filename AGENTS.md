# Working in this repository with a coding agent

This repository holds a benchmark of Amazon OpenSearch Service with the Optimized engine for log analytics ("OS-OPT")
against open-source ClickHouse ("CH") on matched hardware: the plans and decisions (`docs/`), the data generator
(`generator/`), the query catalog (`queries/`), the harness (`harness/`, the `obench` package: conductor, drivers,
gates, report, campaign engine, Mission Control publisher), the deploy scripts (`deploy/`, `infra/`) and the
dashboard app (`mission-control/`). [README.md](README.md) has the document map; [docs/operations.md](docs/operations.md)
is the operator manual.

## Skills

The skills under `skills/` use the Agent Skills layout (`skills/<name>/SKILL.md` with `name` and `description` in its
front matter, longer material in `skills/<name>/references/`). Load the one that matches the task; each names the
next one.

| Skill | Load it when |
|---|---|
| [skills/obench-run/SKILL.md](skills/obench-run/SKILL.md) | deploying a campaign: prerequisites, target versions, datasets, `deploy/up.sh`, Mission Control access (the account's hub, `deploy/mc-hub.sh`), confirming the run started |
| [skills/obench-operate/SKILL.md](skills/obench-operate/SKILL.md) | a campaign is running: watching it without polling turns, what each phase means, what is expected and not an error, triage, recovery (rerun, restart, hold, stop) |
| [skills/obench-results/SKILL.md](skills/obench-results/SKILL.md) | a job is done or halted for good: where the reports are, checking or rebuilding them, pulling evidence, `deploy/down.sh` (final publish into the hub) and the verify-empty check, another round |
| [skills/obench-develop/SKILL.md](skills/obench-develop/SKILL.md) | changing harness, engine, dashboard or deploy code: running the checks remotely, shipping a fix to a live stack, data hygiene |

## Hard rules

1. **Never leave a stack running.** Every stack costs money per hour whether or not it runs tests. A campaign ends
   with `deploy/down.sh` printing `DOWN=ok verified empty`. A halted job keeps its stack: recover it, or tear it
   down. Everything `up` creates carries a `TTL` tag (default: now + 2 days); the EC2 hosts of a stack stop at its TTL,
   its OS-OPT domain is deleted 12 hours later, and nothing deletes the controller except `down`. The account's
   Mission Control hub (`obench-mc-hub`, D-109) is the one long-lived exception: it costs under $1 a month at rest,
   keeps every past run, `down` never deletes it, and only the operator decides to (`deploy/mc-hub.sh down`).
2. **Credentials come only from the operator's named AWS profile** (`--profile <profile>` on every script, `aws ...
   --profile <profile>`). Do not read, copy or print credential files, private keys or the dashboard password. The
   scripts print the command that reads the password; hand it to the operator.
3. **Heavy work runs off the operator machine.** The harness test suite, `tools/check_all.sh`, report builds and data
   generation run on a campaign controller or a temporary build host, never on the workstation that runs
   `deploy/*.sh`.
4. **Watch with scripts, not with model turns.** `tools/run_status.py` answers "what is the state" in one call and can
   block until something changes (`--wait`); the expected durations in the skills say how long to wait.
5. **Generated data only, and no environment identifiers in the repository.** Datasets come from `generator/`. No
   real account ids, host names, IP addresses, instance ids or bucket names of a real environment in data, samples,
   docs, tests or commit messages: use placeholders such as `<account>`, `<profile>`, `<campaign-id>`,
   `<your-ip>/32`.
6. **Stop runs through the engine.** Use the signals and commands in `skills/obench-operate`; never kill conductor or
   loader processes by hand (the step record stays `running` and a half-done load leaves a partial target).
7. **A quick-mode report is a functional check.** Its numbers are not results ("QUICK MODE: functional check, not for
   comparison").

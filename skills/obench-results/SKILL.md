---
name: obench-results
description: Collect, check and keep the results of an observability-benchmark campaign, then tear the environment down and verify it is empty. Use when a job is done or halted for good, to find or rebuild a run report, merge rounds, pull evidence before teardown, run deploy/down.sh, or start another round.
---

# Results, teardown and the next round

Shortcuts as in `skills/obench-operate` (`S`, `CTL`, `H`, `PYC`). `<data-bucket>` is `obench-data-<campaign-id>-<account>`
(the `DataBucket` output of stack `obench-<campaign-id>-base`).

## 1. Check the job finished cleanly

```bash
$CTL "python3 $H/src/tools/run_status.py campaign"     # STATE=done; job note "torn down and verified empty"
$CTL "grep -c report_failed $H/logs/engine.log"         # 0: the run built its own report
$CTL "tail -n 3 /opt/obench-mc/truth.log"               # the dashboard matches the engine's files
aws s3 ls s3://<data-bucket>/runs/<stack-run>/conductor/<run>/report/ --profile <profile>   # index.html, summary.md, non-empty
```

`done` means the engine archived the run, mirrored it to the central prefix, tore the stack down and verified it
gone. For a smoke round also expect 53 units, none `failed` or `invalid`, and the 2 TC-SER-03 units `skipped`
(`skills/obench-operate` section 4). Mission Control lists the round's report with its tier once the conductor has
archived it. The hub keeps the campaign's dashboard documents and published reports after `down` (a past run in its
picker, "ended ..., data frozen"); the run archives themselves go with the data bucket (section 3).

## 2. Where everything is

| What | Where |
|---|---|
| a conductor run's archive | `s3://<data-bucket>/runs/<stack-run>/conductor/<run>/` (aborted attempts under `runs/<stack-run>/aborted-<n>/<run>/`) |
| the central campaign mirror (all stacks, all accounts) and the engine's job records | `s3://<data-bucket>/runs/<campaign-id>/<stack-run>/` (`records/record-*.json`, the loader sweep, `env.json`) |
| per run | `run.json`, `versions.lock.json` (versions and hashes), `state.json`, `events.jsonl`, `report/index.html`, `summary.md`, `report.json` |
| per unit | `<unit>/manifest.json` (attempts), `<unit>/a<k>/` with `result.json`, `gates.json`, `requests.parquet`, `answers-*.json`, `raw-*.jsonl.gz` (the answer units' response bodies as received, D-130), `validation.json`, `health-*.json`, `g08-*.json`, `compat/`, `env/`, `telemetry/` |
| engine state and status | `$H/state/campaign-state.json`, `$H/www/campaign-status.json`, `$H/state/audit.jsonl` on the controller (gone after `down`) |

[docs/design.md](../../docs/design.md) section 7 describes each file.

## 3. Keep the evidence before `down`

`down` deletes the data bucket with every archive in it, and the controller. Copy what you keep first, to a bucket
or a machine that stays:

```bash
$CTL "aws s3 cp $H/state/campaign-state.json s3://<data-bucket>/runs/<campaign-id>/engine/ && aws s3 cp $H/www/campaign-status.json s3://<data-bucket>/runs/<campaign-id>/engine/"
aws s3 sync s3://<data-bucket>/runs/<campaign-id>/ s3://<archive-bucket>/<campaign-id>/ --profile <profile>   # server-side copy
```

The first line puts the engine's state beside the archive (the controller's role may write its data bucket); the
second copies the whole campaign prefix to `<archive-bucket>`, a bucket you own that outlives the campaign. For a
local copy without the large request files: `aws s3 sync s3://<data-bucket>/runs/<campaign-id>/ <dir>/ --exclude
'*.parquet' --profile <profile>`.

## 4. Rebuild a report from the archive

When a run has no report (`report_failed`, `report_error` in its `state.json`) or a report must be rebuilt with a
newer report code, build it on the controller, which has the full code tree, not on the workstation:

```bash
$CTL 'T=$(mktemp -d) && aws s3 sync s3://<data-bucket>/runs/<stack-run>/conductor/<run>/ $T/<run>/ --only-show-errors \
  && cd /opt/obench-campaign/src/harness && /opt/obench-campaign/venv/bin/python -m obench.cli report <run> --runs $T \
  > $T/report.log 2>&1; echo rc=$?; tail -n 3 $T/report.log; ls -l $T/<run>/report/; echo T=$T'
$CTL 'aws s3 sync <T>/<run>/report/ s3://<data-bucket>/runs/<stack-run>/conductor/<run>/report/ --only-show-errors'
```

Read the saved cause before rebuilding. The report reads `requests.parquet` for its per-request readings, so sync the
run folder whole. The publisher lists an uploaded report within a few minutes. Build it from the same code tree that
wrote the run when report options changed since (a merged report fails with `unrecognized arguments` otherwise).

**Merged report across rounds.** The engine builds it itself once every job has ended (D-113; a campaign of several
tiers gets one report per tier, `<campaign>-<tier>`, as soon as that tier's jobs end, D-117,
`docs/operations.md` 6.2): Mission Control lists it as the campaign's merged report, served from
`$H/www/reports/<campaign>/` (`<campaign>-partial` when a job did not end done or a run has failed units). Check
its outcome (also in `campaign_report` of `$H/state/campaign-state.json`) before reading it:

```bash
$CTL "grep -E 'report_(started|ready|failed)' $H/logs/engine.log | tail -n 3"   # the merged report's events
```

On `failed`, read `$H/campaign-report/<dir>/build.log` and `progress.json`, fix the cause, then build it again
(the engine builds on its next poll; with no engine running the command builds in the foreground):

```bash
$CTL "$PYC campaign report --bindings $H/bindings.yaml"          # --force: also while a job has not ended
```

By hand, for another set of runs (from `harness/` with the harness requirements, on the controller or a build host):

```bash
python -m obench.cli report --campaign runs/<round-1-run> runs/<round-2-run> runs/<round-3-run> \
    --post runs/<round-1-post-plan> ... [--val runs/<val-run> ...] [--repro runs/<repro-run> \
    --repro-post runs/<repro-post-plan>] --out merged/ [--rehearsal runs/<run>]
```

It gives the ratio per stack, the geometric mean across stacks and the between-stack spread, over the queries
every round kept (D-114); the reproduction round (P4) is shown apart against the rounds' CIs; superseded attempts
stay labelled and only current attempts are scored. Quick mode merges one report per tier by itself.

To compare campaigns (OpenSearch versions or flavours, D-189): `python -m obench.cli report --compare
www/reports/<campaign A>/ www/reports/<campaign B>/ ... --out compare/` (compare.html and compare.json, per dataset
tier, the first campaign as the reference), or **Compare** in Mission Control (tick the campaigns, then Download).

## 5. Tear down and verify

Jobs with `teardown: false` keep their stacks after the round, loaded (D-118): the engine warns about them every
12 h. `deploy/down.sh` removes the controller, the data bucket and every stack of the deployment, kept stacks
included, so run it only when the kept stacks are no longer wanted.


Renew the profile's credentials first: a describe call that fails is counted as unknown, not gone.

```bash
./deploy/down.sh --profile <profile> --campaign-id <campaign-id> [--account-profile b=<profile-of-account-b>] \
    > down-<campaign-id>.log 2>&1; echo rc=$?; tail -n 5 down-<campaign-id>.log
```

`down` first publishes the campaign's final state into the Mission Control hub and removes the controller's allowlist
entry (`[2/5]`, `deploy/mc-hub.sh detach`); if that fails it stops and keeps the controller, so run it again. It
never deletes the hub. Success is `DOWN=ok verified empty` and `~/.obench/<campaign-id>/verify-empty.json` with
empty `left` and `unknown`.
On any other result read the log, fix the cause (often credentials) and run `down` again: it continues from what is
left. Each CloudFormation delete waits up to 30 minutes. Do not delete the state directory before `DOWN=ok`; it holds
the bindings and the controller key that `down` uses.

## 6. Another round

A new round after a finished job is a new environment: `deploy/up.sh` with a new `--campaign-id` and its own state
directory (`--state`, default `~/.obench/<campaign-id>`), which gives a new controller attached to the same hub
dashboard, where the earlier round stays selectable as a past run. The hub reuses its own app; pass `--app <archive>`
only to update it. Results of different service-software builds or ClickHouse
releases are never pooled.

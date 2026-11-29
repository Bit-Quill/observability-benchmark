---
name: obench-results
description: Collect, check and keep the results of an observability-benchmark campaign, build the merged, summary and combined reports, and tear the environment down when the operator asks. Use when a job is done or halted for good, to find or rebuild a report, compare campaigns, copy the evidence to a bucket that stays, or run deploy/down.sh.
---

# Results, reports and teardown

Shortcuts as in `skills/obench-operate` (`S`, `CTL`, `H`, `PYC`, `B`). `<data-bucket>` is the `DataBucket` output of
the stack `obench-<id>-base`. `<home>` is `$H` for the controller's campaign and `$H/instances/<name>/home` for an
added one. The full reference is [docs/operations.md](../../docs/operations.md) section 6.

## 1. Check the job ended cleanly

```bash
$CTL "python3 $H/src/tools/run_status.py campaign"          # STATE=done when every job is done
$CTL "grep -E 'report_(started|ready|failed)' $H/logs/engine.log | tail -n 5"   # added: $H/instances/<name>/engine.log
$CTL "ls <home>/www/reports/"                                # one directory per merged report and summary
```

`done` means the engine archived the run and mirrored it to the central prefix. With `teardown: false` (the
published specs) the stack stays up and loaded: say so in your report. A merged report whose name ends in
`-partial` means a job did not end `done` or a run has failed units.

## 2. Where everything is

| What | Where |
|---|---|
| a conductor run | `s3://<data-bucket>/runs/<stack-run>/conductor/<run>/` (aborted attempts under `runs/<stack-run>/aborted-<n>/`) |
| the campaign mirror and the engine's job records | `s3://<data-bucket>/runs/<id>/<stack-run>/` |
| per run | `run.json`, `versions.lock.json`, `state.json`, `events.jsonl`, `report/index.html`, `summary.md` |
| per unit | `<unit>/manifest.json` (attempts), `<unit>/a<k>/` (`result.json`, `gates.json`, `requests.parquet`, `answers-*.json`, `raw-*.jsonl.gz`, `validation.json`) |
| merged report of a group | `<home>/www/reports/<campaign>-<group>/` |
| one-page summary | `<home>/www/reports/<campaign>-summary/` |
| engine state and status | `<home>/state/campaign-state.json`, `<home>/www/campaign-status.json` |

[docs/design.md](../../docs/design.md) section 7 describes each file.

## 3. Rebuild a merged report

Read the cause first (`campaign_report` in the campaign state, `<home>/campaign-report/<dir>/build.log`), fix it,
then:

```bash
$CTL "$PYC campaign report --bindings $B"          # --force: also while a job has not ended
```

With the engine running this writes a signal and the engine builds on its next poll. Build reports from the same code
tree that wrote the runs; another tree can fail with `unrecognized arguments`. A single run's report:
`$PYC report <run> --runs <dir>` on the controller, after `aws s3 sync` of the whole run folder (the report reads
`requests.parquet`).

## 4. Combined summary and comparisons

The page in `results/p1-os39-np2/` combines both published campaigns from their raw unit records:

```bash
$CTL "$PYC report --combined p1-os39-np2 p1-os39-np2-w2 --bindings $H/bindings.yaml --out <dir>"
$CTL "$PYC report --public-copy <dir>/summary.html <dir>/public.html"
```

The build checks every number with a second implementation and writes nothing (exit 2) on a difference.
`--public-copy` masks bucket names, ARNs and endpoints for a copy outside the account, and refuses to write while an
identifier is left. Compare campaigns with `$PYC report --compare <home>/www/reports/<A>/ <home>/www/reports/<B>/ --out
<dir>`, or **Compare** in Mission Control.

Before you report a number or a comparison, read it from the report files (`campaign-report.json`, `summary.json`)
and say which campaign, tier and system it holds for.

## 5. Keep the evidence

`down` deletes the data bucket with every archive. Before it, copy the campaign prefix to a bucket that stays:

```bash
aws s3 sync s3://<data-bucket>/runs/<id>/ s3://<archive-bucket>/<id>/ --profile <profile>
```

## 6. Tear down (only when the operator asks)

`deploy/down.sh` removes the controller, the data bucket and every stack of the deployment, kept stacks included.
Renew the credentials first: a describe call that fails counts as unknown, not gone.

```bash
./deploy/down.sh --profile <profile> --campaign-id <id> > down-<id>.log 2>&1; echo rc=$?; tail -n 5 down-<id>.log
```

Success is `DOWN=ok verified empty` and `~/.obench/<id>/verify-empty.json` with empty `left` and `unknown`. On any
other result, fix the cause and run it again: it continues from what is left. Keep the state directory until
`DOWN=ok`. The Mission Control hub keeps the campaign's documents as a past run; `down` never deletes it.

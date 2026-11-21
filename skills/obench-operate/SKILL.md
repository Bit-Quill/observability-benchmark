---
name: obench-operate
description: Watch, triage and recover a running observability-benchmark campaign. Use when a campaign deployed with deploy/up.sh is running or halted, to check its state or ETA cheaply, to read a failed unit, to decide whether a gate result is expected, or to rerun units, restart a round, hold, release or stop a job, or fix a host on a live stack.
---

# Operate a running campaign

Placeholders as in `skills/obench-run`: `<campaign-id>`, `<profile>`, `<controller-ip>`, plus `<job>` (a job id of
the spec, for example `smoke`), `<stack-run>` (the job's `stack` in the status, `<campaign-id>` + stack name in lower
case) and `<run>` (a conductor run id).

## 1. Shell shortcuts

```bash
S=~/.obench/<campaign-id>
CTL="ssh -F /dev/null -i $S/keys/obench-<campaign-id>-ctl.pem -o UserKnownHostsFile=$S/known_hosts ubuntu@<controller-ip>"
H=/opt/obench-campaign
PYC="cd $H/src/harness && $H/venv/bin/python -m obench.cli"        # on the controller
```

Client A of a stack (runs the conductor; code `~/obench`, venv `/opt/obench/venv`, run folders `~/runs/<run>/`),
from the controller:

```bash
ssh -F /dev/null -i $H/keys/obench-<stack-run>.pem -o UserKnownHostsFile=$H/stacks/<stack-run>/known_hosts \
    ubuntu@<clients[0].public_ip in $H/stacks/<stack-run>/env.json>
```

Client B and the ClickHouse hosts are reached from client A with `-i /opt/obench/keys/intra` and the
`private_ip` values of `clients` and `ch.hosts` in `~/run/env-run.json`. The OS-OPT domain is reached only by signed
HTTPS from the clients.

## 2. Watch without spending model turns

One call answers "what is the state", and `--wait` blocks until something needs a look:

```bash
$CTL "python3 $H/src/tools/run_status.py campaign"                 # one line per job, newest alerts, STATE=...
$CTL "python3 $H/src/tools/run_status.py campaign --wait 1500"     # returns early on attention or done
$CTL "python3 $H/src/tools/run_status.py units <stack-run>"        # one line per unit of the newest run on client A
```

The last line is `STATE=running|attention|done`; exit codes 0 running, 1 attention, 2 unreadable, 3 done. Attention
means a job is `halted`, `rejected`, `failed_deploy` or `teardown_unverified`, a job lists failed units (of any of its
conductor runs, main or post-plan), its conductor is over the memory guard or was killed out of memory, a new alert
appeared during the wait, or the status file is older than 10 minutes. Pick the wait from the table below; keep one
call under your tool's time limit (25 minutes is a safe default) and loop. A no-model watcher works the same way: a
shell loop on the operator machine that runs the `--wait` call and notifies on any exit code other than 0.

| Stage (smoke stack, tier S) | About |
|---|---|
| `deploying` (OS-OPT domain, ClickHouse hosts, clients) | 15 min |
| `checking` + `preparing` (guards, code and data on both clients) | 2 to 5 min |
| `running`: whole round, 53 units, loads included | 1 h 30 min |
| `restart`: new attempt, data loaded again before the units | add about 30 min |
| `archiving` + `tearing_down` (mirror, teardown, verify) | 16 min |

Other read-only views: `$CTL "cat $H/www/campaign-status.json"` (the full status: job phase, current unit, units
done, failed units, halts, ETA, spend at list price, events), `$CTL "tail -n 50 $H/logs/engine.log"`, and on client A
`~/runs/<run>/progress.json` (running unit, step, offered rate, interim p99) and `~/runs/<run>.log`. Mission Control
shows the same for a person (matrix, unit panels with attempts and failures, events, reports).

## 3. Job phases

| Phase | Meaning | Normal next |
|---|---|---|
| `pending`, `queued` | waiting for dependencies, then for vCPU capacity | `deploying` |
| `deploying`, `recovering` | `obench deploy` + `obench wait` (detached); `recovering`: a capacity error or a retry tears down first | `checking` |
| `checking` | dataset ready, guards: AZ ID, instance types, ClickHouse tag, OS-OPT service software (G-01) | `preparing`; `rejected` on a G-01 mismatch (the stack is kept) |
| `preparing`, `ready` | code tree and dataset on both clients, hashes checked; `ready` names the code hash | `running` |
| `running` | conductor running; one automatic `--resume` on a halt that is not a gate decision or the failed-units rule | `archiving` |
| `halted` | waits for an operator: a conductor halt (failed units, a gate), or a second infrastructure failure (deploy, readiness, preparation; the note says which). The stack keeps running and costing | see section 5 |
| `rerunning` | a `campaign rerun` request is running (Mission Control: `recovering`) | `running` or back to `halted` |
| `held` | a hold signal is in force; nothing new is started | `release` signal |
| `aborting` | a restart is archiving the attempt under `aborted-<n>/` and dropping its load targets | `preparing` (current code tree) |
| `archiving`, `tearing_down` | archive mirrored to the central prefix, stack torn down and verified | `done` |
| `teardown_unverified` | a describe call failed instead of answering not-found (often expired credentials) | rerun `deploy/down.sh` with fresh credentials |
| `done` | archived, torn down, verified empty | `skills/obench-results` |

When every job has ended (done, halted, failed_deploy or rejected), the engine builds the campaign's merged report
in the background (D-113; `campaign_report` in the campaign state, events `report_started`, `report_ready`,
`report_failed`) and stays up until it is ready or failed, about 6 minutes for tier S. A failure is an alert and
changes nothing else; `skills/obench-results` section 4 has the checks and the rebuild (`$PYC campaign report
--bindings $H/bindings.yaml`).

The conductor's own state (`state.json` of the run): `preflight`, `qualifying`, `compat`, `loading`, `validating`,
`measuring`, `reporting`, `reported`, `archived`, or a halt: `halted`, `qual_failed`, `compat_blocked` (G-01 or
G-11), `blocked_answers` (G-03 after a load). It halts after 2 failed units (plan key `halt.failed_units`).

## 4. Expected results that are not errors

- **G-16 fails before every run and TC-SER-03 is `skipped` on both sides** (2 units on smoke-S). The cold test is
  not run on the tested OS-OPT build (D-43); G-16 is not blocking (D-49).
- **G-07 rejections above the knee.** In sweeps, ClickHouse answers error code 202 (`TOO_MANY_SIMULTANEOUS_QUERIES`) and
  OS-OPT HTTP 429, a circuit-breaker response or HTTP 500 "rejected execution of" past its limit. They
  are counted as rejections; G-07 warns only when a scored step has them and fails only on errors of 0.1% or more in
  a scored step.
- **G-02 `warn` and G-13 `warn`:** queries whose answers do not match (G-02) or whose result size is over the limit
  (G-13) are left out of the scored set; the unit stays valid. Read the per-query verdicts in the TC-VAL-01 attempt's
  `validation.json`.
- **G-20 in TC-VAL-02:** a query empty on both systems in more than 25% of its literal sets is left out of the
  scored set (D-98); not blocking.
- **Queries marked `unsupported`** in `queries/catalog/queries.yaml` (an `unsupported:` entry with the reason) are
  listed in TC-CAP-01 and timed on neither engine.
- **Any `warn` gate** is recorded, not blocking; read its `detail` and `values` in `gates.json`.
- **A `D-77 not saturated:` failure or a knee search without a knee** is a result of the test, not a fault of the
  run, and does not count toward the halt rule.

## 5. When something fails

1. Read it: `run_status.py units <stack-run>` gives each unit's status, non-pass gates and error. Then on client A,
   `<unit>/manifest.json` (attempts, `status`, `result_status`, `gates_failed`, `error`), `<unit>/a<k>/gates.json`
   (`gate`, `status`, `blocking`, `detail`, `values`, `evidence`), `<unit>/a<k>/result.json` (`traceback` for an
   `error` attempt, `saturation` and `d77` for throughput units) and `~/runs/<run>.log`. Known symptoms and causes:
   [references/triage.md](references/triage.md).
2. Decide the recovery:

| Situation | Do |
|---|---|
| failed units, data loaded and intact, no code change needed | `campaign rerun` (below) |
| failed units caused by a harness bug | fix it, run the checks remotely (`skills/obench-develop`), install the tree in the engine (below), then `campaign rerun`: it installs the engine's tree on both clients first |
| G-03 row check failure, a load stopped half-way, or a code change that needs new data | `restart-<job>@<tag>`: new attempt, data loaded again |
| a guard rejected the stack (`rejected`, event `g01_mismatch`: the service software differs from the pin) | the stack is kept and keeps costing: tear it down with `deploy/down.sh`, move the pin (`skills/obench-run` section 4), deploy a new campaign |
| you need the stack quiet (manual test, host fix) | `hold-<job>@<tag>`, later `release-<job>@<tag>` |
| stop after the running unit | on client A, `cd ~/obench/harness && /opt/obench/venv/bin/python -m obench.cli stop <run> --runs ~/runs`, or Stop in Mission Control; `obench run ... --resume` with the same options and run id continues |
| give up on the job | let it halt, then `deploy/down.sh` (`skills/obench-results`) |

**Rerun units on the loaded data** (the job must be `halted` or between steps, no obench process on client A, both
clients under 10% CPU; otherwise the engine refuses with the reason, event `rerun_refused`):

```bash
$CTL "$PYC campaign rerun --bindings $H/bindings.yaml <job> r1-TC-SER-01-os,r1-TC-SER-01-ch --reason '<why>'"
```

Units are `r<round>-<test>-<os|ch|both>`. The engine runs `obench rerun` for each, units of the same engine one after
another in the order given and different engines at the same time (D-187) (attempt `a<k+1>`, earlier attempts
kept and labelled superseded), shows the job `rerunning`, and resumes the conductor when every unit ends `done`; a
unit that does not pass sends the job back to `halted` (event `rerun_failed`).

A conductor killed inside a step (`EXIT=137`) leaves that step `running`. The resumed conductor (D-112) keeps every
unit of the step whose latest attempt ended `done`, from before the kill or from the rerun, and runs only the others;
when all are done it closes the step (event `step_closed`, the kept units in `resumed_from_attempts`) and goes on to
the next step. So rerun only the units that did not end `done`; a unit killed mid-attempt runs again on resume anyway.
Stream senders of a killed conductor end on their own within a second; with older code they keep the client busy and
the rerun is refused with `clients not idle` (section 9 of `docs/operations.md`).

**Signals** (on the controller; the name must be new every time, so change `<tag>`, for example `a2`, `a3`, a time):

```bash
$CTL "$PYC campaign signal --bindings $H/bindings.yaml restart-<job>@<tag> --reason '<why>'"
```

Names: `hold-<job>@<tag>`, `hold-all@<tag>`, `release-<job>@<tag>`, `release-all@<tag>` (the newest hold or release
decides), `restart-<job>@<tag>` (abort the running or halted round, archive it under `aborted-<n>/`, drop its load
targets, start attempt n+1 as conductor run `<stack-run>-<job>-a<n+1>`; the first attempt is `<stack-run>-<job>`),
`repost-<job>@<tag>` (replace a running post-plan, D-80) and a job's `params.post_plan_signal`.

**Install a code fix in the engine** (the engine ships its own tree, `$H/src`, to the clients):

1. Wait until `$H/www/campaign-status.json` changes (a poll just ended), then `sudo systemctl stop
   obench-campaign.service` and copy `$H/state/campaign-state.json` to a timestamped backup.
2. Put the new tree beside the old one and swap them, for example from the operator machine:
   `git archive HEAD | $CTL "mkdir $H/src.new && tar -x -C $H/src.new"`, then
   `$CTL "mv $H/src $H/src.<UTC time> && mv $H/src.new $H/src"`.
3. `sudo systemctl start obench-campaign.service`; `logs/engine.log` shows `engine started (spec ..., commit tree
   <hash>)`.
4. Rerun or restart. A rerun's `rerun_started` event and a new attempt's `ready` note name the code hash installed on
   both clients. Rollback: stop the engine, restore the old tree and the state backup, start it.

The Mission Control publisher runs its own copy (`/opt/obench-mc/`) and feeds the account's hub (D-109) under the
keys `<campaign-id>-<campaign>`; a dashboard or publisher change needs `deploy/mc-hub.sh attach` with the arguments
`up` used (`skills/obench-run/references/up-options.md`). It never touches the engine, and cleans only this
deployment's own documents in the hub.

**Host-level fixes on a live stack:** hold the job first. Reach the hosts as in section 1, keep each change small and
record it, and release the job afterwards. Do not restart `clickhouse-server` or reboot a host while a unit runs: G-08
fails a unit when a process start time changes.

**A second halt** after the one automatic resume is final for the engine, and a failed-units halt is never resumed
automatically: use `campaign rerun`. Do not kill conductor or loader processes by hand.

**Memory and out-of-memory kills (D-110).** The conductor on client A writes its own memory to progress.json every
10 s: `run_status.py campaign` prints it as `memory conductor <rss> of <host total> (<share>), <available>, peak
<peak>`, and Mission Control shows it on the running line. Above 80% of the host's memory (env
`memory_guard_fraction`) the job gets a `memory` alert and the line says `OVER the 80% guard`; `run_status.py`
reports attention. The guard only reads: it frees nothing and stops nothing. A reading that climbs from step to step
means the conductor keeps request records it should drop; the kernel kills it when the host runs out.

A kill shows as `EXIT=137` in `~/runs/<run>.done`, an `oom` alert, and a line `oom <time> <conductor run> during
<units> (last reading ...)` in `run_status.py campaign`. The engine resumes a first kill once, as any crash. A second
kill of the same unit in the same conductor run halts the job at once with the note `out of memory: ...`, because a
resume would run into the same kill. Recover with a code fix installed in the engine (above), then `campaign rerun`
of the unit: a rerun installs the engine's current tree on both clients before it starts, so the clients run the fix.

**Ingest sender stalls (D-111).** The sender processes of an ingest stream (TC-CON-05 levels, TC-HOLD-01 under
ingest, TC-MIX-01, TC-FRS-01) report a heartbeat to the conductor. A sender that answers no bulk for 70 s is dumped
(its stacks go to `stream-<system>-child<k>.traceback.txt` in the attempt directory), terminated and restarted once;
the steps measured while it was down are invalid with `client: stream sender stalled`. TC-MIX-01 and TC-FRS-01 have
one measurement each, so such a unit ends invalid with `measurement invalid: client: stream sender stalled`; rerun it.
A second stall of the same sender fails the unit
at the next step with `stream sender <k> stalled again after its restart (...)` and the top of its traceback. Read the
traceback before a `campaign rerun`; a stall is a client fault, never a system result.

`run_status.py campaign` lists the failed units of every conductor run of a job (`run <conductor run> (main|post)
unit ... failed`), every automatic resume (`auto_resume ...`) and every kill, so a post-plan failure shows even while
the post-plan's step still runs.

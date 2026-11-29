---
name: obench-operate
description: Watch, triage and recover a running observability-benchmark campaign. Use when a campaign deployed with deploy/up.sh or deploy/campaign-add.sh is running or halted, to check its state or ETA cheaply, to read a failed unit, to decide whether a gate result is expected, or to rerun units, restart a round, hold, release or stop a job.
---

# Operate a running campaign

Placeholders as in `skills/obench-run`, plus `<job>` (a job id of the spec, for example `p1-np2-s-a`),
`<stack-run>` (the job's stack run id, `<id>` plus the stack name in lower case) and `<run>` (a conductor run id).
The full procedures are in [docs/operations.md](../../docs/operations.md) sections 4.3, 5 and 9.

## Rules

- Read before you act: most results that look like failures are expected (section 4).
- Ask the operator before a restart, a rerun, a code install on the controller or anything that changes a stack.
- Never tear down, stop or let a stack expire unless the operator asks. Kept stacks are kept on purpose.
- Do not kill conductor or loader processes by hand, and do not restart `clickhouse-server` or reboot a host while a
  unit runs (gate G-08 fails the unit).
- Watch with scripts, not with many model turns: one `run_status.py --wait` call replaces a polling loop.

## 1. Shell shortcuts

```bash
S=~/.obench/<id>
CTL="ssh -F /dev/null -i $S/keys/obench-<id>-ctl.pem -o UserKnownHostsFile=$S/known_hosts ubuntu@<controller-ip>"
H=/opt/obench-campaign
PYC="cd $H/src/harness && $H/venv/bin/python -m obench.cli"        # on the controller
B=$H/bindings.yaml          # an added campaign: $H/instances/<name>/bindings.yaml
```

Client A of a stack (runs the conductor; run folders `~/runs/<run>/`), from the controller:

```bash
ssh -F /dev/null -i $H/keys/obench-<stack-run>.pem -o UserKnownHostsFile=$H/stacks/<stack-run>/known_hosts \
    ubuntu@<clients[0].public_ip in $H/stacks/<stack-run>/env.json>
```

## 2. Watch

```bash
$CTL "python3 $H/src/tools/run_status.py campaign"                 # one line per job, newest alerts, STATE=...
$CTL "python3 $H/src/tools/run_status.py campaign --wait 1500"     # returns early on attention or done
$CTL "python3 $H/src/tools/run_status.py units <stack-run>"        # one line per unit of the newest run
```

For an added campaign, give its status file: `run_status.py campaign $H/instances/<name>/home/www/campaign-status.json`.
The last line is `STATE=running|attention|done`; exit codes 0 running, 1 attention, 2 unreadable, 3 done. Attention
means a job is `halted`, `rejected`, `failed_deploy` or `teardown_unverified`, a job lists failed units, a conductor
is over its memory guard or was killed, a new alert appeared, or the status file is older than 10 minutes. Keep one
call under your tool's time limit (25 minutes is safe) and loop. A watcher without a model works the same way: a
shell loop that runs the `--wait` call and notifies on any exit code other than 0.

| Stage | About |
|---|---|
| `deploying` to `ready` (domain, hosts, code and data on both clients) | up to 1 h per stack |
| `running`, W1 (XS / S / M) | 1.5 h / 2.5 h / 9 h |
| `running`, W2 (XS / S / M) | 0.5 h / 1.5 h / 6.5 h |
| merged report after the last job of a group | minutes |

These are the specs' `estimate_h` values. The ETA in the status file is the engine's own estimate.

## 3. Job phases

| Phase | Meaning | Normal next |
|---|---|---|
| `pending`, `queued` | waiting for dependencies, then for vCPU | `deploying` |
| `deploying`, `recovering` | the stack is being deployed; `recovering`: a retry tears down first | `checking` |
| `checking` | dataset markers and guards: AZ ID, instance types, ClickHouse tag, OS-OPT service software (G-01) | `preparing`; `rejected` on a G-01 mismatch (the stack stays up) |
| `preparing`, `ready` | code and dataset on both clients, hashes checked | `running`; a job with a run signal waits in `ready` |
| `running` | the conductor runs; one automatic resume after a halt that is not a gate decision | `archiving` |
| `halted` | waits for the operator; the stack keeps running and costing | section 5 |
| `rerunning` | a `campaign rerun` runs (Mission Control: `recovering`) | `running` or `halted` |
| `held` | a hold signal is in force | `release` signal |
| `aborting` | a restart archives the attempt and drops its load targets | `preparing` |
| `archiving` | the run is mirrored to the central prefix | `done` (stack kept with `teardown: false`) |

The conductor's own state is in `state.json` of the run; it halts after 2 failed units (`halt.failed_units`).

## 4. Expected results that are not errors

- **`warn` gates** are recorded, not blocking; read `detail` and `values` in `gates.json`.
- **G-02 or G-13 `warn`:** a query whose answers do not match (G-02) or whose result is too large (G-13) leaves the
  scored set; the unit stays valid. The per-query verdicts are in the TC-VAL-01 attempt's `validation.json`.
- **G-20 in TC-VAL-02:** a query empty on both systems in more than 25% of its literal sets leaves the scored set.
- **G-07:** an engine-side failure (timeout, 429, breaker, 5xx) removes the query from the scores; it is a result.
- **Queries marked `unsupported`** in `queries/catalog/queries.yaml` are timed on neither system.
- **G-15:** the template re-test records how the unmodified AWS templates load on the build; it is not blocking.

## 5. When something fails

1. Read it: `run_status.py units <stack-run>`, then on client A `<unit>/manifest.json`, `<unit>/a<k>/gates.json`,
   `<unit>/a<k>/result.json` (`traceback`) and `~/runs/<run>.log`. Known symptoms:
   [references/triage.md](references/triage.md).
2. Tell the operator what failed and propose one recovery:

| Situation | Recovery |
|---|---|
| failed units, data loaded and intact | `campaign rerun` of those units |
| failed units caused by a harness bug | fix it (`skills/obench-develop`), install the tree in the engine ([operations.md](../../docs/operations.md) section 5.4), then `campaign rerun`; it installs the tree on both clients first |
| G-03 failed, a load stopped half-way, or new data is needed | `restart-<job>@<tag>` |
| `rejected` with `g01_mismatch` | the operator decides: update the domain (`deploy/os-update.sh`, operations.md section 4.4) or pin the build in a spec of their own |
| the stack must stay quiet (manual test, host check) | `hold-<job>@<tag>`, later `release-<job>@<tag>` |
| stop after the running unit | on client A, `cd ~/obench/harness && /opt/obench/venv/bin/python -m obench.cli stop <run> --runs ~/runs` |

Rerun units on the loaded data (the job must be halted or between steps and both clients idle):

```bash
$CTL "$PYC campaign rerun --bindings $B <job> r1-TC-SER-01-os,r1-TC-SER-01-cs --reason '<why>'"
```

Units are `r<round>-<test>-<os|ch|cs|both>`; the published runs use `os` and `cs`. Earlier attempts stay, labelled
superseded. A refusal comes back as the event `rerun_refused` with the reason.

Signals (the name is used once, so change `<tag>`, for example to the UTC time):

```bash
$CTL "$PYC campaign signal --bindings $B restart-<job>@<tag> --reason '<why>'"
```

Names: `hold-<job>@<tag>`, `hold-all@<tag>`, `release-<job>@<tag>`, `release-all@<tag>`, `restart-<job>@<tag>`
(running or halted rounds: archive the attempt, drop its targets, load again as attempt n+1), and a job's
`params.run_signal` (`np2-w2-go`, only on the operator's word).

## 6. Memory and stalls

- An alert `memory` names a conductor over 80% of the host's memory. The guard only reads. A reading that grows from
  step to step is a leak: tell the operator.
- `EXIT=137` in `~/runs/<run>.done` or an alert `oom`: the kernel killed the conductor. The engine resumes a first
  kill once; a second kill of the same unit halts the job until a fix is installed.
- A unit invalid with `client: stream sender stalled` is a client fault, never a system result: read the
  `stream-<system>-child<k>.traceback.txt` in its attempt folder, then rerun the unit.

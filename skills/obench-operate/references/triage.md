# Triage: symptom, cause, action

The full table is [docs/operations.md](../../../docs/operations.md) section 9. The entries below are the ones an
operator meets most, with the file that shows each.

| Symptom | Where you see it | Cause | Action |
|---|---|---|---|
| status file older than 10 min, engine restarts in a loop, empty dashboard explanations | `run_status.py campaign` attention; `df -h /` on the controller | the controller's root disk is full | remove local copies under `/opt/obench-campaign/mirror/` that are already in the central prefix, then `sudo systemctl restart obench-mc-publisher` |
| engine not running | `systemctl is-active obench-campaign.service` | stopped by hand or crashed | `sudo systemctl start obench-campaign.service`; state continues from `state/campaign-state.json` |
| `rerun_refused` event | engine events, `logs/engine.log` | job not halted or between steps, an obench process on client A, or a client over 10% CPU | wait for the condition named in the event, then request again with a new tag |
| `rerun_failed`: code install failed, no unit ran | engine events, job note `CODE=fail` | the engine's tree did not install on both clients | read the reason; fix and request again |
| `report_failed` event | engine events; `report_error` in the run's `state.json` | the run's report did not build on client A | rebuild it from the archive (`skills/obench-results`) |
| `g01_mismatch` alert, job `rejected` | engine events, `guard_problems` | the new domain's service-software build differs from `pins.os_service_software` | the stack is kept: `deploy/down.sh`, move the pin, new campaign |
| OS-OPT 403 `Signature expired` under load | `requests.parquet`, G-07 | a request signed while queued (the driver signs after taking its slot, D-79) | a client of your own must do the same |
| G-03 fails after a load (a group count or total differs from the dataset) | ingest unit `gates.json` and `load-check.json` (`diff`), run state `blocked_answers` | a load stopped on a request with an unknown outcome, or a value placed under the wrong key | `restart-<job>@<tag>` (drops the targets, loads again) |
| G-04 fails on ClickHouse | `gates.json` detail | a node did not answer | check the host and `clickhouse-server` (`journalctl -u clickhouse-server`) |
| G-08 fails | `g08-before.json`, `g08-after.json` | a ClickHouse process or OS-OPT JVM restarted during the phase | find what restarted it (host journal); rerun the unit |
| "D-77 not saturated: client limit" | `result.json` `d77.reasons` | the client, not the system, stopped the test | more driver processes or clients (D-75, D-77); not counted toward the halt rule |
| hold or peak fails right after a failed sweep | `result.json` "no knee to hold" | they start from the sweep's knee | fix the sweep, rerun all three |
| `EMFILE` / `Too many open files` | unit error | soft open-file limit too low for a process started over ssh | raise it for the login sessions of both clients (`/etc/security/limits.d/`), rerun the units |
| a unit shown `unknown` | Mission Control, `units_status` | conductor heartbeat older than 2 poll intervals | check the conductor process and `~/runs/<run>.log` on client A |
| dashboard 403 | browser | address not on the allowlist | `deploy/mc-hub.sh allow --add <your-ip>/32 ...` (a `--mc own` stack: `deploy/mc-allow.sh`), or tunnel mode `deploy/mc.sh` |
| dashboard controls gone after a stack change | Mission Control | a CloudFormation update reset `ControlsEnabled` | `deploy/mc-hub.sh attach ... --controls true` (a `--mc own` stack: `deploy/mc-up.sh ... --controls true`) |
| "controls off" on one campaign only, or a command refused with 409 | Mission Control, `api/campaigns` row `controls: false` | the campaign ended, or its engine's bindings have no `commands_s3` for the hub (deployments made before D-109) | an ended run has no controls; for a live one use the operator signals (section 4); `commands_s3` takes effect after an engine restart, an operator decision |
| a campaign marked "no update since" | Mission Control picker | its deployment's publisher has not written its index for 15 min (controller down, publisher stopped, or `down` stopped before its final publish) | `systemctl status obench-mc-publisher` on the controller; after a `down` that could not reach it, `deploy/mc-hub.sh forget` (operator decision) |
| SSH to a new controller or client times out | `up` log | the network allows only known destinations | `OBENCH_SSH_PROXY` and its address in `--ssh-cidr` |
| `teardown_unverified`, `down` not `DOWN=ok` | engine phase, `verify-empty.json` `unknown` | a describe call failed, often expired credentials | renew the credentials and run `down` again; only not-found counts as gone |

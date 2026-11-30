# Triage: symptom, where to look, action

The full table is [docs/operations.md](../../../docs/operations.md) section 9. These are the entries an operator meets
most, with the file that shows each. Propose the action to the operator before you take it.

| Symptom | Where you see it | Cause | Action |
|---|---|---|---|
| job `rejected`, alert `g01_mismatch` | `run_status.py campaign`, the job's `guards` | the domain's service-software build is not the spec's pin | the stack stays up and costs money; the operator decides (operations.md section 4.4) |
| job waits with `waiting for dataset ...`, alert `data_wait` | job note | a dataset or its ready marker is missing in the job's data bucket | copy it (`references/datasets.md` of `skills/obench-run`) |
| W2 job fails `dataset fetch/verify` | job note, `~/camp/prep.log` on client A | the W2 tier is missing, has no `pools.json`, or differs from `dataset.w2_pins` | upload it |
| run halts `preflight_failed` | conductor `state.json`, G-14 detail | `search.concurrent.max_slice_count` is not the expected value | set it on the domain (`PUT _cluster/settings`, operations section 4.1), then `restart-<job>@<tag>` |
| G-03 fails after a load | ingest unit `gates.json`, `load-check.json` | a group count or total differs from the dataset | `restart-<job>@<tag>` |
| a load stops on an unresolved outcome, alert `auto_restart` | unit error, "Load errors" in the report | a request that may have been stored is never sent again | the engine restarts the round once; after a second stop, `restart-<job>@<tag>` |
| G-04 fails on ClickHouse | `gates.json` detail | a node did not answer | check the host and `journalctl -u clickhouse-server` |
| G-08 fails | `g08-before.json`, `g08-after.json` | a ClickHouse process or OS-OPT JVM restarted | find what restarted it, then rerun the unit |
| `rerun_refused` | engine events | job not halted or between steps, a process on client A, or a client over 10% CPU | wait for the named condition, request again with a new tag |
| `rerun_failed` with `CODE=fail` | job note | the engine's tree did not install on both clients | read the reason, fix, request again |
| `report_failed` | engine events, `<home>/campaign-report/<dir>/build.log` | the merged report did not build | fix the cause, then `campaign report` (`skills/obench-results`) |
| a unit shown `unknown` | Mission Control | the conductor's heartbeat is older than 2 poll intervals | check the conductor process and `~/runs/<run>.log` |
| status file older than 10 min, engine restarts in a loop | `run_status.py` attention; `df -h /` on the controller | the controller's root disk is full | remove copies under `/opt/obench-campaign/mirror/` already in S3, restart `obench-mc-publisher` |
| engine not running | `systemctl is-active obench-campaign.service` | stopped or crashed | `sudo systemctl start obench-campaign.service`; state continues from `state/campaign-state.json` |
| dashboard 403 | browser | address not on the allowlist | `deploy/mc-hub.sh allow --add <your-ip>/32 ...`, or tunnel mode `deploy/mc.sh` |
| SSH to a new host times out | `up` log | the network allows only known destinations | `OBENCH_SSH_PROXY` and the proxy's address in `--ssh-cidr` |
| `teardown_unverified`, `down` not `DOWN=ok` | engine phase, `verify-empty.json` | a describe call failed, often expired credentials | renew the credentials, run `down` again |

# Execution plan

The phases of a benchmark campaign, from setup to teardown, with the exit criterion of each, and the operational
risks with their mitigations. The risks that could make a result wrong, and their controls, are the failure modes of
the [test strategy](test-strategy.md#5-known-failure-modes-and-their-controls). Labels are defined in the
[glossary](glossary.md); a phase label P1-P6 is not a test priority.

## 1. Phases and exit criteria

| Phase | Output | Exit criterion |
|---|---|---|
| P1 Setup | the generator, the query catalog checked on tier S (E10), the harness, the datasets of every tier with their manifests, the stacks of the topology | every catalog query verified, fixed or listed in TC-CAP-01; quick mode passes on tiers XS and S; the plan and catalog hashes are written to `versions.lock.json` |
| P2 Headline runs (T0) | the full-size loader sweep, frozen in the campaign spec; the T0 rounds, each on its own stack, through the campaign engine | the loader setting frozen with its evidence; a valid unit per test and system on stacks with the same service software ([test plan section 15](test-plan.md#15-acceptance-criteria)) |
| P3 Tuning (T1) | the T1 trials, the frozen selection record, the T1 rounds | the selection record frozen by the rule before the first T1 round ([test plan section 6](test-plan.md#6-tuning-tiers)) |
| P4 Reproduction | a fresh-deploy reproduction of one round from the reproducibility package | its results inside the earlier rounds' intervals, or the difference reported |
| P5 Report | the report and the reproducibility package | every number traces to an archived raw file |
| P6 Teardown | the archive verified; stacks deleted when the operator asks | `ARCHIVE-CHECK.json` passes; no tagged resource left running unless kept on purpose |

The published campaigns completed P1 and P2 for T0 on tiers XS, S and M ([test plan section 13](test-plan.md#13-run-matrix-and-estimates)).
P3 and P4 are defined and supported, and not in the published results.

## 2. Dependencies

| Step | Needs |
|---|---|
| First timed unit | G-01 (service software pinned), the row check G-03, the answer check G-02 and the invariants G-17 on the load, TC-ENV and TC-CAL passed |
| Load of a round | the tier generated once and verified against its SHA-256 manifest |
| Cold test TC-SER-03 | G-16 passed (not met on the tested build) |
| T1 rounds | the T1 selection record frozen by the `tune` job |
| Throughput post-plan of a job | the job's own plan finished; that round's TC-ING-01 and TC-CON-01..04 results valid; disk headroom read before each TC-CON-05 level |
| Reproduction | the reproducibility package complete: lock file, generator and seed, catalog, harness, instructions |
| Teardown | `ARCHIVE-CHECK.json` passes for every unit |

## 3. Operational risks

| # | Risk | Mitigation |
|---|---|---|
| R1 | A service software update reaches a domain during a run. | `AutoSoftwareUpdateEnabled=false`; the campaign engine reads the service software on every poll and stops a job's scoring when an update is scheduled; G-01 before every unit. A rerun of a halted round is a full reload: the Optimized engine has no manual snapshot repository. |
| R2 | The OS-OPT bulk load of tier M is slower than estimated. | A full-size loader sweep per system and the rounds in parallel on separate stacks; tier M OS-OPT loads from pre-built bodies. |
| R3 | The clients limit a test (SigV4 signing, NDJSON conversion, network allowance). | `c7g.8xlarge` clients, gate G-06, several driver processes over both clients. |
| R4 | 429 or circuit-breaker responses during loads or sweeps. | Counted per phase (G-07); a step above the error threshold is invalid. |
| R5 | Stacks created at different times differ (AZ, service software, host CPU). | AZ ID and service software checked on every poll; a stack that differs is not used for a scored round; ClickHouse hosts qualified per stack (TC-ENV-04). |
| R6 | A teardown is reported complete while resources still run. | A resource counts as gone only on a not-found answer; any other error leaves the job unverified and notifies. |
| R7 | A run control reaches the engine from outside the operator's hands. | Controls are off unless the dashboard stack enables them; allowlisted addresses, HTTP Basic credentials, a per-session CSRF token, a fixed action allowlist checked again by the engine, and an append-only audit log ([design](design.md)). |
| R8 | The controller's disk fills and the engine or the publisher fails. | Archives copied S3 to S3; local copies removed once the central copy is verified; free space checked before large copies. |
| R9 | Release downloads fail from the region during host bootstrap. | The bootstrap falls back to ClickHouse's package repository for the same release files and SHA-512 files, and records the source per host. |

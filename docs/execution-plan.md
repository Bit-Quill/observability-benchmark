# Execution plan

Schedule in relative working days (Day 1..18). Two parallel tracks: **Track A** (harness, driver, ClickHouse side,
report) and **Track B** (infrastructure, data generation, OS-OPT side, cost). T1 tuning follows the procedure in
test-plan section 6: the candidates and the selection rule are committed first, the campaign engine runs the trials
and applies the rule (D-62, D-63).

## 1. Phases and exit criteria

| Phase | Days | Output | Exit criterion |
|---|---|---|---|
| P0 Pilot (done) | 1-3 | pilot E1-E9 (functional only, [pilot report](pilot/pilot-report.md)), probe-set status per query, XS/S samples | every pilot result applied to the plan (test plan v0.3) |
| P1 Setup | 4-6 | generator v0.2 (body formats, pod churn, suite Q attributes, invariants), E10 suite Q and catalog probe on tier S, harness on tier S, tier M generated with manifest, CDK stacks for the full topology, plan v1.0 | every catalog query verified, fixed or moved to TC-CAP-01 in E10; full dry run on tier S passes all gates; plan hash written to `versions.lock.json` |
| P2 Headline runs (T0) | 7-10 | rehearsal round on the first stack (not scored, D-55); full-size TC-ING-01 loader sweep on its own stack (D-50); 3 T0 rounds in parallel on 3 fresh stacks at the frozen loader setting (D-52), all through the campaign engine (D-53), each followed on its own stack by the throughput post-plan (D-71); TC-SER-03 not run, because G-16 failed on the tested build (D-43) | loader setting frozen with its evidence; 3 valid rounds per test case on stacks with the same service software (test-plan section 15) |
| P3 Tuning and T1 runs | 11-14 | T1 trials, frozen selection record, 2 T1 rounds each followed by the throughput post-plan (D-71), re-runs of invalid units | selection record frozen by the rule before the first T1 round |
| P4 Final run | 15 | fresh-deploy reproduction of one T0 round from the reproducibility package | results inside the rounds 1-3 CIs, or the difference reported |
| P5 Report | 16-17 | report, reproducibility package, whitepaper draft | every number traces to an archived raw file |
| P6 Teardown | 18 | archive verified, run stacks deleted | `ARCHIVE-CHECK.json` ok; no tagged resource left running |

## 2. Steps by day

| Day | Track A | Track B |
|---|---|---|
| 1-3 | plan draft, mockups, catalog texts | pilot E1-E9, samples |
| 4 | driver backends `ppl` + `clickhouse-http`; dashboard and alert schedulers | account quotas, CDK stacks on the tier S topology; `obgen` v0.2: body formats, pod churn, suite Q attributes, millisecond log timestamps, invariants I-1..I-6 with tests; regenerate XS and S |
| 5 | answer checker with exact references and the tie-aware rules; **E10**: every catalog query (suite Q first) on both engines on tier S, `obench-qlogs` loaded beside `obench-logs`; catalog fixes, provisional ClickHouse texts fixed | `obgen` text pools and `pools.json` (data-generation.md 3.2); generate tier M once, with manifest; smoke deploy, TC-CAL-01 |
| 6 | full dry run of the headline plan on S; report builder on S data | cost calculator, budgets, TTLs; full-topology deploy test, TC-ING-01 loader sweep, G-15 template re-test |
| 7 | T0 round 1 (TC-SCL-01 on S, then CH load M, TC-AA-01, serial, sweeps, scenarios) | full deploy, qualification (TC-ENV, TC-CAL), load M (`obench-*` and `obench-qlogs`) |
| 8 | T0 rounds 1-2, gate review | T0 rounds 1-2, storage and cost tables |
| 9 | report on T0 round 1 data, reproducibility package skeleton | T0 round 3 with TC-SOAK-01 and TC-LIM-01 (unattended, conductor); deploy the cold-test domain and load M |
| 10 | TC-SER-03 on CH (headline cluster, after T0 round 3) | TC-SER-03 on the cold-test domain, then delete it; re-runs of invalid units |
| 11 | T1 trials on the rehearsal stack (engine, unattended) | same stack: CH side of each slot |
| 12 | T1 rounds 1 and 2 in parallel at the frozen selection | T1 rounds 1 and 2 |
| 13 | re-runs of invalid T1 units | re-runs; optional TC-SCL-01 if budget allows |
| 14 | tabulation, CIs, gates summary | archive check; prepare final-run deploy |
| 15 | **final run**: fresh deploy from the package, one T0 round | same, then teardown of the run stack after the archive check |
| 16-17 | report v1 with final numbers | whitepaper numbers cross-check against the report |
| 18 | archive verification | delete remaining stacks, datasets kept in S3 per retention |

Campaign schedule (supersedes days 6-10 and 15 where they differ): the campaign spec `campaigns/headline-v1.yaml`
holds the order. The sweep stack runs about 5 h (OS-OPT then CH, 4 or more steps of about 15 min each); the three
round stacks deploy, verify the dataset and wait for the frozen setting meanwhile, then run their rounds at the same
time (about 17-20 h each). The reproduction round follows the three rounds on a fresh stack; the T1 tuning job uses the
rehearsal stack after its round 1 (4 trial slots back to back, about 22 h, then teardown), and the two T1 rounds run in
parallel on two fresh stacks once the selection is frozen. Every round job (the three T0 rounds, the reproduction round and both T1 rounds) runs the throughput post-plan `plans/throughput.yaml` on the same stack and load after its own plan, about 4 h with both systems in parallel, before archive and teardown; each job's ETA includes it (D-71). The T1 trials do not run it. There is no cold-test
domain and no TC-SER-03 on days 9-10 (D-43).

Quick mode (D-73) runs before and between full-size work: `campaigns/quick-v1.yaml` runs every test case on tiers XS
and S at the same time on the stacks that are already up (leased from the headline campaign while its jobs are
held), in about 20 minutes, so each harness change is checked end to end before a full-size round uses it.
`campaigns/quick-fresh.yaml` runs the same check on two smoke stacks it deploys and tears down itself, from a clean
clone, in about 1.5 h ([operations.md](operations.md) section 4).

Reduced tier M scope (D-78 to D-81, supersedes days 7-13 where they differ): the three T0 rounds run
`plans/m-core-q.yaml` in parallel, each on its own stack, about 6 h; tune, the T1 rounds and the reproduction round
are not run. After its plan, each round runs `plans/m-core-q-d80.yaml` on the same stack and load once the operator
signal of the job exists (TC-CON-04 with the two-sided knee search at the 5 s target, TC-HOLD-01, TC-PEAK-01; the
engine first installs the current code on both clients), then, where a peak unit was judged on warm-up requests,
TC-PEAK-01 again (`plans/m-core-q-peak.yaml`, D-82), then TC-VAL-02 (`plans/m-core-q-val12.yaml`), then archive
and teardown. The stacks are kept (`teardown: false`) until the reruns and TC-VAL-02 are archived; the merged report
is built from the archived run folders (`obench report --campaign ... --post ... --val ...`). From D-98,
`plans/m-core-q.yaml` runs TC-VAL-02 itself, right after TC-VAL-01.

## 3. Dependencies

| Step | Needs |
|---|---|
| Final hardware mapping (P1) | OR2 node type confirmed, or the report states "assumed" |
| First timed unit (P2) | G-01 (service software pinned), G-02 on S and M, G-03 row check, G-17 invariants, G-18 suite Q source, E10 complete, TC-ENV and TC-CAL pass |
| Cold test TC-SER-03 (P2) | G-16 passed in P1 (not met on the tested build, D-43); the 12 cold queries fixed in plan v1.0 |
| Load M in every round | tier M generated once and verified against its SHA-256 manifest |
| T1 rounds (P3) | T1 selection record frozen by the `tune` job |
| Throughput post-plan of a job (D-71) | the job's own plan finished; that round's TC-ING-01 and TC-CON-01..04 results valid; disk headroom read before each TC-CON-05 level |
| Final run (P4) | reproducibility package complete (lock file, generator and seed, catalog, harness, instructions) |
| Teardown (P6) | `ARCHIVE-CHECK.json` ok for every unit |

## 4. Budget (AWS, us-west-2 on-demand, estimates; method: test-plan section 12 rates x hours)

| Phase | Resources | Hours | $ |
|---|---|---|---|
| P0 pilot | small domain + 1-2 EC2 | <= 8 | <= 80 (cap) |
| P1 setup and smoke (tier S topology: 3 x or2.xlarge.search, 3 x r8g.xlarge, 1 client; E10; G-16 on a 1-replica tier S domain) | | ~26 | ~100 |
| Data generation M | 1 x c7g.8xlarge | ~1 | ~5 |
| P2 + P3 headline and T1, campaign re-estimate (test-plan section 13) | rehearsal, sweep, 3 T0, 2 T1 stacks; no cold-test domain | ~130 stack-hours | ~2,020 incl. 30% contingency |
| P4 final run | fresh stack, one round + deploy | ~20 | ~300 incl. 30% contingency |
| Throughput post-plan (D-71) | the 6 round stacks above, about 4 h each | ~24 stack-hours | ~360 incl. 30% contingency |
| S3 storage (datasets, runs) | ~500 GB | month | ~12 |
| **Total** | | | **~2,800** (plus ~300 if TC-SCL-02 runs) |

## 5. Technical risks

| # | Risk | Likelihood / impact | Mitigation |
|---|---|---|---|
| R1 | OR2 processor not Graviton4 (r8g class), or never confirmed | M / H | mapping table ready: if OR2 differs, CH moves to the matching EC2 family; if unknown, the report states "assumed" |
| R2 | OS-OPT service software update during runs | L / H | `AutoSoftwareUpdateEnabled=false`; the campaign engine reads ServiceSoftwareOptions on every poll and halts a job's scoring when an update is scheduled inside its window (D-59); G-01 per unit; a rerun of a halted round is a full reload (D-57) |
| R3 | OS-OPT bulk ingest of 2B rows much slower than the assumed 3.7 h | M / M | occurred at the pre-sweep loader setting: the first M-tier load took longer than assumed. Mitigation: full-size loader sweep (D-50, D-56) and the scored rounds in parallel on separate stacks (D-52). A load cannot be reused on another stack, because the Optimized engine has no manual snapshot repository (D-57); last fallback: M at 500M + 500M |
| R4 | Query texts fail or answers differ (PPL limits, joins, percentiles, distinct) | M / M | 21 of 36 catalog queries use forms that matched on tier S (pilot E4); approximate aggregates checked against an exact reference with pre-registered tolerances (D-25); the other 15 are checked first in TC-VAL-01; exclusions reported in TC-CAP-01 |
| R5 | The reboot-based cold protocol fails G-16, or a reboot cycle takes much longer than 30 min | M / M | occurred: G-16 failed with and without dedicated cluster manager nodes (D-43), so TC-SER-03 is not run on either system and first-run stays the non-hot measure (D-19) |
| R6 | Client saturation (SigV4 signing, NDJSON conversion, network allowance) | M / M | c7g.8xlarge clients, gate G-06, add a third client if needed |
| R7 | Costs run on (a domain cannot be stopped) | M / M | TTL delete schedule, budgets with halt, daily resource check, teardown after archive |
| R8 | A different OS-OPT build has to be measured | M / M | the harness targets any endpoint; only the version section of the plan changes |
| R9 | A non-GA ClickHouse setting enters a configuration | L / H | G-11 checks the `tier` of every non-default setting per unit; every config change reviewed |
| R10 | 429 or circuit-breaker responses during loads or sweeps | M / M | counted per phase (G-07), backoff with new request ids, step marked invalid above the error threshold |
| R11 | Index sort on dotted field names fails primaries during load (pilot "Index sort bug") | M / H | T0 uses underscore field names (D-15); every run re-tests the verbatim AWS templates (G-15) |
| R12 | A shard fails during a phase and PPL returns partial results without an error (pilot) | L / H | health checked before and after every phase (G-04, D-37); a failing unit is invalid and re-run |
| R13 | Silent truncation: 10,000-row result cap and the PPL join right-side cap return no flag | M / H | catalog answers < 1,000 rows; G-13 checks row counts, and right-side sizes when the OS-OPT plan caps the join (on the OPTIMIZED engine it does not, D-182); D-33, D-35 |
| R14 | A newer managed OS-OPT version with the Optimized engine appears during P1-P2 | M / M | the deploy step reads `ListVersions`; before the runs the plan moves to it and freezes it; after the first timed unit the version stays frozen (D-01, D-02) |
| R15 | Suite Q uses experimental PPL commands (`timechart`, `table`, `rex`, `spath`, `eventstats`) and text-field sort/dedup that OS-OPT may not run | M / M | E10 runs every suite Q query on tier S first; a query that fails after one fix goes to TC-CAP-01 with the error text and stays listed in the suite Q table |
| R16 | Generated bodies break an invariant (a phrase occurs in another form, an extraction is empty) | M / M | generator tests on XS; G-17 on every load blocks only the queries that rely on the failed invariant |
| R17 | The second OS-OPT logs load (`obench-qlogs`) takes longer than the assumed ~1.9 h | M / M | measured in round 1 and re-estimated (D-36); fallback: rounds 2-3 keep the round 1 qlogs index with a stated limitation |
| R18 | The suite Q source changes after the plan is frozen | M / L | the pinned version (1.2) is used; added queries run as an addendum and are reported separately (test strategy section 3) |
| R19 | Stacks created at different times or in different accounts differ (AZ, service software, host CPU) | M / M | AZ ID and service software checked on every campaign poll, a stack that differs is not used for a scored round (D-54, G-01); CH hosts qualified per stack (TC-ENV-04); spread between stacks reported (D-52) |
| R20 | A teardown is reported complete while resources still run (for example after a describe call fails on expired credentials) | L / M | a resource counts as gone only on a not-found answer; any other error leaves the job unverified and notifies; account-wide check of `Project` tags at campaign end |
| R21 | A run control reaches the engine from outside the operator's hands, or a command does something other than intended | L / H | controls off unless the dashboard stack sets `ControlsEnabled=true`; allowlisted addresses and HTTP Basic credentials; per-session CSRF token, same-origin only, no CORS, 10 commands a minute; a fixed action allowlist with per-action parameters, enforced by the API and again by the engine (schema, target and state, nonce, age), an append-only audit log, teardown only with the job id typed again (D-74) |
| R22 | The controller's disk fills (archives of another account are copied through it; large local copies of results), and the engine, the publisher and the truth check fail | M / M | archives mirrored S3 to S3 where the account allows; local copies removed once the central copy is verified; free space checked before large copies; the root volume grown before archives cross accounts; the dashboard publisher restarted so it rewrites its files |
| R23 | GitHub release downloads fail from the region during host bootstrap | L / M | the bootstrap falls back to ClickHouse's package repository for the same release files and SHA-512 files and records the source per host |
| R24 | A change to the dashboard stack resets a parameter it did not mean to change (the run controls) | L / L | allowlist changes keep every other parameter; the stack parameters are checked after each change |

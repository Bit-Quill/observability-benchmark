# Execution plan

Schedule in relative working days (Day 1..18). Two parallel tracks: **Track A** (harness, driver, ClickHouse side,
report) and **Track B** (infrastructure, data generation, OS-OPT side, cost). T1 tuning follows the procedure in
test-plan section 6: each system is tuned by the track that did not build its loader, and the other track reviews the
change log.

## 1. Phases and exit criteria

| Phase | Days | Output | Exit criterion |
|---|---|---|---|
| P0 Pilot | 1-3 | pilot E1-E9 (functional only), probe-set status per query, XS/S samples | every `[PILOT Ex]` marker answered or listed as open |
| P1 Setup | 4-6 | harness on tier S, tier M generated with manifest, CDK stacks for the full topology, plan v1.0 | full dry run on tier S passes all gates; plan hash written to `versions.lock.json` |
| P2 Headline runs (T0) | 7-10 | 3 T0 rounds per system | 3 valid rounds per test case (test-plan section 15) |
| P3 Tuning and T1 runs | 11-14 | T1 change logs, 2 T1 rounds, re-runs of invalid units | both T1 change logs complete and cross-reviewed before the first T1 round |
| P4 Final run | 15 | fresh-deploy reproduction of one T0 round from the reproducibility package | results inside the rounds 1-3 CIs, or the difference reported |
| P5 Report | 16-17 | report, reproducibility package, whitepaper draft | every number traces to an archived raw file |
| P6 Teardown | 18 | archive verified, run stacks deleted | `ARCHIVE-CHECK.json` ok; no tagged resource left running |

## 2. Steps by day

| Day | Track A | Track B |
|---|---|---|
| 1-3 | plan draft, mockups, catalog texts | pilot E1-E9, samples |
| 4 | driver backends `ppl` + `clickhouse-http` | account quotas, CDK stacks on the tier S topology |
| 5 | answer checker, TC-VAL-01 on S; catalog fixes | generate tier M once, with manifest; smoke deploy, TC-CAL-01 |
| 6 | full dry run of the headline plan on S; report builder on S data | cost calculator, budgets, TTLs; full-topology deploy test |
| 7 | T0 round 1 (CH load, serial, sweeps) | full deploy, qualification (TC-ENV, TC-CAL), load M |
| 8 | T0 rounds 1-2, gate review | T0 rounds 1-2, storage and cost tables |
| 9 | report on T0 round 1 data, reproducibility package skeleton | T0 round 3 (unattended, conductor) |
| 10 | buffer | re-runs of invalid units |
| 11 | T1 time box: OS-OPT (1 day) | T1 time box: CH (1 day) |
| 12 | cross-review of T1 logs; T1 round 1 | T1 round 1 |
| 13 | T1 round 2 | re-runs; optional TC-SCL-01 if budget allows |
| 14 | tabulation, CIs, gates summary | archive check; prepare final-run deploy |
| 15 | **final run**: fresh deploy from the package, one T0 round | same, then teardown of the run stack after the archive check |
| 16-17 | report v1 with final numbers | whitepaper numbers cross-check against the report |
| 18 | archive verification | delete remaining stacks, datasets kept in S3 per retention |

## 3. Dependencies

| Step | Needs |
|---|---|
| Final hardware mapping (P1) | Q-01 answered, or the report states "assumed" |
| First timed unit (P2) | G-01 (service software pinned, Q-05), G-02 on S and M, G-03 identity check, TC-ENV and TC-CAL pass |
| Load M in every round | tier M generated once and verified against its SHA-256 manifest |
| T1 rounds (P3) | T0 rounds complete; both T1 change logs reviewed |
| Final run (P4) | reproducibility package complete (lock file, generator and seed, catalog, harness, instructions) |
| Teardown (P6) | `ARCHIVE-CHECK.json` ok for every unit |

## 4. Budget (AWS, us-west-2 on-demand, estimates; method: test-plan section 12 rates x hours)

| Phase | Resources | Hours | $ |
|---|---|---|---|
| P0 pilot | small domain + 1-2 EC2 | <= 8 | <= 80 (cap) |
| P1 setup and smoke (tier S topology: 3 x or2.xlarge.search, 3 x r7g.xlarge, 1 client) | | ~20 | ~70 |
| Data generation M | 1 x c7g.8xlarge | ~1 | ~5 |
| P2 + P3 headline and T1 (test-plan section 13) | full topology | ~52 / ~33 | ~720 incl. 30% contingency |
| P4 final run | full topology, one round + deploy | ~9 | ~110 |
| S3 storage (datasets, runs) | ~400 GB | month | ~10 |
| **Total** | | | **~915** (plus ~250 if TC-SCL-01 runs) |

## 5. Technical risks

| # | Risk | Likelihood / impact | Mitigation |
|---|---|---|---|
| R1 | OR2 processor generation not r7g-class or not confirmed (Q-01) | M / H | mapping table ready: if OR2 differs, CH moves to the matching EC2 family; if unknown, the report states "assumed" |
| R2 | OS-OPT service software update during runs | L / H | `AutoSoftwareUpdateEnabled=false`, off-peak window outside runs, G-01 per unit, split runs if an update is forced |
| R3 | OS-OPT bulk ingest of 2B rows much slower than the 3.7 h estimate | M / M | pilot rate; fallback: rounds 2-3 reuse round 1's load with a stated limitation, or M at 500M + 500M |
| R4 | Query texts fail or answers differ (PPL limits, joins, percentiles, distinct) | M / M | pilot E4/E7 probe set; pre-registered tolerances; exclusions reported in TC-CAP-01 |
| R5 | No symmetric cold protocol on the managed side | M / L | first-run temperature as the symmetric measure; cold reported only if feasible |
| R6 | Client saturation (SigV4 signing, NDJSON conversion, network allowance) | M / M | c7g.8xlarge clients, gate G-06, add a third client if needed |
| R7 | Costs run on (a domain cannot be stopped) | M / M | TTL delete schedule, budgets with halt, daily resource check, teardown after archive |
| R8 | A different OS-OPT build has to be measured (Q-02) | M / M | the harness targets any endpoint; only the version section of the plan changes |
| R9 | A non-GA ClickHouse setting enters a configuration | L / H | G-11 checks the `tier` of every non-default setting per unit; every config change reviewed |
| R10 | 429 or circuit-breaker responses during loads or sweeps | M / M | counted per phase (G-07), backoff with new request ids, step marked invalid above the error threshold |

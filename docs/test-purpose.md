# Test purposes: what each test does, why it is needed, what counts as a pass

One row per test id in `plans/`. The procedure, metrics and tier of each test are in `docs/test-plan.md` section 7;
the gates in section 11. This file states, in plain words, what a test does, what it protects or measures and what
goes wrong without it, and what counts as a pass. Mission Control shows these rows on each test's panel
(`tools/workloads_appendix.py --json`, `test_purpose`); a contract test checks that every test id in every plan has
all three fields.

## 1. Tests

| ID | What it does | Why it's needed | Pass |
|---|---|---|---|
| COMPAT | Before any measurement, checks that both engines run the pinned versions and settings, and that no service update is pending. | A result is only comparable if both systems run exactly the versions and settings the plan names; a silent service update in the middle of a round would make its numbers incomparable with the other rounds. | versions and settings as pinned (G-01), ClickHouse settings production-grade only (G-11), OpenSearch query settings readable and unchanged (G-14) |
| TC-ENV-01 | Compares the hardware and software of the three ClickHouse hosts and the two load clients: instance type, CPU, kernel, image, zone. | Proves the ClickHouse hosts and the clients are identical, so a latency difference between hosts or runs cannot come from a different machine; the audit taken here is the reference every later unit is compared with. | every compared field equal on all hosts (G-05) |
| TC-ENV-02 | Measures the read and write speed of each ClickHouse data volume with `fio` before the load. | A slow volume would make one host the bottleneck and lower ClickHouse's results for a reason that has nothing to do with the engine. | every node within 10% of the others (G-05) |
| TC-ENV-03 | Measures the network bandwidth from each client to each ClickHouse host with `iperf3`. | A slow network path would cap throughput and inflate latency for one host or client; the test shows the network is not the limit. | every path within 10% of the others (G-05) |
| TC-ENV-04 | Measures the CPU speed of each ClickHouse host with `sysbench`, and moves a host that is more than 3% slower. | Instances of one type can differ by several percent in CPU speed; without this check a slow host would skew ClickHouse's results. OpenSearch nodes cannot be moved, which the report states. | every host within 3% after at most 3 moves (G-05) |
| TC-CAL-01 | Times a request that does no work (OpenSearch `GET /`, ClickHouse `SELECT 1`) and cross-checks the driver against an independent HTTP client. | Gives the fixed cost of one round trip from the client, so small latencies can be read correctly, and proves the driver's own timing is accurate. | the driver is not slower than the independent client by more than max(5%, 1 ms) (a faster driver passes, the difference is recorded); every cross-check request answered; cluster healthy before and after (G-04) |
| TC-VAL-01 | Runs every catalog query on both engines with 3 literal sets and compares the answers, and checks the generator's invariants on the loaded data. | Latency is only comparable when both engines return the same answer; a query that answers differently is excluded from scoring instead of being compared. | each query match or approx within its tolerance (G-02); answers under the size limits (G-13); data invariants hold (G-17) |
| TC-VAL-02 | Runs the TC-VAL-01 answer check over all 12 literal sets that the serial passes and the mixes rotate through, on a loaded round, without timing anything. | TC-VAL-01 checks 3 literal sets; the timed tests use 12. This shows the answers also agree on the literal sets the scored latencies come from. | each query match or approx on every literal set (G-02); answers under the size limits (G-13); a query empty on both systems in more than 25% of its literal sets is not scored (G-20) |
| TC-ING-01 | Loads the round's data into both engines from the same files and measures the load rate. | Measures ingest throughput, and every later test runs on this load: its row identity check proves both engines hold exactly the same rows. After the load it records every live schema (ClickHouse tables of every node, OS-OPT indices) for the report's Schemas section (D-120, D-125). | row counts and checksums equal the manifest on both engines (G-03); cluster healthy (G-04); no restart (G-08) |
| TC-ING-02 | Loads ClickHouse from the same NDJSON documents OS-OPT receives in TC-ING-01, one JSONEachRow insert per OS-OPT `_bulk` body at OS-OPT's loader setting, into a scratch database that is checked and dropped (D-119). | TC-ING-01 loads each engine on its own bulk path (OS-OPT JSON, ClickHouse Parquet), so its two rates differ by format as well as by engine; this load at the same format shows how much of the gap each causes. Optional, not scored. | scratch row counts and checksums equal the manifest (G-03); cluster healthy (G-04); no restart (G-08) |
| TC-STO-01 | Measures the stored size of the loaded data on both engines after it settles. | Storage per row and compression drive cost; the comparison needs both engines measured on the same rows. | sizes read on both engines; cluster healthy (G-04) |
| TC-SER-01 | Runs each query alone, one at a time, after warm-up, and measures its latency over repeated runs with rotating literals. | The headline per-query latency with nothing else running: how fast each engine answers each question when it has the whole cluster. | 0 errors on scored queries (G-07); client not the limit (G-06); answers checked in TC-VAL-01 (G-02); no restart (G-08); telemetry present (G-10) |
| TC-SER-04 | Runs the TC-SER-01 procedure on ClickHouse alone with its query condition cache off (`use_query_condition_cache = 0`, a Production-tier setting of the pinned release), on windows of its own (D-94). | Shows how much of ClickHouse's serial latency comes from the condition cache, which remembers which granules a filter excluded; a check beside TC-SER-01, not scored. | as TC-SER-01 (CH only); the setting is Production tier (G-11) |
| TC-SER-05 | Retired with the target schemas (D-140); earlier runs ran the qlogs queries on OS-OPT against `obench-qlogs-tpl`, the qlogs documents indexed with the AWS logs template's settings (D-100). | Shows whether the template's layout (time sort, low-cardinality fields) changes OS-OPT's latency on these queries against the as-written OTel v1.2 mapping; an addendum, not scored. | as TC-SER-01 (OS-OPT only); answers checked on the same index in TC-VAL-01 (G-02) |
| TC-CS-01 | Builds the ClickStack logs and traces tables from ClickStack's own DDL on a kept stack and fills them by copying the round's loaded tables on the server (D-124). | Gives ClickHouse the published OTel/ClickStack schema on exactly the round's rows, without a new load; the DDL diff shows nothing but the listed substitutions changed. | every node UTC; no DDL difference; Production-tier settings (G-11); copy identical to the round's tables by count and checksums (G-03c) |
| TC-CS-02 | Checks the answers of both ClickStack text sets against OS-OPT and against the round's own CH texts. | A latency is only comparable when the ClickStack texts return the same answers as the round's. | each query match or approx under its catalog rule; differences listed with their reason |
| TC-CS-03 | Times the round's CH texts and both ClickStack text sets alternately in one session. | Shows what reading attributes from the maps (cs_map) or from ClickStack's materialized columns (cs_mat) costs against the obench layout, under the same conditions; an addendum, not scored. | G-19 on the ClickStack tables; 0 errors per pass |
| TC-CS-04 | Records the storage of the round's tables and of the ClickStack tables. | The schemas differ in columns, codecs and indexes; their sizes show what that costs on the same rows. | sizes read for both databases |
| TC-AA-01 | Runs the TC-SER-01 procedure twice back to back on the same system and load. | Measures the run-to-run noise of the same system, so a difference between engines smaller than that noise is reported as a tie, not a win. | both passes complete with 0 errors (G-07) |
| TC-SER-02 | Runs each query once, with a literal set never used before on that load. | Measures first-run latency, what a user sees for a new question, which the hot repeats of TC-SER-01 hide. | 0 errors (G-07); cluster healthy (G-04) |
| TC-SER-03 | Measures latency after every data node is rebooted (cold caches). | Shows the cost of cold caches. Not run on the tested build: rebooting managed OpenSearch nodes did not reset their state (G-16 failed, D-43). | G-16 passes, then the TC-SER-01 rules |
| SAT-PROBE | Sends one light query at a doubling rate until the system, not the client, stops it. | Proves the load clients can drive the system to its limit before any sweep is trusted; a sweep whose client gives out first would report the client's limit as the engine's. | the system saturates while the client stays healthy (G-06); the stop reason is a system limit (D-75, D-77) |
| TC-CON-01 | Raises the request rate of the SRE query mix step by step and finds the highest rate whose p99 stays within the target. | Concurrency: how many requests per second each engine can serve within the latency target, which serial latency alone does not show. | the step above the reading saturated the system (D-75, D-77); client healthy (G-06); errors < 0.1% per step (G-07) |
| TC-CON-02 | The TC-CON-01 search on the APM query mix. | The same capacity question for trace-style queries, which load the engines differently. | as TC-CON-01 |
| TC-CON-03 | The TC-CON-01 search on the mixed mix (SRE, APM and analyst queries). | The same capacity question for a realistic mixed workload; its knee also sets the rates of TC-SOAK-01 and TC-CON-05. | as TC-CON-01; when no rate meets 2 s, the result names the query that sets the floor (D-84) |
| TC-CON-03S | Retired by D-95 (TC-CON-03 brackets 10 s itself); kept for the runs that used it: the TC-CON-03 search with the knee searched at p99 <= 10 s, a secondary target (D-84). | One slow M-MIX query can take longer than 2 s alone, so the 2 s sweep may measure that query, not throughput; this gives the mix a knee that reflects load. Not scored. | as TC-CON-01, at the 10 s target |
| TC-HOLD-01S | Holds the TC-CON-03S knee for 20 minutes against 10 s (D-84). | Shows whether the secondary M-MIX knee can be sustained. Not scored. | as TC-HOLD-01, at the 10 s target |
| TC-PEAK-01S | The TC-PEAK-01 run from TC-CON-03S's first saturated step (D-84). | The SLO-free peak of the mixed mix from a start that reflects load. | as TC-PEAK-01 |
| TC-CON-04 | The TC-CON-01 search on the M-Q mix (the queries that run or cover the OTel set, D-104), scored at its planned 2 s target (D-95; the D-80 rounds searched it at 5 s). | The capacity reading for the OTel-set queries; its knee sets the rate of TC-HOLD-01 and the start of TC-PEAK-01 on the same round. | as TC-CON-01, at the 5 s target (D-80) |
| TC-CON-05 | The TC-CON-03 search while steady ingest runs at three write levels. | Shows how read capacity drops while data is being written, which a read-only sweep cannot show. | as TC-CON-01; ingest within 5% of its target with 0 rejected writes |
| TC-HOLD-01 | Holds the knee rate of the round's sweep for 20 minutes and checks the target in every 5-minute window. | A knee found in 3-minute steps may not hold for longer; this shows the rate the system can sustain. It fails when its sweep found no knee. | every window meets the p99 target with errors < 0.1%, at the knee or after at most two 10% steps down |
| TC-PEAK-01 | Starts at the sweep's first saturated step and raises the rate further with no latency target, counting OK answers only. | Shows the most a system can answer when latency does not matter, and how it degrades past the knee. | the run ends by saturation (achieved rate under 90% of offered, errors over 1%, or p99 over 10x the target) with a healthy client (G-06) |
| TC-MIX-01 | Runs the SRE mix while data is being written at a steady rate. | Real systems are queried while they ingest; this shows how ingest affects query latency. | query and ingest rates met; errors < 0.1% (G-07); client healthy (G-06) |
| TC-FRS-01 | Writes one marker row per second and measures how long each takes to become visible to queries. | Freshness: how soon new data can be searched, which matters for alerting and live dashboards. | every marker seen; lag measured on both engines |
| TC-DSH-01 | Simulates users who open a dashboard and refresh it every 30 seconds, growing the number of users. | Dashboards send many queries at once; this shows how many users each engine supports within the target. | most users with dashboard p99 <= 2 s; errors < 0.1% (G-07); client healthy (G-06) |
| TC-ALR-01 | Evaluates a growing number of alert rules, each once a minute over its 15-minute window. | Alerting is a steady background query load; this shows how many rules each engine evaluates on time. | most rules with p99 <= 2 s and every evaluation inside its minute |
| TC-WIN-01 | Runs a fixed set of queries over time windows from 15 minutes to 7 days. | Shows how latency grows with the time range a user asks about. | 0 errors (G-07) |
| TC-ISO-01 | Runs the SRE mix alone, then next to 1 and 4 streams of heavy queries. | Shows whether one heavy user slows everyone else down. | the mix's p99 is measured in all three cases; errors listed |
| TC-SOAK-01 | Runs the mixed mix at 70% of its knee for 2 hours. | Finds slow degradation (memory growth, garbage collection, merges) that short tests miss. | p99 trend and errors per 10-minute window recorded; cluster healthy (G-04); no restart (G-08) |
| TC-LIM-01 | Sends heavy probe queries over growing time windows with a 60 s timeout. | Shows where each engine stops answering (timeout, memory or breaker error, result cap) instead of guessing. | each probe's outcome recorded (listed, not timed) |
| TC-SCL-01 | Loads the small tier into the full topology and runs the serial test on it. | Shows how latency grows from tier S to tier M (100x the rows), per engine. | as TC-SER-01 on both tiers |
| TC-SCL-02 | Optional: the serial test and one sweep on tier L. | Shows the next scale step if time and budget allow. | as TC-SER-01 and TC-CON-03 |
| TC-CAP-01 | Lists the queries and features one side cannot express as written. | A query that one engine cannot run is listed, not silently dropped or timed. | the list is complete and each entry has its reason |

## 2. Gates in plain words

| Gate | Meaning |
|---|---|
| G-01 | both engines run the pinned versions, and no service update is pending |
| G-02 | both engines return the same answer (or within the stated tolerance) |
| G-03 | both engines hold exactly the rows of the dataset manifest |
| G-04 | the clusters are healthy before and after the unit |
| G-05 | the ClickHouse hosts are the hosts that were qualified |
| G-06 | the load client is not the limit, so the measurement is of the system |
| G-07 | errors stay within the limit; rejected requests are counted, never retried silently |
| G-08 | no process restarted during the unit |
| G-09 | the unit's raw data is archived and checked before the next unit |
| G-10 | the 1 s telemetry covers the unit |
| G-11 | ClickHouse uses production-grade settings only |
| G-12 | raw data stays out of git |
| G-13 | no answer is truncated by a result-size limit |
| G-14 | OpenSearch's query settings are readable and unchanged within the round |
| G-15 | the unmodified AWS templates still work on the build (reported, not blocking) |
| G-16 | a reboot really empties the caches (needed for TC-SER-03) |
| G-17 | the generator's invariants hold on the loaded data |
| G-18 | retired with the target schemas (D-140); earlier runs checked that the qlogs query texts were the pinned unified-set texts |
| G-19 | ClickHouse full-text queries are answered by the text index, not a full scan |
| G-20 | no scored query answers nothing on both systems for most of its parameter sets |
| G-21 | whether any OS-OPT segment merge failed during the load; reported beside the round's OS-OPT figures, never blocking (D-179) |
| G-22 | the OS-OPT index mapping the data created follows the schema file, so the index holds the fields and types the file describes |

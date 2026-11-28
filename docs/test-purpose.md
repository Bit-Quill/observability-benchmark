# Test purposes

One row per test id in `plans/`: what the test does, why it is needed, and what counts as a pass. The procedure,
metrics and tier of each test are in [test plan section 7](test-plan.md#7-test-cases), the gates in
[section 11](test-plan.md#11-validity-gates), and the labels in the [glossary](glossary.md). Mission Control and
the reports show these rows on each test's panel; a test checks that every test id of every plan has all three
fields.

## 1. Tests

| ID | What it does | Why it's needed | Pass |
|---|---|---|---|
| COMPAT | Checks, before any measurement, that both systems run the pinned versions and settings and that no service update is pending. | Results are comparable only when both systems run what the plan names. | versions and settings as pinned (G-01); ClickHouse settings Production tier only (G-11); OpenSearch query settings readable and unchanged (G-14) |
| TC-ENV-01 | Compares the instance type, CPU, kernel, image and zone of the three ClickHouse hosts and the two clients. | Proves a latency difference cannot come from a different machine. | every compared field equal on all hosts (G-05) |
| TC-ENV-02 | Measures each ClickHouse data volume with `fio`. | A slow volume would make one host the bottleneck. | every node within 10% of the others (G-05) |
| TC-ENV-03 | Measures the bandwidth from each client to each ClickHouse host with `iperf3`. | A slow path would cap throughput and add latency. | every path within 10% of the others (G-05) |
| TC-ENV-04 | Measures each ClickHouse host's CPU with `sysbench` and replaces a host more than 3% slower. | Instances of one type differ by several percent in CPU speed. OpenSearch nodes cannot be replaced; the report says so. | every host within 3% after at most 3 replacements (G-05) |
| TC-CAL-01 | Times a request that does no work on each system and cross-checks the driver against an independent HTTP client. | Gives the fixed cost of a round trip and proves the driver's timing. | the driver is not slower than the independent client by more than max(5%, 1 ms); every cross-check request answered; clusters healthy (G-04) |
| TC-CAL-02 | Times a no-op, a query-engine no-op and `Q0` (100 timestamps of a 10-hour window). Unscored. | Separates the request path from entering the engine and from reading a few rows. | every answer of `Q0` has exactly min(100, rows in the window) rows, all inside the window; a refusal or a failed check is a result, never a halt |
| TC-VAL-01 | Runs every query on both systems with 3 literal sets, compares the answers, and checks the data invariants. | Latency is comparable only when both answers agree; a query that differs is not scored. | each query `match` or `approx` within its tolerance (G-02); answers under the size limits (G-13); data invariants hold (G-17) |
| TC-VAL-02 | Runs the TC-VAL-01 check over all 12 literal sets the timed tests use, without timing. | Shows the answers agree on the values the scored latencies come from. | each query `match` or `approx` on every literal set (G-02); answers under the size limits (G-13); a query empty on both systems in more than 25% of its literal sets is not scored (G-20) |
| TC-ING-01 | Loads the round's data into both systems from the same files, measures the rate, and records the live schemas. | Measures ingest and proves both systems hold the same rows for every later test. | row counts and totals equal the dataset on both systems (G-03); clusters healthy (G-04); no restart (G-08) |
| TC-ING-02 | Loads ClickHouse from the JSON documents OS-OPT receives, into a scratch database. Optional, not scored. | Shows how much of the ingest gap the input format causes. | scratch row counts and totals equal the dataset (G-03); clusters healthy (G-04); no restart (G-08) |
| TC-STO-01 | Measures the stored size of the loaded data on both systems after merges settle. | Storage per row drives cost. | sizes read on both systems; clusters healthy (G-04) |
| TC-SER-01 | Runs each query alone after warm-up, repeatedly, each time with new parameter values. | The headline latency of each question with nothing else running. | 0 errors on scored queries (G-07); client not the limit (G-06); answers checked (G-02); no restart (G-08); telemetry present (G-10) |
| TC-SER-06 | Times again with a 300 s limit each query that timed out at 60 s: 1 warm-up and 3 executions per system. Unscored. | Says how far over the limit an excluded query runs. | no query timed out, or every probed query has 3 timed executions on both systems; an execution over 300 s is recorded as ">300 s", a result, never a halt |
| TC-SER-04 | Runs the TC-SER-01 procedure on ClickHouse with its query condition cache off. Unscored. | Shows how much of ClickHouse's latency that cache gives when it is on. | as TC-SER-01 (ClickHouse only); the setting is Production tier (G-11) |
| TC-SER-05 | Retired. Ran the OTel-set queries on an index with the AWS logs template's settings. | Showed the template layout's effect. Not scored. | as TC-SER-01 (OS-OPT only); answers checked on the same index (G-02) |
| TC-CS-01 | Builds the ClickStack tables from their DDL and fills them by copying the round's tables on the server. | Gives ClickHouse the published schema on the round's rows. | every node UTC; no DDL difference; Production-tier settings (G-11); copy equal to the round's tables (G-03) |
| TC-CS-02 | Checks the ClickStack texts' answers against OS-OPT and the round's ClickHouse texts. | A latency is comparable only when the answers agree. | each query `match` or `approx` under its rule; differences listed with their reason |
| TC-CS-03 | Times the round's ClickHouse texts and the ClickStack texts alternately. Not scored. | Shows what the ClickStack schema costs. | text index used (G-19); 0 errors per pass |
| TC-CS-04 | Records the storage of the round's and the ClickStack tables. | Shows what the schema differences cost on the same rows. | sizes read for both databases |
| TC-AA-01 | Runs the TC-SER-01 procedure twice back to back on one system and load. | Measures a system's noise against itself, so a smaller difference is a tie. | both passes complete with 0 errors (G-07) |
| TC-SER-02 | Runs each query once with parameter values new to the load. | Measures first-run latency, what a user sees for a new question. | 0 errors (G-07); clusters healthy (G-04) |
| TC-SER-03 | Measures latency after a reboot of every data node. Not run. | Would show the cost of cold caches; managed node reboots did not reset them (G-16). | G-16 passes, then the TC-SER-01 rules |
| SAT-PROBE | Sends one light query at a doubling rate until the system stops it. | Proves the clients can drive the system to its limit. | the system saturates while the client stays healthy (G-06) |
| TC-CON-01 | Raises the rate of the SRE mix step by step to the highest rate whose p99 meets the target. | Shows the requests per second each system serves within the target. | the step above the reading saturated the system; client healthy (G-06); errors under 0.1% per step (G-07) |
| TC-CON-02 | The TC-CON-01 search on the APM mix. | The same question for trace queries. | as TC-CON-01 |
| TC-CON-03 | The TC-CON-01 search on the mixed mix. | The same question for a mixed workload; its knee sets the rates of TC-SOAK-01 and TC-CON-05. | as TC-CON-01; when no rate meets 2 s, the result names the query that sets the floor |
| TC-CON-03S | Retired. TC-CON-03 at a 10 s target. | Gave the mixed mix a knee when its slowest query alone took over 2 s. Not scored. | as TC-CON-01, at the 10 s target |
| TC-HOLD-01S | Retired. Held the TC-CON-03S knee for 20 minutes. | Showed whether that knee holds. Not scored. | as TC-HOLD-01, at the 10 s target |
| TC-PEAK-01S | Retired. TC-PEAK-01 from TC-CON-03S's first saturated step. | The mixed mix's peak from that start. | as TC-PEAK-01 |
| TC-CON-04 | The TC-CON-01 search on the M-Q mix at a 2 s target. | The throughput of the OTel-set queries; its knee sets TC-HOLD-01 and TC-PEAK-01. | as TC-CON-01 |
| TC-CON-05 | The TC-CON-03 search during steady ingest at three write levels. | Shows how read capacity drops while data is written. | as TC-CON-01; ingest within 5% of its target with 0 rejected writes |
| TC-HOLD-01 | Holds the sweep's knee rate for 20 minutes, checked in 5-minute windows. | A knee from 3-minute steps may not hold longer. | every window meets the p99 target with errors under 0.1%, at the knee or after at most two 10% steps down |
| TC-PEAK-01 | Raises the rate past the knee with no latency target, counting answered requests. | Shows the most a system answers when latency does not matter. | the run ends by saturation with a healthy client (G-06) |
| TC-MIX-01 | Runs the SRE mix during steady ingest. | Shows how ingest affects query latency. | query and ingest rates met; errors under 0.1% (G-07); client healthy (G-06) |
| TC-FRS-01 | Writes one marker row per second and times until each is visible. | Shows how soon new data can be searched. | every marker seen; lag measured on both systems |
| TC-DSH-01 | Simulates a growing number of users refreshing a dashboard every 30 s. | Shows how many dashboard users each system supports. | most users with dashboard p99 at most 2 s; errors under 0.1% (G-07); client healthy (G-06) |
| TC-ALR-01 | Evaluates a growing number of alert rules, each once a minute. | Shows how many rules each system evaluates on time. | most rules with p99 at most 2 s and every evaluation inside its minute |
| TC-WIN-01 | Runs 8 queries over windows from 15 minutes to 7 days. | Shows how latency grows with the time range. | 0 errors (G-07) |
| TC-ISO-01 | Runs the SRE mix alone, then beside 1 and 4 heavy query streams. | Shows whether one heavy user slows the others. | the mix's p99 measured in all three cases; errors listed |
| TC-SOAK-01 | Runs the mixed mix at 70% of its knee for 2 hours. | Finds slow degradation that short tests miss. | p99 and errors recorded per 10-minute window; clusters healthy (G-04); no restart (G-08) |
| TC-LIM-01 | Sends heavy probe queries over growing windows with a 60 s timeout. | Shows where each system stops answering. | each probe's outcome recorded (listed, not timed) |
| TC-SCL-01 | Loads tier S into the full topology and runs the serial test. | Shows how latency grows from tier S to tier M. | as TC-SER-01 on both tiers |
| TC-SCL-02 | Optional: the serial test and one sweep on tier L. | Shows the next scale step. | as TC-SER-01 and TC-CON-03 |
| TC-CAP-01 | Lists the queries and features one system cannot express. | A query one system cannot run is listed, not dropped. | the list is complete and each entry has its reason |

## 2. Gates in plain words

| Gate | Meaning |
|---|---|
| G-01 | both systems run the pinned versions, and no service update is pending |
| G-02 | both systems return the same answer, or one within the stated tolerance |
| G-03 | both systems hold exactly the rows of the dataset |
| G-04 | the clusters are healthy before and after the unit |
| G-05 | the ClickHouse hosts are the hosts that were qualified |
| G-06 | the load client is not the limit, so the measurement is of the system |
| G-07 | errors stay within the limit; rejected requests are counted, never retried silently |
| G-08 | no process restarted during the unit |
| G-09 | the unit's raw data is archived and checked before the next unit |
| G-10 | the 1 s telemetry covers the unit |
| G-11 | ClickHouse uses Production-tier settings only |
| G-12 | raw data stays out of git |
| G-13 | no answer is truncated by a result-size limit |
| G-14 | OpenSearch's query settings are readable and unchanged within the round |
| G-15 | the unmodified AWS index templates still load on the build (reported, not blocking) |
| G-16 | a reboot really empties the caches (needed for TC-SER-03) |
| G-17 | the generator's invariants hold on the loaded data |
| G-18 | retired: checked that the OTel-set query texts were the pinned texts |
| G-19 | ClickHouse full-text queries read the text index, not a full scan |
| G-20 | no scored query answers nothing on both systems for most of its parameter sets |
| G-21 | whether any OS-OPT segment merge failed during the load (reported, never blocking) |
| G-22 | the OS-OPT index mapping the data created follows the schema file |

# Test purposes

One row per test id in `plans/`: what the test does, why it is needed, and what counts as a pass. The procedure,
metrics and tier of each test are in [test plan section 7](test-plan.md#7-test-cases), the gates in
[section 11](test-plan.md#11-validity-gates), and the labels in the [glossary](glossary.md). Mission Control and
the reports show these rows on each test's panel; a test checks that every test id of every plan has all three
fields.

## 1. Tests

| ID | What it does | Why it's needed | Pass |
|---|---|---|---|
| COMPAT | Checks, before any measurement, that both systems run the pinned versions and settings and that no service update is pending. | Results are comparable only when both systems run exactly what the plan names. | versions and settings as pinned (G-01); ClickHouse settings Production tier only (G-11); OpenSearch query settings readable and unchanged (G-14) |
| TC-ENV-01 | Compares the hardware and software of the three ClickHouse hosts and the two clients: instance type, CPU, kernel, image, zone. | Proves that a latency difference cannot come from a different machine. Later units are compared with this audit. | every compared field equal on all hosts (G-05) |
| TC-ENV-02 | Measures the read and write speed of each ClickHouse data volume with `fio`. | A slow volume would make one host the bottleneck. | every node within 10% of the others (G-05) |
| TC-ENV-03 | Measures the network bandwidth from each client to each ClickHouse host with `iperf3`. | A slow network path would cap throughput and add latency. | every path within 10% of the others (G-05) |
| TC-ENV-04 | Measures the CPU speed of each ClickHouse host with `sysbench` and replaces a host that is more than 3% slower. | Instances of one type can differ by several percent in CPU speed. OpenSearch nodes cannot be replaced, which the report states. | every host within 3% after at most 3 replacements (G-05) |
| TC-CAL-01 | Times a request that does no work (OpenSearch `GET /`, ClickHouse `SELECT 1`) and cross-checks the driver against an independent HTTP client. | Gives the fixed cost of one round trip, so small latencies can be read correctly, and proves the driver's timing is accurate. | the driver is not slower than the independent client by more than max(5%, 1 ms); every cross-check request answered; clusters healthy (G-04) |
| TC-CAL-02 | Times three requests of growing work on each system: one that does no work, one that enters the query engine and does no work, and `Q0`, which reads 100 timestamps of a 10-hour window. Unscored. | Separates the cost of the request path from the cost of entering the query engine and of reading a few rows. | every answer of `Q0` has exactly min(100, rows in the window) rows, all inside the window; a refusal or a failed check is a result, never a halt |
| TC-VAL-01 | Runs every query on both systems with 3 literal sets, compares the answers, and checks the generator's invariants on the loaded data. | Latency is comparable only when both systems return the same answer. A query that answers differently is not scored. | each query `match` or `approx` within its tolerance (G-02); answers under the size limits (G-13); data invariants hold (G-17) |
| TC-VAL-02 | Runs the answer check of TC-VAL-01 over all 12 literal sets that the timed tests use, without timing. | Shows that the answers agree on the parameter values the scored latencies come from. | each query `match` or `approx` on every literal set (G-02); answers under the size limits (G-13); a query empty on both systems in more than 25% of its literal sets is not scored (G-20) |
| TC-ING-01 | Loads the round's data into both systems from the same files and measures the load rate. Records every live schema after the load. | Measures ingest, and proves that both systems hold exactly the same rows for every later test. | row counts and totals equal the dataset on both systems (G-03); clusters healthy (G-04); no restart (G-08) |
| TC-ING-02 | Loads ClickHouse from the same JSON documents OS-OPT receives, into a scratch database that is checked and dropped. Optional, not scored. | TC-ING-01 loads each system in its own format (OS-OPT JSON, ClickHouse Parquet). This load shows how much of the gap the format causes. | scratch row counts and totals equal the dataset (G-03); clusters healthy (G-04); no restart (G-08) |
| TC-STO-01 | Measures the stored size of the loaded data on both systems after merges settle. | Storage per row drives cost; the comparison needs both systems measured on the same rows. | sizes read on both systems; clusters healthy (G-04) |
| TC-SER-01 | Runs each query alone after warm-up and measures its latency over repeated runs, each with new parameter values. | The headline latency: how fast each system answers each question with nothing else running. | 0 errors on scored queries (G-07); client not the limit (G-06); answers checked (G-02); no restart (G-08); telemetry present (G-10) |
| TC-SER-06 | Times again, with a 300 s limit, each query that timed out at 60 s on either system in TC-SER-01 or TC-SER-02: 1 warm-up and 3 timed executions per system. Unscored. | A query left out of the scores for timeouts has no latency. This says how far over the limit it runs. | no query timed out, or every probed query has 3 timed executions on both systems; an execution over 300 s is recorded as ">300 s", a result, never a halt |
| TC-SER-04 | Runs the TC-SER-01 procedure on ClickHouse alone with its query condition cache off. Unscored. | Shows how much of ClickHouse's latency comes from that cache in a run where the cache is on. | as TC-SER-01 (ClickHouse only); the setting is Production tier (G-11) |
| TC-SER-05 | Retired. Ran the OTel-set queries on an OS-OPT index with the AWS logs template's settings. | Showed whether the template's layout changes OS-OPT's latency on those queries. Not scored. | as TC-SER-01 (OS-OPT only); answers checked on the same index (G-02) |
| TC-CS-01 | Builds the ClickStack logs and traces tables from ClickStack's own DDL and fills them by copying the round's tables on the server. | Gives ClickHouse the published schema on exactly the round's rows, without a new load. | every node UTC; no DDL difference; Production-tier settings (G-11); copy equal to the round's tables (G-03) |
| TC-CS-02 | Checks the answers of the ClickStack query texts against OS-OPT and against the round's own ClickHouse texts. | A latency is comparable only when the texts return the same answers. | each query `match` or `approx` under its rule; differences listed with their reason |
| TC-CS-03 | Times the round's ClickHouse texts and the ClickStack texts alternately in one session. Not scored. | Shows what the ClickStack schema costs against the round's schema under the same conditions. | text index used (G-19); 0 errors per pass |
| TC-CS-04 | Records the storage of the round's tables and of the ClickStack tables. | Shows what the schema differences cost on the same rows. | sizes read for both databases |
| TC-AA-01 | Runs the TC-SER-01 procedure twice back to back on the same system and load. | Measures the noise of one system against itself, so a smaller difference between systems is a tie, not a win. | both passes complete with 0 errors (G-07) |
| TC-SER-02 | Runs each query once with parameter values never used before on that load. | Measures first-run latency, what a user sees for a new question. | 0 errors (G-07); clusters healthy (G-04) |
| TC-SER-03 | Measures latency after every data node is rebooted. Not run on the tested build. | Would show the cost of cold caches. Rebooting managed OpenSearch nodes did not reset them (G-16 failed). | G-16 passes, then the TC-SER-01 rules |
| SAT-PROBE | Sends one light query at a doubling rate until the system, not the client, stops it. | Proves the clients can drive the system to its limit before any sweep is trusted. | the system saturates while the client stays healthy (G-06) |
| TC-CON-01 | Raises the request rate of the SRE query mix step by step and finds the highest rate whose p99 meets the target. | Shows how many requests per second each system serves within the target. | the step above the reading saturated the system; client healthy (G-06); errors under 0.1% per step (G-07) |
| TC-CON-02 | The TC-CON-01 search on the APM query mix. | The same question for trace-style queries. | as TC-CON-01 |
| TC-CON-03 | The TC-CON-01 search on the mixed query mix. | The same question for a mixed workload. Its knee also sets the rates of TC-SOAK-01 and TC-CON-05. | as TC-CON-01; when no rate meets 2 s, the result names the query that sets the floor |
| TC-CON-03S | Retired. The TC-CON-03 search with the knee at a p99 of 10 s; TC-CON-03 reads that target itself. | Gave the mixed mix a knee when its slowest query alone took longer than 2 s. Not scored. | as TC-CON-01, at the 10 s target |
| TC-HOLD-01S | Retired. Held the TC-CON-03S knee for 20 minutes against 10 s. | Showed whether that knee can be sustained. Not scored. | as TC-HOLD-01, at the 10 s target |
| TC-PEAK-01S | Retired. The TC-PEAK-01 run from TC-CON-03S's first saturated step. | The SLO-free peak of the mixed mix from that start. | as TC-PEAK-01 |
| TC-CON-04 | The TC-CON-01 search on the M-Q mix, the queries that run or cover the OTel set, at a 2 s target. | The throughput reading for the OTel-set queries. Its knee sets the rate of TC-HOLD-01 and the start of TC-PEAK-01. | as TC-CON-01 |
| TC-CON-05 | The TC-CON-03 search while steady ingest runs at three write levels. | Shows how read capacity drops while data is written. | as TC-CON-01; ingest within 5% of its target with 0 rejected writes |
| TC-HOLD-01 | Holds the knee rate of the round's sweep for 20 minutes and checks the target in every 5-minute window. | A knee found in 3-minute steps may not hold for longer. | every window meets the p99 target with errors under 0.1%, at the knee or after at most two 10% steps down |
| TC-PEAK-01 | Starts at the sweep's first saturated step and raises the rate with no latency target, counting answered requests only. | Shows the most a system can answer when latency does not matter. | the run ends by saturation with a healthy client (G-06) |
| TC-MIX-01 | Runs the SRE mix while data is written at a steady rate. | Shows how ingest affects query latency. | query and ingest rates met; errors under 0.1% (G-07); client healthy (G-06) |
| TC-FRS-01 | Writes one marker row per second and measures how long each takes to become visible to queries. | Shows how soon new data can be searched, which matters for alerts and live dashboards. | every marker seen; lag measured on both systems |
| TC-DSH-01 | Simulates users who refresh a dashboard every 30 seconds, with a growing number of users. | Shows how many dashboard users each system supports within the target. | most users with dashboard p99 at most 2 s; errors under 0.1% (G-07); client healthy (G-06) |
| TC-ALR-01 | Evaluates a growing number of alert rules, each once a minute over its 15-minute window. | Shows how many rules each system evaluates on time. | most rules with p99 at most 2 s and every evaluation inside its minute |
| TC-WIN-01 | Runs 8 queries over time windows from 15 minutes to 7 days. | Shows how latency grows with the time range. | 0 errors (G-07) |
| TC-ISO-01 | Runs the SRE mix alone, then next to 1 and 4 streams of heavy queries. | Shows whether one heavy user slows everyone else down. | the mix's p99 measured in all three cases; errors listed |
| TC-SOAK-01 | Runs the mixed mix at 70% of its knee for 2 hours. | Finds slow degradation (memory growth, garbage collection, merges) that short tests miss. | p99 and errors recorded per 10-minute window; clusters healthy (G-04); no restart (G-08) |
| TC-LIM-01 | Sends heavy probe queries over growing time windows with a 60 s timeout. | Shows where each system stops answering (timeout, memory or breaker error, result cap). | each probe's outcome recorded (listed, not timed) |
| TC-SCL-01 | Loads tier S into the full topology and runs the serial test on it. | Shows how latency grows from tier S to tier M (10 times the rows) on the same stack. | as TC-SER-01 on both tiers |
| TC-SCL-02 | Optional: the serial test and one sweep on tier L. | Shows the next scale step. | as TC-SER-01 and TC-CON-03 |
| TC-CAP-01 | Lists the queries and features one system cannot express as written. | A query that one system cannot run is listed, not dropped or timed. | the list is complete and each entry has its reason |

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

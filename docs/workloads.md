# Workloads: personas, queries, equivalence rules, mixes

Query texts: [queries/catalog/](../queries/catalog/) (`sre-logs.yaml`, `apm-spans.yaml`, `analyst.yaml`, `logs-q.yaml`),
parameters [`params.yaml`](../queries/catalog/params.yaml), mixes [`mixes.yaml`](../queries/catalog/mixes.yaml). Field
names of the persona suites are the `obench` naming of [data-generation.md](data-generation.md) section 4 (D-15); suite
Q uses the field names of its own mapping (section 2.2, D-38). Each catalog entry names its probe
counterpart in [queries/probe/](../queries/probe/) (21 probes, run on both engines on tier S in the pilot,
[pilot report](pilot/pilot-report.md) E4) and uses the form that worked there; entries without a probe counterpart are
marked "not probed" and are the first ones checked in TC-VAL-01. What exactly runs is generated from these files by
`tools/workloads_appendix.py`: the data in [Appendix A](#appendix-a-data-schemas-one-canonical-row-preview-literal-pools)
below, every query text (template and rendered) with a short answer preview and every test's requests in
[workloads-appendix.md](workloads-appendix.md).

## 1. Personas

| Persona | Who | Typical question | Data | Windows | Latency expectation used for SLOs |
|---|---|---|---|---|---|
| SRE / on-call | engineer handling an alert | what is failing now, since when, where, show me lines | logs | 15 min - 24 h | interactive: p99 <= 1 s (M-SRE); suite Q mix p99 <= 2 s (M-Q) |
| Developer / APM | service owner | which operation is slow, which release broke it, what calls what | spans + logs | 1 h - 24 h | p99 <= 2 s (M-APM) |
| Analyst / capacity | platform / FinOps | volume and latency trends, high-cardinality counts, text patterns | logs + spans | 24 h - 7 days | serial only (no SLO); a light subset is in M-MIX |

The OpenSearch observability playground example
`| where severityNumber >= 17 | stats count() as errors by resource.attributes.service.name | sort - errors`
is query S1; in the catalog it reads `| where severity_number >= 17 | stats count() as errors by service_name | sort - errors, service_name`.

Suite Q (section 2.2) belongs to the SRE persona: QA is what dashboards and alert rules run, QB is what an engineer
runs while investigating. Its M-Q mix mixes dashboards with heavier parsing queries, so it uses the 2 s target agreed
for mixed workloads.

## 2. Query catalog (36 persona queries + 27 suite Q queries)

Selectivity classes: **point** (< 1k rows match), **low** (< 0.1% of the window), **medium** (0.1-5%), **high** (> 5% or full window).
Windows end at the fixed dataset end `2026-01-08T00:00:00Z` minus a rotated offset (`params.yaml`).

| ID | Persona | Title | Window | Class | Shape | Rule | Mix | OS SQL |
|---|---|---|---|---|---|---|---|---|
| S1 | SRE | Errors by service | 1h | medium | filter + group | exact_ordered | SRE, MIX | yes |
| S2 | SRE | Error timeline of one service, 1-min buckets | 6h | low | time bucket | exact_ordered | SRE, MIX | |
| S3 | SRE | Count of a full-text term | 1h | low-medium | full-text count | exact | SRE, MIX | |
| S4 | SRE | Newest 100 logs matching a phrase | 24h | low | phrase + sort + limit | exact_ordered | | |
| S5 | SRE | Tail: newest 100 WARN+ logs of a service | 15m | low | filter + sort + limit | exact_ordered | SRE, MIX | |
| S6 | SRE | All logs of one trace | 24h | point | point lookup | exact_ordered | SRE, MIX | yes |
| S7 | SRE | Top 10 error messages of a service | 24h | low | group by text, top-N | exact_ordered (tie key) | | yes |
| S8 | SRE | Distinct pods with errors per service | 24h | medium | distinct count | distinct | | yes |
| S9 | SRE | Severity counts of a service | 15m | low | small group | exact_ordered | SRE, MIX | yes |
| S10 | SRE | Newest 100 logs of a pod | 15m | point | filter on promoted attr + sort | exact_ordered | SRE, MIX | |
| S11 | SRE | Log rate per pod, 5-min buckets | 1h | low | 2-key time bucket | exact_set | SRE, MIX | |
| S12 | SRE | Term trend in a service, 5-min buckets | 24h | low | full-text + bucket | exact_ordered | SRE, MIX | |
| A1 | APM | p50/p95/p99 by service and span name | 1h | high | percentiles | percentile | APM, MIX | yes |
| A2 | APM | RED per service, 15-min buckets | 6h | high | bucket + count + percentile | percentile | APM, MIX | |
| A3 | APM | Trace waterfall | 24h | point | point lookup | exact_ordered | APM, MIX | |
| A4 | APM | Slowest 100 root spans of an endpoint | 24h | low | sort by duration + limit | exact_ordered | APM, MIX | |
| A5 | APM | Service dependency edges (self-join) | 1h | high | join | exact_ordered | | |
| A6 | APM | Errors by service.version | 24h | medium | conditional count | exact | APM, MIX | yes |
| A7 | APM | Error logs joined to root spans, by endpoint | 1h | medium | cross-signal join | exact + distinct | | |
| A8 | APM | Span count by kind and service | 1h | high | small group | exact_set | APM, MIX | yes |
| A9 | APM | Slow requests of an endpoint per minute | 6h | low | numeric filter + bucket | exact_ordered | APM, MIX | |
| A10 | APM | Top 10 span names by p99 | 24h | medium | percentile + top-N | topn_by_approx_metric | | |
| A11 | APM | Top 10 status messages of error spans | 24h | low | group by text, top-N | exact_ordered (tie key) | | |
| A12 | APM | Distinct traces per service | 1h | high | high-cardinality distinct | distinct | APM, MIX | yes |
| L1 | Analyst | Log volume by service, 6-hour buckets | 7d | high | bucket, full window | exact_set | | |
| L2 | Analyst | Top 20 routes with count and p99 | 7d | medium | top-N + percentile | exact_ordered + percentile | | yes |
| L3 | Analyst | Daily distinct sessions | 7d | medium | high-cardinality distinct | distinct | | |
| L4 | Analyst | Severity class per service per day | 7d | high | 3-key group, full window | exact_set | MIX | |
| L5 | Analyst | Count of rare messages | 24h | medium | two-level aggregation | exact | | |
| L6 | Analyst | LIKE on body, by service | 24h | medium | substring scan | exact_ordered | | |
| L7 | Analyst | Regex on body | 24h | medium | regex scan | exact | | |
| L8 | Analyst | Daily count and mean duration by service | 7d | high | bucket + avg | float | | |
| L9 | Analyst | Top 20 pods by error count | 7d | medium | top-N | exact_ordered | | |
| L10 | Analyst | Hourly p99 of one endpoint | 7d | low | bucket + percentile | percentile | | |
| L11 | Analyst | Daily distinct traces | 7d | high | high-cardinality distinct | distinct | | |
| L12 | Analyst | Total and error count over 7 days | 7d | high | full scan, tiny result | exact | MIX | yes |

Probe ids S1-S8, A1-A7, L1-L6 (the pilot probe set) keep their meaning; where a catalog entry differs from its probe
(bucket size, a filter, the count form of L5) the entry says why. A7 is the logs-to-traces join.

### 2.1 Forms the probes settled

| Topic | Pilot result (E4) | Catalog form |
|---|---|---|
| `like` | PPL `like()` is case-insensitive on OS-OPT | ClickHouse matches the lowercased pattern against `lower(Body)` (`ILIKE` until D-88) (L6, QB15) |
| Full-text term | `match()` (standard analyzer, lowercasing) equals ClickHouse `hasTokenCaseInsensitive` for terms delimited by characters both split on | `hasToken(lower(Body), lower(term))`, the same rows, answered by the text index (D-88) (S3, S12) |
| Phrase | `match_phrase()` equals ClickHouse `positionCaseInsensitive() > 0` for single-space phrases | `hasPhrase(lower(Body), phrase)`, the same rows, the text index narrowing them (D-88) (S4) |
| Ties at a cut-off | sorting by count then by the text value still gave different top-N sets on text keys (L5) | text keys sort by count, then by `min(row_id)` of the group, a number both engines compute identically (S7, A11); ASCII keyword keys sort by count, then by name (S1, L2, L9); L5 uses the count form, which has no cut-off |
| Joins | PPL `join left = a right = b ON ... [ subsearch ]` works and equalled ClickHouse on tier S (A5, A7); the right side is capped at `plugins.ppl.join.subsearch_maxout` (50,000 on the tested build) without an error | ClickHouse joins the shard-local right side (D-16); the right-side row count is checked per literal set (D-35, gate G-13) |
| Percentiles | `percentile`, `percentile_approx`, `p99` and SQL `PERCENTILE` return the same approximate values | `percentile` on OS-OPT, `quantile` on ClickHouse, both checked against an exact reference (section 3) |
| Distinct counts | `distinct_count` is approximate at high cardinality (-1.07% for 1.5M traces on tier S, up to 1.84% for QB10 at full size, exact at 17,919 on XS) | `distinct_count` on OS-OPT, `uniq` on ClickHouse, both checked against an exact reference |
| Column order | PPL `stats` returns aggregates before group-by keys | both texts alias every output to the same name; the checker matches columns by name |
| Filters | `search` cannot filter `low_cardinality`/`index: false` fields; `where` works on every field | all filters use `where` |
| Attributes | `flat_object` key access works without backticks; `lookup` against an index with `flat_object` fields fails | the attributes queries group or filter on are promoted columns (`service_name`, `service_version`, `k8s_pod_name`, `http_route`, `session_id`, `user_id`) |
| Unsupported | SQL `MINUS`, SQL `COUNT(*) FILTER (WHERE ...)`, `timechart` without a field named `@timestamp` | not used; time buckets use `stats ... by span(timestamp, <interval>)` |
| Result size | every PPL and SQL response is capped at 10,000 rows with no truncation flag (`total` = `size` = 10,000) | every catalog query returns fewer than 1,000 rows on tier M by design; gate G-13 treats a response at the cap as truncated |

### 2.2 Suite Q: OTel logs dashboard and investigation queries (27)

Source: an OTel logs PPL query set, version 1.2, with its index mapping and field cardinalities. The PPL texts run as
written; the only substitutions are the index name and the two time literals (`logs-q.yaml` header, gate G-18). The
mapping is used as written plus `row_id` (`schemas/opensearch/obench-qlogs-index.json`). Every query uses a 15-minute
window ending at a rotated offset; the window is the only literal, so hot iterations rotate the window offset.

Scope: the 25 timed suite Q queries (QA11 and QB11 are not supported on OS-OPT as written) use 15-minute windows
ending 0 to 165 min before the dataset end, so together they read the last 3 h of the 7 days: 14,562,504 log rows,
1.45% of the 1,001,805,104 at tier M (D-94 moves each execution's window up to 15 min earlier). TC-WIN-01 runs QA3,
QA8, QB8 and QB15 at 1 h, 6 h, 24 h and 7 days in the full plan; the M-core plan has no TC-WIN-01.

| ID | Group | Title | Shape | Rule | Mix | PPL features at risk on OS-OPT |
|---|---|---|---|---|---|---|
| QA1 | dashboard | Log count | count | exact | Q, D-OPS, alerts | |
| QA2 | dashboard | Access-log requests | phrase count | exact | Q, alerts | |
| QA3 | dashboard | Top 10 services | top-N, low cardinality | topn_ties | Q, D-OPS | |
| QA4 | dashboard | Top 20 pods | top-N, high cardinality | topn_ties | Q | |
| QA5 | dashboard | Top 100 (pod, severity) | 2-key top-N | topn_ties | Q | |
| QA6 | dashboard | Count per minute | time bucket | exact_set | Q, D-OPS | |
| QA7 | dashboard | Per-minute count by severity | `timechart` | exact_set | Q, D-OPS | `timechart` (limit 10 + OTHER) |
| QA8 | dashboard | Distinct pods | distinct | distinct | Q | |
| QA9 | dashboard | Distinct pods per service | grouped distinct | exact_set_keys + distinct | Q | |
| QA10 | alerting | HTTP status class shares | conditional sums | float_abs | Q, D-OPS, alerts | `table` |
| QA11 | alerting | Error rate per namespace | phrase in `eval` | exact_set_keys | Q, alerts | `match_phrase` inside `eval`; unsupported on OS-OPT as written (D-47) |
| QA12 | alerting | Severity buckets | nested `IF` | exact_set | Q, D-OPS, alerts | |
| QB1 | investigation | Newest 50 ERROR logs | sorted rows | sorted_prefix | Q | |
| QB2 | investigation | Any 10 logs | unsorted head | any_n | Q | |
| QB3 | investigation | Any 50 access lines | phrase + head | any_n | Q | |
| QB4 | investigation | Any 100 logs, 3 fields | projection + head | any_n | Q | |
| QB5 | investigation | Window newest first, to the cap | sort, 10,000 rows | sorted_prefix | | |
| QB6 | investigation | First 50 ERROR logs by body | sort on text | sorted_prefix | Q | sort on `text` |
| QB7 | investigation | ERROR logs with first word | `rex` + head | any_n | Q | `rex` |
| QB8 | investigation | ERROR logs by first word | `rex` + group | exact_set | Q | `rex` |
| QB9 | investigation | Status per minute, us-east regions | 4 x `rex`, wildcard search | exact_set | Q | `rex`; `search` wildcard |
| QB10 | investigation | Distinct client IPs, us-east-1 | 4 x `rex` + distinct | distinct | Q | `rex` |
| QB11 | investigation | Count by JSON LOG_LEVEL | `spath` on every row | exact_set | Q | `spath`; unsupported on OS-OPT as written (D-47) |
| QB12 | investigation | One ERROR log per pod | `dedup` + head | any_n (distinct pod) | Q | |
| QB13 | investigation | Any 50 distinct bodies | `dedup` on text | any_n (distinct body) | Q | `dedup` on `text` |
| QB14 | investigation | Busiest pods, sample row | `eventstats` + dedup + top-N | topn_ties | Q | `eventstats` |
| QB15 | investigation | LIKE '%error%' by service | substring scan | exact_set | Q | |

`timechart`, `table`, `rex`, `spath` and `eventstats` are experimental PPL commands in open-source OpenSearch 3.3-3.7;
whether OS-OPT runs each of them is checked in E10. The ClickHouse texts are marked `provisional` where the PPL
semantics (output names, `timechart` shape and its OTHER series, the null group of `spath`, `rex` without a match)
are fixed only by running the query; E10 fixes them before TC-VAL-01.

Two suite Q forms need care on ClickHouse:

| Form | ClickHouse text | Why |
|---|---|---|
| `match_phrase(body, 'logtype=ws:access')`, `match_phrase(body, '"level":"ERROR"')` | `hasPhrase(lower(Body), 'logtype=ws:access')` (QA2, QB3, QB10; D-88); `positionCaseInsensitive()` on the literal inside `countIf` (QA11, not timed, D-47) | the generator writes these token sequences only in that literal form (invariants I-2, I-3), so phrase and substring agree; G-17 checks it on the loaded data |
| `dedup` + `head`, `eventstats` + `dedup` | `LIMIT 1 BY`; `GROUP BY` with `argMin(tuple(...), RowId)` | one arbitrary row per key is what both texts ask for; `argMin` keeps the row consistent without a window function over every row |

## 3. Answer-equivalence rules

Applied in TC-VAL-01 with 3 literal sets per query before any timing, and again on every load (gate G-02).

| Rule | Definition |
|---|---|
| exact | every value equal; integers exactly |
| exact_set | same multiset of rows; order not compared |
| exact_ordered | same rows in the same order; ties broken by the stated `key`, which both texts return, so the order is total |
| exact_set_keys | same set of group keys; each metric by its own rule |
| topn_by_approx_metric | item sets equal except items whose exact metric is within the metric's tolerance of the cut-off value |
| topn_ties | for a text without a tie-break: rows ranked strictly above the cut-off value are equal on both engines; rows at the cut-off value come from the same tied group, and the row count is the same. With `compare`, only the named columns are compared, and with `sample_time` (plus `sample_t0`, `sample_t1`) every row's sample timestamp must lie inside the query window: a query that returns one sample row per group (QB14) may return any row of that group (D-81) |
| sorted_prefix | for sorted row fetches without a tie-break (QB1, QB5, QB6): the sequence of sort-key values is equal; rows with equal keys may come in any order; the last tied group at the cut-off may hold different rows of that group; every returned row satisfies the predicate |
| any_n | for unsorted `head` (QB2-QB4, QB7, QB12, QB13): the row count is min(n, number of matching rows); every row exists in the load and satisfies the query's predicate (checked by `row_id`, or by `(@timestamp, body)` when `row_id` is not projected); extracted fields equal their exact value for that row; with `distinct`, the key values are distinct |
| float_abs | absolute difference <= the stated tolerance (QA10: 0.01, for values rounded to 2 decimals) |
| float | relative difference <= 1e-9 (summation order); the pilot's `avg` values were equal within it (A2) |
| percentile | each engine's value is compared with the exact reference of the same group: relative difference <= 10% for groups with n >= 1,000; groups with n < 1,000 are not compared (their `n` still is, exactly) |
| distinct | each engine's value is compared with the exact reference: relative difference <= 2% |

**Default functions and the exact reference (D-25).** Each engine uses its default documented function: ClickHouse
`quantile` and `uniq`, OS-OPT `percentile` and `distinct_count`. Both are approximate. The answer checker does not
compare the two approximations with each other; it compares each with an exact reference computed once per load on
ClickHouse from the same data: the ClickHouse text with `quantile(` replaced by `quantileExact(` and `uniq(` by
`uniqExact(`. Exact variants are never timed. The tolerances come from the pilot (tier S, `percentile` vs exact
quantiles; `distinct_count` vs `uniqExact`): worst relative errors for groups with n >= 1,000 were 0.8% (p50), 1.6%
(p95) and 4.9% (p99), up to 78% for small groups, and 1.07% for 1.5M distinct traces. 10% covers the observed p99 error
with a margin for different quantile definitions (interpolating vs nearest rank); 2% covers the observed distinct error.
A query whose answers fail the rule after one translation fix is excluded from scoring, kept in the report with the
reason, and counted in TC-CAP-01.

**Text-search equivalence.** Planted terms and phrases are `[a-z0-9]+` tokens that do not occur in the seed
vocabulary, delimited by spaces or punctuation that the OpenSearch standard analyzer and ClickHouse token functions both
split on. OS-OPT `match`/`match_phrase` lowercase the text, so ClickHouse matches lowercased needles against `lower(Body)`,
the expression of its text index (`hasToken`, `hasPhrase`, `LIKE`; D-88). Before D-88 the texts used `hasTokenCaseInsensitive`,
`positionCaseInsensitive` and `ILIKE` on `Body`, which no index answers; the new texts return the same answers for every
pool value and window offset on tier S. TC-VAL-01 checks every term, phrase and fragment in the pools, and G-19 checks
before timed units that the text index answers them.

## 4. Mixes for concurrency tests

| Mix | Queries (weight %) | SLO | Test |
|---|---|---|---|
| M-SRE | S1 15, S2 10, S3 10, S5 15, S6 10, S9 15, S10 10, S11 5, S12 10 | p99 <= 1 s, errors < 0.1% | TC-CON-01, TC-MIX-01 |
| M-APM | A1 15, A2 15, A3 20, A4 10, A6 10, A8 10, A9 10, A12 10 | p99 <= 2 s | TC-CON-02 |
| M-MIX | 60% M-SRE, 30% M-APM, 10% L4 + L12 | p99 <= 2 s | TC-CON-03 |
| M-Q | 70% QA1-QA12 (equal), 30% QB1-QB15 without QB5 (equal) | p99 <= 2 s | TC-CON-04 |

Dashboards for TC-DSH-01 (all panels of a dashboard are sent at once on each refresh):

| Dashboard | Panels | Target |
|---|---|---|
| D-OPS | QA1, QA3, QA6, QA7, QA10, QA12, S1, S2 | dashboard p99 <= 2 s |
| D-APM | A1, A2, A6, A8, A12 | dashboard p99 <= 2 s |

Alert templates for TC-ALR-01: QA1, QA2, QA10, QA12 (window only) and S1, S9, A6 (one rule per service). QA11 is
unsupported on OS-OPT as written and is listed in TC-CAP-01 instead (D-47).

Arrivals are open-loop Poisson with a seeded generator; each request draws its query by weight and its literals by
the rotation rule, the same sequence on both engines. Each request moves its window with its per-query sequence number,
so a text can recur across steps but rarely within one; alert evaluations read the window ending at their own time;
serial and validation tests never repeat a text on a load (D-94). Each mix is scored at the SLO above, fixed before any run (D-95); every sweep also reads the knees at 1, 5
and 10 s from the same steps, and each step's in-flight cap is at least ceil(rate x 10 s) (D-96). The SLOs are
proposals for review; they decide only where the "max rate at SLO" is read, every step is published.

The throughput post-plan (D-71) uses the same mixes and arrival rule. TC-CON-05 sweeps M-MIX while a steady ingest writes scratch targets at 25%, 50% and 75% of the lower TC-ING-01 rate of the round; TC-HOLD-01 holds the knee of M-SRE, M-APM, M-MIX and M-Q (and of M-MIX at the 50% write level) for 20 min; TC-PEAK-01 extends the M-SRE, M-APM, M-MIX and M-Q sweeps past 150% without a latency target. Literals keep rotating by the `sweep` purpose, so the extra minutes do not repeat earlier requests. What each test sends:
[workloads-appendix.md](workloads-appendix.md#c2-throughput-post-plan-d-71).

## 5. What is not in the workload, and why

| Item | Reason |
|---|---|
| Relevance-ranked search, highlighting, pagination | not supported by OS-OPT |
| DSL queries | not supported by OS-OPT (PPL and SQL only) |
| ClickBench queries | web-analytics workload on its own dataset; all data here is generated (D-13) |
| Metrics (OTel metrics) | not in personas' first-line workflows; optional later |
| Queries or tables using non-GA ClickHouse features (e.g. the Experimental `support_phrase_search` option of the text index) | results must describe supported configurations (G-11); the tables and query settings use only `Production`-tier settings (pilot E7; the text index is generally available since 26.2 and needs no setting, D-88) |
| Exact percentile and distinct functions as timed queries | no exact variant was found on OS-OPT (pilot E4); timing exact functions on one side only would compare different work |
| PPL `lookup`, `timechart`, SQL `MINUS`, `FILTER (WHERE ...)` | fail on OS-OPT as tested (pilot E4); listed in TC-CAP-01 |

<!-- BEGIN GENERATED APPENDIX -->
<!-- Generated by tools/workloads_appendix.py; do not edit. Check: python3 tools/workloads_appendix.py --check -->

## Appendix A. Data: schemas, one canonical row, preview, literal pools

Generated by `tools/workloads_appendix.py` from `schemas/`, `queries/catalog/params.yaml`,
`samples/M.pools.json` and `samples/appendix/rows-XS.json` (tier XS, seed 42, files checked against
`samples/xs/manifest.json`). Do not edit by hand: run the tool. The exact query texts and what each test
sends are in [workloads-appendix.md](workloads-appendix.md) (Appendices B and C), kept in their own file
because they are longer than the rest of this document.

### A.1 Schemas

One logical row, three physical layouts. The canonical Parquet column (generator output) is the source of
every value; the OS-OPT documents and the ClickHouse rows are built from it without transformation other
than names and the timestamp text form (section 4 of [data-generation.md](data-generation.md)).

#### Logs: `obench-logs-index.json` (OS-OPT) and `otel_logs.sql` (ClickHouse)

| Parquet column | Parquet type | OS-OPT field type | ClickHouse column | Meaning |
|---|---|---|---|---|
| `row_id` | `uint64` | `long` | `RowId UInt64` | global row position per signal; rows are in timestamp order (identity checks, tie-breaks) |
| `timestamp` | `timestamp[ns, tz=UTC]` | `date_nanos` | `Timestamp DateTime64(9, 'UTC')` | event time (log) or span start, UTC, inside the fixed 7-day window ending 2026-01-08T00:00:00Z |
| `observed_timestamp` | `timestamp[ns, tz=UTC]` | `date_nanos` | `ObservedTimestamp DateTime64(9, 'UTC')` | collector observation time of the log record |
| `trace_id` | `string` | `keyword` | `TraceId String` | keyed-hash trace id; empty for logs without trace context |
| `span_id` | `string` | `keyword` | `SpanId String` | keyed-hash span id |
| `trace_flags` | `uint8` | `integer` | `TraceFlags UInt8` | W3C trace flags |
| `severity_text` | `string` | `keyword (low_cardinality: true)` | `SeverityText LowCardinality(String)` | severity text as the service writes it |
| `severity_number` | `uint8` | `integer` | `SeverityNumber UInt8` | OTel severity number: WARN 13-16, ERROR 17-20, 0 unset |
| `service_name` | `string` | `keyword (low_cardinality: true)` | `ServiceName LowCardinality(String)` | service.name resource attribute (promoted) |
| `service_version` | `string` | `keyword (low_cardinality: true)` | `ServiceVersion LowCardinality(String)` | service.version (promoted; includes the bad-release version) |
| `host_name` | `string` | `keyword (low_cardinality: true)` | `HostName LowCardinality(String)` | host.name (promoted) |
| `k8s_namespace_name` | `string` | `keyword (low_cardinality: true)` | `K8sNamespaceName LowCardinality(String)` | k8s.namespace.name (promoted) |
| `k8s_pod_name` | `string` | `keyword` | `K8sPodName LowCardinality(String)` | k8s.pod.name (promoted; pods churn) |
| `session_id` | `string` | `keyword` | `SessionId String` | session id (4 traces per session) |
| `user_id` | `string` | `keyword` | `UserId String` | user id (log-uniform draw from the tier's user population) |
| `cluster_region` | `string` | `keyword (low_cardinality: true)` | `ClusterRegion LowCardinality(String)` | cluster region (suite Q attribute) |
| `logtype` | `string` | `keyword (low_cardinality: true)` | `LogType LowCardinality(String)` | log type (suite Q attribute) |
| `http_status` | `string` | `keyword (low_cardinality: true)` | `HttpStatus LowCardinality(String)` | HTTP status of access-log lines (suite Q attribute) |
| `body` | `string` | `text` | `Body String` | log body: access line, two JSON styles or plain text, with planted terms |
| `scope_name` | `string` | `keyword` | `ScopeName String` | instrumentation scope name |
| `scope_version` | `string` | `keyword` | `ScopeVersion LowCardinality(String)` | instrumentation scope version |
| `resource_attributes` | `map<string, string ('resource_attributes')>` | `flat_object` | `ResourceAttributes Map(LowCardinality(String), String)` | all resource attributes |
| `log_attributes` | `map<string, string ('log_attributes')>` | `flat_object` | `LogAttributes Map(LowCardinality(String), String)` | all log record attributes |

- OS-OPT index settings: `index.sort.field` = `["service_name", "timestamp"]`; `index.sort.order` = `["asc", "desc"]`; `index.parquet.bloom_filter_enabled.field` = `["trace_id"]`; `index.parquet.bloom_filter_enabled.value` = `[true]`. At creation the loader adds `index.number_of_shards` = the number of data nodes and `index.number_of_replicas` = the topology's replica count (0 in the headline topology); `dynamic` is `strict`.
- ClickHouse: `ENGINE = MergeTree`, `PARTITION BY toDate(Timestamp)`, `ORDER BY (ServiceName, toDateTime(Timestamp), Timestamp)`, `SETTINGS index_granularity = 8192`; skip indexes: `idx_trace_id TraceId TYPE text(tokenizer = 'array')`; `idx_res_attr_key mapKeys(ResourceAttributes) TYPE text(tokenizer = 'array')`; `idx_res_attr_value mapValues(ResourceAttributes) TYPE text(tokenizer = 'array')`; `idx_log_attr_key mapKeys(LogAttributes) TYPE text(tokenizer = 'array')`; `idx_log_attr_value mapValues(LogAttributes) TYPE text(tokenizer = 'array')`; `idx_lower_body lower(Body) TYPE text(tokenizer = 'splitByNonAlpha')`. Created as `<db>.otel_logs_local` on every node plus a `Distributed` table over it, sharded by `cityHash64(TraceId)`.

#### Spans: `obench-spans-index.json` (OS-OPT) and `otel_spans.sql` (ClickHouse)

| Parquet column | Parquet type | OS-OPT field type | ClickHouse column | Meaning |
|---|---|---|---|---|
| `row_id` | `uint64` | `long` | `RowId UInt64` | global row position per signal; rows are in timestamp order (identity checks, tie-breaks) |
| `timestamp` | `timestamp[ns, tz=UTC]` | `date_nanos` | `Timestamp DateTime64(9, 'UTC')` | event time (log) or span start, UTC, inside the fixed 7-day window ending 2026-01-08T00:00:00Z |
| `trace_id` | `string` | `keyword` | `TraceId String` | keyed-hash trace id; empty for logs without trace context |
| `span_id` | `string` | `keyword` | `SpanId String` | keyed-hash span id |
| `parent_span_id` | `string` | `keyword` | `ParentSpanId String` | parent span id; empty for the root span |
| `trace_state` | `string` | `keyword` | `TraceState String` | W3C trace state as captured |
| `span_name` | `string` | `keyword` | `SpanName LowCardinality(String)` | span name |
| `span_kind` | `string` | `keyword (low_cardinality: true)` | `SpanKind LowCardinality(String)` | Server, Client, Internal, Producer or Consumer |
| `service_name` | `string` | `keyword (low_cardinality: true)` | `ServiceName LowCardinality(String)` | service.name resource attribute (promoted) |
| `service_version` | `string` | `keyword (low_cardinality: true)` | `ServiceVersion LowCardinality(String)` | service.version (promoted; includes the bad-release version) |
| `host_name` | `string` | `keyword (low_cardinality: true)` | `HostName LowCardinality(String)` | host.name (promoted) |
| `k8s_pod_name` | `string` | `keyword` | `K8sPodName LowCardinality(String)` | k8s.pod.name (promoted; pods churn) |
| `session_id` | `string` | `keyword` | `SessionId String` | session id (4 traces per session) |
| `user_id` | `string` | `keyword` | `UserId String` | user id (log-uniform draw from the tier's user population) |
| `duration_ns` | `int64` | `long` | `Duration Int64` | span duration in nanoseconds |
| `status_code` | `string` | `keyword (low_cardinality: true)` | `StatusCode LowCardinality(String)` | Ok, Error or Unset |
| `status_message` | `string` | `keyword` | `StatusMessage String` | span status message |
| `http_route` | `string` | `keyword` | `HttpRoute LowCardinality(Nullable(String))` | http.route of the span; null when the span has no route |
| `http_status_code` | `int32` | `integer` | `HttpStatusCode Nullable(Int32)` | HTTP response status code; null when not an HTTP span |
| `scope_name` | `string` | `keyword` | `ScopeName String` | instrumentation scope name |
| `scope_version` | `string` | `keyword` | `ScopeVersion String` | instrumentation scope version |
| `resource_attributes` | `map<string, string ('resource_attributes')>` | `flat_object` | `ResourceAttributes Map(LowCardinality(String), String)` | all resource attributes |
| `span_attributes` | `map<string, string ('span_attributes')>` | `flat_object` | `SpanAttributes Map(LowCardinality(String), String)` | all span attributes |
| `events` | `list<element: struct<time: timestamp[ns, tz=UTC], name: s...` | `nested {time date_nanos, name keyword, attributes flat_object}` | `Events Array(Tuple(time DateTime64(9, 'UTC'), name String, attributes Map(String, String)))` | span events (time, name, attributes) |

- OS-OPT index settings: `index.sort.field` = `["service_name", "timestamp"]`; `index.sort.order` = `["asc", "desc"]`; `index.parquet.bloom_filter_enabled.field` = `["trace_id"]`; `index.parquet.bloom_filter_enabled.value` = `[true]`. At creation the loader adds `index.number_of_shards` = the number of data nodes and `index.number_of_replicas` = the topology's replica count (0 in the headline topology); `dynamic` is `strict`.
- ClickHouse: `ENGINE = MergeTree`, `PARTITION BY toDate(Timestamp)`, `ORDER BY (ServiceName, SpanName, toDateTime(Timestamp))`, `SETTINGS index_granularity = 8192`; skip indexes: `idx_trace_id TraceId TYPE bloom_filter(0.001) GRANULARITY 1`; `idx_res_attr_key mapKeys(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1`; `idx_res_attr_value mapValues(ResourceAttributes) TYPE bloom_filter(0.01) GRANULARITY 1`; `idx_span_attr_key mapKeys(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1`; `idx_span_attr_value mapValues(SpanAttributes) TYPE bloom_filter(0.01) GRANULARITY 1`; `idx_duration Duration TYPE minmax GRANULARITY 1`. Created as `<db>.otel_spans_local` on every node plus a `Distributed` table over it, sharded by `cityHash64(TraceId)`.

#### Suite Q logs: `obench-qlogs-index.json` (OS-OPT only)

The same log rows a second time, with the field names of the suite Q query set's own mapping. ClickHouse serves suite Q from `otel_logs`. Settings: `index.number_of_shards` = `3`; `index.number_of_replicas` = `0`; no index sort.

| Field | Type | Parquet column |
|---|---|---|
| `@timestamp` | `date` | `timestamp` |
| `severityText` | `keyword` | `severity_text` |
| `severityNumber` | `integer` | `severity_number` |
| `body` | `text` | `body` |
| `resource.attributes.service.name` | `keyword` | `service_name` |
| `resource.attributes.k8s.namespace.name` | `keyword` | `k8s_namespace_name` |
| `resource.attributes.k8s.pod.name` | `keyword` | `k8s_pod_name` |
| `attributes.cluster.region` | `keyword` | `cluster_region` |
| `attributes.logtype` | `keyword` | `logtype` |
| `attributes.http_status` | `keyword` | `http_status` |
| `row_id` | `long` | `row_id` |

### A.2 One canonical row per dataset

From `logs/part-000000.parquet` (sha256 `1a8df920abc35809`) and `spans/part-000000.parquet` (sha256 `cf18204530834c41`) of tier XS, seed 42, generator obgen 0.3.0. The OS-OPT lines are the bulk lines the loader sends for that row (document built by the loader's own document function); the ClickHouse row is the Parquet row that `INSERT ... FORMAT Parquet` reads, shown as JSON keyed by ClickHouse column. Strings longer than 400 characters would be cut and marked; none is in these rows.

<details>
<summary><b>logs</b>: canonical row (OS-OPT bulk lines, ClickHouse row)</summary>

Row `row_id = 0`.

OS-OPT `obench-logs-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-logs-r1"}}
{"row_id":0,"timestamp":"2026-01-01T00:00:02.792000000Z","observed_timestamp":"2026-01-01T00:00:02.792000000Z","trace_id":"0ddf2a58ad3b18c758e49ee226707a4f","span_id":"087836c1a1bc5ee8","trace_flags":0,"severity_text":"","severity_number":0,"service_name":"frontend-proxy","service_version":"3.1.0","host_name":"node-000","k8s_namespace_name":"shop-edge","k8s_pod_name":"frontend-proxy-z47t45pfhv-e07kg","session_id":"a3a4fe3eab36026d","user_id":"u172","cluster_region":"ap-southeast-2","logtype":"access","http_status":"200","body":"logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13","scope_name":"","scope_version":"","resource_attributes":{"cloud.region":"ap-southeast-2","deployment.environment.name":"bench","host.arch":"arm64","host.name":"node-000","k8s.cluster.name":"shop-ap-southeast-2","k8s.deployment.name":"frontend-proxy","k8s.namespace.name":"shop-edge","k8s.node.name":"node-000","k8s.pod.name":"frontend-proxy-z47t45pfhv-e07kg","os.description":"Linux","os.type":"linux","service.criticality":"critical","service.instance.id":"frontend-proxy-z47t45pfhv-e07kg","service.name":"frontend-proxy","service.namespace":"opentelemetry-demo","service.version":"3.1.0","telemetry.sdk.language":"cpp","telemetry.sdk.name":"envoy","telemetry.sdk.version":"b579d07d3ad7ee11d32b105e91a5a39ad24718d7/1.39.1/Clean/RELEASE/BoringSSL"},"log_attributes":{"destination.address":"192.0.2.22","event.name":"proxy.access","server.address":"192.0.2.24:8080","source.address":"192.0.2.23","upstream.cluster":"frontend","upstream.host":"192.0.2.22:8080","user_agent.original":"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/149.0.0.0 Safari/537.36","url.full":"http://frontend-proxy:8080/_next/static/chunks/3e712z4qjmeoq.js","url.path":"/_next/static/chunks/3e712z4qjmeoq.js","url.query":"-","url.template":"-"}}
```

Pre-built path (`POST /obench-logs-r1/_bulk`): the action line is `{"index":{}}`, the source line is the same.

OS-OPT `obench-qlogs-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-qlogs-r1"}}
{"row_id":0,"@timestamp":"2026-01-01T00:00:02.792Z","severityText":"","severityNumber":0,"body":"logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13","resource.attributes.service.name":"frontend-proxy","resource.attributes.k8s.namespace.name":"shop-edge","resource.attributes.k8s.pod.name":"frontend-proxy-z47t45pfhv-e07kg","attributes.cluster.region":"ap-southeast-2","attributes.logtype":"access","attributes.http_status":"200"}
```

Pre-built path (`POST /obench-qlogs-r1/_bulk`): the action line is `{"index":{}}`, the source line is the same.

ClickHouse `obench_r1.otel_logs` (the INSERT reads this row from the Parquet file):

```json
{
 "RowId": 0,
 "Timestamp": "2026-01-01T00:00:02.792000000Z",
 "ObservedTimestamp": "2026-01-01T00:00:02.792000000Z",
 "TraceId": "0ddf2a58ad3b18c758e49ee226707a4f",
 "SpanId": "087836c1a1bc5ee8",
 "TraceFlags": 0,
 "SeverityText": "",
 "SeverityNumber": 0,
 "ServiceName": "frontend-proxy",
 "ServiceVersion": "3.1.0",
 "HostName": "node-000",
 "K8sNamespaceName": "shop-edge",
 "K8sPodName": "frontend-proxy-z47t45pfhv-e07kg",
 "SessionId": "a3a4fe3eab36026d",
 "UserId": "u172",
 "Body": "logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13",
 "ScopeName": "",
 "ScopeVersion": "",
 "ResourceAttributes": {
  "cloud.region": "ap-southeast-2",
  "deployment.environment.name": "bench",
  "host.arch": "arm64",
  "host.name": "node-000",
  "k8s.cluster.name": "shop-ap-southeast-2",
  "k8s.deployment.name": "frontend-proxy",
  "k8s.namespace.name": "shop-edge",
  "k8s.node.name": "node-000",
  "k8s.pod.name": "frontend-proxy-z47t45pfhv-e07kg",
  "os.description": "Linux",
  "os.type": "linux",
  "service.criticality": "critical",
  "service.instance.id": "frontend-proxy-z47t45pfhv-e07kg",
  "service.name": "frontend-proxy",
  "service.namespace": "opentelemetry-demo",
  "service.version": "3.1.0",
  "telemetry.sdk.language": "cpp",
  "telemetry.sdk.name": "envoy",
  "telemetry.sdk.version": "b579d07d3ad7ee11d32b105e91a5a39ad24718d7/1.39.1/Clean/RELEASE/BoringSSL"
 },
 "LogAttributes": {
  "destination.address": "192.0.2.22",
  "event.name": "proxy.access",
  "server.address": "192.0.2.24:8080",
  "source.address": "192.0.2.23",
  "upstream.cluster": "frontend",
  "upstream.host": "192.0.2.22:8080",
  "user_agent.original": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/149.0.0.0 Safari/537.36",
  "url.full": "http://frontend-proxy:8080/_next/static/chunks/3e712z4qjmeoq.js",
  "url.path": "/_next/static/chunks/3e712z4qjmeoq.js",
  "url.query": "-",
  "url.template": "-"
 },
 "ClusterRegion": "ap-southeast-2",
 "LogType": "access",
 "HttpStatus": "200"
}
```

</details>

<details>
<summary><b>spans</b>: canonical row (OS-OPT bulk lines, ClickHouse row)</summary>

Row `row_id = 101`.

OS-OPT `obench-spans-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-spans-r1"}}
{"row_id":101,"timestamp":"2026-01-01T00:24:11.125552814Z","trace_id":"aeee7704c8da1dc7f3ecd31e82218421","span_id":"bf22bcb11e5d6782","parent_span_id":"dc1acb604d391ff2","trace_state":"","span_name":"POST /oteldemo.CartService/GetCart","span_kind":"Server","service_name":"cart","service_version":"3.1.0","host_name":"node-006","k8s_pod_name":"cart-urfu1i16bs-h7iz2","session_id":"c572ec91742069f9","user_id":"u239","duration_ns":329200,"status_code":"Unset","status_message":"","scope_name":"Microsoft.AspNetCore","scope_version":"","resource_attributes":{"cloud.region":"eu-west-1","deployment.environment.name":"bench","host.arch":"arm64","host.name":"node-006","k8s.cluster.name":"shop-eu-west-1","k8s.deployment.name":"cart","k8s.namespace.name":"shop-orders","k8s.node.name":"node-006","k8s.pod.name":"cart-urfu1i16bs-h7iz2","os.description":"Linux","os.type":"linux","service.criticality":"high","service.instance.id":"cart-urfu1i16bs-h7iz2","service.name":"cart","service.namespace":"opentelemetry-demo","service.version":"3.1.0","telemetry.sdk.language":"dotnet","telemetry.sdk.name":"opentelemetry","telemetry.sdk.version":"1.18.0"},"span_attributes":{"http.request.method":"POST","server.address":"cart","server.port":"7070","user_agent.original":"grpc-node-js/1.14.4","url.scheme":"http","url.path":"/oteldemo.CartService/GetCart","network.protocol.version":"2","grpc.method":"/oteldemo.CartService/GetCart","user.id":"","demo.cart.items.count":"0","grpc.status_code":"0","http.route":"/oteldemo.CartService/GetCart","http.response.status_code":"200"},"http_route":"/oteldemo.CartService/GetCart","http_status_code":200,"events":[{"time":"2026-01-01T00:24:11.125608914Z","name":"Fetch cart","attributes":{}}]}
```

Pre-built path (`POST /obench-spans-r1/_bulk`): the action line is `{"index":{}}`, the source line is the same.

ClickHouse `obench_r1.otel_spans` (the INSERT reads this row from the Parquet file):

```json
{
 "RowId": 101,
 "Timestamp": "2026-01-01T00:24:11.125552814Z",
 "TraceId": "aeee7704c8da1dc7f3ecd31e82218421",
 "SpanId": "bf22bcb11e5d6782",
 "ParentSpanId": "dc1acb604d391ff2",
 "TraceState": "",
 "SpanName": "POST /oteldemo.CartService/GetCart",
 "SpanKind": "Server",
 "ServiceName": "cart",
 "ServiceVersion": "3.1.0",
 "HostName": "node-006",
 "K8sPodName": "cart-urfu1i16bs-h7iz2",
 "SessionId": "c572ec91742069f9",
 "UserId": "u239",
 "Duration": 329200,
 "StatusCode": "Unset",
 "StatusMessage": "",
 "HttpRoute": "/oteldemo.CartService/GetCart",
 "HttpStatusCode": 200,
 "ScopeName": "Microsoft.AspNetCore",
 "ScopeVersion": "",
 "ResourceAttributes": {
  "cloud.region": "eu-west-1",
  "deployment.environment.name": "bench",
  "host.arch": "arm64",
  "host.name": "node-006",
  "k8s.cluster.name": "shop-eu-west-1",
  "k8s.deployment.name": "cart",
  "k8s.namespace.name": "shop-orders",
  "k8s.node.name": "node-006",
  "k8s.pod.name": "cart-urfu1i16bs-h7iz2",
  "os.description": "Linux",
  "os.type": "linux",
  "service.criticality": "high",
  "service.instance.id": "cart-urfu1i16bs-h7iz2",
  "service.name": "cart",
  "service.namespace": "opentelemetry-demo",
  "service.version": "3.1.0",
  "telemetry.sdk.language": "dotnet",
  "telemetry.sdk.name": "opentelemetry",
  "telemetry.sdk.version": "1.18.0"
 },
 "SpanAttributes": {
  "http.request.method": "POST",
  "server.address": "cart",
  "server.port": "7070",
  "user_agent.original": "grpc-node-js/1.14.4",
  "url.scheme": "http",
  "url.path": "/oteldemo.CartService/GetCart",
  "network.protocol.version": "2",
  "grpc.method": "/oteldemo.CartService/GetCart",
  "user.id": "",
  "demo.cart.items.count": "0",
  "grpc.status_code": "0",
  "http.route": "/oteldemo.CartService/GetCart",
  "http.response.status_code": "200"
 },
 "Events": [
  [
   "2026-01-01T00:24:11.125608914Z",
   "Fetch cart",
   {}
  ]
 ]
}
```

</details>

### A.3 Preview (5 rows per dataset, columns the queries use)

Logs: the first row of each body format and the first ERROR row of the XS file. Spans: the first spans of the trace of the canonical span. Columns trimmed to those the catalog filters, groups or returns; the maps and the long attributes are left out here (see A.2). Bodies are cut at 120 characters.

Logs (ClickHouse column names; the OS-OPT field of each is in A.1):

| RowId | Timestamp | ServiceName | SeverityText | SeverityNumber | K8sPodName | LogType | HttpStatus | TraceId | Body |
|---|---|---|---|---|---|---|---|---|---|
| 0 | 2026-01-01T00:00:02.792000000Z | frontend-proxy |  | 0 | frontend-proxy-z47t45pfhv-e07kg | access | 200 | 0ddf2a58ad3b18c758e49ee226707a4f | logtype=ws:access http_status=200 method=GET uri="/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d" byt... |
| 3 | 2026-01-01T00:01:07.737000000Z | quote | INFO | 9 | quote-6yfeafrb4i-afl70 | app |  |  | Calculated quote |
| 17 | 2026-01-01T00:05:03.998000000Z | product-catalog | INFO | 9 | product-catalog-834lk0q74b-yyf4j | app |  | e377bc7a33edfd9973d4f56896f10035 | {"level":"INFO","ts":"2026-01-01T00:05:03.998Z","msg":"Found 10 products from database","trace_id":"e377bc7a33edfd9973d4... |
| 18 | 2026-01-01T00:05:03.999000000Z | recommendation | INFO | 9 | recommendation-mxmmzsszmq-i9hr1 | app |  | e377bc7a33edfd9973d4f56896f10035 | {"LOG_LEVEL":"INFO","message":"Receive ListRecommendations for product ids:['0PUK6V6EV0', 'HQTGWGPNH4', '6E92ZMYYFZ', 'L... |
| 10608 | 2026-01-01T18:04:46.903000000Z | load-generator | ERROR | 17 | load-generator-q5u4fd9dat-os5lj | app |  | 781b4c86718436c05b8d5ba93041025c | Error in add to cart task: Page.click: Timeout 60000ms exceeded. Call log:   - waiting for locator("button:has-text(\"Ad... |

Spans (ClickHouse column names; the OS-OPT field of each is in A.1):

| RowId | Timestamp | TraceId | SpanId | ParentSpanId | SpanName | SpanKind | ServiceName | Duration | StatusCode | HttpRoute | HttpStatusCode |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 93 | 2026-01-01T00:24:11.122552455Z | aeee7704c8da1dc7f3ecd31e82218421 | 32294ca4d93ed910 |  | user_view_cart | Internal | load-generator | 4765570 | Unset | null | null |
| 94 | 2026-01-01T00:24:11.123199388Z | aeee7704c8da1dc7f3ecd31e82218421 | 87f2e5125157cf62 | 32294ca4d93ed910 | GET | Client | load-generator | 4030041 | Unset | null | 200 |
| 95 | 2026-01-01T00:24:11.123337714Z | aeee7704c8da1dc7f3ecd31e82218421 | 9307a0f4fdef011d | c5528739b09ea357 | GET /api/cart | Server | frontend | 2379179 | Unset | /api/cart | 200 |
| 96 | 2026-01-01T00:24:11.123713714Z | aeee7704c8da1dc7f3ecd31e82218421 | aa6c3231ca2ebba2 | 87f2e5125157cf62 | GET | Server | frontend-proxy | 2933000 | Unset | null | 200 |
| 101 | 2026-01-01T00:24:11.125552814Z | aeee7704c8da1dc7f3ecd31e82218421 | bf22bcb11e5d6782 | dc1acb604d391ff2 | POST /oteldemo.CartService/GetCart | Server | cart | 329200 | Unset | /oteldemo.CartService/GetCart | 200 |

### A.4 Literal pools and how a literal set is chosen

`queries/catalog/params.yaml` names each parameter's pool; `obgen check` materialises the pools per dataset into `pools.json` (tier M: `samples/M.pools.json`), with separate reserved elements for first-run and cold executions. Rule (`rotation.rule`): "iteration i of query q uses pool element (h(q, round) + i) mod size for each param and window offset (i) mod len". `h(q, round)` is the first 15 hex digits of SHA-256 of `"<query id>:<parameter>|<round>"` read as an integer, so each parameter of each query starts at its own element and every round starts elsewhere. Window: offset `i mod len(offsets)` from the list below (reserved purposes count from the end of the list); `t1` = dataset end (2026-01-08T00:00:00Z) minus the offset, `t0` = `t1` minus the window length, `t0_m5` = `t0` minus 5 minutes. The same sequence is used on both engines. first-run tests (TC-SER-02) use elements reserved for them and never used on that load before (not in TC-VAL-01, not in hot iterations)

| Window | Length | Offsets of the window end before the dataset end |
|---|---|---|
| `15m` | `15m` | 0m, 15m, 30m, 45m, 60m, 75m, 90m, 105m, 120m, 135m, 150m, 165m |
| `1h` | `1h` | 0h, 1h, 2h, 3h, 4h, 5h, 6h, 7h, 8h, 9h, 10h, 11h |
| `6h` | `6h` | 0h, 6h, 12h, 18h, 24h, 30h, 36h, 42h |
| `24h` | `24h` | 0d, 1d, 2d, 3d, 4d, 5d |
| `7d` | `7d` | 0d |
| `1h-inc` | `1h` | 0m, 5m, 10m, 15m, 20m, 25m, 26h, 1580m, 1600m, 27h, 28h, 29h |

Tier M pools (`hot` = elements used by validation, warm-up, hot and sweep executions):

| Parameter | Source | hot size | First hot elements | first_run | cold | Note |
|---|---|---|---|---|---|---|
| `service` | `pools.json#services_top` | 7 | `frontend-proxy`, `load-generator`, `product-catalog` ... | 1 | 1 | services with >= 1% of records |
| `term` | `pools.json#fulltext_terms` | 24 | `gy8z67gw8`, `mq4wpkqp2`, `vt9zhm6wr` ... | 3 | 3 | planted [a-z0-9]+ tokens absent from the seed vocabulary; selectivity classes 0.01%, 0.1%, 1% |
| `phrase` | `pools.json#phrases` | 12 | `yhpngz9ny hj9trqs3g`, `nynkvxjhh v3t5tm59v`, `q3686h3kr mzm29hsvw` ... | 3 | 3 | two planted tokens separated by one space; derived params phrase_t1, phrase_t2 |
| `trace_id` | `pools.json#trace_ids_by_window_offset` | 64 | `3c1a9aac981d9ca1eb4abf42fbc3db71`, `56847831b0d1cf2062569d967065f414`, `92f1633459f2f6a93b472ebba7ae03f9` ... | 1 | 1 | D-98: trace ids with 5-50 log records and 5-200 spans inside the 24 h window ending at the execution's window offset (0d..5d) |
| `pod` | `pools.json#pods_alive` | 368 | `cart-urfu1i16bs-g47mc`, `cart-urfu1i16bs-yyf4j`, `cart-urfu1i16bs-zm9jn` ... | 1 | 1 | D-98: pods whose whole life covers the execution's window (generator pod lifetimes), busiest replicas of the top services |
| `err_service` | `pools.json#error_services` | 5 | `load-generator`, `otelcol-contrib`, `payment` ... | 1 | 1 | D-98: services with log records of severity >= ERROR inside the window (always: load-generator, otelcol-contrib; incident services in their incident's interval) |
| `err_span_service` | `pools.json#error_span_services` | 4 | `frontend-proxy`, `load-generator`, `payment` ... | 1 | 1 | D-98: services with spans of status Error inside the window |
| `route` | `pools.json#frontend_routes` | 8 | `/api/products/[productId]/index`, `/api/cart`, `/api/recommendations` ... | 1 | 1 | D-98: http.route values of frontend request (server) spans, which have non-zero durations |
| `version` | `pools.json#versions` | 2 | `3.1.0`, `3.1.0-r2` | 1 | 1 | service.version values; incident 'bad release' included |
| `frag` | `pools.json#like_fragments` | 8 | `tgqghwjt`, `v3nq5jym`, `hy9gj4qh` ... | 1 | 1 | lowercase substrings, no % or _ inside; matched case-insensitively on both engines |
| `regex` | `pools.json#regexes` | 6 | `jt2txjkhg`, `rr74np6js\|y9gxw4hp8`, `j744v[0-9]rswm6` ... | 1 | 1 | portable subset: literals, [a-z0-9] classes, .*, \|; same result in RE2 and Java |
| `slow_ns` | values in params.yaml | 1 | `25000000` | 1 | 1 | D-98: thresholds inside the frontend request duration distribution |

Query placeholders also include the load's names: `${os_logs}`, `${os_spans}`, `${os_qlogs}` (OS-OPT index names, `obench-logs-<load>` and so on) and the ClickHouse database of the load, sent as the `database` URL parameter. The rendered texts of Appendix B use the load name `r1`.

<!-- END GENERATED APPENDIX -->

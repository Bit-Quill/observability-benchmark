# Workloads: query set, categories, equivalence rules, mixes

Query texts: [queries/catalog/queries.yaml](../queries/catalog/queries.yaml) (the unified query set, 44 queries),
parameters [`params.yaml`](../queries/catalog/params.yaml), mixes [`mixes.yaml`](../queries/catalog/mixes.yaml). Field
names are those of the target schemas of [data-generation.md](data-generation.md) section 4 (D-131 to D-137): the
OS-OPT texts use the reference definitions' field names, the ClickHouse texts the exporter's columns and maps, and the
ClickStack texts (`queries/catalog/clickstack.yaml`) ClickStack's UI form (D-135).
Catalog entries taken from the persona suites name their probe counterpart in [queries/probe/](../queries/probe/) (21
probes, run on both engines on tier S in the pilot, [pilot report](pilot/pilot-report.md) E4). What exactly runs is
generated from these files by `tools/workloads_appendix.py`: the data in
[Appendix A](#appendix-a-data-schemas-one-canonical-row-preview-literal-pools) below, every query text (template and
rendered) with a short answer preview and every test's requests in [workloads-appendix.md](workloads-appendix.md).

## 1. Categories (D-104)

The query set merges four sources: the persona suites S (SRE, logs), A (developer / APM, spans) and L (analyst, long
ranges), the OTel logs query set v1.2 (QA dashboards and alerting, QB search and investigation) and the engine test
queries T1. Where several source queries ask for the same work, one query runs and lists the others under `covers`;
five source queries that no query covers are left out (section 5). Queries are numbered Q1 to Q43 from simplest to most
complex; Q44, a level 6 query, was added after the numbering (D-127). Each query carries two categories:

- **Level** (one per query): its complexity class. Levels partition the queries, so per-level scores add up to the
  query set.
- **Use cases** (one or more per query): who would run it. A query counts in every use case it serves, so use-case
  scores overlap and do not add up.

| Level | Name | Queries |
|---|---|---|
| 1 | Filter, then count or fetch rows | Q1, Q2, Q3, Q4, Q5, Q6 |
| 2 | Group-by count | Q7, Q8, Q9 |
| 3 | Time buckets | Q10, Q11, Q12 |
| 4 | Several aggregations or eval | Q13, Q14, Q15, Q16, Q17 |
| 5 | Percentile or distinct count | Q18, Q19, Q20, Q21, Q22, Q23, Q24 |
| 6 | Text search (match, match_phrase, LIKE, regex) | Q25, Q26, Q27, Q28, Q29, Q30, Q31, Q32, Q44 |
| 7 | Parsing (rex, parse, spath, patterns) | Q33, Q34, Q35, Q36, Q37, Q38 |
| 8 | dedup or eventstats | Q39, Q40, Q41 |
| 9 | Join | Q42, Q43 |

| Use case | Who | Queries |
|---|---|---|
| sre | SRE / on-call | Q2, Q4, Q7, Q10, Q11, Q22, Q26, Q28, Q29, Q37, Q44 |
| apm | Developer / APM | Q1, Q4, Q5, Q7, Q9, Q11, Q13, Q14, Q16, Q19, Q20, Q21, Q38, Q41, Q42, Q43 |
| search | Search / investigation | Q2, Q3, Q6, Q26, Q27, Q28, Q30, Q32, Q33, Q34, Q35, Q36, Q39, Q40, Q44 |
| dash | Dashboard / alerting | Q7, Q8, Q11, Q12, Q13, Q15, Q17, Q18, Q22, Q25, Q26, Q44 |
| analyst | Analyst / capacity | Q8, Q12, Q15, Q16, Q17, Q19, Q23, Q24, Q30, Q31 |

Latency targets of the mixes (section 4): interactive SRE work p99 <= 1 s (M-SRE); every other mix p99 <= 2 s.

The OpenSearch observability playground example
`| where severityNumber >= 17 | stats count() as errors by resource.attributes.service.name | sort - errors`
is query Q7 (source S1); in the catalog it reads `| where severity_number >= 17 | stats count() as errors by service_name | sort - errors, service_name`.

## 2. Query catalog (44 queries)

Selectivity classes: **point** (< 1k rows match), **low** (< 0.1% of the window), **medium** (0.1-5%), **high** (> 5% or full window).
Windows end at the fixed dataset end `2026-01-08T00:00:00Z` minus a rotated offset (`params.yaml`). Data: `logs`
(obench-logs / otel_logs), `spans` (obench-spans / otel_spans on the exporter schema, otel_traces on ClickStack),
`logs+spans` (a join). Rows marked `qlogs` below read the logs index too since D-140; the column keeps the source
layout they were written for. Source: the source query the text comes from, with the
source queries it covers in brackets. "Text changed": the unified set changed the source text (the catalog entry's
`source_notes` say how; section 2.3).

| ID | Level | Use cases | Source | Title | Window | Data | Rule | Mixes | Notes |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | 1 | Developer / APM | T1-06 | Checkout spans in the last 10 minutes | 10m | spans | exact |  | text changed |
| Q2 | 1 | SRE / on-call, Search / investigation | S5 (+ S10, T1-12, QB1) | Tail: newest 100 WARN+ logs of one service, last 15 minutes | 15m | logs | sorted_prefix | SRE, MIX, Q | text changed |
| Q3 | 1 | Search / investigation | QB2 (+ QB4) | Any 10 logs in the window | 15m | qlogs | any_n | Q |  |
| Q4 | 1 | SRE / on-call, Developer / APM | S6 (+ T1-09, A3) | All logs of one trace | 24h | logs | sorted_prefix | SRE, APM, MIX | text changed |
| Q5 | 1 | Developer / APM | A4 (+ T1-07) | Slowest 100 requests of an endpoint, last 24 hours | 24h | spans | sorted_prefix | APM, MIX | text changed |
| Q6 | 1 | Search / investigation | T1-19 | Newest 1,000 logs, all fields | 7d | logs | sorted_prefix |  | text changed |
| Q7 | 2 | SRE / on-call, Dashboard / alerting, Developer / APM | S1 (+ S9, QA3, A8, A11) | Errors by service, last hour | 1h | logs | exact_ordered | SRE, APM, MIX, Q, D-OPS, D-APM, alerts |  |
| Q8 | 2 | Analyst / capacity, Dashboard / alerting | L9 (+ QA4, QA5) | Top 20 pods by error log count over 7 days | 7d | logs | exact_ordered | Q |  |
| Q9 | 2 | Developer / APM | T1-05 | Biggest traces | 7d | spans | exact_ordered |  | text changed |
| Q10 | 3 | SRE / on-call | S11 (+ T1-11) | Log rate per pod of one service, 5-minute buckets, last hour | 1h | logs | exact_set | SRE, MIX |  |
| Q11 | 3 | SRE / on-call, Dashboard / alerting, Developer / APM | S2 (+ QA6, A9) | Error timeline of one service, 1-minute buckets over 6 hours | 6h | logs | exact_ordered | SRE, APM, MIX, Q, D-OPS |  |
| Q12 | 3 | Analyst / capacity, Dashboard / alerting | L1 (+ T1-10, QA7) | Log volume by service, 6-hour buckets over 7 days | 7d | logs | exact_set | Q, D-OPS |  |
| Q13 | 4 | Developer / APM, Dashboard / alerting | T1-02 | Apdex per service, last hour | 1h | spans | exact_ordered |  |  |
| Q14 | 4 | Developer / APM | A6 | Error rate by service.version for one service, last 24 hours | 24h | spans | exact_set_keys | APM, MIX, D-APM, alerts |  |
| Q15 | 4 | Analyst / capacity, Dashboard / alerting | L4 (+ QA12) | Severity class per service per day over 7 days | 7d | logs | exact_set | MIX, Q, D-OPS, alerts |  |
| Q16 | 4 | Analyst / capacity, Developer / APM | L8 (+ T1-01) | Daily request count and mean duration by service over 7 days | 7d | spans | exact_set_keys |  |  |
| Q17 | 4 | Analyst / capacity, Dashboard / alerting | L12 (+ QA1, QA10) | Total and error log count over 7 days | 7d | logs | exact | MIX, Q, D-OPS, alerts |  |
| Q18 | 5 | Dashboard / alerting | QA8 | Distinct pods in the window | 15m | qlogs | distinct | Q |  |
| Q19 | 5 | Developer / APM, Analyst / capacity | A1 (+ A10, L2) | p50/p95/p99 duration by service and span name, last hour | 1h | spans | exact_set_keys | APM, MIX, D-APM |  |
| Q20 | 5 | Developer / APM | A12 (+ T1-04) | Distinct traces per service, last hour | 1h | spans | exact_set_keys | APM, MIX, D-APM |  |
| Q21 | 5 | Developer / APM | A2 (+ T1-08) | RED per service (server spans), 15-minute buckets over 6 hours | 6h | spans | exact_set_keys | APM, MIX, D-APM |  |
| Q22 | 5 | SRE / on-call, Dashboard / alerting | S8 (+ QA9) | Distinct pods with errors per service, last 24 hours | 24h | logs | distinct | Q |  |
| Q23 | 5 | Analyst / capacity | L3 (+ L11) | Daily distinct sessions over 7 days | 7d | spans | exact_set_keys |  |  |
| Q24 | 5 | Analyst / capacity | L10 | Hourly p99 of one endpoint over 7 days | 7d | spans | exact_set_keys |  |  |
| Q25 | 6 | Dashboard / alerting | QA11 | Error rate per namespace (phrase inside eval) | 15m | qlogs | exact_set_keys | Q, alerts | not timed: unsupported on OS-OPT; text changed |
| Q26 | 6 | SRE / on-call, Search / investigation, Dashboard / alerting | S3 (+ QA2) | Count of a full-text term, last hour | 1h | logs | exact | SRE, MIX, Q, alerts |  |
| Q27 | 6 | Search / investigation | T1-15 | Newest 100 logs with a common token | 10h | logs | sorted_prefix |  | text changed |
| Q28 | 6 | SRE / on-call, Search / investigation | S4 (+ T1-13, QB3) | Newest 100 logs matching a phrase, last 24 hours | 24h | logs | sorted_prefix | Q | text changed |
| Q29 | 6 | SRE / on-call | S12 | Full-text term in one service, 5-minute buckets over 24 hours | 24h | logs | exact_ordered | SRE, MIX |  |
| Q30 | 6 | Analyst / capacity, Search / investigation | L6 (+ QB15) | Wildcard (LIKE) match on body, count by service, last 24 hours | 24h | logs | exact_ordered | Q |  |
| Q31 | 6 | Analyst / capacity | L7 | Regular expression on body, count, last 24 hours | 24h | logs | exact |  |  |
| Q32 | 6 | Search / investigation | T1-16 | Newest 100 logs with an ILIKE substring | 7d | logs | sorted_prefix |  | text changed |
| Q44 | 6 | SRE / on-call, Search / investigation, Dashboard / alerting | T1-14 | Count of logs containing every one of several terms, in any order, last hour | 1h | logs | exact |  | added (D-127) |
| Q33 | 7 | Search / investigation | QB7 | ERROR logs with the first word extracted | 15m | qlogs | any_n | Q | text changed |
| Q34 | 7 | Search / investigation | QB8 | ERROR logs grouped by first word | 15m | qlogs | exact_set | Q |  |
| Q35 | 7 | Search / investigation | QB9 (+ QB10) | Access-log status per minute in us-east regions (rex parsing) | 15m | qlogs | exact_set | Q |  |
| Q36 | 7 | Search / investigation | QB11 | Count by LOG_LEVEL parsed from JSON bodies (spath) | 15m | qlogs | exact_set | Q | not timed: unsupported on OS-OPT |
| Q37 | 7 | SRE / on-call | T1-17 | Log patterns for a service | 7d | logs | topn_ties |  | text changed |
| Q38 | 7 | Developer / APM | T1-18 | Envoy latency (parse) | 7d | logs | exact_ordered |  | text changed |
| Q39 | 8 | Search / investigation | QB12 | One ERROR log per pod, any 10 pods | 15m | qlogs | any_n | Q | text changed |
| Q40 | 8 | Search / investigation | QB14 | Busiest pods above 1,000 logs, one sample row each | 15m | qlogs | topn_ties | Q | text changed |
| Q41 | 8 | Developer / APM | T1-03 | Slow operations (eventstats) | 7d | spans | exact_set_keys |  | text changed |
| Q42 | 9 | Developer / APM | A5 | Service dependency call counts (child to parent join), last hour | 1h | spans | exact_ordered |  |  |
| Q43 | 9 | Developer / APM | A7 | Error logs inside checkout requests, by service, one hour | 1h-inc | logs+spans | exact_set_keys |  |  |

### 2.1 Forms the probes settled

| Topic | Pilot result (E4) | Catalog form |
|---|---|---|
| `like` | PPL `like()` is case-insensitive on OS-OPT | ClickHouse matches the lowercased pattern against `lower(Body)` (`ILIKE` until D-88) (Q30, Q32); the exclusion in Q37 uses `positionCaseInsensitive`, which no index answers |
| Full-text term | `match()` (standard analyzer, lowercasing) equals ClickHouse `hasTokenCaseInsensitive` for terms delimited by characters both split on | `hasToken(lower(Body), lower(term))`, the same rows, answered by the text index (D-88) (Q26, Q27, Q29) |
| Several terms, any order | not in the pilot; `match(body, 'a b', operator='AND')` is documented to count a document that holds every analysed term, in any order and at any distance | one `hasToken(lower(Body), lower(term))` per term, joined with AND; the terms are a pool phrase in reverse order (D-127) (Q44) |
| Phrase | `match_phrase()` equals ClickHouse `positionCaseInsensitive() > 0` for single-space phrases | `hasPhrase(lower(Body), phrase)`, the same rows, the text index narrowing them (D-88) (Q28) |
| Ties at a cut-off | sorting by count then by the text value still gave different top-N sets on text keys (L5) | ASCII keyword keys sort by count, then by name (Q7, Q8, Q38); the sources that grouped by text (S7, L5, QB6, QB13) are not in the unified set; row fetches without a tie-break use `sorted_prefix` (section 3) |
| Joins | PPL `join left = a right = b ON ... [ subsearch ]` works and equalled ClickHouse on tier S (Q42, Q43); the right side is capped at `plugins.ppl.join.subsearch_maxout` (50,000 on the tested build) without an error | ClickHouse joins the shard-local right side (D-16); the right-side row count is checked per literal set (D-35, gate G-13) |
| Percentiles | `percentile`, `percentile_approx`, `p99` and SQL `PERCENTILE` return the same approximate values | `percentile` on OS-OPT, `quantile` on ClickHouse, both checked against an exact reference (section 3) |
| Distinct counts | `distinct_count` is approximate at high cardinality (-1.07% for 1.5M traces on tier S, up to 1.84% for QB10 (now covered by Q35) at full size, exact at 17,919 on XS) | `distinct_count` on OS-OPT, `uniq` on ClickHouse, both checked against an exact reference |
| Column order | PPL `stats` returns aggregates before group-by keys | both texts alias every output to the same name; the checker matches columns by name |
| Filters | `search` cannot filter `low_cardinality`/`index: false` fields; `where` works on every field | all filters use `where` |
| Attributes | `flat_object` key access works without backticks; `lookup` against an index with `flat_object` fields fails | the attributes queries group or filter on are promoted columns (`service_name`, `service_version`, `k8s_pod_name`, `http_route`, `session_id`, `user_id`) |
| Unsupported | SQL `MINUS`, SQL `COUNT(*) FILTER (WHERE ...)`, `timechart` without a field named `@timestamp` | not used; time buckets use `stats ... by span(timestamp, <interval>)` |
| Result size | every PPL and SQL response is capped at 10,000 rows with no truncation flag (`total` = `size` = 10,000) | every catalog query returns fewer than 1,000 rows on tier M by design, except Q6, whose `head 1000` returns exactly 1,000 (`max_rows`); gate G-13 treats a response at the cap as truncated |

### 2.2 Queries on the OTel v1.2 layout (9)

Source: the OTel logs PPL query set, version 1.2, with its index mapping and field cardinalities. The unified set keeps
nine of its 27 queries as their own rows (Q3 (QB2), Q18 (QA8), Q25 (QA11), Q33 (QB7), Q34 (QB8), Q35 (QB9), Q36 (QB11), Q39 (QB12), Q40 (QB14)) and covers 13 more with other rows; five are left out
(section 5). The PPL texts run as the unified set gives them: the v1.2 text with the index name and the two time
literals substituted, and `head` reduced to 10 in Q25, Q33, Q39 and Q40 (gate G-18 pins each text in `qlogs.sha256`).
Since D-140 they read the logs index of every system, with the target field names, and G-18 no longer pins their
texts. Every one of these queries
uses a 15-minute window ending at a rotated offset; the window is the only literal, so hot iterations rotate the window
offset.

| ID | Source | Title | Shape | Rule | PPL features at risk on OS-OPT |
|---|---|---|---|---|---|
| Q3 | QB2 (+ QB4) | Any 10 logs in the window | unsorted head | any_n | |
| Q18 | QA8 | Distinct pods in the window | distinct | distinct | |
| Q25 | QA11 | Error rate per namespace | phrase in `eval` | exact_set_keys | `match_phrase` inside `eval`; unsupported on OS-OPT as written (D-47) |
| Q33 | QB7 | ERROR logs with first word | `rex` + head | any_n | `rex` |
| Q34 | QB8 | ERROR logs by first word | `rex` + group | exact_set | `rex` |
| Q35 | QB9 (+ QB10) | Status per minute, us-east regions | 4 x `rex`, wildcard search | exact_set | `rex`; `search` wildcard |
| Q36 | QB11 | Count by JSON LOG_LEVEL | `spath` on every row | exact_set | `spath`; unsupported on OS-OPT as written (D-47) |
| Q39 | QB12 | One ERROR log per pod | `dedup` + head | any_n (distinct pod) | |
| Q40 | QB14 | Busiest pods, sample row | `eventstats` + dedup + top-N | topn_ties | `eventstats` |

`rex`, `spath`, `patterns`, `parse` and `eventstats` are experimental PPL commands in open-source OpenSearch 3.3-3.7;
whether OS-OPT runs each of them is checked in E10 and TC-VAL-01.

ClickHouse forms that need care:

| Form | ClickHouse text | Why |
|---|---|---|
| `match_phrase(body, '"level":"ERROR"')` | `positionCaseInsensitive()` on the literal inside `countIf` (Q25, not timed, D-47) | the generator writes this token sequence only in that literal form (invariant I-3), so phrase and substring agree; G-17 checks it on the loaded data |
| `dedup` + `head`, `eventstats` + `dedup` | `LIMIT 1 BY`; `GROUP BY` with `min((Timestamp, ...))` | one arbitrary row per key is what both texts ask for; the smallest tuple keeps the row consistent without a window function over every row |
| `patterns body` (Q37) | `replaceRegexpAll(Body, '[a-zA-Z0-9]+', '<*>')` | the default `simple_pattern` method replaces every run of letters and digits with `<*>` |
| `parse body '<regex>'` (Q38) | `extractGroups(Body, '<the same regex, groups unnamed>')` | RE2 takes the pattern without group names; the pattern is anchored at the start and ends in `[\s\S]*`, so a whole-string match and a search take the same lines; a line that does not match gives an empty method, and `where method != ''` drops it on both engines |
| `eventstats sum(...)` after `stats` (Q41) | `sum(...) OVER ()` over the grouped rows | eventstats adds the totals of every group before the filter that follows it |

### 2.3 How the texts differ from their sources

The unified set changes some source texts and notes how each query is run. The notes are in each catalog entry's
`source_notes`:

| ID | Source | Note |
|---|---|---|
| Q1 | T1-06 | Changed: mapped to the benchmark schema; endTime >= a fixed time became a 10-minute window on timestamp (the benchmark spans store start time and duration, not end time). |
| Q2 | S5 | Changed: row_id removed. |
| Q4 | S6 | Changed: row_id removed and head 100 added. |
| Q5 | A4 | Changed: row_id removed. |
| Q6 | T1-19 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q9 | T1-05 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter; trace_id added as a second sort key, because many traces share the largest span count (at tier S, 1,545 traces have 169 spans), so without it the top 20 is not one fixed answer. |
| Q12 | L1 | Covers QA7 except its timechart command, which no query in the set uses. |
| Q17 | L12 | Covers QA10 except its table command, which no query in the set uses. |
| Q25 | QA11 | Changed: head 20 in v1.2; head 10 as revised. |
| Q25 | QA11 | Not timed: OS-OPT rejects match_phrase inside eval (HTTP 400). |
| Q26 | S3 | Covers QA2 except phrase counting at high selectivity (QA2 matches about a third of records). |
| Q27 | T1-15 | Changed: mapped to the benchmark schema; the fixed 9h50m window became a rotated 10-hour window. |
| Q28 | S4 | Changed: row_id removed. |
| Q32 | T1-16 | Changed: mapped to the benchmark schema; '%redis%' , absent from the benchmark data, became the plan's LIKE fragments ( ${frag} ); a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q33 | QB7 | Changed: head 100 in v1.2; head 10 as revised. |
| Q36 | QB11 | Not timed: on OS-OPT, spath input=body doesn't make LOG_LEVEL a field (HTTP 400). |
| Q37 | T1-17 | Changed: mapped to the benchmark schema; the called with userId exclusion is dropped, because every cart log in the benchmark data contains it; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q38 | T1-18 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter; the pattern parses the key=value access lines the generator writes (logtype=ws:access ... method= uri="..." bytes= duration_ms=) instead of the Envoy access-log format of the source, which no generated line has; path is the uri up to its query string; lines the pattern does not match are dropped. |
| Q39 | QB12 | Changed: head 100 in v1.2; head 10 as revised. |
| Q40 | QB14 | Changed: head 20 in v1.2; head 10 as revised. |
| Q41 | T1-03 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q42 | A5 | Not timed: at tier M its right side exceeds the join limit, so the answer is truncated. |
| Q43 | A7 | Not timed until its right side is counted against the join limit. |

Removing the `row_id` tie-break from Q2, Q4, Q5 and Q28 leaves rows with equal sort keys in any order, so their rule is
`sorted_prefix` on the sort key (section 3) instead of `exact_ordered` on `row_id`. The engine test queries (T1) are
written for the benchmark schema and have provisional ClickHouse texts until E10 and TC-VAL-01 confirm them. Two of them
run their aggregation after a coordinator-side command (`patterns` in Q37, `parse` in Q38); if OS-OPT caps the rows it
processes there at `plugins.query.size_limit`, TC-VAL-01 reports a mismatch and the query is not scored. Q42's right
side is counted against `plugins.ppl.join.subsearch_maxout` in every answer check, as Q43's is (G-13): a join whose
right side reaches it is excluded from scoring.

Q13 (T1-02, Apdex) counts server and consumer spans per service as satisfied (at most 0.5 s) or tolerating (more than
0.5 s, at most 2 s) and sorts by the rounded score, then by service. Its answer check compares the three counts exactly
and the score within 0.0001, because ClickHouse `round` takes a float half to even; the order may differ only where the
scores differ within it (section 3). On tier S, in all 12 rotated windows, no server or consumer span lasts more than
0.5 s and at most 2 s, so `t` is 0; the score is below 1 only for `flagd` and `frontend-proxy`, whose streaming spans
last more than 2 s, and the product-catalog latency incident (INC2, slowest server span 0.44 s) does not lower it.

## 3. Answer-equivalence rules

Applied in TC-VAL-01 with 3 literal sets per query before any timing, and again on every load (gate G-02).

| Rule | Definition |
|---|---|
| exact | every value equal; integers exactly |
| exact_set | same multiset of rows; order not compared |
| exact_ordered | same rows in the same order; ties broken by the stated `key`, which both texts return, so the order is total; with `float_abs` metrics (Q13 sorts by the rounded apdex), the order may differ only where each answer is sorted by its own values and the two rows at each differing position agree within the tolerance |
| exact_set_keys | same set of group keys; each metric by its own rule |
| topn_by_approx_metric | item sets equal except items whose exact metric is within the metric's tolerance of the cut-off value |
| topn_ties | for a text without a tie-break: rows ranked strictly above the cut-off value are equal on both engines; rows at the cut-off value come from the same tied group, and the row count is the same; the OS-OPT rows run in the ClickHouse direction. With `compare`, only the named columns are compared, and with `sample_time` (plus `sample_t0`, `sample_t1`) every row's sample timestamp must lie inside the query window: a query that returns one sample row per group (Q40) may return any row of that group (D-81) |
| sorted_prefix | for sorted row fetches without a tie-break (Q2, Q4, Q5, Q6, Q27, Q28, Q32): with `columns`, only the named fields are compared (Q6, Q27 return every field, attribute maps included); the sequence of sort-key values is equal; rows with equal keys may come in any order; the last tied group at the cut-off may hold different rows of that group; every returned row satisfies the predicate; the row count is min(n, number of matching rows), and the verdict is `error` when the count query fails, as for any_n |
| any_n | for unsorted `head` (Q3, Q33, Q39): the row count is min(n, number of matching rows); every row exists in the load and satisfies the query's predicate (checked by the scalar fields the query returns, `columns`, D-138: no schema stores a row id); extracted fields equal their exact value for that row; with `distinct`, the key values are distinct |
| float_abs | absolute difference <= the stated tolerance (Q13: 0.0001, for Apdex rounded to 4 decimals; Q41: 0.0001, for rates rounded to 4 decimals); two NULLs are equal; one NULL differs |
| float | relative difference <= 1e-9 (summation order); the pilot's `avg` values were equal within it |
| percentile | each engine's value is compared with the exact reference of the same group: relative difference <= 10%, or the value lies between the exact quantiles at the edges of its rank band (levels p -/+ w, w = min(0.01, (1 - p) / 2), D-25), for groups with n >= 1,000; groups with n < 1,000 are not compared (their `n` still is, exactly); a NULL exact value passes only with NULL on both engines |
| distinct | each engine's value is compared with the exact reference: relative difference <= 2%; NULL as for percentile |

**Default functions and the exact reference (D-25).** Each engine uses its default documented function: ClickHouse
`quantile` and `uniq`, OS-OPT `percentile` and `distinct_count`. Both are approximate. The answer checker does not
compare the two approximations with each other; it compares each with an exact reference computed once per load on
ClickHouse from the same data: the ClickHouse text with `quantile(` replaced by `quantileExact(` and `uniq(` by
`uniqExact(`. Exact variants are never timed. The tolerances come from the pilot (tier S, `percentile` vs exact
quantiles; `distinct_count` vs `uniqExact`): worst relative errors for groups with n >= 1,000 were 0.8% (p50), 1.6%
(p95) and 4.9% (p99), up to 78% for small groups, and 1.07% for 1.5M distinct traces. 10% covers the observed p99 error
with a margin for different quantile definitions (interpolating vs nearest rank); 2% covers the observed distinct error. Where one step of a percentile value exceeds 10% (an integer metric with small values, or a sparse tail where neighbouring order statistics are far apart), the relative tolerance alone rejects values as close to the requested rank as the functions' accuracy allows, so the checker also runs the reference at the two band edges (`quantile(p)(` -> `quantileExact(p - w)(` and `quantileExact(p + w)(`) and accepts a value between them; the band answers are stored with the reference.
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

D-104: each source query of the earlier mixes is replaced by the query that runs or covers it, and the weights of
sources that land on one query are added (M-Q drops QB6 and QB13, which no query covers; its weights sum to 95.714 and
are normalised). Covering changes what some mixes read: M-APM now sends 40% of its requests to logs queries (Q4 covers
the span waterfall A3, Q7 and Q11 cover A8 and A9), and M-Q and the dashboards include 7-day queries (Q17 covers QA1
and QA10, Q8 covers QA4 and QA5, Q12 covers QA7, Q15 covers QA12). The targets below were set for the earlier mixes;
review them before the throughput tests run again.

| Mix | Queries (weight %) | SLO | Test |
|---|---|---|---|
| M-SRE | Q7 30, Q11 10, Q26 10, Q2 25, Q4 10, Q10 5, Q29 10 | p99 <= 1 s, errors < 0.1% | TC-CON-01, TC-MIX-01 |
| M-APM | Q19 15, Q21 15, Q4 20, Q5 10, Q14 10, Q7 10, Q11 10, Q20 10 | p99 <= 2 s | TC-CON-02 |
| M-MIX | Q7 21, Q11 9, Q26 6, Q2 15, Q4 12, Q10 3, Q29 6, Q19 4.5, Q21 4.5, Q5 3, Q14 3, Q20 3, Q15 5, Q17 5 | p99 <= 2 s | TC-CON-03 |
| M-Q | Q17 11.666, Q26 5.833, Q7 5.833, Q8 11.666, Q11 5.833, Q12 5.833, Q18 5.833, Q22 5.833, Q25 5.833, Q15 5.837, Q2 2.143, Q3 4.286, Q28 2.143, Q33 2.143, Q34 2.143, Q35 4.286, Q36 2.143, Q39 2.143, Q40 2.143, Q30 2.141 | p99 <= 2 s | TC-CON-04 |

Dashboards for TC-DSH-01 (all panels of a dashboard are sent at once on each refresh):

| Dashboard | Panels | Target |
|---|---|---|
| D-OPS | Q17, Q7, Q11, Q12, Q15 | dashboard p99 <= 2 s |
| D-APM | Q19, Q21, Q14, Q7, Q20 | dashboard p99 <= 2 s |

Alert templates for TC-ALR-01: Q17, Q26, Q15 (window only) and Q7, Q14 (one rule per service). Q25 is unsupported on OS-OPT
as written and is listed in TC-CAP-01 instead (D-47).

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
| Source queries S7, L5, QB6, QB13 (group, sort or dedup by `body`) and QB5 (a select without `head`) | left out of the unified set, and no query covers them: `body` is a high-cardinality text field whose cost depends on how it is mapped; QB5 with a `head` is Q6. QB13 stays as the TC-LIM-01 probe `LIM-DEDUPBODY` (D-104) |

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
every value; the OS-OPT documents and the rows of both ClickHouse schemas are built from it by the loaders
(`harness/obench/loaders/osdocs.py`, `harness/obench/loaders/ch_insert.py`). The tables below list every
OS-OPT field beside the ClickHouse exporter column or map key that holds the same value
(`harness/obench/report/targetmap.py`), then the ClickHouse columns no OS-OPT field corresponds to.

#### Logs: `obench-logs-index.json` (OS-OPT) and `otel_logs` (ClickHouse exporter schema)

| OS-OPT field | OS-OPT type | ClickHouse column | ClickHouse type | Note |
|---|---|---|---|---|
| `@timestamp` | `date_nanos` | `Timestamp` | `DateTime64(9)` |  |
| `body` | `text` | `Body` | `String` |  |
| `droppedAttributesCount` | `integer` | (none) |  | not loaded: the exporter stores no dropped-attribute counts |
| `flags` | `long` | `TraceFlags` | `UInt8` |  |
| `instrumentationScope.droppedAttributesCount` | `integer` | (none) |  | not loaded: no dropped-attribute counts |
| `instrumentationScope.name` | `keyword` | `ScopeName` | `String` |  |
| `instrumentationScope.schemaUrl` | `keyword` | `ScopeSchemaUrl` | `LowCardinality(String)` |  |
| `instrumentationScope.version` | `keyword` | `ScopeVersion` | `LowCardinality(String)` |  |
| `observedTime` | `date_nanos` | (none) |  | not loaded: neither ClickHouse schema has a column for the observed time |
| `severity.number` | `integer` | `SeverityNumber` | `UInt8` |  |
| `severity.text` | `keyword` | `SeverityText` | `LowCardinality(String)` |  |
| `spanId` | `keyword` | `SpanId` | `String` |  |
| `time` | `date_nanos` | (none) |  | not loaded: it would only repeat @timestamp |
| `service_name` | `keyword` | `ServiceName` | `LowCardinality(String)` | a copy of resource.attributes.service.name, the index sort key (D-145) |
| `traceId` | `keyword` | `TraceId` | `String` |  |
| `resource.attributes.browser.language` | `keyword` | `ResourceAttributes['browser.language']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.cloud.account.id` | `keyword` | `ResourceAttributes['cloud.account.id']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.cloud.availability_zone` | `keyword` | `ResourceAttributes['cloud.availability_zone']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.cloud.platform` | `keyword` | `ResourceAttributes['cloud.platform']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.cloud.provider` | `keyword` | `ResourceAttributes['cloud.provider']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.cloud.region` | `keyword` | `ResourceAttributes['cloud.region']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.container.id` | `keyword` | `ResourceAttributes['container.id']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.container.image.name` | `keyword` | `ResourceAttributes['container.image.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.container.image.tag` | `keyword` | `ResourceAttributes['container.image.tag']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.deployment.environment.name` | `keyword` | `__otel_materialized_deployment.environment.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['d...` | also in ResourceAttributes['deployment.environment.name'] |
| `resource.attributes.host.arch` | `keyword` | `ResourceAttributes['host.arch']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.host.id` | `keyword` | `ResourceAttributes['host.id']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.host.name` | `keyword` | `ResourceAttributes['host.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.host.type` | `keyword` | `ResourceAttributes['host.type']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.k8s.cluster.name` | `keyword` | `__otel_materialized_k8s.cluster.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.cluster.name'] |
| `resource.attributes.k8s.container.name` | `keyword` | `__otel_materialized_k8s.container.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.container.name'] |
| `resource.attributes.k8s.deployment.name` | `keyword` | `__otel_materialized_k8s.deployment.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.deployment.name'] |
| `resource.attributes.k8s.namespace.name` | `keyword` | `__otel_materialized_k8s.namespace.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.namespace.name'] |
| `resource.attributes.k8s.node.name` | `keyword` | `__otel_materialized_k8s.node.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.node.name'] |
| `resource.attributes.k8s.pod.name` | `keyword` | `__otel_materialized_k8s.pod.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.pod.name'] |
| `resource.attributes.k8s.pod.uid` | `keyword` | `__otel_materialized_k8s.pod.uid` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | also in ResourceAttributes['k8s.pod.uid'] |
| `resource.attributes.k8s.replicaset.name` | `keyword` | `ResourceAttributes['k8s.replicaset.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.os.description` | `keyword` | `ResourceAttributes['os.description']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.os.type` | `keyword` | `ResourceAttributes['os.type']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.args_count` | `long` | `ResourceAttributes['process.args_count']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.command` | `keyword` | `ResourceAttributes['process.command']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.command_args` | `keyword` | `ResourceAttributes['process.command_args']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.command_line` | `keyword` | `ResourceAttributes['process.command_line']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.executable.name` | `keyword` | `ResourceAttributes['process.executable.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.executable.path` | `keyword` | `ResourceAttributes['process.executable.path']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.owner` | `keyword` | `ResourceAttributes['process.owner']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.pid` | `long` | `ResourceAttributes['process.pid']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.runtime.description` | `keyword` | `ResourceAttributes['process.runtime.description']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.runtime.name` | `keyword` | `ResourceAttributes['process.runtime.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.runtime.version` | `keyword` | `ResourceAttributes['process.runtime.version']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.service.criticality` | `keyword` | `ResourceAttributes['service.criticality']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.service.instance.id` | `keyword` | `ResourceAttributes['service.instance.id']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.service.name` | `keyword` | `ServiceName` | `LowCardinality(String)` |  |
| `resource.attributes.service.namespace` | `keyword` | `ResourceAttributes['service.namespace']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.service.version` | `keyword` | `ResourceAttributes['service.version']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.auto.version` | `keyword` | `ResourceAttributes['telemetry.auto.version']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.distro.name` | `keyword` | `ResourceAttributes['telemetry.distro.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.distro.version` | `keyword` | `ResourceAttributes['telemetry.distro.version']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.sdk.language` | `keyword` | `ResourceAttributes['telemetry.sdk.language']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.sdk.name` | `keyword` | `ResourceAttributes['telemetry.sdk.name']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.telemetry.sdk.version` | `keyword` | `ResourceAttributes['telemetry.sdk.version']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.user_agent.original` | `keyword` | `ResourceAttributes['user_agent.original']` | `Map(LowCardinality(String), String)` |  |
| `resource.droppedAttributesCount` | `integer` | (none) |  | not loaded: no dropped-attribute counts |
| `resource.schemaUrl` | `keyword` | `ResourceSchemaUrl` | `LowCardinality(String)` |  |
| `attributes.@OrderResult` | `keyword` | `LogAttributes['@OrderResult']` | `Map(LowCardinality(String), String)` |  |
| `attributes.amount` | `keyword` | `LogAttributes['amount']` | `Map(LowCardinality(String), String)` |  |
| `attributes.app.order.id` | `keyword` | `LogAttributes['app.order.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.app.user.id` | `keyword` | `LogAttributes['app.user.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.cardType` | `keyword` | `LogAttributes['cardType']` | `Map(LowCardinality(String), String)` |  |
| `attributes.cents` | `long` | `LogAttributes['cents']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.file.path` | `keyword` | `LogAttributes['code.file.path']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.filepath` | `keyword` | `LogAttributes['code.filepath']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.function.name` | `keyword` | `LogAttributes['code.function.name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.line.number` | `long` | `LogAttributes['code.line.number']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.lineno` | `long` | `LogAttributes['code.lineno']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.namespace` | `keyword` | `LogAttributes['code.namespace']` | `Map(LowCardinality(String), String)` |  |
| `attributes.context.total` | `double` | `LogAttributes['context.total']` | `Map(LowCardinality(String), String)` |  |
| `attributes.currency.from` | `keyword` | `LogAttributes['currency.from']` | `Map(LowCardinality(String), String)` |  |
| `attributes.currency.to` | `keyword` | `LogAttributes['currency.to']` | `Map(LowCardinality(String), String)` |  |
| `attributes.data points` | `long` | `LogAttributes['data points']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.order.amount` | `keyword` | `LogAttributes['demo.order.amount']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.order.id` | `keyword` | `LogAttributes['demo.order.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.order.items.count` | `long` | `LogAttributes['demo.order.items.count']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.product.id` | `keyword` | `LogAttributes['demo.product.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.product.name` | `keyword` | `LogAttributes['demo.product.name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.shipping.amount` | `double` | `LogAttributes['demo.shipping.amount']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.shipping.tracking.id` | `keyword` | `LogAttributes['demo.shipping.tracking.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.destination.address` | `keyword` | `LogAttributes['destination.address']` | `Map(LowCardinality(String), String)` |  |
| `attributes.dollars` | `long` | `LogAttributes['dollars']` | `Map(LowCardinality(String), String)` |  |
| `attributes.event.name` | `keyword` | `LogAttributes['event.name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.exception.message` | `keyword` | `LogAttributes['exception.message']` | `Map(LowCardinality(String), String)` |  |
| `attributes.exception.stacktrace` | `keyword` | `LogAttributes['exception.stacktrace']` | `Map(LowCardinality(String), String)` |  |
| `attributes.exception.type` | `keyword` | `LogAttributes['exception.type']` | `Map(LowCardinality(String), String)` |  |
| `attributes.feature_flag_key` | `keyword` | `LogAttributes['feature_flag_key']` | `Map(LowCardinality(String), String)` |  |
| `attributes.feature_flag_provider_name` | `keyword` | `LogAttributes['feature_flag_provider_name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.feature_flag_variant` | `keyword` | `LogAttributes['feature_flag_variant']` | `Map(LowCardinality(String), String)` |  |
| `attributes.http.request.method` | `keyword` | `LogAttributes['http.request.method']` | `Map(LowCardinality(String), String)` |  |
| `attributes.http.response.status_code` | `long` | `LogAttributes['http.response.status_code']` | `Map(LowCardinality(String), String)` |  |
| `attributes.http_status` | `keyword` | `LogAttributes['http_status']` | `Map(LowCardinality(String), String)` |  |
| `attributes.lastFourDigits` | `keyword` | `LogAttributes['lastFourDigits']` | `Map(LowCardinality(String), String)` |  |
| `attributes.log records` | `long` | `LogAttributes['log records']` | `Map(LowCardinality(String), String)` |  |
| `attributes.log.file.path` | `keyword` | `LogAttributes['log.file.path']` | `Map(LowCardinality(String), String)` |  |
| `attributes.log.iostream` | `keyword` | `LogAttributes['log.iostream']` | `Map(LowCardinality(String), String)` |  |
| `attributes.logtype` | `keyword` | `LogAttributes['logtype']` | `Map(LowCardinality(String), String)` |  |
| `attributes.loyalty_level` | `keyword` | `LogAttributes['loyalty_level']` | `Map(LowCardinality(String), String)` |  |
| `attributes.metrics` | `long` | `LogAttributes['metrics']` | `Map(LowCardinality(String), String)` |  |
| `attributes.otelServiceName` | `keyword` | `LogAttributes['otelServiceName']` | `Map(LowCardinality(String), String)` |  |
| `attributes.otelSpanID` | `keyword` | `LogAttributes['otelSpanID']` | `Map(LowCardinality(String), String)` |  |
| `attributes.otelTraceID` | `keyword` | `LogAttributes['otelTraceID']` | `Map(LowCardinality(String), String)` |  |
| `attributes.otelTraceSampled` | `boolean` | `LogAttributes['otelTraceSampled']` | `Map(LowCardinality(String), String)` |  |
| `attributes.productId` | `keyword` | `LogAttributes['productId']` | `Map(LowCardinality(String), String)` |  |
| `attributes.products` | `long` | `LogAttributes['products']` | `Map(LowCardinality(String), String)` |  |
| `attributes.quantity` | `long` | `LogAttributes['quantity']` | `Map(LowCardinality(String), String)` |  |
| `attributes.quote_service_addr` | `keyword` | `LogAttributes['quote_service_addr']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource logs` | `long` | `LogAttributes['resource logs']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource metrics` | `long` | `LogAttributes['resource metrics']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource spans` | `long` | `LogAttributes['resource spans']` | `Map(LowCardinality(String), String)` |  |
| `attributes.scraper` | `keyword` | `LogAttributes['scraper']` | `Map(LowCardinality(String), String)` |  |
| `attributes.server.address` | `keyword` | `LogAttributes['server.address']` | `Map(LowCardinality(String), String)` |  |
| `attributes.service.name` | `keyword` | `LogAttributes['service.name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.session.id` | `keyword` | `LogAttributes['session.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.source.address` | `keyword` | `LogAttributes['source.address']` | `Map(LowCardinality(String), String)` |  |
| `attributes.spans` | `long` | `LogAttributes['spans']` | `Map(LowCardinality(String), String)` |  |
| `attributes.thread.id` | `long` | `LogAttributes['thread.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.thread.name` | `keyword` | `LogAttributes['thread.name']` | `Map(LowCardinality(String), String)` |  |
| `attributes.tracking_id` | `keyword` | `LogAttributes['tracking_id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.transaction_id` | `keyword` | `LogAttributes['transaction_id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.transactionId` | `keyword` | `LogAttributes['transactionId']` | `Map(LowCardinality(String), String)` |  |
| `attributes.upstream.cluster` | `keyword` | `LogAttributes['upstream.cluster']` | `Map(LowCardinality(String), String)` |  |
| `attributes.upstream.host` | `keyword` | `LogAttributes['upstream.host']` | `Map(LowCardinality(String), String)` |  |
| `attributes.url.full` | `keyword` | `LogAttributes['url.full']` | `Map(LowCardinality(String), String)` |  |
| `attributes.url.path` | `keyword` | `LogAttributes['url.path']` | `Map(LowCardinality(String), String)` |  |
| `attributes.url.query` | `keyword` | `LogAttributes['url.query']` | `Map(LowCardinality(String), String)` |  |
| `attributes.url.template` | `keyword` | `LogAttributes['url.template']` | `Map(LowCardinality(String), String)` |  |
| `attributes.user.id` | `keyword` | `LogAttributes['user.id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.user_agent.original` | `keyword` | `LogAttributes['user_agent.original']` | `Map(LowCardinality(String), String)` |  |
| `attributes.user_currency` | `keyword` | `LogAttributes['user_currency']` | `Map(LowCardinality(String), String)` |  |
| `attributes.user_id` | `keyword` | `LogAttributes['user_id']` | `Map(LowCardinality(String), String)` |  |
| `attributes.userId` | `keyword` | `LogAttributes['userId']` | `Map(LowCardinality(String), String)` |  |
| (none) |  | `ScopeAttributes` | `Map(LowCardinality(String), String)` | the data has none |
| (none) |  | `EventName` | `String` | the data has none |

- OS-OPT index settings: `index.number_of_shards` = `6`; `index.number_of_replicas` = `0`; `index.codec` = `"best_compression"`; `index.queries.cache.enabled` = `false`; `index.requests.cache.enable` = `false`; `index.pluggable.dataformat` = `"composite"`; `index.pluggable.dataformat.enabled` = `true`; `index.composite.primary_data_format` = `"parquet"`; `index.composite.secondary_data_formats` = `["lucene"]`; `index.sort.field` = `["service_name", "@timestamp"]`; `index.sort.order` = `["asc", "asc"]`; `dynamic` is `strict`. The body is sent as written.
- ClickHouse: the exporter's template (`schemas/clickhouse/exporter/`) and ClickStack's table (`schemas/clickhouse/clickstack/`), each created as `<db>.<table>_local` on every node plus a `Distributed` table over it, sharded by `if(TraceId = '', rand(), cityHash64(TraceId))`.

#### Spans: `obench-spans-index.json` (OS-OPT) and `otel_spans` (ClickHouse exporter schema)

| OS-OPT field | OS-OPT type | ClickHouse column | ClickHouse type | Note |
|---|---|---|---|---|
| `timestamp` | `date_nanos` | `Timestamp` | `DateTime64(9)` |  |
| `end_timestamp` | `date_nanos` | (none): ClickHouse stores the start and Duration |  |  |
| `duration_ns` | `long` | `Duration` | `UInt64` |  |
| `trace_id` | `keyword` | `TraceId` | `String` |  |
| `span_id` | `keyword` | `SpanId` | `String` |  |
| `parent_span_id` | `keyword` | `ParentSpanId` | `String` |  |
| `trace_state` | `keyword` | `TraceState` | `String` |  |
| `span_name` | `keyword` | `SpanName` | `LowCardinality(String)` |  |
| `span_kind` | `keyword` | `SpanKind` | `LowCardinality(String)` |  |
| `service_name` | `keyword` | `ServiceName` | `LowCardinality(String)` |  |
| `service_version` | `keyword` | `ResourceAttributes['service.version']` | `Map(LowCardinality(String), String)` |  |
| `session_id` | `keyword` | `SpanAttributes['obench.session_id']` | `Map(LowCardinality(String), String)` |  |
| `status_code` | `keyword` | `StatusCode` | `LowCardinality(String)` |  |
| `status_message` | `keyword` | `StatusMessage` | `String` |  |
| `http_route` | `keyword` | `SpanAttributes['http.route']` | `Map(LowCardinality(String), String)` |  |
| `scope_name` | `keyword` | `ScopeName` | `String` |  |
| `scope_version` | `keyword` | `ScopeVersion` | `String` |  |
| `resource_attributes` | `flat_object` | `ResourceAttributes` | `Map(LowCardinality(String), String)` |  |
| `span_attributes` | `flat_object` | `SpanAttributes` | `Map(LowCardinality(String), String)` |  |
| `events` | `nested (time, name, attributes)` | `Events.Timestamp, Events.Name, Events.Attributes` |  |  |
| (none) |  | `Links` | `Nested ( TraceId String, SpanId String, TraceState String...` | the data has none |

- OS-OPT index settings: `index.number_of_shards` = `6`; `index.number_of_replicas` = `0`; `index.codec` = `"best_compression"`; `index.queries.cache.enabled` = `false`; `index.requests.cache.enable` = `false`; `index.pluggable.dataformat` = `"composite"`; `index.pluggable.dataformat.enabled` = `true`; `index.composite.primary_data_format` = `"parquet"`; `index.composite.secondary_data_formats` = `["lucene"]`; `index.sort.field` = `["service_name", "span_name", "timestamp"]`; `index.sort.order` = `["asc", "asc", "asc"]`; `dynamic` is `strict`. The body is sent as written.
- ClickHouse: the exporter's template (`schemas/clickhouse/exporter/`) and ClickStack's table (`schemas/clickhouse/clickstack/`), each created as `<db>.<table>_local` on every node plus a `Distributed` table over it, sharded by `if(TraceId = '', rand(), cityHash64(TraceId))`.

### A.2 One canonical row per dataset

From `logs/part-000000.parquet` (sha256 `1a8df920abc35809`) and `spans/part-000000.parquet` (sha256 `cf18204530834c41`) of tier XS, seed 42, generator obgen 0.3.0. The OS-OPT line is the bulk source line the loader sends for that row (document built by the loader's own document function); the ClickHouse row is the Parquet row that `INSERT ... FORMAT Parquet` reads (the statement in C.1 places it into the table columns and map keys). Strings longer than 400 characters would be cut and marked; none is in these rows.

<details>
<summary><b>logs</b>: canonical row (OS-OPT bulk lines, ClickHouse input row)</summary>

Row number 0 of the file.

OS-OPT `obench-logs-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-logs-r1"}}
{"@timestamp":"2026-01-01T00:00:02.792000000Z","traceId":"0ddf2a58ad3b18c758e49ee226707a4f","spanId":"087836c1a1bc5ee8","flags":0,"severity.text":"","severity.number":0,"body":"logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13","instrumentationScope.name":"","instrumentationScope.version":"","service_name":"frontend-proxy","resource.attributes.cloud.region":"ap-southeast-2","resource.attributes.deployment.environment.name":"bench","resource.attributes.host.arch":"arm64","resource.attributes.host.name":"node-000","resource.attributes.k8s.cluster.name":"shop-ap-southeast-2","resource.attributes.k8s.deployment.name":"frontend-proxy","resource.attributes.k8s.namespace.name":"shop-edge","resource.attributes.k8s.node.name":"node-000","resource.attributes.k8s.pod.name":"frontend-proxy-z47t45pfhv-e07kg","resource.attributes.os.description":"Linux","resource.attributes.os.type":"linux","resource.attributes.service.criticality":"critical","resource.attributes.service.instance.id":"frontend-proxy-z47t45pfhv-e07kg","resource.attributes.service.name":"frontend-proxy","resource.attributes.service.namespace":"opentelemetry-demo","resource.attributes.service.version":"3.1.0","resource.attributes.telemetry.sdk.language":"cpp","resource.attributes.telemetry.sdk.name":"envoy","resource.attributes.telemetry.sdk.version":"b579d07d3ad7ee11d32b105e91a5a39ad24718d7/1.39.1/Clean/RELEASE/BoringSSL","attributes.destination.address":"192.0.2.22","attributes.event.name":"proxy.access","attributes.server.address":"192.0.2.24:8080","attributes.source.address":"192.0.2.23","attributes.upstream.cluster":"frontend","attributes.upstream.host":"192.0.2.22:8080","attributes.user_agent.original":"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/149.0.0.0 Safari/537.36","attributes.url.full":"http://frontend-proxy:8080/_next/static/chunks/3e712z4qjmeoq.js","attributes.url.path":"/_next/static/chunks/3e712z4qjmeoq.js","attributes.url.query":"-","attributes.url.template":"-","attributes.logtype":"access","attributes.http_status":"200","attributes.session.id":"a3a4fe3eab36026d","attributes.user.id":"u172"}
```

Pre-built path (`POST /obench-logs-r1/_bulk`): the action line is `{"index":{}}`, the source line is the same.

ClickHouse, both schemas (the INSERT reads this row from the Parquet file):

```json
{
 "timestamp": "2026-01-01T00:00:02.792000000Z",
 "trace_id": "0ddf2a58ad3b18c758e49ee226707a4f",
 "span_id": "087836c1a1bc5ee8",
 "trace_flags": 0,
 "severity_text": "",
 "severity_number": 0,
 "service_name": "frontend-proxy",
 "session_id": "a3a4fe3eab36026d",
 "user_id": "u172",
 "body": "logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13",
 "scope_name": "",
 "scope_version": "",
 "resource_attributes": {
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
 "log_attributes": {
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
 "logtype": "access",
 "http_status": "200"
}
```

</details>

<details>
<summary><b>spans</b>: canonical row (OS-OPT bulk lines, ClickHouse input row)</summary>

Row number 101 of the file.

OS-OPT `obench-spans-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-spans-r1"}}
{"timestamp":"2026-01-01T00:24:11.125552814Z","end_timestamp":"2026-01-01T00:24:11.125882014Z","duration_ns":329200,"trace_id":"aeee7704c8da1dc7f3ecd31e82218421","span_id":"bf22bcb11e5d6782","parent_span_id":"dc1acb604d391ff2","trace_state":"","span_name":"POST /oteldemo.CartService/GetCart","span_kind":"Server","service_name":"cart","status_code":"Unset","status_message":"","scope_name":"Microsoft.AspNetCore","scope_version":"","resource_attributes":{"cloud.region":"eu-west-1","deployment.environment.name":"bench","host.arch":"arm64","host.name":"node-006","k8s.cluster.name":"shop-eu-west-1","k8s.deployment.name":"cart","k8s.namespace.name":"shop-orders","k8s.node.name":"node-006","k8s.pod.name":"cart-urfu1i16bs-h7iz2","os.description":"Linux","os.type":"linux","service.criticality":"high","service.instance.id":"cart-urfu1i16bs-h7iz2","service.name":"cart","service.namespace":"opentelemetry-demo","service.version":"3.1.0","telemetry.sdk.language":"dotnet","telemetry.sdk.name":"opentelemetry","telemetry.sdk.version":"1.18.0"},"span_attributes":{"http.request.method":"POST","server.address":"cart","server.port":"7070","user_agent.original":"grpc-node-js/1.14.4","url.scheme":"http","url.path":"/oteldemo.CartService/GetCart","network.protocol.version":"2","grpc.method":"/oteldemo.CartService/GetCart","user.id":"","demo.cart.items.count":"0","grpc.status_code":"0","http.route":"/oteldemo.CartService/GetCart","http.response.status_code":"200"},"service_version":"3.1.0","session_id":"c572ec91742069f9","http_route":"/oteldemo.CartService/GetCart","events":[{"time":"2026-01-01T00:24:11.125608914Z","name":"Fetch cart","attributes":{}}]}
```

Pre-built path (`POST /obench-spans-r1/_bulk`): the action line is `{"index":{}}`, the source line is the same.

ClickHouse, both schemas (the INSERT reads this row from the Parquet file):

```json
{
 "timestamp": "2026-01-01T00:24:11.125552814Z",
 "trace_id": "aeee7704c8da1dc7f3ecd31e82218421",
 "span_id": "bf22bcb11e5d6782",
 "parent_span_id": "dc1acb604d391ff2",
 "trace_state": "",
 "span_name": "POST /oteldemo.CartService/GetCart",
 "span_kind": "Server",
 "service_name": "cart",
 "session_id": "c572ec91742069f9",
 "duration_ns": 329200,
 "status_code": "Unset",
 "status_message": "",
 "http_route": "/oteldemo.CartService/GetCart",
 "scope_name": "Microsoft.AspNetCore",
 "scope_version": "",
 "resource_attributes": {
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
 "span_attributes": {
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
 "events": [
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

Logs (canonical Parquet column names; where each schema keeps them is in A.1):

| timestamp | service_name | severity_text | severity_number | k8s_pod_name | logtype | http_status | trace_id | body |
|---|---|---|---|---|---|---|---|---|
| 2026-01-01T00:00:02.792000000Z | frontend-proxy |  | 0 | frontend-proxy-z47t45pfhv-e07kg | access | 200 | 0ddf2a58ad3b18c758e49ee226707a4f | logtype=ws:access http_status=200 method=GET uri="/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d" byt... |
| 2026-01-01T00:01:07.737000000Z | quote | INFO | 9 | quote-6yfeafrb4i-afl70 | app |  |  | Calculated quote |
| 2026-01-01T00:05:03.998000000Z | product-catalog | INFO | 9 | product-catalog-834lk0q74b-yyf4j | app |  | e377bc7a33edfd9973d4f56896f10035 | {"level":"INFO","ts":"2026-01-01T00:05:03.998Z","msg":"Found 10 products from database","trace_id":"e377bc7a33edfd9973d4... |
| 2026-01-01T00:05:03.999000000Z | recommendation | INFO | 9 | recommendation-mxmmzsszmq-i9hr1 | app |  | e377bc7a33edfd9973d4f56896f10035 | {"LOG_LEVEL":"INFO","message":"Receive ListRecommendations for product ids:['0PUK6V6EV0', 'HQTGWGPNH4', '6E92ZMYYFZ', 'L... |
| 2026-01-01T18:04:46.903000000Z | load-generator | ERROR | 17 | load-generator-q5u4fd9dat-os5lj | app |  | 781b4c86718436c05b8d5ba93041025c | Error in add to cart task: Page.click: Timeout 60000ms exceeded. Call log:   - waiting for locator("button:has-text(\"Ad... |

Spans (canonical Parquet column names; where each schema keeps them is in A.1):

| timestamp | trace_id | span_id | parent_span_id | span_name | span_kind | service_name | duration_ns | status_code | http_route | http_status_code |
|---|---|---|---|---|---|---|---|---|---|---|
| 2026-01-01T00:24:11.122552455Z | aeee7704c8da1dc7f3ecd31e82218421 | 32294ca4d93ed910 |  | user_view_cart | Internal | load-generator | 4765570 | Unset | null | null |
| 2026-01-01T00:24:11.123199388Z | aeee7704c8da1dc7f3ecd31e82218421 | 87f2e5125157cf62 | 32294ca4d93ed910 | GET | Client | load-generator | 4030041 | Unset | null | 200 |
| 2026-01-01T00:24:11.123337714Z | aeee7704c8da1dc7f3ecd31e82218421 | 9307a0f4fdef011d | c5528739b09ea357 | GET /api/cart | Server | frontend | 2379179 | Unset | /api/cart | 200 |
| 2026-01-01T00:24:11.123713714Z | aeee7704c8da1dc7f3ecd31e82218421 | aa6c3231ca2ebba2 | 87f2e5125157cf62 | GET | Server | frontend-proxy | 2933000 | Unset | null | 200 |
| 2026-01-01T00:24:11.125552814Z | aeee7704c8da1dc7f3ecd31e82218421 | bf22bcb11e5d6782 | dc1acb604d391ff2 | POST /oteldemo.CartService/GetCart | Server | cart | 329200 | Unset | /oteldemo.CartService/GetCart | 200 |

### A.4 Literal pools and how a literal set is chosen

`queries/catalog/params.yaml` names each parameter's pool; `obgen check` materialises the pools per dataset into `pools.json` (tier M: `samples/M.pools.json`), with separate reserved elements for first-run and cold executions. Rule (`rotation.rule`): "iteration i of query q uses pool element (h(q, round) + i) mod size for each param and window offset (i) mod len". `h(q, round)` is the first 15 hex digits of SHA-256 of `"<query id>:<parameter>|<round>"` read as an integer, so each parameter of each query starts at its own element and every round starts elsewhere. Window: offset `i mod len(offsets)` from the list below (reserved purposes count from the end of the list); `t1` = dataset end (2026-01-08T00:00:00Z) minus the offset, `t0` = `t1` minus the window length, `t0_m5` = `t0` minus 5 minutes. The same sequence is used on both engines. first-run tests (TC-SER-02) use elements reserved for them and never used on that load before (not in TC-VAL-01, not in hot iterations)

| Window | Length | Offsets of the window end before the dataset end |
|---|---|---|
| `10m` | `10m` | 0m, 10m, 20m, 30m, 40m, 50m, 60m, 70m, 80m, 90m, 100m, 110m |
| `15m` | `15m` | 0m, 15m, 30m, 45m, 60m, 75m, 90m, 105m, 120m, 135m, 150m, 165m |
| `1h` | `1h` | 0h, 1h, 2h, 3h, 4h, 5h, 6h, 7h, 8h, 9h, 10h, 11h |
| `6h` | `6h` | 0h, 6h, 12h, 18h, 24h, 30h, 36h, 42h |
| `10h` | `10h` | 0h, 10h, 20h, 30h, 40h, 50h, 60h, 70h, 80h, 90h, 100h, 110h |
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

Query placeholders also include the load's names: `${os_logs}`, `${os_spans}` (OS-OPT index names, `obench-logs-<load>` and so on) and the ClickHouse database of each schema of the load (`obench_<load>`, `obench_<load>_cs`), sent as the `database` URL parameter. The rendered texts of Appendix B use the load name `r1`.

<!-- END GENERATED APPENDIX -->

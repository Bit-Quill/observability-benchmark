# Workloads: query set, categories, equivalence rules, mixes

Query texts: [queries/catalog/queries.yaml](../queries/catalog/queries.yaml) (the unified query set, 44 scored queries, and
Q0, an unscored request-path reference, D-180),
parameters [`params.yaml`](../queries/catalog/params.yaml), mixes [`mixes.yaml`](../queries/catalog/mixes.yaml). Field
names are those of the target schemas of [data-generation.md](data-generation.md) section 4 (D-131 to D-137): the
OS-OPT texts use the index bodies' field names; the ClickHouse texts that run are the ClickStack texts
(`queries/catalog/clickstack.yaml`, ClickStack's UI form, D-135, D-158), built from the catalog's source texts on the
OpenTelemetry tables layout.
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
complex; Q44, a level 6 query, was added after the numbering (D-127). Q0 (D-180) is not one of them: a light data
pull of 100 timestamps that serves as a request-path reference (TC-CAL-02), unscored (catalog `scored: false`). It
runs in every test that selects `all` and is reported per query, marked unscored, but it is in no geomean, confidence
interval, level or use-case score, tie rule or headline. Each query carries two categories:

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

## 2. Query catalog (44 scored queries and the unscored Q0)

Selectivity classes: **point** (< 1k rows match), **low** (< 0.1% of the window), **medium** (0.1-5%), **high** (> 5% or full window).
Windows end at the fixed dataset end `2026-01-08T00:00:00Z` minus a rotated offset (`params.yaml`). Data: `logs`
(obench-logs / otel_logs), `spans` (obench-spans / otel_traces on ClickStack),
`logs+spans` (a join). Rows marked `qlogs` below read the logs index too since D-140; the column keeps the source
layout they were written for. Source: the source query the text comes from, with the
source queries it covers in brackets. "Text changed": the unified set changed the source text (the catalog entry's
`source_notes` say how; section 2.3).

| ID | Level | Use cases | Source | Title | Window | Data | Rule | Mixes | Notes |
|---|---|---|---|---|---|---|---|---|---|
| Q0 | 1 | Search / investigation | - | 100 timestamps in a window (unscored, D-180) | 10h | logs | any_n (window check) |  | request-path reference |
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
| Q25 | 6 | Dashboard / alerting | QA11 | Error rate per namespace (error test inside eval) | 15m | qlogs | exact_set_keys | Q, alerts | text changed (D-292) |
| Q26 | 6 | SRE / on-call, Search / investigation, Dashboard / alerting | S3 (+ QA2) | Count of a full-text term, last hour | 1h | logs | exact | SRE, MIX, Q, alerts |  |
| Q27 | 6 | Search / investigation | T1-15 | Newest 100 logs with a common token | 10h | logs | sorted_prefix |  | text changed |
| Q28 | 6 | SRE / on-call, Search / investigation | S4 (+ T1-13, QB3) | Newest 100 logs matching a phrase, last 24 hours | 24h | logs | sorted_prefix | Q | text changed |
| Q29 | 6 | SRE / on-call | S12 | Full-text term in one service, 5-minute buckets over 24 hours | 24h | logs | exact_ordered | SRE, MIX |  |
| Q30 | 6 | Analyst / capacity, Search / investigation | L6 (+ QB15) | Wildcard (LIKE) match on body, count by service, last 24 hours | 24h | logs | exact_ordered | Q | text changed |
| Q31 | 6 | Analyst / capacity | L7 | Regular expression on body, count, last 24 hours | 24h | logs | exact |  |  |
| Q32 | 6 | Search / investigation | T1-16 | Newest 100 logs with an ILIKE substring | 7d | logs | sorted_prefix |  | text changed |
| Q44 | 6 | SRE / on-call, Search / investigation, Dashboard / alerting | T1-14 | Count of logs containing every one of several terms, in any order, last hour | 1h | logs | exact |  | added (D-127) |
| Q33 | 7 | Search / investigation | QB7 | ERROR logs with the first word extracted | 15m | qlogs | any_n | Q | text changed |
| Q34 | 7 | Search / investigation | QB8 | ERROR logs grouped by first word | 15m | qlogs | exact_set | Q |  |
| Q35 | 7 | Search / investigation | QB9 (+ QB10) | Access-log status per minute in us-east regions (rex parsing) | 15m | qlogs | exact_set | Q |  |
| Q36 | 7 | Search / investigation | QB11 | Count by LOG_LEVEL parsed from JSON bodies (spath) | 15m | qlogs | exact_set | Q | text changed (D-292) |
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
| `like` | PPL `like()` is case-insensitive on OS-OPT | ClickHouse filters with `Body ILIKE '%frag%'`, the form ClickStack's search writes for a field search on Body (`ILIKE` until D-88, `lower(Body) LIKE lower(...)` from D-88 to D-293), the same rows for ASCII fragments; Q32 orders by `(toStartOfFiveMinutes(Timestamp), Timestamp) DESC`, ClickStack's default search order, which is `Timestamp DESC` (D-293) (Q30, Q32); the exclusion in Q37 uses `positionCaseInsensitive`, which no index answers |
| Full-text term | `match()` (standard analyzer, lowercasing) equals ClickHouse `hasTokenCaseInsensitive` for terms delimited by characters both split on | `hasToken(lower(Body), lower(term))`, the same rows, answered by the text index (D-88) (Q26, Q29); a common word such as GET also occurs inside identifiers (`get_details_callable`, `waiter.get`), which ClickHouse splits at `_` and `.` and the standard analyzer keeps whole, so Q27 matches the phrase `method=GET` instead (Q27) |
| Several terms, any order | not in the pilot; `match(body, 'a b', operator='AND')` is documented to count a document that holds every analysed term, in any order and at any distance | one `hasToken(lower(Body), lower(term))` per term, joined with AND; the terms are a pool phrase in reverse order (D-127) (Q44) |
| Phrase | `match_phrase()` equals ClickHouse `positionCaseInsensitive() > 0` for single-space phrases | `hasPhrase(lower(Body), phrase)`, the same rows, the text index narrowing them (D-88) (Q28) |
| Ties at a cut-off | sorting by count then by the text value still gave different top-N sets on text keys (L5) | ASCII keyword keys sort by count, then by name (Q7, Q8, Q38); the sources that grouped by text (S7, L5, QB6, QB13) are not in the unified set; row fetches without a tie-break use `sorted_prefix` (section 3) |
| Joins | PPL `join left = a right = b ON ... [ subsearch ]` works and equalled ClickHouse on tier S (Q42, Q43); the right side is not capped on the OPTIMIZED engine: `plugins.ppl.join.subsearch_maxout` (50,000) is recorded but not applied (D-182); a join too large for the query memory pool fails with HTTP 500 | ClickHouse joins the shard-local right side (D-16); the right-side row count is checked per literal set (D-35, gate G-13) |
| Percentiles | `percentile`, `percentile_approx`, `p99` and SQL `PERCENTILE` return the same approximate values | `percentile` on OS-OPT, `quantile` on ClickHouse, both checked against an exact reference (section 3) |
| Distinct counts | `distinct_count` is approximate at high cardinality (-1.07% for 1.5M traces on tier S, up to 1.84% for QB10 (now covered by Q35) at full size, exact at 17,919 on XS) | `distinct_count_approx` on OS-OPT (D-250; `dc` / `distinct_count` before), `uniq` on ClickHouse, both checked against an exact reference |
| Column order | PPL `stats` returns aggregates before group-by keys | both texts alias every output to the same name; the checker matches columns by name |
| Filters | `search` cannot filter `low_cardinality`/`index: false` fields; `where` works on every field | all filters use `where` |
| Attributes | every captured attribute key is one flat keyword field under its `disable_objects` map (D-151, D-163); PPL and SQL read a dotted key as `` map.`key` `` (the fully unquoted and the fully backticked paths are not found); a map key in `stats ... by` names its column with the backticks, which no later stage can reference, so the key is named first with `` eval `map.key` = map.`key` ``; a PPL `join` subsearch filters on such a key; a filter on a key inside the nested `events.attributes` without `expand` fails with an internal error (no query uses it) | the queries read the attribute maps on every system (`` span_attributes.`http.route` `` / `SpanAttributes['http.route']`, `` resource_attributes.`service.version` `` / `ResourceAttributes['service.version']`); the only top-level copy is `service_name`, the index sort (D-145, D-153) |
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
| Q25 | QA11 | Error rate per namespace | substring test in `eval` | exact_set_keys | `LIKE` on `LOWER(body)` inside `eval`; the source's `match_phrase` there is refused (D-292) |
| Q33 | QB7 | ERROR logs with first word | `rex` + head | any_n | `rex` |
| Q34 | QB8 | ERROR logs by first word | `rex` + group | exact_set | `rex` |
| Q35 | QB9 (+ QB10) | Status per minute, us-east regions | 4 x `rex`, wildcard search | exact_set | `rex`; `search` wildcard |
| Q36 | QB11 | Count by JSON LOG_LEVEL | `spath` on every row | exact_set | `spath` with a path; without one it adds no field (D-292) |
| Q39 | QB12 | One ERROR log per pod | `dedup` + head | any_n (distinct pod) | |
| Q40 | QB14 | Busiest pods, sample row | `eventstats` + dedup + top-N | topn_ties | `eventstats` |

`rex`, `spath`, `patterns`, `parse` and `eventstats` are experimental PPL commands in open-source OpenSearch 3.3-3.7;
whether OS-OPT runs each of them is checked in E10 and TC-VAL-01.

ClickHouse forms that need care:

| Form | ClickHouse text | Why |
|---|---|---|
| `LIKE(LOWER(body), '%"level":"error"%') OR LIKE(LOWER(body), '%"log\_level":"error"%')` | `positionCaseInsensitive()` on each literal inside `countIf` (Q25, D-292) | both are the same case-insensitive substring test: the `_` of `log_level` is escaped (`\_`), so LIKE matches it literally rather than as its one-character wildcard; the generated JSON error bodies carry the level under the key `LOG_LEVEL`, so the second literal counts them (no generated body has `"level":"error"` in any case, invariant I-3) |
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
| Q2 | S5 | Changed (D-346): the ClickHouse order is (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (was Timestamp DESC, the same order), ClickStack's default search order for this sort key. Runs before the change sent the earlier form. |
| Q4 | S6 | Changed: row_id removed and head 100 added. |
| Q4 | S6 | Changed (D-346): the ClickHouse order is (toStartOfFiveMinutes(Timestamp), Timestamp) (was Timestamp, the same order). Runs before the change sent the earlier form. |
| Q5 | A4 | Changed: row_id removed. |
| Q6 | T1-19 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q6 | T1-19 | Changed (D-346): the ClickHouse order is (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (was Timestamp DESC, the same order), ClickStack's default search order for this sort key. Runs before the change sent the earlier form. |
| Q9 | T1-05 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter; trace_id added as a second sort key, because many traces share the largest span count (at tier S, 1,545 traces have 169 spans), so without it the top 20 is not one fixed answer. |
| Q12 | L1 | Covers QA7 except its timechart command, which no query in the set uses. |
| Q17 | L12 | Covers QA10 except its table command, which no query in the set uses. |
| Q25 | QA11 | Changed: head 20 in v1.2; head 10 as revised. |
| Q25 | QA11 | Changed (D-292): OpenSearch PPL refuses match_phrase(body, ...) inside eval/IF (HTTP 400), so the error test is LIKE(LOWER(body), '%"level":"error"%'), the case-insensitive substring test the ClickHouse text already made with positionCaseInsensitive; both engines also count the substring "log_level":"error" (in the LIKE pattern `log\_level`, the _ escaped so LIKE matches it literally), because the generated JSON error bodies carry the level under the key LOG_LEVEL and no generated body has "level":"error" in any case, so the source test counted 0 errors in every namespace. Runs before the change sent the source form and did not time it. |
| Q26 | S3 | Covers QA2 except phrase counting at high selectivity (QA2 matches about a third of records). |
| Q27 | T1-15 | Changed: mapped to the benchmark schema; the fixed 9h50m window became a rotated 10-hour window; the single token GET became the phrase method=GET, so both engines select the same rows (the ClickHouse tokenizer splits identifiers that the OpenSearch analyzer keeps whole). |
| Q27 | T1-15 | Changed (D-346): the ClickHouse order is (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (was Timestamp DESC, the same order), ClickStack's default search order for this sort key. Runs before the change sent the earlier form. |
| Q28 | S4 | Changed: row_id removed. |
| Q28 | S4 | Changed (D-346): the ClickHouse order is (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (was Timestamp DESC, the same order), ClickStack's default search order for this sort key. Runs before the change sent the earlier form. |
| Q30 | L6 | Changed (D-293): the ClickHouse predicate is Body ILIKE '%${frag}%' (was lower(Body) LIKE lower('%${frag}%'), the text-index form of D-88); the same rows for the ASCII pool fragments. Runs before the change sent the earlier form. |
| Q32 | T1-16 | Changed: mapped to the benchmark schema; '%redis%' , absent from the benchmark data, became the plan's LIKE fragments ( ${frag} ); a 7-day window, the whole dataset, stands in for the missing time filter. Changed (D-293): the ClickHouse predicate is Body ILIKE '%${frag}%' (was lower(Body) LIKE lower('%${frag}%'), the text-index form of D-88) and the order (toStartOfFiveMinutes(Timestamp), Timestamp) DESC (was Timestamp DESC, the same order); the same rows for the ASCII pool fragments. Runs before the change sent the earlier form. |
| Q33 | QB7 | Changed: head 100 in v1.2; head 10 as revised. |
| Q36 | QB11 | Changed (D-292): spath input=body without a path adds no LOG_LEVEL field on OpenSearch PPL (HTTP 400), so the text names the path: spath input=body path=LOG_LEVEL output=LOG_LEVEL. Runs before the change sent the source form and did not time it. |
| Q37 | T1-17 | Changed: mapped to the benchmark schema; the called with userId exclusion is dropped, because every cart log in the benchmark data contains it; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q38 | T1-18 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter; the pattern parses the key=value access lines the generator writes (logtype=ws:access ... method= uri="..." bytes= duration_ms=) instead of the Envoy access-log format of the source, which no generated line has; path is the uri up to its query string; lines the pattern does not match are dropped. |
| Q39 | QB12 | Changed: head 100 in v1.2; head 10 as revised. |
| Q40 | QB14 | Changed: head 20 in v1.2; head 10 as revised. |
| Q41 | T1-03 | Changed: mapped to the benchmark schema; a 7-day window, the whole dataset, stands in for the missing time filter. |
| Q42 | A5 | The right side holds every span of the window, which the OPTIMIZED engine reads in full (D-182). |
| Q43 | A7 | Its right side is counted per literal set and checked against the join limit when the OS-OPT plan applies one (D-182). |

Removing the `row_id` tie-break from Q2, Q4, Q5 and Q28 leaves rows with equal sort keys in any order, so their rule is
`sorted_prefix` on the sort key (section 3) instead of `exact_ordered` on `row_id`. The engine test queries (T1) are
written for the benchmark schema and have provisional ClickHouse texts until E10 and TC-VAL-01 confirm them. Two of them
run their aggregation after a coordinator-side command (`patterns` in Q37, `parse` in Q38); if OS-OPT caps the rows it
processes there at `plugins.query.size_limit`, TC-VAL-01 reports a mismatch and the query is not scored. Q42's right
side is counted in every answer check, as Q43's is (G-13); a join whose right side reaches
`plugins.ppl.join.subsearch_maxout` is excluded from scoring only when the OS-OPT plan caps the right side (D-182).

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
| any_n | for unsorted `head` (Q0, Q3, Q33, Q39): the row count is min(n, number of matching rows); every row exists in the load and satisfies the query's predicate (checked by the scalar fields the query returns, `columns`, D-138: no schema stores a row id); extracted fields equal their exact value for that row; with `distinct`, the key values are distinct; with `window_column`, `window_start` and `window_end` (Q0, D-180), every returned value of that column lies in [start, end) of the execution's window |
| float_abs | absolute difference <= the stated tolerance (Q13: 0.0001, for Apdex rounded to 4 decimals; Q41: 0.0001, for rates rounded to 4 decimals; Q25: 0.0001, for the error rate OpenSearch returns with 5 decimals); two NULLs are equal; one NULL differs |
| float | relative difference <= 1e-9 (summation order); the pilot's `avg` values were equal within it |
| percentile | each engine's value is compared with the exact reference of the same group: relative difference <= 10%, or the value lies between the exact quantiles at the edges of its rank band (levels p -/+ w, w = min(0.01, (1 - p) / 2), D-25), for groups with n >= 1,000; groups with n < 1,000 are not compared (their `n` still is, exactly); a NULL exact value passes only with NULL on both engines |
| distinct | each engine's value is compared with the exact reference: relative difference <= 2%; NULL as for percentile |

**Default functions and the exact reference (D-25, D-250).** Each engine uses its default documented function:
ClickHouse `quantile` and `uniq`, OS-OPT `percentile`, and for distinct counts its approximate function
`distinct_count_approx` (D-250; runs before it used `dc` / `distinct_count`, which OpenSearch 3.9 answered exactly in
the five queries' tier M literal sets). All are approximate (OpenSearch's distinct counts use HyperLogLog++, as the PPL
documentation states), so the distinct counts compare like for like; ClickStack's chart builder would emit the exact
`count(DISTINCT x)`. The answer checker does not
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
the expression of its text index (`hasToken`, `hasPhrase`; D-88). Before D-88 the texts used `hasTokenCaseInsensitive`,
`positionCaseInsensitive` and `ILIKE` on `Body`, which no index answers; the new texts return the same answers for every
pool value and window offset on tier S. The substring searches Q30 and Q32 filter with `Body ILIKE` (D-293): the index
answers a LIKE only by a scan of its dictionary, which for the pool fragments costs more than reading `Body`. TC-VAL-01
checks every term, phrase and fragment in the pools, and G-19 checks before timed units that the text index answers the
term and phrase searches.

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

Alert templates for TC-ALR-01: Q17, Q26, Q25, Q15 (window only) and Q7, Q14 (one rule per service). Q25 runs in the
templates since D-292; before, OS-OPT refused its text as written and it was listed in TC-CAP-01 instead (D-47).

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

## 6. W2: the second workload (D-305..D-312, D-348..D-354)

W2 checks that the comparison does not rest on one generator: a second dataset of another shape, its own schemas,
queries and plans, scored apart. W2 is modelled on the public description of a one-billion-log container-logs
benchmark (one wide table, a full-text index on the message, skip indexes on three identifier columns, no index on
a low-cardinality container column, 19 queries over the whole data range). It shares no code, schema, query text,
data or vocabulary with that benchmark: the generator, both schemas, every query text, id, literal and answer rule
here are our own. The 19 scored queries W01-W19 carry no time predicate, so each reads the whole table; 19 unscored
companions W01R-W19R run the same texts with a time window that holds the whole data range and report what that
window costs on each engine, outside the W2 headline (D-365).

| Part | What it is |
|---|---|
| Data | `obgen w2-generate` ([generator/README.md](../generator/README.md)): one table of Kubernetes container log lines, 27 columns (time, level, message, host, stream, namespace, pod, container (the app's main container, its mesh proxy or its metrics agent: 34 values), node, app and version labels, pod IP, trace, span and request ids, HTTP method, path, status, latency, bytes, client IP, TLS fingerprint, user and session ids, region, zone, cluster); tiers XS 1M, S 100M, M 1B rows over the 7 days ending 2026-01-08T00:00:00Z; request-driven traffic (D-348): traces of about 8 lines across services and pods inside bursts of 256 rows, a span id and a request id per hop printed in the message, 12% background lines without ids, skewed apps, pods and clients, messages of about 1 KB with multi-line stack traces; Parquet with a SHA-256 manifest and `pools.json`; `obgen w2-check` fails on account-id-shaped numbers, instance ids, cloud host names, ARNs and addresses outside RFC 5737 and the RFC 2544 block (D-349) |
| Schemas | ClickHouse `schemas/clickhouse/w2/w2_logs.sql` (MergeTree ORDER BY timestamp; LowCardinality(String) on the 12 low-cardinality strings, D-354, proposed; a text (inverted) index with the `array` tokenizer on trace_id, span_id, pod, D-364; a `splitByNonAlpha` text index on `lower(message)`; no index on container; Distributed over the 3 nodes on `cityHash64(timestamp, pod)`, D-351); OS-OPT `schemas/opensearch/w2/obench-w2-index.json` (the logs index's settings without its sort, sorted by timestamp; `message` with `index_options: docs` and no norms, `index.composite.sorted_set_doc_values.enabled: false`, and Parquet ZSTD level 3 for the index and the 21 string fields, where ClickHouse keeps its default codecs, D-376; the same three ids indexed; the message analysed into exactly the ClickHouse tokens; every other string doc values only) |
| Queries | `queries/w2/`: W01-W08 indexed counts (one trace id, one span id, a request id as a rare token, a common token, a container and a trace id, a container and a request id, a common token and a request id, one pod; D-350), W09-W11 aggregations over the whole range (rows per hour, top 10 namespaces, rows per hour with a token), W12-W19 the newest 100 whole rows for each predicate of W01-W08; PPL, OpenSearch SQL and ClickHouse texts; rules exact, exact_set_keys, topn_ties and sorted_prefix (rows keyed by timestamp and request id); W01R-W19R, unscored, the same texts with the whole-range window (D-365) |
| Plans | `plans/w2-{XS,S,M}.yaml` (`workload: w2`): host checks, driver floor, the W2 load with its row check (G-03: groups per container, day and level; rows, distinct trace ids, first and last time, rows with status 500 or more, the bytes sum mod 1,000,003), storage, TC-VAL-01/02, TC-SER-02, TC-SER-01, TC-SER-04 and TC-AA-01 over W01-W19 |
| Reports | a W2 run's reports read the W2 catalog; the headline is the geomean over W01-W19 and is never pooled with a W1 geomean; rounds or campaigns of the two workloads are never merged or compared on one page |

Fairness controls of W2, beyond those of W1: the same kind of index, an inverted index, on the same columns on
both systems (the three ids and the message, D-364; none on the container); both systems sorted by the timestamp
alone, so no column but time gets a sort-key advantage; the message tokenizers proven equal on generated text
including non-ASCII characters (the OS-OPT analyzer lowers A-Z only and splits on every ASCII character that is
not a letter or digit, as `tokens(lower(x), 'splitByNonAlpha')` does); every query reads the whole range, so no
system gains from time pruning (W1's TC-WIN-01 measures that); both systems load the same Parquet files at the
frozen loader setting.

<!-- BEGIN GENERATED APPENDIX -->
<!-- Generated by tools/workloads_appendix.py; do not edit. Check: python3 tools/workloads_appendix.py --check -->

## Appendix A. Data: schemas, one canonical row, preview, literal pools

Generated by `tools/workloads_appendix.py` from `schemas/`, `queries/catalog/params.yaml`,
`samples/M.pools.json` and `samples/appendix/rows-XS.json` (tier XS, seed 42, files checked against
`samples/xs/manifest.json`). Do not edit by hand: run the tool. The exact query texts and what each test
sends are in [workloads-appendix.md](workloads-appendix.md) (Appendices B and C), kept in their own file
because they are longer than the rest of this document.

### A.1 Schemas

One logical row, two physical layouts. The canonical Parquet column (generator output) is the source of
every value; the OS-OPT documents and the ClickHouse (ClickStack) rows are built from it by the loaders
(`harness/obench/loaders/osdocs.py`, `harness/obench/loaders/ch_insert.py`). The tables below list every
OS-OPT field (listed in the index body, or one row per dynamic template) beside the ClickStack column or
map key that holds the same value (`harness/obench/report/targetmap.py`), then the ClickStack columns no
OS-OPT field corresponds to.

Every captured key is stored as it is: on OS-OPT each attribute map is a `disable_objects` object, so a
dotted key is one flat field and `context` is held beside `context.total`, `upstream_cluster` beside
`upstream_cluster.name` (D-163). The generator's session id is not loaded as a field (D-154), but it
appears in the `uri` of the generated access lines (`?session_id=...`) on both systems.

#### Logs: `obench-logs-index.json` (OS-OPT) and `otel_logs` (ClickHouse, ClickStack schema)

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
| `resource.droppedAttributesCount` | `integer` | (none) |  | not loaded: no dropped-attribute counts |
| `resource.schemaUrl` | `keyword` | `ResourceSchemaUrl` | `LowCardinality(String)` |  |
| `resource.attributes.host.cpu.cache.l2.size` | `long` | `ResourceAttributes['host.cpu.cache.l2.size']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.args_count` | `long` | `ResourceAttributes['process.args_count']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.process.pid` | `long` | `ResourceAttributes['process.pid']` | `Map(LowCardinality(String), String)` |  |
| `attributes.NumCPU` | `long` | `LogAttributes['NumCPU']` | `Map(LowCardinality(String), String)` |  |
| `attributes.cents` | `long` | `LogAttributes['cents']` | `Map(LowCardinality(String), String)` |  |
| `attributes.check_interval` | `long` | `LogAttributes['check_interval']` | `Map(LowCardinality(String), String)` |  |
| `attributes.code.line.number` | `long` | `LogAttributes['code.line.number']` | `Map(LowCardinality(String), String)` |  |
| `attributes.context.total` | `double` | `LogAttributes['context.total']` | `Map(LowCardinality(String), String)` |  |
| `attributes.data points` | `long` | `LogAttributes['data points']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.order.amount` | `double` | `LogAttributes['demo.order.amount']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.order.items.count` | `long` | `LogAttributes['demo.order.items.count']` | `Map(LowCardinality(String), String)` |  |
| `attributes.demo.shipping.amount` | `double` | `LogAttributes['demo.shipping.amount']` | `Map(LowCardinality(String), String)` |  |
| `attributes.dollars` | `long` | `LogAttributes['dollars']` | `Map(LowCardinality(String), String)` |  |
| `attributes.http.response.status_code` | `long` | `LogAttributes['http.response.status_code']` | `Map(LowCardinality(String), String)` |  |
| `attributes.limit_mib` | `long` | `LogAttributes['limit_mib']` | `Map(LowCardinality(String), String)` |  |
| `attributes.limit_percentage` | `long` | `LogAttributes['limit_percentage']` | `Map(LowCardinality(String), String)` |  |
| `attributes.log records` | `long` | `LogAttributes['log records']` | `Map(LowCardinality(String), String)` |  |
| `attributes.metrics` | `long` | `LogAttributes['metrics']` | `Map(LowCardinality(String), String)` |  |
| `attributes.otelTraceSampled` | `boolean` | `LogAttributes['otelTraceSampled']` | `Map(LowCardinality(String), String)` |  |
| `attributes.products` | `long` | `LogAttributes['products']` | `Map(LowCardinality(String), String)` |  |
| `attributes.quantity` | `long` | `LogAttributes['quantity']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource logs` | `long` | `LogAttributes['resource logs']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource metrics` | `long` | `LogAttributes['resource metrics']` | `Map(LowCardinality(String), String)` |  |
| `attributes.resource spans` | `long` | `LogAttributes['resource spans']` | `Map(LowCardinality(String), String)` |  |
| `attributes.spans` | `long` | `LogAttributes['spans']` | `Map(LowCardinality(String), String)` |  |
| `attributes.spike_limit_mib` | `long` | `LogAttributes['spike_limit_mib']` | `Map(LowCardinality(String), String)` |  |
| `attributes.spike_limit_percentage` | `long` | `LogAttributes['spike_limit_percentage']` | `Map(LowCardinality(String), String)` |  |
| `attributes.total_memory_mib` | `long` | `LogAttributes['total_memory_mib']` | `Map(LowCardinality(String), String)` |  |
| `resource.attributes.*` | `long (dynamic template resource_attributes_long)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one long field per key the data sends |
| `resource.attributes.*` | `double (dynamic template resource_attributes_double)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one double field per key the data sends |
| `resource.attributes.*` | `boolean (dynamic template resource_attributes_boolean)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one boolean field per key the data sends |
| `resource.attributes.*` | `keyword (dynamic template resource_attributes)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one keyword field per key the data sends |
| `attributes.*` | `long (dynamic template log_attributes_long)` | `LogAttributes['*']` | `Map(LowCardinality(String), String)` | one long field per key the data sends |
| `attributes.*` | `double (dynamic template log_attributes_double)` | `LogAttributes['*']` | `Map(LowCardinality(String), String)` | one double field per key the data sends |
| `attributes.*` | `boolean (dynamic template log_attributes_boolean)` | `LogAttributes['*']` | `Map(LowCardinality(String), String)` | one boolean field per key the data sends |
| `attributes.*` | `keyword (dynamic template log_attributes)` | `LogAttributes['*']` | `Map(LowCardinality(String), String)` | one keyword field per key the data sends |
| (none) |  | `ScopeAttributes` | `Map(LowCardinality(String), String)` | the data has none |
| (none) |  | `EventName` | `String` | the data has none |
| (none) |  | `__hdx_materialized_k8s.cluster.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.container.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.deployment.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.namespace.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.node.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.pod.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_k8s.pod.uid` | `LowCardinality(String) MATERIALIZED ResourceAttributes['k...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_deployment.environment.name` | `LowCardinality(String) MATERIALIZED ResourceAttributes['d...` | computed by ClickHouse |
| (none) |  | `__hdx_materialized_session.id` | `String MATERIALIZED LogAttributes['session.id']` | computed by ClickHouse |
| (none) |  | `ResourceAttributeItems` | `Array(String) ALIAS arrayMap((arr) -> concat(arr.1, '=', ...` | computed by ClickHouse |
| (none) |  | `ScopeAttributeItems` | `Array(String) ALIAS arrayMap((arr) -> concat(arr.1, '=', ...` | computed by ClickHouse |
| (none) |  | `LogAttributeItems` | `Array(String) ALIAS arrayMap((arr) -> concat(arr.1, '=', ...` | computed by ClickHouse |

- OS-OPT index settings: `index.number_of_shards` = `6`; `index.number_of_replicas` = `0`; `index.codec` = `"best_compression"`; `index.pluggable.dataformat` = `"composite"`; `index.pluggable.dataformat.enabled` = `true`; `index.composite.primary_data_format` = `"parquet"`; `index.composite.secondary_data_formats` = `["lucene"]`; `index.sort.field` = `["@timestamp", "service_name"]`; `index.sort.order` = `["asc", "asc"]`; `dynamic` is `strict`. The body is sent as written.
- ClickHouse: ClickStack's table (`schemas/clickhouse/clickstack/`), created as `<db>.<table>_local` on every node plus a `Distributed` table over it, sharded by `if(TraceId = '', rand(), cityHash64(TraceId))`.

#### Spans: `obench-spans-index.json` (OS-OPT) and `otel_traces` (ClickHouse, ClickStack schema)

| OS-OPT field | OS-OPT type | ClickHouse column | ClickHouse type | Note |
|---|---|---|---|---|
| `timestamp` | `date_nanos` | `Timestamp` | `DateTime64(9)` |  |
| `duration_ns` | `long` | `Duration` | `UInt64` |  |
| `trace_id` | `keyword` | `TraceId` | `String` |  |
| `span_id` | `keyword` | `SpanId` | `String` |  |
| `parent_span_id` | `keyword` | `ParentSpanId` | `String` |  |
| `trace_state` | `keyword` | `TraceState` | `String` |  |
| `span_name` | `keyword` | `SpanName` | `LowCardinality(String)` |  |
| `span_kind` | `keyword` | `SpanKind` | `LowCardinality(String)` |  |
| `service_name` | `keyword` | `ServiceName` | `LowCardinality(String)` |  |
| `status_code` | `keyword` | `StatusCode` | `LowCardinality(String)` |  |
| `status_message` | `keyword` | `StatusMessage` | `String` |  |
| `scope_name` | `keyword` | `ScopeName` | `String` |  |
| `scope_version` | `keyword` | `ScopeVersion` | `String` |  |
| `resource_attributes.host.cpu.cache.l2.size` | `long` | `ResourceAttributes['host.cpu.cache.l2.size']` | `Map(LowCardinality(String), String)` |  |
| `resource_attributes.process.args_count` | `long` | `ResourceAttributes['process.args_count']` | `Map(LowCardinality(String), String)` |  |
| `resource_attributes.process.pid` | `long` | `ResourceAttributes['process.pid']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.code.line.number` | `long` | `SpanAttributes['code.line.number']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.db.npgsql.connection_id` | `long` | `SpanAttributes['db.npgsql.connection_id']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.db.redis.database_index` | `long` | `SpanAttributes['db.redis.database_index']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.ad.context_keys.count` | `long` | `SpanAttributes['demo.ad.context_keys.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.ad.count` | `long` | `SpanAttributes['demo.ad.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.cart.items.count` | `long` | `SpanAttributes['demo.cart.items.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.feature_flag.recommendation_cache` | `boolean` | `SpanAttributes['demo.feature_flag.recommendation_cache']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.order.amount` | `double` | `SpanAttributes['demo.order.amount']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.order.items.count` | `long` | `SpanAttributes['demo.order.items.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.payment.card_valid` | `boolean` | `SpanAttributes['demo.payment.card_valid']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.payment.charged` | `boolean` | `SpanAttributes['demo.payment.charged']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.product.count` | `long` | `SpanAttributes['demo.product.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.product.filtered.count` | `long` | `SpanAttributes['demo.product.filtered.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.product.quantity` | `long` | `SpanAttributes['demo.product.quantity']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.product.recommended.count` | `long` | `SpanAttributes['demo.product.recommended.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.shipping.amount` | `double` | `SpanAttributes['demo.shipping.amount']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.shipping.quote.cost.total` | `double` | `SpanAttributes['demo.shipping.quote.cost.total']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.demo.shipping.quote.items_count` | `long` | `SpanAttributes['demo.shipping.quote.items_count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.feature_flag.count` | `long` | `SpanAttributes['feature_flag.count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.http.request_content_length` | `long` | `SpanAttributes['http.request_content_length']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.http.response.status_code` | `long` | `SpanAttributes['http.response.status_code']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.http.response_content_length` | `long` | `SpanAttributes['http.response_content_length']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.http.response_content_length_uncompressed` | `long` | `SpanAttributes['http.response_content_length_uncompressed']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.kafka.record.queue_time_ms` | `long` | `SpanAttributes['kafka.record.queue_time_ms']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.batch.message_count` | `long` | `SpanAttributes['messaging.batch.message_count']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.kafka.destination.partition` | `long` | `SpanAttributes['messaging.kafka.destination.partition']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.kafka.message.offset` | `long` | `SpanAttributes['messaging.kafka.message.offset']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.kafka.producer.duration_ms` | `long` | `SpanAttributes['messaging.kafka.producer.duration_ms']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.kafka.producer.success` | `boolean` | `SpanAttributes['messaging.kafka.producer.success']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.messaging.message.body.size` | `long` | `SpanAttributes['messaging.message.body.size']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.net.host.port` | `long` | `SpanAttributes['net.host.port']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.net.sock.peer.port` | `long` | `SpanAttributes['net.sock.peer.port']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.network.local.port` | `long` | `SpanAttributes['network.local.port']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.network.peer.port` | `long` | `SpanAttributes['network.peer.port']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.next.rsc` | `boolean` | `SpanAttributes['next.rsc']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.rpc.grpc.status_code` | `long` | `SpanAttributes['rpc.grpc.status_code']` | `Map(LowCardinality(String), String)` |  |
| `span_attributes.thread.id` | `long` | `SpanAttributes['thread.id']` | `Map(LowCardinality(String), String)` |  |
| `events.time` | `date_nanos` | `Events.Timestamp` | `Array(DateTime64(9))` |  |
| `events.name` | `keyword` | `Events.Name` | `Array(LowCardinality(String))` |  |
| `events.attributes.demo.shipping.quote.cost.total` | `double` | `Events.Attributes['demo.shipping.quote.cost.total']` | `Array(Map(LowCardinality(String), String))` |  |
| `events.attributes.message.id` | `long` | `Events.Attributes['message.id']` | `Array(Map(LowCardinality(String), String))` |  |
| `events.attributes.message.uncompressed_size` | `long` | `Events.Attributes['message.uncompressed_size']` | `Array(Map(LowCardinality(String), String))` |  |
| `resource_attributes.*` | `long (dynamic template resource_attributes_long)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one long field per key the data sends |
| `resource_attributes.*` | `double (dynamic template resource_attributes_double)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one double field per key the data sends |
| `resource_attributes.*` | `boolean (dynamic template resource_attributes_boolean)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one boolean field per key the data sends |
| `resource_attributes.*` | `keyword (dynamic template resource_attributes)` | `ResourceAttributes['*']` | `Map(LowCardinality(String), String)` | one keyword field per key the data sends |
| `span_attributes.*` | `long (dynamic template span_attributes_long)` | `SpanAttributes['*']` | `Map(LowCardinality(String), String)` | one long field per key the data sends |
| `span_attributes.*` | `double (dynamic template span_attributes_double)` | `SpanAttributes['*']` | `Map(LowCardinality(String), String)` | one double field per key the data sends |
| `span_attributes.*` | `boolean (dynamic template span_attributes_boolean)` | `SpanAttributes['*']` | `Map(LowCardinality(String), String)` | one boolean field per key the data sends |
| `span_attributes.*` | `keyword (dynamic template span_attributes)` | `SpanAttributes['*']` | `Map(LowCardinality(String), String)` | one keyword field per key the data sends |
| `events.attributes.*` | `long (dynamic template event_attributes_long)` | `Events.Attributes['*']` | `Array(Map(LowCardinality(String), String))` | one long field per key the data sends |
| `events.attributes.*` | `double (dynamic template event_attributes_double)` | `Events.Attributes['*']` | `Array(Map(LowCardinality(String), String))` | one double field per key the data sends |
| `events.attributes.*` | `boolean (dynamic template event_attributes_boolean)` | `Events.Attributes['*']` | `Array(Map(LowCardinality(String), String))` | one boolean field per key the data sends |
| `events.attributes.*` | `keyword (dynamic template event_attributes)` | `Events.Attributes['*']` | `Array(Map(LowCardinality(String), String))` | one keyword field per key the data sends |
| `end_timestamp` | `(not stored)` | (none) |  | left out (D-159): both systems store the start and the duration; the end time is timestamp + duration_ns and no query reads it |
| (none) |  | `Links.TraceId` | `Array(String)` | the data has none |
| (none) |  | `Links.SpanId` | `Array(String)` | the data has none |
| (none) |  | `Links.TraceState` | `Array(String)` | the data has none |
| (none) |  | `Links.Attributes` | `Array(Map(LowCardinality(String), String))` | the data has none |
| (none) |  | `__hdx_materialized_rum.sessionId` | `String MATERIALIZED ResourceAttributes['rum.sessionId']` | computed by ClickHouse |
| (none) |  | `SampleRate` | `UInt64 MATERIALIZED greatest(toUInt64OrZero(SpanAttribute...` | computed by ClickHouse |
| (none) |  | `ResourceAttributeItems` | `Array(String) ALIAS arrayMap((arr) -> concat(arr.1, '=', ...` | computed by ClickHouse |
| (none) |  | `SpanAttributeItems` | `Array(String) ALIAS arrayMap((arr) -> concat(arr.1, '=', ...` | computed by ClickHouse |

- OS-OPT index settings: `index.number_of_shards` = `6`; `index.number_of_replicas` = `0`; `index.codec` = `"best_compression"`; `index.pluggable.dataformat` = `"composite"`; `index.pluggable.dataformat.enabled` = `true`; `index.composite.primary_data_format` = `"parquet"`; `index.composite.secondary_data_formats` = `["lucene"]`; `index.sort.field` = `["service_name", "span_name", "timestamp"]`; `index.sort.order` = `["asc", "asc", "asc"]`; `dynamic` is `strict`. The body is sent as written.
- ClickHouse: ClickStack's table (`schemas/clickhouse/clickstack/`), created as `<db>.<table>_local` on every node plus a `Distributed` table over it, sharded by `if(TraceId = '', rand(), cityHash64(TraceId))`.

### A.2 One canonical row per dataset

From `logs/part-000000.parquet` (sha256 `1a8df920abc35809`) and `spans/part-000000.parquet` (sha256 `cf18204530834c41`) of tier XS, seed 42, generator obgen 0.3.0. The OS-OPT line is the bulk source line the loader sends for that row (document built by the loader's own document function); the ClickHouse row is the Parquet row that `INSERT ... FORMAT Parquet` reads (the statement in C.1 places it into the table columns and map keys). Strings longer than 400 characters would be cut and marked; none is in these rows.

<details>
<summary><b>logs</b>: canonical row (OS-OPT bulk lines, ClickHouse input row)</summary>

Row number 0 of the file.

OS-OPT `obench-logs-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-logs-r1"}}
{"@timestamp":"2026-01-01T00:00:02.792000000Z","traceId":"0ddf2a58ad3b18c758e49ee226707a4f","spanId":"087836c1a1bc5ee8","flags":0,"severity.text":"","severity.number":0,"body":"logtype=ws:access http_status=200 method=GET uri=\"/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d\" bytes=374 duration_ms=8 user_agent=\"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.4609.32 Safari/537.36\" true_client_ip=102.72.224.2 request_id=64672460559d9a13","instrumentationScope.name":"","instrumentationScope.version":"","service_name":"frontend-proxy","resource":{"attributes":{"cloud.region":"ap-southeast-2","deployment.environment.name":"bench","host.arch":"arm64","host.name":"node-000","k8s.cluster.name":"shop-ap-southeast-2","k8s.deployment.name":"frontend-proxy","k8s.namespace.name":"shop-edge","k8s.node.name":"node-000","k8s.pod.name":"frontend-proxy-z47t45pfhv-e07kg","os.description":"Linux","os.type":"linux","service.criticality":"critical","service.instance.id":"frontend-proxy-z47t45pfhv-e07kg","service.name":"frontend-proxy","service.namespace":"opentelemetry-demo","service.version":"3.1.0","telemetry.sdk.language":"cpp","telemetry.sdk.name":"envoy","telemetry.sdk.version":"b579d07d3ad7ee11d32b105e91a5a39ad24718d7/1.39.1/Clean/RELEASE/BoringSSL"}},"attributes":{"destination.address":"192.0.2.22","event.name":"proxy.access","server.address":"192.0.2.24:8080","source.address":"192.0.2.23","upstream.cluster":"frontend","upstream.host":"192.0.2.22:8080","user_agent.original":"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/149.0.0.0 Safari/537.36","url.full":"http://frontend-proxy:8080/_next/static/chunks/3e712z4qjmeoq.js","url.path":"/_next/static/chunks/3e712z4qjmeoq.js","url.query":"-","url.template":"-"}}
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
 }
}
```

</details>

<details>
<summary><b>spans</b>: canonical row (OS-OPT bulk lines, ClickHouse input row)</summary>

Row number 101 of the file.

OS-OPT `obench-spans-r1`, Parquet path (`POST /_bulk`): action line, then source line

```json
{"index": {"_index": "obench-spans-r1"}}
{"timestamp":"2026-01-01T00:24:11.125552814Z","duration_ns":329200,"trace_id":"aeee7704c8da1dc7f3ecd31e82218421","span_id":"bf22bcb11e5d6782","parent_span_id":"dc1acb604d391ff2","trace_state":"","span_name":"POST /oteldemo.CartService/GetCart","span_kind":"Server","service_name":"cart","status_code":"Unset","status_message":"","scope_name":"Microsoft.AspNetCore","scope_version":"","resource_attributes":{"cloud.region":"eu-west-1","deployment.environment.name":"bench","host.arch":"arm64","host.name":"node-006","k8s.cluster.name":"shop-eu-west-1","k8s.deployment.name":"cart","k8s.namespace.name":"shop-orders","k8s.node.name":"node-006","k8s.pod.name":"cart-urfu1i16bs-h7iz2","os.description":"Linux","os.type":"linux","service.criticality":"high","service.instance.id":"cart-urfu1i16bs-h7iz2","service.name":"cart","service.namespace":"opentelemetry-demo","service.version":"3.1.0","telemetry.sdk.language":"dotnet","telemetry.sdk.name":"opentelemetry","telemetry.sdk.version":"1.18.0"},"span_attributes":{"http.request.method":"POST","server.address":"cart","server.port":"7070","user_agent.original":"grpc-node-js/1.14.4","url.scheme":"http","url.path":"/oteldemo.CartService/GetCart","network.protocol.version":"2","grpc.method":"/oteldemo.CartService/GetCart","user.id":"","demo.cart.items.count":"0","grpc.status_code":"0","http.route":"/oteldemo.CartService/GetCart","http.response.status_code":"200"},"events":[{"time":"2026-01-01T00:24:11.125608914Z","name":"Fetch cart","attributes":{}}]}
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
 "duration_ns": 329200,
 "status_code": "Unset",
 "status_message": "",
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
| 2026-01-01T00:00:02.792000000Z | frontend-proxy |  | 0 | null | null | null | 0ddf2a58ad3b18c758e49ee226707a4f | logtype=ws:access http_status=200 method=GET uri="/_next/static/chunks/3e712z4qjmeoq.js?session_id=a3a4fe3eab36026d" byt... |
| 2026-01-01T00:01:07.737000000Z | quote | INFO | 9 | null | null | null |  | Calculated quote |
| 2026-01-01T00:05:03.998000000Z | product-catalog | INFO | 9 | null | null | null | e377bc7a33edfd9973d4f56896f10035 | {"level":"INFO","ts":"2026-01-01T00:05:03.998Z","msg":"Found 10 products from database","trace_id":"e377bc7a33edfd9973d4... |
| 2026-01-01T00:05:03.999000000Z | recommendation | INFO | 9 | null | null | null | e377bc7a33edfd9973d4f56896f10035 | {"LOG_LEVEL":"INFO","message":"Receive ListRecommendations for product ids:['0PUK6V6EV0', 'HQTGWGPNH4', '6E92ZMYYFZ', 'L... |
| 2026-01-01T18:04:46.903000000Z | load-generator | ERROR | 17 | null | null | null | 781b4c86718436c05b8d5ba93041025c | Error in add to cart task: Page.click: Timeout 60000ms exceeded. Call log:   - waiting for locator("button:has-text(\"Ad... |

Spans (canonical Parquet column names; where each schema keeps them is in A.1):

| timestamp | trace_id | span_id | parent_span_id | span_name | span_kind | service_name | duration_ns | status_code | http_route | http_status_code |
|---|---|---|---|---|---|---|---|---|---|---|
| 2026-01-01T00:24:11.122552455Z | aeee7704c8da1dc7f3ecd31e82218421 | 32294ca4d93ed910 |  | user_view_cart | Internal | load-generator | 4765570 | Unset | null | null |
| 2026-01-01T00:24:11.123199388Z | aeee7704c8da1dc7f3ecd31e82218421 | 87f2e5125157cf62 | 32294ca4d93ed910 | GET | Client | load-generator | 4030041 | Unset | null | null |
| 2026-01-01T00:24:11.123337714Z | aeee7704c8da1dc7f3ecd31e82218421 | 9307a0f4fdef011d | c5528739b09ea357 | GET /api/cart | Server | frontend | 2379179 | Unset | null | null |
| 2026-01-01T00:24:11.123713714Z | aeee7704c8da1dc7f3ecd31e82218421 | aa6c3231ca2ebba2 | 87f2e5125157cf62 | GET | Server | frontend-proxy | 2933000 | Unset | null | null |
| 2026-01-01T00:24:11.125552814Z | aeee7704c8da1dc7f3ecd31e82218421 | bf22bcb11e5d6782 | dc1acb604d391ff2 | POST /oteldemo.CartService/GetCart | Server | cart | 329200 | Unset | null | null |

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
| `err_service` | `pools.json#error_services` | 5 | `load-generator`, `otelcol-contrib`, `payment` ... | 1 | 1 | D-98: services with log records of severity >= ERROR inside the window (seed services over the whole dataset; incident services in their incident's interval). density: an element is used only when its service's ERROR-or-worse rows expected inside the window (the service's error_rows in severity_error_share, spread evenly over the union of its intervals, times the overlap with the window) reach min_rows, so a 15-minute window of Q2 gets a service that has such rows in it; at tier XS this leaves frontend (about 53 per 15 minutes) and recommendation (about 12) and drops load-generator (about 4.5) and otelcol-contrib (under 1) |
| `err_span_service` | `pools.json#error_span_services` | 4 | `frontend-proxy`, `load-generator`, `payment` ... | 1 | 1 | D-98: services with spans of status Error inside the window |
| `route` | `pools.json#frontend_routes` | 8 | `/api/products/[productId]/index`, `/api/cart`, `/api/recommendations` ... | 1 | 1 | D-98: http.route values of frontend request (server) spans, which have non-zero durations; only routes that occur as a captured span attribute http.route: /api/data/ is the generator's route column only (from url.path), no captured span carries it |
| `version` | `pools.json#versions` | 2 | `3.1.0`, `3.1.0-r2` | 1 | 1 | service.version values; incident 'bad release' included |
| `frag` | `pools.json#like_fragments` | 8 | `tgqghwjt`, `v3nq5jym`, `hy9gj4qh` ... | 1 | 1 | lowercase substrings, no % or _ inside; matched case-insensitively on both engines |
| `regex` | `pools.json#regexes` | 6 | `jt2txjkhg`, `rr74np6js\|y9gxw4hp8`, `j744v[0-9]rswm6` ... | 1 | 1 | portable subset: literals, [a-z0-9] classes, .*, \|; same result in RE2 and Java |
| `slow_ns` | values in params.yaml | 1 | `25000000` | 1 | 1 | D-98: thresholds inside the frontend request duration distribution |

Query placeholders also include the load's names: `${os_logs}`, `${os_spans}` (OS-OPT index names, `obench-logs-<load>` and so on) and the ClickHouse database of each schema of the load (`obench_<load>`, `obench_<load>_cs`), sent as the `database` URL parameter. The rendered texts of Appendix B use the load name `r1`.

<!-- END GENERATED APPENDIX -->

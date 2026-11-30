# Workloads: query set, answer rules, mixes

This document is the reference for what the benchmark asks both systems. Labels such as OS-OPT, CH, W1, W2, tier and
TC-xxx are defined in the [glossary](glossary.md).

| What | Where |
|---|---|
| W1 query texts (PPL, ClickHouse source SQL, OpenSearch SQL) | [`queries/catalog/queries.yaml`](../queries/catalog/queries.yaml) |
| The ClickHouse texts that run, on the ClickStack tables | [`queries/catalog/clickstack.yaml`](../queries/catalog/clickstack.yaml), built from the catalog by `tools/clickstack_overlay.py` |
| Parameters, literal pools and the rotation rule | [`queries/catalog/params.yaml`](../queries/catalog/params.yaml) |
| Mixes, dashboards, alert templates | [`queries/catalog/mixes.yaml`](../queries/catalog/mixes.yaml) |
| W2 queries | [`queries/w2/`](../queries/w2/) |
| Schemas, one canonical row, literal pools | [Appendix A](#appendix-a-data-schemas-one-canonical-row-preview-literal-pools) below (generated) |
| Every query text, template and rendered, and every test's requests | [workloads-appendix.md](workloads-appendix.md) (generated) |

Field names are those of the target schemas ([data-generation.md](data-generation.md) section 4). The OS-OPT texts
use the field names of the index bodies. The ClickHouse texts use the ClickStack tables `otel_logs` and `otel_traces`,
in the form ClickStack's own UI writes.

## 1. Categories

W1 has 44 scored queries, `Q1` to `Q44`, and one unscored query, `Q0`. `Q1` to `Q43` are numbered from simplest to most
complex; `Q44` is a level 6 query. `Q0` fetches 100 timestamps from a window. It is a reference for the cost of the
request path (TC-CAL-02). It runs in every test that selects all queries and is reported per query, but it is in no
geometric mean, interval, category score or headline (catalog field `scored: false`).

Each query has two categories:

- **Level**: its complexity class, exactly one per query. Per-level scores add up to the query set.
- **Use cases**: who would run it, one or more per query. Use-case scores overlap and do not add up.

| Level | Name |
|---|---|
| 1 | Filter, then count or fetch rows |
| 2 | Group-by count |
| 3 | Time buckets |
| 4 | Several aggregations or eval |
| 5 | Percentile or distinct count |
| 6 | Text search (match, match_phrase, LIKE, regex) |
| 7 | Parsing (rex, parse, spath, patterns) |
| 8 | dedup or eventstats |
| 9 | Join |

| Use case | Who |
|---|---|
| `sre` | SRE, on-call |
| `apm` | Developer, APM |
| `search` | Search and investigation |
| `dash` | Dashboards and alerting |
| `analyst` | Analyst, capacity planning |

## 2. Query catalog

Every window ends at the fixed dataset end `2026-01-08T00:00:00Z` minus a rotated offset (`params.yaml`). Data: `logs`,
`spans`, or `logs+spans` (a join). Source: the source query the text comes from (section 2.1), with the source
queries it covers in brackets. Mixes: the mixes (section 4) without their `M-` prefix, the dashboards and the alert
templates that send the query.

| ID | Level | Use cases | Source (+ covers) | Title | Window | Data | Rule | Mixes, dashboards, alerts |
|---|---|---|---|---|---|---|---|---|
| Q0 | 1 | search | - | 100 timestamps in a window (unscored) | 10h | logs | any_n |  |
| Q1 | 1 | apm | T1-06 | Checkout spans in the last 10 minutes | 10m | spans | exact |  |
| Q2 | 1 | sre, search | S5 (+ S10, T1-12, QB1) | Tail: newest 100 WARN+ logs of one service, last 15 minutes | 15m | logs | sorted_prefix | SRE, MIX, Q |
| Q3 | 1 | search | QB2 (+ QB4) | Any 10 logs in the window | 15m | logs | any_n | Q |
| Q4 | 1 | sre, apm | S6 (+ T1-09, A3) | All logs of one trace | 24h | logs | sorted_prefix | SRE, APM, MIX |
| Q5 | 1 | apm | A4 (+ T1-07) | Slowest 100 requests of an endpoint, last 24 hours | 24h | spans | sorted_prefix | APM, MIX |
| Q6 | 1 | search | T1-19 | Newest 1,000 logs, all fields | 7d | logs | sorted_prefix |  |
| Q7 | 2 | sre, dash, apm | S1 (+ S9, QA3, A8, A11) | Errors by service, last hour | 1h | logs | exact_ordered | SRE, APM, MIX, Q, D-OPS, D-APM, alerts |
| Q8 | 2 | analyst, dash | L9 (+ QA4, QA5) | Top 20 pods by error log count over 7 days | 7d | logs | exact_ordered | Q |
| Q9 | 2 | apm | T1-05 | Biggest traces | 7d | spans | exact_ordered |  |
| Q10 | 3 | sre | S11 (+ T1-11) | Log rate per pod of one service, 5-minute buckets, last hour | 1h | logs | exact_set | SRE, MIX |
| Q11 | 3 | sre, dash, apm | S2 (+ QA6, A9) | Error timeline of one service, 1-minute buckets over 6 hours | 6h | logs | exact_ordered | SRE, APM, MIX, Q, D-OPS |
| Q12 | 3 | analyst, dash | L1 (+ T1-10, QA7) | Log volume by service, 6-hour buckets over 7 days | 7d | logs | exact_set | Q, D-OPS |
| Q13 | 4 | apm, dash | T1-02 | Apdex per service, last hour | 1h | spans | exact_ordered |  |
| Q14 | 4 | apm | A6 | Error rate by service.version for one service, last 24 hours | 24h | spans | exact_set_keys | APM, MIX, D-APM, alerts |
| Q15 | 4 | analyst, dash | L4 (+ QA12) | Severity class per service per day over 7 days | 7d | logs | exact_set | MIX, Q, D-OPS, alerts |
| Q16 | 4 | analyst, apm | L8 (+ T1-01) | Daily request count and mean duration by service over 7 days | 7d | spans | exact_set_keys |  |
| Q17 | 4 | analyst, dash | L12 (+ QA1, QA10) | Total and error log count over 7 days | 7d | logs | exact | MIX, Q, D-OPS, alerts |
| Q18 | 5 | dash | QA8 | Distinct pods in the window | 15m | logs | distinct | Q |
| Q19 | 5 | apm, analyst | A1 (+ A10, L2) | p50/p95/p99 duration by service and span name, last hour | 1h | spans | exact_set_keys | APM, MIX, D-APM |
| Q20 | 5 | apm | A12 (+ T1-04) | Distinct traces per service, last hour | 1h | spans | exact_set_keys | APM, MIX, D-APM |
| Q21 | 5 | apm | A2 (+ T1-08) | RED per service (server spans), 15-minute buckets over 6 hours | 6h | spans | exact_set_keys | APM, MIX, D-APM |
| Q22 | 5 | sre, dash | S8 (+ QA9) | Distinct pods with errors per service, last 24 hours | 24h | logs | distinct | Q |
| Q23 | 5 | analyst | L11 | Daily distinct traces over 7 days | 7d | spans | exact_set_keys |  |
| Q24 | 5 | analyst | L10 | Hourly p99 of one endpoint over 7 days | 7d | spans | exact_set_keys |  |
| Q25 | 6 | dash | QA11 | Error rate per namespace (error test inside eval) | 15m | logs | exact_set_keys | Q, alerts |
| Q26 | 6 | sre, search, dash | S3 (+ QA2) | Count of a full-text term, last hour | 1h | logs | exact | SRE, MIX, Q, alerts |
| Q27 | 6 | search | T1-15 | Newest 100 logs with a common token | 10h | logs | sorted_prefix |  |
| Q28 | 6 | sre, search | S4 (+ T1-13, QB3) | Newest 100 logs matching a phrase, last 24 hours | 24h | logs | sorted_prefix | Q |
| Q29 | 6 | sre | S12 | Full-text term in one service, 5-minute buckets over 24 hours | 24h | logs | exact_ordered | SRE, MIX |
| Q30 | 6 | analyst, search | L6 (+ QB15) | Wildcard (LIKE) match on body, count by service, last 24 hours | 24h | logs | exact_ordered | Q |
| Q31 | 6 | analyst | L7 | Regular expression on body, count, last 24 hours | 24h | logs | exact |  |
| Q32 | 6 | search | T1-16 | Newest 100 logs with an ILIKE substring | 7d | logs | sorted_prefix |  |
| Q44 | 6 | sre, search, dash | T1-14 | Count of logs containing every one of several terms, in any order, last hour | 1h | logs | exact |  |
| Q33 | 7 | search | QB7 | ERROR logs with the first word extracted | 15m | logs | any_n | Q |
| Q34 | 7 | search | QB8 | ERROR logs grouped by first word | 15m | logs | exact_set | Q |
| Q35 | 7 | search | QB9 (+ QB10) | Access-log status per minute in us-east regions (rex parsing) | 15m | logs | exact_set | Q |
| Q36 | 7 | search | QB11 | Count by LOG_LEVEL parsed from JSON bodies (spath) | 15m | logs | exact_set | Q |
| Q37 | 7 | sre | T1-17 | Log patterns for a service | 7d | logs | topn_ties |  |
| Q38 | 7 | apm | T1-18 | Envoy latency (parse) | 7d | logs | exact_ordered |  |
| Q39 | 8 | search | QB12 | One ERROR log per pod, any 10 pods | 15m | logs | any_n | Q |
| Q40 | 8 | search | QB14 | Busiest pods above 1,000 logs, one sample row each | 15m | logs | topn_ties | Q |
| Q41 | 8 | apm | T1-03 | Slow operations (eventstats) | 7d | spans | exact_set_keys |  |
| Q42 | 9 | apm | A5 | Service dependency call counts (child to parent join), last hour | 1h | spans | exact_ordered |  |
| Q43 | 9 | apm | A7 | Error logs inside checkout requests, by service, one hour | 1h-inc | logs+spans | exact_set_keys |  |

### 2.1 Sources

The query set merges four sources. Where several source queries ask for the same work, one query runs and lists the
others under `covers`.

| Source | Ids | What it is |
|---|---|---|
| Persona suites | `S` (SRE, logs), `A` (developer and APM, spans), `L` (analyst, long ranges) | the questions each persona asks; 21 of them are also kept as probes in [`queries/probe/`](../queries/probe/), run on both systems in the pilot ([pilot report](pilot/pilot-report.md), E4) |
| OTel logs PPL query set v1.2 | `QA` (dashboards and alerting), `QB` (search and investigation) | 27 PPL queries over an OpenTelemetry logs mapping; 9 run as their own rows, 15 are covered by other rows, 3 are left out (section 5) |
| Engine test queries | `T1-01` to `T1-19` (the catalog's ids, not the T1 tuning tier) | PPL queries written to exercise the engine's commands |

The texts differ from their sources where the benchmark data or an engine needs it. Each catalog entry's
`source_notes` says how. The kinds of change are:

- Mapped to the benchmark schema; a 7-day window (the whole dataset) where the source has no time filter.
- `row_id` removed: no schema stores a row id, so rows with equal sort keys come in any order and the rule is
  `sorted_prefix` (section 3).
- `head` reduced to 10 in `Q25`, `Q33`, `Q39` and `Q40`.
- Literals the data does not contain replaced by pool literals (`Q32`), and a common token replaced by a phrase that
  both tokenizers split the same way (`Q27` matches `method=GET`).
- Two PPL forms that OS-OPT refuses rewritten: `match_phrase` inside `eval` in `Q25` becomes `LIKE(LOWER(body), ...)`,
  and `spath` without a path in `Q36` gets `path=LOG_LEVEL`.
- `Q38` parses the generator's key=value access lines instead of the Envoy format of its source.
- The ClickHouse row fetches sort by `(toStartOfFiveMinutes(Timestamp), Timestamp)`: ClickStack's default search order
  for its sort key, the same order as `Timestamp`.

### 2.2 Engine forms

How each kind of query is written on both systems, and why the two texts give the same answer. The pilot probes (E4)
checked each form on tier S; experiment E10 and TC-VAL-01 check every query.

| Topic | OS-OPT | ClickHouse | Why they agree |
|---|---|---|---|
| Full-text term (`Q26`, `Q29`) | `match(body, term)` (standard analyzer, lower-cased) | `hasToken(lower(Body), lower(term))`, answered by the text index | planted terms are delimited by characters both split on |
| Several terms in any order (`Q44`) | `match(body, 'a b', operator='AND')` | one `hasToken` per term, joined by `AND` | both count a row that holds every term |
| Phrase (`Q28`) | `match_phrase(body, phrase)` | `hasPhrase(lower(Body), lower(phrase))` | the same rows for single-space phrases |
| Substring (`Q30`, `Q32`) | `like(body, '%frag%')` (case-insensitive on OS-OPT) or `ilike` | `Body ILIKE '%frag%'`, the form ClickStack writes | the same rows for the ASCII pool fragments; the text index answers a LIKE only by a dictionary scan, which costs more than reading `Body` |
| Ties at a cut-off (`Q7`, `Q8`, `Q38`) | sort by count, then by name | the same | keys are ASCII keywords; source queries that group by `body` are left out (section 5) |
| Joins (`Q42`, `Q43`) | `join left = a right = b ON ... [ subsearch ]` | a join of the shard-local right side | the right side is counted per literal set (G-13); OS-OPT does not cap it, and `plugins.ppl.join.subsearch_maxout` is only recorded |
| Percentiles | `percentile` | `quantile` | both checked against an exact reference (section 3) |
| Distinct counts | `distinct_count_approx` | `uniq` | both checked against an exact reference (section 3) |
| Column order | `stats` returns aggregates before group keys | any order | every output is aliased to one name; the checker matches columns by name |
| Filters | `where` on every field (`search` cannot filter fields without an index) | `WHERE` | |
| Attributes | `` map.`key` `` (each captured key is one flat field); a key used in `stats ... by` is first named with `` eval `map.key` = map.`key` `` | `Map['key']` | only `service_name` is a top-level copy, the index sort key |
| Time buckets | `stats ... by span(timestamp, <interval>)` (`timechart` needs a field named `@timestamp`) | `toStartOfInterval` or `toStartOfFiveMinutes` | |
| Result size | every response is capped at 10,000 rows with no truncation flag | no cap | every query returns fewer than 1,000 rows on tier M, except `Q6` (exactly 1,000, `max_rows`); G-13 treats a response at the cap as truncated |

ClickHouse forms that need a note:

| PPL form | ClickHouse text | Why |
|---|---|---|
| `LIKE(LOWER(body), '%"level":"error"%') OR LIKE(LOWER(body), '%"log\_level":"error"%')` (`Q25`) | `positionCaseInsensitive()` on each literal inside `countIf` | the same case-insensitive substring test; `\_` makes LIKE match `_` literally. The generated JSON error bodies carry the level under `LOG_LEVEL`, so the second literal counts them |
| `dedup` + `head`; `eventstats` + `dedup` (`Q39`, `Q40`) | `LIMIT 1 BY`; `GROUP BY` with `min((Timestamp, ...))` | one arbitrary row per key on both; the smallest tuple keeps the row consistent |
| `patterns body` (`Q37`) | `replaceRegexpAll(Body, '[a-zA-Z0-9]+', '<*>')` | the default `simple_pattern` method replaces every run of letters and digits with `<*>` |
| `parse body '<regex>'` (`Q38`) | `extractGroups(Body, '<the same regex, groups unnamed>')` | RE2 takes no group names; the pattern is anchored and ends in `[\s\S]*`, so a match and a search take the same lines; `where method != ''` drops lines that do not match |
| `eventstats sum(...)` after `stats` (`Q41`) | `sum(...) OVER ()` over the grouped rows | eventstats adds the totals of every group before the next filter |

`Q13` (Apdex) counts server and consumer spans per service as satisfied (at most 0.5 s) or tolerating (more than
0.5 s, at most 2 s) and sorts by the rounded score, then by service. Its check compares the counts exactly and the
score within 0.0001, because ClickHouse `round` rounds a float half to even. `Q37` and `Q38` aggregate after a command
that runs on the coordinator (`patterns`, `parse`). If OS-OPT capped the rows there at `plugins.query.size_limit`,
TC-VAL-01 would report a mismatch and the query would not be scored.

## 3. Answer-equivalence rules

TC-VAL-01 applies these rules with 3 literal sets per query before any timing, and again on every load (gate G-02).
Each query names its rule in the catalog (`equivalence`). `columns` limits the comparison to the named fields.

| Rule | Definition |
|---|---|
| exact | every value equal; integers exactly |
| exact_set | the same multiset of rows; order not compared |
| exact_ordered | the same rows in the same order; ties are broken by a stated `key` that both texts return, so the order is total. With `float_abs` metrics (`Q13`), rows may differ in order only where the two values agree within the tolerance |
| exact_set_keys | the same set of group keys; each metric by its own rule |
| topn_by_approx_metric | item sets equal, except items whose exact metric is within the metric's tolerance of the cut-off value |
| topn_ties | for a text without a tie-break: rows ranked above the cut-off value are equal; rows at the cut-off value come from the same tied group; the row count is equal. With `sample_time`, each row's sample timestamp must lie in the query window, so a query that returns one sample row per group (`Q40`) may return any row of that group |
| sorted_prefix | for sorted row fetches without a tie-break: the sequence of sort-key values is equal; rows with equal keys may come in any order, and the last tied group may hold different rows of that group; every row satisfies the predicate; the row count is min(n, matching rows), and the verdict is `error` when the count query fails |
| any_n | for unsorted `head`: the row count is min(n, matching rows); every row exists in the load and satisfies the predicate (checked on the returned scalar fields, because no schema stores a row id); extracted fields equal their exact value for that row; with `distinct`, the keys are distinct; with `window_column` (`Q0`), every value lies in the execution's window |
| float_abs | absolute difference within the stated tolerance (0.0001 for `Q13`, `Q25` and `Q41`); two NULLs are equal, one NULL differs |
| float | relative difference at most 1e-9 (summation order) |
| percentile | each system's value against the exact reference of the same group: relative difference at most 10%, or the value lies between the exact quantiles at the edges of its rank band (p - w and p + w, w = min(0.01, (1 - p) / 2)); only groups with n >= 1,000 are compared, smaller groups compare `n` exactly; a NULL exact value passes only with NULL on both |
| distinct | each system's value against the exact reference: relative difference at most 2%; NULL as for percentile |

**Default functions and the exact reference.** Each system uses its default documented function: ClickHouse
`quantile` and `uniq`, OS-OPT `percentile` and `distinct_count_approx` (HyperLogLog++, as the PPL documentation
states). All four are approximate, so the systems do comparable work. The checker does not compare the two
approximations with each other. It compares each with an exact reference, computed once per load on ClickHouse from
the same data: the ClickHouse text with `quantile(` replaced by `quantileExact(` and `uniq(` by `uniqExact(`. Exact
variants are never timed. The tolerances come from the pilot (tier S): for groups with n >= 1,000 the worst relative
errors were 0.8% (p50), 1.6% (p95) and 4.9% (p99), and 1.07% for 1.5 million distinct traces. 10% covers the p99 error
with a margin for different quantile definitions (interpolating against nearest rank); 2% covers the distinct error.
Where one step of a percentile value exceeds 10% (small integer values, a sparse tail), the checker also runs the
reference at the two band edges and accepts a value between them.

A query whose answers fail its rule after one translation fix is excluded from scoring. The report keeps it with the
reason, and TC-CAP-01 lists it.

**Text search.** Planted terms and phrases are `[a-z0-9]+` tokens that do not occur in the seed vocabulary, delimited
by spaces or punctuation that the OpenSearch standard analyzer and ClickHouse's token functions both split on. OS-OPT
`match` and `match_phrase` lower-case the text, so ClickHouse matches lower-cased needles against `lower(Body)`, the
expression of its text index. TC-VAL-01 checks every term, phrase and fragment in the pools. G-19 checks before the
timed units that the text index answers the term and phrase searches.

## 4. Mixes for concurrency tests

| Mix | Queries (weight %) | Target | Test |
|---|---|---|---|
| M-SRE | Q7 30, Q11 10, Q26 10, Q2 25, Q4 10, Q10 5, Q29 10 | p99 <= 1 s, errors < 0.1% | TC-CON-01, TC-MIX-01 |
| M-APM | Q19 15, Q21 15, Q4 20, Q5 10, Q14 10, Q7 10, Q11 10, Q20 10 | p99 <= 2 s, errors < 0.1% | TC-CON-02 |
| M-MIX | Q7 21, Q11 9, Q26 6, Q2 15, Q4 12, Q10 3, Q29 6, Q19 4.5, Q21 4.5, Q5 3, Q14 3, Q20 3, Q15 5, Q17 5 | p99 <= 2 s, errors < 0.1% | TC-CON-03 |
| M-Q | Q17 11.666, Q26 5.833, Q7 5.833, Q8 11.666, Q11 5.833, Q12 5.833, Q18 5.833, Q22 5.833, Q25 5.833, Q15 5.837, Q2 2.143, Q3 4.286, Q28 2.143, Q33 2.143, Q34 2.143, Q35 4.286, Q36 2.143, Q39 2.143, Q40 2.143, Q30 2.141 | p99 <= 2 s, errors < 0.1% | TC-CON-04 |

M-Q carries the source weights of the OTel logs query set (dashboards 70%, investigation 30%), moved to the queries
that run or cover each source query and normalised.

| Dashboard (TC-DSH-01) | Panels, sent at once on each 30 s refresh | Target |
|---|---|---|
| D-OPS | Q17, Q7, Q11, Q12, Q15 | dashboard p99 <= 2 s |
| D-APM | Q19, Q21, Q14, Q7, Q20 | dashboard p99 <= 2 s |

Alert templates (TC-ALR-01, one evaluation per rule every 60 s): `Q17`, `Q26`, `Q25` and `Q15` (window only), and
`Q7` and `Q14` (one rule per service).

Arrivals are open-loop Poisson from a seeded generator. Each request draws its query by weight and its literals by the
rotation rule, so both systems get the same sequence. Each request moves its window by its per-query sequence number,
so a text rarely repeats within a step. Alert evaluations read the window that ends at their own time. Serial and
validation tests never repeat a text on a load. Each mix is scored at its target, which was fixed before any run.
Every sweep also reports the knees at 1, 5 and 10 s from the same steps. The throughput post-plan
(`plans/throughput.yaml`) uses the same mixes and arrival rule; what each of its tests sends is in
[workloads-appendix.md](workloads-appendix.md#c2-throughput-post-plan-d-71).

## 5. What is not in the workload, and why

| Item | Reason |
|---|---|
| Relevance-ranked search, highlighting, pagination; query DSL | not supported by OS-OPT, which takes PPL and SQL only |
| ClickBench queries | a web-analytics workload on its own dataset; all data here is generated |
| OTel metrics | not in the personas' first-line work |
| Non-GA ClickHouse features (for example the experimental `support_phrase_search` option of the text index) | results must describe supported configurations (G-11); the text index itself is generally available |
| Exact percentile and distinct functions as timed queries | OS-OPT has no exact variant; timing exact functions on one side only would compare different work |
| PPL `lookup`, `timechart`, SQL `MINUS`, `COUNT(*) FILTER (WHERE ...)` | fail on OS-OPT; listed in TC-CAP-01 |
| Source queries `S7`, `L5`, `QB6`, `QB13` (group, sort or dedup by `body`), `QB5` (no `head`) and `L3` | no query covers them: `body` is a high-cardinality text whose cost depends on its mapping; `QB5` with a `head` is `Q6`; `L3` reads the generator's session id, which no system loads. `QB13` stays as the TC-LIM-01 probe `LIM-DEDUPBODY` |

## 6. W2: the second workload

W2 checks that the comparison does not rest on one generator. It has its own dataset, schemas, queries and plans, and
is scored apart. It is modelled on the public description of OpenObserve's one-billion-row container-logs benchmark
([OpenObserve vs ClickHouse: One Billion Log Records](https://openobserve.ai/blog/openobserve-vs-clickhouse-one-billion-logs-benchmark/), with its
[repository](https://github.com/openobserve/openobserve-clickhouse-benchmark)): one wide table, a full-text index on
the message, indexes on three identifier columns, no index on a low-cardinality container column, and 19 queries over
the whole data range. It shares no code, schema, query text, data or vocabulary with that benchmark.

| Part | What it is |
|---|---|
| Data | `obgen w2-generate` ([generator README](../generator/README.md)): one table of Kubernetes container log lines with 27 columns (time, level, message, host, stream, namespace, pod, container, node, app and version, pod IP, trace, span and request ids, HTTP method, path, status, latency, bytes, client IP, TLS fingerprint, user and session ids, region, zone, cluster). Tiers XS 1 M, S 100 M and M 1 B rows over the same 7 days. Traffic is request-driven: traces of about 8 lines across services and pods, a span id and a request id per hop printed in the message, 12% background lines without ids, skewed apps, pods and clients, messages of about 1 KB with multi-line stack traces. Parquet with a SHA-256 manifest and `pools.json`; `obgen w2-check` fails on any value shaped like an account id, instance id, cloud host name, ARN or a non-documentation address |
| Schemas | ClickHouse [`schemas/clickhouse/w2/w2_logs.sql`](../schemas/clickhouse/w2/w2_logs.sql): MergeTree `ORDER BY timestamp`, `LowCardinality(String)` on the 12 low-cardinality strings, a text index with the `array` tokenizer on `trace_id`, `span_id` and `pod`, a `splitByNonAlpha` text index on `lower(message)`, no index on `container`, `Distributed` over the 3 nodes on `cityHash64(timestamp, pod)`. OS-OPT [`schemas/opensearch/w2/obench-w2-index.json`](../schemas/opensearch/w2/obench-w2-index.json): sorted by `timestamp`; the same three ids indexed; `message` analysed into exactly the ClickHouse tokens, with `index_options: docs` and no norms; Parquet ZSTD level 3 on the string fields; every other string doc values only |
| Queries | `queries/w2/`: `W01`-`W08` indexed counts (one trace id, one span id, a request id, a common token, and combinations with a container or a token, one pod), `W09`-`W11` aggregations over the whole range, `W12`-`W19` the newest 100 rows for each predicate of `W01`-`W08`. PPL, OpenSearch SQL and ClickHouse texts; rules `exact`, `exact_set_keys`, `topn_ties` and `sorted_prefix`. `W01R`-`W19R` are unscored companions: the same texts with a time window that holds the whole range, to show what that window costs |
| Plans | `plans/w2-{XS,S,M}.yaml`: host checks, the W2 load with its row check (G-03), storage, TC-VAL-01 and TC-VAL-02, TC-SER-02, TC-SER-01, TC-SER-04 and TC-AA-01 over `W01`-`W19` |
| Reports | the headline is the geometric mean over `W01`-`W19`; it is never pooled with W1, and W1 and W2 rounds are never merged on one page |

Fairness controls of W2, in addition to those of W1: the same kind of index (an inverted index) on the same columns on
both systems; both systems sorted by the timestamp alone, so no column but time gets a sort-key advantage; message
tokenizers proven equal on generated text, non-ASCII characters included; every query reads the whole range, so no
system gains from time pruning (TC-WIN-01 measures that in W1); both systems load the same Parquet files at the frozen
loader setting.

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

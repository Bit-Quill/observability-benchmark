# Workloads: personas, queries, equivalence rules, mixes

Query texts: [queries/catalog/](../queries/catalog/) (`sre-logs.yaml`, `apm-spans.yaml`, `analyst.yaml`), parameters
[`params.yaml`](../queries/catalog/params.yaml), mixes [`mixes.yaml`](../queries/catalog/mixes.yaml). Field names are the
`obench` naming of [data-generation.md](data-generation.md) section 4 (D-15). Each catalog entry names its probe
counterpart in [queries/probe/](../queries/probe/) (21 probes, run on both engines on tier S in the pilot,
[pilot report](pilot/pilot-report.md) E4) and uses the form that worked there; entries without a probe counterpart are
marked "not probed" and are the first ones checked in TC-VAL-01.

## 1. Personas

| Persona | Who | Typical question | Data | Windows | Latency expectation used for SLOs |
|---|---|---|---|---|---|
| SRE / on-call | engineer handling an alert | what is failing now, since when, where, show me lines | logs | 15 min - 24 h | interactive: p99 <= 1 s (M-SRE) |
| Developer / APM | service owner | which operation is slow, which release broke it, what calls what | spans + logs | 1 h - 24 h | p99 <= 2 s (M-APM) |
| Analyst / capacity | platform / FinOps | volume and latency trends, high-cardinality counts, text patterns | logs + spans | 24 h - 7 days | serial only (no SLO); a light subset is in M-MIX |

The OpenSearch observability playground example
`| where severityNumber >= 17 | stats count() as errors by resource.attributes.service.name | sort - errors`
is query S1; in the catalog it reads `| where severity_number >= 17 | stats count() as errors by service_name | sort - errors, service_name`.

## 2. Query catalog (36 queries)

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
| `like` | PPL `like()` is case-insensitive on OS-OPT | ClickHouse uses `ILIKE` (L6) |
| Full-text term | `match()` (standard analyzer, lowercasing) equals ClickHouse `hasTokenCaseInsensitive` for terms delimited by characters both split on | S3, S12 |
| Phrase | `match_phrase()` equals ClickHouse `positionCaseInsensitive() > 0` for single-space phrases | S4 |
| Ties at a cut-off | sorting by count then by the text value still gave different top-N sets on text keys (L5) | text keys sort by count, then by `min(row_id)` of the group, a number both engines compute identically (S7, A11); ASCII keyword keys sort by count, then by name (S1, L2, L9); L5 uses the count form, which has no cut-off |
| Joins | PPL `join left = a right = b ON ... [ subsearch ]` works and equalled ClickHouse on tier S (A5, A7); the right side is capped at `plugins.ppl.join.subsearch_maxout` (50,000 on the tested build) without an error | ClickHouse joins the shard-local right side (D-16); the right-side row count is checked per literal set (D-35, gate G-13) |
| Percentiles | `percentile`, `percentile_approx`, `p99` and SQL `PERCENTILE` return the same approximate values | `percentile` on OS-OPT, `quantile` on ClickHouse, both checked against an exact reference (section 3) |
| Distinct counts | `distinct_count` is approximate at high cardinality (-1.07% for 1.5M traces on tier S, exact at 17,919 on XS) | `distinct_count` on OS-OPT, `uniq` on ClickHouse, both checked against an exact reference |
| Column order | PPL `stats` returns aggregates before group-by keys | both texts alias every output to the same name; the checker matches columns by name |
| Filters | `search` cannot filter `low_cardinality`/`index: false` fields; `where` works on every field | all filters use `where` |
| Attributes | `flat_object` key access works without backticks; `lookup` against an index with `flat_object` fields fails | the attributes queries group or filter on are promoted columns (`service_name`, `service_version`, `k8s_pod_name`, `http_route`, `session_id`, `user_id`) |
| Unsupported | SQL `MINUS`, SQL `COUNT(*) FILTER (WHERE ...)`, `timechart` without a field named `@timestamp` | not used; time buckets use `stats ... by span(timestamp, <interval>)` |
| Result size | every PPL and SQL response is capped at 10,000 rows with no truncation flag (`total` = `size` = 10,000) | every catalog query returns fewer than 1,000 rows on tier M by design; gate G-13 treats a response at the cap as truncated |

## 3. Answer-equivalence rules

Applied in TC-VAL-01 with 3 literal sets per query before any timing, and again on every load (gate G-02).

| Rule | Definition |
|---|---|
| exact | every value equal; integers exactly |
| exact_set | same multiset of rows; order not compared |
| exact_ordered | same rows in the same order; ties broken by the stated `key`, which both texts return, so the order is total |
| exact_set_keys | same set of group keys; each metric by its own rule |
| topn_by_approx_metric | item sets equal except items whose exact metric is within the metric's tolerance of the cut-off value |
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
split on. OS-OPT `match`/`match_phrase` lowercase the text, so ClickHouse uses the case-insensitive functions
(`hasTokenCaseInsensitive`, `positionCaseInsensitive`, `ILIKE`). TC-VAL-01 checks every term, phrase and fragment in
the pools.

## 4. Mixes for concurrency tests

| Mix | Queries (weight %) | SLO | Test |
|---|---|---|---|
| M-SRE | S1 15, S2 10, S3 10, S5 15, S6 10, S9 15, S10 10, S11 5, S12 10 | p99 <= 1 s, errors < 0.1% | TC-CON-01, TC-MIX-01 |
| M-APM | A1 15, A2 15, A3 20, A4 10, A6 10, A8 10, A9 10, A12 10 | p99 <= 2 s | TC-CON-02 |
| M-MIX | 60% M-SRE, 30% M-APM, 10% L4 + L12 | p99 <= 2 s | TC-CON-03 |

Arrivals are open-loop Poisson with a seeded generator; each request draws its query by weight and its literals by
the rotation rule, the same sequence on both engines. The SLOs are proposals for review; they decide only where the
"max rate at SLO" is read, every step is published.

## 5. What is not in the workload, and why

| Item | Reason |
|---|---|
| Relevance-ranked search, highlighting, pagination | not supported by OS-OPT |
| DSL queries | not supported by OS-OPT (PPL and SQL only) |
| ClickBench queries | web-analytics workload on its own dataset; all data here is generated (D-13, Q-10) |
| Metrics (OTel metrics) | not in personas' first-line workflows; optional later |
| Queries or tables using non-GA ClickHouse features (e.g. a text index if it is not `Production` tier in 26.10) | results must describe supported configurations (G-11); the pilot tables and query settings use only `Production`-tier settings (pilot E7) |
| Exact percentile and distinct functions as timed queries | no exact variant was found on OS-OPT (pilot E4, Q-18); timing exact functions on one side only would compare different work |
| PPL `lookup`, `timechart`, SQL `MINUS`, `FILTER (WHERE ...)` | fail on OS-OPT as tested (pilot E4); listed in TC-CAP-01 |

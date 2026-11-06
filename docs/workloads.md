# Workloads: personas, queries, equivalence rules, mixes

Query texts: [queries/catalog/](../queries/catalog/) (`sre-logs.yaml`, `apm-spans.yaml`, `analyst.yaml`), parameters
[`params.yaml`](../queries/catalog/params.yaml), mixes [`mixes.yaml`](../queries/catalog/mixes.yaml). Per-engine status of
each text (works / fails with reason) comes from the pilot probe set `queries/probe/` `[PILOT E4, E7]`.

## 1. Personas

| Persona | Who | Typical question | Data | Windows | Latency expectation used for SLOs |
|---|---|---|---|---|---|
| SRE / on-call | engineer handling an alert | what is failing now, since when, where, show me lines | logs | 15 min - 24 h | interactive: p99 <= 1 s (M-SRE) |
| Developer / APM | service owner | which operation is slow, which release broke it, what calls what | spans + logs | 1 h - 24 h | p99 <= 2 s (M-APM) |
| Analyst / capacity | platform / FinOps | volume and latency trends, high-cardinality counts, text patterns | logs + spans | 24 h - 7 days | serial only (no SLO); a light subset is in M-MIX |

The OpenSearch observability playground example
`| where severityNumber >= 17 | stats count() as errors by resource.attributes.service.name | sort - errors`
on `logs-otel-v1*` is query S1; the catalog uses the same naming style (D-15).

## 2. Query catalog (36 queries)

Selectivity classes: **point** (< 1k rows match), **low** (< 0.1% of the window), **medium** (0.1-5%), **high** (> 5% or full window).
Windows end at the fixed dataset end `2026-01-08T00:00:00Z` minus a rotated offset (`params.yaml`).

| ID | Persona | Title | Window | Class | Shape | Rule | Mix | OS SQL |
|---|---|---|---|---|---|---|---|---|
| S1 | SRE | Errors by service | 1h | medium | filter + group | exact_set | SRE, MIX | yes |
| S2 | SRE | Error timeline of one service, 1-min buckets | 6h | low | time bucket | exact_ordered | SRE, MIX | |
| S3 | SRE | Count of a full-text term | 1h | low-medium | full-text count | exact | SRE, MIX | |
| S4 | SRE | Newest 100 logs matching a phrase | 24h | low | phrase + sort + limit | exact_ordered | | |
| S5 | SRE | Tail: newest 100 WARN+ logs of a service | 15m | low | filter + sort + limit | exact_ordered | SRE, MIX | |
| S6 | SRE | All logs of one trace | 24h | point | point lookup | exact_ordered | SRE, MIX | |
| S7 | SRE | Top 10 error messages of a service | 24h | low | group by text, top-N | topn_tie_aware | | yes |
| S8 | SRE | Distinct pods with errors per service | 24h | medium | distinct count | distinct_small | | yes |
| S9 | SRE | Severity counts of a service | 15m | low | small group | exact_set | SRE, MIX | yes |
| S10 | SRE | Newest 100 logs of a pod | 15m | point | filter on resource attr + sort | exact_ordered | SRE, MIX | |
| S11 | SRE | Log rate per pod, 1-min buckets | 1h | low | 2-key time bucket | exact_set | SRE, MIX | |
| S12 | SRE | Term trend in a service, 5-min buckets | 24h | low | full-text + bucket | exact_ordered | SRE, MIX | |
| A1 | APM | p50/p95/p99 by service and span name | 1h | high | percentiles | percentile | APM, MIX | yes |
| A2 | APM | RED per service, 5-min buckets | 24h | high | bucket + count + percentile | percentile | APM, MIX | |
| A3 | APM | Trace waterfall | 24h | point | point lookup | exact_ordered | APM, MIX | |
| A4 | APM | Slowest 100 root spans of an endpoint | 24h | low | sort by duration + limit | exact_ordered | APM, MIX | |
| A5 | APM | Service dependency edges (self-join) | 1h | high | join | exact_set | | |
| A6 | APM | Error rate by service.version | 24h | medium | conditional count | exact | APM, MIX | yes |
| A7 | APM | Error logs joined to root spans, by endpoint | 1h | medium | cross-signal join | exact + distinct_small | | |
| A8 | APM | Span count by kind and service | 1h | high | small group | exact_set | APM, MIX | yes |
| A9 | APM | Slow requests of an endpoint per minute | 6h | low | numeric filter + bucket | exact_ordered | APM, MIX | |
| A10 | APM | Top 10 span names by p99 | 24h | medium | percentile + top-N | topn_by_approx_metric | | |
| A11 | APM | Top 10 status messages of error spans | 24h | low | group by text, top-N | topn_tie_aware | | |
| A12 | APM | Distinct traces per service | 1h | high | high-cardinality distinct | distinct_large | APM, MIX | yes |
| L1 | Analyst | Hourly log volume by service | 7d | high | bucket, full window | exact_set | | |
| L2 | Analyst | Top 20 routes with count and p99 | 7d | medium | top-N + percentile | topn_tie_aware + percentile | | yes |
| L3 | Analyst | Daily distinct sessions | 7d | medium | high-cardinality distinct | distinct_large | | |
| L4 | Analyst | Severity per service per day | 7d | high | 3-key group, full window | exact_set | MIX | |
| L5 | Analyst | Count of rare messages | 24h | medium | two-level aggregation | exact | | |
| L6 | Analyst | LIKE on body, by service | 24h | medium | substring scan | exact_set | | |
| L7 | Analyst | Regex on body | 24h | medium | regex scan | exact | | |
| L8 | Analyst | Daily count and mean duration by service | 7d | high | bucket + avg | float | | |
| L9 | Analyst | Top 20 pods by error count | 7d | medium | top-N | topn_tie_aware | | |
| L10 | Analyst | Hourly p99 of one endpoint | 7d | low | bucket + percentile | percentile | | |
| L11 | Analyst | Daily distinct traces | 7d | high | high-cardinality distinct | distinct_large | | |
| L12 | Analyst | Total and error count over 7 days | 7d | high | full scan, tiny result | exact | MIX | yes |

Probe ids S1-S8, A1-A7, L1-L6 (the pilot probe set) keep their meaning; L5 is the count form of "rare messages" (PPL `rare` returns
arbitrary rows among ties); A7 is the logs-to-traces join.

## 3. Answer-equivalence rules

Applied in TC-VAL-01 with 3 literal sets per query before any timing, and again on every load (gate G-02).

| Rule | Definition |
|---|---|
| exact | every value equal; integers exactly |
| exact_set | same multiset of rows; order not compared |
| exact_ordered | same rows in the same order; ties broken by the stated `key` (`row_id`, `SpanId`) on both sides, so the order is total |
| exact_set_keys | same set of group keys; each metric by its own rule |
| topn_tie_aware | same metric sequence; item sets equal except among items tied at the cut-off value |
| topn_by_approx_metric | item sets equal except items whose metric is within the metric's tolerance of the cut-off value |
| float | relative difference <= 1e-9 (summation order) |
| percentile | relative difference <= 5% per value, or <= 1 ms absolute when the value is below 20 ms `[PILOT E4]` (default approximate percentiles of the two engines can differ by up to 50%, so the tolerance is fixed after the pilot measures both implementations against exact values) |
| distinct_small | cardinality < 10,000: exact expected; tolerance 0.5% `[PILOT E4]` |
| distinct_large | relative difference <= 2% (approximate distinct counts carry a few percent of error and can swap ranks of close groups); if PPL `distinct_count` is exact on OS-OPT, CH uses `uniqExact` instead of `uniq` (same exactness class on both sides, D-25) `[PILOT E4]` |

Function choices on CH (T0): `quantileTDigest` for percentiles (deterministic merge, documented), `uniq` for
approximate distinct, `uniqExact` where the rule is exact. A query whose answers fail the rule after one translation fix
is excluded from scoring, kept in the report with the reason, and counted in TC-CAP-01.

Text-search equivalence: planted terms and phrases are lowercase `[a-z0-9]+` tokens that appear only in lowercase, so
the OpenSearch analyzer (lowercasing) and ClickHouse `hasToken` (case-sensitive, splits on non-alphanumerics) select the
same rows; phrases use `hasToken` on both words plus `position()` on CH and `match_phrase` on OS, because differing tokenizers otherwise select different rows.
TC-VAL-01 checks this on every term in the pool.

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
| Queries using non-GA ClickHouse features (e.g. a text index if it is not `Production` tier in 26.10) | results must describe supported configurations (G-11) `[PILOT E7]` |

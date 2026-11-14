# MOCKUP - SYNTHETIC DATA

> **This is a mock whitepaper.** It shows the structure, tone and level of detail of the planned paper. Every result
> number below is synthetic, taken from the mock report (`mockups/report/index.html`, generator seed 20261106), and
> marked `[SYN]`. Nothing here is a measurement or a finding about either product.

# Observability on the same hardware: Amazon OpenSearch Service with the Optimized engine and open-source ClickHouse

## Abstract

We compared Amazon OpenSearch Service with the Optimized engine for log analytics (OpenSearch 3.7) and open-source
ClickHouse (v26.10.2.103-stable) on equal hardware: three data nodes with 16 vCPU and 128 GiB each and identical gp3
volumes, in one AWS Availability Zone. The workload is 43 queries over 1 billion generated log records and 1 billion
spans: 36 for three observability personas and 27 from an independently written OTel logs dashboard and investigation
query set, run as written. It also covers bulk ingest, storage, sustained throughput, dashboards, alert rules,
freshness and isolation tests. Each
system ran in its documented baseline configuration and, separately, with equal-effort tuning. Across the 43 queries
the geometric mean of hot-latency ratios (OpenSearch/ClickHouse) was 1.19 [SYN] (95% CI 1.18-1.20 [SYN]); 17 [SYN]
queries had lower latency on OpenSearch, 32 [SYN] on ClickHouse, and 14 [SYN] showed no measurable difference. We report
per-query results, cost at on-demand list prices, and the conditions under which these results hold. The results are
specific to this benchmark and are not generalisations about either product.

## 1. Why this benchmark

Teams choosing a log and trace analytics store ask three questions: how fast are the queries their on-call engineers
and developers run, how much load can the store take at an interactive latency target, and what does it cost. Public
comparisons often differ in hardware, data, query semantics or timing method. This study fixes those variables and
publishes everything needed to repeat it.

## 2. Systems and setup

| | Amazon OpenSearch Service, Optimized engine | ClickHouse (open source) |
|---|---|---|
| Version | OpenSearch_3.7, engine mode OPTIMIZED, use case OBSERVABILITY; service software version recorded and frozen | v26.10.2.103-stable, commit c6428eb, official arm64 release, unmodified |
| Data nodes | 3 x or2.4xlarge.search, plus 3 dedicated cluster-manager nodes | 3 x r8g.4xlarge |
| Storage per node | gp3 1,000 GB, 6,000 IOPS, 500 MiB/s | same |
| Layout | settings of the AWS OpenTelemetry index templates (sort by service and time, bloom filter on trace id) with underscore field names; 3 primary shards, 0 replicas (data persisted to S3 by OR instances) | OpenTelemetry Collector exporter tables with the same promoted columns; 3 shards behind a Distributed table, no replication |
| Access | VPC endpoint, HTTPS, IAM (SigV4) | private IP, HTTPS, password |
| Region | us-west-2, one AZ | same AZ |

What is not equal, and stated with every result: the durability model (S3-backed copy vs one EBS copy), the dedicated
cluster-manager nodes, managed-service settings that cannot be inspected, network placement, and price.

The AWS templates use the dotted field name `service.name` as an index sort key. On the tested service software
version, indices created from the templates verbatim lost primary shards during bulk load, so the measured indices use
the same settings with underscore field names. Each run re-tests the verbatim templates, and the
paper states the result [SYN].

## 3. Data

All data was generated. A seed was captured from the OpenTelemetry Demo (Astronomy Shop 3.1.0) under its Locust load
generator, and a deterministic generator (`obgen`) amplified it to 1 billion log records and 1 billion spans over a
fixed 7-day window, with more pods and hosts and five scripted incidents (an error burst, a latency spike, a bad
release, a crash-looping pod and a noisy logger). Both systems loaded the same Parquet files; row counts and checksums
were verified equal on both before any query was timed.

## 4. Method

| Item | Rule |
|---|---|
| Queries | 63: 36 for three personas (SRE, APM, analyst) and 27 from an OTel logs query set run as written on its own index mapping; PPL for OpenSearch and SQL for ClickHouse; answers compared under stated rules before timing. Every query except one fetch query returns fewer than 1,000 rows, below OpenSearch's 10,000-row result cap |
| Answer gate | counts, sums, top-N lists and joins exact (ties broken by a key both systems return, or compared tie-aware where the query text has no tie-break); averages within 1e-9; percentiles and distinct counts use each system's default approximate function and must lie within 10% (percentiles, groups with at least 1,000 values) or 2% (distinct counts) of an exact reference computed on the same data. The exact functions were not timed |
| Latency | client-measured round trip, the only timing source both systems share; 10 recorded warm-up runs, then up to 20 hot runs with changing filter values or time windows. First-run latency: the first execution with new filter values after each fresh load, no cache clearing on either side |
| Rounds | 3, each on a fresh load; hierarchical bootstrap 95% CIs; a difference is reported only if its CI excludes 1 and it exceeds max(5%, twice the round-to-round spread, the measured back-to-back drift) |
| Throughput | open-loop rate sweeps for four query mixes; maximum rate at p99 <= 1 s (SRE) or <= 2 s (APM, mixed, logs query set); dashboards (all panels at once every 30 s) and alert rules (every rule once a minute) at growing counts. After each round's other tests, on the same load: the mixed sweep repeated while a steady ingest writes at 25%, 50% and 75% of the lower ingest rate (the same rows per second on both), each mix held for 20 minutes at its maximum rate, and each sweep continued past the latency target to the peak rate |
| Cost | us-west-2 on-demand list prices dated 2026-11-06; data nodes, cluster managers, storage; client hosts excluded |

## 5. Results [SYN]

### 5.1 Query latency

| Suite | Queries | Lower latency on OpenSearch | Lower latency on ClickHouse | No measurable difference |
|---|---|---|---|---|
| SRE (S) | 12 | 3 [SYN] | 6 [SYN] | 3 [SYN] |
| APM (A) | 12 | 4 [SYN] | 6 [SYN] | 2 [SYN] |
| Analyst (L) | 12 | 3 [SYN] | 6 [SYN] | 3 [SYN] |
| Logs query set (Q) | 27 | 7 [SYN] | 14 [SYN] | 6 [SYN] |
| All | 63 | 17 [SYN] | 32 [SYN] | 14 [SYN] |

Per-query results, texts and per-round numbers are in the report's drill-in panels.

### 5.2 Throughput at a latency target

| Mix | SLO | OpenSearch (req/s) | ClickHouse (req/s) |
|---|---|---|---|
| M-SRE | p99 <= 1 s | 255 [SYN] | 55.1 [SYN] |
| M-APM | p99 <= 2 s | 310 [SYN] | 270 [SYN] |
| M-MIX | p99 <= 2 s | 44.6 [SYN] | 60.6 [SYN] |
| M-Q | p99 <= 2 s | 38.2 [SYN] | 71.4 [SYN] |
| Dashboards (users at dashboard p99 <= 2 s) | | 50 [SYN] | 200 [SYN] |
| Alert rules (rules/min at p99 <= 2 s, none missed) | | 4,000 [SYN] | 16,000 [SYN] |

### 5.3 Throughput while writing, sustained and peak [SYN]

Maximum mixed-workload rate at p99 <= 2 s while both systems ingest the same number of rows per second (0% is the
sweep of 5.2):

| Write rate (share of the lower bulk ingest rate) | OpenSearch (req/s) | ClickHouse (req/s) |
|---|---|---|
| 0 (no writes) | 44.6 [SYN] | 60.6 [SYN] |
| 188k rows/s (25%) [SYN] | 38.7 [SYN] | 54.2 [SYN] |
| 375k rows/s (50%) [SYN] | 30.0 [SYN] | 44.7 [SYN] |
| 563k rows/s (75%) [SYN] | 19.8 [SYN] | 33.7 [SYN] |

Short-step maximum (5.2), the highest rate held for 20 minutes with every 5-minute window inside the target, and the
peak achieved rate without a latency target:

| Mix | OpenSearch: 3-min step / 20-min hold / peak (req/s) | ClickHouse: 3-min step / 20-min hold / peak (req/s) |
|---|---|---|
| M-SRE | 255 / 207 / 399 [SYN] | 55.1 / 49.6 / 74.1 [SYN] |
| M-APM | 310 / 310 / 432 [SYN] | 270 / 270 / 428 [SYN] |
| M-MIX | 44.6 / 44.6 / 62.8 [SYN] | 60.6 / 60.6 / 103 [SYN] |
| M-Q | 38.2 / 38.2 / 67.5 [SYN] | 71.4 / 57.8 / 116 [SYN] |

At the peak, p99 was 2.9-15.6 s on OpenSearch and 5.6-17.7 s on ClickHouse, with errors below 1% [SYN]. These tests
ran after each round's other tests, on the same load, in the same order on both systems.

### 5.4 Ingest, storage and freshness

| Metric | OpenSearch | ClickHouse |
|---|---|---|
| Bulk ingest, mean of 3 loads | 1.20M rows/s [SYN] | 0.75M rows/s [SYN] |
| Bytes per row on disk | 97.3 [SYN] | 23.5 [SYN] |
| Freshness lag p50 / p99 | 12.1 s / 17.1 s [SYN] (refresh interval >= 10 s by design) | 1.8 s / 2.3 s [SYN] |

### 5.5 Cost

| | OpenSearch | ClickHouse |
|---|---|---|
| System under test, $/h (on-demand list, us-west-2) | $5.94 (estimate) | $3.29 (estimate) |
| M-SRE queries per dollar at SLO | 154,345 [SYN] | 65,477 [SYN] |
| M-MIX queries per dollar at SLO | 27,050 [SYN] | 71,966 [SYN] |
| Ingest $ per billion rows | $1.37 [SYN] | $1.12 [SYN] |

The hardware is the same; the hourly price differs because one is a managed service (including cluster-manager nodes
and S3-backed storage) and the other is self-managed EC2. Operational effort is not priced.

## 6. Discussion

The final paper discusses, per persona, which query shapes favoured which system and why, using engine telemetry
(CPU, bytes read, rows examined) rather than speculation, and states where a result depends on a configuration choice
(e.g. sort order, shard count, refresh interval).

## 7. Limitations

- One hardware size, one cluster size (3 nodes), one region and AZ; results may differ at other scales.
- Generated data; real workloads have other value distributions and attribute sets.
- The managed service's software version was frozen for the runs; later versions may behave differently.
- Cold-start latency was not measured. On the tested service software, a rolling reboot of the OpenSearch data nodes stopped after the first node, so neither system got a cold test; first-run latency is the only measure that is not hot.
- Percentiles and distinct counts are approximate on both systems; answers were checked against exact values within the stated tolerances.
- Tuning was time-boxed and limited to documented, generally available settings on both sides.
- The throughput-while-writing, 20-minute hold and peak tests ran after each round's other tests, on data that had served those tests; the write levels are shares of the slower system's ingest rate, so the faster system was never tested at its own maximum ingest while serving reads.

## 8. Reproducibility

The repository holds the generator and seed, schemas, query catalog with equivalence rules, harness, infrastructure
code, version lock files with the ClickHouse tag and commit and the OpenSearch service software version, and run
instructions. A fresh deployment from the package reproduced the headline round inside its confidence intervals
[SYN].

## 9. References

1. Amazon OpenSearch Service Developer Guide: Optimized engine for log analytics (optimized-log-analytics), accessed 2026-11-06.
2. AWS Big Data Blog, "Run log analytics for a fraction of the cost..." (2026-07-01).
3. ClickBench, a public benchmark published by ClickHouse that includes OpenSearch and Elasticsearch: https://benchmark.clickhouse.com/ (cited by URL; its data and queries were not used here).
4. ClickHouse release v26.10.2.103-stable: https://github.com/ClickHouse/ClickHouse/releases/tag/v26.10.2.103-stable
5. OpenTelemetry Demo: https://github.com/open-telemetry/opentelemetry-demo
6. OpenTelemetry Collector Contrib, ClickHouse exporter: https://github.com/open-telemetry/opentelemetry-collector-contrib

# Pilot report

The functional pilot ran before the benchmark harness existed. It recorded no performance numbers. It checked that
both systems can be provisioned, loaded with the same generated data and queried, and it recorded what each system
supports. This page keeps the findings that explain choices of the [test plan](../test-plan.md), by experiment id. The
pilot ran OpenSearch 3.7 with the Optimized engine on a small domain and ClickHouse on one host, on early versions of
tiers XS and S; the scripts are in `infra/pilot/`.

## E1 OS-OPT domain

- `AutoSoftwareUpdateEnabled=false` is accepted at domain creation, so the service software can be pinned and checked
  per unit (G-01).
- The nodes report their processor count, memory and heap, but `os.arch`, `os.name` and the JVM version are masked.
  The CPU generation of OR2 cannot be read from the cluster, so the report calls it "assumed".
- Defaults that matter for the answers (`_cluster/settings?include_defaults`): `analytics.shard_bucket_oversampling_factor`
  1.5, `plugins.query.size_limit` 10,000, `plugins.ppl.join.subsearch_maxout` 50,000, `plugins.ppl.query.timeout`
  300 s. The service refuses changes to them (HTTP 401), so the benchmark records them (G-14) and checks answers
  against them (G-13).

## E2 Schema

- Indices are created in the composite format: Parquet primary, Lucene secondary, remote store on. Default Parquet
  compression is `LZ4_RAW`.
- Accepted: `refresh_interval` 5 s, 10 s and -1; `text` with a `keyword` sub-field; `match_only_text`; `keyword` with
  `index: false`.
- Refused, with the error text recorded: a numeric field with `index: true`, a `keyword` with `doc_values: false`,
  `geo_point`, an index sort on a `text` field, and a Parquet compression list that names a field not in the mapping.
  These limits bound the T1 candidates ([test plan section 6](../test-plan.md#6-tuning-tiers)).
- `_cat/indices` gives one `store.size` per index, with no split into Parquet and Lucene; remote storage is visible
  only in the CloudWatch `RemoteStorageUsedSpace` metric. `GET /<index>/_count` is not supported, so the row check
  runs in PPL `stats` (G-03).

## Index sort bug (AWS OTel templates)

Indices created from the AWS-documented OpenTelemetry templates went red during bulk load. One or more primaries
failed on refresh with `Streaming merge failed: Sort column 'service.name' not found in file ...` and stayed
unassigned. PPL `stats count()` on the red index returned the rows of the surviving shards without an error or a
partial-result flag.

The failure depended on the data: the templates' two-field sort on the dotted `service.name` failed on the repro data
set in 3 of 3 runs. The same sort on the underscore name `service_name` loaded the repro set and tier S without a
failure. So:

- the benchmark indexes use underscore field names;
- every W1 run re-tests the unmodified templates on the build under test with the repro data set (G-15);
- cluster health is checked before and after every phase, because a red index can answer without an error (G-04).

The repro data set is kept under the data bucket prefix `samples/v3/XS-sortbug-repro`; the campaign specs pin it by
its manifest hash.

## E3 Ingest

- Canonical Parquet converted to NDJSON `_bulk` bodies of up to 10 MB loaded tier S with 0 retries and 0 item errors.
- Row counts and value totals were equal on OS-OPT (PPL), ClickHouse and the manifest, which is the basis of the row
  check (G-03).

## E4 Queries

- Most probe queries matched on both engines. The differences had understood reasons: approximate percentiles on
  OS-OPT, ties at a `LIMIT`, and a case-insensitive PPL `like` (matched with ClickHouse `ILIKE`). These led to the
  equivalence rules of [workloads](../workloads.md) section 3.
- `percentile` and `distinct_count` are approximate on OS-OPT; no exact variant was found. The answer check compares
  them with an exact ClickHouse reference.
- Every PPL and SQL result is capped at 10,000 rows with no truncation flag (G-13).
- PPL responses carry no server-side timing, so client round-trip time is the only latency source.
- Features that failed (the basis of TC-CAP-01): `timechart` without `@timestamp`, `lookup` against an index with
  `flat_object` fields, SQL `MINUS`, SQL `COUNT(*) FILTER (WHERE ...)`, and a `search` filter on a field with
  `index: false` (use `where`).

## E5 Cache and cold protocol

- OS-OPT: `POST /_cache/clear` returns HTTP 401, `RESTART_SEARCH_PROCESS` fails validation, and `REBOOT_NODE` failed
  pre-validation on a domain with 0 replicas. No user-facing operation clears the block cache or the DataFusion
  caches. Repeating a query moved no cache counter in `_nodes/stats`.
- ClickHouse: `SYSTEM DROP ... CACHE` works for every in-process cache; a restart with the page cache dropped gives a
  cold read. `use_query_condition_cache` is on by default (Production tier).
- So no symmetric cold protocol exists through public APIs. The plan's cold test needs a separate 1-replica domain
  and gate G-16, and timed texts are unique on their load so caches cannot answer them
  ([test plan section 8](../test-plan.md#8-cache-warm-up-and-temperature-protocol)).

## E6 Data

- OpenTelemetry Demo 3.1.0 runs on arm64 (all 22 containers) and gives a realistic but small seed: about 19
  services, 135 distinct (service, span name) pairs and about 3,100 log body templates in a 200-user, 10-minute
  capture.
- Severity text is inconsistent across SDKs (`INFO`, `info`, `Information`, empty), so queries filter on the severity
  number.
- Demo errors are rare (0.1-0.3% of spans), so the generator scripts incidents for the error and latency signal.
- `obgen` output is byte-identical for any worker count (checked on XS, a 2 M-row slice and tier S).

## E7 ClickHouse

- The official release assets install unmodified after a SHA-512 check.
- Every setting and MergeTree setting the load and the queries use is `Production` tier. Release 26.10 lists
  Experimental, Beta and PrivatePreview settings beside the Production ones, so every run checks the tier of every
  non-default setting (G-11).

## E8 Telemetry

- `_nodes/stats` at 1 Hz works and gives CPU, heap, GC, thread pools (including `analytics_reduce` and
  `sql-worker`), disk IO and breakers.
- CloudWatch has per-node metrics (dimension `NodeId`), including `CPUUtilization`, `JVMMemoryPressure`,
  `NativeMemoryPressure`, `IopsThrottle` and `ThroughputThrottle`, and domain metrics such as `PPLRequestCount`.
  The harness pulls them per minute.

## E9 Teardown

- The domain and the hosts are deleted first; the security groups only after the domain's network interfaces are
  released. The teardown scripts follow that order.

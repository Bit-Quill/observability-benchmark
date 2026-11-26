# obgen: deterministic OpenTelemetry logs and spans generator

`obgen` turns a short capture of the [OpenTelemetry Demo](https://github.com/open-telemetry/opentelemetry-demo)
(Apache-2.0) into benchmark datasets of any size. The same seed directory, tier and seed integer always give the
same bytes, whatever the number of workers. Status: v0.3.0 (specification: [docs/data-generation.md](../docs/data-generation.md) section 3).

## Pipeline

1. **Capture** (`infra/pilot/demo-capture.sh`): run the demo with its Locust load generator at a fixed user count
   and write OTLP JSON with the collector `file` exporter.
2. **Scrub** (`obgen scrub-capture`): copy the capture with every value that describes the capture host (account,
   instance, host name, containers, kernel build, private addresses) replaced by a fixed placeholder or a value of the
   same shape (docs/data-generation.md section 3.5); the copy is what is stored and seeded from.
3. **Seed** (`obgen seed`): parse the capture, drop the first 120 s and last 30 s, keep complete traces only
   (exactly one root span), and write normalised seed tables:
   `seed_spans.parquet` (one row per span, grouped by trace = *unit*, offsets relative to the trace start),
   `seed_logs.parquet` (linked to a unit and span, or standalone), `seed_resources.json`, `seed_meta.json`
   (input SHA-256s, high-cardinality attribute keys) and `seed_stats.json` (descriptive statistics).
4. **Generate** (`obgen generate`): amplify the seed into canonical Parquet (zstd level 3), fixed rows per file,
   rows in ascending time order, with a `manifest.json` holding per-file SHA-256, row-id ranges and engine-portable
   checksums.
5. **Check** (`obgen check`): re-read the dataset, verify the manifest, time order, invariants I-1 to I-6 and the
   identity rules (I-7), measure
   the planted text pools, and write `pools.json` (the query catalog's literal pools) and `check.json`.

## How amplification works

* A **trace instance** `i` picks seed unit `khash(k_unit, i) mod units` and gets a start time from the inverse CDF
  of a diurnal rate curve (peak 15:00 UTC, trough 03:00 UTC, ±50 %) over a fixed window
  (`end` = 2026-01-08T00:00:00Z, 7 days). It emits every span of the unit and every log linked to it.
* **IDs** are keyed hashes: `trace_id = hex(khash(k_hi, i) ‖ khash(k_lo, i))`, `span_id = hex(khash(k_span, i, local))`,
  parent links resolve inside the instance. Keys are BLAKE2b-derived from the seed integer; the mixer is SplitMix64.
* **Resources** are rewritten per service into `replicas` pods spread over `nodes` hosts (`k8s.pod.name`,
  `host.name`, `service.version`, ...). Attribute keys that look like identifiers in the seed (distinct/occurrences
  > 0.3) get per-instance values. `session_id` (4 traces per session) and `user_id` (log-uniform draw from a
  population of `users`) are added as promoted columns.
* **Logs** come from three streams: logs of kept traces; logs of *sampled-out* traces (same per-trace structure,
  fresh trace ids, no span rows, as with head or tail sampling); and standalone seed logs at their seed share.
* **Scripted incidents** (relative to the window end, see `INCIDENTS` in `obgen/gen.py`): INC1 payment error burst
  (E-50 min to E-35 min, 40 % of payment spans fail, logs become `ERROR` with a fixed message), INC2
  product-catalog latency ×6 (E-3 h to E-2.5 h), INC3 bad cart release `3.1.0-r2` (E-30 h to E-26 h, 8 % errors).
* **Log bodies** (v0.2.0) come in four formats: key=value access lines, two JSON styles and plain text, with planted
  terms, phrases, LIKE fragments and regex tokens at fixed rates; logs carry the suite Q columns `cluster_region`,
  `logtype` and `http_status`, and whole-millisecond timestamps. Pods churn (log-normal lifetimes).
* **Row identity and order**: `row_id` is the global row position per signal and rows are in timestamp order. The
  time axis is cut into fixed slices; a slice is a pure function of its bounds, a counting pass fixes each row's
  position, and a file is assembled from the slices it overlaps. Hence identical bytes for any worker count.

## Tiers

| Tier | Spans target | Logs target | Rows/file | Pods/service | Hosts | Users | Where |
|---|---|---|---|---|---|---|---|
| XS | 10 M | 10 M | 1 M | 8 | 24 | 200 k | `samples/v4/XS.*.json` (after the first build), data in `s3://<bucket>/datasets/v4/XS/42/` |
| S | 100 M | 100 M | 1 M | 16 | 48 | 1 M | `samples/v4/S.*.json` (after the first build), data in `s3://<bucket>/datasets/v4/S/42/` |
| M | 1 B | 1 B | 10 M | 32 | 96 | 5 M | `samples/M.*.json`, data in `s3://<bucket>/datasets/v3/M/42/` |
| XS-sortbug-repro | 100 k | 100 k | 100 k | 4 | 8 | 5 k | the G-15 sample (50-user seed), `s3://<bucket>/samples/v3/XS-sortbug-repro/` |

Actual row counts differ slightly from the targets because traces are emitted whole. The volumes are those of D-123
(2026-11-18). Before it, XS had 100 k and S 10 M rows per signal (XS-sortbug-repro keeps that XS definition); those
builds stay under `datasets/v3/XS/42/` and `datasets/v3/S/42/`, described by `samples/xs/` and `samples/S.*.json`,
for the campaigns that ran on them.

## W2: a second workload (`obgen/w2.py`)

W2 is a second, independent dataset so that results do not rest on one generator: one table of Kubernetes container
log lines with 27 columns (time, level, message, host, stream, namespace, pod, container, node, app and version
labels, pod IP, trace, span and request ids, HTTP method, path, status, latency, bytes, client IP, a TLS fingerprint,
user and session ids, region, zone, cluster). It needs no seed capture. W2 is modelled on the public description of
a one-billion-log container-logs benchmark (its table shape, index choices and query shapes); it shares no code,
schema, query text, data or vocabulary with that benchmark.

* Every value of row `i` is a keyed hash of (seed, `i`), so the bytes are the same for any number of workers and any
  file split; rows are in ascending time over the 7 days ending at 2026-01-08T00:00:00Z (a day/night rate curve).
* Tiers: XS 1M, S 100M, M 1B rows (`TIERS` in `obgen/w2.py`). Output: `w2/part-NNNNNN.parquet` (zstd), a
  `manifest.json` (SHA-256, rows, row-id range and first/last time per file; checksums over the row ids and the
  message bytes; the shape counts) and `pools.json` (the literal lists of the W2 queries, each element with its row
  count where the generator knows it).
* Traffic (D-348): rows come in bursts of 256; every trace lives inside one burst, so its lines are close in time and
  interleaved with other traces. 12% of the rows are background lines (probes, GC, metrics scrapes, pool stats, config
  reloads, job runs) with no trace, span or request id. The other rows belong to traces of skewed size (mean about 8
  lines, up to 128) that enter by an edge app and visit further services; each visit (hop) is one pod with its own
  span id and request id, shared by its lines (about 3), and its first line is the hop's access line (written by the
  pod's mesh proxy where the app has one). Request-scoped lines print the trace, span and request ids as whole tokens.
* Skew: apps (32, each in one of 16 namespaces), pods inside an app, users, their home clients and the client libraries
  (TLS fingerprint and user agent) follow power laws; the container is the app's main container, its mesh proxy or
  its metrics agent; region, zone and cluster follow the node; a session is one 30-minute visit of a user.
* Message text: our own line shapes of varied length (mean about 1.07 KB): proxy and server access lines, structured
  JSON app lines with request payloads, handler, SQL debug and outbound-call lines, rejected and failed requests, and
  background lines; 75% of failed requests and every failed job carry a multi-line stack trace (joined with newlines,
  capped at 16 KB); 1% of the lines hold non-ASCII text, so the tokenizer check covers non-ASCII bytes.
* No real account ids, host names, internal addresses or instance ids: hosts are under `.k8s.example`; nodes are in
  the RFC 5737 range 192.0.2.0/24, pods and clients in the RFC 2544 benchmarking block 198.18/15 (D-349).
  `obgen w2-check` fails on a twelve-digit number, an instance id, a cloud host name, an ARN or any IPv4 address
  outside those ranges in any string column or pool, and on an empty pool element.

```
python -m obgen.cli w2-generate --out OUT --tier S --seed 42 --workers 16
python -m obgen.cli w2-check --dir OUT --workers 16
```

## Reproduce

```bash
python3 -m venv venv && venv/bin/pip install 'pyarrow==26.0.1' numpy pytest
cd generator
# the committed seed (seed/v3/u200), or one built from a capture:
#   ../venv/bin/python -m obgen.cli scrub-capture --capture <capture dir> --out <scrubbed dir>
#   ../venv/bin/python -m obgen.cli seed --capture <scrubbed dir> --out <seed dir>
../venv/bin/python -m obgen.cli generate --seed-dir seed/v3/u200 --out out/S --tier S --seed 42 --workers 16
../venv/bin/python -m obgen.cli check --seed-dir seed/v3/u200 --dir out/S --workers 16   # writes pools.json
../venv/bin/python -m pytest -q          # generator tests (synthetic capture, runs in seconds)
```

The seed is the 200-user capture (`infra/pilot/demo-capture.sh 200 10 u200`), scrubbed; its seed tables are committed
in `seed/v3/u200/` (with `SHA256SUMS`; `seed/v3/u50/` is the 50-user capture of the G-15 sample) and their SHA-256s
are in every manifest (`seed_sha256`).
Byte identity also requires the same `obgen` and `pyarrow` versions (both recorded in the manifest).

## Checksums

`manifest.checksums` holds, per signal: `count`, `sum(row_id % 1000003)`, `sum((row_id * 7919) % 1000003)`, and
`sum(duration_ns % 1000003)` (spans) or `sum(char_length(body))` (logs). Each engine computes the same values after
load (ClickHouse SQL and OpenSearch PPL `eval`/`stats`), which detects lost, duplicated and altered rows.

## Known gaps

* Span links are not generated; span events are kept from the seed.
* Seed attributes that carry trace ids (`otelTraceID`, `otelSpanID`) are remapped to unrelated values.
* Pods per 15-minute window equal `services x replicas`; the window-level pod cardinality grows only with `replicas`.

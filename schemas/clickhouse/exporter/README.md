# OpenTelemetry Collector exporter tables (system `ch`)

These are the logs and traces table templates of the OpenTelemetry Collector ClickHouse exporter
(opentelemetry-collector-contrib v0.159.0), kept unchanged below their headers. The published runs do not use them:
ClickHouse runs the ClickStack schema ([`../clickstack/`](../clickstack/), system `cs`).

The files stay because other code reads them:

- The catalog's `clickhouse_sql` texts are written on this layout. `tools/clickstack_overlay.py` builds the
  ClickStack texts from them.
- `harness/obench/chschema.py` creates these tables for a run with system `ch`. The report of such a run compares the
  live tables and the recorded file hashes with these files.

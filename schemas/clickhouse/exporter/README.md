# OpenTelemetry Collector exporter tables (system `ch`): runs recorded with them only

No plan of this repository creates or loads these tables any more (D-158): ClickHouse runs the ClickStack schema
(`../clickstack/`, system `cs`). The two files stay here, unchanged, because the reports of runs recorded with system
`ch` compare those runs' live tables and recorded file hashes with them, and the catalog's `clickhouse_sql` source
texts are written on this layout (`tools/clickstack_overlay.py` builds the ClickStack texts that run from them).

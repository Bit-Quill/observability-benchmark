# Inputs of the workloads appendix

`tools/workloads_appendix.py` reads these files to write the example rows and captured answers of
[docs/workloads.md](../../docs/workloads.md) and [docs/workloads-appendix.md](../../docs/workloads-appendix.md).

| File | Content | How it was made |
|---|---|---|
| `rows-XS.json` | Per dataset (logs, spans): the canonical Parquet schema; one canonical row, as the OS-OPT document the loader builds and as the row the ClickHouse INSERT reads; the ClickHouse insert column list; 5 preview rows (scalar columns only). | `tools/regen/appendix_rows.py` reads the first file of each signal of a tier XS build (seed 42, `obgen` 0.3.0, the 100 k-row tier XS described by `samples/xs/manifest.json`), after it checks the file's SHA-256. The rows are at fixed positions: the first row of each log body format and one trace. |
| `answers-S.json` | Per catalog query: the rule, the literals, the answer-check verdict, the column names, the JSON value kinds, the row count and at most 3 rows of each answer (OS-OPT, ClickHouse, exact reference), the error type and reason of a failed execution, and a hash of the query templates at capture time. | One execution per query on both engines, tier S, seed 42, literal set 0. The tier S build has neither the v0.2.0 log body formats nor the suite Q columns, so most suite Q answers in it are empty or zero. Latencies, sizes, query ids, host, cluster and index names are removed; strings are cut at 160 characters. |

When a query's templates change, its hash no longer matches, and the appendix does not show that query's captured
answer until it is captured again.

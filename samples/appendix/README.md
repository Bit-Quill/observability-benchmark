# Inputs of the workloads appendix

Read by `tools/workloads_appendix.py`; not used by any test.

| File | Content | How it was made |
|---|---|---|
| `rows-XS.json` | per dataset (logs, spans): the canonical Parquet schema, one canonical row as the OS-OPT documents the loader builds for each index layout and as the ClickHouse row the INSERT reads, the ClickHouse insert column list, and 5 preview rows (scalar columns only) | `tools/regen/appendix_rows.py`: read from the tier XS files of seed 42, generator 0.3.0, after checking their SHA-256 against `samples/xs/manifest.json`; documents built with the loader's own document function; fixed row ids (the first row of each log body format and one trace) |
| `answers-S.json` | per catalog query: the rule, the literals, the answer-check verdict, column names, JSON value kinds, the row count and at most 3 rows of each answer (OS-OPT, ClickHouse, exact reference), the error type and reason of a failed execution, and a hash of the query templates at capture time | answers of one execution per query on real engines, tier S, seed 42, literal set 0 of that capture, on a dataset build that predates the v0.2.0 body formats and suite Q columns; latencies, sizes, query ids, host, cluster and index names removed; strings cut at 160 characters |

When a query's templates change, its hash no longer matches and the appendix stops showing that query's captured
answer until it is captured again.

# SPDX-License-Identifier: Apache-2.0
"""ClickHouse on the ClickStack logs and traces tables, used verbatim: one of the two ClickHouse schemas the benchmark
scores (system cs, obench.chschema), loaded from the Parquet files like the exporter schema.

Modules: `ddl` (the source DDL, its substitutions and the normalized diff against SHOW CREATE TABLE) and `overlay`
(the ClickStack texts of queries/catalog/clickstack.yaml, generated from the catalog's ClickHouse texts).
"""

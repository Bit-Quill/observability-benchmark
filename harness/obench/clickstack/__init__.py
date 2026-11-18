# SPDX-License-Identifier: Apache-2.0
"""ClickHouse on the ClickStack logs and traces schema, used verbatim (D-124): an unscored addendum run on a kept,
loaded stack. The ClickStack tables are filled by a server-side copy of the round's own `obench_rN` tables (no new
load), checked by G-03c, and queried with two text sets (`cs_mat`, `cs_map`) next to the round's own CH texts.

Modules: `ddl` (the source DDL, its substitutions and the normalized diff against SHOW CREATE TABLE), `copy` (the
copy statements, the field placement and the G-03c checksums), `overlay` (the text sets of
queries/catalog/clickstack.yaml), `drivers` (the executors of TC-CS-01..04)."""

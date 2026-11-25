# SPDX-License-Identifier: Apache-2.0
"""W2 Parquet rows (generator/obgen/w2.py) -> OpenSearch documents of the W2 index (obench.w2schema, D-308).

A document is the row's 27 columns under their own names: `timestamp` as nanosecond ISO-8601 text with `Z` (the
`date_nanos` form), the numbers as numbers, the addresses and every string as they are. The generator's `row_id` is
not written (no system stores it). The W1 document shapes (obench.loaders.osdocs) are not changed by this module.
"""
from __future__ import annotations

import pyarrow as pa
import pyarrow.compute as pc

SKIP = ("row_id",)


def iso_ns(col) -> list:
    """timestamp[ns] -> 'YYYY-MM-DDTHH:MM:SS.fffffffffZ'."""
    return [None if x is None else x + "Z" for x in pc.strftime(col, format="%Y-%m-%dT%H:%M:%S").to_pylist()]


def docs(batch: pa.RecordBatch):
    """The documents of one batch, in row order."""
    names = [n for n in batch.schema.names if n not in SKIP]
    cols = {}
    for n in names:
        c = batch.column(n)
        cols[n] = iso_ns(c) if pa.types.is_timestamp(c.type) else c.to_pylist()
    for i in range(batch.num_rows):
        yield {n: cols[n][i] for n in names}

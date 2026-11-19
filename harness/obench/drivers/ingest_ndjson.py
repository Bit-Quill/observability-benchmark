# SPDX-License-Identifier: Apache-2.0
"""TC-ING-02 (D-119): bulk ingest with the same NDJSON documents on both systems. P2, optional, not scored.

Suspended on the target schemas. TC-ING-02 inserted each OS-OPT `_bulk` body into ClickHouse as `FORMAT
JSONEachRow`, which worked because the OS-OPT documents used the ClickHouse column names one to one. The target
OS-OPT documents have one dotted field per attribute key (136 logs fields) while both ClickHouse schemas keep the
attributes in maps, so a body no longer maps onto a ClickHouse table without a transform the test would have to
define (and a transform is not the same-format load the test measures). The unit reports `skipped` with this reason.
"""
from __future__ import annotations

REASON = ("TC-ING-02 is suspended on the target schemas: the OS-OPT documents (one dotted field per attribute key) "
          "no longer map onto the ClickHouse tables (attributes in maps) as JSONEachRow without a transform")


def run_ingest_ndjson(ctx) -> dict:
    return {"status": "skipped", "reason": REASON, "note": REASON}

# SPDX-License-Identifier: Apache-2.0
"""D-88: which ClickHouse layout a run used, and the label its CH results carry when it was the previous one.

Runs before D-88 created `otel_logs` with `tokenbf_v1` on `Body` and `bloom_filter` skip indexes, and their full-text
queries used predicates (`hasTokenCaseInsensitive`, `positionCaseInsensitive`, `ILIKE` on `Body`) that no index
answers. Their numbers stay as measured; the reports label them. A run records its layout in versions.lock.json
(`ch_schema`, written by the conductor); a run without that record ran the previous layout.
"""
from __future__ import annotations

import hashlib
import os

from ..catalog import REPO_ROOT

DECISION = "D-88"
SCHEMA_DIR = os.path.join(REPO_ROOT, "schemas", "clickhouse")
INDEX = "idx_lower_body"
FULLTEXT_LABEL = "previous CH layout (tokenbf_v1 on Body, index not used by these queries)"
TRACE_LABEL = "previous CH layout (bloom_filter on TraceId)"
LOAD_LABEL = "previous CH layout (tokenbf_v1 and bloom_filter skip indexes)"
# the CH predicate each relabelled query ran with on the previous layout (the current one is in the catalog)
PREVIOUS = {
    "S3": "hasTokenCaseInsensitive(Body, '${term}')",
    "S12": "hasTokenCaseInsensitive(Body, '${term}')",
    "S4": "positionCaseInsensitive(Body, '${phrase}') > 0",
    "L6": "Body ILIKE '%${frag}%'",
    "QA2": "positionCaseInsensitive(Body, 'logtype=ws:access') > 0",
    "QB3": "positionCaseInsensitive(Body, 'logtype=ws:access') > 0",
    "QB10": "positionCaseInsensitive(Body, 'logtype=ws:access') > 0",
    "QB15": "Body ILIKE '%error%'",
    "S6": "TraceId = '${trace_id}' (bloom_filter skip index)",
}


def schema_record() -> dict:
    """versions.lock.json `ch_schema`: hash of each CH DDL file and whether the logs table has the text index."""
    out = {"decision": DECISION, "files": {}}
    logs = []
    for d, _dirs, files in sorted(os.walk(SCHEMA_DIR)):
        if os.path.relpath(d, SCHEMA_DIR).split(os.sep)[0] == "w2":    # the W2 table (D-306), not a W1 layout
            continue
        for f in sorted(files):
            if f.endswith(".sql"):
                with open(os.path.join(d, f), "rb") as fh:
                    b = fh.read()
                rel = os.path.relpath(os.path.join(d, f), SCHEMA_DIR)
                out["files"][rel] = hashlib.sha256(b).hexdigest()
                if f == "otel_logs.sql":       # the exporter's and ClickStack's logs tables (D-134, D-135)
                    logs.append(INDEX.encode() in b)
    if logs:
        out["text_index"] = all(logs)
    return out


def previous(lock: dict | None) -> bool:
    return not ((lock or {}).get("ch_schema") or {}).get("text_index")


def _source(qid: str) -> str:
    """The id PREVIOUS names: the query id itself (archived runs), or the source query a unified-set query runs
    (D-104); a query that only covers a source ran another text, so it is not relabelled."""
    if qid in PREVIOUS:
        return qid
    try:
        from .. import catalog
        q = catalog.default().queries.get(qid)
    except Exception:  # noqa: BLE001  no catalog: archived ids only
        return qid
    return str((q.meta.get("source") if q is not None else "") or qid)


def previous_predicate(qid: str) -> str | None:
    return PREVIOUS.get(_source(qid))


def label(qid: str) -> str | None:
    src = _source(qid)
    if src not in PREVIOUS:
        return None
    return "%s, %s" % (TRACE_LABEL if src == "S6" else FULLTEXT_LABEL, DECISION)


def load_label() -> str:
    return "%s, %s" % (LOAD_LABEL, DECISION)


NOTE = ("CH results of the queries marked \"previous CH layout\" ran on the ClickHouse layout before %s: tokenbf_v1 on "
        "Body and bloom_filter skip indexes, with full-text predicates (hasTokenCaseInsensitive, "
        "positionCaseInsensitive, ILIKE on Body) that no index answers, so those queries read every row of their "
        "time and service range. The OpenTelemetry Collector ClickHouse exporter release the plan cites creates a "
        "text index on lower(Body) on ClickHouse 26.2 and later; %s adopts it with predicates that use it. The numbers "
        "shown are as measured; CH ingest and storage of these runs are of the previous layout too." % (DECISION, DECISION))

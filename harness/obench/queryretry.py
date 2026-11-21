# SPDX-License-Identifier: Apache-2.0
"""Retries of a serial execution that OS-OPT refused for its own memory state (D-194).

Two OS-OPT answers say that the engine could not run the query at that moment, not that the query is wrong:

- HTTP 429 with `native memory allocation rejected` in the reason: the native memory pool of the node was full, a
  circuit breaker the next request may not hit once the pool has drained (the allocator rebalances every 5 s);
- HTTP 500 with `There was internal problem at backend` and the type `RuntimeException`: the generic answer the
  service gives when the query failed inside the engine, which on the Optimized engine is how an out-of-memory
  failure of a join or a large aggregation reaches the client (Q42 at tier M).

An execution that gets one of them is sent again, the same text with a query id of its own, up to `query_retries`
times (the test's params, else the run env, else 3; 0 turns retries off). The failed attempts are recorded as rows
of their own with the purpose `<purpose>_retry`, so no score reads them; the execution's row is the last attempt, with
its own latency and `retries` set to the number of earlier attempts. An execution still refused after the last retry
keeps that answer and counts as a failed execution of the unit.
"""
from __future__ import annotations

DEFAULT = 3
BACKOFF_S = (1.0, 2.0, 4.0)          # wait before retry 1, 2, 3 and later; the pool rebalances every 5 s

NATIVE_MEMORY = "native memory allocation rejected"
BACKEND_INTERNAL = "There was internal problem at backend"


def retryable(status, http_status, error) -> str | None:
    """The retryable kind of an answer: `native_memory`, `backend_internal`, or None."""
    err = str(error or "")
    if (http_status == 429 or status == "rejected") and NATIVE_MEMORY in err:
        return "native_memory"
    if http_status == 500 and BACKEND_INTERNAL in err and "RuntimeException" in err:
        return "backend_internal"
    return None


def of_row(row: dict) -> str | None:
    """retryable() of a requests.parquet row."""
    return retryable(row.get("status"), row.get("http_status"), row.get("error"))


def limit(params: dict | None, env: dict | None) -> int:
    """The retry limit of a unit: params `query_retries`, else env `query_retries`, else DEFAULT."""
    for src in (params or {}, env or {}):
        if src.get("query_retries") is not None:
            return max(0, int(src["query_retries"]))
    return DEFAULT


def backoff_s(k: int) -> float:
    """The wait before retry k (1-based)."""
    return BACKOFF_S[min(k, len(BACKOFF_S)) - 1]

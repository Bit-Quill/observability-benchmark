# SPDX-License-Identifier: Apache-2.0
"""Engine-agnostic contract between the run core (plans, drivers, checker, report) and the code that talks to an
engine or to AWS (backends, loaders, telemetry, cold cycles).

Everything in the core addresses an engine only through these types, so a backend can be replaced (a fake, another
OS-OPT build behind an endpoint, another ClickHouse release) without touching the core.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

STATUSES = ("ok", "error", "timeout", "rejected")  # rejected = HTTP 429 or a circuit-breaker response


@dataclass
class Result:
    status: str                      # "ok" | "error" | "timeout" | "rejected" (HTTP 429 / circuit breaker)
    t_start_ns: int                  # client monotonic clock (time.monotonic_ns) before the request is sent
    t_end_ns: int                    # client monotonic clock after the full response body was read
    columns: list[str] = field(default_factory=list)   # names; nested PPL objects flattened to dotted names
    rows: list[list] | None = None   # None when capture=False
    n_rows: int = 0
    n_bytes: int = 0
    http_status: int | None = None
    error: str | None = None
    server_query_id: str | None = None  # ClickHouse query_id; None on OS-OPT
    new_conn: bool | None = None     # the request opened a connection (TCP + TLS); None: not recorded
    connect_ms: float | None = None  # time in connect() (TCP connect + TLS handshake) when new_conn
    # D-130: the response body exactly as received; only when execute(raw=True) (the answer units)
    raw: bytes | None = field(default=None, repr=False, compare=False)
    # D-186: the record of the cancel sent after a client timeout (JSON text), else None
    cancel: str | None = field(default=None, compare=False)
    # D-194: the earlier attempts of this execution that OS-OPT refused for its memory state and were sent again
    retries: int | None = field(default=None, compare=False)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def latency_ms(self) -> float:
        return (self.t_end_ns - self.t_start_ns) / 1e6


@runtime_checkable
class Backend(Protocol):
    system: str                      # "os" | "ch"
    lang: str                        # "ppl" | "sql" | "chsql"

    # raw=True also keeps the body as received in Result.raw (D-130); callers that do not need it never pass it
    def execute(self, text: str, *, timeout_s: float, query_id: str, capture: bool = True,
                raw: bool = False) -> Result: ...

    def noop(self) -> Result: ...    # TC-CAL-01: OS signed GET /, CH SELECT 1 (pooled connection)
    # optional engine_noop() -> Result: TC-CAL-02, OS POST /_plugins/_sql SELECT 1, CH SELECT 1 (pooled connection)

    def explain(self, text: str) -> Result: ...  # parse check: OS _plugins/_ppl/_explain, CH EXPLAIN [options]


@runtime_checkable
class Loader(Protocol):
    def load(self, env: dict, dataset_manifest: dict, target: str, files: list[str], out_dir: str) -> dict: ...

    def identity(self, env: dict, target: str) -> dict: ...   # G-03: counts + checksums (test-plan section 11)


@runtime_checkable
class Telemetry(Protocol):
    def start(self, env: dict, out_dir: str) -> None: ...      # writes out_dir/telemetry/*.parquet

    def stop(self) -> None: ...


@runtime_checkable
class ColdCycler(Protocol):
    def cycle(self, env: dict, system: str, out_dir: str) -> dict: ...  # reboot every data node, wait ready (G-16)

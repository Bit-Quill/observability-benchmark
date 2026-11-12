# SPDX-License-Identifier: Apache-2.0
"""Loaders for both engines (Loader contract) plus dataset fetch, identity gate, storage, streams and literal pools.

Factories used by the run core: make_loader(env, system), storage(env, system, target), make_stream(env, system).
Targets are logical names: logs, spans, qlogs (qlogs is OS-OPT only; ClickHouse serves suite Q from otel_logs).
"""
from __future__ import annotations

from .ch_insert import ChLoader
from .dataset import check_identity, fetch_dataset, local_files
from .os_bulk import OsLoader
from .targets import OS_KEY

__all__ = ["ChLoader", "OsLoader", "check_identity", "drop_targets", "ensure_targets", "fetch_dataset", "local_files",
           "make_loader", "make_stream", "storage"]


def make_loader(env: dict, system: str):
    if system == "os":
        return OsLoader()
    if system == "ch":
        return ChLoader()
    raise ValueError(f"no loader for system {system!r}")


def ensure_targets(env: dict, system: str, targets: list, recreate: bool = False) -> None:
    """Create what a load of `targets` writes into: the OS-OPT index of each target (with `recreate`, dropped and
    created again), or the ClickHouse schema of each target."""
    for t in targets:
        if system == "os":
            OsLoader().ensure_index(env, t, recreate=recreate)
        else:
            ChLoader().ensure_schema(env, t)


def drop_targets(env: dict, system: str, targets: list) -> list:
    """Drop the OS-OPT index of each target, or the load's ClickHouse database once."""
    if system == "os":
        return [OsLoader().drop(env, t) for t in targets]
    return [ChLoader().drop(env)]


def make_stream(env: dict, system: str):
    from .stream import Stream
    return Stream(env, system)


def storage(env: dict, system: str, target: str) -> dict:
    """TC-STO-01 evidence: bytes and rows of one target after settle."""
    from ..env import names
    nm = names(env)
    if system == "os":
        from ..backends.ppl import os_http
        idx = nm[OS_KEY[target]]
        code, j = os_http(env).json("GET", f"/_cat/indices/{idx}?format=json&bytes=b")
        row = (j or [{}])[0] if isinstance(j, list) else {}
        rows = OsLoader().identity(env, target).get("count")
        return {"bytes": int(row.get("store.size") or 0), "primary_bytes": int(row.get("pri.store.size") or 0),
                "rows": rows, "index": idx, "cat_indices": row, "note": "store.size is one number per index"}
    from ..backends.chhttp import ChHttp
    t = {"logs": "otel_logs_local", "spans": "otel_spans_local", "qlogs": "otel_logs_local"}[target]
    r = ChHttp(env).query(f"""SELECT sum(rows), sum(bytes_on_disk), sum(data_compressed_bytes),
        sum(data_uncompressed_bytes), count() FROM clusterAllReplicas({env['ch'].get('cluster', 'obench')}, system.parts)
        WHERE database = '{nm['ch_database']}' AND table = '{t}' AND active""")
    rows, disk, comp, unc, parts = r["rows"][0]
    return {"bytes": int(disk), "rows": int(rows), "compressed_bytes": int(comp), "uncompressed_bytes": int(unc),
            "parts": int(parts), "table": f"{nm['ch_database']}.{t}"}

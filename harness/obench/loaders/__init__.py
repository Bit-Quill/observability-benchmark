# SPDX-License-Identifier: Apache-2.0
"""Loaders for every system (Loader contract) plus dataset fetch, the row check, storage, streams and literal pools.

Factories used by the run core: make_loader(env, system), storage(env, system, target), make_stream(env, system).
Targets are logical names: logs, spans. Systems: os (OS-OPT), ch and cs (the two ClickHouse schemas, obench.chschema).
"""
from __future__ import annotations

from .ch_insert import ChLoader
from .dataset import fetch_dataset, files_for

__all__ = ["ChLoader", "OsLoader", "fetch_dataset", "files_for", "make_loader", "make_stream", "storage"]


def __getattr__(name):
    # OsLoader imports pyarrow (the OS-OPT documents): loaded on first use, so the tools that only read the
    # ClickHouse statements (tools/workloads_appendix.py on an operator host's python3) need no pyarrow
    if name == "OsLoader":
        from .os_bulk import OsLoader
        return OsLoader
    raise AttributeError(name)


def make_loader(env: dict, system: str):
    if system == "os":
        from .os_bulk import OsLoader
        return OsLoader()
    if system in ("ch", "cs"):
        return ChLoader(system)
    raise ValueError(f"no loader for system {system!r}")


def make_stream(env: dict, system: str):
    from .stream import Stream
    return Stream(env, system)


def storage(env: dict, system: str, target: str) -> dict:
    """TC-STO-01 evidence: bytes and rows of one target after settle."""
    from ..env import names
    nm = names(env)
    if system == "os":
        from ..backends.ppl import PplBackend, os_http
        idx = nm[{"logs": "os_logs", "spans": "os_spans"}[target]]
        code, j = os_http(env).json("GET", f"/_cat/indices/{idx}?format=json&bytes=b")
        row = (j or [{}])[0] if isinstance(j, list) else {}
        r = PplBackend(env).execute("source=%s | stats count() as n" % idx, timeout_s=600, query_id="storage-" + idx)
        rows = int(r.rows[0][0]) if r.ok and r.rows else None
        return {"bytes": int(row.get("store.size") or 0), "primary_bytes": int(row.get("pri.store.size") or 0),
                "rows": rows, "index": idx, "cat_indices": row, "note": "store.size is one number per index"}
    from .. import chschema
    from ..backends.chhttp import ChHttp
    db = chschema.database(nm, system)
    t = chschema.table(system, target) + "_local"
    r = ChHttp(env).query(f"""SELECT sum(rows), sum(bytes_on_disk), sum(data_compressed_bytes),
        sum(data_uncompressed_bytes), count() FROM clusterAllReplicas({env['ch'].get('cluster', 'obench')}, system.parts)
        WHERE database = '{db}' AND table = '{t}' AND active""")
    rows, disk, comp, unc, parts = r["rows"][0]
    return {"bytes": int(disk), "rows": int(rows), "compressed_bytes": int(comp), "uncompressed_bytes": int(unc),
            "parts": int(parts), "table": f"{db}.{t}", "system": system}

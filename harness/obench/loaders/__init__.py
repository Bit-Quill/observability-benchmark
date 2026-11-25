# SPDX-License-Identifier: Apache-2.0
"""Loaders for every system (Loader contract) plus dataset fetch, the row check, storage, streams and literal pools.

Factories used by the run core: make_loader(env, system), storage(env, system, targets), make_stream(env, system).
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


def storage(env: dict, system: str, targets: list) -> dict:
    """TC-STO-01 evidence of one unit (obench.loaders.sizes, read-only): every target's sizes and rows, and the
    domain (OS-OPT) or cluster (ClickHouse) record."""
    from ..env import names
    from . import sizes
    nm = names(env)
    if system == "os":
        return sizes.read_os(env, {t: nm[{"logs": "os_logs", "spans": "os_spans", "w2": "os_w2"}[t]] for t in targets})
    from .. import chschema
    return sizes.read_ch(env, system, {t: (chschema.database_for(nm, system, t), chschema.table(system, t))
                                       for t in targets})

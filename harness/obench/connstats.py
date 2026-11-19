# SPDX-License-Identifier: Apache-2.0
"""New connections inside the timed window, per open-loop step (reported beside G-06; not a gate).

Records written since the connection telemetry (`new_conn`, `connect_ms` in requests.parquet, obench.backends.pool)
give per step the share of measured requests that opened a connection and the connect time (TCP + TLS) p50/p99 of
those requests. Older records carry no telemetry; for them `model_steps` replays the recorded start and end times
through the client's pool rule (10 connections per host per driver process, obench.backends.pool.replay) and
estimates the share. The model is labelled as such: it does not measure the handshake cost.

Driver processes of one step (D-75) are recovered from the record order: the merge appends each process's records as
one block, and consecutive processes run on different clients. ClickHouse requests rotate over the nodes in the
order a process prepared them (its scheduled order), one pool per node.
"""
from __future__ import annotations

import os
from collections import defaultdict

import numpy as np

from .backends.pool import DEFAULT_POOL, replay

COLS = ("step", "purpose", "stream", "t_sched_ns", "t_start_ns", "t_end_ns", "client")
TEL = ("new_conn", "connect_ms")


def read_rows(ad: str) -> tuple:
    """-> (open-loop records of the attempt, whether they carry connection telemetry)."""
    import pyarrow.parquet as pq
    p = os.path.join(ad or "", "requests.parquet")
    if not os.path.exists(p):
        return [], False
    names = set(pq.read_schema(p).names)
    tel = all(c in names for c in TEL)
    cols = [c for c in COLS + (TEL if tel else ()) if c in names]
    rows = [r for r in pq.read_table(p, columns=cols).to_pylist() if r.get("t_sched_ns") is not None]
    if tel and not any(r.get("new_conn") is not None for r in rows):
        tel = False
    return rows, tel


def has_telemetry(ad: str) -> bool:
    """Whether the attempt's requests.parquet has the connection columns (schema only, cheap)."""
    import pyarrow.parquet as pq
    p = os.path.join(ad or "", "requests.parquet")
    return os.path.exists(p) and all(c in pq.read_schema(p).names for c in TEL)


def _measured(r) -> bool:
    return r.get("purpose") != "warmup"


def step_conn(rows: list) -> dict:
    """Measured telemetry: {step: {requests, new, new_pct, connect_p50_ms, connect_p99_ms}} over measured requests."""
    by = defaultdict(list)
    for r in rows:
        if _measured(r):
            by[r["step"]].append(r)
    out = {}
    for st, rs in by.items():
        new = [r for r in rs if r.get("new_conn")]
        ms = [float(r["connect_ms"]) for r in new if r.get("connect_ms") is not None]
        out[st] = {"requests": len(rs), "new": len(new), "new_pct": 100.0 * len(new) / len(rs) if rs else None,
                   "connect_p50_ms": float(np.percentile(ms, 50)) if ms else None,
                   "connect_p99_ms": float(np.percentile(ms, 99)) if ms else None}
    return out


def blocks(rows: list) -> list:
    """Records of one step split into driver processes: maximal runs of one client in record order."""
    out, cur, last = [], [], object()
    for r in rows:
        if cur and r.get("client") != last:
            out.append(cur)
            cur = []
        cur.append(r)
        last = r.get("client")
    if cur:
        out.append(cur)
    return out


def model_steps(rows: list, system: str, hosts: int = 3, pool: int = DEFAULT_POOL) -> dict:
    """Pool-rule model: {step: {requests, new, new_pct, processes}} over measured requests (warm-up requests take part
    in the replay: they fill the pool)."""
    by = defaultdict(list)
    for r in rows:
        by[r["step"]].append(r)
    out = {}
    for st, rs in by.items():
        procs = blocks(rs)
        new = meas = 0
        for b in procs:
            if system in ("ch", "cs"):
                order = sorted(range(len(b)), key=lambda k: b[k]["t_sched_ns"])
                pools = defaultdict(list)
                for pos, k in enumerate(order):
                    pools[pos % max(1, hosts)].append(b[k])
                groups = list(pools.values())
            else:
                groups = [b]
            for g in groups:
                flags = replay([(r["t_start_ns"], r["t_end_ns"]) for r in g], pool)
                new += sum(1 for r, f in zip(g, flags) if f and _measured(r))
            meas += sum(1 for r in b if _measured(r))
        out[st] = {"requests": meas, "new": new, "new_pct": 100.0 * new / meas if meas else None,
                   "processes": len(procs)}
    return out


def unit_steps(ad: str, system: str, hosts: int = 3) -> tuple:
    """-> (source "measured" | "model" | None, {step: reading}) of one attempt."""
    rows, tel = read_rows(ad)
    if not rows:
        return None, {}
    if tel:
        return "measured", step_conn(rows)
    return "model", model_steps(rows, system, hosts)


def summarize(units: list, worst_n: int = 5, min_requests: int = 100) -> dict:
    """units: [{"run", "unit", "test", "system", "dir", "hosts"}] of open-loop units -> the report record:
    per system the totals, per test the share, the steps with the largest share; `source` per system."""
    out = {"pool_per_host": DEFAULT_POOL, "systems": {}}
    for sy in ("os", "ch", "cs"):
        tot = {"requests": 0, "new": 0, "sources": set(), "tests": defaultdict(lambda: [0, 0]), "steps": []}
        for u in units:
            if u["system"] != sy:
                continue
            src, steps = unit_steps(u["dir"], sy, int(u.get("hosts") or 3))
            if not src:
                continue
            tot["sources"].add(src)
            for st, v in steps.items():
                tot["requests"] += v["requests"]
                tot["new"] += v["new"]
                t = tot["tests"][u["test"]]
                t[0] += v["requests"]
                t[1] += v["new"]
                if v["requests"] >= min_requests:
                    tot["steps"].append(dict(v, run=u["run"], unit=u["unit"], step=st, source=src))
        if not tot["requests"]:
            continue
        worst = sorted(tot["steps"], key=lambda x: (-(x["new_pct"] or 0), x["unit"], x["step"]))[:worst_n]
        out["systems"][sy] = {
            "source": "+".join(sorted(tot["sources"])), "requests": tot["requests"], "new": tot["new"],
            "new_pct": 100.0 * tot["new"] / tot["requests"],
            "tests": {k: {"requests": v[0], "new": v[1], "new_pct": 100.0 * v[1] / v[0] if v[0] else None}
                      for k, v in sorted(tot["tests"].items())},
            "worst_steps": [{k: x.get(k) for k in ("run", "unit", "step", "requests", "new", "new_pct",
                                                    "connect_p50_ms", "connect_p99_ms", "source") if k in x}
                            for x in worst]}
    return out

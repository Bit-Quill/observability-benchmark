# SPDX-License-Identifier: Apache-2.0
"""Shared pieces of the load experiments: output files, S3 upload, a `_nodes/stats` sampler and small statistics."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

STATS_PATH = "/_nodes/stats/os,thread_pool,indices"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def save(out: Path, name: str, obj) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    p = out / name
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str))
    os.replace(tmp, p)
    return p


def upload(out: Path, s3_uri: str | None, region: str) -> int:
    """Copy every file under `out` to `s3_uri` (s3://bucket/prefix/). Returns the number of files."""
    if not s3_uri:
        return 0
    import boto3
    b, _, prefix = s3_uri[5:].partition("/")
    s3 = boto3.client("s3", region_name=region)
    n = 0
    for p in sorted(Path(out).rglob("*")):
        if p.is_file() and not p.name.endswith(".tmp") and "/bodies/" not in str(p):
            s3.upload_file(str(p), b, prefix.rstrip("/") + "/" + str(p.relative_to(out)),
                           ExtraArgs={"ServerSideEncryption": "AES256"})
            n += 1
    return n


def pct(xs: list, q: float):
    if not xs:
        return None
    s = sorted(xs)
    k = (len(s) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def linfit(xs: list, ys: list) -> dict:
    """Least squares y = a + b x."""
    n = len(xs)
    if n < 2:
        return {"a": None, "b": None, "n": n}
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - a - b * x) ** 2 for x, y in zip(xs, ys))
    return {"a": a, "b": b, "n": n, "r2": 1 - ss_res / ss_tot if ss_tot else None}


def node_rows(stats: dict, t: float) -> list:
    """One flat row per node: CPU, every thread pool (active/queue/rejected/threads/completed), indexing and merges."""
    rows = []
    for nid, n in (stats.get("nodes") or {}).items():
        roles = n.get("roles") or []
        if "data" not in roles:
            continue
        r = {"t": round(t, 3), "node": n.get("name") or nid,
             "cpu": ((n.get("os") or {}).get("cpu") or {}).get("percent")}
        for pool, v in (n.get("thread_pool") or {}).items():
            for k in ("active", "queue", "rejected", "threads", "completed"):
                if k in v:
                    r[f"tp.{pool}.{k}"] = v[k]
        ix = (n.get("indices") or {})
        r["indexing.index_total"] = (ix.get("indexing") or {}).get("index_total")
        r["indexing.index_time_ms"] = (ix.get("indexing") or {}).get("index_time_in_millis")
        r["merges.current"] = (ix.get("merges") or {}).get("current")
        r["refresh.total"] = (ix.get("refresh") or {}).get("total")
        rows.append(r)
    return rows


class NodeSampler:
    """Polls `_nodes/stats` every `interval` s in a thread; rows go to a JSONL file tagged with the current label."""

    def __init__(self, http, path: Path, interval: float = 2.0):
        self.http, self.path, self.interval = http, Path(path), interval
        self.label = None
        self._stop = threading.Event()
        self._t = None

    def start(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()
        return self

    def _loop(self):
        with open(self.path, "a") as f:
            while not self._stop.is_set():
                t = time.time()
                code, j = self.http.json("GET", STATS_PATH, timeout_s=10)
                if code == 200:
                    for r in node_rows(j, t):
                        r["label"] = self.label
                        f.write(json.dumps(r) + "\n")
                    f.flush()
                self._stop.wait(max(0.0, self.interval - (time.time() - t)))

    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=15)


def summarize_nodes(path: Path, label: str, t0: float, t1: float) -> dict:
    """Per step: mean/max CPU per node, max active and max queue per busy pool, rejected delta, indexing rate."""
    rows = []
    if Path(path).exists():
        for line in open(path):
            r = json.loads(line)
            if r.get("label") == label and t0 <= r["t"] <= t1:
                rows.append(r)
    by = {}
    for r in rows:
        by.setdefault(r["node"], []).append(r)
    out = {"samples": len(rows), "nodes": {}}
    pools_max = {}
    for node, rs in by.items():
        cpus = [r["cpu"] for r in rs if r.get("cpu") is not None]
        d = {"cpu_mean": round(sum(cpus) / len(cpus), 1) if cpus else None, "cpu_max": max(cpus) if cpus else None}
        first, last = rs[0], rs[-1]
        dt = (last["t"] - first["t"]) or None
        if dt and first.get("indexing.index_total") is not None:
            d["docs_per_s"] = round((last["indexing.index_total"] - first["indexing.index_total"]) / dt, 1)
            d["index_time_ms_per_s"] = round((last["indexing.index_time_ms"] - first["indexing.index_time_ms"]) / dt,
                                             1)
        d["merges_max"] = max((r.get("merges.current") or 0) for r in rs)
        for k in first:
            if k.startswith("tp.") and k.endswith(".rejected"):
                pool = k[3:-9]
                rej = (last.get(k) or 0) - (first.get(k) or 0)
                act = max((r.get(f"tp.{pool}.active") or 0) for r in rs)
                q = max((r.get(f"tp.{pool}.queue") or 0) for r in rs)
                thr = max((r.get(f"tp.{pool}.threads") or 0) for r in rs)
                comp = (last.get(f"tp.{pool}.completed") or 0) - (first.get(f"tp.{pool}.completed") or 0)
                if act or q or rej or comp:
                    pm = pools_max.setdefault(pool, {"active_max": 0, "queue_max": 0, "threads_max": 0,
                                                     "rejected": 0, "completed_per_s": 0.0})
                    pm["active_max"] = max(pm["active_max"], act)
                    pm["queue_max"] = max(pm["queue_max"], q)
                    pm["threads_max"] = max(pm["threads_max"], thr)
                    pm["rejected"] += rej
                    if dt:
                        pm["completed_per_s"] = round(pm["completed_per_s"] + comp / dt, 2)
        out["nodes"][node] = d
    out["pools"] = dict(sorted(pools_max.items(), key=lambda kv: -kv[1]["active_max"]))
    return out

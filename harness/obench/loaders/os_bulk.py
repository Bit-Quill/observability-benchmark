# SPDX-License-Identifier: Apache-2.0
"""OpenSearch loader: canonical Parquet -> `_bulk` NDJSON in bodies up to 10 MB, one process per file, files in
manifest order. Request-level 429/502/503/504 and connection errors are retried with exponential backoff; per-item
429s are re-sent until accepted (bounded). Every retry and every item error is counted and reported.

Identity (G-03) runs in PPL (`eval` + `stats`), because the Optimized engine has no `_count` API.
"""
from __future__ import annotations

import json
import os
import time
from multiprocessing import get_context
from pathlib import Path

import pyarrow.parquet as pq

from ..backends.ppl import OsHttp, os_http
from ..env import REPO, names
from .osdocs import docs

BULK_BYTES = 10 * 1024 * 1024
P = 1000003
TARGETS = {"logs": ("os_logs", "logs", "obench-logs-index.json"),
           "spans": ("os_spans", "spans", "obench-spans-index.json"),
           "qlogs": ("os_qlogs", "logs", "obench-qlogs-index.json")}
SCHEMA_DIR = REPO / "schemas" / "opensearch"


def index_body(env: dict, target: str) -> dict:
    body = json.loads((SCHEMA_DIR / TARGETS[target][2]).read_text())
    body.setdefault("settings", {})
    body["settings"]["index.number_of_shards"] = int(env["os"]["count"])
    body["settings"]["index.number_of_replicas"] = int(env["os"].get("replicas", 0))
    from ..tuning import os_create_settings
    body["settings"].update(os_create_settings(env, target))     # T1 only: env `tuning` (empty in T0)
    return body


def identity_ppl(index: str, target: str) -> str:
    c = "length(body)" if target in ("logs", "qlogs") else "duration_ns % 1000003"
    return (f"source={index} | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = {c} "
            "| stats count() as n, sum(a) as s1, sum(b) as s2, sum(c) as s3")


def _identity_dict(target, n, s1, s2, s3):
    k3 = "sum_body_chars" if target in ("logs", "qlogs") else "sum_duration_mod_p"
    return {"count": int(n), "sum_rid_mod_p": int(s1), "sum_rid7919_mod_p": int(s2), k3: int(s3)}


def _bulk_file(job):
    """Load one Parquet file. job = (path, shape, index, endpoint, region[, opts]); opts (optional): `progress`
    (directory: one JSON line per bulk request with its end time, latency, docs, bytes and status), `deadline`
    (epoch seconds: stop before the next bulk once passed; the file is then reported as partial) and `bulk_bytes`."""
    path, shape, index, endpoint, region = job[:5]
    opts = job[5] if len(job) > 5 else {}
    limit = int(opts.get("bulk_bytes") or BULK_BYTES)
    deadline = opts.get("deadline")
    prog = None
    if opts.get("progress"):
        os.makedirs(opts["progress"], exist_ok=True)
        prog = open(os.path.join(opts["progress"], "bulks-%d.jsonl" % os.getpid()), "a", buffering=1)
    o = OsHttp(endpoint, region)
    action = json.dumps({"index": {"_index": index}}).encode() + b"\n"
    pre = opts.get("prebuilt")              # {"entry": manifest file entry, "bucket": .., "prefix": ..}
    bulk_path = "/%s/_bulk" % index if pre else "/_bulk"   # pre-built bodies carry no index name
    # only what the loader reads back (signed query strings must be percent-encoded)
    bulk_path += "?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type"
    st = {"file": os.path.basename(path), "docs": 0, "bulks": 0, "retries_429": 0, "other_retries": 0,
          "item_retries_429": 0, "item_errors": 0, "error_samples": [], "bulk_bytes_max": 0}
    t0 = time.monotonic()
    buf, nbytes = [], 0

    def post(body):
        delay = 1.0
        for _ in range(40):
            t1 = time.time()
            code, j = o.json("POST", bulk_path, body, timeout_s=300, ndjson=True)
            if prog:
                codes = [next(iter(it.values())).get("status", 200) for it in (j.get("items") or [])] \
                    if isinstance(j, dict) and j.get("errors") else []
                prog.write(json.dumps({"t": round(time.time(), 3), "lat": round(time.time() - t1, 4), "index": index,
                                       "docs": body.count(b"\n") // 2, "bytes": len(body), "code": code,
                                       "items_429": sum(1 for c in codes if c == 429),
                                       "items_err": sum(1 for c in codes if c >= 300 and c != 429)}) + "\n")
            if code == 429 or code in (0, 502, 503, 504):
                st["retries_429" if code == 429 else "other_retries"] += 1
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            return code, j
        return code, j

    def flush(raw=None):
        nonlocal buf, nbytes
        if raw is not None:                 # a pre-built body: split into lines only when items must be re-sent
            pending, nbytes = None, len(raw)
        elif not buf:
            return
        else:
            pending = buf
        st["bulk_bytes_max"] = max(st["bulk_bytes_max"], nbytes)
        for attempt in range(10):
            body = raw if pending is None else b"".join(pending)
            code, j = post(body)
            if pending is None and (code == 0 or code >= 300 or j.get("errors")):
                pending = [x + b"\n" for x in raw.rstrip(b"\n").split(b"\n")]
            st["bulks"] += 1
            if code == 0 or code >= 300:
                st["item_errors"] += len(pending) // 2
                st["error_samples"].append(str(j)[:500])
                break
            if not j.get("errors"):
                break
            retry = []
            for k, it in enumerate(j["items"]):
                r = next(iter(it.values()))
                s = r.get("status", 200)
                if s == 429:
                    retry += pending[2 * k: 2 * k + 2]
                elif s >= 300:
                    st["item_errors"] += 1
                    if len(st["error_samples"]) < 5:
                        st["error_samples"].append(json.dumps(r.get("error"))[:500])
            if not retry:
                break
            st["item_retries_429"] += len(retry) // 2
            pending = retry
            time.sleep(min(2 ** attempt, 30))
        else:
            st["item_errors"] += len(pending) // 2
        buf, nbytes = [], 0

    st["partial"] = False
    if pre:
        from .prebuilt import iter_bodies
        for raw, nd in iter_bodies({"region": region}, pre["entry"], pre["bucket"], pre["prefix"]):
            if deadline and time.time() >= deadline:
                st["partial"] = True
                break
            flush(raw)
            st["docs"] += nd
        buf, nbytes = [], 0
        st["wall_s"] = round(time.monotonic() - t0, 3)
        st["index"] = index
        st["prebuilt"] = pre["entry"]["path"]
        if prog:
            prog.close()
        return st
    pf = pq.ParquetFile(path)
    for batch in pf.iter_batches(batch_size=20000):
        if deadline and time.time() >= deadline:
            st["partial"] = True
            break
        for doc in docs(batch, shape):
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
            if buf and nbytes + len(line) + len(action) > limit:
                flush()
                if deadline and time.time() >= deadline:
                    st["partial"] = True
                    break
            buf += [action, line]
            nbytes += len(action) + len(line)
            st["docs"] += 1
        if st["partial"]:
            break
    if st["partial"]:
        st["docs"] -= len(buf) // 2          # the unsent tail of a stopped file is not loaded
        buf, nbytes = [], 0
    flush()
    st["wall_s"] = round(time.monotonic() - t0, 3)
    st["index"] = index
    if prog:
        prog.close()
    return st


class OsLoader:
    system = "os"

    def ensure_index(self, env: dict, target: str, *, recreate=False) -> dict:
        o = os_http(env)
        idx = names(env)[TARGETS[target][0]]
        code, _ = o.json("HEAD", f"/{idx}")
        if code == 200 and recreate:
            o.json("DELETE", f"/{idx}")
            code = 404
        if code == 200:
            return {"index": idx, "created": False}
        code, j = o.json("PUT", f"/{idx}", index_body(env, target))
        if code >= 300:
            raise RuntimeError(f"create index {idx}: HTTP {code} {json.dumps(j)[:1500]}")
        return {"index": idx, "created": True}

    def load(self, env: dict, dataset_manifest: dict, target: str, files: list, out_dir: str) -> dict:
        key, shape, _ = TARGETS[target]
        self.ensure_index(env, target)
        idx = names(env)[key]
        o = os_http(env)
        procs = int(env.get("loader", {}).get("os_procs", 8))
        jobs = [(f, target if target == "qlogs" else shape, idx, o.endpoint, env["region"]) for f in files]
        t0 = time.monotonic()
        with get_context("spawn").Pool(min(procs, max(1, len(jobs)))) as pool:
            res = pool.map(_bulk_file, jobs, chunksize=1)
        wall = time.monotonic() - t0
        from ..tuning import os_after_load
        os_after_load(env, idx, o)
        rc, rj = o.json("POST", f"/{idx}/_refresh", timeout_s=600)
        tot = {k: sum(r[k] for r in res) for k in ("docs", "bulks", "retries_429", "other_retries",
                                                     "item_retries_429", "item_errors")}
        out = {"system": "os", "target": target, "index": idx, "files": len(files), "procs": procs, "totals": tot,
               "bulk_bytes_max": max([r["bulk_bytes_max"] for r in res] or [0]), "wall_s": round(wall, 3),
               "refresh": {"status": rc, "shards": rj.get("_shards") if isinstance(rj, dict) else None},
               "per_file": res}
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"load-os-{target}.json").write_text(json.dumps(out, indent=1))
        return out

    def identity(self, env: dict, target: str) -> dict:
        from ..backends.ppl import PplBackend
        idx = names(env)[TARGETS[target][0]]
        r = PplBackend(env).execute(identity_ppl(idx, target), timeout_s=600, query_id=f"identity-{idx}")
        if r.status != "ok":
            return {"system": "os", "target": target, "index": idx, "error": r.error}
        row = dict(zip(r.columns, r.rows[0]))
        return {"system": "os", "target": target, "index": idx,
                **_identity_dict(target, row["n"], row["s1"] or 0, row["s2"] or 0, row["s3"] or 0)}

    def drop(self, env: dict, target: str) -> dict:
        idx = names(env)[TARGETS[target][0]]
        code, j = os_http(env).json("DELETE", f"/{idx}")
        return {"index": idx, "status": code}

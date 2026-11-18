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
           "qlogs": ("os_qlogs", "logs", "obench-qlogs-index.json"),
           # D-100: the suite Q documents in an index with the AWS logs template's settings
           "qlogs_tpl": ("os_qlogs_tpl", "logs", "obench-qlogs-tpl-index.json")}
QLOGS_SHAPES = ("qlogs", "qlogs_tpl")      # targets whose documents have the suite Q shape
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
    c = "length(body)" if target in ("logs",) + QLOGS_SHAPES else "duration_ns % 1000003"
    return (f"source={index} | eval a = row_id % 1000003, b = (row_id * 7919) % 1000003, c = {c} "
            "| stats count() as n, sum(a) as s1, sum(b) as s2, sum(c) as s3")


def _identity_dict(target, n, s1, s2, s3):
    k3 = "sum_body_chars" if target in ("logs",) + QLOGS_SHAPES else "sum_duration_mod_p"
    return {"count": int(n), "sum_rid_mod_p": int(s1), "sum_rid7919_mod_p": int(s2), k3: int(s3)}


AMBIGUOUS = (0, 502, 503, 504)     # no response or a gateway error: the bulk may or may not have been applied
RESOLVE = {"settle_s": 90.0, "poll_s": 30.0, "max_s": 900.0}


class AmbiguousBulkError(RuntimeError):
    """An ambiguous bulk whose documents could not be made exactly-once (duplicates, or no stable reading)."""


def doc_ids(pairs: list) -> list:
    """row_id of every document of a bulk given as [action line, document line, ...]."""
    return [int(json.loads(pairs[k + 1])["row_id"]) for k in range(0, len(pairs), 2)]


def present_ids(o, index: str, lo: int, hi: int, page: int = 5000) -> list:
    """row_id values the index holds in [lo, hi], duplicates included (PPL, `page` ids per query)."""
    out = []
    for a in range(lo, hi + 1, page):
        b = min(hi, a + page - 1)
        q = "source=%s | where row_id >= %d and row_id <= %d | fields row_id | head 10000" % (index, a, b)
        code, j = o.json("POST", "/_plugins/_ppl", {"query": q}, timeout_s=300)
        if code != 200 or "datarows" not in j:
            raise RuntimeError("row_id check on %s: HTTP %s %s" % (index, code, str(j)[:300]))
        rows = [int(r[0]) for r in j["datarows"]]
        if len(rows) >= 10000:
            raise AmbiguousBulkError("row_id check on %s: %d or more documents in [%d, %d]" % (index, len(rows), a, b))
        out += rows
    return out


def resolve_ambiguous(o, index: str, pairs: list, *, settle_s: float = 90.0, poll_s: float = 30.0,
                      max_s: float = 900.0, sleep=time.sleep, clock=time.monotonic) -> tuple:
    """After an ambiguous bulk: refresh and read which of its documents (by row_id) the index holds until two
    readings at least `poll_s` apart agree and `settle_s` has passed (a request the gateway gave up on may still be
    applied). Returns (pairs still to send, record). A document present twice cannot be undone (no deletes on the
    columnar path): AmbiguousBulkError, so the load fails at once instead of after the full load."""
    ids = doc_ids(pairs)
    want = set(ids)
    lo, hi = min(ids), max(ids)
    t0 = clock()
    prev, reads = None, 0
    while True:
        sleep(poll_s)
        o.json("POST", "/%s/_refresh" % index, timeout_s=600)
        got = sorted(x for x in present_ids(o, index, lo, hi) if x in want)
        reads += 1
        if prev is not None and got == prev and clock() - t0 >= settle_s:
            break
        if clock() - t0 > max_s:
            raise AmbiguousBulkError("%s: no stable reading of rows %d..%d within %.0f s" % (index, lo, hi, max_s))
        prev = got
    seen = {}
    for x in got:
        seen[x] = seen.get(x, 0) + 1
    dups = sum(c - 1 for c in seen.values() if c > 1)
    rec = {"rows": [lo, hi], "docs": len(ids), "present": len(seen), "duplicates": dups, "reads": reads,
           "waited_s": round(clock() - t0, 1)}
    if dups:
        raise AmbiguousBulkError("%s: %d documents of rows %d..%d are indexed twice" % (index, dups, lo, hi))
    missing = []
    for k, x in enumerate(ids):
        if x not in seen:
            missing += pairs[2 * k: 2 * k + 2]
    rec["resent"] = len(missing) // 2
    rec["outcome"] = "applied" if not missing else ("not applied" if len(seen) == 0 else "partly applied")
    return missing, rec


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
    abort_file = os.path.join(opts["progress"], "ABORT") if opts.get("progress") else None
    action = json.dumps({"index": {"_index": index}}).encode() + b"\n"
    pre = opts.get("prebuilt")              # {"entry": manifest file entry, "bucket": .., "prefix": ..}
    bulk_path = "/%s/_bulk" % index if pre else "/_bulk"   # pre-built bodies carry no index name
    # only what the loader reads back
    bulk_path += "?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type"
    st = {"file": os.path.basename(path), "docs": 0, "bulks": 0, "retries_429": 0, "other_retries": 0,
          "item_retries_429": 0, "item_errors": 0, "error_samples": [], "bulk_bytes_max": 0}
    t0 = time.monotonic()
    buf, nbytes = [], 0

    def post(body):
        """POST one body; 429 (nothing applied) is retried with backoff. An ambiguous outcome (no response, 502,
        503, 504: the bulk may or may not have been applied) is returned to the caller, never re-sent blindly."""
        delay = 1.0
        for _ in range(40):
            t1 = time.time()
            code, j = o.json("POST", bulk_path, body, timeout_s=300, ndjson=True)
            if prog and code not in AMBIGUOUS:     # recorded by flush() once resolved (D-69)
                codes = [next(iter(it.values())).get("status", 200) for it in (j.get("items") or [])] \
                    if isinstance(j, dict) and j.get("errors") else []
                prog.write(json.dumps({"t": round(time.time(), 3), "lat": round(time.time() - t1, 4), "index": index,
                                       "docs": body.count(b"\n") // 2, "bytes": len(body), "code": code,
                                       "items_429": sum(1 for c in codes if c == 429),
                                       "items_err": sum(1 for c in codes if c >= 300 and c != 429)}) + "\n")
            if code == 429:
                st["retries_429"] += 1
                time.sleep(delay)
                delay = min(delay * 2, 30)
                continue
            if code in AMBIGUOUS:
                st["other_retries"] += 1
                return code, dict(j or {}, _latency_s=round(time.time() - t1, 3), _t=round(time.time(), 3),
                                  _bytes=len(body))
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
        if abort_file and os.path.exists(abort_file):
            raise AmbiguousBulkError("load aborted: another file of this client could not be resolved exactly")
        st["bulk_bytes_max"] = max(st["bulk_bytes_max"], nbytes)
        for attempt in range(10):
            body = raw if pending is None else b"".join(pending)
            code, j = post(body)
            if pending is None and (code == 0 or code >= 300 or j.get("errors")):
                pending = [x + b"\n" for x in raw.rstrip(b"\n").split(b"\n")]
            st["bulks"] += 1
            if code in AMBIGUOUS:
                # resolved by checking which documents of this bulk the index holds (D-69)
                try:
                    missing, rec = resolve_ambiguous(o, index, pending, **RESOLVE)
                except AmbiguousBulkError:
                    if abort_file:
                        open(abort_file, "w").write(st["file"])
                    raise
                rec.update(code=code, error=str(j.get("error") or j.get("_text") or "")[:300],
                           latency_s=j.get("_latency_s"))
                st.setdefault("ambiguous", []).append(rec)
                if prog and rec["present"]:
                    # the documents the index holds are rows and no error, as for an applied ClickHouse insert
                    prog.write(json.dumps({"t": j.get("_t"), "lat": j.get("_latency_s"), "index": index,
                                           "docs": rec["present"],
                                           "bytes": round(j.get("_bytes", 0) * rec["present"] / rec["docs"]),
                                           "code": 200, "ambiguous_code": code, "items_429": 0,
                                           "items_err": 0}) + "\n")
                if not missing:
                    break
                pending = missing
                continue
            if code >= 300:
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
            if prog and code in AMBIGUOUS:      # still missing after the last resend: a failed request
                prog.write(json.dumps({"t": j.get("_t"), "lat": j.get("_latency_s"), "index": index,
                                       "docs": len(pending) // 2, "bytes": j.get("_bytes", 0), "code": code,
                                       "items_429": 0, "items_err": 0}) + "\n")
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
        jobs = [(f, "qlogs" if target in QLOGS_SHAPES else shape, idx, o.endpoint, env["region"]) for f in files]
        t0 = time.monotonic()
        with get_context("spawn").Pool(min(procs, max(1, len(jobs)))) as pool:
            res = pool.map(_bulk_file, jobs, chunksize=1)
        wall = time.monotonic() - t0
        t_ack = time.time()
        from ..tuning import os_after_load
        os_after_load(env, idx, o)
        from ..drivers.ingest import queryable
        sig = "logs" if target in QLOGS_SHAPES else shape
        whole = len(files) == sum(1 for f in (dataset_manifest or {}).get("files", []) if f.get("signal") == sig)
        q = (queryable(env, "os", {"manifest": dataset_manifest}, {target: t_ack}).get(target) or {}) if whole else {}
        rc, rj = o.json("POST", f"/{idx}/_refresh", timeout_s=600)   # after the natural refresh was measured
        tot = {k: sum(r[k] for r in res) for k in ("docs", "bulks", "retries_429", "other_retries",
                                                     "item_retries_429", "item_errors")}
        tot["ambiguous"] = sum(len(r.get("ambiguous") or []) for r in res)
        out = {"system": "os", "target": target, "index": idx, "files": len(files), "procs": procs, "totals": tot,
               "last_ack_wall": t_ack, **q,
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

# SPDX-License-Identifier: Apache-2.0
"""OpenSearch loader: canonical Parquet -> `_bulk` NDJSON in bodies up to 10 MB, one process per file, files in
manifest order. Request-level 429s are retried with exponential backoff; per-item 429s are re-sent until accepted
(bounded). A failed item with a transient status (500, 502, 503) or a transient shard or node error type is re-sent
alone, with backoff, for at most ITEM_RETRY_ROUNDS rounds (D-169: a failed item is not indexed, so re-sending it
cannot duplicate a row); a 4xx item error (mapping, parse) is never re-sent. Every failed item is counted per bulk by
status and error type, with the first reason (values removed). A bulk without a response or with a gateway error (502/503/504) may or may not have been applied: the
indices have no row id to read that back, so the load stops (AmbiguousBulkError). Every retry and every item error
is counted and reported, and so are the attribute values the index cannot take as they are (`unmapped`).

Before a load the pre-load check (preload_check, obench.loaders.layoutcheck) must find no attribute key the index
layout cannot hold. The row check (G-03, obench.rowcheck) runs in PPL, because the Optimized engine has no `_count`
API. After every load: G-21 (merge_check) and G-22 (mapping_check, the live mapping of each loaded index against its
schema file's rules, obench.osmapping).
"""
from __future__ import annotations

import json
import os
import time
from multiprocessing import get_context
from pathlib import Path

import pyarrow.parquet as pq

from .. import osmapping
from ..backends.ppl import OsHttp, os_http
from ..env import REPO, names
from .osdocs import docs

BULK_BYTES = 10 * 1024 * 1024
TARGETS = {"logs": ("os_logs", "logs", osmapping.FILES["logs"]),
           "spans": ("os_spans", "spans", osmapping.FILES["spans"])}
SCHEMA_DIR = REPO / "schemas" / "opensearch"
CLUSTER_SETTINGS = SCHEMA_DIR / "cluster-settings.json"


def layout(env: dict, manifest: dict | None = None) -> str:
    """The index layout a load uses (D-164, obench.osmapping): the dataset manifest's when given, which must agree
    with the run's (env); else the run's, and a run that names none raises (osmapping.run_layout)."""
    if manifest is None:
        return osmapping.run_layout(env)
    run = osmapping.env_layout(env)
    ds = osmapping.layout_of(manifest)
    if run and run != ds:
        raise RuntimeError("the dataset needs the %s index layout, the run's indexes have the %s layout" % (ds, run))
    return ds


def index_body(env: dict, target: str, layout_: str | None = None) -> dict:
    """The index body as written in the schema file of the layout (shards, replicas and every setting included);
    T1 tuning settings (env `tuning`, empty in T0) are added on top."""
    body = osmapping.body(TARGETS[target][1], layout_ or layout(env))
    body.setdefault("settings", {})
    from ..tuning import os_create_settings
    body["settings"].update(os_create_settings(env, target))     # T1 only: env `tuning` (empty in T0)
    return body


AMBIGUOUS = (0, 502, 503, 504)     # no response or a gateway error: the bulk may or may not have been applied
# D-169: item errors that say nothing was written for the item and that a later attempt can succeed
TRANSIENT_ITEM_STATUS = (500, 502, 503)
TRANSIENT_ITEM_TYPES = ("unavailable_shards_exception", "node_not_connected_exception",
                        "primary_shard_not_active_exception", "circuit_breaking_exception",
                        "es_rejected_execution_exception", "opensearch_rejected_execution_exception",
                        "node_closed_exception", "no_shard_available_action_exception", "connect_transport_exception",
                        "receive_timeout_transport_exception", "shard_not_found_exception",
                        "retry_on_primary_exception", "process_cluster_event_timeout_exception")
ITEM_RETRY_ROUNDS = 5


def item_class(status: int, etype: str | None) -> str:
    """ok, 429 (re-sent as before), transient (re-sent for at most ITEM_RETRY_ROUNDS rounds) or error. A 4xx other
    than 429 (a mapping or parse error) is always an error."""
    if status < 300:
        return "ok"
    if status == 429:
        return "429"
    if 400 <= status < 500:
        return "error"
    if status in TRANSIENT_ITEM_STATUS or (etype or "") in TRANSIENT_ITEM_TYPES:
        return "transient"
    return "error"


def clean_reason(r) -> str:
    """An item error reason without data values: quoted text and the field value preview are removed."""
    import re
    t = str(r or "")
    t = re.split(r"(?i)preview of field's value", t)[0]
    t = re.sub(r"'[^']*'", "'…'", t)
    t = re.sub(r'"[^"]*"', '"…"', t)
    return t.strip()[:200]


def item_failures(items) -> dict:
    """{"STATUS TYPE": n} of the failed items of one bulk response, and the first reason (clean_reason)."""
    by, first = {}, None
    for it in items or []:
        r = next(iter(it.values()))
        st = r.get("status", 200)
        if st < 300:
            continue
        e = r.get("error") if isinstance(r.get("error"), dict) else {}
        k = "%s %s" % (st, e.get("type") or "unknown")
        by[k] = by.get(k, 0) + 1
        if first is None and e.get("reason"):
            first = clean_reason(e.get("reason"))
    return {"by": by, "reason": first}


class AmbiguousBulkError(RuntimeError):
    """A bulk whose outcome is unknown. The target index has no row id, so which of its documents were applied
    cannot be read back; the load stops at once (the row check, G-03, would fail on the difference anyway).
    `info` (D-174): what the client recorded about it: file, index, bulk number, HTTP status, documents, latency and
    error text; `aborted` when the file stopped because another file of the client could not be resolved."""

    def __init__(self, msg, info=None):
        super().__init__(msg, info)          # both in args, so the exception keeps `info` across processes
        self.info = dict(info or {})

    def __str__(self):
        return str(self.args[0]) if self.args else ""


def _bulk_file(job):
    """Load one Parquet file. job = (path, shape, index, endpoint, region[, opts]); opts (optional): `progress`
    (directory: one JSON line per bulk request with its end time, latency, docs, bytes and status), `deadline`
    (epoch seconds: stop before the next bulk once passed; the file is then reported as partial), `bulk_bytes`,
    `layout` (the index layout of the documents, D-164; required for a Parquet file of any shape, a file without one
    raises) and `basic_auth_file` (D-171: an external domain's credentials file, OsHttp.auth_opts; absent: SigV4)."""
    path, shape, index, endpoint, region = job[:5]
    opts = job[5] if len(job) > 5 else {}
    limit = int(opts.get("bulk_bytes") or BULK_BYTES)
    deadline = opts.get("deadline")
    prog = None
    if opts.get("progress"):
        os.makedirs(opts["progress"], exist_ok=True)
        prog = open(os.path.join(opts["progress"], "bulks-%d.jsonl" % os.getpid()), "a", buffering=1)
    o = OsHttp(endpoint, region, **({"basic_auth_file": opts["basic_auth_file"]} if opts.get("basic_auth_file")
                                    else {}))     # D-171: an external domain's auth; else the SigV4 call as before
    abort_file = os.path.join(opts["progress"], "ABORT") if opts.get("progress") else None
    action = json.dumps({"index": {"_index": index}}).encode() + b"\n"
    pre = opts.get("prebuilt")              # {"entry": manifest file entry, "bucket": .., "prefix": ..}
    bulk_path = "/%s/_bulk" % index if pre else "/_bulk"   # pre-built bodies carry no index name
    # only what the loader reads back
    bulk_path += "?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type%2Citems.%2A.error.reason"
    st = {"file": os.path.basename(path), "docs": 0, "bulks": 0, "retries_429": 0, "other_retries": 0,
          "item_retries_429": 0, "item_errors": 0, "error_samples": [], "bulk_bytes_max": 0,
          "item_retries_transient": 0, "item_failures": {}, "item_failure_reason": None}
    t0 = time.monotonic()
    buf, nbytes = [], 0

    def post(body, retry_transient=False, last=False):
        """POST one body; 429 (nothing applied) is retried with backoff. An ambiguous outcome (no response, 502,
        503, 504: the bulk may or may not have been applied) is returned to the caller, never re-sent blindly.
        `retry_transient`: the transient failed items of this response will be re-sent (items_retry), else they
        count as errors (items_err); `last`: no item of this response is re-sent, so its 429 items are errors too."""
        delay = 1.0
        for _ in range(40):
            t1 = time.time()
            code, j = o.json("POST", bulk_path, body, timeout_s=300, ndjson=True)
            if prog and code not in AMBIGUOUS:     # an ambiguous request is recorded by flush()
                its = (j.get("items") or []) if isinstance(j, dict) and j.get("errors") else []
                cls = [item_class(r.get("status", 200), (r.get("error") or {}).get("type")
                                  if isinstance(r.get("error"), dict) else None)
                       for r in (next(iter(it.values())) for it in its)]
                n_tr = sum(1 for c in cls if c == "transient")
                rec = {"t": round(time.time(), 3), "lat": round(time.time() - t1, 4), "index": index,
                       "docs": body.count(b"\n") // 2, "bytes": len(body), "code": code,
                       "items_429": 0 if last else sum(1 for c in cls if c == "429"),
                       "items_err": sum(1 for c in cls if c == "error") + (0 if retry_transient else n_tr) +
                       (sum(1 for c in cls if c == "429") if last else 0),
                       "items_retry": n_tr if retry_transient else 0}
                if its and any(c != "ok" for c in cls):
                    f = item_failures(its)
                    rec["failures"], rec["reason"] = f["by"], f["reason"]
                prog.write(json.dumps(rec) + "\n")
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
            raise AmbiguousBulkError("load aborted: another file of this client could not be resolved exactly",
                                     {"file": st["file"], "index": index, "aborted": True, "bulk": st["bulks"]})
        st["bulk_bytes_max"] = max(st["bulk_bytes_max"], nbytes)
        tr_rounds = 0
        for attempt in range(10):
            body = raw if pending is None else b"".join(pending)
            code, j = post(body, retry_transient=tr_rounds < ITEM_RETRY_ROUNDS and attempt < 9, last=attempt == 9)
            if pending is None and (code == 0 or code >= 300 or j.get("errors")):
                pending = [x + b"\n" for x in raw.rstrip(b"\n").split(b"\n")]
            st["bulks"] += 1
            if code in AMBIGUOUS:
                # the index has no row id: which documents of this bulk were applied cannot be read back
                st.setdefault("ambiguous", []).append({"code": code, "docs": len(pending) // 2,
                                                       "error": str(j.get("error") or j.get("_text") or "")[:300],
                                                       "latency_s": j.get("_latency_s"), "outcome": "unresolved"})
                info = {"file": st["file"], "index": index, "bulk": st["bulks"], "code": code,
                        "docs": len(pending) // 2, "latency_s": j.get("_latency_s"), "t": j.get("_t"),
                        "error": st["ambiguous"][-1]["error"]}
                if prog:            # D-174: the file, the bulk number and the error text, as the client saw them
                    prog.write(json.dumps({"t": j.get("_t"), "lat": j.get("_latency_s"), "index": index,
                                           "docs": len(pending) // 2, "bytes": j.get("_bytes", 0), "code": code,
                                           "items_429": 0, "items_err": 0, "file": st["file"],
                                           "bulk": st["bulks"], "error": info["error"]}) + "\n")
                if abort_file:
                    open(abort_file, "w").write(st["file"])
                raise AmbiguousBulkError("%s: bulk of %d documents answered %s; its outcome cannot be checked "
                                         "without a row id" % (index, len(pending) // 2, code), info)
            if code >= 300:
                st["item_errors"] += len(pending) // 2
                st["error_samples"].append(str(j)[:500])
                break
            if not j.get("errors"):
                break
            retry, n_tr = [], 0
            can_tr = tr_rounds < ITEM_RETRY_ROUNDS and attempt < 9
            f = item_failures(j["items"])
            for k_, v in f["by"].items():
                st["item_failures"][k_] = st["item_failures"].get(k_, 0) + v
            if f["reason"] and not st["item_failure_reason"]:
                st["item_failure_reason"] = f["reason"]
            for k, it in enumerate(j["items"]):
                r = next(iter(it.values()))
                s = r.get("status", 200)
                e = r.get("error") if isinstance(r.get("error"), dict) else {}
                c = item_class(s, e.get("type"))
                if c == "429":
                    retry += pending[2 * k: 2 * k + 2]
                elif c == "transient" and can_tr:
                    retry += pending[2 * k: 2 * k + 2]
                    n_tr += 1
                elif c != "ok":
                    st["item_errors"] += 1
                    if len(st["error_samples"]) < 5:
                        st["error_samples"].append(json.dumps({"status": s, "type": e.get("type"),
                                                               "reason": clean_reason(e.get("reason"))})[:500])
            if not retry:
                break
            st["item_retries_429"] += len(retry) // 2 - n_tr
            st["item_retries_transient"] += n_tr
            if n_tr:
                tr_rounds += 1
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
    lay = opts.get("layout")
    if not lay:
        raise RuntimeError("%s: the load names no index layout (opts layout, D-164)" % path)
    pf = pq.ParquetFile(path)
    from collections import Counter
    unmapped = Counter()
    for batch in pf.iter_batches(batch_size=20000):
        if deadline and time.time() >= deadline:
            st["partial"] = True
            break
        for doc in docs(batch, shape, unmapped, lay):
            # allow_nan=False: no NaN or Infinity in a body (D-164; the documents never hold one)
            line = json.dumps(doc, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode() + b"\n"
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
    st["unmapped"] = dict(unmapped)
    if prog:
        prog.close()
    return st


def merge_check(env: dict, indices: list, http=None) -> dict:
    """G-21 (D-146, D-149): the primaries' merge and segment stats of each loaded index. On a composite (Parquet)
    index a merge that fails is counted only in `merges.unreferenced_file_cleanups_performed` (one cleanup per
    failed merge); the segments then never merge, and every query and storage figure is read from an unmerged index.
    The gate passes only on complete evidence: per index HTTP 200, a shard header with `failed` 0 and `successful`
    equal to `total` (a partial response leaves shards out of the sums), and the counter present in the primaries;
    it fails when the count is above 0, when any of that is missing, or when no index is given. `_shards` is
    recorded per index."""
    o = http or os_http(env)
    out, problems = {}, []
    if not indices:
        problems.append("no index to check")
    for idx in indices:
        code, j = o.json("GET", "/%s/_stats/merge,segments" % idx, timeout_s=120)
        j = j if isinstance(j, dict) else {}
        sh = j.get("_shards") if isinstance(j.get("_shards"), dict) else None
        pri = ((j.get("indices") or {}).get(idx) or {}).get("primaries")
        if code != 200 or not pri:
            problems.append("%s: merge stats not readable (HTTP %s)" % (idx, code))
            out[idx] = {"http": code, "shards": sh}
            continue
        m, s = pri.get("merges") or {}, pri.get("segments") or {}
        rec = {"merges_total": m.get("total"), "merge_time_ms": m.get("total_time_in_millis"),
               "failed_merge_cleanups": m.get("unreferenced_file_cleanups_performed"),
               "segments": s.get("count"), "shards": sh}
        out[idx] = rec
        if sh is None or not isinstance(sh.get("total"), int) or sh.get("failed") != 0 or \
                sh.get("successful") != sh.get("total") or not sh.get("total"):
            problems.append("%s: incomplete shard response (_shards %s): the sums leave shards out" % (
                idx, json.dumps(sh, sort_keys=True) if sh is not None else "missing"))
        if rec["failed_merge_cleanups"] is None:
            problems.append("%s: merges.unreferenced_file_cleanups_performed missing from the primaries: failed merges "
                            "cannot be counted" % idx)
        elif rec["failed_merge_cleanups"] > 0:
            problems.append("%s: %s of %s merges failed (unreferenced_file_cleanups_performed), %s segments" % (
                idx, rec["failed_merge_cleanups"], rec["merges_total"], rec["segments"]))
    return {"gate": "G-21", "status": "fail" if problems else "pass", "detail": "; ".join(problems),
            "indices": out}


def mapping_check(env: dict, indices: dict, http=None) -> dict:
    """G-22: the live `_mapping` of each loaded index ({target: index}) against the rules of its schema file
    (obench.osmapping.check): every field of the type its rule gives, no field that no rule gives, the field count
    within `index.mapping.total_fields.limit`. The field list and types are recorded per index. Fails on any
    problem, on an unreadable mapping, and when no index is given."""
    o = http or os_http(env)
    out, problems = {}, []
    if not indices:
        problems.append("no index to check")
    for target, idx in indices.items():
        code, j = o.json("GET", "/%s/_mapping" % idx, timeout_s=120)
        live = ((j or {}).get(idx) or {}).get("mappings") if isinstance(j, dict) else None
        sc, sj = o.json("GET", "/%s/_settings?include_defaults=true&flat_settings=true" % idx, timeout_s=120)
        st = ((sj or {}).get(idx) or {}) if isinstance(sj, dict) else {}
        lim = (st.get("settings") or {}).get("index.mapping.total_fields.limit") or \
            (st.get("defaults") or {}).get("index.mapping.total_fields.limit")
        if code != 200 or not isinstance(live, dict):
            problems.append("%s: mapping not readable (HTTP %s)" % (idx, code))
            out[idx] = {"http": code}
            continue
        r = osmapping.check(osmapping.body(target, layout(env)), live, int(lim) if lim else None)
        r["limit_source"] = "index settings" if lim else "default (not readable: HTTP %s)" % sc
        out[idx] = dict(r, target=target)
        problems += ["%s: %s" % (idx, x) for x in r["problems"][:20]]
    return {"gate": "G-22", "status": "fail" if problems else "pass",
            "detail": "; ".join(problems)[:2000], "indices": out}


def preload_check(ds: dict, targets: list, env: dict | None = None) -> dict:
    """The pre-load check for the targets about to load: the dataset's attribute types against the bodies of its
    layout (D-164, obench.osmapping.types_check), then obench.loaders.layoutcheck. Raises RuntimeError on a type
    mismatch or an attribute key the index layout cannot hold."""
    from . import layoutcheck
    lay = layout(env or {}, ds.get("manifest"))
    sigs = sorted(set(targets))
    tbad = [x for s in sigs for x in osmapping.types_check(ds.get("manifest"), s, lay)]
    if tbad:
        raise RuntimeError("pre-load check: the dataset's attribute_types differ from the %s index bodies: %s"
                           % (lay, "; ".join(tbad)[:800]))
    res = layoutcheck.check(ds, sigs, {s: osmapping.body(s, lay) for s in sigs})
    bad = layoutcheck.failures(res)
    if bad:
        raise RuntimeError("pre-load check: attribute keys the index layout cannot hold: %s" % "; ".join(bad)[:800])
    return {"ok": True, "layout": lay, "signals": res}


def apply_cluster_settings(env: dict) -> dict:
    """PUT the persistent cluster settings of schemas/opensearch/cluster-settings.json and read them back."""
    body = json.loads(CLUSTER_SETTINGS.read_text())
    o = os_http(env)
    code, j = o.json("PUT", "/_cluster/settings", body)
    rc, rj = o.json("GET", "/_cluster/settings?flat_settings=true")
    got = (rj or {}).get("persistent") or {} if isinstance(rj, dict) else {}
    want = {k: str(v) for k, v in body["persistent"].items()}
    return {"status": code, "settings": body["persistent"], "read_back": {k: got.get(k) for k in want},
            "ok": code == 200 and all(str(got.get(k)) == v for k, v in want.items())}


class OsLoader:
    system = "os"

    def ensure_index(self, env: dict, target: str, *, recreate=False, layout_: str | None = None) -> dict:
        o = os_http(env)
        idx = names(env)[TARGETS[target][0]]
        code, _ = o.json("HEAD", f"/{idx}")
        if code == 200 and recreate:
            o.json("DELETE", f"/{idx}")
            code = 404
        if code == 200:
            return {"index": idx, "created": False}
        code, j = o.json("PUT", f"/{idx}", index_body(env, target, layout_))
        if code >= 300:
            raise RuntimeError(f"create index {idx}: HTTP {code} {json.dumps(j)[:1500]}")
        return {"index": idx, "created": True}

    def load(self, env: dict, dataset_manifest: dict, target: str, files: list, out_dir: str) -> dict:
        key, shape, _ = TARGETS[target]
        lay = layout(env, dataset_manifest)        # D-164: the dataset's layout
        self.ensure_index(env, target, layout_=lay)
        idx = names(env)[key]
        o = os_http(env)
        procs = int(env.get("loader", {}).get("os_procs", 8))
        jobs = [(f, shape, idx, o.endpoint, env["region"], {"layout": lay, **getattr(o, "auth_opts", dict)()}) for f in files]
        t0 = time.monotonic()
        with get_context("spawn").Pool(min(procs, max(1, len(jobs)))) as pool:
            res = pool.map(_bulk_file, jobs, chunksize=1)
        wall = time.monotonic() - t0
        t_ack = time.time()
        from ..tuning import os_after_load
        os_after_load(env, idx, o)
        from ..drivers.ingest import queryable
        sig = shape
        whole = len(files) == sum(1 for f in (dataset_manifest or {}).get("files", []) if f.get("signal") == sig)
        q = (queryable(env, "os", {"manifest": dataset_manifest}, {target: t_ack}).get(target) or {}) if whole else {}
        rc, rj = o.json("POST", f"/{idx}/_refresh", timeout_s=600)   # after the natural refresh was measured
        tot = {k: sum(r.get(k, 0) for r in res) for k in ("docs", "bulks", "retries_429", "other_retries",
                                                            "item_retries_429", "item_errors",
                                                            "item_retries_transient")}
        tot["item_failures"] = {}
        for r in res:
            for k, v in (r.get("item_failures") or {}).items():
                tot["item_failures"][k] = tot["item_failures"].get(k, 0) + v
        tot["item_failure_reason"] = next((r["item_failure_reason"] for r in res if r.get("item_failure_reason")),
                                          None)
        tot["ambiguous"] = sum(len(r.get("ambiguous") or []) for r in res)
        unm = {}
        for r in res:
            for k, v in (r.get("unmapped") or {}).items():
                unm[k] = unm.get(k, 0) + v
        out = {"system": "os", "target": target, "index": idx, "files": len(files), "procs": procs, "totals": tot,
               "last_ack_wall": t_ack, **q,
               "bulk_bytes_max": max([r["bulk_bytes_max"] for r in res] or [0]), "wall_s": round(wall, 3),
               "refresh": {"status": rc, "shards": rj.get("_shards") if isinstance(rj, dict) else None},
               "unmapped": unm, "per_file": res}
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        Path(out_dir, f"load-os-{target}.json").write_text(json.dumps(out, indent=1))
        if unm:
            # D-142: every system must hold the same values; a value the index cannot take as it is fails the load
            out["error"] = "unmapped attribute values: %s" % json.dumps(dict(sorted(unm.items())))[:600]
        return out

    def row_check(self, env: dict, target: str, expected: dict | None = None) -> dict:
        """The G-03 reading of one index (obench.rowcheck)."""
        from ..rowcheck import read_os
        return read_os(env, names(env)[TARGETS[target][0]], target)

    def drop(self, env: dict, target: str) -> dict:
        idx = names(env)[TARGETS[target][0]]
        code, j = os_http(env).json("DELETE", f"/{idx}")
        return {"index": idx, "status": code}

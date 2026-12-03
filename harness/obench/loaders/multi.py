# SPDX-License-Identifier: Apache-2.0
"""Multi-client, multi-target bulk load: the TC-ING-01 load at a frozen loader setting and each step of the loader
sweep (obench.sweep).

All targets of a system load at the same time: the files of every target are interleaved (logs, spans, logs, ...)
and dealt round robin to the clients, and each client runs `conc / clients` loaders over its share. OS-OPT: one
loader process per file at a time, `_bulk` requests up to `bulk_mb` MB, so `conc` is the number of bulk requests in
flight. ClickHouse: one `INSERT ... FORMAT Parquet` per file, so `conc` is the number of inserts in flight; inserts
are spread over the nodes. A file of more than SLICE_ROWS rows (tier M: 10M) is sent as consecutive slices of at most
SLICE_ROWS rows, one insert each (D-172); the files of XS and S hold at most SLICE_ROWS rows and are sent whole. The other client is driven over SSH with the run's intra key (as obench.remote); both
clients hold the dataset and the code at the same paths.

Every client writes per-request records (`bulks-*.jsonl` / `inserts.jsonl`) and a 5 s CPU sample of its own host
(`cpu.jsonl`) into its output directory, which the coordinator copies back. `summarize` turns the records into
rows/s and MB/s (aggregate and per target) over a steady window, request latency percentiles, 429s, item errors and
client CPU.

    python -m obench.loaders.multi worker --env ENV --system os|ch|cs --jobs JOBS.json --conc N --out DIR
                                          [--deadline EPOCH] [--bulk-mb 10] [--host-offset K]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import threading
import time
from pathlib import Path

SIGNAL = {"logs": "logs", "spans": "spans", "w2": "w2"}       # D-308
WORKER_PY = "/opt/obench/venv/bin/python"
LIVE_COPY_S = 20.0
# D-172: the largest file of tiers XS and S. A whole-file insert of a 10M-row tier M file (600-700 MB) needs more server
# memory than a node has at the frozen 12 inserts in flight; a slice is the size of the inserts XS and S load cleanly.
SLICE_ROWS = 1_000_000
# D-195: the stop file a client's loaders poll before each request; the coordinator writes it for the other clients
ABORT = "ABORT"
STOP_POLL_S = 2.0


# ---------------------------------------------------------------------------------------------- planning
def interleave(per_target: dict) -> list:
    """[(target, file)] taking one file of each target in turn, so every target loads from the start."""
    lists = {t: list(fs) for t, fs in per_target.items()}
    out = []
    for k in range(max([len(v) for v in lists.values()] or [0])):
        for t, fs in lists.items():
            if k < len(fs):
                out.append((t, fs[k]))
    return out


def deal(jobs: list, n: int) -> list:
    return [jobs[i::n] for i in range(n)]


def split_conc(conc: int, n: int) -> list:
    base, extra = divmod(int(conc), n)
    return [base + (1 if i < extra else 0) for i in range(n)]


def client_names(env: dict) -> list:
    return [c["name"] for c in env.get("clients") or [] if isinstance(c, dict) and c.get("name")]


# ---------------------------------------------------------------------------------------------- CPU sampler
def _cpu_times():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v), idle


def cpu_sampler(path: str, stop: threading.Event, every_s: float = 5.0) -> threading.Thread:
    def run():
        with open(path, "a", buffering=1) as f:
            tot0, idle0 = _cpu_times()
            while not stop.wait(every_s):
                tot, idle = _cpu_times()
                dt = tot - tot0
                if dt > 0:
                    f.write(json.dumps({"t": round(time.time(), 3),
                                        "cpu_pct": round(100.0 * (1 - (idle - idle0) / dt), 2)}) + "\n")
                tot0, idle0 = tot, idle
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


# ---------------------------------------------------------------------------------------------- worker
class _FileAbort:
    """A ClickHouse client's stop flag: set by its own failed insert (which writes the client's ABORT file) or by the
    coordinator's ABORT file when another client of the load stopped (D-195)."""

    def __init__(self, path: str):
        self.path, self.ev = path, threading.Event()

    def set(self):
        self.ev.set()
        try:
            if not os.path.exists(self.path):
                Path(self.path).write_text("ch insert")
        except OSError:
            pass

    def is_set(self) -> bool:
        return self.ev.is_set() or os.path.exists(self.path)


def load_prebuilt_manifest(env, pb: dict) -> dict:
    """{(target, source parquet path relative to the dataset root): manifest entry} of a pre-built bulk set."""
    import boto3
    body = boto3.client("s3", region_name=env["region"]).get_object(
        Bucket=pb["bucket"], Key=pb["prefix"].rstrip("/") + "/manifest.json")["Body"].read()
    import hashlib
    if pb.get("sha256") and hashlib.sha256(body).hexdigest() != pb["sha256"]:
        raise RuntimeError("pre-built manifest sha256 differs from the pinned value")
    man = json.loads(body)
    from .prebuilt import code_hash
    if man.get("code") != code_hash():
        # the bodies are what osdocs.docs wrote when they were built: other document code, other documents
        raise RuntimeError("the pre-built bodies were built by other document code (code %s, current %s): build them "
                           "again for this tree" % (str(man.get("code"))[:12], code_hash()[:12]))
    return {(f["target"], f["source"]): f for f in man["files"]}


def os_layout_opt(env: dict, jobs: list) -> str | None:
    """The index layout an OS-OPT worker passes to every file (D-164): the run's (os_bulk.layout, which raises when
    the run names none); D-360: None for a load of the W2 table alone, whose documents have no W1 layout and whose
    run installs no W1 dataset to name one."""
    if jobs and all(j[0] == "w2" for j in jobs):
        return None
    from .os_bulk import layout
    return layout(env)


def worker_env(env: dict, spec: dict) -> dict:
    """The run env a worker loads with: the coordinator's targets and (D-360) its workload from jobs.json, so the W2
    index and database names hold in a worker that reads env-run.json without them."""
    if spec.get("targets"):
        env["targets"] = spec["targets"]
    if spec.get("workload"):
        env["workload"] = spec["workload"]
    if spec.get("loader_override"):
        # D-437, D-446: a rerun's load-setting override exists only in the coordinator's env (the env file the
        # worker reads is the job's), so it comes with jobs.json
        env["loader"] = dict(env.get("loader") or {}, **spec["loader_override"])
    return env


def _os_worker(env, jobs, conc, out, deadline, bulk_mb, prebuilt=None):
    from multiprocessing import get_context
    from ..backends.ppl import os_http
    from ..env import names
    from .os_bulk import _bulk_file, spec
    o = os_http(env)
    nm = names(env)
    from .os_bulk import layout
    # D-164: the run's index layout (os_layout_opt); D-171: an external domain's auth
    opts = {"progress": out, "deadline": deadline, "bulk_bytes": int(float(bulk_mb) * 1024 * 1024),
            "layout": os_layout_opt(env, jobs), **getattr(o, "auth_opts", dict)()}
    cap = (env.get("loader") or {}).get("os_bulk_resend_cap")         # D-437: a rerun's load-setting override
    if cap:
        opts["resend_cap"] = int(cap)
    entries = load_prebuilt_manifest(env, prebuilt) if prebuilt else None
    work = []
    for j in jobs:
        o_ = dict(opts)
        if entries is not None:
            rel = os.path.relpath(j[1], prebuilt["root"])
            ent = entries[(j[0], rel)]
            o_["prebuilt"] = {"entry": ent, "bucket": prebuilt["bucket"], "prefix": prebuilt["prefix"]}
            if prebuilt.get("rechunk_mb"):       # D-446: the fixed bodies cut again into bulks of the override's size
                o_["prebuilt"]["rechunk_bytes"] = opts["bulk_bytes"]
        if j[0] == "w2":
            o_["layout"] = "w2"             # D-308: the W2 documents have one shape
        work.append((j[1], spec(j[0])[1], nm[spec(j[0])[0]], o.endpoint, env["region"], o_))
    # ProcessPoolExecutor, not multiprocessing.Pool: a loader process that dies (e.g. killed for memory) breaks the
    # executor and is reported, where Pool silently loses the task and waits for it forever
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from concurrent.futures.process import BrokenProcessPool
    res = []
    ex = ProcessPoolExecutor(max_workers=max(1, min(conc, len(work) or 1)), mp_context=get_context("spawn"))
    futs = {ex.submit(_bulk_file, w): w for w in work}
    try:
        for f in as_completed(futs):
            try:
                res.append(f.result())
            except BrokenProcessPool as e:
                res.append({"error": "loader process died: %s" % e, "worker_died": True})
                break
            except Exception as e:  # noqa: BLE001
                # D-174: which file, target and bulk failed and why, as the loader recorded it
                w = futs[f]
                info = dict(getattr(e, "info", None) or {})
                rec = {"target": w[1], "file": os.path.basename(w[0]), "index": w[2]}
                rec.update({k: info[k] for k in ("bulk", "docs", "latency_s", "t", "aborted") if k in info})
                if "code" in info:
                    rec["status"] = info["code"]
                if info.get("error"):
                    rec["reason"] = info["error"]
                rec["error"] = "%s: %s" % (type(e).__name__, e)
                res.append(rec)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return res


_COMPRESSION = {"UNCOMPRESSED": "none"}


def iter_slices(path: str, max_rows: int | None = None):
    """(first row, rows, Parquet bytes) of consecutive slices of a file, each of at most `max_rows` rows (default
    SLICE_ROWS), in file order, with the file's schema and compression (D-172)."""
    import io

    import pyarrow as pa
    import pyarrow.parquet as pq
    max_rows = int(max_rows or SLICE_ROWS)
    pf = pq.ParquetFile(path)
    md = pf.metadata
    comp = md.row_group(0).column(0).compression if md.num_row_groups and md.num_columns else "ZSTD"
    comp = _COMPRESSION.get(comp, comp.lower())
    buf, n, start = [], 0, 0

    def emit():
        sink = io.BytesIO()
        pq.write_table(pa.Table.from_batches(buf), sink, compression=comp)
        return sink.getvalue()
    for b in pf.iter_batches(batch_size=max_rows):
        if buf and n + b.num_rows > max_rows:
            yield start, n, emit()
            start, buf, n = start + n, [], 0
        buf.append(b)
        n += b.num_rows
    if buf:
        yield start, n, emit()


def _ch_worker(env, jobs, conc, out, deadline, host_offset, system="ch"):
    from concurrent.futures import ThreadPoolExecutor

    import pyarrow.parquet as pq

    from ..backends.chhttp import ChHttp
    from .ch_insert import database, insert_settings, insert_sql
    h = ChHttp(env)
    h.size_pool(max(1, conc))               # one pooled connection per insert thread and node
    db = database(env, system)
    lock = threading.Lock()
    abort = _FileAbort(os.path.join(out, ABORT))     # D-195: also set by the coordinator when another client stopped
    ins = insert_settings(env)

    def one(k_job):
        k, job = k_job
        t, f = job[0], job[1]
        manifest_rows = job[2] if len(job) > 2 else None
        if deadline and time.time() >= deadline:
            return {"file": os.path.basename(f), "target": t, "skipped": True}
        if abort.is_set():
            return {"file": os.path.basename(f), "target": t, "error": "load aborted: an insert of this client could "
                    "not be resolved exactly"}
        host = h.hosts[(k + host_offset) % len(h.hosts)]
        pf = pq.ParquetFile(f)
        sql = insert_sql(database(env, system, t), t, pf.schema_arrow.names, system)   # D-308: w2 has its own db
        if pf.metadata.num_rows > SLICE_ROWS:
            return sliced(t, f, manifest_rows, host, sql)
        amb = []
        t0 = time.time()
        with open(f, "rb") as fh:
            st, c, hdr, _, _, err = h.post(sql, params=ins, host=host, data=fh, timeout_s=3600)
        t1 = time.time()
        if err or st != 200:
            # a failed insert may have written rows on some shards, and the tables have no row id to read that back:
            # the client stops sending, and the row check (G-03) shows what is missing
            abort.set()
            amb.append({"status": st, "error": str(err or c[:300].decode("utf-8", "replace"))[:300],
                        "latency_s": round(t1 - t0, 3), "outcome": "unresolved"})
        summ = {}
        try:
            summ = json.loads((hdr or {}).get("X-ClickHouse-Summary") or "{}")
        except ValueError:
            pass
        # rows come from the manifest: X-ClickHouse-Summary written_rows of a Distributed insert also counts the
        # rows written to the local shard tables, so it overstates the rows of the file
        rec = {"t0": round(t0, 3), "t": round(t1, 3), "lat": round(t1 - t0, 3), "target": t, "host": host,
               "file": os.path.basename(f), "bytes": os.path.getsize(f), "status": st,
               "rows": int(manifest_rows if manifest_rows is not None else 0),
               "written_rows": int(summ.get("written_rows") or 0)}
        if amb:
            rec["ambiguous"] = amb
        if err or st != 200:
            rec["error"] = str(err or c[:1500].decode("utf-8", "replace"))[:1500]
        with lock:
            prog.write(json.dumps(rec) + "\n")
        return rec

    def sliced(t, f, manifest_rows, host, sql):
        """D-172: a file of more than SLICE_ROWS rows, one insert per slice. Each slice is one request record (its
        rows, bytes, status); a failed slice is an unresolved insert, as a failed file is, and stops the client, so
        no later slice or file is sent. The file's result sums its slices."""
        recs, err_rec = [], None
        for i, (r0, n, body) in enumerate(iter_slices(f, SLICE_ROWS)):
            if abort.is_set():
                err_rec = {"error": "load aborted: an insert of this client could not be resolved exactly",
                           "slice": i}
                break
            t0 = time.time()
            st, c, hdr, _, _, err = h.post(sql, params=ins, host=host, data=body, timeout_s=3600)
            t1 = time.time()
            summ = {}
            try:
                summ = json.loads((hdr or {}).get("X-ClickHouse-Summary") or "{}")
            except ValueError:
                pass
            rec = {"t0": round(t0, 3), "t": round(t1, 3), "lat": round(t1 - t0, 3), "target": t, "host": host,
                   "file": os.path.basename(f), "slice": i, "row_from": r0, "bytes": len(body), "status": st,
                   "rows": int(n), "written_rows": int(summ.get("written_rows") or 0)}
            if err or st != 200:
                abort.set()
                rec["ambiguous"] = [{"status": st, "error": str(err or c[:300].decode("utf-8", "replace"))[:300],
                                     "latency_s": round(t1 - t0, 3), "outcome": "unresolved", "slice": i}]
                rec["error"] = str(err or c[:1500].decode("utf-8", "replace"))[:1500]
            with lock:
                prog.write(json.dumps(rec) + "\n")
            recs.append(rec)
            if rec.get("error"):
                err_rec = rec
                break
        ok = [r for r in recs if not r.get("error")]
        out_ = {"t0": recs[0]["t0"] if recs else round(time.time(), 3), "t": recs[-1]["t"] if recs else
                round(time.time(), 3), "target": t, "host": host, "file": os.path.basename(f),
                "bytes": os.path.getsize(f), "slices": len(recs), "slice_rows": SLICE_ROWS,
                "rows": int(manifest_rows if manifest_rows is not None else sum(r["rows"] for r in ok)),
                "rows_sent": sum(r["rows"] for r in ok), "written_rows": sum(r["written_rows"] for r in recs)}
        out_["lat"] = round(out_["t"] - out_["t0"], 3)
        if err_rec is not None:
            out_["status"] = err_rec.get("status")
            out_["error"] = err_rec["error"]
            out_["slice"] = err_rec["slice"]         # the slice that failed, or the first one not sent
            amb = [a for r in recs for a in r.get("ambiguous") or []]
            if amb:
                out_["ambiguous"] = amb
        elif manifest_rows is not None and out_["rows_sent"] != int(manifest_rows):
            out_["status"] = 200
            out_["error"] = "the slices of %s hold %d rows, the manifest %d" % (out_["file"], out_["rows_sent"],
                                                                                int(manifest_rows))
        else:
            out_["status"] = 200
        return out_
    with open(os.path.join(out, "inserts.jsonl"), "a", buffering=1) as prog, \
            ThreadPoolExecutor(max_workers=max(1, conc)) as ex:
        res = list(ex.map(one, list(enumerate(jobs))))
    return res


def _ch_ndjson_worker(env, jobs, conc, out, deadline, host_offset, spec, bulk_mb, system="ch"):
    """TC-ING-02 (D-119, D-143): `conc` loader processes, each one source file at a time, one insert per OS-OPT
    `_bulk` body of that file (loaders.ch_ndjson), so `conc` is the number of inserts in flight, as `conc` bulks are
    on OS-OPT."""
    from concurrent.futures import ProcessPoolExecutor, as_completed
    from concurrent.futures.process import BrokenProcessPool
    from multiprocessing import get_context

    from ..osmapping import run_layout
    from .ch_ndjson import ndjson_file
    lay = run_layout(env)          # D-164: the OS-OPT documents of the run's layout cut the bodies
    work = [{"env": env, "target": j[0], "file": j[1], "database": spec["database"], "system": system, "k": k,
             "host_offset": host_offset, "bulk_bytes": int(float(bulk_mb) * 1024 * 1024), "out": out,
             "deadline": deadline, "layout": lay} for k, j in enumerate(jobs)]
    res = []
    ex = ProcessPoolExecutor(max_workers=max(1, min(conc, len(work) or 1)), mp_context=get_context("spawn"))
    futs = [ex.submit(ndjson_file, w) for w in work]
    try:
        for f in as_completed(futs):
            try:
                r = f.result()
            except BrokenProcessPool as e:
                res.append({"error": "loader process died: %s" % e, "worker_died": True})
                break
            except Exception as e:  # noqa: BLE001
                r = {"error": "%s: %s" % (type(e).__name__, e)}
            res.append(r)
            if r.get("error"):           # a failed insert stops the load (no row id to resolve it)
                for x in futs:
                    x.cancel()
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return res


def worker(env_path, system, jobs_path, conc, out, deadline=None, bulk_mb=10, host_offset=0) -> dict:
    from ..cli import load_env
    # many processes ask the instance metadata service at once: give boto3 more time and attempts (inherited by the
    # spawned loader processes)
    os.environ.setdefault("AWS_METADATA_SERVICE_NUM_ATTEMPTS", "10")
    os.environ.setdefault("AWS_METADATA_SERVICE_TIMEOUT", "5")
    env = load_env(env_path)
    spec = json.loads(Path(jobs_path).read_text())
    env = worker_env(env, spec)
    jobs = [list(j) for j in spec["jobs"]]
    os.makedirs(out, exist_ok=True)
    stop = threading.Event()
    cpu_sampler(os.path.join(out, "cpu.jsonl"), stop)
    t0 = time.time()
    if system == "os":
        res = _os_worker(env, jobs, conc, out, deadline, bulk_mb, spec.get("prebuilt"))
    elif spec.get("ch_format") == "ndjson":
        res = _ch_ndjson_worker(env, jobs, conc, out, deadline, host_offset, spec, bulk_mb, system)
    else:
        res = _ch_worker(env, jobs, conc, out, deadline, host_offset, system)
    stop.set()
    failed = [r for r in res if isinstance(r, dict) and r.get("error")]
    summ = {"system": system, "conc": conc, "files": len(jobs), "t0": t0, "t1": time.time(), "per_file": res,
            "failed": len(failed), "worker_died": any(r.get("worker_died") for r in failed)}
    if system == "os":
        # D-448: the settings this loader ran with, as it read them: the reports name a rerun's override as applied
        # only from this record (or jobs.json)
        from .. import loadoverride
        cap = (env.get("loader") or {}).get("os_bulk_resend_cap")
        summ["loader_effective"] = {"bulk_mb": float(bulk_mb), "resend_cap": int(cap) if cap else None,
                                    "resend_rule": "fixed cap (D-437)" if cap else "D-176",
                                    "loader_override": loadoverride.of(env)}
    Path(out, "worker.json").write_text(json.dumps(summ, indent=1, default=str))
    return summ


# ---------------------------------------------------------------------------------------------- coordinator
def _remote_cmd(env):
    from ..remote import _ssh_opts
    return ["ssh", *_ssh_opts(env)]


def prebuilt_set(env: dict, ds: dict) -> dict | None:
    """The pre-built bulk set of a dataset (env datasets.<tier>.prebuilt or datasets_prebuilt.<tier>), with its
    root; None when the tier has none."""
    pb = ((env.get("datasets") or {}).get(ds["tier"]) or {}).get("prebuilt") or \
        (env.get("datasets_prebuilt") or {}).get(ds["tier"])
    return dict(pb, root=ds["root"].rstrip("/")) if pb else None


def no_prebuilt_error(ds: dict) -> RuntimeError:
    return RuntimeError("loader.prebuilt is set but the dataset %s has no pre-built bulk set and the loader setting "
                        "has no Parquet-path setting (os_parquet)" % ds["tier"])


def load_path(env: dict, ds: dict, system: str, ls: dict | None = None) -> dict:
    """Which load path and setting a load of dataset `ds` uses (D-70): {path, conc, bulk_mb, prebuilt, tier}.
    OS-OPT with `loader.prebuilt`: the pre-built path when the tier has a pre-built set; otherwise the Parquet path
    at `loader.os_parquet` (the Parquet sweep's frozen setting). Without that fallback a missing set is an error."""
    ls = ls if ls is not None else (env.get("loader") or {})
    if system != "os":
        return {"path": "parquet", "conc": int(ls.get("ch_procs")), "bulk_mb": float(ls.get("bulk_mb", 10)),
                "prebuilt": None, "tier": ds["tier"]}
    lp = _os_load_path(env, ds, ls)
    mb = ls.get("os_bulk_mb")
    if not mb:
        return lp
    # D-446: a rerun's OpenSearch bulk size replaces the job's on every path; the pre-built bodies are cut again into
    # bulks of that size by each loader (prebuilt.rechunk), so the same documents go in the same order
    return dict(lp, bulk_mb=float(mb), bulk_mb_override={"from": lp["bulk_mb"], "to": float(mb)},
                prebuilt=dict(lp["prebuilt"], rechunk_mb=float(mb)) if lp.get("prebuilt") else None)


def _os_load_path(env: dict, ds: dict, ls: dict) -> dict:
    out = {"path": "parquet", "conc": int(ls.get("os_procs")), "bulk_mb": float(ls.get("bulk_mb", 10)),
           "prebuilt": None, "tier": ds["tier"]}
    if not ls.get("prebuilt"):
        return out
    pb = prebuilt_set(env, ds)
    if pb:
        return dict(out, path="prebuilt", prebuilt=pb)
    fb = ls.get("os_parquet")
    if not fb:
        raise no_prebuilt_error(ds)
    return dict(out, conc=int(fb["os_procs"]), bulk_mb=float(fb.get("bulk_mb", 10)), fallback_from=fb.get("from"),
                reason="no pre-built set for tier %s" % ds["tier"])


def rows_by_file(ds: dict) -> dict:
    """{local file path: rows} from a dataset (context.dataset) manifest."""
    root = (ds.get("root") or "").rstrip("/")
    return {((root + "/" + f["path"]) if root else f["path"]): int(f.get("rows") or 0)
            for f in ds["manifest"].get("files", [])}


def run(env: dict, system: str, per_target_files: dict, conc: int, out_dir: str, *, deadline: float | None = None,
        bulk_mb: float = 10, clients: list | None = None, targets: dict | None = None,
        rows_of: dict | None = None, prebuilt: dict | None = None, extra: dict | None = None) -> dict:
    """Load the files of every target at once from every client. Returns the worker results of all clients.
    `rows_of` ({file: rows} from the manifest) gives a ClickHouse insert its row count. `extra` is merged into
    each client's jobs.json."""
    from ..remote import _rsync, local_client
    from .. import loadoverride
    names_ = clients or client_names(env) or [None]
    me = local_client(env)
    jobs = [[t, f] + ([rows_of[f]] if rows_of and f in rows_of else []) for t, f in interleave(per_target_files)]
    jobs = deal(jobs, len(names_))
    concs = split_conc(conc, len(names_))
    code = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    user = (env.get("ssh") or {}).get("user", "ubuntu")
    procs = []
    os.makedirs(out_dir, exist_ok=True)
    for k, (cname, js, c) in enumerate(zip(names_, jobs, concs)):
        cdir = os.path.join(out_dir, "client-%s" % (cname or "local"))
        os.makedirs(cdir, exist_ok=True)
        clear_records(cdir)            # D-165: the summary counts every record file here; none of an earlier load
        jp = os.path.join(cdir, "jobs.json")
        Path(jp).write_text(json.dumps({"targets": targets or env.get("targets"), "jobs": js, "prebuilt": prebuilt,
                                        **({"workload": env["workload"]} if env.get("workload") else {}),
                                        **({"loader_override": loadoverride.of(env)} if loadoverride.of(env)
                                           else {}),
                                        **(extra or {})}))
        args = ["-m", "obench.loaders.multi", "worker", "--env", env["_path"], "--system", system, "--jobs", jp,
                "--conc", str(c), "--out", cdir, "--bulk-mb", str(bulk_mb), "--host-offset", str(k)]
        if deadline:
            args += ["--deadline", str(deadline)]
        host = None
        if cname and me and cname != me:
            host = next((x.get("private_dns") for x in env["clients"] if x.get("name") == cname), None)
        if host:
            subprocess.run([*_remote_cmd(env), f"{user}@{host}", "mkdir -p " + cdir], check=True, timeout=120,
                           capture_output=True)
            _rsync(env, cdir + "/", f"{user}@{host}:{cdir}/", delete=True)    # the other client's copy too
            cmd = "cd %s && %s %s > %s/worker.log 2>&1" % (code, WORKER_PY, " ".join(args), cdir)
            p = subprocess.Popen([*_remote_cmd(env), f"{user}@{host}", cmd])
        else:
            py = WORKER_PY if os.path.exists(WORKER_PY) else "python3"
            with open(os.path.join(cdir, "worker.log"), "w") as wlog:     # the child keeps its own copy
                p = subprocess.Popen([py, *args], cwd=code, stdout=wlog, stderr=subprocess.STDOUT)
        procs.append((cname, host, p, cdir))
    # the other client's request records are copied in every LIVE_COPY_S during the load, so progress.json
    # (obench.unitlive) counts both clients while it runs; the copy after the load is the authoritative one
    stop_copy = threading.Event()

    def copy_live():
        while not stop_copy.wait(LIVE_COPY_S):
            for cname, host, p, cdir in procs:
                if host and p.poll() is None:
                    try:
                        _rsync(env, f"{user}@{host}:{cdir}/", cdir + "/", timeout=60)
                    except Exception:  # noqa: BLE001  best effort; the final copy below must succeed
                        pass
    th = threading.Thread(target=copy_live, daemon=True, name="load-live-copy")
    if any(h for _, h, _, _ in procs):
        th.start()
    rcs, outs = {}, []
    stopped = watch_stops(env, procs, user)
    for cname, host, p, cdir in procs:
        rcs[cname or "local"] = p.wait()
    stop_copy.set()
    if th.is_alive():
        th.join(timeout=90)
    for cname, host, p, cdir in procs:
        if host:
            _rsync(env, f"{user}@{host}:{cdir}/", cdir + "/")
        wj = Path(cdir, "worker.json")
        outs.append(json.loads(wj.read_text()) if wj.exists()
                    else {"error": "worker on %s wrote no result (rc=%s)" % (cname, rcs[cname or "local"])})
    return {"system": system, "conc": conc, "clients": [n or "local" for n in names_], "rc": rcs, "workers": outs,
            "out_dir": out_dir, **({"stopped_by": stopped} if stopped else {})}



def watch_stops(env: dict, procs: list, user: str, poll_s: float = STOP_POLL_S) -> dict | None:
    """D-195: wait for every client's loader; when one of them stops on an outcome it could not resolve (its loaders
    wrote <client dir>/ABORT; a remote client's file arrives here with the live copy), write ABORT into every other
    client's directory, here or over SSH, so their loaders stop before their next request, as a client's own loaders
    do (os_bulk, _ch_worker). Requests already in flight finish and are recorded. -> {client, file, at, told} of the
    first stop, or None when no client stopped."""
    first = None
    while any(p.poll() is None for _, _, p, _ in procs):
        if first is None:
            for cname, host, p, cdir in procs:
                ab = os.path.join(cdir, ABORT)
                if os.path.exists(ab):
                    try:
                        what = Path(ab).read_text()[:200]
                    except OSError:
                        what = ""
                    first = {"client": cname or "local", "file": what.split(": ", 1)[-1], "at": round(time.time(), 3),
                             "told": []}
                    break
            if first is not None:
                note = "client %s: %s" % (first["client"], first["file"])
                for cname, host, p, cdir in procs:
                    if (cname or "local") == first["client"] or p.poll() is not None:
                        continue
                    try:
                        if host:
                            import shlex
                            subprocess.run([*_remote_cmd(env), "%s@%s" % (user, host), "printf %%s %s > %s" % (
                                shlex.quote(note), shlex.quote(os.path.join(cdir, ABORT)))], timeout=60,
                                capture_output=True)
                        else:
                            Path(cdir, ABORT).write_text(note)
                        first["told"].append(cname or "local")
                    except Exception:  # noqa: BLE001  that client then runs to its end, as before D-195
                        pass
        time.sleep(poll_s)
    return first


# ---------------------------------------------------------------------------------------------- summary
RECORD_FILES = ("bulks-*.jsonl", "inserts*.jsonl", "cpu.jsonl", "worker.json", "worker.log", ABORT)


def clear_records(cdir: str) -> list:
    """Remove the record and result files of an earlier load from one client directory (a rerun, a resumed unit or
    a reused run id writes into the same path; the OS-OPT workers append to bulks-<pid>.jsonl). Returns the names."""
    gone = []
    for pat in RECORD_FILES:
        for p in Path(cdir).glob(pat):
            if p.is_file() or p.is_symlink():
                p.unlink()
                gone.append(p.name)
    return gone


def _records(out_dir: str, system: str) -> list:
    recs = []
    for p in Path(out_dir).glob("client-*/" + ("bulks-*.jsonl" if system == "os" else "inserts*.jsonl")):
        for line in p.read_text().splitlines():
            if line.strip():
                recs.append(json.loads(line))
    return recs


def _cpu(out_dir: str) -> dict:
    out = {}
    for p in Path(out_dir).glob("client-*/cpu.jsonl"):
        out[p.parent.name[len("client-"):]] = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    return out


def _pct(vals, q):
    if not vals:
        return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(round(q / 100.0 * (len(v) - 1))))]


def first_last(out_dir: str, system: str) -> tuple:
    recs = _records(out_dir, system)
    if not recs:
        return None, None
    return min(r.get("t0", r["t"] - r["lat"]) for r in recs), max(r["t"] for r in recs)


def summarize(out_dir: str, system: str, t_from: float, t_to: float) -> dict:
    """Throughput, latency, errors and client CPU of the requests inside [t_from, t_to]. OS bulks count at their end
    time; a ClickHouse insert's rows are spread evenly over its duration (one insert of a file takes tens of
    seconds)."""
    recs = _records(out_dir, system)
    win = max(1e-9, t_to - t_from)
    per = {}
    lat, n429, nerr, total_rows, total_bytes = [], 0, 0, 0.0, 0.0
    for r in recs:
        if system == "os":
            if not (t_from <= r["t"] < t_to):
                continue
            key = r.get("index")
            ok = r.get("code") == 200
            rows = (r["docs"] - r.get("items_429", 0) - r.get("items_err", 0) - r.get("items_retry", 0)) if ok else 0
            b = r["bytes"] * (rows / r["docs"]) if r["docs"] else 0
            n429 += (1 if r.get("code") == 429 else 0) + r.get("items_429", 0)
            nerr += r.get("items_err", 0) + (0 if ok or r.get("code") == 429 else 1)
            lat.append(r["lat"])
        else:
            a, z = r.get("t0", r["t"] - r["lat"]), r["t"]
            ov = max(0.0, min(z, t_to) - max(a, t_from))
            if ov <= 0:
                continue
            frac = ov / max(1e-9, z - a)
            key = r["target"]
            good = r.get("status") == 200 and not r.get("error")
            rows = r.get("rows", 0) * frac if good else 0
            b = r["bytes"] * frac if good else 0
            if not good and t_from <= z < t_to:
                nerr += 1
            if t_from <= z < t_to:
                lat.append(r["lat"])
        p = per.setdefault(key, {"rows": 0.0, "bytes": 0.0})
        p["rows"] += rows
        p["bytes"] += b
        total_rows += rows
        total_bytes += b
    cpu = {c: [x["cpu_pct"] for x in v if t_from <= x["t"] < t_to] for c, v in _cpu(out_dir).items()}
    cpu_avg = {c: (sum(v) / len(v) if v else None) for c, v in cpu.items()}
    return {"window_s": round(win, 1), "rows_per_s": total_rows / win, "mb_per_s": total_bytes / win / 1e6,
            "per_target": {k: {"rows_per_s": v["rows"] / win, "mb_per_s": v["bytes"] / win / 1e6}
                           for k, v in sorted(per.items())},
            "requests": len(lat), "latency_s": {"p50": _pct(lat, 50), "p90": _pct(lat, 90), "p99": _pct(lat, 99),
                                                "max": max(lat) if lat else None},
            "throttled_429": n429, "errors": nerr, "client_cpu_avg_pct": cpu_avg,
            "client_cpu_max_avg_pct": max([v for v in cpu_avg.values() if v is not None] or [0.0]),
            "client_cpu_p90_pct": {c: _pct(v, 90) for c, v in cpu.items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-multi-load")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("worker")
    w.add_argument("--env", required=True)
    w.add_argument("--system", choices=("os", "ch", "cs"), required=True)
    w.add_argument("--jobs", required=True)
    w.add_argument("--conc", type=int, required=True)
    w.add_argument("--out", required=True)
    w.add_argument("--deadline", type=float)
    w.add_argument("--bulk-mb", type=float, default=10)
    w.add_argument("--host-offset", type=int, default=0)
    a = ap.parse_args(argv)
    r = worker(a.env, a.system, a.jobs, a.conc, a.out, a.deadline, a.bulk_mb, a.host_offset)
    print(json.dumps({"files": r["files"], "conc": r["conc"], "failed": r["failed"]}))
    return 1 if r["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

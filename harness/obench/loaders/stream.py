# SPDX-License-Identifier: Apache-2.0
"""Steady-rate ingest and freshness markers (TC-MIX-01, TC-FRS-01).

A stream replays rows of the load's own canonical log files at a fixed rate into the target, with new row ids above
`row_id_base` (default 10^12, far above every generated id) so the identity check of the load can still separate
them, and the current wall-clock time as timestamp (freshness is measured against it). Targets: logs only (the suite Q
layout is not a freshness target). One sender thread posts a batch every `batch_s` seconds, sized
rows_per_s * batch_s, at absolute deadlines. Markers are single rows written in their own request; their `body`
carries the marker id, so a poller can look them up.

OS-OPT writes `_bulk` NDJSON; ClickHouse writes `INSERT ... FORMAT JSONEachRow` with `async_insert=0`.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

ROW_ID_BASE = 10**12
MARKER_ID_OFFSET = 5 * 10**11
PROC_ID_SPAN = 10**10           # each sender process writes its own row-id range below the marker range
# rows/s one sender keeps up with: an OS-OPT `_bulk` answer waits for the translog upload, so it takes longer than a
# ClickHouse JSONEachRow insert of the same rows
PER_PROC_ROWS_S = {"os": 2000.0, "ch": 4000.0}
MAX_PROCS = 48
INFLIGHT = 4                    # bulks in flight per sender
CPU_LOG_S = 10.0                # senders log their CPU seconds this often (D-89)


def _child(env, system, files, rows_per_s, batch_s, first_id, stop_ev, stats_path):
    """Sender process: the same loop as the in-process sender, stopped by an mp.Event; stats go to a JSON file. Its
    CPU seconds are logged every CPU_LOG_S at aligned times, so a reader can subtract the senders' CPU from the client
    host's CPU sample by sample (D-89)."""
    import resource
    st = Stream(env, system, source_files=files, batch_s=batch_s)
    st._next_id = first_id
    st._stop = stop_ev
    t0 = time.monotonic()
    cpu_log = []

    def sample():
        while True:
            nxt = (int(time.time() / CPU_LOG_S) + 1) * CPU_LOG_S
            if stop_ev.wait(max(0.0, nxt - time.time())):
                break
            ru_ = resource.getrusage(resource.RUSAGE_SELF)
            cpu_log.append([nxt, round(ru_.ru_utime + ru_.ru_stime, 3)])
    th = threading.Thread(target=sample, daemon=True)
    th.start()
    st._loop(rows_per_s)
    ru = resource.getrusage(resource.RUSAGE_SELF)
    st.stats["cpu_s"] = round(ru.ru_utime + ru.ru_stime, 2)
    st.stats["wall_s"] = round(time.monotonic() - t0, 2)
    st.stats["cpu_log"] = cpu_log
    Path(stats_path).write_text(json.dumps({k: v for k, v in st.stats.items() if k != "markers"}))


class Stream:
    def __init__(self, env: dict, system: str, source_files: list | None = None, batch_s: float = 1.0):
        self.env, self.system, self.batch_s = env, system, batch_s
        self.source_files = source_files or env.get("stream_source_files") or []
        self._stop = threading.Event()
        self.stats = {"batches": 0, "rows": 0, "errors": 0, "rejected": 0, "late_batches": 0, "markers": [],
                      "batch_ms": [], "log": [], "took_ms": [], "slot_wait_ms": [], "build_ms": []}
        # bulks a sender keeps in flight: the next batch is built and sent on schedule while earlier ones are still
        # answered, so a slow answer (OS-OPT waits for its translog upload on every `_bulk`) does not slow the sender
        self.inflight = max(1, int(env.get("stream_inflight", INFLIGHT)))
        self._tl = threading.local()
        self._lock = threading.Lock()
        self._next_id = int(env.get("stream_row_id_base", ROW_ID_BASE))

    # ---- row source
    def _rows(self):
        import pyarrow.parquet as pq
        from .osdocs import docs
        while not self._stop.is_set():
            if not self.source_files:
                raise RuntimeError("stream needs source files (env['stream_source_files'] or source_files=)")
            for f in self.source_files:
                for b in pq.ParquetFile(f).iter_batches(batch_size=5000):
                    for d in docs(b, "logs"):
                        yield d

    def _send(self, docs_):
        from ..env import names
        nm = names(self.env)
        tl = self._tl
        took = None
        if self.system == "os":
            from ..backends.ppl import os_http
            if getattr(tl, "http", None) is None:
                tl.http = os_http(self.env)
            idx = nm["os_logs"]
            act = json.dumps({"index": {"_index": idx}})
            body = "".join(act + "\n" + json.dumps(d, separators=(",", ":")) + "\n" for d in docs_).encode()
            t0 = time.monotonic()
            code, j = tl.http.json("POST", "/_bulk", body, ndjson=True, timeout_s=60)
            ok = code == 200 and not j.get("errors")
            rej = code == 429 or any(next(iter(i.values())).get("status") == 429 for i in j.get("items", []))
            took = j.get("took")                     # the server's own time for the bulk
        else:
            from ..backends.chhttp import ChHttp
            if getattr(tl, "ch", None) is None:
                tl.ch = ChHttp(self.env)
            rows = "\n".join(json.dumps(_ch_row(d)) for d in docs_).encode()
            t0 = time.monotonic()
            st, c, _, _, _, err = tl.ch.post(f"INSERT INTO {nm['ch_database']}.otel_logs FORMAT JSONEachRow",
                                             params={"async_insert": 0}, data=rows, timeout_s=60)
            ok, rej = (st == 200 and not err), (st == 503)
        ms = round((time.monotonic() - t0) * 1e3, 2)
        with self._lock:
            self.stats["batch_ms"].append(ms)
            if took is not None:
                self.stats["took_ms"].append(took)
        return ok, rej

    def _next_docs(self, it, n, ts_iso):
        out = []
        for _ in range(n):
            d = next(it)
            d["row_id"] = self._next_id
            d["timestamp"] = d["observed_timestamp"] = ts_iso
            self._next_id += 1
            out.append(d)
        return out

    def _loop(self, rows_per_s):
        try:
            self._loop_inner(rows_per_s)
        except Exception as e:  # noqa: BLE001  reported by stop(); the unit fails on it
            self.stats["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])

    def _post(self, docs_, per, sem):
        try:
            ok, rej = self._send(docs_)
        except Exception as e:  # noqa: BLE001  a failed post is a failed write, counted
            ok, rej = False, False
            self.stats["post_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
        finally:
            sem.release()
        with self._lock:
            self.stats["batches"] += 1
            self.stats["rows"] += per if ok else 0
            self.stats["errors"] += 0 if ok else 1
            self.stats["rejected"] += 1 if rej else 0
            # per batch: wall time at its end, rows written, error, rejected (TC-CON-05 judges each step by it)
            self.stats["log"].append((round(time.time(), 3), per if ok else 0, 0 if ok else 1, 1 if rej else 0))

    def _loop_inner(self, rows_per_s):
        from concurrent.futures import ThreadPoolExecutor
        it = self._rows()
        per = max(1, int(round(rows_per_s * self.batch_s)))
        sem = threading.Semaphore(self.inflight)
        pool = ThreadPoolExecutor(self.inflight)
        nxt = time.monotonic()
        try:
            while not self._stop.is_set():
                ts = _now_iso()
                b0 = time.monotonic()
                docs_ = self._next_docs(it, per, ts)
                b1 = time.monotonic()
                sem.acquire()                  # every in-flight slot busy: the server answers slower than we send
                b2 = time.monotonic()
                self.stats["build_ms"].append(round((b1 - b0) * 1e3, 1))
                self.stats["slot_wait_ms"].append(round((b2 - b1) * 1e3, 1))
                pool.submit(self._post, docs_, per, sem)
                nxt += self.batch_s
                lag = time.monotonic() - nxt
                if lag > self.batch_s:
                    self.stats["late_batches"] += 1
                    nxt = time.monotonic()
                while not self._stop.is_set() and time.monotonic() < nxt:
                    self._stop.wait(min(0.05, nxt - time.monotonic()))
        finally:
            pool.shutdown(wait=True)

    # ---- contract
    def start(self, target: str, rows_per_s: float, out_dir: str) -> None:
        if target != "logs":
            raise ValueError("streams write the logs target only")
        self.target, self.rows_per_s, self.out_dir = target, rows_per_s, out_dir
        self.t0 = time.time()
        self._procs = []
        if rows_per_s > 0:
            # the senders run in their own processes: building and posting thousands of documents per second in a
            # thread of the driver process would hold the interpreter lock and delay the query scheduler (G-06). One
            # sender reaches about 6-8k rows/s, so a higher rate is split over several, each with its own row ids
            import math
            import multiprocessing as mp
            ctx = mp.get_context("spawn")
            per = float(self.env.get("stream_per_proc_rows_s") or PER_PROC_ROWS_S.get(self.system, 2000.0))
            n = int(self.env.get("stream_procs") or min(MAX_PROCS, max(1, math.ceil(rows_per_s / per))))
            self.procs = n
            self._mp_stop = ctx.Event()
            slim = {k: v for k, v in self.env.items() if not k.startswith("_")}
            for k in range(n):
                sp = str(Path(out_dir) / f".stream-{self.system}-child{k}.json")
                pr = ctx.Process(target=_child, args=(slim, self.system, self.source_files, rows_per_s / n,
                                                      self.batch_s, self._next_id + k * PROC_ID_SPAN, self._mp_stop,
                                                      sp), daemon=True)
                pr.start()
                self._procs.append((pr, sp))
        # markers use their own id range so they never collide with the sender's rows
        self._next_id += MARKER_ID_OFFSET

    def marker(self, target: str, marker_id: str, ts: str) -> None:
        self.target = target
        it = self._rows()
        d = self._next_docs(it, 1, ts or _now_iso())
        d[0]["body"] = f"obench-marker {marker_id}"
        t = time.time()
        ok, _ = self._send(d)
        self.stats["markers"].append({"id": marker_id, "row_id": d[0]["row_id"], "sent": t, "ok": ok})

    def stop(self) -> dict:
        self._stop.set()
        if getattr(self, "_th", None):
            self._th.join(timeout=30)
        if getattr(self, "_procs", None):
            self._mp_stop.set()
            merged = {}
            seen = {}
            for pr, sp in self._procs:
                pr.join(timeout=90)
                try:
                    child = json.loads(Path(sp).read_text())
                    Path(sp).unlink()
                except (OSError, ValueError):
                    child = {"error": "stream process ended without stats (exit code %s)" % pr.exitcode}
                for t, c in child.get("cpu_log") or []:
                    merged[t] = merged.get(t, 0.0) + float(c)
                    seen[t] = seen.get(t, 0) + 1
                for k in ("batches", "rows", "errors", "rejected", "late_batches"):
                    self.stats[k] += int(child.get(k) or 0)
                for k in ("batch_ms", "log", "took_ms", "slot_wait_ms", "build_ms"):
                    self.stats[k] += child.get(k) or []
                self.stats["cpu_s"] = round(self.stats.get("cpu_s", 0.0) + float(child.get("cpu_s") or 0), 2)
                self.stats["wall_s"] = max(self.stats.get("wall_s", 0.0), float(child.get("wall_s") or 0))
                if child.get("error"):
                    self.stats["error"] = child["error"]
            self.stats["log"].sort()
            self.stats["procs"] = len(self._procs)
            # the senders' summed CPU seconds at the times every child logged
            n = len(self._procs)
            self.stats["cpu_log"] = sorted([t, round(c, 3)] for t, c in merged.items() if seen.get(t) == n)
        bm = sorted(self.stats["batch_ms"])

        def pct(v, q):
            v = sorted(x for x in v if x is not None)
            return v[min(len(v) - 1, int(q * len(v)))] if v else None
        raw = ("batch_ms", "took_ms", "slot_wait_ms", "build_ms")
        out = {k: v for k, v in self.stats.items() if k not in raw}
        secs = round(time.time() - getattr(self, "t0", time.time()), 1)
        # the senders' own evidence: their CPU, the client time of a bulk against the server's `took`, and how long a
        # batch waited for a free in-flight slot (all slots busy = the server answers slower than the target rate)
        out.update({"system": self.system, "target": getattr(self, "target", None), "rows_per_s": getattr(
            self, "rows_per_s", 0), "seconds": secs,
            "t0": round(getattr(self, "t0", time.time()), 3), "t1": round(time.time(), 3),
            "host_cpus": os.cpu_count(),
            "batch_ms_p50": bm[len(bm) // 2] if bm else None, "batch_ms_max": bm[-1] if bm else None,
            "batch_ms_p99": pct(bm, 0.99), "took_ms_p50": pct(self.stats["took_ms"], 0.5),
            "took_ms_p99": pct(self.stats["took_ms"], 0.99), "slot_wait_ms_p50": pct(self.stats["slot_wait_ms"], 0.5),
            "slot_wait_ms_p99": pct(self.stats["slot_wait_ms"], 0.99),
            "slot_waits": sum(1 for x in self.stats["slot_wait_ms"] if x > 1.0),
            "slot_wait_ms_max": max(self.stats["slot_wait_ms"], default=None),
            "build_ms_p50": pct(self.stats["build_ms"], 0.5),
            "build_ms_p99": pct(self.stats["build_ms"], 0.99), "inflight_per_sender": self.inflight,
            "sender_cpu_pct_mean": round(100.0 * self.stats.get("cpu_s", 0.0) / max(1e-9, secs) /
                                         max(1, len(getattr(self, "_procs", []) or [1])), 1)
            if self.stats.get("cpu_s") else None})
        if getattr(self, "out_dir", None):
            Path(self.out_dir).mkdir(parents=True, exist_ok=True)
            Path(self.out_dir, f"stream-{self.system}.json").write_text(json.dumps(out, indent=1))
        return out


def _now_iso():
    t = time.time_ns()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 10**9)) + f".{(t % 10**9) // 10**6:03d}000000Z"


def _ch_row(d):
    return {"RowId": d["row_id"], "Timestamp": d["timestamp"].replace("T", " ").rstrip("Z"),
            "ObservedTimestamp": d["observed_timestamp"].replace("T", " ").rstrip("Z"), "TraceId": d["trace_id"],
            "SpanId": d["span_id"], "TraceFlags": d["trace_flags"], "SeverityText": d["severity_text"],
            "SeverityNumber": d["severity_number"], "ServiceName": d["service_name"],
            "ServiceVersion": d["service_version"], "HostName": d["host_name"],
            "K8sNamespaceName": d["k8s_namespace_name"], "K8sPodName": d["k8s_pod_name"],
            "SessionId": d["session_id"], "UserId": d["user_id"], "ClusterRegion": d["cluster_region"],
            "LogType": d["logtype"], "HttpStatus": d["http_status"], "Body": d["body"], "ScopeName": d["scope_name"],
            "ScopeVersion": d["scope_version"], "ResourceAttributes": d["resource_attributes"],
            "LogAttributes": d["log_attributes"]}

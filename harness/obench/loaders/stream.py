# SPDX-License-Identifier: Apache-2.0
"""Steady-rate ingest and freshness markers (TC-MIX-01, TC-FRS-01).

A stream replays rows of the load's own canonical log files at a fixed rate into the target, with the current
wall-clock time as timestamp (freshness is measured against it; the scored windows end at the dataset end, months
before, so no other test reads a stream row). Targets: logs only. One sender thread posts a batch every `batch_s`
seconds, sized rows_per_s * batch_s, at absolute deadlines.

Markers without a row id (D-143): every batch carries a trace id of its own, a valid OpenTelemetry trace id (32 hex
digits): the stream's 16-digit tag (from the run, round, unit and system) followed by the batch number in hex, each
sender process numbering its own range. Every row of a batch has that trace id (its span id stays the captured
one), so a batch is what a trace of that many records looks like, and on ClickHouse its rows sit on one node as any
trace's do. After the stop the rows of the stream are counted on the server by that tag (`visible_rows`, against
the rows the senders wrote). A freshness marker is one row written in its own request with a trace id from the
marker range; the poller finds it by `traceId` / `TraceId` (plan query FRS-MARKER), which every schema indexes. The
scored literal pools never hold a stream tag.

OS-OPT writes `_bulk` NDJSON of the target documents of the run's index layout (loaders.osdocs, D-164; a run that
names no layout fails at start); a batch with an attribute value the layout cannot take is not sent, its values are
counted in `unmapped` and the stream fails, as a bulk load does (D-142). A ClickHouse schema (`ch` or `cs`) writes
the canonical rows as `INSERT ... SELECT <placement> FROM input(...) FORMAT JSONEachRow` (loaders.ch_insert) with
`async_insert=0`, and with the bulk loader's settings (`distributed_foreground_insert=1`) when env
`stream_load_settings` is set: the writes of TC-CON-05 and its hold use the TC-ING-01 request forms (workloads
appendix C.2).

D-111 sender liveness: every sender process writes a heartbeat (time of its last answered bulk, bulks, rows) into a
shared array, and a watcher thread of the parent reads it once a second. A sender with no answered bulk for
`stall_s` (default max(30 s, 10 x batch_s, bulk deadline + 10 s)), counted from its start for the first bulk, is
stalled: its Python stacks are dumped (faulthandler on SIGUSR1) to `stream-<system>-child<k>.traceback.txt` in the
out dir, it is terminated, and it is restarted once with the upper half of its own batch-number range. A second stall of the
same sender fails the stream: `check()` raises StreamStalled, which the driver calls before every step. Every bulk has
a total deadline (`stream_bulk_deadline_s`, default 60 s): a bulk not answered by then counts as a failed write and
frees its in-flight slot. The intervals in which a sender was down are in `senders_down`.

Orphaned senders: a sender process records its parent's pid at start. When the parent is gone (it was SIGKILLed,
for example by the OOM killer, and the sender was reparented), a guard thread of the sender ends it within
ORPHAN_CHECK_S, and the send loop stops posting at its next batch: an orphaned sender would otherwise keep loading the
system with nobody reading its results. PR_SET_PDEATHSIG is not used: Linux sends it when the launching thread
exits, and senders are launched (and restarted) from threads that end before the process does.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from pathlib import Path

BATCH_BASE = 0
MARKER_ID_OFFSET = 2**63        # markers number from the top half of the 64-bit batch number
PROC_ID_SPAN = 2**40            # each sender process numbers its batches in its own range below the marker range
VERIFY_S = 120.0                # after the stop, how long the stream's rows may take to become countable
# rows/s one sender keeps up with: an OS-OPT `_bulk` answer waits for the translog upload, so it takes longer than a
# ClickHouse JSONEachRow insert of the same rows
PER_PROC_ROWS_S = {"os": 2000.0, "ch": 4000.0, "cs": 4000.0}
MAX_PROCS = 48
INFLIGHT = 4                    # bulks in flight per sender
CPU_LOG_S = 10.0                # senders log their CPU seconds this often (D-89)
BULK_DEADLINE_S = 60.0          # total time a bulk may take before it counts as a failed write (D-111)
STALL_MIN_S = 30.0              # a sender with no answered bulk for this long (at least) is stalled (D-111)
SLOT_POLL_S = 0.25              # a sender waiting for a free in-flight slot rechecks stop and deadlines this often
WATCH_S = 1.0                   # the parent reads the senders' heartbeats this often
STOP_JOIN_S = 90.0              # stop(): time all senders together get to end before they are terminated
DUMP_WAIT_S = 2.0               # time a stalled sender gets to write its stacks
ORPHAN_CHECK_S = 0.5            # a sender checks this often that its parent process still exists
ORPHAN_EXIT = 3                 # exit code of a sender that ended because its parent was gone
PROG_W = 5                      # heartbeat per sender: last answered bulk (wall s), bulks, rows, up, first answer


class _StopFlag:
    """Stop flag shared with the sender processes: one byte in shared memory, no lock. multiprocessing.Event takes a
    lock shared by every process in is_set() and wait(), and its set() waits until every waiting process has woken: a
    sender terminated inside wait(), or while it holds that lock, would hang set() in the parent and every other
    sender at its next check (D-111). wait() polls every 50 ms, the sender loop's own wait slice."""

    def __init__(self, ctx):
        self._v = ctx.RawValue("b", 0)

    def set(self):
        self._v.value = 1

    def is_set(self):
        return bool(self._v.value)

    def wait(self, timeout=None):
        end = None if timeout is None else time.monotonic() + timeout
        while not self._v.value:
            left = 0.05 if end is None else end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.05, left))
        return True


class StreamStalled(RuntimeError):
    """A stream sender stalled again after its restart: the level cannot keep its ingest rate."""


class UnmappedValues(ValueError):
    """A batch holds attribute values the run's index layout cannot take as they are (D-142, D-164): not sent."""


def bulk_deadline(env: dict) -> float:
    return float(env.get("stream_bulk_deadline_s") or BULK_DEADLINE_S)


def stall_after(env: dict, batch_s: float) -> float:
    """Seconds without an answered bulk after which a sender counts as stalled. Longer than the bulk deadline, so a
    slow server that still answers every bulk is never taken for a stalled sender."""
    return float(env.get("stream_stall_s") or max(STALL_MIN_S, 10.0 * batch_s, bulk_deadline(env) + 10.0))


def _stream_class(env: dict):
    """The sender class: Stream, or `module:Class` from env `stream_class` (tests replace the network with it)."""
    ref = env.get("stream_class")
    if not ref:
        return Stream
    import importlib
    mod, _, name = ref.partition(":")
    return getattr(importlib.import_module(mod), name)


def _tb_top(text: str, n: int = 3) -> str:
    """The innermost frame of each thread in a faulthandler dump (first n threads), for an error message."""
    out, take = [], False
    for ln in (text or "").splitlines():
        if ln.startswith(("Thread ", "Current thread ")):
            take = True
        elif take and ln.strip().startswith("File "):
            out.append(ln.strip())
            take = False
            if len(out) >= n:
                break
    return " | ".join(out) or "no traceback written"


def _orphan_guard(parent_pid: int, every_s: float = ORPHAN_CHECK_S) -> None:
    """End this sender process when its parent is gone: getppid() no longer returns the pid recorded at start (the
    sender was reparented to init or a subreaper, which never has the old parent's pid)."""
    while True:
        if os.getppid() != parent_pid:
            os._exit(ORPHAN_EXIT)
        time.sleep(every_s)


def _child(env, system, files, rows_per_s, batch_s, first_id, stop_ev, stats_path, prog=None, slot=0, tb_path=None,
           parent_pid=None):
    """Sender process: the same loop as the in-process sender, stopped by an mp.Event; stats go to a JSON file. Its
    CPU seconds are logged every CPU_LOG_S at aligned times, so a reader can subtract the senders' CPU from the client
    host's CPU sample by sample (D-89). D-111: its heartbeat goes to `prog[slot]`, SIGUSR1 dumps every thread's stack
    to `tb_path`, and the batch log is appended to `<stats_path>.log` every CPU_LOG_S, so a sender terminated while
    stalled still leaves the batches it sent. With `parent_pid` the sender ends when that process is gone."""
    import multiprocessing as mp
    import resource
    if parent_pid:
        if os.getppid() != parent_pid:
            os._exit(ORPHAN_EXIT)
        threading.Thread(target=_orphan_guard, args=(parent_pid,), name="orphan-guard", daemon=True).start()
    tbf = None
    if tb_path:
        import faulthandler
        import signal
        tbf = open(tb_path, "w")
        faulthandler.register(signal.SIGUSR1, file=tbf, all_threads=True)
    st = _stream_class(env)(env, system, source_files=files, batch_s=batch_s)
    st._next_id = first_id
    st._stop = stop_ev
    st._prog, st._slot = prog, slot
    st._parent_pid = parent_pid
    if prog is not None:
        prog[slot * PROG_W + 3] = time.time()
    t0 = time.monotonic()
    cpu_log = []
    side = Path(str(stats_path) + ".log")
    wrote = [0]

    def flush(cpu=None):
        with st._lock:
            new = st.stats["log"][wrote[0]:]
            wrote[0] += len(new)
        if new or cpu:
            with side.open("a") as f:
                f.write(json.dumps({"log": new, "cpu": cpu}) + "\n")

    def sample():
        while True:
            nxt = (int(time.time() / CPU_LOG_S) + 1) * CPU_LOG_S
            if stop_ev.wait(max(0.0, nxt - time.time())):
                break
            ru_ = resource.getrusage(resource.RUSAGE_SELF)
            cpu_log.append([nxt, round(ru_.ru_utime + ru_.ru_stime, 3)])
            try:
                flush(cpu_log[-1])
            except OSError:
                pass
    th = threading.Thread(target=sample, daemon=True)
    th.start()
    st._loop(rows_per_s)
    ru = resource.getrusage(resource.RUSAGE_SELF)
    st.stats["cpu_s"] = round(ru.ru_utime + ru.ru_stime, 2)
    st.stats["wall_s"] = round(time.monotonic() - t0, 2)
    st.stats["cpu_log"] = cpu_log
    Path(stats_path).write_text(json.dumps({k: v for k, v in st.stats.items() if k != "markers"}))
    if tbf is not None:
        tbf.close()
    if mp.parent_process() is not None:
        # a bulk abandoned at its deadline may still hold a pool thread; the interpreter's exit would wait for it
        os._exit(0)


class Stream:
    def __init__(self, env: dict, system: str, source_files: list | None = None, batch_s: float = 1.0):
        self.env, self.system, self.batch_s = env, system, batch_s
        self.source_files = source_files or env.get("stream_source_files") or []
        self._stop = threading.Event()
        self.stats = {"batches": 0, "rows": 0, "errors": 0, "rejected": 0, "late_batches": 0, "markers": [],
                      "batch_ms": [], "log": [], "took_ms": [], "slot_wait_ms": [], "build_ms": [],
                      "deadline_errors": 0, "late_answers": 0}
        # bulks a sender keeps in flight: the next batch is built and sent on schedule while earlier ones are still
        # answered, so a slow answer (OS-OPT waits for its translog upload on every `_bulk`) does not slow the sender
        self.inflight = max(1, int(env.get("stream_inflight", INFLIGHT)))
        self._tl = threading.local()
        self._lock = threading.Lock()
        self._next_id = int(env.get("stream_batch_base", BATCH_BASE))
        self.tag = env.get("stream_trace_tag") or stream_tag(env, system)
        self.deadline_s = bulk_deadline(env)
        self.stall_s = stall_after(env, batch_s)
        self.stop_join_s = float(env.get("stream_stop_join_s") or STOP_JOIN_S)
        self._inflight = {}             # bulks sent and not yet answered: seq -> {"t0", "abandoned"}
        self._prog, self._slot = None, 0
        self._parent_pid = None         # a sender process: the pid of the process that started it
        self._fail = None

    def layout(self) -> str:
        """The run's index layout for the OS-OPT documents (D-164, osmapping.run_layout): raises when the env names
        none, so a stream never writes documents of a layout the index does not have."""
        if getattr(self, "_layout", None) is None:
            from ..osmapping import run_layout
            self._layout = run_layout(self.env)
        return self._layout

    # ---- row source
    def _rows(self):
        """Canonical record batches of the source files, cycled."""
        import pyarrow.parquet as pq
        while not self._stop.is_set():
            if not self.source_files:
                raise RuntimeError("stream needs source files (env['stream_source_files'] or source_files=)")
            for f in self.source_files:
                for b in pq.ParquetFile(f).iter_batches(batch_size=5000):
                    yield b

    def _take(self, it, n):
        """The next n canonical rows (record batch slices; the rest of a source batch is kept for the next call)."""
        pieces, need = [], n
        while need:
            rest = getattr(self, "_rest", None)
            if rest is None or rest.num_rows == 0:
                rest = next(it)
            k = min(need, rest.num_rows)
            pieces.append(rest.slice(0, k))
            self._rest = rest.slice(k)
            need -= k
        return pieces

    def trace_id(self, n: int) -> str:
        """The trace id of batch (or marker) number n: the stream tag and n, 32 hex digits."""
        return "%s%016x" % (self.tag, n % 2**64)

    def _send(self, docs_):
        """docs_: one canonical record batch (every row with the batch's trace id and time)."""
        from ..env import names
        nm = names(self.env)
        tl = self._tl
        took = None
        if self.system == "os":
            from ..backends.ppl import os_http
            from .osdocs import docs
            if getattr(tl, "http", None) is None:
                tl.http = os_http(self.env)
            idx = nm["os_logs"]
            act = json.dumps({"index": {"_index": idx}})
            unm = Counter()
            lines = [json.dumps(d, separators=(",", ":")) for d in docs(docs_, "logs", unm, self.layout())]
            if unm:
                # D-142: a document without a value loads other data than the source rows; the batch is not sent
                # and the stream fails (stop() reports the counts), as a bulk load does (loaders.os_bulk)
                with self._lock:
                    tot = self.stats.setdefault("unmapped", {})
                    for k, v in unm.items():
                        tot[k] = tot.get(k, 0) + v
                    self.stats["error"] = "unmapped attribute values: %s" % json.dumps(dict(sorted(tot.items())))[:600]
                raise UnmappedValues("unmapped attribute values: %s" % json.dumps(dict(sorted(unm.items())))[:300])
            body = "".join(act + "\n" + ln + "\n" for ln in lines).encode()
            t0 = time.monotonic()
            code, j = tl.http.json("POST", "/_bulk", body, ndjson=True, timeout_s=60)
            ok = code == 200 and not j.get("errors")
            rej = code == 429 or any(next(iter(i.values())).get("status") == 429 for i in j.get("items", []))
            took = j.get("took")                     # the server's own time for the bulk
            tl.answered = code != 0
        else:
            from ..backends.chhttp import ChHttp
            from .ch_insert import database, insert_settings, insert_sql
            from .ch_ndjson import JSON_SETTINGS, _jsonl, canonical_rows
            if getattr(tl, "ch", None) is None:
                tl.ch = ChHttp(self.env)
            if getattr(tl, "sql", None) is None:
                tl.sql = insert_sql(database(self.env, self.system), "logs", docs_.schema.names, self.system,
                                    fmt="JSONEachRow")
            rows = _jsonl(canonical_rows(docs_))
            prm = dict(insert_settings(self.env) if self.env.get("stream_load_settings") else {"async_insert": 0},
                       **JSON_SETTINGS)
            t0 = time.monotonic()
            st, c, _, _, _, err = tl.ch.post(tl.sql, params=prm, data=rows, timeout_s=60)
            ok, rej = (st == 200 and not err), (st == 503)
            tl.answered = st is not None
        ms = round((time.monotonic() - t0) * 1e3, 2)
        with self._lock:
            self.stats["batch_ms"].append(ms)
            if took is not None:
                self.stats["took_ms"].append(took)
        return ok, rej

    def _next_docs(self, it, n, ts_iso):
        """The next batch: n source rows with the current time and the batch's own trace id (one per batch)."""
        import pyarrow as pa
        tid = self.trace_id(self._next_id)
        self._next_id += 1
        b = pa.Table.from_batches(self._take(it, n)).combine_chunks()
        ns = _iso_ns(ts_iso)
        for name in ("timestamp", "observed_timestamp"):
            if name in b.column_names:
                b = b.set_column(b.column_names.index(name), name,
                                 pa.array([ns] * n, pa.int64()).cast(b.schema.field(name).type))
        b = b.set_column(b.column_names.index("trace_id"), "trace_id", pa.array([tid] * n, pa.string()))
        return b.to_batches(max_chunksize=n)[0]

    def _orphaned(self) -> bool:
        """A sender process whose parent is gone (the guard thread ends the process; the send loop stops first)."""
        return bool(self._parent_pid) and os.getppid() != self._parent_pid

    def _loop(self, rows_per_s):
        try:
            self._loop_inner(rows_per_s)
        except Exception as e:  # noqa: BLE001  reported by stop(); the unit fails on it
            self.stats["error"] = "%s: %s" % (type(e).__name__, str(e)[:500])

    def _beat(self, rows):
        """Heartbeat of an answered bulk (called under self._lock)."""
        p = self._prog
        if p is not None:
            b = self._slot * PROG_W
            p[b] = time.time()
            p[b + 1] += 1
            p[b + 2] += rows
            if not p[b + 4]:
                p[b + 4] = p[b]

    def _post(self, docs_, per, sem, rec=None):
        if rec is not None:
            with self._lock:
                if rec["abandoned"]:
                    # waited in the pool's queue past its deadline: already counted as a failed write and its slot
                    # freed, so it is not sent
                    return
        self._tl.answered = True
        try:
            ok, rej = self._send(docs_)
        except Exception as e:  # noqa: BLE001  a failed post is a failed write, counted
            ok, rej = False, False
            self._tl.answered = False
            self.stats["post_error"] = "%s: %s" % (type(e).__name__, str(e)[:300])
        with self._lock:
            if rec is not None:
                if rec["abandoned"]:
                    # already counted as a failed write, its slot already freed. D-111: an answer, however late, is
                    # a beat; a timeout or connection error is not, so a sender whose connection hung is restarted
                    if self._tl.answered:
                        self.stats["late_answers"] += 1
                        self._beat(0)
                    return
                self._inflight.pop(rec["id"], None)
            self.stats["batches"] += 1
            self.stats["rows"] += per if ok else 0
            self.stats["errors"] += 0 if ok else 1
            self.stats["rejected"] += 1 if rej else 0
            # per batch: wall time at its end, rows written, error, rejected (TC-CON-05 judges each step by it)
            self.stats["log"].append((round(time.time(), 3), per if ok else 0, 0 if ok else 1, 1 if rej else 0))
            self._beat(per if ok else 0)
        sem.release()

    def _reap(self, sem):
        """D-111: a bulk not answered within its deadline counts as a failed write and frees its in-flight slot (the
        `requests` timeout bounds each socket operation, not the whole bulk). Its late answer is ignored."""
        now = time.monotonic()
        freed = 0
        with self._lock:
            for k, rec in list(self._inflight.items()):
                if now - rec["t0"] > self.deadline_s:
                    rec["abandoned"] = True
                    del self._inflight[k]
                    self.stats["batches"] += 1
                    self.stats["errors"] += 1
                    self.stats["deadline_errors"] += 1
                    self.stats["post_error"] = "deadline: bulk not answered within %.0f s" % self.deadline_s
                    self.stats["log"].append((round(time.time(), 3), 0, 1, 0))
                    freed += 1
        for _ in range(freed):
            sem.release()
        return freed

    def _loop_inner(self, rows_per_s):
        from concurrent.futures import ThreadPoolExecutor
        it = self._rows()
        per = max(1, int(round(rows_per_s * self.batch_s)))
        sem = threading.Semaphore(self.inflight)
        # room for bulks abandoned at their deadline whose threads still wait for an answer
        pool = ThreadPoolExecutor(2 * self.inflight)
        nxt = time.monotonic()
        seq = 0
        try:
            while not self._stop.is_set():
                if self._orphaned():
                    self.stats["error"] = "parent process gone: sender stopped"
                    break
                ts = _now_iso()
                b0 = time.monotonic()
                docs_ = self._next_docs(it, per, ts)
                b1 = time.monotonic()
                got = False
                while not self._stop.is_set():  # every in-flight slot busy: the server answers slower than we send
                    if sem.acquire(timeout=SLOT_POLL_S):
                        got = True
                        break
                    self._reap(sem)
                if not got:
                    break
                b2 = time.monotonic()
                self.stats["build_ms"].append(round((b1 - b0) * 1e3, 1))
                self.stats["slot_wait_ms"].append(round((b2 - b1) * 1e3, 1))
                rec = {"id": seq, "t0": b2, "abandoned": False}
                seq += 1
                with self._lock:
                    self._inflight[rec["id"]] = rec
                pool.submit(self._post, docs_, per, sem, rec)
                nxt += self.batch_s
                lag = time.monotonic() - nxt
                if lag > self.batch_s:
                    self.stats["late_batches"] += 1
                    nxt = time.monotonic()
                while not self._stop.is_set() and time.monotonic() < nxt:
                    self._stop.wait(min(0.05, nxt - time.monotonic()))
                self._reap(sem)
        finally:
            # the bulks still in flight get their answer or their deadline, not longer
            while True:
                with self._lock:
                    left = len(self._inflight)
                if not left:
                    break
                time.sleep(0.05)
                self._reap(sem)
            pool.shutdown(wait=False)

    # ---- contract
    def start(self, target: str, rows_per_s: float, out_dir: str) -> None:
        if target != "logs":
            raise ValueError("streams write the logs target only")
        if self.system == "os":
            self.layout()               # D-164: a run without an index layout fails here, before any sender starts
        self.target, self.rows_per_s, self.out_dir = target, rows_per_s, out_dir
        self.t0 = time.time()
        self._procs = []
        self._fail = None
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
            self._ctx = ctx
            self._mp_stop = _StopFlag(ctx)
            self._prog_arr = ctx.Array("d", PROG_W * n, lock=False)
            self._slim = {k: v for k, v in self.env.items() if not k.startswith("_")}
            self._slim["stream_trace_tag"] = self.tag     # every sender writes under the same tag
            if self.system == "os":
                self._slim["os_attr_layout"] = self.layout()   # every sender writes documents of the run's layout
            self._base_id = self._next_id
            self._rate_each = rows_per_s / n
            self._stalls, self._down = [], []
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            for k in range(n):
                self._procs.append(self._launch(k, 0))
            self._watch_stop = threading.Event()
            self._wd = threading.Thread(target=self._watch, name="stream-watch", daemon=True)
            self._wd.start()
        # markers number from their own range so they never collide with the senders' batches
        self._next_id += MARKER_ID_OFFSET

    def _launch(self, k: int, gen: int) -> dict:
        """Start sender k (gen 1 = its restart, numbering from the upper half of the sender's own range)."""
        sfx = "-r%d" % gen if gen else ""
        sp = str(Path(self.out_dir) / f".stream-{self.system}-child{k}{sfx}.json")
        tb = str(Path(self.out_dir) / f"stream-{self.system}-child{k}{sfx}.traceback.txt")
        first = self._base_id + k * PROC_ID_SPAN + gen * (PROC_ID_SPAN // 2)
        for j in range(PROG_W):
            self._prog_arr[k * PROG_W + j] = 0.0
        pr = self._ctx.Process(target=_child, args=(self._slim, self.system, self.source_files, self._rate_each,
                                                    self.batch_s, first, self._mp_stop, sp, self._prog_arr, k, tb,
                                                    os.getpid()),
                               daemon=True)
        pr.start()
        return {"k": k, "gen": gen, "proc": pr, "stats": sp, "tb": tb, "launched": time.time(), "first_id": first,
                "dead": False, "down": None}

    def _watch(self):
        """D-111: read the senders' heartbeats; a sender with no answered bulk for stall_s is stalled."""
        while not self._watch_stop.wait(WATCH_S):
            if self._fail:
                continue
            for c in list(self._procs):
                if c["dead"]:
                    continue
                b = c["k"] * PROG_W
                done, last = self._prog_arr[b + 1], self._prog_arr[b]
                if c["down"] is not None and done:
                    c["down"][1] = round(self._prog_arr[b + 4] or last, 3)    # the restart's first answer
                    c["down"] = None
                # before its first answer: from the time the sender process was up (its imports done), else its launch
                ref = last if done else (self._prog_arr[b + 3] or c["launched"])
                idle = time.time() - ref
                if idle > self.stall_s:
                    self._on_stall(c, idle, not done, ref)

    def _dump(self, c) -> str:
        """Ask a sender for its stacks (faulthandler on SIGUSR1) -> the dump's text ("" when none was written)."""
        import signal
        pr = c["proc"]
        if pr.is_alive() and pr.pid:
            try:
                os.kill(pr.pid, signal.SIGUSR1)
            except OSError:
                pass
            end = time.time() + DUMP_WAIT_S
            while time.time() < end:
                time.sleep(0.1)
                try:
                    if Path(c["tb"]).stat().st_size > 0:
                        time.sleep(0.2)            # let it finish writing every thread
                        break
                except OSError:
                    pass
        try:
            return Path(c["tb"]).read_text()
        except OSError:
            return ""

    @staticmethod
    def _kill(c):
        pr = c["proc"]
        if pr.is_alive():
            pr.terminate()
            pr.join(5)
        if pr.is_alive():
            pr.kill()
            pr.join(5)

    def _on_stall(self, c, idle, no_first, since):
        tb = self._dump(c)
        self._kill(c)
        c["dead"] = True
        k = c["k"]
        ev = {"child": k, "gen": c["gen"], "t": round(time.time(), 3), "idle_s": round(idle, 1),
              "no_first_batch": bool(no_first), "exitcode": c["proc"].exitcode,
              "traceback": c["tb"] if tb else None, "traceback_top": _tb_top(tb)}
        self._stalls.append(ev)
        down = c["down"]
        if down is None:
            down = [round(since, 3), None, k]
            self._down.append(down)
        what = "sent no first bulk in %.0f s" % idle if no_first else "answered no bulk for %.0f s" % idle
        if c["gen"] == 0:
            nc = self._launch(k, 1)
            nc["down"] = down
            ev["restarted"] = True
            self._procs.append(nc)
        else:
            self._fail = ("stream sender %d stalled again after its restart (%s); traceback top: %s"
                          % (k, what, ev["traceback_top"]))

    def check(self) -> None:
        """Raise StreamStalled when a sender stalled twice (D-111); the driver calls it before every step."""
        if self._fail:
            raise StreamStalled(self._fail)

    def marker(self, target: str, marker_id: str, ts: str) -> str:
        """Write one marker row (its own request) -> its trace id, which the poller looks up."""
        self.target = target
        if self._next_id < MARKER_ID_OFFSET:
            self._next_id += MARKER_ID_OFFSET
        it = self._rows()
        b = self._next_docs(it, 1, ts or _now_iso())
        tid = b.column(b.schema.names.index("trace_id"))[0].as_py()
        t = time.time()
        ok, _ = self._send(b)
        self.stats["markers"].append({"id": marker_id, "trace_id": tid, "sent": t, "ok": ok})
        return tid

    def visible_rows(self) -> int | None:
        """The stream's rows the server counts now (every row whose trace id starts with the stream's tag)."""
        from ..env import names
        nm = names(self.env)
        if self.system == "os":
            from ..backends.ppl import PplBackend, os_http
            os_http(self.env).json("POST", "/%s/_refresh" % nm["os_logs"], timeout_s=120)
            r = PplBackend(self.env).execute("source=%s | where like(traceId, '%s%%') | stats count() as n"
                                             % (nm["os_logs"], self.tag), timeout_s=120,
                                             query_id="stream-count-" + self.tag)
            return int(r.rows[0][0]) if r.ok and r.rows else None
        from ..backends.chhttp import ChHttp
        from .ch_insert import database
        r = ChHttp(self.env).query("SELECT count() FROM %s.otel_logs WHERE startsWith(TraceId, '%s')"
                                   % (database(self.env, self.system), self.tag), timeout_s=120)
        return int(r["rows"][0][0])

    def verify(self, written: int, max_s: float | None = None) -> dict:
        """D-143: wait until the server counts the rows the stream wrote (markers included), at most max_s."""
        max_s = float(self.env.get("stream_verify_s") or VERIFY_S) if max_s is None else max_s
        t0 = time.time()
        seen = None
        while True:
            try:
                seen = self.visible_rows()
            except Exception as e:  # noqa: BLE001  recorded; the stream's own counts stand
                return {"visible_rows": None, "visible_error": "%s: %s" % (type(e).__name__, str(e)[:200])}
            if seen == written or time.time() - t0 >= max_s:
                break
            time.sleep(2.0)
        return {"visible_rows": seen, "visible_match": seen == written, "visible_wait_s": round(time.time() - t0, 1),
                "trace_tag": self.tag}

    @staticmethod
    def _read_child(c) -> dict | None:
        """A sender's final stats, else what its batch-log sidecar holds (None when neither exists)."""
        sp, side = Path(c["stats"]), Path(c["stats"] + ".log")
        child = None
        try:
            child = json.loads(sp.read_text())
            sp.unlink()
        except (OSError, ValueError):
            child = None
        if child is None and side.exists():
            log, cpu = [], []
            for ln in side.read_text().splitlines():
                try:
                    j = json.loads(ln)
                except ValueError:
                    continue                      # a line cut by the terminate
                log += [tuple(x) for x in j.get("log") or []]
                if j.get("cpu"):
                    cpu.append(j["cpu"])
            child = {"batches": len(log), "rows": sum(x[1] for x in log), "errors": sum(x[2] for x in log),
                     "rejected": sum(x[3] for x in log), "log": log, "cpu_log": cpu, "partial": True,
                     "cpu_s": cpu[-1][1] if cpu else 0.0}
        try:
            side.unlink()
        except OSError:
            pass
        return child

    def stop(self) -> dict:
        self._stop.set()
        if getattr(self, "_th", None):
            self._th.join(timeout=30)
        if getattr(self, "_procs", None):
            self._watch_stop.set()
            self._wd.join(timeout=30)
            self._mp_stop.set()
            t_stop = time.time()
            end = t_stop + self.stop_join_s
            for c in self._procs:
                if not c["dead"]:
                    c["proc"].join(timeout=max(0.1, end - time.time()))
            merged = {}
            seen = {}
            errs = []
            for c in self._procs:
                pr = c["proc"]
                tb = None
                if not c["dead"] and pr.is_alive():
                    # D-111: still running after the stop: its stacks are kept, then it is terminated
                    tb = self._dump(c)
                    self._kill(c)
                    c["killed_at_stop"] = True
                child = self._read_child(c)
                try:
                    if Path(c["tb"]).stat().st_size == 0:
                        Path(c["tb"]).unlink()    # a sender that was never dumped leaves no file
                except OSError:
                    pass
                stall = next((e for e in self._stalls if e["child"] == c["k"] and e["gen"] == c["gen"]), None)
                err = None
                if child is None:
                    child = {}
                    if not stall:
                        err = "stream process ended without stats (exit code %s)" % pr.exitcode
                if c.get("killed_at_stop"):
                    err = "stream sender %d did not end within %.0f s of the stop (terminated, exit code %s); " \
                          "traceback top: %s" % (c["k"], self.stop_join_s, pr.exitcode, _tb_top(tb))
                    if child.get("log"):
                        down_from = max(x[0] for x in child["log"])
                    else:
                        down_from = c["launched"]
                    self._down.append([round(down_from, 3), round(t_stop, 3), c["k"]])
                err = err or child.get("error")
                if stall:
                    errs.append({"child": c["k"], "gen": c["gen"], "exitcode": pr.exitcode,
                                 "error": "stalled: " + ("no first bulk" if stall["no_first_batch"] else
                                                         "no answered bulk for %.0f s" % stall["idle_s"]),
                                 "traceback": stall["traceback"],
                                 # recovered: restarted, and the restart did not stall in turn
                                 "recovered": c["gen"] == 0 and not any(e["child"] == c["k"] and e["gen"]
                                                                        for e in self._stalls)})
                if err:
                    errs.append({"child": c["k"], "gen": c["gen"], "exitcode": pr.exitcode, "error": err,
                                 "traceback": c["tb"] if tb else None, "recovered": False})
                for t, cc in child.get("cpu_log") or []:
                    merged[t] = merged.get(t, 0.0) + float(cc)
                    seen[t] = seen.get(t, 0) + 1
                for k in ("batches", "rows", "errors", "rejected", "late_batches", "deadline_errors",
                          "late_answers"):
                    self.stats[k] = self.stats.get(k, 0) + int(child.get(k) or 0)
                for k, v in (child.get("unmapped") or {}).items():
                    tot = self.stats.setdefault("unmapped", {})
                    tot[k] = tot.get(k, 0) + int(v)
                for k in ("batch_ms", "log", "took_ms", "slot_wait_ms", "build_ms"):
                    self.stats[k] += [tuple(x) for x in child.get(k) or []] if k == "log" else child.get(k) or []
                self.stats["cpu_s"] = round(self.stats.get("cpu_s", 0.0) + float(child.get("cpu_s") or 0), 2)
                self.stats["wall_s"] = max(self.stats.get("wall_s", 0.0), float(child.get("wall_s") or 0))
            for d in self._down:
                if d[1] is None:
                    d[1] = round(t_stop, 3)       # never sent again before the stop
            self.stats["log"].sort()
            n = self.procs
            self.stats["procs"] = n
            self.stats["restarts"] = sum(1 for c in self._procs if c["gen"])
            self.stats["stalls"] = self._stalls
            self.stats["senders_down"] = sorted(self._down)
            self.stats["child_errors"] = errs
            # every sender's own error, after the stall that failed the stream (a recovered stall is no error)
            hard = ["sender %d: %s" % (e["child"], e["error"]) for e in errs
                    if not e["recovered"] and not (self._fail and e["error"].startswith("stalled"))]
            if self._fail or hard:
                self.stats["error"] = "; ".join(([self._fail] if self._fail else []) + hard)
            # the senders' summed CPU seconds at the times every sender slot logged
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
                                         max(1, getattr(self, "procs", 1) if getattr(self, "_procs", None)
                                             else 1), 1)
            if self.stats.get("cpu_s") else None})
        if self.env.get("kind") != "fake" and not self.env.get("stream_no_verify"):
            # D-143: the rows the server holds under the stream's trace ids, against the rows the senders wrote
            written = int(self.stats.get("rows") or 0) + sum(1 for m in self.stats["markers"] if m.get("ok"))
            out.update(self.verify(written))
            out["written_rows"] = written
        if getattr(self, "out_dir", None):
            Path(self.out_dir).mkdir(parents=True, exist_ok=True)
            Path(self.out_dir, f"stream-{self.system}.json").write_text(json.dumps(out, indent=1))
        return out


def _now_iso():
    t = time.time_ns()
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t // 10**9)) + f".{(t % 10**9) // 10**6:03d}000000Z"


def _iso_ns(ts: str) -> int:
    """'YYYY-MM-DDThh:mm:ss.fffffffffZ' -> epoch nanoseconds."""
    import calendar
    base, _, frac = ts.rstrip("Z").partition(".")
    return calendar.timegm(time.strptime(base, "%Y-%m-%dT%H:%M:%S")) * 10**9 + int((frac or "0").ljust(9, "0")[:9])


def stream_tag(env: dict, system: str) -> str:
    """16 hex digits that name one stream: run, round, unit directory, system and start time."""
    import hashlib
    key = "%s|%s|%s|%s|%s" % (env.get("run_id"), env.get("round"), env.get("_unit_dir", ""), system, time.time_ns())
    return hashlib.sha256(key.encode()).hexdigest()[:16]

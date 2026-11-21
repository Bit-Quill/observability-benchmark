# SPDX-License-Identifier: Apache-2.0
"""Run directory layout (design section 7) and the small I/O helpers every module uses.

    <runs>/<run-id>/run.json                 run id, plan, selection, env summary, created
    <runs>/<run-id>/versions.lock.json       versions, hashes (plan, catalog, dataset manifest)
    <runs>/<run-id>/state.json               conductor state and step list
    <runs>/<run-id>/events.jsonl             one line per state change / unit start / unit end
    <runs>/<run-id>/STOP                     created by `obench stop`; the conductor halts before the next unit
    <runs>/<run-id>/<unit>/manifest.json     unit, attempts, current attempt
    <runs>/<run-id>/<unit>/a<k>/             one attempt: manifest.json, requests.parquet, result.json,
                                             answers-*.json, validation.json, gates.json, health-*.json, telemetry/
    <runs>/<run-id>/report/                  final report and summary.md
    <runs>/<run-id>/live/index.html          live page
Every attempt is kept: a rerun creates a<k+1> and the unit manifest points at it.
"""
from __future__ import annotations

import contextlib
import itertools
import json
import os
import threading
import time

import pyarrow as pa
import pyarrow.parquet as pq

REQ_SCHEMA = pa.schema([
    ("query_id", pa.string()), ("qid", pa.string()), ("purpose", pa.string()), ("iter", pa.int32()),
    ("literal_key", pa.string()), ("step", pa.string()), ("stream", pa.string()),
    ("t_sched_ns", pa.int64()), ("t_start_ns", pa.int64()), ("t_end_ns", pa.int64()),
    ("latency_ms", pa.float64()), ("latency_corr_ms", pa.float64()), ("status", pa.string()),
    ("http_status", pa.int32()), ("n_rows", pa.int64()), ("n_bytes", pa.int64()), ("error", pa.string()),
    ("server_query_id", pa.string()), ("client", pa.string()),
    ("new_conn", pa.bool_()), ("connect_ms", pa.float64()),     # connection opened by the request, connect time
    ("shift_s", pa.int32()),                                     # D-94: seconds an open-loop window moved
    ("proc", pa.int32()),                                        # D-108: driver process that sent it (olproc)
    ("cancel", pa.string()),                                     # D-186: the cancel after a client timeout (JSON)
    ("retries", pa.int32()),                                     # D-194: earlier attempts sent again (queryretry)
])


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def write_json(path: str, obj) -> str:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = "%s.%d-%d.tmp" % (path, os.getpid(), threading.get_ident())     # two writers never share a temp file
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)
        f.write("\n")
    os.replace(tmp, path)
    return path


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def append_jsonl(path: str, obj) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj, sort_keys=True, default=str) + "\n")


def read_jsonl(path: str) -> list:
    try:
        with open(path, encoding="utf-8") as f:
            return [json.loads(x) for x in f if x.strip()]
    except FileNotFoundError:
        return []


STATE_LOCK = "state.lock"          # the run state lock file; obench.archive skips it under the same name
_STATE_LOCKS = {}                  # state.lock path -> [RLock, depth, open file]: re-entrant within a process
_STATE_LOCKS_GUARD = threading.Lock()


class RunDir:
    def __init__(self, root: str, run_id: str):
        self.root = os.path.abspath(root)
        self.id = run_id
        self.path = os.path.join(self.root, run_id)

    def p(self, *parts) -> str:
        return os.path.join(self.path, *parts)

    def exists(self) -> bool:
        return os.path.isfile(self.p("run.json"))

    # --- run level
    def state(self) -> dict:
        return read_json(self.p("state.json"), {})

    @contextlib.contextmanager
    def state_lock(self):
        """Exclusive lock on the run's state (an fcntl lock on state.lock), taken by every state write of the
        conductor and around `obench rerun`'s read-modify-write. Re-entrant within one process."""
        import fcntl
        p = self.p(STATE_LOCK)
        with _STATE_LOCKS_GUARD:
            ent = _STATE_LOCKS.setdefault(p, [threading.RLock(), 0, None])
        with ent[0]:
            if ent[1] == 0:
                os.makedirs(self.path, exist_ok=True)
                ent[2] = open(p, "w")
                fcntl.flock(ent[2], fcntl.LOCK_EX)
            ent[1] += 1
            try:
                yield
            finally:
                ent[1] -= 1
                if ent[1] == 0:
                    ent[2].close()          # releases the lock
                    ent[2] = None

    def save_state(self, st: dict) -> None:
        with self.state_lock():
            st["updated"] = now_iso()
            write_json(self.p("state.json"), st)

    def event(self, kind: str, **kw) -> None:
        append_jsonl(self.p("events.jsonl"), dict(kw, kind=kind, ts=now_iso()))

    def stop_requested(self) -> bool:
        return os.path.exists(self.p("STOP"))

    def request_stop(self, reason: str = "operator") -> None:
        with open(self.p("STOP"), "w") as f:
            f.write(reason + "\n")

    def clear_stop(self) -> None:
        if os.path.exists(self.p("STOP")):
            os.remove(self.p("STOP"))

    # --- units and attempts
    def unit_manifest(self, unit: str) -> dict:
        return read_json(self.p(unit, "manifest.json"), {"unit": unit, "attempts": []})

    def units(self) -> list:
        if not os.path.isdir(self.path):
            return []
        return sorted(d for d in os.listdir(self.path) if os.path.isfile(self.p(d, "manifest.json")) and d.startswith("r"))

    def new_attempt(self, unit: str, info: dict) -> str:
        um = self.unit_manifest(unit)
        k = len(um["attempts"]) + 1
        um["attempts"].append({"attempt": k, "status": "running", "started": now_iso(), **info})
        um["current"] = k
        write_json(self.p(unit, "manifest.json"), um)
        d = self.p(unit, "a%d" % k)
        os.makedirs(d, exist_ok=True)
        return d

    def finish_attempt(self, unit: str, status: str, **kw) -> None:
        um = self.unit_manifest(unit)
        um["attempts"][-1].update(status=status, ended=now_iso(), **kw)
        write_json(self.p(unit, "manifest.json"), um)

    def attempt_dir(self, unit: str, k: int | None = None) -> str | None:
        um = self.unit_manifest(unit)
        if not um["attempts"]:
            return None
        k = k or um.get("current") or len(um["attempts"])
        return self.p(unit, "a%d" % k)

    def attempts(self, unit: str) -> list:
        return self.unit_manifest(unit)["attempts"]


class _RowsView:
    """Read view over the spilled parts and the in-memory tail of a Requests (len, slices, iteration)."""

    def __init__(self, rq):
        self.rq = rq

    def __len__(self):
        return self.rq.n_rows

    def __iter__(self):
        return self.rq.iter_from(0)

    def __getitem__(self, k):
        if isinstance(k, slice):
            start, stop, step = k.indices(len(self))
            out = list(itertools.islice(self.rq.iter_from(start), max(0, stop - start)))
            return out[::step] if step != 1 else out
        n = len(self)
        k = k + n if k < 0 else k
        if not 0 <= k < n:
            raise IndexError(k)
        return next(self.rq.iter_from(k))


class Requests:
    """Collects per-request records of one attempt and writes requests.parquet. With `spill_dir`, every
    `spill_rows` records are written to a part file and dropped from memory (long soaks stay bounded); readers see
    one sequence through `rows` (len, slices, iteration) or stream with `iter_from`."""

    def __init__(self, client: str | None = None, spill_dir: str | None = None, spill_rows: int = 100_000):
        self._mem = []
        self._parts = []              # (path, n_rows)
        self._spilled = 0
        self.client = client
        self.proc = None              # D-108: set by a driver worker process (obench.drivers.olproc)
        self.spill_dir = spill_dir
        self.spill_rows = int(spill_rows)

    @property
    def n_rows(self) -> int:
        return self._spilled + len(self._mem)

    @property
    def rows(self):
        return _RowsView(self) if self._parts else self._mem

    def add(self, res, *, qid: str, query_id: str, purpose: str, i: int = 0, literal_key: str = "",
            step: str = "", stream: str = "", t_sched_ns: int | None = None, shift_s: int | None = None):
        corr = (res.t_end_ns - t_sched_ns) / 1e6 if t_sched_ns is not None else None
        self._mem.append({
            "query_id": query_id, "qid": qid, "purpose": purpose, "iter": int(i), "literal_key": literal_key,
            "step": step, "stream": stream, "t_sched_ns": t_sched_ns, "t_start_ns": int(res.t_start_ns),
            "t_end_ns": int(res.t_end_ns), "latency_ms": (res.t_end_ns - res.t_start_ns) / 1e6,
            "latency_corr_ms": corr, "status": res.status, "http_status": res.http_status, "n_rows": int(res.n_rows),
            "n_bytes": int(res.n_bytes), "error": (res.error or None) and str(res.error)[:500],
            "server_query_id": res.server_query_id, "client": self.client,
            "new_conn": getattr(res, "new_conn", None), "connect_ms": getattr(res, "connect_ms", None),
            "shift_s": shift_s, "proc": self.proc, "cancel": getattr(res, "cancel", None),
            "retries": getattr(res, "retries", None)})
        if self.spill_dir and len(self._mem) >= self.spill_rows:
            self._spill()

    def extend(self, rows: list) -> None:
        """Append records made elsewhere (another driver process, obench.drivers.olproc), same schema."""
        for r in rows:
            self._mem.append({k: r.get(k) for k in REQ_SCHEMA.names})
            if self.spill_dir and len(self._mem) >= self.spill_rows:
                self._spill()

    def _spill(self):
        os.makedirs(self.spill_dir, exist_ok=True)
        path = os.path.join(self.spill_dir, "part-%05d.parquet" % len(self._parts))
        pq.write_table(pa.Table.from_pylist(self._mem, schema=REQ_SCHEMA), path, compression="zstd")
        self._parts.append((path, len(self._mem)))
        self._spilled += len(self._mem)
        self._mem = []

    def iter_from(self, start: int = 0):
        base = 0
        for path, n in list(self._parts):
            if start < base + n:
                rows = pq.read_table(path).to_pylist()
                yield from rows[max(0, start - base):]
            base += n
        mem = self._mem
        yield from mem[max(0, start - base):]

    def write(self, path: str, clock=None) -> str:
        """requests.parquet, with this host's clock pair (`clock`, else the process clocks) in the schema metadata
        so a reader can put each request's monotonic start on UTC (D-173, obench.failedexec)."""
        from .failedexec import anchor_metadata
        os.makedirs(os.path.dirname(path), exist_ok=True)
        schema = REQ_SCHEMA.with_metadata(anchor_metadata(clock))
        if not self._parts:
            pq.write_table(pa.Table.from_pylist(self._mem, schema=schema), path, compression="zstd")
            return path
        with pq.ParquetWriter(path, schema, compression="zstd") as w:
            for p, _n in self._parts:
                w.write_table(pq.read_table(p, schema=REQ_SCHEMA).replace_schema_metadata(schema.metadata))
            if self._mem:
                w.write_table(pa.Table.from_pylist(self._mem, schema=schema))
        for p, _n in self._parts:
            os.remove(p)
        try:
            os.rmdir(self.spill_dir)
        except OSError:
            pass
        return path


def read_requests(path: str, columns: list | None = None) -> list:
    if not os.path.exists(path):
        return []
    return pq.read_table(path, columns=columns).to_pylist()


NOFILE_TARGET = 65536


def raise_nofile(target: int = NOFILE_TARGET) -> tuple:
    """Raise this process's soft open-file limit to `target` (at most the hard limit); -> (soft before, soft after).
    A conductor holds the sockets of every request of its in-process units (a dashboard step with hundreds of users
    opens one or more connections per user and engine node) next to its own ssh and rsync pipes; the common default
    soft limit of 1024 is reached during such a step and every later pipe or socket then fails with EMFILE."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        return soft, resource.getrlimit(resource.RLIMIT_NOFILE)[0]
    except (ImportError, ValueError, OSError):
        return None, None

# SPDX-License-Identifier: Apache-2.0
"""Live counters of the running unit, for progress.json (the engine/dashboard contract). Read by the progress writer
thread every 10 s; nothing here runs on a request or timer path.

Sources:
- query tests: the unit's Requests (requests done, errors, interim p50/p95/p99 and scheduler lag over the last 60 s,
  from the in-memory tail) and `planned`, which the open-loop and serial drivers add to;
- loads: the loaders' per-request records under `<attempt>/load/` (`bulks-*.jsonl` for OS-OPT, `inserts.jsonl` for
  ClickHouse), read incrementally by file offset; the other client's records are copied in during the load
  (obench.loaders.multi). Rows done (2xx bulk items, finished inserts), rows/s over the last 60 s, requests, errors,
  429 retries and ambiguous requests (code 0/502/503/504, D-69); `rows_total` from the manifest;
- client CPU: the loaders' `cpu.jsonl` samples during a load, otherwise this host's /proc/stat between two reads;
- a unit running on the other client writes its own counters to `<attempt>/live.json` (LiveWriter); the conductor
  reads that file over ssh.
Unknown values are None."""
from __future__ import annotations

import glob
import json
import os
import threading
import time

AMBIGUOUS = (0, 502, 503, 504)
WINDOW_S = 60.0
FIELDS = ("rows_done", "rows_total", "rows_per_s_60s", "requests_done", "requests_planned", "errors", "retries",
          "ambiguous", "p50_ms_60s", "p95_ms_60s", "p99_ms_60s", "client_cpu_pct", "lag_p99_ms",
          "step", "offered_rps", "step_ok", "step_errors", "last_step", "target_p99_ms")


def empty() -> dict:
    return {k: None for k in FIELDS}


def _pct(v, q):
    if not v:
        return None
    v = sorted(v)
    return round(v[min(len(v) - 1, int(round(q / 100.0 * (len(v) - 1))))], 3)


class _CpuStat:
    """Whole-host CPU busy % between two reads of /proc/stat (None on the first read or without /proc)."""

    def __init__(self):
        self.prev = None

    def read(self):
        try:
            with open("/proc/stat") as f:
                v = [int(x) for x in f.readline().split()[1:]]
        except (OSError, ValueError):
            return None
        idle, total = v[3] + (v[4] if len(v) > 4 else 0), sum(v)
        prev, self.prev = self.prev, (idle, total)
        if not prev or total <= prev[1]:
            return None
        return round(100.0 * (1 - (idle - prev[0]) / (total - prev[1])), 1)


class _LoadTail:
    """Incremental reader of the load records under one directory."""

    def __init__(self, root):
        self.root = root
        self.off = {}
        self.rows = 0
        self.req = 0
        self.err = 0
        self.retries = 0
        self.amb = 0
        self.recent = []          # (t_end, rows)
        self.cpu = {}             # client dir -> last cpu_pct

    def _lines(self, p):
        try:
            with open(p, "rb") as f:
                f.seek(self.off.get(p, 0))
                data = f.read()
        except OSError:
            return []
        cut = data.rfind(b"\n") + 1          # only whole lines; the rest is read next time
        self.off[p] = self.off.get(p, 0) + cut
        out = []
        for line in data[:cut].splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out

    def poll(self):
        for p in sorted(glob.glob(os.path.join(self.root, "**", "bulks-*.jsonl"), recursive=True)):
            for r in self._lines(p):
                self.req += 1
                code = r.get("code")
                if code == 429:
                    self.retries += 1
                    continue
                if code in AMBIGUOUS:
                    self.amb += 1
                    continue
                if code != 200:
                    self.err += 1
                    continue
                if r.get("ambiguous_code") in AMBIGUOUS:
                    self.amb += 1         # an ambiguous answer the index had applied: rows, and still an ambiguous one
                n = int(r.get("docs") or 0) - int(r.get("items_429") or 0) - int(r.get("items_err") or 0) - \
                    int(r.get("items_retry") or 0)
                self.err += int(r.get("items_err") or 0)
                self.retries += int(r.get("items_429") or 0)
                self.rows += n
                self.recent.append((float(r.get("t") or 0), n))
        for p in sorted(glob.glob(os.path.join(self.root, "**", "inserts.jsonl"), recursive=True)):
            for r in self._lines(p):
                self.req += 1
                amb = r.get("ambiguous") or []
                self.amb += len(amb)
                self.retries += sum(1 for a in amb if a.get("outcome") != "applied")    # sent again
                if r.get("status") != 200 or r.get("error"):
                    self.err += 1
                    continue
                n = int(r.get("rows") or 0)
                self.rows += n
                self.recent.append((float(r.get("t") or 0), n))
        for p in glob.glob(os.path.join(self.root, "**", "cpu.jsonl"), recursive=True):
            rs = self._lines(p)
            if rs:
                self.cpu[os.path.dirname(p)] = rs[-1].get("cpu_pct")
        now = time.time()
        self.recent = [x for x in self.recent if x[0] >= now - WINDOW_S]

    def rate(self):
        if not self.recent:
            return 0.0 if self.req else None
        return round(sum(n for _, n in self.recent) / WINDOW_S, 1)


class UnitLive:
    """Counters of one running unit. `rq` is the unit's Requests; `clock` its clock (monotonic or virtual)."""

    def __init__(self, rq=None, clock=None, ad: str | None = None):
        self.rq, self.clock, self.ad = rq, clock, ad
        self.planned = None
        self.rows_total = None
        self.step = None            # the open-loop step running now (D-79)
        self.last_step = None       # the reading of the step that ended last
        self.lock = threading.Lock()
        self._load = None
        self._seen = 0
        self._errors = 0
        self._cpu = _CpuStat()
        self._cpu.read()

    # ---- written by drivers
    def add_planned(self, n: int) -> None:
        with self.lock:
            self.planned = (self.planned or 0) + int(n)

    def step_begin(self, name: str, offered_rps: float, target_ms: float | None = None) -> None:
        """An open-loop step starts (D-79: its label and offered rate go to progress.json; D-80: the p99 target the
        step is judged against)."""
        with self.lock:
            self.step = {"step": name, "offered_rps": round(float(offered_rps), 3), "from_row": self._rq_n(),
                         "target_p99_ms": float(target_ms) if target_ms else None}

    def step_end(self, rec: dict) -> None:
        """An open-loop step ended: its reading stays visible as the last step until the next one ends."""
        with self.lock:
            self.last_step = {k: rec.get(k) for k in ("step", "offered_rps", "achieved_rps", "ok", "sent", "p99_ms",
                                                      "error_rate", "inflight_cap_full", "search")}
            # D-108: a step whose driver process stalled is not measured
            self.last_step["driver_stall"] = bool(rec.get("driver_stall"))
            self.step = None

    def _rq_n(self) -> int:
        return self.rq.n_rows if self.rq is not None else 0

    def _step_counts(self, c: dict) -> None:
        st, ls = getattr(self, "step", None), getattr(self, "last_step", None)
        c["last_step"] = ls
        if not st:
            return
        rq = self.rq
        if rq is not None:
            n = rq.n_rows
            for r in rq.iter_from(st["from_row"]):     # only the records since the last read (cursor in from_row)
                if st["from_row"] >= n:
                    break
                st["from_row"] += 1
                if r.get("step") != st["step"] or r.get("purpose") == "warmup":
                    continue
                st["ok" if r.get("status") == "ok" else "err"] = st.get("ok" if r.get("status") == "ok" else
                                                                        "err", 0) + 1
        c.update(step=st["step"], offered_rps=st["offered_rps"], target_p99_ms=st.get("target_p99_ms"),
                 step_ok=st.get("ok", 0),
                 step_errors=st.get("err", 0))

    def load(self, rows_total: int | None, root: str | None = None) -> None:
        """A load starts: its records are under `root` (default <attempt>/load)."""
        with self.lock:
            self.rows_total = int(rows_total) if rows_total is not None else None
            self._load = _LoadTail(root or os.path.join(self.ad or ".", "load"))

    # ---- read by the progress writer
    def snapshot(self) -> dict:
        c = empty()
        c["requests_planned"] = self.planned
        if self._load is not None:
            lt = self._load
            lt.poll()
            c.update(rows_done=lt.rows, rows_total=self.rows_total, rows_per_s_60s=lt.rate(), requests_done=lt.req,
                     errors=lt.err, retries=lt.retries, ambiguous=lt.amb)
            cpu = [v for v in lt.cpu.values() if v is not None]
            c["client_cpu_pct"] = max(cpu) if cpu else self._cpu.read()
            return c
        c["client_cpu_pct"] = self._cpu.read()
        self._step_counts(c)
        rq = self.rq
        if rq is None:
            return c
        n = rq.n_rows
        for r in rq.iter_from(self._seen):           # only the records since the last read
            self._errors += r.get("status") != "ok"
            self._seen += 1
            if self._seen >= n:
                break
        c["requests_done"], c["errors"] = n, self._errors
        tail = list(rq._mem[-50000:])
        now = self.clock.now_ns() if self.clock is not None else time.monotonic_ns()
        lo = now - int(WINDOW_S * 1e9)
        lat, lag = [], []
        for r in reversed(tail):
            if r["t_end_ns"] < lo:
                break
            v = r.get("latency_corr_ms")
            lat.append(v if v is not None else r["latency_ms"])
            if r.get("t_sched_ns") is not None:
                lag.append(max(0.0, (r["t_start_ns"] - r["t_sched_ns"]) / 1e6))
        c.update(p50_ms_60s=_pct(lat, 50), p95_ms_60s=_pct(lat, 95), p99_ms_60s=_pct(lat, 99),
                 lag_p99_ms=_pct(lag, 99))
        return c


class LiveWriter:
    """Writes a UnitLive's snapshot to <attempt>/live.json every `every_s` (a unit run for a conductor on another
    host, obench.remote)."""

    def __init__(self, live: UnitLive, path: str, every_s: float = 10.0):
        self.live, self.path, self.every = live, path, every_s
        self.ev = threading.Event()
        self.th = threading.Thread(target=self.loop, daemon=True, name="live")

    def __enter__(self):
        self.th.start()
        return self

    def __exit__(self, *a):
        self.ev.set()
        self.th.join(timeout=5)

    def loop(self):
        try:
            os.nice(5)
        except OSError:
            pass
        while not self.ev.wait(self.every):
            try:
                d = dict(self.live.snapshot(), written_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(d, f)
                os.replace(tmp, self.path)
            except Exception:  # noqa: BLE001  best effort
                pass

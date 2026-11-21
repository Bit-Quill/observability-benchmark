# SPDX-License-Identifier: Apache-2.0
"""Shared executor machinery: the unit context, the serial pass and the open-loop engine.

The open-loop engine has two implementations behind one call:
  real clock     a dispatcher thread waits for each scheduled send time in slices of at most 50 ms
                 (clock.MAX_WAIT_S), then hands the request to a worker pool; closed-loop streams run in their own
                 threads until the deadline
  virtual clock  an event simulation over the same schedule (used with the fake backend): each request starts at
                 max(scheduled time, first free worker) and the backend's simulated latency decides its end
Both record the same per-request rows (scheduled, start and end time), so every reading is computed the same way.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .. import answers, backends, render, stats
from .. import queryretry
from ..context import render_context
from ..rundir import Requests, read_json


@dataclass
class UnitCtx:
    run: object                       # RunDir
    plan: object
    cat: object
    env: dict                         # lane env (targets, clock, round set)
    step: object                      # select.Step
    system: str                       # "os" | "ch" | "both"
    unit: str
    ad: str                           # attempt directory
    clock: object
    rq: Requests
    client: str | None = None
    seq: list = field(default_factory=lambda: [0])
    live: object = None               # obench.unitlive.UnitLive of the unit (progress.json counters), or None
    stream_check: object = None       # D-111: callable raising when the unit's ingest stream failed, or None
    _backends: dict = field(default_factory=dict)

    @property
    def params(self) -> dict:
        return self.step.test.params

    @property
    def round(self) -> int:
        return self.step.round

    @property
    def test_id(self) -> str:
        return self.step.test.id

    def backend(self, system: str | None = None, lang: str | None = None, env: dict | None = None):
        system = system or self.system
        lang = lang or backends.LANG_OF[system]
        key = (system, lang, id(env) if env else 0)
        if key not in self._backends:
            self._backends[key] = backends.make_backend(env or self.env, system, lang)
        return self._backends[key]

    def rctx(self, suffix=None, tier=None):
        return render_context(self.env, self.plan, self.cat, self.round, suffix=suffix, tier=tier,
                              run_id=self.run.id)

    def qid_for(self, qid, purpose, lk, i=None) -> str:
        """<unit>:<qid>:<purpose>:<literal_key>:<iteration>-<sequence> (unique within the unit)."""
        self.seq[0] += 1
        return answers.query_id(self.unit, qid, purpose, lk, "%s-%d" % ("x" if i is None else i, self.seq[0]))

    def result_of(self, test_id: str, system: str, round_no: int | None = None) -> dict | None:
        unit = "r%d-%s-%s" % (round_no or self.round, test_id, system)
        for a in reversed(self.run.attempts(unit)):
            # a D-77 failure keeps its measurements: dependants read them (a hold on that knee then fails too)
            if a.get("status") in ("done", "invalid") or a.get("saturation_failed"):
                return read_json(self.run.p(unit, "a%d" % a["attempt"], "result.json"))
        rf = self.env.get("results_from")       # a post-plan reads the round's own results (D-71)
        if rf and os.path.isdir(rf):
            from ..rundir import RunDir
            rd = RunDir(os.path.dirname(rf.rstrip("/")), os.path.basename(rf.rstrip("/")))
            for a in reversed(rd.attempts(unit)):
                if a.get("status") in ("done", "invalid") or a.get("saturation_failed"):
                    return read_json(rd.p(unit, "a%d" % a["attempt"], "result.json"))
        return None

    def attempt_dir_of(self, test_id: str, system: str, round_no: int | None = None) -> str | None:
        """The directory of the latest finished attempt (done or invalid) of another unit of this round, in this run
        or, for a post-plan run, in the round's own run (`results_from`, D-71); None when there is none."""
        unit = "r%d-%s-%s" % (round_no or self.round, test_id, system)
        rds = [self.run]
        rf = self.env.get("results_from")
        if rf and os.path.isdir(rf):
            from ..rundir import RunDir
            rds.append(RunDir(os.path.dirname(rf.rstrip("/")), os.path.basename(rf.rstrip("/"))))
        for rd in rds:
            if not os.path.exists(rd.p(unit, "manifest.json")):
                continue
            for a in reversed(rd.attempts(unit)):
                if a.get("status") in ("done", "invalid"):
                    return rd.p(unit, "a%d" % a["attempt"])
        return None

    def prior_results(self, test_id: str, system: str, round_no: int | None = None) -> list:
        """D-80: every earlier finished attempt of this unit, as [(label, result)]: this run's own earlier attempts,
        the round's run (`results_from`) and the round's other post-plan runs (same `results_from`, or named
        `<round run>-tp...`). Read only for secondary readings; the current attempt is not included."""
        from ..rundir import RunDir
        unit = "r%d-%s-%s" % (round_no or self.round, test_id, system)
        runs = [self.run]
        rf = self.env.get("results_from")
        if rf and os.path.isdir(rf):
            root, name = os.path.dirname(rf.rstrip("/")), os.path.basename(rf.rstrip("/"))
            runs.append(RunDir(root, name))
            for d in sorted(os.listdir(root)):
                if d in (name, self.run.id) or not os.path.isfile(os.path.join(root, d, "run.json")):
                    continue
                info = read_json(os.path.join(root, d, "run.json")) or {}
                if info.get("results_from") == name or d.startswith(name + "-tp"):
                    runs.append(RunDir(root, d))
        out = []
        for rd in runs:
            if not os.path.exists(rd.p(unit, "manifest.json")):
                continue
            for a in rd.attempts(unit):
                if a.get("status") in (None, "running"):
                    continue
                r = read_json(rd.p(unit, "a%d" % a["attempt"], "result.json"))
                if isinstance(r, dict) and r.get("steps"):
                    out.append(("%s/a%d" % (rd.id, a["attempt"]), r))
        return out

    def seed(self, *parts) -> int:
        return render.h("|".join(map(str, (self.test_id,) + parts)), self.round)

    def scale(self, x: float) -> float:
        """Durations from the plan, multiplied by env["time_scale"] (default 1; only for experiments)."""
        return float(x) * float(self.env.get("time_scale", 1.0))


# ------------------------------------------------------------------------------------------------ serial
def execute_one(ctx: UnitCtx, be, q, lit, purpose, i, timeout_s, capture=False, step="", stream="", n=None):
    lang = be.lang
    text = render.render(q, be.system, lang, lit)
    lk = render.literal_key(lit)
    sqid = ctx.qid_for(q.id, purpose, lk, i if n is None else n)
    # D-194: an answer refusing the query for the engine's memory state is sent again, up to the unit's limit; each
    # refused attempt is its own row (purpose <purpose>_retry, read by no score), the execution is the last attempt
    limit, k = queryretry.limit(getattr(ctx, "params", None), getattr(ctx, "env", None)), 0
    while True:
        res = be.execute(text, timeout_s=timeout_s, query_id=sqid if k == 0 else "%s-r%d" % (sqid, k),
                         capture=capture)
        cancel_on_timeout(ctx, be, res, sqid)
        if k >= limit or not queryretry.retryable(res.status, res.http_status, res.error):
            break
        ctx.rq.add(res, qid=q.id, query_id="%s:%s:%s:try%d" % (q.id, purpose, i, k + 1), purpose=purpose + "_retry",
                   i=i, literal_key=lk, step=step, stream=stream)
        k += 1
        time.sleep(queryretry.backoff_s(k))
    if k:
        res.retries = k
    ctx.rq.add(res, qid=q.id, query_id="%s:%s:%s" % (q.id, purpose, i), purpose=purpose, i=i, literal_key=lk,
               step=step, stream=stream)
    return res


def cancel_on_timeout(ctx: UnitCtx, be, res, sqid: str) -> None:
    """D-186: a request the client gave up on with no answer (status timeout, no HTTP status) can keep running on
    the server and overlap the next execution. The backend's `cancel(query_id)` stops it (OS-OPT: the tasks that
    carry the request's X-Opaque-Id, cancelled through `_tasks`; ClickHouse: KILL QUERY by query_id) and waits until
    it is gone, before the next execution is sent; its record goes to the request row (`cancel`). The clock of the
    timed-out request has stopped already, so no latency changes. env `cancel_on_timeout: false` turns it off."""
    if res.status != "timeout" or res.http_status or not hasattr(be, "cancel"):
        return
    if (ctx.env or {}).get("cancel_on_timeout") is False:
        return
    try:
        rec = be.cancel(sqid)
    except Exception as e:  # noqa: BLE001  a failed cancel is recorded, never a unit error
        rec = {"outcome": "cancel failed: %s: %s" % (type(e).__name__, str(e)[:200])}
    if rec:
        res.cancel = json.dumps(rec, sort_keys=True, default=str)


def ordered(ctx: UnitCtx, qids: list, shuffle: bool, salt: str = "") -> list:
    out = list(qids)
    if shuffle:
        random.Random(ctx.seed("order", salt)).shuffle(out)
    return out


def ublock(ctx, suffix: str = "") -> str | None:
    """D-94 unique-text block of this unit: the test id (or params `unique_block`) plus a suffix; None when the test
    sets `unique_texts: false` (experiments that repeat texts on purpose)."""
    p = ctx.params or {}
    if p.get("unique_texts") is False:
        return None
    return str(p.get("unique_block") or ctx.test_id) + suffix


def serial_pass(ctx: UnitCtx, be, qids: list, p: dict, rc=None, step: str = "", window: str | None = None,
                block: str | None = None) -> dict:
    """Warm-up executions (recorded, not scored), then hot iterations with rotated literals until max_iter or
    max_s, at least min_iter (TC-SER-01). block (D-94): every execution gets a window of its own."""
    rc = rc or ctx.rctx()
    warm, mn, mx = int(p.get("warmup", 10)), int(p.get("min_iter", 5)), int(p.get("max_iter", 20))
    if getattr(ctx, "live", None) is not None:          # an upper bound: hot iterations stop early at max_s
        ctx.live.add_planned(len(qids) * (warm + mx))
    max_ns = int(ctx.scale(p.get("max_s", 120)) * 1e9)
    tmo = float(p.get("timeout_s", 60))
    out = {}
    for qid in ordered(ctx, qids, bool(p.get("shuffle", True)), step):
        q = ctx.cat.get(qid)
        if q.text(be.system, be.lang) is None:
            out[qid] = {"skipped": "no %s text" % be.lang}
            continue
        w, hot, errs = [], [], 0
        for i in range(warm):
            r = execute_one(ctx, be, q, render.literals(q, ctx.round, i, "hot", rc, window=window, block=block),
                            "warmup", i, tmo, step=step)
            w.append(r.latency_ms if r.ok else None)
        t0 = ctx.clock.now_ns()
        i = 0
        while i < mx and (i < mn or ctx.clock.now_ns() - t0 < max_ns):
            r = execute_one(ctx, be, q, render.literals(q, ctx.round, warm + i, "hot", rc, window=window,
                                                        block=block), "hot", warm + i, tmo, step=step)
            if r.ok:
                hot.append(r.latency_ms)
            else:
                errs += 1
            i += 1
        out[qid] = {"warmup": w, "hot": hot, "errors": errs, "summary": stats.summary(hot)}
    return out


# ------------------------------------------------------------------------------------------------ open loop
@dataclass
class Item:
    t: float                          # send offset (s) from the schedule start
    qid: str
    lit: dict
    purpose: str = "sweep"
    i: int = 0
    step: str = ""
    stream: str = ""
    shift_s: int | None = None        # D-94: seconds the open-loop window moved (0: an alert's pinned window)


WINDOW_SHIFT = "per-request"          # D-94: open-loop unit results carry window_shift = this


def open_loop_lit(ctx, q, n: int, rc) -> tuple:
    """(literals, shift_s) of open-loop request n of query q: the window moves with n (D-94)."""
    return (render.literals(q, ctx.round, n, "sweep", rc, shift_index=n), render.window_shift_s(q, n, rc))


def poisson_items(ctx, weights: dict, rate: float, duration_s: float, warmup_s: float, rc, step: str,
                  seed: int, timeout_window=None) -> list:
    """Seeded Poisson arrivals; each request draws its query by weight and its literals by the rotation rule, its
    window moved by its per-query sequence number (D-94). The same seed gives the same sequence on both engines."""
    rng = random.Random(seed)
    names = list(weights)
    cum, tot = [], 0.0
    for n in names:
        tot += float(weights[n])
        cum.append(tot)
    counters = {}
    out, t = [], 0.0
    end = warmup_s + duration_s
    if rate <= 0:
        return out
    while True:
        t += rng.expovariate(rate)
        if t >= end:
            break
        x = rng.random() * tot
        qid = names[next(k for k, c in enumerate(cum) if c >= x)]
        k = counters.get(qid, 0)
        counters[qid] = k + 1
        q = ctx.cat.get(qid)
        lit, sh = open_loop_lit(ctx, q, k, rc)
        out.append(Item(t=t, qid=qid, lit=lit, purpose="warmup" if t < warmup_s else "sweep", i=k, step=step,
                        shift_s=sh))
    return out


@dataclass
class ClosedStream:
    """A closed-loop stream: sends its next request when the previous one returns (TC-ISO-01 heavy streams)."""
    name: str
    items: list                       # cycle of (qid, lit)
    purpose: str = "heavy"
    timeout_s: float = 300.0
    wrap: bool = True                 # False (D-94): the stream stops after its last item instead of repeating


def run_open_loop(ctx: UnitCtx, be, items: list, timeout_s: float, workers: int, duration_s: float,
                  streams: list | None = None, on_done=None) -> dict:
    """Run a schedule; returns {"lateness_ms": [...], "completed": n, "max_inflight": k}."""
    items = sorted(items, key=lambda x: x.t)
    if getattr(ctx, "live", None) is not None:
        ctx.live.add_planned(len(items))
    if ctx.clock.virtual:
        return _simulate(ctx, be, items, timeout_s, workers, duration_s, streams or [], on_done)
    return _threaded(ctx, be, items, timeout_s, workers, duration_s, streams or [], on_done)


def _record(ctx, be, it, res, t_sched):
    ctx.rq.add(res, qid=it.qid, query_id="%s:%s:%s" % (it.qid, it.purpose, it.i), purpose=it.purpose, i=it.i,
               literal_key=render.literal_key(it.lit), step=it.step, stream=it.stream, t_sched_ns=t_sched,
               shift_s=it.shift_s)


def _send(ctx, be, it, timeout_s):
    q = ctx.cat.get(it.qid)
    text = render.render(q, be.system, be.lang, it.lit)
    return be.execute(text, timeout_s=timeout_s, query_id=ctx.qid_for(it.qid, it.purpose, render.literal_key(it.lit)),
                      capture=False)


def _simulate(ctx, be, items, timeout_s, workers, duration_s, streams, on_done):
    clock = ctx.clock
    t0 = clock.now_ns()
    busy = []                         # heap of end times
    events = [(t0 + int(it.t * 1e9), 0, k, it) for k, it in enumerate(items)]
    deadline = t0 + int(duration_s * 1e9)
    for j, s in enumerate(streams):
        events.append((t0, 1, -(j + 1), (s, 0)))
    heapq.heapify(events)
    lateness, done, maxin = [], 0, 0
    sched, slot = [], []                   # the simulated timer wakes on time; any delay is the wait for a worker
    while events:
        t_ev, kind, k, payload = heapq.heappop(events)
        while busy and busy[0] <= t_ev:
            heapq.heappop(busy)
        if kind == 0:
            it = payload
            start = t_ev if len(busy) < workers else heapq.heappop(busy)
        else:
            s, n = payload
            if t_ev >= deadline or (not s.wrap and n >= len(s.items)):
                continue
            qid, lit = s.items[n % len(s.items)]
            it = Item(t=0, qid=qid, lit=lit, purpose=s.purpose, i=n, step="", stream=s.name)
            start = t_ev
        if hasattr(be, "set_inflight"):
            be.set_inflight(len(busy))
        clock.set_ns(max(start, clock.now_ns()) if kind == 1 else start)
        res = _send(ctx, be, it, timeout_s if kind == 0 else s.timeout_s)
        _record(ctx, be, it, res, t_ev)
        if on_done:
            on_done(it, res, t_ev)
        heapq.heappush(busy, res.t_end_ns)
        maxin = max(maxin, len(busy))
        lateness.append((res.t_start_ns - t_ev) / 1e6)
        if kind == 0:
            sched.append(0.0)
            slot.append(max(0.0, (start - t_ev) / 1e6))
        done += 1
        if kind == 1:
            heapq.heappush(events, (res.t_end_ns, 1, k, (s, n + 1)))
    clock.set_ns(max([clock.now_ns(), deadline] + busy))
    return {"lateness_ms": lateness, "completed": done, "max_inflight": maxin, "simulated": True,
            "sched_lag_ms": sched, "slot_wait_ms": slot, "inflight_cap": max(1, workers)}


PREPARE_LEAD_S = 0.02      # minimum preparation lead: requests are rendered and encoded before their send time
PREPARE_LEAD_MAX_S = 2.0   # cap on the preparation lead of one request
MAX_WAITING_THREADS = 4096  # cap on threads holding prepared requests until their send time
FAST_SWITCH_S = 0.0005     # interpreter switch interval while an open-loop schedule runs
_switch = {"n": 0, "saved": None, "lock": threading.Lock()}


class _FastSwitch:
    """Lower the interpreter's thread switch interval (default 5 ms) while open-loop schedules run. A worker that
    wakes at its send time needs the interpreter lock; with the default interval it can wait up to 5 ms behind a
    thread doing Python work (telemetry parsing, another request's response). Nested and concurrent uses share one
    saved value."""

    def __enter__(self):
        with _switch["lock"]:
            if _switch["n"] == 0:
                _switch["saved"] = sys.getswitchinterval()
                sys.setswitchinterval(min(_switch["saved"], FAST_SWITCH_S))
            _switch["n"] += 1
        return self

    def __exit__(self, *exc):
        with _switch["lock"]:
            _switch["n"] -= 1
            if _switch["n"] == 0 and _switch["saved"] is not None:
                sys.setswitchinterval(_switch["saved"])
                _switch["saved"] = None
        return False


def _prepare(ctx, be, it, timeout_s):
    """Render and encode one scheduled request ahead of its send time. -> fire() -> Result. OS-OPT requests are
    signed inside fire(), after the in-flight slot is taken and before the send clock starts (D-79).
    Backends without `prepare` fall back to execute (the fake backend and any external backend)."""
    q = ctx.cat.get(it.qid)
    text = render.render(q, be.system, be.lang, it.lit)
    qid = ctx.qid_for(it.qid, it.purpose, render.literal_key(it.lit))
    prep = getattr(be, "prepare", None)
    if prep is not None:
        return prep(text, timeout_s=timeout_s, query_id=qid, capture=False)
    return lambda: be.execute(text, timeout_s=timeout_s, query_id=qid, capture=False)


def _peak_in_window(offsets_s: list, window_s: float) -> int:
    """Largest number of scheduled sends inside any window of window_s (offsets sorted)."""
    best, j = 0, 0
    for i, t in enumerate(offsets_s):
        while offsets_s[j] < t - window_s:
            j += 1
        best = max(best, i - j + 1)
    return best


def prepare_leads(offsets_s: list, prep_s: float, base_s: float = PREPARE_LEAD_S, cap_s: float = PREPARE_LEAD_MAX_S,
                  safety: float = 2.0) -> list:
    """Per-request preparation lead (seconds before its send time). Requests are prepared one after another by the
    dispatcher, so every request of a burst must be prepared before the burst's first send: request i gets
    base + safety * prep_s * (requests from i to the end of its burst). A burst is a run of sends less than
    base apart. Capped at cap_s."""
    n = len(offsets_s)
    leads = [0.0] * n
    remaining = 0
    for i in range(n - 1, -1, -1):
        remaining = remaining + 1 if i + 1 < n and offsets_s[i + 1] - offsets_s[i] < base_s else 1
        leads[i] = min(cap_s, base_s + safety * prep_s * remaining)
    return leads


def _peak_waiting(offsets_s: list, leads: list) -> int:
    """Most requests prepared but not yet sent at any time (overlap of the intervals [t - lead, t])."""
    ev = sorted([(t - l, 1) for t, l in zip(offsets_s, leads)] + [(t, -1) for t in offsets_s])
    cur = best = 0
    for _, d in ev:
        cur += d
        best = max(best, cur)
    return best


def _threaded(ctx, be, items, timeout_s, workers, duration_s, streams, on_done, t0_ns=None):
    """Each scheduled request gets its own timer: the dispatcher prepares it (render, encode, sign) ahead of its send
    time and hands it to a worker thread, which waits until the send time itself and sends at once. Simultaneous
    requests (all panels of a dashboard refresh, alert rules sharing a phase) therefore start together instead of
    one after another behind a single dispatcher. The lead per request covers the preparation of the rest of its
    burst (prepare_leads, from the preparation cost measured before the schedule starts). `workers` still caps the
    requests in flight; extra threads hold the prepared requests waiting for their send time."""
    clock = ctx.clock
    lock = threading.Lock()
    lateness = []
    sched = []                         # the timer's own lag: wake-up minus send time, before any in-flight slot wait
    sched_warm = []                    # the same for warm-up requests (not judged)
    slot = []                          # the wait for a free in-flight slot after the wake-up (0 when one was free)
    inflight = [0, 0]
    gate = threading.BoundedSemaphore(max(1, workers))     # in-flight cap (sending, not waiting)
    size = getattr(be, "size_pool", None)
    if size is not None:
        # one pooled connection per in-flight slot and closed stream: a request beyond the client's pool would open
        # a new connection (TCP + TLS) inside its timed window
        size(max(1, workers) + len(streams))
    # preparation cost, measured on the first requests (prepared now and used later, nothing is sent twice)
    pre = {}
    t_m = time.perf_counter()
    for k in range(min(8, len(items))):
        pre[k] = _prepare(ctx, be, items[k], timeout_s)
    prep_s = (time.perf_counter() - t_m) / max(1, len(pre))
    offsets = [it.t for it in items]
    leads = prepare_leads(offsets, prep_s)
    waiting = min(MAX_WAITING_THREADS, _peak_waiting(offsets, leads)) if items else 0

    queued = [0]                       # submitted to the pool and not finished
    nthreads = max(1, workers) + waiting + 4

    def job(fire, it, t_sched, behind=False):
        clock.wait_until_ns(t_sched)        # this request's own timer; never sleeps longer than 50 ms in one wait
        woke = clock.now_ns()
        # H-34: submitted while every pool thread was taken and every in-flight slot was full, this request waited
        # in the pool's queue behind requests that were waiting for a slot: that wait is system backpressure (like
        # the slot wait), not the driver's timer falling behind
        pool_ns = max(0, woke - t_sched) if behind else 0
        waited = not gate.acquire(blocking=False)
        if waited:                          # every in-flight slot taken: wait for one (system backpressure)
            gate.acquire()
        slot_ms = ((clock.now_ns() - woke) / 1e6 if waited else 0.0) + pool_ns / 1e6
        with lock:
            inflight[0] += 1
            inflight[1] = max(inflight[1], inflight[0])
        try:
            res = fire()
        finally:
            with lock:
                inflight[0] -= 1
            gate.release()
        with lock:
            _record(ctx, be, it, res, t_sched)
            lateness.append((res.t_start_ns - t_sched) / 1e6)
            # D-82: the client's own scheduling lag is judged over the measured requests, like G-06; warm-up
            # requests (excluded from every reading) keep theirs separately
            (sched_warm if it.purpose == "warmup" else sched).append((woke - pool_ns - t_sched) / 1e6)
            slot.append(slot_ms)
            queued[0] -= 1
        if on_done:
            on_done(it, res, t_sched)

    def closed(s):
        n = 0
        while clock.now_ns() < deadline and (s.wrap or n < len(s.items)):
            qid, lit = s.items[n % len(s.items)]
            it = Item(t=0, qid=qid, lit=lit, purpose=s.purpose, i=n, stream=s.name)
            t = clock.now_ns()
            res = _send(ctx, be, it, s.timeout_s)
            with lock:
                _record(ctx, be, it, res, t)
            n += 1

    threads = [threading.Thread(target=closed, args=(s,), daemon=True) for s in streams]
    with _FastSwitch(), ThreadPoolExecutor(max_workers=nthreads) as pool:
        # start the worker threads before the schedule: the pool creates threads lazily, and creating them inside a
        # burst of simultaneous sends would show up as lateness
        warm = [pool.submit(time.sleep, 0.002) for _ in range(min(nthreads, max(1, len(items))))]
        for f in warm:
            f.result()
        # t0_ns: a start time agreed with other driver processes (obench.drivers.olproc)
        t0 = int(t0_ns) if t0_ns is not None else clock.now_ns() + 50_000_000
        deadline = t0 + int(duration_s * 1e9)
        start_late_ms = max(0.0, (clock.now_ns() - t0) / 1e6)
        clock.wait_until_ns(t0)
        for th in threads:
            th.start()
        lead_ns = [int(l * 1e9) for l in leads]
        for k, it in enumerate(items):
            ts = t0 + int(it.t * 1e9)
            if k not in pre:
                clock.wait_until_ns(ts - lead_ns[k])   # never sleeps longer than 50 ms in one wait
            with lock:
                behind = queued[0] >= nthreads and inflight[0] >= max(1, workers)
                queued[0] += 1
            pool.submit(job, pre.pop(k, None) or _prepare(ctx, be, it, timeout_s), it, ts, behind)
        clock.wait_until_ns(deadline)
    for th in threads:
        th.join(timeout=max(s.timeout_s for s in streams) + 5 if streams else 1)
    return {"lateness_ms": lateness, "completed": len(lateness), "max_inflight": inflight[1], "simulated": False,
            "start_late_ms": start_late_ms, "sched_lag_ms": sched, "sched_lag_warmup_ms": sched_warm,
            "slot_wait_ms": slot, "inflight_cap": max(1, workers)}


def step_stats(rows: list, step: str, measure_s: float) -> dict:
    """Reading of one open-loop step from its request rows (warm-up excluded): achieved rate, p50/p99 of the
    latency from the scheduled send time (so queueing in the client is not hidden), errors and rejections."""
    rs = [r for r in rows if r["step"] == step and r["purpose"] not in ("warmup",) and not r["stream"].startswith("heavy")]
    ok = [r for r in rs if r["status"] == "ok"]
    lat = [r["latency_corr_ms"] if r["latency_corr_ms"] is not None else r["latency_ms"] for r in ok]
    s = stats.summary(lat)
    return {"step": step, "sent": len(rs), "ok": len(ok), "achieved_rps": len(ok) / measure_s if measure_s else 0.0,
            "p50_ms": s.get("p50", math.nan), "p99_ms": s.get("p99", math.nan),
            "error_rate": (len(rs) - len(ok)) / len(rs) if rs else 0.0,
            "rejected": sum(1 for r in rs if r["status"] == "rejected"),
            "timeouts": sum(1 for r in rs if r["status"] == "timeout")}


def weighted_hot_median_s(ser: dict, weights: dict) -> float | None:
    tot, acc = 0.0, 0.0
    for q, w in weights.items():
        m = ((ser or {}).get("queries", {}).get(q) or {}).get("summary", {}).get("median")
        if m:
            tot += float(w)
            acc += float(w) * m / 1000.0
    return acc / tot if tot else None

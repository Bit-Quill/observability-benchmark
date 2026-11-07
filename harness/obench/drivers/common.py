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
import math
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from .. import answers, backends, render, stats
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
            if a.get("status") in ("done", "invalid"):
                return read_json(self.run.p(unit, "a%d" % a["attempt"], "result.json"))
        return None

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
    res = be.execute(text, timeout_s=timeout_s, query_id=ctx.qid_for(q.id, purpose, lk, i if n is None else n),
                     capture=capture)
    ctx.rq.add(res, qid=q.id, query_id="%s:%s:%s" % (q.id, purpose, i), purpose=purpose, i=i, literal_key=lk,
               step=step, stream=stream)
    return res


def ordered(ctx: UnitCtx, qids: list, shuffle: bool, salt: str = "") -> list:
    out = list(qids)
    if shuffle:
        random.Random(ctx.seed("order", salt)).shuffle(out)
    return out


def serial_pass(ctx: UnitCtx, be, qids: list, p: dict, rc=None, step: str = "", window: str | None = None) -> dict:
    """Warm-up executions (recorded, not scored), then hot iterations with rotated literals until max_iter or
    max_s, at least min_iter (TC-SER-01)."""
    rc = rc or ctx.rctx()
    warm, mn, mx = int(p.get("warmup", 10)), int(p.get("min_iter", 5)), int(p.get("max_iter", 20))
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
            r = execute_one(ctx, be, q, render.literals(q, ctx.round, i, "hot", rc, window=window), "warmup", i, tmo,
                            step=step)
            w.append(r.latency_ms if r.ok else None)
        t0 = ctx.clock.now_ns()
        i = 0
        while i < mx and (i < mn or ctx.clock.now_ns() - t0 < max_ns):
            r = execute_one(ctx, be, q, render.literals(q, ctx.round, warm + i, "hot", rc, window=window), "hot",
                            warm + i, tmo, step=step)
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


def poisson_items(ctx, weights: dict, rate: float, duration_s: float, warmup_s: float, rc, step: str,
                  seed: int, timeout_window=None) -> list:
    """Seeded Poisson arrivals; each request draws its query by weight and its literals by the rotation rule.
    The same seed gives the same sequence on both engines."""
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
        out.append(Item(t=t, qid=qid, lit=render.literals(q, ctx.round, k, "sweep", rc),
                        purpose="warmup" if t < warmup_s else "sweep", i=k, step=step))
    return out


@dataclass
class ClosedStream:
    """A closed-loop stream: sends its next request when the previous one returns (TC-ISO-01 heavy streams)."""
    name: str
    items: list                       # cycle of (qid, lit)
    purpose: str = "heavy"
    timeout_s: float = 300.0


def run_open_loop(ctx: UnitCtx, be, items: list, timeout_s: float, workers: int, duration_s: float,
                  streams: list | None = None, on_done=None) -> dict:
    """Run a schedule; returns {"lateness_ms": [...], "completed": n, "max_inflight": k}."""
    items = sorted(items, key=lambda x: x.t)
    if ctx.clock.virtual:
        return _simulate(ctx, be, items, timeout_s, workers, duration_s, streams or [], on_done)
    return _threaded(ctx, be, items, timeout_s, workers, duration_s, streams or [], on_done)


def _record(ctx, be, it, res, t_sched):
    ctx.rq.add(res, qid=it.qid, query_id="%s:%s:%s" % (it.qid, it.purpose, it.i), purpose=it.purpose, i=it.i,
               literal_key=render.literal_key(it.lit), step=it.step, stream=it.stream, t_sched_ns=t_sched)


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
    while events:
        t_ev, kind, k, payload = heapq.heappop(events)
        while busy and busy[0] <= t_ev:
            heapq.heappop(busy)
        if kind == 0:
            it = payload
            start = t_ev if len(busy) < workers else heapq.heappop(busy)
        else:
            s, n = payload
            if t_ev >= deadline:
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
        done += 1
        if kind == 1:
            heapq.heappush(events, (res.t_end_ns, 1, k, (s, n + 1)))
    clock.set_ns(max([clock.now_ns(), deadline] + busy))
    return {"lateness_ms": lateness, "completed": done, "max_inflight": maxin, "simulated": True}


def _threaded(ctx, be, items, timeout_s, workers, duration_s, streams, on_done):
    clock = ctx.clock
    lock = threading.Lock()
    lateness = []
    inflight = [0, 0]

    def job(it, t_sched):
        with lock:
            inflight[0] += 1
            inflight[1] = max(inflight[1], inflight[0])
        try:
            res = _send(ctx, be, it, timeout_s)
        finally:
            with lock:
                inflight[0] -= 1
        with lock:
            _record(ctx, be, it, res, t_sched)
            lateness.append((res.t_start_ns - t_sched) / 1e6)
        if on_done:
            on_done(it, res, t_sched)

    def closed(s):
        n = 0
        while clock.now_ns() < deadline:
            qid, lit = s.items[n % len(s.items)]
            it = Item(t=0, qid=qid, lit=lit, purpose=s.purpose, i=n, stream=s.name)
            t = clock.now_ns()
            res = _send(ctx, be, it, s.timeout_s)
            with lock:
                _record(ctx, be, it, res, t)
            n += 1

    threads = [threading.Thread(target=closed, args=(s,), daemon=True) for s in streams]
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        # start every worker thread before the schedule: the pool creates threads lazily, and creating them inside a
        # burst of simultaneous sends (dashboard panels) would show up as scheduler lateness
        warm = [pool.submit(time.sleep, 0.002) for _ in range(min(max(1, workers), max(1, len(items))))]
        for f in warm:
            f.result()
        t0 = clock.now_ns() + 50_000_000
        deadline = t0 + int(duration_s * 1e9)
        clock.wait_until_ns(t0)
        for th in threads:
            th.start()
        for it in items:
            ts = t0 + int(it.t * 1e9)
            clock.wait_until_ns(ts)          # never sleeps longer than 50 ms in one wait
            pool.submit(job, it, ts)
        clock.wait_until_ns(deadline)
    for th in threads:
        th.join(timeout=max(s.timeout_s for s in streams) + 5 if streams else 1)
    return {"lateness_ms": lateness, "completed": len(lateness), "max_inflight": inflight[1], "simulated": False}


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

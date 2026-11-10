# SPDX-License-Identifier: Apache-2.0
"""In-flight ceiling of one driver process (D-96), measured against a loopback HTTPS server.

The open-loop engine (obench.drivers.common._threaded) holds one thread and one pooled connection per request in
flight. This experiment finds how many requests in flight one driver process carries while its own scheduling lag
stays within the G-06 limit (p99 <= 5 ms), with every request answered. A loopback HTTPS server holds each request
for a fixed delay and answers like the ClickHouse HTTP interface (JSONCompact), and the real ClickHouse backend
(TLS, pooled connections) sends to it, so N requests in flight come from N / delay requests per second. The rate stays
under the per-process scheduling rate of the plans (`per_proc_rps`, 150), so the in-flight count, not the rate, is
what grows. It also reads the host limits that bound the in-flight count of all processes together: open files per
process, threads, and the kernel's thread and pid limits.

    python -m obench.experiments.inflight --out DIR [--inflight 256,512,1024,2048,4096] [--rate 120] [--measure-s 60]

Writes DIR/inflight.json: per in-flight level the scheduling lag p50/p99, achieved rate, errors, the process's peak
threads and open files, and pass/fail; `ceiling` is the largest level that passed. Run it on the client host type of
the stack (the plans' `per_proc_inflight` comes from it); the server shares the host, so its own CPU counts against
the result, which makes the ceiling a lower bound.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import resource
import ssl
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

RESPONSE = b'{"meta":[{"name":"x","type":"UInt8"}],"data":[[1]],"rows":1}'


# ---------------------------------------------------------------------------------------------- loopback server
async def _handle(reader, writer, delay_s):
    try:
        while True:
            head = await reader.readuntil(b"\r\n\r\n")
            n = 0
            for line in head.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    n = int(line.split(b":", 1)[1])
            if n:
                await reader.readexactly(n)
            await asyncio.sleep(delay_s)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n"
                         b"Connection: keep-alive\r\n\r\n%s" % (len(RESPONSE), RESPONSE))
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError):
        pass
    finally:
        writer.close()


def serve(port: int, delay_s: float, cert: str, key: str) -> None:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)

    async def main():
        srv = await asyncio.start_server(lambda r, w: _handle(r, w, delay_s), "127.0.0.1", port, ssl=ctx,
                                         backlog=16384, limit=1 << 20)
        async with srv:
            await srv.serve_forever()
    asyncio.run(main())


# ---------------------------------------------------------------------------------------------- one level
def _limits() -> dict:
    out = {"nofile_soft": resource.getrlimit(resource.RLIMIT_NOFILE)[0],
           "nofile_hard": resource.getrlimit(resource.RLIMIT_NOFILE)[1],
           "nproc_soft": resource.getrlimit(resource.RLIMIT_NPROC)[0], "cpus": os.cpu_count()}
    for name, path in (("threads_max", "/proc/sys/kernel/threads-max"), ("pid_max", "/proc/sys/kernel/pid_max")):
        try:
            with open(path) as f:
                out[name] = int(f.read().strip())
        except OSError:
            out[name] = None
    return out


class _Rq:
    def __init__(self):
        self.rows = []

    def add(self, res, **kw):
        self.rows.append((res.status, kw.get("purpose")))


def level(port: int, cert: str, inflight: int, rate: float, measure_s: float, seed: int = 7) -> dict:
    from ..backends.chhttp import ChBackend
    from ..clock import make as make_clock
    from ..drivers import common
    delay = inflight / rate
    env = {"ch": {"hosts": [{"private_dns": "127.0.0.1"}], "https_port": port, "user": "u", "password": "p",
                  "ca_file": cert}, "region": "none"}
    be = ChBackend(env, database="d")
    q = SimpleNamespace(id="X", macros={}, text=lambda system, lang: "SELECT 1")
    rq = _Rq()
    ctx = SimpleNamespace(clock=make_clock({}), cat=SimpleNamespace(get=lambda qid: q), rq=rq, live=None,
                          qid_for=lambda qid, purpose, lk, i=None: "inflight-%d" % random.getrandbits(48))
    warm = delay + 5.0
    rng = random.Random(seed)
    items, t = [], 0.0
    while True:
        t += rng.expovariate(rate)
        if t >= warm + measure_s:
            break
        items.append(common.Item(t=t, qid="X", lit={}, purpose="warmup" if t < warm else "sweep"))
    peak = {"threads": 0, "fds": 0}
    stop = threading.Event()

    def sample():
        while not stop.is_set():
            peak["threads"] = max(peak["threads"], threading.active_count())
            try:
                peak["fds"] = max(peak["fds"], len(os.listdir("/proc/self/fd")))
            except OSError:
                pass
            stop.wait(0.5)
    th = threading.Thread(target=sample, daemon=True)
    th.start()
    t0 = time.time()
    cpu0 = time.process_time()
    info = common._threaded(ctx, be, items, delay + 30.0, int(inflight * 1.5) + 16, warm + measure_s, [], None)
    cpu = time.process_time() - cpu0
    wall = time.time() - t0
    stop.set()
    lag = sorted(info["sched_lag_ms"])
    pct = (lambda p: lag[min(len(lag) - 1, int(p * len(lag)))] if lag else None)  # noqa: E731
    errs = sum(1 for st, pu in rq.rows if st != "ok")
    meas = sum(1 for st, pu in rq.rows if pu != "warmup" and st == "ok")
    out = {"inflight": inflight, "rate_rps": rate, "delay_s": round(delay, 2), "requests": len(items),
           "measured_ok": meas, "achieved_rps": round(meas / measure_s, 2), "errors": errs,
           "max_inflight": info["max_inflight"], "lag_p50_ms": pct(0.50), "lag_p99_ms": pct(0.99),
           "slot_waited": sum(1 for x in info["slot_wait_ms"] if x > 0), "threads_peak": peak["threads"],
           "fds_peak": peak["fds"], "cpu_s": round(cpu, 1), "wall_s": round(wall, 1),
           "rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)}
    out["pass"] = bool(errs == 0 and out["lag_p99_ms"] is not None and out["lag_p99_ms"] <= 5.0
                       and out["max_inflight"] >= 0.9 * inflight and meas >= 0.98 * rate * measure_s * 0.95)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m obench.experiments.inflight")
    ap.add_argument("--out", required=True)
    ap.add_argument("--inflight", default="256,512,1024,2048,4096")
    ap.add_argument("--rate", type=float, default=120.0)
    ap.add_argument("--measure-s", type=float, default=60.0)
    ap.add_argument("--port", type=int, default=18443)
    ap.add_argument("--level", type=int, help=argparse.SUPPRESS)       # internal: one level in a fresh process
    ap.add_argument("--serve", type=float, help=argparse.SUPPRESS)     # internal: the loopback server (delay s)
    a = ap.parse_args(argv)
    os.makedirs(a.out, exist_ok=True)
    cert, key = os.path.join(a.out, "cert.pem"), os.path.join(a.out, "key.pem")
    if a.serve is not None:
        serve(a.port, a.serve, cert, key)
        return 0
    if a.level is not None:
        print(json.dumps(level(a.port, cert, a.level, a.rate, a.measure_s)))
        return 0
    if not os.path.exists(cert):
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj",
                        "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", key, "-out", cert],
                       check=True, capture_output=True)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))      # inherited by the level processes
    res = {"limits": _limits(), "levels": [], "rate_rps": a.rate, "measure_s": a.measure_s}
    for n in [int(x) for x in a.inflight.split(",") if x.strip()]:
        delay = n / a.rate
        srv = subprocess.Popen([sys.executable, "-m", "obench.experiments.inflight", "--out", a.out, "--port",
                                str(a.port), "--serve", str(delay)])
        time.sleep(2.0)
        try:
            p = subprocess.run([sys.executable, "-m", "obench.experiments.inflight", "--out", a.out, "--port",
                                str(a.port), "--level", str(n), "--rate", str(a.rate), "--measure-s",
                                str(a.measure_s)], capture_output=True, text=True, timeout=delay * 3 + a.measure_s + 300)
            try:
                r = json.loads(p.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                r = {"inflight": n, "pass": False, "error": (p.stderr or "")[-800:]}
        finally:
            srv.terminate()
            srv.wait(timeout=30)
        res["levels"].append(r)
        print(json.dumps(r), flush=True)
        with open(os.path.join(a.out, "inflight.json"), "w") as f:
            json.dump(res, f, indent=1)
        if not r.get("pass"):
            break
    ok = [r["inflight"] for r in res["levels"] if r.get("pass")]
    res["ceiling"] = max(ok) if ok else None
    with open(os.path.join(a.out, "inflight.json"), "w") as f:
        json.dump(res, f, indent=1)
    print(json.dumps({"ceiling": res["ceiling"], "limits": res["limits"]}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

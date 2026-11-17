# SPDX-License-Identifier: Apache-2.0
"""Open-loop schedules run by several driver processes on both clients (D-75).

One Python process schedules at most a few hundred requests per second within the 5 ms lateness limit (G-06): the
interpreter lock serialises the timers. A step at a higher rate is therefore split: its schedule is dealt round robin
into `procs` shares (each share keeps its requests' scheduled times), every share runs in its own process
(`python -m obench.drivers.olproc worker SPEC OUT`), the processes start at one agreed wall-clock time, and their
request records are merged back into the unit's records. Processes are spread over the clients; the conductor's
own client runs its share locally, the other client over SSH with the run's intra key (as the loaders do). Every
merged record names the process that sent it (`proc`, the share's index), so a stall of one process can be found
among the others (D-108, obench.driver_pause).

Each worker holds a pipe from its conductor on stdin and exits with ORPHAN_EXIT at EOF: the conductor never writes to
it, so EOF means the conductor is gone (SIGKILL included), and an orphaned worker would keep querying beside the
resumed step (D-97). ssh forwards the EOF to a worker on the other client.

`procs_for(rate, p)`: `p.procs` when it is a number, else ceil(rate / `per_proc_rps`) (default 150 req/s, well
under what one process schedules within the 5 ms lateness limit), capped at `max_procs` (default 16). A virtual clock
(the fake backend's simulation) runs in this process; on a real clock a one-process step runs in one worker process
too (`in_process`), so the conductor's other work never shares its interpreter.

Record times are monotonic per host. Each worker reports its monotonic - wall offset, and the merge moves every
record onto this process's monotonic clock through wall time (clients are kept within a few ms by chrony); lateness
and latency are differences on one host and are unaffected.
"""
from __future__ import annotations

import json
import math
import os
import shlex
import subprocess
import sys
import threading
import time

from .common import Item, run_open_loop

PER_PROC_RPS = 150.0
MAX_PROCS = 48                  # D-77: 24 per client of a stack (c7g.8xlarge, 32 vCPU each)
START_MARGIN_S = 4.0
PY = "/opt/obench/venv/bin/python"
ORPHAN_EXIT = 75                # exit code of a worker whose conductor is gone


MERGE_BATCH = 50_000      # Records merged from a worker at a time


def procs_for(rate: float, p: dict, inflight: int | None = None) -> int:
    """Driver processes of one step: enough for its rate (`per_proc_rps`) and, D-96, for its in-flight cap
    (`per_proc_inflight`, the measured ceiling of one process within G-06), capped at `max_procs`."""
    v = (p or {}).get("procs", "auto")
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return max(1, int(v))
    per = float((p or {}).get("per_proc_rps", PER_PROC_RPS))
    n = int(math.ceil(float(rate) / per))
    ppi = (p or {}).get("per_proc_inflight")
    if inflight and ppi:
        n = max(n, int(math.ceil(float(inflight) / float(ppi))))
    return max(1, min(int((p or {}).get("max_procs", MAX_PROCS)), n))


def split(items: list, n: int) -> list:
    return [items[k::n] for k in range(n)]


def _slim(env: dict) -> dict:
    return {k: v for k, v in env.items() if not k.startswith("_")}


def _client_hosts(env: dict) -> list:
    """[(client name, private dns or None for this host)], this host first."""
    from ..remote import local_client
    me = local_client(env)
    out = [(me, None)]
    for c in env.get("clients") or []:
        if isinstance(c, dict) and c.get("name") != me and c.get("private_dns") and env.get("intra_key") and \
                env.get("kind") != "fake" and not env.get("_ol_local_only"):
            out.append((c["name"], c["private_dns"]))
    return out


def in_process(ctx, items: list, procs: int) -> bool:
    """Whether a step's schedule runs in this process rather than in worker processes. A virtual clock (the fake
    backend's simulation) and an empty schedule always run here. On a real clock even a one-process step runs in a
    worker: the conductor process runs the other system's unit in a thread at the same time (`parallel_systems`)
    and does that unit's post-processing (requests.parquet, telemetry, saturation, gates) there, which holds the
    interpreter lock for long enough to stop this step's timers and socket reads together. That reads as a client
    limit (G-06, D-77) on a client that is idle. `driver_in_process: true` keeps the old in-process path."""
    if ctx.clock.virtual or not items:
        return True
    return procs <= 1 and bool((getattr(ctx, "params", None) or {}).get("driver_in_process", False))


def run_open_loop_mp(ctx, be, items: list, timeout_s: float, workers: int, duration_s: float, procs: int) -> dict:
    procs = max(1, int(procs))
    if in_process(ctx, items, procs):
        r = run_open_loop(ctx, be, items, timeout_s, workers, duration_s)
        r["procs"] = 1
        return r
    if getattr(ctx, "live", None) is not None:
        ctx.live.add_planned(len(items))
    shares = split(items, procs)
    hosts = _client_hosts(ctx.env)
    root = os.path.join(ctx.ad, "olproc")
    os.makedirs(root, exist_ok=True)
    seq = len([x for x in os.listdir(root) if x.startswith("spec-")])
    code = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    start_wall = time.time() + float(ctx.params.get("start_margin_s", START_MARGIN_S)) + 0.5 * (len(hosts) > 1)
    per_workers = max(4, int(math.ceil(workers / procs)))
    running = []
    for k, share in enumerate(shares):
        cname, host = hosts[k % len(hosts)]
        name = "%03d-%02d" % (seq, k)
        spec = {"env": _slim(ctx.env), "system": be.system, "lang": be.lang, "unit": ctx.unit, "proc": k,
                "items": [[it.t, it.qid, it.lit, it.purpose, it.i, it.step, it.stream, it.shift_s]
                          for it in share],
                "timeout_s": timeout_s, "workers": per_workers, "duration_s": duration_s, "start_wall": start_wall,
                "client": cname, "stdin_guard": True}
        sp, op = os.path.join(root, "spec-%s.json" % name), os.path.join(root, "out-%s.json" % name)
        with open(sp, "w") as f:
            json.dump(spec, f, default=str)
        args = ["-m", "obench.drivers.olproc", "worker", sp, op]
        if host:
            from ..loaders.multi import _remote_cmd
            from ..remote import _rsync
            user = (ctx.env.get("ssh") or {}).get("user", "ubuntu")
            subprocess.run([*_remote_cmd(ctx.env), "%s@%s" % (user, host), "mkdir -p " + shlex.quote(root)],
                           check=True, timeout=60, capture_output=True)
            _rsync(ctx.env, sp, "%s@%s:%s" % (user, host, sp), timeout=120)
            cmd = "cd %s && %s %s > %s.log 2>&1" % (shlex.quote(code), PY, " ".join(shlex.quote(a) for a in args),
                                                    shlex.quote(op))
            # no -n: ssh must forward the pipe's EOF to the remote worker's stdin
            pr = subprocess.Popen([*_remote_cmd(ctx.env), "%s@%s" % (user, host), cmd], stdin=subprocess.PIPE)
        else:
            py = PY if os.path.exists(PY) else sys.executable
            with open(op + ".log", "w") as log:      # the child keeps its own copy of the descriptor
                pr = subprocess.Popen([py, *args], cwd=code, stdin=subprocess.PIPE, stdout=log,
                                      stderr=subprocess.STDOUT)
        running.append((k, cname, host, pr, op))
    try:
        return _collect(ctx, running, procs, duration_s)
    finally:
        for _k, _c, _h, pr, _op in running:    # EOF ends a worker still running after a failed wait
            pr.stdin.close()


def _collect(ctx, running: list, procs: int, duration_s: float) -> dict:
    """Wait for the worker processes and merge their records into the unit's records."""
    lateness, sched, slot, maxin, cap, done, errs = [], [], [], 0, 0, 0, []
    sched_w = []
    at_cap = 0                          # processes whose own in-flight cap was full at some point
    my_off = time.monotonic_ns() - time.time_ns()
    for k, cname, host, pr, op in running:
        rc = pr.wait(timeout=duration_s + START_MARGIN_S + 600)
        if host:
            from ..remote import _rsync
            user = (ctx.env.get("ssh") or {}).get("user", "ubuntu")
            for f in (op, op + ".parquet"):
                try:
                    _rsync(ctx.env, "%s@%s:%s" % (user, host, f), f, timeout=300)
                except Exception as e:  # noqa: BLE001
                    errs.append("proc %d on %s: copy %s: %s" % (k, cname, os.path.basename(f), e))
        try:
            with open(op) as f:
                out = json.load(f)
        except (OSError, ValueError):
            errs.append("proc %d on %s: no result (rc=%s)" % (k, cname, rc))
            continue
        if out.get("error"):
            errs.append("proc %d on %s: %s" % (k, cname, out["error"]))
        shift = my_off - int(out["mono_minus_wall_ns"])
        import pyarrow.parquet as pq
        if os.path.exists(op + ".parquet"):
            for batch in pq.ParquetFile(op + ".parquet").iter_batches(batch_size=MERGE_BATCH):
                rows = batch.to_pylist()
                for r in rows:
                    for c in ("t_sched_ns", "t_start_ns", "t_end_ns"):
                        if r.get(c) is not None:
                            r[c] = int(r[c]) + shift
                    r["client"] = cname
                    r["proc"] = k               # D-108: stalls are judged per driver process
                ctx.rq.extend(rows)
                done += len(rows)
            rows = None
        lateness += out.get("lateness_ms") or []
        sched += out.get("sched_lag_ms") or []
        sched_w += out.get("sched_lag_warmup_ms") or []
        slot += out.get("slot_wait_ms") or []
        maxin += int(out.get("max_inflight") or 0)
        cap += int(out.get("inflight_cap") or 0)
        if out.get("inflight_cap") and int(out.get("max_inflight") or 0) >= int(out["inflight_cap"]):
            at_cap += 1
    if errs:
        raise RuntimeError("open-loop processes failed: " + "; ".join(errs)[:1500])
    return {"lateness_ms": lateness, "sched_lag_ms": sched, "sched_lag_warmup_ms": sched_w, "slot_wait_ms": slot,
            "completed": done,
            "max_inflight": maxin, "inflight_cap": cap, "procs_at_cap": at_cap, "simulated": False, "procs": procs,
            "clients": sorted({c for _, c, _, _, _ in running if c})}


# ------------------------------------------------------------------------------------------------ worker
class _WCtx:
    """The part of UnitCtx the open-loop engine uses."""

    def __init__(self, env, cat, unit, proc, rq, clock):
        self.env, self.cat, self.unit, self.proc, self.rq, self.clock = env, cat, unit, proc, rq, clock
        self.live = None
        self.seq = [0]

    def qid_for(self, qid, purpose, lk, i=None) -> str:
        from .. import answers
        self.seq[0] += 1
        return answers.query_id(self.unit, qid, purpose, lk, "p%d-%s-%d" % (self.proc, "x" if i is None else i,
                                                                           self.seq[0]))


def _orphan_guard() -> None:
    """Exit when stdin reaches EOF, which means the conductor is gone. Reads the raw descriptor: a daemon thread
    blocked in a buffered `sys.stdin` read aborts the interpreter's shutdown."""
    while os.read(0, 4096):
        pass
    os._exit(ORPHAN_EXIT)


def worker(spec_path: str, out_path: str) -> int:
    from ..rundir import raise_nofile
    raise_nofile()
    from .. import backends, catalog
    from ..clock import RealClock
    from ..rundir import Requests
    from .common import _threaded
    spec = json.load(open(spec_path))
    if spec.get("stdin_guard"):         # only a conductor's pipe: stdin from /dev/null would end the worker at once
        threading.Thread(target=_orphan_guard, name="orphan-guard", daemon=True).start()
    out = {"proc": spec["proc"], "mono_minus_wall_ns": time.monotonic_ns() - time.time_ns()}
    try:
        env = spec["env"]
        clk = RealClock()
        env["_clock"] = clk
        cat = catalog.load(env.get("catalog_dir"))
        env["_catalog"] = cat
        be = backends.make_backend(env, spec["system"], spec["lang"])
        rq = Requests(spec.get("client"))
        rq.proc = int(spec["proc"])
        ctx = _WCtx(env, cat, spec["unit"], spec["proc"], rq, clk)
        items = [Item(t=float(x[0]), qid=x[1], lit=x[2], purpose=x[3], i=int(x[4]), step=x[5], stream=x[6],
                      shift_s=x[7] if len(x) > 7 else None) for x in spec["items"]]
        t0_ns = time.monotonic_ns() + int((float(spec["start_wall"]) - time.time()) * 1e9)
        info = _threaded(ctx, be, items, float(spec["timeout_s"]), int(spec["workers"]), float(spec["duration_s"]),
                         [], None, t0_ns=t0_ns)
        rq.write(out_path + ".parquet")
        out.update(lateness_ms=info["lateness_ms"], max_inflight=info["max_inflight"], completed=info["completed"],
                   start_late_ms=info.get("start_late_ms"), sched_lag_ms=info.get("sched_lag_ms"),
                   sched_lag_warmup_ms=info.get("sched_lag_warmup_ms"),
                   slot_wait_ms=info.get("slot_wait_ms"), inflight_cap=info.get("inflight_cap"))
    except Exception as e:  # noqa: BLE001  reported to the parent
        import traceback
        out["error"] = "%s: %s" % (type(e).__name__, str(e)[:800])
        out["traceback"] = traceback.format_exc()[-3000:]
    with open(out_path + ".tmp", "w") as f:
        json.dump(out, f)
    os.replace(out_path + ".tmp", out_path)
    return 1 if out.get("error") else 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "worker":
        sys.exit(worker(sys.argv[2], sys.argv[3]))
    sys.exit("usage: python -m obench.drivers.olproc worker SPEC OUT")

# SPDX-License-Identifier: Apache-2.0
"""Host qualification TC-ENV-01..04, run from a client host. ClickHouse hosts are reached over SSH with the run's
intra key; the probes themselves are infra/deploy/host/qual.py on each host.

  TC-ENV-01 host parity: audits equal per role outside volatile fields (memory within 1%)
  TC-ENV-02 storage: fio seq/rand read/write per CH data volume, every metric within 10% across nodes
  TC-ENV-03 network: iperf3 -P 8 from each client to each CH node, within 10%
  TC-ENV-04 CPU: sysbench cpu 1 and N threads per CH node; nodes > 3% slower than the fastest are move candidates
"""
from __future__ import annotations

import json
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..env import REPO

QUAL_DIR = "/tmp/obench-qual"
QUAL = f"{QUAL_DIR}/qual.py"
HOST_SCRIPTS = ("qual.py", "facts.py")
_pushed: set = set()
PARITY_FIELDS = ("instance_type", "cpu_model", "vendor", "nproc", "threads_per_core", "kernel", "ami", "az", "os",
                 "clocksource")


def _opts(env):
    return ["-i", env["intra_key"]["file"], "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=/opt/obench/keys/known_hosts", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]


def push_scripts(env: dict, host: str) -> None:
    """Copy this client's probe scripts to the host, so every host runs the same probe code as the client."""
    if host in _pushed:
        return
    ssh(env, host, f"mkdir -p {QUAL_DIR}", push=False)
    src = [str(REPO / "infra" / "deploy" / "host" / f) for f in HOST_SCRIPTS]
    p = subprocess.run(["scp", "-q", *_opts(env), *src, f"{env['ssh']['user']}@{host}:{QUAL_DIR}/"],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(f"copy to {host}: rc={p.returncode} {p.stderr[-800:]}")
    _pushed.add(host)


def ssh(env: dict, host: str, cmd: str, timeout: int = 900, push: bool = True) -> str:
    if push:
        push_scripts(env, host)
    args = ["ssh", *_opts(env), f"{env['ssh']['user']}@{host}", cmd]
    p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"ssh {host}: rc={p.returncode} {p.stderr[-800:]}")
    return p.stdout


def probe(env: dict, host: str | None, *args, timeout: int = 900) -> dict:
    cmd = ["python3", QUAL if host else str(REPO / "infra" / "deploy" / "host" / "qual.py"), *map(str, args)]
    if host is None:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError(p.stderr[-800:])
        return json.loads(p.stdout)
    return json.loads(ssh(env, host, " ".join(cmd), timeout))


def _this_client(env):
    me = socket.getfqdn()
    for c in env["clients"]:
        if c["private_dns"] and (c["private_dns"] == me or c["private_dns"].split(".")[0] == me.split(".")[0]):
            return c
    return env["clients"][0]


def env01(env: dict) -> dict:
    me = _this_client(env)
    audits = {}
    for c in env["clients"]:
        audits[c["name"]] = ("client", probe(env, None if c is me else c["private_dns"], "audit"))
    with ThreadPoolExecutor(8) as ex:
        for h, a in zip(env["ch"]["hosts"], ex.map(lambda h: probe(env, h["private_dns"], "audit"), env["ch"]["hosts"])):
            audits[h["name"]] = ("ch", a)
    diffs = []
    for role in ("ch", "client"):
        group = {n: a for n, (r, a) in audits.items() if r == role}
        if len(group) < 2:
            continue
        ref_n, ref = next(iter(group.items()))
        for n, a in group.items():
            for f in PARITY_FIELDS:
                if a.get(f) != ref.get(f):
                    diffs.append({"role": role, "field": f, ref_n: ref.get(f), n: a.get(f)})
            m0, m1 = ref.get("mem_total_kb") or 0, a.get("mem_total_kb") or 0
            if m0 and abs(m1 - m0) / m0 > 0.01:
                diffs.append({"role": role, "field": "mem_total_kb", ref_n: m0, n: m1})
    return {"test": "TC-ENV-01", "pass": not diffs, "diffs": diffs, "audits": {n: a for n, (_, a) in audits.items()}}


def _spread_ok(values: dict, tol: float):
    v = [x for x in values.values() if x]
    return (max(v) / min(v) <= 1 + tol) if v else False


def env02(env: dict, secs: int = 60) -> dict:
    with ThreadPoolExecutor(8) as ex:
        res = dict(zip([h["name"] for h in env["ch"]["hosts"]],
                       ex.map(lambda h: probe(env, h["private_dns"], "fio", "/var/lib/clickhouse", secs,
                                              timeout=secs * 8 + 300), env["ch"]["hosts"])))
    checks = {}
    for job in ("seqread", "seqwrite", "randread", "randwrite"):
        for m in ("iops", "mib_s"):
            checks[f"{job}.{m}"] = _spread_ok({n: r[job][m] for n, r in res.items()}, 0.10)
    return {"test": "TC-ENV-02", "pass": all(checks.values()), "checks": checks, "nodes": res, "seconds": secs}


def env03(env: dict, secs: int = 30) -> dict:
    res = {}
    for h in env["ch"]["hosts"]:
        probe(env, h["private_dns"], "iperf-server")
        res[h["name"]] = probe(env, None, "iperf-client", h["private_dns"], secs, timeout=secs + 120)
    ok = _spread_ok({n: r["received_gbps"] for n, r in res.items()}, 0.10)
    return {"test": "TC-ENV-03", "pass": ok, "client": _this_client(env)["name"], "nodes": res, "seconds": secs}


def env04(env: dict, secs: int = 10) -> dict:
    res = {}
    for h in env["ch"]["hosts"]:
        n = probe(env, h["private_dns"], "audit")["nproc"]
        res[h["name"]] = {"t1": probe(env, h["private_dns"], "sysbench", 1, secs)["events_per_s"],
                          "tn": probe(env, h["private_dns"], "sysbench", n, secs)["events_per_s"], "threads": n}
    best1 = max(r["t1"] for r in res.values())
    bestn = max(r["tn"] for r in res.values())
    move = [n for n, r in res.items() if r["t1"] < best1 * 0.97 or r["tn"] < bestn * 0.97]
    return {"test": "TC-ENV-04", "pass": not move, "move_candidates": move, "nodes": res, "seconds": secs,
            "note": "a move is a stop/start of the instance onto another host; at most 3 moves per node"}


def run_all(env: dict, out_dir: str, fio_s: int = 60, iperf_s: int = 30, cpu_s: int = 10) -> dict:
    d = Path(out_dir) / "env"
    d.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, fn in (("env01", lambda: env01(env)), ("env02", lambda: env02(env, fio_s)),
                     ("env03", lambda: env03(env, iperf_s)), ("env04", lambda: env04(env, cpu_s))):
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = {"pass": False, "error": str(e)[:1500]}
        (d / f"{name}.json").write_text(json.dumps(out[name], indent=1))
    return {k: v.get("pass") for k, v in out.items()}

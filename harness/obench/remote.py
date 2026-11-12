# SPDX-License-Identifier: Apache-2.0
"""Run one unit's executor on the other client host (design: each system is driven from its own client).

The conductor runs on one client. A unit whose client (select.client_for: client A drives OS-OPT in odd rounds and
ClickHouse in even rounds) is another host is executed there: the conductor copies the run directory to the same
path on that host (rsync over SSH with the run's intra key), starts

    python -m obench.remote --env ENV --runs RUNS --run-id RUN --step KEY --unit UNIT --system S --attempt-dir AD

and copies the attempt directory back. Hooks (G-01, G-04, G-05, G-08, G-14) and engine telemetry stay on the
conductor host; requests.parquet and result.json come from the executing host. Both hosts use the same code path,
env.json path and runs directory.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import socket
import subprocess
import sys

REMOTE_PY = "/opt/obench/venv/bin/python"


# ------------------------------------------------------------------- stoppable processes on the other client
def pid_file(key: str) -> str:
    """Where a stoppable process on the other client records its process group id: a file under /tmp on that host,
    named by `key` (its output path), so the run folder keeps its file set."""
    return "/tmp/obench-proc-%s.pid" % hashlib.sha256(key.encode()).hexdigest()[:20]


def stoppable(cmd: str, pidfile: str) -> str:
    """`cmd` (a shell command line) run in a session of its own on the remote host, its process group id written to
    `pidfile` and the file removed when `cmd` ends; the exit status is `cmd`'s. stop_remote ends the group, so every
    child of `cmd` ends too (closing the ssh session does not: the command's output goes to a file)."""
    inner = "echo $$ > %s; %s; rc=$?; rm -f %s; exit $rc" % (shlex.quote(pidfile), cmd, shlex.quote(pidfile))
    return "setsid -w sh -c %s" % shlex.quote(inner)


def stop_remote(ssh_argv: list, target: str, pidfile: str, timeout_s: float = 30) -> None:
    """SIGTERM to the process group a `stoppable` command recorded in `pidfile` on `target` (user@host), waiting up
    to 5 s for a command that has not written its file yet. Best effort: a host that does not answer within
    `timeout_s` is left as it is."""
    q = shlex.quote(pidfile)
    cmd = ("for i in $(seq 20); do [ -s %s ] && break; sleep 0.25; done; "
           "[ -s %s ] && kill -TERM -- -$(cat %s) 2>/dev/null; rm -f %s; true" % (q, q, q, q))
    try:
        subprocess.run([*ssh_argv, target, cmd], capture_output=True, timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        pass


def local_client(env: dict) -> str | None:
    """Name of the client this process runs on (matched by private DNS name), or env["_local_client"]."""
    if env.get("_local_client"):
        return env["_local_client"]
    me = socket.getfqdn().split(".")[0]
    for c in env.get("clients") or []:
        if isinstance(c, dict) and (c.get("private_dns") or "").split(".")[0] == me:
            return c.get("name")
    return None


def remote_host(env: dict, client: str | None) -> str | None:
    """Private DNS name of `client` when it is not this host and remote execution is on; else None."""
    if not client or env.get("kind") == "fake" or not env.get("remote_units", True):
        return None
    me = local_client(env)
    if me is None or me == client:
        return None
    for c in env.get("clients") or []:
        if isinstance(c, dict) and c.get("name") == client:
            return c.get("private_dns")
    return None


def _ssh_opts(env: dict) -> list:
    return ["-i", env["intra_key"]["file"], "-o", "StrictHostKeyChecking=accept-new",
            "-o", "UserKnownHostsFile=/opt/obench/keys/known_hosts", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=8"]


def _rsync(env: dict, src: str, dst: str, timeout: int = 900) -> None:
    e = "ssh " + " ".join(_ssh_opts(env))
    p = subprocess.run(["rsync", "-a", "--exclude", "*.tmp", "-e", e, src, dst], capture_output=True, text=True,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError("rsync %s -> %s: rc=%d %s" % (src, dst, p.returncode, p.stderr[-800:]))


def exec_unit(env: dict, host: str, runs_root: str, run_id: str, step_key: str, unit: str, system: str,
              ad: str, timeout_s: float = 6 * 3600, limit_s: float | None = None) -> dict:
    """Run one unit on `host`; returns {"result": dict, "requests": n, "host": host}. With `limit_s` (a unit
    budget, conductor.bounded) the remote process is ended by `timeout` on that host after the limit: dropping
    the local ssh client does not stop it."""
    user = env.get("ssh", {}).get("user", "ubuntu")
    run_dir = os.path.join(runs_root, run_id)
    subprocess.run(["ssh", *_ssh_opts(env), f"{user}@{host}", "mkdir -p " + run_dir], check=True,
                   capture_output=True, timeout=120)
    _rsync(env, run_dir + "/", f"{user}@{host}:{run_dir}/")
    code = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    lim = f"timeout -k 30 {int(limit_s) + 30} " if limit_s else ""
    cmd = (f"cd {code} && {lim}{REMOTE_PY} -m obench.remote --env {env['_path']} --runs {runs_root} "
           f"--run-id {run_id} --step {step_key} --unit {unit} --system {system} --attempt-dir {ad}")
    rf = env.get("results_from")
    if rf and os.path.isdir(rf):
        # a post-plan unit (D-71) reads the round's results: copy that run's unit manifests and results (not its
        # request records or telemetry) to the other client, and name it there
        e = "ssh " + " ".join(_ssh_opts(env))
        root, name = os.path.dirname(rf.rstrip("/")), os.path.basename(rf.rstrip("/"))
        # D-80: the round's other post-plan runs too (their earlier attempts feed the secondary reading)
        sib = [os.path.join(root, d) for d in sorted(os.listdir(root)) if d.startswith(name + "-tp") and
               os.path.join(root, d) != run_dir.rstrip("/") and os.path.isfile(os.path.join(root, d, "run.json"))]
        for src in [rf.rstrip("/")] + sib:
            subprocess.run(["ssh", *_ssh_opts(env), f"{user}@{host}", "mkdir -p " + src], check=True,
                           capture_output=True, timeout=120)
            p = subprocess.run(["rsync", "-a", "--include", "*/", "--include", "manifest.json", "--include",
                                "result.json", "--include", "state.json", "--include", "run.json", "--exclude", "*",
                                "-e", e, src + "/", f"{user}@{host}:{src}/"], capture_output=True, text=True,
                               timeout=900)
            if p.returncode != 0:
                raise RuntimeError("rsync results_from %s: %s" % (src, p.stderr[-500:]))
        cmd += f" --results-from {rf}"

    p = subprocess.run(["ssh", *_ssh_opts(env), f"{user}@{host}", cmd], capture_output=True, text=True,
                       timeout=timeout_s)
    _rsync(env, f"{user}@{host}:{ad}/", ad + "/")
    with open(os.path.join(ad, "remote.log"), "a", encoding="utf-8") as f:
        f.write("host %s rc=%d\n%s\n%s\n" % (host, p.returncode, p.stdout[-20000:], p.stderr[-20000:]))
    try:
        out = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        out = {"result": {"status": "error", "error": "remote unit failed rc=%d: %s" % (p.returncode,
                                                                                           p.stderr[-1500:])},
               "requests": 0, "failed": True}
    out["host"] = host
    return out


def main(argv=None) -> int:
    from .rundir import raise_nofile
    raise_nofile()                      # H-33: a remote unit's requests hold one socket each
    ap = argparse.ArgumentParser(prog="obench-remote")
    for k in ("--env", "--runs", "--run-id", "--step", "--unit", "--system", "--attempt-dir"):
        ap.add_argument(k, required=True)
    ap.add_argument("--results-from")
    a = ap.parse_args(argv)
    from . import catalog as catalog_mod
    from . import plan as plan_mod
    from .cli import executor_types, load_env
    from .conductor import Conductor
    from .rundir import RunDir, read_json
    from .select import Selection, build_steps
    rd = RunDir(a.runs, a.run_id)
    info = read_json(rd.p("run.json"))
    cat = catalog_mod.load()
    plan = plan_mod.load(info["plan"], cat, executor_types())
    if (info.get("selection") or {}).get("tier"):
        plan.tier = info["selection"]["tier"]
    env = load_env(a.env)
    env["remote_units"] = False                       # never chain to a third host
    if a.results_from:
        env["results_from"] = a.results_from
    sel = info.get("selection", {})
    step = None
    for reuse in (sel.get("reuse_load", False), not sel.get("reuse_load", False)):
        for s in build_steps(plan, Selection(**dict(sel, reuse_load=reuse))):
            if s.key == a.step:
                step = s
        if step:
            break
    if step is None:
        print(json.dumps({"result": {"status": "error", "error": "step %s not found" % a.step}, "requests": 0}))
        return 2
    c = Conductor(plan, cat, env, rd, Selection(**sel))
    out = c.execute_here(step, a.system, a.unit, a.attempt_dir)
    print(json.dumps(out, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())

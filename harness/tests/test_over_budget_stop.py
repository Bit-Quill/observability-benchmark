# SPDX-License-Identifier: Apache-2.0
"""An over-budget stop (conductor.bounded) ends the unit's processes on both clients: a load worker or a driver
process on the other client with its whole process group (remote.stoppable / stop_remote), a local OS-OPT load
worker with its loader processes (multi.end_children_on_sigterm). The in-budget path keeps its results and its
files. The driver processes share one time limit (olproc)."""
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from obench import remote
from obench.drivers import olproc
from obench.drivers.common import Item, UnitStopped
from obench.loaders import multi

HARNESS = str(Path(__file__).resolve().parents[1])


def _alive(pid: int) -> bool:
    try:
        st = Path("/proc/%d/stat" % pid).read_text()
    except OSError:
        return False
    return st.rsplit(")", 1)[1].split()[0] != "Z"


def _gone(pids, within_s=10.0) -> bool:
    end = time.monotonic() + within_s
    while time.monotonic() < end:
        if not any(_alive(p) for p in pids):
            return True
        time.sleep(0.1)
    return False


def _script(path: Path, text: str) -> str:
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """ssh to `user@host` runs the command on this host (bash -c), as the remote login shell would."""
    ssh = _script(tmp_path / "fake-ssh", '#!/bin/sh\nshift\nexec bash -c "$1"\n')
    monkeypatch.setattr(multi, "_remote_cmd", lambda env: [ssh])
    monkeypatch.setattr(remote, "_rsync", lambda env, src, dst, timeout=None: None)
    return ssh


def _env(tmp_path):
    return {"_path": str(tmp_path / "env.json"), "_local_client": "a",
            "clients": [{"name": "a", "private_dns": "a.local"}, {"name": "b", "private_dns": "b.local"}]}


def test_a_stopped_load_ends_the_other_clients_worker_and_its_children(tmp_path, monkeypatch, fake_ssh):
    pids = tmp_path / "pids"
    pids.mkdir()
    monkeypatch.setenv("FAKE_PIDS", str(pids))
    # a worker that starts one child (a loader process) and waits for it
    monkeypatch.setattr(multi, "WORKER_PY", _script(tmp_path / "worker.sh", (
        '#!/bin/sh\nsleep 300 &\necho $! > "$FAKE_PIDS/child"\necho $$ > "$FAKE_PIDS/worker"\nwait\n')))
    env = _env(tmp_path)
    env["_stop"] = stop = threading.Event()
    threading.Timer(2.0, stop.set).start()
    out = tmp_path / "load"
    with pytest.raises(UnitStopped):
        multi.run(env, "os", {"logs": ["/d/l1.parquet"]}, 2, str(out), clients=["b"])
    procs = [int((pids / n).read_text()) for n in ("worker", "child")]
    assert _gone(procs), "the worker or its child still runs"
    assert not os.path.exists(remote.pid_file(str(out / "client-b")))


def test_an_in_budget_remote_load_keeps_its_results_and_files(tmp_path, monkeypatch, fake_ssh):
    monkeypatch.setattr(multi, "WORKER_PY", _script(tmp_path / "worker.py", (
        "#!%s\nimport json, sys\nout = sys.argv[sys.argv.index('--out') + 1]\n"
        "open(out + '/worker.json', 'w').write(json.dumps({'files': 1, 'failed': 0}))\nprint('done')\n"
        % sys.executable)))
    seen = []
    real = subprocess.Popen

    def popen(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(multi.subprocess, "Popen", popen)
    env = _env(tmp_path)
    out = tmp_path / "load"
    r = multi.run(env, "os", {"logs": ["/d/l1.parquet"]}, 2, str(out), clients=["b"])
    cdir = str(out / "client-b")
    assert r["rc"] == {"b": 0} and r["workers"] == [{"files": 1, "failed": 0}]
    assert sorted(os.listdir(cdir)) == ["jobs.json", "worker.json", "worker.log"]
    assert Path(cdir, "worker.log").read_text() == "done\n"
    assert not os.path.exists(remote.pid_file(cdir))
    cmd = next(a[-1] for a in seen if a[-1].startswith("cd "))      # the worker (the mkdir goes first)
    inner = "%s -m obench.loaders.multi worker --env %s --system os --jobs %s/jobs.json --conc 2 --out %s " \
            "--bulk-mb 10 --host-offset 0 > %s/worker.log 2>&1" % (multi.WORKER_PY, env["_path"], cdir, cdir, cdir)
    code = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(multi.__file__))))
    assert cmd == "cd %s && %s" % (code, remote.stoppable(inner, remote.pid_file(cdir)))


def test_a_terminated_os_worker_ends_its_loader_processes(tmp_path):
    prog = tmp_path / "w.py"
    prog.write_text(
        "import os, sys, time\nsys.path.insert(0, %r)\n"
        "def child(p):\n    open(p, 'w').write(str(os.getpid()))\n    time.sleep(300)\n"
        "if __name__ == '__main__':\n"
        "    from concurrent.futures import ProcessPoolExecutor\n    from multiprocessing import get_context\n"
        "    from obench.loaders.multi import end_children_on_sigterm\n    end_children_on_sigterm()\n"
        "    ex = ProcessPoolExecutor(2, mp_context=get_context('spawn'))\n"
        "    fs = [ex.submit(child, sys.argv[1] + str(i)) for i in range(2)]\n"
        "    [f.result() for f in fs]\n" % HARNESS)
    p = subprocess.Popen([sys.executable, str(prog), str(tmp_path / "c")])
    files = [tmp_path / ("c%d" % i) for i in range(2)]
    end = time.monotonic() + 60
    while not all(f.exists() and f.read_text() for f in files) and time.monotonic() < end:
        time.sleep(0.1)
    kids = [int(f.read_text()) for f in files]
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=20) == 143
    assert _gone(kids), "a loader process outlived its worker"


def test_a_stopped_open_loop_unit_ends_the_other_clients_driver(tmp_path, monkeypatch, fake_ssh):
    op = str(tmp_path / "out-000-01.json")
    pid = tmp_path / "driver.pid"
    cmd = remote.stoppable("sh -c 'sleep 300 & echo $! > %s; wait'" % pid, remote.pid_file(op))
    pr = subprocess.Popen([fake_ssh, "u@b.local", cmd])
    end = time.monotonic() + 10
    while not (pid.exists() and pid.read_text().strip()) and time.monotonic() < end:
        time.sleep(0.1)
    ctx = SimpleNamespace(stop=threading.Event(), env={})
    ctx.stop.set()
    with pytest.raises(UnitStopped):
        olproc._wait_procs(ctx, [(1, "b", "b.local", pr, op)], 60)
    assert _gone([int(pid.read_text())])
    pr.wait(timeout=10)


def test_hung_driver_processes_share_one_time_limit(tmp_path, monkeypatch):
    """The stop-flag wait and the result wait count against one limit (duration + start margin + 600 s): a hung
    process raises at that limit, not after twice it."""
    hang = _script(tmp_path / "hang.py", "#!%s\n" % sys.executable + "import time\ntime.sleep(300)\n")
    monkeypatch.setattr(olproc, "PY", hang)
    clock = [0.0]

    def mono():
        clock[0] += 100.0
        return clock[0]
    monkeypatch.setattr(olproc, "time", SimpleNamespace(monotonic=mono, sleep=lambda s: None, time=time.time,
                                                        monotonic_ns=time.monotonic_ns, time_ns=time.time_ns))
    ctx = SimpleNamespace(stop=threading.Event(), env={"kind": "fake", "_local_client": "a"}, clock=SimpleNamespace(
        virtual=False), live=None, ad=str(tmp_path), params={"start_margin_s": 0}, unit="r1-X-os")
    be = SimpleNamespace(system="os", lang="ppl")
    items = [Item(t=0.0, qid="S1", lit={}) for _ in range(4)]
    t0 = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            olproc.run_open_loop_mp(ctx, be, items, 5.0, 4, 1.0, 2)
    finally:
        subprocess.run(["pkill", "-f", hang], check=False)
    assert time.monotonic() - t0 < 30

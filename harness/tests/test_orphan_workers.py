# SPDX-License-Identifier: Apache-2.0
"""Driver workers of a killed conductor do not keep querying beside the resumed step (D-97). A worker exits with
ORPHAN_EXIT when the conductor's pipe on its stdin reaches EOF (real processes, local only), and the engine ends the
stopped conductor run's leftover processes on both clients before an automatic resume (engine fakes)."""
import json
import os
import subprocess
import sys

import pytest

from obench.drivers.olproc import ORPHAN_EXIT

from test_campaign import _to_running, eng  # noqa: F401  (fixture)

HARNESS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The conductor stand-in: one open-loop step in one worker process whose schedule starts in `margin` s
PARENT = r"""
import sys, types
sys.path.insert(0, %(harness)r)
from obench.backends import fake
from obench.drivers.common import Item
from obench.drivers.olproc import run_open_loop_mp
env = dict(fake.fake_env(), _local_client="cli-a")
ctx = types.SimpleNamespace(clock=types.SimpleNamespace(virtual=False), env=env, ad=%(ad)r, unit="r1-x-os",
                            params={"start_margin_s": %(margin)s}, live=None, rq=[])
item = Item(t=0.0, qid="Q7", lit={"os_logs": "logs", "t0": "a", "t1": "b"})
run_open_loop_mp(ctx, types.SimpleNamespace(system="os", lang="ppl"), [item], 10.0, 4, 1.0, 1)
"""

# A subreaper, so the orphaned worker becomes its child and its exit code can be read; prints one JSON line
REAPER = r"""
import ctypes, json, os, signal, subprocess, sys, time
ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0)          # PR_SET_CHILD_SUBREAPER
par = subprocess.Popen([sys.executable, %(parent)r], stdin=subprocess.DEVNULL)   # as nohup ... < /dev/null
log = os.path.join(%(ad)r, "olproc", "out-000-00.json.log")
wpid, t0 = None, time.time()
while wpid is None and time.time() - t0 < 60:
    time.sleep(0.2)
    for d in os.listdir("/proc"):
        if d.isdigit():
            try:
                st = open("/proc/%%s/stat" %% d).read()
                cmd = open("/proc/%%s/cmdline" %% d).read()
            except OSError:
                continue
            if int(st.rsplit(")", 1)[1].split()[1]) == par.pid and "olproc" in cmd and "worker" in cmd:
                wpid = int(d)
out = {"worker": wpid}
if wpid:
    time.sleep(3)                                     # the worker waits for its start time, it does not end
    try:
        out["alive_before_kill"] = open("/proc/%%d/stat" %% wpid).read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        out["alive_before_kill"] = False
    os.kill(par.pid, signal.SIGKILL)
    par.wait()
    t1 = time.time()
    while time.time() - t1 < 30:
        pid, status = os.waitpid(wpid, os.WNOHANG)
        if pid:
            out["exit"] = os.waitstatus_to_exitcode(status)
            break
        time.sleep(0.2)
    else:
        out["exit"] = "still running 30 s after the conductor was killed"
        os.kill(wpid, signal.SIGKILL)
        os.waitpid(wpid, 0)
else:
    par.kill()
print(json.dumps(out))
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_CHILD_SUBREAPER and /proc are Linux only")
def test_worker_ends_when_its_conductor_is_sigkilled(tmp_path):
    ad = str(tmp_path / "unit")
    os.makedirs(ad)
    parent, reaper = tmp_path / "parent.py", tmp_path / "reaper.py"
    parent.write_text(PARENT % {"harness": HARNESS, "ad": ad, "margin": 120})
    reaper.write_text(REAPER % {"parent": str(parent), "ad": ad})
    p = subprocess.run([sys.executable, str(reaper)], capture_output=True, text=True, timeout=150, cwd=HARNESS)
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out["worker"], p.stderr[-2000:]
    assert out["alive_before_kill"], "the worker ended while its conductor ran: %s" % p.stderr[-2000:]
    assert out["exit"] == ORPHAN_EXIT == 75


def test_a_worker_reaped_by_its_conductor_ends_cleanly(tmp_path):
    """The guard thread does not abort the worker's normal exit."""
    ad = str(tmp_path / "unit")
    os.makedirs(ad)
    parent = tmp_path / "parent.py"
    parent.write_text(PARENT % {"harness": HARNESS, "ad": ad, "margin": 0.5})
    p = subprocess.run([sys.executable, str(parent)], capture_output=True, text=True, timeout=120, cwd=HARNESS,
                       stdin=subprocess.DEVNULL)
    assert p.returncode == 0, p.stderr[-2000:]
    log = open(os.path.join(ad, "olproc", "out-000-00.json.log")).read()
    assert "Fatal Python error" not in log and not json.load(open(os.path.join(ad, "olproc", "out-000-00.json"))).get(
        "error")


def test_resume_stops_the_killed_runs_leftovers_before_launch(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    cr = js["conductor_run"]
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "steps": []})
    n0 = len(eng.ssh_log)
    eng.remote = {"cat ~/runs/": "EXIT=137\n---\n%s\n---\n" % st}
    eng.step(j)
    assert js["phase"] == "running" and js["resumes"] == 1
    log = eng.ssh_log[n0:]
    stop = [i for i, c in enumerate(log) if "pkill -$s -f" in c]
    launch = [i for i, c in enumerate(log) if "RESUME=--resume" in c]
    assert stop and launch and stop[0] < launch[0]
    cmd = log[stop[0]]
    assert "'[/]runs/%s/|[-]-run-id %s( |$)'" % (cr, cr) in cmd and "ubuntu@$B" in cmd
    assert "B=%s" % eng.stack_env(js["run"])["clients"][1]["private_dns"] in cmd
    assert not [e for e in eng.state["events"] if e["kind"] == "leftovers"]


def test_a_leftover_that_survives_is_alerted(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "steps": []})
    eng.remote = {"cat ~/runs/": "EXIT=1\n---\n%s\n---\n" % st, "pkill -$s": "LEFT=client-b\n"}
    eng.step(j)
    ev = [e for e in eng.state["events"] if e["kind"] == "leftovers"]
    assert js["resumes"] == 1 and ev and ev[0]["level"] == "alert" and "LEFT=client-b" in ev[0]["text"]


def test_a_tune_trial_resume_stops_the_trials_leftovers_first(eng):
    eng.state["jobs"]["rehearsal"]["phase"] = "done"
    eng.state["frozen"]["sweep"] = {"os": {"conc": 96, "bulk_mb": 10}, "ch": {"conc": 12}}
    eng.state["frozen"]["sweep-pb"] = {"os": {"conc": 144, "bulk_mb": 10, "prebuilt": True}}
    t = eng.spec.job("tune")
    js = eng.state["jobs"]["tune"]
    eng.remote = {"prep.done": "PREP=ok code abc", "tune-preflight.json": "{}"}
    for _ in range(3):
        eng.step(t)
    cr = js["current_trial"]["conductor_run"]
    halted = "EXIT=137\n---\n%s\n---\n" % json.dumps({"state": "halted", "halted": {"reason": "x"}, "steps": []})
    eng.remote = {"runs/%s.done" % cr: halted, "tune-metrics-t0.json": "{}"}
    n0 = len(eng.ssh_log)
    eng.step(t)
    assert js["trial_resumes"] == 1
    log = eng.ssh_log[n0:]
    stop = [i for i, c in enumerate(log) if "[-]-run-id %s( |$)" % cr in c]
    launch = [i for i, c in enumerate(log) if "--resume" in c and "run-tune-t0.sh" in c]
    assert stop and launch and stop[0] < launch[0]

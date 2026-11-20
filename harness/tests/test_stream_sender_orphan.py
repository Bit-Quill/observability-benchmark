# SPDX-License-Identifier: Apache-2.0
"""A stream sender process ends when the process that started it is gone: a parent SIGKILLed (for example by the OOM
killer) must not leave its senders posting to the system under test. The senders are real spawned processes running
tests/stream_fakes.FakeSender (no network)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from obench import catalog
from obench.loaders import stream

TESTS = os.path.dirname(os.path.abspath(__file__))
PARENT = r'''
import json, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from obench.loaders.stream import Stream
st = Stream({"stream_class": "stream_fakes:FakeSender", "stream_procs": 2, "stream_stall_s": 60.0,
            "stream_no_verify": True, "os_attr_layout": "typed"}, "os", batch_s=0.1)
st.start("logs", 200.0, sys.argv[3])
print(json.dumps([c["proc"].pid for c in st._procs]), flush=True)
time.sleep(600)
'''


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"       # exited, not yet reaped
    except OSError:
        return True


def _until(pred, limit):
    end = time.time() + limit
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def test_senders_exit_when_their_parent_is_sigkilled(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", PARENT, os.path.join(catalog.REPO_ROOT, "harness"), TESTS,
                          str(tmp_path)], stdout=subprocess.PIPE, text=True)
    pids = []
    try:
        pids = json.loads(p.stdout.readline())
        assert len(pids) == 2
        time.sleep(2.0)                                   # the senders post while their parent lives
        assert not any(_gone(x) for x in pids)
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=10)
        assert _until(lambda: all(_gone(x) for x in pids), 5.0), "senders still running after their parent died"
    finally:
        if p.poll() is None:
            p.kill()
        for x in pids:
            if not _gone(x):
                os.kill(x, signal.SIGKILL)


def test_the_send_loop_stops_when_the_parent_is_gone():
    st = stream.Stream({}, "os")
    assert not st._orphaned()                             # an in-process stream has no parent to watch
    st._parent_pid = os.getppid()
    assert not st._orphaned()
    st._parent_pid = os.getppid() + 1_000_000             # a pid that is not this process's parent
    assert st._orphaned()

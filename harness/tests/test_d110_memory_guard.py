# SPDX-License-Identifier: Apache-2.0
"""D-110: the conductor's memory guard and the engine's OOM-aware recovery."""
import json
import os
import threading
import time
from pathlib import Path

from obench import memguard
from obench.memguard import MemGuard
from obench.rundir import RunDir, read_jsonl

from test_campaign import FakeEngine, SPEC, _to_running, eng  # noqa: F401  (fixture)

GB = 1024 * 1024        # kB


class Reader:
    def __init__(self):
        self.rss = 2 * GB

    def __call__(self):
        return self.rss, 16 * GB, 16 * GB - self.rss


def test_guard_warns_once_per_crossing():
    r = Reader()
    g = MemGuard(0.8, reader=r)
    assert g.sample() is None and g.snapshot()["rss_mb"] == 2048.0 and not g.snapshot()["over"]
    r.rss = 13 * GB                                  # 81% of 16 GB
    w = g.sample()
    assert w and w["over"] and w["rss_fraction"] >= 0.8 and w["warnings"] == 1
    assert g.sample() is None                        # still over: no second warning
    r.rss = int(12.5 * GB)                           # below the limit but above the re-arm level
    assert g.sample() is None
    r.rss = 13 * GB
    assert g.sample() is None
    r.rss = 4 * GB                                   # well below: re-armed
    assert g.sample() is None and g.snapshot()["peak_rss_mb"] == 13 * 1024.0
    r.rss = 14 * GB
    assert g.sample()["warnings"] == 2
    assert "OVER the 80% guard" in memguard.line(g.snapshot())


def test_proc_reader_reads_this_process():
    rss, total, avail = memguard.proc_reader()
    if os.path.exists("/proc/self/status"):
        assert rss and total and rss < total


def test_progress_writer_writes_memory_and_logs_a_warning(tmp_path):
    from obench.conductor import ProgressWriter
    r = Reader()

    class C:
        lock = threading.Lock()
        running = {}
        run = RunDir(str(tmp_path), "m1")
        env = {"memory_guard_fraction": 0.5}
    os.makedirs(C.run.path)
    pw = ProgressWriter(C, memguard=MemGuard(C.env["memory_guard_fraction"], reader=r))
    pw.write()
    d = json.loads(Path(C.run.p("progress.json")).read_text())
    assert d["memory"]["rss_mb"] == 2048.0 and d["memory"]["limit_fraction"] == 0.5
    assert d["counters"]["conductor_rss_mb"] == 2048.0 and d["counters"]["mem_available_mb"] == 14 * 1024.0
    r.rss = 9 * GB
    pw.write()
    pw.write()
    ev = [e for e in read_jsonl(C.run.p("events.jsonl")) if e["kind"] == "memory_warning"]
    assert len(ev) == 1 and ev[0]["rss_mb"] == 9 * 1024.0
    assert json.loads(Path(C.run.p("progress.json")).read_text())["memory"]["over"]


def test_progress_writer_uses_the_env_fraction(tmp_path):
    from obench.conductor import ProgressWriter

    class C:
        lock = threading.Lock()
        running = {}
        run = RunDir(str(tmp_path), "m2")
        env = {"memory_guard_fraction": 0.6}
    assert ProgressWriter(C).mem.fraction == 0.6


def _poll(e, j, done, st, mem, units):
    pg = json.dumps({"written_at": "2026-11-16T00:00:00Z", "unit": units[0], "units_running": units,
                     "step": "r1-TC-HOLD-01", "counters": {}, "memory": mem})
    alive = "" if done else "ALIVE\n"                # a running conductor: no done file, the wrapper alive
    e.remote = {"cat ~/runs/": "%s\n---\n%s\n---\n%s---\n%s\n" % (done, st, alive, pg)}
    e.step(j)


def test_engine_memory_alert_once_per_crossing(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "steps": []})
    units = ["r1-TC-HOLD-01-ch", "r1-TC-HOLD-01-os"]
    low = {"at": "2026-11-16T00:00:00Z", "rss_mb": 3000.0, "mem_total_mb": 15900.0, "rss_fraction": 0.19,
           "over": False}
    high = dict(low, rss_mb=13500.0, rss_fraction=0.85, over=True, limit_fraction=0.8)
    _poll(eng, j, "", st, low, units)
    assert js["memory"]["rss_mb"] == 3000.0 and js["progress"]["memory"]["rss_mb"] == 3000.0
    assert not [e for e in eng.state["events"] if e["kind"] == "memory"]
    _poll(eng, j, "", st, high, units)
    _poll(eng, j, "", st, high, units)
    alerts = [e for e in eng.state["events"] if e["kind"] == "memory"]
    assert len(alerts) == 1 and alerts[0]["level"] == "alert" and "OVER" in alerts[0]["text"]
    _poll(eng, j, "", st, low, units)
    _poll(eng, j, "", st, high, units)
    assert len([e for e in eng.state["events"] if e["kind"] == "memory"]) == 2
    assert js["phase"] == "running"


def test_run_status_shows_the_memory_reading():
    from test_run_status import RS, _status
    doc = _status()
    doc["jobs"][0]["memory"] = {"at": "2026-11-16T00:00:00Z", "rss_mb": 4096.0, "mem_total_mb": 16384.0,
                                "mem_available_mb": 10240.0, "rss_fraction": 0.25, "peak_rss_mb": 5120.0,
                                "over": False}
    lines, state = RS.campaign_lines(doc, time.time())
    assert state == "running" and any("memory conductor 4.0 GB of 16.0 GB (25%)" in x for x in lines)
    doc["jobs"][0]["memory"].update(over=True, rss_fraction=0.85, limit_fraction=0.8)
    lines, state = RS.campaign_lines(doc, time.time())
    assert state == "attention" and "OVER the 80% guard" in "\n".join(lines)

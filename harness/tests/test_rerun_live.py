# SPDX-License-Identifier: Apache-2.0
"""While a job reruns units (engine phase `rerunning`), Mission Control shows the rerun units as running with
their own live counters, and the job's progress is the rerun unit's, not the last conductor attempt's."""
import json
import os
import subprocess
import sys

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.campaign import rerun as rr
from obench.campaign import status as cstatus
from obench.mc.publish import rerun_overlay
from obench.select import Selection

from test_campaign import _to_running, eng  # noqa: F401  (fixture)
from test_campaign_rerun import IDLE, UNITS, _halt, _probe, _signal

SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


def _ust():
    return {"r2-TC-CON-05-os": {"status": "failed", "since": "2026-11-16T00:53:51Z", "started_at": "2026-11-16T00:40:00Z",
                                "ended_at": "2026-11-16T00:53:51Z", "reason": "NeedInput"},
            "r1-TC-HOLD-01-os": {"status": "invalid", "since": "2026-11-15T21:09:00Z",
                                 "ended_at": "2026-11-15T21:09:00Z"},
            "r1-TC-PEAK-01-os": {"status": "done", "since": "2026-11-15T22:00:00Z"}}


def _jst(phase="rerunning"):
    return {"phase": phase, "conductor_run": "x-r2-tp",
            "rerun": {"n": 4, "units": [
                {"unit": "r2-TC-CON-05-os", "state": "running", "started_at": "2026-11-16T01:07:00Z", "attempt": "a4"},
                {"unit": "r1-TC-HOLD-01-os", "state": "done", "started_at": "2026-11-16T01:07:00Z",
                 "ended_at": "2026-11-16T01:30:00Z", "attempt": "a4"},
                {"unit": "r1-TC-PEAK-01-os", "state": "invalid", "started_at": "2026-11-16T01:07:00Z",
                 "ended_at": "2026-11-16T01:40:00Z", "attempt": "a3", "gates_failed": ["G-07"]}]}}


def test_publisher_overlays_the_rerun_units():
    ust = rerun_overlay(_ust(), _jst(), "x-r2-tp")
    a = ust["r2-TC-CON-05-os"]
    assert a["status"] == "running" and a["started_at"] == "2026-11-16T01:07:00Z" and a["attempt"] == "a4"
    assert a["was"] == "failed" and a["rerun"] == 4
    assert ust["r1-TC-HOLD-01-os"]["status"] == "done" and ust["r1-TC-HOLD-01-os"]["ended_at"] == "2026-11-16T01:30:00Z"
    p = ust["r1-TC-PEAK-01-os"]
    assert p["status"] == "invalid" and p["gates_failed"] == ["G-07"] and "G-07" in p["reason"]
    # not rerunning, another conductor run, or an archive record newer than the rerun start: unchanged
    assert rerun_overlay(_ust(), _jst("running"), "x-r2-tp") == _ust()
    assert rerun_overlay(_ust(), _jst(), "x-r2") == _ust()
    newer = _ust()
    newer["r2-TC-CON-05-os"].update(since="2026-11-16T01:20:00Z", ended_at="2026-11-16T01:20:00Z")
    assert rerun_overlay(newer, _jst(), "x-r2-tp")["r2-TC-CON-05-os"]["status"] == "failed"


def test_engine_publishes_the_rerun_units_live_progress(eng, monkeypatch):
    j = _to_running(eng, "t0-r1")
    js = _halt(eng, j)
    js["progress"] = {"unit": "r1-TC-OLD-01-os", "counters": {"requests_done": 999}}      # the last conductor's
    _signal(eng, "t0-r1", UNITS)
    live = {"written_at": "2026-01-01T00:02:00Z", "requests_done": 120, "requests_planned": 400, "errors": 1,
            "p99_ms_60s": 85.0, "conductor_rss_mb": None}
    running = {"done": None, "units": {u: {"attempt": 2, "status": "running", "started": "2026-01-01T00:01:00Z",
                                           "live": live if u == UNITS[1] else None} for u in UNITS}}
    passed = {"done": "%s rc=0\n%s rc=0\nEND\n" % tuple(UNITS),
              "units": {u: {"attempt": 2, "status": "done", "started": "2026-01-01T00:01:00Z",
                            "ended": "2026-01-01T00:20:00Z"} for u in UNITS}}
    monkeypatch.setattr(rr, "_probe", _probe([IDLE, running, passed]))
    eng.step(j)
    assert js["phase"] == "rerunning"
    eng.step(j)
    pg = js["progress"]
    assert pg["unit"] == UNITS[1] and pg["units_running"] == UNITS and pg["state"] == "rerunning"
    assert pg["counters"]["requests_done"] == 120 and pg["counters"]["p99_ms_60s"] == 85.0
    assert pg["written_at"] == "2026-01-01T00:02:00Z" and pg["counters_source"].startswith("rerun 1")
    row = [x for x in cstatus.build(eng)["jobs"] if x["id"] == "t0-r1"][0]
    assert row["phase"] == "rerunning" and row["progress"]["unit"] == UNITS[1]
    eng.step(j)
    assert js["phase"] == "running" and js["progress"] is None


def test_probe_reads_the_rerun_attempts_live_file(tmp_path):
    u = "r1-TC-SER-01-os"
    d = tmp_path / "runs" / "x-r1" / u
    (d / "a2").mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": "failed"},
                                                              {"attempt": 2, "status": "running"}]}))
    (d / "a2" / "live.json").write_text(json.dumps({"requests_done": 7, "written_at": "t"}))
    r = subprocess.run([sys.executable, "-c", rr.PROBE, "x-r1", u, "1"], capture_output=True, text=True,
                       env=dict(os.environ, HOME=str(tmp_path)), timeout=60)
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["units"][u]["status"] == "running" and out["units"][u]["live"]["requests_done"] == 7


def test_a_rerun_unit_writes_its_live_file_and_a_run_does_not(tmp_path, monkeypatch):
    used = []

    class Rec:
        def __init__(self, live, path, every_s=10.0):
            used.append(path)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(conductor, "LiveWriter", Rec)
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True), runs,
                  run_id="lr", report=False)
    assert used == []                       # the run's progress writer reads the unit's counters itself
    conductor.rerun(runs, "lr", "r1-TC-SER-01-os", env=fake.fake_env())
    assert len(used) == 1 and used[0].endswith(os.path.join("r1-TC-SER-01-os", "a2", "live.json"))

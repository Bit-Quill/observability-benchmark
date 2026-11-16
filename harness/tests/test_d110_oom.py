# SPDX-License-Identifier: Apache-2.0
"""D-110: the engine's OOM-aware recovery. A conductor killed with EXIT=137 is recorded (time, units, last memory
reading) and alerted; a second kill of the same unit halts the job with reason "out of memory" instead of resuming."""
import json

from test_campaign import _to_running, eng  # noqa: F401  (fixture)
from test_d110_memory_guard import _poll


def test_engine_oom_halts_on_the_second_kill_of_a_unit(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "steps": []})
    units = ["r1-TC-HOLD-01-ch", "r1-TC-HOLD-01-os"]
    high = {"at": "2026-11-16T00:00:00Z", "rss_mb": 13500.0, "mem_total_mb": 15900.0, "rss_fraction": 0.85,
            "over": True, "limit_fraction": 0.8}
    _poll(eng, j, "", st, high, units)               # running: the last reading is kept
    # first kill: recorded, alerted, resumed once as before
    _poll(eng, j, "EXIT=137", st, high, units)
    assert js["phase"] == "running" and js["resumes"] == 1
    assert js["ooms"][0]["units"] == units and js["ooms"][0]["rss_mb"] == 13500.0
    assert js["ooms"][0]["sample_at"] == "2026-11-16T00:00:00Z" and js["ooms"][0]["at"]
    oom = [e for e in eng.state["events"] if e["kind"] == "oom"]
    assert oom[0]["level"] == "alert" and "EXIT=137" in oom[0]["text"] and "13500.0 MB" in oom[0]["text"]
    # second kill of the same unit: halts at once with reason "out of memory"
    js["resumes"] = 0                                # even with a resume left
    n0 = sum("RESUME=--resume" in c for c in eng.ssh_log)
    _poll(eng, j, "EXIT=137", st, high, units[:1])
    assert js["phase"] == "halted" and js["history"][-1]["note"].startswith("out of memory")
    assert sum("RESUME=--resume" in c for c in eng.ssh_log) == n0 and len(js["ooms"]) == 2
    assert [e for e in eng.state["events"] if e["kind"] == "halted"][-1]["level"] == "alert"


def test_engine_oom_of_another_unit_resumes(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    eng.bind["auto_resumes"] = 2
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-CON-05", "steps": []})
    _poll(eng, j, "EXIT=137", st, {"rss_mb": 100.0}, ["r1-TC-CON-05-os"])
    _poll(eng, j, "EXIT=137", st, {"rss_mb": 100.0}, ["r1-TC-HOLD-01-os"])
    assert js["phase"] == "running" and js["resumes"] == 2 and len(js["ooms"]) == 2
    # a plain non-zero exit is not an OOM: the usual second-halt rule applies
    _poll(eng, j, "EXIT=1", st, {"rss_mb": 100.0}, ["r1-TC-HOLD-01-os"])
    assert len(js["ooms"]) == 2 and js["phase"] == "halted"
    assert js["history"][-1]["note"].startswith("second halt")

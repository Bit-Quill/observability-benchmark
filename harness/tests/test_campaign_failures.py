# SPDX-License-Identifier: Apache-2.0
"""The campaign status lists the failed units of every conductor run of a job (main plan and post-plan),
including a unit that failed while its step still runs, and the automatic resumes and OOM kills."""
import json
import time

from obench.campaign import status as cstatus

from test_campaign import _to_running, eng  # noqa: F401  (fixture)
from test_run_status import RS, _status


def _ev(unit, status, ts, gates=()):
    return json.dumps({"kind": "unit_end", "unit": unit, "status": status, "gates_failed": list(gates), "ts": ts},
                      sort_keys=True)


def test_engine_reads_unit_ends_of_the_running_step(eng):
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    # the hold step runs: its ch unit failed, its os unit still runs, so state.json has no units_result for it
    st = json.dumps({"state": "measuring", "halted": None, "current": "r1-TC-HOLD-01", "failed_units": 0,
                     "steps": [{"key": "r1-TC-HOLD-01", "round": 1, "status": "running",
                                "units": ["r1-TC-HOLD-01-ch", "r1-TC-HOLD-01-os"]}]})
    ev = "\n".join([_ev("r1-TC-CON-01-ch", "done", "2026-11-15T14:00:00Z"),
                    _ev("r1-TC-HOLD-01-ch", "failed", "2026-11-15T16:14:00Z", ["D-77"])])
    eng.remote = {"cat ~/runs/": "\n---\n%s\n---\nALIVE\n---\n{}\n---\n%s\n" % (st, ev)}
    eng.step(j)
    assert js["phase"] == "running"
    cr = js["conductor_run"]
    assert js["unit_ends"][cr]["r1-TC-HOLD-01-ch"]["status"] == "failed"
    assert js["conductor"]["failed_units"] == []                     # what the status showed before
    f = cstatus.job_failures(js)
    assert f["failed_units"] == ["r1-TC-HOLD-01-ch"] and f["failed_units_current"] == []
    assert f["run_failures"][0]["gates_failed"] == ["D-77"] and f["run_failures"][0]["at"] == "2026-11-15T16:14:00Z"
    # an older event read later does not replace a newer one
    eng.record_unit_ends(js, cr, _ev("r1-TC-HOLD-01-ch", "done", "2026-11-15T10:00:00Z"))
    assert js["unit_ends"][cr]["r1-TC-HOLD-01-ch"]["status"] == "failed"
    out = cstatus.build(eng)
    row = [x for x in out["jobs"] if x["id"] == "t0-r1"][0]
    assert row["failed_units"] == ["r1-TC-HOLD-01-ch"] and row["run_failures"]


def test_job_failures_cover_main_post_resumes_and_ooms():
    js = {"conductor_run": "x-r1-tp", "post": {"run": "x-r1-tp"}, "main_conductor_run": "x-r1",
          "main_conductor": {"failed_units": ["r1-TC-CON-01-ch"]},
          "conductor": {"failed_units": []},
          "post_history": [{"run": "x-r1-tp0"}],
          "unit_ends": {"x-r1-tp": {"r1-TC-HOLD-01-os": {"status": "invalid", "gates_failed": ["G-07"], "ts": "t2"},
                                    "r1-TC-HOLD-01-ch": {"status": "done", "ts": "t3"}},
                        "x-r1-tp0": {"r1-TC-PEAK-01-os": {"status": "failed", "ts": "t0"}},
                        "x-r1": {"r1-TC-CON-01-ch": {"status": "done", "ts": "t9"}}},   # rerun passed later
          "auto_resumes": [{"conductor_run": "x-r1-tp", "at": "t1", "reason": "conductor ended: EXIT=137"}],
          "ooms": [{"conductor_run": "x-r1-tp", "at": "t1", "units": ["r1-TC-HOLD-01-os"], "rss_mb": 15000.0}]}
    f = cstatus.job_failures(js)
    assert f["failed_units"] == ["r1-TC-HOLD-01-os"]                 # the rerun of the main unit passed
    roles = {(x["conductor_run"], x["role"], x["unit"]) for x in f["run_failures"]}
    assert roles == {("x-r1-tp0", "post (superseded)", "r1-TC-PEAK-01-os"), ("x-r1-tp", "post", "r1-TC-HOLD-01-os")}
    js["unit_ends"].pop("x-r1")                                      # no events for the main run: its summary counts
    assert "r1-TC-CON-01-ch" in cstatus.job_failures(js)["failed_units"]
    assert f["auto_resumes"][0]["at"] == "t1" and f["ooms"][0]["rss_mb"] == 15000.0


def test_run_status_shows_post_plan_failures_resumes_and_ooms():
    doc = _status()
    j = doc["jobs"][0]
    j.update(failed_units=["r1-TC-HOLD-01-ch"], run_failures=[
        {"conductor_run": "x-r1-tp", "role": "post", "unit": "r1-TC-HOLD-01-ch", "status": "failed",
         "gates_failed": ["D-77"], "at": "2026-11-15T16:14:00Z"}],
        auto_resumes=[{"conductor_run": "x-r1-tp", "at": "2026-11-15T17:42:00Z", "reason": "EXIT=137"}],
        ooms=[{"conductor_run": "x-r1-tp", "at": "2026-11-15T17:42:00Z", "units": ["r1-TC-HOLD-01-os"],
               "rss_mb": 15500.0, "mem_total_mb": 15600.0, "sample_at": "2026-11-15T17:41:00Z"}])
    lines, state = RS.campaign_lines(doc, time.time())
    text = "\n".join(lines)
    assert state == "attention" and "failed r1-TC-HOLD-01-ch" in text
    assert "run x-r1-tp (post) unit r1-TC-HOLD-01-ch failed gates D-77" in text
    assert "auto_resume 2026-11-15T17:42:00Z x-r1-tp" in text and "oom 2026-11-15T17:42:00Z x-r1-tp" in text
    assert "killed out of memory 1 time(s)" in text

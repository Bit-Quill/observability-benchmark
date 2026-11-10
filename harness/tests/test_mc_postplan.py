# SPDX-License-Identifier: Apache-2.0
"""Replay of a round in its post-plan: the main plan's run (its rerun units failed and invalid), a superseded earlier
post-plan and a running post-plan whose conductor has not archived a state file yet. The post-plan column shows its
current step running and the later steps pending; the main plan's rerun units are superseded with the decision label,
never current failures; a hold or peak with no knee shows the conductor's own reason. Synthetic values only."""
import json
import time

import yaml

from obench.mc import publish as P

NOW = time.time()


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


MAIN, OLD, TP2 = "sx-r2-a4", "sx-r2-a4-tp", "sx-r2-a4-tp2"
TESTS = ["TC-CON-04", "TC-HOLD-01", "TC-PEAK-01"]


def units(t):
    return ["r2-%s-os" % t, "r2-%s-ch" % t]


def main_state():
    steps = [{"key": "r2-TC-SER-01", "test": "TC-SER-01", "round": 2, "type": "serial", "status": "done",
              "started": "2026-01-01T01:00:00Z", "ended": "2026-01-01T01:10:00Z", "units": units("TC-SER-01"),
              "units_result": [{"unit": u, "status": "done", "error": None} for u in units("TC-SER-01")]}]
    errs = {"TC-CON-04": "TimeoutExpired: Command 'x' timed out after 10.0 seconds",
            "TC-HOLD-01": "D-77 not saturated: hold TC-CON-04: no knee to hold (no TC-CON-04 result on ch)",
            "TC-PEAK-01": "D-77 not saturated: peak TC-CON-04: no TC-CON-04 result with a capacity estimate on ch"}
    for i, (t, typ) in enumerate(zip(TESTS, ("sweep", "hold", "peak"))):
        steps.append({"key": "r2-" + t, "test": t, "round": 2, "type": typ, "status": "invalid",
                      "started": "2026-01-01T0%d:00:00Z" % (2 + i), "ended": "2026-01-01T0%d:30:00Z" % (2 + i),
                      "units": units(t),
                      "units_result": [{"unit": "r2-%s-os" % t, "status": "done", "error": None},
                                       {"unit": "r2-%s-ch" % t, "status": "failed", "error": errs[t]}]})
    ev = []
    for s in steps:
        for u in s["units"]:
            ev.append({"kind": "unit_start", "unit": u, "ts": s["started"]})
            ev.append({"kind": "unit_end", "unit": u, "ts": s["ended"], "gates_failed": [],
                       "status": "failed" if u.endswith("-ch") and s["test"] in TESTS else "done"})
    return {"state": "reported", "steps": steps}, ev


def setup(tmp_path):
    global NOW
    NOW = time.time()      # the publisher reads the live clock: a module-level NOW ages with the suite's run time
    src = tmp_path / "src"
    (src / "plans").mkdir(parents=True)
    (src / "plans" / "q-d80.yaml").write_text("# post-plan (D-80)\nname: q-d80\nkeep_tests: %s\n" % json.dumps(TESTS))
    h = tmp_path / "home"
    for d in ("state", "www", "stacks/sx"):
        (h / d).mkdir(parents=True)
    job = {"kind": "round", "phase": "running", "run": "sx", "stack": "X", "account": "a", "attempt": 4,
           "conductor_run": TP2, "main_conductor_run": MAIN, "run_started": iso(NOW - 7200),
           "post": {"after": MAIN, "plan": "plans/q-d80.yaml", "run": TP2, "started": iso(NOW - 600)},
           "post_history": [{"after": MAIN, "plan": "plans/q-d79.yaml", "run": OLD, "state": "halted",
                             "superseded": "D-80", "started": iso(NOW - 3600), "ended": iso(NOW - 660)}],
           "conductor": {"current": "r2-TC-CON-04", "rounds": {"2": [0, 6]}, "state": "measuring", "steps": 3,
                         "steps_done": 0, "units": 6, "units_done": 0, "first_start": iso(NOW - 590)}}
    st = {"campaign": "c1", "jobs": {"t0-r2": job}, "events": [], "stacks": {}, "signals": {}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = {"campaign": "c1", "checked": iso(NOW - 20), "jobs": [{"id": "t0-r2", "phase": "running",
                                                                    "observed_at": iso(NOW - 20)}], "stacks": []}
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    (h / "stacks" / "sx" / "env.json").write_text(json.dumps({"run_id": "sx", "bucket": "b", "data_bucket": "b"}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "src": str(src), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    ms, mev = main_state()
    runs = {cr: dict(extra, job="t0-r2", label=label) for cr, label, extra in P.Publisher.job_cruns("t0-r2", job, {})}
    pub.results["sx"] = {"at": NOW, "units": {}, "etags": {}, "states": {MAIN: ms}, "events": {MAIN: mev},
                         "crun": {"t0-r2": [MAIN, TP2]}, "runs": runs}
    return pub, st, status


def test_postplan_running_and_main_superseded(tmp_path):
    pub, st, status = setup(tmp_path)
    r = pub.results_doc(st, status)["stacks"]["sx"]["runs"]
    tp2, main = r[TP2], r[MAIN]
    # the running post-plan: steps from its plan, CON-04 running from the engine's live state, HOLD and PEAK pending
    assert [x["key"] for x in tp2["steps"]] == ["r2-TC-CON-04", "r2-TC-HOLD-01", "r2-TC-PEAK-01"]
    assert tp2["steps_source"].startswith("plan") and tp2["short"] == "D-80"
    us = tp2["unit_status"]
    assert us["r2-TC-CON-04-os"]["status"] == us["r2-TC-CON-04-ch"]["status"] == "running"
    assert us["r2-TC-CON-04-ch"]["started_at"] == st["jobs"]["t0-r2"]["conductor"]["first_start"]
    for t in ("TC-HOLD-01", "TC-PEAK-01"):
        assert all(us[u]["status"] == "pending" for u in units(t))
    # the main plan: rerun units superseded with the decision, the other tests keep their status
    mu = main["unit_status"]
    assert main["short"] == "main"
    assert mu["r2-TC-SER-01-os"]["status"] == "done"
    for t in TESTS:
        for u in units(t):
            assert mu[u]["status"] == "superseded" and mu[u]["superseded_by"]["decision"] == "D-80"
            assert mu[u]["superseded_by"]["conductor_run"] == TP2
        assert mu["r2-%s-ch" % t]["was"] == "failed" and mu["r2-%s-os" % t]["was"] == "done"
    assert OLD in mu["r2-TC-CON-04-ch"]["superseded_by"]["earlier"][0]
    # the hold with no knee shows the conductor's own reason, never "no error text"
    assert "no knee to hold" in mu["r2-TC-HOLD-01-ch"]["reason"]
    assert "D-77" in mu["r2-TC-PEAK-01-ch"]["reason"]
    assert "no error text" not in json.dumps(mu)
    # no current failure is counted for the superseded units
    camp = {"jobs": [{"id": "t0-r2"}]}
    assert pub.failed_current(camp, {"stacks": {"sx": {"runs": r}}}) == 0


def test_decision_of_plan_names():
    assert P.decision_of("plans/m-core-q-d80.yaml") == "D-80"
    assert P.decision_of("plans/m-core-q-d79.yaml") == "D-79"
    assert P.decision_of("plans/m-core-q.yaml") is None

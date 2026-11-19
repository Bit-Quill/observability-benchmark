# SPDX-License-Identifier: Apache-2.0
"""D-112: a conductor killed in the middle of a step leaves the step record `running` and the unit it was running with
an attempt that never ended. `obench rerun` of that unit, then `--resume`, must not run the step's units again whose
latest attempt already ended done: the step is closed with those results and the next step runs. A step with some
units done runs only the others. Fake engines; nothing leaves the test's folder."""
import os

from obench import catalog, cli, conductor
from obench.backends import fake
from obench.rundir import RunDir, write_json
from obench.select import Selection

SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")
SEL = dict(only="TC-SER-01,TC-SER-02", query="Q7", reuse_load=True)
OS, CH, CS = "r1-TC-SER-02-os", "r1-TC-SER-02-ch", "r1-TC-SER-02-cs"    # the plan runs TC-SER-02 first
NEXT = ("r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-SER-01-cs")


def _run(runs, run_id, resume=False):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    return conductor.run(plan, cat, fake.fake_env(), Selection.from_args(**SEL), runs, run_id=run_id,
                         report=False, resume=resume)


def _killed_in_first_step(rd):
    """The state a conductor SIGKILLed inside the first step leaves: that step `running` with no units_result, the
    next step pending, and the unit it was running with an attempt that never ended (no unit_end event)."""
    st = rd.state()
    first, nxt = _rec(st, OS), _rec(st, NEXT[0])
    assert set(first["units"]) == {OS, CH, CS} and set(nxt["units"]) == set(NEXT)
    assert st["steps"].index(first) < st["steps"].index(nxt)
    for rec, status in ((first, "running"), (nxt, "pending")):
        rec["status"] = status
        for k in ("units_result", "ended", "reruns"):
            rec.pop(k, None)
    st.update(state="measuring", current=first["key"])
    write_json(rd.p("state.json"), st)
    for u in NEXT:              # the next step never started: no attempts of its units
        write_json(rd.p(u, "manifest.json"), {"unit": u, "attempts": []})
    ad = rd.new_attempt(OS, {"test": "TC-SER-02", "round": 1, "system": "os"})
    rd.event("unit_start", unit=OS, attempt_dir=ad)
    return first["key"]


def _rec(st, unit):
    return next(r for r in st["steps"] if unit in r["units"])


def _n(rd, unit):
    return len(rd.attempts(unit))


def test_resume_closes_a_killed_step_whose_units_all_ended_done(tmp_path):
    runs = str(tmp_path)
    _run(runs, "k1")
    rd = RunDir(runs, "k1")
    key = _killed_in_first_step(rd)
    assert conductor.rerun(runs, "k1", OS, env=fake.fake_env(), reason="conductor killed")["status"] == "done"
    assert (_n(rd, OS), _n(rd, CH)) == (3, 1)          # a1 done, a2 never ended, a3 the passing rerun
    # the state a rerun of earlier code left: the interrupted step still `running` without its results
    st = rd.state()
    _rec(st, OS).update(status="running")
    _rec(st, OS).pop("units_result", None)
    write_json(rd.p("state.json"), st)

    res = _run(runs, "k1", resume=True)
    assert res["state"] == "reported"
    assert (_n(rd, OS), _n(rd, CH)) == (3, 1)          # no new attempt of the closed step
    st = rd.state()
    rec = _rec(st, OS)
    assert rec["key"] == key and rec["status"] == "done"
    assert {r["unit"]: (r["status"], r["attempt"]) for r in rec["units_result"]} == {OS: ("done", 3), CH: ("done", 1),
                                                                                   CS: ("done", 1)}
    assert [_n(rd, u) for u in NEXT] == [1, 1, 1] and _rec(st, NEXT[0])["status"] == "done"   # the next step ran
    evs = [e for e in _events(rd) if e.get("kind") == "step_closed"]
    assert evs and evs[-1]["step"] == key


def test_a_passing_rerun_of_the_open_unit_closes_the_interrupted_step(tmp_path):
    runs = str(tmp_path)
    _run(runs, "k2")
    rd = RunDir(runs, "k2")
    _killed_in_first_step(rd)
    conductor.rerun(runs, "k2", OS, env=fake.fake_env(), reason="conductor killed")
    rec = _rec(rd.state(), OS)
    assert rec["status"] == "done" and [r["unit"] for r in rec["units_result"]] == rec["units"]
    _run(runs, "k2", resume=True)
    assert (_n(rd, OS), _n(rd, CH), _n(rd, CS)) == (3, 1, 1) and [_n(rd, u) for u in NEXT] == [1, 1, 1]


def test_resume_reruns_only_the_units_not_done(tmp_path):
    runs = str(tmp_path)
    _run(runs, "k3")
    rd = RunDir(runs, "k3")
    _killed_in_first_step(rd)
    res = _run(runs, "k3", resume=True)               # no rerun: the killed unit is still open
    assert res["state"] == "reported"
    assert (_n(rd, OS), _n(rd, CH)) == (3, 1)          # the killed unit ran again (a3); the done unit did not
    rec = _rec(rd.state(), OS)
    assert rec["status"] == "done" and rec["resumed_from_attempts"] == [CH, CS]
    assert {r["unit"]: r["status"] for r in rec["units_result"]} == {OS: "done", CH: "done", CS: "done"}


def test_an_attempt_without_its_unit_end_event_is_not_finished(tmp_path):
    runs = str(tmp_path)
    _run(runs, "k4")
    rd = RunDir(runs, "k4")
    assert set(conductor.finished_units(rd, [OS, CH])) == {OS, CH}
    # killed between the attempt record and the unit_end event: the unit's new attempt is not counted as ended
    ad = rd.new_attempt(CH, {"test": "TC-SER-02"})
    rd.event("unit_start", unit=CH, attempt_dir=ad)
    write_json(os.path.join(ad, "result.json"), {})
    rd.finish_attempt(CH, "done")
    assert set(conductor.finished_units(rd, [OS, CH])) == {OS}
    with open(rd.p("events.jsonl"), "a") as f:          # a torn last line is skipped
        f.write('{"kind": "unit_end", "unit"')
    assert set(conductor.finished_units(rd, [OS, CH])) == {OS}


def _events(rd):
    from obench.rundir import read_jsonl
    return read_jsonl(rd.p("events.jsonl"))


def test_a_kept_load_unit_whose_settle_watch_died_records_why(tmp_path):
    """TC-ING-01: the resume keeps a unit whose settle watch died with the conductor and records why its time to
    settled is missing."""
    from obench.report.campaign_tests import _timing
    from obench.rundir import read_json
    runs = str(tmp_path)
    _run(runs, "k5")
    rd = RunDir(runs, "k5")
    _killed_in_first_step(rd)
    rp = rd.p(CH, "a1", "result.json")
    res = dict(read_json(rp), settle_watch="started",
               targets={"logs": {"rows": 10, "last_ack_wall": 1.0}, "traces": {"rows": 5, "last_ack_wall": 1.0}})
    write_json(rp, res)
    _run(runs, "k5", resume=True)
    assert _rec(rd.state(), OS)["resumed_from_attempts"] == [CH, CS]
    got = read_json(rp)
    assert got["settle_watch"] == "lost"
    for t in ("logs", "traces"):
        assert got["targets"][t]["time_to_settled_s"] is None and got["targets"][t]["settled_note"] == \
            conductor.LOST_SETTLE
        assert _timing(got["targets"][t], "time_to_settled_s", "settled_note") == \
            "not measured: the conductor was killed before the settle watch ended"


def test_a_rerun_that_closes_the_step_records_the_lost_settle_watch(tmp_path):
    """The rerun path of D-112: a step closed by `obench rerun` never reaches the resume's check."""
    from obench.rundir import read_json
    runs = str(tmp_path)
    _run(runs, "k7")
    rd = RunDir(runs, "k7")
    _killed_in_first_step(rd)
    rp = rd.p(CH, "a1", "result.json")
    write_json(rp, dict(read_json(rp), settle_watch="started", targets={"logs": {"rows": 10, "last_ack_wall": 1.0}}))
    conductor.rerun(runs, "k7", OS, env=fake.fake_env(), reason="conductor killed")
    assert _rec(rd.state(), OS)["status"] == "done"
    got = read_json(rp)
    assert got["settle_watch"] == "lost" and got["targets"]["logs"]["settled_note"] == conductor.LOST_SETTLE


def test_a_settle_watch_that_ended_is_left_alone(tmp_path):
    rd = RunDir(str(tmp_path), "k6")
    os.makedirs(rd.path)
    for u, watch, settle in (("u-ended", "ended", True), ("u-wrote", "started", True), ("u-none", None, False)):
        ad = rd.new_attempt(u, {"test": "TC-ING-01"})
        res = {"targets": {"logs": {"time_to_settled_s": 12.5} if settle else {"rows": 1}}}
        if watch:
            res["settle_watch"] = watch
        write_json(os.path.join(ad, "result.json"), res)
        if settle:
            write_json(os.path.join(ad, "settle.json"), {"targets": {}})
    assert conductor.note_lost_settle(rd, ["u-ended", "u-wrote", "u-none", "u-missing"]) == []


def test_the_settle_watch_marks_its_start_and_its_end(tmp_path, monkeypatch):
    import threading
    from obench.drivers import ingest
    from obench.rundir import read_json
    go = threading.Event()

    def watch(reader, targets, t_ack, max_s):
        go.wait(10)
        return {t: {"settled": True, "time_to_settled_s": 3.0} for t in targets}
    monkeypatch.setattr(ingest, "watch_settled", watch)
    monkeypatch.setattr(ingest, "settle_reader", lambda env, system: None)
    ad = str(tmp_path)
    result = {"targets": {"logs": {"rows": 1, "last_ack_wall": 1.0}}}
    write_json(os.path.join(ad, "result.json"), result)
    th = ingest.start_settle_watch({"kind": "aws"}, "os", ad, result)
    assert read_json(os.path.join(ad, "result.json"))["settle_watch"] == "started"     # what a killed run leaves
    go.set()
    th.join(10)
    got = read_json(os.path.join(ad, "result.json"))
    assert got["settle_watch"] == "ended" and got["targets"]["logs"]["time_to_settled_s"] == 3.0

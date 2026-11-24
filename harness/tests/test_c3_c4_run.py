# SPDX-License-Identifier: Apache-2.0
"""C3/C4: conductor, executors, live page, watcher and report, end to end on the fake backend."""
import json
import os

import pytest

from obench import catalog, cli, clock, conductor, watch
from obench.backends import fake
from obench.drivers.common import Item, UnitCtx, run_open_loop, step_stats
from obench.rundir import Requests, RunDir, read_json, write_json
from obench.select import Selection

PLANS = os.path.join(catalog.REPO_ROOT, "plans")
SMOKE = os.path.join(PLANS, "smoke-S.yaml")


@pytest.fixture(scope="module")
def smoke_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "500"
    runs = str(tmp_path_factory.mktemp("runs"))
    rc = cli.main(["run", "--plan", SMOKE, "--env", "fake", "--runs", runs, "--run-id", "smoke1"])
    return runs, rc


def test_smoke_runs_every_test_case(smoke_run):
    runs, rc = smoke_run
    rd = RunDir(runs, "smoke1")
    st = rd.state()
    assert rc == 0 and st["state"] == "reported", st.get("halted")
    tests = {s["test"] for s in st["steps"]}
    plan_text = open(os.path.join(catalog.REPO_ROOT, "docs", "test-plan.md")).read().split("## 7. Test cases")[1]
    import re
    ids = set(re.findall(r"^\| (TC-[A-Z]+-\d+) \|", plan_text.split("\n## ")[0], re.M)) - {
        "TC-SCL-02", "TC-CON-05", "TC-HOLD-01", "TC-PEAK-01", "TC-VAL-02",   # D-71 and D-81 post-plans: own tests
        "TC-ING-02",                                                      # D-119: optional post-plan
        "TC-CAL-02", "TC-SER-06",                                         # D-181, D-185: P0 plans only
        "TC-CS-01", "TC-CS-02", "TC-CS-03", "TC-CS-04"}    # D-124: the addendum (plans/clickstack-*.yaml, test_d124)
    assert ids <= tests
    bad = [(s["key"], s["status"], s.get("units_result")) for s in st["steps"] if s["status"] != "done"]
    assert not bad, bad
    for u in rd.units():
        ad = rd.attempt_dir(u)
        for f in ("manifest.json", "result.json", "gates.json", "requests.parquet"):
            assert os.path.exists(os.path.join(ad, f)), (u, f)
    assert os.path.exists(rd.p("versions.lock.json")) and os.path.exists(rd.p("events.jsonl"))


def test_smoke_unit_contents(smoke_run):
    runs, _ = smoke_run
    rd = RunDir(runs, "smoke1")
    val = read_json(os.path.join(rd.attempt_dir("r1-TC-VAL-01-both"), "validation.json"))
    outs = {p["outcome"] for p in val["summary"].values()}
    assert len(val["summary"]) == 45 and outs <= {"match", "approx"}, [
        (q, p["outcome"], p["reasons"]) for q, p in val["summary"].items() if p["outcome"] not in ("match", "approx")]
    assert all(p["scored"] for p in val["summary"].values())      # incl. Q6, whose head returns max_rows (G-13 exception)
    ser = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-01-os"), "result.json"))
    assert len(ser["queries"]) == 45 and all(len(v["hot"]) >= 3 for v in ser["queries"].values())   # D-292
    sw = read_json(os.path.join(rd.attempt_dir("r1-TC-CON-01-cs"), "result.json"))
    sr = sw["search"]                   # D-79: the planned climb, then bisection between the last good and first bad step
    nb = sum(1 for x in sw["steps"] if x.get("search") == "bracket")     # D-95 bracket steps
    assert sw["reading"]["max_rate_at_slo"] > 0 and len(sw["steps"]) == len(sr["climb"]) + len(sr["down"]) + len(
        sr["bisect"]) + len(sw["ramp"]["extra_steps"]) + nb and set(sr["climb"]) <= {"25%", "70%", "100%", "150%"}
    assert set(sw["brackets"]["targets"]) == {"5000", "10000"} and sw["bracket_targets_ms"] == [5000.0, 10000.0]
    assert all(x.get("inflight_cap_required") is not None for x in sw["steps"])     # D-96 cap record
    assert all("drain_s" in x for x in sw["steps"])                                  # D-97 drain record
    ing = read_json(os.path.join(rd.attempt_dir("r1-TC-ING-01-os"), "load-check.json"))
    assert set(ing["targets"]) == {"logs", "spans"} and all(c["equal"] for c in ing["targets"].values())
    frs = read_json(os.path.join(rd.attempt_dir("r1-TC-FRS-01-os"), "result.json"))
    assert frs["visible"] == frs["markers"] > 0 and frs["lag_s"]["p50"] >= 10      # fake OS refresh 10-15 s
    for s_ in ("cs",):                      # D-143, D-158: markers by trace id on the ClickStack tables
        f2 = read_json(os.path.join(rd.attempt_dir("r1-TC-FRS-01-" + s_), "result.json"))
        assert f2["visible"] == f2["markers"] > 0
    cold = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-03-cs"), "result.json"))
    assert cold["cycles"] == 4 and all(v["ms"] for v in cold["queries"].values())
    gates = {g["gate"]: g["status"] for g in read_json(os.path.join(rd.attempt_dir("r1-TC-SER-01-os"), "gates.json"))}
    assert gates["G-01"] == "pass" and gates["G-04"] == "pass" and gates["G-07"] == "pass" and gates["G-10"] == "pass"
    assert gates["G-14"] == "pass"
    cap = read_json(os.path.join(rd.attempt_dir("r1-TC-CAP-01-both"), "result.json"))
    assert any(r["kind"] == "probe" for r in cap["rows"])


def test_report_built(smoke_run):
    runs, _ = smoke_run
    p = os.path.join(runs, "smoke1", "report", "index.html")
    html = open(p).read()
    for a in ('id="queries"', 'id="q-Q12"', 'id="q-Q7"', 'id="t-TC-SER-01"', 'id="method"', 'id="appendix"',
              'id="sweeps"', 'id="validity"', 'id="reruns"', "SYNTHETIC DATA", 'href="#q-Q4"', "By level", "By use case"):
        assert a in html, a
    s = open(os.path.join(runs, "smoke1", "report", "summary.md")).read()
    assert "Geomean" in s and "SYNTHETIC" in s
    rj = json.load(open(os.path.join(runs, "smoke1", "report", "report.json")))
    assert len(rj["per_query"]) == 45        # 44 scored and Q0 (D-180), listed, in no score (D-292: Q25, Q36)
    # D-104: every level and every use case is scored; a query counts in each use case it serves
    assert set(rj["categories"]) == set(catalog.load().category_keys())
    assert rj["categories"]["lvl9"]["n"] == 2 and rj["categories"]["apm"]["n"] >= rj["categories"]["lvl9"]["n"]
    assert sum(rj["categories"]["lvl%d" % n]["n"] for n in range(1, 10)) == rj["overall"]["n"]


def test_rerun_keeps_old_attempt(smoke_run):
    runs, _ = smoke_run
    r = conductor.rerun(runs, "smoke1", "r1-TC-SER-01-cs")
    assert r["status"] == "done"
    rd = RunDir(runs, "smoke1")
    assert [a["attempt"] for a in rd.attempts("r1-TC-SER-01-cs")] == [1, 2]
    assert os.path.isdir(rd.p("r1-TC-SER-01-cs", "a1")) and os.path.isdir(rd.p("r1-TC-SER-01-cs", "a2"))
    html = open(rd.p("report", "index.html")).read()
    # the ClickStack comparison lists the unit under the ClickHouse side's key (model.RunModel)
    assert "r1-TC-SER-01-c" in html.split('id="reruns"')[1]
    assert cli.main(["rerun", "smoke1", "r1-TC-STO-01-os", "--runs", runs]) == 0
    # D-79: --reason labels the earlier attempts superseded (they stay)
    assert cli.main(["rerun", "smoke1", "r1-TC-STO-01-os", "--runs", runs, "--reason", "D-79 knee search"]) == 0
    at = rd.attempts("r1-TC-STO-01-os")
    assert [a["attempt"] for a in at] == [1, 2, 3] and all(a["superseded"]["label"] == "superseded" for a in at[:2])
    assert "superseded" not in at[2] and os.path.isdir(rd.p("r1-TC-STO-01-os", "a1"))


def test_live_and_watch(smoke_run):
    runs, _ = smoke_run
    path = os.path.join(runs, "smoke1")
    assert cli.main(["live", "smoke1", "--runs", runs]) == 0
    assert "Serial progress" in open(os.path.join(path, "live", "index.html")).read()
    assert watch.main(path, once=True) == 0
    assert read_json(os.path.join(path, "watch-status.json"))["code"] == 0
    assert watch.main(os.path.join(runs, "missing"), once=True) == 4


def test_single_query_run(tmp_path):
    runs = str(tmp_path)
    rc = cli.main(["run", "--plan", SMOKE, "--env", "fake", "--runs", runs, "--run-id", "one", "--only", "TC-SER-01",
                   "--query", "Q12", "--system", "os", "--no-report"])
    rd = RunDir(runs, "one")
    assert rc == 0 and rd.units() == ["r1-LOAD-os", "r1-TC-SER-01-os"]
    res = read_json(os.path.join(rd.attempt_dir("r1-TC-SER-01-os"), "result.json"))
    assert list(res["queries"]) == ["Q12"]
    assert cli.main(["run", "--plan", SMOKE, "--env", "fake", "--runs", runs, "--run-id", "two", "--only",
                     "TC-SER-01", "--query", "Q12", "--system", "os", "--reuse-load"]) == 0
    assert RunDir(runs, "two").units() == ["r1-TC-SER-01-os"]
    assert os.path.exists(os.path.join(runs, "two", "report", "index.html"))


def test_stop_and_resume(tmp_path):
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    sel = Selection.from_args(only="TC-ING-01,TC-SER-01,TC-SER-02", query="Q7,Q19")
    res = conductor.run(plan, cat, fake.fake_env(), sel, runs, run_id="stop2", report=False)
    assert res["state"] == "reported"
    with pytest.raises(FileExistsError):
        conductor.run(plan, cat, fake.fake_env(), sel, runs, run_id="stop2", report=False)
    rd2 = RunDir(runs, "stop3")
    c = conductor.Conductor(plan, cat, fake.fake_env(), rd2, sel)
    os.makedirs(rd2.path)
    from obench.select import build_steps
    steps = build_steps(plan, sel)
    c.write_header(steps)
    st = c.init_state(steps)
    rd2.save_state(st)
    rd2.request_stop("test")
    out = c.execute(steps, resume=True, report=False)   # resume clears the STOP file
    assert out["state"] == "reported"
    c2 = conductor.Conductor(plan, cat, fake.fake_env(), RunDir(runs, "stop4"), sel)
    os.makedirs(c2.run.path)
    c2.write_header(steps)
    c2.run.save_state(c2.init_state(steps))
    c2.run.request_stop("x")
    c2.run.save_state(dict(c2.run.state()))
    st4 = c2.execute(steps, resume=False, report=False)
    assert st4["state"] == "halted" and st4["halted"]["reason"] == "STOP file"
    assert watch.main(c2.run.path, once=True) == 3
    st5 = c2.execute(steps, resume=True, report=False)
    assert st5["state"] == "reported"
    assert all(s["status"] == "done" for s in st5["steps"])


def test_halts_on_failed_units_and_blocks(tmp_path):
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    env = fake.fake_env()
    env["fake"] = {"identity_fail": ["logs@cs"]}
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-ING-01,TC-SER-01", query="Q7"), runs,
                        run_id="blk", report=False)
    assert res["state"] == "blocked_answers"
    env = fake.fake_env()
    env["fake"] = {"qualify_fail": ["G-01"]}
    res = conductor.run(plan, cat, env, Selection.from_args(only="COMPAT"), runs, run_id="cmp", report=False)
    assert res["state"] == "compat_blocked"
    env = fake.fake_env()
    env["fake"] = {"qualify_fail": ["G-04"]}
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-01,TC-SER-02", query="Q7", reuse_load=True),
                        runs, run_id="h2", report=False)
    assert res["state"] == "halted" and "failed units" in res["halted"]["reason"]


def test_archive_hook(tmp_path):
    runs = str(tmp_path)
    env = fake.fake_env()
    env["archive"] = {"command": "true {run_dir} s3://bucket/runs/{run_id}/"}
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-02", query="Q7", reuse_load=True), runs,
                        run_id="arc")
    assert res["state"] == "archived"
    chk = read_json(os.path.join(runs, "arc", "ARCHIVE-CHECK.json"))
    assert chk["ok"] and chk["files"] and all(len(f["sha256"]) == 64 for f in chk["files"])
    assert os.path.exists(os.path.join(runs, "arc", "state.lock"))             # the lock is no run data
    assert "state.lock" not in {f["path"] for f in chk["files"]}
    from obench.report.model import RunModel
    m = RunModel(os.path.join(runs, "arc"))
    assert {g["gate"]: g["status"] for g in m.gates("r1-TC-SER-02-os")}["G-09"] == "pass"


def test_archive_check_reads_only_changed_files(tmp_path, monkeypatch):
    """ARCHIVE-CHECK.json lists every file with its SHA-256; a file whose size and mtime did not change since the
    last check is not read again (a round's run folder holds tens of GB)."""
    import hashlib
    from types import SimpleNamespace
    from obench import archive
    rd = RunDir(str(tmp_path), "a")
    os.makedirs(rd.p("u", "a1"))
    for rel, body in (("run.json", "{}"), ("u/a1/result.json", "1"), ("u/a1/requests.parquet", "x" * 100)):
        open(rd.p(rel), "w").write(body)
    c = conductor.Conductor(SimpleNamespace(doc={}), None, {"archive": {"command": "true {run_dir}"}}, rd, None)
    calls, real = [], archive._sha
    monkeypatch.setattr(archive, "_sha", lambda p: (calls.append(os.path.relpath(p, rd.path)), real(p))[1])
    st = {"archive": {}}
    c.archive(st, "s1")
    assert sorted(calls) == ["run.json", "u/a1/requests.parquet", "u/a1/result.json"]
    open(rd.p("u", "a1", "result.json"), "w").write("22")
    c.archive(st, "s2")
    assert calls[3:] == ["u/a1/result.json"]
    chk = read_json(rd.p("ARCHIVE-CHECK.json"))
    assert chk["ok"] and chk["step"] == "s2" and st["archive"]["s2"]["files"] == 3
    assert {f["path"]: (f["bytes"], f["sha256"]) for f in chk["files"]} == {
        rel: (os.path.getsize(rd.p(rel)), hashlib.sha256(open(rd.p(rel), "rb").read()).hexdigest())
        for rel in ("run.json", "u/a1/result.json", "u/a1/requests.parquet")}


def test_rerun_recounts_failed_units_under_the_state_lock(tmp_path):
    import subprocess
    import sys
    import threading
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    env = fake.fake_env()
    env["fake"] = {"qualify_fail": ["G-04"]}
    conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-01,TC-SER-02", query="Q7", reuse_load=True),
                  runs, run_id="rc", report=False)
    rd = RunDir(runs, "rc")
    st = rd.state()
    n = st["failed_units"]
    bad = [u for rec in st["steps"] for u in rec["units"]
           if rd.attempts(u) and rd.attempts(u)[-1]["status"] in ("failed", "invalid")]
    assert n >= 1 and bad
    assert conductor.rerun(runs, "rc", bad[0], env=fake.fake_env())["status"] == "done"
    assert rd.state()["failed_units"] == n - 1            # the fixed unit no longer counts
    code = "import fcntl, sys; f = open(sys.argv[1], 'w'); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)"
    with rd.state_lock():
        rd.save_state(rd.state())                         # re-entrant in this process
        assert subprocess.run([sys.executable, "-c", code, rd.p("state.lock")]).returncode != 0
    assert subprocess.run([sys.executable, "-c", code, rd.p("state.lock")]).returncode == 0
    errs = []

    def writer(k):
        try:
            for i in range(200):
                write_json(rd.p("x.json"), {"k": k, "i": i})
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ths = [threading.Thread(target=writer, args=(k,)) for k in range(2)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert not errs and read_json(rd.p("x.json"))["i"] == 199


def test_validation_detects_mismatch(tmp_path):
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    env = fake.fake_env()
    env["fake"] = {"mismatch": ["Q11@os", "Q3@cs"], "fail": {"Q14@os": "error"}}
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-VAL-01,TC-SER-01", query="Q7,Q11,Q14,Q3"),
                        runs, run_id="mm")
    v = read_json(os.path.join(RunDir(runs, "mm").attempt_dir("r1-TC-VAL-01-both"), "validation.json"))
    assert v["summary"]["Q7"]["outcome"] == "match" and v["summary"]["Q11"]["outcome"] == "mismatch"
    assert v["summary"]["Q3"]["outcome"] == "mismatch" and v["summary"]["Q14"]["outcome"] == "error"
    rj = json.load(open(os.path.join(runs, "mm", "report", "report.json")))
    # Q14's errors fail G-07, so the OS-OPT serial unit is invalid and no query is scored (test plan section 11)
    assert rj["invalid_units"] == ["r1-TC-SER-01-os"] and rj["per_query"] == {}
    s = open(os.path.join(runs, "mm", "report", "summary.md")).read()
    assert "Excluded by the answer gate: Q11" in s or "Q11" in s.split("Excluded")[1]


# --------------------------------------------------------------------------- scheduler
def test_wait_never_sleeps_more_than_50ms():
    c = clock.RealClock()
    slept = []
    c.wait_until_ns(c.now_ns() + 300_000_000, sleep=lambda s: (slept.append(s), __import__("time").sleep(s)))
    assert slept and max(slept) <= clock.MAX_WAIT_S + 1e-9 and len(slept) >= 6


def _ctx(env, clk):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    from obench.select import build_steps
    st = [s for s in build_steps(plan, Selection.from_args(only="TC-CON-01", system="cs")) if not s.prereq][0]
    env = dict(env, _clock=clk, _catalog=cat, targets={"os_logs": "a", "os_spans": "b", "os_qlogs": "c"})
    return UnitCtx(run=RunDir("/tmp", "x"), plan=plan, cat=cat, env=env, step=st, system="cs", unit="u", ad="/tmp",
                   clock=clk, rq=Requests())


def test_threaded_open_loop_is_on_time():
    env = fake.fake_env()
    env["fake"] = {"latency_scale": {"cs": 0.01}}
    clk = clock.RealClock()
    ctx = _ctx(env, clk)
    be = ctx.backend("cs")
    items = [Item(t=0.02 * k, qid="Q7", lit=dict(t0="2026-01-07 23:00:00", t1="2026-01-08 00:00:00", os_logs="a"),
                  step="s") for k in range(50)]
    info = run_open_loop(ctx, be, items, 5.0, 32, 1.1)
    assert info["completed"] == 50 and not info["simulated"]
    lag = sorted(info["lateness_ms"])
    assert lag[int(0.9 * len(lag))] < 20.0
    s = step_stats(ctx.rq.rows, "s", 1.0)
    assert s["ok"] == 50


def test_simulated_open_loop_queues_when_saturated():
    clk = clock.VirtualClock()
    ctx = _ctx(fake.fake_env(), clk)
    be = ctx.backend("cs")
    items = [Item(t=0.001 * k, qid="Q12", lit=dict(t0="2026-01-01 00:00:00", t1="2026-01-08 00:00:00"), step="s")
             for k in range(200)]
    info = run_open_loop(ctx, be, items, 600.0, 4, 1.0)
    assert info["simulated"] and info["completed"] == 200 and max(info["lateness_ms"]) > 100
    info2 = run_open_loop(ctx, be, items[:3], 600.0, 64, 1.0)
    assert max(info2["lateness_ms"]) == 0


def test_failed_report_is_archived_with_its_error_and_leaves_no_empty_page(tmp_path, monkeypatch):
    """A report that fails while rendering leaves no truncated index.html, and the final archive already holds the
    error in state.json (the archive copy is all that is left once the stack is torn down)."""
    from obench.report import build as report_build
    seen = {}

    def boom(self):
        raise RuntimeError("render failed")
    monkeypatch.setattr(report_build.Report, "render", boom)
    runs = str(tmp_path)
    env = fake.fake_env()
    snap = os.path.join(runs, "snap.json")
    env["archive"] = {"command": "cp {run_dir}/state.json %s" % snap}
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-SER-02", query="Q7", reuse_load=True), runs,
                        run_id="rf")
    assert res["state"] == "archived"
    assert not os.path.exists(os.path.join(runs, "rf", "report", "index.html"))
    archived = read_json(snap)
    assert archived["report_error"] == "RuntimeError: render failed"
    seen["kinds"] = [json.loads(l)["kind"] for l in open(os.path.join(runs, "rf", "events.jsonl"))]
    assert "report_failed" in seen["kinds"]

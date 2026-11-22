"""D-195, D-196: a load that stops on an outcome no client could resolve.

Replay of one case (fixture records, placeholder ids): client A of a two-client OS-OPT load got 30 bulks whose
36,330 items answered 500 translog_upload_failed_exception / i_o_exception (D-176: unresolved) and stopped; client B
kept loading. Now client B is told to stop, the step's ClickStack unit is not run, the halt, G-03 and Mission Control
name the stop, and the campaign engine restarts the round once; a second stop halts."""
import json
import os
import subprocess
import sys
import time

import pytest

from obench import catalog, cli, conductor, gates, loaderrors
from obench.backends import fake
from obench.campaign import engine as eng_mod
from obench.drivers import ingest
from obench.loaders import multi
from obench.rundir import read_json, write_json
from obench.select import Selection

from test_campaign import _to_running, eng  # noqa: F401  (fixture)

SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")
T0 = 1795300165.910                     # 2026-11-21T22:29:25.910Z
REASON = "Timed out waiting for transfer of snapshot TranslogTransferSnapshot [ primary term = 1, generation = 5289 ]" \
         " to complete"
TEXT = ("OS-OPT load stopped at 22:29:26Z: 36,330 items 500 translog_upload_failed_exception / i_o_exception, "
        "unresolved (D-176); the row check did not run")


def write_case(ad: str) -> None:
    """The load records of the case: client A's 30 bulks with unresolved items (one items line per item), client B's
    accepted bulks; no load-check.json (the load raised before its row check)."""
    a = os.path.join(ad, "load", "client-cli-a")
    b = os.path.join(ad, "load", "client-cli-b")
    os.makedirs(a, exist_ok=True)
    os.makedirs(b, exist_ok=True)
    split = [(12019, "translog_upload_failed_exception", 0.0, 0.267), (24311, "i_o_exception", 0.062, 0.320)]
    bulks, items = [], []
    k = 0
    for n_tot, typ, t_from, t_to in split:
        per = [n_tot // 15 + (1 if i < n_tot % 15 else 0) for i in range(15)]
        for i, n in enumerate(per):
            t = round(T0 + t_from + (t_to - t_from) * i / 14, 3)
            k += 1
            bulks.append({"t": t, "lat": 33.0, "index": "obench-logs-r1", "docs": 7200, "bytes": 10484000, "code": 200,
                          "items_429": 0, "items_err": 0, "items_retry": 0, "items_unresolved": n,
                          "failures": {"500 %s" % typ: n}, "reason": REASON, "file": "part-%06d.parquet" % k,
                          "bulk": 900 + k})
            items += [{"t": t, "index": "obench-logs-r1", "file": "part-%06d.parquet" % k, "bulk": 900 + k, "item": j,
                       "attempt": 0, "status": 500, "type": typ, "reason": REASON, "action": "unresolved"}
                      for j in range(n)]
    with open(os.path.join(a, "bulks-101.jsonl"), "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in bulks))
    with open(os.path.join(a, "items-101.jsonl"), "w") as f:
        f.write("".join(json.dumps(r) + "\n" for r in items))
    with open(os.path.join(b, "bulks-201.jsonl"), "w") as f:
        f.write("".join(json.dumps({"t": T0 - 60 + i, "lat": 30.0, "index": "obench-spans-r1", "docs": 7000,
                                    "bytes": 10400000, "code": 200, "items_429": 0, "items_err": 0,
                                    "items_retry": 0}) + "\n" for i in range(5)))
    write_json(os.path.join(ad, "manifest.json"), {"system": "os", "type": "ingest"})


# ------------------------------------------------------------------ the true reason, from the load's own records
def test_load_stop_names_what_happened(tmp_path):
    ad = str(tmp_path / "a1")
    write_case(ad)
    s = loaderrors.load_stop(ad)
    assert s["text"] == TEXT
    assert s["items"] == 36330 and s["requests"] == 0 and s["os_side"] and s["rule"] == "D-176"
    assert s["at"] == "2026-11-21T22:29:26.230Z" and not s["row_check_ran"]
    assert [(g["type"], g["count"]) for g in s["groups"]] == [("translog_upload_failed_exception", 12019),
                                                              ("i_o_exception", 24311)]
    # records before D-176 (no item lines): the same counts from the response lines
    for p in (tmp_path / "a1" / "load" / "client-cli-a").glob("items-*.jsonl"):
        p.unlink()
    assert loaderrors.load_stop(ad)["text"] == TEXT


def test_load_stop_of_requests_and_inserts(tmp_path):
    ad = str(tmp_path / "a1")
    c = os.path.join(ad, "load", "client-cli-a")
    os.makedirs(c)
    with open(os.path.join(c, "bulks-1.jsonl"), "w") as f:
        f.write(json.dumps({"t": T0, "lat": 300.0, "index": "obench-logs-r1", "docs": 7000, "bytes": 1, "code": 504,
                            "items_429": 0, "items_err": 0, "file": "part-000001.parquet", "bulk": 3,
                            "error": "gateway timeout"}) + "\n")
        f.write(json.dumps({"t": T0 - 9, "lat": 1.0, "index": "obench-logs-r1", "docs": 7000, "bytes": 1, "code": 502,
                            "items_429": 0, "items_err": 0, "outcome": "re-sent", "file": "part-000002.parquet",
                            "bulk": 1}) + "\n")
    write_json(os.path.join(ad, "load-check.json"), {"targets": {}})
    s = loaderrors.load_stop(ad, "os")
    assert s["text"].startswith("OS-OPT load stopped at 22:29:25Z: 1 bulk 504") and "(D-174)" in s["text"]
    assert s["requests"] == 1 and s["os_side"] and "row check did not run" not in s["text"]
    ch = os.path.join(str(tmp_path / "c1"), "load", "client-cli-a")
    os.makedirs(ch)
    with open(os.path.join(ch, "inserts.jsonl"), "w") as f:
        f.write(json.dumps({"t": T0, "lat": 5.0, "target": "logs", "file": "f.parquet", "status": 500, "rows": 10,
                            "bytes": 1, "error": "Code: 241. MEMORY_LIMIT_EXCEEDED",
                            "ambiguous": [{"status": 500, "outcome": "unresolved"}]}) + "\n")
    s = loaderrors.load_stop(str(tmp_path / "c1"), "cs")
    assert s["text"].startswith("ClickHouse (ClickStack) load stopped at 22:29:25Z: 1 insert 500") and not s["os_side"]
    # a completed load (records without an unresolved outcome) has no load stop
    ok = str(tmp_path / "ok")
    os.makedirs(os.path.join(ok, "load", "client-cli-a"))
    with open(os.path.join(ok, "load", "client-cli-a", "bulks-1.jsonl"), "w") as f:
        f.write(json.dumps({"t": T0, "lat": 1.0, "index": "obench-logs-r1", "docs": 1, "bytes": 1, "code": 200}) + "\n")
    assert loaderrors.load_stop(ok, "os") is None


def test_g03_detail_names_the_load_stop_and_a_mismatch_keeps_its_text(tmp_path):
    ad = str(tmp_path / "a1")
    write_case(ad)
    man = {"type": "ingest"}
    assert gates.g03(ad, man, {})["detail"] == "load-check.json missing"        # no load-errors.json yet
    doc = ingest.write_load_errors(ad)
    assert doc["load_stop"]["text"] == TEXT and doc["mc_line"].startswith("load errors: logs: 12,019 x 500")
    r = gates.g03(ad, man, {})
    assert r["status"] == "fail" and r["detail"] == TEXT and r["evidence"] == "load-errors.json"
    ad2 = str(tmp_path / "a2")
    os.makedirs(ad2)
    write_json(os.path.join(ad2, "load-check.json"), {"targets": {"logs": {"equal": False}}})
    write_json(os.path.join(ad2, "load-errors.json"), {"targets": {}, "mc_line": ""})
    assert gates.g03(ad2, man, {})["detail"] == "row check differs: logs"


# ------------------------------------------------------------------ the other clients stop too
CLIENT = r"""
import os, sys, time
d, own = sys.argv[1], sys.argv[2] == "1"
if own:
    time.sleep(0.3)
    open(os.path.join(d, "ABORT"), "w").write("part-000019.parquet")
    sys.exit(1)
t0 = time.time()
while time.time() - t0 < 30:
    if os.path.exists(os.path.join(d, "ABORT")):
        open(os.path.join(d, "stopped"), "w").write(open(os.path.join(d, "ABORT")).read())
        sys.exit(1)
    time.sleep(0.05)
"""


def test_a_client_stop_stops_the_other_clients(tmp_path):
    procs = []
    for name, own in (("cli-a", "1"), ("cli-b", "0"), ("cli-c", "0")):
        d = tmp_path / ("client-" + name)
        d.mkdir()
        procs.append((name, None, subprocess.Popen([sys.executable, "-c", CLIENT, str(d), own]), str(d)))
    t0 = time.time()
    first = multi.watch_stops({}, procs, "ubuntu", poll_s=0.05)
    assert time.time() - t0 < 10                       # not the 30 s the other clients would load for
    assert first["client"] == "cli-a" and first["file"] == "part-000019.parquet"
    assert sorted(first["told"]) == ["cli-b", "cli-c"]
    for n in ("cli-b", "cli-c"):
        assert (tmp_path / ("client-" + n) / "stopped").read_text() == "client cli-a: part-000019.parquet"
    # no stop: nothing written, None
    d = tmp_path / "client-x"
    d.mkdir()
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    assert multi.watch_stops({}, [("x", None, p, str(d))], "ubuntu", poll_s=0.05) is None
    assert not (d / "ABORT").exists()
    # an earlier load's ABORT is removed with its records (D-165)
    (d / "ABORT").write_text("old")
    assert "ABORT" in multi.clear_records(str(d))


def test_a_clickhouse_client_honours_the_stop_file(tmp_path):
    a = multi._FileAbort(str(tmp_path / "ABORT"))
    assert not a.is_set()
    (tmp_path / "ABORT").write_text("client cli-a: f.parquet")
    assert a.is_set()
    b = multi._FileAbort(str(tmp_path / "x" / "ABORT"))
    (tmp_path / "x").mkdir()
    b.set()
    assert b.is_set() and (tmp_path / "x" / "ABORT").exists()


# ------------------------------------------------------------------ the conductor: no further unit, halt at once
def _stopping_load(monkeypatch, calls):
    real = ingest.load_targets

    def load_targets(ctx, tier, targets, env=None, scored=None):
        calls.append(ctx.system)
        if ctx.system != "os":
            return real(ctx, tier, targets, env, scored)
        write_case(ctx.ad)
        stop = loaderrors.load_stop(ctx.ad, "os")
        raise ingest.LoadStopped(stop, stop["text"] + " | concurrent load: a client loader failed: os loader")
    monkeypatch.setattr(ingest, "load_targets", load_targets)


def test_replay_the_step_halts_after_the_stopped_unit(tmp_path, monkeypatch):
    calls = []
    _stopping_load(monkeypatch, calls)
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    runs = str(tmp_path)
    res = conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-ING-01,TC-SER-01", query="Q7"), runs,
                        run_id="ls1", report=False)
    assert calls == ["os"]                              # the step's other units never loaded
    assert res["state"] == "blocked_answers" and res["halted"]["reason"] == TEXT
    st = read_json(os.path.join(runs, "ls1", "state.json"))
    h = st["halted"]
    assert h["load_stop"]["unit"] == "r1-TC-ING-01-os" and h["load_stop"]["os_side"]
    step = next(s for s in st["steps"] if s["test"] == "TC-ING-01")
    others = [u for u in step["units"] if u != "r1-TC-ING-01-os"]
    assert others and h["not_run"] == others
    by = {r["unit"]: r for r in step["units_result"]}
    assert by["r1-TC-ING-01-os"]["status"] == "failed" and by["r1-TC-ING-01-os"]["load_stop"]["text"] == TEXT
    for u in others:
        assert by[u]["status"] == "not_run" and TEXT in by[u]["reason"]
        assert not os.path.exists(os.path.join(runs, "ls1", u))      # no attempt: not run, not failed
    assert st["failed_units"] == 1 and step["status"] == "invalid"
    assert all(s["status"] == "pending" for s in st["steps"] if s["test"] == "TC-SER-01")
    ad = os.path.join(runs, "ls1", "r1-TC-ING-01-os", "a1")
    g = {x["gate"]: x for x in read_json(os.path.join(ad, "gates.json"))}
    assert g["G-03"]["detail"] == TEXT
    att = read_json(os.path.join(runs, "ls1", "r1-TC-ING-01-os", "manifest.json"))["attempts"][-1]
    assert att["load_stop"]["text"] == TEXT and att["error"].startswith("LoadStopped: " + TEXT)
    kinds = [json.loads(x)["kind"] for x in open(os.path.join(runs, "ls1", "events.jsonl"))]
    assert kinds.count("unit_not_run") == len(others) and kinds[-1] == "halt"
    # Mission Control's unit list leaves the units not run out (they show as not started, with the halt reason)
    assert {u["unit"] for u in eng_mod.round_units_status(st, "ls1") if u["step"] == step["key"]} == \
        {"r1-TC-ING-01-os"}


def test_a_g03_mismatch_after_a_completed_load_keeps_the_old_halt(tmp_path):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    env = fake.fake_env()
    env["fake"] = {"identity_fail": ["logs@os"]}
    res = conductor.run(plan, cat, env, Selection.from_args(only="TC-ING-01", query="Q7"), str(tmp_path),
                        run_id="mm", report=False)
    assert res["state"] == "blocked_answers" and res["halted"] == {
        "reason": "row identity (G-03) failed after the load", "step": "r1-TC-ING-01", "at": res["halted"]["at"]}
    st = read_json(os.path.join(str(tmp_path), "mm", "state.json"))
    step = next(s for s in st["steps"] if s["test"] == "TC-ING-01")
    assert all(r["status"] != "not_run" and "load_stop" not in r for r in step["units_result"])


# ------------------------------------------------------------------ the engine: one automatic restart
def _halted(text=TEXT, os_side=True):
    return json.dumps({"state": "blocked_answers", "failed_units": 1, "current": "r1-TC-ING-01",
                       "halted": {"reason": text, "step": "r1-TC-ING-01", "at": "2026-11-21T22:31:00Z",
                                  "load_stop": {"text": text, "os_side": os_side, "system": "os" if os_side else "cs",
                                                "unit": "r1-TC-ING-01-os"},
                                  "not_run": ["r1-TC-ING-01-cs"]},
                       "steps": [{"key": "r1-TC-ING-01", "round": 2, "status": "invalid",
                                  "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-cs"],
                                  "units_result": [{"unit": "r1-TC-ING-01-os", "status": "failed"},
                                                   {"unit": "r1-TC-ING-01-cs", "status": "not_run"}]}]})


def _stop(eng, j, st):  # noqa: F811
    eng.remote = {"cat ~/runs/": "EXIT=3\n---\n%s\n---\n" % st}
    eng.step(j)


def test_replay_one_automatic_restart_then_a_second_stop_halts(eng):  # noqa: F811
    j = _to_running(eng, "t0-r2")
    js = eng.state["jobs"]["t0-r2"]
    _stop(eng, j, _halted())
    assert js["phase"] == "aborting" and js["restart"]["auto"] and js["restart"]["conductor_run"] == "rd-t0-r2"
    assert js["restart"]["reason"] == "automatic restart 1 of 1: " + TEXT
    ev = [e for e in eng.state["events"] if e["kind"] == "auto_restart"]
    assert len(ev) == 1 and ev[0]["level"] == "alert" and TEXT in ev[0]["text"] and "attempt 2 starts" in ev[0]["text"]
    assert not any(e["kind"] == "halted" for e in eng.state["events"])
    eng.remote = {"abort-t0-r2-1.done": "ABORT=ok archived"}
    eng.step(j)
    assert js["phase"] == "checking" and js["attempt"] == 2 and js["aborted"][0]["auto"]
    eng.remote = {"prep.done": "PREP=ok code abc"}
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "running" and js["conductor_run"] == "rd-t0-r2-a2"
    assert js["record"]["attempt_note"] == "attempt 2 after an automatic restart: automatic restart 1 of 1: " + TEXT
    # the second stop: halted, with the reason and the recovery
    _stop(eng, j, _halted())
    assert js["phase"] == "halted" and "restart" not in js
    note = js["history"][-1]["note"]
    assert TEXT in note and "not restarted: the automatic restart was used (1 of 1" in note and "restart-t0-r2@" in note
    assert len([e for e in eng.state["events"] if e["kind"] == "auto_restart"]) == 1
    assert eng.state["events"][-1]["kind"] == "halted" and eng.state["events"][-1]["level"] == "alert"
    # an operator restart still works
    eng.state["signals"]["restart-t0-r2@x"] = eng_mod.iso()
    eng.step(j)
    assert js["phase"] == "aborting" and not js["restart"].get("auto")


def test_the_key_at_0_and_the_cases_never_restarted(eng):  # noqa: F811
    eng.bind["auto_restart_load_stops"] = 0
    j = _to_running(eng, "t0-r1")
    _stop(eng, j, _halted())
    js = eng.state["jobs"]["t0-r1"]
    assert js["phase"] == "halted" and "gate decision" in eng.state["events"][-1]["text"]
    assert TEXT in js["history"][-1]["note"]
    eng.bind.pop("auto_restart_load_stops")
    # a ClickHouse insert that stopped the load: no automatic restart
    j2 = _to_running(eng, "t0-r2")
    _stop(eng, j2, _halted("ClickHouse (ClickStack) load stopped at 22:29:25Z: 1 insert 500, unresolved (D-174)",
                           os_side=False))
    assert eng.state["jobs"]["t0-r2"]["phase"] == "halted"
    # a G-03 mismatch after a completed load: the gate decision as before
    j3 = _to_running(eng, "t0-r3")
    st = json.dumps({"state": "blocked_answers", "halted": {"reason": "row identity (G-03) failed after the load",
                                                            "step": "r1-TC-ING-01"}, "steps": []})
    _stop(eng, j3, st)
    assert eng.state["jobs"]["t0-r3"]["phase"] == "halted"
    assert not any(e["kind"] == "auto_restart" for e in eng.state["events"])


def test_a_held_job_is_not_restarted(eng):  # noqa: F811
    j = _to_running(eng, "t0-r2")
    eng.state["signals"]["hold-t0-r2@x"] = eng_mod.iso()
    _stop(eng, j, _halted())
    js = eng.state["jobs"]["t0-r2"]
    assert js["phase"] == "halted" and "the job is held" in js["history"][-1]["note"]
    assert not any(e["kind"] == "auto_restart" for e in eng.state["events"])


def test_the_limit_comes_from_the_job_the_spec_or_the_bindings(eng):  # noqa: F811
    j = eng.spec.job("t0-r2")
    assert eng.auto_restart_limit(j) == 1
    eng.bind["auto_restart_load_stops"] = 2
    assert eng.auto_restart_limit(j) == 2
    eng.spec.doc["auto_restart_load_stops"] = 0
    assert eng.auto_restart_limit(j) == 0
    j.params["auto_restart_load_stops"] = 3
    assert eng.auto_restart_limit(j) == 3
    j.params.pop("auto_restart_load_stops")
    eng.spec.doc.pop("auto_restart_load_stops")


@pytest.mark.parametrize("own", [True, False])
def test_the_os_loader_names_who_stopped_it(tmp_path, own):
    """A loader process that finds the ABORT file before its next bulk names its own client or the other one."""
    from obench.loaders import os_bulk
    (tmp_path / "ABORT").write_text("part-000019.parquet" if own else "client cli-a: part-000019.parquet")

    class O:
        def __init__(self, *a, **k):
            pass

    import pyarrow as pa
    import pyarrow.parquet as pq
    p = tmp_path / "f.parquet"
    pq.write_table(pa.table({"x": [1]}), str(p))
    mp = pytest.MonkeyPatch()
    mp.setattr(os_bulk, "OsHttp", O)
    mp.setattr(os_bulk, "docs", lambda batch, shape, unm, lay: iter([{"x": 1}]))
    try:
        with pytest.raises(os_bulk.AmbiguousBulkError) as e:
            os_bulk._bulk_file((str(p), "logs", "obench-logs-r1", "https://x", "r",
                                {"progress": str(tmp_path), "layout": "t"}))
    finally:
        mp.undo()
    assert str(e.value).startswith("load aborted: another %s" % ("file of this client" if own else
                                                                  "client of this load"))
    assert e.value.info["aborted"] and ingest._aborted({"error": str(e.value)})


# ------------------------------------------------------------------ Mission Control's unit line
def test_mission_control_unit_line_names_the_load_stop(tmp_path):
    import test_mc_failures as MF
    from obench.mc import publish as P
    pub, st, status = MF.PP.setup(tmp_path)
    files = MF.unit_files()
    pre = "runs/sx/conductor/%s/r2-TC-CON-04-ch/a1/" % MF.MAIN
    line = "load errors: logs: 12,019 x 500 translog_upload_failed_exception (12,019 unresolved)"
    files[pre + "load-errors.json"] = json.dumps({"mc_line": line, "load_stop": {"text": TEXT}}).encode()
    fake3 = MF.FakeS3(files)
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake3})()
    results = pub.results_doc(st, status)
    stacks = {"sx": {"account": "a", "env": {"bucket": "b", "data_bucket": "b"}, "jobs": ["t0-r2"], "down": None}}
    r = [x for x in pub.failures_doc(st, results, stacks)["records"] if x["unit"] == "r2-TC-CON-04-ch"][0]
    assert r["cause"] == "failed: %s; %s" % (P.redact_text(TEXT), P.redact_text(line))

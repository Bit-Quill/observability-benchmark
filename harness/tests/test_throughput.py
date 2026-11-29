# SPDX-License-Identifier: Apache-2.0
"""D-71 throughput post-plan and D-75 saturation: the multi-process open-loop driver, the saturation verdict, the
probe, TC-CON-05, TC-HOLD-01 and TC-PEAK-01 end to end on the fake backend (also as a post-plan run with
--reuse-load --results-from), and the engine's post-plan step."""
import json
import os
import re
import time

import pytest

from obench import catalog, cli, clock
from obench.backends import fake
from obench.drivers.common import Item, UnitCtx
from obench.drivers.olproc import procs_for, run_open_loop_mp, split
from obench.rundir import Requests, RunDir, read_json
from obench.saturation import verdict
from obench.select import Selection, build_steps

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
THRU = os.path.join(catalog.REPO_ROOT, "plans", "throughput.yaml")
SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


def test_shortfall_cause():
    from obench.drivers.throughput import shortfall_cause
    base = {"procs": 15, "inflight_per_sender": 4, "late_batches": 0, "errors": 0, "rejected": 0}
    assert shortfall_cause(dict(base, slot_waits=0), []) is None
    c = shortfall_cause(dict(base, slot_waits=40, sender_cpu_pct_mean=25.0), ["L50-100%"])
    assert c["by_rule"] and c["cause"].startswith("system: every in-flight")
    c = shortfall_cause(dict(base, slot_waits=0, sender_cpu_pct_mean=85.0), ["L50-100%"])
    assert not c["by_rule"] and c["cause"].startswith("harness: sender CPU")
    c = shortfall_cause(dict(base, slot_waits=0, sender_cpu_pct_mean=20.0, late_batches=3), ["x"])
    assert not c["by_rule"] and "late" in c["cause"]


def test_procs_for_and_split():
    assert procs_for(100, {}) == 1 and procs_for(151, {}) == 2 and procs_for(10000, {}) == 48
    assert procs_for(900, {"procs": 3}) == 3 and procs_for(900, {"per_proc_rps": 300, "max_procs": 2}) == 2
    items = list(range(10))
    assert split(items, 3) == [[0, 3, 6, 9], [1, 4, 7], [2, 5, 8]]


def test_open_loop_in_several_processes(tmp_path):
    env = fake.fake_env()
    env.update(clock="real", fake={"latency_scale": {"cs": 0.01}})
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    st = [s for s in build_steps(plan, Selection.from_args(only="TC-CON-01", system="cs")) if not s.prereq][0]
    clk = clock.RealClock()
    env = dict(env, _clock=clk, _catalog=cat, targets={"os_logs": "a", "os_spans": "b", "os_qlogs": "c"})
    ad = str(tmp_path / "u")
    os.makedirs(ad)
    ctx = UnitCtx(run=RunDir(str(tmp_path), "x"), plan=plan, cat=cat, env=env, step=st, system="cs", unit="u", ad=ad,
                  clock=clk, rq=Requests())
    be = ctx.backend("cs")
    items = [Item(t=0.01 * k, qid="Q7", lit=dict(t0="2026-01-07 23:00:00", t1="2026-01-08 00:00:00", os_logs="a"),
                  step="s", purpose="sweep", i=k) for k in range(90)]
    info = run_open_loop_mp(ctx, be, items, 5.0, 32, 1.0, 3)
    assert info["procs"] == 3 and info["completed"] == 90 and len(ctx.rq.rows) == 90
    rows = ctx.rq.rows
    assert sorted(r["iter"] for r in rows) == list(range(90))
    lag = sorted((r["t_start_ns"] - r["t_sched_ns"]) / 1e6 for r in rows)
    assert lag[int(0.9 * len(lag))] < 20.0
    # the merged records sit on this process's clock: scheduled times span the 0.9 s schedule
    span = (max(r["t_sched_ns"] for r in rows) - min(r["t_sched_ns"] for r in rows)) / 1e9
    assert 0.8 < span < 1.0 and abs(min(r["t_sched_ns"] for r in rows) - time.monotonic_ns()) < 60e9


def _st(name, rate, p99, err=0.0, lag=0.5, cpu=None, ccpu=10.0, ach=None):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate if ach is None else ach, "p99_ms": p99,
            "error_rate": err, "lag_p99_ms": lag, "sys_cpu_pct": cpu, "client_cpu_pct": ccpu}


def test_saturation_verdict():
    steps = [_st("a", 100, 200), _st("b", 200, 400), _st("c", 300, 3000, cpu=91)]
    v = verdict(steps, "b", 1000, 0.001, 5)
    assert v["saturated"] and v["stop_reason"] == "slo,cpu" and v["step_above"] == "c"
    v = verdict([_st("a", 100, 200), _st("b", 200, 400), _st("c", 300, 3000, lag=40)], "b", 1000, 0.001, 5)
    assert not v["saturated"] and v["label"] == "not saturated: client limit"
    v = verdict([_st("a", 100, 200), _st("b", 200, 400)], "b", 1000, 0.001, 5)
    assert not v["saturated"] and "no step above" in v["label"]
    v = verdict([_st("a", 100, 200), _st("b", 200, 300, ccpu=80)], "a", 1000, 0.001, 5)
    assert v["label"] == "not saturated: client limit"
    v = verdict([_st("a", 100, 200), _st("b", 200, 300, ach=150)], "a", 1000, 0.001, 5)
    assert v["saturated"] and v["stop_reason"] == "throughput"
    # every in-flight slot taken and the search queue full: the lag is backpressure
    hi = dict(_st("p5", 1600, 19820, lag=7588, cpu=72.9, ccpu=4.4), max_inflight=1034, inflight_cap=1034,
              os_search_queue_max=926, os_search_rejected=0)
    v = verdict([_st("p4", 800, 169, cpu=75.9), hi], "p4", 1000, 0.01, 5)
    assert v["saturated"] and v["stop_reason"] == "slo,thread_pool,backpressure" and v["step_above_inflight_cap_hit"]
    assert v["backpressure"]["note"] == "cap full: system backpressure"
    v = verdict([_st("p4", 800, 169), dict(hi, max_inflight=500)], "p4", 1000, 0.01, 5)
    assert v["label"] == "not saturated: client limit"


@pytest.fixture(scope="module")
def quick_runs(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("truns"))
    only = "TC-ING-01,TC-STO-01,TC-SER-01,TC-CON-01,TC-CON-03,SAT-PROBE,TC-CON-05,TC-HOLD-01,TC-PEAK-01"
    rc = cli.main(["run", "--plan", QUICK, "--tier", "S", "--round-index", "1", "--only", only, "--env", "fake",
                   "--runs", runs, "--run-id", "q1"])
    return runs, rc


def _res(runs, run, unit):
    rd = RunDir(runs, run)
    return read_json(os.path.join(rd.attempt_dir(unit), "result.json")), rd


def test_throughput_units_run_with_evidence(quick_runs):
    runs, rc = quick_runs
    st = RunDir(runs, "q1").state()
    assert rc == 0, st.get("halted")
    bad = [(s["key"], s["status"], s.get("units_result")) for s in st["steps"] if s["status"] != "done"]
    assert not bad, bad
    pr, _ = _res(runs, "q1", "r1-SAT-PROBE-cs")
    assert pr["steps"] and pr["saturation"]["label"] and "procs" in pr["steps"][0]
    c5, _ = _res(runs, "q1", "r1-TC-CON-05-os")
    lv = c5["levels"]["50"]
    assert lv["ingest_rows_s"] > 0 and lv["steps"][0]["step"].startswith("L50-") and "saturation" in lv
    assert c5["frontier"]["50"] is not None and lv["scratch"]["os_logs"].endswith("-tp50")
    ho, _ = _res(runs, "q1", "r1-TC-HOLD-01-cs")
    h = ho["holds"]["TC-CON-01"]
    assert h["knee_rps"] > 0 and h["steps"][0]["windows"] and h["label"] and "saturation" in h
    # the fake draws each query's latency from its id, so which system it saturates first at the quick rates
    # depends on the catalog ids; each peak unit records its steps and stop, and at least one carries load
    peaks = [_res(runs, "q1", "r1-TC-PEAK-01-%s" % s)[0]["peaks"]["TC-CON-01"] for s in ("os", "cs")]
    assert all(1 <= len(p["steps"]) <= 2 and p["stop"] for p in peaks)
    assert max(p["peak"]["achieved_rps"] for p in peaks) > 0
    sw, _ = _res(runs, "q1", "r1-TC-CON-01-os")
    assert sw["saturation"]["label"] and "stop_reason" in sw and "t0_wall" in sw["steps"][0]
    rd = RunDir(runs, "q1")
    gates = {g["gate"] for g in read_json(os.path.join(rd.attempt_dir("r1-TC-HOLD-01-cs"), "gates.json"))}
    assert "G-06" in gates
    html = open(os.path.join(runs, "q1", "report", "index.html")).read()
    html = re.sub(r'<a class="xref[^"]*" href="#[^"]*">([^<]*)</a>', r"\1", html)          # ids are links to their explanations
    assert "Quick mode:</b> Sweeps, holds and peaks labelled" in html and "ingest shortfall" in html
    for a in ('id="throughput"', "Saturation probe (SAT-PROBE)", "Read rate under ingest (TC-CON-05)",
              "Hold at the knee (TC-HOLD-01)", "SLO-free peak (TC-PEAK-01)", "why the sweep stopped"):
        assert a in html, a


def test_post_plan_run_reads_the_round_results(quick_runs):
    runs, _ = quick_runs
    rc = cli.main(["run", "--plan", QUICK, "--tier", "S", "--round-index", "1", "--only",
                   "TC-HOLD-01,TC-PEAK-01", "--reuse-load", "--results-from", "q1", "--env", "fake", "--runs", runs,
                   "--run-id", "q1-tp"])
    assert rc == 0
    ho, _ = _res(runs, "q1-tp", "r1-TC-HOLD-01-os")
    src, _ = _res(runs, "q1", "r1-TC-CON-01-os")
    assert ho["holds"]["TC-CON-01"]["knee_rps"] == pytest.approx(
        next(s["offered_rps"] for s in src["steps"] if s["step"] == src["reading"]["best"]["step"]))
    st = RunDir(runs, "q1-tp").state()
    assert not any(s["test"] == "LOAD" for s in st["steps"])


def test_throughput_plan_loads():
    plan, _ = cli.load_plan(THRU)
    ids = [t.id for t in plan.tests]
    assert ids == ["SAT-PROBE", "TC-CON-05", "TC-HOLD-01", "TC-PEAK-01"]
    keys = [s.key for s in build_steps(plan, Selection.from_args(round_index=2, reuse_load=True))]
    assert keys[-4:] == ["r2-SAT-PROBE", "r2-TC-CON-05", "r2-TC-HOLD-01", "r2-TC-PEAK-01"]


def test_spec_post_plan_applies_to_scored_round_kinds():
    from obench.campaign.spec import load_spec
    sp = load_spec(os.path.join(os.path.dirname(__file__), "fixtures", "campaigns", "headline-v1.yaml"))
    by = {j.id: j for j in sp.jobs}
    for jid in ("repro", "t1-r1", "t1-r2"):
        assert by[jid].post_plan == "plans/throughput.yaml", jid
    # D-78: the T0 rounds run the reduced M-core plan, which holds its throughput tests itself; D-79: their post-plan
    # reruns those tests with the knee search, gated by an operator signal, and their stacks stay
    for jid in ("rehearsal", "sweep", "tune"):
        assert by[jid].post_plan is None, jid
    for jid in ("t0-r1", "t0-r2", "t0-r3"):
        assert by[jid].post_plan == "plans/m-core-q-d80.yaml" and not by[jid].teardown, jid
        assert by[jid].params == {"post_plan_signal": "d80-go-" + jid, "post_plan_code": True}
    assert by["t0-r2"].plan == "plans/m-core-q.yaml" and by["t0-r2"].estimate_h == 7 + 4
    assert by["t1-r1"].estimate_h == 14 + 4
    assert json.dumps(sp.doc["post_plan"])


def test_a_one_process_step_on_a_real_clock_runs_in_a_worker():
    """The conductor runs the other system's unit in a thread of its own process; a schedule that shares that
    interpreter stops when the other unit's post-processing holds the lock (an idle client read as a client limit).
    So on a real clock every step, one process included, runs in worker processes; only the simulation runs here."""
    from types import SimpleNamespace
    from obench.drivers.olproc import in_process
    real, virt = SimpleNamespace(virtual=False), SimpleNamespace(virtual=True)
    items = [object()]
    assert not in_process(SimpleNamespace(clock=real, params={}), items, 1)
    assert not in_process(SimpleNamespace(clock=real, params={}), items, 3)
    assert not in_process(SimpleNamespace(clock=real), items, 1)                  # no params at all
    assert in_process(SimpleNamespace(clock=real, params={"driver_in_process": True}), items, 1)
    assert not in_process(SimpleNamespace(clock=real, params={"driver_in_process": True}), items, 2)
    assert in_process(SimpleNamespace(clock=virt, params={}), items, 4)
    assert in_process(SimpleNamespace(clock=real, params={}), [], 1)

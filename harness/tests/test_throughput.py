# SPDX-License-Identifier: Apache-2.0
"""Throughput: one fake round of the quick plan read back by the post-plan step, an open loop in several processes,
and the saturation verdict with its shortfall cause."""
import inspect
import os
import time

import pytest

from obench import catalog, cli, clock
from obench.backends import fake
from obench.drivers.common import Item, UnitCtx
from obench.drivers.olproc import procs_for, run_open_loop_mp, split
from obench.rundir import Requests, RunDir, read_json
from obench.saturation import verdict
from obench.select import Selection, build_steps


# ---------------------------------------- throughput
QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


def case_shortfall_cause():
    from obench.drivers.throughput import shortfall_cause
    base = {"procs": 15, "inflight_per_sender": 4, "late_batches": 0, "errors": 0, "rejected": 0}
    assert shortfall_cause(dict(base, slot_waits=0), []) is None
    c = shortfall_cause(dict(base, slot_waits=40, sender_cpu_pct_mean=25.0), ["L50-100%"])
    assert c["by_rule"] and c["cause"].startswith("system: every in-flight")
    c = shortfall_cause(dict(base, slot_waits=0, sender_cpu_pct_mean=85.0), ["L50-100%"])
    assert not c["by_rule"] and c["cause"].startswith("harness: sender CPU")
    c = shortfall_cause(dict(base, slot_waits=0, sender_cpu_pct_mean=20.0, late_batches=3), ["x"])
    assert not c["by_rule"] and "late" in c["cause"]


def case_procs_for_and_split():
    assert procs_for(100, {}) == 1 and procs_for(151, {}) == 2 and procs_for(10000, {}) == 48
    assert procs_for(900, {"procs": 3}) == 3 and procs_for(900, {"per_proc_rps": 300, "max_procs": 2}) == 2
    items = list(range(10))
    assert split(items, 3) == [[0, 3, 6, 9], [1, 4, 7], [2, 5, 8]]


def case_open_loop_in_several_processes(tmp_path):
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


def case_saturation_verdict():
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


def case_post_plan_run_reads_the_round_results(quick_runs):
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


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_the_post_plan_step_reads_the_round_results(tmp_path, quick_runs):
    _cases(tmp_path,
           case_post_plan_run_reads_the_round_results,
           quick_runs=quick_runs)


def test_an_open_loop_runs_in_several_processes(tmp_path):
    _cases(tmp_path,
           case_open_loop_in_several_processes)


def test_the_saturation_verdict_and_the_shortfall_cause(tmp_path):
    _cases(tmp_path,
           case_saturation_verdict,
           case_shortfall_cause,
           case_procs_for_and_split)

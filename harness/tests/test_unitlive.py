# SPDX-License-Identifier: Apache-2.0
"""progress.json counters (obench.unitlive): open-loop and serial drivers, loaders, the client sampler, a unit on
the other client (live.json) and the progress writer."""
import json
import os
import threading
import time
from pathlib import Path

from obench import catalog, cli, clock
from obench.backends import fake
from obench.drivers.common import Item, UnitCtx, run_open_loop, serial_pass
from obench.rundir import Requests, RunDir
from obench.select import Selection, build_steps
from obench.unitlive import FIELDS, LiveWriter, UnitLive

SMOKE = os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml")


def _ctx(env, clk, test="TC-CON-01"):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    st = [s for s in build_steps(plan, Selection.from_args(only=test, system="cs")) if not s.prereq][0]
    env = dict(env, _clock=clk, _catalog=cat, targets={"os_logs": "a", "os_spans": "b", "os_qlogs": "c"})
    rq = Requests()
    return UnitCtx(run=RunDir("/tmp", "x"), plan=plan, cat=cat, env=env, step=st, system="cs", unit="u", ad="/tmp",
                   clock=clk, rq=rq, live=UnitLive(rq, clk, "/tmp"))


def test_open_loop_counters_while_running():
    env = fake.fake_env()
    env["fake"] = {"latency_scale": {"cs": 0.01}}
    clk = clock.RealClock()
    ctx = _ctx(env, clk)
    be = ctx.backend("cs")
    items = [Item(t=0.02 * k, qid="Q7", lit=dict(t0="2026-01-07 23:00:00", t1="2026-01-08 00:00:00", os_logs="a"),
                  step="s") for k in range(60)]
    th = threading.Thread(target=run_open_loop, args=(ctx, be, items, 5.0, 32, 1.3))
    th.start()
    time.sleep(0.6)
    mid = ctx.live.snapshot()
    th.join()
    end = ctx.live.snapshot()
    assert set(mid) == set(FIELDS)
    assert mid["requests_planned"] == 60 and 0 < mid["requests_done"] < 60
    assert mid["p50_ms_60s"] is not None and mid["p99_ms_60s"] >= mid["p50_ms_60s"] and mid["lag_p99_ms"] is not None
    assert end["requests_done"] == 60 and end["errors"] == 0 and mid["rows_done"] is None


def test_serial_counters_and_planned():
    clk = clock.VirtualClock()
    ctx = _ctx(fake.fake_env(), clk, "TC-SER-01")
    serial_pass(ctx, ctx.backend("cs"), ["Q7", "Q11"], {"warmup": 2, "min_iter": 3, "max_iter": 4, "max_s": 1,
                                                        "shuffle": False})
    c = ctx.live.snapshot()
    assert c["requests_planned"] == 2 * (2 + 4) and c["requests_done"] >= 2 * (2 + 3)
    assert c["p50_ms_60s"] is not None and c["p95_ms_60s"] is not None and c["lag_p99_ms"] is None


def test_load_counters_from_both_clients_records(tmp_path):
    lv = UnitLive(None, None, str(tmp_path))
    lv.load(1000)
    a, b = tmp_path / "load" / "client-cli-a", tmp_path / "load" / "client-cli-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    now = time.time()
    with open(a / "bulks-11.jsonl", "w") as f:
        f.write(json.dumps({"t": now - 5, "lat": 0.2, "docs": 100, "code": 200, "items_429": 2, "items_err": 1}) + "\n")
        f.write(json.dumps({"t": now - 4, "lat": 0.2, "docs": 100, "code": 429}) + "\n")
        f.write(json.dumps({"t": now - 3, "lat": 300, "docs": 100, "code": 0}) + "\n")
    (a / "cpu.jsonl").write_text(json.dumps({"t": now, "cpu_pct": 41.5}) + "\n")
    with open(b / "inserts.jsonl", "w") as f:
        f.write(json.dumps({"t": now - 2, "rows": 300, "status": 200,
                            "ambiguous": [{"outcome": "none"}, {"outcome": "applied"}]}) + "\n")
        f.write('{"t": %f, "rows": 5' % now)            # a partly written line is read next time
    c = lv.snapshot()
    assert c["rows_total"] == 1000 and c["rows_done"] == 97 + 300 and c["requests_done"] == 4
    assert c["retries"] == 2 + 1 + 1 and c["ambiguous"] == 1 + 2 and c["errors"] == 1
    assert c["rows_per_s_60s"] == round(397 / 60, 1) and c["client_cpu_pct"] == 41.5
    with open(b / "inserts.jsonl", "a") as f:
        f.write('0, "status": 200}\n')
    assert lv.snapshot()["rows_done"] == 397 + 50


def test_client_sampler_without_a_load():
    lv = UnitLive(Requests(), clock.RealClock(), None)
    time.sleep(0.2)
    v = lv.snapshot()["client_cpu_pct"]
    assert v is None or 0.0 <= v <= 100.0


def test_live_writer_for_a_unit_on_the_other_client(tmp_path):
    lv = UnitLive(None, None, str(tmp_path))
    lv.add_planned(7)
    with LiveWriter(lv, str(tmp_path / "live.json"), every_s=0.05):
        time.sleep(0.3)
    d = json.loads((tmp_path / "live.json").read_text())
    assert d["requests_planned"] == 7 and d["written_at"]


def test_progress_writer_reads_the_running_unit(tmp_path):
    from obench.conductor import ProgressWriter
    rq = Requests()
    lv = UnitLive(rq, clock.RealClock(), str(tmp_path))
    lv.add_planned(3)

    class C:
        lock = threading.Lock()
        running = {"r1-TC-CON-01-os": {"started": "2026-11-08T00:00:00Z", "t0": time.time(), "budget_s": 120,
                                       "step": "r1-TC-CON-01", "rq": rq, "live": lv, "remote_host": None,
                                       "ad": str(tmp_path)}}
        run = RunDir(str(tmp_path), "rq1")
        env = {}
    os.makedirs(C.run.path)
    ProgressWriter(C).write()
    d = json.loads(Path(C.run.p("progress.json")).read_text())
    assert d["counters"]["requests_planned"] == 3 and d["counters"]["requests_done"] == 0
    assert d["counters_source"] == "local"


def test_an_applied_ambiguous_bulk_counts_as_rows_and_as_ambiguous(tmp_path):
    lv = UnitLive(None, None, str(tmp_path))
    lv.load(1000)
    a = tmp_path / "load" / "client-cli-a"
    a.mkdir(parents=True)
    with open(a / "bulks-11.jsonl", "w") as f:       # a 504 whose documents the index held (D-69)
        f.write(json.dumps({"t": time.time(), "lat": 60, "docs": 100, "code": 200, "ambiguous_code": 504,
                            "items_429": 0, "items_err": 0}) + "\n")
    c = lv.snapshot()
    assert c["rows_done"] == 100 and c["ambiguous"] == 1 and c["errors"] == 0

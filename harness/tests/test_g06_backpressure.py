# SPDX-License-Identifier: Apache-2.0
"""D-76: G-06 on a step whose in-flight cap was full judges the driver's own scheduling lag and the client CPU; the
wait for a free slot is system backpressure, kept as saturation evidence (gates, saturation verdict, driver step
stats, report)."""
import json
import os
import re
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import catalog, cli, gates
from obench.backends.base import Result
from obench.drivers.load import slot_stats
from obench.rundir import Requests, write_json
from obench.saturation import verdict

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


def _res(start, end):
    return Result(status="ok", t_start_ns=start, t_end_ns=end, columns=[], rows=None, n_rows=0, n_bytes=0)


def _unit(ad, steps, lateness_ms, client_cpu=5.0, best=None):
    """One open-loop unit: per step 200 requests, sent up to `lateness_ms[step]` after their scheduled time."""
    rq = Requests()
    for st in steps:
        for i in range(200):
            t = 1_000_000_000 + i * 1_000_000
            late = int(lateness_ms[st["step"]] * 1e6 * (i + 1) / 200)
            rq.add(_res(t + late, t + late + 5_000_000), qid="S1", query_id="q%d" % i, purpose="hot",
                   step=st["step"], t_sched_ns=t)
    rq.write(os.path.join(ad, "requests.parquet"))
    order = [s["step"] for s in steps]
    write_json(os.path.join(ad, "result.json"), {"steps": steps, "step_order": order, "lateness_limit_ms": 5.0,
                                                 "reading": {"best": {"step": best or order[-1]}}})
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    pq.write_table(pa.table({"cpu_pct": [client_cpu] * 20}), os.path.join(ad, "telemetry", "client-a.parquet"))


def _g06(ad, typ="sweep"):
    return next(x for x in gates.evaluate(ad, {"type": typ}) if x["gate"] == "G-06")


def _full(step, driver_lag, cap=256, slot_p99=431.0):
    return {"step": step, "inflight_cap": cap, "max_inflight": cap, "inflight_cap_full": True,
            "lag_p99_ms": driver_lag, "slot_wait_p50_ms": 40.0, "slot_wait_p95_ms": 300.0,
            "slot_wait_p99_ms": slot_p99, "slot_waited_pct": 62.5}


def _sat_steps(ad, rates, p99s, **extra):
    steps = json.load(open(os.path.join(ad, "result.json")))["steps"]
    return [dict(s, offered_rps=r, achieved_rps=r * 0.99, p99_ms=p, error_rate=0.0, client_cpu_pct=5.0, **extra)
            for s, r, p in zip(steps, rates, p99s)]


def test_a_cap_full_idle_client_passes_and_is_backpressure(tmp_path):
    ad = str(tmp_path)
    _unit(ad, [{"step": "100%", "inflight_cap": 256, "max_inflight": 90, "lag_p99_ms": 0.4}, _full("150%", 0.6)],
          {"100%": 0.5, "150%": 431.0})
    r = _g06(ad)
    assert r["status"] == "pass"
    b = r["values"]["backpressure"]["150%"]
    assert b["note"] == "cap full: system backpressure" and b["inflight_cap"] == 256
    assert b["slot_wait_p99_ms"] == 431.0 and b["slot_waited_pct"] == 62.5 and b["request_lag_p99_ms"] > 400
    assert r["values"]["lag_p99_ms"]["150%"] == 0.6 and "cap full: system backpressure" in r["detail"]
    v = verdict(_sat_steps(ad, (200, 300), (400.0, 900.0)), "150%", 2000, 0.001, 5)
    assert v["saturated"] and "backpressure" in v["label"] and v["backpressure"]["slot_wait_p99_ms"] == 431.0


def test_b_cap_full_but_client_lag_or_cpu_breach_fails(tmp_path):
    ad = str(tmp_path / "lag")
    os.makedirs(ad)
    _unit(ad, [_full("150%", 12.0)], {"150%": 431.0})
    r = _g06(ad)
    assert r["status"] == "fail" and r["values"]["lag_p99_ms"]["150%"] == 12.0
    v = verdict(_sat_steps(ad, (300,), (900.0,)), "150%", 2000, 0.001, 5)
    assert not v["saturated"]                     # the reading step's own client was late: no backpressure claim
    ad = str(tmp_path / "cpu")
    os.makedirs(ad)
    _unit(ad, [_full("150%", 0.6)], {"150%": 431.0}, client_cpu=85.0)
    assert _g06(ad)["status"] == "fail"


def test_c_cap_not_full_is_unchanged(tmp_path):
    ad = str(tmp_path / "late")
    os.makedirs(ad)
    st = {"step": "150%", "inflight_cap": 256, "max_inflight": 200, "inflight_cap_full": False, "lag_p99_ms": 0.6}
    _unit(ad, [st], {"150%": 431.0})
    r = _g06(ad)
    assert r["status"] == "fail" and "backpressure" not in r["values"] and r["values"]["lag_p99_ms"]["150%"] > 400
    v = verdict(_sat_steps(ad, (300,), (900.0,)), "150%", 2000, 0.001, 5)
    assert not v["saturated"] and "no step above" in v["label"]
    ad = str(tmp_path / "ok")
    os.makedirs(ad)
    _unit(ad, [dict(st, step="100%")], {"100%": 1.0})
    r = _g06(ad)
    assert r["status"] == "pass" and r["detail"] == "" and "backpressure" not in r["values"]


def test_d_replay_fresh_stack_tc_con_02_os(tmp_path):
    """The shape of the evidence of an XS TC-CON-02-os unit on a freshly deployed stack: the top step reached its
    in-flight cap with p99 under the SLO, a request lag far over the lateness limit (the slot wait), a driver lag well
    under it, an idle client, and a busy system with a deep search queue. G-06 failed such a step before D-76; now it
    passes and the reading is saturated."""
    ad = str(tmp_path)
    lo = [{"step": "%d%%" % p, "inflight_cap": 256, "max_inflight": m, "inflight_cap_full": False, "lag_p99_ms": 0.4}
          for p, m in ((25, 12), (100, 70))]
    _unit(ad, lo + [_full("150%", 0.68)], {"25%": 0.5, "100%": 0.9, "150%": 431.0})
    r = _g06(ad)
    assert r["status"] == "pass" and list(r["values"]["backpressure"]) == ["150%"]
    steps = _sat_steps(ad, (50, 200, 300), (40.0, 210.0, 1842.0), os_search_rejected=0)
    for s, (cpu, q) in zip(steps, ((10.0, 3), (61.0, 40), (93.0, 216))):
        s.update(sys_cpu_pct=cpu, os_search_queue_max=q)
    v = verdict(steps, "150%", 2000, 0.001, 5)
    assert v["saturated"] and v["label"].startswith("saturated: backpressure")


def test_slot_stats_from_driver_info():
    s = slot_stats({"inflight_cap": 4, "max_inflight": 4, "procs_at_cap": 1, "slot_wait_ms": [0, 0, 10, 30]})
    assert s["inflight_cap_full"] and s["slot_waited_pct"] == 50.0 and s["slot_wait_p99_ms"] > 29
    assert not slot_stats({"inflight_cap": 8, "max_inflight": 8, "procs_at_cap": 0})["inflight_cap_full"]
    assert slot_stats({"inflight_cap": 8, "max_inflight": 8})["inflight_cap_full"]   # evidence without per-process


@pytest.fixture(scope="module")
def bp_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("bpruns"))
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only", "TC-SER-01,TC-CON-01",
                     "--env", "fake", "--runs", runs, "--run-id", "bp"]) == 0
    ad = Path(runs) / "bp" / "r1-TC-CON-01-os" / "a1"
    r = json.loads((ad / "result.json").read_text())
    for st in r["steps"]:                 # every slot taken on every step, with an idle client
        st.update(_full(st["step"], 0.5, cap=st.get("inflight_cap") or 256))
    (ad / "result.json").write_text(json.dumps(r))
    return runs


def test_report_shows_the_g06_rule_and_backpressure_steps(bp_run, tmp_path):
    from obench.report.build import build
    from obench.report.merge import merge
    md = str(tmp_path / "merged")
    merge(md, "XS", [{"id": "xs-g0", "stack": "A", "conductor_run": "bp", "run_dir": os.path.join(bp_run, "bp")}],
          plan_path=QUICK)
    out = build(md, str(tmp_path / "rep"))
    html = Path(out).read_text() if os.path.isfile(out) else (Path(out) / "index.html").read_text()
    html = re.sub(r'<a class="xref[^"]*" href="#[^"]*">([^<]*)</a>', r"\1", html)          # ids are links to their explanations
    assert "Validity gate G-06 and the backpressure rule" in html and "Backpressure rule (D-76)" in html
    assert "Steps with the in-flight cap full (G-06, D-76)" in html
    assert html.count("cap full: system backpressure") >= 2       # drill-in rows and the saturation reason
    assert "ms))" not in html and "; <span class=\"note\">cap full: system backpressure at " in html
    res = json.loads((Path(md) / "r1-TC-CON-01-os" / "a1" / "result.json").read_text())
    assert "backpressure" in res["saturation"]["label"]


def test_d_knee_repeats_sharing_a_name_judge_the_driver_lag_when_any_repeat_was_cap_full(tmp_path):
    """The knee step and its repeats share one name and their requests; one repeat had every in-flight slot taken,
    so the step's request lag holds that slot wait. G-06 judges the step by its records' largest driver lag."""
    ad = str(tmp_path)
    free = {"step": "17%", "inflight_cap": 256, "max_inflight": 200, "inflight_cap_full": False, "lag_p99_ms": 0.34}
    _unit(ad, [free, dict(_full("17%", 0.35), repeat=1), dict(free, repeat=2)], {"17%": 6.0}, best="17%")
    r = _g06(ad)
    assert r["status"] == "pass", r
    assert r["values"]["lag_p99_ms"]["17%"] == 0.35 and "17%" in r["values"]["backpressure"]
    ad2 = str(tmp_path / "late")
    os.makedirs(ad2)
    _unit(ad2, [free, dict(free, repeat=1)], {"17%": 6.0}, best="17%")
    assert _g06(ad2)["status"] == "fail"                 # no repeat was cap-full: the request lag is judged

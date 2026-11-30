# SPDX-License-Identifier: Apache-2.0
"""Saturation, knee and hold readings (D-77, D-79/D-80, D-84, D-90), their offline re-derivation and the reruns
of stalled steps."""
import hashlib
import json
import os
import re
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import driver_pause, rederive_d77, rederive_d77 as R, rederive_g06, saturation
from obench.backends.base import Result
from obench.drivers import load, throughput
from obench.drivers.load import knee_reading, rerun_above
from obench.report import readings, readings_html
from obench.rundir import Requests, write_json
from obench.saturation import HOLD_NA, d77_failures, verdict


S = 1_000_000_000
MS = 1_000_000


SLO, ERR, LAT = 1000.0, 0.001, 5.0


def _proc_rows(step, rate, seconds, procs=2, stall=None, warmup_s=5.0, jitter_ms=0.0, svc_ms=20.0, client="cli-b"):
    """Open-loop requests of one step dealt round robin to `procs` driver processes on one client, each at `rate`
    req/s, sent 0.2 ms after their due time (plus a repeating jitter up to `jitter_ms`). stall=(proc, at_s, len_s):
    that process sends nothing from `at_s` (seconds into the measured period) for `len_s`; the requests due then go
    out when it ends. Service time `svc_ms`."""
    out = []
    n = int(rate * (seconds + warmup_s))
    for k in range(procs):
        for i in range(n):
            rel = i / rate + k / (rate * procs) - warmup_s
            due = int((rel + warmup_s) * S)
            sent = due + int(0.2 * MS) + int(((i * 7919) % 100) / 100.0 * jitter_ms * MS)
            if stall and k == stall[0] and stall[1] <= rel < stall[1] + stall[2]:
                sent = max(sent, int((stall[1] + stall[2] + warmup_s) * S))
            out.append({"step": step, "purpose": "warmup" if rel < 0 else "sweep", "stream": "mix", "status": "ok",
                        "t_sched_ns": due, "t_start_ns": sent, "t_end_ns": sent + int(svc_ms * MS),
                        "latency_ms": svc_ms, "latency_corr_ms": svc_ms + (sent - due) / MS, "client": client,
                        "proc": k})
    return out


# ------------------------------------------------------------------------------------------------ (a) verdict
def _steps(lag_above=0.4, p99_above=2030.0, stall=None, cap_full=False):
    good = {"offered_rps": 100.0, "achieved_rps": 100.0, "p99_ms": 90.0, "error_rate": 0.0, "inflight_cap": 1000,
            "inflight_cap_full": False, "max_inflight": 10, "lag_p99_ms": 0.3, "client_cpu_pct": 6.0,
            "sys_cpu_pct": 80.0, "procs": 2}
    above = dict(good, step="10%", offered_rps=110.0, achieved_rps=104.0, p99_ms=p99_above, max_inflight=90,
                 lag_p99_ms=lag_above, client_cpu_pct=15.0, sys_cpu_pct=95.4, inflight_cap_full=cap_full)
    if stall:
        above["driver_stall"] = stall
    return [dict(good, step="9%"), above]


def _stall_rec(start_s=30.0):
    return {"rule": "D-108", "stalls": 1, "processes": ["cli-b/p1"], "windows": [
        {"client": "cli-b", "proc": 1, "start_s": start_s, "end_s": start_s + 1.2, "late": 120, "lag_max_ms": 1200.0,
         "lag_p50_ms": 600.0, "inflight": 9}], "late_in_stalls": 120, "measured": 19800, "lag_max_ms": 1200.0}


# ------------------------------------------------------------------------------------------------ (b) rerun
class _Clock:
    def __init__(self):
        self.t = 0

    def now_ns(self):
        return self.t


def _runner(results):
    """run_step that returns the given step records in turn (each 240 s of clock)."""
    calls, ctx = [], SimpleNamespace(clock=_Clock())

    def one(rate, name):
        calls.append((name, rate))
        ctx.clock.t += 240 * S
        return dict(results[len(calls) - 1], step=name, offered_rps=rate)
    return ctx, one, calls


def _rec(p99, lag, cap=False, stall=None):
    r = {"achieved_rps": 104.0, "p99_ms": p99, "error_rate": 0.0, "inflight_cap": 1000, "inflight_cap_full": cap,
         "max_inflight": 90, "lag_p99_ms": lag, "client_cpu_pct": 15.0, "sys_cpu_pct": 95.0, "procs": 2}
    if stall:
        r["driver_stall"] = stall
    return r


def _sweep(steps):
    return {"steps": steps, "reading": knee_reading(steps, SLO, ERR, LAT), "slo_p99_ms": SLO}


def _ramp_rec(**kw):
    """The sweep's ramp record after it stopped at the top step as a client limit."""
    return dict({"extra_steps": [], "factor": 1.5, "max_steps": 12, "max_s": 5400.0, "max_rps": 7200.0,
                 "stop": "client limit", "at": "10%", "lag_p99_ms": 37.0, "extra_s": 0.0}, **kw)


def test_a_rerun_that_becomes_the_knee_at_the_top_resumes_the_ramp():
    steps, order = _steps(lag_above=37.0), ["9%", "10%"]           # no step above 10%
    good, sat_ = dict(_rec(500.0, 0.3), achieved_rps=165.0), _rec(2100.0, 0.4)
    ctx, run, calls = _runner([_rec(500.0, 0.3)] * 3 + [good, sat_, good, good])
    rp = _ramp_rec()
    rr = rerun_above(ctx, {"knee_repeats": 3}, steps, order, run, SLO, ERR,
                     repeat_step=lambda rate, name, k: run(rate, name), ramp_rec=rp)
    assert [c[0] for c in calls] == ["10%-rerun"] * 3 + ["x1", "x2", "x1", "x1"]
    assert [c[1] for c in calls[3:5]] == [165.0, 247.5] and order == ["9%", "10%", "10%-rerun", "x1", "x2"]
    assert rp["stop"] == "saturated" and rp["saturated_at"] == "x2" and "at" not in rp
    assert rp["resumed_after"] == ["10%-rerun"] and [x["step"] for x in rp["extra_steps"]] == ["x1", "x2"]
    assert rp["extra_s"] == 480.0 and rp["repeats_extra_s"] == 480.0 and len(rr) == 1
    assert knee_reading(steps, SLO, ERR, LAT)["best"]["step"] == "x1"
    sat = saturation.verdict(steps, "x1", SLO, ERR, LAT)
    assert sat["saturated"] and sat["step_above"] == "x2"
    assert not d77_failures("sweep", dict(_sweep(steps), saturation=sat))


def test_report_and_mission_control_label_the_rerun_and_the_stall():
    from obench.mc.publish import sweep_view
    from obench.report import viz
    steps = _steps(stall=_stall_rec())
    steps[1].update(superseded=True, attempt=1, rerun_by="10%-rerun", search="climb")
    steps.append(dict(_rec(2100.0, 0.4), step="10%-rerun", offered_rps=110.0, rerun_of="10%", attempt=2,
                      rerun_reason="driver stall (...)", search="climb"))
    kinds = {p["step"]: p["search"] for p in viz.sweep_points({"steps": steps})}
    assert kinds["10%"] == "climb; attempt 1, replaced by its rerun 10%-rerun; not measured: driver stall"
    assert kinds["10%-rerun"] == "climb; rerun of 10% (attempt 2)"
    v = sweep_view({"steps": steps})
    assert v["reruns"] == [{"step": "10%", "rerun_step": "10%-rerun", "reason": "driver stall (...)"}]
    assert v["not_measured"][0]["step"] == "10%" and v["last_step"]["rerun_of"] == "10%"


# ------------------------------------------------------------------------------------------------ re-judging
def _unit(root, rows, steps):
    run = root / "fs-t0-r1"
    ad = run / "r1-TC-CON-01-ch" / "a1"
    ad.mkdir(parents=True)
    sat = saturation.verdict(steps, "9%", SLO, ERR, LAT)
    res = {"status": "ok", "lateness_limit_ms": LAT, "slo_p99_ms": SLO, "max_error_rate": ERR, "steps": steps,
           "reading": {"best": {"step": "9%"}, "max_rate_at_slo": 100.0, "scored": bool(sat["saturated"])},
           "saturation": sat}
    if not sat["saturated"]:
        res["d77"] = {"failed": True, "reasons": [sat["label"]]}
    (ad / "result.json").write_text(json.dumps(res))
    (ad / "manifest.json").write_text(json.dumps({"type": "sweep", "test": "TC-CON-01", "system": "ch", "round": 1}))
    (ad / "gates.json").write_text("[]")
    pq.write_table(pa.Table.from_pylist(rows), str(ad / "requests.parquet"))
    (run / "r1-TC-CON-01-ch" / "manifest.json").write_text(json.dumps({"current": 1, "attempts": [
        {"attempt": 1, "status": "failed" if not sat["saturated"] else "done", "test": "TC-CON-01", "system": "ch",
         "round": 1, "gates_failed": [], "result_status": "ok"}]}))
    return run


def test_rederive_finds_a_stall_in_an_archive_with_process_records(tmp_path):
    rows = _proc_rows("10%", 110.0, 60, stall=(1, 30.0, 1.2))
    run = _unit(tmp_path, rows, _steps(lag_above=0.4))            # the run-time verdict: saturated
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["engine_status"] == "done" and rec["label"].startswith(driver_pause.STALL_LABEL)
    assert rec["status"] == "failed" and rec["changed"]           # not saturated fails the unit (D-77)
    assert rec["d77"] and rec["rules"] == ["D-108"] and rec["tag"] == "re-derived (D-108)"
    assert rec["stall_check"] == ["per process"] and any("driver stall" in n for n in rec["notes"])


# ------------------------------------------------------------------------------------------------ wiring
def test_the_merge_names_the_process_of_every_record(tmp_path, monkeypatch):
    # D-108: the merge names the driver process of every record; the worker files carry none
    from obench.drivers import olproc
    from obench.drivers.common import Item
    from obench.rundir import Requests

    class _Popen:
        stdin = SimpleNamespace(close=lambda: None)     # run_open_loop_mp closes each worker's stdin pipe

        def __init__(self, args, **kw):
            spec = json.load(open(args[-2]))
            mono = 10 * S
            rows = [{"step": it[5], "purpose": it[3], "stream": "mix", "status": "ok", "qid": it[1],
                     "query_id": "%s:%s:%s" % (it[1], it[3], it[4]), "t_sched_ns": mono + int(it[0] * S),
                     "t_start_ns": mono + int(it[0] * S) + 1000, "t_end_ns": mono + int(it[0] * S) + 20 * MS}
                    for it in spec["items"]]
            pq.write_table(pa.Table.from_pylist(rows), args[-1] + ".parquet")
            with open(args[-1], "w") as f:
                json.dump({"proc": spec["proc"], "mono_minus_wall_ns": 0, "max_inflight": 2, "inflight_cap": 8,
                           "sched_lag_ms": [0.1] * len(rows)}, f)

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(olproc.subprocess, "Popen", _Popen)
    ctx = SimpleNamespace(clock=SimpleNamespace(virtual=False), ad=str(tmp_path), env={"_local_client": "cli-a"},
                          params={"start_margin_s": 0}, unit="u", rq=Requests("cli-a"), live=None)
    items = [Item(t=i * 0.1, qid="Q1", lit={}, purpose="sweep", i=i, step="10%") for i in range(9)]
    info = olproc.run_open_loop_mp(ctx, SimpleNamespace(system="ch", lang="sql"), items, 30.0, 24, 1.0, 3)
    assert info["procs"] == 3 and len(ctx.rq.rows) == 9
    assert sorted((int(r["query_id"].split(":")[2]), r["proc"]) for r in ctx.rq.rows) == [(i, i % 3) for i in range(9)]


MIX_SLO, KNEE, ERR_D80_KNEE = 2000.0, 5000.0, 0.001


class _Clock_d80_knee:
    t = 0

    def now_ns(self):
        return self.t


def _step(name, rate, p99, err=0.0, cap=False):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": err,
            "lag_p99_ms": 0.3, "inflight_cap_full": cap, "client_cpu_pct": 5.0}


def _model(rate):
    """A synthetic mix whose slowest queries alone take about 2.2 s: p99 2,200 ms at low rates, rising with load and
    crossing 5 s between 10 and 20 req/s (at about 15 req/s)."""
    return 2200.0 + 2800.0 * (rate / 15.0) ** 3


def _ctx(prior=None, test_id="TC-CON-04"):
    mixes = {"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": MIX_SLO, "max_error_rate": ERR_D80_KNEE}},
             "M-SRE": {"weights": {"Q": 1.0}, "slo": {"p99_ms": 1000.0, "max_error_rate": ERR_D80_KNEE}}}
    return SimpleNamespace(clock=_Clock_d80_knee(), cat=SimpleNamespace(mixes=mixes), test_id=test_id, system="os",
                           prior_results=lambda tid, s: prior or [])


def _sweep_d80_knee(monkeypatch, p, prior=None, est=200.0):
    monkeypatch.setattr(load, "_one_step", lambda ctx, be, w, rate, q, rc, name, seed_salt="": _step(
        name, rate, _model(rate)))
    monkeypatch.setattr(load, "_capacity", lambda ctx, q, w: (est, "test"))
    return load.sweep_core(_ctx(prior), None, dict({"steps_pct": [10, 25, 40, 55, 70, 85, 100, 120, 150],
                                                    "lateness_ms": 5, "knee_repeats": 3}, **p), None)


def _src(monkeypatch):
    r = _sweep_d80_knee(monkeypatch, {"knee_p99_ms": 5000, "mix": "M-Q"})
    r["saturation"] = {"saturated": True, "label": "saturated: slo"}
    return r


def _unit_d80_knee(monkeypatch, src, params):
    clock = _Clock_d80_knee()
    rows = []

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        p99 = _model(rate)
        meas = float(p.get("measure_s", 180))
        n = max(1, int(rate * meas))
        for k in range(n):
            rows.append({"step": name, "purpose": "q", "t_sched_ns": clock.t + int(k * meas * 1e9 / n),
                         "status": "ok", "latency_corr_ms": p99, "latency_ms": p99})
        clock.t += int((meas + 60) * 1e9)
        return _step(name, rate, p99, cap=p99 > 10 * MIX_SLO)
    monkeypatch.setattr(throughput, "_one_step", one)
    return SimpleNamespace(clock=clock, params=params, backend=lambda: None, rctx=lambda: None, system="os",
                           scale=float, result_of=lambda tid, s: src, env={"kind": "fake"},
                           rq=SimpleNamespace(rows=rows), cat=_ctx().cat)


def test_peak_starts_at_the_first_saturated_step_of_the_5_s_sweep(monkeypatch):
    src = _src(monkeypatch)
    first = src["search"]["first_saturated_rps"]
    assert _model(first) > KNEE
    r = throughput.run_peak(_unit_d80_knee(monkeypatch, src, {"of": ["TC-CON-04"], "step_pct": 25, "max_steps": 4}))
    pk = r["peaks"]["TC-CON-04"]
    assert pk["start_rps"] == pytest.approx(first) and pk["steps"][0]["offered_rps"] == pytest.approx(first)
    assert pk["knee_target"]["knee_p99_ms"] == KNEE
    json.dumps(r)


MIX_SLO_D84_SECONDARY, KNEE_D84_SECONDARY, ERR_D84_SECONDARY = 2000.0, 10000.0, 0.001


# ---------------------------------------------------------------- merged report
def _unit_dir(run, unit, result, status="done", requests=None):
    d = run / unit / "a1"
    d.mkdir(parents=True)
    (run / unit / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": status}],
                                                          "current": 1}))
    (d / "result.json").write_text(json.dumps(result))
    if requests:
        import pyarrow as pa
        import pyarrow.parquet as pq
        pq.write_table(pa.Table.from_pylist(requests), str(d / "requests.parquet"))


def test_report_shows_the_2_s_primary_result_with_its_floor_and_the_10_s_secondary(tmp_path):
    from obench.report import mmix
    from obench.report.campaign import NOTES
    from obench.report.html import table
    main, sec = tmp_path / "rx-t0-r2", tmp_path / "rx-t0-r2-mm10"
    reqs = [{"qid": q, "purpose": p, "step": "1.25%", "status": "ok", "latency_corr_ms": ms}
            for q, ms in (("L4", 5300.0), ("L4", 5310.0), ("L4", 5290.0), ("A1", 900.0), ("S1", 40.0))
            for p in ("sweep",)] + [{"qid": "L4", "purpose": "warmup", "step": "1.25%", "status": "ok",
                                    "latency_corr_ms": 9000.0}]
    _unit_dir(main, "r2-TC-CON-03-os", {"slo_p99_ms": MIX_SLO_D84_SECONDARY, "reading": {"max_rate_at_slo": 0.0},
                                        "steps": [_step("10%", 14.0, 7100.0), _step("1.25%", 1.75, 5300.0)],
                                        "fail": "D-79 knee search: no step met every limit"}, status="invalid",
              requests=reqs)
    _unit_dir(main, "r2-TC-CON-03-ch", {"slo_p99_ms": MIX_SLO_D84_SECONDARY, "reading": {"max_rate_at_slo": 5.5},
                                        "steps": [_step("10%", 6.0, 2100.0)]})
    (sec / "run.json").parent.mkdir(parents=True)
    (sec / "run.json").write_text(json.dumps({"results_from": "rx-t0-r2"}))
    _unit_dir(sec, "r2-TC-CON-03S-os", {"slo_p99_ms": KNEE_D84_SECONDARY, "knee_target": {"knee_p99_ms": KNEE_D84_SECONDARY, "rule": "D-84"},
                                        "reading": {"max_rate_at_slo": 21.0},
                                        "search": {"first_saturated_step": "25%"},
                                        "saturation": {"label": "saturated: slo"},
                                        "secondary": {"label": "no step met p99 <= 2000 ms"}})
    _unit_dir(sec, "r2-TC-HOLD-01S-os", {"holds": {"TC-CON-03S": {"label": "held 21.0 req/s", "sustained_rps": 21.0}}})
    _unit_dir(sec, "r2-TC-PEAK-01S-os", {"peaks": {"TC-CON-03S": {"peak": {"achieved_rps": 33.0}, "stop": "slo"}}})
    rs = mmix.rows([str(main)], [str(sec)])
    by = {r["system"]: r for r in rs}
    os_ = by["OS-OPT"]
    assert os_["primary_status"] == "invalid" and os_["floor"]["over"] == ["L4"]
    assert os_["floor"]["slowest"][0]["p50_ms"] == 5300.0 and os_["floor"]["slowest"][0]["n"] == 3   # no warm-up
    assert os_["primary"].startswith("no rate meets p99 <= 2,000 ms; floor set by L4 (p50 5,300 ms")
    assert os_["secondary_knee_rps"] == 21.0 and os_["secondary_target_ms"] == KNEE_D84_SECONDARY
    assert os_["hold_sustained_rps"] == 21.0 and os_["peak_rps"] == 33.0
    assert by["CH"]["primary"] == "knee 5.5 req/s at p99 <= 2,000 ms" and by["CH"]["secondary_status"] is None
    key, title, html = mmix.section(rs, table)
    assert key == "mmix" and "D-84" in title and "added after round 2 was observed" in html
    assert "not the scored primary" in html and "floor set by L4" in html and "L4: 5300 / 5310 (3)" in html
    assert any(k == "D-84" and "not scored" in v for k, v in NOTES)
    assert mmix.section([], table) is None


# ---------------------------------------------------------------- Mission Control
def test_mission_control_eta_and_runs_include_the_secondary_post_plan():
    from obench.campaign import status as cs
    from obench.mc.publish import Publisher
    now = 1_800_000_000.0
    sec = {"rule": "D-84", "plan": "plans/mmix-secondary.yaml", "estimate_h": 2.0, "kinds": ["round", "repro"]}
    base = {"id": "t0-r1", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.5}
    js = {"phase": "running", "run_started": cs.iso(now - 3600) if hasattr(cs, "iso") else
          __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime(now - 3600))}
    # not started: + 2 h on the post-plan
    v = cs.add_secondary(dict(base), None, sec, now)
    t, basis = cs.eta(v, js, now, {})
    t0, _ = cs.eta(dict(base), js, now, {})
    assert v["post_plan_h"] == 7.5 and t - t0 == 2 * 3600 and "incl. 2.0 h D-84 secondary" in basis
    # running (stack leased 30 min ago): the job ends 2 h after the lease, whatever the plan estimate says
    lt = __import__("time").strftime("%Y-%m-%dT%H:%M:%SZ", __import__("time").gmtime(now - 1800))
    v = cs.add_secondary(dict(base), {"stage": "run", "leased": lt}, sec, now)
    t, basis = cs.eta(v, dict(js, phase="archiving"), now, {})
    assert t == now - 1800 + 7200 and basis.startswith("D-84 secondary post-plan running since")
    # ended: nothing added
    assert cs.add_secondary(dict(base), {"stage": "done"}, sec, now) == base
    # the run list shows the secondary run after the engine's post-plan, and it is the current one while it runs
    jst = {"conductor_run": "x-tp", "main_conductor_run": "x", "post": {"run": "x-tp", "plan": "plans/throughput.yaml"},
           "_secondary": dict(sec, stage="run", run="x-mm10")}
    cr = Publisher.job_cruns("t0-r1", jst, {})
    assert [c[0] for c in cr] == ["x", "x-tp", "x-mm10"] and cr[2][2]["current"] and not cr[1][2]["current"]
    assert "secondary post-plan mmix-secondary.yaml (D-84)" == cr[2][1]
    jst["_secondary"]["stage"] = "wait"
    assert [c[0] for c in Publisher.job_cruns("t0-r1", jst, {})] == ["x", "x-tp"]


T0 = 1_800_000_000.0


def _unit_d89_ingest_cpu(ad, host_pct, sender_cpu_s, vcpus=32, levels=("50",), with_log=False, client="cli-a", seconds=600.0):
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    rq = Requests()
    lv = {}
    for k, name in enumerate(levels):
        t0 = T0 + k * 1000
        steps = [{"step": "L%s-10%%" % name, "t0_wall": t0 + 60, "t1_wall": t0 + seconds, "lag_p99_ms": 0.4}]
        ing = {"cpu_s": sender_cpu_s, "seconds": seconds, "host_cpus": vcpus if with_log else None,
               "t0": t0, "t1": t0 + seconds}
        if with_log:
            ing["cpu_log"] = [[t0 + 10 * i, sender_cpu_s * i * 10 / seconds] for i in range(int(seconds / 10) + 1)]
        lv[name] = {"steps": steps, "ingest": ing}
        for i in range(100):
            t = int((t0 + 100 + i) * 1e9)
            rq.add(Result(status="ok", t_start_ns=t + 300_000, t_end_ns=t + 50_000_000, columns=[], rows=None, n_rows=0,
                          n_bytes=0), qid="S1", query_id="q%s-%d" % (name, i), purpose="sweep",
                   step="L%s-10%%" % name, t_sched_ns=t)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"levels": lv, "lateness_limit_ms": 5.0, "status": "ok",
                                                 "step_order": ["L%s-10%%" % n for n in levels],
                                                 "reading": {"best": None}})
    rows = [{"t": T0 + k * 1000 + i, "cpu_pct": host_pct} for k in range(len(levels)) for i in range(0, int(seconds), 2)]
    pq.write_table(pa.Table.from_pylist(rows), os.path.join(ad, "telemetry", "client-%s.parquet" % client))
    run = os.path.dirname(os.path.dirname(ad))
    write_json(os.path.join(run, "env.redacted.json"), {"clients": [{"name": "cli-a", "instance_type": "c7g.8xlarge"},
                                                                    {"name": "cli-b", "instance_type": "c7g.8xlarge"}]})
    man = {"type": "sweep_ingest", "client": client}
    write_json(os.path.join(ad, "manifest.json"), man)
    return man


def _attempts(unit_dir, atts):
    write_json(os.path.join(unit_dir, "manifest.json"), {"unit": os.path.basename(unit_dir), "current": atts[-1]["attempt"],
                                                         "attempts": atts})


def test_offline_rederivation_keeps_other_gates_and_writes_nothing_in_the_run(tmp_path):
    run = tmp_path / "run"
    u = run / "r1-TC-CON-05-ch"
    man = _unit_d89_ingest_cpu(str(u / "a1"), host_pct=80.0, sender_cpu_s=0.6 * 32 * 600)
    write_json(str(u / "a1" / "gates.json"), [{"gate": "G-06", "status": "fail", "blocking": True,
                                               "detail": "client CPU p95 80.0", "values": {"client_cpu_p95": 80.0}}])
    _attempts(str(u), [{"attempt": 1, "status": "invalid", "gates_failed": ["G-06"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    before = sorted((p, os.path.getmtime(os.path.join(p, f))) for p, _d, fs in os.walk(run) for f in fs)
    ov = rederive_g06.rederive([str(run)])
    rec = ov["units"]["run/r1-TC-CON-05-ch"]
    assert rec["engine_status"] == "invalid" and rec["status"] == "done" and rec["rules"] == ["D-89"]
    assert rec["tag"] == "re-derived (D-89)" and rec["engine_g06"]["client_cpu_p95"] == 80.0
    assert ov["changed"] == ["run/r1-TC-CON-05-ch"]
    assert sorted((p, os.path.getmtime(os.path.join(p, f))) for p, _d, fs in os.walk(run) for f in fs) == before
    # another blocking gate keeps the unit invalid
    _attempts(str(u), [{"attempt": 1, "status": "invalid", "gates_failed": ["G-06", "G-07"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    assert rederive_g06.rederive([str(run)])["units"]["run/r1-TC-CON-05-ch"]["status"] == "invalid"
    # a D-77 failure stays unless the H-30 base overlay re-derived it
    _attempts(str(u), [{"attempt": 1, "status": "failed", "gates_failed": ["G-06"], "result_status": "ok",
                        "test": "TC-CON-05", "system": "ch", "round": 1}])
    r = json.load(open(str(u / "a1" / "result.json")))
    r["d77"] = {"failed": True, "reasons": ["level 50: not saturated"]}
    write_json(str(u / "a1" / "result.json"), r)
    assert rederive_g06.rederive([str(run)])["units"]["run/r1-TC-CON-05-ch"]["status"] == "failed"
    base = {"built": "t", "units": {"run/r1-TC-CON-05-ch": {"run": "run", "unit": "r1-TC-CON-05-ch", "d77": [],
                                                             "status": "invalid", "engine_status": "failed",
                                                             "changed": True}}}
    rec = rederive_g06.rederive([str(run)], base=base)["units"]["run/r1-TC-CON-05-ch"]
    assert rec["status"] == "done" and rec["rules"] == ["H-30", "D-89"] and rec["tag"] == "re-derived (H-30, D-89)"
    base["units"]["run/r1-TC-CON-05-ch"]["changed"] = False        # H-30 did not change it: only D-89 is named
    base["units"]["run/r1-TC-CON-05-ch"]["d77"] = []
    rec = rederive_g06.rederive([str(run)], base=base)["units"]["run/r1-TC-CON-05-ch"]
    assert rec["rules"] == ["D-89"]


SLO_H30_REDERIVE = 2000.0


def _s(step, rate, ach, p99, cpu, maxinf, lag, rep=None, client=0.3):
    d = {"step": step, "offered_rps": rate, "achieved_rps": ach, "p99_ms": p99, "error_rate": 0.0,
         "sys_cpu_pct": cpu, "inflight_cap": 256, "max_inflight": maxinf, "lag_p99_ms": lag, "client_cpu_pct": client}
    if rep:
        d["repeat"] = rep
    return d


# a sweep whose step above the knee straddles the 2 s target across its first run and two knee repeats (synthetic)
OS = [_s("5%", 12.0, 11.8, 1000.0, 40.0, 13, 0.2, client=0.2),
      _s("7.07%", 17.0, 17.1, 1600.0, 55.0, 23, 0.3, client=0.2),
      _s("8.41%", 20.0, 19.9, 1900.0, 63.0, 34, 0.35, client=0.2),
      _s("8.41%", 20.0, 19.9, 2100.0, 65.0, 36, 0.37, rep=1, client=0.2),
      _s("8.41%", 20.0, 20.1, 2300.0, 69.0, 38, 0.25, rep=2, client=0.2),
      _s("9.17%", 22.0, 22.1, 2800.0, 74.0, 50, 0.34, client=0.2),
      _s("10%", 24.0, 23.5, 4000.0, 78.0, 86, 0.33, client=0.2)]


def _unit_h30_rederive(run, name, typ, res, status, attempt_extra=None):
    d = run / name / "a1"
    d.mkdir(parents=True)
    parts = name.split("-")
    att = {"attempt": 1, "status": status, "round": int(parts[0][1:]), "test": "-".join(parts[1:-1]),
           "system": parts[-1], "gates_failed": [], "result_status": "ok", **(attempt_extra or {})}
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [att], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": att["test"], "system": att["system"],
                                                 "round": att["round"]}))
    (d / "result.json").write_text(json.dumps(res))


def test_the_merged_report_shows_the_rederived_status_beside_the_engines(tmp_path):
    from obench.report.campaign import build_campaign
    main = tmp_path / "runs" / "stk1-t0-r2"
    old = verdict([s for s in OS if not s.get("repeat")], "7.07%", SLO_H30_REDERIVE, 0.001, 5.0)
    _unit_h30_rederive(main, "r2-TC-CON-02-os", "sweep", {
        "status": "ok", "slo_p99_ms": SLO_H30_REDERIVE, "max_error_rate": 0.001, "lateness_limit_ms": 5.0, "steps": OS,
        "reading": {"best": {"step": "7.07%"}, "max_rate_at_slo": 17.1}, "saturation": old,
        "ramp": {"stop": "saturated"}, "d77": {"failed": True, "reasons": [old["label"]]}}, "failed")
    (main / "versions.lock.json").write_text(json.dumps({"plan": {"name": "headline-T0"}}))
    (main / "report").mkdir()
    (main / "report" / "report.json").write_text(json.dumps({"suites": {"Q": {"geomean": 2.0}},
                                                           "overall": {"geomean": 2.0}, "per_query": {}}))
    (main / "report" / "index.html").write_text("<p>round</p>")
    out = tmp_path / "rep"
    build_campaign([str(main)], str(out), name="t")
    page = (out / "index.html").read_text()
    plain = re.sub(r"<[^>]+>", "", re.sub(r'<a class="xa"[^>]*>.*?</a>', "", page))    # ids are triggers now
    assert "re-derived (H-30); engine: failed" in plain and "2,100, 2,300" in page
    doc = json.loads((out / "campaign-report.json").read_text())
    rd = doc["tests"]["rederived_h30"]
    assert [{k: v for k, v in x.items() if k not in ("rules", "g06", "engine_g06")} for x in rd] == [
        {"run": "stk1-t0-r2", "unit": "r2-TC-CON-02-os", "engine_status": "failed", "status": "done",
         "engine_label": "not saturated: the step above met every limit", "label": "saturated: slo",
         "step_above": "8.41%", "step_above_sample_p99_ms": [1900.0, 2100.0, 2300.0]}]
    assert rd[0]["rules"] == ["H-30"]
    sw = doc["tests"]["per_test"]["sweeps"]["TC-CON-02"]["os"]["2"]
    assert sw["status"] == "done" and sw["engine_status"] == "failed" and sw["knee_rps"] == 17.1
    assert json.loads((out / "rederive-h30.json").read_text())["changed"] == ["stk1-t0-r2/r2-TC-CON-02-os"]
    assert json.loads((main / "r2-TC-CON-02-os" / "a1" / "result.json").read_text())["d77"]["failed"]


def test_mission_control_reads_the_overlay_and_names_the_d77_cause(tmp_path):
    import yaml
    from obench.mc import publish as P
    h = tmp_path / "home"
    (h / "state").mkdir(parents=True)
    (h / "state" / "campaign-state.json").write_text(json.dumps({"campaign": "c1", "jobs": {}}))
    b = tmp_path / "b.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}}))
    ov = R.rederive([])
    ov["units"]["stk1-t0-r2/r2-TC-CON-02-os"] = {"run": "stk1-t0-r2", "unit": "r2-TC-CON-02-os", "changed": True,
                                                "status": "done", "label": "saturated: slo",
                                                "engine_status": "failed", "step_above_p99_ms": 2100.0}
    (h / "overlays" / "h30").mkdir(parents=True)
    (h / "overlays" / "h30" / "c1.json").write_text(json.dumps(ov))
    p = P.Publisher(str(b), None, str(tmp_path / "out"), entry={"id": "c1", "home": str(h)})
    rd = p.rederived("stk1-t0-r2", "r2-TC-CON-02-os")
    assert rd["status"] == "done" and rd["label_tag"] == "re-derived (H-30)" and rd["engine_status"] == "failed"
    assert p.rederived("stk1-t0-r2", "r2-TC-CON-01-os") is None
    warn = [{"id": "G-06", "name": "Client not saturated", "status": "warn", "measured": 228468.4, "limit": 5.0}]
    c = P.short_cause("failed", None, warn, {"verdict": "not saturated: the step above met every limit"},
                      ["not saturated: the step above met every limit"])
    assert c == "failed: D-77 not saturated: not saturated: the step above met every limit"
    assert "G-06" not in c
    assert P.short_cause("failed", None, warn, None).startswith("failed: no failed gate (warning only: gate G-06")
    fail = [dict(warn[0], status="fail")]
    assert P.short_cause("invalid", None, warn + fail, None).startswith("invalid: gate G-06 Client not saturated fail")
    res = {"stacks": {"stk1": {"runs": {"stk1-t0-r2": {"job": "t0-r2", "unit_status": {
        "r2-TC-CON-02-os": {"status": "failed", "rederived": rd}, "r2-TC-CON-02-ch": {"status": "failed"}}}}}}}
    assert P.Publisher.failed_current({"jobs": []}, res) == 1


def _rows(step, rate, seconds, pause=None, spread_lag_ms=0.0, warmup_s=10, service_ms=50):
    """Open-loop requests at `rate`; pause = (start_s, length_s): nothing sent or received inside it."""
    out, n = [], int(rate * seconds)
    for i in range(n):
        due = int(i / rate * S)
        start = due + int(spread_lag_ms * 1e6 * ((i % 10) == 0))
        if pause and pause[0] * S <= due < (pause[0] + pause[1]) * S:
            start = int((pause[0] + pause[1]) * S)
        end = start + service_ms * 1_000_000
        if pause and start < pause[0] * S < end:                 # an answer due inside the pause is read after it
            end = int((pause[0] + pause[1]) * S) + 1_000_000
        out.append({"step": step, "purpose": "warmup" if due < warmup_s * S else "sweep", "t_sched_ns": due,
                    "t_start_ns": start, "t_end_ns": end})
    return out


def _peak_unit(root, rows, lag_p99):
    run = root / "rp-t0-r1-tp"
    ad = run / "r1-TC-PEAK-01-os" / "a1"
    ad.mkdir(parents=True)
    st = [{"step": "P-100%", "offered_rps": 2.0, "achieved_rps": 2.0, "p99_ms": 5600.0, "error_rate": 0.0,
           "inflight_cap": 1024, "inflight_cap_full": False, "max_inflight": 6, "lag_p99_ms": 0.2,
           "client_cpu_pct": 0.1, "sys_cpu_pct": 10.0},
          {"step": "x2", "offered_rps": 7.0, "achieved_rps": 7.1, "p99_ms": 6800.0, "error_rate": 0.0,
           "inflight_cap": 1024, "inflight_cap_full": False, "max_inflight": 34, "lag_p99_ms": lag_p99,
           "client_cpu_pct": 0.5, "sys_cpu_pct": 45.0, "ramp": 1}]
    res = {"status": "ok", "lateness_limit_ms": 5.0, "d77": {"failed": True, "reasons": ["peak P: not saturated: "
                                                                                        "client limit"]},
           "peaks": {"P": {"steps": st, "slo_p99_ms": 20000.0, "max_error_rate": 0.01,
                           "ramp": {"stop": "client limit (scheduling lag p99 %.1f ms)" % lag_p99, "reasons": []},
                           "stop": "client limit (scheduling lag p99 %.1f ms)" % lag_p99,
                           "reading": {"best": {"step": "x2"}, "max_rate_at_slo": 7.1},
                           "saturation_reading_step": "x2", "peak": {"achieved_rps": 7.1, "step": "x2"}}}}
    (ad / "result.json").write_text(json.dumps(res))
    (ad / "manifest.json").write_text(json.dumps({"type": "peak", "test": "TC-PEAK-01", "system": "os", "round": 1}))
    (ad / "gates.json").write_text("[]")
    pq.write_table(pa.Table.from_pylist(rows), str(ad / "requests.parquet"))
    (run / "r1-TC-PEAK-01-os" / "manifest.json").write_text(json.dumps({"current": 1, "attempts": [
        {"attempt": 1, "status": "failed", "test": "TC-PEAK-01", "system": "os", "round": 1, "gates_failed": [],
         "result_status": "ok", "saturation_failed": True}]}))
    return run, res


def _digest(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            h.update(open(os.path.join(root, f), "rb").read())
    return h.hexdigest()


def test_rederive_a_paused_peak_does_not_fail_the_unit(tmp_path):
    run, res = _peak_unit(tmp_path, _rows("x2", 7.0, 190, pause=(140.0, 3.5)), 2518.7)
    assert d77_failures("peak", res)                                     # the run-time verdict fails the unit
    before = _digest(run)
    ov = rederive_d77.rederive([str(run)])
    rec = ov["units"]["rp-t0-r1-tp/r1-TC-PEAK-01-os"]
    assert rec["status"] == "done" and rec["engine_status"] == "failed" and rec["changed"] and rec["d77"] == []
    assert rec["rules"] == ["D-91"] and rec["tag"] == "re-derived (D-91)"
    dp = rec["driver_pause"]["P"]
    assert len(dp["windows"]) == 1 and dp["lag_p99_outside_ms"] < 5 and dp["step"] == "x2"
    assert any("driver pause" in n for n in rec["notes"])
    assert _digest(run) == before                                        # the run folder is unchanged


SLO_D90_HOLD = 1000.0


def _w(*p99):
    return [{"window": i, "requests": 300, "p99_ms": p, "error_rate": 0.0} for i, p in enumerate(p99)]


def _st(name, rate, p99, windows, sustained, lag=0.3, client=1.0):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": 0.0,
            "sys_cpu_pct": 60.0, "inflight_cap": 256, "max_inflight": 20, "lag_p99_ms": lag, "client_cpu_pct": client,
            "windows": windows, "sustained": sustained}


# held at 90%: the knee step met 1 s over its whole run, one window broke it
HELD90 = [_st("A-hold0", 10.0, 900.0, _w(800.0, 1200.0, 850.0, 820.0), False),
          _st("A-hold1", 9.0, 700.0, _w(650.0, 700.0, 690.0, 640.0), True)]


# not sustained: every attempt had a window over the target
NOT_SUST = [_st("B-hold0", 10.0, 950.0, _w(800.0, 1900.0, 850.0, 820.0), False),
            _st("B-hold1", 9.0, 710.0, _w(650.0, 1400.0, 690.0, 640.0), False),
            _st("B-hold2", 8.1, 600.0, _w(1200.0, 500.0, 480.0, 470.0), False)]


def _hold(steps, held, sustained, src_sat=True):
    return {"slo_p99_ms": SLO_D90_HOLD, "max_error_rate": 0.001, "knee_rps": 10.0, "steps": steps,
            "saturation_reading_step": held, "reading": {"best": {"step": held} if held else None},
            "sustained_rps": sustained, "label": "max sustained" if sustained else "not sustained at >= 81% of the knee",
            "saturation_inherit": {"saturated": src_sat, "label": "saturated: slo" if src_sat else
                                   "not saturated: the step above met every limit"}}


def _unit_d90_hold(run, name, typ, res, status, gates=()):
    d = run / name / "a1"
    d.mkdir(parents=True)
    p = name.split("-")
    att = {"attempt": 1, "status": status, "round": int(p[0][1:]), "test": "-".join(p[1:-1]), "system": p[-1],
           "gates_failed": list(gates), "result_status": "ok"}
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [att], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": att["test"], "system": att["system"],
                                                 "round": att["round"]}))
    (d / "result.json").write_text(json.dumps(res))


def _sweep_d90_hold(knee_ok, sat_ok):
    s = [{"step": "1%", "offered_rps": 9.0, "achieved_rps": 9.0, "p99_ms": 500.0, "error_rate": 0.0,
          "sys_cpu_pct": 50.0, "lag_p99_ms": 0.3, "client_cpu_pct": 1.0},
         {"step": "2%", "offered_rps": 18.0, "achieved_rps": 18.0, "p99_ms": 3000.0 if sat_ok else 900.0,
          "error_rate": 0.0, "sys_cpu_pct": 70.0, "lag_p99_ms": 0.3, "client_cpu_pct": 1.0}]
    if not knee_ok:
        s[0]["p99_ms"] = 3000.0
    sat = verdict(s, "1%" if knee_ok else None, SLO_D90_HOLD, 0.001, 5.0)
    return {"status": "ok", "slo_p99_ms": SLO_D90_HOLD, "steps": s, "reading": {"best": {"step": "1%"} if knee_ok else None},
            "saturation": sat, "ramp": {"stop": "saturated"}}


def test_overlay_rederives_a_hold_unit(tmp_path):
    main, post = tmp_path / "stk1-t0-r2", tmp_path / "stk1-t0-r2-tp"
    _unit_d90_hold(main, "r2-TC-CON-01-ch", "sweep", _sweep_d90_hold(True, True), "done")
    _unit_d90_hold(main, "r2-TC-CON-03-ch", "sweep", _sweep_d90_hold(False, True), "invalid")
    held = _hold(HELD90, "A-hold1", 9.0)
    held["saturation"] = verdict(HELD90, "A-hold1", SLO_D90_HOLD, 0.001, 5.0)
    nots = _hold(NOT_SUST, None, None)
    res = {"status": "ok", "holds": {"TC-CON-01": held, "TC-CON-02": nots,
                                     "TC-CON-03": {"skipped": "TC-CON-03 has no knee"}},
           "d77": {"failed": True, "reasons": ["hold TC-CON-03: no knee to hold (TC-CON-03 has no knee)"]}}
    _unit_d90_hold(post, "r2-TC-HOLD-01-ch", "hold", res, "failed")
    ov = rederive_d77.rederive([str(main), str(post)])
    u = ov["units"]["stk1-t0-r2-tp/r2-TC-HOLD-01-ch"]
    assert u["engine_status"] == "failed" and u["status"] == "done" and u["d77"] == [] and u["changed"]
    assert u["rules"] == ["D-90"] and u["tag"] == "re-derived (D-90)"
    h = u["holds"]
    assert h["TC-CON-03"]["verdict"] == HOLD_NA
    assert h["TC-CON-01"]["saturation"].startswith("saturated: slo (window 1") and h["TC-CON-01"]["scored"]
    assert h["TC-CON-02"]["verdict"].startswith("not sustained")           # a real result keeps its label
    assert "hold TC-CON-03: " + HOLD_NA in u["notes"]
    # the G-06 overlay with --d77 carries the same record (one overlay holds every rule)
    out = tmp_path / "ov.json"
    assert rederive_g06.main([str(main), str(post), "--out", str(out), "--d77"]) == 0
    g = json.loads(out.read_text())
    assert g["units"]["stk1-t0-r2-tp/r2-TC-HOLD-01-ch"]["status"] == "done" and "D-90" in g["rule"]
    assert "stk1-t0-r2-tp/r2-TC-HOLD-01-ch" in g["changed"]


def st(step, rps, p99, cap=256, inflight=100, err=0.0, **kw):
    return dict({"step": step, "offered_rps": rps, "achieved_rps": rps, "p99_ms": p99, "error_rate": err,
                 "inflight_cap": cap, "max_inflight": inflight, "inflight_cap_full": inflight >= cap}, **kw)


# ------------------------------------------------------------------------------------------- fixture runs
def _unit_d93_readings(run, name, result=None, validation=None, requests=None, gates=None, params=None, typ=None):
    d = os.path.join(run, name)
    ad = os.path.join(d, "a1")
    os.makedirs(ad, exist_ok=True)
    parts = name.split("-")
    json.dump({"current": 1, "attempts": [{"attempt": 1, "status": "done", "test": "-".join(parts[1:-1]),
                                           "system": parts[-1], "round": int(parts[0][1:])}]},
              open(os.path.join(d, "manifest.json"), "w"))
    json.dump({"type": typ, "params": params or {}, "test": "-".join(parts[1:-1]), "system": parts[-1]},
              open(os.path.join(ad, "manifest.json"), "w"))
    if result is not None:
        json.dump(result, open(os.path.join(ad, "result.json"), "w"))
    if validation is not None:
        json.dump(validation, open(os.path.join(ad, "validation.json"), "w"))
    if gates is not None:
        json.dump(gates, open(os.path.join(ad, "gates.json"), "w"))
    if requests is not None:
        pq.write_table(pa.Table.from_pylist(requests), os.path.join(ad, "requests.parquet"))
    return ad


def _entry(q, lk, os_ms, ch_ms, t0="2026-01-07 23:45:00", t1="2026-01-08 00:00:00"):
    return {"qid": q, "literal_key": lk, "literals": {"t0": t0, "t1": t1},
            "os": {"status": "ok", "latency_ms": os_ms}, "ch": {"status": "ok", "latency_ms": ch_ms}}


@pytest.fixture()
def run(tmp_path):
    r = str(tmp_path / "x-t0-r1")
    os.makedirs(os.path.join(r, "report"))
    json.dump({"per_query": {"S1": {"ratio": 4.0}, "QA1": {"ratio": 9.0}, "A9": {"ratio": 2.0}}},
              open(os.path.join(r, "report", "report.json"), "w"))
    _unit_d93_readings(r, "r1-TC-VAL-01-both", validation={
        "summary": {"S1": {"scored": True}, "QA1": {"scored": True}, "A9": {"scored": True}},
        "entries": [_entry("S1", "a", 50, 10), _entry("S1", "a", 40, 1), _entry("QA1", "q1", 100, 10),
                    _entry("A9", "z", 30, 10)]})
    _unit_d93_readings(r, "r1-TC-VAL-02-both", validation={"entries": [
        _entry("S1", "b", 60, 10), _entry("QA1", "q1", 100, 10), _entry("QA1", "q2", 120, 10, "2026-01-07 23:30:00", "2026-01-07 23:45:00")]})
    with open(os.path.join(r, "r1-TC-VAL-02-both", "a1", "answers-ch.jsonl"), "w") as f:
        f.write(json.dumps({"qid": "QA1", "literal_key": "q1", "rows": [[700]]}) + "\n")
        f.write(json.dumps({"qid": "QA1", "literal_key": "q2", "rows": [[300]]}) + "\n")
    for s in ("os", "ch"):
        _unit_d93_readings(r, "r1-TC-SER-01-%s" % s, result={"queries": {"QA1": {"hot": [80.0, 90.0] if s == "os" else [10.0]}}},
              requests=[{"qid": "A9", "purpose": "hot", "status": "ok", "n_rows": 0}] * 4
              + [{"qid": "S1", "purpose": "hot", "status": "ok", "n_rows": 3}] * 4)
        _unit_d93_readings(r, "r1-TC-ING-01-%s" % s, params={"targets": {"os": ["qlogs"], "ch": ["logs"]},
                                                 "scored_targets": ["qlogs", "logs"]},
              result={"targets": {("qlogs" if s == "os" else "logs"): {"rows": 10000}}})
    return r


def _units(*runs):
    from obench.report import campaign_tests
    out = []
    for p in runs:
        r = campaign_tests.read_run(p)
        out += [dict(u, run=r["id"]) for u in r["units"].values()]
    return out


def test_the_readings_sections_show_ser05_the_drain_and_g20(run):
    _unit_d93_readings(run, "r1-TC-SER-05-os", result={"queries": {"QA1": {"hot": [30.0, 30.0]}}, "answers": {"QA1": "match"}})
    _unit_d93_readings(run, "r1-TC-CON-01-os", typ="sweep", result={
        "mix": "M-SRE", "slo_p99_ms": 1000, "steps": [st("10%", 10, 100, drain_s=12.5, drain_capped=False),
                                                       st("20%", 20, 3000, drain_s=300.0, drain_capped=True)]},
        gates=[{"gate": "G-20", "status": "fail", "detail": "A9 empty in 100% of its sets"}])
    units = _units(run)
    f = readings.future(units)
    q = f["TC-SER-05"]["queries"]["QA1"]["1"]
    assert (q["tpl_ms"], q["os_ms"], q["ch_ms"]) == (30.0, 85.0, 10.0) and q["ratio_tpl_ch"] == 3.0
    assert f["drain"]["capped"] == 1 and f["drain"]["max_s"] == 300.0 and f["G-20"][0]["status"] == "fail"
    kn = readings.knees(units)
    assert kn["M-SRE"]["planned_ms"] == 1000 and kn["M-SRE"]["systems"]["os"]["1"]["targets"]["1000"]["kind"] == "knee"
    from obench.catalog import REPO_ROOT
    from obench.report.explain import Explainer
    doc = {"readings": {"future": f, "knees": kn, "comparable": readings.comparable(units)}}
    ex = Explainer(REPO_ROOT, json.loads(json.dumps(doc)), {})
    html = readings_html.future_section(ex)
    assert 'id="ser05"' in html and 'id="drain"' in html and 'id="g20"' in html and "1 failed" in html
    assert "Not comparable" in readings_html.not_comparable(ex, "TC-ING-01")
    assert "scored" in readings_html.knee_section(ex)

# SPDX-License-Identifier: Apache-2.0
"""D-80: TC-CON-04 on the Q mix searches its knee at p99 <= 5 s for both systems; TC-HOLD-01 holds at that knee and
judges against the same target; TC-PEAK-01 starts at its first saturated step; the mix's 2 s target stays as a
secondary reading over the sweep's own steps and the earlier, superseded attempts. All values are synthetic."""
import json
import os
from types import SimpleNamespace

import pytest

from obench import catalog
from obench.cli import load_plan
from obench.drivers import load, throughput
from obench.drivers.load import knee_reading, knee_target, secondary_reading

MIX_SLO, KNEE, ERR = 2000.0, 5000.0, 0.001


class _Clock:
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
    mixes = {"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": MIX_SLO, "max_error_rate": ERR}},
             "M-SRE": {"weights": {"Q": 1.0}, "slo": {"p99_ms": 1000.0, "max_error_rate": ERR}}}
    return SimpleNamespace(clock=_Clock(), cat=SimpleNamespace(mixes=mixes), test_id=test_id, system="os",
                           prior_results=lambda tid, s: prior or [])


def _sweep(monkeypatch, p, prior=None, est=200.0):
    monkeypatch.setattr(load, "_one_step", lambda ctx, be, w, rate, q, rc, name, seed_salt="": _step(
        name, rate, _model(rate)))
    monkeypatch.setattr(load, "_capacity", lambda ctx, q, w: (est, "test"))
    return load.sweep_core(_ctx(prior), None, dict({"steps_pct": [10, 25, 40, 55, 70, 85, 100, 120, 150],
                                                    "lateness_ms": 5, "knee_repeats": 3}, **p), None)


def test_the_override_applies_to_tc_con_04_on_the_q_mix_only():
    assert knee_target({"knee_p99_ms": 5000}, "M-Q", MIX_SLO)[0] == KNEE
    assert knee_target({"knee_p99_ms": 5000}, "M-SRE", 1000.0) == (1000.0, None)    # another mix: its own target
    assert knee_target({}, "M-Q", MIX_SLO) == (MIX_SLO, None)
    plan, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q.yaml"))
    by = {t.id: t for t in plan.tests}
    # D-95: m-core-q scores M-Q at its planned 2 s target; the D-80 rerun plan keeps the 5 s override for its rounds
    assert "knee_p99_ms" not in by["TC-CON-04"].params and by["TC-CON-04"].params["mix"] == "M-Q"
    assert [t.id for t in plan.tests if t.params.get("knee_p99_ms")] == []
    d80, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q-d80.yaml"))
    assert [t.id for t in d80.tests] == ["TC-CON-04", "TC-HOLD-01", "TC-PEAK-01"]
    assert {t.id: t.params.get("knee_p99_ms") for t in d80.tests} == {"TC-CON-04": 5000, "TC-HOLD-01": None,
                                                                       "TC-PEAK-01": None}
    full, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "headline-T0.yaml"))
    assert [t.id for t in full.tests if t.params.get("knee_p99_ms")] == []     # D-95: no override in the full plan
    by = {t.id: t for t in full.tests}
    assert by["TC-CON-04"].params["mix"] == "M-Q" and by["TC-VAL-02"].params["literal_sets"] == 12   # D-81


def test_replay_finds_a_5_s_knee_between_the_10_and_20_req_s_steps(monkeypatch):
    prior = [("round/a1", {"steps": [_step("10%", 20.0, 5600.0), _step("5%", 10.0, 2600.0),
                                     _step("2.5%", 5.0, 2300.0)]})]
    r = _sweep(monkeypatch, {"knee_p99_ms": 5000, "mix": "M-Q"}, prior=prior, est=200.0)
    assert r["slo_p99_ms"] == KNEE and r["knee_target"] == {"knee_p99_ms": KNEE, "mix_p99_ms": MIX_SLO, "rule": "D-80"}
    s = r["search"]
    assert s["climb"] == ["10%"] and s["down"] == ["5%"] and not s["fail"]     # 20 req/s misses 5 s, 10 meets it
    assert 1 <= len(s["bisect"]) <= 3
    knee = r["reading"]["max_rate_at_slo"]
    assert 10.0 <= knee < 20.0 and knee <= 15.0                               # the model crosses 5 s at 15 req/s
    assert len([x for x in r["steps"] if x["step"] == r["reading"]["best"]["step"]]) == 3     # confirmed 3 times
    # the 2 s secondary reading: no step of this sweep or of the superseded attempt met 2 s
    sec = r["secondary"]
    assert sec["target_p99_ms"] == MIX_SLO and not sec["scored"] and sec["best_step"] is None
    assert sec["label"] == "no step met p99 <= 2000 ms" and sec["sources"] == ["this", "round/a1"]


def test_secondary_reading_takes_the_highest_step_meeting_2_s_from_both_sources():
    own = [_step("5%", 10.0, 2600.0), _step("2.5%", 5.0, 1900.0)]
    prior = [("round-tp/a1", {"steps": [_step("1.25%", 2.5, 1500.0), _step("0.625%", 1.25, 1400.0),
                                        _step("10%", 20.0, 5100.0)]})]
    sec = secondary_reading(own, prior, MIX_SLO, ERR)
    assert sec["best_step"] == "2.5%" and sec["best_source"] == "this" and sec["max_rate_at_target"] == 5.0
    sec = secondary_reading(own[:1], prior, MIX_SLO, ERR)
    assert sec["best_step"] == "1.25%" and sec["best_source"] == "round-tp/a1"


def test_without_the_override_the_sweep_keeps_the_mix_target(monkeypatch):
    r = _sweep(monkeypatch, {"mix": "M-Q", "fail_without_knee": False})
    assert r["slo_p99_ms"] == MIX_SLO and "secondary" not in r and "knee_target" not in r
    assert r["search"]["down_stop"].startswith("no step met")      # p99 >= 2.2 s at every rate: no 2 s knee


def _src(monkeypatch):
    r = _sweep(monkeypatch, {"knee_p99_ms": 5000, "mix": "M-Q"})
    r["saturation"] = {"saturated": True, "label": "saturated: slo"}
    return r


def _unit(monkeypatch, src, params):
    clock = _Clock()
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


def test_hold_holds_at_the_5_s_knee_and_judges_against_5_s(monkeypatch):
    src = _src(monkeypatch)
    knee_rate = next(s["offered_rps"] for s in src["steps"] if s["step"] == src["reading"]["best"]["step"])
    r = throughput.run_hold(_unit(monkeypatch, src, {"of": ["TC-CON-04"], "hold_s": 600, "window_s": 300}))
    h = r["holds"]["TC-CON-04"]
    assert h["slo_p99_ms"] == KNEE and h["knee_target"]["rule"] == "D-80"
    assert h["knee_rps"] == pytest.approx(knee_rate) and h["sustained_rps"] == pytest.approx(knee_rate)


def test_peak_starts_at_the_first_saturated_step_of_the_5_s_sweep(monkeypatch):
    src = _src(monkeypatch)
    first = src["search"]["first_saturated_rps"]
    assert _model(first) > KNEE
    r = throughput.run_peak(_unit(monkeypatch, src, {"of": ["TC-CON-04"], "step_pct": 25, "max_steps": 4}))
    pk = r["peaks"]["TC-CON-04"]
    assert pk["start_rps"] == pytest.approx(first) and pk["steps"][0]["offered_rps"] == pytest.approx(first)
    assert pk["knee_target"]["knee_p99_ms"] == KNEE
    json.dumps(r)


def test_report_explains_d80_with_the_5_s_knee_and_the_2_s_reading(monkeypatch):
    from obench.report.build import D80_TEXT, Report
    src = _src(monkeypatch)
    hold = {"holds": {"TC-CON-04": {"knee_target": src["knee_target"], "knee_rps": 12.5, "steps": [],
                                    "reading": {"best": {"step": "TC-CON-04-hold0"}}}}}
    units = {"r1-TC-CON-04-os": {"result": src, "manifest": {"test": "TC-CON-04", "system": "os", "round": 1},
                                 "attempts": [{"attempt": 1}], "status": "done", "current": 1},
             "r1-TC-HOLD-01-os": {"result": hold, "manifest": {"test": "TC-HOLD-01", "system": "os", "round": 1},
                                  "attempts": [{"attempt": 1}], "status": "done", "current": 1},
             "r1-TC-SER-01-os": {"result": {"queries": {}}, "manifest": {"test": "TC-SER-01", "system": "os"},
                                 "attempts": [{"attempt": 1}], "status": "done", "current": 1}}
    m = SimpleNamespace(units=units, cat=None, gates=lambda u: [], test_title=lambda t: t, test_params=lambda t: {})
    r = Report(m)
    rows = r.d80_rows()
    assert [x[0] for x in rows] == ["TC-CON-04", "TC-HOLD-01"]
    assert rows[0][3] == "5,000 ms (mix 2,000 ms)" and rows[0][7] == "no step met p99 &lt;= 2000 ms"
    note = r.d80_note()
    assert 'id="d80"' in note and "decided after round 1" in note and "not scored" in note
    panel = r._test_panel("TC-CON-04", "sweep")
    assert "Knee target (D-80)" in panel and src["reading"]["best"]["step"] in panel
    assert "secondary reading" in D80_TEXT and "5 s" in D80_TEXT


def test_mission_control_shows_the_5_s_target_and_superseded_post_plans():
    from obench.mc.publish import Publisher, sweep_detail
    from obench.rundir import Requests
    from obench.unitlive import UnitLive
    lv = UnitLive(Requests("cli-a"), None, None)
    lv.step_begin("5%", 10.0, KNEE)
    c = lv.snapshot()
    assert c["target_p99_ms"] == KNEE
    d = sweep_detail({"unit": "r1-TC-CON-04-os", "counters": c})
    assert "step 5% at 10.0 req/s offered (knee target p99 5000 ms)" in d
    fv = Publisher.failures_view({"post_history": [{"run": "x-tp", "plan": "plans/m-core-q-d79.yaml",
                                                    "superseded": "D-80", "ended": "t"}]})
    assert fv["superseded_post_plans"] == [{"conductor_run": "x-tp", "plan": "plans/m-core-q-d79.yaml", "ended": "t",
                                            "state": None, "label": "superseded (D-80)"}]
    assert Publisher.failures_view({})["superseded_post_plans"] is None


def test_campaign_report_shows_the_d80_throughput_rows(tmp_path):
    from obench.report.campaign import NOTES, throughput_rows
    run = tmp_path / "rx-tp2"

    def unit(name, res, status="done"):
        d = run / name / "a1"
        d.mkdir(parents=True)
        (run / name / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": status}]}))
        (d / "result.json").write_text(json.dumps(res))
    unit("r2-TC-CON-04-os", {"slo_p99_ms": KNEE, "knee_target": {"knee_p99_ms": KNEE, "mix_p99_ms": MIX_SLO},
                             "reading": {"max_rate_at_slo": 12.0, "best": {"step": "6%"}},
                             "search": {"first_saturated_step": "6.6%", "first_saturated_rps": 13.2},
                             "saturation": {"label": "saturated: slo"},
                             "secondary": {"label": "no step met p99 <= 2000 ms"}})
    unit("r2-TC-HOLD-01-os", {"holds": {"TC-CON-04": {"label": "max sustained rate 12.0 req/s"}}})
    unit("r2-TC-PEAK-01-os", {"peaks": {"TC-CON-04": {"peak": {"achieved_rps": 14.0}, "stop": "errors > 1%"}}})
    rows = throughput_rows([str(run)])
    assert len(rows) == 1 and rows[0]["round"] == "r2" and rows[0]["target_p99_ms"] == KNEE
    assert rows[0]["knee_rps"] == 12.0 and rows[0]["peak_rps"] == 14.0 and rows[0]["secondary"].startswith("no step")
    assert [k for k, _ in NOTES] == ["D-77", "D-79", "D-80", "D-81", "D-82", "D-84", "D-85", "D-87", "D-89", "D-90", "D-91"]


def test_mission_control_shows_the_main_run_next_to_the_post_plan_run():
    from obench.mc.publish import Publisher
    js = {"conductor_run": "rx-a1-tp2", "main_conductor_run": "rx-a1", "post": {"run": "rx-a1-tp2",
                                                                               "plan": "plans/m-core-q-d80.yaml"}}
    cr = Publisher.job_cruns("t0-r1", js, {})
    assert [x[0] for x in cr] == ["rx-a1", "rx-a1-tp2"] and cr[0][2]["current"] is False and cr[1][2]["current"]
    assert cr[1][1] == "post-plan m-core-q-d80.yaml"
    assert Publisher.job_cruns("t0-r1", {"conductor_run": "rx-a1"}, {}) == [("rx-a1", "", {})]


def test_peak_rerun_plan_and_rows_take_the_later_peak(tmp_path):
    from obench.cli import load_plan
    from obench.report.campaign import throughput_rows
    from obench.select import Selection, build_steps
    plan, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q-peak.yaml"))
    assert [s.key for s in build_steps(plan, Selection.from_args(round_index=1, reuse_load=True))] == ["r1-TC-PEAK-01"]

    def unit(run, name, res, status="done"):
        d = tmp_path / run / name / "a1"
        d.mkdir(parents=True)
        (tmp_path / run / name / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": status}]}))
        (d / "result.json").write_text(json.dumps(res))
    unit("r-tp2", "r1-TC-CON-04-os", {"slo_p99_ms": KNEE, "reading": {"max_rate_at_slo": 18.0}})
    unit("r-tp2", "r1-TC-PEAK-01-os", {"peaks": {"TC-CON-04": {"peak": {"achieved_rps": 20.0}}}}, "failed")
    unit("r-peak2", "r1-TC-PEAK-01-os", {"peaks": {"TC-CON-04": {"peak": {"achieved_rps": 24.0}, "stop": "x"}}})
    rows = throughput_rows([str(tmp_path / "r-tp2"), str(tmp_path / "r-peak2")])
    assert len(rows) == 1 and rows[0]["peak_rps"] == 24.0 and rows[0]["peak_status"] == "done"
    assert rows[0]["peak_run"] == "r-peak2" and rows[0]["knee_rps"] == 18.0

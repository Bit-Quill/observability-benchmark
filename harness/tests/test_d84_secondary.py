# SPDX-License-Identifier: Apache-2.0
"""D-84: TC-CON-03 (M-MIX) keeps its 2 s primary target; TC-CON-03S searches the same mix's knee at p99 <= 10 s as a
secondary target, TC-HOLD-01S holds at that knee against 10 s and TC-PEAK-01S starts at its first saturated step.
The mix here is floored by one slow query (about 5.3 s alone), so no rate meets 2 s. All values are synthetic."""
import json
import os
from types import SimpleNamespace

import pytest

from obench import catalog
from obench.cli import load_plan
from obench.drivers import load, throughput
from obench.drivers.load import knee_target

MIX_SLO, KNEE, ERR = 2000.0, 10000.0, 0.001


class _Clock:
    t = 0

    def now_ns(self):
        return self.t


def _step(name, rate, p99, err=0.0, cap=False):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": err,
            "lag_p99_ms": 0.3, "inflight_cap_full": cap, "client_cpu_pct": 5.0}


def _model(rate):
    """A synthetic mix with one query that takes about 5.3 s alone: p99 5,300 ms at low rates, rising with load and
    crossing 10 s at about 30 req/s."""
    return 5300.0 + 4700.0 * (rate / 30.0) ** 3


def _ctx(prior=None, test_id="TC-CON-03S"):
    mixes = {"M-MIX": {"weights": {"Q": 1.0}, "slo": {"p99_ms": MIX_SLO, "max_error_rate": ERR}},
             "M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": MIX_SLO, "max_error_rate": ERR}}}
    calls = []

    def prior_results(tid, s):
        calls.append(tid)
        return (prior or {}).get(tid, [])
    return SimpleNamespace(clock=_Clock(), cat=SimpleNamespace(mixes=mixes), test_id=test_id, system="os",
                           prior_results=prior_results, calls=calls)


def _sweep(monkeypatch, p, prior=None, est=146.0):
    monkeypatch.setattr(load, "_one_step", lambda ctx, be, w, rate, q, rc, name, seed_salt="": _step(
        name, rate, _model(rate)))
    monkeypatch.setattr(load, "_capacity", lambda ctx, q, w: (est, "test"))
    ctx = _ctx(prior)
    r = load.sweep_core(ctx, None, dict({"steps_pct": [10, 25, 40, 55, 70, 85, 100, 120, 150], "lateness_ms": 5,
                                         "knee_repeats": 3, "mix": "M-MIX"}, **p), None)
    return r, ctx


SEC = {"knee_p99_ms": 10000, "knee_target_mixes": ["M-MIX"], "knee_rule": "D-84", "knee_role": "secondary",
       "secondary_of": "TC-CON-03"}


def test_the_secondary_target_is_scoped_to_its_own_tests():
    t, rec = knee_target(SEC, "M-MIX", MIX_SLO)
    assert t == KNEE and rec == {"knee_p99_ms": KNEE, "mix_p99_ms": MIX_SLO, "rule": "D-84", "role": "secondary",
                                 "secondary_of": "TC-CON-03"}
    assert knee_target(SEC, "M-Q", MIX_SLO) == (MIX_SLO, None)                 # another mix keeps its own target
    assert knee_target({"knee_p99_ms": 5000}, "M-MIX", MIX_SLO) == (MIX_SLO, None)   # D-80's M-Q target only
    # D-80 records are unchanged
    assert knee_target({"knee_p99_ms": 5000}, "M-Q", MIX_SLO)[1] == {"knee_p99_ms": 5000.0, "mix_p99_ms": MIX_SLO,
                                                                     "rule": "D-80"}
    sec, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "mmix-secondary.yaml"))
    by = {t.id: t for t in sec.tests}
    assert list(by) == ["TC-CON-03S", "TC-HOLD-01S", "TC-PEAK-01S"]
    assert by["TC-CON-03S"].params["knee_p99_ms"] == 10000 and by["TC-CON-03S"].params["mix"] == "M-MIX"
    assert by["TC-HOLD-01S"].params["of"] == ["TC-CON-03S"] and by["TC-PEAK-01S"].params["of"] == ["TC-CON-03S"]
    assert by["TC-CON-03S"].type == "sweep" and by["TC-CON-03S"].params["knee_repeats"] == 3   # the plan defaults
    # the primary plans keep TC-CON-03 at the mix's 2 s target
    for name in ("headline-T0.yaml", "throughput.yaml"):
        full, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", name))
        assert [t.id for t in full.tests if t.params.get("knee_p99_ms")] == (["TC-CON-04"] if name ==
                                                                              "headline-T0.yaml" else [])
        assert not any(t.id.endswith("S") and t.id.startswith("TC-") for t in full.tests)


def test_primary_2_s_sweep_of_the_floored_mix_has_no_knee_and_is_unchanged(monkeypatch):
    r, _ = _sweep(monkeypatch, {"fail_without_knee": False})
    assert r["slo_p99_ms"] == MIX_SLO and "knee_target" not in r and "secondary" not in r
    assert r["search"]["down_stop"].startswith("no step met")     # p99 >= 5.3 s at every rate


def test_replay_of_the_floored_mix_finds_a_10_s_knee(monkeypatch):
    prior = {"TC-CON-03": [("round/a1", {"steps": [_step("10%", 14.6, 7100.0), _step("5%", 7.3, 5400.0),
                                                   _step("1.25%", 1.8, 5300.0)]})]}
    r, ctx = _sweep(monkeypatch, SEC, prior=prior)
    assert r["slo_p99_ms"] == KNEE and r["knee_target"]["rule"] == "D-84" and r["knee_target"]["role"] == "secondary"
    s = r["search"]
    assert not s["fail"] and s["climb"][0] == "10%"            # 14.6 req/s meets 10 s: the search climbs
    knee = r["reading"]["max_rate_at_slo"]
    assert 14.0 <= knee <= 30.0                                # the model crosses 10 s at 30 req/s
    assert len([x for x in r["steps"] if x["step"] == r["reading"]["best"]["step"]]) == 3     # confirmed 3 times
    # the reading at the mix's 2 s target uses this sweep and the primary test's attempts: no step met it
    sec = r["secondary"]
    assert ctx.calls == ["TC-CON-03S", "TC-CON-03"]
    assert sec["target_p99_ms"] == MIX_SLO and not sec["scored"] and sec["best_step"] is None
    assert sec["sources"] == ["this", "round/a1"] and sec["label"] == "no step met p99 <= 2000 ms"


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
        return _step(name, rate, p99, cap=p99 > 3 * KNEE)
    monkeypatch.setattr(throughput, "_one_step", one)
    return SimpleNamespace(clock=clock, params=params, backend=lambda: None, rctx=lambda: None, system="os",
                           scale=float, result_of=lambda tid, s: src if tid == "TC-CON-03S" else None,
                           env={"kind": "fake"}, rq=SimpleNamespace(rows=rows), cat=_ctx().cat)


def _src(monkeypatch):
    r, _ = _sweep(monkeypatch, SEC)
    r["saturation"] = {"saturated": True, "label": "saturated: slo"}
    return r


def test_hold_holds_at_the_10_s_knee_and_judges_against_10_s(monkeypatch):
    src = _src(monkeypatch)
    knee_rate = next(s["offered_rps"] for s in src["steps"] if s["step"] == src["reading"]["best"]["step"])
    r = throughput.run_hold(_unit(monkeypatch, src, {"of": ["TC-CON-03S"], "hold_s": 600, "window_s": 300}))
    h = r["holds"]["TC-CON-03S"]
    assert h["slo_p99_ms"] == KNEE and h["knee_target"]["rule"] == "D-84"
    assert h["knee_rps"] == pytest.approx(knee_rate) and h["sustained_rps"] == pytest.approx(knee_rate)
    # the primary test has no knee on this system: a hold of it is skipped, as before
    r2 = throughput.run_hold(_unit(monkeypatch, src, {"of": ["TC-CON-03"], "hold_s": 600, "window_s": 300}))
    assert "skipped" in r2["holds"]["TC-CON-03"]


def test_peak_starts_at_the_first_saturated_step_of_the_10_s_sweep(monkeypatch):
    src = _src(monkeypatch)
    first = src["search"]["first_saturated_rps"]
    assert _model(first) > KNEE
    r = throughput.run_peak(_unit(monkeypatch, src, {"of": ["TC-CON-03S"], "step_pct": 25, "max_steps": 4}))
    pk = r["peaks"]["TC-CON-03S"]
    assert pk["start_rps"] == pytest.approx(first) and pk["knee_target"]["knee_p99_ms"] == KNEE
    json.dumps(r)


# ---------------------------------------------------------------- the stack lease that holds the round for the run
from test_campaign import _to_running, eng  # noqa: E402,F401  (fixture)


def test_a_leased_stack_is_neither_archived_nor_torn_down_until_the_lease_ends(eng, tmp_path):  # noqa: F811
    """The secondary post-plan runs while the round's stack is leased (registry, D-73) to another campaign id: the
    owning engine does nothing on it, so a finished post-plan is not archived and an archived job is not torn down;
    after the lease ends the job archives and tears down as before."""
    from obench.campaign import registry
    from types import SimpleNamespace as NS
    regp = tmp_path / "reg.json"
    regp.write_text(json.dumps({"campaigns": [], "leases": []}))
    eng.bind["registry"] = str(regp)
    other = NS(bind={"registry": str(regp)}, spec=NS(name="t-d84"))
    j = _to_running(eng, "t0-r1")
    js = eng.state["jobs"]["t0-r1"]
    eng.remote = {"cat ~/runs/": "EXIT=0\n---\n%s\n---\n" % json.dumps({"state": "archived", "steps": []})}
    eng.step(j)
    assert js["phase"] == "running" and js["post"]["run"].endswith("-tp")      # the throughput post-plan started
    registry.lease(other, js["run"], "a")                                       # its conductor exited: lease
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "running" and not js["post"].get("ended") and "leased to t-d84" in js["note"]
    registry.unlease(other, js["run"])
    eng.step(j)                                                                 # -> archiving
    assert js["phase"] == "archiving"
    registry.lease(other, js["run"], "a")                                       # leased while archiving
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "archiving" and not eng.state["stacks"].get("rc", {}).get("down")
    assert registry.unlease(other, js["run"])
    for _ in range(3):
        eng.step(j)
    assert js["phase"] == "done" and eng.state["stacks"]["rc"].get("down")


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
    _unit_dir(main, "r2-TC-CON-03-os", {"slo_p99_ms": MIX_SLO, "reading": {"max_rate_at_slo": 0.0},
                                        "steps": [_step("10%", 14.0, 7100.0), _step("1.25%", 1.75, 5300.0)],
                                        "fail": "D-79 knee search: no step met every limit"}, status="invalid",
              requests=reqs)
    _unit_dir(main, "r2-TC-CON-03-ch", {"slo_p99_ms": MIX_SLO, "reading": {"max_rate_at_slo": 5.5},
                                        "steps": [_step("10%", 6.0, 2100.0)]})
    (sec / "run.json").parent.mkdir(parents=True)
    (sec / "run.json").write_text(json.dumps({"results_from": "rx-t0-r2"}))
    _unit_dir(sec, "r2-TC-CON-03S-os", {"slo_p99_ms": KNEE, "knee_target": {"knee_p99_ms": KNEE, "rule": "D-84"},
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
    assert os_["secondary_knee_rps"] == 21.0 and os_["secondary_target_ms"] == KNEE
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

# SPDX-License-Identifier: Apache-2.0
"""D-93: the tool-limit rule (obench.stats), its offline overlay (obench.report.toollimit), the readings a campaign
report derives from the archived records (obench.report.readings: second latency reading, empty answers, knees at
several targets, timeouts, suite Q scope, comparability, TC-SER-04/05, drain wait, G-20), their HTML and the notes
script for published reports (obench.report.notes)."""
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import stats
from obench.report import notes, readings, readings_html, toollimit


def st(step, rps, p99, cap=256, inflight=100, err=0.0, **kw):
    return dict({"step": step, "offered_rps": rps, "achieved_rps": rps, "p99_ms": p99, "error_rate": err,
                 "inflight_cap": cap, "max_inflight": inflight, "inflight_cap_full": inflight >= cap}, **kw)


# ------------------------------------------------------------------------------------------------- stats D-93
def test_tool_limited_clauses():
    # (a) cap full while the target was met
    assert stats.tool_limited(st("a", 500, 400, inflight=256), 5000)
    # (b) cap full, target broken, cap < rate x target (Little's law): the cap could not hold the requests
    assert stats.tool_limited(st("b", 600, 9000, inflight=256), 5000)
    # a cap-full step that broke a target the cap could hold is saturation
    assert not stats.tool_limited(st("c", 200, 27000, inflight=256), 1000)
    # cap not full: never a tool limit
    assert not stats.tool_limited(st("d", 600, 400, inflight=100), 5000)


def test_knee_at_kinds():
    steps = [st("10%", 100, 50), st("20%", 200, 80), st("30%", 240, 3000, inflight=256)]
    k = stats.knee_at(steps, 1000)
    assert k["knee_rps"] == 200 and k["next_rps"] == 240 and k["kind"] == "gap"     # 240 > 200 x 1.1
    assert stats.knee_text(k) == "between 200.0 and 240.0 (the next step run)"
    # at 2 s the cap-full step above (240 x 2 = 480 slots > 256) is a tool limit: lower bound
    k2 = stats.knee_at(steps, 2000)
    assert k2["kind"] == stats.TOOL_LIMIT and k2["lower_bound"] and stats.knee_text(k2) == "at least 200.0 (tool limit)"
    # every step met it
    k3 = stats.knee_at(steps[:2], 1000)
    assert k3["kind"] == "highest" and stats.knee_text(k3).startswith(">= 200.0")
    # no step met
    assert stats.knee_at(steps, 10)["kind"] == "none" and stats.knee_text(stats.knee_at(steps, 10)) == "no step met"
    # the knee step itself cap-full while meeting the target (the D-77 rule would have stopped below it)
    k4 = stats.knee_at([st("a", 490, 300), st("b", 550, 450, inflight=256), st("c", 620, 9100, inflight=256)], 5000)
    assert k4["knee_rps"] == 550 and k4["kind"] == stats.TOOL_LIMIT
    # samples of one step are merged (D-85): the median p99 decides
    k5 = stats.knee_at([st("a", 100, 900), st("a", 100, 1200, repeat=1), st("a", 100, 800, repeat=2),
                        st("b", 105, 5000)], 1000)
    assert k5["knee_rps"] == 100 and k5["kind"] == "knee"


def test_hold_tool_limit_relabels_only_the_reason():
    sat = {"saturated": True, "label": "saturated: backpressure (cap full at the reading step)",
           "reading_inflight_cap_hit": True, "reading_step": "h0", "stop_reason": "backpressure",
           "backpressure": {"note": "cap full: system backpressure", "inflight_cap": 256, "max_inflight": 256}}
    new = stats.hold_tool_limit(sat, [st("h0", 559, 363, inflight=256)], 5000)
    assert new["label"] == stats.TOOL_LIMIT_HOLD and new["engine_label"] == sat["label"]
    assert new["saturated"] is True and new["stop_reason"] == "backpressure" and "backpressure" not in new
    assert "backpressure" not in new["cap_full"]["note"]
    # the reading step broke the target: D-93 does not apply
    assert stats.hold_tool_limit(sat, [st("h0", 559, 6000, inflight=256)], 5000) is None
    assert stats.hold_tool_limit({"label": "saturated: slo"}, [], 5000) is None


def test_toollimit_judge_sweep_and_hold():
    res = {"slo_p99_ms": 5000, "max_error_rate": 0.001, "reading": {"max_rate_at_slo": 493.6},
           "steps": [st("15.8%", 493.6, 200), st("17.7%", 553.7, 469, inflight=256),
                     st("19.9%", 621.7, 9100, inflight=256)]}
    j = toollimit.judge("sweep", res)
    assert j["knee"]["knee_rps"] == 553.7 and j["knee"]["engine_knee_rps"] == 493.6
    assert j["knee"]["label"] == "at least 553.7 req/s (tool limit)"
    hold = {"holds": {"TC-CON-01": {"slo_p99_ms": 1000, "steps": [st("TC-CON-01-hold0", 186.4, 200, inflight=256)],
                                    "saturation": {"saturated": True, "reading_inflight_cap_hit": True,
                                                   "reading_step": "TC-CON-01-hold0",
                                                   "label": "saturated: backpressure (cap full at the reading step)"}}}}
    jh = toollimit.judge("hold", hold)
    assert jh["parts"]["hold TC-CON-01"]["label"] == stats.TOOL_LIMIT_HOLD
    # a sweep without a tool limit is not touched
    assert toollimit.judge("sweep", {"slo_p99_ms": 1000, "steps": [st("a", 10, 100), st("b", 11, 2000)]}) is None


# ------------------------------------------------------------------------------------------- fixture runs
def _unit(run, name, result=None, validation=None, requests=None, gates=None, params=None, typ=None):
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
    _unit(r, "r1-TC-VAL-01-both", validation={
        "summary": {"S1": {"scored": True}, "QA1": {"scored": True}, "A9": {"scored": True}},
        "entries": [_entry("S1", "a", 50, 10), _entry("S1", "a", 40, 1), _entry("QA1", "q1", 100, 10),
                    _entry("A9", "z", 30, 10)]})
    _unit(r, "r1-TC-VAL-02-both", validation={"entries": [
        _entry("S1", "b", 60, 10), _entry("QA1", "q1", 100, 10), _entry("QA1", "q2", 120, 10, "2026-01-07 23:30:00", "2026-01-07 23:45:00")]})
    with open(os.path.join(r, "r1-TC-VAL-02-both", "a1", "answers-ch.jsonl"), "w") as f:
        f.write(json.dumps({"qid": "QA1", "literal_key": "q1", "rows": [[700]]}) + "\n")
        f.write(json.dumps({"qid": "QA1", "literal_key": "q2", "rows": [[300]]}) + "\n")
    for s in ("os", "ch"):
        _unit(r, "r1-TC-SER-01-%s" % s, result={"queries": {"QA1": {"hot": [80.0, 90.0] if s == "os" else [10.0]}}},
              requests=[{"qid": "A9", "purpose": "hot", "status": "ok", "n_rows": 0}] * 4
              + [{"qid": "S1", "purpose": "hot", "status": "ok", "n_rows": 3}] * 4)
        _unit(r, "r1-TC-ING-01-%s" % s, params={"targets": {"os": ["qlogs"], "ch": ["logs"]},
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


def test_headline_second_reading_from_first_executions(run):
    h = readings.headline([run])
    rec = h["rounds"]["x-t0-r1"]
    assert rec["published"]["overall"] == pytest.approx((4.0 * 9.0 * 2.0) ** (1 / 3))
    # S1: first executions a (50/10) and b (60/10): medians 55 / 10; the repeat of a is not counted
    assert rec["second"]["per_query"]["S1"] == pytest.approx(5.5) and rec["second"]["source"] == "TC-VAL"
    assert h["merged"]["second"]["overall"] == pytest.approx(rec["second"]["overall"])
    assert "model" not in rec                      # no CH query log in the fixture


def test_published_readings_find_a_round_report_the_campaign_built(run, tmp_path):
    # a run folder without report/: the campaign report builds the round report in <out>/rounds/<run id>/ (the run
    # folder is read-only), and the published readings must read it there, or the round drops out of the headline
    from obench.report import campaign
    rounds = str(tmp_path / "out" / "rounds")
    os.makedirs(os.path.join(rounds, "x-t0-r1"))
    os.replace(os.path.join(run, "report", "report.json"), os.path.join(rounds, "x-t0-r1", "report.json"))
    os.rmdir(os.path.join(run, "report"))
    assert readings.published_ratios(run) == {}
    assert readings.published_ratios(run, rounds) == {"S1": 4.0, "QA1": 9.0, "A9": 2.0}
    h = readings.headline([run], built_dir=rounds)
    assert h["rounds"]["x-t0-r1"]["published"]["overall"] == pytest.approx((4.0 * 9.0 * 2.0) ** (1 / 3))
    assert h["merged"]["published"]["per_round"] == [pytest.approx((4.0 * 9.0 * 2.0) ** (1 / 3))]
    assert readings.empty_answers([run], rounds)["without"]["overall"] == pytest.approx((4.0 * 9.0) ** 0.5)
    rd = campaign.readings_doc([run], [], _units(run), built_dir=rounds)
    assert rd["headline"]["rounds"]["x-t0-r1"]["published"]["overall"] == pytest.approx(
        (4.0 * 9.0 * 2.0) ** (1 / 3), rel=1e-3)
    assert rd["empty"]["without"]["overall"] == pytest.approx((4.0 * 9.0) ** 0.5, rel=1e-3)


def test_headline_uses_tc_ser_04_when_the_round_ran_it(run):
    _unit(run, "r1-TC-SER-04-ch", result={"queries": {"QA1": {"hot": [20.0, 20.0]}}})
    rec = readings.headline([run])["rounds"]["x-t0-r1"]
    assert rec["second"]["source"] == "TC-SER-04" and rec["second"]["per_query"] == {"QA1": pytest.approx(85.0 / 20.0)}


def test_empty_answers_and_ratios_without_them(run):
    e = readings.empty_answers([run])
    assert e["flagged"] == {"A9": 1.0} and e["ranges"]["A9"] == {"os": [1.0, 1.0], "ch": [1.0, 1.0]}
    assert e["without"]["overall"] == pytest.approx((4.0 * 9.0) ** 0.5)


def test_scope_comparable_and_notes(run, tmp_path):
    units = _units(run)
    q = readings.qlogs_scope([run], units)
    assert (q["t0"], q["t1"], q["hours"], q["rows"], q["windows"]) == (
        "2026-01-07 23:30:00", "2026-01-08 00:00:00", 0.5, 1000, 2)
    c = readings.comparable(units)
    assert c["TC-ING-01"] == {"same": False, "targets": {"os": ["qlogs"], "ch": ["logs"]}}
    # notes on a published page: section added, values kept, rerun rebuilds from the kept original
    rep = tmp_path / "pub"
    rep.mkdir()
    page = '<html><body><h2 id="across">Across</h2><h3>Ingest</h3><p>9.99</p></body></html>'
    (rep / "index.html").write_text(page)
    (rep / "campaign-report.json").write_text('{"x": 1}')
    for _ in range(2):
        assert notes.main(["--report", str(rep), "--campaign", run]) == 0
    html = (rep / "index.html").read_text()
    assert html.count('id="review-notes"') == 1 and "<p>9.99</p>" in html and "Not comparable" in html
    assert "<!--x:" not in html and (rep / "index.pre-notes.html").read_text() == page
    assert (rep / "campaign-report.json").read_text() == '{"x": 1}'
    assert json.loads((rep / "review-notes.json").read_text())["readings"]["comparable"]["TC-ING-01"]["same"] is False


def test_future_ser05_drain_g20_render(run):
    _unit(run, "r1-TC-SER-05-os", result={"queries": {"QA1": {"hot": [30.0, 30.0]}}, "answers": {"QA1": "match"}})
    _unit(run, "r1-TC-CON-01-os", typ="sweep", result={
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


def test_campaign_tests_sweep_shows_the_d93_knee():
    from obench.report import campaign_tests
    u = {"system": "ch", "round": 2, "test": "TC-CON-04", "status": "done", "dir": None, "type": "sweep",
         "result": {"slo_p99_ms": 5000, "reading": {"max_rate_at_slo": 493.55}, "steps": [st("17.7%", 553.7, 469)]},
         "d93": {"knee": {"knee_rps": 553.7, "text": "at least 553.7 (tool limit)", "engine_knee_rps": 493.56,
                          "label": "at least 553.7 req/s (tool limit)"}}}
    data = {}
    html = campaign_tests.sec_sweep([u], [2], data)
    js = data["sweeps"]["TC-CON-04"]["ch"]
    assert js["2"]["knee_rps"] == 553.7 and js["2"]["knee_lower_bound"] and js["merged"]["lower_bound"]
    assert "at least 553.7 (tool limit)" in html and "engine: knee 494 req/s" in html

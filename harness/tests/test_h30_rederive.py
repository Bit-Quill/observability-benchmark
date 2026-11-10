# SPDX-License-Identifier: Apache-2.0
"""H-30: the D-77 verdict judges the step above the knee from all its samples (first run and knee repeats), the rule
the sweep reading uses; an offline re-derivation writes an overlay and never touches the run folder."""
import hashlib
import json
import os
import re

from obench import rederive_d77 as R
from obench.drivers.load import knee_reading
from obench.saturation import d77_failures, verdict
from obench.stats import merge_samples

SLO = 2000.0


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
CH = [_s("2.5%", 28.0, 28.1, 300.0, 50.0, 15, 0.35),
      _s("3.54%", 40.0, 40.5, 500.0, 70.0, 28, 0.28),
      _s("4.2%", 48.0, 48.2, 700.0, 83.0, 41, 0.38),
      _s("4.59%", 52.0, 52.1, 1300.0, 89.0, 64, 0.37),
      _s("4.59%", 52.0, 52.6, 16000.0, 90.0, 256, 8700.0, rep=1),
      _s("4.59%", 52.0, 51.8, 5500.0, 89.0, 198, 1300.0, rep=2),
      _s("5%", 57.0, 56.6, 4200.0, 96.0, 109, 0.33),
      _s("10%", 114.0, 115.0, 230000.0, 100.0, 256, 228000.0)]


def test_r2_con02_reading_and_verdict_agree_from_all_samples():
    for steps, knee, above, p99 in ((OS, "7.07%", "8.41%", 2100.0), (CH, "4.2%", "4.59%", 5500.0)):
        r = knee_reading(steps, SLO, 0.001)
        assert r["best"]["step"] == knee and r["first_failing_step"] == above       # the reading's median rule
        v = verdict(steps, knee, SLO, 0.001, 5.0)
        assert v["saturated"] and v["step_above"] == above and "slo" in v["stop_reason"], v
        assert v["step_above_samples"] == 3 and abs(v["step_above_p99_ms"] - p99) < 0.01
        assert v["label"].startswith("saturated: slo")
    # the ClickHouse repeat with every slot taken is backpressure, the other repeat lagged with free slots: one of three
    # samples is a client limit, so the step is not a client limit
    assert "client limit" not in verdict(CH, "4.2%", SLO, 0.001, 5.0)["label"]


def test_the_engine_rule_judged_only_the_first_sample():
    first_only = [s for s in OS if not s.get("repeat")]
    v = verdict(first_only, "7.07%", SLO, 0.001, 5.0)
    assert not v["saturated"] and v["label"] == "not saturated: the step above met every limit"


def test_a_step_above_that_meets_every_limit_on_every_sample_is_still_not_saturated():
    steps = [dict(s) for s in OS]
    for s in steps:
        if s["step"] == "8.41%":
            s["p99_ms"] = {None: 1900.0, 1: 1910.0, 2: 1950.0}[s.get("repeat")]
    v = verdict(steps, "7.07%", SLO, 0.001, 5.0)
    assert not v["saturated"] and v["label"] == "not saturated: the step above met every limit"
    assert v["step_above_samples"] == 3 and v["step_above_p99_ms"] == 1910.0
    res = {"steps": steps, "saturation": v, "ramp": {"stop": "saturated"}}
    assert d77_failures("sweep", res) == ["not saturated: the step above met every limit"]


def test_merge_samples_is_the_reading_rule_and_single_samples_are_unchanged():
    m = merge_samples([s for s in OS if s["step"] == "8.41%"])
    assert m["p99_ms"] == 2100.0 and m["samples"] == 3 and m["sample_p99_ms"] == [1900.0, 2100.0, 2300.0]
    one = merge_samples([OS[0]])
    assert {k: one[k] for k in OS[0]} == OS[0] and one["samples"] == 1
    assert merge_samples([dict(OS[0], p99_ms=None)])["p99_ms"] == float("inf")


def _unit(run, name, typ, res, status, attempt_extra=None):
    d = run / name / "a1"
    d.mkdir(parents=True)
    parts = name.split("-")
    att = {"attempt": 1, "status": status, "round": int(parts[0][1:]), "test": "-".join(parts[1:-1]),
           "system": parts[-1], "gates_failed": [], "result_status": "ok", **(attempt_extra or {})}
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [att], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": att["test"], "system": att["system"],
                                                 "round": att["round"]}))
    (d / "result.json").write_text(json.dumps(res))


def _tree_hash(root):
    h = hashlib.sha256()
    for dp, _, fs in sorted(os.walk(root)):
        for f in sorted(fs):
            p = os.path.join(dp, f)
            h.update(p.encode() + open(p, "rb").read() + str(os.path.getmtime(p)).encode())
    return h.hexdigest()


def test_rederive_writes_an_overlay_and_never_touches_the_runs(tmp_path):
    main, post = tmp_path / "runs" / "stk1-t0-r2", tmp_path / "runs" / "stk1-t0-r2-tp"
    for steps, sys_ in ((OS, "os"), (CH, "ch")):
        knee = "7.07%" if sys_ == "os" else "4.2%"
        old = verdict([s for s in steps if not s.get("repeat")], knee, SLO, 0.001, 5.0)
        res = {"status": "ok", "slo_p99_ms": SLO, "max_error_rate": 0.001, "lateness_limit_ms": 5.0, "steps": steps,
               "reading": {"best": {"step": knee}}, "saturation": old, "ramp": {"stop": "saturated"},
               "d77": {"failed": True, "reasons": [old["label"]]}}
        _unit(main, "r2-TC-CON-02-%s" % sys_, "sweep", res, "failed")
        hold = {"status": "ok", "d77": {"failed": True, "reasons": ["the source knee did not saturate the system"]},
                "holds": {"TC-CON-02": {"saturation_inherit": old, "skipped": None,
                                                        "steps": [_s("h0", 16.9, 16.9, 1500.0, 50.0, 20, 0.3)],
                                                        "saturation_reading_step": "h0"}}}
        _unit(post, "r2-TC-HOLD-01-%s" % sys_, "hold", hold, "failed")
    _unit(main, "r2-TC-CON-01-os", "sweep", {"status": "ok", "steps": [OS[0], OS[-1]], "slo_p99_ms": SLO,
                                              "reading": {"best": {"step": "5%"}}, "ramp": {"stop": "saturated"},
                                              "saturation": {"saturated": True, "label": "saturated: slo"}}, "done")
    before = _tree_hash(tmp_path / "runs")
    out = tmp_path / "overlays" / "h30" / "full-m-v1.json"
    assert R.main([str(main), str(post), "--out", str(out)]) == 0
    assert _tree_hash(tmp_path / "runs") == before                         # nothing in the run folders changed
    ov = json.loads(out.read_text())
    u = ov["units"]["stk1-t0-r2/r2-TC-CON-02-os"]
    assert u["engine_status"] == "failed" and u["status"] == "done" and u["d77"] == [] and u["changed"]
    assert u["engine_label"] == "not saturated: the step above met every limit"
    assert u["label"].startswith("saturated: slo") and u["step_above_sample_p99_ms"] == [1900.0, 2100.0, 2300.0]
    assert ov["units"]["stk1-t0-r2/r2-TC-CON-02-ch"]["status"] == "done"
    h = ov["units"]["stk1-t0-r2-tp/r2-TC-HOLD-01-os"]
    assert h["engine_status"] == "failed" and h["status"] == "done" and "inherits" in h["notes"][0]
    assert not ov["units"]["stk1-t0-r2/r2-TC-CON-01-os"]["changed"]
    assert set(R.overlay_index(ov)) == {("stk1-t0-r2", "r2-TC-CON-02-os"), ("stk1-t0-r2", "r2-TC-CON-02-ch"),
                                        ("stk1-t0-r2-tp", "r2-TC-HOLD-01-os"), ("stk1-t0-r2-tp", "r2-TC-HOLD-01-ch")}
    # refuses to write inside a run folder
    import pytest
    with pytest.raises(SystemExit):
        R.main([str(main), "--out", str(main / "x.json")])


def test_the_merged_report_shows_the_rederived_status_beside_the_engines(tmp_path):
    from obench.report.campaign import build_campaign
    main = tmp_path / "runs" / "stk1-t0-r2"
    old = verdict([s for s in OS if not s.get("repeat")], "7.07%", SLO, 0.001, 5.0)
    _unit(main, "r2-TC-CON-02-os", "sweep", {
        "status": "ok", "slo_p99_ms": SLO, "max_error_rate": 0.001, "lateness_limit_ms": 5.0, "steps": OS,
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

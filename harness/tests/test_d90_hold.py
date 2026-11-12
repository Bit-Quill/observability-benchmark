# SPDX-License-Identifier: Apache-2.0
"""D-90: TC-HOLD-01 verdicts. A hold whose source sweep has no knee is not applicable and does not fail the unit; a
hold inherits its source's re-derived (H-30) verdict; a hold held below its knee is judged by the windows of the step
above it. A hold whose own steps broke the target stays "not sustained". Synthetic values only."""
import json

from obench import rederive_d77, rederive_g06
from obench.saturation import HOLD_NA, d77_failures, hold_window_verdict, verdict

SLO = 1000.0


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
    return {"slo_p99_ms": SLO, "max_error_rate": 0.001, "knee_rps": 10.0, "steps": steps,
            "saturation_reading_step": held, "reading": {"best": {"step": held} if held else None},
            "sustained_rps": sustained, "label": "max sustained" if sustained else "not sustained at >= 81% of the knee",
            "saturation_inherit": {"saturated": src_sat, "label": "saturated: slo" if src_sat else
                                   "not saturated: the step above met every limit"}}


def test_no_knee_in_the_source_is_not_applicable_but_a_missing_source_fails():
    res = {"holds": {"A": {"skipped": "A has no knee"}, "B": {"skipped": "B has no knee", "na": True},
                     "C": _hold(HELD90, "A-hold1", 9.0)}}
    assert d77_failures("hold", res) == []
    res["holds"]["D"] = {"skipped": "no D result on ch"}
    f = d77_failures("hold", res)
    assert len(f) == 1 and "no D result" in f[0]


def test_held_below_the_knee_is_judged_by_the_windows_of_the_step_above():
    sat = verdict(HELD90, "A-hold1", SLO, 0.001, 5.0)
    assert not sat["saturated"] and sat["step_above"] == "A-hold0"          # whole-step p99 900 ms met the target
    new = hold_window_verdict(_hold(HELD90, "A-hold1", 9.0), sat, 5.0)
    assert new["saturated"] and new["label"].startswith("saturated: slo (window 1 of the step above")
    assert new["windows_broken"] == [1] and new["engine_label"] == sat["label"]
    # a client limit at the step above is no saturation evidence
    bad = [dict(HELD90[0], lag_p99_ms=50.0), HELD90[1]]
    assert not hold_window_verdict(_hold(bad, "A-hold1", 9.0), verdict(bad, "A-hold1", SLO, 0.001, 5.0), 5.0)[
        "saturated"]


def _unit(run, name, typ, res, status, gates=()):
    d = run / name / "a1"
    d.mkdir(parents=True)
    p = name.split("-")
    att = {"attempt": 1, "status": status, "round": int(p[0][1:]), "test": "-".join(p[1:-1]), "system": p[-1],
           "gates_failed": list(gates), "result_status": "ok"}
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [att], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": typ, "test": att["test"], "system": att["system"],
                                                 "round": att["round"]}))
    (d / "result.json").write_text(json.dumps(res))


def _sweep(knee_ok, sat_ok):
    s = [{"step": "1%", "offered_rps": 9.0, "achieved_rps": 9.0, "p99_ms": 500.0, "error_rate": 0.0,
          "sys_cpu_pct": 50.0, "lag_p99_ms": 0.3, "client_cpu_pct": 1.0},
         {"step": "2%", "offered_rps": 18.0, "achieved_rps": 18.0, "p99_ms": 3000.0 if sat_ok else 900.0,
          "error_rate": 0.0, "sys_cpu_pct": 70.0, "lag_p99_ms": 0.3, "client_cpu_pct": 1.0}]
    if not knee_ok:
        s[0]["p99_ms"] = 3000.0
    sat = verdict(s, "1%" if knee_ok else None, SLO, 0.001, 5.0)
    return {"status": "ok", "slo_p99_ms": SLO, "steps": s, "reading": {"best": {"step": "1%"} if knee_ok else None},
            "saturation": sat, "ramp": {"stop": "saturated"}}


def test_overlay_rederives_a_hold_unit(tmp_path):
    main, post = tmp_path / "stk1-t0-r2", tmp_path / "stk1-t0-r2-tp"
    _unit(main, "r2-TC-CON-01-ch", "sweep", _sweep(True, True), "done")
    _unit(main, "r2-TC-CON-03-ch", "sweep", _sweep(False, True), "invalid")
    held = _hold(HELD90, "A-hold1", 9.0)
    held["saturation"] = verdict(HELD90, "A-hold1", SLO, 0.001, 5.0)
    nots = _hold(NOT_SUST, None, None)
    res = {"status": "ok", "holds": {"TC-CON-01": held, "TC-CON-02": nots,
                                     "TC-CON-03": {"skipped": "TC-CON-03 has no knee"}},
           "d77": {"failed": True, "reasons": ["hold TC-CON-03: no knee to hold (TC-CON-03 has no knee)"]}}
    _unit(post, "r2-TC-HOLD-01-ch", "hold", res, "failed")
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


def test_a_gate_failure_keeps_the_unit_invalid(tmp_path):
    post = tmp_path / "stk1-t0-r1-tp"
    res = {"status": "ok", "holds": {"TC-CON-03": {"skipped": "TC-CON-03 has no knee"}},
           "d77": {"failed": True, "reasons": ["hold TC-CON-03: no knee to hold (TC-CON-03 has no knee)"]}}
    _unit(post, "r1-TC-HOLD-01-os", "hold", res, "failed", gates=["G-06"])
    u = rederive_d77.rederive([str(post)])["units"]["stk1-t0-r1-tp/r1-TC-HOLD-01-os"]
    assert u["status"] == "invalid" and u["d77"] == []

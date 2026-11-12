# SPDX-License-Identifier: Apache-2.0
"""D-77: every throughput test ramps until each system saturates; a test that does not saturate the system fails."""
from obench.drivers.load import knee_reading, ramp, step_saturation
from obench.saturation import d77_failures, verdict


class _Clock:
    def __init__(self):
        self.t = 0

    def now_ns(self):
        return self.t


class _Ctx:
    def __init__(self):
        self.clock = _Clock()


def _step(name, rate, p99, lag=0.3, err=0.0, cap=False, ach=None):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate if ach is None else ach, "p99_ms": p99,
            "error_rate": err, "lag_p99_ms": lag, "inflight_cap_full": cap, "client_cpu_pct": 5.0}


def _system(limit_rps, step_s=240, lag=0.3):
    """A system whose p99 stays at 30 ms up to `limit_rps`, then breaks the SLO."""
    calls = []

    def run(ctx):
        def one(rate, name):
            ctx.clock.t += int(step_s * 1e9)
            calls.append(rate)
            return _step(name, rate, 30.0 if rate <= limit_rps else 5000.0, lag=lag)
        return one
    return run, calls


def test_the_ramp_extends_until_the_system_saturates_and_the_knee_is_below():
    ctx = _Ctx()
    steps = [_step("a", 100, 20), _step("b", 200, 25)]
    order = ["a", "b"]
    run, calls = _system(700)
    rp = ramp(ctx, {}, steps, order, run(ctx), 1000, 0.001)
    assert rp["stop"] == "saturated" and rp["reasons"] == ["slo"]
    assert calls == [300.0, 450.0, 675.0, 1012.5] and order[-1] == "x4"
    r = knee_reading(steps, 1000, 0.001)
    assert r["best"]["step"] == "x3" and r["saturating_step"] == "x4"


def test_client_limit_stops_the_ramp_and_fails_the_unit():
    ctx = _Ctx()
    steps = [_step("a", 100, 20, lag=9.0)]
    rp = ramp(ctx, {}, steps, ["a"], _system(10_000)[0](ctx), 1000, 0.001)
    assert rp["stop"] == "client limit"
    sw = {"steps": steps, "ramp": rp, "reading": knee_reading(steps, 1000, 0.001)}
    sw["saturation"] = verdict(steps, "a", 1000, 0.001, 5)
    fails = d77_failures("sweep", sw)
    assert fails and "not saturated" in fails[0] and "client limit" in fails[0]


def test_step_and_rate_caps_fail_the_unit():
    ctx = _Ctx()
    steps = [_step("a", 100, 20)]
    rp = ramp(ctx, {"ramp_max_steps": 3}, steps, ["a"], _system(10 ** 9)[0](ctx), 1000, 0.001)
    assert rp["stop"] == "step cap (3 extra steps)" and len(rp["extra_steps"]) == 3
    sw = {"steps": steps, "ramp": rp, "saturation": verdict(steps, steps[-1]["step"], 1000, 0.001, 5)}
    assert d77_failures("sweep", sw)
    ctx2 = _Ctx()
    st2 = [_step("a", 100, 20)]
    rp2 = ramp(ctx2, {"ramp_max_rps": 300}, st2, ["a"], _system(10 ** 9)[0](ctx2), 1000, 0.001)
    assert rp2["stop"].startswith("rate cap") and len(rp2["extra_steps"]) == 2
    ctx3 = _Ctx()
    st3 = [_step("a", 100, 20)]
    rp3 = ramp(ctx3, {"ramp_max_s": 500}, st3, ["a"], _system(10 ** 9, step_s=300)[0](ctx3), 1000, 0.001)
    assert rp3["stop"].startswith("time cap") and len(rp3["extra_steps"]) == 2


def test_saturated_passes_with_the_knee():
    ctx = _Ctx()
    steps = [_step("a", 100, 20), _step("b", 200, 25)]
    rp = ramp(ctx, {}, steps, ["a", "b"], _system(250)[0](ctx), 1000, 0.001)
    r = knee_reading(steps, 1000, 0.001)
    sat = verdict(steps, r["best"]["step"], 1000, 0.001, 5)
    assert rp["stop"] == "saturated" and r["best"]["step"] == "b" and sat["saturated"]
    assert d77_failures("sweep", {"steps": steps, "ramp": rp, "reading": r, "saturation": sat}) == []
    # backpressure (every in-flight slot taken) and a throughput shortfall count as saturation too
    assert step_saturation(_step("c", 300, 30, cap=True), 1000, 0.001, 5)[0] == ["backpressure"]
    assert step_saturation(_step("c", 300, 30, ach=200), 1000, 0.001, 5)[0] == ["throughput"]


def test_a_hold_on_a_failed_knee_fails():
    failed = {"saturated": False, "label": "not saturated: client limit"}
    res = {"holds": {"TC-CON-04": {"steps": [_step("h", 100, 20)], "saturation_inherit": failed},
                     "TC-CON-05@50": {"skipped": "TC-CON-05@50 has no knee"}}}
    f = d77_failures("hold", res)
    # D-90: the hold with no knee in its source sweep is not applicable and does not fail the unit
    assert len(f) == 1 and "source knee did not saturate" in f[0]
    ok = {"holds": {"TC-CON-04": {"steps": [_step("h", 100, 20)], "saturation_inherit": {"saturated": True}}}}
    assert d77_failures("hold", ok) == []


def test_a_peak_must_end_on_a_system_criterion():
    assert d77_failures("peak", {"peaks": {"TC-CON-04": {"steps": [_step("p", 1, 1)], "stop": "client limit (lag)",
                                                         "ramp": {"stop": "client limit (lag)"}}}})
    assert d77_failures("peak", {"peaks": {"TC-CON-04": {"steps": [_step("p", 1, 1)], "stop": "errors > 1%",
                                                         "ramp": {"stop": "saturated"},
                                                         "saturation": {"label": "saturated: errors"}}}}) == []


def test_replay_of_the_tier_s_probe_on_clickhouse_extends():
    """Tier S SAT-PROBE on ClickHouse (quick run 11): 50 to 1,600 req/s, p99 13.6-31.5 ms, every slot free, lag
    0.23-0.33 ms. Under D-75 that was `not saturated: no step above the reading`; under D-77 the ramp adds steps."""
    ctx = _Ctx()
    rates, p99s = [50, 100, 200, 400, 800, 1600], [13.6, 14.0, 15.2, 18.9, 24.4, 31.5]
    steps = [_step("probe-%d" % k, r, p, lag=0.3) for k, (r, p) in enumerate(zip(rates, p99s))]
    before = verdict(steps, "probe-5", 1000, 0.01, 5)
    assert not before["saturated"] and "no step above" in before["label"]
    run, calls = _system(3000)
    rp = ramp(ctx, {}, steps, [s["step"] for s in steps], run(ctx), 1000, 0.01, prefix="probe-")
    assert calls[0] == 2400.0 and rp["stop"] == "saturated" and rp["saturated_at"] == "probe-x2"


def test_m_core_q_plan_scope():
    """D-78: the reduced M plan runs suite Q and its throughput tests on the qlogs index and the CH logs table; D-98:
    TC-VAL-02 (with G-20) runs in the round, right after TC-VAL-01."""
    import os
    from obench import catalog
    from obench.cli import load_plan
    plan, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q.yaml"))
    ids = [t.id for t in plan.tests]
    assert set(ids) == {"TC-ENV-01", "TC-ENV-02", "TC-ENV-03", "TC-ENV-04", "TC-CAL-01", "COMPAT", "TC-ING-01",
                        "TC-STO-01", "TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04", "TC-SER-05",
                        "SAT-PROBE", "TC-CON-04", "TC-CAP-01", "TC-HOLD-01", "TC-PEAK-01"}
    t = {x.id: x for x in plan.tests}
    # D-99: logs on both systems scored; D-100: qlogs_tpl loaded beside qlogs
    assert t["TC-ING-01"].params["targets"] == {"os": ["logs", "qlogs", "qlogs_tpl"], "ch": ["logs"]}
    assert t["TC-ING-01"].params["scored_targets"] == ["logs"]
    assert t["SAT-PROBE"].params["query"] == "QA1" and t["TC-CON-04"].params["mix"] == "M-Q"
    assert len(t["TC-SER-01"].queries) >= 25 and all(q.startswith("Q") for q in t["TC-SER-01"].queries)
    assert t["TC-HOLD-01"].params["of"] == ["TC-CON-04"] and t["TC-PEAK-01"].params["of"] == ["TC-CON-04"]


def _peak_result(last):
    """A TC-PEAK-01 part as run_peak writes it: the planned +25% steps, then x1.5 steps up to the one the ramp
    stopped on, which is also the highest achieved rate (the peak), so no step lies above it."""
    steps = [_step("TC-CON-04-175%", 350, 29.8), _step("TC-CON-04-200%", 400, 29.0),
             _step("TC-CON-04-x1", 600, 32.8), _step("TC-CON-04-x2", 900, 35.4), last]
    return {"peaks": {"TC-CON-04": {"steps": steps, "slo_p99_ms": 1000, "max_error_rate": 0.01, "capacity_rps": 200,
                                    "stop": "p99 > 10x the target",
                                    "ramp": {"stop": "saturated", "reasons": ["p99 > 10x the target"]},
                                    "peak": {"step": last["step"]}, "reading": {"best": {"step": last["step"]}},
                                    "saturation_reading_step": last["step"]}},
            "lateness_limit_ms": 5.0}


def test_a_peak_that_stopped_on_its_top_step_is_saturated_there(tmp_path):
    """Replay of the tier S TC-PEAK-01 on ClickHouse (quick run on the D-77 code): the top step 2,025 req/s had
    p99 10,632 ms and every in-flight slot taken, the ramp stopped there, and it is also the peak. Before, the
    verdict read `not saturated: no step above the reading`; the step the ramp stopped on is the evidence."""
    from obench.saturation import annotate
    top = _step("TC-CON-04-x3", 2025, 10632.0, lag=1026.8, cap=True, ach=2018.5)
    r = annotate(str(tmp_path), "ch", _peak_result(top))
    sat = r["peaks"]["TC-CON-04"]["saturation"]
    assert sat["saturated"] and sat["label"].startswith("saturated: p99 > 10x the target")
    assert sat["peak_stop_step"] == "TC-CON-04-x3" and sat["backpressure"]["step"] == "TC-CON-04-x3"
    assert d77_failures("peak", r) == []


def test_a_peak_stopped_with_a_lagging_client_and_free_slots_is_a_client_limit(tmp_path):
    from obench.saturation import annotate
    top = _step("TC-CON-04-x3", 2025, 10632.0, lag=40.0, cap=False)
    r = annotate(str(tmp_path), "ch", _peak_result(top))
    sat = r["peaks"]["TC-CON-04"]["saturation"]
    assert not sat["saturated"] and sat["label"] == "not saturated: client limit"
    assert d77_failures("peak", r)


def test_one_cap_full_rule_and_shared_limits():
    """D-76: the in-flight cap counts as full from the recorded flag, or from max_inflight against the cap for a
    record without it; gates, the D-77 verdict and the sample merge use that one rule and the same limits."""
    from obench import gates, saturation, stats
    assert gates.cap_full is saturation.cap_full is stats.cap_full
    assert stats.cap_full({"inflight_cap_full": False, "inflight_cap": 4, "max_inflight": 9}) is False
    assert stats.cap_full({"inflight_cap": 4, "max_inflight": 4}) is True
    assert stats.cap_full({"inflight_cap": 0, "max_inflight": 4}) is False
    assert stats.cap_full({"max_inflight": 4}) is False
    assert saturation.CLIENT_CPU_LIMIT == gates.CLIENT_CPU_LIMIT == 70.0 and stats.LATENESS_MS_DEFAULT == 5.0

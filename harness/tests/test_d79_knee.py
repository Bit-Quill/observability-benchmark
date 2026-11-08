# SPDX-License-Identifier: Apache-2.0
"""D-79: two-sided knee search for the sweeps (TC-CON-0x), TC-HOLD-01 at that knee, TC-PEAK-01 from the first
saturated step, counting OK responses only."""
from types import SimpleNamespace

import pytest

from obench.drivers import throughput
from obench.drivers.load import knee_reading, knee_search
from obench.saturation import d77_failures, verdict

SLO, ERR = 2000.0, 0.001


class _Clock:
    def __init__(self):
        self.t = 0

    def now_ns(self):
        return self.t

    def sleep(self, s):
        self.t += int(s * 1e9)


def _step(name, rate, p99, err=0.0, cap=False, ach=None):
    return {"step": name, "offered_rps": rate, "achieved_rps": rate if ach is None else ach, "p99_ms": p99,
            "error_rate": err, "lag_p99_ms": 0.3, "inflight_cap_full": cap, "client_cpu_pct": 5.0}


def _system(limit_rps):
    """p99 30 ms up to `limit_rps`, 5 s above it (and every in-flight slot taken)."""
    calls = []

    def one(rate, name):
        calls.append((name, rate))
        ok = rate <= limit_rps
        return _step(name, rate, 30.0 if ok else 5000.0, cap=not ok)
    return one, calls


def _ctx():
    return SimpleNamespace(clock=_Clock())


P = {"steps_pct": [10, 25, 40, 55, 70, 85, 100, 120, 150], "lateness_ms": 5}


def test_down_ramp_finds_a_knee_when_the_lowest_step_breaks_the_slo():
    run, calls = _system(limit_rps=12.0)              # estimate 200 req/s: the 10% step (20 req/s) is over the limit
    steps, order, rp, rec = knee_search(_ctx(), P, run, 200.0, SLO, ERR)
    names = [n for n, _ in calls]
    assert names[:3] == ["10%", "5%", "2.5%"] or names[:2] == ["10%", "5%"]
    assert rec["climb"] == ["10%"] and "lowest planned step" in rec["climb_stop"]
    assert rec["down"] == ["5%"] and rec["down_stop"] == "good step found" and not rec["fail"]
    # bisection between 10 req/s (good) and 20 req/s (saturated), at most 3 steps
    assert 1 <= len(rec["bisect"]) <= 3
    assert rec["first_bad_rps"] <= rec["last_good_rps"] * 1.1 or len(rec["bisect"]) == 3
    r = knee_reading(steps, SLO, ERR)
    assert 10.0 <= r["max_rate_at_slo"] <= 12.0
    assert rp["stop"] == "saturated" and rec["first_saturated_rps"] > 12.0
    assert order == sorted(order, key=lambda n: next(s["offered_rps"] for s in steps if s["step"] == n))
    assert verdict(steps, r["best"]["step"], SLO, ERR, 5)["saturated"]


def test_down_ramp_fails_after_six_steps_down():
    run, calls = _system(limit_rps=0.0)               # nothing meets the SLO; estimate 10000 req/s
    steps, _, _, rec = knee_search(_ctx(), P, run, 10000.0, SLO, ERR)
    assert len(rec["down"]) == 6 and "after 6 steps down" in rec["fail"]
    assert not rec["bisect"]


def test_down_ramp_fails_below_one_request_per_second():
    run, calls = _system(limit_rps=0.0)
    _, _, _, rec = knee_search(_ctx(), P, run, 20.0, SLO, ERR)   # 10% = 2 req/s, 1 req/s, then 0.5 < 1
    assert rec["down"] == ["5%"] and "under 1 req/s" in rec["fail"]
    assert min(r for _, r in calls) >= 1.0


def test_sweep_fails_the_unit_without_a_knee(monkeypatch):
    run, _ = _system(limit_rps=0.0)
    from obench.drivers import load
    monkeypatch.setattr(load, "_one_step", lambda ctx, be, w, rate, p, rc, name, seed_salt="": run(rate, name))
    monkeypatch.setattr(load, "_capacity", lambda ctx, p, w: (20.0, "test"))
    ctx = SimpleNamespace(clock=_Clock(), params=dict(P, mix="M"), backend=lambda: None, rctx=lambda: None,
                          cat=SimpleNamespace(mixes={"M": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))
    r = load.run_sweep(ctx)
    assert r["status"] == "fail" and "D-79 knee search" in r["error"]
    assert not any(s.get("repeat") for s in r["steps"])


def test_climb_stops_after_two_saturated_steps_in_a_row():
    run, calls = _system(limit_rps=90.0)              # estimate 200: 40% = 80 ok, 55% = 110 saturated
    steps, _, rp, rec = knee_search(_ctx(), P, run, 200.0, SLO, ERR)
    assert rec["climb"] == ["10%", "25%", "40%", "55%", "70%"] and rec["climb_stop"] == "2 saturated steps in a row"
    assert not rec["down"] and rp["stop"] == "saturated"
    assert all(n not in [s for s, _ in calls] for n in ("85%", "100%", "120%", "150%"))


def test_bisection_narrows_to_ten_percent_or_three_steps():
    run, calls = _system(limit_rps=95.0)              # good 80 (40%), bad 110 (55%): 110/80 = 1.375
    steps, _, _, rec = knee_search(_ctx(), P, run, 200.0, SLO, ERR)
    assert 1 <= len(rec["bisect"]) <= 3
    assert rec["first_bad_rps"] <= rec["last_good_rps"] * 1.1 or len(rec["bisect"]) == 3
    assert rec["last_good_rps"] <= 95.0 < rec["first_bad_rps"]
    r = knee_reading(steps, SLO, ERR)
    assert r["max_rate_at_slo"] == pytest.approx(rec["last_good_rps"])
    # the first saturated step is the lowest saturated one, a bisection step when it saturated
    assert rec["first_saturated_rps"] == pytest.approx(rec["first_bad_rps"])
    run2, calls2 = _system(limit_rps=95.0)
    _, _, _, rec2 = knee_search(_ctx(), dict(P, refine_steps=0), run2, 200.0, SLO, ERR)
    assert not rec2["bisect"] and rec2["bisect_stop"] == "0 bisection steps"


def test_no_saturation_in_the_plan_hands_over_to_the_d77_ramp():
    run, calls = _system(limit_rps=500.0)
    steps, _, rp, rec = knee_search(_ctx(), P, run, 200.0, SLO, ERR)
    assert rec["climb_stop"] == "every planned step ran" and rp["extra_steps"]
    assert rp["stop"] == "saturated" and rec["first_saturated_rps"] > 500.0
    assert rec["bisect"]


# measured: r1-TC-CON-04-os on hv1c (round 1, m-core-q, M-Q SLO p99 2 s), from requests.parts at 22:4xZ; the
# 25%..150% steps failed mostly with 403 "Signature expired" (fixed by D-79 fix A)
HV1C_EST = 210.4
HV1C = {10: (20.68, 4966.5, 0.0), 25: (52.36, 304906.5, 0.0057), 40: (44.87, 319960.8, 0.468),
        55: (33.16, 320480.8, 0.710), 70: (22.96, 322025.2, 0.844), 85: (23.07, 321993.6, 0.871),
        100: (24.11, 321599.8, 0.886), 120: (22.56, 323667.8, 0.911), 150: (12.3, 322431.0, 0.931)}


def test_replay_of_the_hv1c_os_steps():
    """The recorded steps of the failed sweep: the new search runs the 10% step, sees it break the SLO, and steps
    down instead of climbing into the overload. Below 10% the replay models p99 growing with the square of the rate
    from the measured 10% point (p99 4,966 ms at 20.7 req/s)."""
    calls = []

    def run(rate, name):
        calls.append(name)
        pct = round(100.0 * rate / HV1C_EST, 6)
        hit = next((v for k, v in HV1C.items() if abs(k - pct) < 1e-6), None)
        if hit:
            ach, p99, err = hit
            return _step(name, rate, p99, err=err, ach=ach)
        return _step(name, rate, 4966.5 * (rate / 20.68) ** 2)
    steps, _, rp, rec = knee_search(_ctx(), dict(P, min_rate_rps=1.0), run, HV1C_EST, SLO, ERR)
    assert calls[0] == "10%" and "25%" not in calls      # no planned step above the first saturated one
    assert rec["down"] and not rec["fail"]
    r = knee_reading(steps, SLO, ERR)
    knee = r["max_rate_at_slo"]
    assert 9.0 < knee < 13.2                              # p99 <= 2,000 ms below about 13.1 req/s in the model
    assert rec["first_saturated_rps"] <= knee * 1.1 or len(rec["bisect"]) == 3
    assert len(calls) <= 1 + 6 + 3


# ------------------------------------------------------------------------------------------------ HOLD and PEAK
def _unit_ctx(monkeypatch, src, limit_rps, params):
    clock = _Clock()
    rows = []

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        ok = rate <= limit_rps
        meas = float(p.get("measure_s", 180))
        n = max(1, int(rate * meas))
        t0 = clock.t
        for k in range(n):
            st = "ok" if ok or k % 2 else "error"
            rows.append({"step": name, "purpose": "q", "t_sched_ns": t0 + int(k * meas * 1e9 / n), "status": st,
                         "latency_corr_ms": 30.0 if ok else 9000.0, "latency_ms": 30.0})
        clock.t += int((meas + 60) * 1e9)
        ok_n = sum(1 for r in rows[-n:] if r["status"] == "ok")
        s = _step(name, rate, 30.0 if ok else 9000.0, err=0.0 if ok else 0.5, ach=ok_n / meas, cap=not ok)
        s["sent_rps"] = n / meas
        return s
    monkeypatch.setattr(throughput, "_one_step", one)
    ctx = SimpleNamespace(clock=clock, params=params, backend=lambda: None, rctx=lambda: None, system="os",
                          scale=lambda x: float(x), result_of=lambda tid, s: src, env={"kind": "fake"},
                          rq=SimpleNamespace(rows=rows),
                          cat=SimpleNamespace(mixes={"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))
    return ctx


def _source():
    run, _ = _system(limit_rps=12.0)
    steps, order, rp, rec = knee_search(_ctx(), dict(P, knee_repeats=1), run, 200.0, SLO, ERR)
    return {"mix": "M-Q", "slo_p99_ms": SLO, "max_error_rate": ERR, "capacity_rps": 200.0, "steps": steps,
            "step_order": order, "reading": knee_reading(steps, SLO, ERR), "ramp": rp, "search": rec,
            "saturation": {"saturated": True, "label": "saturated: slo"}}


def test_hold_inherits_the_knee(monkeypatch):
    src = _source()
    knee_step = src["reading"]["best"]["step"]
    knee = next(s["offered_rps"] for s in src["steps"] if s["step"] == knee_step)
    ctx = _unit_ctx(monkeypatch, src, 12.0, {"of": ["TC-CON-04"], "hold_s": 600, "window_s": 300, "step_downs": 2})
    r = throughput.run_hold(ctx)
    h = r["holds"]["TC-CON-04"]
    assert h["knee_rps"] == pytest.approx(knee) and h["steps"][0]["offered_rps"] == pytest.approx(knee)
    assert h["sustained_rps"] == pytest.approx(knee) and h["saturation_inherit"]["saturated"]
    assert not d77_failures("hold", r)


def test_peak_starts_at_the_first_saturated_step_and_counts_ok_only(monkeypatch):
    src = _source()
    first = src["search"]["first_saturated_rps"]
    assert first < 200.0 * 1.5                           # far below 150% of the capacity estimate
    ctx = _unit_ctx(monkeypatch, src, 12.0, {"of": ["TC-CON-04"], "from_pct": 150, "step_pct": 25, "max_steps": 4,
                                             "measure_s": 180})
    r = throughput.run_peak(ctx)
    pk = r["peaks"]["TC-CON-04"]
    assert pk["steps"][0]["offered_rps"] == pytest.approx(first) and "first saturated step" in pk["start_from"]
    assert pk["start_rps"] == pytest.approx(first)
    # half of each overloaded step's answers failed: the peak reads the OK responses, not the sent ones
    s0 = pk["steps"][0]
    assert s0["achieved_rps"] == pytest.approx(s0["sent_rps"] / 2, rel=0.02)
    assert pk["peak"]["achieved_rps"] == pytest.approx(max(s["achieved_rps"] for s in pk["steps"]))
    assert pk["peak"]["achieved_rps"] < max(s["sent_rps"] for s in pk["steps"])
    assert pk["ramp"]["stop"] == "saturated"


# ------------------------------------------------------------------------------------------------ live progress
def test_live_counters_carry_the_running_step():
    from obench.rundir import Requests
    from obench.unitlive import UnitLive
    rq = Requests("cli-a")
    lv = UnitLive(rq, None, None)
    lv.step_begin("5%", 10.52)
    now = __import__("time").monotonic_ns()
    rq.extend([{"query_id": "q%d" % i, "qid": "Q", "purpose": "w" if i else "warmup", "iter": 0, "literal_key": "",
                "step": "5%", "stream": "", "t_sched_ns": now, "t_start_ns": now, "t_end_ns": now,
                "latency_ms": 10.0, "latency_corr_ms": 12.0, "status": "ok" if i % 3 else "error", "http_status": 200,
                "n_rows": 1, "n_bytes": 1, "error": None, "server_query_id": None, "client": "cli-a"}
               for i in range(7)])
    c = lv.snapshot()
    assert c["step"] == "5%" and c["offered_rps"] == 10.52
    assert c["step_ok"] == 4 and c["step_errors"] == 2          # the warm-up request is not counted
    assert lv.snapshot()["step_ok"] == 4                       # counted once (cursor)
    lv.step_end({"step": "5%", "offered_rps": 10.52, "achieved_rps": 9.9, "p99_ms": 1500.0, "error_rate": 0.0})
    c = lv.snapshot()
    assert c["step"] is None and c["last_step"]["step"] == "5%"


def test_mission_control_sweep_detail():
    from obench.mc.publish import sweep_detail
    pg = {"unit": "r1-TC-CON-04-os", "counters": {"step": "7.07%", "offered_rps": 14.88, "step_ok": 2100,
                                                    "step_errors": 3, "p99_ms_60s": 2571.0,
                                                    "last_step": {"step": "5%", "offered_rps": 10.52,
                                                                  "achieved_rps": 10.4, "p99_ms": 1285.0,
                                                                  "error_rate": 0.0}}}
    d = sweep_detail(pg)
    assert d.startswith("r1-TC-CON-04-os: step 7.07% at 14.9 req/s offered, 2100 OK, 3 errors, p99 2571 ms")
    assert "last step 5%: 10.4 of 10.5 req/s OK, p99 1285 ms" in d
    assert sweep_detail({"counters": {}}) is None and sweep_detail(None) is None


def test_d79_plan_reruns_the_three_throughput_units():
    import os
    from obench import catalog
    from obench.cli import load_plan
    from obench.select import Selection, build_steps
    plan, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q-d79.yaml"))
    keys = [s.key for s in build_steps(plan, Selection.from_args(round_index=2, reuse_load=True))]
    assert keys == ["r2-TC-CON-04", "r2-TC-HOLD-01", "r2-TC-PEAK-01"]

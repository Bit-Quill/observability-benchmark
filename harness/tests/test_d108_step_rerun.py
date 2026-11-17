# SPDX-License-Identifier: Apache-2.0
"""D-108: (a) a stall of one driver process, found per process among the others, makes the step above the knee
"not measured: driver stall", never a client limit or saturated; (b) the step above the knee that reads as a client
limit or a driver stall runs once more at the same rate and the verdict comes from the rerun. Synthetic request
records, step records and run folders; no request runs."""
import hashlib
import json
import os
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq

from obench import driver_pause, gates, overload_first, rederive_d77, saturation
from obench.drivers.load import RERUN_SUFFIX, knee_reading, rerun_above
from obench.saturation import d77_failures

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


# ------------------------------------------------------------------------------------------------ (a) detection
def test_a_stall_of_one_of_two_processes_is_caught():
    rows = _proc_rows("10%", 100.0, 60, stall=(1, 30.0, 1.2))
    # the whole step's events never pause: the other process kept sending (D-91 alone sees nothing)
    assert driver_pause.pauses(rows, "10%")["windows"] == []
    p = driver_pause.process_stalls(rows, "10%")
    assert p["per_process"] and p["processes"] == 2 and len(p["windows"]) == 1
    w = p["windows"][0]
    assert w["proc"] == 1 and w["client"] == "cli-b" and 29.9 <= w["start_s"] <= 30.1 and 31.1 <= w["end_s"] <= 31.3
    assert w["late"] >= 60 and 1100 <= w["lag_max_ms"] <= 1250
    chk, rec = driver_pause.step_stall(rows, {"step": "10%", "inflight_cap": 512, "procs": 2})
    assert chk == "per process (D-108)" and rec["rule"] == "D-108" and rec["processes"] == ["cli-b/p1"]
    assert rec["stalls"] == 1 and rec["lag_p99_outside_ms"] < 1.0


def test_jitter_and_short_gaps_under_the_threshold_are_not_stalls():
    rows = _proc_rows("10%", 100.0, 60, stall=(1, 30.0, 0.35), jitter_ms=60.0)
    p = driver_pause.process_stalls(rows, "10%")
    assert p["per_process"] and p["windows"] == []
    assert driver_pause.step_stall(rows, {"step": "10%"}) == ("per process (D-108)", None)


def test_a_process_with_every_slot_taken_is_backpressure_not_a_stall():
    rows = _proc_rows("10%", 100.0, 60, stall=(1, 30.0, 1.2), svc_ms=5000.0)    # 500 requests in flight per process
    assert driver_pause.process_stalls(rows, "10%")["windows"]
    assert driver_pause.process_stalls(rows, "10%", proc_cap=400)["windows"] == []
    assert driver_pause.step_stall(rows, {"step": "10%", "inflight_cap": 800, "procs": 2})[1] is None


def test_records_without_a_process_are_judged_as_before():
    rows = _proc_rows("10%", 100.0, 60, stall=(1, 30.0, 1.2))
    for r in rows:
        r.pop("proc")
    assert driver_pause.process_stalls(rows, "10%")["per_process"] is False
    assert driver_pause.step_stall(rows, {"step": "10%"}) == ("no per-process records", None)


def test_records_name_their_process_and_old_files_stay_readable(tmp_path):
    from obench.rundir import REQ_SCHEMA, Requests, read_requests
    assert "proc" in REQ_SCHEMA.names
    rq = Requests("cli-a")
    rq.extend([dict(r, query_id="q", qid="Q1") for r in _proc_rows("s", 10.0, 1, procs=1)[:3]])
    assert [r["proc"] for r in rq.rows] == [0, 0, 0]
    p = str(tmp_path / "requests.parquet")
    rq.write(p)
    assert driver_pause.has_procs(p) and read_requests(p)[0]["proc"] == 0
    old = str(tmp_path / "old.parquet")
    pq.write_table(pa.Table.from_pylist([{"step": "s", "t_sched_ns": 1, "t_start_ns": 2, "t_end_ns": 3}]), old)
    assert not driver_pause.has_procs(old) and driver_pause.read_rows(old)[0]["step"] == "s"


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


def test_a_stalled_step_above_is_not_measured_not_saturated_and_not_a_client_limit():
    for lag in (0.4, 300.0):                       # a saturated reading and a client-limit reading alike
        sat = saturation.verdict(_steps(lag_above=lag, stall=_stall_rec()), "9%", SLO, ERR, LAT)
        assert not sat["saturated"] and sat["label"].startswith(driver_pause.STALL_LABEL)
        assert sat["rule"] == "D-108" and "cli-b process 1" in sat["label"] and sat["driver_stall"]["stalls"] == 1
        assert sat["stop_reason"]                   # the system reasons stay recorded
        assert d77_failures("sweep", {"steps": _steps(), "saturation": sat})     # not saturated: the unit fails
    healthy = saturation.verdict(_steps(), "9%", SLO, ERR, LAT)
    assert healthy["saturated"] and healthy["label"].startswith("saturated: ")


def _d107_rows(step, rate, seconds, slow_from_s, warmup_s=10):
    out, n = [], int(rate * (seconds + warmup_s))
    for i in range(n):
        due = int(i / rate * S)
        rel = i / rate - warmup_s
        svc = 2000.0 if rel >= slow_from_s else 40.0
        out.append({"step": step, "purpose": "warmup" if rel < 0 else "sweep", "stream": "mix", "status": "ok",
                    "t_sched_ns": due, "t_start_ns": due + 30_000, "latency_ms": svc, "latency_corr_ms": svc + 0.03})
    return out


def test_a_stall_after_the_system_broke_the_slo_is_the_overload_d107():
    rows = _d107_rows("10%", 110.0, 180, slow_from_s=80)             # the SLO breaks at 80-90 s, client on schedule
    after = _steps(stall=_stall_rec(start_s=120.0))
    sat = saturation.verdict(after, "9%", SLO, ERR, LAT)
    new = overload_first.apply(None, {"steps": after}, sat, SLO, ERR, LAT, saturation.CLIENT_CPU_LIMIT, rows)
    assert new["saturated"] and new["rule"] == "D-107" and "driver stall that began later" in new["label"]
    assert new["overload_first"]["stall_after_break"]
    before = _steps(stall=_stall_rec(start_s=70.0))                   # the stall began before the break
    sat = saturation.verdict(before, "9%", SLO, ERR, LAT)
    new = overload_first.apply(None, {"steps": before}, sat, SLO, ERR, LAT, saturation.CLIENT_CPU_LIMIT, rows)
    assert not new["saturated"] and new["label"].startswith(driver_pause.STALL_LABEL)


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


def test_client_limit_reruns_the_step_above_once_and_the_rerun_saturates():
    steps, order = _steps(lag_above=37.0), ["9%", "10%"]
    assert saturation.verdict(steps, "9%", SLO, ERR, LAT)["label"] == saturation.CLIENT_LIMIT_LABEL
    ctx, run, calls = _runner([_rec(2100.0, 0.4)])
    rr = rerun_above(ctx, {"knee_repeats": 3}, steps, order, run, SLO, ERR)
    assert calls == [("10%" + RERUN_SUFFIX, 110.0)] and order == ["9%", "10%", "10%-rerun"]
    assert len(rr) == 1 and rr[0]["step"] == "10%" and rr[0]["reason"].startswith("client limit")
    assert rr[0]["extra_s"] == 240.0 and rr[0]["attempt1_label"] == saturation.CLIENT_LIMIT_LABEL
    a1 = next(s for s in steps if s["step"] == "10%")
    a2 = next(s for s in steps if s["step"] == "10%-rerun")
    assert a1["attempt"] == 1 and a1["superseded"] and a1["rerun_by"] == "10%-rerun" and a1["lag_p99_ms"] == 37.0
    assert a2["attempt"] == 2 and a2["rerun_of"] == "10%" and a2["rerun_reason"] == rr[0]["reason"]
    sat = saturation.verdict(steps, "9%", SLO, ERR, LAT)
    assert sat["saturated"] and sat["step_above"] == "10%-rerun" and sat["rerun_of"] == "10%"
    assert not d77_failures("sweep", dict(_sweep(steps), saturation=sat))


def test_a_rerun_that_is_again_a_client_limit_fails_with_both_attempts():
    steps, order = _steps(lag_above=37.0), ["9%", "10%"]
    ctx, run, calls = _runner([_rec(2100.0, 40.0), _rec(2100.0, 40.0)])
    rr = rerun_above(ctx, {}, steps, order, run, SLO, ERR)
    assert len(calls) == 1 and len(rr) == 1                       # at most one rerun per step
    sat = saturation.verdict(steps, "9%", SLO, ERR, LAT)
    assert not sat["saturated"] and sat["label"] == saturation.CLIENT_LIMIT_LABEL and sat["step_above"] == "10%-rerun"
    fails = d77_failures("sweep", dict(_sweep(steps), saturation=sat))
    assert fails and "client limit" in fails[0]
    assert [(s["step"], s.get("attempt")) for s in steps if s["offered_rps"] == 110.0] == [("10%", 1),
                                                                                          ("10%-rerun", 2)]
    assert rerun_above(ctx, {}, steps, order, run, SLO, ERR) == [] and len(calls) == 1   # no second rerun


def test_a_driver_stall_reruns_the_step_above_and_the_rerun_decides():
    steps, order = _steps(stall=_stall_rec()), ["9%", "10%"]
    ctx, run, calls = _runner([_rec(2100.0, 0.4)])
    rr = rerun_above(ctx, {}, steps, order, run, SLO, ERR)
    assert len(rr) == 1 and rr[0]["reason"].startswith("driver stall (1 stall(s) in cli-b/p1")
    assert saturation.verdict(steps, "9%", SLO, ERR, LAT)["saturated"]
    steps, order = _steps(stall=_stall_rec()), ["9%", "10%"]
    ctx, run, calls = _runner([_rec(2100.0, 0.4, stall=_stall_rec(50.0))])
    rerun_above(ctx, {}, steps, order, run, SLO, ERR)
    sat = saturation.verdict(steps, "9%", SLO, ERR, LAT)
    assert len(calls) == 1 and not sat["saturated"] and sat["label"].startswith(driver_pause.STALL_LABEL)


def test_d107_explained_lag_and_saturated_steps_are_not_rerun():
    ctx, run, calls = _runner([_rec(2100.0, 0.4)])
    steps = _steps(lag_above=37.0)
    rows = _d107_rows("10%", 110.0, 180, slow_from_s=80)
    for r in rows[::20]:                              # lag only after the break
        if r["t_sched_ns"] >= 110 * S:
            r["t_start_ns"] += 300 * MS
    assert rerun_above(ctx, {}, steps, ["9%", "10%"], run, SLO, ERR, rows_for=lambda n: rows) == []
    assert rerun_above(ctx, {}, _steps(), ["9%", "10%"], run, SLO, ERR) == []
    assert rerun_above(ctx, {"step_rerun": False}, _steps(lag_above=37.0), ["9%", "10%"], run, SLO, ERR) == []
    assert calls == []


def test_a_rerun_that_meets_the_target_becomes_the_knee_with_its_repeats():
    steps = _steps(lag_above=37.0)                                # broke the SLO with the client behind
    steps.append(dict(steps[1], step="12%", offered_rps=130.0, p99_ms=5000.0, lag_p99_ms=0.5, inflight_cap_full=True))
    order = ["9%", "10%", "12%"]
    assert knee_reading(steps, SLO, ERR, LAT)["best"]["step"] == "9%"
    ctx, run, calls = _runner([_rec(500.0, 0.3)] * 3)
    reps = []
    rr = rerun_above(ctx, {"knee_repeats": 3}, steps, order, run, SLO, ERR,
                     repeat_step=lambda rate, name, k: reps.append(k) or run(rate, name))
    assert len(rr) == 1 and rr[0]["repeats_added"] == 2 and reps == [1, 2]
    assert knee_reading(steps, SLO, ERR, LAT)["best"]["step"] == "10%-rerun"
    sat = saturation.verdict(steps, "10%-rerun", SLO, ERR, LAT)
    assert sat["saturated"] and sat["step_above"] == "12%"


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


def test_a_top_rerun_without_ramp_left_fails_as_before():
    for rp in (_ramp_rec(extra_steps=[{"step": "x%d" % k} for k in range(1, 13)]), _ramp_rec(extra_s=5400.0), None):
        steps, order = _steps(lag_above=37.0), ["9%", "10%"]
        ctx, run, calls = _runner([_rec(500.0, 0.3)] * 3)
        rerun_above(ctx, {"knee_repeats": 3}, steps, order, run, SLO, ERR,
                    repeat_step=lambda rate, name, k: run(rate, name), ramp_rec=rp)
        assert len(calls) == 3 and knee_reading(steps, SLO, ERR, LAT)["best"]["step"] == "10%-rerun"
        sat = saturation.verdict(steps, "10%-rerun", SLO, ERR, LAT)
        assert d77_failures("sweep", dict(_sweep(steps), saturation=sat))
    assert rp is None and rerun_above(ctx, {"knee_repeats": 3}, steps, order, run, SLO, ERR) == []


def test_g06_does_not_judge_the_replaced_attempt():
    steps = _steps(lag_above=37.0, p99_above=500.0)
    steps[1].update(superseded=True, attempt=1, rerun_by="10%-rerun")
    steps.append(dict(steps[1], step="10%-rerun", lag_p99_ms=0.3, superseded=False, attempt=2, rerun_of="10%"))
    res = {"steps": steps, "step_order": ["9%", "10%", "10%-rerun"], "reading": {"best": {"step": "10%-rerun"}}}
    assert gates.scored_steps(res) == {"9%", "10%-rerun"}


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


def _digest(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            h.update(open(os.path.join(root, f), "rb").read())
    return h.hexdigest()


def test_rederive_an_old_archive_without_process_records_is_judged_as_before_and_says_so(tmp_path):
    rows = _proc_rows("10%", 110.0, 60, stall=(1, 30.0, 1.2))
    for r in rows:
        r.pop("proc")
    run = _unit(tmp_path, rows, _steps(lag_above=37.0))
    before = _digest(run)
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["status"] == "failed" and not rec["changed"] and rec["label"] == saturation.CLIENT_LIMIT_LABEL
    assert rec["stall_check"] == [rederive_d77.NO_PROCS] and rec["rules"] == ["H-30"]
    assert any("judged as before, without the per-process stall check" in n for n in rec["notes"])
    assert _digest(run) == before


def test_rederive_finds_a_stall_in_an_archive_with_process_records(tmp_path):
    rows = _proc_rows("10%", 110.0, 60, stall=(1, 30.0, 1.2))
    run = _unit(tmp_path, rows, _steps(lag_above=0.4))            # the run-time verdict: saturated
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["engine_status"] == "done" and rec["label"].startswith(driver_pause.STALL_LABEL)
    assert rec["status"] == "failed" and rec["changed"]           # not saturated fails the unit (D-77)
    assert rec["d77"] and rec["rules"] == ["D-108"] and rec["tag"] == "re-derived (D-108)"
    assert rec["stall_check"] == ["per process"] and any("driver stall" in n for n in rec["notes"])


def test_rederive_judges_an_archived_rerun_from_the_rerun(tmp_path):
    steps = _steps(lag_above=37.0)
    steps[1].update(superseded=True, attempt=1, rerun_by="10%-rerun", rerun_reason="client limit (...)",
                    stall_check="per process (D-108)")
    steps.append(dict(_rec(2100.0, 0.4), step="10%-rerun", offered_rps=110.0, rerun_of="10%", attempt=2,
                      rerun_reason="client limit (...)", stall_check="per process (D-108)"))
    run = _unit(tmp_path, _proc_rows("10%", 110.0, 30), steps)
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["status"] == "done" and rec["step_above"] == "10%-rerun" and rec["label"].startswith("saturated")
    assert rec["rules"] == ["D-108"] and any("run again as 10%-rerun" in n for n in rec["notes"])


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


def test_a_step_records_its_stall_check_and_stall(monkeypatch):
    # D-108: _one_step runs the per-process stall check on the step's own records
    from obench.drivers import load, olproc
    rows = _proc_rows("10%", 100.0, 60, stall=(1, 30.0, 1.2))
    items = [SimpleNamespace(t=r["t_sched_ns"] / S) for r in rows]

    def fake_mp(ctx, be, items_, timeout_s, workers, duration_s, procs):
        ctx.rq.rows.extend(rows)
        return {"max_inflight": 4, "inflight_cap": 512, "procs": 2, "procs_at_cap": 0, "sched_lag_ms": [0.2]}

    monkeypatch.setattr(olproc, "run_open_loop_mp", fake_mp)
    monkeypatch.setattr(load, "poisson_items", lambda *a, **k: sorted(items, key=lambda it: it.t))
    clock = SimpleNamespace(now_ns=lambda: 0, wall_s=lambda: 0.0)
    ctx = SimpleNamespace(scale=lambda x: x, seed=lambda *a: 0, rq=SimpleNamespace(rows=[]), clock=clock, live=None)
    s = load._one_step(ctx, None, {"Q1": 1.0}, 200.0, {"warmup_s": 5, "measure_s": 60, "drain": False,
                                                      "procs": 2}, None, "10%")
    assert s["stall_check"] == "per process (D-108)"
    assert s["driver_stall"]["rule"] == "D-108" and s["driver_stall"]["processes"] == ["cli-b/p1"]

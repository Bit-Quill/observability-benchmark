# SPDX-License-Identifier: Apache-2.0
"""D-107: client lag that a slow system causes in the step above the knee (requests in flight pile up after the
system broke the SLO) does not read as a client limit; lag that came before the system broke the limit, or a busy
client CPU, still does. Synthetic request records and a synthetic run folder; the run folder is never written."""
import hashlib
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import overload_first, rederive_d77, saturation
from obench.saturation import d77_failures

S = 1_000_000_000
MS = 1_000_000


def _rows(step, rate, seconds, slow_from_s=None, lag_from_s=None, lag_ms=300.0, t0_s=0.0, warmup_s=10):
    """Open-loop requests: service 40 ms, 2,000 ms from `slow_from_s`; every 20th request sent `lag_ms` late from
    `lag_from_s`."""
    out, n = [], int(rate * (seconds + warmup_s))
    for i in range(n):
        due = int((t0_s + i / rate) * S)
        rel = i / rate - warmup_s
        late = lag_from_s is not None and rel >= lag_from_s and i % 20 == 0
        start = due + (int(lag_ms * MS) if late else 30_000)
        svc = 2000.0 if slow_from_s is not None and rel >= slow_from_s else 40.0
        out.append({"step": step, "purpose": "warmup" if rel < 0 else "sweep", "stream": "mix", "status": "ok",
                    "t_sched_ns": due, "t_start_ns": start, "latency_ms": svc,
                    "latency_corr_ms": svc + (start - due) / MS})
    return out


def _steps(lag_above=37.0, client_cpu=15.0):
    good = {"offered_rps": 100.0, "achieved_rps": 100.0, "p99_ms": 90.0, "error_rate": 0.0, "inflight_cap": 1000,
            "inflight_cap_full": False, "max_inflight": 10, "lag_p99_ms": 0.3, "client_cpu_pct": 6.0,
            "sys_cpu_pct": 80.0}
    return [dict(good, step="9%"),
            dict(good, step="10%", offered_rps=110.0, achieved_rps=104.0, p99_ms=2030.0, max_inflight=600,
                 lag_p99_ms=lag_above, client_cpu_pct=client_cpu, sys_cpu_pct=95.4)]


def _verdict(steps, rows):
    sat = saturation.verdict(steps, "9%", 1000.0, 0.001, 5.0)
    sw = {"steps": steps}
    return sat, overload_first.apply(None, sw, sat, 1000.0, 0.001, 5.0, saturation.CLIENT_CPU_LIMIT, rows)


def test_lag_after_the_system_broke_the_slo_is_the_system():
    sat, new = _verdict(_steps(), _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100))
    assert sat["label"] == "not saturated: client limit"
    assert new["saturated"] and new["rule"] == "D-107" and new["engine_label"] == sat["label"]
    j = new["overload_first"]["samples"][0]
    assert j["on_schedule"] and j["broke"] == "slo" and j["window_s"] == [80.0, 90.0] and j["lag_p99_ms"] < 5
    assert "D-107" in new["label"] and new["label"].startswith("saturated: ")
    assert not d77_failures("sweep", {"steps": _steps(), "saturation": new})


def test_lag_before_the_system_broke_the_slo_stays_a_client_limit():
    _, new = _verdict(_steps(), _rows("10%", 110.0, 180, slow_from_s=100, lag_from_s=40))
    assert not new["saturated"] and new["label"] == "not saturated: client limit" and new.get("rule") != "D-107"


def test_a_busy_client_cpu_stays_a_client_limit():
    _, new = _verdict(_steps(client_cpu=75.0), _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100))
    assert not new["saturated"] and new.get("rule") != "D-107"


def test_a_step_that_never_broke_a_limit_in_a_window_is_unchanged():
    _, new = _verdict(_steps(), _rows("10%", 110.0, 180, lag_from_s=100))
    assert not new["saturated"] and new.get("rule") != "D-107"


def test_samples_must_match_the_step_records():
    rows = _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100)
    rows += _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100, t0_s=1000.0)    # a second sample, one record
    _, new = _verdict(_steps(), rows)
    assert new.get("rule") != "D-107"
    assert len(overload_first.samples(rows, "10%")) == 2


def test_a_saturated_or_healthy_verdict_is_left_alone():
    sat = {"saturated": True, "label": "saturated: slo,cpu", "step_above": "10%", "stop_reason": "slo,cpu"}
    assert overload_first.apply(None, {"steps": _steps()}, sat, 1000.0, 0.001, 5.0, 70.0, []) is sat


def _sweep_unit(root, rows):
    run = root / "fs-t0-r1"
    ad = run / "r1-TC-CON-01-ch" / "a1"
    ad.mkdir(parents=True)
    st = _steps()
    res = {"status": "ok", "lateness_limit_ms": 5.0, "slo_p99_ms": 1000.0, "max_error_rate": 0.001, "steps": st,
           "reading": {"best": {"step": "9%"}, "max_rate_at_slo": 100.0, "scored": False},
           "d77": {"failed": True, "reasons": ["not saturated: client limit"]},
           "saturation": saturation.verdict(st, "9%", 1000.0, 0.001, 5.0)}
    (ad / "result.json").write_text(json.dumps(res))
    (ad / "manifest.json").write_text(json.dumps({"type": "sweep", "test": "TC-CON-01", "system": "ch", "round": 1}))
    (ad / "gates.json").write_text("[]")
    pq.write_table(pa.Table.from_pylist(rows), str(ad / "requests.parquet"))
    (run / "r1-TC-CON-01-ch" / "manifest.json").write_text(json.dumps({"current": 1, "attempts": [
        {"attempt": 1, "status": "failed", "test": "TC-CON-01", "system": "ch", "round": 1, "gates_failed": [],
         "result_status": "ok", "saturation_failed": True}]}))
    return run, res


def _digest(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            h.update(open(os.path.join(root, f), "rb").read())
    return h.hexdigest()


def test_rederive_turns_the_overload_lag_unit_into_done(tmp_path):
    run, res = _sweep_unit(tmp_path, _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100))
    assert d77_failures("sweep", res)                                    # the run-time verdict fails the unit
    before = _digest(run)
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["status"] == "done" and rec["engine_status"] == "failed" and rec["changed"] and rec["d77"] == []
    assert rec["rules"] == ["D-107"] and rec["tag"] == "re-derived (D-107)" and "D-107" in rec["label"]
    assert any("D-107" in n for n in rec["notes"])
    assert _digest(run) == before                                        # the run folder is unchanged


def test_rederive_keeps_a_real_client_limit_failed(tmp_path):
    run, _ = _sweep_unit(tmp_path, _rows("10%", 110.0, 180, slow_from_s=100, lag_from_s=40))
    rec = rederive_d77.rederive([str(run)])["units"]["fs-t0-r1/r1-TC-CON-01-ch"]
    assert rec["status"] == "failed" and not rec["changed"] and rec["rules"] == ["H-30"]


# ------------------------------------------------------------------------------------------------ the limits judged
def _open_loop(rate, seconds, svc_ms=300.0, lag_from_s=None, lag_ms=2000.0, lag_every=1, fail_at_s=(),
               fail_from_s=None, fail_every=100, step="10%"):
    """Measured open-loop requests (no warm-up): service `svc_ms` throughout; from `lag_from_s` every `lag_every`-th
    request sent `lag_ms` late; a failed request at each time in `fail_at_s`, and every `fail_every`-th request from
    `fail_from_s`."""
    out, n = [], int(rate * seconds)
    fails = {int(t * rate) for t in fail_at_s}
    for i in range(n):
        due = int(i / rate * S)
        rel = i / rate
        late = lag_from_s is not None and rel >= lag_from_s and i % lag_every == 0
        start = due + (int(lag_ms * MS) if late else 30_000)
        bad = i in fails or (fail_from_s is not None and rel >= fail_from_s and i % fail_every == 0)
        out.append({"step": step, "purpose": "sweep", "stream": "mix", "status": "error" if bad else "ok",
                    "t_sched_ns": due, "t_start_ns": start, "latency_ms": svc_ms,
                    "latency_corr_ms": svc_ms + (start - due) / MS})
    return out


def _steps_above(p99_ms, error_rate, lag_p99_ms):
    good = {"offered_rps": 50.0, "achieved_rps": 50.0, "p99_ms": 320.0, "error_rate": 0.0, "inflight_cap": 1000,
            "inflight_cap_full": False, "max_inflight": 20, "lag_p99_ms": 0.3, "client_cpu_pct": 6.0,
            "sys_cpu_pct": 40.0}
    return [dict(good, step="9%"),
            dict(good, step="10%", offered_rps=60.0, achieved_rps=59.0, p99_ms=p99_ms, error_rate=error_rate,
                 lag_p99_ms=lag_p99_ms, client_cpu_pct=12.0, sys_cpu_pct=45.0)]


def test_one_error_in_a_step_that_broke_only_the_slo_through_client_lag_stays_a_client_limit():
    # 240 s at 60 req/s, 300 ms answers throughout, the client 2 s late from 60 s on, one failed request at 12 s
    rows = _open_loop(60.0, 240, lag_from_s=60.0, fail_at_s=(12.0,))
    steps = _steps_above(p99_ms=2300.0, error_rate=1 / len(rows), lag_p99_ms=2000.0)
    sat, new = _verdict(steps, rows)
    assert sat["stop_reason"] == "slo" and sat["label"] == "not saturated: client limit"
    assert not new["saturated"] and new["label"] == "not saturated: client limit" and new.get("rule") != "D-107"
    # the error alone would have placed the break at 10-20 s with the client on schedule
    assert overload_first.first_break(overload_first.samples(rows, "10%")[0], 1000.0, 0.001, 5.0,
                                      limits=("slo",))["window_s"] == [60.0, 70.0]


def test_errors_that_add_up_to_the_limit_with_the_client_on_schedule_are_the_system():
    # 1% of requests fail from 100 s; the sample's limit (0.1% of 14,400) is reached in 120-130 s; lag from 150 s
    rows = _open_loop(60.0, 240, lag_from_s=150.0, lag_ms=300.0, lag_every=20, fail_from_s=100.0)
    rate = sum(r["status"] != "ok" for r in rows) / len(rows)
    sat, new = _verdict(_steps_above(p99_ms=600.0, error_rate=rate, lag_p99_ms=300.0), rows)
    assert sat["stop_reason"] == "errors" and sat["label"] == "not saturated: client limit"
    assert new["saturated"] and new["rule"] == "D-107" and "error limit" in new["label"]
    j = new["overload_first"]["samples"][0]
    assert j["broke"] == "errors" and j["window_s"] == [120.0, 130.0] and j["on_schedule"]
    assert j["failed_by_end"] >= j["error_limit_requests"] == 14.4


def test_isolated_errors_do_not_place_an_early_error_break():
    # two lone errors at 12 s and 30 s; errors add up to the limit only from 150 s, after the lag began at 100 s
    rows = _open_loop(60.0, 240, lag_from_s=100.0, lag_ms=300.0, lag_every=20, fail_at_s=(12.0, 30.0),
                      fail_from_s=150.0)
    rate = sum(r["status"] != "ok" for r in rows) / len(rows)
    sat, new = _verdict(_steps_above(p99_ms=600.0, error_rate=rate, lag_p99_ms=300.0), rows)
    assert sat["stop_reason"] == "errors"
    assert not new["saturated"] and new["label"] == "not saturated: client limit" and new.get("rule") != "D-107"
    j = overload_first.first_break(overload_first.samples(rows, "10%")[0], 1000.0, 0.001, 5.0, limits=("errors",))
    assert j["broke"] == "errors" and j["window_s"][0] >= 150.0 and not j["on_schedule"]


def test_a_step_that_broke_no_slo_or_error_limit_is_left_alone():
    # the step above stopped on CPU only; a slow window in its records is not a limit the step broke
    steps = _steps()
    steps[1].update(p99_ms=600.0, error_rate=0.0)
    sat, new = _verdict(steps, _rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100))
    assert sat["stop_reason"] == "cpu" and sat["label"] == "not saturated: client limit"
    assert new is sat


def test_limits_broken_reads_the_comma_joined_stop_reason():
    assert overload_first.limits_broken("slo,errors,cpu") == ("slo", "errors")
    assert overload_first.limits_broken("errors,backpressure") == ("errors",)
    assert overload_first.limits_broken("cpu,thread_pool,disk,throughput") == ()
    assert overload_first.limits_broken(None) == ()


def test_annotate_applies_d107_at_run_time(tmp_path):
    # D-107 at run time: saturation.annotate reads the attempt's requests.parquet
    pq.write_table(pa.Table.from_pylist(_rows("10%", 110.0, 180, slow_from_s=80, lag_from_s=100)),
                   str(tmp_path / "requests.parquet"))
    res = {"steps": _steps(), "reading": {"best": {"step": "9%"}}, "slo_p99_ms": 1000.0, "max_error_rate": 0.001,
           "lateness_limit_ms": 5.0}
    out = saturation.annotate(str(tmp_path), "ch", res)
    sat = out["saturation"]
    assert sat["saturated"] and sat["rule"] == "D-107" and sat["engine_label"] == "not saturated: client limit"
    assert out["reading"]["scored"] is True

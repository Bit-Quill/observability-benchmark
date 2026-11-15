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

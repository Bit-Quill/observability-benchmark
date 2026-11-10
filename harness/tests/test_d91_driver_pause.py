# SPDX-License-Identifier: Apache-2.0
"""D-91: a peak ramp that stopped as a client limit only because the driver paused (no send and no answer for a few
seconds while requests fell due) is not measured and does not fail the unit; a real client limit (late requests
spread over the step) still fails it. Synthetic request records, a synthetic run folder; the run folder is never
written."""
import hashlib
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import driver_pause, rederive_d77
from obench.saturation import d77_failures

S = 1_000_000_000


def _rows(step, rate, seconds, pause=None, spread_lag_ms=0.0, warmup_s=10, service_ms=50):
    """Open-loop requests at `rate`; pause = (start_s, length_s): nothing sent or received inside it."""
    out, n = [], int(rate * seconds)
    for i in range(n):
        due = int(i / rate * S)
        start = due + int(spread_lag_ms * 1e6 * ((i % 10) == 0))
        if pause and pause[0] * S <= due < (pause[0] + pause[1]) * S:
            start = int((pause[0] + pause[1]) * S)
        end = start + service_ms * 1_000_000
        if pause and start < pause[0] * S < end:                 # an answer due inside the pause is read after it
            end = int((pause[0] + pause[1]) * S) + 1_000_000
        out.append({"step": step, "purpose": "warmup" if due < warmup_s * S else "sweep", "t_sched_ns": due,
                    "t_start_ns": start, "t_end_ns": end})
    return out


def test_a_pause_is_found_and_the_lag_outside_it_is_small():
    rows = _rows("x2", 7.0, 190, pause=(140.0, 3.5))
    p = driver_pause.pauses(rows, "x2")
    assert len(p["windows"]) == 1 and abs(p["windows"][0]["end_s"] - 143.5) < 0.2
    assert p["late_in_pauses"] >= 20 and p["lag_p99_ms"] > 1000 and p["lag_p99_outside_ms"] < 5


def test_lag_spread_over_the_step_is_no_pause():
    rows = _rows("x2", 7.0, 190, spread_lag_ms=40.0)          # every 10th request 40 ms late: a real client limit
    p = driver_pause.pauses(rows, "x2")
    assert p["windows"] == [] and p["lag_p99_ms"] >= 5


def test_a_quiet_gap_with_nothing_due_is_no_pause():
    rows = [r for r in _rows("s", 0.5, 120) if not 40 * S <= r["t_sched_ns"] < 46 * S]
    assert driver_pause.pauses(rows, "s")["windows"] == []


def _peak_unit(root, rows, lag_p99):
    run = root / "rp-t0-r1-tp"
    ad = run / "r1-TC-PEAK-01-os" / "a1"
    ad.mkdir(parents=True)
    st = [{"step": "P-100%", "offered_rps": 2.0, "achieved_rps": 2.0, "p99_ms": 5600.0, "error_rate": 0.0,
           "inflight_cap": 1024, "inflight_cap_full": False, "max_inflight": 6, "lag_p99_ms": 0.2,
           "client_cpu_pct": 0.1, "sys_cpu_pct": 10.0},
          {"step": "x2", "offered_rps": 7.0, "achieved_rps": 7.1, "p99_ms": 6800.0, "error_rate": 0.0,
           "inflight_cap": 1024, "inflight_cap_full": False, "max_inflight": 34, "lag_p99_ms": lag_p99,
           "client_cpu_pct": 0.5, "sys_cpu_pct": 45.0, "ramp": 1}]
    res = {"status": "ok", "lateness_limit_ms": 5.0, "d77": {"failed": True, "reasons": ["peak P: not saturated: "
                                                                                        "client limit"]},
           "peaks": {"P": {"steps": st, "slo_p99_ms": 20000.0, "max_error_rate": 0.01,
                           "ramp": {"stop": "client limit (scheduling lag p99 %.1f ms)" % lag_p99, "reasons": []},
                           "stop": "client limit (scheduling lag p99 %.1f ms)" % lag_p99,
                           "reading": {"best": {"step": "x2"}, "max_rate_at_slo": 7.1},
                           "saturation_reading_step": "x2", "peak": {"achieved_rps": 7.1, "step": "x2"}}}}
    (ad / "result.json").write_text(json.dumps(res))
    (ad / "manifest.json").write_text(json.dumps({"type": "peak", "test": "TC-PEAK-01", "system": "os", "round": 1}))
    (ad / "gates.json").write_text("[]")
    pq.write_table(pa.Table.from_pylist(rows), str(ad / "requests.parquet"))
    (run / "r1-TC-PEAK-01-os" / "manifest.json").write_text(json.dumps({"current": 1, "attempts": [
        {"attempt": 1, "status": "failed", "test": "TC-PEAK-01", "system": "os", "round": 1, "gates_failed": [],
         "result_status": "ok", "saturation_failed": True}]}))
    return run, res


def _digest(d):
    h = hashlib.sha256()
    for root, _, files in sorted(os.walk(d)):
        for f in sorted(files):
            h.update(open(os.path.join(root, f), "rb").read())
    return h.hexdigest()


def test_rederive_a_paused_peak_does_not_fail_the_unit(tmp_path):
    run, res = _peak_unit(tmp_path, _rows("x2", 7.0, 190, pause=(140.0, 3.5)), 2518.7)
    assert d77_failures("peak", res)                                     # the run-time verdict fails the unit
    before = _digest(run)
    ov = rederive_d77.rederive([str(run)])
    rec = ov["units"]["rp-t0-r1-tp/r1-TC-PEAK-01-os"]
    assert rec["status"] == "done" and rec["engine_status"] == "failed" and rec["changed"] and rec["d77"] == []
    assert rec["rules"] == ["D-91"] and rec["tag"] == "re-derived (D-91)"
    dp = rec["driver_pause"]["P"]
    assert len(dp["windows"]) == 1 and dp["lag_p99_outside_ms"] < 5 and dp["step"] == "x2"
    assert any("driver pause" in n for n in rec["notes"])
    assert _digest(run) == before                                        # the run folder is unchanged


def test_rederive_a_real_client_limit_still_fails(tmp_path):
    run, _ = _peak_unit(tmp_path, _rows("x2", 7.0, 190, spread_lag_ms=40.0), 40.0)
    rec = rederive_d77.rederive([str(run)])["units"]["rp-t0-r1-tp/r1-TC-PEAK-01-os"]
    assert rec["status"] == "failed" and not rec["changed"] and rec["rules"] == ["H-30"]

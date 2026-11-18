# SPDX-License-Identifier: Apache-2.0
"""D-111: the ingest evidence reaches every reading that uses an ingest stream. A hold level is judged by the rule
TC-CON-05 applies to its steps, a hold whose stream failed fails the unit, the saturation verdict leaves invalid steps
out, and a sender beats on a late answer but not on a bulk that got none. Fake streams and steps; nothing is sent."""
import threading
import time
from types import SimpleNamespace

from obench import saturation
from obench.drivers import throughput
from obench.drivers.throughput import STALLED
from obench.loaders import stream as stream_mod

ING = 1000.0
SLO = 1000.0
WALL0 = 1_000.0
MEAS = 600.0


class _Stream:
    """stop() -> per-second ingest log entries (t, rows, errors, rejected) over [t0, t1] and the down intervals."""

    def __init__(self, down=(), rows_per_s=ING, rejected_at=(), error=None, t0=WALL0 - 200, t1=WALL0 + 5000):
        self.down, self.rows_per_s = [list(d) for d in down], rows_per_s
        self.rejected_at, self.error = rejected_at, error
        self.t0, self.t1, self.env = t0, t1, None

    def start(self, target, rows_per_s, out_dir):
        pass

    def stop(self):
        log = [[float(t), int(self.rows_per_s), 0, 1 if t in self.rejected_at else 0]
               for t in range(int(self.t0), int(self.t1) + 1)]
        return {"rows": sum(x[1] for x in log), "seconds": self.t1 - self.t0, "rows_per_s": ING, "log": log,
                "senders_down": self.down, "stalls": [], "errors": 0, "rejected": len(self.rejected_at),
                "error": self.error}


def _hold_ctx(monkeypatch, stream, p99=300.0):
    """A hold of TC-CON-05@50 whose levels each run MEAS s from WALL0 (level k at WALL0 + k * (MEAS + 60))."""
    rows, n = [], [0]

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        k = n[0]
        n[0] += 1
        t0 = WALL0 + k * (MEAS + 60)
        for j in range(int(rate * MEAS)):
            rows.append({"step": name, "purpose": "q", "t_sched_ns": int((t0 + j / rate) * 1e9), "status": "ok",
                         "latency_corr_ms": p99, "latency_ms": p99})
        return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": 0.0,
                "lag_p99_ms": 0.3, "inflight_cap_full": False, "t0_wall": t0, "t1_wall": t0 + MEAS}
    monkeypatch.setattr(throughput, "_one_step", one)
    monkeypatch.setattr(throughput, "_stream", lambda ctx: stream)
    level = {"mix": "M-MIX", "reading": {"best": {"step": "k"}}, "steps": [{"step": "k", "offered_rps": 2.0}],
             "ingest_rows_s": ING}
    return SimpleNamespace(clock=SimpleNamespace(sleep=lambda s: None),
                           params={"of": ["TC-CON-05@50"], "hold_s": MEAS, "window_s": 300, "step_downs": 2},
                           backend=lambda: None, rctx=lambda: None, system="os", ad=".", scale=lambda x: float(x),
                           result_of=lambda tid, s: {"levels": {"50": level}}, env={"kind": "fake", "run_id": "t"},
                           rq=SimpleNamespace(rows=rows),
                           cat=SimpleNamespace(mixes={"M-MIX": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))


def test_a_hold_level_with_a_sender_down_is_invalid_and_not_sustained(monkeypatch):
    r = throughput.run_hold(_hold_ctx(monkeypatch, _Stream(down=[(WALL0 + 100, WALL0 + 170, 2)])))
    h = r["holds"]["TC-CON-05@50"]
    assert h["steps"][0]["invalid"] == STALLED and h["sustained_rps"] is None and h["reading"]["best"] is None


def test_a_hold_measured_with_its_planned_ingest_is_sustained(monkeypatch):
    r = throughput.run_hold(_hold_ctx(monkeypatch, _Stream(down=[(WALL0 + 700, WALL0 + 760, 2)])))
    h = r["holds"]["TC-CON-05@50"]
    assert r["status"] == "ok" and h["sustained_rps"] == 2.0 and h["label"].startswith("max sustained rate")
    assert not h["steps"][0].get("invalid") and abs(h["steps"][0]["ingest"]["rows_per_s"] - ING) < 0.05 * ING


def test_a_hold_level_with_rejected_writes_is_invalid(monkeypatch):
    r = throughput.run_hold(_hold_ctx(monkeypatch, _Stream(rejected_at=(int(WALL0) + 50,))))
    h = r["holds"]["TC-CON-05@50"]
    assert h["steps"][0]["invalid"] == "0 failed and 1 rejected writes" and h["sustained_rps"] is None


def test_a_hold_level_judged_with_the_planned_tolerance(monkeypatch):
    ctx = _hold_ctx(monkeypatch, _Stream(rows_per_s=0.93 * ING))
    ctx.params["ingest_tolerance"] = 0.1
    h = throughput.run_hold(ctx)["holds"]["TC-CON-05@50"]
    assert not h["steps"][0].get("invalid") and h["sustained_rps"] == 2.0


def _hold_sw(steps, held):
    return {"steps": steps, "slo_p99_ms": SLO, "max_error_rate": 0.001, "saturation_reading_step": held,
            "reading": {"best": {"step": held} if held else None},
            "saturation_inherit": {"saturated": True, "label": "saturated: slo"}}


def test_a_hold_inherits_the_knee_evidence_only_when_held_at_the_knee(tmp_path):
    # held below an invalid level: no valid step lies above it, and the source sweep's evidence is above the knee
    w = [{"window": 0, "requests": 300, "p99_ms": 500.0, "error_rate": 0.0}]
    hold0 = _step("H-hold0", 10.0, 500.0, windows=w, sustained=False, invalid=STALLED)
    hold1 = _step("H-hold1", 9.0, 500.0, windows=w, sustained=True)
    r = saturation.annotate(str(tmp_path), "os", {"holds": {"H": _hold_sw([hold0, hold1], "H-hold1")}})
    assert not r["holds"]["H"]["saturation"]["saturated"] and not r["holds"]["H"]["reading"]["scored"]
    r = saturation.annotate(str(tmp_path), "os", {"holds": {"H": _hold_sw([hold0], None)}})
    assert not r["holds"]["H"]["reading"]["scored"]
    r = saturation.annotate(str(tmp_path), "os", {"holds": {"H": _hold_sw([dict(hold0, invalid=None)], "H-hold0")}})
    assert r["holds"]["H"]["saturation"]["inherited"] and r["holds"]["H"]["reading"]["scored"]


def test_a_hold_whose_stream_failed_fails_the_unit(monkeypatch):
    err = "stream sender 1 stalled again after its restart (answered no bulk for 71 s)"
    r = throughput.run_hold(_hold_ctx(monkeypatch, _Stream(error=err)))
    assert r["status"] == "error" and err in r["error"]


def _step(name, rate, p99, **kw):
    return dict({"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": 0.0,
                 "lag_p99_ms": 0.3, "client_cpu_pct": 10.0, "inflight_cap_full": False}, **kw)


def test_the_verdict_judges_the_next_valid_step_above_the_reading():
    steps = [_step("L-55", 55.0, 400.0), _step("L-70", 70.0, 400.0, invalid=STALLED), _step("L-85", 85.0, 3000.0)]
    sat = saturation.verdict(steps, "L-55", SLO, 0.001, 5.0)
    assert sat["step_above"] == "L-85" and sat["saturated"] and "slo" in sat["stop_reason"]


def test_an_invalid_step_that_broke_a_limit_is_still_the_evidence():
    # read overload slowed the writes: the step above the knee is invalid for its short ingest and broke the SLO
    short = {"rows_per_s": 0.8 * ING, "target_rows_s": ING}
    steps = [_step("L-55", 55.0, 400.0), _step("L-70", 70.0, 3000.0, invalid="ingest off target", ingest=short)]
    sat = saturation.verdict(steps, "L-55", SLO, 0.001, 5.0)
    assert sat["saturated"] and sat["step_above"] == "L-70" and sat["stop_reason"] == "slo"
    assert sat["step_above_invalid"] == "ingest off target"


def test_an_invalid_step_is_left_out_when_its_ingest_ran_above_target_or_its_client_was_the_limit():
    over = {"rows_per_s": 1.2 * ING, "target_rows_s": ING}
    for bad in ({"ingest": over}, {"lag_p99_ms": 50.0}):
        steps = [_step("L-55", 55.0, 400.0), _step("L-70", 70.0, 3000.0, invalid="ingest off target", **bad)]
        sat = saturation.verdict(steps, "L-55", SLO, 0.001, 5.0)
        assert not sat["saturated"] and sat["step_above"] is None, bad


def test_an_invalid_step_without_a_measured_window_is_left_out():
    # `no step window`: the step has no measured requests, so no ingest reading and no latency; nothing was measured
    steps = [_step("L-55", 55.0, 400.0), _step("L-70", 70.0, None, achieved_rps=0.0, invalid="no step window")]
    sat = saturation.verdict(steps, "L-55", SLO, 0.001, 5.0)
    assert not sat["saturated"] and sat["step_above"] is None


def _sender():
    s = stream_mod.Stream({}, "os")
    s._prog = [0.0] * stream_mod.PROG_W
    return s


def test_a_bulk_answered_after_its_deadline_is_a_heartbeat():
    s = _sender()
    rec = {"id": 1, "abandoned": False}
    s._send = lambda docs: (rec.update(abandoned=True), (True, False))[1]     # deadline passes while it is sent
    s._post(["d"], 1, threading.Semaphore(0), rec)
    assert s.stats["late_answers"] == 1 and s._prog[1] == 1 and s._prog[0] > 0 and s._prog[2] == 0


def test_a_bulk_abandoned_at_its_deadline_is_no_heartbeat_when_it_times_out():
    s = _sender()
    s._inflight[7] = {"t0": time.monotonic() - s.deadline_s - 1, "abandoned": False}
    assert s._reap(threading.Semaphore(0)) == 1
    assert s.stats["deadline_errors"] == 1 and s.stats["errors"] == 1 and s._prog[1] == 0
    rec = {"id": 7, "abandoned": False}
    s._send = lambda docs: (rec.update(abandoned=True), setattr(s._tl, "answered", False), (False, False))[2]
    s._post(["d"], 1, threading.Semaphore(0), rec)
    assert s._prog[1] == 0 and s.stats["late_answers"] == 0


def test_a_bulk_whose_post_raised_after_its_deadline_is_no_heartbeat():
    s = _sender()
    rec = {"id": 1, "abandoned": False}

    def boom(docs):
        rec["abandoned"] = True
        raise OSError("connection reset")
    s._send = boom
    s._post(["d"], 1, threading.Semaphore(0), rec)
    assert s._prog[1] == 0 and s.stats["late_answers"] == 0


def test_a_tc_con_05_step_with_a_sender_down_is_invalid_and_left_out_of_the_reading(monkeypatch):
    t = [WALL0 + k * 300 for k in range(3)]
    steps = [_step("L50-10%", 10.0, 300.0, t0_wall=t[0], t1_wall=t[0] + 240),
             _step("L50-25%", 25.0, 300.0, t0_wall=t[1], t1_wall=t[1] + 240),
             _step("L50-40%", 40.0, 3000.0, t0_wall=t[2], t1_wall=t[2] + 240)]
    monkeypatch.setattr(throughput, "_mix", lambda ctx, mix: {"weights": {}, "slo": {"p99_ms": SLO}})
    monkeypatch.setattr(throughput, "_lower_of", lambda *a: (ING * 2, {"os": ING * 2}))
    monkeypatch.setattr(throughput, "_knee", lambda r: 100.0)
    monkeypatch.setattr(throughput, "_headroom", lambda *a: {"ok": True})
    monkeypatch.setattr(throughput, "_stream", lambda ctx: _Stream(down=[(t[1] + 50, t[1] + 120, 0)]))
    monkeypatch.setattr(throughput, "sweep_core", lambda ctx, be, q, rc, prefix="": {"steps": steps, "reading": {}})
    ctx = SimpleNamespace(clock=SimpleNamespace(sleep=lambda s: None),
                          params={"levels": [50], "steps_pct": [10, 25, 40]}, backend=lambda: None,
                          rctx=lambda: None, system="os", ad=".", scale=lambda x: float(x),
                          result_of=lambda tid, s: {"x": 1}, env={"kind": "fake", "run_id": "t"})
    r = throughput.run_sweep_ingest(ctx)
    lv = r["levels"]["50"]
    assert lv["invalid_steps"] == ["L50-25%"] and lv["steps"][1]["invalid"] == STALLED
    assert lv["reading"]["best"]["step"] == "L50-10%"

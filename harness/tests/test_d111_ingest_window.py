# SPDX-License-Identifier: Apache-2.0
"""D-111: a measurement made while an ingest stream sender was down, or with the window's ingest off its target, is
invalid for every driver that runs the stream: TC-MIX-01 (the under-ingest step) and TC-FRS-01 (the marker window)
apply the rule TC-CON-05 applies to its steps. Fake streams and a virtual clock; nothing is sent."""
from types import SimpleNamespace

from obench.clock import VirtualClock
from obench.drivers import load
from obench.drivers.throughput import STALLED, ingest_check

WALL0 = 1_000.0
ING = 1000.0


class _Stream:
    """A stream whose stop() returns per-second ingest log entries (t, rows, errors, rejected) and down intervals."""

    def __init__(self, down=(), rows_per_s=ING, t0=WALL0 - 100, t1=WALL0 + 500):
        self.down, self.rows_per_s, self.t0, self.t1 = [list(d) for d in down], rows_per_s, t0, t1

    def start(self, target, rows_per_s, out_dir):
        pass

    def marker(self, target, marker_id, ts):
        pass

    def stop(self):
        log = [[float(t), int(self.rows_per_s), 0, 0] for t in range(int(self.t0), int(self.t1) + 1)]
        return {"rows": sum(x[1] for x in log), "seconds": self.t1 - self.t0, "rows_per_s": ING, "log": log,
                "senders_down": self.down, "stalls": [], "errors": 0, "rejected": 0}


def _mix_ctx(monkeypatch, stream):
    monkeypatch.setattr(load, "_stream", lambda ctx: stream)
    monkeypatch.setattr(load, "_mix", lambda ctx, name: {"weights": {}})
    monkeypatch.setattr(load, "_one_step", lambda *a, **k: {"step": "under-ingest", "p99_ms": 120.0,
                                                           "t0_wall": WALL0, "t1_wall": WALL0 + 300})
    return SimpleNamespace(params={"rate_rps": 10.0, "ingest_rows_s": ING, "mix": "M-SRE"}, env={"kind": "test"},
                           system="os", ad=".", backend=lambda: None, rctx=lambda: None, result_of=lambda *a: None)


def test_under_ingest_step_with_a_sender_down_in_its_window_is_invalid(monkeypatch):
    res = load.run_under_ingest(_mix_ctx(monkeypatch, _Stream(down=[(WALL0 + 100, WALL0 + 170, 1)])))
    assert res["step"]["invalid"] == STALLED and res["invalid_steps"] == ["under-ingest"]
    assert res["status"] == "error" and STALLED in res["error"] and res["reading"]["best"] is None


def test_under_ingest_step_with_a_sender_down_outside_its_window_is_ok(monkeypatch):
    res = load.run_under_ingest(_mix_ctx(monkeypatch, _Stream(down=[(WALL0 + 310, WALL0 + 380, 1)])))
    assert res["status"] == "ok" and not res["step"].get("invalid") and res["invalid_steps"] == []
    assert res["reading"]["best"] == {"step": "under-ingest"}
    assert abs(res["step"]["ingest"]["rows_per_s"] - ING) < 0.05 * ING


def test_under_ingest_step_with_ingest_off_target_is_invalid(monkeypatch):
    res = load.run_under_ingest(_mix_ctx(monkeypatch, _Stream(rows_per_s=0.8 * ING)))
    assert res["step"]["invalid"].startswith("ingest 80") and res["status"] == "error"


def _frs_ctx(monkeypatch, stream):
    monkeypatch.setattr(load, "_stream", lambda ctx: stream)
    monkeypatch.setattr(load.render, "literals", lambda *a, **k: {})
    monkeypatch.setattr(load.render, "render", lambda *a, **k: "q")
    be = SimpleNamespace(system="os", lang="ppl", execute=lambda *a, **k: SimpleNamespace(ok=True, rows=[[1]]))
    return SimpleNamespace(params={"ingest_rows_s": ING, "duration_s": 60, "markers_per_s": 1, "poll_s": 1.0},
                           env={"kind": "test"}, system="os", ad=".", round=1, backend=lambda: be,
                           rctx=lambda: None, scale=lambda x: x, clock=VirtualClock(wall_base_s=WALL0),
                           cat=SimpleNamespace(get=lambda qid: SimpleNamespace(id=qid)),
                           step=SimpleNamespace(queries=["FRS-MARKER"]), run=SimpleNamespace(id="run-test"),
                           rq=SimpleNamespace(add=lambda *a, **k: None), qid_for=lambda *a: "qid")


def test_freshness_with_a_sender_down_in_the_marker_window_is_invalid(monkeypatch):
    res = load.run_freshness(_frs_ctx(monkeypatch, _Stream(down=[(WALL0 + 20, WALL0 + 40, 0)])))
    assert res["visible"] == res["markers"] > 0
    assert res["invalid"] == STALLED and res["status"] == "error" and STALLED in res["error"]
    assert res["marker_window"][0] == WALL0 and res["marker_window"][1] > WALL0 + 59


def test_freshness_with_a_sender_down_outside_the_marker_window_is_ok(monkeypatch):
    res = load.run_freshness(_frs_ctx(monkeypatch, _Stream(down=[(WALL0 - 80, WALL0 - 10, 0)])))
    assert res["status"] == "ok" and res["invalid"] is None and res["visible"] > 0
    assert abs(res["window_ingest"]["rows_per_s"] - ING) < 0.05 * ING


def test_ingest_check_is_the_tc_con_05_step_rule():
    ist = _Stream(down=[(WALL0 + 10, WALL0 + 20, 2)]).stop()
    assert ingest_check(ist, WALL0, WALL0 + 60, ING, 0.05)[1] == STALLED
    w, why = ingest_check(ist, WALL0 + 30, WALL0 + 90, ING, 0.05)
    assert why is None and w["target_rows_s"] == ING
    assert ingest_check(ist, WALL0 + 30, WALL0 + 90, 2 * ING, 0.05)[1] == "ingest %.0f rows/s, target %.0f" % (
        w["rows_per_s"], 2 * ING)

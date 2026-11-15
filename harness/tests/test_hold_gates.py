# SPDX-License-Identifier: Apache-2.0
"""The gates judge a hold's read level and the levels below it, not the higher level it stepped down from."""
from types import SimpleNamespace

from obench import gates
from obench.drivers import throughput

SLO = 2000.0


class _Clock:
    t = 0

    def now_ns(self):
        return self.t

    def sleep(self, s):
        self.t += int(s * 1e9)


def _hold(monkeypatch, limit_rps, specs):
    rows, clock = [], _Clock()

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        ok = rate <= limit_rps
        meas = float(p.get("measure_s", 180))
        n = max(1, int(rate * meas))
        for k in range(n):
            rows.append({"step": name, "purpose": "q", "t_sched_ns": clock.t + int(k * meas * 1e9 / n),
                         "status": "ok" if ok or k % 3 else "error", "latency_corr_ms": 30.0 if ok else 9000.0,
                         "latency_ms": 30.0})
        clock.t += int((meas + 60) * 1e9)
        return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": 30.0 if ok else 9000.0,
                "error_rate": 0.0 if ok else 0.33, "lag_p99_ms": 0.3, "inflight_cap_full": not ok}
    monkeypatch.setattr(throughput, "_one_step", one)
    src = {"mix": "M-Q", "reading": {"best": {"step": "k"}}, "steps": [{"step": "k", "offered_rps": 10.0}]}
    ctx = SimpleNamespace(clock=clock, params={"of": specs, "hold_s": 600, "window_s": 300, "step_downs": 2},
                          backend=lambda: None, rctx=lambda: None, system="os", scale=lambda x: float(x),
                          result_of=lambda tid, s: src, env={"kind": "fake"}, rq=SimpleNamespace(rows=rows),
                          cat=SimpleNamespace(mixes={"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))
    return throughput.run_hold(ctx)


def test_the_level_a_hold_stepped_down_from_is_not_scored(monkeypatch):
    r = _hold(monkeypatch, 9.5, ["TC-CON-01", "TC-CON-02"])      # 10 req/s overloads, 9 req/s holds
    for spec in ("TC-CON-01", "TC-CON-02"):
        h = r["holds"][spec]
        assert [s["sustained"] for s in h["steps"]] == [False, True]
    scored = gates.scored_steps(r)
    assert scored == {"TC-CON-01-hold1", "TC-CON-02-hold1"}
    assert r["reading"]["best"]["step"] == "TC-CON-02-hold1"


def test_a_hold_with_no_sustained_level_scores_its_lowest_level(monkeypatch):
    r = _hold(monkeypatch, 1.0, ["TC-CON-01"])
    assert not any(s["sustained"] for s in r["holds"]["TC-CON-01"]["steps"])
    assert gates.scored_steps(r) == {"TC-CON-01-hold2"}

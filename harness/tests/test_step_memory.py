# SPDX-License-Identifier: Apache-2.0
"""The conductor does not keep a step's request records alive into the next step, and returns freed memory."""
import gc
import weakref
from types import SimpleNamespace

from obench import memtrim
from obench.drivers import throughput

SLO = 2000.0


class _Rows(list):
    """The unit's records; every slice taken of them is watched with a weak reference."""
    watched = []

    def __getitem__(self, k):
        out = super().__getitem__(k)
        if isinstance(k, slice):
            out = _Rows(out)
            _Rows.watched.append(weakref.ref(out))
        return out


class _Clock:
    t = 0

    def now_ns(self):
        return self.t

    def sleep(self, s):
        self.t += int(s * 1e9)


def test_a_hold_level_s_records_are_freed_before_the_next_level_runs(monkeypatch):
    _Rows.watched = []
    rows, clock, alive_at_start = _Rows(), _Clock(), []

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        gc.collect()
        alive_at_start.append(sum(1 for w in _Rows.watched if w() is not None))
        meas = float(p.get("measure_s", 180))
        n = max(1, int(rate * meas))
        for k in range(n):        # every level misses the target, so the hold steps down twice
            rows.append({"step": name, "purpose": "q", "t_sched_ns": clock.t + int(k * meas * 1e9 / n),
                         "status": "ok", "latency_corr_ms": 9000.0, "latency_ms": 9000.0})
        clock.t += int((meas + 60) * 1e9)
        return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": 9000.0, "error_rate": 0.0,
                "lag_p99_ms": 0.3, "inflight_cap_full": False}
    monkeypatch.setattr(throughput, "_one_step", one)
    src = {"mix": "M-Q", "reading": {"best": {"step": "k"}}, "steps": [{"step": "k", "offered_rps": 2.0}]}
    ctx = SimpleNamespace(clock=clock, params={"of": ["TC-CON-04"], "hold_s": 600, "window_s": 300, "step_downs": 2},
                          backend=lambda: None, rctx=lambda: None, system="os", scale=lambda x: float(x),
                          result_of=lambda tid, s: src, env={"kind": "fake"}, rq=SimpleNamespace(rows=rows),
                          cat=SimpleNamespace(mixes={"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))
    r = throughput.run_hold(ctx)
    assert len(r["holds"]["TC-CON-04"]["steps"]) == 3
    assert alive_at_start == [0, 0, 0]     # no earlier level's records are alive while a level runs


def test_release_never_raises_and_says_whether_memory_was_returned():
    assert memtrim.release() in (True, False)

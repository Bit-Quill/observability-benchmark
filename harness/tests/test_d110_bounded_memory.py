# SPDX-License-Identifier: Apache-2.0
"""D-110 regression: on the post-plan path (sweep, hold, peak; fake backend, the conductor's own clock) the
request records a finished step sliced off a unit's records are not reachable once the next step starts, and a
finished unit's records (its Requests) are not reachable once the next unit's first step starts. Records are
watched with weak references, as in test_step_memory.py. Runs one system so the units run one after another."""
import gc
import os
import weakref
from types import SimpleNamespace

import pytest

from obench import catalog, cli, rundir
from obench.drivers import load, throughput
from obench.rundir import RunDir

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")
SLO = 2000.0


class _Slice(list):
    pass


class _Watched:
    """Stands in for `Requests.rows` (len, iteration, slices); every slice taken is watched."""

    def __init__(self, rq, mem):
        self.rq, self.mem = rq, mem

    def __len__(self):
        return len(self.mem)

    def __iter__(self):
        return iter(self.mem)

    def __getitem__(self, k):
        out = self.mem[k]
        if isinstance(k, slice):
            out = _Slice(out)
            W.slices.append((weakref.ref(out), W.step))
        return out


class W:
    slices, reqs, step, checks = [], [], None, []


@pytest.fixture
def watched(monkeypatch):
    W.slices, W.reqs, W.step, W.checks = [], [], None, []
    orig_rows = rundir.Requests.rows
    orig_init = rundir.Requests.__init__

    def rows(self):
        v = orig_rows.fget(self)
        return _Watched(self, v) if isinstance(v, list) else v

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        W.reqs.append(weakref.ref(self))
    monkeypatch.setattr(rundir.Requests, "rows", property(rows))
    monkeypatch.setattr(rundir.Requests, "__init__", init)

    def wrap(orig):
        def one(ctx, be, weights, rate, p, rc, step, seed_salt=""):
            gc.collect()
            old = sum(1 for r, s in W.slices if r() is not None and s != step)
            other = sum(1 for r in W.reqs if r() is not None and r() is not ctx.rq)
            W.checks.append((step, old, other))
            W.step = step
            return orig(ctx, be, weights, rate, p, rc, step, seed_salt)
        return one
    monkeypatch.setattr(load, "_one_step", wrap(load._one_step))
    monkeypatch.setattr(throughput, "_one_step", wrap(throughput._one_step))
    return W


def test_post_plan_steps_and_units_do_not_keep_earlier_records(tmp_path, watched):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path / "runs")
    rc = cli.main(["run", "--plan", QUICK, "--tier", "S", "--round-index", "1", "--system", "os", "--only",
                   "TC-ING-01,TC-STO-01,TC-SER-01,TC-CON-01,TC-HOLD-01,TC-PEAK-01", "--env", "fake", "--runs", runs,
                   "--run-id", "m1"])
    st = RunDir(runs, "m1").state()
    assert rc == 0, st.get("halted")
    kinds = {s.split("-")[0] for s, _, _ in watched.checks}
    steps = [s for s, _, _ in watched.checks]
    assert any("hold" in s for s in steps) and any(s.startswith("TC-CON-01-") and "hold" not in s for s in steps)
    assert len(steps) >= 4, steps
    leaks = [(s, old, other) for s, old, other in watched.checks if old or other > 1]
    # `other`: Requests alive besides the current unit's; the conductor may hold one finished unit's records
    # while it writes them, never more (a ratchet across units shows as a growing count)
    assert not leaks, (leaks, kinds)
    assert max(o for _, _, o in watched.checks) <= 1


def test_a_two_source_hold_frees_every_level(monkeypatch):
    """Several hold levels for two sources: no earlier level's records are alive when a level starts."""
    rows, alive = [], []

    class Rows(list):
        def __getitem__(self, k):
            out = super().__getitem__(k)
            if isinstance(k, slice):
                out = _Slice(out)
                W.slices.append((weakref.ref(out), None))
            return out
    W.slices = []
    rows = Rows()

    class Clock:
        t = 0

        def now_ns(self):
            return self.t

        def sleep(self, s):
            self.t += int(s * 1e9)
    clock = Clock()

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        gc.collect()
        alive.append(sum(1 for w, _ in W.slices if w() is not None))
        meas = float(p.get("measure_s", 180))
        for k in range(max(1, int(rate * meas))):      # every level misses the target: all levels run
            rows.append({"step": name, "purpose": "q", "t_sched_ns": clock.t + k, "status": "ok",
                         "latency_corr_ms": 9000.0, "latency_ms": 9000.0})
        clock.t += int((meas + 60) * 1e9)
        return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": 9000.0, "error_rate": 0.0,
                "lag_p99_ms": 0.3, "inflight_cap_full": False}
    monkeypatch.setattr(throughput, "_one_step", one)
    src = {"mix": "M-Q", "reading": {"best": {"step": "k"}}, "steps": [{"step": "k", "offered_rps": 2.0}]}
    ctx = SimpleNamespace(clock=clock, params={"of": ["TC-CON-03", "TC-CON-04"], "hold_s": 600, "window_s": 300,
                                               "step_downs": 2},
                          backend=lambda: None, rctx=lambda: None, system="os", scale=lambda x: float(x),
                          result_of=lambda tid, s: src, env={"kind": "fake"}, rq=SimpleNamespace(rows=rows),
                          cat=SimpleNamespace(mixes={"M-Q": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))
    r = throughput.run_hold(ctx)
    assert [len(r["holds"][s]["steps"]) for s in ("TC-CON-03", "TC-CON-04")] == [3, 3]
    assert alive == [0] * 6

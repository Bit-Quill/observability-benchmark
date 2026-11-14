# SPDX-License-Identifier: Apache-2.0
"""H-32: a D-79 knee search with no rate meeting the target is a result, not counted by the halt rule. H-33: the
conductor and its unit processes raise their open-file limit. H-34: G-06 judges the CPU of the unit's own clients,
and a request that waited in the driver's thread pool behind requests waiting for an in-flight slot counts as
system backpressure, not driver lag. All values are synthetic."""
import json
import os
import resource
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq

from obench import catalog, conductor, gates
from obench.backends.base import Result
from obench.clock import RealClock
from obench.drivers import common
from obench.rundir import RunDir, raise_nofile, write_json


def test_raise_nofile_lifts_the_soft_limit_up_to_the_hard_limit():
    code = ("import resource, sys; sys.path.insert(0, %r)\n"
            "s, h = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
            "resource.setrlimit(resource.RLIMIT_NOFILE, (min(256, h), h))\n"
            "from obench.rundir import raise_nofile\n"
            "b, a = raise_nofile(4096)\n"
            "print(b, a, h)" % os.path.join(catalog.REPO_ROOT, "harness"))
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout.split()
    before, after, hard = (int(x) for x in out)
    assert before == min(256, hard) and after == min(4096, hard)
    assert raise_nofile(1) == (resource.getrlimit(resource.RLIMIT_NOFILE)[0],) * 2      # never lowered


def _attempt(rd, unit, status, result, **kw):
    os.makedirs(rd.p(unit, "a1"), exist_ok=True)
    write_json(rd.p(unit, "a1", "result.json"), result)
    write_json(rd.p(unit, "manifest.json"), {"unit": unit, "current": 1,
                                             "attempts": [dict({"attempt": 1, "status": status}, **kw)]})


def test_a_no_knee_result_is_not_counted_by_the_halt_rule(tmp_path):
    rd = RunDir(str(tmp_path), "r")
    os.makedirs(rd.path, exist_ok=True)
    _attempt(rd, "r1-TC-CON-03-os", "invalid", {"fail": "D-79 knee search: no step met every limit"},
             result_status="fail", gates_failed=[])
    _attempt(rd, "r1-TC-CON-02-os", "failed", {}, saturation_failed=True)
    _attempt(rd, "r1-TC-DSH-01-os", "failed", {"status": "error", "error": "OSError"}, result_status="error")
    _attempt(rd, "r1-TC-CON-04-os", "invalid", {"fail": "D-79 knee search: no step met every limit"},
             result_status="fail", gates_failed=["G-06"])            # a blocking gate: counted
    _attempt(rd, "r1-TC-CON-01-os", "invalid", {}, knee_failed=True)
    by = {u: conductor.counted_out(rd.attempts(u)[-1], rd, u) for u in (
        "r1-TC-CON-03-os", "r1-TC-CON-02-os", "r1-TC-DSH-01-os", "r1-TC-CON-04-os", "r1-TC-CON-01-os")}
    assert by == {"r1-TC-CON-03-os": True, "r1-TC-CON-02-os": True, "r1-TC-DSH-01-os": False,
                  "r1-TC-CON-04-os": False, "r1-TC-CON-01-os": True}


def test_a_d77_or_knee_failure_with_a_blocking_gate_counts(tmp_path):
    """D-77 / D-85: a unit that failed a blocking gate is a fault of the run even when it also did not saturate the
    system (an overloaded client fails G-06 and is judged "not saturated: client limit")."""
    rd = RunDir(str(tmp_path), "r")
    os.makedirs(rd.path, exist_ok=True)
    _attempt(rd, "r1-TC-CON-02-os", "failed", {}, saturation_failed=True, gates_failed=["G-04"])
    _attempt(rd, "r1-TC-CON-03-os", "invalid", {}, knee_failed=True, gates_failed=["G-06"])
    _attempt(rd, "r1-TC-CON-01-os", "failed", {}, saturation_failed=True, gates_failed=[])
    by = {u: conductor.counted_out(rd.attempts(u)[-1], rd, u) for u in (
        "r1-TC-CON-02-os", "r1-TC-CON-03-os", "r1-TC-CON-01-os")}
    assert by == {"r1-TC-CON-02-os": False, "r1-TC-CON-03-os": False, "r1-TC-CON-01-os": True}
    assert conductor.is_test_result({"saturation_failed": True}) is True
    assert conductor.is_test_result({"saturation_failed": True, "gates_failed": ["G-06"]}) is False


def _stub_conductor(rd, units_result, halt_after=1):
    plan = SimpleNamespace(doc={}, halt_failed_units=halt_after, name="p")
    c = conductor.Conductor(plan, None, {}, rd, None)
    step = SimpleNamespace(key="s1", test=SimpleNamespace(type="throughput", phase="measure"))
    rd.save_state({"run_id": rd.id, "state": "measuring", "failed_units": 0, "archive": {},
                   "steps": [{"key": "s1", "units": [], "status": "pending"}]})
    c.run_step = lambda s: units_result
    return c, step


def test_execute_halts_on_a_d77_failure_with_a_blocking_gate(tmp_path):
    rd = RunDir(str(tmp_path), "r")
    os.makedirs(rd.path, exist_ok=True)
    c, step = _stub_conductor(rd, [{"unit": "r1-TC-CON-02-os", "status": "failed", "saturation_failed": True,
                                    "knee_failed": False, "gates_failed": ["G-06"], "result_status": "ok"}])
    st = c.execute([step], resume=True, report=False)
    assert st["state"] == "halted" and st["failed_units"] == 1 and not st.get("not_counted")
    rd2 = RunDir(str(tmp_path), "r2")
    os.makedirs(rd2.path, exist_ok=True)
    c, step = _stub_conductor(rd2, [{"unit": "r1-TC-CON-02-os", "status": "failed", "saturation_failed": True,
                                     "knee_failed": False, "gates_failed": [], "result_status": "ok"}])
    st = c.execute([step], resume=True, report=False)
    assert st["state"] == "reported" and st["failed_units"] == 0 and st["not_counted"] == ["r1-TC-CON-02-os"]


def _unit_dir(ad, client, cpu_by_client, clients=None):
    os.makedirs(os.path.join(ad, "telemetry"), exist_ok=True)
    for c, v in cpu_by_client.items():
        pq.write_table(pa.table({"cpu_pct": [v] * 20}), os.path.join(ad, "telemetry", "client-%s.parquet" % c))
    write_json(os.path.join(ad, "result.json"), {"steps": [{"step": "m", "clients": clients or []}],
                                                 "step_order": ["m"], "lateness_limit_ms": 5.0,
                                                 "reading": {"best": {"step": "m"}}})
    from obench.rundir import Requests
    rq = Requests()
    for i in range(50):
        t = 1_000_000_000 + i * 1_000_000
        rq.add(Result(status="ok", t_start_ns=t, t_end_ns=t + 1_000_000, columns=[], rows=None, n_rows=0, n_bytes=0),
               qid="S1", query_id="q%d" % i, purpose="hot", step="m", t_sched_ns=t)
    rq.write(os.path.join(ad, "requests.parquet"))
    return next(x for x in gates.evaluate(ad, {"type": "under_ingest", "client": client}) if x["gate"] == "G-06")


def test_g06_judges_the_cpu_of_the_units_own_clients(tmp_path):
    busy = {"cli-a": 80.0, "cli-b": 40.0}
    r = _unit_dir(str(tmp_path / "b"), "cli-b", busy)
    assert r["status"] == "pass" and r["values"]["client_cpu_p95"] == 40.0 and r["values"]["cpu_clients"] == ["cli-b"]
    r = _unit_dir(str(tmp_path / "a"), "cli-a", busy)
    assert r["status"] == "fail" and r["values"]["client_cpu_p95"] == 80.0
    # a unit whose driver processes ran on both clients is judged on both
    r = _unit_dir(str(tmp_path / "ab"), "cli-b", busy, clients=["cli-a", "cli-b"])
    assert r["status"] == "fail" and r["values"]["cpu_clients"] == ["cli-a", "cli-b"]


def test_pool_wait_behind_a_full_in_flight_cap_is_backpressure_not_driver_lag(monkeypatch):
    """Two in-flight slots, slow answers, and few spare threads: most requests wait in the thread pool's queue. That
    wait is counted with the slot wait; the driver's own timer lag stays small."""
    monkeypatch.setattr(common, "MAX_WAITING_THREADS", 1)
    monkeypatch.setattr(common, "_record", lambda *a, **k: None)

    def prep(ctx, be, it, timeout_s):
        def fire():
            t = time.monotonic_ns()
            time.sleep(0.2)
            return SimpleNamespace(t_start_ns=t, t_end_ns=time.monotonic_ns())
        return fire
    monkeypatch.setattr(common, "_prepare", prep)
    clock = RealClock()
    ctx = SimpleNamespace(clock=clock, live=None)
    items = [common.Item(t=k * 0.01, qid="S1", lit=None, purpose="hot", i=k) for k in range(40)]
    r = common._threaded(ctx, None, items, 5.0, 2, 0.5, [], None)
    late = sorted(r["sched_lag_ms"])
    slots = sorted(r["slot_wait_ms"])
    assert r["max_inflight"] == 2 and len(late) == 40
    assert late[int(0.99 * 39)] < 50.0                      # the timers themselves were on time
    assert slots[-1] > 1000.0                               # the queue behind the full cap: seconds of backpressure

# SPDX-License-Identifier: Apache-2.0
"""The job ETA while a long unit (a hold) runs no longer slips. With half the post-plan's units done, the old
projection spread the running hold's elapsed time over the units done, so the ETA moved 2 h per hour of the hold."""
import json
import os
import threading
import time
from pathlib import Path

from obench.campaign import status as cs
from obench.rundir import RunDir
from obench.unitplan import planned_s

T = 1_900_000_000.0
HOLD = {"of": ["TC-CON-01", "TC-CON-02", "TC-CON-03", "TC-CON-04", "TC-CON-05@50"], "hold_s": 1200, "warmup_s": 60,
        "step_downs": 2, "lead_s": 120}


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _view():
    return {"id": "t1", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 6.0}


def _js(hold_eta=None):
    pg = {"unit": "r1-TC-HOLD-01-ch", "units_running": ["r1-TC-HOLD-01-ch", "r1-TC-HOLD-01-os"]}
    if hold_eta:
        pg.update(eta_unit_at=iso(hold_eta), eta_basis="worst case of the unit's plan from its start")
    # the post-plan started at T; its first 2 steps (4 of 8 units) ended at T + 2 h; the hold runs since then
    return {"phase": "running", "run_started": iso(T - 13 * 3600), "post": {"run": "x-tp", "started": iso(T)},
            "conductor": {"units": 8, "units_done": 4, "last_step_end": iso(T + 2 * 3600)}, "progress": pg}


def test_hold_plan_worst_case():
    assert planned_s("hold", HOLD) == 5 * 3 * 1260 + 120
    assert planned_s("hold", HOLD, 0.01) == (5 * 3 * 1260 + 120) * 0.01
    assert planned_s("hold", {}) == 4 * 3 * 1260
    assert planned_s("peak", {"of": ["TC-CON-01"]}) is None and planned_s("sweep", {}) is None


def test_eta_does_not_slip_while_the_hold_runs():
    hold_end = T + 2 * 3600 + planned_s("hold", HOLD)
    seen = []
    for h in (3.0, 4.0, 5.0):
        t, basis = cs.eta(_view(), _js(hold_end), T + h * 3600, {})
        seen.append(t)
        assert "running r1-TC-HOLD-01-ch, r1-TC-HOLD-01-os ends" in basis and "then 2 unit(s)" in basis
    # the hold ends at its plan's worst case; the 2 units after it take 0.5 h each (4 units in 2 h)
    assert seen == [hold_end + 2 * 1800] * 3
    # what the old rule gave: now + elapsed x (8/4 - 1), 2 h later per hour
    old = [T + h * 3600 + h * 3600 for h in (3.0, 4.0, 5.0)]
    assert old[1] - old[0] == 2 * 3600


def test_eta_without_a_unit_eta_holds_still_until_now_passes_it():
    a, _ = cs.eta(_view(), _js(), T + 3 * 3600, {})
    b, basis = cs.eta(_view(), _js(), T + 3.5 * 3600, {})
    assert a == b == T + 2 * 3600 + 4 * 1800 and "per unit up to" in basis
    c, _ = cs.eta(_view(), _js(), T + 5 * 3600, {})
    assert c == T + 5 * 3600                          # overdue: never earlier than now


def test_progress_writer_gives_a_hold_its_plan_eta(tmp_path):
    from obench.conductor import ProgressWriter
    t0 = time.time()

    class C:
        lock = threading.Lock()
        running = {"r1-TC-HOLD-01-ch": {"started": iso(t0), "t0": t0, "budget_s": None, "step": "r1-TC-HOLD-01",
                                        "planned_s": planned_s("hold", HOLD), "rq": None, "live": None}}
        run = RunDir(str(tmp_path), "h1")
        env = {}
    os.makedirs(C.run.path)
    ProgressWriter(C).write()
    d = json.loads(Path(C.run.p("progress.json")).read_text())
    assert d["eta_unit_at"] == iso(t0 + 19020) and d["eta_basis"].startswith("worst case of the unit's plan")

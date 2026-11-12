# SPDX-License-Identifier: Apache-2.0
"""The ETA of a round whose throughput post-plan runs: the conductor's units are the post-plan's, so progress is
measured from the post-plan's start and only a secondary post-plan is added after it. Synthetic times."""
import time

from obench.campaign import status as cs

NOW = 1_900_000_000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _view():
    return {"id": "t1", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 7.5, "secondary_h": 2.0,
            "secondary_rule": "D-84"}


def test_eta_while_the_post_plan_runs_is_measured_from_the_post_plans_start():
    js = {"phase": "running", "run_started": iso(NOW - 13 * 3600),
          "post": {"run": "x-tp", "started": iso(NOW - 2 * 3600)}, "conductor": {"units": 8, "units_done": 4}}
    t, basis = cs.eta(_view(), js, NOW, {})
    # 4 of 8 post-plan units in 2 h: 2 h left, then the 2 h secondary post-plan
    assert t == NOW + 2 * 3600 + 2 * 3600, basis
    assert basis.startswith("post-plan measured: 4 of 8 units done in 2.0 h") and "D-84 secondary" in basis
    js["conductor"] = {"units": 8, "units_done": 1}
    t, basis = cs.eta(_view(), js, NOW, {})
    assert t == NOW - 2 * 3600 + 5.5 * 3600 + 2 * 3600 and basis.startswith("post-plan estimate from its start")


def test_eta_of_the_main_plan_is_unchanged():
    js = {"phase": "running", "run_started": iso(NOW - 3600), "conductor": {"units": 10, "units_done": 2}}
    t, basis = cs.eta(_view(), js, NOW, {})
    assert t == NOW - 3600 + 10 * 3600 + 7.5 * 3600 and basis.startswith("plan estimate from run start")

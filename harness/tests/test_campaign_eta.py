# SPDX-License-Identifier: Apache-2.0
"""The shared ETA rule (obench.campaign.status.eta): run start + estimate as the floor, a measured projection only
with measured progress, the post-plan added, pending jobs chained, the campaign ETA on the critical path."""
from obench.campaign import status as S

H = 3600.0
NOW = 1_800_000_000.0


def iso(t):
    import datetime as dt
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def view(**kw):
    d = {"id": "j", "kind": "round", "estimate_h": 20}
    d.update(kw)
    return S.job_view(d)


def test_running_early_in_the_load_uses_run_start_plus_estimate():
    v = view()
    js = {"phase": "running", "run_started": iso(NOW - 2 * H),
          "conductor": {"units": 43, "units_done": 8, "current": "r1-TC-ING-01"}}
    t, basis = S.eta(v, js, NOW, {})
    assert t == NOW - 2 * H + 20 * H and basis.startswith("plan estimate from run start")


def test_measured_load_projection_wins_only_when_later():
    v = view()
    js = {"phase": "running", "run_started": iso(NOW - 2 * H), "conductor": {"units": 43, "units_done": 8}}
    slow = S.load_projection(v, NOW, os_left=3e9, os_rate=1e5)          # 8.3 h of load + 11 h after
    t, basis = S.eta(v, js, NOW, {}, measured=slow)
    assert t == slow["t"] and "measured 100.0k rows/s" in basis and "3.0B rows left" in basis
    fast = S.load_projection(v, NOW, os_left=1e8, os_rate=4e5)
    t, basis = S.eta(v, js, NOW, {}, measured=fast)
    assert t == NOW + 18 * H and "measured projection is earlier" in basis


def test_post_plan_is_added_and_named():
    v = S.job_view({"id": "j", "kind": "round", "estimate_h": 20, "post_plan": {"plan": "plans/throughput.yaml"}})
    js = {"phase": "running", "run_started": iso(NOW), "conductor": {}}
    t, basis = S.eta(v, js, NOW, {})
    assert t == NOW + 24 * H and "post-plan" in basis
    assert S.job_view({"id": "s", "kind": "sweep", "post_plan": True})["post_plan_h"] == 0


def test_pending_chains_after_dependencies_and_halted_has_none():
    a = view(id="a")
    b = S.job_view({"id": "b", "kind": "repro", "estimate_h": 20, "needs": ["a"]})
    etas = {"a": S.eta(a, {"phase": "running", "run_started": iso(NOW), "conductor": {}}, NOW, {})}
    t, basis = S.eta(b, {"phase": "pending"}, NOW, etas)
    assert t == NOW + 20 * H + S.DEPLOY_LEAD_S + 20 * H and "after a" in basis
    h = S.eta(a, {"phase": "halted"}, NOW, {})
    assert h[0] is None
    t, basis = S.eta(b, {"phase": "pending"}, NOW, {"a": h})
    assert t is None and "no ETA" in basis


def test_start_after_terminal_dependency_that_stopped_is_met():
    """A tune job that starts once the rehearsal has ended: a halted rehearsal is an end, not a missing ETA."""
    reh = view(id="rehearsal")
    tune = S.job_view({"id": "tune", "kind": "tune", "estimate_h": 22, "needs": ["rehearsal"],
                       "params": {"start_after_terminal": ["rehearsal"]}})
    etas = {"rehearsal": S.eta(reh, {"phase": "halted"}, NOW, {})}
    t, basis = S.eta(tune, {"phase": "preparing"}, NOW, etas)
    assert t == NOW + 22 * H and "after rehearsal" in basis
    other = S.job_view({"id": "x", "kind": "round", "estimate_h": 20, "needs": ["rehearsal"]})
    assert S.eta(other, {"phase": "pending"}, NOW, etas)[0] is None     # a plain dependency still blocks


def test_critical_path():
    vs = [view(id="a"), S.job_view({"id": "b", "kind": "repro", "estimate_h": 5, "needs": ["a"]}), view(id="c")]
    etas = {"a": (NOW + 10 * H, "x"), "b": (NOW + 16 * H, "y"), "c": (NOW + 12 * H, "z")}
    cp = S.critical_path(vs, etas)
    assert cp["job"] == "b" and cp["path"] == ["a", "b"] and cp["eta"] == NOW + 16 * H


def _full_m():
    """The full-m-v1 shape: two rounds running on the account's two stacks, a third queued for capacity, the
    reproduction round pending after round 1 on a stack of its own."""
    pp = {"plan": "plans/throughput.yaml", "kinds": ["round", "repro"], "estimate_h": 5.5}
    spec = {"estimate_h": 15, "post_plan": pp}
    views = [S.job_view(j, spec) for j in (
        {"id": "t0-r1", "kind": "round", "estimate_h": 10}, {"id": "t0-r2", "kind": "round", "estimate_h": 9.5},
        {"id": "t0-r3", "kind": "round", "estimate_h": 11.5},
        {"id": "repro", "kind": "repro", "estimate_h": 10.5, "needs": ["t0-r1"]})]
    jss = {"t0-r1": {"phase": "running", "run_started": iso(NOW), "conductor": {}},
           "t0-r2": {"phase": "running", "run_started": iso(NOW), "conductor": {}},
           "t0-r3": {"phase": "queued", "queued_since": iso(NOW - 9 * H)}, "repro": {"phase": "pending"}}
    stacks = {"t0-r1": {"pool": "a", "new": False}, "t0-r2": {"pool": "a", "new": False},
              "t0-r3": {"pool": "a", "new": True}, "repro": {"pool": "a", "new": True}}
    return views, jss, stacks


def test_a_job_waiting_for_a_stack_starts_when_the_earliest_holder_ends():
    views, jss, stacks = _full_m()
    etas, views = S.campaign_etas(views, jss, NOW, stacks=stacks)
    r1, r2 = NOW + 15.5 * H, NOW + 15 * H
    assert etas["t0-r1"][0] == r1 and etas["t0-r2"][0] == r2
    # t0-r3 takes the stack t0-r2 releases first; repro, after t0-r1, the one t0-r1 releases
    assert etas["t0-r3"][0] == r2 + S.DEPLOY_LEAD_S + 17 * H
    assert "a free stack when t0-r2 ends" in etas["t0-r3"][1]
    assert etas["repro"][0] == r1 + S.DEPLOY_LEAD_S + 16 * H and "after t0-r1 and a free stack when t0-r1" in \
        etas["repro"][1]
    cp = S.critical_path(views, etas)
    assert cp["job"] == "t0-r3" and cp["eta"] == max(t for t, _ in etas.values()) and cp["path"] == ["t0-r2", "t0-r3"]
    # the per-job rule alone (what Mission Control showed) starts the queued round from now
    assert S.eta(views[2], jss["t0-r3"], NOW, {})[0] == NOW + S.DEPLOY_LEAD_S + 17 * H
    # a queued job waits for a stack even without stack information (one pool, stacks released at the end)
    plain, _ = S.campaign_etas(_full_m()[0], jss, NOW)
    assert plain["t0-r3"][0] == r2 + S.DEPLOY_LEAD_S + 17 * H


def test_no_wait_without_a_full_pool_or_a_releasing_holder():
    views, jss, stacks = _full_m()
    jss["t0-r3"] = {"phase": "pending"}                 # nothing queued: the account had room
    etas, _ = S.campaign_etas(views, jss, NOW, stacks=stacks)
    assert etas["t0-r3"][0] == NOW + S.DEPLOY_LEAD_S + 17 * H and "free stack" not in etas["repro"][1]
    views, jss, stacks = _full_m()
    for k in ("t0-r1", "t0-r2"):
        stacks[k]["teardown"] = False                   # stacks kept: nothing is released, the plain rule stands
    etas, _ = S.campaign_etas(views, jss, NOW, stacks=stacks)
    assert etas["t0-r3"][0] == NOW + S.DEPLOY_LEAD_S + 17 * H


def test_spend_counts_a_stack_from_the_campaigns_first_use():
    st = {"created": iso(NOW - 10 * H),
          "jobs": {"t0-r1": {"run": "old", "started": iso(NOW - 10 * H)}, "t0-r2": {"run": "new", "started": iso(NOW - 10 * H)}},
          "stacks": {"old": {"created": iso(NOW - 60 * H), "usd_per_h": 10.0},
                     "new": {"created": iso(NOW - 9 * H), "usd_per_h": 10.0},
                     "gone": {"created": iso(NOW - 8 * H), "down": iso(NOW - 6 * H), "usd_per_h": 1.0}}}
    rows, total = S.stack_spend(st, NOW)
    r = {x["run"]: x for x in rows}
    assert r["old"]["up_h"] == 10 and r["old"]["up_total_h"] == 60 and r["old"]["spend_usd"] == 100
    assert r["old"]["counted_from"] == iso(NOW - 10 * H)
    assert r["new"]["up_h"] == 9 and r["gone"]["up_h"] == 2 and total == 100 + 90 + 2

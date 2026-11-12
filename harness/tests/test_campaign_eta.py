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
    assert t == slow["t"] and "measured on the dashboard (CloudWatch): 100.0k rows/s" in basis and "3.0B rows left" in basis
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


def _steps(r, tests, role="main"):
    return [{"key": "r%d-%s" % (r, t), "test": t, "role": role,
             "units": ["r%d-%s-both" % (r, t)] if t == "TC-VAL-01" else ["r%d-%s-os" % (r, t), "r%d-%s-ch" % (r, t)]}
            for t in tests]


MAIN = ["COMPAT", "TC-ING-01", "TC-STO-01", "TC-VAL-01", "TC-SER-01", "TC-CON-04"]
POST = ["TC-HOLD-01", "TC-PEAK-01"]
W = {("COMPAT", "os"): (120.0, "m"), ("COMPAT", "ch"): (60.0, "m"), ("TC-SER-01", "os"): (400.0, "m"),
     ("TC-SER-01", "ch"): (100.0, "m"), ("TC-CON-04", "*"): (3600.0, "m"), ("TC-HOLD-01", "*"): (1200.0, "m"),
     ("TC-PEAK-01", "*"): (600.0, "m")}


def test_schedule_finished_running_pending_add_up_to_the_round_eta():
    views, jss, stacks = _full_m()
    etas, views = S.campaign_etas(views, jss, NOW, stacks=stacks)
    t = etas["t0-r1"][0]
    post = views[0]["post_plan_h"] * H
    units = {"r1-COMPAT-os": {"started_at": iso(NOW - 2 * H), "ended_at": iso(NOW - 1.9 * H), "status": "done"},
             "r1-COMPAT-ch": {"started_at": iso(NOW - 2 * H), "ended_at": iso(NOW - 1.95 * H), "status": "done"},
             "r1-TC-ING-01-os": {"started_at": iso(NOW - 1.9 * H), "status": "running"},
             "r1-TC-ING-01-ch": {"started_at": iso(NOW - 1.9 * H), "status": "running"}}
    proj = {"r1-TC-ING-01-os": (NOW + 0.5 * H, "measured os"), "r1-TC-ING-01-ch": (NOW + 0.7 * H, "measured ch")}
    rows, run_end = S.round_schedule(_steps(1, MAIN) + _steps(1, POST, "post"), NOW - 2 * H, t - post, t,
                                     units, W, NOW, proj)
    by = {r["unit"]: r for r in rows}
    # finished: actual start and end
    assert by["r1-COMPAT-os"]["start_kind"] == by["r1-COMPAT-os"]["end_kind"] == "actual"
    assert by["r1-COMPAT-os"]["end"] == NOW - 1.9 * H
    # running: actual start, estimated end from the measured projection; the load step ends with ClickHouse
    ing = by["r1-TC-ING-01-ch"]
    assert ing["start_kind"] == "actual" and ing["end_kind"] == "estimate" and ing["end"] == NOW + 0.7 * H
    assert run_end == NOW + 0.7 * H
    # pending: chained from the running step's end in plan order, estimates, and the last one ends at the ETA
    sto = by["r1-TC-STO-01-os"]
    assert sto["start"] == NOW + 0.7 * H and sto["start_kind"] == "estimate"
    assert by["r1-TC-SER-01-os"]["start"] == by["r1-TC-SER-01-ch"]["start"]                 # side by side
    assert by["r1-TC-SER-01-os"]["end"] > by["r1-TC-SER-01-ch"]["end"]                      # by typical duration
    assert by["r1-TC-CON-04-os"]["start"] == by["r1-TC-SER-01-os"]["end"]                   # a step takes its longest
    assert abs(max(r["end"] for r in rows if r["role"] == "main") - (t - post)) < 1e-6
    assert by["r1-TC-HOLD-01-os"]["start"] == t - post and max(r["end"] for r in rows) == t
    # a pending round after a stack wait: t0-r3 starts when t0-r2's stack is free, and ends at its own ETA
    t3 = etas["t0-r3"][0]
    v3 = views[2]
    start3 = t3 - v3["post_plan_h"] * H - v3["estimate_h"] * H
    assert start3 == etas["t0-r2"][0] + S.DEPLOY_LEAD_S
    rows3, end3 = S.round_schedule(_steps(3, MAIN) + _steps(3, POST, "post"), start3, t3 - v3["post_plan_h"] * H, t3,
                                   {}, W, NOW)
    assert end3 is None and rows3[0]["start"] == start3 and max(r["end"] for r in rows3) == t3
    assert all(r["start_kind"] == r["end_kind"] == "estimate" for r in rows3)
    assert all(r["start"] <= r["end"] for r in rows3)
    # the load is exclusive: ClickHouse starts when OpenSearch ends
    r3 = {r["unit"]: r for r in rows3}
    assert r3["r3-TC-ING-01-ch"]["start"] == r3["r3-TC-ING-01-os"]["end"]
    # the campaign ETA is the end of the latest round's schedule
    assert S.critical_path(views, etas)["eta"] == t3


def test_schedule_running_step_past_the_estimate_leaves_no_time_and_says_so():
    units = {"r1-COMPAT-os": {"started_at": iso(NOW - 3 * H), "status": "running"}}
    rows, end = S.round_schedule(_steps(1, ["COMPAT", "TC-SER-01"]), NOW - 3 * H, NOW + 60, NOW + 60, units,
                                 {("COMPAT", "os"): (5 * H, "m")}, NOW)
    by = {r["unit"]: r for r in rows}
    assert by["r1-COMPAT-os"]["end"] == NOW + 2 * H and end == NOW + 2 * H
    assert "no time left" in by["r1-TC-SER-01-os"]["basis"]


def test_load_projection_gives_the_load_end():
    v = view()
    p = S.load_projection(v, NOW, os_left=1e8, os_rate=1e5, ch_rows=2e8, ch_rate=1e6)
    assert p["os_end"] == NOW + 1000 and p["load_end"] == NOW + 1200 and "rows left" in p["load_basis"]


def test_a_part_whose_start_gives_no_time_keeps_its_own_eta():
    """A part with a budget whose start reads as no time (cstatus.part_eta gives none) keeps its recorded ETA, as
    before the shared rule; a part with a start gets the budget rule, never before now."""
    from obench.mc import publish as P
    pub = P.Publisher.__new__(P.Publisher)
    pub.poll_s = 60.0
    base = {"id": "p1", "budget_s": 600, "eta_at": "2026-11-12T10:00:00Z", "eta_basis": "engine", "units": []}
    v = pub.part_view(dict(base, started="1970-01-01T00:00:00Z"), 1_794_000_000.0)
    assert (v["eta_at"], v["eta_basis"]) == ("2026-11-12T10:00:00Z", "engine")
    v = pub.part_view(dict(base, started="2026-11-06T21:00:00Z"), 1_794_000_000.0)
    assert v["eta_at"] == "2026-11-06T21:20:00Z" and v["eta_basis"].startswith("group budget 600s")

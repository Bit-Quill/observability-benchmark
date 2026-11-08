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

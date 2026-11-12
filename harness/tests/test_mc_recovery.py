# SPDX-License-Identifier: Apache-2.0
"""Mission Control during a recovery and under bad inputs: a halted job whose failed units are rerun on the loaded
data is shown `recovering` with its rerun units, the resume result and an ETA chained after the reruns, from the
recovery file or from the engine's own record; unknown phases are shown as they are; half-written engine files keep
the last good snapshot; an unreachable client is shown with its last-seen time; the truth check reports a mismatch
only on its second sighting and a stale publisher at once. All names, times and values are synthetic."""
import json
import time
from types import SimpleNamespace

from obench.campaign import status as cs
from obench.mc import truthcheck
from obench.mc.publish import Publisher

NOW = 1_900_000_000.0


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _job(phase="halted", **kw):
    return dict({"phase": phase, "conductor": {"steps": 20, "steps_done": 16}}, **kw)


def _rec(**kw):
    return dict({"stack": "sa", "run": "sa-r1", "reason": "rerun after a client fault", "updated": iso(NOW - 60),
                 "reachable": True, "last_seen": iso(NOW - 60),
                 "units": [{"unit": "r1-TC-AA-01-os", "attempt": "a2", "state": "running",
                            "started_at": iso(NOW - 600)},
                           {"unit": "r1-TC-AA-01-ch", "attempt": "a2", "state": "done",
                            "started_at": iso(NOW - 600), "ended_at": iso(NOW - 120)}],
                 "resume": None}, **kw)


def test_halted_to_recovering_to_resumed_and_a_second_halt():
    v = cs.recovery_view(_job(), _rec(), NOW)
    assert v["state"] == "recovering" and v["label"] == "recovering" and v["source"] == "recovery file"
    os_ = v["units"][0]
    assert os_["eta_kind"] == "estimate" and os_["eta"] == NOW - 600 + cs.RERUN_DEFAULT_S
    assert v["units"][1]["eta_kind"] == "actual"
    # the resume waiter answered yes: still halted for the engine, so "resumed, waiting for the engine"
    r = _rec(resume={"result": "yes", "at": iso(NOW - 30)},
             units=[dict(u, state="done", ended_at=iso(NOW - 40)) for u in _rec()["units"]])
    assert cs.recovery_view(_job(), r, NOW)["state"] == "resumed"
    # handed back: running, shown as recovered while recent
    assert cs.recovery_view(_job("running"), r, NOW)["label"] == "recovered"
    # and forgotten after RECOVERY_RECENT_S
    assert cs.recovery_view(_job("running"), r, NOW + cs.RECOVERY_RECENT_S + 600) is None
    # a rerun that failed: the waiter says no
    bad = _rec(resume={"result": "no", "note": "r1-TC-AA-01-os a2 invalid ['G-06']"},
               units=[dict(_rec()["units"][0], state="invalid", ended_at=iso(NOW - 10))])
    assert cs.recovery_view(_job(), bad, NOW)["label"] == "recovering: rerun failed"
    # a second halt after the hand-back: the job's phase changed after the recovery record: shown halted again
    assert cs.recovery_view(_job("halted", phase_since=iso(NOW + 5 * 3600)), r, NOW + 5 * 3600 + 60) is None


def test_engine_rerun_record_wins_and_unreachable_client_is_unknown():
    own = {"units": [{"unit": "r1-TC-AA-01-os", "attempt": "a3", "state": "running", "started_at": iso(NOW - 60)}]}
    v = cs.recovery_view(_job("rerunning", rerun=own), _rec(), NOW)
    assert v["source"] == "engine" and v["units"][0]["attempt"] == "a3"
    u = cs.recovery_view(_job(), _rec(reachable=False), NOW)
    assert u["state"] == "unknown" and u["label"].startswith("recovering (unknown, last seen ")
    assert cs.recovery_view(_job(), {"units": "not a list"}, NOW)["state"] in ("unknown", "recovering")


def test_eta_is_chained_after_the_reruns():
    view = {"id": "t1", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0}
    js = _job()
    rv = cs.recovery_view(js, _rec(), NOW)
    cs.add_recovery(view, js, rv, NOW)
    t, basis = cs.eta(view, js, NOW, {})
    end = NOW - 600 + cs.RERUN_DEFAULT_S
    assert t == end + 10 * 3600 * 4 / 20 + 5 * 3600 and basis.startswith("recovering: reruns end")
    # without a recovery a halted job has no ETA
    assert cs.eta({"id": "t1", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0}, js, NOW,
                  {})[0] is None


def _pub(tmp_path):
    p = Publisher.__new__(Publisher)
    p.entry, p.root_home, p.state_path = {"id": "c1"}, str(tmp_path), tmp_path / "state.json"
    p.status_path = tmp_path / "status.json"
    p.bind = {}
    return p


def test_unknown_phase_is_a_raw_label_and_recovering_label(tmp_path):
    p = _pub(tmp_path)
    assert p.phase_label({"phase": "brand_new_phase"}) == "brand_new_phase (unknown phase)"
    assert p.phase_label({"phase": "running"}) == "running"
    assert p.phase_label(dict(_job(), _recovery=_rec())) == "recovering"
    d = p.recovery_doc(dict(_job(), _recovery=_rec()))
    assert d["state"] == "recovering" and d["units"][0]["eta"].endswith("Z") and d["end"].endswith("Z")
    assert p.recovery_doc({"phase": "running"}) is None


def test_half_written_engine_files_keep_the_last_good_snapshot(tmp_path):
    p = _pub(tmp_path)
    (tmp_path / "state.json").write_text(json.dumps({"jobs": {"t1": {"phase": "running"}}}))
    assert p.read_last_good(tmp_path / "state.json", "state")["jobs"]["t1"]["phase"] == "running"
    (tmp_path / "state.json").write_text('{"jobs": {"t1": {"pha')          # half written
    d = p.read_last_good(tmp_path / "state.json", "state")
    assert d["jobs"]["t1"]["phase"] == "running" and "state" in p.stale_inputs
    (tmp_path / "state.json").write_text(json.dumps({"jobs": {}}))
    assert p.read_last_good(tmp_path / "state.json", "state") == {"jobs": {}} and "state" not in p.stale_inputs
    assert p.read_last_good(tmp_path / "missing.json", "other") == {}


def test_recovery_file_attaches_to_its_job_and_bad_files_are_ignored(tmp_path):
    p = _pub(tmp_path)
    (tmp_path / "state.json").write_text(json.dumps({"jobs": {"t1": _job(), "t2": {"phase": "queued"}}}))
    (tmp_path / "status.json").write_text("{}")
    (tmp_path / "overlays" / "recovery").mkdir(parents=True)
    f = tmp_path / "overlays" / "recovery" / "c1.json"
    f.write_text(json.dumps({"jobs": {"t1": _rec()}}))
    st, _ = p.engine_files()
    assert st["jobs"]["t1"]["_recovery"]["run"] == "sa-r1" and "_recovery" not in st["jobs"]["t2"]
    f.write_text("[1, 2")
    st, _ = p.engine_files()
    assert "_recovery" not in st["jobs"]["t1"]


def test_a_recovering_job_still_holds_its_stack_for_the_stack_wait():
    """A halted job that is recovering keeps its stack and releases it at its chained ETA: a queued job waits for
    it, not for a later one."""
    now = NOW
    views = [{"id": "a", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0},
             {"id": "b", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0},
             {"id": "c", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 5.0}]
    jss = {"a": {"phase": "running", "run_started": iso(now - 3600)}, "b": _job(), "c": {"phase": "queued"}}
    cs.add_recovery(views[1], jss["b"], cs.recovery_view(jss["b"], _rec(), now), now)
    etas, vs = cs.campaign_etas(views, jss, now, stacks={k: {"pool": "p", "teardown": True} for k in "abc"})
    assert vs[2]["slot_after"] == "b" and etas["b"][0] < etas["a"][0]


def test_unit_parts_takes_suffixed_and_plain_test_ids():
    from obench.mc.publish import unit_parts
    assert unit_parts("runs/s/conductor/c/r2-TC-CON-03S-os/a1/result.json") == ("r2", "TC-CON-03S", "os", "a1")
    assert unit_parts("runs/s/conductor/c/r1-SAT-PROBE-ch/a2/result.json") == ("r1", "SAT-PROBE", "ch", "a2")
    assert unit_parts("runs/s/conductor/c/r1-TC-SER-01-os/a1/manifest.json") is None


def test_truth_check_needs_two_sightings_and_flags_a_stale_publisher(tmp_path, monkeypatch):
    reg = tmp_path / "reg.json"
    home = tmp_path / "h"
    (home / "state").mkdir(parents=True)
    (home / "www").mkdir()
    (home / "state" / "campaign-state.json").write_text("{}")
    (home / "www" / "campaign-status.json").write_text("{}")
    reg.write_text(json.dumps({"campaigns": [{"id": "c1", "home": str(home)}], "leases": []}))
    monkeypatch.setattr(truthcheck, "read_registry", lambda b: json.load(open(reg)))
    shown = {"publisher": {"generated": iso(time.time())}}
    monkeypatch.setattr(truthcheck, "fetch", lambda *a: shown)
    diffs = [["t1: phase shown running, engine halted (12 s)"]]
    monkeypatch.setattr(truthcheck, "compare", lambda *a, **k: list(diffs[0]))
    out = tmp_path / "out"
    r = truthcheck.check(str(reg), "https://x/", "s", "r", str(out), pw="p")["c1"]
    assert r["ok"] and r["pending"]                                      # first sighting
    diffs[0] = ["t1: phase shown running, engine halted (74 s)"]            # same mismatch, other numbers
    r = truthcheck.check(str(reg), "https://x/", "s", "r", str(out), pw="p")["c1"]
    assert not r["ok"] and r["problems"] == diffs[0]
    diffs[0] = []
    assert truthcheck.check(str(reg), "https://x/", "s", "r", str(out), pw="p")["c1"]["ok"]
    shown["publisher"]["generated"] = iso(time.time() - 600)
    r = truthcheck.check(str(reg), "https://x/", "s", "r", str(out), pw="p")["c1"]
    assert not r["ok"] and r["problems"][0].startswith("PUBLISHER STALE")


def test_schedule_uses_the_reruns_start_and_never_fails(tmp_path):
    rows, end = cs.round_schedule([{"key": "r1-TC-AA-01", "test": "TC-AA-01", "role": "main",
                                    "units": ["r1-TC-AA-01-os"]},
                                   {"key": "r1-TC-BB-01", "test": "TC-BB-01", "role": "main",
                                    "units": ["r1-TC-BB-01-os"]}],
                                  NOW - 3600, NOW + 3600, NOW + 7200,
                                  {"r1-TC-AA-01-os": {"started_at": iso(NOW - 600), "ended_at": None,
                                                      "status": "running"}},
                                  {}, NOW)
    by = {r["unit"]: r for r in rows}
    assert by["r1-TC-AA-01-os"]["start_kind"] in ("actual", "derived") and by["r1-TC-AA-01-os"]["start"] == NOW - 600
    assert by["r1-TC-BB-01-os"]["start"] >= by["r1-TC-AA-01-os"]["end"]
    assert SimpleNamespace is not None


def test_overlay_files_that_are_missing_or_corrupt_change_nothing(tmp_path):
    p = _pub(tmp_path)
    assert p.rederived("c1-run", "r1-TC-AA-01-os") is None                  # no H-30 overlay
    (tmp_path / "overlays" / "h30").mkdir(parents=True)
    (tmp_path / "overlays" / "h30" / "c1.json").write_text("{not json")
    assert p.rederived("c1-run", "r1-TC-AA-01-os") is None
    (tmp_path / "overlays" / "recovery").mkdir(parents=True)
    (tmp_path / "overlays" / "recovery" / "c1.json").write_text("")
    assert p.recovery() == {}


def test_engine_status_and_dashboard_give_a_rerunning_job_the_same_eta(tmp_path, monkeypatch):
    """The engine applies its own rerun record (js["rerun"]) through the same job_views() as the publisher."""
    from obench.campaign.spec import Job
    monkeypatch.setattr(time, "time", lambda: NOW)
    own = {"units": [{"unit": "r1-TC-AA-01-os", "attempt": "a3", "state": "running", "started_at": iso(NOW - 60)}]}
    jss = {"t1": _job("rerunning", rerun=own, run_started=iso(NOW - 9 * 3600)), "t2": {"phase": "queued"}}
    spec = {"name": "c1", "jobs": [{"id": "t1", "kind": "round", "stack": "A", "estimate_h": 10},
                                   {"id": "t2", "kind": "round", "stack": "B", "estimate_h": 4}]}
    bind = {"home": str(tmp_path), "stacks": {"A": {"run_id": "ra", "account": "p"},
                                              "B": {"run_id": "rb", "account": "p"}}}
    (tmp_path / "www").mkdir()
    st = {"campaign": "c1", "jobs": jss, "stacks": {}, "events": []}
    eng = SimpleNamespace(state=st, bind=bind, home=tmp_path, spec=SimpleNamespace(
        doc=spec, jobs=[Job(id=j["id"], kind=j["kind"], stack=j["stack"], estimate_h=j["estimate_h"])
                        for j in spec["jobs"]]))
    out = cs.build(eng)
    e = {j["id"]: j for j in out["jobs"]}
    assert e["t1"]["eta_basis"].startswith("recovering: reruns end")
    # the queued job waits for the stack the rerunning job holds
    assert "a free stack when t1 ends" in e["t2"]["eta_basis"]
    jobs = [{"id": "t1", "kind": "round"}, {"id": "t2", "kind": "round"}]
    p = SimpleNamespace(bind=bind, measured=lambda v, js, s: None)
    Publisher.etas(p, spec, st, jobs)
    d = {j["id"]: j for j in jobs}
    for jid in ("t1", "t2"):
        assert d[jid]["eta_basis"] == e[jid]["eta_basis"]
        assert d[jid]["eta_utc"][:16] == e[jid]["eta_utc"][:16]


def test_a_tune_job_in_preflight_holds_its_stack():
    views = [{"id": "tu", "kind": "tune", "estimate_h": 6.0, "deps": [], "post_plan_h": 0.0},
             {"id": "q", "kind": "round", "estimate_h": 10.0, "deps": [], "post_plan_h": 0.0}]
    jss = {"tu": {"phase": "preflight", "prep": {"started": iso(NOW - 600)}}, "q": {"phase": "queued"}}
    etas, vs = cs.campaign_etas(views, jss, NOW, stacks={k: {"pool": "p", "teardown": True} for k in ("tu", "q")})
    assert vs[1].get("slot_after") == "tu"

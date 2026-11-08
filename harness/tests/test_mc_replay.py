# SPDX-License-Identifier: Apache-2.0
"""Replay tests for the dashboard status: real event sequences of earlier runs and the situations that made the
dashboard show something other than what was happening. Each test asserts the published JSON (the publisher and the
shared obench.campaign.status.unit_states rule)."""
import json
from pathlib import Path
import time

import yaml

from obench.campaign import status as S
from obench.mc import publish as P

NOW = time.time()


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


# the rehearsal hl1107a, from its archived events.jsonl: the load ended invalid on both systems, the conductor
# halted, TC-STO-01 then ran to completion (an expected stop), its step record stayed "running", the job halted
REHEARSAL_EVENTS = [
    {"kind": "unit_start", "unit": "r1-TC-SCL-01-os", "ts": "2026-11-07T09:39:47Z"},
    {"kind": "unit_end", "unit": "r1-TC-SCL-01-os", "status": "done", "gates_failed": [], "ts": "2026-11-07T09:54:46Z"},
    {"kind": "step_start", "step": "r1-TC-ING-01", "ts": "2026-11-07T09:54:54Z"},
    {"kind": "unit_start", "unit": "r1-TC-ING-01-os", "ts": "2026-11-07T09:54:54Z"},
    {"kind": "unit_start", "unit": "r1-TC-ING-01-ch", "ts": "2026-11-07T09:54:54Z"},
    {"kind": "unit_end", "unit": "r1-TC-ING-01-ch", "status": "invalid", "gates_failed": ["G-04"],
     "ts": "2026-11-07T10:15:14Z"},
    {"kind": "unit_end", "unit": "r1-TC-ING-01-os", "status": "invalid", "gates_failed": ["G-03"],
     "ts": "2026-11-07T21:36:44Z"},
    {"kind": "halt", "reason": "row identity (G-03) failed after the load", "ts": "2026-11-07T21:36:45Z"},
    {"kind": "step_start", "step": "r1-TC-STO-01", "ts": "2026-11-07T21:37:03Z"},
    {"kind": "unit_start", "unit": "r1-TC-STO-01-os", "ts": "2026-11-07T21:37:03Z"},
    {"kind": "unit_start", "unit": "r1-TC-STO-01-ch", "ts": "2026-11-07T21:37:03Z"},
    {"kind": "unit_end", "unit": "r1-TC-STO-01-ch", "status": "done", "gates_failed": [], "ts": "2026-11-07T21:37:26Z"},
    {"kind": "unit_end", "unit": "r1-TC-STO-01-os", "status": "done", "gates_failed": [], "ts": "2026-11-07T21:38:32Z"},
]
REHEARSAL_UNITS = ["r1-TC-SCL-01-os", "r1-TC-SCL-01-ch", "r1-TC-ING-01-os", "r1-TC-ING-01-ch", "r1-TC-STO-01-os",
                   "r1-TC-STO-01-ch", "r1-TC-CAL-01-os", "r1-TC-CAL-01-ch", "r1-TC-VAL-01-both"]


def test_halted_rehearsal_sto_done_rest_stopped():
    job = {"phase": "halted", "note": "conductor halted: 2 failed units at r1-TC-STO-01", "since": "2026-11-07T21:40:00Z",
           "observed_at": iso(NOW)}
    cond = S.conductor_view(job, NOW)
    u = S.unit_states(REHEARSAL_UNITS, REHEARSAL_EVENTS, cond, NOW)
    assert u["r1-TC-STO-01-os"]["status"] == u["r1-TC-STO-01-ch"]["status"] == "done"
    assert u["r1-TC-ING-01-os"]["status"] == "invalid" and u["r1-TC-ING-01-os"]["gates_failed"] == ["G-03"]
    assert u["r1-TC-SCL-01-os"]["status"] == "done"
    for k in ("r1-TC-SCL-01-ch", "r1-TC-CAL-01-os", "r1-TC-CAL-01-ch", "r1-TC-VAL-01-both"):
        assert u[k]["status"] == "stopped" and "halted" in u[k]["reason"]
    assert not any(x["status"] in ("running", "pending") for x in u.values())


def test_running_needs_a_live_fresh_conductor():
    ev = [{"kind": "unit_start", "unit": "r1-TC-ING-01-os", "ts": iso(NOW - 600)}]
    live = S.conductor_view({"phase": "running", "observed_at": iso(NOW - 30)}, NOW)
    assert S.unit_states(["r1-TC-ING-01-os"], ev, live, NOW)["r1-TC-ING-01-os"]["status"] == "running"
    # stale status file: the engine has not observed the stack for 10 min
    stale = S.conductor_view({"phase": "running", "observed_at": iso(NOW - 600)}, NOW)
    u = S.unit_states(["r1-TC-ING-01-os", "r1-TC-STO-01-os"], ev, stale, NOW)
    assert u["r1-TC-ING-01-os"]["status"] == "unknown" and u["r1-TC-ING-01-os"]["since"] == iso(NOW - 600)
    assert u["r1-TC-STO-01-os"]["status"] == "pending"
    # unreachable host: the engine's own conductor field says not alive
    dead = S.conductor_view({"phase": "running", "conductor": {"alive": False, "heartbeat_at": iso(NOW - 400)}}, NOW)
    assert S.unit_states(["r1-TC-ING-01-os"], ev, dead, NOW)["r1-TC-ING-01-os"]["status"] == "unknown"
    # a progress heartbeat from the conductor is the stronger source
    hb = S.conductor_view({"phase": "running", "conductor": {"alive": True, "heartbeat_at": iso(NOW - 15)}}, NOW)
    assert hb["basis"] == "conductor heartbeat"
    assert S.unit_states(["r1-TC-ING-01-os"], ev, hb, NOW)["r1-TC-ING-01-os"]["status"] == "running"


def test_restarted_attempt_starts_over_and_held_job_is_not_running():
    ev = [{"kind": "unit_start", "unit": "u", "ts": "2026-11-07T10:00:00Z"},
          {"kind": "unit_end", "unit": "u", "status": "invalid", "ts": "2026-11-07T10:05:00Z"},
          {"kind": "unit_start", "unit": "u", "ts": "2026-11-07T11:00:00Z"}]
    live = S.conductor_view({"phase": "running", "observed_at": iso(NOW)}, NOW)
    assert S.unit_states(["u"], ev, live, NOW)["u"]["status"] == "running"
    held = S.conductor_view({"phase": "held", "note": "M work held: XS/S quick-mode phase", "observed_at": iso(NOW)},
                            NOW)
    u = S.unit_states(["u", "v"], ev, held, NOW)
    assert u["u"]["status"] == "stopped" and u["v"]["status"] == "stopped"
    assert u["v"]["reason"] == "M work held: XS/S quick-mode phase"


def campaign_home(tmp_path, cid, jobs, status_jobs, checked):
    h = tmp_path / cid
    (h / "state").mkdir(parents=True)
    (h / "www").mkdir()
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": cid, "jobs": jobs, "events": [], "frozen": {}, "stacks": {}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": checked, "jobs": status_jobs, "stacks": [], "alerts": []}))
    return h


def test_two_campaigns_registry_leases_held_partitions(tmp_path):
    root = campaign_home(tmp_path, "headline-v1",
                         {"t0-r1": {"kind": "round", "phase": "held", "note": "M work held: XS/S quick-mode phase",
                                    "run": "hv1c", "history": []}},
                         [{"id": "t0-r1", "phase": "held", "note": "M work held: XS/S quick-mode phase"}], iso(NOW - 20))
    q = campaign_home(tmp_path, "quick-v1",
                      {"quick-xs": {"kind": "round", "phase": "running", "history": [],
                                    "partitions": [{"tier": "XS", "stack": "A", "run": "hl1107a",
                                                    "conductor_run": "hl1107a-q1-xs-p1", "state": "running"},
                                                   {"tier": "S", "stack": "C", "run": "hv1c",
                                                    "conductor_run": "hv1c-q1-s-p1", "state": "running"}]}},
                      [{"id": "quick-xs", "phase": "running", "observed_at": iso(NOW - 10)}], iso(NOW - 10))
    (root / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": "headline-v1", "home": str(root), "active": True, "last_poll_at": iso(NOW - 20)},
        {"id": "quick-v1", "home": str(q), "active": True, "last_poll_at": iso(NOW - 10)}],
        "leases": [{"stack": "hv1c", "leased_to": "quick-v1", "since": iso(NOW - 900)}]}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(root), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    for p in list(mp.pubs.values()):
        p.host_names = lambda *a: []
    r = mp.cycle()
    assert set(r["campaigns"]) == {"headline-v1", "quick-v1"}
    idx = json.loads((tmp_path / "out" / "campaigns.json").read_text())
    assert idx["default"] == "quick-v1" and idx["leases"][0]["leased_to"] == "quick-v1"
    hc = json.loads((tmp_path / "out" / "headline-v1" / "campaign.json").read_text())
    j = hc["jobs"][0]
    assert j["phase"] == "held" and j["hold_reason"] == "M work held: XS/S quick-mode phase"
    qc = json.loads((tmp_path / "out" / "quick-v1" / "campaign.json").read_text())
    parts = qc["jobs"][0]["parts"]
    assert [p["label"] for p in parts] == ["XS@A", "S@C"] and parts[1]["stack_run"] == "hv1c"


def test_engine_restart_mid_poll_and_missing_files(tmp_path):
    h = campaign_home(tmp_path, "c1", {}, [], iso(NOW))
    (h / "www" / "campaign-status.json").write_text('{"campaign": "c1", "jobs": [')    # half-written
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    r = mp.cycle()
    assert "c1" in r["campaigns"] and not r["campaigns"]["c1"].get("errors")
    d = json.loads((tmp_path / "out" / "c1" / "campaign.json").read_text())
    assert d["jobs"] == [] or isinstance(d["jobs"], list)


def test_engine_unit_records_complete_a_stale_archive():
    """The archive of the halted rehearsal ends before TC-STO-01 ran; the engine's per-unit records (contract 3.3)
    carry its unit_end, and the same rule then shows it done and the rest stopped."""
    archived = [e for e in REHEARSAL_EVENTS if e["ts"] <= "2026-11-07T21:36:45Z"]
    engine_units = {"r1-TC-STO-01-os": {"status": "done", "started_at": "2026-11-07T21:37:03Z",
                                        "ended_at": "2026-11-07T21:38:32Z"},
                    "r1-TC-STO-01-ch": {"status": "done", "started_at": "2026-11-07T21:37:03Z",
                                        "ended_at": "2026-11-07T21:37:26Z"}}
    evs = list(archived)
    for u, x in engine_units.items():
        evs += [{"kind": "unit_start", "unit": u, "ts": x["started_at"]},
                {"kind": "unit_end", "unit": u, "status": x["status"], "ts": x["ended_at"]}]
    cond = S.conductor_view({"phase": "halted", "note": "conductor halted", "observed_at": iso(NOW)}, NOW)
    u = S.unit_states(REHEARSAL_UNITS, evs, cond, NOW)
    assert u["r1-TC-STO-01-os"]["status"] == "done" and u["r1-TC-CAL-01-os"]["status"] == "stopped"
    only_archive = S.unit_states(REHEARSAL_UNITS, archived, cond, NOW)
    assert only_archive["r1-TC-STO-01-os"]["status"] == "stopped"     # never shown as running or pending


def test_truth_check_compares_shown_with_engine(tmp_path, monkeypatch):
    from obench.mc import truthcheck as T
    h = campaign_home(tmp_path, "c1", {"j1": {"kind": "round", "phase": "running",
                                              "conductor": {"current": "r1-TC-SER-01", "units_done": 9}}},
                      [{"id": "j1", "phase": "running", "current": "r1-TC-SER-01"}], iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}, "stacks": {}}))
    shown = {"publisher": {"generated": iso(NOW - 300)},
             "jobs": [{"id": "j1", "phase": "running", "current": "r1-TC-SER-01", "units_done": 9}]}
    monkeypatch.setattr(T, "fetch", lambda url, u, p: shown)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["c1"]["ok"] is True and r["c1"]["problems"] == []
    shown["jobs"][0].update(current="r1-TC-ING-01", units_done=8)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["c1"]["ok"] is False and len(r["c1"]["problems"]) == 2
    assert "truth_mismatch" in (tmp_path / "truth" / "alerts.jsonl").read_text()

    def down(*a):
        raise OSError("unreachable")
    monkeypatch.setattr(T, "fetch", down)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["c1"]["ok"] is False


def quick_home(tmp_path, strip_parts=False, strip_status_parts=True):
    """The real quick-v1 engine state and status (a live run of 4 partitions, two kept, account ids zeroed)."""
    fx = json.loads((Path(__file__).parent / "fixtures" / "quick-v1-state.json").read_text())
    st, status = fx["state"], fx["status"]
    if strip_status_parts:
        for j in status["jobs"]:
            j.pop("parts", None)
            j["units"] = j["units_status"] = j["progress"] = None
    if strip_parts:
        st["jobs"]["quick"].pop("parts", None)
    h = tmp_path / "quick-v1"
    (h / "state").mkdir(parents=True)
    (h / "www").mkdir()
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b, h, fx


def quick_publish(tmp_path, b):
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    mp.cycle()
    p = mp.pubs["quick-v1"]
    p.host_names = lambda *a: []
    p.poll_domain = lambda *a: None
    p.poll_results = lambda *a: None
    mp.cycle()
    return json.loads((tmp_path / "out" / "quick-v1" / "campaign.json").read_text())


def test_quick_parts_from_engine_state_while_status_fields_are_pending(tmp_path):
    b, h, fx = quick_home(tmp_path)
    d = quick_publish(tmp_path, b)
    j = d["jobs"][0]
    eparts = fx["state"]["jobs"]["quick"]["parts"]
    assert j["parts_source"] == "engine state (engine fields pending)"
    assert {p["conductor_run"] for p in j["parts"]} == set(eparts)
    for p in j["parts"]:
        e = eparts[p["conductor_run"]]
        assert p["units_total"] == len(e["units"]) and p["label"] == "%s@%s" % (e["tier"], e["stack"])
        assert p["progress"] == e["progress"]
    assert j["units"] == sum(p["units_total"] for p in j["parts"]) and d["no_unit_data"] == []


def test_quick_running_units_follow_the_part_conductor(tmp_path):
    b, h, fx = quick_home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    parts = st["jobs"]["quick"]["parts"]
    k = sorted(parts)[0]
    parts[k]["conductor"] = {"alive": True, "heartbeat_at": iso(NOW - 10)}
    parts[k]["state"], parts[k]["ended"] = "running", None
    parts[k]["units"][-1].update(status="running", started=iso(NOW - 30), ended=None)
    k2 = sorted(parts)[1]
    parts[k2]["conductor"] = {"alive": True, "heartbeat_at": iso(NOW - 900)}        # stale heartbeat
    parts[k2]["state"], parts[k2]["ended"] = "running", None
    parts[k2]["units"][-1].update(status="running", started=iso(NOW - 950), ended=None)
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    d = quick_publish(tmp_path, b)
    ps = {p["conductor_run"]: p for p in d["jobs"][0]["parts"]}
    u1 = parts[k]["units"][-1]["unit"]
    assert ps[k]["unit_status"][u1]["status"] == "running" and u1 in ps[k]["running"]
    u2 = parts[k2]["units"][-1]["unit"]
    assert ps[k2]["unit_status"][u2]["status"] == "unknown"


def test_no_unit_data_is_a_visible_warning_and_a_truth_mismatch(tmp_path, monkeypatch):
    from obench.mc import truthcheck as T
    b, h, fx = quick_home(tmp_path, strip_parts=True)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    st["jobs"]["quick"]["phase"] = "running"
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = json.loads((h / "www" / "campaign-status.json").read_text())
    status["jobs"][0]["phase"] = "running"
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    d = quick_publish(tmp_path, b)
    assert d["no_unit_data"] == ["quick"]
    monkeypatch.setattr(T, "fetch", lambda url, u, p: d)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["quick-v1"]["ok"] is False and "NO UNIT DATA for quick" in r["quick-v1"]["problems"][0]


def test_truth_check_compares_part_units_with_the_engine(tmp_path, monkeypatch):
    from obench.mc import truthcheck as T
    b, h, fx = quick_home(tmp_path)
    d = quick_publish(tmp_path, b)
    monkeypatch.setattr(T, "fetch", lambda url, u, p: d)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x" * 40)
    assert r["quick-v1"]["ok"] is True, r
    d["jobs"][0]["parts"][0]["units_done"] = -1
    d["publisher"]["generated"] = iso(NOW - 600)          # past the publisher-lag grace
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth2"), pw="x" * 40)
    assert r["quick-v1"]["ok"] is False


def test_engine_status_parts_win_and_previous_runs_newest_first(tmp_path):
    b, h, fx = quick_home(tmp_path, strip_status_parts=False)
    d = quick_publish(tmp_path, b)
    j = d["jobs"][0]
    if fx["status"]["jobs"][0].get("parts"):
        assert j["parts_source"] == "engine status"
    ends = [r["ended"] for r in j["previous_runs"] or []]
    assert ends == sorted(ends, reverse=True)

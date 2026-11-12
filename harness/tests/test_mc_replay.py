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
                                    "parts": {"hl1107a-q1-xs-p1": {"tier": "XS", "stack": "A", "run": "hl1107a",
                                                                   "conductor_run": "hl1107a-q1-xs-p1", "state": "running"},
                                              "hv1c-q1-s-p1": {"tier": "S", "stack": "C", "run": "hv1c",
                                                               "conductor_run": "hv1c-q1-s-p1", "state": "running"}}}},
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
    assert all(p.campaign_ids == ("headline-v1", "quick-v1") for p in mp.pubs.values())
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
    assert r["c1"]["ok"] is True and len(r["c1"]["pending"]) == 2          # first sighting: checked again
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
    global NOW
    NOW = time.time()      # the publisher reads the live clock: a module-level NOW ages with the suite's run time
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
    assert r["quick-v1"]["ok"] is True and "NO UNIT DATA for quick" in r["quick-v1"]["pending"][0]   # first sighting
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
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth2"), pw="x" * 40)   # seen twice
    assert r["quick-v1"]["ok"] is False


def test_engine_status_parts_win_and_previous_runs_newest_first(tmp_path):
    b, h, fx = quick_home(tmp_path, strip_status_parts=False)
    d = quick_publish(tmp_path, b)
    j = d["jobs"][0]
    if fx["status"]["jobs"][0].get("parts"):
        assert j["parts_source"] == "engine status"
    ends = [r["ended"] for r in j["previous_runs"] or []]
    assert ends == sorted(ends, reverse=True)


class FakeS3R:
    def __init__(self, objs):
        self.objs, self.puts = objs, {}

    def list_objects_v2(self, Bucket, Prefix, **kw):
        return {"Contents": [{"Key": k, "Size": len(v)} for (b, k), v in self.objs.items()
                             if b == Bucket and k.startswith(Prefix)]}

    def get_object(self, Bucket, Key):
        return {"Body": type("B", (), {"read": lambda s, *a: self.objs[(Bucket, Key)]})()}


def test_full_reports_copied_redacted_indexed_newest_first(tmp_path):
    b, h, fx = quick_home(tmp_path, strip_status_parts=True)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    job = st["jobs"]["quick"]
    job["phase"], job["run_started"] = "done", "2026-11-08T03:17:36Z"
    for p in job["parts"].values():
        p["state"] = "ended"
        p["report_s3"] = "s3://obench-data-000000000000/runs/%s/conductor/%s/report/index.html" % (
            p.get("stack_run") or "x", p["conductor_run"])
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    objs = {}
    for p in list(job["parts"].values()) + [q for r in job["previous_runs"] for q in r["parts"].values()]:
        bk, _, k = p["report_s3"][5:].partition("/")
        pre = k.rsplit("/", 1)[0] + "/"
        objs[(bk, pre + "index.html")] = ("<html>s3://obench-data-123456789012/x arn:aws:s3:::b "
                                          "tree hash %s</html>" % ("a" * 64)).encode()
        objs[(bk, pre + "report.json")] = b"{}"
        objs[(bk, pre + "evil.js")] = b"alert(1)"
    fake = FakeS3R(objs)
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    stt, status = pub.engine_files()
    camp = {}
    errs = pub.publish_full_reports(camp, stt, status)
    assert not errs, errs
    runs = camp["report_runs"]
    assert [r["started"] for r in runs] == sorted([r["started"] for r in runs], reverse=True)
    assert len(runs) <= P.Publisher.REPORT_KEEP and runs[0]["run"] == "run-20261108T031736"
    t = next(iter(runs[0]["tiers"].values()))
    idx = (tmp_path / "out" / t["index"]).read_text()
    assert "<a href=" in idx and not t["merged"]
    g = t["groups"][0]
    body = (tmp_path / "out" / g["path"]).read_text()
    assert "123456789012" not in body and "arn:" not in body and "a" * 64 in body
    assert not list((tmp_path / "out").rglob("evil.js"))


def test_full_reports_kept_from_own_copy_when_source_is_unreadable(tmp_path):
    """A report published before stays published after a restart when its source bucket can no longer be read."""
    b, h, fx = quick_home(tmp_path, strip_status_parts=True)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    job = st["jobs"]["quick"]
    job["phase"], job["run_started"], job["previous_runs"] = "done", "2026-11-08T03:17:36Z", []
    for p in job["parts"].values():
        p["state"] = "ended"
        p["report_s3"] = "s3://obench-data-000000000000/runs/x/conductor/%s/report/index.html" % p["conductor_run"]
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    objs = {}
    for p in job["parts"].values():
        k = p["report_s3"][5:].partition("/")[2].rsplit("/", 1)[0] + "/"
        objs[("obench-data-000000000000", k + "index.html")] = b"<html>group report</html>"
        objs[("obench-data-000000000000", k + "report.json")] = b"{}"
    fake = FakeS3R(objs)
    first = P.Publisher(str(b), None, str(tmp_path / "out"))
    first.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    stt, status = first.engine_files()
    camp = {}
    assert not first.publish_full_reports(camp, stt, status)
    published = {r["run"] for r in camp["report_runs"]}
    groups = sum(len(t["groups"]) for t in camp["report_runs"][0]["tiers"].values())

    def gone(acct):
        raise PermissionError("AccessDenied: role can no longer be assumed")

    again = P.Publisher(str(b), None, str(tmp_path / "out"))      # a restart: no memory of what was published
    again.session = gone
    camp2 = {}
    errs = again.publish_full_reports(camp2, stt, status)
    assert not [e for e in errs if any(r in e for r in published)], errs   # only never-published runs may fail
    assert camp2["report_runs"][0]["run"] == camp["report_runs"][0]["run"]
    assert sum(len(t["groups"]) for t in camp2["report_runs"][0]["tiers"].values()) == groups
    assert (camp2.get("report_status") or {}).get("state") != "failed"

    (tmp_path / "out2").mkdir()
    fresh = P.Publisher(str(b), None, str(tmp_path / "out2"))     # nothing published before: still an error
    fresh.session = gone
    errs = fresh.publish_full_reports({}, stt, status)
    assert errs and all("PermissionError" in e for e in errs)


def report_state(tmp_path, ended_n, ago_s, archived=True, published=True, engine=None):
    b, h, fx = quick_home(tmp_path)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    job = st["jobs"]["quick"]
    job["run_started"] = "2026-11-08T03:17:36Z"
    if engine is not None:
        job["report"] = engine
    for i, p in enumerate(sorted(job["parts"])):
        part = job["parts"][p]
        if i < ended_n:
            part["state"], part["ended"] = "ended", iso(NOW - ago_s)
            part["report_s3"] = "s3://b/runs/x/conductor/%s/report/index.html" % part["conductor_run"]
        else:
            part["state"], part["ended"] = "running", None
        if not archived:
            part.pop("report_s3", None)
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    listing = []
    if published:
        tiers = {}
        for p in job["parts"].values():
            t = tiers.setdefault(p["tier"], {"index": "reports/run-20261108T031736/%s/index.html" % p["tier"],
                                             "groups": [], "merged": False})
            t["groups"].append({"id": p["id"]})
        listing = [{"run": "run-20261108T031736", "started": job["run_started"], "tiers": tiers}]
    return pub.report_status(st, {"jobs": []}, listing)


def test_report_waiting_for_groups(tmp_path):
    r = report_state(tmp_path, 1, 10)
    assert r["state"] == "waiting for groups" and r["groups_done"] == 1 and r["groups"] == 2


def test_report_building_derived_and_from_engine(tmp_path):
    assert report_state(tmp_path, 2, 30, archived=False, published=False)["state"] == "building"
    r = report_state(tmp_path / "e", 2, 30, published=False, engine={"state": "building", "step": "rendering"})
    assert r["state"] == "building" and r["step"] == "rendering" and r["source"] == "engine"


def test_report_publishing_then_ready(tmp_path):
    assert report_state(tmp_path, 2, 30, published=False)["state"] == "publishing"
    r = report_state(tmp_path / "r", 2, 30)
    assert r["state"] == "ready" and set(r["tiers"]) >= {"XS"} or set(r["tiers"]) >= {"S"}


def test_report_failed_on_engine_error_or_budget(tmp_path):
    r = report_state(tmp_path, 2, 30, published=False, engine={"state": "failed", "error": "render crashed"})
    assert r["state"] == "failed" and r["error"] == "render crashed"
    r = report_state(tmp_path / "b", 2, P.Publisher.REPORT_BUDGET_S + 60, published=False)
    assert r["state"] == "failed" and "budget" in r["error"]


def test_report_budget_is_the_engines_own(tmp_path):
    # the engine's report step carries its budget (params.report_budget_s): the publisher waits that long
    r = report_state(tmp_path, 2, P.Publisher.REPORT_BUDGET_S + 60, published=False,
                     engine={"state": "building", "step": "rendering", "budget_s": 3600})
    assert r["state"] == "building" and r["source"] == "engine"
    r = report_state(tmp_path / "b", 2, 3700, published=False, engine={"state": "building", "budget_s": 3600})
    assert r["state"] == "failed" and "budget 3600 s" in r["error"]


def test_truth_check_reads_a_ready_report_through_the_gate(tmp_path):
    from obench.mc import truthcheck as T
    shown = {"campaign": "quick-v1", "jobs": [], "report_status": {
        "state": "ready", "run": "run-20261108T031736",
        "tiers": {"S": {"index": "reports/run-20261108T031736/S/index.html"}}}}
    pages = {"reports/quick-v1/run-20261108T031736/S/index.html": '<a href="s-g0/index.html">s-g0</a>',
             "reports/quick-v1/run-20261108T031736/S/s-g0/index.html": "<p>QUICK MODE: functional check</p>"}
    assert T.compare(shown, {}, {}, lambda p: pages.get(p, "")) == []
    pages["reports/quick-v1/run-20261108T031736/S/s-g0/index.html"] = "<p>no stamp</p>"
    assert "no QUICK MODE stamp" in T.compare(shown, {}, {}, lambda p: pages.get(p, ""))[0]
    assert "does not load" in T.compare(shown, {}, {}, lambda p: "")[0]
    shown["report_status"] = {"state": "failed", "run": "r", "error": "x"}
    assert T.compare(shown, {}, {}, lambda p: "")[0].startswith("report failed")


def test_merged_report_of_a_run_is_the_tier_index(tmp_path):
    b, h, fx = quick_home(tmp_path, strip_status_parts=True)
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    job = st["jobs"]["quick"]
    job["phase"], job["run_started"], job["ended"] = "done", "2026-11-08T03:17:36Z", "2026-11-08T03:35:36Z"
    for p in job["parts"].values():
        p["state"] = "ended"
        p["report_s3"] = "s3://obench-data-000000000000/runs/x/conductor/%s/report/index.html" % p["conductor_run"]
    job["previous_runs"] = [dict(r, run=i + 1) for i, r in enumerate(job["previous_runs"])]
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    status = json.loads((h / "www" / "campaign-status.json").read_text())
    for j in status["jobs"]:
        j.pop("previous_runs", None)
        j.pop("report", None)
    (h / "www" / "campaign-status.json").write_text(json.dumps(status))
    n = len(job["previous_runs"]) + 1
    tier = next(iter(job["parts"].values()))["tier"]
    md = h / "www" / "runs" / ("run-%d" % n) / ("quick-%s" % tier)
    md.mkdir(parents=True)
    (md / "index.html").write_text("<h1>merged</h1><p>QUICK MODE: functional check</p> s3://obench-data-123456789012/x")
    (md / "report.json").write_text("{}")
    objs = {}
    for p in list(job["parts"].values()) + [q for r in job["previous_runs"] for q in r["parts"].values()]:
        bk, _, k = p["report_s3"][5:].partition("/")
        objs[(bk, k.rsplit("/", 1)[0] + "/index.html")] = b"<p>group</p>"
    fake = FakeS3R(objs)
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    pub.session = lambda acct: type("S", (), {"client": lambda s, name: fake})()
    stt, status = pub.engine_files()
    camp = {}
    assert not pub.publish_full_reports(camp, stt, status)
    r0 = camp["report_runs"][0]
    assert r0["n"] == n and r0["tiers"][tier]["merged"] is True
    body = (tmp_path / "out" / r0["tiers"][tier]["index"]).read_text()
    assert "merged" in body and "123456789012" not in body
    assert (tmp_path / "out" / r0["tiers"][tier]["index"].replace("index.html", "report.json")).exists()


def test_registry_poll_time_does_not_rebuild_the_publisher(tmp_path):
    h = campaign_home(tmp_path, "c1", {}, [], iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    reg = {"campaigns": [{"id": "c1", "home": str(h), "active": True, "last_poll_at": iso(NOW - 30)}], "leases": []}
    (h / "campaigns.json").write_text(json.dumps(reg))
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    mp.cycle()
    first = mp.pubs["c1"]
    reg["campaigns"][0]["last_poll_at"] = iso(NOW)
    (h / "campaigns.json").write_text(json.dumps(reg))
    mp.cycle()
    assert mp.pubs["c1"] is first and first.entry["last_poll_at"] == iso(NOW)
    assert P.run_number("run-8") == 8 and P.run_number(7) == 7 and P.run_number(None) is None


def test_truth_check_gives_a_new_group_one_publish_cycle():
    import time as _t
    import obench.mc.truthcheck as T
    now = _t.time()
    iso = lambda t: _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(t))   # noqa: E731
    shown = {"campaign": "quick-v1", "jobs": [{"id": "quick", "phase": "running", "parts": []}]}
    status = {"jobs": [{"id": "quick", "phase": "running",
                        "parts": [{"conductor_run": "q-new", "started": iso(now - 30)},
                                  {"conductor_run": "q-old", "started": iso(now - 600)}]}]}
    d = T.compare(shown, status, {}, None, now=now)
    assert d == ["quick: part q-old not shown"]


def test_no_unit_data_waits_while_a_quick_job_deploys_its_own_stacks():
    from obench.mc.publish import Publisher
    camp = {"jobs": [{"id": "quick", "kind": "quick", "phase": "running", "parts": [],
                      "stack_states": {"Q1": {"state": "deploying"}, "Q2": {"state": "preparing"}}}]}
    assert Publisher.missing_units(Publisher.__new__(Publisher), camp, {}) == []
    camp["jobs"][0]["stack_states"]["Q1"]["state"] = "idle"
    assert Publisher.missing_units(Publisher.__new__(Publisher), camp, {}) == ["quick"]


def test_truth_check_gives_a_new_run_one_publish_cycle():
    import time as _t
    import obench.mc.truthcheck as T
    now = _t.time()
    iso = lambda t: _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(t))   # noqa: E731
    shown = {"campaign": "quick-v1", "jobs": [{"id": "quick", "phase": "done", "parts": []}]}
    state = {"jobs": {"quick": {"phase": "running", "run_started": iso(now - 40)}}}
    assert T.compare(shown, {}, state, None, now=now) == []
    state["jobs"]["quick"]["run_started"] = iso(now - 900)
    assert T.compare(shown, {}, state, None, now=now) == ["quick: phase shown done, engine running"]


def test_truth_check_gives_a_404_after_a_deploy_180_s(tmp_path, monkeypatch):
    """A Mission Control deploy clears data/ and restarts the publisher; the API answers 404 until the first
    publish. A 404 is pending for 180 s from the first one, then an alert; a non-404 error is an alert at once."""
    import urllib.error
    from obench.mc import truthcheck as T
    h = campaign_home(tmp_path, "c1", {"j1": {"kind": "round", "phase": "running"}},
                      [{"id": "j1", "phase": "running"}], iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "accounts": {}, "stacks": {}}))
    clock = [1_800_000_000.0]
    monkeypatch.setattr(T.time, "time", lambda: clock[0])
    monkeypatch.setattr(T.time, "sleep", lambda s: None)
    monkeypatch.setattr(T, "iso", lambda t=None: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock[0])))

    def nf(*a):
        raise urllib.error.HTTPError("https://x/mc/api/c1/campaign", 404, "Not Found", {}, None)
    monkeypatch.setattr(T, "fetch", nf)
    out = str(tmp_path / "truth")
    for _ in range(2):                                   # first 404 and one check 120 s later: pending
        r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", out, pw="x" * 40)
        assert r["c1"]["ok"] is True and r["c1"]["pending"]
        clock[0] += 120
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", out, pw="x" * 40)   # 240 s of 404: an alert
    assert r["c1"]["ok"] is False and "404" in r["c1"]["problems"][0]
    assert "404" in (tmp_path / "truth" / "alerts.jsonl").read_text()

    def down(*a):
        raise OSError("unreachable")
    monkeypatch.setattr(T, "fetch", down)
    r = T.check(str(b), "https://x/mc/", "sid", "us-west-2", str(tmp_path / "truth2"), pw="x" * 40)
    assert r["c1"]["ok"] is False


def test_no_unit_data_waits_180_s_after_a_quick_group_starts():
    """quick-fresh (qf5): the alert came 13 s after the first group started, before its first unit was published."""
    from obench.mc.publish import Publisher, iso as piso
    camp = {"jobs": [{"id": "quick", "kind": "quick", "phase": "running",
                      "parts": [{"id": "xs-g0", "started": piso(time.time() - 13), "units_total": 0}],
                      "stack_states": {"Q1": {"state": "running"}, "Q2": {"state": "running"}}}]}
    assert Publisher.missing_units(Publisher.__new__(Publisher), camp, {}) == []
    camp["jobs"][0]["parts"][0]["started"] = piso(time.time() - 600)
    assert Publisher.missing_units(Publisher.__new__(Publisher), camp, {}) == ["quick"]


def test_truth_check_gives_a_phase_change_one_publish_cycle():
    import time as _t
    import obench.mc.truthcheck as T
    now = _t.time()
    iso = lambda t: _t.strftime("%Y-%m-%dT%H:%M:%SZ", _t.gmtime(t))   # noqa: E731
    shown = {"campaign": "quick-fresh", "jobs": [{"id": "quick", "phase": "reporting", "parts": []}]}
    state = {"jobs": {"quick": {"phase": "tearing_down", "phase_since": iso(now - 40),
                                "run_started": iso(now - 3300)}}}
    assert T.compare(shown, {}, state, None, now=now) == []
    state["jobs"]["quick"]["phase_since"] = iso(now - 600)
    assert T.compare(shown, {}, state, None, now=now) == ["quick: phase shown reporting, engine tearing_down"]


# ---------------------------------------------------------------- the headline view says what runs or fails now
def mcore_home(tmp_path):
    """headline-v1 at 2026-11-08 20:25Z, reduced: the halted rehearsal held under D-78 next to a live M-core round
    whose earlier attempt (and its 2026-11-07 dscopy failure) was superseded."""
    src = tmp_path / "src"
    (src / "campaigns").mkdir(parents=True)
    (src / "plans").mkdir()
    (src / "plans" / "m-core-q.yaml").write_text(
        "# SPDX-License-Identifier: Apache-2.0\n# M-core, suite Q (D-78): the reduced tier M round.\n"
        "schema: obench-plan/1\nextends: headline-T0.yaml\nname: m-core-q\nkeep_tests: [TC-ENV-02, TC-ING-01]\n"
        "tests:\n  - {id: TC-HOLD-01, type: hold}\n")
    (src / "campaigns" / "h.yaml").write_text(yaml.safe_dump({"name": "headline-v1", "jobs": [
        {"id": "rehearsal", "kind": "round", "plan": "plans/headline-T0.yaml", "estimate_h": 20},
        {"id": "t0-r1", "kind": "round", "plan": "plans/m-core-q.yaml", "estimate_h": 7}]}))
    held = {"reason": "M-core (D-78): only the 3 scored rounds run", "signal": "hold-rehearsal@mcore",
            "since": "2026-11-08T18:45:39Z"}
    jobs = {"rehearsal": {"kind": "round", "phase": "halted", "run": "hl1107a", "history": [], "held": held,
                          "conductor": {"state": "halted", "current": "r1-TC-STO-01", "units": 112, "units_done": 12,
                                        "halted": {"at": "2026-11-07T21:38:33Z", "reason": "2 failed units",
                                                   "step": "r1-TC-STO-01"}}},
            "t0-r1": {"kind": "round", "phase": "running", "run": "hv1c", "history": [], "attempt": 5,
                      "run_started": iso(NOW - 3600), "conductor_run": "hv1c-t0-r1-a5",
                      "conductor": {"current": "r1-TC-ING-01", "units": 25, "units_done": 8, "state": "running"},
                      "failures": [{"t": "2026-11-07T21:50:26Z", "why": "sample copy rc=1: SyntaxError: from __future__"}],
                      "aborted": [{"conductor_run": "hv1c-t0-r1", "ended": "2026-11-07T21:48:25Z", "from_phase": "halted",
                                   "conductor": {"state": "qual_failed",
                                                 "halted": {"reason": "TC-ENV-03 did not pass"}}}]}}
    sjobs = [{"id": "rehearsal", "phase": "held", "underlying_phase": "halted", "held": held},
             {"id": "t0-r1", "phase": "running", "observed_at": iso(NOW - 20), "current": "r1-TC-ING-01",
              "units": 25, "units_done": 8}]
    h = campaign_home(tmp_path, "headline-v1", jobs, sjobs, iso(NOW - 20))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "src": str(src), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b


def test_rehearsal_history_next_to_live_rounds(tmp_path):
    b = mcore_home(tmp_path)
    P.MultiPublisher(str(b), None, str(tmp_path / "out")).cycle()
    c = json.loads((tmp_path / "out" / "headline-v1" / "campaign.json").read_text())
    j = {x["id"]: x for x in c["jobs"]}
    r = j["rehearsal"]
    assert r["history_label"]["label"] == "halted" and r["history_label"]["at"] == "2026-11-07T21:38:33Z"
    assert r["hold_reason"].startswith("M-core (D-78)") and r["held_since"] == "2026-11-08T18:45:39Z"
    assert r["eta_utc"] is None and r["eta_basis"].startswith("halted")
    t = j["t0-r1"]
    assert t["history_label"] is None and t["plan_name"] == "m-core-q" and t["plan_decision"] == "D-78"
    assert t["plan_tests"] == ["TC-ENV-02", "TC-ING-01", "TC-HOLD-01"] and t["attempt"] == 5
    assert t["eta_utc"] and "run start" in t["eta_basis"]
    # the rehearsal's invalid load units are history: the header counts the current attempts only
    results = {"stacks": {"hl1107a": {"runs": {"hl1107a": {"job": "rehearsal", "unit_status": {
        "r1-TC-ING-01-os": {"status": "invalid"}, "r1-TC-ING-01-ch": {"status": "invalid"}}}}},
        "hv1c": {"runs": {"hv1c-t0-r1-a5": {"job": "t0-r1", "unit_status": {"r1-TC-ENV-02-os": {"status": "done"}}}}}}}
    assert P.Publisher.failed_current(c, results) == 0
    # a current round that halts stays current: its failure is the news
    assert P.Publisher.history_label({"phase": "halted", "conductor": {"halted": {"at": "x", "reason": "y"}}}, {}) is None


def test_held_job_has_no_eta_and_the_campaign_eta_follows_the_live_rounds():
    v = S.job_view({"id": "tune", "kind": "tune", "estimate_h": 22})
    t, basis = S.eta(v, {"phase": "pending", "held": {"since": "2026-11-08T18:45:39Z", "reason": "D-78"}}, NOW, {})
    assert t is None and basis.startswith("held since 2026-11-08T18:45:39Z (D-78)")


def test_an_empty_reason_is_never_shown(tmp_path):
    ev = [{"kind": "unit_start", "unit": "r1-TC-ING-01-os", "ts": "2026-11-07T09:54:54Z"},
          {"kind": "unit_end", "unit": "r1-TC-ING-01-os", "status": "invalid", "error": "None", "gates_failed": [],
           "ts": "2026-11-07T21:36:44Z"}]
    cond = S.conductor_view({"phase": "halted", "observed_at": iso(NOW)}, NOW)
    r = S.unit_states(["r1-TC-ING-01-os"], ev, cond, NOW)["r1-TC-ING-01-os"]["reason"]
    assert r and "None" not in r and "no error text" in r
    assert S.failure_reason("invalid", "None", ["G-03"]) == "gate G-03 (Row identity) failed"
    # the publisher fills the reason from the unit's archived result (the rehearsal's load, 2026-11-07)
    b = mcore_home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    ev[1]["gates_failed"] = ["G-03"]
    p.results = {"hl1107a": {"at": NOW, "crun": {"rehearsal": ["hl1107a"]}, "runs": {"hl1107a": {"job": "rehearsal"}},
                             "states": {"hl1107a": {"steps": [{"units": ["r1-TC-ING-01-os"]}]}},
                             "events": {"hl1107a": ev},
                             "units": {"k": {"crun": "hl1107a", "round": "r1", "test": "TC-ING-01", "side": "os",
                                             "attempt": "a1", "status": "fail",
                                             "detail": "row identity failed on logs"}}}}
    st = json.loads((tmp_path / "headline-v1" / "state" / "campaign-state.json").read_text())
    u = p.results_doc(st, {})["stacks"]["hl1107a"]["runs"]["hl1107a"]["unit_status"]["r1-TC-ING-01-os"]
    assert u["status"] == "invalid" and u["reason"] == "gate G-03 (Row identity) failed; row identity failed on logs"


def test_a_superseded_attempt_is_history_not_a_current_failure(tmp_path):
    b = mcore_home(tmp_path)
    P.MultiPublisher(str(b), None, str(tmp_path / "out")).cycle()
    c = json.loads((tmp_path / "out" / "headline-v1" / "campaign.json").read_text())
    t = {x["id"]: x for x in c["jobs"]}["t0-r1"]
    assert t["latest_failure"] is None and t["failures_current"] == 0 and t["failures_superseded"] == 1
    a = t["superseded_attempts"][0]
    assert a["label"] == "superseded" and a["ended"] == "2026-11-07T21:48:25Z" and a["why"] == "TC-ENV-03 did not pass"
    js = {"run_started": iso(NOW - 60), "attempt": 6, "failures": [{"t": iso(NOW - 30), "why": "prep failed"}]}
    lf = P.Publisher.failures_view(js)["latest_failure"]
    assert lf["attempt"] == 6 and lf["why"] == "prep failed"


def test_gate_titles_match_the_gate_catalog():
    from obench.gates import TITLES
    assert S.GATE_TITLES == TITLES


def test_no_unit_data_waits_two_results_polls_after_a_round_starts():
    pub = P.Publisher.__new__(P.Publisher)
    camp = {"jobs": [{"id": "t0-r3", "kind": "round", "phase": "running", "run_started": iso(NOW - 120)},
                     {"id": "t0-r1", "kind": "round", "phase": "running", "run_started": iso(NOW - 3600)}]}
    assert pub.missing_units(camp, {"stacks": {}}) == ["t0-r1"]


def test_the_engines_current_step_runs_before_its_first_archived_unit_start(tmp_path):
    """t0-r1 at 20:45Z: the engine's conductor is in r1-TC-ING-01 (the load), the archive has the step but no
    unit_start yet; the matrix showed the load pending."""
    NOW = time.time()          # the publisher reads the live clock: a module-level NOW ages with the suite's run time
    b = mcore_home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    p.results = {"hv1c": {"at": NOW, "crun": {"t0-r1": ["hv1c-t0-r1-a5"]}, "runs": {"hv1c-t0-r1-a5": {"job": "t0-r1"}},
                          "states": {"hv1c-t0-r1-a5": {"steps": [
                              {"key": "r1-TC-ENV-02", "units": ["r1-TC-ENV-02-ch"]},
                              {"key": "r1-TC-ING-01", "units": ["r1-TC-ING-01-os", "r1-TC-ING-01-ch"],
                               "started": iso(NOW - 600)}]}},
                          "events": {"hv1c-t0-r1-a5": [
                              {"kind": "unit_start", "unit": "r1-TC-ENV-02-ch", "ts": iso(NOW - 900)},
                              {"kind": "unit_end", "unit": "r1-TC-ENV-02-ch", "status": "done", "ts": iso(NOW - 700)}]},
                          "units": {}}}
    st = json.loads((tmp_path / "headline-v1" / "state" / "campaign-state.json").read_text())
    status = {"jobs": [{"id": "t0-r1", "phase": "running", "observed_at": iso(NOW - 20)}], "checked": iso(NOW - 20)}
    u = p.results_doc(st, status)["stacks"]["hv1c"]["runs"]["hv1c-t0-r1-a5"]["unit_status"]
    assert u["r1-TC-ING-01-os"]["status"] == u["r1-TC-ING-01-ch"]["status"] == "running"
    assert u["r1-TC-ENV-02-ch"]["status"] == "done"


def test_plan_helper_errors_are_published(tmp_path):
    h = campaign_home(tmp_path, "c1", {}, [], iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "src": str(tmp_path / "nosrc"), "stacks": {},
                                 "accounts": {"a": {"account_id": "000000000000"}}, "controller": {"account": "a"}}))
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    assert pub.planned_steps("plans/missing.yaml", 1, "main") == []
    assert pub.plan_seconds("plans/missing.yaml") == {}
    pub.cycle()
    errs = json.loads((tmp_path / "out" / "campaign.json").read_text())["publisher"]["errors"]
    assert any(e.startswith("plan plans/missing.yaml (main, round index 1): ") for e in errs)
    assert any(e.startswith("plan plans/missing.yaml (durations): ") for e in errs)


def test_a_plan_read_error_clears_once_the_plan_reads(tmp_path):
    """A plan the schedule helpers could not read is read again on the next call; once it reads, its error is no
    longer published."""
    import shutil
    root = Path(__file__).resolve().parents[2]
    src = tmp_path / "src"
    src.mkdir()
    (src / "queries").symlink_to(root / "queries")
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(campaign_home(tmp_path, "c1", {}, [], iso(NOW))), "src": str(src),
                                 "stacks": {}, "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}}))
    pub = P.Publisher(str(b), None, str(tmp_path / "out"))
    assert pub.planned_steps("plans/smoke-S.yaml", 1, "main") == [] and pub.plan_seconds("plans/smoke-S.yaml") == {}
    assert len(pub.plan_errors()) == 2
    shutil.copytree(root / "plans", src / "plans")
    assert pub.planned_steps("plans/smoke-S.yaml", 1, "main") and isinstance(pub.plan_seconds("plans/smoke-S.yaml"),
                                                                              dict)
    assert pub.plan_errors() == []


class _PagedS3:
    """list_objects_v2 pages of at most 1,000 keys (Delimiter supported) and delete_objects, over a key set."""

    def __init__(self, keys):
        self.keys, self.deletes = set(keys), []

    def get_paginator(self, op):
        s3 = self

        class Pg:
            def paginate(self, Bucket, Prefix, Delimiter=None):
                ks = sorted(k for k in s3.keys if k.startswith(Prefix))
                if Delimiter:
                    cps = sorted({Prefix + k[len(Prefix):].split(Delimiter)[0] + Delimiter for k in ks
                                  if Delimiter in k[len(Prefix):]})
                    for i in range(0, max(1, len(cps)), 2):
                        yield {"CommonPrefixes": [{"Prefix": p} for p in cps[i:i + 2]]}
                    return
                for i in range(0, max(1, len(ks)), 1000):
                    yield {"Contents": [{"Key": k} for k in ks[i:i + 1000]]}
        return Pg()

    def delete_objects(self, Bucket, Delete):
        assert len(Delete["Objects"]) <= 1000
        self.deletes.append(len(Delete["Objects"]))
        for o in Delete["Objects"]:
            self.keys.discard(o["Key"])


def test_report_retention_deletes_every_object_in_batches_and_exact_cache_keys(tmp_path):
    h = campaign_home(tmp_path, "c1", {}, [], iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "stacks": {}, "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}}))
    pub = P.Publisher(str(b), "mcb", str(tmp_path / "out"))
    old = ["data/reports/run-20260101T000000/M/g%d/f%04d.json" % (i % 3, i) for i in range(2500)]
    kept = ["data/reports/run-20260202T000000/M/index.html"]
    other = ["data/reports/run-20260303T000000/M/index.html", "data/reports/run-20260404T000000/S/index.html"]
    s3 = _PagedS3(old + kept + other)
    pub._hash.update({"rep:reports/run-20260101T000000/M/g1/": "1", "idx:reports/run-20260101T000000/M/index.html": "h",
                      "idx:reports/run-20260202T000000/M/index.html": "h",
                      "report:merged-x-run-20260101T000000.html": "h"})
    pub.drop_report_runs(s3, {"run-20260202T000000"})
    assert s3.keys == set(kept) and s3.deletes == [1000, 1000, 500, 1, 1]
    assert set(pub._hash) == {"idx:reports/run-20260202T000000/M/index.html", "report:merged-x-run-20260101T000000.html"}


def test_campaign_doc_publishes_the_vocabulary_and_the_actions_each_job_accepts(tmp_path):
    from obench.campaign import vocab
    jobs = {"tune-t0": {"kind": "tune", "phase": "trials", "history": []},
            "pre": {"kind": "tune", "phase": "preflight", "history": []},
            "r1": {"kind": "round", "phase": "running", "history": [], "run_started": "2026-11-08T03:17:36Z"},
            "r2": {"kind": "round", "phase": "preparing", "history": [], "held": {"reason": "x", "since": iso(NOW)}},
            "q": {"kind": "quick", "phase": "done", "history": []}}
    h = campaign_home(tmp_path, "c1", jobs, [dict(id=k, kind=v["kind"], phase=v["phase"]) for k, v in jobs.items()],
                      iso(NOW))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(h), "stacks": {}, "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}}))
    P.Publisher(str(b), None, str(tmp_path / "out")).cycle()
    c = json.loads((tmp_path / "out" / "campaign.json").read_text())
    assert c["vocab"]["final"] == list(vocab.FINAL) and c["vocab"]["stopped"] == list(vocab.STOPPED)
    assert "teardown" not in c["vocab"]["commands"]
    a = {j["id"]: j["actions"] for j in c["jobs"]}
    assert a["tune-t0"] == ["restart", "hold"] and a["pre"] == ["restart", "hold"]     # a running tune restarts
    assert a["r1"] == ["stop", "restart", "hold"] and a["r2"] == ["release"]           # held, not restartable now
    assert a["q"] == ["start-campaign", "run-test", "hold"]
    assert not any("teardown" in x for x in a.values())
    assert {j["id"]: j["run_id"] for j in c["jobs"]}["r1"] == "run-20261108T031736"


def test_job_actions_follow_the_engines_restart_rule():
    from obench.campaign import vocab
    for kind in ("round", "tuned_round", "repro", "tune", "quick", "adopt"):
        for ph in vocab.KNOWN_PHASES + ("preflight",):
            acts = vocab.job_actions(kind, ph, False)
            assert ("restart" in acts) == (ph in vocab.restart_phases(kind)), (kind, ph)
            assert "teardown" not in acts and set(acts) <= set(vocab.COMMANDS)

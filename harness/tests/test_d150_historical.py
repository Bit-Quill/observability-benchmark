# SPDX-License-Identifier: Apache-2.0
"""D-150: historical jobs. A job of kind `historical` is a round that ran earlier, kept for diagnosis: the engine
never deploys, prepares, runs, reruns or tears it down, never builds its group's report and lists it with its record
(runs and archive), never as pending or running. fixtures/campaigns/p0-xs-s-v3.yaml schedules six rounds and keeps two
stacks; an engine reading the campaign's state, in which the historical jobs already ran, keeps their recorded state.
Mission Control's Full report is one of the campaign's own tier reports, never a historical group's."""
import copy
import json
import os
import sys
import time
from pathlib import Path

import pytest
import yaml

from obench.campaign import campreport, commands
from obench.campaign import status as cstatus
from obench.campaign.spec import load_spec
from obench.mc.publish import Publisher
from test_campaign import FakeEngine

ROOT = Path(__file__).resolve().parents[2]
SPEC = Path(__file__).parent / "fixtures" / "campaigns" / "p0-xs-s-v3.yaml"
STATE = Path(__file__).parent / "fixtures" / "p0-xs-s-v3-state.json"    # the controller's state, sanitized
SIX = {"xs2-r1", "xs2-r2", "xs2-r3", "s-r1", "s2-r2", "s-r3"}
HIST = {"xs-r1", "xs-r2", "xs-r3", "s-r2"}
STACKS = {"SA1": "usw2-az2", "SA3": "usw2-az2", "XA4": "usw2-az2", "XA6": "usw2-az2", "XB5": "usw2-az1",
          "SB5": "usw2-az1"}


def _bindings(tmp_path):
    b = {"campaign_id": "p0xs3", "home": str(tmp_path / "home"), "src": str(ROOT), "key_dir": str(tmp_path / "k"),
         "mirror": "s3://m/runs/c/", "ssh_cidrs": ["198.51.100.9/32"],
         "accounts": {"a": {"account_id": "000000000000", "profile": None, "bucket": "b1", "data_bucket": "d1",
                            "subnet": "s-2", "subnets": {"usw2-az2": "s-2", "usw2-az1": "s-1"}}},
         "stacks": {s: {"run_id": "p0xs3" + s.lower(), "prefer": ["a"], "az_id": az} for s, az in STACKS.items()}}
    p = tmp_path / "b.yaml"
    p.write_text(yaml.safe_dump(b))
    return str(p)


def test_spec_names_four_historical_jobs_with_their_record_and_six_rounds():
    sp = load_spec(str(SPEC))
    kinds = {j.id: j.kind for j in sp.jobs}
    assert {k for k, v in kinds.items() if v == "historical"} == HIST
    assert {k for k, v in kinds.items() if v == "round"} == SIX
    for j in sp.jobs:
        if j.kind == "historical":
            r = j.record
            assert r["stack_run"] and r["conductor_runs"] and r["archive"] and not j.needs and not j.post_plan
            assert all(a.startswith("runs/%s/" % r["stack_run"]) for a in r["archive"])
    assert sp.job("s-r2").record["conductor_runs"] == ["p0xs3sb2-s-r2", "p0xs3sb2-s-r2-a2"]
    # the rounds that stay loaded after their run: one per tier
    assert {j.stack for j in sp.jobs if j.kind == "round" and not j.teardown} == {"XA6", "SA3"}
    assert sum(j.estimate_h for j in sp.jobs if j.kind == "historical") == 0


def test_deploy_counts_only_the_scheduled_rounds_stacks():
    sys.path.insert(0, str(ROOT / "deploy"))
    import oneclick
    doc = yaml.safe_load(SPEC.read_text())
    assert oneclick.spec_stacks(doc) == sorted(STACKS)
    assert set(oneclick.concurrent_stacks(doc)) <= set(STACKS)


@pytest.mark.parametrize("bad,why", [
    ({"record": {"stack_run": "r", "conductor_runs": ["r-1"]}}, "record"),
    ({"record": {"stack_run": "r", "conductor_runs": "r-1", "archive": ["runs/r/"]}}, "list"),
    ({"needs": ["x"]}, "needs"),
])
def test_a_historical_job_without_its_record_or_with_dependencies_is_refused(tmp_path, bad, why):
    doc = yaml.safe_load(SPEC.read_text())
    j = next(x for x in doc["jobs"] if x["id"] == "xs-r1")
    j.update(copy.deepcopy(bad))
    if "needs" in bad:
        j["needs"] = ["xs2-r1"]
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match=why):
        load_spec(str(p))


def test_a_round_cannot_depend_on_a_historical_job(tmp_path):
    doc = yaml.safe_load(SPEC.read_text())
    next(x for x in doc["jobs"] if x["id"] == "xs2-r3")["needs"] = ["xs-r1"]
    p = tmp_path / "s.yaml"
    p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="historical job xs-r1"):
        load_spec(str(p))


def test_a_fresh_launch_schedules_the_six_rounds_only(tmp_path):
    e = FakeEngine(str(SPEC), _bindings(tmp_path), log=lambda m: None)
    e.cap = {"a": 10_000}
    assert {j for j, s in e.state["jobs"].items() if s["phase"] == "historical"} == HIST
    for _ in range(2):
        for j in e.spec.jobs:
            e.step(j)
    ph = {j: s["phase"] for j, s in e.state["jobs"].items()}
    assert all(ph[j] == "historical" for j in HIST)
    moved = {j for j in SIX if ph[j] != "pending"}
    assert moved == {"xs2-r1", "xs2-r2", "s-r1", "s2-r2"}               # s-r3 and xs2-r3 wait for round 1
    bg = {p.name for p in (e.home / "bg").iterdir()} if (e.home / "bg").is_dir() else set()
    assert bg and not any(r in n for n in bg for r in ("p0xs3xa1", "p0xs3xb2", "p0xs3xa3", "p0xs3sb2"))
    # the engine's status: historical with its record, no ETA, and not on the campaign's critical path
    out = cstatus.build(e)
    js = {j["id"]: j for j in out["jobs"]}
    assert all(js[j]["phase"] == "historical" and js[j]["eta_utc"] is None for j in HIST)
    assert js["xs-r1"]["stack"] == "p0xs3xa1" and "runs/p0xs3xa1/conductor/p0xs3xa1-xs-r1/" in js["xs-r1"]["note"]
    assert not set(out["campaign_eta"].get("path") or []) & HIST
    # no report group of its own, so no report waits for it; done rounds and historical jobs end the campaign
    assert set(campreport.groups(e)) == {"XS", "S"}
    for j in SIX:
        e.state["jobs"][j]["phase"] = "done"
    assert campreport.all_terminal(e, "XS") and campreport.all_terminal(e, "S")
    e.state["campaign_reports"] = {g: {"state": "ready", "built_from": campreport.built_from(e, g)}
                                   for g in ("XS", "S")}
    assert not campreport.pending(e) and e.finished()


def test_engine_keeps_the_recorded_state_of_historical_jobs_that_ran(tmp_path):
    b = _bindings(tmp_path)
    home = Path(yaml.safe_load(open(b))["home"])
    (home / "state").mkdir(parents=True)
    rec = json.loads(STATE.read_text())
    assert all(rec["jobs"][j]["phase"] == "done" and rec["jobs"][j].get("run") for j in HIST)
    import re
    assert not re.search(r"\b(?!0{12})\d{12}\b", STATE.read_text())         # no account id in the fixture
    (home / "state" / "campaign-state.json").write_text(json.dumps(rec))
    e = FakeEngine(str(SPEC), b, log=lambda m: None)
    e.cap = {"a": 10_000}
    before = {j: copy.deepcopy(e.state["jobs"][j]) for j in HIST}
    # every recovery and hold signal the operator could give a historical job is read and does nothing
    for sig in ("restart-xs-r1@t1", "rerun-xs-r2@t1", "reprepare-xs-r3", "repost-s-r2@t1", "release-s-r2@t1"):
        e.state["signals"][sig] = "2026-11-19T16:00:00Z"
    for j in e.spec.jobs:
        if j.kind == "historical":
            e.step(j)
    assert {j: e.state["jobs"][j] for j in HIST} == before
    out = cstatus.build(e)
    js = {j["id"]: j for j in out["jobs"]}
    assert {j for j, v in js.items() if v["phase"] == "historical"} == HIST
    assert js["s-r2"]["held"] is None and js["s-r2"]["stack"] == "p0xs3sb2"
    # the dashboard's controls refuse a historical job
    with pytest.raises(commands.Rejected, match="historical"):
        commands.apply(e, {"action": "restart", "target": "xs-r1", "nonce": "n" * 16, "params": {}})


# ------------------------------------------------------------------ Mission Control
def _dir(root, name, t):
    d = root / name
    d.mkdir(parents=True)
    (d / "index.html").write_text("<html>%s</html>" % name)
    (d / "campaign-report.json").write_text(json.dumps({"runs": []}))
    os.utime(d / "index.html", (t, t))


def test_rank_names_the_campaigns_tier_reports_and_their_clickstack_siblings():
    own, hist = Publisher.report_groups(yaml.safe_load(SPEC.read_text()))
    assert own == ["S", "XS"] and hist == ["S-unmerged-os-logs", "XS-unmerged-os-logs"]
    c = "p0-xs-s-v3"
    r = {n: Publisher.report_rank(c, n, own) for n in (
        c + "-XS", c + "-XS-clickstack", c + "-S-partial", c + "-S-partial-clickstack", c + "-XS-unmerged-os-logs",
        c + "-XS-unmerged-os-logs-clickstack", c + "-S-unmerged-os-logs-partial")}
    assert r[c + "-XS"] > r[c + "-XS-clickstack"] > r[c + "-S-partial"] > r[c + "-S-partial-clickstack"] > 0
    assert r[c + "-XS-unmerged-os-logs"] == r[c + "-XS-unmerged-os-logs-clickstack"] == 0
    assert r[c + "-S-unmerged-os-logs-partial"] == 0
    assert Publisher.historical_group(c, c + "-S-unmerged-os-logs-partial-clickstack", hist) == "S-unmerged-os-logs"
    assert Publisher.historical_group(c, c + "-XS", hist) is None


def test_mission_control_picks_the_tier_report_over_a_newer_historical_build(tmp_path):
    from test_mc_publish import home
    b, h = home(tmp_path)
    src = tmp_path / "src"
    (src / "campaigns").mkdir(parents=True)
    spec = yaml.safe_load(SPEC.read_text())
    spec["name"] = "c1"
    (src / "campaigns" / "c1.yaml").write_text(yaml.safe_dump(spec))
    bd = yaml.safe_load(b.read_text())
    bd["src"] = str(src)
    b.write_text(yaml.safe_dump(bd))
    now = time.time()
    root = h / "www" / "reports"
    _dir(root, "c1-XS", now - 3600)
    _dir(root, "c1-XS-clickstack", now - 3600)
    _dir(root, "c1-XS-unmerged-os-logs", now)                  # rebuilt most recently
    _dir(root, "c1-S-unmerged-os-logs-partial-clickstack", now)
    p = Publisher(str(b), None, str(tmp_path / "out"))
    st = json.loads((h / "state" / "campaign-state.json").read_text())
    camp = {"campaign": "c1", "jobs": []}
    assert p.publish_merged_reports(camp, st) == []
    assert camp["merged_report"]["dir"] == "c1-XS"
    assert [x["dir"] for x in camp["merged_reports"]] == ["c1-XS", "c1-XS-clickstack"]
    assert sorted(x["dir"] for x in camp["historical_reports"]) == ["c1-S-unmerged-os-logs-partial-clickstack",
                                                                   "c1-XS-unmerged-os-logs"]
    assert all(x["html"] for x in camp["historical_reports"])          # still published, for diagnosis
    # with only historical reports built, the campaign has no Full report
    for d in ("c1-XS", "c1-XS-clickstack"):
        import shutil
        shutil.rmtree(root / d)
    camp = {"campaign": "c1", "jobs": []}
    p.publish_merged_reports(camp, st)
    assert camp["merged_report"] is None and len(camp["historical_reports"]) == 2


def test_mission_control_lists_a_historical_job_with_its_record(tmp_path):
    from test_mc_publish import home
    b, h = home(tmp_path)
    src = tmp_path / "src"
    (src / "campaigns").mkdir(parents=True)
    rec = {"stack_run": "r9", "conductor_runs": ["r9-j9"], "archive": ["runs/r9/conductor/r9-j9/"], "why": "x"}
    (src / "campaigns" / "c1.yaml").write_text(yaml.safe_dump({"name": "c1", "jobs": [
        {"id": "j1", "kind": "round", "stack": "C"}, {"id": "j9", "kind": "historical", "stack": "Z", "record": rec}]}))
    bd = yaml.safe_load(b.read_text())
    bd["src"] = str(src)
    b.write_text(yaml.safe_dump(bd))
    stp = h / "state" / "campaign-state.json"
    st = json.loads(stp.read_text())
    st["jobs"]["j9"] = {"kind": "round", "phase": "done", "run": "r9", "ended": "2026-01-01T05:00:00Z",
                        "held": {"signal": "hold-j9@t", "since": "2026-01-01T06:00:00Z", "reason": "r"}, "history": []}
    stp.write_text(json.dumps(st))
    p = Publisher(str(b), None, str(tmp_path / "out"))
    st, status = p.engine_files()
    d = p.campaign_doc(st, status)
    j = {x["id"]: x for x in d["jobs"]}["j9"]
    assert j["kind"] == "historical" and j["phase"] == "historical" and j["historical"] == rec
    assert j["history_label"]["label"] == "historical" and "runs/r9/conductor/r9-j9/" in j["history_label"]["why"]
    assert j["held"] is None

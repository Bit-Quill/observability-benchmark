# SPDX-License-Identifier: Apache-2.0
"""A campaign run by its own engine instance (D-73) builds its merged reports in that instance's home
(instances/<id>/home/www/reports/<dir>/), not in the controller's home. Mission Control reads each campaign's merged
reports from the campaign's own home and publishes them under that campaign's key: the root campaign's from the
controller's home, an instance campaign's from its own, and a directory name both use stays apart. The full merged
report of an instance keeps its EC2 host table (D-166). A registered home that does not exist is reported in the
campaign's publisher errors. Names, ids and values are synthetic."""
import json
import re
from pathlib import Path

import yaml

from obench.mc import publish as P
from test_report_ec2_hosts import IDS, _page

NOW = "2026-01-01T00:00:00Z"
IID = re.compile(r"\bi-[0-9a-f]{8,17}\b")


def _home(h: Path, cid: str, stack: str) -> Path:
    for d in ("state", "www"):
        (h / d).mkdir(parents=True, exist_ok=True)
    (h / "state" / "campaign-state.json").write_text(json.dumps(
        {"campaign": cid, "jobs": {}, "events": [], "frozen": {}, "stacks": {stack: {}}, "signals": {}}))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": NOW, "jobs": [], "stacks": [], "alerts": []}))
    return h


def _report(h: Path, name: str, stack: str, body: str):
    d = h / "www" / "reports" / name
    d.mkdir(parents=True)
    (d / "index.html").write_text(body)
    (d / "campaign-report.json").write_text(json.dumps({"runs": [
        {"stack": stack, "path": "/x/runs/%s/conductor/%s-r1" % (stack, stack)}]}))


def _setup(tmp_path, instance_home=True):
    root = _home(tmp_path / "ctl", "rc", "s-rc")
    inst = root / "instances" / "ic" / "home"
    _report(root, "rc", "s-rc", "<html><p>root report</p></html>")
    _report(root, "same-name", "s-rc", "<html><p>root same-name</p></html>")
    if instance_home:
        _home(inst, "ic", "s-ic")
        _report(inst, "ic", "s-ic", _page())          # the full merged report with its EC2 host table
        _report(inst, "same-name", "s-ic", "<html><p>instance same-name</p></html>")
    (root / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": "rc", "home": str(root), "active": True, "last_poll_at": NOW},
        {"id": "ic", "home": str(inst), "state_path": str(inst / "state" / "campaign-state.json"),
         "status_path": str(inst / "www" / "campaign-status.json"), "active": True, "last_poll_at": NOW}],
        "leases": []}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(root), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    mp = P.MultiPublisher(str(b), None, str(tmp_path / "out"))
    for p in list(mp.pubs.values()):
        p.host_names = lambda *a: []
    return mp, tmp_path / "out"


def _camp(out, k):
    return json.loads((out / k / "campaign.json").read_text())


def test_each_campaign_publishes_the_merged_reports_of_its_own_home_under_its_own_key(tmp_path):
    mp, out = _setup(tmp_path)
    r = mp.cycle()
    assert set(r["campaigns"]) == {"rc", "ic"}
    rc, ic = _camp(out, "rc"), _camp(out, "ic")
    assert rc["merged_report"]["dir"] == "rc" and ic["merged_report"]["dir"] == "ic"
    assert {x["dir"] for x in rc["merged_reports"]} == {"rc", "same-name"}
    assert {x["dir"] for x in ic["merged_reports"]} == {"ic", "same-name"}
    assert ic["merged_report"]["html"] == "reports/ic/merged-ic.html"
    # the directory name both campaigns use: each publishes its own, under its own key
    assert "root same-name" in (out / "rc" / "reports" / "merged-same-name.html").read_text()
    assert "instance same-name" in (out / "ic" / "reports" / "merged-same-name.html").read_text()
    assert not (out / "rc" / "reports" / "merged-ic.html").exists()
    assert not (out / "ic" / "reports" / "merged-rc.html").exists()
    for c in (rc, ic):
        assert not [e for e in c["publisher"]["errors"] if "merged" in e]


def test_the_instance_full_report_keeps_its_ec2_host_table(tmp_path):
    mp, out = _setup(tmp_path)
    mp.cycle()
    body = (out / "ic" / "reports" / "merged-ic.html").read_text()
    assert set(IID.findall(body)) == set(IDS) and P.EC2_OPEN in body
    assert not IID.search(json.dumps(_camp(out, "ic")))


def test_a_missing_instance_home_is_reported_and_the_root_campaign_still_publishes(tmp_path):
    mp, out = _setup(tmp_path, instance_home=False)
    r = mp.cycle()
    errs = r["campaigns"]["ic"].get("errors") or _camp(out, "ic")["publisher"]["errors"]
    assert any("campaign home" in e and "not found" in e for e in errs)
    assert _camp(out, "rc")["merged_report"]["dir"] == "rc"


def test_campaign_home_falls_back_to_the_state_files_directory():
    assert P.Publisher.campaign_home({"home": "/h/x"}, "/root") == Path("/h/x")
    assert P.Publisher.campaign_home({"state_path": "/h/y/state/campaign-state.json"}, "/root") == Path("/h/y")
    assert P.Publisher.campaign_home({}, "/root") == Path("/root")

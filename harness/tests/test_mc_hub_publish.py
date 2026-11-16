# SPDX-License-Identifier: Apache-2.0
"""The publisher in hub mode (D-109): campaign keys unique in the account, one index file per deployment, writes only
under its own prefixes, the scoped cleanup before an install, the final publish of a deployment that is torn down,
the run-controls marker, and the truth check and tunnel server with keys."""
import json
import types

import pytest
import yaml

from obench.mc import publish as P
from obench.mc import truthcheck as TC
from obench.mc import tunnel_server as TS


class FakeS3:
    """An in-memory bucket: put/get/delete objects, list with a prefix (also through the paginator)."""

    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self, objs=None):
        self.objs = dict(objs or {})
        self.puts, self.deletes = [], []

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append(Key)
        self.objs[Key] = Body if isinstance(Body, bytes) else Body.encode()

    def get_object(self, Bucket, Key):
        if Key not in self.objs:
            raise self.exceptions.NoSuchKey("NoSuchKey")
        return {"Body": types.SimpleNamespace(read=lambda: self.objs[Key])}

    def delete_object(self, Bucket, Key):
        self.deletes.append(Key)
        self.objs.pop(Key, None)

    def delete_objects(self, Bucket, Delete, **kw):
        for o in Delete["Objects"]:
            self.delete_object(Bucket, o["Key"])

    def list_objects_v2(self, Bucket, Prefix="", Delimiter=None, **kw):
        keys = sorted(k for k in self.objs if k.startswith(Prefix))
        if Delimiter:
            cps = sorted({Prefix + k[len(Prefix):].split(Delimiter)[0] + Delimiter for k in keys
                          if Delimiter in k[len(Prefix):]})
            return {"CommonPrefixes": [{"Prefix": c} for c in cps],
                    "Contents": [{"Key": k, "Size": len(self.objs[k])} for k in keys if Delimiter not in k[len(Prefix):]]}
        return {"Contents": [{"Key": k, "Size": len(self.objs[k])} for k in keys], "KeyCount": len(keys)}

    def get_paginator(self, name):
        return types.SimpleNamespace(paginate=lambda **kw: [self.list_objects_v2(**kw)])


def home(tmp_path, cid="c1", commands_s3=None, phase="running"):
    h = tmp_path / "home"
    for d in ("state", "www"):
        (h / d).mkdir(parents=True, exist_ok=True)
    st = {"campaign": cid, "created": "2026-01-01T00:00:00Z", "stacks": {}, "signals": {}, "events": [],
          "jobs": {"j1": {"kind": "round", "phase": phase, "history": []}}}
    (h / "state" / "campaign-state.json").write_text(json.dumps(st))
    (h / "www" / "campaign-status.json").write_text(json.dumps(
        {"campaign": cid, "checked": "2026-01-01T00:01:00Z", "jobs": [{"id": "j1", "phase": phase}],
         "stacks": [], "alerts": []}))
    (h / "campaigns.json").write_text(json.dumps({"campaigns": [
        {"id": cid, "home": str(h), "active": True, "started_at": "2026-01-01T00:00:00Z"}], "leases": [
        {"stack": "r1", "leased_to": cid, "since": "2026-01-01T00:00:00Z"}]}))
    b = tmp_path / "bindings.yaml"
    d = {"home": str(h), "accounts": {"a": {"account_id": "000000000000", "profile": None}},
         "controller": {"account": "a"}, "stacks": {}}
    if commands_s3:
        d["commands_s3"] = commands_s3
    b.write_text(yaml.safe_dump(d))
    return b, h


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(P.Publisher, "home_s3", lambda self: fake)
    for m in ("host_names",):
        monkeypatch.setattr(P.Publisher, m, lambda self, *a: [])
    for m in ("poll_domain", "poll_results"):
        monkeypatch.setattr(P.Publisher, m, lambda self, *a: None)
    return fake


def test_campaign_key_is_unique_valid_and_keeps_the_deployment_prefix():
    assert P.campaign_key("d1", "smoke-v1") == "d1-smoke-v1"
    k = P.campaign_key("depwith21charsabcdefg", "a-campaign-id-that-is-long")
    assert len(k) <= 40 and P.KEY.match(k) and k.startswith("depwith21charsabcdefg-")
    assert k != P.campaign_key("depwith21charsabcdefg", "a-campaign-id-that-is-lonh")
    assert P.campaign_key("d1", "x") != P.campaign_key("d2", "x")


@pytest.mark.parametrize("dep", ["prod-full", "a-b", "d1-", "-d1", "Prod", "x"])
def test_campaign_key_refuses_a_deployment_id_with_a_dash_or_outside_the_pattern(dep):
    with pytest.raises(ValueError, match="no '-'"):
        P.campaign_key(dep, "s-v1")


def test_the_key_splits_at_its_first_dash_so_two_pairs_cannot_share_it():
    assert P.campaign_key("prod", "full-s-v1") == "prod-full-s-v1"
    with pytest.raises(ValueError):
        P.campaign_key("prod-full", "s-v1")              # the other pair that would give prod-full-s-v1
    k = P.campaign_key("prod", "full-s-v1")
    assert k.split("-", 1) == ["prod", "full-s-v1"]


@pytest.mark.parametrize("phases,active,final,want", [
    (["running", "done"], True, False, "running"), (["done", "done"], False, False, "done"),
    (["halted", "done"], True, False, "halted"), (["pending"], True, False, "running"),
    (["pending"], False, False, "halted"), (["running"], True, True, "ended")])
def test_campaign_state(phases, active, final, want):
    assert P.campaign_state([{"phase": x} for x in phases], active, final) == want


def test_hub_cycle_writes_keyed_documents_and_its_own_index_only(tmp_path, s3):
    b, h = home(tmp_path)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    r = mp.cycle()
    assert not r["errors"], r
    assert s3.puts and all(k.startswith(("data/d1-c1/", "data/index/d1.json")) for k in s3.puts), s3.puts
    assert "data/campaigns.json" not in s3.objs
    idx = json.loads(s3.objs["data/index/d1.json"])
    row = idx["campaigns"][0]
    assert idx["deployment"] == "d1" and idx["final"] is False and idx["default"] == "d1-c1"
    assert row["id"] == "d1-c1" and row["campaign"] == "c1" and row["deployment"] == "d1"
    assert row["status"] == "running" and row["controls"] is False and row["ended_at"] is None
    assert idx["leases"][0]["leased_to_key"] == "d1-c1"
    camp = json.loads(s3.objs["data/d1-c1/campaign.json"])
    assert camp["dashboard_id"] == "d1-c1" and camp["deployment"] == "d1" and camp["campaign"] == "c1"
    # the engine does not read commands from this hub: no controls marker
    assert "data/d1-c1/controls.json" not in s3.objs
    # tunnel mode reads the list locally, with the keys
    loc = json.loads((tmp_path / "out" / "campaigns.json").read_text())
    assert loc["campaigns"][0]["id"] == "d1-c1" and loc["campaigns"][0]["controls"] is True


def test_controls_marker_follows_the_engine_bindings(tmp_path, s3):
    b, h = home(tmp_path, commands_s3="s3://hubb/commands/d1-c1/")
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    assert json.loads(s3.objs["data/d1-c1/controls.json"])["commands"] == "commands/d1-c1/"
    assert json.loads(s3.objs["data/index/d1.json"])["campaigns"][0]["controls"] is True
    # commands for another bucket or key are not this dashboard's: the marker goes
    bd = yaml.safe_load(b.read_text())
    bd["commands_s3"] = "s3://other/commands/c1/"
    b.write_text(yaml.safe_dump(bd))
    mp.cycle()
    assert "data/d1-c1/controls.json" not in s3.objs


def test_a_key_listed_by_another_deployment_is_refused(tmp_path, s3):
    s3.objs["data/index/d0.json"] = json.dumps({"campaigns": [{"id": "d1-c1", "deployment": "d0"}]}).encode()
    b, h = home(tmp_path)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    r = mp.cycle()
    assert any("listed by deployment d0" in e for e in r["errors"])
    assert not any(k.startswith("data/d1-c1/") for k in s3.puts)
    assert json.loads(s3.objs["data/index/d1.json"])["campaigns"] == []


def test_final_publish_marks_ended_and_closes_controls(tmp_path, s3):
    b, h = home(tmp_path, commands_s3="s3://hubb/commands/d1-c1/")
    P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1").cycle()
    assert "data/d1-c1/controls.json" in s3.objs
    assert P.main(["--bindings", str(b), "--bucket", "hubb", "--out", str(tmp_path / "out"), "--deployment", "d1",
                   "--final"]) == 0
    idx = json.loads(s3.objs["data/index/d1.json"])
    row = idx["campaigns"][0]
    assert idx["final"] is True and row["status"] == "ended" and row["ended_at"] and row["controls"] is False
    assert "data/d1-c1/controls.json" not in s3.objs
    camp = json.loads(s3.objs["data/d1-c1/campaign.json"])
    assert camp["ended_at"] == row["ended_at"]


def test_final_publish_shows_when_the_campaign_ended_not_when_it_was_published(tmp_path, s3):
    b, h = home(tmp_path, phase="done")
    sp = h / "state" / "campaign-state.json"
    st = json.loads(sp.read_text())
    st["jobs"] = {"j1": {"kind": "round", "phase": "done", "history": [], "ended": "2026-01-01T05:00:00Z"},
                  "j2": {"kind": "round", "phase": "done", "history": [], "ended": "2026-01-01T07:30:00Z"},
                  "j3": {"kind": "round", "phase": "skipped", "history": []}}
    sp.write_text(json.dumps(st))
    assert P.campaign_end(sp) == "2026-01-01T07:30:00Z"
    assert P.main(["--bindings", str(b), "--bucket", "hubb", "--out", str(tmp_path / "out"), "--deployment", "d1",
                   "--final"]) == 0
    row = json.loads(s3.objs["data/index/d1.json"])["campaigns"][0]
    assert row["status"] == "ended" and row["ended_at"] == "2026-01-01T07:30:00Z"
    assert json.loads(s3.objs["data/d1-c1/campaign.json"])["ended_at"] == "2026-01-01T07:30:00Z"
    # no job ended (or no readable state): the time of the final publish, as before
    for j in st["jobs"].values():
        j.pop("ended", None)
    sp.write_text(json.dumps(st))
    assert P.campaign_end(sp) is None and P.campaign_end(tmp_path / "missing.json") is None


def test_clean_only_deletes_this_deployments_prefixes_and_nothing_else(tmp_path, s3):
    s3.objs.update({k: b"{}" for k in (
        "data/d1-c1/campaign.json", "data/d1-c1/reports/r.html", "data/d1-old/campaign.json",
        "data/d1-c1x/campaign.json",          # another key that starts with the same characters
        "data/d10-c1/campaign.json", "data/d2-c1/campaign.json", "data/campaigns.json", "app/index.html",
        "commands/d1-c1/1-x.json")})
    s3.objs["data/index/d1.json"] = json.dumps({"campaigns": [{"id": "d1-old"}, {"id": "d2-c1"}]}).encode()
    s3.objs["data/index/d2.json"] = json.dumps({"campaigns": [{"id": "d2-c1"}]}).encode()
    b, h = home(tmp_path)
    rc = P.main(["--bindings", str(b), "--bucket", "hubb", "--deployment", "d1", "--clean-only"])
    assert rc == 0
    gone = {"data/d1-c1/campaign.json", "data/d1-c1/reports/r.html", "data/d1-old/campaign.json", "data/index/d1.json"}
    assert gone.isdisjoint(s3.objs)
    for k in ("data/d1-c1x/campaign.json", "data/d10-c1/campaign.json", "data/d2-c1/campaign.json",
              "data/campaigns.json", "app/index.html", "commands/d1-c1/1-x.json", "data/index/d2.json"):
        assert k in s3.objs, k
    assert set(s3.deletes) == gone


def test_clean_only_keeps_an_ended_deployment_unless_replace_ended(tmp_path, s3):
    s3.objs["data/index/d1.json"] = json.dumps({"final": True, "campaigns": [{"id": "d1-c1"}]}).encode()
    s3.objs["data/d1-c1/campaign.json"] = b"{}"
    b, h = home(tmp_path)
    assert P.main(["--bindings", str(b), "--bucket", "hubb", "--deployment", "d1", "--clean-only"]) == 3
    assert "data/d1-c1/campaign.json" in s3.objs and not s3.deletes
    assert P.main(["--bindings", str(b), "--bucket", "hubb", "--deployment", "d1", "--clean-only",
                   "--replace-ended"]) == 0
    assert "data/d1-c1/campaign.json" not in s3.objs


def test_legacy_mode_keeps_its_layout(tmp_path, s3):
    b, h = home(tmp_path)
    P.MultiPublisher(str(b), "mcb", str(tmp_path / "out")).cycle()
    assert "data/campaigns.json" in s3.objs and "data/c1/campaign.json" in s3.objs
    assert not any(k.startswith("data/index/") for k in s3.objs)
    with pytest.raises(SystemExit):
        P.main(["--bindings", str(b), "--bucket", "mcb", "--final"])


@pytest.mark.parametrize("dep", ["hub", "A", "x", "a_b", "-a", "prod-full"])
def test_bad_deployment_ids_are_refused(tmp_path, dep):
    b, h = home(tmp_path)
    with pytest.raises(ValueError):
        P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment=dep)


def test_truth_check_fetches_the_key_and_checks_reports_under_it(tmp_path, monkeypatch):
    b, h = home(tmp_path)
    urls = []

    def fetch(url, user, pw):
        urls.append(url)
        return {"campaign": "c1", "dashboard_id": "d1-c1", "jobs": [], "publisher": {"generated": TC.iso()},
                "merged_report": {"html": "reports/d1-c1/merged-x.html", "dir": "x"}}
    monkeypatch.setattr(TC, "fetch", fetch)
    got = []
    monkeypatch.setattr(TC, "fetch_text_fn", lambda *a: (lambda p: got.append(p) or "<html>"))
    r = TC.check(str(b), "https://mc.example/mc/", "sid", "us-west-2", str(tmp_path / "truth"), pw="x",
                 deployment="d1")
    assert urls == ["https://mc.example/mc/api/d1-c1/campaign"] and r["c1"]["ok"]
    assert got == ["reports/d1-c1/merged-x.html"]
    assert (tmp_path / "truth" / "c1.json").exists()


def test_tunnel_commands_for_a_key_reach_that_campaigns_inbox(tmp_path):
    b, h = home(tmp_path)
    assert TS.inbox_home(str(b), "d1-c1", "d1") == str(h)
    assert TS.inbox_home(str(b), "c1", "d1") is None
    assert TS.inbox_home(str(b), "c1") == str(h)


def test_the_placeholder_campaign_goes_once_the_engine_registers(tmp_path, s3):
    """Before the engine first registers, the bindings' campaign is published (the deny and allow checks need a list);
    when the registry names the real campaign, the placeholder's documents are deleted, and nothing else."""
    b, h = home(tmp_path)
    reg = h / "campaigns.json"
    reg.unlink()
    bd = yaml.safe_load(b.read_text())
    bd["campaign_id"] = "d1"
    b.write_text(yaml.safe_dump(bd))
    (h / "state" / "campaign-state.json").unlink()
    s3.objs["data/d1-d1x/campaign.json"] = b"{}"
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    assert "data/d1-d1/campaign.json" in s3.objs
    reg.write_text(json.dumps({"campaigns": [{"id": "c1", "home": str(h), "active": True}]}))
    mp.cycle()
    assert not any(k.startswith("data/d1-d1/") for k in s3.objs) and "data/d1-c1/campaign.json" in s3.objs
    assert "data/d1-d1x/campaign.json" in s3.objs
    assert [r["id"] for r in json.loads(s3.objs["data/index/d1.json"])["campaigns"]] == ["d1-c1"]

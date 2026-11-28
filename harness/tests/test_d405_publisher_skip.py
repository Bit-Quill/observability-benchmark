# SPDX-License-Identifier: Apache-2.0
"""D-405: the publisher rebuilds a campaign's documents only when its inputs changed since its last good publish (or
that publish came before the inputs settled, or REFRESH_S passed, one campaign per cycle); the campaign whose inputs
changed last is published first, and a first cycle writes the index after each campaign."""
import json
import os
import time

import pytest
import yaml

from obench.mc import publish as P
from test_mc_hub_publish import FakeS3, home


@pytest.fixture
def s3(monkeypatch):
    fake = FakeS3()
    monkeypatch.setattr(P.Publisher, "home_s3", lambda self: fake)
    monkeypatch.setattr(P.Publisher, "host_names", lambda self, *a: [])
    for m in ("poll_domain", "poll_results"):
        monkeypatch.setattr(P.Publisher, m, lambda self, *a: None)
    return fake


def age(h, seconds):
    """Move every engine file of campaign home `h` back by `seconds` (a campaign whose engine stopped then)."""
    t = time.time() - seconds
    for sub in P.Publisher.INPUT_DIRS:
        for dp, _, fns in os.walk(h / sub):
            for f in fns:
                os.utime(os.path.join(dp, f), (t, t))


@pytest.fixture
def calls(monkeypatch):
    """Publisher.cycle replaced by a stub that records which campaign it rebuilt (and can return errors)."""
    seen, errs = [], {}

    def cycle(self):
        cid = self.entry["id"]
        seen.append(cid)
        return {"changed": [], "errors": errs.pop(cid, []), "seconds": 0.0}
    monkeypatch.setattr(P.Publisher, "cycle", cycle)
    return seen, errs


def two_campaigns(tmp_path):
    """A controller home with two engine instances c1 and c2 in its registry."""
    root = tmp_path / "root"
    camps = []
    for cid in ("c1", "c2"):
        h = root / "instances" / cid / "home"
        for d in ("state", "www"):
            (h / d).mkdir(parents=True, exist_ok=True)
        (h / "state" / "campaign-state.json").write_text(json.dumps(
            {"campaign": cid, "jobs": {"j1": {"kind": "round", "phase": "done"}}}))
        (h / "www" / "campaign-status.json").write_text(json.dumps(
            {"campaign": cid, "checked": "2026-01-01T00:01:00Z", "jobs": [{"id": "j1", "phase": "done"}]}))
        camps.append({"id": cid, "home": str(h), "active": False})
    (root / "campaigns.json").write_text(json.dumps({"campaigns": camps, "leases": []}))
    b = tmp_path / "bindings.yaml"
    b.write_text(yaml.safe_dump({"home": str(root), "accounts": {"a": {"account_id": "000000000000"}},
                                 "controller": {"account": "a"}, "stacks": {}}))
    return b, {c["id"]: tmp_path / "root" / "instances" / c["id"] / "home" for c in camps}


def test_a_settled_unchanged_campaign_is_not_rebuilt_but_stays_in_the_index(tmp_path, s3):
    b, h = home(tmp_path, phase="done")
    age(h, 7200)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    r1 = mp.cycle()
    assert "skipped" not in r1["campaigns"]["c1"] and not r1["campaigns"]["c1"]["errors"], r1
    docs = [k for k in s3.puts if k.startswith("data/d1-c1/")]
    assert docs
    n = len(s3.puts)
    r2 = mp.cycle()
    assert r2["campaigns"]["c1"]["skipped"].startswith("inputs unchanged since"), r2
    assert [k for k in s3.puts[n:] if k.startswith("data/d1-c1/")] == []      # no document rebuilt or uploaded
    idx = json.loads(s3.objs["data/index/d1.json"])
    assert [r["id"] for r in idx["campaigns"]] == ["d1-c1"] and idx["campaigns"][0]["status"] == "done"


def test_a_live_campaign_is_rebuilt_every_cycle(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    mp.cycle()
    # files written just now: not settled, so both are rebuilt again (an engine that polls rewrites its status anyway)
    assert sorted(calls[0]) == ["c1", "c1", "c2", "c2"]


def test_an_input_change_rebuilds_and_only_that_campaign(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 7200)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    calls[0].clear()
    mp.cycle()
    assert calls[0] == []
    st = h["c2"] / "www" / "campaign-status.json"
    st.write_text(st.read_text().replace("00:01:00", "00:02:00"))
    r = mp.cycle()
    assert calls[0] == ["c2"] and "skipped" in r["campaigns"]["c1"]


def written(p, text, seconds=7200):
    """Write file `p` with a modification time `seconds` ago: settled from its first publish on (SETTLE_S), so a
    later cycle rebuilds only what changed after it."""
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    t = time.time() - seconds
    os.utime(p, (t, t))


def test_a_new_file_in_the_reports_or_a_summary_rebuilds(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 7200)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    calls[0].clear()
    written(h["c1"] / "www" / "reports" / "c1-merged" / "index.html", "<html></html>")
    mp.cycle()
    assert calls[0] == ["c1"]
    calls[0].clear()
    written(tmp_path / "root" / "www" / "summaries" / "both" / "summary.json", "{}")
    mp.cycle()
    assert sorted(calls[0]) == ["c1", "c2"]          # a multi-campaign summary can list either campaign
    calls[0].clear()
    written(tmp_path / "root" / "stacks" / "r1" / "env.json", "{}")   # a leased stack's files in the controller home
    mp.cycle()
    assert sorted(calls[0]) == ["c1", "c2"]
    calls[0].clear()
    written(tmp_path / "root" / "overlays" / "recovery" / "c2.json", "{}")   # a recovery record of c2 only
    mp.cycle()
    assert calls[0] == ["c2"]
    calls[0].clear()
    mp.cycle()
    assert calls[0] == []                            # every file settled: nothing rebuilt


def test_the_builder_key_is_on_every_index_row_of_a_first_cycle(tmp_path, s3, calls, monkeypatch):
    # D-405 with D-407: a first cycle writes the index after each campaign, and every one of those rows names the
    # combined-summary builder while its heartbeat is fresh
    b, h = two_campaigns(tmp_path)
    age(h["c1"], 7200)
    monkeypatch.setattr(P.MultiPublisher, "publish_builder", lambda self, rows, ids: "d1--build")
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    seen = []
    put = mp.index.put
    mp.index.put = lambda name, doc: seen.append([r.get("builder") for r in doc["campaigns"]]) or put(name, doc)
    mp.cycle()
    assert seen == [["d1--build"], ["d1--build", "d1--build"]]
    monkeypatch.setattr(P.MultiPublisher, "publish_builder", lambda self, rows, ids: None)
    seen.clear()
    mp.cycle()
    assert seen == [[None, None]]                    # a stale builder: no row names it


def test_a_builder_error_never_stops_the_campaigns(tmp_path, s3, calls, monkeypatch):
    b, h = two_campaigns(tmp_path)

    def boom(self, rows, ids):
        raise ValueError("a registered campaign is named d1--build")
    monkeypatch.setattr(P.MultiPublisher, "publish_builder", boom)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    r = mp.cycle()
    assert sorted(calls[0]) == ["c1", "c2"] and any(e.startswith("builder ValueError") for e in r["errors"])
    idx = json.loads(s3.objs["data/index/d1.json"])
    assert [x["id"] for x in idx["campaigns"]] == ["d1-c1", "d1-c2"] and all("builder" not in x for x in idx["campaigns"])


def test_a_publish_with_errors_is_retried(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 7200)
    calls[1]["c1"] = ["merged reports of c1: S3 throttled"]
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    calls[0].clear()
    mp.cycle()
    assert calls[0] == ["c1"]
    calls[0].clear()
    mp.cycle()
    assert calls[0] == []


def test_a_change_of_the_truth_verdict_rebuilds_but_a_new_check_time_does_not(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 7200)
    tr = tmp_path / "truth"
    tr.mkdir()
    (tr / "c1.json").write_text(json.dumps({"ok": True, "problems": [], "checked_at": "2026-01-01T00:00:00Z"}))
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    calls[0].clear()
    (tr / "c1.json").write_text(json.dumps({"ok": True, "problems": [], "checked_at": "2026-01-01T00:02:00Z"}))
    mp.cycle()
    assert calls[0] == []
    (tr / "c1.json").write_text(json.dumps({"ok": False, "problems": ["j1: phase shown done, engine running"]}))
    mp.cycle()
    assert calls[0] == ["c1"]


def test_after_refresh_s_one_campaign_per_cycle_is_rebuilt_the_longest_unpublished_first(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 30 * 3600)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    mp.cycle()
    calls[0].clear()
    k1, k2 = mp.pubs["d1-c1"], mp.pubs["d1-c2"]
    k1._pub["at"] -= mp.REFRESH_S + 20
    k2._pub["at"] -= mp.REFRESH_S + 10
    mp.cycle()
    assert calls[0] == ["c1"]
    mp.cycle()
    assert calls[0] == ["c1", "c2"]
    mp.cycle()
    assert calls[0] == ["c1", "c2"]


def test_a_final_publish_rebuilds_every_campaign(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    for x in h.values():
        age(x, 7200)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1", final=True)
    mp.cycle()
    mp.cycle()
    assert sorted(calls[0]) == ["c1", "c1", "c2", "c2"]


def test_the_latest_changed_campaign_goes_first_and_a_first_cycle_writes_the_index_after_each(tmp_path, s3, calls):
    b, h = two_campaigns(tmp_path)
    age(h["c1"], 7200)                       # c1 finished two hours ago, c2 is live
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    seen = []
    put = mp.index.put
    mp.index.put = lambda name, doc: seen.append([r["id"] for r in doc["campaigns"]]) or put(name, doc)
    mp.cycle()
    assert calls[0] == ["c2", "c1"]
    assert seen == [["d1-c2"], ["d1-c1", "d1-c2"]]          # rows stay in registry order
    seen.clear()
    mp.cycle()
    assert seen == [["d1-c1", "d1-c2"]]                     # later cycles: once, at the end


def test_the_index_time_is_when_it_is_written(tmp_path, s3, calls, monkeypatch):
    b, h = two_campaigns(tmp_path)
    mp = P.MultiPublisher(str(b), "hubb", str(tmp_path / "out"), deployment="d1")
    times = iter(["2026-01-01T00:00:00Z"] + ["2026-01-01T00:30:00Z"] * 50)
    monkeypatch.setattr(P, "iso", lambda t=None: next(times) if t is None else "2026-01-01T00:00:00Z")
    mp.cycle()
    assert json.loads(s3.objs["data/index/d1.json"])["generated"] == "2026-01-01T00:30:00Z"

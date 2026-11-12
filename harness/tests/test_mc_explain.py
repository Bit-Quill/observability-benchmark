# SPDX-License-Identifier: Apache-2.0
"""Test explanations and the publisher's writes: every test of every plan has what, why and pass; a write that fails
part-way keeps the old file and is retried; an empty explain.json on disk is rebuilt at once, not an hour later; a
missing explanation reaches the truth check. Synthetic values only."""
import errno
import glob
import importlib.util
import json
from pathlib import Path

import yaml

from obench.mc import publish as P
from obench.mc import truthcheck as T

import test_mc_publish as MP

ROOT = Path(__file__).resolve().parents[2]


def appendix():
    spec = importlib.util.spec_from_file_location("workloads_appendix", ROOT / "tools" / "workloads_appendix.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def plan_test_ids():
    ids = {}
    for f in sorted(glob.glob(str(ROOT / "plans" / "*.yaml"))):
        d = yaml.safe_load(open(f)) or {}
        for t in [x.get("id") for x in d.get("tests") or []] + list(d.get("keep_tests") or []):
            if t:
                ids.setdefault(t, Path(f).name)
    return ids


def test_every_test_of_every_plan_has_what_why_and_pass():
    purpose, gates = appendix().test_purpose_rows()
    ids = plan_test_ids()
    assert ids, "no plans found"
    for tid, plan in sorted(ids.items()):
        p = purpose.get(tid) or {}
        for k in ("what", "why", "pass"):
            assert str(p.get(k) or "").strip(), "%s (%s) has no %s in docs/test-purpose.md" % (tid, plan, k)
        for g in p["pass_gates"]:
            assert gates.get(g), "%s names gate %s, which has no plain meaning in section 2" % (tid, g)


def test_explain_missing_lists_tests_without_text():
    d = {"campaign_plans": [{"file": "plans/x.yaml", "tests": {"TC-A": {}, "TC-B": {}}}],
         "purpose": {"TC-A": {"what": "w", "why": "y", "pass": "p"}, "TC-B": {"what": "w"}},
         "tests": {"TC-A": {}}, "test_plan": {"TC-B": {}}}
    assert P.Publisher.explain_missing(d) == [{"test": "TC-B", "plan": "plans/x.yaml", "lacks": ["why", "pass"]}]


def test_plan_roles_include_the_post_plan():
    spec = {"post_plan": {"plan": "plans/tp.yaml", "kinds": ["round"]},
            "jobs": [{"id": "r1", "kind": "round", "plan": "plans/main.yaml", "post_plan": "plans/pp.yaml"},
                     {"id": "r2", "kind": "round", "plan": "plans/main.yaml"},
                     {"id": "q", "kind": "quick", "plan": "plans/quick.yaml"}]}
    r = P.Publisher.plan_roles(spec)
    assert r["plans/main.yaml"] == {"role": "main", "jobs": ["r1", "r2"]}
    assert r["plans/pp.yaml"] == {"role": "post-plan", "jobs": ["r1"]}
    assert r["plans/tp.yaml"] == {"role": "post-plan", "jobs": ["r2"]}
    assert "plans/quick.yaml" in r and len(r) == 4


class Uploads:
    def __init__(self):
        self.keys = []

    def put_object(self, Bucket, Key, Body, **kw):
        self.keys.append(Key)


def publisher(tmp_path, monkeypatch):
    b, h = MP.home(tmp_path)
    p = P.Publisher(str(b), "mc-bucket", str(tmp_path / "out"))
    up = Uploads()
    monkeypatch.setattr(p, "home_s3", lambda: up)
    return p, up


def test_a_write_that_fails_keeps_the_old_file_and_is_retried(tmp_path, monkeypatch):
    p, up = publisher(tmp_path, monkeypatch)
    assert p.put("explain", {"tests": {"T": 1}})
    f = tmp_path / "out" / "explain.json"
    old = f.read_text()
    real = P.os.fsync

    def full(fd):
        raise OSError(errno.ENOSPC, "No space left on device")
    monkeypatch.setattr(P.os, "fsync", full)
    try:
        p.put("explain", {"tests": {"T": 2}})
        raise AssertionError("the failed write must raise")
    except OSError:
        pass
    assert f.read_text() == old                       # the old document is still whole
    assert not list((tmp_path / "out").glob(".*.tmp"))
    monkeypatch.setattr(P.os, "fsync", real)
    assert p.put("explain", {"tests": {"T": 2}})      # retried: the cache did not record the failed write
    assert json.loads(f.read_text()) == {"tests": {"T": 2}} and up.keys.count("data/explain.json") == 2


def test_an_empty_file_on_disk_is_rewritten_and_uploaded(tmp_path, monkeypatch):
    p, up = publisher(tmp_path, monkeypatch)
    doc = {"tests": {"T": 1}}
    assert p.put("explain", doc)
    assert not p.put("explain", doc)                  # unchanged: no write, no upload
    f = tmp_path / "out" / "explain.json"
    f.write_text("")                                  # what a write cut off by a full disk leaves
    assert p.put("explain", doc)
    assert json.loads(f.read_text()) == doc and up.keys.count("data/explain.json") == 2


def test_a_failed_upload_is_retried(tmp_path, monkeypatch):
    p, up = publisher(tmp_path, monkeypatch)

    class Down:
        def put_object(self, **kw):
            raise OSError("connection reset")
    monkeypatch.setattr(p, "home_s3", lambda: Down())
    try:
        p.put("campaign", {"a": 1})
    except OSError:
        pass
    monkeypatch.setattr(p, "home_s3", lambda: up)
    assert p.put("campaign", {"a": 1}) and up.keys == ["data/campaign.json"]


def test_empty_explain_is_rebuilt_at_once_not_hourly(tmp_path, monkeypatch):
    """The 2026-11-09 case: explain.json cut to 0 bytes by a full disk stayed empty, because the next cycles found
    the content unchanged and the explanations are rebuilt only hourly."""
    b, h = MP.home(tmp_path)
    p = P.Publisher(str(b), None, str(tmp_path / "out"))
    for n in ("host_names", "poll_domain", "poll_results"):
        monkeypatch.setattr(p, n, lambda *a: [] if n == "host_names" else None)
    built = []

    def explain_doc(spec):
        built.append(1)
        return {"tests": {"TC-X": {}}, "missing": [{"test": "TC-Y", "plan": "plans/p.yaml", "lacks": ["why"]}]}
    monkeypatch.setattr(p, "explain_doc", explain_doc)
    p.cycle()
    f = tmp_path / "out" / "explain.json"
    assert json.loads(f.read_text())["tests"] and len(built) == 1
    p.cycle()
    assert len(built) == 1                            # hourly while the file is good
    f.write_text("")
    p.cycle()
    assert len(built) == 2 and json.loads(f.read_text())["tests"]
    camp = json.loads((tmp_path / "out" / "campaign.json").read_text())
    assert camp["explain_missing"][0]["test"] == "TC-Y"
    f.write_text("")
    p.cycle()                                         # rebuilt and written again in the same cycle
    assert json.loads((tmp_path / "out" / "campaign.json").read_text())["explain_state"]["ok"] is True

    def broken(spec):
        raise RuntimeError("plan reader failed")
    monkeypatch.setattr(p, "explain_doc", broken)
    p._explain_at = 0.0
    r = p.cycle()
    assert any(e.startswith("explain:") for e in r["errors"]) and p._explain_at == 0.0   # retried next cycle


def test_truth_check_reports_missing_and_empty_explanations():
    shown = {"campaign": "c1", "jobs": [], "explain_missing": [{"test": "TC-Y", "plan": "plans/p.yaml",
                                                               "lacks": ["why"]}]}
    shown["explain_state"] = {"ok": False, "why": "empty or missing on the controller"}
    d = T.compare(shown, {}, {}, None)
    assert "EXPLANATION MISSING for TC-Y in plans/p.yaml: no why" in d
    assert "EXPLANATION MISSING: api/c1/explain is empty or missing on the controller" in d
    shown.pop("explain_missing")
    shown["explain_state"] = {"ok": True}
    assert T.compare(shown, {}, {}, None) == []


def test_campaign_plans_use_the_plan_reader_only(tmp_path):
    """A plan the plan reader refuses (here: its parent is missing) is left out; no second reader guesses it."""
    from obench.mc import explain
    (tmp_path / "plans").mkdir()
    (tmp_path / "plans" / "x.yaml").write_text("schema: obench-plan/1\nextends: missing.yaml\nname: x\n"
                                                "tests:\n  - {id: TC-HOLD-01, type: hold}\n")
    assert explain.campaign_plans(tmp_path, ["plans/x.yaml"]) == []

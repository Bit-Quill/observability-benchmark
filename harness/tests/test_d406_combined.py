# SPDX-License-Identifier: Apache-2.0
"""D-406, D-407: the combined summary (obench.report.combined) and its Mission Control command.

- Settings: differing tracked settings are found; `search.` ones split the runs into configurations and the headline
  uses the reference one; with none differing, every run is at the reference and the page says the stacks are the
  same configuration.
- The build-combined command: accepted, and every rejection (target, unknown params, campaigns list, name, live,
  unregistered campaign, one build at a time); the engine starts the build detached and records its end. The
  existing actions are unchanged; the hub and tunnel allowlists name the new action and nothing else changed.
- Publish installs the page where the D-366 publisher lists it.
- The numbers on a small fixture: the generator's model and combinedcheck's recomputation agree, and a changed
  value or text is a difference.
"""
import copy
import io
import json
import os
import sys
import time
import types
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench.campaign import commands
from obench.report import combinedcheck
from obench.report.combined import collect, fmt, model as cmodel, settings as S
from obench.report.combined import build as cbuild
from obench.report import combined as cpkg

ROOT = Path(__file__).resolve().parents[2]


# ------------------------------------------------------------------ settings

def _job(wl, label, sets, upd=None):
    tm = {k: {"value": v, "source": s} for k, (v, s) in sets.items()}
    return {"wl": wl, "label": label, "os_settings": {"timed": {"start": tm, "end": copy.deepcopy(tm)}, "changed": []},
            "n_os_settings_records": 1, "hw": {"os": {"service_software_updates": upd or [],
                                                     "service_software": {"CurrentVersion": "sw"}}}}


BASE = {"cluster.ignore_dot_indexes": ("true", "persistent"), "indices.x": ("1", "default")}


def test_settings_differ_split_by_search_settings_majority_is_reference():
    jobs = [_job("W1", "XS", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default")})),
            _job("W1", "S-A", dict(BASE, **{"search.concurrent.max_slice_count": ("16", "persistent")})),
            _job("W1", "S-B", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default")})),
            _job("W2", "M", dict(BASE, **{"search.concurrent.max_slice_count": ("2", "default"),
                                         "cluster.ignore_dot_indexes": ("false", "default")}))]
    F = S.analyse(jobs)
    assert F["diff"] == ["search.concurrent.max_slice_count", "cluster.ignore_dot_indexes"]
    assert F["split"] == ["search.concurrent.max_slice_count"]
    assert F["ref"] == (("2", "default"),)
    assert [r for r, d in F["dflt"].items() if not d] == [("W1", "S-A")]
    assert F["tag"][("W1", "S-A")] == "slice count 16"
    assert S.ref_phrase(F) == "OpenSearch's default slice count (2)"
    assert S.alt_with(F, ("W1", "S-A")) == "the slice count set to 16"


def test_settings_all_the_same_every_run_is_reference():
    s = dict(BASE, **{"search.concurrent.max_slice_count": ("16", "persistent")})
    jobs = [_job("W1", lb, s) for lb in ("XS", "S-A", "S-B")] + [_job("W2", "XS", s)]
    F = S.analyse(jobs)
    assert F["diff"] == [] and F["split"] == [] and all(F["dflt"].values()) and not any(F["tag"].values())
    assert "search.concurrent.max_slice_count" in F["explicit"]          # set, same value everywhere
    assert S.ref_phrase(F) == ""


def test_settings_moved_during_a_run_are_reported():
    j = _job("W1", "XS", dict(BASE))
    j["os_settings"]["timed"]["end"]["indices.x"] = {"value": "2", "source": "persistent"}
    assert S.analyse([j])["per"][("W1", "XS")]["moved"] == ["indices.x"]


def test_live_compare_finds_explicit_settings_with_the_same_effective_value():
    jobs = [{"wl": "W1", "label": "S-A"}, {"wl": "W1", "label": "S-B"}]
    F = {"keys": [], "per": {}}
    live = {"W1|S-A": {"domain": "d-a", "settings": {"code": 200, "persistent": {"r.x": "2"}, "transient": {},
                                                        "defaults": {"r.x": "2"}}},
            "W1|S-B": {"domain": "d-b", "settings": {"code": 200, "persistent": {}, "transient": {},
                                                        "defaults": {"r.x": "2"}}}}
    lc = S.live_compare(F, jobs, live)
    assert lc["domains"] == 2 and [r["key"] for r in lc["rows"]] == ["r.x"]
    assert lc["rows"][0]["set_on"] == ["d-a"] and lc["rows"][0]["same_effective"]


# ------------------------------------------------------------------ the command

class Eng:
    def __init__(self, tmp, reg):
        self.home = tmp / "home"
        (self.home / "state").mkdir(parents=True)
        (self.home / "www").mkdir()
        self.src = ROOT
        self.spec = types.SimpleNamespace(name="camp-a", jobs=[], path="campaigns/camp-a.yaml", doc={})
        self.state = {"jobs": {}, "signals": {}}
        self.bind = {"registry": str(reg)}
        self.events = []

    def event(self, job, kind, text, level="info"):
        self.events.append((kind, text, level))

    def log(self, m):
        self.events.append(("log", m, "info"))


@pytest.fixture
def eng(tmp_path):
    camps = []
    for c in ("camp-a", "camp-b"):
        h = tmp_path / c / "home"
        (h / "state").mkdir(parents=True)
        (h / "state" / "campaign-state.json").write_text("{}")
        camps.append({"id": c, "home": str(h)})
    camps.append({"id": "camp-nostate", "home": str(tmp_path / "nope")})
    reg = tmp_path / "campaigns.json"
    reg.write_text(json.dumps({"campaigns": camps}))
    return Eng(tmp_path, reg)


def _cmd(**params):
    return {"action": "build-combined", "target": "camp-a", "nonce": "n" * 16, "requested_at": commands._iso(),
            "params": params}


def test_build_combined_is_allowlisted_and_every_other_action_unchanged():
    assert commands.ALLOWED == ("start-campaign", "hold", "release", "stop", "restart", "run-test", "lease",
                                "unlease", "teardown", "build-combined")
    commands.validate(json.dumps(_cmd(campaigns=["camp-a"], name="ab")).encode())


@pytest.mark.parametrize("change,why", [
    ({"target": "camp-b"}, "targets this engine"),
    ({"params": {"campaigns": ["camp-a"], "name": "ab", "out": "/tmp"}}, "unknown params"),
    ({"params": {"name": "ab"}}, "campaigns must list"),
    ({"params": {"campaigns": [], "name": "ab"}}, "campaigns must list"),
    ({"params": {"campaigns": ["c%d" % i for i in range(9)], "name": "ab"}}, "campaigns must list"),
    ({"params": {"campaigns": "camp-a", "name": "ab"}}, "campaigns must list"),
    ({"params": {"campaigns": ["camp-a", "camp-a"], "name": "ab"}}, "distinct"),
    ({"params": {"campaigns": ["../x"], "name": "ab"}}, "distinct campaign ids"),
    ({"params": {"campaigns": ["camp-a"], "name": "Bad Name"}}, "name:"),
    ({"params": {"campaigns": ["camp-a"], "name": "a" * 41}}, "name:"),
    ({"params": {"campaigns": ["camp-a"], "name": "ab; rm"}}, "name:"),
    ({"params": {"campaigns": ["camp-a"], "name": "ab", "live": "yes"}}, "live must be"),
    ({"params": {"campaigns": ["camp-a", "camp-zz"], "name": "ab"}}, "not registered"),
    ({"params": {"campaigns": ["camp-nostate"], "name": "ab"}}, "has no state"),
])
def test_build_combined_rejections(eng, change, why):
    c = dict(_cmd(campaigns=["camp-a"], name="ab"), **change)
    with pytest.raises(commands.Rejected, match=why):
        commands.combined_params(eng, c)


def test_build_combined_starts_a_detached_build_one_at_a_time_and_records_its_end(eng, monkeypatch):
    started = []

    class P:
        pid = 4242

    def popen(argv, **kw):
        started.append((argv, kw))
        return P()
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(commands, "_alive", lambda pid: True)
    r = commands.apply(eng, _cmd(campaigns=["camp-a", "camp-b"], name="ab", live=True))
    assert "started" in r
    (argv, kw), = started
    sh = argv[2]
    assert argv[:2] == ["sh", "-c"] and kw["start_new_session"] and kw["stdin"] == subprocess.DEVNULL
    assert sh.startswith("timeout 3600 ") and "--combined camp-a camp-b" in sh and "--publish ab" in sh and \
        "--live" in sh
    cb = eng.state["combined_build"]
    assert cb["pid"] == 4242 and cb["rc"] is None and cb["campaigns"] == ["camp-a", "camp-b"]
    with pytest.raises(commands.Rejected, match="is running"):
        commands.apply(eng, dict(_cmd(campaigns=["camp-a"], name="cd"), nonce="m" * 16))
    commands.poll_combined(eng)
    assert eng.state["combined_build"]["rc"] is None                     # still running: nothing recorded
    Path(cb["log"]).with_name("build.rc").write_text("0\n")
    commands.poll_combined(eng)
    assert eng.state["combined_build"]["rc"] == 0 and eng.state["combined_build"]["ended"]
    assert any("built and published" in t for k, t, _ in eng.events if k == "combined_build")


def test_a_lost_build_is_recorded(eng, monkeypatch):
    eng.state["combined_build"] = {"pid": 1, "rc": None, "name": "ab", "log": str(eng.home / "x" / "build.log")}
    monkeypatch.setattr(commands, "_alive", lambda pid: False)
    commands.poll_combined(eng)
    assert eng.state["combined_build"]["rc"] == "lost"


def test_handle_audits_a_rejected_build_combined(eng):
    raw = json.dumps(_cmd(campaigns=["camp-zz"], name="ab")).encode()
    assert commands.handle(eng, raw, "local:x") == "rejected"
    a = json.loads((eng.home / "state" / "audit.jsonl").read_text().splitlines()[-1])
    assert a["result"] == "rejected" and "not registered" in a["reason"]


def test_hub_and_tunnel_allowlists_add_only_build_combined():
    import re
    tpl = (ROOT / "infra" / "mission-control" / "template.yaml").read_text()
    m = re.search(r'PK = (\{.*?\})\n', tpl, re.S)
    pk = eval(m.group(1).replace("set()", "set()"))      # noqa: S307  the template's own literal
    assert pk["build-combined"] == {"campaigns", "name", "live"}
    assert {k: v for k, v in pk.items() if k != "build-combined"} == {
        "start-campaign": set(), "hold": {"reason"}, "release": set(), "stop": set(), "restart": set(),
        "run-test": {"tier", "only", "query", "reuse_load"}, "lease": set(), "unlease": set(),
        "teardown": {"confirm"}}
    sys.path.insert(0, str(ROOT / "harness" / "obench" / "mc"))
    from obench.mc import tunnel_server as ts
    assert ts.ACT["build-combined"] == {"campaigns", "name", "live"}
    assert ts.combined_ok({"campaigns": ["a", "b"], "name": "ab"})
    for bad in ({"campaigns": [], "name": "ab"}, {"campaigns": ["A"], "name": "ab"}, {"campaigns": ["a"], "name": "x y"},
                {"campaigns": ["a", "a"], "name": "ab"}, {"campaigns": ["a"], "name": "ab", "live": 1},
                {"campaigns": ["c%d" % i for i in range(9)], "name": "ab"}):
        assert not ts.combined_ok(bad)


# ------------------------------------------------------------------ publish

def test_publish_installs_where_the_summaries_publisher_lists_it(tmp_path):
    from obench.report.summary import install
    out = tmp_path / "out"
    out.mkdir()
    (out / "summary.html").write_text("<html>x</html>")
    (out / "summary.json").write_text(json.dumps({"campaigns": ["camp-a", "camp-b"], "title": "t", "built": "b",
                                                  "check": {"differences": 0}}))
    d = install(str(out), str(tmp_path / "home"), "ab-combined")
    assert d == str(tmp_path / "home" / "www" / "summaries" / "ab-combined")
    assert sorted(os.listdir(d)) == ["summary.html", "summary.json"]
    from obench.mc.publish import Publisher
    assert Publisher.SUMMARY_NAME.match("ab-combined")


# ------------------------------------------------------------------ the numbers on a small fixture

def _parquet(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = {k: [r.get(k) for r in rows] for k in ("qid", "purpose", "status", "latency_ms", "http_status", "new_conn",
                                                   "error", "t_start_ns")}
    pq.write_table(pa.table(cols), str(path))


def _unit(rdir, unit, result, rows=None):
    d = rdir / unit / "a1"
    d.mkdir(parents=True, exist_ok=True)
    (rdir / unit / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [
        {"attempt": 1, "status": "done", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:10:00Z"}]}))
    (d / "result.json").write_text(json.dumps(result))
    if rows is not None:
        _parquet(d / "requests.parquet", rows)


def _fixture(tmp, run="st1-r1", seed=1):
    rng = np.random.default_rng(seed)
    rdir = tmp / "raw" / "st1" / "conductor" / run
    hot = {s: {q: [float(round(x, 3)) for x in rng.uniform(lo, lo * 1.2, 10)] for q, lo in
               (("Q1", 10 if s == "os" else 5), ("Q2", 30 if s == "os" else 20))} for s in ("os", "ch")}
    first = {s: {"Q1": 15.0 if s == "os" else 6.0, "Q2": 40.0 if s == "os" else 22.0} for s in ("os", "ch")}
    for s, sfx in (("os", "os"), ("ch", "cs")):
        rows = [{"qid": q, "purpose": "hot", "status": "ok", "latency_ms": v, "http_status": 200, "new_conn": False,
                 "error": None, "t_start_ns": i} for q in ("Q1", "Q2") for i, v in enumerate(hot[s][q])]
        _unit(rdir, "r1-TC-SER-01-" + sfx, {"queries": {q: {"hot": hot[s][q], "errors": 0} for q in hot[s]}}, rows)
        rows2 = [{"qid": q, "purpose": "first_run", "status": "ok", "latency_ms": first[s][q], "http_status": 200,
                  "new_conn": False, "error": None, "t_start_ns": 1} for q in first[s]]
        _unit(rdir, "r1-TC-SER-02-" + sfx, {"queries": {q: {"status": "ok", "ms": first[s][q]} for q in first[s]}},
              rows2)
        _unit(rdir, "r1-TC-AA-01-" + sfx, {"drift_p90": 0.03 if s == "os" else 0.08, "drift": {}, "passes": [{}, {}]})
        _unit(rdir, "r1-TC-ING-01-" + sfx, {"rows": 1000, "seconds": 10, "rows_per_s": 100.0 if s == "os" else 900.0,
                                            "targets": {}})
        _unit(rdir, "r1-TC-STO-01-" + sfx, {"read_at": "2026-01-01T00:20:00Z", "cluster": {"shards": 3,
                                                                                          "replicas_per_shard": 1},
                                            "targets": {"logs": {"bytes": 3000 if s == "os" else 1000, "rows": 1000,
                                                                 "index": "obench-logs", "table": "db.otel_logs",
                                                                 "pri": 6, "rep": 0}},
                                            "dataset": {"logs": {"manifest_bytes": 500, "manifest_rows": 1000}}})
    for t in ("TC-VAL-01", "TC-VAL-02"):
        _unit(rdir, "r1-%s-both" % t, {"counts": {"match": 2}, "excluded": [], "status": "ok"})
    return rdir, hot, first


def _report(tmp, run, D):
    J = D["jobs"][0]
    blk = {}
    for q, x in J["queries"].items():
        c = x["cmp"]
        blk[q] = {"ratio": c["ratio"], "lo": c["ratio_lo"], "hi": c["ratio_hi"], "threshold": 0.08,
                  "reading": "lower latency: ch"}
    st = {s: J["sto"][s][0]["targets"]["logs"]["bytes"] for s in ("os", "ch")}
    rep = {"runs": [{"run_id": run, "scored_ids": ["Q1", "Q2"], "excluded": {"answers": [], "failed": []},
                     "overall": {"geomean": float(np.exp(np.mean([np.log(blk[q]["ratio"]) for q in blk]))),
                                 "lo": 1.1, "hi": 2.5, "n": 2}}],
           "catalog": {"titles": {"Q1": "one", "Q2": "two"}, "categories": {}, "unscored": {}, "labels": {}, "order": []},
           "merged": {"queries": {q: {"os_ms": J["queries"][q]["os"]["stat"]["p50"],
                                      "ch_ms": J["queries"][q]["ch"]["stat"]["p50"],
                                      "readings": ["lower latency: ch"]} for q in blk}},
           "summary": {"runs": {run: {"queries": blk}}, "examples": {}},
           "tests": {"per_test": {
               "TC-SER-01": {q: {s: {"rounds": {"1": {"ms": J["queries"][q][s]["hot"],
                                                       "p90": J["queries"][q][s]["stat"]["p90"],
                                                       "p99": J["queries"][q][s]["stat"]["p99"], "errors": 0}}}
                                 for s in ("os", "ch")} for q in blk},
               "TC-SER-02": {q: {s: {"rounds": {"1": J["queries"][q][s]["first"]["ms"]}} for s in ("os", "ch")}
                             for q in blk},
               "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": st["os"]}, "ch_disk": {"total": st["ch"]}}}}},
               "TC-ING-01": {"os": {"mean_rows_per_s": 100.0}, "ch": {"mean_rows_per_s": 900.0}},
               "TC-VAL-01": {"1": {"counts": {"match": 2}}}, "TC-VAL-02": {"1": {"counts": {"match": 2}}}},
               "cost": {"1": {"sut_usd_per_h": {"os": 5.83, "ch": 3.16}}}},
           "systems": {"datasets": {"XS": {}}, "os_cluster_settings": {run: {
               "timed": {"start": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}},
                         "end": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}}},
               "changed": []}}}}
    p = tmp / "rep" / "campaign-report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep))
    return str(p)


def test_combined_numbers_on_a_small_fixture_agree_with_the_independent_check(tmp_path):
    run = "st1-r1"
    rdir, hot, first = _fixture(tmp_path, run)
    raw = collect.Raw(str(tmp_path / "raw"))
    J = {"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1", "run": run, "campaign": "camp-a",
         "s3": "s3://b/runs/st1/conductor/%s/" % run, "unscored": []}
    D = collect.collect(raw, [J], log=lambda *_: None)
    assert len(D["files"]) == len(list(rdir.rglob("*.json"))) + len(list(rdir.rglob("*.parquet")))
    q1 = D["jobs"][0]["queries"]["Q1"]["cmp"]
    assert q1["ratio"] == pytest.approx(np.median(hot["os"]["Q1"]) / np.median(hot["ch"]["Q1"]), rel=1e-12)
    rp = _report(tmp_path, run, D)
    D["jobs"][0]["report"] = rp
    reports = {rp: {"doc": json.load(open(rp)), "sha256": "0" * 64, "file": rp}}
    M, problems = cmodel.build(D, reports)
    assert problems == []
    j = M["jobs"][0]
    assert j["overall"]["n"] == 2 and j["sto"]["os"]["total"] == 3000 and j["parquet_bytes"] == 500
    nb = fmt.Numbers()
    for k, v, t in (("W1|XS|overall", j["overall"]["ratio"], fmt.fpct(j["overall"]["ratio"])),
                    ("W1|XS|Q1|ratio", q1["ratio"], fmt.fpct(q1["ratio"])),
                    ("W1|XS|Q2|diff", j["queries"]["Q2"]["cmp"]["diff"], fmt.fmsS(j["queries"]["Q2"]["cmp"]["diff"])),
                    ("W1|XS|gm|os", j["gm"]["os"], fmt.ms1(j["gm"]["os"])),
                    ("W1|XS|thr", j["thr"], fmt.lim(j["thr"])),
                    ("W1|XS|first", j["first"]["ratio"], fmt.fpct(j["first"]["ratio"])),
                    ("W1|XS|sto|ratio", 3.0, "3.00\u00d7"), ("W1|XS|parquet", 500, fmt.fgb(500)),
                    ("W1|XS|ing|ratio", 9.0, "9.0\u00d7"), ("W1|XS|count|ch", 2, "2")):
        nb.n(k, v, t)
    runs = [{"wl": "W1", "label": "XS", "stack": "st1", "run": run, "report": rp, "campaign": "camp-a"}]
    res = combinedcheck.check(nb.kv, str(tmp_path / "raw"), runs)
    assert res["diffs"] == [] and res["checked"] == 2 * len(nb.kv)
    bad = copy.deepcopy(nb.kv)
    bad[0]["v"] *= 1.001
    bad[1]["text"] = "+1%"
    bad.append({"k": "W1|XS|unknown_kind", "v": 1, "text": "1"})
    res = combinedcheck.check(bad, str(tmp_path / "raw"), runs)
    assert {d["key"] for d in res["diffs"]} == {"W1|XS|overall", "W1|XS|Q1|ratio", "W1|XS|unknown_kind"}


def test_a_unit_whose_result_disagrees_with_its_requests_stops_the_collection(tmp_path):
    run = "st1-r1"
    rdir, hot, _ = _fixture(tmp_path, run)
    p = rdir / "r1-TC-SER-01-os" / "a1" / "result.json"
    r = json.loads(p.read_text())
    r["queries"]["Q1"]["hot"][0] += 1
    p.write_text(json.dumps(r))
    with pytest.raises(collect.Mismatch):
        collect.collect(collect.Raw(str(tmp_path / "raw")), [{"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1",
                                                               "run": run, "campaign": "c", "s3": "", "unscored": []}],
                        log=lambda *_: None)


def test_row_counts_in_words_never_read_as_another_magnitude():
    assert fmt.frows_short(2_001_683_408) == "2 billion"
    assert fmt.frows_short(19_982_629) == "20 million"
    assert fmt.frows_short(1_000_000) == "1 million"
    assert fmt.frows_short(199_000_000) == "199 million"


def test_cli_dispatches_combined_and_leaves_summary_alone(monkeypatch):
    from obench import cli
    seen = []
    import obench.report.combined as cb
    monkeypatch.setattr(cb, "main", lambda argv: seen.append(("combined", argv)) or 0)
    import obench.report.summary as sm
    monkeypatch.setattr(sm, "main", lambda argv: seen.append(("summary", argv)) or 0)
    assert cli.main(["report", "--combined", "a", "--out", "x"]) == 0
    assert cli.main(["report", "--summary", "r", "--out", "x"]) == 0
    assert seen == [("combined", ["--combined", "a", "--out", "x"]), ("summary", ["--summary", "r", "--out", "x"])]

# SPDX-License-Identifier: Apache-2.0
"""D-366: the one-page summary of one or more campaigns (obench.report.summary), its independent check
(obench.report.summarycheck), the CLI, the merge step's `summary` block, the engine hook and the publisher.
Synthetic merged reports only: made-up campaigns, runs, timings and texts."""
import hashlib
import json
import math
import random
import re
import types
from pathlib import Path

import numpy as np
import pytest

from obench import cli
from obench.campaign import campreport
from obench.mc import publish as P
from obench.report import summary, summarycheck

V = {"ch": "lower latency: ch", "os": "lower latency: os", "nd": "no measurable difference"}


def _ms(rng, base, n=20):
    return [round(base * (1 + rng.uniform(-0.04, 0.04)), 2) for _ in range(n)]


def _sys(ms):
    a = np.asarray(ms)
    return {"rounds": {"1": {"p50": round(float(np.median(a)), 4), "p90": round(float(np.percentile(a, 90)), 4),
                             "p99": round(float(np.percentile(a, 99)), 4), "n": len(ms), "errors": 0,
                             "max": max(ms), "ms": ms}}}


def make_report(root: Path, camp: str, label: str, tier: str, wl: str, run: str, scale: float, seed: int,
                plan=("plan-x", "a" * 64), code="c0de" * 3, examples=False, failed=()):
    """A minimal merged report: the fields obench.report.summary reads, in the shapes report.campaign writes."""
    rng = random.Random(seed)
    pre = "Q" if wl == "W1" else "W"
    qs = ["%s%d" % (pre, i) for i in range(0, 7)]
    base = {q: (5.0 + 3 * i) for i, q in enumerate(qs)}
    # OpenSearch faster on the last query (more so at the larger tier), about equal on one, ClickHouse faster elsewhere
    fac = {q: (2.0 + 0.3 * i) * scale for i, q in enumerate(qs)}
    fac[qs[-1]] = 0.6 / scale
    fac[qs[-2]] = 1.01
    ser, s2, mq, blk = {}, {}, {}, {}
    for q in qs:
        o, c = _ms(rng, base[q] * fac[q]), _ms(rng, base[q])
        ser[q] = {"os": _sys(o), "ch": _sys(c)}
        s2[q] = {"os": {"rounds": {"1": round(o[0] * 1.3, 3)}}, "ch": {"rounds": {"1": round(c[0] * 1.2, 3)}}}
        om, cm = float(np.median(o)), float(np.median(c))
        r = om / cm
        rd = V["ch"] if r > 1.05 else V["os"] if r < 1 / 1.05 else V["nd"]
        mq[q] = {"os_ms": om, "ch_ms": cm, "geomean": r, "readings": [rd]}
        blk[q] = {"ratio": r, "lo": r * 0.97, "hi": r * 1.03, "threshold": 0.05, "reading": rd}
    unscored = {qs[0]: "a request-path reference"}
    scored = [q for q in qs if q not in unscored and q not in failed]
    titles = {q: "Synthetic query %s" % q for q in qs}
    cats = {q: (["lvl1", "sre"] if i % 2 else ["lvl2", "apm"]) for i, q in enumerate(qs)}
    catscore = {}
    for c_ in ("lvl1", "lvl2", "sre", "apm"):
        xs = [blk[q]["ratio"] for q in scored if c_ in cats[q]]
        if xs:
            catscore[c_] = {"geomean": math.exp(sum(map(math.log, xs)) / len(xs)), "n": len(xs)}
    head = math.exp(sum(math.log(blk[q]["ratio"]) for q in scored) / len(scored))
    rows = int(1e6 * scale * 10)
    doc = {"runs": [{"run_id": run, "record": {"name": camp, "code_hash": code}, "plan": {"name": plan[0], "hash": plan[1]},
                     "scored_ids": [q for q in qs if q not in unscored], "excluded": {"failed": list(failed), "answers": []},
                     "exclusion_reasons": {q: "failed executions (synthetic)" for q in failed},
                     "overall": {"geomean": head, "lo": head * 0.98, "hi": head * 1.02, "n": len(scored)}}],
           "merged": {"queries": mq, "categories": catscore, "overall": {"geomean": head}},
           "tests": {"per_test": {"TC-SER-01": ser, "TC-SER-02": s2,
                                  "TC-ING-01": {"os": {"rounds": {"1": {"rows": rows}}, "mean_rows_per_s": 1e5},
                                                "ch": {"rounds": {"1": {"rows": rows}}, "mean_rows_per_s": 1.2e6}},
                                  "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": rows * 170},
                                                                            "ch_disk": {"total": rows * 90},
                                                                            "parquet": {"total": rows * 60}}}}},
                                  "TC-VAL-01": {"1": {"counts": {"match": len(qs)}, "by_outcome": {"mismatch": []}}}},
                     "gates": {"counts": {"done": 21}},
                     "serial_params": {"warmup": 2, "min_iter": 5, "max_iter": 20, "timeout_s": 60},
                     "cost": {"1": {"sut_usd_per_h": {"os": 5.0, "ch": 3.0}}}},
           "systems": {"datasets": {tier: {}},
                       "versions": {run: {"os_version_number": "9.9.0", "os_service_software": "OS_9_9_SYNTH",
                                          "ch_versions": ["99.1.2"]}},
                       "hardware": {run: {"os": {"domain_config": {"data_nodes": {"count": 3, "instance_type": "x.large"},
                                                                   "masters": {"count": 3, "instance_type": "y.small"},
                                                                   "ebs": {"gb": 100, "iops": 3000, "throughput": 125},
                                                                   "engine_mode": "SYNTH"}},
                                          "ch": {"hosts": [{"instance_type": "z.large"}] * 3,
                                                 "data": {"gb": 100, "iops": 3000, "throughput": 125}},
                                          "clients": [{"instance_type": "c.large"}], "region": "region-1",
                                          "az_id": "az-1"}}},
           "readings": {"headline": {"rounds": {run: {"second": {"overall": head * 1.01}}}}},
           "catalog": {"titles": titles, "categories": cats, "unscored": unscored,
                       "labels": {"lvl1": "Level 1", "lvl2": "Level 2", "sre": "SRE", "apm": "APM"},
                       "order": ["lvl1", "lvl2", "sre", "apm"]},
           "serial_failures": [{"run": run, "round": 1, "query": q, "system": "os", "test": "TC-SER-01", "failed": 2,
                                "total": 20, "kinds": {"timeout": 2}, "http": []} for q in failed],
           "summary": {"version": 1, "runs": {run: {"aa_drift_p90": {"os": 0.07, "ch": 0.02}, "queries": blk}},
                       "examples": {}}}
    if wl == "W2":
        doc["workload"] = {"id": "w2", "note": "synthetic W2"}
    if examples:
        for q in qs:
            bo, bc = '{"rows": [[%d]]}' % len(q), '{"data": [[%d]], "rows": 1}' % len(q)
            doc["summary"]["examples"][q] = {
                "run": run, "literal_key": "k-" + q, "literals": {"t0": "2026-01-01 00:00:00", "load": "r1"},
                "texts": {"os": "source = logs | where id = '%s' | stats count()" % q,
                          "ch": "SELECT count() FROM logs WHERE id = '%s'" % q},
                "outcome": "match", "rule": "exact",
                "sides": {s: {"status": "ok", "http_status": 200, "n_rows": 1, "n_bytes": len(b), "latency_ms": 12.5}
                          for s, b in (("os", bo), ("ch", bc))},
                "raw": {s: {"http_status": 200, "bytes": len(b), "sha256": hashlib.sha256(b.encode()).hexdigest(),
                            "truncated": False, "kept": len(b), "preview": b} for s, b in (("os", bo), ("ch", bc))}}
    d = root / ("%s-%s" % (camp, label))
    d.mkdir(parents=True)
    (d / "campaign-report.json").write_text(json.dumps(doc, indent=1))
    return d


@pytest.fixture
def reports(tmp_path):
    """A W1 campaign (XS, two repeat runs at S, examples in S-A) and a W2 campaign (XS, M) without examples."""
    r = tmp_path / "in"
    return [make_report(r, "camp-w1", "XS", "XS", "W1", "w1xs-r", 1.0, 1),
            make_report(r, "camp-w1", "S-A", "S", "W1", "w1sa-r", 1.4, 2, examples=True, failed=("Q3",)),
            make_report(r, "camp-w1", "S-B", "S", "W1", "w1sb-r", 1.4, 3),
            make_report(r, "camp-w2", "XS", "XS", "W2", "w2xs-r", 1.0, 4, plan=("w2-xs", "b" * 64)),
            make_report(r, "camp-w2", "M", "M", "W2", "w2m-r", 2.0, 5, plan=("w2-m", "c" * 64))]


def test_the_page_covers_both_workloads_and_its_check_finds_no_difference(reports, tmp_path):
    out = tmp_path / "out"
    assert summary.write([str(p) for p in reports], str(out), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    man = json.loads((out / "summary.json").read_text())
    assert man["check"]["differences"] == 0 and man["check"]["values"] > 300
    assert man["campaigns"] == ["camp-w1", "camp-w2"] and man["repeat_groups"] == [["S-A", "S-B"]]
    for sec in ("answer", "overview", "queries", "osfaster", "chfaster", "stats", "other", "setup", "all", "qx"):
        assert 'id="%s"' % sec in page
    assert "<script src" not in page and "http://" not in page and "<link" not in page       # self-contained
    assert '<dialog id="qd"' in page and 'class="ql" href="#qx-Q1"' in page
    assert "0 differences" in page and summary.CHECK_MARK not in page
    for p in reports:                                       # the footer gives every input's SHA-256
        assert hashlib.sha256((p / "campaign-report.json").read_bytes()).hexdigest() in page
    # W1 panels show the texts of the example request; W2 reports carry none: "not recorded"
    assert "SELECT count() FROM logs WHERE id = &#x27;Q1&#x27;" in page
    assert 'data-k="qxnone|W1"' in page
    assert "Probable reason" not in page                    # no run-specific prose


def test_the_check_catches_a_changed_number(reports, tmp_path):
    paths = [str(p) for p in reports]
    page, _ = summary.build(paths)
    assert summarycheck.check(page, paths)["diffs"] == []
    m = re.search(r'(data-k="row\|r0\|Q1"><td>.*?</td><td class="num">)([^<]+)(</td>)', page)
    bad = page[:m.start(2)] + "999.9" + page[m.end(2):]
    diffs = summarycheck.check(bad, paths)["diffs"]
    assert diffs and diffs[0][0] == "row r0 Q1"
    # an input changed after the page was built: the SHA-256 in the footer no longer matches
    f = reports[0] / "campaign-report.json"
    f.write_text(f.read_text() + "\n")
    assert any(d[0] == "inputs" for d in summarycheck.check(page, paths)["diffs"])


def test_a_difference_writes_nothing_and_exits_2(reports, tmp_path, monkeypatch):
    real = summary.build

    def wrong(paths, notes=None, title=None):
        page, man = real(paths, notes, title)
        return page.replace('<span data-k="claim|sto_lo">', '<span data-k="claim|sto_lo">9', 1), man
    monkeypatch.setattr(summary, "build", wrong)
    out = tmp_path / "out"
    assert summary.write([str(p) for p in reports], str(out), log=lambda s: None) == 2
    assert not out.exists()


def test_repeatability_appears_only_with_repeat_runs(reports, tmp_path):
    w2 = [str(p) for p in reports[3:]]
    page, man = summary.build(w2)
    assert man["repeat_groups"] == [] and 'id="stats"' not in page
    # the same tier and plan on another code tree is not a repeat run
    r = tmp_path / "other"
    a = make_report(r, "camp-x", "S-A", "S", "W1", "xa", 1.0, 7, code="aaaa" * 3)
    b = make_report(r, "camp-x", "S-B", "S", "W1", "xb", 1.0, 8, code="bbbb" * 3)
    assert summary.build([str(a), str(b)])[1]["repeat_groups"] == []


def test_notes_are_shown_as_curated(reports, tmp_path):
    n = tmp_path / "notes.md"
    n.write_text("# Notes\n\nA <b>curated</b> paragraph.\n\n- one\n- two\n")
    out = tmp_path / "out"
    assert summary.write([str(p) for p in reports], str(out), notes_path=str(n), log=lambda s: None) == 0
    page = (out / "summary.html").read_text()
    assert "not derived from the data" in page and "A &lt;b&gt;curated&lt;/b&gt; paragraph." in page
    assert "<li>one</li>" in page


def test_cli_builds_and_publishes_for_mission_control(reports, tmp_path, capsys):
    out, home = tmp_path / "out", tmp_path / "home"
    rc = cli.main(["report", "--summary"] + [str(p) for p in reports] +
                  ["--out", str(out), "--publish", "imp-w2", "--home", str(home)])
    assert rc == 0
    inst = home / "www" / "summaries" / "imp-w2"
    assert (inst / "summary.html").read_text() == (out / "summary.html").read_text()
    assert json.loads((inst / "summary.json").read_text())["campaigns"] == ["camp-w1", "camp-w2"]
    with pytest.raises(SystemExit):
        cli.main(["report", "--summary", str(reports[0]), "--out", str(out), "--publish", "Bad Name", "--home", str(home)])


def test_the_merge_step_block_keeps_the_scoring_and_one_example_request():
    runs = [{"run_id": "ra", "path": "/x/ra", "per_query": {
        "Q1": {"ratio": 2.0, "lo": 1.9, "hi": 2.1, "threshold": 0.06, "called": True, "reading": V["ch"],
               "os_median": 20.0, "ch_median": 10.0}}}, {"run_id": "rb", "path": "/x/rb", "per_query": {}}]
    body = "x" * 5000
    evr = [{"run": "ra", "round": 1, "sets": [
        {"test": "TC-VAL-01", "qid": "Q1", "literal_set": 0, "literal_key": "k1", "literals": {"t0": "a"},
         "texts": {"os": "PPL", "ch": "SQL", "source": "stored"}, "outcome": "match", "rule": "exact",
         "os": {"status": "ok", "http_status": 200, "n_rows": 1, "n_bytes": 5000, "latency_ms": 3.0, "error": None},
         "ch": {"status": "ok", "http_status": 200, "n_rows": 1, "n_bytes": 9, "latency_ms": 2.0},
         "raw": {"os": {"http_status": 200, "bytes": 5000, "sha256": "f" * 64, "truncated": False, "kept": 5000,
                        "encoding": "utf-8", "body": body},
                 "ch": {"http_status": 200, "bytes": 9, "sha256": "e" * 64, "encoding": "base64", "body": "AAA"}}},
        {"test": "TC-VAL-01", "qid": "Q2", "literal_set": 0, "texts": {"os": "r", "source": "rendered"}},
        {"test": "TC-VAL-01", "qid": "Q1", "literal_set": 1}]},
        {"run": "rb", "round": 1, "sets": [{"test": "TC-VAL-01", "qid": "Q9", "literal_set": 0}]}]

    class M:
        def __init__(self, p):
            self.p = p

        def scored_result(self, test, s, r):
            assert test == "TC-AA-01" and r == 1
            return {"drift_p90": {"os": 0.1, "ch": 0.02}[s]} if self.p == "/x/ra" else None
    b = summary.block(runs, evr, model_of=M)
    assert b["runs"]["ra"] == {"aa_drift_p90": {"os": 0.1, "ch": 0.02}, "queries": {
        "Q1": {"ratio": 2.0, "lo": 1.9, "hi": 2.1, "threshold": 0.06, "reading": V["ch"]}}}
    assert b["runs"]["rb"] == {"aa_drift_p90": None, "queries": {}}
    assert sorted(b["examples"]) == ["Q1", "Q2"]                   # the first run's round 1, literal set 0 only
    ex = b["examples"]["Q1"]
    assert ex["texts"] == {"os": "PPL", "ch": "SQL"} and len(ex["raw"]["os"]["preview"]) == summary.PREVIEW
    assert ex["raw"]["ch"]["preview"] is None                      # not UTF-8: no body
    assert b["examples"]["Q2"]["texts"] is None                    # rendered again, not as sent: not recorded


class FakeEng:
    def __init__(self, home):
        self.home = Path(home)
        self.spec = types.SimpleNamespace(name="camp-w1", jobs=[])
        self.state, self.events, self.logs, self.saved = {}, [], [], 0

    def event(self, job, kind, text, level="info"):
        self.events.append((kind, text, level))

    def log(self, m):
        self.logs.append(m)

    def save(self, upload=False):
        self.saved += 1


def _eng(tmp_path, reports, monkeypatch):
    eng = FakeEng(tmp_path / "home")
    www = eng.home / "www" / "reports"
    www.mkdir(parents=True)
    import shutil
    for p in reports[:3]:
        shutil.copytree(p, www / p.name)
    gs = {"XS": "camp-w1-XS", "S-A": "camp-w1-S-A", "S-B": "camp-w1-S-B"}
    monkeypatch.setattr(campreport, "groups", lambda e: list(gs))
    monkeypatch.setattr(campreport, "get_rp", lambda e, g=None: {"state": "ready", "dir": gs[g]})
    monkeypatch.setattr(campreport, "due", lambda e, g=None: None)
    return eng


def test_the_engine_builds_the_campaign_summary_beside_its_merged_reports(tmp_path, reports, monkeypatch):
    eng = _eng(tmp_path, reports, monkeypatch)
    rec = campreport.build_summary(eng)
    assert rec["state"] == "ready" and eng.state["campaign_summary"] is rec
    d = eng.home / "www" / "reports" / "camp-w1-summary"
    assert (d / "summary.html").is_file() and json.loads((d / "summary.json").read_text())["check"]["differences"] == 0
    assert [k for k, *_ in eng.events] == ["summary_ready"]


def test_a_summary_failure_never_fails_the_campaign(tmp_path, reports, monkeypatch):
    eng = _eng(tmp_path, reports, monkeypatch)

    def boom(*a, **k):
        raise ValueError("synthetic failure")
    monkeypatch.setattr(summary, "write", boom)
    rec = campreport.build_summary(eng)                # nothing raised
    assert rec["state"] == "failed" and "synthetic failure" in rec["error"]
    assert eng.events[-1][0] == "summary_failed" and any("FAILED" in x for x in eng.logs)
    assert not (eng.home / "www" / "reports" / "camp-w1-summary").exists()
    monkeypatch.setattr(summary, "write", lambda *a, **k: 2)          # the check found a difference
    assert campreport.build_summary(eng)["state"] == "failed"
    # still building or due: no summary yet
    monkeypatch.setattr(campreport, "due", lambda e, g=None: "every job has ended")
    assert campreport.build_summary(eng) is None


def _pub(home, out):
    p = P.Publisher.__new__(P.Publisher)
    p.home, p.root_home, p.out, p.bucket, p.prefix, p._hash, p.key = str(home), str(home), Path(out), None, "data/x/", {}, None
    return p


def test_the_publisher_publishes_the_campaign_summary_and_the_summaries_it_is_in(tmp_path, reports):
    home = tmp_path / "home"
    own = home / "www" / "reports" / "camp-w1-summary"
    assert summary.write([str(p) for p in reports[:3]], str(own), log=lambda s: None) == 0
    assert summary.write([str(p) for p in reports], str(tmp_path / "b"), log=lambda s: None) == 0
    summary.install(str(tmp_path / "b"), str(home), "both")
    pub = _pub(home, tmp_path / "mc")
    camp = {"campaign": "camp-w1"}
    assert pub.publish_summaries(camp) == []
    assert camp["summary"]["html"] == "reports/camp-w1/summary.html" and camp["summary"]["check"]["differences"] == 0
    assert [s["name"] for s in camp["summaries"]] == ["both"]
    assert camp["summaries"][0]["html"] == "reports/camp-w1/summary-both.html"
    assert pub.summaries_listing[0]["campaigns"] == ["camp-w1", "camp-w2"]
    assert (tmp_path / "mc" / "reports" / "summary.html").is_file()
    assert (tmp_path / "mc" / "reports" / "summary-both.html").is_file()
    # the input SHA-256 values are kept (they are named as hashes), so the published page is the built one
    assert (tmp_path / "mc" / "reports" / "summary.html").read_text() == (own / "summary.html").read_text()
    other = {"campaign": "camp-zz"}                        # in no summary, no summary of its own
    pub.publish_summaries(other)
    assert other["summary"] is None and other["summaries"] is None and pub.summaries_listing is None

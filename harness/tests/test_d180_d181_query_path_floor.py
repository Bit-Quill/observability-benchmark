# SPDX-License-Identifier: Apache-2.0
"""D-180: unscored catalog queries and Q0 (100 timestamps of a window); D-181: TC-CAL-02, the query-path floor
(front-end no-op, query-engine no-op, the Q0 pull on one window and on windows of their own), unscored."""
import copy
import json
import os
import shutil

import pytest

from obench import catalog, cli, context, plan, rules
from obench.report import campaign as C
from obench.report import categories as CATS
from obench.report import floor as FL
from obench.report.build import build

PLANS = os.path.join(catalog.REPO_ROOT, "plans")
QUICK = os.path.join(os.path.dirname(__file__), "fixtures", "plans", "p0-quick.yaml")


# ------------------------------------------------------------------------------------------------ catalog
def test_q0_is_in_the_catalog_and_unscored():
    cat = catalog.load()
    q = cat.get("Q0")
    assert not q.scored and cat.unscored("Q0") and not cat.unscored("Q1") and not cat.unscored("nope")
    assert q.window == "10h" and q.data == "logs" and q.level == 1
    assert "| head 100 | fields `@timestamp`" in q.text("os", "ppl")
    assert q.text("cs", "chsql").strip() == q.text("ch", "chsql").strip()
    assert q.equivalence["rule"] == "any_n" and q.equivalence["n"] == 100 and q.equivalence["columns"] == ["@timestamp"]
    assert "Q0" in cat.resolve("all") and cat.scored_only(["Q0", "Q1"]) == ["Q1"]


def test_q0_moves_no_other_query_text():
    """D-94 ranks: every other query keeps the rank it had without Q0, so its texts on a load are unchanged."""
    cat = catalog.load()
    before = copy.copy(cat)
    before.queries = {k: v for k, v in cat.queries.items() if k != "Q0"}
    r0, r1 = context.query_ranks(before), context.query_ranks(cat)
    assert all(r1[q] == r0[q] for q in r0) and r1["Q0"] == max(r1.values())


def test_fixed_sets_mixes_and_p0_queries():
    cat = catalog.load()
    p = plan.load(os.path.join(PLANS, "p0-M.yaml"), cat)
    by = {t.id: t for t in p.tests}
    for t in ("TC-VAL-01", "TC-VAL-02", "TC-SER-02", "TC-SER-01", "TC-SER-04", "TC-CAP-01"):
        assert "Q0" in by[t].queries, t
    for t in ("TC-AA-01", "TC-CAL-01"):
        assert "Q0" not in by[t].queries, t
    assert all("Q0" not in v for v in p.query_sets.values())
    assert all("Q0" not in (m.get("weights") or {}) for m in cat.mixes.values())
    assert [t.id for t in p.tests].index("TC-CAL-02") == [t.id for t in p.tests].index("TC-CAL-01") + 1
    assert by["TC-CAL-02"].rounds == list(range(1, p.rounds + 1)) and by["TC-CAL-02"].systems == ["os", "cs"]


def test_tc_cal_02_only_in_the_p0_plans_right_after_tc_cal_01(tmp_path):
    cat = catalog.load()
    assert "TC-CAL-02" not in [t.id for t in plan.load(os.path.join(PLANS, "headline-T0.yaml"), cat).tests]
    for path in (os.path.join(PLANS, "p0-M.yaml"), QUICK):
        ids = [t.id for t in plan.load(path, cat).tests]
        assert ids.index("TC-CAL-02") == ids.index("TC-CAL-01") + 1, path
    bad = tmp_path / "bad.yaml"
    bad.write_text("schema: obench-plan/1\nextends: %s\ntests:\n  - {id: X-1, type: floor, after: NOPE}\n"
                   % os.path.join(PLANS, "p0-M.yaml"))
    with pytest.raises(plan.PlanError):
        plan.load(str(bad), cat)


# ------------------------------------------------------------------------------------------------ rule
def test_any_n_window_check():
    eq = {"rule": "any_n", "n": 2, "columns": ["@timestamp"], "window_column": "@timestamp",
          "window_start": "2026-01-07 14:00:00", "window_end": "2026-01-08 00:00:00"}
    cols = ["@timestamp"]
    ok = [["2026-01-07 14:00:00"], ["2026-01-07 23:59:59.999"]]
    v = rules.compare(eq, {"columns": cols, "rows": ok}, {"columns": cols, "rows": ok}, pred={"count": 5})
    assert v["outcome"] == "match", v
    late = [["2026-01-07 14:00:00"], ["2026-01-08 00:00:00.000"]]
    v = rules.compare(eq, {"columns": cols, "rows": ok}, {"columns": cols, "rows": late}, pred={"count": 5})
    assert v["outcome"] == "mismatch" and "outside the window" in v["reason"]
    assert rules.window_check({"rule": "any_n"}, cols, [("os", late)]) is None


# ------------------------------------------------------------------------------------------------ scores
def _run(rid, pq, scored=None):
    return {"run_id": rid, "per_query": {q: {"ratio": r} for q, r in pq.items()}, "scored_ids": scored, "ingest": {}}


def test_geomean_and_categories_identical_with_and_without_q0():
    a = {"Q1": 2.0, "Q2": 1.0, "Q3": 4.0, "Q7": 0.5}
    with_q0 = [_run("a", dict(a, Q0=9.0), ["Q0", "Q1", "Q2", "Q3", "Q7"]), _run("b", dict(a, Q0=0.1), None)]
    without = [_run("a", a, ["Q1", "Q2", "Q3", "Q7"]), _run("b", a, None)]
    m1, m0 = C.merge(with_q0), C.merge(without)
    assert m1["overall"] == m0["overall"] and m1["categories"] == m0["categories"]
    assert m1["common"]["ids"] == m0["common"]["ids"] and "Q0" not in m1["common"]["ids"]
    assert "Q0" in m1["queries"] and not m1["queries"]["Q0"]["common"]
    assert CATS.scores(lambda ids: ids, ["Q0", "Q1"]) == CATS.scores(lambda ids: ids, ["Q1"])


# ------------------------------------------------------------------------------------------------ fake run
@pytest.fixture(scope="module")
def floor_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("qpf"))
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-CAL-02,TC-SER-01,TC-VAL-01", "--env", "fake", "--runs", runs, "--run-id", "qpf1"]) == 0
    return os.path.join(runs, "qpf1")


def _result(run, unit):
    d = os.path.join(run, unit)
    a = sorted(x for x in os.listdir(d) if x.startswith("a"))[-1]
    return json.load(open(os.path.join(d, a, "result.json")))


def test_tc_cal_02_measures_every_kind_and_checks_every_answer(floor_run):
    for s in ("os", "cs"):
        r = _result(floor_run, "r1-TC-CAL-02-%s" % s)
        k = r["kinds"]
        assert k["frontend"]["n"] == 100 and k["engine"]["n"] == 100, k
        assert k["pull_same"]["n"] == 10 and k["pull_same"]["window"] == ["2026-01-07 14:00:00", "2026-01-08 00:00:00"]
        assert k["pull_unique"]["n"] == 100 and r["checks"]["pull_unique"] == {
            "checked": 100, "failed": 0, "failures": [], "rule": r["checks"]["pull_unique"]["rule"]}
        assert r["checks"]["pull_same"]["failed"] == 0 and r["status"] == "ok" and r["unscored"]
        assert r["differences"]["engine_minus_frontend_p50_ms"] is not None
        assert FL.line(r).endswith("(unscored)")


def test_windows_are_distinct_inside_the_data_and_off_the_d94_grid():
    cat = catalog.load()
    rc = type("R", (), {})()
    rc.params, rc.dataset_start, rc.dataset_end = cat.params, 1767225600, 1767830400
    from obench.drivers.floor import windows
    w = windows(rc, cat.get("Q0"), 1000)
    assert len(set(w)) == 1000 and all(rc.dataset_start <= a < b <= rc.dataset_end and b - a == 36000 for a, b in w)
    assert all((rc.dataset_end - b) % 36000 >= 900 for _, b in w)


def test_reports_show_q0_unscored_and_the_floor(floor_run, tmp_path):
    out = tmp_path / "rep"
    build(floor_run, str(out))
    html = (out / "index.html").read_text()
    assert "Query-path floor (TC-CAL-02, unscored)" in html and "2 - 1: entering the query engine" in html
    assert ">unscored</span>" in html and "no tie-rule reading (unscored)" in html
    rep = json.load(open(out / "report.json"))
    assert "Q0" in rep["per_query"]


def test_round_scores_do_not_change_with_q0(floor_run, tmp_path):
    """The round report's overall and category scores are the same when Q0's results are removed from the run."""
    bare = tmp_path / "bare"
    shutil.copytree(floor_run, bare)
    for root, _, files in os.walk(bare):
        for f in files:
            p = os.path.join(root, f)
            if f == "result.json" and "-TC-SER-01-" in p:
                d = json.load(open(p))
                d.get("queries", {}).pop("Q0", None)
                json.dump(d, open(p, "w"))
            if f == "validation.json":
                d = json.load(open(p))
                d.get("summary", {}).pop("Q0", None)
                d["entries"] = [e for e in d.get("entries") or [] if e.get("qid") != "Q0"]
                json.dump(d, open(p, "w"))
    a, b = tmp_path / "a", tmp_path / "b"
    build(floor_run, str(a))
    build(str(bare), str(b))
    ra, rb = json.load(open(a / "report.json")), json.load(open(b / "report.json"))
    assert ra["overall"] == rb["overall"] and ra["categories"] == rb["categories"]
    assert "Q0" in ra["per_query"] and "Q0" not in rb["per_query"]


def test_campaign_section_and_json():
    res = {("os", 1): {"kinds": {"frontend": {"p50": 1.5, "n": 10, "errors": 0}, "engine": {"p50": 2.0, "n": 10},
                                 "pull_same": {"skipped": "not planned"}, "pull_unique": {"p50": 4.0, "n": 10}},
                       "differences": {"engine_minus_frontend_p50_ms": 0.5, "pull_unique_minus_engine_p50_ms": 2.0},
                       "checks": {"pull_unique": {"checked": 10, "failed": 0}}},
           ("ch", 1): {"kinds": {"frontend": {"p50": 1.4, "n": 10}, "engine": {"p50": 1.4, "n": 10}},
                       "differences": {"engine_minus_frontend_p50_ms": 0.0}}}
    html = FL.section(res, {"os": "OS-OPT", "ch": "CH"})
    assert "skipped: not planned" in html and "+0.50 ms" in html and "10 of 10 answers passed" in html
    js = FL.summary(res)
    assert js["os"]["p50"]["engine"] == 2.0 and js["os"]["differences"]["pull_unique_minus_engine_p50_ms"] == 2.0


# ------------------------------------------------------------------------------------------------ with D-179
def test_merge_failures_and_the_floor_render_together_in_both_views(tmp_path, monkeypatch):
    """The synthetic campaign of test_report_concise with round 1's OS-OPT merges failed (D-179) and a TC-CAL-02 unit
    per round and system: the full report and the concise view each carry the merge section and the floor, the floor's
    OS-OPT figures of round 1 carry the merge marker (kind 3 reads the merged index), and the JSON has both."""
    import re

    import test_report_viz
    from test_d179_merges_reported import _with_merges
    from test_report_concise import _build
    _with_merges(monkeypatch)
    prev = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        prev(run, name, res, status, typ)
        m = re.match(r"^r(\d+)-TC-SER-02-(os|ch)$", name)
        if m:
            k = {"frontend": {"p50": 1.5, "p90": 1.8, "p99": 2.5, "n": 10, "errors": 0},
                 "engine": {"p50": 9.5 if m.group(2) == "os" else 1.5, "p90": 11.0, "p99": 14.0, "n": 10, "errors": 0},
                 "pull_same": {"p50": 20.0, "p90": 22.0, "p99": 25.0, "n": 10, "errors": 0},
                 "pull_unique": {"p50": 21.0, "p90": 23.0, "p99": 26.0, "n": 10, "errors": 0}}
            prev(run, "r%s-TC-CAL-02-%s" % m.groups(), {
                "kinds": k, "checks": {"pull_same": {"checked": 10, "failed": 0}, "pull_unique": {"checked": 10,
                                                                                                  "failed": 0}},
                "differences": {"engine_minus_frontend_p50_ms": k["engine"]["p50"] - 1.5,
                                "pull_unique_minus_engine_p50_ms": 21.0 - k["engine"]["p50"],
                                "pull_same_minus_engine_p50_ms": 20.0 - k["engine"]["p50"]}, "unscored": True},
                status, "floor")
    monkeypatch.setattr(test_report_viz, "unit", unit)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    assert list(doc["tests"]["merge_failures"]) == ["1"]
    assert doc["tests"]["per_test"]["TC-CAL-02"]["os"]["differences"]["engine_minus_frontend_p50_ms"] == 8.0
    i = full.index('id="test-TC-CAL-02"')
    j = full.find('id="test-', i + 10)
    blk = full[i:j]
    assert "2 - 1: entering the query engine" in blk and "+8.00 ms" in blk and "10 of 10 answers passed" in blk
    assert "[merges failed" in blk and 'id="merge-failures"' in full
    assert 'id="merge-failures"' in page and "unscored; p50 cost of entering the query engine" in page

# SPDX-License-Identifier: Apache-2.0
"""D-363: both views of a W2 report list each W2 query with its title, level, facts, the catalog's templates and the
texts the runs sent (stored by TC-VAL-01, D-121), and each W2 query id opens its entry; a W1 report is unchanged."""
from html import escape

from obench import catalog
from obench.report import concise
from obench.report import explain as X

PPL = ("source = obench-w2-r1 | where timestamp >= '2025-12-31 00:00:00' and timestamp < '2026-01-08 23:59:59' and "
       "trace_id = 'abc' | stats count() as n")
SQL = ("SELECT count() AS n FROM w2_logs WHERE timestamp >= '2025-12-31 00:00:00' AND timestamp < "
       "'2026-01-08 23:59:59' AND trace_id = 'abc'")
LIT = {"t0": "2025-12-31 00:00:00", "t1": "2026-01-08 23:59:59", "trace_id": "abc", "window": "all",
       "w2_database": "obench_r1_w2", "clickstack_database": "obench_r1_cs", "load": "r1"}


def _rounds():
    def st(ls, rnd, ppl, src="stored"):
        return {"qid": "W01", "round": rnd, "literal_set": ls, "literals": dict(LIT, trace_id="abc" if ls == 0 else "t%d" % ls),
                "texts": {"source": src, "os": ppl, "ch": SQL}}
    return [{"round": 2, "sets": [st(0, 2, "r2")]},
            {"round": 1, "sets": [st(1, 1, "r1s1"), st(0, 1, PPL), st(0, 1, "rendered", src="rendered")]}]


def test_sent_texts_take_the_first_stored_set():
    s = X.sent_texts(_rounds())["W01"]
    assert (s["round"], s["literal_set"], s["os"], s["ch"]) == (1, 0, PPL, SQL)
    assert X.sent_texts([{"sets": [{"qid": "W02", "texts": {"source": "rendered", "os": "x"}}]}]) == {}


def test_workload_appendix_records():
    wa = X.workload_appendix({"tests": {"TC-SER-01": {}}, "queries": {"Q1": {}}}, "w2", X.sent_texts(_rounds()))
    cat = catalog.load_for("w2")
    assert list(wa["queries"]) == cat.ids() and len(wa["queries"]) == 19 and wa["tests"] == {"TC-SER-01": {}}
    r = wa["queries"]["W01"]
    assert r["workload"] == "w2" and r["title"] == cat.queries["W01"].title and r["level"] == 1
    assert r["template"]["ppl"] == cat.queries["W01"].text("os", "ppl")
    assert r["template"]["clickstack_sql"] == r["template"]["clickhouse_sql"] == cat.queries["W01"].text("ch", "chsql")
    assert r["rendered"]["ppl"] == PPL and r["rendered"]["clickstack_sql"] == SQL
    assert r["rendered"]["clickstack_database"] == "obench_r1_w2"
    assert r["rendered"]["literals"] == {"t0": LIT["t0"], "t1": LIT["t1"], "trace_id": "abc", "window": "all"}
    f = dict(r["facts"])
    assert f["Level"].startswith("level 1: ") and "queries/w2/queries.yaml" in f["File"]
    assert wa["queries"]["W02"]["rendered"] == {} and wa["queries"]["W02"]["template"]["ppl"]


def test_concise_lists_the_w2_texts():
    wa = X.workload_appendix({"queries": {}}, "w2", X.sent_texts(_rounds()))
    wa["queries"]["Q1"] = {"title": "a W1 query"}
    doc = {"workload": {"id": "w2"}, "merged": {"queries": {"W01": {"geomean": 0.5, "os_ms": 30.0, "ch_ms": 60.0}},
                                                "common": {"ids": ["W01"]}}}
    rows = concise.query_rows(doc, wa)
    assert [r["id"] for r in rows][:2] == ["W01", "W02"] and "Q1" not in {r["id"] for r in rows}
    w01 = rows[0]
    h = concise.query_entry(w01, set())
    assert "(not sent)" not in h and "trace_id = &#x27;abc&#x27;" in h and "obench_r1_w2" in h
    assert "query outside the catalog" not in h and catalog.load_for("w2").levels[1] in h
    assert "(not sent)" in concise.query_entry(rows[1], set())       # W02: no run stored its text here
    w1 = concise.query_rows({"merged": {"queries": {}}}, {"queries": {"Q1": {"title": "t", "level": 1}}})
    assert [r["id"] for r in w1] == ["Q1"] and w1[0]["level_label"] == ""


def test_full_report_links_and_explains_w2_queries():
    doc = {"workload": {"id": "w2"}, "tests": {"gates": {"units": []}}}
    ex = X.Explainer(catalog.REPO_ROOT, doc, {"sent_texts": X.sent_texts(_rounds())},
                     wa={"queries": {"Q1": {}}, "tests": {}, "test_purpose": {}, "gate_meaning": {}})
    assert "Q1" not in ex.wa["queries"] and ex.keys.get("W01") == "query" and ex.keys.get("W19") == "query"
    assert '<a class="xref" href="#ex-W01">W01</a>' in ex.linkify("<p>W01</p>")
    e = ex.e_query("W01")
    assert escape(PPL) in e and escape(SQL) in e and "database obench_r1_w2" in e
    assert "plan-local" not in e and "query, level 1, Search / investigation, SRE / on-call" in e
    w1 = X.Explainer(catalog.REPO_ROOT, {"tests": {"gates": {"units": []}}}, {},
                     wa={"queries": {"Q1": {}}, "tests": {}, "test_purpose": {}, "gate_meaning": {}})
    assert list(w1.wa["queries"]) == ["Q1"] and "W01" not in w1.keys

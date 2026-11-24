# SPDX-License-Identifier: Apache-2.0
"""Query explanations (catalog field `explain`): for every validation outcome other than match that occurred in
TC-VAL-01 or TC-VAL-02, the full merged report (index.html) and the concise view (concise.html) show the catalog's
text next to the verdict, with the run's own numbers; a query whose sets all match shows none. Synthetic values only."""
import json
import re

from obench import catalog
from obench.report import concise as C
from obench.report import evidence as rev

import test_report_concise as TC


def _set(qid, outcome, test="TC-VAL-01", n=0, details=None, record=None):
    return {"test": test, "qid": qid, "literal_set": n, "outcome": outcome, "details": details or {},
            "record": record or {}}


Q9_DIFF = {"columns": ["span_count", "trace_id"],
           "differing": [{"at": "row 1", "os": [85, "aa"], "ch": [169, "bb"], "columns": ["span_count"]}]}


def test_catalog_explanations_with_the_runs_numbers_only_for_outcomes_that_occurred():
    cat = catalog.load()
    for q in ("Q9", "Q25", "Q36", "Q18", "Q19", "Q20", "Q21", "Q22", "Q23", "Q24", "Q38", "Q43", "Q27"):
        assert (cat.get(q).meta.get("explain") or {}), q
    assert set(cat.get("Q9").meta["explain"]) == {"mismatch"} and set(cat.get("Q25").meta["explain"]) == {"error"}
    rounds = [{"sets": [_set("Q9", "mismatch", record=Q9_DIFF), _set("Q9", "mismatch", "TC-VAL-02", 1),
                        _set("Q19", "approx", details={"groups": 119, "worst_rel_err": {"os": 0.0888, "ch": 0.0592}}),
                        _set("Q19", "match", "TC-VAL-02"), _set("Q25", "error"), _set("Q1", "match"),
                        _set("Q20", "match")]}]
    ex = rev.explanations(rounds, cat)
    assert set(ex) == {"Q9", "Q19", "Q25"}             # Q1 and Q20 matched: nothing shown
    (o, t), = ex["Q9"]
    assert o == "mismatch" and "plugins.query.buckets" in t and "85 spans on OS-OPT" in t and "169" in t
    assert "{" not in t and "[[" not in t
    (o, t), = ex["Q19"]
    assert o == "approx" and "t-digest" in t and "8.88%" in t and "5.92%" in t and "119 compared groups" in t
    assert ex["Q25"][0][0] == "error" and "MATCH_PHRASE is not supported as a scalar function" in ex["Q25"][0][1]
    # a placeholder without a value leaves out its optional part, never a raw brace
    t = rev.fill_explain("A[[ (top {os:span_count})]].", [_set("Q9", "mismatch")], 1)
    assert t == "A."
    pq = rev.per_query([dict(r, run="r", round=1, summary={}) for r in [{
        "sets": [dict(x, rule="exact", g13={}, record=x["record"]) for x in rounds[0]["sets"]]}]])
    html = rev.table_html(pq, {}, lambda q: q, ex)
    row = lambda q: re.search(r"<tr><td>%s</td>.*?</tr>" % q, html, re.S).group(0)  # noqa: E731
    assert 'class="xpl"' in row("Q9") and "plugins.query.buckets" in row("Q9")
    assert 'class="xpl"' not in row("Q1") and 'class="xpl"' not in row("Q20")


# the Q25 text a run before D-292 sent (match_phrase inside eval): its HTTP 400 explanation is shown
Q25_BEFORE = ("source = obench-logs-r1 | where `@timestamp` >= '2026-01-01 00:00:00' | eval is_error = "
              "IF(match_phrase(body, '\"level\":\"ERROR\"'), 1, 0) | stats count() as total")


def _val_unit(run, rnd):
    """A TC-VAL-01 unit with one mismatch (Q9), one approx (Q19), one error (Q25) and one match (Q1)."""
    name = "r%d-TC-VAL-01-both" % rnd
    d = run / name / "a1"
    d.mkdir(parents=True)
    (run / name / "manifest.json").write_text(json.dumps({"attempts": [{
        "attempt": 1, "status": "done", "gates_failed": [], "started": "2026-01-01T00:00:00Z",
        "ended": "2026-01-01T00:10:00Z"}], "current": 1, "unit": name}))
    (d / "manifest.json").write_text(json.dumps({"type": "validation", "test": "TC-VAL-01", "params": {}}))
    side = {"status": "ok", "n_rows": 1, "error": None, "http_status": 200, "latency_ms": 5.0}

    def e(q, o, details=None, check=None, ch_err=False, os_text="source=x"):
        return {"qid": q, "literal_set": 0, "literal_key": "k-" + q, "literals": {"t0": "2026-01-01 00:00:00"},
                "rule": "exact", "outcome": o, "reason": "row 0 differs" if o == "mismatch" else "",
                "details": details or {}, "g13": {"status": "pass"}, "texts": {"os": os_text, "ch": "SELECT 1"},
                "os": dict(side, status="error", error="MATCH_PHRASE is not supported") if ch_err else side,
                "ch": side, "check": check or {}}
    ents = [e("Q9", "mismatch", check=Q9_DIFF),
            e("Q19", "approx", {"groups": 7, "worst_rel_err": {"os": 0.03, "ch": 0.01}}),
            e("Q25", "error", ch_err=True, os_text=Q25_BEFORE), e("Q1", "match")]
    summ = {q: {"outcome": o, "scored": o in ("match", "approx")} for q, o in
            (("Q9", "mismatch"), ("Q19", "approx"), ("Q25", "error"), ("Q1", "match"))}
    (d / "validation.json").write_text(json.dumps({"ch_system": "ch", "entries": ents, "summary": summ}))
    (d / "result.json").write_text(json.dumps({"counts": {}, "status": "ok"}))


def test_explanations_render_in_the_full_report_and_the_concise_view(tmp_path, monkeypatch):
    orig = TC.main_run

    def with_val(tmp, rid, rnd, k):
        r = orig(tmp, rid, rnd, k)
        _val_unit(r[0], rnd)
        return r
    monkeypatch.setattr(TC, "main_run", with_val)
    out = TC._build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / C.FILE).read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    notes = doc["validation_notes"]
    assert set(notes) == {"Q9", "Q19", "Q25"} and [n["outcome"] for n in notes["Q9"]] == ["mismatch"]
    for html in (full, page):
        assert "plugins.query.buckets" in html and "85 spans on OS-OPT" in html     # Q9, with the run's numbers
        assert "t-digest" in html and "3.00%" in html                               # Q19 approx
        assert "MATCH_PHRASE is not supported as a scalar function" in html          # Q25 error
    # the concise view: under the query in the latency table and in its Appendix 2 entry; nothing for Q1 (match)
    lat = re.search(r'<tr id="lat-Q9".*?</tr>', page, re.S).group(0)
    assert 'class="xpl"' in lat and "plugins.query.buckets" in lat
    ent = re.search(r'<section class="xe cq" id="q-Q19".*?</section>', page, re.S).group(0)
    assert 'class="xpl"' in ent and "t-digest" in ent
    assert 'class="xpl"' not in re.search(r'<tr id="lat-Q1".*?</tr>', page, re.S).group(0)
    assert 'class="xpl"' not in re.search(r'<section class="xe cq" id="q-Q1".*?</section>', page, re.S).group(0)
    # the full report: next to the verdict in the answer validation table, not for Q1
    tbl = full[full.index("<h3>Answer validation per query"):]
    tbl = tbl[:tbl.index("</table>")]
    q9 = re.search(r'<tr><td>(?:(?!</tr>).)*?Q9(?:(?!</tr>).)*</tr>', tbl, re.S).group(0)
    assert 'class="xpl"' in q9
    q1 = re.search(r'<tr><td>(?:(?!</tr>).)*?>Q1<(?:(?!</tr>).)*</tr>', tbl, re.S).group(0)
    assert 'class="xpl"' not in q1

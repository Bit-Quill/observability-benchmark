# SPDX-License-Identifier: Apache-2.0
"""D-250: the PPL distinct counts of Q18, Q20, Q22, Q23 and Q43 are distinct_count_approx, ClickHouse keeps uniq, so
both engines use their approximate function; the exact reference stays uniqExact; the explanations say both are
approximate and state what the run's records show per engine; a report of runs that sent the earlier PPL form (dc /
distinct_count) shows that form, keeps its scores and never pools the two forms."""
from pathlib import Path

import yaml

from obench import catalog, render
from obench.report import explain, textcheck
from obench.report.evidence import exactness, fill_explain

ROOT = Path(__file__).resolve().parents[2]
D250 = ("Q18", "Q20", "Q22", "Q23", "Q43")


def _qs():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    return {q["id"]: q for q in d["queries"]}


def test_the_five_queries_use_the_approximate_function_on_both_engines():
    cat = catalog.load()
    for q in D250:
        ppl = cat.get(q).text("os", "ppl")
        assert "distinct_count_approx(" in ppl and "dc(" not in ppl and "distinct_count(" not in ppl, q
        for s in ("ch", "cs"):
            t = cat.get(q).text(s, "chsql")
            assert "uniq(" in t and "DISTINCT" not in t.upper(), (q, s)
        assert cat.get(q).meta.get("translation") == "provisional", q
        ref = render.exact_reference(cat.get(q).text("cs", "chsql"))
        assert "uniqExact(" in ref and "uniq(" not in ref, q
    others = [q for q in cat.ids() if q not in D250 and "distinct_count_approx(" in (cat.get(q).text("os", "ppl") or "")]
    assert others == []


def _sets(errs):
    return [{"details": {"worst_rel_err": {"os": a, "ch": b}}} for a, b in errs]


def test_exactness_says_equal_or_the_largest_difference():
    s = _sets([(0.0, 0.0091), (0.0, 0.0), (0.0, 0.003)])
    assert exactness(s, "os") == "equalled the exact count in all 3 literal sets"
    assert exactness(s, "ch") == "differed from the exact count by up to 0.91% in 2 of 3 literal sets"
    assert exactness([{"details": {}}], "os") is None


def test_the_texts_say_both_are_approximate_and_give_the_records():
    qs = _qs()
    both = ("OpenSearch's (HyperLogLog++, as the PPL documentation states) and ClickHouse `uniq` (its own adaptive "
            "sampling)")
    s37 = _sets([(0.0214, 0.0091)] + [(0.0, 0.0)] * 14)
    s39 = _sets([(0.0, 0.0091)] + [(0.0, 0.0)] * 14)
    for q in D250:
        for kind in ("approx", "mismatch"):
            tx = qs[q]["explain"].get(kind)
            if tx is None:
                continue
            assert both in tx and "approximate too" not in tx, (q, kind)
            a = fill_explain(tx, s37, 15, "OS 3.7", all_sets=s37)
            assert "OS 3.7 differed from the exact count by up to 2.14% in 1 of 15 literal sets" in a, q
            assert "CH differed from the exact count by up to 0.91% in 1 of 15 literal sets" in a, q
            b = fill_explain(tx, s39, 15, "OS 3.9", all_sets=s39)
            assert "OS 3.9 equalled the exact count in all 15 literal sets" in b, q
            assert "{" not in a + b and "[[" not in a + b, q


WA = {"queries": {"Q20": {"template": {"ppl": "stats distinct_count_approx(trace_id) as traces",
                                       "clickstack_sql": "uniq(TraceId)", "opensearch_sql": "COUNT(DISTINCT trace_id)"},
                          "rendered": {"ppl": "source=obench-spans-r1 | stats distinct_count_approx(trace_id)"}},
                  "Q7": {"template": {"ppl": "stats count() as n"}}}}


def test_a_report_of_runs_that_sent_the_earlier_ppl_form_shows_it():
    got = explain.as_run(WA, {"Q20": "source=obench-spans-r1 | stats distinct_count(trace_id) as traces",
                              "Q7": "stats count() as n"})
    q = got["queries"]["Q20"]
    assert q["template"]["ppl"] == "stats distinct_count(trace_id) as traces"
    assert q["rendered"]["ppl"] == "source=obench-spans-r1 | stats distinct_count(trace_id)"
    assert q["template"]["clickstack_sql"] == "uniq(TraceId)" and q["template"]["opensearch_sql"] == \
        "COUNT(DISTINCT trace_id)"
    assert got["queries"]["Q7"] == WA["queries"]["Q7"]
    assert WA["queries"]["Q20"]["template"]["ppl"].startswith("stats distinct_count_approx(")     # not mutated
    dc = explain.as_run(WA, {"Q20": "source=x | stats dc(trace_id) as traces"})
    assert dc["queries"]["Q20"]["template"]["ppl"] == "stats dc(trace_id) as traces"
    assert explain.as_run(WA, {"Q20": "source=x | stats distinct_count_approx(trace_id)"}) is WA
    assert explain.as_run(WA, None) is WA


def test_ran_texts_takes_the_stored_ppl_texts():
    rounds = [{"sets": [{"qid": "Q20", "texts": {"source": "stored", "os": "stats distinct_count(trace_id)"}},
                        {"qid": "Q18", "texts": {"source": "rendered", "os": "stats dc(x)"}}]}]
    assert explain.ran_texts(rounds) == {"Q20": "stats distinct_count(trace_id)"}


def test_a_round_that_ran_the_earlier_form_keeps_its_scores_and_two_forms_are_not_pooled():
    cat = catalog.load()
    for qid, old in (("Q20", "distinct_count("), ("Q18", "dc(")):
        q = cat.get(qid)
        lit = {"t0": "2026-01-07 22:56:43", "t1": "2026-01-07 23:56:44"}
        names = {"os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}       # not recorded literals
        now = render.expand(q.text("os", "ppl"), dict(lit, **names), q.macros).strip()
        before = now.replace("distinct_count_approx(", old)
        assert old in before and "distinct_count_approx(" not in before

        def val(t):
            return {"entries": [{"qid": qid, "literals": lit, "ch_system": "cs", "texts": {"os": t}}]}
        assert textcheck.changed(cat, val(now)) == {}, qid
        assert textcheck.changed(cat, val(before)) == {}, qid               # its own text, as it ran before D-250
        assert qid in textcheck.changed(cat, val(now.replace("distinct_count_approx(", "count(")))
        assert textcheck.form(before) == "D-250" and textcheck.form(now) is None
        assert textcheck.touched(before) and textcheck.touched(now) and not textcheck.touched("stats count()")
    assert textcheck.form("stats distinct_count(x)", side="ch") is None          # the revision is the PPL side's
    assert textcheck.mixed([{"Q20": {"D-250"}}, {"Q20": {"D-250"}}]) == {}
    m = textcheck.mixed([{"Q20": {"D-250"}}, {"Q20": {"current"}}])
    assert "not pooled" in m["Q20"] and "dc / distinct_count before D-250" in m["Q20"]

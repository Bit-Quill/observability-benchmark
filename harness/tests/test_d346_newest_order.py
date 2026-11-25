# SPDX-License-Identifier: Apache-2.0
"""D-346: the ClickHouse texts of Q2, Q6, Q27 and Q28 order by (toStartOfFiveMinutes(Timestamp), Timestamp) DESC and
Q4's by the same tuple ascending, as Q32 does since D-293 and as ClickStack's search orders by default; nothing else
of the texts changed; a run before the change keeps its own text and measurements (no D-147 change), its rounds are
not pooled with the new form, both report views say which text the runs sent, and a comparison of campaigns that sent
different texts leaves the query out of its common set with the row marked."""
import copy
import re
from pathlib import Path

import yaml

from obench import catalog, render
from obench.report import compare as C
from obench.report import explain, textcheck

ROOT = Path(__file__).resolve().parents[2]
DESC = ("Q2", "Q6", "Q27", "Q28")
ALL = DESC + ("Q4",)
TUPLE = "ORDER BY (toStartOfFiveMinutes(Timestamp), Timestamp)"
LIT = {"t0": "2026-01-07 00:00:00", "t1": "2026-01-08 00:00:00", "err_service": "checkout", "phrase": "a b",
       "trace_id": "0123456789abcdef0123456789abcdef", "os_logs": "obench-logs-r1", "os_spans": "obench-spans-r1"}


def _qs():
    d = yaml.safe_load(open(ROOT / "queries" / "catalog" / "queries.yaml"))
    return {q["id"]: q for q in d["queries"]}


def _old(text: str, qid: str) -> str:
    """The text as runs before D-346 sent it."""
    if qid == "Q4":
        return text.replace(TUPLE + " LIMIT", "ORDER BY Timestamp LIMIT")
    return text.replace(TUPLE + " DESC LIMIT", "ORDER BY Timestamp DESC LIMIT")


def test_only_the_order_changed_and_both_texts_carry_it():
    qs, cat = _qs(), catalog.load()
    for q in ALL:
        ex, cs = qs[q]["clickhouse_sql"], cat.get(q).text("cs", "chsql")
        want = TUPLE + (" LIMIT" if q == "Q4" else " DESC LIMIT")
        assert ex.count(want) == 1 and cs.count(want) == 1, q
        assert "ORDER BY Timestamp" not in ex and "ORDER BY Timestamp" not in cs, q
        old = _old(ex, q)
        assert old != ex and textcheck.as_earlier(q, ex, "ch", "D-346") == old, q     # the order is all that changed
        assert textcheck.as_earlier(q, cs, "ch", "D-346") == _old(cs, q), q
        assert qs[q]["source_notes"][-1].startswith("Changed (D-346): "), q
        assert "(D-346)" in qs[q]["report_note"] and "runs before D-346 sent" in qs[q]["report_note"], q
        assert "sort -" in qs[q]["ppl"] or "sort `@timestamp`" in qs[q]["ppl"] or "sort @timestamp" in qs[q]["ppl"], q
    # the PPL texts, rules and every other query's ClickHouse text are unchanged
    for q in qs:
        if q not in ALL + ("Q32",):
            assert TUPLE not in (qs[q].get("clickhouse_sql") or ""), q


def test_the_tuple_order_is_the_timestamp_order():
    """The bucket rises with Timestamp, so (bucket, Timestamp) sorts as Timestamp in either direction."""
    import datetime as dt
    base = dt.datetime(2026, 1, 7, 23, 0, 0)
    ts = [base + dt.timedelta(seconds=s, microseconds=u) for s, u in
          ((0, 0), (299, 999), (300, 0), (301, 5), (59, 1), (600, 0), (599, 999999), (300, 0), (1, 1))]

    def bucket(x):
        return x.replace(minute=x.minute - x.minute % 5, second=0, microsecond=0)
    for rev in (True, False):
        assert sorted(ts, key=lambda x: (bucket(x), x), reverse=rev) == sorted(ts, reverse=rev)


def test_a_run_before_the_change_keeps_its_own_text():
    cat = catalog.load()
    for q in ALL:
        cur = render.expand(cat.get(q).text("cs", "chsql"), LIT, cat.get(q).macros).strip()
        old = _old(cur, q)
        assert textcheck.ch_form(q, old) == "D-346" and textcheck.ch_form(q, cur) == "current", q
        assert textcheck.earlier(q, old, "ch") == "D-346" and textcheck.earlier(q, cur, "ch") is None, q
        e = {"qid": q, "texts": {"ch": old}, "literals": LIT, "ch_system": "cs"}
        assert textcheck.changed(cat, {"entries": [e]}) == {}, q            # no D-147 change: its own text
        assert textcheck.entry_forms(e) == {"ch:D-346"}, q
    assert textcheck.ch_form("Q5", "ORDER BY Timestamp DESC LIMIT 100") is None          # no revision of Q5
    assert textcheck.CH_TEXT_DECISION["Q28"] == "D-346" and textcheck.CH_TEXT_DECISION["Q32"] == "D-293"


def test_rounds_of_the_two_forms_are_not_pooled_and_the_views_say_which_text_ran():
    why = textcheck.mixed([{"Q6": {"ch:D-346"}}, {"Q6": {"ch:current"}}])["Q6"]
    assert "ORDER BY Timestamp before D-346" in why and "the sort key's order" in why and why.endswith("not pooled")
    assert textcheck.mixed([{"Q30": {"ch:D-293"}}, {"Q30": {"ch:current"}}])["Q30"].count("Body ILIKE") == 1
    assert explain.ch_sent("Q28", ("D-346",)) == ("These runs sent the earlier ClickHouse text, ORDER BY Timestamp DESC "
                                                  "(before D-346).")
    assert explain.ch_sent("Q4", ("current",)) == "These runs sent ORDER BY (toStartOfFiveMinutes(Timestamp), " \
                                                  "Timestamp) (D-346)."
    assert "not pooled" in explain.ch_sent("Q2", ("D-346", "current"))
    assert explain.ch_sent("Q30", ("D-293",)).endswith("(before D-293).") and explain.ch_sent("Q5", ("D-346",)) is None


def test_the_comparison_reads_the_forms_by_revision():
    pre = C.ch_text_forms({"ch_text_forms": {"Q30": ["current"], "Q32": ["current"]}})       # built before D-346
    assert pre["Q30"] == ["current"] and all(pre[q] == ["D-346"] for q in ALL)
    now = {"ch_text_forms": {"Q30": ["current"], "Q32": ["current"], "Q6": ["current"]},
           "ch_text_decisions": ["D-293", "D-346"]}
    assert C.ch_text_forms(now) == {"Q30": ["current"], "Q32": ["current"], "Q6": ["current"]}
    d = C.ch_text_differs([now, {"ch_text_forms": {"Q30": ["current"], "Q32": ["current"]}}], ["A", "B"])
    assert set(d) == {"Q6"} and d["Q6"] == ("ClickHouse text differs (D-346): A sent the D-346 text (the sort key's "
                                            "order); B sent the text before D-346 (ORDER BY Timestamp)")
    assert set(C.CH_TEXT_QUERIES) == set(ALL) | {"Q30", "Q32"}


def test_the_merged_report_records_the_revisions_it_covers():
    from obench.report import campaign
    assert campaign.CH_TEXT_DECISIONS == ("D-293", "D-346")
    src = (ROOT / "harness" / "obench" / "report" / "campaign.py").read_text()
    assert re.search(r'doc\["ch_text_decisions"\] = list\(CH_TEXT_DECISIONS\)', src)
    assert copy.deepcopy(C.CH_FORM_LABEL)["D-346"]["current"] == "the D-346 text (the sort key's order)"

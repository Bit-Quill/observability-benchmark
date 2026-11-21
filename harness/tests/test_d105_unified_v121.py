# SPDX-License-Identifier: Apache-2.0
"""D-105: unified query set v1.21. T1-05 runs as Q9, T1-02 (Apdex) as Q13, and the ids after them move; the Apdex
answer rule honours its 0.0001 tolerance and the order of its rows."""
import pytest

from obench import catalog, rules


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


def test_ids_run_q1_to_q43_with_levels_in_order(cat):      # and Q0 first (D-180)
    ids = cat.ids()
    # D-127: Q44 is level 6; D-180: the unscored Q0 opens level 1
    assert ids == ["Q0"] + ["Q%d" % n for n in range(1, 33)] + ["Q44"] + ["Q%d" % n for n in range(33, 44)]
    levels = [cat.get(q).level for q in ids]
    assert levels == sorted(levels)


def test_new_queries_and_what_they_no_longer_cover(cat):
    q9, q13 = cat.get("Q9"), cat.get("Q13")
    assert (q9.level, q9.use_cases, q9.data, q9.window, q9.meta["source"]) == (2, ["apm"], "spans", "7d", "T1-05")
    assert (q13.level, q13.use_cases, q13.data, q13.window, q13.meta["source"]) == (4, ["apm", "dash"], "spans", "1h",
                                                                                   "T1-02")
    assert cat.aliases["T1-05"] == "Q9" and cat.aliases["T1-02"] == "Q13"
    assert cat.get("Q8").meta["covers"] == ["QA4", "QA5"] and "apm" not in cat.get("Q8").use_cases
    assert cat.get("Q21").meta["source"] == "A2" and cat.get("Q21").meta["covers"] == ["T1-08"]
    assert "${t0}" in q13.texts[("os", "ppl")] and "SpanKind IN ('Server', 'Consumer')" in q13.texts[("ch", "chsql")]


# Answers of Q13 on tier S (window 2026-01-07 23:00 to 2026-01-08 00:00), first rows as each engine returned them:
# PPL puts the aggregates before the group key; ClickHouse returns integers for a whole score.
OS_COLS = ["total", "s", "t", "service_name", "apdex"]
OS_ROWS = [[4075, 4015, 0, "frontend-proxy", 0.9853], [4658, 4598, 0, "flagd", 0.9871], [66, 66, 0, "accounting", 1.0],
           [138, 138, 0, "ad", 1.0]]
CH_COLS = ["service_name", "total", "s", "t", "apdex"]
CH_ROWS = [["frontend-proxy", 4075, 4015, 0, 0.9853], ["flagd", 4658, 4598, 0, 0.9871], ["accounting", 66, 66, 0, 1],
           ["ad", 138, 138, 0, 1]]


def _q13(cat, os_rows, ch_rows):
    return rules.compare(cat.get("Q13").equivalence, {"columns": OS_COLS, "rows": os_rows},
                         {"columns": CH_COLS, "rows": ch_rows})


def test_apdex_answers_match_by_name_and_order(cat):
    assert _q13(cat, OS_ROWS, CH_ROWS)["outcome"] == "match"


def test_apdex_tolerance_is_the_stated_one(cat):
    near = [r[:] for r in CH_ROWS]
    near[1][4] = 0.9872                       # one step at the fourth decimal: a rounding tie taken the other way
    assert _q13(cat, OS_ROWS, near)["outcome"] == "match"
    far = [r[:] for r in CH_ROWS]
    far[1][4] = 0.9873                        # beyond 0.0001: the default float_abs bound (0.01) would have hidden it
    v = _q13(cat, OS_ROWS, far)
    assert v["outcome"] == "mismatch" and "apdex" in v["reason"]


def test_apdex_row_order_and_counts_are_checked(cat):
    swapped = [CH_ROWS[1], CH_ROWS[0]] + CH_ROWS[2:]
    assert _q13(cat, OS_ROWS, swapped)["outcome"] == "mismatch"
    bad = [r[:] for r in CH_ROWS]
    bad[0][3] = 1                             # a tolerating count differs
    assert _q13(cat, OS_ROWS, bad)["outcome"] == "mismatch"


def test_biggest_traces_order_is_decided_by_trace_id(cat):
    eq = cat.get("Q9").equivalence
    os_ = {"columns": ["span_count", "trace_id"], "rows": [[169, "001890be"], [169, "0019ba19"], [168, "00aa"]]}
    ch = {"columns": ["trace_id", "span_count"], "rows": [["001890be", 169], ["0019ba19", 169], ["00aa", 168]]}
    assert rules.compare(eq, os_, ch)["outcome"] == "match"
    ch_swapped = {"columns": ch["columns"], "rows": [ch["rows"][1], ch["rows"][0], ch["rows"][2]]}
    assert rules.compare(eq, os_, ch_swapped)["outcome"] == "mismatch"

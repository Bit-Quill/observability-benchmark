# SPDX-License-Identifier: Apache-2.0
from obench.backends.base import Result
from obench.qualify.compare import compare, degenerate, norm


def v(eq, oc, orows, cc, crows, **kw):
    return compare(eq, oc, orows, cc, crows, **kw)[0]


def test_norm():
    assert norm("2026-01-07 23:00:00.120000000") == "2026-01-07 23:00:00.12"
    assert norm("2026-01-07T23:00:00Z") == "2026-01-07 23:00:00"
    assert norm("2026-01-07 23:00:00.123456789", ms=True) == "2026-01-07 23:00:00.123"
    assert norm(3.0) == 3 and norm(True) == 1


def test_exact_and_column_order():
    assert v({"rule": "exact"}, ["n"], [[5]], ["n"], [[5]]) == "match"
    assert v({"rule": "exact"}, ["n"], [[5]], ["n"], [[6]]) == "mismatch"
    assert v({"rule": "exact_set"}, ["errors", "svc"], [[2, "a"], [1, "b"]], ["svc", "errors"],
             [["b", 1], ["a", 2]]) == "match"
    assert v({"rule": "exact_set"}, ["x"], [[1]], ["y"], [[1]]) == "mismatch"


def test_exact_ordered():
    eq = {"rule": "exact_ordered", "key": "s"}
    assert v(eq, ["s", "n"], [["a", 2], ["b", 1]], ["s", "n"], [["a", 2], ["b", 1]]) == "match"
    assert v(eq, ["s", "n"], [["b", 1], ["a", 2]], ["s", "n"], [["a", 2], ["b", 1]]) == "mismatch"


def test_float_tolerance():
    assert v({"rule": "exact_set"}, ["m"], [[1.0000000001]], ["m"], [[1.0]]) == "match"
    assert v({"rule": "float_abs", "tolerance": 0.01}, ["r"], [[0.125]], ["r"], [[0.13]]) == "match"
    assert v({"rule": "float_abs", "tolerance": 0.01}, ["r"], [[0.10]], ["r"], [[0.13]]) == "mismatch"


def test_exact_set_keys_percentile_against_reference():
    eq = {"rule": "exact_set_keys", "keys": ["svc"], "count": "n", "metrics": {"n": "exact", "p99": "percentile"}}
    cols = ["svc", "n", "p99"]
    ref = [["a", 5000, 100.0], ["b", 10, 50.0]]
    os_ = [["a", 5000, 105.0], ["b", 10, 80.0]]     # b: n < 1000, value not compared
    ch = [["a", 5000, 96.0], ["b", 10, 49.0]]
    assert v(eq, cols, os_, cols, ch, ref_cols=cols, ref_rows=ref) == "approx"
    bad = [["a", 5000, 130.0], ["b", 10, 80.0]]
    assert v(eq, cols, bad, cols, ch, ref_cols=cols, ref_rows=ref) == "mismatch"
    assert v(eq, cols, [["a", 4999, 100.0], ["b", 10, 50.0]], cols, ch, ref_cols=cols, ref_rows=ref) == "mismatch"


def test_distinct():
    assert v({"rule": "distinct"}, ["dc"], [[1010]], ["dc"], [[995]], ref_cols=["dc"], ref_rows=[[1000]]) == "approx"
    assert v({"rule": "distinct"}, ["dc"], [[1100]], ["dc"], [[995]], ref_cols=["dc"], ref_rows=[[1000]]) == \
        "mismatch"
    eq = {"rule": "distinct", "key": "s"}
    assert v(eq, ["s", "d"], [["a", 101]], ["s", "d"], [["a", 100]], ref_cols=["s", "d"], ref_rows=[["a", 100]]) == \
        "approx"


def test_topn_ties():
    eq = {"rule": "topn_ties", "key": "c"}
    a = [[9, "x"], [5, "y"], [3, "p"]]
    b = [[9, "x"], [5, "y"], [3, "q"]]          # tied group at the cut-off may differ
    assert v(eq, ["c", "k"], a, ["c", "k"], b) == "match"
    assert v(eq, ["c", "k"], [[9, "x"], [5, "z"], [3, "p"]], ["c", "k"], b) == "mismatch"


def test_sorted_prefix():
    eq = {"rule": "sorted_prefix", "key": "t", "n": 3}
    a = [["t3", 1], ["t2", 2], ["t1", 3]]
    b = [["t3", 1], ["t2", 2], ["t1", 9]]
    assert v(eq, ["t", "r"], a, ["t", "r"], b) == "match"
    assert v(eq, ["t", "r"], a, ["t", "r"], [["t3", 1], ["t1", 2], ["t1", 3]]) == "mismatch"


def test_any_n_checks_rows_by_row_id():
    eq = {"rule": "any_n", "n": 2}
    cols = ["row_id", "body"]
    calls = []

    def ch_exec(sql):
        calls.append(sql)
        return Result("ok", 0, 1, cols, [[1, "a"], [7, "g"]], 2, 10, 200, None, None)
    assert v(eq, cols, [[7, "g"], [1, "a"]], cols, [[2, "b"], [3, "c"]], ch_exec=ch_exec,
             ch_sql="SELECT RowId AS row_id, Body AS body FROM t WHERE x LIMIT 2") == "match"
    assert "LIMIT" not in calls[0] and "row_id IN (1, 7)" in calls[0]
    assert v(eq, cols, [[7, "zz"], [1, "a"]], cols, [[2, "b"], [3, "c"]], ch_exec=ch_exec,
             ch_sql="SELECT 1 LIMIT 2") == "mismatch"
    assert v(eq, cols, [[1, "a"]], cols, [[2, "b"], [3, "c"]]) == "mismatch"


def test_topn_by_approx_metric():
    eq = {"rule": "topn_by_approx_metric", "metric": "p99", "count": "n", "tolerance": "percentile"}
    cols = ["k", "n", "p99"]
    ref = [["a", 2000, 100.0], ["b", 2000, 50.0], ["c", 2000, 49.0]]
    assert v(eq, cols, [["a", 2000, 101.0], ["c", 2000, 49.5]], cols, [["a", 2000, 99.0], ["b", 2000, 50.5]],
             ref_cols=cols, ref_rows=ref[:2]) == "approx"


def test_degenerate():
    assert degenerate([]) and degenerate([[0, ""]]) and not degenerate([[0, 3]])


def test_strip_limit_and_empty():
    from obench.qualify.compare import strip_limit
    assert strip_limit("SELECT a FROM t WHERE x LIMIT 1 BY Body LIMIT 50") == "SELECT a FROM t WHERE x"
    assert strip_limit("SELECT a FROM t LIMIT 1 BY K8sPodName, Body\nLIMIT 100") == "SELECT a FROM t"
    assert v({"rule": "sorted_prefix", "key": "t"}, ["resource"], [], ["resource.x"], []) == "match"


def test_metric_prefix_and_cal_agree():
    from obench.qualify.cal import agree
    eq = {"rule": "exact_set_keys", "metrics": {"dc": "distinct"}}
    cols = ["dc(`pod`)", "svc"]
    assert v(eq, cols, [[101, "a"]], cols, [[100, "a"]], ref_cols=cols, ref_rows=[[100, "a"]]) == "approx"
    assert agree([10.0] * 5, [9.0] * 5, [11.0] * 5)[0]
    assert agree([10.4] * 5, [10.0] * 5)[0] and not agree([20.0] * 5, [10.0] * 5, [11.0] * 5)[0]
    assert agree([8.0] * 5, [10.0] * 5, [11.0] * 5)[0]          # one-sided: a faster driver agrees

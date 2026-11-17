# SPDX-License-Identifier: Apache-2.0
"""Answer rules (G-02, workloads section 3): NULL exact values, the OS-OPT top-N direction and extra rows, the Q13
order within the apdex tolerance, repeated rows in any_n, a missing count in sorted_prefix, NULLs and a zero tolerance
in float_abs metrics. Synthetic values."""
import pytest

from obench import catalog, rules


def A(cols, rows):
    return {"columns": cols, "rows": rows}


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


# ---------------------------------------------------------------- NULL exact values (percentile, distinct)
PEQ = {"rule": "exact_set_keys", "keys": ["g"], "count": "n", "metrics": {"n": "exact", "p95": "percentile"}}
PC = ["g", "n", "p95"]


def test_a_metric_null_on_both_engines_and_in_the_reference_is_skipped():
    ref = A(PC, [["a", 5000, 100.0], ["b", 5000, None]])
    os_, ch = A(PC, [["a", 5000, 101.0], ["b", 5000, None]]), A(PC, [["a", 5000, 99.0], ["b", 5000, None]])
    v = rules.compare(PEQ, os_, ch, ref=ref)
    assert v["outcome"] == "approx" and v["details"]["null_metrics"] == 1, v


def test_a_null_on_one_side_or_a_missing_reference_row_stays_a_mismatch():
    ref = A(PC, [["a", 5000, None]])
    v = rules.compare(PEQ, A(PC, [["a", 5000, 100.0]]), A(PC, [["a", 5000, None]]), ref=ref)
    assert v["outcome"] == "mismatch" and "NULL in the exact reference" in v["reason"], v
    v = rules.compare(PEQ, A(PC, [["a", 5000, 100.0]]), A(PC, [["a", 5000, 100.0]]), ref=ref)
    assert v["outcome"] == "mismatch" and "NULL in the exact reference" in v["reason"], v
    v = rules.compare(PEQ, A(PC, [["a", 5000, None]]), A(PC, [["a", 5000, None]]), ref=A(PC, [["z", 5000, 1.0]]))
    assert v["outcome"] == "mismatch" and "no exact reference row" in v["reason"], v


# ---------------------------------------------------------------- topn_ties approximate fallback
TEQ = {"rule": "topn_ties", "key": "n"}
TC = ["svc", "n"]


def test_the_approximate_top_n_reports_the_extra_os_rows():
    ch = [["a", 100], ["b", 90], ["c", 80], ["d", 70], ["e", 60]]
    os_ = [["a", 100], ["b", 88], ["c", 80], ["d", 70], ["f", 59]]
    v = rules.compare(TEQ, A(TC, os_), A(TC, ch))
    assert v["outcome"] == "approx" and v["details"]["topn_error"]["os_only"] == 1, v


def test_a_reversed_direction_is_a_mismatch_even_with_equal_sets():
    # a reversed answer reached the D-32 fallback as "cut-off values differ" and passed with recall 1.0
    ch = [["a", 100], ["b", 90], ["c", 80]]
    v = rules.compare(TEQ, A(TC, list(reversed(ch))), A(TC, ch))
    assert v["outcome"] == "mismatch" and "direction" in v["reason"], v
    # a constant ranking value satisfies either direction
    assert rules.compare(TEQ, A(TC, [["a", 5], ["b", 5]]), A(TC, [["b", 5], ["a", 5]]))["outcome"] == "match"


def test_ties_and_a_single_row_satisfy_either_direction():
    ch = [["a", 100], ["b", 90], ["c", 90]]
    assert rules.compare(TEQ, A(TC, [["a", 100], ["c", 90], ["b", 90]]), A(TC, ch))["outcome"] == "match"
    assert rules.compare(TEQ, A(TC, [["a", 7]]), A(TC, [["a", 7]]))["outcome"] == "match"


# ---------------------------------------------------------------- Q13 order within the apdex tolerance
QC = ["service_name", "total", "s", "t", "apdex"]


def test_q13_order_may_differ_where_apdex_agrees_within_the_tolerance(cat):
    eq = cat.get("Q13").equivalence
    ch = [["c", 100, 50, 0, 0.5], ["b", 10000, 9996, 0, 0.9998], ["a", 10000, 9998, 0, 0.9999]]
    os_ = [["c", 100, 50, 0, 0.5], ["a", 10000, 9998, 0, 0.9999], ["b", 10000, 9996, 0, 0.9999]]
    v = rules.compare(eq, A(QC, os_), A(QC, ch))
    assert v["outcome"] == "match" and v["details"]["order_within_tolerance"] == 2, v


def test_q13_real_misorder_still_fails(cat):
    eq = cat.get("Q13").equivalence
    ch = [["c", 100, 50, 0, 0.5], ["a", 10000, 9998, 0, 0.9999]]
    os_ = [["a", 10000, 9998, 0, 0.9999], ["c", 100, 50, 0, 0.5]]
    v = rules.compare(eq, A(QC, os_), A(QC, ch))
    assert v["outcome"] == "mismatch" and v["reason"] == "group order differs", v


def test_q13_misorder_inside_the_tolerance_band_still_fails(cat):
    eq = cat.get("Q13").equivalence
    ch = [["a", 10000, 9998, 0, 0.9998], ["b", 10000, 9999, 0, 0.9999]]
    # each position agrees within 0.0001, but the OS-OPT rows run against `sort apdex`
    os_ = [["b", 10000, 9999, 0, 0.9999], ["a", 10000, 9998, 0, 0.9998]]
    assert rules.compare(eq, A(QC, os_), A(QC, ch))["reason"] == "group order differs"
    # equal apdex out of service_name order
    ch = [["a", 10000, 9999, 0, 0.9999], ["b", 10000, 9999, 0, 0.9999]]
    assert rules.compare(eq, A(QC, list(reversed(ch))), A(QC, ch))["reason"] == "group order differs"


# ---------------------------------------------------------------- any_n and sorted_prefix
def test_any_n_rejects_the_same_row_twice():
    cols = ["row_id", "body"]
    f = A(cols, [[1, "x"], [2, "y"], [3, "z"]])
    pred = {"count": 10, "fetched": {"os": f, "ch": f}}
    v = rules.compare({"rule": "any_n", "n": 3}, A(cols, [[1, "x"], [1, "x"], [1, "x"]]),
                      A(cols, [[1, "x"], [2, "y"], [3, "z"]]), pred=pred)
    assert v["outcome"] == "mismatch" and "os returned the same row twice" in v["reason"], v


def test_any_n_without_row_id_accepts_two_rows_with_the_same_timestamp_and_body():
    cols = ["@timestamp", "body"]
    a = A(cols, [[40, "x"], [40, "x"]])
    v = rules.compare({"rule": "any_n", "n": 2}, a, a, pred={"count": 2, "fetched": {"os": a, "ch": a}})
    assert v["outcome"] == "match", v


def test_sorted_prefix_without_the_count_is_an_error():
    cols = ["@timestamp", "body"]
    a = A(cols, [[40, "a"]])
    v = rules.compare({"rule": "sorted_prefix", "key": "@timestamp", "n": 4}, a, a,
                      pred={"count": None, "fetched": {"os": a, "ch": a}})
    assert v["outcome"] == "error" and v["reason"] == "predicate row count missing", v


# ---------------------------------------------------------------- float_abs metrics
FEQ = {"rule": "exact_set_keys", "keys": ["g"], "metrics": {"rate": "float_abs"}, "tolerance": 0.0001}
FC = ["g", "rate"]


def test_float_abs_metric_nulls():
    assert rules.compare(FEQ, A(FC, [["a", None]]), A(FC, [["a", None]]))["outcome"] == "match"
    v = rules.compare(FEQ, A(FC, [["a", None]]), A(FC, [["a", 0.5]]))
    assert v["outcome"] == "mismatch" and "rate differs" in v["reason"], v


def test_float_abs_metric_zero_tolerance_is_kept():
    eq = dict(FEQ, tolerance=0)
    assert rules.compare(eq, A(FC, [["a", 0.5]]), A(FC, [["a", 0.5]]))["outcome"] == "match"
    v = rules.compare(eq, A(FC, [["a", 0.5]]), A(FC, [["a", 0.505]]))
    assert v["outcome"] == "mismatch" and "beyond 0:" in v["reason"], v

# SPDX-License-Identifier: Apache-2.0
"""Answer comparison: the rules that decide whether two engines agree (exact, sets, floats, top N with ties,
any N, sorted prefix, percentile bands), their null and order boundaries, and the scoring and gates that use them."""
import inspect
import os

import numpy as np
import pytest

from obench import answers, catalog, gates, render, rules, stats
from obench.answers import resolved_eq
from obench.backends.base import Result
from obench.rules import compare
from obench.rundir import Requests, write_json


# ---------------------------------------- comparison rules, scoring and gates
def A(cols, rows):
    return {"columns": cols, "rows": rows}


def out(eq, a, b, **kw):
    return rules.compare(eq, a, b, **kw)["outcome"]


# ---------------------------------------------------------------- normalisation
def case_norm():
    assert rules.norm("2026-01-07 23:45:00") == rules.norm("2026-01-07T23:45:00.000Z") == 1767829500000
    assert rules.norm("2026-01-07 23:45:00.123") == 1767829500123
    assert rules.norm("42") == 42 and rules.norm("4.50") == 4.5 and rules.norm(True) == 1 and rules.norm(3.0) == 3
    assert rules.norm("007") == "007" and rules.norm("abc") == "abc"
    assert rules.eq_val(1, 1.0) and rules.eq_val(0.1 + 0.2, 0.3) and not rules.eq_val(1, 2)


def case_columns_matched_by_name():
    a = A(["n", "service_name"], [[3, "x"], [2, "y"]])
    b = A(["service_name", "n"], [["x", 3], ["y", 2]])
    assert out({"rule": "exact_ordered"}, a, b) == "match"
    assert out({"rule": "exact"}, a, A(["service_name", "m"], [["x", 3]])) == "mismatch"


# ---------------------------------------------------------------- exact family
def case_exact_and_sets():
    assert out({"rule": "exact"}, A(["c"], [[10]]), A(["c"], [["10"]])) == "match"
    assert out({"rule": "exact"}, A(["c"], [[10]]), A(["c"], [[11]])) == "mismatch"
    a = A(["k", "v"], [["a", 1], ["b", 2]])
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2], ["a", 1]])) == "match"
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2], ["a", 2]])) == "mismatch"
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2]])) == "mismatch"
    assert out({"rule": "exact_ordered", "key": "k"}, a, A(["k", "v"], [["b", 2], ["a", 1]])) == "mismatch"


def case_exact_set_keys_with_metrics():
    eq = {"rule": "exact_set_keys", "keys": ["svc"], "count": "n",
          "metrics": {"n": "exact", "p99": "percentile", "mean": "float"}}
    a = A(["svc", "n", "p99", "mean"], [["a", 5000, 100.0, 1.0], ["b", 10, 50.0, 2.0]])
    c = A(["svc", "n", "p99", "mean"], [["b", 10, 90.0, 2.0], ["a", 5000, 104.0, 1.0]])
    ref = A(["svc", "n", "p99", "mean"], [["a", 5000, 102.0, 1.0], ["b", 10, 70.0, 2.0]])
    v = rules.compare(eq, a, c, ref=ref)
    assert v["outcome"] == "approx" and v["details"]["not_compared_small_groups"] == 1
    bad = A(["svc", "n", "p99", "mean"], [["b", 10, 90.0, 2.0], ["a", 5000, 120.0, 1.0]])
    assert out(eq, a, bad, ref=ref) == "mismatch"           # 120 is 17.6% off the reference
    cnt = A(["svc", "n", "p99", "mean"], [["b", 10, 90.0, 2.0], ["a", 5001, 104.0, 1.0]])
    assert out(eq, a, cnt, ref=ref) == "mismatch"           # count is exact
    assert out(eq, a, c) == "error"                          # no reference
    keys = A(["svc", "n", "p99", "mean"], [["z", 10, 90.0, 2.0], ["a", 5000, 104.0, 1.0]])
    assert out(eq, a, keys, ref=ref) == "mismatch"


def case_distinct_rule():
    eq = {"rule": "distinct", "key": "svc"}
    a, c = A(["svc", "pods"], [["a", 1000], ["b", 50]]), A(["svc", "pods"], [["a", 1010], ["b", 50]])
    ref = A(["svc", "pods"], [["a", 1000], ["b", 50]])
    assert out(eq, a, c, ref=ref) == "approx"
    assert out(eq, a, A(["svc", "pods"], [["a", 1030], ["b", 50]]), ref=ref) == "mismatch"   # 3% > 2%
    assert out({"rule": "distinct"}, A(["dc"], [[100]]), A(["dc"], [[101]]), ref=A(["dc"], [[100]])) == "approx"


def case_float_abs():
    eq = {"rule": "float_abs", "tolerance": 0.01}
    assert out(eq, A(["p"], [[12.34]]), A(["p"], [[12.35]])) == "match"
    assert out(eq, A(["p"], [[12.34]]), A(["p"], [[12.36]])) == "mismatch"


# ---------------------------------------------------------------- top-N with ties
def case_topn_ties():
    eq = {"rule": "topn_ties", "key": "cnt"}
    a = A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 5], ["p4", 5]])
    b = A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p5", 5], ["p3", 5]])     # tied group at the cut-off differs
    v = rules.compare(eq, a, b)
    assert v["outcome"] == "match" and v["details"]["tied_at_cutoff"] == 2
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p9", 7], ["p3", 5], ["p4", 5]])) == "mismatch"  # above cut-off
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 4], ["p4", 4]])) == "mismatch"  # cut-off value
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 5]])) == "mismatch"             # row count
    assert out(eq, a, A(["pod", "cnt"], [["p2", 7], ["p1", 9], ["p3", 5], ["p4", 5]])) == "mismatch"  # unsorted


def case_topn_by_approx_metric():
    eq = {"rule": "topn_by_approx_metric", "metric": "p99", "count": "n", "tolerance": "percentile"}
    ref = A(["op", "p99", "n"], [["a", 1000.0, 5000], ["b", 500.0, 5000], ["c", 460.0, 5000]])
    a = A(["op", "p99", "n"], [["a", 1010.0, 5000], ["b", 505.0, 5000]])
    b = A(["op", "p99", "n"], [["a", 990.0, 5000], ["c", 410.0, 5000]])    # b and c within 10% of the cut-off
    assert out(eq, a, b, ref=ref) == "approx"
    ref2 = A(["op", "p99", "n"], [["a", 1000.0, 5000], ["b", 900.0, 5000], ["c", 460.0, 5000]])
    assert out(eq, a, b, ref=ref2) == "mismatch"


# ---------------------------------------------------------------- row fetches
def case_any_n():
    eq = {"rule": "any_n", "n": 3}
    cols = ["row_id", "body"]
    a, b = A(cols, [[1, "x"], [2, "y"], [3, "z"]]), A(cols, [[4, "w"], [2, "y"], [1, "x"]])
    fetched = A(cols, [[1, "x"], [2, "y"], [3, "z"], [4, "w"]])
    pred = {"count": 10, "fetched": {"os": fetched, "ch": fetched}}
    assert out(eq, a, b, pred=pred) == "match"
    assert out(eq, a, b, pred={"count": 10, "fetched": {"os": fetched, "ch": A(cols, [[1, "x"], [2, "y"]])}}) == \
        "mismatch"                                                          # row 4 fails the predicate
    assert out(eq, a, A(cols, [[1, "x"], [2, "y"]]), pred=pred) == "mismatch"   # count must be min(n, matches)
    assert out(eq, A(cols, [[1, "x"]]), A(cols, [[2, "y"]]), pred={"count": 2, "fetched": {"os": fetched,
                                                                                           "ch": fetched}}) == "mismatch"
    wrong = A(cols, [[1, "x"], [2, "EXTRACTED-WRONG"], [3, "z"]])
    assert out(eq, wrong, b, pred=pred) == "mismatch"                     # value differs from the exact row
    d = {"rule": "any_n", "n": 2, "distinct": "pod"}
    pc = ["row_id", "pod"]
    f2 = A(pc, [[1, "a"], [2, "a"], [3, "b"]])
    p2 = {"count": 5, "fetched": {"os": f2, "ch": f2}}
    assert out(d, A(pc, [[1, "a"], [3, "b"]]), A(pc, [[2, "a"], [3, "b"]]), pred=p2) == "match"
    assert out(d, A(pc, [[1, "a"], [2, "a"]]), A(pc, [[2, "a"], [3, "b"]]), pred=p2) == "mismatch"
    nokey = A(["body"], [["x"]])
    v = rules.compare({"rule": "any_n", "n": 1}, nokey, nokey, pred={"count": 1, "fetched": {}})
    assert v["outcome"] == "match" and "not checked" in v["details"]["note"]


def case_sorted_prefix():
    eq = {"rule": "sorted_prefix", "key": "@timestamp", "n": 4}
    cols = ["@timestamp", "body"]
    a = A(cols, [[40, "a"], [30, "b"], [20, "c"], [20, "d"]])
    b = A(cols, [[40, "a"], [30, "b"], [20, "e"], [20, "c"]])             # last tied group may differ
    f = A(cols, [[40, "a"], [30, "b"], [20, "c"], [20, "d"], [20, "e"]])
    pred = {"count": 9, "fetched": {"os": f, "ch": f}}
    assert out(eq, a, b, pred=pred) == "match"
    assert out(eq, a, A(cols, [[40, "a"], [31, "b"], [20, "c"], [20, "d"]]), pred=pred) == "mismatch"
    assert out(eq, a, A(cols, [[40, "z"], [30, "b"], [20, "c"], [20, "d"]]), pred=pred) == "mismatch"
    assert out(eq, a, b, pred={"count": 9, "fetched": {"os": f, "ch": A(cols, [[40, "a"]])}}) == "mismatch"
    assert out(eq, A(cols, [[40, "a"]]), A(cols, [[40, "a"]]), pred=pred) == "mismatch"   # expected min(4, 9) rows


def case_unknown_rule_and_bad_input():
    assert out({"rule": "nope"}, A(["a"], []), A(["a"], [])) == "error"
    assert out({"rule": "topn_ties", "key": "c"}, A(["c"], [[None], [1]]), A(["c"], [[1], [None]])) in ("error", "mismatch")


# ---------------------------------------------------------------- checker helpers
def case_helper_texts():
    t = "SELECT RowId AS row_id FROM otel_logs WHERE x = 1 ORDER BY Timestamp DESC LIMIT 100"
    assert answers.strip_limit(t).endswith("DESC")
    assert answers.count_text(t) == "SELECT count() AS n FROM (%s)" % answers.strip_limit(t)
    f = answers.fetch_text(t, ["row_id"], [[5], [3], ["5"]])
    assert f.endswith("WHERE row_id IN (3, 5)")
    f2 = answers.fetch_text(t, ["@timestamp", "body"], [["2026-01-07 23:45:00.123", "x"]])
    assert "toUnixTimestamp64Milli(`@timestamp`) IN (1767829500123)" in f2
    assert answers.fetch_text(t, ["body"], [["x"]]) is None
    assert answers.is_cap_query({"n": "${os_size_limit}"}) and not answers.is_cap_query({"n": 50})
    assert answers.resolved_eq({"n": "${os_size_limit}", "rule": "x"}, {"os_size_limit": "10000"})["n"] == "10000"


def case_summarize_outcomes():
    es = [{"qid": "Q", "outcome": "match"}, {"qid": "Q", "outcome": "approx"}, {"qid": "R", "outcome": "match"},
          {"qid": "R", "outcome": "mismatch", "reason": "x"}, {"qid": "T", "outcome": "match", "g13": {"status": "fail"}}]
    s = answers.summarize(es)
    assert s["Q"]["outcome"] == "approx" and s["Q"]["scored"]
    assert s["R"]["outcome"] == "mismatch" and not s["R"]["scored"]
    assert s["T"]["outcome"] == "match" and not s["T"]["scored"]


# ---------------------------------------------------------------- statistics
def case_summary_and_geomean():
    s = stats.summary([1, 2, 3, 4, 100])
    assert s["median"] == 3 and s["max"] == 100 and s["n"] == 5
    assert stats.geomean([1, 4]) == pytest.approx(2.0)
    assert stats.pct(range(101), 99) == pytest.approx(99.0)


def case_bootstrap_ci_and_tie_rule():
    rng = np.random.default_rng(1)
    os_r = [list(100 * np.exp(rng.normal(0, 0.05, 20))) for _ in range(3)]
    ch_r = [list(50 * np.exp(rng.normal(0, 0.05, 20))) for _ in range(3)]
    c = stats.compare_query(os_r, ch_r, B=2000)
    assert 1.8 < c["ratio"] < 2.2 and c["lo"] > 1.0 and c["called"] and c["reading"] == "lower latency: ch"
    same = stats.compare_query(os_r, [list(np.array(r) * 1.02) for r in os_r], B=2000)
    assert not same["called"] and same["reading"] == "no measurable difference"
    big_aa = stats.compare_query(os_r, ch_r, B=500, aa_p90=1.5)
    assert not big_aa["called"]
    s = stats.suite_score({"a": c, "b": same}, ["a", "b", "missing"])
    assert s["n"] == 2 and s["lo"] <= s["geomean"] <= s["hi"]
    b = stats.boot_medians([[1, 2, 3], [10]], B=500)
    assert b.shape == (500,) and b.min() >= 1 and b.max() <= 10


def case_aa_extra_round_sweep():
    d = stats.aa_drift({"a": [10, 10], "b": [10]}, {"a": [11, 11], "b": [10]})
    assert d["per_query"]["a"] == pytest.approx(0.1) and d["p90"] > 0
    e = stats.needs_extra_round({"a": [10, 10, 10], "b": [10, 20, 30], "c": [5, 5.1, 5]})
    assert e["over"] == ["b"] and e["extra_round"]
    steps = [{"step": "s1", "achieved_rps": 10, "p99_ms": 100, "error_rate": 0},
             {"step": "s2", "achieved_rps": 20, "p99_ms": 900, "error_rate": 0},
             {"step": "s2", "achieved_rps": 22, "p99_ms": 950, "error_rate": 0},
             {"step": "s3", "achieved_rps": 30, "p99_ms": 1500, "error_rate": 0},
             {"step": "s4", "achieved_rps": 40, "p99_ms": 500, "error_rate": 0.01}]
    r = stats.sweep_reading(steps, 1000)
    assert r["max_rate_at_slo"] == 21 and r["best"]["repeats"] == 2 and r["first_failing_step"] == "s3"


# ---------------------------------------------------------------- gates
def _res(status="ok", start=0, end=1_000_000):
    return Result(status=status, t_start_ns=start, t_end_ns=end, columns=[], rows=None, n_rows=0, n_bytes=0)


def case_gates_serial_and_hooks(tmp_path):
    ad = str(tmp_path)
    rq = Requests()
    rq.add(_res(), qid="S1", query_id="x", purpose="hot")
    rq.add(_res("error"), qid="S1", query_id="y", purpose="warmup")
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "health-before.json"), {"status": "pass"})
    write_json(os.path.join(ad, "health-after.json"), {"status": "fail"})
    write_json(os.path.join(ad, "compat", "g01.json"), {"status": "pass"})
    write_json(os.path.join(ad, "g08-before.json"), {"start_times": {"n1": 1}})
    write_json(os.path.join(ad, "g08-after.json"), {"start_times": {"n1": 100}})   # restarted (beyond the 5 s read jitter)
    res = {r["gate"]: r for r in gates.evaluate(ad, {"type": "serial"})}
    assert res["G-07"]["status"] == "pass"          # warm-up errors are not scored
    assert res["G-04"]["status"] == "fail" and res["G-08"]["status"] == "fail" and res["G-01"]["status"] == "pass"
    assert set(gates.blocking_failures(list(res.values()))) == {"G-04", "G-08"}
    res = {r["gate"]: r for r in gates.evaluate(ad, {"type": "cold"})}
    assert res["G-08"]["status"] == "n/a"


def case_gates_open_loop_lag(tmp_path):
    ad = str(tmp_path)
    rq = Requests()
    for i in range(100):
        rq.add(_res(start=1_000_000 + i, end=5_000_000), qid="S1", query_id="q", purpose="hot", step="s1", t_sched_ns=1_000_000)
        rq.add(_res(start=20_000_000, end=30_000_000), qid="S1", query_id="q", purpose="hot", step="s2", t_sched_ns=1_000_000)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"step_order": ["s1", "s2"], "reading": {"best": {"step": "s1"}}})
    r = {x["gate"]: x for x in gates.evaluate(ad, {"type": "sweep"})}
    assert r["G-06"]["status"] == "warn"            # late only above the best step, and no client telemetry
    write_json(os.path.join(ad, "result.json"), {"step_order": ["s1", "s2"], "reading": {"best": {"step": "s2"}}})
    r = {x["gate"]: x for x in gates.evaluate(ad, {"type": "sweep"})}
    assert r["G-06"]["status"] == "fail"


def case_gates_ingest_validation_git(tmp_path):
    ad = str(tmp_path / "a1")
    write_json(os.path.join(ad, "load-check.json"), {"targets": {"logs": {"equal": True}, "spans": {"equal": False}}})
    write_json(os.path.join(ad, "validation.json"), {"summary": {"S1": {"outcome": "match", "g13": "pass"},
                                                                 "S2": {"outcome": "mismatch", "g13": "fail"}},
                                                     "invariants": {"status": "pass"}})
    r = {x["gate"]: x for x in gates.evaluate(ad, {"type": "ingest"})}
    assert r["G-03"]["status"] == "fail" and r["G-02"]["excluded"] == ["S2"] and r["G-13"]["excluded"] == ["S2"]
    assert r["G-17"]["status"] == "pass" and r["G-12"]["status"] == "pass"
    os.makedirs(tmp_path / ".git")
    assert {x["gate"]: x for x in gates.evaluate(ad, {"type": "ingest"})}["G-12"]["status"] == "fail"


# ---------------------------------------- null, order and tolerance boundaries
@pytest.fixture(scope="module")
def cat():
    return catalog.load()


# ---------------------------------------------------------------- NULL exact values (percentile, distinct)
PEQ = {"rule": "exact_set_keys", "keys": ["g"], "count": "n", "metrics": {"n": "exact", "p95": "percentile"}}
PC = ["g", "n", "p95"]


def case_a_metric_null_on_both_engines_and_in_the_reference_is_skipped():
    ref = A(PC, [["a", 5000, 100.0], ["b", 5000, None]])
    os_, ch = A(PC, [["a", 5000, 101.0], ["b", 5000, None]]), A(PC, [["a", 5000, 99.0], ["b", 5000, None]])
    v = rules.compare(PEQ, os_, ch, ref=ref)
    assert v["outcome"] == "approx" and v["details"]["null_metrics"] == 1, v


def case_a_null_on_one_side_or_a_missing_reference_row_stays_a_mismatch():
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


def case_the_approximate_top_n_reports_the_extra_os_rows():
    ch = [["a", 100], ["b", 90], ["c", 80], ["d", 70], ["e", 60]]
    os_ = [["a", 100], ["b", 88], ["c", 80], ["d", 70], ["f", 59]]
    v = rules.compare(TEQ, A(TC, os_), A(TC, ch))
    assert v["outcome"] == "approx" and v["details"]["topn_error"]["os_only"] == 1, v


def case_a_reversed_direction_is_a_mismatch_even_with_equal_sets():
    # a reversed answer reached the D-32 fallback as "cut-off values differ" and passed with recall 1.0
    ch = [["a", 100], ["b", 90], ["c", 80]]
    v = rules.compare(TEQ, A(TC, list(reversed(ch))), A(TC, ch))
    assert v["outcome"] == "mismatch" and "direction" in v["reason"], v
    # a constant ranking value satisfies either direction
    assert rules.compare(TEQ, A(TC, [["a", 5], ["b", 5]]), A(TC, [["b", 5], ["a", 5]]))["outcome"] == "match"


# ---------------------------------------------------------------- Q13 order within the apdex tolerance
QC = ["service_name", "total", "s", "t", "apdex"]


def case_q13_order_may_differ_where_apdex_agrees_within_the_tolerance(cat):
    eq = cat.get("Q13").equivalence
    ch = [["c", 100, 50, 0, 0.5], ["b", 10000, 9996, 0, 0.9998], ["a", 10000, 9998, 0, 0.9999]]
    os_ = [["c", 100, 50, 0, 0.5], ["a", 10000, 9998, 0, 0.9999], ["b", 10000, 9996, 0, 0.9999]]
    v = rules.compare(eq, A(QC, os_), A(QC, ch))
    assert v["outcome"] == "match" and v["details"]["order_within_tolerance"] == 2, v


def case_q13_real_misorder_still_fails(cat):
    eq = cat.get("Q13").equivalence
    ch = [["c", 100, 50, 0, 0.5], ["a", 10000, 9998, 0, 0.9999]]
    os_ = [["a", 10000, 9998, 0, 0.9999], ["c", 100, 50, 0, 0.5]]
    v = rules.compare(eq, A(QC, os_), A(QC, ch))
    assert v["outcome"] == "mismatch" and v["reason"] == "group order differs", v


# ---------------------------------------------------------------- any_n and sorted_prefix
def case_any_n_rejects_the_same_row_twice():
    cols = ["row_id", "body"]
    f = A(cols, [[1, "x"], [2, "y"], [3, "z"]])
    pred = {"count": 10, "fetched": {"os": f, "ch": f}}
    v = rules.compare({"rule": "any_n", "n": 3}, A(cols, [[1, "x"], [1, "x"], [1, "x"]]),
                      A(cols, [[1, "x"], [2, "y"], [3, "z"]]), pred=pred)
    assert v["outcome"] == "mismatch" and "os returned the same row twice" in v["reason"], v


def case_sorted_prefix_without_the_count_is_an_error():
    cols = ["@timestamp", "body"]
    a = A(cols, [[40, "a"]])
    v = rules.compare({"rule": "sorted_prefix", "key": "@timestamp", "n": 4}, a, a,
                      pred={"count": None, "fetched": {"os": a, "ch": a}})
    assert v["outcome"] == "error" and v["reason"] == "predicate row count missing", v


# ---------------------------------------------------------------- float_abs metrics
FEQ = {"rule": "exact_set_keys", "keys": ["g"], "metrics": {"rate": "float_abs"}, "tolerance": 0.0001}
FC = ["g", "rate"]


def case_float_abs_metric_nulls():
    assert rules.compare(FEQ, A(FC, [["a", None]]), A(FC, [["a", None]]))["outcome"] == "match"
    v = rules.compare(FEQ, A(FC, [["a", None]]), A(FC, [["a", 0.5]]))
    assert v["outcome"] == "mismatch" and "rate differs" in v["reason"], v


# ---------------------------------------- plan checks and edge cases


def case_topn_ties_approx_with_measured_error():
    eq = {"rule": "topn_ties", "key": "n"}
    cols = ["svc", "n"]
    ch = [["a", 100], ["b", 90], ["c", 80], ["d", 70], ["e", 60]]
    os_ = [["a", 100], ["b", 88], ["c", 80], ["d", 70], ["f", 59]]
    v = rules.compare(eq, {"columns": cols, "rows": os_}, {"columns": cols, "rows": ch})
    assert v["outcome"] == "approx"
    assert v["details"]["topn_error"]["recall"] == 0.8
    far = [["x", 5], ["y", 4], ["z", 3], ["w", 2], ["v", 1]]
    assert rules.compare(eq, {"columns": cols, "rows": far}, {"columns": cols, "rows": ch})["outcome"] == "mismatch"


def case_any_n_empty_answers_match():
    eq = {"rule": "sorted_prefix", "key": "@timestamp", "n": 50}
    cols = ["@timestamp", "body", "row_id"]
    v = rules.compare(eq, {"columns": ["@timestamp", "attributes", "row_id"], "rows": []},
                      {"columns": cols, "rows": []}, pred={"count": 0, "fetched": {"os": None, "ch": None}})
    assert v["outcome"] == "match"


# ---------------------------------------- the Q38 answer rule


@pytest.fixture(scope="module")
def q38():
    return catalog.load().get("Q38")


# First rows of the answer on tier S (seed 42, 7 days): PPL puts the aggregates before the group keys; the exact
# reference is the ClickHouse text with quantileExact.
OS_COLS = ["n", "avg_ms", "p95_ms", "max_ms", "method", "path"]
OS_ROWS = [[188020, 7.720939261780662, 24.0, 158, "GET", "/api/cart"],
           [181523, 6.2184516562639445, 19.0, 138, "POST", "/api/cart"],
           [173587, 33.58309089966414, 85.0, 216, "GET", "/api/recommendations"]]
CH_COLS = ["method", "path", "n", "avg_ms", "p95_ms", "max_ms"]
CH_ROWS = [["GET", "/api/cart", 188020, 7.720939261780662, 24, 158],
           ["POST", "/api/cart", 181523, 6.2184516562639445, 19, 138],
           ["GET", "/api/recommendations", 173587, 33.58309089966414, 84, 216]]
REF_ROWS = [["GET", "/api/cart", 188020, 7.720939261780662, 24, 158],
            ["POST", "/api/cart", 181523, 6.2184516562639445, 19, 138],
            ["GET", "/api/recommendations", 173587, 33.58309089966414, 86, 216]]


def _cmp(q, os_rows, ch_rows=CH_ROWS):
    return rules.compare(q.equivalence, {"columns": OS_COLS, "rows": os_rows}, {"columns": CH_COLS, "rows": ch_rows},
                         {"columns": CH_COLS, "rows": REF_ROWS})


def case_answer_rule_checks_order_counts_and_max(q38):
    assert _cmp(q38, [OS_ROWS[1], OS_ROWS[0], OS_ROWS[2]])["outcome"] == "mismatch"
    bad = [r[:] for r in OS_ROWS]
    bad[0][3] = 159
    assert _cmp(q38, bad)["outcome"] == "mismatch"
    far = [r[:] for r in OS_ROWS]
    far[2][2] = 100.0                                    # p95 more than 10% from the exact reference
    assert _cmp(q38, far)["outcome"] == "mismatch"


# ---------------------------------------- percentile rank bands
Q38_EQ = {"rule": "exact_ordered", "keys": ["method", "path"], "count": "n",
          "metrics": {"n": "exact", "avg_ms": "float", "p95_ms": "percentile", "max_ms": "exact"}}
COLS = ["method", "path", "n", "avg_ms", "p95_ms", "max_ms"]


def _a(rows):
    return {"columns": list(COLS), "rows": rows}


def _row(p95, path="/api/data/"):
    return ["GET", path, 77671, 4.25, p95, 900]


def case_band_reference_texts_move_each_level_by_its_band():
    lo, hi = render.band_references("SELECT quantile(0.95)(d) AS p95, quantile(0.99)(e) AS p99, uniq(x) FROM t")
    assert lo == "SELECT quantileExact(0.94)(d) AS p95, quantileExact(0.985)(e) AS p99, uniqExact(x) FROM t"
    assert hi == "SELECT quantileExact(0.96)(d) AS p95, quantileExact(0.995)(e) AS p99, uniqExact(x) FROM t"
    assert render.band_references("SELECT uniq(x) FROM t") is None
    assert render.band_width(0.5) == 0.01 and abs(render.band_width(0.999) - 0.0005) < 1e-12


def case_a_value_outside_tolerance_and_band_still_fails():
    ref = dict(_a([_row(5)]), band={"lo": _a([_row(5)]), "hi": _a([_row(5)])})
    v = rules.compare(Q38_EQ, _a([_row(5.36)]), _a([_row(6)]), ref=ref)
    assert v["outcome"] == "mismatch" and "outside its rank band [5, 5]" in v["reason"]
    # the other columns stay exact: a different count is a mismatch whatever the band
    v = rules.compare(Q38_EQ, _a([_row(5.36)]), _a([["GET", "/api/data/", 77670, 4.25, 5, 900]]), ref=ref)
    assert v["outcome"] == "mismatch"


class _Be:
    def __init__(self, answer):
        self.answer, self.texts = answer, []

    def execute(self, text, timeout_s=None, query_id=None, capture=True):
        self.texts.append(text)
        a = self.answer(text)
        return Result("ok", 0, 1, columns=a["columns"], rows=a["rows"], n_rows=len(a["rows"]))


def case_the_checker_runs_the_band_references_and_records_them(monkeypatch):
    q = catalog.default().queries["Q38"]
    monkeypatch.setattr(render, "render", lambda q, s, lang, lit: q.text("ch", "chsql") if s == "ch" else "ppl")

    def ch_answer(t):
        if "quantileExact(0.94)" in t:
            return _a([_row(5)])
        if "quantileExact(0.96)" in t:
            return _a([_row(6)])
        return _a([_row(5)]) if "quantileExact(0.95)" in t else _a([_row(6)])
    ch, os_ = _Be(ch_answer), _Be(lambda t: _a([_row(5.36)]))
    entry, ans = answers.check(q, os_, ch, {"t0": "a", "t1": "b"}, "u", 0, 10.0, 10000, [0])
    assert entry["outcome"] == "approx", entry
    assert ans["ref"]["band"]["hi"]["rows"][0][4] == 6
    assert sum("quantileExact(0.9" in t for t in ch.texts) == 3


# ---------------------------------------- top N ties rederived offline
COLS_ties = ["@timestamp", "body", "resource.attributes.k8s.pod.name", "row_id", "pod_total"]
EQ = {"rule": "topn_ties", "key": "pod_total", "compare": ["resource.attributes.k8s.pod.name", "pod_total"],
      "sample_time": "@timestamp", "sample_t0": "${t0}", "sample_t1": "${t1}"}
LIT = {"t0": "2026-01-01 10:00:00.000", "t1": "2026-01-01 10:15:00.000"}


def _ans(rows):
    return {"columns": COLS_ties, "rows": rows}


def _pods(samples):
    return [[ts, "b-%s" % pod, pod, rid, n] for (pod, n), (ts, rid) in zip([("pod-a", 3000), ("pod-b", 2500),
                                                                           ("pod-c", 1200)], samples)]


def case_a_sample_row_outside_the_window_or_a_different_total_is_a_mismatch():
    good = _pods([("2026-01-01 10:01:00", 1), ("2026-01-01 10:02:00", 2), ("2026-01-01 10:03:00", 3)])
    late = _pods([("2026-01-01 10:01:00", 1), ("2026-01-01 10:16:00", 2), ("2026-01-01 10:03:00", 3)])
    v = compare(resolved_eq(EQ, LIT), _ans(good), _ans(late))
    assert v["outcome"] == "mismatch" and "outside the window" in v["reason"]
    other = [r[:] for r in good]
    other[1][4] = 2400
    other[1][2] = "pod-x"
    v = compare(resolved_eq(EQ, LIT), _ans(good), _ans(other))
    assert v["outcome"] in ("mismatch", "approx") and v["outcome"] != "match"


def case_offline_rederivation_flips_only_the_projected_query():
    from obench.revalidate import rederive
    good = _pods([("2026-01-01 10:01:00", 1), ("2026-01-01 10:02:00", 2), ("2026-01-01 10:03:00", 3)])
    other = _pods([("2026-01-01 10:05:00", 7), ("2026-01-01 10:06:00", 8), ("2026-01-01 10:07:00", 9)])
    val = {"entries": [
        {"qid": "Q40", "literal_set": 0, "literals": LIT, "outcome": "mismatch", "reason": "rows above the cut-off differ",
         "rule": "topn_ties"},
        {"qid": "Q34", "literal_set": 0, "literals": LIT, "outcome": "match", "reason": "", "rule": "x"},
        {"qid": "Q18", "literal_set": 0, "literals": LIT, "outcome": "error", "reason": "execution failed"},
        {"qid": "QB13", "literal_set": 0, "literals": LIT, "outcome": "match", "reason": "", "rule": "any_n"}]}
    full = catalog.load().get("Q40").equivalence["columns"]       # Q40 returns the scalar fields of its sample row

    def _full(rows):
        a = _ans(rows)
        return {"columns": full, "rows": [[r[COLS_ties.index(c)] if c in COLS_ties else "x" for c in full] for r in a["rows"]]}
    ans = {("Q40", 0, "os"): _full(good), ("Q40", 0, "ch"): _full(other),
           ("QB13", 0, "os"): _ans(good), ("QB13", 0, "ch"): _ans(other)}
    new, changes = rederive(val, ans, catalog.load())
    assert [c["qid"] for c in changes] == ["Q40"] and changes[0]["new"] == "match"
    assert new["summary"]["Q40"]["scored"] and new["summary"]["Q18"]["outcome"] == "error"
    assert new["entries"][1]["rederived"] is False                  # no archived answers: verdict kept
    # a source id of a run before D-104 that the catalog no longer has keeps its verdict
    assert new["entries"][3]["rederived"] is False and new["entries"][3]["outcome"] == "match"
    assert "D-104" in new["entries"][3]["rederive_note"]


def case_the_campaign_answer_rows_of_a_val12_run(tmp_path):
    import json
    from obench.report.campaign import answer_rows
    d = tmp_path / "rx-val12" / "r2-TC-VAL-02-both"
    (d / "a1").mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps({"attempts": [{"attempt": 1, "status": "done"}]}))
    ents = [{"qid": "QA8", "literal_set": i, "outcome": "approx", "details": {"worst_rel_err": {"os": 0.01 * i, "ch": 0}}}
            for i in range(12)] + [{"qid": "QB2", "literal_set": i, "outcome": "match" if i else "mismatch",
                                    "reason": "row counts differ: 3 vs 4" if not i else ""} for i in range(12)]
    (d / "a1" / "validation.json").write_text(json.dumps({"entries": ents, "summary": {
        "QA8": {"outcome": "approx", "scored": True}, "QB2": {"outcome": "mismatch", "scored": False}}}))
    rows = {r["qid"]: r for r in answer_rows([str(tmp_path / "rx-val12")])}
    assert rows["QA8"]["approx"] == 12 and abs(rows["QA8"]["worst_rel_err"] - 0.11) < 1e-9
    assert rows["QB2"]["match"] == 11 and rows["QB2"]["bad"] == ["set 0 mismatch: row counts differ: 3 vs 4"]


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_exact_set_and_float_rules_with_their_null_boundaries(tmp_path):
    _cases(tmp_path,
           case_exact_and_sets,
           case_exact_set_keys_with_metrics,
           case_float_abs,
           case_norm,
           case_columns_matched_by_name,
           case_distinct_rule,
           case_unknown_rule_and_bad_input,
           case_float_abs_metric_nulls,
           case_a_metric_null_on_both_engines_and_in_the_reference_is_skipped,
           case_a_null_on_one_side_or_a_missing_reference_row_stays_a_mismatch)


def test_top_n_any_n_and_sorted_prefix_rules(tmp_path, q38):
    _cases(tmp_path,
           case_topn_ties,
           case_topn_by_approx_metric,
           case_any_n,
           case_sorted_prefix,
           case_helper_texts,
           case_any_n_rejects_the_same_row_twice,
           case_sorted_prefix_without_the_count_is_an_error,
           case_a_reversed_direction_is_a_mismatch_even_with_equal_sets,
           case_the_approximate_top_n_reports_the_extra_os_rows,
           case_any_n_empty_answers_match,
           case_topn_ties_approx_with_measured_error,
           case_answer_rule_checks_order_counts_and_max,
           q38=q38)


def test_q13_order_may_differ_only_within_the_apdex_tolerance(tmp_path, cat):
    _cases(tmp_path,
           case_q13_order_may_differ_where_apdex_agrees_within_the_tolerance,
           case_q13_real_misorder_still_fails,
           cat=cat)


def test_percentile_rank_bands(tmp_path):
    _cases(tmp_path,
           case_the_checker_runs_the_band_references_and_records_them,
           case_a_value_outside_tolerance_and_band_still_fails,
           case_band_reference_texts_move_each_level_by_its_band)


def test_top_n_ties_rederived_offline(tmp_path):
    _cases(tmp_path,
           case_offline_rederivation_flips_only_the_projected_query,
           case_the_campaign_answer_rows_of_a_val12_run,
           case_a_sample_row_outside_the_window_or_a_different_total_is_a_mismatch)


def test_scoring_bootstrap_aa_rounds_and_summary(tmp_path):
    _cases(tmp_path,
           case_bootstrap_ci_and_tie_rule,
           case_aa_extra_round_sweep,
           case_summarize_outcomes,
           case_summary_and_geomean)


def test_gates_of_serial_ingest_validation_and_open_loop_tests(tmp_path):
    _cases(tmp_path,
           case_gates_serial_and_hooks,
           case_gates_ingest_validation_git,
           case_gates_open_loop_lag)

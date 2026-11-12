# SPDX-License-Identifier: Apache-2.0
"""C2: equivalence rules (pass and fail cases per rule), answer checker helpers, statistics and gates."""
import json
import os

import numpy as np
import pytest

from obench import answers, gates, rules, stats
from obench.backends.base import Result
from obench.rundir import Requests, write_json


def A(cols, rows):
    return {"columns": cols, "rows": rows}


def out(eq, a, b, **kw):
    return rules.compare(eq, a, b, **kw)["outcome"]


# ---------------------------------------------------------------- normalisation
def test_norm():
    assert rules.norm("2026-01-07 23:45:00") == rules.norm("2026-01-07T23:45:00.000Z") == 1767829500000
    assert rules.norm("2026-01-07 23:45:00.123") == 1767829500123
    assert rules.norm("42") == 42 and rules.norm("4.50") == 4.5 and rules.norm(True) == 1 and rules.norm(3.0) == 3
    assert rules.norm("007") == "007" and rules.norm("abc") == "abc"
    assert rules.eq_val(1, 1.0) and rules.eq_val(0.1 + 0.2, 0.3) and not rules.eq_val(1, 2)


def test_columns_matched_by_name():
    a = A(["n", "service_name"], [[3, "x"], [2, "y"]])
    b = A(["service_name", "n"], [["x", 3], ["y", 2]])
    assert out({"rule": "exact_ordered"}, a, b) == "match"
    assert out({"rule": "exact"}, a, A(["service_name", "m"], [["x", 3]])) == "mismatch"


# ---------------------------------------------------------------- exact family
def test_exact_and_sets():
    assert out({"rule": "exact"}, A(["c"], [[10]]), A(["c"], [["10"]])) == "match"
    assert out({"rule": "exact"}, A(["c"], [[10]]), A(["c"], [[11]])) == "mismatch"
    a = A(["k", "v"], [["a", 1], ["b", 2]])
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2], ["a", 1]])) == "match"
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2], ["a", 2]])) == "mismatch"
    assert out({"rule": "exact_set"}, a, A(["k", "v"], [["b", 2]])) == "mismatch"
    assert out({"rule": "exact_ordered", "key": "k"}, a, A(["k", "v"], [["b", 2], ["a", 1]])) == "mismatch"


def test_exact_set_keys_with_metrics():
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


def test_distinct_rule():
    eq = {"rule": "distinct", "key": "svc"}
    a, c = A(["svc", "pods"], [["a", 1000], ["b", 50]]), A(["svc", "pods"], [["a", 1010], ["b", 50]])
    ref = A(["svc", "pods"], [["a", 1000], ["b", 50]])
    assert out(eq, a, c, ref=ref) == "approx"
    assert out(eq, a, A(["svc", "pods"], [["a", 1030], ["b", 50]]), ref=ref) == "mismatch"   # 3% > 2%
    assert out({"rule": "distinct"}, A(["dc"], [[100]]), A(["dc"], [[101]]), ref=A(["dc"], [[100]])) == "approx"


def test_float_abs():
    eq = {"rule": "float_abs", "tolerance": 0.01}
    assert out(eq, A(["p"], [[12.34]]), A(["p"], [[12.35]])) == "match"
    assert out(eq, A(["p"], [[12.34]]), A(["p"], [[12.36]])) == "mismatch"


# ---------------------------------------------------------------- top-N with ties
def test_topn_ties():
    eq = {"rule": "topn_ties", "key": "cnt"}
    a = A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 5], ["p4", 5]])
    b = A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p5", 5], ["p3", 5]])     # tied group at the cut-off differs
    v = rules.compare(eq, a, b)
    assert v["outcome"] == "match" and v["details"]["tied_at_cutoff"] == 2
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p9", 7], ["p3", 5], ["p4", 5]])) == "mismatch"  # above cut-off
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 4], ["p4", 4]])) == "mismatch"  # cut-off value
    assert out(eq, a, A(["pod", "cnt"], [["p1", 9], ["p2", 7], ["p3", 5]])) == "mismatch"             # row count
    assert out(eq, a, A(["pod", "cnt"], [["p2", 7], ["p1", 9], ["p3", 5], ["p4", 5]])) == "mismatch"  # unsorted


def test_topn_by_approx_metric():
    eq = {"rule": "topn_by_approx_metric", "metric": "p99", "count": "n", "tolerance": "percentile"}
    ref = A(["op", "p99", "n"], [["a", 1000.0, 5000], ["b", 500.0, 5000], ["c", 460.0, 5000]])
    a = A(["op", "p99", "n"], [["a", 1010.0, 5000], ["b", 505.0, 5000]])
    b = A(["op", "p99", "n"], [["a", 990.0, 5000], ["c", 410.0, 5000]])    # b and c within 10% of the cut-off
    assert out(eq, a, b, ref=ref) == "approx"
    ref2 = A(["op", "p99", "n"], [["a", 1000.0, 5000], ["b", 900.0, 5000], ["c", 460.0, 5000]])
    assert out(eq, a, b, ref=ref2) == "mismatch"


# ---------------------------------------------------------------- row fetches
def test_any_n():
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


def test_sorted_prefix():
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


def test_unknown_rule_and_bad_input():
    assert out({"rule": "nope"}, A(["a"], []), A(["a"], [])) == "error"
    assert out({"rule": "topn_ties", "key": "c"}, A(["c"], [[None], [1]]), A(["c"], [[1], [None]])) in ("error", "mismatch")


# ---------------------------------------------------------------- checker helpers
def test_helper_texts():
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


def test_summarize_outcomes():
    es = [{"qid": "Q", "outcome": "match"}, {"qid": "Q", "outcome": "approx"}, {"qid": "R", "outcome": "match"},
          {"qid": "R", "outcome": "mismatch", "reason": "x"}, {"qid": "T", "outcome": "match", "g13": {"status": "fail"}}]
    s = answers.summarize(es)
    assert s["Q"]["outcome"] == "approx" and s["Q"]["scored"]
    assert s["R"]["outcome"] == "mismatch" and not s["R"]["scored"]
    assert s["T"]["outcome"] == "match" and not s["T"]["scored"]


# ---------------------------------------------------------------- statistics
def test_summary_and_geomean():
    s = stats.summary([1, 2, 3, 4, 100])
    assert s["median"] == 3 and s["max"] == 100 and s["n"] == 5
    assert stats.geomean([1, 4]) == pytest.approx(2.0)
    assert stats.pct(range(101), 99) == pytest.approx(99.0)


def test_bootstrap_ci_and_tie_rule():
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


def test_aa_extra_round_sweep():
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


def test_gates_serial_and_hooks(tmp_path):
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


def test_gates_open_loop_lag(tmp_path):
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


def test_gates_ingest_validation_git(tmp_path):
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

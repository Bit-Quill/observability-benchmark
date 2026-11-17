# SPDX-License-Identifier: Apache-2.0
"""D-114: the merged campaign figures use the queries every scored round kept; the reproduction round (P4) is shown
apart, over the same query set, against the rounds' CIs."""
import json
import math
from pathlib import Path

import numpy as np

from obench.report import campaign as C

ROOT = Path(__file__).resolve().parents[2]


def _run(rid, ratios, scored, excluded=None, boots=None, own=None):
    return {"run_id": rid, "per_query": {q: {"ratio": r} for q, r in ratios.items()}, "scored_ids": scored,
            "excluded": excluded or {}, "_boots": boots or {}, "overall": own, "categories": {},
            "ingest": {"os": {"rows_per_s": 1.0}, "ch": {"rows_per_s": 1.0}}}


def _g(v):
    return math.exp(sum(math.log(x) for x in v) / len(v))


def test_merged_figures_use_the_queries_every_round_kept():
    ratios = {"Q1": 2.0, "Q3": 1.0, "Q5": 4.0}
    a = _run("a", ratios, ["Q1", "Q3", "Q5"], own={"geomean": _g([2.0, 1.0, 4.0]), "n": 3})
    b = _run("b", dict(ratios, Q5=5.0), ["Q1", "Q3"], {"Q5": "TC-VAL-01 mismatch in 1 of 3 literal sets: p95"},
             own={"geomean": _g([2.0, 1.0]), "n": 2})
    c = _run("c", dict(ratios, Q3=1.5), ["Q1", "Q3", "Q5"], own={"geomean": _g([2.0, 1.5, 4.0]), "n": 3})
    mg = C.merge([a, b, c])
    assert mg["common"]["ids"] == ["Q1", "Q3"]
    per = [_g([2.0, 1.0]), _g([2.0, 1.0]), _g([2.0, 1.5])]
    assert all(abs(x - y) < 1e-12 for x, y in zip(mg["overall"]["per_stack"], per))
    assert abs(mg["overall"]["geomean"] - _g(per)) < 1e-12
    assert abs(mg["overall"]["spread"] - per[2] / per[0]) < 1e-12
    # each round's own-set figure is kept beside the merged one, not merged
    assert mg["overall"]["per_stack_own"] == [a["overall"]["geomean"], b["overall"]["geomean"], c["overall"]["geomean"]]
    assert mg["overall"]["n_own"] == [3, 2, 3] and mg["overall"]["n"] == 2
    # per category: the catalog's categories of the common queries only
    from obench.report import categories as CATS
    for k, v in mg["categories"].items():
        assert set(CATS.members(["Q1", "Q3"], k)), k
    rows = C.exclusion_rows([a, b, c], mg["common"]["ids"])
    assert rows == [{"qid": "Q5", "per_run": [None, "TC-VAL-01 mismatch in 1 of 3 literal sets: p95", None]}]


def test_a_further_run_bounds_the_common_set_and_a_missing_ratio_is_named():
    a = _run("a", {"Q1": 2.0, "Q2": 3.0, "Q4": 1.0}, None)          # gate did not run: every compared query kept
    r = _run("r", {"Q1": 2.0, "Q2": 3.0}, ["Q1"], {"Q2": "TC-VAL-02 G-20: empty answers in 9 of 12 literal sets"})
    mg = C.merge([a], also=[r])
    assert mg["common"]["ids"] == ["Q1"] and abs(mg["overall"]["geomean"] - 2.0) < 1e-12
    rows = C.exclusion_rows([a, r], mg["common"]["ids"])
    assert rows[0] == {"qid": "Q2", "per_run": [None, "TC-VAL-02 G-20: empty answers in 9 of 12 literal sets"]}
    assert rows[1] == {"qid": "Q4", "per_run": [None, "no hot latency on both systems"]}


def test_common_set_ci_from_the_per_query_replicates():
    rng = np.random.default_rng(1)
    b1, b2 = 2.0 * np.exp(rng.normal(0, 0.05, 500)), 1.0 * np.exp(rng.normal(0, 0.05, 500))
    run = _run("a", {"Q1": 2.0, "Q2": 1.0, "Q3": 9.0}, ["Q1", "Q2", "Q3"], boots={"Q1": b1, "Q2": b2})
    s = C.set_score(run, ["Q1", "Q2"])
    gb = np.exp((np.log(b1) + np.log(b2)) / 2)
    assert s["n"] == 2 and abs(s["geomean"] - 2 ** 0.5) < 1e-12
    assert abs(s["lo"] - np.percentile(gb, 2.5)) < 1e-12 and abs(s["hi"] - np.percentile(gb, 97.5)) < 1e-12
    assert C.set_score(run, ["Q1", "Q3"])["lo"] is None           # Q3 has no replicates: no CI, value still given


def test_p4_verdict():
    cis = [[1.9, 2.1], [2.0, 2.2], [1.95, 2.15]]
    assert C.p4_verdict(2.05, [2.0, 2.1, 2.05], cis) == "inside every round's CI"
    v = C.p4_verdict(2.4, [2.0, 2.1, 2.05], cis)
    assert v.startswith("difference reported: +") and "inside 0 of 3 rounds' CIs" in v
    assert C.p4_verdict(150.0, [100.0, 200.0, 160.0], None).startswith("inside the rounds' range")
    assert "outside the rounds' range" in C.p4_verdict(90.0, [100.0, 200.0, 160.0], None)
    assert C.p4_verdict(None, [1.0], cis) == "n/a"


def test_campaign_page_common_set_exclusions_and_repro(tmp_path, monkeypatch):
    """Synthetic runs whose answer gates kept different queries; the reproduction round through the CLI."""
    from obench import cli
    plan = str(ROOT / "plans" / "smoke-S.yaml")
    rr = tmp_path / "runs"
    for rid in ("s1", "s2", "rep", "rep-tp"):
        assert cli.main(["run", "--plan", plan, "--env", "fake", "--runs", str(rr), "--run-id", rid,
                         "--only", "TC-ING-01,TC-SER-01", "--query", "Q7,Q26,Q19"]) == 0
    real = C.gate_view
    drop = {"s1": {}, "s2": {"Q26": "TC-VAL-01 mismatch in 1 of 3 literal sets: x"}, "rep": {},
            "rep-tp": {}}

    def gate(m):
        g = real(m)
        ex = drop[m.id]
        g["scored_ids"] = sorted(q for q in g["boots"] if q not in ex)
        g["excluded"] = ex
        return g
    monkeypatch.setattr(C, "gate_view", gate)
    out = tmp_path / "camp"
    assert cli.main(["report", "--campaign", str(rr / "s1"), str(rr / "s2"), "--out", str(out),
                     "--repro", str(rr / "rep"), "--repro-post", str(rr / "rep-tp")]) == 0
    d = json.loads((out / "campaign-report.json").read_text())
    mg = d["merged"]
    assert mg["common"]["ids"] == ["Q7", "Q19"] and mg["overall"]["n"] == 2
    s1 = d["runs"][0]
    assert s1["overall"]["n"] == 3 and mg["overall"]["per_stack_own"][0] == s1["overall"]["geomean"]
    assert all(c[0] is not None and c[0] <= v <= c[1] for v, c in zip(mg["overall"]["per_stack"],
                                                                      mg["overall"]["per_stack_ci"]))
    assert d["exclusions"] == [{"qid": "Q26", "per_run": [None, "TC-VAL-01 mismatch in 1 of 3 literal sets: x",
                                                          None]}]
    p4 = d["repro"]["p4"]
    assert p4["common_ids"] == ["Q7", "Q19"] and p4["rows"][0]["figure"] == "overall (2 queries)"
    assert p4["rows"][0]["verdict"] and "_boots" not in d["repro"]
    page = (out / "index.html").read_text()
    assert "Reproduction round (P4, not scored)" in page and "Query set across rounds" in page
    assert "P4 verdict" in page and "own set" in page

# SPDX-License-Identifier: Apache-2.0
"""D-114: the merged campaign figures use the queries every scored round kept; the reproduction round (P4) is shown
apart, over the same query set, against the rounds' CIs."""
import json
import math
from pathlib import Path

import numpy as np

from obench.report import campaign as C

ROOT = Path(__file__).resolve().parents[2]


def _run(rid, ratios, scored, excluded=None, boots=None, own=None, empty=()):
    """excluded: {query: the gate's reason} for the queries the answer gate left out; empty: the G-20 ones."""
    excluded = excluded or {}
    return {"run_id": rid, "per_query": {q: {"ratio": r} for q, r in ratios.items()}, "scored_ids": scored,
            "excluded": {"answers": sorted(excluded), "empty": list(empty)},
            "exclusion_reasons": dict(excluded), "_boots": boots or {}, "overall": own, "categories": {},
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
    assert rows == [{"qid": "Q5", "per_run": [None, "answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: p95",
                                              None]}]


def test_a_further_run_bounds_the_common_set_and_a_missing_ratio_is_named():
    a = _run("a", {"Q1": 2.0, "Q2": 3.0, "Q4": 1.0}, None)          # gate did not run: every compared query kept
    r = _run("r", {"Q1": 2.0, "Q2": 3.0}, ["Q1"], empty=["Q2"])
    r["exclusion_reasons"]["Q2"] = "TC-VAL-02 G-20: empty answers in 9 of 12 literal sets"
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

    def gate(m, recorded=None):
        g = real(m, recorded)
        ex = drop[m.id]
        g["scored_ids"] = sorted(q for q in g["boots"] if q not in ex)
        g["excluded"], g["reasons"] = {"answers": sorted(ex), "empty": []}, dict(ex)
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
    assert d["exclusions"] == [{"qid": "Q26", "per_run": [
        None, "answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: x", None]}]
    p4 = d["repro"]["p4"]
    assert p4["common_ids"] == ["Q7", "Q19"] and p4["rows"][0]["figure"] == "overall (2 queries)"
    assert p4["rows"][0]["verdict"] and "_boots" not in d["repro"]
    page = (out / "index.html").read_text()
    assert "Reproduction round (P4, not scored)" in page and "Query set across rounds" in page
    assert "P4 verdict" in page and "own set" in page


def _rj(p):
    return json.loads(p.read_text())


def _wj(p, d):
    p.write_text(json.dumps(d))


def test_exclusion_table_agrees_with_the_run_summary(tmp_path):
    """The merged report's exclusions are the run summary's lists: from the validation summaries (a query that failed
    to run on one system and has no hot samples is listed under the answer gate), the G-20 ones apart; the round's
    report.json records them, and the merged report reads them from there."""
    import shutil
    from obench import catalog, cli
    plan = str(ROOT / "plans" / "quick.yaml")
    root = tmp_path / "runs"
    for rid in ("a", "b"):
        assert cli.main(["run", "--plan", plan, "--tier", "XS", "--round-index", "1", "--only",
                         "TC-VAL-01,TC-VAL-02,TC-SER-01", "--env", "fake", "--runs", str(root), "--run-id", rid]) == 0
    run = root / "b"
    shutil.rmtree(run / "report", ignore_errors=True)
    v1, v2 = run / "r1-TC-VAL-01-both" / "a1" / "validation.json", run / "r1-TC-VAL-02-both" / "a1" / "validation.json"
    doc = _rj(v1)
    qs = [q for q in catalog.load().scored_only(catalog.load().ids()) if doc["summary"].get(q, {}).get("scored")]
    mismatch, failed, empty, big = qs[0], qs[1], qs[2], qs[3]
    doc["summary"][mismatch].update(outcome="mismatch", scored=False, reasons=["p95_ms outside 10%"])
    doc["summary"][failed].update(outcome="error", scored=False)
    doc["summary"][big].update(scored=False, g13="fail")          # the answers agree; G-13 left it out
    _wj(v1, doc)
    res_p = run / "r1-TC-SER-01-os" / "a1" / "result.json"         # no hot samples: it failed on OS-OPT
    res = _rj(res_p)
    res["queries"].pop(failed)
    _wj(res_p, res)
    doc = _rj(v2)
    doc["summary"][empty].update(g20="fail", reasons=["G-20: empty answers in 9 of 12 literal sets (limit 50%)"])
    _wj(v2, doc)
    assert cli.main(["report", "b", "--runs", str(root)]) == 0
    summary = (run / "report" / "summary.md").read_text()
    assert "- Excluded by the answer gate: %s, %s, %s\n" % (mismatch, failed, big) in summary
    assert "- Not scored, answers empty on both systems (G-20): %s\n" % empty in summary
    assert _rj(run / "report" / "report.json")["excluded"] == {"answers": [mismatch, failed, big], "empty": [empty]}
    out = tmp_path / "camp"
    assert cli.main(["report", "--campaign", str(root / "a"), str(run), "--out", str(out)]) == 0
    d = _rj(out / "campaign-report.json")
    assert d["runs"][1]["excluded"] == {"answers": [mismatch, failed, big], "empty": [empty]}
    rows = {x["qid"]: x["per_run"] for x in d["exclusions"]}
    assert set(rows) == {mismatch, failed, empty, big} and all(v[0] is None for v in rows.values())
    assert rows[mismatch][1].startswith("answer gate: TC-VAL-01 mismatch") and "p95_ms outside 10%" in rows[mismatch][1]
    assert rows[failed][1].startswith("answer gate: TC-VAL-01 error")
    assert rows[big][1] == "answer gate: TC-VAL-01 G-13 failed: result size or join limit (D-33, D-35)"
    assert rows[empty][1] == "TC-VAL-02 G-20: empty answers in 9 of 12 literal sets (limit 50%)"
    assert set(d["merged"]["common"]["ids"]).isdisjoint({mismatch, failed, empty})


def test_run_summary_uses_the_recorded_gates_of_a_run_synced_without_telemetry(tmp_path):
    """The engine's merged report syncs a run without its telemetry when disk is short (D-113). Gates judged again
    on that copy fail G-10, the unit drops out of scoring and the merged figures lose their confidence intervals; the
    run summary reads the gate verdicts each attempt recorded instead."""
    import shutil
    from obench import cli
    plan = str(ROOT / "plans" / "smoke-S.yaml")
    rr = tmp_path / "runs"
    assert cli.main(["run", "--plan", plan, "--env", "fake", "--runs", str(rr), "--run-id", "s1",
                     "--only", "TC-ING-01,TC-SER-01", "--query", "Q7,Q26,Q19"]) == 0
    full = C.run_summary(str(rr / "s1"), str(tmp_path / "b1"))
    assert full["_boots"]
    gone = 0
    for tel in (rr / "s1").glob("*-TC-SER-01-*/a*/telemetry"):
        shutil.rmtree(tel)
        gone += 1
    assert gone
    s = C.run_summary(str(rr / "s1"), str(tmp_path / "b2"))
    assert sorted(s["_boots"]) == sorted(full["_boots"])
    ids = sorted(s["_boots"])
    sc = C.set_score(s, ids)
    assert sc["lo"] is not None and sc["lo"] <= sc["geomean"] <= sc["hi"]


def test_a_run_that_scored_no_query_does_not_empty_the_common_set():
    """A round or reproduction round that halted during its load has no serial ratios. It is named as unscored and
    left out, so the other rounds keep their merged figures."""
    a = _run("a", {"Q1": 2.0, "Q3": 1.0}, ["Q1", "Q3"])
    b = _run("b", {"Q1": 3.0, "Q3": 1.0}, ["Q1", "Q3"])
    h = _run("h", {}, None)                                           # halted while loading
    mg = C.merge([a, b, h])
    assert mg["common"]["ids"] == ["Q1", "Q3"] and mg["common"]["unscored"] == ["h"]
    assert abs(mg["overall"]["geomean"] - _g([_g([2.0, 1.0]), _g([3.0, 1.0])])) < 1e-12
    mr = C.merge([a, b], also=[h])                                    # the same run as the reproduction round
    assert mr["common"]["ids"] == ["Q1", "Q3"] and mr["common"]["unscored"] == ["h"]
    assert C.p4_verdict(C.set_score(h, mr["common"]["ids"]), mr["overall"]["per_stack"], None) == "n/a"
    assert "Scored no query" in C.exclusions_html([a, b, h], mg, [], False)


def test_run_summary_of_a_halted_run_synced_without_telemetry_uses_the_recorded_gates(tmp_path, monkeypatch):
    """A halted run has no report.json. The report built for it reads the gate verdicts its attempts recorded, so a
    copy synced without telemetry (D-113) keeps its ClickHouse serial units and their ratios."""
    import shutil
    from obench import cli
    plan = str(ROOT / "plans" / "smoke-S.yaml")
    rr = tmp_path / "runs"
    assert cli.main(["run", "--plan", plan, "--env", "fake", "--runs", str(rr), "--run-id", "s1",
                     "--only", "TC-ING-01,TC-SER-01", "--query", "Q7,Q26,Q19"]) == 0
    full = C.run_summary(str(rr / "s1"), str(tmp_path / "b1"))
    assert full["_boots"] and full["per_query"]
    shutil.rmtree(rr / "s1" / "report")                               # halted: the conductor built no report
    import pyarrow as pa
    import pyarrow.parquet as pq
    gone = 0
    for tel in (rr / "s1").glob("*-TC-SER-01-*/a*/telemetry"):
        shutil.rmtree(tel)
        gone += 1
        if "-ch/" in str(tel):        # the reads-only sync keeps only the ClickHouse query logs, which G-10 does not judge
            tel.mkdir()
            pq.write_table(pa.table({"query_id": ["x"]}), str(tel / "ch_query_log.parquet"))
    assert gone
    from obench import gates
    monkeypatch.setattr(gates, "G10_MIN_SPAN_S", 0.0)                 # fake units are shorter than a real one
    s = C.run_summary(str(rr / "s1"), str(tmp_path / "b2"))
    assert sorted(s["_boots"]) == sorted(full["_boots"])
    assert C.kept(s) == C.kept(full)

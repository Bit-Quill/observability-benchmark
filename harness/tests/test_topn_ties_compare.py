# SPDX-License-Identifier: Apache-2.0
"""topn_ties with `compare` (a top-N of groups with a free sample row, QB14): the rows are compared on the group
column and the key only, after every sample row's timestamp is checked inside the window. Synthetic values."""
import os

from obench import catalog
from obench.answers import resolved_eq
from obench.rules import compare

COLS = ["@timestamp", "body", "resource.attributes.k8s.pod.name", "row_id", "pod_total"]
EQ = {"rule": "topn_ties", "key": "pod_total", "compare": ["resource.attributes.k8s.pod.name", "pod_total"],
      "sample_time": "@timestamp", "sample_t0": "${t0}", "sample_t1": "${t1}"}
LIT = {"t0": "2026-01-01 10:00:00.000", "t1": "2026-01-01 10:15:00.000"}


def _ans(rows):
    return {"columns": COLS, "rows": rows}


def _pods(samples):
    return [[ts, "b-%s" % pod, pod, rid, n] for (pod, n), (ts, rid) in zip([("pod-a", 3000), ("pod-b", 2500),
                                                                           ("pod-c", 1200)], samples)]


def test_same_pods_and_totals_with_different_sample_rows_match():
    os_rows = _pods([("2026-01-01 10:01:00.000", 11), ("2026-01-01 10:02:00.000", 12), ("2026-01-01 10:03:00", 13)])
    ch_rows = _pods([("2026-01-01T10:09:00.500Z", 91), ("2026-01-01 10:14:59.999", 92), ("2026-01-01 10:00:00", 93)])
    v = compare(resolved_eq(EQ, LIT), _ans(os_rows), _ans(ch_rows))
    assert v["outcome"] == "match", v
    # without the projection (the old comparison) the different sample rows made it a mismatch
    assert compare({"rule": "topn_ties", "key": "pod_total"}, _ans(os_rows), _ans(ch_rows))["outcome"] == "mismatch"


def test_a_sample_row_outside_the_window_or_a_different_total_is_a_mismatch():
    good = _pods([("2026-01-01 10:01:00", 1), ("2026-01-01 10:02:00", 2), ("2026-01-01 10:03:00", 3)])
    late = _pods([("2026-01-01 10:01:00", 1), ("2026-01-01 10:16:00", 2), ("2026-01-01 10:03:00", 3)])
    v = compare(resolved_eq(EQ, LIT), _ans(good), _ans(late))
    assert v["outcome"] == "mismatch" and "outside the window" in v["reason"]
    other = [r[:] for r in good]
    other[1][4] = 2400
    other[1][2] = "pod-x"
    v = compare(resolved_eq(EQ, LIT), _ans(good), _ans(other))
    assert v["outcome"] in ("mismatch", "approx") and v["outcome"] != "match"


def test_qb14_in_the_catalog_uses_the_projection():
    q = catalog.load().get("Q40")                     # D-104: QB14 of the OTel set
    eq = resolved_eq(q.equivalence, LIT)
    assert eq["compare"] == ["resource.attributes.k8s.pod.name", "pod_total"] and eq["sample_t1"] == LIT["t1"]
    assert q.meta["source"] == "QB14" and "head 10" in q.text("os", "ppl") and "LIMIT 10" in q.text("ch", "chsql")


def test_offline_rederivation_flips_only_the_projected_query():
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
        return {"columns": full, "rows": [[r[COLS.index(c)] if c in COLS else "x" for c in full] for r in a["rows"]]}
    ans = {("Q40", 0, "os"): _full(good), ("Q40", 0, "ch"): _full(other),
           ("QB13", 0, "os"): _ans(good), ("QB13", 0, "ch"): _ans(other)}
    new, changes = rederive(val, ans, catalog.load())
    assert [c["qid"] for c in changes] == ["Q40"] and changes[0]["new"] == "match"
    assert new["summary"]["Q40"]["scored"] and new["summary"]["Q18"]["outcome"] == "error"
    assert new["entries"][1]["rederived"] is False                  # no archived answers: verdict kept
    # a source id of a run before D-104 that the catalog no longer has keeps its verdict
    assert new["entries"][3]["rederived"] is False and new["entries"][3]["outcome"] == "match"
    assert "D-104" in new["entries"][3]["rederive_note"]


def test_val12_plan_and_the_campaign_answer_rows(tmp_path):
    import json
    from obench.cli import load_plan
    from obench.report.campaign import answer_rows
    from obench.select import Selection, build_steps
    plan, _ = load_plan(os.path.join(catalog.REPO_ROOT, "plans", "m-core-q-val12.yaml"))
    steps = build_steps(plan, Selection.from_args(round_index=2, reuse_load=True))
    assert [s.key for s in steps] == ["r2-TC-VAL-02"] and steps[0].units() == ["r2-TC-VAL-02-both"]
    assert plan.tests[0].params["literal_sets"] == 12 and len(steps[0].queries) == 20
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

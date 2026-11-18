# SPDX-License-Identifier: Apache-2.0
"""Answer evidence (D-121, obench.evidence, obench.report.evidence): the check record describes each comparison
without changing its verdict; ties and any_n rows are marked as allowed to differ; the same literal values give the
same digest in every round; the round report shows the texts, both answers and the gate values, also for runs whose
validation.json predates the record."""
import json
import os

import pytest

from obench import catalog, cli, evidence, rules
from obench.report import evidence as rev
from obench.report.build import build

QUICK = os.path.join(catalog.REPO_ROOT, "plans", "quick.yaml")


def A(cols, rows):
    return {"columns": cols, "rows": rows}


def test_ordered_mismatch_names_the_rows_and_columns():
    eq = {"rule": "exact_ordered"}
    o = A(["span_count", "trace_id"], [[80, "a"], [78, "b"]])
    c = A(["trace_id", "span_count"], [["x", 169], ["y", 169]])
    v = rules.compare(eq, o, c)
    r = evidence.record(eq, o, c, outcome=v["outcome"], keep=5)
    assert v["outcome"] == "mismatch"
    assert r["columns"] == ["span_count", "trace_id"] and r["pairing"] == "position"
    assert r["differing_rows"] == 2 and r["per_column"]["span_count"]["differ"] == 2
    assert r["per_column"]["span_count"]["max_abs"] == 91
    assert r["differing"][0]["os"] == [80, "a"] and r["differing"][0]["ch"] == [169, "x"]
    assert r["sample"][0]["cls"] == [evidence.DIFF, evidence.DIFF]


def test_identical_answers_in_another_format_are_identical():
    eq = {"rule": "exact"}
    o = A(["t", "n"], [["2026-01-07 21:20:37.203", "5"]])
    c = A(["t", "n"], [["2026-01-07 21:20:37.203000000", 5]])
    r = evidence.record(eq, o, c, outcome=rules.compare(eq, o, c)["outcome"], keep=5)
    assert r["differing_rows"] == 0 and r["sample"][0]["cls"] == [evidence.SAME] * 2
    assert r["hash"]["os"] == r["hash"]["ch"]


def test_percentile_within_tolerance_reports_the_error_against_the_exact_value():
    eq = {"rule": "exact_set_keys", "keys": ["svc"], "metrics": {"p99": "percentile"}, "count": "n"}
    o = A(["svc", "p99", "n"], [["a", 105.0, 5000]])
    c = A(["svc", "p99", "n"], [["a", 98.0, 5000]])
    ref = A(["svc", "p99", "n"], [["a", 100.0, 5000]])
    v = rules.compare(eq, o, c, ref=ref)
    r = evidence.record(eq, o, c, ref=ref, outcome=v["outcome"], keep=5)
    assert v["outcome"] == "approx" and r["pairing"] == "keys"
    p = r["per_column"]["p99"]
    assert p["within"] == 1 and p["max_rel_os"] == 0.05 and p["max_rel_ch"] == 0.02
    assert r["sample"][0]["ref"] == ["a", 100.0, 5000] and r["differing_rows"] == 0


def test_rows_tied_at_the_cut_off_are_allowed_to_differ():
    eq = {"rule": "topn_ties", "key": "n"}
    o = A(["svc", "n"], [["a", 9], ["b", 5], ["c", 5]])
    c = A(["svc", "n"], [["a", 9], ["d", 5], ["b", 5]])
    v = rules.compare(eq, o, c)
    r = evidence.record(eq, o, c, outcome=v["outcome"], keep=10)
    assert v["outcome"] == "match"
    assert r["differing_rows"] == 0 and r["free_rows"] == 1
    assert any(evidence.FREE in x["cls"] for x in r["sample"])


def test_any_n_rows_need_not_coincide():
    eq = {"rule": "any_n", "n": 2}
    o = A(["row_id", "body"], [[1, "x"], [2, "y"]])
    c = A(["row_id", "body"], [[3, "z"], [1, "x"]])
    r = evidence.record(eq, o, c, pred={"count": 10, "fetched": {"os": o, "ch": c}}, outcome="match", keep=5)
    assert r["pairing"] == "keys" and r["differing_rows"] == 0 and r["free_rows"] == 2
    assert r["predicate_rows"] == 10 and r["rows_fetched"] == {"os": 2, "ch": 2}


def test_columns_that_differ_are_reported_not_raised():
    r = evidence.record({"rule": "exact"}, A(["a"], [[1]]), A(["b"], [[1]]))
    assert "columns differ" in r["error"]


def test_signature_ignores_the_load_names():
    a = {"t0": "2026-01-01 00:00:00", "load": "r1", "clickhouse_database": "obench_r1", "os_logs": "x"}
    b = dict(a, load="r2", clickhouse_database="obench_r2", os_logs="y")
    assert evidence.literal_signature(a) == evidence.literal_signature(b)
    assert evidence.literal_signature(a) != evidence.literal_signature(dict(a, t0="2026-01-02 00:00:00"))


def _set(run, rnd, h, rule="exact"):
    return {"run": run, "round": rnd, "invariants": None, "summary": {}, "sets": [
        {"qid": "Q1", "signature": "s1", "test": "TC-VAL-01", "rule": rule, "record": {"hash": h}}]}


def test_agreement_across_rounds():
    same = rev.agreement([_set("a", 1, {"os": "1", "ch": "2"}), _set("b", 2, {"os": "1", "ch": "2"})])["Q1"]
    assert same["repeated"] == 1 and same["same"] == {"os": 1, "ch": 1} and not same["differ"]
    diff = rev.agreement([_set("a", 1, {"os": "1", "ch": "2"}), _set("b", 2, {"os": "9", "ch": "2"})])["Q1"]
    assert diff["same"] == {"os": 0, "ch": 1} and "OS-OPT answers differ" in diff["differ"][0]
    one = rev.agreement([_set("a", 1, {"os": "1", "ch": "2"})])["Q1"]
    assert one["repeated"] == 0


def test_rule_text_states_the_tolerances():
    t = evidence.rule_text({"rule": "exact_set_keys", "keys": ["svc"], "metrics": {"p99": "percentile"}})
    assert "10%" in t and "quantileExact" in t and "svc" in t
    assert "fetched again" in evidence.rule_text({"rule": "any_n", "n": 100})


@pytest.fixture(scope="module")
def val_run(tmp_path_factory):
    os.environ["OBENCH_BOOT"] = "200"
    runs = str(tmp_path_factory.mktemp("evruns"))
    assert cli.main(["run", "--plan", QUICK, "--tier", "XS", "--round-index", "1", "--only",
                     "TC-SER-01,TC-VAL-01", "--env", "fake", "--runs", runs, "--run-id", "ev1"]) == 0
    return os.path.join(runs, "ev1")


def _val(run):
    d = os.path.join(run, "r1-TC-VAL-01-both")
    a = sorted(x for x in os.listdir(d) if x.startswith("a"))[-1]
    return os.path.join(d, a, "validation.json")


def test_new_runs_store_texts_and_the_check_record(val_run):
    v = json.load(open(_val(val_run)))
    ok = [e for e in v["entries"] if e["outcome"] in ("match", "approx")]
    assert ok and all(e["texts"]["os"] and e["texts"]["ch"] for e in ok)
    assert all("per_column" in e["check"] and "hash" in e["check"] for e in ok)


def test_round_report_shows_the_evidence(val_run, tmp_path):
    out = tmp_path / "rep"
    build(val_run, str(out))
    html = (out / "index.html").read_text()
    assert "Answer validation per query (D-121)" in html and "PPL sent to OS-OPT" in html
    assert 'class="ev-t"' in html and "ex-G-13" in html and "Rows matched" in html
    idx = json.loads((out / "evidence.json").read_text())
    f = idx["files"][0]
    assert f["file"] == "evidence-ev1-r1.json" and f["rows_per_answer"] == 20
    doc = json.loads((out / f["file"]).read_text())
    s = doc["sets"]
    assert s and all("record" in x and "texts" in x for x in s)
    assert any(x["record"].get("rows_shown") for x in s)


def test_archived_runs_get_the_evidence_rebuilt(val_run, tmp_path):
    p = _val(val_run)
    v = json.load(open(p))
    for e in v["entries"]:
        e.pop("texts", None)
        e.pop("check", None)
    with open(p, "w") as f:
        json.dump(v, f)
    rounds = rev.load_run(val_run, catalog.load())
    s = [x for x in rounds[0]["sets"] if x["answers_saved"]]
    assert s and all(x["texts"]["source"] == "rendered" and x["texts"]["os"] for x in s)
    assert all(x["record"].get("hash") for x in s)
    out = tmp_path / "rep2"
    build(val_run, str(out))
    assert "PPL sent to OS-OPT" in (out / "index.html").read_text()

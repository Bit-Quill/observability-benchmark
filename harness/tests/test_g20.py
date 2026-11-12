# SPDX-License-Identifier: Apache-2.0
"""G-20 (D-98): every TC-VAL-02 of the scored plans applies the gate and runs before any timed test, the gate is
written for the unit, and a query that fails it is left out of the round's scored set (round report and campaign
readings alike)."""
import json
import os

import pytest

from obench import answers, catalog, cli, gates, plan
from obench.report import build, readings

PLANS = os.path.join(catalog.REPO_ROOT, "plans")
TIMED = {"serial", "first_run", "aa", "sweep", "saturation_probe"}


@pytest.fixture(scope="module")
def cat():
    return catalog.load()


@pytest.mark.parametrize("name,queries", [("headline-T0.yaml", 63), ("m-core-q.yaml", 27)])
def test_scored_plans_run_tc_val_02_with_g20_before_timing(cat, name, queries):
    p = plan.load(os.path.join(PLANS, name), cat, cli.executor_types())
    ids = [t.id for t in p.tests]
    v2 = p.test("TC-VAL-02")
    assert v2.params.get("g20_max_empty") == 0.25 and v2.params["literal_sets"] == 12
    assert len(v2.queries) == queries
    assert ids.index("TC-VAL-02") == ids.index("TC-VAL-01") + 1
    first_timed = min(i for i, t in enumerate(p.tests) if t.type in TIMED)
    assert ids.index("TC-VAL-02") < first_timed


def _entry(qid, rows, lk):
    ok = {"status": "ok", "n_rows": rows}
    return {"qid": qid, "suite": "Q", "outcome": "match", "literal_key": lk, "os": dict(ok), "ch": dict(ok)}


def _validation(max_empty):
    # QA1 answers nothing in 3 of 4 literal sets (75%), QA2 in 1 of 4 (25%, at the limit, passes)
    ents = [_entry("QA1", 0, "a"), _entry("QA1", 0, "b"), _entry("QA1", 0, "c"), _entry("QA1", 5, "d"),
            _entry("QA2", 0, "a"), _entry("QA2", 3, "b"), _entry("QA2", 3, "c"), _entry("QA2", 3, "d")]
    return {"entries": ents, "summary": answers.summarize(ents, max_empty)}


def _unit(run, name, validation):
    ad = os.path.join(run, name, "a1")
    os.makedirs(ad, exist_ok=True)
    json.dump({"current": 1, "attempts": [{"attempt": 1, "status": "done"}]},
              open(os.path.join(run, name, "manifest.json"), "w"))
    json.dump(validation, open(os.path.join(ad, "validation.json"), "w"))
    return ad


def test_gate_written_non_blocking_and_only_where_applied(tmp_path):
    ad = _unit(str(tmp_path), "r1-TC-VAL-02-both", _validation(0.25))
    g = [r for r in gates.evaluate(ad, {"type": "validate"}) if r["gate"] == "G-20"]
    assert len(g) == 1 and g[0]["status"] == "fail" and g[0]["excluded"] == ["QA1"] and not g[0]["blocking"]
    assert gates.blocking_failures(g) == []
    ad1 = _unit(str(tmp_path), "r1-TC-VAL-01-both", _validation(None))   # TC-VAL-01 does not apply G-20
    assert not [r for r in gates.evaluate(ad1, {"type": "validate"}) if r["gate"] == "G-20"]


def test_g20_failure_leaves_the_scored_set(tmp_path):
    run = str(tmp_path)
    _unit(run, "r1-TC-VAL-01-both", _validation(None))
    assert readings.scored_ids(run, 1) == ["QA1", "QA2"]
    _unit(run, "r1-TC-VAL-02-both", _validation(0.25))
    assert readings.scored_ids(run, 1) == ["QA2"]

    class M:   # the two RunModel reads Report._scored uses
        def validation(self, r):
            return _validation(None)

        def g20_failed(self, r):
            return {"QA1"} if r == 2 else set()

    rep = build.Report.__new__(build.Report)
    rep.m = M()
    sc, note = rep._scored([1, 2])
    assert sc == {"QA2"} and "G-20" in note and "QA1" in note
    sc, note = rep._scored([1])
    assert sc == {"QA1", "QA2"} and "G-20" not in note

# SPDX-License-Identifier: Apache-2.0
"""D-232..D-240: the fourth round of report wording fixes, each a label the values already had. An answer-check
mismatch by its literal sets (D-232); failed warm-up executions, recorded and not scored (D-233); the restart apart
from the halted hours (D-234); an all-data external domain's manager-eligible nodes as the owner's declaration
(D-237); a direct difference whose normalised interval includes 1 (D-240). The view-only labels (D-235, D-236,
D-238, D-239) are tested in mission-control/src/compare-view.test.ts. Made-up values only."""
import os

import pytest

from obench import serialfail
from obench.campaign import campreport
from obench.report import campaign, compare as C, concise


# ------------------------------------------------------------------ D-232
def test_a_mismatch_counts_its_literal_sets_and_names_the_others():
    t = "answer gate: TC-VAL-01 mismatch in 2 of 3 literal sets (the other 1 approx): p50 outside 10%"
    assert C.reason([t]) == "The two systems return different answers in 2 of 3 literal sets, the other 1 approx " \
                            "(TC-VAL-01)."
    assert C.short_reasons(C.reason([t])) == ["answers differ in 2 of 3 sets, the other 1 approx"]
    assert C.reason(["answer gate: TC-VAL-01 mismatch in 3 of 3 literal sets: row 0 differs; row 0 differs"]) == \
        "The two systems return different answers in 3 of 3 literal sets (TC-VAL-01)."
    assert "different answers in 2 of 3 literal sets, the other 1 approx (TC-VAL-01)" in concise.reason([t])
    # D-208's mismatch with errors keeps its own wording
    both = "answer gate: TC-VAL-01 mismatch in 3 of 3 literal sets (2 error, 1 mismatch): execution failed: os error"
    assert C.reason([both]).startswith("The two systems return different answers in 1 of 3 literal sets, and")


def test_the_merged_reason_names_the_sets_that_passed():
    assert campaign.passed_sets({"outcomes": ["mismatch", "approx", "mismatch"]}) == " (the other 1 approx)"
    assert campaign.passed_sets({"outcomes": ["mismatch", "match", "approx"]}) == " (the other 1 match, 1 approx)"
    assert campaign.passed_sets({"outcomes": ["mismatch"] * 3}) == ""


# ------------------------------------------------------------------ D-233
def test_failed_warm_ups_are_counted_from_the_unit_records(tmp_path):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq
    a = tmp_path / "os"
    a.mkdir()
    rows = [{"qid": "Q9", "purpose": "warmup", "iter": i, "status": "rejected" if i < 3 else "ok",
             "http_status": 429 if i < 3 else 200, "error": None, "latency_ms": 1.0, "t_start_ns": i}
            for i in range(10)] + [{"qid": "Q9", "purpose": "hot", "iter": 10, "status": "ok", "http_status": 200,
                                    "error": None, "latency_ms": 1.0, "t_start_ns": 10}]
    pq.write_table(pa.Table.from_pylist(rows), str(a / "requests.parquet"))
    b = tmp_path / "ch"
    b.mkdir()

    class M:
        units = {"r1-TC-SER-01-os": {"unit": "r1-TC-SER-01-os", "status": "done", "dir": str(a),
                                     "manifest": {"test": "TC-SER-01", "system": "os", "round": 1}, "result": {}},
                 "r1-TC-SER-01-ch": {"unit": "r1-TC-SER-01-ch", "status": "done", "dir": str(b),
                                     "manifest": {"test": "TC-SER-01", "system": "ch", "round": 1},
                                     "result": {"queries": {"Q38": {"warmup": [None, None, 3.0]}}}},
                 "r1-TC-SER-02-os": {"unit": "r1-TC-SER-02-os", "status": "done", "dir": str(a),
                                     "manifest": {"test": "TC-SER-02", "system": "os", "round": 1}}}
    w = serialfail.warmup_failures(M())
    assert w["Q9"] == [{"system": "os", "test": "TC-SER-01", "round": 1, "failed": 3, "total": 10,
                        "kinds": {"rejected": 3}, "http": [429]}]
    assert w["Q38"] == [{"system": "ch", "test": "TC-SER-01", "round": 1, "failed": 2, "total": 3, "kinds": {},
                         "http": []}]                   # no requests.parquet: from result.json, kind not recorded
    doc = {"warmup_failures": [dict(w["Q9"][0], run="x", query="Q9")]}
    assert C.warmups(doc) == [{"qid": "Q9", "system": "os", "round": 1, "failed": 3, "total": 10, "http": [429],
                               "kinds": {"rejected": 3}}]
    assert C.warmups({}) is None and C.warmups({"warmup_failures": []}) == []


def test_the_sensitivity_names_timed_executions():
    from obench.report import build
    assert "no failed timed TC-SER-01 execution" in build.sensitivity_label(
        {"geomean": 1.0, "lo": 1.0, "hi": 1.0, "n": 1}, None, {"Q9": None})


# ------------------------------------------------------------------ D-234
HIST = [{"from": "running", "to": "halted", "t": "2026-01-01T23:50:31Z"},
        {"from": "halted", "to": "aborting", "t": "2026-01-02T02:13:32Z"},
        {"from": "aborting", "to": "checking", "t": "2026-01-02T02:15:31Z"},
        {"from": "checking", "to": "preparing", "t": "2026-01-02T02:16:37Z"},
        {"from": "preparing", "to": "ready", "t": "2026-01-02T02:31:31Z"},
        {"from": "ready", "to": "running", "t": "2026-01-02T02:32:35Z"}]
STATE = {"attempt": 2, "run_started": "2026-01-02T02:32:35Z", "phase": "done", "ended": "2026-01-02T07:53:30Z",
         "history": HIST,
         "aborted": [{"n": 1, "from_phase": "halted", "signal": "restart-c-m@t1", "requested": "2026-01-02T02:13:30Z",
                      "conductor": {"first_start": "2026-01-01T21:19:33Z",
                                    "halted": {"at": "2026-01-01T23:49:30Z", "reason": "G-03"}}}]}


def test_the_restart_is_apart_from_the_halted_hours():
    assert campreport.restarts_of(STATE) == [{"start": "2026-01-02T02:13:32Z", "end": "2026-01-02T02:32:35Z",
                                              "states": ["aborting", "checking", "preparing", "ready"]}]
    att = campreport.attempts_of(STATE)
    assert att[0]["restart"]["start"] == "2026-01-02T02:13:32Z" and "restart" not in att[1]
    cost = {"1": {"usd_per_h": 5.6447, "own_usd_per_h": 5.6447}}
    campaign.earlier_attempt_cost([{"rounds": [1], "attempts": att}], cost)
    e = cost["1"]["earlier_attempts"][0]
    assert e["halted_h"] == pytest.approx(2.7181, abs=1e-4)          # the halted hours keep their total
    assert e["restart_h"] == pytest.approx(0.3175, abs=1e-4) and e["restart_states"][0] == "aborting"
    assert e["restart_usd"] == pytest.approx(0.3175 * 5.6447, abs=1e-3)
    assert "restarting: aborting, checking, preparing, ready from 2026-01-02T02:13:32Z" in \
        campaign.earlier_cost_html(cost)
    m = C.cost({"tests": {"cost": cost}})
    assert m[0]["earlier_attempts"][0]["restart_h"] == e["restart_h"]
    # no history: as before
    att = campreport.attempts_of(dict(STATE, history=[]))
    assert "restart" not in att[0]


# ------------------------------------------------------------------ D-237, D-240
def test_an_all_data_domain_names_whose_the_manager_eligibility_is():
    e = {"external": True, "health": {"nodes": [3], "data_nodes": [3], "reads": 20, "units": 10}}
    s = C.provenance(e, {})["managers_source"]
    assert s == ("no dedicated cluster managers: 3 nodes, all data, confirmed by the run's cluster health (20 reads of "
                 "10 units, all agree); that the data nodes are cluster-manager eligible is the domain owner's "
                 "declaration, not verified")


def test_a_direct_difference_says_when_the_normalised_one_is_within_spread():
    p = {"os": 1.0335, "os_lo": 1.0063, "os_hi": 1.0616, "normalised_lo": 0.9960, "normalised_hi": 1.0781}
    assert C._pair_text(p, "ClickStack") == ("3% slower than", " (direct; normalised by ClickStack the same within "
                                                                "spread)")
    assert C._pair_text(dict(p, normalised_lo=1.01), "ClickStack") == ("3% slower than", "")
    assert C._pair_text(dict(p, os_lo=0.99), "ClickStack")[0] == "the same within measurement spread as"

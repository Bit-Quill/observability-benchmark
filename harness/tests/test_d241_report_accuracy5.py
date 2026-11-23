# SPDX-License-Identifier: Apache-2.0
"""D-241..D-247: the fifth round of report accuracy fixes. The merged sensitivity reading applies the per-round rule:
a query the answer check left out as well is not added back, and a round counts its failed query at its own reading's
value only (D-241). The AZ choice is the deploy configuration's note, not a measurement (D-242). The tier's title
names the tests its timed executions failed in (D-244). An earlier attempt's end names the record it comes from
(D-246). The settle note is the engine's record (D-247). The view-only labels (D-243, D-245, and the card texts of
D-244, D-246, D-247) are tested in mission-control/src/compare-view.test.ts. Made-up values only."""
import json
import math

import pytest

from obench.campaign import campreport
from obench.report import campaign, campaign_tests, compare as C, concise, osident


def _geo(xs):
    return math.exp(sum(math.log(x) for x in xs) / len(xs))


def _run(rid, ratios, scored, failed, own=None):
    return {"run_id": rid, "per_query": {q: {"ratio": v} for q, v in ratios.items()}, "scored_ids": scored,
            "excluded": {"answers": [], "empty": [], "failed": failed}, **({"sensitivity": own} if own else {})}


# ------------------------------------------------------------------ D-241
def test_the_merged_reading_leaves_out_what_the_round_left_out_for_another_gate():
    # Q9 failed in a serial unit and the answer check left it out too: the round's own reading did not add it back
    own = {"overall": {"geomean": _geo([2.0, 3.0, 4.0, 2.5]), "n": 4}, "added": ["Q38"], "not_compared": [],
           "other_gate": ["Q9"], "per_query": {"Q38": 2.5}, "values": {"Q38": ["OS round 1: 5 of 5 at the 60 s limit"]}}
    r = _run("a", {"Q1": 2.0, "Q2": 3.0, "Q3": 4.0, "Q9": 9.0}, ["Q1", "Q2", "Q3"], ["Q9", "Q38"], own)
    sv = campaign.sensitivity([r], {"common": {"ids": ["Q1", "Q2", "Q3"]}, "overall": {"geomean": _geo([2, 3, 4])}})
    assert sv["added"] == ["Q38"] and sv["other_gate"] == ["Q9"] and sv["n"] == 4
    assert sv["geomean"] == pytest.approx(own["overall"]["geomean"])          # the round's own value, as per round
    h = campaign.sensitivity_html(sv)
    assert "over 4 queries" in h and "(Q38)" in h and "so not added: Q9." in h
    row = {"run": "a", "round": 1, "query": "Q38", "system": "os", "test": "TC-SER-01", "failed": 5, "total": 5,
           "kinds": {"timeout": 5}, "http": [], "reasons": ["no answer within 60 s"], "probe": "not probed"}
    doc = {"serial_failures": [row], "merged": {"sensitivity": sv}}
    assert "Not added, left out by another gate in some round as well: Q9." in concise.serial_failures_html(doc)


def test_a_failed_query_counts_at_the_rounds_own_reading_only():
    # a round with its own reading that holds no value for its failed Q5: not compared (its plain ratio leaves the
    # failed executions out), even when the reading predates `other_gate`
    own = {"overall": {"geomean": 3.0, "n": 3}, "added": [], "per_query": {}}
    r = _run("a", {"Q1": 2.0, "Q2": 3.0, "Q3": 4.0, "Q5": 1.0}, ["Q1", "Q2", "Q3"], ["Q5"], own)
    sv = campaign.sensitivity([r], {"common": {"ids": ["Q1", "Q2", "Q3"]}})
    assert sv["added"] == [] and sv["not_compared"] == ["Q5"] and sv["n"] == 3
    # two rounds: one kept Q5 (its own ratio), the other failed it and counted it in its reading
    a = _run("a", {"Q1": 2.0, "Q5": 1.5}, ["Q1", "Q5"], [])
    b = _run("b", {"Q1": 2.0, "Q5": 1.0}, ["Q1"], ["Q5"], {"per_query": {"Q5": 3.0}, "other_gate": []})
    sv = campaign.sensitivity([a, b], {"common": {"ids": ["Q1"]}})
    assert sv["added"] == ["Q5"] and sv["per_stack"] == pytest.approx([_geo([2.0, 1.5]), _geo([2.0, 3.0])])
    # a report built before D-184's per-round reading: the plain ratio, as before
    old = _run("o", {"Q1": 2.0, "Q5": 1.0}, ["Q1"], ["Q5"])
    assert campaign.sensitivity([old], {"common": {"ids": ["Q1"]}})["added"] == ["Q5"]


# ------------------------------------------------------------------ D-242
def test_the_az_choice_is_the_deploy_configurations_note():
    assert C.AZ_NOTE == osident.AZ_NOTE
    i = {"region": "eu-west-1", "az_id": "euw1-az3", "az_choice": "the probe's pick: lowest p90"}
    row = dict((a, b) for a, b in osident.rows(i))["region / AZ ID of the stack"]
    assert "euw1-az3; how it was chosen, as the deploy configuration notes it (not a measurement this run " \
           "recorded): the probe&#x27;s pick: lowest p90" in row
    assert "how it was chosen is not recorded in this run" in dict(osident.rows(dict(i, az_choice=None)))[
        "region / AZ ID of the stack"]
    e = {"external": True, "az_id": "euw1-az3", "az_choice": "the probe's pick: lowest p90"}
    s = C.provenance(e, {})["az_source"]
    assert s == ("the AZ ID of our stack's subnet; how it was chosen, as the deploy configuration notes it (not a "
                 "measurement this run recorded): the probe's pick: lowest p90; the domain owner declared no AZ")
    assert C.provenance(dict(e, az_choice=None), {})["az_source"] == \
        "the AZ ID of our stack's subnet; the domain owner declared no AZ"


# ------------------------------------------------------------------ D-244
def test_the_title_names_the_tests_its_timed_executions_failed_in():
    def t(fails):
        return {"tier": "M", "ch_name": "ClickStack", "pairs": [], "view_pairs": [],
                "runs": [{"label": "A", "failures": fails}, {"label": "B", "failures": []}]}
    s = C.takeaway(t([{"test": "TC-SER-02", "http": [429]}, {"test": "TC-SER-01", "http": []}]))
    assert s.endswith("; timed executions failed in TC-SER-01 on A and in TC-SER-02 on A (HTTP 429, timeouts)")   # D-259
    assert C.takeaway(t([{"test": "TC-SER-01", "http": [503]}])).endswith(
        "; timed executions failed in TC-SER-01 on A (HTTP 503)")                                     # D-259
    assert C.takeaway(t([{"http": [503]}])).endswith("; timed executions failed on A (HTTP 503)")


# ------------------------------------------------------------------ D-246
STATE = {"attempt": 2, "run_started": "2026-01-02T02:32:35Z", "phase": "done", "ended": "2026-01-02T07:53:30Z",
         "conductor_run": "stk1-c-m-a2",
         "aborted": [{"n": 1, "conductor_run": "stk1-c-m", "from_phase": "halted",
                      "conductor": {"first_start": "2026-01-01T21:19:33Z", "state": "blocked_answers",
                                    "halted": {"at": "2026-01-01T23:49:30Z", "reason": "G-03"}}}]}


def test_an_earlier_attempts_end_names_its_record():
    att = campreport.attempts_of(STATE)
    assert att[0]["end"] == "2026-01-01T23:49:30Z" and att[0]["end_record"] == "the conductor's halt record"
    assert "end_record" not in att[1]
    st = json.loads(json.dumps(STATE))
    st["aborted"][0]["conductor"] = {"first_start": "x", "last_step_end": "2026-01-01T23:40:00Z"}
    assert campreport.attempts_of(st)[0]["end_record"] == "the conductor's last step"
    assert campaign.attempt_text({"attempts": att}).startswith(
        "attempt 2 of 2; attempt 1 (2026-01-01T21:19:33Z to 2026-01-01T23:49:30Z, the conductor's halt record): ")
    cost = {"1": {"usd_per_h": 5.6447, "own_usd_per_h": 5.6447}}
    campaign.earlier_attempt_cost([{"rounds": [1], "attempts": att}], cost)
    e = cost["1"]["earlier_attempts"][0]
    assert e["end_record"] == "the conductor's halt record" and e["running_h"] == pytest.approx(2.4992, abs=1e-4)
    assert "(2026-01-01T21:19:33Z to 2026-01-01T23:49:30Z, the conductor&#x27;s halt record)" in \
        campaign.earlier_cost_html(cost)
    assert C.cost({"tests": {"cost": cost}})[0]["earlier_attempts"][0]["end_record"] == e["end_record"]


# ------------------------------------------------------------------ D-247
def test_the_settle_note_is_the_engines_record(tmp_path):
    d = tmp_path / "u"
    d.mkdir()
    (d / "settle.json").write_text(json.dumps({"max_s": 600.0, "poll_s": 5.0}))
    u = {"system": "os", "round": 1, "status": "done", "dir": str(d), "test": "TC-ING-01",
         "result": {"rows": 1, "seconds": 1, "rows_per_s": 1, "targets": {"spans": {
             "time_to_queryable_s": 8.5, "time_to_settled_s": None, "settled_note": "not settled after 847 s"}}}}
    html = campaign_tests.sec_ingest([u], [1], {})
    assert "not settled after 847 s (settle.json, the engine&#x27;s record, counted from its last acknowledged " \
           "write; the settle watch stopped at its 600 s limit)" in html or \
           "not settled after 847 s (settle.json, the engine's record, counted from its last acknowledged write; " \
           "the settle watch stopped at its 600 s limit)" in html

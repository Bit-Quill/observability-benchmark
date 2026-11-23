# SPDX-License-Identifier: Apache-2.0
"""D-207..D-215: the report accuracy fixes. Where each setup value comes from and the AZ of our stack, not the
domain's (D-207); every reason a query was left out (D-208); the answer check's counts and mismatches (D-209); the
serial pass's limits and n (D-210); ClickStack medians of a query OpenSearch never answered (D-211); an earlier
attempt's cause from its own records (D-212) and its cost apart (D-213); a target that did not settle (D-214);
intervals to three decimals (D-215). Placeholder values only (account 123456789012)."""
import json
import os

import pytest

from obench.campaign import campreport
from obench.report import campaign, campaign_tests, compare as C, concise

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FX = os.path.join(ROOT, "mission-control", "src", "fixtures", "compare")
NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr", "old-m-os37", "flv-m-os39"]


def fx(name):
    with open(os.path.join(FX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="module")
def model():
    return C.compare([fx(n) for n in NAMES], NAMES)


# ------------------------------------------------------------------ D-207
def test_external_setup_values_say_where_they_come_from(model):
    nomgr, own = model["tiers"][0]["runs"][1]["identity"][0], model["tiers"][0]["runs"][0]["identity"][0]
    assert nomgr["version_source"] == "read from the domain (GET /)"
    assert nomgr["topology_source"] == "declared by the domain owner, not verified"
    assert nomgr["storage"].startswith("gp3 1000 GiB") and nomgr["storage_source"] == C.SRC_DECLARED
    assert nomgr["az_text"] == "our stack: euw1-az2 (domain AZ not known)"
    assert "the AZ ID of our stack's subnet" in nomgr["az_source"] and "owner's zone name" in nomgr["az_source"]
    mgr = model["tiers"][0]["runs"][2]["identity"][0]
    assert mgr["storage"] == "not declared by the domain owner" and mgr["storage_source"] is None
    assert own["storage"] == "1000 GiB / 9000 IOPS / 1000 MiB/s per node" and own["storage_source"] == \
        "deployed by the stack" and own["az_text"] == "usw2-az1"
    assert nomgr["arn_source"]           # D-188's source of the ARN rides along


# ------------------------------------------------------------------ D-208
def test_every_reason_of_a_query_left_out():
    both = ("answer gate: TC-VAL-01 mismatch in 3 of 3 literal sets (2 error, 1 mismatch): row 0 differs; execution "
            "failed: os error, ch ok" + campaign.ALSO + "failed executions in a serial latency unit (D-184): OS 3.7 "
            "TC-SER-02 round 1: 1 of 1 failed (rejected 1); HTTP 429")
    assert C.ALSO == campaign.ALSO
    assert C.reason([both]) == ("The two systems return different answers in 1 of 3 literal sets, and OS-OPT returns "
                                "an error in 2 (TC-VAL-01). Failed executions in a serial latency unit (D-184).")
    c = concise.reason([both])
    assert "different answers" in c and "failed executions in a serial latency unit (D-184): OS 3.7" in c
    assert C.reason(["answer gate: TC-VAL-01 mismatch in 1 of 3 literal sets: x", None]) == \
        "The two systems return different answers in 1 of 3 literal sets (TC-VAL-01). (round 1)"   # D-232


# ------------------------------------------------------------------ D-209
def test_answer_check_counts_add_up_and_name_the_mismatches(tmp_path, model):
    d = tmp_path / "u"
    d.mkdir()
    (d / "validation.json").write_text(json.dumps({"summary": {
        "Q1": {"outcome": "match"}, "Q9": {"outcome": "mismatch"}, "Q19": {"outcome": "mismatch"},
        "Q25": {"outcome": "error"}}}))
    u = {"round": 1, "run": "r", "current": 1, "status": "done", "dir": str(d),
         "result": {"counts": {"match": 1, "mismatch": 2, "error": 1}, "queries": 4, "scored": ["Q1"]}}
    data = {}
    campaign_tests.sec_val("TC-VAL-01", [u], [1], data)
    v = data["TC-VAL-01"]["1"]
    assert v["checked"] == 4 and v["by_outcome"]["mismatch"] == ["Q9", "Q19"] and v["by_outcome"]["error"] == ["Q25"]
    e = model["tiers"][0]["runs"][0]["val01"][0]
    assert e["checked"] == e["match"] + e["approx"] + e["error"] + e["mismatch"] and e["mismatch_ids"] == ["Q4"]
    old = C.val01({"tests": {"per_test": {"TC-VAL-01": {"1": {"counts": {"match": 3, "error": 1}, "scored": 3}}}}})
    assert old[0]["checked"] == 4 and old[0]["mismatch"] == 0 and old[0]["mismatch_ids"] == []   # not counted: 0


# ------------------------------------------------------------------ D-210, D-211, D-214, D-215
def test_serial_limits_one_system_medians_unsettled_targets_and_three_decimals(model):
    s = model["tiers"][0]
    assert s["runs"][0]["serial"] == {"warmup": 10, "min_iter": 5, "max_iter": 20, "max_s": 120, "timeout_s": 60}
    q7 = next(q for q in s["queries"] if q["id"] == "Q7")
    assert not q7["common"] and q7["per_run"][0] == {"os_ms": None, "ch_ms": 40.0, "ratio": None}
    assert "Q7" not in s["common"]["ids"]
    assert s["runs"][1]["ingest"][0]["os"]["targets"]["spans"] == {"queryable_s": pytest.approx(17.4),
                                                                   "settled_s": None,
                                                                   "note": "not settled after 847 s",
                                                                   "watch_max_s": 600.0,        # D-221
                                                                   "watch_began_s": None, "settled_measured": None,
                                                                   "queryable_polls": None}     # D-226
    assert C._pair_text({"os": 1.03, "os_lo": 0.996, "os_hi": 1.078}) == (
        "the same within measurement spread as", " (95% CI 0.996-1.078)")


def test_one_system_from_tc_ser_01():
    pt = {"TC-SER-01": {"Q38": {"os": {"rounds": {"1": {"p50": None, "n": 0}}},
                                "ch": {"rounds": {"1": {"p50": 36954.4856, "n": 5}}}},
                        "Q1": {"os": {"rounds": {"1": {"p50": 5.0}}}, "ch": {"rounds": {"1": {"p50": 2.0}}}}}}
    o = campaign.one_system(pt, [{"rounds": [1]}], {"Q1": {}})
    assert o == {"Q38": {"os_ms": None, "ch_ms": pytest.approx(36954.4856), "per_stack_os_ms": [None],
                         "per_stack_ch_ms": [36954.4856]}}


# ------------------------------------------------------------------ D-212
ARCH = "s3://bucket/runs/stk1/aborted-1/stk1-c-m/"
STATE = {"attempt": 2, "conductor_run": "stk1-c-m-a2", "run_started": "2026-01-02T02:32:35Z", "phase": "done",
         "ended": "2026-01-02T07:53:30Z",
         "aborted": [{"n": 1, "conductor_run": "stk1-c-m", "archive": ARCH, "signal": "restart-c-m@t1",
                      "requested": "2026-01-02T02:13:30Z", "from_phase": "halted",
                      "conductor": {"first_start": "2026-01-01T21:19:33Z", "state": "blocked_answers",
                                    "halted": {"at": "2026-01-01T23:49:30Z",
                                               "reason": "row identity (G-03) failed after the load"}}}]}
ERR = ("RuntimeError: concurrent load: a client loader failed: os loader, 101 files: 30 failed, 71 not sent after a "
       "failure; logs part-1.parquet bulk 902 on the client: status 200: AmbiguousBulkError: obench-logs-r1: 1135 "
       "items of bulk 902 answered 500 translog_upload_failed_exception; they may or may not have been stored; logs "
       "part-2.parquet bulk 905 on the client: 1181 items of bulk 905 answered 500 translog_upload_failed_exception; "
       "1187 items of bulk 901 answered 500 i_o_exception")
FILES = {
    "ABORTED.json": {"conductor": {"failed_units": ["r1-TC-ING-01-os"]}},
    "events.jsonl": [{"kind": "unit_end", "unit": "r1-TC-ING-01-os", "status": "failed", "ts": "2026-01-01T23:25:23Z"},
                     {"kind": "halt", "reason": "row identity (G-03) failed after the load",
                      "ts": "2026-01-01T23:49:30Z"}],
    "r1-TC-ING-01-os/manifest.json": {"current": 1, "attempts": [{"attempt": 1, "error": ERR, "status": "failed"}]},
    "r1-TC-ING-01-os/a1/load-errors.json": {"mc_line": "load errors: logs: 2,316 x 500 translog_upload_failed_exception"},
    "r1-TC-ING-01-os/a1/gates.json": [{"gate": "G-01", "status": "pass"},
                                      {"gate": "G-03", "status": "fail", "detail": "load-check.json missing"}],
}


def test_the_earlier_attempts_cause_from_its_own_records(tmp_path, monkeypatch):
    assert campreport.archives_of(STATE) == {"1": ARCH}

    def fake(args, profile=None, timeout=0):
        if args[1] == "ls":          # D-216: no load records in this archive
            raise RuntimeError("no such prefix")
        src, dst = args[2], args[3]
        rel = src[len(ARCH):]
        if rel not in FILES:
            raise RuntimeError("no such key")
        v = FILES[rel]
        with open(dst, "w") as f:
            f.write("\n".join(json.dumps(x) for x in v) if rel.endswith(".jsonl") else json.dumps(v))
        return ""
    monkeypatch.setattr(campreport, "_aws", fake)
    c = campreport.attempt_cause(campreport.attempt_records(ARCH, str(tmp_path / "a1")))
    assert c["units"][0]["at"] == "2026-01-01T23:25:23Z" and c["units"][0]["gates_failed"] == [
        {"gate": "G-03", "detail": "load-check.json missing"}]
    assert c["text"] == (
        "r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z: concurrent load: a client loader failed: os loader, 101 "
        "files: 30 failed, 71 not sent after a failure; OpenSearch answered HTTP 500 translog_upload_failed_exception "
        "(the error names bulks 902, 905), HTTP 500 i_o_exception (the error names bulk 901); load errors: logs: 2,316 "
        "x 500 translog_upload_failed_exception; then G-03 failed (load-check.json missing); the "
        "conductor halted at 2026-01-01T23:49:30Z: row identity (G-03) failed after the load")
    att = campreport.attempts_of(STATE)
    att[0]["cause"] = c
    t = campaign.attempt_text({"attempts": att})
    assert t.startswith("attempt 2 of 2; attempt 1 (2026-01-01T21:19:33Z to 2026-01-01T23:49:30Z, the conductor's "
                        "halt record): r1-TC-ING-01-os failed at 2026-01-01T23:25:23Z")      # D-246
    assert t.endswith("ended by restart by restart-c-m@t1 at 2026-01-02T02:13:30Z; attempt 2 started "
                      "2026-01-02T02:32:35Z (the engine's record)")      # D-217
    m = C.attempts({"runs": [{"run_id": "x", "rounds": [1], "attempts": att}]})
    assert m[0]["earlier"][0]["cause"] == c["text"] and m[0]["start"] == "2026-01-02T02:32:35Z"


# ------------------------------------------------------------------ D-213
def test_the_earlier_attempts_cost_is_apart():
    runs = [{"rounds": [1], "attempts": campreport.attempts_of(STATE)}]
    cost = {"1": {"hours": 5.285, "usd_per_h": 11.0, "own_usd_per_h": 5.6447, "own_usd": 29.83}}
    campaign.earlier_attempt_cost(runs, cost)
    e = cost["1"]["earlier_attempts"][0]
    assert cost["1"]["scored_attempt_only"] and e["running_h"] == pytest.approx(2.4992, abs=1e-4)
    assert e["halted_h"] == pytest.approx(2.7181, abs=1e-4) and e["running_usd"] == pytest.approx(2.4992 * 5.6447, 1e-3)
    assert cost["1"]["own_usd"] == 29.83                       # the round cost itself is unchanged
    h = campaign.earlier_cost_html(cost)
    assert "covers the scored attempt only" in h and "list-price estimates" in h
    one = {"1": {"usd_per_h": 1.0}}
    campaign.earlier_attempt_cost([{"rounds": [1], "attempts": [{"attempt": 1, "current": True}]}], one)
    assert "earlier_attempts" not in one["1"] and campaign.earlier_cost_html(one) == ""

# SPDX-License-Identifier: Apache-2.0
"""D-225..D-231: the third round of report wording fixes. What each count is (D-225); load times that are readings
and those that are not (D-226); what the cluster health confirms (D-227); queries the answer check ran only
(D-228); an answer-check exclusion by its literal sets, with HTTP status and the engine's reason (D-229); setup
values the campaigns differ in, with their sources (D-230); the stack's hosts while an attempt stood halted (D-231).
Made-up values only."""
import copy
import json
import os

from obench.campaign import campreport
from obench.report import campaign, campaign_tests, compare as C, osident

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FX = os.path.join(ROOT, "mission-control", "src", "fixtures", "compare")
NAMES = ["flv-s-os37", "flv-s-os39-nomgr", "flv-s-os39-mgr"]


def fx(name):
    with open(os.path.join(FX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


def err(code, reason):
    return {"http_status": code, "status": "rejected" if code == 429 else "error", "n_rows": 0,
            "error": "HTTP %d: %s" % (code, json.dumps({"error": {"reason": "Error occurred in OpenSearch engine: "
                                                                            + reason, "type": "X"}}))}


OK = {"http_status": 200, "status": "ok", "error": None}


def test_answer_check_sets_with_http_status_and_reason():
    q9 = [{"qid": "Q9", "outcome": "error", "os": err(429, "[x] Failed to allocate 1 bytes (limit: 2)"), "ch": OK},
          {"qid": "Q9", "outcome": "mismatch", "reason": "row 0 differs", "os": OK, "ch": OK},
          {"qid": "Q9", "outcome": "error", "os": err(429, "[x] Failed to allocate 3 bytes (limit: 2)"), "ch": OK}]
    t = campaign.val_text({"sets": 3}, q9)
    assert t == ("TC-VAL-01 not passed in 3 of 3 literal sets: answers differ in 1 (row 0 differs); OpenSearch HTTP 429 "
                 "in 2 of 3 ([x] Failed to allocate 1 bytes (limit: 2))")
    r = C.reason(["answer gate: " + t + campaign.ALSO + "failed executions in a serial latency unit (D-184): x"])
    assert C.short_reasons(r) == ["answers differ in 1 of 3 sets; OpenSearch HTTP 429 in 2 of 3 (TC-VAL-01)",
                                  "failed executions"]
    q36 = [{"qid": "Q36", "outcome": "error", "os": err(400, "Field [LOG_LEVEL] not found."), "ch": OK}] * 3
    t = campaign.val_text({"sets": 3}, q36)
    assert t == "TC-VAL-01 error in 3 of 3 literal sets: OpenSearch HTTP 400 in 3 of 3 (Field [LOG_LEVEL] not found.)"
    assert C.short_reasons(C.reason(["answer gate: " + t])) == [
        "OpenSearch HTTP 400 in 3 of 3 (TC-VAL-01): Field [LOG_LEVEL] not found"]
    assert campaign.val_text({"sets": 3}, [{"qid": "Q1", "outcome": "mismatch", "os": OK, "ch": OK}]) is None


def test_load_times_say_which_are_readings(tmp_path):
    d = tmp_path / "u"
    d.mkdir()
    (d / "settle.json").write_text(json.dumps({"max_s": 600.0, "poll_s": 5.0}))
    (d / "manifest.json").write_text(json.dumps({"wall_end_ns": int(1000.0 * 1e9)}))
    u = {"system": "os", "round": 1, "status": "done", "dir": str(d), "test": "TC-ING-01",
         "result": {"rows": 1, "seconds": 1, "rows_per_s": 1, "targets": {
             "logs": {"last_ack_wall": 600.0, "time_to_settled_s": 400.2, "time_to_queryable_s": 290.6,
                      "queryable_polls": 1},
             "spans": {"last_ack_wall": 900.0, "time_to_settled_s": 160.0, "time_to_queryable_s": 8.5,
                       "queryable_polls": 6}}}}
    data = {}
    html = campaign_tests.sec_ingest([u], [1], data)
    tm = data["TC-ING-01"]["os"]["timings"]["1"]
    assert tm["logs"]["settled_measured"] is False and tm["logs"]["watch_began_s"] == 400.0
    assert tm["spans"]["settled_measured"] is True and tm["spans"]["queryable_polls"] == 6
    assert "settled before the watch began (watch began 400 s after the last write)" in html
    assert "queryable by the first poll, 291 s after the last write (upper bound)" in html
    assert "two polls 5 s apart; the watch starts when the load unit ends" in html


def test_cluster_health_gives_counts_only(tmp_path):
    for u, f in (("r1-TC-ING-01-os", "health-before.json"), ("r1-TC-VAL-01-both", "health-before-os.json"),
                 ("r1-TC-VAL-01-both", "health-after-os.json")):
        p = tmp_path / u / "a1"
        p.mkdir(parents=True, exist_ok=True)
        (p / f).write_text(json.dumps({"health": {"number_of_nodes": 6, "number_of_data_nodes": 3}}))
    h = osident.health_nodes(str(tmp_path))
    assert h == {"reads": 3, "units": 2, "nodes": [6], "data_nodes": [3]}
    assert osident.health_text(h) == "6 nodes, 3 data, 3 not data, in all 3 health reads of 2 units (G-04), all agree"
    p = C.provenance({"external": True, "health": h}, {})
    assert "roles" not in p["topology_source"]
    assert p["managers_source"] == ("6 nodes, 3 data, 3 not data, confirmed by the run's cluster health (3 reads of 2 "
                                    "units, all agree); that the 3 non-data nodes are dedicated cluster managers, and "
                                    "their instance type, are the domain owner's declaration, not verified")
    n = C.provenance({"external": True, "health": {"reads": 20, "units": 10, "nodes": [3], "data_nodes": [3]}}, {})
    assert n["managers_source"].startswith("no dedicated cluster managers: 3 nodes, all data, confirmed")


def test_setup_sources_and_index_settings_differences():
    ds = [fx(n) for n in NAMES]
    m = C.compare(ds, NAMES)
    t = m["tiers"][0]
    s0, s1 = t["runs"][0]["setup"], t["runs"][1]["setup"]
    assert s0["engine_mode"] == "OPTIMIZED" and s1["engine_mode"] is None and "another account" in s1["engine_mode_source"]
    assert s1["endpoint_kind"].startswith("a staging environment of the service")
    assert s0["endpoint_kind"].startswith("the service's production endpoint")
    assert {(x["index"], x["key"]) for x in t["index_settings_diff"]} == {("logs", "parquet.sparse_leaf"),
                                                                         ("spans", "parquet.sparse_leaf")}
    assert s0["code_tree_source"].startswith("the engine's job record") and s0["dataset"]["source"]
    assert C.endpoint_kind("https://x.eu-west-1.es-staging.amazonaws.com") == \
        "a staging environment of the service (*.eu-west-1.es-staging.amazonaws.com), not its public production endpoint"


def test_counts_name_what_each_is():
    ds = [fx(n) for n in NAMES]
    for d in ds:                  # Q25 ran in the answer check only
        d["tests"]["per_test"]["TC-SER-01"].pop("Q25", None)
    t = C.compare(copy.deepcopy(ds), NAMES)["tiers"][0]
    r = t["runs"][0]
    assert r["untimed"] == ["Q25"] and r["timed_n"] == len(r["timed"]) and "Q25" not in r["timed"]
    q25 = next(q for q in t["queries"] if q["id"] == "Q25")
    assert all(x["timed"] is False for x in q25["detail"])


def test_hosts_up_while_halted(monkeypatch):
    lines = []
    B = 1795300000
    for h in ("ch-1", "cli-a"):
        for e in range(B + 1000, B + 1201, 10):
            lines.append("2026 1 runs/stk1/hostmon/%s/%s-%d.jsonl" % (h, h, e))
    monkeypatch.setattr(campreport, "_aws", lambda args, profile=None, timeout=0: "\n".join(lines))
    import datetime as dt
    iso = lambda t: dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = campreport.hosts_up("s3://b/runs/stk1/hostmon/", iso(B + 1000), iso(B + 1200))
    assert r["hosts"] == 2 and r["files_min"] == 21 and r["max_gap_s"] == 10
    assert campreport.hosts_up("s3://b/runs/stk1/hostmon/", iso(B + 5000), iso(B + 6000)) is None
    cost = {"1": {"usd_per_h": 1.0}}
    runs = [{"rounds": [1], "attempts": [
        {"attempt": 1, "start": iso(B), "end": iso(B + 1000), "halted_hosts": r},
        {"attempt": 2, "start": iso(B + 1200), "current": True}]}]
    campaign.earlier_attempt_cost(runs, cost)
    assert cost["1"]["earlier_attempts"][0]["halted_up"] == ("the stack's 2 hosts wrote host telemetry every 10 s "
                                                            "throughout (hostmon, largest gap 10 s)")
    assert "while halted the stack&#x27;s 2 hosts" in campaign.earlier_cost_html(cost)

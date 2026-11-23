# SPDX-License-Identifier: Apache-2.0
"""D-216..D-224: the second round of report wording fixes. A stopped load in the clients' own words: HTTP 200 bulks
with items at status 5xx inside, files partly loaded and never sent, the rows acknowledged, and each time (D-216);
the scored attempt's start from its run's first event (D-217); queries not scored by design and the counts that add
up (D-218); external topology confirmed by the run's cluster health (D-219); how the sensitivity figure is made
(D-220); where "not settled after N s" counts from (D-221); what the cost covers (D-222); p50_log_sd's 4 decimals
(D-223); every reason in a left-out cell (D-224). Made-up values only."""
import json
import os

import pytest

from obench.campaign import campreport
from obench.report import campaign, campaign_tests, compare as C, osident

ARCH = "s3://bucket/runs/stk1/aborted-1/stk1-c-m/"
WORKER_A = {"files": 4, "t0": 1795296589.9, "t1": 1795300166.3, "per_file": [
    {"target": "logs", "file": "p1", "bulk": 902, "docs": 1135, "status": 200,
     "error": "AmbiguousBulkError: obench-logs-r1: 1135 items of bulk 902 answered 500 translog_upload_failed_exception"},
    {"target": "logs", "file": "p2", "bulk": 899, "docs": 1235, "status": 200,
     "error": "AmbiguousBulkError: obench-logs-r1: 1235 items of bulk 899 answered 500 i_o_exception"},
    {"target": "logs", "file": "p3", "bulk": 12, "aborted": True, "error": "load aborted"},
    {"target": "logs", "file": "p4", "bulk": 0, "aborted": True, "error": "load aborted"}]}
WORKER_B = {"files": 2, "t1": 1795303395.65, "per_file": [
    {"file": "s1", "index": "obench-spans-r1", "docs": 10, "partial": False},
    {"file": "s2", "index": "obench-spans-r1", "docs": 20, "partial": False}]}
BULKS = [{"code": 200, "docs": 100, "items_err": 0, "file": "p1"}, {"code": 200, "docs": 50, "items_err": 0, "file": "p3"},
         {"code": 200, "docs": 7, "items_err": 0, "file": "p1"},
         # D-264: a bulk answered HTTP 200 whose items partly failed adds only the items it indexed
         {"code": 200, "docs": 40, "items_err": 0, "items_unresolved": 30, "file": "p2",
          "failures": {"500 i_o_exception": 30}},
         {"code": 200, "docs": 5, "items_err": 0, "items_unresolved": 5, "file": "p2"},
         {"code": 503, "docs": 9, "items_err": 0, "file": "p1"}]
LE = {"mc_line": "load errors: logs: ...", "targets": {"obench-logs-r1": {
    "groups": [{"kind": "item", "type": "translog_upload_failed_exception", "count": 1135,
                "first": "2026-01-01T22:29:25.910Z", "last": "2026-01-01T22:29:26.177Z"},
               {"kind": "item", "type": "i_o_exception", "count": 1235, "first": "2026-01-01T22:29:25.972Z",
                "last": "2026-01-01T22:29:26.230Z"}],
    "requests": [{"started_utc": "2026-01-01T22:28:50.006Z"}, {"started_utc": "2026-01-01T22:28:53.100Z"}]}}}
FILES = {
    "ABORTED.json": {"conductor": {"failed_units": ["r1-TC-ING-01-os"]}},
    "events.jsonl": [{"kind": "unit_end", "unit": "r1-TC-ING-01-os", "status": "failed", "ts": "2026-01-01T23:25:23Z"},
                     {"kind": "halt", "reason": "row identity (G-03) failed after the load",
                      "ts": "2026-01-01T23:49:30Z"}],
    "r1-TC-ING-01-os/manifest.json": {"current": 1, "attempts": [{"attempt": 1, "status": "failed",
                                                                  "error": "RuntimeError: 71 not sent after a failure"}]},
    "r1-TC-ING-01-os/a1/load-errors.json": LE,
    "r1-TC-ING-01-os/a1/gates.json": [{"gate": "G-03", "status": "fail", "detail": "load-check.json missing"}],
    "r1-TC-ING-01-os/a1/load/client-cli-a/worker.json": WORKER_A,
    "r1-TC-ING-01-os/a1/load/client-cli-a/bulks-1.jsonl": BULKS,
    "r1-TC-ING-01-os/a1/load/client-cli-b/worker.json": WORKER_B,
}
LS = {"r1-TC-ING-01-os/a1/load/": "PRE client-cli-a/\n PRE client-cli-b/\n",
      "r1-TC-ING-01-os/a1/load/client-cli-a/": "2026 1 worker.json\n2026 2 bulks-1.jsonl\n2026 3 ABORT\n"}


@pytest.fixture
def records(tmp_path, monkeypatch):
    def fake(args, profile=None, timeout=0):
        if args[1] == "ls":
            rel = args[2][len(ARCH):]
            if rel not in LS:
                raise RuntimeError("no such prefix")
            return LS[rel]
        rel, dst = args[2][len(ARCH):], args[3]
        if rel not in FILES:
            raise RuntimeError("no such key")
        v = FILES[rel]
        with open(dst, "w") as f:
            f.write("\n".join(json.dumps(x) for x in v) if rel.endswith(".jsonl") else json.dumps(v))
        return ""
    monkeypatch.setattr(campreport, "_aws", fake)
    return campreport.attempt_records(ARCH, str(tmp_path / "a1"))


def test_a_stopped_load_in_the_clients_own_records(records, tmp_path):
    assert not list((tmp_path / "a1").glob("*bulks*"))           # summed, not kept
    c = campreport.attempt_cause(records)
    ls = c["units"][0]["load"]
    a = next(x for x in ls["clients"] if x["client"] == "cli-a")
    assert (a["failed_files"], a["partly_loaded"], a["never_sent"], a["http"]) == (2, 1, 1, [200])
    assert a["acked"] == {"rows": 167, "files": 3}      # D-264: 100 + 50 + 7 + (40 - 30) + (5 - 5); the 503 bulk adds none
    t = c["text"]
    assert t.startswith("r1-TC-ING-01-os: the load stopped: between 2026-01-01T22:28:50Z and 2026-01-01T22:29:26Z, "
                        "bulk requests of client cli-a (logs) answered HTTP 200 with 2,370 items inside them at status "
                        "500 (1,135 translog_upload_failed_exception, 1,235 i_o_exception) in 2 of its 4 logs files; "
                        "the client then stopped its other 2 files: 1 partly loaded and 1 never sent, with 167 logs "
                        "rows acknowledged across 3 files")
    assert "client cli-b's loader (spans, 2 files) finished at 2026-11-21T23:23:15Z" in t
    assert "the unit ended failed at 2026-01-01T23:25:23Z; then G-03 failed (load-check.json missing); the conductor " \
           "halted at 2026-01-01T23:49:30Z" in t
    assert "OpenSearch answered HTTP 500" not in t and "not sent after a failure" not in t


def test_the_scored_attempt_starts_at_its_runs_first_event(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    (run / "events.jsonl").write_text('{"kind": "step_start", "ts": "2026-01-02T02:32:36Z"}\n')
    p = tmp_path / "attempts.json"
    p.write_text(json.dumps({"r": [{"attempt": 1, "start": "a", "end": "b", "outcome": "halted"},
                                   {"attempt": 2, "start": "2026-01-02T02:32:35Z", "current": True}]}))
    runs = [{"run_id": "r", "path": str(run)}]
    campaign.add_attempts(runs, str(p))
    assert runs[0]["attempts"][1]["first_event"] == "2026-01-02T02:32:36Z"
    assert campaign.attempt_text(runs[0]).endswith("attempt 2 started 2026-01-02T02:32:36Z (its run's first event)")
    assert C.attempts({"runs": [dict(runs[0], rounds=[1])]})[0]["first_event"] == "2026-01-02T02:32:36Z"


def test_cluster_health_confirms_node_counts(tmp_path):
    for u, n in (("r1-TC-ING-01-os", 6), ("r1-TC-SER-01-os", 6)):
        d = tmp_path / u / "a1"
        d.mkdir(parents=True)
        (d / "health-before.json").write_text(json.dumps({"health": {"number_of_nodes": n, "number_of_data_nodes": 3}}))
    h = osident.health_nodes(str(tmp_path))
    assert h == {"reads": 2, "units": 2, "nodes": [6], "data_nodes": [3]}
    assert osident.health_text(h) == "6 nodes, 3 data, 3 not data, in all 2 health reads of 2 units (G-04), all agree"
    p = C.provenance({"external": True, "health": h, "os_version": "3.9.0"}, {})
    assert p["topology_source"].startswith("node counts confirmed: 6 nodes, 3 data, 3 not data, confirmed by the "
                                           "run's cluster health (2 reads of 2 units, all agree)")     # D-227
    assert p["managers_source"].startswith("6 nodes, 3 data, 3 not data, confirmed by the run's cluster health")
    n = C.provenance({"external": True, "health": {"reads": 9, "nodes": [3], "data_nodes": [3]}}, {})
    assert n["managers_source"].startswith("no dedicated cluster managers: 3 nodes, all data")
    assert C.provenance({"external": True}, {})["topology_source"] == C.SRC_DECLARED


def test_every_reason_in_the_cell_and_not_scored_by_design():
    t = ("The two systems return different answers in 1 of 3 literal sets, and OS-OPT returns an error in 2 (TC-VAL-01)"
         ". Failed executions in a serial latency unit (D-184).")
    assert C.short_reasons(t) == ["answers differ", "failed executions"]
    assert C.short_reasons(None) == []
    doc = campaign.catalog_doc(["Q0", "Q1"])
    assert "Q1" not in doc.get("unscored", {}) and "request-path reference" in doc["unscored"]["Q0"]


def test_settle_watch_limit_and_four_decimals(tmp_path):
    d = tmp_path / "u"
    d.mkdir()
    (d / "settle.json").write_text(json.dumps({"max_s": 600.0, "poll_s": 5.0}))
    u = {"system": "os", "round": 1, "status": "done", "dir": str(d), "test": "TC-ING-01",
         "result": {"rows": 1, "seconds": 1, "rows_per_s": 1, "targets": {"spans": {
             "time_to_queryable_s": 8.5, "time_to_settled_s": None, "settled_note": "not settled after 847 s"}}}}
    data = {}
    html = campaign_tests.sec_ingest([u], [1], data)
    tm = data["TC-ING-01"]["os"]["timings"]["1"]["spans"]
    assert tm["watch_max_s"] == 600.0 and tm["note"] == "not settled after 847 s"
    assert "counted from its last acknowledged write; the settle watch stopped at its 600 s limit" in html
    v = campaign_tests.p50_log_sd([10.0 + j % 7 for j in range(20)])
    assert v == round(v, 6) and campaign_tests.rounded({"x": v})["x"] == round(v, 4)     # D-223: stored at 4

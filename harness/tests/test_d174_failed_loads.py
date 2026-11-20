# SPDX-License-Identifier: Apache-2.0
"""D-174: an OS-OPT bulk answered with no response or a gateway error (502, 503, 504) stops the load and nothing is
sent again; what the client recorded about it (file, bulk number, HTTP status, documents, elapsed time, error text)
reaches the load failure text and, as "Failed load requests", the full and concise reports, from the clients'
request records only. Files stopped because of it count as not sent."""
import json
import pickle

import pytest

from obench import failedexec
from obench.drivers import ingest
from obench.loaders import os_bulk

from test_ambiguous import _run_file


def test_an_ambiguous_bulk_is_recorded_with_its_file_bulk_and_error(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["ok", "drop_503"])     # D-176: a 502 is re-sent, a 503 is not
    with pytest.raises(os_bulk.AmbiguousBulkError) as ei:
        os_bulk._bulk_file(job)
    assert srv.bulks == 2                                       # nothing is sent again
    info = ei.value.info
    assert (info["file"], info["index"], info["bulk"], info["code"], info["docs"]) == ("f.parquet", "ix", 2, 503, 10)
    assert info["error"] == "Service Unavailable"
    e2 = pickle.loads(pickle.dumps(ei.value))                   # crosses the loader's process pool
    assert e2.info == info and str(e2) == str(ei.value) and "cannot be checked without a row id" in str(e2)
    recs = [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]
    amb = recs[-1]
    assert (amb["code"], amb["file"], amb["bulk"], amb["error"]) == (503, "f.parquet", 2, "Service Unavailable")
    assert "error" not in recs[0] and (recs[0]["file"], recs[0]["bulk"]) == ("f.parquet", 1)   # D-176: file, bulk


def test_an_aborted_file_carries_its_file(monkeypatch, tmp_path):
    (tmp_path / "ABORT").write_text("other.parquet")
    srv, job = _run_file(monkeypatch, tmp_path, [])
    with pytest.raises(os_bulk.AmbiguousBulkError) as ei:
        os_bulk._bulk_file(job)
    assert ei.value.info == {"file": "f.parquet", "index": "ix", "aborted": True, "bulk": 0} and srv.bulks == 0


def _os_worker_result():
    bad = {"target": "logs", "file": "part-000003.parquet", "index": "obench-logs-r2", "bulk": 41, "docs": 7272,
           "latency_s": 0.072, "status": 502, "reason": "Bad Gateway",
           "error": "AmbiguousBulkError: obench-logs-r2: bulk of 7272 documents answered 502; its outcome cannot be "
                    "checked without a row id"}
    ab = [{"target": "logs", "file": "part-%06d.parquet" % i, "index": "obench-logs-r2", "aborted": True,
           "error": "AmbiguousBulkError: load aborted: another file of this client could not be resolved exactly"}
          for i in range(4, 10)]
    return {"system": "os", "conc": 72, "files": 7, "per_file": [bad] + ab, "failed": 7}


def test_the_failure_text_names_the_os_file_bulk_and_reason_and_counts_aborted_files_as_not_sent():
    t = ingest.load_failure_text([_os_worker_result()])
    assert t.startswith("os loader, 7 files: 1 failed, 6 not sent after a failure; logs part-000003.parquet bulk 41 "
                        "on the client: status 502: AmbiguousBulkError: obench-logs-r2: bulk of 7272 documents "
                        "answered 502; its outcome cannot be checked without a row id (Bad Gateway)")
    # a record of a run before D-174 (no aborted flag) is recognised by its text
    old = {"system": "os", "files": 2, "per_file": [{"error": "AmbiguousBulkError: load aborted: another file of this "
                                                              "client could not be resolved exactly"}] * 2}
    assert ingest.load_failure_text([old]).startswith("os loader, 2 files: 0 failed, 2 not sent after a failure")


def _attempt(tmp_path, with_text=True):
    ad = tmp_path / "r2-TC-ING-01-os" / "a1"
    a, b = ad / "load" / "client-cli-a", ad / "load" / "client-cli-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    rec = {"t": 1795189183.5, "lat": 0.072, "index": "obench-logs-r2", "docs": 7272, "bytes": 0, "code": 502,
           "items_429": 0, "items_err": 0}
    if with_text:
        rec.update(file="part-000003.parquet", bulk=41, error="<html>502 Bad Gateway from 10.1.2.3</html>")
    ok = {"t": 1795189180.0, "lat": 0.5, "index": "obench-logs-r2", "docs": 7000, "code": 200, "items_429": 0,
          "items_err": 0}
    (a / "bulks-11.jsonl").write_text(json.dumps(ok) + "\n" + json.dumps(rec) + "\n")
    (a / "worker.json").write_text(json.dumps({"per_file": [{"error": "AmbiguousBulkError: obench-logs-r2: bulk of "
                                                                      "7272 documents answered 502; its outcome ..."}]}))
    ins = [{"t0": 1795189170.0, "t": 1795189171.0, "lat": 1.0, "target": "spans", "file": "part-000001.parquet",
            "slice": 3, "rows": 1000000, "status": 200},
           {"t0": 1795189172.0, "t": 1795189174.25, "lat": 2.25, "target": "spans", "file": "part-000001.parquet",
            "slice": 4, "rows": 1000000, "status": 500, "error": "Code: 241. DB::Exception: memory limit exceeded",
            "ambiguous": [{"status": 500, "outcome": "unresolved"}]}]
    (b / "inserts.jsonl").write_text("".join(json.dumps(x) + "\n" for x in ins))
    return str(ad)


def test_load_failures_come_from_the_client_records_only(tmp_path):
    fl = failedexec.load_failures(_attempt(tmp_path))
    assert fl["failed_total"] == 2
    ins, bulk = fl["failed"]                                    # in start order
    assert bulk == {"client": "cli-a", "started_utc": "2026-11-20T15:39:43.428Z", "elapsed_ms": 72.0,
                    "http_status": 502, "target": "obench-logs-r2", "file": "part-000003.parquet",
                    "request": "bulk 41", "count": 7272, "outcome": "unresolved",
                    "error": bulk["error"]}
    assert "10.1.2.3" not in bulk["error"] and "502 Bad Gateway" in bulk["error"]
    assert (ins["client"], ins["request"], ins["http_status"], ins["count"], ins["outcome"]) == (
        "cli-b", "slice 4", 500, 1000000, "unresolved")
    assert failedexec.load_failures(str(tmp_path)) is None      # nothing recorded: nothing listed


def test_a_record_before_d174_takes_its_error_text_from_the_worker_result(tmp_path):
    fl = failedexec.load_failures(_attempt(tmp_path, with_text=False))
    b = [r for r in fl["failed"] if r["client"] == "cli-a"][0]
    assert "file" not in b and b["request"] == "bulk" and b["error"].startswith("AmbiguousBulkError: obench-logs-r2")


def test_both_views_list_the_failed_load_requests(tmp_path):
    from obench.report import campaign_tests, concise
    u = {"round": 2, "test": "TC-ING-01", "system": "os", "run": "x-m-dry-run-03-b", "status": "failed",
         "gates_failed": ["G-03"], "failed_loads": failedexec.load_failures(_attempt(tmp_path))}
    full = campaign_tests.fl_html([u])
    assert 'id="failed-loads"' in full and 'id="fl-r2-TC-ING-01-os-x-m-dry-run-03-b"' in full
    assert "2 failed load requests (gates failed: G-03)" in full and "part-000003.parquet" in full
    assert "bulk 41" in full and "slice 4" in full and "2026-11-20T15:39:43.428Z" in full and ">502<" in full
    short = concise.failed_html([u])
    assert 'id="failed-loads"' in short and "#fl-r2-TC-ING-01-os-x-m-dry-run-03-b" in short and "bulk 41" in short
    assert campaign_tests.fl_html([]) == "" and concise.failed_html([{"round": 1}]) == ""

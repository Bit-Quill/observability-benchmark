# SPDX-License-Identifier: Apache-2.0
"""D-176: the OS-OPT retry rules by error type, the whole-bulk 502 re-send with its cap, an ambiguous item that stops
the load, G-03 unchanged, and the "with retries" flag and every load error in both report views and in Mission
Control, from the clients' own records (the pre-built bulk path of tier M is the one exercised here; the Parquet
path sends through the same flush)."""
import json
import re

import pytest

import test_report_viz
from obench import loaderrors, rowcheck
from obench.drivers import ingest
from obench.loaders import os_bulk
from obench.mc import publish as P
from test_ambiguous import _run_file
from test_d169_bulk_item_retry import _rows, _run
from test_report_concise import _build


# ------------------------------------------------------------------ the decision table
def test_the_decision_table_by_error_type():
    r = os_bulk.item_rule
    for t in ("es_rejected_execution_exception", "opensearch_rejected_execution_exception",
              "circuit_breaking_exception", "too_many_requests", "out_of_memory_exception"):
        assert r(500, t)[0] == "resend" and r(429, t)[0] == "resend"
    assert r(429, "anything")[0] == "resend"
    assert r(500, "engine_exception")[0] == "stop" and "stored twice" in r(500, "engine_exception")[1]
    for st, t in ((503, "unavailable_shards_exception"), (500, "node_not_connected_exception"), (502, None),
                  (500, "anything_new")):
        assert r(st, t)[0] == "stop"                     # any other 5xx item: ambiguous, the load stops
    assert r(400, "mapper_parsing_exception")[0] == r(409, "version_conflict_engine_exception")[0] == "error"
    assert all(len(v) == 2 and v[1] for v in list(os_bulk.ITEM_RULES.values()) +
               list(os_bulk.ITEM_STATUS_RULES.values()))           # every entry gives its reason


def _items(tmp_path):
    return [json.loads(x) for f in tmp_path.glob("items-*.jsonl") for x in f.read_text().splitlines()]


def test_out_of_memory_items_are_resent_and_recorded_per_item(monkeypatch, tmp_path):
    def fail(rnd, ids):
        return {i: (500, "out_of_memory_exception", "Unable to allocate buffer of size 131072") for i in ids[:2]} \
            if rnd == 0 else {}
    srv, st, recs = _run(monkeypatch, tmp_path, fail)
    assert sorted(srv.indexed) == sorted("%032x" % i for i in range(10)) and _rows(recs) == 10
    assert st["item_resent"] == {"500 out_of_memory_exception": 2} and st["items_unresolved"] == 0
    assert recs[1]["resend"] == "items" and recs[1]["attempt"] == 1 and "wait_s" in recs[1]
    it = _items(tmp_path)
    assert [x["action"] for x in it] == ["re-sent", "re-sent", "accepted after re-send", "accepted after re-send"]
    assert {x["first"] for x in it[2:]} == {"500 out_of_memory_exception"} and it[0]["item"] == 0


def test_an_engine_exception_item_stops_the_load_and_is_not_resent(monkeypatch, tmp_path):
    def fail(rnd, ids):
        assert rnd == 0, "an item was re-sent after an engine_exception"
        return {ids[2]: (500, "engine_exception", "engine closed with pending translog batches: engine failed on: "
                                                  "[flush failed during preIndex for writer gen=1123]"),
                ids[3]: (500, "out_of_memory_exception", "Unable to allocate buffer")}
    with pytest.raises(os_bulk.AmbiguousBulkError, match="may or may not have been stored") as ei:
        _run(monkeypatch, tmp_path, fail)
    info = ei.value.info
    assert info["items"] == {"500 engine_exception": 1} and info["docs"] == 1 and info["outcome"] == "unresolved"
    assert (tmp_path / "ABORT").exists()                                  # the client's other files stop too
    recs = [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]
    assert len(recs) == 1 and recs[0]["items_unresolved"] == 1 and recs[0]["items_err"] == 1
    assert recs[0]["items_retry"] == recs[0]["items_429"] == 0
    assert sum(r["docs"] - r["items_429"] - r["items_err"] - r["items_retry"] - r.get("items_unresolved", 0)
               for r in recs) == 8                                   # the ingest driver's row count
    assert sorted(x["action"] for x in _items(tmp_path)) == ["not stored", "unresolved"]


def test_g03_is_unchanged_a_row_stored_twice_is_a_difference():
    exp = {"totals": {"rows": 10, "http_route": 4}, "groups": {"a|2026-01-01|Unset": 10}}
    got = {"totals": {"rows": 11, "http_route": 4}, "groups": {"a|2026-01-01|Unset": 11}}
    ok, diff = rowcheck.compare(exp, got)
    assert not ok and diff["totals.rows"] == {"expected": 10, "got": 11}
    assert rowcheck.compare(exp, exp)[0]


# ------------------------------------------------------------------ whole-bulk 502
def _recs(tmp_path):
    return [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]


def test_a_502_bulk_is_resent_and_every_attempt_recorded(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["drop_502", "drop_502", "ok", "ok"])
    st = os_bulk._bulk_file(job)
    assert srv.bulks == 4 and srv.docs == 20 and st["bulks_resent_502"] == 2 and st["retry_s"] >= 0
    recs = _recs(tmp_path)
    assert [(r["code"], r.get("outcome"), r.get("attempt"), r.get("resend")) for r in recs] == [
        (502, "re-sent", 0, None), (502, "re-sent", 1, None), (200, None, 2, "502"), (200, None, None, None)]
    assert recs[2]["wait_s"] == 4.0 and recs[0]["bulk"] == recs[2]["bulk"] == 1
    assert ingest.item_failure_summary(recs)["items_failed"] == 0


def test_a_502_after_three_resends_stops_the_load(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["drop_502"] * 4)
    with pytest.raises(os_bulk.AmbiguousBulkError, match="unresolved after 3 re-sends") as ei:
        os_bulk._bulk_file(job)
    assert srv.bulks == 4 and ei.value.info["outcome"] == "unresolved after 3 re-sends"
    assert [r.get("outcome") for r in _recs(tmp_path)] == ["re-sent"] * 3 + ["unresolved after 3 re-sends"]


def test_the_502_resend_cap_is_shared_by_the_clients_processes(monkeypatch, tmp_path):
    monkeypatch.setattr(os_bulk, "BULK_RESEND_FLOOR", 1)
    srv, job = _run_file(monkeypatch, tmp_path, ["drop_502", "ok", "drop_502"])
    with pytest.raises(os_bulk.AmbiguousBulkError, match="re-send cap was reached"):
        os_bulk._bulk_file(job)
    assert len(list((tmp_path / "resend-502").iterdir())) == 1        # one re-send, then the cap
    b = os_bulk.ResendBudget(str(tmp_path))
    assert not b.allow()                                              # another process of the client sees it too
    assert os_bulk.BULK_RESEND_CAP == 50 and os_bulk.BULK_RESEND_TRIES == 3


def test_503_504_and_no_response_are_never_resent(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["drop_503"])
    with pytest.raises(os_bulk.AmbiguousBulkError):
        os_bulk._bulk_file(job)
    assert srv.bulks == 1 and not (tmp_path / "resend-502").exists()


# ------------------------------------------------------------------ records -> summary, flag, both views, MC
T0 = 1795188500.0


def write_records(cdir, items=True):
    """A client's records of one OS-OPT load: logs re-sent after out_of_memory_exception (accepted), spans with
    an engine_exception that stopped the load and a 502 re-sent once and accepted."""
    cdir.mkdir(parents=True, exist_ok=True)
    b = [{"t": T0 + 1, "lat": 2.0, "index": "obench-logs-r2", "docs": 100, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 3, "failures": {"500 out_of_memory_exception": 3},
          "reason": "Unable to allocate buffer of size 131072 due to memory limit", "file": "logs-1.parquet",
          "bulk": 1},
         {"t": T0 + 3, "lat": 0.5, "index": "obench-logs-r2", "docs": 3, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "logs-1.parquet", "bulk": 1, "resend": "items", "attempt": 1,
          "wait_s": 1},
         {"t": T0 + 4, "lat": 0.07, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 502, "items_429": 0,
          "items_err": 0, "file": "spans-1.parquet", "bulk": 1, "attempt": 0, "outcome": "re-sent",
          "error": "Bad Gateway"},
         {"t": T0 + 9, "lat": 1.0, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "spans-1.parquet", "bulk": 1, "resend": "502", "attempt": 1,
          "wait_s": 2.0},
         {"t": T0 + 10, "lat": 3.3, "index": "obench-spans-r2", "docs": 60, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "items_unresolved": 2, "failures": {"500 engine_exception": 2},
          "reason": "engine closed with pending translog batches", "file": "spans-2.parquet", "bulk": 1}]
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in b))
    if items:
        it = [{"t": T0 + 1, "index": "obench-logs-r2", "file": "logs-1.parquet", "bulk": 1, "item": k, "attempt": 0,
               "status": 500, "type": "out_of_memory_exception", "reason": "Unable to allocate buffer",
               "action": "re-sent"} for k in range(3)]
        it += [{"t": T0 + 3, "index": "obench-logs-r2", "file": "logs-1.parquet", "bulk": 1, "item": k, "attempt": 1,
                "action": "accepted after re-send", "first": "500 out_of_memory_exception"} for k in range(3)]
        it += [{"t": T0 + 10, "index": "obench-spans-r2", "file": "spans-2.parquet", "bulk": 1, "item": k,
                "attempt": 0, "status": 500, "type": "engine_exception",
                "reason": "engine closed with pending translog batches", "action": "unresolved"} for k in (4, 5)]
        (cdir / "items-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in it))


def test_the_summary_groups_every_error_with_its_outcome(tmp_path):
    write_records(tmp_path / "load" / "client-cli-a")
    s = loaderrors.summarize(str(tmp_path / "load"))
    lg = {(g["kind"], g["status"], g["type"]): g for g in s["obench-logs-r2"]["groups"]}
    oom = lg[("item", "500", "out_of_memory_exception")]
    assert (oom["count"], oom["resent"], oom["accepted_after_resend"], oom["unresolved"]) == (3, 3, 3, 0)
    assert oom["first"] == "2026-11-20T15:28:21.000Z" and oom["example"] == "Unable to allocate buffer"
    sp = {(g["kind"], g["status"], g["type"]): g for g in s["obench-spans-r2"]["groups"]}
    assert sp[("item", "500", "engine_exception")]["unresolved"] == 2
    b502 = sp[("bulk", "502", "Bad Gateway")]
    assert (b502["count"], b502["resent"], b502["accepted_after_resend"]) == (1, 1, 1)
    rq = s["obench-spans-r2"]["requests"]
    assert [(x["http_status"], x["outcome"]) for x in rq] == [(502, "re-sent"),
                                                            (200, "items unresolved: the load stopped")]
    assert s["obench-logs-r2"]["flag"] == {"items_resent": {"500 out_of_memory_exception": 3},
                                           "items_resent_total": 3, "bulks_resent": 0, "retry_s": 1.5}
    assert s["obench-spans-r2"]["flag"]["bulks_resent"] == 1 and s["obench-spans-r2"]["flag"]["retry_s"] == 3.0
    line = loaderrors.mc_line(s)
    assert line.startswith("load errors: logs: 3 x 500 out_of_memory_exception (3 re-sent)") and \
        "2 x 500 engine_exception (2 unresolved)" in line and "1 x bulk 502 Bad Gateway (1 re-sent)" in line


def test_records_before_d176_are_read_from_the_response_counts(tmp_path):
    write_records(tmp_path / "load" / "client-cli-a", items=False)
    s = loaderrors.summarize(str(tmp_path / "load"))
    lg = s["obench-logs-r2"]["groups"][0]
    assert (lg["count"], lg["resent"], lg["accepted_after_resend"]) == (3, 3, 3)      # no logs item stayed failed
    assert lg["note"] == "per-item outcome not recorded (records before D-176); no item stayed failed"
    eng = [g for g in s["obench-spans-r2"]["groups"] if g["type"] == "engine_exception"][0]
    assert eng["unresolved"] == 2 and eng.get("accepted_after_resend") is None    # a spans item stayed unresolved


def _with_load_errors(monkeypatch):
    """The synthetic campaign of test_report_concise; round 2's OS-OPT load has the records above and a row check
    that found 2 spans more than the dataset."""
    orig = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            ad = run / name / "a1"
            write_records(ad / "load" / "client-cli-a")
            (ad / "load-check.json").write_text(json.dumps({"targets": {"spans": {"equal": False, "diff": {
                "totals.rows": {"expected": 1000, "got": 1002},
                "groups": {"differ": 1, "first": [{"group": "cart|2026-01-04|Unset", "expected": 10, "got": 12}]}}},
                "logs": {"equal": True}}}))
    monkeypatch.setattr(test_report_viz, "unit", unit)


def test_the_flag_and_every_load_error_render_in_both_views(tmp_path, monkeypatch):
    _with_load_errors(monkeypatch)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    le = doc["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"]["2"]
    ev = le["evidence"]
    assert ev == "evidence-loaderr-r2-os-rs-b1.json" and (out / ev).exists()
    rec = json.loads((out / ev).read_text())
    assert rec["per_item"] and rec["records_total"] == 10 and rec["records"][0]["utc"].startswith("2026-11-20T15:28")
    flag = "with retries: 3 items re-sent (3 500 out_of_memory_exception), 1 bulks re-sent, 4.5 s in retries"
    for html in (full, page):
        i = html.index('id="load-errors"')
        sec = html[i:]
        assert flag in sec and 'href="%s"' % ev in sec
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert "out_of_memory_exception" in cells and "engine_exception" in cells and "502" in cells
        assert "items unresolved: the load stopped" in cells and "Bad Gateway" in cells
        assert "Row check (G-03) of obench-spans-r2 differs" in re.sub(r"<[^>]+>", "", sec)
    assert flag in full[:full.index('id="load-errors"')]              # next to the round's ingest figure
    assert "[OS-OPT round 2: " + flag + "]" in page                   # on the TC-ING-01 line of the test summary


def test_mission_control_names_the_load_error_counts_in_one_line(tmp_path):
    write_records(tmp_path / "load" / "client-cli-a")
    doc = ingest.write_load_errors(str(tmp_path))
    assert json.loads((tmp_path / "load-errors.json").read_text())["mc_line"] == doc["mc_line"]
    gates = [{"gate": "G-03", "status": "fail", "title": "Row check", "detail": "row check differs: spans"}]
    cause = P.short_cause("invalid", None, P.bad_gates(gates), None) + "; " + doc["mc_line"]
    assert cause.startswith("invalid: gate G-03 Row check fail; load errors: logs: 3 x 500 out_of_memory_exception")


def test_the_rules_hold_on_an_external_target_from_the_client_records_only(monkeypatch, tmp_path):
    """D-171 external domain (basic auth): the same rules, decided from what the client received."""
    from test_d169_bulk_item_retry import ItemOs
    srv = ItemOs(lambda rnd, ids: {ids[0]: (500, "engine_exception", "engine failed")} if rnd == 0 else {})
    seen = {}
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region, **k: seen.update(k) or srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    from test_d169_bulk_item_retry import _pairs
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter([(b"".join(_pairs(0, 4)), 5)]))
    job = ("f.parquet", "logs", "ix", "https://search.example.org", "eu-west-1",
           {"progress": str(tmp_path), "basic_auth_file": "/x/auth.json",
            "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b", "prefix": "p"}})
    with pytest.raises(os_bulk.AmbiguousBulkError):
        os_bulk._bulk_file(job)
    assert seen == {"basic_auth_file": "/x/auth.json"} and srv.rounds == 1
    assert [x["action"] for x in _items(tmp_path)] == ["unresolved"]

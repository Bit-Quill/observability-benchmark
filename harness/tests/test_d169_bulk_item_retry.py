# SPDX-License-Identifier: Apache-2.0
"""D-169 under the D-176 rules: OS-OPT bulk items whose error type says nothing was stored (429,
out_of_memory_exception) are re-sent alone, for at most 5 rounds; a 4xx item error is never re-sent; every failed item is counted per bulk by status and type with the
first reason (no data values), and the counts reach the load result; the rows count each document once."""
import json

from obench.drivers import ingest
from obench.loaders import multi, os_bulk


def _pairs(lo, hi):
    out = []
    for i in range(lo, hi + 1):
        out += [b'{"index":{}}\n', json.dumps({"traceId": "%032x" % i, "body": "x"}).encode() + b"\n"]
    return out


def _ids(body):
    return [json.loads(x)["traceId"] for x in body.decode().splitlines() if x.startswith('{"traceId"')]


class ItemOs:
    """Each POST: `fail(round, ids)` gives {id: (status, type, reason)} for the items that fail; the rest are
    indexed (counted once in `indexed`)."""
    def __init__(self, fail):
        self.fail, self.rounds, self.indexed, self.paths = fail, 0, [], []

    def json(self, method, path, body=None, **k):
        assert "_bulk" in path
        self.paths.append(path)
        ids = _ids(body)
        bad = self.fail(self.rounds, ids)
        self.rounds += 1
        items = []
        for i in ids:
            if i in bad:
                st, ty, rs = bad[i]
                items.append({"index": {"status": st, "error": {"type": ty, "reason": rs}}})
            else:
                self.indexed.append(i)
                items.append({"index": {"status": 201}})
        return 200, {"errors": bool(bad), "items": items}


def _run(monkeypatch, tmp_path, fail, n=10):
    srv = ItemOs(fail)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, n - 1)), n)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    st = os_bulk._bulk_file(job)
    recs = [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]
    return srv, st, recs


def _rows(recs):
    return sum(r["docs"] - r.get("items_429", 0) - r.get("items_err", 0) - r.get("items_retry", 0) for r in recs
               if r["code"] == 200)


def test_transient_shard_failures_are_resent_until_indexed(monkeypatch, tmp_path):
    first = {"%032x" % i for i in (2, 3, 4)}

    def fail(rnd, ids):
        if rnd == 0:
            return {i: (500, "out_of_memory_exception", "[ix][3] Unable to allocate buffer of size 131072")
                    for i in ids if i in first}
        if rnd == 1:
            return {i: (429, "es_rejected_execution_exception", "[node-x] rejected execution") for i in ids[:1]}
        return {}
    srv, st, recs = _run(monkeypatch, tmp_path, fail)
    assert sorted(srv.indexed) == sorted("%032x" % i for i in range(10))     # each document indexed once
    assert srv.rounds == 3 and "error.reason" in srv.paths[0]
    assert st["item_errors"] == 0 and st["item_retries_transient"] == 3 and st["item_retries_429"] == 1
    assert st["item_failures"] == {"500 out_of_memory_exception": 3, "429 es_rejected_execution_exception": 1}
    assert st["item_failure_reason"].startswith("[ix][3] Unable to allocate buffer")
    assert [(r["docs"], r["items_retry"], r["items_429"], r["items_err"]) for r in recs] == [
        (10, 3, 0, 0), (3, 0, 1, 0), (1, 0, 0, 0)]
    assert recs[0]["failures"] == {"500 out_of_memory_exception": 3} and "reason" in recs[0]
    assert _rows(recs) == 10                                                  # no row counted twice
    s = ingest.item_failure_summary(recs)
    assert s == {"item_failures": {"429 es_rejected_execution_exception": 1, "500 out_of_memory_exception": 3},
                 "item_retries": 3, "items_failed": 0,
                 "item_failure_reason": "[ix][3] Unable to allocate buffer of size 131072"}


def test_mapping_and_parse_errors_are_never_resent(monkeypatch, tmp_path):
    def fail(rnd, ids):
        assert rnd == 0, "a 4xx item was re-sent"
        return {ids[0]: (400, "document_parsing_exception",
                         "[1:40] failed to parse field [attributes.x] of type [long] in document with id 'abc'. "
                         "Preview of field's value: 'secret-value'"),
                ids[1]: (400, "mapper_parsing_exception", "failed to parse")}
    srv, st, recs = _run(monkeypatch, tmp_path, fail)
    assert srv.rounds == 1 and st["item_errors"] == 2 and st["item_retries_transient"] == 0
    assert recs[0]["items_err"] == 2 and recs[0]["items_retry"] == 0 and _rows(recs) == 8
    assert "secret-value" not in json.dumps([st, recs]) and "'abc'" not in json.dumps([st, recs])
    assert st["item_failure_reason"].startswith("[1:40] failed to parse field [attributes.x] of type [long]")


def test_items_still_failing_after_five_rounds_stay_errors(monkeypatch, tmp_path):
    bad_id = "%032x" % 7

    def fail(rnd, ids):
        return {i: (429, "circuit_breaking_exception", "[parent] Data too large") if rnd % 2 else
                (500, "out_of_memory_exception", "Unable to allocate buffer") for i in ids if i == bad_id}
    srv, st, recs = _run(monkeypatch, tmp_path, fail)
    # rounds 0, 2, 4, ...: out_of_memory_exception (5 re-sends allowed); odd rounds: 429, re-sent as before
    assert st["item_retries_transient"] == 5 and st["item_errors"] == 1
    assert sorted(srv.indexed) == sorted("%032x" % i for i in range(10) if i != 7)
    assert sum(r["items_err"] for r in recs) == 1 and _rows(recs) == 9       # G-03 still sees the missing row
    assert ingest.item_failure_summary(recs)["items_failed"] == 1


def test_item_class():
    c = os_bulk.item_class
    assert c(201, None) == "ok" and c(429, "es_rejected_execution_exception") == "429"
    assert c(500, "out_of_memory_exception") == "transient"                          # D-176: re-sent
    assert c(503, "unavailable_shards_exception") == c(500, "anything") == c(502, None) == "stop"
    assert c(500, "engine_exception") == c(504, "node_not_connected_exception") == "stop"
    assert c(400, "mapper_parsing_exception") == c(409, "version_conflict_engine_exception") == "error"


def test_summaries_subtract_resent_items(tmp_path):
    recs = [{"t": 1.0, "lat": 0.1, "index": "ix", "docs": 10, "bytes": 1000, "code": 200, "items_429": 0,
             "items_err": 0, "items_retry": 3},
            {"t": 2.0, "lat": 0.1, "index": "ix", "docs": 3, "bytes": 300, "code": 200, "items_429": 0,
             "items_err": 0, "items_retry": 0}]
    (tmp_path / "client-cli-a").mkdir()
    (tmp_path / "client-cli-a" / "bulks-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))
    s = multi.summarize(str(tmp_path), "os", 0.0, 10.0)
    assert round(s["rows_per_s"] * s["window_s"]) == 10 and s["errors"] == 0


def test_the_merged_report_lists_bulk_item_failures():
    from obench.report import campaign_tests as ct
    tg = {"logs": {"rows": 9, "rows_per_s": 1.0, "errors": 1, "rejected": 0,
                   "item_failures": {"503 unavailable_shards_exception": 4}, "item_retries": 3, "items_failed": 1,
                   "item_failure_reason": "[ix][3] primary shard is not active"},
          "spans": {"rows": 10, "rows_per_s": 1.0, "errors": 0, "rejected": 0}}
    us = [{"test": "TC-ING-01", "system": "os", "round": 1, "status": "done",
           "result": {"rows": 19, "seconds": 1, "rows_per_s": 19.0, "identity": {"logs": False, "spans": True},
                      "targets": tg}}]
    data = {}
    h = ct.sec_ingest(us, [1], data)
    assert "Bulk item failures" in h and "503 unavailable_shards_exception: 4" in h and "primary shard" in h
    assert data["TC-ING-01"]["os"]["item_failures"]["1"]["logs"]["items_failed"] == 1
    assert "spans" not in data["TC-ING-01"]["os"]["item_failures"]["1"]
    tg["logs"] = {k: v for k, v in tg["logs"].items() if not k.startswith("item")}
    assert "Bulk item failures" not in ct.sec_ingest(us, [1], {})

# SPDX-License-Identifier: Apache-2.0
"""Drivers and loaders: open-loop dispatch, bulk loads and their retry rules, ingest and serial readings, storage
and merge readings, the calibration cross-check and the live counters."""
import http.server
import json
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench.backends.chhttp import ChBackend
from obench.backends.ppl import OsHttp, PplBackend
from obench.clock import RealClock
from obench.drivers import ingest, throughput
from obench.drivers.common import Item, run_open_loop
from obench.drivers.throughput import STALLED
from obench.loaders import os_bulk, sizes, stream as stream_mod
from obench.qualify import cal
from obench.report import combinedcheck
from obench.report.combined import collect, extra as X, model as cmodel, storage
from obench.report.combined.fmt import Numbers
from obench.rundir import Requests
from obench.telemetry.collect import EngTelemetry
from obench.unitlive import UnitLive


# ------------------------------------------------------------------ the reader on recorded responses
# Two indices of 6 primaries and 0 replicas on 3 data nodes and 3 ClickHouse shards of 1 replica: the responses
# below have the shape each API returns; the values are synthetic.
CAT = [{"index": "obench-logs-r1", "health": "green", "status": "open", "pri": "6", "rep": "0",
        "docs.count": "100000001", "docs.deleted": "0", "store.size": "20000000123",
        "pri.store.size": "20000000123", "creation.date.string": "2026-11-24T13:40:11.930Z"},
       {"index": "obench-spans-r1", "health": "green", "status": "open", "pri": "6", "rep": "0",
        "docs.count": "99000002", "docs.deleted": "0", "store.size": "10000000456",
        "pri.store.size": "10000000456", "creation.date.string": "2026-11-24T13:40:13.029Z"}]


STATS = {"indices": {"obench-logs-r1": {"primaries": {"store": {"size_in_bytes": 20000000123},
                                                      "docs": {"count": 100000001}},
                                        "total": {"store": {"size_in_bytes": 20000000123},
                                                  "docs": {"count": 100000001}, "merges": {"current": 0},
                                                  "segments": {"count": 147}}},
                     "obench-spans-r1": {"primaries": {"store": {"size_in_bytes": 10000000456},
                                                       "docs": {"count": 99000002}},
                                         "total": {"store": {"size_in_bytes": 10000000456},
                                                   "docs": {"count": 99000002}, "merges": {"current": 0},
                                                   "segments": {"count": 115}}}}}


def _segs(ix, n, total):
    return [{"index": ix, "prirep": "p", "size": str(total // n + (total % n if i == 0 else 0))} for i in range(n)]


SEGS = _segs("obench-logs-r1", 147, 19000000001) + _segs("obench-spans-r1", 115, 9500000002)
ALLOC = [{"node": "n1", "disk.indices": "10000000000", "shards": "5"},
         {"node": "n2", "disk.indices": "10000000000", "shards": "5"},
         {"node": "n3", "disk.indices": "10000426579", "shards": "5"}]          # our two indices + 426,000 B


def test_read_ch_reads_every_node_by_host_and_records_no_host_name():
    class Ch:
        hosts = ["ip-10-0-0-1.internal", "ip-10-0-0-2.internal"]
        sent = []

        def query(self, sql, host=None, timeout_s=None):
            self.sent.append((host, sql))
            if "system.parts" in sql:
                return {"rows": [[2, 5, 100, 80, 600, 10, 30, 4, 9]]}
            if "system.tables" in sql:
                return {"rows": [[5, 100]]}
            if "system.clusters" in sql:
                return {"rows": [[1, 1, "ip-10-0-0-1.internal"], [2, 1, "ip-10-0-0-2.internal"]]}
            return {"rows": [[10]]}
    ch = Ch()
    r = sizes.read_ch({"ch": {"cluster": "obench"}}, "cs", {"logs": ("db_cs", "otel_logs")}, ch=ch)
    assert [n["node"] for n in r["targets"]["logs"]["nodes"]] == ["node 1", "node 2"]
    assert {h for h, q in ch.sent if "system.parts" in q} == set(Ch.hosts)
    assert all(q.lstrip().upper().startswith("SELECT") for _, q in ch.sent)
    assert "ip-10" not in json.dumps(r) and r["cluster"] == {"cluster": "obench", "shards": 2,
                                                              "replicas_per_shard": 1, "hosts": 2}
    assert r["targets"]["logs"]["rows"] == 10 and r["targets"]["logs"]["bytes"] == 200


def test_read_os_sends_only_gets():
    sent = []

    class H:
        def json(self, method, path, timeout_s=None):
            sent.append((method, path))
            if path.startswith("/_cat/indices/"):
                return 200, CAT
            if "/_stats/" in path:
                return 200, STATS
            if path.startswith("/_cat/segments"):
                return 200, SEGS
            if path.startswith("/_cat/allocation"):
                return 200, ALLOC
            return 200, [{"index": c["index"], "store.size": c["store.size"]} for c in CAT]
    r = sizes.read_os({}, {"logs": "obench-logs-r1", "spans": "obench-spans-r1"}, http=H(),
                      count=lambda ix: 1, cw={"value": None, "note": "x"})
    # D-383: plus one _settings read per target for its compression
    assert {m for m, _ in sent} == {"GET"} and len(sent) == 7
    assert sum(1 for _, p in sent if "/_settings?" in p) == 2
    assert r["targets"]["spans"]["store_bytes"] == 10000000456


def _items(tmp_path):
    return [json.loads(x) for f in tmp_path.glob("items-*.jsonl") for x in f.read_text().splitlines()]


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


def test_503_504_and_no_response_are_never_resent(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["drop_503"])
    with pytest.raises(os_bulk.AmbiguousBulkError):
        os_bulk._bulk_file(job)
    assert srv.bulks == 1 and not (tmp_path / "resend-502").exists()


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


class FakeOs:
    """`plan` gives the outcome of successive bulk POSTs: ok, apply_502 / apply_503 (applied, 502 / 503 returned),
    drop_502 / drop_503 (not applied)."""
    def __init__(self, plan=()):
        self.docs, self.plan, self.bulks = 0, list(plan), 0

    def json(self, method, path, body=None, **k):
        if "_bulk" in path:
            self.bulks += 1
            n = body.rstrip(b"\n").count(b"\n") // 2 + 1
            mode = self.plan.pop(0) if self.plan else "ok"
            if mode in ("ok", "apply_502", "apply_503"):
                self.docs += n
            if mode == "ok":
                return 200, {"errors": False}
            return (503, {"_text": "Service Unavailable"}) if mode.endswith("503") else (502, {"_text": "Bad Gateway"})
        raise AssertionError(path)


def _run_file(monkeypatch, tmp_path, plan):
    srv = FakeOs(plan)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, 9)), 10), (b"".join(_pairs(10, 19)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    return srv, job


def _built(tmp_path, store, seg):
    run = "st1-r1"
    rdir, _, _ = _fixture(tmp_path, run)
    p = rdir / "r1-TC-STO-01-os" / "a1" / "result.json"
    r = json.loads(p.read_text())
    r["targets"]["logs"].update(bytes=store, pri_store_bytes=store, segments={"primary": {"bytes": seg, "count": 7}})
    p.write_text(json.dumps(r))
    raw = collect.Raw(str(tmp_path / "raw"))
    D = collect.collect(raw, [{"wl": "W1", "tier": "XS", "label": "XS", "stack": "st1", "run": run, "campaign": "c",
                               "s3": "", "unscored": []}], log=lambda *_: None)
    rp = _report(tmp_path, run, D)
    D["jobs"][0]["report"] = rp
    M, problems = cmodel.build(D, {rp: {"doc": json.load(open(rp)), "sha256": "0" * 64, "file": rp}})
    assert problems == []
    runs = [{"wl": "W1", "label": "XS", "stack": "st1", "run": run, "report": rp, "campaign": "c"}]
    return M, runs


def _ctx(M, live=None):
    nb = Numbers()
    return types.SimpleNamespace(jobs=M["jobs"], live=live, N=nb.n, nb=nb)


def test_extra_space_is_named_with_live_segments_and_checked(tmp_path):
    M, runs = _built(tmp_path, 300_000_000, 180_000_000)
    (j, t, s, g, x), = X.affected(M["jobs"])
    assert (t, s, g, x) == ("logs", 300_000_000, 180_000_000, 120_000_000)
    C = _ctx(M)
    html = storage.extra_block(C)
    assert "OpenSearch space that no live segment uses" in html and "the W1 XS logs index" in html
    keys = {k["k"]: k for k in C.nb.kv}
    assert keys["W1|XS|sto|os_live|logs"]["v"] == 180_000_000 and keys["W1|XS|sto|os_extra|logs"]["v"] == 120_000_000
    assert keys["W1|XS|sto|ratio_live|logs"]["text"] == "180000.00\u00d7"         # ClickHouse holds 1,000 B
    assert keys["sto|os_extra_min"]["v"] == 10 ** 7
    # D-467: the page counts live segments; this block gives the store on disk beside them
    assert keys["W1|XS|sto|os_store|logs"]["v"] == 300_000_000 and M["jobs"][0]["sto"]["os"]["targets"]["logs"] == \
        180_000_000 and "W1|XS|sto|os|logs" not in keys
    res = combinedcheck.check(C.nb.kv, str(tmp_path / "raw"), runs)
    assert res["diffs"] == [] and res["checked"] == 2 * len(C.nb.kv)
    bad = [dict(k) for k in C.nb.kv]
    for k in bad:
        if k["k"] == "W1|XS|sto|os_live|logs":
            k["v"] += 1
    assert {d["key"] for d in combinedcheck.check(bad, str(tmp_path / "raw"), runs)["diffs"]} == \
        {"W1|XS|sto|os_live|logs"}


def test_storage_counts_opensearch_live_segments_as_clickhouse_counts_active_parts():
    """D-467 on the records of p1-os39-np2 W2 S (attempt 1, read 2026-11-28T06:08Z): the store held 70,853,203,085 B
    and the live segments 39,345,823,199 B; the record's `bytes` is the store, a report counts the live segments,
    ClickHouse keeps the bytes of its active parts, and the store is shown beside the live segments."""
    from obench.loaders import sizes
    from obench.report import storage as rst
    old = {"index": "obench-w2-r1", "bytes": 70_853_203_085, "store_bytes": 70_853_203_085,
           "pri_store_bytes": 70_853_203_085, "rows": 100_000_000,
           "segments": {"primary": {"bytes": 39_345_823_199, "count": 71}}}
    assert sizes.os_live_bytes(old) == sizes.os_counted_bytes(old) == 39_345_823_199
    assert sizes.os_counted_bytes({"bytes": 5}) == 5               # no segment sizes: the record's own figure
    ch = {"bytes": 39_839_491_196, "bytes_on_disk": 39_839_491_196, "rows": 100_000_000}
    ds = {"w2": {"manifest_bytes": 20_428_678_438, "manifest_rows": 100_000_000}}
    units = [{"system": "os", "round": 1, "result": {"targets": {"w2": old}, "checks": [], "dataset": ds}},
             {"system": "cs", "round": 1, "result": {"targets": {"w2": ch}, "checks": [], "dataset": ds}}]
    b = rst.summarize(units)["1"]["bytes"]
    assert b["os_disk"]["w2"] == 39_345_823_199 and b["os_store"]["w2"] == 70_853_203_085
    assert b["ch_disk"]["w2"] == 39_839_491_196 and round(b["os_vs_ch"]["w2"], 4) == 0.9876


def test_storage_reports_recompute_per_row_figures_from_the_live_segments():
    """D-467: the record's bytes per row and ratio to Parquet were computed from the store when it was read; a report
    computes them again from the live segments, and leaves a ClickHouse-like record without segments as it is."""
    from obench.loaders import sizes
    rec = {"bytes": 900, "store_bytes": 900, "rows": 10, "parquet_bytes": 300, "bytes_per_row": 90.0,
           "ratio_vs_parquet": 3.0, "segments": {"primary": {"bytes": 500, "count": 2}}}
    c = sizes.os_counted(rec)
    assert (c["bytes"], c["bytes_per_row"], c["ratio_vs_parquet"], c["store_bytes"]) == (500, 50.0, 500 / 300, 900)
    assert rec["bytes"] == 900                                      # the record itself is not changed
    assert sizes.os_counted({"bytes": 7, "bytes_per_row": 1.0}) == {"bytes": 7, "bytes_per_row": 1.0}


def _parquet(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    cols = {k: [r.get(k) for r in rows] for k in ("qid", "purpose", "status", "latency_ms", "http_status", "new_conn",
                                                   "error", "t_start_ns")}
    pq.write_table(pa.table(cols), str(path))


def _unit(rdir, unit, result, rows=None):
    d = rdir / unit / "a1"
    d.mkdir(parents=True, exist_ok=True)
    (rdir / unit / "manifest.json").write_text(json.dumps({"unit": unit, "current": 1, "attempts": [
        {"attempt": 1, "status": "done", "started": "2026-01-01T00:00:00Z", "ended": "2026-01-01T00:10:00Z"}]}))
    (d / "result.json").write_text(json.dumps(result))
    if rows is not None:
        _parquet(d / "requests.parquet", rows)


def _fixture(tmp, run="st1-r1", seed=1):
    rng = np.random.default_rng(seed)
    rdir = tmp / "raw" / "st1" / "conductor" / run
    hot = {s: {q: [float(round(x, 3)) for x in rng.uniform(lo, lo * 1.2, 10)] for q, lo in
               (("Q1", 10 if s == "os" else 5), ("Q2", 30 if s == "os" else 20))} for s in ("os", "ch")}
    first = {s: {"Q1": 15.0 if s == "os" else 6.0, "Q2": 40.0 if s == "os" else 22.0} for s in ("os", "ch")}
    for s, sfx in (("os", "os"), ("ch", "cs")):
        rows = [{"qid": q, "purpose": "hot", "status": "ok", "latency_ms": v, "http_status": 200, "new_conn": False,
                 "error": None, "t_start_ns": i} for q in ("Q1", "Q2") for i, v in enumerate(hot[s][q])]
        _unit(rdir, "r1-TC-SER-01-" + sfx, {"queries": {q: {"hot": hot[s][q], "errors": 0} for q in hot[s]}}, rows)
        rows2 = [{"qid": q, "purpose": "first_run", "status": "ok", "latency_ms": first[s][q], "http_status": 200,
                  "new_conn": False, "error": None, "t_start_ns": 1} for q in first[s]]
        _unit(rdir, "r1-TC-SER-02-" + sfx, {"queries": {q: {"status": "ok", "ms": first[s][q]} for q in first[s]}},
              rows2)
        _unit(rdir, "r1-TC-AA-01-" + sfx, {"drift_p90": 0.03 if s == "os" else 0.08, "drift": {}, "passes": [{}, {}]})
        _unit(rdir, "r1-TC-ING-01-" + sfx, {"rows": 1000, "seconds": 10, "rows_per_s": 100.0 if s == "os" else 900.0,
                                            "targets": {}})
        _unit(rdir, "r1-TC-STO-01-" + sfx, {"read_at": "2026-01-01T00:20:00Z", "cluster": {"shards": 3,
                                                                                          "replicas_per_shard": 1},
                                            "targets": {"logs": {"bytes": 3000 if s == "os" else 1000, "rows": 1000,
                                                                 "index": "obench-logs", "table": "db.otel_logs",
                                                                 "pri": 6, "rep": 0}},
                                            "dataset": {"logs": {"manifest_bytes": 500, "manifest_rows": 1000}}})
    for t in ("TC-VAL-01", "TC-VAL-02"):
        _unit(rdir, "r1-%s-both" % t, {"counts": {"match": 2}, "excluded": [], "status": "ok"})
    return rdir, hot, first


def _report(tmp, run, D):
    J = D["jobs"][0]
    blk = {}
    for q, x in J["queries"].items():
        c = x["cmp"]
        blk[q] = {"ratio": c["ratio"], "lo": c["ratio_lo"], "hi": c["ratio_hi"], "threshold": 0.08,
                  "reading": "lower latency: ch"}
    st = {s: J["sto"][s][0]["targets"]["logs"]["bytes"] for s in ("os", "ch")}
    rep = {"runs": [{"run_id": run, "scored_ids": ["Q1", "Q2"], "excluded": {"answers": [], "failed": []},
                     "overall": {"geomean": float(np.exp(np.mean([np.log(blk[q]["ratio"]) for q in blk]))),
                                 "lo": 1.1, "hi": 2.5, "n": 2}}],
           "catalog": {"titles": {"Q1": "one", "Q2": "two"}, "categories": {}, "unscored": {}, "labels": {}, "order": []},
           "merged": {"queries": {q: {"os_ms": J["queries"][q]["os"]["stat"]["p50"],
                                      "ch_ms": J["queries"][q]["ch"]["stat"]["p50"],
                                      "readings": ["lower latency: ch"]} for q in blk}},
           "summary": {"runs": {run: {"queries": blk}}, "examples": {}},
           "tests": {"per_test": {
               "TC-SER-01": {q: {s: {"rounds": {"1": {"ms": J["queries"][q][s]["hot"],
                                                       "p90": J["queries"][q][s]["stat"]["p90"],
                                                       "p99": J["queries"][q][s]["stat"]["p99"], "errors": 0}}}
                                 for s in ("os", "ch")} for q in blk},
               "TC-SER-02": {q: {s: {"rounds": {"1": J["queries"][q][s]["first"]["ms"]}} for s in ("os", "ch")}
                             for q in blk},
               "TC-STO-01": {"summary": {"1": {"bytes": {"os_disk": {"total": st["os"]}, "ch_disk": {"total": st["ch"]}}}}},
               "TC-ING-01": {"os": {"mean_rows_per_s": 100.0}, "ch": {"mean_rows_per_s": 900.0}},
               "TC-VAL-01": {"1": {"counts": {"match": 2}}}, "TC-VAL-02": {"1": {"counts": {"match": 2}}}},
               "cost": {"1": {"sut_usd_per_h": {"os": 5.83, "ch": 3.16}}}},
           "systems": {"datasets": {"XS": {}}, "os_cluster_settings": {run: {
               "timed": {"start": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}},
                         "end": {"search.concurrent.max_slice_count": {"value": "2", "source": "default"}}},
               "changed": []}}}}
    p = tmp / "rep" / "campaign-report.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rep))
    return str(p)


def _ctx_dispatch():
    q = SimpleNamespace(id="P", text=lambda s, l: "SELECT 1", macros={})
    seq = [0]

    def qid_for(qid, purpose, lk, i=None):
        seq[0] += 1
        return "%s:%s:%d" % (qid, purpose, seq[0])
    return SimpleNamespace(clock=RealClock(), cat=SimpleNamespace(get=lambda qid: q), qid_for=qid_for,
                           rq=Requests("cli-a"))


class _Resp:
    def __init__(self, status, content, headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}


class _Session:
    def __init__(self, resp):
        self.resp, self.sent = resp, []

    def prepare_request(self, req):
        return req.prepare()

    def send(self, prep, timeout=None, verify=None):
        self.sent.append((prep, verify))
        return self.resp


def test_open_loop_signs_after_the_slot_is_taken():
    """Through the open-loop driver: with one in-flight slot and a 300 ms answer, the second request (scheduled
    together with the first) waits for the slot and is signed only after the first answer returned."""
    signed, ends = [], []

    class _Slow(_Session):
        def send(self, prep, timeout=None, verify=None):
            time.sleep(0.3)
            ends.append(time.monotonic_ns())
            return super().send(prep, timeout, verify)
    s = _Slow(_Resp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s,
                  signer=lambda m, u, b, h: signed.append(time.monotonic_ns()) or dict(h))
    be = PplBackend({}, http=http)
    be.system, be.lang = "os", "ppl"
    items = [Item(t=0.05, qid="P", lit={}, step="s") for _ in range(2)]
    ctx = _ctx_dispatch()
    info = run_open_loop(ctx, be, items, 5.0, 1, 0.8)
    assert info["completed"] == 2 and info["max_inflight"] == 1
    assert len(signed) == 2 and signed[1] >= ends[0]   # the waiting request was signed after the slot freed
    assert max(info["slot_wait_ms"]) > 250             # and it did wait for the slot


@pytest.fixture
def env():
    """The sample env of a deployed stack (tests/fixtures/env.sample.json)."""
    return json.loads((Path(__file__).resolve().parent / "fixtures" / "env.sample.json").read_text())


def test_ch_prepare_builds_before_fire(env):
    env["ch"]["password"] = "pw"
    b = ChBackend(env)
    s = _Session(_Resp(200, b'{"meta":[{"name":"x"}],"data":[[1]]}', {"X-ClickHouse-Query-Id": "q9"}))
    b.http.s = s
    fire = b.prepare("SELECT 1 AS x", timeout_s=2.5, query_id="q9")
    assert not s.sent
    r = fire()
    assert r.status == "ok" and r.server_query_id == "q9" and r.n_rows == 1
    prep, verify = s.sent[0]
    assert "query_id=q9" in prep.url and "max_execution_time=3" in prep.url and "database=obench_r1" in prep.url
    assert prep.headers["X-ClickHouse-Key"] == "pw" and verify == "/opt/obench/tls/ca.pem"
    assert prep.body == b"SELECT 1 AS x"


class _Srv:
    """A local HTTP/1.1 server with keep-alive: answers each request with an empty bulk response, except the
    request numbers in `drop`, whose connection it closes after reading the request, without an answer."""

    def __init__(self, drop=()):
        me = self
        self.n, self.drop, self.ports = 0, set(drop), []

        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _any(self):
                ln = int(self.headers.get("Content-Length") or 0)
                if ln:
                    self.rfile.read(ln)
                me.n += 1
                me.ports.append(self.client_address[1])
                if me.n in me.drop:
                    self.close_connection = True       # no status line: the client sees RemoteDisconnected
                    return
                b = b'{"errors":false,"items":[]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            do_POST = do_GET = _any

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def client(self) -> OsHttp:
        return OsHttp("http://127.0.0.1:%d" % self.port, "us-west-2", signer=lambda m, u, b, h: h)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv():
    s = _Srv(drop=(3,))
    yield s
    s.close()


def test_every_bulk_record_of_the_loader_carries_the_connection_fields(srv, monkeypatch, tmp_path):
    from obench.loaders import prebuilt
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv.client())
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    bodies = [(b"".join(_pairs(k * 10, k * 10 + 9)), 10) for k in range(4)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    os_bulk._bulk_file(job)                            # D-278: the bulk without a response is re-sent
    recs = [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]
    peer = "127.0.0.1:%d" % srv.port
    assert [(r["peer"], r["lport"], r["conn_reused"], r["conn_requests"]) for r in recs[:3]] == [
        (peer, srv.ports[0], False, 0), (peer, srv.ports[0], True, 1), (peer, srv.ports[0], True, 2)]
    assert recs[2]["code"] == 0 and recs[0]["code"] == recs[1]["code"] == 200
    assert [r["code"] for r in recs[3:]] == [200, 200]
    assert (recs[3]["lport"], recs[3]["conn_reused"], recs[3]["conn_requests"]) == (srv.ports[3], False, 0)
    assert all(isinstance(r["conn_age_s"], float) for r in recs)
    assert recs[2]["error"].startswith("connection:")        # the no-response record, plus the fields


ING = 1000.0
SLO = 1000.0
WALL0 = 1_000.0
MEAS = 600.0


class _Stream:
    """stop() -> per-second ingest log entries (t, rows, errors, rejected) over [t0, t1] and the down intervals."""

    def __init__(self, down=(), rows_per_s=ING, rejected_at=(), error=None, t0=WALL0 - 200, t1=WALL0 + 5000):
        self.down, self.rows_per_s = [list(d) for d in down], rows_per_s
        self.rejected_at, self.error = rejected_at, error
        self.t0, self.t1, self.env = t0, t1, None

    def start(self, target, rows_per_s, out_dir):
        pass

    def stop(self):
        log = [[float(t), int(self.rows_per_s), 0, 1 if t in self.rejected_at else 0]
               for t in range(int(self.t0), int(self.t1) + 1)]
        return {"rows": sum(x[1] for x in log), "seconds": self.t1 - self.t0, "rows_per_s": ING, "log": log,
                "senders_down": self.down, "stalls": [], "errors": 0, "rejected": len(self.rejected_at),
                "error": self.error}


def _hold_ctx(monkeypatch, stream, p99=300.0):
    """A hold of TC-CON-05@50 whose levels each run MEAS s from WALL0 (level k at WALL0 + k * (MEAS + 60))."""
    rows, n = [], [0]

    def one(ctx, be, weights, rate, p, rc, name, seed_salt=""):
        k = n[0]
        n[0] += 1
        t0 = WALL0 + k * (MEAS + 60)
        for j in range(int(rate * MEAS)):
            rows.append({"step": name, "purpose": "q", "t_sched_ns": int((t0 + j / rate) * 1e9), "status": "ok",
                         "latency_corr_ms": p99, "latency_ms": p99})
        return {"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": 0.0,
                "lag_p99_ms": 0.3, "inflight_cap_full": False, "t0_wall": t0, "t1_wall": t0 + MEAS}
    monkeypatch.setattr(throughput, "_one_step", one)
    monkeypatch.setattr(throughput, "_stream", lambda ctx: stream)
    level = {"mix": "M-MIX", "reading": {"best": {"step": "k"}}, "steps": [{"step": "k", "offered_rps": 2.0}],
             "ingest_rows_s": ING}
    return SimpleNamespace(clock=SimpleNamespace(sleep=lambda s: None),
                           params={"of": ["TC-CON-05@50"], "hold_s": MEAS, "window_s": 300, "step_downs": 2},
                           backend=lambda: None, rctx=lambda: None, system="os", ad=".", scale=lambda x: float(x),
                           result_of=lambda tid, s: {"levels": {"50": level}}, env={"kind": "fake", "run_id": "t"},
                           rq=SimpleNamespace(rows=rows),
                           cat=SimpleNamespace(mixes={"M-MIX": {"weights": {"Q": 1.0}, "slo": {"p99_ms": SLO}}}))


def test_a_hold_level_with_rejected_writes_is_invalid(monkeypatch):
    r = throughput.run_hold(_hold_ctx(monkeypatch, _Stream(rejected_at=(int(WALL0) + 50,))))
    h = r["holds"]["TC-CON-05@50"]
    assert h["steps"][0]["invalid"] == "0 failed and 1 rejected writes" and h["sustained_rps"] is None


def _step(name, rate, p99, **kw):
    return dict({"step": name, "offered_rps": rate, "achieved_rps": rate, "p99_ms": p99, "error_rate": 0.0,
                 "lag_p99_ms": 0.3, "client_cpu_pct": 10.0, "inflight_cap_full": False}, **kw)


def _sender():
    s = stream_mod.Stream({}, "os")
    s._prog = [0.0] * stream_mod.PROG_W
    return s


def test_a_bulk_abandoned_at_its_deadline_is_no_heartbeat_when_it_times_out():
    s = _sender()
    s._inflight[7] = {"t0": time.monotonic() - s.deadline_s - 1, "abandoned": False}
    assert s._reap(threading.Semaphore(0)) == 1
    assert s.stats["deadline_errors"] == 1 and s.stats["errors"] == 1 and s._prog[1] == 0
    rec = {"id": 7, "abandoned": False}
    s._send = lambda docs: (rec.update(abandoned=True), setattr(s._tl, "answered", False), (False, False))[2]
    s._post(["d"], 1, threading.Semaphore(0), rec)
    assert s._prog[1] == 0 and s.stats["late_answers"] == 0


def test_a_tc_con_05_step_with_a_sender_down_is_invalid_and_left_out_of_the_reading(monkeypatch):
    t = [WALL0 + k * 300 for k in range(3)]
    steps = [_step("L50-10%", 10.0, 300.0, t0_wall=t[0], t1_wall=t[0] + 240),
             _step("L50-25%", 25.0, 300.0, t0_wall=t[1], t1_wall=t[1] + 240),
             _step("L50-40%", 40.0, 3000.0, t0_wall=t[2], t1_wall=t[2] + 240)]
    monkeypatch.setattr(throughput, "_mix", lambda ctx, mix: {"weights": {}, "slo": {"p99_ms": SLO}})
    monkeypatch.setattr(throughput, "_lower_of", lambda *a: (ING * 2, {"os": ING * 2}))
    monkeypatch.setattr(throughput, "_knee", lambda r: 100.0)
    monkeypatch.setattr(throughput, "_headroom", lambda *a: {"ok": True})
    monkeypatch.setattr(throughput, "_stream", lambda ctx: _Stream(down=[(t[1] + 50, t[1] + 120, 0)]))
    monkeypatch.setattr(throughput, "sweep_core", lambda ctx, be, q, rc, prefix="": {"steps": steps, "reading": {}})
    ctx = SimpleNamespace(clock=SimpleNamespace(sleep=lambda s: None),
                          params={"levels": [50], "steps_pct": [10, 25, 40]}, backend=lambda: None,
                          rctx=lambda: None, system="os", ad=".", scale=lambda x: float(x),
                          result_of=lambda tid, s: {"x": 1}, env={"kind": "fake", "run_id": "t"})
    r = throughput.run_sweep_ingest(ctx)
    lv = r["levels"]["50"]
    assert lv["invalid_steps"] == ["L50-25%"] and lv["steps"][1]["invalid"] == STALLED
    assert lv["reading"]["best"]["step"] == "L50-10%"


class _R:
    status = "ok"
    t_start_ns = 0
    t_end_ns = 2_000_000


class _Backend:
    def __init__(self, env, database=None, pin_host=None, seen=None):
        self.database = "db"
        self.http = SimpleNamespace(hosts=["h1"], port=8443, user="u", password="p", endpoint="https://os")
        self.path = "/_plugins/_ppl"

    def execute(self, text, **kw):
        assert isinstance(text, str)
        _seen["drv"].append(text)
        return _R()

    def noop(self):
        return _R()


_seen: dict = {}


@pytest.fixture
def stub(monkeypatch):
    import obench.backends.chhttp as chm
    import obench.backends.ppl as pm
    _seen.clear()
    _seen.update(curl=[], drv=[])
    monkeypatch.setattr(chm, "ChBackend", _Backend)
    monkeypatch.setattr(pm, "PplBackend", _Backend)


def test_cross_check_records_driver_requests_and_the_difference(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(cal, "curl_ch", lambda env, http, host, sqls, db: ([3.0] * len(sqls), 0))
    seen = []
    r = cal.cal01({}, str(tmp_path), n_noop=0, n_cross=2, cross={"ch": [("Q4", ["SELECT %d" % i for i in range(6)])]},
                  record=lambda qid, i, res: seen.append((qid, i, res.status)))
    c = r["cross"][0]
    assert seen == [("Q4", 0, "ok"), ("Q4", 1, "ok")]
    assert c["agree"] and c["side"] == "faster" and c["driver_minus_curl_ms"] == -1.0 and c["request_errors"] == 0
    assert r["request_errors"] == 0 and "one-sided" in r["rule"]


def test_load_counters_from_both_clients_records(tmp_path):
    lv = UnitLive(None, None, str(tmp_path))
    lv.load(1000)
    a, b = tmp_path / "load" / "client-cli-a", tmp_path / "load" / "client-cli-b"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    now = time.time()
    with open(a / "bulks-11.jsonl", "w") as f:
        f.write(json.dumps({"t": now - 5, "lat": 0.2, "docs": 100, "code": 200, "items_429": 2, "items_err": 1}) + "\n")
        f.write(json.dumps({"t": now - 4, "lat": 0.2, "docs": 100, "code": 429}) + "\n")
        f.write(json.dumps({"t": now - 3, "lat": 300, "docs": 100, "code": 0}) + "\n")
    (a / "cpu.jsonl").write_text(json.dumps({"t": now, "cpu_pct": 41.5}) + "\n")
    with open(b / "inserts.jsonl", "w") as f:
        f.write(json.dumps({"t": now - 2, "rows": 300, "status": 200,
                            "ambiguous": [{"outcome": "none"}, {"outcome": "applied"}]}) + "\n")
        f.write('{"t": %f, "rows": 5' % now)            # a partly written line is read next time
    c = lv.snapshot()
    assert c["rows_total"] == 1000 and c["rows_done"] == 97 + 300 and c["requests_done"] == 4
    assert c["retries"] == 2 + 1 + 1 and c["ambiguous"] == 1 + 2 and c["errors"] == 1
    assert c["rows_per_s_60s"] == round(397 / 60, 1) and c["client_cpu_pct"] == 41.5
    with open(b / "inserts.jsonl", "a") as f:
        f.write('0, "status": 200}\n')
    assert lv.snapshot()["rows_done"] == 397 + 50


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def _reader(seq):
    """read(targets) returning the next scripted answer {target: (merges, segments)} each call."""
    it = iter(seq)

    def read(ts):
        a = next(it)
        return {t: a[t] for t in ts}
    return read


def test_merging_again_at_the_limit_is_not_settled():
    c = Clock()
    seq = [{"logs": (0, 5)}, {"logs": (0, 5)}, {"logs": (2, 7)}]
    out = ingest.wait_settled(_reader(seq), ["logs"], clock=c, sleep=c.sleep, poll_s=10, max_s=5)
    assert out["logs"]["settled"] is False and out["logs"]["settle_note"] == "merging again after it was quiet"


# ------------------------------------------------------------------ D-186 cancel on timeout
class _OsHttp:
    """The two calls PplBackend.cancel makes: GET /_tasks?detailed=true and POST /_tasks/<id>/_cancel."""

    def __init__(self, polls_left=2, cancel_status=200):
        self.calls, self.polls_left, self.cancel_status = [], polls_left, cancel_status

    def json(self, method, path, body=None, *, timeout_s=0, ndjson=False):
        self.calls.append((method, path))
        if method == "POST":
            return self.cancel_status, ({} if self.cancel_status == 200 else {"error": "not cancellable"})
        mine = {"n1:7": {"headers": {"X-Opaque-Id": "u:Q38:hot:k:3-9"}, "cancellable": True},
                "n2:8": {"headers": {"X-Opaque-Id": "u:Q38:hot:k:3-9"}, "parent_task_id": "n1:7"},
                "n2:9": {"headers": {"X-Opaque-Id": "other"}}}
        if self.polls_left <= 0:
            mine = {"n2:9": mine["n2:9"]}
        self.polls_left -= 1
        return 200, {"nodes": {"n1": {"tasks": mine}}}


def test_os_cancels_the_requests_own_tasks_and_waits_until_they_are_gone():
    from obench.backends.ppl import PplBackend
    h = _OsHttp(polls_left=3)
    rec = PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9", sleep=lambda s: None)
    assert [c for c in h.calls if c[0] == "POST"] == [("POST", "/_tasks/n1:7/_cancel")]     # the parent only
    assert rec["tasks"] == 2 and rec["cancelled"] == 1 and not rec["still_running"] and rec["gone_after_s"] is not None
    h = _OsHttp(polls_left=10**6, cancel_status=400)
    rec = PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9", wait_s=0, sleep=lambda s: None)
    assert rec["still_running"] and rec["refused"][0]["http_status"] == 400
    h = _OsHttp(polls_left=0)
    assert PplBackend({}, http=h).cancel("u:Q38:hot:k:3-9")["tasks"] == 0 and not any(c[0] == "POST" for c in h.calls)


def test_a_failed_host_monitor_read_is_recorded_with_the_collectors_window(tmp_path, monkeypatch):
    def no_bucket(self, settle_s=12.0):
        raise KeyError("bucket")
    monkeypatch.setattr(EngTelemetry, "_hostmon", no_bucket)
    tel = EngTelemetry()
    tel.start({"run_id": "r"}, str(tmp_path))
    tel.stop()
    cov = json.loads((tmp_path / "telemetry" / "coverage.json").read_text())
    assert cov["t0"] <= cov["t1"] and cov["hostmon"] == {"error": "KeyError: 'bucket'"}

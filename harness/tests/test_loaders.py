# SPDX-License-Identifier: Apache-2.0
"""Loads: bulk item retries, failed and timed-out bulks counted as errors, the ClickHouse stream and serial
requests, the stream sender guard, tier M slices, failed load requests in the reports, pre-built body streams, the
NDJSON worker, merge gates and the row counts of a stream."""
from __future__ import annotations

import functools
import inspect
import io
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import requests

from obench import catalog, failedexec, gates
from obench.backends import pool
from obench.backends.base import Result
from obench.backends.chhttp import ChBackend, ChHttp, ch_result
from obench.backends.ppl import OsHttp, os_result
from obench.drivers import ingest
from obench.loaders import ch_ndjson, multi, os_bulk, prebuilt
from obench.loaders.osdocs import docs
from obench.loaders.stream import Stream, StreamStalled, _tb_top
from obench.rundir import Requests, write_json


# ---------------------------------------- bulk item retries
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


def case_transient_shard_failures_are_resent_until_indexed(monkeypatch, tmp_path):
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


def case_mapping_and_parse_errors_are_never_resent(monkeypatch, tmp_path):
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


def case_items_still_failing_after_five_rounds_stay_errors(monkeypatch, tmp_path):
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


def case_the_merged_report_lists_bulk_item_failures():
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


# ---------------------------------------- timeouts, errors and request building
CAT = "/_cat/shards/ix?format=json&h=shard,prirep,state,docs,unassigned.reason"


# ------------------------------------------------------------------------------------------------ SigV4 query
def _creds():
    from botocore.credentials import Credentials
    return Credentials("AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")


def _service_canonical(query: str) -> str:
    """Canonical query string the service derives from the query it receives: each name and value URI-encoded once,
    sorted by name."""
    kv = [tuple(quote(unquote(x), safe="-_.~") for x in (p.split("=", 1) + [""])[:2]) for p in query.split("&")]
    return "&".join("%s=%s" % p for p in sorted(kv))


def _signed_canonical(url: str) -> str:
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    return SigV4Auth(_creds(), "es", "us-west-2").canonical_query_string(AWSRequest(method="GET", url=url))


def case_sigv4_signs_the_query_the_wire_carries():
    o = OsHttp("https://vpc-x.us-west-2.es.amazonaws.com", "us-west-2", credentials=_creds())
    prep = o.prepare("GET", CAT)
    q = urlsplit(prep.url).query
    assert q == "format=json&h=shard%2Cprirep%2Cstate%2Cdocs%2Cunassigned.reason"
    assert _signed_canonical(prep.url) == _service_canonical(q)
    assert "Authorization" in prep.headers


# ------------------------------------------------------------------------------------------------ ambiguous bulk
class _Os504:
    def __init__(self):
        self.docs, self.bulks = 0, 0

    def json(self, method, path, body=None, **k):
        if "_bulk" in path:
            self.bulks += 1
            self.docs += body.rstrip(b"\n").count(b"\n") // 2 + 1
            return (200, {"errors": False, "items": []}) if self.bulks == 1 else (504, {"_text": "Gateway Timeout"})
        raise AssertionError(path)


def _pairs_transport(lo, hi):
    return [x for i in range(lo, hi + 1)
            for x in (b'{"index":{}}\n', json.dumps({"traceId": "%032x" % i, "body": "x"}).encode() + b"\n")]


def case_a_504_bulk_stops_the_load_and_counts_as_an_error_in_the_sweep_summary(monkeypatch, tmp_path):
    # D-138: without a row id an applied 504 cannot be told from a dropped one; the load stops, the bulk is an error
    srv = _Os504()
    cdir = tmp_path / "client-local"
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs_transport(0, 9)), 10), (b"".join(_pairs_transport(10, 19)), 10), (b"".join(_pairs_transport(20, 29)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(cdir), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b", "prefix": "p"}})
    with pytest.raises(os_bulk.AmbiguousBulkError):
        os_bulk._bulk_file(job)
    assert srv.bulks == 2
    recs = multi._records(str(tmp_path), "os")
    assert [(r["code"], r["docs"]) for r in recs] == [(200, 10), (504, 10)]
    s = multi.summarize(str(tmp_path), "os", 0.0, time.time() + 60)
    assert s["requests"] == 2 and s["errors"] == 1


# ------------------------------------------------------------------------------------------------ G-07 and classes
def _res(status):
    return Result(status=status, t_start_ns=1_000_000, t_end_ns=2_000_000, columns=[], rows=None, n_rows=0, n_bytes=0)


def _g07(ad, bad_status, n_bad, typ="sweep", best="s2"):
    rq = Requests()
    for step in ("s1", "s2"):
        for i in range(1000):
            st = bad_status if step == "s1" and i < n_bad else "ok"
            rq.add(_res(st), qid="Q7", query_id="%s-%d" % (step, i), purpose="sweep", step=step, t_sched_ns=1_000_000)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {"step_order": ["s1", "s2"],
                                                  "reading": {"best": {"step": best} if best else None}})
    return {x["gate"]: x for x in gates.evaluate(ad, {"type": typ})}["G-07"]


def case_hold_and_peak_g07_still_count_errors_only(tmp_path, typ, bad, status):
    # a hold with no sustained level is judged by its lowest level; its timeouts stay a result until a decision
    assert _g07(str(tmp_path), bad, 50, typ=typ, best=None)["status"] == status


# ------------------------------------------------------------------------------------------------ stream settings
def case_ch_stream_inserts_with_the_settings_of_its_test(load_settings):
    from obench.drivers.throughput import _scratch_env
    from obench.loaders.stream import Stream
    env = {"ch": {"hosts": [{"private_dns": "h1"}], "password": "p"}}
    s = Stream(_scratch_env(env, 50) if load_settings else env, "ch")
    sent = []

    class _Ch:
        def post(self, query, *, params=None, data=None, timeout_s=60.0, **k):
            sent.append(params)
            return 200, b"", {}, 0, 1, None
    s._tl.ch = _Ch()
    assert s._send(_logs([[]])) == (True, False)
    # TC-CON-05 and its hold: the TC-ING-01 request forms; TC-MIX-01 and TC-FRS-01: `async_insert=0` only; both
    # parse the JSON rows' nanosecond timestamps (D-143)
    js = {"date_time_input_format": "best_effort"}
    assert sent[0] == ({"async_insert": 0, "distributed_foreground_insert": 1, **js} if load_settings else
                       {"async_insert": 0, **js})


# ------------------------------------------------------------------------------------------------ timed window
def case_ch_serial_request_is_built_before_the_clock():
    b = ChBackend({"ch": {"hosts": [{"private_dns": "h1"}], "password": "pw"}}, database="d")

    class _Slow(requests.Session):
        def prepare_request(self, req):
            time.sleep(0.3)
            return super().prepare_request(req)

        def send(self, prep, **k):
            r = requests.Response()
            r.status_code, r._content = 200, b'{"meta":[{"name":"x"}],"data":[[1]]}'
            return r
    b.http.s = _Slow()
    r = b.execute("SELECT 1 AS x", timeout_s=5, query_id="q1")
    assert r.status == "ok" and r.latency_ms < 100


# ------------------------------------------------------------------------------------------------ read timeout
@pytest.fixture()
def stall_server():
    """Loopback HTTP server that sends the status line and headers, a part of the body, then stalls."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    stop = threading.Event()

    def handle(c):
        c.recv(65536)
        c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\nContent-Type: application/json\r\n\r\n{\"a\"")
        stop.wait(5)
        c.close()

    def serve():
        while not stop.is_set():
            try:
                c, _ = srv.accept()
            except OSError:
                return
            threading.Thread(target=handle, args=(c,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    yield "http://127.0.0.1:%d" % srv.getsockname()[1]
    stop.set()
    srv.close()


def case_read_timeout_after_headers_is_a_timeout_on_both_engines(stall_server):
    o = OsHttp(stall_server, "us-west-2", signer=lambda m, u, b, h: dict(h))
    st, _, _, _, err = o.send("POST", "/_plugins/_ppl", {"query": "x"}, timeout_s=0.5)
    assert st is None and err.startswith("timeout: ")
    assert os_result(st, b"", err, 0, 1).status == "timeout"

    h = ChHttp({"ch": {"hosts": [{"private_dns": "h1"}], "password": "p"}})
    prep = requests.Request("POST", stall_server + "/", data=b"SELECT 1").prepare()
    st, _, hd, _, _, err = h.send_prepared(prep, timeout_s=0.5)
    assert st is None and err.startswith("timeout: ")
    assert ch_result(st, b"", hd, 0, 1, err).status == "timeout"

    class _Plain(requests.Session):          # the loopback server speaks plain HTTP
        def post(self, url, **k):
            return super().post(url.replace("https://h1:8443", stall_server), **k)
    h.s = _Plain()
    st, _, hd, _, _, err = h.post("SELECT 1", timeout_s=0.5)
    assert st is None and err.startswith("timeout: ")


def case_refused_connection_stays_a_connection_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    o = OsHttp("http://127.0.0.1:%d" % port, "us-west-2", signer=lambda m, u, b, h: dict(h))
    err = o.send("GET", "/", timeout_s=1.0)[4]
    assert err.startswith("connection: ")
    assert pool.transport_error(requests.ConnectionError("x")).startswith("connection: ")


# ---------------------------------------- the stream sender guard
FAKE = "stream_fakes:FakeSender"


def _env(**kw):
    e = {"stream_class": FAKE, "stream_stall_s": 3.0, "stream_bulk_deadline_s": 1.0, "stream_procs": 2,
         "stream_no_verify": True, "os_attr_layout": "typed"}
    e.update(kw)
    return e


def _until(pred, limit=15.0):
    end = time.time() + limit
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return False


def case_second_stall_fails_fast_naming_sender(tmp_path):
    st = Stream(_env(fake_hang={"1": "send_always"}), "os", batch_s=0.1)
    t0 = time.time()
    st.start("logs", 200.0, str(tmp_path))
    try:
        assert _until(lambda: st._fail is not None), "second stall not detected"
        assert time.time() - t0 < 15
        with pytest.raises(StreamStalled) as ei:
            st.check()
        msg = str(ei.value)
        assert "stream sender 1 stalled again" in msg and "traceback top:" in msg and "stream_fakes.py" in msg
    finally:
        ist = st.stop()
    assert ist["error"].startswith("stream sender 1 stalled again")
    assert [(e["child"], e["gen"], e["recovered"]) for e in ist["child_errors"]] == [(1, 0, False), (1, 1, False)]
    assert all(Path(e["traceback"]).exists() for e in ist["stalls"])
    assert ist["senders_down"][0][2] == 1 and ist["senders_down"][0][1] >= ist["senders_down"][0][0]


def case_stop_collects_every_error_and_kills_leftovers(tmp_path):
    env = _env(stream_procs=3, stream_stall_s=600.0, stream_stop_join_s=1.0,
               fake_hang={"0": "main_always", "2": "main_always"})
    st = Stream(env, "os", batch_s=0.1)
    st.start("logs", 300.0, str(tmp_path))
    time.sleep(2.0)
    ist = st.stop()
    errs = {e["child"]: e for e in ist["child_errors"]}
    assert sorted(errs) == [0, 2]                                   # both, not only the last
    for k in (0, 2):
        assert "did not end within" in errs[k]["error"] and errs[k]["exitcode"] is not None
        assert "sender %d:" % k in ist["error"]
        assert Path(errs[k]["traceback"]).exists() and "stream_fakes.py" in Path(errs[k]["traceback"]).read_text()
    assert all(not c["proc"].is_alive() for c in st._procs)
    assert sorted(d[2] for d in ist["senders_down"]) == [0, 2]
    assert ist["rows"] > 0                                          # sender 1's rows are kept


def case_bulk_failed_at_its_deadline_before_it_was_sent_is_not_sent(tmp_path):
    # 8 hung bulks hold every pool thread, so the next bulks wait in the queue past their deadline and are counted
    # failed. Only the 8 bulks that were sent may answer late; a bulk counted failed before it was sent is never sent.
    from stream_fakes import FakeSender
    st = FakeSender(_env(stream_bulk_deadline_s=0.5, stream_inflight=4, fake_hang={"0": "hang_8"}), "os",
                    batch_s=0.1)
    st.stats["log"] = []
    st._stop = threading.Event()
    th = threading.Thread(target=st._loop, args=(100.0,))
    th.start()
    time.sleep(3.0)
    st._stop.set()
    th.join(10)
    assert _until(lambda: st.stats["late_answers"] >= 8, 5)
    assert st.stats["late_answers"] == 8


def case_tb_top():
    text = ('Thread 0x01 (most recent call first):\n  File "/x/stream_fakes.py", line 40 in _send\n'
            '  File "/x/thread.py", line 1 in run\n\nCurrent thread 0x02 (most recent call first):\n'
            '  File "/x/stream.py", line 9 in _loop_inner\n')
    assert _tb_top(text) == 'File "/x/stream_fakes.py", line 40 in _send | File "/x/stream.py", line 9 in _loop_inner'
    assert _tb_top("") == "no traceback written"


# ---------------------------------------- senders end with their parent
TESTS = os.path.dirname(os.path.abspath(__file__))
PARENT = r'''
import json, sys, time
sys.path[:0] = [sys.argv[1], sys.argv[2]]
from obench.loaders.stream import Stream
st = Stream({"stream_class": "stream_fakes:FakeSender", "stream_procs": 2, "stream_stall_s": 60.0,
            "stream_no_verify": True, "os_attr_layout": "typed"}, "os", batch_s=0.1)
st.start("logs", 200.0, sys.argv[3])
print(json.dumps([c["proc"].pid for c in st._procs]), flush=True)
time.sleep(600)
'''


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open("/proc/%d/stat" % pid) as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"       # exited, not yet reaped
    except OSError:
        return True


def _until_stream(pred, limit):
    end = time.time() + limit
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.1)
    return pred()


def case_senders_exit_when_their_parent_is_sigkilled(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", PARENT, os.path.join(catalog.REPO_ROOT, "harness"), TESTS,
                          str(tmp_path)], stdout=subprocess.PIPE, text=True)
    pids = []
    try:
        pids = json.loads(p.stdout.readline())
        assert len(pids) == 2
        time.sleep(2.0)                                   # the senders post while their parent lives
        assert not any(_gone(x) for x in pids)
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=10)
        assert _until_stream(lambda: all(_gone(x) for x in pids), 5.0), "senders still running after their parent died"
    finally:
        if p.poll() is None:
            p.kill()
        for x in pids:
            if not _gone(x):
                os.kill(x, signal.SIGKILL)


# ------------------------------------------------------------------ deterministic XS/S-shaped files
def _maps(rng, n, pool, k):
    keys, vals, offs = [], [], [0]
    for _ in range(n):
        m = int(rng.integers(0, k + 1))
        ks = list(rng.choice(pool, size=m, replace=False)) if m else []
        keys += ks
        vals += ["v%d" % int(rng.integers(0, 50)) for _ in ks]
        offs.append(len(keys))
    return pa.MapArray.from_arrays(pa.array(offs, pa.int32()), pa.array(keys, pa.string()), pa.array(vals, pa.string()))


def case_keys_and_rows_offsets_rows_per_chunk():
    import numpy as np

    from obench.loaders import layoutcheck
    rng = np.random.default_rng(1)
    a, b = _maps(rng, 5, ["x", "y", "z"], 3), _maps(rng, 4, ["x", "y", "z"], 3)
    k1, r1 = layoutcheck.keys_and_rows(pa.chunked_array([a, b]))
    k2, r2 = layoutcheck.keys_and_rows(pa.concat_arrays([a, b]))
    assert k1.tolist() == k2.tolist() and r1.tolist() == r2.tolist()
    k3, r3 = layoutcheck.keys_and_rows(pa.chunked_array([], type=a.type))
    assert len(k3) == len(r3) == 0


# ------------------------------------------------------------------ ClickHouse inserts
class _H:
    hosts = ["h1", "h2", "h3"]

    def __init__(self, fail_at=None):
        self.posts, self.fail_at = [], fail_at

    def __call__(self, env):
        return self

    def size_pool(self, n):
        pass

    def post(self, sql, params=None, host=None, data=None, timeout_s=None):
        body = data.read() if hasattr(data, "read") else data
        self.posts.append({"sql": sql, "host": host, "body": body, "file_handle": hasattr(data, "read")})
        if self.fail_at is not None and len(self.posts) - 1 == self.fail_at:
            return 500, b"Code: 241. DB::Exception: (total) memory limit exceeded", {}, 0, 0, None
        n = pq.read_table(io.BytesIO(body)).num_rows
        return 200, b"", {"X-ClickHouse-Summary": json.dumps({"written_rows": str(n)})}, 0, 0, None


def _files(tmp, rows_each):
    fs = []
    for i, n in enumerate(rows_each):
        p = tmp / ("part-%06d.parquet" % i)
        pq.write_table(pa.table({"timestamp": pa.array(range(n), pa.int64()), "body": ["b"] * n}), str(p),
                       row_group_size=max(1, min(n, 100_000)), compression="zstd")
        fs.append(("logs", str(p), n))
    return fs


def _run_slices(monkeypatch, tmp, files, srv, conc=1):
    import obench.backends.chhttp as chhttp
    from obench.loaders import multi
    monkeypatch.setattr(chhttp, "ChHttp", srv)
    out = tmp / "o"
    out.mkdir(exist_ok=True)
    res = multi._ch_worker({"ch": {}}, files, conc, str(out), None, 0, "cs")
    recs = [json.loads(x) for x in (out / "inserts.jsonl").read_text().splitlines()]
    return res, recs


def case_an_m_file_is_sent_in_slices_of_at_most_slice_rows(monkeypatch, tmp_path):
    from obench.loaders import multi
    monkeypatch.setattr(multi, "SLICE_ROWS", 1000)
    files = _files(tmp_path, [2500, 1000])
    srv = _H()
    res, recs = _run_slices(monkeypatch, tmp_path, files, srv)
    sizes = [pq.read_table(io.BytesIO(p["body"])).num_rows for p in srv.posts]
    assert sizes == [1000, 1000, 500, 1000]
    assert not srv.posts[0]["file_handle"] and srv.posts[3]["file_handle"]     # the 1000-row file is sent whole
    got = pa.concat_tables([pq.read_table(io.BytesIO(p["body"])) for p in srv.posts[:3]])
    assert got.equals(pq.read_table(files[0][1]))                # every row once, in file order, same types
    sl = [r for r in recs if r.get("file") == "part-000000.parquet"]
    assert [(r["slice"], r["row_from"], r["rows"], r["status"]) for r in sl] == [
        (0, 0, 1000, 200), (1, 1000, 1000, 200), (2, 2000, 500, 200)]
    f0 = next(r for r in res if r["file"] == "part-000000.parquet")
    assert f0["status"] == 200 and f0["slices"] == 3 and f0["rows"] == f0["rows_sent"] == 2500 and "error" not in f0
    assert sum(r["rows"] for r in recs if r["status"] == 200 and not r.get("error")) == 3500


def case_a_failed_slice_is_unresolved_and_stops_the_client(monkeypatch, tmp_path):
    from obench.drivers import ingest
    from obench.loaders import multi
    monkeypatch.setattr(multi, "SLICE_ROWS", 1000)
    files = _files(tmp_path, [2500, 2500])
    srv = _H(fail_at=1)
    res, recs = _run_slices(monkeypatch, tmp_path, files, srv)
    assert len(srv.posts) == 2                                   # nothing after the failed slice
    assert [(r["slice"], r["status"], bool(r.get("error"))) for r in recs] == [(0, 200, False), (1, 500, True)]
    assert recs[1]["ambiguous"][0]["outcome"] == "unresolved"
    f0, f1 = res
    assert f0["error"].startswith("Code: 241") and f0["status"] == 500 and f0["ambiguous"][0]["slice"] == 1
    assert f0["rows_sent"] == 1000 and "aborted" in f1["error"]
    # the request records count only the acknowledged slice; the failed one is not counted
    assert sum(r["rows"] for r in recs if r.get("status") == 200 and not r.get("error")) == 1000
    text = ingest.load_failure_text([{"system": "cs", "files": 2, "per_file": res, "failed": 2}])
    assert "1 failed, 1 not sent after a failure" in text
    assert "logs part-000000.parquet slice 1 on h1: status 500: Code: 241" in text


# ------------------------------------------------------------------ load failure text, job note
def case_the_load_failure_names_the_failed_file_before_the_cut():
    from obench.drivers import ingest
    ok = [{"target": "spans", "file": "part-%06d.parquet" % i, "status": 200, "rows": 10, "host": "n1.x"}
          for i in range(40)]
    bad = {"target": "spans", "file": "part-000041.parquet", "status": 500, "host": "n2.example",
           "error": "Code: 241. DB::Exception: (total) memory limit exceeded"}
    ab = [{"target": "spans", "file": "part-%06d.parquet" % i, "error": "load aborted: an insert of this client could "
           "not be resolved exactly"} for i in range(42, 100)]
    w = {"system": "cs", "files": 100, "per_file": ok + [bad] + ab, "failed": 59}
    old = json.dumps([w])[:800]
    assert "part-000041" not in old                              # what the cut used to hide
    text = ingest.load_failure_text([w, "cli-b"])
    assert text.startswith("cs loader, 100 files: 1 failed, 58 not sent after a failure; spans part-000041.parquet on "
                           "n2: status 500: Code: 241. DB::Exception: (total) memory limit exceeded")
    assert "client cli-b: loader exited with an error" in text and len(text) <= 4000 + len(text.split(" | records")[0])


def case_a_waiting_note_ends_with_its_phase():
    from obench.campaign.engine import Engine
    js = {"phase": "ready", "history": [], "note": "waiting for the operator signal x-go (or x-go@<tag>)"}
    fake = type("F", (), {"state": {"jobs": {"x": js}}, "log": lambda self, m: None})()
    Engine.set_phase(fake, "x", "ready")
    assert js["note"].startswith("waiting for")                 # no phase change: still waiting
    Engine.set_phase(fake, "x", "running")
    assert js["note"] == "" and js["phase"] == "running"
    js["note"] = "post-plan p stops after its running unit; then q"
    Engine.set_phase(fake, "x", "halted", "conductor ended")
    assert js["note"].startswith("post-plan")                   # other notes are kept


# ---------------------------------------- failed load requests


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


def case_load_failures_come_from_the_client_records_only(tmp_path):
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


def case_both_views_list_the_failed_load_requests(tmp_path):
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


# ---------------------------------------- pre-built body streams
def _object(frames):
    codec = pa.Codec("zstd")
    data, bodies, off = b"", [], 0
    for raw in frames:
        c = codec.compress(raw, asbytes=True)
        bodies.append([off, len(c), len(raw), 1])
        data += c
        off += len(c)
    return data, {"path": "logs/part-000001.bulk.zst", "bodies": bodies}


class _Body:
    def __init__(self, data, cut, boom):
        self.data, self.cut, self.boom, self.pos = data, cut, boom, 0

    def read(self, n):
        if self.boom and self.pos >= self.cut:
            raise ConnectionResetError("reset by peer")
        end = min(self.pos + n, self.cut)
        out = self.data[self.pos:end]
        self.pos = end
        return out

    def close(self):
        pass


class _S3:
    """get_object whose first `fails` streams end at `cut` bytes past their start (or raise there)."""
    def __init__(self, data, cut, fails, boom=False):
        self.data, self.cut, self.fails, self.boom, self.calls = data, cut, fails, boom, []

    def get_object(self, Bucket, Key, Range=None):
        start = int(Range[6:-1]) if Range else 0
        self.calls.append(start)
        chunk = self.data[start:]
        cut = self.cut if len(self.calls) <= self.fails else len(chunk)
        return {"Body": _Body(chunk, cut, self.boom and len(self.calls) <= self.fails)}


def case_stream_cut_mid_frame_is_reopened_at_the_byte_reached(boom):
    frames = [(b"x" * 5000 + bytes([i])) * 20 for i in range(5)]
    data, entry = _object(frames)
    s3 = _S3(data, cut=len(data) // 3, fails=2, boom=boom)
    out = list(prebuilt.iter_bodies({"region": "r"}, entry, "b", "p", client=s3, sleep=lambda s: None))
    assert [r for r, _ in out] == frames                     # every frame once, whole, in order
    assert len(s3.calls) == 3 and s3.calls[0] == 0 and s3.calls[1] > 0 and s3.calls[2] > s3.calls[1]


def case_gives_up_after_the_reopen_limit():
    data, entry = _object([b"y" * 100000])
    s3 = _S3(data, cut=0, fails=99)                           # the stream never comes back
    with pytest.raises(IOError, match="after 6 reopens"):
        list(prebuilt.iter_bodies({"region": "r"}, entry, "b", "p", client=s3, sleep=lambda s: None))


# ---------------------------------------- pre-built bodies
def _parquet(tmp_path, n=50):
    b = mapped_logs_batch()
    t = pa.Table.from_batches([b] * (n // 2))
    p = tmp_path / "data" / "logs" / "part-000000.parquet"
    p.parent.mkdir(parents=True)
    pq.write_table(t, p)
    return p, t


def case_build_matches_parquet_docs_and_splits_bodies(tmp_path):
    p, t = _parquet(tmp_path, 50)
    out = tmp_path / "pb" / "logs" / "part-000000.bulk.zst"
    e = prebuilt.build_one(("logs", str(p), str(out), 2000, "typed"))       # tiny bodies: several frames
    assert e["docs"] == 50 and len(e["bodies"]) > 3
    assert sum(b[3] for b in e["bodies"]) == 50
    data = out.read_bytes()
    codec = pa.Codec("zstd")
    raw = b"".join(codec.decompress(data[o:o + c], decompressed_size=r, asbytes=True) for o, c, r, _ in e["bodies"])
    lines = raw.rstrip(b"\n").split(b"\n")
    assert lines[0::2] == [b'{"index":{}}'] * 50
    want = [json.loads(json.dumps(d, separators=(",", ":"), ensure_ascii=False))
            for b in t.to_batches() for d in docs(b, "logs", layout="typed")]
    assert [json.loads(x) for x in lines[1::2]] == want
    assert all(r <= 2000 or n == 1 for _, _, r, n in e["bodies"])
    import hashlib
    assert hashlib.sha256(raw).hexdigest() == e["raw_sha256"]


MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")


def logs_batch():
    n = 2
    t = pa.array([1767830399123456789, 1767830400000000000], TS)
    cols = {"row_id": pa.array([1, 2], pa.uint64()), "timestamp": t, "observed_timestamp": t,
            "trace_id": pa.array(["t1", ""]), "span_id": pa.array(["s1", ""]),
            "trace_flags": pa.array([1, 0], pa.uint8()), "severity_text": pa.array(["ERROR", "INFO"]),
            "severity_number": pa.array([17, 9], pa.uint8()), "service_name": pa.array(["cart", "ad"]),
            "service_version": pa.array(["1", "2"]), "host_name": pa.array(["h1", "h2"]),
            "k8s_namespace_name": pa.array(["ns", "ns"]), "k8s_pod_name": pa.array(["p1", "p2"]),
            "session_id": pa.array(["", ""]), "user_id": pa.array(["", ""]), "body": pa.array(["boom", "ok"]),
            "scope_name": pa.array(["s", "s"]), "scope_version": pa.array(["", ""]),
            "resource_attributes": pa.array([[("a", "1")], []], MAPT),
            "log_attributes": pa.array([[], [("k", "v")]], MAPT)}
    assert n == 2
    return pa.RecordBatch.from_pydict(cols)


def mapped_logs_batch():
    """logs_batch with attribute keys the OS-OPT logs mapping has fields for (D-142)."""
    b = logs_batch()
    i, j = b.schema.names.index("resource_attributes"), b.schema.names.index("log_attributes")
    cols = list(b.columns)
    cols[i] = pa.array([[("service.name", "cart")], [("service.name", "ad")]], MAPT)
    cols[j] = pa.array([[], [("event.name", "v")]], MAPT)
    return pa.RecordBatch.from_arrays(cols, names=b.schema.names)


# ---------------------------------------- NDJSON worker, merge gates, live DDL and unmapped keys


def _logs(log_attrs, res_attrs=None, n=None):
    n = n or len(log_attrs)
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("ERROR"), "severity_number": pa.array([17] * n, pa.uint8()), "service_name": s("cart"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "session_id": s(""), "user_id": s(""), "body": s("boom"), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array(res_attrs or [[("service.name", "cart")]] * n, MAPT),
        "log_attributes": pa.array(log_attrs, MAPT)})


# ------------------------------------------------------------------------------------------- D-143 marker streams
def _stream(system="ch"):
    from obench.loaders.stream import Stream
    s = Stream.__new__(Stream)
    s.env, s.system, s._next_id, s.tag = {}, system, 0, "0123456789abcdef"
    return s


def case_stream_verify_compares_written_with_counted(monkeypatch):
    s = _stream()
    seen = iter([5, 9, 10])
    monkeypatch.setattr(s, "visible_rows", lambda: next(seen))
    monkeypatch.setattr("time.sleep", lambda *_: None)
    r = s.verify(10, max_s=60)
    assert r["visible_rows"] == 10 and r["visible_match"] and r["trace_tag"] == s.tag
    seen2 = iter([3] * 1000)
    monkeypatch.setattr(s, "visible_rows", lambda: next(seen2))
    assert s.verify(10, max_s=0)["visible_match"] is False


def case_a_stream_whose_rows_are_not_all_counted_fails():
    from obench.drivers.load import _stream_failure
    assert "counted on the server" in _stream_failure({"visible_match": False, "written_rows": 10,
                                                       "visible_rows": 9}, 100)


def case_fake_stream_marker_is_a_trace_id_the_fake_backend_finds():
    from obench.backends.fake import FakeStream
    fs = FakeStream.__new__(FakeStream)
    fs.system = "cs"
    fs.env = {"kind": "fake", "clock": "virtual"}
    import obench.backends.fake as fk
    from obench import clock as clockmod
    fs.clock = clockmod.make(fs.env)
    tid = fs.marker("logs", "frs1cs00001")
    assert re.fullmatch(r"[0-9a-f]{32}", tid)
    assert tid in fk._state(fs.env)["markers"]["cs"]


# ---------------------------------------------------------------------------------------- D-143 TC-ING-02 bodies


def case_ndjson_scratch_database_is_per_schema_and_never_the_load_database():
    assert ch_ndjson.scratch_db("obench_r1") == "obench_r1_ndjson"
    assert ch_ndjson.scratch_db("obench_r1_cs") == "obench_r1_cs_ndjson"
    with pytest.raises(ValueError):
        ch_ndjson.drop_scratch({}, "obench_r1")


def case_ndjson_worker_stops_on_a_failed_insert(monkeypatch, tmp_path):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[]] * 30, n=30)]), f)
    posts = []

    class _H:
        hosts = ["h1", "h2"]

        def __init__(self, env):
            pass

        def size_pool(self, n):
            pass

        def post(self, sql, params=None, host=None, data=None, timeout_s=None):
            posts.append((sql, host))
            return (500, b"boom", None, None, None, None) if len(posts) == 2 else (200, b"", None, None, None, None)

    import obench.backends.chhttp as chhttp
    monkeypatch.setattr(chhttp, "ChHttp", _H)
    st = ch_ndjson.ndjson_file({"env": {"ch": {}}, "target": "logs", "file": str(f), "database": "db_ndjson",
                                "system": "cs", "k": 0, "bulk_bytes": 2000, "out": str(tmp_path / "o"),
                                "layout": "typed"})
    assert len(posts) == 2 and "boom" in st["error"] and st["bodies"] == 1
    assert posts[0][0].startswith("INSERT INTO db_ndjson.otel_logs") and "JSONEachRow" in posts[0][0]
    assert posts[0][1] != posts[1][1]


# ------------------------------------------------------------------------------- D-145 sort key, D-146 merge gate


class _Stats:
    def __init__(self, failed, code=200):
        self.failed, self.code = failed, code

    def json(self, method, path, body=None, **k):
        idx = path.split("/")[1]
        pri = {"merges": {"total": 12, "total_time_in_millis": 21000,
                          "unreferenced_file_cleanups_performed": self.failed.get(idx, 0)},
               "segments": {"count": 20}, "docs": {"count": 10}}
        return self.code, {"_shards": {"total": 6, "successful": 6, "failed": 0}, "indices": {idx: {"primaries": pri}}}


def case_merge_gate_reports_any_failed_merge_and_fails_on_unreadable_stats():
    from obench.loaders.os_bulk import merge_check
    ok = merge_check({}, ["l", "s"], http=_Stats({}))
    assert ok["status"] == "pass" and ok["indices"]["l"]["failed_merge_cleanups"] == 0
    bad = merge_check({}, ["l", "s"], http=_Stats({"l": 4228}))          # D-179: a warning, never blocking
    assert bad["status"] == "warn" and "l: 4228 of 12 merges failed" in bad["detail"] and "s:" not in bad["detail"]
    assert merge_check({}, ["l"], http=_Stats({}, code=403))["status"] == "fail"
    from obench.drivers.ingest import merge_record

    def boom(env, ix):
        raise RuntimeError("down")
    assert merge_record({}, ["l"], check=boom)["status"] == "fail"


def case_merge_gate_on_load_units_reports_and_never_halts_the_round(tmp_path):
    """D-179 (was D-146's blocking rule): G-21 is evaluated on load units only, is not blocking, and does not halt."""
    from types import SimpleNamespace
    from obench import conductor, gates
    from obench.rundir import write_json
    write_json(str(tmp_path / "merge-check.json"), {"gate": "G-21", "status": "warn", "detail": "x: 1 of 2"})
    gl = gates.evaluate(str(tmp_path), {"type": "ingest"})
    r = {x["gate"]: x for x in gl}["G-21"]
    assert r["status"] == "warn" and not r["blocking"] and r["title"] == "Segment merges (OS-OPT)"
    assert "G-21" not in gates.blocking_failures(gl)
    assert "G-21" not in {x["gate"] for x in gates.evaluate(str(tmp_path), {"type": "serial"})}
    c = conductor.Conductor.__new__(conductor.Conductor)
    c.plan = SimpleNamespace(halt_failed_units=99)
    step = SimpleNamespace(test=SimpleNamespace(type="ingest", id="TC-ING-01"))
    assert c._halt_reason(step, [{"status": "done", "gates_failed": []}], {"failed_units": 0}) is None


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_bulk_items_are_resent_only_when_transient_and_reported(tmp_path):
    _cases(tmp_path,
           case_transient_shard_failures_are_resent_until_indexed,
           case_mapping_and_parse_errors_are_never_resent,
           case_items_still_failing_after_five_rounds_stay_errors,
           case_the_merged_report_lists_bulk_item_failures)


def test_failed_and_timed_out_requests_are_counted_as_the_client_saw_them(tmp_path, stall_server):
    cases = [case_a_504_bulk_stops_the_load_and_counts_as_an_error_in_the_sweep_summary,
             case_read_timeout_after_headers_is_a_timeout_on_both_engines, case_refused_connection_stays_a_connection_error]
    for typ in ("hold", "peak"):
        for bad, status in (("timeout", "pass"), ("error", "fail")):
            cases.append(functools.partial(case_hold_and_peak_g07_still_count_errors_only, typ=typ, bad=bad,
                                           status=status))
    _cases(tmp_path,
           *cases,
           stall_server=stall_server)


def test_clickhouse_stream_and_serial_requests_and_sigv4(tmp_path):
    _cases(tmp_path,
           functools.partial(case_ch_stream_inserts_with_the_settings_of_its_test, load_settings=False),
           functools.partial(case_ch_stream_inserts_with_the_settings_of_its_test, load_settings=True),
           case_ch_serial_request_is_built_before_the_clock,
           case_sigv4_signs_the_query_the_wire_carries)


def test_stream_senders_fail_fast_on_a_second_stall_and_never_outlive_their_parent(tmp_path):
    _cases(tmp_path,
           case_second_stall_fails_fast_naming_sender,
           case_tb_top,
           case_stop_collects_every_error_and_kills_leftovers,
           case_senders_exit_when_their_parent_is_sigkilled)


def test_a_bulk_counted_failed_before_it_was_sent_is_never_sent(tmp_path):
    _cases(tmp_path,
           case_bulk_failed_at_its_deadline_before_it_was_sent_is_not_sent)


def test_tier_m_files_are_sent_in_slices_and_a_failed_slice_stops_the_client(tmp_path):
    _cases(tmp_path,
           case_keys_and_rows_offsets_rows_per_chunk,
           case_an_m_file_is_sent_in_slices_of_at_most_slice_rows,
           case_a_failed_slice_is_unresolved_and_stops_the_client,
           case_the_load_failure_names_the_failed_file_before_the_cut,
           case_a_waiting_note_ends_with_its_phase)


def test_failed_load_requests_come_from_the_client_records_and_reach_both_views(tmp_path):
    _cases(tmp_path,
           case_both_views_list_the_failed_load_requests,
           case_load_failures_come_from_the_client_records_only)


def test_pre_built_bodies_hold_the_parquet_documents_and_a_cut_stream_is_reopened(tmp_path):
    _cases(tmp_path,
           case_build_matches_parquet_docs_and_splits_bodies,
           functools.partial(case_stream_cut_mid_frame_is_reopened_at_the_byte_reached, boom=False),
           functools.partial(case_stream_cut_mid_frame_is_reopened_at_the_byte_reached, boom=True),
           case_gives_up_after_the_reopen_limit)


def test_ndjson_worker_merge_gates_and_stream_row_counts(tmp_path):
    _cases(tmp_path,
           case_ndjson_worker_stops_on_a_failed_insert,
           case_ndjson_scratch_database_is_per_schema_and_never_the_load_database,
           case_merge_gate_reports_any_failed_merge_and_fails_on_unreadable_stats,
           case_merge_gate_on_load_units_reports_and_never_halts_the_round,
           case_stream_verify_compares_written_with_counted,
           case_a_stream_whose_rows_are_not_all_counted_fails,
           case_fake_stream_marker_is_a_trace_id_the_fake_backend_finds)


# ------------------------------------------------------------------------------------------------ D-439
def _g07_serial(ad, statuses, typ):
    rq = Requests()
    for i, st in enumerate(statuses):
        rq.add(_res(st), qid="Q30", query_id="Q30-%d" % i, purpose="hot", step="7d", t_sched_ns=1_000_000)
    rq.write(os.path.join(ad, "requests.parquet"))
    write_json(os.path.join(ad, "result.json"), {})
    return {x["gate"]: x for x in gates.evaluate(ad, {"type": typ, "params": {"timeout_s": 60}})}["G-07"]


def test_d439_engine_side_timeouts_of_a_time_range_unit_are_a_result(tmp_path):
    a = tmp_path / "w"
    a.mkdir()
    g = _g07_serial(str(a), ["ok"] * 20 + ["timeout"] * 10, "window")
    assert g["status"] == "warn" and "time-range section" in g["detail"] and g["values"]["engine_side"] == 10
    b = tmp_path / "e"
    b.mkdir()
    g = _g07_serial(str(b), ["ok"] * 20 + ["error"], "window")           # a client error, no HTTP status
    assert g["status"] == "fail"
    c = tmp_path / "s"
    c.mkdir()
    g = _g07_serial(str(c), ["ok"] * 20 + ["timeout"] * 10, "serial")    # D-184 as before
    assert g["status"] == "warn" and "left out of scoring, D-184" in g["detail"]
    from obench import serialfail
    assert "window" not in serialfail.SERFAIL_TYPES                    # the query stays in the latency scores


def test_d451_engine_side_failures_of_the_aa_unit_are_a_result_and_listed(tmp_path):
    import json as _json
    from obench.report import campaign_tests, concise
    a = tmp_path / "aa"
    a.mkdir()
    g = _g07_serial(str(a), ["ok"] * 30 + ["rejected"] * 4 + ["timeout"] * 2, "aa")
    assert g["status"] == "warn" and "A/A section" in g["detail"] and g["values"]["engine_side"] == 6
    b = tmp_path / "aa-err"
    b.mkdir()
    assert _g07_serial(str(b), ["ok"] * 30 + ["error"], "aa")["status"] == "fail"      # a client error still fails
    (a / "gates.json").write_text(_json.dumps([g]))
    us = [{"round": 1, "system": "os", "dir": str(a), "result": {"status": "ok", "drift_p90": 0.04},
           "status": "done", "current": 1, "run": "r"}]
    data = {}
    page = campaign_tests.sec_generic("TC-AA-01", us, [1], data)
    fl = data["TC-AA-01"]["failed"]
    assert len(fl) == 1 and fl[0].startswith("round 1 ") and "Q30: 6 of 36 timed executions failed" in fl[0]
    assert "rejected 4" in fl[0] and "timeout 2" in fl[0] and "Failed timed executions (D-451)" in page
    doc = {"tests": {"per_test": {"TC-AA-01": data["TC-AA-01"]}}}
    assert "Q30: 6 of 36" in concise.aa_errors_html(doc) and concise.aa_errors_html({}) == ""

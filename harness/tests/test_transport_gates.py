# SPDX-License-Identifier: Apache-2.0
"""Transport and recording outcomes on both engines: SigV4 query encoding, ambiguous bulks resolved as applied (D-69),
timeouts in open-loop G-07, the stream's ClickHouse insert settings, the ClickHouse timed window, read timeouts after
the headers, and the G-15 transport sentinel."""
import json
import os
import re
import socket
import threading
import time
from urllib.parse import quote, unquote, urlsplit

import pytest
import requests

from obench import gates
from obench.backends import pool
from obench.backends.base import Result
from obench.backends.chhttp import ChBackend, ChHttp, ch_result
from obench.backends.ppl import OsHttp, os_result
from obench.loaders import multi, os_bulk
from obench.rundir import Requests, write_json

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


def test_sigv4_signs_the_query_the_wire_carries():
    o = OsHttp("https://vpc-x.us-west-2.es.amazonaws.com", "us-west-2", credentials=_creds())
    prep = o.prepare("GET", CAT)
    q = urlsplit(prep.url).query
    assert q == "format=json&h=shard%2Cprirep%2Cstate%2Cdocs%2Cunassigned.reason"
    assert _signed_canonical(prep.url) == _service_canonical(q)
    assert "Authorization" in prep.headers


@pytest.mark.parametrize("path", ["/_bulk?filter_path=errors%2Citems.%2A.status%2Citems.%2A.error.type",
                                  "/ix/_bulk?filter_path=took%2Cerrors%2Citems.%2A.error.type",
                                  "/_plugins/_ppl", "/_nodes/stats/os,thread_pool,indices"])
def test_encoded_and_query_free_paths_are_sent_unchanged(path):
    o = OsHttp("https://x", "us-west-2", signer=lambda m, u, b, h: dict(h))
    assert o.prepare("GET", path).url == "https://x" + path


# ------------------------------------------------------------------------------------------------ ambiguous bulk
class _Os504:
    """Index that applies every bulk and answers 504; with `drop_first`, the first bulk applies all but its first
    document."""
    def __init__(self, drop_first=False):
        self.ids, self.drop_first, self.bulks = [], drop_first, 0

    def json(self, method, path, body=None, **k):
        if path.endswith("/_refresh"):
            return 200, {}
        if path == "/_plugins/_ppl":
            lo, hi = map(int, re.findall(r"row_id >= (\d+) and row_id <= (\d+)", body["query"])[0])
            return 200, {"schema": [{"name": "row_id"}], "datarows": [[x] for x in self.ids if lo <= x <= hi]}
        if "_bulk" in path:
            lines = body.rstrip(b"\n").split(b"\n")
            ids = [json.loads(lines[i])["row_id"] for i in range(1, len(lines), 2)]
            self.bulks += 1
            if self.drop_first and self.bulks == 1:
                self.ids += ids[1:]
                return 504, {"_text": "Gateway Timeout"}
            self.ids += ids
            return (200, {"errors": False, "items": []}) if self.drop_first else (504, {"_text": "Gateway Timeout"})
        raise AssertionError(path)


def _pairs(lo, hi):
    return [x for i in range(lo, hi + 1)
            for x in (b'{"index":{}}\n', json.dumps({"row_id": i, "body": "x"}).encode() + b"\n")]


def _load_504(monkeypatch, cdir, index="ix", srv=None):
    srv = srv or _Os504()
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk, "RESOLVE", {"settle_s": 0.0, "poll_s": 0.0, "max_s": 5.0})
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, 9)), 10), (b"".join(_pairs(10, 19)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", index, "https://x", "us-west-2",
           {"progress": str(cdir), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b", "prefix": "p"}})
    return srv, os_bulk._bulk_file(job)


def test_applied_504_bulks_are_rows_not_errors_in_the_sweep_summary(monkeypatch, tmp_path):
    srv, st = _load_504(monkeypatch, tmp_path / "client-local")
    assert sorted(srv.ids) == list(range(20)) and [a["outcome"] for a in st["ambiguous"]] == ["applied"] * 2
    recs = multi._records(str(tmp_path), "os")
    assert [(r["code"], r["docs"], r["ambiguous_code"]) for r in recs] == [(200, 10, 504), (200, 10, 504)]
    s = multi.summarize(str(tmp_path), "os", 0.0, time.time() + 60)
    assert s["errors"] == 0 and s["requests"] == 2
    assert s["per_target"]["ix"]["rows_per_s"] * s["window_s"] == pytest.approx(20)


def test_partly_applied_504_bulk_counts_each_document_once_across_the_resend(monkeypatch, tmp_path):
    srv, st = _load_504(monkeypatch, tmp_path / "client-local", srv=_Os504(drop_first=True))
    assert sorted(srv.ids) == list(range(20)) and [a["outcome"] for a in st["ambiguous"]] == ["partly applied"]
    recs = multi._records(str(tmp_path), "os")
    assert sorted((r["code"], r["docs"]) for r in recs) == [(200, 1), (200, 9), (200, 10)]
    s = multi.summarize(str(tmp_path), "os", 0.0, time.time() + 60)
    assert s["errors"] == 0 and s["per_target"]["ix"]["rows_per_s"] * s["window_s"] == pytest.approx(20)


def test_applied_504_bulks_are_rows_not_errors_in_the_ingest_summary(monkeypatch, tmp_path):
    from obench import tuning
    from obench.backends import ppl
    from obench.drivers import ingest
    out = tmp_path / "load"
    out.mkdir()
    monkeypatch.setattr(os_bulk.OsLoader, "ensure_index", lambda self, env, t: {})
    monkeypatch.setattr(multi, "load_path", lambda env, ds, system, ls: {"path": "prebuilt", "conc": 1,
                                                                         "bulk_mb": 10, "prebuilt": {}})
    monkeypatch.setattr(ingest, "files_for", lambda ds, sig: ["f.parquet"])
    monkeypatch.setattr(multi, "rows_by_file", lambda ds: {})
    monkeypatch.setattr(tuning, "os_after_load", lambda env, idx: None)
    monkeypatch.setattr(ingest, "queryable", lambda env, system, ds, acks: {})

    class _Refresh:
        def json(self, *a, **k):
            return 200, {}
    monkeypatch.setattr(ppl, "os_http", lambda env: _Refresh())

    def run(env, system, files, conc, out_dir, **k):
        _, st = _load_504(monkeypatch, os.path.join(out_dir, "client-local"), index="obench-logs-r1")
        return {"rc": {"local": 0}, "workers": [{"per_file": [st]}], "clients": ["local"]}
    monkeypatch.setattr(multi, "run", run)
    per = ingest._load_concurrent({}, "os", {"tier": "M", "manifest": {}}, ["logs"], str(out), {})
    assert per["logs"]["rows"] == 20 and per["logs"]["errors"] == 0 and per["logs"]["ambiguous_requests"] == 2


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


@pytest.mark.parametrize("bad,n,status", [("timeout", 50, "fail"), ("error", 50, "fail"), ("timeout", 0, "pass"),
                                          ("rejected", 50, "warn")])
def test_open_loop_g07_counts_timeouts_as_errors(tmp_path, bad, n, status):
    r = _g07(str(tmp_path), bad, n)
    assert r["status"] == status
    if status == "fail":
        assert "s1" in r["detail"]


@pytest.mark.parametrize("typ", ["hold", "peak"])
@pytest.mark.parametrize("bad,status", [("timeout", "pass"), ("error", "fail")])
def test_hold_and_peak_g07_still_count_errors_only(tmp_path, typ, bad, status):
    # a hold with no sustained level is judged by its lowest level; its timeouts stay a result until a decision
    assert _g07(str(tmp_path), bad, 50, typ=typ, best=None)["status"] == status


# ------------------------------------------------------------------------------------------------ stream settings
@pytest.mark.parametrize("load_settings", [False, True])
def test_ch_stream_inserts_with_the_settings_of_its_test(load_settings):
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
    d = {k: "" for k in ("timestamp", "observed_timestamp", "trace_id", "span_id", "severity_text", "service_name",
                         "service_version", "host_name", "k8s_namespace_name", "k8s_pod_name", "session_id",
                         "user_id", "cluster_region", "logtype", "http_status", "body", "scope_name", "scope_version")}
    d.update(row_id=1, trace_flags=0, severity_number=9, resource_attributes={}, log_attributes={})
    assert s._send([d]) == (True, False)
    # TC-CON-05 and its hold: the TC-ING-01 request forms; TC-MIX-01 and TC-FRS-01: `async_insert=0` only
    assert sent[0] == ({"async_insert": 0, "distributed_foreground_insert": 1} if load_settings else
                       {"async_insert": 0})


# ------------------------------------------------------------------------------------------------ timed window
def test_ch_serial_request_is_built_before_the_clock():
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


def test_read_timeout_after_headers_is_a_timeout_on_both_engines(stall_server):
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


def test_refused_connection_stays_a_connection_error():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    o = OsHttp("http://127.0.0.1:%d" % port, "us-west-2", signer=lambda m, u, b, h: dict(h))
    err = o.send("GET", "/", timeout_s=1.0)[4]
    assert err.startswith("connection: ")
    assert pool.transport_error(requests.ConnectionError("x")).startswith("connection: ")


# ------------------------------------------------------------------------------------------------ G-15 sentinel
def test_template_retest_does_not_load_after_a_transport_error(monkeypatch, tmp_path):
    from obench.loaders import dataset
    from obench.qualify import template_retest

    class _Http:
        endpoint = "https://x"

        def json(self, method, path, body=None, **k):
            if method == "PUT" and not path.startswith("/_index_template"):
                return 0, {"error": "connection: reset"}
            return 200, {}
    monkeypatch.setattr(template_retest, "os_http", lambda env: _Http())
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, d: {"manifest": {"checksums": {}}})
    monkeypatch.setattr(dataset, "files_for", lambda d, man, sig: pytest.fail("loaded after a failed create"))
    out = template_retest.retest({"os": {"count": 3}, "region": "us-west-2"}, str(tmp_path), "ds/R")
    assert out["templates_ok"] is False
    assert all("load" not in r and r["create"]["status"] == 0 for r in out["indices"].values())

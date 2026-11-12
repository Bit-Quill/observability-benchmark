# SPDX-License-Identifier: Apache-2.0
"""Connection pool sizing and per-request connection telemetry, TC-CAL-01 fresh connections, TC-ING-01 time to
queryable and time to settled, and the report notes that go with them."""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pyarrow.parquet as pq
import pytest
import requests

from obench import connstats
from obench.backends import pool
from obench.backends.base import Result
from obench.backends.ppl import OsHttp, PplBackend
from obench.clock import RealClock
from obench.drivers import common, ingest
from obench.rundir import REQ_SCHEMA, Requests


# ------------------------------------------------------------------------------------------- a loopback server
class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"          # keep-alive
    delay_s = 0.0

    def _ok(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.delay_s:
            time.sleep(self.delay_s)
        body = b'{"schema":[{"name":"n"}],"datarows":[[1]]}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _ok

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    class H(_H):
        delay_s = 0.0
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    yield srv, H
    srv.shutdown()
    srv.server_close()


def _os_http(srv):
    return OsHttp("http://127.0.0.1:%d" % srv.server_address[1], "us-west-2", signer=lambda m, u, b, h: h)


# ------------------------------------------------------------------------------------------- R1.1 pool sizing
def test_pool_ensure_grows_to_the_in_flight_cap_and_never_shrinks():
    s = pool.session()
    a = s.adapters["https://"]
    assert isinstance(a, pool.PoolAdapter) and a._pool_maxsize == pool.DEFAULT_POOL
    assert pool.ensure(s, 256, 3) == (256, 3)
    a2 = s.adapters["https://"]
    assert a2 is s.adapters["http://"] and a2._pool_maxsize == 256 and a2._pool_connections == 3
    assert pool.ensure(s, 64, 1) == (256, 3) and s.adapters["https://"] is a2      # no shrink, no re-mount
    assert pool.ensure(SimpleNamespace(), 64) is None                                # a test double is left alone
    # a session given from outside is a plain requests.Session: sized the same way
    plain = requests.Session()
    assert pool.ensure(plain, 32, 1) == (32, 1) and isinstance(plain.adapters["https://"], pool.PoolAdapter)


def test_backends_size_their_pools_per_host():
    from obench.backends.chhttp import ChBackend, ChHttp
    env = {"region": "us-west-2", "ch": {"hosts": [{"private_dns": "h%d" % k} for k in range(3)], "password": "x"}}
    be = ChBackend(env, http=ChHttp(env), database="d")
    assert be.http.s.obench_pool == (pool.DEFAULT_POOL, 3)
    assert be.size_pool(128) == (128, 3)
    ob = PplBackend({}, http=OsHttp("https://x", "us-west-2", signer=lambda m, u, b, h: h))
    assert ob.size_pool(200) == (200, 1)


def test_threaded_open_loop_sizes_the_backend_pool(monkeypatch):
    monkeypatch.setattr(common, "_record", lambda *a, **k: None)
    sized = []

    def prep(ctx, be, it, timeout_s):
        def fire():
            t = time.monotonic_ns()
            return SimpleNamespace(t_start_ns=t, t_end_ns=t + 1000)
        return fire
    monkeypatch.setattr(common, "_prepare", prep)
    be = SimpleNamespace(size_pool=lambda n: sized.append(n))
    ctx = SimpleNamespace(clock=RealClock(), live=None)
    items = [common.Item(t=k * 0.005, qid="S1", lit=None, purpose="sweep", i=k) for k in range(5)]
    common._threaded(ctx, be, items, 5.0, 96, 0.1, [], None)
    assert sized == [96]


def test_a_sized_pool_opens_no_connection_beyond_the_warm_up(server):
    """20 requests in flight at once, twice. With the default pool (10 per host) the second wave reuses only 10
    connections and opens 10 new ones; with the pool sized to 20 the second wave opens none."""
    srv, H = server
    H.delay_s = 0.15

    def waves(h):
        out = []
        for _ in range(2):
            res = [None] * 20

            def one(k):
                st, c, t0, t1, err = h.send("GET", "/", timeout_s=10)
                res[k] = pool.last()
            ths = [threading.Thread(target=one, args=(k,)) for k in range(20)]
            for t in ths:
                t.start()
            for t in ths:
                t.join()
            out.append(sum(1 for x in res if x[0]))
        return out

    h = _os_http(srv)
    assert waves(h) == [20, 10]
    h = _os_http(srv)
    h.size_pool(20)
    assert waves(h) == [20, 0]


# ------------------------------------------------------------------------------------------- R1.2 telemetry
def test_requests_record_whether_they_opened_a_connection(server, tmp_path):
    srv, _ = server
    be = PplBackend({}, http=_os_http(srv))
    first = be.execute("source=x", timeout_s=5, query_id="q1")
    second = be.execute("source=x", timeout_s=5, query_id="q2")
    assert first.ok and first.new_conn is True and first.connect_ms is not None and first.connect_ms >= 0
    assert second.ok and second.new_conn is False and second.connect_ms is None
    fire = be.prepare("source=x", timeout_s=5, query_id="q3")
    third = fire()
    assert third.new_conn is False
    # the latency clock still covers the whole request, connect included
    assert first.latency_ms >= first.connect_ms
    fresh = be.fresh_noop()
    assert fresh.ok and fresh.new_conn is True
    rq = Requests("cli-a")
    for k, r in enumerate((first, second)):
        rq.add(r, qid="S1", query_id="S1:sweep:%d" % k, purpose="sweep", i=k, step="s1", t_sched_ns=r.t_start_ns)
    p = rq.write(str(tmp_path / "requests.parquet"))
    rows = pq.read_table(p).to_pylist()
    assert [r["new_conn"] for r in rows] == [True, False]
    assert rows[0]["connect_ms"] == first.connect_ms and rows[1]["connect_ms"] is None
    assert "new_conn" in REQ_SCHEMA.names and "connect_ms" in REQ_SCHEMA.names


def test_records_from_another_process_without_telemetry_still_merge(tmp_path):
    rq = Requests()
    rq.extend([{"query_id": "a", "qid": "S1", "purpose": "sweep", "iter": 0, "t_start_ns": 1, "t_end_ns": 2,
                "latency_ms": 0.0, "status": "ok"}])
    rows = pq.read_table(rq.write(str(tmp_path / "r.parquet"))).to_pylist()
    assert rows[0]["new_conn"] is None and rows[0]["connect_ms"] is None


def test_telemetry_is_none_when_no_request_ran():
    pool.begin()
    assert pool.end() == (False, None)
    pool.end()
    assert pool.end() == (None, None)
    r = pool.tag(Result(status="ok", t_start_ns=0, t_end_ns=1))
    assert r.new_conn is None and r.connect_ms is None


# ------------------------------------------------------------------------------------------- R1.3 / R1.6 readings
def _rows(starts_ends, step="s1", client="cli-a", purpose="sweep"):
    return [{"step": step, "purpose": purpose, "stream": "", "t_sched_ns": s, "t_start_ns": s, "t_end_ns": e,
             "client": client} for s, e in starts_ends]


def test_pool_rule_replay():
    # 12 overlapping requests: 10 placeholders, then 2 beyond the pool; afterwards 12 more overlapping requests find
    # 10 pooled connections (the 2 extra connections were closed on return)
    first = [(k, 1000) for k in range(12)]
    second = [(2000 + k, 3000) for k in range(12)]
    new = pool.replay(first + second)
    assert sum(new[:12]) == 12 and sum(new[12:]) == 2
    # sequential requests reuse one connection
    assert pool.replay([(k * 10, k * 10 + 5) for k in range(50)]) == [True] + [False] * 49
    # a request ending when another starts returns its connection first
    assert pool.replay([(0, 10), (10, 20)]) == [True, False]


def test_model_steps_split_driver_processes_and_clickhouse_nodes():
    # two driver processes (blocks on alternating clients), each with 12 overlapping requests after a warm-up of 12
    rows = []
    for c in ("cli-a", "cli-b"):
        rows += _rows([(k, 1000) for k in range(12)], client=c, purpose="warmup")
        rows += _rows([(2000 + k, 3000) for k in range(12)], client=c)
    m = connstats.model_steps(rows, "os")
    assert m["s1"]["processes"] == 2 and m["s1"]["requests"] == 24 and m["s1"]["new"] == 4
    # on ClickHouse the 24 requests of a process rotate over 3 nodes: 8 per node, never beyond the pool
    m = connstats.model_steps(rows, "ch", hosts=3)
    assert m["s1"]["new"] == 0


def test_measured_step_readings_and_summary(tmp_path):
    ad = str(tmp_path / "r1-TC-CON-01-os" / "a1")
    rq = Requests("cli-a")
    for k in range(200):
        r = Result(status="ok", t_start_ns=k * 10, t_end_ns=k * 10 + 5)
        r.new_conn, r.connect_ms = (k < 10), (2.0 + k * 0.1 if k < 10 else None)
        rq.add(r, qid="S1", query_id="S1:sweep:%d" % k, purpose="warmup" if k < 5 else "sweep", i=k, step="s1",
               t_sched_ns=k * 10)
    rq.write(os.path.join(ad, "requests.parquet"))
    assert connstats.has_telemetry(ad)
    src, steps = connstats.unit_steps(ad, "os")
    assert src == "measured" and steps["s1"]["requests"] == 195 and steps["s1"]["new"] == 5
    assert steps["s1"]["connect_p50_ms"] == pytest.approx(2.7)
    sm = connstats.summarize([{"run": "r", "unit": "r1-TC-CON-01-os", "test": "TC-CON-01", "system": "os",
                               "dir": ad}])
    v = sm["systems"]["os"]
    assert v["source"] == "measured" and v["new"] == 5 and v["tests"]["TC-CON-01"]["requests"] == 195
    assert v["worst_steps"][0]["step"] == "s1"


def test_conn_section_labels_the_model():
    from obench.report import campaign_tests as ct
    c = {"pool_per_host": 10, "model": "pool-rule model", "systems": {"os": {
        "source": "model", "requests": 100, "new": 3, "new_pct": 3.0, "tests": {"TC-DSH-01": {
            "requests": 100, "new": 3, "new_pct": 3.0}}, "worst_steps": [{"run": "r", "unit": "u", "step": "u200",
                                                                          "requests": 100, "new_pct": 3.0}]}}}
    h = ct.conn_html(c)
    assert "Model, not measured" in h and "u200" in h and 'id="connections"' in h
    assert ct.conn_html({"systems": {}}) == ""


# ------------------------------------------------------------------------------------------- R1.4 TC-CAL-01
def test_calibration_measures_a_fresh_connection_per_system():
    from obench.backends import fake
    from obench.drivers import calibrate
    env = {"kind": "fake", "clock": "virtual"}
    from obench import clock as clockmod
    clk = clockmod.make(env)
    env["_clock"] = clk
    be = fake.make(env, "os", "ppl")
    rq = Requests()
    ctx = SimpleNamespace(params={"noops": 30, "fresh_noops": 5, "cross_iters": 1}, backend=lambda: be, rq=rq,
                          env=env, step=SimpleNamespace(queries=[]), rctx=lambda: None, round=1)
    out = calibrate.run(ctx)
    assert out["noop_fresh"]["n"] == 20                         # at least 20, whatever the plan asks
    assert out["noop_fresh_opened"] == 20 and out["noop_fresh_connect"]["n"] == 20
    assert out["fresh_minus_pooled_p50_ms"] > 0
    assert sum(1 for r in rq.rows if r["purpose"] == "noop-fresh") == 20


# ------------------------------------------------------------------------------------------- R2 ingest timings
class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_wait_queryable_from_the_last_acknowledged_write():
    clk = _Clock(1000.0)
    seen = {"logs": [0, 50, 100], "spans": [100]}

    def counts(ts):
        return {t: seen[t].pop(0) if len(seen[t]) > 1 else seen[t][0] for t in ts}
    r = ingest.wait_queryable(counts, {"logs": 100, "spans": 100}, {"logs": 998.0, "spans": 990.0}, clock=clk,
                              sleep=clk.sleep, poll_s=1.0, max_s=60)
    assert r["spans"]["time_to_queryable_s"] == 10.0 and r["spans"]["queryable_polls"] == 1
    assert r["logs"]["time_to_queryable_s"] == 4.0 and r["logs"]["queryable_polls"] == 3
    clk = _Clock(0.0)
    r = ingest.wait_queryable(lambda ts: {"logs": 5}, {"logs": 100}, {"logs": 0.0}, clock=clk, sleep=clk.sleep,
                              poll_s=1.0, max_s=3)
    assert r["logs"]["queryable"] is False and r["logs"]["note"] == "not queryable after 3 s without a forced refresh"


def test_watch_settled_needs_two_quiet_polls_with_a_stable_count():
    clk = _Clock(100.0)
    seq = {"logs": [(2, 40), (1, 30), (0, 24), (0, 22), (0, 22)], "spans": [(0, 9), (0, 9)]}

    def read(ts):
        return {t: seq[t].pop(0) if len(seq[t]) > 1 else seq[t][0] for t in ts}
    r = ingest.watch_settled(read, ["logs", "spans"], {"logs": 95.0, "spans": 90.0}, clock=clk, sleep=clk.sleep,
                             poll_s=5.0, max_s=600)
    assert r["spans"] == {"settled": True, "time_to_settled_s": 10.0, "segments": 9}
    assert r["logs"]["settled"] and r["logs"]["time_to_settled_s"] == 20.0 and r["logs"]["segments"] == 22
    clk = _Clock(0.0)
    r = ingest.watch_settled(lambda ts: {"logs": (1, 5)}, ["logs"], {"logs": 0.0}, clock=clk, sleep=clk.sleep,
                             poll_s=5.0, max_s=30)
    assert r["logs"]["settled"] is False and r["logs"]["note"] == "not settled after 30 s"

    def boom(ts):
        raise RuntimeError("HTTP 400")
    r = ingest.watch_settled(boom, ["logs"], {"logs": 0.0}, clock=clk, sleep=clk.sleep)
    assert r["logs"]["note"].startswith("not measured: RuntimeError")


def test_settle_watch_writes_the_unit_result(tmp_path, monkeypatch):
    ad = str(tmp_path)
    res = {"targets": {"logs": {"rows": 10, "last_ack_wall": time.time() - 3}}}
    json.dump(res, open(os.path.join(ad, "result.json"), "w"))
    monkeypatch.setattr(ingest, "settle_reader", lambda env, system: (lambda ts: {t: (0, 4) for t in ts}))
    monkeypatch.setattr(ingest, "SETTLE_POLL_S", 0.01)
    monkeypatch.setattr(ingest, "watch_settled", lambda read, ts, t_ack, **k: {
        t: {"settled": True, "time_to_settled_s": 3.5, "segments": 4} for t in ts})
    th = ingest.start_settle_watch({"kind": "aws"}, "ch", ad, res)
    th.join(5)
    out = json.load(open(os.path.join(ad, "result.json")))
    assert out["targets"]["logs"]["time_to_settled_s"] == 3.5
    assert json.load(open(os.path.join(ad, "settle.json")))["targets"]["logs"]["settled"] is True
    assert ingest.start_settle_watch({"kind": "fake"}, "ch", ad, res) is None


def test_ingest_report_shows_both_times_or_not_measured():
    from obench.report import campaign_tests as ct
    data = {}
    us = [{"round": 1, "system": "os", "result": {"rows_per_s": 1.0, "rows": 1, "seconds": 1, "identity": {"logs": 1},
                                                  "targets": {"logs": {"rows": 1, "time_to_queryable_s": 11.2,
                                                                       "time_to_settled_s": None,
                                                                       "settled_note": "not settled after 600 s"}}}},
          {"round": 1, "system": "ch", "result": {"rows_per_s": 1.0, "rows": 1, "seconds": 1, "identity": {"logs": 1},
                                                  "targets": {"logs": {"rows": 1}}}}]
    h = ct.sec_ingest(us, [1], data)
    assert "11.2" in h and "not settled after 600 s" in h and ct.NOT_MEASURED in h
    assert data["TC-ING-01"]["ch"]["timings"] == ct.NOT_MEASURED
    assert data["TC-ING-01"]["os"]["timings"]["1"]["logs"]["time_to_queryable_s"] == 11.2


# ------------------------------------------------------------------------------------------- R3 suite Q layout note
def test_suite_q_layout_note_links_its_explanation():
    from obench.report import campaign_tests as ct
    from obench.report import explain
    assert "<!--x:layout:Q=" in ct.QLAYOUT_NOTE
    from obench.catalog import REPO_ROOT
    ex = explain.Explainer(REPO_ROOT, {}, {})
    html = ex.linkify(ct.QLAYOUT_NOTE)
    assert 'href="#ex-layout-Q"' in html
    app = ex.appendix()
    assert "Suite Q layouts" in app and "obench-qlogs" in app and "low_cardinality" in app


def _slow_settle_watch(env, system, ad, result):
    def go():
        time.sleep(0.5)
        json.dump({"targets": {"logs": {"settled": True}}}, open(os.path.join(ad, "settle.json"), "w"))
    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def test_rerun_waits_for_the_settle_watch_and_keeps_its_error(tmp_path, monkeypatch):
    from obench import catalog, cli, conductor
    from obench.backends import fake
    from obench.rundir import RunDir, read_json
    from obench.select import Selection
    runs = str(tmp_path)
    cat = catalog.load()
    plan, _ = cli.load_plan(os.path.join(catalog.REPO_ROOT, "plans", "smoke-S.yaml"), cat)
    conductor.run(plan, cat, fake.fake_env(), Selection.from_args(only="TC-ING-01", query="S1", system="os"), runs,
                  run_id="st1", report=False)
    rd = RunDir(runs, "st1")
    monkeypatch.setattr(ingest, "start_settle_watch", _slow_settle_watch)
    assert conductor.rerun(runs, "st1", "r1-TC-ING-01-os")["status"] == "done"
    ad = rd.attempt_dir("r1-TC-ING-01-os")
    assert ad.endswith("a2") and os.path.exists(os.path.join(ad, "settle.json"))      # written before rerun returned

    def boom(*a):
        raise RuntimeError("no reader")
    monkeypatch.setattr(ingest, "start_settle_watch", boom)
    conductor.rerun(runs, "st1", "r1-TC-ING-01-os")
    res = read_json(os.path.join(rd.attempt_dir("r1-TC-ING-01-os"), "result.json"))
    assert res["settle_watch_error"] == "RuntimeError: no reader"


def test_a_halted_run_waits_for_the_settle_watch(tmp_path):
    from obench import conductor
    from obench.rundir import RunDir
    rd = RunDir(str(tmp_path), "h")
    os.makedirs(rd.p("u", "a1"))
    c = conductor.Conductor(SimpleNamespace(doc={}, halt_failed_units=1, name="p"), None, {}, rd, None)
    rd.save_state({"run_id": "h", "state": "loading", "failed_units": 0, "archive": {},
                   "steps": [{"key": "s1", "units": [], "status": "pending"}]})

    def step_run(s):
        c.settle_watchers.append(_slow_settle_watch({}, "os", rd.p("u", "a1"), {}))
        return [{"unit": "u", "status": "failed", "gates_failed": [], "result_status": "error"}]
    c.run_step = step_run
    st = c.execute([SimpleNamespace(key="s1", test=SimpleNamespace(type="ingest", phase="load"))], resume=True)
    assert st["state"] == "halted" and os.path.exists(rd.p("u", "a1", "settle.json"))


def test_ch_fresh_noop_leaves_the_shared_session_alone(monkeypatch):
    """TC-CAL-01's new-connection probe uses its own session; concurrent users of the backend keep the pool."""
    from obench.backends import chhttp
    be = chhttp.ChBackend({"ch": {"hosts": [{"private_dns": "h1"}], "password": "p"}}, database="db")
    shared, seen = be.http.s, []

    def post(self, sql, **k):
        seen.append((self.s is shared, be.http.s is shared))
        return None, b"", {}, 1, 2, "connection reset"
    monkeypatch.setattr(chhttp.ChHttp, "post", post)
    r = be.fresh_noop()
    assert seen == [(False, True)] and be.http.s is shared and r.status == "error"


def test_ch_post_sends_an_insert_query_as_a_parameter_and_times_the_send(monkeypatch):
    from obench.backends import chhttp
    h = chhttp.ChHttp({"ch": {"hosts": [{"private_dns": "h1"}], "password": "p"}})
    seen = {}

    class R:
        status_code, content, headers = 200, b"ok", {"X": "1"}

    def post(url, **k):
        seen.update(k, url=url)
        return R()
    monkeypatch.setattr(h.s, "post", post)
    st, c, hd, t0, t1, err = h.post("INSERT INTO t FORMAT Parquet", params={"a": 1}, data=b"PAR1", host="h1")
    assert (st, c, hd, err) == (200, b"ok", {"X": "1"}, None) and t1 >= t0
    assert seen["url"] == "https://h1:8443/" and seen["data"] == b"PAR1"
    assert seen["params"] == {"a": 1, "query": "INSERT INTO t FORMAT Parquet"}
    assert seen["headers"]["X-ClickHouse-Key"] == "p" and seen["verify"] is True and seen["timeout"] == 60.0

    def slow(url, **k):
        raise requests.Timeout("slow")
    monkeypatch.setattr(h.s, "post", slow)
    st, c, hd, t0, t1, err = h.post("SELECT 1")
    assert st is None and c == b"" and hd == {} and err == "timeout: slow"
    r = chhttp.ch_result(st, c, hd, t0, t1, err)
    assert r.status == "timeout" and r.http_status is None and r.error == "timeout: slow"

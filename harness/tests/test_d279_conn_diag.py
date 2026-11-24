# SPDX-License-Identifier: Apache-2.0
"""D-279: the connection identity of every OS-OPT bulk request, the nodes' HTTP connection counts in the 1 s poll,
and both in the reports."""
from __future__ import annotations

import http.server
import json
import re
import socket
import threading
import time

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

import test_report_viz
from obench import conndiag, loaderrors
from obench.backends import conninfo
from obench.backends.ppl import OsHttp
from obench.loaders import os_bulk
from obench.telemetry import collect
from test_d169_bulk_item_retry import _pairs
from test_report_concise import _build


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


def test_a_new_then_a_reused_connection_with_its_request_count_and_age(srv):
    o = srv.client()
    st, _, _, _, err = o.send("GET", "/a")
    first = conninfo.last()
    time.sleep(0.05)
    st2, _, _, _, _ = o.send("GET", "/b")
    second = conninfo.last()
    assert st == st2 == 200 and err is None
    assert first == {"peer": "127.0.0.1:%d" % srv.port, "lport": srv.ports[0], "conn_reused": False,
                     "conn_requests": 0, "conn_age_s": 0.0}
    assert second["peer"] == first["peer"] and second["lport"] == first["lport"] == srv.ports[1]
    assert second["conn_reused"] is True and second["conn_requests"] == 1 and 0.04 <= second["conn_age_s"] < 5


def test_a_request_without_a_response_still_carries_its_connection(srv):
    o = srv.client()
    for p in ("/a", "/b"):
        assert o.send("GET", p)[0] == 200
    st, body, _, _, err = o.send("POST", "/_bulk", b"{}\n{}\n", ndjson=True)
    rec = conninfo.last()
    assert st is None and err.startswith("connection:") and "RemoteDisconnected" in err
    assert rec["peer"] == "127.0.0.1:%d" % srv.port and rec["lport"] == srv.ports[2]
    assert rec["conn_reused"] is True and rec["conn_requests"] == 2
    st, _, _, _, _ = o.send("GET", "/c")              # the pool opens a new connection after the close
    rec = conninfo.last()
    assert st == 200 and rec["conn_reused"] is False and rec["conn_requests"] == 0 and rec["lport"] == srv.ports[3]


def test_a_failed_connect_records_nothing_and_a_stale_record_is_cleared():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                          # nothing listens on this port
    o = OsHttp("http://127.0.0.1:%d" % port, "us-west-2", signer=lambda m, u, b, h: h)
    conninfo._tl.rec = {"peer": "192.0.2.10:443"}
    st, _, _, _, err = o.send("GET", "/", timeout_s=2)
    assert st is None and err and conninfo.last() == {}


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


def test_the_record_file_keeps_a_field_a_line_names_and_adds_nothing_without_a_record(tmp_path):
    p = tmp_path / "b.jsonl"
    f = conninfo.RecordFile(open(p, "w"))
    conninfo.begin()
    f.write(json.dumps({"code": 200}) + "\n")
    conninfo._tl.rec = {"peer": "192.0.2.10:443", "lport": 50432, "conn_reused": True, "conn_requests": 4,
                        "conn_age_s": 1.5}
    f.write(json.dumps({"code": 0, "peer": "198.51.100.7:443"}) + "\n")
    f.close()
    a, b = [json.loads(x) for x in p.read_text().splitlines()]
    assert a == {"code": 200}
    assert b == {"code": 0, "peer": "198.51.100.7:443", "lport": 50432, "conn_reused": True, "conn_requests": 4,
                 "conn_age_s": 1.5}


def test_a_proxy_or_an_unreadable_socket_gives_null_fields_and_one_note(caplog):
    class Sock:
        def getpeername(self):
            raise OSError("no peer")

        def getsockname(self):
            return ("192.0.2.5", 1)

    class Base:
        sock = None

        def request(self, *a, **kw):
            self.sock = self.sock or Sock()

    class C(conninfo.Track, Base):
        pass

    conninfo._warned.clear()
    c = C()
    for _ in range(3):
        c.request("GET", "/")
    assert conninfo.last() == {"peer": None, "lport": None, "conn_reused": True, "conn_requests": 2,
                               "conn_age_s": conninfo.last()["conn_age_s"]}
    c2 = C()
    c2._tunnel_host = "proxy.example"
    c2.request("GET", "/")
    assert conninfo.last()["peer"] is None and conninfo.last()["conn_reused"] is False
    notes = [r.getMessage() for r in caplog.records if r.name == "obench.conninfo"]
    assert len(notes) == 2 and "OSError" in notes[0] and "proxy" in notes[1]


def test_the_capture_costs_under_50_microseconds_per_request(srv, capsys):
    """The per-request cost of Track.request over the connection's own request(), on a real TCP socket."""
    class Base:
        def __init__(self, sock):
            self.sock = sock

        def request(self, *a, **kw):
            return None

    class C(conninfo.Track, Base):
        pass

    sk = socket.create_connection(("127.0.0.1", srv.port))
    try:
        n = 20000
        plain, tracked = Base(sk), C(sk)
        t0 = time.perf_counter()
        for _ in range(n):
            plain.request("POST", "/_bulk")
        t1 = time.perf_counter()
        for _ in range(n):
            tracked.request("POST", "/_bulk")
        t2 = time.perf_counter()
        first = C(sk)
        t3 = time.perf_counter()
        first.request("POST", "/_bulk")             # the one call per socket that reads the addresses
        t4 = time.perf_counter()
    finally:
        sk.close()
    per = ((t2 - t1) - (t1 - t0)) / n * 1e6
    once = (t4 - t3) * 1e6
    with capsys.disabled():
        print("\nD-279 capture cost: %.2f us per request, %.1f us on a connection's first request" % (per, once))
    assert per < 50 and once < 500


# ------------------------------------------------------------------ the 1 s poll
def test_the_poll_reads_and_keeps_each_nodes_http_connection_counts():
    assert collect.OS_STATS_PATH.endswith(",http")
    # the shape of GET _nodes/stats/http (OpenSearch REST API reference, nodes stats: "http" section)
    node = {"name": "n1", "http": {"current_open": 9, "total_opened": 1234, "clients": [{"id": 1}]},
            "jvm": {"uptime_in_millis": 5}}
    kept = dict(collect.flatten_stats(node))
    assert kept["http.current_open"] == 9.0 and kept["http.total_opened"] == 1234.0
    assert not any(k.startswith("http.clients") for k in kept)


# ------------------------------------------------------------------ reports
T0 = 1795188500.0
EP = ("192.0.2.10:443", "192.0.2.11:443", "192.0.2.12:443")


def _recs(conn=True):
    """One OS-OPT client's records: 6 accepted logs bulks over 3 endpoint addresses, then 3 spans bulks without a
    response, all on reused connections to the first address (3 to 41 requests before)."""
    out = []
    for k in range(6):
        r = {"t": T0 + k, "lat": 0.5, "index": "obench-logs-r2", "docs": 10, "bytes": 1, "code": 200, "items_429": 0,
             "items_err": 0, "file": "logs-1.parquet", "bulk": k + 1}
        if conn:
            r.update(peer=EP[k % 3], lport=50000 + k, conn_reused=k > 2, conn_requests=max(0, k - 2),
                     conn_age_s=0.0 if k <= 2 else 2.5)
        out.append(r)
    for k, before in enumerate((3, 17, 41)):
        r = {"t": T0 + 10, "lat": 1.2, "index": "obench-spans-r2", "docs": 50, "bytes": 1, "code": 0, "items_429": 0,
             "items_err": 0, "file": "spans-%d.parquet" % k, "bulk": 2,
             "error": "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection "
                      "without response'))"}
        if conn:
            r.update(peer=EP[0], lport=51000 + k, conn_reused=True, conn_requests=before, conn_age_s=12.3)
        out.append(r)
    return out


def _write(cdir, conn=True):
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _recs(conn)))


def _poll(ad):
    """telemetry/os_nodes_stats.parquet of 3 data nodes and 1 cluster manager (no documents), every second."""
    rows = []
    for s in range(-8, 9):
        t = T0 + 10 + s
        for k, name in enumerate(("data-1", "data-2", "data-3", "mgr-1")):
            rows += [{"t": t, "node_id": "id%d" % k, "node": name, "metric": "http.current_open",
                      "value": float(70 - (18 if (k == 0 and s >= 0) else 0) if k < 3 else 2)},
                     {"t": t, "node_id": "id%d" % k, "node": name, "metric": "http.total_opened",
                      "value": float(1000 + (18 if (k == 0 and s > 0) else 0))},
                     {"t": t, "node_id": "id%d" % k, "node": name, "metric": "indices.docs.count",
                      "value": float(5 if k < 3 else 0)}]
    (ad / "telemetry").mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows), ad / "telemetry" / "os_nodes_stats.parquet")


def test_the_summary_rows_evidence_spread_and_unit_line(tmp_path):
    _write(tmp_path / "load" / "client-cli-a")
    s = loaderrors.summarize(str(tmp_path / "load"))
    rq = s["obench-spans-r2"]["requests"]
    assert [(x["peer"], x["lport"], x["conn_requests"]) for x in rq] == [
        (EP[0], 51000, 3), (EP[0], 51001, 17), (EP[0], 51002, 41)]
    sp = s["obench-spans-r2"]["conn_spread"]
    assert sp["failed"] == 3 and sp["endpoints"] == 1 and sp["peers"] == {EP[0]: 3}
    text = conndiag.spread_text(sp)
    assert text == "connections of the 3 failed requests: all on 1 of 1 endpoint address, all on reused " \
                   "connections (3 to 41 requests before each)"
    line = loaderrors.mc_line(s)
    assert text in line and not re.search(r"\d+\.\d+\.\d+\.\d+", line)
    ev = loaderrors.evidence(str(tmp_path), "u", "rs")
    assert {(r["peer"], r["lport"], r["conn_reused"], r["conn_requests"], r["conn_age_s"]) for r in ev["records"]} \
        == {(EP[0], 51000 + k, True, b, 12.3) for k, b in enumerate((3, 17, 41))}


def test_the_spread_counts_every_endpoint_address_of_the_target():
    every = [{"peer": p} for p in EP]
    failed = [{"peer": EP[0], "conn_reused": True, "conn_requests": 3},
              {"peer": EP[1], "conn_reused": False, "conn_requests": 0}, {"code": 0}]
    sp = conndiag.spread(failed, every + failed)
    assert conndiag.spread_text(sp) == "connections of the 3 failed requests: 2 on 2 of 3 endpoint addresses " \
                                       "(1, 1), 1 on reused connections (3 requests before), 1 on new ones, " \
                                       "1 not recorded"
    assert conndiag.spread_text(conndiag.spread([{"code": 0}], [])) == \
        "connection of the 1 failed request: not recorded"
    assert conndiag.cell({"code": 0}) == "not recorded"
    assert conndiag.cell({"peer": EP[2], "lport": 50432, "conn_reused": False, "conn_requests": 0,
                          "conn_age_s": 0.0}) == "192.0.2.12:443, local port 50432, new connection"


def test_the_nodes_http_counts_around_a_stop(tmp_path):
    _poll(tmp_path)
    hs = conndiag.http_around(str(tmp_path), T0 + 10)
    assert [(n["node"], n["current_open"], n["opened"]) for n in hs["nodes"]] == [
        ("data-1", 52, 18), ("data-2", 70, 0), ("data-3", 70, 0)]          # the cluster manager holds no document
    assert hs["nodes"][0]["from"] == T0 + 5 and hs["nodes"][0]["to"] == T0 + 15
    rows = [{"t": T0, "node_id": "a", "node": "data-1", "metric": "indices.docs.count", "value": 5.0}]
    pq.write_table(pa.Table.from_pylist(rows), tmp_path / "telemetry" / "os_nodes_stats.parquet")
    assert conndiag.http_around(str(tmp_path), T0 + 10)["note"].startswith("not recorded")


def _campaign(monkeypatch, conn=True, poll=True):
    orig = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            ad = run / name / "a1"
            _write(ad / "load" / "client-cli-a", conn)
            if poll:
                _poll(ad)
    monkeypatch.setattr(test_report_viz, "unit", unit)


def _sec(html):
    return html[html.index('id="load-errors"'):]


def test_the_full_report_names_the_connection_and_the_concise_one_only_counts(tmp_path, monkeypatch):
    _campaign(monkeypatch)
    out = _build(tmp_path)
    full, page = _sec((out / "index.html").read_text()), _sec((out / "concise.html").read_text())
    assert loaderrors.REQ_HEAD[-1] in full and "connection (endpoint address, local port, new or reused)" in full
    assert "192.0.2.10:443, local port 51001, reused: 17 requests before, 12.3 s old" in full
    spread = "connections of the 3 failed requests: all on 1 of 1 endpoint address, all on reused connections " \
             "(3 to 41 requests before each)"
    assert spread in full and spread in page
    assert "192.0.2." not in page and "local port" not in page
    txt = re.sub(r"<[^>]+>", " ", full)
    assert "HTTP connections of the data nodes around the load stop" in txt
    cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", full)]
    i = cells.index("data-1")
    assert cells[i:i + 3] == ["data-1", "52", "18"] and "mgr-1" not in cells
    doc = json.loads((out / "campaign-report.json").read_text())
    le = doc["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"]["2"]
    assert [n["node"] for n in le["http_at_stop"]["nodes"]] == ["data-1", "data-2", "data-3"]


def test_an_earlier_run_shows_not_recorded_and_keeps_its_numbers(tmp_path, monkeypatch):
    _campaign(monkeypatch, conn=False, poll=False)
    out = _build(tmp_path)
    full, page = _sec((out / "index.html").read_text()), _sec((out / "concise.html").read_text())
    cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", full)]
    assert cells.count("not recorded") >= 3
    assert "connections of the 3 failed requests: not recorded" in full and \
        "connections of the 3 failed requests: not recorded" in page
    assert "data-1" not in cells                       # no poll file in this campaign: no node table
    doc = json.loads((out / "campaign-report.json").read_text())
    le = doc["tests"]["per_test"]["TC-ING-01"]["os"]["load_errors"]["2"]["targets"]["obench-spans-r2"]
    assert [x["elapsed_ms"] for x in le["requests"]] == [1200.0] * 3 and "peer" not in le["requests"][0]

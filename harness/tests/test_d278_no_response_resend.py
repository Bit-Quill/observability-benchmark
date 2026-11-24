# SPDX-License-Identifier: Apache-2.0
"""D-278: a whole OS-OPT bulk whose connection the domain closed before any response, or that was never sent, is
re-sent like a 502 (D-176) within the same cap; a read timeout or any other bulk without a response still stops the
load. The kind comes from the exception (obench.backends.pool.transport_kind); the re-sent bulks are in the records,
load-errors.json, the unit line, both report views and G-03's detail."""
import http.client
import json
import re
import socket
import threading

import pytest
import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError, ReadTimeoutError

import test_report_viz
from obench import gates, loaderrors
from obench.backends import pool
from obench.backends.ppl import OsHttp
from obench.drivers import ingest
from obench.loaders import os_bulk
from test_ambiguous import _pairs
from test_report_concise import _build


# ------------------------------------------------------------------ the kind, from the exception
def _closed(inner):
    return requests.ConnectionError(ProtocolError("Connection aborted.", inner))


def test_the_kind_comes_from_the_exception_the_client_library_raised():
    k = pool.transport_kind
    assert k(_closed(http.client.RemoteDisconnected("Remote end closed connection without response"))) == "closed"
    assert k(_closed(ConnectionResetError(104, "Connection reset by peer"))) == "closed"
    assert k(_closed(ConnectionAbortedError(103, "aborted"))) == "closed"
    assert k(_closed(BrokenPipeError(32, "Broken pipe"))) == "closed"
    rt = ReadTimeoutError(None, "/_bulk", "Read timed out. (read timeout=300)")
    assert k(requests.ReadTimeout(rt)) == "timeout"
    assert k(requests.ConnectionError(rt)) == "timeout"         # requests' read timeout after the headers
    nce = NewConnectionError(None, "Failed to establish a new connection: [Errno 111] Connection refused")
    assert k(requests.ConnectionError(MaxRetryError(None, "/_bulk", reason=nce))) == "connect"
    assert k(requests.ConnectTimeout("connect timed out")) == "connect"
    assert k(requests.exceptions.SSLError("EOF occurred in violation of protocol")) == "other"
    assert k(requests.exceptions.ChunkedEncodingError(ProtocolError("Connection broken: IncompleteRead"))) == "other"
    # the text alone decides nothing: a message that names RemoteDisconnected is not a closed connection
    assert k(requests.ConnectionError("('Connection aborted.', RemoteDisconnected('x'))")) == "other"


def _server():
    """A one-shot HTTP server on 127.0.0.1 that reads the whole request and then closes without a response."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)

    def run():
        c, _ = srv.accept()
        c.settimeout(5)
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                data += c.recv(65536)
            head, _, body = data.partition(b"\r\n\r\n")
            n = int(re.search(rb"(?i)content-length: *(\d+)", head).group(1))
            while len(body) < n:
                body += c.recv(65536)
        finally:
            c.close()
            srv.close()
    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def test_a_connection_closed_without_response_reaches_the_loader_as_closed():
    port = _server()
    o = OsHttp("http://127.0.0.1:%d" % port, "us-west-2", signer=lambda m, u, b, h: h)
    code, j = o.json("POST", "/_bulk", b'{"index":{}}\n{"a":1}\n', timeout_s=10, ndjson=True)
    assert code == 0 and j["transport"] == "closed" and "RemoteDisconnected" in j["error"]


def test_a_connection_that_cannot_be_opened_is_connect():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()                                         # nothing listens there: refused before any byte is sent
    o = OsHttp("http://127.0.0.1:%d" % port, "us-west-2", signer=lambda m, u, b, h: h)
    code, j = o.json("POST", "/_bulk", b'{"index":{}}\n{"a":1}\n', timeout_s=10, ndjson=True)
    assert code == 0 and j["transport"] == "connect"


# ------------------------------------------------------------------ the loader
class NoRespOs:
    """`plan`: ok, closed_applied / closed_dropped (the connection closes without a response, the bulk applied or
    not), connect (never sent), timeout (applied, no answer in time), noresp (code 0 without a kind: records before
    D-278 or a mock)."""

    def __init__(self, plan=()):
        self.docs, self.plan, self.bulks = 0, list(plan), 0

    def json(self, method, path, body=None, **k):
        assert "_bulk" in path
        self.bulks += 1
        n = body.rstrip(b"\n").count(b"\n") // 2 + 1
        mode = self.plan.pop(0) if self.plan else "ok"
        if mode in ("ok", "closed_applied", "timeout"):
            self.docs += n
        if mode == "ok":
            return 200, {"errors": False}
        if mode.startswith("closed"):
            return 0, {"error": "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection "
                                "without response'))", "transport": "closed"}
        if mode == "connect":
            return 0, {"error": "connection: Failed to establish a new connection", "transport": "connect"}
        if mode == "timeout":
            return 0, {"error": "timeout: Read timed out. (read timeout=300)", "transport": "timeout"}
        return 0, {"error": "connection: something"}


def _run_file(monkeypatch, tmp_path, plan):
    srv = NoRespOs(plan)
    monkeypatch.setattr(os_bulk, "OsHttp", lambda ep, region: srv)
    monkeypatch.setattr(os_bulk.time, "sleep", lambda s: None)
    from obench.loaders import prebuilt
    bodies = [(b"".join(_pairs(0, 9)), 10), (b"".join(_pairs(10, 19)), 10)]
    monkeypatch.setattr(prebuilt, "iter_bodies", lambda env, entry, b, p: iter(bodies))
    job = ("f.parquet", "logs", "ix", "https://x", "us-west-2",
           {"progress": str(tmp_path), "prebuilt": {"entry": {"path": "logs/f.ndjson.zst"}, "bucket": "b",
                                                     "prefix": "p"}})
    return srv, job


def _recs(tmp_path):
    return [json.loads(x) for f in tmp_path.glob("bulks-*.jsonl") for x in f.read_text().splitlines()]


def test_a_bulk_closed_without_response_is_resent_and_accepted(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["closed_dropped", "ok", "ok"])
    st = os_bulk._bulk_file(job)
    assert srv.bulks == 3 and srv.docs == 20 and st["bulks_resent_no_response"] == 1 and st["bulks_resent_502"] == 0
    recs = _recs(tmp_path)
    assert [(r["code"], r.get("outcome"), r.get("attempt"), r.get("resend"), r.get("transport")) for r in recs] == [
        (0, "re-sent", 0, None, "closed"), (200, None, 1, "closed", None), (200, None, None, None, None)]
    assert "RemoteDisconnected" in recs[0]["error"] and recs[1]["wait_s"] == 2.0 and recs[0]["bulk"] == 1
    assert len(list((tmp_path / "resend-502").iterdir())) == 1          # counted against the client's cap
    assert not (tmp_path / "ABORT").exists()
    assert ingest.item_failure_summary(recs)["items_failed"] == 0


def test_a_bulk_never_sent_is_resent(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["connect", "ok", "ok"])
    st = os_bulk._bulk_file(job)
    assert srv.bulks == 3 and srv.docs == 20 and st["bulks_resent_no_response"] == 1
    assert _recs(tmp_path)[0]["transport"] == "connect"


def test_a_bulk_still_closed_after_three_resends_stops_the_load(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["closed_dropped"] * 4)
    with pytest.raises(os_bulk.AmbiguousBulkError, match="unresolved after 3 re-sends") as ei:
        os_bulk._bulk_file(job)
    info = ei.value.info
    assert srv.bulks == 4 and info["outcome"] == "unresolved after 3 re-sends" and info["transport"] == "closed"
    assert "no response (connection closed)" in str(ei.value)
    recs = _recs(tmp_path)
    assert [r.get("outcome") for r in recs] == ["re-sent"] * 3 + ["unresolved after 3 re-sends"]
    assert (tmp_path / "ABORT").read_text() == "f.parquet"


def test_a_read_timeout_still_stops_the_load_at_once(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["timeout"])
    with pytest.raises(os_bulk.AmbiguousBulkError, match=r"answered 0; .*\(unresolved\)"):
        os_bulk._bulk_file(job)
    assert srv.bulks == 1 and not (tmp_path / "resend-502").exists()
    r = _recs(tmp_path)[0]
    assert r["code"] == 0 and r["transport"] == "timeout" and "outcome" not in r


def test_a_bulk_without_response_of_unknown_kind_stops_the_load(monkeypatch, tmp_path):
    srv, job = _run_file(monkeypatch, tmp_path, ["noresp"])
    with pytest.raises(os_bulk.AmbiguousBulkError):
        os_bulk._bulk_file(job)
    assert srv.bulks == 1 and not (tmp_path / "resend-502").exists()


def test_the_cap_is_the_502_cap_and_counts_every_resent_bulk(monkeypatch, tmp_path):
    monkeypatch.setattr(os_bulk, "BULK_RESEND_FLOOR", 1)
    srv, job = _run_file(monkeypatch, tmp_path, ["closed_dropped", "ok", "closed_dropped"])
    with pytest.raises(os_bulk.AmbiguousBulkError, match="re-send cap was reached"):
        os_bulk._bulk_file(job)
    assert len(list((tmp_path / "resend-502").iterdir())) == 1


def _budget_after(tmp_path, sent):
    (tmp_path / "bulks-1.jsonl").write_text("{}\n" * sent)
    b = os_bulk.ResendBudget(str(tmp_path))
    n = 0
    while n < 200 and b.allow():
        n += 1
    return n


@pytest.mark.parametrize("sent,allowed", [(0, 10), (999, 10), (11_094, 50), (100_000, 50)])
def test_the_budget_rule_one_closing_event_counts_every_bulk(tmp_path, sent, allowed):
    # D-278 kept the D-176 numbers: min(50, max(10, bulks sent // 100)) re-sends per client, each re-sent bulk counted.
    # 18 bulks closed at once after 11,094 bulks of the client fit; within its first 1,000 bulks only 10 do.
    assert _budget_after(tmp_path, sent) == allowed
    assert (os_bulk.BULK_RESEND_CAP, os_bulk.BULK_RESEND_FLOOR, os_bulk.BULK_RESEND_TRIES) == (50, 10, 3)


# ------------------------------------------------------------------ records -> load-errors, unit line, G-03, reports
T0 = 1795479000.0
ERR = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


def write_records(cdir):
    """cli-a's records of one load: logs bulk 3 of part-1 closed without a response and accepted at its re-send."""
    cdir.mkdir(parents=True, exist_ok=True)
    b = [{"t": T0 + 1, "lat": 2.0, "index": "obench-logs-r2", "docs": 100, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "part-1.parquet", "bulk": 2},
         {"t": T0 + 4.9, "lat": 0.9, "index": "obench-logs-r2", "docs": 100, "bytes": 1, "code": 0, "items_429": 0,
          "items_err": 0, "file": "part-1.parquet", "bulk": 3, "attempt": 0, "outcome": "re-sent", "error": ERR,
          "transport": "closed"},
         {"t": T0 + 8, "lat": 1.0, "index": "obench-logs-r2", "docs": 100, "bytes": 1, "code": 200, "items_429": 0,
          "items_err": 0, "items_retry": 0, "file": "part-1.parquet", "bulk": 3, "resend": "closed", "attempt": 1,
          "wait_s": 2.0}]
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in b))


def test_load_errors_and_the_unit_line_show_the_resent_bulk(tmp_path):
    write_records(tmp_path / "load" / "client-cli-a")
    s = loaderrors.summarize(str(tmp_path / "load"))
    v = s["obench-logs-r2"]
    g = {(x["kind"], x["status"], x["type"]): x for x in v["groups"]}
    e = g[("bulk", "no response (connection closed)", "RemoteDisconnected")]
    assert (e["count"], e["resent"], e["accepted_after_resend"], e["unresolved"]) == (1, 1, 1, 0)
    assert [(x["http_status"], x["outcome"]) for x in v["requests"]] == [("no response (connection closed)",
                                                                          "re-sent")]
    assert v["flag"]["bulks_resent"] == 1
    assert v["resent_no_response"] == [{"file": "part-1.parquet", "bulk": 3, "client": "cli-a", "transport": "closed",
                                        "first_utc": "2026-11-24T00:10:04.900Z", "resends": 1, "accepted": True}]
    doc = ingest.write_load_errors(str(tmp_path))
    assert doc["mc_line"] == ("load errors: logs: 1 x bulk no response (connection closed) RemoteDisconnected "
                              "(1 re-sent); connection of the 1 failed request: not recorded")   # D-279
    assert "load_stop" not in doc                                      # nothing was left unresolved
    on_disk = json.loads((tmp_path / "load-errors.json").read_text())
    assert on_disk["targets"]["obench-logs-r2"]["resent_no_response"][0]["bulk"] == 3
    assert on_disk["with_retries"]["obench-logs-r2"]["bulks_resent"] == 1


def test_records_before_d278_still_read_no_response(tmp_path):
    cdir = tmp_path / "load" / "client-cli-a"
    write_records(cdir)
    recs = [json.loads(x) for x in (cdir / "bulks-11.jsonl").read_text().splitlines()]
    recs[1].pop("transport")
    recs[1]["outcome"] = "unresolved"
    (cdir / "bulks-11.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs[:2]))
    v = loaderrors.summarize(str(tmp_path / "load"))["obench-logs-r2"]
    assert [x["status"] for x in v["groups"]] == ["no response"] and "resent_no_response" not in v
    stop = loaderrors.load_stop(str(tmp_path), "os")
    assert stop["text"].startswith("OS-OPT load stopped at 00:10:04Z: 1 bulk no response RemoteDisconnected")


def _g03(tmp_path, equal):
    (tmp_path / "load-check.json").write_text(json.dumps({"targets": {"logs": {"equal": equal}, "spans": {
        "equal": True}}}))
    return gates.g03(str(tmp_path), {"type": "ingest"}, None)


def test_g03_names_the_resent_bulks_when_the_row_check_differs(tmp_path):
    write_records(tmp_path / "load" / "client-cli-a")
    ingest.write_load_errors(str(tmp_path))
    r = _g03(tmp_path, False)
    assert r["status"] == "fail" and r["detail"] == (
        "row check differs: logs; bulks re-sent after no response may have been applied twice: logs: "
        "part-1.parquet bulk 3")
    r = _g03(tmp_path, True)
    assert r["status"] == "pass" and r["detail"] == ""


def test_g03_lists_the_first_eight_and_counts_the_rest():
    lst = [{"file": "p.parquet", "bulk": i} for i in range(18)]
    assert loaderrors.resent_names(lst).endswith("p.parquet bulk 7 and 10 more")


def _with_records(monkeypatch):
    orig = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-ING-01-os":
            ad = run / name / "a1"
            write_records(ad / "load" / "client-cli-a")
            (ad / "load-check.json").write_text(json.dumps({"targets": {"logs": {"equal": False, "diff": {
                "totals.rows": {"expected": 1000, "got": 1100},
                "groups": {"differ": 1, "first": [{"group": "cart|2026-01-04|Unset", "expected": 10, "got": 20}]}}},
                "spans": {"equal": True}}}))
    monkeypatch.setattr(test_report_viz, "unit", unit)


def test_both_report_views_show_the_status_and_the_row_check_note(tmp_path, monkeypatch):
    _with_records(monkeypatch)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    for html in (full, page):
        sec = html[html.index('id="load-errors"'):]
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert "no response (connection closed)" in cells and "re-sent" in cells
        txt = re.sub(r"<[^>]+>", "", sec)
        assert ("Row check (G-03) of obench-logs-r2 differs" in txt and
                "bulks re-sent after no response may have been applied twice: part-1.parquet bulk 3" in txt)
        assert "1 bulks re-sent" in sec

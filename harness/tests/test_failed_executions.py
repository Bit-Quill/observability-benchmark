# SPDX-License-Identifier: Apache-2.0
"""D-173: failed executions as the client recorded them. G-07 lists each failed execution it counts from the unit's
requests.parquet alone (query, phase, iteration, client, UTC start from the clock pair the file carries, elapsed ms,
status, HTTP status, error class and text, reused or new connection); the full and concise reports show them per
invalid or failed unit; Mission Control's unit reason names the first in one line."""
import json
import re
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq

import test_report_viz
from obench import failedexec, gates
from obench.mc import publish as P
from obench.rundir import REQ_SCHEMA, Requests
from test_report_concise import _build

WALL0 = 1795182719_962233856           # 2026-11-20T13:51:59.962Z
MONO0 = 24249_587452277
ERR = "connection: ('Connection aborted.', RemoteDisconnected('Remote end closed connection without response'))"


class Clock:
    def now_ns(self):
        return MONO0

    def wall_s(self):
        return WALL0 / 1e9


def _res(t0, ms, status="ok", error=None, new_conn=False, http=None):
    return SimpleNamespace(t_start_ns=t0, t_end_ns=t0 + int(ms * 1e6), status=status, http_status=http, n_rows=1,
                           n_bytes=10, error=error, server_query_id=None, new_conn=new_conn, connect_ms=None)


def serial_unit(ad, anchored=True):
    """A serial unit: Q1 hot runs ok, then Q38 hot #15 failed on cli-b 558.185 s after the unit started."""
    ad.mkdir(parents=True, exist_ok=True)
    rq = Requests("cli-b")
    rq.add(_res(MONO0, 50.0), qid="Q1", query_id="Q1:warmup:0", purpose="warmup", i=0)
    rq.add(_res(MONO0 + 10**9, 50.0), qid="Q1", query_id="Q1:hot:0", purpose="hot", i=0)
    rq.add(_res(MONO0 + 558_185_000_000, 6080.897646, "error", ERR), qid="Q38", query_id="Q38:hot:15", purpose="hot",
           i=15)
    p = str(ad / "requests.parquet")
    if anchored:
        rq.write(p, clock=Clock())
    else:                                      # a file written before D-173: no clock pair
        pq.write_table(pa.Table.from_pylist(rq.rows, schema=REQ_SCHEMA), p)
    (ad / "manifest.json").write_text(json.dumps({"type": "serial", "test": "TC-SER-01"}))
    return ad


def test_g07_lists_the_failed_execution_as_the_client_recorded_it(tmp_path):
    ad = serial_unit(tmp_path / "a1")
    assert failedexec.read_anchor(str(ad / "requests.parquet")) == {"mono_ns": MONO0, "wall_ns": WALL0}
    g = gates.g07(str(ad), {"type": "serial"}, {})
    assert g["status"] == "fail" and g["detail"] == "1 failed scored executions, 0 rejected (429/breaker)"
    v = g["values"]
    assert v["errors"] == 1 and v["failed_total"] == 1
    assert v["failed"] == [{
        "query": "Q38", "phase": "hot", "iteration": 15, "client": "cli-b", "started_utc": "2026-11-20T14:01:18.147Z",
        "after_first_s": 558.185, "elapsed_ms": 6080.9, "status": "error", "error_kind": "connection",
        "error_class": "RemoteDisconnected", "error": ERR, "connection": "reused",
        "line": "Q38 hot #15 on cli-b at 2026-11-20T14:01:18.147Z, failed after 6,080.9 ms: connection "
                "RemoteDisconnected (Remote end closed connection without response); reused connection; no HTTP "
                "status"}]
    assert failedexec.for_unit(str(ad)) == {"failed_total": 1, "failed": v["failed"]}     # no gates.json: derived
    (ad / "gates.json").write_text(json.dumps([g]))
    assert failedexec.for_unit(str(ad)) == {"failed_total": 1, "failed": v["failed"]}


def test_a_file_without_the_clock_pair_gives_the_time_after_the_first_request(tmp_path):
    ad = serial_unit(tmp_path / "a1", anchored=False)
    (ad / "gates.json").write_text(json.dumps([{"gate": "G-07", "status": "fail", "values": {"errors": 1}}]))
    fx = failedexec.for_unit(str(ad))                       # a run before D-173: derived from requests.parquet
    r = fx["failed"][0]
    assert fx["failed_total"] == 1 and "started_utc" not in r and r["after_first_s"] == 558.185
    assert failedexec.when(r) == "558.2 s after the unit's first request (wall time not recorded)"
    assert "558.2 s after the unit's first request (wall time not recorded), failed after 6,080.9 ms" in r["line"]


def test_error_class_status_and_redaction():
    assert failedexec.error_class(ERR) == "RemoteDisconnected"
    assert failedexec.error_class("timeout: read timed out (60 s)") == "timeout"
    assert failedexec.error_class("http 502: Bad Gateway") == "http 502"
    assert failedexec.error_class("ReadTimeout(HTTPSConnectionPool(...))") == "ReadTimeout"
    rec = failedexec.records([{"qid": "Q2", "purpose": "hot", "iter": 3, "status": "error", "t_start_ns": 5,
                               "latency_ms": 12.0, "http_status": 502, "new_conn": True, "client": "cli-a",
                               "error": "http 502: from vpc-x.us-west-2.es.amazonaws.com at 198.51.100.7 acct "
                                        "arn:aws:iam::111122223333:role/x"}], None, 5)[0]
    assert rec["connection"] == "new" and rec["http_status"] == 502
    assert "amazonaws.com" not in rec["error"] and "198.51.100.7" not in rec["error"] and "111122223333" not in rec["error"]
    assert rec["line"].endswith("new connection; HTTP 502")


def test_open_loop_g07_lists_the_failed_requests_of_its_failing_steps(tmp_path):
    ad = tmp_path / "a1"
    ad.mkdir()
    rq = Requests("cli-a")
    for k in range(10):
        rq.add(_res(MONO0 + k, 5.0, "error" if k == 3 else "ok", "timeout: 60 s" if k == 3 else None),
               qid="A1", query_id="A1:s:%d" % k, purpose="measure", i=k, step="r10")
    rq.write(str(ad / "requests.parquet"), clock=Clock())
    (ad / "result.json").write_text(json.dumps({"step_order": ["r10"], "reading": {"best": {"step": "r10"}}}))
    g = gates.g07(str(ad), {"type": "sweep"}, {})
    assert g["status"] == "fail" and g["values"]["failed_total"] == 1
    assert g["values"]["failed"][0]["step"] == "r10" and g["values"]["failed"][0]["error_class"] == "timeout"


def _with_failure(monkeypatch):
    """The synthetic campaign of test_report_concise, with round 2's OS-OPT TC-SER-01 unit invalid on G-07 after one
    failed execution (its gates.json written before D-173: the report derives the rows from requests.parquet)."""
    orig = test_report_viz.unit

    def unit(run, name, res, status="done", typ="serial"):
        orig(run, name, res, status, typ)
        if name == "r2-TC-SER-01-os":
            top = json.loads((run / name / "manifest.json").read_text())
            top["attempts"][0].update(status="invalid", gates_failed=["G-07"])
            (run / name / "manifest.json").write_text(json.dumps(top))
            ad = serial_unit(run / name / "a1")
            (ad / "manifest.json").write_text(json.dumps({"type": "serial", "test": "TC-SER-01", "params": {}}))
            (ad / "gates.json").write_text(json.dumps([{"gate": "G-07", "status": "fail", "blocking": True,
                                                        "values": {"errors": 1, "rejected": 0}}]))
    monkeypatch.setattr(test_report_viz, "unit", unit)


def test_the_full_and_concise_reports_list_the_failed_execution(tmp_path, monkeypatch):
    _with_failure(monkeypatch)
    out = _build(tmp_path)
    full, page = (out / "index.html").read_text(), (out / "concise.html").read_text()
    doc = json.loads((out / "campaign-report.json").read_text())
    u = [x for x in doc["tests"]["gates"]["units"] if x.get("failed_executions")]
    assert [(x["round"], x["test"], x["system"]) for x in u] == [(2, "TC-SER-01", "os")]
    assert u[0]["failed_executions"]["failed"][0]["started_utc"] == "2026-11-20T14:01:18.147Z"
    anchor = "fx-r2-TC-SER-01-os-rs-b1"
    for html in (full, page):
        i = html.index('id="failed-executions"')
        sec = html[i:html.index("</table>", i)]
        cells = [re.sub(r"<[^>]+>", "", c) for c in re.findall(r"<td[^>]*>(.*?)</td>", sec)]
        assert cells == ["Q38", "hot", "15", "cli-b", "2026-11-20T14:01:18.147Z", "6,081", "error", "none",
                         "RemoteDisconnected", ERR.replace("'", "&#x27;"), "reused"]
    assert '(<a href="#%s">1 failed execution</a>)' % anchor in full and 'id="%s"' % anchor in full
    assert 'href="index.html#%s"' % anchor in page


def test_mission_control_names_the_failed_execution_in_the_unit_reason(tmp_path):
    ad = serial_unit(tmp_path / "a1")
    g = gates.g07(str(ad), {"type": "serial"}, {})
    bad = P.bad_gates([g])
    assert bad[0]["failed_total"] == 1 and bad[0]["failed_executions"][0]["query"] == "Q38"
    assert P.short_cause("invalid", None, bad, None) == (
        "invalid: gate G-07 Errors fail: 1 failed execution, first: Q38 hot #15 on cli-b at 2026-11-20T14:01:18.147Z, "
        "failed after 6,080.9 ms: connection RemoteDisconnected (Remote end closed connection without response); "
        "reused connection; no HTTP status")
    old = [{"gate": "G-07", "status": "fail", "title": "Errors", "values": {"errors": 1, "rejected": 0}}]
    assert P.short_cause("invalid", None, P.bad_gates(old), None) == "invalid: gate G-07 Errors fail"   # as before

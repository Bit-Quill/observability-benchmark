# SPDX-License-Identifier: Apache-2.0
"""TC-CAL-01 A/B/A cross-check on real engines (qualify/cal.py): each pass runs texts of its own (D-94), and curl
counts a non-2xx response as an error instead of timing it."""
import os
import stat
from types import SimpleNamespace

import pytest

from obench.qualify import cal


def test_passes_splits_unique_texts():
    t = ["q%d" % i for i in range(9)]
    assert cal.passes(t, 3) == (t[:3], t[3:6], t[6:9])
    assert cal.passes("x", 2) == (["x", "x"], ["x", "x"], ["x", "x"])
    with pytest.raises(ValueError):
        cal.passes(t[:8], 3)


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


def test_cross_check_runs_each_pass_on_its_own_texts(stub, monkeypatch, tmp_path):
    def fake_ch(env, http, host, sqls, db):
        _seen["curl"].append(list(sqls))
        return [2.0] * len(sqls), 0
    monkeypatch.setattr(cal, "curl_ch", fake_ch)
    texts = ["SELECT %d" % i for i in range(6)]
    r = cal.cal01({}, str(tmp_path), n_noop=0, n_cross=2, cross={"ch": [("Q1", texts)]})
    assert _seen["curl"] == [texts[:2], texts[4:]]
    assert _seen["drv"] == texts[2:4]
    assert r["cross"][0]["agree"] and r["pass"]


def test_cross_check_fails_when_curl_gets_errors(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(cal, "curl_os", lambda env, http, path, bodies: ([2.0] * len(bodies), 1))
    r = cal.cal01({}, str(tmp_path), n_noop=0, n_cross=2, cross={"os": [("Q1", "source=logs | head 1")]})
    assert r["cross"][0]["curl_errors"] == 2 and not r["cross"][0]["agree"] and not r["pass"]


def test_curl_times_only_2xx_responses(monkeypatch, tmp_path):
    fake = tmp_path / "curl"
    fake.write_text("#!/bin/sh\nprintf '200 0.002\\n400 0.001\\n'\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    bodies = cal._bodies(str(tmp_path), ["a", "b", "c"], ".sql")
    ms, bad = cal._curl(["url = \"https://h\""], bodies)
    assert ms == [2.0] and bad == 2          # one 400, one request with no answer


def test_ppl_search_queue_full_is_a_rejection():
    from obench.backends import ppl
    body = (b'{"error": {"reason": "There was internal problem at backend", "details": "rejected execution of '
            b'org.opensearch.common.util.concurrent.TimedRunnable@1 on QueueResizableOpenSearchThreadPoolExecutor'
            b'[name = n/search, queue capacity = 1000]"}, "status": 500}')
    assert ppl._fail(500, body, None, 0, 1).status == "rejected"
    assert ppl._fail(500, b'{"error": {"reason": "Invalid Query"}}', None, 0, 1).status == "error"


def test_rule_is_one_sided_a_faster_driver_agrees():
    # driver below both curl passes: agrees, the difference to the nearer curl median is recorded
    assert cal.agree([17.5] * 20, [20.0] * 20, [19.1] * 20)[0]
    assert cal.difference([17.5] * 20, [20.0] * 20, [19.1] * 20) == {"side": "faster", "driver_minus_curl_ms": -1.6}
    # driver above the slower curl pass: fails beyond max(5%, 1 ms), agrees within it
    assert not cal.agree([35.2] * 20, [33.3] * 20, [30.1] * 20)[0]
    assert cal.agree([34.9] * 20, [33.3] * 20, [30.1] * 20)[0]
    assert cal.difference([35.2] * 20, [33.3] * 20, [30.1] * 20) == {"side": "slower", "driver_minus_curl_ms": 1.9}
    assert cal.difference([31.0] * 20, [33.3] * 20, [30.1] * 20)["side"] == "between"
    # the plan's tolerance is applied (agree_pct, agree_ms)
    assert cal.agree([35.2] * 20, [33.3] * 20, [30.1] * 20, pct=0.06)[0]
    assert cal.agree([12.9] * 20, [10.0] * 20, None, pct=0.05, ms=3.0)[0]


def test_cross_check_records_driver_requests_and_the_difference(stub, monkeypatch, tmp_path):
    monkeypatch.setattr(cal, "curl_ch", lambda env, http, host, sqls, db: ([3.0] * len(sqls), 0))
    seen = []
    r = cal.cal01({}, str(tmp_path), n_noop=0, n_cross=2, cross={"ch": [("Q4", ["SELECT %d" % i for i in range(6)])]},
                  record=lambda qid, i, res: seen.append((qid, i, res.status)))
    c = r["cross"][0]
    assert seen == [("Q4", 0, "ok"), ("Q4", 1, "ok")]
    assert c["agree"] and c["side"] == "faster" and c["driver_minus_curl_ms"] == -1.0 and c["request_errors"] == 0
    assert r["request_errors"] == 0 and "one-sided" in r["rule"]


class _Rq:
    def __init__(self):
        self.rows = []

    def add(self, res, **kw):
        self.rows.append(dict(kw, status=res.status))


class _Noop:
    status = "ok"
    ok = True
    latency_ms = 2.0


def _cal_ctx(system="ch"):
    be = SimpleNamespace(system=system, lang="sql", noop=lambda: _Noop())
    return SimpleNamespace(params={"noops": 1, "cross_iters": 2, "agree_pct": 5, "agree_ms": 1}, backend=lambda: be,
                           rq=_Rq(), env={"kind": "aws"}, ad="/nonexistent", step=SimpleNamespace(queries=[]),
                           rctx=lambda: None, round=1, test_id="TC-CAL-01")


def test_calibrate_fails_when_cross_check_requests_fail(monkeypatch):
    """A cross-check whose requests failed compared nothing: the unit ends `error` (invalid), never done or warn, and
    its driver requests are in requests.parquet, where G-07 sees them."""
    from obench.drivers import calibrate

    def fake_cal01(env, ad, n_noop, n_cross, cross, agree_pct, agree_ms, record):
        assert (agree_pct, agree_ms) == (5.0, 1.0)
        bad = SimpleNamespace(status="error")
        record("Q1", 0, bad)
        record("Q1", 1, bad)
        return {"rule": "one-sided", "request_errors": 4, "cross": [
            {"query": "Q1", "agree": False, "errors": 2, "curl_errors": 2, "request_errors": 4}]}
    monkeypatch.setattr(cal, "cal01", fake_cal01)
    ctx = _cal_ctx()
    out = calibrate.run(ctx)
    assert out["status"] == "error" and out["cross_request_errors"] == 4
    assert out["error"] == "4 cross-check requests failed (Q1: driver 2, curl 2)"
    assert [r for r in ctx.rq.rows if r["purpose"] == "cal"] == [
        {"qid": "Q1", "query_id": "cal-Q1-0", "purpose": "cal", "i": 0, "status": "error"},
        {"qid": "Q1", "query_id": "cal-Q1-1", "purpose": "cal", "i": 1, "status": "error"}]


def test_calibrate_warns_only_on_disagreement_without_errors(monkeypatch):
    from obench.drivers import calibrate
    monkeypatch.setattr(cal, "cal01", lambda env, ad, **kw: {"rule": "one-sided", "request_errors": 0, "cross": [
        {"query": "Q1", "agree": False, "errors": 0, "curl_errors": 0, "request_errors": 0}]})
    assert calibrate.run(_cal_ctx())["status"] == "warn"
    monkeypatch.setattr(cal, "cal01", lambda env, ad, **kw: {"rule": "one-sided", "request_errors": 0, "cross": [
        {"query": "Q1", "agree": True, "errors": 0, "curl_errors": 0, "request_errors": 0}]})
    assert calibrate.run(_cal_ctx())["status"] == "ok"

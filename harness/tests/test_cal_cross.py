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

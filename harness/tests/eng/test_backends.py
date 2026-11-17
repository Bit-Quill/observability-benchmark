# SPDX-License-Identifier: Apache-2.0
import json

from obench.backends.chhttp import ChBackend, ch_result
from obench.backends.ppl import OsHttp, PplBackend, flatten_columns, os_result


def test_ppl_ok_and_flatten():
    body = json.dumps({"schema": [{"name": "c"}, {"name": "resource"}],
                       "datarows": [[3, {"attributes": {"service.name": "cart", "k8s": {"pod": "p1"}}}],
                                    [1, {"attributes": {"service.name": "ad"}}]], "total": 2, "size": 2}).encode()
    r = os_result(200, body, None, 10, 30)
    assert r.status == "ok" and r.n_rows == 2 and r.n_bytes == len(body) and r.t_end_ns - r.t_start_ns == 20
    assert r.columns == ["c", "resource.attributes.service.name", "resource.attributes.k8s.pod"]
    assert r.rows[1] == [1, "ad", None]
    assert os_result(200, body, None, 0, 1, capture=False).rows is None


def test_ppl_alias_used():
    body = json.dumps({"schema": [{"name": "count()", "alias": "n"}], "datarows": [[5]]}).encode()
    assert os_result(200, body, None, 0, 1).columns == ["n"]


def test_ppl_error_classes():
    assert os_result(429, b'{"error":"x"}', None, 0, 1).status == "rejected"
    assert os_result(500, b'{"error":{"type":"circuit_breaking_exception"}}', None, 0, 1).status == "rejected"
    r = os_result(400, b'{"error":{"reason":"SyntaxCheckException"}}', None, 0, 1)
    assert r.status == "error" and r.http_status == 400 and "SyntaxCheck" in r.error
    assert os_result(None, b"", "timeout: read", 0, 1).status == "timeout"
    assert os_result(None, b"", "connection: refused", 0, 1).status == "error"


def test_flatten_noop():
    assert flatten_columns(["a"], [[1]]) == (["a"], [[1]])


class FakeResp:
    def __init__(self, status, content, headers=None):
        self.status_code, self.content, self.headers = status, content, headers or {}


class FakeSession:
    def __init__(self, resp):
        self.resp, self.sent = resp, []

    def send(self, prep, timeout=None, verify=None):
        if hasattr(prep, "params"):       # an unprepared ClickHouse request (prepare_request above)
            prep = {"url": prep.url, "params": prep.params, "data": prep.data, "headers": prep.headers,
                    "verify": verify}
        self.sent.append(prep)
        return self.resp

    def prepare_request(self, req):
        return req

    def post(self, url, params=None, data=None, headers=None, timeout=None, verify=None):
        self.sent.append({"url": url, "params": params, "data": data, "headers": headers, "verify": verify})
        return self.resp


def test_ppl_backend_request_shape():
    s = FakeSession(FakeResp(200, b'{"schema":[{"name":"n"}],"datarows":[[1]]}'))
    http = OsHttp("vpc-x.us-west-2.es.amazonaws.com", "us-west-2", session=s, signer=lambda m, u, b, h: dict(h))
    b = PplBackend({}, http=http)
    r = b.execute("source=x | stats count() as n", timeout_s=5, query_id="q1")
    assert r.status == "ok" and r.rows == [[1]]
    p = s.sent[0]
    assert p.url == "https://vpc-x.us-west-2.es.amazonaws.com/_plugins/_ppl"
    assert json.loads(p.body) == {"query": "source=x | stats count() as n"}
    assert p.headers["Accept-Encoding"] == "identity" and p.headers["X-Opaque-Id"] == "q1"
    assert b.noop().status == "ok"


def test_ch_result_parsing():
    ok = json.dumps({"meta": [{"name": "n", "type": "UInt64"}], "data": [[7]], "rows": 1}).encode()
    r = ch_result(200, ok, {"X-ClickHouse-Query-Id": "abc"}, 0, 5, None)
    assert r.status == "ok" and r.rows == [[7]] and r.server_query_id == "abc"
    r = ch_result(500, b"Code: 159. DB::Exception: Timeout exceeded", {"X-ClickHouse-Exception-Code": "159"}, 0, 5,
                  None)
    assert r.status == "timeout"
    r = ch_result(200, b'{"meta":[{"name":"n"}],"data":[[1]\nCode: 241. DB::Exception: Memory limit', {}, 0, 5, None)
    assert r.status == "error" and r.error.startswith("stream:")
    assert ch_result(500, b"Code: 202. too many", {"X-ClickHouse-Exception-Code": "202"}, 0, 1, None).status == \
        "rejected"
    assert ch_result(None, b"", {}, 0, 1, "timeout: x").status == "timeout"


def test_ch_backend_params(env):
    env["ch"]["password"] = "pw"
    b = ChBackend(env)
    s = FakeSession(FakeResp(200, b'{"meta":[{"name":"x"}],"data":[[1]]}'))
    b.http.s = s
    r = b.execute("SELECT 1 AS x", timeout_s=2.5, query_id="q9")
    assert r.status == "ok"
    p = s.sent[0]
    assert p["params"]["database"] == "obench_r1" and p["params"]["max_execution_time"] == 3
    assert p["params"]["query_id"] == "q9" and p["headers"]["X-ClickHouse-Key"] == "pw"
    assert p["url"].startswith("https://ip-10-0-0-11.") and p["verify"] == "/opt/obench/tls/ca.pem"
    b.execute("SELECT 1 AS x", timeout_s=1, query_id="q10")
    assert s.sent[1]["url"].startswith("https://ip-10-0-0-12.")   # round robin

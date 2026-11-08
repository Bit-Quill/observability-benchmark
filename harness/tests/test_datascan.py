# SPDX-License-Identifier: Apache-2.0
"""obench.campaign.datascan over fake OpenSearch and ClickHouse answers."""
import json

from obench.campaign import datascan

KNOWN = ["123456789012"]


class _Os:
    def json(self, method, path, body=None, **k):
        if path.startswith("/_cat/indices"):
            return 200, [{"index": "obench-logs-r1"}, {"index": "obench-logs-q-s"}, {"index": ".kibana"}]
        if path.endswith("/_settings"):
            return 200, {path.split("/")[1]: {"settings": {"index": {"creation_date": "1767830400000"}}}}
        idx = path.split("/")[1]
        old = idx == "obench-logs-r1"
        if path.endswith("/_count"):
            if body:
                q = json.loads(body)
                assert q["query"]["bool"]["should"][0]["terms"]
                return 200, {"count": 7 if old else 0}
            return 200, {"count": 10}
        if path.endswith("/_search"):
            v = "123456789012" if old else datascan.PLACEHOLDER
            return 200, {"hits": {"hits": [{"_source": {"resource_attributes": {"cloud.account.id": v}}}] * 3}}
        raise AssertionError(path)


class _Ch:
    def post(self, sql, **k):
        if "system.columns" in sql:
            return 200, b"obench_r1\totel_logs\nobench_r1\totel_logs_local\nobench_q_s\totel_spans_local\n", {}, 0, 0, None
        if "obench_r1" in sql:
            return 200, b"100\t3\n", {}, 0, 0, None
        return 200, b"50\t0\n", {}, 0, 0, None


def test_scan_finds_old_targets(monkeypatch):
    import obench.backends.chhttp as chm
    import obench.backends.ppl as pplm
    monkeypatch.setattr(pplm, "os_http", lambda env: _Os())
    monkeypatch.setattr(chm, "ChHttp", lambda env: _Ch())
    r = datascan.scan({"ch": {"cluster": "obench"}}, KNOWN)
    assert r["os"]["obench-logs-r1"]["known_hits"] == 7 and r["os"]["obench-logs-r1"]["sample_bad"] == 3
    assert r["os"]["obench-logs-q-s"]["sample_bad"] == 0 and ".kibana" not in r["os"]
    assert r["ch"] == {"obench_r1.otel_logs_local": {"rows": 100, "bad": 3},
                       "obench_q_s.otel_spans_local": {"rows": 50, "bad": 0}}
    assert sorted(r["old"]) == ["obench-logs-r1", "obench_r1.otel_logs_local"] and not r["errors"]
    assert "123456789012" not in json.dumps(r)

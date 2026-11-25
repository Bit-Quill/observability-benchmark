# SPDX-License-Identifier: Apache-2.0
"""D-320: the Improved spans index (schemas/opensearch/improved/), its pipeline and the spans layout of a run."""
import json

from obench import osspans
from obench.loaders import os_bulk, prebuilt

ENV = {"os_attr_layout": "typed", "os_spans_layout": {"layout": "improved"}, "round": 1,
       "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                               "clickhouse_database": "obench_x"}}}


def test_file_as_given_except_names():
    b = osspans.body("obench-spans-x")
    st, mp = b["settings"], b["mappings"]
    assert st["index.default_pipeline"] == "obench-spans-x-improved" == osspans.pipeline_name("obench-spans-x")
    assert st["index.sort.field"] == ["service_name", "span_name", "timestamp"] and st["index.sort.order"] == ["asc"] * 3
    assert st["index.parquet.compression_type"] == "ZSTD" and st["index.parquet.compression_level"] == 3
    assert len(st["index.parquet.compression.field"]) == 20 and st["index.parquet.compression.value"] == ["ZSTD"] * 20
    assert st["index.queries.cache.enabled"] is False and st["index.requests.cache.enable"] is False
    p = mp["properties"]
    for f in ("span_id", "parent_span_id", "trace_state", "span_kind", "service_name", "status_code",
              "status_message", "scope_name", "scope_version"):
        assert p[f]["index"] is False, f
    assert "index" not in p["trace_id"] and "index" not in p["resource_attributes"]["properties"]["rum.sessionId"]
    assert p["span_name"]["index"] is False and p["span_name"]["fields"]["text"]["analyzer"] == "ch_split_non_alpha"
    assert p["events"]["properties"]["name"]["index"] is False
    for f in ("resource_attr_keys", "resource_attr_items", "span_attr_keys", "span_attr_items"):
        assert p[f] == {"type": "keyword", "ignore_above": 8191, "multi_value": True}
    assert mp["dynamic"] == "strict"


def test_pipeline_is_the_logs_attribute_script_with_the_spans_maps():
    from obench import oslayout
    p = osspans.pipeline_body("obench-spans-x")
    logs = oslayout.pipeline_body("obench-logs-x")["processors"][1]["script"]
    assert len(p["processors"]) == 1
    s = p["processors"][0]["script"]
    assert s["source"] == logs["source"] and s["lang"] == "painless"
    assert s["params"]["maps"] == [["", "resource_attributes", "resource_attr_keys", "resource_attr_items"],
                                   ["", "span_attributes", "span_attr_keys", "span_attr_items"]]


def test_attr_lists_nested_empty_missing():
    d = {"resource_attributes": {"service.name": "cart", "process.pid": 7, "a": {"b": True, "c": {"d": 1.5}}, "n": None},
         "span_attributes": {}}
    r = osspans.attr_lists(d)
    assert sorted(r["resource_attr_keys"]) == ["a.b", "a.c.d", "process.pid", "service.name"]
    assert sorted(r["resource_attr_items"]) == ["a.b=true", "a.c.d=1.5", "process.pid=7", "service.name=cart"]
    assert "span_attr_keys" not in r and "span_attr_items" not in r        # an empty map writes nothing
    assert osspans.attr_lists({"trace_id": "t"}) == {}                      # missing maps write nothing


def test_index_body_and_default_layout():
    b = os_bulk.index_body(ENV, "spans")
    assert b["settings"]["index.default_pipeline"] == "obench-spans-x-improved"
    cur = os_bulk.index_body(dict(ENV, os_spans_layout={}), "spans")
    assert "index.default_pipeline" not in cur["settings"] and "resource_attr_keys" not in cur["mappings"]["properties"]
    assert osspans.of({}) == "current" and osspans.label(ENV) == "logs: single, spans: improved"
    assert osspans.label({"os_logs_layout": {"layout": "daily", "name": "obench-logs-x"}}) == \
        "logs: ch-exact daily, spans: current"


def test_code_hash_unchanged():
    assert prebuilt.code_hash().startswith("04e1918f07b93d51")


class FakeOs:
    endpoint = "fake"

    def __init__(self):
        self.calls, self.indices, self.pipelines = [], {}, {}

    def json(self, m, p, b=None, timeout_s=None, **k):
        self.calls.append((m, p))
        if p.startswith("/_ingest/pipeline/"):
            n = p.split("/")[3]
            if m == "PUT":
                self.pipelines[n] = b
                return 200, {"acknowledged": True}
            if m == "DELETE":
                return (200, {}) if self.pipelines.pop(n, None) else (404, {})
            return (200, {n: self.pipelines[n]}) if n in self.pipelines else (404, {})
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            assert osspans.pipeline_name(ix) in self.pipelines, "the pipeline must exist before its index"
            self.indices[ix] = b
            return 200, {"acknowledged": True}
        if m == "DELETE":
            self.indices.pop(ix, None)
            return 200, {}
        if m == "GET" and "_settings" in p:
            from obench.ossettings import _flat
            return 200, {ix: {"settings": {("index." + k if not k.startswith("index.") else k): v
                                            for k, v in _flat(self.indices[ix]["settings"]).items()}}}
        return 404, {}


def test_ensure_drop_and_settings_check(monkeypatch):
    o = FakeOs()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    rec = os_bulk.OsLoader().ensure_index(ENV, "spans")
    assert rec["created"] and o.calls.index(("PUT", "/_ingest/pipeline/obench-spans-x-improved")) < \
        o.calls.index(("PUT", "/obench-spans-x"))
    chk = os_bulk.settings_check(ENV, {"spans": "obench-spans-x"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    o.pipelines["obench-spans-x-improved"] = {"processors": []}
    chk = os_bulk.settings_check(ENV, {"spans": "obench-spans-x"}, o)
    assert not chk["ok"] and chk["indices"]["obench-spans-x"]["diff"][-1]["live"] == "differs"
    out = os_bulk.OsLoader().drop(ENV, "spans")
    assert out["pipeline"] == 200 and not o.pipelines and not o.indices


def test_spans_name_of_the_layout():
    from obench.env import names
    e = dict(ENV, os_spans_layout={"layout": "improved", "name": "obench-spans-i1"})
    assert names(e)["os_spans"] == "obench-spans-i1" and names(ENV)["os_spans"] == "obench-spans-x"
    assert names(e, load="r1")["os_spans"] != "obench-spans-i1"          # another load's names are its own
    assert osspans.spans_name(dict(e, os_spans_layout={"name": "obench-spans-i1"})) is None   # current: no name
    import pytest
    with pytest.raises(ValueError):
        osspans.spans_name(dict(e, os_spans_layout={"layout": "improved", "name": "Bad Name"}))

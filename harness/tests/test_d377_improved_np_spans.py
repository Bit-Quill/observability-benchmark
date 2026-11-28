# SPDX-License-Identifier: Apache-2.0
"""D-377: the improved-np spans layout (the Improved spans index with no ingest pipeline; D-404: http.route listed with
index: false)."""
import copy
import json
from pathlib import Path

from obench import osspans
from obench.loaders import os_bulk

REPO = Path(__file__).resolve().parents[2]
IMP = REPO / "schemas" / "opensearch" / "improved"
NP = {"os_attr_layout": "typed", "os_spans_layout": {"layout": "improved-np", "name": "obench-spans-i1"}, "round": 1,
      "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                              "clickhouse_database": "obench_x"}}}
IMP_ENV = dict(NP, os_spans_layout={"layout": "improved", "name": "obench-spans-i1"})


def test_np_file_is_the_improved_file_without_the_pipeline_and_with_the_route_unindexed():
    a = json.loads((IMP / "obench-spans-improved-index.json").read_text())
    b = json.loads((IMP / "obench-spans-improved-np-index.json").read_text())
    sa = b["mappings"]["properties"]["span_attributes"]["properties"]
    assert sa.pop("http.route") == {"type": "keyword", "ignore_above": 8191, "index": False}      # D-404
    # no span_name.text, rum.sessionId not indexed
    pa = a["mappings"]["properties"]
    assert pa["span_name"].pop("fields") == {"text": {"type": "text", "analyzer": "ch_split_non_alpha", "norms": False}}
    rum = pa["resource_attributes"]["properties"]["rum.sessionId"]
    assert "index" not in rum
    rum["index"] = False
    assert b["mappings"] == a["mappings"]
    assert "index.default_pipeline" not in b["settings"]
    assert dict(b["settings"], **{"index.default_pipeline": "{spans}-improved"}) == a["settings"]


def test_layout_names_and_predicates():
    assert osspans.of(NP) == "improved-np" and osspans.is_improved(NP) and not osspans.has_pipeline(NP)
    assert osspans.is_improved(IMP_ENV) and osspans.has_pipeline(IMP_ENV)
    assert not osspans.is_improved({}) and not osspans.has_pipeline({})
    assert osspans.spans_name(NP) == "obench-spans-i1"
    assert osspans.label(NP) == "logs: single, spans: improved, no pipeline"
    from obench.env import names
    assert names(NP)["os_spans"] == "obench-spans-i1"


def test_index_body_has_no_pipeline_and_keeps_the_caches_policy():
    b = os_bulk.index_body(dict(NP, os_index_caches="off"), "spans")
    assert "index.default_pipeline" not in b["settings"]
    assert b["settings"]["index.queries.cache.enabled"] is False and b["settings"]["index.requests.cache.enable"] is False
    assert b["settings"]["index.parquet.compression_type"] == "ZSTD"
    assert b["mappings"]["properties"]["span_attributes"]["properties"]["http.route"] == {
        "type": "keyword", "ignore_above": 8191, "index": False}                                      # D-404
    imp = os_bulk.index_body(dict(IMP_ENV, os_index_caches="off"), "spans")
    assert imp["settings"]["index.default_pipeline"] == "obench-spans-i1-improved"


class FakeOs:
    endpoint = "fake"

    def __init__(self):
        self.calls, self.indices = [], {}

    def json(self, m, p, b=None, timeout_s=None, **k):
        self.calls.append((m, p))
        if p.startswith("/_ingest/pipeline/"):
            raise AssertionError("improved-np must not touch an ingest pipeline: %s %s" % (m, p))
        ix = p.strip("/").split("/")[0].split("?")[0]
        if m == "HEAD":
            return (200 if ix in self.indices else 404), None
        if m == "PUT":
            self.indices[ix] = b
            return 200, {"acknowledged": True}
        if m == "DELETE":
            self.indices.pop(ix, None)
            return 200, {}
        if m == "GET" and "_settings" in p:
            from obench.ossettings import _flat
            return 200, {ix: {"settings": {("index." + k if not k.startswith("index.") else k): v
                                            for k, v in _flat(self.indices[ix]["settings"]).items()}}}
        if m == "GET" and "_mapping" in p:
            return 200, {ix: {"mappings": self.indices[ix]["mappings"]}}
        return 404, {}


def test_loader_creates_checks_and_drops_without_a_pipeline(monkeypatch):
    o = FakeOs()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    rec = os_bulk.OsLoader().ensure_index(NP, "spans")
    assert rec["created"] and ("PUT", "/obench-spans-i1") in o.calls
    assert "index.default_pipeline" not in o.indices["obench-spans-i1"]["settings"]
    chk = os_bulk.settings_check(NP, {"spans": "obench-spans-i1"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    g22 = os_bulk.mapping_check(NP, {"spans": "obench-spans-i1"}, o)
    assert g22["status"] == "pass", g22["detail"]
    out = os_bulk.OsLoader().drop(NP, "spans")
    assert "pipeline" not in out and not o.indices


def test_reports_name_the_layout_the_empty_arrays_and_the_route(tmp_path):
    from obench.report import chexact, concise, logslayout
    rows = dict((r[2], r) for r in chexact.spans_rows("improved-np"))
    for f in ("resource_attr_keys", "resource_attr_items", "span_attr_keys", "span_attr_items"):
        assert rows[f][3].endswith("empty: the layout runs no ingest pipeline (D-377)") and rows[f][4].startswith("differs")
    assert "span_attributes.http.route" not in rows        # D-404: in the "other keys" row, as on improved
    assert rows["span_name"][3].endswith("no text sub-field") and rows["span_name"][4].startswith("differs")
    assert rows["resource_attributes.rum.sessionId"][3] == "keyword, index: false"
    assert chexact.spans_rows("improved") == chexact.SPANS_ROWS
    assert len(chexact.spans_rows("improved-np")) == len(chexact.SPANS_ROWS)
    assert "is not indexed (D-404)" in osspans.NP_FAIRNESS
    assert "with no ingest pipeline (D-377)" in chexact.spans_html(layout="improved-np")
    assert "with no ingest pipeline" not in chexact.spans_html()
    env = {"os_logs_layout": {"layout": "ch-exact-np", "name": "obench-logs-r1"}, "os_spans_layout": NP["os_spans_layout"]}
    (tmp_path / "env.json").write_text(json.dumps(env))
    r = logslayout.run_record(str(tmp_path))
    assert r["spans_layout"] == "improved-np" and r["label"] == "logs: ch-exact single, no pipeline, spans: improved, no pipeline"
    for c in (False, True):
        h = logslayout.html({"run": r}, concise=c)
        assert "the Improved spans index with no ingest pipeline (D-377)" in h
    files = concise.os_schema_files([str(tmp_path)])
    assert files["spans"] == "improved/obench-spans-improved-np-index.json"


def test_query_texts_do_not_read_the_arrays():
    from obench import catalog
    cat = catalog.load()
    for q in cat.queries.values():
        t = q.text("os", "ppl") or ""
        assert "span_attr_" not in t and "resource_attr_" not in t, q.id

# SPDX-License-Identifier: Apache-2.0
"""D-367: the ch-exact logs layout in one index (schemas/opensearch/chexact/): its index file and pipeline, the logs
name, the PPL forms of the ch-exact mapping, the loader's create, drop and reuse checks, and both report views."""
import copy
import json
from pathlib import Path

import pytest

from obench import catalog, oslayout, osspans
from obench.loaders import os_bulk, prebuilt

REPO = Path(__file__).resolve().parents[2]
CHX = REPO / "schemas" / "opensearch" / "chexact"
DAILY = REPO / "schemas" / "opensearch" / "daily"
ENV = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "ch-exact", "name": "obench-logs-r1"}, "round": 1,
       "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                               "clickhouse_database": "obench_x"}}}
WHOLE_ROWS = ["Q3", "Q6", "Q27", "Q33", "Q39"]


def _tpl():
    return json.loads((DAILY / "obench-logs-ch-exact-template.json").read_text())["template"]


def test_index_file_is_the_daily_template_in_one_index():
    b = json.loads((CHX / "obench-logs-chexact-index.json").read_text())
    st, t = b["settings"], _tpl()
    assert st["index.sort.field"] == ["@timestamp", "service_name"] and st["index.sort.order"] == ["asc", "asc"]
    assert st["index.default_pipeline"] == "{logs}-attrs"
    assert st["index.queries.cache.enabled"] is False and st["index.requests.cache.enable"] is False
    same = ("index.number_of_shards", "index.number_of_replicas", "index.codec", "index.pluggable.dataformat",
            "index.pluggable.dataformat.enabled", "index.composite.primary_data_format",
            "index.composite.secondary_data_formats", "analysis", "index.parquet.compression_type",
            "index.parquet.compression_level", "index.parquet.compression.field", "index.parquet.compression.value")
    for k in same:
        assert st[k] == t["settings"][k], k
    assert st["index.number_of_shards"] == 6 and st["index.number_of_replicas"] == 0
    assert len(st["index.parquet.compression.field"]) == 100 == len(st["index.parquet.compression.value"])
    assert "ts_bucket_5m" not in st["index.parquet.compression.field"]
    assert set(st) == set(same) | {"index.sort.field", "index.sort.order", "index.default_pipeline",
                                   "index.queries.cache.enabled", "index.requests.cache.enable"}


def test_mapping_is_the_ch_exact_one_with_severity_indexed_and_no_bucket():
    m = json.loads((CHX / "obench-logs-chexact-index.json").read_text())["mappings"]
    want = copy.deepcopy(_tpl()["mappings"])
    assert want["properties"]["severity"]["properties"]["text"]["index"] is False
    del want["properties"]["ts_bucket_5m"]
    want["properties"]["severity"]["properties"]["text"]["index"] = True
    assert m == want
    assert "ts_bucket_5m" not in m["properties"]
    for f in oslayout.ATTR_FIELDS:
        assert m["properties"][f] == {"type": "keyword", "ignore_above": 8191, "multi_value": True}


def test_pipeline_is_the_daily_attribute_script_alone():
    p = oslayout.chexact_pipeline_body("obench-logs-r1")
    d = oslayout.pipeline_body("obench-logs-r1")
    assert p["processors"] == [d["processors"][1]]
    txt = json.dumps(p)
    assert "date_index_name" not in txt and "ts_bucket_5m" not in txt
    assert oslayout.chexact_pipeline_name("obench-logs-r1") == "obench-logs-r1-attrs"
    assert oslayout.chexact_body("obench-logs-r1")["settings"]["index.default_pipeline"] == "obench-logs-r1-attrs"


def test_names_and_labels():
    from obench.context import targets_for
    from obench.env import names
    assert oslayout.of(ENV) == "ch-exact" and oslayout.logs_name(ENV) is None
    assert oslayout.index_name(ENV) == oslayout.name_of(ENV) == "obench-logs-r1"
    assert names(ENV)["os_logs"] == "obench-logs-r1" and names(ENV)["os_spans"] == "obench-spans-x"
    t = targets_for(ENV, 1)
    assert t["os_logs"] == "obench-logs-r1" and t["os_logs_layout"] == "ch-exact"
    daily = dict(ENV, os_logs_layout={"layout": "daily", "name": "obench-logs-d1"})
    assert oslayout.name_of(daily) == oslayout.logs_name(daily) == "obench-logs-d1" and not oslayout.index_name(daily)
    assert oslayout.name_of({}) is None and targets_for({"run_id": "x"}, 1).get("os_logs_layout") is None
    with pytest.raises(ValueError, match="ch-exact logs layout needs"):
        oslayout.name_of(dict(ENV, os_logs_layout={"layout": "ch-exact"}))
    assert osspans.label(ENV) == "logs: ch-exact single, spans: current"


def test_index_body_and_caches_policy():
    b = os_bulk.index_body(dict(ENV, os_index_caches="off"), "logs")
    assert b["settings"]["index.default_pipeline"] == "obench-logs-r1-attrs"
    assert b["settings"]["index.sort.field"] == ["@timestamp", "service_name"]
    assert b["mappings"]["properties"]["severity"]["properties"]["text"]["index"] is True
    single = os_bulk.index_body(dict(ENV, os_logs_layout={}), "logs")
    assert "index.default_pipeline" not in single["settings"] and "resource_attr_keys" not in \
        single["mappings"]["properties"]


def test_query_forms():
    cat = catalog.load(str(REPO / "queries" / "catalog"))
    changed = {}
    for qid, q in cat.queries.items():
        t = q.text("os", "ppl")
        if not t:
            continue
        t = t.strip()
        got = oslayout.layout_text(t, "${os_logs}", "ch-exact")
        assert "ts_bucket_5m" not in got, qid            # no bucket field and no newest-N sort on this layout
        if got != t:
            changed[qid] = got
    assert sorted(changed, key=lambda x: int(x[1:])) == sorted(WHOLE_ROWS + ["Q35"], key=lambda x: int(x[1:]))
    for qid in WHOLE_ROWS:
        assert changed[qid].endswith(" | fields - " + ", ".join(oslayout.ATTR_FIELDS)), qid
    assert "where like(resource.attributes.`cloud.region`, 'us-east-%')" in changed["Q35"]
    from obench.report.textcheck import layout_template
    for qid, q in cat.queries.items():
        t = q.text("os", "ppl")
        if t:
            assert layout_template(t, "ch-exact") == oslayout.layout_text(t.strip(), "${os_logs}", "ch-exact")


def test_render_gives_the_ch_exact_form():
    import re
    from obench import render
    cat = catalog.load(str(REPO / "queries" / "catalog"))
    lit = {"os_logs": "obench-logs-r1", "os_logs_layout": "ch-exact"}
    for qid, want in (("Q6", " | fields - " + ", ".join(oslayout.ATTR_FIELDS)), ("Q35", "where like(")):
        q = cat.queries[qid]
        for _ in range(20):                  # fill every placeholder the text and its macros name
            try:
                out = render.render(q, "os", "ppl", lit)
                break
            except render.RenderError as e:
                lit[re.search(r"\$\{(\w+)\}", str(e)).group(1)] = "x"
        assert want in out and "ts_bucket_5m" not in out, (qid, out)
    cat_form = render.render(cat.queries["Q6"], "os", "ppl", dict(lit, os_logs_layout="catalog"))
    assert "fields -" not in cat_form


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
            assert oslayout.chexact_pipeline_name(ix) in self.pipelines, "the pipeline must exist before its index"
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


def test_ensure_drop_reuse_and_mapping_checks(monkeypatch):
    o = FakeOs()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    rec = os_bulk.OsLoader().ensure_index(ENV, "logs")
    assert rec["created"] and o.calls.index(("PUT", "/_ingest/pipeline/obench-logs-r1-attrs")) < \
        o.calls.index(("PUT", "/obench-logs-r1"))
    assert not [c for c in o.calls if "_index_template" in c[1] or "-write" in c[1]]     # no daily objects
    chk = os_bulk.settings_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    g22 = os_bulk.mapping_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert g22["status"] == "pass", g22["detail"]
    o.pipelines["obench-logs-r1-attrs"] = {"processors": []}
    chk = os_bulk.settings_check(ENV, {"logs": "obench-logs-r1"}, o)
    assert not chk["ok"] and chk["indices"]["obench-logs-r1"]["diff"][-1]["live"] == "differs"
    out = os_bulk.OsLoader().drop(ENV, "logs")
    assert out["pipeline"] == 200 and not o.pipelines and not o.indices


def test_report_rows_and_texts():
    from obench.report import chexact
    keys = [r[0] for r in chexact.ROWS]
    assert set(chexact.SINGLE_ROWS) <= set(keys) and len(chexact.rows("ch-exact")) == len(chexact.ROWS)
    sev = dict((r[0], r) for r in chexact.rows("ch-exact"))["SeverityText, SeverityNumber"]
    assert sev[3].startswith("keyword, indexed") and sev[4].startswith("differs")
    assert chexact.rows("daily") == chexact.ROWS
    assert "the daily layout's ch-exact mapping" in chexact.html()
    assert "one logs index (D-367)" in chexact.html(layout="ch-exact")
    for t in (oslayout.CHX_FAIRNESS, oslayout.CHX_SEARCH_TEXT, oslayout.CHX_HELPERS_TEXT):
        assert t and "ts_bucket_5m" not in t
    assert "severity.text" in oslayout.CHX_FAIRNESS and "SeverityText" in oslayout.CHX_FAIRNESS


def test_logs_layout_section_of_a_ch_exact_run(tmp_path):
    from obench.report import logslayout
    (tmp_path / "env.json").write_text(json.dumps({"os_logs_layout": ENV["os_logs_layout"],
                                                   "os_spans_layout": {"layout": "improved"}}))
    u = tmp_path / "r1-TC-ING-01-os" / "a1"
    u.mkdir(parents=True)
    (u / "os-indices.json").write_text(json.dumps({"indices": {"obench-logs-r1": {
        "docs": 1000, "store_bytes": 123456789, "primaries": 6,
        "settings": {"sort": {"field": ["@timestamp", "service_name"], "order": ["asc", "asc"]}}}}}))
    r = logslayout.run_record(str(tmp_path))
    assert r["layout"] == "ch-exact" and r["objects"] == {"index": "obench-logs-r1",
                                                          "pipeline": "obench-logs-r1-attrs"}
    assert r["label"] == "logs: ch-exact single, spans: improved"
    for concise in (False, True):
        h = logslayout.html({"run": r}, concise=concise)
        assert "one ch-exact index" in h and "obench-logs-r1-attrs" in h and "@timestamp asc, service_name asc" in h
        assert "severity.text is indexed on OpenSearch only" in h and "day indices" not in h


def test_template_diff_of_the_ch_exact_index():
    from obench.report.envinfo import template_diff
    b = oslayout.chexact_body("obench-logs-r1")
    live = {"settings": copy.deepcopy(b["settings"]), "mapping": copy.deepcopy(b["mappings"])}
    td = template_diff("obench-logs-r1", live, str(REPO), "typed", None, ENV["os_logs_layout"])
    assert td["template"] == "chexact/obench-logs-chexact-index.json"
    assert not td["settings_changed"] and not td["mapping_diff"]

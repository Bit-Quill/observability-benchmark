# SPDX-License-Identifier: Apache-2.0
"""D-375: the ch-exact-np logs layout (the ch-exact index with no ingest pipeline and the session id not indexed; D-404:
the service name attribute index: false, as in the ch-exact file)."""
import copy
import json
from pathlib import Path

from obench import catalog, oslayout
from obench.loaders import os_bulk

REPO = Path(__file__).resolve().parents[2]
CHX = REPO / "schemas" / "opensearch" / "chexact"
NP = {"os_attr_layout": "typed", "os_logs_layout": {"layout": "ch-exact-np", "name": "obench-logs-r1"}, "round": 1,
      "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                              "clickhouse_database": "obench_x"}}}
CHX_ENV = dict(NP, os_logs_layout={"layout": "ch-exact", "name": "obench-logs-r1"})


def test_np_file_is_the_ch_exact_file_without_the_pipeline_and_with_session_id_unindexed():
    a = json.loads((CHX / "obench-logs-chexact-index.json").read_text())
    b = json.loads((CHX / "obench-logs-chexact-np-index.json").read_text())
    # session.id not indexed; D-404: service.name index: false in both files
    ra = a["mappings"]["properties"]["resource"]["properties"]["attributes"]["properties"]
    rb = b["mappings"]["properties"]["resource"]["properties"]["attributes"]["properties"]
    la = a["mappings"]["properties"]["attributes"]["properties"]
    assert ra["service.name"]["index"] is False and rb["service.name"]["index"] is False
    assert "index" not in la["session.id"]
    la["session.id"]["index"] = False
    assert b["mappings"] == a["mappings"]
    assert "index.default_pipeline" not in b["settings"]
    assert dict(b["settings"], **{"index.default_pipeline": "{logs}-attrs"}) == a["settings"]


def test_layout_names_and_predicates():
    assert oslayout.of(NP) == "ch-exact-np" and oslayout.is_chexact(NP) and not oslayout.has_attr_pipeline(NP)
    assert oslayout.is_chexact(CHX_ENV) and oslayout.has_attr_pipeline(CHX_ENV)
    assert oslayout.index_name(NP) == "obench-logs-r1" and oslayout.name_of(NP) == "obench-logs-r1"
    assert oslayout.logs_name(NP) is None
    from obench import osspans
    assert osspans.label(dict(NP, os_spans_layout={"layout": "improved"})).startswith(
        "logs: ch-exact single, no pipeline")


def test_index_body_has_no_pipeline_and_keeps_the_caches_policy():
    b = os_bulk.index_body(dict(NP, os_index_caches="off"), "logs")
    assert "index.default_pipeline" not in b["settings"]
    assert b["settings"]["index.queries.cache.enabled"] is False and b["settings"]["index.requests.cache.enable"] is False
    assert b["settings"]["index.parquet.compression_type"] == "ZSTD"
    assert b["mappings"] == oslayout.chexact_body("obench-logs-r1", "ch-exact-np")["mappings"]
    assert b["mappings"] != os_bulk.index_body(dict(CHX_ENV, os_index_caches="off"), "logs")["mappings"]


def test_query_forms_are_the_ch_exact_ones():
    cat = catalog.load()
    for q in ("Q3", "Q6", "Q35", "Q2", "Q7"):
        t = cat.queries[q].text("os", "ppl").strip()
        assert oslayout.layout_text(t, "${os_logs}", "ch-exact-np") == oslayout.layout_text(t, "${os_logs}", "ch-exact")
    from obench.report.textcheck import layout_template
    t = cat.queries["Q35"].text("os", "ppl")
    assert layout_template(t, "ch-exact-np") == layout_template(t, "ch-exact")


class FakeOs:
    endpoint = "fake"

    def __init__(self):
        self.calls, self.indices, self.pipelines = [], {}, {}

    def json(self, m, p, b=None, timeout_s=None, **k):
        self.calls.append((m, p))
        if p.startswith("/_ingest/pipeline/"):
            raise AssertionError("ch-exact-np must not touch an ingest pipeline: %s %s" % (m, p))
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
    rec = os_bulk.OsLoader().ensure_index(NP, "logs")
    assert rec["created"] and ("PUT", "/obench-logs-r1") in o.calls
    assert "index.default_pipeline" not in o.indices["obench-logs-r1"]["settings"]
    chk = os_bulk.settings_check(NP, {"logs": "obench-logs-r1"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    g22 = os_bulk.mapping_check(NP, {"logs": "obench-logs-r1"}, o)
    assert g22["status"] == "pass", g22["detail"]
    out = os_bulk.OsLoader().drop(NP, "logs")
    assert "pipeline" not in out and not o.indices


def test_reports_name_the_layout_and_the_empty_arrays(tmp_path):
    from obench.report import chexact, concise, logslayout
    rows = dict((r[2], r) for r in chexact.rows("ch-exact-np"))
    for f in ("resource_attr_keys", "resource_attr_items", "log_attr_keys", "log_attr_items", "scope_attr_keys",
              "scope_attr_items"):
        assert rows[f][3].endswith("empty: the layout runs no ingest pipeline (D-375)") and rows[f][4].startswith("differs")
    assert dict((r[2], r) for r in chexact.rows("ch-exact"))["resource_attr_keys"][4] == "same"
    assert rows["attributes.session.id"][3] == "keyword, index: false" and rows["attributes.session.id"][4].startswith("differs")
    assert "resource.attributes.service.name" not in rows                 # D-404: as on ch-exact, no row of its own
    assert len(chexact.rows("ch-exact-np")) == len(chexact.rows("ch-exact"))
    assert "is not indexed either (D-404)" in oslayout.NP_FAIRNESS
    assert "no ingest pipeline (D-375)" in chexact.html(layout="ch-exact-np")
    (tmp_path / "env.json").write_text(json.dumps({"os_logs_layout": NP["os_logs_layout"],
                                                   "os_spans_layout": {"layout": "improved"}}))
    r = logslayout.run_record(str(tmp_path))
    assert r["layout"] == "ch-exact-np" and r["objects"] == {"index": "obench-logs-r1", "pipeline": None}
    assert oslayout.NP_FAIRNESS in r["fairness"] and oslayout.CHX_PIPELINE_TEXT not in r["fairness"]
    assert oslayout.CHX_GEOMETRY_TEXT in r["fairness"] and oslayout.CHX_PIPELINE_COST not in r["fairness"]
    assert oslayout.CHX_LAYOUT_TEXT not in r["fairness"]                      # D-393: no blanket index claim
    assert "the fields ClickStack's otel_logs table indexes are indexed" not in r["fairness"]
    for c in (False, True):
        h = logslayout.html({"run": r}, concise=c)
        assert "one ch-exact-np index" in h and "with no ingest pipeline (D-375)" in h
        assert "obench-logs-chexact-np-index.json" in h and "-attrs" not in h
        assert "the arrays are in OS-OPT's storage" not in h and "pipeline that fills" not in h
    assert concise.os_schema_files([str(tmp_path)])["logs"] == "chexact/obench-logs-chexact-np-index.json"


def test_template_diff_of_the_np_index():
    from obench.report.envinfo import template_diff
    b = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    live = {"settings": copy.deepcopy(b["settings"]), "mapping": copy.deepcopy(b["mappings"])}
    td = template_diff("obench-logs-r1", live, str(REPO), "typed", None, NP["os_logs_layout"])
    assert td["template"] == "chexact/obench-logs-chexact-np-index.json"
    assert not td["settings_changed"] and not td["mapping_diff"]

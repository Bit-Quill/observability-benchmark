# SPDX-License-Identifier: Apache-2.0
"""D-371: G-22 reads a field's `index: true` that the live `_mapping` leaves out (OpenSearch's default) as equal to the
schema file. D-372: G-19 counts a trivial count read from a text index alone (`ReadFromTextIndexCount`) as using it."""
import copy
from types import SimpleNamespace

from obench import catalog, oscomposite, oslayout, osmapping, textidx


def _live_of(body: dict) -> dict:
    """The live mappings OpenSearch returns for an index created from `body`: `index: true` left out (its default)."""
    live = copy.deepcopy(body["mappings"])
    for node in osmapping.node_map(live["properties"]).values():
        if str(node.get("index")).lower() == "true":
            node.pop("index")
    return live


def test_chexact_file_sets_index_true_on_severity_text():
    b = oslayout.chexact_body("obench-logs-r1")
    sev = osmapping.node_map(b["mappings"]["properties"])["severity.text"]
    assert sev["type"] == "keyword" and sev["index"] is True


def test_index_true_left_out_live_passes_g22():
    b = oslayout.chexact_body("obench-logs-r1")
    live = _live_of(b)
    assert "index" not in osmapping.node_map(live["properties"])["severity.text"]
    raw = osmapping.check(b, live, None)
    assert any("severity.text: index is None live, True in its rule" in p for p in raw["problems"])
    for composite in (False, True):
        r = oscomposite.check(b, live, None, composite=composite)
        assert r["problems"] == [] and r["defaults"] == ["severity.text"], r["problems"][:3]
    assert "index" not in osmapping.node_map(live["properties"])["severity.text"]      # the live copy is untouched


def test_index_false_live_still_fails_g22():
    b = oslayout.chexact_body("obench-logs-r1")
    live = _live_of(b)
    osmapping.node_map(live["properties"])["severity.text"]["index"] = False
    r = oscomposite.check(b, live, None, composite=True)
    assert any("severity.text" in p and "index" in p for p in r["problems"]) and r["defaults"] == []


def test_file_index_false_is_compared_as_before():
    b = oslayout.chexact_body("obench-logs-r1")
    live = _live_of(b)
    off = [p for p, n in osmapping.node_map(b["mappings"]["properties"]).items() if n.get("index") is False]
    assert off, "the ch-exact file keeps index: false on its attribute keywords"
    osmapping.node_map(live["properties"])[off[0]].pop("index")
    r = oscomposite.check(b, live, None, composite=True)
    assert any(off[0] in p for p in r["problems"]) and off[0] not in r["defaults"]


COUNT = ('Expression ((Project names + Projection))\n'
         '└──ReadFromTextIndexCount (Trivial count from text index (idx_trace_id, token = "37c440512f0ed3564d61855d1f5235cb"))')
DIRECT = 'Prewhere filter column: __text_index_idx_trace_id_equals_78016c4570261edc15018f5c148093a3 (removed)'


def test_uses_index_forms():
    assert textidx.uses_index(COUNT, "idx_trace_id") and textidx.uses_index(DIRECT, "idx_trace_id")
    assert not textidx.uses_index(COUNT, "idx_span_id") and not textidx.uses_index(COUNT, "idx_trace")
    assert not textidx.uses_index("ReadFromMergeTree (w2_logs_local)", "idx_trace_id")
    assert textidx.uses_index("__text_index_idx_lower_body_hint_abc", textidx.INDEX)       # W1 unchanged


def test_g19_w2_count_plan_passes():
    cat = catalog.load_for("w2")

    class Be:
        def explain(self, sql, options=""):
            ix = textidx.indexes_of(sql, "w2")[0]
            plan = COUNT.replace("idx_trace_id", ix)
            return SimpleNamespace(status="ok", rows=[[ln] for ln in plan.splitlines()], error=None)

    pools = SimpleNamespace(lists=lambda p: {"hot": ["v1", "v2"]})
    rc = SimpleNamespace(pools=pools)
    orig = textidx.render.literals
    try:
        textidx.render.literals = lambda q, r, i, purpose, rc: {"window": "all", "t0": "2026-01-01 00:00:00",
                                                                 "t1": "2026-01-09 00:00:00"}
        doc = textidx.check(Be(), cat, ["W01", "W04", "W08"], rc, system="cs")
    finally:
        textidx.render.literals = orig
    assert doc["status"] == "pass", doc["detail"]
    assert {r["query"] for r in doc["checked"]} == {"W01", "W04", "W08"} and all(r["used"] for r in doc["checked"])
    assert all(any("ReadFromTextIndexCount" in ln for ln in r["index_lines"]) for r in doc["checked"])

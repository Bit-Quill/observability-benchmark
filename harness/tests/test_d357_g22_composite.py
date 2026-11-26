# SPDX-License-Identifier: Apache-2.0
"""D-357: G-22 accepts the `store: true` that the composite data format adds to text fields, records it, and shows
it in both report views; every other mapping difference still fails."""
from __future__ import annotations

import copy
import inspect
import json

from obench import gates, oscomposite, osspans
from obench.loaders import os_bulk


def _body():
    """A small schema file body: a keyword with a text multi-field, a top-level text field, a keyword with a keyword
    multi-field."""
    return {"mappings": {"dynamic": "strict", "properties": {
        "span_name": {"type": "keyword", "ignore_above": 8191,
                      "fields": {"text": {"type": "text", "analyzer": "ch_split_non_alpha", "norms": False}}},
        "body": {"type": "text", "norms": False},
        "service_name": {"type": "keyword", "fields": {"raw": {"type": "keyword"}}}}}}


def _live(b, **edit):
    m = copy.deepcopy(b["mappings"])
    for path, upd in edit.items():
        node = m["properties"]
        parts = path.split("__")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]].update(upd)
    return m


def test_composite_store_on_a_text_multi_field_and_a_text_field_is_accepted_and_recorded():
    b = _body()
    live = _live(b, span_name__fields__text={"store": True}, body={"store": True})
    r = oscomposite.check(b, live, composite=True)
    assert r["ok"], r["problems"]
    assert r["composite"] is True and r["composite_store"] == ["body", "span_name.text"]
    assert oscomposite.line("i1", r["composite_store"]) == \
        "i1: store: true on body, span_name.text, set by the composite data format (accepted)"


def test_without_the_composite_format_the_multi_field_store_still_fails():
    b = _body()
    r = oscomposite.check(b, _live(b, span_name__fields__text={"store": True}))
    assert not r["ok"] and r["composite_store"] == [] and r["composite"] is False
    assert any(p.startswith("span_name: multi-fields ") for p in r["problems"])
    # a top-level text field is compared one way (file -> live) as before: nothing is recorded without the format
    r = oscomposite.check(b, _live(b, body={"store": True}))
    assert r["ok"] and r["composite_store"] == []


def test_store_on_a_keyword_multi_field_still_fails():
    b = _body()
    r = oscomposite.check(b, _live(b, service_name__fields__raw={"store": True}), composite=True)
    assert not r["ok"] and r["composite_store"] == []
    assert any(p.startswith("service_name: multi-fields ") for p in r["problems"])


def test_a_store_the_file_sets_that_differs_live_still_fails():
    b = _body()
    b["mappings"]["properties"]["span_name"]["fields"]["text"]["store"] = False
    b["mappings"]["properties"]["body"]["store"] = False
    r = oscomposite.check(b, _live(b, span_name__fields__text={"store": True}, body={"store": True}), composite=True)
    assert not r["ok"] and r["composite_store"] == []
    assert "body: store is True live, False in its rule" in r["problems"]
    assert any(p.startswith("span_name: multi-fields ") for p in r["problems"])


def test_another_extra_or_differing_parameter_still_fails():
    b = _body()
    for upd in ({"store": True, "index_options": "docs"}, {"store": True, "analyzer": "standard"}, {"norms": True}):
        live = _live(b, span_name__fields__text=upd)
        before = copy.deepcopy(live)
        r = oscomposite.check(b, live, composite=True)
        assert not r["ok"] and r["composite_store"] == [], upd
        assert live == before                      # the live mapping is not changed
        if upd.get("store"):                       # the problem shows the live multi-fields as they are
            assert any('"store": true' in p for p in r["problems"]), r["problems"]
    live = _live(b)
    live["properties"]["span_name"]["fields"] = {}
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and any(p.startswith("span_name: multi-fields ") for p in r["problems"])
    live = _live(b)
    live["properties"]["span_name"]["fields"]["other"] = {"type": "text", "store": True}
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and r["composite_store"] == []


class _Http:
    """GET /<idx>/_mapping and /<idx>/_settings of one index; `fmt` the index's data format (None: not set)."""
    def __init__(self, idx, live, fmt):
        self.idx, self.live, self.fmt = idx, live, fmt

    def json(self, method, path, body=None, **k):
        if path.endswith("_mapping"):
            return 200, {self.idx: {"mappings": self.live}}
        st = {"index.pluggable.dataformat": self.fmt} if self.fmt else {}
        return 200, {self.idx: {"settings": st, "defaults": {"index.mapping.total_fields.limit": "1000"}}}


def test_mapping_check_on_the_improved_spans_index_accepts_and_names_the_composite_store(tmp_path):
    env, idx = {"os_spans_layout": {"layout": "improved"}}, "obench-spans-i1"
    want = osspans.body(idx)
    live = copy.deepcopy(want["mappings"])
    live["properties"]["span_name"]["fields"]["text"]["store"] = True
    r = os_bulk.mapping_check(env, {"spans": idx}, http=_Http(idx, live, "composite"))
    line = "obench-spans-i1: store: true on span_name.text, set by the composite data format (accepted)"
    assert r["status"] == "pass" and r["detail"] == line and r["accepted"] == [line]
    assert r["indices"][idx]["composite_store"] == ["span_name.text"] and r["indices"][idx]["composite"] is True
    bad = os_bulk.mapping_check(env, {"spans": idx}, http=_Http(idx, live, None))
    assert bad["status"] == "fail" and bad["accepted"] == [] and "span_name: multi-fields" in bad["detail"]
    # the record the load writes, the gate read from it, and what the reports read back
    ad = tmp_path / "r1-TC-ING-01-os" / "a1"
    ad.mkdir(parents=True)
    (ad / "mapping-check.json").write_text(json.dumps(r))
    g = gates._hook_gate("G-22", str(ad), "mapping-check.json")
    assert g["status"] == "pass" and line in g["detail"]
    assert oscomposite.accepted_of(str(ad)) == [line] and oscomposite.accepted_of(str(tmp_path)) == []


def test_the_detail_keeps_every_accepted_line_after_long_problems():
    acc = ["i1: store: true on body, set by the composite data format (accepted)"]
    d = os_bulk._g22_detail(["x" * 3000], acc)
    assert len(d) <= 2000 and d.endswith(acc[0])
    assert os_bulk._g22_detail([], []) == "" and os_bulk._g22_detail(["a"], []) == "a"


def test_both_views_show_the_accepted_line(tmp_path):
    from obench.report import campaign_tests, concise
    line = "obench-spans-i1: store: true on span_name.text, set by the composite data format (accepted)"
    u = {"round": 1, "test": "TC-ING-01", "system": "os", "run": "x-run-a", "status": "done", "gates_failed": [],
         "mapping_accepted": [line]}
    full, short = campaign_tests.ma_html([u]), concise.mapping_accepted_html([u])
    for h in (full, short):
        assert 'id="mapping-accepted"' in h and line in h and "G-22 pass" in h
    assert 'id="ma-r1-TC-ING-01-os-x-run-a"' in full and "#ma-r1-TC-ING-01-os-x-run-a" in short
    assert campaign_tests.ma_html([]) == "" and concise.mapping_accepted_html([dict(u, mapping_accepted=[])]) == ""
    # the concise summary lists it beside the load's other checks, the full report in its gates section
    assert "mapping_accepted_html(units)" in inspect.getsource(concise.render)
    src = inspect.getsource(campaign_tests.build)
    assert "ma_html(ma_units)" in src and '"mapping_accepted": u["mapping_accepted"]' in src

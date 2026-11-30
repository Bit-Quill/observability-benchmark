# SPDX-License-Identifier: Apache-2.0
"""Schemas and mappings: the live ClickHouse DDL against the shipped schemas, unmapped keys refused, the OpenSearch
attribute layouts (legacy, typed, compat, ch-exact, improved spans, W2) with their preload, row and mapping (G-22)
checks, and the reuse checks that halt on an index of another layout."""
from __future__ import annotations

import copy
import functools
import inspect
import json
import os
import sys
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import catalog, cli, conductor, gates, oscomposite, oslayout, osmapping, osspans, rowcheck, w2schema
from obench.backends import fake
from obench.chschema import local_ddl
from obench.drivers import hooks
from obench.loaders import dataset, os_bulk
from obench.loaders.osdocs import docs
from obench.loaders.stream import Stream, UnmappedValues
from obench.ossettings import _flat
from obench.qualify import template_retest
from obench.select import Selection, build_steps


# ---------------------------------------- NDJSON worker, merge gates, live DDL and unmapped keys
REPO = Path(__file__).resolve().parents[2]
FIX = Path(__file__).resolve().parent / "fixtures" / "live-ddl"
MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")


def _logs(log_attrs, res_attrs=None, n=None):
    n = n or len(log_attrs)
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("ERROR"), "severity_number": pa.array([17] * n, pa.uint8()), "service_name": s("cart"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "session_id": s(""), "user_id": s(""), "body": s("boom"), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array(res_attrs or [[("service.name", "cart")]] * n, MAPT),
        "log_attributes": pa.array(log_attrs, MAPT)})


# ------------------------------------------------------------------------------------------------ D-142 placement


def case_unlisted_keys_are_written_as_strings_and_prefix_keys_kept():
    b = _logs([[("no.such.key", "x"), ("a", "1"), ("a.b", "2")]],
              res_attrs=[[("service.name", "cart"), ("other.unknown", "y")]])
    unm = Counter()
    d = list(docs(b, "logs", unm, layout="typed"))[0]
    assert d["attributes"] == {"no.such.key": "x", "a": "1", "a.b": "2"}          # D-163: a and a.b both kept
    assert d["resource"]["attributes"]["other.unknown"] == "y" and not unm
    unm["attributes.a (value not long)"] += 1
    unm["attributes.x (value not long)"] += 1
    ok, diff = rowcheck.with_unmapped(True, {}, dict(unm))
    assert not ok and diff["unmapped"] == {"expected": 0, "got": 2, "keys": dict(sorted(unm.items()))}
    assert rowcheck.with_unmapped(True, {"x": 1}, {}) == (True, {"x": 1})


def case_prebuilt_bodies_are_refused_at_build_time_with_unmapped_keys(tmp_path):
    from obench.loaders import prebuilt
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("context.total", "not a number")]])]), f)
    with pytest.raises(RuntimeError, match="unmapped attribute values"):
        prebuilt.build_one(("logs", str(f), str(tmp_path / "out" / "logs.bulk.zst"), 10 * 1024 * 1024, "typed"))


def case_os_loader_load_fails_on_unmapped_keys(monkeypatch, tmp_path):
    from obench.loaders import os_bulk

    class _H:
        endpoint = "https://x"

        def json(self, *a, **k):
            return 200, {"_shards": {}}

    class _Pool:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def map(self, fn, jobs, chunksize=1):
            return [{"docs": 1, "bulks": 1, "retries_429": 0, "other_retries": 0, "item_retries_429": 0,
                     "item_errors": 0, "bulk_bytes_max": 10, "unmapped": {"attributes.k": 2}}]

    class _Ctx:
        Pool = _Pool

    monkeypatch.setattr(os_bulk, "get_context", lambda *_: _Ctx())
    monkeypatch.setattr(os_bulk, "os_http", lambda env: _H())
    import obench.tuning as tuning
    monkeypatch.setattr(tuning, "os_after_load", lambda *a, **k: None)
    loader = os_bulk.OsLoader()
    monkeypatch.setattr(loader, "ensure_index", lambda *a, **k: None)
    out = loader.load({"kind": "aws", "region": "us-west-2"}, {"files": []}, "logs", ["f.parquet"], str(tmp_path))
    assert "unmapped attribute values" in out["error"] and out["unmapped"] == {"attributes.k": 2}


# ---------------------------------------------------------------------------------------- D-143 TC-ING-02 bodies


def case_ing02_comparison_labels_the_schema():
    from obench.drivers.ingest_ndjson import comparison
    c = comparison({"rows_per_s": 10}, {"rows_per_s": 40}, 20, {"os": 1.0, "ch": 1.0}, "cs")
    assert c is not None


# ------------------------------------------------------------------------------------------------ the two reports
def case_each_report_reads_its_own_schema_units():
    from obench.report.model import drop_other_schema, report_dir
    units = ["r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-SER-01-cs", "r1-TC-ENV-01-ch", "r1-TC-VAL-01-both"]
    assert drop_other_schema(units, "ch") == ["r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-ENV-01-ch",
                                              "r1-TC-VAL-01-both"]
    assert drop_other_schema(units, "cs", {"r1-TC-ENV-01-ch"}) == [   # D-148: the shared set comes from the plan
        "r1-TC-SER-01-os", "r1-TC-SER-01-cs", "r1-TC-ENV-01-ch", "r1-TC-VAL-01-both"]
    with __import__("obench.report.model", fromlist=["ch_schema"]).ch_schema("cs"):
        assert report_dir("/x/report").endswith("-clickstack")


# ------------------------------------------------------------------------------------- live DDL diff (SHOW CREATE)
def case_live_ddl_diff_has_no_difference_against_show_create(system, db, signal, fixture):
    from obench.report.schemas import ddl_diff
    d = ddl_diff(local_ddl(system, db, signal), (FIX / fixture).read_text())
    bad = [r for r in d if r[3] in ("differs", "missing live")]
    assert not bad, bad[:3]
    if signal == "spans" and system == "ch":
        names = [r[0] for r in d]
        assert "column Events.Timestamp" in names and "column Events" not in names


def case_live_ddl_diff_reads_comments_codecs_and_nested_columns():
    from obench.report.schemas import ddl_diff, parse_ddl
    repo = ("CREATE TABLE t (`A` String CODEC(ZSTD(1)) COMMENT 'a, (b)', "
            "`E` Nested(Name String, At DateTime64(9)) CODEC(ZSTD(1))) ENGINE = MergeTree() ORDER BY A")
    live = ("CREATE TABLE t\n(\n    `A` String COMMENT 'a, (b)' CODEC(ZSTD(1)),\n    `E.Name` Array(String) "
            "CODEC(ZSTD(1)),\n    `E.At` Array(DateTime64(9)) CODEC(ZSTD(1))\n)\nENGINE = MergeTree\nORDER BY A")
    p = parse_ddl(repo)
    assert p["column_order"] == ["A", "E.Name", "E.At"]
    assert all(r[3] == "same" for r in ddl_diff(repo, live)), ddl_diff(repo, live)
    other = live.replace("COMMENT 'a, (b)'", "COMMENT 'changed'")
    assert [r[0] for r in ddl_diff(repo, other) if r[3] == "differs"] == ["column A"]


# ------------------------------------------------------------------------------------- publish denylist (D-142 key)
def case_the_cloud_account_key_is_published_as_a_schema_name_and_with_a_value():
    from obench.mc import publish as P
    mapping = {"resource.attributes.cloud.account.id": {"type": "keyword"}}
    assert P.denied(json.dumps(mapping)) == []
    assert P.denied(json.dumps({"explain": json.dumps(mapping, indent=1)})) == []        # escaped inside a string
    assert P.denied("<td><code>resource.attributes.cloud.account.id</code></td>") == []
    assert P.denied(json.dumps({"resource.attributes.cloud.account.id": "x"})) == []           # D-191
    assert P.denied(json.dumps({"explain": json.dumps({"resource.attributes.cloud.account.id": "x"})})) == []


# ---------------------------------------- the attribute layout
EV = pa.struct([("time", TS), ("name", pa.string()), ("attributes", MAPT)])


def _spans(span_attrs, res_attrs=None, events=None, session="s1", route="/api/x"):
    n = len(span_attrs)
    t = pa.array([1767830399000000000 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "timestamp": t, "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "parent_span_id": s(""),
        "trace_state": s(""), "span_name": s("GET"), "span_kind": s("Server"), "service_name": s("frontend"),
        "service_version": s("2.0"), "session_id": s(session), "user_id": s(""), "duration_ns": pa.array([10] * n),
        "status_code": s("Ok"), "status_message": s(""), "http_route": s(route), "scope_name": s(""),
        "scope_version": s(""), "resource_attributes": pa.array(res_attrs or [[("service.version", "2.0")]] * n, MAPT),
        "span_attributes": pa.array(span_attrs, MAPT),
        "events": pa.array(events or [[]] * n, pa.list_(EV))})


def _logs_attr(log_attrs, res_attrs=None, session="sess"):
    n = len(log_attrs)
    t = pa.array([1767830399000000000 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "timestamp": t, "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("ERROR"), "severity_number": pa.array([17] * n, pa.uint8()), "service_name": s("cart"),
        "session_id": s(session), "user_id": s("u1"), "body": s("boom"), "scope_name": s("s"), "scope_version": s(""),
        "logtype": s("app"), "http_status": s(""),
        "resource_attributes": pa.array(res_attrs or [[("service.name", "cart")]] * n, MAPT),
        "log_attributes": pa.array(log_attrs, MAPT)})


# ------------------------------------------------------------------------------------------------ pre-load check
def _no_dobj(sig):
    b = osmapping.body(sig)
    for n in osmapping.node_map(b["mappings"]["properties"]).values():
        n.pop("disable_objects", None)
    return b


def case_preload_check_passes_clean_data_and_caches(tmp_path, monkeypatch):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_spans([[("http.route", "/a")]])]), f)
    import obench.context as ctx
    monkeypatch.setattr(ctx, "files_for", lambda ds, s: [str(f)] if s == "spans" else [])
    ds = {"root": str(tmp_path), "manifest": {"files": [{"path": f.name}]}}
    assert os_bulk.preload_check(ds, ["spans"])["ok"]
    assert (tmp_path / "layoutcheck-v3.json").exists()


def case_preload_check_refuses_a_conflict(tmp_path, monkeypatch):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs_attr([[("a", "1"), ("a.b", "2")]])]), f)
    import obench.context as ctx
    monkeypatch.setattr(ctx, "files_for", lambda ds, s: [str(f)] if s == "logs" else [])
    assert os_bulk.preload_check({"root": str(tmp_path), "manifest": {"files": []}}, ["logs"])["ok"]
    without = {sig: _no_dobj(sig) for sig in ("logs", "spans")}
    monkeypatch.setattr(osmapping, "body", lambda sig, layout="typed": without[sig])
    with pytest.raises(RuntimeError, match="a | a.b"):
        os_bulk.preload_check({"root": "", "manifest": {"files": []}}, ["logs"])


# ------------------------------------------------------------------------------------------------ G-22
def _live(sig, extra=None, retype=None):
    b = osmapping.body(sig)
    m = {"dynamic": "strict", "dynamic_templates": b["mappings"]["dynamic_templates"],
         "properties": json.loads(json.dumps(b["mappings"]["properties"]))}
    obj = m["properties"]["span_attributes"] if sig == "spans" else m["properties"]["attributes"]
    obj.setdefault("properties", {}).update(extra or {"http.route" if sig == "spans" else "logtype":
                                                     {"type": "keyword", "ignore_above": 8191}})
    if retype:
        obj["properties"].update(retype)
    return m


class _Map:
    def __init__(self, live, limit=None):
        self.live, self.limit = live, limit

    def json(self, method, path, body=None, **k):
        idx = path.split("/")[1]
        if path.endswith("_mapping"):
            return 200, {idx: {"mappings": self.live[idx]}}
        return 200, {idx: {"settings": {}, "defaults": {"index.mapping.total_fields.limit": str(self.limit or 1000)}}}


def case_mapping_gate_passes_template_fields_and_fails_other_types():
    ok = os_bulk.mapping_check({"os_attr_layout": "typed"}, {"spans": "s1", "logs": "l1"},
                               http=_Map({"s1": _live("spans"), "l1": _live("logs")}))
    assert ok["status"] == "pass" and ok["gate"] == "G-22"
    assert ok["indices"]["s1"]["fields"]["span_attributes.http.route"] == "keyword"
    bad = os_bulk.mapping_check({"os_attr_layout": "typed"}, {"spans": "s1"}, http=_Map({"s1": _live("spans", retype={
        "http.route": {"type": "long"}})}))
    assert bad["status"] == "fail" and "span_attributes.http.route: long, its rule gives keyword" in bad["detail"]
    typed = os_bulk.mapping_check({"os_attr_layout": "typed"}, {"logs": "l1"}, http=_Map({"l1": _live("logs", retype={
        "cents": {"type": "keyword"}})}))
    assert typed["status"] == "fail" and "attributes.cents: keyword, its rule gives long" in typed["detail"]
    lim = os_bulk.mapping_check({"os_attr_layout": "typed"}, {"logs": "l1"}, http=_Map({"l1": _live("logs")}, limit=5))
    assert lim["status"] == "fail" and "total_fields.limit 5" in lim["detail"]
    assert os_bulk.mapping_check({"os_attr_layout": "typed"}, {}, http=_Map({}))["status"] == "fail"


# ------------------------------------------------------------------------------------------------ row check
def case_row_check_counts_the_captured_route_and_no_session(tmp_path):
    f = tmp_path / "s.parquet"
    pq.write_table(pa.Table.from_batches([_spans([[("http.route", "/a")], [], [("http.route", "")]])]), f)
    tot = rowcheck.expected_signal([str(f)], "spans", tmp=str(tmp_path))["totals"]
    assert tot["http_route"] == 1 and "session_id" not in tot
    q = rowcheck.os_ppl("idx", "spans")["totals"]
    assert "count(span_attributes.`http.route`) as http_route" in q and "session" not in q
    lq = rowcheck.os_ppl("idx", "logs")
    assert "session" not in lq["totals"]
    assert "eval `resource.attributes.service.name` = resource.attributes.`service.name`" in lq["groups"]
    assert "like(body, 'logtype=ws:access%')" in lq["totals"] and "attributes.logtype" not in lq["totals"]
    assert "startsWith(Body, 'logtype=ws:access')" in rowcheck.ch_sql("db", "cs", "logs")["totals"]
    assert "user" not in lq["totals"] and "user" not in rowcheck.ch_sql("db", "cs", "logs")["totals"]   # D-161
    assert "session" not in json.dumps(rowcheck.ch_sql("db", "ch", "spans")) + json.dumps(
        rowcheck.ch_sql("db", "ch", "logs"))
    assert rowcheck.VERSION == 2


# ------------------------------------------------------------------------------------------------ queries
@pytest.fixture(scope="module")
def cat():
    return catalog.load()


def case_spans_store_start_and_duration_only():
    from obench.report import targetmap
    assert "end_timestamp" not in osmapping.body("spans")["mappings"]["properties"]
    d = list(docs(_spans([[]]), "spans", layout="typed"))[0]
    assert "end_timestamp" not in d and d["duration_ns"] == 10
    row = [r for r in targetmap.pairs("spans", "cs") if r[0] == "end_timestamp"]
    assert row and row[0][1] == "(not stored)" and "D-159" in row[0][4]


# ------------------------------------------------------------------------------------------------ G-22, stricter (D-162)
def _problems(sig, mutate):
    live = _live(sig)
    mutate(live["properties"])
    return osmapping.check(osmapping.body(sig), live)["problems"]


def case_g22_fails_a_listed_field_missing_live():
    p = _problems("logs", lambda pr: pr["attributes"]["properties"].pop("code.line.number"))
    assert any("attributes.code.line.number: listed in the schema file, missing" in x for x in p)


def case_g22_fails_an_object_of_another_kind_or_dynamic():
    def nested(pr):
        pr["events"]["type"] = "object"
    assert any("events: object live, nested in the schema file" in x for x in _problems("spans", nested))

    def strict(pr):
        pr["span_attributes"]["dynamic"] = "strict"
    assert any("span_attributes: dynamic strict live" in x for x in _problems("spans", strict))


# ------------------------------------------------------------------------------------------------ disable_objects (D-163)


def case_g22_fails_a_map_without_disable_objects():
    def off(pr):
        pr["span_attributes"].pop("disable_objects")
    assert any("span_attributes: disable_objects False live, True in the schema file" in x
               for x in _problems("spans", off))


# ---------------------------------------- composite stores in the mapping gate
def _body():
    """A small schema file body: a keyword with a text multi-field, a top-level text field, a keyword with a keyword
    multi-field."""
    return {"mappings": {"dynamic": "strict", "properties": {
        "span_name": {"type": "keyword", "ignore_above": 8191,
                      "fields": {"text": {"type": "text", "analyzer": "ch_split_non_alpha", "norms": False}}},
        "body": {"type": "text", "norms": False},
        "service_name": {"type": "keyword", "fields": {"raw": {"type": "keyword"}}}}}}


def _live_g22(b, **edit):
    m = copy.deepcopy(b["mappings"])
    for path, upd in edit.items():
        node = m["properties"]
        parts = path.split("__")
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]].update(upd)
    return m


def case_composite_store_on_a_text_multi_field_and_a_text_field_is_accepted_and_recorded():
    b = _body()
    live = _live_g22(b, span_name__fields__text={"store": True}, body={"store": True})
    r = oscomposite.check(b, live, composite=True)
    assert r["ok"], r["problems"]
    assert r["composite"] is True and r["composite_store"] == ["body", "span_name.text"]
    assert oscomposite.line("i1", r["composite_store"]) ==\
        "i1: store: true on body, span_name.text, set by the composite data format (accepted)"


class _Http:
    """GET /<idx>/_mapping and /<idx>/_settings of one index; `fmt` the index's data format (None: not set)."""
    def __init__(self, idx, live, fmt):
        self.idx, self.live, self.fmt = idx, live, fmt

    def json(self, method, path, body=None, **k):
        if path.endswith("_mapping"):
            return 200, {self.idx: {"mappings": self.live}}
        st = {"index.pluggable.dataformat": self.fmt} if self.fmt else {}
        return 200, {self.idx: {"settings": st, "defaults": {"index.mapping.total_fields.limit": "1000"}}}


def case_mapping_check_on_the_improved_spans_index_accepts_and_names_the_composite_store(tmp_path):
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


def case_both_views_show_the_accepted_line(tmp_path):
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


# ---------------------------------------- mapping gate forms
def _live_of(body: dict) -> dict:
    """The live mappings OpenSearch returns for an index created from `body`: `index: true` left out (its default)."""
    live = copy.deepcopy(body["mappings"])
    for node in osmapping.node_map(live["properties"]).values():
        if str(node.get("index")).lower() == "true":
            node.pop("index")
    return live


def case_index_true_left_out_live_passes_g22():
    b = oslayout.chexact_body("obench-logs-r1")
    live = _live_of(b)
    assert "index" not in osmapping.node_map(live["properties"])["severity.text"]
    raw = osmapping.check(b, live, None)
    assert any("severity.text: index is None live, True in its rule" in p for p in raw["problems"])
    for composite in (False, True):
        r = oscomposite.check(b, live, None, composite=composite)
        assert r["problems"] == [] and r["defaults"] == ["severity.text"], r["problems"][:3]
    assert "index" not in osmapping.node_map(live["properties"])["severity.text"]      # the live copy is untouched


# ---------------------------------------- mapping gate defaults
def _leaf(mappings, path):
    node = mappings["properties"]
    parts = path.split(".")
    # the bodies nest objects by their first segment and keep dotted keys below (resource.attributes.service.name)
    for i in range(len(parts)):
        head = ".".join(parts[:i + 1])
        if head in node:
            rest = ".".join(parts[i + 1:])
            if not rest:
                return node[head]
            node = node[head]["properties"]
            return _leaf({"properties": node}, rest) if rest not in node else node[rest]
    raise KeyError(path)


CASES = [
    # D-404: service.name and http.route are index: false in the np files, so the cases use trace ids
    ("logs ch-exact-np", lambda: oslayout.chexact_body("obench-logs-r1", "ch-exact-np"), "traceId", "index"),
    ("spans improved-np", lambda: osspans.body("obench-spans-i1", "improved-np"), "trace_id", "index"),
    ("w2", w2schema.os_body, "client_ip", "doc_values"),
    ("w2", w2schema.os_body, "pod_ip", "doc_values"),
]


def case_a_changed_default_fails(name, body, path, param):
    b = body()
    assert param not in _leaf(b["mappings"], path)                  # the rule leaves the default
    live = copy.deepcopy(b["mappings"])
    _leaf(live, path)[param] = False
    r = oscomposite.check(b, live, composite=True)
    assert not r["ok"] and "%s: %s is False live, its rule leaves the default (true)" % (path, param) in r["problems"]


# ---------------------------------------- the compat layout
SAMPLE = "samples/v3/XS-sortbug-repro"
HEXV = "abc001deadbeef00"            # a remapped identifier value of a seed v3 sample: a hex string


def _logs_compat(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("INFO"), "severity_number": pa.array([9] * n, pa.uint8()), "service_name": s("checkout"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "body": s("order placed"), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "log_attributes": pa.array([[("demo.order.amount", HEXV)]] * n, MAPT)})


def _spans_compat(n):
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.table({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t,
        "duration_ns": pa.array([1000] * n, pa.int64()), "trace_id": s("ab" * 16), "span_id": s("cd" * 8),
        "parent_span_id": s(""), "trace_state": s(""), "span_name": s("GET /"), "span_kind": s("SERVER"),
        "service_name": s("checkout"), "service_version": s("1"), "host_name": s("h"), "status_code": s("OK"),
        "status_message": s(""), "scope_name": s("s"), "scope_version": s(""),
        "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "span_attributes": pa.array([[("http.route", "/")]] * n, MAPT)})


ROWS = {"logs": 3, "spans": 2}


def _sample(root, typed: bool) -> dict:
    """A small sample on disk (one Parquet file per signal) and its manifest; `typed` adds `attribute_types`."""
    files = []
    for sig, mk in (("logs", _logs_compat), ("spans", _spans_compat)):
        p = root / sig / "part-000000.parquet"
        p.parent.mkdir(parents=True)
        pq.write_table(mk(ROWS[sig]), p)
        files.append({"path": "%s/part-000000.parquet" % sig, "signal": sig})
    man = {"files": files, "checksums": {s: {"count": n} for s, n in ROWS.items()}}
    if typed:
        man["attribute_types"] = {"types": {"log_attributes": {"demo.order.amount": "double"}}}
    return man


class _Os:
    """The OS-OPT domain: index templates, index creation, `_bulk` bodies and the PPL count per index."""

    def __init__(self):
        self.templates, self.created, self.docs = {}, [], {}
        self.endpoint = "https://os.test"

    def json(self, method, path, body=None, **k):
        if method == "PUT" and path.startswith("/_index_template/"):
            self.templates[path.rsplit("/", 1)[1]] = body
            return 200, {"acknowledged": True}
        if method == "PUT":
            self.created.append(path.strip("/"))
            return 200, {"acknowledged": True}
        if method == "POST" and path.startswith("/_bulk"):
            lines = body.decode().splitlines()
            for act, doc in zip(lines[0::2], lines[1::2]):
                self.docs.setdefault(json.loads(act)["index"]["_index"], []).append(json.loads(doc))
            return 200, {"errors": False}
        if method == "GET" and path.startswith("/_cat/shards/"):
            return 200, [{"shard": "0", "prirep": "p", "state": "STARTED"}]
        return 200, {}


def _domain(monkeypatch, tmp_path):
    os_ = _Os()
    jobs = []

    class _Http:
        def __init__(self, endpoint, region):
            pass

        def json(self, *a, **k):
            return os_.json(*a, **k)

    class _Ppl:
        def __init__(self, env, http):
            pass

        def execute(self, text, **k):
            idx = text.split()[0].split("=", 1)[1]
            return SimpleNamespace(status="ok", rows=[[len(os_.docs.get(idx, []))]], error=None)

    real_bulk = os_bulk._bulk_file

    def bulk(job):
        jobs.append(job)
        return real_bulk(job)

    monkeypatch.setattr(template_retest, "os_http", lambda env: os_)
    monkeypatch.setattr(template_retest, "PplBackend", _Ppl)
    monkeypatch.setattr(template_retest.time, "sleep", lambda s: None)
    monkeypatch.setattr(os_bulk, "OsHttp", _Http)
    monkeypatch.setattr(os_bulk, "_bulk_file", bulk)
    return SimpleNamespace(os=os_, jobs=jobs, root=tmp_path / "data")


def _compat(tmp_path, monkeypatch, d, man, run_layout):
    fetched = []

    def fetch(env, ds, dest):
        fetched.append((ds, dest))
        return {"manifest": man}
    monkeypatch.setattr(dataset, "fetch_dataset", fetch)
    real_files_for = dataset.files_for
    monkeypatch.setattr(dataset, "files_for", lambda dd, m, sig: real_files_for(str(d.root), m, sig))
    ad = tmp_path / "r1-COMPAT-os" / "a1"
    env = {"kind": "aws", "region": "us-west-2", "os": {"count": 3}, "os_attr_layout": run_layout}
    ctx = SimpleNamespace(params={"gates": ["G-15"], "g15_dataset": SAMPLE, "explain_all": False}, round=1,
                          plan=SimpleNamespace(tests=[]), system="os", env=env, ad=str(ad))
    res = hooks.run_compat(ctx)
    assert fetched == [(SAMPLE, "/opt/obench/data/XS-sortbug-repro")]
    return res, json.loads((ad / "compat" / "template-retest.json").read_text())


def case_compat_g15_loads_the_sample_with_its_own_layout(tmp_path, monkeypatch, domain, typed, run_layout, want):
    man = _sample(domain.root, typed)
    res, rec = _compat(tmp_path, monkeypatch, domain, man, run_layout)
    assert res["status"] == "ok" and res["gates"] == {"G-15": "pass"}
    assert rec["status"] == "pass" and rec["layout"] == want and rec["templates_ok"] is True
    # every bulk file named the sample's layout, and every row of the sample was loaded
    assert len(domain.jobs) == 2 and all(j[5] == {"layout": want} for j in domain.jobs)
    by_sig = {"logs": [], "spans": []}
    for idx, r in rec["indices"].items():
        sig = "logs" if "log" in idx else "spans"
        by_sig[sig].append(r)
        assert r["load"] == {"docs": ROWS[sig], "item_errors": 0, "retries_429": 0}
        assert r["ppl_count"] == r["manifest_rows"] == ROWS[sig]
    assert all(len(v) == 1 for v in by_sig.values())
    # the AWS template bodies go out as the repo files hold them, and the documents keep the captured values
    sd = REPO / "schemas" / "opensearch"
    for name, (tname, tfile, _shape) in template_retest.TEMPLATES.items():
        assert domain.os.templates[tname] == json.loads((sd / tfile).read_text())
    logs_docs = next(v for k, v in domain.os.docs.items() if "log" in k)
    assert [d["attributes"]["demo.order.amount"] for d in logs_docs] == [HEXV] * ROWS["logs"]


def case_g15_without_a_readable_manifest_raises(tmp_path, monkeypatch, domain):
    monkeypatch.setattr(dataset, "fetch_dataset", lambda env, ds, dest: {"manifest": None})
    with pytest.raises(RuntimeError, match="index layout is unknown"):
        template_retest.retest({"os": {"count": 3}, "region": "us-west-2"}, str(tmp_path), SAMPLE)
    assert domain.os.templates == {} and domain.jobs == []


# ---------------------------------------- layout paths of documents
KEY = "demo.order.amount"            # a double key of the typed logs body; the legacy body lists no attribute key
HEXV_paths = "abc001deadbeef00"            # a remapped value of a seed v3 dataset: a hex string, no double


def _logs_paths(log_attrs):
    n = len(log_attrs)
    t = pa.array([1767830399123456789 + i for i in range(n)], TS)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "row_id": pa.array(list(range(1, n + 1)), pa.uint64()), "timestamp": t, "observed_timestamp": t,
        "trace_id": s("ab" * 16), "span_id": s("cd" * 8), "trace_flags": pa.array([1] * n, pa.uint8()),
        "severity_text": s("INFO"), "severity_number": pa.array([9] * n, pa.uint8()), "service_name": s("checkout"),
        "service_version": s("1"), "host_name": s("h"), "k8s_namespace_name": s("ns"), "k8s_pod_name": s("p"),
        "session_id": s(""), "user_id": s(""), "body": s("order placed"), "scope_name": s("s"),
        "scope_version": s(""), "resource_attributes": pa.array([[("service.name", "checkout")]] * n, MAPT),
        "log_attributes": pa.array(log_attrs, MAPT)})


def case_a_run_without_a_layout_is_an_error():
    with pytest.raises(RuntimeError, match="names no index layout"):
        osmapping.run_layout({})
    with pytest.raises(RuntimeError, match="unknown index layout"):
        osmapping.run_layout({"os_attr_layout": "other"})
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk.layout({})
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk.index_body({"os": {"count": 3, "replicas": 0}}, "logs")
    assert os_bulk.layout({"os_attr_layout": "legacy"}) == "legacy"


# ------------------------------------------------------------------------------------------------- stream sender
class _Http_paths:
    def __init__(self):
        self.bodies = []

    def json(self, method, path, body=None, ndjson=False, timeout_s=None):
        self.bodies.append(body)
        return 200, {"errors": False, "took": 1, "items": [{"index": {"status": 201}}]}


def _http(monkeypatch):
    import obench.backends.ppl as ppl
    h = _Http_paths()
    monkeypatch.setattr(ppl, "os_http", lambda env: h)
    return h


def _sent_docs(body: bytes) -> list:
    lines = body.decode().splitlines()
    return [json.loads(x) for x in lines[1::2]]


def case_stream_writes_legacy_documents_for_a_legacy_run(http):
    st = Stream({"os_attr_layout": "legacy"}, "os")
    ok, rej = st._send(_logs_paths([[(KEY, HEXV_paths)]]))
    assert ok and not rej
    d = _sent_docs(http.bodies[0])
    assert d[0]["attributes"] == {KEY: HEXV_paths}               # kept as its string, as the legacy body maps it
    assert "unmapped" not in st.stats


def case_stream_does_not_send_a_batch_with_a_value_the_layout_cannot_take(http):
    st = Stream({"os_attr_layout": "typed"}, "os")
    with pytest.raises(UnmappedValues):
        st._send(_logs_paths([[(KEY, HEXV_paths)]]))
    assert http.bodies == []
    assert st.stats["unmapped"] == {"attributes.%s (value not double)" % KEY: 1}
    assert "unmapped attribute values" in st.stats["error"]
    # through the send loop's post: a failed write, no rows counted
    sem = threading.Semaphore(0)
    st._post(_logs_paths([[(KEY, HEXV_paths)]]), 1, sem)
    assert st.stats["errors"] == 1 and st.stats["rows"] == 0 and "UnmappedValues" in st.stats["post_error"]
    assert st.stats["unmapped"] == {"attributes.%s (value not double)" % KEY: 2}


# ---------------------------------------- typed attributes
SEED = REPO / "generator" / "seed" / "v4" / "u200"


def _table():
    return json.loads((SEED / "seed_types.json").read_text())


def _spans_typed(span_attrs, res=None, events=None):
    n = len(span_attrs)
    s = lambda v: pa.array([v] * n)  # noqa: E731
    return pa.RecordBatch.from_pydict({
        "timestamp": pa.array([1767830399000000000] * n, TS), "trace_id": s("ab" * 16), "span_id": s("cd" * 8),
        "parent_span_id": s(""), "trace_state": s(""), "span_name": s("GET"), "span_kind": s("Server"),
        "service_name": s("frontend"), "duration_ns": pa.array([10] * n), "status_code": s("Ok"),
        "status_message": s(""), "scope_name": s(""), "scope_version": s(""),
        "resource_attributes": pa.array(res or [[("service.name", "frontend")]] * n, MAPT),
        "span_attributes": pa.array(span_attrs, MAPT), "events": pa.array(events or [[]] * n, pa.list_(EV))})


def _listed(sig, prefix, typ):
    return sorted(k[len(prefix):] for k, v in osmapping.listed_types(sig).items() if k.startswith(prefix) and v == typ)


# ------------------------------------------------------------------------------- layouts per dataset (review)
V3_MAN = {"files": [], "rows": {}}                       # a seed v3 dataset: no attribute_types


def _v5_man():
    return {"files": [], "rows": {}, "attribute_types": _table()}


def case_layout_follows_the_manifest():
    assert osmapping.layout_of(V3_MAN) == "legacy" and osmapping.layout_of(_v5_man()) == "typed"
    assert os_bulk.layout({}, V3_MAN) == "legacy" and os_bulk.layout({}, _v5_man()) == "typed"
    try:
        os_bulk.layout({"os_attr_layout": "typed"}, V3_MAN)
        raise AssertionError("a v3 dataset loaded into typed indexes")
    except RuntimeError as e:
        assert "legacy index layout" in str(e)
    env = {"datasets": {"M": {"manifest_doc": V3_MAN}, "S": {"manifest_doc": _v5_man()}}}
    try:
        osmapping.env_layout(env)
        raise AssertionError("mixed layouts accepted")
    except RuntimeError as e:
        assert "both index layouts" in str(e)
    assert osmapping.env_layout({"datasets": {"M": {"manifest_doc": V3_MAN}}}) == "legacy"


def case_types_check_before_ingest():
    man = _v5_man()
    for s in ("logs", "spans"):
        assert osmapping.types_check(man, s, "typed") == []
        assert osmapping.types_check(V3_MAN, s, "legacy") == []
        assert osmapping.types_check(V3_MAN, s, "typed") and osmapping.types_check(man, s, "legacy")
    bad = json.loads(json.dumps(man))
    bad["attribute_types"]["types"]["span_attributes"]["http.route"] = "int"
    del bad["attribute_types"]["types"]["log_attributes"]["code.line.number"]
    assert osmapping.types_check(bad, "spans", "typed") == [
        "span_attributes.http.route: long in the dataset's attribute_types, not listed in the body"]
    assert osmapping.types_check(bad, "logs", "typed") == [
        "attributes.code.line.number: string in the dataset's attribute_types, long in the body"]
    try:
        os_bulk.preload_check({"manifest": bad, "root": "", "tier": "XS"}, ["spans"])
        raise AssertionError("mismatch accepted")
    except RuntimeError as e:
        assert "differ from the typed index bodies" in str(e)


def case_values_without_a_json_number_fail_the_load():
    from obench.loaders.osdocs import _typed
    import pytest
    for v, t in (("nan", "double"), ("inf", "double"), ("-inf", "double"), ("1e999", "double"),
                 ("9223372036854775808", "long"), ("-9223372036854775809", "long")):
        with pytest.raises(ValueError):
            _typed(v, t)
    assert _typed("9223372036854775807", "long") == 9223372036854775807 and _typed("1e300", "double") == 1e300
    k = _listed("spans", "span_attributes.", "double")[0]
    unm = Counter()
    list(docs(_spans_typed([[(k, "NaN")]]), "spans", unm, layout="typed"))
    assert unm == {"span_attributes.%s (value not double)" % k: 1}


# ---------------------------------------- reuse checks
SMOKE = str(REPO / "plans" / "smoke-S.yaml")
BASE = {"os_attr_layout": "typed", "round": 1,
        "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                                "clickhouse_database": "obench_x"}}}
LOGS_NP = dict(BASE, os_logs_layout={"layout": "ch-exact-np", "name": "obench-logs-r1"})
W2 = dict(BASE, workload="w2")


class Http:
    """GET _settings and _mapping of fixed bodies {index: body}."""
    def __init__(self, bodies):
        self.bodies = bodies

    def json(self, m, p, b=None, **k):
        ix = p.strip("/").split("/")[0]
        if ix not in self.bodies:
            return 404, {}
        body = self.bodies[ix]
        if "_settings" in p:
            st = {("index." + k if not k.startswith("index.") else k): v for k, v in _flat(body["settings"]).items()}
            return 200, {ix: {"settings": st}}
        if "_mapping" in p:
            return 200, {ix: {"mappings": body["mappings"]}}
        raise AssertionError("unexpected request %s %s" % (m, p))


def case_a_ch_exact_index_reused_as_ch_exact_np_fails_on_its_pipeline():
    old = oslayout.chexact_body("obench-logs-r1", "ch-exact")        # created with the pipeline
    rec = os_bulk.settings_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": old}))
    assert not rec["ok"]
    d = rec["indices"]["obench-logs-r1"]["diff"]
    assert {"setting": "index.default_pipeline", "want": None, "live": "obench-logs-r1-attrs"} in d
    assert "index.default_pipeline is \"obench-logs-r1-attrs\", the schema file gives no value" in \
        os_bulk.settings_problem(rec)
    new = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    assert os_bulk.settings_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": new}))["ok"]


def case_a_ch_exact_mapping_fails_the_np_mapping_check():
    # same settings, the ch-exact mapping (service.name unindexed, session.id indexed)
    live = oslayout.chexact_body("obench-logs-r1", "ch-exact-np")
    live["mappings"] = oslayout.chexact_body("obench-logs-r1", "ch-exact")["mappings"]
    g = os_bulk.mapping_check(LOGS_NP, {"logs": "obench-logs-r1"}, Http({"obench-logs-r1": live}))
    assert g["status"] == "fail" and "session.id" in g["detail"]


def case_a_pre_d376_w2_index_fails_both_checks():
    old_file = json.loads((REPO / "harness" / "tests" / "fixtures" / "w2-index-pre-d376.json").read_text())
    old = w2schema.os_body()
    old["settings"] = {k: v for k, v in old["settings"].items()
                       if not k.startswith("index.parquet.") and k != "index.composite.sorted_set_doc_values.enabled"}
    old["mappings"] = old_file["mappings"]
    ix = "obench-w2-r1"
    rec = os_bulk.settings_check(W2, {"w2": ix}, Http({ix: old}))
    keys = {x["setting"] for x in rec["indices"][ix]["diff"]}
    assert not rec["ok"] and {"index.parquet.compression_type", "index.composite.sorted_set_doc_values.enabled"} <= keys
    g = os_bulk.mapping_check(W2, {"w2": ix}, Http({ix: old}))
    assert g["status"] == "fail" and "message" in g["detail"]
    assert os_bulk.settings_check(W2, {"w2": ix}, Http({ix: w2schema.os_body()}))["ok"]


def _conductor(tmp_path, env_extra):
    cat = catalog.load()
    plan, _ = cli.load_plan(SMOKE, cat)
    from obench.rundir import RunDir
    rd = RunDir(str(tmp_path), "reuse")
    os.makedirs(rd.path, exist_ok=True)
    sel = Selection.from_args(only="TC-SER-01", query="Q7", reuse_load=True)
    c = conductor.Conductor(plan, cat, dict(fake.fake_env(), **env_extra), rd, sel)
    steps = build_steps(plan, sel)
    st = c.init_state(steps)
    return c, st, {s.key: s for s in steps}


def case_reuse_halts_on_a_mapping_that_differs(tmp_path, monkeypatch):
    c, st, by = _conductor(tmp_path, {})
    c.env["kind"] = "aws"
    monkeypatch.setattr(os_bulk, "settings_check", lambda env, indices, http=None: {
        "ok": True, "indices": {ix: {"target": t, "status": "same", "diff": []} for t, ix in indices.items()}})
    monkeypatch.setattr(os_bulk, "mapping_check", lambda env, indices, http=None: {
        "gate": "G-22", "status": "fail", "detail": "obench-logs-r1: attributes.session.id: index differs"})
    why = c.reuse_problem(st, by)
    assert why.startswith("a reused OS-OPT index's mapping does not follow its schema file (D-379, G-22)")
    rec = json.loads(Path(c.run.p("reuse-check.json")).read_text())
    assert rec["checks"][-1]["ok"] is False and rec["checks"][-1]["rounds"]["1"]["mapping"]["status"] == "fail"


# ---------------------------------------- the ch-exact layout

# Every field-level difference of the ch-exact mapping from the single layout's (obench-logs-index.json, typed):
# keywords ClickHouse does not index: doc values only (index: false); traceId stays indexed (idx_trace_id)
# the string attribute keys the single layout maps on their first row through its dynamic templates; the ch-exact file
# declares them up front, with the mapping its own string templates give (keyword, index: false)
# attributes.session.id: declared and indexed (ClickHouse indexes LogAttributes['session.id'], idx_session_id)
# object nodes: the same objects; the file writes `"dynamic": "true"` and no `"type": "object"`, and nests the
# severity and instrumentationScope fields instead of dotted names; instrumentationScope.attributes is new (scope
# attributes, ClickHouse's ScopeAttributes, with its own string template)


def case_attribute_lists_model():
    doc = {"resource": {"attributes": {"service.name": "cart", "k8s": {"pod": {"name": "p1"}}, "host.cpu": 4,
                                       "none": None}},
           "attributes": {"ok": True, "ratio": 0.5, "nested": {}, "list": ["a", "b"]},
           "instrumentationScope": {"name": "x"}}
    out = oslayout.attr_lists(doc)
    # the map's own leaves first, then its nested maps (last pushed first); null values are left out
    assert out["resource_attr_keys"] == ["service.name", "host.cpu", "k8s.pod.name"]
    assert out["resource_attr_items"] == ["service.name=cart", "host.cpu=4", "k8s.pod.name=p1"]
    assert out["log_attr_keys"] == ["ok", "ratio", "list"]
    assert out["log_attr_items"] == ["ok=true", "ratio=0.5", "list=[a, b]"]
    assert "scope_attr_keys" not in out                 # missing map
    assert oslayout.attr_lists({"resource": {"attributes": {}}, "attributes": {"x": {}}}) == {}   # empty maps
    assert oslayout.attr_lists({"resource": "text", "instrumentationScope": {"attributes": "y"}}) == {}
    s = oslayout.attr_lists({"resource": {"attributes": {"a": {"b": 1, "c": {"d": "e"}}, "z": 2}}})
    assert s["resource_attr_keys"] == ["z", "a.b", "a.c.d"]


class SimOs:
    """_simulate through the models (a domain that runs the pipeline as the models say)."""

    def __init__(self, break_arrays=False):
        self.break_arrays = break_arrays

    def json(self, method, path, body=None, timeout_s=None, ndjson=False):
        assert method == "POST" and path == "/_ingest/pipeline/obench-logs-d1-daily/_simulate"
        out = []
        for d in body["docs"]:
            src = copy.deepcopy(d["_source"])
            ms = oslayout.iso_ms(src["@timestamp"])
            src["ts_bucket_5m"] = oslayout.bucket_ms(ms)
            src.update(oslayout.attr_lists(src))
            if self.break_arrays:
                src.pop("log_attr_keys", None)
            day = oslayout.day_index("obench-logs-d1", ms).rsplit("-", 1)[1]
            for k in ("resource_attr_keys", "log_attr_items"):          # the engine's map order is its own
                if k in src:
                    src[k] = list(reversed(src[k]))
            out.append({"doc": {"_index": "<obench-logs-d1-{%s||/d{yyyy.MM.dd|UTC}}>" % day, "_source": src}})
        return 200, {"docs": out}


def case_simulate_check_compares_with_the_models():
    docs = [{"@timestamp": "2026-01-07T23:59:59.999999999Z", "resource": {"attributes": {"a": "b"}},
             "attributes": {"k": 1, "m": {"n": "o"}}},
            {"@timestamp": "2026-01-08T00:00:00.000000000Z", "attributes": {}},
            {"@timestamp": "2026-01-07T10:04:59.999999999Z"}]
    assert oslayout.iso_ms(docs[0]["@timestamp"]) % 1000 == 999
    r = oslayout.simulate_check(SimOs(), "obench-logs-d1", docs)
    assert r["ok"] and [d["want_index"] for d in r["docs"]] == [
        "obench-logs-d1-2026.01.07", "obench-logs-d1-2026.01.08", "obench-logs-d1-2026.01.07"]
    assert r["docs"][0]["want_bucket"] == oslayout.iso_ms("2026-01-07T23:55:00Z")
    r = oslayout.simulate_check(SimOs(break_arrays=True), "obench-logs-d1", docs)
    assert not r["ok"] and r["docs"][0]["arrays"] != r["docs"][0]["want_arrays"]


# ---------------------------------------- the improved spans index
ENV_improved = {"os_attr_layout": "typed", "os_spans_layout": {"layout": "improved"}, "round": 1,
       "round_targets": {"1": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x",
                               "clickhouse_database": "obench_x"}}}


def case_attr_lists_nested_empty_missing():
    d = {"resource_attributes": {"service.name": "cart", "process.pid": 7, "a": {"b": True, "c": {"d": 1.5}}, "n": None},
         "span_attributes": {}}
    r = osspans.attr_lists(d)
    assert sorted(r["resource_attr_keys"]) == ["a.b", "a.c.d", "process.pid", "service.name"]
    assert sorted(r["resource_attr_items"]) == ["a.b=true", "a.c.d=1.5", "process.pid=7", "service.name=cart"]
    assert "span_attr_keys" not in r and "span_attr_items" not in r        # an empty map writes nothing
    assert osspans.attr_lists({"trace_id": "t"}) == {}                      # missing maps write nothing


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


def case_ensure_drop_and_settings_check(monkeypatch):
    o = FakeOs()
    monkeypatch.setattr(os_bulk, "os_http", lambda env: o)
    rec = os_bulk.OsLoader().ensure_index(ENV_improved, "spans")
    assert rec["created"] and o.calls.index(("PUT", "/_ingest/pipeline/obench-spans-x-improved")) <\
        o.calls.index(("PUT", "/obench-spans-x"))
    chk = os_bulk.settings_check(ENV_improved, {"spans": "obench-spans-x"}, o)
    assert chk["ok"], json.dumps(chk)[:500]
    o.pipelines["obench-spans-x-improved"] = {"processors": []}
    chk = os_bulk.settings_check(ENV_improved, {"spans": "obench-spans-x"}, o)
    assert not chk["ok"] and chk["indices"]["obench-spans-x"]["diff"][-1]["live"] == "differs"
    out = os_bulk.OsLoader().drop(ENV_improved, "spans")
    assert out["pipeline"] == 200 and not o.pipelines and not o.indices


# ---------------------------------------- W2 schemas
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "generator"))


def case_ddl_names_are_plain_and_the_shard_key_is_the_request_id():
    assert w2schema.dist_ddl("obench_r1_w2", "default").endswith("Distributed(default, obench_r1_w2, w2_logs_local, "
                                                                   "cityHash64(timestamp, pod))")
    with pytest.raises(ValueError):
        w2schema.local_ddl("x; DROP TABLE y")
    assert w2schema.database({"ch_database": "obench_r1"}) == "obench_r1_w2"
    assert w2schema.os_index({"os_logs": "obench-logs-r1"}) == "obench-w2-r1"


def case_token_model(s, toks):
    from obgen import w2
    assert w2schema.tokens(s) == toks == w2.split_by_non_alpha(s)


def case_ch_tokens_sql_is_one_select_over_inline_rows():
    q = w2schema.ch_tokens_sql(["a 'b'", "c\\d"])
    assert q.startswith("SELECT i, tokens(lower(m), 'splitByNonAlpha')") and "FROM format(JSONEachRow" in q
    rows = [json.loads(l) for l in q.split("$$")[1].strip().splitlines()]
    assert rows == [{"i": 0, "m": "a 'b'"}, {"i": 1, "m": "c\\d"}]
    with pytest.raises(ValueError):
        w2schema.ch_tokens_sql(["x $$ y"])


def _cases(tmp_path, *cases, **fixtures):
    """Run each case with its own empty directory and its own monkeypatch; pass the named fixtures it asks for."""
    for i, case in enumerate(cases):
        params = inspect.signature(case).parameters
        with pytest.MonkeyPatch.context() as mp:
            kw = {k: v for k, v in fixtures.items() if k in params}
            if "tmp_path" in params:
                kw["tmp_path"] = tmp_path / ("case%d" % i)
                kw["tmp_path"].mkdir()
            if "monkeypatch" in params:
                kw["monkeypatch"] = mp
            case(**kw)


def test_the_live_clickhouse_ddl_matches_the_shipped_schemas(tmp_path):
    cases = [functools.partial(case_live_ddl_diff_has_no_difference_against_show_create, system=s, db=d, signal=g,
                               fixture=f)
             for s, d, g, f in (("ch", "obench_r1", "logs", "exporter-otel_logs_local.sql"),
                                ("ch", "obench_r1", "spans", "exporter-otel_spans_local.sql"),
                                ("cs", "obench_r1_cs", "logs", "clickstack-otel_logs_local.sql"),
                                ("cs", "obench_r1_cs", "spans", "clickstack-otel_traces_local.sql"))]
    _cases(tmp_path,
           *cases,
           case_live_ddl_diff_reads_comments_codecs_and_nested_columns,
           case_ing02_comparison_labels_the_schema,
           case_each_report_reads_its_own_schema_units)


def test_keys_the_mapping_cannot_take_are_refused_before_a_load(tmp_path):
    _cases(tmp_path,
           case_prebuilt_bodies_are_refused_at_build_time_with_unmapped_keys,
           case_os_loader_load_fails_on_unmapped_keys,
           case_unlisted_keys_are_written_as_strings_and_prefix_keys_kept,
           case_the_cloud_account_key_is_published_as_a_schema_name_and_with_a_value)


def test_preload_and_row_checks_of_the_attribute_layout(tmp_path):
    _cases(tmp_path,
           case_preload_check_refuses_a_conflict,
           case_preload_check_passes_clean_data_and_caches,
           case_row_check_counts_the_captured_route_and_no_session,
           case_spans_store_start_and_duration_only)


def test_the_mapping_gate_g22(tmp_path):
    cases = [case_mapping_gate_passes_template_fields_and_fails_other_types,
             case_g22_fails_an_object_of_another_kind_or_dynamic, case_g22_fails_a_listed_field_missing_live,
             case_g22_fails_a_map_without_disable_objects,
             case_mapping_check_on_the_improved_spans_index_accepts_and_names_the_composite_store,
             case_composite_store_on_a_text_multi_field_and_a_text_field_is_accepted_and_recorded,
             case_both_views_show_the_accepted_line, case_index_true_left_out_live_passes_g22]
    cases += [functools.partial(case_a_changed_default_fails, name=n, body=b, path=p, param=q) for n, b, p, q in CASES]
    _cases(tmp_path,
           *cases)


def test_a_compat_sample_loads_with_its_own_layout(tmp_path):
    def case(tmp_path, monkeypatch, typed, run_layout, want):
        case_compat_g15_loads_the_sample_with_its_own_layout(tmp_path, monkeypatch, _domain(monkeypatch, tmp_path), typed,
                                                         run_layout, want)

    def unreadable(tmp_path, monkeypatch):
        case_g15_without_a_readable_manifest_raises(tmp_path, monkeypatch, _domain(monkeypatch, tmp_path))
    _cases(tmp_path,
           *[functools.partial(case, typed=t, run_layout=r, want=w)
                     for t, r, w in ((False, "typed", "legacy"), (False, "legacy", "legacy"), (True, "legacy", "typed"),
                                     (True, "typed", "typed"))],
           unreadable)


def test_typed_and_legacy_documents_follow_the_run_layout(tmp_path):
    def with_http(case):
        def run(monkeypatch):
            case(_http(monkeypatch))
        return run
    _cases(tmp_path,
           with_http(case_stream_writes_legacy_documents_for_a_legacy_run),
           with_http(case_stream_does_not_send_a_batch_with_a_value_the_layout_cannot_take),
           case_a_run_without_a_layout_is_an_error,
           case_types_check_before_ingest,
           case_values_without_a_json_number_fail_the_load,
           case_layout_follows_the_manifest)


def test_reuse_halts_on_an_index_of_another_layout(tmp_path):
    _cases(tmp_path,
           case_a_ch_exact_index_reused_as_ch_exact_np_fails_on_its_pipeline,
           case_a_pre_d376_w2_index_fails_both_checks,
           case_reuse_halts_on_a_mapping_that_differs,
           case_a_ch_exact_mapping_fails_the_np_mapping_check)


def test_ch_exact_improved_spans_and_w2_models(tmp_path):
    toks = [("GET /api/v2/x_y.z 200 17ms request_id=AB12",
             ["get", "api", "v2", "x", "y", "z", "200", "17ms", "request", "id", "ab12"]),
            ("\u00c9T\u00c9 caf\u00c9 \u00b5S \u2192 x", ["\u00c9t\u00c9", "caf\u00c9", "\u00b5s", "\u2192", "x"]),
            ("a\u00a0b \U0001F600x", ["a\u00a0b", "\U0001F600x"]), ("", []), ("--", [])]
    _cases(tmp_path,
           case_simulate_check_compares_with_the_models,
           case_attribute_lists_model,
           case_attr_lists_nested_empty_missing,
           case_ensure_drop_and_settings_check,
           *[functools.partial(case_token_model, s=s, toks=t) for s, t in toks],
           case_ch_tokens_sql_is_one_select_over_inline_rows,
           case_ddl_names_are_plain_and_the_shard_key_is_the_request_id)

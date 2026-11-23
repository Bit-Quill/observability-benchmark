# SPDX-License-Identifier: Apache-2.0
"""OS-OPT attribute layout: dynamic templates on disable_objects maps on both indexes, every captured key as it is, the pre-load check, the mapping gate
(G-22), the row check on the new placement, and the queries that read the attribute maps instead of promoted fields.
Neither the generator's session id nor its separate span route is loaded on any system."""
import json
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import catalog, gates, osmapping, rowcheck
from obench.loaders import ch_insert, layoutcheck, os_bulk, placement
from obench.loaders.osdocs import docs

REPO = Path(__file__).resolve().parents[2]
MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")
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


def _logs(log_attrs, res_attrs=None, session="sess"):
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


# ------------------------------------------------------------------------------------------------ index bodies
def test_both_bodies_use_keyword_templates_with_string_match_on_object_nodes():
    for sig, paths in (("logs", ["resource.attributes", "attributes"]),
                       ("spans", ["resource_attributes", "span_attributes", "events.attributes"])):
        b = osmapping.body(sig)
        assert b["mappings"]["dynamic"] == "strict"
        assert osmapping.dynamic_paths(b) == paths
        ts = osmapping.templates(b)
        assert [pm for _, pm, _, _ in ts] == [p + ".*" for p in paths for _ in range(4)]          # D-164: by type
        assert all((mt, t) in (("long", "long"), ("double", "double"), ("boolean", "boolean"), ("string", "keyword"))
                   for _, _, mt, t in ts)
    sp = osmapping.body("spans")["mappings"]["properties"]
    assert not {"service_version", "http_route", "session_id"} & set(sp)
    assert sp["events"]["type"] == "nested"


def test_no_flat_object_body_is_left():
    assert sorted(p.name for p in (REPO / "schemas" / "opensearch").glob("obench-*-index.json")) == [
        "obench-logs-index.json", "obench-spans-index.json"]


# ------------------------------------------------------------------------------------------------ documents
def test_spans_keep_every_captured_key_and_nothing_is_promoted_or_generated():
    b = _spans([[("http.route", "/api/checkout"), ("upstream_cluster", "a"), ("upstream_cluster.name", "b")]],
               events=[[{"time": 1767830399000000001, "name": "e", "attributes": [("exception.type", "X")]}]])
    unm = Counter()
    d = list(docs(b, "spans", unm, layout="typed"))[0]
    assert d["span_attributes"] == {"http.route": "/api/checkout", "upstream_cluster": "a",
                                    "upstream_cluster.name": "b"}                      # D-163: no @ rewrite
    assert d["resource_attributes"] == {"service.version": "2.0"}
    assert d["events"][0]["attributes"] == {"exception.type": "X"}
    assert not {"service_version", "http_route", "session_id"} & set(d)
    assert not any("session" in k for k in d["span_attributes"]) and not unm


def test_the_generator_route_is_never_used_on_os_opt():
    d = list(docs(_spans([[]], route="/api/cart"), "spans", layout="typed"))[0]
    assert d["span_attributes"] == {}


def test_logs_carry_no_generated_session_id():
    d = list(docs(_logs([[("session.id", "captured")]]), "logs", layout="typed"))[0]["attributes"]
    assert d["session.id"] == "captured" and "user.id" not in d                     # D-161
    assert "logtype" not in d and "http_status" not in d                            # D-160
    assert "session.id" not in list(docs(_logs([[]]), "logs", layout="typed"))[0]["attributes"]
    assert placement.NOT_LOADED == ("session_id", "http_route", "logtype", "http_status", "user_id")
    assert placement.LOG_PLACED == ()


def test_logs_keep_context_beside_context_total():
    d = list(docs(_logs([[("context", '{"total": 1.5}'), ("context.total", "1.5")]]), "logs", layout="typed"))[0]
    assert d["attributes"] == {"context": '{"total": 1.5}', "context.total": 1.5}         # D-163
    assert placement.DROP_LOG_KEYS == ()


# ------------------------------------------------------------------------------------------------ ClickHouse
def test_clickhouse_loads_neither_the_generator_route_nor_its_session_id():
    for system in ("ch", "cs"):
        for sig in ("logs", "spans"):
            sql = ch_insert.insert_sql("db", sig, _spans([[]]).schema.names, system)
            assert "http_route" not in sql and "session_id" not in sql and "obench.session_id" not in sql
            assert "'logtype'" not in sql and "'http_status'" not in sql and "user_id" not in sql
    assert ch_insert.LOG_ATTRS == "log_attributes"                                     # D-163: every captured key
    assert ch_insert.SPAN_ATTRS == "span_attributes"
    assert "session_id" in ch_insert.NOT_STORED["logs"] and "http_route" in ch_insert.NOT_STORED["spans"]


# ------------------------------------------------------------------------------------------------ pre-load check
def _no_dobj(sig):
    b = osmapping.body(sig)
    for n in osmapping.node_map(b["mappings"]["properties"]).values():
        n.pop("disable_objects", None)
    return b


def test_preload_scan_lists_prefix_pairs_and_the_bodies_hold_them(tmp_path):
    lf, sf = tmp_path / "logs.parquet", tmp_path / "spans.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("a", "1"), ("a.b", "2")], [("context", "x")],
                                                [("context.total", "1.5")]])]), lf)
    pq.write_table(pa.Table.from_batches([_spans([[("upstream_cluster", "u")], [("upstream_cluster.name", "n")]])]), sf)
    lr, sr = layoutcheck.scan_files([str(lf)], "logs"), layoutcheck.scan_files([str(sf)], "spans")
    assert lr["maps"]["log_attributes"]["prefix_pairs"] == ["a | a.b", "context | context.total"]
    assert lr["maps"]["log_attributes"]["rows_with_both"] == {"a | a.b": 1, "context | context.total": 0}
    assert sr["maps"]["span_attributes"]["prefix_pairs"] == ["upstream_cluster | upstream_cluster.name"]
    for sig, scan in (("logs", lr), ("spans", sr)):
        v = layoutcheck.verdict(scan, osmapping.body(sig))          # D-163: disable_objects holds every pair
        assert v["ok"] and all(m["disable_objects"] for m in v["maps"].values()), sig


def test_preload_check_fails_when_a_map_sets_no_disable_objects(tmp_path):
    """D-162: one shared index maps `a` from one document and then rejects `a.b` in another."""
    lf, sf = tmp_path / "logs.parquet", tmp_path / "spans.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("a", "1")], [("a.b", "2")]])]), lf)
    pq.write_table(pa.Table.from_batches([_spans([[("x", "1")], [("x.y", "2")]])]), sf)
    lv = layoutcheck.verdict(layoutcheck.scan_files([str(lf)], "logs"), _no_dobj("logs"))
    sv = layoutcheck.verdict(layoutcheck.scan_files([str(sf)], "spans"), _no_dobj("spans"))
    assert not lv["ok"] and lv["maps"]["log_attributes"]["conflicts"] == ["a | a.b"]
    assert not sv["ok"] and sv["maps"]["span_attributes"]["conflicts"] == ["x | x.y"]
    assert layoutcheck.failures({"logs": lv})[0].startswith("logs log_attributes: a | a.b (both keys in the dataset")
    one = osmapping.body("spans")                                   # one map without it fails, the others pass
    one["mappings"]["properties"]["events"]["properties"]["attributes"].pop("disable_objects")
    ev = layoutcheck.verdict({"signal": "spans", "maps": {"events": {"prefix_pairs": ["e | e.f"]},
                                                          "span_attributes": {"prefix_pairs": ["x | x.y"]}}}, one)
    assert ev["maps"]["events"]["conflicts"] == ["e | e.f"] and ev["maps"]["span_attributes"]["conflicts"] == []


def test_preload_check_passes_an_xs_shaped_layout(tmp_path):
    lf, sf = tmp_path / "logs.parquet", tmp_path / "spans.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("context", "x"), ("context.total", "1.5")], [("userId", "u")]],
                                                res_attrs=[[("service.name", "cart"), ("k8s.pod.name", "p")]] * 2)]),
                   lf)
    pq.write_table(pa.Table.from_batches([_spans([[("upstream_cluster", "a"), ("upstream_cluster.name", "b")],
                                                  [("db.system", "x")], [("db.system.name", "y")]])]), sf)
    assert layoutcheck.verdict(layoutcheck.scan_files([str(lf)], "logs"), osmapping.body("logs"))["ok"]
    assert layoutcheck.verdict(layoutcheck.scan_files([str(sf)], "spans"), osmapping.body("spans"))["ok"]


def test_preload_check_passes_clean_data_and_caches(tmp_path, monkeypatch):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_spans([[("http.route", "/a")]])]), f)
    import obench.context as ctx
    monkeypatch.setattr(ctx, "files_for", lambda ds, s: [str(f)] if s == "spans" else [])
    ds = {"root": str(tmp_path), "manifest": {"files": [{"path": f.name}]}}
    assert os_bulk.preload_check(ds, ["spans"])["ok"]
    assert (tmp_path / "layoutcheck-v3.json").exists()


def test_preload_check_refuses_a_conflict(tmp_path, monkeypatch):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("a", "1"), ("a.b", "2")]])]), f)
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


def test_mapping_gate_passes_template_fields_and_fails_other_types():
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


def test_g22_is_a_gate_of_the_load_unit(tmp_path):
    (tmp_path / "mapping-check.json").write_text(json.dumps({"gate": "G-22", "status": "fail", "detail": "x"}))
    r = {x["gate"]: x for x in gates.evaluate(str(tmp_path), {"type": "ingest"})}["G-22"]
    assert r["status"] == "fail" and r["blocking"]
    assert "G-22" not in {x["gate"] for x in gates.evaluate(str(tmp_path), {"type": "serial"})}


# ------------------------------------------------------------------------------------------------ row check
def test_row_check_counts_the_captured_route_and_no_session(tmp_path):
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


def test_span_queries_read_the_maps(cat):
    for qid in ("Q5", "Q24", "Q43"):
        t = cat.get(qid).text("os", "ppl")
        assert "span_attributes.`http.route`" in t and "http_route =" not in t, qid
    q14 = cat.get("Q14")
    assert "service_version = resource_attributes.`service.version`" in q14.text("os", "ppl")
    assert "resource_attributes.`service.version` AS service_version" in q14.text("os", "sql")
    for qid in cat.ids():                                            # D-163: no @ key anywhere
        assert "@route" not in (cat.get(qid).text("os", "ppl") or "") + (cat.get(qid).text("os", "sql") or "")
    for qid in cat.ids():
        q = cat.get(qid)
        for lang in ("ppl", "sql"):
            t = q.text("os", lang) or ""
            assert "session_id" not in t and "http_route" not in t, (qid, lang)
        assert "obench.session_id" not in (q.text("ch", "chsql") or "") + (q.text("cs", "chsql") or ""), qid


def test_q23_is_l11(cat):
    q = cat.get("Q23")
    assert q.meta["source"] == "L11" and "covers" not in q.meta and q.title == "Daily distinct traces over 7 days"
    assert "distinct_count_approx(trace_id) as traces" in q.text("os", "ppl")          # D-250
    assert "parent_span_id" not in q.text("os", "ppl")
    assert "uniq(TraceId) AS traces" in q.text("ch", "chsql") and "uniq(TraceId) AS traces" in q.text("cs", "chsql")
    assert q.equivalence == {"rule": "exact_set_keys", "keys": ["day"], "metrics": {"traces": "distinct"}}


def test_t1_sort_candidate_names_no_object_leaf():
    import yaml
    doc = yaml.safe_load((REPO / "plans" / "T1-candidates.yaml").read_text())
    c = next(x for x in doc["systems"]["os"] if x["id"] == "os-sort")
    assert c["settings"]["index_settings"]["logs"]["index.sort.field"] == ["service_name", "severity.number",
                                                                           "@timestamp"]


def test_route_pool_leaves_out_routes_no_captured_span_carries():
    import yaml
    from obench import render
    spec = yaml.safe_load((REPO / "queries" / "catalog" / "params.yaml").read_text())["pools"]
    assert spec["route"]["exclude"] == ["/api/data/"]
    doc = {"frontend_routes": [{"value": v} for v in ("/api/cart", "/api/data/", "/api/checkout", "/a", "/b")],
           "reserved": {"first_run": {"frontend_routes": ["/api/data/", "/b"]}}}
    ls = render.Pools({"route": spec["route"]}, doc).lists("route")
    assert "/api/data/" not in ls["hot"] and ls["first_run"] == ["/b"]


def test_spans_store_start_and_duration_only():
    from obench.report import targetmap
    assert "end_timestamp" not in osmapping.body("spans")["mappings"]["properties"]
    d = list(docs(_spans([[]]), "spans", layout="typed"))[0]
    assert "end_timestamp" not in d and d["duration_ns"] == 10
    row = [r for r in targetmap.pairs("spans", "cs") if r[0] == "end_timestamp"]
    assert row and row[0][1] == "(not stored)" and "D-159" in row[0][4]


def test_access_lines_counted_from_the_generator_and_the_body(tmp_path):
    f = tmp_path / "l.parquet"
    b = _logs([[], [], []])
    i = b.schema.names.index("logtype")
    cols = list(b.columns)
    cols[i] = pa.array(["access", "app", "access"])
    pq.write_table(pa.Table.from_batches([pa.RecordBatch.from_arrays(cols, names=b.schema.names)]), f)
    tot = rowcheck.expected_signal([str(f)], "logs", tmp=str(tmp_path))["totals"]
    assert tot["access_lines"] == 2 and "logtype" not in tot and "http_status" not in tot and "user_id" not in tot


def test_q40_and_the_sample_rows_return_no_logtype():
    cat = catalog.load()
    for qid in ("Q3", "Q33", "Q39", "Q40"):
        assert "attributes.logtype" not in (cat.get(qid).equivalence.get("columns") or []), qid
    q40 = cat.get("Q40")
    assert "logtype" not in q40.text("os", "ppl") and "logtype" not in q40.text("cs", "chsql")
    assert len(q40.equivalence["columns"]) == 11
    assert "logtype" not in cat.get("Q3").macros["l_all"]


# ------------------------------------------------------------------------------------------------ G-22, stricter (D-162)
def _problems(sig, mutate):
    live = _live(sig)
    mutate(live["properties"])
    return osmapping.check(osmapping.body(sig), live)["problems"]


def test_g22_passes_the_file_as_written():
    for sig in ("logs", "spans"):
        assert osmapping.check(osmapping.body(sig), _live(sig))["ok"], sig


def test_g22_fails_a_listed_field_missing_live():
    p = _problems("logs", lambda pr: pr["attributes"]["properties"].pop("code.line.number"))
    assert any("attributes.code.line.number: listed in the schema file, missing" in x for x in p)


def test_g22_fails_an_object_of_another_kind_or_dynamic():
    def nested(pr):
        pr["events"]["type"] = "object"
    assert any("events: object live, nested in the schema file" in x for x in _problems("spans", nested))

    def strict(pr):
        pr["span_attributes"]["dynamic"] = "strict"
    assert any("span_attributes: dynamic strict live" in x for x in _problems("spans", strict))


def test_g22_fails_changed_multi_fields_and_parameters():
    def nokw(pr):
        pr["body"].pop("fields")
    assert any("body: multi-fields {} live" in x for x in _problems("logs", nokw))

    def store(pr):
        pr["body"]["store"] = False
    assert any("body: store is False live, True in its rule" in x for x in _problems("logs", store))

    def ignore(pr):
        pr["attributes"]["properties"]["logtype"]["ignore_above"] = 256
    assert any("attributes.logtype: ignore_above is 256 live, 8191 in its rule" in x for x in _problems("logs", ignore))

    def listed(pr):
        pr["traceId"]["ignore_above"] = 100
    assert any("traceId: ignore_above is 100 live" in x for x in _problems("logs", listed))


# ------------------------------------------------------------------------------------------------ disable_objects (D-163)
def test_both_bodies_set_disable_objects_on_every_attribute_map():
    for sig, paths in (("logs", ["resource.attributes", "attributes"]),
                       ("spans", ["resource_attributes", "span_attributes", "events.attributes"])):
        nm = osmapping.node_map(osmapping.body(sig)["mappings"]["properties"])
        assert all(nm[p].get("disable_objects") is True for p in paths), sig
        assert [p for p, n in nm.items() if n.get("disable_objects")] == paths, sig


def test_g22_fails_a_map_without_disable_objects():
    def off(pr):
        pr["span_attributes"].pop("disable_objects")
    assert any("span_attributes: disable_objects False live, True in the schema file" in x
               for x in _problems("spans", off))


def test_g22_takes_flat_dotted_keys_under_a_map():
    live = _live("spans", extra={"upstream_cluster": {"type": "keyword", "ignore_above": 8191},
                                 "upstream_cluster.name": {"type": "keyword", "ignore_above": 8191}})
    r = osmapping.check(osmapping.body("spans"), live)
    assert r["ok"], r["problems"]
    assert r["fields"]["span_attributes.upstream_cluster"] == r["fields"]["span_attributes.upstream_cluster.name"]


def test_map_keys_are_written_map_backtick_key_and_grouped_keys_are_named_first():
    import re
    cat = catalog.load()
    bad = []
    for qid in cat.ids():
        for lang in ("ppl", "sql"):
            t = cat.get(qid).text("os", lang) or ""
            stages = t.split("|")[1:] if lang == "ppl" else [t]
            for st in stages:
                for m in re.finditer(r"(?<![\w.`])(?:[a-z]\.)?(?:resource\.attributes|attributes|resource_attributes|"
                                     r"span_attributes)\.[A-Za-z_][\w.]*\.[\w.]+", st):
                    bad.append((qid, lang, m.group(0)))
    assert not bad, bad                         # a dotted key unquoted is not found on a disable_objects map
    q8 = cat.get("Q8").text("os", "ppl")
    assert "eval `resource.attributes.k8s.pod.name` = resource.attributes.`k8s.pod.name`" in q8
    assert "by `resource.attributes.k8s.pod.name`" in q8 and "sort - n, `resource.attributes.k8s.pod.name`" in q8

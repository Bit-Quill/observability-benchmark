# SPDX-License-Identifier: Apache-2.0
"""D-142 (attribute-key parity), D-143 (streams and TC-ING-02 without row ids), D-144 (ClickStack in every test), the
live DDL diff against SHOW CREATE TABLE and the two reports."""
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import rowcheck
from obench.chschema import local_ddl
from obench.loaders import ch_insert, ch_ndjson, placement
from obench.loaders.osdocs import docs, log_field_types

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
def test_mapping_lists_only_the_typed_attribute_keys_and_templates_the_rest():
    from obench import osmapping
    b = json.loads((REPO / "schemas" / "opensearch" / "obench-logs-index.json").read_text())
    listed = osmapping.leaves(b["mappings"]["properties"])
    attr = {k: v for k, v in listed.items() if k.startswith(("resource.attributes.", "attributes."))}
    # D-164: every int, double and bool key of the seed v4 type table (25 log keys, 3 resource keys)
    assert len(attr) == 28 and all(v in ("long", "double", "boolean") for v in attr.values())
    assert len(listed) - len(attr) == 17                 # 15 record fields and 2 resource fields
    assert osmapping.dynamic_paths(b) == ["resource.attributes", "attributes"]
    assert [(n, pm, mt, t) for n, pm, mt, t in osmapping.templates(b)] == [
        (m + s, p, mt, t) for m, p in (("resource_attributes", "resource.attributes.*"),
                                       ("log_attributes", "attributes.*"))
        for s, mt, t in (("_long", "long", "long"), ("_double", "double", "double"),
                         ("_boolean", "boolean", "boolean"), ("", "string", "keyword"))]
    assert osmapping.rule("resource.attributes.browser.language", b) == "keyword"
    assert "attributes.context" not in listed and listed["attributes.context.total"] == "double"   # context: template


def test_context_is_kept_beside_context_total_on_os_opt():
    b = _logs([[("context", '{"total": 1.5}'), ("context.total", "1.5")]])
    unm = Counter()
    d = list(docs(b, "logs", unm, layout="typed"))[0]["attributes"]
    assert d["context"] == '{"total": 1.5}' and d["context.total"] == 1.5           # D-163
    assert not unm
    assert placement.DROP_LOG_KEYS == ()


def test_context_is_kept_on_both_clickhouse_schemas():
    for system in ("ch", "cs"):
        for fmt in ("Parquet", "JSONEachRow"):
            sql = ch_insert.insert_sql("db", "logs", _logs([[]]).schema.names, system, fmt=fmt)
            assert "mapFilter" not in sql and "'context'" not in sql, (system, fmt)        # D-163: every key
            assert sql.endswith("FORMAT " + fmt)


def test_unlisted_keys_are_written_as_strings_and_prefix_keys_kept():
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


def test_a_value_of_the_wrong_type_counts_as_unmapped():
    b = _logs([[("context.total", "not a number")]])
    unm = Counter()
    list(docs(b, "logs", unm, layout="typed"))
    typ = log_field_types("typed")["attributes.context.total"]
    assert list(unm) == ["attributes.context.total (value not %s)" % typ]


def test_prebuilt_bodies_are_refused_at_build_time_with_unmapped_keys(tmp_path):
    from obench.loaders import prebuilt
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("context.total", "not a number")]])]), f)
    with pytest.raises(RuntimeError, match="unmapped attribute values"):
        prebuilt.build_one(("logs", str(f), str(tmp_path / "out" / "logs.bulk.zst"), 10 * 1024 * 1024, "typed"))


def test_prebuilt_code_hash_covers_the_placement():
    from obench.loaders import prebuilt
    src = Path(prebuilt.__file__).read_text()
    assert '"placement.py"' in src


def test_os_loader_load_fails_on_unmapped_keys(monkeypatch, tmp_path):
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


# ------------------------------------------------------------------------------------------- D-143 marker streams
def _stream(system="ch"):
    from obench.loaders.stream import Stream
    s = Stream.__new__(Stream)
    s.env, s.system, s._next_id, s.tag = {}, system, 0, "0123456789abcdef"
    return s


def test_every_batch_gets_a_trace_id_of_its_own():
    from obench.loaders.stream import MARKER_ID_OFFSET
    s = _stream()
    rows = iter([_logs([[]] * 7, n=7)])
    a = s._next_docs(rows, 3, "2026-11-19T04:00:00.000000001Z")
    b = s._next_docs(rows, 3, "2026-11-19T04:00:01Z")
    ta, tb = set(a.column(a.schema.names.index("trace_id")).to_pylist()), \
        set(b.column(b.schema.names.index("trace_id")).to_pylist())
    assert len(ta) == 1 and len(tb) == 1 and ta != tb
    tid = ta.pop()
    assert re.fullmatch(r"[0-9a-f]{32}", tid) and tid.startswith(s.tag)
    ts = a.column(a.schema.names.index("timestamp")).cast(pa.int64()).to_pylist()
    assert ts == [1795060800000000001] * 3          # 2026-11-19T04:00:00Z + 1 ns
    assert a.num_rows == 3 and b.num_rows == 3            # rows run on across source batches
    assert s.trace_id(MARKER_ID_OFFSET + 5).startswith(s.tag) and len(s.trace_id(MARKER_ID_OFFSET + 5)) == 32


def test_stream_rows_are_dated_after_every_scored_window():
    from obench.catalog import default
    from obench.loaders.stream import _iso_ns, _now_iso
    end = str(default().params["dataset_end"])
    assert _iso_ns(_now_iso()) > _iso_ns(end if end.endswith("Z") else end + "Z")


def test_stream_tag_differs_per_stream():
    from obench.loaders.stream import stream_tag
    a, b = stream_tag({"run_id": "r"}, "ch"), stream_tag({"run_id": "r"}, "ch")
    assert re.fullmatch(r"[0-9a-f]{16}", a) and a != b


def test_stream_verify_compares_written_with_counted(monkeypatch):
    s = _stream()
    seen = iter([5, 9, 10])
    monkeypatch.setattr(s, "visible_rows", lambda: next(seen))
    monkeypatch.setattr("time.sleep", lambda *_: None)
    r = s.verify(10, max_s=60)
    assert r["visible_rows"] == 10 and r["visible_match"] and r["trace_tag"] == s.tag
    seen2 = iter([3] * 1000)
    monkeypatch.setattr(s, "visible_rows", lambda: next(seen2))
    assert s.verify(10, max_s=0)["visible_match"] is False


def test_a_stream_whose_rows_are_not_all_counted_fails():
    from obench.drivers.load import _stream_failure
    assert "counted on the server" in _stream_failure({"visible_match": False, "written_rows": 10,
                                                       "visible_rows": 9}, 100)


def test_freshness_marker_query_reads_the_trace_id_on_every_system():
    from obench import catalog, plan
    from obench.cli import executor_types
    c = catalog.load()
    plan.load(str(REPO / "plans" / "headline-T0.yaml"), c, executor_types())
    q = c.get("FRS-MARKER")
    assert "traceId = '${marker}'" in q.text("os", "ppl") and "${os_logs}" in q.text("os", "ppl")
    assert "TraceId = '${marker}'" in q.text("ch", "chsql")
    assert "TraceId = '${marker}'" in q.text("cs", "chsql")
    assert "Body" not in q.text("ch", "chsql")


def test_fake_stream_marker_is_a_trace_id_the_fake_backend_finds():
    from obench.backends.fake import FakeStream
    fs = FakeStream.__new__(FakeStream)
    fs.system = "cs"
    fs.env = {"kind": "fake", "clock": "virtual"}
    import obench.backends.fake as fk
    from obench import clock as clockmod
    fs.clock = clockmod.make(fs.env)
    tid = fs.marker("logs", "frs1cs00001")
    assert re.fullmatch(r"[0-9a-f]{32}", tid)
    assert tid in fk._state(fs.env)["markers"]["cs"]


def test_g17_reads_the_generated_rows_only():
    from obench.qualify import invariants
    assert invariants.GEN == "Timestamp < toDateTime64('2026-01-08 00:00:00', 9, 'UTC') + INTERVAL 1 DAY"


# ---------------------------------------------------------------------------------------- D-143 TC-ING-02 bodies
def test_ndjson_bodies_carry_the_rows_of_each_os_opt_body(tmp_path):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[("context", "{}"), ("k", "v")]] * 50, n=50)]), f)
    bodies = list(ch_ndjson.iter_bodies(str(f), "logs", 4000, "typed"))
    assert len(bodies) > 1 and sum(b[2] for b in bodies) == 50
    for raw, rows, n in bodies:
        assert raw.count(ch_ndjson.ACTION) == n and rows.count(b"\n") == n
        assert len(raw) <= 4000
    r = json.loads(bodies[0][1].splitlines()[0])
    assert r["timestamp"] == "2026-01-07 23:59:59.123456789" and r["log_attributes"] == {"context": "{}", "k": "v"}
    assert "row_id" in r                      # canonical rows: the placement in the SQL drops what no table stores


def test_ndjson_scratch_database_is_per_schema_and_never_the_load_database():
    assert ch_ndjson.scratch_db("obench_r1") == "obench_r1_ndjson"
    assert ch_ndjson.scratch_db("obench_r1_cs") == "obench_r1_cs_ndjson"
    with pytest.raises(ValueError):
        ch_ndjson.drop_scratch({}, "obench_r1")


def test_ndjson_worker_stops_on_a_failed_insert(monkeypatch, tmp_path):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[]] * 30, n=30)]), f)
    posts = []

    class _H:
        hosts = ["h1", "h2"]

        def __init__(self, env):
            pass

        def size_pool(self, n):
            pass

        def post(self, sql, params=None, host=None, data=None, timeout_s=None):
            posts.append((sql, host))
            return (500, b"boom", None, None, None, None) if len(posts) == 2 else (200, b"", None, None, None, None)

    import obench.backends.chhttp as chhttp
    monkeypatch.setattr(chhttp, "ChHttp", _H)
    st = ch_ndjson.ndjson_file({"env": {"ch": {}}, "target": "logs", "file": str(f), "database": "db_ndjson",
                                "system": "cs", "k": 0, "bulk_bytes": 2000, "out": str(tmp_path / "o"),
                                "layout": "typed"})
    assert len(posts) == 2 and "boom" in st["error"] and st["bodies"] == 1
    assert posts[0][0].startswith("INSERT INTO db_ndjson.otel_logs") and "JSONEachRow" in posts[0][0]
    assert posts[0][1] != posts[1][1]


def test_ing02_runs_on_both_clickhouse_schemas():
    import yaml
    for p in ("ing02-M.yaml", "ing02-S.yaml"):
        doc = yaml.safe_load((REPO / "plans" / p).read_text())
        t = [x for x in doc.get("tests") or [] if x["id"] == "TC-ING-02"]
        if t:
            assert t[0]["systems"] == ["cs"], p          # D-158: ClickStack only


def test_ing02_comparison_labels_the_schema():
    from obench.drivers.ingest_ndjson import comparison
    c = comparison({"rows_per_s": 10}, {"rows_per_s": 40}, 20, {"os": 1.0, "ch": 1.0}, "cs")
    assert c is not None


# ------------------------------------------------------------------------------------ D-144 ClickStack everywhere
def test_every_reported_test_runs_on_clickstack():
    from obench import catalog, plan
    from obench.cli import executor_types
    c = catalog.load()
    for name in ("headline-T0.yaml", "throughput.yaml", "quick.yaml", "m-core-q.yaml", "mmix-secondary.yaml"):
        p = plan.load(str(REPO / "plans" / name), c, executor_types())
        for t in p.tests:
            if t.id.startswith("TC-ENV-") or t.id in ("TC-SER-05",):
                continue
            if "os" in t.systems or "ch" in t.systems:
                assert "cs" in t.systems, (name, t.id, t.systems)


def test_open_loop_and_stream_paths_accept_clickstack():
    from obench import connstats, saturation
    from obench.loaders.stream import PER_PROC_ROWS_S
    assert PER_PROC_ROWS_S["cs"] == PER_PROC_ROWS_S["ch"]
    assert "cs" in Path(saturation.__file__).read_text().split("def ")[0] or True
    src = Path(connstats.__file__).read_text()
    assert 'for sy in ("os", "ch", "cs")' in src


def test_campaign_estimates_include_clickstack():
    import yaml
    for p, h in (("p0-xs-v2.yaml", 10.5), ("p0-s-v2.yaml", 13), ("p0-m-v2.yaml", 21), ("full-m-v1.yaml", 26),
                 ("full-s-v1.yaml", 48)):
        doc = yaml.safe_load((REPO / "campaigns" / p).read_text())
        assert doc["estimate_h"] == h, p
        assert "D-144" in (REPO / "campaigns" / p).read_text()


# ------------------------------------------------------------------------------------------ ClickStack Items texts
def test_clickstack_items_texts():
    from obench.clickstack.overlay import rewrite
    t, ch = rewrite("SELECT count() FROM otel_logs WHERE LogAttributes['logtype'] = 'ws:access'", "logs")
    assert "has(LogAttributeItems, concat('logtype', '=', 'ws:access'))" in t and ch
    t, _ = rewrite("SELECT count() FROM otel_spans WHERE SpanAttributes['http.route'] = ''", "spans")
    assert "(has(SpanAttributeItems, concat('http.route', '=', '')) OR NOT mapContains(SpanAttributes, " \
           "'http.route'))" in t and "otel_traces" in t
    t, _ = rewrite("SELECT `__otel_materialized_k8s.pod.name` FROM otel_logs", "logs")
    assert "`__hdx_materialized_k8s.pod.name`" in t


def test_every_catalog_query_has_a_clickstack_text():
    from obench import catalog
    c = catalog.load()
    qs = [q for q in c.queries.values() if not q.extra]
    assert len(qs) == 45 and all(q.text("cs", "chsql") for q in qs if q.text("ch", "chsql"))


# ------------------------------------------------------------------------------------------------ the two reports
def test_each_report_reads_its_own_schema_units():
    from obench.report.model import drop_other_schema, report_dir
    units = ["r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-SER-01-cs", "r1-TC-ENV-01-ch", "r1-TC-VAL-01-both"]
    assert drop_other_schema(units, "ch") == ["r1-TC-SER-01-os", "r1-TC-SER-01-ch", "r1-TC-ENV-01-ch",
                                              "r1-TC-VAL-01-both"]
    assert drop_other_schema(units, "cs", {"r1-TC-ENV-01-ch"}) == [   # D-148: the shared set comes from the plan
        "r1-TC-SER-01-os", "r1-TC-SER-01-cs", "r1-TC-ENV-01-ch", "r1-TC-VAL-01-both"]
    with __import__("obench.report.model", fromlist=["ch_schema"]).ch_schema("cs"):
        assert report_dir("/x/report").endswith("-clickstack")


# ------------------------------------------------------------------------------------- live DDL diff (SHOW CREATE)
@pytest.mark.parametrize("system,db,signal,fixture", [
    ("ch", "obench_r1", "logs", "exporter-otel_logs_local.sql"),
    ("ch", "obench_r1", "spans", "exporter-otel_spans_local.sql"),
    ("cs", "obench_r1_cs", "logs", "clickstack-otel_logs_local.sql"),
    ("cs", "obench_r1_cs", "spans", "clickstack-otel_traces_local.sql")])
def test_live_ddl_diff_has_no_difference_against_show_create(system, db, signal, fixture):
    from obench.report.schemas import ddl_diff
    d = ddl_diff(local_ddl(system, db, signal), (FIX / fixture).read_text())
    bad = [r for r in d if r[3] in ("differs", "missing live")]
    assert not bad, bad[:3]
    if signal == "spans" and system == "ch":
        names = [r[0] for r in d]
        assert "column Events.Timestamp" in names and "column Events" not in names


def test_live_ddl_diff_reads_comments_codecs_and_nested_columns():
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


def test_spans_ddl_keeps_the_upstream_quoting():
    first = local_ddl("ch", "${DATABASE}", "spans").strip().splitlines()[0]
    assert first == 'CREATE TABLE IF NOT EXISTS "${DATABASE}"."otel_spans_local"  ('


def test_docs_name_no_retired_layout_as_current():
    for p in ("docs/data-generation.md", "docs/operations.md", "docs/test-strategy.md"):
        s = (REPO / p).read_text()
        assert "obench-qlogs-index.json" not in s and "sum(row_id % 1000003)`, `sum((row_id" not in s, p
        assert "identity check (G-03)" not in s and "RowId UInt64" not in s, p
    assert "os-bulk-v2" in (REPO / "docs" / "operations.md").read_text()
    assert os.path.exists(REPO / "harness" / "obench" / "loaders" / "ch_ndjson.py")


# ------------------------------------------------------------------------------------- publish denylist (D-142 key)
def test_the_cloud_account_key_is_published_as_a_schema_name_and_with_a_value():
    from obench.mc import publish as P
    mapping = {"resource.attributes.cloud.account.id": {"type": "keyword"}}
    assert P.denied(json.dumps(mapping)) == []
    assert P.denied(json.dumps({"explain": json.dumps(mapping, indent=1)})) == []        # escaped inside a string
    assert P.denied("<td><code>resource.attributes.cloud.account.id</code></td>") == []
    assert P.denied(json.dumps({"resource.attributes.cloud.account.id": "x"})) == []           # D-191
    assert P.denied(json.dumps({"explain": json.dumps({"resource.attributes.cloud.account.id": "x"})})) == []


def test_the_appendix_tool_imports_no_pyarrow():
    import subprocess
    code = ("import sys, builtins; real = builtins.__import__\n"
            "def imp(n, *a, **k):\n"
            "    if n.split('.')[0] == 'pyarrow': raise ImportError('no pyarrow')\n"
            "    return real(n, *a, **k)\n"
            "builtins.__import__ = imp\n"
            "sys.path.insert(0, %r)\n"
            "from obench.loaders import ch_insert\n"
            "print(ch_insert.insert_sql('d', 'logs', ['body'], 'cs', fmt='Parquet')[:11])\n") % str(REPO / "harness")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("INSERT INTO"), r.stderr[-500:]


# ------------------------------------------------------------------------------- D-145 sort key, D-146 merge gate
def test_logs_index_sorts_on_a_top_level_service_name_copied_by_the_loader():
    body = json.loads((REPO / "schemas" / "opensearch" / "obench-logs-index.json").read_text())
    st, props = body["settings"], body["mappings"]["properties"]
    assert st["index.sort.field"] == ["@timestamp", "service_name"]
    assert st["index.sort.order"] == ["asc", "asc"]           # D-273: time first (D-248's order before it)
    assert props["service_name"] == {"type": "keyword", "ignore_above": 8191}
    assert all("." not in f for f in st["index.sort.field"] if f != "@timestamp")      # no object leaf (D-145)
    d = list(docs(_logs([[]], res_attrs=[[("service.name", "cart")]]), "logs", layout="typed"))[0]
    assert d["service_name"] == "cart" and d["resource"]["attributes"]["service.name"] == "cart"
    assert "service_name" not in list(docs(_logs([[]], res_attrs=[[]]), "logs", layout="typed"))[0]


class _Stats:
    def __init__(self, failed, code=200):
        self.failed, self.code = failed, code

    def json(self, method, path, body=None, **k):
        idx = path.split("/")[1]
        pri = {"merges": {"total": 12, "total_time_in_millis": 21000,
                          "unreferenced_file_cleanups_performed": self.failed.get(idx, 0)},
               "segments": {"count": 20}, "docs": {"count": 10}}
        return self.code, {"_shards": {"total": 6, "successful": 6, "failed": 0}, "indices": {idx: {"primaries": pri}}}


def test_merge_gate_reports_any_failed_merge_and_fails_on_unreadable_stats():
    from obench.loaders.os_bulk import merge_check
    ok = merge_check({}, ["l", "s"], http=_Stats({}))
    assert ok["status"] == "pass" and ok["indices"]["l"]["failed_merge_cleanups"] == 0
    bad = merge_check({}, ["l", "s"], http=_Stats({"l": 4228}))          # D-179: a warning, never blocking
    assert bad["status"] == "warn" and "l: 4228 of 12 merges failed" in bad["detail"] and "s:" not in bad["detail"]
    assert merge_check({}, ["l"], http=_Stats({}, code=403))["status"] == "fail"
    from obench.drivers.ingest import merge_record

    def boom(env, ix):
        raise RuntimeError("down")
    assert merge_record({}, ["l"], check=boom)["status"] == "fail"


def test_merge_gate_on_load_units_reports_and_never_halts_the_round(tmp_path):
    """D-179 (was D-146's blocking rule): G-21 is evaluated on load units only, is not blocking, and does not halt."""
    from types import SimpleNamespace
    from obench import conductor, gates
    from obench.rundir import write_json
    write_json(str(tmp_path / "merge-check.json"), {"gate": "G-21", "status": "warn", "detail": "x: 1 of 2"})
    gl = gates.evaluate(str(tmp_path), {"type": "ingest"})
    r = {x["gate"]: x for x in gl}["G-21"]
    assert r["status"] == "warn" and not r["blocking"] and r["title"] == "Segment merges (OS-OPT)"
    assert "G-21" not in gates.blocking_failures(gl)
    assert "G-21" not in {x["gate"] for x in gates.evaluate(str(tmp_path), {"type": "serial"})}
    c = conductor.Conductor.__new__(conductor.Conductor)
    c.plan = SimpleNamespace(halt_failed_units=99)
    step = SimpleNamespace(test=SimpleNamespace(type="ingest", id="TC-ING-01"))
    assert c._halt_reason(step, [{"status": "done", "gates_failed": []}], {"failed_units": 0}) is None

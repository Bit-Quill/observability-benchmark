# SPDX-License-Identifier: Apache-2.0
"""D-125: the reports show every schema definition as written and as live: the live ClickHouse capture, the repo vs
live diff, the canonical Parquet schema, the generated field map and its completeness check, the pod-name label."""
import json
import os
import re

import pytest

from obench.catalog import REPO_ROOT
from obench.drivers import ingest
from obench.loaders import ch_insert
from obench.qualify import chinfo
from obench.report import envinfo, schemas

from test_d117_envinfo import V, _checks, _run, _w

DB = "obench_r1"


def _live_local(db, target, mutate=None):
    """What SHOW CREATE TABLE returns for the loader's _local table: the repo statement in the server's format
    (backticks, no IF NOT EXISTS, every index with the GRANULARITY the server writes out)."""
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    cols = dict(p["columns"])
    if mutate:
        mutate(cols)
    lines = ["    `%s` %s" % (c, cols[c]) for c in p["column_order"]]
    lines += ["    INDEX %s %s GRANULARITY 1" % (k, v) for k, v in p["indices"].items()]
    t = ch_insert.table("ch", target)
    cl = p["clauses"]
    return ("CREATE TABLE %s.%s_local\n(\n%s\n)\nENGINE = %s\nPARTITION BY %s\nORDER BY %s\nSETTINGS %s" % (
        db, t, ",\n".join(lines), cl["ENGINE"], cl["PARTITION BY"], cl["ORDER BY"],
        ", ".join("%s = %s" % kv for kv in p["settings"].items())))


def _live_dist(db, target, key=None):
    from obench.chschema import SHARD_KEY
    key = key or (SHARD_KEY[target] if isinstance(SHARD_KEY, dict) else SHARD_KEY)
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    t = ch_insert.table("ch", target)
    return "CREATE TABLE %s.%s\n(\n%s\n)\nENGINE = Distributed('obench', '%s', '%s_local', %s)" % (
        db, t, ",\n".join("    `%s` %s" % (c, p["columns"][c]) for c in p["column_order"]), db, t, key)


def _cols(db, target, name):
    p = schemas.parse_ddl(ch_insert.local_ddl(db, target))
    out = []
    for c in p["column_order"]:
        typ = re.sub(r"\s*COMMENT\s*'[^']*'", "", re.sub(r"\s*CODEC\(.*$", "", p["columns"][c]))
        codec = (re.search(r"(CODEC\(.*\))$", p["columns"][c]) or [None, ""])[1]
        kind, expr = "", ""
        m = re.match(r"(.*?)(MATERIALIZED|ALIAS|DEFAULT)\s*(.*)$", typ)
        if m:                               # system.columns: type, default_kind, default_expression apart
            typ, kind, expr = m.group(1).strip(), m.group(2), m.group(3).strip()
        out.append([db, name, c, typ, kind, expr, codec])
    return out


def _raw_node(db=DB, mutate=None, version="26.10.5.57", server=None):
    tables, cols, create = [], [], {}
    for target in ("logs", "spans"):
        t = ch_insert.table("ch", target)
        tables.append([db, t, "Distributed", "", "", "", None, None])
        tables.append([db, t + "_local", "MergeTree", "toDate(Timestamp)", "ServiceName", "ServiceName",
                       "3336480", "123456789"])
        cols += _cols(db, target, t) + _cols(db, target, t + "_local")
        create["%s.%s" % (db, t)] = _live_dist(db, target)
        create["%s.%s_local" % (db, t)] = _live_local(db, target, mutate)
    return {"ident": [[version, "Etc/UTC"]], "tables": tables, "columns": cols,
            "indices": (["database", "table", "name", "type", "expr", "granularity", "type_full"],
                        [[db, "otel_logs_local", "idx_lower_body", "text", "lower(Body)", "1",
                          "text(tokenizer = 'splitByNonAlpha')"]]),
            "clusters": [["obench", "1", "1"], ["obench", "2", "1"], ["obench", "3", "1"]],
            "settings": (["name", "value", "tier"], [["default_format", "JSONCompact", "Production"]]),
            "merge_tree_settings": (["name", "value", "tier"], [["max_bytes_to_merge_at_max_space_in_pool",
                                                                  "161061273600", "Production"]]),
            "server_settings": (["name", "value"], server if server is not None else [["listen_host", "0.0.0.0"]]),
            "create": create}


def _pq():
    """The canonical schema as the loader expects it (every column it reads)."""
    sig = {}
    for k, v in schemas.loader_columns().items():
        sig[k] = {"files": 11 if k == "logs" else 10, "same_in_all_files": True, "differs": [],
                  "columns": [[s, "string", True] for s, _c, _t in v]}
    return {"tier": "S", "signals": sig}


def _rec(db=DB, nodes=3, **kw):
    from obench.redact import scrub_addresses
    pods = {"%s.otel_logs" % db: 2491, "%s.otel_spans" % db: 2803}
    return scrub_addresses(chinfo.build([_raw_node(db, **kw) for _ in range(nodes)], pods, _pq()),
                           keep_keys=("version",))


# ------------------------------------------------------------------ capture

def test_build_checks_every_node_and_keeps_counts():
    r = _rec()
    assert all(r["identity"].values()), r["identity"]
    t = r["tables"]["obench_r1.otel_logs_local"]
    assert t["same_on_all_nodes"] and t["total_rows"] == 3 * 3336480 and t["rows_per_node"] == [3336480] * 3
    assert r["nodes"][0]["clusters"] == {"obench": {"shards": 3, "replicas_per_shard": [1]}}
    assert r["nodes"][0]["settings_changed"][0]["set_by"] == "capture request"
    assert t["indices"][0]["type"] == "text(tokenizer = 'splitByNonAlpha')"


def test_a_node_with_another_ddl_is_flagged():
    raws = [_raw_node(), _raw_node(mutate=lambda c: c.update(Body="String CODEC(LZ4)")), _raw_node()]
    r = chinfo.build(raws)
    t = r["tables"]["obench_r1.otel_logs_local"]
    assert not t["same_on_all_nodes"] and t["differs_on"] == [2] and not r["identity"]["tables"]
    html = schemas.ch_live_html(r, {}, DB)
    assert "The nodes differ" in html and "differs on node(s) [2]" in html


def test_host_derived_memory_limit_is_shown_per_node_not_compared():
    raws = [_raw_node(server=[["max_server_memory_usage", str(v)], ["max_server_memory_usage_to_ram_ratio", "0.9"]])
            for v in (116878970368, 116677194393, 116912357481)]
    r = chinfo.build(raws)
    assert r["identity"]["settings"]
    html = schemas.ch_live_html(r, {}, DB)
    assert "Every node holds the same" in html and "116,677,194,393" in html and "116677194393" not in html
    raws[1]["server_settings"][1][1][1] = "0.8"
    assert not chinfo.build(raws)["identity"]["settings"]


class FakeCh:
    hosts = ["ip-10-0-0-31.us-west-2.compute.internal", "ip-10-0-0-32.us-west-2.compute.internal"]

    def __init__(self):
        self.raw = _raw_node(server=[["listen_host", "0.0.0.0"],
                                     ["interserver_http_host", "ip-10-0-0-31.us-west-2.compute.internal"],
                                     ["ldap_bind_password", "s3cret"], ["cluster_note", "acct 123456789012"]])
        self.sql = []

    def query(self, sql, host=None, timeout_s=None, database=None):
        self.sql.append(sql)
        r = self.raw
        if sql == chinfo.HAVE_SQL:
            return {"columns": ["table", "name"], "rows": [["settings", "tier"], ["merge_tree_settings", "tier"],
                                                           ["data_skipping_indices", "type_full"]]}
        if sql.startswith("SHOW CREATE TABLE"):
            k = sql.split()[-1].replace("`", "")
            return {"columns": ["statement"], "rows": [[r["create"][k]]]}
        if "uniqExact(`__otel_materialized_k8s.pod.name`)" in sql:
            return {"columns": ["n"], "rows": [[2491 if "otel_logs" in sql else 2803]]}
        for k in ("ident", "tables", "columns", "clusters"):
            if sql == chinfo.node_queries({"settings": {"tier"}})[k]:
                return {"columns": [], "rows": r[k]}
        for k in ("indices", "settings", "merge_tree_settings", "server_settings"):
            if sql in (chinfo.node_queries({"settings": {"tier"}, "merge_tree_settings": {"tier"},
                                            "data_skipping_indices": {"type_full"}})[k],
                       chinfo.node_queries({})[k]):
                return {"columns": r[k][0], "rows": r[k][1]}
        raise AssertionError(sql)


def test_capture_is_read_only_and_records_no_hosts_addresses_or_accounts(tmp_path):
    f = FakeCh()
    env = {"account": "123456789012", "ch": {"hosts": [{"private_dns": h, "private_ip": "10.0.0.31"}
                                                       for h in f.hosts]}}
    out = tmp_path / "a1" / "ch-tables.json"
    rec = chinfo.capture(env, str(out), note="backfill", http=f)
    assert all(re.match(r"(SELECT|SHOW CREATE TABLE)\b", s) for s in f.sql)          # read-only
    txt = out.read_text()
    assert "compute.internal" not in txt and "ip-10-" not in txt and "123456789012" not in txt
    assert not re.search(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])", txt.replace("26.10.5.57", ""))
    assert "s3cret" not in txt and "<hidden>" in txt
    assert rec["nodes"][0]["version"] == "26.10.5.57" and rec["nodes_count"] == 2 and rec["note"] == "backfill"
    assert rec["pods"] == {"obench_r1.otel_logs": 2491}      # the exporter's spans table has no pod column
    assert "error" in rec["parquet"]                       # this env names no dataset: recorded, not raised


def test_a_failed_capture_is_recorded_and_never_fails_the_load(tmp_path):
    def boom(env, path, tier=None):
        raise RuntimeError("no route")
    rec = ingest.capture_ch_tables({}, str(tmp_path), "S", capture=boom)
    assert "no route" in rec["error"] and "no route" in (tmp_path / "ch-tables.json").read_text()
    assert "No live ClickHouse capture" in schemas.ch_live_html(rec, {}, DB) and "no route" in \
        schemas.ch_live_html(rec, {}, DB)


def test_parquet_schema_reads_footers_and_flags_a_different_file(tmp_path):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq
    a, b, c = (str(tmp_path / n) for n in ("a.parquet", "b.parquet", "c.parquet"))
    pq.write_table(pa.table({"row_id": pa.array([1], pa.uint64()), "body": ["x"]}), a)
    pq.write_table(pa.table({"row_id": pa.array([2], pa.uint64()), "body": ["y"]}), b)
    pq.write_table(pa.table({"row_id": pa.array([3], pa.uint64())}), c)
    r = chinfo.parquet_schema({"logs": [a, b], "spans": [a, c]})
    assert r["logs"]["columns"] == [["row_id", "uint64", True], ["body", "string", True]]
    assert r["logs"]["same_in_all_files"] and not r["spans"]["same_in_all_files"] and r["spans"]["differs"] == ["c.parquet"]


# ------------------------------------------------------------------ repo vs live

def test_repo_ddl_equals_live_apart_from_what_clickhouse_writes_out():
    for target in ("logs", "spans"):
        d = schemas.ddl_diff(ch_insert.local_ddl(DB, target), _live_local(DB, target))
        bad = [x for x in d if x[3] in ("differs", "missing live")]
        assert not bad, bad
        assert any(x[3] == "added by ClickHouse" and x[4] == "GRANULARITY 1" for x in d) == (target == "logs" or any(
            x[0].startswith("index ") for x in d))
        assert sum(1 for x in d if x[0].startswith("column ")) == len(schemas.parse_ddl(
            ch_insert.local_ddl(DB, target))["columns"])


def test_a_changed_codec_or_shard_key_is_a_difference():
    d = schemas.ddl_diff(ch_insert.local_ddl(DB, "logs"),
                         _live_local(DB, "logs", lambda c: c.update(Body="String CODEC(LZ4)")))
    assert [x[0] for x in d if x[3] == "differs"] == ["column Body"]
    ok = schemas.dist_check(ch_insert.dist_ddl(DB, "logs", "obench"), _live_dist(DB, "logs"), _live_local(DB, "logs"))
    assert all(x[3] == "same" for x in ok), ok
    bad = schemas.dist_check(ch_insert.dist_ddl(DB, "logs", "obench"), _live_dist(DB, "logs", "rand()"),
                             _live_local(DB, "logs"))
    assert bad[0][3] == "differs"


def test_ch_check_counts_differences_and_html_says_so():
    r = _rec()
    c = schemas.ch_check(r, {}, DB)
    assert c["nodes_same"] and c["differences"] == 0 and c["added"] > 0
    html = schemas.ch_live_html(r, {}, DB)
    assert "Every node holds the same tables" in html and "equal the repository DDL" in html
    assert "ClickHouse v26.10.5.57" in html and "161,061,273,600" in html and "capture request" in html
    r2 = _rec(mutate=lambda c: c.update(Body="String CODEC(LZ4)"))
    # the local table's Body differs, and so the Distributed table's columns no longer equal the local table's
    assert "2 element(s) of the loader tables differ" in schemas.ch_live_html(r2, {}, DB)


# ------------------------------------------------------------------ field map

def _repo_maps():
    return schemas._mappings({}, REPO_ROOT)[0]


def test_field_map_is_complete_on_the_repo_schemas():
    pytest.importorskip("pyarrow")
    fm = schemas.field_map(schemas._repo_ch_columns(REPO_ROOT), _repo_maps())
    assert fm["issues"] == [], fm["issues"]
    logs = {r["column"]: r for r in fm["rows"]["logs"]}
    assert logs["timestamp"]["ch"][0] == "Timestamp" and logs["timestamp"]["os"]["obench-logs"] == ["@timestamp"]
    assert logs["trace_id"]["os"]["obench-logs"] == ["traceId"]
    assert logs["logtype"]["ch"][0] == "LogAttributes" and logs["logtype"]["os"]["obench-logs"] == ["attributes.logtype (dynamic template)"]
    assert "k8s_pod_name" not in logs and "row_id" not in logs      # not stored: the resource attributes hold it
    spans = {r["column"]: r for r in fm["rows"]["spans"]}
    assert spans["events"]["ch"][0] == "Events"
    assert set(spans["events"]["os"]["obench-spans"]) >= {"events.time", "events.name"}
    assert fm["indices"] == {"logs": ["obench-logs"], "spans": ["obench-spans"]}


def test_field_map_flags_a_loader_column_without_a_table_column(monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(ch_insert, "LOGS_INPUT", ch_insert.LOGS_INPUT + [("new_col", "String")])
    monkeypatch.setattr(ch_insert, "PLACEMENT", dict(ch_insert.PLACEMENT, logs=ch_insert.PLACEMENT["logs"] +
                                                       [("NewCol", "new_col", "new_col")]))
    fm = schemas.field_map(schemas._repo_ch_columns(REPO_ROOT), _repo_maps())
    assert ("ClickHouse otel_logs", "loader column NewCol has no column in the table", "the insert would fail") \
        in fm["issues"]


def test_field_map_flags_columns_and_fields_no_canonical_column_writes():
    pytest.importorskip("pyarrow")
    ch = schemas._repo_ch_columns(REPO_ROOT)
    ch["otel_spans"] = ch["otel_spans"] + [("Extra", "String")]
    maps = _repo_maps()
    maps["obench-logs"] = json.loads(json.dumps(maps["obench-logs"]))
    maps["obench-logs"]["properties"]["extra_field"] = {"type": "keyword"}
    fm = schemas.field_map(ch, maps)
    what = [(a, b) for a, b, _c in fm["issues"]]
    assert ("ClickHouse otel_spans", "column Extra (String) is unmapped") in what
    assert ("OS-OPT obench-logs", "field extra_field is unmapped") in what
    html = schemas.field_map_html(fm, "repo DDL", {"obench-logs": "repo file"})
    assert "2 issue(s)" in html and "unmapped" in html


def test_field_map_uses_the_live_parquet_schema_when_it_has_one():
    pytest.importorskip("pyarrow")
    pq = {"logs": {"columns": [["row_id", "uint64", False], ["extra_col", "string", True]]}}
    fm = schemas.field_map(schemas._repo_ch_columns(REPO_ROOT), _repo_maps(), pq)
    rows = {r["column"]: r for r in fm["rows"]["logs"]}
    assert rows["row_id"]["arrow"] == "uint64" and rows["row_id"]["nullable"] is False
    assert ("ClickHouse otel_logs", "Parquet column extra_col is not loaded", "") in fm["issues"]


# ------------------------------------------------------------------ report sections

def _with_capture(tmp_path, name="r1", db=DB, **kw):
    r = _run(tmp_path, name)
    _checks(r, "ch", V)
    _checks(r, "os", V)
    lc = json.load(open(os.path.join(r, "r1-TC-ING-01-ch", "a1", "load-check.json")))
    for t in lc["targets"].values():
        t["engine"]["database"] = db
    _w(os.path.join(r, "r1-TC-ING-01-ch", "a1", "load-check.json"), lc)
    _w(os.path.join(r, "r1-TC-ING-01-ch", "a1", "ch-tables.json"), _rec(db, **kw))
    return r


def test_run_report_section_with_capture(tmp_path):
    pytest.importorskip("pyarrow")
    r = _with_capture(tmp_path)
    h = schemas.run_section(r, REPO_ROOT)
    for want in ("Same rows on both systems (G-03)", "Side by side", "Field map", "Live ClickHouse tables",
                 "Canonical Parquet schema", "Statements the loaders send", "Schema files", "G-15",
                 "every ClickHouse node holds the same tables and settings: <b>yes", "field map complete: <b>yes",
                 "obench_r1.otel_logs_local", "schemas/opensearch/otel-logs-template.json", "Distributed(obench",
                 "PUT /obench-logs-r1", "ClickHouse v26.10.5.57"):
        assert want in h, want
    e = envinfo.run_section(r, REPO_ROOT)
    assert "pod name pool (generator setting)" in e and "logs 2,491, spans 2,803" in e
    s = json.load(open(os.path.join(r, envinfo.SUMMARY)))["S"]
    assert s["loaded_pods"] == {"logs": 2491, "spans": 2803} and s["parquet_schema"]["logs"]["files"] == 11


def test_run_report_section_without_capture(tmp_path):
    r = _run(tmp_path)
    h = schemas.run_section(r, REPO_ROOT)
    assert "No live ClickHouse capture in this run" in h and "first tier S run" in h
    assert "not measured (no live ClickHouse capture)" in envinfo.run_section(r, REPO_ROOT)


def test_recorded_schema_hashes_are_compared():
    lock = {"schema_files": schemas.file_hashes(REPO_ROOT)}
    html, rows = schemas.files_html(REPO_ROOT, lock)
    assert rows and all("match" in r[-1] and "mismatch" not in r[-1] for r in rows)
    lock["schema_files"]["clickhouse/exporter/otel_logs.sql"] = "0" * 64
    assert sum("mismatch" in r[-1] for r in schemas.files_html(REPO_ROOT, lock)[1]) == 1
    assert "not recorded by this run" in schemas.files_html(REPO_ROOT, {})[0]
    assert set(lock["schema_files"]) >= {"clickhouse/exporter/otel_logs.sql", "clickhouse/clickstack/otel_traces.sql",
                                         "opensearch/otel-traces-template.json"}


def test_new_schema_files_and_databases_appear_without_code_changes(tmp_path):
    root = tmp_path / "repo"
    (root / "schemas" / "clickhouse" / "extra").mkdir(parents=True)
    (root / "schemas" / "opensearch").mkdir(parents=True)
    (root / "schemas" / "clickhouse" / "extra" / "t.sql").write_text("-- SPDX-License-Identifier: Apache-2.0\n"
                                                                     "-- a further layout\nCREATE TABLE x.t (a UInt8)"
                                                                     " ENGINE = MergeTree ORDER BY a")
    html, rows = schemas.files_html(str(root), {})
    assert "clickhouse/extra/t.sql" in html and "a further layout" in html
    raw = _raw_node()
    raw["tables"].append(["obench_r1_cs", "otel_logs_local", "MergeTree", "", "a", "a", "5", "10"])
    raw["create"]["obench_r1_cs.otel_logs_local"] = "CREATE TABLE obench_r1_cs.otel_logs_local (`a` UInt8) " \
                                                   "ENGINE = MergeTree ORDER BY a"
    rec = chinfo.build([raw])
    assert "obench_r1_cs.otel_logs_local" in schemas.ch_live_html(rec, {}, DB)
    assert envinfo.loaded_pods({"pods": {"obench_r1_cs.otel_logs": 5, "obench_r1.otel_logs": 7}}) == {"logs": 7}


def test_merged_report_says_whether_rounds_match(tmp_path):
    pytest.importorskip("pyarrow")
    a = _with_capture(tmp_path, "r1", "obench_r1")
    b = _with_capture(tmp_path, "r2", "obench_r2")
    h, doc = schemas.campaign_section([a, b], REPO_ROOT)
    assert "identical live ClickHouse schemas in every captured round: <b>yes" in h
    assert doc["ch_identical_across_rounds"] is True and "Differences between rounds" not in h
    # another database created later on one kept stack is listed for that round, not counted as a difference
    cap = json.load(open(os.path.join(b, "r1-TC-ING-01-ch", "a1", "ch-tables.json")))
    cap["tables"]["obench_r2_cs.otel_logs_local"] = dict(cap["tables"]["obench_r2.otel_logs_local"], database="obench_r2_cs")
    _w(os.path.join(b, "r1-TC-ING-01-ch", "a1", "ch-tables.json"), cap)
    h, doc = schemas.campaign_section([a, b], REPO_ROOT)
    assert doc["ch_identical_across_rounds"] is True and "obench_r2_cs" in h
    c = _with_capture(tmp_path, "r3", "obench_r3", mutate=lambda x: x.update(Body="String CODEC(LZ4)"))
    h, doc = schemas.campaign_section([a, b, c], REPO_ROOT)
    assert doc["ch_identical_across_rounds"] is False and "Differences between rounds" in h
    assert "obench_r3" not in [r for r in re.findall(r"<code>(<db>[^<]*)</code>", h)]
    e, _ = envinfo.campaign_section([a, b], REPO_ROOT)
    assert "logs 2,491, spans 2,803 (the same in every round with a capture)" in e


# ------------------------------------------------------------------ Mission Control redaction

def _section_html(tmp_path):
    r = _with_capture(tmp_path)
    envinfo.collect(r)                         # writes the dataset summary with the capture's values
    h = schemas.run_section(r, REPO_ROOT) + envinfo.dataset_html(envinfo.collect(r)["datasets"])
    # the D-120 block keeps the domain ARN (account replaced); the publish filter removes ARNs by design
    return re.sub(r"arn:aws:es:[^<\"]*", "", h)


def test_sections_survive_the_publish_filter_unchanged(tmp_path):
    pytest.importorskip("pyarrow")
    from obench.mc import publish
    h = _section_html(tmp_path)
    # the publishers refuse a report for any denylist hit except a 64-hex value, which redact_report keeps when the
    # text names it a hash (the ClickStack source files' "sha256 of the source file:" header) and replaces otherwise
    assert all(x == "64-hex id" for x in publish.denied(h))
    assert publish.Publisher.redact_report(publish.Publisher, h) == h
    for name in ("clickhouse/exporter/otel_logs.sql", "opensearch/obench-spans-index.json"):
        assert schemas.hash_html(schemas.file_hashes(REPO_ROOT)[name]) in h
    assert "v26.10.5.57" in h and "[redacted]" not in h

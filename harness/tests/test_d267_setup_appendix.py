# SPDX-License-Identifier: Apache-2.0
"""D-267..D-269: the "Setup for comparison" appendix (report.setup) read from a made-up run folder, the server
settings split by the deploy's override keys, and the setup readings at the edges of the timed pass (setupcap).
Made-up values only; host names are placeholders."""
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq

from obench import catalog, setupcap
from obench.report import model, setup

T0 = 1_800_000_000.0
HOSTS = ["h1.example.test", "h2.example.test", "h3.example.test"]


def _w(p, doc):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(doc, f)


def _unit(run, name, test, system, t0, t1, params=None, client=None):
    ad = os.path.join(run, name, "a1")
    _w(os.path.join(ad, "manifest.json"), {"unit": name, "test": test, "system": system, "params": params or {},
                                           "client": client, "wall_start_ns": int(t0 * 1e9),
                                           "wall_end_ns": int(t1 * 1e9)})
    return ad


def _pq(p, rows, schema=None):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), p)


QL = pa.schema([("type", pa.string()), ("is_initial_query", pa.uint8()), ("user", pa.string()),
                ("query_kind", pa.string()), ("query", pa.string()),
                ("Settings", pa.map_(pa.string(), pa.string())), ("ProfileEvents", pa.map_(pa.string(), pa.uint64())),
                ("query_cache_usage", pa.binary())])


def _ql(ad, node, n, extra=None, hits=0, misses=3, optimize=0):
    rows = []
    for i in range(n):
        st = {"max_execution_time": "60", "database": "db_cs", **(extra or {})}
        rows.append({"type": "QueryStart", "is_initial_query": 1, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()), "ProfileEvents": [], "query_cache_usage": b"None"})
        rows.append({"type": "QueryFinish", "is_initial_query": 1, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()),
                     "ProfileEvents": [("QueryConditionCacheHits", hits), ("QueryConditionCacheMisses", misses)],
                     "query_cache_usage": b"None"})
        rows.append({"type": "QueryFinish", "is_initial_query": 0, "user": "bench", "query_kind": "Select",
                     "query": "SELECT 1", "Settings": list(st.items()), "ProfileEvents": [("QueryConditionCacheHits", 9)],
                     "query_cache_usage": b"None"})
    for _ in range(optimize):
        rows.append({"type": "QueryFinish", "is_initial_query": 1, "user": "default", "query_kind": "Optimize",
                     "query": "OPTIMIZE TABLE x FINAL", "Settings": [], "ProfileEvents": [], "query_cache_usage": b"None"})
    _pq(os.path.join(ad, "telemetry", "ch_query_log_%s.parquet" % node), rows, QL)


def _osstats(ad, t0, seg=(60, 45, 55), docs=(50_000_000, 83_333_333, 66_666_667), fm=((0, 0), (0, 0), (0, 0)),
             seg_end=None):
    rows = []
    for i, nid in enumerate(("nA", "nB", "nC")):
        for j, t in enumerate((t0 + 1, t0 + 2)):
            rows += [{"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.docs.count", "value": float(docs[i])},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.segments.count",
                      "value": float((seg_end or seg)[i] if j else seg[i])},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "indices.merges.current", "value": 0.0},
                     {"t": t, "node_id": nid, "node": "x%d" % i, "metric": "thread_pool.force_merge.completed",
                      "value": float(fm[i][j])}]
    rows += [{"t": t0 + 1, "node_id": "mgr", "node": "m", "metric": "indices.docs.count", "value": 0.0},
             {"t": t0 + 1, "node_id": "mgr", "node": "m", "metric": "thread_pool.force_merge.completed", "value": 0.0}]
    _pq(os.path.join(ad, "telemetry", "os_nodes_stats.parquet"), rows)


def _create(local):
    if local:
        return "CREATE TABLE db_cs.t_local (`a` String CODEC(ZSTD(3))) ENGINE = MergeTree ORDER BY a"
    return "CREATE TABLE db_cs.t (`a` String) ENGINE = Distributed('obench', 'db_cs', 't_local', if(a = '', rand(), cityHash64(a)))"


def _run(tmp_path, capture=False):
    run = str(tmp_path / "run-x")
    _w(os.path.join(run, "run.json"), {"id": "run-x"})
    _w(os.path.join(run, "env.redacted.json"), {
        "ch": {"count": 3, "instance_type": "r8g.4xlarge", "cluster": "obench", "user": "bench",
               "data": {"gb": 100, "iops": 3000, "throughput": 125},
               "hosts": [{"name": "ch-%d" % i, "private_dns": h} for i, h in enumerate(HOSTS, 1)]}})
    _w(os.path.join(run, "env", "qualified-audit.json"), {"ch-%d" % i: {"os": "Linux X", "kernel": "1.0"} for i in (1, 2, 3)})
    srv = [{"name": "openSSL.server.cacheSessions", "value": "1"}, {"name": "logger.level", "value": "trace"},
           {"name": "listen_host", "value": "192.0.2.10"}]
    nodes = [{"node": i, "version": "26.1.2.3", "clusters": {"obench": {"shards": 3, "replicas_per_shard": [1]}},
              "server_settings_changed": srv + [{"name": "max_server_memory_usage", "value": str(100 + i)}],
              "merge_tree_settings_changed": [], "settings_changed": [{"name": "default_format", "value": "JSONCompact",
                                                                     "set_by": "capture request"}]} for i in (1, 2, 3)]
    tables = {"db_cs.otel_logs_local": {"engine": "MergeTree", "partition_key": "toDate(ts)", "sorting_key": "a",
                                "columns": [{"name": "a", "codec": "CODEC(ZSTD(3))"}, {"name": "b", "codec": ""}],
                                "indices": [{"name": "ix", "expr": "a", "type": "bloom_filter"}],
                                "create": _create(True)},
              "db_cs.otel_logs": {"engine": "Distributed", "columns": [], "indices": [], "create": _create(False)},
              "other.otel_logs_local": {"engine": "MergeTree", "columns": [], "indices": [], "create": ""}}
    ing = _unit(run, "r1-TC-ING-01-cs", "TC-ING-01", "cs", T0 + 100, T0 + 360)
    _w(os.path.join(ing, "ch-tables.json"), {"nodes": nodes, "tables": tables})
    _w(os.path.join(ing, "settle.json"), {"targets": {"logs": {"segments": 30, "settled": True, "time_to_settled_s": 5.0}}})
    _w(os.path.join(ing, "health-before.json"), {"status": "pass", "waited_s": 0.1, "nodes": {
        h: {"merges": 0, "mutations": 0} for h in HOSTS}})
    oi = _unit(run, "r1-TC-ING-01-os", "TC-ING-01", "os", T0, T0 + 90)
    _w(os.path.join(oi, "os-indices.json"), {"captured_at": "x", "indices": {
        "logs-r1": {"docs": 120_000_000, "primaries": 6, "settings": {"sort": {"field": ["svc", "@ts"],
                                                                                "order": ["asc", "desc"]}}},
        "spans-r1": {"docs": 80_000_000, "primaries": 6, "settings": {"sort": {"field": ["svc"], "order": ["asc"]}}}}})
    _w(os.path.join(oi, "merge-final.json"), {"reading": "after the settle watch", "indices": {
        "logs-r1": {"segments": 12, "segments_per_shard": [2, 2, 2, 2, 2, 2]}}})
    _w(os.path.join(oi, "result.json"), {"targets": {"logs": {"last_ack_wall": T0 + 60}, "spans": {"last_ack_wall": T0 + 80}}})
    _osstats(oi, T0, fm=((0, 0), (0, 2), (0, 0)))
    _unit(run, "r1-TC-VAL-01-both", "TC-VAL-01", "both", T0 + 400, T0 + 500, {"literal_sets": 3})
    s2o = _unit(run, "r1-TC-SER-02-os", "TC-SER-02", "os", T0 + 680, T0 + 700, client="cli-a")
    s2c = _unit(run, "r1-TC-SER-02-cs", "TC-SER-02", "cs", T0 + 680, T0 + 690, client="cli-b")
    _osstats(s2o, T0 + 680)
    p = {"warmup": 10, "min_iter": 5, "max_iter": 20, "max_s": 120, "timeout_s": 60, "shuffle": True}
    s1o = _unit(run, "r1-TC-SER-01-os", "TC-SER-01", "os", T0 + 700, T0 + 1000, p, "cli-a")
    s1c = _unit(run, "r1-TC-SER-01-cs", "TC-SER-01", "cs", T0 + 700, T0 + 800, p, "cli-b")
    s4c = _unit(run, "r1-TC-SER-04-cs", "TC-SER-04", "cs", T0 + 1100, T0 + 1200,
                dict(p, ch_settings={"use_query_condition_cache": 0}), "cli-b")
    _osstats(s1o, T0 + 700, seg_end=(60, 44, 55))
    for ad in (s2c, s1c, s4c):
        _w(os.path.join(ad, "health-before.json"), {"status": "pass", "waited_s": 0.2, "nodes": {
            h: {"merges": 0, "mutations": 0} for h in HOSTS}})
    for i, node in enumerate(("n1", "n2", "n3")):
        _ql(s1c, node, 4 + i, hits=1, misses=5, optimize=1 if node == "n1" else 0)
        _ql(s4c, node, 2, extra={"use_query_condition_cache": "0"}, misses=0)
        _ql(s2c, node, 1)
    _pq(os.path.join(s1c, "telemetry", "ch_merges_n1.parquet"), [{"database": "system", "table": "query_log"}])
    _pq(os.path.join(s1c, "telemetry", "ch_merges_n2.parquet"), [], pa.schema([("database", pa.string()),
                                                                              ("table", pa.string())]))
    for ad, n in ((s1o, 10), (s1c, 20)):
        _w(os.path.join(ad, "result.json"), {"queries": {"Q0": {"hot": [1.0] * n}, "Q1": {"hot": [1.0] * (n - 5)}}})
        _pq(os.path.join(ad, "requests.parquet"),
            [{"qid": q, "purpose": pu, "literal_key": "k%d" % i, "status": "ok"} for q in ("Q0", "Q1")
             for pu, m in (("warmup", 2), ("hot", 3)) for i in range(m)])
    if capture:
        cap = {"point": "end", "os": {"indices": {"logs-r1": {"status": 200, "settings": {},
                                                               "defaults": {"index.auto_force_merge.enabled": "true"}},
                                                  "spans-r1": {"status": 403}},
                                      "cluster": {"status": 200, "defaults": {"cluster.auto_force_merge.enabled": "true"}},
                                      "shards": {"status": 200, "rows": [
                                          {"index": "logs-r1", "prirep": "p", "node": nm} for nm in
                                          ("x0", "x1", "x1", "x2", "x2", "x2")]}}}
        _w(os.path.join(s1o, "setup-capture-end.json"), cap)
    return run


def _rows(doc, sid):
    return {r[0]: r for s in doc["sections"] if s["id"] == sid for r in s["rows"]}


def test_appendix_reads_every_row_from_the_records(tmp_path):
    run = _run(tmp_path)
    with model.ch_schema("cs"):
        doc = setup.collect(run, catalog.REPO_ROOT)
    v = doc["values"]
    ch = _rows(doc, "ch")
    assert ch["version per node"][1] == "node 1 v26.1.2.3, node 2 v26.1.2.3, node 3 v26.1.2.3"
    assert "3 shards x 1 replica(s)" in ch["shards x replicas"][1] and "none" in ch["Keeper / ZooKeeper"][1]
    assert v["ch"]["tables"]["db_cs.otel_logs"]["sharding_key"] == "if(a = '', rand(), cityHash64(a))"
    assert v["ch"]["tables"]["db_cs.otel_logs_local"]["codecs"] == ["CODEC(ZSTD(3))"] and "other.otel_logs_local" not in v["ch"]["tables"]
    # D-268: the split follows ch_config.OVERRIDE_KEYS and chinfo.HOST_DERIVED; an address is never shown
    assert v["ch"]["server_settings"] == {"override": ["openSSL.server.cacheSessions", "listen_host"],
                                         "host": ["max_server_memory_usage"], "package": ["logger.level"]}
    assert v["ch"]["server_settings_differ"] == ["max_server_memory_usage"]
    html = setup.section_html([doc])
    assert "192.0.2.10" not in html and "h1.example.test" not in html and "withheld" in html
    assert '<a href="#schemas">' in html and 'id="setup-run-x"' in html
    pq_ = v["perquery"]
    assert pq_["TC-SER-01"]["selects"] == 4 + 5 + 6 and pq_["TC-SER-01"]["hits"] == 15 and pq_["TC-SER-01"]["misses"] == 75
    assert list(pq_["TC-SER-04"]["settings"]) == ["database=db_cs, max_execution_time=60, use_query_condition_cache=0"]
    q = _rows(doc, "perquery")
    assert q["TC-SER-04: query condition cache"][1].startswith("off") and q["TC-SER-01: query condition cache"][1].startswith("on")
    m = v["merges"]
    assert m["optimize"] == 1 and m["settle"] == {"logs": 30}
    assert [g["unit"] for g in m["g04"]] == ["r1-TC-ING-01-cs", "r1-TC-SER-02-cs", "r1-TC-SER-01-cs", "r1-TC-SER-04-cs"]
    assert m["merges"]["r1-TC-SER-01-cs"] == {"system.query_log": 1}
    o = v["os"]
    assert o["data_nodes"] == 3 and o["force_merge"]["r1-TC-ING-01-os"] == [[0, 0], [0, 2], [0, 0]]
    assert [x["changed"] for x in o["segments_during"]["r1-TC-SER-01-os"]] == [False, True, False]
    assert o["primaries"] == {"source": "derived", "docs": [50_000_000, 83_333_333, 66_666_667], "per_node": [3, 5, 4]}
    assert round(o["gap_min"]["first"], 2) == 10.0 and round(o["gap_min"]["hot"], 2) == round(620 / 60, 2)
    rows = _rows(doc, "os")
    assert rows["auto force merge settings (start of timing)"][1].startswith(setup.NR)
    assert rows["primaries per data node"][1].startswith(setup.NR + "; derived")
    # T0+90 .. T0+400: no OS unit (the CH load ran), then the joint unit to T0+500, then nothing to T0+680
    assert o["idle_s"] == [310.0, 180.0]
    assert "running: r1-TC-ING-01-cs" in rows["spans with no OS unit running"][1]
    p = v["protocol"]
    assert p["timed_n"] == {"r1-TC-SER-01-os": [5, 10], "r1-TC-SER-01-cs": [15, 20]}
    assert p["timed_recorded"] == {"r1-TC-SER-01-os": [3, 3], "r1-TC-SER-01-cs": [3, 3]}
    assert _rows(doc, "protocol")["timed executions per query, r1-TC-SER-01-os"][1] == (
        "recorded: 3 to 3 over 2 queries; with an answer: 5 to 10 over 2 queries")
    assert p["literal_keys"]["r1-TC-SER-01-os"] == [3, 3] and p["literal_sets"] == {"TC-VAL-01": 3}
    assert p["concurrent"]["overlap_s"] == 100.0


def test_appendix_reads_the_new_capture_when_present(tmp_path):
    run = _run(tmp_path, capture=True)
    with model.ch_schema("cs"):
        doc = setup.collect(run, catalog.REPO_ROOT)
    o = doc["values"]["os"]
    assert o["afm"]["end"]["logs-r1"] == {"index.auto_force_merge.enabled": "true"}
    assert o["afm_cluster"]["end"] == {"cluster.auto_force_merge.enabled": "true"}
    assert o["primaries"] == {"source": "capture", "per_node": [1, 2, 3]}
    rows = _rows(doc, "os")
    assert "(default)" in rows["auto force merge settings of logs-r1 (end of timing)"][1]
    assert rows["auto force merge settings of spans-r1 (end of timing)"][1] == "request refused: HTTP 403"
    assert rows["auto force merge settings (start of timing)"][1].startswith(setup.NR)


def test_sharding_key_of_a_distributed_clause():
    assert setup.sharding_key("ENGINE = Distributed('c', 'd', 't', if(x = '', rand(), f(x, 1)))") == "if(x = '', rand(), f(x, 1))"
    assert setup.sharding_key("ENGINE = Distributed('c', 'd', 't')") is None
    assert setup.sharding_key("ENGINE = MergeTree") is None


class _Http:
    def __init__(self):
        self.paths = []

    def json(self, method, path, timeout_s=0):
        self.paths.append(path)
        if path.startswith("/spans/"):
            return 403, {"error": "denied"}
        if path.startswith("/logs/_settings"):
            return 200, {"logs": {"settings": {"index.merge.policy": "tiered", "index.number_of_shards": "6"},
                                  "defaults": {"index.auto_force_merge.enabled": "true", "index.refresh_interval": "10s"}}}
        if path.startswith("/_cluster"):
            return 200, {"persistent": {}, "transient": {}, "defaults": {"cluster.auto_force_merge.enabled": "true",
                                                                         "node.auto_force_merge.segment.count": "1",
                                                                         "search.max_buckets": "1"}}
        if path.startswith("/_cat/shards"):
            return 200, [{"index": "logs", "shard": "0", "prirep": "p", "state": "STARTED", "docs": "5", "node": "a",
                          "segments.count": "3", "extra": 1}]
        if path == "/_nodes/stats/thread_pool":
            return 200, {"nodes": {"id1": {"name": "a", "thread_pool": {"force_merge": {"completed": 0, "queue": 0},
                                                                        "search": {"completed": 9}}}}}
        raise RuntimeError("unreachable")


class _Ch:
    def query(self, sql, host=None, timeout_s=0):
        if host == "h2":
            raise RuntimeError("ClickHouse %s HTTP 500: down" % host)
        assert "database = 'db'" in sql and "active" in sql
        return {"columns": ["table", "partition", "active_parts", "rows"], "rows": [["t", "2026-01-01", 4, 10]]}


def test_setup_capture_records_os_and_ch_readings_and_failures(tmp_path):
    env = {"targets": {"os_logs": "logs", "os_spans": "spans", "clickstack_database": "db"},
           "ch": {"hosts": [{"private_dns": "h1"}, {"private_dns": "h2"}]}}
    h = _Http()
    p = setupcap.take(env, "os", str(tmp_path), "start", os_client=h)
    rec = json.load(open(p))
    o = rec["os"]
    assert o["indices"]["logs"]["settings"] == {"index.merge.policy": "tiered"}
    assert o["indices"]["logs"]["defaults"] == {"index.auto_force_merge.enabled": "true"}
    assert o["indices"]["spans"]["status"] == 403 and "settings" not in o["indices"]["spans"]
    assert o["cluster"]["defaults"] == {"cluster.auto_force_merge.enabled": "true",
                                        "node.auto_force_merge.segment.count": "1"}
    assert o["shards"]["rows"][0] == {"index": "logs", "shard": "0", "prirep": "p", "state": "STARTED", "docs": "5",
                                      "node": "a", "segments.count": "3"}
    assert o["force_merge"]["nodes"]["id1"]["force_merge"] == {"completed": 0, "queue": 0}
    assert any("include_defaults=true&flat_settings=true" in x for x in h.paths)
    rec = json.load(open(setupcap.take(env, "cs", str(tmp_path), "end", ch_client=_Ch())))
    assert rec["ch"]["nodes"][0] == {"node": 1, "rows": [{"table": "t", "partition": "2026-01-01", "active_parts": 4,
                                                          "rows": 10}]}
    assert "HTTP 500" in rec["ch"]["nodes"][1]["error"] and "h2" not in json.dumps(rec["ch"]["nodes"][1])
    assert setupcap.take({"kind": "fake"}, "os", str(tmp_path), "start") is None


def test_setup_capture_points():
    assert setupcap.point_of("TC-SER-02", "before") == "start" and setupcap.point_of("TC-SER-01", "after") == "end"
    assert setupcap.point_of("TC-SER-01", "before") is None and setupcap.point_of("TC-SER-04", "after") is None


def test_setup_capture_never_raises(tmp_path):
    class Boom:
        def json(self, *a, **k):
            raise OSError("down")
    rec = json.load(open(setupcap.take({"targets": {"os_logs": "l"}}, "os", str(tmp_path), "start", os_client=Boom())))
    assert "OSError: down" in rec["os"]["indices"]["l"]["error"] and rec["os"]["cluster"]["status"] is None

# SPDX-License-Identifier: Apache-2.0
import json
import threading
import time

import pyarrow as pa

from obench.loaders.ch_insert import dist_ddl, identity_sql, insert_sql, local_ddl
from obench.loaders.dataset import check_identity
from obench.loaders.os_bulk import identity_ppl, index_body
from obench.loaders.osdocs import docs
from obench.telemetry.collect import flatten_stats
from obench.telemetry.hostmon import sample_loop

MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")


def logs_batch():
    n = 2
    t = pa.array([1767830399123456789, 1767830400000000000], TS)
    cols = {"row_id": pa.array([1, 2], pa.uint64()), "timestamp": t, "observed_timestamp": t,
            "trace_id": pa.array(["t1", ""]), "span_id": pa.array(["s1", ""]),
            "trace_flags": pa.array([1, 0], pa.uint8()), "severity_text": pa.array(["ERROR", "INFO"]),
            "severity_number": pa.array([17, 9], pa.uint8()), "service_name": pa.array(["cart", "ad"]),
            "service_version": pa.array(["1", "2"]), "host_name": pa.array(["h1", "h2"]),
            "k8s_namespace_name": pa.array(["ns", "ns"]), "k8s_pod_name": pa.array(["p1", "p2"]),
            "session_id": pa.array(["", ""]), "user_id": pa.array(["", ""]), "body": pa.array(["boom", "ok"]),
            "scope_name": pa.array(["s", "s"]), "scope_version": pa.array(["", ""]),
            "resource_attributes": pa.array([[("a", "1")], []], MAPT),
            "log_attributes": pa.array([[], [("k", "v")]], MAPT)}
    assert n == 2
    return pa.RecordBatch.from_pydict(cols)


def test_logs_and_qlogs_docs():
    b = logs_batch()
    d = list(docs(b, "logs"))
    assert d[0]["timestamp"] == "2026-01-07T23:59:59.123456789Z" and d[0]["cluster_region"] == ""
    assert d[0]["resource_attributes"] == {"a": "1"} and d[1]["log_attributes"] == {"k": "v"}
    q = list(docs(b, "qlogs"))
    assert q[0]["@timestamp"] == "2026-01-07T23:59:59.123Z" and q[0]["row_id"] == 1
    assert q[0]["resource.attributes.service.name"] == "cart" and q[1]["attributes.logtype"] == ""
    assert set(q[0]) == {"row_id", "@timestamp", "severityText", "severityNumber", "body",
                         "resource.attributes.service.name", "resource.attributes.k8s.namespace.name",
                         "resource.attributes.k8s.pod.name", "attributes.cluster.region", "attributes.logtype",
                         "attributes.http_status"}
    o = list(docs(b, "otel-logs"))
    assert o[0]["service.name"] == "cart" and "@timestamp" in o[0]


def test_spans_docs_with_events():
    ev = pa.struct([("time", TS), ("name", pa.string()), ("attributes", MAPT)])
    t = pa.array([1767830399000000000], TS)
    cols = {"row_id": pa.array([5], pa.uint64()), "timestamp": t, "trace_id": pa.array(["t"]),
            "span_id": pa.array(["s"]), "parent_span_id": pa.array([""]), "trace_state": pa.array([""]),
            "span_name": pa.array(["GET"]), "span_kind": pa.array(["Server"]), "service_name": pa.array(["cart"]),
            "service_version": pa.array(["1"]), "host_name": pa.array(["h"]), "k8s_pod_name": pa.array(["p"]),
            "session_id": pa.array([""]), "user_id": pa.array([""]), "duration_ns": pa.array([1500], pa.int64()),
            "status_code": pa.array(["Ok"]), "status_message": pa.array([""]), "http_route": pa.array([None],
                                                                                                   pa.string()),
            "http_status_code": pa.array([200], pa.int32()), "scope_name": pa.array([""]),
            "scope_version": pa.array([""]), "resource_attributes": pa.array([[]], MAPT),
            "span_attributes": pa.array([[]], MAPT),
            "events": pa.array([[{"time": 1767830399000000001, "name": "e", "attributes": [("x", "y")]}]],
                               pa.list_(ev))}
    d = list(docs(pa.RecordBatch.from_pydict(cols), "spans"))[0]
    assert "http_route" not in d and d["http_status_code"] == 200 and d["duration_ns"] == 1500
    assert d["events"] == [{"time": "2026-01-07T23:59:59.000000001Z", "name": "e", "attributes": {"x": "y"}}]
    o = list(docs(pa.RecordBatch.from_pydict(cols), "otel-spans"))[0]
    assert o["end_time"] == "2026-01-07T23:59:59.000001500Z"


def test_index_body_and_identity_texts(env):
    b = index_body(env, "qlogs")
    assert b["settings"]["index.number_of_shards"] == 3 and b["settings"]["index.number_of_replicas"] == 1
    assert "length(body)" in identity_ppl("obench-qlogs-r1", "qlogs")
    assert "duration_ns % 1000003" in identity_ppl("obench-spans-r1", "spans")


def test_clickhouse_sql():
    ddl = local_ddl("obench_r1", "logs")
    assert "obench_r1.otel_logs_local" in ddl and "obench.otel_logs" not in ddl
    key = "if(TraceId = '', cityHash64(RowId), cityHash64(TraceId))"     # D-16: RowId when TraceId is empty
    assert f"Distributed(obench, obench_r1, otel_spans_local, {key})" in dist_ddl("obench_r1", "spans", "obench")
    assert f"Distributed(obench, obench_r1, otel_logs_local, {key})" in dist_ddl("obench_r1", "logs", "obench")
    s = insert_sql("obench_r1", "logs", ["row_id", "body"])
    assert "DateTime64(9, ''UTC'')" in s and "ClusterRegion" not in s and s.endswith("FORMAT Parquet")
    assert "ClusterRegion" in insert_sql("obench_r1", "logs", ["cluster_region", "logtype", "http_status"])
    assert "Events" in insert_sql("obench_r1", "spans", [])
    assert "lengthUTF8(Body)" in identity_sql("obench_r1", "logs")


def test_identity_gate():
    man = {"checksums": {"logs": {"count": 2, "sum_rid_mod_p": 3, "sum_rid7919_mod_p": 4, "sum_body_chars": 6},
                         "spans": {"count": 1, "sum_rid_mod_p": 5, "sum_rid7919_mod_p": 6, "sum_duration_mod_p": 7}}}
    ok = [{"system": "ch", "target": "logs", "count": 2, "sum_rid_mod_p": 3, "sum_rid7919_mod_p": 4,
           "sum_body_chars": 6},
          {"system": "os", "target": "qlogs", "count": 2, "sum_rid_mod_p": 3, "sum_rid7919_mod_p": 4,
           "sum_body_chars": 6}]
    assert check_identity(man, ok)["pass"]
    bad = ok + [{"system": "os", "target": "spans", "count": 0, "sum_rid_mod_p": 5, "sum_rid7919_mod_p": 6,
                 "sum_duration_mod_p": 7}]
    g = check_identity(man, bad)
    assert not g["pass"] and g["checks"][-1]["diff"] == {"count": {"expected": 1, "got": 0}}


def test_flatten_stats_selection():
    n = {"os": {"cpu": {"percent": 5}}, "thread_pool": {"search": {"queue": 1, "threads": 4}},
         "jvm": {"gc": {"collectors": {"young": {"collection_count": 3}}}}, "name": "x"}
    got = dict(flatten_stats(n))
    assert got == {"os.cpu.percent": 5.0, "thread_pool.search.queue": 1.0,
                   "jvm.gc.collectors.young.collection_count": 3.0}


def test_hostmon_samples(tmp_path):
    import queue
    q = queue.Queue()
    stop = threading.Event()
    th = threading.Thread(target=sample_loop, args=("h1", str(tmp_path), q), kwargs={"interval": 0.2, "stop": stop})
    th.start()
    time.sleep(1.3)
    stop.set()
    th.join(5)
    lines = [json.loads(x) for f in tmp_path.glob("h1-*.jsonl") for x in f.read_text().splitlines()]
    assert len(lines) >= 4 and all(0 <= r["cpu_pct"] <= 100 for r in lines)
    assert "mem_MemTotal_kb" in lines[0]


def test_factories_and_hooks(env):
    from obench.backends import make_backend
    from obench.cold import EngColdCycler, make_cycler
    from obench.env import names
    from obench.loaders import ChLoader, OsLoader, make_loader, make_stream
    from obench.loaders.stream import _ch_row
    from obench.qualify import run
    from obench.telemetry import make_telemetry
    env["ch"]["password"] = "x"
    assert make_backend(env, "os", "ppl").lang == "ppl" and make_backend(env, "os", "sql").lang == "sql"
    assert make_backend(env, "ch", "chsql").system == "ch"
    assert isinstance(make_loader(env, "os"), OsLoader) and isinstance(make_loader(env, "ch"), ChLoader)
    assert isinstance(make_cycler(env), EngColdCycler)
    t = make_telemetry(env, "ch")
    assert t.ch_logs and not t.os_stats
    assert run(env, "G-18", "os", {}, "/tmp")["status"] == "pass"     # suite Q texts equal the pinned hashes
    env["round"] = 2
    assert names(env)["os_qlogs"] == "obench-qlogs-r2" and names(env)["ch_database"] == "obench_r2"
    s = make_stream(env, "ch")
    try:
        s.start("qlogs", 1, "/tmp")
        raise AssertionError("qlogs stream accepted")
    except ValueError:
        pass
    d = list(docs(logs_batch(), "logs"))[0]
    r = _ch_row(d)
    assert r["Timestamp"] == "2026-01-07 23:59:59.123456789" and r["RowId"] == 1 and r["ClusterRegion"] == ""

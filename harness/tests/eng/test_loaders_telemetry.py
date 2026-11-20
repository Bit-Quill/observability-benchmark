# SPDX-License-Identifier: Apache-2.0
import json
import threading
import time

import pyarrow as pa

from obench import rowcheck
from obench.loaders.ch_insert import dist_ddl, insert_sql, local_ddl
from obench.loaders.os_bulk import index_body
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


def mapped_logs_batch():
    """logs_batch with attribute keys the OS-OPT logs mapping has fields for (D-142)."""
    b = logs_batch()
    i, j = b.schema.names.index("resource_attributes"), b.schema.names.index("log_attributes")
    cols = list(b.columns)
    cols[i] = pa.array([[("service.name", "cart")], [("service.name", "ad")]], MAPT)
    cols[j] = pa.array([[], [("event.name", "v")]], MAPT)
    return pa.RecordBatch.from_arrays(cols, names=b.schema.names)


def test_logs_docs_on_the_target_mapping():
    b = logs_batch()
    d = list(docs(b, "logs", layout="typed"))
    assert d[0]["@timestamp"] == "2026-01-07T23:59:59.123456789Z" and d[0]["traceId"] == "t1"
    assert d[0]["severity.text"] == "ERROR" and d[0]["severity.number"] == 17 and d[1]["flags"] == 0
    assert "row_id" not in d[0] and "observedTime" not in d[0]
    from collections import Counter
    unm = Counter()
    list(docs(b, "logs", unm, layout="typed"))
    assert not unm                       # unlisted keys are written as strings, a keyword template maps them
    assert d[0]["resource"]["attributes"]["a"] == "1" and d[1]["attributes"]["k"] == "v"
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
    d = list(docs(pa.RecordBatch.from_pydict(cols), "spans", layout="typed"))[0]
    assert "http_route" not in d and "http_status_code" not in d and d["duration_ns"] == 1500
    assert "end_timestamp" not in d                                    # D-159: start and duration only
    assert d["events"] == [{"time": "2026-01-07T23:59:59.000000001Z", "name": "e", "attributes": {"x": "y"}}]
    o = list(docs(pa.RecordBatch.from_pydict(cols), "otel-spans"))[0]
    assert o["end_time"] == "2026-01-07T23:59:59.000001500Z"


def test_index_body_and_row_check_texts(env):
    env = dict(env, os_attr_layout="typed")
    b = index_body(env, "logs")
    assert b["settings"]["index.number_of_shards"] == 6 and b["settings"]["index.number_of_replicas"] == 0
    assert index_body(env, "spans")["settings"]["index.number_of_shards"] == 6
    q = rowcheck.os_ppl("obench-logs-r1", "logs")
    assert "`severity.number`" in q["groups"] and "row_id" not in json.dumps(q)
    assert "duration_ns % 1000003" in rowcheck.os_ppl("obench-spans-r1", "spans")["totals"]


def test_clickhouse_sql():
    ddl = local_ddl("obench_r1", "logs")
    assert "obench_r1" in ddl and "otel_logs_local" in ddl
    key = "if(TraceId = '', rand(), cityHash64(TraceId))"           # D-136: no row id to fall back on
    assert "Distributed(obench, obench_r1, otel_spans_local, %s)" % key in dist_ddl("obench_r1", "spans", "obench")
    s = insert_sql("obench_r1", "logs", ["row_id", "body"])
    assert "DateTime64(9, ''UTC'')" in s and "RowId" not in s and s.endswith("FORMAT Parquet")
    assert "Events" in insert_sql("obench_r1", "spans", [])
    assert "count()" in rowcheck.ch_sql("obench_r1", "ch", "logs")["totals"]
    assert "obench_r1_cs.otel_traces" in rowcheck.ch_sql("obench_r1_cs", "cs", "spans")["totals"]


def test_row_check_gate():
    exp = {"groups": {"cart|2026-01-07|17": 2}, "totals": {"rows": 2, "trace_ids": 1}}
    ok, diff = rowcheck.compare(exp, {"groups": {"cart|2026-01-07|17": 2}, "totals": {"rows": 2, "trace_ids": 1}})
    assert ok and not diff
    ok, diff = rowcheck.compare(exp, {"groups": {"cart|2026-01-07|17": 1}, "totals": {"rows": 1, "trace_ids": 1}})
    assert not ok and diff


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
    from obench.qualify import run
    from obench.telemetry import make_telemetry
    env["ch"]["password"] = "x"
    assert make_backend(env, "os", "ppl").lang == "ppl" and make_backend(env, "os", "sql").lang == "sql"
    assert make_backend(env, "ch", "chsql").system == "ch"
    assert isinstance(make_loader(env, "os"), OsLoader) and isinstance(make_loader(env, "ch"), ChLoader)
    assert isinstance(make_cycler(env), EngColdCycler)
    t = make_telemetry(env, "ch")
    assert t.ch_logs and not t.os_stats
    assert callable(run)
    env["round"] = 2
    n = names(env)
    assert "os_qlogs" not in n and n["ch_database"].startswith("obench_") and n["cs_database"].endswith("_cs")
    s = make_stream(env, "cs")
    try:
        s.start("spans", 1, "/tmp")
        raise AssertionError("spans stream accepted")
    except ValueError:
        pass

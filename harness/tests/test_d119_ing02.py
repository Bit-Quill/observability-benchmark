# SPDX-License-Identifier: Apache-2.0
"""D-119: TC-ING-02, ClickHouse bulk load from the same NDJSON documents OS-OPT receives."""
import json
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
import pyarrow.parquet as pq  # noqa: E402

from obench import catalog, cli, gates, plan  # noqa: E402
from obench.drivers import EXECUTORS  # noqa: E402
from obench.drivers import ingest_ndjson as D  # noqa: E402
from obench.loaders import ch_insert, ch_ndjson as N, multi, prebuilt  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _logs_parquet(path, n=300):
    ts = pa.array([1_767_225_600_123_456_789 + i * 1_000_000_007 for i in range(n)], pa.timestamp("ns", tz="UTC"))
    m = pa.map_(pa.string(), pa.string())
    cols = {"row_id": pa.array(range(1000, 1000 + n), pa.uint64()), "timestamp": ts, "observed_timestamp": ts,
            "trace_id": pa.array(["t%03d" % (i % 7) for i in range(n)]), "span_id": pa.array(["s"] * n),
            "trace_flags": pa.array([1] * n, pa.uint8()), "severity_text": pa.array(["INFO"] * n),
            "severity_number": pa.array([9] * n, pa.uint8()), "service_name": pa.array(["cart"] * n),
            "service_version": pa.array(["1"] * n), "host_name": pa.array(["h"] * n),
            "k8s_namespace_name": pa.array(["ns"] * n), "k8s_pod_name": pa.array(["p"] * n),
            "session_id": pa.array(["x"] * n), "user_id": pa.array(["u"] * n),
            "body": pa.array(['GET /a "q" \u00e9 line %d\nnext' % i for i in range(n)]),
            "scope_name": pa.array(["sc"] * n), "scope_version": pa.array(["1"] * n),
            "resource_attributes": pa.array([[("k", "v")]] * n, m), "log_attributes": pa.array([[]] * n, m),
            "cluster_region": pa.array(["us"] * n), "logtype": pa.array(["web"] * n),
            "http_status": pa.array(["200"] * n)}
    pq.write_table(pa.table(cols), path)
    return path


def test_strip_actions_keeps_document_lines_for_both_action_forms():
    docs = [b'{"row_id":1,"body":"a\\nb"}', b'{"row_id":2,"body":"{\\"index\\":{}}"}']
    for act in (b'{"index":{}}', b'{"index":{"_index":"obench-logs-r1"}}'):
        raw = b"".join(act + b"\n" + d + b"\n" for d in docs)
        assert N.strip_actions(raw) == docs[0] + b"\n" + docs[1] + b"\n"
    with pytest.raises(ValueError):
        N.strip_actions(b'{"index":{}}\n')


def test_body_row_range():
    body = b'{"row_id":7,"x":1}\n{"row_id":3,"x":2}\n{"row_id":12,"x":"row_id"}\n'
    assert N.body_row_range(body) == (3, 12, 3)


def test_json_insert_sql_is_the_parquet_insert_with_jsoneachrow():
    opt = [c[1] for c in ch_insert.LOGS_OPTIONAL]
    for t in ("logs", "spans"):
        a = N.json_insert_sql("db_ndjson", t)
        b = ch_insert.insert_sql("db_ndjson", t, opt)
        assert a.endswith("FORMAT JSONEachRow") and a.replace("JSONEachRow", "Parquet") == b
    assert "ClusterRegion" in N.json_insert_sql("d", "logs")
    assert N.json_settings({})["date_time_input_format"] == "best_effort"


def test_parquet_bodies_equal_the_prebuilt_bodies(tmp_path):
    src = _logs_parquet(str(tmp_path / "logs-0.parquet"))
    limit = 4000
    e = prebuilt.build_one(("logs", src, str(tmp_path / "out.bulk.zst"), limit))
    codec = pa.Codec("zstd")
    data = (tmp_path / "out.bulk.zst").read_bytes()
    want = [(codec.decompress(data[o:o + c], decompressed_size=r, asbytes=True), nd) for o, c, r, nd in e["bodies"]]
    got = list(N.iter_parquet_bodies(src, "logs", limit))
    assert len(got) > 3 and got == want
    assert sum(nd for _, nd in got) == 300


class FakeCh:
    posts, fail_first = [], 0

    def __init__(self, env, **kw):
        self.hosts = ["n1", "n2", "n3"]

    def size_pool(self, n):
        pass

    def post(self, sql, params=None, host=None, data=None, timeout_s=None):
        FakeCh.posts.append((sql, params, host, data))
        if FakeCh.fail_first:
            FakeCh.fail_first -= 1
            return 503, b"busy", {}, None, None, None
        return 200, b"", {}, None, None, None


def test_ndjson_file_posts_each_body_as_one_insert(tmp_path, monkeypatch):
    import obench.backends.chhttp as CH
    monkeypatch.setattr(CH, "ChHttp", FakeCh)
    FakeCh.posts, FakeCh.fail_first = [], 1
    calls = []

    def fake_resolve(h, db, t, lo, hi, n):
        calls.append((lo, hi, n))
        return {"outcome": "not applied", "present": 0}
    monkeypatch.setattr(N, "resolve_range", fake_resolve)
    src = _logs_parquet(str(tmp_path / "logs-0.parquet"))
    out = str(tmp_path / "client-a")
    st = N.ndjson_file({"env": {}, "target": "logs", "file": src, "database": "obench_r1_ndjson", "k": 0,
                        "host_offset": 1, "bulk_bytes": 4000, "out": out, "deadline": None, "prebuilt": None})
    assert "error" not in st and st["rows"] == 300
    assert len(calls) == 1 and calls[0][0] >= 1000          # the failed first body, resolved as not applied
    bodies = list(N.iter_parquet_bodies(src, "logs", 4000))
    assert len(FakeCh.posts) == len(bodies) + 1             # one re-send
    for sql, prm, host, data in FakeCh.posts:
        assert "obench_r1_ndjson.otel_logs" in sql and b'{"index"' not in data
        assert prm["date_time_input_format"] == "best_effort" and prm["async_insert"] == 0
    assert {p[2] for p in FakeCh.posts} == {"n1", "n2", "n3"}
    recs = multi._records(str(tmp_path), "ch")
    assert sum(r["rows"] for r in recs) == 300 and all(r["status"] == 200 for r in recs)
    assert all(r["raw_bytes"] > r["bytes"] for r in recs)


def test_ndjson_file_stops_on_an_ambiguous_insert(tmp_path, monkeypatch):
    import obench.backends.chhttp as CH
    monkeypatch.setattr(CH, "ChHttp", FakeCh)
    FakeCh.posts, FakeCh.fail_first = [], 1

    def amb(*a, **k):
        raise ch_insert.AmbiguousInsertError("12 rows of 20")
    monkeypatch.setattr(N, "resolve_range", amb)
    st = N.ndjson_file({"env": {}, "target": "logs", "file": _logs_parquet(str(tmp_path / "l.parquet")),
                        "database": "x_ndjson", "k": 0, "bulk_bytes": 4000, "out": str(tmp_path / "c"),
                        "deadline": None, "prebuilt": None})
    assert st["error"].startswith("unresolved") and len(FakeCh.posts) == 1


def test_drop_scratch_refuses_a_database_that_is_not_scratch():
    with pytest.raises(ValueError):
        N.drop_scratch({}, "obench_r1", h=FakeCh({}))
    assert N.scratch_db("obench_r1") == "obench_r1_ndjson"


def test_comparison_rows_ratios_and_cost():
    c = D.comparison({"rows_per_s": 300_000.0}, {"rows_per_s": 2_000_000.0}, 1_000_000.0, {"os": 36.0, "ch": 3.6})
    by = {r["row"]: r for r in c["rows"]}
    assert c["ch_ndjson_over_ch_parquet"] == 0.5 and c["os_over_ch_ndjson"] == 0.3
    assert by["ch_ndjson"]["usd_per_1b_rows"] == pytest.approx(3.6 / 3600 * 1e9 / 1e6)
    assert by["os_ndjson"]["format"].startswith("NDJSON") and by["ch_parquet"]["test"] == "TC-ING-01"
    m = D.comparison(None, None, 5.0, {})
    assert m["missing"] == ["os_ndjson", "ch_parquet"] and m["os_over_ch_ndjson"] is None


def test_per_target_counts_only_good_inserts():
    recs = [{"target": "logs", "t": 110.0, "status": 200, "rows": 10, "bytes": 100, "raw_bytes": 130},
            {"target": "logs", "t": 120.0, "status": 500, "rows": 0, "bytes": 100, "error": "x"},
            {"target": "spans", "t": 105.0, "status": 200, "rows": 5, "bytes": 50, "raw_bytes": 65}]
    p = D._per_target(recs, ["logs", "spans"], 100.0)
    assert p["logs"]["rows"] == 10 and p["logs"]["errors"] == 1 and p["logs"]["seconds"] == 20.0
    assert p["spans"]["rows_per_s"] == 1.0 and p["spans"]["bulk_bytes"] == 65


def test_driver_skips_opensearch():
    class Ctx:
        system = "os"
    assert D.run_ingest_ndjson(Ctx())["status"] == "skipped"


def test_g03_checks_the_scratch_load(tmp_path):
    (tmp_path / "load-check.json").write_text(json.dumps({"targets": {"logs": {"equal": True},
                                                                       "spans": {"equal": False}}}))
    r = gates.g03(str(tmp_path), {"type": "ingest_ndjson"}, None)
    assert r["status"] == "fail" and "spans" in r["detail"]


@pytest.mark.parametrize("name,tier", [("ing02-M", "M"), ("ing02-S", "S")])
def test_ing02_plans(name, tier):
    assert "ingest_ndjson" in EXECUTORS
    p = plan.load(str(ROOT / "plans" / (name + ".yaml")), catalog.load(), cli.executor_types())
    assert [t.id for t in p.tests] == ["TC-ING-02"] and p.tier == tier
    t = p.tests[0]
    assert t.type == "ingest_ndjson" and t.systems == ["ch"] and t.optional
    assert t.params["targets"] == ["logs", "spans"]


def test_merged_report_rows(tmp_path):
    from obench.report import campaign as C
    run = tmp_path / "post1"
    ud = run / "r2-TC-ING-02-ch"
    (ud / "a1").mkdir(parents=True)
    (ud / "manifest.json").write_text(json.dumps({"test": "TC-ING-02", "system": "ch", "round": 2,
                                                  "type": "ingest_ndjson",
                                                  "attempts": [{"attempt": 1, "status": "done"}]}))
    res = {"status": "ok", "conc": 48, "bulk_mb": 10.0, "body_source": "prebuilt",
           "identity": {"logs": True, "spans": True}, "window": {"client_cpu_max_avg_pct": 21.0},
           "comparison": D.comparison({"rows_per_s": 3e5}, {"rows_per_s": 2e6}, 1e6, {"os": 36.0, "ch": 3.6}),
           "steps": []}
    (ud / "a1" / "result.json").write_text(json.dumps(res))
    rows = C.ingest_same_rows([str(run), str(tmp_path / "missing")])
    assert len(rows) == 1 and rows[0]["status"] == "done"
    assert rows[0]["round"] == "2" and rows[0]["ch_ndjson_over_ch_parquet"] == 0.5
    html = C.ingest_same_html(rows)
    assert "CH NDJSON / CH Parquet" in html and "0.50" in html and "pass" in html

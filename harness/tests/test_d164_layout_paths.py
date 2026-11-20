# SPDX-License-Identifier: Apache-2.0
"""D-164: every path that serializes a run's rows into OS-OPT documents uses the run's index layout. The stream
sender and the TC-ING-02 ClickHouse bodies take the layout from the run (a run that names none fails), a value the
layout cannot take stops the batch as a bulk load does (D-142), and the legacy layout keeps every attribute value as
its string, which also decides where a body ends."""
import json
import threading
from collections import Counter

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obench import osmapping
from obench.loaders import ch_ndjson, os_bulk
from obench.loaders.osdocs import docs
from obench.loaders.stream import Stream, UnmappedValues

MAPT = pa.map_(pa.string(), pa.string())
TS = pa.timestamp("ns", tz="UTC")
KEY = "demo.order.amount"            # a double key of the typed logs body; the legacy body lists no attribute key
HEXV = "abc001deadbeef00"            # a remapped value of a seed v3 dataset: a hex string, no double


def _logs(log_attrs):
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


def test_the_fixture_key_is_typed_only_in_the_typed_body():
    assert osmapping.listed_types("logs", "typed")["attributes." + KEY] == "double"
    assert "attributes." + KEY not in osmapping.listed_types("logs", "legacy")


def test_documents_need_the_layout():
    b = _logs([[(KEY, "1.5")]])
    with pytest.raises(ValueError, match="index layout"):
        list(docs(b, "logs"))
    with pytest.raises(ValueError, match="index layout"):
        list(docs(b, "logs", Counter(), "other"))
    assert list(docs(b, "otel-logs"))                      # the AWS template layouts have no layout variant


def test_a_run_without_a_layout_is_an_error():
    with pytest.raises(RuntimeError, match="names no index layout"):
        osmapping.run_layout({})
    with pytest.raises(RuntimeError, match="unknown index layout"):
        osmapping.run_layout({"os_attr_layout": "other"})
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk.layout({})
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk.index_body({"os": {"count": 3, "replicas": 0}}, "logs")
    assert os_bulk.layout({"os_attr_layout": "legacy"}) == "legacy"


def test_a_bulk_file_without_a_layout_is_an_error(tmp_path):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[(KEY, "1.5")]])]), f)
    with pytest.raises(RuntimeError, match="names no index layout"):
        os_bulk._bulk_file((str(f), "logs", "ix", "http://localhost:1", "us-west-2", {}))


# ------------------------------------------------------------------------------------------------- stream sender
class _Http:
    def __init__(self):
        self.bodies = []

    def json(self, method, path, body=None, ndjson=False, timeout_s=None):
        self.bodies.append(body)
        return 200, {"errors": False, "took": 1, "items": [{"index": {"status": 201}}]}


@pytest.fixture
def http(monkeypatch):
    import obench.backends.ppl as ppl
    h = _Http()
    monkeypatch.setattr(ppl, "os_http", lambda env: h)
    return h


def _sent_docs(body: bytes) -> list:
    lines = body.decode().splitlines()
    return [json.loads(x) for x in lines[1::2]]


def test_stream_writes_legacy_documents_for_a_legacy_run(http):
    st = Stream({"os_attr_layout": "legacy"}, "os")
    ok, rej = st._send(_logs([[(KEY, HEXV)]]))
    assert ok and not rej
    d = _sent_docs(http.bodies[0])
    assert d[0]["attributes"] == {KEY: HEXV}               # kept as its string, as the legacy body maps it
    assert "unmapped" not in st.stats


def test_stream_writes_typed_documents_for_a_typed_run(http):
    st = Stream({"os_attr_layout": "typed"}, "os")
    assert st._send(_logs([[(KEY, "12.50")]]))[0]
    assert _sent_docs(http.bodies[0])[0]["attributes"] == {KEY: 12.5}


def test_stream_takes_the_layout_from_the_datasets(http):
    man = {"files": []}                                    # no attribute_types: a legacy dataset
    st = Stream({"datasets": {"XS": {"manifest_doc": man}}}, "os")
    assert st.layout() == "legacy" and st._send(_logs([[(KEY, HEXV)]]))[0]
    assert _sent_docs(http.bodies[0])[0]["attributes"][KEY] == HEXV


def test_stream_does_not_send_a_batch_with_a_value_the_layout_cannot_take(http):
    st = Stream({"os_attr_layout": "typed"}, "os")
    with pytest.raises(UnmappedValues):
        st._send(_logs([[(KEY, HEXV)]]))
    assert http.bodies == []
    assert st.stats["unmapped"] == {"attributes.%s (value not double)" % KEY: 1}
    assert "unmapped attribute values" in st.stats["error"]
    # through the send loop's post: a failed write, no rows counted
    sem = threading.Semaphore(0)
    st._post(_logs([[(KEY, HEXV)]]), 1, sem)
    assert st.stats["errors"] == 1 and st.stats["rows"] == 0 and "UnmappedValues" in st.stats["post_error"]
    assert st.stats["unmapped"] == {"attributes.%s (value not double)" % KEY: 2}


def test_stream_without_a_layout_fails_before_it_sends(http, tmp_path):
    st = Stream({}, "os")
    with pytest.raises(RuntimeError, match="names no index layout"):
        st.start("logs", 0, str(tmp_path))
    with pytest.raises(RuntimeError, match="names no index layout"):
        st._send(_logs([[(KEY, "1.5")]]))
    assert http.bodies == []


def test_stream_stop_reports_a_senders_unmapped_values(tmp_path):
    st = Stream({"os_attr_layout": "typed", "kind": "fake"}, "os")
    sp = tmp_path / "child.json"
    sp.write_text(json.dumps({"batches": 2, "rows": 5, "errors": 1, "unmapped": {"attributes.k (value not double)": 3},
                              "error": "unmapped attribute values: {}"}))

    class _P:
        exitcode = 0

        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass
    st._procs = [{"k": 0, "gen": 0, "proc": _P(), "stats": str(sp), "tb": str(tmp_path / "tb.txt"),
                  "launched": 0.0, "dead": True, "down": None}]
    st._watch_stop, st._wd = threading.Event(), threading.Thread(target=lambda: None)
    st._wd.start()
    st._mp_stop, st._stalls, st._down, st.procs = threading.Event(), [], [], 1
    out = st.stop()
    assert out["unmapped"] == {"attributes.k (value not double)": 3}
    assert "unmapped attribute values" in out["error"]


# --------------------------------------------------------------------------------- TC-ING-02 ClickHouse bodies
def _lines(batch, layout):
    return [json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode() + b"\n"
            for d in docs(batch, "logs", Counter(), layout)]


def test_ing02_bodies_keep_the_legacy_value(tmp_path):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[(KEY, HEXV)]])]), f)
    (raw, rows, n), = list(ch_ndjson.iter_bodies(str(f), "logs", 1 << 20, "legacy"))
    assert n == 1 and json.loads(raw.splitlines()[1])["attributes"] == {KEY: HEXV}
    with pytest.raises(RuntimeError, match="unmapped attribute values"):
        list(ch_ndjson.iter_bodies(str(f), "logs", 1 << 20, "typed"))


def test_ing02_body_boundaries_follow_the_layouts_encoding(tmp_path):
    # the same two rows: "12.50" is 7 bytes as a legacy string and 4 as a typed double, so a limit that holds both
    # typed documents in one body needs two bodies for the legacy documents
    b = _logs([[(KEY, "12.50")], [(KEY, "7.25")]])
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([b]), f)
    lg, ty = _lines(b, "legacy"), _lines(b, "typed")
    a = ch_ndjson.ACTION
    limit = 2 * len(a) + sum(map(len, ty))
    assert 2 * len(a) + sum(map(len, lg)) > limit
    got = {lay: [x[0] for x in ch_ndjson.iter_bodies(str(f), "logs", limit, lay)] for lay in ("legacy", "typed")}
    assert got["typed"] == [a + ty[0] + a + ty[1]]
    assert got["legacy"] == [a + lg[0], a + lg[1]]


def test_ing02_file_load_takes_the_runs_layout(tmp_path, monkeypatch):
    f = tmp_path / "part-000000.parquet"
    pq.write_table(pa.Table.from_batches([_logs([[(KEY, HEXV)]])]), f)
    posts = []

    class _H:
        hosts = ["h1"]

        def __init__(self, env):
            pass

        def size_pool(self, n):
            pass

        def post(self, sql, params=None, host=None, data=None, timeout_s=None):
            posts.append(data)
            return 200, b"", None, None, None, None

    import obench.backends.chhttp as chhttp
    monkeypatch.setattr(chhttp, "ChHttp", _H)
    job = {"target": "logs", "file": str(f), "database": "db_ndjson", "system": "cs", "k": 0, "bulk_bytes": 1 << 20,
           "out": str(tmp_path / "o")}
    st = ch_ndjson.ndjson_file(dict(job, env={"ch": {}, "os_attr_layout": "legacy"}))
    assert st["rows"] == 1 and "error" not in st and len(posts) == 1
    with pytest.raises(RuntimeError, match="names no index layout"):
        ch_ndjson.ndjson_file(dict(job, env={"ch": {}}))

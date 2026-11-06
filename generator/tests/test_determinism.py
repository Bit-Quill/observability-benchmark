# SPDX-License-Identifier: Apache-2.0
"""Determinism tests: identical bytes for the same seed regardless of worker count; different seed -> different
bytes; row ids contiguous; traces and logs stay correlated."""
import json
import os
import random

import pyarrow.parquet as pq
import pytest

from obgen.gen import generate
from obgen.seed import build_seed

SERVICES = ["frontend", "checkout", "payment", "cart", "product-catalog"]


def _kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def _fake_capture(d, n_traces=300, seed=7):
    """Small synthetic OTLP JSON capture in the collector file-exporter layout."""
    rnd = random.Random(seed)
    t0 = 1_700_000_000 * 10**9
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "traces.jsonl"), "w") as ft, open(os.path.join(d, "logs.jsonl"), "w") as fl:
        for i in range(n_traces):
            tid = f"{rnd.getrandbits(128):032x}"
            start = t0 + int(i * 1e9)
            spans, logs = [], []
            root = f"{rnd.getrandbits(64):016x}"
            n = rnd.randint(1, 6)
            ids = [root] + [f"{rnd.getrandbits(64):016x}" for _ in range(n - 1)]
            for j, sid in enumerate(ids):
                svc = SERVICES[j % len(SERVICES)]
                s = start + j * 1000
                spans.append((svc, {"traceId": tid, "spanId": sid, "parentSpanId": "" if j == 0 else ids[(j - 1) // 2],
                                    "name": f"op{j}", "kind": 2 if j == 0 else 3, "startTimeUnixNano": str(s),
                                    "endTimeUnixNano": str(s + rnd.randint(10**5, 10**8)),
                                    "attributes": [_kv("http.route", f"/api/r{j}"), _kv("app.order.id", f"o{i}-{j}")],
                                    "status": {"code": 2 if rnd.random() < 0.05 else 0},
                                    "events": [{"timeUnixNano": str(s + 5), "name": "ev",
                                                "attributes": [_kv("k", "v")]}] if j == 1 else []}))
                logs.append((svc, {"timeUnixNano": str(s + 10), "observedTimeUnixNano": str(s + 20), "severityNumber": 9,
                                   "severityText": "INFO", "body": {"stringValue": f"handled op{j} in {rnd.randint(1,99)} ms"},
                                   "traceId": tid, "spanId": sid, "attributes": [_kv("app.order.id", f"o{i}")]}))
            logs.append(("cart", {"timeUnixNano": str(start + 50), "severityNumber": 13, "severityText": "WARN",
                                  "body": {"stringValue": "cache miss"}, "attributes": []}))
            for svc in SERVICES:
                ss = [s for v, s in spans if v == svc]
                if ss:
                    ft.write(json.dumps({"resourceSpans": [{"resource": {"attributes": [_kv("service.name", svc)]},
                                                             "scopeSpans": [{"scope": {"name": "t"}, "spans": ss}]}]}) + "\n")
                ll = [s for v, s in logs if v == svc]
                if ll:
                    fl.write(json.dumps({"resourceLogs": [{"resource": {"attributes": [_kv("service.name", svc)]},
                                                            "scopeLogs": [{"scope": {"name": "t"}, "logRecords": ll}]}]}) + "\n")


@pytest.fixture(scope="module")
def seed_dir(tmp_path_factory):
    base = tmp_path_factory.mktemp("obgen")
    _fake_capture(str(base / "cap"))
    build_seed(str(base / "cap"), str(base / "seed"), trim_start_s=5, trim_end_s=5)
    return str(base / "seed")


OV = {"spans": 30000, "logs": 40000, "rows_per_file": 7000, "chunk_instances": 512, "replicas": 3, "nodes": 4,
      "users": 1000, "days": 1}


def _hashes(m):
    return {f["path"]: f["sha256"] for f in m["files"]}


def test_worker_count_independent(seed_dir, tmp_path):
    m1, _ = generate(seed_dir, str(tmp_path / "w1"), "XS", 42, workers=1, overrides=OV)
    m4, _ = generate(seed_dir, str(tmp_path / "w4"), "XS", 42, workers=4, overrides=OV)
    assert len(m1["files"]) > 4
    assert _hashes(m1) == _hashes(m4)
    assert m1["checksums"] == m4["checksums"]


def test_seed_changes_output(seed_dir, tmp_path):
    a, _ = generate(seed_dir, str(tmp_path / "a"), "XS", 1, workers=1, overrides=OV)
    b, _ = generate(seed_dir, str(tmp_path / "b"), "XS", 2, workers=1, overrides=OV)
    assert _hashes(a) != _hashes(b)


def test_rows_ids_and_correlation(seed_dir, tmp_path):
    m, _ = generate(seed_dir, str(tmp_path / "c"), "XS", 42, workers=2, overrides=OV)
    for sig in ("logs", "spans"):
        files = [f for f in m["files"] if f["signal"] == sig]
        files.sort(key=lambda f: f["row_id_first"])
        nxt = 0
        for f in files:
            assert f["row_id_first"] == nxt
            nxt = f["row_id_last"] + 1
            assert f["rows"] <= OV["rows_per_file"]
        assert nxt == m["rows"][sig]
        assert all(f["rows"] == OV["rows_per_file"] for f in files[:-1])
    spans = pq.read_table(os.path.join(str(tmp_path / "c"), "spans"), columns=["trace_id", "span_id", "parent_span_id"]).to_pydict()
    logs = pq.read_table(os.path.join(str(tmp_path / "c"), "logs"), columns=["trace_id", "span_id"]).to_pydict()
    span_ids = set(zip(spans["trace_id"], spans["span_id"]))
    traces = {t for t, _ in span_ids}
    # logs of kept traces point at existing spans; logs of sampled-out traces carry trace ids with no span rows
    linked = [(t, s) for t, s in zip(logs["trace_id"], logs["span_id"]) if t in traces and s]
    assert linked and all(x in span_ids for x in linked)
    assert any(t and t not in traces for t in logs["trace_id"])
    # every parent_span_id resolves inside its trace
    assert all(p == "" or (t, p) in span_ids for t, p in zip(spans["trace_id"], spans["parent_span_id"]))
    lo, hi = m["window"]["start_ns"], m["window"]["end_ns"]
    import pyarrow.compute as pc
    ts = pq.read_table(os.path.join(str(tmp_path / "c"), "spans"), columns=["timestamp"]).column(0)
    mm = pc.min_max(pc.cast(ts, "int64")).as_py()
    assert lo <= mm["min"] and mm["max"] < hi + 10**10  # spans may end slightly after the last instance start

# SPDX-License-Identifier: Apache-2.0
"""Generator tests on a synthetic capture: determinism (same bytes for any worker count), row identity and time
order, trace correlation, body formats and invariants I-1..I-6 (via `obgen check`), planted pools, pod churn,
incidents (ancestor latency, crash-looping pod, noisy debug logger)."""
import json
import os
import random

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from obgen.check import check
from obgen.gen import MS, NS, generate
from obgen.seed import build_seed

SERVICES = ["frontend-proxy", "frontend", "product-catalog", "checkout", "payment", "cart", "recommendation", "ad",
            "currency", "kafka"]
ODD_BODIES = ["Error level reached: retrying", "logtype changed to ws:access", "caf\u00e9 served", 'quoted "value" ok',
              "level error here", "----"]


def _kv(k, v):
    return {"key": k, "value": {"stringValue": v}}


def _envoy(rnd, path, status, ua):
    return (f'[2026-11-06T19:40:00.000Z] "GET {path} HTTP/1.1" {status} - via_upstream - "-" 0 {rnd.randint(100, 9000)} '
            f'{rnd.randint(1, 300)} {rnd.randint(1, 300)} "-" "{ua}" "{rnd.getrandbits(64):016x}" "frontend-proxy:8080" '
            f'"10.0.0.1:8080" frontend 10.0.0.2:8080 10.0.0.3:8080')


def _fake_capture(d, n_traces=400, seed=7):
    """Small synthetic OTLP JSON capture in the collector file-exporter layout."""
    rnd = random.Random(seed)
    t0 = 1_700_000_000 * 10**9
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "traces.jsonl"), "w") as ft, open(os.path.join(d, "logs.jsonl"), "w") as fl:
        for i in range(n_traces):
            tid = f"{rnd.getrandbits(128):032x}"
            start = t0 + int(i * 1e9)
            spans, logs = [], []
            n = rnd.randint(1, 10)
            ids = [f"{rnd.getrandbits(64):016x}" for _ in range(n)]
            for j, sid in enumerate(ids):
                svc = SERVICES[j % len(SERVICES)]
                s = start + j * 1000
                spans.append((svc, {"traceId": tid, "spanId": sid, "parentSpanId": "" if j == 0 else ids[(j - 1) // 2],
                                    "name": f"op{j}", "kind": 2 if j == 0 else 3, "startTimeUnixNano": str(s),
                                    "endTimeUnixNano": str(s + rnd.randint(10**5, 10**8)),
                                    "attributes": [_kv("http.route", f"/api/r{j}"), _kv("url.path", f"/api/r{j}"),
                                                   _kv("http.request.method", "GET"), _kv("app.order.id", f"o{i}-{j}")],
                                    "status": {"code": 2 if rnd.random() < 0.05 else 0},
                                    "events": [{"timeUnixNano": str(s + 5), "name": "ev",
                                                "attributes": [_kv("k", "v")]}] if j == 1 else []}))
                body = (_envoy(rnd, f"/api/r{j}?x={i}", rnd.choice([200, 200, 200, 404, 500]), "python-requests/2.31.0")
                        if svc == "frontend-proxy" else
                        rnd.choice(ODD_BODIES) if rnd.random() < 0.1 else f"handled op{j} in {rnd.randint(1, 99)} ms")
                logs.append((svc, {"timeUnixNano": str(s + 10), "observedTimeUnixNano": str(s + 20),
                                   "severityNumber": rnd.choice([9, 9, 9, 0, 13, 17]), "severityText": "INFO",
                                   "body": {"stringValue": body}, "traceId": tid, "spanId": sid,
                                   "attributes": [_kv("app.order.id", f"o{i}")]}))
            logs.append(("cart", {"timeUnixNano": str(start + 50), "severityNumber": 13, "severityText": "WARN",
                                  "body": {"stringValue": "cache miss"}, "attributes": []}))
            logs.append(("frontend-proxy", {"timeUnixNano": str(start + 70), "severityNumber": 0,
                                            "body": {"stringValue": _envoy(rnd, "/", 200, "Mozilla/5.0")},
                                            "attributes": []}))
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


OV = {"spans": 30000, "logs": 60000, "rows_per_file": 7000, "replicas": 3, "nodes": 4, "users": 1000, "days": 1,
      "pod_life_median_h": 2.0}


@pytest.fixture(scope="module")
def ds(seed_dir, tmp_path_factory):
    out = str(tmp_path_factory.mktemp("ds") / "c")
    m, _ = generate(seed_dir, out, "XS", 42, workers=2, overrides=OV)
    return out, m


def _hashes(m):
    return {f["path"]: f["sha256"] for f in m["files"]}


def _read(root, sig, cols=None):
    files = sorted(os.listdir(os.path.join(root, sig)))
    return pa.concat_tables([pq.read_table(os.path.join(root, sig, f), columns=cols) for f in files])


def test_worker_count_independent(seed_dir, tmp_path, ds):
    m1, _ = generate(seed_dir, str(tmp_path / "w1"), "XS", 42, workers=1, overrides=OV)
    m4, _ = generate(seed_dir, str(tmp_path / "w4"), "XS", 42, workers=4, overrides=OV)
    assert len(m1["files"]) > 8
    assert _hashes(m1) == _hashes(m4) == _hashes(ds[1])
    assert m1 == m4  # the whole manifest, not only the files


def test_seed_changes_output(seed_dir, tmp_path):
    a, _ = generate(seed_dir, str(tmp_path / "a"), "XS", 1, workers=1, overrides=OV)
    b, _ = generate(seed_dir, str(tmp_path / "b"), "XS", 2, workers=1, overrides=OV)
    assert _hashes(a) != _hashes(b)


def test_rows_order_and_correlation(ds):
    root, m = ds
    for sig in ("logs", "spans"):
        files = sorted([f for f in m["files"] if f["signal"] == sig], key=lambda f: f["row_id_first"])
        nxt = 0
        for f in files:
            assert f["row_id_first"] == nxt
            nxt = f["row_id_last"] + 1
        assert nxt == m["rows"][sig]
        assert all(f["rows"] == OV["rows_per_file"] for f in files[:-1])
        ts = pc.cast(_read(root, sig, ["timestamp"]).column(0), pa.int64()).to_numpy()
        assert (np.diff(ts) >= 0).all(), f"{sig} not in time order"
        if sig == "logs":
            assert (ts % MS == 0).all()
    spans = _read(root, "spans", ["trace_id", "span_id", "parent_span_id"]).to_pydict()
    logs = _read(root, "logs", ["trace_id", "span_id"]).to_pydict()
    span_ids = set(zip(spans["trace_id"], spans["span_id"]))
    traces = {t for t, _ in span_ids}
    linked = [(t, s) for t, s in zip(logs["trace_id"], logs["span_id"]) if t in traces and s]
    assert linked and all(x in span_ids for x in linked)
    assert any(t and t not in traces for t in logs["trace_id"])           # logs of sampled-out traces
    assert all(p == "" or (t, p) in span_ids for t, p in zip(spans["trace_id"], spans["parent_span_id"]))


def test_check_invariants_and_pools(ds, seed_dir):
    root, m = ds
    r = check(root, seed_dir, workers=2)
    assert r["ok"], r["problems"]
    assert set(r["formats"]) == {"plain", "access", "json-level", "json-LOG_LEVEL"}
    assert set(r["logtype"]) <= {"access", "app", "audit", "system"} and "access" in r["logtype"]
    assert set(r["cluster_region"]) <= {"us-east-1", "us-east-2", "us-west-2", "eu-west-1", "ap-southeast-2"}
    assert 5 <= len(r["k8s_namespace_name"]) <= 8
    assert len(r["http_status"]) >= 8 and "" in r["http_status"]
    pools = json.load(open(os.path.join(root, "pools.json")))
    sizes = {"fulltext_terms": 24, "phrases": 12, "like_fragments": 8, "regexes": 6}
    for k, n in sizes.items():
        assert len(pools[k]) == n, k
        for kind in ("first_run", "cold"):
            assert pools["reserved"][kind][k] and not {x["value"] for x in pools["reserved"][kind][k]} & \
                {x["value"] for x in pools[k]}
    assert all(x["rows"] > 0 for x in pools["fulltext_terms"][16:24])     # 1% class is present at this size
    assert pools["trace_ids"] and all(5 <= x["rows"]["logs"] <= 50 and 5 <= x["rows"]["spans"] <= 200
                                      for x in pools["trace_ids"])
    assert pools["services_top"] and pools["pods"] and pools["routes"] and pools["versions"]
    # D-98: windowed pools from the generator model, and the severity-based error counts (incident records included)
    assert pools["pods_alive"] and pools["error_services"] and pools["error_span_services"]
    assert isinstance(pools["frontend_routes"], list)     # the test seed has no frontend request spans
    assert all(e["from"] < e["to"] for e in pools["pods_alive"] + pools["error_services"])
    assert set(pools["severity_error_share"]) == set(pools["error_share"])
    assert sum(v["error_rows"] for v in pools["severity_error_share"].values()) > 0
    assert set(pools["error_share"]) >= {"payment"}
    for t in pools["fulltext_terms"]:
        assert t["value"].isalnum() and t["value"].islower()


def test_bodies(ds):
    root, _ = ds
    t = _read(root, "logs", ["body", "logtype", "http_status", "service_name", "severity_number"])
    d = t.to_pydict()
    for b, lt, st in zip(d["body"], d["logtype"], d["http_status"]):
        assert b.isascii()
        if lt == "access":
            assert b.startswith(f"logtype=ws:access http_status={st} method=")
        else:
            assert st == "" and "logtype=ws:access" not in b
        if b.startswith("{"):
            j = json.loads(b)
            assert j.get("level") or j.get("LOG_LEVEL")
    jl = [b for b, s in zip(d["body"], d["service_name"]) if s == "product-catalog"]
    assert jl and all(b.startswith('{"level":"') for b in jl)
    jL = [b for b, s in zip(d["body"], d["service_name"]) if s == "ad"]
    assert jL and all(b.startswith('{"LOG_LEVEL":"') for b in jL)
    assert any(b.startswith('{"level":"ERROR"') for b in jl)               # severity 17 in the seed


def test_ancestor_latency(seed_dir, tmp_path, ds):
    root, m = ds
    m0, _ = generate(seed_dir, str(tmp_path / "noinc"), "XS", 42, workers=1, overrides={**OV, "incidents": False})
    cols = ["trace_id", "span_id", "parent_span_id", "duration_ns", "service_name"]
    a = _read(root, "spans", cols).to_pydict()
    b = _read(str(tmp_path / "noinc"), "spans", cols).to_pydict()
    assert a["span_id"] == b["span_id"]
    delta = {(t, s): x - y for t, s, x, y in zip(a["trace_id"], a["span_id"], a["duration_ns"], b["duration_ns"])}
    parent = {(t, s): p for t, s, p in zip(a["trace_id"], a["span_id"], a["parent_span_id"])}
    stretched = [k for k, v in delta.items() if v > 0 and parent[k]]
    assert stretched
    for k in stretched:
        assert delta[(k[0], parent[k])] >= delta[k]


def test_pod_churn_and_incidents(ds):
    root, m = ds
    t = _read(root, "logs", ["timestamp", "service_name", "k8s_pod_name", "body", "severity_number"])
    ts = pc.cast(t["timestamp"], pa.int64()).to_numpy()
    svc = np.array(t["service_name"].to_pylist(), dtype=object)
    pod = np.array(t["k8s_pod_name"].to_pylist(), dtype=object)
    body = np.array(t["body"].to_pylist(), dtype=object)
    end = m["window"]["end_ns"]
    # pod churn: more distinct pods than replicas x services over the day
    assert len(set(pod)) > OV["replicas"] * len(set(svc)) * 2
    # INC4: one recommendation pod restarts every 2 minutes during the burst, with crash records
    w = (ts >= end - 90 * 60 * NS) & (ts < end - 70 * 60 * NS) & (svc == "recommendation")
    crash = w & np.array(["OOMKilled" in b for b in body])
    assert crash.sum() > 0 and len(set(pod[crash])) >= 5
    # INC5: debug records of the currency service with a varying key
    w5 = (ts >= end - 8 * 3600 * NS) & (ts < end - 6 * 3600 * NS) & (svc == "currency")
    dbg = [b for b in body[w5] if "rate cache lookup missed" in b]
    assert dbg and len(set(dbg)) > 1

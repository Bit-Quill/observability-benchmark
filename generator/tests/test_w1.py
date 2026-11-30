# SPDX-License-Identifier: Apache-2.0
"""W1 generator on a synthetic capture: the same bytes for any worker count, row identity and time order, trace
correlation, body formats, the invariants and planted pools of `obgen check`, pod churn and the incidents
(ancestor latency, a crash-looping pod, a noisy debug logger)."""
import json
import os

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from conftest import W1_OV
from obgen.check import check
from obgen.gen import MS, NS, generate


def _hashes(m):
    return {f["path"]: f["sha256"] for f in m["files"]}


def _read(root, sig, cols=None):
    files = sorted(os.listdir(os.path.join(root, sig)))
    return pa.concat_tables([pq.read_table(os.path.join(root, sig, f), columns=cols) for f in files])


def test_the_same_bytes_for_any_worker_count_and_other_bytes_for_another_seed(w1_seed, w1ds, tmp_path):
    m1, _ = generate(w1_seed, str(tmp_path / "w1"), "XS", 42, workers=1, overrides=W1_OV)
    m4, _ = generate(w1_seed, str(tmp_path / "w4"), "XS", 42, workers=4, overrides=W1_OV)
    assert len(m1["files"]) > 8
    assert _hashes(m1) == _hashes(m4) == _hashes(w1ds[1])
    assert m1 == m4  # the whole manifest, not only the files
    m43, _ = generate(w1_seed, str(tmp_path / "s43"), "XS", 43, workers=4, overrides=W1_OV)
    assert _hashes(m43) != _hashes(m1)


def test_rows_time_order_trace_links_and_bodies(w1ds):
    root, m = w1ds
    for sig in ("logs", "spans"):
        files = sorted([f for f in m["files"] if f["signal"] == sig], key=lambda f: f["row_id_first"])
        nxt = 0
        for f in files:
            assert f["row_id_first"] == nxt
            nxt = f["row_id_last"] + 1
        assert nxt == m["rows"][sig]
        assert all(f["rows"] == W1_OV["rows_per_file"] for f in files[:-1])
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
    # body formats: access lines carry their status, JSON bodies their level key
    d = _read(root, "logs", ["body", "logtype", "http_status", "service_name"]).to_pydict()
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


def test_check_passes_the_invariants_and_plants_the_pools(w1ds, w1_seed):
    root, m = w1ds
    r = check(root, w1_seed, workers=2)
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


def test_incidents_stretch_ancestors_restart_pods_and_add_debug_lines(w1_seed, tmp_path, w1ds):
    root, m = w1ds
    generate(w1_seed, str(tmp_path / "noinc"), "XS", 42, workers=1, overrides={**W1_OV, "incidents": False})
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
    t = _read(root, "logs", ["timestamp", "service_name", "k8s_pod_name", "body", "severity_number"])
    ts = pc.cast(t["timestamp"], pa.int64()).to_numpy()
    svc = np.array(t["service_name"].to_pylist(), dtype=object)
    pod = np.array(t["k8s_pod_name"].to_pylist(), dtype=object)
    body = np.array(t["body"].to_pylist(), dtype=object)
    end = m["window"]["end_ns"]
    # pod churn: more distinct pods than replicas x services over the day
    assert len(set(pod)) > W1_OV["replicas"] * len(set(svc)) * 2
    # INC4: one recommendation pod restarts every 2 minutes during the burst, with crash records
    w = (ts >= end - 90 * 60 * NS) & (ts < end - 70 * 60 * NS) & (svc == "recommendation")
    crash = w & np.array(["OOMKilled" in b for b in body])
    assert crash.sum() > 0 and len(set(pod[crash])) >= 5
    # INC5: debug records of the currency service with a varying key
    w5 = (ts >= end - 8 * 3600 * NS) & (ts < end - 6 * 3600 * NS) & (svc == "currency")
    dbg = [b for b in body[w5] if "rate cache lookup missed" in b]
    assert dbg and len(set(dbg)) > 1

# SPDX-License-Identifier: Apache-2.0
"""Shared generated data: one W1 seed and dataset from a small synthetic capture, and one W2 dataset, each made once
per session."""
import json
import os
import random
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from obgen import w2  # noqa: E402
from obgen.gen import generate  # noqa: E402
from obgen.seed import build_seed  # noqa: E402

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


@pytest.fixture(scope="session")
def w1_seed(tmp_path_factory):
    base = tmp_path_factory.mktemp("obgen")
    _fake_capture(str(base / "cap"))
    build_seed(str(base / "cap"), str(base / "seed"), trim_start_s=5, trim_end_s=5)
    return str(base / "seed")


W1_OV = {"spans": 30000, "logs": 60000, "rows_per_file": 7000, "replicas": 3, "nodes": 4, "users": 1000, "days": 1,
         "pod_life_median_h": 2.0}


@pytest.fixture(scope="session")
def w1ds(w1_seed, tmp_path_factory):
    out = str(tmp_path_factory.mktemp("ds") / "c")
    m, _ = generate(w1_seed, out, "XS", 42, workers=2, overrides=W1_OV)
    return out, m


W2_OV = {"rows": 40000, "rows_per_file": 15000}
W2_ROW_GROUP = 4096      # a small Parquet row group, so a 15,000-row file shows the cap


@pytest.fixture(scope="session")
def w2ds(tmp_path_factory):
    """The W2 dataset, written in one process with small row groups (the cap applies to every file)."""
    d = str(tmp_path_factory.mktemp("w2a"))
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(w2, "PARQUET_ROW_GROUP", W2_ROW_GROUP)
        man, pools, _ = w2.generate(d, "XS", 42, 1, W2_OV)
    return d, man, pools

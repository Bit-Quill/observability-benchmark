# SPDX-License-Identifier: Apache-2.0
"""D-164: the OpenTelemetry type of every attribute key goes from the capture through the seed (seed_types.json, mixed
keys typed string) into the generated data (string values that parse as their key's type, remapped keys included)
and the dataset manifest; `obgen check` fails on a value that does not parse as its key's type."""
import json
import os
import random

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from obgen import attrtypes
from obgen.check import check
from obgen.gen import generate
from obgen.seed import build_seed

OV = {"spans": 6000, "logs": 8000, "rows_per_file": 4000, "replicas": 2, "nodes": 3, "users": 500, "days": 1,
      "pod_life_median_h": 2.0}


def _s(k, v):
    return {"key": k, "value": {"stringValue": v}}


def _capture(d, n=300):
    rnd = random.Random(3)
    t0 = 1_700_000_000 * 10**9
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "traces.jsonl"), "w") as ft, open(os.path.join(d, "logs.jsonl"), "w") as fl:
        for i in range(n):
            tid, s = "%032x" % rnd.getrandbits(128), t0 + i * 10**9
            ids = ["%016x" % rnd.getrandbits(64) for _ in range(3)]
            spans = [{"traceId": tid, "spanId": sid, "parentSpanId": "" if j == 0 else ids[0], "name": "op%d" % j,
                      "kind": 2, "startTimeUnixNano": str(s + j), "endTimeUnixNano": str(s + j + 10**6),
                      "attributes": [_s("http.route", "/api/r%d" % j),
                                     {"key": "http.response.status_code", "value": {"intValue": "200"}},
                                     {"key": "net.peer.port", "value": {"intValue": str(rnd.randint(1, 65535))}},
                                     {"key": "app.ratio", "value": {"doubleValue": rnd.random()}},
                                     {"key": "app.cached", "value": {"boolValue": rnd.random() < 0.5}},
                                     {"key": "app.mixed", "value": {"intValue": "3"} if i % 2 else
                                      {"stringValue": "three"}},
                                     {"key": "app.tags", "value": {"arrayValue": {"values": [{"stringValue": "a"}]}}}],
                      "events": [{"timeUnixNano": str(s + 5), "name": "exception",
                                  "attributes": [_s("exception.type", "X"),
                                                 {"key": "exception.escaped", "value": {"boolValue": False}}]}]
                      if j == 1 else []} for j, sid in enumerate(ids)]
            ft.write(json.dumps({"resourceSpans": [{"resource": {"attributes": [
                _s("service.name", "cart"), {"key": "process.pid", "value": {"intValue": "7"}}]},
                "scopeSpans": [{"scope": {"name": "t"}, "spans": spans}]}]}) + "\n")
            logs = [{"timeUnixNano": str(s + 10), "severityNumber": 9, "severityText": "INFO",
                     "body": {"stringValue": "handled %d" % i}, "traceId": tid, "spanId": ids[0],
                     "attributes": [{"key": "code.lineno", "value": {"intValue": "42"}},
                                    {"key": "amount", "value": {"doubleValue": rnd.random() * 100}},
                                    _s("userId", "u%d" % i)]}]
            fl.write(json.dumps({"resourceLogs": [{"resource": {"attributes": [_s("service.name", "cart")]},
                                                   "scopeLogs": [{"scope": {"name": "t"}, "logRecords": logs}]}]})
                     + "\n")


@pytest.fixture(scope="module")
def seed_dir(tmp_path_factory):
    base = tmp_path_factory.mktemp("typed")
    _capture(str(base / "cap"))
    build_seed(str(base / "cap"), str(base / "seed"), trim_start_s=5, trim_end_s=5)
    return str(base / "seed")


@pytest.fixture(scope="module")
def ds(seed_dir, tmp_path_factory):
    out = str(tmp_path_factory.mktemp("tds") / "c")
    m, _ = generate(seed_dir, out, "XS", 42, workers=1, overrides=OV)
    return out, m


def test_seed_type_table_and_mixed_keys(seed_dir):
    t = attrtypes.load(seed_dir)
    sp = t["types"]["span_attributes"]
    assert sp["http.response.status_code"] == "int" and sp["net.peer.port"] == "int"
    assert sp["app.ratio"] == "double" and sp["app.cached"] == "bool" and sp["http.route"] == "string"
    assert sp["app.tags"] == "string"                                       # arrays stay JSON strings
    assert sp["app.mixed"] == "string" and set(t["mixed"]["span_attributes"]["app.mixed"]) == {"intValue",
                                                                                               "stringValue"}
    assert t["types"]["event_attributes"] == {"exception.escaped": "bool", "exception.type": "string"}
    assert t["types"]["log_attributes"]["code.lineno"] == "int" and t["types"]["log_attributes"]["amount"] == "double"
    assert t["types"]["resource_attributes"]["process.pid"] == "int"
    meta = json.load(open(os.path.join(seed_dir, "seed_meta.json")))
    assert meta["mixed_keys"] == t["mixed"]
    assert "net.peer.port" in meta["remap_span_keys"] and "amount" in meta["remap_log_keys"]
    # the stored strings are rendered as before (ints in decimal, doubles as repr, booleans true/false)
    sa = pq.read_table(os.path.join(seed_dir, "seed_spans.parquet"))["span_attributes"].to_pylist()[0]
    d = dict(sa)
    assert d["http.response.status_code"] == "200" and d["app.cached"] in ("true", "false")
    assert float(d["app.ratio"]) == float(repr(float(d["app.ratio"])))


def test_generated_values_parse_as_their_type(ds, seed_dir):
    root, m = ds
    assert m["attribute_types"] == attrtypes.load(seed_dir)
    sp = pq.read_table(os.path.join(root, "spans", sorted(os.listdir(os.path.join(root, "spans")))[0]),
                       columns=["span_attributes"])["span_attributes"].combine_chunks()
    port = pc.map_lookup(sp, "net.peer.port", "first").drop_null()
    assert len(port) and pc.all(pc.match_substring_regex(port, attrtypes.RX["int"])).as_py()   # remapped, still int
    r = check(root, seed_dir)
    assert r["ok"], r["problems"]
    assert r["attribute_type_errors"] == {}


def test_bad_values_types_ranges_and_ports():
    keys = pa.array(["code.lineno", "code.lineno", "amount", "userId", "app.cached", "amount", "amount", "amount",
                     "code.lineno", "code.lineno", "net.peer.port", "net.peer.port", "net.peer.port", "amount"])
    vals = pa.array(["42", "x", "1.5e3", "anything", "maybe", "nan", "inf", "1e999",
                     "9223372036854775808", "-9223372036854775808", "0", "70000", "8080", "-inf"])
    types = {"code.lineno": "int", "amount": "double", "userId": "string", "app.cached": "bool",
             "net.peer.port": "int"}
    assert attrtypes.bad_values(keys, vals, types) == {"code.lineno": 2, "app.cached": 1, "amount": 4,
                                                       "net.peer.port": 2}


def test_check_scan_fails_a_value_of_another_type(ds, seed_dir):
    from obgen.check import _types
    root, _ = ds
    t = json.loads(json.dumps(attrtypes.load(seed_dir)))
    t["types"]["span_attributes"]["http.route"] = "int"
    f = os.path.join(root, "spans", sorted(os.listdir(os.path.join(root, "spans")))[0])
    assert _types(f, "spans", t)["span_attributes"]["http.route"] > 0


def test_table_problems_four_cases(seed_dir):
    from obgen.check import table_problems
    t = attrtypes.load(seed_dir)
    other = json.loads(json.dumps(t))
    other["types"]["span_attributes"]["http.route"] = "int"
    assert table_problems({"attribute_types": t}, t) == []                         # both, equal
    assert table_problems({}, None) == []                                          # both absent: legacy
    assert "no attribute_types" in table_problems({}, t)[0]                        # seed only
    assert "no type table" in table_problems({"attribute_types": t}, None)[0]      # manifest only
    assert "span_attributes.http.route" in table_problems({"attribute_types": other}, t)[0]


def test_check_fails_before_scanning_when_the_tables_differ(ds, seed_dir, tmp_path):
    root, _ = ds
    bad = tmp_path / "seed"
    os.makedirs(bad)
    for f in os.listdir(seed_dir):
        open(bad / f, "wb").write(open(os.path.join(seed_dir, f), "rb").read())
    t = attrtypes.load(seed_dir)
    t["types"]["span_attributes"]["http.route"] = "int"
    (bad / "seed_types.json").write_text(json.dumps(t))
    r = check(root, str(bad))
    assert not r["ok"] and "differ from the seed" in r["problems"][0] and "attribute_type_errors" not in r


def test_remapped_ports_stay_ports(ds, seed_dir):
    root, _ = ds
    meta = json.load(open(os.path.join(seed_dir, "seed_meta.json")))
    port_keys = [k for k in meta["remap_span_keys"] if attrtypes.is_port(k)]
    assert port_keys
    for f in sorted(os.listdir(os.path.join(root, "spans"))):
        sa = pq.read_table(os.path.join(root, "spans", f), columns=["span_attributes"])["span_attributes"]
        for k in port_keys:
            v = pc.cast(pc.map_lookup(sa.combine_chunks(), k, "first").drop_null(), pa.int64())
            assert len(v) and pc.min(v).as_py() >= 1024 and pc.max(v).as_py() <= 65535


V3_SEED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "seed", "v3", "u200")


def test_a_seed_without_a_type_table_keeps_hex_port_values():
    """The port rule needs a type table: seed v3 has none, and its remapped `network.local.port` keeps the hex value
    it always had, so a seed v3 dataset rebuilds to the same bytes."""
    import numpy as np

    from obgen.gen import TIERS, Plan
    from obgen.mix import hex64, khash
    p = Plan(V3_SEED, TIERS["XS"], 42)
    S = p.seed_obj
    keys = S.remap_span_keys
    assert S.types is None and "network.local.port" in keys.to_pylist()
    m = pa.array([[("network.local.port", "8080"), ("http.route", "/x")]] * 2, pa.map_(pa.string(), pa.string()))
    got = p.remap(m, np.array([0, 7]), keys, S.remap_span_types).to_pylist()
    assert [r[0][1] for r in got] == ["e5d9dca675db3124", "33f1df8f46fa5440"]
    assert [r[1] for r in got] == [("http.route", "/x")] * 2
    ki = keys.to_pylist().index("network.local.port")
    assert [r[0][1] for r in got] == hex64(khash(p.k["attr"], np.array([0, 7]), np.array([ki, ki]))).to_pylist()


def test_check_cli_prints_the_reason_of_an_early_failure(ds, seed_dir, tmp_path):
    import subprocess
    import sys
    root, _ = ds
    bad = tmp_path / "seed"
    os.makedirs(bad)
    for f in os.listdir(seed_dir):
        open(bad / f, "wb").write(open(os.path.join(seed_dir, f), "rb").read())
    t = attrtypes.load(seed_dir)
    t["types"]["span_attributes"]["http.route"] = "int"
    (bad / "seed_types.json").write_text(json.dumps(t))
    gen_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    r = subprocess.run([sys.executable, "-m", "obgen.cli", "check", "--seed-dir", str(bad), "--dir", root],
                       capture_output=True, text=True, cwd=gen_dir)
    assert r.returncode == 1, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is False and "differ from the seed" in out["problems"][0]
    assert "invariants" not in out and "wall_s" in out


def test_nonfinite_and_out_of_range_values_type_the_key_string(tmp_path):
    from obgen.seed import Types
    t = Types()
    t.add("span_attributes", [{"key": "r", "value": {"doubleValue": "NaN"}},
                              {"key": "r", "value": {"doubleValue": 0.5}},
                              {"key": "i", "value": {"doubleValue": float("inf")}},
                              {"key": "big", "value": {"intValue": str(1 << 64)}},
                              {"key": "ok", "value": {"intValue": "3"}}])
    tab = t.table()
    assert tab["types"]["span_attributes"] == {"big": "string", "i": "string", "ok": "int", "r": "string"}
    assert tab["mixed"]["span_attributes"]["r"] == {"doubleValue": 1, "doubleValue_nonfinite": 1}

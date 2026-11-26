# SPDX-License-Identifier: Apache-2.0
"""W2 generator (obgen.w2): deterministic across file splits and worker counts, the manifest and pools, the
tokenizer model, and the data check failing on every forbidden kind of value."""
import json
import os

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from obgen import w2

OV = {"rows": 40000, "rows_per_file": 15000}


def _all(d, man):
    return pa.concat_tables([pq.read_table(os.path.join(d, f["path"])) for f in man["files"]])


@pytest.fixture(scope="module")
def ds(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("w2a"))
    man, pools, _ = w2.generate(d, "XS", 42, 1, OV)
    return d, man, pools


def test_schema_has_27_loaded_columns_and_a_row_id(ds):
    d, man, _ = ds
    t = pq.read_table(os.path.join(d, man["files"][0]["path"]))
    assert t.schema.names[0] == "row_id" and len(t.schema.names) == 28 and len(man["columns"]) == 27
    assert man["columns"] == t.schema.names[1:]


def test_same_rows_for_other_file_splits_and_workers(ds, tmp_path):
    d, man, _ = ds
    man2, pools2, _ = w2.generate(str(tmp_path), "XS", 42, 2, {"rows": 40000, "rows_per_file": 9000})
    assert _all(d, man).equals(_all(str(tmp_path), man2))
    assert man2["checksums"] == man["checksums"] and json.dumps(pools2, sort_keys=True) == json.dumps(
        json.load(open(os.path.join(d, "pools.json"))), sort_keys=True)


def test_other_seed_other_data(ds, tmp_path):
    d, man, _ = ds
    man2, _, _ = w2.generate(str(tmp_path), "XS", 43, 1, OV)
    assert [f["sha256"] for f in man2["files"]] != [f["sha256"] for f in man["files"]]


def test_manifest_checksums_rows_and_time_order(ds):
    d, man, _ = ds
    t = _all(d, man)
    assert t.num_rows == man["rows"]["w2"] == 40000
    ts = t["timestamp"].cast(pa.int64()).to_numpy()
    assert (ts[1:] >= ts[:-1]).all() and man["window"]["start_ns"] <= ts[0] and ts[-1] < man["window"]["end_ns"]
    assert t["row_id"].to_pylist() == list(range(40000))
    for f in man["files"]:
        assert f["sha256"] == w2._sha_file(os.path.join(d, f["path"]))


def test_shape_the_queries_rely_on(ds):
    """D-348: most rows belong to a trace; request-scoped lines print their own ids as whole tokens; background lines
    carry no id in the columns or the text; a request id is shared by the few lines of one hop."""
    d, man, _ = ds
    t = _all(d, man).drop(["timestamp"]).to_pydict()
    assert set(t["container"]) <= set(w2.CONTAINERS) and len(set(t["container"])) > 20
    n = len(t["message"])
    tr = [x for x in t["trace_id"] if x]
    trs = set(tr)
    assert 0.80 < len(tr) / n < 0.95 and all(len(x) == 32 for x in tr)
    for i in range(0, n, 97):
        tok = set(w2.split_by_non_alpha(t["message"][i]))
        if t["trace_id"][i]:
            assert {t["trace_id"][i], t["span_id"][i], t["request_id"][i]} <= tok, t["message"][i][:200]
            assert t["http_method"][i] and t["user_id"][i] and t["http_status"][i] > 0
        else:
            assert not t["span_id"][i] and not t["request_id"][i] and not t["user_id"][i]
            assert not tok & trs
    rq = {}
    for x in t["request_id"]:
        if x:
            rq[x] = rq.get(x, 0) + 1
    assert 2.0 < sum(rq.values()) / len(rq) < 4.5 and max(rq.values()) < 64
    per_trace = {}
    for x in tr:
        per_trace[x] = per_trace.get(x, 0) + 1
    assert 6.0 < len(tr) / len(per_trace) < 9.0 and max(per_trace.values()) > 30
    assert set(t["level"]) <= set(w2.LEVELS)
    assert any(any(ord(c) > 127 for c in m) for m in t["message"])
    assert any("\n\tat " in m or "Traceback (most recent call last)" in m or "goroutine" in m for m in t["message"])
    assert max(len(m.encode()) for m in t["message"]) <= w2.STACK_CAP + 4096
    sh = man["shape"]
    assert sh["traces"] == len(per_trace) and sh["trace_rows"] == len(tr) and 900 < sh["message_bytes"]["mean"] < 1400


def test_a_trace_spans_services_and_stays_close_in_time(ds):
    d, man, _ = ds
    t = _all(d, man)
    ts = t["timestamp"].cast(pa.int64()).to_pylist()
    tr, app, pod, sp = (t[c].to_pylist() for c in ("trace_id", "app", "pod", "span_id"))
    g = {}
    for i, x in enumerate(tr):
        if x:
            g.setdefault(x, []).append(i)
    big = [v for v in g.values() if len(v) >= 8]
    assert big
    multi = sum(1 for v in big if len({app[i] for i in v}) >= 2 and len({pod[i] for i in v}) >= 2)
    assert multi / len(big) > 0.8
    for v in big[:200]:
        assert max(v) - min(v) < w2.BURST
        spans = {}
        for i in v:
            spans.setdefault(sp[i], set()).add(pod[i])
        assert all(len(p) <= 2 for p in spans.values())      # one hop, one pod (two across a pod restart)
    burst_ns = 7 * 86400 * 10**9 * w2.BURST / man["rows"]["w2"]      # one burst of rows at the tier's density
    assert max(ts[max(v)] - ts[min(v)] for v in big) < 1.6 * burst_ns


def test_addresses_in_reserved_ranges_and_region_follows_the_node(ds):
    d, man, _ = ds
    t = _all(d, man).drop(["timestamp"]).to_pydict()
    for c in ("pod_ip", "client_ip"):
        for x in set(t[c]):
            assert w2.ip_allowed(*[int(v) for v in x.split(".")]), x
    loc = {}
    for nd, r, z, cl in zip(t["node"], t["region"], t["zone"], t["cluster"]):
        loc.setdefault(nd, set()).add((r, z, cl))
    assert all(len(v) == 1 for v in loc.values())


def test_pools_hold_values_present_in_the_data(ds):
    d, man, pools = ds
    t = _all(d, man).drop(["timestamp"]).to_pydict()   # pyarrow without pandas: no ns datetimes
    tok = [set(w2.split_by_non_alpha(m)) for m in t["message"]]
    for p in pools["trace_ids"]:
        assert t["trace_id"].count(p["value"]) == p["rows"] >= 2
    for p in pools["span_ids"]:
        assert t["span_id"].count(p["value"]) == p["rows"] >= 1
    for p in pools["request_ids"]:
        assert sum(1 for x in tok if p["value"] in x) == p["rows"] == t["request_id"].count(p["value"]) >= 1
    for p in pools["pods"][:5]:
        assert t["pod"].count(p["value"]) == p["rows"]
    for p in pools["container_trace"][:10]:
        c, tid = p["value"].split("|")
        assert sum(1 for a, b in zip(t["container"], t["trace_id"]) if a == c and b == tid) == p["rows"] >= 1
    for p in pools["container_request"][:10]:
        c, q = p["value"].split("|")
        assert sum(1 for a, x in zip(t["container"], tok) if a == c and q in x) == p["rows"] >= 1
    for p in pools["common_request"][:10]:
        a, b = p["value"].split("|")
        assert a in w2.COMMON_TOKENS and sum(1 for x in tok if {a, b} <= x) == p["rows"] >= 1
    import re
    for k in ("trace_ids", "span_ids", "request_ids", "container_trace", "container_request", "common_request"):
        assert not [p for p in pools[k] if re.search(r"[0-9]{12}", p["value"])], k     # nothing account-id-like
    for p in pools["common_tokens"]:
        assert sum(1 for x in tok if p["value"] in x) > 0.3 * len(tok), p


def test_split_by_non_alpha_model():
    assert w2.split_by_non_alpha("GET /api/v2/x_y.z 200 17ms request_id=ab12") == \
        ["get", "api", "v2", "x", "y", "z", "200", "17ms", "request", "id", "ab12"]
    # every non-ASCII byte is a token byte; only ASCII letters are lowered
    assert w2.split_by_non_alpha("Dispatch 10 \u00b5s \u2192 Q \u00c9t\u00c9") == \
        ["dispatch", "10", "\u00b5s", "\u2192", "q", "\u00c9t\u00c9"]


def _ip(*q):
    return ".".join(str(x) for x in q)       # built at run time: the repo holds no literal address outside RFC 5737


@pytest.mark.parametrize("bad,kind", [
    ("tenant %s billed" % ("1234" * 3), "twelve-digit"), ("peer i-0" + "123456789abcdef0 up", "instance id"),
    ("host ip-10-1-2-3.eu-west-1.compute" + ".internal", "cloud host name"), ("from " + _ip(10, 1, 2, 3), "address"),
    ("from " + _ip(172, 31, 19, 226), "address"), ("arn:" + "aws:iam::x:role/y", "ARN")])
def test_data_check_fails_on_each_forbidden_value(ds, tmp_path, bad, kind):
    d, man, _ = ds
    import shutil
    dd = str(tmp_path / "d")
    shutil.copytree(d, dd)
    f = man["files"][1]
    p = os.path.join(dd, f["path"])
    t = pq.read_table(p)
    col = t.column_names.index("message")
    vals = t["message"].to_pylist()
    vals[5] = bad
    pq.write_table(t.set_column(col, "message", pa.array(vals)), p)
    m2 = json.load(open(os.path.join(dd, "manifest.json")))
    m2["files"][1]["sha256"] = w2._sha_file(p)
    json.dump(m2, open(os.path.join(dd, "manifest.json"), "w"))
    r = w2.check_dataset(dd)
    assert not r["ok"] and any(kind in x for x in r["problems"]), r["problems"]


def test_data_check_passes_and_catches_a_changed_file(ds, tmp_path):
    d, man, _ = ds
    assert w2.check_dataset(d) == {"ok": True, "rows": 40000, "files": len(man["files"]), "problems": []}
    import shutil
    dd = str(tmp_path / "d")
    shutil.copytree(d, dd)
    with open(os.path.join(dd, man["files"][0]["path"]), "ab") as fh:
        fh.write(b"x")
    assert any("sha256 differs" in x for x in w2.check_dataset(dd)["problems"])


def test_values_allowed_ranges():
    assert not w2.check_values(["192.0.2.9", "198.51.100.7", "203.0.113.200", "a-n010.kc-north-1-a.k8s.example",
                                "u00012345"])
    assert not w2.check_values([_ip(198, 18, 3, 4), _ip(198, 19, 250, 9)])       # RFC 2544 (D-349)
    assert w2.check_values([_ip(198, 20, 0, 1)]) and w2.check_values([_ip(198, 17, 255, 1)])
    assert w2.check_values([_ip(8, 8, 8, 8)])


def test_cli_generate_and_check(tmp_path, capsys):
    from obgen import cli
    assert cli.main(["w2-generate", "--out", str(tmp_path), "--tier", "XS", "--override", "rows=5000",
                     "--override", "rows_per_file=5000"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rows"] == 5000 and len(out["manifest_sha256"]) == 64
    assert cli.main(["w2-check", "--dir", str(tmp_path)]) == 0


def test_parquet_row_groups_stay_small(tmp_path):
    man, _, _ = w2.generate(str(tmp_path), "XS", 42, 1, {"rows": 150000, "rows_per_file": 150000})
    md = pq.ParquetFile(os.path.join(str(tmp_path), man["files"][0]["path"])).metadata
    assert [md.row_group(i).num_rows for i in range(md.num_row_groups)] == [65536, 65536, 150000 - 131072]


def test_data_check_reads_files_in_batches(ds, monkeypatch):
    """A tier M file holds 10M rows: the check reads it in batches, never whole."""
    d, man, _ = ds
    seen = []
    real = pq.ParquetFile.iter_batches

    def spy(self, *a, **kw):
        for b in real(self, *a, **kw):
            seen.append(b.num_rows)
            yield b
    monkeypatch.setattr(pq.ParquetFile, "iter_batches", spy)
    monkeypatch.setattr(pq, "read_table", lambda *a, **k: (_ for _ in ()).throw(AssertionError("whole-file read")))
    p = os.path.join(d, man["files"][0]["path"])
    path, rows, probs, sha = w2._check_file(p, batch_rows=4000)
    assert rows == man["files"][0]["rows"] == sum(seen) and max(seen) <= 4000 and not probs
    assert sha == man["files"][0]["sha256"]

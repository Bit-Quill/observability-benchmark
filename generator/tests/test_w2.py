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
    d, man, _ = ds
    t = _all(d, man)
    assert sorted(set(t["container"].to_pylist())) == sorted(w2.CONTAINERS)
    tr = [x for x in t["trace_id"].to_pylist() if x]
    assert 0.25 < len(tr) / t.num_rows < 0.42 and all(len(x) == 32 for x in tr)
    rq = t["request_id"].to_pylist()
    assert len(set(rq)) == len(rq)
    assert set(t["level"].to_pylist()) <= set(w2.LEVELS)
    assert any(any(ord(c) > 127 for c in m) for m in t["message"].to_pylist())


def test_pools_hold_values_present_in_the_data(ds):
    d, man, pools = ds
    t = _all(d, man).drop(["timestamp"]).to_pydict()   # pyarrow without pandas: no ns datetimes
    for p in pools["trace_ids"]:
        assert t["trace_id"].count(p["value"]) == p["rows"] == 4
    for p in pools["span_ids"]:
        assert t["span_id"].count(p["value"]) == 1
    for p in pools["pods"][:5]:
        assert t["pod"].count(p["value"]) == p["rows"]
    for p in pools["container_trace"][:10]:
        c, tid = p["value"].split("|")
        assert sum(1 for a, b in zip(t["container"], t["trace_id"]) if a == c and b == tid) == p["rows"]


def test_rare_tokens_counted_and_paired(tmp_path):
    man, pools, _ = w2.generate(str(tmp_path), "XS", 7, 1, {"rows": 300000, "rows_per_file": 300000,
                                                            "replica_scale": 1.0})
    msg = _all(str(tmp_path), man)["message"].to_pylist()
    assert pools["rare_tokens"]
    for p in pools["rare_tokens"]:
        assert sum(1 for m in msg if p["value"] in w2.split_by_non_alpha(m)) == p["rows"]
    for p in pools["common_rare"]:
        a, b = p["value"].split("|")
        assert sum(1 for m in msg if {a, b} <= set(w2.split_by_non_alpha(m))) == p["rows"]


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
    assert w2.check_values([_ip(198, 18, 3, 4)]) and w2.check_values([_ip(8, 8, 8, 8)])


def test_cli_generate_and_check(tmp_path, capsys):
    from obgen import cli
    assert cli.main(["w2-generate", "--out", str(tmp_path), "--tier", "XS", "--override", "rows=5000",
                     "--override", "rows_per_file=5000"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["rows"] == 5000 and len(out["manifest_sha256"]) == 64
    assert cli.main(["w2-check", "--dir", str(tmp_path)]) == 0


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

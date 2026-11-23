# SPDX-License-Identifier: Apache-2.0
"""D-165: prepare takes a dataset's pools.json from the dataset's own prefix on every run, over any local copy left in
the reused data directory by another dataset, and fails when its `_meta` does not match the manifest. fetch_dataset
leaves exactly the dataset in the directory, a concurrent load counts only its own request records, and the engine's
preparation copies the data directory to client B with --delete."""
import hashlib
import json

import pytest
from botocore.exceptions import ClientError

from obench import prepare
from obench.campaign import engine
from obench.loaders import dataset as dsmod
from obench.loaders import multi

BUCKET = "data-bucket"
PREFIX = "datasets/v5/XS/42"
PART = b"parquet-bytes-of-the-new-dataset"


def _manifest(n_logs=1000, n_spans=900, seed=42, tier="XS"):
    return {"seed": seed, "tier": {"name": tier}, "rows": {"logs": n_logs, "spans": n_spans},
            "files": [{"path": "logs/part-000000.parquet", "signal": "logs", "rows": n_logs, "bytes": len(PART),
                       "sha256": hashlib.sha256(PART).hexdigest()}]}


def _pools(n_logs=1000, n_spans=900, seed=42, tier="XS", tag="new"):
    return {"_meta": {"tier": tier, "seed": seed, "n_logs": n_logs, "n_spans": n_spans, "generator": "obgen"},
            "services_top": [tag], "pods_alive": {}}


class FakeS3:
    def __init__(self, objects):
        self.objects = objects
        self.calls = []

    def download_file(self, bucket, key, path):
        self.calls.append((bucket, key))
        if bucket != BUCKET or key not in self.objects:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")
        with open(path, "wb") as f:
            f.write(self.objects[key])


@pytest.fixture
def run(tmp_path, monkeypatch):
    """prepare() against a fake S3 holding the objects given; returns (result env, fake S3)."""
    import boto3
    from obench.backends import ppl

    class _Os:                     # D-270: prepare only reads GET / (it sets no cluster setting)
        def json(self, m, p, *a, **k):
            assert (m, p) == ("GET", "/")
            return 200, {}
    monkeypatch.setattr(ppl, "os_http", lambda env: _Os())
    envp = tmp_path / "env.json"
    envp.write_text(json.dumps({"run_id": "stack1", "region": "us-west-2", "data_bucket": BUCKET,
                                "os": {"count": 2}, "ch": {"count": 3}}))

    def go(objects, s3_cls=FakeS3):
        s3 = s3_cls({k: (v if isinstance(v, bytes) else json.dumps(v).encode()) for k, v in objects.items()})
        monkeypatch.setattr(boto3, "client", lambda *a, **k: s3)
        out = tmp_path / "out" / "env-run.json"
        prepare.prepare(str(envp), str(out), str(tmp_path / "data"), {"XS": PREFIX}, archive=False)
        return json.loads(out.read_text()), s3
    return go


def _objects(manifest=None, pools=None, meta_pools=None):
    o = {PREFIX + "/manifest.json": manifest or _manifest(), PREFIX + "/logs/part-000000.parquet": PART}
    if pools is not None:
        o[PREFIX + "/pools.json"] = pools
    if meta_pools is not None:
        o[PREFIX + "/meta/pools.json"] = meta_pools
    return o


def _stale(tmp_path, rel="pools.json"):
    """The data directory of tier XS after an earlier dataset: its pools file and a parquet file of other rows."""
    d = tmp_path / "data" / "XS"
    (d / rel).parent.mkdir(parents=True, exist_ok=True)
    (d / rel).write_text(json.dumps(_pools(n_logs=777, n_spans=666, tag="old")))
    (d / "logs").mkdir(parents=True, exist_ok=True)
    (d / "logs" / "part-000000.parquet").write_bytes(b"parquet-bytes-of-the-old-dataset")
    return d


@pytest.mark.parametrize("rel", ["pools.json", "meta/pools.json"])
def test_reused_dir_gets_the_prefix_pools_over_another_datasets_copy(run, tmp_path, rel):
    d = _stale(tmp_path, rel)
    env, s3 = run(_objects(pools=_pools()))
    ds = env["datasets"]["XS"]
    assert ds["pools"] == str(d / "pools.json")
    doc = json.loads((d / "pools.json").read_text())
    assert doc["services_top"] == ["new"] and doc["_meta"]["n_logs"] == 1000
    assert not (d / "meta" / "pools.json").exists()            # the other local candidate is not left behind
    assert (BUCKET, PREFIX + "/pools.json") in s3.calls
    assert (d / "logs" / "part-000000.parquet").read_bytes() == PART


def test_meta_pools_of_the_prefix_is_used_when_it_has_no_top_level_pools(run, tmp_path):
    d = _stale(tmp_path, "pools.json")
    env, _ = run(_objects(meta_pools=_pools()))
    assert env["datasets"]["XS"]["pools"] == str(d / "meta" / "pools.json")
    assert json.loads((d / "meta" / "pools.json").read_text())["services_top"] == ["new"]
    assert not (d / "pools.json").exists()


@pytest.mark.parametrize("field,value", [("n_logs", 1001), ("n_spans", 1), ("seed", 7), ("tier", "S")])
def test_pools_whose_meta_differs_from_the_manifest_fails_prepare(run, field, value):
    p = _pools()
    p["_meta"][field] = value
    with pytest.raises(RuntimeError, match=r"does not belong to the dataset .*_meta\.%s" % field):
        run(_objects(pools=p))


def test_pools_without_meta_fails_prepare(run):
    p = _pools()
    del p["_meta"]
    with pytest.raises(RuntimeError, match=r"_meta\.n_logs missing"):
        run(_objects(pools=p))


def test_prefix_without_pools_falls_back_to_derived_pools(run, tmp_path):
    d = _stale(tmp_path, "pools.json")
    (d / "meta").mkdir()
    (d / "meta" / "pools.json").write_text("{}")
    env, s3 = run(_objects())
    ds = env["datasets"]["XS"]
    assert ds["pools"] is None and "pools_overlay" not in ds
    assert not (d / "pools.json").exists() and not (d / "meta" / "pools.json").exists()
    assert (BUCKET, PREFIX + "/meta/pools.json") in s3.calls


class Denied(FakeS3):
    def download_file(self, bucket, key, path):
        if key.endswith("pools.json"):
            raise ClientError({"Error": {"Code": "403", "Message": "Forbidden"}}, "HeadObject")
        return super().download_file(bucket, key, path)


def test_s3_error_other_than_missing_object_fails_prepare(run):
    with pytest.raises(ClientError, match="403"):
        run(_objects(pools=_pools()), s3_cls=Denied)


def test_pools_mismatch_reads_the_manifest_fields():
    assert prepare.pools_mismatch(_pools(), _manifest()) == []
    assert prepare.pools_mismatch(_pools(n_logs=5), _manifest()) == ["_meta.n_logs 5 != manifest 1000"]
    # a manifest that records no row counts is checked only on what it records
    assert prepare.pools_mismatch(_pools(n_logs=5), {"seed": 42, "tier": "XS"}) == []


def test_sample_v5_pools_belong_to_their_manifests():
    root = prepare.REPO
    for tier in ("XS", "S", "M"):                                     # M since D-167
        man = json.load(open("%s/samples/v5/%s.manifest.json" % (root, tier), encoding="utf-8"))
        doc = json.load(open("%s/samples/v5/%s.pools.json" % (root, tier), encoding="utf-8"))
        assert prepare.pools_mismatch(doc, man) == []
        assert prepare.pools_mismatch(doc, dict(man, rows=dict(man["rows"], logs=man["rows"]["logs"] + 1)))


def test_engine_prep_script_copies_the_data_to_client_b_with_delete():
    lines = [x for x in engine.PREP_SCRIPT.splitlines() if "fail push-data" in x]
    assert len(lines) == 1
    assert "rsync -a --delete " in lines[0] and "/opt/obench/data/ ubuntu@$B:/opt/obench/data/" in lines[0]
    assert "cli-b manifest of" in engine.PREP_SCRIPT                 # the manifest hash check on client B stays


def test_fetch_removes_files_not_in_the_manifest(run, tmp_path):
    d = _stale(tmp_path, "pools.json")
    (d / "spans").mkdir()
    (d / "spans" / "part-000000.parquet").write_bytes(b"spans-of-the-old-dataset")       # not in the new manifest
    (d / "old-extra").mkdir()
    (d / "old-extra" / "x.parquet").write_bytes(b"x")
    (d / "rowcheck-v1.json").write_text("{}")                                      # manifest-keyed cache: kept
    (d / "logs" / "part-000000.parquet.tmp").write_bytes(b"partial")
    env, _ = run(_objects(pools=_pools()))
    files = sorted(p.relative_to(d).as_posix() for p in d.rglob("*") if p.is_file())
    assert files == ["logs/part-000000.parquet", "manifest.json", "pools.json", "rowcheck-v1.json"]
    assert not (d / "spans").exists() and not (d / "old-extra").exists()


def test_prune_reports_what_it_removed_and_keeps_listed_files(tmp_path):
    d = tmp_path / "XS"
    (d / "spans").mkdir(parents=True)
    (d / "spans" / "part-000000.parquet").write_bytes(b"a")
    (d / "spans" / "part-000001.parquet").write_bytes(b"b")
    (d / "meta").mkdir()
    (d / "meta" / "pools.json").write_text("{}")
    man = {"files": [{"path": "spans/part-000000.parquet", "signal": "spans"}]}
    assert dsmod.prune(d, man) == ["spans/part-000001.parquet"]
    assert (d / "spans" / "part-000000.parquet").exists() and (d / "meta" / "pools.json").exists()


def test_prune_refuses_the_home_directory():
    from pathlib import Path
    with pytest.raises(RuntimeError, match="refusing to prune"):
        dsmod.prune(Path.home(), {"files": []})


def test_clear_records_removes_an_earlier_loads_records(tmp_path):
    c = tmp_path / "client-cli-b"
    c.mkdir()
    for n in ("bulks-111.jsonl", "bulks-222.jsonl", "inserts.jsonl", "cpu.jsonl", "worker.json", "worker.log"):
        (c / n).write_text("{}\n")
    (c / "jobs.json").write_text("{}")
    assert sorted(multi.clear_records(str(c))) == ["bulks-111.jsonl", "bulks-222.jsonl", "cpu.jsonl", "inserts.jsonl",
                                                    "worker.json", "worker.log"]
    assert [p.name for p in c.iterdir()] == ["jobs.json"]
    assert multi._records(str(tmp_path), "os") == []


def test_multi_run_clears_records_and_pushes_to_the_other_client_with_delete(tmp_path, monkeypatch):
    import subprocess
    from obench import remote
    out = tmp_path / "load"
    stale = out / "client-cli-b" / "bulks-999.jsonl"
    stale.parent.mkdir(parents=True)
    stale.write_text(json.dumps({"index": "obench-spans-r1", "docs": 9981445, "code": 200, "t": 1}) + "\n")
    pushes = []

    class P:
        def wait(self):
            return 0

        def poll(self):
            return 0
    monkeypatch.setattr(remote, "local_client", lambda env: "cli-a")
    monkeypatch.setattr(remote, "_rsync", lambda env, src, dst, timeout=900, delete=False: pushes.append(
        (src, dst, delete)))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: P())
    env = {"_path": "/x/env.json", "intra_key": {"file": "/k"},
           "clients": [{"name": "cli-a"}, {"name": "cli-b", "private_dns": "cli-b.example"}]}
    multi.run(env, "os", {"spans": ["/d/spans/part-000000.parquet"]}, 2, str(out), clients=["cli-a", "cli-b"])
    assert not stale.exists()
    push = [x for x in pushes if x[1].endswith("client-cli-b/") and "@" in x[1]]
    assert push and push[0][2] is True


def test_concurrent_load_fails_when_records_count_more_rows_than_the_manifest(tmp_path, monkeypatch):
    from obench.drivers import ingest
    from obench.loaders import os_bulk
    monkeypatch.setattr(os_bulk.OsLoader, "ensure_index", lambda self, env, t: None)
    monkeypatch.setattr(multi, "load_path", lambda env, ds, system, ls: {"conc": 2, "bulk_mb": 10, "prebuilt": None,
                                                                          "path": "parquet"})
    monkeypatch.setattr(multi, "run", lambda *a, **k: {"workers": [], "rc": {"cli-a": 0}, "clients": ["cli-a"]})
    recs = [{"index": "obench-spans-x", "docs": 900, "code": 200, "t": 2.0},
            {"index": "obench-spans-x", "docs": 777, "code": 200, "t": 1.0}]      # a record of an earlier load
    monkeypatch.setattr(multi, "_records", lambda out_dir, system: recs)
    env = {"targets": {"os_logs": "obench-logs-x", "os_spans": "obench-spans-x", "clickhouse_database": "obench_x"}}
    ds = {"tier": "XS", "root": "/d", "manifest": {"files": [{"path": "spans/part-000000.parquet", "signal": "spans",
                                                               "rows": 900}]}}
    with pytest.raises(RuntimeError, match="count 1677 rows, more than the 900 rows"):
        ingest._load_concurrent(env, "os", ds, ["spans"], str(tmp_path), {})

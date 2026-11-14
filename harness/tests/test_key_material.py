# SPDX-License-Identifier: Apache-2.0
"""Key material never reaches S3 through the archive, the bootstrap copies are purged once every host is up and at
teardown (all versions), and tools/purge_keys.py lists and deletes what is already there."""
import importlib.util
import json
import os

from obench import archive, env as env_mod
from obench.archive import is_key_material

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def test_is_key_material():
    for k in ("keys/intra", "keys/intra.pub", "tls/server.key", "tls/ca.pem", "x/server.crt", "a/b/ca.srl",
              "env/id_ed25519", "u/a1/known_hosts", "u/a1/my-key.json", "hv1c/keys/anything", "c.csr"):
        assert is_key_material(k), k
    for k in ("r1-TC-SER-01-os/a1/result.json", "events.jsonl", "report/index.html", "u/a1/requests.parquet",
              "compat/g01-baseline.json", "env.redacted.json"):
        assert not is_key_material(k), k


class _S3:
    def __init__(self):
        self.up = []

    def upload_file(self, p, b, k):
        self.up.append(k)

    def get_paginator(self, _name):
        s = self

        class P:
            def paginate(self, Bucket, Prefix):
                return [{"Contents": [{"Key": k, "Size": os.path.getsize(s.local[k[len(Prefix):]])} for k in s.up]}]
        return P()


def test_archive_never_uploads_key_material(tmp_path, monkeypatch):
    rd = tmp_path / "run"
    files = {"r1-X-os/a1/result.json": "{}", "env/qualified-audit.json": "{}", "keys/intra": "PRIVATE",
             "state.lock": "",                                     # the conductor's lock file: not archived either
             "tls/server.key": "PRIVATE", "r1-X-os/a1/ca.pem": "CERT", "r1-X-os/a1/my_key.txt": "k"}
    for rel, txt in files.items():
        (rd / rel).parent.mkdir(parents=True, exist_ok=True)
        (rd / rel).write_text(txt)
    fake = _S3()
    fake.local = {rel: str(rd / rel) for rel in files}
    import boto3
    monkeypatch.setattr(boto3, "client", lambda *a, **k: fake)
    r = archive.archive(str(rd), "s3://b/runs/x/")
    assert r["ok"] and sorted(k[len("runs/x/"):] for k in fake.up) == ["env/qualified-audit.json",
                                                                       "r1-X-os/a1/result.json"]
    assert set(r["excluded_key_material"]) == {"keys/intra", "tls/server.key", "r1-X-os/a1/ca.pem",
                                               "r1-X-os/a1/my_key.txt"}


class _Aws:
    def __init__(self, versions):
        self.versions, self.calls = versions, []

    def __call__(self, *args, **k):
        self.calls.append(args)
        if args[:2] == ("s3api", "list-object-versions"):
            p = args[args.index("--prefix") + 1]
            return {"Versions": [v for v in self.versions if v["Key"].startswith(p)],
                    "DeleteMarkers": [{"Key": p + "intra", "VersionId": "dm"}]}
        return {}


def test_bootstrap_key_prefixes_purged_with_every_version():
    env = {"bucket": "b", "resources": {"s3_sensitive": ["runs/r/tls/", "runs/r/keys/"]}}
    vers = [{"Key": "runs/r/tls/server.key", "VersionId": "1"}, {"Key": "runs/r/tls/server.key", "VersionId": "2"},
            {"Key": "runs/r/keys/intra", "VersionId": "3"}, {"Key": "runs/r/code.tgz", "VersionId": "4"}]
    aws = _Aws(vers)
    out = env_mod.purge_sensitive(env, aws)
    assert out == {"runs/r/tls/": 3, "runs/r/keys/": 2}
    dels = [json.loads(c[c.index("--delete") + 1]) for c in aws.calls if c[1] == "delete-objects"]
    keys = {(o["Key"], o["VersionId"]) for d in dels for o in d["Objects"]}
    assert ("runs/r/code.tgz", "4") not in keys and ("runs/r/tls/server.key", "2") in keys


def _purge_keys():
    spec = importlib.util.spec_from_file_location("purge_keys", os.path.join(ROOT, "tools", "purge_keys.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _S3V:
    def __init__(self, vers):
        self.vers = list(vers)
        self.deleted = []

    def get_paginator(self, _name):
        s = self

        class P:
            def paginate(self, Bucket, Prefix):
                return [{"Versions": [v for v in s.vers if v["Key"].startswith(Prefix)]}]
        return P()

    def delete_objects(self, Bucket, Delete):
        gone = {(o["Key"], o["VersionId"]) for o in Delete["Objects"]}
        self.deleted += sorted(gone)
        self.vers = [v for v in self.vers if (v["Key"], v["VersionId"]) not in gone]
        return {}


def test_purge_keys_dry_run_then_delete(tmp_path, monkeypatch):
    m = _purge_keys()
    s3 = _S3V([{"Key": "runs/hv1c/keys/intra", "VersionId": "a", "Size": 400},
               {"Key": "runs/hv1c/tls/server.key", "VersionId": "b", "Size": 1700},
               {"Key": "runs/hv1c/tls/server.key", "VersionId": "c", "Size": 1700},
               {"Key": "runs/hv1c/conductor/x/r1-A-os/a1/result.json", "VersionId": "d", "Size": 10}])
    monkeypatch.setattr(m, "_client", lambda prof: s3)
    assert m.main(["--target", "acct-b@bkt", "--report", str(tmp_path / "dry.json")]) == 0
    dry = json.loads((tmp_path / "dry.json").read_text())["targets"]["acct-b@bkt"]["found"]
    assert dry["versions"] == 3 and dry["bytes"] == 3800 and not s3.deleted
    assert m.main(["--target", "acct-b@bkt", "--delete", "--report", str(tmp_path / "del.json")]) == 0
    assert len(s3.deleted) == 3 and [v["Key"] for v in s3.vers] == ["runs/hv1c/conductor/x/r1-A-os/a1/result.json"]
    left = json.loads((tmp_path / "del.json").read_text())["targets"]["acct-b@bkt"]["left"]
    assert left["versions"] == 0

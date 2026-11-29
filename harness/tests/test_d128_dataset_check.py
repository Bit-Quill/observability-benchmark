# SPDX-License-Identifier: Apache-2.0
"""D-128: the dataset preflight, read-only (deploy/oneclick.py dataset-check, also run by `up` before it creates
anything): the spec's pins are built, and every dataset it copies is complete at the dataset root (manifest SHA-256
equals the pin, a ready marker, every manifest file with its size). Against a fake S3; no AWS."""
import hashlib
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
botocore = pytest.importorskip("botocore.exceptions")


class FakeS3:
    class exceptions:
        ClientError = botocore.ClientError

    def __init__(self, objs):
        self.objs = objs           # key -> bytes, or an int (size only)

    def _get(self, Key, op):
        if Key not in self.objs:
            raise botocore.ClientError({"Error": {"Code": "404"}}, op)
        return self.objs[Key]

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._get(Key, "GetObject"))}

    def head_object(self, Bucket, Key, **kw):
        v = self._get(Key, "HeadObject")
        return {"ContentLength": v if isinstance(v, int) else len(v)}


@pytest.fixture(scope="module")
def oc():
    pytest.importorskip("boto3")
    spec = importlib.util.spec_from_file_location("oneclick_d128", ROOT / "deploy" / "oneclick.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules["oneclick_d128"] = m
    spec.loader.exec_module(m)
    return m


def _dataset(prefix, files, marker="_VERIFIED"):
    man = json.dumps({"files": [{"path": p, "bytes": n} for p, n in files], "rows": {"logs": 3}}).encode()
    objs = {prefix + "manifest.json": man}
    objs.update({prefix + p: n for p, n in files})
    if marker:
        objs[prefix + marker] = b"{}"
    return objs, hashlib.sha256(man).hexdigest()


def test_verify_passes_a_complete_dataset_and_names_each_problem():
    from obench.campaign import dscopy
    objs, sha = _dataset("d/S/42/", [("logs/a.parquet", 10), ("spans/b.parquet", 20)])
    ok = dscopy.verify("s3://b/d/S/42/", sha, s3=FakeS3(objs))
    assert ok["ok"] and ok["files"] == 2 and ok["bytes"] == 30 and ok["markers"] == ["_VERIFIED"]
    bad = dict(objs)
    bad["d/S/42/logs/a.parquet"] = 9
    del bad["d/S/42/spans/b.parquet"]
    del bad["d/S/42/_VERIFIED"]
    r = dscopy.verify("s3://b/d/S/42/", "0" * 64, s3=FakeS3(bad))
    assert not r["ok"]
    assert any("is not the pin" in p for p in r["problems"])
    assert "no ready marker (_VERIFIED or _READY)" in r["problems"]
    assert "logs/a.parquet has 9 bytes, the manifest 10" in r["problems"]
    assert "spans/b.parquet missing" in r["problems"]
    assert dscopy.verify("s3://b/none/", None, s3=FakeS3({}))["problems"] == ["no manifest.json (404)"]


def test_the_w1_spec_dataset_check_covers_its_tiers_prebuilt_and_sample(oc):
    ds = yaml.safe_load(open(ROOT / "campaigns" / "p1-os39-np2.yaml"))["dataset"]
    ents = oc.dataset_entries(ds)
    assert [(n, p) for n, p, _ in ents] == [("XS", "datasets/v5/XS/42"), ("S", "datasets/v5/S/42"),
                                             ("M", "datasets/v5/M/42"),
                                             ("prebuilt M", "datasets/v5/M/42/os-bulk-d273"),
                                             ("sample XS-sortbug-repro", "samples/v3/XS-sortbug-repro")]
    assert oc.unbuilt_pins(ds) == []
    # a fake root whose manifests hash to the spec's pins cannot be built, so the check must refuse it by the pin
    objs = {}
    for _, pfx, _ in ents:
        o, _ = _dataset(pfx + "/", [("logs/x.parquet", 1)])
        objs.update(o)
    rep = oc.dataset_check("campaigns/p1-os39-np2.yaml", "s3://b/", s3=FakeS3(objs))
    assert rep["unbuilt"] == [] and len(rep["datasets"]) == len(ents) and not rep["ok"]
    assert all(any("is not the pin" in p for p in v["problems"]) for v in rep["datasets"])


def test_dataset_check_stops_at_unbuilt_pins_without_reading_s3(oc, tmp_path):
    from test_d123_tiers import _unbuilt_quick
    rep = oc.dataset_check(_unbuilt_quick(tmp_path), "s3://b/", s3=object())
    assert not rep["ok"] and "dataset.pins.XS" in rep["unbuilt"] and rep["datasets"] == []

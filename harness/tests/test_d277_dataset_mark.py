# SPDX-License-Identifier: Apache-2.0
"""D-277: obench.campaign.dsmark marks a dataset `_VERIFIED` only after tools/regen's check (manifest equals the pin,
every manifest file present with its size) and, for pre-built OS-OPT bodies, only when their code is this tree's.
Against a fake S3; no AWS."""
import hashlib
import io
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
botocore = pytest.importorskip("botocore.exceptions")


class FakeS3:
    class exceptions:
        ClientError = botocore.ClientError

    def __init__(self, objs):
        self.objs = objs           # key -> bytes, or an int (size only)
        self.puts = []

    def _get(self, Key, op):
        if Key not in self.objs:
            raise botocore.ClientError({"Error": {"Code": "404"}}, op)
        return self.objs[Key]

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self._get(Key, "GetObject"))}

    def head_object(self, Bucket, Key, **kw):
        v = self._get(Key, "HeadObject")
        return {"ContentLength": v if isinstance(v, int) else len(v)}

    def put_object(self, Bucket, Key, Body, **kw):
        self.puts.append((Key, kw))
        self.objs[Key] = Body


P = "datasets/v5/M/42/os-bulk-x/"
SRC = "s3://bkt/" + P


def _set(files=(("logs/a.bulk.zst", 10), ("spans/b.bulk.zst", 20)), code="c0de", kind="os-bulk-prebuilt",
         marker=None):
    man = {"files": [{"path": p, "bytes": n} for p, n in files]}
    if kind:
        man.update(kind=kind, code=code)
    raw = json.dumps(man).encode()
    objs = {P + "manifest.json": raw}
    objs.update({P + p: n for p, n in files})
    if marker:
        objs[P + marker] = b"{}"
    return objs, hashlib.sha256(raw).hexdigest()


def test_a_complete_set_is_marked_once_with_what_was_checked():
    from obench.campaign import dsmark
    objs, sha = _set()
    s3 = FakeS3(objs)
    r = dsmark.mark(SRC, sha, s3, code="c0de", now="2026-11-23T22:00:00Z")
    assert r["ok"] and r["marked"] and r["files"] == 2 and r["bytes"] == 30
    (key, kw), = s3.puts
    assert key == P + "_VERIFIED" and kw == {"ServerSideEncryption": "AES256"}
    body = json.loads(s3.objs[key])
    assert body["manifest_sha256"] == sha and body["files"] == 2 and body["verified_utc"] == "2026-11-23T22:00:00Z"
    assert "pre-built code equals the tree's" in body["checked"]
    # the preflight's own check (dscopy.verify, deploy/oneclick.py) now passes
    from obench.campaign import dscopy
    v = dscopy.verify(SRC, sha, s3=s3)
    assert v["ok"] and v["markers"] == ["_VERIFIED"]
    # a second run writes nothing
    r2 = dsmark.mark(SRC, sha, s3, code="c0de")
    assert r2["ok"] and not r2["marked"] and "already marked" in r2["note"] and len(s3.puts) == 1


@pytest.mark.parametrize("change, problem", [
    ("size", "logs/a.bulk.zst has 9 bytes, the manifest 10"),
    ("missing", "spans/b.bulk.zst missing"),
    ("pin", "is not the pin"),
    ("code", "pre-built code 0ld is not this tree's c0de"),
])
def test_no_marker_when_a_check_fails(change, problem):
    from obench.campaign import dsmark
    objs, sha = _set(code="0ld" if change == "code" else "c0de")
    if change == "size":
        objs[P + "logs/a.bulk.zst"] = 9
    if change == "missing":
        del objs[P + "spans/b.bulk.zst"]
    if change == "pin":
        sha = "f" * 64
    s3 = FakeS3(objs)
    r = dsmark.mark(SRC, sha, s3, code="c0de")
    assert not r["ok"] and not r["marked"] and not s3.puts
    assert any(problem in p for p in r["problems"]), r["problems"]


def test_a_parquet_dataset_has_no_code_check_and_the_pin_is_required():
    from obench.campaign import dsmark
    objs, sha = _set(kind=None)
    s3 = FakeS3(objs)
    r = dsmark.mark(SRC, sha, s3)
    assert r["ok"] and r["marked"] and "code" not in r
    with pytest.raises(SystemExit):
        dsmark.mark(SRC, "", FakeS3(_set()[0]))


def test_the_tool_leaves_the_bodies_code_hash_alone():
    """dsmark is its own module: obench.loaders.prebuilt.code_hash covers prebuilt.py, so a change there would make
    the loader refuse every set built before it."""
    from obench.loaders import prebuilt
    src = (ROOT / "harness" / "obench" / "loaders" / "prebuilt.py").read_text()
    assert "dsmark" not in src and "_VERIFIED" not in src
    assert len(prebuilt.code_hash()) == 64


def test_the_docs_name_the_mark_step_and_the_upload_role():
    ops = (ROOT / "docs" / "operations.md").read_text()
    assert "python -m obench.campaign.dsmark --src s3://<data bucket>/datasets/v5/M/42/os-bulk-v2/" in ops
    assert "may write only `runs/<run>/`" in ops
    dec = (ROOT / "docs" / "decisions.md").read_text()
    assert "| D-277 |" in dec

# SPDX-License-Identifier: Apache-2.0
"""Archive hook: copy a run directory to S3 and verify it (G-09).

    python -m obench.archive RUN_DIR s3://bucket/prefix/

Uploads every file whose size or SHA-256 differs from the copy recorded in the previous archive pass (state in
RUN_DIR/.archive-state.json), then lists the prefix and checks that every local file is present with its size.
Exit 0 when every file is archived, 1 otherwise. Temporary files (*.tmp) and the spill parts of a unit that is still
running are skipped.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def archive(run_dir: str, uri: str) -> dict:
    import boto3
    assert uri.startswith("s3://")
    bucket, _, prefix = uri[5:].partition("/")
    prefix = prefix.rstrip("/") + "/"
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-west-2"))
    sp = os.path.join(run_dir, ".archive-state.json")
    try:
        state = json.load(open(sp))
    except (OSError, ValueError):
        state = {}
    if state.get("_uri") != uri:
        # the cache says what is already under ONE prefix; archiving the same folder to another prefix (an aborted
        # attempt, D-68) must upload every file again
        state = {}
    state["_uri"] = uri
    files = []
    for root, _d, fs in os.walk(run_dir):
        if "requests.parts" in root:
            continue
        for f in fs:
            if f.endswith(".tmp") or f == ".archive-state.json":
                continue
            p = os.path.join(root, f)
            files.append((os.path.relpath(p, run_dir), p))

    def one(item):
        rel, p = item
        st = os.stat(p)
        key = "%d:%d" % (st.st_size, int(st.st_mtime_ns))
        if state.get(rel, {}).get("key") == key:
            return rel, state[rel], False
        sha = _sha(p)
        if state.get(rel, {}).get("sha256") != sha:
            s3.upload_file(p, bucket, prefix + rel)
        return rel, {"key": key, "sha256": sha, "bytes": st.st_size}, True

    with ThreadPoolExecutor(16) as ex:
        res = list(ex.map(one, files))
    for rel, rec, _ in res:
        state[rel] = rec
    remote = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            remote[o["Key"][len(prefix):]] = o["Size"]
    missing = [rel for rel, rec, _ in res if remote.get(rel) != rec["bytes"]]
    with open(sp + ".tmp", "w") as f:
        json.dump(state, f)
    os.replace(sp + ".tmp", sp)
    return {"files": len(res), "uploaded": sum(1 for r in res if r[2]), "missing": missing[:20],
            "ok": not missing, "uri": uri}


def main(argv=None) -> int:
    a = sys.argv[1:] if argv is None else argv
    r = archive(a[0], a[1])
    print(json.dumps(r))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

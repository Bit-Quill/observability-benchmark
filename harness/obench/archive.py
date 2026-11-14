# SPDX-License-Identifier: Apache-2.0
"""Archive hook: copy a run directory to S3 and verify it (G-09).

    python -m obench.archive RUN_DIR s3://bucket/prefix/

Uploads every file whose size or SHA-256 differs from the copy recorded in the previous archive pass (state in
RUN_DIR/.archive-state.json), then lists the prefix and checks that every local file is present with its size.
Exit 0 when every file is archived, 1 otherwise. Temporary files (*.tmp), the state lock file and the spill parts of a unit that is still
running are skipped. Key material (SSH and TLS keys and certificates, `is_key_material`) is never uploaded; the
result lists what was left out.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor

STATE_LOCK = "state.lock"     # a run folder's state lock file (rundir.RunDir.state_lock): no run data, never archived


KEY_EXT = (".pem", ".key", ".crt", ".csr", ".srl", ".p12", ".pfx", ".jks", ".ppk")
KEY_DIRS = ("keys", "tls", ".ssh")


def is_key_material(rel: str) -> bool:
    """SSH or TLS key material by path: never archived, and purged from the buckets (tools/purge_keys.py)."""
    parts = [x for x in rel.replace("\\", "/").split("/") if x]
    if not parts:
        return False
    name = parts[-1].lower()
    return (name.endswith(KEY_EXT) or "key" in name or name.startswith(("id_rsa", "id_ed25519", "id_ecdsa"))
            or name in ("intra", "intra.pub", "known_hosts", "authorized_keys")
            or any(d in KEY_DIRS for d in parts[:-1]))


def _sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def _cache_key(st) -> str:
    return "%d:%d" % (st.st_size, int(st.st_mtime_ns))


def cached_digest(p: str, rel: str, cache: dict, *more) -> tuple:
    """(bytes, sha256) of one file. A record of the same path in `cache` or in one of `more` (rel -> {"key":
    "size:mtime_ns", "sha256", "bytes"}, the shape of .archive-state.json) with the file's current size and mtime is
    used as it is; otherwise the file is hashed and `cache` gets the new record."""
    st = os.stat(p)
    key = _cache_key(st)
    for c in (cache,) + more:
        rec = c.get(rel)
        if isinstance(rec, dict) and rec.get("key") == key and rec.get("sha256"):
            cache[rel] = rec
            return st.st_size, rec["sha256"]
    cache[rel] = {"key": key, "sha256": _sha(p), "bytes": st.st_size}
    return st.st_size, cache[rel]["sha256"]


def read_state(run_dir: str) -> dict:
    """The size+mtime cache of the last archive pass (RUN_DIR/.archive-state.json), {} when there is none."""
    try:
        with open(os.path.join(run_dir, ".archive-state.json")) as f:
            st = json.load(f)
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def archive(run_dir: str, uri: str) -> dict:
    import boto3
    assert uri.startswith("s3://")
    bucket, _, prefix = uri[5:].partition("/")
    prefix = prefix.rstrip("/") + "/"
    s3 = boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-west-2"))
    sp = os.path.join(run_dir, ".archive-state.json")
    state = read_state(run_dir)
    if state.get("_uri") != uri:
        # the cache says what is already under ONE prefix; archiving the same folder to another prefix (an aborted
        # attempt, D-68) must upload every file again
        state = {}
    state["_uri"] = uri
    files, excluded = [], []
    for root, _d, fs in os.walk(run_dir):
        if "requests.parts" in root:
            continue
        for f in fs:
            if f.endswith(".tmp") or f == ".archive-state.json":
                continue
            p = os.path.join(root, f)
            rel = os.path.relpath(p, run_dir)
            if rel == STATE_LOCK:          # the conductor's lock file, no run data
                continue
            if is_key_material(rel):
                excluded.append(rel)
                continue
            files.append((rel, p))

    def one(item):
        rel, p = item
        st = os.stat(p)
        key = _cache_key(st)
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
            "ok": not missing, "uri": uri, "excluded_key_material": excluded[:50]}


def main(argv=None) -> int:
    a = sys.argv[1:] if argv is None else argv
    if len(a) != 2 or a[0] in ("-h", "--help") or not a[1].startswith("s3://"):
        sys.stderr.write("usage: python -m obench.archive RUN_DIR s3://bucket/prefix/\n")
        return 0 if a[:1] in (["-h"], ["--help"]) else 2
    r = archive(a[0], a[1])
    print(json.dumps(r))
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

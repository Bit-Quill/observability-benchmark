# SPDX-License-Identifier: Apache-2.0
"""Dataset fetch.

fetch_dataset copies a generated dataset (manifest.json + logs/*.parquet + spans/*.parquet) from S3 to a local
directory and checks every file's SHA-256 against the manifest. The directory then holds exactly that dataset: a file
the manifest does not list (another dataset's Parquet file, a temporary file) is removed, apart from the pools files
and the manifest-keyed scan caches written beside it (D-165). The row check of a load (G-03) is obench.rowcheck.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


# kept beside the manifest's files: the pools files (obench.prepare takes them from the dataset prefix) and the scan
# caches of loaders.layoutcheck and obench.rowcheck, each keyed by the manifest's file list
KEEP = ("manifest.json", "pools.json", "meta/pools.json", "layoutcheck-v*.json", "rowcheck-v*.json")


def prune(d: Path, man: dict) -> list:
    """Remove every file under `d` that is neither in the manifest nor in KEEP, then the directories left empty.
    Returns the removed paths, relative to `d`."""
    listed = {f["path"] for f in man.get("files", [])}
    root = d.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        raise RuntimeError("refusing to prune %s: not a dataset directory" % d)
    gone = []
    for cur, dirs, files in os.walk(root, topdown=False):
        for name in files:
            p = Path(cur) / name
            rel = p.relative_to(root).as_posix()
            if rel in listed or any(fnmatch.fnmatchcase(rel, k) for k in KEEP):
                continue
            p.unlink()
            gone.append(rel)
        for name in dirs:
            p = Path(cur) / name
            if p.is_symlink():
                p.unlink()
                gone.append(p.relative_to(root).as_posix())
            elif not any(p.iterdir()):
                p.rmdir()
    return sorted(gone)


def fetch_dataset(env: dict, s3_prefix: str, dest: str, workers: int = 8) -> dict:
    import boto3
    s3 = boto3.client("s3", region_name=env["region"])
    bucket = env.get("data_bucket") or env["bucket"]
    d = Path(dest)
    d.mkdir(parents=True, exist_ok=True)
    s3.download_file(bucket, f"{s3_prefix.rstrip('/')}/manifest.json", str(d / "manifest.json"))
    man = json.loads((d / "manifest.json").read_text())
    removed = prune(d, man)          # before the download: an earlier dataset's files never stay beside this one

    def one(f):
        p = d / f["path"]
        p.parent.mkdir(parents=True, exist_ok=True)
        if not (p.exists() and p.stat().st_size == f["bytes"] and _sha(p) == f["sha256"]):
            s3.download_file(bucket, f"{s3_prefix.rstrip('/')}/{f['path']}", str(p))
        ok = _sha(p) == f["sha256"]
        return {"path": f["path"], "ok": ok}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(one, man["files"]))
    bad = [r["path"] for r in res if not r["ok"]]
    if bad:
        raise RuntimeError(f"SHA-256 mismatch: {bad[:5]}")
    return {"dir": str(d), "files": len(res), "manifest": man, "removed": removed}


def files_for(local_dir: str, manifest: dict, signal: str) -> list:
    """Files of one signal in manifest order (the generator writes them in row and time order)."""
    return [str(Path(local_dir) / f["path"]) for f in sorted(manifest["files"], key=lambda f: f["path"])
            if f["signal"] == signal]

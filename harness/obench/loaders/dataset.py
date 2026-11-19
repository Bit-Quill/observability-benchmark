# SPDX-License-Identifier: Apache-2.0
"""Dataset fetch.

fetch_dataset copies a generated dataset (manifest.json + logs/*.parquet + spans/*.parquet) from S3 to a local
directory and checks every file's SHA-256 against the manifest. The row check of a load (G-03) is obench.rowcheck.
"""
from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fetch_dataset(env: dict, s3_prefix: str, dest: str, workers: int = 8) -> dict:
    import boto3
    s3 = boto3.client("s3", region_name=env["region"])
    bucket = env.get("data_bucket") or env["bucket"]
    d = Path(dest)
    d.mkdir(parents=True, exist_ok=True)
    s3.download_file(bucket, f"{s3_prefix.rstrip('/')}/manifest.json", str(d / "manifest.json"))
    man = json.loads((d / "manifest.json").read_text())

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
    return {"dir": str(d), "files": len(res), "manifest": man}


def files_for(local_dir: str, manifest: dict, signal: str) -> list:
    """Files of one signal in manifest order (the generator writes them in row and time order)."""
    return [str(Path(local_dir) / f["path"]) for f in sorted(manifest["files"], key=lambda f: f["path"])
            if f["signal"] == signal]

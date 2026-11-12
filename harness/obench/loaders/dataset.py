# SPDX-License-Identifier: Apache-2.0
"""Dataset fetch and the G-03 identity gate.

fetch_dataset copies a generated dataset (manifest.json + logs/*.parquet + spans/*.parquet) from S3 to a local
directory and checks every file's SHA-256 against the manifest. check_identity compares the per-target counts and
checksums of every loaded index/table with the manifest (logs, qlogs and spans on OS-OPT; logs and spans on CH).
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..util import sha256_file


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
        if not (p.exists() and p.stat().st_size == f["bytes"] and sha256_file(p) == f["sha256"]):
            s3.download_file(bucket, f"{s3_prefix.rstrip('/')}/{f['path']}", str(p))
        ok = sha256_file(p) == f["sha256"]
        return {"path": f["path"], "ok": ok}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(one, man["files"]))
    bad = [r["path"] for r in res if not r["ok"]]
    if bad:
        raise RuntimeError(f"SHA-256 mismatch: {bad[:5]}")
    return {"dir": str(d), "files": len(res), "manifest": man}


def local_files(local_dir: str, manifest: dict, signal: str) -> list:
    """Local paths of one signal's files of a fetched dataset, sorted by path (the generator names them in row and
    time order). context.files_for gives a dataset's files in manifest order instead."""
    return [str(Path(local_dir) / f["path"]) for f in sorted(manifest["files"], key=lambda f: f["path"])
            if f["signal"] == signal]


def check_identity(manifest: dict, results: list) -> dict:
    """G-03: every result equals the manifest checksums of its signal."""
    out = {"gate": "G-03", "pass": True, "checks": []}
    for r in results:
        sig = "spans" if r["target"] == "spans" else "logs"
        exp = manifest["checksums"][sig]
        diff = {k: {"expected": v, "got": r.get(k)} for k, v in exp.items() if r.get(k) != v}
        ok = not diff and "error" not in r
        out["checks"].append({"system": r["system"], "target": r["target"], "ok": ok, "diff": diff,
                              "error": r.get("error")})
        out["pass"] &= ok
    return out

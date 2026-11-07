# SPDX-License-Identifier: Apache-2.0
"""Copy a generated dataset (manifest.json, pools.json and every file of the manifest) between buckets with
server-side copies, then verify each file against the manifest without reading it back: every copy asks S3 for a
full-object SHA-256 checksum (single-part copy, files are well below 5 GB), which is compared with the manifest's
SHA-256. The manifest itself is checked against a pinned SHA-256.

    python -m obench.campaign.dscopy --src s3://B1/datasets/M/42/ --dst s3://B2/datasets/M/42/ --pinned SHA [--workers 16]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import boto3

EXTRA = ("manifest.json", "pools.json", "check.json", "gen-report.json")


def _split(u):
    b, _, k = u[5:].partition("/")
    return b, k.rstrip("/") + "/"


def copy(src, dst, pinned=None, workers=16, region="us-west-2", profile=None) -> dict:
    s3 = boto3.Session(profile_name=profile, region_name=region).client("s3")
    sb, sk = _split(src)
    db, dk = _split(dst)
    raw = s3.get_object(Bucket=sb, Key=sk + "manifest.json")["Body"].read()
    msha = hashlib.sha256(raw).hexdigest()
    if pinned and msha != pinned:
        raise SystemExit("manifest sha256 %s != pinned %s" % (msha, pinned))
    man = json.loads(raw)

    def one(path, want_hex=None):
        args = dict(Bucket=db, Key=dk + path, CopySource={"Bucket": sb, "Key": sk + path},
                    ChecksumAlgorithm="SHA256", ServerSideEncryption="AES256", MetadataDirective="COPY")
        try:
            h = s3.head_object(Bucket=db, Key=dk + path, ChecksumMode="ENABLED")
            got = h.get("ChecksumSHA256")
            if want_hex and got and base64.b64decode(got).hex() == want_hex:
                return {"path": path, "ok": True, "copied": False}
        except s3.exceptions.ClientError:
            pass
        s3.copy_object(**args)
        h = s3.head_object(Bucket=db, Key=dk + path, ChecksumMode="ENABLED")
        got = h.get("ChecksumSHA256")
        ok = (base64.b64decode(got).hex() == want_hex) if want_hex else bool(got)
        return {"path": path, "ok": ok, "copied": True, "sha256": base64.b64decode(got).hex() if got else None}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(lambda f: one(f["path"], f["sha256"]), man["files"]))
    extra = []
    for name in EXTRA:
        try:
            extra.append(one(name))
        except s3.exceptions.ClientError:
            pass
    head = s3.head_object(Bucket=db, Key=dk + "manifest.json", ChecksumMode="ENABLED")
    m_ok = base64.b64decode(head["ChecksumSHA256"]).hex() == msha
    bad = [r["path"] for r in res if not r["ok"]]
    out = {"src": src, "dst": dst, "files": len(res), "copied": sum(r["copied"] for r in res), "bad": bad,
           "manifest_sha256": msha, "manifest_ok": m_ok, "extra": [e["path"] for e in extra],
           "ok": not bad and m_ok}
    if out["ok"]:
        s3.put_object(Bucket=db, Key=dk + "_READY", Body=json.dumps(out).encode(), ServerSideEncryption="AES256")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-dscopy")
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--pinned")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--profile")
    a = ap.parse_args(argv)
    r = copy(a.src, a.dst, a.pinned, a.workers, profile=a.profile)
    print(json.dumps(r, indent=1))
    return 0 if r["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

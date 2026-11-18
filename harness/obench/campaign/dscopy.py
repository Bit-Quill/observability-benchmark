# SPDX-License-Identifier: Apache-2.0
"""Copy a generated dataset (manifest.json, pools.json and every file of the manifest) between buckets with
server-side copies, then verify each file against the manifest without reading it back: every copy asks S3 for a
full-object SHA-256 checksum (single-part copy, files are well below 5 GB), which is compared with the manifest's
SHA-256. The manifest itself is checked against a pinned SHA-256.

    python -m obench.campaign.dscopy --src s3://B1/datasets/M/42/ --dst s3://B2/datasets/M/42/ --pinned SHA [--workers 16]

With --src-profile different from --profile (two accounts whose buckets do not grant each other access), each object is
read with the source credentials and written with the destination credentials (small datasets such as the samples);
the destination checksum is checked against the manifest the same way.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import boto3

EXTRA = ("manifest.json", "pools.json", "check.json", "gen-report.json")
_SAME = object()


def _split(u):
    b, _, k = u[5:].partition("/")
    return b, k.rstrip("/") + "/"


def copy(src, dst, pinned=None, workers=16, region="us-west-2", profile=None, src_profile=_SAME,
         ready=True) -> dict:
    s3 = boto3.Session(profile_name=profile, region_name=region).client("s3")
    relay = src_profile is not _SAME and src_profile != profile
    s3src = boto3.Session(profile_name=src_profile, region_name=region).client("s3") if relay else s3
    sb, sk = _split(src)
    db, dk = _split(dst)
    raw = s3src.get_object(Bucket=sb, Key=sk + "manifest.json")["Body"].read()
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
        if relay:
            body = s3src.get_object(Bucket=sb, Key=sk + path)["Body"].read()
            s3.put_object(Bucket=db, Key=dk + path, Body=body, ChecksumAlgorithm="SHA256",
                          ServerSideEncryption="AES256")
        else:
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
    if out["ok"] and not ready:
        s3.put_object(Bucket=db, Key=dk + "_VERIFIED", Body=json.dumps(out).encode(), ServerSideEncryption="AES256")
    elif out["ok"]:
        s3.put_object(Bucket=db, Key=dk + "_READY", Body=json.dumps(out).encode(), ServerSideEncryption="AES256")
    return out


def verify(src, pinned=None, region="us-west-2", profile=None, s3=None, workers=16) -> dict:
    """Read-only check of a dataset at its source, before anything is deployed: the manifest's SHA-256 equals the pin,
    a ready marker (`_VERIFIED` from tools/regen, or `_READY` from a copy) is there, and every file of the manifest
    exists with its manifest size. Copies (`copy`) check each file's SHA-256 too; the source objects of tools/regen
    carry no full-object SHA-256 checksum, so sizes are what can be checked without reading them."""
    s3 = s3 or boto3.Session(profile_name=profile, region_name=region).client("s3")
    sb, sk = _split(src)
    out = {"src": src, "problems": []}
    try:
        raw = s3.get_object(Bucket=sb, Key=sk + "manifest.json")["Body"].read()
    except s3.exceptions.ClientError as e:
        out["problems"].append("no manifest.json (%s)" % e.response.get("Error", {}).get("Code", e))
        out["ok"] = False
        return out
    out["manifest_sha256"] = msha = hashlib.sha256(raw).hexdigest()
    if pinned and msha != pinned:
        out["problems"].append("manifest sha256 %s is not the pin %s" % (msha, pinned))
    man = json.loads(raw)
    out["rows"] = man.get("rows")
    markers = []
    for m in ("_VERIFIED", "_READY"):
        try:
            s3.head_object(Bucket=sb, Key=sk + m)
            markers.append(m)
        except s3.exceptions.ClientError:
            pass
    out["markers"] = markers
    if not markers:
        out["problems"].append("no ready marker (_VERIFIED or _READY)")

    def one(f):
        try:
            n = s3.head_object(Bucket=sb, Key=sk + f["path"])["ContentLength"]
        except s3.exceptions.ClientError:
            return "%s missing" % f["path"]
        if "bytes" in f and n != f["bytes"]:
            return "%s has %d bytes, the manifest %d" % (f["path"], n, f["bytes"])
        return None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        bad = [p for p in ex.map(one, man["files"]) if p]
    out["files"] = len(man["files"])
    out["bytes"] = sum(f.get("bytes", 0) for f in man["files"])
    out["problems"] += bad[:20] + (["... and %d more files" % (len(bad) - 20)] if len(bad) > 20 else [])
    out["ok"] = not out["problems"]
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-dscopy")
    ap.add_argument("--src", required=True)
    ap.add_argument("--dst", required=True)
    ap.add_argument("--pinned")
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--profile")
    ap.add_argument("--no-ready", action="store_true", help="write _VERIFIED instead of _READY (marked ready later)")
    ap.add_argument("--src-profile", default=None, help="read the source with this profile ('-' = default "
                    "credentials); without it the copy is server-side with --profile")
    a = ap.parse_args(argv)
    sp = _SAME if a.src_profile is None else (None if a.src_profile == "-" else a.src_profile)
    r = copy(a.src, a.dst, a.pinned, a.workers, profile=a.profile, src_profile=sp, ready=not a.no_ready)
    print(json.dumps(r, indent=1))
    return 0 if r["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

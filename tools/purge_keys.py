# SPDX-License-Identifier: Apache-2.0
"""Find and delete key material in the run folders of the data buckets: SSH keys, TLS keys and certificates.

    purge_keys.py --target [PROFILE@]BUCKET[/PREFIX] ... [--delete] [--report FILE]

Lists every object version and delete marker under PREFIX (default `runs/`) whose key is key material
(obench.archive.is_key_material: `*.pem`, `*.key`, `*.crt`, `*.csr`, `*.srl`, `*.p12`, `*.pfx`, names containing
`key`, `id_rsa*`/`id_ed25519*`, `intra`/`intra.pub`, anything under a `keys/` or `tls/` folder). Without
`--delete` this is a dry run: counts, bytes and each key with its version count. With `--delete` every listed version
and marker is deleted, then the listing is repeated and must be empty (exit 1 otherwise). Only matching keys are
ever touched.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "harness"))
from obench.archive import is_key_material  # noqa: E402


def _client(profile):
    import boto3
    return boto3.Session(profile_name=profile or None, region_name="us-west-2").client("s3")


def _target(t):
    prof, _, rest = t.rpartition("@")
    b, _, p = rest.partition("/")
    return prof or None, b, (p or "runs/")


def listing(s3, bucket, prefix) -> list:
    out = []
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=bucket, Prefix=prefix):
        for kind in ("Versions", "DeleteMarkers"):
            for v in page.get(kind, []):
                if is_key_material(v["Key"][len(prefix):] if v["Key"].startswith(prefix) else v["Key"]):
                    out.append({"key": v["Key"], "version": v["VersionId"], "marker": kind == "DeleteMarkers",
                                "bytes": int(v.get("Size") or 0)})
    return out


def delete(s3, bucket, vers) -> list:
    errs = []
    for k in range(0, len(vers), 1000):
        r = s3.delete_objects(Bucket=bucket, Delete={"Quiet": True, "Objects": [
            {"Key": v["key"], "VersionId": v["version"]} for v in vers[k:k + 1000]]})
        errs += r.get("Errors", [])
    return errs


def summary(vers) -> dict:
    keys = {}
    for v in vers:
        keys.setdefault(v["key"], 0)
        keys[v["key"]] += 1
    return {"versions": sum(1 for v in vers if not v["marker"]), "markers": sum(1 for v in vers if v["marker"]),
            "bytes": sum(v["bytes"] for v in vers), "keys": keys}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="purge_keys.py")
    ap.add_argument("--target", action="append", required=True)
    ap.add_argument("--delete", action="store_true")
    ap.add_argument("--report")
    a = ap.parse_args(argv)
    rep, rc = {"delete": a.delete, "targets": {}}, 0
    for t in a.target:
        prof, b, p = _target(t)
        s3 = _client(prof)
        vers = listing(s3, b, p)
        r = {"bucket": b, "prefix": p, "found": summary(vers)}
        if a.delete and vers:
            r["errors"] = delete(s3, b, vers)
            left = listing(s3, b, p)
            r["left"] = summary(left)
            if left or r["errors"]:
                rc = 1
        rep["targets"][t] = r
    out = json.dumps(rep, indent=1)
    if a.report:
        with open(a.report, "w") as f:
            f.write(out)
    print(out)
    return rc


if __name__ == "__main__":
    sys.exit(main())

# SPDX-License-Identifier: Apache-2.0
"""D-277: mark a dataset in S3 ready (`_VERIFIED`) after the same check tools/regen makes before it writes the marker:
the manifest's SHA-256 equals the pin, every file of the manifest exists with its manifest size (no extra file is
needed or checked), and, for pre-built OS-OPT bodies (manifest `kind` `os-bulk-prebuilt`), the manifest's `code`
equals this tree's `obench.loaders.prebuilt.code_hash()`, so bodies the loader would refuse are never marked.

For a set built outside tools/regen, such as tier M's pre-built bodies built on the clients and uploaded by a host
whose role may write the data bucket's `datasets/` prefix (docs/operations.md section 7). The marker is written only
when every check passes and none is there yet; an existing marker is left as it is. Nothing else is written.

    python -m obench.campaign.dsmark --src s3://BUCKET/datasets/v5/M/42/os-bulk-x/ --pinned SHA256 [--region R]
"""
from __future__ import annotations

import argparse
import json
import time

from .dscopy import _split, verify

MARKER = "_VERIFIED"
NO_MARKER = "no ready marker (_VERIFIED or _READY)"


def check(src: str, pinned: str, s3, code: str | None = None) -> dict:
    """dscopy.verify of `src`, plus the code check of a pre-built set. `code` is the tree's code hash (None: computed
    from obench.loaders.prebuilt when the manifest is a pre-built set)."""
    out = verify(src, pinned, s3=s3)
    out["problems"] = [p for p in out["problems"] if p != NO_MARKER]
    b, k = _split(src)
    try:
        man = json.loads(s3.get_object(Bucket=b, Key=k + "manifest.json")["Body"].read())
    except s3.exceptions.ClientError:
        man = {}
    if man.get("kind") == "os-bulk-prebuilt":
        if code is None:
            from ..loaders.prebuilt import code_hash
            code = code_hash()
        out["code"] = man.get("code")
        if man.get("code") != code:
            out["problems"].append("pre-built code %s is not this tree's %s" % (
                str(man.get("code"))[:12], code[:12]))
    out["ok"] = not out["problems"]
    return out


def mark(src: str, pinned: str, s3, code: str | None = None, now: str | None = None) -> dict:
    """Write `<src>/_VERIFIED` when `check` passes and the set has no ready marker yet."""
    if not pinned:
        raise SystemExit("--pinned is required: the marker says the manifest equals a pin")
    out = check(src, pinned, s3, code)
    out["marked"] = False
    if not out["ok"]:
        return out
    if out.get("markers"):
        out["note"] = "already marked (%s), nothing written" % ", ".join(out["markers"])
        return out
    b, k = _split(src)
    body = {"manifest_sha256": out["manifest_sha256"], "files": out["files"], "bytes": out["bytes"],
            "checked": "manifest sha256 equals the pin; every manifest file present with its size"
                       + ("; pre-built code equals the tree's" if out.get("code") else ""),
            "verified_utc": now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "by": "obench.campaign.dsmark (D-277)"}
    s3.put_object(Bucket=b, Key=k + MARKER, Body=(json.dumps(body) + "\n").encode(), ServerSideEncryption="AES256")
    out["marked"] = True
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-dsmark")
    ap.add_argument("--src", required=True)
    ap.add_argument("--pinned", required=True)
    ap.add_argument("--region", default="us-west-2")
    ap.add_argument("--profile")
    a = ap.parse_args(argv)
    import boto3
    s3 = boto3.Session(profile_name=a.profile, region_name=a.region).client("s3")
    r = mark(a.src, a.pinned, s3)
    print(json.dumps({k: v for k, v in r.items() if k != "rows"}, indent=1))
    return 0 if r["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())

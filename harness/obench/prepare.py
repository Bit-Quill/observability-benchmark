# SPDX-License-Identifier: Apache-2.0
"""Prepare a client host for `obench run` against a deployed environment.

    python -m obench.prepare --env /opt/obench/env.json --out ~/run/env.json --dest /opt/obench/data \
        --tier S=datasets/S/<seed> [--tier XS=datasets/XS/<seed>] [--archive]

Fetches every listed dataset from the data bucket into DEST/<tier>/ (SHA-256 checked against its manifest), and
writes a run env: the deployed env.json plus `datasets` (manifest, root, pools per tier), the SUT prices per hour
per system (from the topology's node prices), the result-size and join limits, and the archive command that copies
the run directory to s3://<data bucket>/runs/<env run>/conductor/<run id>/ after every step.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def sut_prices(env: dict) -> dict:
    p = env.get("prices") or {}
    o, c = env["os"], env["ch"]
    os_h = o["count"] * p.get("os_node", 0) + ((o.get("masters") or {}).get("count", 0)) * p.get("os_master", 0)
    return {"os": round(os_h, 4), "ch": round(c["count"] * p.get("ch_node", 0), 4)}


def prepare(env_path: str, out: str, dest: str, tiers: dict, archive: bool = True) -> dict:
    from .loaders.dataset import fetch_dataset
    env = json.loads(Path(env_path).read_text())
    env["kind"] = "aws"
    env["deploy_run_id"] = env["run_id"]      # the conductor replaces run_id with its own run id per lane
    env.setdefault("datasets", {})
    for tier, prefix in tiers.items():
        d = Path(dest) / tier
        r = fetch_dataset(env, prefix, str(d), workers=32)
        pools = None
        for cand in (d / "pools.json", d / "meta" / "pools.json"):
            if cand.exists():
                pools = str(cand)
        if pools is None:
            import boto3
            s3 = boto3.client("s3", region_name=env["region"])
            try:
                s3.download_file(env.get("data_bucket") or env["bucket"], prefix.rstrip("/") + "/pools.json",
                                 str(d / "pools.json"))
                pools = str(d / "pools.json")
            except Exception:  # noqa: BLE001  a dataset without planted pools uses pools derived after the load
                pools = None
        env["datasets"][tier] = {"manifest": str(d / "manifest.json"), "root": str(d), "pools": pools,
                                 "s3": prefix, "files": r["files"]}
    env["prices"] = {**(env.get("prices") or {}), **sut_prices(env)}
    env.setdefault("os_size_limit", 10000)
    env.setdefault("os_join_maxout", 50000)
    if archive:
        bucket = env.get("data_bucket") or env["bucket"]
        env["archive"] = {**(env.get("archive") or {}), "timeout_s": 1800,
                          "command": f"{sys.executable} -m obench.archive {{run_dir}} "
                                     f"s3://{bucket}/runs/{env['run_id']}/conductor/{{run_id}}/"}
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(env, indent=1, sort_keys=True))
    return {"out": out, "datasets": {t: {"files": v["files"], "pools": v["pools"]} for t, v in env["datasets"].items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="obench-prepare")
    ap.add_argument("--env", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--dest", default="/opt/obench/data")
    ap.add_argument("--tier", action="append", default=[], help="TIER=S3 prefix in the data bucket")
    ap.add_argument("--no-archive", action="store_true")
    a = ap.parse_args(argv)
    tiers = dict(t.split("=", 1) for t in a.tier)
    print(json.dumps(prepare(a.env, a.out, a.dest, tiers, not a.no_archive), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

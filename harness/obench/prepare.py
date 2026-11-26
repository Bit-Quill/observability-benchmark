# SPDX-License-Identifier: Apache-2.0
"""Prepare a client host for `obench run` against a deployed environment.

    python -m obench.prepare --env /opt/obench/env.json --out ~/run/env.json --dest /opt/obench/data \
        --tier S=datasets/S/<seed> [--tier XS=datasets/XS/<seed>] [--w2-tier S=<W2 prefix>] [--archive]

Sets no OS-OPT cluster setting (D-270: the domain's own settings are used and G-14 records them before every OS-OPT
unit, D-271) and checks that the domain answers over HTTP; fetches every listed dataset from the data bucket into DEST/<tier>/ (SHA-256 checked against its
manifest), takes each dataset's pools.json from its own prefix (downloaded on every prepare over any local copy; its
`_meta` tier, seed and row counts must equal the manifest's, D-165), and writes a run env: the deployed env.json plus
`datasets` (manifest, root, pools per tier), the SUT prices per hour per system (from the topology's node prices), the
result-size and join limits, and the archive command that copies the run directory to
s3://<data bucket>/runs/<env run>/conductor/<run id>/ after every step.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .env import REPO


def sut_prices(env: dict) -> dict:
    p = env.get("prices") or {}
    o, c = env["os"], env["ch"]
    os_h = o["count"] * p.get("os_node", 0) + ((o.get("masters") or {}).get("count", 0)) * p.get("os_master", 0)
    return {"os": round(os_h, 4), "ch": round(c["count"] * p.get("ch_node", 0), 4)}


def windowed_overlay(pools: str | None, tier: str) -> str | None:
    """D-98: the repository's windowed pools (samples/<tier>.pools-windowed.json, from the generator model) for a
    dataset whose pools.json predates them; None when pools.json has them or no overlay matches its tier and seed."""
    if not pools or not os.path.exists(pools):
        return None
    with open(pools, encoding="utf-8") as f:
        doc = json.load(f)
    if "pods_alive" in doc:
        return None
    ov = os.path.join(REPO, "samples", "%s.pools-windowed.json" % tier)
    if not os.path.exists(ov):
        return None
    with open(ov, encoding="utf-8") as f:
        meta = json.load(f).get("_meta") or {}
    pm = doc.get("_meta") or {}
    if str(meta.get("tier")) != str(pm.get("tier", tier)) or int(meta.get("seed", -1)) != int(pm.get("seed", -2)):
        return None
    return ov


POOLS_FILES = ("pools.json", "meta/pools.json")     # where a dataset prefix may hold its pools, in order of preference


def _absent(e: Exception) -> bool:
    code = str(((getattr(e, "response", None) or {}).get("Error") or {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


def fetch_pools(env: dict, prefix: str, d: Path) -> str | None:
    """The dataset's own pools file, downloaded from its prefix on every prepare (the first of POOLS_FILES the prefix
    holds) over any local copy; a pools file left in `d` by an earlier dataset is never used. Every other local
    candidate is removed. None when the prefix has none (the run then uses pools derived after the load)."""
    import boto3
    s3 = boto3.client("s3", region_name=env["region"])
    bucket = env.get("data_bucket") or env["bucket"]
    got = None
    for rel in POOLS_FILES:
        local = d / rel
        if got is None:
            local.parent.mkdir(parents=True, exist_ok=True)
            tmp = local.with_name(local.name + ".part")
            try:
                s3.download_file(bucket, prefix.rstrip("/") + "/" + rel, str(tmp))
            except Exception as e:  # noqa: BLE001  only a missing object means "no pools here"
                if tmp.exists():
                    tmp.unlink()
                if not _absent(e):
                    raise
            else:
                os.replace(tmp, local)
                got = str(local)
                continue
        if local.exists():
            local.unlink()
    return got


def _manifest_ids(man: dict) -> dict:
    """{field: value} of the pools `_meta` fields the manifest records: tier, seed, n_logs, n_spans."""
    out = {}
    t = man.get("tier")
    t = t.get("name") if isinstance(t, dict) else t
    if t is not None:
        out["tier"] = str(t)
    if man.get("seed") is not None:
        out["seed"] = int(man["seed"])
    rows = man.get("rows") or {}
    for sig in ("logs", "spans"):
        if rows.get(sig) is not None:
            out["n_" + sig] = int(rows[sig])
    return out


def pools_mismatch(doc: dict, man: dict) -> list:
    """Fields where a pools document's `_meta` differs from the dataset manifest (empty when it belongs to it)."""
    meta = doc.get("_meta") or {}
    bad = []
    for k, want in _manifest_ids(man).items():
        have = meta.get(k)
        if have is None:
            bad.append("_meta.%s missing (manifest %s)" % (k, want))
        elif str(have) != str(want):
            bad.append("_meta.%s %s != manifest %s" % (k, have, want))
    return bad


def _endpoint_host(env: dict) -> str:
    from urllib.parse import urlparse
    ep = str((env.get("os") or {}).get("endpoint") or "")
    return urlparse(ep if "//" in ep else "https://" + ep).hostname or "the OpenSearch endpoint"


def domain_answers(env: dict, answer: tuple) -> dict:
    """D-270: prepare sends no `PUT _cluster/settings`; it reads `GET /` once to see that the domain answers. D-178
    kept: only an HTTP answer counts; no answer (status 0: DNS, connection or TLS failure) means the domain is
    unreachable, and prepare fails naming the endpoint's host. -> {"status": <http status>}."""
    st = answer[0] if isinstance(answer, tuple) and answer else None
    if not (isinstance(st, int) and 100 <= st < 600):
        raise RuntimeError("OS-OPT: no HTTP answer from %s (status %s): the domain is unreachable"
                           % (_endpoint_host(env), st))
    return {"status": st}


def add_w2(env: dict, dest: str, w2_tiers: dict, fetch=None, pools_fetch=None) -> None:
    """D-308: fetch each W2 dataset (manifest, w2/*.parquet and pools.json, SHA-256 checked) into DEST/w2/<tier>/ and
    list it under env `datasets_w2`, which only a W2 run reads; the W1 `datasets` are not touched. D-359: the manifest
    does not list pools.json, so it is downloaded from the dataset's own prefix as W1's is (fetch_pools); a W2 dataset
    without a pools.json, or with one of another workload, is refused (the W2 queries' literals come only from it)."""
    from .loaders.dataset import fetch_dataset
    fetch = fetch or fetch_dataset
    pools_fetch = pools_fetch or fetch_pools
    for tier, prefix in (w2_tiers or {}).items():
        d = Path(dest) / "w2" / tier
        r = fetch(env, prefix, str(d), workers=32)
        if (r["manifest"] or {}).get("workload") != "w2":
            raise RuntimeError("%s is not a W2 dataset (manifest workload %r)" % (prefix, r["manifest"].get("workload")))
        pools = pools_fetch(env, prefix, d)
        if not pools or not Path(pools).exists():
            raise RuntimeError("W2 dataset %s has no pools.json under its prefix: the W2 queries take their literals "
                               "from it" % prefix)
        wl = (json.loads(Path(pools).read_text()) or {}).get("workload")
        if wl not in (None, "w2"):
            raise RuntimeError("pools file %s of %s is of workload %r, not w2" % (pools, prefix, wl))
        env.setdefault("datasets_w2", {})[tier] = {"manifest": str(d / "manifest.json"), "root": str(d),
                                                    "pools": str(pools), "s3": prefix, "files": r["files"]}


def prepare(env_path: str, out: str, dest: str, tiers: dict, archive: bool = True, w2_tiers: dict | None = None) -> dict:
    from .loaders.dataset import fetch_dataset
    env = json.loads(Path(env_path).read_text())
    env["kind"] = "aws"
    env["deploy_run_id"] = env["run_id"]      # the conductor replaces run_id with its own run id per lane
    env.setdefault("datasets", {})
    from .backends.ppl import os_http
    env.pop("os_cluster_settings", None)          # D-270: nothing is set, so nothing is recorded here
    domain_answers(env, os_http(env).json("GET", "/"))
    for tier, prefix in tiers.items():
        d = Path(dest) / tier
        r = fetch_dataset(env, prefix, str(d), workers=32)
        pools = fetch_pools(env, prefix, d)
        if pools:
            bad = pools_mismatch(json.loads(Path(pools).read_text()), r["manifest"])
            if bad:
                raise RuntimeError("pools file %s does not belong to the dataset %s (manifest %s): %s" % (
                    pools, prefix, d / "manifest.json", "; ".join(bad)))
        env["datasets"][tier] = {"manifest": str(d / "manifest.json"), "root": str(d), "pools": pools,
                                 "s3": prefix, "files": r["files"]}
        ov = windowed_overlay(pools, tier)
        if ov:
            env["datasets"][tier]["pools_overlay"] = ov
    add_w2(env, dest, w2_tiers)
    from .osmapping import env_layout
    env.pop("os_attr_layout", None)
    lay = env_layout(env)          # D-164: one index layout for the run's datasets; raises when they need both
    if lay:
        env["os_attr_layout"] = lay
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
    ap.add_argument("--w2-tier", action="append", default=[], help="TIER=S3 prefix of a W2 dataset (D-308)")
    ap.add_argument("--no-archive", action="store_true")
    a = ap.parse_args(argv)
    tiers = dict(t.split("=", 1) for t in a.tier)
    w2 = dict(t.split("=", 1) for t in a.w2_tier)
    print(json.dumps(prepare(a.env, a.out, a.dest, tiers, not a.no_archive, w2), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
